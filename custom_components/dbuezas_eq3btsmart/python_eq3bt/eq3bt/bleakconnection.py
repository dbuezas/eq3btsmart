"""
Bleak connection backend.
This creates a new event loop that is used to integrate bleak's
asyncio functions to synchronous architecture of python-eq3bt.
"""
import asyncio
import logging
import weakref
from contextlib import asynccontextmanager, nullcontext

from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.exc import BleakError
from bleak_retry_connector import (
    NO_RSSI_VALUE,
    BleakOutOfConnectionSlotsError,
    establish_connection,
)
from bleak_retry_connector import clear_cache as clear_bluez_cache
from ...const import DOMAIN, Adapter
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from . import BackendException
from typing import cast

from bleak.backends.device import BLEDevice
from cryptography.exceptions import InvalidTag

from . import sealed
from .settings import PROP_NTFY_UUID, PROP_WRITE_UUID

REQUEST_TIMEOUT = 5
CONNECT_ATTEMPTS = 2
# Keep the link this many seconds after the last request, then disconnect: a burst of changes (a
# schedule, a few clicks on the target) shares one connect, and an idle thermostat holds no link
# (a held link costs battery and halves the advert rate a scanner receives).
IDLE_DISCONNECT = 5
# How long a request waits for its turn and for a connection slot, from when it was made.
CONNECT_TIMEOUT = 120
TURN_TIMEOUT = 25  # one connect: bleak_retry_connector gives it 20 s, but tries some errors 9 times
RECONNECT_TIMEOUT = 300  # during a firmware update
TURN_LIMIT = 1800  # an update that waits for its turn gives up when none has started or ended for so long
SLOT_RETRY = 1  # seconds until it looks for a free connection slot again
BURST_GAP = 0.5  # a link idle for less may get the next request of a burst: not closed for its slot
UPDATE_START = f"{DOMAIN}_update_start"  # in hass.data: a lock
UPDATE_MOVED = f"{DOMAIN}_update_moved"  # in hass.data: when an update last started or ended
PROXY_LOCKS = f"{DOMAIN}_proxy_locks"  # in hass.data: the source of a proxy -> its lock
# A request refused with one of these right after a connect means the client wrote a handle the
# thermostat no longer has: the attribute table BlueZ (or an ESPHome proxy, in its flash) saved before
# the thermostat's firmware changed. That request fails; the saved table is cleared, so the next
# request discovers the layout again.
STALE_LAYOUT_ERRORS = ("Invalid handle", "Illegal parameter", "ATT error: 0x01")

# The commands a thermostat refuses, with this answer, while its clock is not set, while it measures
# the valve and on a fault screen (PROTOCOL.md 4). It is also the answer to a command that the firmware
# does not know, so it means a refusal only for these.
REFUSABLE = (0x10, 0x11, 0x13, 0x14, 0x30, 0x40, 0x41, 0x43, 0x44, 0x45, 0x80, 0xE0)
REFUSAL = b"\x02\x80"


class CommandRefused(HomeAssistantError):
    """The thermostat refused a command and changed nothing."""

    def __init__(self, name: str):
        super().__init__(
            f"{name}: the thermostat refused the command. It does that while its clock is not set, while "
            "it measures the valve, and while it shows an error (F1 to F3)"
        )


class EncryptionKeyRefused(Exception):
    """The thermostat refused a command sealed with the key: it holds another key."""


class NoEncryptedChannel(Exception):
    """The encrypted channel is missing or refuses even the nonce request: the thermostat holds no
    key, its radio is not on the 2.0x firmware, or the saved GATT layout is stale."""


# bleak backends are very loud on debug, this reduces the log spam when using --debug
# logging.getLogger("bleak.backends").setLevel(logging.WARNING)

_LOGGER = logging.getLogger(__name__)


class BleakConnection:
    """Representation of a BTLE Connection."""

    # Every thermostat's connection: they share the slots of the adapters and proxies.
    _all: weakref.WeakSet["BleakConnection"] = weakref.WeakSet()

    def __init__(
        self,
        mac: str,
        name: str,
        adapter: str,
        hass: HomeAssistant,
        callback,
        encryption_key=lambda: None,
        in_use=lambda: False,
    ):
        """Initialize the connection.

        encryption_key() gives the thermostat's key (sealed.EncryptionKey) or None, read again for
        each request. in_use() tells that more is expected on the open link (an answer, the live
        screen), so it is not closed for another thermostat.
        """
        self._in_use = in_use
        self._encryption_key = encryption_key
        self._mac = mac
        self._name = name
        self._adapter = adapter
        self._hass = hass
        self._callback = callback
        self._notify_event = asyncio.Event()
        self._refused = False  # a refusal came since the last command was sent
        self._terminate_event = asyncio.Event()
        self._has_place = False  # its update gets its slot back before a new one may take it
        self._updating = False  # its firmware is being updated: see async_own_links
        self.rssi = None
        self._lock = asyncio.Lock()
        self._conn: BleakClient | None = None
        self._ble_device: BLEDevice | None = None
        self._connection_callbacks = []
        self._round_robin = 0
        self._idle_handle = None  # the pending idle disconnect
        self._all.add(self)
        # The encrypted channel, per link: the client it was opened on, its session nonce, the
        # command counter, and the reply being reassembled.
        self._sealed_conn: BleakClient | None = None
        self._session: bytes | None = None
        self._seq = 0
        self._reassembler = sealed.Reassembler()
        self._nonce_waiter: asyncio.Future | None = None
        self._sealed_key: bytes | None = None
        # (link, key) where a key only BTHome has was refused: that link goes plain for that key.
        self._plain_for: tuple | None = None
        self._warned_key: bytes | None = None  # the refused BTHome key already reported
        self._missing_channel_cleared = False  # the GATT cache was cleared for a missing channel

    def register_connection_callback(self, callback):
        self._connection_callbacks.append(callback)
        return lambda: self._connection_callbacks.remove(callback)

    def _on_connection_event(self) -> None:
        for callback in self._connection_callbacks:
            callback()

    def shutdown(self):
        _LOGGER.debug(
            "[%s] closing connections",
            self._name,
        )
        self._terminate_event.set()
        self._notify_event.set()
        # Cancel the idle disconnect and close the link here, or an unload/reload leaves it open
        # and holding the thermostat.
        self._cancel_idle()
        if self._conn is not None and self._conn.is_connected:
            self._hass.async_create_task(self._conn.disconnect())

    def _cancel_idle(self):
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None

    def _arm_idle(self):
        self._cancel_idle()
        self._idle_handle = handle = self._hass.loop.call_later(
            IDLE_DISCONNECT, lambda: self._hass.async_create_task(self._async_idle_disconnect(handle))
        )

    @property
    def is_connected(self) -> bool:
        return self._conn is not None and self._conn.is_connected

    async def _async_idle_disconnect(self, handle):
        async with self._lock:  # never in the middle of a request
            if self._idle_handle is not handle:
                return  # a request came while this waited for the lock, and armed a new timer
            self._cancel_idle()  # it may be early, for another thermostat
            if self._conn is not None and self._conn.is_connected:
                _LOGGER.debug("[%s] idle, disconnecting", self._name)
                await self._async_drop_link()

    async def _async_drop_link(self):
        """TEST (eq3-firmware-mod HA209): disconnect, and forget the client even if that fails.

        A disconnect that times out can leave bleak reporting is_connected while BlueZ has already
        dropped the link and removed its attribute objects. A client kept in that state is reused by
        every later try and every later poll, and each fails with "StartNotify ... doesn't exist"
        until something else makes BlueZ signal a disconnect. A fresh client on the next try avoids it.
        """
        conn, self._conn = self._conn, None
        self._notify_conn = None
        self._sealed_conn = None
        if conn is not None and conn.is_connected:
            try:
                await conn.disconnect()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("[%s] disconnect failed, client dropped anyway: %s", self._name, err)

    async def async_wait_until_seen(self, timeout: float) -> None:
        """Wait for Home Assistant to see the thermostat, as just after a restart: not a retry."""
        if bluetooth.async_ble_device_from_address(self._hass, self._mac, connectable=True):
            return
        try:
            await bluetooth.async_process_advertisements(
                self._hass,
                lambda service_info: True,
                {"address": self._mac, "connectable": True},
                bluetooth.BluetoothScanningMode.PASSIVE,
                timeout,
            )
        except TimeoutError:
            _LOGGER.warning("[%s] not seen by any Bluetooth adapter or proxy for %s s", self._name, timeout)

    async def throw_if_terminating(self):
        if self._terminate_event.is_set():
            if self._conn:
                await self._conn.disconnect()
            raise Exception("Connection cancelled by shutdown")

    def _scanner_devices(self) -> list:
        """The thermostat as seen by each adapter or proxy that this connection may use."""
        devices = bluetooth.async_scanner_devices_by_address(self._hass, self._mac, connectable=True)
        if self._adapter in (Adapter.AUTO, Adapter.LOCAL):
            return devices
        return [  # adapter is e.g /org/bluez/hci0
            x
            for x in devices
            if (d := x.ble_device.details) and d.get("props", {}).get("Adapter") == self._adapter
        ]

    def _proxy_lock(self):
        """Held while a link opens through a proxy; a local adapter needs none.

        An ESPHome proxy opens one link at a time and queues the others, but the 20 seconds that
        bleak_retry_connector gives each connect run in that queue too: behind a thermostat that does
        not answer, the others would time out. BlueZ waits for an advertisement of each one first, so
        there they do not hold each other up.
        """
        info = bluetooth.async_last_service_info(self._hass, self._mac, connectable=True)
        scanner = info and bluetooth.async_scanner_by_source(self._hass, info.source)
        if self._adapter != Adapter.AUTO or not isinstance(scanner, bluetooth.BaseHaRemoteScanner):
            return nullcontext()
        return self._hass.data.setdefault(PROXY_LOCKS, {}).setdefault(info.source, asyncio.Lock())

    def _slot_holders(self) -> set[str]:
        """Who holds the slots of the adapters and proxies it could use; empty if one is free or its own."""
        try:
            slots = [device.scanner.get_allocations() for device in self._scanner_devices()]
            holders = {mac for s in slots for mac in s.allocated}
            if all(s.slots and not s.free for s in slots) and self._mac.upper() not in holders:
                return holders
        except (AttributeError, TypeError):
            # One does not count them, or Home Assistant changed: this is not in its documented API.
            # Then bleak_retry_connector waits for a slot, and the idle links close by themselves.
            pass
        return set()

    async def _async_wait_for_slot(self):
        """While every slot is taken, close the thermostat's link that has been idle the longest."""
        while holders := self._slot_holders():
            await self.throw_if_terminating()
            before = self._hass.loop.time() + IDLE_DISCONNECT - BURST_GAP
            idle = [
                conn for conn in self._all
                if conn._mac.upper() in holders and not conn._in_use()
                and conn._idle_handle is not None and conn._idle_handle.when() < before
            ]
            if idle:
                conn = min(idle, key=lambda conn: conn._idle_handle.when())
                await conn._async_idle_disconnect(conn._idle_handle)
            else:
                await asyncio.sleep(SLOT_RETRY)

    async def _async_connect(self, deadline: float) -> BleakClient:
        """Connect. One that does not answer goes once more to the back of the proxy's queue."""
        if self.is_connected:
            return self._conn
        failures = 0
        try:
            async with asyncio.timeout_at(deadline) as waiting:
                while self._hass.loop.time() < deadline:
                    try:
                        async with self._proxy_lock():
                            await self._async_wait_for_slot()
                            await self.throw_if_terminating()
                            waiting.reschedule(None)  # its turn: a slow connect may end later
                            async with asyncio.timeout(TURN_TIMEOUT):
                                return await self.async_get_connection()
                    except (BleakError, TimeoutError) as ex:
                        # A missing slot is not the thermostat's failure. But Home Assistant gives
                        # the same error when nothing sees the thermostat.
                        no_slot = isinstance(ex, BleakOutOfConnectionSlotsError)
                        if not (no_slot and self._scanner_devices()):
                            failures += 1
                            if failures == CONNECT_ATTEMPTS:
                                raise
                    waiting.reschedule(deadline)
                    await asyncio.sleep(SLOT_RETRY)
                raise TimeoutError
        except TimeoutError as ex:
            raise BackendException("no Bluetooth connection in time") from ex

    async def async_get_connection(self):
        # TEST (eq3-firmware-mod HA191): reuse the open link; connecting again forces
        # habluetooth's fast connection preset on every poll.
        if self._conn is not None and self._conn.is_connected:
            return self._conn
        if self._adapter == Adapter.AUTO:
            self._ble_device = bluetooth.async_ble_device_from_address(
                self._hass, self._mac, connectable=True
            )
            if self._ble_device == None:
                raise Exception("Device not found")
            # Home Assistant's client picks the adapter or proxy itself.
            client_class = BleakClient
        else:
            device_advertisement_datas = sorted(
                self._scanner_devices(),
                key=lambda device_advertisement_data: device_advertisement_data.advertisement.rssi
                or NO_RSSI_VALUE,
                reverse=True,
            )
            if len(device_advertisement_datas) == 0:
                raise Exception("Device not found")
            d_and_a = device_advertisement_datas[
                self._round_robin % len(device_advertisement_datas)
                if self._adapter == Adapter.LOCAL
                else 0
            ]
            self.rssi = d_and_a.advertisement.rssi
            self._ble_device = d_and_a.ble_device
            # The plain bleak client connects through the adapter of this device entry.
            client_class = cast(type[BleakClient], BleakClient.__bases__[0])

        # One attempt, as _async_connect makes the next one after the others had their turn.
        self._conn = await establish_connection(
            client_class=client_class,
            device=self._ble_device,
            name=self._name,
            disconnected_callback=lambda client: self._on_connection_event(),
            max_attempts=1,
            # A saved GATT layout breaks the thermostat after a firmware update: always discover.
            use_services_cache=False,
        )

        self._on_connection_event()

        if self._conn.is_connected:
            _LOGGER.debug("[%s] Connected", self._name)
        else:
            raise BackendException("Can't connect")
        return self._conn

    def _received(self, data: bytearray) -> None:
        if data[:2] == REFUSAL:
            self._refused = True
        self._notify_event.set()
        self._callback(data)

    async def on_notification(self, handle: BleakGATTCharacteristic, data: bytearray):
        """Handle Callback from a Bluetooth (GATT) request."""
        if PROP_NTFY_UUID == handle.uuid:
            self._received(data)
        else:
            _LOGGER.error(
                "[%s] wrong charasteristic: %s, %s",
                self._name,
                handle.handle,
                handle.uuid,
            )

    async def on_sealed_notification(self, handle: BleakGATTCharacteristic, data: bytearray):
        """Replies on the encrypted channel. The radio's own messages there arrive in the clear."""
        raw = bytes(data)
        # The answer to 56, this connection's nonce: 8 random bytes (ulp_rand) in the clear, so any
        # first byte, 0x55 included. Nothing else comes on this channel before the first sealed
        # command: the radio sends replies on the channel of the last command.
        if (
            self._nonce_waiter is not None
            and not self._nonce_waiter.done()
            and len(raw) == sealed.NONCE_LEN
        ):
            self._nonce_waiter.set_result(raw)
            return
        if self._session is None or self._sealed_key is None or not sealed.is_sealed(raw):
            _LOGGER.debug("[%s] encrypted channel, not a sealed reply: %s", self._name, raw.hex())
            return
        try:
            plain, counter, more = sealed.open_reply(self._sealed_key, self._session, raw)
        except InvalidTag:
            self._reassembler.reset()
            _LOGGER.warning("[%s] a reply on the encrypted channel did not open", self._name)
            return
        whole = self._reassembler.push(plain, counter, more)
        if whole is not None:
            self._received(bytearray(whole))

    async def _async_open_sealed(self, conn) -> None:
        """Once per link: listen on the encrypted channel and ask for its session nonce."""
        if conn.services.get_characteristic(sealed.ENC_WRITE_UUID) is None:
            raise NoEncryptedChannel(
                "the thermostat has no encrypted channel: it is not on the 2.0x firmware, "
                "or the saved GATT layout is stale"
            )
        await conn.start_notify(sealed.ENC_NOTIFY_UUID, self.on_sealed_notification)
        self._nonce_waiter = self._hass.loop.create_future()
        try:
            try:
                await conn.write_gatt_char(sealed.ENC_WRITE_UUID, sealed.NONCE_REQUEST, response=True)
            except Exception as ex:
                # Refused only with no key on the thermostat, or a handle from a stale layout.
                if any(s in str(ex) for s in STALE_LAYOUT_ERRORS):
                    raise NoEncryptedChannel(
                        "the thermostat holds no encryption key (or the saved GATT layout is stale)"
                    ) from ex
                raise
            nonce = await asyncio.wait_for(self._nonce_waiter, REQUEST_TIMEOUT)
        finally:
            self._nonce_waiter = None
        self._session, self._seq = nonce, 0
        self._reassembler.reset()
        self._sealed_conn = conn
        self._missing_channel_cleared = False
        _LOGGER.debug("[%s] encrypted channel open, no pairing needed", self._name)

    async def _async_sealed_write(self, conn, frame: bytes) -> None:
        try:
            await conn.write_gatt_char(sealed.ENC_WRITE_UUID, frame, response=True)
        except Exception as ex:
            # The nonce request went through, so the handles are right: a refusal now means a wrong
            # key, which bleak reports as an invalid handle (PROTOCOL.md, section 6).
            if any(s in str(ex) for s in STALE_LAYOUT_ERRORS):
                raise EncryptionKeyRefused(
                    "the thermostat refused the encryption key: it holds another key"
                ) from ex
            raise

    async def _async_send_sealed(self, conn, key: bytes, value: bytes) -> None:
        # The nonce and the radio's replay counter belong to the connection, not to the key: the
        # radio draws a nonce once per connection and accepts only a rising seq, so a key change on
        # an open link keeps both.
        self._sealed_key = key
        if self._sealed_conn is not conn:
            await self._async_open_sealed(conn)
        self._seq = (self._seq + 1) & 0xFFFF
        for frame in sealed.seal(key, self._session, self._seq, bytes(value)):
            await self._async_sealed_write(conn, frame)

    @property
    def updating(self) -> bool:
        return self._updating

    def raise_if_updating(self) -> None:
        if self._updating:
            raise HomeAssistantError(f"{self._name}: its firmware is being updated. Try again afterwards")

    @asynccontextmanager
    async def async_own_links(self):
        """For a firmware update: gives a function that opens a new link. Other requests fail at once."""
        self.raise_if_updating()
        self._updating = True

        async def connect() -> BleakClient:
            await self._async_drop_link()
            if self._has_place:
                await self._async_wait_until_back()
            await self.throw_if_terminating()
            await self._async_connect(self.deadline(RECONNECT_TIMEOUT if self._has_place else None))
            self._has_place = True
            return self._conn

        try:
            async with self._lock:
                self._cancel_idle()
                try:
                    yield connect
                finally:
                    await self._async_drop_link()
        finally:
            self._updating = self._has_place = False
            self._hass.data[UPDATE_MOVED] = self._hass.loop.time()

    async def _async_wait_until_back(self) -> None:
        """After a restart or a broken link no adapter may see it for a while, and a connect fails at once."""
        end = self.deadline(RECONNECT_TIMEOUT)
        while not self._scanner_devices() and self._hass.loop.time() < end and not self._terminate_event.is_set():
            await asyncio.sleep(SLOT_RETRY)

    @asynccontextmanager
    async def async_turn_to_update(self):
        """Left once the first link is up: as many updates at once as there are connection slots.

        The link ends when the Bluetooth chip restarts, or breaks. An update that has to link again goes
        before the new ones: until then its thermostat may not heat. While it waits here, the thermostat
        takes other commands.
        """
        asked = self._hass.loop.time()
        async with self._hass.data.setdefault(UPDATE_START, asyncio.Lock()):
            while True:
                await self.throw_if_terminating()
                left = max(asked, self._hass.data.get(UPDATE_MOVED, 0)) + TURN_LIMIT - self._hass.loop.time()
                if left <= 0:
                    raise HomeAssistantError(f"{self._name}: no free Bluetooth connection. Nothing was changed")
                try:
                    async with asyncio.timeout(min(left, 60)):  # then look again whether another one ended
                        await self._async_wait_for_slot()
                except TimeoutError:
                    continue
                if not any(conn._has_place and not conn.is_connected for conn in self._all):
                    break
                await asyncio.sleep(SLOT_RETRY)
            self._hass.data[UPDATE_MOVED] = self._hass.loop.time()
            yield

    async def async_own_request(self, value) -> None:
        """A command inside async_own_links, on its link if that is still up."""
        if await self._async_make_request_once(value, self.deadline()):
            raise CommandRefused(self._name)

    async def async_read(self, uuid: str) -> bytes:
        """Read a characteristic."""
        self.raise_if_updating()
        async with self._lock:
            self._cancel_idle()
            try:
                await self.throw_if_terminating()
                conn = await self._async_connect(self.deadline())
                await self.throw_if_terminating()  # unloaded meanwhile: nothing would close the link
                async with asyncio.timeout(REQUEST_TIMEOUT):
                    return bytes(await conn.read_gatt_char(uuid))
            except Exception:
                await self._async_drop_link()  # it may be half-working, as in _async_make_request_once
                raise
            finally:
                if not self._terminate_event.is_set():
                    self._arm_idle()

    def deadline(self, wait: float | None = None) -> float:
        """Until when a request made now may wait for its connection."""
        return self._hass.loop.time() + (CONNECT_TIMEOUT if wait is None else wait)

    async def async_make_request(self, value, deadline: float | None = None):
        """Write a GATT Command with callback - not utf-8.

        value may be a function that gives the bytes: called once the link is up, for a command that
        must not be older than the wait for it (the clock). deadline: from deadline(), taken when
        the command was asked for, so that the wait for earlier ones counts too.

        Raises CommandRefused if the thermostat refuses it. A status push could end the request before
        a refusal comes, but in the states where it refuses the thermostat pushes nothing.
        """
        self.raise_if_updating()
        if deadline is None:
            deadline = self.deadline()
        async with self._lock:  # only one concurrent request per thermostat
            self._cancel_idle()
            try:
                # A command damaged on its way gets the same answer as a refused one: once more, before
                # any other command, to be sure.
                if await self._async_make_request_once(value, deadline):
                    if await self._async_make_request_once(value, deadline):
                        raise CommandRefused(self._name)
            finally:
                if not self._terminate_event.is_set():
                    self._arm_idle()
                self._on_connection_event()

    async def async_clear_stale_layout(self, error: Exception) -> bool:
        """Whether the error came from a saved GATT layout, which is then cleared."""
        if stale := any(s in str(error) for s in STALE_LAYOUT_ERRORS):
            await self._async_clear_gatt_cache()
        return stale

    async def _async_clear_gatt_cache(self):
        """Forget the saved attribute table, on the live link where possible.

        Home Assistant's client clears its own copy and, through an ESPHome proxy that supports it,
        the proxy's copy -- that part needs the link still up, which is why this runs before the
        disconnect. The raw BlueZ client used for a fixed adapter has no such method; the library's
        address-based call removes BlueZ's copy instead.
        """
        conn = self._conn
        try:
            if conn is not None and hasattr(conn, "clear_cache"):
                cleared = await conn.clear_cache()
            else:
                cleared = await clear_bluez_cache(self._mac)
        except Exception as err:  # noqa: BLE001
            cleared = f"failed: {err}"
        _LOGGER.warning(
            "[%s] the saved GATT layout of this thermostat may be stale; cleared it (%s). "
            "The next connection discovers the layout again",
            self._name,
            cleared,
        )

    async def _async_clear_cache_for_missing_channel(self):
        """A missing encrypted channel may be a stale layout: clear it once, not on every request.

        Usually it is not one (the thermostat holds no key, or its radio is not on 2.0x), and then
        clearing again on each request would only cost a discovery and a misleading warning.
        """
        if not self._missing_channel_cleared:
            self._missing_channel_cleared = True
            await self._async_clear_gatt_cache()

    async def _async_make_request_once(self, value, deadline) -> bool:
        """One try. Only the connect is tried again (_async_connect). True if it was refused."""
        try:
            await self.throw_if_terminating()
            conn = await self._async_connect(deadline)
            await self.throw_if_terminating()  # unloaded meanwhile: nothing would close the link
            if callable(value):
                value = value()
            self._notify_event.clear()
            self._refused = False
            if value != "ONLY CONNECT":
                # With a key the command goes over the encrypted channel, which needs no pairing
                # (it works even when the thermostat demands a PIN); without one, as plain text.
                key = self._encryption_key()
                sent = False
                if key and self._plain_for != (conn, key.key):
                    try:
                        await self._async_send_sealed(conn, key.key, value)
                        sent = True
                    except (EncryptionKeyRefused, NoEncryptedChannel) as ex:
                        if key.required:
                            raise
                        if isinstance(ex, NoEncryptedChannel):
                            await self._async_clear_cache_for_missing_channel()
                        # A key only BTHome has: the user did not ask this integration to encrypt.
                        log = _LOGGER.debug if self._warned_key == key.key else _LOGGER.warning
                        log(
                            "[%s] %s. The key comes from BTHome; sending commands without "
                            "encryption",
                            self._name,
                            ex,
                        )
                        self._warned_key = key.key
                        self._plain_for = (conn, key.key)
                if not sent:
                    if getattr(self, "_notify_conn", None) is not conn:  # once per link
                        await conn.start_notify(PROP_NTFY_UUID, self.on_notification)
                        self._notify_conn = conn
                    await conn.write_gatt_char(PROP_WRITE_UUID, value, response=True)
                await asyncio.wait_for(self._notify_event.wait(), REQUEST_TIMEOUT)
            return self._refused and value[0] in REFUSABLE
        except Exception as ex:
            await self.throw_if_terminating()
            # While the link is still up (see the method). A refused key is not a stale layout.
            if isinstance(ex, NoEncryptedChannel):
                await self._async_clear_cache_for_missing_channel()
            elif not isinstance(ex, EncryptionKeyRefused) and any(s in str(ex) for s in STALE_LAYOUT_ERRORS):
                await self._async_clear_gatt_cache()
            # A failed request must not leave a half-working link that the next request would reuse.
            await self._async_drop_link()
            # With several local adapters, the next request uses the next one.
            self._round_robin += 1
            _LOGGER.debug("[%s] request failed: %s", self._name, ex, exc_info=True)
            raise

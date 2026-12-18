"""
Bleak connection backend.
This creates a new event loop that is used to integrate bleak's
asyncio functions to synchronous architecture of python-eq3bt.
"""
import asyncio
import logging

from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak_retry_connector import NO_RSSI_VALUE, establish_connection
from bleak_retry_connector import clear_cache as clear_bluez_cache
from ...const import Adapter
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant

from . import BackendException
from typing import cast

from bleak.backends.device import BLEDevice

REQUEST_TIMEOUT = 5
CONNECT_ATTEMPTS = 2
# Keep the link this many seconds after the last request, then disconnect: a burst of changes (a
# schedule, a few clicks on the target) shares one connect, and an idle thermostat holds no link
# (a held link costs battery and halves the advert rate a scanner receives).
IDLE_DISCONNECT = 5
# A request refused with one of these right after a connect means the client wrote a handle the
# thermostat no longer has: the attribute table BlueZ (or an ESPHome proxy, in its flash) saved before
# the thermostat's firmware changed. That request fails; the saved table is cleared, so the next
# request discovers the layout again.
STALE_LAYOUT_ERRORS = ("Invalid handle", "Illegal parameter", "ATT error: 0x01")

# Handles in linux and BTProxy are off by 1. Using UUIDs instead for consistency
PROP_WRITE_UUID = "3fa4585a-ce4a-3bad-db4b-b8df8179ea09"
PROP_NTFY_UUID = "d0e8434d-cd29-0996-af41-6c90f4e0eb2a"

# bleak backends are very loud on debug, this reduces the log spam when using --debug
# logging.getLogger("bleak.backends").setLevel(logging.WARNING)

_LOGGER = logging.getLogger(__name__)


class BleakConnection:
    """Representation of a BTLE Connection."""

    def __init__(
        self,
        mac: str,
        name: str,
        adapter: str,
        hass: HomeAssistant,
        callback,
    ):
        """Initialize the connection."""
        self._mac = mac
        self._name = name
        self._adapter = adapter
        self._hass = hass
        self._callback = callback
        self._notify_event = asyncio.Event()
        self._terminate_event = asyncio.Event()
        self.rssi = None
        self._lock = asyncio.Lock()
        self._conn: BleakClient | None = None
        self._ble_device: BLEDevice | None = None
        self._connection_callbacks = []
        self._round_robin = 0
        self._idle_handle = None  # TEST HA205: pending idle disconnect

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
        # TEST HA205: an idle link was left open on unload/reload, holding the thermostat.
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

    async def _async_idle_disconnect(self, handle):
        async with self._lock:  # never in the middle of a request
            if self._idle_handle is not handle:
                return  # a request came while this waited for the lock, and armed a new timer
            self._idle_handle = None
            if self._conn is not None and self._conn.is_connected:
                _LOGGER.debug("[%s] idle %s s, disconnecting", self._name, IDLE_DISCONNECT)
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
                bluetooth.async_scanner_devices_by_address(
                    hass=self._hass,
                    address=self._mac,
                    connectable=True
                ),
                key=lambda device_advertisement_data: device_advertisement_data.advertisement.rssi
                or NO_RSSI_VALUE,
                reverse=True,
            )
            if self._adapter == Adapter.LOCAL:
                if len(device_advertisement_datas) == 0:
                    raise Exception("Device not found")
                d_and_a = device_advertisement_datas[
                    self._round_robin % len(device_advertisement_datas)
                ]
            else:  # adapter is e.g /org/bluez/hci0
                list = [
                    x
                    for x in device_advertisement_datas
                    if (d := x.ble_device.details)
                    and d.get("props", {}).get("Adapter") == self._adapter
                ]
                if len(list) == 0:
                    raise Exception("Device not found")
                d_and_a = list[0]
            self.rssi = d_and_a.advertisement.rssi
            self._ble_device = d_and_a.ble_device
            # The plain bleak client connects through the adapter of this device entry.
            client_class = cast(type[BleakClient], BleakClient.__bases__[0])

        # The connection is retried here, the same way on every adapter.
        self._conn = await establish_connection(
            client_class=client_class,
            device=self._ble_device,
            name=self._name,
            disconnected_callback=lambda client: self._on_connection_event(),
            max_attempts=CONNECT_ATTEMPTS,
            # A saved GATT layout breaks the thermostat after a firmware update: always discover.
            use_services_cache=False,
        )

        self._on_connection_event()

        if self._conn.is_connected:
            _LOGGER.debug("[%s] Connected", self._name)
        else:
            raise BackendException("Can't connect")
        return self._conn

    async def on_notification(self, handle: BleakGATTCharacteristic, data: bytearray):
        """Handle Callback from a Bluetooth (GATT) request."""
        if PROP_NTFY_UUID == handle.uuid:
            self._notify_event.set()
            self._callback(data)
        else:
            _LOGGER.error(
                "[%s] wrong charasteristic: %s, %s",
                self._name,
                handle.handle,
                handle.uuid,
            )

    async def async_make_request(self, value):
        """Write a GATT Command with callback - not utf-8."""
        async with self._lock:  # only one concurrent request per thermostat
            self._cancel_idle()
            try:
                await self._async_make_request_once(value)
            finally:
                if not self._terminate_event.is_set():
                    self._arm_idle()
                self._on_connection_event()

    async def _async_clear_gatt_cache(self):
        """TEST HA194: forget the saved attribute table, on the live link where possible.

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
            "[%s] the saved GATT layout of this thermostat is stale; cleared it (%s). "
            "This request failed; the next one discovers the layout again",
            self._name,
            cleared,
        )

    async def _async_make_request_once(self, value):
        """One try. Home Assistant's Bluetooth stack already retries the connection itself."""
        try:
            await self.throw_if_terminating()
            conn = await self.async_get_connection()
            self._notify_event.clear()
            if value != "ONLY CONNECT":
                if getattr(self, "_notify_conn", None) is not conn:  # once per link
                    await conn.start_notify(PROP_NTFY_UUID, self.on_notification)
                    self._notify_conn = conn
                await conn.write_gatt_char(PROP_WRITE_UUID, value, response=True)
                await asyncio.wait_for(self._notify_event.wait(), REQUEST_TIMEOUT)
        except Exception as ex:
            await self.throw_if_terminating()
            # While the link is still up (see the method).
            if any(s in str(ex) for s in STALE_LAYOUT_ERRORS):
                await self._async_clear_gatt_cache()
            # A failed request must not leave a half-working link that the next request would reuse.
            await self._async_drop_link()
            # With several local adapters, the next request uses the next one.
            self._round_robin += 1
            _LOGGER.debug("[%s] request failed: %s", self._name, ex, exc_info=True)
            raise

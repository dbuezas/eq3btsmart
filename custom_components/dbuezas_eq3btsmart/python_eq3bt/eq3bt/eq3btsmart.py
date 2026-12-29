"""
Support for eq3 Bluetooth Smart thermostats.

All temperatures in Celsius.

To get the current state, update() has to be called for powersaving reasons.
Schedule needs to be requested with query_schedule() before accessing for similar reasons.
"""

import asyncio
import codecs
import logging
import struct
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from enum import IntEnum

from construct import Byte

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from . import flash
from . import settings as cfg
from . import week as week_codec
from .settings import Access, Name, Settings
from .structures import AwayDataAdapter, DeviceId, Schedule, Status

_LOGGER = logging.getLogger(__name__)

PROP_ID_QUERY = 0
PROP_ID_RETURN = 1
PROP_INFO_QUERY = 3
PROP_INFO_RETURN = 2
PROP_COMFORT_ECO_CONFIG = 0x11
PROP_OFFSET = 0x13
PROP_WINDOW_OPEN_CONFIG = 0x14
PROP_SCHEDULE_QUERY = 0x20
PROP_SCHEDULE_RETURN = 0x21
PROP_WINDOW_OPEN = 0x30

PROP_MODE_WRITE = 0x40
PROP_TEMPERATURE_WRITE = 0x41
PROP_COMFORT = 0x43
PROP_ECO = 0x44
PROP_BOOST = 0x45
PROP_LOCK = 0x80

EQ3BT_AWAY_TEMP = 12.0
EQ3BT_MIN_TEMP = 5.0
EQ3BT_MAX_TEMP = 29.5
EQ3BT_OFF_TEMP = 4.5
EQ3BT_ON_TEMP = 30.0
EQ3BT_MIN_OFFSET = -3.5
EQ3BT_MAX_OFFSET = 3.5


UI_RUNNING = 4  # ui state of a status: any other is a start-up phase or a fault screen
RADIO_SILENCES = 3  # scans in a row without the radio's answer before it is taken for eQ-3's
UPDATE_TRIES = 3  # of the whole update
UPDATE_RETRY = 10  # seconds before the next one
STEP_TRIES = 5  # of each step before and after the transfers
STEP_RETRY = 5
PIN_OFF, BROKE_OFF = "pin_off", "update_broke_off"  # notes for the owner
RADIO_RESTART = 10  # seconds the Bluetooth chip takes to start its new image
REPLY_TIMEOUT = 5  # seconds for a command's own answer, after the request itself


class NoAnswer(HomeAssistantError, TimeoutError):
    """A HomeAssistantError, so that an automation can go on after it (continue_on_error)."""


def _status_query() -> bytes:
    """The status read, which also sets the clock."""
    time = datetime.now()
    return struct.pack(
        "BBBBBBB",
        PROP_INFO_QUERY,
        time.year % 100,
        time.month,
        time.day,
        time.hour,
        time.minute,
        time.second,
    )


def _radio_version(app_info) -> str:
    """Product id (2 bytes), major, minor."""
    return f"{app_info[2]}.{app_info[3]}"


def _is_status_reply(data) -> bool:
    return data[0] == PROP_INFO_RETURN and data[1] == 1


def _is_info_reply(data) -> bool:
    """01 <version> 00 00 <serial>. A 2.0x answer also starts with 01 and is padded with zeros to the
    same 15 bytes (PROTOCOL.md, "What comes back"); the serial is text, never zero."""
    return len(data) >= 5 and data[0] == PROP_ID_RETURN and data[2] == 0 and data[3] == 0 and data[4] >= 0x30


class Mode(IntEnum):
    """Thermostat modes."""

    Unknown = -1
    Off = 0
    On = 1
    Auto = 2
    Manual = 3


class TemperatureException(Exception):
    """Temperature out of range error."""

    pass


# pylint: disable=too-many-instance-attributes
class Thermostat:
    """Representation of a EQ3 Bluetooth Smart thermostat."""

    def __init__(
        self,
        mac: str,
        name: str,
        adapter: str,
        hass: HomeAssistant,
        encryption_key=lambda: None,
    ):
        """Initialize the thermostat."""

        self.name = name
        self._status = None
        self._presets = None
        self._device_data = None
        self.radio_version: str | None = None  # the Bluetooth chip's own, as "5.3"
        self._schedule = {}
        # The week as last seen, from every schedule answer and every write, whichever path sent
        # them (the card, the set_schedule action, the Fetch Schedule button): day name -> periods.
        self.known_week: dict[str, list[dict]] = {}
        self.known_week_at: str | None = None
        self._week_callbacks = []
        self._broadcast = {}  # values that changed over BTHome after the last status
        # Only in the broadcast, never in a status:
        self.battery_voltage: float | None = None
        self.link_taken: bool | None = None  # some client holds the link (2.01 and later)
        self._button_callbacks: list = []
        self.screen: bytes | None = None  # the 13 segment bytes of the last screen frame
        self._screen_callbacks: list = []
        self._screen_until = 0.0  # its changes are expected on the open link, in loop time
        self.room_temperature: float | None = None
        # None without BTHome sensors, as on stock firmware.
        self.advertising: bool | None = None
        self._may_run_new = False  # an update ended with its last part sent
        self._last_read_ok = False
        self.default_away_hours: float = 30 * 24
        self.default_away_temp: float = EQ3BT_AWAY_TEMP
        # The 2.0x firmware's settings, each as the thermostat last answered (None until read).
        self.settings: Settings | None = None
        self.access: Access | None = None
        self.adv_interval: int | None = None
        self.auto_lock: int | None = None
        self.adv_name: Name | None = None
        # One 2.0x exchange at a time: a read-modify-write must not interleave with another, and
        # two waiters for the same answer would both take the first one.
        self._exchange = asyncio.Lock()
        self._deadline: float | None = None  # of the exchange that runs, for its connection slot
        self._waiters: list = []  # (match, future): commands waiting for their own answer
        self._radio_asked_after: datetime | None = None
        self._radio_silences = 0  # the radio was silent: ask again after

        from .bleakconnection import BleakConnection

        self._on_update_callbacks = []
        self._conn = BleakConnection(
            mac=mac,
            name=name,
            adapter=adapter,
            hass=hass,
            callback=self.handle_notification,
            encryption_key=encryption_key,
            in_use=lambda: bool(self._waiters) or hass.loop.time() < self._screen_until,
        )

    async def async_wait_until_seen(self, timeout: float) -> None:
        await self._conn.async_wait_until_seen(timeout)

    def register_update_callback(self, on_update):
        self._on_update_callbacks.append(on_update)
        return lambda: self._on_update_callbacks.remove(on_update)

    def _notify(self):
        for callback in self._on_update_callbacks:
            callback()

    def handle_broadcast(self, name: str, value):
        """Take a value that changed in the BTHome broadcast."""
        self.advertising = True
        if name == "room":
            self.room_temperature = value
        elif name == "voltage":
            self.battery_voltage = value
        elif name == "taken":
            self.link_taken = value
        elif name == "mode":
            self._broadcast["manual"] = value == 1
            self._broadcast["away"] = value == 2
        elif name == "unlocked":
            self._broadcast["locked"] = not value
        elif name == "valve":
            self._broadcast["valve"] = int(value)
        else:
            self._broadcast[name] = value
        self._notify()

    def register_button_callback(self, on_button):
        """on_button(control, event_type, properties) for a press or a turn of the wheel."""
        self._button_callbacks.append(on_button)
        return lambda: self._button_callbacks.remove(on_button)

    def handle_button(self, control: str, event_type: str, properties: dict | None):
        """A button or the wheel, as the broadcast reports it (PROTOCOL.md 3, set C)."""
        for on_button in self._button_callbacks:
            on_button(control, event_type, properties or {})

    @property
    def available(self) -> bool:
        if self.advertising is None:
            return self._last_read_ok
        return self.advertising and self.target_temperature != -1

    @property
    def read_ok(self) -> bool:
        """The last read of its status worked."""
        return self._last_read_ok

    def handle_read_failed(self):
        self._last_read_ok = False
        self._notify()

    def handle_unavailable(self):
        """BTHome no longer hears the thermostat."""
        if self.advertising:
            self.advertising = False
            self._notify()

    def _latest(self, name, from_status):
        """Return the broadcast value if it changed after the last status."""
        if name in self._broadcast:
            return self._broadcast[name]
        return self._status and from_status(self._status)

    def shutdown(self):
        self._conn.shutdown()

    def _verify_temperature(self, temp):
        """Verifies that the temperature is valid.
        :raises TemperatureException: On invalid temperature.
        """
        if temp < EQ3BT_MIN_TEMP or temp > EQ3BT_MAX_TEMP:
            raise TemperatureException(
                "Temperature {} out of range [{}, {}]".format(
                    temp, EQ3BT_MIN_TEMP, EQ3BT_MAX_TEMP
                )
            )

    def parse_schedule(self, data):
        """Parses the device sent schedule."""
        sched = Schedule.parse(data)
        if sched == None:
            raise Exception("Parsed empty schedule data")
        _LOGGER.debug("[%s] Got schedule data for day '%s'", self.name, sched.day)

        return sched

    def handle_notification(self, data: bytearray):
        """Handle Callback from a Bluetooth (GATT) request."""
        _LOGGER.debug("[%s] Received notification from the device.", self.name)
        updated = True
        if _is_status_reply(data):
            _LOGGER.debug("[%s] Got status: %s", self.name, codecs.encode(data, "hex"))
            status = Status.parse(data)
            assert status
            _LOGGER.debug("[%s] Parsed status: %s", self.name, status)
            if status.ui_state == UI_RUNNING:
                self._status = status
                self._last_read_ok = True  # the status, and only it, is what "read" means
                self._presets = status.presets
                self._broadcast = {}
            else:
                updated = False  # its target and mode may not be set yet: keep the last ones

        elif data[0] == PROP_SCHEDULE_RETURN:
            # A group read echoes the group byte (7-9), not the day it answered for: not learned.
            if len(data) >= 16 and data[1] < 7:
                self._learn_day(data)
            # For the Fetch Schedule button. A day can hold bytes this parser cannot take (a stray
            # time past 24:00): that must not keep the answer from the one waiting for it.
            try:
                parsed = self.parse_schedule(data)
                self._schedule[parsed.day] = parsed
            except Exception as ex:  # noqa: BLE001
                _LOGGER.debug("[%s] schedule answer not parsed: %s", self.name, ex)

        elif cfg.is_screen_reply(data):
            # Before the info reply, which also starts with 01 and is as long. Up to two a second
            # while a lease runs: they go only to the screen's watchers, not to every entity.
            self.screen = bytes(data[2 : 2 + cfg.SCREEN_BYTES])
            updated = False
            for on_screen in list(self._screen_callbacks):
                on_screen(self.screen)

        elif cfg.is_settings_reply(data):
            self.settings = Settings.parse(data)
        elif cfg.is_adv_interval_reply(data):
            self.adv_interval = data[2]
        elif cfg.is_auto_lock_reply(data):
            self.auto_lock = data[2]
        elif cfg.is_access_reply(data):
            self.access = Access.parse(data)
        elif cfg.is_name_reply(data):
            self.adv_name = Name.parse(data)

        # 01 <version> 00 00 <serial>. A 2.0x answer also starts with 01 and is padded with zeros to
        # the same 15 bytes (PROTOCOL.md, "What comes back"); the serial is text, never zero.
        elif _is_info_reply(data):
            self._device_data = DeviceId.parse(data)
            _LOGGER.debug("[%s] Parsed device data: %s", self.name, self._device_data)

        else:
            updated = False
            _LOGGER.debug(
                "[%s] Unknown notification %s (%s)",
                self.name,
                data[0],
                codecs.encode(data, "hex"),
            )
        for match, future in self._waiters:
            if not future.done() and match(data):
                future.set_result(bytes(data))
        if updated:
            self._notify()

    async def async_query_id(self):
        """Query device identification information, e.g. the serial number."""
        _LOGGER.debug("[%s] Querying id..", self.name)
        value = struct.pack("B", PROP_ID_QUERY)
        await self._conn.async_make_request(value)
        _LOGGER.debug("[%s] Finished Querying id..", self.name)

    async def async_update(self):
        """Update the data from the thermostat. Always sets the current time."""
        _LOGGER.debug("[%s] Querying the device..", self.name)
        await self._conn.async_make_request(_status_query)

    async def async_query_schedule(self, day):
        _LOGGER.debug("[%s] Querying schedule..", self.name)

        if day < 0 or day > 6:
            _LOGGER.error("[%s] Invalid day: %s", self.name, day)

        value = struct.pack("BB", PROP_SCHEDULE_QUERY, day)

        await self._conn.async_make_request(value)

    @property
    def schedule(self):
        """Returns previously fetched schedule.
        :return: Schedule structure or None if not fetched.
        """
        return self._schedule

    def _learn_day(self, data: bytes) -> None:
        """Keep a day of the week from a `21` answer."""
        name = {v: k for k, v in week_codec.DAYS.items()}[data[1]]
        self.known_week[name] = week_codec.decode_day(data)
        self._week_changed()

    def _learn_written(self, data: bytes) -> None:
        """Keep the days an acknowledged `10` write stored: one day, or a group of them."""
        periods = week_codec.decode_day(data)
        names = {v: k for k, v in week_codec.DAYS.items()}
        for day in week_codec.GROUP_DAYS.get(data[1], [data[1]]):
            self.known_week[names[day]] = [dict(p) for p in periods]
        self._week_changed()

    def _week_changed(self) -> None:
        for callback in list(self._week_callbacks):
            callback()

    def register_week_callback(self, callback):
        self._week_callbacks.append(callback)
        return lambda: self._week_callbacks.remove(callback)

    async def async_set_schedule(self, day, hours):
        _LOGGER.debug(
            "[%s] Setting schedule day=[%s], hours=[%s]", self.name, day, hours
        )

        """Sets the schedule for the given day."""
        data = Schedule.build(
            {
                "cmd": "write",
                "day": day,
                "hours": hours,
            }
        )
        # Only an acknowledged write is the thermostat's week (02 02 <day>, on eQ-3's firmware too).
        async with self._exclusive():
            await self._async_ask(data, week_codec.is_write_ack)
        self._learn_written(data)

        parsed = self.parse_schedule(data)
        self._schedule[parsed.day] = parsed
        self._notify()

    @property
    def target_temperature(self):
        """Return the temperature we try to reach."""
        target = self._latest("target", lambda status: status.target_temp)
        return -1 if target is None else target

    async def async_set_target_temperature(self, temperature):
        """Set new target temperature."""
        dev_temp = int(temperature * 2)
        if temperature == EQ3BT_OFF_TEMP or temperature == EQ3BT_ON_TEMP:
            dev_temp |= 0x40
            value = struct.pack("BB", PROP_MODE_WRITE, dev_temp)
        else:
            self._verify_temperature(temperature)
            value = struct.pack("BB", PROP_TEMPERATURE_WRITE, dev_temp)

        await self._conn.async_make_request(value)

    @property
    def mode(self):
        """Return the current operation mode"""
        manual = self._latest("manual", lambda status: status.mode.MANUAL)
        if manual is None:
            return Mode.Unknown
        if self.target_temperature == EQ3BT_OFF_TEMP:
            return Mode.Off
        if self.target_temperature == EQ3BT_ON_TEMP:
            return Mode.On
        if manual:
            return Mode.Manual
        return Mode.Auto

    async def async_set_mode(self, mode):
        """Set the operation mode."""
        _LOGGER.debug("[%s] Setting new mode: %s", self.name, mode)

        if mode == Mode.Off:
            return await self.async_set_target_temperature(EQ3BT_OFF_TEMP)
        if mode == Mode.On:
            return await self.async_set_target_temperature(EQ3BT_ON_TEMP)
        if mode == Mode.Auto:
            return await self._async_set_mode(0)
        if mode == Mode.Manual:

            def manual() -> bytes:  # with the target at the time of sending: an earlier command may set it
                temperature = max(
                    min(self.target_temperature, EQ3BT_MAX_TEMP), EQ3BT_MIN_TEMP
                )
                return struct.pack("BB", PROP_MODE_WRITE, 0x40 | int(temperature * 2))

            return await self._conn.async_make_request(manual)

    @property
    def away(self) -> bool | None:
        """Returns True if the thermostat is in boost mode."""
        return self._latest("away", lambda status: status.mode.AWAY)

    @property
    def away_end(self) -> datetime | None:
        # Not broadcast: known only if the status was read while away.
        return self._status.away if self._status and self._status.mode.AWAY else None

    async def async_set_away_until(self, away_end: datetime, temperature: float):
        """Sets away mode with default temperature."""

        # rounding
        away_end = away_end + timedelta(minutes=15)
        away_end = away_end - timedelta(minutes=away_end.minute % 30)

        _LOGGER.debug(
            "[%s] Setting away until %s, temp %s", self.name, away_end, temperature
        )
        adapter = AwayDataAdapter(Byte[4])  # type: ignore
        packed = adapter.build(away_end)

        await self._async_set_mode(0x80 | int(temperature * 2), packed)

    async def async_set_away(self, away: bool):
        """Sets away mode with default temperature."""
        if not away:
            _LOGGER.debug("[%s] Disabling away, going to auto mode.", self.name)
            return await self._async_set_mode(0x00)

        away_end = datetime.now() + timedelta(hours=self.default_away_hours)

        await self.async_set_away_until(away_end, self.default_away_temp)

    async def _async_set_mode(self, mode, payload=None):
        value = struct.pack("BB", PROP_MODE_WRITE, mode)
        if payload:
            value += payload
        await self._conn.async_make_request(value)

    @property
    def boost(self) -> bool | None:
        """Returns True if the thermostat is in boost mode."""
        return self._latest("boost", lambda status: status.mode.BOOST)

    async def async_set_boost(self, boost):
        """Sets boost mode."""
        _LOGGER.debug("[%s] Setting boost mode: %s", self.name, boost)
        value = struct.pack("BB", PROP_BOOST, bool(boost))
        await self._conn.async_make_request(value)

    @property
    def valve_state(self) -> int | None:
        """Returns the valve state. Probably reported as percent open."""
        return self._latest("valve", lambda status: status.valve)

    @property
    def window_open(self) -> bool | None:
        """Returns True if the thermostat reports a open window
        (detected by sudden drop of temperature)"""
        return self._latest("window_open", lambda status: status.mode.WINDOW)

    @property
    def window_command_answers(self) -> bool:
        """Before 2.03 a lost command to open or close the window looked like one that worked."""
        return self._device_data is not None and self._device_data.version >= 203

    async def async_set_window_open(self, window_open: bool):
        """Tell the thermostat that a window was opened or closed, as an external sensor sees it."""
        _LOGGER.debug("[%s] Setting window open: %s", self.name, window_open)
        async with self._exclusive():
            await self._async_ask(
                struct.pack("BB", PROP_WINDOW_OPEN, window_open),
                # Not a status push from just before the command, which still has the old state.
                lambda d: _is_status_reply(d) and bool(Status.parse(d).mode.WINDOW) == window_open,
            )

    async def async_window_open_config(self, temperature, duration):
        """Configures the window open behavior. The duration is specified in
        5 minute increments."""
        _LOGGER.debug(
            "[%s] Window open config, temperature: %s duration: %s",
            self.name,
            temperature,
            duration,
        )
        self._verify_temperature(temperature)
        if not 0 <= duration.total_seconds() <= 3600:
            raise ValueError

        value = struct.pack(
            "BBB",
            PROP_WINDOW_OPEN_CONFIG,
            int(temperature * 2),
            int(duration.seconds / 300),
        )
        await self._conn.async_make_request(value)

    @property
    def window_open_temperature(self):
        """The temperature to set when an open window is detected."""
        return self._presets and self._presets.window_open_temp

    @property
    def window_open_time(self) -> timedelta | None:
        """Timeout to reset the thermostat after an open window is detected."""
        return self._presets and self._presets.window_open_time  # type: ignore

    @property
    def dst(self) -> bool | None:
        """Returns True if the thermostat is in Daylight Saving Time."""
        return self._status and self._status.mode.DST  # type: ignore

    @property
    def locked(self) -> bool | None:
        """Returns True if the thermostat is locked."""
        return self._latest("locked", lambda status: status.mode.LOCKED)

    async def async_set_locked(self, lock):
        """Locks or unlocks the thermostat."""
        _LOGGER.debug("[%s] Setting the lock: %s", self.name, lock)
        value = struct.pack("BB", PROP_LOCK, bool(lock))
        await self._conn.async_make_request(value)

    @property
    def low_battery(self) -> bool | None:
        """Returns True if the thermostat reports a low battery."""
        return self._latest("low_battery", lambda status: status.mode.LOW_BATTERY)

    async def async_temperature_presets(self, comfort, eco):
        """Set the thermostats preset temperatures comfort (sun) and
        eco (moon)."""
        _LOGGER.debug(
            "[%s] Setting temperature presets, comfort: %s eco: %s",
            self.name,
            comfort,
            eco,
        )
        self._verify_temperature(comfort)
        self._verify_temperature(eco)
        value = struct.pack(
            "BBB", PROP_COMFORT_ECO_CONFIG, int(comfort * 2), int(eco * 2)
        )
        await self._conn.async_make_request(value)

    @property
    def comfort_temperature(self):
        """Returns the comfort temperature preset of the thermostat."""
        return self._presets and self._presets.comfort_temp

    @property
    def eco_temperature(self):
        """Returns the eco temperature preset of the thermostat."""
        return self._presets and self._presets.eco_temp

    @property
    def temperature_offset(self):
        """Returns the thermostat's temperature offset."""
        return self._presets and self._presets.offset

    async def async_set_temperature_offset(self, offset):
        """Sets the thermostat's temperature offset."""
        _LOGGER.debug("[%s] Setting offset: %s", self.name, offset)
        # [-3,5 .. 0  .. 3,5 ]
        # [00   .. 07 .. 0e ]
        if offset < EQ3BT_MIN_OFFSET or offset > EQ3BT_MAX_OFFSET:
            raise TemperatureException("Invalid value: %s" % offset)

        current = -3.5
        values = {}
        for i in range(15):
            values[current] = i
            current += 0.5

        value = struct.pack("BB", PROP_OFFSET, values[offset])
        await self._conn.async_make_request(value)

    async def async_activate_comfort(self):
        """Activates the comfort temperature."""
        value = struct.pack("B", PROP_COMFORT)
        await self._conn.async_make_request(value)

    async def async_activate_eco(self):
        """Activates the comfort temperature."""
        value = struct.pack("B", PROP_ECO)
        await self._conn.async_make_request(value)

    # ---- the 2.0x firmware's settings -------------------------------------------------------------
    # A request returns on the first notification of any kind, and on a held link the status push
    # comes about once a second: so each command here waits for its OWN answer (_async_ask), and
    # reads what the thermostat said from that answer, never from what a request left behind.

    @property
    def broadcasts(self) -> bool:
        """Its BTHome broadcast was heard (only the 2.0x firmware sends one), or it runs 2.0x."""
        return self.advertising is not None or bool(self.custom_firmware)

    @property
    def custom_firmware(self) -> bool | None:
        """True on the 2.0x firmware, False on eQ-3's, None until asked."""
        return self._device_data.version >= 200 if self._device_data else None

    @property
    def config_read(self) -> bool:
        """The firmware is known, and on 2.0x every setting was read (or the radio is eQ-3's)."""
        if self.custom_firmware is None or self._presets is None:
            return False  # no presets: its status was only read on the date screen, or not at all
        if not self.custom_firmware or self._radio_asked_after is not None:
            return True  # eQ-3's firmware, or a radio that stays silent: nothing more to read
        auto_lock = self.auto_lock or not self.has_auto_lock
        return bool(self.settings and self.adv_interval and self.access and self.adv_name and auto_lock)

    @property
    def has_auto_lock(self) -> bool:
        """Both chips run 2.04 or later: an older radio drops the command."""
        if self._device_data is None or self.radio_version is None:
            return False
        radio = tuple(map(int, self.radio_version.split(".")))
        return self._device_data.version >= 204 and radio >= (5, 4)

    @asynccontextmanager
    async def _exclusive(self, wait: float | None = None):
        """One exchange. Its wait for a connection slot counts from here, not from its turn."""
        self._conn.raise_if_updating()
        deadline = self._conn.deadline(wait)
        async with self._exchange:
            self._deadline = deadline
            try:
                yield
            finally:
                self._deadline = None

    async def async_read_status(self) -> None:
        """As async_update, but returns only once the status itself has come."""
        async with self._exclusive():
            await self._async_ask(_status_query, _is_status_reply)

    async def _async_ask(self, command, match) -> bytes:
        """Send a command and return the notification that answers it; raise if none comes.

        command: bytes, or a function that gives them, as for async_make_request."""
        future = asyncio.get_running_loop().create_future()
        waiter = (match, future)
        self._waiters.append(waiter)
        try:
            if self.updating:
                await self._conn.async_own_request(command)
            else:
                await self._conn.async_make_request(command, self._deadline)
            return await asyncio.wait_for(future, REPLY_TIMEOUT)
        except TimeoutError as err:
            sent = command() if callable(command) else command
            raise NoAnswer(f"{self.name}: no answer to command {sent[:1].hex()}") from err
        finally:
            self._waiters.remove(waiter)

    async def _async_read_settings(self) -> Settings:
        return Settings.parse(await self._async_ask(bytes([cfg.READ_SETTINGS]), cfg.is_settings_reply))

    async def _async_read_access(self) -> Access:
        return Access.parse(await self._async_ask(cfg.READ_KEY, cfg.is_access_reply))

    async def _async_read_auto_lock(self) -> None:
        await self._async_ask(cfg.set_auto_lock(0), cfg.is_auto_lock_reply)

    async def async_read_config(self):
        """Ask which firmware it runs, and on 2.0x read every setting."""
        async with self._exclusive():
            await self._async_read_config()

    async def _async_read_config(self):
        # Each time: it may have been updated with the web page.
        await self._async_ask(bytes([PROP_ID_QUERY]), _is_info_reply)
        if not self.custom_firmware:
            return
        try:
            self.radio_version = _radio_version(await self._conn.async_read(flash.APP_INFO))
        except Exception as ex:  # noqa: BLE001  only the firmware update uses it
            _LOGGER.debug("[%s] the Bluetooth chip's version was not read: %s", self.name, ex)
        # All need the 2.0x radio too (PROTOCOL.md 5.6): one still on eQ-3's firmware drops them. After
        # RADIO_SILENCES scans in a row with no answer (and only a missing answer, not a dropped
        # link or a refused key), they are not asked again for a day: each waits out a timeout.
        if self._radio_asked_after and datetime.now() < self._radio_asked_after:
            return
        try:
            await self._async_read_settings()
            await self._async_ask(cfg.set_adv_interval(0), cfg.is_adv_interval_reply)
            await self._async_read_access()
            await self._async_ask(cfg.READ_NAME, lambda d: cfg.is_name_reply(d, 0x02))
            if self.has_auto_lock:
                await self._async_read_auto_lock()
        except TimeoutError as ex:
            self._radio_silences += 1
            if self._radio_silences >= RADIO_SILENCES:
                self._radio_asked_after = datetime.now() + timedelta(days=1)
            _LOGGER.debug("[%s] the radio did not answer (%d): %s", self.name, self._radio_silences, ex)
            return
        self._radio_silences = 0
        self._radio_asked_after = None

    async def async_install_firmware(
        self, main: bytes, main_version: int, radio: bytes, radio_version: str, progress, note, pin_owed: bool
    ):
        """Update both chips, or the one that is missing after an update that broke off.

        progress(0 to 100). note(PIN_OFF or BROKE_OFF, whether it is so): for the owner, if this is cut
        short. pin_owed: an earlier update left the PIN off. Raises an error that says what to do.
        """
        self._conn.raise_if_updating()
        async with AsyncExitStack() as turn:
            await turn.enter_async_context(self._conn.async_turn_to_update())
            await self._async_update_firmware(
                turn, main, main_version, radio, radio_version, progress, note, pin_owed
            )

    async def _async_update_firmware(
        self, turn, main, main_version, radio, radio_version, progress, note, pin_owed
    ):
        async with self._exchange, self._conn.async_own_links() as connect:
            try:
                await connect()
            except Exception as err:  # noqa: BLE001
                raise HomeAssistantError(f"{self.name}: no Bluetooth connection. Nothing was changed") from err
            await turn.aclose()  # the next one may start
            progress(0)
            asks_for_pin = await self._async_asks_for_pin()
            pin = asks_for_pin or pin_owed
            had_key = bool(self.access and self.access.key_in_force)
            link = None
            try:
                if asks_for_pin:  # it shuts the only channel that takes an update
                    note(PIN_OFF, True)
                    self.access = replace(self.access, pin_gate_on=False)
                    if not await self._async_try("turn its PIN off", lambda: self._async_set_pin_gate(False)):
                        raise flash.LockedOut(f"{self.name}: its PIN could not be turned off. Nothing was updated")
                for attempt in range(1, UPDATE_TRIES + 1):
                    try:
                        link = await self._async_install(
                            connect, main, main_version, radio, radio_version, progress, note
                        )
                        break
                    except flash.LockedOut:
                        raise
                    except Exception as err:  # noqa: BLE001  the link, or the transfer
                        if attempt == UPDATE_TRIES:
                            if isinstance(err, HomeAssistantError):
                                raise
                            raise flash.FlashError(
                                f"{self.name}: the update stopped ({err!r}). {flash.KEEP_BATTERIES}"
                            ) from err
                        _LOGGER.warning("[%s] trying the update again: %s", self.name, err or repr(err))
                        await asyncio.sleep(UPDATE_RETRY)
            finally:
                # The clock also if only the Bluetooth chip's part failed: the new version does not heat
                # without it. After the PIN, as it starts the valve measurement, during which the
                # thermostat does not answer.
                heats = True
                if link is None and not await self._async_try("connect", connect, 1):
                    pin, heats = False, not self._runs(main_version)  # later: async_turn_pin_back_on, lost_clock.py
                if pin and await self._async_try("turn its PIN on again", lambda: self._async_pin_back(had_key)):
                    note(PIN_OFF, False)
                if heats and self.has_auto_lock and not self.auto_lock:  # new: the next scan may be a day away
                    await self._async_try("read its automatic child lock", self._async_read_auto_lock, 1)
                if heats and self._runs(main_version):
                    heats = await self._async_try("set its clock", self._async_set_clock)
            if not heats:
                raise HomeAssistantError(
                    f"{self.name} is updated, but does not heat yet: its clock could not be set. "
                    "Home Assistant tries again in some minutes"
                )

    async def async_turn_pin_back_on(self) -> None:
        """What an update could not do at its end, for lack of a connection."""
        async with self._exclusive():
            await self._async_pin_back(had_key=self.uses_key_from_options())

    async def _async_set_clock(self) -> None:
        await self._async_ask(_status_query, _is_status_reply)

    async def _async_asks_for_pin(self) -> bool:
        try:
            return (await self._async_read_access()).pin_gate_on
        except Exception as err:  # noqa: BLE001
            if self.access and self.access.pin_gate_on:
                raise flash.LockedOut(f"{self.name}: its PIN could not be turned off. Nothing was changed") from err
            return False  # a thermostat left in update mode may not answer, and its PIN is off already

    async def _async_set_pin_gate(self, on: bool) -> None:
        await self._async_checked(cfg.set_bluetooth(cfg.BLUETOOTH_PIN_GATE, on))

    async def _async_pin_back(self, had_key: bool) -> None:
        if had_key and not (await self._async_read_access()).key_in_force:
            raise ValueError("it lost its encryption key, and the PIN would lock Home Assistant out")
        await self._async_set_pin_gate(True)
        if self.access:
            self.access = replace(self.access, pin_gate_on=True)

    async def _async_try(self, what: str, step, tries: int | None = None) -> bool:
        for attempt in range(1, (tries or STEP_TRIES) + 1):
            if attempt > 1:
                await asyncio.sleep(STEP_RETRY)
            try:
                await step()
                return True
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("[%s] could not %s (try %d): %r", self.name, what, attempt, err)
        return False

    async def _async_install(self, connect, main, main_version, radio, radio_version, progress, note):
        """Returns the link to the updated Bluetooth chip, if it was one of the chips updated."""
        client = await self._async_link_for_update(connect)
        if not self._runs(main_version):
            chip = flash.MainProcessor(client, self.name)
            await chip.async_listen()
            # The last try may have ended without the answer that says it took the image.
            asked, self._may_run_new = self._may_run_new, False
            if not asked or not await self._async_new_version(chip, main_version):

                def begun():
                    note(BROKE_OFF, True)
                    self._last_read_ok = False  # until it is read again: the owner may end it with the web page

                try:
                    await chip.async_flash(main, lambda done: progress(35 * done), begun)
                finally:
                    self._may_run_new = chip.may_have_it
                if not await self._async_new_version(chip, main_version):
                    raise flash.FlashError(f"{self.name} did not start the new version. {flash.KEEP_BATTERIES}")
            note(BROKE_OFF, False)
        link = None
        if self.radio_version != radio_version:
            await flash.async_flash_radio(client, self.name, radio, lambda done: progress(35 + 60 * done))
            await asyncio.sleep(RADIO_RESTART)
            link = await self._async_link_for_update(connect)
            if self.radio_version != radio_version:
                raise flash.FlashError(
                    f"{self.name}: its Bluetooth chip still runs {self.radio_version}. Install again"
                )
        self._radio_silences = 0  # the old image may have been silent
        self._radio_asked_after = None
        progress(100)
        return link

    def _runs(self, main_version: int) -> bool:
        return self._device_data is not None and self._device_data.version == main_version

    async def _async_new_version(self, chip, main_version: int) -> bool:
        if answer := await chip.async_version():
            self.handle_notification(bytearray(answer))
        return self._runs(main_version)

    async def _async_link_for_update(self, connect):
        """A new link, with the Bluetooth chip's version read over it."""

        async def read(client):
            app_info = await asyncio.wait_for(client.read_gatt_char(flash.APP_INFO), flash.STEP_LIMIT)
            self.radio_version = _radio_version(app_info)
            self._notify()  # known from now on, also if the update stops halfway
            return client

        client = await connect()
        try:
            return await read(client)
        except Exception as err:  # noqa: BLE001  a new image may have another GATT layout
            if not await self._conn.async_clear_stale_layout(err):
                raise
            return await read(await connect())

    @property
    def updating(self) -> bool:
        return self._conn.updating

    async def async_wait_for_update(self) -> None:
        """Until a running firmware update has ended."""
        if self.updating:  # the unload ends one that waits for its start, and other commands
            async with self._exchange:
                pass

    async def async_change_settings(self, **changes):
        """Change some of the 2.0x settings. A value may be a function of the value read now.

        The settings are read first: a command carries two values, and the other one, or the other
        bits of the screen mask, may have been changed on the thermostat or in the web app.
        """
        async with self._exclusive():
            await self._async_change_settings(changes)

    async def _async_change_settings(self, changes):
        now = await self._async_read_settings()
        new = replace(now, **{k: v(getattr(now, k)) if callable(v) else v for k, v in changes.items()})
        commands = []
        if (now.boost_minutes, now.boost_percent) != (new.boost_minutes, new.boost_percent):
            commands.append(cfg.set_boost(new.boost_minutes, new.boost_percent))
        if (now.screen_mask, now.screen_seconds) != (new.screen_mask, new.screen_seconds):
            commands.append(cfg.set_screen(new.screen_mask, new.screen_seconds))
        if now.contrast != new.contrast:
            commands.append(cfg.set_contrast(new.contrast))
        if now.window_autodetect != new.window_autodetect:
            commands.append(cfg.set_autodetect(new.window_autodetect))
        if (now.descale, now.descale_battery_skip) != (new.descale, new.descale_battery_skip):
            commands.append(cfg.set_descale(new.descale, new.descale_battery_skip))
        try:
            for command in commands:
                await self._async_checked(command)
        finally:
            # What the thermostat holds now, rather than what was asked for.
            await self._async_read_settings()

    async def async_set_adv_interval(self, choice: int):
        async with self._exclusive():
            await self._async_checked(cfg.set_adv_interval(choice))

    async def async_set_auto_lock(self, choice: int):
        async with self._exclusive():
            await self._async_checked(cfg.set_auto_lock(choice))

    async def async_read_access(self) -> Access:
        """The radio's report, read now: whether a key is in force, and the PIN gate."""
        async with self._exclusive():
            return await self._async_read_access()

    def uses_key_from_options(self) -> bool:
        """Commands go over the encrypted channel and fail rather than fall back to plain."""
        key = self._conn._encryption_key()
        return bool(key and key.required)

    async def async_set_bluetooth(self, item: int, on: bool):
        async with self._exclusive():
            await self._async_checked(cfg.set_bluetooth(item, on))
            await self._async_read_access()  # the report carries the switch

    async def async_set_adv_name(self, name: str):
        async with self._exclusive():
            for command in cfg.set_name(name):  # every write answers the name in force
                reply = await self._async_ask(command, lambda d, sub=command[1]: cfg.is_name_reply(d, sub))
        result = reply[2]
        if result:
            reason = {1: "those bytes may not be aired"}.get(result, "the thermostat could not store it")
            raise ValueError(f"The name was refused: {reason}")

    async def _async_checked(self, command: bytes):
        """Send a command that answers 01 <id> ... FF when refused, and raise if it was."""
        reply = await self._async_ask(command, lambda d: cfg.is_tagged(d, command[0]))
        verdict = 3 if command[0] == cfg.BLUETOOTH else 2  # 01 1D <item> <stored value or FF>
        if reply[verdict] == cfg.REFUSED:
            raise ValueError(f"The thermostat refused the command {command[:1].hex()}")

    async def async_set_pin(self, pin: str):
        async with self._exclusive():
            await self._async_checked(cfg.set_pin(pin))

    async def async_show_text(self, message: str, seconds: float | None, scroll: float = 1.0):
        """Answered 01 0F once stored. Stored is not shown: a boost or a fault keeps the screen."""
        command = cfg.show_text(message, seconds, scroll)
        async with self._exclusive():
            await self._async_checked(command)

    async def async_clear_text(self):
        async with self._exclusive():
            await self._async_checked(cfg.CLEAR_TEXT)

    async def async_unpair_all(self):
        async with self._exclusive():
            await self._async_checked(cfg.UNPAIR_ALL)

    def register_screen_callback(self, on_screen):
        """on_screen(13 segment bytes) for each screen frame: an answer or a push of the lease."""
        self._screen_callbacks.append(on_screen)
        return lambda: self._screen_callbacks.remove(on_screen)

    async def async_screen_lease(self):
        """Ask for the screen, and to be sent each change for the next 10 seconds."""
        # A short wait for a connection slot: the screen card asks again every few seconds while open.
        async with self._exclusive(wait=10):
            await self._async_ask(cfg.screen(cfg.SCREEN_LEASE), cfg.is_screen_reply)
            self._screen_until = asyncio.get_running_loop().time() + 10

    async def async_screen_cancel(self):
        """Stop the pushes now, rather than when the lease runs out."""
        self._screen_until = 0.0
        if self._conn.is_connected:  # else not worth a connection: the lease ends by itself
            await self._conn.async_make_request(cfg.screen(cfg.SCREEN_CANCEL))

    async def async_press(self, what: int, hold: int = 0):
        """Press a button or turn the wheel, as a person would."""
        # A short wait for a connection slot: a press is meant for the screen as it is now.
        async with self._exclusive(wait=10):
            await self._async_ask(cfg.press(what, hold), lambda d: cfg.is_tagged(d, cfg.PRESS))

    async def async_read_week(self) -> dict[str, list[dict]]:
        """The seven days as the thermostat holds them: seven reads, as a group read answers one day."""
        async with self._exclusive():
            return await self._async_read_week()

    async def _async_read_week(self) -> dict[str, list[dict]]:
        week = {}
        for name, day in week_codec.DAYS.items():
            reply = await self._async_ask(
                bytes([week_codec.SCHEDULE_READ, day]), lambda d, day=day: week_codec.is_day_reply(d, day)
            )
            week[name] = week_codec.decode_day(reply)
        # The time of the week as a whole: only a read of all seven days sets it, so a week that is
        # partly older (a single day written, a read cut short) never looks freshly read.
        self.known_week_at = datetime.now(timezone.utc).isoformat()
        self._week_changed()
        return week

    async def async_write_week(self, week: dict[str, list[dict]]) -> dict[str, list[dict]]:
        """Store a whole week, in as few writes as it allows, and return what the thermostat holds then."""
        for periods in week.values():
            week_codec.validate_day(periods)
        async with self._exclusive():
            for day, periods in week_codec.plan(week):
                command = week_codec.encode_day(day, periods)
                await self._async_ask(command, week_codec.is_write_ack)
                self._learn_written(command)  # kept even if a later write or the read-back fails
            return await self._async_read_week()

    async def async_play_sound(self, sound: int):
        await self._conn.async_make_request(cfg.play_sound(sound))

    @property
    def firmware_version(self) -> str | None:
        """Return the firmware version."""
        return str(self._device_data.version) if self._device_data else None

    @property
    def device_serial(self) -> str | None:
        """Return the device serial number."""
        return self._device_data and self._device_data.serial  # type: ignore

    @property
    def mac(self):
        """Return the mac address."""
        return self._conn._mac

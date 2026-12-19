"""
Support for eq3 Bluetooth Smart thermostats.

All temperatures in Celsius.

To get the current state, update() has to be called for powersaving reasons.
Schedule needs to be requested with query_schedule() before accessing for similar reasons.
"""

import codecs
import logging
import struct
from datetime import datetime, timedelta
from enum import IntEnum

from construct import Byte

from homeassistant.core import HomeAssistant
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
        self._schedule = {}
        self._broadcast = {}  # values that changed over BTHome after the last status
        self.room_temperature: float | None = None
        # None without BTHome sensors, as on stock firmware.
        self.advertising: bool | None = None
        self._last_read_ok = False
        self.default_away_hours: float = 30 * 24
        self.default_away_temp: float = EQ3BT_AWAY_TEMP

        from .bleakconnection import BleakConnection

        self._on_update_callbacks = []
        self._conn = BleakConnection(
            mac=mac,
            name=name,
            adapter=adapter,
            hass=hass,
            callback=self.handle_notification,
            encryption_key=encryption_key,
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

    @property
    def available(self) -> bool:
        if self.advertising is None:
            return self._last_read_ok
        return self.advertising and self.target_temperature != -1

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
        if data[0] == PROP_INFO_RETURN and data[1] == 1:
            _LOGGER.debug("[%s] Got status: %s", self.name, codecs.encode(data, "hex"))
            self._status = Status.parse(data)
            assert self._status
            self._presets = self._status.presets
            self._broadcast = {}
            _LOGGER.debug("[%s] Parsed status: %s", self.name, self._status)

        elif data[0] == PROP_SCHEDULE_RETURN:
            parsed = self.parse_schedule(data)
            self._schedule[parsed.day] = parsed

        elif data[0] == PROP_ID_RETURN:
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
        if updated:
            self._last_read_ok = True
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
        time = datetime.now()
        value = struct.pack(
            "BBBBBBB",
            PROP_INFO_QUERY,
            time.year % 100,
            time.month,
            time.day,
            time.hour,
            time.minute,
            time.second,
        )

        await self._conn.async_make_request(value)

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
        await self._conn.async_make_request(data)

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
            temperature = max(
                min(self.target_temperature, EQ3BT_MAX_TEMP), EQ3BT_MIN_TEMP
            )
            return await self._async_set_mode(0x40 | int(temperature * 2))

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

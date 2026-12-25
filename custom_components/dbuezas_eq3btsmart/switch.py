from .const import CONF_DEBUG_MODE, DOMAIN
from datetime import timedelta
import logging

import voluptuous as vol
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.device_registry import format_mac
from .entity import EQ3ConfigEntity, EQ3Entity, async_add_on_custom_firmware
from .python_eq3bt.eq3bt import settings as cfg
from .python_eq3bt.eq3bt.eq3btsmart import (
    EQ3BT_MAX_TEMP,
    EQ3BT_OFF_TEMP,
    Thermostat,
)
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.components.switch import SwitchEntity
from homeassistant.helpers import entity_platform
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

_LOGGER = logging.getLogger(__name__)

SET_AWAY_UNTIL_SCHEMA = {
    vol.Required("away_until"): cv.datetime,
    vol.Required("temperature"): vol.Range(min=EQ3BT_OFF_TEMP, max=EQ3BT_MAX_TEMP),
}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    eq3 = hass.data[DOMAIN][config_entry.entry_id]
    debug_mode = config_entry.options.get(CONF_DEBUG_MODE, False)

    new_devices = [
        AwaySwitch(eq3),
        BoostSwitch(eq3),
    ]
    async_add_entities(new_devices)
    async_add_on_custom_firmware(config_entry, eq3, async_add_entities, lambda: setting_switches(eq3))
    async_add_on_custom_firmware(
        config_entry, eq3, async_add_entities, lambda: [WindowManualOpen(eq3)],
        when=lambda: eq3.window_command_answers,
    )
    if debug_mode:
        new_devices = [ConnectionSwitch(eq3)]
        async_add_entities(new_devices)

    platform = entity_platform.async_get_current_platform()

    platform.async_register_entity_service(
        "set_away_until",
        cv.make_entity_service_schema(SET_AWAY_UNTIL_SCHEMA),
        "set_away_until",
    )


class Base(EQ3Entity, SwitchEntity):
    def __init__(self, _thermostat: Thermostat):
        self._thermostat = _thermostat
        self._attr_has_entity_name = True

    @property
    def unique_id(self) -> str:
        assert self.name
        return format_mac(self._thermostat.mac) + "_" + self.name

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._thermostat.mac)},
        )

    async def set_away_until(self, away_until, temperature: float) -> None:
        pass


class AwaySwitch(Base):
    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Away"
        self._attr_icon = "mdi:lock"

    async def async_turn_on(self):
        await self._thermostat.async_set_away(True)

    async def async_turn_off(self):
        await self._thermostat.async_set_away(False)

    @property
    def is_on(self):
        return self._thermostat.away

    async def set_away_until(self, away_until, temperature: float) -> None:
        await self._thermostat.async_set_away_until(away_until, temperature)


class BoostSwitch(Base):
    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Boost"
        self._attr_icon = "mdi:speedometer"

    async def async_turn_on(self):
        await self._thermostat.async_set_boost(True)

    async def async_turn_off(self):
        await self._thermostat.async_set_boost(False)

    @property
    def is_on(self):
        return self._thermostat.boost


class WindowManualOpen(Base):
    """Open or close the window from outside, as with an external sensor (#172).

    Only from firmware 2.03 on: it is the first that answers this command, so that a lost one shows.
    """

    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Window Manual Open"
        self._attr_icon = "mdi:window-open-variant"

    async def async_turn_on(self):
        await self._thermostat.async_set_window_open(True)

    async def async_turn_off(self):
        await self._thermostat.async_set_window_open(False)

    @property
    def is_on(self):
        return self._thermostat.window_open


class ConnectionSwitch(Base):
    _always_available = True

    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Connection"
        self._attr_icon = "mdi:bluetooth"
        self._attr_assumed_state = True
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_turn_on(self):
        await self._thermostat._conn.async_make_request("ONLY CONNECT")

    async def async_turn_off(self):
        self._thermostat._conn.raise_if_updating()
        if self._thermostat._conn._conn:
            await self._thermostat._conn._conn.disconnect()

    @property
    def is_on(self):
        if self._thermostat._conn._conn is None:
            return None
        return self._thermostat._conn._conn.is_connected


# ---- the 2.0x firmware's settings -----------------------------------------------------------------


class SettingSwitch(EQ3ConfigEntity, SwitchEntity):
    async def set_away_until(self, away_until, temperature: float) -> None:
        pass  # set_away_until targets every switch of a device; only the away switch acts on it

    async def async_turn_on(self, **kwargs) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self._set(False)

    @property
    def is_on(self) -> bool | None:
        return self._value()

    async def _set(self, on: bool) -> None:
        raise NotImplementedError


class IdleScreen(SettingSwitch):
    """One screen the display shows when idle; several take turns. Bit 4 of the mask is kept."""

    def __init__(self, thermostat: Thermostat, name: str, bit: int) -> None:
        super().__init__(thermostat, f"Idle screen: {name}")
        self._bit = bit

    def _value(self):
        settings = self._thermostat.settings
        return settings and bool(settings.screen_mask & self._bit)

    async def _set(self, on: bool) -> None:
        bit = self._bit  # applied to the mask as read now, so the other bits are the thermostat's
        await self._send(self._thermostat.async_change_settings(
            screen_mask=lambda mask: mask | bit if on else mask & ~bit
        ))


class SettingFlag(SettingSwitch):
    def __init__(self, thermostat: Thermostat, name: str, field: str) -> None:
        super().__init__(thermostat, name)
        self._field = field

    def _value(self):
        settings = self._thermostat.settings
        return settings and getattr(settings, self._field)

    async def _set(self, on: bool) -> None:
        await self._send(self._thermostat.async_change_settings(**{self._field: on}))


class WindowAutoDetect(SettingFlag):
    """The thermostat's own detection of an open window. With the Window Open Timeout at 0 it never
    detects one, whatever this setting says, so it shows as off."""

    def __init__(self, thermostat: Thermostat) -> None:
        super().__init__(thermostat, "Window Auto-Detect", "window_autodetect")
        # From before the rename: with another unique id, Home Assistant would add a second entity.
        self._attr_unique_id = format_mac(thermostat.mac) + "_Window auto-detect"

    @property
    def is_on(self) -> bool | None:
        return self._value() and self._thermostat.window_open_time != timedelta(0)

    async def _set(self, on: bool) -> None:
        if on:
            await self._thermostat.async_read_status()  # the timeout may have been changed elsewhere
            if self._thermostat.window_open_time == timedelta(0):
                raise HomeAssistantError(
                    "The thermostat does not detect open windows while the Window Open Timeout is 0. "
                    "Set the timeout first."
                )
        await super()._set(on)


class PinGate(SettingSwitch):
    """Ask for the pairing PIN before anything can be read or written (cmd 1D 02).

    The broadcast's own switch (1D 01) is not offered: this integration reads the thermostat from
    the broadcast, and without it every entity would show as unavailable.
    """

    def __init__(self, thermostat: Thermostat) -> None:
        super().__init__(thermostat, "Ask for a pairing PIN")

    def _value(self):
        access = self._thermostat.access
        return access and access.pin_gate_on

    async def _set(self, on: bool) -> None:
        # The gate shuts the plain channel at once, this link included: without the encrypted
        # channel this integration would lock itself out (PROTOCOL.md, "1D 02 01 gates the link").
        if on:
            if not self._thermostat.uses_key_from_options():
                raise HomeAssistantError(
                    "Turning the pairing PIN on would lock this integration out of the thermostat. "
                    "Set its encryption key in this integration's options first."
                )
            if not (await self._thermostat.async_read_access()).key_in_force:
                raise HomeAssistantError(
                    "The thermostat holds no encryption key, so the pairing PIN would lock this "
                    "integration out. Set the key on the thermostat with the web app first."
                )
        await self._send(self._thermostat.async_set_bluetooth(cfg.BLUETOOTH_PIN_GATE, on))


def setting_switches(eq3: Thermostat) -> list:
    return [
        IdleScreen(eq3, "target", cfg.SCREEN_TARGET),
        IdleScreen(eq3, "room temperature", cfg.SCREEN_ROOM),
        IdleScreen(eq3, "clock", cfg.SCREEN_CLOCK),
        IdleScreen(eq3, "valve", cfg.SCREEN_VALVE),
        WindowAutoDetect(eq3),
        SettingFlag(eq3, "Skip descaling on low battery", "descale_battery_skip"),
        PinGate(eq3),
    ]

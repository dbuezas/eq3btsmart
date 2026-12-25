from datetime import timedelta
from .const import DOMAIN
import logging

from homeassistant.helpers.device_registry import format_mac
from .entity import EQ3ConfigEntity, EQ3Entity, async_add_on_custom_firmware
from .python_eq3bt.eq3bt.eq3btsmart import (
    EQ3BT_MAX_OFFSET,
    EQ3BT_MAX_TEMP,
    EQ3BT_MIN_OFFSET,
    EQ3BT_MIN_TEMP,
    Thermostat,
)
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.components.number import NumberEntity, NumberMode, RestoreNumber
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add sensors for passed config_entry in HA."""
    eq3 = hass.data[DOMAIN][config_entry.entry_id]

    new_devices = [
        ComfortTemperature(eq3),
        EcoTemperature(eq3),
        OffsetTemperature(eq3),
        WindowOpenTemperature(eq3),
        WindowOpenTimeout(eq3),
        AwayForHours(eq3),
        AwayTemperature(eq3),
    ]
    async_add_entities(new_devices)
    async_add_on_custom_firmware(config_entry, eq3, async_add_entities, lambda: setting_numbers(eq3))


class Base(EQ3Entity, NumberEntity):
    # The name in the unique id, for an entity that was renamed: with another unique id, Home Assistant
    # would take it for a new entity.
    _old_name: str | None = None

    def __init__(self, _thermostat: Thermostat):
        self._thermostat = _thermostat
        self._attr_has_entity_name = True
        self._attr_device_class = "temperature"
        self._attr_native_unit_of_measurement = "°C"
        self._attr_native_min_value = EQ3BT_MIN_TEMP
        self._attr_native_max_value = EQ3BT_MAX_TEMP

        self._attr_native_step = 0.5
        self._attr_mode = NumberMode.BOX

    @property
    def unique_id(self) -> str:
        return format_mac(self._thermostat.mac) + "_" + (self._old_name or self.name)

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._thermostat.mac)},
        )


class ComfortTemperature(Base):
    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Comfort"

    @property
    def native_value(self):
        return self._thermostat.comfort_temperature

    async def async_set_native_value(self, value: float) -> None:
        await self._thermostat.async_update()  # to ensure the other temp is up to date
        other = self._thermostat.eco_temperature
        await self._thermostat.async_temperature_presets(comfort=value, eco=other)


class EcoTemperature(Base):
    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Eco"

    @property
    def native_value(self):
        return self._thermostat.eco_temperature

    async def async_set_native_value(self, value: float) -> None:
        await self._thermostat.async_update()  # to ensure the other temp is up to date
        other = self._thermostat.comfort_temperature
        await self._thermostat.async_temperature_presets(comfort=other, eco=value)


class OffsetTemperature(Base):
    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Offset"
        self._attr_native_min_value = EQ3BT_MIN_OFFSET
        self._attr_native_max_value = EQ3BT_MAX_OFFSET

    @property
    def native_value(self):
        return self._thermostat.temperature_offset

    async def async_set_native_value(self, value: float) -> None:
        await self._thermostat.async_set_temperature_offset(value)


class WindowOpenTemperature(Base):
    _old_name = "Window Open"  # as the binary sensor
    _attr_entity_category = EntityCategory.CONFIG  # next to the Window Auto-Detect switch

    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Window Open Temperature"

    @property
    def native_value(self):
        return self._thermostat.window_open_temperature

    async def async_set_native_value(self, value: float) -> None:
        await self._thermostat.async_update()  # to ensure the other value is up to date
        await self._thermostat.async_window_open_config(
            temperature=value, duration=self._thermostat.window_open_time
        )


class WindowOpenTimeout(EQ3Entity, NumberEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, _thermostat: Thermostat):
        self._thermostat = _thermostat
        self._attr_has_entity_name = True
        self._attr_mode = NumberMode.BOX
        self._attr_name = "Window Open Timeout"
        self._attr_native_min_value = 0
        self._attr_native_max_value = 60
        self._attr_native_step = 5
        self._attr_native_unit_of_measurement = "minutes"

    @property
    def unique_id(self) -> str:
        assert self.name
        return format_mac(self._thermostat.mac) + "_" + self.name

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._thermostat.mac)},
        )

    @property
    def native_value(self):
        if self._thermostat.window_open_time is None:
            return None
        return self._thermostat.window_open_time.total_seconds() / 60

    async def async_set_native_value(self, value: float) -> None:
        await self._thermostat.async_update()  # to ensure the other value is up to date
        await self._thermostat.async_window_open_config(
            temperature=self._thermostat.window_open_temperature,
            duration=timedelta(minutes=value),
        )


class AwayForHours(EQ3Entity, RestoreNumber):
    def __init__(self, _thermostat: Thermostat):
        self._thermostat = _thermostat
        self._attr_has_entity_name = True
        self._attr_mode = NumberMode.BOX
        self._attr_name = "Away Hours"
        self._attr_native_min_value = 0.5
        self._attr_native_max_value = 1000000
        self._attr_native_step = 0.5
        self._attr_native_unit_of_measurement = "hours"

    @property
    def unique_id(self) -> str:
        assert self.name
        return format_mac(self._thermostat.mac) + "_" + self.name

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._thermostat.mac)},
        )

    async def async_added_to_hass(self) -> None:
        """Restore last state."""
        await super().async_added_to_hass()

        data = await self.async_get_last_number_data()
        if data and data.native_value != None:
            self._thermostat.default_away_hours = data.native_value

    async def async_set_native_value(self, value: float) -> None:
        self._thermostat.default_away_hours = value

    @property
    def native_value(self) -> float | None:
        return self._thermostat.default_away_hours


class AwayTemperature(Base, RestoreNumber):
    _old_name = "Away"  # as the switch

    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Away Temperature"

    async def async_added_to_hass(self) -> None:
        """Restore last state."""
        await super().async_added_to_hass()
        data = await self.async_get_last_number_data()
        if data and data.native_value != None:
            self._thermostat.default_away_temp = data.native_value

    async def async_set_native_value(self, value: float) -> None:
        self._thermostat.default_away_temp = value

    @property
    def native_value(self) -> float | None:
        return self._thermostat.default_away_temp


# ---- the 2.0x firmware's settings -----------------------------------------------------------------


class SettingNumber(EQ3ConfigEntity, NumberEntity):
    """One field of the settings, changed through Thermostat.async_change_settings."""

    def __init__(self, thermostat, name, field, low, high, step=1, unit=None, mode=NumberMode.SLIDER):
        super().__init__(thermostat, name)
        self._field = field
        self._attr_native_min_value = low
        self._attr_native_max_value = high
        self._attr_native_step = step
        self._attr_native_unit_of_measurement = unit
        self._attr_mode = mode

    def _value(self):
        settings = self._thermostat.settings
        return settings and getattr(settings, self._field)

    @property
    def native_value(self):
        return self._value()

    async def async_set_native_value(self, value: float) -> None:
        await self._send(self._thermostat.async_change_settings(**{self._field: int(value)}))


def setting_numbers(eq3: Thermostat) -> list:
    return [
        SettingNumber(eq3, "Boost duration", "boost_minutes", 1, 240, unit="min", mode=NumberMode.BOX),
        SettingNumber(eq3, "Boost valve opening", "boost_percent", 0, 100, step=5, unit="%"),
        SettingNumber(eq3, "Display contrast", "contrast", 1, 8),
        SettingNumber(eq3, "Idle screen rotation", "screen_seconds", 1, 9, unit="s"),
    ]

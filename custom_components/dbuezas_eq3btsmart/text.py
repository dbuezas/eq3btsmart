"""The name the 2.0x firmware advertises."""
from homeassistant.components.text import TextEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import EQ3ConfigEntity, async_add_on_custom_firmware
from .python_eq3bt.eq3bt.eq3btsmart import Thermostat


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    eq3 = hass.data[DOMAIN][config_entry.entry_id]
    async_add_on_custom_firmware(config_entry, eq3, async_add_entities, lambda: [BluetoothName(eq3)])


class BluetoothName(EQ3ConfigEntity, TextEntity):
    """Aired as eQ3-<name>; empty goes back to CC-RT-BLE. It reaches the air after the disconnect."""

    _attr_native_min = 0

    def __init__(self, thermostat: Thermostat) -> None:
        super().__init__(thermostat, "Bluetooth name")

    def _value(self):
        name = self._thermostat.adv_name
        return name and name.name

    @property
    def native_value(self) -> str | None:
        return self._value()

    @property
    def native_max(self) -> int:
        name = self._thermostat.adv_name
        return name.max_bytes if name else 100

    async def async_set_value(self, value: str) -> None:
        # The limit is in UTF-8 bytes, not characters, and the thermostat says how many.
        if len(value.encode("utf-8")) > self.native_max:
            raise HomeAssistantError(f"The name fits {self.native_max} bytes of UTF-8")
        try:
            await self._thermostat.async_set_adv_name(value)
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err

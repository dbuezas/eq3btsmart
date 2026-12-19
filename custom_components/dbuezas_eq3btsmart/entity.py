"""What every entity of a thermostat has in common."""
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.entity import DeviceInfo, Entity, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .python_eq3bt.eq3bt.eq3btsmart import Thermostat


class EQ3Entity(Entity):
    _thermostat: Thermostat
    # True for what still works when the thermostat can't be read: the buttons and the switch
    # that connect to it, and what describes the link. Else a failed read would hide them.
    _always_available = False

    async def async_added_to_hass(self) -> None:
        # Not in __init__: a disabled entity is created but never added, and can't be updated.
        await super().async_added_to_hass()
        self.async_on_remove(
            self._thermostat.register_update_callback(self._on_updated)
        )
        self.async_on_remove(
            self._thermostat._conn.register_connection_callback(
                self.schedule_update_ha_state
            )
        )

    def _on_updated(self) -> None:
        self.schedule_update_ha_state()

    @property
    def available(self) -> bool:
        """Return if the thermostat is heard, or on stock firmware if the last read worked."""
        return self._always_available or self._thermostat.available


class EQ3ConfigEntity(EQ3Entity):
    """A setting of the 2.0x firmware, on the device page's Configuration card."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, thermostat: Thermostat, name: str) -> None:
        self._thermostat = thermostat
        self._attr_name = name
        self._attr_unique_id = format_mac(thermostat.mac) + "_" + name
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, thermostat.mac)})

    def _value(self):
        """The setting as the thermostat last answered, or None until it is read."""
        raise NotImplementedError

    @property
    def available(self) -> bool:
        return super().available and self._value() is not None

    async def _send(self, change) -> None:
        """Run a change on the thermostat; a refusal shows as the error of the call."""
        try:
            await change
        except ValueError as err:
            raise HomeAssistantError(f"{self._thermostat.name}: {err}") from err


@callback
def async_add_on_custom_firmware(
    entry: ConfigEntry, thermostat: Thermostat, async_add_entities: AddEntitiesCallback, make,
    when=None,
) -> None:
    """Add the 2.0x firmware's entities once the thermostat says it runs it; never on eQ-3's.

    when: another condition instead, for something only some 2.0x versions send.
    """
    added = False

    @callback
    def check() -> None:
        nonlocal added
        if not added and (when() if when else thermostat.custom_firmware):
            added = True
            async_add_entities(make())

    check()
    entry.async_on_unload(thermostat.register_update_callback(check))

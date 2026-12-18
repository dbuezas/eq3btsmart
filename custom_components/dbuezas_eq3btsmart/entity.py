"""What every entity of a thermostat has in common."""
from homeassistant.helpers.entity import Entity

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

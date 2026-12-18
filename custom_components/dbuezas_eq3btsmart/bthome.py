"""Follow the BTHome sensors of a thermostat, to know its state without connecting.

The 2.0x firmware broadcasts its state and Home Assistant's BTHome integration decodes it.
"""
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event

from .const import DOMAIN
from .python_eq3bt.eq3bt.eq3btsmart import Thermostat

# The unique id of a BTHome entity is "<MAC>-<key>": it survives a rename.
SENSORS = {
    "temperature_1": "room",
    "temperature_2": "target",
    "moisture": "valve",
    "count": "mode",
}
BINARY_SENSORS = {
    "generic": "boost",
    "battery": "low_battery",
    "lock": "unlocked",
    "window": "window_open",
}


@callback
def async_follow_bthome(
    hass: HomeAssistant, entry: ConfigEntry, thermostat: Thermostat
) -> None:
    registry = er.async_get(hass)
    mac = entry.data["mac"].upper()
    unique_ids = {
        f"{mac}-{key}": (domain, name)
        for domain, keys in (("sensor", SENSORS), ("binary_sensor", BINARY_SENSORS))
        for key, name in keys.items()
    }
    names = {}
    stop = None

    @callback
    def take(entity_id, state) -> None:
        if state is None or state.state == STATE_UNKNOWN:
            return
        if state.state == STATE_UNAVAILABLE:
            thermostat.handle_unavailable()
        elif entity_id.startswith("binary_sensor."):
            thermostat.handle_broadcast(names[entity_id], state.state == STATE_ON)
        else:
            thermostat.handle_broadcast(names[entity_id], float(state.state))

    @callback
    def on_state(event) -> None:
        take(event.data["entity_id"], event.data["new_state"])

    @callback
    def follow() -> None:
        nonlocal names, stop
        if stop:
            stop()
        names = {
            entity_id: name
            for unique_id, (domain, name) in unique_ids.items()
            if (entity_id := registry.async_get_entity_id(domain, "bthome", unique_id))
        }
        issue_id = f"bthome_disabled_{entry.entry_id}"
        if any(registry.async_get(entity_id).disabled for entity_id in names):
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="bthome_disabled",
                translation_placeholders={"name": thermostat.name},
            )
        else:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
        for entity_id in names:
            take(entity_id, hass.states.get(entity_id))
        stop = async_track_state_change_event(hass, list(names), on_state)

    @callback
    def on_registry_update(event) -> None:
        # BTHome can be set up after the thermostat, and its sensors renamed or disabled.
        entity = registry.async_get(event.data["entity_id"])
        if entity and entity.platform == "bthome" and entity.unique_id in unique_ids:
            follow()

    follow()
    entry.async_on_unload(lambda: stop())
    entry.async_on_unload(
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, on_registry_update)
    )

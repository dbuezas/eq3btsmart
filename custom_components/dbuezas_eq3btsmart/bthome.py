"""Follow the BTHome sensors of a thermostat, to know its state without connecting.

The 2.0x firmware broadcasts its state and Home Assistant's BTHome integration decodes it.
"""
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event

from .const import CONF_ENCRYPTION_KEY, DOMAIN
from .python_eq3bt.eq3bt.eq3btsmart import Thermostat
from .python_eq3bt.eq3bt.sealed import EncryptionKey

_LOGGER = logging.getLogger(__name__)

# The unique id of a BTHome entity is "<MAC>-<key>": it survives a rename.
SENSORS = {
    "temperature_1": "room",
    "temperature_2": "target",
    "moisture": "valve",
    "count": "mode",
    "voltage": "voltage",
}
BINARY_SENSORS = {
    "generic": "boost",
    "battery": "low_battery",
    "lock": "unlocked",
    "window": "window_open",
    "connectivity": "taken",
}
# BTHome numbers repeated objects in the order they come: the broadcast sends the centre button
# first, then the left and the right one (PROTOCOL.md 3, set C).
CONTROLS = {"button_1": "boost", "button_2": "mode", "button_3": "comfort", "dimmer": "wheel"}
BTHOME_EVENT = "bthome_ble_event"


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

    @callback
    def on_bthome_event(event) -> None:
        if event.data.get("address", "").upper() == mac and (control := CONTROLS.get(event.data.get("event_class"))):
            thermostat.handle_button(control, event.data["event_type"], event.data.get("event_properties"))

    follow()
    entry.async_on_unload(lambda: stop())
    entry.async_on_unload(hass.bus.async_listen(BTHOME_EVENT, on_bthome_event))
    entry.async_on_unload(
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, on_registry_update)
    )


# ---- the encryption key ---------------------------------------------------------------------------
# With the 2.0x firmware one key encrypts the broadcast (read by BTHome) and opens the encrypted
# command channel (used by this integration). The key is entered in this integration's options; when
# BTHome asks for the key of this thermostat (when it finds it, or when its key stops working), the
# key is given to it through BTHome's own form, which checks it against the broadcast. A key entered
# only in BTHome is used too.

BTHOME = "bthome"
KEY_STEP = "get_encryption_key"  # the step of BTHome's flow that asks for the key
KEY_FIELD = "bindkey"


def encryption_key(hass: HomeAssistant, entry: ConfigEntry) -> EncryptionKey | None:
    """The key of this thermostat: the one in the options, else the one BTHome has."""
    if key := entry.options.get(CONF_ENCRYPTION_KEY):
        return EncryptionKey(bytes.fromhex(key), required=True)
    bthome = hass.config_entries.async_entry_for_domain_unique_id(BTHOME, entry.data["mac"].upper())
    if key := bthome and bthome.data.get(KEY_FIELD):
        return EncryptionKey(bytes.fromhex(key), required=False)
    return None


@callback
def async_give_key_to_bthome(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Answer BTHome's request for this thermostat's key, now and whenever it asks."""
    key = entry.options.get(CONF_ENCRYPTION_KEY)
    if not key:
        return
    mac = entry.data["mac"].upper()
    answered = set()  # a key BTHome refused is not offered again to the same form

    async def answer(flow_id: str) -> None:
        try:
            result = await hass.config_entries.flow.async_configure(flow_id, {KEY_FIELD: key})
        except Exception as err:  # noqa: BLE001 - the form may be gone, or answered by a person
            _LOGGER.debug("[%s] could not give the key to BTHome: %s", entry.title, err)
            return
        if result.get("errors"):
            _LOGGER.warning(
                "[%s] BTHome cannot read the broadcast with the encryption key in the options: "
                "it is not the key the thermostat has",
                entry.title,
            )
        else:
            _LOGGER.info("[%s] gave the encryption key to BTHome", entry.title)

    @callback
    def offer(*_) -> None:
        for flow in hass.config_entries.flow.async_progress_by_handler(
            BTHOME, match_context={"unique_id": mac}
        ):
            if flow.get("step_id") == KEY_STEP and flow["flow_id"] not in answered:
                answered.add(flow["flow_id"])
                entry.async_create_background_task(
                    hass, answer(flow["flow_id"]), f"{DOMAIN} key for BTHome {mac}"
                )

    offer()
    entry.async_on_unload(hass.config_entries.flow.async_subscribe_flow(offer))

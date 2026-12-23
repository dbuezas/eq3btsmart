"""The weekly schedule for the schedule card: the week last seen, a fresh read, and a whole-week write.

Works on eQ-3's firmware too: reading and writing the schedule are eQ-3's own commands.

Opening the card must not connect to the thermostat, so `get` answers from the week Home Assistant
last read or wrote, kept on disk. Only `refresh` and `set` use Bluetooth, and only when asked to.
"""
from __future__ import annotations

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .python_eq3bt.eq3bt.bleakconnection import CommandRefused
from .python_eq3bt.eq3bt.week import DAYS, validate_day

PERIOD = vol.Schema({vol.Required("temp"): vol.Coerce(float), vol.Required("until"): str})
WEEK = vol.Schema({vol.Required(name): [PERIOD] for name in DAYS})


STORE = f"{DOMAIN}_schedules"
PRESETS = f"{DOMAIN}_presets"  # named weeks, shared by every thermostat: {name: week}


@callback
def async_register_schedule_api(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_get)
    websocket_api.async_register_command(hass, ws_refresh)
    websocket_api.async_register_command(hass, ws_set)
    websocket_api.async_register_command(hass, ws_presets)
    websocket_api.async_register_command(hass, ws_preset_save)
    websocket_api.async_register_command(hass, ws_preset_delete)


async def async_load_known_weeks(hass: HomeAssistant) -> None:
    """Once, before any entry: the weeks kept on disk, so a restart keeps what the card shows,
    and the presets."""
    store = Store(hass, 1, STORE)
    hass.data[STORE] = (store, await store.async_load() or {})
    presets = Store(hass, 1, PRESETS)
    hass.data[PRESETS] = (presets, await presets.async_load() or {})


@callback
def async_keep_known_week(hass: HomeAssistant, entry, thermostat) -> None:
    """The thermostat's last known week is the one truth; the disk only keeps a copy of it."""
    store, known = hass.data[STORE]
    key = thermostat.mac.upper()
    if not thermostat.known_week and key in known:
        thermostat.known_week = dict(known[key]["week"])
        thermostat.known_week_at = known[key]["read_at"]

    @callback
    def save() -> None:
        known[key] = {"week": thermostat.known_week, "read_at": thermostat.known_week_at}
        store.async_delay_save(lambda: known, 2)

    entry.async_on_unload(thermostat.register_week_callback(save))


def _invalid(week: dict) -> str | None:
    """Why the thermostat could not store this week as it is, or None."""
    for name, periods in week.items():
        try:
            validate_day(periods)
        except ValueError as err:
            return f"{name}: {err}"
    return None


def _seen(thermostat) -> dict:
    """The week as last seen, or None until all seven days have been."""
    week = thermostat.known_week
    return {"week": dict(week) if len(week) == len(DAYS) else None, "read_at": thermostat.known_week_at}


def _thermostat(hass: HomeAssistant, connection, msg):
    entity = er.async_get(hass).async_get(msg["entity_id"])
    thermostat = entity and entity.platform == DOMAIN and hass.data.get(DOMAIN, {}).get(entity.config_entry_id)
    if not thermostat:
        connection.send_error(msg["id"], "not_found", f"{msg['entity_id']} is not an eQ-3 thermostat of {DOMAIN}")
    return thermostat


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/schedule/get", vol.Required("entity_id"): cv.entity_id}
)
@websocket_api.async_response
async def ws_get(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """The week last seen, without Bluetooth. {"week": null} when it was never read."""
    if not (thermostat := _thermostat(hass, connection, msg)):
        return
    connection.send_result(msg["id"], _seen(thermostat))


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/schedule/refresh", vol.Required("entity_id"): cv.entity_id}
)
@websocket_api.async_response
async def ws_refresh(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    if not (thermostat := _thermostat(hass, connection, msg)):
        return
    try:
        await thermostat.async_read_week()
    except Exception as ex:  # noqa: BLE001
        connection.send_error(msg["id"], "not_answered", f"The thermostat did not answer: {ex}")
        return
    connection.send_result(msg["id"], _seen(thermostat))


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/schedule/set",
        vol.Required("entity_id"): cv.entity_id,
        vol.Required("week"): WEEK,
    }
)
@websocket_api.async_response
async def ws_set(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    if not (thermostat := _thermostat(hass, connection, msg)):
        return
    if error := _invalid(msg["week"]):
        connection.send_error(msg["id"], "invalid_format", error)
        return
    try:
        await thermostat.async_write_week(msg["week"])
    except CommandRefused as ex:
        connection.send_error(msg["id"], "refused", str(ex))
        return
    except Exception as ex:  # noqa: BLE001
        connection.send_error(msg["id"], "not_answered", f"The thermostat did not answer: {ex}")
        return
    connection.send_result(msg["id"], _seen(thermostat))


# ---- presets: a week kept by name, to put on any thermostat. They never touch Bluetooth. -------------


def _presets(hass: HomeAssistant) -> list[dict]:
    _, presets = hass.data[PRESETS]
    return [{"name": name, "week": week} for name, week in sorted(presets.items(), key=lambda p: p[0].lower())]


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/schedule/presets"})
@callback
def ws_presets(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    connection.send_result(msg["id"], {"presets": _presets(hass)})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/schedule/preset_save",
        vol.Required("name"): vol.All(str, vol.Strip, vol.Length(min=1, max=60)),
        vol.Required("week"): WEEK,
    }
)
@callback
def ws_preset_save(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    """Save a week under a name; a preset with that name is replaced."""
    if error := _invalid(msg["week"]):
        connection.send_error(msg["id"], "invalid_format", error)
        return
    store, presets = hass.data[PRESETS]
    presets[msg["name"]] = msg["week"]
    store.async_delay_save(lambda: presets, 1)
    connection.send_result(msg["id"], {"presets": _presets(hass)})


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/schedule/preset_delete", vol.Required("name"): str}
)
@callback
def ws_preset_delete(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    store, presets = hass.data[PRESETS]
    presets.pop(msg["name"], None)
    store.async_delay_save(lambda: presets, 1)
    connection.send_result(msg["id"], {"presets": _presets(hass)})

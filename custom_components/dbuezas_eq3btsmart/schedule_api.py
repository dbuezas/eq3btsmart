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
from .python_eq3bt.eq3bt.week import DAYS, validate_day

PERIOD = vol.Schema({vol.Required("temp"): vol.Coerce(float), vol.Required("until"): str})
WEEK = vol.Schema({vol.Required(name): [PERIOD] for name in DAYS})


STORE = f"{DOMAIN}_schedules"


@callback
def async_register_schedule_api(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_get)
    websocket_api.async_register_command(hass, ws_refresh)
    websocket_api.async_register_command(hass, ws_set)


async def async_load_known_weeks(hass: HomeAssistant) -> None:
    """Once, before any entry: the weeks kept on disk, so a restart keeps what the card shows."""
    store = Store(hass, 1, STORE)
    hass.data[STORE] = (store, await store.async_load() or {})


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
    try:
        for name, periods in msg["week"].items():
            try:
                validate_day(periods)
            except ValueError as err:
                raise ValueError(f"{name}: {err}") from err
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_format", str(err))
        return
    try:
        await thermostat.async_write_week(msg["week"])
    except Exception as ex:  # noqa: BLE001
        connection.send_error(msg["id"], "not_answered", f"The thermostat did not answer: {ex}")
        return
    connection.send_result(msg["id"], _seen(thermostat))

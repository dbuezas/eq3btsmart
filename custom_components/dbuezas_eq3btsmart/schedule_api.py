"""The weekly schedule for the schedule card: read the week, write a whole week.

Works on eQ-3's firmware too: reading and writing the schedule are eQ-3's own commands.
"""
from __future__ import annotations

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, entity_registry as er

from .const import DOMAIN
from .python_eq3bt.eq3bt.week import DAYS, validate_day

PERIOD = vol.Schema({vol.Required("temp"): vol.Coerce(float), vol.Required("until"): str})
WEEK = vol.Schema({vol.Required(name): [PERIOD] for name in DAYS})


@callback
def async_register_schedule_api(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_get)
    websocket_api.async_register_command(hass, ws_set)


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
    if not (thermostat := _thermostat(hass, connection, msg)):
        return
    try:
        week = await thermostat.async_read_week()
    except Exception as ex:  # noqa: BLE001
        connection.send_error(msg["id"], "not_answered", f"The thermostat did not answer: {ex}")
        return
    connection.send_result(msg["id"], {"week": week})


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
        week = await thermostat.async_write_week(msg["week"])
    except Exception as ex:  # noqa: BLE001
        connection.send_error(msg["id"], "not_answered", f"The thermostat did not answer: {ex}")
        return
    connection.send_result(msg["id"], {"week": week})

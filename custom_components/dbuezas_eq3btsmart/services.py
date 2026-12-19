"""Actions that are not a setting: done once, on purpose, from a script or Developer tools."""
import voluptuous as vol
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr

from .const import DOMAIN
from .python_eq3bt.eq3bt.eq3btsmart import Thermostat

SET_PAIRING_PIN = "set_pairing_pin"
UNPAIR_ALL = "unpair_all"

TARGET = {vol.Required(ATTR_DEVICE_ID): vol.All(cv.ensure_list, [cv.string])}


def _thermostats(hass: HomeAssistant, call: ServiceCall) -> list[Thermostat]:
    registry = dr.async_get(hass)
    found = []
    for device_id in call.data[ATTR_DEVICE_ID]:
        device = registry.async_get(device_id)
        for entry_id in device.config_entries if device else ():
            if thermostat := hass.data.get(DOMAIN, {}).get(entry_id):
                found.append(thermostat)
    if not found:
        raise ServiceValidationError("Pick an eQ-3 thermostat of this integration")
    for thermostat in found:
        if not thermostat.custom_firmware:
            raise ServiceValidationError(f"{thermostat.name} is not on the 2.0x firmware")
    return found


@callback
def async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SET_PAIRING_PIN):
        return

    async def set_pairing_pin(call: ServiceCall) -> None:
        for thermostat in _thermostats(hass, call):
            try:
                await thermostat.async_set_pin(call.data["pin"])
            except ValueError as err:
                raise HomeAssistantError(f"{thermostat.name}: {err}") from err

    async def unpair_all(call: ServiceCall) -> None:
        for thermostat in _thermostats(hass, call):
            try:
                await thermostat.async_unpair_all()
            except ValueError as err:
                raise HomeAssistantError(f"{thermostat.name}: {err}") from err

    hass.services.async_register(
        DOMAIN,
        SET_PAIRING_PIN,
        set_pairing_pin,
        schema=vol.Schema({**TARGET, vol.Required("pin"): vol.Match(r"^\d{6}$")}, extra=vol.ALLOW_EXTRA),
    )
    hass.services.async_register(
        DOMAIN, UNPAIR_ALL, unpair_all, schema=vol.Schema(TARGET, extra=vol.ALLOW_EXTRA)
    )

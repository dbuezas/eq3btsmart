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
SHOW_TEXT = "show_text"
CLEAR_TEXT = "clear_text"

# Only the 2.0x radio knows the length of cmd 0x0F (its relay table); eQ-3's radio drops it unanswered.
NO_TEXT_ANSWER = "out of reach, or its radio is not on the 2.0x firmware"

TARGET = {vol.Required(ATTR_DEVICE_ID): vol.All(cv.ensure_list, [cv.string])}


def _entries(device) -> list[str]:
    """The config entries of a device. Since 2026.10 a device has one (`config_entry_id`) and reading
    `config_entries` is deprecated (gone in 2027.10). An older Home Assistant has only the list; so
    does a merged device from before the split (an eQ-3 and a BTHome entry), whose one entry may be
    BTHome's, and reading its list is not deprecated."""
    if device is None:
        return []
    if getattr(device, "is_composite_device", False) or not hasattr(device, "config_entry_id"):
        return list(device.config_entries)
    return [device.config_entry_id]


def _thermostats(hass: HomeAssistant, call: ServiceCall) -> list[Thermostat]:
    registry = dr.async_get(hass)
    found = []
    for device_id in call.data[ATTR_DEVICE_ID]:
        device = registry.async_get(device_id)
        for entry_id in _entries(device):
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

    async def show_text(call: ServiceCall) -> None:
        seconds = None if call.data["until_cleared"] else call.data["duration"]
        for thermostat in _thermostats(hass, call):
            try:
                await thermostat.async_show_text(call.data["message"], seconds, call.data["scroll_speed"])
            except ValueError as err:
                raise ServiceValidationError(f"{thermostat.name}: {err}") from err
            except TimeoutError as err:
                raise HomeAssistantError(f"{thermostat.name} did not answer: {NO_TEXT_ANSWER}") from err

    async def clear_text(call: ServiceCall) -> None:
        for thermostat in _thermostats(hass, call):
            try:
                await thermostat.async_clear_text()
            except (ValueError, TimeoutError) as err:
                raise HomeAssistantError(f"{thermostat.name} did not answer: {NO_TEXT_ANSWER}") from err

    hass.services.async_register(
        DOMAIN,
        SHOW_TEXT,
        show_text,
        schema=vol.Schema(
            {
                **TARGET,
                vol.Required("message"): vol.All(cv.string, vol.Length(max=9)),
                vol.Optional("duration", default=10): vol.All(vol.Coerce(float), vol.Range(min=0.5, max=127)),
                vol.Optional("until_cleared", default=False): cv.boolean,
                vol.Optional("scroll_speed", default=1.0): vol.All(vol.Coerce(float), vol.In([0.5, 1.0, 1.5, 2.0])),
            },
            extra=vol.ALLOW_EXTRA,
        ),
    )
    hass.services.async_register(
        DOMAIN, CLEAR_TEXT, clear_text, schema=vol.Schema(TARGET, extra=vol.ALLOW_EXTRA)
    )
    hass.services.async_register(
        DOMAIN,
        SET_PAIRING_PIN,
        set_pairing_pin,
        schema=vol.Schema({**TARGET, vol.Required("pin"): vol.Match(r"^\d{6}$")}, extra=vol.ALLOW_EXTRA),
    )
    hass.services.async_register(
        DOMAIN, UNPAIR_ALL, unpair_all, schema=vol.Schema(TARGET, extra=vol.ALLOW_EXTRA)
    )

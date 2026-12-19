"""Support for EQ3 devices."""
from __future__ import annotations

import logging
from .python_eq3bt.eq3bt.eq3btsmart import Thermostat

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .bthome import async_follow_bthome, async_give_key_to_bthome, encryption_key
from .services import async_register_services
from .const import (
    CONF_ADAPTER,
    CONF_EXTERNAL_TEMP_SENSOR,
    DEFAULT_ADAPTER,
    DOMAIN,
)

PLATFORMS = [
    Platform.CLIMATE,
    Platform.EVENT,
    Platform.BUTTON,
    Platform.LOCK,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.TEXT,
]

_LOGGER = logging.getLogger(__name__)

REMOVED_OPTIONS = (
    "scan_interval",
    "conf_current_temp_selector",
    "conf_target_temp_selector",
    "conf_stay_connected",
)

# based on https://github.com/home-assistant/example-custom-config/tree/master/custom_components/detailed_hello_world_push


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Hello World from a config entry."""

    # Store an instance of the "connecting" class that does the work of speaking
    # with your actual devices.

    thermostat = Thermostat(
        mac=entry.data["mac"],
        name=entry.data["name"],
        adapter=entry.options.get(CONF_ADAPTER, DEFAULT_ADAPTER),
        hass=hass,
        encryption_key=lambda: encryption_key(hass, entry),
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = thermostat

    entry.async_on_unload(entry.add_update_listener(update_listener))

    # This creates each HA object for each platform your device requires.
    # It's done by calling the `async_setup_entry` function in each platform module.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    async_follow_bthome(hass, entry, thermostat)
    async_give_key_to_bthome(hass, entry)
    async_register_services(hass)

    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Drop the options of versions before 7."""
    if entry.version > 1:
        return False  # from a newer version
    if entry.minor_version < 2:
        options = {k: v for k, v in entry.options.items() if k not in REMOVED_OPTIONS}
        # The external sensor used to apply only with this choice; now it applies whenever it is set.
        if entry.options.get("conf_current_temp_selector") != "ENTITY":
            options.pop(CONF_EXTERNAL_TEMP_SENSOR, None)
        hass.config_entries.async_update_entry(entry, options=options, minor_version=2)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    # This is called when an entry/configured device is to be removed. The class
    # needs to unload itself, and remove callbacks. See the classes for further
    # details
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        thermostat = hass.data[DOMAIN].pop(entry.entry_id)
        thermostat.shutdown()
    return unload_ok


async def update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Update listener. Called when integration options are changed"""
    await hass.config_entries.async_reload(entry.entry_id)

"""Support for EQ3 devices."""
from __future__ import annotations

import logging
from pathlib import Path
from .python_eq3bt.eq3bt.eq3btsmart import BROKE_OFF, PIN_OFF, Thermostat

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration

from .bthome import async_follow_bthome, async_give_key_to_bthome, encryption_key
from .lost_clock import async_watch_lost_clock
from .schedule_api import async_keep_known_week, async_load_known_weeks, async_register_schedule_api
from .screen import async_register_screen_api, async_setup_screen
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
    Platform.UPDATE,
]

_LOGGER = logging.getLogger(__name__)

REMOVED_OPTIONS = (
    "scan_interval",
    "conf_current_temp_selector",
    "conf_target_temp_selector",
    "conf_stay_connected",
)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
CARDS = ("eq3-screen-card.js", "eq3-schedule-card.js")


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Once per Home Assistant: the screen's websocket API, and the screen card for dashboards."""
    async_register_screen_api(hass)
    async_register_schedule_api(hass)
    await async_load_known_weeks(hass)
    # The cards are served and loaded with every dashboard, so they need no install of their own.
    # The version in their URL makes browsers fetch them again after an update.
    if "http" in hass.config.components:
        from homeassistant.components.http import StaticPathConfig

        folder = Path(__file__).parent / "frontend"
        await hass.http.async_register_static_paths(
            [StaticPathConfig(f"/{DOMAIN}/{card}", str(folder / card), False) for card in CARDS]
        )
        if "frontend" in hass.config.components:
            from homeassistant.components.frontend import add_extra_js_url

            version = (await async_get_integration(hass, DOMAIN)).version
            for card in CARDS:
                add_extra_js_url(hass, f"/{DOMAIN}/{card}?v={version}")
    return True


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
    async_watch_lost_clock(hass, entry, thermostat)
    async_setup_screen(hass, entry, thermostat)
    async_show_version_on_device(hass, entry, thermostat)
    async_keep_known_week(hass, entry, thermostat)
    async_give_key_to_bthome(hass, entry)
    async_register_services(hass)

    return True


@callback
def async_show_version_on_device(hass: HomeAssistant, entry: ConfigEntry, thermostat: Thermostat) -> None:
    """The device page shows the firmware version the scan read, whichever entities are enabled."""

    @callback
    def sync() -> None:
        if not (version := thermostat.firmware_version):
            return
        registry = dr.async_get(hass)
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
            if device.sw_version != version:
                registry.async_update_device(device.id, sw_version=version)

    entry.async_on_unload(thermostat.register_update_callback(sync))
    sync()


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
    await hass.data[DOMAIN][entry.entry_id].async_wait_for_update()  # cut short, it would not heat
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        thermostat = hass.data[DOMAIN].pop(entry.entry_id)
        thermostat.shutdown()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    for note in PIN_OFF, BROKE_OFF:
        ir.async_delete_issue(hass, DOMAIN, f"{note}_{format_mac(entry.data['mac'])}")


async def update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Update listener. Called when integration options are changed"""
    await hass.config_entries.async_reload(entry.entry_id)

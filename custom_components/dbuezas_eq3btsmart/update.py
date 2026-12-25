"""Updates to the newest 2.0x firmware, both chips."""
import asyncio
import logging
from datetime import timedelta
from typing import Any

from homeassistant.components.update import UpdateDeviceClass, UpdateEntity, UpdateEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN
from .entity import EQ3Entity, async_add_on_custom_firmware
from .firmware import FirmwareCoordinator, Release, async_download, async_get_coordinator
from .python_eq3bt.eq3bt.eq3btsmart import BROKE_OFF, PIN_OFF, Thermostat

_LOGGER = logging.getLogger(__name__)

PIN_INTERVAL = timedelta(minutes=10)  # a PIN that an update left off is tried again


async def async_setup_entry(
    hass: HomeAssistant, config_entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    if not hasattr(UpdateEntity, "update_percentage"):
        return  # Home Assistant before 2024.12
    eq3 = hass.data[DOMAIN][config_entry.entry_id]
    # Known from before: a thermostat left in update mode does not say its version, and needs this most.
    known = er.async_get(hass).async_get_entity_id("update", DOMAIN, _unique_id(eq3)) is not None
    async_add_on_custom_firmware(
        config_entry, eq3, async_add_entities,
        lambda: [FirmwareUpdate(eq3, async_get_coordinator(hass))],
        when=lambda: known or eq3.custom_firmware,
    )


def _unique_id(eq3: Thermostat) -> str:
    return format_mac(eq3.mac) + "_firmware_update"


def _number(version: str) -> int:
    """2.03 -> 203, as the thermostat reports it. Without what installed_version may add."""
    major, minor = version.split()[0].split(".")
    return int(major) * 100 + int(minor)


class FirmwareUpdate(EQ3Entity, UpdateEntity):
    _always_available = True
    _attr_has_entity_name = True
    _attr_name = "Firmware"
    _attr_title = "eQ-3 2.0x firmware"
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS | UpdateEntityFeature.RELEASE_NOTES
    )

    def __init__(self, thermostat: Thermostat, releases: FirmwareCoordinator) -> None:
        self._thermostat = thermostat
        self._releases = releases
        self._attr_unique_id = _unique_id(thermostat)
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, thermostat.mac)})
        self._attr_in_progress = False
        self._last_known: int | None = None  # the main processor's version, from before the start

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) and (version := last.attributes.get("installed_version")):
            self._last_known = _number(version)
        self.async_on_remove(self._thermostat.register_update_callback(self._check_notes))
        self.async_on_remove(async_track_time_interval(self.hass, self._async_pay_pin, PIN_INTERVAL))
        self.async_on_remove(self._releases.async_add_listener(self.async_write_ha_state))

    @property
    def _main_version(self) -> int | None:
        version = self._thermostat.firmware_version
        return int(version) if version else self._last_known

    @property
    def _radio_missing(self) -> bool:
        """Only the main processor was updated."""
        release, radio = self._releases.data, self._thermostat.radio_version
        return bool(
            release and radio and self._main_version == release.main.expect and radio != release.radio.expect
        )

    @property
    def installed_version(self) -> str | None:
        if (version := self._main_version) is None:
            return None
        text = f"{version // 100}.{version % 100:02}"
        return f"{text} (Bluetooth chip not updated)" if self._radio_missing else text

    @property
    def latest_version(self) -> str | None:
        if (self._main_version or 200) < 200:
            return None  # put back on eQ-3's firmware: the way from there to 2.0x is the web page
        return self._releases.data and self._releases.data.version

    @property
    def release_url(self) -> str | None:
        return self._releases.data and self._releases.data.url

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        return self._radio_missing or _number(latest_version) > (self._main_version or 0)

    async def async_release_notes(self) -> str | None:
        return self._releases.data and self._releases.data.notes

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        if self._releases.data is None:
            await self._releases.async_refresh()
        if (release := self._releases.data) is None:
            raise HomeAssistantError("The newest firmware is not known yet: GitHub did not answer")
        if self.installed_version and not self.version_is_newer(release.version, self.installed_version):
            raise HomeAssistantError(f"{self._thermostat.name} has the newest firmware already")
        # In its own task: ending the script that called this must not cut the transfer short.
        await asyncio.shield(self.hass.async_create_task(self._async_install(release), f"update {self.entity_id}"))

    async def _async_install(self, release: Release) -> None:
        self._show(True)
        try:
            main = await async_download(self.hass, release.main)
            radio = await async_download(self.hass, release.radio)
            await self._thermostat.async_install_firmware(
                main, release.main.expect, radio, release.radio.expect,
                self._show_progress, self._note, self._noted(PIN_OFF),
            )
        finally:
            self._show(False)

    def _issue_id(self, note: str) -> str:
        return f"{note}_{format_mac(self._thermostat.mac)}"

    def _noted(self, note: str) -> bool:
        return ir.async_get(self.hass).async_get_issue(DOMAIN, self._issue_id(note)) is not None

    async def _async_pay_pin(self, now=None) -> None:
        # After a transfer that broke off it takes an update first.
        if not self._noted(PIN_OFF) or self._noted(BROKE_OFF) or self._thermostat.updating:
            return
        try:
            await self._thermostat.async_turn_pin_back_on()
            self._note(PIN_OFF, False)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("[%s] its PIN is still off: %r", self._thermostat.name, err)

    @callback
    def _note(self, note: str, is_so: bool) -> None:
        """A repair. Kept over a restart: if the update is cut short, nothing else knows."""
        if not is_so:
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(note))
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id(note),
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=note,
            translation_placeholders={"name": self._thermostat.name},
        )

    @callback
    def _check_notes(self) -> None:
        """The owner may have put it right."""
        if self._thermostat.updating:
            return
        if self._thermostat.access and self._thermostat.access.pin_gate_on:
            self._note(PIN_OFF, False)
        if self._thermostat.read_ok:
            self._note(BROKE_OFF, False)

    def _show_progress(self, percentage: float) -> None:
        self._show(True, int(percentage))

    def _show(self, in_progress: bool, percentage: int | None = None) -> None:
        """In progress without a percentage: it waits for its turn."""
        if (self._attr_in_progress, self._attr_update_percentage) == (in_progress, percentage):
            return
        self._attr_in_progress, self._attr_update_percentage = in_progress, percentage
        self.async_write_ha_state()

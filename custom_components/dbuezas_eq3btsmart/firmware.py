"""The newest 2.0x firmware, from the GitHub Releases of dbuezas/eq3-custom-fw."""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import timedelta

from aiohttp import ClientError
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

LATEST = "https://api.github.com/repos/dbuezas/eq3-custom-fw/releases/latest"
INTERVAL = timedelta(hours=12)
RETRY = timedelta(minutes=10)  # as when Home Assistant starts before the router
COORDINATOR = f"{DOMAIN}_firmware"  # in hass.data


@dataclass(frozen=True)
class Image:
    url: str
    sha256: str  # of the file
    size: int  # what the chip receives: the STM8's file is hex text, twice as long
    expect: int | str  # what the chip reports once it runs it


@dataclass(frozen=True)
class Release:
    version: str
    url: str
    notes: str
    main: Image
    radio: Image


async def _get(hass: HomeAssistant, url: str):
    response = await async_get_clientsession(hass).get(url, timeout=30)
    response.raise_for_status()
    return response


class FirmwareCoordinator(DataUpdateCoordinator[Release]):
    """One for all the thermostats."""

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=None, name="eQ-3 firmware releases", update_interval=INTERVAL
        )

    async def _async_update_data(self) -> Release:
        self.update_interval = RETRY
        release = await self._async_newest()
        self.update_interval = INTERVAL
        return release

    async def _async_newest(self) -> Release:
        try:
            release = await (await _get(self.hass, LATEST)).json()
            files = {asset["name"]: asset["browser_download_url"] for asset in release["assets"]}
            info = await (await _get(self.hass, files["firmware.json"])).json(content_type=None)

            def image(chip: str) -> Image:
                about = info[chip]
                return Image(files[about["file"]], about["sha256"], about["bytes"], about["expect"])

            return Release(
                info["version"], release["html_url"], release["body"] or "", image("stm8"), image("radio")
            )
        except (ClientError, TimeoutError, KeyError, ValueError) as err:
            raise UpdateFailed(f"the newest eQ-3 firmware could not be read from GitHub: {err!r}") from err


@callback
def async_get_coordinator(hass: HomeAssistant) -> FirmwareCoordinator:
    if COORDINATOR not in hass.data:
        hass.data[COORDINATOR] = coordinator = FirmwareCoordinator(hass)
        hass.async_create_background_task(coordinator.async_refresh(), coordinator.name)
    return hass.data[COORDINATOR]


async def async_download(hass: HomeAssistant, image: Image) -> bytes:
    """The bytes for the chip, checked against the release."""
    try:
        data = await (await _get(hass, image.url)).read()
    except (ClientError, TimeoutError) as err:
        raise HomeAssistantError(f"The firmware could not be downloaded: {err!r}") from err
    whole = hashlib.sha256(data).hexdigest() == image.sha256
    if whole and image.url.endswith(".enc"):
        data = bytes.fromhex(data.decode())
    if not whole or len(data) != image.size:
        raise HomeAssistantError("The downloaded firmware is damaged. Nothing was installed")
    return data

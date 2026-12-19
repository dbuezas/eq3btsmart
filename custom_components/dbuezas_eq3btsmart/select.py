"""The 2.0x firmware's settings that pick one of a few choices."""
from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import EQ3ConfigEntity, async_add_on_custom_firmware
from .python_eq3bt.eq3bt import settings as cfg
from .python_eq3bt.eq3bt.eq3btsmart import Thermostat

# The thermostat's numbers, in order; the labels are what the web app says.
DESCALING = ["Every week", "Every 4 weeks", "Every 8 weeks", "Never"]  # 0..3
TOP_BAR = ["Schedule", "Valve"]  # idle-screen mask bit 4
BROADCAST_INTERVAL = ["0.5 s", "1 s", "2 s"]  # 1..3


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    eq3 = hass.data[DOMAIN][config_entry.entry_id]
    async_add_on_custom_firmware(
        config_entry,
        eq3,
        async_add_entities,
        lambda: [Descaling(eq3), TopBar(eq3), BroadcastInterval(eq3)],
    )


class Base(EQ3ConfigEntity, SelectEntity):
    def _index(self) -> int | None:
        raise NotImplementedError

    def _value(self):
        return self._index()

    @property
    def current_option(self) -> str | None:
        index = self._index()
        return None if index is None else self._attr_options[index]


class Descaling(Base):
    """How often the valve pin is driven its full travel, so limescale cannot seize it."""

    _attr_options = DESCALING

    def __init__(self, thermostat: Thermostat) -> None:
        super().__init__(thermostat, "Descaling")

    def _index(self):
        settings = self._thermostat.settings
        return settings.descale if settings and settings.descale < len(DESCALING) else None

    async def async_select_option(self, option: str) -> None:
        await self._send(self._thermostat.async_change_settings(descale=DESCALING.index(option)))


class TopBar(Base):
    """What the bar across the top of the display shows."""

    _attr_options = TOP_BAR

    def __init__(self, thermostat: Thermostat) -> None:
        super().__init__(thermostat, "Top bar")

    def _index(self):
        settings = self._thermostat.settings
        return settings and int(bool(settings.screen_mask & cfg.SCREEN_BAR_VALVE))

    async def async_select_option(self, option: str) -> None:
        valve = option == "Valve"  # applied to the mask as read now, so the screens are kept
        await self._send(self._thermostat.async_change_settings(
            screen_mask=lambda mask: mask | cfg.SCREEN_BAR_VALVE if valve else mask & ~cfg.SCREEN_BAR_VALVE
        ))


class BroadcastInterval(Base):
    """How often the thermostat announces itself: faster shows up sooner, slower saves battery."""

    _attr_options = BROADCAST_INTERVAL

    def __init__(self, thermostat: Thermostat) -> None:
        super().__init__(thermostat, "Broadcast interval")

    def _index(self):
        interval = self._thermostat.adv_interval
        return None if interval is None else interval - 1

    async def async_select_option(self, option: str) -> None:
        await self._send(self._thermostat.async_set_adv_interval(BROADCAST_INTERVAL.index(option) + 1))

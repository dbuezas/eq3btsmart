"""The thermostat's buttons and wheel, as the 2.0x firmware's BTHome broadcast reports them."""
from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import EQ3Entity, async_add_on_custom_firmware
from .python_eq3bt.eq3bt.eq3btsmart import Thermostat

# BTHome's own event types (its event platform), so an automation reads the same names on both.
BUTTON_EVENTS = [
    "press", "double_press", "triple_press", "long_press", "long_double_press", "long_triple_press", "hold_press",
]
WHEEL_EVENTS = ["rotate_left", "rotate_right"]


async def async_setup_entry(
    hass: HomeAssistant, config_entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    eq3 = hass.data[DOMAIN][config_entry.entry_id]
    async_add_on_custom_firmware(
        config_entry,
        eq3,
        async_add_entities,
        lambda: [
            ControlEvent(eq3, "boost", "Boost button"),
            ControlEvent(eq3, "mode", "Mode button"),
            ControlEvent(eq3, "comfort", "Comfort button"),
            ControlEvent(eq3, "wheel", "Wheel"),
        ],
        when=lambda: eq3.broadcasts,  # from the broadcast: no connection needed first
    )


class ControlEvent(EQ3Entity, EventEntity):
    _attr_has_entity_name = True

    def __init__(self, thermostat: Thermostat, control: str, name: str) -> None:
        self._thermostat = thermostat
        self._control = control
        self._attr_name = name
        self._attr_unique_id = format_mac(thermostat.mac) + "_" + name
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, thermostat.mac)})
        if control == "wheel":
            self._attr_event_types = WHEEL_EVENTS
            self._attr_icon = "mdi:knob"
        else:
            self._attr_event_types = BUTTON_EVENTS
            self._attr_device_class = EventDeviceClass.BUTTON

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._thermostat.register_button_callback(self._on_button))

    @callback
    def _on_button(self, control: str, event_type: str, properties: dict) -> None:
        if control == self._control and event_type in self._attr_event_types:
            self._trigger_event(event_type, properties)
            self.async_write_ha_state()

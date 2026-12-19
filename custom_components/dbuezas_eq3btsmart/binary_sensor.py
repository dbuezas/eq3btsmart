from .const import CONF_DEBUG_MODE, DOMAIN
import json
import logging

from homeassistant.helpers.device_registry import format_mac
from .entity import EQ3Entity, async_add_on_custom_firmware
from .python_eq3bt.eq3bt.eq3btsmart import Thermostat
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add sensors for passed config_entry in HA."""
    eq3 = hass.data[DOMAIN][config_entry.entry_id]
    debug_mode = config_entry.options.get(CONF_DEBUG_MODE, False)
    new_devices = [
        BatterySensor(eq3),
        WindowOpenSensor(eq3),
        DSTSensor(eq3),
    ]
    async_add_entities(new_devices)
    # Sent from the 2.01 firmware on: added once the broadcast carries it.
    async_add_on_custom_firmware(
        config_entry, eq3, async_add_entities, lambda: [LinkInUseSensor(eq3)],
        when=lambda: eq3.link_taken is not None,
    )
    if debug_mode:
        new_devices = [
            BusySensor(eq3),
            ConnectedSensor(eq3),
        ]
        async_add_entities(new_devices)


class Base(EQ3Entity, BinarySensorEntity):
    def __init__(self, _thermostat: Thermostat):
        self._thermostat = _thermostat
        self._attr_has_entity_name = True

    @property
    def unique_id(self) -> str:
        assert self.name
        return format_mac(self._thermostat.mac) + "_" + self.name

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._thermostat.mac)},
        )


class LinkInUseSensor(Base):
    """Some client holds the thermostat's only link (this integration, or a phone): another one
    cannot connect meanwhile. From the BTHome broadcast."""

    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_name = "Link in use"
        self._attr_icon = "mdi:bluetooth-connect"

    @property
    def is_on(self):
        return self._thermostat.link_taken


class BusySensor(Base):
    _always_available = True

    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_name = "Busy"

    @property
    def is_on(self):
        return self._thermostat._conn._lock.locked()


def json_serial(obj):
    """JSON serializer for objects not serializable by default json code"""
    # raise TypeError ("Type %s not serializable" % type(obj))
    return None


class ConnectedSensor(Base):
    _always_available = True

    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_name = "Connected"
        self._attr_device_class = "connectivity"

    @property
    def extra_state_attributes(self):
        """Return the device specific state attributes."""
        if (device := self._thermostat._conn._ble_device) is None:
            return None
        if (details := device.details) is None:
            return None
        if "props" not in details:
            return None

        return json.loads(json.dumps(details["props"], default=json_serial))

    @property
    def is_on(self):
        if self._thermostat._conn._conn is None:
            return False
        return self._thermostat._conn._conn.is_connected


class BatterySensor(Base):
    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Battery"
        self._attr_device_class = "battery"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def is_on(self):
        return self._thermostat.low_battery


class WindowOpenSensor(Base):
    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Window Open"
        self._attr_device_class = "window"

    @property
    def is_on(self):
        return self._thermostat.window_open


class DSTSensor(Base):
    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "dSt"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def is_on(self):
        return self._thermostat.dst

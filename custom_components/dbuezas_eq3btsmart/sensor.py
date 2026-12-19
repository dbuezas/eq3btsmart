import logging

from homeassistant.components import bluetooth
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import UnitOfElectricPotential
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_DEBUG_MODE, DOMAIN
from .entity import EQ3Entity, async_add_on_custom_firmware
from .python_eq3bt.eq3bt.eq3btsmart import Thermostat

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
        ValveSensor(eq3),
        AwayEndSensor(eq3),
        SerialNumberSensor(eq3),
        FirmwareVersionSensor(eq3),
    ]
    async_add_entities(new_devices)
    # From the broadcast: added as soon as one is heard, without waiting for a connection.
    async_add_on_custom_firmware(
        config_entry, eq3, async_add_entities, lambda: [BatteryVoltageSensor(eq3)], when=lambda: eq3.broadcasts
    )
    if debug_mode:
        new_devices = [
            SignalStrengthSensor(eq3),
            MacSensor(eq3),
            PathSensor(eq3),
        ]
        async_add_entities(new_devices)


class Base(EQ3Entity, SensorEntity):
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


class BatteryVoltageSensor(Base):
    """From the BTHome broadcast of the 2.0x firmware."""

    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Battery voltage"
        self._attr_device_class = SensorDeviceClass.VOLTAGE
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_native_unit_of_measurement = UnitOfElectricPotential.VOLT
        self._attr_suggested_display_precision = 2

    @property
    def available(self) -> bool:
        return super().available and self._thermostat.battery_voltage is not None

    @property
    def native_value(self):
        return self._thermostat.battery_voltage


class ValveSensor(Base):
    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Valve"
        self._attr_icon = "mdi:pipe-valve"
        self._attr_native_unit_of_measurement = "%"

    @property
    def state(self):
        return self._thermostat.valve_state


class AwayEndSensor(Base):
    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Away until"
        self._attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self):
        away_end = self._thermostat.away_end if self._thermostat.away else None
        # The thermostat's clock is set from datetime.now(), this machine's local time.
        return away_end.astimezone() if away_end else None


class SignalStrengthSensor(Base):
    _always_available = True

    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Signal strength"
        self._attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
        self._attr_native_unit_of_measurement = "dBm"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        # The last advertisement needs no connection, which may be a day apart: read it every 30 s.
        self._attr_should_poll = True

    @property
    def native_value(self):
        info = bluetooth.async_last_service_info(
            self.hass, self._thermostat.mac.upper(), connectable=False
        )
        return info.rssi if info else self._thermostat._conn.rssi


class SerialNumberSensor(Base):
    _always_available = True

    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Serial"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def state(self):
        return self._thermostat.device_serial


class FirmwareVersionSensor(Base):
    _always_available = True

    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Firmware Version"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._sync_device_version()  # the first scan may have asked before this was added

    def _on_updated(self) -> None:
        self._sync_device_version()
        super()._on_updated()

    def _sync_device_version(self) -> None:
        # The climate entity's scan asks for the version; the device page shows it too.
        version = self._thermostat.firmware_version
        entry = self.registry_entry
        if version and entry and entry.device_id:
            device = dr.async_get(self.hass).async_get(entry.device_id)
            if device and device.sw_version != version:
                dr.async_get(self.hass).async_update_device(entry.device_id, sw_version=version)

    @property
    def state(self):
        return self._thermostat.firmware_version


class MacSensor(Base):
    _always_available = True

    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "MAC"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def state(self):
        return self._thermostat.mac


class PathSensor(Base):
    _always_available = True

    def __init__(self, _thermostat: Thermostat):
        super().__init__(_thermostat)
        self._attr_name = "Path"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def state(self):
        if self._thermostat._conn._conn == None:
            return None

        if not hasattr(self._thermostat._conn._conn._backend, "_device_path"):
            return None

        return self._thermostat._conn._conn._backend._device_path

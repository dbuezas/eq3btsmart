"""Support for dbuezas_eQ-3 Bluetooth Smart thermostats."""

from __future__ import annotations

import logging

from homeassistant.components.climate import ClimateEntity, HVACMode
from homeassistant.components.climate.const import (
    ATTR_HVAC_MODE,
    PRESET_NONE,
    ClimateEntityFeature,
    HVACAction,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_TEMPERATURE,
    PRECISION_TENTHS,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, format_mac
from homeassistant.helpers.entity import DeviceInfo, EntityPlatformState
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

from .const import (
    CONF_EXTERNAL_TEMP_SENSOR,
    DOMAIN,
    EQ_TO_HA_HVAC,
    SCAN_INTERVAL,
    SCAN_INTERVAL_WITHOUT_BTHOME,
    HA_TO_EQ_HVAC,
    Preset,
)
from .entity import EQ3Entity
from .python_eq3bt.eq3bt.eq3btsmart import (
    EQ3BT_MAX_TEMP,
    EQ3BT_OFF_TEMP,
    Mode,
    Thermostat,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add cover for passed entry in HA."""
    eq3 = hass.data[DOMAIN][config_entry.entry_id]

    new_entities = [
        EQ3Climate(
            thermostat=eq3,
            conf_external_temp_sensor=config_entry.options.get(
                CONF_EXTERNAL_TEMP_SENSOR, ""
            ),
        )
    ]
    _LOGGER.debug("[%s] created climate entity", eq3.name)

    async_add_entities(
        new_entities,
        update_before_add=False,
    )


# Home Assistant 2026.11 renamed the climate temperatures to native_* (the old names stop working in
# 2027.11). The new names are the ones written below; an older Home Assistant gets the old ones too.
NATIVE_NAMES = hasattr(ClimateEntity, "native_target_temperature")


class EQ3Climate(EQ3Entity, ClimateEntity):
    """Representation of an eQ-3 Bluetooth Smart thermostat."""

    def __init__(
        self,
        thermostat: Thermostat,
        conf_external_temp_sensor: str,
    ):
        """Initialize the thermostat."""
        self._thermostat = thermostat
        self._conf_external_temp_sensor = conf_external_temp_sensor
        self._target_temperature_to_set = None
        self._is_setting_temperature = False
        self._cancel_timer = None
        # This is the main entity of the device and should use the device name.
        # See https://developers.home-assistant.io/docs/core/entity#has_entity_name-true-mandatory-for-new-integrations
        self._attr_has_entity_name = True
        self._attr_name = None
        self._attr_supported_features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.PRESET_MODE
            | ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF  # Home Assistant's own turn_off sets HVACMode.OFF
        )
        self._attr_native_temperature_unit = UnitOfTemperature.CELSIUS
        if not NATIVE_NAMES:
            self._attr_temperature_unit = UnitOfTemperature.CELSIUS
        self._attr_precision = PRECISION_TENTHS
        self._attr_hvac_modes = list(HA_TO_EQ_HVAC)
        self._attr_min_temp = EQ3BT_OFF_TEMP
        self._attr_max_temp = EQ3BT_MAX_TEMP
        # "none" too: it is what preset_mode reports, and a scene sets it back.
        self._attr_preset_modes = [PRESET_NONE, *Preset]
        self._attr_unique_id = format_mac(self._thermostat.mac)
        self._attr_should_poll = False

        _LOGGER.debug(
            "[%s] created climate entity, external temperature sensor: %s",
            self.name,
            conf_external_temp_sensor,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Not awaited by Home Assistant's start, which an unreachable thermostat would hold up.
        self.platform.config_entry.async_create_background_task(
            self.hass, self._async_first_scan(), f"{DOMAIN} first scan {self.entity_id}"
        )
        # Follow the external sensor live, not only when the thermostat itself changes.
        if self._conf_external_temp_sensor:
            self.async_on_remove(
                async_track_state_change_event(
                    self.hass, [self._conf_external_temp_sensor], self._on_external_temp
                )
            )

    @callback
    def _on_external_temp(self, event) -> None:
        if self.entity_id is not None:
            self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        if self._cancel_timer:
            self._cancel_timer()

    async def _async_first_scan(self):
        await self._thermostat.async_wait_until_seen(SCAN_INTERVAL.total_seconds())
        await self._async_scan_loop()

    async def _async_scan_loop(self, now=None):
        await self.async_scan()
        if self._platform_state != EntityPlatformState.REMOVED:
            # Once a day with BTHome; every 10 minutes without it, or while the firmware or a setting
            # is not read yet (so a read that failed does not leave them out for a day).
            known = self._thermostat.advertising is not None and self._thermostat.config_read
            known = known and not self._thermostat.updating  # then it was not read
            interval = SCAN_INTERVAL if known else SCAN_INTERVAL_WITHOUT_BTHOME
            self._cancel_timer = async_call_later(self.hass, interval, self._async_scan_loop)

    @callback
    def _on_updated(self):
        if self._target_temperature_to_set == self._thermostat.target_temperature:
            self._is_setting_temperature = False
        if not self._is_setting_temperature:
            # temperature may have been updated from the thermostat
            self._target_temperature_to_set = self._thermostat.target_temperature
        self.schedule_update_ha_state()

    @property
    def hvac_action(self) -> str | None:
        """Return the current running hvac operation."""
        if self._thermostat.mode == Mode.Unknown or self._thermostat.valve_state is None:
            return None
        if self._thermostat.mode == Mode.Off:
            return HVACAction.OFF
        if self._thermostat.valve_state == 0:
            return HVACAction.IDLE
        return HVACAction.HEATING

    @property
    def native_current_temperature(self):
        """The external sensor's temperature if one is set, else the thermostat's own.

        Without BTHome (stock firmware) the thermostat has no room temperature to give: like Home
        Assistant's own eq3btsmart, show the target it reports.
        """
        if not self._conf_external_temp_sensor:
            if self._thermostat.advertising is None:
                return self._thermostat.target_temperature
            return self._thermostat.room_temperature
        state = self.hass.states.get(self._conf_external_temp_sensor)
        try:
            return float(state.state) if state else None
        except ValueError:
            return None

    @property
    def native_target_temperature(self):
        """Return the temperature we try to reach."""
        # What was asked for shows at once, until the thermostat reports it.
        return self._target_temperature_to_set

    if not NATIVE_NAMES:
        current_temperature = native_current_temperature
        target_temperature = native_target_temperature

    async def async_set_temperature(self, **kwargs):
        """Set new target temperature."""
        # We can also set the HVAC mode when setting the temperature.
        # This needs to be done before changing the temperature because
        # changing the mode might change the temperature.
        if ATTR_HVAC_MODE in kwargs:
            mode = kwargs.get(ATTR_HVAC_MODE)
            assert mode != None
            # Setting the mode to off while change the tempreature doesn't make sense.
            if mode != HVACMode.OFF:
                await self.async_set_hvac_mode(mode)
            else:
                _LOGGER.warning(
                    "[%s] Can't change temperature while changing HVAC mode to off. Ignoring mode change.",
                    self._thermostat.name,
                )

        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return
        temperature = round(temperature * 2) / 2  # increments of 0.5
        temperature = min(temperature, self.max_temp)
        temperature = max(temperature, self.min_temp)

        self._is_setting_temperature = True
        self._target_temperature_to_set = temperature
        # show current temp now
        self.async_schedule_update_ha_state()

        try:
            await self._thermostat.async_set_target_temperature(temperature)
        except Exception:
            self._drop_pending(temperature)
            raise
        if self._target_temperature_to_set == temperature:  # not replaced by a newer request
            self._is_setting_temperature = False

    def _drop_pending(self, asked) -> None:
        """After a failed command: show what the thermostat reports. Nothing is retried."""
        if self._target_temperature_to_set != asked:
            return  # a newer request replaced it
        self._target_temperature_to_set = self._thermostat.target_temperature
        self._is_setting_temperature = False
        self.async_schedule_update_ha_state()

    @property
    def hvac_mode(self):
        """Return the current operation mode."""
        if self._thermostat.mode == Mode.Unknown:
            return None

        return EQ_TO_HA_HVAC[self._thermostat.mode]

    async def async_set_hvac_mode(self, hvac_mode):
        """Set operation mode."""
        if hvac_mode == HVACMode.OFF:
            self._target_temperature_to_set = EQ3BT_OFF_TEMP
            self._is_setting_temperature = True
        else:  # auto or manual/heat
            self._target_temperature_to_set = self._thermostat.target_temperature
            self._is_setting_temperature = False
        self.async_schedule_update_ha_state()
        asked = self._target_temperature_to_set

        try:
            await self._thermostat.async_set_mode(HA_TO_EQ_HVAC[hvac_mode])
        except Exception:
            self._drop_pending(asked)
            raise

    @property
    def preset_mode(self):
        """Return the current preset mode, e.g., home, away, temp.
        Requires SUPPORT_PRESET_MODE.
        Only one of preset_modes: an open window and a low battery have their own binary sensors.
        """
        if self._thermostat.boost:
            return Preset.BOOST
        if self._thermostat.away:
            return Preset.AWAY
        if self._thermostat.window_open:
            return PRESET_NONE  # the target is the window's: equal to eco, it is still not eco
        if self._thermostat.target_temperature == self._thermostat.eco_temperature:
            return Preset.ECO
        if self._thermostat.target_temperature == self._thermostat.comfort_temperature:
            return Preset.COMFORT
        if self._thermostat.mode == Mode.On:
            return Preset.OPEN
        return PRESET_NONE

    async def async_turn_on(self) -> None:
        """Back to the schedule."""
        await self.async_set_hvac_mode(HVACMode.AUTO)

    async def async_set_preset_mode(self, preset_mode):
        """Set new preset mode."""
        match preset_mode:
            case "none":  # PRESET_NONE
                if self._thermostat.boost:
                    await self._thermostat.async_set_boost(False)
                if self._thermostat.away:
                    await self._thermostat.async_set_away(False)
            case Preset.BOOST:
                await self._thermostat.async_set_boost(True)
            case Preset.AWAY:
                await self._thermostat.async_set_away(True)
            case Preset.ECO:
                if self._thermostat.boost:
                    await self._thermostat.async_set_boost(False)
                if self._thermostat.away:
                    await self._thermostat.async_set_away(False)

                await self._thermostat.async_activate_eco()
            case Preset.COMFORT:
                if self._thermostat.boost:
                    await self._thermostat.async_set_boost(False)
                if self._thermostat.away:
                    await self._thermostat.async_set_away(False)

                await self._thermostat.async_activate_comfort()
            case Preset.OPEN:
                if self._thermostat.boost:
                    await self._thermostat.async_set_boost(False)
                if self._thermostat.away:
                    await self._thermostat.async_set_away(False)

                await self._thermostat.async_set_mode(Mode.On)

        # by now, the target temperature should have been (maybe set) and fetched
        self._target_temperature_to_set = self._thermostat.target_temperature
        self._is_setting_temperature = False

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            name=self._thermostat.name,
            manufacturer="eQ-3 AG",
            model="CC-RT-BLE-EQ",
            identifiers={(DOMAIN, self._thermostat.mac)},
            sw_version=self._thermostat.firmware_version,
            connections={(CONNECTION_BLUETOOTH, self._thermostat.mac)},
        )

    async def async_scan(self):
        """Update the data from the thermostat."""
        if self._thermostat.updating:
            return
        try:
            await self._thermostat.async_update()
        except Exception as ex:
            self._thermostat.handle_read_failed()
            _LOGGER.error(
                "[%s] Error updating: %s",
                self._thermostat.name,
                ex,
            )
            return  # not reached: the settings would only wait out a second timeout
        # Apart: a failed settings read must not mark a thermostat whose status was read as lost.
        try:
            await self._thermostat.async_read_config()  # the version once; the 2.0x settings
        except Exception as ex:  # noqa: BLE001
            _LOGGER.warning("[%s] Error reading the settings: %s", self._thermostat.name, ex)

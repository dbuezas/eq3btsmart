"""Constants for EQ3 Bluetooth Smart Radiator Valves."""
from datetime import timedelta
from .python_eq3bt.eq3bt.eq3btsmart import Mode
from homeassistant.components.climate import HVACMode
from enum import Enum

DOMAIN = "dbuezas_eq3btsmart"
from homeassistant.components.climate.const import (
    PRESET_AWAY,
    PRESET_BOOST,
    PRESET_ECO,
    PRESET_COMFORT,
)

EQ_TO_HA_HVAC = {
    Mode.Off: HVACMode.OFF,
    Mode.On: HVACMode.HEAT,
    Mode.Auto: HVACMode.AUTO,
    Mode.Manual: HVACMode.HEAT,
}

HA_TO_EQ_HVAC = {
    HVACMode.OFF: Mode.Off,
    HVACMode.AUTO: Mode.Auto,
    HVACMode.HEAT: Mode.Manual,
}


class Preset(str, Enum):
    ECO = PRESET_ECO
    COMFORT = PRESET_COMFORT
    BOOST = PRESET_BOOST
    AWAY = PRESET_AWAY
    OPEN = "Open"


CONF_ADAPTER = "conf_adapter"
CONF_EXTERNAL_TEMP_SENSOR = "conf_external_temp_sensor"
CONF_DEBUG_MODE = "conf_debug_mode"
CONF_ENCRYPTION_KEY = "conf_encryption_key"

# The state comes from the BTHome broadcast; a read is a fallback, and each costs battery.
SCAN_INTERVAL = timedelta(days=1)
# Without BTHome (stock firmware) a read is the only way to see a change made on the thermostat.
SCAN_INTERVAL_WITHOUT_BTHOME = timedelta(minutes=10)


class Adapter(str, Enum):
    AUTO = "AUTO"
    LOCAL = "LOCAL"


DEFAULT_ADAPTER = Adapter.AUTO

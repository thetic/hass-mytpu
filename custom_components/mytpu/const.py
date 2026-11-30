"""Constants for the Tacoma Public Utilities integration."""

from homeassistant.const import UnitOfVolume

DOMAIN = "mytpu"

CONF_POWER_SERVICE = "power_service"
CONF_WATER_SERVICE = "water_service"
CONF_TOKEN_DATA = "token_data"

TPU_POWER_SENSOR_ID_SUFFIX = "_energy"
TPU_WATER_SENSOR_ID_SUFFIX = "_water"

CONF_UPDATE_INTERVAL_HOURS = "update_interval_hours"
CONF_RECORD_HOURLY = "record_hourly"

# Default update interval in hours
DEFAULT_UPDATE_INTERVAL_HOURS = 1

# Hourly recording is opt-in so existing installs keep recording daily totals.
DEFAULT_RECORD_HOURLY = False

CONF_WATER_UNIT = "water_unit"

# MyTPU reports water in CCF (hundred cubic feet). The unit water statistics
# are recorded in is an option; CCF stays the default so existing installs do
# not change unless the user opts in.
DEFAULT_WATER_UNIT = UnitOfVolume.CENTUM_CUBIC_FEET
WATER_UNIT_OPTIONS = [
    UnitOfVolume.CENTUM_CUBIC_FEET,
    UnitOfVolume.CUBIC_FEET,
    UnitOfVolume.GALLONS,
    UnitOfVolume.LITERS,
    UnitOfVolume.CUBIC_METERS,
]

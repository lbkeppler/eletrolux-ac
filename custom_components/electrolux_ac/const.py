"""Constants for the Electrolux AC integration."""
from __future__ import annotations

from homeassistant.components.climate import (
    FAN_AUTO,
    FAN_HIGH,
    FAN_LOW,
    FAN_MEDIUM,
    HVACMode,
)
from homeassistant.const import Platform

DOMAIN = "electrolux_ac"

PLATFORMS: list[Platform] = [
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.BINARY_SENSOR,
]

# Config entry keys (v2): the Electrolux ONE app account.
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_COUNTRY = "country"
# v1 keys (Developer API tokens + optional app login in the options). Only
# read by the migration in __init__.py.
CONF_API_KEY = "api_key"
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_OCP_USERNAME = "ocp_username"
CONF_OCP_PASSWORD = "ocp_password"
CONF_OCP_COUNTRY = "ocp_country"
DEFAULT_COUNTRY = "BR"

# Network: one GET per poll returns every appliance with its state; the
# WebSocket pushes changes in between.
POLL_INTERVAL_MINUTES = 5
STREAM_RECONNECT_SECONDS = 10
STREAM_RECONNECT_MAX_SECONDS = 300
# Consider the stream "healthy" (reset backoff) after this many seconds connected.
STREAM_HEALTHY_SECONDS = 60
# Cloud-freeze detection (see sync.py): a forwarded command must show up in
# the reported state within this window, and a connected appliance should
# report *something* at least this often.
CLOUD_CONFIRM_SECONDS = 180
CLOUD_NO_UPDATE_SECONDS = 24 * 3600
# While the stream keeps failing, repeat the warning at most this often.
STREAM_WARNING_INTERVAL = 3600

# Capability / reported-state property names (from openapi.json)
PROP_MODE = "mode"
PROP_TARGET_TEMP_C = "targetTemperatureC"
PROP_TARGET_TEMP_F = "targetTemperatureF"
PROP_AMBIENT_TEMP_C = "ambientTemperatureC"
PROP_AMBIENT_TEMP_F = "ambientTemperatureF"
PROP_FAN_SPEED = "fanSpeedSetting"
PROP_VERTICAL_SWING = "verticalSwing"
PROP_TEMP_REPRESENTATION = "temperatureRepresentation"
PROP_EXECUTE_COMMAND = "executeCommand"
PROP_APPLIANCE_STATE = "applianceState"
PROP_FILTER_STATE = "filterState"
PROP_SLEEP_MODE = "sleepMode"
PROP_CLEAN_AIR_MODE = "cleanAirMode"
PROP_DISPLAY_LIGHT = "displayLight"
PROP_UI_LOCK_MODE = "uiLockMode"
PROP_SCHEDULER_MODE = "schedulerMode"
PROP_NETWORK_INTERFACE = "networkInterface"
PROP_FLAP_POSITION = "flapPosition"
PROP_FLAP_OSCILLATE = "flapOscillate"

# Values
UNIT_FAHRENHEIT = "FAHRENHEIT"
UNIT_CELSIUS = "CELSIUS"
STATE_RUNNING = "RUNNING"
STATE_OFF = "OFF"
CONNECTION_CONNECTED = "connected"

# API mode string <-> HA HVACMode
HVAC_MODE_MAP: dict[str, HVACMode] = {
    "COOL": HVACMode.COOL,
    "AUTO": HVACMode.AUTO,
    "DRY": HVACMode.DRY,
    "FANONLY": HVACMode.FAN_ONLY,
    "HEAT": HVACMode.HEAT,
}
HVAC_MODE_MAP_REVERSE: dict[HVACMode, str] = {
    v: k for k, v in HVAC_MODE_MAP.items()
}

# Display hint for KNOWN API fan-speed tokens -> HA's canonical fan-mode
# strings. This is only a *hint*: the climate entity builds per-appliance
# forward/reverse maps from the appliance's own ``fanSpeedSetting`` values, and
# any token NOT listed here (TURBO, or any future token) falls back to the
# lowercased token so it is never silently dropped.
FAN_DISPLAY: dict[str, str] = {
    "AUTO": FAN_AUTO,
    "LOW": FAN_LOW,
    "MIDDLE": FAN_MEDIUM,
    "HIGH": FAN_HIGH,
}

# Deprecated lossy global maps. Kept only for backward-compatibility with any
# external importer; climate no longer uses these because ``.get`` on them
# drops unknown tokens (e.g. TURBO). Prefer the per-entity maps in climate.py.
FAN_MODE_MAP: dict[str, str] = dict(FAN_DISPLAY)
FAN_MODE_MAP_REVERSE: dict[str, str] = {v: k for k, v in FAN_MODE_MAP.items()}

# "Air direction" as the ONE app shows it, for appliances with flapPosition +
# flapOscillate (e.g. YI09F). Fixed N -> oscillate OFF + position N (1..6).
# Swing ranges -> oscillate ON + position (from the app's AirDirection enum).
SWING_RANGES: dict[str, int] = {
    "swing_wide": 0,
    "swing_up": 1,
    "swing_middle": 2,
    "swing_down": 3,
}

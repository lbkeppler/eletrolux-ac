"""Diagnostics for Electrolux AC (Settings → Devices & services → Download diagnostics).

Per appliance: what the app backend declares (capabilities) and reports,
plus the live-update and cloud-sync state. Secrets are redacted.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_PASSWORD, CONF_USERNAME
from .models import ElectroluxConfigEntry

TO_REDACT = {
    CONF_USERNAME,
    CONF_PASSWORD,
    "serialNumber",
    "macAddress",
    "mac",
    "pnc",
    "email",
    "ownerId",
    "userId",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ElectroluxConfigEntry
) -> dict[str, Any]:
    coordinator = entry.runtime_data
    appliances: dict[str, Any] = {}
    for index, data in enumerate((coordinator.data or {}).values()):
        appliances[f"appliance_{index}"] = {
            "model": data.model,
            "connection_state": data.connection_state,
            "capabilities": data.capabilities,
            "reported": data.reported,
        }
    return async_redact_data(
        {
            "entry": {"data": dict(entry.data), "options": dict(entry.options)},
            "stream_connected": coordinator.stream_connected,
            "stream_last_error": coordinator.stream_last_error,
            "cloud_stale": {k: str(v) for k, v in coordinator.sync.stale.items()},
            "appliances": appliances,
        },
        TO_REDACT,
    )

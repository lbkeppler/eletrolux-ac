"""Diagnostics for Electrolux AC (Settings → Devices & services → Download diagnostics).

Includes, per appliance, what the Developer API declares and reports and — when
the Electrolux account login is set — what the app backend reports, so the
extra properties the app sees can be compared. Secrets are redacted.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import (
    CONF_ACCESS_TOKEN,
    CONF_API_KEY,
    CONF_OCP_PASSWORD,
    CONF_OCP_USERNAME,
    CONF_REFRESH_TOKEN,
)
from .models import ElectroluxConfigEntry
from .ocp import OcpError

TO_REDACT = {
    CONF_ACCESS_TOKEN,
    CONF_API_KEY,
    CONF_REFRESH_TOKEN,
    CONF_OCP_USERNAME,
    CONF_OCP_PASSWORD,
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
    for index, (aid, data) in enumerate((coordinator.data or {}).items()):
        item: dict[str, Any] = {
            "model": data.model,
            "connection_state": data.connection_state,
            "capabilities": data.capabilities,
            "reported": data.reported,
        }
        if coordinator.ocp is not None:
            try:
                state = await coordinator.ocp.async_get_state(aid)
            except OcpError as err:
                item["app_api_error"] = str(err)
            else:
                reported = (state.get("properties") or {}).get("reported") or {}
                item["app_api_reported"] = reported
                item["app_api_only_properties"] = sorted(
                    set(reported) - set(data.reported)
                )
                item["app_api_metadata"] = {
                    k: v for k, v in state.items() if k not in ("properties", "applianceId")
                }
        appliances[f"appliance_{index}"] = item
    return async_redact_data(
        {
            "entry": {"data": dict(entry.data), "options": dict(entry.options)},
            "app_api_enabled": coordinator.ocp is not None,
            "sse_connected": coordinator.sse_connected,
            "cloud_stale": {k: str(v) for k, v in coordinator.sync.stale.items()},
            "appliances": appliances,
        },
        TO_REDACT,
    )

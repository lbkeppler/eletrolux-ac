"""Diagnostics redact secrets and include the app-API view when enabled."""
from unittest.mock import AsyncMock, MagicMock

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.electrolux_ac.const import DOMAIN
from custom_components.electrolux_ac.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.electrolux_ac.models import ApplianceData
from custom_components.electrolux_ac.ocp import OcpError


def _entry(hass, ocp):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"api_key": "k", "access_token": "a", "refresh_token": "r"},
        options={"ocp_username": "me@example.com", "ocp_password": "pw"},
    )
    entry.add_to_hass(hass)
    coord = MagicMock()
    coord.ocp = ocp
    coord.sse_connected = True
    coord.sync.stale = {}
    coord.data = {
        "aid": ApplianceData(
            "aid", "AC", "ELECTROLUX", "YI09F", None,
            {"mode": {"access": "readwrite"}}, {"mode": "COOL"}, "connected",
        )
    }
    entry.runtime_data = coord
    return entry


async def test_diagnostics_redacts_and_compares(hass):
    ocp = MagicMock()
    ocp.async_get_state = AsyncMock(return_value={
        "applianceId": "aid",
        "connectionState": "Connected",
        "properties": {"reported": {"mode": "COOL", "ambientTemperatureC": 26}},
    })
    diag = await async_get_config_entry_diagnostics(hass, _entry(hass, ocp))
    assert diag["entry"]["data"]["access_token"] == "**REDACTED**"
    assert diag["entry"]["options"]["ocp_password"] == "**REDACTED**"
    assert diag["entry"]["options"]["ocp_username"] == "**REDACTED**"
    app = diag["appliances"]["appliance_0"]
    assert app["app_api_only_properties"] == ["ambientTemperatureC"]
    assert app["app_api_metadata"] == {"connectionState": "Connected"}


async def test_diagnostics_reports_app_api_error(hass):
    ocp = MagicMock()
    ocp.async_get_state = AsyncMock(side_effect=OcpError("down"))
    diag = await async_get_config_entry_diagnostics(hass, _entry(hass, ocp))
    assert diag["appliances"]["appliance_0"]["app_api_error"] == "down"


async def test_diagnostics_without_login(hass):
    diag = await async_get_config_entry_diagnostics(hass, _entry(hass, None))
    assert diag["app_api_enabled"] is False
    assert "app_api_reported" not in diag["appliances"]["appliance_0"]

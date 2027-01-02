from unittest.mock import MagicMock

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.electrolux_ac.const import DOMAIN
from custom_components.electrolux_ac.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.electrolux_ac.models import ApplianceData


async def test_diagnostics_redacts_login(hass):
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, data={"username": "me@example.com", "password": "pw", "country": "BR"}
    )
    entry.add_to_hass(hass)
    coord = MagicMock()
    coord.data = {
        "A1": ApplianceData("A1", "Ar", "ELECTROLUX", "YI09F", None, {"mode": {}}, {"mode": "COOL"}, "connected")
    }
    coord.stream_connected = True
    coord.stream_last_error = None
    coord.sync.stale = {}
    entry.runtime_data = coord
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["entry"]["data"]["username"] == "**REDACTED**"
    assert diag["entry"]["data"]["password"] == "**REDACTED**"
    assert diag["entry"]["data"]["country"] == "BR"
    assert diag["appliances"]["appliance_0"]["reported"] == {"mode": "COOL"}
    assert diag["stream_connected"] is True

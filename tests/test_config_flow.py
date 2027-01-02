from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.config_entries import SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.electrolux_ac.const import DOMAIN
from custom_components.electrolux_ac.ocp import OcpAuthError, OcpError

USER_INPUT = {"username": " Me@Example.com ", "password": "pw", "country": "br"}
SAVED = {"username": "Me@Example.com", "password": "pw", "country": "BR"}


def _patch(login=None, account="acct-1"):
    inst = MagicMock()
    inst.async_login = login or AsyncMock()
    inst.async_get_appliances = AsyncMock(return_value=[])
    inst.account_id = account
    return patch(
        "custom_components.electrolux_ac.config_flow.ElectroluxOcpClient",
        return_value=inst,
    ), inst


def _no_setup():
    return patch("custom_components.electrolux_ac.async_setup_entry", return_value=True)


async def _start(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    return result


async def test_user_flow_success(hass):
    result = await _start(hass)
    p, _ = _patch()
    with p, _no_setup():
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == SAVED
    assert result["result"].unique_id == "acct-1"
    assert result["result"].version == 2


async def test_user_flow_invalid_auth(hass):
    result = await _start(hass)
    p, _ = _patch(login=AsyncMock(side_effect=OcpAuthError("bad")))
    with p:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["errors"] == {"base": "invalid_auth"}


async def test_user_flow_cannot_connect(hass):
    result = await _start(hass)
    p, _ = _patch(login=AsyncMock(side_effect=OcpError("down", 503)))
    with p:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["errors"] == {"base": "cannot_connect"}


async def test_user_flow_already_configured(hass):
    MockConfigEntry(domain=DOMAIN, version=2, unique_id="acct-1", data=SAVED).add_to_hass(hass)
    result = await _start(hass)
    p, _ = _patch()
    with p:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_keeps_password_when_left_empty(hass):
    entry = MockConfigEntry(domain=DOMAIN, version=2, unique_id="acct-1", data=SAVED)
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    p, _ = _patch()
    with p, _no_setup():
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"username": "Me@Example.com", "country": "BR"}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data["password"] == "pw"


async def test_reauth_of_migrated_entry_adopts_app_account(hass):
    # v1 entries carried the Developer API account id (or none).
    entry = MockConfigEntry(domain=DOMAIN, version=2, unique_id="dev-sub", data={})
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    p, _ = _patch()
    with p, _no_setup():
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["reason"] == "reauth_successful"
    assert entry.unique_id == "acct-1"
    assert dict(entry.data) == SAVED


async def test_reauth_refuses_an_account_configured_elsewhere(hass):
    MockConfigEntry(domain=DOMAIN, version=2, unique_id="acct-1", data=SAVED).add_to_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, version=2, unique_id="acct-2", data=SAVED)
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    p, _ = _patch(account="acct-1")
    with p:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["reason"] == "already_configured"

from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.electrolux_ac.api import ElectroluxApiError, ElectroluxAuthError
from custom_components.electrolux_ac.const import (
    CONF_ACCESS_TOKEN,
    CONF_API_KEY,
    CONF_REFRESH_TOKEN,
    DOMAIN,
)

# A real HS256 JWT whose payload is {"sub": "acct-123"} — decoded with
# verify_signature=False, so the signing key is irrelevant.
# Regenerate with: jwt.encode({"sub": "acct-123"}, "secret", algorithm="HS256")
FAKE_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    ".eyJzdWIiOiJhY2N0LTEyMyJ9"
    ".8ezfcH2uNBhzSc96Ivqt5i3wqh3hCmFqzCCe6kAHaOY"
)

USER_INPUT = {
    CONF_API_KEY: "k",
    CONF_ACCESS_TOKEN: FAKE_JWT,
    CONF_REFRESH_TOKEN: "r",
}


def _patch_ok():
    inst = AsyncMock()
    inst.async_get_appliances = AsyncMock(return_value=[])
    return patch(
        "custom_components.electrolux_ac.config_flow.ElectroluxApiClient",
        return_value=inst,
    )


async def test_user_flow_success(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    with _patch_ok(), patch(
        "custom_components.electrolux_ac.async_setup_entry", return_value=True
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], USER_INPUT
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == USER_INPUT


async def test_user_flow_invalid_auth(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    inst = AsyncMock()
    inst.async_get_appliances = AsyncMock(side_effect=ElectroluxAuthError("bad"))
    with patch(
        "custom_components.electrolux_ac.config_flow.ElectroluxApiClient",
        return_value=inst,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], USER_INPUT
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_user_flow_cannot_connect(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    inst = AsyncMock()
    inst.async_get_appliances = AsyncMock(side_effect=ElectroluxApiError("net"))
    with patch(
        "custom_components.electrolux_ac.config_flow.ElectroluxApiClient",
        return_value=inst,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], USER_INPUT
        )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_duplicate_account_aborts(hass):
    existing = MockConfigEntry(domain=DOMAIN, unique_id="acct-123", data=USER_INPUT)
    existing.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    with _patch_ok():
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], USER_INPUT
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


# --- Reauth --------------------------------------------------------------------

NEW_TOKENS = {**USER_INPUT, CONF_REFRESH_TOKEN: "r-new"}


async def _start_reauth(hass, unique_id):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=unique_id, data=USER_INPUT)
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    return entry, result


async def test_reauth_updates_tokens(hass):
    entry, result = await _start_reauth(hass, "acct-123")
    with _patch_ok(), patch(
        "custom_components.electrolux_ac.async_setup_entry", return_value=True
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], NEW_TOKENS
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_REFRESH_TOKEN] == "r-new"


async def test_reauth_other_account_aborts(hass):
    entry, result = await _start_reauth(hass, "someone-else")
    with _patch_ok():
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], NEW_TOKENS
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert entry.data[CONF_REFRESH_TOKEN] == "r"


# --- Options: Electrolux account login (app backend) ------------------------

from custom_components.electrolux_ac.const import (
    CONF_OCP_COUNTRY,
    CONF_OCP_PASSWORD,
    CONF_OCP_USERNAME,
)
from custom_components.electrolux_ac.ocp import OcpAuthError, OcpError


def _options_entry(hass, options=None):
    entry = MockConfigEntry(
        domain=DOMAIN, data=USER_INPUT, unique_id="acct-123", options=options or {}
    )
    entry.add_to_hass(hass)
    return entry


def _patch_ocp(side_effect=None):
    inst = AsyncMock()
    inst.async_login = AsyncMock(side_effect=side_effect)
    inst.async_get_appliances = AsyncMock(return_value=[])
    return patch(
        "custom_components.electrolux_ac.config_flow.ElectroluxOcpClient",
        return_value=inst,
    )


async def test_options_saves_validated_login(hass):
    entry = _options_entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    with _patch_ocp() as cls:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_OCP_USERNAME: " me@example.com ", CONF_OCP_PASSWORD: "pw", CONF_OCP_COUNTRY: "br"},
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {
        CONF_OCP_USERNAME: "me@example.com",
        CONF_OCP_PASSWORD: "pw",
        CONF_OCP_COUNTRY: "BR",
    }
    assert cls.call_args.args[1:] == ("me@example.com", "pw", "BR")


async def test_options_wrong_password_shows_error(hass):
    entry = _options_entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    with _patch_ocp(OcpAuthError("bad")):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_OCP_USERNAME: "me@example.com", CONF_OCP_PASSWORD: "x"}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.options == {}


async def test_options_connection_error_shows_error(hass):
    entry = _options_entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    with _patch_ocp(OcpError("down")):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_OCP_USERNAME: "me@example.com", CONF_OCP_PASSWORD: "x"}
        )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_options_empty_password_keeps_saved_one(hass):
    entry = _options_entry(
        hass, {CONF_OCP_USERNAME: "me@example.com", CONF_OCP_PASSWORD: "old", CONF_OCP_COUNTRY: "BR"}
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    with _patch_ocp() as cls:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_OCP_USERNAME: "me@example.com", CONF_OCP_COUNTRY: "BR"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_OCP_PASSWORD] == "old"
    assert cls.call_args.args[2] == "old"


async def test_options_empty_email_turns_it_off(hass):
    entry = _options_entry(
        hass, {CONF_OCP_USERNAME: "me@example.com", CONF_OCP_PASSWORD: "old"}
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    with _patch_ocp() as cls:
        result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {}
    cls.assert_not_called()

"""Tests for the Electrolux AC entry setup/unload lifecycle and migration."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.electrolux_ac.const import DOMAIN
from custom_components.electrolux_ac.ocp import OcpAuthError, OcpError

FIXTURES = Path(__file__).parent / "fixtures"
AID = "910280687_00:34246183-443E07337361"


def _load(name):
    return json.loads((FIXTURES / name).read_text())


def _patch_ocp(login=None):
    async def _never(ids):
        if False:
            yield {}
        await asyncio.sleep(3600)

    inst = MagicMock()
    inst.async_login = login or AsyncMock()
    inst.account_id = "acct-1"
    inst.async_get_appliances = AsyncMock(return_value=_load("ocp_appliances.json"))
    inst.async_get_capabilities = AsyncMock(return_value=_load("ocp_capabilities.json"))
    inst.async_get_info = AsyncMock(return_value={AID: _load("ocp_info.json")[0]})
    inst.async_iter_events = _never
    return patch("custom_components.electrolux_ac.ElectroluxOcpClient", return_value=inst)


def _entry(**kwargs):
    kwargs.setdefault("version", 2)
    kwargs.setdefault("data", {"username": "me@example.com", "password": "pw", "country": "BR"})
    return MockConfigEntry(domain=DOMAIN, **kwargs)


async def test_setup_and_unload_entry(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    with _patch_ocp():
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.async_entity_ids("climate")
    assert entry.unique_id == "acct-1"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_wrong_password_starts_reauth(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    with _patch_ocp(login=AsyncMock(side_effect=OcpAuthError("bad"))):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flows and flows[0]["context"]["source"] == SOURCE_REAUTH


async def test_backend_down_retries_setup(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    with _patch_ocp(login=AsyncMock(side_effect=OcpError("503", 503))):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_migrates_v1_with_app_login(hass):
    entry = _entry(
        version=1,
        data={"api_key": "k", "access_token": "a", "refresh_token": "r"},
        options={"ocp_username": "me@example.com", "ocp_password": "pw", "ocp_country": "br"},
    )
    entry.add_to_hass(hass)
    with _patch_ocp():
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.version == 2
    assert dict(entry.data) == {"username": "me@example.com", "password": "pw", "country": "BR"}
    assert dict(entry.options) == {}
    assert entry.state is ConfigEntryState.LOADED
    assert hass.config_entries.async_get_entry(entry.entry_id)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_migrates_v1_without_app_login_asks_for_it(hass):
    entry = _entry(version=1, data={"api_key": "k", "access_token": "a", "refresh_token": "r"})
    entry.add_to_hass(hass)
    with _patch_ocp():
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.version == 2
    assert dict(entry.data) == {}
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flows and flows[0]["context"]["source"] == SOURCE_REAUTH

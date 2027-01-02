"""Coordinator tests: everything goes through the app backend (OCP)."""
import asyncio
import copy
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.electrolux_ac.const import DOMAIN
from custom_components.electrolux_ac.coordinator import (
    ElectroluxCoordinator,
    apply_sse_event,
    is_air_conditioner,
    parse_appliance,
)
from custom_components.electrolux_ac.ocp import (
    OcpAuthError,
    OcpCommandError,
    OcpError,
    OcpStreamClosed,
)

FIXTURES = Path(__file__).parent / "fixtures"
AID = "910280687_00:34246183-443E07337361"


def _load(name):
    return json.loads((FIXTURES / name).read_text())


# ----- pure helpers ----------------------------------------------------------


def test_parse_appliance_developer_shape():
    data = parse_appliance(
        _load("appliances.json")[0], _load("info.json"), _load("state.json")
    )
    assert data.name == "Ar Escritorio"
    assert data.brand == "FRIGIDAIRE"
    assert data.reported["mode"] == "COOL"


def test_parse_appliance_app_shape():
    item = _load("ocp_appliances.json")[0]
    info = {
        "applianceInfo": _load("ocp_info.json")[0],
        "capabilities": _load("ocp_capabilities.json"),
    }
    data = parse_appliance(item, info, item)
    assert data.appliance_id == AID
    assert data.name == "Ar Quarto Casal"
    assert data.brand == "ELECTROLUX"
    assert data.model == "YI09F 09KBTU"
    assert data.sw_version == "v3.0.0_argo"
    assert data.connection_state == "connected"
    assert data.reported["flapPosition"] == 1
    assert "flapPosition" in data.capabilities


def _base():
    return parse_appliance(
        _load("appliances.json")[0], _load("info.json"), _load("state.json")
    )


def test_apply_event_simple_and_nested():
    data = _base()
    updated = apply_sse_event(data, {"applianceId": "x", "property": "mode", "value": "AUTO"})
    assert updated.reported["mode"] == "AUTO"
    assert data.reported["mode"] == "COOL"
    nested = apply_sse_event(
        data,
        {"applianceId": "x", "property": "networkInterface/linkQualityIndicator", "value": "GOOD"},
    )
    assert nested.reported["networkInterface"]["linkQualityIndicator"] == "GOOD"
    assert nested.reported["networkInterface"]["swVersion"] == "v1.9.1_srac"


def test_apply_event_connection_state_and_noop():
    data = _base()
    updated = apply_sse_event(
        data, {"applianceId": "x", "property": "connectivityState", "value": "disconnected"}
    )
    assert updated.connection_state == "disconnected"
    assert apply_sse_event(data, {"applianceId": "x"}) is data


def test_is_air_conditioner():
    item = _load("ocp_appliances.json")[0]
    assert is_air_conditioner(item, {"applianceInfo": _load("ocp_info.json")[0]})
    # no info: the list's modelName "CA" is enough
    assert is_air_conditioner(item, {})
    other = {"applianceId": "x", "applianceData": {"modelName": "OV"}, "properties": {"reported": {}}}
    assert not is_air_conditioner(other, {"applianceInfo": {"deviceType": "OVEN"}})


# ----- coordinator -------------------------------------------------------------


def _mock_ocp():
    ocp = MagicMock()
    ocp.async_get_appliances = AsyncMock(return_value=_load("ocp_appliances.json"))
    ocp.async_get_capabilities = AsyncMock(return_value=_load("ocp_capabilities.json"))
    ocp.async_get_info = AsyncMock(return_value={AID: _load("ocp_info.json")[0]})
    ocp.async_send_command = AsyncMock()
    return ocp


def _entry(hass):
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, data={"username": "me@example.com", "password": "pw"}
    )
    entry.add_to_hass(hass)
    return entry


async def _coord(hass, ocp=None):
    coord = ElectroluxCoordinator(hass, _entry(hass), ocp or _mock_ocp())
    coord.data = await coord._async_update_data()
    return coord


def _listing(**reported):
    items = copy.deepcopy(_load("ocp_appliances.json"))
    items[0]["properties"]["reported"].update(reported)
    return items


async def test_first_refresh_discovers_once_and_polls_with_one_call(hass):
    ocp = _mock_ocp()
    coord = await _coord(hass, ocp)
    assert coord.data[AID].model == "YI09F 09KBTU"
    assert coord.data[AID].reported["mode"] == "COOL"
    ocp.async_get_appliances.return_value = _listing(mode="DRY")
    data = await coord._async_update_data()
    assert data[AID].reported["mode"] == "DRY"
    # capabilities/info fetched only on discovery, state comes with the list
    assert ocp.async_get_capabilities.await_count == 1
    assert ocp.async_get_info.await_count == 1
    assert ocp.async_get_appliances.await_count == 2
    await coord.async_shutdown()


async def test_non_ac_is_ignored_and_not_refetched(hass):
    ocp = _mock_ocp()
    oven = {
        "applianceId": "OVEN_1",
        "applianceData": {"applianceName": "Forno", "modelName": "OV"},
        "properties": {"reported": {}},
        "connectionState": "connected",
    }
    ocp.async_get_appliances.return_value = [*_load("ocp_appliances.json"), oven]
    ocp.async_get_info.return_value = {
        AID: _load("ocp_info.json")[0],
        "OVEN_1": {"deviceType": "OVEN"},
    }
    coord = await _coord(hass, ocp)
    assert list(coord.data) == [AID]
    await coord._async_update_data()
    assert ocp.async_get_info.await_count == 1
    assert ocp.async_get_capabilities.await_count == 1


async def test_info_failure_still_discovers_the_ac(hass):
    ocp = _mock_ocp()
    ocp.async_get_info = AsyncMock(side_effect=OcpError("500", 500))
    coord = await _coord(hass, ocp)
    assert AID in coord.data


async def test_capabilities_failure_retries_next_poll(hass, caplog):
    ocp = _mock_ocp()
    ocp.async_get_capabilities = AsyncMock(side_effect=OcpError("502", 502))
    coord = await _coord(hass, ocp)
    assert coord.data == {}
    assert "Capabilities unavailable" in caplog.text
    ocp.async_get_capabilities = AsyncMock(return_value=_load("ocp_capabilities.json"))
    data = await coord._async_update_data()
    assert AID in data


async def test_appliance_missing_from_listing_keeps_last_known(hass):
    ocp = _mock_ocp()
    coord = await _coord(hass, ocp)
    ocp.async_get_appliances.return_value = []
    data = await coord._async_update_data()
    assert data[AID] is coord.data[AID]


async def test_auth_error_maps_to_reauth(hass):
    ocp = _mock_ocp()
    ocp.async_get_appliances = AsyncMock(side_effect=OcpAuthError("bad"))
    coord = ElectroluxCoordinator(hass, _entry(hass), ocp)
    with pytest.raises(ConfigEntryAuthFailed):
        await coord._async_update_data()


async def test_api_error_maps_to_update_failed(hass):
    ocp = _mock_ocp()
    ocp.async_get_appliances = AsyncMock(side_effect=OcpError("boom", 503))
    coord = ElectroluxCoordinator(hass, _entry(hass), ocp)
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()


# ----- commands ----------------------------------------------------------------


async def test_send_command_goes_to_app_and_is_optimistic(hass):
    ocp = _mock_ocp()
    coord = await _coord(hass, ocp)
    await coord.async_send_command(AID, {"mode": "DRY"})
    ocp.async_send_command.assert_awaited_once_with(AID, {"mode": "DRY"})
    assert coord.data[AID].reported["mode"] == "DRY"
    # a poll that still shows the old value does not revert it
    data = await coord._async_update_data()
    assert data[AID].reported["mode"] == "DRY"
    await coord.async_shutdown()


async def test_execute_command_maps_to_appliance_state(hass):
    coord = await _coord(hass)
    await coord.async_send_command(AID, {"executeCommand": "OFF"})
    reported = coord.data[AID].reported
    assert "executeCommand" not in reported
    assert reported["applianceState"] == "OFF"
    await coord.async_shutdown()


async def test_app_commands_sent_in_order(hass):
    ocp = _mock_ocp()
    coord = await _coord(hass, ocp)
    await coord.async_send_app_commands(
        AID,
        [{"flapOscillate": "OFF"}, {"flapPosition": "4"}],
        {"flapOscillate": "OFF", "flapPosition": 4},
    )
    assert [c.args for c in ocp.async_send_command.await_args_list] == [
        (AID, {"flapOscillate": "OFF"}),
        (AID, {"flapPosition": "4"}),
    ]
    assert coord.data[AID].reported["flapPosition"] == 4
    await coord.async_shutdown()


async def test_rejected_command_keeps_cause_for_climate_fallback(hass):
    ocp = _mock_ocp()
    ocp.async_send_command = AsyncMock(side_effect=OcpCommandError("encoding", 400))
    coord = await _coord(hass, ocp)
    with pytest.raises(HomeAssistantError) as err:
        await coord.async_send_command(AID, {"mode": "XX"})
    assert err.value.translation_key == "command_rejected"
    assert isinstance(err.value.__cause__, OcpCommandError)
    assert coord.data[AID].reported["mode"] == "COOL"


async def test_command_5xx_triggers_resync(hass):
    ocp = _mock_ocp()
    ocp.async_send_command = AsyncMock(side_effect=OcpError("500", 500))
    coord = await _coord(hass, ocp)
    with (
        patch.object(coord, "async_request_refresh", AsyncMock()) as refresh,
        pytest.raises(HomeAssistantError) as err,
    ):
        await coord.async_send_command(AID, {"mode": "DRY"})
    await hass.async_block_till_done()
    assert err.value.translation_key == "ocp_command_failed"
    refresh.assert_awaited()


async def test_command_auth_error_starts_reauth(hass):
    ocp = _mock_ocp()
    ocp.async_send_command = AsyncMock(side_effect=OcpAuthError("bad"))
    coord = await _coord(hass, ocp)
    with (
        patch.object(coord.config_entry, "async_start_reauth") as reauth,
        pytest.raises(HomeAssistantError) as err,
    ):
        await coord.async_send_command(AID, {"mode": "DRY"})
    assert err.value.translation_key == "ocp_auth_failed"
    reauth.assert_called_once()


# ----- WebSocket loop ----------------------------------------------------------


async def test_stream_applies_events(hass):
    ocp = _mock_ocp()
    coord = await _coord(hass, ocp)
    seen_ids = []

    async def events(ids):
        seen_ids.append(ids)
        yield {"applianceId": AID, "property": "ambientTemperatureC", "value": 24.5}
        await asyncio.sleep(3600)
        yield {}  # pragma: no cover

    ocp.async_iter_events = events
    task = asyncio.create_task(coord.async_run_stream())
    await asyncio.sleep(0.05)
    assert coord.data[AID].reported["ambientTemperatureC"] == 24.5
    assert coord.stream_connected is True
    assert seen_ids == [[AID]]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await hass.async_block_till_done()
    await coord.async_shutdown()


async def _run_with_sleeps(coord, n):
    sleeps: list[float] = []

    async def fake_sleep(delay, *a, **k):
        sleeps.append(delay)
        if len(sleeps) >= n:
            raise asyncio.CancelledError

    with patch("custom_components.electrolux_ac.coordinator.asyncio.sleep", fake_sleep):
        with pytest.raises(asyncio.CancelledError):
            await coord.async_run_stream()
    return sleeps


async def test_stream_backoff_grows_and_logs_once(hass, caplog):
    ocp = _mock_ocp()
    coord = await _coord(hass, ocp)

    async def server_closes(ids):
        raise OcpStreamClosed("WebSocket closed by server")
        yield  # pragma: no cover

    ocp.async_iter_events = server_closes
    assert await _run_with_sleeps(coord, 4) == [10, 20, 40, 80]
    warnings = [r for r in caplog.records if "dropped right after" in r.getMessage()]
    assert len(warnings) == 1
    assert coord.stream_last_error == "WebSocket closed by server"


async def test_stream_backoff_resets_after_data(hass):
    ocp = _mock_ocp()
    coord = await _coord(hass, ocp)

    async def one_then_close(ids):
        yield {"applianceId": AID, "property": "mode", "value": "DRY"}

    ocp.async_iter_events = one_then_close
    assert await _run_with_sleeps(coord, 3) == [10, 10, 10]
    await hass.async_block_till_done()
    await coord.async_shutdown()


async def test_stream_auth_error_stops_and_starts_reauth(hass, caplog):
    ocp = _mock_ocp()
    coord = await _coord(hass, ocp)

    async def dead(ids):
        raise OcpAuthError("Invalid e-mail or password")
        yield  # pragma: no cover

    ocp.async_iter_events = dead
    with patch.object(coord.config_entry, "async_start_reauth") as reauth:
        await asyncio.wait_for(coord.async_run_stream(), timeout=1)
    reauth.assert_called_once()
    assert "login was rejected" in caplog.text


# ----- frozen cloud detection still works on the app backend -------------------


async def test_unconfirmed_command_marks_cloud_stale(hass):
    ocp = _mock_ocp()
    coord = await _coord(hass, ocp)
    clock = [1000.0]
    coord.sync._now = lambda: clock[0]
    coord.sync.raw_changed_at[AID] = clock[0]
    await coord.async_send_command(AID, {"mode": "DRY"})
    clock[0] += 10_000
    data = await coord._async_update_data()
    assert AID in coord.sync.stale
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"cloud_stale_{AID}")
    # any change reported again clears it
    ocp.async_get_appliances.return_value = _listing(ambientTemperatureC=25.0)
    coord.data = data
    await coord._async_update_data()
    assert AID not in coord.sync.stale
    await coord.async_shutdown()

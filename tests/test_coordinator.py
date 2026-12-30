import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.electrolux_ac.api import (
    ElectroluxApiError,
    ElectroluxAuthError,
    ElectroluxCommandError,
)
from custom_components.electrolux_ac.const import DOMAIN
from custom_components.electrolux_ac.coordinator import (
    ElectroluxCoordinator,
    apply_sse_event,
    parse_appliance,
)
from custom_components.electrolux_ac.models import ApplianceData

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name):
    return json.loads((FIXTURES / name).read_text())


def test_parse_appliance():
    data = parse_appliance(
        _load("appliances.json")[0], _load("info.json"), _load("state.json")
    )
    assert data.appliance_id == "999011524_00:94700001-443E070ABC12"
    assert data.name == "Ar Escritorio"
    assert data.brand == "FRIGIDAIRE"
    assert "GHPC132AB1" in data.model
    assert data.sw_version == "v1.9.1_srac"
    assert data.connection_state == "connected"
    assert data.reported["mode"] == "COOL"
    assert "mode" in data.capabilities


def _base():
    return parse_appliance(
        _load("appliances.json")[0], _load("info.json"), _load("state.json")
    )


def test_apply_sse_simple_property():
    data = _base()
    updated = apply_sse_event(data, {"applianceId": "x", "property": "mode", "value": "AUTO"})
    assert updated.reported["mode"] == "AUTO"
    # original unchanged (returns a new object)
    assert data.reported["mode"] == "COOL"


def test_apply_sse_nested_path():
    data = _base()
    updated = apply_sse_event(
        data,
        {"applianceId": "x", "property": "networkInterface/linkQualityIndicator", "value": "GOOD"},
    )
    assert updated.reported["networkInterface"]["linkQualityIndicator"] == "GOOD"
    # sibling key preserved
    assert updated.reported["networkInterface"]["swVersion"] == "v1.9.1_srac"


def test_apply_sse_connection_state():
    data = _base()
    updated = apply_sse_event(data, {"applianceId": "x", "property": "connectivityState", "value": "disconnected"})
    assert updated.connection_state == "disconnected"


def test_apply_sse_missing_fields_noop():
    data = _base()
    assert apply_sse_event(data, {"applianceId": "x"}) is data
    assert apply_sse_event(data, {"property": "mode"}) is data


def _mock_client():
    client = MagicMock()
    client.async_get_appliances = AsyncMock(return_value=_load("appliances.json"))
    client.async_get_info = AsyncMock(return_value=_load("info.json"))
    client.async_get_info_with_retry = AsyncMock(return_value=_load("info.json"))
    client.async_get_state = AsyncMock(return_value=_load("state.json"))
    client.async_send_command = AsyncMock(return_value=True)
    return client


def _entry():
    return MockConfigEntry(domain=DOMAIN, data={"api_key": "k", "access_token": "a", "refresh_token": "r"})


async def test_first_refresh_builds_ac_map(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    coord = ElectroluxCoordinator(hass, entry, _mock_client())
    data = await coord._async_update_data()
    aid = "999011524_00:94700001-443E070ABC12"
    assert aid in data
    assert data[aid].reported["mode"] == "COOL"


async def test_discovery_falls_back_to_device_type(hass):
    """An appliance not typed 'AC' in the list is kept if info.deviceType is an AC."""
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()
    aid = "999011524_00:94700001-443E070ABC12"
    # list entry reports a non-"AC" applianceType, but /info says AIR_CONDITIONER
    listing = [{**_load("appliances.json")[0], "applianceType": "OTHER"}]
    client.async_get_appliances = AsyncMock(return_value=listing)
    coord = ElectroluxCoordinator(hass, entry, client)
    data = await coord._async_update_data()
    assert aid in data  # kept via deviceType fallback (PORTABLE_AIR_CONDITIONER)


# --- G4: /info timeout resilience in discovery ------------------------------


def _real_appliances_two():
    """Two appliances so we can prove one bad /info doesn't sink the rest."""
    base = _load("appliances.json")[0]
    a = {**base, "applianceId": "AID_GOOD", "applianceName": "Good AC"}
    b = {**base, "applianceId": "AID_BAD", "applianceName": "Bad AC"}
    return [a, b]


async def test_discover_skips_appliance_with_no_cache_on_timeout(hass, caplog):
    """First-ever discover: one appliance's /info times out (no cache) → it is
    skipped with a warning, the other appliance still sets up."""
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()
    client.async_get_appliances = AsyncMock(return_value=_real_appliances_two())

    async def info_by_id(appliance_id):
        if appliance_id == "AID_BAD":
            raise ElectroluxApiError("Endpoint request timed out")
        return _load("info.json")

    client.async_get_info_with_retry = AsyncMock(side_effect=info_by_id)
    coord = ElectroluxCoordinator(hass, entry, client)
    data = await coord._async_update_data()

    assert "AID_GOOD" in data           # good appliance survived
    assert "AID_BAD" not in data        # bad appliance skipped, not fatal
    assert "AID_BAD" in caplog.text or "Bad AC" in caplog.text


async def test_discover_reuses_cached_info_on_later_timeout(hass, caplog):
    """A re-discover where /info now times out for an appliance that already
    succeeded once → the cached capabilities are reused, appliance NOT dropped."""
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()
    aid = "999011524_00:94700001-443E070ABC12"

    # First discover succeeds and caches /info.
    coord = ElectroluxCoordinator(hass, entry, client)
    await coord._async_discover()
    assert aid in coord._info
    cached = coord._info[aid]

    # Force a re-discover; this time /info times out for that appliance.
    coord._discovered = False
    client.async_get_info_with_retry = AsyncMock(
        side_effect=ElectroluxApiError("Endpoint request timed out")
    )
    caplog.clear()
    await coord._async_discover()

    assert aid in coord._info                 # not dropped
    assert coord._info[aid] == cached          # reused last-good capabilities
    assert aid in coord._appliance_ids
    assert "cached" in caplog.text.lower() or "last" in caplog.text.lower()


async def test_discover_uses_retry_method(hass):
    """The discover path must go through the retrying fetch, not raw async_get_info."""
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()
    coord = ElectroluxCoordinator(hass, entry, client)
    await coord._async_discover()
    assert client.async_get_info_with_retry.await_count >= 1


async def test_discovery_no_ac_logs_warning(hass, caplog):
    """Zero ACs discovered → warning logged, empty data returned."""
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()
    listing = [{**_load("appliances.json")[0], "applianceType": "WM"}]
    client.async_get_appliances = AsyncMock(return_value=listing)
    # info without an AC deviceType
    non_ac_info = {"applianceInfo": {"deviceType": "WASHING_MACHINE", "brand": "AEG", "model": "X"}, "capabilities": {}}
    client.async_get_info = AsyncMock(return_value=non_ac_info)
    client.async_get_info_with_retry = AsyncMock(return_value=non_ac_info)
    coord = ElectroluxCoordinator(hass, entry, client)
    data = await coord._async_update_data()
    assert data == {}
    assert "No AC appliances found" in caplog.text


async def test_auth_error_maps_to_config_entry_auth_failed(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()
    client.async_get_appliances = AsyncMock(side_effect=ElectroluxAuthError("bad"))
    coord = ElectroluxCoordinator(hass, entry, client)
    with pytest.raises(ConfigEntryAuthFailed):
        await coord._async_update_data()


async def test_api_error_maps_to_update_failed(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()
    client.async_get_appliances = AsyncMock(side_effect=ElectroluxApiError("boom"))
    coord = ElectroluxCoordinator(hass, entry, client)
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()


async def test_send_command_optimistic_update(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    coord = ElectroluxCoordinator(hass, entry, _mock_client())
    coord.data = await coord._async_update_data()
    aid = "999011524_00:94700001-443E070ABC12"
    await coord.async_send_command(aid, {"mode": "AUTO"})
    assert coord.data[aid].reported["mode"] == "AUTO"
    await coord.async_shutdown()


async def test_send_command_406_raises_home_assistant_error(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()
    client.async_send_command = AsyncMock(
        side_effect=ElectroluxCommandError("rejected", detail="Appliance disconnected")
    )
    coord = ElectroluxCoordinator(hass, entry, client)
    coord.data = await coord._async_update_data()
    aid = "999011524_00:94700001-443E070ABC12"
    with pytest.raises(HomeAssistantError):
        await coord.async_send_command(aid, {"mode": "COOL"})


async def test_sse_loop_applies_event(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()
    aid = "999011524_00:94700001-443E070ABC12"

    async def one_event():
        yield {"applianceId": aid, "property": "mode", "value": "DRY"}
        # end the stream so the loop would reconnect; we cancel before that.
        await asyncio.sleep(3600)
        yield {}

    client.async_iter_events = one_event
    coord = ElectroluxCoordinator(hass, entry, client)
    coord.data = await coord._async_update_data()
    task = asyncio.create_task(coord.async_run_sse())
    await asyncio.sleep(0.05)
    assert coord.data[aid].reported["mode"] == "DRY"
    assert coord.sse_connected is True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await hass.async_block_till_done()
    await coord.async_shutdown()


async def test_send_command_execute_not_stored_in_reported(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    coord = ElectroluxCoordinator(hass, entry, _mock_client())
    coord.data = await coord._async_update_data()
    aid = "999011524_00:94700001-443E070ABC12"
    await coord.async_send_command(aid, {"executeCommand": "ON"})
    reported = coord.data[aid].reported
    # executeCommand is write-only — must not linger in reported...
    assert "executeCommand" not in reported
    # ...but applianceState is derived from it.
    assert reported["applianceState"] == "RUNNING"
    await coord.async_send_command(aid, {"executeCommand": "OFF"})
    assert coord.data[aid].reported["applianceState"] == "OFF"
    await coord.async_shutdown()


async def test_sse_reconnect_backoff_grows_on_immediate_failures(hass):
    """A stream that EOFs immediately must back off exponentially, not hammer."""
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()

    async def immediate_eof():
        # ends right away without yielding — simulates a flapping stream
        return
        yield  # pragma: no cover — makes this an async generator

    client.async_iter_events = immediate_eof
    coord = ElectroluxCoordinator(hass, entry, client)
    coord.data = await coord._async_update_data()

    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay, *args, **kwargs):
        sleeps.append(delay)
        if len(sleeps) >= 4:
            raise asyncio.CancelledError
        await real_sleep(0)

    with patch("custom_components.electrolux_ac.coordinator.asyncio.sleep", fake_sleep):
        with pytest.raises(asyncio.CancelledError):
            await coord.async_run_sse()

    # 10 → 20 → 40 → 80 : doubling each immediate failure
    assert sleeps[:4] == [10, 20, 40, 80]


# --- v0.1.2 ------------------------------------------------------------------


async def test_sse_auth_error_stops_loop_and_starts_reauth(hass, caplog):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()

    async def dead_creds():
        raise ElectroluxAuthError("Token refresh rejected (401)")
        yield  # pragma: no cover

    client.async_iter_events = dead_creds
    coord = ElectroluxCoordinator(hass, entry, client)
    coord.data = await coord._async_update_data()
    with patch.object(entry, "async_start_reauth") as reauth:
        # returns instead of looping forever
        await asyncio.wait_for(coord.async_run_sse(), timeout=1)
    reauth.assert_called_once()
    assert coord.sse_connected is False
    assert "credentials rejected" in caplog.text


async def test_sse_logs_cause_once_not_every_attempt(hass, caplog):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()

    async def server_closes():
        from custom_components.electrolux_ac.api import ElectroluxStreamClosed

        raise ElectroluxStreamClosed("SSE stream closed by server")
        yield  # pragma: no cover

    client.async_iter_events = server_closes
    coord = ElectroluxCoordinator(hass, entry, client)
    coord.data = await coord._async_update_data()
    sleeps: list[float] = []

    async def fake_sleep(delay, *a, **k):
        sleeps.append(delay)
        if len(sleeps) >= 4:
            raise asyncio.CancelledError

    with patch("custom_components.electrolux_ac.coordinator.asyncio.sleep", fake_sleep):
        with pytest.raises(asyncio.CancelledError):
            await coord.async_run_sse()
    warnings = [r for r in caplog.records if "dropped right after" in r.getMessage()]
    assert len(warnings) == 1  # first failure only (cap not reached yet)
    assert "closed by server" in warnings[0].getMessage()
    assert coord.sse_last_error == "SSE stream closed by server"


async def test_sse_backoff_resets_after_data_received(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()
    aid = "999011524_00:94700001-443E070ABC12"

    async def one_then_close():
        yield {"applianceId": aid, "property": "mode", "value": "DRY"}

    client.async_iter_events = one_then_close
    coord = ElectroluxCoordinator(hass, entry, client)
    coord.data = await coord._async_update_data()
    sleeps: list[float] = []

    async def fake_sleep(delay, *a, **k):
        sleeps.append(delay)
        if len(sleeps) >= 3:
            raise asyncio.CancelledError

    with patch("custom_components.electrolux_ac.coordinator.asyncio.sleep", fake_sleep):
        with pytest.raises(asyncio.CancelledError):
            await coord.async_run_sse()
    assert sleeps == [10, 10, 10]  # healthy stream → no exponential growth
    await hass.async_block_till_done()
    await coord.async_shutdown()


async def test_state_failure_keeps_last_known_for_that_appliance(hass, caplog):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()
    coord = ElectroluxCoordinator(hass, entry, client)
    coord.data = await coord._async_update_data()
    client.async_get_state = AsyncMock(
        side_effect=ElectroluxApiError("API error 500", status=500)
    )
    # single appliance and it failed → whole update fails (UpdateFailed)
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()


async def test_state_failure_partial_keeps_previous(hass, caplog):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()
    coord = ElectroluxCoordinator(hass, entry, client)
    coord.data = await coord._async_update_data()
    aid = next(iter(coord.data))
    # fake a second appliance that keeps answering
    coord._appliance_ids = [aid, "other"]
    coord._appliance_by_id["other"] = {**coord._appliance_by_id[aid], "applianceId": "other"}
    coord._info["other"] = coord._info[aid]
    coord.data = {**coord.data, "other": coord.data[aid]}
    state_ok = _load("state.json")

    async def state(appliance_id):
        if appliance_id == aid:
            raise ElectroluxApiError("API error 500", status=500)
        return state_ok

    client.async_get_state = state
    data = await coord._async_update_data()
    assert data[aid] is coord.data[aid]  # last-known kept
    assert "keeping last-known state" in caplog.text


async def test_command_5xx_triggers_resync(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()
    coord = ElectroluxCoordinator(hass, entry, client)
    coord.data = await coord._async_update_data()
    client.async_send_command = AsyncMock(side_effect=ElectroluxApiError("API error 500", status=500))
    aid = next(iter(coord.data))
    with patch.object(coord, "async_request_refresh", AsyncMock()) as refresh:
        with pytest.raises(HomeAssistantError):
            await coord.async_send_command(aid, {"mode": "COOL"})
        await hass.async_block_till_done()
    refresh.assert_called_once()


# --- v0.1.4: cloud-freeze detection -------------------------------------------


async def test_dropped_command_on_frozen_cloud_raises_and_opens_issue(hass):
    from homeassistant.helpers import issue_registry as ir

    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()
    coord = ElectroluxCoordinator(hass, entry, client)
    coord.data = await coord._async_update_data()
    aid = next(iter(coord.data))
    frozen = coord.data[aid].reported["targetTemperatureC"]

    await coord.async_send_command(aid, {"targetTemperatureC": frozen + 1})
    assert coord.data[aid].reported["targetTemperatureC"] == frozen + 1

    # cloud still caches the old value → answers "already in desired state"
    client.async_send_command = AsyncMock(return_value=False)
    with pytest.raises(HomeAssistantError) as exc:
        await coord.async_send_command(aid, {"targetTemperatureC": frozen})
    assert exc.value.translation_key == "cloud_stale_command"
    assert aid in coord.sync.stale
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"cloud_stale_{aid}") is not None

    # the appliance reports again (power-cycled) → issue clears on next poll
    state = _load("state.json")
    state["properties"]["reported"]["ambientTemperatureC"] = 30
    client.async_get_state = AsyncMock(return_value=state)
    coord.data = await coord._async_update_data()
    assert aid not in coord.sync.stale
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"cloud_stale_{aid}") is None
    await coord.async_shutdown()


async def test_already_in_state_without_conflict_is_silent(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()
    client.async_send_command = AsyncMock(return_value=False)
    coord = ElectroluxCoordinator(hass, entry, client)
    coord.data = await coord._async_update_data()
    aid = next(iter(coord.data))
    current = coord.data[aid].reported["targetTemperatureC"]
    await coord.async_send_command(aid, {"targetTemperatureC": current})  # no raise
    assert aid not in coord.sync.stale


async def test_poll_does_not_revert_commanded_value(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    client = _mock_client()
    coord = ElectroluxCoordinator(hass, entry, client)
    coord.data = await coord._async_update_data()
    aid = next(iter(coord.data))
    frozen = coord.data[aid].reported["targetTemperatureC"]
    await coord.async_send_command(aid, {"targetTemperatureC": frozen + 2})
    coord.data = await coord._async_update_data()  # cloud still returns old state
    assert coord.data[aid].reported["targetTemperatureC"] == frozen + 2
    await coord.async_shutdown()


# --- Electrolux app backend (OCP) --------------------------------------------

from homeassistant.helpers import issue_registry as ir

from custom_components.electrolux_ac.ocp import OcpAuthError, OcpError

_AID = "999011524_00:94700001-443E070ABC12"


async def _coord_with_ocp(hass, client=None):
    entry = _entry()
    entry.add_to_hass(hass)
    ocp = MagicMock()
    ocp.async_send_command = AsyncMock()
    coord = ElectroluxCoordinator(hass, entry, client or _mock_client(), ocp)
    coord.data = await coord._async_update_data()
    return coord, ocp


async def test_app_commands_sent_in_order_with_optimistic_state(hass):
    coord, ocp = await _coord_with_ocp(hass)
    await coord.async_send_app_commands(
        _AID,
        [{"flapOscillate": "OFF"}, {"flapPosition": "4"}],
        {"flapOscillate": "OFF", "flapPosition": 4},
    )
    assert [c.args for c in ocp.async_send_command.await_args_list] == [
        (_AID, {"flapOscillate": "OFF"}),
        (_AID, {"flapPosition": "4"}),
    ]
    assert coord.data[_AID].reported["flapPosition"] == 4
    assert coord.data[_AID].reported["flapOscillate"] == "OFF"
    await coord.async_shutdown()


async def test_app_commands_without_login_ask_for_it(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    coord = ElectroluxCoordinator(hass, entry, _mock_client())
    coord.data = await coord._async_update_data()
    with pytest.raises(HomeAssistantError) as err:
        await coord.async_send_app_commands(_AID, [{"flapPosition": "1"}], {})
    assert err.value.translation_key == "ocp_required"


async def test_app_login_rejected_raises_repair_issue(hass):
    coord, ocp = await _coord_with_ocp(hass)
    ocp.async_send_command = AsyncMock(side_effect=OcpAuthError("bad login"))
    with pytest.raises(HomeAssistantError) as err:
        await coord.async_send_app_commands(_AID, [{"flapPosition": "1"}], {})
    assert err.value.translation_key == "ocp_auth_failed"
    assert ir.async_get(hass).async_get_issue(DOMAIN, "ocp_auth_failed")
    # A later success clears the issue.
    ocp.async_send_command = AsyncMock()
    await coord.async_send_app_commands(_AID, [{"flapPosition": "1"}], {"flapPosition": 1})
    assert ir.async_get(hass).async_get_issue(DOMAIN, "ocp_auth_failed") is None
    await coord.async_shutdown()


async def test_developer_api_5xx_falls_back_to_app_api(hass):
    client = _mock_client()
    coord, ocp = await _coord_with_ocp(hass, client)
    client.async_send_command = AsyncMock(
        side_effect=ElectroluxApiError("API error 500", status=500)
    )
    await coord.async_send_command(_AID, {"mode": "AUTO"})
    ocp.async_send_command.assert_awaited_once_with(_AID, {"mode": "AUTO"})
    assert coord.data[_AID].reported["mode"] == "AUTO"
    await coord.async_shutdown()


async def test_developer_api_5xx_raises_when_app_api_fails_too(hass):
    client = _mock_client()
    coord, ocp = await _coord_with_ocp(hass, client)
    client.async_send_command = AsyncMock(
        side_effect=ElectroluxApiError("API error 502", status=502)
    )
    ocp.async_send_command = AsyncMock(side_effect=OcpError("down", 503))
    with pytest.raises(HomeAssistantError, match="502"):
        await coord.async_send_command(_AID, {"mode": "AUTO"})
    await hass.async_block_till_done()
    await coord.async_shutdown()


async def test_developer_api_4xx_does_not_fall_back(hass):
    client = _mock_client()
    coord, ocp = await _coord_with_ocp(hass, client)
    client.async_send_command = AsyncMock(
        side_effect=ElectroluxApiError("API error 403", status=403)
    )
    with pytest.raises(HomeAssistantError):
        await coord.async_send_command(_AID, {"mode": "AUTO"})
    ocp.async_send_command.assert_not_awaited()
    await hass.async_block_till_done()
    await coord.async_shutdown()

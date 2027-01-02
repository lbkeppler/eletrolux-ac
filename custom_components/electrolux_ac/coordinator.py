"""Coordinator and pure helpers for Electrolux AC (app backend, see ocp.py)."""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CLOUD_CONFIRM_SECONDS,
    CLOUD_NO_UPDATE_SECONDS,
    CONNECTION_CONNECTED,
    DOMAIN,
    POLL_INTERVAL_MINUTES,
    STREAM_HEALTHY_SECONDS,
    STREAM_RECONNECT_MAX_SECONDS,
    STREAM_RECONNECT_SECONDS,
    STREAM_WARNING_INTERVAL,
)
from .models import ApplianceData, ElectroluxConfigEntry
from .ocp import (
    ElectroluxOcpClient,
    OcpAuthError,
    OcpCommandError,
    OcpError,
    OcpStreamClosed,
)
from .sync import CloudSyncTracker

_LOGGER = logging.getLogger(__name__)

# Appliance types (list ``modelName`` / reported ``applianceInfo``) of ACs.
_AC_TYPES = frozenset({"AC", "CA"})


def parse_appliance(
    appliance: dict[str, Any], info: dict[str, Any], state: dict[str, Any]
) -> ApplianceData:
    """Build an ApplianceData snapshot.

    ``appliance`` is an item of the appliance list (which in the app backend
    also carries ``properties.reported`` and ``connectionState``, so it is
    usually passed as ``state`` too); ``info`` is
    ``{"applianceInfo": ..., "capabilities": ...}``.
    """
    appliance_info = info.get("applianceInfo", {})
    model = appliance_info.get("model", "")
    variant = appliance_info.get("variant")
    if variant:
        model = f"{model} {variant}".strip()
    reported = state.get("properties", {}).get("reported", {})
    sw_version = reported.get("networkInterface", {}).get("swVersion")
    return ApplianceData(
        appliance_id=appliance["applianceId"],
        name=(
            appliance.get("applianceName")
            or (appliance.get("applianceData") or {}).get("applianceName")
            or appliance["applianceId"]
        ),
        brand=appliance_info.get("brand", "Electrolux"),
        model=model,
        sw_version=sw_version,
        capabilities=info.get("capabilities", {}),
        reported=reported,
        connection_state=state.get("connectionState", "unknown"),
    )


def apply_sse_event(data: ApplianceData, event: dict[str, Any]) -> ApplianceData:
    """Return a new ApplianceData with one SSE event applied."""
    prop = event.get("property")
    value = event.get("value")
    if prop is None or value is None:
        return data

    if prop in ("connectionState", "connectivityState"):
        return ApplianceData(
            appliance_id=data.appliance_id,
            name=data.name,
            brand=data.brand,
            model=data.model,
            sw_version=data.sw_version,
            capabilities=data.capabilities,
            reported=data.reported,
            connection_state=value,
        )

    new_reported = copy.deepcopy(data.reported)
    path = prop.split("/")
    target = new_reported
    for key in path[:-1]:
        target = target.setdefault(key, {})
    target[path[-1]] = value

    return ApplianceData(
        appliance_id=data.appliance_id,
        name=data.name,
        brand=data.brand,
        model=data.model,
        sw_version=data.sw_version,
        capabilities=data.capabilities,
        reported=new_reported,
        connection_state=data.connection_state,
    )




def is_air_conditioner(appliance: dict[str, Any], info: dict[str, Any]) -> bool:
    """True if a listed appliance is an AC (by info deviceType or list type)."""
    device_type = str((info.get("applianceInfo") or {}).get("deviceType") or "")
    if "AIR_CONDITIONER" in device_type:
        return True
    types = {
        appliance.get("applianceType"),
        (appliance.get("applianceData") or {}).get("modelName"),
        ((appliance.get("properties") or {}).get("reported") or {})
        .get("applianceInfo", {})
        .get("applianceType"),
    }
    return bool(types & _AC_TYPES)


class ElectroluxCoordinator(DataUpdateCoordinator[dict[str, ApplianceData]]):
    """Polls the app backend and applies its WebSocket pushes."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ElectroluxConfigEntry,
        ocp: ElectroluxOcpClient,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(minutes=POLL_INTERVAL_MINUTES),
            always_update=False,
        )
        self.ocp = ocp
        self._appliance_ids: list[str] = []
        # Last-good {"applianceInfo", "capabilities"} per AC: survives a
        # failed re-discovery so a flaky call never drops an appliance.
        self._info: dict[str, dict[str, Any]] = {}
        # Appliances already classified as not-an-AC (not re-fetched).
        self._ignored: set[str] = set()
        # Diagnostics for the WebSocket (also logged on state changes).
        self.stream_connected = False
        self.stream_last_error: str | None = None
        # Detects appliances whose cloud state froze (see sync.py).
        self.sync = CloudSyncTracker(CLOUD_CONFIRM_SECONDS, CLOUD_NO_UPDATE_SECONDS)
        self._timers: list[Callable[[], None]] = []

    # ----- polling ------------------------------------------------------

    async def _async_update_data(self) -> dict[str, ApplianceData]:
        stale_before = set(self.sync.stale)
        try:
            listing = await self.ocp.async_get_appliances()
            by_id = {
                item["applianceId"]: item
                for item in listing or []
                if isinstance(item, dict) and item.get("applianceId")
            }
            unknown = [
                aid for aid in by_id
                if aid not in self._info and aid not in self._ignored
            ]
            if unknown:
                await self._async_discover(unknown, by_id)
        except OcpAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except OcpError as err:
            raise UpdateFailed(str(err)) from err

        previous = self.data or {}
        result: dict[str, ApplianceData] = {}
        for aid in self._appliance_ids:
            item = by_id.get(aid)
            if item is None:
                # Missing from this listing (backend hiccup): keep last-known.
                if aid in previous:
                    result[aid] = previous[aid]
                continue
            parsed = parse_appliance(item, self._info[aid], item)
            self.sync.observe(aid, parsed.reported)
            self.sync.evaluate(aid, parsed.connection_state == CONNECTION_CONNECTED)
            result[aid] = dataclasses.replace(parsed, reported=self.sync.overlay(aid))
        self._sync_transitions(stale_before, result)
        return result

    async def _async_discover(
        self, appliance_ids: list[str], by_id: dict[str, dict[str, Any]]
    ) -> None:
        """Fetch capabilities + model info for appliances not seen yet."""
        try:
            infos = await self.ocp.async_get_info(appliance_ids)
        except OcpAuthError:
            raise
        except OcpError as err:
            _LOGGER.warning("Could not read appliance info (%s); using the list only", err)
            infos = {}
        for aid in appliance_ids:
            appliance_info = infos.get(aid) or {}
            if not is_air_conditioner(by_id[aid], {"applianceInfo": appliance_info}):
                self._ignored.add(aid)
                continue
            try:
                capabilities = await self.ocp.async_get_capabilities(aid)
            except OcpAuthError:
                raise
            except OcpError as err:
                _LOGGER.warning(
                    "Capabilities unavailable for %s (%s); will retry on the next poll",
                    aid, err,
                )
                continue
            self._info[aid] = {
                "applianceInfo": appliance_info,
                "capabilities": capabilities or {},
            }
            if aid not in self._appliance_ids:
                self._appliance_ids.append(aid)
        if not self._appliance_ids:
            _LOGGER.warning(
                "No air conditioners found among %d appliances", len(by_id)
            )

    # ----- WebSocket ------------------------------------------------------

    async def async_run_stream(self) -> None:
        """Long-lived WebSocket loop with exponential reconnect backoff.

        The backoff doubles on each connection that fails or drops right away,
        up to ``STREAM_RECONNECT_MAX_SECONDS``, and resets once the stream has
        delivered data or stayed up for ``STREAM_HEALTHY_SECONDS``. A rejected
        password stops the loop and opens a reauth flow (the entry reloads
        afterwards, which starts a fresh loop).
        """
        backoff = STREAM_RECONNECT_SECONDS
        loop = asyncio.get_running_loop()
        consecutive_failures = 0
        last_warning = 0.0
        while True:
            started = loop.time()
            received = False
            error: str
            try:
                if not self._appliance_ids:
                    raise OcpError("no appliances to follow yet")
                async for event in self.ocp.async_iter_events(list(self._appliance_ids)):
                    if not received:
                        received = True
                        self._set_stream_state(True, None)
                        # Pushes only carry deltas: resync the full state once
                        # per (re)connection so nothing missed lingers.
                        self.hass.async_create_task(self.async_request_refresh())
                    self._handle_event(event)
                error = "stream ended"
            except asyncio.CancelledError:
                raise
            except OcpAuthError as err:
                self._set_stream_state(False, str(err))
                _LOGGER.error(
                    "Electrolux live updates stopped: the account login was "
                    "rejected (%s). Re-authenticate the integration to resume.", err,
                )
                if self.config_entry is not None:
                    self.config_entry.async_start_reauth(self.hass)
                return
            except OcpStreamClosed as err:
                error = str(err)
            except Exception as err:  # noqa: BLE001 — reconnect on anything
                error = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__

            healthy = received or loop.time() - started >= STREAM_HEALTHY_SECONDS
            self._set_stream_state(False, error)
            if healthy:
                backoff = STREAM_RECONNECT_SECONDS
                consecutive_failures = 0
                _LOGGER.debug("Electrolux live updates closed (%s); reconnecting", error)
            else:
                consecutive_failures += 1
                now = loop.time()
                if consecutive_failures == 1 or now - last_warning >= STREAM_WARNING_INTERVAL:
                    last_warning = now
                    _LOGGER.warning(
                        "Electrolux live updates dropped right after connecting "
                        "(%s); attempt %d, retrying in %ds",
                        error, consecutive_failures, backoff,
                    )

            await asyncio.sleep(backoff)
            if not healthy:
                backoff = min(backoff * 2, STREAM_RECONNECT_MAX_SECONDS)

    @callback
    def _set_stream_state(self, connected: bool, error: str | None) -> None:
        if connected and not self.stream_connected:
            _LOGGER.info("Electrolux live updates connected")
        self.stream_connected = connected
        self.stream_last_error = error

    @callback
    def _handle_event(self, event: dict) -> None:
        aid = event.get("applianceId")
        if not aid or self.data is None or aid not in self.data:
            return
        prop = event.get("property")
        new_data = dict(self.data)
        if prop in ("connectionState", "connectivityState") or prop is None:
            new_data[aid] = apply_sse_event(self.data[aid], event)
        elif event.get("value") is not None:
            stale_before = set(self.sync.stale)
            # A device-originated property change: the cloud is receiving.
            self.sync.observe_event(aid, prop, event["value"])
            new_data[aid] = dataclasses.replace(
                self.data[aid], reported=self.sync.overlay(aid)
            )
            self._sync_transitions(stale_before, new_data)
        # Update and notify WITHOUT rescheduling the poll — a chatty stream
        # would otherwise starve the reconciliation poll forever.
        self.data = new_data
        self.async_update_listeners()

    # ----- commands -------------------------------------------------------

    async def async_send_command(self, appliance_id: str, command: dict) -> None:
        """Send one command and show it optimistically."""
        await self._async_send(appliance_id, [command])
        self._apply_optimistic(appliance_id, command)

    async def async_send_app_commands(
        self, appliance_id: str, commands: list[dict], expected: dict
    ) -> None:
        """Send several commands in order (like the app does for the vane).

        ``expected`` is what the appliance should then report (e.g. the int
        ``flapPosition`` for a ``"4"`` sent as text), for the optimistic state.
        """
        await self._async_send(appliance_id, commands)
        self._apply_optimistic(appliance_id, expected)

    async def _async_send(self, appliance_id: str, commands: list[dict]) -> None:
        try:
            for command in commands:
                await self.ocp.async_send_command(appliance_id, command)
        except OcpAuthError as err:
            if self.config_entry is not None:
                self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="ocp_auth_failed"
            ) from err
        except OcpCommandError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_rejected",
                translation_placeholders={"error": str(err)},
            ) from err
        except OcpError as err:
            # A 5xx on /command can still reach the appliance — resync soon so
            # the UI shows what the AC actually did, then report the failure.
            self.hass.async_create_task(self.async_request_refresh())
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="ocp_command_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    @callback
    def _apply_optimistic(self, appliance_id: str, command: dict) -> None:
        """Show a delivered command right away, until the cloud confirms it."""
        if self.data is None or appliance_id not in self.data:
            return
        self.sync.record_command(appliance_id, command)
        new_data = dict(self.data)
        new_data[appliance_id] = dataclasses.replace(
            self.data[appliance_id], reported=self.sync.overlay(appliance_id)
        )
        self.data = new_data
        self.async_update_listeners()
        # Check shortly after the confirmation window whether the cloud saw it.
        self._timers.append(
            async_call_later(
                self.hass, CLOUD_CONFIRM_SECONDS + 5, self._confirm_check
            )
        )

    @callback
    def _confirm_check(self, _now) -> None:
        self.hass.async_create_task(self.async_request_refresh())

    @callback
    def _sync_transitions(
        self, stale_before: set[str], data: dict[str, ApplianceData]
    ) -> None:
        """Log + raise/clear the repair issue when an appliance's cloud state
        freezes or recovers."""
        stale_now = set(self.sync.stale)
        for aid in stale_now - stale_before:
            name = data[aid].name if aid in data else aid
            info = self.sync.stale[aid]
            _LOGGER.warning(
                "The Electrolux cloud is no longer receiving updates from %s "
                "(%s). Commands may be ignored until the appliance is "
                "power-cycled.", name, info.reason,
            )
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                f"cloud_stale_{aid}",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="cloud_stale",
                translation_placeholders={"name": name},
            )
        for aid in stale_before - stale_now:
            name = data[aid].name if aid in data else aid
            _LOGGER.info("The Electrolux cloud is receiving updates from %s again", name)
            ir.async_delete_issue(self.hass, DOMAIN, f"cloud_stale_{aid}")

    async def async_shutdown(self) -> None:
        for cancel in self._timers:
            cancel()
        self._timers.clear()
        await super().async_shutdown()

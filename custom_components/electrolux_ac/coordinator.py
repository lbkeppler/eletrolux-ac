"""Coordinator and pure helpers for Electrolux AC."""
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

from .api import (
    ElectroluxApiClient,
    ElectroluxApiError,
    ElectroluxAuthError,
    ElectroluxCommandError,
    ElectroluxStreamClosed,
)
from .const import (
    CLOUD_CONFIRM_SECONDS,
    CLOUD_NO_UPDATE_SECONDS,
    CONNECTION_CONNECTED,
    DOMAIN,
    POLL_INTERVAL_MINUTES,
    SSE_HEALTHY_SECONDS,
    SSE_RECONNECT_MAX_SECONDS,
    SSE_RECONNECT_SECONDS,
    SSE_WARNING_INTERVAL,
)
from .models import ApplianceData, ElectroluxConfigEntry
from .ocp import ElectroluxOcpClient, OcpAuthError, OcpError
from .sync import REASON_COMMAND_DROPPED, CloudSyncTracker

_LOGGER = logging.getLogger(__name__)


def parse_appliance(
    appliance: dict[str, Any], info: dict[str, Any], state: dict[str, Any]
) -> ApplianceData:
    """Build an ApplianceData snapshot from the three API payloads."""
    appliance_info = info.get("applianceInfo", {})
    model = appliance_info.get("model", "")
    variant = appliance_info.get("variant")
    if variant:
        model = f"{model} {variant}".strip()
    reported = state.get("properties", {}).get("reported", {})
    sw_version = reported.get("networkInterface", {}).get("swVersion")
    return ApplianceData(
        appliance_id=appliance["applianceId"],
        name=appliance.get("applianceName", appliance["applianceId"]),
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


class ElectroluxCoordinator(DataUpdateCoordinator[dict[str, ApplianceData]]):
    """Coordinates polling + SSE push for Electrolux ACs."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ElectroluxConfigEntry,
        client: ElectroluxApiClient,
        ocp: ElectroluxOcpClient | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(minutes=POLL_INTERVAL_MINUTES),
            always_update=False,
        )
        self.client = client
        # Optional app-backend client (account login), see ocp.py.
        self.ocp = ocp
        self._appliance_ids: list[str] = []
        self._info: dict[str, dict] = {}
        self._appliance_by_id: dict[str, dict] = {}
        self._discovered = False
        # Diagnostics for the livestream (also logged on state changes).
        self.sse_connected = False
        self.sse_last_error: str | None = None
        # Detects appliances whose cloud state froze (see sync.py).
        self.sync = CloudSyncTracker(CLOUD_CONFIRM_SECONDS, CLOUD_NO_UPDATE_SECONDS)
        self._timers: list[Callable[[], None]] = []

    async def _async_update_data(self) -> dict[str, ApplianceData]:
        stale_before = set(self.sync.stale)
        try:
            if not self._discovered:
                await self._async_discover()
            result: dict[str, ApplianceData] = {}
            errors: list[ElectroluxApiError] = []
            for aid in self._appliance_ids:
                appliance = self._appliance_by_id[aid]
                try:
                    state = await self.client.async_get_state(aid)
                except ElectroluxAuthError:
                    raise
                except ElectroluxApiError as err:
                    # One flaky /state (the API's sporadic 500/504) must not
                    # make every appliance unavailable: keep the last-known
                    # snapshot for this one and try again next poll.
                    previous = (self.data or {}).get(aid)
                    if previous is None:
                        raise
                    _LOGGER.warning(
                        "GET /state failed for %s (%s); keeping last-known state",
                        aid, err,
                    )
                    errors.append(err)
                    result[aid] = previous
                    continue
                parsed = parse_appliance(appliance, self._info[aid], state)
                self.sync.observe(aid, parsed.reported)
                self.sync.evaluate(
                    aid, parsed.connection_state == CONNECTION_CONNECTED
                )
                result[aid] = dataclasses.replace(
                    parsed, reported=self.sync.overlay(aid)
                )
            if errors and len(errors) == len(self._appliance_ids):
                raise errors[0]
            self._sync_transitions(stale_before, result)
            return result
        except ElectroluxAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except ElectroluxApiError as err:
            raise UpdateFailed(str(err)) from err

    async def _async_discover(self) -> None:
        appliances = await self.client.async_get_appliances()
        self._appliance_by_id = {}
        # NOTE: self._info is the last-good cache and MUST survive across
        # re-discovers — do NOT reset it here. On a transient /info timeout we
        # fall back to the previously cached capabilities rather than dropping
        # the appliance or failing setup.
        for appliance in appliances:
            aid = appliance["applianceId"]
            try:
                info = await self.client.async_get_info_with_retry(aid)
            except ElectroluxAuthError:
                # A real auth failure is not a per-appliance transient — let it
                # bubble up to become a reauth flow in _async_update_data.
                raise
            except ElectroluxApiError as err:
                cached = self._info.get(aid)
                if cached is not None:
                    _LOGGER.warning(
                        "GET /info timed out for %s (%s); reusing last-good "
                        "cached capabilities",
                        aid,
                        err,
                    )
                    self._appliance_by_id[aid] = appliance
                    # cached info already in self._info — keep it.
                    continue
                _LOGGER.warning(
                    "GET /info unavailable for %s (%s) and no cached "
                    "capabilities exist; skipping this appliance",
                    aid,
                    err,
                )
                continue

            device_type = info.get("applianceInfo", {}).get("deviceType") or ""
            is_ac = (
                appliance.get("applianceType") == "AC"
                or "AIR_CONDITIONER" in device_type
            )
            if not is_ac:
                continue
            self._appliance_by_id[aid] = appliance
            self._info[aid] = info
        self._appliance_ids = list(self._appliance_by_id)
        self._discovered = True
        if not self._appliance_ids:
            _LOGGER.warning(
                "No AC appliances found among %d appliances; types=%s",
                len(appliances),
                [a.get("applianceType") for a in appliances],
            )

    async def async_run_sse(self) -> None:
        """Long-lived SSE listen loop with exponential reconnect backoff.

        A flapping stream (e.g. the API's 1-concurrent-SSE-channel limit, or a
        server that accepts the GET then immediately EOFs) must NOT reconnect
        every ``SSE_RECONNECT_SECONDS`` forever: at 10 s that is ~17k calls/day,
        over the 5000/day free-tier quota, which would then also 429 the poll.
        So the backoff doubles each consecutive failure up to
        ``SSE_RECONNECT_MAX_SECONDS`` and only resets once the stream has
        delivered data or stayed connected for ``SSE_HEALTHY_SECONDS``.

        Dead credentials stop the loop for good and open a reauth flow — the
        entry is reloaded after reauth, which starts a fresh loop.
        """
        backoff = SSE_RECONNECT_SECONDS
        loop = asyncio.get_running_loop()
        consecutive_failures = 0
        last_warning = 0.0
        while True:
            started = loop.time()
            received = False
            error: str
            try:
                async for event in self.client.async_iter_events():
                    if not received:
                        received = True
                        self._set_sse_state(True, None)
                        # Events only carry deltas: resync the full state once
                        # per (re)connection so nothing missed while we were
                        # disconnected lingers until the next 5-min poll.
                        self.hass.async_create_task(self.async_request_refresh())
                    self._handle_event(event)
                error = "stream ended"
            except asyncio.CancelledError:
                raise
            except ElectroluxAuthError as err:
                self._set_sse_state(False, str(err))
                _LOGGER.error(
                    "Electrolux livestream stopped: credentials rejected (%s). "
                    "Re-authenticate the integration to resume.", err,
                )
                if self.config_entry is not None:
                    self.config_entry.async_start_reauth(self.hass)
                return
            except ElectroluxStreamClosed as err:
                error = str(err)
            except Exception as err:  # noqa: BLE001 — reconnect on anything
                error = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__

            healthy = received or loop.time() - started >= SSE_HEALTHY_SECONDS
            self._set_sse_state(False, error)
            if healthy:
                backoff = SSE_RECONNECT_SECONDS
                consecutive_failures = 0
                _LOGGER.debug("Electrolux livestream closed (%s); reconnecting", error)
            else:
                consecutive_failures += 1
                # Log the first failure, then at most once per
                # SSE_WARNING_INTERVAL, with the actual cause — not thousands
                # of identical lines.
                now = loop.time()
                if (
                    consecutive_failures == 1
                    or now - last_warning >= SSE_WARNING_INTERVAL
                ):
                    last_warning = now
                    _LOGGER.warning(
                        "Electrolux livestream dropped right after connecting "
                        "(%s); attempt %d, retrying in %ds",
                        error, consecutive_failures, backoff,
                    )

            try:
                await asyncio.sleep(backoff)
            except asyncio.CancelledError:
                raise
            if not healthy:
                backoff = min(backoff * 2, SSE_RECONNECT_MAX_SECONDS)

    @callback
    def _set_sse_state(self, connected: bool, error: str | None) -> None:
        if connected and not self.sse_connected:
            _LOGGER.info("Electrolux livestream connected")
        self.sse_connected = connected
        self.sse_last_error = error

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
        # Update state and notify entities WITHOUT rescheduling the poll —
        # async_set_updated_data would reset the 5-min timer, and a chatty SSE
        # stream would then starve the reconciliation poll forever. See the
        # spec's reconciliation requirement (section 3.2).
        self.data = new_data
        self.async_update_listeners()

    async def async_send_command(
        self, appliance_id: str, command: dict
    ) -> None:
        try:
            delivered = await self.client.async_send_command(appliance_id, command)
        except ElectroluxCommandError as err:
            raise HomeAssistantError(
                f"Command rejected: {err.detail or err}"
            ) from err
        except ElectroluxApiError as err:
            # The Developer API gateway fails with 5xx now and then; the app
            # backend is a separate path to the same appliance, so try it once.
            if (
                self.ocp is not None
                and not isinstance(err, ElectroluxAuthError)
                and (err.status or 0) >= 500
            ):
                _LOGGER.info(
                    "Developer API failed (%s); sending the command through "
                    "the Electrolux app API instead", err,
                )
                try:
                    await self._async_ocp_send(appliance_id, [command])
                except HomeAssistantError:
                    _LOGGER.debug("App API fallback failed too", exc_info=True)
                else:
                    self._apply_optimistic(appliance_id, command)
                    return
            # A 5xx on /command can still reach the appliance — resync soon so
            # the UI shows what the AC actually did, then report the failure.
            self.hass.async_create_task(self.async_request_refresh())
            raise HomeAssistantError(str(err)) from err

        if self.data is None or appliance_id not in self.data:
            return

        if not delivered:
            # "Already in desired state": the cloud compared against its cached
            # state and forwarded nothing. Fine if that cache is right; if it
            # contradicts what the appliance was last told, the cache is frozen
            # and the user's command was silently lost — say so.
            if self.sync.conflicts(appliance_id, command):
                stale_before = set(self.sync.stale)
                self.sync.mark_stale(appliance_id, REASON_COMMAND_DROPPED)
                self._sync_transitions(stale_before, self.data)
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="cloud_stale_command",
                    translation_placeholders={"name": self.data[appliance_id].name},
                )
            return

        self._apply_optimistic(appliance_id, command)

    async def async_send_app_commands(
        self, appliance_id: str, commands: list[dict], expected: dict
    ) -> None:
        """Send commands through the app backend (account login), in order.

        ``expected`` is what the appliance should then report (e.g. the int
        ``flapPosition`` for a ``"4"`` sent as text), for the optimistic state.
        """
        if self.ocp is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="ocp_required"
            )
        await self._async_ocp_send(appliance_id, commands)
        self._apply_optimistic(appliance_id, expected)

    async def _async_ocp_send(self, appliance_id: str, commands: list[dict]) -> None:
        assert self.ocp is not None
        issue_id = "ocp_auth_failed"
        try:
            for command in commands:
                await self.ocp.async_send_command(appliance_id, command)
        except OcpAuthError as err:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=issue_id,
            )
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="ocp_auth_failed"
            ) from err
        except OcpError as err:
            self.hass.async_create_task(self.async_request_refresh())
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="ocp_command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        ir.async_delete_issue(self.hass, DOMAIN, issue_id)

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
        # Same as _handle_event: push optimistically without resetting the poll.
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

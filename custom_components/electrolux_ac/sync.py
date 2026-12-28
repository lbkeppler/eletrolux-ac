"""Detect when the Electrolux cloud stops receiving updates from an appliance.

Some appliances (seen on the YI09F) stop *reporting* to the Electrolux cloud
while still *receiving* commands: the AC beeps and applies a change, but
``GET /state`` keeps returning the old values — for days, until the appliance
is power-cycled. The official app shows the same frozen state. The API then
also answers "Appliance already in desired state" to any command equal to the
frozen value and drops it.

The API exposes no timestamp for reported values, so this tracker infers
staleness from two signals:

* **command_not_confirmed** — a command the cloud accepted and forwarded is not
  reflected in ``reported`` after ``confirm_seconds``, and nothing else in
  ``reported`` changed meanwhile (if something else changed, the cloud is alive
  and the appliance simply did not take the command).
* **no_updates** — while connected, no reported value changed for
  ``no_update_seconds``.

Any change in ``reported`` (poll or livestream) means the cloud is receiving
data again and clears the stale flag.

It also keeps the values the user commanded (an "overlay") on top of the
frozen ``reported`` values, so the UI does not snap back to the stale state
after every poll.
"""
from __future__ import annotations

import copy
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.util import dt as dt_util

from .const import PROP_APPLIANCE_STATE, PROP_EXECUTE_COMMAND, STATE_OFF, STATE_RUNNING

REASON_COMMAND_NOT_CONFIRMED = "command_not_confirmed"
REASON_COMMAND_DROPPED = "command_dropped"
REASON_NO_UPDATES = "no_updates"


@dataclass
class Pending:
    """A commanded value waiting to show up in ``reported``."""

    value: Any
    previous: Any
    sent_at: float


@dataclass
class StaleInfo:
    """Why and since when an appliance's cloud state is considered frozen."""

    since: datetime
    reason: str


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)
    return a == b


def reported_key(key: str, value: Any) -> tuple[str, Any]:
    """Map a command key/value to the reported property it should change."""
    if key == PROP_EXECUTE_COMMAND:
        return PROP_APPLIANCE_STATE, STATE_RUNNING if value == "ON" else STATE_OFF
    return key, value


class CloudSyncTracker:
    """Per-appliance bookkeeping of reported changes and pending commands."""

    def __init__(
        self,
        confirm_seconds: float,
        no_update_seconds: float,
        monotonic: Callable[[], float] = time.monotonic,
        utcnow: Callable[[], datetime] = dt_util.utcnow,
    ) -> None:
        self.confirm_seconds = confirm_seconds
        self.no_update_seconds = no_update_seconds
        self._now = monotonic
        self._utcnow = utcnow
        self.raw: dict[str, dict[str, Any]] = {}
        self.raw_changed_at: dict[str, float] = {}
        self.pending: dict[str, dict[str, Pending]] = {}
        self.stale: dict[str, StaleInfo] = {}

    # ----- observations -------------------------------------------------

    def observe(self, aid: str, reported: dict[str, Any]) -> None:
        """Feed a full ``reported`` snapshot from ``GET /state``."""
        previous = self.raw.get(aid)
        self.raw[aid] = copy.deepcopy(reported)
        if previous is None:
            self.raw_changed_at[aid] = self._now()
        elif previous != reported:
            self._fresh(aid)

    def observe_event(self, aid: str, prop: str, value: Any) -> None:
        """Apply one livestream property change (the cloud is receiving)."""
        raw = self.raw.setdefault(aid, {})
        path = prop.split("/")
        target = raw
        for key in path[:-1]:
            target = target.setdefault(key, {})
        target[path[-1]] = value
        self._fresh(aid)

    def _fresh(self, aid: str) -> None:
        self.raw_changed_at[aid] = self._now()
        self.stale.pop(aid, None)

    # ----- commands -----------------------------------------------------

    def record_command(self, aid: str, command: dict[str, Any]) -> None:
        """Remember values of a command the cloud accepted and forwarded."""
        raw = self.raw.get(aid, {})
        pending = self.pending.setdefault(aid, {})
        now = self._now()
        for key, value in command.items():
            rkey, rvalue = reported_key(key, value)
            previous = raw.get(rkey)
            if _same(previous, rvalue):
                pending.pop(rkey, None)
                continue
            # Keep the original "frozen" value if a pending entry exists, so a
            # second change is still compared against what the cloud last saw.
            prior = pending.get(rkey)
            pending[rkey] = Pending(
                rvalue, prior.previous if prior else previous, now
            )

    def conflicts(self, aid: str, command: dict[str, Any]) -> bool:
        """True if a command the cloud just skipped as a no-op disagrees with
        what we know the appliance was last told (the cloud value is stale)."""
        if aid in self.stale:
            return True
        pending = self.pending.get(aid, {})
        for key, value in command.items():
            rkey, rvalue = reported_key(key, value)
            item = pending.get(rkey)
            if item is not None and not _same(item.value, rvalue):
                return True
        return False

    def mark_stale(self, aid: str, reason: str) -> bool:
        """Flag an appliance as stale; return True if it was not already."""
        if aid in self.stale:
            return False
        self.stale[aid] = StaleInfo(self._utcnow(), reason)
        return True

    # ----- derived state ------------------------------------------------

    def overlay(self, aid: str) -> dict[str, Any]:
        """``reported`` with still-unconfirmed commanded values on top."""
        out = copy.deepcopy(self.raw.get(aid, {}))
        pending = self.pending.get(aid)
        if not pending:
            return out
        for rkey in list(pending):
            item = pending[rkey]
            current = out.get(rkey)
            if _same(current, item.value):
                del pending[rkey]  # confirmed by the cloud
            elif _same(current, item.previous):
                out[rkey] = item.value  # cloud still shows the old value
            else:
                del pending[rkey]  # changed elsewhere (remote/app): trust it
        return out

    def evaluate(self, aid: str, connected: bool) -> None:
        """Flag the appliance as stale when a staleness signal fires.

        Clearing is never done here: only a real change in ``reported``
        (``observe``/``observe_event``) proves the cloud is receiving again.
        """
        now = self._now()
        changed_at = self.raw_changed_at.get(aid, now)
        reason: str | None = None
        pending = self.pending.get(aid, {})
        for rkey in list(pending):
            item = pending[rkey]
            if now - item.sent_at < self.confirm_seconds:
                continue
            if changed_at > item.sent_at:
                # The cloud got other updates after the command but not this
                # one: the appliance did not take it. Stop overriding.
                del pending[rkey]
            else:
                reason = REASON_COMMAND_NOT_CONFIRMED
        if reason is None and connected and now - changed_at >= self.no_update_seconds:
            reason = REASON_NO_UPDATES
        if reason is not None:
            self.mark_stale(aid, reason)

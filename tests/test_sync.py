"""Cloud-freeze detection (sync.py) — pure tracker, fake clock."""
from datetime import datetime, timezone

from custom_components.electrolux_ac.sync import (
    REASON_COMMAND_NOT_CONFIRMED,
    REASON_NO_UPDATES,
    CloudSyncTracker,
)

AID = "ac1"
BASE = {"targetTemperatureC": 21.0, "fanSpeedSetting": "HIGH", "ambientTemperatureC": 22.0,
        "applianceState": "RUNNING"}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _tracker():
    clock = Clock()
    tr = CloudSyncTracker(180, 24 * 3600, monotonic=clock,
                          utcnow=lambda: datetime(2026, 12, 28, tzinfo=timezone.utc))
    tr.observe(AID, dict(BASE))
    return tr, clock


def test_overlay_keeps_commanded_value_while_cloud_is_frozen():
    tr, clock = _tracker()
    tr.record_command(AID, {"targetTemperatureC": 22})
    clock.t += 60
    tr.observe(AID, dict(BASE))  # poll: cloud still says 21
    assert tr.overlay(AID)["targetTemperatureC"] == 22
    tr.evaluate(AID, connected=True)
    assert AID not in tr.stale  # still inside the confirmation window


def test_confirmed_command_clears_pending():
    tr, clock = _tracker()
    tr.record_command(AID, {"targetTemperatureC": 22})
    clock.t += 30
    tr.observe(AID, {**BASE, "targetTemperatureC": 22.0})
    assert tr.overlay(AID)["targetTemperatureC"] == 22.0
    assert tr.pending[AID] == {}


def test_unconfirmed_command_marks_stale():
    tr, clock = _tracker()
    tr.record_command(AID, {"targetTemperatureC": 22})
    clock.t += 181
    tr.observe(AID, dict(BASE))
    tr.evaluate(AID, connected=True)
    assert tr.stale[AID].reason == REASON_COMMAND_NOT_CONFIRMED
    assert tr.overlay(AID)["targetTemperatureC"] == 22  # UI keeps what was sent


def test_other_updates_but_command_missing_means_appliance_ignored_it():
    tr, clock = _tracker()
    tr.record_command(AID, {"targetTemperatureC": 22})
    clock.t += 60
    tr.observe(AID, {**BASE, "ambientTemperatureC": 23.0})  # cloud is alive
    clock.t += 200
    tr.evaluate(AID, connected=True)
    assert AID not in tr.stale
    assert tr.overlay(AID)["targetTemperatureC"] == 21.0  # stop overriding


def test_change_from_elsewhere_wins_over_pending():
    tr, clock = _tracker()
    tr.record_command(AID, {"targetTemperatureC": 22})
    tr.observe(AID, {**BASE, "targetTemperatureC": 19.0})  # remote control
    assert tr.overlay(AID)["targetTemperatureC"] == 19.0
    assert tr.pending[AID] == {}


def test_no_updates_for_a_day_marks_stale_only_when_connected():
    tr, clock = _tracker()
    clock.t += 24 * 3600
    tr.observe(AID, dict(BASE))
    tr.evaluate(AID, connected=False)
    assert AID not in tr.stale
    tr.evaluate(AID, connected=True)
    assert tr.stale[AID].reason == REASON_NO_UPDATES


def test_any_reported_change_recovers():
    tr, clock = _tracker()
    tr.mark_stale(AID, REASON_NO_UPDATES)
    tr.observe(AID, {**BASE, "ambientTemperatureC": 24.0})
    assert AID not in tr.stale


def test_livestream_event_recovers_and_updates_nested_raw():
    tr, clock = _tracker()
    tr.mark_stale(AID, REASON_NO_UPDATES)
    tr.observe_event(AID, "networkInterface/linkQualityIndicator", "GOOD")
    assert AID not in tr.stale
    assert tr.raw[AID]["networkInterface"]["linkQualityIndicator"] == "GOOD"


def test_conflicts_detects_dropped_command_against_frozen_value():
    tr, clock = _tracker()
    tr.record_command(AID, {"targetTemperatureC": 22})
    # user now asks 21 = frozen cloud value → cloud says "already in state"
    assert tr.conflicts(AID, {"targetTemperatureC": 21}) is True
    assert tr.conflicts(AID, {"fanSpeedSetting": "HIGH"}) is False
    tr.mark_stale(AID, REASON_NO_UPDATES)
    assert tr.conflicts(AID, {"fanSpeedSetting": "HIGH"}) is True


def test_execute_command_maps_to_appliance_state():
    tr, clock = _tracker()
    tr.record_command(AID, {"executeCommand": "OFF"})
    assert tr.overlay(AID)["applianceState"] == "OFF"
    assert "executeCommand" not in tr.overlay(AID)


def test_second_change_still_compares_against_frozen_value():
    tr, clock = _tracker()
    tr.record_command(AID, {"targetTemperatureC": 22})
    tr.record_command(AID, {"targetTemperatureC": 23})
    tr.observe(AID, dict(BASE))
    assert tr.overlay(AID)["targetTemperatureC"] == 23
    assert tr.pending[AID]["targetTemperatureC"].previous == 21.0

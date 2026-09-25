"""Tests for the deterministic mode controller state machine.

The controller is pure: it reduces evidence to a mode, applies hysteresis
between automatic non-conflict states, keeps the last confirmed safe
profile on conflict, and never applies on conflict or degraded.
"""

from __future__ import annotations

import pytest

from client.controller_config import ControllerConfig, RuleSelector, TypedWorkloadRule
from client.mode_controller import (
    MODES,
    ApplyReceipt,
    ModeController,
    WorkloadEvidence,
)


class StubApplier:
    """A ProfileApplier that records calls and returns a fixed outcome."""

    def __init__(self, confirmed: str | None = None, reason: str | None = None):
        self.confirmed = confirmed
        self.reason = reason
        self.requested: list[str] = []

    def apply(self, profile: str):
        self.requested.append(profile)
        if self.reason is None:
            return ApplyReceipt(requested_profile=profile,
                              confirmed_profile=self.confirmed, reason=None)
        return ApplyReceipt(requested_profile=profile,
                           confirmed_profile=self.confirmed, reason=self.reason)

    def profile_for_mode(self, mode: str):
        return None


def evidence(inference=False, gaming=False, loading=False, complete=True, at=0.0):
    return WorkloadEvidence(
        inference_active=inference,
        inference_loading=loading,
        gaming_active=gaming,
        complete=complete,
        observed_at=at,
    )


@pytest.fixture
def controller():
    return ModeController(hysteresis_seconds=5.0, applier=StubApplier())


# ---------------------------------------------------------------------------
# The transition table.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "inference,gaming,expected",
    [
        (False, False, "idle"),
        (True, False, "inference-active"),
        (False, True, "gaming-active"),
        (True, True, "conflict"),
    ],
)
def test_transition_table(controller, inference, gaming, expected):
    snapshot = controller.observe(evidence(inference=inference, gaming=gaming, at=10.0))
    assert snapshot.mode == expected


def test_inference_loading_wins_over_active(controller):
    snapshot = controller.observe(
        evidence(inference=True, loading=True, at=10.0)
    )
    assert snapshot.mode == "inference-loading"


def test_incomplete_evidence_is_degraded(controller):
    snapshot = controller.observe(evidence(inference=True, complete=False, at=10.0))
    assert snapshot.mode == "degraded"


# ---------------------------------------------------------------------------
# Conflict keeps the last confirmed safe profile and asks for policy.
# ---------------------------------------------------------------------------


def test_conflict_keeps_last_confirmed_profile(controller):
    applier = controller._applier
    applier.confirmed = "AI"
    controller.observe(evidence(inference=True, gaming=False, at=10.0))
    before = controller.snapshot.confirmed_profile
    after = controller.observe(evidence(inference=True, gaming=True, at=11.0))
    assert after.confirmed_profile == before
    assert after.pending_choice is True


# ---------------------------------------------------------------------------
# A user override wins until explicitly released.
# ---------------------------------------------------------------------------


def test_override_wins_until_released(controller):
    controller.select_mode("gaming-active", "Game")
    controller.observe(evidence(inference=True, gaming=False, at=12.0))
    assert controller.snapshot.mode == "gaming-active"
    controller.release_override()
    assert controller.snapshot.mode == "inference-active"


# ---------------------------------------------------------------------------
# Hysteresis: a brief evidence blip does not flip the mode.
# ---------------------------------------------------------------------------


def test_hysteresis_holds_mode_within_window(controller):
    controller.observe(evidence(inference=True, gaming=False, at=10.0))
    # A gaming blip at t=11 (within 5s of the t=10 inference transition).
    snapshot = controller.observe(evidence(inference=False, gaming=True, at=11.0))
    assert snapshot.mode == "inference-active"
    # Past the deadline, the mode flips.
    snapshot = controller.observe(evidence(inference=False, gaming=True, at=16.0))
    assert snapshot.mode == "gaming-active"


def test_hysteresis_does_not_apply_suppressed_mode(controller):
    applier = controller.applier
    applier.confirmed = "AI"
    controller.observe(evidence(inference=True, at=10.0))
    applier.confirmed = "Game"

    held = controller.observe(evidence(gaming=True, at=11.0))

    assert held.mode == "inference-active"
    assert held.confirmed_profile == "AI"
    assert applier.requested == ["AI"]
    controller.observe(evidence(gaming=True, at=16.0))
    assert applier.requested == ["AI", "Game"]


def test_workload_class_rule_matches_only_its_class():
    config = ControllerConfig(schema_version=1, rules=[
        TypedWorkloadRule("gaming", RuleSelector("workload-class", workload_class="gaming"), "Game"),
    ])
    applier = StubApplier(confirmed="AI")
    controller = ModeController(config=config, applier=applier)

    controller.observe(evidence(inference=True, at=10.0))

    assert applier.requested == ["AI"]


def test_highest_priority_matching_selector_wins():
    config = ControllerConfig(schema_version=1, rules=[
        TypedWorkloadRule("general", RuleSelector("workload-class", workload_class="gaming"), "Efficiency", priority=1),
        TypedWorkloadRule("specific", RuleSelector("application", application_id="steam"), "Game", priority=5),
    ])
    applier = StubApplier(confirmed="Game")
    controller = ModeController(config=config, applier=applier)
    observed = evidence(gaming=True, at=10.0)
    observed.raw["application_id"] = "steam"

    controller.observe(observed)

    assert applier.requested == ["Game"]


def test_equal_priority_conflicting_rules_require_choice():
    config = ControllerConfig(schema_version=1, rules=[
        TypedWorkloadRule("class", RuleSelector("workload-class", workload_class="gaming"), "Efficiency", priority=5),
        TypedWorkloadRule("app", RuleSelector("application", application_id="steam"), "Game", priority=5),
    ])
    applier = StubApplier(confirmed="Game")
    controller = ModeController(config=config, applier=applier)
    observed = evidence(gaming=True, at=10.0)
    observed.raw["application_id"] = "steam"

    state = controller.observe(observed)

    assert state.mode == "conflict"
    assert state.pending_choice is True
    assert applier.requested == []


def test_resolved_conflict_exits_immediately_and_clears_choice():
    applier = StubApplier(confirmed="AI")
    controller = ModeController(applier=applier)
    controller.observe(evidence(inference=True, at=10.0))
    controller.observe(evidence(inference=True, gaming=True, at=11.0))

    state = controller.observe(evidence(inference=True, at=12.0))

    assert state.mode == "inference-active"
    assert state.pending_choice is False
    assert applier.requested == ["AI"]


def test_restored_state_uses_live_readback_and_avoids_duplicate_apply():
    original_applier = StubApplier(confirmed="AI")
    original = ModeController(applier=original_applier)
    original.observe(evidence(inference=True, at=10.0))
    persisted = original.export_state()
    replacement_applier = StubApplier(confirmed="AI")
    replacement = ModeController(applier=replacement_applier)

    replacement.restore_state(persisted, confirmed_profile="AI")
    replacement.observe(evidence(inference=True, at=11.0))

    assert replacement.snapshot.confirmed_profile == "AI"
    assert replacement_applier.requested == []


def test_restore_keeps_recent_receipt_and_remaining_hysteresis(monkeypatch):
    monkeypatch.setattr("client.mode_controller.monotonic", lambda: 11.0)
    monkeypatch.setattr("client.mode_controller.wall_time", lambda: 10011.0)
    original_applier = StubApplier(confirmed="AI")
    original = ModeController(applier=original_applier, hysteresis_seconds=5.0)
    original.observe(evidence(inference=True, at=10.0))
    persisted = original.export_state()
    replacement_applier = StubApplier(confirmed="Game")
    replacement = ModeController(applier=replacement_applier, hysteresis_seconds=5.0)
    monkeypatch.setattr("client.mode_controller.monotonic", lambda: 12.0)
    monkeypatch.setattr("client.mode_controller.wall_time", lambda: 10012.0)

    replacement.restore_state(persisted, confirmed_profile="AI")

    assert replacement.snapshot.observed_at == 10.0
    assert replacement.snapshot.hysteresis_deadline == 15.0
    assert replacement.snapshot.last_receipt == ApplyReceipt("AI", "AI", None)
    held = replacement.observe(evidence(gaming=True, at=13.0))
    assert held.mode == "inference-active"
    assert replacement_applier.requested == []
    replacement.observe(evidence(gaming=True, at=15.0))
    assert replacement_applier.requested == ["Game"]


def test_restore_expires_monotonic_window_after_reboot(monkeypatch):
    monkeypatch.setattr("client.mode_controller.monotonic", lambda: 1001.0)
    monkeypatch.setattr("client.mode_controller.wall_time", lambda: 20001.0)
    original = ModeController(applier=StubApplier(confirmed="AI"), hysteresis_seconds=5.0)
    original.observe(evidence(inference=True, at=1000.0))
    persisted = original.export_state()
    replacement_applier = StubApplier(confirmed="Game")
    replacement = ModeController(applier=replacement_applier, hysteresis_seconds=5.0)
    monkeypatch.setattr("client.mode_controller.monotonic", lambda: 2.0)
    monkeypatch.setattr("client.mode_controller.wall_time", lambda: 21000.0)

    replacement.restore_state(persisted, confirmed_profile="AI")

    assert replacement.snapshot.observed_at == 0.0
    assert replacement.snapshot.hysteresis_deadline == 0.0
    replacement.observe(evidence(gaming=True, at=3.0))
    assert replacement.snapshot.mode == "gaming-active"
    assert replacement_applier.requested == ["Game"]


def test_restore_expires_overlapping_monotonic_window_from_new_boot(monkeypatch):
    monkeypatch.setattr("client.mode_controller.monotonic", lambda: 11.0)
    monkeypatch.setattr("client.mode_controller.wall_time", lambda: 10011.0)
    original = ModeController(applier=StubApplier(confirmed="AI"), hysteresis_seconds=5.0)
    original.observe(evidence(inference=True, at=10.0))
    persisted = original.export_state()
    replacement = ModeController(applier=StubApplier(confirmed="Game"), hysteresis_seconds=5.0)
    monkeypatch.setattr("client.mode_controller.monotonic", lambda: 12.0)
    monkeypatch.setattr("client.mode_controller.wall_time", lambda: 11012.0)

    replacement.restore_state(persisted, confirmed_profile="AI")

    assert replacement.snapshot.hysteresis_deadline == 0.0


def test_restored_override_survives_with_unknown_live_profile():
    original = ModeController()
    original.select_mode("gaming-active", "Game")
    persisted = original.export_state()
    replacement_applier = StubApplier(confirmed="Game")
    replacement = ModeController(applier=replacement_applier)

    replacement.restore_state(persisted, confirmed_profile=None)
    replacement.observe(evidence(inference=True, at=11.0))

    assert replacement.snapshot.mode == "degraded"
    assert replacement.snapshot.pending_choice is True
    assert replacement.snapshot.confirmed_profile is None
    assert replacement.snapshot.last_receipt.reason
    assert replacement_applier.requested == []


def test_daemon_reset_marks_restored_override_degraded_without_auto_apply():
    original = ModeController()
    original.select_mode("gaming-active", "Game")
    persisted = original.export_state()
    applier = StubApplier(confirmed="Game")
    replacement = ModeController(applier=applier)

    replacement.restore_state(persisted, confirmed_profile="Stock")
    state = replacement.observe(evidence(gaming=True, at=12.0))

    assert state.mode == "degraded"
    assert state.pending_choice is True
    assert state.confirmed_profile == "Stock"
    assert state.last_receipt.requested_profile == "Game"
    assert state.last_receipt.confirmed_profile == "Stock"
    assert state.last_receipt.reason
    assert applier.requested == []


# ---------------------------------------------------------------------------
# Degraded and conflict never invoke the applier.
# ---------------------------------------------------------------------------


def test_degraded_does_not_apply(controller):
    applier = controller._applier
    controller.observe(evidence(inference=True, complete=False, at=10.0))
    assert applier.requested == []


def test_conflict_does_not_apply(controller):
    applier = controller._applier
    controller.observe(evidence(inference=True, gaming=True, at=10.0))
    assert applier.requested == []


# ---------------------------------------------------------------------------
# Failed applies preserve the old confirmed profile and record a receipt.
# ---------------------------------------------------------------------------


def test_failed_apply_keeps_confirmed_and_records_receipt(controller):
    applier = controller._applier
    applier.confirmed = None
    applier.reason = "read-back mismatch"
    controller.observe(evidence(inference=True, gaming=False, at=10.0))
    snapshot = controller.snapshot
    assert snapshot.confirmed_profile is None
    assert snapshot.last_receipt is not None
    assert snapshot.last_receipt.confirmed_profile is None
    assert snapshot.last_receipt.reason == "read-back mismatch"


def test_timeout_produces_degraded_receipt(controller):
    applier = controller._applier
    applier.confirmed = None
    applier.reason = "timeout"
    controller.observe(evidence(inference=True, gaming=False, at=10.0))
    snapshot = controller.snapshot
    assert snapshot.last_receipt.reason == "timeout"


def test_modes_set_is_complete():
    assert MODES == {
        "idle",
        "inference-loading",
        "inference-active",
        "gaming-active",
        "conflict",
        "degraded",
    }

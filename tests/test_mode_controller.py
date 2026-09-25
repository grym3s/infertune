"""Tests for the deterministic mode controller state machine.

The controller is pure: it reduces evidence to a mode, applies hysteresis
between automatic non-conflict states, keeps the last confirmed safe
profile on conflict, and never applies on conflict or degraded.
"""

from __future__ import annotations

import pytest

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

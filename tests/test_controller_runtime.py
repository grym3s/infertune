"""Tests for the portable application providers and the controller runtime.

The runtime is the thin adapter between the pure state machine and the
platform: it selects an evidence provider (window when the desktop
supports it, process otherwise), feeds the state machine, and drives a
daemon-backed applier whose read-back is recorded as a receipt.
"""

from __future__ import annotations

import pytest

from client.controller_runtime import (
    ApplicationEvidence,
    ControllerRuntime,
    DaemonApplier,
    HyprlandProvider,
    ProcessProvider,
)
from client.mode_controller import WorkloadEvidence


class FakeIpcClient:
    """A stand-in for AsyncIpcClient that returns canned results."""

    def __init__(self):
        self.apply_result = {"profile": "AI", "confirmed": "AI"}
        self.current_profile = "AI"
        self.calls: list[tuple[str, dict | None]] = []
        self.fail_apply = None

    async def request(self, method, params=None, timeout=None):
        self.calls.append((method, params))
        if method == "apply_profile":
            if self.fail_apply is not None:
                raise self.fail_apply
            return self.apply_result
        if method == "get_current_profile":
            return {"profile": self.current_profile}
        return {}


def inference_evidence():
    return WorkloadEvidence(inference_active=True, complete=True, observed_at=1.0)


@pytest.fixture
def runtime():
    fake = FakeIpcClient()
    return ControllerRuntime(
        applier=DaemonApplier(fake),
        provider_factory=lambda env: ProcessProvider(),
    ), fake


# ---------------------------------------------------------------------------
# Provider selection and fallback.
# ---------------------------------------------------------------------------


def test_unsupported_desktop_falls_back_to_process_provider(runtime):
    rt, _ = runtime
    snapshot = rt.poll_once_sync(
        evidence=inference_evidence(), env={"XDG_CURRENT_DESKTOP": "GNOME"}
    )
    assert snapshot.application_evidence.source == "process"
    assert "window matching unavailable" in snapshot.application_evidence.reason


def test_hyprland_desktop_uses_window_provider():
    provider = _select_provider({"XDG_CURRENT_DESKTOP": "Hyprland"})
    assert isinstance(provider, HyprlandProvider)


def test_process_provider_reports_process_source():
    evidence = ProcessProvider().gather()
    assert evidence.source == "process"


def _select_provider(env):
    from client.controller_runtime import select_provider

    return select_provider(env)


# ---------------------------------------------------------------------------
# Apply receipts record the daemon read-back.
# ---------------------------------------------------------------------------


def test_profile_apply_records_daemon_readback(runtime):
    rt, fake = runtime
    fake.apply_result = {"profile": "AI", "confirmed": "AI"}
    fake.current_profile = "AI"
    snapshot = rt.poll_once_sync(evidence=inference_evidence())
    assert snapshot.last_receipt.requested_profile == "AI"
    assert snapshot.last_receipt.confirmed_profile == "AI"


def test_apply_mismatch_is_visible(runtime):
    rt, fake = runtime
    fake.apply_result = {"profile": "AI", "confirmed": "Game"}
    fake.current_profile = "Game"
    snapshot = rt.poll_once_sync(evidence=inference_evidence())
    assert snapshot.last_receipt.confirmed_profile == "Game"
    assert snapshot.last_receipt.reason is not None


def test_apply_failure_is_degraded(runtime):
    rt, fake = runtime
    fake.fail_apply = ConnectionError("daemon went away")
    snapshot = rt.poll_once_sync(evidence=inference_evidence())
    assert snapshot.last_receipt.confirmed_profile is None
    assert "daemon went away" in snapshot.last_receipt.reason


# ---------------------------------------------------------------------------
# The application evidence is always present in a snapshot.
# ---------------------------------------------------------------------------


def test_snapshot_always_carries_application_evidence(runtime):
    rt, _ = runtime
    snapshot = rt.poll_once_sync(evidence=inference_evidence())
    assert isinstance(snapshot.application_evidence, ApplicationEvidence)


# ---------------------------------------------------------------------------
# Exactly-once auto-revert receipts (Task 4).
# ---------------------------------------------------------------------------


def _revert_runtime():
    """A runtime wired with a real AutoRevertWatcher + DaemonApplier."""
    from client.autorevert import AutoRevertWatcher

    fake = FakeIpcClient()
    applier = DaemonApplier(fake)
    watcher = AutoRevertWatcher(last_known_good="Stock", trigger_count=1, cooldown_s=0)
    rt = ControllerRuntime(applier=applier, watcher=watcher)
    return rt, fake


def test_same_reset_event_applies_stock_once():
    from client.autorevert import InstabilityEvent

    rt, _ = _revert_runtime()
    event = InstabilityEvent(kind="watchdog", gpu="gpu-0", detail="unstable", at=1000.0)
    rt.note_event(event, id="reset-7")
    rt.note_event(event, id="reset-7")
    assert rt.applier._ipc.calls.count(("apply_profile", {"profile": "Stock"})) == 1


def test_revert_readback_failure_is_visible():
    from client.autorevert import InstabilityEvent

    rt, fake = _revert_runtime()
    fake.apply_result = {"profile": "Stock", "confirmed": "Game"}
    fake.current_profile = "Game"
    event = InstabilityEvent(kind="watchdog", gpu="gpu-0", detail="unstable", at=1000.0)
    receipt = rt.note_event(event, id="reset-8")
    assert receipt.confirmed is False
    assert receipt.reason


def test_distinct_reset_events_apply_twice():
    from client.autorevert import InstabilityEvent

    rt, fake = _revert_runtime()
    fake.apply_result = {"profile": "Stock", "confirmed": "Stock"}
    e1 = InstabilityEvent(kind="watchdog", gpu="gpu-0", detail="a", at=1000.0)
    e2 = InstabilityEvent(kind="watchdog", gpu="gpu-0", detail="b", at=1001.0)
    rt.note_event(e1, id="reset-1")
    rt.note_event(e2, id="reset-2")
    assert rt.applier._ipc.calls.count(("apply_profile", {"profile": "Stock"})) == 2

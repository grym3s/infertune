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
        self.apply_result = None
        self.reset_result = {"stock": True, "profile": None}
        self.calls: list[tuple[str, dict | None]] = []
        self.fail_apply = None

    async def request(self, method, params=None, timeout=None):
        self.calls.append((method, params))
        if method == "list_gpus":
            return [{"id": "gpu-0"}]
        if method == "list_profiles":
            return [{"name": name, "source": "builtin"} for name in ("Stock", "Efficiency", "Performance")]
        if method == "apply_profile":
            if self.fail_apply is not None:
                raise self.fail_apply
            return self.apply_result or {"profile": params["profile"]["name"]}
        if method == "reset_defaults":
            return self.reset_result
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


def test_process_provider_reports_all_exact_known_workloads(tmp_path):
    for pid, name in (("101", "steam"), ("102", "lm-studio"), ("103", "steam-helper")):
        proc = tmp_path / pid
        proc.mkdir()
        (proc / "comm").write_text(name + "\n")
    evidence = ProcessProvider(proc_root=tmp_path).gather()
    assert evidence.source == "process"
    assert evidence.workloads == frozenset({"gaming", "inference"})
    assert evidence.app is None  # a process name is not fabricated window metadata
    assert evidence.to_dict()["workloads"] == ["gaming", "inference"]


def _select_provider(env):
    from client.controller_runtime import select_provider

    return select_provider(env)


# ---------------------------------------------------------------------------
# Apply receipts record the daemon read-back.
# ---------------------------------------------------------------------------


def test_profile_apply_records_daemon_readback(runtime):
    rt, fake = runtime
    snapshot = rt.poll_once_sync(evidence=inference_evidence())
    assert snapshot.last_receipt.requested_profile == "Efficiency"
    assert snapshot.last_receipt.confirmed_profile == "Efficiency"


def test_apply_mismatch_is_visible(runtime):
    rt, fake = runtime
    fake.apply_result = {"profile": "Performance"}
    snapshot = rt.poll_once_sync(evidence=inference_evidence())
    assert snapshot.last_receipt.confirmed_profile == "Performance"
    assert snapshot.last_receipt.reason is not None


def test_apply_failure_is_degraded(runtime):
    rt, fake = runtime
    fake.fail_apply = ConnectionError("daemon went away")
    snapshot = rt.poll_once_sync(evidence=inference_evidence())
    assert snapshot.last_receipt.confirmed_profile is None
    assert "daemon went away" in snapshot.last_receipt.reason


def test_bridge_applier_sends_gpu_and_profile_object_and_reads_state():
    class Bridge:
        def __init__(self):
            self.calls = []

        def call_sync(self, method, params, timeout=None):
            self.calls.append((method, params))
            return {"gpu": "gpu-0", "profile": params["profile"]["name"]}

    bridge = Bridge()
    profile = {"name": "Efficiency", "source": "builtin"}
    applier = DaemonApplier(
        bridge,
        gpu_supplier=lambda: "gpu-0",
        profile_supplier=lambda name: profile if name == "Efficiency" else None,
    )

    receipt = applier.apply("Efficiency")

    assert receipt.ok
    assert receipt.confirmed_profile == "Efficiency"
    assert bridge.calls == [
        ("apply_profile", {"gpu": "gpu-0", "profile": profile})
    ]


def test_handoff_seeds_only_a_live_matching_confirmed_profile():
    live = {
        "gpu": "gpu-0", "profile": None, "stock": False,
        "power_cap_w": 180, "voltage_offset_mv": -100,
        "clock_offset_mhz": 0, "fan": {"mode": "curve", "curve": [[30, 20]]},
    }
    applied = {**live, "profile": "Efficiency"}

    class Bridge:
        def call_sync(self, method, params, timeout=None):
            if method == "get_state":
                return live
            return {"applied": {"gpu-0": applied}}

    applier = DaemonApplier(Bridge(), gpu_supplier=lambda: "gpu-0")
    assert applier.confirmed_profile_from_readback() == "Efficiency"
    live["power_cap_w"] = 175
    assert applier.confirmed_profile_from_readback() is None
    live["power_cap_w"] = 180
    live["profile"] = "Performance"
    assert applier.confirmed_profile_from_readback() is None
    live["stock"] = True
    assert applier.confirmed_profile_from_readback() == "Stock"


def test_handoff_rejects_missing_or_wrong_gpu_readback():
    class Bridge:
        live = None

        def call_sync(self, method, params, timeout=None):
            assert method == "get_state"
            return self.live

    bridge = Bridge()
    applier = DaemonApplier(bridge, gpu_supplier=lambda: "gpu-0")
    with pytest.raises(ValueError, match="live GPU state"):
        applier.confirmed_profile_from_readback()
    bridge.live = {"gpu": "gpu-1", "stock": True}
    with pytest.raises(ValueError, match="live GPU state"):
        applier.confirmed_profile_from_readback()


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
    applies = [params for method, params in rt.applier._ipc.calls if method == "reset_defaults"]
    assert applies == [{"gpu": "gpu-0"}]


def test_revert_readback_failure_is_visible():
    from client.autorevert import InstabilityEvent

    rt, fake = _revert_runtime()
    fake.reset_result = {"stock": False, "profile": "Performance"}
    event = InstabilityEvent(kind="watchdog", gpu="gpu-0", detail="unstable", at=1000.0)
    receipt = rt.note_event(event, id="reset-8")
    assert receipt.confirmed is False
    assert receipt.reason


def test_distinct_reset_events_apply_twice():
    from client.autorevert import InstabilityEvent

    rt, fake = _revert_runtime()
    fake.reset_result = {"stock": True, "profile": None}
    e1 = InstabilityEvent(kind="watchdog", gpu="gpu-0", detail="a", at=1000.0)
    e2 = InstabilityEvent(kind="watchdog", gpu="gpu-0", detail="b", at=1001.0)
    rt.note_event(e1, id="reset-1")
    rt.note_event(e2, id="reset-2")
    applies = [params for method, params in rt.applier._ipc.calls if method == "reset_defaults"]
    assert len(applies) == 2
    assert all(params == {"gpu": "gpu-0"} for params in applies)

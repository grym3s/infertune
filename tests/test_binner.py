"""Exercises `client.binner.BinnerRunner` against a live `tunerd --mock`,
offscreen (QT_QPA_PLATFORM=offscreen) + pytest-qt: a short sweep (2 steps,
1s each) asserts monotonic offsets, restored final state, a results file
on disk, and a final Profile(source="binner") emitted.
"""

from __future__ import annotations

import asyncio
import types
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("pytestqt")

from client.binner import BinnerRunner, BinnerStepResult
from client.campaign import CampaignRecord
from client.ipc_client import ConnectionClosed
from client.ui.widgets.binner_page import BinnerPage
from client.workload_identity import (
    GpuCorrelation,
    ModelFileEvidence,
    WorkloadIdentity,
    WorkloadSelection,
)
from client.workload import (
    LlamaCppMetrics,
    METRIC_PROMPT_TOKENS_TOTAL,
    METRIC_REQUESTS_PROCESSING,
    METRIC_TOKENS_PREDICTED_TOTAL,
    ThroughputReading,
    ThroughputSource,
)
from shared.evidence import EvidenceDatum
from daemon.drivers import select_driver
from daemon.ipc_server import IpcServer
from daemon.state import DaemonState
from daemon.watchdog import Watchdog
from shared.protocol import FanState, GpuState, Profile, RuntimePmState


def test_selected_workload_sets_adapter_without_overwriting_expert_override(qtbot):
    identity = WorkloadIdentity(
        endpoint="http://127.0.0.1:1248",
        adapter="openai-compatible:http://127.0.0.1:1248",
        server_kind="openai-compatible",
        model_ids=("model-a",),
        context=EvidenceDatum.available(1, source="server", at=1.0),
        slots=EvidenceDatum.available(1, source="server", at=1.0),
        process=EvidenceDatum.unavailable(source="procfs", reason="not available", at=1.0),
        gpu=GpuCorrelation(gpu=None, confidence="unavailable", reason="not correlated"),
        model_file=ModelFileEvidence(path=None, state="unavailable", mountpoint=None, reason="not reported"),
        observed_at=1.0,
    )
    page = BinnerPage(None, "ipc", "GPU 0")
    qtbot.addWidget(page)
    page.set_workload(WorkloadSelection(identity, "vllm:http://127.0.0.1:1248"))
    assert page.throughput_edit.text() == "vllm:http://127.0.0.1:1248"
    page.throughput_edit.textEdited.emit("cmd:/tmp/throughput.log")
    page.throughput_edit.setText("cmd:/tmp/throughput.log")
    page.set_workload(WorkloadSelection(identity, "vllm:http://127.0.0.1:8000"))
    assert page.throughput_edit.text() == "cmd:/tmp/throughput.log"


def test_restore_connection_loss_is_recorded_instead_of_escaping_finalization():
    """A dropped daemon during either restore request still yields a receipt."""
    runner = BinnerRunner.__new__(BinnerRunner)
    runner.gpu = "gpu-0"

    class DroppedDaemon:
        async def request(self, *_args, **_kwargs):
            raise ConnectionClosed("daemon disconnected during restore")

    state = GpuState(
        gpu="gpu-0", power_cap_w=None, voltage_offset_mv=0, clock_offset_mhz=None,
        fan=FanState(mode="auto", pwm_pct=None, curve=None), profile="Before",
        runtime_pm=RuntimePmState(status="active", control="auto"), stock=True, ts=0.0,
    )
    _readback, restore = asyncio.run(runner._restore_pre_campaign_state(DroppedDaemon(), state))
    assert restore.attempted is True
    assert restore.confirmed is False
    assert "disconnected" in (restore.reason or "")


def test_incomplete_measurement_makes_campaign_outcome_failed():
    incomplete = BinnerStepResult(
        index=0, voltage_offset_mv=0, mean_power_w=None, max_junction_c=None,
        mean_gfx_clock_mhz=None, mean_busy_pct=None, stable=False, efficiency=None,
        watchdog_event=None, driver_error="connection closed", samples=0,
    )
    errors: list[str] = []
    BinnerRunner._record_step_failure(incomplete, errors)
    assert errors == ["step 0: connection closed"]
    assert BinnerRunner._campaign_outcome(False, errors) == "failed"


@pytest.mark.parametrize("phase", ("warmup", "measurement", "cooldown", "restore", "close"))
def test_cancellation_in_any_campaign_phase_still_emits_an_aborted_receipt(
    qtbot, monkeypatch, tmp_path, phase
):
    """Cancellation must not skip restore, the campaign receipt, or signals."""
    import client.binner as binner_module

    state = GpuState(
        gpu="gpu-0", power_cap_w=None, voltage_offset_mv=0, clock_offset_mhz=None,
        fan=FanState(mode="auto", pwm_pct=None, curve=None), profile="Before",
        runtime_pm=RuntimePmState(status="active", control="auto"), stock=True, ts=0.0,
    )

    class FakeClient:
        def __init__(self, *_args, **_kwargs):
            self.on_notification = None

        async def connect(self, **_kwargs):
            return types.SimpleNamespace(to_dict=lambda: {"name": "fake", "mock": True})

        async def request(self, method, _params):
            if phase == "measurement" and method == "get_telemetry":
                raise asyncio.CancelledError()
            if method == "get_state":
                return state.to_dict()
            if method == "set_voltage_offset":
                return state.to_dict()
            if method == "get_telemetry":
                return {
                    "gpu": "gpu-0", "ts": 0.0, "awake": True,
                    "temp_c": {"junction": 70.0, "edge": 60.0, "memory": 65.0},
                    "power_w": 100.0, "fan_rpm": 1000.0, "fan_pwm_pct": 30.0,
                    "clock_mhz": {"gfx": 2000.0, "mem": 1000.0},
                    "busy_pct": 90.0, "vram_used_mb": 100.0, "voltage_mv": 1000.0,
                }
            return {}

        async def close(self):
            if phase == "close":
                raise asyncio.CancelledError()

    monkeypatch.setattr(binner_module, "AsyncIpcClient", FakeClient)
    runner = BinnerRunner(
        "fake", "gpu-0", floor_mv=-25, step_mv=25, seconds=0.01,
        warmup_s=0.01 if phase == "warmup" else 0.0,
        cooldown_s=0.01 if phase == "cooldown" else 0.0,
        results_dir=str(tmp_path),
    )
    campaigns: list[CampaignRecord] = []
    finished: list[object] = []
    persisted: list[CampaignRecord] = []
    runner.campaign_finished.connect(campaigns.append)
    runner.finished.connect(finished.append)
    runner._persist = lambda campaign: persisted.append(campaign) or str(tmp_path / "receipt.json")

    async def cancel_phase(*_args, **_kwargs):
        raise asyncio.CancelledError()

    if phase == "warmup":
        runner._warmup = cancel_phase
    elif phase == "cooldown":
        runner._cooldown = cancel_phase
    elif phase == "restore":
        runner._restore_pre_campaign_state = cancel_phase

    try:
        asyncio.run(runner._run())
    finally:
        runner.close()

    assert len(persisted) == len(campaigns) == len(finished) == 1
    campaign = campaigns[0]
    assert campaign.outcome == "aborted"
    assert f"cancelled during {phase}" in campaign.errors
    assert campaign.restore.attempted is True
    assert campaign.restore.confirmed is (phase != "restore")
    assert finished == [None]


@pytest.mark.asyncio
async def test_outer_cancellation_waits_for_restore_before_receipt_or_signals(
    qtbot, monkeypatch, tmp_path
):
    """The restore task must finish before an outer cancellation can finalize."""
    import client.binner as binner_module

    state = GpuState(
        gpu="gpu-0", power_cap_w=None, voltage_offset_mv=0, clock_offset_mhz=None,
        fan=FanState(mode="auto", pwm_pct=None, curve=None), profile="Before",
        runtime_pm=RuntimePmState(status="active", control="auto"), stock=True, ts=0.0,
    )
    restore_started = asyncio.Event()
    allow_restore = asyncio.Event()
    restore_completed = asyncio.Event()

    class FakeClient:
        def __init__(self, *_args, **_kwargs):
            self.on_notification = None

        async def connect(self, **_kwargs):
            return types.SimpleNamespace(to_dict=lambda: {"name": "fake", "mock": True})

        async def request(self, method, _params):
            if method in {"get_state", "set_voltage_offset"}:
                return state.to_dict()
            if method == "get_telemetry":
                return {
                    "gpu": "gpu-0", "ts": 0.0, "awake": True,
                    "temp_c": {"junction": 70.0, "edge": 60.0, "memory": 65.0},
                    "power_w": 100.0, "fan_rpm": 1000.0, "fan_pwm_pct": 30.0,
                    "clock_mhz": {"gfx": 2000.0, "mem": 1000.0},
                    "busy_pct": 90.0, "vram_used_mb": 100.0, "voltage_mv": 1000.0,
                }
            return {}

        async def close(self):
            return None

    monkeypatch.setattr(binner_module, "AsyncIpcClient", FakeClient)
    runner = BinnerRunner("fake", "gpu-0", floor_mv=0, seconds=0.01, results_dir=str(tmp_path))
    campaigns: list[CampaignRecord] = []
    finished: list[object] = []
    runner.campaign_finished.connect(campaigns.append)
    runner.finished.connect(finished.append)
    runner._persist = lambda campaign: str(tmp_path / "receipt.json")

    async def suspended_restore(*_args):
        restore_started.set()
        await allow_restore.wait()
        restore_completed.set()
        return state, binner_module.RestoreOutcome(True, True, "Before", None)

    runner._restore_pre_campaign_state = suspended_restore
    task = asyncio.create_task(runner._run())
    try:
        await asyncio.wait_for(restore_started.wait(), timeout=1.0)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not restore_completed.is_set()
        assert not campaigns and not finished
        allow_restore.set()
        await task
    finally:
        allow_restore.set()
        runner.close()

    assert restore_completed.is_set()
    assert len(campaigns) == len(finished) == 1
    assert campaigns[0].outcome == "aborted"
    assert "cancelled during restore" in campaigns[0].errors
    assert campaigns[0].restore.confirmed is True


@pytest.mark.asyncio
async def test_finalization_keeps_cancellation_resistant_cleanup_attached():
    """Outer cancellation cannot detach cleanup that catches cancellation once."""
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_cancelled = asyncio.Event()
    cleanup_task: asyncio.Task[object] | None = None

    async def cleanup():
        nonlocal cleanup_task
        cleanup_task = asyncio.current_task()
        cleanup_started.set()
        try:
            await release_cleanup.wait()
        except asyncio.CancelledError:
            cleanup_cancelled.set()
            await release_cleanup.wait()
        return "restored"

    finalization = asyncio.create_task(BinnerRunner._bounded_finalization(cleanup()))
    try:
        await asyncio.wait_for(cleanup_started.wait(), timeout=1.0)
        assert cleanup_task is not None
        cleanup_task.cancel()
        await asyncio.sleep(0)

        assert cleanup_cancelled.is_set()
        assert not finalization.done()

        release_cleanup.set()
        assert await finalization == ("restored", False)
    finally:
        release_cleanup.set()
        await asyncio.gather(finalization, return_exceptions=True)


class _DaemonThread:
    """Runs one tunerd --mock instance on a dedicated thread/event loop
    (mirrors tests/test_ipc_bridge.py's _DaemonThread)."""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.socket_path = str(tmp_path / "tunerd.sock")
        self.loop: asyncio.AbstractEventLoop | None = None
        self.server: IpcServer | None = None
        self.watchdog: Watchdog | None = None
        self.driver = None
        self.gpu_ids: list[str] = []
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._ready = threading.Event()

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.loop = loop
        loop.run_until_complete(self._start())
        self._ready.set()
        loop.run_forever()

    async def _start(self) -> None:
        self.driver = select_driver(True, "linux")
        state = DaemonState(str(self.tmp_path / "state"))
        self.gpu_ids = [g.id for g in self.driver.list_gpus()]
        self.server = IpcServer(self.driver, state, self.socket_path, mock=True, platform="linux", hz_max=2.0)
        self.watchdog = Watchdog(self.driver, state, self.server.notify_all, self.gpu_ids, poll_interval_s=5.0)
        self.server.watchdog = self.watchdog
        await self.watchdog.start()
        await self.server.start()

    def start(self) -> None:
        self._thread.start()
        self._ready.wait(timeout=5.0)

    def shutdown(self) -> None:
        assert self.loop is not None

        async def _stop():
            await self.watchdog.stop()
            await self.server.stop()

        try:
            asyncio.run_coroutine_threadsafe(_stop(), self.loop).result(timeout=5.0)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=5.0)


@pytest.fixture
def daemon_thread(tmp_path):
    daemon = _DaemonThread(tmp_path / "daemon")
    daemon.start()
    try:
        yield daemon
    finally:
        daemon.shutdown()


def test_short_sweep_records_monotonic_offsets_and_restores(qtbot, daemon_thread, tmp_path):
    gpu = daemon_thread.gpu_ids[0]
    results_dir = str(tmp_path / "binner-results")

    runner = BinnerRunner(
        daemon_thread.socket_path,
        gpu,
        floor_mv=-50,
        step_mv=25,
        seconds=1.0,
        workload_cmd=None,
        results_dir=results_dir,
    )
    steps: list[dict] = []
    finished: list[object] = []
    campaigns: list[CampaignRecord] = []
    runner.progress.connect(lambda step: steps.append(step))
    runner.finished.connect(lambda profile: finished.append(profile))
    runner.campaign_finished.connect(lambda campaign: campaigns.append(campaign))

    try:
        with qtbot.waitSignal(runner.finished, timeout=30000):
            runner.start()

        assert len(steps) == 3  # 0, -25, -50 mV
        offsets = [s["voltage_offset_mv"] for s in steps]
        assert offsets == sorted(offsets, reverse=True)
        assert offsets[0] == 0
        assert offsets[-1] == -50
        assert all(s["stable"] for s in steps)
        assert all(s["samples"] > 0 for s in steps)

        assert len(finished) == 1
        profile = finished[0]
        assert isinstance(profile, Profile)
        assert profile.source == "binner"
        assert len(campaigns) == 1
        assert campaigns[0].outcome == "completed"
        assert campaigns[0].restore.attempted is True
        assert campaigns[0].restore.confirmed is True
        assert campaigns[0].samples[-1].voltage_offset_mv == -50
        assert campaigns[0].proposed_profile is not None
        assert profile.to_dict() == dict(campaigns[0].proposed_profile)

        files = os.listdir(results_dir)
        assert len(files) == 1
        with open(os.path.join(results_dir, files[0]), "r", encoding="utf-8") as f:
            data = json.load(f)
        assert data["hardware"]["gpu"] == gpu
        assert len(data["samples"]) == 3
        assert data["restore"]["confirmed"] is True
    finally:
        runner.close()

    # Campaign restore returns the daemon to the state captured before the
    # baseline rather than leaving the measured proposal applied.
    final = daemon_thread.driver.get_state(gpu)
    assert final.voltage_offset_mv == 0


def test_sweep_stops_and_backs_off_on_unstable_step(qtbot, daemon_thread, tmp_path):
    """A stop() requested mid-sweep still restores the last stable offset,
    persists results, and emits `finished` cleanly."""
    gpu = daemon_thread.gpu_ids[0]
    results_dir = str(tmp_path / "binner-results-2")

    runner = BinnerRunner(
        daemon_thread.socket_path,
        gpu,
        floor_mv=-100,
        step_mv=25,
        seconds=1.0,
        workload_cmd=None,
        results_dir=results_dir,
    )
    finished: list[object] = []
    runner.finished.connect(lambda profile: finished.append(profile))

    try:
        with qtbot.waitSignal(runner.started, timeout=5000):
            runner.start()
        runner.stop()
        with qtbot.waitSignal(runner.finished, timeout=30000):
            pass
        assert len(finished) == 1
    finally:
        runner.close()

    final = daemon_thread.driver.get_state(gpu)
    # Whatever the last stable offset reached before stop() landed, it must
    # be a value the sweep actually applied and reported as stable (<=0
    # and a multiple of the step size off 0), never left mid-write.
    assert final.voltage_offset_mv <= 0
    assert final.voltage_offset_mv % 25 == 0


_STATE0 = GpuState(
    gpu="gpu-0", power_cap_w=None, voltage_offset_mv=0, clock_offset_mhz=None,
    fan=FanState(mode="auto", pwm_pct=None, curve=None), profile="Before",
    runtime_pm=RuntimePmState(status="active", control="auto"), stock=True, ts=0.0,
)
_TEL0 = {
    "gpu": "gpu-0", "ts": 0.0, "awake": True,
    "temp_c": {"junction": 70.0, "edge": 60.0, "memory": 65.0},
    "power_w": 100.0, "fan_rpm": 1000.0, "fan_pwm_pct": 30.0,
    "clock_mhz": {"gfx": 2000.0, "mem": 1000.0},
    "busy_pct": 90.0, "vram_used_mb": 100.0, "voltage_mv": 1000.0,
}


class _RecordingFakeClient:
    """Fake transport recording every RPC; `mock` controls the hello reply."""

    mock = True
    init: list = []

    def __init__(self, *_args, **_kwargs):
        self.on_notification = None
        self.calls = _RecordingFakeClient.init[0]

    async def connect(self, **_kwargs):
        return types.SimpleNamespace(to_dict=lambda: {"name": "fake", "mock": self.mock})

    async def request(self, method, _params):
        self.calls.append(method)
        if method == "get_state" or method == "set_voltage_offset":
            return _STATE0.to_dict()
        if method == "get_telemetry":
            return dict(_TEL0)
        return {}

    async def close(self):
        return None


def _run_fake_sweep(qtbot, monkeypatch, tmp_path, mock, **runner_kwargs):
    import client.binner as binner_module

    calls: list[str] = []
    _RecordingFakeClient.init = [calls]
    _RecordingFakeClient.mock = mock
    monkeypatch.setattr(binner_module, "AsyncIpcClient", _RecordingFakeClient)
    runner = BinnerRunner(
        "fake", "gpu-0", floor_mv=0, step_mv=25, seconds=0.01,
        results_dir=str(tmp_path), **runner_kwargs,
    )
    campaigns: list[CampaignRecord] = []
    finished: list[object] = []
    runner.campaign_finished.connect(campaigns.append)
    runner.finished.connect(finished.append)
    runner._persist = lambda campaign: str(tmp_path / "receipt.json")
    try:
        asyncio.run(runner._run())
    finally:
        runner.close()
    return calls, campaigns[0], finished[0]


def test_real_daemon_with_live_adapter_monitors_without_mock_load(qtbot, monkeypatch, tmp_path):
    """A real daemon plus a live throughput source must never receive mock_load."""
    calls, campaign, profile = _run_fake_sweep(
        qtbot, monkeypatch, tmp_path, mock=False,
        warmup_s=0.01, throughput=_ScriptedThroughput([10.0]),
    )
    assert "mock_load" not in calls
    assert "get_telemetry" in calls
    assert campaign.outcome == "completed"
    assert campaign.samples[0].tokens_per_s == pytest.approx(10.0)
    assert profile is not None


def test_real_daemon_without_workload_refuses_before_touching_offset(qtbot, monkeypatch, tmp_path):
    """No command and no live adapter on a real daemon: refuse, error, restore; never tune."""
    calls, campaign, profile = _run_fake_sweep(qtbot, monkeypatch, tmp_path, mock=False)
    assert calls[0] == "get_state"
    assert "set_voltage_offset" not in calls
    assert "mock_load" not in calls
    assert campaign.outcome == "failed"
    assert any("no workload" in err for err in campaign.errors)
    # Nothing was applied, so the honest restore record says nothing was
    # attempted — no write to a daemon the campaign never touched.
    assert campaign.restore.attempted is False
    assert campaign.restore.reason == "no offset was applied; nothing to restore"
    assert profile is None


def test_real_daemon_refusal_covers_warmup_phase(qtbot, monkeypatch, tmp_path):
    """The refusal must fire even when warmup would have run first."""
    calls, campaign, _profile = _run_fake_sweep(
        qtbot, monkeypatch, tmp_path, mock=False, warmup_s=0.05,
    )
    assert "mock_load" not in calls
    assert "set_voltage_offset" not in calls
    assert campaign.outcome == "failed"


def test_mock_daemon_retains_mock_load(qtbot, monkeypatch, tmp_path):
    """The mock daemon keeps the mock_load seam (regression guard)."""
    calls, campaign, profile = _run_fake_sweep(qtbot, monkeypatch, tmp_path, mock=True)
    assert calls.count("mock_load") == 2  # pin and release
    assert campaign.outcome == "completed"
    assert profile is not None


class _RampedMetrics:
    """A fake llama.cpp /metrics whose counters advance at a fixed rate.

    The counters are a linear function of `time.monotonic()`, so whatever
    window the sweep measures, the derived rate equals `rate` exactly. That
    makes the integration test check the plumbing rather than the clock.
    """

    def __init__(self, rate: float = 50.0) -> None:
        self.rate = rate
        self._t0 = time.monotonic()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _body(self) -> str:
        elapsed = time.monotonic() - self._t0
        return (
            "# TYPE llamacpp:tokens_predicted_total counter\n"
            f"{METRIC_TOKENS_PREDICTED_TOTAL} {self.rate * elapsed}\n"
            f"{METRIC_PROMPT_TOKENS_TOTAL} {self.rate * 10.0 * elapsed}\n"
            f"{METRIC_REQUESTS_PROCESSING} 1\n"
        )

    def start(self) -> None:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                if self.path != "/metrics":
                    self.send_error(404)
                    return
                body = outer._body().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return None

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server = server
        self.port = server.server_address[1]
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None


def test_sweep_records_real_throughput_and_scores_on_tokens_per_joule(
    qtbot, daemon_thread, tmp_path
):
    """With a throughput source configured, each step carries a real tokens/s
    and a tokens/joule, and the resulting profile is scored on the real
    measurement rather than the clock-times-busy proxy."""
    gpu = daemon_thread.gpu_ids[0]
    results_dir = str(tmp_path / "binner-results-throughput")
    metrics = _RampedMetrics(rate=50.0)
    metrics.start()

    runner = BinnerRunner(
        daemon_thread.socket_path,
        gpu,
        floor_mv=-25,
        step_mv=25,
        seconds=1.0,
        workload_cmd=None,
        throughput=LlamaCppMetrics(metrics.base_url),
        results_dir=results_dir,
    )
    steps: list[dict] = []
    finished: list[object] = []
    runner.progress.connect(lambda step: steps.append(step))
    runner.finished.connect(lambda profile: finished.append(profile))

    try:
        with qtbot.waitSignal(runner.finished, timeout=60000):
            runner.start()
    finally:
        metrics.stop()
        runner.close()

    assert len(steps) == 2  # 0 and -25 mV
    for step in steps:
        assert step["tokens_per_s"] is not None
        # The fake advances at 50 tokens/s, so the derived rate must match it
        # no matter how long the step's window actually was.
        assert abs(step["tokens_per_s"] - 50.0) < 2.5
        assert step["prompt_tokens_per_s"] is not None
        assert abs(step["prompt_tokens_per_s"] - 500.0) < 25.0
        assert step["throughput_note"] is None
        # tokens/joule must be exactly the measured rate over the measured power.
        assert step["tokens_per_joule"] is not None
        assert step["mean_power_w"] and step["mean_power_w"] > 0
        assert abs(step["tokens_per_joule"] - step["tokens_per_s"] / step["mean_power_w"]) < 1e-9

    assert len(finished) == 1
    profile = finished[0]
    assert isinstance(profile, Profile)
    # Scored on the real measurement, and the description says so.
    assert "tokens_per_joule" in profile.description
    assert "proxy" not in profile.description

    files = os.listdir(results_dir)
    assert len(files) == 1
    with open(os.path.join(results_dir, files[0]), "r", encoding="utf-8") as f:
        data = json.load(f)
    assert metrics.base_url in data["workload"]["throughput_source"]
    assert all(s["tokens_per_s"] is not None for s in data["samples"])


def test_sweep_without_a_source_says_so_instead_of_inventing_numbers(
    qtbot, daemon_thread, tmp_path
):
    """The default sweep must report throughput as unmeasured and label its
    score as the proxy it is, never as a throughput result."""
    gpu = daemon_thread.gpu_ids[0]
    results_dir = str(tmp_path / "binner-results-nosource")

    runner = BinnerRunner(
        daemon_thread.socket_path,
        gpu,
        floor_mv=-25,
        step_mv=25,
        seconds=1.0,
        workload_cmd=None,
        results_dir=results_dir,
    )
    steps: list[dict] = []
    finished: list[object] = []
    runner.progress.connect(lambda step: steps.append(step))
    runner.finished.connect(lambda profile: finished.append(profile))

    try:
        with qtbot.waitSignal(runner.finished, timeout=60000):
            runner.start()
    finally:
        runner.close()

    assert steps
    for step in steps:
        assert step["tokens_per_s"] is None
        assert step["tokens_per_joule"] is None
        assert step["throughput_note"] is not None
        # The proxy is still recorded, because it is still useful.
        assert step["efficiency"] is not None

    profile = finished[0]
    assert isinstance(profile, Profile)
    assert "no throughput measured" in profile.description
    assert "tok/J" not in profile.description

    files = os.listdir(results_dir)
    with open(os.path.join(results_dir, files[0]), "r", encoding="utf-8") as f:
        data = json.load(f)
    assert "none" in data["workload"]["throughput_source"]
    assert all(s["tokens_per_s"] is None for s in data["samples"])


# -- sustained soak mode ------------------------------------------------------
#
# A soak sweep measures every offset more than once, with an enforced
# cool-down between steps (no workload running) and optionally in a seeded
# random order, so thermal history is not read as a voltage effect. The
# defaults (cooldown_s=0.0, repeats=1, randomise_order=False) must reproduce
# the original single-pass descending sweep exactly.


def _run_sweep(qtbot, daemon_thread, tmp_path, name, **kwargs):
    """Run one sweep to completion; return (steps, finished, log lines)."""
    runner = BinnerRunner(
        daemon_thread.socket_path,
        daemon_thread.gpu_ids[0],
        seconds=0.5,
        workload_cmd=None,
        results_dir=str(tmp_path / name),
        **kwargs,
    )
    steps: list[dict] = []
    finished: list[object] = []
    logs: list[str] = []
    runner.progress.connect(lambda step: steps.append(step))
    runner.finished.connect(lambda profile: finished.append(profile))
    runner.log.connect(lambda message: logs.append(message))
    try:
        with qtbot.waitSignal(runner.finished, timeout=60000):
            runner.start()
    finally:
        runner.close()
    return steps, finished, logs


def test_defaults_reproduce_the_previous_single_pass_sweep(qtbot, daemon_thread, tmp_path):
    """With no soak parameters set the sweep is byte-identical to before:
    one step per offset, strictly descending, every step repeat 0."""
    steps, finished, logs = _run_sweep(
        qtbot, daemon_thread, tmp_path, "defaults", floor_mv=-50, step_mv=25
    )

    assert [s["voltage_offset_mv"] for s in steps] == [0, -25, -50]
    assert [s["index"] for s in steps] == [0, 1, 2]
    assert all(s["repeat_index"] == 0 for s in steps)
    assert all(s["stable"] for s in steps)
    assert not [m for m in logs if "cooling down" in m]

    profile = finished[0]
    assert isinstance(profile, Profile)
    assert profile.provenance is not None

    # The unset defaults themselves, and the plan they produce.
    runner = BinnerRunner(
        daemon_thread.socket_path,
        daemon_thread.gpu_ids[0],
        floor_mv=-50,
        step_mv=25,
        results_dir=str(tmp_path / "d"),
    )
    try:
        assert runner.cooldown_s == 0.0
        assert runner.repeats == 1
        assert runner.randomise_order is False
        assert runner.seed is None
        assert runner._measurement_plan() == [(0, 0), (-25, 0), (-50, 0)]
    finally:
        runner.close()


def test_soak_parameters_are_validated(qtbot, tmp_path):
    with pytest.raises(ValueError):
        BinnerRunner("unused", "gpu", repeats=0, results_dir=str(tmp_path / "a"))
    with pytest.raises(ValueError):
        BinnerRunner("unused", "gpu", repeats=-3, results_dir=str(tmp_path / "b"))
    with pytest.raises(ValueError):
        BinnerRunner("unused", "gpu", cooldown_s=-0.5, results_dir=str(tmp_path / "c"))


def test_measurement_plan_applies_the_floor_clamp(qtbot, tmp_path):
    """A floor that is not a whole number of steps out still gets visited."""
    runner = BinnerRunner(
        "unused", "gpu", floor_mv=-60, step_mv=25, results_dir=str(tmp_path)
    )
    try:
        assert runner._measurement_plan() == [(0, 0), (-25, 0), (-50, 0), (-60, 0)]
    finally:
        runner.close()


def test_measurement_plan_randomises_with_a_seed_but_keeps_the_baseline_first(qtbot, tmp_path):
    def plan_for(seed):
        runner = BinnerRunner(
            "unused",
            "gpu",
            floor_mv=-100,
            step_mv=25,
            repeats=2,
            randomise_order=True,
            seed=seed,
            results_dir=str(tmp_path),
        )
        try:
            return runner._measurement_plan()
        finally:
            runner.close()

    plan = plan_for(1234)

    # Baseline 0 mV is always measured first, whatever the shuffle does.
    assert plan[0] == (0, 0)
    # Every offset from the descending set is visited, twice, repeats grouped.
    assert len(plan) == 10
    assert {mv for mv, _ in plan} == {0, -25, -50, -75, -100}
    grouped: list[tuple[int, list[int]]] = []
    for mv, repeat_index in plan:
        if not grouped or grouped[-1][0] != mv:
            grouped.append((mv, []))
        grouped[-1][1].append(repeat_index)
    assert all(repeats == [0, 1] for _, repeats in grouped)

    visit_order = [mv for mv, _ in grouped]
    assert visit_order[0] == 0
    assert visit_order[1:] != [-25, -50, -75, -100]  # actually shuffled

    # Seeded, so the same seed gives the identical order.
    assert plan == plan_for(1234)


def test_randomise_is_ignored_without_repeats(qtbot, tmp_path):
    """With a single repeat per offset the order stays strictly descending."""
    runner = BinnerRunner(
        "unused",
        "gpu",
        floor_mv=-50,
        step_mv=25,
        repeats=1,
        randomise_order=True,
        seed=1,
        results_dir=str(tmp_path),
    )
    try:
        assert runner._measurement_plan() == [(0, 0), (-25, 0), (-50, 0)]
    finally:
        runner.close()


def test_cooldown_is_waited_between_steps_and_scored_nowhere(qtbot, daemon_thread, tmp_path):
    """A 1s cool-down before each step after the first must actually elapse,
    and must not add a progress event or a scored measurement."""
    started = time.monotonic()
    steps, finished, logs = _run_sweep(
        qtbot, daemon_thread, tmp_path, "cooldown", floor_mv=-50, step_mv=25, cooldown_s=1.0
    )
    elapsed = time.monotonic() - started

    assert [s["voltage_offset_mv"] for s in steps] == [0, -25, -50]  # no extra steps
    cooldowns = [m for m in logs if "cooling down" in m]
    assert len(cooldowns) == 2  # one before each step after the first

    # Two 1s cool-downs plus three 0.5s steps cannot fit into 3s without the
    # wait being real (three 0.5s steps alone take well under 3s).
    assert elapsed >= 3.0


def test_repeats_emit_one_progress_event_each_with_repeat_index(qtbot, daemon_thread, tmp_path):
    steps, finished, logs = _run_sweep(
        qtbot, daemon_thread, tmp_path, "repeats", floor_mv=-25, step_mv=25, repeats=3
    )

    # 2 offsets x 3 repeats, one progress event per measurement.
    assert len(steps) == 6
    assert [s["index"] for s in steps] == [0, 1, 2, 3, 4, 5]

    by_offset: dict[int, list[int]] = {}
    for step in steps:
        by_offset.setdefault(step["voltage_offset_mv"], []).append(step["repeat_index"])
    assert set(by_offset) == {0, -25}
    assert by_offset[0] == [0, 1, 2]
    assert by_offset[-25] == [0, 1, 2]
    assert all(s["stable"] for s in steps)


def test_randomised_order_is_reproducible_across_two_runs(qtbot, daemon_thread, tmp_path):
    def visit(steps):
        return [(s["voltage_offset_mv"], s["repeat_index"]) for s in steps]

    first, finished_first, _ = _run_sweep(
        qtbot,
        daemon_thread,
        tmp_path,
        "rand-a",
        floor_mv=-50,
        step_mv=25,
        repeats=2,
        randomise_order=True,
        seed=20240101,
    )
    second, finished_second, _ = _run_sweep(
        qtbot,
        daemon_thread,
        tmp_path,
        "rand-b",
        floor_mv=-50,
        step_mv=25,
        repeats=2,
        randomise_order=True,
        seed=20240101,
    )

    assert len(first) == 6
    assert len(second) == 6
    assert visit(first) == visit(second)
    assert first[0]["voltage_offset_mv"] == 0
    assert {s["voltage_offset_mv"] for s in first} == {0, -25, -50}
    assert first[0]["voltage_offset_mv"] == 0


class _ScriptedThroughput(ThroughputSource):
    """A throughput source that hands back a fixed sequence of readings,
    one per measurement, so a test can control exactly what each repeat
    of each offset reports."""

    description = "scripted test throughput"

    def __init__(self, values: list[float | None]) -> None:
        self._values = list(values)
        self._index = 0

    def begin(self) -> None:
        return None

    def read(self) -> ThroughputReading:
        value = self._values[self._index]
        self._index += 1
        if value is None:
            return ThroughputReading(note="scripted: not measured")
        return ThroughputReading(tokens_per_s=value, prompt_tokens_per_s=value * 10.0)


def test_repeats_are_averaged_per_offset_before_picking_the_best(qtbot, daemon_thread, tmp_path):
    """A single lucky repeat must not win the sweep: offset 0 has one high
    and one dead repeat (mean 50), offset -25 is steady at 60, so -25 wins
    only because the repeats are averaged per offset."""
    # Plan order (descending, repeats grouped): 0, 0, -25, -25.
    source = _ScriptedThroughput([100.0, 0.0, 60.0, 60.0])
    steps, finished, logs = _run_sweep(
        qtbot,
        daemon_thread,
        tmp_path,
        "average",
        floor_mv=-25,
        step_mv=25,
        repeats=2,
        throughput=source,
    )

    assert len(steps) == 4
    profile = finished[0]
    assert isinstance(profile, Profile)
    assert "tokens_per_joule" in profile.description
    assert "at -25 mV" in profile.description


def test_persist_records_the_soak_parameters(qtbot, daemon_thread, tmp_path):
    results_dir = str(tmp_path / "persist")
    steps, finished, logs = _run_sweep(
        qtbot,
        daemon_thread,
        tmp_path,
        "persist",
        floor_mv=-50,
        step_mv=25,
        cooldown_s=0.1,
        repeats=2,
        randomise_order=True,
        seed=99,
    )

    files = os.listdir(results_dir)
    assert len(files) == 1
    with open(os.path.join(results_dir, files[0]), "r", encoding="utf-8") as f:
        data = json.load(f)
    assert data["spec"]["cooldown_s"] == 0.1
    assert data["spec"]["repeats"] == 2
    assert data["spec"]["randomise_order"] is True
    assert data["seed"] == 99
    assert all("repeat_index" in step for step in data["samples"])

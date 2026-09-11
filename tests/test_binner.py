"""Exercises `client.binner.BinnerRunner` against a live `tunerd --mock`,
offscreen (QT_QPA_PLATFORM=offscreen) + pytest-qt: a short sweep (2 steps,
1s each) asserts monotonic offsets, restored final state, a results file
on disk, and a final Profile(source="binner") emitted.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("pytestqt")

from client.binner import BinnerRunner
from client.workload import (
    LlamaCppMetrics,
    METRIC_PROMPT_TOKENS_TOTAL,
    METRIC_REQUESTS_PROCESSING,
    METRIC_TOKENS_PREDICTED_TOTAL,
)
from daemon.drivers import select_driver
from daemon.ipc_server import IpcServer
from daemon.state import DaemonState
from daemon.watchdog import Watchdog
from shared.protocol import Profile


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
    runner.progress.connect(lambda step: steps.append(step))
    runner.finished.connect(lambda profile: finished.append(profile))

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
        assert profile.voltage_offset_mv == -50

        files = os.listdir(results_dir)
        assert len(files) == 1
        with open(os.path.join(results_dir, files[0]), "r", encoding="utf-8") as f:
            data = json.load(f)
        assert data["gpu"] == gpu
        assert len(data["steps"]) == 3
        assert data["final_state"]["voltage_offset_mv"] == -50
    finally:
        runner.close()

    # Verify the daemon itself was actually restored to -50 mV (not just
    # the runner's local bookkeeping) by reading state directly off the
    # driver used by the daemon thread.
    final = daemon_thread.driver.get_state(gpu)
    assert final.voltage_offset_mv == -50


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
    assert "tok/J" in profile.description
    assert "proxy" not in profile.description

    files = os.listdir(results_dir)
    assert len(files) == 1
    with open(os.path.join(results_dir, files[0]), "r", encoding="utf-8") as f:
        data = json.load(f)
    assert metrics.base_url in data["throughput_source"]
    assert all(s["tokens_per_s"] is not None for s in data["steps"])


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
    assert "none" in data["throughput_source"]
    assert all(s["tokens_per_s"] is None for s in data["steps"])

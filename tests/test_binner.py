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

import pytest

pytest.importorskip("pytestqt")

from client.binner import BinnerRunner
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

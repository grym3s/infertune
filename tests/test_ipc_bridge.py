"""Exercises IpcBridge(QObject) against a live `tunerd --mock`, offscreen
(QT_QPA_PLATFORM=offscreen) + pytest-qt: signals fire on the GUI thread via
qtbot.waitSignal, proving the asyncio loop running in the QThread never
blocks Qt event delivery.

The daemon under test runs on its own background thread with its own
asyncio event loop (started and stopped via `run_coroutine_threadsafe`),
because these tests are ordinary sync pytest-qt tests: nothing would drive
an asyncio event loop set up by an async fixture once the (sync) test body
starts running.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

pytest.importorskip("pytestqt")

from client.ipc_client import IpcBridge
from daemon.drivers import select_driver
from daemon.ipc_server import IpcServer
from daemon.state import DaemonState
from daemon.watchdog import Watchdog


class _DaemonThread:
    """Runs one tunerd --mock instance on a dedicated thread/event loop."""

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

    def stop_server(self) -> None:
        """Stop just the IPC server + watchdog (simulates a daemon crash),
        leaving the event loop thread alive to restart a new one later."""
        assert self.loop is not None

        async def _stop():
            await self.watchdog.stop()
            await self.server.stop()

        asyncio.run_coroutine_threadsafe(_stop(), self.loop).result(timeout=5.0)

    def shutdown(self) -> None:
        assert self.loop is not None
        try:
            self.stop_server()
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=5.0)


@pytest.fixture
def daemon_thread(tmp_path):
    daemon = _DaemonThread(tmp_path)
    daemon.start()
    try:
        yield daemon
    finally:
        daemon.shutdown()


def test_bridge_connects_and_emits_signal(qtbot, daemon_thread):
    bridge = IpcBridge(daemon_thread.socket_path)
    try:
        with qtbot.waitSignal(bridge.connected, timeout=5000) as blocker:
            bridge.start()
        info = blocker.args[0]
        assert info.name == "tunerd"
        assert info.mock is True
    finally:
        bridge.close()


def test_bridge_subscribe_receives_telemetry(qtbot, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    daemon_thread.driver.set_test_load_override(gpu, 60.0)

    bridge = IpcBridge(daemon_thread.socket_path)
    try:
        with qtbot.waitSignal(bridge.connected, timeout=5000):
            bridge.start()
        bridge.subscribe(gpu, 2.0)
        with qtbot.waitSignal(bridge.telemetry, timeout=5000) as blocker:
            pass
        sample = blocker.args[0]
        assert sample.gpu == gpu
    finally:
        bridge.close()


def test_bridge_call_delivers_result_on_gui_thread(qtbot, daemon_thread):
    main_thread = threading.current_thread()

    bridge = IpcBridge(daemon_thread.socket_path)
    try:
        with qtbot.waitSignal(bridge.connected, timeout=5000):
            bridge.start()

        results = []
        errors = []

        def on_result(result):
            results.append((result, threading.current_thread()))

        def on_error(message):
            errors.append(message)

        bridge.call("list_gpus", {}, on_result, on_error)

        def _got_result():
            assert results, f"no result yet; errors so far: {errors}"

        qtbot.waitUntil(_got_result, timeout=5000)
        result, callback_thread = results[0]
        assert callback_thread is main_thread
        assert len(result) == len(daemon_thread.gpu_ids)
    finally:
        bridge.close()


def test_bridge_call_error_path(qtbot, daemon_thread):
    bridge = IpcBridge(daemon_thread.socket_path)
    try:
        with qtbot.waitSignal(bridge.connected, timeout=5000):
            bridge.start()

        errors = []
        bridge.call("get_state", {"gpu": "does-not-exist"}, None, lambda msg: errors.append(msg))

        def _got_error():
            assert errors

        qtbot.waitUntil(_got_error, timeout=5000)
        assert errors
    finally:
        bridge.close()


def test_bridge_disconnected_signal_on_daemon_stop(qtbot, daemon_thread):
    bridge = IpcBridge(daemon_thread.socket_path)
    try:
        with qtbot.waitSignal(bridge.connected, timeout=5000):
            bridge.start()
        with qtbot.waitSignal(bridge.disconnected, timeout=5000):
            daemon_thread.stop_server()
    finally:
        bridge.close()

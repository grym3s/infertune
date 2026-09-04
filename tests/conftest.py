"""Shared pytest fixtures for GUI/IPC tests: a background `tunerd --mock`
daemon running on its own thread + asyncio event loop, offered as the
`daemon_thread` fixture.

Extracted from tests/test_ipc_bridge.py's local helper so the new W6 GUI
tests (test_gui_shell.py, test_telemetry_hud.py, test_oc_sliders.py) don't
duplicate it. test_ipc_bridge.py keeps its own module-local copy (Python
fixture resolution prefers the closest definition, so both coexist without
conflict).
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from daemon.drivers import select_driver
from daemon.ipc_server import IpcServer
from daemon.state import DaemonState
from daemon.watchdog import Watchdog


class DaemonThread:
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
    daemon = DaemonThread(tmp_path)
    daemon.start()
    try:
        yield daemon
    finally:
        daemon.shutdown()


def pytest_collection_modifyitems(config, items):
    """Run tests/test_full_app.py last.

    That module drives a full `client.app.main()` -> `QApplication.exec()`
    cycle end to end (offscreen), which is the only place in the suite
    that tears down a *complete* GUI (window + IpcBridge + every page
    widget) while the shared pytest-qt `QApplication` singleton stays
    alive for later tests. Running it last means any residual Qt-object
    lifetime quirks from that full teardown can never bleed into an
    earlier, unrelated test's fixtures.
    """
    full_app_items = [item for item in items if "test_full_app" in item.nodeid]
    if not full_app_items:
        return
    other_items = [item for item in items if item not in full_app_items]
    items[:] = other_items + full_app_items

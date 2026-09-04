"""Exercises ProfileManager against a live `tunerd --mock`, offscreen
(QT_QPA_PLATFORM=offscreen) + pytest-qt: save/apply/delete round-trip
through the daemon, and import/export via JSON files.
"""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

pytest.importorskip("pytestqt")

from client.ipc_client import IpcBridge
from client.ui.widgets.profile_manager import ProfileManager
from daemon.drivers import select_driver
from daemon.ipc_server import IpcServer
from daemon.state import DaemonState
from daemon.watchdog import Watchdog
from shared.protocol import FanState, Profile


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
    daemon = _DaemonThread(tmp_path)
    daemon.start()
    try:
        yield daemon
    finally:
        daemon.shutdown()


@pytest.fixture
def connected_bridge(qtbot, daemon_thread):
    bridge = IpcBridge(daemon_thread.socket_path)
    with qtbot.waitSignal(bridge.connected, timeout=5000):
        bridge.start()
    yield bridge
    bridge.close()


def _wait_profiles_loaded(qtbot, manager: ProfileManager) -> None:
    def _loaded():
        assert manager.table.rowCount() > 0

    qtbot.waitUntil(_loaded, timeout=5000)


def test_manager_loads_builtin_profiles(qtbot, connected_bridge, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    manager = ProfileManager(connected_bridge, gpu)
    qtbot.addWidget(manager)
    manager.refresh()
    _wait_profiles_loaded(qtbot, manager)

    names = {manager._profiles[i]["name"] for i in range(manager.table.rowCount())}
    assert {"Stock", "Efficiency", "Balanced", "Performance"}.issubset(names)


def test_apply_profile_reads_back_state(qtbot, connected_bridge, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    manager = ProfileManager(connected_bridge, gpu)
    qtbot.addWidget(manager)
    manager.refresh()
    _wait_profiles_loaded(qtbot, manager)

    eff_row = next(i for i in range(manager.table.rowCount()) if manager._profiles[i]["name"] == "Efficiency")
    manager.table.selectRow(eff_row)

    with qtbot.waitSignal(manager.applied, timeout=5000) as blocker:
        manager._on_apply_clicked()

    state = blocker.args[0]
    assert state.voltage_offset_mv == -100
    assert state.profile == "Efficiency"


def test_save_apply_delete_round_trip(qtbot, connected_bridge, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    manager = ProfileManager(connected_bridge, gpu)
    qtbot.addWidget(manager)
    manager.refresh()
    _wait_profiles_loaded(qtbot, manager)

    profile = Profile(
        name="Round Trip Profile",
        description="test save/apply/delete",
        power_cap_w=None,
        voltage_offset_mv=-42,
        clock_offset_mhz=0,
        fan=FanState(mode="manual", pwm_pct=55, curve=None),
        created="2026-01-01T00:00:00+00:00",
        source="user",
    )

    saved = {}

    def _capture_save(result):
        saved.update(result)

    with qtbot.waitSignal(manager.profiles_changed, timeout=5000):
        manager.accept_profile(profile)

    names = [manager._profiles[i]["name"] for i in range(manager.table.rowCount())]
    assert "Round Trip Profile" in names

    row = next(i for i in range(manager.table.rowCount()) if manager._profiles[i]["name"] == "Round Trip Profile")
    manager.table.selectRow(row)
    with qtbot.waitSignal(manager.applied, timeout=5000) as blocker:
        manager._on_apply_clicked()
    state = blocker.args[0]
    assert state.voltage_offset_mv == -42
    assert state.fan.mode == "manual"
    assert state.fan.pwm_pct == 55

    with qtbot.waitSignal(manager.profiles_changed, timeout=5000):
        manager.delete_profile("Round Trip Profile")

    names_after = [manager._profiles[i]["name"] for i in range(manager.table.rowCount())]
    assert "Round Trip Profile" not in names_after


def test_import_export_round_trip(qtbot, connected_bridge, daemon_thread, tmp_path):
    gpu = daemon_thread.gpu_ids[0]
    manager = ProfileManager(connected_bridge, gpu)
    qtbot.addWidget(manager)
    manager.refresh()
    _wait_profiles_loaded(qtbot, manager)

    balanced_row = next(i for i in range(manager.table.rowCount()) if manager._profiles[i]["name"] == "Balanced")
    export_path = str(tmp_path / "balanced.json")
    manager.export_profile_to_path(manager._profiles[balanced_row], export_path)

    with open(export_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    assert data["name"] == "Balanced"
    data["name"] = "Imported Balanced"
    with open(export_path, "w", encoding="utf-8") as f:
        json.dump(data, f)

    with qtbot.waitSignal(manager.profiles_changed, timeout=5000):
        manager.import_profile_from_path(export_path)

    names = [manager._profiles[i]["name"] for i in range(manager.table.rowCount())]
    assert "Imported Balanced" in names


def test_auto_switch_rules_round_trip(qtbot, connected_bridge, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    manager = ProfileManager(connected_bridge, gpu)
    qtbot.addWidget(manager)
    manager.refresh()
    _wait_profiles_loaded(qtbot, manager)

    manager.load_auto_switch_rules(
        [{"process": "game.exe", "profile": "Performance", "enabled": True}]
    )
    assert manager.rules_table.rowCount() == 1

    results = []
    manager.bridge = connected_bridge
    manager._on_save_rules_clicked()

    def _saved():
        assert manager._auto_switch_rules

    qtbot.waitUntil(_saved, timeout=5000)
    assert manager._auto_switch_rules[0]["process"] == "game.exe"
    assert manager._auto_switch_rules[0]["profile"] == "Performance"
    assert manager._auto_switch_rules[0]["enabled"] is True


def test_delete_builtin_profile_is_refused(qtbot, connected_bridge, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    manager = ProfileManager(connected_bridge, gpu)
    qtbot.addWidget(manager)
    manager.refresh()
    _wait_profiles_loaded(qtbot, manager)

    stock_row = next(i for i in range(manager.table.rowCount()) if manager._profiles[i]["name"] == "Stock")
    manager.table.selectRow(stock_row)
    manager._on_delete_clicked()
    assert "cannot delete the builtin profile" in manager.status_label.text()


def test_no_refresh_before_bridge_connects(qtbot):
    """Constructing the widget before the bridge is connected must not
    call `refresh()` (that call belongs to `MainWindow._select_gpu` once
    the bridge is actually connected) and must leave the status label
    empty rather than showing a stale/premature connection error."""
    bridge = IpcBridge("/nonexistent/tunerd.sock")
    try:
        manager = ProfileManager(bridge, "gpu0")
        qtbot.addWidget(manager)

        assert manager.status_label.text() == ""
        assert manager.table.rowCount() == 0
    finally:
        bridge.close()


def test_successful_load_clears_stale_error_label(qtbot, connected_bridge, daemon_thread):
    """A prior error shown on the status label (e.g. from a failed call
    before the bridge connected) must be cleared once `list_profiles`
    succeeds, not left stuck reading 'error: ...'."""
    gpu = daemon_thread.gpu_ids[0]
    manager = ProfileManager(connected_bridge, gpu)
    qtbot.addWidget(manager)

    manager._on_error("not connected")
    assert manager.status_label.text() == "error: not connected"

    manager.refresh()
    _wait_profiles_loaded(qtbot, manager)

    assert manager.status_label.text() == ""

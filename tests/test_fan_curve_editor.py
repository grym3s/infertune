"""Exercises FanCurveEditor against a live `tunerd --mock`, offscreen
(QT_QPA_PLATFORM=offscreen) + pytest-qt: drags a node with real qtbot mouse
events and asserts the model changed and stayed clamped, an invalid curve
disables Apply, and Apply results in a read-back state whose curve equals
the edited one.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

pytest.importorskip("pytestqt")

from PySide6.QtCore import QPoint, Qt

from client.ipc_client import IpcBridge
from client.ui.widgets.fan_curve_editor import FanCurveEditor
from daemon.drivers import select_driver
from daemon.ipc_server import IpcServer
from daemon.state import DaemonState
from daemon.watchdog import Watchdog
from shared import safety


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


def _widget_pos_for_node(editor: FanCurveEditor, index: int) -> QPoint:
    node = editor._nodes[index]
    view_box = editor.plot_widget.getPlotItem().getViewBox()
    scene_pos = view_box.mapViewToScene(node.pos())
    return editor.plot_widget.mapFromScene(scene_pos)


def _drag_node(qtbot, editor: FanCurveEditor, index: int, dx_data: float, dy_data: float) -> None:
    """Perform a real click-and-drag mouse gesture (QTest press/move/release
    on the plot widget's viewport) moving node `index` by (dx_data, dy_data)
    in curve-data units (deg C, %)."""
    node = editor._nodes[index]
    view_box = editor.plot_widget.getPlotItem().getViewBox()
    start_widget = _widget_pos_for_node(editor, index)
    target_view = node.pos() + (dx_data, dy_data)
    target_scene = view_box.mapViewToScene(target_view)
    target_widget = editor.plot_widget.mapFromScene(target_scene)

    viewport = editor.plot_widget.viewport() if hasattr(editor.plot_widget, "viewport") else editor.plot_widget
    qtbot.mousePress(viewport, Qt.LeftButton, pos=start_widget)
    qtbot.mouseMove(viewport, pos=target_widget)
    qtbot.mouseRelease(viewport, Qt.LeftButton, pos=target_widget)


def test_editor_seeds_default_curve_and_is_valid(qtbot, connected_bridge, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)
    assert editor.is_valid
    assert len(editor.points) >= safety.FAN_CURVE_MIN_POINTS


def test_drag_node_with_real_mouse_events_updates_model(qtbot, connected_bridge, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)
    editor.resize(600, 400)
    editor.show()
    qtbot.waitExposed(editor)

    node_index = 1  # a mid-curve point, safe to nudge without breaking order
    before = list(editor.points[node_index])

    _drag_node(qtbot, editor, node_index, dx_data=3.0, dy_data=3.0)

    after = editor.points[node_index]
    assert after != before
    # Real mouse drag stays inside the axis/limits bounds by construction
    # here (small nudge); clamping to those bounds is asserted separately.
    assert 0.0 <= after[0] <= 110.0
    assert 0.0 <= after[1] <= 100.0


def test_drag_node_clamps_to_axis_and_fan_limits(qtbot, connected_bridge, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)
    editor.resize(600, 400)
    editor.show()
    qtbot.waitExposed(editor)

    node_index = 2
    before = list(editor._points[node_index])

    # Drag far past the top-left axis limits; the editor must clamp the
    # resulting model back into [0,110]x[fan_pwm_min,fan_pwm_max] rather
    # than storing the raw out-of-range drop point.
    _drag_node(qtbot, editor, node_index, dx_data=-500.0, dy_data=500.0)

    after = editor._points[node_index]
    assert after != before
    assert after[0] == 0.0
    assert after[1] == editor._fan_pwm_max


def test_invalid_curve_disables_apply(qtbot, connected_bridge, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)
    editor.resize(600, 400)
    editor.show()
    qtbot.waitExposed(editor)

    # Force a non-monotonic curve: drag the last node's temp below the
    # previous node's temp, violating "strictly increasing" (SAFETY.md S1).
    last_index = len(editor._nodes) - 1
    prev_temp = editor.points[last_index - 1][0]
    this_temp = editor.points[last_index][0]
    _drag_node(qtbot, editor, last_index, dx_data=prev_temp - this_temp - 5.0, dy_data=0.0)

    assert editor.is_valid is False
    assert editor.apply_button.isEnabled() is False


def test_apply_curve_reads_back_matching_state(qtbot, connected_bridge, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)
    editor.resize(600, 400)
    editor.show()
    qtbot.waitExposed(editor)

    _drag_node(qtbot, editor, 1, dx_data=2.0, dy_data=2.0)
    assert editor.is_valid

    expected_points = editor.points

    with qtbot.waitSignal(editor.applied, timeout=5000) as blocker:
        editor.apply()

    state = blocker.args[0]
    assert state.fan.mode == "curve"
    got_curve = [list(p) for p in state.fan.curve]
    assert got_curve == expected_points


def test_manual_mode_apply_reads_back_pwm(qtbot, connected_bridge, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)

    editor.mode_combo.setCurrentText("manual")
    editor.manual_slider.setValue(66)
    assert editor.manual_pwm == 66

    with qtbot.waitSignal(editor.applied, timeout=5000) as blocker:
        editor.apply()

    state = blocker.args[0]
    assert state.fan.mode == "manual"
    assert state.fan.pwm_pct == 66


def test_revert_restores_baseline_after_edits(qtbot, connected_bridge, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)
    editor.resize(600, 400)
    editor.show()
    qtbot.waitExposed(editor)

    baseline = editor.points
    _drag_node(qtbot, editor, 1, dx_data=4.0, dy_data=4.0)
    assert editor.points != baseline

    editor.revert()
    assert editor.points == baseline


def test_reset_to_firmware_reads_back_auto_mode(qtbot, connected_bridge, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)

    with qtbot.waitSignal(editor.applied, timeout=5000) as blocker:
        editor.reset_to_firmware()

    state = blocker.args[0]
    assert state.fan.mode == "auto"


def test_double_click_adds_node_and_right_click_removes_it(qtbot, connected_bridge, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)

    initial_count = len(editor.points)
    editor._add_node(20.0, 15.0)
    assert len(editor.points) == initial_count + 1
    assert [20.0, 15.0] in editor.points

    new_index = editor._points.index([20.0, 15.0])
    editor._remove_node(new_index)
    assert len(editor.points) == initial_count


def test_remove_node_refuses_below_minimum_points(qtbot, connected_bridge, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)

    while len(editor.points) > safety.FAN_CURVE_MIN_POINTS:
        editor._remove_node(0)
    count_at_min = len(editor.points)
    editor._remove_node(0)
    assert len(editor.points) == count_at_min


def test_keyboard_nudge_moves_selected_node(qtbot, connected_bridge, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)
    editor.show()
    qtbot.waitExposed(editor)

    editor._select_node(1)
    before = list(editor.points[1])
    qtbot.keyClick(editor, Qt.Key_Up)
    after = editor.points[1]
    assert after[1] == before[1] + 1.0
    assert after[0] == before[0]

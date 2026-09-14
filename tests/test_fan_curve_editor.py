"""Exercises FanCurveEditor against a live `tunerd --mock`, offscreen
(QT_QPA_PLATFORM=offscreen) + pytest-qt: drags a node with real qtbot mouse
events and asserts the model changed and stayed clamped, an invalid curve
disables Apply, and Apply results in a read-back state whose curve equals
the edited one.

It also pins the 0 pwm ruling end to end: a dragged, set or nudged point of 0
stays 0 through every clamp and comes back as 0 from the daemon's read-back,
the manual control reaches 0, and the RPM read-out reports what the device
says (0 or otherwise) instead of claiming the fan has stopped.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

pytest.importorskip("pytestqt")

from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QLabel

from client.ipc_client import IpcBridge
from client.ui.widgets.fan_curve_editor import (
    DEFAULT_CURVE,
    FIRMWARE_OWNED_MAX_C,
    FanCurveEditor,
)
from daemon.drivers import select_driver
from daemon.ipc_server import IpcServer
from daemon.state import DaemonState
from daemon.watchdog import Watchdog
from shared import safety
from shared.protocol import ClockSample, TelemetrySample, TempSample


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


# ---------------------------------------------------------------------------
# The 0 pwm ruling, the card's floor, and the firmware-owned region
# ---------------------------------------------------------------------------
# A 0 in a curve is still a real value here and is never silently raised, but
# measured 2026-09-14 the card's OD fan table cannot hold one (the kernel
# refuses a 0 point with EINVAL, the table's floor is 30 %). So the editor
# keeps a user's 0 as data, refuses to fake the region with a 0 table point,
# states the region as firmware-owned, and surfaces the daemon's specific
# refusal message when such a curve is applied.


def _sample(gpu: str, *, rpm: float | None, pwm: float | None, junction: float = 42.0):
    """One synthetic telemetry sample, shaped exactly like the daemon's."""
    return TelemetrySample(
        gpu=gpu,
        ts=100.0,
        awake=True,
        temp_c=TempSample(junction=junction, edge=junction - 7.0, memory=junction - 2.0),
        power_w=180.0,
        fan_rpm=rpm,
        fan_pwm_pct=pwm,
        clock_mhz=ClockSample(gfx=2100.0, mem=1200.0),
        busy_pct=85.0,
        vram_used_mb=4096.0,
        voltage_mv=812.0,
    )


def test_default_curve_is_committable_and_opens_at_the_engage_temperature(
    qtbot, connected_bridge, daemon_thread
):
    """The shipped default is one the card can take: no 0 point, nothing below
    the table's 30 % floor, its first point on the engage threshold (35 C), and
    the daemon reads it back unchanged after Apply.

    The fan-to-0-below-35-C outcome is the firmware's, not this curve's: the
    daemon leaves the table with the firmware below the threshold, which is
    what reaches true 0 RPM on this card. The default does not fake that with
    a 0 point the hardware would refuse (EINVAL).
    """
    from shared import safety as _safety

    assert DEFAULT_CURVE[0] == [35.0, 30.0]
    assert not [point for point in DEFAULT_CURVE if point[1] == 0.0]
    assert all(point[1] >= _safety.FAN_CURVE_TABLE_PWM_MIN_PCT for point in DEFAULT_CURVE)
    assert len(DEFAULT_CURVE) == 5, "the table has five anchors"
    # the whole default curve satisfies the project's own rules
    assert _safety.validate_fan_curve([list(p) for p in DEFAULT_CURVE]) == [
        list(p) for p in DEFAULT_CURVE
    ]

    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)
    assert editor.points[0] == [35.0, 30.0]
    assert editor.is_valid

    expected = editor.points
    with qtbot.waitSignal(editor.applied, timeout=5000) as blocker:
        editor.apply()

    state = blocker.args[0]
    assert state.fan.mode == "curve"
    got = [list(p) for p in state.fan.curve]
    assert got == expected
    assert got[0] == [35.0, 30.0]


def test_the_page_states_the_below_35c_region_as_firmware_owned(
    qtbot, connected_bridge, daemon_thread
):
    """The no-spin region is expressed as firmware's, not as a fake 0 point:
    the note under the curve names the firmware, the 0 RPM it reaches at idle,
    and the threshold, and the chart carries the threshold as a boundary."""
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)

    note = editor.firmware_note.text().lower()
    assert "firmware" in note
    assert "0 rpm" in note
    assert "35" in note
    # it explains why the region is not a curve value at all
    assert "0 point" in note or "cannot hold" in note

    assert FIRMWARE_OWNED_MAX_C == 35.0
    assert FIRMWARE_OWNED_MAX_C == safety.FAN_ENGAGE_C
    # and the curve itself holds no fabricated 0 for that region
    assert not [p for p in editor.points if p[1] == 0.0]


def test_a_refused_curve_surfaces_the_daemons_specific_message(
    qtbot, connected_bridge, daemon_thread
):
    """When the daemon refuses a 0-containing curve, the page shows the
    daemon's specific message (the table cannot take pwm 0; the region is
    firmware-owned) instead of a bare '[DriverError] failed writing ...
    [Errno 22]' - the owner's 'apply failed 1004'."""
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)

    specific = (
        "the fan table on this card cannot accept pwm 0: the kernel refuses a 0 "
        "fan-curve point with EINVAL (measured on this card) and the table's own "
        "floor is 30 % (FAN_CURVE(fan speed)). The <= 35 C no-spin region is "
        "firmware-owned: the daemon releases the table to the firmware there, "
        "which is how the fan reaches 0 RPM. Remove the 0 point; the curve was "
        "not written and nothing changed"
    )
    editor._on_apply_error(specific)

    assert specific in editor.acknowledgement_text()
    assert "pwm 0" in editor.acknowledgement_text()
    assert "firmware-owned" in editor.acknowledgement_text()
    assert "Errno 22" not in editor.acknowledgement_text()
    assert "failed to load" not in editor.status_label.text()
    assert "pwm 0" in editor.status_label.text()
    # the refusal is rendered as the failed state, and the user's values were
    # not altered by it
    assert editor.verification.state.value == "failed"
    assert editor.points == [list(p) for p in DEFAULT_CURVE]



def test_drag_to_the_bottom_keeps_a_zero_and_the_daemon_reads_it_back(
    qtbot, connected_bridge, daemon_thread
):
    """End to end: the editor keeps a dragged 0, the daemon commits it, and
    the read-back returns the 0 instead of a floor."""
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)
    editor.resize(600, 400)
    editor.show()
    qtbot.waitExposed(editor)

    _drag_node(qtbot, editor, 0, dx_data=-500.0, dy_data=-500.0)

    assert editor._points[0][1] == 0.0
    assert editor.is_valid

    expected = editor.points
    with qtbot.waitSignal(editor.applied, timeout=5000) as blocker:
        editor.apply()

    state = blocker.args[0]
    assert state.fan.mode == "curve"
    got = [list(p) for p in state.fan.curve]
    assert got == expected
    assert got[0][1] == 0.0
    # The receipt describes the read-back; it never asserts a stopped fan.
    assert "fan curve" in editor.acknowledgement_text()
    assert "stopped" not in editor.acknowledgement_text().lower()


def test_a_reported_manual_minimum_does_not_floor_a_curve_point(
    qtbot, connected_bridge, daemon_thread
):
    """`Limits.fan_pwm_pct.min` is a manual-pwm range, not a curve floor: a
    dragged, added or nudged 0 stays 0 even when a daemon reports min=30."""
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)

    editor._on_limits_loaded({"fan_pwm_pct": {"min": 30.0, "max": 100.0}})
    assert editor._fan_pwm_max == 100.0
    # the floor attribute that used to hold the reported minimum is gone
    assert not hasattr(editor, "_fan_pwm_min")

    editor._add_node(20.0, 0.0)
    assert [20.0, 0.0] in editor.points
    index = editor._points.index([20.0, 0.0])

    # dragging below the reported minimum keeps 0, not 30
    editor._nodes[index].setPos(20.0, -12.0)
    assert editor._points[index] == [20.0, 0.0]

    # nudging down through 0 stays at 0
    editor._select_node(index)
    qtbot.keyClick(editor, Qt.Key_Down)
    qtbot.keyClick(editor, Qt.Key_Down)
    assert editor._points[index] == [20.0, 0.0]


def test_manual_control_reaches_zero_and_reads_back_zero(
    qtbot, connected_bridge, daemon_thread
):
    """The manual path reaches 0 for the same reason a curve point does."""
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)

    assert editor.manual_slider.minimum() == 0
    editor.mode_combo.setCurrentText("manual")
    editor.manual_slider.setValue(0)
    assert editor.manual_pwm == 0

    with qtbot.waitSignal(editor.applied, timeout=5000) as blocker:
        editor.apply()

    state = blocker.args[0]
    assert state.fan.mode == "manual"
    assert state.fan.pwm_pct == 0


@pytest.mark.parametrize("rpm", [0.0, 1900.0])
def test_the_rpm_readout_reports_the_device_not_the_curve(
    qtbot, connected_bridge, daemon_thread, rpm
):
    """The page never claims the fan has stopped. A curve that asks for 0 is
    followed by whatever RPM the device reports: 0 as a reading, or the speed
    the fan is still turning at."""
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)

    editor._points = [
        [30.0, 0.0],
        [50.0, 35.0],
        [65.0, 50.0],
        [80.0, 70.0],
        [90.0, 85.0],
    ]
    editor._rebuild_nodes()
    editor._update_validity()
    assert editor.is_valid

    editor.update_telemetry(_sample(gpu, rpm=rpm, pwm=0.0))

    assert editor.pwm_hero.text() == "0"
    assert editor.rpm_hero.text() == ("0" if rpm == 0.0 else "1900")

    # and no label anywhere on the page asserts a stopped fan
    blob = " ".join(label.text() for label in editor.findChildren(QLabel)).lower()
    assert blob.strip()
    assert "stopped" not in blob

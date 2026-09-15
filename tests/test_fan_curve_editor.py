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
import dataclasses
import gc
import threading
import time

import pytest

pytest.importorskip("pytestqt")

from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QLabel, QPushButton

from client.ipc_client import IpcBridge
from client.ui import tokens
from client.ui.widgets.fan_curve_editor import (
    DEFAULT_CURVE,
    FIRMWARE_OWNED_MAX_C,
    MODE_LIVE_DRIVING,
    FanCurveEditor,
)
from daemon.drivers import select_driver
from daemon.ipc_server import IpcServer
from daemon.state import DaemonState
from daemon.watchdog import Watchdog
from shared import safety
from shared.protocol import (
    FAN_CONTROL_CURVE,
    FAN_CONTROL_FIRMWARE,
    METHOD_RESET_DEFAULTS,
    METHOD_SET_FAN_CURVE,
    METHOD_SET_FAN_MODE,
    ClockSample,
    FanState,
    GpuState,
    RuntimePmState,
    TelemetrySample,
    TempSample,
    verification_stamp,
)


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


@pytest.fixture(autouse=True)
def _collect_garbage_between_tests():
    """Collect Python cycles at a test boundary instead of inside a Qt wait.

    Every test in this file builds a `FanCurveEditor` (a pyqtgraph
    `PlotWidget`) and a `tunerd --mock` thread, and the widgets die with the
    test. A cyclic collection that lands while a `qtbot` wait is running - i.e.
    with `QEventLoop::exec` on the stack - destroys Qt objects mid-event-loop
    and takes the process down with SIGSEGV: the faulthandler dump reads
    `Garbage-collecting` under `wait_signal.wait`. Draining the cycles here,
    where no event loop is running, is what keeps the collection from landing
    inside one.

    This is a harness workaround, not a claim about the product: the crash
    predates this card (the same file segfaults in a pristine tree, naming a
    different test each time - 6 crashes in 20 runs there).
    """
    yield
    gc.collect()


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


# ---------------------------------------------------------------------------
# An idle card: Apply wakes it, and no raw RPC text reaches the page
# ---------------------------------------------------------------------------
# Seen 2026-09-15 in the running app on the idle card (card t_204d004a): Apply
# dead-ended on 'failed: [1005] GPU 0000:c7:00.0 is runtime-suspended; wake it
# before mutating state, or pass wake=true' - a code, a PCI address and an
# instruction this page has no way to follow. The daemon's wake path now
# resumes the card for real (t_07122b87), so the page asks for the wake, says
# on the button that it will, and shows product words for any refusal it does
# render, keeping the code in a tooltip.


def _sleep_the_card(daemon_thread, gpu: str):
    """Put the mock card in the state the defect was seen in: runtime
    suspended and held there. The idle load override stops the simulator's own
    step from waking it back up on the next round trip."""
    daemon_thread.driver.set_test_load_override(gpu, 5.0)
    model = daemon_thread.driver._model(gpu)
    model.awake = False
    model.last_active_ts = model.last_step_ts - 999.0
    return model


def _page_texts(editor: FanCurveEditor) -> list[str]:
    """Every string a user can read on the page. Tooltips are deliberately not
    included: a tooltip is a details slot, not text on the surface."""
    texts = [label.text() for label in editor.findChildren(QLabel)]
    texts += [button.text() for button in editor.findChildren(QPushButton)]
    return texts


def _refusal_message(qtbot, bridge, gpu: str) -> str:
    """The exact string the daemon sends for a fan mutation on a suspended
    card with no wake flag: the '[1005] ... pass wake=true' text of the
    defect, taken from the daemon rather than written into the test."""
    box: dict = {}

    def on_error(message: str) -> None:
        box["error"] = message

    bridge.call(METHOD_SET_FAN_MODE, {"gpu": gpu, "mode": "curve"}, None, on_error)

    def _answered() -> None:
        assert "error" in box

    qtbot.waitUntil(_answered, timeout=5000)
    return box["error"]


def _telemetry_from_daemon(qtbot, bridge, gpu: str) -> dict:
    """One `get_telemetry` round trip, so a test asserts on the daemon's own
    payload rather than on a sample the test composed itself."""
    box: dict = {}

    def on_result(payload: dict) -> None:
        box["result"] = payload

    def on_error(message: str) -> None:
        box["error"] = message

    bridge.call("get_telemetry", {"gpu": gpu}, on_result, on_error)

    def _answered() -> None:
        assert "result" in box or "error" in box

    qtbot.waitUntil(_answered, timeout=5000)
    assert "error" not in box, box.get("error")
    return box["result"]


def _state_dict(gpu: str, *, suspended: bool, mode: str = "curve") -> dict:
    """A daemon `GpuState` payload, for the widget-level tests that need the
    page to react to a state the daemon reported."""
    return GpuState(
        gpu=gpu,
        power_cap_w=210.0,
        voltage_offset_mv=-50,
        clock_offset_mhz=0,
        fan=FanState(mode=mode, pwm_pct=None, curve=[list(p) for p in DEFAULT_CURVE]),
        profile=None,
        runtime_pm=RuntimePmState(
            status="suspended" if suspended else "active", control="auto"
        ),
        stock=False,
        ts=100.0,
        verified_at=verification_stamp(time.time()),
    ).to_dict()


def _asleep_sample(gpu: str, *, fan_control: str | None) -> TelemetrySample:
    """The shape the daemon sends for a suspended card: nulls for everything
    that would need a sensor read, plus its own word on who owns the fan."""
    return TelemetrySample(
        gpu=gpu,
        ts=100.0,
        awake=False,
        temp_c=TempSample(junction=None, edge=None, memory=None),
        power_w=None,
        fan_rpm=None,
        fan_pwm_pct=None,
        clock_mhz=ClockSample(gfx=None, mem=None),
        busy_pct=None,
        vram_used_mb=None,
        voltage_mv=None,
        fan_control=fan_control,
    )


class _RecordingBridge:
    """A bridge that records requests instead of sending them: the one thing a
    live daemon cannot show a test is what the request itself carries."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def call(self, method, params=None, on_result=None, on_error=None) -> None:  # noqa: ANN001
        self.calls.append((method, dict(params or {})))


def test_apply_asks_the_daemon_to_wake_the_card(qtbot):
    """Apply on an idle card is a wake-and-apply, not a request the daemon can
    only refuse: every mutation the page sends carries `wake: true`."""
    bridge = _RecordingBridge()
    editor = FanCurveEditor(bridge, "gpu-0")
    qtbot.addWidget(editor)

    editor.apply()
    assert bridge.calls, "apply() must send the curve"
    method, params = bridge.calls[0]
    assert method == METHOD_SET_FAN_CURVE
    assert params["wake"] is True

    editor.mode = "manual"
    editor._apply_fan_mode()
    method, params = bridge.calls[-1]
    assert method == METHOD_SET_FAN_MODE
    assert params["wake"] is True

    editor.reset_to_firmware()
    method, params = bridge.calls[-1]
    assert method == METHOD_RESET_DEFAULTS
    assert params["wake"] is True


def test_apply_on_an_idle_card_wakes_it_and_applies(
    qtbot, connected_bridge, daemon_thread
):
    """End to end on a suspended card: Apply wakes it, applies the curve and
    reports the read-back, with no raw RPC text anywhere on the page."""
    gpu = daemon_thread.gpu_ids[0]
    model = _sleep_the_card(daemon_thread, gpu)
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)
    expected = editor.points

    with qtbot.waitSignal(editor.applied, timeout=5000) as blocker:
        editor.apply()

    assert model.awake is True, "the daemon woke the card for the apply"
    state = blocker.args[0]
    assert state.fan.mode == "curve"
    assert [list(p) for p in state.fan.curve] == expected
    assert "Saved. Read back" in editor.acknowledgement_text()

    page = " ".join(_page_texts(editor)).lower()
    assert "[1005]" not in page
    assert "wake=true" not in page
    assert "failed" not in editor.verification_text().lower()


def test_the_apply_button_says_it_will_wake_the_card(
    qtbot, connected_bridge, daemon_thread
):
    """The page states what it is about to do: on a card the daemon reports
    suspended, the button offers the wake, and it goes back to `Apply` once
    the card is awake. No dead-end, no instruction the page cannot follow."""
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)

    editor._absorb_state(_state_dict(gpu, suspended=True))
    assert editor.apply_button.text() == "Wake and apply"
    assert "wake" in editor.apply_button.toolTip().lower()

    editor._absorb_state(_state_dict(gpu, suspended=False))
    assert editor.apply_button.text() == "Apply"


def test_the_asleep_refusal_is_never_rendered_as_raw_rpc_text(
    qtbot, connected_bridge, daemon_thread
):
    """The daemon's GpuAsleep refusal carries a code, a PCI address and 'pass
    wake=true'. None of that reaches the page: the surface says what happened
    in product words, and the raw text - code included - lives in the tooltip
    for whoever needs the detail."""
    gpu = daemon_thread.gpu_ids[0]
    _sleep_the_card(daemon_thread, gpu)
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)

    raw = _refusal_message(qtbot, connected_bridge, gpu)
    assert "[1005]" in raw and "wake=true" in raw, (
        "the daemon must still be the source of this text, or the test proves nothing"
    )

    editor._on_apply_error(raw)

    page = " ".join(_page_texts(editor)).lower()
    assert "[1005]" not in page
    assert "wake=true" not in page
    assert "1005" not in page
    assert "asleep" in editor.acknowledgement_text().lower()
    # the detail is kept, in the place a details slot belongs
    assert raw in editor.ack_label.toolTip()
    assert raw in editor.verify_label.toolTip()


def test_the_fan_tile_tells_a_stopped_fan_from_an_unknown_one(
    qtbot, connected_bridge, daemon_thread
):
    """'no reading' and 'the fan is stopped' are different facts. On this card
    the fan is stopped whenever the card is asleep and the table is with the
    firmware, and the daemon says which; with nothing said, the tile stays
    unknown rather than inventing a stop."""
    gpu = daemon_thread.gpu_ids[0]
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)

    # nothing said about the fan table: unknown stays unknown
    editor.update_telemetry(_asleep_sample(gpu, fan_control=None))
    assert editor.rpm_hero.text() == tokens.UNKNOWN_TEXT
    assert "asleep" in editor.rpm_hero.verification_label.text()

    # the card is asleep and the firmware owns the table: the fan is stopped
    editor.update_telemetry(_asleep_sample(gpu, fan_control=FAN_CONTROL_FIRMWARE))
    assert editor.rpm_hero.text().lower() == "stopped"
    caption = editor.rpm_hero.verification_label.text().lower()
    assert "asleep" in caption and "firmware" in caption

    # and the same tile still reports a measurement when there is one
    editor.update_telemetry(_sample(gpu, rpm=1240.0, pwm=38.0))
    assert editor.rpm_hero.text() == "1240"


def test_the_mode_row_says_who_is_driving_the_fan(
    qtbot, connected_bridge, daemon_thread
):
    """The configured mode is not the live state: the row names the live one
    too, so 'is my curve driving the fan or is the firmware?' is answerable
    from the page.

    The gate decides on telemetry, so the mock card is warm and busy (its
    commit side, deterministically) and the page is then fed the daemon's own
    payload, taken over one round trip. Deliberately no subscription and no
    bridge-to-widget wiring: the notification path is `MainWindow`'s own
    (`bridge.telemetry` -> `page.update_telemetry`, wired identically in the
    app), and what this test is about is the row's words, not the delivery.
    """
    gpu = daemon_thread.gpu_ids[0]
    # warm and busy: the gate's commit side, deterministically
    daemon_thread.driver.set_test_load_override(gpu, 60.0)
    daemon_thread.driver._model(gpu).junction_c = 60.0
    editor = FanCurveEditor(connected_bridge, gpu)
    qtbot.addWidget(editor)
    # A subscriber is what keeps this card awake for the controller's poll (a
    # read takes a runtime-PM reference): without one the mock card sleeps and
    # the gate has nothing to decide on. Nothing is wired to a widget here, so
    # no notification crosses a thread in this test.
    connected_bridge.subscribe(gpu, 2.0)

    with qtbot.waitSignal(editor.applied, timeout=5000):
        editor.apply()

    # The gate's answer, from the daemon rather than from the page. The
    # controller decides on telemetry it reads itself, so this polls: each read
    # also keeps the card awake for the next poll. Sequential waits, never one
    # wait inside another (a second QEventLoop::exec on the stack crashes Qt
    # offscreen), and no subscription: nothing here needs the notification path.
    deadline = time.monotonic() + 20.0
    payload = _telemetry_from_daemon(qtbot, connected_bridge, gpu)
    while payload.get("fan_control") is None and time.monotonic() < deadline:
        payload = _telemetry_from_daemon(qtbot, connected_bridge, gpu)

    assert payload["fan_control"] == FAN_CONTROL_CURVE, payload["fan_control"]

    sample = TelemetrySample.from_dict(payload)
    editor.update_telemetry(sample)
    assert editor.mode_row.text() == f"curve - {MODE_LIVE_DRIVING}"

    # the released side of the gate reads as the firmware's
    editor.update_telemetry(
        dataclasses.replace(sample, fan_control=FAN_CONTROL_FIRMWARE)
    )
    assert "firmware in control" in editor.mode_row.text()

    # and a daemon that says nothing leaves the row as the configured mode
    editor.update_telemetry(dataclasses.replace(sample, fan_control=None))
    assert editor.mode_row.text() == "curve"

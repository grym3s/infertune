"""Semantic contracts shared by the RadeonTune Qt pages."""

import pytest

pytest.importorskip("pytestqt")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QTableWidgetItem, QVBoxLayout, QWidget

from client.app import load_stylesheet
from client.ui.primitives import StatusChip, Verification, VerificationState
from client.ui.widgets.binner_page import BinnerPage
from client.ui.widgets.fan_curve_editor import FanCurveEditor
from client.ui.widgets.headroom_page import HeadroomPage
from client.ui.widgets.models_page import ModelsPage
from client.ui.widgets.oc_sliders import OcSliders
from client.ui.widgets.pm_page import PmPage
from client.ui.widgets.profile_manager import ProfileManager, _SaveProfileDialog
from client.ui.widgets.telemetry_hud import TelemetryHud
from client.ui.widgets.workload_flow import WorkloadFlow
from shared.protocol import FanState, GpuState, Limits, Range, RuntimePmState, TempLimits


def assert_semantic_widget(widget: QWidget) -> None:
    """Fail when a control or status widget lacks a spoken name or purpose."""
    assert widget.accessibleName().strip(), f"{widget!r} has no accessible name"
    assert widget.accessibleDescription().strip(), f"{widget!r} has no accessible description"


def test_name_control_sets_semantics_and_preserves_existing_tooltip(qtbot):
    from client.ui.accessibility import name_control

    button = QPushButton()
    qtbot.addWidget(button)
    assert name_control(button, "Refresh workload discovery", "Scans local model servers") is button
    assert_semantic_widget(button)
    assert button.accessibleName() == "Refresh workload discovery"
    assert button.accessibleDescription() == "Scans local model servers"
    assert button.toolTip() == "Scans local model servers"

    button.setToolTip("Existing help")
    name_control(button, "Refresh models", "Finds configured servers")
    assert button.accessibleDescription() == "Finds configured servers"
    assert button.toolTip() == "Existing help"


def test_status_text_updates_spoken_description(qtbot):
    from client.ui.accessibility import set_status_text

    label = QLabel("Idle")
    qtbot.addWidget(label)
    label.setAccessibleName("Profile apply result")
    set_status_text(label, "Applied Balanced to GPU gpu0")
    assert label.text() == "Applied Balanced to GPU gpu0"
    assert label.accessibleDescription() == "Applied Balanced to GPU gpu0"


def test_set_tab_chain_uses_task_order_and_skips_no_focus_widgets(qtbot):
    from client.ui.accessibility import set_tab_chain

    page = QWidget()
    qtbot.addWidget(page)
    layout = QVBoxLayout(page)
    first, decorative, second, third = (QPushButton(str(i)) for i in range(4))
    for widget in (first, decorative, second, third):
        layout.addWidget(widget)
    decorative.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    set_tab_chain(third, decorative, first, second)
    page.show()
    third.setFocus()
    for expected in (first, second, third):
        QTest.keyClick(page.focusWidget(), Qt.Key_Tab)
        assert page.focusWidget() is expected


def test_set_tab_chain_skips_click_only_control(qtbot):
    from client.ui.accessibility import set_tab_chain

    page = QWidget()
    qtbot.addWidget(page)
    layout = QVBoxLayout(page)
    first = QPushButton("First")
    click_only = QPushButton("Click only")
    click_only.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
    second = QPushButton("Second")
    for widget in (first, click_only, second):
        layout.addWidget(widget)
    set_tab_chain(first, click_only, second)
    page.show()
    first.setFocus()
    QTest.keyClick(first, Qt.Key_Tab)
    assert page.focusWidget() is second


@pytest.mark.parametrize("state", list(VerificationState))
def test_every_verification_state_has_distinct_non_colour_word(state):
    verification = Verification(state, "observed status")
    assert verification.word.strip()
    assert len({Verification(other, "observed status").word for other in VerificationState}) == len(VerificationState)


def test_status_indicator_describes_its_state_and_updates_with_text(qtbot):
    chip = StatusChip("Disconnected", tone="down")
    qtbot.addWidget(chip)
    assert_semantic_widget(chip)
    assert chip.dot.accessibleDescription() == "Status: Disconnected"

    chip.set_text("Connected")
    assert chip.accessibleName() == "Connected"
    assert chip.dot.accessibleDescription() == "Status: Connected"
    assert "Disconnected" not in chip.toolTip()


class _NoCallBridge:
    def call(self, *_args, **_kwargs):
        pass


class _QueuedBridge:
    def __init__(self):
        self.calls = []

    def call(self, method, params, on_result, on_error):
        self.calls.append((method, params, on_result, on_error))

    def result(self, method, gpu, value, *, first=False):
        matches = [call for call in self.calls if call[0] == method and call[1]["gpu"] == gpu]
        assert matches
        (matches[0] if first else matches[-1])[2](value if isinstance(value, dict) else value.to_dict())


def _state_for(gpu, *, power=210.0, mode="auto", curve=None):
    return GpuState(
        gpu=gpu, power_cap_w=power, voltage_offset_mv=-20, clock_offset_mhz=10,
        fan=FanState(mode=mode, pwm_pct=None, curve=curve), profile=None,
        runtime_pm=RuntimePmState(status="active", control="auto"), stock=False,
        ts=1.0, verified_at="2026-09-26T12:00:00",
    )


def _limits_for(gpu, *, power_max=300.0):
    return Limits(
        gpu=gpu, power_cap_w=Range(100, power_max),
        voltage_offset_mv=Range(-100, 0), clock_offset_mhz=Range(-100, 100),
        fan_pwm_pct=Range(0, 100), temp_c=TempLimits(90, 95),
    )


def test_fan_switch_clears_old_curve_and_ignores_old_callbacks(qtbot):
    bridge = _QueuedBridge()
    editor = FanCurveEditor(bridge, "gpu-a")
    qtbot.addWidget(editor)
    old_curve = [[35.0, 40.0], [90.0, 90.0]]
    old_state = _state_for("gpu-a", mode="curve", curve=old_curve)
    editor._on_apply_result(old_state.to_dict())
    editor.refresh()
    assert editor.ack_label.text()

    editor.set_gpu("gpu-b")
    assert editor._last_state is None
    assert editor.ack_label.text() == ""
    assert editor.points != old_curve
    assert not editor.apply_button.isEnabled()
    assert not editor.revert_button.isEnabled()
    editor.apply()
    assert not any(call[0] == "set_fan_curve" and call[1]["gpu"] == "gpu-b" for call in bridge.calls)

    bridge.result("get_state", "gpu-a", old_state)
    bridge.result("get_limits", "gpu-a", _limits_for("gpu-a"))
    bridge.result("get_limits", "gpu-b", _limits_for("gpu-b"))
    assert editor._last_state is None
    assert not editor.apply_button.isEnabled()

    new_state = _state_for("gpu-b", mode="auto")
    bridge.result("get_state", "gpu-b", new_state)
    assert editor._last_state.gpu == "gpu-b"
    assert editor.apply_button.isEnabled()


@pytest.mark.parametrize("first_reply", ["get_state", "get_limits"])
def test_fan_switch_waits_for_state_and_limits_then_revalidates_gpu_ceiling(qtbot, first_reply):
    bridge = _QueuedBridge()
    editor = FanCurveEditor(bridge, "gpu-a")
    qtbot.addWidget(editor)
    editor.set_gpu("gpu-b")
    curve = [[35.0, 40.0], [90.0, 90.0]]
    replies = {
        "get_state": _state_for("gpu-b", mode="curve", curve=curve),
        "get_limits": _limits_for("gpu-b").to_dict() | {
            "fan_pwm_pct": Range(0, 70).to_dict(),
        },
    }
    bridge.result(first_reply, "gpu-b", replies[first_reply])
    assert not editor.apply_button.isEnabled()
    editor.apply()
    assert not any(call[0] == "set_fan_curve" for call in bridge.calls)

    second_reply = "get_limits" if first_reply == "get_state" else "get_state"
    bridge.result(second_reply, "gpu-b", replies[second_reply])
    assert not editor.is_valid
    assert not editor.apply_button.isEnabled()
    assert "70" in editor.status_label.text()

    editor.apply()
    assert not any(call[0] == "set_fan_curve" for call in bridge.calls)

    editor._on_limits_loaded(_limits_for("gpu-b").to_dict())
    assert editor.is_valid
    assert editor.apply_button.isEnabled()


def test_oc_switch_never_pairs_old_readback_with_new_limits(qtbot):
    bridge = _QueuedBridge()
    page = OcSliders(bridge)
    qtbot.addWidget(page)
    page.set_gpu("gpu-a")
    old_state = _state_for("gpu-a", power=210)
    bridge.result("get_limits", "gpu-a", _limits_for("gpu-a"))
    bridge.result("get_state", "gpu-a", old_state)
    row = page.rows["power_cap_w"]
    row.acknowledge()
    assert row.ack_label.text()

    page.set_gpu("gpu-b")
    assert page._pending_state is None
    assert page._limits is None
    assert row.last_applied_value is None
    assert row.readback_label.text() == "read-back: --"
    assert row.ack_label.text() == ""
    assert not row.apply_button.isEnabled()
    assert not row.revert_button.isEnabled()

    bridge.result("get_limits", "gpu-b", _limits_for("gpu-b", power_max=400))
    bridge.result("get_state", "gpu-a", old_state)
    assert page._pending_state is None
    assert not row.apply_button.isEnabled()

    bridge.result("get_state", "gpu-b", _state_for("gpu-b", power=320))
    assert row.last_applied_value == 320
    assert row.readback_label.text() == "read-back: 320 W"
    assert row.apply_button.isEnabled()


def test_old_gpu_apply_completion_cannot_create_receipt_on_new_gpu(qtbot):
    bridge = _QueuedBridge()
    page = OcSliders(bridge)
    qtbot.addWidget(page)
    page.confirm_fn = lambda _message: True
    page.set_gpu("gpu-a")
    bridge.result("get_limits", "gpu-a", _limits_for("gpu-a"))
    bridge.result("get_state", "gpu-a", _state_for("gpu-a"))
    page._on_apply(page.rows["power_cap_w"].spec, wake=False)
    page.set_gpu("gpu-b")
    bridge.result("set_power_cap", "gpu-a", _state_for("gpu-a"))
    row = page.rows["power_cap_w"]
    assert row.ack_label.text() == ""
    assert row.last_applied_value is None
    assert not row.apply_button.isEnabled()


def test_old_fan_apply_completion_cannot_create_receipt_on_new_gpu(qtbot):
    bridge = _QueuedBridge()
    editor = FanCurveEditor(bridge, "gpu-a")
    qtbot.addWidget(editor)
    editor.mode_combo.setCurrentText("auto")
    editor.apply()
    editor.set_gpu("gpu-b")
    bridge.result("set_fan_mode", "gpu-a", _state_for("gpu-a"))
    assert editor.ack_label.text() == ""
    assert editor._last_state is None
    assert not editor.apply_button.isEnabled()


def test_fan_and_oc_receipts_are_keyboard_focusable(qtbot):
    fan = FanCurveEditor(_NoCallBridge(), "gpu-a")
    oc = OcSliders(_NoCallBridge())
    qtbot.addWidget(fan)
    qtbot.addWidget(oc)
    assert fan.ack_label.focusPolicy() & Qt.FocusPolicy.TabFocus
    assert all(row.ack_label.focusPolicy() & Qt.FocusPolicy.TabFocus for row in oc.rows.values())
    fan._on_apply_result(_state_for("gpu-a").to_dict())
    fan.show()
    fan.reset_button.setFocus()
    QTest.keyClick(fan.reset_button, Qt.Key_Tab)
    assert fan.focusWidget() is fan.ack_label

    row = oc.rows["power_cap_w"]
    row.acknowledge()
    oc.show()
    row.revert_button.setFocus()
    QTest.keyClick(row.revert_button, Qt.Key_Tab)
    assert oc.focusWidget() is row.ack_label


@pytest.mark.parametrize(
    ("factory", "control_names"),
    [
        (lambda: ModelsPage(base_urls=("http://127.0.0.1:1248",)), ("refresh_button", "table")),
        (lambda: HeadroomPage(), ("refresh_button", "table")),
        (lambda: PmPage(), ("refresh_button", "table", "holders_table")),
        (lambda: BinnerPage(None, "ipc", "gpu0"), (
            "floor_spin", "step_spin", "seconds_spin", "cooldown_spin", "repeats_spin",
            "randomise_check", "workload_edit", "throughput_edit", "start_button",
            "stop_button", "save_button", "save_proposal_button", "adopt_proposal_button", "table",
        )),
        (lambda: FanCurveEditor(_NoCallBridge(), "gpu0"), (
            "mode_combo", "policy_combo", "manual_slider", "apply_button", "revert_button", "reset_button",
        )),
        (lambda: OcSliders(_NoCallBridge()), ("lock_checkbox",)),
        (lambda: ProfileManager(_NoCallBridge(), "gpu0"), (
            "table", "apply_button", "save_button", "delete_button", "export_button", "import_button",
            "rules_table", "add_rule_button", "remove_rule_button", "save_rules_button",
        )),
        (lambda: TelemetryHud(), ("window_combo", "raw_checkbox", "journal_toggle", "journal_view")),
        (lambda: _SaveProfileDialog(), ("name_edit", "description_edit")),
    ],
)
def test_owned_widget_controls_have_spoken_name_and_purpose(qtbot, factory, control_names):
    page = factory()
    qtbot.addWidget(page)
    for control_name in control_names:
        assert_semantic_widget(getattr(page, control_name))
    unnamed = [
        type(widget).__name__
        for widget in page.findChildren(QWidget)
        if widget.focusPolicy() != Qt.FocusPolicy.NoFocus and not widget.accessibleName().strip()
    ]
    assert unnamed == []
    if isinstance(page, OcSliders):
        for row in page.rows.values():
            for control_name in ("slider", "apply_button", "revert_button", "wake_button"):
                assert_semantic_widget(getattr(row, control_name))


def test_workload_flow_tabs_from_discovery_to_headroom_then_sweep(qtbot):
    models = ModelsPage(base_urls=("http://127.0.0.1:1248",))
    headroom = HeadroomPage()
    binner = BinnerPage(None, "ipc", "gpu0")
    flow = WorkloadFlow(models, headroom, binner)
    qtbot.addWidget(flow)
    flow.show()
    models.refresh_button.setFocus()
    for expected in (models.table, headroom.refresh_button, headroom.table, binner.floor_spin):
        QTest.keyClick(flow.focusWidget(), Qt.Key_Tab)
        assert flow.focusWidget() is expected


def test_dashboard_status_pills_have_current_spoken_description(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    for pill in (hud.header.daemon_pill, hud.header.power_pill):
        assert_semantic_widget(pill)
        assert pill.text() in pill.accessibleDescription()


def test_fan_curve_can_select_and_announce_points_by_keyboard(qtbot):
    editor = FanCurveEditor(_NoCallBridge(), "gpu0")
    qtbot.addWidget(editor)
    editor.show()
    editor.setFocus()

    QTest.keyClick(editor, Qt.Key_Home)
    first = editor.points[0]
    assert str(int(first[0])) in editor.accessibleDescription()
    assert str(int(first[1])) in editor.accessibleDescription()
    QTest.keyClick(editor, Qt.Key_Up)
    assert editor.points[0][1] == first[1] + 1
    assert str(int(editor.points[0][1])) in editor.accessibleDescription()

    QTest.keyClick(editor, Qt.Key_End)
    assert str(int(editor.points[-1][0])) in editor.accessibleDescription()
    QTest.keyClick(editor, Qt.Key_Escape)
    assert editor.points[0] == first


def test_fan_curve_keyboard_can_reach_middle_point(qtbot):
    editor = FanCurveEditor(_NoCallBridge(), "gpu0")
    qtbot.addWidget(editor)
    editor.show()
    editor.setFocus()
    QTest.keyClick(editor, Qt.Key_Home)
    QTest.keyClick(editor, Qt.Key_PageDown)
    middle = editor.points[1]
    assert str(int(middle[0])) in editor.accessibleDescription()
    QTest.keyClick(editor, Qt.Key_Up)
    assert editor.points[1][1] == middle[1] + 1


def test_fan_apply_description_tracks_target_mode_and_wake(qtbot):
    editor = FanCurveEditor(_NoCallBridge(), "gpu0")
    qtbot.addWidget(editor)
    editor._asleep = True
    editor._sync_apply_button()
    editor.mode_combo.setCurrentText("manual")
    assert "Wake" in editor.apply_button.accessibleDescription()
    assert "manual" in editor.apply_button.accessibleDescription()
    editor.set_gpu("gpu1")
    assert "gpu1" in editor.apply_button.accessibleDescription()


def test_fan_failed_apply_receipt_remains_spoken(qtbot):
    editor = FanCurveEditor(_NoCallBridge(), "gpu0")
    qtbot.addWidget(editor)
    editor._on_apply_error("permission denied")
    assert "failed" in editor.ack_label.accessibleDescription().lower()
    assert editor.ack_label.accessibleDescription() == editor.ack_label.text()


def test_profile_and_benchmark_actions_follow_selected_target(qtbot):
    manager = ProfileManager(_NoCallBridge(), "gpu0")
    qtbot.addWidget(manager)
    manager._profiles = [{"name": "Balanced", "source": "builtin", "description": ""}]
    manager.table.setRowCount(1)
    manager.table.setItem(0, 0, QTableWidgetItem("Balanced"))
    manager.table.selectRow(0)
    manager.set_gpu("gpu1")
    assert "Balanced" in manager.apply_button.accessibleDescription()
    assert "gpu1" in manager.apply_button.accessibleDescription()

    binner = BinnerPage(None, "ipc", "gpu0")
    qtbot.addWidget(binner)
    binner.set_gpu("gpu1")
    assert "gpu1" in binner.start_button.accessibleDescription()


def test_escape_stops_active_benchmark_and_requests_restore(qtbot):
    class Runner:
        running = True
        stopped = False

        def stop(self):
            self.stopped = True

    page = BinnerPage(None, "ipc", "gpu0")
    qtbot.addWidget(page)
    page._runner = Runner()
    page.show()
    page.start_button.setFocus()
    QTest.keyClick(page.start_button, Qt.Key_Escape)
    assert page._runner.stopped
    assert "restoring" in page.status_label.text()


def test_focused_button_has_visible_high_contrast_border(qtbot):
    app = QApplication.instance()
    previous = app.styleSheet()
    app.setStyleSheet(load_stylesheet())
    try:
        page = QWidget()
        qtbot.addWidget(page)
        layout = QVBoxLayout(page)
        other = QPushButton("Other")
        target = QPushButton("Apply")
        layout.addWidget(other)
        layout.addWidget(target)
        page.show()
        other.setFocus()
        app.processEvents()
        before = target.grab().toImage().pixelColor(1, target.height() // 2).lightness()
        target.setFocus()
        app.processEvents()
        after = target.grab().toImage().pixelColor(1, target.height() // 2).lightness()
        assert after > before + 80
    finally:
        app.setStyleSheet(previous)


def test_focused_accent_button_border_has_three_to_one_rendered_contrast(qtbot):
    def luminance(color):
        values = [color.redF(), color.greenF(), color.blueF()]
        linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
                  for value in values]
        return sum(weight * value for weight, value in zip((0.2126, 0.7152, 0.0722), linear))

    app = QApplication.instance()
    previous = app.styleSheet()
    app.setStyleSheet(load_stylesheet())
    try:
        page = QWidget()
        qtbot.addWidget(page)
        layout = QVBoxLayout(page)
        other = QPushButton("Other")
        target = QPushButton("Apply")
        target.setObjectName("AccentButton")
        layout.addWidget(other)
        layout.addWidget(target)
        page.show()
        other.setFocus()
        app.processEvents()
        before = target.grab().toImage().pixelColor(1, target.height() // 2)
        target.setFocus()
        app.processEvents()
        after = target.grab().toImage().pixelColor(1, target.height() // 2)
        dark, light = sorted((luminance(before), luminance(after)))
        assert (light + 0.05) / (dark + 0.05) >= 3.0
    finally:
        app.setStyleSheet(previous)


def test_main_window_regions_have_spoken_purpose_and_mode_updates(qtbot):
    from client.ui.main_window import MainWindow
    from tests.ui_acceptance import _bridge, _fixture_data

    info, state, limits, _telemetry = _fixture_data()
    bridge, _daemon_info = _bridge(info, state, limits)
    window = MainWindow(bridge, mock=True)
    qtbot.addWidget(window)
    window.show()
    for control in (
        window.banner.launch_button, window.banner.mock_button,
        window.tuning_page.scroll_area, window.tuning_page.profile_combo,
        window.tuning_page.load_button, window.tuning_page.save_button,
        window.tuning_page.profiles_toggle,
        window.daemon_services_page.scroll_area, window.daemon_page.refresh_button,
        window.daemon_page.shutdown_button, window.daemon_page.restart_button,
        window.daemon_page.log_view,
    ):
        assert_semantic_widget(control)
    window.update_mode_status("conflict", "Balanced")
    assert "conflict" in window.mode_label.accessibleDescription().lower()
    assert "conflict" in window.mode_receipt_label.accessibleDescription().lower()
    window.update_mode_status("degraded", "Balanced")
    assert "degraded" in window.mode_label.accessibleDescription().lower()
    assert "degraded" in window.mode_receipt_label.accessibleDescription().lower()
    window.tuning_page.toggle_profiles(True)
    assert window.tuning_page.profiles_toggle.accessibleName() == "Hide profile manager"
    assert "hide" in window.tuning_page.profiles_toggle.accessibleDescription().lower()


def test_fan_receipt_is_reached_from_reset_by_tab(qtbot):
    editor = FanCurveEditor(_NoCallBridge(), "gpu0")
    qtbot.addWidget(editor)
    editor.show()
    editor._on_apply_error("simulated failure")
    assert editor.ack_label.text()
    editor.reset_button.setFocus()
    QTest.keyClick(editor.reset_button, Qt.Key_Tab)
    assert editor.focusWidget() is editor.ack_label


def test_watchdog_alert_announces_current_event_and_dismiss_action(qtbot):
    from client.ui.main_window import WatchdogAlertBar

    alert = WatchdogAlertBar()
    qtbot.addWidget(alert)
    alert.show_event({"gpu": "gpu0", "event": "thermal_emergency", "detail": "95 C"})
    assert alert.isVisible()
    assert_semantic_widget(alert.text_label)
    assert_semantic_widget(alert.dismiss_button)
    assert alert.text_label.accessibleDescription() == alert.text_label.text()
    assert "thermal_emergency" in alert.text_label.accessibleDescription()
    alert.dismiss_button.click()
    assert not alert.isVisible()


def test_acceptance_tab_manifest_excludes_click_only_controls(qtbot):
    from tests.ui_acceptance import tab_sequence

    page = QWidget()
    qtbot.addWidget(page)
    layout = QVBoxLayout(page)
    first = QPushButton("First")
    click_only = QPushButton("Click only")
    click_only.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
    second = QPushButton("Second")
    for widget in (first, click_only, second):
        layout.addWidget(widget)
    page.show()
    sequence = tab_sequence(page)
    assert first in sequence and second in sequence
    assert click_only not in sequence

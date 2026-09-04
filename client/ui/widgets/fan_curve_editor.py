"""Fan curve editor widget: a pyqtgraph canvas with draggable curve nodes,
a mode selector (auto/manual/curve), and Apply/Revert/Reset controls.

Follows docs/ARCHITECTURE.md "Every control -> IPC call -> read-back
GpuState updates the widgets. No widget stores a value the daemon did not
confirm." The model shown on screen is provisional (editable) until Apply
succeeds; a successful Apply/Revert/Reset always re-seeds the model from
the daemon's read-back `GpuState`.

Curve validation reuses `shared.safety.validate_fan_curve` directly so the
exact SAFETY.md S1 rules (>= 2 points, strictly increasing temps in
0..110C, non-decreasing pwm, >=90C points >= 80% pwm) are enforced
identically to the daemon.
"""

from __future__ import annotations

import logging

import pyqtgraph as pg
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from shared import safety
from shared.protocol import (
    GpuState,
    JsonRpcError,
    METHOD_GET_LIMITS,
    METHOD_GET_STATE,
    METHOD_RESET_DEFAULTS,
    METHOD_SET_FAN_CURVE,
    METHOD_SET_FAN_MODE,
    TelemetrySample,
)

from ...ipc_client import IpcBridge

log = logging.getLogger("client.ui.fan_curve_editor")

#: Chart axis bounds (docs/ARCHITECTURE.md widget summary: "temp (0..110 C)
#: x pwm (0..100 %) axes").
TEMP_AXIS_MIN_C = float(safety.FAN_CURVE_TEMP_MIN_C)
TEMP_AXIS_MAX_C = float(safety.FAN_CURVE_TEMP_MAX_C)
PWM_AXIS_MIN_PCT = float(safety.FAN_PWM_MIN_PCT)
PWM_AXIS_MAX_PCT = float(safety.FAN_PWM_MAX_PCT)

#: A curve to seed a fresh editor when the daemon has no curve on file yet
#: (fan.mode != "curve" or fan.curve is None). Mirrors shared.profiles'
#: "Balanced" builtin shape so a first-time user sees a sane starting point.
DEFAULT_CURVE = [[30.0, 25.0], [50.0, 35.0], [65.0, 50.0], [80.0, 70.0], [90.0, 85.0]]

#: Keyboard nudge step, in curve units (deg C for temp, % for pwm).
NUDGE_STEP = 1.0
NUDGE_STEP_LARGE = 5.0

_VALID_PEN = pg.mkPen(80, 200, 120, width=2)
_VALID_BRUSH = pg.mkBrush(80, 200, 120, 220)
_INVALID_PEN = pg.mkPen(220, 70, 70, width=2)
_INVALID_BRUSH = pg.mkBrush(220, 70, 70, 220)
_SELECTED_PEN = pg.mkPen(255, 210, 90, width=3)
_LINE_VALID_PEN = pg.mkPen(80, 200, 120, width=2)
_LINE_INVALID_PEN = pg.mkPen(220, 70, 70, width=2, style=Qt.DashLine)
_CURRENT_MARKER_PEN = pg.mkPen(90, 170, 255, width=2)
_CURRENT_MARKER_BRUSH = pg.mkBrush(90, 170, 255, 140)


class _NodeMarker(pg.TargetItem):
    """One draggable fan-curve point. Left-drag moves it (clamped to the
    chart axes by the owning editor via `sigPositionChanged`); left-click
    selects it for keyboard nudging; right-click removes it."""

    def __init__(self, editor: "FanCurveEditor", index: int, pos):
        super().__init__(pos=pos, size=12, symbol="o", movable=True, label=None)
        self.editor = editor
        self.index = index

    def mouseClickEvent(self, ev) -> None:  # noqa: N802 - pyqtgraph override
        if ev.button() == Qt.RightButton:
            ev.accept()
            self.editor._remove_node(self.index)
            return
        if ev.button() == Qt.LeftButton:
            ev.accept()
            self.editor._select_node(self.index)
            return
        super().mouseClickEvent(ev)


class FanCurveEditor(QWidget):
    """pyqtgraph-based fan curve editor talking to tunerd through an
    `IpcBridge`.

    Public state (read by tests and sibling widgets):
      - `points`      -> the current curve, temp-sorted, as [[t, p], ...]
      - `is_valid`     -> whether `points` currently passes
                          `shared.safety.validate_fan_curve`
      - `mode`         -> "auto" | "manual" | "curve"
      - `manual_pwm`   -> the manual-mode pwm percent
      - `apply_button` -> the QPushButton driving `apply()`

    Signals:
      - `applied(object)` -> emitted with the read-back `GpuState` after a
        successful Apply/Revert/Reset.
      - `curve_changed()` -> emitted whenever the edited (not-yet-applied)
        curve or validity changes.
    """

    applied = Signal(object)  # GpuState
    curve_changed = Signal()

    def __init__(self, bridge: IpcBridge, gpu_id: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.bridge = bridge
        self.gpu_id = gpu_id

        self.mode = "curve"
        self.manual_pwm = 50
        self._points: list[list[float]] = [list(p) for p in DEFAULT_CURVE]
        self._nodes: list[_NodeMarker] = []
        self._selected_index: int | None = None
        self.is_valid = True

        # Baseline == the last daemon-confirmed state, restored by Revert().
        self._baseline_mode = self.mode
        self._baseline_pwm = self.manual_pwm
        self._baseline_points = [list(p) for p in self._points]

        self._fan_pwm_min = PWM_AXIS_MIN_PCT
        self._fan_pwm_max = PWM_AXIS_MAX_PCT

        self._build_ui()
        self._rebuild_nodes()
        self._update_validity()

    # -- UI construction ---------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        self.plot_widget = pg.PlotWidget()
        plot_item = self.plot_widget.getPlotItem()
        plot_item.setLabel("bottom", "Temperature", units="\u00b0C")
        plot_item.setLabel("left", "Fan PWM", units="%")
        plot_item.setXRange(TEMP_AXIS_MIN_C, TEMP_AXIS_MAX_C, padding=0.02)
        plot_item.setYRange(PWM_AXIS_MIN_PCT, PWM_AXIS_MAX_PCT, padding=0.05)
        plot_item.showGrid(x=True, y=True, alpha=0.25)
        view_box = plot_item.getViewBox()
        view_box.setLimits(
            xMin=TEMP_AXIS_MIN_C, xMax=TEMP_AXIS_MAX_C, yMin=PWM_AXIS_MIN_PCT, yMax=PWM_AXIS_MAX_PCT
        )
        view_box.setMouseEnabled(x=False, y=False)
        self.plot_widget.scene().sigMouseClicked.connect(self._on_scene_clicked)

        self._curve_line = pg.PlotCurveItem(pen=_LINE_VALID_PEN)
        self.plot_widget.addItem(self._curve_line)

        self._current_marker = pg.ScatterPlotItem(
            size=16, pen=_CURRENT_MARKER_PEN, brush=_CURRENT_MARKER_BRUSH, symbol="t"
        )
        self.plot_widget.addItem(self._current_marker)

        layout.addWidget(self.plot_widget, stretch=1)

        self.status_label = QLabel("Curve valid")
        layout.addWidget(self.status_label)

        controls = QGridLayout()
        controls.addWidget(QLabel("Fan mode:"), 0, 0)
        self.mode_combo = QComboBox()
        self.mode_combo.addItems(["auto", "manual", "curve"])
        self.mode_combo.setCurrentText(self.mode)
        self.mode_combo.currentTextChanged.connect(self._on_mode_changed)
        controls.addWidget(self.mode_combo, 0, 1)

        controls.addWidget(QLabel("Manual PWM:"), 1, 0)
        self.manual_slider = QSlider(Qt.Horizontal)
        self.manual_slider.setRange(int(PWM_AXIS_MIN_PCT), int(PWM_AXIS_MAX_PCT))
        self.manual_slider.setValue(self.manual_pwm)
        self.manual_slider.valueChanged.connect(self._on_manual_slider_changed)
        self.manual_slider.setEnabled(self.mode == "manual")
        controls.addWidget(self.manual_slider, 1, 1)
        self.manual_value_label = QLabel(f"{self.manual_pwm}%")
        controls.addWidget(self.manual_value_label, 1, 2)

        layout.addLayout(controls)

        button_row = QHBoxLayout()
        self.apply_button = QPushButton("Apply")
        self.apply_button.clicked.connect(self.apply)
        self.revert_button = QPushButton("Revert")
        self.revert_button.clicked.connect(self.revert)
        self.reset_button = QPushButton("Reset to firmware")
        self.reset_button.clicked.connect(self.reset_to_firmware)
        button_row.addWidget(self.apply_button)
        button_row.addWidget(self.revert_button)
        button_row.addWidget(self.reset_button)
        layout.addLayout(button_row)

        self.setFocusPolicy(Qt.StrongFocus)

    # -- model <-> daemon ----------------------------------------------

    def refresh(self) -> None:
        """Pull `get_limits`/`get_state` from the daemon and re-seed the
        editor. Safe to call at any time; errors surface via the status
        label rather than raising (offline/disconnected GUI state)."""
        self.bridge.call(METHOD_GET_LIMITS, {"gpu": self.gpu_id}, self._on_limits_loaded, self._on_load_error)
        self.bridge.call(METHOD_GET_STATE, {"gpu": self.gpu_id}, self._on_state_loaded, self._on_load_error)

    def set_gpu(self, gpu_id: str) -> None:
        """Switch this editor over to a different GPU (docs body: "ensure
        the gpu selector switches every widget"): re-seeds limits/state for
        the new gpu from scratch."""
        if gpu_id == self.gpu_id:
            return
        self.gpu_id = gpu_id
        self.refresh()

    def on_state_changed(self, state: GpuState) -> None:
        """Public slot for `IpcBridge.state` (`state_changed` notifications,
        including watchdog-driven mutations): keeps the mode display current
        even when the change originated outside this editor."""
        if state.gpu != self.gpu_id:
            return
        self._absorb_state(state)

    def _on_limits_loaded(self, limits: dict) -> None:
        fan_range = limits.get("fan_pwm_pct") or {}
        self._fan_pwm_min = float(fan_range.get("min", PWM_AXIS_MIN_PCT))
        self._fan_pwm_max = float(fan_range.get("max", PWM_AXIS_MAX_PCT))

    def _on_state_loaded(self, state: dict) -> None:
        self._absorb_state(state)

    def _on_load_error(self, message: str) -> None:
        self.status_label.setText(f"could not load fan state: {message}")

    def _absorb_state(self, state_dict: dict) -> None:
        """Adopt a daemon-confirmed GpuState as the new baseline and
        working model (docs/ARCHITECTURE.md: no widget stores a value the
        daemon did not confirm)."""
        state = GpuState.from_dict(state_dict) if not isinstance(state_dict, GpuState) else state_dict
        fan = state.fan
        self.mode = fan.mode
        if fan.mode == "manual" and fan.pwm_pct is not None:
            self.manual_pwm = int(fan.pwm_pct)
        if fan.curve:
            self._points = [list(p) for p in fan.curve]
        elif not self._points:
            self._points = [list(p) for p in DEFAULT_CURVE]

        self._baseline_mode = self.mode
        self._baseline_pwm = self.manual_pwm
        self._baseline_points = [list(p) for p in self._points]

        self.mode_combo.blockSignals(True)
        self.mode_combo.setCurrentText(self.mode)
        self.mode_combo.blockSignals(False)
        self.manual_slider.blockSignals(True)
        self.manual_slider.setValue(self.manual_pwm)
        self.manual_slider.blockSignals(False)
        self.manual_slider.setEnabled(self.mode == "manual")
        self.manual_value_label.setText(f"{self.manual_pwm}%")

        self._rebuild_nodes()
        self._update_validity()
        self.applied.emit(state)

    # -- telemetry -------------------------------------------------------

    def update_telemetry(self, sample: TelemetrySample) -> None:
        """Public slot-like hook: move the live temp/pwm marker from a
        `TelemetrySample`. Connect to `IpcBridge.telemetry` filtered to this
        GPU, or call directly."""
        if sample.gpu != self.gpu_id or not sample.awake:
            self._current_marker.setData([], [])
            return
        junction = sample.temp_c.junction
        pwm = sample.fan_pwm_pct
        if junction is None or pwm is None:
            self._current_marker.setData([], [])
            return
        self._current_marker.setData([junction], [pwm])

    def on_watchdog_event(self, event: dict) -> None:
        """Public slot: surface a `watchdog` notification (thermal
        emergency / driver reset / recovered) in the mode display so the
        user sees why the fan mode may have changed out from under them
        (docs body: "connect watchdog notifications ... to the fan
        editor's mode display"). A following `state_changed` notification
        (handled by `on_state_changed`) re-seeds the actual mode/curve."""
        if event.get("gpu") != self.gpu_id:
            return
        self.status_label.setText(f"watchdog: {event.get('event')} \u2014 {event.get('detail', '')}")

    # -- node model --------------------------------------------------------

    @property
    def points(self) -> list[list[float]]:
        """The current curve, sorted by temperature (the shape sent to
        `set_fan_curve` and validated against `shared.safety`)."""
        return sorted((list(p) for p in self._points), key=lambda p: p[0])

    def _rebuild_nodes(self) -> None:
        for node in self._nodes:
            self.plot_widget.removeItem(node)
        self._nodes = []
        for i, (temp, pwm) in enumerate(self._points):
            node = _NodeMarker(self, i, (temp, pwm))
            node.sigPositionChanged.connect(self._make_move_handler(node))
            self.plot_widget.addItem(node)
            self._nodes.append(node)
        self._selected_index = None
        self._redraw()

    def _make_move_handler(self, node: _NodeMarker):
        def _handler(_node: _NodeMarker) -> None:
            self._on_node_moved(node)

        return _handler

    def _on_node_moved(self, node: _NodeMarker) -> None:
        pos = node.pos()
        temp = safety.clamp(float(pos[0]), TEMP_AXIS_MIN_C, TEMP_AXIS_MAX_C)
        pwm = safety.clamp(float(pos[1]), self._fan_pwm_min, self._fan_pwm_max)
        if (temp, pwm) != (pos[0], pos[1]):
            node.setPos(temp, pwm)  # no-op if already equal; avoids recursion
        self._points[node.index] = [temp, pwm]
        self._selected_index = node.index
        self._redraw()
        self._update_validity()

    def _select_node(self, index: int) -> None:
        self._selected_index = index
        self._redraw()

    def _remove_node(self, index: int) -> None:
        if len(self._points) <= safety.FAN_CURVE_MIN_POINTS:
            self.status_label.setText(f"a curve needs at least {safety.FAN_CURVE_MIN_POINTS} points")
            return
        del self._points[index]
        self._rebuild_nodes()
        self._update_validity()

    def _add_node(self, temp: float, pwm: float) -> None:
        temp = safety.clamp(temp, TEMP_AXIS_MIN_C, TEMP_AXIS_MAX_C)
        pwm = safety.clamp(pwm, self._fan_pwm_min, self._fan_pwm_max)
        self._points.append([temp, pwm])
        self._rebuild_nodes()
        self._selected_index = len(self._points) - 1
        self._update_validity()

    def _on_scene_clicked(self, ev) -> None:
        if not ev.double():
            return
        view_box = self.plot_widget.getPlotItem().getViewBox()
        scene_pos = ev.scenePos()
        if not self.plot_widget.getPlotItem().sceneBoundingRect().contains(scene_pos):
            return
        data_pos = view_box.mapSceneToView(scene_pos)
        self._add_node(data_pos.x(), data_pos.y())

    # -- keyboard nudge ----------------------------------------------------

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if self._selected_index is None or self._selected_index >= len(self._points):
            super().keyPressEvent(event)
            return
        step = NUDGE_STEP_LARGE if event.modifiers() & Qt.ShiftModifier else NUDGE_STEP
        temp, pwm = self._points[self._selected_index]
        if event.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            self._remove_node(self._selected_index)
            event.accept()
            return
        if event.key() == Qt.Key_Left:
            temp -= step
        elif event.key() == Qt.Key_Right:
            temp += step
        elif event.key() == Qt.Key_Up:
            pwm += step
        elif event.key() == Qt.Key_Down:
            pwm -= step
        else:
            super().keyPressEvent(event)
            return
        temp = safety.clamp(temp, TEMP_AXIS_MIN_C, TEMP_AXIS_MAX_C)
        pwm = safety.clamp(pwm, self._fan_pwm_min, self._fan_pwm_max)
        self._points[self._selected_index] = [temp, pwm]
        self._nodes[self._selected_index].setPos(temp, pwm)
        self._redraw()
        self._update_validity()
        event.accept()

    # -- validity + drawing -------------------------------------------------

    def _update_validity(self) -> None:
        try:
            safety.validate_fan_curve(self.points)
            self.is_valid = True
            self.status_label.setText("Curve valid")
        except JsonRpcError as exc:
            self.is_valid = False
            self.status_label.setText(f"Invalid curve: {exc.message}")
        self._redraw()
        needs_curve = self.mode == "curve"
        self.apply_button.setEnabled(not needs_curve or self.is_valid)
        self.curve_changed.emit()

    def _redraw(self) -> None:
        pen = _VALID_PEN if self.is_valid else _INVALID_PEN
        brush = _VALID_BRUSH if self.is_valid else _INVALID_BRUSH
        line_pen = _LINE_VALID_PEN if self.is_valid else _LINE_INVALID_PEN
        for i, node in enumerate(self._nodes):
            node.setPen(_SELECTED_PEN if i == self._selected_index else pen)
            node.setBrush(brush)
        sorted_points = self.points
        if sorted_points:
            xs = [p[0] for p in sorted_points]
            ys = [p[1] for p in sorted_points]
            self._curve_line.setData(xs, ys, pen=line_pen)
        else:
            self._curve_line.setData([], [])

    # -- mode / manual pwm ---------------------------------------------

    def _on_mode_changed(self, mode: str) -> None:
        self.mode = mode
        self.manual_slider.setEnabled(mode == "manual")
        self._update_validity()

    def _on_manual_slider_changed(self, value: int) -> None:
        self.manual_pwm = int(safety.clamp_fan_pwm_pct(value))
        self.manual_value_label.setText(f"{self.manual_pwm}%")

    # -- Apply / Revert / Reset ---------------------------------------------

    def apply(self) -> None:
        if self.mode == "curve" and not self.is_valid:
            return
        self.apply_button.setEnabled(False)
        if self.mode == "curve":
            self.bridge.call(
                METHOD_SET_FAN_CURVE,
                {"gpu": self.gpu_id, "points": self.points},
                self._on_curve_set,
                self._on_apply_error,
            )
        else:
            self._apply_fan_mode()

    def _on_curve_set(self, _state: dict) -> None:
        self._apply_fan_mode()

    def _apply_fan_mode(self) -> None:
        params: dict = {"gpu": self.gpu_id, "mode": self.mode}
        if self.mode == "manual":
            params["pwm_pct"] = self.manual_pwm
        self.bridge.call(METHOD_SET_FAN_MODE, params, self._on_apply_result, self._on_apply_error)

    def _on_apply_result(self, state_dict: dict) -> None:
        self._absorb_state(state_dict)

    def _on_apply_error(self, message: str) -> None:
        self.status_label.setText(f"apply failed: {message}")
        self._update_validity()

    def revert(self) -> None:
        self.mode = self._baseline_mode
        self.manual_pwm = self._baseline_pwm
        self._points = [list(p) for p in self._baseline_points]
        self.mode_combo.blockSignals(True)
        self.mode_combo.setCurrentText(self.mode)
        self.mode_combo.blockSignals(False)
        self.manual_slider.blockSignals(True)
        self.manual_slider.setValue(self.manual_pwm)
        self.manual_slider.blockSignals(False)
        self.manual_slider.setEnabled(self.mode == "manual")
        self.manual_value_label.setText(f"{self.manual_pwm}%")
        self._rebuild_nodes()
        self._update_validity()

    def reset_to_firmware(self) -> None:
        self.bridge.call(METHOD_RESET_DEFAULTS, {"gpu": self.gpu_id}, self._on_apply_result, self._on_apply_error)

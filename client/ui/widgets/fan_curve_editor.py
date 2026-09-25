"""Fan curve editor widget: a pyqtgraph canvas with draggable curve nodes,
a mode selector (auto/manual/curve), and Apply/Revert/Reset controls.

The layout inverts the old one (docs/UI-REDESIGN-SPEC-2026-09-09.md sec 6):
state first, curve second, chart chrome last. It used to spend about
three-quarters of its area on a fan-curve chart with ten labelled Y
gridlines, eleven X gridlines and axis titles, for a curve with five control
points, while the actual speed the fan was turning appeared nowhere. Now the
page opens with the measured state (pwm %, rpm, junction temperature, each
with its own read-back verification), then the curve with its chrome cut
hard, then a left-aligned apply row sized to its content, with `Reset to
firmware` as a text button rather than a peer of `Apply`.

Follows docs/ARCHITECTURE.md "Every control -> IPC call -> read-back
GpuState updates the widgets. No widget stores a value the daemon did not
confirm." The model shown on screen is provisional (editable) until Apply
succeeds; a successful Apply/Revert/Reset always re-seeds the model from
the daemon's read-back `GpuState`.

Curve validation reuses `shared.safety.validate_fan_curve` directly so the
exact SAFETY.md S1 rules (>= 2 points, strictly increasing temps in
0..110C, non-decreasing pwm, >=90C points >= 80% pwm) are enforced
identically to the daemon.

A 0 in a curve is still a real value in this editor: it is accepted, kept
through every clamp, and never silently raised, because a 0 is a deliberate
request rather than an out-of-range number. What this page will not do is
pretend the card can hold one: measured 2026-09-14 on this machine, the
kernel refuses an OD fan-curve write containing pwm=0 with EINVAL and the
table's own floor is 30 %. True 0 RPM is firmware-owned — below the engage
threshold (FAN_ENGAGE_C, the owner's 35 C rule) the daemon leaves the fan
table with the firmware, which is what stops the fan. So the region below the
threshold is labelled as firmware's rather than faked as a 0 table point,
a curve that contains a 0 is sent as-is and refused by the daemon with a
message that says exactly that, and the editor does not infer a stopped fan
from a curve: the RPM read-back says what the device did. The one place a
stopped fan is stated is when the daemon accounts for it - the card is
runtime-suspended and its fan gate reports the OD table with the firmware - and
then it is stated as that state ("stopped", with the reason), never as a
fabricated 0 rpm reading and never as the dash placeholder that means "nothing
was read".

The curve this editor seeds follows the same mechanism: `DEFAULT_CURVE` opens
at the engage temperature with the lowest pwm the table accepts (30 %) and
holds no 0, because a first-time user's curve must be one the card can
actually take.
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
from shared.fan_presets import FAN_POLICY_STOCK, fan_policy_fan_dict, fan_policy_names
from shared.protocol import (
    FAN_CONTROL_CURVE,
    FAN_CONTROL_FIRMWARE,
    GpuState,
    JsonRpcError,
    METHOD_GET_LIMITS,
    METHOD_GET_STATE,
    METHOD_RESET_DEFAULTS,
    METHOD_SET_FAN_CURVE,
    METHOD_SET_FAN_MODE,
    RUNTIME_PM_SUSPENDED,
    TelemetrySample,
    verification_stamp,
)

from ...ipc_client import IpcBridge
from .. import tokens
from ..errors import describe_failure
from ..primitives import Card, HeroValue, KeyRow, Verification, acknowledgement_line, repolish
from ..accessibility import name_control, set_status_text, set_tab_chain

log = logging.getLogger("client.ui.fan_curve_editor")

#: Chart axis bounds (docs/ARCHITECTURE.md widget summary: "temp (0..110 C)
#: x pwm (0..100 %) axes").
TEMP_AXIS_MIN_C = float(safety.FAN_CURVE_TEMP_MIN_C)
TEMP_AXIS_MAX_C = float(safety.FAN_CURVE_TEMP_MAX_C)
PWM_AXIS_MIN_PCT = float(safety.FAN_PWM_MIN_PCT)
PWM_AXIS_MAX_PCT = float(safety.FAN_PWM_MAX_PCT)

#: The pwm floor this editor enforces on a curve point and on the manual
#: control: 0. A 0 is a deliberate request, not a missing or unset value, so
#: nothing here silently raises it. This is deliberately NOT
#: `Limits.fan_pwm_pct.min`: that reports a driver range for manual pwm, and
#: adopting it as a curve floor is exactly how a 0 gets silently raised back
#: to a floor. See `_on_limits_loaded`. What the *card's table* can hold is a
#: different fact, stated below and enforced by the daemon (which refuses a
#: 0 point with a specific message rather than altering it).
CURVE_PWM_MIN_PCT = float(safety.FAN_PWM_MIN_PCT)

#: The temperature at or below which the fan is firmware-owned, °C: the
#: daemon's engage threshold. Below it the fan table is left with the
#: firmware, whose own automatic mode reaches true 0 RPM at idle; at/above it
#: the configured curve is committed. This is the mechanism the below-35 C
#: no-spin region is expressed with, because the card's table cannot hold a
#: pwm of 0 (measured 2026-09-14: the kernel refuses a 0 point with EINVAL and
#: the table's floor is 30 %).
FIRMWARE_OWNED_MAX_C = float(safety.FAN_ENGAGE_C)

#: The firmware-owned region, in the page's own words. Shown under the curve
#: so the missing low-temperature points are explained instead of faked.
FIRMWARE_OWNED_NOTE = (
    f"below {FIRMWARE_OWNED_MAX_C:g} \u00b0C the firmware owns the fan: true 0 RPM at idle."
    f" The card's table cannot hold a 0 point (the kernel refuses it), so this"
    f" region is not a curve value \u2014 it is the table being left to the firmware"
    f" until the junction reaches {FIRMWARE_OWNED_MAX_C:g} \u00b0C."
)

#: A curve to seed a fresh editor when the daemon has no curve on file yet
#: (fan.mode != "curve" or fan.curve is None). Built from shared.profiles'
#: "Balanced" shape, made committable on this card: it opens at the engage
#: temperature (35 C) with the lowest pwm the table accepts (30 %), holds no
#: 0 (the table cannot take one - the <=35 C no-spin region is firmware-owned),
#: keeps Balanced's mid/top values, has strictly increasing temps and
#: non-decreasing pwm, and its 90 C point satisfies the >=90 C/>=80 % rule.
DEFAULT_CURVE = [[35.0, 30.0], [50.0, 35.0], [65.0, 50.0], [80.0, 70.0], [90.0, 85.0]]

#: Keyboard nudge step, in curve units (deg C for temp, % for pwm).
NUDGE_STEP = 1.0
NUDGE_STEP_LARGE = 5.0

#: Curve colours. The curve itself takes ACCENT, not green: green now means
#: "verified" (spec sec 2), and one colour gets one meaning. An invalid curve
#: is the one case that is a genuine error, so it takes ERR.
_VALID_PEN = pg.mkPen(tokens.ACCENT, width=2)
_VALID_BRUSH = pg.mkBrush(255, 106, 0, 220)
_INVALID_PEN = pg.mkPen(tokens.ERR, width=2)
_INVALID_BRUSH = pg.mkBrush(248, 113, 113, 220)
_SELECTED_PEN = pg.mkPen(255, 210, 90, width=3)
_LINE_VALID_PEN = pg.mkPen(tokens.ACCENT, width=2)
_LINE_INVALID_PEN = pg.mkPen(tokens.ERR, width=2, style=Qt.DashLine)
#: The live-position marker is a position, not a state, so it takes neither
#: of the state colours.
_CURRENT_MARKER_PEN = pg.mkPen(tokens.TEXT_DIM, width=2)
_CURRENT_MARKER_BRUSH = pg.mkBrush(183, 188, 199, 140)

#: A floor on the curve canvas' height, so a short window scrolls or squeezes
#: the surrounding controls rather than collapsing the thing being edited.
MIN_CURVE_HEIGHT = 140

#: The fan, when the card is asleep and the OD fan table is with the firmware.
#: On this card that means the fan is stopped, and the page can say so: it is a
#: fact about the power state, not a reading. It is stated as a word rather
#: than as a 0 rpm reading, because nothing was read, and it is stated at all
#: because the one state this page exists to show - the fan stopped - used to
#: render as the same dash placeholder as "no reading" (card t_204d004a).
FAN_STOPPED_WORD = "stopped"
FAN_STOPPED_CAPTION = "card asleep - the fan table is with the firmware"
FAN_STOPPED_TOOLTIP = (
    "The card is runtime-suspended and the daemon has released the OD fan "
    "table to the firmware, so nothing here is driving the fan and it is "
    "stopped. The fan's speed is not read while the card is down: stopped is "
    "the state, not a measurement of 0 rpm."
)

#: The live state, shown beside the configured mode (card comment 2026-09-15:
#: "the app is reporting the configured mode, not what the card is doing right
#: now"). The configured mode answers "what did I ask for"; these answer "who
#: is driving the fan at this moment", which is the question the mode row is
#: read for.
MODE_LIVE_DRIVING = "driving the fan"
#: Placeholder entry of the policy selector: no policy loaded, the editor is
#: showing whatever the daemon last confirmed.
POLICY_NONE_TEXT = "(none)"
MODE_LIVE_RELEASED = (
    f"released below {FIRMWARE_OWNED_MAX_C:g} \u00b0C (firmware in control)"
)

#: What the Apply button says when the card is asleep. The page really does
#: wake the card for the write (the daemon resumes it and lets it sleep again),
#: so the button is not asking a question: it is saying what pressing it does.
APPLY_WAKE_TEXT = "Wake and apply"
APPLY_WAKE_TOOLTIP = (
    "The card is asleep. This wakes it to apply the change, then lets it "
    "sleep again."
)

#: The cut chart chrome (spec sec 6): two Y labels instead of ten, X labels
#: only at the actual control points. `%` and `°C` move onto the tick labels,
#: so the axis titles can go.
PWM_TICK_VALUES = (0.0, 50.0, 100.0)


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
        self.setObjectName("FanCurveEditor")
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

        self._fan_pwm_max = PWM_AXIS_MAX_PCT

        #: The curve's own sec 4 state. Starts unverified: nothing has been
        #: read back for this widget yet, and an unverified value must never
        #: render as a current one.
        self.verification = Verification.unverified()
        #: The last daemon-confirmed state, or None before the first one.
        self._last_state: GpuState | None = None
        #: Whether the daemon last reported the card runtime-suspended. Drives
        #: the Apply button's words, so the page says it will wake the card
        #: instead of letting the user find out from a refusal.
        self._asleep = False
        #: Who the daemon says is driving the fan right now (`fan_control` on
        #: its telemetry), or None when it has not said. The configured mode
        #: alone cannot answer that question, which is what the mode row is
        #: read for.
        self._fan_control: str | None = None
        # A target switch invalidates both the displayed draft and in-flight
        # callbacks from the previous GPU.
        self._request_generation = 0
        self._target_loading = False
        # Initial draft editing remains available; a GPU switch explicitly
        # waits for both read-backs before it can apply to the new target.
        self._target_state_loaded = True
        self._target_limits_loaded = True
        self._fan_limit_error: str | None = None

        self._build_ui()
        self._rebuild_nodes()
        self._update_validity()

    # -- UI construction ---------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(tokens.SPACE_2, tokens.SPACE_2, tokens.SPACE_2, tokens.SPACE_2)
        layout.setSpacing(tokens.CARD_GAP)

        # -- the card's state, first (spec sec 6) --------------------------
        #: The page used to show a curve and the word "Curve valid" and never
        #: say how fast the fan was actually turning. These three are the
        #: measured state, each with its own read-back verification, and each
        #: captioned with the thing it measures: this card reports junction,
        #: edge and memory temperatures, so a bare `61 °C` would be ambiguous.
        self.pwm_hero = HeroValue(
            "%", label="fan output (PWM)", minimum=PWM_AXIS_MIN_PCT, maximum=PWM_AXIS_MAX_PCT, with_bar=True
        )
        self.rpm_hero = HeroValue("rpm", label="fan speed (RPM)", minimum=0.0, maximum=4000.0)
        self.junction_hero = HeroValue(
            "\u00b0C", label="junction temperature", minimum=TEMP_AXIS_MIN_C, maximum=TEMP_AXIS_MAX_C
        )
        state_row = QHBoxLayout()
        state_row.setContentsMargins(0, 0, 0, 0)
        state_row.setSpacing(tokens.SECTION_GAP)
        for hero in (self.pwm_hero, self.rpm_hero, self.junction_hero):
            state_row.addWidget(hero, 1)
        layout.addLayout(state_row)

        #: The curve itself is a tunable, so it carries the same sec 4
        #: verification treatment as the sliders do.
        self.verify_label = QLabel(Verification.unverified().text)
        self.verify_label.setObjectName("VerificationLine")
        self.verify_label.setWordWrap(True)
        layout.addWidget(self.verify_label)

        #: A tight mode/curve summary, so the two facts the chart cannot state
        #: in a glance (the mode in force and how many points are in play).
        #: The rows hug their content rather than sharing the width: a
        #: right-aligned value on a half-width row reads as a second column.
        self.mode_row = KeyRow("mode")
        self.curve_row = KeyRow("fan curve")
        summary = QHBoxLayout()
        summary.setContentsMargins(0, 0, 0, 0)
        summary.setSpacing(tokens.SECTION_GAP)
        summary.addWidget(self.mode_row)
        summary.addWidget(self.curve_row)
        summary.addStretch(1)
        layout.addLayout(summary)

        # -- the curve, with its chrome cut hard ---------------------------
        curve_card = Card("Curve", dense=True)
        self.curve_card = curve_card
        self.plot_widget = pg.PlotWidget()
        plot_item = self.plot_widget.getPlotItem()
        #: No axis titles: the units ride on the tick labels themselves, and
        #: X labels appear only at the actual control points (spec sec 6).
        self.plot_widget.setBackground(tokens.BG_SUNKEN)
        plot_item.setXRange(TEMP_AXIS_MIN_C, TEMP_AXIS_MAX_C, padding=0.02)
        plot_item.setYRange(PWM_AXIS_MIN_PCT, PWM_AXIS_MAX_PCT, padding=0.05)
        plot_item.showGrid(x=True, y=True, alpha=0.15)
        view_box = plot_item.getViewBox()
        view_box.setLimits(
            xMin=TEMP_AXIS_MIN_C, xMax=TEMP_AXIS_MAX_C, yMin=PWM_AXIS_MIN_PCT, yMax=PWM_AXIS_MAX_PCT
        )
        view_box.setMouseEnabled(x=False, y=False)
        #: A floor so the curve stays editable in a short window rather than
        #: collapsing to a sliver.
        self.plot_widget.setMinimumHeight(MIN_CURVE_HEIGHT)
        self.plot_widget.scene().sigMouseClicked.connect(self._on_scene_clicked)

        self._curve_line = pg.PlotCurveItem(pen=_LINE_VALID_PEN)
        self.plot_widget.addItem(self._curve_line)

        self._current_marker = pg.ScatterPlotItem(
            size=16, pen=_CURRENT_MARKER_PEN, brush=_CURRENT_MARKER_BRUSH, symbol="t"
        )
        self.plot_widget.addItem(self._current_marker)

        #: The engage threshold is stated in words under the chart, not as a
        #: chart item: a plain QLabel is the safe expression (an extra
        #: pyqtgraph item in the scene was measured to tip this suite's Qt
        #: lifetime into a segfault under a full run), and the chart already
        #: shows the boundary honestly - the curve simply starts at the
        #: threshold with the lowest pwm the table accepts, because there is no
        #: 0 table point that region could hold.
        curve_card.body.addWidget(self.plot_widget, 1)
        layout.addWidget(curve_card, 1)

        #: The mechanism behind the region the chart has no curve for: stated,
        #: not faked as a 0 table point (see FIRMWARE_OWNED_NOTE).
        self.firmware_note = QLabel(FIRMWARE_OWNED_NOTE)
        self.firmware_note.setWordWrap(True)
        self.firmware_note.setToolTip(
            "The fan table on this card cannot hold pwm 0: the kernel refuses a 0 "
            "fan-curve point. The daemon leaves the table with the firmware below "
            "the engage threshold, which is how the fan actually reaches 0 RPM."
        )
        layout.addWidget(self.firmware_note)

        self.status_label = QLabel("Curve valid")
        layout.addWidget(self.status_label)

        controls = QGridLayout()
        controls.addWidget(QLabel("Fan mode:"), 0, 0)
        self.mode_combo = QComboBox()
        self.mode_combo.addItems(["auto", "manual", "curve"])
        self.mode_combo.setCurrentText(self.mode)
        self.mode_combo.currentTextChanged.connect(self._on_mode_changed)
        controls.addWidget(self.mode_combo, 0, 1)

        # -- named policies (AI-first 1.0, Task 5) --------------------------
        # A policy is a *request*: selecting one loads its shape into the
        # editor, and the fan only becomes "current" once Apply round-trips
        # through the daemon and the read-back is absorbed below.
        controls.addWidget(QLabel("Policy:"), 1, 0)
        self.policy_combo = QComboBox()
        self.policy_combo.addItem(POLICY_NONE_TEXT)
        self.policy_combo.addItems(list(fan_policy_names()))
        self.policy_combo.setToolTip(
            "Load a named fan policy into the editor. Nothing reaches the "
            "card until Apply confirms it against the daemon read-back."
        )
        self.policy_combo.currentTextChanged.connect(self._on_policy_selected)
        controls.addWidget(self.policy_combo, 1, 1)

        controls.addWidget(QLabel("Manual PWM:"), 2, 0)
        self.manual_slider = QSlider(Qt.Horizontal)
        self.manual_slider.setRange(int(CURVE_PWM_MIN_PCT), int(PWM_AXIS_MAX_PCT))
        self.manual_slider.setValue(self.manual_pwm)
        self.manual_slider.valueChanged.connect(self._on_manual_slider_changed)
        self.manual_slider.setEnabled(self.mode == "manual")
        controls.addWidget(self.manual_slider, 2, 1)
        self.manual_value_label = QLabel(f"{self.manual_pwm}%")
        controls.addWidget(self.manual_value_label, 2, 2)

        layout.addLayout(controls)

        #: Left-aligned and sized to content, with `Reset to firmware` as a
        #: text button: it used to be a full-width peer of `Apply`, which made
        #: the most destructive action as prominent as the primary one.
        button_row = QHBoxLayout()
        button_row.setContentsMargins(0, 0, 0, 0)
        button_row.setSpacing(tokens.SPACE_2)
        self.apply_button = QPushButton("Apply")
        self.apply_button.setObjectName("AccentButton")
        self.apply_button.clicked.connect(self.apply)
        self.revert_button = QPushButton("Revert")
        self.revert_button.clicked.connect(self.revert)
        self.reset_button = QPushButton("Reset to firmware")
        self.reset_button.setObjectName("TextButton")
        self.reset_button.clicked.connect(self.reset_to_firmware)
        button_row.addWidget(self.apply_button)
        button_row.addWidget(self.revert_button)
        button_row.addWidget(self.reset_button)
        button_row.addStretch(1)
        layout.addLayout(button_row)

        #: The acknowledgement sits directly under the buttons that produced
        #: it and stays there until the next apply (spec sec 4.4).
        self.ack_label = QLabel("")
        self.ack_label.setObjectName("VerificationLine")
        self.ack_label.setWordWrap(True)
        self.ack_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.ack_label.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        layout.addWidget(self.ack_label)

        self.setFocusPolicy(Qt.StrongFocus)
        name_control(self, "Fan curve editor", "Edit requested fan curve points for the selected GPU")
        name_control(self.plot_widget, "Fan curve graph", "Shows the requested temperature and PWM control points")
        self.plot_widget.viewport().setFocusPolicy(Qt.FocusPolicy.NoFocus)
        for widget, name, description in (
            (self.mode_combo, "Fan mode", "Choose firmware, manual PWM, or curve control"),
            (self.policy_combo, "Fan policy", "Load a named policy as an unapplied fan request"),
            (self.manual_slider, "Manual fan PWM", "Set requested manual fan output percentage"),
            (self.apply_button, "Apply fan settings", "Apply requested fan settings through the daemon"),
            (self.revert_button, "Revert fan edits", "Restore the last daemon-confirmed fan settings"),
            (self.reset_button, "Return fan to firmware control", "Ask the daemon to release fan control to firmware"),
        ):
            name_control(widget, name, description)
        name_control(self.mode_combo.view(), "Fan mode choices", "Choose firmware, manual, or curve control")
        name_control(self.policy_combo.view(), "Fan policy choices", "Choose a named policy to load as a request")
        self.verify_label.setAccessibleName("Fan verification status")
        self.status_label.setAccessibleName("Fan curve validity")
        self.ack_label.setAccessibleName("Fan apply receipt")
        for label in (self.verify_label, self.status_label, self.ack_label):
            set_status_text(label, label.text())
        self._update_action_descriptions()
        set_tab_chain(
            self, self.mode_combo, self.policy_combo, self.manual_slider,
            self.apply_button, self.revert_button, self.reset_button, self.ack_label,
        )

    def _update_action_descriptions(self) -> None:
        target = f"GPU {self.gpu_id}"
        point = "Use Home or End to select a curve point"
        if self._selected_index is not None and self._selected_index < len(self._points):
            temp, pwm = self._points[self._selected_index]
            point = f"point {self._selected_index + 1}: {temp:g} °C, {pwm:g}% PWM"
        self.setAccessibleDescription(
            f"Edit requested fan curve points for {target}; {point}. "
            "Page Up or Down selects a point; arrows adjust it; Escape reverts edits"
        )
        self.manual_slider.setAccessibleDescription(f"Set requested manual PWM for {target}; mode {self.mode}")
        action = "Wake and apply" if self._asleep else "Apply"
        self.apply_button.setAccessibleDescription(f"{action} {self.mode} fan settings to {target} through the daemon")
        self.revert_button.setAccessibleDescription(f"Restore last daemon-confirmed fan settings for {target}")
        self.reset_button.setAccessibleDescription(f"Return fan on {target} to firmware control")

    # -- verification state (spec sec 4) ------------------------------------

    def set_verification(self, verification: Verification) -> None:
        """Render the curve's own sec 4 state."""
        self.verification = verification
        set_status_text(self.verify_label, verification.text)
        self.verify_label.setAccessibleDescription(verification.text)
        self.verify_label.setProperty("state", verification.state.value)
        repolish(self.verify_label)

    def verification_text(self) -> str:
        return self.verify_label.text()

    def acknowledgement_text(self) -> str:
        return self.ack_label.text()

    def set_disconnected(self, _reason: str = "") -> None:
        """Slot for `IpcBridge.disconnected`: with no daemon the curve's
        read-back cannot be current."""
        self.set_verification(Verification.disconnected())

    def _apply_axis_ticks(self) -> None:
        """Two Y labels and one X label per control point, with the units
        moved onto the labels so the axis titles can go (spec sec 6)."""
        plot_item = self.plot_widget.getPlotItem()
        plot_item.getAxis("left").setTicks(
            [[(value, f"{value:.0f} %") for value in PWM_TICK_VALUES]]
        )
        plot_item.getAxis("bottom").setTicks(
            [[(temp, f"{temp:.0f} \u00b0C") for temp, _pwm in self.points]]
        )

    def _update_summary(self) -> None:
        """The mode in force, the live fan state beside it, and the curve's
        point count, as key rows."""
        self.mode_row.set_text(self._mode_text())
        count = len(self._points)
        plural = "point" if count == 1 else "points"
        state = "valid" if self.is_valid else "invalid"
        self.curve_row.set_text(f"{count} {plural}, {state}")

    def _mode_text(self) -> str:
        """The configured mode, and - in curve mode - who is driving the fan.

        The configured mode alone is the answer to "what did I ask for", not to
        "is my curve driving the fan or is the firmware?", which is the question
        this row gets read for. While a curve is configured the daemon reports
        which side of the engage gate the fan table is on, and the row carries
        it; in auto and manual mode there is no gate to report (the configured
        mode is what the card is doing), so the row stays as it was. Nothing is
        appended when the daemon has not said: an unstated live state is left
        off rather than guessed at.
        """
        if self.mode != "curve":
            return self.mode
        if self._fan_control == FAN_CONTROL_CURVE:
            return f"{self.mode} - {MODE_LIVE_DRIVING}"
        if self._fan_control == FAN_CONTROL_FIRMWARE:
            return f"{self.mode} - {MODE_LIVE_RELEASED}"
        return self.mode

    def _sync_apply_button(self) -> None:
        """Say on the button what Apply is about to do to a sleeping card.

        Every request this page sends asks the daemon to wake the card
        (`_mutation_params`), so on a card the daemon reports suspended the
        button says so. It is not a second confirmation step, and the apply is
        not withheld: the page does exactly what the button says.
        """
        if self._asleep:
            self.apply_button.setText(APPLY_WAKE_TEXT)
            self.apply_button.setToolTip(APPLY_WAKE_TOOLTIP)
            self.apply_button.setAccessibleDescription(
                f"Wake GPU {self.gpu_id} and apply {self.mode} fan settings through the daemon"
            )
            return
        self.apply_button.setText("Apply")
        self.apply_button.setToolTip("")
        self._update_action_descriptions()

    # -- model <-> daemon ----------------------------------------------

    def refresh(self) -> None:
        """Pull `get_limits`/`get_state` from the daemon and re-seed the
        editor. Safe to call at any time; errors surface via the status
        label rather than raising (offline/disconnected GUI state)."""
        self._request_generation += 1
        generation = self._request_generation
        gpu_id = self.gpu_id
        current = lambda: generation == self._request_generation and gpu_id == self.gpu_id
        self.bridge.call(
            METHOD_GET_LIMITS, {"gpu": gpu_id},
            lambda limits: self._on_limits_loaded(limits) if current() else None,
            lambda message: self._on_load_error(message) if current() else None,
        )
        self.bridge.call(
            METHOD_GET_STATE, {"gpu": gpu_id},
            lambda state: self._on_state_loaded(state) if current() else None,
            lambda message: self._on_load_error(message) if current() else None,
        )

    def set_gpu(self, gpu_id: str) -> None:
        """Switch this editor over to a different GPU (docs body: "ensure
        the gpu selector switches every widget"): re-seeds limits/state for
        the new gpu from scratch."""
        if gpu_id == self.gpu_id:
            return
        self.gpu_id = gpu_id
        self._target_loading = True
        self._target_state_loaded = False
        self._target_limits_loaded = False
        self._fan_limit_error = None
        self._last_state = None
        self._asleep = False
        self._fan_control = None
        self._fan_pwm_max = PWM_AXIS_MAX_PCT
        self.mode = "curve"
        self.manual_pwm = 50
        self._points = []
        self._selected_index = None
        self._baseline_mode = self.mode
        self._baseline_pwm = self.manual_pwm
        self._baseline_points = [list(point) for point in self._points]
        self.mode_combo.blockSignals(True)
        self.mode_combo.setCurrentText(self.mode)
        self.mode_combo.blockSignals(False)
        self.policy_combo.blockSignals(True)
        self.policy_combo.setCurrentIndex(0)
        self.policy_combo.blockSignals(False)
        self.manual_slider.blockSignals(True)
        self.manual_slider.setValue(self.manual_pwm)
        self.manual_slider.blockSignals(False)
        self.manual_value_label.setText("--")
        for control in (self.mode_combo, self.policy_combo, self.manual_slider,
                        self.apply_button, self.revert_button, self.reset_button):
            control.setEnabled(False)
        set_status_text(self.ack_label, "")
        self.ack_label.setToolTip("")
        self.set_verification(Verification.unverified())
        for hero in (self.pwm_hero, self.rpm_hero, self.junction_hero):
            hero.set_value(None)
            hero.set_verification(Verification.unverified())
        self._current_marker.setData([], [])
        self._rebuild_nodes()
        self._update_validity()
        self.mode_row.set_text("loading")
        self.curve_row.set_text("loading")
        set_status_text(self.status_label, f"Loading fan state for GPU {gpu_id}")
        self._sync_apply_button()
        self._update_action_descriptions()
        self.refresh()

    def on_state_changed(self, state: GpuState) -> None:
        """Public slot for `IpcBridge.state` (`state_changed` notifications,
        including watchdog-driven mutations): keeps the mode display current
        even when the change originated outside this editor."""
        if state.gpu != self.gpu_id:
            return
        self._absorb_state(state)

    def _on_limits_loaded(self, limits: dict) -> None:
        if limits.get("gpu", self.gpu_id) != self.gpu_id:
            return
        fan_range = limits.get("fan_pwm_pct") or {}
        # Only the ceiling follows the driver. The floor does NOT: a
        # driver-reported manual-pwm minimum must never become a curve floor,
        # because a 0 in a curve is a deliberate stop this hardware honours
        # (see CURVE_PWM_MIN_PCT). Taking that minimum as the floor is exactly
        # how a dragged or set 0 used to be silently raised.
        max_pwm = fan_range.get("max")
        if max_pwm is None:
            self._target_limits_loaded = False
            self._fan_limit_error = f"Fan PWM limit unavailable for GPU {self.gpu_id}"
        else:
            self._fan_pwm_max = min(float(max_pwm), PWM_AXIS_MAX_PCT)
            self._target_limits_loaded = True
            self._fan_limit_error = None
        self._sync_target_readiness()

    def _sync_target_readiness(self) -> None:
        self._target_loading = not (self._target_state_loaded and self._target_limits_loaded)
        for control in (self.mode_combo, self.policy_combo, self.revert_button, self.reset_button):
            control.setEnabled(not self._target_loading)
        self.manual_slider.setEnabled(not self._target_loading and self.mode == "manual")
        self._update_validity()

    def _on_state_loaded(self, state: dict) -> None:
        self._absorb_state(state)

    def _on_load_error(self, message: str) -> None:
        set_status_text(self.status_label, f"could not load fan state: {message}")

    def _absorb_state(self, state_dict: dict) -> None:
        """Adopt a daemon-confirmed GpuState as the new baseline and
        working model (docs/ARCHITECTURE.md: no widget stores a value the
        daemon did not confirm)."""
        state = GpuState.from_dict(state_dict) if not isinstance(state_dict, GpuState) else state_dict
        if state.gpu != self.gpu_id:
            return
        self._target_state_loaded = True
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
        self.manual_value_label.setText(f"{self.manual_pwm}%")

        self._rebuild_nodes()
        self._sync_target_readiness()
        # The mode and point count are read from the daemon's own read-back,
        # so the curve carries the same verification treatment as a slider:
        # fresh with its time, stale with its age, asleep for a suspended
        # card, unverified when the daemon reported no read-back time.
        self.set_verification(
            Verification.from_stamp(
                state.verified_at,
                asleep=state.runtime_pm.status == RUNTIME_PM_SUSPENDED,
            )
        )
        #: A suspended card is a wake-and-apply, and the button says so.
        self._asleep = state.runtime_pm.status == RUNTIME_PM_SUSPENDED
        self._sync_apply_button()
        #: The last daemon-confirmed state, so a receipt can name what the
        #: device actually reported rather than what was requested.
        self._last_state = state
        self.applied.emit(state)

    # -- telemetry -------------------------------------------------------

    def update_telemetry(self, sample: TelemetrySample) -> None:
        """Public slot-like hook: move the live temp/pwm marker from a
        `TelemetrySample`, and fill the page's state readouts.

        The verification stamp is derived from the sample's own ts minus the
        daemon's `stale_s`: that is the moment the sensors were actually read,
        which is what a verified value means. A held-back reading therefore
        shows its real age instead of looking fresh.
        """
        if sample.gpu != self.gpu_id:
            return

        read_ts = float(sample.ts) - max(0.0, float(sample.stale_s))
        verifications = {
            "pwm": Verification.from_stamp(
                verification_stamp(read_ts), asleep=not sample.awake
            ),
            "rpm": Verification.from_stamp(
                verification_stamp(read_ts), asleep=not sample.awake
            ),
            "junction": Verification.from_stamp(
                verification_stamp(read_ts), asleep=not sample.awake
            ),
        }
        pwm = sample.fan_pwm_pct
        rpm = sample.fan_rpm
        junction = sample.temp_c.junction
        #: Who is driving the fan right now, and whether the card is down:
        #: both drive the page's words rather than any number.
        self._fan_control = sample.fan_control
        self._asleep = not sample.awake
        # These are read-outs, not claims. A curve containing a 0 asks the fan
        # to stop, and the RPM below is the only thing that says whether it
        # did: 0 renders as a measured 0, anything else renders as the speed
        # the device reported. Nothing on this page asserts a stopped fan.
        #
        # The one exception is the state this page exists to show and used to
        # lose: a card that is asleep with the fan table released to the
        # firmware, where the fan is stopped and nothing was read to say so.
        # That renders as the word, not as a fabricated 0 and not as the dash
        # placeholder the "no reading" case uses.
        self.pwm_hero.set_value(pwm, decimals=0)
        self.junction_hero.set_value(junction, decimals=0)
        if self._fan_is_stopped():
            self.rpm_hero.set_state_text(FAN_STOPPED_WORD)
            self.rpm_hero.setToolTip(FAN_STOPPED_TOOLTIP)
            self.rpm_hero.set_verification(Verification.asleep_stopped(FAN_STOPPED_CAPTION))
        else:
            self.rpm_hero.set_value(rpm, decimals=0)
            self.rpm_hero.setToolTip("")
            self.rpm_hero.set_verification(verifications["rpm"])
        self.pwm_hero.set_verification(verifications["pwm"])
        self.junction_hero.set_verification(verifications["junction"])
        #: The live fan state rides every sample, so the mode row follows it.
        self._update_summary()
        self._sync_apply_button()

        if not sample.awake or junction is None or pwm is None:
            self._current_marker.setData([], [])
            return
        self._current_marker.setData([junction], [pwm])

    def _fan_is_stopped(self) -> bool:
        """True when the fan is stopped rather than unread.

        Stated only for the combination the daemon itself accounts for: the
        card is runtime-suspended *and* its fan gate reports the OD table with
        the firmware. On this card that is a stopped fan (nothing is driving
        it and the table asks for nothing); a sleeping card whose table is
        still committed, or a card that has said nothing about the table, is
        left as unknown, because no reading or statement covers it.
        """
        return self._asleep and self._fan_control == FAN_CONTROL_FIRMWARE

    def on_watchdog_event(self, event: dict) -> None:
        """Public slot: surface a `watchdog` notification (thermal
        emergency / driver reset / recovered) in the mode display so the
        user sees why the fan mode may have changed out from under them
        (docs body: "connect watchdog notifications ... to the fan
        editor's mode display"). A following `state_changed` notification
        (handled by `on_state_changed`) re-seeds the actual mode/curve."""
        if event.get("gpu") != self.gpu_id:
            return
        set_status_text(self.status_label, f"watchdog: {event.get('event')} \u2014 {event.get('detail', '')}")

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
        self._update_action_descriptions()
        self._redraw()

    def _make_move_handler(self, node: _NodeMarker):
        def _handler(_node: _NodeMarker) -> None:
            self._on_node_moved(node)

        return _handler

    def _on_node_moved(self, node: _NodeMarker) -> None:
        pos = node.pos()
        temp = safety.clamp(float(pos[0]), TEMP_AXIS_MIN_C, TEMP_AXIS_MAX_C)
        pwm = safety.clamp(float(pos[1]), CURVE_PWM_MIN_PCT, self._fan_pwm_max)
        if (temp, pwm) != (pos[0], pos[1]):
            node.setPos(temp, pwm)  # no-op if already equal; avoids recursion
        self._points[node.index] = [temp, pwm]
        self._selected_index = node.index
        self._update_action_descriptions()
        self._redraw()
        self._update_validity()

    def _select_node(self, index: int) -> None:
        self._selected_index = index
        self.setFocus()
        self._update_action_descriptions()
        self._redraw()

    def _remove_node(self, index: int) -> None:
        if len(self._points) <= safety.FAN_CURVE_MIN_POINTS:
            set_status_text(self.status_label, f"a curve needs at least {safety.FAN_CURVE_MIN_POINTS} points")
            return
        del self._points[index]
        self._rebuild_nodes()
        self._update_validity()

    def _add_node(self, temp: float, pwm: float) -> None:
        temp = safety.clamp(temp, TEMP_AXIS_MIN_C, TEMP_AXIS_MAX_C)
        pwm = safety.clamp(pwm, CURVE_PWM_MIN_PCT, self._fan_pwm_max)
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
        ordered = sorted(range(len(self._points)), key=lambda index: self._points[index][0])
        if event.key() == Qt.Key_Home:
            self._select_node(ordered[0])
            event.accept()
            return
        if event.key() == Qt.Key_End:
            self._select_node(ordered[-1])
            event.accept()
            return
        if event.key() in (Qt.Key_PageUp, Qt.Key_PageDown):
            current = ordered.index(self._selected_index) if self._selected_index in ordered else 0
            direction = -1 if event.key() == Qt.Key_PageUp else 1
            self._select_node(ordered[max(0, min(len(ordered) - 1, current + direction))])
            event.accept()
            return
        if event.key() == Qt.Key_Escape:
            self.revert()
            event.accept()
            return
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and self.apply_button.isEnabled():
            self.apply()
            event.accept()
            return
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
        pwm = safety.clamp(pwm, CURVE_PWM_MIN_PCT, self._fan_pwm_max)
        self._points[self._selected_index] = [temp, pwm]
        self._nodes[self._selected_index].setPos(temp, pwm)
        self._update_action_descriptions()
        self._redraw()
        self._update_validity()
        event.accept()

    # -- validity + drawing -------------------------------------------------

    def _update_validity(self) -> None:
        error: str | None = None
        try:
            safety.validate_fan_curve(self.points)
        except JsonRpcError as exc:
            error = exc.message
        if error is None and any(pwm > self._fan_pwm_max for _temp, pwm in self.points):
            error = f"PWM exceeds GPU maximum {self._fan_pwm_max:g}%"
        self.is_valid = error is None
        if self._target_loading:
            if self._fan_limit_error:
                status = self._fan_limit_error
            elif self._target_state_loaded:
                status = f"Loading fan limits for GPU {self.gpu_id}"
            else:
                status = f"Loading fan state for GPU {self.gpu_id}"
        elif self.mode == "manual" and self.manual_pwm > self._fan_pwm_max:
            status = f"Invalid manual PWM: exceeds GPU maximum {self._fan_pwm_max:g}%"
        elif error is not None:
            status = f"Invalid curve: {error}"
        else:
            status = "Curve valid"
        set_status_text(self.status_label, status)
        self._redraw()
        needs_curve = self.mode == "curve"
        manual_valid = self.mode != "manual" or self.manual_pwm <= self._fan_pwm_max
        self.apply_button.setEnabled(not self._target_loading and manual_valid and (not needs_curve or self.is_valid))
        # The tick labels track the control points, so the X axis names the
        # temps that actually exist on the curve (spec sec 6).
        self._apply_axis_ticks()
        self._update_summary()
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
        self._update_action_descriptions()
        self.manual_slider.setEnabled(mode == "manual")
        self._update_validity()

    def _on_policy_selected(self, policy: str) -> None:
        """Load a named policy into the editor as a pending request.

        Selection alone never mutates the card: the shape lands in the working
        model, Apply sends it, and only the daemon read-back (absorbed by
        `_absorb_state`) can mark it current.
        """
        if policy == POLICY_NONE_TEXT:
            return
        shape = fan_policy_fan_dict(policy)
        if shape is None:  # defensive: the combo only lists known policies
            return
        if shape["mode"] == "auto":
            self.mode = "auto"
        else:
            self._points = [list(p) for p in shape["curve"]]
            self.mode = "curve"
        self.mode_combo.blockSignals(True)
        self.mode_combo.setCurrentText(self.mode)
        self.mode_combo.blockSignals(False)
        self.manual_slider.setEnabled(self.mode == "manual")
        self._rebuild_nodes()
        self._update_validity()

    def _on_manual_slider_changed(self, value: int) -> None:
        # The manual control reaches 0 for the same reason a curve point does:
        # 0 is a deliberate stop, so the floor here is 0 rather than any
        # driver-reported or temperature-based minimum.
        self.manual_pwm = int(safety.clamp(value, CURVE_PWM_MIN_PCT, PWM_AXIS_MAX_PCT))
        self.manual_value_label.setText(f"{self.manual_pwm}%")
        self._update_validity()

    # -- Apply / Revert / Reset ---------------------------------------------

    def _mutation_params(self, **params) -> dict:
        """The request body for a mutation on this page, `wake` included.

        Every mutation here asks the daemon to wake the card: on this machine
        the card is supposed to be asleep whenever nothing is using it, and the
        daemon's wake path resumes it for the write, applies, and lets it sleep
        again (docs/SAFETY.md S2, docs/PROTOCOL.md error 1005). A page that did
        not ask would dead-end the user on the GpuAsleep refusal - a code and
        an instruction the window cannot act on - which is exactly what this
        page used to do on an idle machine.
        """
        return {"gpu": self.gpu_id, "wake": True, **params}

    def apply(self) -> None:
        if (self._target_loading or (self.mode == "curve" and not self.is_valid)
                or (self.mode == "manual" and self.manual_pwm > self._fan_pwm_max)):
            return
        generation = self._request_generation
        self.apply_button.setEnabled(False)
        # The request is out and nothing has come back: the sec 4 pending
        # state, so the curve is not shown as current until it is read back.
        self.set_verification(Verification.pending(self.mode))
        if self.mode == "curve":
            self.bridge.call(
                METHOD_SET_FAN_CURVE,
                self._mutation_params(points=self.points),
                lambda state: self._on_curve_set(state) if generation == self._request_generation else None,
                lambda message: self._on_apply_error(message) if generation == self._request_generation else None,
            )
        else:
            self._apply_fan_mode(generation)

    def _on_curve_set(self, _state: dict) -> None:
        self._apply_fan_mode(self._request_generation)

    def _apply_fan_mode(self, generation: int | None = None) -> None:
        if generation is None:
            generation = self._request_generation
        params: dict = {"mode": self.mode}
        if self.mode == "manual":
            params["pwm_pct"] = self.manual_pwm
        self.bridge.call(
            METHOD_SET_FAN_MODE,
            self._mutation_params(**params),
            lambda state: self._on_apply_result(state) if generation == self._request_generation else None,
            lambda message: self._on_apply_error(message) if generation == self._request_generation else None,
        )

    def _acknowledgement(self, state: GpuState) -> str:
        """The sec 4.3 receipt for the fan, from the daemon's read-back.

        The value is what the device reports, so if a five-point curve was
        requested and the device reports four, this line says four. When the
        device reports curve mode without reporting any points, this line
        says exactly that rather than falling back to the count this client
        asked for: a receipt names the read-back or it names nothing.
        """
        fan = state.fan
        if fan.mode == "curve":
            value_text = f"{len(fan.curve)} points" if fan.curve else "curve mode, no points reported"
        elif fan.mode == "manual":
            value_text = f"{fan.pwm_pct} %" if fan.pwm_pct is not None else "manual"
        else:
            value_text = fan.mode
        return acknowledgement_line(
            "fan curve", value_text, self.verification.stamp, self.verification
        )

    def _on_apply_result(self, state_dict: dict) -> None:
        self._absorb_state(state_dict)
        # `_absorb_state` refreshed the verification from the read-back, so
        # the receipt is dated by the same stamp the row above it shows.
        state = self._last_state
        if state is None:
            return
        set_status_text(self.ack_label, self._acknowledgement(state))
        self.ack_label.setProperty("state", self.verification.state.value)
        repolish(self.ack_label)

    def _on_apply_error(self, message: str) -> None:
        # Product words on the surface, the daemon's own text in the tooltip.
        # The bridge hands over `str(JsonRpcError)` ("[1005] GPU 0000:c7:00.0 is
        # runtime-suspended; ... or pass wake=true"): a code and an instruction
        # this page cannot follow, so it is not what the page prints. See
        # client/ui/errors.py.
        failure = describe_failure(message)
        self.set_verification(Verification.failed(failure.copy))
        self.verify_label.setToolTip(failure.detail)
        set_status_text(self.ack_label, f"Apply failed: {failure.copy}")
        self.ack_label.setToolTip(failure.detail)
        self.ack_label.setProperty("state", self.verification.state.value)
        repolish(self.ack_label)
        self._update_validity()
        # _update_validity rewrites the status line from the curve's own
        # validity, which would hide the failure the user just hit; the
        # failure (e.g. the daemon's refusal to commit a pwm 0 point) is the
        # more useful line, so it goes back on top.
        set_status_text(self.status_label, f"apply failed: {failure.copy}")

    def revert(self) -> None:
        if self._target_loading:
            return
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
        if self._target_loading:
            return
        generation = self._request_generation
        self.bridge.call(
            METHOD_RESET_DEFAULTS,
            self._mutation_params(),
            lambda state: self._on_apply_result(state) if generation == self._request_generation else None,
            lambda message: self._on_apply_error(message) if generation == self._request_generation else None,
        )

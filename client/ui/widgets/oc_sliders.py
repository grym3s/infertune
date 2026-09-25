"""OcSliders: voltage offset / power cap / clock offset controls bounded by
the driver's `Limits`, gated by a safety-lock toggle for voltage/clock, a
confirm dialog when a requested value leaves the safe band, Apply (calls
`set_*`, shows the read-back `GpuState`), Revert (restores the last known
read-back), and `GpuAsleep` handling with a wake-and-apply retry
(docs/PROTOCOL.md error 1005; docs/SAFETY.md S2).

No value the user sees is invented: sliders start disabled until real
`Limits`/`GpuState` arrive from the daemon, and every readout after Apply
is the daemon's read-back, never the requested value. The acknowledgement
line is not merely worded that way: `_ControlRow.acknowledgement_for()`
takes no value at all and composes the sentence from the row's own read-back
(which only `configure()`/`set_readback()` assign, both from the daemon's
`GpuState`), and the raw setter is private, so no caller can put a number on
screen that the device did not report.

Each control also carries the sec 4 verification treatment
(docs/UI-REDESIGN-SPEC-2026-09-09.md): fresh with the read-back time, stale
with its age, failed with the raw reason, disconnected while there is no
daemon, and applying while a request is out. There is deliberately no state
meaning "we think this is applied", and the acknowledgement line under the
buttons says what the device reported rather than what was asked, so a
disagreement is visible instead of hidden.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from PySide6.QtCore import Qt, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from shared.protocol import GpuState, Limits, RUNTIME_PM_SUSPENDED

from .. import tokens
from ..accessibility import name_control, set_status_text, set_tab_chain
from ..primitives import Verification, acknowledgement_line, repolish

#: Fraction of a control's full magnitude (measured from the "safe" zero
#: point) beyond which Apply asks for confirmation. Voltage/clock offsets
#: have no daemon-side "safe band" concept beyond the hard Limits, so this
#: is a client-side UX guard: half the available range is the deviation
#: documented in the W6 completion summary.
SAFE_BAND_FRACTION = 0.5

METHOD_SET_POWER_CAP = "set_power_cap"
METHOD_SET_VOLTAGE_OFFSET = "set_voltage_offset"
METHOD_SET_CLOCK_OFFSET = "set_clock_offset"


@dataclass
class _ControlSpec:
    key: str
    title: str
    unit: str
    requires_unlock: bool
    method: str
    param_name: str
    is_int: bool


_CONTROLS = [
    _ControlSpec("power_cap_w", "Power Cap", "W", False, METHOD_SET_POWER_CAP, "watts", False),
    _ControlSpec("voltage_offset_mv", "Voltage Offset", "mV", True, METHOD_SET_VOLTAGE_OFFSET, "mv", True),
    _ControlSpec("clock_offset_mhz", "Clock Offset", "MHz", True, METHOD_SET_CLOCK_OFFSET, "mhz", True),
]


class _ControlRow(QGroupBox):
    """One slider + readback row for a single tunable (power cap, voltage
    offset, or clock offset)."""

    def __init__(self, spec: _ControlSpec, parent: QWidget | None = None):
        super().__init__(spec.title, parent)
        self.spec = spec
        self.min_value = 0.0
        self.max_value = 0.0
        self.last_applied_value: float | None = None
        self.supported = True
        #: The row's current sec 4 state. Starts unverified rather than
        #: fresh: nothing has been read back for this control yet.
        self.verification = Verification.unverified()

        layout = QVBoxLayout(self)
        self.slider = QSlider(Qt.Horizontal)
        self.value_label = QLabel("--")
        self.value_label.setProperty("numeric", "true")
        self.readback_label = QLabel("read-back: --")
        #: The read-back line is a labile colour: an error must never share
        #: the primary action's colour (spec sec 2).
        self.readback_label.setStyleSheet(f"color: {tokens.TEXT_DIM};")
        self.error_label = QLabel("")
        self.error_label.setStyleSheet(f"color: {tokens.ERR};")
        self.error_label.setWordWrap(True)
        #: Only reserved while there is something in it. An empty error line
        #: and an empty receipt are 22 px each on every row, which is the
        #: difference between the third tunable fitting the first 1400x860
        #: viewport and sitting below it. Nothing is hidden from the user by
        #: this: there is no text to hide, and the row grows again the moment
        #: `set_error`/`acknowledge` puts one there.
        self.error_label.setVisible(False)

        #: The verification sentence for this control: fresh with its time,
        #: stale with its age, failed with the reason, disconnected, or
        #: applying. Never colour alone: this label always carries a word.
        self.verify_label = QLabel(self.verification.text)
        self.verify_label.setObjectName("VerificationLine")
        self.verify_label.setWordWrap(True)

        #: The sec 4.3 acknowledgement, inline under the buttons that
        #: produced it and persistent until the next apply on this control.
        #: Not a toast and not the status bar: an acknowledgement that
        #: auto-dismisses cannot be re-read.
        self.ack_label = QLabel("")
        self.ack_label.setObjectName("VerificationLine")
        self.ack_label.setWordWrap(True)
        self.ack_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.ack_label.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        #: Same as the error line: the receipt keeps its space only while there
        #: is a receipt. It still persists until the next apply on this control
        #: (spec sec 4.3); it just does not hold a blank line open before one
        #: has been read back.
        self.ack_label.setVisible(False)

        row = QHBoxLayout()
        row.addWidget(self.slider, 1)
        row.addWidget(self.value_label)
        layout.addLayout(row)
        layout.addWidget(self.readback_label)
        layout.addWidget(self.verify_label)
        layout.addWidget(self.error_label)

        buttons = QHBoxLayout()
        self.apply_button = QPushButton("Apply")
        self.apply_button.setObjectName("AccentButton")
        self.revert_button = QPushButton("Revert")
        self.wake_button = QPushButton("Wake and apply")
        self.wake_button.setVisible(False)
        buttons.addWidget(self.apply_button)
        buttons.addWidget(self.revert_button)
        buttons.addWidget(self.wake_button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        layout.addWidget(self.ack_label)

        self.slider.valueChanged.connect(self._on_slider_changed)
        name_control(self.slider, f"{spec.title} request", f"Choose requested {spec.title.lower()} in {spec.unit}")
        name_control(self.apply_button, f"Apply {spec.title}", f"Apply requested {spec.title.lower()} through the daemon")
        name_control(self.revert_button, f"Revert {spec.title}", f"Restore last confirmed {spec.title.lower()}")
        name_control(self.wake_button, f"Wake and apply {spec.title}", f"Wake the GPU and apply requested {spec.title.lower()}")
        self.readback_label.setAccessibleName(f"{spec.title} read-back")
        self.verify_label.setAccessibleName(f"{spec.title} verification")
        self.ack_label.setAccessibleName(f"{spec.title} apply receipt")
        self.error_label.setAccessibleName(f"{spec.title} error")
        for label in (self.readback_label, self.verify_label, self.ack_label, self.error_label):
            set_status_text(label, label.text())
        set_tab_chain(self.slider, self.apply_button, self.revert_button, self.wake_button, self.ack_label)

    # -- verification state (spec sec 4) ------------------------------------

    def set_verification(self, verification: Verification) -> None:
        """Render this control's sec 4 state."""
        self.verification = verification
        set_status_text(self.verify_label, verification.text)
        self.verify_label.setAccessibleDescription(verification.text)
        self.verify_label.setProperty("state", verification.state.value)
        repolish(self.verify_label)

    def _render_acknowledgement(self, text: str) -> None:
        """Put a receipt composed by this widget on screen, in the state's own
        colour/word.

        Private on purpose: the only sentences this row will show are the ones
        it composed from its own read-back (`acknowledge`) or the empty string
        (`clear_acknowledgement`), so no caller can hand it a number the device
        did not report.
        """
        set_status_text(self.ack_label, text)
        self.ack_label.setVisible(bool(text))
        self.ack_label.setProperty("state", self.verification.state.value)
        repolish(self.ack_label)

    def acknowledgement_for(self) -> str:
        """The acknowledgement sentence for this row's own read-back.

        There is deliberately no value parameter. The receipt is composed
        from `last_applied_value`, which only `configure()` and
        `set_readback()` ever assign and both of them assign from the
        daemon's `GpuState`, so a caller has no way to hand this widget a
        number the device did not report. That is the whole point: if 220 W
        was asked for and the device reports 210 W, this line says 210 W,
        and it keeps saying the row's read-back even if a future call site
        tries to pass the requested value instead.
        """
        value = self.last_applied_value
        if value is None:
            rendered = tokens.UNKNOWN_TEXT
        else:
            rendered = f"{value:g} {self.spec.unit}"
        return acknowledgement_line(
            self.spec.title.lower(), rendered, self.verification.stamp, self.verification
        )

    def acknowledge(self) -> None:
        """Render the receipt for this row's own read-back.

        The one way to put an acknowledgement on screen for this control:
        the value in it is read here, from the row, and cannot be supplied by
        the caller.
        """
        self._render_acknowledgement(self.acknowledgement_for())

    def clear_acknowledgement(self) -> None:
        """Remove the receipt (there is nothing read back to acknowledge)."""
        self._render_acknowledgement("")

    def _on_slider_changed(self, raw: int) -> None:
        self.value_label.setText(f"{raw} {self.spec.unit}")
        self.set_error("")

    def configure(self, limits, current_value: float | None, supported: bool) -> None:
        self.supported = supported
        if not supported or current_value is None:
            self.last_applied_value = None
            self.slider.setEnabled(False)
            self.apply_button.setEnabled(False)
            self.revert_button.setEnabled(False)
            self.value_label.setText("Unsupported")
            set_status_text(self.readback_label, "read-back: unsupported by driver")
            return
        self.min_value = limits.min
        self.max_value = limits.max
        self.slider.blockSignals(True)
        self.slider.setRange(int(self.min_value), int(self.max_value))
        self.slider.setValue(int(current_value))
        self.slider.blockSignals(False)
        self.value_label.setText(f"{int(current_value)} {self.spec.unit}")
        set_status_text(self.readback_label, f"read-back: {current_value:g} {self.spec.unit}")
        self.last_applied_value = current_value
        self.slider.setEnabled(True)
        self.apply_button.setEnabled(True)
        self.revert_button.setEnabled(True)
        self.wake_button.setVisible(False)

    def clear_for_gpu_switch(self) -> None:
        """Remove read-back, receipt, and controls belonging to the old GPU."""
        self.last_applied_value = None
        self.supported = False
        self.slider.setEnabled(False)
        self.apply_button.setEnabled(False)
        self.revert_button.setEnabled(False)
        self.wake_button.setVisible(False)
        self.value_label.setText("--")
        set_status_text(self.readback_label, "read-back: --")
        self.set_error("")
        self.clear_acknowledgement()
        self.set_verification(Verification.unverified())

    def set_readback(self, value: float) -> None:
        self.last_applied_value = value
        set_status_text(self.readback_label, f"read-back: {value:g} {self.spec.unit}")
        self.slider.blockSignals(True)
        self.slider.setValue(int(value))
        self.slider.blockSignals(False)
        self.value_label.setText(f"{int(value)} {self.spec.unit}")
        self.set_error("")
        self.wake_button.setVisible(False)

    def set_error(self, message: str) -> None:
        set_status_text(self.error_label, message)
        # The line is only there while it has something to say; see __init__.
        self.error_label.setVisible(bool(message))

    def is_beyond_safe_band(self, value: float) -> bool:
        magnitude = max(abs(self.min_value), abs(self.max_value))
        if magnitude <= 0:
            return False
        return abs(value) > magnitude * SAFE_BAND_FRACTION

    def revert(self) -> None:
        if self.last_applied_value is None:
            return
        self.slider.blockSignals(True)
        self.slider.setValue(int(self.last_applied_value))
        self.slider.blockSignals(False)
        self.value_label.setText(f"{int(self.last_applied_value)} {self.spec.unit}")
        self.set_error("")
        self.wake_button.setVisible(False)


ConfirmFn = Callable[[str], bool]


def _default_confirm(message: str) -> bool:
    box = QMessageBox()
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle("Confirm out-of-band change")
    box.setText(message)
    box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
    box.setDefaultButton(QMessageBox.No)
    return box.exec() == QMessageBox.Yes


class OcSliders(QWidget):
    """Tuning page: power cap / voltage offset / clock offset sliders wired
    to an `IpcBridge`, gated by a safety lock for voltage/clock."""

    def __init__(self, bridge, parent: QWidget | None = None):
        super().__init__(parent)
        self._bridge = bridge
        self._gpu: str | None = None
        self._limits: Limits | None = None
        self._pending_state: GpuState | None = None
        self._request_generation = 0
        self._ready_for_target = False
        #: Overridable confirmation hook (tests replace this to avoid a
        #: real modal QMessageBox).
        self.confirm_fn: ConfirmFn = _default_confirm

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(12)

        self.lock_checkbox = QCheckBox("Unlock voltage / clock offset controls")
        name_control(self.lock_checkbox, "Unlock offset controls", "Enable voltage and clock offset edits after reviewing the risk")
        outer.addWidget(self.lock_checkbox)

        self.rows: dict[str, _ControlRow] = {}
        for spec in _CONTROLS:
            row = _ControlRow(spec)
            self.rows[spec.key] = row
            outer.addWidget(row)
            row.apply_button.clicked.connect(lambda _checked=False, s=spec: self._on_apply(s, wake=False))
            row.revert_button.clicked.connect(row.revert)
            row.wake_button.clicked.connect(lambda _checked=False, s=spec: self._on_apply(s, wake=True))

        outer.addStretch(1)
        self.lock_checkbox.toggled.connect(self._on_lock_toggled)
        self._on_lock_toggled(False)
        set_tab_chain(
            self.lock_checkbox,
            *(control for row in self.rows.values() for control in (
                row.slider, row.apply_button, row.revert_button, row.wake_button, row.ack_label
            )),
        )

    def _on_lock_toggled(self, checked: bool) -> None:
        for spec in _CONTROLS:
            row = self.rows[spec.key]
            if spec.requires_unlock and row.supported:
                row.slider.setEnabled(checked and self._ready_for_target)
                row.apply_button.setEnabled(checked and self._ready_for_target)

    # -- wiring --------------------------------------------------------

    def set_gpu(self, gpu_id: str) -> None:
        self._gpu = gpu_id
        self._request_generation += 1
        generation = self._request_generation
        self._ready_for_target = False
        for row in self.rows.values():
            row.clear_for_gpu_switch()
            title = row.spec.title.lower()
            row.apply_button.setAccessibleDescription(f"Apply requested {title} to GPU {gpu_id} through the daemon")
            row.wake_button.setAccessibleDescription(f"Wake GPU {gpu_id} and apply requested {title}")
            row.revert_button.setAccessibleDescription(f"Restore last confirmed {title} for GPU {gpu_id}")
        self._limits = None
        self._pending_state = None
        current = lambda: generation == self._request_generation and gpu_id == self._gpu
        self._bridge.call(
            "get_limits", {"gpu": gpu_id},
            lambda limits: self._on_limits(limits) if current() else None,
            lambda message: self._on_error_generic(message) if current() else None,
        )
        self._bridge.call(
            "get_state", {"gpu": gpu_id},
            lambda state: self._on_state_result(state) if current() else None,
            lambda message: self._on_error_generic(message) if current() else None,
        )

    def _on_error_generic(self, message: str) -> None:
        for row in self.rows.values():
            row.set_error(message)
            row.set_verification(Verification.failed(message))

    def _on_limits(self, limits_dict: dict) -> None:
        limits = Limits.from_dict(limits_dict)
        if limits.gpu != self._gpu:
            return
        self._limits = limits
        self._maybe_configure()

    def _on_state_result(self, state_dict: dict) -> None:
        state = GpuState.from_dict(state_dict)
        if state.gpu != self._gpu:
            return
        self._pending_state = state
        self._maybe_configure()

    @staticmethod
    def _verification_for(state: GpuState) -> Verification:
        """The sec 4 state of a daemon read-back: fresh, or stale with its
        age, or asleep for a suspended card (which is its own state, not a
        degraded one)."""
        return Verification.from_stamp(
            state.verified_at,
            asleep=state.runtime_pm.status == RUNTIME_PM_SUSPENDED,
        )

    def _maybe_configure(self) -> None:
        if self._limits is None or self._pending_state is None:
            return
        state = self._pending_state
        limits = self._limits
        if state.gpu != self._gpu or limits.gpu != self._gpu:
            return
        self._ready_for_target = True
        self.rows["power_cap_w"].configure(limits.power_cap_w, state.power_cap_w, True)
        self.rows["voltage_offset_mv"].configure(limits.voltage_offset_mv, state.voltage_offset_mv, True)
        clock_supported = limits.clock_offset_mhz is not None
        self.rows["clock_offset_mhz"].configure(
            limits.clock_offset_mhz if clock_supported else _EmptyRange(),
            state.clock_offset_mhz if clock_supported else None,
            clock_supported,
        )
        # Every row now states when its value was read back, so a stale
        # read-back cannot pass for a current one.
        verification = self._verification_for(state)
        for row in self.rows.values():
            row.set_verification(verification)
        self._on_lock_toggled(self.lock_checkbox.isChecked())

    @Slot(object)
    def on_state(self, state: GpuState) -> None:
        """Slot for `IpcBridge.state` (`state_changed` notifications):
        keeps the read-backs current even when another client (or the
        watchdog) changes the GPU."""
        if self._gpu is not None and state.gpu != self._gpu:
            return
        verification = self._verification_for(state)
        self.rows["power_cap_w"].set_readback(state.power_cap_w)
        self.rows["voltage_offset_mv"].set_readback(state.voltage_offset_mv)
        if state.clock_offset_mhz is not None:
            self.rows["clock_offset_mhz"].set_readback(state.clock_offset_mhz)
        for row in self.rows.values():
            row.set_verification(verification)
            # A receipt that is already on screen is re-composed from the
            # newest read-back, so its value and its time never disagree
            # with the row above them.
            if row.ack_label.text():
                row.acknowledge()

    @Slot(str)
    def set_disconnected(self, _reason: str = "") -> None:
        """Slot for `IpcBridge.disconnected`: with no daemon nothing can be
        read back, so every control says so instead of showing its last value
        as if it were current."""
        for row in self.rows.values():
            row.set_verification(Verification.disconnected())
            row.clear_acknowledgement()

    # -- apply -----------------------------------------------------------

    def _on_apply(self, spec: _ControlSpec, *, wake: bool) -> None:
        if self._gpu is None or not self._ready_for_target:
            return
        row = self.rows[spec.key]
        if not row.supported or (not row.apply_button.isEnabled() and not wake):
            return
        if spec.requires_unlock and not self.lock_checkbox.isChecked():
            return
        generation = self._request_generation
        gpu_id = self._gpu
        value = row.slider.value()
        if not wake and row.is_beyond_safe_band(value):
            message = (
                f"{spec.title} of {value} {spec.unit} is beyond the recommended safe band "
                f"({SAFE_BAND_FRACTION * 100:.0f}% of the driver range). Apply anyway?"
            )
            if not self.confirm_fn(message):
                return

        params: dict = {"gpu": self._gpu, spec.param_name: int(value) if spec.is_int else float(value)}
        if wake:
            params["wake"] = True

        #: The request is out and nothing has come back yet: the sec 4 pending
        #: state. A value the daemon has not confirmed is never rendered as
        #: current, so the row says "applying" with what was asked for.
        row.set_verification(Verification.pending(f"{value} {spec.unit}"))

        def on_result(state_dict: dict) -> None:
            if generation != self._request_generation or gpu_id != self._gpu:
                return
            state = GpuState.from_dict(state_dict)
            if state.gpu != gpu_id:
                return
            self.on_state(state)
            # The receipt is composed from the daemon's read-back, never from
            # the requested value: if 220 W was asked for and the device
            # reports 210 W, this line says 210 W, and the disagreement is
            # visible instead of hidden. `acknowledge()` reads the row's own
            # read-back, so there is no value here for a caller to get wrong.
            row.acknowledge()

        def on_error(message: str) -> None:
            if generation != self._request_generation or gpu_id != self._gpu:
                return
            if "[1005]" in message:
                reason = "GPU is asleep (runtime-suspended); wake it to apply this change."
                row.wake_button.setVisible(True)
            else:
                reason = message
            row.set_error(reason)
            # The raw reason, unwrapped, as the failed state (spec sec 4.3),
            # with the receipt composed from this row's own read-back.
            row.set_verification(Verification.failed(reason))
            row.acknowledge()

        self._bridge.call(spec.method, params, on_result, on_error)


class _EmptyRange:
    """A zero-span Range stand-in used when clock offset is unsupported, so
    `_ControlRow.configure(..., supported=False)` never touches a real
    Limits.Range object."""

    min = 0.0
    max = 0.0

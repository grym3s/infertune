"""OcSliders: voltage offset / power cap / clock offset controls bounded by
the driver's `Limits`, gated by a safety-lock toggle for voltage/clock, a
confirm dialog when a requested value leaves the "safe band", Apply (calls
`set_*`, shows the read-back `GpuState`), Revert (restores the last known
read-back), and `GpuAsleep` handling with a "wake and apply" retry
(docs/PROTOCOL.md error 1005; docs/SAFETY.md S2).

No value the user sees is invented: sliders start disabled until real
`Limits`/`GpuState` arrive from the daemon, and every readout after Apply
is the daemon's read-back, never the requested value.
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

from shared.protocol import GpuState, Limits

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

        layout = QVBoxLayout(self)
        self.slider = QSlider(Qt.Horizontal)
        self.value_label = QLabel("--")
        self.value_label.setProperty("numeric", "true")
        self.readback_label = QLabel("read-back: --")
        self.readback_label.setStyleSheet("color: #b7bcc7;")
        self.error_label = QLabel("")
        self.error_label.setStyleSheet("color: #ff6a00;")
        self.error_label.setWordWrap(True)

        row = QHBoxLayout()
        row.addWidget(self.slider, 1)
        row.addWidget(self.value_label)
        layout.addLayout(row)
        layout.addWidget(self.readback_label)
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
        layout.addLayout(buttons)

        self.slider.valueChanged.connect(self._on_slider_changed)

    def _on_slider_changed(self, raw: int) -> None:
        self.value_label.setText(f"{raw} {self.spec.unit}")
        self.error_label.setText("")

    def configure(self, limits, current_value: float | None, supported: bool) -> None:
        self.supported = supported
        if not supported or current_value is None:
            self.slider.setEnabled(False)
            self.apply_button.setEnabled(False)
            self.value_label.setText("Unsupported")
            self.readback_label.setText("read-back: unsupported by driver")
            return
        self.min_value = limits.min
        self.max_value = limits.max
        self.slider.blockSignals(True)
        self.slider.setRange(int(self.min_value), int(self.max_value))
        self.slider.setValue(int(current_value))
        self.slider.blockSignals(False)
        self.value_label.setText(f"{int(current_value)} {self.spec.unit}")
        self.readback_label.setText(f"read-back: {current_value:g} {self.spec.unit}")
        self.last_applied_value = current_value
        self.apply_button.setEnabled(True)
        self.wake_button.setVisible(False)

    def set_readback(self, value: float) -> None:
        self.last_applied_value = value
        self.readback_label.setText(f"read-back: {value:g} {self.spec.unit}")
        self.slider.blockSignals(True)
        self.slider.setValue(int(value))
        self.slider.blockSignals(False)
        self.value_label.setText(f"{int(value)} {self.spec.unit}")
        self.error_label.setText("")
        self.wake_button.setVisible(False)

    def set_error(self, message: str) -> None:
        self.error_label.setText(message)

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
        self.error_label.setText("")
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
        #: Overridable confirmation hook (tests replace this to avoid a
        #: real modal QMessageBox).
        self.confirm_fn: ConfirmFn = _default_confirm

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(12)

        self.lock_checkbox = QCheckBox("Unlock voltage / clock offset controls")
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

    def _on_lock_toggled(self, checked: bool) -> None:
        for spec in _CONTROLS:
            row = self.rows[spec.key]
            if spec.requires_unlock and row.supported:
                row.slider.setEnabled(checked)
                row.apply_button.setEnabled(checked)

    # -- wiring --------------------------------------------------------

    def set_gpu(self, gpu_id: str) -> None:
        self._gpu = gpu_id
        self._limits = None
        self._bridge.call("get_limits", {"gpu": gpu_id}, self._on_limits, self._on_error_generic)
        self._bridge.call("get_state", {"gpu": gpu_id}, self._on_state_result, self._on_error_generic)

    def _on_error_generic(self, message: str) -> None:
        for row in self.rows.values():
            row.set_error(message)

    def _on_limits(self, limits_dict: dict) -> None:
        self._limits = Limits.from_dict(limits_dict)
        self._maybe_configure()

    def _on_state_result(self, state_dict: dict) -> None:
        self._pending_state = GpuState.from_dict(state_dict)
        self._maybe_configure()

    def _maybe_configure(self) -> None:
        if self._limits is None or getattr(self, "_pending_state", None) is None:
            return
        state = self._pending_state
        limits = self._limits
        self.rows["power_cap_w"].configure(limits.power_cap_w, state.power_cap_w, True)
        self.rows["voltage_offset_mv"].configure(limits.voltage_offset_mv, state.voltage_offset_mv, True)
        clock_supported = limits.clock_offset_mhz is not None
        self.rows["clock_offset_mhz"].configure(
            limits.clock_offset_mhz if clock_supported else _EmptyRange(),
            state.clock_offset_mhz if clock_supported else None,
            clock_supported,
        )
        self._on_lock_toggled(self.lock_checkbox.isChecked())

    @Slot(object)
    def on_state(self, state: GpuState) -> None:
        """Slot for `IpcBridge.state` (`state_changed` notifications):
        keeps the read-backs current even when another client (or the
        watchdog) changes the GPU."""
        if self._gpu is not None and state.gpu != self._gpu:
            return
        self.rows["power_cap_w"].set_readback(state.power_cap_w)
        self.rows["voltage_offset_mv"].set_readback(state.voltage_offset_mv)
        if state.clock_offset_mhz is not None:
            self.rows["clock_offset_mhz"].set_readback(state.clock_offset_mhz)

    # -- apply -----------------------------------------------------------

    def _on_apply(self, spec: _ControlSpec, *, wake: bool) -> None:
        if self._gpu is None:
            return
        row = self.rows[spec.key]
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

        def on_result(state_dict: dict) -> None:
            state = GpuState.from_dict(state_dict)
            self.on_state(state)

        def on_error(message: str) -> None:
            if "[1005]" in message:
                row.set_error("GPU is asleep (runtime-suspended); wake it to apply this change.")
                row.wake_button.setVisible(True)
            else:
                row.set_error(message)

        self._bridge.call(spec.method, params, on_result, on_error)


class _EmptyRange:
    """A zero-span Range stand-in used when clock offset is unsupported, so
    `_ControlRow.configure(..., supported=False)` never touches a real
    Limits.Range object."""

    min = 0.0
    max = 0.0

"""BinnerPage: parameters, Start/Stop, a live results table, a pyqtgraph
efficiency curve, and a "Save as profile" button for `client/binner.py`.

Owns exactly one `BinnerRunner` at a time (recreated per sweep, since
`BinnerRunner` cannot be restarted once it has stopped) and forwards its
`save-as-profile` action to `IpcBridge.call(METHOD_SAVE_PROFILE, ...)` so
the resulting Profile is persisted daemon-side like any other profile
(docs/PROTOCOL.md `save_profile`).
"""

from __future__ import annotations

import logging

import pyqtgraph as pg
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from shared.protocol import METHOD_SAVE_PROFILE, Profile

from ...binner import (
    BinnerRunner,
    DEFAULT_COOLDOWN_S,
    DEFAULT_FLOOR_MV,
    DEFAULT_REPEATS,
    DEFAULT_SECONDS,
    DEFAULT_STEP_MV,
)
from ...workload import NullThroughput, build_throughput_source
from ...workload_identity import WorkloadSelection
from ..primitives import stamp_hhmm

log = logging.getLogger("client.ui.binner_page")

_TABLE_HEADERS = (
    "Step",
    "mV",
    "Mean W",
    "Max Tj (C)",
    "Mean gfx MHz",
    "Mean busy %",
    "tok/s",
    "tok/J",
    "Efficiency",
    "Stable",
)


class BinnerPage(QWidget):
    """The Binner page: configure and run an undervolt sweep against the
    connected daemon, watch it progress live, then save the resulting
    Profile."""

    #: Re-emits the runner's finished Profile (or None) so MainWindow can
    #: wire it to e.g. profile_manager.accept_profile.
    sweep_finished = Signal(object)

    def __init__(self, ipc_bridge, endpoint: str, gpu: str, parent: QWidget | None = None):
        super().__init__(parent)
        self._bridge = ipc_bridge
        self._endpoint = endpoint
        self._gpu = gpu
        self._runner: BinnerRunner | None = None
        self._last_profile: Profile | None = None
        self._workload_selection: WorkloadSelection | None = None
        self._throughput_override = False

        self._build_ui()
        self._update_buttons(running=False)

    # -- external wiring ---------------------------------------------------

    def set_endpoint(self, endpoint: str) -> None:
        self._endpoint = endpoint

    def set_gpu(self, gpu: str) -> None:
        """Called by MainWindow when the gpu selector changes; ignored
        while a sweep is running (switching mid-sweep would corrupt it)."""
        if self._runner is not None and self._runner.running:
            return
        self._gpu = gpu

    @property
    def gpu(self) -> str:
        """The explicit GPU a future sweep will target."""
        return self._gpu

    @property
    def workload_selection(self) -> WorkloadSelection | None:
        return self._workload_selection

    @property
    def throughput_spec(self) -> str | None:
        """The selected adapter, unless the user explicitly overrode it."""
        if self._workload_selection is None:
            return None
        return self.throughput_edit.text().strip() or None

    def set_workload(self, selection: WorkloadSelection) -> None:
        """Use one discovered workload as the sweep source.

        This only changes client-side measurement input.  It intentionally
        does not call the daemon or apply a profile.  A value typed by an
        expert stays in place across later selections.
        """
        self._workload_selection = selection
        if not self._throughput_override:
            self.throughput_edit.setText(selection.throughput_spec)
        self.status_label.setText(
            f"Selected workload: {selection.identity.endpoint} ({selection.identity.gpu.confidence} GPU correlation)."
        )

    # -- UI construction -----------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        params_box = QGroupBox("Sweep parameters")
        form = QFormLayout(params_box)

        self.floor_spin = QSpinBox()
        self.floor_spin.setRange(-300, 0)
        self.floor_spin.setSuffix(" mV")
        self.floor_spin.setValue(DEFAULT_FLOOR_MV)
        form.addRow("Voltage floor", self.floor_spin)

        self.step_spin = QSpinBox()
        self.step_spin.setRange(1, 100)
        self.step_spin.setSuffix(" mV")
        self.step_spin.setValue(DEFAULT_STEP_MV)
        form.addRow("Step size", self.step_spin)

        self.seconds_spin = QDoubleSpinBox()
        self.seconds_spin.setRange(0.5, 3600.0)
        self.seconds_spin.setSuffix(" s")
        self.seconds_spin.setValue(DEFAULT_SECONDS)
        form.addRow("Seconds per step", self.seconds_spin)

        self.cooldown_spin = QDoubleSpinBox()
        self.cooldown_spin.setRange(0.0, 3600.0)
        self.cooldown_spin.setSuffix(" s")
        self.cooldown_spin.setValue(DEFAULT_COOLDOWN_S)
        self.cooldown_spin.setToolTip(
            "Seconds to wait between steps with no workload running, before\n"
            "applying the next offset. The offset already applied is left in\n"
            "place while it cools, so a sustained soak measures steady-state\n"
            "rather than a hot GPU carrying over from the last step."
        )
        form.addRow("Cool-down (s)", self.cooldown_spin)

        self.repeats_spin = QSpinBox()
        self.repeats_spin.setRange(1, 100)
        self.repeats_spin.setValue(DEFAULT_REPEATS)
        self.repeats_spin.setToolTip(
            "How many times to measure each offset. Repeats are averaged per\n"
            "offset before the best one is picked, so one lucky measurement\n"
            "cannot win the sweep."
        )
        form.addRow("Repeats per offset", self.repeats_spin)

        self.randomise_check = QCheckBox()
        self.randomise_check.setChecked(False)
        self.randomise_check.setToolTip(
            "Visit the offsets in a seeded random order instead of strictly\n"
            "descending. The baseline 0 mV step is always measured first. Only\n"
            "applies when there is more than one repeat per offset."
        )
        form.addRow("Randomise order", self.randomise_check)

        self.workload_edit = QLineEdit()
        self.workload_edit.setPlaceholderText("shell command, e.g. glmark2 (blank = built-in mock load)")
        form.addRow("Workload command", self.workload_edit)

        self.throughput_edit = QLineEdit()
        self.throughput_edit.setPlaceholderText(
            "llamacpp (default router) | llamacpp:host:port | http://host:port | blank = power/temp only"
        )
        self.throughput_edit.setToolTip(
            "Where to read real tokens/second from. A llama.cpp server publishes\n"
            "counters on its /metrics endpoint; with one configured the sweep\n"
            "scores each step in tokens per joule instead of the proxy.\n"
            "Leave blank and the sweep records power, temperature and clock only."
        )
        self.throughput_edit.textEdited.connect(self._mark_throughput_override)
        form.addRow("Throughput source", self.throughput_edit)

        layout.addWidget(params_box)

        button_row = QHBoxLayout()
        self.start_button = QPushButton("Start")
        self.start_button.clicked.connect(self._on_start_clicked)
        self.stop_button = QPushButton("Stop")
        self.stop_button.clicked.connect(self._on_stop_clicked)
        self.save_button = QPushButton("Save as profile")
        self.save_button.clicked.connect(self._on_save_clicked)
        button_row.addWidget(self.start_button)
        button_row.addWidget(self.stop_button)
        button_row.addWidget(self.save_button)
        button_row.addStretch(1)
        layout.addLayout(button_row)

        self.status_label = QLabel("Idle.")
        layout.addWidget(self.status_label)

        self.table = QTableWidget(0, len(_TABLE_HEADERS))
        self.table.setHorizontalHeaderLabels(_TABLE_HEADERS)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table)

        self.plot = pg.PlotWidget(title="Efficiency vs voltage offset")
        self.plot.setLabel("bottom", "Voltage offset", units="mV")
        self.plot.setLabel("left", "Efficiency (MHz*busy% / W)")
        self.plot.showGrid(x=True, y=True, alpha=0.3)
        self._curve = self.plot.plot([], [], pen=pg.mkPen(width=2), symbol="o")
        layout.addWidget(self.plot)

    def _mark_throughput_override(self, _text: str) -> None:
        self._throughput_override = True

    # -- start/stop ----------------------------------------------------------

    def _on_start_clicked(self) -> None:
        if self._runner is not None and self._runner.running:
            return
        self.table.setRowCount(0)
        self._curve.setData([], [])
        self._last_profile = None
        self.status_label.setText(f"Running sweep on {self._gpu} ...")

        throughput_source = build_throughput_source(self.throughput_edit.text())
        self.plot.setLabel(
            "left",
            "Efficiency (MHz*busy% / W)"
            if isinstance(throughput_source, NullThroughput)
            else "Throughput (tokens per joule)",
        )

        self._runner = BinnerRunner(
            self._endpoint,
            self._gpu,
            floor_mv=self.floor_spin.value(),
            step_mv=self.step_spin.value(),
            seconds=self.seconds_spin.value(),
            workload_cmd=self.workload_edit.text().strip() or None,
            throughput=throughput_source,
            cooldown_s=self.cooldown_spin.value(),
            repeats=self.repeats_spin.value(),
            randomise_order=self.randomise_check.isChecked(),
            parent=self,
        )
        self._runner.progress.connect(self._on_progress)
        self._runner.finished.connect(self._on_finished)
        self._runner.error.connect(self._on_error)
        self._runner.log.connect(self._on_log)
        self._update_buttons(running=True)
        self._runner.start()

    def _on_stop_clicked(self) -> None:
        if self._runner is not None:
            self.status_label.setText("Stopping (restoring last stable offset)...")
            self._runner.stop()

    def _update_buttons(self, *, running: bool) -> None:
        self.start_button.setEnabled(not running)
        self.stop_button.setEnabled(running)
        self.save_button.setEnabled(self._last_profile is not None and not running)

    # -- runner signal handlers ----------------------------------------------

    def _on_progress(self, step: dict) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)
        values = [
            str(step["index"]),
            str(step["voltage_offset_mv"]),
            f"{step['mean_power_w']:.1f}" if step["mean_power_w"] is not None else "-",
            f"{step['max_junction_c']:.1f}" if step["max_junction_c"] is not None else "-",
            f"{step['mean_gfx_clock_mhz']:.0f}" if step["mean_gfx_clock_mhz"] is not None else "-",
            f"{step['mean_busy_pct']:.1f}" if step["mean_busy_pct"] is not None else "-",
            f"{step['tokens_per_s']:.1f}" if step["tokens_per_s"] is not None else "-",
            f"{step['tokens_per_joule']:.4f}" if step["tokens_per_joule"] is not None else "-",
            f"{step['efficiency']:.3f}" if step["efficiency"] is not None else "-",
            "yes" if step["stable"] else "no",
        ]
        for col, value in enumerate(values):
            item = QTableWidgetItem(value)
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, col, item)

        xs, ys = self._curve.getData()
        xs = list(xs) if xs is not None else []
        ys = list(ys) if ys is not None else []
        # Plot the real measurement when there is one; the proxy is the
        # fallback, matching how the profile picks its best step.
        score = step["tokens_per_joule"]
        if score is None:
            score = step["efficiency"]
        if score is not None:
            xs.append(step["voltage_offset_mv"])
            ys.append(score)
            self._curve.setData(xs, ys)

    def _on_finished(self, profile: object) -> None:
        self._last_profile = profile if isinstance(profile, Profile) else None
        self._update_buttons(running=False)
        if self._last_profile is not None:
            self.status_label.setText(
                f"Sweep finished: {self._last_profile.description}"
            )
        else:
            self.status_label.setText("Sweep finished with no stable steps recorded.")
        self.sweep_finished.emit(self._last_profile)
        if self._runner is not None:
            self._runner.close()
            self._runner.deleteLater()
            self._runner = None

    def _on_error(self, message: str) -> None:
        self.status_label.setText(f"Error: {message}")
        log.warning("binner error: %s", message)

    def _on_log(self, message: str) -> None:
        log.info("%s", message)

    # -- save as profile -------------------------------------------------------

    def _on_save_clicked(self) -> None:
        if self._last_profile is None:
            return
        profile = self._last_profile

        def _on_result(saved: dict) -> None:
            # What the daemon holds, not what was sent: `save_profile` stores
            # the profile and returns the stored object (daemon/ipc_server.py),
            # so this line names what is now in the store. It does not say
            # "Read back": a save reads no device at all, and a receipt that
            # claims one would be a lie about where the number came from
            # (spec sec 4.4 asked for a read-back; this path has none to give,
            # so it says what it does have).
            self.status_label.setText(self._saved_line(saved))
            self.status_label.setToolTip(
                "The daemon stored the sweep's result and returned it; the values are the "
                "measurement this client took, not a device read-back. Saving a profile "
                "applies nothing and reads nothing."
            )

        def _on_error(message: str) -> None:
            # The raw reason, unwrapped, so a bug report is possible.
            self.status_label.setText(f"Save failed: {message}")
            QMessageBox.warning(self, "Save profile failed", message)

        self._bridge.call(METHOD_SAVE_PROFILE, {"profile": profile.to_dict()}, _on_result, _on_error)

    @staticmethod
    def _saved_line(saved: dict) -> str:
        """The acknowledgement for a saved profile: what was stored, and when
        the sweep measured it.

        The values are the daemon's echo of the profile it stored, and the
        time is the profile's own `created` stamp, so the line says when the
        measurement behind the profile was taken rather than when the button
        was pressed. Both are rendered by `stamp_hhmm`, which renders every
        stamp on the same local clock (see `primitives.parse_stamp`), so this
        line and a device read-back on the same page never disagree about
        what "15:04" means. Deliberately not worded as a read-back: this path
        reads no device, and `save_profile` does not apply the profile either.
        """
        name = saved.get("name", "?")
        values: list[str] = []
        offset = saved.get("voltage_offset_mv")
        if offset is not None:
            values.append(f"{int(offset):+d} mV")
        cap = saved.get("power_cap_w")
        if cap is not None:
            values.append(f"{cap:g} W")
        summary = " / ".join(values) if values else "no tuned values"
        when = stamp_hhmm(saved.get("created"))
        if when is None:
            return f"Saved profile {name!r}: {summary}, measurement time not reported."
        return f"Saved profile {name!r}: {summary}, measured {when}."

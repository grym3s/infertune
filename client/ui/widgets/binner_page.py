"""BinnerPage: parameters, Start/Stop, a live results table, a pyqtgraph
efficiency curve, and a "Save as profile" button for `client/binner.py`.

Owns exactly one `BinnerRunner` at a time (recreated per sweep, since
`BinnerRunner` cannot be restarted once it has stopped) and forwards its
`save-as-profile` action to `IpcBridge.call(METHOD_SAVE_PROFILE, ...)` so
the resulting Profile is persisted daemon-side like any other profile
(docs/PROTOCOL.md `save_profile`).
"""

from __future__ import annotations

import json
import logging
import os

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
    default_results_dir,
)
from ...campaign import CampaignRecord
from ...optimization import OptimizationController
from ...workload import NullThroughput, build_throughput_source
from ...workload_identity import WorkloadSelection
from ..accessibility import name_control, set_status_text, set_tab_chain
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
        self._campaign: CampaignRecord | None = None
        self._baseline_directory = os.path.join(default_results_dir(), "baselines")
        self._daemon_connected = False
        self._review_operation_running = False

        self._build_ui()
        if self._bridge is not None:
            self._bridge.connected.connect(self._on_daemon_connected)
            self._bridge.disconnected.connect(self._on_daemon_disconnected)
        self._update_buttons(running=False)

    # -- external wiring ---------------------------------------------------

    def set_endpoint(self, endpoint: str) -> None:
        self._endpoint = endpoint

    def set_gpu(self, gpu: str) -> None:
        """Called by MainWindow when the gpu selector changes; ignored
        while a sweep is running (switching mid-sweep would corrupt it)."""
        if self._runner is not None and self._runner.running:
            return
        if gpu == self._gpu:
            return
        self._gpu = gpu
        self._last_profile = None
        self._campaign = None
        self._baseline_directory = os.path.join(default_results_dir(), "baselines")
        self.table.setRowCount(0)
        self._curve.setData([], [])
        set_status_text(self.campaign_outcome_label, "No campaign evidence available for this GPU.")
        set_status_text(self.restore_label, "")
        set_status_text(self.analysis_label, "")
        set_status_text(self.proposal_label, "")
        set_status_text(self.status_label, f"Selected GPU {gpu}; previous sweep and campaign results cleared. Run a new campaign on this GPU.")
        self._update_buttons(running=False)
        self._update_action_descriptions()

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
        set_status_text(self.status_label,
            f"Selected workload: {selection.identity.endpoint} ({selection.identity.gpu.confidence} GPU correlation)."
        )
        self._update_action_descriptions()

    def _update_action_descriptions(self) -> None:
        target = f"GPU {self._gpu}"
        source = self._workload_selection.identity.endpoint if self._workload_selection else "configured workload"
        self.start_button.setAccessibleDescription(f"Start benchmark of {source} on {target}")
        self.stop_button.setAccessibleDescription(f"Abort benchmark on {target} and restore the stable offset")
        self.save_button.setAccessibleDescription(f"Save measured benchmark result for {target} as a profile")
        if self._campaign is None:
            self.adopt_proposal_button.setAccessibleDescription(f"No reviewed campaign proposal for {target}; run a campaign first")
        else:
            self.adopt_proposal_button.setAccessibleDescription(f"Apply reviewed campaign proposal to {target}")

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
        self.workload_edit.setPlaceholderText("shell command, e.g. glmark2 (blank = selected existing workload)")
        form.addRow("Workload command", self.workload_edit)

        self.throughput_edit = QLineEdit()
        self.throughput_edit.setPlaceholderText(
            "llamacpp (default router) | llamacpp:host:port | http://host:port | blank = no workload source"
        )
        self.throughput_edit.setToolTip(
            "Where to read real tokens/second from. A llama.cpp server publishes\n"
            "counters on its /metrics endpoint; with one configured the sweep\n"
            "scores each step in tokens per joule instead of the proxy.\n"
            "With a selected source, a blank workload command measures that existing workload; otherwise the sweep fails closed."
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

        review_box = QGroupBox("Campaign review")
        review_layout = QVBoxLayout(review_box)
        self.campaign_outcome_label = QLabel("No campaign evidence available.")
        self.restore_label = QLabel("")
        self.analysis_label = QLabel("")
        self.proposal_label = QLabel("")
        for label in (self.campaign_outcome_label, self.restore_label, self.analysis_label, self.proposal_label):
            label.setWordWrap(True)
            review_layout.addWidget(label)
        review_buttons = QHBoxLayout()
        self.save_proposal_button = QPushButton("Save proposal")
        self.save_proposal_button.clicked.connect(self._on_save_proposal_clicked)
        self.adopt_proposal_button = QPushButton("Adopt / apply proposal")
        self.adopt_proposal_button.clicked.connect(self._on_adopt_proposal_clicked)
        review_buttons.addWidget(self.save_proposal_button)
        review_buttons.addWidget(self.adopt_proposal_button)
        review_buttons.addStretch(1)
        review_layout.addLayout(review_buttons)
        layout.addWidget(review_box)

        self.status_label = QLabel("Idle.")
        layout.addWidget(self.status_label)

        self.table = QTableWidget(0, len(_TABLE_HEADERS))
        self.table.setHorizontalHeaderLabels(_TABLE_HEADERS)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        layout.addWidget(self.table)

        self.plot = pg.PlotWidget(title="Efficiency vs voltage offset")
        self.plot.setLabel("bottom", "Voltage offset", units="mV")
        self.plot.setLabel("left", "Efficiency (MHz*busy% / W)")
        self.plot.showGrid(x=True, y=True, alpha=0.3)
        self._curve = self.plot.plot([], [], pen=pg.mkPen(width=2), symbol="o")
        layout.addWidget(self.plot)
        for widget, name, description in (
            (self.floor_spin, "Voltage floor", "Lowest voltage offset in the benchmark sweep"),
            (self.step_spin, "Voltage step", "Voltage offset change between benchmark steps"),
            (self.seconds_spin, "Seconds per step", "Measurement time for each voltage step"),
            (self.cooldown_spin, "Cool-down seconds", "Pause between benchmark steps"),
            (self.repeats_spin, "Repeats per offset", "Number of measurements averaged at each offset"),
            (self.randomise_check, "Randomise offset order", "Visit offsets in seeded random order after baseline"),
            (self.workload_edit, "Workload command", "Optional command to run during benchmark"),
            (self.throughput_edit, "Throughput source", "Source for measured tokens per second"),
            (self.start_button, "Start benchmark", "Start benchmark sweep"),
            (self.stop_button, "Stop benchmark", "Abort benchmark and restore the stable offset"),
            (self.save_button, "Save benchmark profile", "Save measured benchmark result as a profile"),
            (self.save_proposal_button, "Save campaign proposal", "Save reviewed campaign proposal without applying"),
            (self.adopt_proposal_button, "Adopt campaign proposal", "Apply reviewed campaign proposal"),
            (self.table, "Benchmark measurements", "Read measured voltage, power, throughput, and stability for each step"),
        ):
            name_control(widget, name, description)
        for spin in (self.floor_spin, self.step_spin, self.seconds_spin, self.cooldown_spin, self.repeats_spin):
            name_control(spin.lineEdit(), spin.accessibleName(), spin.accessibleDescription())
        name_control(self.plot, "Benchmark efficiency chart", "Visual summary of measured efficiency by voltage offset; values are in the measurement table")
        self.plot.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.plot.viewport().setFocusPolicy(Qt.FocusPolicy.NoFocus)
        for label, name in (
            (self.campaign_outcome_label, "Campaign outcome"),
            (self.restore_label, "Campaign restore result"),
            (self.analysis_label, "Campaign analysis"),
            (self.proposal_label, "Campaign proposal"),
            (self.status_label, "Benchmark status"),
        ):
            label.setAccessibleName(name)
            set_status_text(label, label.text())
        self._update_action_descriptions()
        set_tab_chain(
            self.floor_spin, self.step_spin, self.seconds_spin, self.cooldown_spin,
            self.repeats_spin, self.randomise_check, self.workload_edit, self.throughput_edit,
            self.start_button, self.stop_button, self.save_button,
            self.save_proposal_button, self.adopt_proposal_button, self.table,
        )

    def _mark_throughput_override(self, _text: str) -> None:
        self._throughput_override = True

    # -- start/stop ----------------------------------------------------------

    def _on_start_clicked(self) -> None:
        if self._runner is not None and self._runner.running:
            return
        self.table.setRowCount(0)
        self._curve.setData([], [])
        self._last_profile = None
        set_status_text(self.status_label, f"Running sweep on {self._gpu} ...")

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
        self._runner.campaign_finished.connect(self._on_campaign_finished)
        self._runner.error.connect(self._on_error)
        self._runner.log.connect(self._on_log)
        self._update_buttons(running=True)
        self._runner.start()

    def _on_stop_clicked(self) -> None:
        if self._runner is not None:
            set_status_text(self.status_label, "Stopping (restoring last stable offset)...")
            self._runner.stop()

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.key() == Qt.Key_Escape and self._runner is not None and self._runner.running:
            self._on_stop_clicked()
            event.accept()
            return
        super().keyPressEvent(event)

    def _update_buttons(self, *, running: bool) -> None:
        self.start_button.setEnabled(not running)
        self.stop_button.setEnabled(running)
        self.save_button.setEnabled(self._last_profile is not None and not running)
        self._update_review_controls()

    def _update_review_controls(self) -> None:
        record = self._campaign
        has_proposal = (
            record is not None
            and (record.hardware.get("gpu") or record.hardware.get("id")) == self._gpu
            and record.proposed_profile is not None
        )
        connected = self._daemon_connected and self._bridge is not None
        self.save_proposal_button.setEnabled(bool(has_proposal and connected and not self._review_operation_running))
        adoptable = bool(
            has_proposal
            and record is not None
            and record.outcome == "completed"
            and record.restore.confirmed
            and connected
            and not self._review_operation_running
        )
        self.adopt_proposal_button.setEnabled(adoptable)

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
            set_status_text(self.status_label,
                f"Sweep finished: {self._last_profile.description}"
            )
        else:
            set_status_text(self.status_label, "Sweep finished with no stable steps recorded.")
        self.sweep_finished.emit(self._last_profile)
        if self._runner is not None:
            self._runner.close()
            self._runner.deleteLater()
            self._runner = None

    def _on_daemon_connected(self, _info: object) -> None:
        self._daemon_connected = True
        self._update_review_controls()

    def _on_daemon_disconnected(self, _reason: str) -> None:
        self._daemon_connected = False
        self._update_review_controls()

    def _on_campaign_finished(self, campaign: object) -> None:
        if not isinstance(campaign, CampaignRecord):
            return
        campaign_gpu = campaign.hardware.get("gpu") or campaign.hardware.get("id")
        if campaign_gpu != self._gpu:
            set_status_text(self.status_label, f"Ignored campaign for GPU {campaign_gpu}; selected GPU is {self._gpu}.")
            return
        self._campaign = campaign
        if self._runner is not None:
            self._baseline_directory = os.path.join(self._runner.results_dir, "baselines")
        set_status_text(self.campaign_outcome_label, f"Campaign outcome: {campaign.outcome} (id: {campaign.id}).")
        restore = campaign.restore
        restore_text = "confirmed" if restore.confirmed else "NOT confirmed"
        restore_reason = f" Reason: {restore.reason}" if restore.reason else ""
        set_status_text(self.restore_label, f"Pre-campaign restore: {restore_text}.{restore_reason}")
        rejected = campaign.analysis.get("rejected_samples", {})
        reasons = "; ".join(f"{offset} mV: {reason}" for offset, reason in rejected.items()) if rejected else "none"
        errors = "; ".join(campaign.errors) if campaign.errors else "none"
        set_status_text(self.analysis_label, f"Analysis/rejections: {reasons}. Campaign errors: {errors}.")
        proposal = campaign.proposed_profile
        if proposal is None:
            withheld = (
                f"campaign outcome is {campaign.outcome}"
                if campaign.outcome != "completed"
                else "pre-campaign restore was not confirmed"
            )
            set_status_text(self.proposal_label,
                f"Proposed values/provenance: no proposal was produced because {withheld}."
            )
        else:
            values = ", ".join(
                f"{key}={proposal[key]}" for key in ("power_cap_w", "voltage_offset_mv", "clock_offset_mhz")
                if proposal.get(key) is not None
            ) or "no tunable values"
            provenance = proposal.get("provenance", {})
            set_status_text(self.proposal_label,
                f"Proposed values: {values}. Provenance: {json.dumps(dict(provenance), sort_keys=True)}"
            )
        self._update_review_controls()
        self._update_action_descriptions()

    def _run_review_operation(self, action: str) -> None:
        record = self._campaign
        if record is None or self._bridge is None:
            return
        if (record.hardware.get("gpu") or record.hardware.get("id")) != self._gpu:
            return
        if action == "adopt" and (record.outcome != "completed" or not record.restore.confirmed):
            return
        self._review_operation_running = True
        self._update_review_controls()

        async def operation(rpc):
            controller = OptimizationController(rpc, self._baseline_directory)
            controller.review(record)
            return await (controller.save_proposal() if action == "save" else controller.adopt_proposal())

        def succeeded(result: object) -> None:
            self._review_operation_running = False
            if action == "save":
                name = result.get("name", "proposal") if isinstance(result, dict) else "proposal"
                set_status_text(self.status_label, f"Proposal saved as {name!r}; it was not applied.")
            else:
                name = getattr(result, "profile_name", "proposal")
                set_status_text(self.status_label, f"Proposal {name!r} adopted after daemon read-back confirmation.")
            self._update_review_controls()

        def failed(message: str) -> None:
            self._review_operation_running = False
            set_status_text(self.status_label, f"Proposal {action} failed: {message}")
            self._update_review_controls()

        call_operation = getattr(self._bridge, "call_operation", None)
        if not callable(call_operation):
            failed("review operations are unavailable until the daemon bridge is ready")
            return
        call_operation(operation, succeeded, failed)

    def _on_save_proposal_clicked(self) -> None:
        self._run_review_operation("save")

    def _on_adopt_proposal_clicked(self) -> None:
        self._run_review_operation("adopt")

    def _on_error(self, message: str) -> None:
        set_status_text(self.status_label, f"Error: {message}")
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
            set_status_text(self.status_label, self._saved_line(saved))
            self.status_label.setToolTip(
                "The daemon stored the sweep's result and returned it; the values are the "
                "measurement this client took, not a device read-back. Saving a profile "
                "applies nothing and reads nothing."
            )

        def _on_error(message: str) -> None:
            # The raw reason, unwrapped, so a bug report is possible.
            set_status_text(self.status_label, f"Save failed: {message}")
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

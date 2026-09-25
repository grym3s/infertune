"""PmPage: the live runtime-PM (Sleep) view.

Answers, in one look, whether the GPU can actually reach D3cold right now and
if not, what is in the way: the DRM nodes mapped to the card's PCI address,
`power/control`, `runtime_status`, `power_state`, the active/suspended split,
the autosuspend delay, a table of every process holding the device node
open, the blockers, and the plain-English verdict and reason from
`client.pmdiag`.

Nothing here is invented: a value that could not be read shows as "unknown"
and the reason sentence stays non-empty. The reader is deliberately not run
during construction (building the page never touches sysfs), and the PCI
address and every path root can be injected so a test drives it entirely
from synthetic data. It reads only; it never writes, kills or changes a
thing.
"""

from __future__ import annotations

import logging

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...pmdiag import (
    DEFAULT_DRM_ROOT,
    DEFAULT_NODE_ROOT,
    DEFAULT_PROC_ROOT,
    DEFAULT_SYS_ROOT,
    PmDiagnosis,
    diagnose,
    first_card_address,
    format_duration_ms,
)
from ..accessibility import name_control, set_status_text, set_tab_chain

log = logging.getLogger("client.ui.pm_page")

_UNKNOWN = "unknown"

#: The metric rows, in display order.
_ROWS = (
    "PCI address",
    "DRM nodes",
    "control",
    "runtime status",
    "power state",
    "Suspended share",
    "Active time",
    "Suspended time",
    "Autosuspend delay",
    "Connected display",
    "Can sleep",
    "Verdict",
)

#: Column indexes.
_COL_METRIC = 0
_COL_VALUE = 1

#: Holder table columns.
_HOLDER_HEADERS = ("PID", "Command", "Device")

_NOTE = (
    "This page only reads. A card that is awake with no named holder is reported as "
    "explained-by-nothing rather than as healthy: a process that opens and closes the "
    "device faster than the autosuspend delay is invisible to one sample, so an "
    "unexplained awake card is an open question to re-check, not a pass. If the VRAM "
    "eviction guard is named as a blocker, that hold is intentional and protective, not "
    "a fault."
)


class PmPage(QWidget):
    """The Sleep page: does the card reach D3cold, and what is stopping it."""

    #: Emitted with the `PmDiagnosis` each time this page renders one. The
    #: Dashboard uses it to show the suspended share it cannot measure
    #: itself: this page did the read on an explicit Refresh, and the value
    #: is forwarded rather than re-measured, so the Dashboard never reads a
    #: device attribute of its own.
    diagnosed = Signal(object)

    def __init__(
        self,
        bridge=None,
        *,
        pci_address: str | None = None,
        sys_root: str = DEFAULT_SYS_ROOT,
        proc_root: str = DEFAULT_PROC_ROOT,
        drm_root: str = DEFAULT_DRM_ROOT,
        node_root: str = DEFAULT_NODE_ROOT,
        guard_holding: bool | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._bridge = bridge
        self._pci_address = pci_address
        self._sys_root = sys_root
        self._proc_root = proc_root
        self._drm_root = drm_root
        self._node_root = node_root
        self._guard_holding = guard_holding
        self._diagnosis: PmDiagnosis | None = None

        self._build_ui()

    # -- external wiring ---------------------------------------------------

    def set_pci_address(self, pci_address: str | None) -> None:
        """Re-target the page; the next `refresh` diagnoses this address."""
        self._pci_address = pci_address
        self.refresh_button.setAccessibleDescription(
            f"Diagnose runtime power management for {pci_address or 'selected GPU'}"
        )

    def set_guard_holding(self, holding: bool | None) -> None:
        """Record the tuner's own eviction-guard state for the next refresh."""
        self._guard_holding = holding

    def refresh(self) -> None:
        """Re-diagnose and render. Never raises and never blocks on a probe."""
        pci_address = self._pci_address or first_card_address(drm_root=self._drm_root)
        try:
            diagnosis = diagnose(
                pci_address=pci_address,
                sys_root=self._sys_root,
                proc_root=self._proc_root,
                drm_root=self._drm_root,
                node_root=self._node_root,
                guard_holding=self._guard_holding,
            )
        except Exception as exc:  # noqa: BLE001 - a diagnosis must never crash the UI
            log.warning("pm diagnosis failed: %s", exc)
            set_status_text(self.status_label, f"error: {exc}")
            return
        self._render(diagnosis)

    @property
    def diagnosis(self) -> PmDiagnosis | None:
        """The last rendered diagnosis, or None before the first refresh."""
        return self._diagnosis

    # -- UI construction ---------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        heading = QLabel("Sleep")
        heading.setStyleSheet("font-size: 18px; font-weight: 700;")
        #: Exposed so the page that hosts this card can hide it: Sleep is not
        #: a standalone page any more (spec sec 7), so its own page heading
        #: would be a second title under the card's.
        self.heading = heading
        layout.addWidget(heading)

        button_row = QHBoxLayout()
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        button_row.addWidget(self.refresh_button)
        button_row.addStretch(1)
        layout.addLayout(button_row)

        self.status_label = QLabel("Not sampled yet. Press Refresh to read the card's power state.")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.table = QTableWidget(len(_ROWS), 2)
        self.table.setHorizontalHeaderLabels(("Metric", "Value"))
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        self.table.verticalHeader().setVisible(False)
        for row, name in enumerate(_ROWS):
            metric_item = QTableWidgetItem(name)
            value_item = QTableWidgetItem(_UNKNOWN)
            value_item.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, _COL_METRIC, metric_item)
            self.table.setItem(row, _COL_VALUE, value_item)
        layout.addWidget(self.table)

        layout.addWidget(QLabel("Processes holding the device open:"))
        self.holders_table = QTableWidget(0, len(_HOLDER_HEADERS))
        self.holders_table.setHorizontalHeaderLabels(_HOLDER_HEADERS)
        self.holders_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.holders_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.holders_table.setTabKeyNavigation(False)
        self.holders_table.verticalHeader().setVisible(False)
        layout.addWidget(self.holders_table)

        self.blockers_label = QLabel("Blockers: unknown")
        self.blockers_label.setWordWrap(True)
        layout.addWidget(self.blockers_label)

        self.reason_label = QLabel("The card has not been diagnosed yet.")
        self.reason_label.setWordWrap(True)
        self.reason_label.setProperty("numeric", "true")
        layout.addWidget(self.reason_label)

        self.note_label = QLabel(_NOTE)
        self.note_label.setWordWrap(True)
        self.note_label.setObjectName("PmSleepNote")
        layout.addWidget(self.note_label)

        layout.addStretch(1)
        name_control(self.refresh_button, "Refresh GPU sleep diagnosis", f"Diagnose runtime power management for {self._pci_address or 'selected GPU'}")
        name_control(self.table, "GPU sleep metrics", "Read device power state and runtime PM measurements")
        name_control(self.holders_table, "Processes holding GPU device open", "Inspect processes and device nodes blocking sleep")
        self.status_label.setAccessibleName("Sleep diagnosis status")
        self.blockers_label.setAccessibleName("GPU sleep blockers")
        self.reason_label.setAccessibleName("GPU sleep verdict")
        for label in (self.status_label, self.blockers_label, self.reason_label):
            set_status_text(label, label.text())
        set_tab_chain(self.refresh_button, self.table, self.holders_table)

    # -- rendering ---------------------------------------------------------

    def row_value(self, name: str) -> str:
        """The rendered value for a named metric row (or "unknown")."""
        for row, label in enumerate(_ROWS):
            if label == name:
                item = self.table.item(row, _COL_VALUE)
                return item.text() if item is not None else _UNKNOWN
        return _UNKNOWN

    def _set_row(self, name: str, value: str) -> None:
        for row, label in enumerate(_ROWS):
            if label == name:
                item = self.table.item(row, _COL_VALUE)
                if item is not None:
                    item.setText(value)
                return

    def _render(self, diagnosis: PmDiagnosis) -> None:
        self._diagnosis = diagnosis

        self._set_row("PCI address", diagnosis.pci_address or "not found")
        self._set_row(
            "DRM nodes", ", ".join(diagnosis.drm_nodes) if diagnosis.drm_nodes else "none found"
        )
        self._set_row("control", diagnosis.control or _UNKNOWN)
        self._set_row("runtime status", diagnosis.runtime_status or _UNKNOWN)
        self._set_row("power state", diagnosis.power_state or _UNKNOWN)
        self._set_row("Suspended share", self._fraction_text(diagnosis.suspended_fraction))
        self._set_row("Active time", format_duration_ms(diagnosis.active_ms))
        self._set_row("Suspended time", format_duration_ms(diagnosis.suspended_ms))
        self._set_row("Autosuspend delay", self._delay_text(diagnosis.autosuspend_delay_ms))
        self._set_row("Connected display", self._tri_text(diagnosis.connected_display))
        self._set_row("Can sleep", self._tri_text(diagnosis.can_sleep))
        self._set_row("Verdict", diagnosis.verdict)

        self._render_holders(diagnosis)

        if diagnosis.blockers:
            set_status_text(self.blockers_label, "Blockers: " + ", ".join(diagnosis.blockers))
        else:
            set_status_text(self.blockers_label, "Blockers: none")

        set_status_text(self.reason_label, diagnosis.reason or "No reason was reported.")

        target = diagnosis.pci_address or "no card found"
        set_status_text(self.status_label, f"{target}: {diagnosis.verdict}.")

        # Forward the freshly-read diagnosis so the Dashboard can render the
        # suspended share (its headline claim) without measuring anything.
        self.diagnosed.emit(diagnosis)

    def _render_holders(self, diagnosis: PmDiagnosis) -> None:
        self.holders_table.setRowCount(0)
        for holder in diagnosis.holders:
            row = self.holders_table.rowCount()
            self.holders_table.insertRow(row)
            values = (str(holder.pid), holder.command, holder.device)
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                self.holders_table.setItem(row, col, item)

    @staticmethod
    def _fraction_text(fraction: float | None) -> str:
        if fraction is None:
            return _UNKNOWN
        return f"{fraction:.1%}"

    @staticmethod
    def _delay_text(delay_ms: int | None) -> str:
        if delay_ms is None:
            return _UNKNOWN
        return f"{delay_ms} ms"

    @staticmethod
    def _tri_text(value: bool | None) -> str:
        if value is True:
            return "yes"
        if value is False:
            return "no"
        return _UNKNOWN

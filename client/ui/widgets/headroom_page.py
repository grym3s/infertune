"""HeadroomPage: the live VRAM headroom and hold-awake view.

Shows, for the daemon's eviction guard, the VRAM in use, the total GTT, the
free room (which can be negative when a model overflows the whole GTT), the
used fraction, the guard's engage threshold, whether a hold is currently
active, and the plain-English verdict and reason from `client.headroom`.

Nothing here is invented: a missing measurement renders as "unknown" and the
reason sentence says what is missing. The page reads only the
`eviction_guard` block of the daemon status and never needs a fixed GPU: it
renders the selected GPU when it knows one, otherwise the first GPU the
guard reports.
"""

from __future__ import annotations

import logging

from PySide6.QtCore import Qt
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

from shared.protocol import METHOD_DAEMON_STATUS

from ...headroom import (
    EVICTION_GUARD_STATUS_KEY,
    assess_from_status,
    format_bytes,
)
from ..accessibility import name_control, set_status_text, set_tab_chain

log = logging.getLogger("client.ui.headroom_page")

_UNKNOWN = "unknown"

#: The metric rows, in display order.
_ROWS = (
    "VRAM used",
    "GTT total",
    "Free",
    "Used fraction",
    "Engage threshold",
    "Hold active",
    "Verdict",
)

#: Column indexes.
_COL_METRIC = 0
_COL_VALUE = 1

_NOTE = (
    "A hold is intentional and protective, not an error. When VRAM in use is at or "
    "above the guard's margin of total GTT, the daemon writes power/control = on and "
    "keeps the card awake so the kernel cannot runtime-suspend it (a D3cold eviction "
    "with an overflowing model is what freezes the whole machine). The hold is dropped "
    "again once usage falls well below the margin, so the card may still be held "
    "briefly after usage has just dropped."
)


class HeadroomPage(QWidget):
    """The Headroom page: VRAM headroom against the eviction margin, plus the
    hold-awake state and the reason for it."""

    def __init__(self, bridge=None, *, gpu: str | None = None, parent: QWidget | None = None):
        super().__init__(parent)
        self._bridge = bridge
        self._gpu = gpu

        self._build_ui()

    # -- external wiring ---------------------------------------------------

    def set_gpu(self, gpu: str) -> None:
        """Re-target the page at `gpu`; the next `set_status` renders it."""
        self._gpu = gpu
        self.refresh_button.setAccessibleDescription(f"Read VRAM headroom for GPU {gpu}")

    @property
    def gpu(self) -> str | None:
        """The explicitly targeted GPU, if correlation established one."""
        return self._gpu

    def refresh(self) -> None:
        """Ask the daemon for its status and render the guard block."""
        if self._bridge is None:
            return
        self._bridge.call(METHOD_DAEMON_STATUS, {}, self.set_status, self._on_error)

    def _on_error(self, message: str) -> None:
        set_status_text(self.status_label, f"error: {message}")

    # -- UI construction ---------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        heading = QLabel("Headroom")
        heading.setStyleSheet("font-size: 18px; font-weight: 700;")
        #: Exposed so the page that hosts this card can hide it: Headroom is
        #: not a standalone page any more (spec sec 7), so its own page
        #: heading would be a second title under the card's.
        self.heading = heading
        layout.addWidget(heading)

        button_row = QHBoxLayout()
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        button_row.addWidget(self.refresh_button)
        button_row.addStretch(1)
        layout.addLayout(button_row)

        self.status_label = QLabel("Not polled yet. Press Refresh to read the eviction guard.")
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

        self.reason_label = QLabel("VRAM headroom has not been assessed yet.")
        self.reason_label.setWordWrap(True)
        self.reason_label.setProperty("numeric", "true")
        layout.addWidget(self.reason_label)

        self.note_label = QLabel(_NOTE)
        self.note_label.setWordWrap(True)
        self.note_label.setObjectName("HeadroomHoldNote")
        layout.addWidget(self.note_label)

        layout.addStretch(1)
        name_control(self.refresh_button, "Refresh GPU headroom", f"Read VRAM headroom for GPU {self._gpu or 'selected GPU'}")
        name_control(self.table, "VRAM headroom metrics", "Read daemon-reported VRAM, GTT, and hold metrics")
        self.status_label.setAccessibleName("Headroom status")
        self.reason_label.setAccessibleName("Headroom verdict")
        set_status_text(self.status_label, self.status_label.text())
        set_status_text(self.reason_label, self.reason_label.text())
        set_tab_chain(self.refresh_button, self.table)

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

    def set_status(self, status: dict) -> None:
        """Render one daemon status dict.

        Safe with a missing guard block (an older daemon), a guard block with
        no per-GPU entry, or a completely empty dict: every unknown value
        renders as "unknown" and the reason sentence stays non-empty.
        """
        assessment = assess_from_status(status)
        block, entry, gpu = self._select_entry(status)

        self._set_row("VRAM used", format_bytes(assessment.vram_used_bytes))
        self._set_row("GTT total", format_bytes(assessment.gtt_total_bytes))
        self._set_row("Free", self._free_text(assessment.free_bytes))
        self._set_row("Used fraction", self._fraction_text(assessment.used_fraction))
        self._set_row("Engage threshold", format_bytes(assessment.engage_at_bytes))
        self._set_row("Hold active", self._hold_text(entry))
        self._set_row("Verdict", assessment.verdict)

        set_status_text(self.reason_label, assessment.reason)

        if block is None:
            set_status_text(self.status_label,
                "The daemon did not report an eviction_guard block (an older daemon may "
                "not send it)."
            )
        elif gpu is None:
            set_status_text(self.status_label,
                "The eviction guard has not reported any per-GPU measurements yet."
            )
        else:
            enabled_text = self._enabled_text(block)
            set_status_text(self.status_label, f"GPU {gpu}; eviction guard {enabled_text}.")

    def _select_entry(self, status: dict):
        """Return (guard block, this GPU's entry, gpu id) from a status dict.

        Any part that is missing or malformed comes back as None, so the
        caller renders "unknown" rather than a guessed value.
        """
        if not isinstance(status, dict):
            return None, None, None
        block = status.get(EVICTION_GUARD_STATUS_KEY)
        if not isinstance(block, dict):
            return None, None, None
        gpus = block.get("gpus")
        if not isinstance(gpus, dict) or not gpus:
            return block, None, None
        keys = [key for key in gpus if isinstance(key, str)]
        if not keys:
            return block, None, None
        if self._gpu is not None and self._gpu in gpus:
            gpu = self._gpu
        else:
            gpu = sorted(keys)[0]
        entry = gpus[gpu]
        if not isinstance(entry, dict):
            return block, None, gpu
        return block, entry, gpu

    @staticmethod
    def _enabled_text(block: dict) -> str:
        enabled = block.get("enabled")
        if enabled is True:
            return "enabled"
        if enabled is False:
            return "disabled"
        return "state unknown"

    @staticmethod
    def _free_text(free_bytes) -> str:
        if free_bytes is None:
            return _UNKNOWN
        text = format_bytes(free_bytes)
        if free_bytes < 0:
            text = f"{text} (over the GTT total)"
        return text

    @staticmethod
    def _fraction_text(used_fraction) -> str:
        if used_fraction is None:
            return _UNKNOWN
        return f"{used_fraction:.1%}"

    @staticmethod
    def _hold_text(entry) -> str:
        if not isinstance(entry, dict):
            return _UNKNOWN
        holding = entry.get("holding")
        if holding is True:
            return "yes (the daemon is holding this card awake)"
        if holding is False:
            return "no"
        return _UNKNOWN

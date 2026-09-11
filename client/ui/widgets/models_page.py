"""ModelsPage: what is actually resident on the local llama.cpp servers.

One row per server, refreshed on demand, so an AI user can see which model
is loaded, how much context it has, whether its slots are busy, and
whether the files behind it are still on disk. The page owns one
`LlamaServerProbe` and renders its `ServerInfo` results; it never invents a
value, so an endpoint that did not answer shows as unknown rather than as
an idle server.

The probe is deliberately not run during construction: building the page is
cheap and side-effect free, and the request happens when the user presses
Refresh (or when a caller calls `refresh()`), so constructing a window
never blocks on a server that may be down.
"""

from __future__ import annotations

import logging
from typing import Sequence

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

from ...models import DEFAULT_SERVER_URLS, DEFAULT_TIMEOUT_S, LlamaServerProbe, ServerInfo

log = logging.getLogger("client.ui.models_page")

_TABLE_HEADERS = (
    "Server",
    "Reachable",
    "Role",
    "Models",
    "Context",
    "Slots",
)

#: Column indexes, named so the row builder reads clearly.
_COL_SERVER = 0
_COL_REACHABLE = 1
_COL_ROLE = 2
_COL_MODELS = 3
_COL_CONTEXT = 4
_COL_SLOTS = 5

_UNKNOWN = "-"


class ModelsPage(QWidget):
    """The Models page: one row per llama.cpp server, with a Refresh button
    that re-probes each one and shows what it has resident."""

    def __init__(
        self,
        base_urls: Sequence[str] = DEFAULT_SERVER_URLS,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._base_urls: tuple[str, ...] = tuple(base_urls)
        self._probe = LlamaServerProbe(base_urls, timeout_s=timeout_s)

        self._build_ui()

    # -- external wiring ---------------------------------------------------

    def refresh(self) -> None:
        """Re-probe every configured server and repaint the table."""
        infos = self._probe.probe()
        self._render(infos)
        unreachable = sum(1 for info in infos if not info.reachable)
        if unreachable:
            self.status_label.setText(
                f"Probed {len(infos)} server(s); {unreachable} unreachable."
            )
        else:
            self.status_label.setText(f"Probed {len(infos)} server(s); all reachable.")

    # -- UI construction -----------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        button_row = QHBoxLayout()
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        button_row.addWidget(self.refresh_button)
        button_row.addStretch(1)
        layout.addLayout(button_row)

        count = len(self._base_urls)
        self.status_label = QLabel(f"Not probed yet. Press Refresh to query {count} server(s).")
        layout.addWidget(self.status_label)

        self.table = QTableWidget(0, len(_TABLE_HEADERS))
        self.table.setHorizontalHeaderLabels(_TABLE_HEADERS)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table)

    # -- rendering -----------------------------------------------------------

    def _render(self, infos: Sequence[ServerInfo]) -> None:
        self.table.setRowCount(0)
        for info in infos:
            self._append_row(info)

    def _append_row(self, info: ServerInfo) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)
        values = [
            info.base_url,
            "yes" if info.reachable else "no",
            info.role or _UNKNOWN,
            ", ".join(info.model_ids) if info.model_ids else _UNKNOWN,
            str(info.n_ctx) if info.n_ctx is not None else _UNKNOWN,
            self._slots_text(info),
        ]
        for col, value in enumerate(values):
            item = QTableWidgetItem(value)
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if info.note:
                item.setToolTip(info.note)
            self.table.setItem(row, col, item)

    @staticmethod
    def _slots_text(info: ServerInfo) -> str:
        """``busy/total`` when both are known, else ``unknown``."""
        if info.slots_total is None or info.slots_busy is None:
            return "unknown"
        return f"{info.slots_busy}/{info.slots_total}"

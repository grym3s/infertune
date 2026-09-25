"""ModelsPage: the model servers that are actually running, and what they hold.

The page used to report on a hardcoded pair of endpoints, which is not the same
thing as the servers that are running. It now SCANS: it enumerates the local
loopback listeners in the kernel's TCP tables (see `client.discovery`), keeps
the configured URLs as seeds for a server on another host or a non-loopback
port, identifies each candidate against the cheap `/props` and `/v1/models`
endpoints, and populates the table from what it actually found. The status line
says what the scan did: how many listening endpoints were scanned, how many
model servers were found, how many are reachable, and how many listeners were
ruled out as not being model servers. The listeners that were ruled out are
named underneath, split into the ones that answered HTTP (somebody else's
service) and the ones that accepted the connection and then said nothing.

The probe is deliberately not run during construction: building the page is
cheap and side-effect free, and the scan happens when the user presses Refresh
(or when a caller calls `refresh()`), so constructing a window never blocks,
and never touches procfs, on a scan nobody asked for.

A scan is bounded (per-request timeout, a cap on discovered endpoints, and a
wall-clock budget), so it cannot hang. In discovery mode the Refresh button
runs it on the Qt thread pool anyway, because the number of local listeners is
not known in advance; a page built on a fixed candidate list stays synchronous,
so a caller sees the table updated by the time the click returns.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal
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

from ...discovery import DEFAULT_PROC_ROOT, MAX_DISCOVERED_ENDPOINTS
from ...discovery import ListeningEndpoint
from ...models import (
    DEFAULT_SCAN_BUDGET_S,
    DEFAULT_SCAN_TIMEOUT_S,
    DEFAULT_TIMEOUT_S,
    KIND_LLAMA_CPP,
    KIND_NOT_MODEL,
    KIND_OPENAI,
    SEED_SERVER_URLS,
    DiscoveredServer,
    ModelServerScanner,
    ScanResult,
)
from ...workload_identity import WorkloadSelection, build_workload_identity
from ..accessibility import name_control, set_status_text, set_tab_chain

log = logging.getLogger("client.ui.models_page")

_TABLE_HEADERS = (
    "Server",
    "Reachable",
    "Kind / role",
    "Models",
    "Context",
    "Slots",
)

#: Column indexes, named so the row builder reads clearly.
_COL_SERVER = 0
_COL_REACHABLE = 1
_COL_KIND = 2
_COL_MODELS = 3
_COL_CONTEXT = 4
_COL_SLOTS = 5

_UNKNOWN = "-"


def _failed_result(exc: BaseException) -> ScanResult:
    """A result that reports a scan failure instead of raising it."""
    return ScanResult(
        listening_endpoints=0,
        candidate_count=0,
        servers=(),
        not_model_urls=(),
        discovery_enabled=True,
        note=f"scan failed: {exc!r}",
    )


class _ScanSignals(QObject):
    """The one result channel of a background scan."""

    finished = Signal(object)


class _ScanTask(QRunnable):
    """Runs one `ModelServerScanner.scan()` on the Qt thread pool.

    The task touches no widget: the result travels through `signals.finished`,
    which Qt delivers to the page on the GUI thread. `scan()` does not raise,
    and the `_failed_result` guard means even a caller-supplied scanner that
    does raise still produces a finished signal.
    """

    def __init__(self, scanner: ModelServerScanner) -> None:
        super().__init__()
        self._scanner = scanner
        self.signals = _ScanSignals()

    def run(self) -> None:
        try:
            result = self._scanner.scan()
        except Exception as exc:  # noqa: BLE001 - the button must be re-enabled
            log.warning("background model-server scan failed: %s", exc)
            result = _failed_result(exc)
        self.signals.finished.emit(result)


class ModelsPage(QWidget):
    """The Models page: one row per model server found, with a Refresh button
    that scans for the live ones and shows what each has resident.

    Constructed with `base_urls=None` the page scans (the normal case, and what
    the application does): it discovers the loopback listeners and treats
    `SEED_SERVER_URLS` as extra candidates. An empty `base_urls` scans too, with
    no seeds. Only a non-empty `base_urls` turns scanning off and probes exactly
    those, which is what a caller who wants one known server asks for.
    """

    #: Emitted only for a row from the current rendered scan result.
    workload_selected = Signal(object)

    def __init__(
        self,
        base_urls: Sequence[str] | None = None,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        discover: bool | None = None,
        proc_root: str = DEFAULT_PROC_ROOT,
        scan_timeout_s: float = DEFAULT_SCAN_TIMEOUT_S,
        max_discovered: int = MAX_DISCOVERED_ENDPOINTS,
        budget_s: float = DEFAULT_SCAN_BUDGET_S,
        transport=None,
        scanner: ModelServerScanner | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        seeds = tuple(base_urls) if base_urls is not None else SEED_SERVER_URLS
        # Scanning is the default. It is turned off only when the caller named a
        # non-empty candidate list (and did not ask for discovery explicitly): a
        # page built to watch one known endpoint should not also walk procfs.
        # An empty list means "no seeds", not "do nothing but probe nothing".
        if discover is None:
            discover = base_urls is None or not seeds
        self._discover = bool(discover)
        self._seeds: tuple[str, ...] = tuple(str(url) for url in seeds)
        self._proc_root = proc_root
        self._last_result: ScanResult | None = None
        self._identities: dict[str, object] = {}
        self._daemon_status: dict | None = None
        self._scan_task: _ScanTask | None = None

        if scanner is not None:
            self._scanner = scanner
        elif self._discover:
            self._scanner = ModelServerScanner(
                self._seeds,
                timeout_s=scan_timeout_s,
                seed_timeout_s=timeout_s,
                proc_root=proc_root,
                max_discovered=max_discovered,
                budget_s=budget_s,
                transport=transport,
            )
        else:
            self._scanner = ModelServerScanner(
                self._seeds, discover=False, seed_timeout_s=timeout_s, transport=transport
            )

        self._build_ui()

    # -- external wiring ---------------------------------------------------

    def refresh(self) -> None:
        """Scan (or probe) now, on this thread, and repaint. Never raises."""
        try:
            result = self._scanner.scan()
        except Exception as exc:  # noqa: BLE001 - a scan must never crash the UI
            log.warning("model-server scan failed: %s", exc)
            result = _failed_result(exc)
        self._render(result)

    def refresh_async(self) -> None:
        """Run one scan on the Qt thread pool, so a silent listener on a slow
        port cannot freeze the event loop. The table updates when it lands."""
        if self._scan_task is not None:
            return
        task = _ScanTask(self._scanner)
        # Qt deletes a QRunnable as soon as run() returns. The page keeps the
        # task as its "a scan is already in flight" flag, and reads it again in
        # _on_scan_finished, so the C++ object has to outlive run(). Without
        # this the field is a wrapper around freed memory, which does not
        # crash today only because nothing dereferences it yet. With autoDelete
        # off, PySide6 gives ownership to Python: dropping the reference in
        # _on_scan_finished still frees it.
        task.setAutoDelete(False)
        task.signals.finished.connect(self._on_scan_finished)
        self._scan_task = task
        self.refresh_button.setEnabled(False)
        set_status_text(self.status_label, "Scanning for local model servers...")
        QThreadPool.globalInstance().start(task)

    def set_daemon_status(self, status: dict) -> None:
        """Cache daemon-provided process correlation for the next selection.

        This is evidence supplied by the daemon's existing status poll; it
        causes no daemon call and no hardware write from the Models page.
        """
        self._daemon_status = dict(status) if isinstance(status, dict) else None

    @property
    def last_result(self) -> ScanResult | None:
        """The last rendered scan result, or None before the first refresh."""
        return self._last_result

    @property
    def discovery_enabled(self) -> bool:
        return self._discover

    def _on_refresh_clicked(self) -> None:
        """Refresh runs the scan. A discovery scan walks an unknown number of
        local listeners, so it goes to the thread pool; a fixed candidate list
        is a handful of local URLs and stays synchronous."""
        if self._discover:
            self.refresh_async()
        else:
            self.refresh()

    def _on_scan_finished(self, result: object) -> None:
        self._scan_task = None
        self.refresh_button.setEnabled(True)
        if isinstance(result, ScanResult):
            self._render(result)
        else:
            self._render(_failed_result(TypeError(f"a scan returned {type(result).__name__}, not a ScanResult")))

    # -- UI construction -----------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        button_row = QHBoxLayout()
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self._on_refresh_clicked)
        button_row.addWidget(self.refresh_button)
        button_row.addStretch(1)
        layout.addLayout(button_row)

        if self._discover:
            placeholder = "Not scanned yet. Press Refresh to scan for local model servers."
        else:
            count = len(self._seeds)
            placeholder = f"Not probed yet. Press Refresh to probe {count} configured endpoint(s)."
        self.status_label = QLabel(placeholder)
        self.status_label.setWordWrap(True)
        self.status_label.setObjectName("ModelsStatus")
        layout.addWidget(self.status_label)

        self.detail_label = QLabel("")
        self.detail_label.setWordWrap(True)
        self.detail_label.setObjectName("ModelsDetail")
        layout.addWidget(self.detail_label)

        self.table = QTableWidget(0, len(_TABLE_HEADERS))
        self.table.setHorizontalHeaderLabels(_TABLE_HEADERS)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        self.table.itemSelectionChanged.connect(self._emit_selected_workload)
        layout.addWidget(self.table)
        name_control(self.refresh_button, "Refresh workload discovery", "Scan configured and local model servers")
        name_control(self.table, "Discovered model servers", "Select a server to inspect its workload evidence")
        self.status_label.setAccessibleName("Model discovery status")
        self.detail_label.setAccessibleName("Model discovery detail")
        set_status_text(self.status_label, self.status_label.text())
        set_status_text(self.detail_label, self.detail_label.text())
        set_tab_chain(self.refresh_button, self.table)

    # -- rendering -----------------------------------------------------------

    def _render(self, result: ScanResult) -> None:
        self._last_result = result
        endpoints = {endpoint.base_url: endpoint for endpoint in result.listener_endpoints}
        self._identities = {
            server.base_url: self._identity_for(server, endpoints.get(server.base_url))
            for server in result.model_servers
        }
        self.table.setRowCount(0)
        for server in result.servers:
            self._append_row(server)
        set_status_text(self.status_label, result.status_text)
        set_status_text(self.detail_label, self._detail_text(result))

    def _identity_for(self, server: DiscoveredServer, scanned_endpoint: ListeningEndpoint | None):
        """Make an identity from the scan itself; no seed/default is selected."""
        from urllib.parse import urlsplit

        parts = urlsplit(server.base_url)
        host = parts.hostname or "127.0.0.1"
        port = parts.port or (443 if parts.scheme == "https" else 80)
        endpoint = scanned_endpoint or ListeningEndpoint("tcp6" if ":" in host else "tcp", host, port)
        return build_workload_identity(
            server, endpoint, proc_root=self._proc_root, daemon_status=self._daemon_status
        )

    def _emit_selected_workload(self) -> None:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if not rows:
            return
        item = self.table.item(rows[0].row(), _COL_SERVER)
        identity = self._identities.get(item.text() if item is not None else "")
        if identity is None:
            return
        kind = getattr(identity, "server_kind", "")
        spec = f"llamacpp:{identity.endpoint}" if kind == KIND_LLAMA_CPP else f"vllm:{identity.endpoint}"
        self.workload_selected.emit(WorkloadSelection(identity=identity, throughput_spec=spec))

    @staticmethod
    def _detail_text(result: ScanResult) -> str:
        """Name the listeners that were ruled out, so nothing is hidden, and
        say which of the two things happened to each.

        They are not table rows: a page whose rows are model servers must not
        list a printer port as one. Their count and ports are stated here
        instead, in two groups, because "answered HTTP and is somebody else's
        service" and "accepted the connection and then said nothing" are
        different facts about the machine. A listener that never replied may be
        a model server that was too slow or too sick to answer, and reporting
        both in one list would hide that.
        """
        parts: list[str] = []
        answered = result.answered_not_model_labels
        if answered:
            parts.append(
                "Answered HTTP, but is not a model server: " + ", ".join(answered) + "."
            )
        silent = result.silent_labels
        if silent:
            parts.append(
                "Accepted a connection and answered nothing: " + ", ".join(silent) + "."
            )
        return " ".join(parts)

    def _append_row(self, server: DiscoveredServer) -> None:
        row = self.table.rowCount()
        self.table.insertRow(row)
        values = [
            server.base_url,
            "yes" if server.reachable else "no",
            self._kind_text(server),
            ", ".join(server.model_ids) if server.model_ids else _UNKNOWN,
            str(server.n_ctx) if server.n_ctx is not None else _UNKNOWN,
            self._slots_text(server),
        ]
        for col, value in enumerate(values):
            item = QTableWidgetItem(value)
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if server.note:
                item.setToolTip(server.note)
            self.table.setItem(row, col, item)

    @staticmethod
    def _kind_text(server: DiscoveredServer) -> str:
        """The role when the server reports one, else what it turned out to be."""
        if server.role:
            return server.role
        if server.kind in (KIND_LLAMA_CPP, KIND_OPENAI, KIND_NOT_MODEL):
            return server.kind
        return _UNKNOWN

    @staticmethod
    def _slots_text(server: DiscoveredServer) -> str:
        """``busy/total`` when both are known, else ``unknown``."""
        if server.slots_total is None or server.slots_busy is None:
            return "unknown"
        return f"{server.slots_busy}/{server.slots_total}"

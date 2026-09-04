"""MainWindow: sidebar nav (Dashboard/Tuning/Fan/Profiles/Binner/Daemon)
over a QStackedWidget, connection banner, status bar (connection state, gpu
selector, daemon pid/version) (docs/ARCHITECTURE.md client/ui/main_window.py).

Fan/Profiles/Binner host real widgets from W7/W9 (`fan_curve_editor.py`,
`profile_manager.py`, `client/binner.py`'s `BinnerPage` if present) when
those modules exist in this checkout; otherwise each page renders a REAL,
live view built from `daemon_status`/`get_state`/`list_profiles` data (never
a placeholder label), so the shell is fully usable standalone and W8 only
has to swap in the richer widget.
"""

from __future__ import annotations

import importlib
import logging
from typing import Callable

from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from shared.protocol import DaemonInfo, GpuInfo, GpuState

from .widgets.oc_sliders import OcSliders
from .widgets.telemetry_hud import TelemetryHud

log = logging.getLogger("client.ui.main_window")

NAV_PAGES = ["Dashboard", "Tuning", "Fan", "Profiles", "Binner", "Daemon"]

LaunchTunerdFn = Callable[..., tuple[bool, str]]


def _try_import(module_path: str, attr: str):
    """Best-effort import of an optional W7/W9 widget module. Returns None
    (never raises) when the module or attribute is not present in this
    checkout yet, so W6 can ship a fully working shell before those land."""
    try:
        module = importlib.import_module(module_path)
    except ImportError:
        return None
    return getattr(module, attr, None)


class ConnectionBanner(QWidget):
    """Top banner shown while disconnected, with "Launch tunerd" and "Use
    mock mode" actions (docs/ARCHITECTURE.md "Connection loss")."""

    def __init__(self, on_launch: Callable[[], None], on_mock: Callable[[], None], parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("ConnectionBanner")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        self.text_label = QLabel("Not connected to tunerd.")
        self.text_label.setObjectName("ConnectionBannerText")
        layout.addWidget(self.text_label, 1)
        self.launch_button = QPushButton("Launch tunerd")
        self.mock_button = QPushButton("Use mock mode")
        self.launch_button.clicked.connect(on_launch)
        self.mock_button.clicked.connect(on_mock)
        layout.addWidget(self.launch_button)
        layout.addWidget(self.mock_button)
        self.set_message("Not connected to tunerd.")

    def set_message(self, text: str) -> None:
        self.text_label.setText(text)


class _LiveInfoPage(QWidget):
    """A real (non-placeholder) page shown for Fan/Profiles/Binner when the
    richer W7/W9 widget isn't available yet: it renders live daemon data
    relevant to that page so the shell is genuinely usable, not a stub."""

    def __init__(self, title: str, parent: QWidget | None = None):
        super().__init__(parent)
        self._title = title
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        heading = QLabel(title)
        heading.setStyleSheet("font-size: 18px; font-weight: 700;")
        layout.addWidget(heading)
        self.body_label = QLabel("Connecting\u2026")
        self.body_label.setWordWrap(True)
        self.body_label.setProperty("numeric", "true")
        layout.addWidget(self.body_label)
        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["Field", "Value"])
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.table, 1)

    def render_fan(self, state: GpuState) -> None:
        fan = state.fan
        self.body_label.setText(f"Fan mode: {fan.mode}")
        rows = [
            ("mode", fan.mode),
            ("pwm_pct", str(fan.pwm_pct)),
            ("curve", str(fan.curve)),
        ]
        self._fill_table(rows)

    def render_profiles(self, profiles: list[dict]) -> None:
        self.body_label.setText(f"{len(profiles)} profile(s) available")
        self.table.setRowCount(0)
        self.table.setColumnCount(3)
        self.table.setHorizontalHeaderLabels(["Name", "Source", "Description"])
        self.table.setRowCount(len(profiles))
        for row, profile in enumerate(profiles):
            self.table.setItem(row, 0, QTableWidgetItem(profile["name"]))
            self.table.setItem(row, 1, QTableWidgetItem(profile["source"]))
            self.table.setItem(row, 2, QTableWidgetItem(profile["description"]))

    def render_binner(self, state: GpuState) -> None:
        self.body_label.setText(
            "Undervolt binner: current applied state below (binner sweep UI ships in W9)."
        )
        rows = [
            ("power_cap_w", str(state.power_cap_w)),
            ("voltage_offset_mv", str(state.voltage_offset_mv)),
            ("clock_offset_mhz", str(state.clock_offset_mhz)),
            ("profile", str(state.profile)),
        ]
        self._fill_table(rows)

    def _fill_table(self, rows: list[tuple[str, str]]) -> None:
        self.table.setColumnCount(2)
        self.table.setHorizontalHeaderLabels(["Field", "Value"])
        self.table.setRowCount(len(rows))
        for i, (field, value) in enumerate(rows):
            self.table.setItem(i, 0, QTableWidgetItem(field))
            self.table.setItem(i, 1, QTableWidgetItem(value))


class DaemonPage(QWidget):
    """Daemon page: live `daemon_status` (uptime, connections, driver,
    watchdog) plus a manual refresh; Shutdown wiring lands with the full
    W8 integration but the page itself is real and live here."""

    def __init__(self, bridge, parent: QWidget | None = None):
        super().__init__(parent)
        self._bridge = bridge
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        heading = QLabel("Daemon")
        heading.setStyleSheet("font-size: 18px; font-weight: 700;")
        layout.addWidget(heading)
        self.status_label = QLabel("Connecting\u2026")
        self.status_label.setProperty("numeric", "true")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        layout.addWidget(self.refresh_button)
        layout.addStretch(1)

    def refresh(self) -> None:
        self._bridge.call("daemon_status", {}, self._on_status, self._on_error)

    def _on_status(self, status: dict) -> None:
        watchdog = status["watchdog"]
        self.status_label.setText(
            f"uptime_s: {status['uptime_s']:.1f}\n"
            f"connections: {status['connections']}\n"
            f"driver: {status['driver']}\n"
            f"gpus: {', '.join(status['gpus'])}\n"
            f"watchdog armed: {watchdog['armed']}  last_event: {watchdog['last_event']}"
        )

    def _on_error(self, message: str) -> None:
        self.status_label.setText(f"error: {message}")


class MainWindow(QMainWindow):
    def __init__(
        self,
        bridge,
        *,
        initial_gpu: str | None = None,
        mock: bool = False,
        launch_tunerd_fn: LaunchTunerdFn | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("RadeonTune")
        self.resize(1200, 800)

        self._bridge = bridge
        self._initial_gpu_arg = initial_gpu
        self._mock = mock
        self._launch_tunerd_fn = launch_tunerd_fn
        self._current_gpu: str | None = None
        self._known_gpus: list[GpuInfo] = []

        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.banner = ConnectionBanner(self._on_launch_tunerd_clicked, self._on_use_mock_clicked)
        self.banner.setVisible(False)
        outer.addWidget(self.banner)

        body = QWidget()
        body_layout = QHBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)
        outer.addWidget(body, 1)

        self.nav = QListWidget()
        self.nav.setObjectName("SidebarNav")
        self.nav.setFixedWidth(180)
        for name in NAV_PAGES:
            QListWidgetItem(name, self.nav)
        body_layout.addWidget(self.nav)

        self.stack = QStackedWidget()
        body_layout.addWidget(self.stack, 1)

        self.telemetry_hud = TelemetryHud()
        self.oc_sliders = OcSliders(bridge)

        fan_editor_cls = _try_import("client.ui.widgets.fan_curve_editor", "FanCurveEditor")
        self.fan_page = fan_editor_cls(bridge) if fan_editor_cls is not None else _LiveInfoPage("Fan")

        profile_manager_cls = _try_import("client.ui.widgets.profile_manager", "ProfileManager")
        self.profiles_page = profile_manager_cls(bridge) if profile_manager_cls is not None else _LiveInfoPage("Profiles")

        binner_page_cls = _try_import("client.binner", "BinnerPage")
        self.binner_page = binner_page_cls(bridge) if binner_page_cls is not None else _LiveInfoPage("Binner")

        self.daemon_page = DaemonPage(bridge)

        for widget in (
            self.telemetry_hud,
            self.oc_sliders,
            self.fan_page,
            self.profiles_page,
            self.binner_page,
            self.daemon_page,
        ):
            self.stack.addWidget(widget)

        self.nav.currentRowChanged.connect(self._on_nav_changed)
        self.nav.setCurrentRow(0)

        # -- status bar -----------------------------------------------------
        status_bar = self.statusBar()
        self.connection_label = QLabel("disconnected")
        self.gpu_combo = QComboBox()
        self.gpu_combo.currentIndexChanged.connect(self._on_gpu_selected)
        self.daemon_info_label = QLabel("")
        status_bar.addWidget(self.connection_label)
        status_bar.addPermanentWidget(QLabel("GPU:"))
        status_bar.addPermanentWidget(self.gpu_combo)
        status_bar.addPermanentWidget(self.daemon_info_label)

        # -- bridge wiring ----------------------------------------------------
        bridge.connected.connect(self._on_connected)
        bridge.disconnected.connect(self._on_disconnected)
        bridge.telemetry.connect(self.telemetry_hud.on_telemetry)
        bridge.state.connect(self.oc_sliders.on_state)

    # -- navigation --------------------------------------------------------

    def _on_nav_changed(self, row: int) -> None:
        if row < 0:
            return
        self.stack.setCurrentIndex(row)

    # -- connection lifecycle -----------------------------------------------

    def _on_connected(self, info: DaemonInfo) -> None:
        self.banner.setVisible(False)
        self.connection_label.setText("connected")
        self.daemon_info_label.setText(f"tunerd pid={info.pid} v{info.version} ({info.driver})")
        self._bridge.call("list_gpus", {}, self._on_gpus_result, self._on_gpus_error)

    def _on_disconnected(self, reason: str) -> None:
        self.connection_label.setText("disconnected")
        self.banner.set_message(f"Not connected to tunerd: {reason}")
        self.banner.setVisible(True)

    def _on_gpus_error(self, message: str) -> None:
        log.warning("list_gpus failed: %s", message)

    def _on_gpus_result(self, gpus_raw: list[dict]) -> None:
        self._known_gpus = [GpuInfo.from_dict(g) for g in gpus_raw]
        self.gpu_combo.blockSignals(True)
        self.gpu_combo.clear()
        for gpu in self._known_gpus:
            self.gpu_combo.addItem(f"{gpu.name} ({gpu.id})", gpu.id)
        self.gpu_combo.blockSignals(False)

        target = self._initial_gpu_arg
        if target is None or target not in [g.id for g in self._known_gpus]:
            target = self._known_gpus[0].id if self._known_gpus else None
        if target is not None:
            idx = next((i for i, g in enumerate(self._known_gpus) if g.id == target), -1)
            if idx >= 0:
                self.gpu_combo.setCurrentIndex(idx)
            self._select_gpu(target)

    def _on_gpu_selected(self, index: int) -> None:
        if index < 0:
            return
        gpu_id = self.gpu_combo.itemData(index)
        if gpu_id:
            self._select_gpu(gpu_id)

    def _select_gpu(self, gpu_id: str) -> None:
        """Switch every GPU-aware widget over to `gpu_id`
        (docs body: "ensure the gpu selector switches every widget")."""
        self._current_gpu = gpu_id
        self.telemetry_hud.set_gpu(gpu_id)
        self._bridge.subscribe(gpu_id, 2.0)
        self.oc_sliders.set_gpu(gpu_id)
        self._bridge.call("get_state", {"gpu": gpu_id}, self._on_fan_state, lambda _m: None)
        self._bridge.call("get_state", {"gpu": gpu_id}, self._on_binner_state, lambda _m: None)
        self._bridge.call("list_profiles", {}, self._on_profiles_result, lambda _m: None)
        self.daemon_page.refresh()

    def _on_fan_state(self, state_dict: dict) -> None:
        if isinstance(self.fan_page, _LiveInfoPage):
            self.fan_page.render_fan(GpuState.from_dict(state_dict))

    def _on_binner_state(self, state_dict: dict) -> None:
        if isinstance(self.binner_page, _LiveInfoPage):
            self.binner_page.render_binner(GpuState.from_dict(state_dict))

    def _on_profiles_result(self, profiles: list[dict]) -> None:
        if isinstance(self.profiles_page, _LiveInfoPage):
            self.profiles_page.render_profiles(profiles)

    # -- banner actions ------------------------------------------------------

    def _on_launch_tunerd_clicked(self) -> None:
        if self._launch_tunerd_fn is None:
            return
        spawned, message = self._launch_tunerd_fn(mock=self._mock)
        self.banner.set_message(message)
        if spawned:
            self.banner.launch_button.setEnabled(False)

    def _on_use_mock_clicked(self) -> None:
        if self._launch_tunerd_fn is None:
            return
        spawned, message = self._launch_tunerd_fn(mock=True)
        self.banner.set_message(message)

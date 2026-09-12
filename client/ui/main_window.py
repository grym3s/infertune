"""MainWindow: sidebar nav (Dashboard/Tuning/Fan/Profiles/Binner/Daemon)
over a QStackedWidget, connection banner, non-modal watchdog alert bar,
status bar (connection state, gpu selector, daemon pid/version)
(docs/ARCHITECTURE.md client/ui/main_window.py).

Fan/Profiles/Binner host the real W7/W9 widgets (`FanCurveEditor`,
`ProfileManager`, `BinnerPage`). Every widget is GPU-aware: `_select_gpu`
re-targets each one when the status-bar GPU combo changes, and every
mutating page listens to `IpcBridge.state` (`state_changed`, including
watchdog-driven mutations) so no widget ever holds a value the daemon
did not confirm.
"""

from __future__ import annotations

import logging
from typing import Callable

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from shared.protocol import (
    DaemonInfo,
    GpuInfo,
    GpuState,
    METHOD_DAEMON_STATUS,
    METHOD_GET_STATE,
    METHOD_SHUTDOWN,
)

from .widgets.binner_page import BinnerPage
from .widgets.fan_curve_editor import FanCurveEditor
from .widgets.headroom_page import HeadroomPage
from .widgets.models_page import ModelsPage
from .widgets.oc_sliders import OcSliders
from .widgets.pm_page import PmPage
from .widgets.profile_manager import ProfileManager
from .widgets.telemetry_hud import TelemetryHud

log = logging.getLogger("client.ui.main_window")

NAV_PAGES = [
    "Dashboard",
    "Tuning",
    "Fan",
    "Profiles",
    "Binner",
    "Models",
    "Headroom",
    "Sleep",
    "Daemon",
]

#: How often DaemonPage polls `daemon_status` for a live uptime/connections
#: readout (in addition to the manual Refresh button and daemon_log tail).
DAEMON_STATUS_POLL_MS = 3000

#: Sidebar width, px. Narrower than it used to be: the Dashboard is dense,
#: so the nav only needs to fit its own nine labels.
NAV_WIDTH = 148

#: The telemetry notification rate the window subscribes at, in Hz. The only
#: subscriber is this process, so 2.0 Hz (the protocol's maximum) is what the
#: daemon broadcasts to us; the Dashboard's live trace header states this
#: rate back in plain words rather than claiming a cadence of its own.
TELEMETRY_HZ = 2.0

#: Placeholder gpu id used to construct GPU-aware widgets before the real
#: gpu list arrives from `list_gpus`; every such widget is re-targeted via
#: `set_gpu()` the moment a real id is known, so this value is never sent
#: to the daemon.
_PENDING_GPU = "pending"

LaunchTunerdFn = Callable[..., tuple[bool, str]]

#: Substrings that mark a disconnect reason as "the daemon is running but
#: this session's connect failed with EACCES/PermissionError" (docs body
#: item 4) rather than "no daemon is listening at all". `IpcBridge`
#: forwards `str(exc)` from `AsyncIpcClient.connect()`'s failure, which for
#: a permission-denied UNIX-socket connect is a `PermissionError`
#: (`str(...)` renders as e.g. "[Errno 13] Permission denied") or, on some
#: platforms, an OSError whose message mentions "Permission denied".
_PERMISSION_DENIED_MARKERS = ("permission denied", "errno 13")


def _looks_like_permission_denied(reason: str) -> bool:
    lowered = reason.lower()
    return any(marker in lowered for marker in _PERMISSION_DENIED_MARKERS)


def _permission_denied_message(reason: str) -> str:
    groups_hint = ""
    try:
        import grp
        import os as _os

        names = sorted({grp.getgrgid(g).gr_name for g in _os.getgroups()} if hasattr(_os, "getgroups") else set())
        if names:
            groups_hint = f" Your current groups: {', '.join(names)}."
    except Exception:
        pass
    return (
        "tunerd is running but your session lacks the tunerd group \u2014 log out and back in "
        f"(or run: newgrp tunerd) and reconnect.{groups_hint} ({reason})"
    )


class ConnectionBanner(QWidget):
    """Top banner shown while disconnected, with "Launch tunerd" and "Use
    mock mode" actions (docs/ARCHITECTURE.md "Connection loss").

    It is also the single source of the Dashboard's compact daemon pill:
    `pill_changed` carries (text, state, tooltip) derived from the same
    message the banner is showing, so the pill never renders a second,
    possibly contradictory, description of the connection state.
    """

    #: (text, state, tooltip) for the Dashboard's daemon status pill. The
    #: state string is a stylesheet hook (`[state="..."]`), not a claim.
    pill_changed = Signal(str, str, str)

    def __init__(self, on_launch: Callable[[], None], on_mock: Callable[[], None], parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("ConnectionBanner")
        #: None until the window reports a connection outcome: "unknown"
        #: is the honest initial answer, not "disconnected".
        self._connected: bool | None = None
        self._detail = ""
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

    def set_message(self, text: str, *, offer_launch: bool = True) -> None:
        """Update the banner text. `offer_launch=False` (docs body item 4:
        the EACCES/group-membership case) hides the "Launch tunerd" action
        entirely, since escalating via pkexec/sudo in that case would spawn
        a second daemon rather than fix the real problem; only "Use mock
        mode" remains available."""
        self.text_label.setText(text)
        self.launch_button.setVisible(offer_launch)
        if self._connected is False:
            # The banner's wording just changed; carry it to the pill, whose
            # tooltip is that wording.
            self.pill_changed.emit(*self.pill())

    def set_connected(self, connected: bool, *, detail: str = "") -> None:
        """Record the connection outcome, show or hide the banner, and
        emit the compact pill for it. `detail` is appended to the pill's
        text, e.g. the daemon pid."""
        self._connected = connected
        self._detail = detail
        self.setVisible(not connected)
        self.pill_changed.emit(*self.pill())

    def pill(self) -> tuple[str, str, str]:
        """(text, state, tooltip) for the Dashboard's daemon status pill.

        While disconnected the tooltip is the banner's own message, so the
        one reason the window worked out (permission denied, socket
        missing, ...) is never recomputed in a second place.
        """
        if self._connected is True:
            suffix = f", pid {self._detail}" if self._detail else ""
            return f"connected{suffix}", "ok", "tunerd is connected"
        if self._connected is False:
            return "disconnected", "down", self.text_label.text()
        return "unknown", "unknown", "the daemon has not reported its state yet"


class WatchdogAlertBar(QWidget):
    """A non-modal alert strip for `watchdog` notifications (thermal
    emergency / driver reset / recovered). Never blocks the UI thread and
    never pops a dialog; it just shows the latest event with a Dismiss
    button (docs body: "connect watchdog notifications to a non-modal
    alert bar")."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("WatchdogAlertBar")
        self.setVisible(False)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        self.text_label = QLabel("")
        self.text_label.setObjectName("WatchdogAlertText")
        self.text_label.setWordWrap(True)
        layout.addWidget(self.text_label, 1)
        self.dismiss_button = QPushButton("Dismiss")
        self.dismiss_button.clicked.connect(lambda: self.setVisible(False))
        layout.addWidget(self.dismiss_button)

    def show_event(self, event: dict) -> None:
        gpu = event.get("gpu", "?")
        kind = event.get("event", "?")
        detail = event.get("detail", "")
        self.text_label.setText(f"[{gpu}] watchdog: {kind} \u2014 {detail}")
        self.setVisible(True)


class DaemonPage(QWidget):
    """Daemon page: live `daemon_status` (uptime, connections, driver,
    watchdog, eviction guard) polled on a timer, a `daemon_log` tail, and
    Shutdown/Restart controls."""

    #: Emitted with the daemon's `eviction_guard.gpus` map from a
    #: `daemon_status` response. It rides on the poll this page already
    #: makes, so the Dashboard's power pill can honestly say "held awake"
    #: without issuing a request of its own and without reading anything.
    guard_state = Signal(object)

    def __init__(
        self,
        bridge,
        *,
        launch_tunerd_fn: LaunchTunerdFn | None = None,
        mock: bool = False,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._bridge = bridge
        self._launch_tunerd_fn = launch_tunerd_fn
        self._mock = mock
        self._connected = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        heading = QLabel("Daemon")
        heading.setStyleSheet("font-size: 18px; font-weight: 700;")
        layout.addWidget(heading)

        self.status_label = QLabel("Connecting\u2026")
        self.status_label.setProperty("numeric", "true")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        button_row = QHBoxLayout()
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        self.shutdown_button = QPushButton("Shutdown")
        self.shutdown_button.clicked.connect(self._on_shutdown_clicked)
        self.restart_button = QPushButton("Restart")
        self.restart_button.clicked.connect(self._on_restart_clicked)
        button_row.addWidget(self.refresh_button)
        button_row.addWidget(self.shutdown_button)
        button_row.addWidget(self.restart_button)
        button_row.addStretch(1)
        layout.addLayout(button_row)

        layout.addWidget(QLabel("Log tail (daemon_log notifications):"))
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(500)
        layout.addWidget(self.log_view, 1)

        self._timer = QTimer(self)
        self._timer.setInterval(DAEMON_STATUS_POLL_MS)
        self._timer.timeout.connect(self.refresh)

    # -- connection lifecycle -----------------------------------------------

    def set_connected(self, connected: bool) -> None:
        self._connected = connected
        if connected:
            self.refresh()
            self._timer.start()
        else:
            self._timer.stop()
            self.status_label.setText("disconnected")

    # -- status polling ------------------------------------------------------

    def refresh(self) -> None:
        if not self._connected:
            return
        self._bridge.call(METHOD_DAEMON_STATUS, {}, self._on_status, self._on_error)

    def _on_status(self, status: dict) -> None:
        watchdog = status["watchdog"]
        self.status_label.setText(
            f"uptime_s: {status['uptime_s']:.1f}\n"
            f"connections: {status['connections']}\n"
            f"driver: {status['driver']}\n"
            f"gpus: {', '.join(status['gpus'])}\n"
            f"watchdog armed: {watchdog['armed']}  last_event: {watchdog['last_event']}"
        )
        guard = status.get("eviction_guard")
        gpus = guard.get("gpus") if isinstance(guard, dict) else None
        if isinstance(gpus, dict):
            # Read-only, and only what the daemon measured itself.
            self.guard_state.emit(gpus)

    def _on_error(self, message: str) -> None:
        self.status_label.setText(f"error: {message}")

    # -- log tail --------------------------------------------------------

    def on_daemon_log(self, entry: dict) -> None:
        level = entry.get("level", "info")
        message = entry.get("message", "")
        self.log_view.appendPlainText(f"[{level}] {message}")

    # -- shutdown / restart ------------------------------------------------

    def _on_shutdown_clicked(self) -> None:
        confirm = QMessageBox.question(
            self, "Shutdown tunerd", "Shut down the tunerd daemon? Every client will lose its connection."
        )
        if confirm != QMessageBox.Yes:
            return
        self._bridge.call(METHOD_SHUTDOWN, {}, self._on_shutdown_result, self._on_error)

    def _on_shutdown_result(self, _result: dict) -> None:
        self.status_label.setText("shutdown requested")

    def _on_restart_clicked(self) -> None:
        confirm = QMessageBox.question(
            self, "Restart tunerd", "Restart the tunerd daemon (shutdown, then relaunch)?"
        )
        if confirm != QMessageBox.Yes:
            return

        def _after_shutdown(_result: dict) -> None:
            self.status_label.setText("shutdown requested; relaunching...")
            if self._launch_tunerd_fn is not None:
                spawned, message = self._launch_tunerd_fn(mock=self._mock)
                self.status_label.setText(message if spawned else f"restart failed: {message}")

        self._bridge.call(METHOD_SHUTDOWN, {}, _after_shutdown, self._on_error)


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

        self.alert_bar = WatchdogAlertBar()
        outer.addWidget(self.alert_bar)

        body = QWidget()
        body_layout = QHBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)
        outer.addWidget(body, 1)

        self.nav = QListWidget()
        self.nav.setObjectName("SidebarNav")
        self.nav.setFixedWidth(NAV_WIDTH)
        for name in NAV_PAGES:
            QListWidgetItem(name, self.nav)
        body_layout.addWidget(self.nav)

        self.stack = QStackedWidget()
        body_layout.addWidget(self.stack, 1)

        self.telemetry_hud = TelemetryHud(bridge=bridge)
        self.oc_sliders = OcSliders(bridge)
        self.fan_page = FanCurveEditor(bridge, _PENDING_GPU)
        self.profiles_page = ProfileManager(bridge, _PENDING_GPU)
        self.binner_page = BinnerPage(bridge, bridge.endpoint, _PENDING_GPU)
        self.models_page = ModelsPage()
        self.headroom_page = HeadroomPage(bridge)
        self.pm_page = PmPage(bridge)
        self.daemon_page = DaemonPage(bridge, launch_tunerd_fn=launch_tunerd_fn, mock=mock)

        for widget in (
            self.telemetry_hud,
            self.oc_sliders,
            self.fan_page,
            self.profiles_page,
            self.binner_page,
            self.models_page,
            self.headroom_page,
            self.pm_page,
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
        bridge.telemetry.connect(self.fan_page.update_telemetry)
        # state_changed -> every widget that renders a GpuState, so no
        # widget's readout can go stale relative to daemon-confirmed
        # values (including watchdog-driven mutations). The Dashboard's
        # Runtime PM panel shows the daemon's own tuned offset and power
        # cap from exactly this, never a reading of its own.
        bridge.state.connect(self.oc_sliders.on_state)
        bridge.state.connect(self._on_state_changed)
        bridge.state.connect(self.telemetry_hud.on_state)
        bridge.watchdog.connect(self._on_watchdog_event)
        bridge.watchdog.connect(self.telemetry_hud.on_watchdog)
        bridge.log.connect(self.daemon_page.on_daemon_log)
        bridge.log.connect(self.telemetry_hud.on_daemon_log)
        # The Dashboard's daemon pill is the connection banner's own
        # wording (see ConnectionBanner.pill), never a second copy of it.
        self.banner.pill_changed.connect(self.telemetry_hud.set_daemon_pill)
        # "held awake" rides on the daemon_status poll the Daemon page
        # already makes; the Dashboard issues no request of its own for it.
        self.daemon_page.guard_state.connect(self._on_guard_state)

        # binner.finished -> profile_manager.accept_profile (docs body).
        self.binner_page.sweep_finished.connect(self._on_binner_finished)

    # -- navigation --------------------------------------------------------

    def _on_nav_changed(self, row: int) -> None:
        if row < 0:
            return
        self.stack.setCurrentIndex(row)

    # -- connection lifecycle -----------------------------------------------

    def _on_connected(self, info: DaemonInfo) -> None:
        self.banner.set_connected(True, detail=str(info.pid))
        self.connection_label.setText("connected")
        self.daemon_info_label.setText(f"tunerd pid={info.pid} v{info.version} ({info.driver})")
        self.daemon_page.set_connected(True)
        self._bridge.call("list_gpus", {}, self._on_gpus_result, self._on_gpus_error)

    def _on_disconnected(self, reason: str) -> None:
        self.connection_label.setText("disconnected")
        if _looks_like_permission_denied(reason):
            # docs body item 4: the socket exists and a daemon is
            # listening, this session just isn't in the tunerd group yet;
            # never offer to escalate (that would spawn a second daemon
            # instead of fixing the real problem).
            self.banner.set_message(_permission_denied_message(reason), offer_launch=False)
        else:
            self.banner.set_message(f"Not connected to tunerd: {reason}")
        # Shows the banner and tells the Dashboard's pill the same story
        # (its tooltip is that banner message).
        self.banner.set_connected(False)
        self.daemon_page.set_connected(False)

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
            # `_select_gpu` also hands the Dashboard this card's name and
            # address, straight from the daemon's own `list_gpus`.
            self._select_gpu(target)
        else:
            # No GPU reported at all: the header says so rather than keeping
            # a name from an earlier connection.
            self.telemetry_hud.set_gpu_info(None)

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
        # The Dashboard's device header carries this card's name and address,
        # straight from the daemon's own `list_gpus`, so switching GPUs in
        # the status bar re-labels the header too.
        self.telemetry_hud.set_gpu_info(
            next((g for g in self._known_gpus if g.id == gpu_id), None)
        )
        self._bridge.subscribe(gpu_id, TELEMETRY_HZ)
        # One-shot, on a user-visible event and never a timer: the
        # Dashboard's Runtime PM panel shows the daemon's own last-known
        # state (the tuned offset and power cap) straight away, instead of
        # waiting for the next state_changed from a mutation.
        self._bridge.call(
            METHOD_GET_STATE, {"gpu": gpu_id}, self._on_dashboard_state, self._on_gpus_error
        )
        self.oc_sliders.set_gpu(gpu_id)
        self.fan_page.set_gpu(gpu_id)
        self.profiles_page.set_gpu(gpu_id)
        self.profiles_page.refresh()
        self.binner_page.set_gpu(gpu_id)

    def _on_dashboard_state(self, state_dict: dict) -> None:
        """Feed the Dashboard the daemon's read-back `GpuState`."""
        try:
            self.telemetry_hud.on_state(GpuState.from_dict(state_dict))
        except (KeyError, ValueError, TypeError) as exc:
            log.warning("ignoring malformed get_state result: %s", exc)

    # -- state_changed / watchdog fan-out ------------------------------------

    def _on_state_changed(self, state: GpuState) -> None:
        """`state_changed` -> every widget that can render a `GpuState`
        (docs body: "connect state_changed to every widget")."""
        if state.gpu != self._current_gpu:
            return
        self.fan_page.on_state_changed(state)

    def _on_guard_state(self, gpus: dict) -> None:
        """The daemon's eviction-guard status for the selected card, so the
        Dashboard's power pill can say "held awake" when the daemon says so
        and claim nothing when it has not reported."""
        entry = gpus.get(self._current_gpu) if self._current_gpu else None
        holding = bool(entry.get("holding")) if isinstance(entry, dict) else None
        self.telemetry_hud.set_guard_holding(holding)

    def _on_watchdog_event(self, event: dict) -> None:
        self.alert_bar.show_event(event)
        self.fan_page.on_watchdog_event(event)

    def _on_binner_finished(self, profile: object) -> None:
        if profile is not None:
            self.profiles_page.accept_profile(profile)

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

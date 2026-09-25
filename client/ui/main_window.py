"""MainWindow: sidebar nav and a QStackedWidget, connection banner,
non-modal watchdog alert bar, status bar (connection state, gpu selector,
daemon pid/version) (docs/ARCHITECTURE.md client/ui/main_window.py).

The nav is the five pages the dense-panel redesign collapses nine into
(docs/UI-REDESIGN-SPEC-2026-09-09.md sec 7):

  Dashboard   Dashboard                       sec 5
  Tuning      Tuning + Profiles               sliders first, a profile bar above them
  Fan         Fan                             sec 6
  Workload    Binner + Headroom + Models      one question, asked three ways
  Daemon      Daemon + Sleep                  RUNTIME PM + SERVICE cards

Nothing was deleted: the Profiles, Binner, Models, Headroom and Sleep widgets
are the same widgets, hosted inside their new page instead of owning a nav
row of their own. `MainWindow.profiles_page`, `binner_page`, `models_page`,
`headroom_page` and `pm_page` all still point at the live widget, so anything
that reached them before still does.

Every widget is GPU-aware: `_select_gpu` re-targets each one when the
status-bar GPU combo changes, and every mutating page listens to
`IpcBridge.state` (`state_changed`, including watchdog-driven mutations) so
no widget ever holds a value the daemon did not confirm.
"""

from __future__ import annotations

import logging
from typing import Callable

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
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

from .accessibility import name_control, set_status_text
from . import tokens
from .primitives import Card
from .widgets.binner_page import BinnerPage
from .widgets.fan_curve_editor import FanCurveEditor
from .widgets.headroom_page import HeadroomPage
from .widgets.models_page import ModelsPage
from .widgets.workload_flow import WorkloadFlow
from .widgets.oc_sliders import OcSliders
from .widgets.pm_page import PmPage
from .widgets.profile_manager import ProfileManager
from .widgets.telemetry_hud import TelemetryHud

log = logging.getLogger("client.ui.main_window")

#: The five pages, in nav order. Order matters: `nav.setCurrentRow(i)` and
#: `stack.setCurrentIndex(i)` are the same index, which is the app's own
#: navigation API that the acceptance test drives.
NAV_PAGES = [
    "Dashboard",
    "Tuning",
    "Fan",
    "Workload",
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
        name_control(self.launch_button, "Launch tunerd", "Start the local daemon and reconnect")
        name_control(self.mock_button, "Use mock mode", "Open the interface with simulated daemon data")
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
        name_control(self.text_label, "Watchdog alert", "Latest daemon watchdog event")
        self.text_label.setWordWrap(True)
        layout.addWidget(self.text_label, 1)
        self.dismiss_button = QPushButton("Dismiss")
        name_control(self.dismiss_button, "Dismiss watchdog alert", "Hide the current watchdog alert")
        self.dismiss_button.clicked.connect(lambda: self.setVisible(False))
        layout.addWidget(self.dismiss_button)

    def show_event(self, event: dict) -> None:
        gpu = event.get("gpu", "?")
        kind = event.get("event", "?")
        detail = event.get("detail", "")
        set_status_text(self.text_label, f"[{gpu}] watchdog: {kind} \u2014 {detail}")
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
    #: Full additive daemon status for read-only workload correlation.
    status_report = Signal(object)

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
        #: Exposed so the Daemon page's host can hide it: this widget is a card
        #: on the Service page now, not a page of its own (spec sec 7).
        self.heading = heading
        layout.addWidget(heading)

        self.status_label = QLabel("Connecting\u2026")
        self.status_label.setProperty("numeric", "true")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        button_row = QHBoxLayout()
        self.refresh_button = QPushButton("Refresh")
        name_control(self.refresh_button, "Refresh daemon status", "Read the daemon's current service status")
        self.refresh_button.clicked.connect(self.refresh)
        self.shutdown_button = QPushButton("Shutdown")
        name_control(self.shutdown_button, "Shut down tunerd", "Request daemon shutdown after confirmation")
        self.shutdown_button.clicked.connect(self._on_shutdown_clicked)
        self.restart_button = QPushButton("Restart")
        name_control(self.restart_button, "Restart tunerd", "Request daemon restart after confirmation")
        self.restart_button.clicked.connect(self._on_restart_clicked)
        button_row.addWidget(self.refresh_button)
        button_row.addWidget(self.shutdown_button)
        button_row.addWidget(self.restart_button)
        button_row.addStretch(1)
        layout.addLayout(button_row)

        layout.addWidget(QLabel("Log tail (daemon_log notifications):"))
        self.log_view = QPlainTextEdit()
        name_control(self.log_view, "Daemon log tail", "Recent daemon log notifications, read only")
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
        self.status_report.emit(status)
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


class TuningPage(QWidget):
    """Tuning, with Profiles folded in (spec sec 7).

    Sliders first, because the sliders are what a person came here to change.
    Profiles becomes a save/load bar above them: a profile is a named set of
    exactly these values, so it belongs beside them rather than one nav click
    away.

    The full manager (the table, apply/save/delete/import/export, and the
    auto-switch rules) sits behind that bar's own disclosure button, collapsed
    by default. Hosting it open was what pushed the third tunable below the
    first 1400x860 viewport: the manager is a secondary tool and the tunables
    are the page. It is collapsed rather than removed, so it is the same live
    `ProfileManager` with every control it always had, one click away.
    """

    #: The bar's height floor, px: a save/load bar squeezed to nothing is a bar
    #: that is not there, and Profiles is supposed to become a save/load bar
    #: rather than disappear. It is a floor, not a ceiling: with the manager
    #: collapsed the bar is exactly this tall, and opening the disclosure grows
    #: it because the user asked for the manager.
    PROFILE_BAR_MIN_HEIGHT = 104

    def __init__(self, sliders: OcSliders, profiles: ProfileManager, parent: QWidget | None = None):
        super().__init__(parent)
        self.sliders = sliders
        self.profiles = profiles

        # The page scrolls rather than demanding the height its two stacked
        # panels would like: a page whose own minimum is taller than the
        # window gets clipped by it, which is the defect the Dashboard's
        # scroll area was added to fix, so this page does not reintroduce it.
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setObjectName("TuningScroll")
        name_control(scroll, "Tuning page scroll area", "Scroll the profile controls and tuning sliders")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        outer.addWidget(scroll)

        content = QWidget()
        content.setObjectName("TuningContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(tokens.SPACE_2, tokens.SPACE_2, tokens.SPACE_2, tokens.SPACE_2)
        layout.setSpacing(tokens.CARD_GAP)

        bar = Card("Profiles: save and load the values below", dense=True)
        self.profile_bar = bar
        bar.setMinimumHeight(self.PROFILE_BAR_MIN_HEIGHT)

        compact = QWidget()
        compact.setObjectName("ProfileBar")
        row = QHBoxLayout(compact)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(tokens.SPACE_2)
        row.addWidget(QLabel("Profile:"))
        self.profile_combo = QComboBox()
        name_control(self.profile_combo, "Tuning profile", "Choose a saved tuning profile to apply")
        self.profile_combo.setToolTip("A profile is a named set of the values below")
        row.addWidget(self.profile_combo, 1)
        self.load_button = QPushButton("Load")
        name_control(self.load_button, "Load tuning profile", "Apply the selected profile to the chosen GPU")
        self.load_button.setToolTip("Apply the selected profile and show the device's read-back")
        self.save_button = QPushButton("Save current state as profile...")
        name_control(self.save_button, "Save current state as profile", "Save the chosen GPU's confirmed values as a profile")
        self.profiles_toggle = QPushButton("Manage profiles")
        name_control(self.profiles_toggle, "Manage profiles", "Show or hide the full profile manager")
        self.profiles_toggle.setCheckable(True)
        self.profiles_toggle.setToolTip("Show the full profile table and the auto-switch rules")
        for button in (self.load_button, self.save_button, self.profiles_toggle):
            row.addWidget(button)
        bar.body.addWidget(compact)

        bar.body.addWidget(profiles)
        # Collapsed by default: the bar and the three tunables are the page.
        profiles.setVisible(False)

        layout.addWidget(bar, 0)
        layout.addWidget(sliders, 0)
        # Extra height stays at the bottom instead of being handed to the
        # sliders, so the page shows the bar and the three tunables at the size
        # they are designed for rather than stretching them to fill 860 px.
        layout.addStretch(1)

        scroll.setWidget(content)
        self.scroll_area = scroll
        self.content = content

        self.load_button.clicked.connect(self._on_load_clicked)
        self.save_button.clicked.connect(self.profiles.save_current_state)
        self.profiles_toggle.toggled.connect(self.toggle_profiles)
        # The combo is the manager's table, seen from the bar: one list, so the
        # two can never disagree about which profiles exist.
        profiles.profiles_changed.connect(self._reload_profile_names)

    # -- the compact profile bar -------------------------------------------

    def _reload_profile_names(self) -> None:
        """Mirror the manager's table into the bar's combo, keeping the current
        selection when it is still there."""
        current = self.profile_combo.currentText()
        names = self.profiles.profile_names()
        self.profile_combo.blockSignals(True)
        self.profile_combo.clear()
        self.profile_combo.addItems(names)
        if current in names:
            self.profile_combo.setCurrentText(current)
        self.profile_combo.blockSignals(False)
        # Nothing to load yet is not a load button that appears to have worked.
        self.load_button.setEnabled(bool(names))

    def _on_load_clicked(self) -> None:
        self.profiles.select_and_apply(self.profile_combo.currentText())

    def toggle_profiles(self, visible: bool) -> None:
        """Show or hide the full profile manager (the bar's disclosure)."""
        self.profiles.setVisible(bool(visible))
        if self.profiles_toggle.isChecked() != bool(visible):
            self.profiles_toggle.setChecked(bool(visible))
        self.profiles_toggle.setText("Hide profile manager" if visible else "Manage profiles")
        self.profiles_toggle.setAccessibleName(self.profiles_toggle.text())
        description = "Hide the full profile manager" if visible else "Show the full profile manager"
        self.profiles_toggle.setAccessibleDescription(description)
        self.profiles_toggle.setToolTip(description)


class WorkloadPage(QWidget):
    """Binner + Headroom + Models on one page (spec sec 7).

    Three cards answering one question, "what can this card run", asked three
    ways: MODELS is what is resident, HEADROOM is what still fits, BINNER is
    what was measured. The three widgets are unchanged; only their host is
    new. The page scrolls rather than clipping, because the binner's table and
    its own curve are tall and a page that hides its own content
    misrepresents the card's state.
    """

    def __init__(
        self,
        models: ModelsPage,
        headroom: HeadroomPage,
        binner: BinnerPage,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.models = models
        self.headroom = headroom
        self.binner = binner

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setObjectName("WorkloadScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        outer.addWidget(scroll)

        content = QWidget()
        content.setObjectName("WorkloadContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(tokens.SPACE_2, tokens.SPACE_2, tokens.SPACE_2, tokens.SPACE_2)
        layout.setSpacing(tokens.CARD_GAP)

        for title, widget, note in (
            ("Models: what is resident", models, "probed on demand; nothing here is inferred"),
            ("Headroom: what still fits", headroom, "the eviction guard's own measurement"),
            ("Binner: what was measured", binner, "a sweep writes only through the daemon"),
        ):
            card = Card(title, dense=True)
            # The widget's own page heading would now be a second title
            # directly under the card's: these are cards, not pages.
            heading = getattr(widget, "heading", None)
            if heading is not None:
                heading.setVisible(False)
            card.body.addWidget(widget)
            if note:
                card.set_note(note)
            layout.addWidget(card, 0)

        layout.addStretch(1)
        scroll.setWidget(content)
        self.scroll_area = scroll
        self.content = content


class DaemonServicesPage(QWidget):
    """Daemon + Sleep on one page (spec sec 7).

    Sleep is daemon behaviour, not a separate concept, so it is a card on this
    page rather than a page of its own: RUNTIME PM (does the card reach
    D3cold, and what is stopping it) above the SERVICE card (uptime,
    connections, log tail, Shutdown/Restart). Both are the same live widgets.
    """

    def __init__(self, daemon: "DaemonPage", sleep: PmPage, parent: QWidget | None = None):
        super().__init__(parent)
        self.daemon = daemon
        self.sleep = sleep

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setObjectName("DaemonScroll")
        name_control(scroll, "Daemon page scroll area", "Scroll runtime power and service controls")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        outer.addWidget(scroll)

        content = QWidget()
        content.setObjectName("DaemonContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(tokens.SPACE_2, tokens.SPACE_2, tokens.SPACE_2, tokens.SPACE_2)
        layout.setSpacing(tokens.CARD_GAP)

        pm_card = Card("Runtime PM: can this card sleep", dense=True)
        # The Sleep widget's own page heading would be a second title under
        # the card's: it is a card on this page now, not a page.
        pm_card.body.addWidget(sleep)
        sleep.heading.setVisible(False)
        pm_card.set_note(
            "Only ever read when you press Refresh: this is the one place in the "
            "client that samples the card's power state."
        )
        layout.addWidget(pm_card, 0)

        service_card = Card("Service", dense=True)
        daemon.heading.setVisible(False)
        service_card.body.addWidget(daemon)
        layout.addWidget(service_card, 0)
        layout.addStretch(1)

        scroll.setWidget(content)
        self.scroll_area = scroll
        self.content = content
        self.pm_card = pm_card
        self.service_card = service_card


class MainWindow(QMainWindow):
    #: Emitted when the window's close is requested (the X button or a
    #: programmatic `close()`). The app decides whether that hides the
    #: window to the tray or quits; the window itself never owns that
    #: decision, so a test can observe the request.
    close_requested = Signal()
    mode_status_changed = Signal(str)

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
        #: When True, a close request hides the window (to the tray) instead
        #: of closing it. The app sets this from the tray's availability;
        #: the window only reports the request, it never decides the outcome.
        self.hide_on_close = False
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

        self.mode_label = QLabel("Mode: unknown")
        self.mode_label.setObjectName("CurrentWorkloadMode")
        name_control(self.mode_label, "Current workload mode", "Observed workload mode from the controller")
        self.mode_receipt_label = QLabel("Profile apply: unknown")
        self.mode_receipt_label.setObjectName("ModeApplyReceipt")
        name_control(self.mode_receipt_label, "Profile apply result", "Most recent profile apply receipt or policy decision")

        body = QWidget()
        body_layout = QHBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)
        outer.addWidget(body, 1)

        self.nav = QListWidget()
        self.nav.setObjectName("SidebarNav")
        name_control(self.nav, "RadeonTune pages", "Choose Dashboard, Tuning, Fan, Workload, or Daemon")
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

        #: The five pages (spec sec 7). Each is a host for the live widgets
        #: above; building a page never reads a device, and none of these
        #: hosts owns a timer.
        self.dashboard_page = self.telemetry_hud
        self.tuning_page = TuningPage(self.oc_sliders, self.profiles_page)
        self.fan_page_host = self.fan_page
        self.workload_page = WorkloadFlow(
            self.models_page, self.headroom_page, self.binner_page
        )
        self.daemon_services_page = DaemonServicesPage(self.daemon_page, self.pm_page)

        #: In NAV_PAGES order, so nav row i and stack index i are the same
        #: thing: that identity is the app's own navigation API.
        for widget in (
            self.dashboard_page,
            self.tuning_page,
            self.fan_page_host,
            self.workload_page,
            self.daemon_services_page,
        ):
            self.stack.addWidget(widget)

        self.nav.currentRowChanged.connect(self._on_nav_changed)
        self.nav.setCurrentRow(0)

        # -- status bar -----------------------------------------------------
        status_bar = self.statusBar()
        self.connection_label = QLabel("disconnected")
        self.beta_label = QLabel("Windows beta")
        self.beta_label.setObjectName("WindowsBetaBadge")
        name_control(self.beta_label, "Windows beta", "Windows support is in beta")
        self.beta_label.setVisible(False)
        self.capability_label = QLabel("")
        self.capability_label.setObjectName("GpuCapabilityStatus")
        name_control(self.capability_label, "GPU capability status", "Unsupported GPU operations and reasons")
        self.gpu_combo = QComboBox()
        name_control(self.gpu_combo, "Selected GPU", "Choose the GPU shown and tuned by RadeonTune")
        self.gpu_combo.currentIndexChanged.connect(self._on_gpu_selected)
        self.daemon_info_label = QLabel("")
        status_bar.addWidget(self.connection_label)
        status_bar.addWidget(self.beta_label)
        status_bar.addWidget(self.mode_label)
        status_bar.addWidget(self.mode_receipt_label, 1)
        status_bar.addWidget(self.capability_label)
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
        self.daemon_page.status_report.connect(self.models_page.set_daemon_status)
        # The suspended share is the product's headline claim, and the
        # Dashboard cannot measure it: this forwards the number the Sleep
        # card read on an explicit Refresh, so the Dashboard renders it
        # without reading a device attribute of its own.
        self.pm_page.diagnosed.connect(self._on_pm_diagnosed)
        # The disconnected case, as a first-class state on the Dashboard's
        # verified values rather than only in the status bar.
        bridge.disconnected.connect(self.telemetry_hud.set_disconnected)
        bridge.disconnected.connect(self.oc_sliders.set_disconnected)
        bridge.disconnected.connect(self.fan_page.set_disconnected)

        # binner.finished -> profile_manager.accept_profile (docs body).
        self.binner_page.sweep_finished.connect(self._on_binner_finished)

    # -- close lifecycle ----------------------------------------------------

    def update_mode_status(self, mode: str | None, profile: str | None, receipt=None) -> None:
        """Show the controller's observed mode and daemon apply outcome."""
        shown_mode = mode or "unknown"
        set_status_text(self.mode_label, f"Mode: {shown_mode}")
        if mode == "conflict":
            detail = f"Conflict: policy choice required; keeping {profile or 'unknown'}"
            visible_detail = f"Policy: keep {profile or 'unknown'}"
        elif mode == "degraded":
            detail = f"Controller degraded; keeping {profile or 'unknown'}"
            visible_detail = f"Degraded: keep {profile or 'unknown'}"
        elif receipt is not None and not receipt.ok:
            detail = f"Profile apply failed: {receipt.reason or 'unknown reason'}"
            visible_detail = "Profile apply failed"
        elif receipt is not None and receipt.ok:
            detail = f"Profile: {receipt.confirmed_profile} (confirmed)"
            visible_detail = detail
        else:
            detail = f"Profile: {profile or 'unknown'}"
            visible_detail = detail
        self.mode_receipt_label.setText(visible_detail)
        self.mode_receipt_label.setToolTip(detail)
        self.mode_receipt_label.setAccessibleDescription(detail)
        self.mode_status_changed.emit(shown_mode)

    def closeEvent(self, event) -> None:
        """A close request: report it, and when `hide_on_close` is set,
        hide the window (to the tray) instead of closing it. The app owns
        the hide-vs-quit decision via `hide_on_close`; the window only
        reports the request and applies the hide when told to."""
        self.close_requested.emit()
        if self.hide_on_close:
            self.hide()
            event.ignore()
        else:
            super().closeEvent(event)

    # -- navigation --------------------------------------------------------

    def page_names(self) -> list[str]:
        """The nav's page names, in nav order."""
        return list(NAV_PAGES)

    def select_page(self, name: str) -> QWidget:
        """Select a page through the app's own navigation API and return it.

        Raises KeyError for an unknown name so a typo in a caller (or a test)
        fails loudly instead of silently leaving the old page selected.
        """
        row = NAV_PAGES.index(name)
        self.nav.setCurrentRow(row)
        current = self.stack.currentWidget()
        if current is None:
            raise RuntimeError(f"the nav selected {name!r} but the stack has no page")
        return current

    def _on_nav_changed(self, row: int) -> None:
        if row < 0:
            return
        self.stack.setCurrentIndex(row)

    # -- connection lifecycle -----------------------------------------------

    def _on_connected(self, info: DaemonInfo) -> None:
        self.beta_label.setVisible(info.platform == "windows")
        self.banner.set_connected(True, detail=str(info.pid))
        self.connection_label.setText("connected")
        self.daemon_info_label.setText(f"pid={info.pid}")
        self.daemon_info_label.setToolTip(f"tunerd pid={info.pid} v{info.version} ({info.driver})")
        # The header carries the daemon version, so the most permanent slot
        # on screen speaks the user's language instead of the status bar's
        # developer vocabulary (spec sec 5).
        self.telemetry_hud.set_daemon_version(f"daemon v{info.version}")
        self.telemetry_hud.set_connected(True)
        self.daemon_page.set_connected(True)
        self._bridge.call("list_gpus", {}, self._on_gpus_result, self._on_gpus_error)

    def _on_disconnected(self, reason: str) -> None:
        self.connection_label.setText("disconnected")
        self.beta_label.setVisible(False)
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
        self.gpu_combo.setPlaceholderText("" if self._known_gpus else "No GPU detected")
        self.gpu_combo.setToolTip("")
        for gpu in self._known_gpus:
            self.gpu_combo.addItem(f"{gpu.name} ({gpu.id})", gpu.id)
        self.gpu_combo.setMinimumWidth(
            max(
                (self.gpu_combo.fontMetrics().horizontalAdvance(self.gpu_combo.itemText(i)) + 36
                 for i in range(self.gpu_combo.count())),
                default=0,
            )
        )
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
            self._current_gpu = None
            self.telemetry_hud.set_gpu_info(None)
            self._show_gpu_capabilities(None)
            self.capability_label.setText("No GPU reported")
            self.capability_label.setToolTip("The connected daemon reported no GPUs")
            self.capability_label.setAccessibleDescription("The connected daemon reported no GPUs")
            self._bridge.call(METHOD_DAEMON_STATUS, {}, self._on_empty_gpu_status, self._on_gpus_error)

    def _on_empty_gpu_status(self, status: dict) -> None:
        if self._known_gpus or self.connection_label.text() != "connected":
            return
        binding = status.get("driver_capability") if isinstance(status, dict) else None
        if not isinstance(binding, dict) or binding.get("supported") is not False:
            return
        reason = binding.get("reason") or "driver unavailable"
        detail = f"GPU unavailable: {reason}"
        self.capability_label.setText(detail)
        self.capability_label.setToolTip(detail)
        self.capability_label.setAccessibleDescription(detail)
        self.gpu_combo.setToolTip(detail)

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
        gpu_info = next((g for g in self._known_gpus if g.id == gpu_id), None)
        self._show_gpu_capabilities(gpu_info)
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
        self.headroom_page.set_gpu(gpu_id)
        # Only re-targets the Sleep card; it samples nothing until the user
        # presses its Refresh, so switching GPUs stays a pure IPC action.
        self.pm_page.set_pci_address(gpu_id)

    def _show_gpu_capabilities(self, gpu: GpuInfo | None) -> None:
        """Surface optional per-operation support without hiding other data."""
        capabilities = gpu.capabilities if gpu is not None else {}
        unsupported = [
            (operation, detail.get("reason") or "unsupported by connected daemon")
            for operation, detail in capabilities.items()
            if detail.get("supported") is False
        ]
        details = "; ".join(f"{operation}: {reason}" for operation, reason in unsupported)
        operations = ", ".join(operation for operation, _reason in unsupported)
        self.capability_label.setText(f"Unsupported: {operations}" if operations else "")
        self.capability_label.setToolTip(details)
        self.capability_label.setAccessibleDescription(details or "All reported operations supported")

        self.fan_page.setEnabled(gpu is not None and capabilities.get("fan", {}).get("supported") is not False)
        for operation, row_key in (
            ("power", "power_cap_w"),
            ("clock", "clock_offset_mhz"),
            ("voltage", "voltage_offset_mv"),
        ):
            row = self.oc_sliders.rows.get(row_key)
            if row is not None:
                row.setEnabled(gpu is not None and capabilities.get(operation, {}).get("supported") is not False)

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

    def _on_pm_diagnosed(self, diagnosis: object) -> None:
        """Forward the Sleep card's suspended share to the Dashboard.

        The Dashboard cannot measure this and must not try: reading the card's
        power state is exactly what wakes it. The Sleep card measured it on an
        explicit Refresh, and the value travels from there to the header's
        Runtime PM row together with the moment it was measured
        (`PmDiagnosis.measured_at`, stamped by the reader), so this process's
        own measurement cannot sit on the Dashboard with no age: the row names
        this client as the measurer and shows how long ago the read was. A
        diagnosis with no fraction forwards None, and the Dashboard then shows
        the dash placeholder rather than a number nobody measured.
        """
        fraction = getattr(diagnosis, "suspended_fraction", None)
        measured_at = getattr(diagnosis, "measured_at", None)
        self.telemetry_hud.set_asleep_share(fraction, measured_at=measured_at)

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

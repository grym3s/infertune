"""RadeonTune GUI bootstrap: QApplication, dark theme, --mock/--socket/--gpu
flags, high-DPI, IpcBridge + MainWindow wiring, and the disconnected-banner
"launch tunerd" / "use mock mode" actions (docs/ARCHITECTURE.md "Runtime
flow" step 1 and "Connection loss").
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Callable

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtWidgets import QApplication

from shared.protocol import resolve_endpoint

from .controller_config import CONTROLLER_CONFIG_VERSION, ControllerConfig, load_controller_config, save_controller_config
from .controller_runtime import ControllerRuntime, DaemonApplier, DEFAULT_PROFILE_FOR_MODE, select_provider
from .controller_service import default_config_path, evidence_from_application
from .ipc_client import IpcBridge
from .mode_controller import ModeController
from .tray import TrayController
from .ui import tokens as ui_tokens
from .ui.main_window import MainWindow

log = logging.getLogger("client.app")

STYLES_PATH = os.path.join(os.path.dirname(__file__), "ui", "styles.qss")

#: The profile a workload mode maps to when the user selects it from the tray.
#: A mode is a workload classification; a profile is a tuning preset. The
#: controller confirms the mapping, but the tray needs a concrete profile name
#: to pass to `select_mode`. Reuse the controller's default mapping so the
#: tray and the state machine never disagree about a mode's profile.
MODE_PROFILE = DEFAULT_PROFILE_FOR_MODE

#: How often the tray polls the workload state, in milliseconds.
MODE_POLL_MS = 5000

#: Module-level handles so the acceptance test (and `main`'s teardown) can
#: reach the constructed tray and controller. Reset at the start of every
#: `main()` call; a fresh `main()` never inherits a previous run's objects.
_tray: TrayController | None = None
_controller: ControllerRuntime | None = None
_lease = None
_resume_user_service = False
_controller_config: ControllerConfig | None = None
_controller_config_path = None
_controller_seeded = False
_controller_gpu: str | None = None
CONTROLLER_UNIT = "radeontune-controller.service"
LEASE_HANDOFF_WAIT_S = 18.0


#: Give the GUI, private mock daemon, and controller time to connect before
#: the release selftest writes its nonce-bound result.
SELFTEST_DURATION_MS = 5000


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="radeontune", description="RadeonTune GUI client for tunerd.")
    parser.add_argument("--mock", action="store_true", help="connect to the dev/--mock tunerd endpoint")
    parser.add_argument("--socket", default=None, help="IPC endpoint path override")
    parser.add_argument("--gpu", default=None, help="GPU id to select initially (defaults to the first GPU reported)")
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="write a nonce-bound connection/tray/controller report and exit with its result "
        "(requires RADEONTUNE_ACCEPTANCE_SELFTEST_REPORT and _NONCE)",
    )
    return parser


def load_stylesheet(path: str = STYLES_PATH) -> str:
    """Read and render the dark theme stylesheet.

    `client/ui/styles.qss` is a template whose `{{TOKEN}}` placeholders are
    filled from `client/ui/tokens.py` (docs/UI-REDESIGN-SPEC-2026-09-09.md
    sec 2), so there is one source of truth for the palette and the spacing
    and no raw hex in a widget can drift away from it.

    Returns "" (no styling, never a crash) if the file is missing so the app
    still runs from odd install layouts; the shipped package always includes
    it. An unreadable file is also the only case that yields "".
    """
    template = ui_tokens.load_template(path)
    if not template:
        log.warning("could not read stylesheet %s; running unstyled", path)
        return ""
    return ui_tokens.render(template)


def _frozen_tunerd_path() -> str | None:
    """Path to the sibling `tunerd` executable when running as a PyInstaller
    bundle (packaging/radeontune.spec builds `dist/radeontune/radeontune`
    and `dist/tunerd/tunerd` as sibling one-dir bundles), else None.

    A frozen `radeontune` has no `daemon` package to run with `-m` (that
    module tree was never bundled into this executable's Analysis -- see
    radeontune.spec, which only lists `client.*` hiddenimports for it), so
    it must exec the separately-frozen `tunerd` binary instead.
    """
    if not getattr(sys, "frozen", False):
        return None
    radeontune_dir = os.path.dirname(sys.executable)
    exe_name = "tunerd.exe" if sys.platform == "win32" else "tunerd"
    candidate = os.path.join(os.path.dirname(radeontune_dir), "tunerd", exe_name)
    return candidate if os.path.isfile(candidate) else None


def _tunerd_launch_argv(mock: bool) -> list[str]:
    """Build the argv used to launch tunerd as a subprocess.

    Source/venv installs re-invoke this same interpreter
    (docs/ARCHITECTURE.md: `.venv/bin/python -m daemon.tunerd`). A frozen
    `radeontune` bundle instead execs the sibling `dist/tunerd/tunerd`
    binary (see `_frozen_tunerd_path`). A missing frozen sibling is an
    error; the frozen GUI executable is not a Python interpreter.
    """
    frozen_tunerd = _frozen_tunerd_path()
    if getattr(sys, "frozen", False) and frozen_tunerd is None:
        raise FileNotFoundError("frozen tunerd sibling executable is missing")
    argv = [frozen_tunerd] if frozen_tunerd else [sys.executable, "-m", "daemon.tunerd"]
    if mock:
        argv.append("--mock")
    return argv


def _privileged_launch_argv(mock: bool) -> list[str] | None:
    """Prefix a privilege-escalation tool in front of the tunerd launch
    argv when one is available (docs/ARCHITECTURE.md: "pkexec/sudo -n if
    available"). Returns None when neither is available so the caller can
    fall back to --mock with a visible notice."""
    base = _tunerd_launch_argv(mock)
    pkexec = shutil.which("pkexec")
    if pkexec:
        return [pkexec] + base
    sudo = shutil.which("sudo")
    if sudo:
        return [sudo, "-n"] + base
    return None


def _infertuned_binary() -> str | None:
    """Locate a built Rust `infertuned` binary — the ship hardware writer
    (AGENTS.md); mirrors run.py's lookup: `RADEONTUNE_INFERTUNED_BIN`
    override, repo-relative release build, then `$PATH`. Returns None when
    nothing executable exists (frozen bundles included), in which case the
    caller keeps the legacy behavior below.
    """
    candidates = []
    override = os.environ.get("RADEONTUNE_INFERTUNED_BIN")
    if override:
        candidates.append(override)
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates.append(os.path.join(repo_root, "rust", "target", "release", "infertuned"))
    found_on_path = shutil.which("infertuned")
    if found_on_path:
        candidates.append(found_on_path)
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def launch_tunerd(*, mock: bool, socket: str | None = None) -> tuple[bool, str]:
    """Attempt to spawn a daemon.

    For a real-hardware (non-mock) launch, when a built Rust `infertuned`
    binary is present, spawn *that* unprivileged against `socket` (default
    the production endpoint) instead of pkexec'ing the legacy Python
    `daemon.tunerd` — infertuned is the ship writer and stays read-only
    unless the operator exported INFERUNTD_CAP_WRITER themselves; this
    never sets it. Only when no infertuned binary is found does the old
    pkexec/`sudo -n` → `--mock` fallback chain below run unchanged.

    Returns (spawned, message) — `spawned` is True if a subprocess was
    started (not a guarantee it stayed up; the GUI banner reconnect logic
    handles that), `message` is shown to the user.
    """
    try:
        _tunerd_launch_argv(mock=mock)
    except FileNotFoundError as exc:
        return False, f"could not launch tunerd: {exc}"
    if not mock:
        infertuned = _infertuned_binary()
        if infertuned is not None:
            argv = [infertuned, "--socket", socket or resolve_endpoint(mock=False)]
            try:
                subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                return True, f"launching Rust infertuned ({infertuned})..."
            except OSError as exc:
                log.warning("failed to launch infertuned via %s: %s", infertuned, exc)
        argv = _privileged_launch_argv(mock=False)
        if argv is not None:
            try:
                subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                return True, f"launching tunerd via {argv[0]}..."
            except OSError as exc:
                log.warning("failed to launch tunerd via %s: %s", argv[0], exc)
        # No privilege-escalation tool found (or it failed to spawn): fall
        # back to --mock and say so, per docs/ARCHITECTURE.md.
        try:
            subprocess.Popen(
                _tunerd_launch_argv(mock=True), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
            )
            return True, "no pkexec/sudo available; launched tunerd --mock instead"
        except OSError as exc:
            return False, f"could not launch tunerd: {exc}"

    try:
        subprocess.Popen(
            _tunerd_launch_argv(mock=True), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
        )
        return True, "launching tunerd --mock..."
    except OSError as exc:
        return False, f"could not launch tunerd --mock: {exc}"


def _systemctl_user(*args: str) -> bool:
    try:
        result = subprocess.run(
            ["systemctl", "--user", *args, CONTROLLER_UNIT],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _acquire_desktop_lease(*, mock: bool):
    """Own profile application, taking over an active user service if needed."""
    global _resume_user_service
    from .controller_service import ControllerAlreadyRunning, ControllerLease, default_lease_path

    path = default_lease_path()
    try:
        return ControllerLease.acquire(path)
    except ControllerAlreadyRunning:
        if mock:
            return None
    except OSError as exc:
        log.warning("could not acquire controller lease: %s", exc)
        return None
    service_was_active = _systemctl_user("is-active", "--quiet")
    if service_was_active:
        _resume_user_service = True
        if not _systemctl_user("stop"):
            log.warning("stop request for %s did not confirm; waiting for lease release", CONTROLLER_UNIT)
    # The owner can exit between our failed flock and `is-active` returning
    # false. Retry the flock even then; only a service we actually observed
    # active creates a restart obligation on desktop teardown.
    deadline = time.monotonic() + LEASE_HANDOFF_WAIT_S
    next_service_check = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        try:
            return ControllerLease.acquire(path)
        except ControllerAlreadyRunning:
            if not service_was_active and time.monotonic() >= next_service_check:
                service_was_active = _systemctl_user("is-active", "--quiet")
                if service_was_active:
                    _resume_user_service = True
                    if not _systemctl_user("stop"):
                        log.warning("stop request for %s did not confirm; waiting for lease release", CONTROLLER_UNIT)
                next_service_check = time.monotonic() + 1.0
            time.sleep(0.05)
        except OSError as exc:
            log.warning("could not acquire controller lease after service stop: %s", exc)
            return None
    return None


def _release_desktop_lease() -> None:
    global _lease, _resume_user_service
    try:
        if _lease is not None:
            _lease.release()
            _lease = None
    finally:
        if _resume_user_service:
            if not _systemctl_user("start"):
                log.warning("could not restart %s after desktop exit", CONTROLLER_UNIT)
            _resume_user_service = False


def _wire_mode_controller(
    qapp: QApplication,
    bridge: IpcBridge,
    window: "MainWindow",
    *,
    mock: bool,
) -> tuple[TrayController, ControllerRuntime | None]:
    """Construct the one tray and one controller for this app, wire their
    signals to the controller, and attach them to the Qt lifecycle.

    The tray reports intent only; this is where the intent becomes action:
    a mode selection or 'Return to Stock' routes through the controller,
    which applies the profile via the daemon. A window close hides to the
    tray when one is available; an explicit Quit stops both and quits.
    """
    global _tray, _controller, _lease, _controller_config, _controller_config_path

    _lease = _acquire_desktop_lease(mock=mock)
    controller = None
    if _lease is not None:
        # Mock sessions remain isolated from the user's persisted controller
        # policy; a development GUI must not rewrite production state.
        _controller_config_path = None if mock else default_config_path()
        try:
            config = (
                load_controller_config(_controller_config_path)
                if _controller_config_path is not None and _controller_config_path.exists()
                else ControllerConfig(schema_version=CONTROLLER_CONFIG_VERSION)
            )
        except (OSError, ValueError) as exc:
            log.error("controller config unavailable: %s", exc)
            _release_desktop_lease()
            config = None
        _controller_config = config
    if _lease is not None and _controller_config is not None:
        applier = DaemonApplier(
            bridge,
            gpu_supplier=lambda: window._current_gpu,
            profile_supplier=lambda name: next(
                (p for p in window.profiles_page._profiles if p.get("name") == name), None
            ),
        )
        controller = ControllerRuntime(
            applier=applier,
            controller=ModeController(config=_controller_config, applier=applier),
        )
    tray = TrayController()
    if controller is None:
        tray.set_actions_enabled(False)

    _tray, _controller = tray, controller

    # The tray offers the workload modes; the controller is the source of
    # truth for which one is active.
    if controller is not None:
        tray.set_modes(MODE_PROFILE)
    tray.set_mode(None)
    if controller is None:
        window.update_mode_status(None, None)

    def _on_mode_selected(mode: str) -> None:
        if controller is None or mode not in MODE_PROFILE or not _ensure_controller_seeded():
            return
        controller.select_mode(mode, MODE_PROFILE[mode])
        _persist_controller_state()
        _poll_mode()

    def _on_return_to_stock() -> None:
        if controller is None or not _ensure_controller_seeded():
            return
        controller.select_mode("idle", "Stock")
        _persist_controller_state()
        _poll_mode()

    def _on_profile_selected(profile: str) -> None:
        if controller is None or not _ensure_controller_seeded():
            return
        mode = controller.controller.snapshot.mode
        controller.select_mode(mode if mode in MODE_PROFILE else "idle", profile)
        _persist_controller_state()
        _poll_mode()

    def _on_show_window() -> None:
        window.show()
        window.raise_()

    def _on_quit() -> None:
        qapp.quit()

    tray.mode_selected.connect(_on_mode_selected)
    tray.profile_selected.connect(_on_profile_selected)
    tray.return_to_stock.connect(_on_return_to_stock)
    tray.show_window_requested.connect(_on_show_window)
    tray.quit_requested.connect(_on_quit)

    # A window close hides to the tray when one is available; otherwise the
    # app quits (the normal no-tray condition).
    window.hide_on_close = tray.available
    window.close_requested.connect(_on_window_close)
    if tray.available:
        qapp.setQuitOnLastWindowClosed(False)

    def _on_profiles_changed() -> None:
        tray.set_profiles(window.profiles_page.profile_names())

    window.profiles_page.profiles_changed.connect(_on_profiles_changed)
    _on_profiles_changed()

    status: dict[str, object] = {}

    def _refresh_status() -> None:
        tray.set_status(**status)

    def _on_state(state) -> None:
        if state.gpu != window._current_gpu:
            return
        status.update(
            gpu=state.gpu,
            profile=state.profile,
            power_cap_w=state.power_cap_w,
            voltage_offset_mv=state.voltage_offset_mv,
        )
        _refresh_status()

    def _on_telemetry(sample) -> None:
        if sample.gpu != window._current_gpu:
            return
        status.update(junction_c=sample.temp_c.junction, fan_rpm=sample.fan_rpm)
        _refresh_status()

    bridge.state.connect(_on_state)
    bridge.telemetry.connect(_on_telemetry)
    bridge.disconnected.connect(lambda _reason: (status.clear(), _refresh_status()))

    # Keep the tray's mode line truthful: poll the controller's confirmed
    # mode on a slow timer and push it to the tray.
    poll = QTimer(window)
    poll.timeout.connect(_poll_mode)
    if controller is not None:
        poll.start(MODE_POLL_MS)

    # Expose to the acceptance test and to `main`'s teardown.
    qapp.tray = tray  # type: ignore[attr-defined]
    qapp.controller = controller  # type: ignore[attr-defined]

    tray.start()
    if controller is not None:
        controller.start()
    return tray, controller


def _on_window_close() -> None:
    """A window close: hide to the tray when one is available, else quit."""
    global _tray
    window = _window
    if window is not None and _tray is not None and _tray.available:
        window.hide()
    else:
        QApplication.instance().quit()


def _poll_mode() -> None:
    """Observe desktop evidence, then publish the controller's confirmed mode."""
    global _tray, _controller
    if _tray is None or _controller is None or not _ensure_controller_seeded():
        return
    application = select_provider(os.environ).gather()
    evidence = evidence_from_application(application, time.monotonic())
    _controller.poll_once_sync(evidence, env=os.environ, application_evidence=application)
    _persist_controller_state()
    snapshot = _controller.controller.snapshot
    shown_mode = snapshot.mode if snapshot.evidence is not None or snapshot.last_receipt is not None else None
    _tray.set_mode(shown_mode)
    if _window is not None:
        _window.update_mode_status(shown_mode, snapshot.confirmed_profile, snapshot.last_receipt)


def _ensure_controller_seeded() -> bool:
    """Read live daemon state under the lease before any profile decision."""
    global _controller_seeded, _controller_gpu
    if _controller is None or _window is None or _window._current_gpu is None:
        return False
    gpu = _window._current_gpu
    if _controller_seeded and _controller_gpu == gpu:
        return True
    try:
        confirmed = _controller.applier.confirmed_profile_from_readback()
        state = _controller_config.controller_state if _controller_config is not None else {}
        # A persisted override belongs to the GPU it was saved for. Never
        # carry it across a user selection of a different GPU.
        if state.get("gpu") != gpu:
            state = {}
        _controller.controller.restore_state(state, confirmed_profile=confirmed)
    except Exception as exc:  # noqa: BLE001 - any read-back failure keeps tuning disabled
        log.warning("controller read-back unavailable; delaying mode decisions: %s", exc)
        return False
    _controller_gpu = gpu
    _controller_seeded = True
    return True


def _persist_controller_state() -> None:
    if _controller is None or _controller_config is None or _controller_gpu is None:
        return
    state = _controller.controller.export_state()
    state["gpu"] = _controller_gpu
    _controller_config.controller_state = state
    if _controller_config_path is not None:
        try:
            save_controller_config(_controller_config, _controller_config_path)
        except OSError as exc:
            log.warning("could not save controller state: %s", exc)


# The window `main` constructed, so `_on_window_close` can reach it.
_window: "MainWindow | None" = None


def main(argv: list[str] | None = None, *, on_window_ready: Callable[["MainWindow", QApplication], None] | None = None) -> int:
    """Bootstrap the GUI. `on_window_ready`, when given, is invoked with
    the constructed `(window, app)` just before entering the Qt event
    loop — the acceptance test's hook (docs body: "launch the app via
    client.app.main(['--mock']) with a test hook to obtain the window")
    to drive the live window and call `app.quit()` when done."""
    global _tray, _controller, _window, _lease, _resume_user_service
    global _controller_config, _controller_config_path, _controller_seeded, _controller_gpu
    _tray = _controller = _window = _lease = None
    _resume_user_service = False
    _controller_config = _controller_config_path = None
    _controller_seeded = False
    _controller_gpu = None
    parser = build_parser()
    args = parser.parse_args(argv)
    report_path = os.environ.get("RADEONTUNE_ACCEPTANCE_SELFTEST_REPORT")
    nonce = os.environ.get("RADEONTUNE_ACCEPTANCE_SELFTEST_NONCE")
    if args.selftest and (not report_path or not nonce):
        log.error("--selftest requires RADEONTUNE_ACCEPTANCE_SELFTEST_REPORT and _NONCE")
        return 2

    if hasattr(Qt, "AA_EnableHighDpiScaling"):
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)  # type: ignore[attr-defined]
    if hasattr(Qt, "AA_UseHighDpiPixmaps"):
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)  # type: ignore[attr-defined]

    app = QApplication.instance() or QApplication(argv if argv is not None else sys.argv[:1])
    app.setApplicationName("RadeonTune")
    app.setOrganizationName("radeontune")
    # Wayland app_id / X11 WM_CLASS come from the desktop file name; without it
    # the window reports as "python3" and no dock/taskbar icon can match.
    app.setDesktopFileName("io.github.radeontune.RadeonTune")  # type: ignore[attr-defined]
    stylesheet = load_stylesheet()
    if app.styleSheet() != stylesheet:
        app.setStyleSheet(stylesheet)

    prior_quit_on_last_window = app.quitOnLastWindowClosed()
    bridge = None
    window = None
    mock_child: subprocess.Popen | None = None
    mock_runtime: tempfile.TemporaryDirectory | None = None
    try:
        endpoint = args.socket or resolve_endpoint(args.mock)
        if args.selftest and args.mock and args.socket is None:
            # An isolated endpoint proves that this sibling daemon works,
            # independent of any already-running development mock service.
            mock_runtime = tempfile.TemporaryDirectory(prefix="radeontune-selftest-")
            endpoint = os.path.join(mock_runtime.name, "tunerd.sock")
            try:
                daemon_argv = _tunerd_launch_argv(mock=True)
                daemon_argv.extend(["--socket", endpoint, "--state-dir", os.path.join(mock_runtime.name, "state")])
                mock_child = subprocess.Popen(
                    daemon_argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
                )
            except OSError as exc:
                log.error("could not launch private selftest tunerd: %s", exc)
                return 2
        bridge = IpcBridge(endpoint)
        window = MainWindow(bridge, initial_gpu=args.gpu, mock=args.mock, launch_tunerd_fn=launch_tunerd)
        _window = window
        window.show()
        bridge.start()
        _wire_mode_controller(app, bridge, window, mock=args.mock)

        if args.selftest:
            def finish_acceptance_selftest() -> None:
                child_exit = mock_child.poll() if mock_child is not None else None
                result = {
                    "nonce": nonce,
                    "connected": window.connection_label.text() == "connected",
                    "gpu": window._current_gpu,
                    "window_visible": window.isVisible(),
                    "tray_started": _tray is not None and _tray.is_running and _tray.start_count == 1,
                    "tray_available": _tray.available if _tray is not None else False,
                    "controller_started": _controller is not None and _controller.is_running,
                    "controller_owns_lease": _lease is not None and _lease.acquired,
                    "mock_child_pid": mock_child.pid if mock_child is not None else None,
                    "mock_child_exit_code": child_exit,
                }
                result["passed"] = bool(
                    result["nonce"] and result["connected"] and result["gpu"] and
                    result["window_visible"] and result["tray_started"] and
                    result["controller_started"] and result["controller_owns_lease"] and
                    child_exit is None
                )
                try:
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(report_path, flags, 0o600)
                    try:
                        os.write(fd, (json.dumps(result, sort_keys=True) + "\n").encode())
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                except OSError as exc:
                    log.error("could not write acceptance selftest report: %s", exc)
                    app.exit(2)
                    return
                app.exit(0 if result["passed"] else 1)

            QTimer.singleShot(SELFTEST_DURATION_MS, finish_acceptance_selftest)

        if on_window_ready is not None:
            on_window_ready(window, app)

        return app.exec()
    finally:
        try:
            if _controller is not None:
                _controller.stop()
            if _tray is not None:
                _tray.dispose()
            app.tray = None  # type: ignore[attr-defined]
            app.controller = None  # type: ignore[attr-defined]
            _release_desktop_lease()
            try:
                if bridge is not None:
                    bridge.close()
            finally:
                if window is not None:
                    window.hide_on_close = False
                    window.close()
                    window.setParent(None)
                    window.deleteLater()
                app.setQuitOnLastWindowClosed(prior_quit_on_last_window)
                app.processEvents()
                # Drain only our own window; a shared QApplication may have
                # unrelated host widgets awaiting deferred deletion.
                if window is not None:
                    app.sendPostedEvents(window, QEvent.Type.DeferredDelete)
                _window = None
        finally:
            if mock_child is not None:
                if mock_child.poll() is None:
                    try:
                        mock_child.terminate()
                    except ProcessLookupError:
                        pass
                try:
                    mock_child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    mock_child.kill()
                    mock_child.wait(timeout=5)
            if mock_runtime is not None:
                mock_runtime.cleanup()


if __name__ == "__main__":
    sys.exit(main())

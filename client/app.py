"""RadeonTune GUI bootstrap: QApplication, dark theme, --mock/--socket/--gpu
flags, high-DPI, IpcBridge + MainWindow wiring, and the disconnected-banner
"launch tunerd" / "use mock mode" actions (docs/ARCHITECTURE.md "Runtime
flow" step 1 and "Connection loss").
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import subprocess
import sys
from typing import Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication

from shared.protocol import resolve_endpoint

from .ipc_client import IpcBridge
from .ui import tokens as ui_tokens
from .ui.main_window import MainWindow

log = logging.getLogger("client.app")

STYLES_PATH = os.path.join(os.path.dirname(__file__), "ui", "styles.qss")


#: How long `--selftest` keeps the app alive before quitting, in
#: milliseconds (packaging/radeontune.spec's PyInstaller build smoke test:
#: "dist/radeontune/radeontune --mock must start offscreen for 5 s and
#: exit 0").
SELFTEST_DURATION_MS = 5000


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="radeontune", description="RadeonTune GUI client for tunerd.")
    parser.add_argument("--mock", action="store_true", help="connect to the dev/--mock tunerd endpoint")
    parser.add_argument("--socket", default=None, help="IPC endpoint path override")
    parser.add_argument("--gpu", default=None, help="GPU id to select initially (defaults to the first GPU reported)")
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="start the window, wait a few seconds, then quit and exit 0 (packaging smoke test; "
        "combine with QT_QPA_PLATFORM=offscreen)",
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
    binary (see `_frozen_tunerd_path`); if that binary is missing, fall
    back to `-m daemon.tunerd` so the failure surfaces as a clear
    FileNotFoundError rather than silently launching nothing.
    """
    frozen_tunerd = _frozen_tunerd_path()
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


def launch_tunerd(*, mock: bool) -> tuple[bool, str]:
    """Attempt to spawn tunerd. Tries pkexec/`sudo -n` for a privileged
    (real-hardware) daemon first; if neither is available, falls back to
    an unprivileged `--mock` launch and says so.

    Returns (spawned, message) — `spawned` is True if a subprocess was
    started (not a guarantee it stayed up; the GUI banner reconnect logic
    handles that), `message` is shown to the user.
    """
    if not mock:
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


def main(argv: list[str] | None = None, *, on_window_ready: Callable[["MainWindow", QApplication], None] | None = None) -> int:
    """Bootstrap the GUI. `on_window_ready`, when given, is invoked with
    the constructed `(window, app)` just before entering the Qt event
    loop — the acceptance test's hook (docs body: "launch the app via
    client.app.main(['--mock']) with a test hook to obtain the window")
    to drive the live window and call `app.quit()` when done."""
    parser = build_parser()
    args = parser.parse_args(argv)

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
    app.setStyleSheet(load_stylesheet())

    endpoint = args.socket or resolve_endpoint(args.mock)
    bridge = IpcBridge(endpoint)

    window = MainWindow(bridge, initial_gpu=args.gpu, mock=args.mock, launch_tunerd_fn=launch_tunerd)
    window.show()
    bridge.start()

    if args.selftest:
        QTimer.singleShot(SELFTEST_DURATION_MS, app.quit)

    if on_window_ready is not None:
        on_window_ready(window, app)

    exit_code = app.exec()
    bridge.close()
    window.close()
    window.setParent(None)
    window.deleteLater()
    app.processEvents()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())

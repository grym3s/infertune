#!/usr/bin/env python3
"""Single-command launcher for RadeonTune (docs/ARCHITECTURE.md "Runtime
flow" step 1).

1. Resolves the IPC endpoint for this platform/mode (`shared.protocol.
   resolve_endpoint`), unless `--socket` overrides it.
2. Probes the endpoint with a `hello` call. If a daemon answers, nothing is
   started; the GUI just connects to what's already running.
3. If no daemon answers and `--no-daemon` was not passed, starts one as a
   child process: on Linux via `pkexec`/`sudo -n` if either is available
   (a real, privileged tunerd talking to real hardware), else falls back to
   an unprivileged `tunerd --mock` with a clear printed notice. On Windows,
   attempts an elevated launch via `ShellExecuteW(..., "runas", ...)`, else
   falls back to `--mock` the same way.
4. Starts the GUI (`client.app.main`). The daemon child dies with the GUI
   (best-effort `terminate()`/`kill()` on exit) unless `--keep-daemon` is
   passed, matching docs/ARCHITECTURE.md ("daemon is a child that dies with
   the GUI unless --keep-daemon").

Flags: `--mock`, `--no-daemon`, `--socket PATH`, `--keep-daemon`, `--gpu`,
and `--selftest` (forwarded to `client.app.main` for the packaging smoke
test).
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import grp
import os
import shutil
import subprocess
import sys
import time

from shared.protocol import resolve_endpoint

#: How long we wait for a freshly-spawned daemon to start answering
#: `hello` before giving up and starting the GUI anyway (it will show the
#: disconnected banner and keep retrying via IpcBridge's reconnect loop).
DAEMON_START_TIMEOUT_S = 8.0

#: Probe timeout for a single `hello` attempt, in seconds.
HELLO_PROBE_TIMEOUT_S = 1.0

#: `probe_daemon_status()` results (docs body item 4).
DAEMON_STATUS_CONNECTED = "connected"
DAEMON_STATUS_PERMISSION_DENIED = "permission_denied"
DAEMON_STATUS_NOT_RUNNING = "not_running"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run.py",
        description="Start tunerd (if needed) and the RadeonTune GUI in one command.",
    )
    parser.add_argument("--mock", action="store_true", help="use the dev/--mock endpoint and driver end to end")
    parser.add_argument(
        "--no-daemon",
        action="store_true",
        help="never spawn a daemon; just start the GUI and let it show the disconnected banner if none is running",
    )
    parser.add_argument("--socket", default=None, help="IPC endpoint path override, passed through to both processes")
    parser.add_argument("--gpu", default=None, help="GPU id to select initially, passed through to the GUI")
    parser.add_argument(
        "--keep-daemon",
        action="store_true",
        help="do not terminate a daemon this script spawned when the GUI exits",
    )
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="packaging smoke test: start the GUI, wait a few seconds, exit 0 (forwarded to client.app.main)",
    )
    return parser


async def _probe_hello(endpoint: str, *, timeout: float = HELLO_PROBE_TIMEOUT_S) -> bool:
    """True if something at `endpoint` answers a `hello` request."""
    from client.ipc_client import AsyncIpcClient

    client = AsyncIpcClient(endpoint, request_timeout=timeout)
    try:
        await client.connect(timeout=timeout)
        return True
    except Exception:
        return False
    finally:
        await client.close()


def probe_daemon(endpoint: str) -> bool:
    return asyncio.run(_probe_hello(endpoint))


#: Substrings that mark a connect failure's `str(exc)` as EACCES/permission
#: denied (docs body item 4), so the caller can distinguish "the daemon is
#: running but this session can't authenticate" from "no daemon at all".
_PERMISSION_DENIED_MARKERS = ("permission denied", "errno 13")


def _looks_like_permission_denied(reason: str) -> bool:
    lowered = reason.lower()
    return any(marker in lowered for marker in _PERMISSION_DENIED_MARKERS)


def current_group_names() -> list[str]:
    """The caller's current supplementary + primary group names (`id -nG`
    equivalent), used to build the EACCES hint message (docs body item 4).
    Never raises: an unresolvable gid is just skipped."""
    names: list[str] = []
    for gid in os.getgroups() if hasattr(os, "getgroups") else []:
        try:
            names.append(grp.getgrgid(gid).gr_name)
        except (KeyError, OverflowError):
            continue
    try:
        names.append(grp.getgrgid(os.getgid()).gr_name)
    except (KeyError, OverflowError):
        pass
    return names


def _group_permission_hint(endpoint: str) -> str:
    groups = current_group_names()
    groups_str = ", ".join(sorted(set(groups))) or "(none)"
    return (
        f"tunerd is running but your session lacks the tunerd group \u2014 log out and back in "
        f"(or run: newgrp tunerd) and reconnect. Endpoint: {endpoint!r}. Your current groups: {groups_str}."
    )


async def _probe_daemon_status(endpoint: str, *, timeout: float = HELLO_PROBE_TIMEOUT_S) -> str:
    """Distinguish "no daemon" from "daemon running but this session can't
    authenticate" (docs body item 4): a `hello` connect failing with
    `PermissionError`/`EACCES` means the socket exists and a daemon is
    listening, it is just that this process's group membership predates
    the daemon's `chmod 0660 root:tunerd` (or a fresh `usermod -aG` that
    hasn't taken effect in this login session yet) -- escalating via
    pkexec/sudo in that case would silently start a *second* daemon
    instead of fixing the real problem, so the caller must never do that."""
    from client.ipc_client import AsyncIpcClient

    client = AsyncIpcClient(endpoint, request_timeout=timeout)
    try:
        await client.connect(timeout=timeout)
        return DAEMON_STATUS_CONNECTED
    except PermissionError:
        return DAEMON_STATUS_PERMISSION_DENIED
    except OSError as exc:
        if getattr(exc, "errno", None) == 13 or _looks_like_permission_denied(str(exc)):  # EACCES
            return DAEMON_STATUS_PERMISSION_DENIED
        return DAEMON_STATUS_NOT_RUNNING
    except Exception:
        return DAEMON_STATUS_NOT_RUNNING
    finally:
        await client.close()


def probe_daemon_status(endpoint: str) -> str:
    return asyncio.run(_probe_daemon_status(endpoint))




def _tunerd_argv(*, mock: bool, socket: str | None) -> list[str]:
    argv = [sys.executable, "-m", "daemon.tunerd"]
    if mock:
        argv.append("--mock")
    if socket:
        argv.extend(["--socket", socket])
    return argv


def _infertuned_binary() -> str | None:
    """Locate a built Rust `infertuned` binary (AGENTS.md: the ship hardware
    writer; the Python `tunerd` above is legacy reference only).

    Checked in order: `RADEONTUNE_INFERTUNED_BIN` env override, the
    repo-relative release build (`rust/target/release/infertuned`), then
    `$PATH`. Returns None if nothing executable is found, so the caller
    falls back to the legacy Python path below unchanged — this is purely
    a preference for the ship daemon when it happens to be present, never
    a hard requirement.
    """
    candidates = []
    override = os.environ.get("RADEONTUNE_INFERTUNED_BIN")
    if override:
        candidates.append(override)
    repo_root = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(repo_root, "rust", "target", "release", "infertuned"))
    found_on_path = shutil.which("infertuned")
    if found_on_path:
        candidates.append(found_on_path)
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _privileged_argv(privesc: list[str], *, socket: str | None) -> list[str]:
    """Build the elevated tunerd command line.

    pkexec sanitizes the environment and resets the child's cwd; sudo -n
    resets the environment. Both made `-m daemon.tunerd` die with
    ModuleNotFoundError right after authentication (observed 2026-09-14), so
    the repo root rides along as an absolute PYTHONPATH via env(1).
    """
    repo_root = os.path.dirname(os.path.abspath(__file__))
    return [*privesc, "env", f"PYTHONPATH={repo_root}", *_tunerd_argv(mock=False, socket=socket)]


def _spawn_linux(*, mock: bool, socket: str | None) -> tuple[subprocess.Popen | None, bool, str]:
    """Returns (process_or_None, mock_fallback, message)."""
    if not mock and socket:
        # Prefer the Rust ship daemon when it is present and the caller
        # gave an explicit --socket to run it against (AGENTS.md: infertuned
        # is the ship hardware writer; Python tunerd above is legacy
        # reference only). infertuned is read-only unless the operator has
        # exported INFERUNTD_CAP_WRITER themselves -- run.py never sets it,
        # so this never silently grants a write path. Falls through to the
        # existing Python tunerd flow below if no binary is found.
        infertuned = _infertuned_binary()
        if infertuned is not None:
            try:
                proc = subprocess.Popen([infertuned, "--socket", socket])
                return proc, False, f"starting Rust infertuned ({infertuned})..."
            except OSError as exc:
                print(f"run.py: failed to launch infertuned at {infertuned}: {exc}", file=sys.stderr)
    if not mock:
        pkexec = shutil.which("pkexec")
        sudo = shutil.which("sudo")
        privileged_argv: list[str] | None = None
        tool = None
        if pkexec:
            privileged_argv = _privileged_argv([pkexec], socket=socket)
            tool = pkexec
        elif sudo:
            privileged_argv = _privileged_argv([sudo, "-n"], socket=socket)
            tool = sudo
        if privileged_argv is not None:
            try:
                proc = subprocess.Popen(privileged_argv)
                return proc, False, f"starting tunerd via {tool}..."
            except OSError as exc:
                print(f"run.py: failed to launch tunerd via {tool}: {exc}", file=sys.stderr)
        print(
            "run.py: neither pkexec nor sudo -n is available to start a privileged tunerd; "
            "falling back to an unprivileged tunerd --mock (mock hardware, no real GPU control).",
            file=sys.stderr,
        )
    try:
        proc = subprocess.Popen(_tunerd_argv(mock=True, socket=socket))
        return proc, True, "starting tunerd --mock..."
    except OSError as exc:
        print(f"run.py: could not launch tunerd --mock either: {exc}", file=sys.stderr)
        return None, True, f"could not launch any tunerd: {exc}"


def _spawn_windows(*, mock: bool, socket: str | None) -> tuple[subprocess.Popen | None, bool, str]:
    if not mock:
        try:
            import ctypes

            argv = _tunerd_argv(mock=False, socket=socket)
            params = " ".join(argv[1:])
            # SW_SHOWNORMAL = 1. This launches an *independent*, elevated
            # process via the shell (UAC prompt); Python's subprocess module
            # cannot itself carry the "runas" verb, so there is no Popen
            # handle for this branch -- treat it like an unmanaged daemon
            # (the GUI's reconnect loop finds it once it comes up) and never
            # terminate it on exit, regardless of --keep-daemon.
            result = ctypes.windll.shell32.ShellExecuteW(  # type: ignore[attr-defined]
                None, "runas", sys.executable, params, None, 1
            )
            if result > 32:
                return None, False, "requested an elevated tunerd via ShellExecuteW(runas)..."
            print(
                f"run.py: ShellExecuteW(runas) failed (code {result}); falling back to tunerd --mock.",
                file=sys.stderr,
            )
        except Exception as exc:
            print(f"run.py: elevated launch failed ({exc}); falling back to tunerd --mock.", file=sys.stderr)
    try:
        proc = subprocess.Popen(_tunerd_argv(mock=True, socket=socket))
        return proc, True, "starting tunerd --mock..."
    except OSError as exc:
        print(f"run.py: could not launch tunerd --mock either: {exc}", file=sys.stderr)
        return None, True, f"could not launch any tunerd: {exc}"


def spawn_daemon(*, mock: bool, socket: str | None) -> tuple[subprocess.Popen | None, bool, str]:
    if sys.platform == "win32":
        return _spawn_windows(mock=mock, socket=socket)
    return _spawn_linux(mock=mock, socket=socket)


def wait_for_daemon(endpoint: str, *, timeout: float = DAEMON_START_TIMEOUT_S) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if probe_daemon(endpoint):
            return True
        time.sleep(0.3)
    return probe_daemon(endpoint)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    endpoint = args.socket or resolve_endpoint(args.mock)

    daemon_proc: subprocess.Popen | None = None
    effective_mock = args.mock

    if args.no_daemon:
        print(f"run.py: --no-daemon set; not starting tunerd (endpoint: {endpoint}).")
    else:
        status = probe_daemon_status(endpoint)
        if status == DAEMON_STATUS_CONNECTED:
            print(f"run.py: tunerd already answering hello at {endpoint}; not starting another one.")
        elif status == DAEMON_STATUS_PERMISSION_DENIED:
            # docs body item 4: the socket exists and a daemon is
            # listening; escalating via pkexec/sudo here would spawn a
            # second daemon instead of fixing the real problem (a session
            # whose group membership predates joining `tunerd`), so we
            # never do that. Fall back to --mock only.
            print(f"run.py: {_group_permission_hint(endpoint)}", file=sys.stderr)
            print("run.py: falling back to --mock (no privileged tunerd will be started).", file=sys.stderr)
            effective_mock = True
            endpoint = args.socket or resolve_endpoint(True)
        else:
            daemon_proc, fell_back_to_mock, message = spawn_daemon(mock=args.mock, socket=args.socket)
            print(f"run.py: {message}")
            if fell_back_to_mock and not args.mock:
                effective_mock = True
                endpoint = args.socket or resolve_endpoint(True)
            if daemon_proc is not None:
                ready = wait_for_daemon(endpoint)
                if not ready:
                    print(
                        f"run.py: tunerd did not answer hello at {endpoint} within {DAEMON_START_TIMEOUT_S:.0f}s; "
                        "starting the GUI anyway (it will keep retrying).",
                        file=sys.stderr,
                    )

            if daemon_proc is not None and not args.keep_daemon:

                def _stop_daemon() -> None:
                    if daemon_proc.poll() is not None:
                        return
                    daemon_proc.terminate()
                    try:
                        daemon_proc.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        daemon_proc.kill()
                        daemon_proc.wait(timeout=5.0)

                atexit.register(_stop_daemon)

    from client.app import main as gui_main

    gui_argv: list[str] = []
    if effective_mock:
        gui_argv.append("--mock")
    if args.socket:
        gui_argv.extend(["--socket", args.socket])
    if args.gpu:
        gui_argv.extend(["--gpu", args.gpu])
    if args.selftest:
        gui_argv.append("--selftest")

    return gui_main(gui_argv)


if __name__ == "__main__":
    sys.exit(main())

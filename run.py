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
import shutil
import subprocess
import sys
import time

from shared.protocol import METHOD_HELLO, resolve_endpoint

#: How long we wait for a freshly-spawned daemon to start answering
#: `hello` before giving up and starting the GUI anyway (it will show the
#: disconnected banner and keep retrying via IpcBridge's reconnect loop).
DAEMON_START_TIMEOUT_S = 8.0

#: Probe timeout for a single `hello` attempt, in seconds.
HELLO_PROBE_TIMEOUT_S = 1.0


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


def _tunerd_argv(*, mock: bool, socket: str | None) -> list[str]:
    argv = [sys.executable, "-m", "daemon.tunerd"]
    if mock:
        argv.append("--mock")
    if socket:
        argv.extend(["--socket", socket])
    return argv


def _spawn_linux(*, mock: bool, socket: str | None) -> tuple[subprocess.Popen | None, bool, str]:
    """Returns (process_or_None, mock_fallback, message)."""
    if not mock:
        pkexec = shutil.which("pkexec")
        sudo = shutil.which("sudo")
        privileged_argv: list[str] | None = None
        tool = None
        if pkexec:
            privileged_argv = [pkexec] + _tunerd_argv(mock=False, socket=socket)
            tool = pkexec
        elif sudo:
            privileged_argv = [sudo, "-n"] + _tunerd_argv(mock=False, socket=socket)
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
    elif probe_daemon(endpoint):
        print(f"run.py: tunerd already answering hello at {endpoint}; not starting another one.")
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

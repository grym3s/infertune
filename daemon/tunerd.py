"""tunerd entrypoint: argparse, asyncio main, driver selection, watchdog,
IPC server, and a clean SIGTERM shutdown that restores fan mode to auto on
any GPU the watchdog is still holding in an emergency lock.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
import tempfile

from shared.protocol import (
    METHOD_HELLO,
    decode,
    encode,
    make_request,
    resolve_endpoint,
)

from .drivers import select_driver
from .ipc_server import IpcServer
from .sibling import (
    ALLOW_SIBLING_ENV,
    allow_sibling_from_env,
    detect_sibling_daemon,
    sibling_state_path_from_env,
    sibling_unit_name_from_env,
)
from .state import DaemonState
from .watchdog import Watchdog

log = logging.getLogger("tunerd")

#: Exit code used when an existing tunerd is already answering `hello` on
#: this endpoint (docs body item 3): startup must never spawn a second
#: daemon against the same socket/pipe.
EXIT_ALREADY_RUNNING = 3

#: Exit code used when the sibling `r9700-tunerd` daemon is detected on the
#: same GPU (docs/SAFETY.md S8): two tuner daemons writing the same fan
#: curve, power cap and `power/control` silently fight, so startup is
#: refused until the sibling is stopped and disabled (or the documented
#: `TUNERD_ALLOW_SIBLING` override is set).
EXIT_SIBLING_DAEMON = 4

#: Timeout for the startup hello probe against a possibly-already-running
#: daemon, in seconds.
_STARTUP_PROBE_TIMEOUT_S = 2.0



def _platform_name() -> str:
    return "windows" if sys.platform == "win32" else "linux"


def _default_state_dir(mock: bool) -> str:
    env = os.environ.get("TUNERD_STATE_DIR")
    if env:
        return env
    if mock:
        base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
        return os.path.join(base, "tunerd")
    if _platform_name() == "windows":
        base = os.environ.get("PROGRAMDATA") or tempfile.gettempdir()
        return os.path.join(base, "tunerd")
    return "/var/lib/tunerd"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="tunerd", description="tunerD: the privileged RadeonTune GPU daemon.")
    parser.add_argument("--mock", action="store_true", help="use the dynamic mock driver instead of real hardware")
    parser.add_argument(
        "--socket",
        default=None,
        help="IPC endpoint path override (UNIX socket path on Linux, named pipe path on Windows); "
        "defaults to shared.protocol.resolve_endpoint(mock)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="logging verbosity",
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help="directory for state.json, profiles/, and other daemon-owned persistence",
    )
    parser.add_argument(
        "--hz-max",
        type=float,
        default=2.0,
        help="upper bound on the per-GPU telemetry broadcast rate, in Hz (clamped to 0.5..2.0)",
    )
    return parser.parse_args(argv)


async def _probe_existing_daemon(socket_path: str, platform_name: str, *, timeout: float = _STARTUP_PROBE_TIMEOUT_S) -> bool:
    """True if something already answers `hello` at `socket_path` (docs body
    item 3). Self-contained (no dependency on `client.ipc_client`) so a
    frozen `tunerd` bundle, which does not ship the `client` package
    (packaging/radeontune.spec), can still run this check. Any failure to
    connect/handshake (including a stale socket file with nothing
    listening) is treated as "no existing daemon", never raised. On Windows,
    startup then claims the first pipe instance before selecting a driver, so
    a missed probe or simultaneous start cannot touch hardware twice.
    """

    async def _connect():
        if platform_name == "windows":
            from shared.jsonline_transport import JsonLineStreamReader, JsonLineStreamWriter, WindowsPipeUnavailable

            from .windows_pipe import LOCAL_PIPE_PREFIX, PIPE_CLIENT_ACCESS, _PipeHandle, _load_api

            if not socket_path.startswith(LOCAL_PIPE_PREFIX):
                raise WindowsPipeUnavailable("RadeonTune IPC requires a local Windows named-pipe path")
            api = _load_api()
            _, _, win32con, win32file, _, _ = api
            handle = await asyncio.to_thread(
                win32file.CreateFile, socket_path, PIPE_CLIENT_ACCESS, 0, None, win32con.OPEN_EXISTING, 0, None
            )
            pipe = _PipeHandle(api, handle)
            return JsonLineStreamReader(pipe.read), JsonLineStreamWriter(pipe.write, pipe.close)
        return await asyncio.open_unix_connection(path=socket_path)

    try:
        reader, writer = await asyncio.wait_for(_connect(), timeout=timeout)
    except Exception:
        return False
    try:
        msg = make_request(METHOD_HELLO, {"client": "tunerd-startup-probe", "version": "0.0"}, 1)
        writer.write(encode(msg))
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=timeout)
        if not line:
            return False
        resp = decode(line)
        return "result" in resp
    except Exception:
        return False
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def amain(
    args: argparse.Namespace,
    *,
    ready_event: asyncio.Event | None = None,
    stop_event: asyncio.Event | None = None,
) -> int:
    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    # docs/SAFETY.md S8: refuse to start while the sibling r9700-tunerd daemon
    # is managing the same GPU. This runs before any hardware access (indeed
    # before DaemonState, the socket, and driver selection) so the refusal
    # path has no side effects at all.
    sibling = detect_sibling_daemon(
        state_path=sibling_state_path_from_env(),
        unit_name=sibling_unit_name_from_env(),
    )
    sibling_unit = sibling_unit_name_from_env()
    if sibling.detected:
        evidence_text = "; ".join(sibling.evidence) if sibling.evidence else "none"
        if args.mock:
            # Mock mode touches no hardware, so it must never be blocked; it
            # still reports what it detected.
            log.warning(
                "sibling daemon detected but --mock touches no hardware, so startup "
                "continues. %s Evidence: %s",
                sibling.reason,
                evidence_text,
            )
        elif allow_sibling_from_env():
            log.warning(
                "%s is set, downgrading the sibling-daemon interlock to a warning. %s "
                "Evidence: %s. Starting anyway: this daemon will fight %s for the same "
                "GPU attributes (fan curve, power cap, power/control).",
                ALLOW_SIBLING_ENV,
                sibling.reason,
                evidence_text,
                sibling_unit,
            )
        else:
            log.error(
                "refusing to start (exit %d): %s Evidence: %s",
                EXIT_SIBLING_DAEMON,
                sibling.reason,
                evidence_text,
            )
            log.error(
                "another tuner daemon (%s) is managing this GPU. Stop and disable it "
                "first, for example: 'sudo systemctl disable --now %s'. If you really "
                "intend to run both daemons, set %s=1 (or =true) to override this "
                "interlock.",
                sibling_unit,
                sibling_unit,
                ALLOW_SIBLING_ENV,
            )
            return EXIT_SIBLING_DAEMON

    platform_name = _platform_name()
    state_dir = args.state_dir or _default_state_dir(args.mock)
    state = DaemonState(state_dir)

    socket_path = args.socket or resolve_endpoint(args.mock)

    if await _probe_existing_daemon(socket_path, platform_name):
        log.error(
            "tunerd is already running and answering hello at %s; refusing to start a second daemon "
            "against the same endpoint",
            socket_path,
        )
        return EXIT_ALREADY_RUNNING

    reserved_pipe = None
    if platform_name == "windows":
        from .windows_pipe import WindowsPipeServer

        async def _starting(_reader, writer) -> None:
            # The endpoint is claimed before driver selection. Connections
            # arriving before dispatch is ready get EOF and can retry.
            writer.close()

        reserved_pipe = WindowsPipeServer(socket_path, _starting, mock=args.mock)
        await reserved_pipe.start()

    driver = None
    server = None
    watchdog = None
    gpu_ids: list[str] = []
    try:
        driver = select_driver(args.mock, platform_name, state)
        gpu_infos = driver.list_gpus()
        gpu_ids = [g.id for g in gpu_infos]

        if stop_event is None:
            stop_event = asyncio.Event()

        async def trigger_shutdown() -> None:
            stop_event.set()

        server = IpcServer(
            driver,
            state,
            socket_path,
            mock=args.mock,
            platform=platform_name,
            hz_max=args.hz_max,
            on_shutdown=trigger_shutdown,
        )
        watchdog = Watchdog(driver, state, server.notify_all, gpu_ids, telemetry_source=server)
        server.watchdog = watchdog

        loop = asyncio.get_running_loop()

        def _request_stop() -> None:
            stop_event.set()

        if hasattr(loop, "add_signal_handler"):
            for sig in (signal.SIGTERM, signal.SIGINT):
                # ProactorEventLoop on Windows does not support signal handlers.
                try:
                    loop.add_signal_handler(sig, _request_stop)
                except RuntimeError:
                    pass

        if reserved_pipe is not None:
            # Reuse the instance that proved exclusivity; IpcServer.start()
            # would try to bind a second pipe after driver initialization.
            reserved_pipe.client_connected = server._client_connected
            server._server = reserved_pipe
            reserved_pipe = None

        await watchdog.start()
        if platform_name != "windows":
            await server.start()
        if ready_event is not None:
            ready_event.set()
        log.info(
            "tunerd listening on %s (driver=%s mock=%s gpus=%s)",
            socket_path,
            driver.name,
            args.mock,
            gpu_ids,
        )

        await stop_event.wait()
        log.info("shutting down")
    finally:
        # Leave an emergency-locked GPU in fan auto even on startup failure.
        if watchdog is not None and driver is not None:
            for gpu in gpu_ids:
                if watchdog.is_locked(gpu):
                    try:
                        driver.set_fan_mode(gpu, "auto")
                        log.warning("shutdown: %s is in emergency lock; fan mode forced to auto", gpu)
                    except Exception:
                        log.exception("shutdown: failed to force fan auto for locked gpu %s", gpu)
        try:
            if watchdog is not None:
                await watchdog.stop()
        finally:
            if server is not None:
                await server.stop()
            if reserved_pipe is not None:
                await reserved_pipe.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return asyncio.run(amain(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())

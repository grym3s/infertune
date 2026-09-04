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

from shared.protocol import resolve_endpoint

from .drivers import select_driver
from .ipc_server import IpcServer
from .state import DaemonState
from .watchdog import Watchdog

log = logging.getLogger("tunerd")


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


async def amain(args: argparse.Namespace) -> None:
    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    platform_name = _platform_name()
    state_dir = args.state_dir or _default_state_dir(args.mock)
    state = DaemonState(state_dir)

    driver = select_driver(args.mock, platform_name, state)
    gpu_infos = driver.list_gpus()
    gpu_ids = [g.id for g in gpu_infos]

    socket_path = args.socket or resolve_endpoint(args.mock)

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
    watchdog = Watchdog(driver, state, server.notify_all, gpu_ids)
    server.watchdog = watchdog

    loop = asyncio.get_running_loop()

    def _request_stop() -> None:
        stop_event.set()

    if hasattr(loop, "add_signal_handler"):
        for sig in (signal.SIGTERM, signal.SIGINT):
            # Not every event loop (notably ProactorEventLoop on Windows)
            # implements add_signal_handler; default OS signal handling
            # applies there instead.
            loop.add_signal_handler(sig, _request_stop)

    await watchdog.start()
    await server.start()
    log.info(
        "tunerd listening on %s (driver=%s mock=%s gpus=%s)",
        socket_path,
        driver.name,
        args.mock,
        gpu_ids,
    )

    await stop_event.wait()
    log.info("shutting down")

    # Clean shutdown: if the watchdog is still holding any GPU in a thermal
    # emergency lock, make sure the fan is explicitly left in auto mode
    # before the daemon exits, even though the emergency handler already
    # requested this (docs/SAFETY.md S1/S4 — defense in depth on exit).
    for gpu in gpu_ids:
        if watchdog.is_locked(gpu):
            try:
                driver.set_fan_mode(gpu, "auto")
                log.warning("shutdown: %s is in emergency lock; fan mode forced to auto", gpu)
            except Exception:
                log.exception("shutdown: failed to force fan auto for locked gpu %s", gpu)

    await watchdog.stop()
    await server.stop()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        asyncio.run(amain(args))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Optional unprivileged workload controller for a systemd user session.

The GUI and this process use the same advisory lock. The file is deliberately
left in place: removing a locked inode would let another process lock a new
inode at the same path and become a second owner.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from client.appdetect import match_rule
from client.controller_config import (
    CONTROLLER_CONFIG_VERSION,
    ControllerConfig,
    migrate_controller_config,
    save_controller_config,
)
from client.controller_runtime import (
    ApplicationEvidence,
    ControllerRuntime,
    DaemonApplier,
    confirmed_profile_from_daemon,
    select_provider,
)
from client.ipc_client import AsyncIpcClient
from client.mode_controller import ModeController, WorkloadEvidence
from shared.profiles import WORKLOAD_GAMING, WORKLOAD_INFERENCE
from shared.protocol import resolve_endpoint

if os.name == "nt":
    import msvcrt
else:
    import fcntl

log = logging.getLogger("client.controller_service")
IPC_RESPONSE_TIMEOUT_S = 8.0


class ControllerAlreadyRunning(RuntimeError):
    """Another process holds the controller's apply authority."""


class ControllerReadbackUnavailable(RuntimeError):
    """The next owner cannot safely infer the daemon's confirmed state."""


def default_lease_path() -> Path:
    """One lock path shared by the GUI and user service."""
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "RadeonTune" / "controller.lock"
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    fallback_runtime = Path(f"/run/user/{os.getuid()}")
    base = (
        Path(runtime)
        if runtime
        else fallback_runtime if fallback_runtime.is_dir() else Path.home() / ".cache"
    )
    return base / "radeontune" / "controller.lock"


def default_config_path() -> Path:
    config = os.environ.get("XDG_CONFIG_HOME")
    base = Path(config) if config else Path.home() / ".config"
    return base / "radeontune" / "controller.json"


class ControllerLease:
    """Process-scoped exclusive flock; PID text is diagnostic, not authority."""

    def __init__(self, path: Path, fd: int) -> None:
        self.path = path
        self._fd: int | None = fd

    @property
    def acquired(self) -> bool:
        return self._fd is not None

    @classmethod
    def acquire(cls, path: str | Path) -> "ControllerLease":
        path = Path(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0)
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(path, flags, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and info.st_uid != os.getuid()):
                raise PermissionError(f"unsafe controller lease file: {path}")
            try:
                if os.name == "nt":
                    if info.st_size == 0:
                        os.write(fd, b" ")
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise ControllerAlreadyRunning(f"controller lease held: {path}") from exc
            payload = json.dumps({"pid": os.getpid()}).encode("utf-8")
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, payload)
            os.ftruncate(fd, len(payload))
            return cls(path, fd)
        except BaseException:
            os.close(fd)
            raise

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def __enter__(self) -> "ControllerLease":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def evidence_from_application(
    application: ApplicationEvidence, observed_at: float
) -> WorkloadEvidence:
    """Accept recognized window or process evidence as a workload signal.

    Unknown evidence cannot establish that a GPU is idle, so it must never
    trigger an automatic Stock apply. Multiple process classes stay visible
    to the state machine as a conflict.
    """
    rule = match_rule(application.app) if application.source == "window" else None
    workloads = set(application.workloads)
    if rule is not None:
        workloads.add(rule.workload)
    return WorkloadEvidence(
        inference_active=WORKLOAD_INFERENCE in workloads,
        gaming_active=WORKLOAD_GAMING in workloads,
        complete=bool(workloads),
        observed_at=observed_at,
        raw={"application": application.to_dict()},
    )


class _RequestClient:
    """A short-lived IPC connection per transaction, closed on every path."""

    def __init__(self, endpoint: str, stop_event: threading.Event | None = None) -> None:
        self.endpoint = endpoint
        self.stop_event = stop_event or threading.Event()

    async def _until_stop(self, operation):
        """Cancel discovery work when TERM arrives, before any apply begins."""
        if self.stop_event.is_set():
            operation.close()
            raise InterruptedError("controller stopping")
        request = asyncio.create_task(operation)

        async def stopped() -> None:
            while not self.stop_event.is_set():
                await asyncio.sleep(0.02)

        watcher = asyncio.create_task(stopped())
        try:
            done, _pending = await asyncio.wait(
                (request, watcher), return_when=asyncio.FIRST_COMPLETED
            )
            if watcher in done and request not in done:
                request.cancel()
                try:
                    await request
                except asyncio.CancelledError:
                    pass
                raise InterruptedError("controller stopping")
            return await request
        finally:
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass

    async def request(self, method: str, params: dict | None = None):
        client = AsyncIpcClient(self.endpoint)
        try:
            await self._until_stop(asyncio.wait_for(client.connect(timeout=2.0), 2.0))
            if self.stop_event.is_set():
                raise InterruptedError("controller stopping")
            operation = asyncio.wait_for(client.request(method, params), IPC_RESPONSE_TIMEOUT_S)
            # Once apply_profile is sent, keep the lease until its receipt or
            # bounded timeout. Cancelling only the local await would leave an
            # unknown daemon mutation racing the next owner.
            result = (
                await operation if method == "apply_profile"
                else await self._until_stop(operation)
            )
            if method == "list_gpus" and len(result) != 1:
                raise RuntimeError("background controller requires --gpu when GPU count is not one")
            return result
        finally:
            try:
                await asyncio.wait_for(client.close(), 2.0)
            except TimeoutError:
                log.warning("timed out closing controller IPC")


def run_service(
    runtime: ControllerRuntime | Callable[[], ControllerRuntime],
    stop_event: threading.Event,
    *,
    lease_path: str | Path | None = None,
    evidence_source: Callable[[], WorkloadEvidence] | None = None,
    poll_interval: float = 5.0,
    after_poll: Callable[[ControllerRuntime], None] | None = None,
) -> None:
    """Hold the lease throughout polling and release it after runtime stop."""
    if poll_interval <= 0:
        raise ValueError("poll_interval must be positive")
    source = evidence_source or (
        lambda: WorkloadEvidence(complete=False, observed_at=time.monotonic())
    )
    with ControllerLease.acquire(lease_path or default_lease_path()):
        active_runtime = runtime() if callable(runtime) else runtime
        try:
            active_runtime.start()
            while not stop_event.is_set():
                evidence = source()
                if stop_event.is_set():
                    break
                active_runtime.poll_once_sync(evidence, env=os.environ)
                if after_poll is not None:
                    after_poll(active_runtime)
                stop_event.wait(poll_interval)
        finally:
            active_runtime.stop()


def _resolve_gpu(ipc: _RequestClient, gpu: str | None) -> str | None:
    if gpu:
        return gpu
    try:
        gpus = asyncio.run(ipc.request("list_gpus", {}))
        return gpus[0]["id"]
    except InterruptedError:
        raise
    except Exception as exc:  # noqa: BLE001 - disconnected daemon is unconfirmed
        raise ControllerReadbackUnavailable(f"controller GPU read-back unavailable: {exc}") from exc


def _read_live_profile(ipc: _RequestClient, gpu: str | None) -> str | None:
    """Use daemon read-back as the only confirmed state at handoff."""
    if gpu is None:
        raise ControllerReadbackUnavailable("controller GPU read-back unavailable")
    try:
        profile = asyncio.run(confirmed_profile_from_daemon(ipc.request, gpu))
        if profile is None:
            raise ControllerReadbackUnavailable(f"controller profile read-back unconfirmed for {gpu}")
        return profile
    except InterruptedError:
        raise
    except ControllerReadbackUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - disconnected daemon is unconfirmed
        raise ControllerReadbackUnavailable(f"controller profile read-back unavailable for {gpu}: {exc}") from exc


def _prepare_runtime(
    config_path: Path, ipc: _RequestClient, gpu: str | None
) -> tuple[ControllerRuntime, ControllerConfig, str | None]:
    """Load shared state after taking the lease, then reconcile live state."""
    config = (
        migrate_controller_config(config_path)
        if config_path.exists()
        else ControllerConfig(schema_version=CONTROLLER_CONFIG_VERSION)
    )
    selected_gpu = _resolve_gpu(ipc, gpu)
    applier = DaemonApplier(
        ipc, gpu_supplier=(lambda: selected_gpu) if selected_gpu else None
    )
    controller = ModeController(config=config, applier=applier)
    stored = (
        config.controller_state
        if selected_gpu is not None and config.controller_state.get("gpu") == selected_gpu
        else {}
    )
    controller.restore_state(
        stored, confirmed_profile=_read_live_profile(ipc, selected_gpu)
    )
    return ControllerRuntime(applier=applier, controller=controller), config, selected_gpu


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="radeontune-controller")
    parser.add_argument("--mock", action="store_true", help="connect to the user mock daemon")
    parser.add_argument("--socket", help="daemon IPC endpoint override")
    parser.add_argument("--gpu", help="GPU id to control (required when multiple GPUs are present)")
    parser.add_argument("--interval", type=float, default=5.0, help="poll interval in seconds")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)

    stop_event = threading.Event()
    ipc = _RequestClient(args.socket or resolve_endpoint(args.mock), stop_event)
    provider = select_provider(os.environ)
    config_path = default_config_path()
    active_config: ControllerConfig | None = None
    active_gpu: str | None = None

    def stop(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    def observation() -> WorkloadEvidence:
        return evidence_from_application(provider.gather(), time.monotonic())

    def prepare() -> ControllerRuntime:
        nonlocal active_config, active_gpu
        runtime, active_config, active_gpu = _prepare_runtime(config_path, ipc, args.gpu)
        return runtime

    def persist(runtime: ControllerRuntime) -> None:
        if active_config is not None:
            state = runtime.controller.export_state()
            state["gpu"] = active_gpu
            active_config.controller_state = state
            save_controller_config(active_config, config_path)

    try:
        run_service(
            prepare, stop_event, evidence_source=observation,
            poll_interval=args.interval, after_poll=persist,
        )
    except ControllerAlreadyRunning:
        log.info("controller lease held; waiting for the current owner to exit")
        return 75  # EX_TEMPFAIL: Restart=on-failure retries after a GUI handoff.
    except ControllerReadbackUnavailable as exc:
        log.warning("controller waiting for confirmed daemon state: %s", exc)
        return 75
    except InterruptedError:
        if not stop_event.is_set():
            raise
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())

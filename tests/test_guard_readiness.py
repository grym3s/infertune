"""Synchronous eviction-guard readiness at tunerd startup (docs/SAFETY.md S7/S8).

A daemon swap is only safe when the replacement has established its own hold
*before* the old daemon releases its. "The process is active" and "the socket
exists" are both false friends here: a daemon can be up and serving while its
guard has not looked at the card yet, and the handover path in
`packaging/install-linux.sh` must never retire the legacy daemon on that
basis.

These tests pin the readiness contract:

  - `Watchdog.start()` performs one *synchronous* initial guard evaluation per
    GPU before it returns, so a hold the guard needs is engaged before
    anything else runs;
  - `guard_status()` carries `ready` plus a per-GPU
    evaluated/holding/reason tuple, and an unrun guard reports
    `ready: false` rather than a fabricated "fine";
  - exactly one explicit `eviction guard ready` line carrying
    evaluated/holding/reason data is logged at startup (process log and
    daemon notification);
  - a failed initial evaluation reports `ready: false` with its reason and
    leaves the watchdog running (the guard is advisory for the daemon, and
    load-bearing for the installer);
  - `daemon/readiness.py` (the probe the installer runs) exits 0 only when
    that contract is actually satisfied, and fails closed otherwise.

Everything runs against the synthetic sysfs tree, a `--mock` daemon, or an
in-process server: no real GPU, no service, no root, no writes to any real
/sys or /proc path.
"""

from __future__ import annotations

import asyncio
import pathlib
import subprocess
import sys
import time

import pytest

from daemon.config import DaemonConfig
from daemon.drivers.base import VramInUseMeasurement
from daemon.drivers.linux_sysfs import LinuxSysfsDriver
from daemon.drivers.mock_driver import MockDriver
from daemon.ipc_server import IpcServer
from daemon.state import DaemonState
from daemon.watchdog import Watchdog
from shared.protocol import NOTIFY_DAEMON_LOG
from tests.fake_sysfs import DISCRETE_PCI_ID, build_fake_sysfs

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

#: 30 GiB in use on a 32 GiB GTT card: above the default 0.90 engage margin.
_HIGH_VRAM_BYTES = 30 * 1024**3


#: A stand-in for a real PM-safe measurement (the shape
#: `BaseDriver.measure_vram_in_use` returns).
_MEASUREMENT_REASON = "procfs fdinfo aggregation"


class _Notifier:
    """Captures every notification the watchdog emits."""

    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    async def __call__(self, method: str, params: dict) -> None:
        self.events.append((method, params))

    def messages(self) -> list[str]:
        return [p.get("message", "") for m, p in self.events if m == NOTIFY_DAEMON_LOG]


def _watchdog(driver, tmp_path, notifier, gpu_ids, *, guard_enabled: bool = True) -> Watchdog:
    """A watchdog whose poll interval is an hour, so nothing it reports can
    have come from a poll tick (only from `start()` itself)."""
    return Watchdog(
        driver,
        DaemonState(str(tmp_path / "state")),
        notifier,
        gpu_ids,
        poll_interval_s=3600.0,
        telemetry_source=None,
        guard_config=DaemonConfig(evict_guard=guard_enabled),
    )


def _control_path(sysfs_root, gpu: str = DISCRETE_PCI_ID) -> pathlib.Path:
    return sysfs_root / "bus" / "pci" / "devices" / gpu / "power" / "control"


def _ready_messages(notifier: _Notifier) -> list[str]:
    return [message for message in notifier.messages() if "eviction guard ready" in message]


# ---------------------------------------------------------------------------
# A synchronous initial evaluation, and the readiness it publishes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_evaluates_the_guard_synchronously_and_engages_the_hold(tmp_path):
    """With VRAM at 30 GiB of a 32 GiB GTT (above the engage margin) the hold
    must already be on the card when `start()` returns, not after the first
    poll tick."""
    sysfs_root = build_fake_sysfs(tmp_path)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    gpu = DISCRETE_PCI_ID
    driver.list_gpus()
    real_measure = driver.measure_vram_in_use
    driver.measure_vram_in_use = lambda gpu_id: VramInUseMeasurement(  # type: ignore[method-assign]
        bytes=_HIGH_VRAM_BYTES, reason=_MEASUREMENT_REASON
    )
    control = _control_path(sysfs_root)
    assert control.read_text().strip() == "auto"

    notifier = _Notifier()
    watchdog = _watchdog(driver, tmp_path, notifier, [gpu])
    # The guard reads total GTT from the card's `mem_info_gtt_total` (cached
    # once per device). Pin the value the card reports so the threshold this
    # test is about is explicit.
    driver.read_gtt_total_bytes = lambda gpu_id: 32 * 1024**3  # type: ignore[method-assign]
    await watchdog.start()
    try:
        assert control.read_text().strip() == "on", (
            "the guard must have engaged the hold inside start(); the poll interval is an hour"
        )
        status = watchdog.guard_status()
        assert status["ready"] is True
        gpu_status = status["gpus"][gpu]
        assert gpu_status["evaluated"] is True
        assert gpu_status["holding"] is True
        assert gpu_status["reason"], "the readiness report must carry a reason"
    finally:
        await watchdog.stop()
        driver.measure_vram_in_use = real_measure  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_start_logs_exactly_one_guard_ready_line_with_the_data(tmp_path):
    """One explicit guard-ready log per GPU, carrying evaluated/holding/reason,
    so an operator (and the daemon's own journal) can tell the guard was
    actually evaluated."""
    sysfs_root = build_fake_sysfs(tmp_path)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    gpu = DISCRETE_PCI_ID
    driver.list_gpus()
    driver.measure_vram_in_use = lambda gpu_id: VramInUseMeasurement(  # type: ignore[method-assign]
        bytes=0, reason=_MEASUREMENT_REASON
    )

    notifier = _Notifier()
    watchdog = _watchdog(driver, tmp_path, notifier, [gpu])
    await watchdog.start()
    try:
        ready = _ready_messages(notifier)
        assert len(ready) == 1, ready
        line = ready[0]
        for field in ("evaluated=", "holding=", "reason="):
            assert field in line, line
        assert "evaluated=True" in line, line
        assert "holding=False" in line, line
    finally:
        await watchdog.stop()


@pytest.mark.asyncio
async def test_guard_status_is_not_ready_before_start_evaluated_anything(tmp_path):
    """The pre-start state is honestly not ready: a running server is not a
    ready guard."""
    driver = MockDriver()
    notifier = _Notifier()
    gpu_ids = [g.id for g in driver.list_gpus()]
    watchdog = _watchdog(driver, tmp_path, notifier, gpu_ids)
    status = watchdog.guard_status()
    assert status["ready"] is False
    assert status["ready_reason"], "a not-ready guard must say why"
    assert _ready_messages(notifier) == []


@pytest.mark.asyncio
async def test_no_gpu_readiness_log_uses_the_same_not_ready_predicate_as_status(tmp_path):
    """A no-GPU startup is fail-closed, so its announcement cannot call it ready."""
    notifier = _Notifier()
    watchdog = _watchdog(MockDriver(), tmp_path, notifier, [])
    await watchdog.start()
    try:
        status = watchdog.guard_status()
        assert status["ready"] is False
        assert "no GPUs" in status["ready_reason"]
        assert any("not ready" in message and status["ready_reason"] in message for message in notifier.messages())
        assert _ready_messages(notifier) == []
    finally:
        await watchdog.stop()


@pytest.mark.asyncio
async def test_missing_gtt_readiness_log_uses_the_same_not_ready_predicate_as_status(tmp_path):
    driver = MockDriver()
    gpu = driver.list_gpus()[0].id
    driver.read_gtt_total_bytes = lambda _: None  # type: ignore[method-assign]
    notifier = _Notifier()
    watchdog = _watchdog(driver, tmp_path, notifier, [gpu])
    await watchdog.start()
    try:
        status = watchdog.guard_status()
        assert status["ready"] is False
        assert any("not ready" in message and status["ready_reason"] in message for message in notifier.messages())
        assert _ready_messages(notifier) == []
    finally:
        await watchdog.stop()


@pytest.mark.asyncio
async def test_a_disabled_guard_is_ready_with_an_honest_reason(tmp_path):
    """A guard disabled by configuration is a deliberate state, not an
    unknown: it reports ready with that reason and never touches the card."""
    sysfs_root = build_fake_sysfs(tmp_path)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    gpu = DISCRETE_PCI_ID
    driver.list_gpus()
    driver.measure_vram_in_use = lambda gpu_id: VramInUseMeasurement(  # type: ignore[method-assign]
        bytes=_HIGH_VRAM_BYTES, reason=_MEASUREMENT_REASON
    )
    control = _control_path(sysfs_root)

    notifier = _Notifier()
    watchdog = _watchdog(driver, tmp_path, notifier, [gpu], guard_enabled=False)
    await watchdog.start()
    try:
        status = watchdog.guard_status()
        assert status["ready"] is True
        assert "disabled" in status["ready_reason"]
        assert control.read_text().strip() == "auto", "a disabled guard must not write power/control"
    finally:
        await watchdog.stop()


@pytest.mark.asyncio
async def test_a_failed_initial_evaluation_is_reported_not_ready_and_the_loop_survives(tmp_path):
    """A driver read failure during the initial evaluation must not be
    swallowed into a "ready" report: it is published as not-ready with its
    reason, and the watchdog task keeps running so the next tick can try
    again."""
    sysfs_root = build_fake_sysfs(tmp_path)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    gpu = DISCRETE_PCI_ID
    driver.list_gpus()

    def boom(gpu_id: str):
        raise RuntimeError("fdinfo aggregation exploded")

    driver.measure_vram_in_use = boom  # type: ignore[method-assign]

    notifier = _Notifier()
    watchdog = _watchdog(driver, tmp_path, notifier, [gpu])
    await watchdog.start()
    try:
        status = watchdog.guard_status()
        assert status["ready"] is False
        assert status["ready_reason"], "a failed evaluation must say why"
        assert gpu in status["ready_reason"] or gpu in str(status["gpus"]), status
        assert watchdog._task is not None and not watchdog._task.done()
    finally:
        await watchdog.stop()


@pytest.mark.asyncio
async def test_unknown_initial_coverage_is_not_ready_then_recovers(tmp_path):
    """Readiness is fail-closed for an unknown VRAM value, but a later
    complete guard pass recomputes it without a daemon restart."""
    driver = MockDriver()
    notifier = _Notifier()
    gpu = driver.list_gpus()[0].id
    watchdog = _watchdog(driver, tmp_path, notifier, [gpu])
    driver.measure_vram_in_use = lambda _: VramInUseMeasurement(None, "fdinfo unavailable")  # type: ignore[method-assign]
    driver.read_vram_in_use_confirm_bytes = lambda _: None  # type: ignore[method-assign]
    await watchdog.start()
    try:
        assert watchdog.guard_status()["ready"] is False
        driver.measure_vram_in_use = lambda _: VramInUseMeasurement(0, "complete", complete=True)  # type: ignore[method-assign]
        await watchdog._check_evict_guard(gpu)
        assert watchdog.guard_status()["ready"] is True
    finally:
        await watchdog.stop()


# ---------------------------------------------------------------------------
# The probe the installer runs
# ---------------------------------------------------------------------------


def _run_probe(socket_path: pathlib.Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "daemon.readiness", "--socket", str(socket_path)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _wait_for(predicate, timeout: float = 30.0, proc: subprocess.Popen | None = None) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        if proc is not None and proc.poll() is not None:
            raise AssertionError(f"process exited early with {proc.returncode}")
        time.sleep(0.05)
    raise AssertionError("timed out waiting for the condition")


def test_readiness_probe_exits_zero_against_a_ready_daemon(tmp_path):
    """End-to-end: the installer's default probe against a real tunerd
    reports success only because the guard readiness contract is met."""
    socket_path = tmp_path / "tunerd.sock"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "daemon.tunerd",
            "--mock",
            "--socket",
            str(socket_path),
            "--state-dir",
            str(tmp_path / "state"),
            "--log-level",
            "INFO",
        ],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        _wait_for(socket_path.exists, proc=proc)
        result = _run_probe(socket_path)
        assert result.returncode == 0, (result.stdout, result.stderr)
        assert "ready" in result.stdout.lower(), result.stdout
    finally:
        proc.terminate()
        try:
            proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()


@pytest.mark.asyncio
async def test_readiness_probe_fails_when_the_guard_never_evaluated(tmp_path):
    """A live, serving daemon whose watchdog has not performed the initial
    evaluation is *not* ready: the probe must fail closed, not print a
    traceback and not succeed."""
    driver = MockDriver()
    state = DaemonState(str(tmp_path / "state"))
    gpu_ids = [g.id for g in driver.list_gpus()]
    socket_path = tmp_path / "tunerd.sock"
    server = IpcServer(driver, state, str(socket_path), mock=True, platform="linux", hz_max=2.0)
    watchdog = _watchdog(driver, tmp_path, _Notifier(), gpu_ids)
    server.watchdog = watchdog  # deliberately never started
    await server.start()
    try:
        # Run the probe off the event loop: the daemon under test serves on
        # this same loop, so a blocking call here would starve it.
        result = await asyncio.to_thread(_run_probe, socket_path)
        combined = result.stdout + result.stderr
        assert "no module named" not in combined.lower(), combined
        assert result.returncode == 1, (result.returncode, combined)
    finally:
        await server.stop()


def test_readiness_probe_fails_closed_when_nothing_answers(tmp_path):
    """No daemon on the endpoint: a failure (distinct exit code), never a
    success by omission."""
    result = _run_probe(tmp_path / "nothing-here.sock")
    combined = result.stdout + result.stderr
    assert "no module named" not in combined.lower(), combined
    assert result.returncode != 0, combined

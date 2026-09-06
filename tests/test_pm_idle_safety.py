"""W12 PM-safety tests: no sensor reads without a telemetry subscriber,
adaptive idle back-off with a subscriber, rate-limited watchdog sensor
reads, `tunerd` refusing to spawn a second daemon, and `run.py` never
escalating on an EACCES/permission-denied connect (docs/BUILDER-RULES.md,
docs/SAFETY.md S2/S4).
"""

from __future__ import annotations

import asyncio
import os

import pytest

import run as run_module
from daemon.drivers.mock_driver import MockDriver
from daemon.ipc_server import IDLE_BUSY_THRESHOLD_PCT, IDLE_SENSOR_INTERVAL_S, IpcServer
from daemon.state import DaemonState
from daemon.tunerd import EXIT_ALREADY_RUNNING, amain, parse_args
from daemon.watchdog import NO_SUBSCRIBER_SENSOR_INTERVAL_S, Watchdog
from tests.fake_sysfs import AccessTrackingPath, DISCRETE_PCI_ID, build_fake_sysfs
from daemon.drivers.linux_sysfs import LinuxSysfsDriver


class _FakeClock:
    def __init__(self, start: float = 0.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class _Notifier:
    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    async def __call__(self, method: str, params: dict) -> None:
        self.events.append((method, params))


# ---------------------------------------------------------------------------
# Item 1: no-subscriber watchdog only reads the 4 PM-safe files, at most
# every NO_SUBSCRIBER_SENSOR_INTERVAL_S, and only while already active.
# ---------------------------------------------------------------------------

_PM_SAFE_RELATIVE = {
    f"bus/pci/devices/{DISCRETE_PCI_ID}/power/runtime_status",
    f"bus/pci/devices/{DISCRETE_PCI_ID}/power_state",
    f"bus/pci/devices/{DISCRETE_PCI_ID}/power/control",
    f"bus/pci/devices/{DISCRETE_PCI_ID}/power/runtime_suspended_time",
}


@pytest.mark.asyncio
async def test_no_subscriber_watchdog_touches_only_pm_safe_files(tmp_path):
    """No-subscriber watchdog is allowed one rate-limited sensor read every
    NO_SUBSCRIBER_SENSOR_INTERVAL_S while the card is active (docs body
    item 1: "reads sensors at most every 30 s and only if runtime_status
    is already active") -- it must not read sensors on every poll tick.
    """
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()  # initial discovery, outside the tracked window

    clock = _FakeClock()
    state = DaemonState(str(tmp_path / "state"))
    notifier = _Notifier()
    watchdog = Watchdog(
        driver, state, notifier, [DISCRETE_PCI_ID], poll_interval_s=0.01, time_fn=clock, telemetry_source=None
    )

    log: list = []
    AccessTrackingPath.install(log, sysfs_root)
    try:
        handle = driver._handles[DISCRETE_PCI_ID]
        handle.device_dir = AccessTrackingPath(str(handle.device_dir))
        if handle.hwmon_dir is not None:
            handle.hwmon_dir = AccessTrackingPath(str(handle.hwmon_dir))

        # 5 rapid checks, clock barely advancing: only the very first one
        # may perform a real sensor read (docs body item 1's 30 s floor);
        # the rest must be no-ops (return None from
        # `_get_telemetry_for_check`, per the interval not having elapsed).
        for i in range(5):
            await watchdog._check_gpu(DISCRETE_PCI_ID)
            clock.advance(0.5)
    finally:
        AccessTrackingPath.uninstall()

    reads = [path for kind, path in log if kind == "read"]
    # Exactly one full sensor probe worth of reads, not five.
    sensor_reads = [p for p in reads if p not in _PM_SAFE_RELATIVE]
    assert sensor_reads, "expected the single allowed rate-limited sensor read to happen"
    # Every non-PM-safe file touched belongs to one read pass: touching
    # `gpu_busy_percent` (part of read_telemetry) should occur exactly once.
    busy_touches = [p for p in reads if p.endswith("gpu_busy_percent")]
    assert len(busy_touches) == 1, f"expected exactly one rate-limited sensor read, got {len(busy_touches)}"


@pytest.mark.asyncio
async def test_no_subscriber_watchdog_never_wakes_a_suspended_card(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()  # initial discovery, outside the tracked window

    clock = _FakeClock()
    state = DaemonState(str(tmp_path / "state"))
    notifier = _Notifier()
    watchdog = Watchdog(
        driver, state, notifier, [DISCRETE_PCI_ID], poll_interval_s=0.01, time_fn=clock, telemetry_source=None
    )

    log: list = []
    AccessTrackingPath.install(log, sysfs_root)
    try:
        handle = driver._handles[DISCRETE_PCI_ID]
        handle.device_dir = AccessTrackingPath(str(handle.device_dir))
        if handle.hwmon_dir is not None:
            handle.hwmon_dir = AccessTrackingPath(str(handle.hwmon_dir))

        for _ in range(5):
            await watchdog._check_gpu(DISCRETE_PCI_ID)
    finally:
        AccessTrackingPath.uninstall()

    touched = {path for kind, path in log if kind == "read"}
    assert touched <= _PM_SAFE_RELATIVE
    # A card seen suspended must never get a hwmon/pp_* read out of the
    # watchdog: is_awake() (PM-safe only) reported False every check, so
    # `_get_telemetry_for_check` must have returned None every time.
    non_pm_reads = touched - _PM_SAFE_RELATIVE
    assert not non_pm_reads


@pytest.mark.asyncio
async def test_no_subscriber_watchdog_rate_limits_sensor_reads():
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=1)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)  # keep the card awake throughout

    read_calls: list[float] = []
    original_read = driver.read_telemetry

    def _counting_read(g):
        read_calls.append(clock.t)
        return original_read(g)

    driver.read_telemetry = _counting_read  # type: ignore[assignment]

    state = DaemonState("/tmp/nonexistent-unused")
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        state = DaemonState(d)
        notifier = _Notifier()
        watchdog = Watchdog(
            driver, state, notifier, [gpu], poll_interval_s=0.005, time_fn=clock, telemetry_source=None
        )
        await watchdog.start()
        try:
            for _ in range(30):
                clock.advance(1.0)
                await asyncio.sleep(0.006)
        finally:
            await watchdog.stop()

    # ~30 s elapsed at poll_interval_s=0.005 with a 30 s no-subscriber
    # sensor floor: at most 2 reads should have happened (one at start,
    # maybe one more near the 30 s mark), never one per poll tick.
    assert len(read_calls) <= 2, f"expected rate-limited reads, got {len(read_calls)}: {read_calls}"


# ---------------------------------------------------------------------------
# Item 2: subscribed adaptive cadence -- idle backs off sensor reads to
# >= IDLE_SENSOR_INTERVAL_S while still notifying subscribers at their
# requested rate (stale samples carry stale_s > 0).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subscribed_idle_backs_off_sensor_reads_but_keeps_notifying(tmp_path):
    socket_path = str(tmp_path / "tunerd.sock")
    clock_holder = {"t": 0.0}
    driver = MockDriver(num_gpus=1, now_fn=lambda: clock_holder["t"], seed=2)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 1.0)  # well below IDLE_BUSY_THRESHOLD_PCT

    read_calls: list[float] = []
    original_read = driver.read_telemetry

    def _counting_read(g):
        read_calls.append(clock_holder["t"])
        return original_read(g)

    driver.read_telemetry = _counting_read  # type: ignore[assignment]

    state = DaemonState(str(tmp_path / "state"))
    server = IpcServer(driver, state, socket_path, mock=True, platform="linux", hz_max=2.0)
    await server.start()
    try:
        reader, writer = await asyncio.open_unix_connection(path=socket_path)
        import json as _json

        async def _call(method, params=None, id_=1):
            msg = {"jsonrpc": "2.0", "method": method, "params": params or {}, "id": id_}
            writer.write((_json.dumps(msg) + "\n").encode())
            await writer.drain()
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=5.0)
                resp = _json.loads(line)
                if resp.get("id") == id_:
                    return resp
                continue

        await _call("hello", {"client": "pytest", "version": "0"})
        sub = await _call("subscribe", {"gpu": gpu, "hz": 2.0}, id_=2)
        assert sub["result"] == {"subscribed": True}

        notifications: list[dict] = []

        async def _drain_notifications(n: int, timeout: float = 5.0):
            while len(notifications) < n:
                line = await asyncio.wait_for(reader.readline(), timeout=timeout)
                msg = _json.loads(line)
                if "id" not in msg and msg.get("method") == "telemetry":
                    notifications.append(msg["params"])

        # Advance wall time in chunks, letting the loop's asyncio.sleep(1/hz)
        # ticks pass (real sleeps, since the telemetry loop uses real
        # asyncio.sleep independent of the injected clock); collect several
        # notifications while keeping the model's now() far in the "idle
        # longer than IDLE_SENSOR_INTERVAL_S" regime by jumping the clock.
        for i in range(6):
            clock_holder["t"] += IDLE_SENSOR_INTERVAL_S + 1.0
            await _drain_notifications(i + 1, timeout=5.0)

        writer.close()
    finally:
        await server.stop()

    assert len(notifications) >= 6, "subscriber must keep getting notified at the subscribed cadence while idle"
    # Far fewer real sensor reads than notifications: cadence held, reads backed off.
    assert len(read_calls) < len(notifications)
    # At least one notification must be a repeated (stale) sample.
    assert any(n.get("stale_s", 0.0) > 0.0 for n in notifications)


@pytest.mark.asyncio
async def test_subscribed_busy_gpu_reads_every_tick(tmp_path):
    socket_path = str(tmp_path / "tunerd.sock")
    driver = MockDriver(num_gpus=1, seed=3)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 80.0)  # well above IDLE_BUSY_THRESHOLD_PCT

    read_calls: list[int] = []
    original_read = driver.read_telemetry

    def _counting_read(g):
        read_calls.append(1)
        return original_read(g)

    driver.read_telemetry = _counting_read  # type: ignore[assignment]

    state = DaemonState(str(tmp_path / "state"))
    server = IpcServer(driver, state, socket_path, mock=True, platform="linux", hz_max=2.0)
    await server.start()
    try:
        import json as _json

        reader, writer = await asyncio.open_unix_connection(path=socket_path)

        async def _call(method, params=None, id_=1):
            msg = {"jsonrpc": "2.0", "method": method, "params": params or {}, "id": id_}
            writer.write((_json.dumps(msg) + "\n").encode())
            await writer.drain()
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=5.0)
                resp = _json.loads(line)
                if resp.get("id") == id_:
                    return resp

        await _call("hello", {"client": "pytest", "version": "0"})
        await _call("subscribe", {"gpu": gpu, "hz": 2.0}, id_=2)

        notifications: list[dict] = []
        while len(notifications) < 4:
            line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            msg = _json.loads(line)
            if "id" not in msg and msg.get("method") == "telemetry":
                notifications.append(msg["params"])
        writer.close()
    finally:
        await server.stop()

    # Every notification for a busy GPU is a fresh read (stale_s == 0.0).
    assert all(n.get("stale_s", 0.0) == 0.0 for n in notifications)
    assert len(read_calls) >= len(notifications)


# ---------------------------------------------------------------------------
# Item 3: a second tunerd against the same endpoint must exit 3, not start.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_second_daemon_exits_with_code_3(tmp_path):
    socket_path = str(tmp_path / "tunerd.sock")
    state_dir = str(tmp_path / "state")

    args = parse_args(["--mock", "--socket", socket_path, "--state-dir", state_dir])

    first_task = asyncio.create_task(amain(args))
    try:
        # Wait for the first daemon to actually be listening.
        for _ in range(100):
            if os.path.exists(socket_path):
                try:
                    r, w = await asyncio.open_unix_connection(path=socket_path)
                    w.close()
                    break
                except OSError:
                    pass
            await asyncio.sleep(0.05)
        else:
            pytest.fail("first tunerd never started listening")

        second_args = parse_args(
            ["--mock", "--socket", socket_path, "--state-dir", str(tmp_path / "state2")]
        )
        exit_code = await amain(second_args)
        assert exit_code == EXIT_ALREADY_RUNNING == 3
    finally:
        first_task.cancel()
        try:
            await first_task
        except (asyncio.CancelledError, Exception):
            pass


# ---------------------------------------------------------------------------
# Item 4: run.py / client must never escalate on EACCES; offer --mock only.
# ---------------------------------------------------------------------------


def test_run_py_permission_denied_detected_from_reason_string():
    assert run_module._looks_like_permission_denied("[Errno 13] Permission denied")
    assert run_module._looks_like_permission_denied("PermissionError: permission denied")
    assert not run_module._looks_like_permission_denied("Connection refused")
    assert not run_module._looks_like_permission_denied("No such file or directory")


@pytest.mark.asyncio
async def test_probe_daemon_status_permission_denied_never_reports_not_running(monkeypatch):
    from client.ipc_client import AsyncIpcClient

    async def _boom_connect(self, timeout=None):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(AsyncIpcClient, "connect", _boom_connect)
    status = await run_module._probe_daemon_status("/tmp/does-not-matter.sock")
    assert status == run_module.DAEMON_STATUS_PERMISSION_DENIED


def test_main_falls_back_to_mock_on_permission_denied(monkeypatch, tmp_path):
    calls = {"spawn_daemon": 0}

    def _fail_spawn(*args, **kwargs):
        calls["spawn_daemon"] += 1
        return None, True, "should not have been called"

    monkeypatch.setattr(run_module, "probe_daemon_status", lambda endpoint: run_module.DAEMON_STATUS_PERMISSION_DENIED)
    monkeypatch.setattr(run_module, "spawn_daemon", _fail_spawn)
    monkeypatch.setattr(run_module, "wait_for_daemon", lambda endpoint, **kw: True)

    captured_argv = {}

    def _fake_gui_main(argv):
        captured_argv["argv"] = argv
        return 0

    import types
    fake_app_module = types.SimpleNamespace(main=_fake_gui_main)
    monkeypatch.setitem(__import__("sys").modules, "client.app", fake_app_module)

    code = run_module.main(["--socket", str(tmp_path / "tunerd.sock")])
    assert code == 0
    assert calls["spawn_daemon"] == 0, "must never escalate/spawn a daemon on EACCES"
    assert "--mock" in captured_argv["argv"]

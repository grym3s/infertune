"""W12 PM-safety tests: no sensor reads without a telemetry subscriber,
adaptive idle back-off with a subscriber, rate-limited watchdog sensor
reads, `tunerd` refusing to spawn a second daemon, and `run.py` never
escalating on an EACCES/permission-denied connect (docs/BUILDER-RULES.md,
docs/SAFETY.md S2/S4).
"""

from __future__ import annotations

import asyncio
import os
import time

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


# ---------------------------------------------------------------------------
# Item 5 (t_f9afb696): a watching client must not be the thing that holds the
# card out of the state where the fan stops. Two measured paths did the
# holding, both by re-arming the card's 5 s autosuspend window shorter than
# that window: `daemon_status` re-probing hardware on the GUI's 3 s poll, and
# the subscriber telemetry loop's 9 s idle read landing on a card that is
# awake with its fan table released.
# ---------------------------------------------------------------------------


class _FakeGateWatchdog:
    """The fan-gate answer the telemetry loop asks for, without a controller.

    `IpcServer` reaches its watchdog exactly as it reaches the driver, by
    duck typing, so a test can hand it just the answers the loop uses.
    """

    def __init__(self, quiet: bool, reason: str | None = None):
        self.quiet = quiet
        self.reason = reason
        self.asked: list[str] = []

    def telemetry_quiet(self, gpu: str) -> tuple[bool, str | None]:
        self.asked.append(gpu)
        return (self.quiet, self.reason if self.quiet else None)

    def is_locked(self, gpu: str) -> bool:
        return False


async def _collect_notifications(socket_path: str, gpu: str, *, hz: float, want: int, timeout: float = 15.0):
    """Connect, subscribe at `hz`, and return the first `want` telemetry
    notifications' params. Closes the connection before returning."""
    import json as _json

    reader, writer = await asyncio.open_unix_connection(path=socket_path)
    try:

        async def _call(method, params=None, id_=1):
            msg = {"jsonrpc": "2.0", "method": method, "params": params or {}, "id": id_}
            writer.write((_json.dumps(msg) + "\n").encode())
            await writer.drain()
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=timeout)
                resp = _json.loads(line)
                if resp.get("id") == id_:
                    return resp

        await _call("hello", {"client": "pytest", "version": "0"}, 1)
        await _call("subscribe", {"gpu": gpu, "hz": hz}, 2)

        notifications: list[dict] = []
        while len(notifications) < want:
            line = await asyncio.wait_for(reader.readline(), timeout=timeout)
            msg = _json.loads(line)
            if "id" not in msg and msg.get("method") == "telemetry":
                notifications.append(msg["params"])
        return notifications
    finally:
        writer.close()


@pytest.mark.asyncio
async def test_daemon_status_reads_no_sensor_files(tmp_path):
    """`daemon_status` answers from what the daemon already knows.

    The GUI polls it every 3 s (client/ui/main_window.py DAEMON_STATUS_POLL_MS)
    for as long as it is open. Re-probing the card there is a burst of
    runtime-PM-referencing sysfs reads every 3 s, which is shorter than the
    card's 5 s autosuspend delay (measured: power/autosuspend_delay_ms=5000 on
    the R9700), so the app by itself keeps the card in D0 and its fan running
    for exactly as long as it stays open.
    """
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    assert driver.list_gpus(), "the fake sysfs must expose the discrete card"

    state = DaemonState(str(tmp_path / "state"))
    server = IpcServer(driver, state, str(tmp_path / "tunerd.sock"), mock=True, platform="linux")

    log: list = []
    AccessTrackingPath.install(log, sysfs_root)
    try:
        handle = driver._handles[DISCRETE_PCI_ID]
        handle.device_dir = AccessTrackingPath(str(handle.device_dir))
        if handle.hwmon_dir is not None:
            handle.hwmon_dir = AccessTrackingPath(str(handle.hwmon_dir))
        result = await server._h_daemon_status(None, {})
    finally:
        AccessTrackingPath.uninstall()

    assert DISCRETE_PCI_ID in result["gpus"]
    assert sorted(result["gpus"]) == sorted(driver._handles), (
        "the GPU list must come from what the daemon already discovered"
    )
    reads = {path for kind, path in log if kind == "read"}
    extra = reads - _PM_SAFE_RELATIVE
    assert not extra, f"daemon_status read hardware it did not need to: {sorted(extra)}"


@pytest.mark.asyncio
async def test_subscribed_released_and_cool_card_is_read_once_per_quiet_interval(tmp_path):
    """With the fan table released and the card cool, the subscriber's
    notification cadence is kept but the sensor reads back off to the quiet
    interval, and every held sample says why in the daemon's own words."""
    socket_path = str(tmp_path / "tunerd.sock")
    driver = MockDriver(num_gpus=1, seed=5)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 1.0)  # idle

    read_calls: list[float] = []
    original_read = driver.read_telemetry

    def _counting_read(g):
        read_calls.append(time.monotonic())
        return original_read(g)

    driver.read_telemetry = _counting_read  # type: ignore[assignment]

    reason = "the fan table is with the firmware and the card is cool"
    gate = _FakeGateWatchdog(quiet=True, reason=reason)
    state = DaemonState(str(tmp_path / "state"))
    server = IpcServer(
        driver,
        state,
        socket_path,
        mock=True,
        platform="linux",
        hz_max=2.0,
        watchdog=gate,
        # The idle floor is short enough to trip many times inside this test;
        # the quiet interval cannot elapse at all, which is the point.
        idle_sensor_interval_s=0.05,
        quiet_sensor_interval_s=600.0,
    )
    await server.start()
    try:
        notifications = await _collect_notifications(socket_path, gpu, hz=2.0, want=8)
    finally:
        await server.stop()

    assert gate.asked, "the loop must ask the fan gate before deciding to read"
    assert len(read_calls) == 1, (
        "a released, cool card must be read once for its first sample and then "
        f"not again inside the quiet interval; got {len(read_calls)} reads"
    )
    assert len(notifications) == 8
    assert all(n["stale_s"] > 0.0 for n in notifications[1:])
    assert all(
        n["read_deferred_reason"] and reason in n["read_deferred_reason"]
        for n in notifications[1:]
    ), notifications
    assert all(n["read_deferred_reason"] is None for n in notifications[:1]), (
        "a fresh read carries no reason for holding a reading"
    )


@pytest.mark.asyncio
async def test_subscribed_idle_card_still_reads_at_the_idle_floor_when_not_quiet(tmp_path):
    """The quiet interval is not a blanket slow-down: with the gate engaged
    (or no gate at all) an idle subscriber still gets real reads at the idle
    floor and never a stale sample for the whole subscription."""
    socket_path = str(tmp_path / "tunerd.sock")
    driver = MockDriver(num_gpus=1, seed=6)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 1.0)

    read_calls: list[int] = []
    original_read = driver.read_telemetry

    def _counting_read(g):
        read_calls.append(1)
        return original_read(g)

    driver.read_telemetry = _counting_read  # type: ignore[assignment]

    gate = _FakeGateWatchdog(quiet=False)
    state = DaemonState(str(tmp_path / "state"))
    server = IpcServer(
        driver,
        state,
        socket_path,
        mock=True,
        platform="linux",
        hz_max=2.0,
        watchdog=gate,
        idle_sensor_interval_s=0.05,
        quiet_sensor_interval_s=600.0,
    )
    await server.start()
    try:
        notifications = await _collect_notifications(socket_path, gpu, hz=2.0, want=6)
    finally:
        await server.stop()

    assert len(read_calls) >= 4, (
        f"an idle but not-quiet card keeps reading at the idle floor; got {len(read_calls)}"
    )
    assert len(notifications) == 6


@pytest.mark.asyncio
async def test_a_held_sample_for_a_sleeping_card_carries_no_last_awake_numbers(tmp_path):
    """The card the owner is watching is the one that just stopped.

    A held sample for a card that has since suspended must not hand a view the
    fan RPM read while the card was still awake: the fan stopped because the
    card did, and there is no reading to take (docs/SAFETY.md S2). An active
    card still gets the last reading, re-stamped, with `stale_s` saying how old
    it is.
    """
    driver = MockDriver(num_gpus=1, seed=7)
    gpu = driver.list_gpus()[0].id
    state = DaemonState(str(tmp_path / "state"))
    server = IpcServer(driver, state, str(tmp_path / "tunerd.sock"), mock=True, platform="linux")
    awake_sample = driver.read_telemetry(gpu)

    held = server._held_sample(
        awake_sample,
        quiet=True,
        quiet_reason="the fan table is with the firmware",
        awake=False,
        stale_s=12.5,
    )

    assert held.awake is False
    assert held.stale_s == 12.5
    assert held.temp_c.junction is None and held.temp_c.edge is None
    assert held.fan_rpm is None and held.fan_pwm_pct is None
    assert held.power_w is None and held.busy_pct is None and held.vram_used_mb is None
    assert held.voltage_mv is None
    assert "runtime-suspended" in (held.read_deferred_reason or "")

    still_awake = server._held_sample(
        awake_sample,
        quiet=True,
        quiet_reason="the fan table is with the firmware",
        awake=True,
        stale_s=3.0,
    )
    assert still_awake.awake is True
    assert still_awake.fan_rpm == awake_sample.fan_rpm
    assert still_awake.read_deferred_reason and "firmware" in still_awake.read_deferred_reason

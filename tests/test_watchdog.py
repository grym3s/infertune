"""Forces a thermal emergency on the mock driver and asserts the watchdog:
sets fan mode auto + voltage offset 0, holds `Locked` (rejected mutations)
while emergency, and recovers after the temperature stays below the
recovery threshold for THERMAL_RECOVERY_HOLD_S.

Uses an injected fake clock (`time_fn`) so the 30 s recovery hold advances
instantly instead of requiring real sleeps; `poll_interval_s` is set tiny
so the polling loop drains quickly under `asyncio.sleep`.
"""

from __future__ import annotations

import asyncio
import errno

import pytest

from daemon.config import DaemonConfig
from daemon.drivers.linux_sysfs import LinuxSysfsDriver
from daemon.drivers.mock_driver import MockDriver
from daemon.state import DaemonState
from daemon.watchdog import WAKE_REAPPLY_MAX_ATTEMPTS, WAKE_SETTLE_S, Watchdog
from shared import safety
from shared.protocol import (
    ERROR_DRIVER_ERROR,
    ERROR_OUT_OF_RANGE,
    NOTIFY_DAEMON_LOG,
    NOTIFY_STATE_CHANGED,
    NOTIFY_WATCHDOG,
    WATCHDOG_EVENT_RECOVERED,
    WATCHDOG_EVENT_THERMAL_EMERGENCY,
    WATCHDOG_EVENT_WOKE,
    FanState,
    GpuState,
    JsonRpcError,
    RuntimePmState,
)
from tests.fake_sysfs import DISCRETE_PCI_ID, build_fake_sysfs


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

    def messages(self) -> list[str]:
        return [p.get("message", "") for m, p in self.events if m == NOTIFY_DAEMON_LOG]


class _AlwaysSubscribedTelemetrySource:
    """Fake `IpcServer`-shaped telemetry source that emulates a GUI already
    subscribed to every GPU: `latest_sample()` reads fresh telemetry from
    `driver` on every call. Used by tests that want the watchdog's thermal
    check to observe temperature every poll tick, matching the piggybacked
    cadence a real subscriber would provide (docs/SAFETY.md S2/S4)."""

    def __init__(self, driver):
        self._driver = driver

    def has_subscribers(self, gpu: str) -> bool:
        return True

    def latest_sample(self, gpu: str):
        return self._driver.read_telemetry(gpu)


@pytest.fixture
def watchdog_env(tmp_path):
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=7)
    gpu = driver.list_gpus()[0].id
    state = DaemonState(str(tmp_path / "state"))
    notifier = _Notifier()
    watchdog = Watchdog(
        driver,
        state,
        notifier,
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        telemetry_source=_AlwaysSubscribedTelemetrySource(driver),
    )
    return driver, gpu, state, notifier, watchdog, clock


async def _pump(n: int = 3):
    for _ in range(n):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_thermal_emergency_forces_safe_state_and_locks(watchdog_env):
    driver, gpu, state, notifier, watchdog, clock = watchdog_env
    driver.set_voltage_offset(gpu, -100)
    driver.set_fan_mode(gpu, "manual", 30)

    await watchdog.start()
    try:
        # Force the model's junction temp directly into emergency territory
        # (bypassing the thermal integration, which would take real wall
        # time) via the same wall-clock model the driver already uses.
        driver._model(gpu).junction_c = 96.0

        await asyncio.sleep(0.05)  # let the poll loop observe it

        assert watchdog.is_locked(gpu)
        current_state = driver.get_state(gpu)
        assert current_state.fan.mode == "auto"
        assert current_state.voltage_offset_mv == 0

        watchdog_events = [e for e in notifier.events if e[0] == NOTIFY_WATCHDOG]
        assert any(p["event"] == WATCHDOG_EVENT_THERMAL_EMERGENCY for _, p in watchdog_events)

        state_events = [e for e in notifier.events if e[0] == NOTIFY_STATE_CHANGED]
        assert state_events, "expected a state_changed notification from the emergency response"
    finally:
        await watchdog.stop()


@pytest.mark.asyncio
async def test_recovers_after_cooldown_hold(watchdog_env):
    driver, gpu, state, notifier, watchdog, clock = watchdog_env
    driver.set_test_load_override(gpu, 25.0)  # stays awake, low heat input
    driver.set_fan_mode(gpu, "manual", 100)  # maximize cooling once locked snaps fan to auto

    await watchdog.start()
    try:
        driver._model(gpu).junction_c = 96.0
        await asyncio.sleep(0.02)
        assert watchdog.is_locked(gpu)

        # Step the fake clock forward, keeping the model in a state where
        # steady physics keep junction low (idle load, fan pinned high) so
        # only the wall-clock recovery hold decides when it clears.
        driver._model(gpu).junction_c = 50.0
        for _ in range(40):
            clock.advance(1.0)
            await asyncio.sleep(0.005)
            driver._model(gpu).junction_c = 50.0

        assert not watchdog.is_locked(gpu)
        recovered_events = [
            p for m, p in notifier.events if m == NOTIFY_WATCHDOG and p["event"] == WATCHDOG_EVENT_RECOVERED
        ]
        assert recovered_events
    finally:
        await watchdog.stop()


@pytest.mark.asyncio
async def test_watchdog_never_raises_on_driver_failure(watchdog_env):
    driver, gpu, state, notifier, watchdog, clock = watchdog_env

    original_read = driver.read_telemetry

    def _boom(g):
        raise JsonRpcError(1001, "device disappeared")

    driver.read_telemetry = _boom  # type: ignore[assignment]

    await watchdog.start()
    try:
        await asyncio.sleep(0.05)
        # The polling task must still be alive (never raised out of _run).
        assert watchdog._task is not None
        assert not watchdog._task.done()
        driver_reset_events = [p for m, p in notifier.events if m == NOTIFY_WATCHDOG]
        assert any(p["event"] == "driver_reset" for p in driver_reset_events)
    finally:
        driver.read_telemetry = original_read
        await watchdog.stop()


@pytest.mark.asyncio
async def test_crash_recovery_reapplies_last_applied_state(tmp_path):
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=3)
    gpu = driver.list_gpus()[0].id
    state = DaemonState(str(tmp_path / "state"))

    # Simulate a prior run that applied a custom voltage offset and recorded it.
    applied = driver.set_voltage_offset(gpu, -75)
    state.record_applied(applied)

    # Fresh driver instance (simulating a daemon restart) starts at stock.
    fresh_driver = MockDriver(num_gpus=1, now_fn=clock, seed=3)
    assert fresh_driver.get_state(gpu).voltage_offset_mv == 0

    notifier = _Notifier()
    watchdog = Watchdog(fresh_driver, state, notifier, [gpu], poll_interval_s=10.0, time_fn=clock)
    await watchdog.start()
    try:
        assert fresh_driver.get_state(gpu).voltage_offset_mv == -75
    finally:
        await watchdog.stop()


# ---------------------------------------------------------------------------
# Post-wake re-apply (the measured D3cold protocol)
# ---------------------------------------------------------------------------
#
# The VDDGFX voltage offset does not survive runtime suspend, so after every
# wake the watchdog must put it back. Wake detection uses only the PM-safe
# monotonic `runtime_suspended_time` counter (docs/SAFETY.md S2): an increase,
# seen while the card is active, proves a sleep cycle happened in between even
# when a poll never observed the `suspended` state (measured: a 2 s poll hides
# 3 of 5 back-to-back cycles).


def _fake_sleep(clock: _FakeClock):
    async def _sleep(seconds: float) -> None:
        clock.advance(seconds)
        await asyncio.sleep(0)

    return _sleep


def _count_calls(driver, name: str) -> list:
    calls = []
    real = getattr(driver, name)

    def wrapper(*args, **kwargs):
        calls.append((args, kwargs))
        return real(*args, **kwargs)

    setattr(driver, name, wrapper)
    return calls


def _woke(notifier: _Notifier) -> list[dict]:
    return [
        params
        for method, params in notifier.events
        if method == NOTIFY_WATCHDOG and params.get("event") == WATCHDOG_EVENT_WOKE
    ]


def _wake_env(tmp_path, *, offset: int = -80):
    """Mock-driver environment for the post-wake tests: the card is held
    awake, a last known state is recorded, the clock is fake, the settle is
    injected (so it advances the clock instead of sleeping) and the eviction
    guard is off so only the wake paths run."""
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=31)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)  # stay active
    state = DaemonState(str(tmp_path / "state"))
    applied = driver.set_voltage_offset(gpu, offset)
    state.record_applied(applied)

    notifier = _Notifier()
    sleeps: list[float] = []
    inner = _fake_sleep(clock)

    async def _sleep(seconds: float) -> None:
        sleeps.append(seconds)
        await inner(seconds)

    watchdog = Watchdog(
        driver,
        state,
        notifier,
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        telemetry_source=None,
        guard_config=DaemonConfig(evict_guard=False),
        sleep_fn=_sleep,
    )
    return driver, gpu, state, notifier, watchdog, clock, sleeps


@pytest.mark.asyncio
async def test_wake_counter_advance_triggers_exactly_one_reapply(tmp_path):
    driver, gpu, state, notifier, watchdog, clock, sleeps = _wake_env(tmp_path)
    writes = _count_calls(driver, "set_voltage_offset")

    await watchdog._check_wake(gpu)  # first look: baseline only, no re-apply
    assert writes == []

    await watchdog._check_wake(gpu)  # counter unchanged: still no re-apply
    assert writes == []

    driver._model(gpu).runtime_suspended_time_s += 0.01  # any advance at all
    await watchdog._check_wake(gpu)
    assert len(writes) == 1
    assert _woke(notifier)[-1]["reapplied"] is True

    await watchdog._check_wake(gpu)  # no further movement: no second write
    assert len(writes) == 1


@pytest.mark.asyncio
async def test_wake_is_detected_even_when_suspended_was_never_observed(tmp_path):
    """The case that motivated the design: a whole sleep cycle a 2 s poll
    could miss. The counter moves, yet `runtime_status` reads active at both
    observations, so nothing but the counter can prove the wake happened."""
    driver, gpu, state, notifier, watchdog, clock, sleeps = _wake_env(tmp_path)
    writes = _count_calls(driver, "set_voltage_offset")

    assert driver.is_awake(gpu) is True
    await watchdog._check_wake(gpu)  # baseline, card active
    assert writes == []

    driver._model(gpu).runtime_suspended_time_s += 12.5  # the missed sleep
    assert driver.is_awake(gpu) is True  # never observed as "suspended"

    await watchdog._check_wake(gpu)
    assert len(writes) == 1


@pytest.mark.asyncio
async def test_wake_settle_elapses_before_the_voltage_write(tmp_path):
    driver, gpu, state, notifier, watchdog, clock, sleeps = _wake_env(tmp_path)
    write_times: list[float] = []
    real = driver.set_voltage_offset

    def spy(gpu, mv, **kwargs):
        write_times.append(clock.t)
        return real(gpu, mv, **kwargs)

    driver.set_voltage_offset = spy

    await watchdog._check_wake(gpu)
    driver._model(gpu).runtime_suspended_time_s += 4.0
    before = clock.t
    await watchdog._check_wake(gpu)

    assert sleeps == [WAKE_SETTLE_S]
    assert write_times, "expected the wake re-apply to write the offset"
    assert write_times[0] - before >= WAKE_SETTLE_S


@pytest.mark.asyncio
async def test_wake_reapply_retries_a_transient_error_and_succeeds(tmp_path):
    driver, gpu, state, notifier, watchdog, clock, sleeps = _wake_env(tmp_path)
    real = driver.set_voltage_offset
    attempts = {"n": 0}

    def flaky(gpu, mv, **kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise OSError(errno.EBUSY, "device or resource busy")
        return real(gpu, mv, **kwargs)

    driver.set_voltage_offset = flaky

    await watchdog._check_wake(gpu)
    driver._model(gpu).runtime_suspended_time_s += 4.0
    await watchdog._check_wake(gpu)

    assert attempts["n"] == 2, "a transient EBUSY must be retried, then succeed"
    assert driver.get_state(gpu).voltage_offset_mv == -80
    assert _woke(notifier)[-1]["reapplied"] is True


@pytest.mark.asyncio
async def test_wake_reapply_does_not_retry_a_non_transient_error(tmp_path):
    driver, gpu, state, notifier, watchdog, clock, sleeps = _wake_env(tmp_path)
    attempts = {"n": 0}

    def boom(gpu, mv, **kwargs):
        attempts["n"] += 1
        raise JsonRpcError(ERROR_OUT_OF_RANGE, "voltage offset rejected")

    driver.set_voltage_offset = boom

    await watchdog._check_wake(gpu)
    driver._model(gpu).runtime_suspended_time_s += 4.0
    await watchdog._check_wake(gpu)

    assert attempts["n"] == 1, "a non-transient error must not be retried"
    assert any("failed after 1 attempt" in message for message in notifier.messages())
    assert _woke(notifier)[-1]["reapplied"] is False


@pytest.mark.asyncio
async def test_wake_reapply_gives_up_after_bounded_attempts(tmp_path):
    driver, gpu, state, notifier, watchdog, clock, sleeps = _wake_env(tmp_path)
    attempts = {"n": 0}

    def always_busy(gpu, mv, **kwargs):
        attempts["n"] += 1
        raise OSError(errno.ETIMEDOUT, "timed out")

    driver.set_voltage_offset = always_busy

    await watchdog._check_wake(gpu)
    driver._model(gpu).runtime_suspended_time_s += 4.0
    await watchdog._check_wake(gpu)

    assert attempts["n"] == WAKE_REAPPLY_MAX_ATTEMPTS, "retries must be bounded"
    assert _woke(notifier)[-1]["reapplied"] is False


@pytest.mark.asyncio
async def test_wake_does_not_rewrite_a_power_cap_that_survived(tmp_path):
    driver, gpu, state, notifier, watchdog, clock, sleeps = _wake_env(tmp_path)
    cap_writes = _count_calls(driver, "set_power_cap")

    await watchdog._check_wake(gpu)
    driver._model(gpu).runtime_suspended_time_s += 4.0
    await watchdog._check_wake(gpu)

    assert cap_writes == [], "a correct power cap must be left alone"
    assert driver.get_state(gpu).power_cap_w == 250.0


@pytest.mark.asyncio
async def test_wake_rewrites_a_power_cap_that_came_back_wrong(tmp_path):
    driver, gpu, state, notifier, watchdog, clock, sleeps = _wake_env(tmp_path)
    driver.set_power_cap(gpu, 200.0)  # the cap came back wrong
    cap_writes = _count_calls(driver, "set_power_cap")

    await watchdog._check_wake(gpu)
    driver._model(gpu).runtime_suspended_time_s += 4.0
    await watchdog._check_wake(gpu)

    assert len(cap_writes) == 1
    assert driver.get_state(gpu).power_cap_w == 250.0


@pytest.mark.asyncio
async def test_wake_with_no_recorded_state_writes_nothing_and_does_not_raise(tmp_path):
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=32)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)
    state = DaemonState(str(tmp_path / "state"))
    notifier = _Notifier()
    watchdog = Watchdog(
        driver,
        state,
        notifier,
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        telemetry_source=None,
        guard_config=DaemonConfig(evict_guard=False),
        sleep_fn=_fake_sleep(clock),
    )
    voltage_writes = _count_calls(driver, "set_voltage_offset")
    cap_writes = _count_calls(driver, "set_power_cap")

    await watchdog._check_wake(gpu)
    driver._model(gpu).runtime_suspended_time_s += 3.0
    await watchdog._check_wake(gpu)  # must not raise

    assert voltage_writes == []
    assert cap_writes == []
    assert _woke(notifier)[-1]["reapplied"] is False


@pytest.mark.asyncio
async def test_wake_reapply_failure_is_logged_and_the_loop_survives(tmp_path):
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=33)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)
    state = DaemonState(str(tmp_path / "state"))
    applied = driver.set_voltage_offset(gpu, -75)
    state.record_applied(applied)
    notifier = _Notifier()

    def boom(gpu, mv, **kwargs):
        raise JsonRpcError(ERROR_DRIVER_ERROR, "no such device")

    driver.set_voltage_offset = boom  # type: ignore[assignment]

    watchdog = Watchdog(
        driver,
        state,
        notifier,
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        telemetry_source=None,
        guard_config=DaemonConfig(evict_guard=False),
        sleep_fn=_fake_sleep(clock),
    )
    await watchdog.start()
    try:
        # Let the loop record its baseline counter first; then the bump is a
        # wake it can see.
        await asyncio.sleep(0.03)
        driver._model(gpu).runtime_suspended_time_s += 3.0
        await asyncio.sleep(0.05)
        assert watchdog._task is not None
        assert not watchdog._task.done(), "the watchdog task must survive a failed wake re-apply"
        assert any("wake re-apply" in message and "failed after" in message for message in notifier.messages())
        assert _woke(notifier)
        assert _woke(notifier)[-1]["reapplied"] is False
    finally:
        await watchdog.stop()


@pytest.mark.asyncio
async def test_wake_reapply_happens_only_once_per_wake_in_the_loop(tmp_path):
    """Through the running loop: one counter movement is one re-apply, and
    the loop does not keep rewriting while the card stays active."""
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=34)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)
    state = DaemonState(str(tmp_path / "state"))
    applied = driver.set_voltage_offset(gpu, -60)
    state.record_applied(applied)
    notifier = _Notifier()

    async def _sleep(seconds: float) -> None:
        clock.advance(seconds)
        await asyncio.sleep(0)

    watchdog = Watchdog(
        driver,
        state,
        notifier,
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        telemetry_source=None,
        guard_config=DaemonConfig(evict_guard=False),
        sleep_fn=_sleep,
    )
    await watchdog.start()
    try:
        # Count only the wake writes: crash recovery already wrote the last
        # known state during start().
        writes = _count_calls(driver, "set_voltage_offset")
        await asyncio.sleep(0.03)  # let the loop record its baseline
        driver._model(gpu).runtime_suspended_time_s += 5.0
        await asyncio.sleep(0.05)
        assert len(writes) == 1

        await asyncio.sleep(0.05)  # several more iterations, no new movement
        assert len(writes) == 1
        assert len(_woke(notifier)) == 1
    finally:
        await watchdog.stop()


@pytest.mark.asyncio
async def test_wake_check_reads_no_sensors(tmp_path):
    driver, gpu, state, notifier, watchdog, clock, sleeps = _wake_env(tmp_path)
    counters = _count_calls(driver, "read_runtime_suspended_time_s")
    awake_reads = _count_calls(driver, "is_awake")
    sensor_reads = _count_calls(driver, "read_telemetry")
    state_reads = _count_calls(driver, "get_state")
    limits_reads = _count_calls(driver, "get_limits")
    vram_reads = _count_calls(driver, "read_vram_in_use_bytes")

    await watchdog._check_wake(gpu)
    await watchdog._check_wake(gpu)

    assert len(counters) == 2
    assert awake_reads == [], "an unchanged counter needs no awake check at all"
    assert sensor_reads == [], "the wake check must never read a sensor"
    assert state_reads == []
    assert limits_reads == []
    assert vram_reads == []


@pytest.mark.asyncio
async def test_wake_reapply_writes_commits_and_confirms_the_offset_in_order(tmp_path):
    """End to end through the real Linux driver on the fake sysfs tree: the
    wake re-apply writes `vo <mv>`, commits with `c`, and only then reads the
    value back to confirm it landed."""
    sysfs_root = build_fake_sysfs(tmp_path)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()
    gpu = DISCRETE_PCI_ID
    state = DaemonState(str(tmp_path / "state"))
    state.record_applied(
        GpuState(
            gpu=gpu,
            power_cap_w=250.0,
            voltage_offset_mv=-80,
            clock_offset_mhz=0,
            fan=FanState(mode="auto", pwm_pct=None, curve=None),
            profile=None,
            runtime_pm=RuntimePmState(status="active", control="auto"),
            stock=False,
            ts=1.0,
        )
    )

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = Watchdog(
        driver,
        state,
        notifier,
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        telemetry_source=None,
        guard_config=DaemonConfig(evict_guard=False),
        sleep_fn=_fake_sleep(clock),
    )

    od_path = driver._handles[gpu].device_dir / "pp_od_clk_voltage"
    events: list[tuple[str, str | None]] = []
    real_write = driver.write_sysfs
    real_read = driver._read

    def spy_write(path, value):
        if path == od_path:
            events.append(("write", value.strip()))
        return real_write(path, value)

    def spy_read(path):
        if path == od_path:
            events.append(("read", None))
        return real_read(path)

    driver.write_sysfs = spy_write  # type: ignore[assignment]
    driver._read = spy_read  # type: ignore[assignment]

    await watchdog._check_wake(gpu)  # baseline: 12345 ms of suspended time
    suspended_path = sysfs_root / "bus" / "pci" / "devices" / gpu / "power" / "runtime_suspended_time"
    suspended_path.write_text("20000\n")
    await watchdog._check_wake(gpu)

    writes = [value for kind, value in events if kind == "write"]
    assert writes == ["vo -80", "c"], "the offset must be written, then committed"
    commit_index = events.index(("write", "c"))
    assert any(
        kind == "read" for kind, _ in events[commit_index + 1 :]
    ), "expected a read-back after the commit"
    assert driver.get_state(gpu).voltage_offset_mv == -80
    assert _woke(notifier)[-1]["reapplied"] is True


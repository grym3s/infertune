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
    FAN_CONTROL_CURVE,
    FAN_CONTROL_FIRMWARE,
    NOTIFY_DAEMON_LOG,
    NOTIFY_STATE_CHANGED,
    NOTIFY_WATCHDOG,
    WATCHDOG_EVENT_RECOVERED,
    WATCHDOG_EVENT_THERMAL_EMERGENCY,
    WATCHDOG_EVENT_WOKE,
    ClockSample,
    FanState,
    GpuState,
    JsonRpcError,
    RuntimePmState,
    TelemetrySample,
    TempSample,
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


async def _wait_until(predicate, timeout_s: float = 5.0, interval_s: float = 0.005) -> bool:
    """Wait (real time) for `predicate()` to come true, up to `timeout_s`.

    The watchdog's loop tests assert on work the poll loop does, and a fixed
    `asyncio.sleep(0.05)` assumes the loop gets a tick inside that slice: a
    loaded full-suite run can starve it and make the pin flake. The pin itself
    is unchanged - this only gives it a bounded window to come true.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval_s)
    return predicate()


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

        # let the poll loop observe it (bounded wait, not a fixed sleep: a
        # loaded full-suite run can starve the loop past any fixed slice).
        # The lock flag is set before the emergency writes run, so wait for
        # the observable outcome, not just the flag.
        assert await _wait_until(
            lambda: watchdog.is_locked(gpu) and driver.get_state(gpu).fan.mode == "auto"
        )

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
        assert await _wait_until(lambda: watchdog.is_locked(gpu))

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
    vram_reads = _count_calls(driver, "measure_vram_in_use")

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



# ---------------------------------------------------------------------------
# Fan engage / release: the fan reaches 0 RPM below the owner's 35 C
# Fan engage / release: the gate honours the daemon config
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fan_engage_uses_the_configured_thresholds(tmp_path):
    """The gate's numbers come from the daemon config (the Watchdog falls back
    to it when no explicit overrides are passed): a 46 C gate with a 3 C band
    releases at 43 C, holds below 46 C, and commits at 46 C itself.

    Crash recovery re-applies the recorded curve at daemon start, so the
    assertions below are about what the gate does after that settle.
    """
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=5)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)
    state = DaemonState(str(tmp_path / "state"))
    applied = driver.set_fan_curve(gpu, [[46.0, 30.0], [95.0, 90.0]])
    state.record_applied(applied)

    watchdog = Watchdog(
        driver,
        state,
        _Notifier(),
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        telemetry_source=_AlwaysSubscribedTelemetrySource(driver),
        guard_config=DaemonConfig(fan_engage_c=46.0, fan_hysteresis_c=3.0),
    )
    assert watchdog._fan_engage_c == 46.0
    assert watchdog._fan_hysteresis_c == 3.0
    commits = _count_calls(driver, "set_fan_curve")
    releases = _count_calls(driver, "set_fan_mode")

    driver._model(gpu).junction_c = 43.0  # release threshold for a 46/3 gate
    await watchdog.start()
    try:
        # the state on file was loaded, not written this run, so the first
        # awake poll asserts the gate: at 43 C it releases the table to the
        # firmware (a cooler card would reach 0 RPM) - the last call is the
        # release. Bounded wait rather than a fixed sleep: the loop may be
        # starved past any fixed slice under a loaded full-suite run.
        assert await _wait_until(
            lambda: bool(releases) and releases[-1][0][1] == "auto"
        )
        released_at = len(releases)
        assert driver.get_state(gpu).fan.mode == "auto"

        driver._model(gpu).junction_c = 45.9  # still below the 46 C gate
        await asyncio.sleep(0.05)  # quiet period: nothing more must be written
        assert len(releases) == released_at, "released-and-cool must not re-release"
        assert driver.get_state(gpu).fan.mode == "auto"

        driver._model(gpu).junction_c = 46.0  # the gate itself engages
        assert await _wait_until(lambda: driver.get_state(gpu).fan.mode == "curve")
        assert commits[-1][0][1] == [[46.0, 30.0], [95.0, 90.0]]
    finally:
        await watchdog.stop()


# ---------------------------------------------------------------------------
# Fan engage / release: the fan reaches 0 RPM below the owner's 35 C
# ---------------------------------------------------------------------------
# Measured 2026-09-14 on the R9700: the OD fan table's floor is 30 % and the
# kernel refuses a curve containing pwm=0 with EINVAL, so a committed table can
# never stop the fan. True 0 RPM is the firmware's automatic mode, and the
# daemon reaches it by leaving the table with the firmware below FAN_ENGAGE_C
# (35 C, the owner's number) and committing the configured curve at or above
# it, releasing again at or below (35 - 3 C). While released and cool the
# controller writes nothing at all.

FAN_CURVE = [[35.0, 30.0], [60.0, 55.0], [90.0, 85.0]]


def _fan_env(tmp_path, *, fan_engage_c=None, fan_hysteresis_c=None, curve=None):
    """Mock-driver environment for the fan engage controller: the card is held
    awake, a curve is applied and recorded as the last known state (an apply
    the controller did not make, which is exactly the case it must handle), the
    clock is fake, and the eviction guard is off so only the fan paths run."""
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=11)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)  # stay active
    state = DaemonState(str(tmp_path / "state"))
    applied = driver.set_fan_curve(gpu, curve or FAN_CURVE)
    state.record_applied(applied)

    notifier = _Notifier()
    watchdog = Watchdog(
        driver,
        state,
        notifier,
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        telemetry_source=_AlwaysSubscribedTelemetrySource(driver),
        guard_config=DaemonConfig(evict_guard=False),
        fan_engage_c=fan_engage_c,
        fan_hysteresis_c=fan_hysteresis_c,
    )
    return driver, gpu, state, notifier, watchdog, clock


def test_fan_engage_defaults_to_the_owners_35c_and_the_sibling_hysteresis(tmp_path):
    driver, gpu, state, notifier, watchdog, clock = _fan_env(tmp_path)
    assert safety.FAN_ENGAGE_C == 35.0
    assert safety.FAN_HYSTERESIS_C == 3.0
    assert watchdog._fan_engage_c == 35.0
    assert watchdog._fan_hysteresis_c == 3.0
    # an explicit override is honoured (the config file's knob)
    driver2, gpu2, state2, notifier2, watchdog2, clock2 = _fan_env(
        tmp_path, fan_engage_c=46.0, fan_hysteresis_c=4.0
    )
    assert watchdog2._fan_engage_c == 46.0
    assert watchdog2._fan_hysteresis_c == 4.0


@pytest.mark.asyncio
async def test_fan_engage_releases_below_the_threshold_and_never_rewrites(tmp_path):
    driver, gpu, state, notifier, watchdog, clock = _fan_env(tmp_path)
    releases = _count_calls(driver, "set_fan_mode")
    commits = _count_calls(driver, "set_fan_curve")

    driver._model(gpu).junction_c = 30.0  # cool: the firmware owns the fan
    await watchdog._check_gpu(gpu)

    # the apply committed the table; the very first cool poll releases it
    assert len(releases) == 1
    assert releases[0][0][1] == "auto"
    assert driver.get_state(gpu).fan.mode == "auto"
    assert commits == [], "a cool card must not have its curve committed"

    # released and cool: no re-writes at all, however many polls go by
    for _ in range(4):
        await watchdog._check_gpu(gpu)
    assert len(releases) == 1, "released-and-cool must not re-issue the release"
    assert commits == []


@pytest.mark.asyncio
async def test_fan_engage_commits_at_the_threshold_and_holds(tmp_path):
    driver, gpu, state, notifier, watchdog, clock = _fan_env(tmp_path)
    releases = _count_calls(driver, "set_fan_mode")
    commits = _count_calls(driver, "set_fan_curve")

    driver._model(gpu).junction_c = 30.0
    await watchdog._check_gpu(gpu)  # released
    assert len(releases) == 1

    driver._model(gpu).junction_c = 35.0  # the threshold itself engages
    await watchdog._check_gpu(gpu)
    assert len(commits) == 1
    assert commits[0][0][1] == [list(p) for p in FAN_CURVE]
    assert driver.get_state(gpu).fan.mode == "curve"

    # engaged and warm: no churn, and no further release
    for _ in range(4):
        await watchdog._check_gpu(gpu)
    assert len(commits) == 1
    assert len(releases) == 1

    # a hot card keeps the curve committed
    driver._model(gpu).junction_c = 70.0
    await watchdog._check_gpu(gpu)
    assert len(commits) == 1
    assert driver.get_state(gpu).fan.mode == "curve"


@pytest.mark.asyncio
async def test_fan_engage_release_at_the_hysteresis_boundary(tmp_path):
    driver, gpu, state, notifier, watchdog, clock = _fan_env(tmp_path)
    releases = _count_calls(driver, "set_fan_mode")
    commits = _count_calls(driver, "set_fan_curve")

    driver._model(gpu).junction_c = 30.0
    await watchdog._check_gpu(gpu)  # release the table the apply committed
    assert len(releases) == 1

    driver._model(gpu).junction_c = 40.0
    await watchdog._check_gpu(gpu)
    assert len(commits) == 1

    # inside the band (32 .. 35): the curve stays committed, no churn
    for temp in (35.0, 34.0, 33.0, 32.1):
        driver._model(gpu).junction_c = temp
        await watchdog._check_gpu(gpu)
    assert len(releases) == 1
    assert len(commits) == 1
    assert driver.get_state(gpu).fan.mode == "curve"

    # at the boundary itself (<= engage - hysteresis) the table is released
    driver._model(gpu).junction_c = 32.0
    await watchdog._check_gpu(gpu)
    assert len(releases) == 2
    assert driver.get_state(gpu).fan.mode == "auto"

    # ... and re-engages when it crosses the threshold again
    driver._model(gpu).junction_c = 36.0
    await watchdog._check_gpu(gpu)
    assert len(commits) == 2
    assert driver.get_state(gpu).fan.mode == "curve"


@pytest.mark.asyncio
async def test_fan_engage_resyncs_after_an_apply_it_did_not_make(tmp_path):
    """The controller mirrors applies made elsewhere (the GUI's Apply, a
    profile): a curve apply commits the table immediately, so the controller
    must release it on the next cool poll - which is how the owner's fan gets
    back to 0 after applying a curve at idle."""
    driver, gpu, state, notifier, watchdog, clock = _fan_env(tmp_path)
    releases = _count_calls(driver, "set_fan_mode")
    commits = _count_calls(driver, "set_fan_curve")

    driver._model(gpu).junction_c = 30.0
    await watchdog._check_gpu(gpu)  # the apply's table is released
    assert len(releases) == 1

    # another apply happens (same values even: the revision moved, not the data)
    applied = driver.set_fan_curve(gpu, FAN_CURVE)
    state.record_applied(applied)
    await watchdog._check_gpu(gpu)
    assert len(releases) == 2, "a fresh apply must be released again while cool"
    assert driver.get_state(gpu).fan.mode == "auto"

    # a recorded fan mode that is not a curve leaves the firmware in control
    commits_before = len(commits)
    state.record_applied(driver.set_fan_mode(gpu, "auto"))
    before = len(releases)
    await watchdog._check_gpu(gpu)
    assert len(releases) == before, "an auto-mode record needs no release"
    assert len(commits) == commits_before, "and no commit"


@pytest.mark.asyncio
async def test_fan_engage_no_curve_configured_writes_nothing(tmp_path):
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=5)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)
    state = DaemonState(str(tmp_path / "state"))
    state.record_applied(driver.get_state(gpu))  # mode auto, no curve

    notifier = _Notifier()
    watchdog = Watchdog(
        driver,
        state,
        notifier,
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        telemetry_source=_AlwaysSubscribedTelemetrySource(driver),
        guard_config=DaemonConfig(evict_guard=False),
    )
    releases = _count_calls(driver, "set_fan_mode")
    commits = _count_calls(driver, "set_fan_curve")

    for temp in (30.0, 36.0, 70.0):
        driver._model(gpu).junction_c = temp
        await watchdog._check_gpu(gpu)
    assert releases == []
    assert commits == []


@pytest.mark.asyncio
async def test_fan_engage_never_touches_an_asleep_card(tmp_path):
    """The controller runs on the telemetry the thermal check already has and
    must never wake a sleeping card to gate its fan."""
    driver, gpu, state, notifier, watchdog, clock = _fan_env(tmp_path)
    releases = _count_calls(driver, "set_fan_mode")
    commits = _count_calls(driver, "set_fan_curve")

    driver.set_test_load_override(gpu, 0.0)  # idle: the card may stay down
    driver._model(gpu).junction_c = 30.0
    driver._model(gpu).awake = False
    for _ in range(3):
        await watchdog._check_gpu(gpu)
    assert releases == []
    assert commits == []

    driver.set_test_load_override(gpu, 60.0)
    driver._model(gpu).awake = True
    await watchdog._check_gpu(gpu)
    assert len(releases) == 1


@pytest.mark.asyncio
async def test_fan_engage_emergency_leaves_the_fan_on_firmware(tmp_path):
    """A thermal emergency hands the fan to auto; the engage controller must
    not believe (or make) the curve committed afterwards."""
    driver, gpu, state, notifier, watchdog, clock = _fan_env(tmp_path)
    commits = _count_calls(driver, "set_fan_curve")

    driver._model(gpu).junction_c = 40.0
    await watchdog._check_gpu(gpu)
    assert len(commits) == 1

    driver._model(gpu).junction_c = 96.0
    await watchdog._check_gpu(gpu)
    assert watchdog.is_locked(gpu)
    assert driver.get_state(gpu).fan.mode == "auto"
    assert watchdog._fan_engage[gpu].committed is False

    # still locked: the controller stays out of the way
    await watchdog._check_gpu(gpu)
    assert len(commits) == 1


@pytest.mark.asyncio
async def test_fan_engage_runs_in_the_polling_loop(tmp_path):
    """The loop, not just the method: a curve applied while cool is released by
    the running watchdog, which is the owner's 'fan to 0 below 35 C' outcome."""
    driver, gpu, state, notifier, watchdog, clock = _fan_env(tmp_path)
    driver._model(gpu).junction_c = 30.0

    await watchdog.start()
    try:
        for _ in range(30):
            await asyncio.sleep(0.01)
            if driver.get_state(gpu).fan.mode == "auto":
                break
        assert driver.get_state(gpu).fan.mode == "auto"

        driver._model(gpu).junction_c = 45.0
        for _ in range(30):
            await asyncio.sleep(0.01)
            if driver.get_state(gpu).fan.mode == "curve":
                break
        assert driver.get_state(gpu).fan.mode == "curve"

        driver._model(gpu).junction_c = 30.0
        for _ in range(30):
            await asyncio.sleep(0.01)
            if driver.get_state(gpu).fan.mode == "auto":
                break
        assert driver.get_state(gpu).fan.mode == "auto"
    finally:
        await watchdog.stop()


# ---------------------------------------------------------------------------
# The fan gate's answer to the telemetry loop (t_f9afb696): while the table is
# released and the card is cool, the daemon must stop reading this card's
# sensors, because those reads re-arm its 5 s autosuspend and are then the only
# thing keeping it out of the state where the fan reaches 0 RPM.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_telemetry_quiet_only_while_the_table_is_released_and_cool(tmp_path):
    driver, gpu, state, notifier, watchdog, clock = _fan_env(tmp_path)

    # The apply that just happened has not been processed yet: this run has not
    # asserted which side of the gate the table is on, so it claims nothing.
    assert watchdog.telemetry_quiet(gpu) == (False, None)

    driver._model(gpu).junction_c = 30.0
    await watchdog._check_gpu(gpu)  # cool: releases the table to the firmware
    quiet, reason = watchdog.telemetry_quiet(gpu)
    assert quiet is True
    assert reason and "release" in reason and "30" in reason

    driver._model(gpu).junction_c = 40.0
    await watchdog._check_gpu(gpu)  # warm: the configured curve is committed
    assert watchdog.telemetry_quiet(gpu) == (False, None)

    driver._model(gpu).junction_c = 33.0
    await watchdog._check_gpu(gpu)  # inside the hysteresis band: still committed
    assert watchdog.telemetry_quiet(gpu) == (False, None)

    driver._model(gpu).junction_c = 32.0
    await watchdog._check_gpu(gpu)  # at the release point: released again
    quiet, reason = watchdog.telemetry_quiet(gpu)
    assert quiet is True and reason


@pytest.mark.asyncio
async def test_telemetry_quiet_when_no_curve_is_configured(tmp_path):
    """With no configured curve the daemon never commits anything, so a cool
    card is quiet even though no apply ever told this run which side of the
    gate the table is on (measured state of the live card: table released,
    state fan mode auto)."""
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=12)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)
    state = DaemonState(str(tmp_path / "state"))
    watchdog = Watchdog(
        driver,
        state,
        _Notifier(),
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        telemetry_source=_AlwaysSubscribedTelemetrySource(driver),
        guard_config=DaemonConfig(evict_guard=False),
    )

    assert watchdog.telemetry_quiet(gpu) == (False, None), "nothing has been looked at yet"

    driver._model(gpu).junction_c = 30.0
    await watchdog._check_gpu(gpu)
    quiet, reason = watchdog.telemetry_quiet(gpu)
    assert quiet is True and reason
    assert driver.get_state(gpu).fan.mode == "auto", "no curve, so nothing was committed"


@pytest.mark.asyncio
async def test_telemetry_quiet_is_false_while_the_junction_is_unknown(tmp_path):
    """A reading that does not exist is never quiet: with nothing to read the
    gate takes the engaged side, and so does this."""
    driver, gpu, state, notifier, watchdog, clock = _fan_env(tmp_path)

    async def _no_temperature(_gpu):
        return TelemetrySample(
            gpu=gpu,
            ts=0.0,
            awake=True,
            temp_c=TempSample(junction=None, edge=None, memory=None),
            power_w=None,
            fan_rpm=None,
            fan_pwm_pct=None,
            clock_mhz=ClockSample(gfx=None, mem=None),
            busy_pct=0.0,
            vram_used_mb=None,
            voltage_mv=None,
        )

    await watchdog._check_fan_engage(gpu, await _no_temperature(gpu))
    assert watchdog.telemetry_quiet(gpu) == (False, None)


@pytest.mark.asyncio
async def test_fan_control_names_the_side_of_the_gate_this_run_asserted(tmp_path):
    """`fan_control` is the daemon's answer to 'who is driving the fan right
    now', and it is a statement this run has to have made: None until the
    controller has asserted a side, "curve" once the configured curve is
    committed, "firmware" once the table is released. A view keys the
    difference between a stopped fan and an unread one on exactly this."""
    driver, gpu, state, notifier, watchdog, clock = _fan_env(tmp_path)
    assert watchdog.fan_control(gpu) is None, "nothing asserted yet"

    driver._model(gpu).junction_c = 40.0  # above the 35 C gate
    await watchdog._check_gpu(gpu)
    assert watchdog.fan_control(gpu) == FAN_CONTROL_CURVE

    driver._model(gpu).junction_c = 30.0  # at or below 35 - 3 C: released
    await watchdog._check_gpu(gpu)
    assert watchdog.fan_control(gpu) == FAN_CONTROL_FIRMWARE


@pytest.mark.asyncio
async def test_fan_control_is_none_for_a_card_the_controller_never_looked_at(tmp_path):
    """The daemon does not invent the fan's owner for a GPU its controller has
    never evaluated: a view must show that as unknown, not as stopped."""
    driver, gpu, state, notifier, watchdog, clock = _fan_env(tmp_path)
    assert watchdog.fan_control("gpu-that-does-not-exist") is None
    await watchdog._check_fan_engage(gpu, driver.read_telemetry(gpu))
    assert watchdog.fan_control(gpu) in (FAN_CONTROL_CURVE, FAN_CONTROL_FIRMWARE)


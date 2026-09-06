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

import pytest

from daemon.drivers.mock_driver import MockDriver
from daemon.state import DaemonState
from daemon.watchdog import Watchdog
from shared import safety
from shared.protocol import (
    JsonRpcError,
    NOTIFY_STATE_CHANGED,
    NOTIFY_WATCHDOG,
    WATCHDOG_EVENT_RECOVERED,
    WATCHDOG_EVENT_THERMAL_EMERGENCY,
)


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

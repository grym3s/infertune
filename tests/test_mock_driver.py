"""Proves the mock driver (docs/SAFETY.md S6) is a genuinely dynamic model:
temperature rises under a heavy simulated load and falls when the fan pwm
is pinned high, using an injectable wall-clock so the test runs instantly
instead of waiting on real seconds.
"""

from __future__ import annotations

from daemon.drivers.mock_driver import MockDriver


def _driver_with_clock():
    clock = {"t": 0.0}

    def now():
        return clock["t"]

    driver = MockDriver(num_gpus=1, now_fn=now, seed=1)
    gpu = driver.list_gpus()[0].id
    return driver, clock, gpu


def _advance(clock, driver, gpu, seconds: float, step_s: float = 0.5):
    steps = int(seconds / step_s)
    for _ in range(steps):
        clock["t"] += step_s
        driver.read_telemetry(gpu)


def test_temperature_rises_under_heavy_load():
    driver, clock, gpu = _driver_with_clock()
    driver.set_test_load_override(gpu, 100.0)
    # Force low fan so heat wins over cooling.
    driver.set_fan_mode(gpu, "manual", 20)

    start = driver.read_telemetry(gpu)
    assert start.awake is True
    start_temp = start.temp_c.junction

    _advance(clock, driver, gpu, seconds=60.0)

    end = driver.read_telemetry(gpu)
    assert end.temp_c.junction > start_temp
    assert end.power_w > 0
    assert end.busy_pct == 100.0


def test_temperature_falls_with_high_pwm():
    driver, clock, gpu = _driver_with_clock()
    driver.set_test_load_override(gpu, 100.0)
    driver.set_fan_mode(gpu, "manual", 10)
    _advance(clock, driver, gpu, seconds=90.0)
    hot = driver.read_telemetry(gpu).temp_c.junction
    assert hot > 40.0

    # Now switch to heavy cooling with load dropped: pwm 100%, low-but-awake load.
    driver.set_fan_mode(gpu, "manual", 100)
    driver.set_test_load_override(gpu, 25.0)
    _advance(clock, driver, gpu, seconds=90.0)
    cooled = driver.read_telemetry(gpu).temp_c.junction

    assert cooled < hot


def test_load_schedule_varies_over_time_without_override():
    driver, clock, gpu = _driver_with_clock()
    readings = []
    for _ in range(40):
        clock["t"] += 1.0
        readings.append(driver.read_telemetry(gpu).busy_pct)
    # Genuinely dynamic: not every sample is identical.
    assert len(set(readings)) > 1


def test_asleep_after_sustained_idle_and_wakes_on_load():
    driver, clock, gpu = _driver_with_clock()
    driver.set_test_load_override(gpu, 0.0)
    _advance(clock, driver, gpu, seconds=45.0, step_s=1.0)
    asleep_sample = driver.read_telemetry(gpu)
    assert asleep_sample.awake is False
    assert asleep_sample.temp_c.junction is None
    assert asleep_sample.power_w is None

    driver.set_test_load_override(gpu, 90.0)
    clock["t"] += 1.0
    awake_sample = driver.read_telemetry(gpu)
    assert awake_sample.awake is True
    assert awake_sample.temp_c.junction is not None


def test_mutation_out_of_range_restores_snapshot():
    driver, clock, gpu = _driver_with_clock()
    before = driver.get_state(gpu)
    from shared.protocol import JsonRpcError

    try:
        driver.set_voltage_offset(gpu, 50)  # positive: outside the -300..0 hard range
        assert False, "expected OutOfRange"
    except JsonRpcError as exc:
        assert exc.code == 1002
    after = driver.get_state(gpu)
    assert after.voltage_offset_mv == before.voltage_offset_mv


def test_fan_curve_evaluated_when_mode_curve():
    driver, clock, gpu = _driver_with_clock()
    driver.set_fan_curve(gpu, [[30, 20], [50, 40], [90, 90]])
    driver.set_test_load_override(gpu, 100.0)
    _advance(clock, driver, gpu, seconds=30.0)
    sample = driver.read_telemetry(gpu)
    assert sample.fan_pwm_pct is not None
    assert 0.0 <= sample.fan_pwm_pct <= 100.0

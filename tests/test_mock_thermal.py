"""Locks in the retuned thermal model (docs/SAFETY.md S6, W2b card):
realistic climb rate and equilibrium bands under the firmware auto fan
curve, no runaway into the 90+ C emergency zone under the default heavy
load, and a fan curve that visibly responds to junction temperature.

Uses an injected wall clock stepped in fixed increments so results are
deterministic and the test runs instantly instead of waiting on real time.
"""

from __future__ import annotations

from daemon.drivers.mock_driver import MockDriver


def _driver_with_clock(seed: int = 1):
    clock = {"t": 0.0}

    def now():
        return clock["t"]

    driver = MockDriver(num_gpus=1, now_fn=now, seed=seed)
    gpu = driver.list_gpus()[0].id
    return driver, clock, gpu


def _step(clock, driver, gpu, seconds: float, step_s: float = 0.5):
    """Advance the model in fixed dt increments, returning every sample."""
    samples = []
    steps = int(seconds / step_s)
    for _ in range(steps):
        clock["t"] += step_s
        samples.append(driver.read_telemetry(gpu))
    return samples


def test_heavy_load_never_exceeds_90c_with_auto_fan_over_120s():
    driver, clock, gpu = _driver_with_clock()
    driver.set_test_load_override(gpu, 100.0)  # pin to the heavy phase
    assert driver.get_state(gpu).fan.mode == "auto"

    samples = _step(clock, driver, gpu, seconds=120.0)

    temps = [s.temp_c.junction for s in samples]
    assert all(t is not None for t in temps)
    assert max(temps) < 90.0, f"junction exceeded 90C under auto fan: max={max(temps)}"
    # And it actually climbed off ambient, i.e. the model is dynamic.
    assert temps[-1] > temps[0]


def test_heavy_load_climbs_roughly_1p5_to_2c_per_second_from_idle():
    driver, clock, gpu = _driver_with_clock()
    driver.set_test_load_override(gpu, 100.0)

    start = driver.read_telemetry(gpu).temp_c.junction
    samples = _step(clock, driver, gpu, seconds=2.0, step_s=0.5)
    end = samples[-1].temp_c.junction

    rate = (end - start) / 2.0
    assert 1.0 <= rate <= 2.5, f"unexpected initial climb rate {rate:.2f} C/s"


def test_heavy_load_auto_fan_equilibrium_band():
    driver, clock, gpu = _driver_with_clock()
    driver.set_test_load_override(gpu, 100.0)

    samples = _step(clock, driver, gpu, seconds=600.0)  # settle well past 120s

    eq = samples[-1].temp_c.junction
    assert 78.0 <= eq <= 87.0, f"heavy+auto equilibrium out of band: {eq}"
    assert eq < 90.0


def test_heavy_load_full_fan_equilibrium_band():
    driver, clock, gpu = _driver_with_clock()
    driver.set_test_load_override(gpu, 100.0)
    driver.set_fan_mode(gpu, "manual", 100)

    samples = _step(clock, driver, gpu, seconds=600.0)

    eq = samples[-1].temp_c.junction
    assert 60.0 <= eq <= 72.0, f"heavy+100pct-fan equilibrium out of band: {eq}"


def test_idle_auto_fan_equilibrium_band():
    driver, clock, gpu = _driver_with_clock()
    driver.set_test_load_override(gpu, 2.0)  # ~idle floor power draw
    model = driver._model(gpu)

    # The idle load level (~2%) is below IDLE_LOAD_THRESHOLD_PCT, which
    # would normally trip runtime-PM suspend after IDLE_SUSPEND_S; keep the
    # model awake here since this test targets the thermal equilibrium, not
    # runtime-PM behaviour (that's covered by test_mock_driver.py).
    steps = int(600.0 / 0.5)
    eq = None
    for _ in range(steps):
        clock["t"] += 0.5
        model.last_active_ts = clock["t"]
        model.awake = True
        eq = driver.read_telemetry(gpu).temp_c.junction

    assert 38.0 <= eq <= 47.0, f"idle equilibrium out of band: {eq}"


def test_auto_fan_pwm_and_rpm_rise_with_temperature():
    driver, clock, gpu = _driver_with_clock()
    driver.set_test_load_override(gpu, 100.0)

    samples = _step(clock, driver, gpu, seconds=120.0, step_s=2.0)

    pwms = [s.fan_pwm_pct for s in samples]
    rpms = [s.fan_rpm for s in samples]
    temps = [s.temp_c.junction for s in samples]

    assert all(p is not None for p in pwms)
    assert all(r is not None for r in rpms)

    # As junction temp climbs, pwm (and thus rpm) trend upward. Compare the
    # start of the run against the end rather than requiring strict
    # monotonicity, since telemetry has small injected noise.
    assert temps[-1] > temps[0]
    assert pwms[-1] > pwms[0] + 10, f"pwm did not visibly respond to rising temp: {pwms[0]} -> {pwms[-1]}"
    assert rpms[-1] > rpms[0] + 100, f"rpm did not visibly respond to rising temp: {rpms[0]} -> {rpms[-1]}"

    # pwm/rpm track temperature reasonably closely: sort by temp and check
    # the pwm at the hottest sample is not lower than at the coolest.
    coolest_idx = min(range(len(temps)), key=lambda i: temps[i])
    hottest_idx = max(range(len(temps)), key=lambda i: temps[i])
    assert pwms[hottest_idx] > pwms[coolest_idx]


def test_thermal_emergency_still_reachable_via_direct_model_injection():
    """The watchdog test seam (tests/test_watchdog.py) forces an emergency
    by writing junction_c directly on the internal model; confirm that seam
    still exists and produces a value the emergency threshold recognizes,
    independent of the retuned heat/cool coefficients."""
    driver, clock, gpu = _driver_with_clock()
    driver._model(gpu).junction_c = 96.0
    sample = driver.read_telemetry(gpu)
    assert sample.temp_c.junction >= 95.0

"""Fake-binding tests for daemon.drivers.win_adlx.WinAdlxDriver.

The real ADLX ctypes plumbing (`_CtypesAdlxBinding`) cannot execute off
Windows without amdadlx64.dll and a real dGPU. These tests monkeypatch
`win_adlx._load_binding` with `FakeAdlxBinding`, a pure-Python object that
implements the same `AdlxBinding` shape and records every call, so
`WinAdlxDriver`'s discovery, telemetry mapping, mutation call-sequence +
read-back + restore-on-failure, error mapping, and not-on-windows/no-dll
behaviour are all exercised for real.
"""

from __future__ import annotations

import copy

import pytest

from daemon.drivers import win_adlx as w
from daemon.drivers.win_adlx import DriverError, Unsupported
from shared import safety
from shared.protocol import FAN_MODE_AUTO, FAN_MODE_CURVE, FAN_MODE_MANUAL


# ---------------------------------------------------------------------------
# adlx_call(): the single ADLX_RESULT -> exception mapping site
# ---------------------------------------------------------------------------


def test_adlx_call_ok_passthrough():
    assert w.adlx_call(w.ADLX_OK, "ctx") == w.ADLX_OK


def test_adlx_call_not_supported_raises_unsupported():
    with pytest.raises(Unsupported, match="ctx.*not supported.*ADLX_NOT_SUPPORTED"):
        w.adlx_call(w.ADLX_NOT_SUPPORTED, "ctx")


@pytest.mark.parametrize(
    "code",
    [w.ADLX_FAIL, w.ADLX_INVALID_ARGS, w.ADLX_TERMINATED, w.ADLX_GPU_INACTIVE, w.ADLX_ADL_INIT_ERROR],
)
def test_adlx_call_other_errors_raise_driver_error(code):
    with pytest.raises(DriverError) as exc_info:
        w.adlx_call(code, "IADLXFoo::Bar")
    assert "IADLXFoo::Bar" in str(exc_info.value)
    assert exc_info.value.detail == w._ADLX_RESULT_NAMES[code]


def test_adlx_call_unknown_code_still_raises_driver_error():
    with pytest.raises(DriverError, match="ADLX_RESULT\\(999\\)"):
        w.adlx_call(999, "ctx")


# ---------------------------------------------------------------------------
# Fake binding
# ---------------------------------------------------------------------------


class FakeAdlxBinding:
    """Implements the AdlxBinding protocol with in-memory state and records
    every call for assertion."""

    def __init__(self):
        self.calls: list[tuple[str, tuple]] = []
        self._gpus = {
            "0": {
                "native": "0",
                "vendor_id": "0x1002",
                "device_id": "0x7550",
                "subsystem_id": "0x1234",
                "name": "AMD Radeon RX 9700 XT",
                "unique_id": "0",
                "vram_mb": 16384,
                "driver_path": r"C:\Windows\System32\DriverStore\FileRepository\u0417.inf_amd64_abc",
            }
        }
        self._ranges = {
            "0": {
                "power_cap_w": (150.0, 350.0, 260.0),
                "voltage_offset_mv": (-300.0, 0.0),
                "clock_offset_mhz": (-200.0, 300.0),
                "fan_pwm_pct": (0.0, 100.0),
                "fan_temp_c": (0.0, 110.0),
                "fan_points": 6,
            }
        }
        self._power_cap = {"0": 260.0}
        self._voltage = {"0": 0}
        self._clock = {"0": 0}
        self._fan_curve = {"0": [[30.0, 20.0], [50.0, 35.0], [65.0, 50.0], [75.0, 65.0], [85.0, 80.0], [95.0, 100.0]]}
        self._metrics = {
            "0": {
                "junction_c": 68.5,
                "edge_c": 61.0,
                "memory_c": 71.0,
                "power_w": 210.3,
                "fan_rpm": 1420.0,
                "gfx_mhz": 2450.0,
                "mem_mhz": 1250.0,
                "busy_pct": 42.0,
                "vram_used_mb": 4096.0,
                "voltage_mv": 950.0,
            }
        }
        self.fail_next_set_power = False
        self.fail_next_set_voltage = False
        self.fail_next_set_clock = False
        self.fail_next_set_fan_curve = False

    def full_version(self) -> str:
        self.calls.append(("full_version", ()))
        return "1.4.2.0"

    def enumerate_gpus(self):
        self.calls.append(("enumerate_gpus", ()))
        return [dict(g) for g in self._gpus.values()]

    def get_ranges(self, native):
        self.calls.append(("get_ranges", (native,)))
        return dict(self._ranges[native])

    def get_metrics(self, native):
        self.calls.append(("get_metrics", (native,)))
        return dict(self._metrics[native])

    def get_power_cap_w(self, native):
        self.calls.append(("get_power_cap_w", (native,)))
        return self._power_cap[native]

    def set_power_cap_w(self, native, watts):
        self.calls.append(("set_power_cap_w", (native, watts)))
        if self.fail_next_set_power:
            self.fail_next_set_power = False
            raise DriverError("simulated power write failure")
        self._power_cap[native] = watts

    def get_voltage_offset_mv(self, native):
        self.calls.append(("get_voltage_offset_mv", (native,)))
        return self._voltage[native]

    def set_voltage_offset_mv(self, native, mv):
        self.calls.append(("set_voltage_offset_mv", (native, mv)))
        if self.fail_next_set_voltage:
            self.fail_next_set_voltage = False
            raise DriverError("simulated voltage write failure")
        self._voltage[native] = mv

    def get_clock_offset_mhz(self, native):
        self.calls.append(("get_clock_offset_mhz", (native,)))
        return self._clock[native]

    def set_clock_offset_mhz(self, native, mhz):
        self.calls.append(("set_clock_offset_mhz", (native, mhz)))
        if self.fail_next_set_clock:
            self.fail_next_set_clock = False
            raise DriverError("simulated clock write failure")
        self._clock[native] = mhz

    def get_fan_curve(self, native):
        self.calls.append(("get_fan_curve", (native,)))
        return copy.deepcopy(self._fan_curve[native])

    def set_fan_curve(self, native, points):
        self.calls.append(("set_fan_curve", (native, copy.deepcopy(points))))
        if self.fail_next_set_fan_curve:
            self.fail_next_set_fan_curve = False
            raise DriverError("simulated fan curve write failure")
        count = self._ranges[native]["fan_points"]
        if len(points) > count:
            raise Unsupported(f"this GPU supports at most {count} fan curve points, got {len(points)}")
        self._fan_curve[native] = w._map_points_to_states(points, count)

    def reset_to_factory(self, native):
        self.calls.append(("reset_to_factory", (native,)))
        self._power_cap[native] = self._ranges[native]["power_cap_w"][2]
        self._voltage[native] = 0
        self._clock[native] = 0
        lo, hi = self._ranges[native]["fan_temp_c"]
        count = self._ranges[native]["fan_points"]
        self._fan_curve[native] = [[lo + i * (hi - lo) / (count - 1), 0.0] for i in range(count)]


@pytest.fixture
def fake_binding(monkeypatch):
    binding = FakeAdlxBinding()
    monkeypatch.setattr(w, "_load_binding", lambda: binding)
    return binding


@pytest.fixture
def driver(fake_binding):
    return w.WinAdlxDriver()


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def test_list_gpus_maps_fake_binding(driver):
    gpus = driver.list_gpus()
    assert len(gpus) == 1
    g = gpus[0]
    assert g.id == "0"
    assert g.name == "AMD Radeon RX 9700 XT"
    assert g.vendor_id == "0x1002"
    assert g.device_id == "0x7550"
    assert g.subsystem == "0x1234"
    assert g.driver == "adlx"
    assert g.vram_mb == 16384
    assert g.supports.power_cap is True
    assert g.supports.voltage_offset is True
    assert g.supports.clock_offset is True
    assert g.supports.fan_control is True
    assert g.supports.runtime_pm is False


def test_list_gpus_empty_when_no_gpus(monkeypatch):
    binding = FakeAdlxBinding()
    binding._gpus = {}
    monkeypatch.setattr(w, "_load_binding", lambda: binding)
    driver = w.WinAdlxDriver()
    assert driver.list_gpus() == []


def test_list_gpus_marks_capabilities_unsupported_when_ranges_missing(monkeypatch):
    binding = FakeAdlxBinding()
    binding._ranges["0"] = {
        "power_cap_w": None,
        "voltage_offset_mv": None,
        "clock_offset_mhz": None,
        "fan_pwm_pct": (0.0, 100.0),
        "fan_temp_c": (0.0, 110.0),
        "fan_points": 0,
    }
    monkeypatch.setattr(w, "_load_binding", lambda: binding)
    driver = w.WinAdlxDriver()
    g = driver.list_gpus()[0]
    assert g.supports.power_cap is False
    assert g.supports.voltage_offset is False
    assert g.supports.clock_offset is False
    assert g.supports.fan_control is False


def test_get_limits_maps_ranges(driver):
    limits = driver.get_limits("0")
    assert limits.gpu == "0"
    assert (limits.power_cap_w.min, limits.power_cap_w.max, limits.power_cap_w.default) == (150.0, 350.0, 260.0)
    assert (limits.voltage_offset_mv.min, limits.voltage_offset_mv.max) == (-300.0, 0.0)
    assert (limits.clock_offset_mhz.min, limits.clock_offset_mhz.max) == (-200.0, 300.0)
    assert (limits.fan_pwm_pct.min, limits.fan_pwm_pct.max) == (0.0, 100.0)
    assert limits.temp_c.emergency == safety.THERMAL_EMERGENCY_JUNCTION_C


def test_lookup_unknown_gpu_raises_driver_error(driver):
    with pytest.raises(DriverError, match="unknown gpu id"):
        driver.get_state("does-not-exist")


# ---------------------------------------------------------------------------
# Telemetry mapping
# ---------------------------------------------------------------------------


def test_get_telemetry_maps_all_fields(driver):
    sample = driver.read_telemetry("0")
    assert sample.gpu == "0"
    assert sample.awake is True
    assert sample.temp_c.junction == 68.5
    assert sample.temp_c.edge == 61.0
    assert sample.temp_c.memory == 71.0
    assert sample.power_w == 210.3
    assert sample.fan_rpm == 1420.0
    assert sample.clock_mhz.gfx == 2450.0
    assert sample.clock_mhz.mem == 1250.0
    assert sample.busy_pct == 42.0
    assert sample.vram_used_mb == 4096.0
    assert sample.voltage_mv == 950.0
    # fan_pwm_pct comes from the current fan curve's top state (auto/curve mode)
    assert sample.fan_pwm_pct == 100.0


def test_get_telemetry_fan_pwm_reflects_manual_flat_curve(fake_binding, driver):
    driver.set_fan_mode("0", "manual", pwm_pct=55)
    sample = driver.read_telemetry("0")
    assert sample.fan_pwm_pct == 55.0


# ---------------------------------------------------------------------------
# get_state
# ---------------------------------------------------------------------------


def test_get_state_reports_stock_true_before_any_mutation(driver):
    state = driver.get_state("0")
    assert state.power_cap_w == 260.0
    assert state.voltage_offset_mv == 0
    assert state.clock_offset_mhz == 0
    assert state.fan.mode == FAN_MODE_AUTO
    assert state.stock is True


def test_get_state_reports_stock_false_after_voltage_mutation(fake_binding, driver):
    driver.set_voltage_offset("0", -50)
    state = driver.get_state("0")
    assert state.stock is False
    assert state.voltage_offset_mv == -50


def test_get_state_reports_stock_false_after_power_cap_mutation(fake_binding, driver):
    driver.set_power_cap("0", 300.0)
    state = driver.get_state("0")
    assert state.stock is False
    assert state.power_cap_w == 300.0


# ---------------------------------------------------------------------------
# Mutations: call sequence + read-back
# ---------------------------------------------------------------------------


def test_set_power_cap_validates_snapshots_writes_reads_back(fake_binding, driver):
    state = driver.set_power_cap("0", 300.0)
    assert state.power_cap_w == 300.0
    names = [c[0] for c in fake_binding.calls]
    assert "get_ranges" in names
    assert names.index("get_power_cap_w") < names.index("set_power_cap_w")
    assert "get_fan_curve" in names[-2:]  # read-back via get_state, which reads every field


def test_set_power_cap_out_of_range_rejected_before_any_write(fake_binding, driver):
    with pytest.raises(Exception):  # JsonRpcError from shared.safety
        driver.set_power_cap("0", 999.0)
    assert not any(c[0] == "set_power_cap_w" for c in fake_binding.calls)
    assert fake_binding._power_cap["0"] == 260.0


def test_set_power_cap_restores_snapshot_on_write_failure(fake_binding, driver):
    fake_binding.fail_next_set_power = True
    with pytest.raises(DriverError):
        driver.set_power_cap("0", 300.0)
    # restore-on-failure: the driver wrote the snapshot value back.
    write_calls = [c for c in fake_binding.calls if c[0] == "set_power_cap_w"]
    assert len(write_calls) == 2
    assert write_calls[0][1] == ("0", 300.0)
    assert write_calls[1][1] == ("0", 260.0)  # restored snapshot
    assert fake_binding._power_cap["0"] == 260.0


def test_set_power_cap_unsupported_when_no_range(monkeypatch):
    binding = FakeAdlxBinding()
    binding._ranges["0"]["power_cap_w"] = None
    monkeypatch.setattr(w, "_load_binding", lambda: binding)
    driver = w.WinAdlxDriver()
    with pytest.raises(Unsupported):
        driver.set_power_cap("0", 200.0)


def test_set_voltage_offset_sequence_and_restore_on_failure(fake_binding, driver):
    state = driver.set_voltage_offset("0", -100)
    assert state.voltage_offset_mv == -100

    fake_binding.fail_next_set_voltage = True
    with pytest.raises(DriverError):
        driver.set_voltage_offset("0", -200)
    write_calls = [c for c in fake_binding.calls if c[0] == "set_voltage_offset_mv"]
    assert write_calls[-2][1] == ("0", -200)
    assert write_calls[-1][1] == ("0", -100)  # restored to the prior applied value
    assert fake_binding._voltage["0"] == -100


def test_set_voltage_offset_out_of_hard_limit_rejected(fake_binding, driver):
    with pytest.raises(Exception):
        driver.set_voltage_offset("0", 50)  # above hard ceiling of 0 mV
    assert not any(c[0] == "set_voltage_offset_mv" for c in fake_binding.calls)


def test_set_clock_offset_sequence_and_restore_on_failure(fake_binding, driver):
    state = driver.set_clock_offset("0", 150)
    assert state.clock_offset_mhz == 150

    fake_binding.fail_next_set_clock = True
    with pytest.raises(DriverError):
        driver.set_clock_offset("0", 250)
    write_calls = [c for c in fake_binding.calls if c[0] == "set_clock_offset_mhz"]
    assert write_calls[-2][1] == ("0", 250)
    assert write_calls[-1][1] == ("0", 150)
    assert fake_binding._clock["0"] == 150


def test_set_clock_offset_unsupported_when_no_range(monkeypatch):
    binding = FakeAdlxBinding()
    binding._ranges["0"]["clock_offset_mhz"] = None
    monkeypatch.setattr(w, "_load_binding", lambda: binding)
    driver = w.WinAdlxDriver()
    with pytest.raises(Unsupported):
        driver.set_clock_offset("0", 50)


# ---------------------------------------------------------------------------
# Fan mode / curve
# ---------------------------------------------------------------------------


def test_set_fan_mode_manual_writes_flat_curve(fake_binding, driver):
    state = driver.set_fan_mode("0", "manual", pwm_pct=40)
    assert state.fan.mode == FAN_MODE_MANUAL
    assert state.fan.pwm_pct == 40
    written = fake_binding._fan_curve["0"]
    assert all(pwm == 40.0 for _temp, pwm in written)


def test_set_fan_mode_manual_requires_pwm_pct(fake_binding, driver):
    with pytest.raises(DriverError, match="requires pwm_pct"):
        driver.set_fan_mode("0", "manual")


def test_set_fan_mode_manual_enforces_hot_floor(fake_binding, driver):
    # junction/hot-floor validation happens through shared.safety directly;
    # a pwm below the 20% floor is only rejected when a temp is supplied,
    # which set_fan_mode does not have here, but out-of-hard-bounds (>100
    # or <0) must always be rejected.
    with pytest.raises(Exception):
        driver.set_fan_mode("0", "manual", pwm_pct=150)


def test_set_fan_mode_auto_resets_to_factory(fake_binding, driver):
    driver.set_fan_mode("0", "manual", pwm_pct=40)
    state = driver.set_fan_mode("0", "auto")
    assert state.fan.mode == FAN_MODE_AUTO
    assert any(c[0] == "reset_to_factory" for c in fake_binding.calls)


def test_set_fan_mode_auto_preserves_voltage_power_and_clock_offsets(fake_binding, driver):
    # ADLX's only "hand fan back to firmware" call is ResetToFactory, which
    # also resets power/voltage/clock tuning as a side effect. set_fan_mode
    # must only affect the fan (docs/PROTOCOL.md): the driver has to
    # snapshot and re-apply the other domains around the reset.
    driver.set_power_cap("0", 300.0)
    driver.set_voltage_offset("0", -100)
    driver.set_clock_offset("0", 150)
    state = driver.set_fan_mode("0", "auto")
    assert state.fan.mode == FAN_MODE_AUTO
    assert state.power_cap_w == 300.0
    assert state.voltage_offset_mv == -100
    assert state.clock_offset_mhz == 150
    assert fake_binding._power_cap["0"] == 300.0
    assert fake_binding._voltage["0"] == -100
    assert fake_binding._clock["0"] == 150


def test_set_fan_mode_unknown_mode_rejected(fake_binding, driver):
    with pytest.raises(DriverError, match="unknown fan mode"):
        driver.set_fan_mode("0", "bogus")


def test_set_fan_curve_identity_when_point_count_matches_hardware(fake_binding, driver):
    points = [[30, 20], [45, 30], [60, 45], [75, 60], [85, 80], [95, 100]]
    state = driver.set_fan_curve("0", points)
    assert state.fan.mode == FAN_MODE_CURVE
    assert state.fan.curve == [[float(t), float(p)] for t, p in points]


def test_set_fan_curve_maps_fewer_points_onto_hardware_states(fake_binding, driver):
    points = [[30, 20], [95, 100]]
    driver.set_fan_curve("0", points)
    written = fake_binding._fan_curve["0"]
    assert len(written) == 6  # fake hardware has 6 fan states
    assert written[0] == [30.0, 20.0]
    assert written[-1] == [95.0, 100.0]


def test_set_fan_curve_too_many_points_raises_unsupported(fake_binding, driver):
    points = [[10.0 * i, 10.0 * i] for i in range(1, 9)]  # 8 points, hw has 6
    with pytest.raises(Unsupported, match="at most 6"):
        driver.set_fan_curve("0", points)


def test_set_fan_curve_rejects_invalid_curve_before_any_write(fake_binding, driver):
    # only 1 point: shared.safety.validate_fan_curve requires >= 2
    with pytest.raises(Exception):
        driver.set_fan_curve("0", [[50, 50]])
    assert not any(c[0] == "set_fan_curve" for c in fake_binding.calls)


def test_set_fan_curve_restores_snapshot_on_write_failure(fake_binding, driver):
    original = copy.deepcopy(fake_binding._fan_curve["0"])
    fake_binding.fail_next_set_fan_curve = True
    with pytest.raises(DriverError):
        driver.set_fan_curve("0", [[30, 20], [95, 100]])
    write_calls = [c for c in fake_binding.calls if c[0] == "set_fan_curve"]
    assert len(write_calls) == 2  # failed attempt + restore
    assert fake_binding._fan_curve["0"] == original


# ---------------------------------------------------------------------------
# reset_defaults
# ---------------------------------------------------------------------------


def test_reset_defaults_calls_reset_to_factory_and_reads_back_stock_state(fake_binding, driver):
    driver.set_voltage_offset("0", -80)
    driver.set_fan_mode("0", "manual", pwm_pct=60)
    state = driver.reset_defaults("0")
    assert state.stock is True
    assert state.voltage_offset_mv == 0
    assert state.fan.mode == FAN_MODE_AUTO
    assert fake_binding._power_cap["0"] == 260.0


# ---------------------------------------------------------------------------
# Not-on-Windows / no-DLL behaviour
# ---------------------------------------------------------------------------


def test_load_binding_raises_unsupported_off_windows(monkeypatch):
    monkeypatch.setattr(w._platform, "system", lambda: "Linux")
    with pytest.raises(Unsupported, match=w.DLL_NAME):
        w._load_binding()


def test_load_binding_raises_unsupported_when_dll_missing(monkeypatch):
    monkeypatch.setattr(w._platform, "system", lambda: "Windows")
    monkeypatch.setattr(w, "_find_dll", lambda: None)
    with pytest.raises(Unsupported, match=w.DLL_NAME):
        w._load_binding()


def test_driver_list_gpus_empty_and_methods_unsupported_without_dll(monkeypatch):
    def failing_loader():
        raise Unsupported(f"{w.DLL_NAME} not found in System32 or the AMD driver store")

    monkeypatch.setattr(w, "_load_binding", failing_loader)
    driver = w.WinAdlxDriver()
    assert driver.list_gpus() == []
    for method, args in [
        ("get_limits", ("0",)),
        ("get_state", ("0",)),
        ("read_telemetry", ("0",)),
        ("is_awake", ("0",)),
        ("set_power_cap", ("0", 200.0)),
        ("set_voltage_offset", ("0", -50)),
        ("set_clock_offset", ("0", 50)),
        ("set_fan_mode", ("0", "manual", 50)),
        ("set_fan_curve", ("0", [[30, 20], [90, 80]])),
        ("reset_defaults", ("0",)),
    ]:
        with pytest.raises(Unsupported, match=w.DLL_NAME):
            getattr(driver, method)(*args)


def test_binding_load_failure_is_cached_not_retried_every_call(monkeypatch):
    call_count = 0

    def failing_loader():
        nonlocal call_count
        call_count += 1
        raise Unsupported(f"{w.DLL_NAME} not found")

    monkeypatch.setattr(w, "_load_binding", failing_loader)
    driver = w.WinAdlxDriver()
    driver.list_gpus()
    with pytest.raises(Unsupported):
        driver.get_state("0")
    with pytest.raises(Unsupported):
        driver.get_state("0")
    assert call_count == 1


# ---------------------------------------------------------------------------
# Fan point mapping helper
# ---------------------------------------------------------------------------


def test_map_points_to_states_identity():
    points = [[10.0, 0.0], [20.0, 50.0]]
    assert w._map_points_to_states(points, 2) == points


def test_map_points_to_states_expands_to_more_states():
    points = [[10.0, 0.0], [90.0, 100.0]]
    mapped = w._map_points_to_states(points, 4)
    assert len(mapped) == 4
    assert mapped[0] == [10.0, 0.0]
    assert mapped[-1] == [90.0, 100.0]
    # non-decreasing pwm preserved
    pwms = [p[1] for p in mapped]
    assert pwms == sorted(pwms)


# ---------------------------------------------------------------------------
# Windows beta capability and unavailable-value reporting
# ---------------------------------------------------------------------------


def test_missing_dll_discovery_has_a_reason(monkeypatch):
    def missing():
        raise FileNotFoundError(w.DLL_NAME)

    monkeypatch.setattr(w, "_load_binding", missing)
    capability = w.discover_adlx_capability()
    assert capability.supported is False
    assert w.DLL_NAME in capability.reason


def test_driver_binding_capability_reuses_loaded_adlx(fake_binding, driver, monkeypatch):
    driver.list_gpus()

    def unexpected_second_load():
        raise AssertionError("ADLX must not initialize a second time")

    monkeypatch.setattr(w, "_load_binding", unexpected_second_load)
    capability = driver.binding_capability()
    assert capability.supported is True
    assert capability.reason is None


def test_dll_dependency_load_error_keeps_discovery_empty_with_reason(monkeypatch):
    def broken_loader():
        raise OSError("dependent runtime DLL missing")

    monkeypatch.setattr(w, "_load_binding", broken_loader)
    driver = w.WinAdlxDriver()
    assert driver.list_gpus() == []
    capability = driver.binding_capability()
    assert capability.supported is False
    assert "dependent runtime DLL missing" in capability.reason


def test_capabilities_keep_telemetry_when_fan_and_power_are_unsupported(fake_binding, driver):
    fake_binding._ranges["0"]["power_cap_w"] = None
    fake_binding._ranges["0"]["fan_points"] = 0
    capabilities = driver.get_capabilities("0")
    assert capabilities["telemetry"] == {"supported": True, "reason": None}
    assert capabilities["voltage"] == {"supported": True, "reason": None}
    assert capabilities["power"]["supported"] is False
    assert "power" in capabilities["power"]["reason"].lower()
    assert capabilities["fan"]["supported"] is False
    assert "fan" in capabilities["fan"]["reason"].lower()


def test_unsupported_ranges_are_null_with_reasons_not_zero(fake_binding, driver):
    fake_binding._ranges["0"]["power_cap_w"] = None
    fake_binding._ranges["0"]["voltage_offset_mv"] = None
    fake_binding._ranges["0"]["clock_offset_mhz"] = None
    limits = driver.get_limits("0")
    assert limits.power_cap_w.min is None
    assert limits.power_cap_w.max is None
    assert limits.voltage_offset_mv.min is None
    assert limits.voltage_offset_mv.max is None
    assert limits.clock_offset_mhz is None
    assert "power_cap_w" in limits.unknown_reasons
    assert "voltage_offset_mv" in limits.unknown_reasons
    assert "clock_offset_mhz" in limits.unknown_reasons


def test_missing_tuning_service_keeps_gpu_and_telemetry(fake_binding, driver, monkeypatch):
    def unsupported_ranges(native):
        raise Unsupported("ADLX tuning service unavailable")

    monkeypatch.setattr(fake_binding, "get_ranges", unsupported_ranges)
    gpu = driver.list_gpus()[0]
    assert gpu.supports.power_cap is False
    assert gpu.supports.fan_control is False
    assert driver.read_telemetry("0").power_w == 210.3
    capabilities = driver.get_capabilities("0")
    assert capabilities["telemetry"]["supported"] is True
    assert capabilities["power"]["supported"] is False
    assert "tuning service unavailable" in capabilities["power"]["reason"]


def test_unsupported_read_back_remains_unknown_not_zero(fake_binding, driver, monkeypatch):
    monkeypatch.setattr(fake_binding, "get_power_cap_w", lambda native: None)
    monkeypatch.setattr(fake_binding, "get_voltage_offset_mv", lambda native: None)
    state = driver.get_state("0")
    assert state.power_cap_w is None
    assert state.voltage_offset_mv is None
    assert state.stock is False


def test_telemetry_failure_does_not_hide_supported_tuning(fake_binding, driver, monkeypatch):
    def unsupported_metrics(native):
        raise Unsupported("ADLX metrics unavailable")

    monkeypatch.setattr(fake_binding, "get_metrics", unsupported_metrics)
    capabilities = driver.get_capabilities("0")
    assert capabilities["telemetry"] == {
        "supported": False, "reason": "ADLX metrics unavailable",
    }
    assert capabilities["power"] == {"supported": True, "reason": None}


def test_capability_does_not_claim_power_write_when_read_back_is_unavailable(fake_binding, driver, monkeypatch):
    def unreadable_power(native):
        raise Unsupported("ADLX power read-back unavailable")

    monkeypatch.setattr(fake_binding, "get_power_cap_w", unreadable_power)
    capabilities = driver.get_capabilities("0")
    assert capabilities["power"] == {
        "supported": False, "reason": "ADLX power read-back unavailable",
    }
    assert capabilities["telemetry"]["supported"] is True
    assert capabilities["voltage"]["supported"] is True


def test_native_binding_missing_tuning_service_has_unknown_ranges():
    binding = object.__new__(w._CtypesAdlxBinding)
    binding._tuning = None
    ranges = binding.get_ranges(object())
    assert ranges["power_cap_w"] is None
    assert ranges["fan_pwm_pct"] is None
    assert "tuning service" in ranges["range_reasons"]["power_cap_w"].lower()


def test_native_binding_missing_monitoring_service_reports_unsupported():
    binding = object.__new__(w._CtypesAdlxBinding)
    binding._perf = None
    with pytest.raises(Unsupported, match="monitoring service"):
        binding.get_metrics(object())


def test_native_binding_one_unsupported_range_does_not_hide_other_domains(monkeypatch):
    binding = object.__new__(w._CtypesAdlxBinding)
    binding._tuning = object()
    monkeypatch.setattr(binding, "_manual_power", lambda native: (_ for _ in ()).throw(Unsupported("power unavailable")))
    monkeypatch.setattr(binding, "_manual_gfx", lambda native: None)
    monkeypatch.setattr(binding, "_manual_fan", lambda native: None)
    ranges = binding.get_ranges(object())
    assert ranges["power_cap_w"] is None
    assert ranges["range_reasons"]["power_cap_w"] == "power unavailable"
    assert ranges["fan_points"] == 0

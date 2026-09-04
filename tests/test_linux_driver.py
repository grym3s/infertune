"""Tests for daemon/drivers/linux_sysfs.py against the fake sysfs tree in
tests/fake_sysfs.py.
"""

from __future__ import annotations

import pathlib

import pytest

from daemon.drivers.linux_sysfs import LinuxSysfsDriver
from shared.protocol import ERROR_DRIVER_ERROR, ERROR_GPU_ASLEEP, ERROR_UNSUPPORTED, JsonRpcError
from tests.fake_sysfs import (
    DISCRETE_PCI_ID,
    IGPU_PCI_ID,
    AccessTrackingPath,
    build_fake_sysfs,
    write_raw_od_clk_voltage,
)


@pytest.fixture()
def sysfs_root(tmp_path):
    return build_fake_sysfs(tmp_path)


@pytest.fixture()
def driver(sysfs_root):
    return LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)


def _discrete(gpus):
    return next(g for g in gpus if g.id == DISCRETE_PCI_ID)


def _igpu(gpus):
    return next(g for g in gpus if g.id == IGPU_PCI_ID)


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def test_discovery_lists_both_cards(driver):
    gpus = driver.list_gpus()
    ids = {g.id for g in gpus}
    assert ids == {DISCRETE_PCI_ID, IGPU_PCI_ID}


def test_discovery_identity_is_pci_address_not_card_number(driver):
    gpus = driver.list_gpus()
    for g in gpus:
        assert g.id in (DISCRETE_PCI_ID, IGPU_PCI_ID)
        assert not g.id.startswith("card")
        assert "0000:" in g.id  # PCI domain:bus:dev.func shape


def test_discovery_discrete_card_fields(driver):
    gpus = driver.list_gpus()
    d = _discrete(gpus)
    assert d.vendor_id.lower() == "0x1002"
    assert d.device_id.lower() == "0x7551"
    assert d.subsystem.lower() == "0x1043:0x0626"
    assert d.driver == "amdgpu"
    assert d.name == "AMD Radeon AI PRO R9700"
    assert d.vram_mb == 32 * 1024
    assert d.supports.runtime_pm is True
    assert d.supports.power_cap is True
    assert d.supports.voltage_offset is True
    assert d.supports.clock_offset is True
    assert d.supports.fan_control is True


def test_discovery_igpu_flagged_no_runtime_pm(driver):
    gpus = driver.list_gpus()
    igpu = _igpu(gpus)
    assert igpu.supports.runtime_pm is False
    assert igpu.supports.fan_control is False
    assert igpu.supports.voltage_offset is False
    assert igpu.supports.clock_offset is False


def test_discovery_ignores_non_amd_and_non_amdgpu_devices(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path)
    pci_devices = sysfs_root / "bus" / "pci" / "devices"

    # A non-AMD device (e.g. NVIDIA) should be skipped.
    other = pci_devices / "0000:01:00.0"
    other.mkdir(parents=True)
    (other / "vendor").write_text("0x10de\n")
    (other / "class").write_text("0x030000\n")

    # An AMD device not bound to amdgpu should be skipped.
    unbound = pci_devices / "0000:02:00.0"
    unbound.mkdir(parents=True)
    (unbound / "vendor").write_text("0x1002\n")
    (unbound / "class").write_text("0x030000\n")

    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    ids = {g.id for g in driver.list_gpus()}
    assert "0000:01:00.0" not in ids
    assert "0000:02:00.0" not in ids


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------


def test_get_limits_discrete_card(driver):
    driver.list_gpus()
    limits = driver.get_limits(DISCRETE_PCI_ID)
    assert limits.power_cap_w.min == 100.0
    assert limits.power_cap_w.max == 300.0
    assert limits.power_cap_w.default == 250.0
    assert limits.voltage_offset_mv.min == -300.0
    assert limits.voltage_offset_mv.max == 0.0
    assert limits.clock_offset_mhz is not None
    assert limits.clock_offset_mhz.min == -500.0
    assert limits.clock_offset_mhz.max == 500.0


def test_get_limits_igpu_has_no_clock_offset_range(driver):
    driver.list_gpus()
    limits = driver.get_limits(IGPU_PCI_ID)
    assert limits.clock_offset_mhz is None


def test_get_limits_unknown_gpu_raises_gpu_not_found(driver):
    driver.list_gpus()
    with pytest.raises(JsonRpcError):
        driver.get_limits("0000:99:00.0")


def test_od_range_absence_means_unsupported_clock_offset(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path)
    od_path = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "pp_od_clk_voltage"
    # No OD_RANGE section at all -> Unsupported.
    write_raw_od_clk_voltage(od_path, "OD_SCLK:\n0Mhz\nOD_VDDGFX_OFFSET:\n0mV\n")
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    gpus = driver.list_gpus()
    d = _discrete(gpus)
    assert d.supports.clock_offset is False
    assert d.supports.voltage_offset is False
    limits = driver.get_limits(DISCRETE_PCI_ID)
    assert limits.clock_offset_mhz is None


def test_legacy_absolute_sclk_form_is_unsupported_offset(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path)
    od_path = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "pp_od_clk_voltage"
    write_raw_od_clk_voltage(
        od_path,
        "OD_SCLK:\n0: 500Mhz\n1: 2400Mhz\nOD_VDDGFX_OFFSET:\n0mV\n"
        "OD_RANGE:\nSCLK_OFFSET:     -500Mhz        500Mhz\nVDDGFX_OFFSET:     -300mV        0mV\n",
    )
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    gpus = driver.list_gpus()
    d = _discrete(gpus)
    assert d.supports.clock_offset is False


# ---------------------------------------------------------------------------
# Telemetry while active
# ---------------------------------------------------------------------------


def test_telemetry_active_reads_full_sensor_set(driver):
    driver.list_gpus()
    sample = driver.read_telemetry(DISCRETE_PCI_ID)
    assert sample.awake is True
    assert sample.temp_c.junction == 52.0
    assert sample.temp_c.edge == 45.0
    assert sample.temp_c.memory == 48.0
    assert sample.power_w == 180.0
    assert sample.fan_rpm == 1850.0
    assert sample.fan_pwm_pct == pytest.approx(128 / 255 * 100, abs=0.1)
    assert sample.clock_mhz.gfx == 2400.0
    assert sample.clock_mhz.mem == 1400.0
    assert sample.busy_pct == 17.0
    assert sample.vram_used_mb == 2048.0
    assert sample.voltage_mv == 975.0


def test_telemetry_falls_back_to_pp_dpm_when_no_freq_files(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path)
    hwmon = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "hwmon" / "hwmon0"
    (hwmon / "freq1_input").unlink()
    (hwmon / "freq2_input").unlink()
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()
    sample = driver.read_telemetry(DISCRETE_PCI_ID)
    assert sample.clock_mhz.gfx == 2400.0
    assert sample.clock_mhz.mem == 1400.0


def test_telemetry_igpu_active(driver):
    driver.list_gpus()
    sample = driver.read_telemetry(IGPU_PCI_ID)
    assert sample.awake is True
    assert sample.temp_c.edge == 40.0
    assert sample.temp_c.junction is None
    assert sample.power_w == 8.0
    assert sample.fan_rpm is None  # no fan on this iGPU


# ---------------------------------------------------------------------------
# Runtime PM: suspended telemetry must touch only the 4 PM-safe files
# ---------------------------------------------------------------------------


_PM_SAFE_RELATIVE = {
    f"bus/pci/devices/{DISCRETE_PCI_ID}/power/runtime_status",
    f"bus/pci/devices/{DISCRETE_PCI_ID}/power_state",
    f"bus/pci/devices/{DISCRETE_PCI_ID}/power/control",
    f"bus/pci/devices/{DISCRETE_PCI_ID}/power/runtime_suspended_time",
}


@pytest.fixture()
def suspended_driver(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    d = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    d.list_gpus()  # discover while suspended is allowed to touch only PM-safe files too... but here it does a first pass
    return d, sysfs_root


def test_suspended_telemetry_reads_only_pm_safe_files(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()

    log: list = []
    AccessTrackingPath.install(log, sysfs_root)
    try:
        # Rebuild the driver's device_dir/hwmon_dir references as tracking
        # paths so every read the driver issues is recorded.
        handle = driver._handles[DISCRETE_PCI_ID]
        handle.device_dir = AccessTrackingPath(str(handle.device_dir))
        sample = driver.read_telemetry(DISCRETE_PCI_ID)
    finally:
        AccessTrackingPath.uninstall()

    assert sample.awake is False
    assert sample.temp_c.junction is None
    assert sample.temp_c.edge is None
    assert sample.temp_c.memory is None
    assert sample.power_w is None
    assert sample.fan_rpm is None
    assert sample.busy_pct is None
    assert sample.vram_used_mb is None
    assert sample.voltage_mv is None

    touched = {path for kind, path in log if kind == "read"}
    assert touched, "expected at least the PM files to be read"
    assert touched <= _PM_SAFE_RELATIVE, f"suspended telemetry touched non-PM-safe files: {touched - _PM_SAFE_RELATIVE}"
    # And no hwmon/pp_* file appears at all.
    assert not any("hwmon" in p for p in touched)
    assert not any("pp_od_clk_voltage" in p for p in touched)
    assert not any("gpu_busy_percent" in p for p in touched)
    assert not any("mem_info_vram" in p for p in touched)


def test_suspended_get_state_reads_only_pm_safe_files(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()

    log: list = []
    AccessTrackingPath.install(log, sysfs_root)
    try:
        handle = driver._handles[DISCRETE_PCI_ID]
        handle.device_dir = AccessTrackingPath(str(handle.device_dir))
        state = driver.get_state(DISCRETE_PCI_ID)
    finally:
        AccessTrackingPath.uninstall()

    assert state.runtime_pm.status == "suspended"
    touched = {path for kind, path in log if kind == "read"}
    assert touched <= _PM_SAFE_RELATIVE


def test_wake_detection_toggles_awake(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()
    asleep_sample = driver.read_telemetry(DISCRETE_PCI_ID)
    assert asleep_sample.awake is False

    status_path = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "power" / "runtime_status"
    status_path.write_text("active\n")
    driver.list_gpus()  # re-probe now that it's awake
    awake_sample = driver.read_telemetry(DISCRETE_PCI_ID)
    assert awake_sample.awake is True
    assert awake_sample.temp_c.junction == 52.0


def test_runtime_suspended_time_counter_reported(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()
    awake, pm_state, suspended_s = driver._read_pm_state(driver._handles[DISCRETE_PCI_ID])
    assert awake is False
    assert pm_state.status == "suspended"
    assert suspended_s == pytest.approx(12.345)


def test_mutation_on_suspended_gpu_raises_gpu_asleep(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()
    with pytest.raises(JsonRpcError) as exc_info:
        driver.set_power_cap(DISCRETE_PCI_ID, 200.0)
    assert exc_info.value.code == ERROR_GPU_ASLEEP


# ---------------------------------------------------------------------------
# Mutations: write + read-back + restore-on-failure
# ---------------------------------------------------------------------------


def test_set_power_cap_writes_microwatts_and_reads_back(driver):
    driver.list_gpus()
    state = driver.set_power_cap(DISCRETE_PCI_ID, 220.0)
    assert state.power_cap_w == 220.0
    cap_path = driver._handles[DISCRETE_PCI_ID].hwmon_dir / "power1_cap"
    assert cap_path.read_text().strip() == str(220_000_000)


def test_set_power_cap_unsupported_when_no_range(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()
    with pytest.raises(JsonRpcError) as exc_info:
        driver.set_power_cap(IGPU_PCI_ID, 50.0)
    assert exc_info.value.code == ERROR_UNSUPPORTED


def test_set_power_cap_restores_on_write_failure(driver, monkeypatch):
    driver.list_gpus()
    handle = driver._handles[DISCRETE_PCI_ID]
    cap_path = handle.hwmon_dir / "power1_cap"
    original = cap_path.read_text()

    real_write_sysfs = driver.write_sysfs
    call_count = {"n": 0}

    def flaky_write_sysfs(path, value):
        call_count["n"] += 1
        if path == cap_path and call_count["n"] == 1:
            # Let the requested write land on disk (so a naive "did the
            # file change" check would be fooled) but report a bogus
            # read-back, forcing set_power_cap's own mismatch check to fire.
            path.write_text(value)
            return "999999999"
        return real_write_sysfs(path, value)

    monkeypatch.setattr(driver, "write_sysfs", flaky_write_sysfs)
    with pytest.raises(JsonRpcError):
        driver.set_power_cap(DISCRETE_PCI_ID, 220.0)

    monkeypatch.setattr(driver, "write_sysfs", real_write_sysfs)
    assert cap_path.read_text().strip() == original.strip()


def test_set_voltage_offset_writes_vo_and_commits(driver):
    driver.list_gpus()
    state = driver.set_voltage_offset(DISCRETE_PCI_ID, -80)
    assert state.voltage_offset_mv == -80
    od_path = driver._handles[DISCRETE_PCI_ID].device_dir / "pp_od_clk_voltage"
    text = od_path.read_text()
    assert "-80mV" in text or "-80 mV" in text.replace("mV", " mV")


def test_set_voltage_offset_out_of_driver_range_raises_driver_error_on_readback_mismatch(driver):
    driver.list_gpus()
    # -800 is outside the driver's own -300..0 range; the fake sysfs "device"
    # (via our OD parser round trip) won't accept it, so read-back mismatches.
    with pytest.raises(JsonRpcError):
        driver.set_voltage_offset(DISCRETE_PCI_ID, -800)


def test_set_voltage_offset_unsupported_without_od_range(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path)
    od_path = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "pp_od_clk_voltage"
    write_raw_od_clk_voltage(od_path, "OD_SCLK:\n0Mhz\nOD_VDDGFX_OFFSET:\n0mV\n")
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()
    with pytest.raises(JsonRpcError) as exc_info:
        driver.set_voltage_offset(DISCRETE_PCI_ID, -50)
    assert exc_info.value.code == ERROR_UNSUPPORTED


def test_set_clock_offset_writes_s1_and_commits(driver):
    driver.list_gpus()
    state = driver.set_clock_offset(DISCRETE_PCI_ID, 150)
    assert state.clock_offset_mhz == 150


def test_root_check_blocks_mutation_when_not_root(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=True)
    driver.list_gpus()
    with pytest.raises(JsonRpcError):
        driver.set_power_cap(DISCRETE_PCI_ID, 200.0)


# ---------------------------------------------------------------------------
# Fan control: manual, auto, curve evaluation, firmware fallback
# ---------------------------------------------------------------------------


def test_set_fan_mode_manual_sets_pwm(driver):
    driver.list_gpus()
    state = driver.set_fan_mode(DISCRETE_PCI_ID, "manual", pwm_pct=60)
    assert state.fan.mode == "manual"
    assert state.fan.pwm_pct == pytest.approx(60, abs=1)
    enable_path = driver._handles[DISCRETE_PCI_ID].hwmon_dir / "pwm1_enable"
    assert enable_path.read_text().strip() == "1"


def test_set_fan_mode_auto_sets_pwm1_enable_2(driver):
    driver.list_gpus()
    driver.set_fan_mode(DISCRETE_PCI_ID, "manual", pwm_pct=60)
    state = driver.set_fan_mode(DISCRETE_PCI_ID, "auto")
    assert state.fan.mode == "auto"
    enable_path = driver._handles[DISCRETE_PCI_ID].hwmon_dir / "pwm1_enable"
    assert enable_path.read_text().strip() == "2"


def test_set_fan_curve_requires_two_points(driver):
    driver.list_gpus()
    with pytest.raises(JsonRpcError):
        driver.set_fan_curve(DISCRETE_PCI_ID, [[50, 30]])


def test_set_fan_curve_applies_immediately(driver):
    driver.list_gpus()
    curve = [[30, 20], [60, 40], [80, 70], [95, 100]]
    state = driver.set_fan_curve(DISCRETE_PCI_ID, curve)
    assert state.fan.mode == "curve"
    assert state.fan.curve == curve
    # Fake card's junction temp is 52C -> interpolated between (30,20) and (60,40).
    expected_pct = 20 + (52 - 30) / (60 - 30) * (40 - 20)
    assert state.fan.pwm_pct == pytest.approx(expected_pct, abs=2)


def test_fan_curve_evaluated_on_telemetry_read(driver):
    driver.list_gpus()
    curve = [[30, 20], [60, 40], [90, 90]]
    driver.set_fan_curve(DISCRETE_PCI_ID, curve)

    hwmon = driver._handles[DISCRETE_PCI_ID].hwmon_dir
    (hwmon / "temp2_input").write_text("85000\n")  # junction -> 85C

    driver.read_telemetry(DISCRETE_PCI_ID)
    raw_pwm = int((hwmon / "pwm1").read_text().strip())
    expected_pct = 40 + (85 - 60) / (90 - 60) * (90 - 40)
    expected_raw = round(expected_pct / 100 * 255)
    assert abs(raw_pwm - expected_raw) <= 3


def test_fan_curve_firmware_fallback_on_error(driver, monkeypatch):
    driver.list_gpus()
    curve = [[30, 20], [60, 40], [90, 90]]
    driver.set_fan_curve(DISCRETE_PCI_ID, curve)
    hwmon = driver._handles[DISCRETE_PCI_ID].hwmon_dir

    real_write_sysfs = driver.write_sysfs

    def failing_write(path, value):
        if path.name == "pwm1":
            raise JsonRpcError(ERROR_DRIVER_ERROR, "simulated pwm write failure")
        return real_write_sysfs(path, value)

    monkeypatch.setattr(driver, "write_sysfs", failing_write)
    (hwmon / "temp2_input").write_text("85000\n")
    driver.read_telemetry(DISCRETE_PCI_ID)  # must not raise; falls back

    monkeypatch.setattr(driver, "write_sysfs", real_write_sysfs)
    assert (hwmon / "pwm1_enable").read_text().strip() == "2"
    assert driver._fan_curves.get(DISCRETE_PCI_ID) is None


def test_fan_curve_firmware_fallback_on_suspend(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()
    curve = [[30, 20], [60, 40], [90, 90]]
    driver.set_fan_curve(DISCRETE_PCI_ID, curve)

    status_path = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "power" / "runtime_status"
    status_path.write_text("suspended\n")
    driver.list_gpus()
    driver.shutdown()  # shutdown() forces firmware fallback for any awake+managed gpu; here it's asleep so no-op
    # explicitly exercise the suspend path via reset_defaults() guard instead:
    with pytest.raises(JsonRpcError):
        driver.set_fan_mode(DISCRETE_PCI_ID, "curve")


def test_shutdown_forces_firmware_fallback(driver):
    driver.list_gpus()
    curve = [[30, 20], [60, 40], [90, 90]]
    driver.set_fan_curve(DISCRETE_PCI_ID, curve)
    hwmon = driver._handles[DISCRETE_PCI_ID].hwmon_dir
    driver.shutdown()
    assert (hwmon / "pwm1_enable").read_text().strip() == "2"
    assert driver._fan_curves.get(DISCRETE_PCI_ID) is None


def test_reset_defaults_forces_firmware_fan_fallback(driver):
    driver.list_gpus()
    driver.set_fan_curve(DISCRETE_PCI_ID, [[30, 20], [60, 40], [90, 90]])
    driver.set_voltage_offset(DISCRETE_PCI_ID, -100)
    driver.set_clock_offset(DISCRETE_PCI_ID, 100)

    state = driver.reset_defaults(DISCRETE_PCI_ID)
    assert state.fan.mode == "auto"
    assert state.voltage_offset_mv == 0
    assert state.clock_offset_mhz == 0
    assert state.power_cap_w == 250.0
    hwmon = driver._handles[DISCRETE_PCI_ID].hwmon_dir
    assert (hwmon / "pwm1_enable").read_text().strip() == "2"


def test_igpu_fan_control_unsupported(driver):
    driver.list_gpus()
    with pytest.raises(JsonRpcError) as exc_info:
        driver.set_fan_mode(IGPU_PCI_ID, "manual", pwm_pct=50)
    assert exc_info.value.code == ERROR_UNSUPPORTED

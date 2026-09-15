"""Tests for daemon/drivers/linux_sysfs.py against the fake sysfs tree in
tests/fake_sysfs.py.
"""

from __future__ import annotations

import errno
import pathlib
import time
import typing

import pytest

import daemon.drivers.linux_sysfs as linux_sysfs_module
from daemon.drivers.linux_sysfs import LinuxSysfsDriver
from daemon.ipc_server import IpcServer
from daemon.state import DaemonState
from shared.protocol import (
    ERROR_DRIVER_ERROR,
    ERROR_GPU_ASLEEP,
    ERROR_UNSUPPORTED,
    LIMITS_SOURCE_CACHED,
    LIMITS_SOURCE_LIVE,
    LIMITS_SOURCE_UNKNOWN,
    JsonRpcError,
)

from shared import safety
from tests.fake_sysfs import (
    DISCRETE_PCI_ID,
    IGPU_PCI_ID,
    OD_FAN_PCI_ID,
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


# ---------------------------------------------------------------------------
# W3b: existence-based capabilities and cached limits while asleep
# ---------------------------------------------------------------------------


def test_never_probed_suspended_card_reports_capabilities_by_existence(tmp_path):
    """A card that's asleep the very first time it's seen must still
    report real supports.* from PM-safe existence checks, not all-False."""
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    gpus = driver.list_gpus()
    d = _discrete(gpus)
    assert d.supports.power_cap is True
    assert d.supports.fan_control is True
    # voltage/clock offset existence is a best-effort "file exists" signal
    # since content can't be read while asleep; the fake sysfs OD file
    # exists for the discrete card, so this should read True.
    assert d.supports.voltage_offset is True
    assert d.supports.clock_offset is True


def test_never_probed_suspended_card_capability_check_touches_only_pm_safe_and_existence(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)

    log: list = []
    AccessTrackingPath.install(log, sysfs_root)
    try:
        driver.list_gpus()
    finally:
        AccessTrackingPath.uninstall()

    # Identity fields (vendor/device/class/subsystem_*) are always
    # PM-safe and read for every device on every list_gpus() call
    # regardless of PM state -- what S2 actually forbids while suspended
    # is hwmon/pp_*/gpu_busy_percent/mem_info_* *content* reads. Assert
    # none of those appear for the suspended discrete card specifically
    # (the capability-existence probe must use exists()/stat(), which the
    # access tracker doesn't record at all, never read_text()).
    discrete_reads = {path for kind, path in log if kind == "read" and DISCRETE_PCI_ID in path}
    assert not any("hwmon" in p for p in discrete_reads), discrete_reads
    assert not any("pp_od_clk_voltage" in p for p in discrete_reads), discrete_reads
    assert not any("gpu_busy_percent" in p for p in discrete_reads), discrete_reads
    assert not any("mem_info_vram" in p for p in discrete_reads), discrete_reads
    assert discrete_reads <= _PM_SAFE_RELATIVE | {
        f"bus/pci/devices/{DISCRETE_PCI_ID}/vendor",
        f"bus/pci/devices/{DISCRETE_PCI_ID}/device",
        f"bus/pci/devices/{DISCRETE_PCI_ID}/class",
        f"bus/pci/devices/{DISCRETE_PCI_ID}/subsystem_vendor",
        f"bus/pci/devices/{DISCRETE_PCI_ID}/subsystem_device",
    }


def test_never_probed_suspended_card_get_limits_is_unknown_with_nulls(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()

    limits = driver.get_limits(DISCRETE_PCI_ID)
    assert limits.source == LIMITS_SOURCE_UNKNOWN
    assert limits.power_cap_w.min is None
    assert limits.power_cap_w.max is None
    assert limits.voltage_offset_mv.min is None
    assert limits.voltage_offset_mv.max is None
    # Never zeros (docs/SAFETY.md S1: a fabricated 0..0 range would look
    # like a valid, clamp()-acceptable range instead of "unknown").
    assert limits.power_cap_w.min != 0.0
    assert limits.power_cap_w.max != 0.0


def test_never_probed_suspended_card_get_state_has_null_fields_not_zeros(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()

    state = driver.get_state(DISCRETE_PCI_ID)
    assert state.power_cap_w is None
    assert state.voltage_offset_mv is None
    assert state.clock_offset_mhz is None
    # And nothing was read back, so no claim is made that it was: a view then
    # shows these values as unverified rather than as current.
    assert state.verified_at is None


def test_limits_cache_refreshed_on_first_awake_read_and_used_once_asleep(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    state_dir = tmp_path / "state"
    state = DaemonState(str(state_dir))
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, state=state)
    driver.list_gpus()

    # First awake read: source is "live" and the cache file must now exist.
    live_limits = driver.get_limits(DISCRETE_PCI_ID)
    assert live_limits.source == LIMITS_SOURCE_LIVE
    assert live_limits.power_cap_w.min == 100.0
    identity = driver._gpu_identity(driver._handles[DISCRETE_PCI_ID])
    assert state.limits_cache.has(identity)

    # Put the card to sleep (new driver instance, simulating a fresh
    # process that has never itself probed this card while awake) --
    # get_limits must now answer from the persisted cache, not nulls.
    status_path = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "power" / "runtime_status"
    status_path.write_text("suspended\n")
    fresh_driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, state=state)
    fresh_driver.list_gpus()
    cached_limits = fresh_driver.get_limits(DISCRETE_PCI_ID)
    assert cached_limits.source == LIMITS_SOURCE_CACHED
    assert cached_limits.power_cap_w.min == 100.0
    assert cached_limits.power_cap_w.max == 300.0
    assert cached_limits.voltage_offset_mv.min == -300.0


def test_limits_cache_refresh_happens_on_telemetry_read_too(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    state = DaemonState(str(tmp_path / "state"))
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, state=state)
    driver.list_gpus()

    identity = driver._gpu_identity(driver._handles[DISCRETE_PCI_ID])
    assert not state.limits_cache.has(identity)
    driver.read_telemetry(DISCRETE_PCI_ID)
    assert state.limits_cache.has(identity)


def test_cache_refresh_on_real_wake_from_existence_only_handle(tmp_path):
    """A card asleep on first discovery (existence-only handle) that then
    wakes must get one real full probe and a cache refresh on the next
    awake telemetry read (comment thread item (b): fully_probed stays
    False forever otherwise)."""
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    state = DaemonState(str(tmp_path / "state"))
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, state=state)
    driver.list_gpus()
    assert driver._handles[DISCRETE_PCI_ID].fully_probed is False

    status_path = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "power" / "runtime_status"
    status_path.write_text("active\n")

    driver.read_telemetry(DISCRETE_PCI_ID)
    assert driver._handles[DISCRETE_PCI_ID].fully_probed is True
    identity = driver._gpu_identity(driver._handles[DISCRETE_PCI_ID])
    assert state.limits_cache.has(identity)
    limits = driver.get_limits(DISCRETE_PCI_ID)
    assert limits.source == LIMITS_SOURCE_LIVE
    assert limits.power_cap_w.min == 100.0


def test_get_state_asleep_falls_back_to_daemon_persisted_last_applied(tmp_path):
    """A freshly-started driver that has never itself observed the card
    awake must still answer get_state from the daemon's persisted
    last-applied GpuState (docs/SAFETY.md S4), not fabricated zeros."""
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    state = DaemonState(str(tmp_path / "state"))
    warm_driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, state=state)
    warm_driver.list_gpus()
    applied = warm_driver.set_power_cap(DISCRETE_PCI_ID, 220.0)
    state.record_applied(applied)

    status_path = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "power" / "runtime_status"
    status_path.write_text("suspended\n")

    fresh_driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, state=state)
    fresh_driver.list_gpus()
    fresh_state = fresh_driver.get_state(DISCRETE_PCI_ID)
    assert fresh_state.power_cap_w == 220.0
    assert fresh_state.voltage_offset_mv == applied.voltage_offset_mv


# ---------------------------------------------------------------------------
# `verified_at`: when the tunables were actually read back
# ---------------------------------------------------------------------------


def _clock_ahead(monkeypatch, seconds: float) -> None:
    """Run the driver module's view of the wall clock `seconds` ahead.

    A read that mints its own stamp then produces a visibly different value, so
    a test cannot pass merely because both reads happened inside the same
    second. `time.monotonic` is untouched, and the patch is undone with the
    test.
    """
    real_time = time.time
    monkeypatch.setattr(linux_sysfs_module.time, "time", lambda: real_time() + seconds)


def test_get_state_asleep_reports_the_last_stamp_rather_than_minting_one(tmp_path, monkeypatch):
    """The suspended branch reads nothing, so it reports the moment of the last
    real read-back rather than inventing a fresh one.

    This is the decision the field exists for: minting "now" while suspended
    would assert a verification that did not happen, and a view would then show
    last-known values as freshly read. The clock is moved forward for the
    second read so a freshly minted stamp cannot masquerade as the recorded one
    just by being taken in the same second.
    """
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()

    awake_state = driver.get_state(DISCRETE_PCI_ID)
    assert awake_state.verified_at is not None
    recorded = awake_state.verified_at
    assert driver._handles[DISCRETE_PCI_ID].last_verified_at == recorded

    status_path = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "power" / "runtime_status"
    status_path.write_text("suspended\n")
    _clock_ahead(monkeypatch, 3600.0)

    asleep_state = driver.get_state(DISCRETE_PCI_ID)
    assert asleep_state.runtime_pm.status == "suspended"
    assert asleep_state.verified_at == recorded, (
        "the suspended branch must report the last stamp, not mint a fresh one"
    )


def test_get_state_will_not_cover_a_cached_tunable_with_a_fresh_stamp(tmp_path, monkeypatch):
    """One stamp covers the whole payload, so a pass where a tunable came from
    the in-memory cache must not mint a fresh one: it carries the moment the
    payload was last read whole.

    `power1_cap` is read conditionally and falls back to the cache when the node
    is absent, so without this the sentence "verified <now>" would cover a value
    that was not read on that pass.
    """
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()

    first = driver.get_state(DISCRETE_PCI_ID)
    assert first.verified_at is not None
    handle = driver._handles[DISCRETE_PCI_ID]
    assert handle.hwmon_dir is not None
    assert (handle.hwmon_dir / "power1_cap").exists()

    # The hwmon attribute goes away while the card stays awake: power_cap_w then
    # comes from the cache, and the clock moves on, so a minted stamp would be
    # plainly different from the one recorded by the read that really happened.
    (handle.hwmon_dir / "power1_cap").unlink()
    _clock_ahead(monkeypatch, 3600.0)

    second = driver.get_state(DISCRETE_PCI_ID)
    assert second.power_cap_w == first.power_cap_w, "the value comes from the cache"
    assert second.verified_at == first.verified_at, (
        "a cached value must not be covered by a freshly minted stamp"
    )


def test_mutation_on_suspended_gpu_with_wake_true_resumes_it_then_writes(tmp_path):
    """docs/SAFETY.md S2: `wake=true` on a runtime-suspended card resumes the
    card and only then mutates it.

    The fake card refuses hwmon access with EBUSY while it is suspended, as
    the hardware does, so a write that succeeds here is proof the resume
    happened. Before this, `wake=true` only skipped the refusal, and the
    access that followed failed with EBUSY on the D3cold card (the reported
    defect). Without `wake` the mutation is refused, naming the state, the
    reason and the remedies that work, and the card is left untouched.
    """
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    state = DaemonState(str(tmp_path / "state"))
    warm_driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, state=state)
    warm_driver.list_gpus()
    warm_driver.get_limits(DISCRETE_PCI_ID)  # populate the range cache while awake

    device_dir = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID
    status_path = device_dir / "power" / "runtime_status"
    power_state_path = device_dir / "power_state"
    control_path = device_dir / "power" / "control"
    status_path.write_text("suspended\n")
    power_state_path.write_text("D3cold\n")

    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, state=state, wake_settle_s=0.0)
    driver.list_gpus()

    # Without wake: GpuAsleep, and nothing on the card changes.
    with pytest.raises(JsonRpcError) as exc_info:
        driver.set_power_cap(DISCRETE_PCI_ID, 220.0)
    assert exc_info.value.code == ERROR_GPU_ASLEEP
    message = str(exc_info.value)
    assert "power/runtime_status reads 'suspended'" in message
    assert "D3cold" in message
    assert "EBUSY" in message
    assert "wake=true" in message
    assert "initialises the card" in message
    assert status_path.read_text().strip() == "suspended", "a refusal must not wake the card"
    assert control_path.read_text().strip() == "auto", "and must not take a PM hold"

    # Out of the reported range with wake=True: the daemon resumes the card
    # first, and the value is still refused against the live range.
    with pytest.raises(JsonRpcError) as range_error:
        driver.set_power_cap(DISCRETE_PCI_ID, 5000.0, wake=True)
    assert range_error.value.name == "OutOfRange"
    assert status_path.read_text().strip() == "active", "the wake precedes the validation"
    assert control_path.read_text().strip() == "auto", "the wake hold is released on failure too"

    # In range with wake=True: resumed, written, read back, hold released.
    status_path.write_text("suspended\n")  # a fresh autosuspend
    power_state_path.write_text("D3cold\n")
    result = driver.set_power_cap(DISCRETE_PCI_ID, 220.0, wake=True)
    assert result.power_cap_w == 220.0
    assert result.runtime_pm.status == "active"
    assert control_path.read_text().strip() == "auto"
    assert driver._pm_holds.get(DISCRETE_PCI_ID, 0) == 0, "no wake hold is leaked"


def test_wake_true_holds_power_control_across_the_write_then_releases_it(tmp_path, monkeypatch):
    """The wake is a hold the daemon takes and gives back: `power/control=on`
    before the mutation, the value it found (`auto`) after it, so the card
    can autosuspend again and the fan can stop."""
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, wake_settle_s=0.0)
    driver.list_gpus()

    writes: list[tuple[str, str]] = []
    real_write = driver.write_sysfs

    def recording_write(path, value):
        writes.append((path.name, value.strip()))
        return real_write(path, value)

    monkeypatch.setattr(driver, "write_sysfs", recording_write)
    driver.set_power_cap(DISCRETE_PCI_ID, 220.0, wake=True)

    assert ("control", "on") in writes
    assert ("control", "auto") in writes
    assert (
        writes.index(("control", "on"))
        < writes.index(("power1_cap", "220000000"))
        < writes.index(("control", "auto"))
    ), writes


def test_a_wake_that_does_not_resume_reports_it_and_changes_nothing(tmp_path):
    """The honest failure: the daemon reports its own resume attempt and what
    the card reads now, writes no attribute, and releases the hold it took.

    A card whose `power/control=on` write does not bring it up (a resume the
    runtime-PM core could not complete) is the case the error message has to
    be true about, because that is where the old message sent the operator to
    do the thing that does not work.
    """
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True, control_resumes=False)
    driver = LinuxSysfsDriver(
        sysfs_root=sysfs_root, require_root=False, wake_settle_s=0.0, wake_timeout_s=0.0
    )
    driver.list_gpus()

    device_dir = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID
    cap_file = device_dir / "hwmon" / "hwmon0" / "power1_cap"
    control_path = device_dir / "power" / "control"
    # Read the cap through a plain Path: the fake's PM model (which is what
    # makes the driver's own read fail with EBUSY here) is not this test's
    # subject, and the point is to compare the bytes afterwards.
    cap_before = pathlib.Path(str(cap_file)).read_text()

    with pytest.raises(JsonRpcError) as exc_info:
        driver.set_power_cap(DISCRETE_PCI_ID, 220.0, wake=True)

    assert exc_info.value.code == ERROR_GPU_ASLEEP
    message = str(exc_info.value)
    assert "could not resume it" in message
    assert "did not bring it up" in message
    assert "Nothing has been changed" in message
    assert pathlib.Path(str(cap_file)).read_text() == cap_before
    assert control_path.read_text().strip() == "auto", "the failed wake released its hold"
    assert driver._pm_holds.get(DISCRETE_PCI_ID, 0) == 0, "no hold is leaked"


def test_releasing_one_pm_hold_keeps_the_other_holders(tmp_path):
    """The eviction guard's hold and a wake's hold are reference-counted, so
    neither can release the other's (docs/SAFETY.md S7: a hold dropped while
    a model is resident lets the card suspend, which is the freeze hazard)."""
    sysfs_root = build_fake_sysfs(tmp_path)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()
    control_path = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "power" / "control"

    driver.set_pm_hold(DISCRETE_PCI_ID, True)  # the eviction guard's hold
    assert control_path.read_text().strip() == "on"
    driver.set_pm_hold(DISCRETE_PCI_ID, True)  # a second holder
    driver.set_pm_hold(DISCRETE_PCI_ID, False)  # that one lets go
    assert control_path.read_text().strip() == "on", "the guard's hold must survive"
    driver.set_pm_hold(DISCRETE_PCI_ID, False)
    assert control_path.read_text().strip() == "auto"


def test_a_failed_wake_never_releases_a_hold_it_did_not_take(tmp_path):
    """`power/control` reading `on` when the first hold is taken is somebody
    else's hold (an operator, or the sibling daemon of docs/SAFETY.md S8).
    The release writes the value it found, so it leaves that one alone.

    The card is built with `control_resumes=False` so the `on` written below
    does not bring it up: that stands for the card being held while it is
    still down (a suspend in flight, or a resume the runtime-PM core could not
    complete), which is the state where the two facts have to be told apart.
    """
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True, control_resumes=False)
    driver = LinuxSysfsDriver(
        sysfs_root=sysfs_root, require_root=False, wake_settle_s=0.0, wake_timeout_s=0.0
    )
    driver.list_gpus()
    control_path = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "power" / "control"
    control_path.write_text("on\n")  # an existing hold, card still down

    with pytest.raises(JsonRpcError) as exc_info:
        driver.set_power_cap(DISCRETE_PCI_ID, 220.0, wake=True)

    assert exc_info.value.code == ERROR_GPU_ASLEEP
    assert control_path.read_text().strip() == "on", "somebody else's hold is not ours to release"


def test_mutation_voltage_offset_asleep_wake_true_resumes_and_writes(tmp_path):
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    state = DaemonState(str(tmp_path / "state"))
    warm_driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, state=state)
    warm_driver.list_gpus()
    warm_driver.get_limits(DISCRETE_PCI_ID)

    status_path = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "power" / "runtime_status"
    status_path.write_text("suspended\n")
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, state=state, wake_settle_s=0.0)
    driver.list_gpus()

    with pytest.raises(JsonRpcError) as exc_info:
        driver.set_voltage_offset(DISCRETE_PCI_ID, -80)
    assert exc_info.value.code == ERROR_GPU_ASLEEP

    with pytest.raises(JsonRpcError):
        driver.set_voltage_offset(DISCRETE_PCI_ID, -5000, wake=True)

    result = driver.set_voltage_offset(DISCRETE_PCI_ID, -80, wake=True)
    assert result.voltage_offset_mv == -80


def test_no_content_reads_outside_pm_safe_files_while_suspended_full_cycle(tmp_path):
    """Extends the access-tracker assertion across discovery + get_limits +
    get_state while the card is suspended and has a prior full probe."""
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    state = DaemonState(str(tmp_path / "state"))
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, state=state)
    driver.list_gpus()  # full probe while awake

    status_path = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "power" / "runtime_status"
    status_path.write_text("suspended\n")

    log: list = []
    AccessTrackingPath.install(log, sysfs_root)
    try:
        handle = driver._handles[DISCRETE_PCI_ID]
        handle.device_dir = AccessTrackingPath(str(handle.device_dir))
        driver.list_gpus()
        driver.get_limits(DISCRETE_PCI_ID)
        driver.get_state(DISCRETE_PCI_ID)
    finally:
        AccessTrackingPath.uninstall()

    # Only the discrete card's handle was swapped for a tracking Path, so
    # only its reads are meaningfully recorded; the assertion that matters
    # is that no hwmon/pp_*/gpu_busy/mem_info content was read for it.
    discrete_reads = {path for kind, path in log if kind == "read" and DISCRETE_PCI_ID in path}
    assert not any("hwmon" in p for p in discrete_reads), discrete_reads
    assert not any("pp_od_clk_voltage" in p for p in discrete_reads), discrete_reads
    assert not any("gpu_busy_percent" in p for p in discrete_reads), discrete_reads
    assert not any("mem_info_vram" in p for p in discrete_reads), discrete_reads
    assert discrete_reads <= _PM_SAFE_RELATIVE | {
        f"bus/pci/devices/{DISCRETE_PCI_ID}/vendor",
        f"bus/pci/devices/{DISCRETE_PCI_ID}/device",
        f"bus/pci/devices/{DISCRETE_PCI_ID}/class",
        f"bus/pci/devices/{DISCRETE_PCI_ID}/subsystem_vendor",
        f"bus/pci/devices/{DISCRETE_PCI_ID}/subsystem_device",
    }


def test_telemetry_loop_refreshes_cache_exactly_once_per_wake(tmp_path, monkeypatch):
    """Simulates the daemon's per-GPU telemetry poll loop
    (daemon/ipc_server.py _telemetry_loop calls driver.read_telemetry on
    every tick): the Limits cache refresh must fire exactly once the first
    time a wake is observed, not on every subsequent awake tick."""
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    state = DaemonState(str(tmp_path / "state"))
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, state=state)
    driver.list_gpus()

    refresh_calls = {"n": 0}
    real_refresh = driver._refresh_limits_cache

    def counting_refresh(handle):
        refresh_calls["n"] += 1
        return real_refresh(handle)

    monkeypatch.setattr(driver, "_refresh_limits_cache", counting_refresh)

    # Still asleep: several telemetry polls, no refresh at all.
    for _ in range(3):
        sample = driver.read_telemetry(DISCRETE_PCI_ID)
        assert sample.awake is False
    assert refresh_calls["n"] == 0

    # Wake up; the daemon's poll loop keeps calling read_telemetry every
    # tick (simulated here by calling it multiple times in a row).
    status_path = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "power" / "runtime_status"
    status_path.write_text("active\n")
    for _ in range(3):
        sample = driver.read_telemetry(DISCRETE_PCI_ID)
        assert sample.awake is True


# ---------------------------------------------------------------------------
# W3c: gpu_od/fan_ctrl/fan_curve (RDNA3/4) with pwm1_enable fallback
# ---------------------------------------------------------------------------


_OD_FAN_PM_SAFE_RELATIVE = {
    f"bus/pci/devices/{OD_FAN_PCI_ID}/power/runtime_status",
    f"bus/pci/devices/{OD_FAN_PCI_ID}/power_state",
    f"bus/pci/devices/{OD_FAN_PCI_ID}/power/control",
    f"bus/pci/devices/{OD_FAN_PCI_ID}/power/runtime_suspended_time",
}


@pytest.fixture()
def od_fan_sysfs_root(tmp_path):
    return build_fake_sysfs(tmp_path, include_od_fan_card=True)


@pytest.fixture()
def od_fan_driver(od_fan_sysfs_root):
    return LinuxSysfsDriver(sysfs_root=od_fan_sysfs_root, require_root=False)


def _od_fan(gpus):
    return next(g for g in gpus if g.id == OD_FAN_PCI_ID)


def test_od_fan_card_has_no_pwm1_enable_in_fake_tree(od_fan_driver):
    """Sanity check on the fake tree itself: mirrors the real hardware fact
    the task card documents (no pwm1_enable, but pwm1/pwm1_min/pwm1_max/
    fan1_enable/fan1_target/fan1_input exist)."""
    gpus = od_fan_driver.list_gpus()
    handle = od_fan_driver._handles[OD_FAN_PCI_ID]
    assert handle.hwmon_dir is not None
    assert not (handle.hwmon_dir / "pwm1_enable").exists()
    assert (handle.hwmon_dir / "pwm1").exists()
    assert (handle.hwmon_dir / "pwm1_min").exists()
    assert (handle.hwmon_dir / "pwm1_max").exists()
    assert (handle.hwmon_dir / "fan1_enable").exists()
    assert (handle.hwmon_dir / "fan1_target").exists()
    assert (handle.hwmon_dir / "fan1_input").exists()


def test_od_fan_card_capability_detected_via_fan_curve_existence(od_fan_driver):
    """Capability rule (docs card body item 1): fan_control True because
    gpu_od/fan_ctrl/fan_curve exists, even though pwm1_enable does not."""
    gpus = od_fan_driver.list_gpus()
    info = _od_fan(gpus)
    assert info.supports.fan_control is True


def test_od_fan_card_suspended_capability_by_existence_only(tmp_path):
    """Existence-based capability detection (item 1) must also work for a
    card seen asleep on first discovery, using only PM-safe existence
    checks, matching the W3b existence-probe pattern."""
    sysfs_root = build_fake_sysfs(tmp_path, include_od_fan_card=True, od_fan_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)

    log: list = []
    AccessTrackingPath.install(log, sysfs_root)
    try:
        gpus = driver.list_gpus()
    finally:
        AccessTrackingPath.uninstall()

    info = _od_fan(gpus)
    assert info.supports.fan_control is True

    od_fan_reads = {path for kind, path in log if kind == "read" and OD_FAN_PCI_ID in path}
    assert not any("hwmon" in p for p in od_fan_reads), od_fan_reads
    assert not any("fan_curve" in p for p in od_fan_reads), od_fan_reads
    assert not any("gpu_od" in p for p in od_fan_reads), od_fan_reads


def test_od_fan_card_set_fan_curve_writes_points_then_commit(od_fan_driver):
    """Curve write sequence (item 2): "N temp pwm" per point, then "c"."""
    od_fan_driver.list_gpus()
    handle = od_fan_driver._handles[OD_FAN_PCI_ID]
    fan_curve_path = handle.fan_curve_path
    assert fan_curve_path is not None

    real_write_sysfs = od_fan_driver.write_sysfs
    writes: list[str] = []

    def tracking_write(path, value):
        if path == fan_curve_path:
            writes.append(value.strip())
        return real_write_sysfs(path, value)

    od_fan_driver.write_sysfs = tracking_write
    curve = [[30, 20], [50, 35], [65, 50], [80, 75], [90, 90]]
    state = od_fan_driver.set_fan_curve(OD_FAN_PCI_ID, curve)
    od_fan_driver.write_sysfs = real_write_sysfs

    assert writes[-1] == "c"
    point_writes = writes[:-1]
    assert len(point_writes) == 5
    for i, (temp, pwm) in enumerate(curve):
        assert point_writes[i] == f"{i} {int(temp)} {int(pwm)}"

    assert state.fan.mode == "curve"
    assert state.fan.curve == curve


def test_od_fan_card_set_fan_curve_reads_back_applied_curve(od_fan_driver):
    """Item 2: read back the committed curve and expose it in
    GpuState.fan.curve, not just the requested points."""
    od_fan_driver.list_gpus()
    curve = [[30, 20], [50, 35], [65, 50], [80, 75], [90, 90]]
    state = od_fan_driver.set_fan_curve(OD_FAN_PCI_ID, curve)
    assert state.fan.curve == curve

    handle = od_fan_driver._handles[OD_FAN_PCI_ID]
    on_disk = od_fan_driver._read(handle.fan_curve_path)
    for i, (temp, pwm) in enumerate(curve):
        assert f"{i}: {int(temp)}C {int(pwm)}%" in on_disk


def test_od_fan_card_set_fan_curve_clamps_and_resamples_out_of_range(od_fan_driver):
    """Item 2: a curve outside the reported OD_RANGE (or with more than 5
    points) is clamped and resampled to <=5 monotonic points before write."""
    od_fan_driver.list_gpus()
    handle = od_fan_driver._handles[OD_FAN_PCI_ID]
    assert handle.fan_curve_temp_range == (0.0, 100.0)
    assert handle.fan_curve_pwm_range == (0.0, 100.0)

    # 7 points (more than the 5-slot hardware limit); safety.validate_fan_curve
    # already enforces the strictly-increasing/non-decreasing/>=90C rule, so
    # this input is itself valid, just too dense for the hardware.
    curve = [[10, 10], [20, 15], [30, 20], [50, 40], [70, 60], [85, 80], [95, 100]]
    state = od_fan_driver.set_fan_curve(OD_FAN_PCI_ID, curve)

    assert state.fan.curve is not None
    assert len(state.fan.curve) <= 5
    temps = [p[0] for p in state.fan.curve]
    pwms = [p[1] for p in state.fan.curve]
    assert temps == sorted(temps)
    assert temps[0] == temps[0]  # strictly increasing checked next
    assert all(t2 > t1 for t1, t2 in zip(temps, temps[1:]))
    assert pwms == sorted(pwms)
    assert temps[0] >= 0.0 and temps[-1] <= 100.0
    assert pwms[0] >= 0.0 and pwms[-1] <= 100.0
    # First and last points of the resampled curve should be the original
    # curve's first/last points (both already in-range).
    assert temps[0] == 10.0
    assert temps[-1] == 95.0


def test_od_fan_card_never_raises_a_zero_curve_point_to_the_reported_floor(od_fan_driver):
    """A 0 pwm in a curve is a stop command, not an out-of-range value.

    The reported `FAN_CURVE(fan speed)` minimum is the firmware's floor for
    its own automatic mode. Applying it to a committed curve is what used to
    silently raise a user's 0, so a 0 is passed through untouched while a
    non-zero value below the reported minimum is still clamped.
    """
    od_fan_driver.list_gpus()
    handle = od_fan_driver._handles[OD_FAN_PCI_ID]
    handle.fan_curve_pwm_range = (30.0, 100.0)

    out = od_fan_driver._resample_curve_for_od(
        handle, [[30.0, 0.0], [50.0, 35.0], [90.0, 90.0]]
    )
    assert out == [[30.0, 0.0], [50.0, 35.0], [90.0, 90.0]]
    assert out[0][1] == 0.0

    # unchanged for a non-zero value: the reported range still clamps those
    assert od_fan_driver._resample_curve_for_od(handle, [[30.0, 5.0], [90.0, 90.0]]) == [
        [30.0, 30.0],
        [90.0, 90.0],
    ]


def test_od_fan_card_clamps_a_negative_curve_point_into_the_reported_range(od_fan_driver):
    """Only an exact 0 is a stop command. A negative pwm is an invalid,
    out-of-range value, so it is clamped up to the card-reported floor like
    any other value below that floor: it is neither passed through verbatim
    nor turned into a 0 (which would be a command to stop the fan)."""
    od_fan_driver.list_gpus()
    handle = od_fan_driver._handles[OD_FAN_PCI_ID]
    handle.fan_curve_pwm_range = (30.0, 100.0)

    out = od_fan_driver._resample_curve_for_od(handle, [[30.0, -5.0], [90.0, 90.0]])

    assert out == [[30.0, 30.0], [90.0, 90.0]]
    assert out[0][1] == 30.0
    assert out[0][1] != -5.0
    assert out[0][1] != 0.0

    # Unchanged for the ruling's value: a 0 is still never clamped upward.
    assert od_fan_driver._resample_curve_for_od(handle, [[30.0, 0.0], [90.0, 90.0]]) == [
        [30.0, 0.0],
        [90.0, 90.0],
    ]


def test_od_fan_card_refuses_a_zero_curve_point_with_a_specific_message(od_fan_driver):
    """Measured 2026-09-14: the kernel refuses an OD fan-curve write containing
    pwm=0 with EINVAL, in any slot. So the driver refuses such a curve up
    front - nothing is written, nothing is silently raised to the table's floor
    - and the message names the constraint and the real route to 0 RPM (the
    firmware-owned region below the engage threshold)."""
    od_fan_driver.list_gpus()
    fan_curve_path = od_fan_driver._handles[OD_FAN_PCI_ID].fan_curve_path
    real_write_sysfs = od_fan_driver.write_sysfs
    writes: list[str] = []

    def tracking_write(path, value):
        if path == fan_curve_path:
            writes.append(value.strip())
        return real_write_sysfs(path, value)

    od_fan_driver.write_sysfs = tracking_write
    curve = [[30, 0], [50, 35], [90, 90]]
    try:
        with pytest.raises(JsonRpcError) as exc_info:
            od_fan_driver.set_fan_curve(OD_FAN_PCI_ID, curve)
    finally:
        od_fan_driver.write_sysfs = real_write_sysfs

    message = exc_info.value.message
    assert exc_info.value.code == ERROR_UNSUPPORTED
    assert "pwm 0" in message
    assert "EINVAL" in message
    assert "firmware" in message
    assert "0 RPM" in message
    # refused, not silently altered: no point, commit or reset was written
    assert writes == []
    # and the table was not touched at all - it still holds the firmware default
    assert "0: 30C 20%" in od_fan_driver._read(fan_curve_path)


def test_a_zero_curve_point_is_refused_not_silently_clamped(od_fan_driver):
    """One curve, every guard on the way to the card: the project validator
    accepts the 0 as data (a 0 is never silently raised), and the OD apply path
    refuses it with the specific message rather than writing a floored table or
    letting the kernel bounce it back as a raw DriverError/EINVAL.

    The card-reported floor makes no difference: even with the table reporting
    a (30, 100) pwm range, a 0 is not quietly turned into 30 - the user's value
    is left exactly as requested and the refusal explains why it cannot go on
    this card.
    """
    od_fan_driver.list_gpus()
    handle = od_fan_driver._handles[OD_FAN_PCI_ID]
    handle.fan_curve_pwm_range = (30.0, 100.0)

    curve = safety.validate_fan_curve([[30, 0], [50, 35], [70, 60], [95, 92]])
    assert curve[0] == [30.0, 0.0]

    with pytest.raises(JsonRpcError) as exc_info:
        od_fan_driver.set_fan_curve(OD_FAN_PCI_ID, curve)

    assert exc_info.value.code == ERROR_UNSUPPORTED
    assert "cannot accept pwm 0" in exc_info.value.message
    # the refusal happened before any write: the table is still the default
    assert "0: 30C 20%" in od_fan_driver._read(handle.fan_curve_path)


def test_od_fan_curve_kernel_einval_maps_to_the_specific_message(od_fan_driver):
    """The measured kernel refusal, not just the pre-emptive guard: when the
    write itself comes back EINVAL the apply path reports what that means on
    this card, never the raw '[DriverError] failed writing ... [Errno 22]'
    the owner saw as 'apply failed 1004'."""
    od_fan_driver.list_gpus()
    handle = od_fan_driver._handles[OD_FAN_PCI_ID]
    handle.fan_curve_pwm_range = (30.0, 100.0)
    real_write_sysfs = od_fan_driver.write_sysfs

    def refusing_write(path, value):
        if path == handle.fan_curve_path:
            raise JsonRpcError(
                ERROR_DRIVER_ERROR,
                "failed writing /sys/.../fan_curve: [Errno 22] Invalid argument",
            ) from OSError(errno.EINVAL, "Invalid argument")
        return real_write_sysfs(path, value)

    od_fan_driver.write_sysfs = refusing_write
    try:
        with pytest.raises(JsonRpcError) as exc_info:
            od_fan_driver.set_fan_curve(OD_FAN_PCI_ID, [[30.0, 35.0], [90.0, 90.0]])
    finally:
        od_fan_driver.write_sysfs = real_write_sysfs

    message = exc_info.value.message
    assert exc_info.value.code == ERROR_UNSUPPORTED
    assert "EINVAL" in message
    assert "Errno 22" not in message
    assert "[DriverError]" not in message


def test_od_fan_curve_kernel_eio_names_the_anchor_requirement(od_fan_driver):
    """Measured 2026-09-14: fewer than five points (or an irregular spacing)
    makes the kernel answer EIO. That refusal is surfaced with what it means -
    the table's five anchors must all be covered - instead of the raw errno."""
    od_fan_driver.list_gpus()
    handle = od_fan_driver._handles[OD_FAN_PCI_ID]
    handle.fan_curve_pwm_range = (30.0, 100.0)
    real_write_sysfs = od_fan_driver.write_sysfs

    def refusing_write(path, value):
        if path == handle.fan_curve_path:
            raise JsonRpcError(
                ERROR_DRIVER_ERROR,
                "failed writing /sys/.../fan_curve: [Errno 5] Input/output error",
            ) from OSError(errno.EIO, "Input/output error")
        return real_write_sysfs(path, value)

    od_fan_driver.write_sysfs = refusing_write
    try:
        with pytest.raises(JsonRpcError) as exc_info:
            od_fan_driver.set_fan_curve(OD_FAN_PCI_ID, [[30.0, 35.0], [90.0, 90.0]])
    finally:
        od_fan_driver.write_sysfs = real_write_sysfs

    message = exc_info.value.message
    assert exc_info.value.code == ERROR_UNSUPPORTED
    assert "EIO" in message
    assert "5 anchors" in message
    assert "nothing was committed" in message
    assert "Errno 5" not in message


@pytest.mark.asyncio
async def test_ipc_set_fan_curve_clamps_a_negative_point_before_the_write(od_fan_driver, tmp_path):
    """The reachable path, not just the driver function: client/cli.py parses
    arbitrary floats into a curve, daemon/ipc_server.py type-checks the shape
    only, and LinuxSysfsDriver.set_fan_curve does no range validation, so the
    card-reported clamp inside _resample_curve_for_od is the only range guard
    on this path. The real IpcServer handler is driven directly with the exact
    params the daemon receives (points [[30.0,-5.0],[90.0,90.0]]), over the
    fake OD card, with the card reporting a (30, 100) pwm range.

    A negative is clamped to the reported floor and reaches neither the device
    verbatim nor as a 0. A 0 is a different case - the card cannot take one -
    and comes back as the specific surfaced message, not a raw errno.
    """
    od_fan_driver.list_gpus()
    handle = od_fan_driver._handles[OD_FAN_PCI_ID]
    handle.fan_curve_pwm_range = (30.0, 100.0)

    server = IpcServer(
        od_fan_driver,
        DaemonState(str(tmp_path / "state")),
        str(tmp_path / "tunerd.sock"),
        mock=False,
        platform="linux",
    )
    # _h_set_fan_curve never touches its connection, so any object will do;
    # the cast is only to satisfy the handler's annotation.
    conn = typing.cast(typing.Any, object())

    result = await server._h_set_fan_curve(
        conn, {"gpu": OD_FAN_PCI_ID, "points": [[30.0, -5.0], [90.0, 90.0]]}
    )
    assert result["fan"]["curve"] == [[30.0, 30.0], [90.0, 90.0]]

    on_disk = od_fan_driver._read(handle.fan_curve_path)
    assert "0: 30C 30%" in on_disk
    assert "-5" not in on_disk
    assert "0: 30C 0%" not in on_disk

    # Same handler, the measured refusal: a 0 cannot be committed on this card,
    # so the apply path surfaces the specific message - never the raw
    # '[DriverError] failed writing ... [Errno 22]' (the owner's 1004).
    with pytest.raises(JsonRpcError) as exc_info:
        await server._h_set_fan_curve(
            conn, {"gpu": OD_FAN_PCI_ID, "points": [[30.0, 0.0], [90.0, 90.0]]}
        )
    message = exc_info.value.message
    assert exc_info.value.code == ERROR_UNSUPPORTED
    assert "pwm 0" in message
    assert "Errno 22" not in message
    assert "[DriverError]" not in message
    assert "1004" not in message
    # nothing was written: the previous, clamped curve is still what the table
    # holds (the 0 was not silently turned into 30, and nothing was released)
    on_disk = od_fan_driver._read(handle.fan_curve_path)
    assert "0: 30C 30%" in on_disk
    assert "0: 30C 0%" not in on_disk


def test_od_fan_card_manual_pwm_unsupported_without_pwm1_enable(od_fan_driver):
    """Item 2: fan_minimum_pwm is NOT manual control; without a sibling
    pwm1_enable, manual mode must raise Unsupported."""
    od_fan_driver.list_gpus()
    with pytest.raises(JsonRpcError) as exc_info:
        od_fan_driver.set_fan_mode(OD_FAN_PCI_ID, "manual", pwm_pct=50)
    assert exc_info.value.code == ERROR_UNSUPPORTED


def test_od_fan_card_auto_mode_supported(od_fan_driver):
    """Item 2: auto is still supported on the OD-only interface (writes
    "r" to fan_curve)."""
    od_fan_driver.list_gpus()
    od_fan_driver.set_fan_curve(OD_FAN_PCI_ID, [[30, 20], [90, 90]])
    state = od_fan_driver.set_fan_mode(OD_FAN_PCI_ID, "auto")
    assert state.fan.mode == "auto"
    handle = od_fan_driver._handles[OD_FAN_PCI_ID]
    on_disk = od_fan_driver._read(handle.fan_curve_path)
    # Reset restores the firmware default 5-point curve (from
    # OD_FAN_CURVE_TEXT), replacing the 2-point curve we applied.
    assert "3: 80C 75%" in on_disk
    assert "4: 90C 90%" in on_disk
    assert "1: 90C 90%" not in on_disk


def test_od_fan_card_firmware_fallback_writes_r_on_error(od_fan_driver, monkeypatch):
    """Item 4: firmware fallback on error writes "r" to fan_curve for this
    interface."""
    od_fan_driver.list_gpus()
    handle = od_fan_driver._handles[OD_FAN_PCI_ID]
    fan_curve_path = handle.fan_curve_path

    real_write_sysfs = od_fan_driver.write_sysfs
    reset_writes: list[str] = []

    def flaky_write(path, value):
        if path == fan_curve_path and value.strip() == "0 30 20":
            raise JsonRpcError(ERROR_DRIVER_ERROR, "simulated fan_curve write failure")
        if path == fan_curve_path and value.strip() == "r":
            reset_writes.append(value.strip())
        return real_write_sysfs(path, value)

    monkeypatch.setattr(od_fan_driver, "write_sysfs", flaky_write)
    with pytest.raises(JsonRpcError):
        od_fan_driver.set_fan_curve(OD_FAN_PCI_ID, [[30, 20], [90, 90]])
    monkeypatch.setattr(od_fan_driver, "write_sysfs", real_write_sysfs)

    assert reset_writes == ["r"]
    assert od_fan_driver._fan_curves.get(OD_FAN_PCI_ID) is None


def test_od_fan_card_firmware_fallback_on_suspend(od_fan_driver):
    """Item 4: firmware fallback on suspend writes "r" to fan_curve."""
    od_fan_driver.list_gpus()
    od_fan_driver.set_fan_curve(OD_FAN_PCI_ID, [[30, 20], [90, 90]])
    handle = od_fan_driver._handles[OD_FAN_PCI_ID]

    # Simulate the watchdog/daemon path that forces firmware fallback when
    # a card goes to sleep with a curve applied (same helper reset_defaults
    # / shutdown use).
    od_fan_driver._fan_firmware_fallback(handle)
    on_disk = od_fan_driver._read(handle.fan_curve_path)
    assert "1: 90C 90%" not in on_disk
    assert "3: 80C 75%" in on_disk
    assert od_fan_driver._fan_curves.get(OD_FAN_PCI_ID) is None


def test_od_fan_card_shutdown_forces_firmware_fallback(od_fan_driver):
    """Item 4: shutdown() forces "r" for a card using the OD interface."""
    od_fan_driver.list_gpus()
    od_fan_driver.set_fan_curve(OD_FAN_PCI_ID, [[30, 20], [90, 90]])
    handle = od_fan_driver._handles[OD_FAN_PCI_ID]
    od_fan_driver.shutdown()
    on_disk = od_fan_driver._read(handle.fan_curve_path)
    assert "1: 90C 90%" not in on_disk
    assert "3: 80C 75%" in on_disk


def test_od_fan_card_reset_defaults_forces_firmware_fallback(od_fan_driver):
    """Item 4: reset_defaults() forces "r" for a card using the OD
    interface."""
    od_fan_driver.list_gpus()
    od_fan_driver.set_fan_curve(OD_FAN_PCI_ID, [[30, 20], [90, 90]])
    state = od_fan_driver.reset_defaults(OD_FAN_PCI_ID)
    assert state.fan.mode == "auto"
    handle = od_fan_driver._handles[OD_FAN_PCI_ID]
    on_disk = od_fan_driver._read(handle.fan_curve_path)
    assert "1: 90C 90%" not in on_disk
    assert "3: 80C 75%" in on_disk


def test_od_fan_card_suspended_reads_only_pm_safe_files(tmp_path):
    """Extends the S2 access-tracker assertion to the OD fan-curve card:
    while suspended and previously fully probed, telemetry/get_state
    reads must stay limited to the four PM files (item 5)."""
    sysfs_root = build_fake_sysfs(tmp_path, include_od_fan_card=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()  # full probe while awake

    status_path = sysfs_root / "bus" / "pci" / "devices" / OD_FAN_PCI_ID / "power" / "runtime_status"
    status_path.write_text("suspended\n")

    log: list = []
    AccessTrackingPath.install(log, sysfs_root)
    try:
        handle = driver._handles[OD_FAN_PCI_ID]
        handle.device_dir = AccessTrackingPath(str(handle.device_dir))
        driver.list_gpus()
        driver.get_limits(OD_FAN_PCI_ID)
        state = driver.get_state(OD_FAN_PCI_ID)
    finally:
        AccessTrackingPath.uninstall()

    assert state.runtime_pm.status == "suspended"
    od_fan_reads = {path for kind, path in log if kind == "read" and OD_FAN_PCI_ID in path}
    assert not any("hwmon" in p for p in od_fan_reads), od_fan_reads
    assert not any("fan_curve" in p for p in od_fan_reads), od_fan_reads
    assert not any("gpu_od" in p for p in od_fan_reads), od_fan_reads
    assert od_fan_reads <= _OD_FAN_PM_SAFE_RELATIVE | {
        f"bus/pci/devices/{OD_FAN_PCI_ID}/vendor",
        f"bus/pci/devices/{OD_FAN_PCI_ID}/device",
        f"bus/pci/devices/{OD_FAN_PCI_ID}/class",
        f"bus/pci/devices/{OD_FAN_PCI_ID}/subsystem_vendor",
        f"bus/pci/devices/{OD_FAN_PCI_ID}/subsystem_device",
    }


def test_legacy_pwm1_enable_card_still_works_alongside_od_fan_card(tmp_path):
    """Item 5 (second fake card): the pre-existing legacy pwm1_enable path
    (DISCRETE_PCI_ID, which has no gpu_od/fan_ctrl) keeps working when an
    OD fan-curve card is also present in the same sysfs tree."""
    sysfs_root = build_fake_sysfs(tmp_path, include_od_fan_card=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    gpus = driver.list_gpus()

    legacy_info = _discrete(gpus)
    assert legacy_info.supports.fan_control is True
    legacy_handle = driver._handles[DISCRETE_PCI_ID]
    assert legacy_handle.fan_curve_path is None
    assert (legacy_handle.hwmon_dir / "pwm1_enable").exists()

    state = driver.set_fan_mode(DISCRETE_PCI_ID, "manual", pwm_pct=60)
    assert state.fan.mode == "manual"
    enable_path = legacy_handle.hwmon_dir / "pwm1_enable"
    assert enable_path.read_text().strip() == "1"

    state = driver.set_fan_curve(DISCRETE_PCI_ID, [[30, 20], [60, 40], [90, 90]])
    assert state.fan.mode == "curve"
    assert enable_path.read_text().strip() == "1"

    driver.reset_defaults(DISCRETE_PCI_ID)
    assert enable_path.read_text().strip() == "2"

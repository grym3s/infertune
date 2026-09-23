"""Builds a fake `/sys`-shaped tree under a tmp_path for driver tests.

Two cards are built by default:
  - a discrete R9700-like card (1002:7551, subsystem 1043:0626) bound to
    amdgpu, with a full hwmon set and runtime PM enabled (control="auto").
  - an iGPU bound to amdgpu with runtime PM disabled (power/control="on"),
    which must still be discovered and listed but flagged
    supports.runtime_pm == False.

`build_fake_sysfs()` returns an `AccessTrackingPath` root so that every
path the driver derives from it (via `/`) is the same subclass. That
subclass does two things:

  - optionally records every read_text()/write_text() call (relative to
    the sysfs root) into a list installed via `AccessTrackingPath.install()`,
    so tests can assert the PM-safe read set is respected while a card is
    suspended;
  - emulates the real amdgpu `pp_od_clk_voltage` pseudo-file, which is
    command-driven (`vo <mv>`, `s 1 <mhz>`, `c` to commit) rather than a
    plain read/write-back file: writes are interpreted as commands against
    a small state file, and reads are formatted from that state, matching
    real kernel behaviour closely enough for driver tests;
  - models runtime PM. While `power/runtime_status` reads `suspended`, the
    attributes the real card refuses to serve (`hwmon/*`, `pp_od_clk_voltage`,
    `pp_dpm_*`, `gpu_od/*`, `gpu_busy_percent`, `mem_info_*`) fail with
    `OSError(EBUSY)` instead of quietly succeeding, and writing
    `power/control=on` resumes the device the way the kernel's runtime-PM
    core does (`pm_runtime_forbid()` -> `__pm_runtime_resume()`). The four
    PM-safe files stay readable at all times. Fake cards that were more
    forgiving than the hardware hid the defect this file now reproduces.
"""

from __future__ import annotations

import errno
import json
import pathlib
import re


DISCRETE_PCI_ID = "0000:03:00.0"
IGPU_PCI_ID = "0000:00:08.0"
OD_FAN_PCI_ID = "0000:04:00.0"

#: Marker a fake card carries when it must NOT resume on `power/control=on`
#: (see `AccessTrackingPath._write_pm_control` and
#: `build_fake_sysfs(control_resumes=False)`). It is not a file the real
#: sysfs has: it stands for a resume the runtime-PM core could not complete.
NO_RESUME_MARKER = ".no_resume_on_control"

DISCRETE_VENDOR = "0x1002"
DISCRETE_DEVICE = "0x7551"
DISCRETE_SUBSYS_VENDOR = "0x1043"
DISCRETE_SUBSYS_DEVICE = "0x0626"
DISCRETE_CLASS = "0x030000"

IGPU_DEVICE = "0x164e"
IGPU_CLASS = "0x030000"

#: Total GTT the fake discrete card reports, in bytes: the 16.6 GB (15.5
#: GiB) of the freeze incident in the project KB note
#: [[dgpu-vram-eviction-hazard]], the same number `MockDriver` uses, so every
#: fixture in the suite agrees on one GTT. (The live card measures
#: 16,631,009,280 bytes, i.e. 15.489 GiB, which is the same setting.)
DISCRETE_GTT_TOTAL_BYTES = 16_600_000_000

#: Real hardware fact from the task card: an RDNA4 R9700 with kernel
#: 7.1.9's amdgpu has hwmon pwm1/pwm1_min/pwm1_max/fan1_enable/
#: fan1_target/fan1_input but NO pwm1_enable, and exposes
#: gpu_od/fan_ctrl/{fan_curve, fan_minimum_pwm, fan_target_temperature,
#: fan_zero_rpm_enable, acoustic_limit_rpm_threshold,
#: acoustic_target_rpm_threshold} instead.
OD_FAN_DEVICE = "0x7551"
OD_FAN_SUBSYS_VENDOR = "0x1043"
OD_FAN_SUBSYS_DEVICE = "0x0627"
OD_FAN_CLASS = "0x030000"

DEFAULT_POWER_CAP_MIN_UW = 100_000_000
DEFAULT_POWER_CAP_MAX_UW = 300_000_000
DEFAULT_POWER_CAP_DEFAULT_UW = 250_000_000
DEFAULT_POWER_CAP_UW = 250_000_000

#: Realistic `gpu_od/fan_ctrl/fan_curve` text (RDNA3/4 OD fan-curve
#: interface): up to 5 "N: <temp>C <pwm>%" point lines plus an OD_RANGE
#: block. Modeled on the real kernel's amdgpu_pm.c format for this file.
OD_FAN_CURVE_TEXT = """0: 30C 20%
1: 50C 35%
2: 65C 50%
3: 80C 75%
4: 90C 90%
OD_RANGE:
FAN_CURVE(hotspot temp): 0C 100C
FAN_CURVE(fan speed): 0% 100%
"""

_OD_FAN_CURVE_POINT_RE = re.compile(r"^\s*(\d+):\s*(-?\d+)C\s+(-?\d+)%\s*$", re.IGNORECASE)
_OD_FAN_CURVE_TEMP_RANGE_RE = re.compile(r"FAN_CURVE\(hotspot temp\):\s*(-?\d+)C\s+(-?\d+)C", re.IGNORECASE)
_OD_FAN_CURVE_PWM_RANGE_RE = re.compile(r"FAN_CURVE\(fan speed\):\s*(-?\d+)%\s+(-?\d+)%", re.IGNORECASE)


OD_CLK_VOLTAGE_TEXT = """OD_SCLK:
0Mhz
OD_VDDGFX_OFFSET:
0mV
OD_RANGE:
SCLK_OFFSET:     -500Mhz        500Mhz
VDDGFX_OFFSET:     -300mV        0mV
"""

_RAW_SCLK_OFFSET_RE = re.compile(r"OD_SCLK:\s*\n\s*(-?\d+)\s*Mhz", re.IGNORECASE)
_RAW_VDDGFX_OFFSET_RE = re.compile(r"OD_VDDGFX_OFFSET:\s*\n\s*(-?\d+)\s*mV", re.IGNORECASE)
_RAW_SCLK_RANGE_RE = re.compile(r"SCLK_OFFSET:\s*(-?\d+)\s*Mhz\s+(-?\d+)\s*Mhz", re.IGNORECASE)
_RAW_VDDGFX_RANGE_RE = re.compile(r"VDDGFX_OFFSET:\s*(-?\d+)\s*mV\s+(-?\d+)\s*mV", re.IGNORECASE)


def _write(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def write_raw_od_clk_voltage(od_path: pathlib.Path, content: str) -> None:
    """Overwrite `pp_od_clk_voltage`'s raw template content directly,
    bypassing AccessTrackingPath's command emulation (which would
    otherwise interpret a plain write as a no-op unknown command). Also
    clears any cached parsed state so the next read re-parses `content`.
    """
    raw_path = pathlib.Path(str(od_path))
    raw_path.write_text(content)
    state_path = raw_path.parent / (raw_path.name + ".state.json")
    if state_path.exists():
        state_path.unlink()


def _symlink_driver(device_dir: pathlib.Path, driver_name: str, sysfs_root: pathlib.Path) -> None:
    drivers_dir = sysfs_root / "bus" / "pci" / "drivers" / driver_name
    drivers_dir.mkdir(parents=True, exist_ok=True)
    driver_link = device_dir / "driver"
    if driver_link.exists() or driver_link.is_symlink():
        driver_link.unlink()
    driver_link.symlink_to(drivers_dir)


def _symlink_drm_node(node: str, device_dir: pathlib.Path, sysfs_root: pathlib.Path) -> None:
    """Add `/sys/class/drm/<node>/device -> <device_dir>`, the link the
    PM-safe VRAM scan `readlink()`s to find out which card a `/dev/dri/<node>`
    fd belongs to (`daemon/drivers/procfs_vram.py`)."""
    node_dir = sysfs_root / "class" / "drm" / node
    node_dir.mkdir(parents=True, exist_ok=True)
    link = node_dir / "device"
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to(device_dir)


def build_fake_sysfs(
    tmp_path: pathlib.Path,
    discrete_suspended: bool = False,
    include_igpu: bool = True,
    include_od_fan_card: bool = False,
    od_fan_suspended: bool = False,
    control_resumes: bool = True,
) -> "AccessTrackingPath":
    """Build the fake sysfs tree and return its root (to pass as `sysfs_root`).

    `control_resumes=False` builds a discrete card on which writing
    `power/control=on` does NOT resume the device (`NO_RESUME_MARKER`), the
    case a failed wake has to report honestly.
    """
    sysfs_root = tmp_path / "sys"
    pci_devices = sysfs_root / "bus" / "pci" / "devices"
    pci_devices.mkdir(parents=True, exist_ok=True)

    discrete_dir = pci_devices / DISCRETE_PCI_ID
    _build_discrete_card(discrete_dir, sysfs_root, suspended=discrete_suspended)
    if not control_resumes:
        _write(discrete_dir / "power" / NO_RESUME_MARKER, "the device stays down\n")
    # The DRM nodes, as the real machine numbers them: the discrete card is
    # card0/renderD128, the iGPU card1/renderD129.
    _symlink_drm_node("card0", discrete_dir, sysfs_root)
    _symlink_drm_node("renderD128", discrete_dir, sysfs_root)

    if include_igpu:
        igpu_dir = pci_devices / IGPU_PCI_ID
        _build_igpu(igpu_dir, sysfs_root)
        _symlink_drm_node("card1", igpu_dir, sysfs_root)
        _symlink_drm_node("renderD129", igpu_dir, sysfs_root)

    if include_od_fan_card:
        od_fan_dir = pci_devices / OD_FAN_PCI_ID
        _build_od_fan_card(od_fan_dir, sysfs_root, suspended=od_fan_suspended)

    return AccessTrackingPath(str(sysfs_root))


def _build_discrete_card(device_dir: pathlib.Path, sysfs_root: pathlib.Path, suspended: bool) -> None:
    device_dir.mkdir(parents=True, exist_ok=True)
    _write(device_dir / "vendor", DISCRETE_VENDOR + "\n")
    _write(device_dir / "device", DISCRETE_DEVICE + "\n")
    _write(device_dir / "class", DISCRETE_CLASS + "\n")
    _write(device_dir / "subsystem_vendor", DISCRETE_SUBSYS_VENDOR + "\n")
    _write(device_dir / "subsystem_device", DISCRETE_SUBSYS_DEVICE + "\n")
    _write(device_dir / "product_name", "AMD Radeon AI PRO R9700\n")
    _symlink_driver(device_dir, "amdgpu", sysfs_root)

    _write(device_dir / "power" / "control", "auto\n")
    _write(device_dir / "power" / "runtime_status", ("suspended" if suspended else "active") + "\n")
    _write(device_dir / "power" / "runtime_suspended_time", "12345\n")
    _write(device_dir / "power_state", "D3cold\n" if suspended else "D0\n")

    _write(device_dir / "gpu_busy_percent", "17\n")
    _write(device_dir / "mem_info_vram_used", str(2 * 1024 * 1024 * 1024) + "\n")
    _write(device_dir / "mem_info_vram_total", str(32 * 1024 * 1024 * 1024) + "\n")
    # Total GTT, as the real card reports it: 16,631,009,280 bytes (15.489
    # GiB) measured on the hazard hardware. The eviction guard cannot
    # evaluate anything without it, so the fake discrete card has to expose
    # it exactly like the real one (the fake iGPU deliberately does not, so
    # the "driver reports no GTT" path still has a device to exercise).
    _write(device_dir / "mem_info_gtt_total", str(DISCRETE_GTT_TOTAL_BYTES) + "\n")
    _write(device_dir / "pp_od_clk_voltage", OD_CLK_VOLTAGE_TEXT)
    _write(
        device_dir / "pp_dpm_sclk",
        "0: 500Mhz\n1: 1200Mhz\n2: 2400Mhz *\n",
    )
    _write(
        device_dir / "pp_dpm_mclk",
        "0: 900Mhz\n1: 1400Mhz *\n",
    )

    hwmon_dir = device_dir / "hwmon" / "hwmon0"
    hwmon_dir.mkdir(parents=True, exist_ok=True)
    _write(hwmon_dir / "temp1_input", "45000\n")
    _write(hwmon_dir / "temp1_label", "edge\n")
    _write(hwmon_dir / "temp2_input", "52000\n")
    _write(hwmon_dir / "temp2_label", "junction\n")
    _write(hwmon_dir / "temp3_input", "48000\n")
    _write(hwmon_dir / "temp3_label", "mem\n")
    _write(hwmon_dir / "power1_average", "180000000\n")
    _write(hwmon_dir / "power1_cap", str(DEFAULT_POWER_CAP_UW) + "\n")
    _write(hwmon_dir / "power1_cap_min", str(DEFAULT_POWER_CAP_MIN_UW) + "\n")
    _write(hwmon_dir / "power1_cap_max", str(DEFAULT_POWER_CAP_MAX_UW) + "\n")
    _write(hwmon_dir / "power1_cap_default", str(DEFAULT_POWER_CAP_DEFAULT_UW) + "\n")
    _write(hwmon_dir / "fan1_input", "1850\n")
    _write(hwmon_dir / "pwm1", "128\n")
    _write(hwmon_dir / "pwm1_enable", "2\n")
    _write(hwmon_dir / "freq1_input", "2400000000\n")
    _write(hwmon_dir / "freq2_input", "1400000000\n")
    _write(hwmon_dir / "in0_input", "975\n")


def _build_igpu(device_dir: pathlib.Path, sysfs_root: pathlib.Path) -> None:
    device_dir.mkdir(parents=True, exist_ok=True)
    _write(device_dir / "vendor", DISCRETE_VENDOR + "\n")
    _write(device_dir / "device", IGPU_DEVICE + "\n")
    _write(device_dir / "class", IGPU_CLASS + "\n")
    _write(device_dir / "subsystem_vendor", DISCRETE_SUBSYS_VENDOR + "\n")
    _write(device_dir / "subsystem_device", "0x1234\n")
    _write(device_dir / "product_name", "AMD Radeon Graphics (iGPU)\n")
    _symlink_driver(device_dir, "amdgpu", sysfs_root)

    _write(device_dir / "power" / "control", "on\n")
    _write(device_dir / "power" / "runtime_status", "active\n")
    _write(device_dir / "power" / "runtime_suspended_time", "0\n")
    _write(device_dir / "power_state", "D0\n")

    _write(device_dir / "gpu_busy_percent", "3\n")
    _write(device_dir / "mem_info_vram_used", str(256 * 1024 * 1024) + "\n")
    _write(device_dir / "mem_info_vram_total", str(512 * 1024 * 1024) + "\n")
    # iGPU: no pp_od_clk_voltage (no OC support), matching real firmware-locked iGPUs.

    hwmon_dir = device_dir / "hwmon" / "hwmon1"
    hwmon_dir.mkdir(parents=True, exist_ok=True)
    _write(hwmon_dir / "temp1_input", "40000\n")
    _write(hwmon_dir / "temp1_label", "edge\n")
    _write(hwmon_dir / "power1_input", "8000000\n")
    # No pwm1: this iGPU exposes no fan control (shared with CPU cooling).


def _build_od_fan_card(device_dir: pathlib.Path, sysfs_root: pathlib.Path, suspended: bool) -> None:
    """RDNA4 card matching the real-hardware fact in the task card: hwmon
    has pwm1/pwm1_min/pwm1_max/fan1_enable/fan1_target/fan1_input but NO
    pwm1_enable, and the device exposes
    gpu_od/fan_ctrl/{fan_curve, fan_minimum_pwm, fan_target_temperature,
    fan_zero_rpm_enable, acoustic_limit_rpm_threshold,
    acoustic_target_rpm_threshold}.
    """
    device_dir.mkdir(parents=True, exist_ok=True)
    _write(device_dir / "vendor", DISCRETE_VENDOR + "\n")
    _write(device_dir / "device", OD_FAN_DEVICE + "\n")
    _write(device_dir / "class", OD_FAN_CLASS + "\n")
    _write(device_dir / "subsystem_vendor", OD_FAN_SUBSYS_VENDOR + "\n")
    _write(device_dir / "subsystem_device", OD_FAN_SUBSYS_DEVICE + "\n")
    _write(device_dir / "product_name", "AMD Radeon AI PRO R9700\n")
    _symlink_driver(device_dir, "amdgpu", sysfs_root)

    _write(device_dir / "power" / "control", "auto\n")
    _write(device_dir / "power" / "runtime_status", ("suspended" if suspended else "active") + "\n")
    _write(device_dir / "power" / "runtime_suspended_time", "6789\n")
    _write(device_dir / "power_state", "D3cold\n" if suspended else "D0\n")

    _write(device_dir / "gpu_busy_percent", "22\n")
    _write(device_dir / "mem_info_vram_used", str(2 * 1024 * 1024 * 1024) + "\n")
    _write(device_dir / "mem_info_vram_total", str(32 * 1024 * 1024 * 1024) + "\n")
    _write(device_dir / "pp_od_clk_voltage", OD_CLK_VOLTAGE_TEXT)
    _write(device_dir / "pp_dpm_sclk", "0: 500Mhz\n1: 1200Mhz\n2: 2400Mhz *\n")
    _write(device_dir / "pp_dpm_mclk", "0: 900Mhz\n1: 1400Mhz *\n")

    # gpu_od/fan_ctrl/*: the RDNA3/4 OD fan-curve interface. Only
    # `fan_curve` is parsed by the driver; the sibling files exist purely
    # to match the real sysfs layout (existence checks while suspended
    # must not be confused by them).
    fan_ctrl_dir = device_dir / "gpu_od" / "fan_ctrl"
    _write(fan_ctrl_dir / "fan_curve", OD_FAN_CURVE_TEXT)
    _write(fan_ctrl_dir / "fan_minimum_pwm", "20\n")
    _write(fan_ctrl_dir / "fan_target_temperature", "75\n")
    _write(fan_ctrl_dir / "fan_zero_rpm_enable", "0\n")
    _write(fan_ctrl_dir / "acoustic_limit_rpm_threshold", "2800\n")
    _write(fan_ctrl_dir / "acoustic_target_rpm_threshold", "2400\n")

    hwmon_dir = device_dir / "hwmon" / "hwmon2"
    hwmon_dir.mkdir(parents=True, exist_ok=True)
    _write(hwmon_dir / "temp1_input", "45000\n")
    _write(hwmon_dir / "temp1_label", "edge\n")
    _write(hwmon_dir / "temp2_input", "52000\n")
    _write(hwmon_dir / "temp2_label", "junction\n")
    _write(hwmon_dir / "temp3_input", "48000\n")
    _write(hwmon_dir / "temp3_label", "mem\n")
    _write(hwmon_dir / "power1_average", "180000000\n")
    _write(hwmon_dir / "power1_cap", str(DEFAULT_POWER_CAP_UW) + "\n")
    _write(hwmon_dir / "power1_cap_min", str(DEFAULT_POWER_CAP_MIN_UW) + "\n")
    _write(hwmon_dir / "power1_cap_max", str(DEFAULT_POWER_CAP_MAX_UW) + "\n")
    _write(hwmon_dir / "power1_cap_default", str(DEFAULT_POWER_CAP_DEFAULT_UW) + "\n")
    _write(hwmon_dir / "fan1_input", "1900\n")
    _write(hwmon_dir / "fan1_target", "1900\n")
    _write(hwmon_dir / "fan1_enable", "1\n")
    _write(hwmon_dir / "pwm1", "51\n")  # ~20% (matches the applied curve's first point)
    _write(hwmon_dir / "pwm1_min", "0\n")
    _write(hwmon_dir / "pwm1_max", "255\n")
    # Deliberately NO pwm1_enable: the real-hardware fact this card models.
    _write(hwmon_dir / "freq1_input", "2400000000\n")
    _write(hwmon_dir / "freq2_input", "1400000000\n")
    _write(hwmon_dir / "in0_input", "975\n")


_RAW_LEGACY_SCLK_LINES_RE = re.compile(r"OD_SCLK:\s*\n((?:\d+:\s*-?\d+\s*Mhz\s*\n?)+)", re.IGNORECASE)


def _parse_raw_od_template(raw: str) -> dict:
    sclk_m = _RAW_SCLK_OFFSET_RE.search(raw)
    vddgfx_m = _RAW_VDDGFX_OFFSET_RE.search(raw)
    sclk_range_m = _RAW_SCLK_RANGE_RE.search(raw)
    vddgfx_range_m = _RAW_VDDGFX_RANGE_RE.search(raw)
    legacy_m = None
    if sclk_m is None:
        legacy_m = _RAW_LEGACY_SCLK_LINES_RE.search(raw)
    return {
        "sclk_offset": int(sclk_m.group(1)) if sclk_m else 0,
        "vddgfx_offset": int(vddgfx_m.group(1)) if vddgfx_m else 0,
        "sclk_range": [int(sclk_range_m.group(1)), int(sclk_range_m.group(2))] if sclk_range_m else None,
        "vddgfx_range": [int(vddgfx_range_m.group(1)), int(vddgfx_range_m.group(2))] if vddgfx_range_m else None,
        "pending_sclk": None,
        "pending_vddgfx": None,
        # Legacy (pre-offset) ASICs expose OD_SCLK as "N: <freq>Mhz" lines
        # instead of a single offset line; that form carries no offset
        # state to command against, so we just echo it back verbatim.
        "legacy_sclk_text": legacy_m.group(1).rstrip("\n") if legacy_m else None,
    }


def _format_od_state(state: dict) -> str:
    if state.get("legacy_sclk_text") is not None:
        lines = ["OD_SCLK:", state["legacy_sclk_text"], "OD_VDDGFX_OFFSET:", f"{int(state['vddgfx_offset'])}mV"]
    else:
        lines = ["OD_SCLK:", f"{int(state['sclk_offset'])}Mhz", "OD_VDDGFX_OFFSET:", f"{int(state['vddgfx_offset'])}mV"]
    if state.get("sclk_range") or state.get("vddgfx_range"):
        lines.append("OD_RANGE:")
        if state.get("sclk_range"):
            lo, hi = state["sclk_range"]
            lines.append(f"SCLK_OFFSET:     {int(lo)}Mhz        {int(hi)}Mhz")
        if state.get("vddgfx_range"):
            lo, hi = state["vddgfx_range"]
            lines.append(f"VDDGFX_OFFSET:     {int(lo)}mV        {int(hi)}mV")
    return "\n".join(lines) + "\n"


_VO_CMD_RE = re.compile(r"^vo\s+(-?\d+)$")
_S1_CMD_RE = re.compile(r"^s\s+1\s+(-?\d+)$")
_FAN_CURVE_POINT_CMD_RE = re.compile(r"^(\d+)\s+(-?\d+)\s+(-?\d+)$")

#: Attributes the real card refuses to serve while it is runtime-suspended:
#: measured on the R9700, `hwmon/*`, `pp_od_clk_voltage`, `pp_dpm_*`,
#: `gpu_busy_percent` and `mem_info_*` all fail with EBUSY (errno 16) in
#: D3cold, because a read of one does not take a runtime-PM reference, so it
#: does not resume the device first. A fake that let those reads succeed while
#: the card was marked suspended was more forgiving than the hardware, and it
#: hid exactly the bug this file now reproduces (a `wake=True` mutation that
#: skipped the refusal and then failed the access it was permitted to make).
_PM_UNSAFE_NAMES = frozenset(
    {
        "pp_od_clk_voltage",
        "pp_dpm_sclk",
        "pp_dpm_mclk",
        "gpu_busy_percent",
        "mem_info_vram_used",
        "mem_info_vram_total",
        "mem_info_gtt_total",
        "power_dpm_force_performance_level",
    }
)


class AccessTrackingPath(type(pathlib.Path())):
    """A pathlib.Path subclass used as the fake sysfs root.

    See module docstring: records accesses (when installed) and emulates
    the command-driven `pp_od_clk_voltage` pseudo-file.
    """

    _access_log: list | None = None
    _log_root: pathlib.Path | None = None

    def _record(self, kind: str) -> None:
        log = AccessTrackingPath._access_log
        root = AccessTrackingPath._log_root
        if log is None:
            return
        rel = self
        if root is not None:
            try:
                rel = self.relative_to(root)
            except ValueError:
                rel = self
        log.append((kind, str(rel)))

    def _od_state_path(self) -> pathlib.Path:
        # A plain (non-tracked) Path so state-file I/O never recurses back
        # into this class's overrides or pollutes the access log.
        return pathlib.Path(str(self.parent)) / (self.name + ".state.json")

    def _load_od_state(self) -> dict:
        state_path = self._od_state_path()
        if state_path.exists():
            return json.loads(state_path.read_text())
        raw = pathlib.Path(str(self)).read_text()
        state = _parse_raw_od_template(raw)
        state_path.write_text(json.dumps(state))
        return state

    def _save_od_state(self, state: dict) -> None:
        self._od_state_path().write_text(json.dumps(state))

    def _is_od_clk_voltage(self) -> bool:
        return self.name == "pp_od_clk_voltage"

    def _is_fan_curve(self) -> bool:
        return self.name == "fan_curve" and self.parent.name == "fan_ctrl"

    def _load_fan_curve_state(self) -> dict:
        state_path = self._od_state_path()
        if state_path.exists():
            return json.loads(state_path.read_text())
        raw = pathlib.Path(str(self)).read_text()
        points = [
            {"index": int(m.group(1)), "temp": int(m.group(2)), "pwm": int(m.group(3))}
            for m in (_OD_FAN_CURVE_POINT_RE.match(line) for line in raw.splitlines())
            if m
        ]
        temp_m = _OD_FAN_CURVE_TEMP_RANGE_RE.search(raw)
        pwm_m = _OD_FAN_CURVE_PWM_RANGE_RE.search(raw)
        state = {
            "points": points,
            "firmware_points": [dict(p) for p in points],
            "temp_range": [int(temp_m.group(1)), int(temp_m.group(2))] if temp_m else None,
            "pwm_range": [int(pwm_m.group(1)), int(pwm_m.group(2))] if pwm_m else None,
            "pending": {},
        }
        self._od_state_path().write_text(json.dumps(state))
        return state

    def _save_fan_curve_state(self, state: dict) -> None:
        self._od_state_path().write_text(json.dumps(state))

    @staticmethod
    def _format_fan_curve_state(state: dict) -> str:
        lines = [f"{p['index']}: {p['temp']}C {p['pwm']}%" for p in state["points"]]
        if state.get("temp_range") or state.get("pwm_range"):
            lines.append("OD_RANGE:")
            if state.get("temp_range"):
                lo, hi = state["temp_range"]
                lines.append(f"FAN_CURVE(hotspot temp): {lo}C {hi}C")
            if state.get("pwm_range"):
                lo, hi = state["pwm_range"]
                lines.append(f"FAN_CURVE(fan speed): {lo}% {hi}%")
        return "\n".join(lines) + "\n"

    def _device_dir(self) -> pathlib.Path | None:
        """The PCI device directory this path lives under (the child of
        `bus/pci/devices`), or None when the path is not under one."""
        for parent in self.parents:
            if parent.parent.name == "devices":
                return parent
        return None

    def _device_status(self) -> str | None:
        device_dir = self._device_dir()
        if device_dir is None:
            return None
        status = pathlib.Path(str(device_dir)) / "power" / "runtime_status"
        if not status.exists():
            return None
        return status.read_text().strip()

    def _is_pm_unsafe(self) -> bool:
        """Whether this is an attribute the real card refuses to serve while
        it is runtime-suspended (`_PM_UNSAFE_NAMES` and everything under
        `hwmon/` and `gpu_od/`)."""
        if "hwmon" in self.parts:
            return True
        return "gpu_od" in self.parts or self.name in _PM_UNSAFE_NAMES

    def _raise_if_suspended_access(self) -> None:
        """Fail a suspended-device access with EBUSY, as the kernel does."""
        if self._is_pm_unsafe() and self._device_status() == "suspended":
            raise OSError(errno.EBUSY, "Device or resource busy", str(self))

    def _is_pm_control(self) -> bool:
        return self.name == "control" and self.parent.name == "power"

    def _write_pm_control(self, data, *args, **kwargs):
        """Model the kernel's `power/control` file.

        Writing `on` disables runtime PM for the device and the runtime-PM
        core resumes it (`pm_runtime_forbid()` -> `__pm_runtime_resume()` in
        `drivers/base/power/runtime.c`). That resume is the mechanism the
        daemon's wake path relies on, so the fake provides it: without it the
        fake could only ever exercise the refusal path, which is how the
        original defect stayed invisible. Writing `auto` re-enables runtime PM
        and, as on the real device, does not suspend the card on the spot (the
        autosuspend timer would; a test models that by writing `suspended`
        into `power/runtime_status` itself).

        A card built with `control_resumes=False` carries the marker file
        `power/.no_resume_on_control` and models the other real case: the
        write lands, the device stays down (a resume the runtime-PM core
        could not complete). That is what a wake attempt that fails must
        report honestly, so it needs a card that behaves that way.
        """
        value = str(data).strip()
        written = super().write_text(data, *args, **kwargs)
        device_dir = pathlib.Path(str(self.parent.parent))
        resumes = not (self.parent / NO_RESUME_MARKER).exists()
        if value == "on" and resumes:
            (device_dir / "power" / "runtime_status").write_text("active\n")
            (device_dir / "power_state").write_text("D0\n")
        return written

    def read_text(self, *args, **kwargs):
        self._record("read")
        self._raise_if_suspended_access()
        if self._is_od_clk_voltage():
            return _format_od_state(self._load_od_state())
        if self._is_fan_curve():
            return self._format_fan_curve_state(self._load_fan_curve_state())
        return super().read_text(*args, **kwargs)

    def write_text(self, data, *args, **kwargs):
        self._record("write")
        self._raise_if_suspended_access()
        if self._is_pm_control():
            return self._write_pm_control(data, *args, **kwargs)
        if self._is_od_clk_voltage():
            state = self._load_od_state()
            cmd = data.strip()
            if cmd == "c":
                if state["pending_vddgfx"] is not None:
                    rng = state.get("vddgfx_range")
                    if rng is None or (rng[0] <= state["pending_vddgfx"] <= rng[1]):
                        state["vddgfx_offset"] = state["pending_vddgfx"]
                    state["pending_vddgfx"] = None
                if state["pending_sclk"] is not None:
                    rng = state.get("sclk_range")
                    if rng is None or (rng[0] <= state["pending_sclk"] <= rng[1]):
                        state["sclk_offset"] = state["pending_sclk"]
                    state["pending_sclk"] = None
            else:
                m_vo = _VO_CMD_RE.match(cmd)
                m_s1 = _S1_CMD_RE.match(cmd)
                if m_vo:
                    state["pending_vddgfx"] = int(m_vo.group(1))
                elif m_s1:
                    state["pending_sclk"] = int(m_s1.group(1))
                # else: unknown command; real kernel would return -EINVAL,
                # here we simply ignore it (no state change).
            self._save_od_state(state)
            return len(data)
        if self._is_fan_curve():
            state = self._load_fan_curve_state()
            cmd = data.strip()
            if cmd == "c":
                # The driver always rewrites the *entire* curve before
                # committing (docs card body item 2: "write points ... then
                # c"), so a commit replaces the full point set with
                # whatever was staged since the last commit/reset.
                if state["pending"]:
                    state["points"] = sorted(
                        (
                            {"index": int(idx_str), "temp": pt["temp"], "pwm": pt["pwm"]}
                            for idx_str, pt in state["pending"].items()
                        ),
                        key=lambda p: p["index"],
                    )
                state["pending"] = {}
            elif cmd == "r":
                # Reset to firmware defaults: discard pending edits and
                # restore the original (pre-edit) point set.
                state["points"] = [dict(p) for p in state["firmware_points"]]
                state["pending"] = {}
            else:
                m = _FAN_CURVE_POINT_CMD_RE.match(cmd)
                if m:
                    idx, temp, pwm = int(m.group(1)), int(m.group(2)), int(m.group(3))
                    state["pending"][str(idx)] = {"temp": temp, "pwm": pwm}
                # else: unknown command, ignored (matches real kernel -EINVAL).
            self._save_fan_curve_state(state)
            return len(data)
        return super().write_text(data, *args, **kwargs)

    @classmethod
    def install(cls, log: list, root: pathlib.Path) -> None:
        cls._access_log = log
        cls._log_root = root

    @classmethod
    def uninstall(cls) -> None:
        cls._access_log = None
        cls._log_root = None

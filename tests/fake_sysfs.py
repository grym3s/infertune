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
    real kernel behaviour closely enough for driver tests.
"""

from __future__ import annotations

import json
import pathlib
import re


DISCRETE_PCI_ID = "0000:03:00.0"
IGPU_PCI_ID = "0000:00:08.0"

DISCRETE_VENDOR = "0x1002"
DISCRETE_DEVICE = "0x7551"
DISCRETE_SUBSYS_VENDOR = "0x1043"
DISCRETE_SUBSYS_DEVICE = "0x0626"
DISCRETE_CLASS = "0x030000"

IGPU_DEVICE = "0x164e"
IGPU_CLASS = "0x030000"

DEFAULT_POWER_CAP_MIN_UW = 100_000_000
DEFAULT_POWER_CAP_MAX_UW = 300_000_000
DEFAULT_POWER_CAP_DEFAULT_UW = 250_000_000
DEFAULT_POWER_CAP_UW = 250_000_000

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


def build_fake_sysfs(
    tmp_path: pathlib.Path,
    discrete_suspended: bool = False,
    include_igpu: bool = True,
) -> "AccessTrackingPath":
    """Build the fake sysfs tree and return its root (to pass as `sysfs_root`)."""
    sysfs_root = tmp_path / "sys"
    pci_devices = sysfs_root / "bus" / "pci" / "devices"
    pci_devices.mkdir(parents=True, exist_ok=True)

    discrete_dir = pci_devices / DISCRETE_PCI_ID
    _build_discrete_card(discrete_dir, sysfs_root, suspended=discrete_suspended)

    if include_igpu:
        igpu_dir = pci_devices / IGPU_PCI_ID
        _build_igpu(igpu_dir, sysfs_root)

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

    def read_text(self, *args, **kwargs):
        self._record("read")
        if self._is_od_clk_voltage():
            return _format_od_state(self._load_od_state())
        return super().read_text(*args, **kwargs)

    def write_text(self, data, *args, **kwargs):
        self._record("write")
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
        return super().write_text(data, *args, **kwargs)

    @classmethod
    def install(cls, log: list, root: pathlib.Path) -> None:
        cls._access_log = log
        cls._log_root = root

    @classmethod
    def uninstall(cls) -> None:
        cls._access_log = None
        cls._log_root = None

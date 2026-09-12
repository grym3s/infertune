"""Linux amdgpu sysfs/hwmon driver (docs/ARCHITECTURE.md, docs/SAFETY.md S2/S3).

Discovers AMD GPUs bound to the `amdgpu` kernel driver by walking
`/sys/bus/pci/devices/*`, reads telemetry and limits from the matching
`hwmon` directory and a handful of `device/` attribute files, and applies
mutations through sysfs with read-back verification.

Sysfs layout this module depends on (relative to a device directory such as
`/sys/bus/pci/devices/0000:03:00.0`):

    vendor, device, subsystem_vendor, subsystem_device, class   (hex strings)
    driver                              symlink, basename must be "amdgpu"
    power_state                         PM-safe (see below)
    power/control                       PM-safe ("auto" | "on")
    power/runtime_status                PM-safe ("active" | "suspended" | ...)
    power/runtime_suspended_time        PM-safe (ms asleep, monotonic counter)
    product_name                        optional; falls back to a vendor table
    gpu_busy_percent, mem_info_vram_used, mem_info_gtt_total
    pp_od_clk_voltage                   OD_SCLK / OD_VDDGFX_OFFSET / OD_RANGE
    gpu_od/fan_ctrl/fan_curve           RDNA3/4 OD fan-curve interface (see below)
    hwmon/hwmonN/
        temp1_input, temp1_label ("edge")
        temp2_input, temp2_label ("junction")
        temp3_input, temp3_label ("mem")
        power1_average (preferred) or power1_input   (microwatts)
        power1_cap, power1_cap_min, power1_cap_max, power1_cap_default (microwatts)
        fan1_input                                    (RPM)
        pwm1, pwm1_enable                             (0..255, 1=manual/2=auto)
        freq1_input, freq2_input                      (Hz; optional)
        in0_input                                     (mV)

Runtime PM (docs/SAFETY.md S2): the four files listed as "PM-safe" above are
the *only* files this driver reads while `power/runtime_status` reports
`suspended`. Everything else (hwmon, `gpu_busy_percent`, `mem_info_vram_used`,
`mem_info_gtt_total`, `pp_od_clk_voltage`, `gpu_od/fan_ctrl/fan_curve`) is
read only when the device is not suspended; existence *checks*
(`Path.exists()`/`stat()`, never `read_text()`) on those same files are
PM-safe and used for best-effort capability detection on a card seen asleep
before its first full probe.

pp_od_clk_voltage sections this parser understands (RDNA3/4 offset mode):

    OD_SCLK:
    0Mhz
    OD_VDDGFX_OFFSET:
    0mV
    OD_RANGE:
    SCLK_OFFSET:     -500Mhz        500Mhz
    VDDGFX_OFFSET:     -300mV        0mV

`OD_SCLK` holding a single "<int>Mhz" line is the RDNA3/4 offset form; an
`OD_SCLK` section with two `N: <freq>Mhz` lines is the legacy absolute-clock
form and does not support an offset -> clock offset is Unsupported. Absence
of an `OD_RANGE` `SCLK_OFFSET` line likewise means clock offset is
Unsupported, independent of the OD_SCLK form.

`gpu_od/fan_ctrl/fan_curve` (RDNA3/4 OD fan-curve interface): some cards
(observed: an RDNA4 R9700 under kernel 7.1.9) expose hwmon `pwm1`,
`pwm1_min`, `pwm1_max`, `fan1_enable`, `fan1_target`, `fan1_input`, but no
`pwm1_enable` at all, and instead control the fan curve through this file.
It lists up to 5 points as "N: <temp>C <pwm>%" plus an OD_RANGE block

    0: 30C 20%
    1: 50C 35%
    ...
    OD_RANGE:
    FAN_CURVE(hotspot temp): 0C 100C
    FAN_CURVE(fan speed): 0% 100%

Writing a curve is "N temp pwm" per point (plain integers, no C/% suffix)
followed by "c" to commit; "r" resets to the firmware default curve. This
driver treats `fan_curve`'s existence as `supports.fan_control = True` and
prefers it over the legacy `pwm1_enable` path for curve/auto mode whenever
present; `gpu_od/fan_ctrl/fan_minimum_pwm` is a firmware floor knob, not a
manual-pwm control, so manual mode is Unsupported on a card that only has
this interface (curve and auto still work) -- manual pwm requires a
`pwm1_enable` sibling.
"""

from __future__ import annotations

import os
import pathlib
import re
import time
from dataclasses import dataclass, field, replace as dataclasses_replace
from typing import TYPE_CHECKING

from daemon.drivers.base import BaseDriver
from shared import safety
from shared.protocol import (
    ERROR_DRIVER_ERROR,
    ERROR_GPU_ASLEEP,
    ERROR_GPU_NOT_FOUND,
    ERROR_UNSUPPORTED,
    LIMITS_SOURCE_CACHED,
    LIMITS_SOURCE_LIVE,
    LIMITS_SOURCE_UNKNOWN,
    ClockSample,
    FanState,
    GpuInfo,
    GpuState,
    JsonRpcError,
    Limits,
    Range,
    RuntimePmState,
    TelemetrySample,
    TempLimits,
    TempSample,
)

if TYPE_CHECKING:
    from daemon.state import DaemonState, LimitsCache

#: PCI vendor id for AMD.
VENDOR_AMD = "0x1002"

#: PCI class code prefix for display controllers (VGA/3D/other), e.g.
#: 0x030000 (VGA), 0x030200 (3D controller).
PCI_DISPLAY_CLASS_PREFIX = "0x03"

#: The only kernel driver name we treat as "this is a usable amdgpu device".
AMDGPU_DRIVER_NAME = "amdgpu"

#: Fallback product names by PCI device id, used when `product_name` is
#: missing from sysfs (older kernels don't expose it for every ASIC).
VENDOR_PRODUCT_TABLE: dict[str, str] = {
    "0x7551": "AMD Radeon AI PRO R9700",
}

#: docs/SAFETY.md S2: the only files read while `power/runtime_status` is
#: "suspended".
_PM_SAFE_FILES = ("power/runtime_status", "power_state", "power/control", "power/runtime_suspended_time")

_TEMP_LABELS = ("edge", "junction", "mem")

_OD_SCLK_OFFSET_RE = re.compile(r"^\s*(-?\d+)\s*Mhz\s*$", re.IGNORECASE)
_OD_SCLK_ABSOLUTE_RE = re.compile(r"^\s*\d+:\s*(-?\d+)\s*Mhz", re.IGNORECASE)
_OD_VDDGFX_OFFSET_RE = re.compile(r"^\s*(-?\d+)\s*mV\s*$", re.IGNORECASE)
_OD_RANGE_LINE_RE = re.compile(r"^\s*([A-Z_]+):\s*(-?\d+)\s*Mhz\s+(-?\d+)\s*Mhz\s*$", re.IGNORECASE)
_OD_RANGE_MV_LINE_RE = re.compile(r"^\s*([A-Z_]+):\s*(-?\d+)\s*mV\s+(-?\d+)\s*mV\s*$", re.IGNORECASE)
_DPM_CURRENT_RE = re.compile(r"(-?\d+)\s*Mhz")

#: `gpu_od/fan_ctrl/fan_curve` (RDNA3/4 OD fan-curve interface): up to 5
#: point lines "N: <temp>C <pwm>%" plus an OD_RANGE block giving the valid
#: temp/pwm ranges. Written by index: "N temp pwm" per point, then "c" to
#: commit or "r" to reset to firmware defaults (see module docstring).
_FAN_CURVE_POINT_RE = re.compile(r"^\s*(\d+):\s*(-?\d+)C\s+(-?\d+)%\s*$", re.IGNORECASE)
_FAN_CURVE_TEMP_RANGE_RE = re.compile(r"FAN_CURVE\(hotspot temp\):\s*(-?\d+)C\s+(-?\d+)C", re.IGNORECASE)
_FAN_CURVE_PWM_RANGE_RE = re.compile(r"FAN_CURVE\(fan speed\):\s*(-?\d+)%\s+(-?\d+)%", re.IGNORECASE)


@dataclass
class _OdInfo:
    """Parsed `pp_od_clk_voltage`."""

    sclk_offset_mhz: float | None = None
    vddgfx_offset_mv: float | None = None
    sclk_offset_range: tuple[float, float] | None = None
    vddgfx_offset_range: tuple[float, float] | None = None


@dataclass
class _GpuHandle:
    """Everything the driver needs to talk to one discovered GPU, cached
    across calls so that non-discovery methods never re-walk /sys or
    re-probe hwmon (which would violate S2 if the card is asleep).
    """

    pci_id: str
    device_dir: pathlib.Path
    hwmon_dir: pathlib.Path | None
    vendor_id: str
    device_id: str
    subsystem: str | None
    name: str
    supports_runtime_pm: bool
    supports_power_cap: bool
    supports_voltage_offset: bool
    supports_clock_offset: bool
    supports_fan_control: bool
    power_cap_range_w: tuple[float, float, float] | None  # (min, max, default)
    voltage_offset_range_mv: tuple[float, float] | None
    clock_offset_range_mhz: tuple[float, float] | None
    temp_labels: dict[str, str] = field(default_factory=dict)  # label -> "tempN"
    fully_probed: bool = True
    #: Cached from the last awake full probe (docs/SAFETY.md S2): reading
    #: mem_info_vram_total is only ever safe while awake, so a suspended
    #: reused-handle must reuse this cached value instead of re-reading it.
    vram_mb: int | None = None

    # Cached "last known while awake" state, used so get_state() can answer
    # without touching hwmon while the card is suspended. None means
    # "genuinely unknown" (never observed while awake and no on-disk
    # cache yet) and must never be reported to callers as 0 (docs/SAFETY.md
    # S2 / W3b): a fabricated 0 W power cap or 0 mV offset both read as
    # valid, safety.clamp()-acceptable values.
    last_power_cap_w: float | None = None
    last_voltage_offset_mv: int | None = None
    last_clock_offset_mhz: int | None = None
    last_fan: FanState = field(default_factory=lambda: FanState(mode="auto", pwm_pct=None, curve=None))
    last_stock: bool = True

    # -- gpu_od/fan_ctrl/fan_curve (RDNA3/4 OD fan-curve interface) --
    #: Set only when `gpu_od/fan_ctrl/fan_curve` exists on this device; when
    #: set, this interface is preferred over legacy pwm1_enable for curve
    #: and auto modes (docs card body item 2). `None` when the card has no
    #: OD fan-curve file at all (pure legacy pwm1/pwm1_enable card) or, on
    #: a suspended-existence-only handle, until the next full probe.
    fan_curve_path: pathlib.Path | None = None
    #: (min, max) junction temp °C the OD_RANGE block reports for this
    #: interface's curve points; `None` when not yet known (unprobed).
    fan_curve_temp_range: tuple[float, float] | None = None
    #: (min, max) pwm % the OD_RANGE block reports for this interface.
    fan_curve_pwm_range: tuple[float, float] | None = None
    #: Hardware point-count limit for `gpu_od/fan_ctrl/fan_curve` (real
    #: RDNA3/4 parts expose 5 slots).
    fan_curve_max_points: int = 5


class LinuxSysfsDriver(BaseDriver):
    """`BaseDriver` implementation backed by `/sys/bus/pci` + hwmon."""

    name = "amdgpu"

    def __init__(
        self,
        sysfs_root: str | os.PathLike = "/sys",
        require_root: bool = True,
        state: "DaemonState | None" = None,
    ):
        self._root = sysfs_root if isinstance(sysfs_root, pathlib.PurePath) else pathlib.Path(sysfs_root)
        self._pci_devices_dir = self._root / "bus" / "pci" / "devices"
        self._require_root_check = require_root
        self._handles: dict[str, _GpuHandle] = {}
        self._fan_curves: dict[str, list[list[float]]] = {}
        #: docs/SAFETY.md S2 / W3b: the daemon's persisted state, used for
        #: (a) the per-GPU-identity `Limits` cache so a card that has never
        #: been probed while awake can still answer get_limits with real
        #: ranges, and (b) the last-applied `GpuState` so get_state while
        #: asleep never fabricates zeros. Optional so tests can construct a
        #: driver with no persistence at all (falls back to nulls/unknown).
        self._state = state
        self._limits_cache = state.limits_cache if state is not None else None
        #: GPU ids whose Limits cache has already been refreshed since the
        #: last time they were observed asleep (or since driver start);
        #: cleared whenever the card is next seen suspended so the next
        #: wake triggers exactly one refresh (comment thread item (b)).
        self._awake_refreshed: set[str] = set()

    # -----------------------------------------------------------------
    # Low-level sysfs I/O (every read/write funnels through these two so
    # tests can wrap them to assert on which paths were touched).
    # -----------------------------------------------------------------

    def _read(self, path: pathlib.Path) -> str:
        try:
            return path.read_text().strip()
        except OSError as exc:
            raise JsonRpcError(ERROR_DRIVER_ERROR, f"failed reading {path}: {exc}") from exc

    def write_sysfs(self, path: pathlib.Path, value: str) -> str:
        """Write `value` to `path` and return the read-back content.

        This is the single write path for every mutation (docs/SAFETY.md
        S3): callers snapshot the previous value themselves (via `_read`)
        before calling this, and restore it on failure.
        """
        try:
            path.write_text(value)
        except OSError as exc:
            raise JsonRpcError(ERROR_DRIVER_ERROR, f"failed writing {path}: {exc}") from exc
        return self._read(path)

    def _require_root(self) -> None:
        if not self._require_root_check:
            return
        if os.geteuid() != 0:
            raise JsonRpcError(ERROR_DRIVER_ERROR, 
                "mutating GPU state requires root privileges; run tunerd as root "
                "(see docs/SAFETY.md S5)"
            )

    # -----------------------------------------------------------------
    # Discovery
    # -----------------------------------------------------------------

    def list_gpus(self) -> list[GpuInfo]:
        if not self._pci_devices_dir.is_dir():
            return []
        infos: list[GpuInfo] = []
        for device_dir in sorted(self._pci_devices_dir.iterdir()):
            handle = self._probe_device(device_dir)
            if handle is None:
                continue
            self._handles[handle.pci_id] = handle
            infos.append(self._handle_to_gpu_info(handle))
        return infos

    def _probe_device(self, device_dir: pathlib.Path) -> _GpuHandle | None:
        vendor_path = device_dir / "vendor"
        class_path = device_dir / "class"
        driver_path = device_dir / "driver"
        if not vendor_path.exists() or not class_path.exists():
            return None
        vendor_id = self._read(vendor_path)
        if vendor_id.lower() != VENDOR_AMD:
            return None
        pci_class = self._read(class_path).lower()
        if not pci_class.startswith(PCI_DISPLAY_CLASS_PREFIX):
            return None
        if not driver_path.is_symlink() and not driver_path.exists():
            return None
        bound_driver = os.path.basename(os.readlink(driver_path)) if driver_path.is_symlink() else driver_path.name
        if bound_driver != AMDGPU_DRIVER_NAME:
            return None

        pci_id = device_dir.name  # PCI address string, e.g. "0000:03:00.0"; the identity, never a card number.
        device_id = self._read(device_dir / "device") if (device_dir / "device").exists() else "0x0000"
        subsystem = None
        sv = device_dir / "subsystem_vendor"
        sd = device_dir / "subsystem_device"
        if sv.exists() and sd.exists():
            subsystem = f"{self._read(sv)}:{self._read(sd)}"

        status = self._read(device_dir / "power" / "runtime_status") if (device_dir / "power" / "runtime_status").exists() else "unknown"
        control = self._read(device_dir / "power" / "control") if (device_dir / "power" / "control").exists() else "on"
        supports_runtime_pm = control == "auto"

        prior = self._handles.get(pci_id)
        if status == "suspended":
            # S2: never probe hwmon / pp_* while asleep. Reuse the previous
            # full probe if we have one; otherwise build a capability-only
            # handle using PM-safe *existence* checks (os.path.exists /
            # os.stat on hwmon/power1_cap*, pwm1, pwm1_enable,
            # pp_od_clk_voltage): stat() on a sysfs attribute does not
            # invoke the attribute's show() method and does not wake the
            # card, unlike read_text(). This lets `supports.*` and the
            # GUI reflect real capabilities instead of going dark just
            # because the card happens to be asleep the first time it's
            # seen (W3b).
            if prior is not None and prior.fully_probed:
                self._awake_refreshed.discard(pci_id)
                return _GpuHandle(
                    **{**prior.__dict__, "supports_runtime_pm": supports_runtime_pm}
                )
            # Card asleep and never fully probed (or a previous probe was
            # itself only existence-based): mark it for re-probe once
            # actually seen awake, but still report best-effort capability
            # existence right now so list_gpus()/get_limits() don't have
            # to lie about the card supporting nothing.
            self._awake_refreshed.discard(pci_id)
            hwmon_dir = self._find_hwmon_dir(device_dir)  # directory listing only, no attribute content read
            supports_power_cap = bool(
                hwmon_dir
                and (hwmon_dir / "power1_cap_min").exists()
                and (hwmon_dir / "power1_cap_max").exists()
            )
            supports_fan_control = bool(
                (hwmon_dir and (hwmon_dir / "pwm1").exists() and (hwmon_dir / "pwm1_enable").exists())
                or (device_dir / "gpu_od" / "fan_ctrl" / "fan_curve").exists()
            )
            od_path = device_dir / "pp_od_clk_voltage"
            has_od = od_path.exists()
            # Existence alone can't distinguish the RDNA3/4 offset form
            # from the legacy absolute-clock form (that needs the file's
            # *contents*, which S2 forbids reading here); optimistically
            # report support when the file exists. `_probe_device` runs
            # again and corrects this the first time the card is seen
            # awake.
            supports_voltage_offset = has_od
            supports_clock_offset = has_od
            name = VENDOR_PRODUCT_TABLE.get(device_id, f"AMD GPU {device_id}")
            return _GpuHandle(
                pci_id=pci_id,
                device_dir=device_dir,
                hwmon_dir=hwmon_dir,
                vendor_id=vendor_id,
                device_id=device_id,
                subsystem=subsystem,
                name=name,
                supports_runtime_pm=supports_runtime_pm,
                supports_power_cap=supports_power_cap,
                supports_voltage_offset=supports_voltage_offset,
                supports_clock_offset=supports_clock_offset,
                supports_fan_control=supports_fan_control,
                power_cap_range_w=None,
                voltage_offset_range_mv=None,
                clock_offset_range_mhz=None,
                fully_probed=False,
            )

        hwmon_dir = self._find_hwmon_dir(device_dir)
        name = self._read(device_dir / "product_name") if (device_dir / "product_name").exists() else VENDOR_PRODUCT_TABLE.get(device_id, f"AMD GPU {device_id}")

        temp_labels = self._probe_temp_labels(hwmon_dir) if hwmon_dir else {}

        power_cap_range_w = None
        supports_power_cap = False
        if hwmon_dir:
            cmin = hwmon_dir / "power1_cap_min"
            cmax = hwmon_dir / "power1_cap_max"
            cdef = hwmon_dir / "power1_cap_default"
            if cmin.exists() and cmax.exists():
                lo = int(self._read(cmin)) / 1_000_000
                hi = int(self._read(cmax)) / 1_000_000
                dflt = int(self._read(cdef)) / 1_000_000 if cdef.exists() else lo
                power_cap_range_w = (lo, hi, dflt)
                supports_power_cap = True

        od_info = None
        od_path = device_dir / "pp_od_clk_voltage"
        if od_path.exists():
            od_info = self._parse_od_clk_voltage(self._read(od_path))

        supports_voltage_offset = od_info is not None and od_info.vddgfx_offset_range is not None
        supports_clock_offset = od_info is not None and od_info.sclk_offset_range is not None and od_info.sclk_offset_mhz is not None

        # RDNA3/4 OD fan-curve interface (docs card body item 1/2): a
        # per-point hardware curve editable via `gpu_od/fan_ctrl/fan_curve`,
        # present on cards (like the real R9700 this driver targets) that
        # expose no `pwm1_enable` at all. Preferred over the legacy
        # pwm1_enable+pwm1 manual/curve-loop path when both are present.
        fan_curve_path = None
        fan_curve_temp_range = None
        fan_curve_pwm_range = None
        od_fan_curve_path = device_dir / "gpu_od" / "fan_ctrl" / "fan_curve"
        if od_fan_curve_path.exists():
            fan_curve_path = od_fan_curve_path
            fan_curve_temp_range, fan_curve_pwm_range = self._parse_fan_curve_ranges(self._read(od_fan_curve_path))

        has_pwm1_enable = bool(hwmon_dir and (hwmon_dir / "pwm1").exists() and (hwmon_dir / "pwm1_enable").exists())
        supports_fan_control = bool(fan_curve_path is not None or has_pwm1_enable)

        vram_mb = None
        vram_total_path = device_dir / "mem_info_vram_total"
        if vram_total_path.exists():
            try:
                vram_mb = int(int(self._read(vram_total_path)) / (1024 * 1024))
            except (OSError, ValueError):
                vram_mb = None

        return _GpuHandle(
            pci_id=pci_id,
            device_dir=device_dir,
            hwmon_dir=hwmon_dir,
            vendor_id=vendor_id,
            device_id=device_id,
            subsystem=subsystem,
            name=name,
            supports_runtime_pm=supports_runtime_pm,
            supports_power_cap=supports_power_cap,
            supports_voltage_offset=supports_voltage_offset,
            supports_clock_offset=supports_clock_offset,
            supports_fan_control=supports_fan_control,
            power_cap_range_w=power_cap_range_w,
            voltage_offset_range_mv=od_info.vddgfx_offset_range if od_info else None,
            clock_offset_range_mhz=od_info.sclk_offset_range if od_info else None,
            temp_labels=temp_labels,
            fully_probed=True,
            vram_mb=vram_mb,
            last_power_cap_w=power_cap_range_w[2] if power_cap_range_w else None,
            last_voltage_offset_mv=int(od_info.vddgfx_offset_mv) if od_info and od_info.vddgfx_offset_mv is not None else (0 if supports_voltage_offset else None),
            last_clock_offset_mhz=int(od_info.sclk_offset_mhz) if od_info and od_info.sclk_offset_mhz is not None else None,
            fan_curve_path=fan_curve_path,
            fan_curve_temp_range=fan_curve_temp_range,
            fan_curve_pwm_range=fan_curve_pwm_range,
        )

    def _find_hwmon_dir(self, device_dir: pathlib.Path) -> pathlib.Path | None:
        hwmon_base = device_dir / "hwmon"
        if not hwmon_base.is_dir():
            return None
        children = sorted(p for p in hwmon_base.iterdir() if p.is_dir())
        return children[0] if children else None

    def _probe_temp_labels(self, hwmon_dir: pathlib.Path) -> dict[str, str]:
        labels: dict[str, str] = {}
        for n in range(1, 8):
            label_path = hwmon_dir / f"temp{n}_label"
            input_path = hwmon_dir / f"temp{n}_input"
            if label_path.exists() and input_path.exists():
                labels[self._read(label_path).lower()] = f"temp{n}"
        return labels

    def _parse_od_clk_voltage(self, text: str) -> _OdInfo:
        info = _OdInfo()
        section = None
        sclk_lines: list[str] = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.upper().rstrip(":") in ("OD_SCLK", "OD_VDDGFX_OFFSET", "OD_RANGE") and line.endswith(":"):
                section = line.upper().rstrip(":")
                continue
            if section == "OD_SCLK":
                sclk_lines.append(line)
            elif section == "OD_VDDGFX_OFFSET":
                m = _OD_VDDGFX_OFFSET_RE.match(line)
                if m:
                    info.vddgfx_offset_mv = float(m.group(1))
            elif section == "OD_RANGE":
                m = _OD_RANGE_LINE_RE.match(line)
                if m and m.group(1).upper() == "SCLK_OFFSET":
                    info.sclk_offset_range = (float(m.group(2)), float(m.group(3)))
                    continue
                m2 = _OD_RANGE_MV_LINE_RE.match(line)
                if m2 and m2.group(1).upper() == "VDDGFX_OFFSET":
                    info.vddgfx_offset_range = (float(m2.group(2)), float(m2.group(3)))

        # OD_SCLK with a single "<n>Mhz" line is the RDNA3/4 offset form;
        # two "N: <freq>Mhz" lines is the legacy absolute-clock form, which
        # does not represent an offset.
        if len(sclk_lines) == 1:
            m = _OD_SCLK_OFFSET_RE.match(sclk_lines[0])
            if m:
                info.sclk_offset_mhz = float(m.group(1))
        return info

    def _parse_fan_curve_ranges(self, text: str) -> tuple[tuple[float, float] | None, tuple[float, float] | None]:
        """Parse the OD_RANGE block of `gpu_od/fan_ctrl/fan_curve` for the
        valid (temp_min, temp_max) and (pwm_min, pwm_max), e.g.::

            FAN_CURVE(hotspot temp): 0C 100C
            FAN_CURVE(fan speed): 0% 100%

        Returns (None, None) if the ranges aren't present (e.g. a raw dump
        with only point lines).
        """
        temp_range = None
        pwm_range = None
        m = _FAN_CURVE_TEMP_RANGE_RE.search(text)
        if m:
            temp_range = (float(m.group(1)), float(m.group(2)))
        m2 = _FAN_CURVE_PWM_RANGE_RE.search(text)
        if m2:
            pwm_range = (float(m2.group(1)), float(m2.group(2)))
        return temp_range, pwm_range

    def _parse_fan_curve_points(self, text: str) -> list[list[float]]:
        """Parse the current point list out of `gpu_od/fan_ctrl/fan_curve`
        text, e.g. "0: 30C 20%\\n1: 60C 40%\\n...". Points come back sorted
        by index, [temp_c, pwm_pct] pairs."""
        points: list[tuple[int, float, float]] = []
        for raw_line in text.splitlines():
            m = _FAN_CURVE_POINT_RE.match(raw_line)
            if m:
                points.append((int(m.group(1)), float(m.group(2)), float(m.group(3))))
        points.sort(key=lambda p: p[0])
        return [[t, p] for _, t, p in points]

    def _handle_to_gpu_info(self, handle: _GpuHandle) -> GpuInfo:
        # docs/SAFETY.md S2: vram total is only ever read during a real
        # (awake) `_probe_device` call and cached on the handle
        # (`handle.vram_mb`); never re-read here, since this method also
        # runs for a suspended card's reused handle.
        return GpuInfo(
            id=handle.pci_id,
            name=handle.name,
            vendor_id=handle.vendor_id,
            device_id=handle.device_id,
            subsystem=handle.subsystem,
            bus=handle.pci_id,
            driver=AMDGPU_DRIVER_NAME,
            vram_mb=handle.vram_mb,
            supports=_supports_from_handle(handle),
        )

    def _get_handle(self, gpu: str) -> _GpuHandle:
        handle = self._handles.get(gpu)
        if handle is None:
            raise JsonRpcError(ERROR_GPU_NOT_FOUND, f"no GPU with id {gpu!r}; call list_gpus() first")
        return handle

    # -----------------------------------------------------------------
    # Runtime PM (S2)
    # -----------------------------------------------------------------

    def _read_pm_state(self, handle: _GpuHandle) -> tuple[bool, RuntimePmState, float]:
        """Read only the four PM-safe files. Returns (awake, RuntimePmState, runtime_suspended_time_s)."""
        status_path = handle.device_dir / "power" / "runtime_status"
        control_path = handle.device_dir / "power" / "control"
        power_state_path = handle.device_dir / "power_state"
        suspended_time_path = handle.device_dir / "power" / "runtime_suspended_time"

        status = self._read(status_path) if status_path.exists() else "unknown"
        control = self._read(control_path) if control_path.exists() else None
        # power_state is read for completeness (it is PM-safe) even though
        # we don't currently surface it on the wire; touching it here keeps
        # the "read only these four files while suspended" contract exact.
        if power_state_path.exists():
            self._read(power_state_path)
        suspended_time_ms = 0.0
        if suspended_time_path.exists():
            try:
                suspended_time_ms = float(self._read(suspended_time_path))
            except (OSError, ValueError):
                suspended_time_ms = 0.0

        awake = status != "suspended"
        pm_status = status if status in ("active", "suspended") else "unknown"
        return awake, RuntimePmState(status=pm_status, control=control), suspended_time_ms / 1000.0

    def read_runtime_suspended_time_s(self, gpu: str) -> float | None:
        """Seconds `gpu` has spent runtime-suspended, from the monotonic
        `power/runtime_suspended_time` counter (PM-safe, docs/SAFETY.md S2:
        the one file a caller may read at any time and any rate).

        The counter only advances for time the device actually spent
        suspended, so an increase seen between two reads means a
        suspend/wake cycle happened in between. A missing or unreadable
        file is reported as None, never as a fabricated 0.0 (which would
        read as "never suspended").
        """
        handle = self._get_handle(gpu)
        path = handle.device_dir / "power" / "runtime_suspended_time"
        if not path.exists():
            return None
        try:
            return float(self._read(path)) / 1000.0
        except (JsonRpcError, ValueError):
            return None

    # -----------------------------------------------------------------
    # VRAM eviction guard (docs/SAFETY.md S2, project KB
    # [[dgpu-vram-eviction-hazard]]).
    #
    # Both measurements live in `mem_info_*`, which S2 lists among the
    # attributes that must never be read while the card is suspended, so
    # both reads are gated on the device being awake and re-check existence
    # with an attribute `stat` first. None is returned rather than a
    # fabricated 0 whenever the data is not honestly available.
    # -----------------------------------------------------------------

    def _mem_info_bytes(self, handle: _GpuHandle, attribute: str) -> int | None:
        """Read one `mem_info_*` byte-count attribute, PM-safely.

        Existence is checked with `Path.exists()` (a stat, which does not
        run the attribute's show() method and so does not wake the card),
        and the content is only ever read once the device is confirmed
        awake. Returns None on a suspended card, a missing file, or any
        unreadable/garbage value; never 0.
        """
        path = handle.device_dir / attribute
        if not path.exists():
            return None
        awake, _, _ = self._read_pm_state(handle)
        if not awake:
            return None
        try:
            return int(self._read(path))
        except (JsonRpcError, ValueError):
            return None

    def read_vram_in_use_bytes(self, gpu: str) -> int | None:
        """VRAM in use on `gpu` in bytes, from `mem_info_vram_used`, or
        None while the card is suspended or the attribute is absent."""
        return self._mem_info_bytes(self._get_handle(gpu), "mem_info_vram_used")

    def read_gtt_total_bytes(self, gpu: str) -> int | None:
        """Total GTT for `gpu` in bytes, from `mem_info_gtt_total`, or None
        while the card is suspended or the attribute is absent."""
        return self._mem_info_bytes(self._get_handle(gpu), "mem_info_gtt_total")

    def set_pm_hold(self, gpu: str, hold: bool) -> None:
        """Hold `gpu` awake (`hold=True`) or restore runtime PM
        (`hold=False`) by writing `power/control`, per docs/SAFETY.md S2 /
        the eviction guard contract."""
        handle = self._get_handle(gpu)
        self._require_root()
        control_path = handle.device_dir / "power" / "control"
        if not control_path.exists():
            raise JsonRpcError(
                ERROR_UNSUPPORTED,
                f"GPU {gpu} has no power/control attribute; cannot hold runtime PM",
            )
        self.write_sysfs(control_path, "on" if hold else "auto")

    # -----------------------------------------------------------------
    # Limits / state / telemetry
    # -----------------------------------------------------------------

    @staticmethod
    def _gpu_identity(handle: _GpuHandle) -> str:
        """Stable per-GPU identity for the Limits cache (docs/SAFETY.md S2 /
        W3b): vendor:device:subsystem, never a PCI address (which can
        change slot) and never a cardN index."""
        return f"{handle.vendor_id}:{handle.device_id}:{handle.subsystem or ''}"

    def _build_live_limits(self, handle: _GpuHandle) -> Limits:
        """Build a `Limits` from a fully-probed (awake-read) handle. Never
        called for a handle that was only existence-probed while asleep."""
        power_cap_w = (
            Range(min=handle.power_cap_range_w[0], max=handle.power_cap_range_w[1], default=handle.power_cap_range_w[2])
            if handle.power_cap_range_w
            else Range(min=None, max=None, default=None)
        )
        voltage_offset_mv = (
            Range(min=handle.voltage_offset_range_mv[0], max=handle.voltage_offset_range_mv[1])
            if handle.voltage_offset_range_mv
            else Range(min=None, max=None)
        )
        clock_offset_mhz = (
            Range(min=handle.clock_offset_range_mhz[0], max=handle.clock_offset_range_mhz[1])
            if handle.supports_clock_offset and handle.clock_offset_range_mhz
            else None
        )
        fan_pwm_pct = Range(min=0.0, max=100.0)
        temp_c = TempLimits(max_safe=90.0, emergency=95.0)
        return Limits(
            gpu=handle.pci_id,
            power_cap_w=power_cap_w,
            voltage_offset_mv=voltage_offset_mv,
            clock_offset_mhz=clock_offset_mhz,
            fan_pwm_pct=fan_pwm_pct,
            temp_c=temp_c,
            source=LIMITS_SOURCE_LIVE,
        )

    def _refresh_limits_cache(self, handle: _GpuHandle) -> None:
        """Persist the live Limits for `handle` to the on-disk per-identity
        cache (docs card body: "the daemon must refresh the cache
        automatically on the first awake telemetry read"). No-op if this
        driver has no `DaemonState` (e.g. a bare test driver) or the
        handle hasn't actually been probed while awake yet."""
        if self._limits_cache is None or not handle.fully_probed:
            return
        self._limits_cache.save(self._gpu_identity(handle), self._build_live_limits(handle))
        self._awake_refreshed.add(handle.pci_id)

    def _reprobe_on_wake(self, handle: _GpuHandle) -> _GpuHandle:
        """If `handle` was only existence-probed (built while the card was
        suspended), and the caller has already established the card is now
        actually awake, run one real full probe (reads hwmon/pp_* content,
        legitimate now that we're awake) so capabilities/ranges are fresh,
        and refresh the on-disk Limits cache for this wake. A no-op once
        `fully_probed` is already True."""
        if handle.fully_probed:
            return handle
        fresh = self._probe_device(handle.device_dir)
        if fresh is None or not fresh.fully_probed:
            return handle
        self._handles[handle.pci_id] = fresh
        self._refresh_limits_cache(fresh)
        return fresh

    def get_limits(self, gpu: str) -> Limits:
        handle = self._get_handle(gpu)
        awake, _, _ = self._read_pm_state(handle)

        if awake:
            handle = self._reprobe_on_wake(handle)
            if handle.fully_probed:
                if handle.pci_id not in self._awake_refreshed:
                    self._refresh_limits_cache(handle)
                return dataclasses_replace(self._build_live_limits(handle), gpu=gpu)
            # Awake but genuinely un-probeable (e.g. hwmon never appeared);
            # fall through to the cached/unknown path below like an asleep
            # card would, since there is nothing live to report.

        # Asleep (or awake-but-unprobeable): S2 forbids reading hwmon/pp_*
        # here while asleep, so answer from the per-identity cache if one
        # exists; otherwise the range is genuinely unknown -> nulls, never
        # fabricated zeros (docs/SAFETY.md S1: a 0 W cap must never look
        # like a valid, safety.clamp()-acceptable value).
        identity = self._gpu_identity(handle)
        cached = self._limits_cache.load(identity) if self._limits_cache is not None else None
        if cached is not None:
            return dataclasses_replace(cached, gpu=gpu, source=LIMITS_SOURCE_CACHED)
        return Limits(
            gpu=gpu,
            power_cap_w=Range(min=None, max=None, default=None),
            voltage_offset_mv=Range(min=None, max=None),
            clock_offset_mhz=Range(min=None, max=None) if handle.supports_clock_offset else None,
            fan_pwm_pct=Range(min=0.0, max=100.0),
            temp_c=TempLimits(max_safe=90.0, emergency=95.0),
            source=LIMITS_SOURCE_UNKNOWN,
        )

    def get_state(self, gpu: str) -> GpuState:
        handle = self._get_handle(gpu)
        awake, pm_state, _ = self._read_pm_state(handle)

        if awake:
            handle = self._reprobe_on_wake(handle)
        else:
            # S2: no hwmon/pp_* reads while suspended; answer from the
            # in-process last-known-while-awake cache, falling back to the
            # daemon's persisted last-applied GpuState (docs/SAFETY.md S4)
            # for any field this process hasn't itself observed awake yet.
            # A field stays `None` (never a fabricated 0.0) only when
            # neither source has ever recorded it.
            power_cap_w = handle.last_power_cap_w
            voltage_offset_mv = handle.last_voltage_offset_mv
            clock_offset_mhz = handle.last_clock_offset_mhz
            fan = handle.last_fan
            stock = handle.last_stock
            persisted = self._state.last_applied(gpu) if self._state is not None else None
            if persisted is not None:
                if power_cap_w is None:
                    power_cap_w = persisted.power_cap_w
                if voltage_offset_mv is None:
                    voltage_offset_mv = persisted.voltage_offset_mv
                if clock_offset_mhz is None:
                    clock_offset_mhz = persisted.clock_offset_mhz
            return GpuState(
                gpu=gpu,
                power_cap_w=power_cap_w,
                voltage_offset_mv=voltage_offset_mv,
                clock_offset_mhz=clock_offset_mhz,
                fan=fan,
                profile=None,
                runtime_pm=pm_state,
                stock=stock,
                ts=time.time(),
            )

        power_cap_w = handle.last_power_cap_w
        if handle.hwmon_dir and (handle.hwmon_dir / "power1_cap").exists():
            power_cap_w = int(self._read(handle.hwmon_dir / "power1_cap")) / 1_000_000

        voltage_offset_mv = handle.last_voltage_offset_mv
        clock_offset_mhz = handle.last_clock_offset_mhz
        od_path = handle.device_dir / "pp_od_clk_voltage"
        if od_path.exists():
            od_info = self._parse_od_clk_voltage(self._read(od_path))
            if od_info.vddgfx_offset_mv is not None:
                voltage_offset_mv = int(od_info.vddgfx_offset_mv)
            if handle.supports_clock_offset and od_info.sclk_offset_mhz is not None:
                clock_offset_mhz = int(od_info.sclk_offset_mhz)

        fan = self._read_fan_state(handle)
        stock = (
            voltage_offset_mv == 0
            and (clock_offset_mhz in (0, None))
            and fan.mode == "auto"
            and (handle.power_cap_range_w is None or power_cap_w == handle.power_cap_range_w[2])
        )

        handle.last_power_cap_w = power_cap_w
        handle.last_voltage_offset_mv = voltage_offset_mv
        handle.last_clock_offset_mhz = clock_offset_mhz
        handle.last_fan = fan
        handle.last_stock = stock

        return GpuState(
            gpu=gpu,
            power_cap_w=power_cap_w,
            voltage_offset_mv=voltage_offset_mv,
            clock_offset_mhz=clock_offset_mhz,
            fan=fan,
            profile=None,
            runtime_pm=pm_state,
            stock=stock,
            ts=time.time(),
        )

    def _read_fan_state(self, handle: _GpuHandle) -> FanState:
        if handle.fan_curve_path is not None:
            return self._read_fan_state_od(handle)
        if not handle.hwmon_dir or not (handle.hwmon_dir / "pwm1").exists():
            return FanState(mode="auto", pwm_pct=None, curve=None)
        raw = int(self._read(handle.hwmon_dir / "pwm1"))
        pct = round(raw / 255 * 100)
        enable_path = handle.hwmon_dir / "pwm1_enable"
        enable = self._read(enable_path) if enable_path.exists() else "2"
        curve = self._fan_curves.get(handle.pci_id)
        if enable == "1" and curve is not None:
            return FanState(mode="curve", pwm_pct=pct, curve=[list(p) for p in curve])
        if enable == "1":
            return FanState(mode="manual", pwm_pct=pct, curve=None)
        return FanState(mode="auto", pwm_pct=pct, curve=None)

    def _read_fan_state_od(self, handle: _GpuHandle) -> FanState:
        """Fan state for a `gpu_od/fan_ctrl/fan_curve` card (docs card body
        item 2): pwm_pct, when available, still comes from hwmon `pwm1`
        (present on the real card even without `pwm1_enable`); the curve
        itself is read back from the hardware file (docs/SAFETY.md S3),
        not just echoed from what we last requested. Mode is "curve"
        whenever we have applied a curve through this driver instance,
        "manual" only if the card also exposes legacy `pwm1_enable`=1
        (manual pwm on the OD-only interface is Unsupported on its own, so
        that mode is only reachable via a legacy pwm1_enable sibling), and
        "auto" otherwise.
        """
        pct = None
        if handle.hwmon_dir and (handle.hwmon_dir / "pwm1").exists():
            pct = round(int(self._read(handle.hwmon_dir / "pwm1")) / 255 * 100)
        if self._fan_curves.get(handle.pci_id) is not None:
            assert handle.fan_curve_path is not None
            applied = self._parse_fan_curve_points(self._read(handle.fan_curve_path))
            return FanState(mode="curve", pwm_pct=pct, curve=applied if applied else None)
        enable_path = handle.hwmon_dir / "pwm1_enable" if handle.hwmon_dir else None
        if enable_path is not None and enable_path.exists() and self._read(enable_path) == "1":
            return FanState(mode="manual", pwm_pct=pct, curve=None)
        return FanState(mode="auto", pwm_pct=pct, curve=None)

    def is_awake(self, gpu: str) -> bool:
        handle = self._get_handle(gpu)
        awake, _, _ = self._read_pm_state(handle)
        return awake

    def read_telemetry(self, gpu: str) -> TelemetrySample:
        handle = self._get_handle(gpu)
        awake, pm_state, _ = self._read_pm_state(handle)

        if not awake:
            return TelemetrySample(
                gpu=gpu,
                ts=time.time(),
                awake=False,
                temp_c=TempSample(junction=None, edge=None, memory=None),
                power_w=None,
                fan_rpm=None,
                fan_pwm_pct=None,
                clock_mhz=ClockSample(gfx=None, mem=None),
                busy_pct=None,
                vram_used_mb=None,
                voltage_mv=None,
            )

        # docs card body: "the daemon must refresh the cache automatically
        # on the first awake telemetry read". If this handle was only
        # existence-probed (built while asleep, W3b), do the one real
        # probe now and persist the resulting Limits.
        handle = self._reprobe_on_wake(handle)
        # Even an already-fully-probed handle should get its Limits cache
        # refreshed the first time telemetry observes it awake this run
        # (e.g. daemon restarted while the card was already awake, so the
        # cache on disk may be stale or missing).
        if handle.pci_id not in self._awake_refreshed:
            self._refresh_limits_cache(handle)

        hwmon = handle.hwmon_dir
        temp_c = TempSample(
            junction=self._read_labeled_temp(handle, "junction"),
            edge=self._read_labeled_temp(handle, "edge"),
            memory=self._read_labeled_temp(handle, "mem"),
        )

        power_w = None
        if hwmon:
            for fname in ("power1_average", "power1_input"):
                p = hwmon / fname
                if p.exists():
                    power_w = int(self._read(p)) / 1_000_000
                    break

        fan_rpm = None
        fan_pwm_pct = None
        if hwmon and (hwmon / "fan1_input").exists():
            fan_rpm = float(self._read(hwmon / "fan1_input"))
        if hwmon and (hwmon / "pwm1").exists():
            fan_pwm_pct = round(int(self._read(hwmon / "pwm1")) / 255 * 100, 1)

        clock_mhz = self._read_clocks(handle)

        busy_pct = None
        busy_path = handle.device_dir / "gpu_busy_percent"
        if busy_path.exists():
            busy_pct = float(self._read(busy_path))

        vram_used_mb = None
        vram_path = handle.device_dir / "mem_info_vram_used"
        if vram_path.exists():
            vram_used_mb = int(self._read(vram_path)) / (1024 * 1024)

        voltage_mv = None
        if hwmon and (hwmon / "in0_input").exists():
            voltage_mv = float(self._read(hwmon / "in0_input"))

        # Fan curve control loop: evaluate on every telemetry read while
        # awake (docs card body). Firmware fallback on any error.
        # docs card body: firmware fallback = pwm1_enable 2 on any error,
        # on suspend, on shutdown, on reset_defaults. The evaluate-on-read
        # daemon-side curve loop only applies to the legacy pwm1_enable
        # interface; a card with `gpu_od/fan_ctrl/fan_curve` evaluates its
        # committed curve autonomously in firmware/hardware, so no
        # per-tick write is needed (or safe: writing pwm1 directly while
        # the OD curve is committed would fight the firmware).
        if self._fan_curves.get(handle.pci_id) is not None and handle.fan_curve_path is None and self._read_fan_state(handle).mode == "curve":
            try:
                self._apply_fan_curve(handle, temp_c.junction if temp_c.junction is not None else temp_c.edge)
            except Exception:
                self._fan_firmware_fallback(handle)

        return TelemetrySample(
            gpu=gpu,
            ts=time.time(),
            awake=True,
            temp_c=temp_c,
            power_w=power_w,
            fan_rpm=fan_rpm,
            fan_pwm_pct=fan_pwm_pct,
            clock_mhz=clock_mhz,
            busy_pct=busy_pct,
            vram_used_mb=vram_used_mb,
            voltage_mv=voltage_mv,
        )

    def _read_labeled_temp(self, handle: _GpuHandle, label: str) -> float | None:
        if not handle.hwmon_dir:
            return None
        key = handle.temp_labels.get(label)
        if key is None:
            return None
        path = handle.hwmon_dir / f"{key}_input"
        if not path.exists():
            return None
        return int(self._read(path)) / 1000.0

    def _read_clocks(self, handle: _GpuHandle) -> ClockSample:
        hwmon = handle.hwmon_dir
        gfx = None
        mem = None
        if hwmon and (hwmon / "freq1_input").exists():
            gfx = int(self._read(hwmon / "freq1_input")) / 1_000_000
        if hwmon and (hwmon / "freq2_input").exists():
            mem = int(self._read(hwmon / "freq2_input")) / 1_000_000
        if gfx is None:
            sclk_path = handle.device_dir / "pp_dpm_sclk"
            if sclk_path.exists():
                m = _DPM_CURRENT_RE.search(next((l for l in self._read(sclk_path).splitlines() if "*" in l), ""))
                if m:
                    gfx = float(m.group(1))
        if mem is None:
            mclk_path = handle.device_dir / "pp_dpm_mclk"
            if mclk_path.exists():
                m = _DPM_CURRENT_RE.search(next((l for l in self._read(mclk_path).splitlines() if "*" in l), ""))
                if m:
                    mem = float(m.group(1))
        return ClockSample(gfx=gfx, mem=mem)

    # -----------------------------------------------------------------
    # Mutations (S3: validate -> snapshot -> write -> read-back -> restore
    # on failure -> return read-back GpuState)
    # -----------------------------------------------------------------

    def _assert_awake_for_mutation(self, handle: _GpuHandle, wake: bool = False) -> bool:
        """Returns whether the GPU was awake. Raises GpuAsleep unless the
        card is awake or the caller passed `wake=True` (docs/SAFETY.md S2:
        "if the write path needs the card awake, raise GpuAsleep unless
        params carry wake:true")."""
        awake, _, _ = self._read_pm_state(handle)
        if not awake and not wake:
            raise JsonRpcError(ERROR_GPU_ASLEEP, f"GPU {handle.pci_id} is runtime-suspended; wake it before mutating state, or pass wake=true")
        # Note: this driver cannot programmatically force a wake through
        # sysfs alone (the amdgpu runtime PM core wakes the device on the
        # next actual register access a write triggers); `wake=True` simply
        # permits the write to proceed instead of short-circuiting here (a
        # sysfs read/write of a hwmon attribute is itself what wakes the
        # card).
        return awake

    def _validate_against_cached_limits(self, gpu: str, *, power_cap_w: float | None = None,
                                         voltage_offset_mv: int | None = None, clock_offset_mhz: int | None = None) -> None:
        """docs/SAFETY.md S2: "Mutations on a sleeping GPU: validate
        against cached limits". Called only on the asleep+wake=true path.
        If no cache exists yet (`get_limits` would answer `source="unknown"`
        with null ranges), there is nothing to validate against here; the
        write-then-read-back check each mutation already performs is the
        remaining safety net in that case."""
        limits = self.get_limits(gpu)
        if limits.source == LIMITS_SOURCE_UNKNOWN:
            return
        if power_cap_w is not None:
            safety.validate_power_cap_w(power_cap_w, limits.power_cap_w.min, limits.power_cap_w.max)
        if voltage_offset_mv is not None:
            safety.validate_voltage_offset_mv(voltage_offset_mv, limits.voltage_offset_mv.min, limits.voltage_offset_mv.max)
        if clock_offset_mhz is not None:
            driver_min = limits.clock_offset_mhz.min if limits.clock_offset_mhz else None
            driver_max = limits.clock_offset_mhz.max if limits.clock_offset_mhz else None
            safety.validate_clock_offset_mhz(clock_offset_mhz, driver_min, driver_max)

    def set_power_cap(self, gpu: str, watts: float, *, wake: bool = False) -> GpuState:
        handle = self._get_handle(gpu)
        self._require_root()
        awake = self._assert_awake_for_mutation(handle, wake)
        if not handle.supports_power_cap or not handle.hwmon_dir:
            raise JsonRpcError(ERROR_UNSUPPORTED, f"GPU {gpu} does not report a power cap range")
        if not awake:
            self._validate_against_cached_limits(gpu, power_cap_w=watts)

        cap_path = handle.hwmon_dir / "power1_cap"
        snapshot = self._read(cap_path) if cap_path.exists() else None
        try:
            new_uw = int(round(watts * 1_000_000))
            readback = self.write_sysfs(cap_path, str(new_uw))
            if abs(int(readback) - new_uw) > 1_000_000:
                raise JsonRpcError(ERROR_DRIVER_ERROR, f"power1_cap read-back {readback} does not match requested {new_uw}")
        except Exception as exc:
            if snapshot is not None:
                try:
                    self.write_sysfs(cap_path, snapshot)
                except Exception:
                    pass
            if isinstance(exc, JsonRpcError):
                raise
            raise JsonRpcError(ERROR_DRIVER_ERROR, f"failed to set power cap for {gpu}: {exc}") from exc
        # A successful write while asleep+wake=True is confirmed by the
        # driver's own read-back above, but the fake/real sysfs PM status
        # file doesn't necessarily flip to "active" synchronously with a
        # single register write, so get_state()'s own suspended-branch
        # read would otherwise still answer from the *pre*-write cache.
        # Update the in-memory cache directly so the read-back below is
        # never stale.
        handle.last_power_cap_w = new_uw / 1_000_000
        return self.get_state(gpu)

    def set_voltage_offset(self, gpu: str, mv: int, *, wake: bool = False) -> GpuState:
        handle = self._get_handle(gpu)
        self._require_root()
        awake = self._assert_awake_for_mutation(handle, wake)
        if not handle.supports_voltage_offset:
            raise JsonRpcError(ERROR_UNSUPPORTED, f"GPU {gpu} does not support a voltage offset")
        if not awake:
            self._validate_against_cached_limits(gpu, voltage_offset_mv=mv)

        od_path = handle.device_dir / "pp_od_clk_voltage"
        snapshot_mv = handle.last_voltage_offset_mv or 0
        try:
            self.write_sysfs(od_path, f"vo {int(mv)}\n")
            self.write_sysfs(od_path, "c\n")
            new_state = self._parse_od_clk_voltage(self._read(od_path))
            if new_state.vddgfx_offset_mv is None or int(new_state.vddgfx_offset_mv) != int(mv):
                raise JsonRpcError(ERROR_DRIVER_ERROR, f"pp_od_clk_voltage read-back voltage offset does not match requested {mv}mV")
        except Exception as exc:
            try:
                self.write_sysfs(od_path, f"vo {int(snapshot_mv)}\n")
                self.write_sysfs(od_path, "c\n")
            except Exception:
                pass
            if isinstance(exc, JsonRpcError):
                raise
            raise JsonRpcError(ERROR_DRIVER_ERROR, f"failed to set voltage offset for {gpu}: {exc}") from exc
        handle.last_voltage_offset_mv = int(mv)
        return self.get_state(gpu)

    def set_clock_offset(self, gpu: str, mhz: int, *, wake: bool = False) -> GpuState:
        handle = self._get_handle(gpu)
        self._require_root()
        awake = self._assert_awake_for_mutation(handle, wake)
        if not handle.supports_clock_offset:
            raise JsonRpcError(ERROR_UNSUPPORTED, f"GPU {gpu} does not support a clock offset")
        if not awake:
            self._validate_against_cached_limits(gpu, clock_offset_mhz=mhz)

        od_path = handle.device_dir / "pp_od_clk_voltage"
        snapshot_mhz = handle.last_clock_offset_mhz or 0
        try:
            self.write_sysfs(od_path, f"s 1 {int(mhz)}\n")
            self.write_sysfs(od_path, "c\n")
            new_state = self._parse_od_clk_voltage(self._read(od_path))
            if new_state.sclk_offset_mhz is None or int(new_state.sclk_offset_mhz) != int(mhz):
                raise JsonRpcError(ERROR_DRIVER_ERROR, f"pp_od_clk_voltage read-back clock offset does not match requested {mhz}MHz")
        except Exception as exc:
            try:
                self.write_sysfs(od_path, f"s 1 {int(snapshot_mhz)}\n")
                self.write_sysfs(od_path, "c\n")
            except Exception:
                pass
            if isinstance(exc, JsonRpcError):
                raise
            raise JsonRpcError(ERROR_DRIVER_ERROR, f"failed to set clock offset for {gpu}: {exc}") from exc
        handle.last_clock_offset_mhz = int(mhz)
        return self.get_state(gpu)

    def set_fan_mode(self, gpu: str, mode: str, pwm_pct: int | None = None, *, wake: bool = False) -> GpuState:
        handle = self._get_handle(gpu)
        self._require_root()
        self._assert_awake_for_mutation(handle, wake)
        if not handle.supports_fan_control:
            raise JsonRpcError(ERROR_UNSUPPORTED, f"GPU {gpu} does not support fan control")

        if mode == "auto":
            self._fan_curves.pop(handle.pci_id, None)
            self._fan_firmware_fallback(handle)
        elif mode == "manual":
            if pwm_pct is None:
                raise JsonRpcError(ERROR_DRIVER_ERROR, "set_fan_mode(mode='manual') requires pwm_pct")
            # docs card body item 2: `fan_minimum_pwm` under gpu_od/fan_ctrl
            # is NOT a manual-mode control; a genuine manual pwm write is
            # only possible through legacy `pwm1_enable`. A card with the
            # OD fan-curve interface and no `pwm1_enable` sibling cannot do
            # manual pwm at all -> Unsupported (curve and auto still work).
            has_pwm1_enable = bool(handle.hwmon_dir and (handle.hwmon_dir / "pwm1_enable").exists())
            if handle.fan_curve_path is not None and not has_pwm1_enable:
                raise JsonRpcError(
                    ERROR_UNSUPPORTED,
                    f"GPU {gpu} exposes only gpu_od/fan_ctrl/fan_curve for fan control; "
                    "manual pwm is not supported on this interface (use curve or auto)",
                )
            if not handle.hwmon_dir:
                raise JsonRpcError(ERROR_UNSUPPORTED, f"GPU {gpu} does not support fan control")
            self._fan_curves.pop(handle.pci_id, None)
            self._set_fan_manual(handle, pwm_pct)
        elif mode == "curve":
            curve = self._fan_curves.get(handle.pci_id)
            if curve is None:
                raise JsonRpcError(ERROR_DRIVER_ERROR, f"GPU {gpu} has no fan curve configured; call set_fan_curve first")
            if handle.fan_curve_path is not None:
                return self._set_fan_curve_od(gpu, handle, curve)
            self._set_fan_manual_enable(handle)
            self._apply_fan_curve(handle, self._current_junction_temp(handle))
        else:
            raise JsonRpcError(ERROR_DRIVER_ERROR, f"unknown fan mode {mode!r}")
        return self.get_state(gpu)

    def set_fan_curve(self, gpu: str, points: list[list[float]], *, wake: bool = False) -> GpuState:
        handle = self._get_handle(gpu)
        self._require_root()
        self._assert_awake_for_mutation(handle, wake)
        if not handle.supports_fan_control:
            raise JsonRpcError(ERROR_UNSUPPORTED, f"GPU {gpu} does not support fan control")
        if not points or len(points) < 2:
            raise JsonRpcError(ERROR_DRIVER_ERROR, "fan curve requires at least 2 points")

        curve = [[float(t), float(p)] for t, p in points]
        if handle.fan_curve_path is not None:
            return self._set_fan_curve_od(gpu, handle, curve)

        if not handle.hwmon_dir:
            raise JsonRpcError(ERROR_UNSUPPORTED, f"GPU {gpu} does not support fan control")
        try:
            self._set_fan_manual_enable(handle)
            self._fan_curves[handle.pci_id] = curve
            self._apply_fan_curve(handle, self._current_junction_temp(handle))
        except Exception as exc:
            self._fan_curves.pop(handle.pci_id, None)
            self._fan_firmware_fallback(handle)
            if isinstance(exc, JsonRpcError):
                raise
            raise JsonRpcError(ERROR_DRIVER_ERROR, f"failed to apply fan curve for {gpu}: {exc}") from exc
        return self.get_state(gpu)

    def _resample_curve_for_od(self, handle: _GpuHandle, curve: list[list[float]]) -> list[list[float]]:
        """Clamp `curve` (already validated by `shared.safety.validate_fan_curve`)
        into the OD_RANGE this card reported, then resample it to at most
        `handle.fan_curve_max_points` points (docs card body item 2). The
        result stays monotonic in both temp and pwm because the input is
        already monotonic and clamping/resampling both preserve order.
        """
        clamped: list[list[float]] = []
        temp_lo, temp_hi = handle.fan_curve_temp_range or (0.0, 110.0)
        pwm_lo, pwm_hi = handle.fan_curve_pwm_range or (0.0, 100.0)
        for temp, pwm in curve:
            clamped.append([safety.clamp(temp, temp_lo, temp_hi), safety.clamp(pwm, pwm_lo, pwm_hi)])

        # Clamping can collapse distinct temps to the same clamped value
        # (e.g. two low-temp points both floored to temp_lo); merge those,
        # keeping the higher pwm so the non-decreasing rule still holds.
        deduped: list[list[float]] = []
        for temp, pwm in clamped:
            if deduped and deduped[-1][0] == temp:
                deduped[-1][1] = max(deduped[-1][1], pwm)
            else:
                deduped.append([temp, pwm])

        max_points = max(2, handle.fan_curve_max_points)
        if len(deduped) <= max_points:
            return deduped

        # Evenly resample by index across the (already monotonic) curve,
        # always keeping the first and last point.
        last_idx = len(deduped) - 1
        chosen_indices = sorted({round(i * last_idx / (max_points - 1)) for i in range(max_points)})
        return [deduped[i] for i in chosen_indices]

    def _write_fan_curve_od(self, handle: _GpuHandle, points: list[list[float]]) -> None:
        """Write `points` to `gpu_od/fan_ctrl/fan_curve`: one "N temp pwm"
        line per point (integer temp/pwm, kernel doesn't accept fractions
        here) followed by "c" to commit (docs card body item 2)."""
        assert handle.fan_curve_path is not None
        for i, (temp, pwm) in enumerate(points):
            self.write_sysfs(handle.fan_curve_path, f"{i} {int(round(temp))} {int(round(pwm))}\n")
        self.write_sysfs(handle.fan_curve_path, "c\n")

    def _set_fan_curve_od(self, gpu: str, handle: _GpuHandle, curve: list[list[float]]) -> GpuState:
        assert handle.fan_curve_path is not None
        resampled = self._resample_curve_for_od(handle, curve)
        snapshot = self._fan_curves.get(handle.pci_id)
        try:
            self._write_fan_curve_od(handle, resampled)
            readback = self._parse_fan_curve_points(self._read(handle.fan_curve_path))
            if not readback:
                raise JsonRpcError(ERROR_DRIVER_ERROR, f"fan_curve read-back empty after commit for {gpu}")
            self._fan_curves[handle.pci_id] = readback
        except Exception as exc:
            if snapshot is not None:
                self._fan_curves[handle.pci_id] = snapshot
            else:
                self._fan_curves.pop(handle.pci_id, None)
            self._fan_firmware_fallback(handle)
            if isinstance(exc, JsonRpcError):
                raise
            raise JsonRpcError(ERROR_DRIVER_ERROR, f"failed to apply fan curve for {gpu}: {exc}") from exc
        return self.get_state(gpu)

    def _current_junction_temp(self, handle: _GpuHandle) -> float | None:
        t = self._read_labeled_temp(handle, "junction")
        return t if t is not None else self._read_labeled_temp(handle, "edge")

    def _set_fan_manual_enable(self, handle: _GpuHandle) -> None:
        assert handle.hwmon_dir is not None, "fan control requires an hwmon dir"
        enable_path = handle.hwmon_dir / "pwm1_enable"
        if enable_path.exists():
            self.write_sysfs(enable_path, "1")

    def _set_fan_manual(self, handle: _GpuHandle, pwm_pct: float) -> None:
        assert handle.hwmon_dir is not None, "fan control requires an hwmon dir"
        self._set_fan_manual_enable(handle)
        raw = max(0, min(255, round(pwm_pct / 100 * 255)))
        pwm_path = handle.hwmon_dir / "pwm1"
        readback = self.write_sysfs(pwm_path, str(raw))
        if abs(int(readback) - raw) > 3:
            raise JsonRpcError(ERROR_DRIVER_ERROR, f"pwm1 read-back {readback} does not match requested {raw}")

    def _apply_fan_curve(self, handle: _GpuHandle, temp_c: float | None) -> None:
        curve = self._fan_curves.get(handle.pci_id)
        if curve is None or temp_c is None:
            return
        pct = _evaluate_curve(curve, temp_c)
        self._set_fan_manual(handle, pct)

    def _fan_firmware_fallback(self, handle: _GpuHandle) -> None:
        """docs card body: firmware fallback on any error, on suspend, on
        shutdown, on reset_defaults. Prefers `gpu_od/fan_ctrl/fan_curve`'s
        "r" (reset-to-firmware) command when that interface exists; falls
        back to legacy `pwm1_enable` 2 otherwise, matching the interface
        this handle actually uses.
        """
        self._fan_curves.pop(handle.pci_id, None)
        if handle.fan_curve_path is not None:
            try:
                self.write_sysfs(handle.fan_curve_path, "r\n")
            except JsonRpcError:
                pass
        if not handle.hwmon_dir:
            return
        enable_path = handle.hwmon_dir / "pwm1_enable"
        if enable_path.exists():
            try:
                self.write_sysfs(enable_path, "2")
            except JsonRpcError:
                pass

    def reset_defaults(self, gpu: str, *, wake: bool = False) -> GpuState:
        handle = self._get_handle(gpu)
        self._require_root()
        self._assert_awake_for_mutation(handle, wake)

        if handle.supports_power_cap and handle.hwmon_dir and handle.power_cap_range_w:
            cap_path = handle.hwmon_dir / "power1_cap"
            default_uw = int(round(handle.power_cap_range_w[2] * 1_000_000))
            self.write_sysfs(cap_path, str(default_uw))
        if handle.supports_voltage_offset:
            od_path = handle.device_dir / "pp_od_clk_voltage"
            self.write_sysfs(od_path, "vo 0\n")
            self.write_sysfs(od_path, "c\n")
        if handle.supports_clock_offset:
            od_path = handle.device_dir / "pp_od_clk_voltage"
            self.write_sysfs(od_path, "s 1 0\n")
            self.write_sysfs(od_path, "c\n")
        if handle.supports_fan_control:
            self._fan_firmware_fallback(handle)
        return self.get_state(gpu)

    def shutdown(self) -> None:
        """Force every awake, driver-managed GPU back to firmware fan
        control on daemon shutdown (docs card body / SAFETY.md S4)."""
        for handle in self._handles.values():
            awake, _, _ = self._read_pm_state(handle)
            if awake and handle.supports_fan_control:
                self._fan_firmware_fallback(handle)


def _supports_from_handle(handle: _GpuHandle):
    from shared.protocol import GpuSupports

    return GpuSupports(
        power_cap=handle.supports_power_cap,
        voltage_offset=handle.supports_voltage_offset,
        clock_offset=handle.supports_clock_offset,
        fan_control=handle.supports_fan_control,
        runtime_pm=handle.supports_runtime_pm,
    )


def _evaluate_curve(curve: list[list[float]], temp_c: float) -> float:
    """Piecewise-linear evaluation of a validated fan curve."""
    if temp_c <= curve[0][0]:
        return curve[0][1]
    if temp_c >= curve[-1][0]:
        return curve[-1][1]
    for (t0, p0), (t1, p1) in zip(curve, curve[1:]):
        if t0 <= temp_c <= t1:
            if t1 == t0:
                return p1
            frac = (temp_c - t0) / (t1 - t0)
            return p0 + frac * (p1 - p0)
    return curve[-1][1]

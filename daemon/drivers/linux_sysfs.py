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
the *only* files this driver reads while `power/runtime_status` does not read
exactly `active`. Everything else (hwmon, `gpu_busy_percent`,
`mem_info_vram_used`, `mem_info_vram_total`, `pp_od_clk_voltage`,
`gpu_od/fan_ctrl/fan_curve` and the other `pp_*` files) is read only while the
card is provably active; existence *checks* (`Path.exists()`/`stat()`, never
`read_text()`) on those same files are PM-safe and used for best-effort
capability detection on a card seen asleep before its first full probe.

Waking a sleeping card (docs/SAFETY.md S2). The four PM-safe files are the
*only* interface the daemon has to resume a card: S2 forbids opening
`/dev/dri/*`, and reading hwmon/`pp_*` on a powered-down card does not resume
it, it fails with `EBUSY` (measured on the R9700: `hwmon/hwmon3/power1_cap`
returns EBUSY while `power_state` reads D3cold). `power/control` is that
interface: writing `on` to it disables runtime PM for the device and the
runtime-PM core resumes it (`pm_runtime_forbid()` -> `__pm_runtime_resume()`,
`drivers/base/power/runtime.c`), which is the same write the eviction guard
uses to hold a card awake (S7). A mutation carrying `wake: true` therefore
takes a short hold on `power/control`, waits for `power/runtime_status` to
read `active` (PM-safe, and reading it does not wake the card: 20 reads at
0.5 s in D3cold left the card asleep), settles for `WAKE_SETTLE_S`, does its
work, and releases the hold. The release writes back the value the first hold
found, so a card is left on whatever runtime PM it had: normally `auto`, and
it autosuspends again a few seconds later. Holds are reference-counted per
GPU (`_pm_holds`), so this momentary hold can neither release nor be released
by the eviction guard's hold.

A hold outlives the process that took it, and `power/control` itself does not
say who wrote it - the value could be ours from a previous daemon life, an
operator's pin, or the sibling daemon's (S8). So the holds this driver
*author* are recorded in the daemon's state file, and a daemon that starts on
an `on` its state file does not claim adopts nothing and writes nothing
(`read_pm_control` + `shared.safety.evaluate_pm_hold_startup`); one it does
claim adopts the hold with `adopt_pm_hold`, which writes nothing either and
makes the hold releasable again.

One exception is deliberate and documented (docs/SAFETY.md S7): the eviction
guard's VRAM-in-use measurement does not come from `mem_info_vram_used` at
all, because reading that attribute takes a runtime-PM reference and re-arms
the card's autosuspend timer, which pins the card awake when a poll loop
reads it. It is aggregated from the DRM fdinfo blocks under `/proc` instead
(`daemon/drivers/procfs_vram.py`), which opens no device. The guard's other
input, the static `mem_info_gtt_total`, is read at most once per device and
cached (`_gtt_total_cache`), so no `mem_info_*` attribute is read on the poll
tick at all.

This matters at daemon startup: on the hardware this project targets the card
spends most of its time in D3cold, so discovering it while it is powered down
is the normal case, not an edge case. A card that is not provably active is
therefore DISCOVERED, never probed: its identity comes from PM-safe files and
everything else is recorded as unknown *with a reason* (see
`_GpuHandle.degraded_reasons`) and filled in later by `refresh_limits()`, which
the watchdog calls exactly once when its wake detector fires.

Measured detail behind that rule: at boot amdgpu's runtime PM can still report
`unsupported` (runtime PM not enabled yet) while the card is in D3cold, and a
hwmon read then fails with `EPERM` ("Operation not permitted"). Only the exact
value `active` proves the card is up, so `unsupported`, `unknown`, a missing
file and an unreadable file all mean "do not touch the sensors". No single
unreadable attribute may ever propagate out of `list_gpus()`: it degrades to an
honest unknown for that GPU instead of ending the process. A degraded read is
reported once per (device, attribute, failure reason) for this driver's
lifetime, so a repeated probe or a poll cannot flood the log while a fresh
daemon start still reports it once.

`sysfs_root` defaults to the real `/sys`; the `TUNERD_SYSFS_ROOT` environment
variable points it at a synthetic tree (tests, unusual installs), matching the
sibling-evidence overrides in `daemon/sibling.py`. No shipped unit file sets
it.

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
present; `gpu_od/fan_ctrl/fan_minimum_pwm` is a firmware floor knob for the
firmware's own automatic mode, not a manual-pwm control, so manual mode is
Unsupported on a card that only has
this interface (curve and auto still work) -- manual pwm requires a
`pwm1_enable` sibling.

A curve point's pwm of 0 cannot be committed to this interface: measured
2026-09-14 on the R9700, the kernel rejects a fan-curve write containing
pwm=0 with EINVAL (in any slot), and the table's own report starts at 30 %.
`_resample_curve_for_od` still never raises a 0 to the table's floor (a 0 is a
deliberate value, not an out-of-range one), and `_set_fan_curve_od` refuses
such a curve up front with a message that names the constraint and the real
route to 0 RPM (the firmware owns the region below the engage threshold)
instead of writing it and surfacing a bare EINVAL/DriverError. The committed
curve is read back from the file afterwards, so what the firmware did with it
is reported rather than assumed.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import pathlib
import re
import threading
import time
from dataclasses import dataclass, field, replace as dataclasses_replace
from typing import TYPE_CHECKING

from daemon.drivers.base import BaseDriver, VramInUseMeasurement
from daemon.drivers.procfs_vram import measure_vram_in_use_bytes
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
    verification_stamp,
)

if TYPE_CHECKING:
    from daemon.state import DaemonState, LimitsCache

log = logging.getLogger("tunerd.driver.linux_sysfs")

#: PCI vendor id for AMD.
VENDOR_AMD = "0x1002"

#: PCI class code prefix for display controllers (VGA/3D/other), e.g.
#: 0x030000 (VGA), 0x030200 (3D controller).
PCI_DISPLAY_CLASS_PREFIX = "0x03"

#: The only kernel driver name we treat as "this is a usable amdgpu device".
AMDGPU_DRIVER_NAME = "amdgpu"

#: Where the amdgpu sysfs tree lives (the real one).
SYSFS_ROOT_DEFAULT = "/sys"

#: Environment override for the sysfs root, mirroring the sibling-evidence
#: overrides in `daemon/sibling.py` (`TUNERD_SIBLING_STATE_PATH`,
#: `TUNERD_SIBLING_UNIT`): it lets tests and unusual installs point the
#: daemon at a synthetic tree so a startup path can be exercised end to end
#: without touching the machine's own hardware. No shipped unit file sets
#: it, so a production daemon always reads the real `/sys`.
SYSFS_ROOT_ENV = "TUNERD_SYSFS_ROOT"

#: Fallback product names by PCI device id, used when `product_name` is
#: missing from sysfs (older kernels don't expose it for every ASIC).
VENDOR_PRODUCT_TABLE: dict[str, str] = {
    "0x7551": "AMD Radeon AI PRO R9700",
}

#: docs/SAFETY.md S2: the only files read while `power/runtime_status` is
#: "suspended".
_PM_SAFE_FILES = ("power/runtime_status", "power_state", "power/control", "power/runtime_suspended_time")

#: How long a `wake=True` mutation waits for the `power/control=on` write to
#: bring `power/runtime_status` to `active` before it gives up and reports the
#: failure honestly. Five seconds is deliberately generous next to the
#: measured cost of a D3cold exit (the watchdog's `WAKE_SETTLE_S` was measured
#: as the usable point after a wake, and a natural wake put the card at
#: `active` well inside a second), because the alternative to waiting is
#: reporting a false failure on a card that is still coming up.
WAKE_TIMEOUT_S = 5.0

#: Poll interval while waiting for that resume. `power/runtime_status` is one
#: of the four PM-safe files, so polling it is free: it neither wakes the card
#: nor re-arms its autosuspend timer.
WAKE_POLL_S = 0.05

#: Measured on the R9700 under runtime PM: 350 ms after a D3cold exit is
#: enough for the device to answer again, so the first hwmon/OD access after a
#: wake waits this long. The same measurement is `watchdog.WAKE_SETTLE_S`; the
#: value is repeated here rather than imported so the driver does not depend on
#: the watchdog.
WAKE_SETTLE_S = 0.35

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
    power_cap_range_w: tuple[float, float, float | None] | None  # (min, max, default)
    voltage_offset_range_mv: tuple[float, float] | None
    clock_offset_range_mhz: tuple[float, float] | None
    temp_labels: dict[str, str] = field(default_factory=dict)  # label -> "tempN"
    fully_probed: bool = True
    #: Field name -> why that field is unknown. Populated both when the card
    #: was only discovered while asleep (its limits could not be read at all)
    #: and when a single attribute read failed during an awake probe. A
    #: caller must never see a bare null without this reason, and must never
    #: see a guessed value in place of it (docs/SAFETY.md S1/S2).
    degraded_reasons: dict[str, str] = field(default_factory=dict)
    #: Why this handle was not fully probed (the card was not provably
    #: active, or its probe failed part way). None on a clean full probe.
    probe_reason: str | None = None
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
    #: When this handle's tunables were last read back from the device, as an
    #: ISO 8601 local-time stamp (`shared.protocol.verification_stamp`). None
    #: until the first awake read. The suspended branch of `get_state` reports
    #: this rather than minting a fresh time, because while the card is
    #: suspended nothing was read: reporting "now" there would claim a
    #: verification that did not happen.
    last_verified_at: str | None = None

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
        sysfs_root: str | os.PathLike | None = None,
        require_root: bool = True,
        state: "DaemonState | None" = None,
        proc_root: str | os.PathLike = "/proc",
        wake_settle_s: float = WAKE_SETTLE_S,
        wake_timeout_s: float = WAKE_TIMEOUT_S,
    ):
        configured_root = sysfs_root if sysfs_root is not None else os.environ.get(SYSFS_ROOT_ENV) or SYSFS_ROOT_DEFAULT
        self._root = configured_root if isinstance(configured_root, pathlib.Path) else pathlib.Path(configured_root)
        self._pci_devices_dir = self._root / "bus" / "pci" / "devices"
        self._require_root_check = require_root
        self._handles: dict[str, _GpuHandle] = {}
        self._fan_curves: dict[str, list[list[float]]] = {}
        #: (attribute path, failure reason) pairs whose degradation warning has
        #: already been emitted by this driver, i.e. for this process
        #: lifetime (docs/SAFETY.md S2/S4). Repeated probes (list_gpus called
        #: again, a poll loop, a retry) report the same unreadable attribute
        #: once instead of flooding the log; a fresh daemon start is a fresh
        #: driver and warns once again.
        self._warned_reads: set[tuple[str, str]] = set()
        #: docs/SAFETY.md S2/S7: where the process table lives, for the
        #: PM-safe VRAM-in-use measurement (DRM fdinfo). Injectable so tests
        #: can point the driver at a synthetic tree. The default is the real
        #: `/proc`, which this driver only ever reads (never writes).
        self._proc_root = proc_root if isinstance(proc_root, pathlib.PurePath) else pathlib.Path(proc_root)
        #: Per-device cache for the static total GTT size (docs/SAFETY.md
        #: S7): `mem_info_gtt_total` does not change while the machine is up,
        #: but reading it takes a runtime-PM reference, so it is read at most
        #: once per device and never re-read on the guard's poll tick.
        self._gtt_total_cache: dict[str, int] = {}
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
        #: Number of live runtime-PM holds this driver has taken per GPU, and
        #: the `power/control` value to write back when the last one goes away.
        #: Two callers take holds: the eviction guard (a long hold, S7) and a
        #: `wake=True` mutation (a momentary one). Reference-counting them is
        #: what stops either from releasing the other's hold: a released hold
        #: that another caller still wants would let a card with a resident
        #: model runtime-suspend, which is the freeze hazard of S7.
        self._pm_holds: dict[str, int] = {}
        self._pm_hold_restore: dict[str, str] = {}
        #: Serialises the read-modify-write on `power/control`. Driver calls
        #: run on executor threads (`IpcServer._call_driver`), so the guard's
        #: hold and a wake can genuinely interleave.
        self._pm_hold_lock = threading.Lock()
        self._wake_settle_s = wake_settle_s
        self._wake_timeout_s = wake_timeout_s

    # -----------------------------------------------------------------
    # Low-level sysfs I/O (every read/write funnels through these two so
    # tests can wrap them to assert on which paths were touched).
    # -----------------------------------------------------------------

    def _read(self, path: pathlib.Path) -> str:
        try:
            return path.read_text().strip()
        except OSError as exc:
            raise JsonRpcError(ERROR_DRIVER_ERROR, f"failed reading {path}: {exc}") from exc

    def _read_optional(self, path: pathlib.Path) -> tuple[str | None, str | None]:
        """Read `path`, returning `(value, None)` on success or
        `(None, reason)` when the attribute is unreadable.

        Never raises. This is the read used by discovery (docs/SAFETY.md S2):
        on the target hardware a single attribute read on a card that is
        powered down (D3cold) or mid-resume can fail with `EPERM`/`EIO`, and
        that must degrade to an honest unknown for that one field, not end
        the daemon. The reason names the attribute and the underlying error,
        so it can be reported to a caller as "unknown, because ...".

        A failure is logged as well as recorded (docs/SAFETY.md S4/S5), so a
        read that silently degraded a field is still visible in the daemon
        log; the caller carries on either way. The warning is emitted once
        per (device, attribute, reason) for this driver's lifetime, so a
        repeated probe or a retry cannot flood the log with the same fact.
        """
        try:
            return self._read(path), None
        except (JsonRpcError, OSError) as exc:
            reason = f"{path.name} unreadable ({exc})"
            self._warn_read_failure_once(path, reason)
            return None, reason

    def _warn_read_failure_once(self, path: pathlib.Path, reason: str) -> None:
        """Log one degraded attribute read, once per (device, attribute,
        stable failure reason) for this process lifetime.

        The key includes the failure reason, so a genuinely new failure on
        the same attribute (a different errno, a different device) is still
        reported; only the repetition of the *same* fact is suppressed.
        """
        key = (str(path), reason)
        if key in self._warned_reads:
            return
        self._warned_reads.add(key)
        log.warning("degrading a field to unknown: %s", reason)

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
        """Enumerate every GPU this driver manages, degrading rather than
        raising.

        docs/SAFETY.md S2: this runs at daemon startup, when on this
        hardware the target card is usually already in D3cold. A card that
        is not provably active is *discovered* (identity plus PM-safe
        existence checks only), never probed for sensor or limit content,
        and no single unreadable attribute may raise out of here and take
        the process down: a per-device failure is logged, the device is
        skipped or reported with a reason, and the loop continues.
        """
        if not self._pci_devices_dir.is_dir():
            return []
        infos: list[GpuInfo] = []
        for device_dir in sorted(self._pci_devices_dir.iterdir()):
            try:
                handle = self._probe_device(device_dir)
            except Exception as exc:
                # Last-resort guard: discovery must never end the process.
                log.warning("skipping %s: probe failed (%s)", device_dir, exc)
                continue
            if handle is None:
                continue
            self._handles[handle.pci_id] = handle
            infos.append(self._handle_to_gpu_info(handle))
        return infos

    def known_gpu_ids(self) -> list[str] | None:
        """The ids discovery has already found, from the cached handles.

        No file is opened here: the handles were built by `list_gpus()` (the
        daemon calls it once at startup). None while nothing has been
        discovered yet, so the caller falls back to a real discovery pass
        rather than reporting an empty machine.

        Why this exists (docs/SAFETY.md S2): `list_gpus()` re-probes every
        device, and on an awake card each probe reads hwmon (`temp*_label`,
        `power1_cap*`), `pp_od_clk_voltage`, `gpu_od/fan_ctrl/fan_curve` and
        `mem_info_vram_total`. Every one of those takes a runtime-PM
        reference and re-arms the card's 5 s autosuspend timer, so a client
        asking for the id list every 3 s (the GUI's daemon-status poll) kept
        the card in D0 for as long as the app stayed open, and with it the
        fan. A sleeping card is not woken by a probe, but a card that is
        already awake never gets the 5 s it needs to suspend.
        """
        if not self._handles:
            return None
        return sorted(self._handles)

    def _probe_device(self, device_dir: pathlib.Path) -> _GpuHandle | None:
        """Identify one device and, only when it is provably active, probe
        its hwmon/OD content for capabilities and limits.

        Never raises for a per-attribute read failure (docs/SAFETY.md
        S2/S4): a card that is powered down or mid-resume can fail any
        individual read with `EPERM`/`EIO`, so every non-identity read here
        goes through `_read_optional` and a failure is recorded as an honest
        unknown with a reason on the handle. A device whose identity itself
        cannot be read is skipped (it cannot be claimed as an AMD display
        device), which is logged.
        """
        vendor_path = device_dir / "vendor"
        class_path = device_dir / "class"
        driver_path = device_dir / "driver"
        if not vendor_path.exists() or not class_path.exists():
            return None
        vendor_id, vendor_reason = self._read_optional(vendor_path)
        if vendor_id is None:
            log.warning("skipping %s: vendor unreadable (%s)", device_dir, vendor_reason)
            return None
        if vendor_id.lower() != VENDOR_AMD:
            return None
        pci_class, class_reason = self._read_optional(class_path)
        if pci_class is None:
            log.warning("skipping %s: class unreadable (%s)", device_dir, class_reason)
            return None
        if not pci_class.lower().startswith(PCI_DISPLAY_CLASS_PREFIX):
            return None
        if not driver_path.is_symlink() and not driver_path.exists():
            return None
        bound_driver = os.path.basename(os.readlink(driver_path)) if driver_path.is_symlink() else driver_path.name
        if bound_driver != AMDGPU_DRIVER_NAME:
            return None

        pci_id = device_dir.name  # PCI address string, e.g. "0000:03:00.0"; the identity, never a card number.
        degraded: dict[str, str] = {}
        device_path = device_dir / "device"
        device_id = "0x0000"
        if device_path.exists():
            device_id_value, device_reason = self._read_optional(device_path)
            if device_id_value is None:
                degraded["device_id"] = f"device id unreadable ({device_reason})"
            else:
                device_id = device_id_value
        subsystem = None
        sv = device_dir / "subsystem_vendor"
        sd = device_dir / "subsystem_device"
        if sv.exists() and sd.exists():
            sv_value, sv_reason = self._read_optional(sv)
            sd_value, sd_reason = self._read_optional(sd)
            if sv_value is None or sd_value is None:
                degraded["subsystem"] = f"subsystem id unreadable ({sv_reason or sd_reason})"
            else:
                subsystem = f"{sv_value}:{sd_value}"

        # (docs/SAFETY.md S2): only "active" proves the card is up. This is
        # the same PM-safe decision `is_awake()` makes, so a card that would
        # report awake=False to the rest of the daemon is never probed here.
        active, status, status_reason = self._pm_active_state(device_dir)
        control_path = device_dir / "power" / "control"
        control = None
        if control_path.exists():
            control, _control_reason = self._read_optional(control_path)
        supports_runtime_pm = control == "auto"

        prior = self._handles.get(pci_id)
        if not active:
            # S2: never probe hwmon / pp_* while the card is not provably
            # active. Reuse the previous full probe if we have one;
            # otherwise build a capability-only handle using PM-safe
            # *existence* checks (os.path.exists / os.stat on
            # hwmon/power1_cap*, pwm1, pwm1_enable, pp_od_clk_voltage):
            # stat() on a sysfs attribute does not invoke the attribute's
            # show() method and does not wake the card, unlike read_text().
            # This lets `supports.*` and the GUI reflect real capabilities
            # instead of going dark just because the card happens to be
            # asleep the first time it's seen (W3b).
            self._awake_refreshed.discard(pci_id)
            if prior is not None and prior.fully_probed:
                # We already know this card's real capabilities and limits
                # from an earlier awake probe; reuse them verbatim rather
                # than reading anything while it is powered down.
                return _GpuHandle(
                    **{
                        **prior.__dict__,
                        "supports_runtime_pm": supports_runtime_pm,
                        "probe_reason": status_reason,
                    }
                )
            # Card not provably active and never fully probed (or a previous
            # probe was itself only existence-based): mark it for re-probe
            # once actually seen awake, but still report best-effort
            # capability existence right now so list_gpus()/get_limits()
            # don't have to lie about the card supporting nothing.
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

            # Limits and ranges need the card awake to be read, so while it
            # is down they are recorded as unknown *with a reason* rather
            # than guessed (docs/SAFETY.md S1/S2: a fabricated 0-range looks
            # like a valid, clamp()-acceptable setting). `refresh_limits()`
            # fills them in exactly once when the watchdog's wake detector
            # sees this card wake from D3cold.
            not_active_note = status_reason or "the card is not active"
            if supports_power_cap:
                degraded["power_cap_range_w"] = (
                    f"power1_cap_min/power1_cap_max cannot be read while {not_active_note}; "
                    "the power cap range is unknown until the card is probed awake"
                )
            else:
                degraded["power_cap_range_w"] = _missing_power_cap_reason(hwmon_dir)
            if has_od:
                degraded["voltage_offset_range_mv"] = (
                    f"pp_od_clk_voltage cannot be read while {not_active_note}; "
                    "the OD voltage offset range is unknown until the card is probed awake"
                )
                degraded["clock_offset_range_mhz"] = (
                    f"pp_od_clk_voltage cannot be read while {not_active_note}; "
                    "the OD clock offset range is unknown until the card is probed awake"
                )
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
                degraded_reasons=degraded,
                probe_reason=(
                    f"{not_active_note}; discovered from PM-safe checks only, "
                    "no hwmon/pp_* content read"
                ),
            )

        hwmon_dir = self._find_hwmon_dir(device_dir)
        name = None
        product_path = device_dir / "product_name"
        if product_path.exists():
            name, name_reason = self._read_optional(product_path)
            if name is None:
                degraded["name"] = f"product_name unreadable ({name_reason})"
        if name is None:
            name = VENDOR_PRODUCT_TABLE.get(device_id, f"AMD GPU {device_id}")

        temp_labels = self._probe_temp_labels(hwmon_dir) if hwmon_dir else {}

        power_cap_range_w = None
        supports_power_cap = False
        if hwmon_dir:
            cmin = hwmon_dir / "power1_cap_min"
            cmax = hwmon_dir / "power1_cap_max"
            cdef = hwmon_dir / "power1_cap_default"
            if cmin.exists() and cmax.exists():
                # The files exist, so the card has a power cap even if a
                # read fails right now. The range is then honestly unknown
                # with a reason, never guessed from a default or a bound
                # (docs/SAFETY.md S1/S2).
                supports_power_cap = True
                lo_raw, lo_reason = self._read_optional(cmin)
                hi_raw, hi_reason = self._read_optional(cmax)
                if lo_raw is None or hi_raw is None:
                    degraded["power_cap_range_w"] = (
                        "power1_cap_min/power1_cap_max unreadable while the card is active "
                        f"({lo_reason or hi_reason}); the power cap range is unknown"
                    )
                else:
                    try:
                        lo = int(lo_raw) / 1_000_000
                        hi = int(hi_raw) / 1_000_000
                    except ValueError as exc:
                        degraded["power_cap_range_w"] = (
                            f"power1_cap_min/power1_cap_max are not numbers ({exc}); "
                            "the power cap range is unknown"
                        )
                    else:
                        dflt: float | None = lo
                        if cdef.exists():
                            dflt_raw, dflt_reason = self._read_optional(cdef)
                            if dflt_raw is None:
                                dflt = None
                                degraded["power_cap_default_w"] = (
                                    "power1_cap_default unreadable while the card is active "
                                    f"({dflt_reason}); the driver default power cap is unknown"
                                )
                            else:
                                try:
                                    dflt = int(dflt_raw) / 1_000_000
                                except ValueError as exc:
                                    dflt = None
                                    degraded["power_cap_default_w"] = (
                                        f"power1_cap_default is not a number ({exc}); "
                                        "the driver default power cap is unknown"
                                    )
                        power_cap_range_w = (lo, hi, dflt)
            else:
                # The attributes are not there at all: the card is reported
                # without a power cap, and the reason says which attributes
                # are missing. A missing attribute is never turned into a
                # fabricated range (docs/SAFETY.md S1/S2).
                degraded["power_cap_range_w"] = _missing_power_cap_reason(hwmon_dir)

        od_info = None
        od_path = device_dir / "pp_od_clk_voltage"
        has_od_file = od_path.exists()
        if has_od_file:
            od_text, od_reason = self._read_optional(od_path)
            if od_text is None:
                # The file exists but its content is unreadable: keep the
                # best-effort support signal the asleep path would use, and
                # record why the ranges are unknown.
                degraded["voltage_offset_range_mv"] = (
                    f"pp_od_clk_voltage unreadable ({od_reason}); the OD voltage offset range is unknown"
                )
                degraded["clock_offset_range_mhz"] = (
                    f"pp_od_clk_voltage unreadable ({od_reason}); the OD clock offset range is unknown"
                )
            else:
                od_info = self._parse_od_clk_voltage(od_text)

        if od_info is not None:
            supports_voltage_offset = od_info.vddgfx_offset_range is not None
            supports_clock_offset = od_info.sclk_offset_range is not None and od_info.sclk_offset_mhz is not None
        else:
            supports_voltage_offset = has_od_file
            supports_clock_offset = has_od_file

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
            curve_text, curve_reason = self._read_optional(od_fan_curve_path)
            if curve_text is None:
                degraded["fan_curve_range"] = (
                    f"gpu_od/fan_ctrl/fan_curve unreadable ({curve_reason}); "
                    "the fan curve temp/pwm ranges are unknown"
                )
            else:
                fan_curve_temp_range, fan_curve_pwm_range = self._parse_fan_curve_ranges(curve_text)

        has_pwm1_enable = bool(hwmon_dir and (hwmon_dir / "pwm1").exists() and (hwmon_dir / "pwm1_enable").exists())
        supports_fan_control = bool(fan_curve_path is not None or has_pwm1_enable)

        vram_mb = None
        vram_total_path = device_dir / "mem_info_vram_total"
        if vram_total_path.exists():
            vram_raw, vram_reason = self._read_optional(vram_total_path)
            if vram_raw is None:
                degraded["vram_mb"] = (
                    f"mem_info_vram_total unreadable ({vram_reason}); the VRAM size is unknown"
                )
            else:
                try:
                    vram_mb = int(int(vram_raw) / (1024 * 1024))
                except ValueError as exc:
                    degraded["vram_mb"] = f"mem_info_vram_total is not a number ({exc})"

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
            degraded_reasons=degraded,
            last_power_cap_w=power_cap_range_w[2] if power_cap_range_w else None,
            last_voltage_offset_mv=int(od_info.vddgfx_offset_mv) if od_info and od_info.vddgfx_offset_mv is not None else (0 if (od_info is not None and supports_voltage_offset) else None),
            last_clock_offset_mhz=int(od_info.sclk_offset_mhz) if od_info and od_info.sclk_offset_mhz is not None else None,
            fan_curve_path=fan_curve_path,
            fan_curve_temp_range=fan_curve_temp_range,
            fan_curve_pwm_range=fan_curve_pwm_range,
        )

    def _find_hwmon_dir(self, device_dir: pathlib.Path) -> pathlib.Path | None:
        hwmon_base = device_dir / "hwmon"
        try:
            if not hwmon_base.is_dir():
                return None
            children = sorted(p for p in hwmon_base.iterdir() if p.is_dir())
        except OSError as exc:
            log.warning("hwmon listing failed for %s: %s", device_dir, exc)
            return None
        return children[0] if children else None

    def _probe_temp_labels(self, hwmon_dir: pathlib.Path) -> dict[str, str]:
        labels: dict[str, str] = {}
        for n in range(1, 8):
            label_path = hwmon_dir / f"temp{n}_label"
            input_path = hwmon_dir / f"temp{n}_input"
            if label_path.exists() and input_path.exists():
                value, _reason = self._read_optional(label_path)
                if value is None:
                    # One unreadable label degrades to "that label is
                    # missing": the remaining labels still resolve.
                    continue
                labels[value.lower()] = f"temp{n}"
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

    def _pm_active_state(self, device_dir: pathlib.Path) -> tuple[bool, str, str | None]:
        """PM-safe runtime-PM decision for one device directory.

        Returns `(provably_active, runtime_status_as_read, reason)`. The only
        file read here is `power/runtime_status`, one of the four PM-safe
        files (docs/SAFETY.md S2), so calling this can never wake the card.

        A card counts as active **only** when that file reads exactly
        "active". Anything else ("suspended", "unsupported", "error",
        "suspending", missing, or unreadable) means the card is not provably
        up, so none of its non-PM-safe attributes may be read. Measured on
        the target hardware: at boot amdgpu can report "unsupported" while
        the card sits in D3cold, and a hwmon read then fails with EPERM.
        `is_awake()` (via `_read_pm_state`) uses this same decision.
        """
        status_path = device_dir / "power" / "runtime_status"
        if not status_path.exists():
            return False, "unknown", "power/runtime_status is missing"
        value, read_reason = self._read_optional(status_path)
        if value is None:
            return False, "unknown", f"power/runtime_status could not be read ({read_reason})"
        if value == "active":
            return True, value, None
        return False, value, f"power/runtime_status reads {value!r}"

    def _read_pm_state(self, handle: _GpuHandle) -> tuple[bool, RuntimePmState, float]:
        """Read only the four PM-safe files. Returns (awake, RuntimePmState, runtime_suspended_time_s)."""
        active, status, _reason = self._pm_active_state(handle.device_dir)
        control_path = handle.device_dir / "power" / "control"
        power_state_path = handle.device_dir / "power_state"
        suspended_time_path = handle.device_dir / "power" / "runtime_suspended_time"

        control = None
        if control_path.exists():
            control, _control_reason = self._read_optional(control_path)
        # power_state is read for completeness (it is PM-safe) even though
        # we don't currently surface it on the wire; touching it here keeps
        # the "read only these four files while suspended" contract exact.
        if power_state_path.exists():
            _power_state, _power_state_reason = self._read_optional(power_state_path)
        suspended_time_ms = 0.0
        if suspended_time_path.exists():
            raw, _suspended_reason = self._read_optional(suspended_time_path)
            if raw is not None:
                try:
                    suspended_time_ms = float(raw)
                except ValueError:
                    suspended_time_ms = 0.0

        awake = active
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
    # VRAM eviction guard (docs/SAFETY.md S2/S7, project KB
    # [[dgpu-vram-eviction-hazard]]).
    #
    # VRAM in use is measured from procfs (DRM fdinfo blocks), never from
    # `mem_info_vram_used`: that attribute takes a runtime-PM reference and
    # re-arms the card's autosuspend timer, so a guard reading it once a
    # second pinned the card awake for a whole 90 s window (measured) and
    # the fan never stopped. Procfs takes no runtime-PM reference, so this
    # measurement is safe at any rate, even while the card is suspended.
    #
    # Total GTT comes from `mem_info_gtt_total`, which is PM-referencing but
    # static while the machine is up: it is read at most once per device and
    # cached, so the guard's poll tick never touches sysfs at all after the
    # first successful read. None is returned rather than a fabricated 0
    # whenever a value is not honestly available.
    # -----------------------------------------------------------------

    def _mem_info_bytes(self, handle: _GpuHandle, attribute: str) -> int | None:
        """Read one `mem_info_*` byte-count attribute, once, PM-safely.

        Existence is checked with `Path.exists()` (a stat, which does not
        run the attribute's show() method and so does not wake the card),
        and the content is only ever read once the device is confirmed
        awake. Returns None on a suspended card, a missing file, or any
        unreadable/garbage value; never 0.

        Only the static values cached above use this: it is exactly the read
        that must never sit in a poll loop.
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

    def measure_vram_in_use(self, gpu: str) -> VramInUseMeasurement:
        """VRAM in use on `gpu`, aggregated from the DRM fdinfo blocks under
        the process table (`daemon/drivers/procfs_vram.py`).

        This is the PM-safe source the eviction guard measures with: it
        opens no device, reads no sysfs attribute and so never re-arms the
        card's autosuspend timer. It is safe to call at any rate and while
        the card is suspended. An honest unknown (`.bytes is None` plus a
        reason) is returned whenever the aggregation cannot complete.
        """
        handle = self._get_handle(gpu)
        return measure_vram_in_use_bytes(
            handle.pci_id,
            proc_root=self._proc_root,
            drm_class_root=self._root / "class" / "drm",
        )

    def read_vram_in_use_confirm_bytes(self, gpu: str) -> int | None:
        """Device-wide VRAM in use for `gpu` in bytes, from
        `mem_info_vram_used`, or None when it cannot be read right now.

        This is the eviction guard's coverage confirm, and it is the one
        deliberately PM-referencing read left in the guard's vocabulary:
        `mem_info_vram_used` takes a runtime-PM reference and re-arms the
        card's 5 s autosuspend timer. It exists because the PM-safe fdinfo
        aggregate cannot see a ROCm/KFD client at all, so on this machine it
        can read far below the truth.

        It is called only when the fdinfo scan came back incomplete for this
        device, at most one ATTEMPT per `Watchdog.GUARD_CONFIRM_INTERVAL_S`
        (the interval bounds how often this PM-referencing attribute may be
        touched, so it holds for a call that returns None exactly as it does
        for one that answers), and only on a card the watchdog has already
        confirmed awake: `_mem_info_bytes` re-checks that and returns None on
        a suspended card, so this can never wake one (docs/SAFETY.md S2/S7).
        On a complete scan, which is every scan on a machine with no
        unattributable client of this card, it is never called at all and the
        card's measured D3cold behaviour is untouched.
        """
        handle = self._get_handle(gpu)
        value = self._mem_info_bytes(handle, "mem_info_vram_used")
        if value is None or value < 0:
            return None
        return value

    def read_gtt_total_bytes(self, gpu: str) -> int | None:
        """Total GTT for `gpu` in bytes, from `mem_info_gtt_total`, read at
        most once per device and cached from then on (docs/SAFETY.md S7).

        Total GTT cannot change while the machine is up, so the guard's poll
        tick is served from the cache. The first read still happens only
        while the card is awake, per S2; a non-positive value is treated as
        invalid and is not cached, so it is retried later rather than
        pinning a bad number.
        """
        handle = self._get_handle(gpu)
        key = str(handle.device_dir)
        cached = self._gtt_total_cache.get(key)
        if cached is not None:
            return cached
        value = self._mem_info_bytes(handle, "mem_info_gtt_total")
        if value is None or value <= 0:
            return None
        self._gtt_total_cache[key] = value
        return value

    def adopt_pm_hold(self, gpu: str, restore: str) -> str | None:
        """Take over a runtime-PM hold this daemon already has on disk.

        docs/SAFETY.md S2/S7: `power/control=on` outlives the process that
        wrote it, so a daemon that starts on a card its previous life pinned
        adopts that hold instead of treating it as a stranger's (and instead
        of leaving it pinned by nobody for good). It writes nothing: the card
        is already held, so this only records ownership in this process, with
        `restore` - the value the driver's state file says its previous life
        owed the card - as what a later release writes back.

        Called by the watchdog at startup, and only for a hold the daemon's
        own state file proves is ours (`shared.safety
        .evaluate_pm_hold_startup`). Returns the value the hold will write
        back, or None when there is nothing to adopt.
        """
        handle = self._get_handle(gpu)
        self._require_root()
        control_path = handle.device_dir / "power" / "control"
        if not control_path.exists():
            return None
        with self._pm_hold_lock:
            if self._pm_holds.get(handle.pci_id, 0) > 0:
                # Already held in this process: nothing to adopt.
                return None
            current, _reason = self._read_optional(control_path)
            if current != "on":
                return None
            adopted = restore or "auto"
            self._pm_holds[handle.pci_id] = 1
            self._pm_hold_restore[handle.pci_id] = adopted
            log.info(
                "adopted the runtime-PM hold on %s left by a previous daemon "
                "(power/control=on; will write %r back)",
                handle.pci_id,
                adopted,
            )
            return adopted

    def read_pm_control(self, gpu: str) -> str | None:
        """The `power/control` value for `gpu` ("on" or "auto"), or None when
        it cannot be read.

        PM-safe (docs/SAFETY.md S2): this takes no runtime-PM reference and
        never wakes a suspended card, so it is the read the daemon may make at
        startup, before it decides whether the value on disk is a hold of its
        own. Never raises for a missing or unreadable attribute; a GPU this
        driver does not know still raises, because that is a caller bug.
        """
        handle = self._get_handle(gpu)
        value, _reason = self._read_optional(handle.device_dir / "power" / "control")
        return value

    def set_pm_hold(self, gpu: str, hold: bool) -> None:
        """Take (`hold=True`) or release one hold on `gpu`'s runtime PM by
        writing `power/control`, per docs/SAFETY.md S2 / S7 and the eviction
        guard contract.

        Holds are reference-counted per GPU (`_pm_holds`), because this
        driver has two independent holders: the eviction guard's long hold and
        the momentary hold a `wake=True` mutation takes to get a sleeping card
        up. Releasing one hold leaves the other in force, and the value on
        disk is restored only when the count returns to zero. A `hold=False`
        for a GPU this driver holds no hold on is a no-op rather than a blind
        write of `auto`: the value on disk may belong to an operator or to
        another daemon (docs/SAFETY.md S8), and this driver never releases a
        hold it did not take.

        A hold this driver *authored* - one taken while `power/control` read
        something other than `on` - is recorded in the daemon's state file
        before the write, so a later daemon start can adopt it
        (`adopt_pm_hold`) even if this process dies without releasing it.
        """
        handle = self._get_handle(gpu)
        self._require_root()
        control_path = handle.device_dir / "power" / "control"
        if not control_path.exists():
            raise JsonRpcError(
                ERROR_UNSUPPORTED,
                f"GPU {gpu} has no power/control attribute; cannot hold runtime PM",
            )
        with self._pm_hold_lock:
            if hold:
                self._pm_hold_acquire(handle, control_path)
            else:
                self._pm_hold_release(handle, control_path)

    def _pm_hold_acquire(self, handle: _GpuHandle, control_path: pathlib.Path) -> None:
        """Take one hold on `handle` (caller holds `_pm_hold_lock`).

        The `power/control` value found at the 0 -> 1 transition is remembered
        and is what the matching release writes back. A value that already
        reads `on` is left alone: the card is held awake by someone else, and
        this hold only records that it also wants the card up.
        """
        held = self._pm_holds.get(handle.pci_id, 0)
        if held == 0:
            current, _reason = self._read_optional(control_path)
            restore = current or "auto"
            if current != "on":
                # We are about to author this `on`, so we say so on disk
                # first: the record is what a later daemon start needs to
                # adopt the hold (and to know it may write `auto` back). The
                # order matters - a crash between the two leaves a record
                # with control still reading `auto`, which the next start
                # reports and drops, rather than an `on` nobody owns.
                self._record_pm_hold(handle, restore)
                self.write_sysfs(control_path, "on")
                log.info(
                    "holding %s awake for runtime PM (power/control=on, was %r)",
                    handle.pci_id,
                    current,
                )
            self._pm_hold_restore[handle.pci_id] = restore
        self._pm_holds[handle.pci_id] = held + 1

    def _pm_hold_release(self, handle: _GpuHandle, control_path: pathlib.Path) -> None:
        """Release one hold on `handle` (caller holds `_pm_hold_lock`)."""
        held = self._pm_holds.get(handle.pci_id, 0)
        if held <= 0:
            return
        held -= 1
        self._pm_holds[handle.pci_id] = held
        if held:
            return
        restore = self._pm_hold_restore.pop(handle.pci_id, "auto")
        if restore == "on":
            # The card was already held when the first hold was taken, so
            # this is somebody else's hold and it stays: writing `auto` here
            # would drop it behind their back.
            return
        self.write_sysfs(control_path, restore)
        self._clear_pm_hold(handle)
        log.info("released the runtime-PM hold on %s (power/control=%s)", handle.pci_id, restore)

    def _record_pm_hold(self, handle: _GpuHandle, restore: str) -> None:
        """Persist that this driver authored the `on` it is about to write.

        A failure is logged and does not stop the hold: the alternative is
        letting a card with more VRAM resident than its GTT can absorb
        runtime-suspend, which is the freeze of docs/SAFETY.md S7. The cost of
        the failure is precisely the defect this record exists to fix - a
        hold no later daemon can prove is its own - so it is reported loudly.
        """
        if self._state is None:
            return
        try:
            self._state.record_pm_hold(handle.pci_id, restore)
        except Exception as exc:
            log.error(
                "could not record the runtime-PM hold on %s (%s); if this "
                "daemon dies before releasing it, the next one will not be "
                "able to adopt it",
                handle.pci_id,
                exc,
            )

    def _clear_pm_hold(self, handle: _GpuHandle) -> None:
        """Forget the record of a hold this driver took and gave back."""
        if self._state is None:
            return
        try:
            self._state.clear_pm_hold(handle.pci_id)
        except Exception as exc:
            log.error("could not clear the runtime-PM hold record for %s (%s)", handle.pci_id, exc)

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
            unknown_reasons=dict(handle.degraded_reasons),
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

    def refresh_limits(self, gpu: str) -> list[str]:
        """Fill in the limits that were unknown when `gpu` was discovered
        while it was asleep (docs/SAFETY.md S2/S4).

        The watchdog calls this exactly once, from its existing wake
        detector, after it has confirmed the card is active again. It runs
        one real full probe (`_reprobe_on_wake`), so the power cap range,
        the OD voltage/clock ranges and the fan curve ranges it could not
        read while the card was down become known, and the persisted Limits
        cache is refreshed. Returns the names of the fields that were
        unknown before and are known now; a probe failure (a read still
        failing, or the card having gone back to sleep) leaves the reasons
        in place and returns an empty list rather than raising.
        """
        handle = self._get_handle(gpu)
        before = dict(handle.degraded_reasons)
        fresh = self._reprobe_on_wake(handle)
        filled = sorted(field_name for field_name in before if field_name not in fresh.degraded_reasons)
        if filled:
            log.info("probe limits filled in for %s after wake: %s", gpu, ", ".join(filled))
        return filled

    def degraded_reasons(self, gpu: str) -> dict[str, str]:
        """Field name -> reason that field is unknown for `gpu`, including
        (under the key "probe") why the handle was not fully probed.

        Empty for a GPU that was probed cleanly while awake. This is the
        report a caller uses to tell "unknown, and here is why" apart from a
        bare null, and it is what `Limits.unknown_reasons` carries on the
        wire (docs/SAFETY.md S1/S2).
        """
        handle = self._get_handle(gpu)
        reasons = dict(handle.degraded_reasons)
        if handle.probe_reason:
            reasons["probe"] = handle.probe_reason
        return reasons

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
            # "Unknown, and here is why": the card is asleep (or a read
            # failed), so the ranges could not be read without waking it
            # (docs/SAFETY.md S2). The reasons are filled in for real by
            # refresh_limits() on the next detected wake.
            unknown_reasons=dict(handle.degraded_reasons),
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
                #: Nothing was read on this path: the card is suspended and
                #: these are the last-known values. The stamp is the moment
                #: they were actually read back, which may be None, so a view
                #: shows them as stale or unverified instead of current.
                verified_at=handle.last_verified_at,
            )

        #: True while every tunable this payload carries a value for was read
        #: from the device on this pass. One stamp covers the whole payload by
        #: the ruling, so a field that fell back to the in-memory cache (its
        #: node is absent, or the OD block does not carry it) must not be
        #: covered by a freshly minted "verified now": the payload then reports
        #: the moment of the last read that did cover everything, which may be
        #: None and then reads as unverified rather than as current.
        readback_complete = True

        power_cap_w = handle.last_power_cap_w
        if handle.hwmon_dir and (handle.hwmon_dir / "power1_cap").exists():
            power_cap_w = int(self._read(handle.hwmon_dir / "power1_cap")) / 1_000_000
        elif power_cap_w is not None:
            readback_complete = False

        voltage_offset_mv = handle.last_voltage_offset_mv
        clock_offset_mhz = handle.last_clock_offset_mhz
        od_path = handle.device_dir / "pp_od_clk_voltage"
        if od_path.exists():
            od_info = self._parse_od_clk_voltage(self._read(od_path))
            if od_info.vddgfx_offset_mv is not None:
                voltage_offset_mv = int(od_info.vddgfx_offset_mv)
            elif voltage_offset_mv is not None:
                readback_complete = False
            if handle.supports_clock_offset and od_info.sclk_offset_mhz is not None:
                clock_offset_mhz = int(od_info.sclk_offset_mhz)
            elif clock_offset_mhz is not None:
                readback_complete = False
        elif voltage_offset_mv is not None or clock_offset_mhz is not None:
            readback_complete = False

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
        if readback_complete:
            #: The tunables above were just read from hwmon/pp_od_clk_voltage,
            #: so this is the moment they were verified. Recorded on the handle
            #: so the suspended branch can report it verbatim rather than
            #: minting a time for a read that did not happen.
            verified_at = verification_stamp(time.time())
            handle.last_verified_at = verified_at
        else:
            #: Part of this payload is a cached value, so a fresh stamp here
            #: would claim a read of it that did not happen. The stamp is the
            #: last moment the payload was read whole (None when there has
            #: never been one), which under-states an age rather than
            #: over-stating a freshness.
            verified_at = handle.last_verified_at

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
            verified_at=verified_at,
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

    def _pm_state_sentence(self, handle: _GpuHandle, status: str) -> str:
        """What the PM-safe files say about a sleeping card, for an error
        message: `power/runtime_status` (already read by the caller) plus
        `power_state` when it is readable. Both are PM-safe (S2), so building
        this sentence cannot wake the card or re-arm its autosuspend."""
        power_state, _reason = self._read_optional(handle.device_dir / "power_state")
        sentence = f"power/runtime_status reads {status!r}"
        if power_state:
            sentence += f", power_state reads {power_state!r}"
        return sentence

    def _asleep_message(self, handle: _GpuHandle, status: str) -> str:
        """The refusal a mutation raises when the card is asleep and the
        caller did not ask for a wake.

        It names the state that was read, says why that state stops the
        mutation (a hwmon/OD access on a powered-down card fails with EBUSY,
        measured), and gives the two remedies that actually exist, in the
        order the daemon can perform them itself. It does not tell the
        operator to "wake it before mutating state" as though that were a
        thing they could do to a runtime-suspended card: that sentence was
        the defect this message exists to fix.
        """
        return (
            f"GPU {handle.pci_id} is runtime-suspended ({self._pm_state_sentence(handle, status)}), so its "
            f"hwmon and OD attributes cannot be read or written: an access to them fails with EBUSY while "
            f"the card is down. Retry with wake=true and the daemon will resume the card itself (hold "
            f"power/control=on, wait for active, apply, release the hold), or start a client that "
            f"initialises the card and retry"
        )

    def _wake_failed_message(self, handle: _GpuHandle, status: str, detail: str) -> str:
        """The refusal for a `wake=true` mutation whose resume attempt failed.

        It reports the resume attempt and its outcome rather than repeating
        the request's own advice back at the caller, and it never claims the
        card is up: the state it names is the one it read.
        """
        return (
            f"GPU {handle.pci_id} is runtime-suspended ({self._pm_state_sentence(handle, status)}) and the "
            f"daemon could not resume it: {detail}. Nothing has been changed. Start a client that "
            f"initialises the card (any process that opens /dev/dri/renderD*) and retry, or set the value "
            f"with wake=false once the card is up"
        )

    def _release_wake_hold(self, handle: _GpuHandle) -> None:
        """Drop the momentary hold a wake took, if it is still held.

        A failed release is logged and never raised: it must not replace the
        caller's own error, and a card left held is the safe direction (the
        eviction guard's own release path is unaffected, see `set_pm_hold`).
        """
        try:
            self.set_pm_hold(handle.pci_id, False)
        except JsonRpcError as exc:
            log.error("failed to release the runtime-PM hold on %s: %s", handle.pci_id, exc)

    def _resume_for_mutation(self, handle: _GpuHandle) -> tuple[bool, str]:
        """Resume a runtime-suspended card, for real, from the daemon.

        Returns `(resumed, detail)`. The one interface userspace has for this
        is `power/control` (see the module docstring: S2 forbids opening
        `/dev/dri/*`, and a hwmon read on a powered-down card fails with EBUSY
        rather than waking it), so this takes a momentary hold on it and waits
        for `power/runtime_status` to read `active`. On success the hold is
        left in place for the caller to release once it has done its work; on
        every failure path the hold is released here, so a failed wake never
        leaves a card held awake.
        """
        control_path = handle.device_dir / "power" / "control"
        if not control_path.exists():
            return False, "this GPU has no power/control attribute, so the daemon has no way to resume it"
        try:
            self.set_pm_hold(handle.pci_id, True)
        except JsonRpcError as exc:
            return False, f"the daemon could not take a runtime-PM hold on the card ({exc})"

        started = time.monotonic()
        active, status = False, "unknown"
        while True:
            active, status, _reason = self._pm_active_state(handle.device_dir)
            if active or time.monotonic() - started >= self._wake_timeout_s:
                break
            time.sleep(WAKE_POLL_S)
        if not active:
            self._release_wake_hold(handle)
            return False, (
                f"writing power/control=on did not bring it up within {self._wake_timeout_s:g} s "
                f"(power/runtime_status still reads {status!r})"
            )

        # The measured window after a D3cold exit before the device answers
        # again (WAKE_SETTLE_S), then re-read: a card that dropped straight
        # back to sleep is reported, never written to.
        if self._wake_settle_s > 0:
            time.sleep(self._wake_settle_s)
        still_active, status, _reason = self._pm_active_state(handle.device_dir)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if not still_active:
            self._release_wake_hold(handle)
            return False, (
                f"it reached 'active' and then suspended again inside the settle window "
                f"(power/runtime_status reads {status!r})"
            )
        return True, f"resumed with a runtime-PM hold (power/control=on) and read 'active' after {elapsed_ms} ms"

    @contextlib.contextmanager
    def _awake_for_mutation(self, handle: _GpuHandle, wake: bool):
        """Hold the card up for the duration of a mutation, or refuse.

        docs/SAFETY.md S2: a mutation on a sleeping card is refused with
        `GpuAsleep` unless the request carries `wake: true`. This is also
        where `wake: true` is honoured, which is the part that was missing:
        it used to only skip the refusal, so the next hwmon access failed with
        EBUSY on a D3cold card and the error's own advice did not work.

        Inside the block the card is up and held (a `power/control=on` hold it
        cannot autosuspend through), so a mutation there may read and write
        the device freely. The hold is released when the block exits,
        including when the mutation inside it raises, so the card is left on
        the runtime PM it had and autosuspends again normally.
        """
        awake, status, _reason = self._pm_active_state(handle.device_dir)
        if awake:
            yield
            return
        if not wake:
            raise JsonRpcError(ERROR_GPU_ASLEEP, self._asleep_message(handle, status))
        resumed, detail = self._resume_for_mutation(handle)
        if not resumed:
            raise JsonRpcError(ERROR_GPU_ASLEEP, self._wake_failed_message(handle, status, detail))
        log.info("mutation on %s: %s", handle.pci_id, detail)
        try:
            yield
        finally:
            self._release_wake_hold(handle)

    @staticmethod
    def _limit_unknown_reason(handle: _GpuHandle, field_name: str) -> str:
        """The recorded reason `field_name` is unknown, or an honest
        fallback when nothing was recorded (never a fabricated range)."""
        return handle.degraded_reasons.get(field_name) or (
            "the limit was not readable when this GPU was discovered and no reason was recorded"
        )

    def _require_limit_known(self, handle: _GpuHandle, *, field_name: str, limit_name: str,
                             action: str, asleep: bool) -> None:
        """Refuse to act on a limit that is still unknown, naming it.

        docs/SAFETY.md S1/S2: validating against a default, a zero range or
        any other invented bound would be worse than refusing, because a
        fabricated range both accepts values the card may reject and reports
        them as safe. Raises GpuAsleep when the card is runtime-suspended
        (its limits could not be read without waking it) and DriverError when
        the card is active but the attribute itself was unreadable.
        """
        reason = self._limit_unknown_reason(handle, field_name)
        if asleep:
            state_text = "the card is asleep and its limits cannot be read without waking it"
            remedy = (
                "Pass wake=true and the daemon will resume the card itself "
                "(power/control=on) and probe it, then retry."
            )
        else:
            state_text = "the card is active but that attribute could not be read"
            remedy = "Retry once it reads cleanly; nothing has been changed."
        raise JsonRpcError(
            ERROR_GPU_ASLEEP if asleep else ERROR_DRIVER_ERROR,
            f"refusing to {action}: the {limit_name} for GPU {handle.pci_id} is still unknown "
            f"({reason}); {state_text}, so there is no honest range to validate against. {remedy}",
        )

    def _validate_limits_for_mutation(self, gpu: str,
                                      power_cap_w: float | None = None,
                                      voltage_offset_mv: int | None = None,
                                      clock_offset_mhz: int | None = None) -> None:
        """Check a mutation against the driver-reported limits for `gpu`.

        docs/SAFETY.md S1/S2: a requested value is checked against the
        driver-reported range whenever that range is known. While the card is
        active the range is read live, and the write-then-read-back each
        mutation performs is what catches a write the kernel refuses. While it
        is runtime-suspended there is no live hardware to read, so the range
        is the cached `Limits`, and that read-back is the only remaining
        safety net; which state the card is in is read here, from the PM-safe
        files, rather than taken from the caller (`_awake_for_mutation` has
        already established the card is up for a `wake=true` mutation, and a
        caller that runs this on a sleeping card gets the cached range and the
        asleep-worded refusal below).

        The previous rule skipped the check when the card was active, on the
        grounds that the read-back was already the safety net. That is no
        longer the whole story: a `wake=true` mutation on a sleeping card
        resumes it first, so a value that used to be checked against the
        cached range would have lost that check at the moment the card was
        woken. S1 says the range is checked; a wake is not a reason to stop
        checking it.

        What this does check on both paths is the unknown case. When the
        range a mutation needs is itself still unknown (a card that was only
        ever discovered in D3cold, or an attribute that could not be read),
        this raises a specific error naming that limit and saying which state
        the card is in. It deliberately does not fall back to a default or an
        invented range: a fabricated range both accepts values the card may
        reject and reports them as safe (docs/SAFETY.md S1).
        """
        handle = self._get_handle(gpu)
        alive, status, _reason = self._pm_active_state(handle.device_dir)
        asleep = not alive
        limits = self.get_limits(gpu)
        if power_cap_w is not None:
            if limits.power_cap_w.min is None or limits.power_cap_w.max is None:
                self._require_limit_known(
                    handle,
                    field_name="power_cap_range_w",
                    limit_name="power cap range (power1_cap_min..power1_cap_max)",
                    action=f"validate a power cap of {power_cap_w} W",
                    asleep=asleep,
                )
            else:
                safety.validate_power_cap_w(power_cap_w, limits.power_cap_w.min, limits.power_cap_w.max)
        if voltage_offset_mv is not None:
            if limits.voltage_offset_mv.min is None or limits.voltage_offset_mv.max is None:
                self._require_limit_known(
                    handle,
                    field_name="voltage_offset_range_mv",
                    limit_name="OD voltage offset range (pp_od_clk_voltage OD_RANGE)",
                    action=f"validate a voltage offset of {voltage_offset_mv} mV",
                    asleep=asleep,
                )
            else:
                safety.validate_voltage_offset_mv(
                    voltage_offset_mv, limits.voltage_offset_mv.min, limits.voltage_offset_mv.max
                )
        if clock_offset_mhz is not None:
            driver_min = limits.clock_offset_mhz.min if limits.clock_offset_mhz else None
            driver_max = limits.clock_offset_mhz.max if limits.clock_offset_mhz else None
            if driver_min is None or driver_max is None:
                self._require_limit_known(
                    handle,
                    field_name="clock_offset_range_mhz",
                    limit_name="OD clock offset range (pp_od_clk_voltage SCLK_OFFSET)",
                    action=f"validate a clock offset of {clock_offset_mhz} MHz",
                    asleep=asleep,
                )
            else:
                safety.validate_clock_offset_mhz(clock_offset_mhz, driver_min, driver_max)

    def set_power_cap(self, gpu: str, watts: float, *, wake: bool = False) -> GpuState:
        handle = self._get_handle(gpu)
        self._require_root()
        with self._awake_for_mutation(handle, wake):
            # A wake runs a real probe, so re-read the handle: the capability
            # flags and cached ranges a card first seen asleep could not
            # report are filled in by it.
            handle = self._get_handle(gpu)
            if not handle.supports_power_cap or not handle.hwmon_dir:
                raise JsonRpcError(ERROR_UNSUPPORTED, f"GPU {gpu} does not report a power cap range")
            self._validate_limits_for_mutation(gpu, power_cap_w=watts)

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
            # The read-back above is what confirms the write, and get_state()
            # below reads the card again while it is still awake (the wake
            # hold is released after this block exits), so nothing is taken
            # from a pre-write cache.
            handle.last_power_cap_w = new_uw / 1_000_000
            return self.get_state(gpu)

    def set_voltage_offset(self, gpu: str, mv: int, *, wake: bool = False) -> GpuState:
        handle = self._get_handle(gpu)
        self._require_root()
        with self._awake_for_mutation(handle, wake):
            # A wake runs a real probe, so re-read the handle: the capability
            # flags and cached ranges a card first seen asleep could not
            # report are filled in by it.
            handle = self._get_handle(gpu)
            if not handle.supports_voltage_offset:
                raise JsonRpcError(ERROR_UNSUPPORTED, f"GPU {gpu} does not support a voltage offset")
            self._validate_limits_for_mutation(gpu, voltage_offset_mv=mv)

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
        with self._awake_for_mutation(handle, wake):
            # A wake runs a real probe, so re-read the handle: the capability
            # flags and cached ranges a card first seen asleep could not
            # report are filled in by it.
            handle = self._get_handle(gpu)
            if not handle.supports_clock_offset:
                raise JsonRpcError(ERROR_UNSUPPORTED, f"GPU {gpu} does not support a clock offset")
            self._validate_limits_for_mutation(gpu, clock_offset_mhz=mhz)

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
        with self._awake_for_mutation(handle, wake):
            # A wake runs a real probe, so re-read the handle: the capability
            # flags and cached ranges a card first seen asleep could not
            # report are filled in by it.
            handle = self._get_handle(gpu)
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
        with self._awake_for_mutation(handle, wake):
            # A wake runs a real probe, so re-read the handle: the capability
            # flags and cached ranges a card first seen asleep could not
            # report are filled in by it.
            handle = self._get_handle(gpu)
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

        A pwm of 0 is never clamped upward. A 0 in a curve is a deliberate
        stop command rather than an out-of-range value, and this hardware
        honours it; the reported `FAN_CURVE(fan speed)` minimum is the
        firmware's floor for its own automatic mode, so applying it here would
        raise every 0 in a caller's curve back to that floor. The read-back
        after the commit is what reports what the firmware actually did.

        Only an exact 0 is exempt: every other value, negative included, is an
        out-of-range pwm and is clamped into the reported range like any other.
        A negative is deliberately not floored to 0, because an invalid value
        must not become a command to stop the fan.
        """
        clamped: list[list[float]] = []
        temp_lo, temp_hi = handle.fan_curve_temp_range or (0.0, 110.0)
        pwm_lo, pwm_hi = handle.fan_curve_pwm_range or (0.0, 100.0)
        for temp, pwm in curve:
            out_pwm = pwm if pwm == 0.0 else safety.clamp(pwm, pwm_lo, pwm_hi)
            clamped.append([safety.clamp(temp, temp_lo, temp_hi), out_pwm])

        # Clamping can collapse distinct temps to the same clamped value
        # (e.g. two low-temp points both floored to temp_lo); merge those,
        # keeping the higher pwm so the non-decreasing rule still holds. This
        # is a slot merge, not a floor: it only triggers when two points end
        # up at the same clamped temperature (a curve reaching past the card's
        # reported temp maximum), and it cools rather than stalls.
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
        # A literal 0 table point is refused with a specific, explanatory
        # message rather than silently raised to the table's floor or written
        # and bounced back as a raw EINVAL/DriverError. Measured 2026-09-14:
        # the kernel rejects a fan-curve write containing pwm=0 with EINVAL,
        # and the card's own FAN_CURVE(fan speed) range starts at 30 %.
        refusal = self._od_curve_refusal_message(handle, resampled)
        if refusal is not None:
            raise JsonRpcError(ERROR_UNSUPPORTED, refusal)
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
            mapped = self._map_od_fan_curve_kernel_refusal(handle, resampled, exc)
            if mapped is not None:
                raise mapped from exc
            if isinstance(exc, JsonRpcError):
                raise
            raise JsonRpcError(ERROR_DRIVER_ERROR, f"failed to apply fan curve for {gpu}: {exc}") from exc
        return self.get_state(gpu)

    @staticmethod
    def _od_curve_refusal_message(handle: _GpuHandle, points: list[list[float]]) -> str | None:
        """Why this card's fan table cannot take `points`, or None if it can.

        Only one thing is refused here, because only one thing is known: a
        literal pwm 0. Measured 2026-09-14 on the R9700, a fan-curve write
        containing pwm=0 is rejected by the kernel with EINVAL, in any slot;
        the table's own floor is `FAN_CURVE(fan speed)` 30 %. The value is
        never silently raised, because a user's 0 is a deliberate request and
        turning it into 30 % would be a different one. The 0-RPM region is
        firmware-owned instead: below the engage threshold the daemon leaves
        the table with the firmware, which is how the fan actually stops.
        """
        if not any(pwm == 0.0 for _temp, pwm in points):
            return None
        floor = (
            float(handle.fan_curve_pwm_range[0])
            if handle.fan_curve_pwm_range
            else float(safety.FAN_CURVE_TABLE_PWM_MIN_PCT)
        )
        return (
            f"the fan table on this card cannot accept pwm 0: the kernel refuses a 0 "
            f"fan-curve point with EINVAL (measured on this card) and the table's own "
            f"floor is {floor:g} % (FAN_CURVE(fan speed)). The "
            f"<= {safety.FAN_ENGAGE_C:g} C no-spin region is firmware-owned: the daemon "
            f"releases the table to the firmware there, which is how the fan reaches "
            f"0 RPM. Remove the 0 point; the curve was not written and nothing changed"
        )

    def _map_od_fan_curve_kernel_refusal(
        self, handle: _GpuHandle, points: list[list[float]], exc: BaseException
    ) -> JsonRpcError | None:
        """Translate a kernel refusal of an OD fan-curve write into its cause.

        Measured 2026-09-14 on the R9700: EINVAL means a submitted point held
        pwm 0 (see `_od_curve_refusal_message`, which pre-empts the common
        case), and EIO means the table's five anchors were not all covered by
        the submitted set (fewer than five points, or an irregular spacing).
        Anything that is not one of those two leaves the caller to report the
        raw driver error, because guessing a cause is worse than naming it.
        """
        errno_cause = None
        current: BaseException | None = exc
        depth = 0
        while current is not None and depth < 5:
            if isinstance(current, OSError) and current.errno is not None:
                errno_cause = current
                break
            current = current.__cause__
            depth += 1
        if errno_cause is None:
            return None
        floor = (
            float(handle.fan_curve_pwm_range[0])
            if handle.fan_curve_pwm_range
            else float(safety.FAN_CURVE_TABLE_PWM_MIN_PCT)
        )
        slots = max(2, handle.fan_curve_max_points)
        if errno_cause.errno == errno.EINVAL:
            pre_empted = self._od_curve_refusal_message(handle, points)
            if pre_empted is not None:
                return JsonRpcError(ERROR_UNSUPPORTED, pre_empted)
            return JsonRpcError(
                ERROR_UNSUPPORTED,
                f"the fan table on this card refused the curve (the kernel answered EINVAL"
                f", measured 2026-09-14): on this card that is the kernel's answer to a"
                f" pwm 0 point, and this curve holds none - check every point against the"
                f" table's own report (pwm {floor:g}..100 %, hotspot temperature inside"
                f" FAN_CURVE(hotspot temp)). Nothing was committed",
            )
        if errno_cause.errno == errno.EIO:
            return JsonRpcError(
                ERROR_UNSUPPORTED,
                f"the fan table on this card refused the curve (EIO): the table has "
                f"{slots} anchors and needs all of them covered with strictly increasing "
                f"temperatures and pwm at or above {floor:g} % - this curve resamples to "
                f"{len(points)} point(s). Extend the curve so all {slots} anchors are "
                f"covered; nothing was committed",
            )
        return None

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
        with self._awake_for_mutation(handle, wake):
            # A wake runs a real probe, so re-read the handle: the capability
            # flags and cached ranges a card first seen asleep could not
            # report are filled in by it.
            handle = self._get_handle(gpu)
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


def _missing_power_cap_reason(hwmon_dir: pathlib.Path | None) -> str:
    """Why no power cap range can be reported: the attributes are not present
    at all (the present-but-unreadable case records its own reason above).

    A missing attribute is a capability the card does not have, and the
    reason says so in words rather than leaving a bare null: a fabricated
    range (or a fabricated 0) would both look like a valid,
    `safety.clamp()`-acceptable bound (docs/SAFETY.md S1/S2).
    """
    if hwmon_dir is None:
        return (
            "this card exposes no hwmon directory, so power1_cap_min/power1_cap_max "
            "are not present; the card reports no power cap range"
        )
    return (
        "power1_cap_min/power1_cap_max are not present in this card's hwmon directory; "
        "the card reports no power cap range"
    )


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

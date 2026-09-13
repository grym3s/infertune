"""BaseDriver ABC: the contract every GPU backend (Linux sysfs, Windows ADLX,
mock) must implement.

All methods are synchronous and blocking by design; `ipc_server.py` calls
them through `loop.run_in_executor()` so a slow sysfs/ADLX round trip never
stalls the asyncio event loop (see docs/ARCHITECTURE.md "Threading").

Every mutating method follows docs/SAFETY.md S3: validate the requested
value (against `Limits` and `shared.safety`), snapshot the current state,
write, read back from the hardware, and on any exception restore the
snapshot before re-raising. Mutating methods accept `wake: bool = False`
per docs/SAFETY.md S2: if the GPU is runtime-suspended and applying the
value would require waking it, a driver must raise
`JsonRpcError(ERROR_GPU_ASLEEP, ...)` unless `wake` is True.

Abstract methods here are the one place in the codebase allowed to raise
`NotImplementedError` (see tests/test_no_stubs.py); every concrete driver
must implement all of them with real logic, never a stub.
"""

from __future__ import annotations

import dataclasses
from abc import ABC, abstractmethod

from shared.protocol import (
    ERROR_UNSUPPORTED,
    GpuInfo,
    GpuState,
    JsonRpcError,
    Limits,
    TelemetrySample,
)


@dataclasses.dataclass(frozen=True)
class VramInUseMeasurement:
    """One VRAM-in-use measurement from a PM-safe source (docs/SAFETY.md S7).

    `bytes` is the measured total, or None when the measurement cannot be
    taken, in which case `reason` says why. `reason` is never empty and is
    always safe to log, so an unknown measurement can be reported honestly
    instead of being turned into a fabricated 0.

    `complete` says whether that measurement covers the whole device. False
    means it does not: the value is not the device-wide figure and must not
    be used as one. It usually means the scan is known to have missed
    something on THIS device (an unreadable process, a client with no VRAM
    field), so the true figure is at least `bytes` and may be higher, but the
    flag is not a promise about the direction: a caller that also holds an
    independent device-wide figure may report `complete=False` for a value
    that EXCEEDS it, which is what a per-client sum does when it counts a
    buffer shared between clients once per importing client. Read the flag as
    "this does not cover the device", never as "the truth is at least this".
    A measurement with `bytes is None` is never complete.

    `device_wide_bytes` is the device-wide figure a device-wide read answered
    with, when that figure came back SMALLER than `bytes`. It is set only in
    that case, because it is the one thing that makes an incomplete `bytes`
    safe to release a hold on: the per-client sum is then an upper bound on
    the device-wide figure, so a release decided on `device_wide_bytes`
    cannot be a release on a number known to be too small, and a hold kept on
    `bytes` alone would be a hold on a figure the device-wide read has just
    contradicted. A complete measurement never carries it: there, `bytes` IS
    the device-wide figure. It is the figure the guard's release rule keys
    on, which is what keeps that rule single: a hold is only ever dropped on
    a device-wide figure.

    `gaps` names the KINDS of coverage hole the scan hit, as stable slugs
    (`"unattributable-fd"`, `"fieldless-client"`, ...), never counts or byte
    totals. It is what the caller keys its log de-duplication on: the reason
    string carries live numbers and so changes on nearly every poll, while
    the set of gap kinds is stable for as long as the situation is. A
    complete measurement has no gaps, and a measurement with gaps is not
    complete; both directions are enforced below.
    """

    bytes: int | None
    reason: str
    complete: bool = False
    gaps: tuple[str, ...] = ()
    device_wide_bytes: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError("a VRAM-in-use measurement must carry a reason")
        if self.bytes is not None and self.bytes < 0:
            raise ValueError(f"VRAM in use cannot be negative ({self.bytes})")
        if self.bytes is None and self.complete:
            raise ValueError("an unknown VRAM-in-use measurement cannot be complete")
        if self.complete and self.gaps:
            raise ValueError(f"a complete VRAM-in-use measurement cannot have gaps ({self.gaps})")
        if self.complete and self.device_wide_bytes is not None:
            raise ValueError(
                "a complete VRAM-in-use measurement is the device-wide figure and "
                f"cannot also carry a smaller one ({self.device_wide_bytes})"
            )
        if self.device_wide_bytes is not None and (
            self.bytes is None or not 0 <= self.device_wide_bytes < self.bytes
        ):
            raise ValueError(
                "a device-wide figure carried alongside a per-client sum must be a "
                f"non-negative figure below it ({self.device_wide_bytes} vs {self.bytes})"
            )


class BaseDriver(ABC):
    """Abstract GPU driver backend used by tunerd.

    A concrete driver owns exactly one class of hardware access (Linux
    sysfs, Windows ADLX, or the in-memory mock emulator) and never leaks
    that detail past this interface: `ipc_server.py` only ever calls these
    methods and only ever sees `shared.protocol` dataclasses / `JsonRpcError`.
    """

    #: Short human-readable driver name reported in `DaemonInfo.driver` and
    #: `DaemonStatus.driver` (e.g. "mock", "amdgpu", "adlx").
    name: str = "base"

    @abstractmethod
    def list_gpus(self) -> list[GpuInfo]:
        """Enumerate every GPU this driver manages.

        Must identify each GPU by a stable identity string (vendor/device/
        subsystem + discovered PCI address, per docs/SAFETY.md S2), never by
        a `cardN` index that can shuffle across boots.
        """
        raise NotImplementedError

    def known_gpu_ids(self) -> list[str] | None:
        """The GPU ids this driver has already discovered, without touching
        hardware — or None when it cannot answer without a discovery walk.

        This is what a caller that only needs the id list (the daemon's
        `daemon_status`, which a GUI polls every few seconds) must use
        instead of `list_gpus()`: a discovery walk re-probes every card, and
        on Linux a sysfs/hwmon read takes a runtime-PM reference which
        re-arms the card's autosuspend timer. A poll shorter than that timer
        is therefore the app holding the card awake, and with it the fan
        (docs/SAFETY.md S2; measured on the R9700, whose autosuspend delay is
        5 s, with the GUI's 3 s poll).

        The default is None: a driver whose ids cost nothing to re-derive
        can stay on `list_gpus()`, and the caller falls back to it. A driver
        that returns a list must not read hardware to produce it.
        """
        return None

    @abstractmethod
    def get_limits(self, gpu: str) -> Limits:
        """Return the hardware-reported tuning limits for `gpu`.

        Raises JsonRpcError(GpuNotFound) if `gpu` is not a known identity.
        """
        raise NotImplementedError

    @abstractmethod
    def get_state(self, gpu: str) -> GpuState:
        """Return the currently-applied `GpuState` for `gpu`, read live from
        the driver (or from cached PM-safe files while the GPU is
        suspended, per docs/SAFETY.md S2).
        """
        raise NotImplementedError

    @abstractmethod
    def read_telemetry(self, gpu: str) -> TelemetrySample:
        """Return one `TelemetrySample` for `gpu`.

        While the GPU is runtime-suspended, per docs/SAFETY.md S2, this must
        not touch hwmon/pp_*/gpu_busy_percent/mem_info_* and instead returns
        `awake=False` with the remaining fields null.
        """
        raise NotImplementedError

    @abstractmethod
    def is_awake(self, gpu: str) -> bool:
        """True if `gpu` is not runtime-suspended (Linux runtime PM);
        always True on platforms/drivers without runtime PM.
        """
        raise NotImplementedError

    @abstractmethod
    def set_power_cap(self, gpu: str, watts: float, *, wake: bool = False) -> GpuState:
        """Set the power cap in watts. Raises OutOfRange, Unsupported (if the
        driver reports no power-cap range), GpuAsleep, or DriverError.

        `wake` is part of every mutation's contract (docs/SAFETY.md S2): a
        `wake=False` request on a runtime-suspended GPU raises GpuAsleep, and
        a `wake=True` request means the driver resumes the card *itself*
        before it writes (`LinuxSysfsDriver` holds `power/control` on for the
        duration and releases it afterwards; the mock driver wakes its model)
        rather than attempting a write it knows will fail. See docs/PROTOCOL.md
        for the client-facing form of this.
        """
        raise NotImplementedError

    @abstractmethod
    def set_voltage_offset(self, gpu: str, mv: int, *, wake: bool = False) -> GpuState:
        """Set the GPU voltage offset in mV (always <= 0, S1)."""
        raise NotImplementedError

    @abstractmethod
    def set_clock_offset(self, gpu: str, mhz: int, *, wake: bool = False) -> GpuState:
        """Set the GPU core clock offset in MHz. Unsupported if the driver
        reports no clock-offset range."""
        raise NotImplementedError

    @abstractmethod
    def set_fan_mode(self, gpu: str, mode: str, pwm_pct: int | None = None, *, wake: bool = False) -> GpuState:
        """Set the fan mode to "auto" (firmware control), "manual" (fixed
        `pwm_pct`), or "curve" (use the last `set_fan_curve` curve)."""
        raise NotImplementedError

    @abstractmethod
    def set_fan_curve(self, gpu: str, points: list[list[float]], *, wake: bool = False) -> GpuState:
        """Set the fan curve (`[[temp_c, pwm_pct], ...]`) and switch fan mode
        to "curve". Validation of the curve shape is the caller's
        responsibility (`shared.safety.validate_fan_curve`); the driver may
        assume `points` is already validated."""
        raise NotImplementedError

    @abstractmethod
    def reset_defaults(self, gpu: str, *, wake: bool = False) -> GpuState:
        """Restore stock: power cap to driver default, voltage/clock offset
        to 0, fan mode to auto."""
        raise NotImplementedError

    # -----------------------------------------------------------------
    # VRAM eviction guard capabilities (docs/SAFETY.md S7, project KB
    # [[dgpu-vram-eviction-hazard]]).
    #
    # These are deliberately concrete defaults rather than @abstractmethod:
    # reporting the two eviction-guard measurements and holding runtime PM
    # are optional capabilities, and a backend without runtime PM (the ADLX
    # driver) must keep working without being forced to implement them. A
    # driver that has the data overrides these; one that does not inherits
    # the "unavailable" answer below.
    #
    # Both measurements legitimately may be unavailable, and None is the
    # honest answer for that. A caller must never turn a None into a 0: a
    # fabricated zero VRAM reading looks like a safe, idle card and would
    # let the eviction guard drop a hold it should keep.
    #
    # The VRAM-in-use measurement must come from a PM-safe source: a read
    # that takes a runtime-PM reference (the amdgpu `mem_info_*` attributes)
    # re-arms the card's autosuspend timer, so a caller that reads one once
    # a second keeps the card in D0 forever. Procfs fdinfo is the safe
    # source on Linux (see `daemon/drivers/procfs_vram.py`); the total GTT
    # size is a static property of the device and must be read once and
    # cached rather than re-read every poll.
    # -----------------------------------------------------------------

    def read_runtime_suspended_time_s(self, gpu: str) -> float | None:
        """Monotonic count of how long `gpu` has spent runtime-suspended, in
        seconds (Linux `power/runtime_suspended_time`, which docs/SAFETY.md
        S2 lists as safe to read at any time and any rate).

        None means the driver cannot report it (a platform without runtime
        PM, e.g. ADLX). It never means zero: a fabricated 0 would look like
        "this card has never suspended", which is exactly the reading a
        caller must not invent.
        """
        return None

    def refresh_limits(self, gpu: str) -> list[str]:
        """Re-read the limits/ranges that were unknown when `gpu` was last
        probed, and return the names of those that are now known.

        Called by the watchdog exactly once, immediately after it detects
        that `gpu` woke from runtime suspend: a card discovered while it was
        asleep has no power cap range, no OD range and no fan curve range
        yet, and this is the documented moment to fill them in (docs/SAFETY.md
        S4). It deliberately is not a timer and not a poll: it runs only on
        the existing wake detection, so a card that stays asleep is never
        woken just to be measured.

        A driver whose GPUs have no "discovered while asleep" gap (the mock
        and Windows drivers) refreshes nothing and returns an empty list.
        """
        return []

    def measure_vram_in_use(self, gpu: str) -> "VramInUseMeasurement":
        """Measure the VRAM in use on `gpu` from a PM-SAFE source.

        Safe to call at any rate and at any time, including while the card
        is runtime-suspended: a source that takes a runtime-PM reference (the
        amdgpu `mem_info_*` attributes) must never be read here or from any
        poll loop (docs/SAFETY.md S2/S7). On Linux this is the aggregation of
        the DRM fdinfo blocks under `/proc/<pid>/fdinfo/<fd>`.

        The result is a `VramInUseMeasurement`: `.bytes` is the measurement,
        or None when it cannot be taken, with `.reason` always explaining
        which. None never means zero; a caller must not substitute one.
        `.complete` and `.gaps` say whether the number covers the whole
        device and, if not, what kind of hole it has (see
        `VramInUseMeasurement`).
        """
        return VramInUseMeasurement(
            None,
            f"driver {self.name!r} has no PM-safe VRAM-in-use source for {gpu}",
        )

    def read_vram_in_use_confirm_bytes(self, gpu: str) -> int | None:
        """Device-wide VRAM in use on `gpu` in bytes, from a PM-REFERENCING
        source, or None when it is unavailable.

        This is the eviction guard's coverage confirm, and it is deliberately
        NOT PM-safe: on Linux it reads amdgpu's `mem_info_vram_used`, which
        takes a runtime-PM reference and re-arms the card's 5 s autosuspend
        timer. It exists because the PM-safe fdinfo aggregate cannot see
        clients that allocate through ROCm/KFD, so on an AI box the safe
        source can read far below the truth.

        Contract for callers (docs/SAFETY.md S7): call this only when the
        PM-safe measurement came back incomplete for this device, at most one
        ATTEMPT per `Watchdog.GUARD_CONFIRM_INTERVAL_S` (the interval bounds
        how often a PM-referencing attribute may be touched at all, so it
        applies to a call that returns None or raises exactly as it does to
        one that answers), only after `is_awake()` has confirmed the card is
        already active, and never as a way to wake a sleeping card. A driver
        that has no such source returns None, and its PM-safe measurement had
        then better never be incomplete.

        A driver implementing this MUST be able to answer for a device whose
        VRAM its PM-safe source cannot fully see: it is the only terminating
        path out of a hold taken over an unattributable client.
        """
        return None

    def read_gtt_total_bytes(self, gpu: str) -> int | None:
        """Total GTT (Graphics Translation Table) size for `gpu`, in bytes,
        or None when the driver cannot report it right now. None never
        means zero.

        A driver that has to read this from a PM-referencing attribute must
        read it at most once and cache it: total GTT is a static property of
        the device while the machine is up, so it is not re-read on every
        eviction-guard poll (docs/SAFETY.md S7).
        """
        return None

    def read_pm_control(self, gpu: str) -> str | None:
        """The device's `power/control` value ("on" or "auto"), or None when
        this driver has no runtime PM for `gpu` or the attribute cannot be
        read.

        PM-safe (docs/SAFETY.md S2): reading it takes no runtime-PM reference
        and never wakes a suspended card, which is what makes it usable at
        daemon startup. It exists so the daemon can tell which holds on disk
        are its own before it writes anything (see
        `shared.safety.evaluate_pm_hold_startup`). A driver without runtime
        PM returns None, and the daemon then adopts nothing and writes
        nothing.
        """
        return None

    def adopt_pm_hold(self, gpu: str, restore: str) -> str | None:
        """Take over an `on` in `power/control` as one of this driver's own
        holds, without writing to the device, and return the value the hold
        will write back when it is released.

        This is the startup half of the hold contract (docs/SAFETY.md S2/S7):
        a hold outlives the process that took it, so a daemon that starts on a
        card its previous life pinned must adopt that hold (making it
        releasable) rather than treat it as a stranger's. Returns None when
        there is nothing to adopt - no runtime PM here, the attribute does not
        read `on`, or this driver already holds a hold on the card - and
        writes nothing on every path.
        """
        return None

    def set_pm_hold(self, gpu: str, hold: bool) -> None:
        """Pin `gpu` awake (`hold=True`) or restore normal runtime PM
        (`hold=False`) for the eviction guard.

        This is the hold/release primitive the guard uses, expressed in
        terms this driver already owns: on Linux it is a write of "on" /
        "auto" to the device's `power/control`, the same mechanism the
        other R9700 tuning daemon uses. Drivers whose GPUs are not
        runtime-PM-managed inherit this default and raise Unsupported;
        the guard only ever calls it for a card that reports
        `supports.runtime_pm`.
        """
        raise JsonRpcError(
            ERROR_UNSUPPORTED,
            f"driver {self.name!r} cannot hold runtime PM for {gpu}",
        )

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

from abc import ABC, abstractmethod

from shared.protocol import (
    ERROR_UNSUPPORTED,
    GpuInfo,
    GpuState,
    JsonRpcError,
    Limits,
    TelemetrySample,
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
        driver reports no power-cap range), GpuAsleep, or DriverError."""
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
    # VRAM eviction guard capabilities (docs/SAFETY.md, project KB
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

    def read_vram_in_use_bytes(self, gpu: str) -> int | None:
        """Total VRAM currently in use on `gpu`, in bytes, or None.

        None means the driver cannot report it right now (for example a
        runtime-suspended card, whose mem_info attributes must not be read
        per docs/SAFETY.md S2). It never means zero.
        """
        return None

    def read_gtt_total_bytes(self, gpu: str) -> int | None:
        """Total GTT (Graphics Translation Table) size for `gpu`, in bytes,
        or None when the driver cannot report it right now. None never
        means zero.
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

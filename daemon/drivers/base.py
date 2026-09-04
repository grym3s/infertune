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

from shared.protocol import GpuInfo, GpuState, Limits, TelemetrySample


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

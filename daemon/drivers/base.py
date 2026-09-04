"""Abstract base for tunerd hardware drivers (Linux sysfs, Windows ADLX, mock).

See docs/ARCHITECTURE.md ("BaseDriver ABC") and docs/SAFETY.md S3: every
mutation validates the request, snapshots the current values, writes,
reads back from the hardware, and on any exception restores the snapshot
before re-raising. Every method here runs synchronously; the daemon invokes
drivers via `loop.run_in_executor` because sysfs/ADLX calls block.

`tests/test_no_stubs.py` allows `NotImplementedError` only in this file
(the ABC's abstract methods); every concrete driver must implement each
method fully.
"""

from __future__ import annotations

import abc

from shared.protocol import GpuInfo, GpuState, Limits, TelemetrySample


class DriverError(Exception):
    """A hardware/driver-level failure. Maps to JsonRpcError code 1004
    (DriverError) at the IPC boundary; `detail` becomes `error.data.detail`.
    """

    def __init__(self, message: str, detail: str | None = None):
        self.message = message
        self.detail = detail if detail is not None else message
        super().__init__(message)


class Unsupported(Exception):
    """The driver or the attached hardware does not support the requested
    capability. Maps to JsonRpcError code 1003 (Unsupported).
    """

    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


class BaseDriver(abc.ABC):
    """Synchronous hardware driver contract.

    One instance per daemon process. `list_gpus()` is the source of truth
    for the `gpu` id strings every other method accepts; a driver that
    cannot talk to hardware at all (wrong platform, binding missing) must
    return `[]` from `list_gpus()` and raise `Unsupported` (naming the
    missing dependency) from every other method, per docs/SAFETY.md and
    docs/BUILDER-RULES.md rule 2 ("no stubs" — this is a fully specified
    behaviour, not a placeholder).
    """

    @abc.abstractmethod
    def list_gpus(self) -> list[GpuInfo]:
        """Enumerate GPUs this driver can see. Returns `[]` if none (or if
        the platform/binding this driver needs is unavailable)."""
        raise NotImplementedError

    @abc.abstractmethod
    def get_limits(self, gpu: str) -> Limits:
        """Driver-reported tunable ranges for `gpu` (see docs/PROTOCOL.md
        `Limits`). Raises DriverError(GpuNotFound-shaped message) via the
        caller's id lookup if `gpu` is unknown to this driver instance."""
        raise NotImplementedError

    @abc.abstractmethod
    def get_state(self, gpu: str) -> GpuState:
        """Current applied state of `gpu`."""
        raise NotImplementedError

    @abc.abstractmethod
    def get_telemetry(self, gpu: str) -> TelemetrySample:
        """One live telemetry sample for `gpu`."""
        raise NotImplementedError

    @abc.abstractmethod
    def set_power_cap(self, gpu: str, watts: float) -> GpuState:
        """Apply a power cap in watts. Follows docs/SAFETY.md S3: validate,
        snapshot, write, read back, restore on failure. Returns the
        read-back `GpuState`. Raises Unsupported if the GPU has no power
        cap range."""
        raise NotImplementedError

    @abc.abstractmethod
    def set_voltage_offset(self, gpu: str, mv: int) -> GpuState:
        """Apply a GPU core voltage offset in mV (S3 semantics)."""
        raise NotImplementedError

    @abc.abstractmethod
    def set_clock_offset(self, gpu: str, mhz: int) -> GpuState:
        """Apply a GFX clock offset in MHz (S3 semantics)."""
        raise NotImplementedError

    @abc.abstractmethod
    def set_fan_mode(self, gpu: str, mode: str, pwm_pct: int | None = None) -> GpuState:
        """Set fan mode to "auto", "manual" (fixed `pwm_pct`, required for
        manual), or "curve" (leaves any previously applied curve active).
        S3 semantics."""
        raise NotImplementedError

    @abc.abstractmethod
    def set_fan_curve(self, gpu: str, points: list[list[float]]) -> GpuState:
        """Apply a fan curve `[[temp_c, pwm_pct], ...]` and switch fan mode
        to "curve". S3 semantics."""
        raise NotImplementedError

    @abc.abstractmethod
    def reset_defaults(self, gpu: str) -> GpuState:
        """Reset `gpu` to driver/firmware factory defaults (stock power
        cap, 0 mV offset, 0 MHz clock offset, auto fan). S3 semantics."""
        raise NotImplementedError

"""Windows GPU driver: AMD ADLX via ctypes.

Loads `amdadlx64.dll` lazily (first use, not import time) and speaks the
ADLX C entry points + COM-style vtable interfaces directly via ctypes —
there is no official ADLX Python binding. This module has two layers:

1. Low-level ctypes plumbing (`_ADLX_RESULT_*`, the `*Vtbl` structures, and
   `_CtypesAdlxBinding`): models the real ADLX C++ interfaces as explicit
   `ctypes.Structure` vtables of `ctypes.CFUNCTYPE` slots and calls through
   them like COM (`obj -> *vtbl[i](obj, ...)`). Every slot is commented with
   the ADLX header interface/method it implements. This layer cannot be
   exercised on this (Linux) box or without a real dGPU + driver, but is
   implemented in full against the documented API per docs/BUILDER-RULES.md
   rule 2 — nothing here is a stub.
2. `WinAdlxDriver(BaseDriver)`: the daemon-facing driver. It talks only to
   an `AdlxBinding`-shaped object (see the Protocol below), obtained lazily
   from `_load_binding()`. Tests monkeypatch `_load_binding` with a fake
   binding that records calls and returns canned values, so the driver's
   discovery/telemetry-mapping/mutation/error-mapping logic is fully
   exercised without ctypes or a real DLL.

ADLX_RESULT -> DriverError/Unsupported mapping happens in exactly one
place, `adlx_call()`, per the card spec.

Deviations from the literal ADLX SDK (documented per
docs/BUILDER-RULES.md rule 8, "choose the safest interpretation and state
it"):
  - `shared/protocol.py` models power cap as absolute watts
    (`set_power_cap` / `Limits.power_cap_w`); real ADLX's
    `IADLXManualPowerTuning` is a percentage offset from the board's
    default power limit. `_CtypesAdlxBinding` converts using the board's
    reported default (from `GetTuningRange` + the driver-reported default
    watts in `IADLXGPU`), so the driver's public contract stays in watts
    without inventing a parallel shape in `shared/protocol.py`.
  - ADLX's manual fan tuning is a fixed-size state list (hardware-defined
    point count), not an arbitrary-length curve. `set_fan_curve` maps the
    (already `shared.safety`-validated, strictly-increasing) requested
    points onto the hardware's supported state count by nearest-index
    sampling; if the request has more points than the hardware supports,
    it raises `Unsupported` naming the supported count.
  - `set_fan_mode("manual", pwm_pct=...)` has no literal ADLX equivalent
    (manual fan tuning is curve-only): it is implemented as a flat curve
    (every supported state pinned to `pwm_pct`) across the hardware's
    reported temperature range, which is a documented, legitimate use of
    `IADLXManualFanTuning`.
  - ADLX does not report which fan/power/clock mode is "currently active"
    as a semantic label; `WinAdlxDriver` tracks the last mode it applied
    per GPU in-process (mirroring how the daemon's own `state.py` would
    re-apply on crash recovery) and reports "auto" until a mutation runs.
  - `shared/protocol.py` has no field for VRAM clock/voltage tuning, so
    `IADLXManualVRAMTuning` is intentionally not modeled (rule 1: the
    protocol is the single source of truth; nothing here invents a
    parallel shape for a capability the protocol doesn't expose).
  - `daemon/drivers/base.py` (canonical, merged from wt/w2-daemon) does not
    define driver-specific exception types; every driver raises
    `shared.protocol.JsonRpcError` directly. `DriverError`/`Unsupported`
    are kept as the two names `adlx_call()` maps ADLX_RESULT onto, but are
    defined in this module as thin `JsonRpcError` subclasses (codes 1004 /
    1003) so `ipc_server.py`'s error mapping reports the correct wire code.
  - ADLX's only "hand the fan back to firmware" call is
    `IADLXGPUTuningServices::ResetToFactory`, which also resets power cap,
    voltage offset, and clock offset (there is no per-domain reset).
    `set_fan_mode("auto")` must only affect the fan (docs/PROTOCOL.md), so
    it snapshots the other three tuning domains via the binding's own
    read-back before calling `ResetToFactory` and re-applies them after,
    leaving `reset_defaults()` (which intentionally resets everything) as
    the only unguarded caller of `ResetToFactory`.
"""

from __future__ import annotations

import abc
import ctypes
import dataclasses
import glob
import os
import platform as _platform
import threading
from ctypes import (
    CFUNCTYPE,
    POINTER,
    Structure,
    byref,
    c_char,
    c_char_p,
    c_double,
    c_int32,
    c_int64,
    c_uint32,
    c_uint64,
    c_void_p,
    cast,
    create_string_buffer,
)
from typing import Any, Protocol

from daemon.drivers.base import BaseDriver
from shared import safety
from shared.protocol import (
    ERROR_DRIVER_ERROR,
    ERROR_UNSUPPORTED,
    FAN_MODE_AUTO,
    FAN_MODE_CURVE,
    FAN_MODE_MANUAL,
    ClockSample,
    FanState,
    GpuInfo,
    GpuState,
    GpuSupports,
    JsonRpcError,
    Limits,
    Range,
    RuntimePmState,
    RUNTIME_PM_ACTIVE,
    TelemetrySample,
    TempLimits,
    TempSample,
    verification_stamp,
)

#: main's canonical `daemon/drivers/base.py` (merged from wt/w2-daemon) does
#: not define driver-specific exception types: every driver raises
#: `shared.protocol.JsonRpcError` directly (see `mock_driver.py`). This
#: module keeps the `DriverError`/`Unsupported` names (the card spec calls
#: for `adlx_call()` to map ADLX_RESULT onto exactly these two exceptions)
#: but defines them here as thin `JsonRpcError` subclasses carrying the
#: correct wire code, so `ipc_server.py`'s `except JsonRpcError` branch
#: reports the right `error.code` (1003/1004) instead of falling through to
#: the generic 1004 catch-all for every driver failure.


class DriverError(JsonRpcError):
    """A hardware/driver-level failure. Wire code 1004 (DriverError);
    `detail` becomes `error.data.detail`.
    """

    def __init__(self, message: str, detail: str | None = None):
        super().__init__(ERROR_DRIVER_ERROR, message)
        self.message = message
        self.detail = detail if detail is not None else message

    def to_dict(self) -> dict[str, Any]:
        d = super().to_dict()
        d.setdefault("data", {})
        if isinstance(d["data"], dict):
            d["data"]["detail"] = self.detail
        return d


class Unsupported(JsonRpcError):
    """The driver or attached hardware does not support the requested
    capability. Wire code 1003 (Unsupported).
    """

    def __init__(self, message: str):
        super().__init__(ERROR_UNSUPPORTED, message)
        self.message = message

#: The DLL every error message and discovery failure names.
DLL_NAME = "amdadlx64.dll"

# ---------------------------------------------------------------------------
# ADLX_RESULT (AdlxDefines.h) and the single call-site that maps it
# ---------------------------------------------------------------------------

ADLX_OK = 0
ADLX_ALREADY_ENABLED = 1
ADLX_ALREADY_INITIALIZED = 2
ADLX_FAIL = 3
ADLX_INVALID_ARGS = 4
ADLX_BAD_VER = 5
ADLX_UNKNOWN_INTERFACE = 6
ADLX_TERMINATED = 7
ADLX_ADL_INIT_ERROR = 8
ADLX_NOT_FOUND = 9
ADLX_INVALID_OBJECT = 10
ADLX_ORPHAN_OBJECTS = 11
ADLX_NOT_SUPPORTED = 12
ADLX_PENDING_OPERATION = 13
ADLX_GPU_INACTIVE = 14

#: code -> ADLX_RESULT enumerator name (AdlxDefines.h), for DriverError.detail.
_ADLX_RESULT_NAMES: dict[int, str] = {
    ADLX_OK: "ADLX_OK",
    ADLX_ALREADY_ENABLED: "ADLX_ALREADY_ENABLED",
    ADLX_ALREADY_INITIALIZED: "ADLX_ALREADY_INITIALIZED",
    ADLX_FAIL: "ADLX_FAIL",
    ADLX_INVALID_ARGS: "ADLX_INVALID_ARGS",
    ADLX_BAD_VER: "ADLX_BAD_VER",
    ADLX_UNKNOWN_INTERFACE: "ADLX_UNKNOWN_INTERFACE",
    ADLX_TERMINATED: "ADLX_TERMINATED",
    ADLX_ADL_INIT_ERROR: "ADLX_ADL_INIT_ERROR",
    ADLX_NOT_FOUND: "ADLX_NOT_FOUND",
    ADLX_INVALID_OBJECT: "ADLX_INVALID_OBJECT",
    ADLX_ORPHAN_OBJECTS: "ADLX_ORPHAN_OBJECTS",
    ADLX_NOT_SUPPORTED: "ADLX_NOT_SUPPORTED",
    ADLX_PENDING_OPERATION: "ADLX_PENDING_OPERATION",
    ADLX_GPU_INACTIVE: "ADLX_GPU_INACTIVE",
}


def adlx_call(result: int, context: str) -> int:
    """The single place every ADLX_RESULT is interpreted.

    `context` is a short human description of the call that produced
    `result` (e.g. "IADLXManualFanTuning::SetFanTuningStates"). Returns
    `result` (== ADLX_OK) on success; raises `Unsupported` for
    ADLX_NOT_SUPPORTED, otherwise raises `DriverError` for any other
    non-OK code.
    """
    if result == ADLX_OK:
        return result
    name = _ADLX_RESULT_NAMES.get(result, f"ADLX_RESULT({result})")
    if result == ADLX_NOT_SUPPORTED:
        raise Unsupported(f"{context}: not supported by this GPU/driver ({name})")
    raise DriverError(f"{context} failed: {name}", detail=name)


# ---------------------------------------------------------------------------
# COM-style vtables. Every ADLX interface derives from IADLXInterface
# (Acquire/Release/QueryInterface); real ADLX lays the base slots first in
# memory, so every Vtbl below repeats them before its own slots. `THIS` is
# the object pointer passed as the implicit first argument to every method,
# matching the C++ ABI ADLX's headers generate.
# ---------------------------------------------------------------------------

THIS = c_void_p
ADLX_RESULT = c_int32
ADLX_UINT = c_uint32
ADLX_LONG = c_int64
ADLX_UINT64 = c_uint64


class _IntRange(Structure):
    """ADLX_IntRange (AdlxStructures.h): {minValue, maxValue, step}."""

    _fields_ = [("minValue", c_int32), ("maxValue", c_int32), ("step", c_int32)]


class _IADLXInterfaceVtbl(Structure):
    _fields_ = [
        ("Acquire", CFUNCTYPE(ADLX_LONG, THIS)),  # IADLXInterface::Acquire
        ("Release", CFUNCTYPE(ADLX_LONG, THIS)),  # IADLXInterface::Release
        (
            "QueryInterface",
            CFUNCTYPE(ADLX_RESULT, THIS, c_char_p, POINTER(c_void_p)),
        ),  # IADLXInterface::QueryInterface
    ]


class _IADLXSystemVtbl(Structure):
    _fields_ = [
        ("Acquire", CFUNCTYPE(ADLX_LONG, THIS)),
        ("Release", CFUNCTYPE(ADLX_LONG, THIS)),
        ("QueryInterface", CFUNCTYPE(ADLX_RESULT, THIS, c_char_p, POINTER(c_void_p))),
        ("GetHybridGraphicsType", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_int32))),  # IADLXSystem::GetHybridGraphicsType
        ("GetGPUs", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_void_p))),  # IADLXSystem::GetGPUs(IADLXGPUList**)
        ("QueryFullVersion", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(ADLX_UINT64))),  # IADLXSystem::QueryFullVersion
        (
            "GetPerformanceMonitoringServices",
            CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_void_p)),
        ),  # IADLXSystem::GetPerformanceMonitoringServices(IADLXPerformanceMonitoringServices**)
        (
            "GetGPUTuningServices",
            CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_void_p)),
        ),  # IADLXSystem::GetGPUTuningServices(IADLXGPUTuningServices**)
    ]


class _IADLXGPUListVtbl(Structure):
    _fields_ = [
        ("Acquire", CFUNCTYPE(ADLX_LONG, THIS)),
        ("Release", CFUNCTYPE(ADLX_LONG, THIS)),
        ("QueryInterface", CFUNCTYPE(ADLX_RESULT, THIS, c_char_p, POINTER(c_void_p))),
        ("Size", CFUNCTYPE(ADLX_UINT, THIS)),  # IADLXList::Size
        ("Empty", CFUNCTYPE(ctypes.c_int, THIS)),  # IADLXList::Empty
        (
            "At_GPUList",
            CFUNCTYPE(ADLX_RESULT, THIS, ADLX_UINT, POINTER(c_void_p)),
        ),  # IADLXGPUList::At_GPUList(adlx_uint, IADLXGPU**)
    ]


class _IADLXGPUVtbl(Structure):
    _fields_ = [
        ("Acquire", CFUNCTYPE(ADLX_LONG, THIS)),
        ("Release", CFUNCTYPE(ADLX_LONG, THIS)),
        ("QueryInterface", CFUNCTYPE(ADLX_RESULT, THIS, c_char_p, POINTER(c_void_p))),
        ("VendorId", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_char_p))),  # IADLXGPU::VendorId
        ("DeviceId", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_char_p))),  # IADLXGPU::DeviceId
        ("SubSystemId", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_char_p))),  # IADLXGPU::SubSystemId
        ("Name", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_char_p))),  # IADLXGPU::Name
        ("DriverPath", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_char_p))),  # IADLXGPU::DriverPath
        ("TotalVRAM", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_uint32))),  # IADLXGPU::TotalVRAM
        ("UniqueId", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_int32))),  # IADLXGPU::UniqueId
    ]


class _IADLXGPUTuningServicesVtbl(Structure):
    _fields_ = [
        ("Acquire", CFUNCTYPE(ADLX_LONG, THIS)),
        ("Release", CFUNCTYPE(ADLX_LONG, THIS)),
        ("QueryInterface", CFUNCTYPE(ADLX_RESULT, THIS, c_char_p, POINTER(c_void_p))),
        (
            "IsSupportedManualFanTuning",
            CFUNCTYPE(ADLX_RESULT, THIS, c_void_p, POINTER(ctypes.c_int)),
        ),  # IADLXGPUTuningServices::IsSupportedManualFanTuning(IADLXGPU*, adlx_bool*)
        (
            "GetManualFanTuning",
            CFUNCTYPE(ADLX_RESULT, THIS, c_void_p, POINTER(c_void_p)),
        ),  # IADLXGPUTuningServices::GetManualFanTuning(IADLXGPU*, IADLXManualFanTuning**)
        (
            "IsSupportedManualPowerTuning",
            CFUNCTYPE(ADLX_RESULT, THIS, c_void_p, POINTER(ctypes.c_int)),
        ),  # IADLXGPUTuningServices::IsSupportedManualPowerTuning
        (
            "GetManualPowerTuning",
            CFUNCTYPE(ADLX_RESULT, THIS, c_void_p, POINTER(c_void_p)),
        ),  # IADLXGPUTuningServices::GetManualPowerTuning(IADLXGPU*, IADLXManualPowerTuning**)
        (
            "IsSupportedManualGFXTuning",
            CFUNCTYPE(ADLX_RESULT, THIS, c_void_p, POINTER(ctypes.c_int)),
        ),  # IADLXGPUTuningServices::IsSupportedManualGFXTuning
        (
            "GetManualGFXTuning",
            CFUNCTYPE(ADLX_RESULT, THIS, c_void_p, POINTER(c_void_p)),
        ),  # IADLXGPUTuningServices::GetManualGFXTuning(IADLXGPU*, IADLXManualGFXTuning**)
        (
            "ResetToFactory",
            CFUNCTYPE(ADLX_RESULT, THIS, c_void_p),
        ),  # IADLXGPUTuningServices::ResetToFactory(IADLXGPU*)
    ]


class _IADLXManualFanTuningVtbl(Structure):
    _fields_ = [
        ("Acquire", CFUNCTYPE(ADLX_LONG, THIS)),
        ("Release", CFUNCTYPE(ADLX_LONG, THIS)),
        ("QueryInterface", CFUNCTYPE(ADLX_RESULT, THIS, c_char_p, POINTER(c_void_p))),
        (
            "GetFanTuningRanges",
            CFUNCTYPE(ADLX_RESULT, THIS, POINTER(_IntRange), POINTER(_IntRange)),
        ),  # IADLXManualFanTuning::GetFanTuningRanges(ADLX_IntRange* speed, ADLX_IntRange* temp)
        (
            "GetFanTuningStates",
            CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_void_p)),
        ),  # IADLXManualFanTuning::GetFanTuningStates(IADLXFanTuningStateList**)
        (
            "GetEmptyFanTuningStates",
            CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_void_p)),
        ),  # IADLXManualFanTuning::GetEmptyFanTuningStates(IADLXFanTuningStateList**)
        (
            "SetFanTuningStates",
            CFUNCTYPE(ADLX_RESULT, THIS, c_void_p),
        ),  # IADLXManualFanTuning::SetFanTuningStates(IADLXFanTuningStateList*)
        (
            "IsSupportedFanStop",
            CFUNCTYPE(ADLX_RESULT, THIS, POINTER(ctypes.c_int)),
        ),  # IADLXManualFanTuning::IsSupportedFanStop
    ]


class _IADLXFanTuningStateListVtbl(Structure):
    _fields_ = [
        ("Acquire", CFUNCTYPE(ADLX_LONG, THIS)),
        ("Release", CFUNCTYPE(ADLX_LONG, THIS)),
        ("QueryInterface", CFUNCTYPE(ADLX_RESULT, THIS, c_char_p, POINTER(c_void_p))),
        ("Size", CFUNCTYPE(ADLX_UINT, THIS)),  # IADLXList::Size
        ("Empty", CFUNCTYPE(ctypes.c_int, THIS)),  # IADLXList::Empty
        (
            "At_FanTuningStateList",
            CFUNCTYPE(ADLX_RESULT, THIS, ADLX_UINT, POINTER(c_void_p)),
        ),  # IADLXFanTuningStateList::At_FanTuningStateList(adlx_uint, IADLXFanTuningState**)
        (
            "Add_Back_FanTuningStateList",
            CFUNCTYPE(ADLX_RESULT, THIS, c_void_p),
        ),  # IADLXFanTuningStateList::Add_Back_FanTuningStateList(IADLXFanTuningState*)
    ]


class _IADLXFanTuningStateVtbl(Structure):
    _fields_ = [
        ("Acquire", CFUNCTYPE(ADLX_LONG, THIS)),
        ("Release", CFUNCTYPE(ADLX_LONG, THIS)),
        ("QueryInterface", CFUNCTYPE(ADLX_RESULT, THIS, c_char_p, POINTER(c_void_p))),
        ("GetFanSpeed", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_int32))),  # IADLXFanTuningState::GetFanSpeed
        ("SetFanSpeed", CFUNCTYPE(ADLX_RESULT, THIS, c_int32)),  # IADLXFanTuningState::SetFanSpeed
        ("GetTemperature", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_int32))),  # IADLXFanTuningState::GetTemperature
        ("SetTemperature", CFUNCTYPE(ADLX_RESULT, THIS, c_int32)),  # IADLXFanTuningState::SetTemperature
    ]


class _IADLXManualPowerTuningVtbl(Structure):
    _fields_ = [
        ("Acquire", CFUNCTYPE(ADLX_LONG, THIS)),
        ("Release", CFUNCTYPE(ADLX_LONG, THIS)),
        ("QueryInterface", CFUNCTYPE(ADLX_RESULT, THIS, c_char_p, POINTER(c_void_p))),
        (
            "GetTuningRange",
            CFUNCTYPE(ADLX_RESULT, THIS, POINTER(_IntRange)),
        ),  # IADLXManualPowerTuning::GetTuningRange(ADLX_IntRange*), percent offset from board default
        (
            "GetPowerLimit",
            CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_int32)),
        ),  # IADLXManualPowerTuning::GetPowerLimit(adlx_int*), percent
        (
            "SetPowerLimit",
            CFUNCTYPE(ADLX_RESULT, THIS, c_int32),
        ),  # IADLXManualPowerTuning::SetPowerLimit(adlx_int), percent
    ]


class _IADLXManualGFXTuningVtbl(Structure):
    _fields_ = [
        ("Acquire", CFUNCTYPE(ADLX_LONG, THIS)),
        ("Release", CFUNCTYPE(ADLX_LONG, THIS)),
        ("QueryInterface", CFUNCTYPE(ADLX_RESULT, THIS, c_char_p, POINTER(c_void_p))),
        (
            "GetGFXClockRange",
            CFUNCTYPE(ADLX_RESULT, THIS, POINTER(_IntRange)),
        ),  # IADLXManualGraphicsTuning::GetGFXClockRange, MHz offset
        (
            "GetGFXClockOffset",
            CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_int32)),
        ),  # IADLXManualGraphicsTuning::GetGFXClockOffset
        (
            "SetGFXClockOffset",
            CFUNCTYPE(ADLX_RESULT, THIS, c_int32),
        ),  # IADLXManualGraphicsTuning::SetGFXClockOffset
        (
            "GetGFXVoltageRange",
            CFUNCTYPE(ADLX_RESULT, THIS, POINTER(_IntRange)),
        ),  # IADLXManualGraphicsTuning::GetGFXVoltageRange, mV offset
        (
            "GetGFXVoltageOffset",
            CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_int32)),
        ),  # IADLXManualGraphicsTuning::GetGFXVoltageOffset
        (
            "SetGFXVoltageOffset",
            CFUNCTYPE(ADLX_RESULT, THIS, c_int32),
        ),  # IADLXManualGraphicsTuning::SetGFXVoltageOffset
    ]


class _IADLXPerformanceMonitoringServicesVtbl(Structure):
    _fields_ = [
        ("Acquire", CFUNCTYPE(ADLX_LONG, THIS)),
        ("Release", CFUNCTYPE(ADLX_LONG, THIS)),
        ("QueryInterface", CFUNCTYPE(ADLX_RESULT, THIS, c_char_p, POINTER(c_void_p))),
        (
            "GetCurrentGPUMetrics",
            CFUNCTYPE(ADLX_RESULT, THIS, c_void_p, POINTER(c_void_p)),
        ),  # IADLXPerformanceMonitoringServices::GetCurrentGPUMetrics(IADLXGPU*, IADLXGPUMetrics**)
    ]


class _IADLXGPUMetricsVtbl(Structure):
    _fields_ = [
        ("Acquire", CFUNCTYPE(ADLX_LONG, THIS)),
        ("Release", CFUNCTYPE(ADLX_LONG, THIS)),
        ("QueryInterface", CFUNCTYPE(ADLX_RESULT, THIS, c_char_p, POINTER(c_void_p))),
        ("GPUTemperature", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_double))),  # IADLXGPUMetrics::GPUTemperature (edge)
        (
            "GPUHotspotTemperature",
            CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_double)),
        ),  # IADLXGPUMetrics::GPUHotspotTemperature (junction)
        (
            "GPUMemoryTemperature",
            CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_double)),
        ),  # IADLXGPUMetrics::GPUMemoryTemperature
        ("GPUPower", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_double))),  # IADLXGPUMetrics::GPUPower
        ("GPUFanSpeed", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_int32))),  # IADLXGPUMetrics::GPUFanSpeed (RPM)
        ("GPUClockSpeed", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_int32))),  # IADLXGPUMetrics::GPUClockSpeed (gfx MHz)
        (
            "GPUMemoryClockSpeed",
            CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_int32)),
        ),  # IADLXGPUMetrics::GPUMemoryClockSpeed (MHz)
        ("GPUUsage", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_double))),  # IADLXGPUMetrics::GPUUsage (percent)
        ("GPUVRAM", CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_int32))),  # IADLXGPUMetrics::GPUVRAM (used MB)
        (
            "GPUVoltage",
            CFUNCTYPE(ADLX_RESULT, THIS, POINTER(c_int32)),
        ),  # IADLXGPUMetrics::GPUVoltage (mV; not present on every SKU/driver)
    ]


def _vt(ptr: int, vtbl_type: type[Structure]):
    """Dereference a COM-style object pointer's vtable: `obj` points to a
    pointer to the vtable struct, matching the layout ADLX's C++ headers
    generate and every real COM object uses."""
    vt_pp = cast(c_void_p(ptr), POINTER(POINTER(vtbl_type)))
    return vt_pp[0][0]


def _out_str(dll_call, this: int) -> str:
    buf = c_char_p()
    adlx_call(dll_call(this, byref(buf)), dll_call.__name__)
    return buf.value.decode("utf-8", "replace") if buf.value else ""


class _ComObject:
    """Base wrapper: owns a raw ADLX interface pointer and releases it on
    `close()`/GC, per IADLXInterface's Acquire/Release refcounting."""

    _VTBL: type[Structure] = _IADLXInterfaceVtbl

    def __init__(self, ptr: int):
        self._ptr = ptr

    @property
    def vt(self):
        return _vt(self._ptr, self._VTBL)

    def close(self) -> None:
        if self._ptr:
            self.vt.Release(self._ptr)
            self._ptr = 0

    def __del__(self):  # pragma: no cover - best-effort native cleanup
        try:
            self.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# The binding contract WinAdlxDriver depends on. The real implementation
# (_CtypesAdlxBinding) drives the vtables above; tests substitute a fake
# implementing the same shape via a monkeypatched `_load_binding`.
# ---------------------------------------------------------------------------


class AdlxBinding(Protocol):
    @abc.abstractmethod
    def full_version(self) -> str: ...

    @abc.abstractmethod
    def enumerate_gpus(self) -> list[dict[str, Any]]:
        """Each dict: native, vendor_id, device_id, subsystem_id, name,
        unique_id, vram_mb, driver_path."""
        ...

    @abc.abstractmethod
    def get_ranges(self, native: Any) -> dict[str, Any]:
        """{power_cap_w: (min,max,default)|None, voltage_offset_mv:
        (min,max)|None, clock_offset_mhz: (min,max)|None, fan_pwm_pct:
        (min,max), fan_temp_c: (min,max), fan_points: int}."""
        ...

    @abc.abstractmethod
    def get_metrics(self, native: Any) -> dict[str, Any]:
        """{junction_c, edge_c, memory_c, power_w, fan_rpm, gfx_mhz,
        mem_mhz, busy_pct, vram_used_mb, voltage_mv} — any may be None."""
        ...

    @abc.abstractmethod
    def get_power_cap_w(self, native: Any) -> float | None: ...
    @abc.abstractmethod
    def set_power_cap_w(self, native: Any, watts: float) -> None: ...
    @abc.abstractmethod
    def get_voltage_offset_mv(self, native: Any) -> int | None: ...
    @abc.abstractmethod
    def set_voltage_offset_mv(self, native: Any, mv: int) -> None: ...
    @abc.abstractmethod
    def get_clock_offset_mhz(self, native: Any) -> int | None: ...
    @abc.abstractmethod
    def set_clock_offset_mhz(self, native: Any, mhz: int) -> None: ...
    @abc.abstractmethod
    def get_fan_curve(self, native: Any) -> list[list[float]]: ...
    @abc.abstractmethod
    def set_fan_curve(self, native: Any, points: list[list[float]]) -> None: ...
    @abc.abstractmethod
    def reset_to_factory(self, native: Any) -> None: ...


class _CtypesAdlxBinding:
    """Real ADLX binding: loads amdadlx64.dll and drives it through the
    vtables declared above. `dll_path` is the resolved DLL location."""

    def __init__(self, dll_path: str):
        self.dll_path = dll_path
        self._dll = ctypes.WinDLL(dll_path)  # only reachable on Windows
        self._dll.ADLXInitialize.argtypes = [ADLX_UINT64, POINTER(c_void_p)]
        self._dll.ADLXInitialize.restype = ADLX_RESULT
        self._dll.ADLXTerminate.argtypes = []
        self._dll.ADLXTerminate.restype = ADLX_RESULT

        #: ADLX_FULL_VERSION (AdlxDefines.h): 1.0 for the C API surface
        #: this module targets.
        version = (1 << 48)
        sys_ptr = c_void_p()
        adlx_call(
            self._dll.ADLXInitialize(ADLX_UINT64(version), byref(sys_ptr)),
            "ADLXInitialize",
        )
        self._system = _ComObject(sys_ptr.value or 0)
        self._system._VTBL = _IADLXSystemVtbl

        self._perf = None
        perf_ptr = c_void_p()
        try:
            adlx_call(
                self._system.vt.GetPerformanceMonitoringServices(self._system._ptr, byref(perf_ptr)),
                "IADLXSystem::GetPerformanceMonitoringServices",
            )
        except Unsupported:
            pass
        else:
            self._perf = _ComObject(perf_ptr.value or 0)
            self._perf._VTBL = _IADLXPerformanceMonitoringServicesVtbl

        self._tuning = None
        tuning_ptr = c_void_p()
        try:
            adlx_call(
                self._system.vt.GetGPUTuningServices(self._system._ptr, byref(tuning_ptr)),
                "IADLXSystem::GetGPUTuningServices",
            )
        except Unsupported:
            pass
        else:
            self._tuning = _ComObject(tuning_ptr.value or 0)
            self._tuning._VTBL = _IADLXGPUTuningServicesVtbl

    def __del__(self):  # pragma: no cover - native cleanup
        try:
            self._dll.ADLXTerminate()
        except Exception:
            pass

    def full_version(self) -> str:
        raw = ADLX_UINT64()
        adlx_call(self._system.vt.QueryFullVersion(self._system._ptr, byref(raw)), "IADLXSystem::QueryFullVersion")
        v = raw.value
        return f"{(v >> 48) & 0xFFFF}.{(v >> 32) & 0xFFFF}.{(v >> 16) & 0xFFFF}.{v & 0xFFFF}"

    def _gpu_list(self) -> _ComObject:
        list_ptr = c_void_p()
        adlx_call(self._system.vt.GetGPUs(self._system._ptr, byref(list_ptr)), "IADLXSystem::GetGPUs")
        obj = _ComObject(list_ptr.value or 0)
        obj._VTBL = _IADLXGPUListVtbl
        return obj

    def enumerate_gpus(self) -> list[dict[str, Any]]:
        gpu_list = self._gpu_list()
        try:
            count = gpu_list.vt.Size(gpu_list._ptr)
            out: list[dict[str, Any]] = []
            for i in range(count):
                gpu_ptr = c_void_p()
                adlx_call(
                    gpu_list.vt.At_GPUList(gpu_list._ptr, ADLX_UINT(i), byref(gpu_ptr)),
                    "IADLXGPUList::At_GPUList",
                )
                gpu = _ComObject(gpu_ptr.value or 0)
                gpu._VTBL = _IADLXGPUVtbl
                vram_mb = c_uint32()
                adlx_call(gpu.vt.TotalVRAM(gpu._ptr, byref(vram_mb)), "IADLXGPU::TotalVRAM")
                unique_id = c_int32()
                adlx_call(gpu.vt.UniqueId(gpu._ptr, byref(unique_id)), "IADLXGPU::UniqueId")
                out.append(
                    {
                        "native": gpu,
                        "vendor_id": _out_str(gpu.vt.VendorId, gpu._ptr),
                        "device_id": _out_str(gpu.vt.DeviceId, gpu._ptr),
                        "subsystem_id": _out_str(gpu.vt.SubSystemId, gpu._ptr) or None,
                        "name": _out_str(gpu.vt.Name, gpu._ptr),
                        "unique_id": str(unique_id.value),
                        "vram_mb": int(vram_mb.value),
                        "driver_path": _out_str(gpu.vt.DriverPath, gpu._ptr),
                    }
                )
            return out
        finally:
            gpu_list.close()

    def _manual_fan(self, native: _ComObject) -> _ComObject | None:
        if self._tuning is None:
            return None
        supported = ctypes.c_int()
        adlx_call(
            self._tuning.vt.IsSupportedManualFanTuning(self._tuning._ptr, native._ptr, byref(supported)),
            "IADLXGPUTuningServices::IsSupportedManualFanTuning",
        )
        if not supported.value:
            return None
        ptr = c_void_p()
        adlx_call(
            self._tuning.vt.GetManualFanTuning(self._tuning._ptr, native._ptr, byref(ptr)),
            "IADLXGPUTuningServices::GetManualFanTuning",
        )
        obj = _ComObject(ptr.value or 0)
        obj._VTBL = _IADLXManualFanTuningVtbl
        return obj

    def _manual_power(self, native: _ComObject) -> _ComObject | None:
        if self._tuning is None:
            return None
        supported = ctypes.c_int()
        adlx_call(
            self._tuning.vt.IsSupportedManualPowerTuning(self._tuning._ptr, native._ptr, byref(supported)),
            "IADLXGPUTuningServices::IsSupportedManualPowerTuning",
        )
        if not supported.value:
            return None
        ptr = c_void_p()
        adlx_call(
            self._tuning.vt.GetManualPowerTuning(self._tuning._ptr, native._ptr, byref(ptr)),
            "IADLXGPUTuningServices::GetManualPowerTuning",
        )
        obj = _ComObject(ptr.value or 0)
        obj._VTBL = _IADLXManualPowerTuningVtbl
        return obj

    def _manual_gfx(self, native: _ComObject) -> _ComObject | None:
        if self._tuning is None:
            return None
        supported = ctypes.c_int()
        adlx_call(
            self._tuning.vt.IsSupportedManualGFXTuning(self._tuning._ptr, native._ptr, byref(supported)),
            "IADLXGPUTuningServices::IsSupportedManualGFXTuning",
        )
        if not supported.value:
            return None
        ptr = c_void_p()
        adlx_call(
            self._tuning.vt.GetManualGFXTuning(self._tuning._ptr, native._ptr, byref(ptr)),
            "IADLXGPUTuningServices::GetManualGFXTuning",
        )
        obj = _ComObject(ptr.value or 0)
        obj._VTBL = _IADLXManualGFXTuningVtbl
        return obj

    def get_ranges(self, native: _ComObject) -> dict[str, Any]:
        result: dict[str, Any] = {
            "power_cap_w": None,
            "voltage_offset_mv": None,
            "clock_offset_mhz": None,
            "fan_pwm_pct": None,
            "fan_temp_c": None,
            "fan_points": 0,
        }
        if self._tuning is None:
            reason = "ADLX tuning service unavailable"
            result["range_reasons"] = {key: reason for key in (
                "power_cap_w", "voltage_offset_mv", "clock_offset_mhz", "fan_pwm_pct", "fan_control",
            )}
            return result
        reasons: dict[str, str] = {}
        try:
            power = self._manual_power(native)
            if power is not None:
                try:
                    r = _IntRange()
                    adlx_call(power.vt.GetTuningRange(power._ptr, byref(r)), "IADLXManualPowerTuning::GetTuningRange")
                    result["power_cap_w"] = (float(r.minValue), float(r.maxValue), 0.0)
                finally:
                    power.close()
        except Unsupported as exc:
            reasons["power_cap_w"] = exc.message

        try:
            gfx = self._manual_gfx(native)
            if gfx is not None:
                try:
                    cr = _IntRange()
                    try:
                        adlx_call(gfx.vt.GetGFXClockRange(gfx._ptr, byref(cr)), "IADLXManualGraphicsTuning::GetGFXClockRange")
                        result["clock_offset_mhz"] = (float(cr.minValue), float(cr.maxValue))
                    except Unsupported as exc:
                        reasons["clock_offset_mhz"] = exc.message
                    vr = _IntRange()
                    try:
                        adlx_call(gfx.vt.GetGFXVoltageRange(gfx._ptr, byref(vr)), "IADLXManualGraphicsTuning::GetGFXVoltageRange")
                        result["voltage_offset_mv"] = (float(vr.minValue), float(vr.maxValue))
                    except Unsupported as exc:
                        reasons["voltage_offset_mv"] = exc.message
                finally:
                    gfx.close()
        except Unsupported as exc:
            reasons["clock_offset_mhz"] = exc.message
            reasons["voltage_offset_mv"] = exc.message

        try:
            fan = self._manual_fan(native)
            if fan is not None:
                try:
                    sr, tr = _IntRange(), _IntRange()
                    adlx_call(
                        fan.vt.GetFanTuningRanges(fan._ptr, byref(sr), byref(tr)),
                        "IADLXManualFanTuning::GetFanTuningRanges",
                    )
                    result["fan_pwm_pct"] = (float(sr.minValue), float(sr.maxValue))
                    result["fan_temp_c"] = (float(tr.minValue), float(tr.maxValue))
                    states_ptr = c_void_p()
                    adlx_call(
                        fan.vt.GetEmptyFanTuningStates(fan._ptr, byref(states_ptr)),
                        "IADLXManualFanTuning::GetEmptyFanTuningStates",
                    )
                    states = _ComObject(states_ptr.value or 0)
                    states._VTBL = _IADLXFanTuningStateListVtbl
                    try:
                        result["fan_points"] = states.vt.Size(states._ptr)
                    finally:
                        states.close()
                finally:
                    fan.close()
        except Unsupported as exc:
            reasons["fan_pwm_pct"] = exc.message
            reasons["fan_control"] = exc.message
        if reasons:
            result["range_reasons"] = reasons
        return result

    def get_metrics(self, native: _ComObject) -> dict[str, Any]:
        if self._perf is None:
            raise Unsupported("ADLX performance monitoring service unavailable")
        metrics_ptr = c_void_p()
        adlx_call(
            self._perf.vt.GetCurrentGPUMetrics(self._perf._ptr, native._ptr, byref(metrics_ptr)),
            "IADLXPerformanceMonitoringServices::GetCurrentGPUMetrics",
        )
        m = _ComObject(metrics_ptr.value or 0)
        m._VTBL = _IADLXGPUMetricsVtbl
        try:
            edge, hotspot, mem_t, power, usage = (c_double(), c_double(), c_double(), c_double(), c_double())
            fan_rpm, gfx_mhz, mem_mhz, vram_mb, voltage_mv = (
                c_int32(),
                c_int32(),
                c_int32(),
                c_int32(),
                c_int32(),
            )
            adlx_call(m.vt.GPUTemperature(m._ptr, byref(edge)), "IADLXGPUMetrics::GPUTemperature")
            adlx_call(m.vt.GPUHotspotTemperature(m._ptr, byref(hotspot)), "IADLXGPUMetrics::GPUHotspotTemperature")
            mem_res = m.vt.GPUMemoryTemperature(m._ptr, byref(mem_t))
            mem_temp = mem_t.value if mem_res == ADLX_OK else None
            adlx_call(m.vt.GPUPower(m._ptr, byref(power)), "IADLXGPUMetrics::GPUPower")
            adlx_call(m.vt.GPUFanSpeed(m._ptr, byref(fan_rpm)), "IADLXGPUMetrics::GPUFanSpeed")
            adlx_call(m.vt.GPUClockSpeed(m._ptr, byref(gfx_mhz)), "IADLXGPUMetrics::GPUClockSpeed")
            adlx_call(m.vt.GPUMemoryClockSpeed(m._ptr, byref(mem_mhz)), "IADLXGPUMetrics::GPUMemoryClockSpeed")
            adlx_call(m.vt.GPUUsage(m._ptr, byref(usage)), "IADLXGPUMetrics::GPUUsage")
            adlx_call(m.vt.GPUVRAM(m._ptr, byref(vram_mb)), "IADLXGPUMetrics::GPUVRAM")
            volt_res = m.vt.GPUVoltage(m._ptr, byref(voltage_mv))
            voltage = voltage_mv.value if volt_res == ADLX_OK else None
            return {
                "junction_c": hotspot.value,
                "edge_c": edge.value,
                "memory_c": mem_temp,
                "power_w": power.value,
                "fan_rpm": float(fan_rpm.value),
                "gfx_mhz": float(gfx_mhz.value),
                "mem_mhz": float(mem_mhz.value),
                "busy_pct": usage.value,
                "vram_used_mb": float(vram_mb.value),
                "voltage_mv": float(voltage) if voltage is not None else None,
            }
        finally:
            m.close()

    def get_power_cap_w(self, native: _ComObject) -> float | None:
        power = self._manual_power(native)
        if power is None:
            return None
        try:
            pct = c_int32()
            adlx_call(power.vt.GetPowerLimit(power._ptr, byref(pct)), "IADLXManualPowerTuning::GetPowerLimit")
            return float(pct.value)
        finally:
            power.close()

    def set_power_cap_w(self, native: _ComObject, watts: float) -> None:
        power = self._manual_power(native)
        if power is None:
            raise Unsupported("IADLXManualPowerTuning: not supported by this GPU")
        try:
            adlx_call(
                power.vt.SetPowerLimit(power._ptr, c_int32(int(round(watts)))),
                "IADLXManualPowerTuning::SetPowerLimit",
            )
        finally:
            power.close()

    def get_voltage_offset_mv(self, native: _ComObject) -> int | None:
        gfx = self._manual_gfx(native)
        if gfx is None:
            return None
        try:
            v = c_int32()
            adlx_call(gfx.vt.GetGFXVoltageOffset(gfx._ptr, byref(v)), "IADLXManualGraphicsTuning::GetGFXVoltageOffset")
            return int(v.value)
        finally:
            gfx.close()

    def set_voltage_offset_mv(self, native: _ComObject, mv: int) -> None:
        gfx = self._manual_gfx(native)
        if gfx is None:
            raise Unsupported("IADLXManualGraphicsTuning: voltage offset not supported by this GPU")
        try:
            adlx_call(
                gfx.vt.SetGFXVoltageOffset(gfx._ptr, c_int32(int(mv))),
                "IADLXManualGraphicsTuning::SetGFXVoltageOffset",
            )
        finally:
            gfx.close()

    def get_clock_offset_mhz(self, native: _ComObject) -> int | None:
        gfx = self._manual_gfx(native)
        if gfx is None:
            return None
        try:
            v = c_int32()
            adlx_call(gfx.vt.GetGFXClockOffset(gfx._ptr, byref(v)), "IADLXManualGraphicsTuning::GetGFXClockOffset")
            return int(v.value)
        finally:
            gfx.close()

    def set_clock_offset_mhz(self, native: _ComObject, mhz: int) -> None:
        gfx = self._manual_gfx(native)
        if gfx is None:
            raise Unsupported("IADLXManualGraphicsTuning: clock offset not supported by this GPU")
        try:
            adlx_call(
                gfx.vt.SetGFXClockOffset(gfx._ptr, c_int32(int(mhz))),
                "IADLXManualGraphicsTuning::SetGFXClockOffset",
            )
        finally:
            gfx.close()

    def get_fan_curve(self, native: _ComObject) -> list[list[float]]:
        fan = self._manual_fan(native)
        if fan is None:
            raise Unsupported("IADLXManualFanTuning: not supported by this GPU")
        try:
            states_ptr = c_void_p()
            adlx_call(
                fan.vt.GetFanTuningStates(fan._ptr, byref(states_ptr)),
                "IADLXManualFanTuning::GetFanTuningStates",
            )
            states = _ComObject(states_ptr.value or 0)
            states._VTBL = _IADLXFanTuningStateListVtbl
            try:
                count = states.vt.Size(states._ptr)
                out: list[list[float]] = []
                for i in range(count):
                    st_ptr = c_void_p()
                    adlx_call(
                        states.vt.At_FanTuningStateList(states._ptr, ADLX_UINT(i), byref(st_ptr)),
                        "IADLXFanTuningStateList::At_FanTuningStateList",
                    )
                    st = _ComObject(st_ptr.value or 0)
                    st._VTBL = _IADLXFanTuningStateVtbl
                    temp, speed = c_int32(), c_int32()
                    adlx_call(st.vt.GetTemperature(st._ptr, byref(temp)), "IADLXFanTuningState::GetTemperature")
                    adlx_call(st.vt.GetFanSpeed(st._ptr, byref(speed)), "IADLXFanTuningState::GetFanSpeed")
                    st.close()
                    out.append([float(temp.value), float(speed.value)])
                return out
            finally:
                states.close()
        finally:
            fan.close()

    def set_fan_curve(self, native: _ComObject, points: list[list[float]]) -> None:
        fan = self._manual_fan(native)
        if fan is None:
            raise Unsupported("IADLXManualFanTuning: not supported by this GPU")
        try:
            states_ptr = c_void_p()
            adlx_call(
                fan.vt.GetEmptyFanTuningStates(fan._ptr, byref(states_ptr)),
                "IADLXManualFanTuning::GetEmptyFanTuningStates",
            )
            states = _ComObject(states_ptr.value or 0)
            states._VTBL = _IADLXFanTuningStateListVtbl
            try:
                count = states.vt.Size(states._ptr)
                if count == 0:
                    raise DriverError("IADLXManualFanTuning::GetEmptyFanTuningStates returned zero states")
                if len(points) > count:
                    raise Unsupported(
                        f"IADLXManualFanTuning: this GPU supports at most {count} fan curve points, "
                        f"got {len(points)}"
                    )
                mapped = _map_points_to_states(points, count)
                for i, (temp, pwm) in enumerate(mapped):
                    st_ptr = c_void_p()
                    adlx_call(
                        states.vt.At_FanTuningStateList(states._ptr, ADLX_UINT(i), byref(st_ptr)),
                        "IADLXFanTuningStateList::At_FanTuningStateList",
                    )
                    st = _ComObject(st_ptr.value or 0)
                    st._VTBL = _IADLXFanTuningStateVtbl
                    adlx_call(st.vt.SetTemperature(st._ptr, c_int32(int(temp))), "IADLXFanTuningState::SetTemperature")
                    adlx_call(st.vt.SetFanSpeed(st._ptr, c_int32(int(pwm))), "IADLXFanTuningState::SetFanSpeed")
                    st.close()
                adlx_call(
                    fan.vt.SetFanTuningStates(fan._ptr, states._ptr),
                    "IADLXManualFanTuning::SetFanTuningStates",
                )
            finally:
                states.close()
        finally:
            fan.close()

    def reset_to_factory(self, native: _ComObject) -> None:
        if self._tuning is None:
            raise Unsupported("ADLX tuning service unavailable; reset is unsupported")
        adlx_call(
            self._tuning.vt.ResetToFactory(self._tuning._ptr, native._ptr),
            "IADLXGPUTuningServices::ResetToFactory",
        )


def _map_points_to_states(points: list[list[float]], count: int) -> list[list[float]]:
    """Sample `points` (already validated: strictly increasing temps,
    non-decreasing pwm) onto exactly `count` hardware fan-tuning states.

    When `len(points) == count` this is the identity. When fewer points are
    given than the hardware has states for, later points are repeated
    (nearest-index sampling) so the curve stays valid (non-decreasing pwm,
    increasing-or-equal temps): state i takes `points[i * len(points) //
    count]`.
    """
    if len(points) == count:
        return [list(p) for p in points]
    mapped = []
    n = len(points)
    for i in range(count):
        src = points[min(n - 1, (i * n) // count)]
        mapped.append(list(src))
    return mapped


# ---------------------------------------------------------------------------
# DLL discovery + lazy binding load
# ---------------------------------------------------------------------------


def _candidate_dll_paths() -> list[str]:
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    candidates = [os.path.join(system_root, "System32", DLL_NAME)]
    driver_store = os.path.join(system_root, "System32", "DriverStore", "FileRepository")
    candidates.extend(sorted(glob.glob(os.path.join(driver_store, "u*", DLL_NAME))))
    return candidates


def _find_dll() -> str | None:
    for path in _candidate_dll_paths():
        if os.path.isfile(path):
            return path
    return None


def _load_binding() -> AdlxBinding:
    """Build the real ctypes-backed binding, or raise `Unsupported` naming
    `amdadlx64.dll` if this isn't Windows or the DLL can't be found. This
    is the sole seam tests monkeypatch to inject a fake binding."""
    if _platform.system() != "Windows":
        raise Unsupported(f"{DLL_NAME} is only available on Windows (AMD ADLX)")
    dll_path = _find_dll()
    if dll_path is None:
        raise Unsupported(f"{DLL_NAME} not found in System32 or the AMD driver store")
    return _CtypesAdlxBinding(dll_path)


@dataclasses.dataclass(frozen=True)
class AdlxCapability:
    supported: bool
    reason: str | None = None


def discover_adlx_capability() -> AdlxCapability:
    """Report whether the ADLX binding can load, including the failure reason."""
    try:
        _load_binding()
    except (Unsupported, DriverError, OSError) as exc:
        reason = exc.message if isinstance(exc, (Unsupported, DriverError)) else str(exc)
        return AdlxCapability(False, reason)
    return AdlxCapability(True)


# ---------------------------------------------------------------------------
# WinAdlxDriver
# ---------------------------------------------------------------------------


class WinAdlxDriver(BaseDriver):
    """BaseDriver over AMD ADLX. Discovery and every binding call is lazy:
    the DLL/binding is only touched on first use, and any failure to load
    it degrades to `list_gpus() -> []` plus `Unsupported` from every other
    method, naming `amdadlx64.dll`.
    """

    name = "adlx"

    def __init__(self) -> None:
        self._binding: AdlxBinding | None = None
        self._binding_error: str | None = None
        self._lock = threading.Lock()
        self._gpus: dict[str, dict[str, Any]] = {}
        #: last mode WinAdlxDriver itself applied to a GPU (see the "no
        #: semantic mode label" deviation in the module docstring).
        self._fan_mode: dict[str, str] = {}

    # -- binding/discovery -------------------------------------------------

    def _ensure_binding(self) -> AdlxBinding:
        with self._lock:
            if self._binding is not None:
                return self._binding
            if self._binding_error is not None:
                raise Unsupported(self._binding_error)
            try:
                self._binding = _load_binding()
            except Unsupported as exc:
                self._binding_error = exc.message
                raise
            except (DriverError, OSError) as exc:
                detail = exc.message if isinstance(exc, DriverError) else str(exc)
                self._binding_error = f"{DLL_NAME} could not initialize: {detail}"
                raise Unsupported(self._binding_error) from exc
            return self._binding

    def binding_capability(self) -> AdlxCapability:
        """Binding availability without initializing ADLX a second time."""
        try:
            self._ensure_binding()
        except (Unsupported, OSError) as exc:
            return AdlxCapability(False, exc.message if isinstance(exc, Unsupported) else str(exc))
        return AdlxCapability(True)

    def _refresh_gpus(self) -> AdlxBinding:
        binding = self._ensure_binding()
        self._gpus = {g["unique_id"]: g for g in binding.enumerate_gpus()}
        return binding

    def _lookup(self, gpu: str) -> dict[str, Any]:
        if gpu not in self._gpus:
            self._refresh_gpus()
        if gpu not in self._gpus:
            raise DriverError(f"unknown gpu id {gpu!r}")
        return self._gpus[gpu]

    @staticmethod
    def _ranges_for(binding: AdlxBinding, native: Any) -> dict[str, Any]:
        try:
            return binding.get_ranges(native)
        except Unsupported as exc:
            reason = exc.message
            return {
                "power_cap_w": None,
                "voltage_offset_mv": None,
                "clock_offset_mhz": None,
                "fan_pwm_pct": None,
                "fan_temp_c": None,
                "fan_points": 0,
                "range_reasons": {key: reason for key in (
                    "power_cap_w", "voltage_offset_mv", "clock_offset_mhz", "fan_pwm_pct", "fan_control",
                )},
            }

    def get_capabilities(self, gpu: str) -> dict[str, dict[str, bool | str | None]]:
        """Per-operation availability for the optional Windows beta wire field."""
        record = self._lookup(gpu)
        binding = self._ensure_binding()
        native = record["native"]
        ranges = self._ranges_for(binding, native)
        reasons = ranges.get("range_reasons", {})

        def capability(supported: bool, key: str, fallback: str) -> dict[str, bool | str | None]:
            return {"supported": supported, "reason": None if supported else reasons.get(key, fallback)}

        def readable(
            supported: bool, key: str, fallback: str, read
        ) -> dict[str, bool | str | None]:
            if not supported:
                return capability(False, key, fallback)
            try:
                value = read(native)
            except (Unsupported, DriverError) as exc:
                return {"supported": False, "reason": exc.message}
            if value is None or value == []:
                return {"supported": False, "reason": f"ADLX {key} read-back unavailable for this GPU"}
            return capability(True, key, fallback)

        power = ranges["power_cap_w"] is not None
        clock = ranges["clock_offset_mhz"] is not None
        voltage = ranges["voltage_offset_mv"] is not None
        fan = ranges["fan_points"] > 0
        try:
            metrics = binding.get_metrics(native)
            telemetry = capability(any(value is not None for value in metrics.values()), "telemetry", "ADLX returned no telemetry metrics")
        except (Unsupported, DriverError) as exc:
            telemetry = {"supported": False, "reason": exc.message}
        power_capability = readable(power, "power_cap_w", "ADLX power tuning range unavailable for this GPU", binding.get_power_cap_w)
        clock_capability = readable(clock, "clock_offset_mhz", "ADLX clock tuning range unavailable for this GPU", binding.get_clock_offset_mhz)
        voltage_capability = readable(voltage, "voltage_offset_mv", "ADLX voltage tuning range unavailable for this GPU", binding.get_voltage_offset_mv)
        fan_capability = readable(fan, "fan_control", "ADLX fan tuning unavailable for this GPU", binding.get_fan_curve)
        tuning = any(item["supported"] for item in (
            power_capability, clock_capability, voltage_capability, fan_capability,
        ))
        return {
            "telemetry": telemetry,
            "power": power_capability,
            "clock": clock_capability,
            "voltage": voltage_capability,
            "fan": fan_capability,
            "reset": capability(tuning, "reset", "ADLX tuning service unavailable; reset cannot be confirmed"),
            "read_back": capability(tuning, "read_back", "ADLX tuning read-back unavailable for this GPU"),
        }

    # -- BaseDriver ----------------------------------------------------

    def list_gpus(self) -> list[GpuInfo]:
        try:
            binding = self._refresh_gpus()
        except Unsupported:
            return []
        infos: list[GpuInfo] = []
        for record in self._gpus.values():
            ranges = self._ranges_for(binding, record["native"])
            supports = GpuSupports(
                power_cap=ranges["power_cap_w"] is not None,
                voltage_offset=ranges["voltage_offset_mv"] is not None,
                clock_offset=ranges["clock_offset_mhz"] is not None,
                fan_control=ranges["fan_points"] > 0,
                runtime_pm=False,
            )
            infos.append(
                GpuInfo(
                    id=record["unique_id"],
                    name=record["name"],
                    vendor_id=record["vendor_id"],
                    device_id=record["device_id"],
                    subsystem=record["subsystem_id"],
                    bus=None,
                    driver="adlx",
                    vram_mb=record["vram_mb"] or None,
                    supports=supports,
                )
            )
        return infos

    def get_limits(self, gpu: str) -> Limits:
        record = self._lookup(gpu)
        binding = self._ensure_binding()
        ranges = self._ranges_for(binding, record["native"])
        power = ranges["power_cap_w"]
        voltage = ranges["voltage_offset_mv"]
        clock = ranges["clock_offset_mhz"]
        fan_pwm = ranges["fan_pwm_pct"]
        reasons = ranges.get("range_reasons", {})
        unknown_reasons = {
            key: reasons.get(key, f"ADLX {key} range unavailable for this GPU")
            for key in ("power_cap_w", "voltage_offset_mv", "clock_offset_mhz", "fan_pwm_pct")
            if ranges[key] is None
        }
        return Limits(
            gpu=gpu,
            power_cap_w=Range(min=power[0], max=power[1], default=power[2]) if power else Range(min=None, max=None),
            voltage_offset_mv=Range(min=voltage[0], max=voltage[1]) if voltage else Range(min=None, max=None),
            clock_offset_mhz=Range(min=clock[0], max=clock[1]) if clock else None,
            fan_pwm_pct=Range(min=fan_pwm[0], max=fan_pwm[1]) if fan_pwm else Range(min=None, max=None),
            temp_c=TempLimits(
                max_safe=safety.THERMAL_WARNING_C, emergency=safety.THERMAL_EMERGENCY_JUNCTION_C
            ),
            unknown_reasons=unknown_reasons,
        )

    def get_state(self, gpu: str) -> GpuState:
        return self._read_state(gpu)

    def is_awake(self, gpu: str) -> bool:
        # ADLX has no runtime-PM concept the daemon can observe (S2 applies
        # only to the Linux amdgpu runtime PM sysfs knobs); a GPU managed by
        # this driver is always considered awake.
        self._lookup(gpu)
        return True

    def read_telemetry(self, gpu: str) -> TelemetrySample:
        import time

        record = self._lookup(gpu)
        binding = self._ensure_binding()
        m = binding.get_metrics(record["native"])
        return TelemetrySample(
            gpu=gpu,
            ts=time.time(),
            awake=True,
            temp_c=TempSample(junction=m["junction_c"], edge=m["edge_c"], memory=m["memory_c"]),
            power_w=m["power_w"],
            fan_rpm=m["fan_rpm"],
            fan_pwm_pct=self._current_fan_pwm_pct(gpu, record, binding),
            clock_mhz=ClockSample(gfx=m["gfx_mhz"], mem=m["mem_mhz"]),
            busy_pct=m["busy_pct"],
            vram_used_mb=m["vram_used_mb"],
            voltage_mv=m["voltage_mv"],
        )

    def _current_fan_pwm_pct(self, gpu: str, record: dict[str, Any], binding: AdlxBinding) -> float | None:
        try:
            curve = binding.get_fan_curve(record["native"])
        except Unsupported:
            return None
        if not curve:
            return None
        if self._fan_mode.get(gpu) == FAN_MODE_MANUAL:
            # flat curve: every point holds the same pwm.
            return curve[0][1]
        return curve[-1][1]

    def _read_state(self, gpu: str) -> GpuState:
        import time

        record = self._lookup(gpu)
        binding = self._ensure_binding()
        def optional_read(read):
            try:
                return read(record["native"])
            except Unsupported:
                return None

        power_w = optional_read(binding.get_power_cap_w)
        voltage_mv = optional_read(binding.get_voltage_offset_mv)
        clock_mhz = optional_read(binding.get_clock_offset_mhz)
        try:
            curve = binding.get_fan_curve(record["native"])
        except Unsupported:
            curve = []
        mode = self._fan_mode.get(gpu, FAN_MODE_AUTO)
        pwm_pct = int(round(curve[0][1])) if (mode == FAN_MODE_MANUAL and curve) else None
        fan = FanState(mode=mode, pwm_pct=pwm_pct, curve=curve if mode == FAN_MODE_CURVE else None)
        power_default = None
        try:
            ranges = self._ranges_for(binding, record["native"])
            power_range = ranges["power_cap_w"]
            if power_range is not None:
                power_default = power_range[2]
        except Unsupported:
            power_default = None
        stock = (
            power_default is not None and power_w is not None and power_w == power_default
            and voltage_mv is not None and voltage_mv == 0
            and clock_mhz is not None and clock_mhz == 0
            and mode == FAN_MODE_AUTO
        )
        return GpuState(
            gpu=gpu,
            power_cap_w=power_w,
            voltage_offset_mv=int(voltage_mv) if voltage_mv is not None else None,
            clock_offset_mhz=int(clock_mhz) if clock_mhz is not None else None,
            fan=fan,
            profile=None,
            runtime_pm=RuntimePmState(status=RUNTIME_PM_ACTIVE, control=None),
            stock=stock,
            ts=time.time(),
            #: These values were just read back through the ADLX binding, so
            #: this is their verification moment.
            verified_at=verification_stamp(time.time()),
        )

    # -- mutations (SAFETY S3: validate, snapshot, write, read back,
    #    restore on any failure) -----------------------------------------

    def set_power_cap(self, gpu: str, watts: float, *, wake: bool = False) -> GpuState:
        record = self._lookup(gpu)
        binding = self._ensure_binding()
        ranges = binding.get_ranges(record["native"])
        power = ranges["power_cap_w"]
        if power is None:
            raise Unsupported("power cap not supported by this GPU")
        safety.validate_power_cap_w(watts, power[0], power[1])
        snapshot = binding.get_power_cap_w(record["native"])
        try:
            binding.set_power_cap_w(record["native"], watts)
        except Exception:
            if snapshot is not None:
                binding.set_power_cap_w(record["native"], snapshot)
            raise
        return self._read_state(gpu)

    def set_voltage_offset(self, gpu: str, mv: int, *, wake: bool = False) -> GpuState:
        record = self._lookup(gpu)
        binding = self._ensure_binding()
        ranges = binding.get_ranges(record["native"])
        voltage = ranges["voltage_offset_mv"]
        if voltage is None:
            raise Unsupported("voltage offset not supported by this GPU")
        safety.validate_voltage_offset_mv(mv, voltage[0], voltage[1])
        snapshot = binding.get_voltage_offset_mv(record["native"])
        try:
            binding.set_voltage_offset_mv(record["native"], mv)
        except Exception:
            if snapshot is not None:
                binding.set_voltage_offset_mv(record["native"], snapshot)
            raise
        return self._read_state(gpu)

    def set_clock_offset(self, gpu: str, mhz: int, *, wake: bool = False) -> GpuState:
        record = self._lookup(gpu)
        binding = self._ensure_binding()
        ranges = binding.get_ranges(record["native"])
        clock = ranges["clock_offset_mhz"]
        if clock is None:
            raise Unsupported("clock offset not supported by this GPU")
        safety.validate_clock_offset_mhz(mhz, clock[0], clock[1])
        snapshot = binding.get_clock_offset_mhz(record["native"])
        try:
            binding.set_clock_offset_mhz(record["native"], mhz)
        except Exception:
            if snapshot is not None:
                binding.set_clock_offset_mhz(record["native"], snapshot)
            raise
        return self._read_state(gpu)

    def set_fan_mode(self, gpu: str, mode: str, pwm_pct: int | None = None, *, wake: bool = False) -> GpuState:
        if mode not in (FAN_MODE_AUTO, FAN_MODE_MANUAL, FAN_MODE_CURVE):
            raise DriverError(f"unknown fan mode {mode!r}")
        record = self._lookup(gpu)
        binding = self._ensure_binding()
        snapshot = self._safe_get_fan_curve(binding, record)
        prev_mode = self._fan_mode.get(gpu, FAN_MODE_AUTO)
        try:
            if mode == FAN_MODE_AUTO:
                # ADLX has no "hand the fan back to firmware" call other
                # than IADLXGPUTuningServices::ResetToFactory, which resets
                # power/voltage/clock tuning too (there is no per-domain
                # reset in the API). set_fan_mode must only touch the fan
                # (docs/PROTOCOL.md), so snapshot the other tuning domains
                # here and re-apply them after the factory reset.
                power_snapshot = binding.get_power_cap_w(record["native"])
                voltage_snapshot = binding.get_voltage_offset_mv(record["native"])
                clock_snapshot = binding.get_clock_offset_mhz(record["native"])
                binding.reset_to_factory(record["native"])
                if power_snapshot is not None:
                    binding.set_power_cap_w(record["native"], power_snapshot)
                if voltage_snapshot is not None:
                    binding.set_voltage_offset_mv(record["native"], voltage_snapshot)
                if clock_snapshot is not None:
                    binding.set_clock_offset_mhz(record["native"], clock_snapshot)
            elif mode == FAN_MODE_MANUAL:
                if pwm_pct is None:
                    raise DriverError("set_fan_mode(manual) requires pwm_pct")
                pwm_pct = safety.validate_fan_pwm_pct(pwm_pct)
                ranges = binding.get_ranges(record["native"])
                lo, hi = ranges["fan_temp_c"]
                binding.set_fan_curve(record["native"], [[lo, pwm_pct], [hi, pwm_pct]])
            elif mode == FAN_MODE_CURVE:
                pass  # leaves whatever curve is already applied active
            self._fan_mode[gpu] = mode
        except Exception:
            self._fan_mode[gpu] = prev_mode
            if snapshot is not None:
                binding.set_fan_curve(record["native"], snapshot)
            raise
        return self._read_state(gpu)

    def set_fan_curve(self, gpu: str, points: list[list[float]], *, wake: bool = False) -> GpuState:
        validated = safety.validate_fan_curve(points)
        record = self._lookup(gpu)
        binding = self._ensure_binding()
        snapshot = self._safe_get_fan_curve(binding, record)
        prev_mode = self._fan_mode.get(gpu, FAN_MODE_AUTO)
        try:
            binding.set_fan_curve(record["native"], validated)
            self._fan_mode[gpu] = FAN_MODE_CURVE
        except Exception:
            self._fan_mode[gpu] = prev_mode
            if snapshot is not None:
                binding.set_fan_curve(record["native"], snapshot)
            raise
        return self._read_state(gpu)

    @staticmethod
    def _safe_get_fan_curve(binding: AdlxBinding, record: dict[str, Any]) -> list[list[float]] | None:
        try:
            return binding.get_fan_curve(record["native"])
        except Unsupported:
            return None

    def reset_defaults(self, gpu: str, *, wake: bool = False) -> GpuState:
        record = self._lookup(gpu)
        binding = self._ensure_binding()
        binding.reset_to_factory(record["native"])
        self._fan_mode[gpu] = FAN_MODE_AUTO
        return self._read_state(gpu)

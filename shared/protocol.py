"""JSON-RPC 2.0 protocol contract between tunerd and RadeonTune.

Single source of truth: method name constants, the data models exchanged
over the wire (dataclasses with to_dict()/from_dict()), the JSON-RPC error
codes, newline-delimited framing (encode()/decode()), request/response/
notification helpers, and endpoint resolution for Linux and Windows.

See docs/PROTOCOL.md for the frozen wire contract this module implements.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import math
import os
import platform as _platform
import re
import sys
import tempfile
from typing import Any

from shared.evidence import EvidenceDatum

PROTOCOL_VERSION = "1.0"


def protocol_major(version: str) -> int:
    """Return the major wire version, rejecting malformed version strings."""
    if not isinstance(version, str) or re.fullmatch(r"[1-9][0-9]*\.[0-9]+", version) is None:
        raise ValueError(f"invalid protocol version {version!r}")
    return int(version.split(".", 1)[0])

# ---------------------------------------------------------------------------
# Framing
# ---------------------------------------------------------------------------

#: Hard cap on a single JSON-RPC line, in bytes. Anything larger is a
#: framing error and the connection must be dropped.
MAX_MESSAGE_BYTES = 1024 * 1024  # 1 MiB


class FramingError(ValueError):
    """Raised by decode()/encode() when a message violates the wire framing."""


def encode(msg: dict[str, Any]) -> bytes:
    """Serialize a JSON-RPC message dict to a single newline-terminated UTF-8 line.

    Raises FramingError if the encoded message (including the trailing
    newline) would exceed MAX_MESSAGE_BYTES.
    """
    body = json.dumps(msg, separators=(",", ":"), allow_nan=False)
    data = body.encode("utf-8") + b"\n"
    if len(data) > MAX_MESSAGE_BYTES:
        raise FramingError(
            f"encoded message is {len(data)} bytes, exceeds cap of {MAX_MESSAGE_BYTES}"
        )
    return data


def decode(line: bytes | str) -> dict[str, Any]:
    """Parse one newline-delimited JSON-RPC line into a dict.

    `line` may or may not include the trailing newline and may be bytes or
    str. Raises FramingError if the line exceeds MAX_MESSAGE_BYTES, is not
    valid UTF-8, is not valid JSON, or does not decode to a JSON object.
    """
    if isinstance(line, str):
        raw = line.encode("utf-8")
    else:
        raw = line
    stripped = raw.rstrip(b"\n")
    # Measure against the cap using the framed size (payload + one newline),
    # matching encode()'s accounting regardless of how many trailing
    # newlines the caller happened to pass in.
    if len(stripped) + 1 > MAX_MESSAGE_BYTES:
        raise FramingError(
            f"line is {len(stripped) + 1} bytes, exceeds cap of {MAX_MESSAGE_BYTES}"
        )
    try:
        text = stripped.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FramingError(f"line is not valid UTF-8: {exc}") from exc
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise FramingError(f"line is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise FramingError(f"decoded JSON must be an object, got {type(parsed).__name__}")
    return parsed


# ---------------------------------------------------------------------------
# Method name constants (client -> daemon requests)
# ---------------------------------------------------------------------------

METHOD_HELLO = "hello"
METHOD_LIST_GPUS = "list_gpus"
METHOD_GET_LIMITS = "get_limits"
METHOD_GET_STATE = "get_state"
METHOD_GET_TELEMETRY = "get_telemetry"
METHOD_SUBSCRIBE = "subscribe"
METHOD_UNSUBSCRIBE = "unsubscribe"
METHOD_SET_POWER_CAP = "set_power_cap"
METHOD_SET_VOLTAGE_OFFSET = "set_voltage_offset"
METHOD_SET_CLOCK_OFFSET = "set_clock_offset"
METHOD_SET_FAN_MODE = "set_fan_mode"
METHOD_SET_FAN_CURVE = "set_fan_curve"
METHOD_APPLY_PROFILE = "apply_profile"
METHOD_RESET_DEFAULTS = "reset_defaults"
METHOD_LIST_PROFILES = "list_profiles"
METHOD_SAVE_PROFILE = "save_profile"
METHOD_DELETE_PROFILE = "delete_profile"
METHOD_SET_AUTO_SWITCH = "set_auto_switch"
METHOD_DAEMON_STATUS = "daemon_status"
METHOD_SHUTDOWN = "shutdown"
#: Mock-driver-only test seam (docs/PROTOCOL.md): pins/releases the mock
#: driver's simulated load percent so the binner (client/binner.py) can run
#: a deterministic workload phase without a real GPU. Raises Unsupported
#: (1003) against any driver that does not expose
#: `set_test_load_override()` (i.e. every non-mock driver).
METHOD_MOCK_LOAD = "mock_load"

#: All request methods client -> daemon.
REQUEST_METHODS = frozenset(
    {
        METHOD_HELLO,
        METHOD_LIST_GPUS,
        METHOD_GET_LIMITS,
        METHOD_GET_STATE,
        METHOD_GET_TELEMETRY,
        METHOD_SUBSCRIBE,
        METHOD_UNSUBSCRIBE,
        METHOD_SET_POWER_CAP,
        METHOD_SET_VOLTAGE_OFFSET,
        METHOD_SET_CLOCK_OFFSET,
        METHOD_SET_FAN_MODE,
        METHOD_SET_FAN_CURVE,
        METHOD_APPLY_PROFILE,
        METHOD_RESET_DEFAULTS,
        METHOD_LIST_PROFILES,
        METHOD_SAVE_PROFILE,
        METHOD_DELETE_PROFILE,
        METHOD_SET_AUTO_SWITCH,
        METHOD_DAEMON_STATUS,
        METHOD_SHUTDOWN,
        METHOD_MOCK_LOAD,
    }
)

# ---------------------------------------------------------------------------
# Method name constants (daemon -> client notifications, no id)
# ---------------------------------------------------------------------------

NOTIFY_TELEMETRY = "telemetry"
NOTIFY_STATE_CHANGED = "state_changed"
NOTIFY_WATCHDOG = "watchdog"
NOTIFY_DAEMON_LOG = "daemon_log"

#: All notification methods daemon -> client.
NOTIFICATION_METHODS = frozenset(
    {
        NOTIFY_TELEMETRY,
        NOTIFY_STATE_CHANGED,
        NOTIFY_WATCHDOG,
        NOTIFY_DAEMON_LOG,
    }
)

#: Watchdog notification `event` values.
WATCHDOG_EVENT_THERMAL_EMERGENCY = "thermal_emergency"
WATCHDOG_EVENT_DRIVER_RESET = "driver_reset"
WATCHDOG_EVENT_RECOVERED = "recovered"
#: A GPU woke from runtime suspend (D3cold). The same notification carries
#: `reapplied` (bool): True when the daemon re-applied the last known state
#: after the wake, False when the re-apply failed. The wake is reported
#: either way, so a client can tell the user whether their undervolt came
#: back without polling the daemon.
WATCHDOG_EVENT_WOKE = "woke"

# ---------------------------------------------------------------------------
# JSON-RPC error codes (docs/PROTOCOL.md "Errors" table)
# ---------------------------------------------------------------------------

ERROR_METHOD_NOT_FOUND = -32601
ERROR_INVALID_PARAMS = -32602
ERROR_GPU_NOT_FOUND = 1001
ERROR_OUT_OF_RANGE = 1002
ERROR_UNSUPPORTED = 1003
ERROR_DRIVER_ERROR = 1004
ERROR_GPU_ASLEEP = 1005
ERROR_LOCKED = 1006
ERROR_UNAUTHORIZED = 1007
ERROR_INCOMPATIBLE_PROTOCOL = 1008

#: code -> canonical name, from the docs/PROTOCOL.md error table.
ERROR_NAMES: dict[int, str] = {
    ERROR_METHOD_NOT_FOUND: "MethodNotFound",
    ERROR_INVALID_PARAMS: "InvalidParams",
    ERROR_GPU_NOT_FOUND: "GpuNotFound",
    ERROR_OUT_OF_RANGE: "OutOfRange",
    ERROR_UNSUPPORTED: "Unsupported",
    ERROR_DRIVER_ERROR: "DriverError",
    ERROR_GPU_ASLEEP: "GpuAsleep",
    ERROR_LOCKED: "Locked",
    ERROR_UNAUTHORIZED: "Unauthorized",
    ERROR_INCOMPATIBLE_PROTOCOL: "IncompatibleProtocol",
}


class JsonRpcError(Exception):
    """A JSON-RPC error, carrying a numeric `code`, human `message`, and
    optional structured `data` (e.g. {field, value, min, max} for
    OutOfRange). Raised by the daemon, caught at the IPC boundary and
    turned into a JSON-RPC error response via make_error(); raised again
    on the client side after decoding an error response.
    """

    def __init__(self, code: int, message: str, data: Any = None):
        self.code = code
        self.message = message
        self.data = data
        super().__init__(f"[{code}] {message}")

    @property
    def name(self) -> str:
        return ERROR_NAMES.get(self.code, "Unknown")

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            d["data"] = self.data
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "JsonRpcError":
        return cls(code=d["code"], message=d["message"], data=d.get("data"))

    @classmethod
    def out_of_range(cls, field: str, value: Any, min: Any, max: Any) -> "JsonRpcError":
        """Build the standard OutOfRange error with the documented data shape."""
        return cls(
            ERROR_OUT_OF_RANGE,
            f"{field}={value!r} is out of range [{min!r}, {max!r}]",
            {"field": field, "value": value, "min": min, "max": max},
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, JsonRpcError):
            return NotImplemented
        return (self.code, self.message, self.data) == (other.code, other.message, other.data)


# ---------------------------------------------------------------------------
# Dataclass models
# ---------------------------------------------------------------------------


def _require_type(name: str, value: Any, types: type | tuple[type, ...]) -> None:
    if not isinstance(value, types):
        raise TypeError(f"{name} must be {types}, got {type(value).__name__}")


def _require_keys(d: dict[str, Any], keys: tuple[str, ...], cls_name: str) -> None:
    if not isinstance(d, dict):
        raise TypeError(f"{cls_name}.from_dict() expects a dict, got {type(d).__name__}")
    missing = [k for k in keys if k not in d]
    if missing:
        raise ValueError(f"{cls_name}.from_dict() missing required keys: {missing}")


@dataclasses.dataclass
class DaemonInfo:
    name: str
    version: str
    platform: str  # "linux" | "windows"
    mock: bool
    pid: int
    socket: str
    driver: str

    def __post_init__(self) -> None:
        _require_type("name", self.name, str)
        _require_type("version", self.version, str)
        _require_type("platform", self.platform, str)
        if self.platform not in ("linux", "windows"):
            raise ValueError(f"platform must be 'linux' or 'windows', got {self.platform!r}")
        _require_type("mock", self.mock, bool)
        _require_type("pid", self.pid, int)
        _require_type("socket", self.socket, str)
        _require_type("driver", self.driver, str)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "DaemonInfo":
        _require_keys(d, ("name", "version", "platform", "mock", "pid", "socket", "driver"), cls.__name__)
        return cls(
            name=d["name"],
            version=d["version"],
            platform=d["platform"],
            mock=d["mock"],
            pid=d["pid"],
            socket=d["socket"],
            driver=d["driver"],
        )


@dataclasses.dataclass(frozen=True)
class Capability:
    name: str
    version: int

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("capability name must be nonempty")
        if type(self.version) is not int or self.version < 1:
            raise ValueError("capability version must be a positive integer")


@dataclasses.dataclass
class HelloResult(DaemonInfo):
    protocol: str = PROTOCOL_VERSION
    capabilities: dict[str, int] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        super().__post_init__()
        protocol_major(self.protocol)
        if not isinstance(self.capabilities, dict):
            raise TypeError("capabilities must be an object")
        for name, version in self.capabilities.items():
            Capability(name, version)

    @property
    def protocol_major(self) -> int:
        return protocol_major(self.protocol)

    def supports(self, name: str, min_version: int = 1) -> bool:
        return self.capabilities.get(name, 0) >= min_version

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "HelloResult":
        _require_keys(d, ("name", "version"), cls.__name__)
        return cls(
            name=d["name"], version=d["version"],
            platform=d.get("platform", "linux"), mock=d.get("mock", False),
            pid=d.get("pid", 0), socket=d.get("socket", ""), driver=d.get("driver", ""),
            protocol=d.get("protocol", PROTOCOL_VERSION),
            capabilities=d.get("capabilities", {}),
        )


@dataclasses.dataclass
class GpuSupports:
    power_cap: bool
    voltage_offset: bool
    clock_offset: bool
    fan_control: bool
    runtime_pm: bool

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "GpuSupports":
        _require_keys(
            d,
            ("power_cap", "voltage_offset", "clock_offset", "fan_control", "runtime_pm"),
            cls.__name__,
        )
        return cls(
            power_cap=bool(d["power_cap"]),
            voltage_offset=bool(d["voltage_offset"]),
            clock_offset=bool(d["clock_offset"]),
            fan_control=bool(d["fan_control"]),
            runtime_pm=bool(d["runtime_pm"]),
        )


@dataclasses.dataclass
class GpuInfo:
    id: str
    name: str
    vendor_id: str
    device_id: str
    subsystem: str | None
    bus: str | None
    driver: str
    vram_mb: int | None
    supports: GpuSupports
    capabilities: dict[str, dict[str, bool | str | None]] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        _require_type("id", self.id, str)
        _require_type("name", self.name, str)
        _require_type("vendor_id", self.vendor_id, str)
        _require_type("device_id", self.device_id, str)
        if self.subsystem is not None:
            _require_type("subsystem", self.subsystem, str)
        if self.bus is not None:
            _require_type("bus", self.bus, str)
        _require_type("driver", self.driver, str)
        if self.vram_mb is not None:
            _require_type("vram_mb", self.vram_mb, int)
        _require_type("supports", self.supports, GpuSupports)
        if not isinstance(self.capabilities, dict):
            raise TypeError("capabilities must be an object")
        for operation, detail in self.capabilities.items():
            if not isinstance(operation, str) or not isinstance(detail, dict):
                raise TypeError("capabilities must map operation names to objects")
            if type(detail.get("supported")) is not bool or not (detail.get("reason") is None or isinstance(detail.get("reason"), str)):
                raise TypeError("capability details require supported: bool and reason: str|null")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "vendor_id": self.vendor_id,
            "device_id": self.device_id,
            "subsystem": self.subsystem,
            "bus": self.bus,
            "driver": self.driver,
            "vram_mb": self.vram_mb,
            "supports": self.supports.to_dict(),
            "capabilities": self.capabilities,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "GpuInfo":
        _require_keys(
            d,
            ("id", "name", "vendor_id", "device_id", "subsystem", "bus", "driver", "vram_mb", "supports"),
            cls.__name__,
        )
        return cls(
            id=d["id"],
            name=d["name"],
            vendor_id=d["vendor_id"],
            device_id=d["device_id"],
            subsystem=d["subsystem"],
            bus=d["bus"],
            driver=d["driver"],
            vram_mb=d["vram_mb"],
            supports=GpuSupports.from_dict(d["supports"]),
            capabilities=d.get("capabilities", {}),
        )


@dataclasses.dataclass
class Range:
    """A generic {min, max} (and optionally default) numeric range.

    `min`/`max` are `None` when the range is genuinely unknown (e.g. a
    Linux GPU that has never been probed while awake and has no cached
    Limits yet, docs/SAFETY.md S2 / W3b): callers must treat a `None`
    bound as "unknown", never as 0.
    """

    min: float | None
    max: float | None
    default: float | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"min": self.min, "max": self.max}
        if self.default is not None:
            d["default"] = self.default
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Range":
        _require_keys(d, ("min", "max"), cls.__name__)
        return cls(min=d["min"], max=d["max"], default=d.get("default"))


@dataclasses.dataclass
class TempLimits:
    max_safe: float
    emergency: float

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TempLimits":
        _require_keys(d, ("max_safe", "emergency"), cls.__name__)
        return cls(max_safe=d["max_safe"], emergency=d["emergency"])


#: Valid values for `Limits.source` (docs/PROTOCOL.md, docs/SAFETY.md S2):
#: "live" the values were just read from awake hardware (the default, for
#: every driver that doesn't set it explicitly, e.g. mock/ADLX); "cached"
#: the GPU is asleep and these are the last known-while-awake values loaded
#: from disk; "unknown" no cache exists yet (never-probed sleeping GPU) and
#: the ranges are nulls, not zeros.
LIMITS_SOURCE_LIVE = "live"
LIMITS_SOURCE_CACHED = "cached"
LIMITS_SOURCE_UNKNOWN = "unknown"
LIMITS_SOURCES = frozenset({LIMITS_SOURCE_LIVE, LIMITS_SOURCE_CACHED, LIMITS_SOURCE_UNKNOWN})


@dataclasses.dataclass
class Limits:
    gpu: str
    power_cap_w: Range
    voltage_offset_mv: Range
    clock_offset_mhz: Range | None
    fan_pwm_pct: Range
    temp_c: TempLimits
    #: Optional; defaults to "live" for every driver/wire message that
    #: doesn't specify it (docs/PROTOCOL.md).
    source: str = LIMITS_SOURCE_LIVE
    #: Optional, and serialized only when non-empty: field name -> why that
    #: field is unknown. A driver that could not read a limit (the card was
    #: asleep, or the attribute was unreadable) records the reason here so a
    #: caller sees "unknown, because <reason>" instead of a bare null or,
    #: worse, a guessed number (docs/SAFETY.md S1/S2). Keys name the wire
    #: field (`power_cap_w`, `voltage_offset_mv`, `clock_offset_mhz`) or the
    #: underlying attribute when only part of a limit is missing.
    unknown_reasons: dict[str, str] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.source not in LIMITS_SOURCES:
            raise ValueError(f"Limits.source must be one of {sorted(LIMITS_SOURCES)}, got {self.source!r}")

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "gpu": self.gpu,
            "power_cap_w": self.power_cap_w.to_dict(),
            "voltage_offset_mv": self.voltage_offset_mv.to_dict(),
            "clock_offset_mhz": self.clock_offset_mhz.to_dict() if self.clock_offset_mhz else None,
            "fan_pwm_pct": self.fan_pwm_pct.to_dict(),
            "temp_c": self.temp_c.to_dict(),
        }
        if self.source != LIMITS_SOURCE_LIVE:
            d["source"] = self.source
        # Only carried when there is something to explain, so a limits
        # message with every field known stays exactly as it was before.
        if self.unknown_reasons:
            d["unknown_reasons"] = dict(self.unknown_reasons)
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Limits":
        _require_keys(
            d,
            ("gpu", "power_cap_w", "voltage_offset_mv", "clock_offset_mhz", "fan_pwm_pct", "temp_c"),
            cls.__name__,
        )
        raw_reasons = d.get("unknown_reasons")
        unknown_reasons = (
            {str(k): str(v) for k, v in raw_reasons.items()} if isinstance(raw_reasons, dict) else {}
        )
        return cls(
            gpu=d["gpu"],
            power_cap_w=Range.from_dict(d["power_cap_w"]),
            voltage_offset_mv=Range.from_dict(d["voltage_offset_mv"]),
            clock_offset_mhz=Range.from_dict(d["clock_offset_mhz"]) if d["clock_offset_mhz"] else None,
            fan_pwm_pct=Range.from_dict(d["fan_pwm_pct"]),
            temp_c=TempLimits.from_dict(d["temp_c"]),
            source=d.get("source", LIMITS_SOURCE_LIVE),
            unknown_reasons=unknown_reasons,
        )


FAN_MODE_AUTO = "auto"
FAN_MODE_MANUAL = "manual"
FAN_MODE_CURVE = "curve"
FAN_MODES = frozenset({FAN_MODE_AUTO, FAN_MODE_MANUAL, FAN_MODE_CURVE})


@dataclasses.dataclass
class FanState:
    mode: str  # "auto" | "manual" | "curve"
    pwm_pct: int | None
    curve: list[list[float]] | None  # [[temp_c, pwm_pct], ...]

    def __post_init__(self) -> None:
        if self.mode not in FAN_MODES:
            raise ValueError(f"fan mode must be one of {sorted(FAN_MODES)}, got {self.mode!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "pwm_pct": self.pwm_pct,
            "curve": [list(p) for p in self.curve] if self.curve is not None else None,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "FanState":
        _require_keys(d, ("mode", "pwm_pct", "curve"), cls.__name__)
        curve = d["curve"]
        return cls(
            mode=d["mode"],
            pwm_pct=d["pwm_pct"],
            curve=[list(p) for p in curve] if curve is not None else None,
        )


RUNTIME_PM_ACTIVE = "active"
RUNTIME_PM_SUSPENDED = "suspended"
RUNTIME_PM_UNKNOWN = "unknown"
RUNTIME_PM_STATUSES = frozenset({RUNTIME_PM_ACTIVE, RUNTIME_PM_SUSPENDED, RUNTIME_PM_UNKNOWN})

#: Who is driving a card's fan speed right now, as the daemon's own fan
#: controller has it (`TelemetrySample.fan_control`).
#:
#: `FAN_CONTROL_CURVE` means the configured curve is committed to this card's
#: OD fan table and its points are what set the speed; `FAN_CONTROL_FIRMWARE`
#: means the table is with the firmware (nothing has been committed this run,
#: or it was released below the engage threshold), so the firmware's own
#: automatic mode owns the fan. This is deliberately separate from
#: `FanState.mode`, which is the *configured* mode: a card configured for
#: "curve" reports `mode == "curve"` while the firmware is in control, which
#: is exactly the distinction a viewer needs to answer "is my curve driving
#: the fan, or is the firmware?".
FAN_CONTROL_CURVE = "curve"
FAN_CONTROL_FIRMWARE = "firmware"
FAN_CONTROLS = frozenset({FAN_CONTROL_CURVE, FAN_CONTROL_FIRMWARE})


@dataclasses.dataclass
class RuntimePmState:
    status: str  # "active" | "suspended" | "unknown"
    control: str | None

    def __post_init__(self) -> None:
        if self.status not in RUNTIME_PM_STATUSES:
            raise ValueError(
                f"runtime_pm.status must be one of {sorted(RUNTIME_PM_STATUSES)}, got {self.status!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "RuntimePmState":
        _require_keys(d, ("status", "control"), cls.__name__)
        return cls(status=d["status"], control=d["control"])


def verification_stamp(moment: float) -> str:
    """An ISO 8601 local-time stamp for a device read-back.

    This is the format every `verified_at` on the wire carries. It is written
    by whoever read the value back from the device (the driver), never by the
    view: a view that minted its own "now" would be reporting the time it
    rendered rather than the time the device was read, and the two are not
    the same value. Seconds resolution, so an age can be computed exactly; the
    UI renders the `HH:MM` part for display.
    """
    return datetime.datetime.fromtimestamp(moment).isoformat(timespec="seconds")


@dataclasses.dataclass
class GpuState:
    gpu: str
    #: `None` only when the value is genuinely unknown: an asleep GPU with
    #: no last-applied/last-read state cached anywhere yet (docs/SAFETY.md
    #: S2 / W3b). Never a fabricated 0.
    power_cap_w: float | None
    voltage_offset_mv: int | None
    clock_offset_mhz: int | None
    fan: FanState
    profile: str | None
    runtime_pm: RuntimePmState
    stock: bool
    ts: float
    #: When the daemon last read these tunables back from the device, as an
    #: ISO 8601 local-time string (see `verification_stamp`), or `None` when
    #: it has not read them (an asleep card with nothing cached, or a daemon
    #: that predates this field). A nullable string, matching the shape the
    #: other optional timestamp fields on this wire already use, so the
    #: pattern is not new here. (An earlier draft of this comment justified
    #: the shape by "mirrors ApplyResult.timestamp"; no such type exists in
    #: this repository, so the citation was removed rather than repeated. The
    #: shape stands on its own, and docs/PROTOCOL.md documents it.)
    #:
    #: Without it a view cannot tell a fresh read-back from a stale one, and
    #: every staleness rule is undeliverable (spec sec 4.1). Defaulted so
    #: every existing construction site and every message that omits it still
    #: parses: an absent stamp means "not reported", and the view then shows
    #: the value as unverified rather than as current.
    verified_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "gpu": self.gpu,
            "power_cap_w": self.power_cap_w,
            "voltage_offset_mv": self.voltage_offset_mv,
            "clock_offset_mhz": self.clock_offset_mhz,
            "fan": self.fan.to_dict(),
            "profile": self.profile,
            "runtime_pm": self.runtime_pm.to_dict(),
            "stock": self.stock,
            "ts": self.ts,
            "verified_at": self.verified_at,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "GpuState":
        _require_keys(
            d,
            ("gpu", "power_cap_w", "voltage_offset_mv", "clock_offset_mhz", "fan", "profile", "runtime_pm", "stock", "ts"),
            cls.__name__,
        )
        return cls(
            gpu=d["gpu"],
            power_cap_w=d["power_cap_w"],
            voltage_offset_mv=d["voltage_offset_mv"],
            clock_offset_mhz=d["clock_offset_mhz"],
            fan=FanState.from_dict(d["fan"]),
            profile=d["profile"],
            runtime_pm=RuntimePmState.from_dict(d["runtime_pm"]),
            stock=d["stock"],
            ts=d["ts"],
            verified_at=d.get("verified_at"),
        )


@dataclasses.dataclass
class TempSample:
    junction: float | None
    edge: float | None
    memory: float | None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TempSample":
        _require_keys(d, ("junction", "edge", "memory"), cls.__name__)
        return cls(junction=d["junction"], edge=d["edge"], memory=d["memory"])


@dataclasses.dataclass
class ClockSample:
    gfx: float | None
    mem: float | None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ClockSample":
        _require_keys(d, ("gfx", "mem"), cls.__name__)
        return cls(gfx=d["gfx"], mem=d["mem"])


@dataclasses.dataclass
class TelemetrySample:
    gpu: str
    ts: float
    awake: bool
    temp_c: TempSample
    power_w: float | None
    fan_rpm: float | None
    fan_pwm_pct: float | None
    clock_mhz: ClockSample
    busy_pct: float | None
    vram_used_mb: float | None
    voltage_mv: float | None
    #: Optional (docs/PROTOCOL.md): seconds since the sensor values in this
    #: sample were actually read from hardware, versus repeated verbatim to
    #: hold the subscriber's notification cadence while the daemon backs
    #: off idle sensor reads (docs/SAFETY.md S2/S4). 0.0 for a fresh
    #: live/asleep read; defaults to 0.0 for any wire message that omits it.
    stale_s: float = 0.0
    #: Optional (docs/PROTOCOL.md): the daemon's own words for why it is
    #: holding this reading instead of taking a fresh one, or None on a fresh
    #: read. A view shows it as the reason a number is old, so nobody has to
    #: guess whether a quiet fan reading means "stopped" or "not looked at"
    #: (docs/SAFETY.md S2). Unknown/absent means the client was told nothing,
    #: which it must render as nothing rather than as a reason.
    read_deferred_reason: str | None = None
    #: Optional (docs/PROTOCOL.md): who is driving this card's fan right now,
    #: as the daemon's fan controller has it - FAN_CONTROL_CURVE when the
    #: configured curve is committed to the OD fan table, FAN_CONTROL_FIRMWARE
    #: when the table is with the firmware. `None` means the daemon said
    #: nothing (a controller that has not evaluated this card yet, or a daemon
    #: from before this field): a view must then show the fan's owner as
    #: unknown rather than guessing, which is why the default is None and not
    #: a fabricated side. `FanState.mode` on `GpuState` is the configured
    #: mode, not this: a card configured for "curve" can be reporting
    #: FAN_CONTROL_FIRMWARE, and on an asleep card that difference is the
    #: difference between "the fan is stopped" and "nothing was read".
    fan_control: str | None = None

    def __post_init__(self) -> None:
        if self.fan_control is not None and self.fan_control not in FAN_CONTROLS:
            raise ValueError(
                f"fan_control must be one of {sorted(FAN_CONTROLS)} or None, "
                f"got {self.fan_control!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "gpu": self.gpu,
            "ts": self.ts,
            "awake": self.awake,
            "temp_c": self.temp_c.to_dict(),
            "power_w": self.power_w,
            "fan_rpm": self.fan_rpm,
            "fan_pwm_pct": self.fan_pwm_pct,
            "clock_mhz": self.clock_mhz.to_dict(),
            "busy_pct": self.busy_pct,
            "vram_used_mb": self.vram_used_mb,
            "voltage_mv": self.voltage_mv,
            "stale_s": self.stale_s,
            "read_deferred_reason": self.read_deferred_reason,
            "fan_control": self.fan_control,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TelemetrySample":
        _require_keys(
            d,
            ("gpu", "ts", "awake", "temp_c", "power_w", "fan_rpm", "fan_pwm_pct", "clock_mhz", "busy_pct", "vram_used_mb", "voltage_mv"),
            cls.__name__,
        )
        #: A `fan_control` this client does not know is treated as "the daemon
        #: said nothing", not as a reason to drop the whole sample: the field
        #: is additive, and a value from a newer daemon must degrade to
        #: "unknown", which is the honest rendering, rather than taking the
        #: reading down with it.
        raw_control = d.get("fan_control")
        fan_control = raw_control if raw_control in FAN_CONTROLS else None
        return cls(
            gpu=d["gpu"],
            ts=d["ts"],
            awake=d["awake"],
            temp_c=TempSample.from_dict(d["temp_c"]),
            power_w=d["power_w"],
            fan_rpm=d["fan_rpm"],
            fan_pwm_pct=d["fan_pwm_pct"],
            clock_mhz=ClockSample.from_dict(d["clock_mhz"]),
            busy_pct=d["busy_pct"],
            vram_used_mb=d["vram_used_mb"],
            voltage_mv=d["voltage_mv"],
            stale_s=float(d.get("stale_s", 0.0)),
            read_deferred_reason=d.get("read_deferred_reason"),
            fan_control=fan_control,
        )


PROFILE_SOURCE_USER = "user"
PROFILE_SOURCE_BUILTIN = "builtin"
PROFILE_SOURCE_BINNER = "binner"
PROFILE_SOURCES = frozenset({PROFILE_SOURCE_USER, PROFILE_SOURCE_BUILTIN, PROFILE_SOURCE_BINNER})


def _optional_str(value: Any) -> str | None:
    """Return value unchanged when it is a non-empty string, else None.

    Provenance is a record of a measurement that already happened, so a
    missing, empty, or wrong-typed field means "not recorded" rather than a
    structural error that should abort a whole profile parse.
    """
    if isinstance(value, str) and value:
        return value
    return None


def _optional_float(value: Any) -> float | None:
    """Return value as a finite float, or None when it is not a usable number.

    Booleans are rejected even though bool is a subclass of int, and NaN and
    the infinities are rejected, so a stray or malformed score never enters
    a provenance record as a number it is not.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


@dataclasses.dataclass(frozen=True)
class ProfileProvenance:
    """Where a Profile's numbers came from.

    An optional record attached to a :class:`Profile`: the sweep or
    measurement it was built from, when that measurement was taken, which
    score column chose the offset ("tokens_per_joule" or "efficiency"), that
    column's value at the chosen offset, and a short human note.

    Every field is optional. A profile written before provenance existed, or
    one whose record is only partly known, still parses: a missing or
    unusable key leaves the field None rather than failing. It is frozen
    because provenance describes something that already happened and is not
    meant to be edited in place.
    """

    source: str | None = None
    timestamp: str | None = None
    score_key: str | None = None
    score_value: float | None = None
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "timestamp": self.timestamp,
            "score_key": self.score_key,
            "score_value": self.score_value,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ProfileProvenance":
        if not isinstance(d, dict):
            raise TypeError(f"ProfileProvenance.from_dict() expects a dict, got {type(d).__name__}")
        return cls(
            source=_optional_str(d.get("source")),
            timestamp=_optional_str(d.get("timestamp")),
            score_key=_optional_str(d.get("score_key")),
            score_value=_optional_float(d.get("score_value")),
            note=_optional_str(d.get("note")),
        )


@dataclasses.dataclass
class Profile:
    name: str
    description: str
    power_cap_w: float | None
    voltage_offset_mv: int | None
    clock_offset_mhz: int | None
    fan: FanState | None
    created: str
    source: str  # "user" | "builtin" | "binner"
    #: Optional record of the measurement this profile was built from
    #: (shared.protocol.ProfileProvenance). Defaults to None so every
    #: profile that predates provenance (builtins, on-disk JSON, existing
    #: callers) parses, serialises and compares exactly as it did before:
    #: to_dict() omits the key entirely while it is None.
    provenance: "ProfileProvenance | None" = None

    def __post_init__(self) -> None:
        _require_type("name", self.name, str)
        if not self.name:
            raise ValueError("Profile.name must not be empty")
        if self.source not in PROFILE_SOURCES:
            raise ValueError(f"Profile.source must be one of {sorted(PROFILE_SOURCES)}, got {self.source!r}")
        if self.provenance is not None:
            _require_type("provenance", self.provenance, ProfileProvenance)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "power_cap_w": self.power_cap_w,
            "voltage_offset_mv": self.voltage_offset_mv,
            "clock_offset_mhz": self.clock_offset_mhz,
            "fan": self.fan.to_dict() if self.fan is not None else None,
            "created": self.created,
            "source": self.source,
        }
        # Only add the key when there is provenance to record, so an old
        # profile serialises byte-for-byte as it did before this field.
        if self.provenance is not None:
            d["provenance"] = self.provenance.to_dict()
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Profile":
        _require_keys(
            d,
            ("name", "description", "power_cap_w", "voltage_offset_mv", "clock_offset_mhz", "fan", "created", "source"),
            cls.__name__,
        )
        fan = d["fan"]
        # Provenance is optional and may be partial; only parse it when it is
        # an object, and treat anything else as absent rather than fatal.
        raw_provenance = d.get("provenance")
        provenance = (
            ProfileProvenance.from_dict(raw_provenance) if isinstance(raw_provenance, dict) else None
        )
        return cls(
            name=d["name"],
            description=d["description"],
            power_cap_w=d["power_cap_w"],
            voltage_offset_mv=d["voltage_offset_mv"],
            clock_offset_mhz=d["clock_offset_mhz"],
            fan=FanState.from_dict(fan) if fan is not None else None,
            created=d["created"],
            source=d["source"],
            provenance=provenance,
        )


@dataclasses.dataclass
class AutoSwitchRule:
    process: str
    profile: str
    enabled: bool

    def __post_init__(self) -> None:
        _require_type("process", self.process, str)
        _require_type("profile", self.profile, str)
        _require_type("enabled", self.enabled, bool)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AutoSwitchRule":
        _require_keys(d, ("process", "profile", "enabled"), cls.__name__)
        return cls(process=d["process"], profile=d["profile"], enabled=bool(d["enabled"]))


@dataclasses.dataclass
class WatchdogState:
    armed: bool
    last_event: str | None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "WatchdogState":
        _require_keys(d, ("armed", "last_event"), cls.__name__)
        return cls(armed=bool(d["armed"]), last_event=d["last_event"])


@dataclasses.dataclass(frozen=True)
class RuntimeEvidence:
    """Bounded, cached runtime facts for one GPU, added in protocol 1.x."""

    memory: EvidenceDatum
    guard_ready: bool
    guard_coverage: str
    held_awake_reason: str | None
    reapply_history: list[dict[str, Any]]
    confirmed_at: float | None

    def __post_init__(self) -> None:
        if self.guard_coverage not in {"complete", "partial", "unavailable"}:
            raise ValueError("guard_coverage must be complete, partial, or unavailable")
        if self.held_awake_reason is not None and not isinstance(self.held_awake_reason, str):
            raise ValueError("held_awake_reason must be a string or null")
        if self.confirmed_at is not None and (
            isinstance(self.confirmed_at, bool) or not isinstance(self.confirmed_at, (int, float)) or not math.isfinite(self.confirmed_at)
        ):
            raise ValueError("confirmed_at must be a finite number or null")

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self) | {"memory": self.memory.to_dict()}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "RuntimeEvidence":
        _require_keys(d, ("memory", "guard_ready", "guard_coverage", "held_awake_reason", "reapply_history", "confirmed_at"), cls.__name__)
        memory = d["memory"]
        if not isinstance(memory, dict):
            raise ValueError("memory must be an object")
        _require_keys(memory, ("value", "availability", "source", "observed_at", "reason"), "EvidenceDatum")
        history = d["reapply_history"]
        if not isinstance(history, (list, tuple)) or len(history) > 20:
            raise ValueError("reapply_history must be a bounded sequence")
        validated_history: list[dict[str, Any]] = []
        for entry in history:
            if not isinstance(entry, dict):
                raise ValueError("reapply history entries must be objects")
            _require_keys(entry, ("setting", "value", "at", "reason"), "reapply history entry")
            if not isinstance(entry["setting"], str) or not entry["setting"]:
                raise ValueError("reapply history setting must be non-empty")
            if not isinstance(entry["reason"], str) or not entry["reason"]:
                raise ValueError("reapply history reason must be non-empty")
            if isinstance(entry["at"], bool) or not isinstance(entry["at"], (int, float)) or not math.isfinite(entry["at"]):
                raise ValueError("reapply history timestamp must be finite")
            if "gpu" in entry and (not isinstance(entry["gpu"], str) or not entry["gpu"]):
                raise ValueError("reapply history gpu must be non-empty")
            validated_history.append(dict(entry))
        return cls(
            memory=EvidenceDatum(**memory), guard_ready=bool(d["guard_ready"]),
            guard_coverage=d["guard_coverage"], held_awake_reason=d["held_awake_reason"],
            reapply_history=validated_history, confirmed_at=d["confirmed_at"],
        )


@dataclasses.dataclass
class DaemonStatus:
    uptime_s: float
    connections: int
    driver: str
    gpus: list[str]
    watchdog: WatchdogState
    applied: dict[str, GpuState]
    runtime_evidence: dict[str, RuntimeEvidence] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "uptime_s": self.uptime_s,
            "connections": self.connections,
            "driver": self.driver,
            "gpus": list(self.gpus),
            "watchdog": self.watchdog.to_dict(),
            "applied": {gpu: state.to_dict() for gpu, state in self.applied.items()},
            "runtime_evidence": {gpu: evidence.to_dict() for gpu, evidence in self.runtime_evidence.items()},
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "DaemonStatus":
        _require_keys(d, ("uptime_s", "connections", "driver", "gpus", "watchdog", "applied"), cls.__name__)
        return cls(
            uptime_s=d["uptime_s"],
            connections=d["connections"],
            driver=d["driver"],
            gpus=list(d["gpus"]),
            watchdog=WatchdogState.from_dict(d["watchdog"]),
            applied={gpu: GpuState.from_dict(state) for gpu, state in d["applied"].items()},
            runtime_evidence={gpu: RuntimeEvidence.from_dict(evidence) for gpu, evidence in d.get("runtime_evidence", {}).items()},
        )


# ---------------------------------------------------------------------------
# Message helpers
# ---------------------------------------------------------------------------

JSONRPC_VERSION = "2.0"


def make_request(method: str, params: dict[str, Any] | None, id: int | str) -> dict[str, Any]:
    """Build a JSON-RPC request (expects a response)."""
    if id is None:
        raise ValueError("make_request() requires a non-null id; use make_notification() for id-less messages")
    return {
        "jsonrpc": JSONRPC_VERSION,
        "method": method,
        "params": params if params is not None else {},
        "id": id,
    }


def make_notification(method: str, params: dict[str, Any] | None) -> dict[str, Any]:
    """Build a JSON-RPC notification (no id, no response expected)."""
    return {
        "jsonrpc": JSONRPC_VERSION,
        "method": method,
        "params": params if params is not None else {},
    }


def make_result(id: int | str, result: Any) -> dict[str, Any]:
    """Build a successful JSON-RPC response."""
    return {"jsonrpc": JSONRPC_VERSION, "id": id, "result": result}


def make_error(id: int | str | None, error: JsonRpcError) -> dict[str, Any]:
    """Build a JSON-RPC error response. `id` is None when the failing request
    could not even be parsed enough to recover an id."""
    return {"jsonrpc": JSONRPC_VERSION, "id": id, "error": error.to_dict()}


def is_notification(msg: dict[str, Any]) -> bool:
    """True if a decoded message has no 'id' key (a notification)."""
    return "id" not in msg


def is_error(msg: dict[str, Any]) -> bool:
    """True if a decoded message is a JSON-RPC error response."""
    return "error" in msg


# ---------------------------------------------------------------------------
# Endpoint resolution (docs/PROTOCOL.md endpoint table)
# ---------------------------------------------------------------------------


def _current_platform() -> str:
    system = _platform.system()
    if system == "Windows":
        return "windows"
    return "linux"


def resolve_endpoint(mock: bool) -> str:
    """Resolve the IPC endpoint for this platform.

    Linux: UNIX socket path.
      - production: /run/tunerd/tunerd.sock
      - dev/--mock: $XDG_RUNTIME_DIR/tunerd.sock, falling back to
        <tempdir>/tunerd-<uid>/tunerd.sock when XDG_RUNTIME_DIR is unset.
    Windows: named pipe path.
      - production: \\\\.\\pipe\\tunerd
      - dev/--mock: \\\\.\\pipe\\tunerd-<username>
    """
    system = _current_platform()
    if system == "windows":
        if mock:
            username = os.environ.get("USERNAME") or os.environ.get("USER") or "user"
            return rf"\\.\pipe\tunerd-{username}"
        return r"\\.\pipe\tunerd"

    # linux
    if not mock:
        return "/run/tunerd/tunerd.sock"
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        return os.path.join(runtime_dir, "tunerd.sock")
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return os.path.join(tempfile.gettempdir(), f"tunerd-{uid}", "tunerd.sock")

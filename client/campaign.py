"""Versioned, immutable evidence records for AI tuning campaigns.

This module deliberately contains no daemon mutations.  It is the durable
boundary between a measurement run and later review/adoption work.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Iterator, Mapping

from shared import safety


CAMPAIGN_SCHEMA_VERSION = 1


class FrozenMapping(Mapping[str, Any]):
    """A recursively frozen JSON object with read-only attribute access.

    Campaign evidence remains JSON-shaped for durable storage, while the
    attribute form keeps a proposed profile convenient for review code.
    """

    def __init__(self, values: Mapping[str, Any]):
        object.__setattr__(self, "_values", {str(key): _freeze(item) for key, item in values.items()})

    def __setattr__(self, _name: str, _value: Any) -> None:
        raise TypeError("campaign evidence is immutable")

    def __getitem__(self, key: str) -> Any:
        return self._values[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __getattr__(self, name: str) -> Any:
        try:
            return self._values[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _finite(name: str, value: float, *, positive: bool = False, nonnegative: bool = False) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    if positive and value <= 0:
        raise ValueError(f"{name} must be > 0")
    if nonnegative and value < 0:
        raise ValueError(f"{name} must be >= 0")


def _freeze(value: Any) -> Any:
    """Make JSON-shaped input recursively immutable without losing zeros."""
    if isinstance(value, Mapping):
        return FrozenMapping(value)
    if isinstance(value, list) or isinstance(value, tuple):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("campaign values must be finite")
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"campaign values must be JSON-safe, not {type(value).__name__}")


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


@dataclass(frozen=True)
class CampaignSpec:
    name: str
    warmup_s: float
    duration_s: float
    cooldown_s: float
    repeats: int
    randomise_order: bool
    max_junction_c: float

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("name must be a non-empty string")
        for field_name in ("warmup_s", "duration_s", "cooldown_s"):
            _finite(field_name, getattr(self, field_name), positive=field_name == "duration_s", nonnegative=field_name != "duration_s")
        if isinstance(self.repeats, bool) or not isinstance(self.repeats, int) or self.repeats < 1:
            raise ValueError("repeats must be >= 1")
        _finite("max_junction_c", self.max_junction_c, positive=True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "warmup_s": self.warmup_s, "duration_s": self.duration_s,
            "cooldown_s": self.cooldown_s, "repeats": self.repeats,
            "randomise_order": self.randomise_order, "max_junction_c": self.max_junction_c,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "CampaignSpec":
        return cls(**{key: value[key] for key in ("name", "warmup_s", "duration_s", "cooldown_s", "repeats", "randomise_order", "max_junction_c")})


AI_SOAK_PRESET = CampaignSpec(
    name="AI soak", warmup_s=15.0, duration_s=60.0, cooldown_s=15.0,
    repeats=3, randomise_order=True,
    max_junction_c=float(safety.THERMAL_EMERGENCY_JUNCTION_C - 5),
)


@dataclass(frozen=True)
class CampaignSample:
    index: int
    voltage_offset_mv: int
    repeat_index: int
    stable: bool
    complete: bool
    mean_power_w: float | None
    max_junction_c: float | None
    mean_gfx_clock_mhz: float | None = None
    mean_busy_pct: float | None = None
    memory_used_mb: float | None = None
    memory_headroom_mb: float | None = None
    tokens_per_s: float | None = None
    prompt_tokens_per_s: float | None = None
    tokens_per_joule: float | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "CampaignSample":
        return cls(**{name: value.get(name) for name in cls.__dataclass_fields__})


@dataclass(frozen=True)
class RestoreOutcome:
    attempted: bool
    confirmed: bool
    profile: str | None
    reason: str | None

    def __post_init__(self) -> None:
        if self.confirmed and not self.attempted:
            raise ValueError("a restore cannot be confirmed before it is attempted")

    def to_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "RestoreOutcome":
        return cls(**{name: value.get(name) for name in cls.__dataclass_fields__})


@dataclass(frozen=True)
class CampaignRecord:
    schema_version: int
    id: str
    spec: CampaignSpec
    workload: Mapping[str, Any]
    hardware: Mapping[str, Any]
    driver: Mapping[str, Any]
    profile_inputs: Mapping[str, Any]
    randomized_order: tuple[int, ...] | list[int]
    seed: int | None
    samples: tuple[CampaignSample, ...] | list[CampaignSample]
    errors: tuple[str, ...] | list[str]
    outcome: str
    restore: RestoreOutcome
    started_at: str
    finished_at: str | None
    pre_campaign_state: Mapping[str, Any] = field(default_factory=dict)
    temperatures: Mapping[str, Any] = field(default_factory=dict)
    power: Mapping[str, Any] = field(default_factory=dict)
    clocks: Mapping[str, Any] = field(default_factory=dict)
    memory: Mapping[str, Any] = field(default_factory=dict)
    throughput: Mapping[str, Any] = field(default_factory=dict)
    analysis: Mapping[str, Any] = field(default_factory=dict)
    proposed_profile: Mapping[str, Any] | None = None
    adoption: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.schema_version != CAMPAIGN_SCHEMA_VERSION:
            if self.schema_version > CAMPAIGN_SCHEMA_VERSION:
                raise ValueError(f"future campaign schema {self.schema_version} is unsupported")
            raise ValueError(f"unsupported campaign schema {self.schema_version}")
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("id must be a non-empty string")
        if not isinstance(self.spec, CampaignSpec) or not isinstance(self.restore, RestoreOutcome):
            raise TypeError("spec and restore must be campaign records")
        for name in ("workload", "hardware", "driver", "profile_inputs", "pre_campaign_state", "temperatures", "power", "clocks", "memory", "throughput", "analysis"):
            object.__setattr__(self, name, _freeze(getattr(self, name)))
        for name in ("proposed_profile", "adoption"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _freeze(value))
        object.__setattr__(self, "randomized_order", tuple(self.randomized_order))
        object.__setattr__(self, "samples", tuple(self.samples))
        object.__setattr__(self, "errors", tuple(self.errors))
        if any(not isinstance(sample, CampaignSample) for sample in self.samples):
            raise TypeError("samples must be CampaignSample instances")
        if self.outcome not in {"completed", "aborted", "failed"}:
            raise ValueError("outcome must be completed, aborted, or failed")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version, "id": self.id, "spec": self.spec.to_dict(),
            "workload": _thaw(self.workload), "hardware": _thaw(self.hardware), "driver": _thaw(self.driver),
            "profile_inputs": _thaw(self.profile_inputs), "randomized_order": list(self.randomized_order),
            "seed": self.seed, "samples": [sample.to_dict() for sample in self.samples],
            "errors": list(self.errors), "outcome": self.outcome, "restore": self.restore.to_dict(),
            "started_at": self.started_at, "finished_at": self.finished_at,
            "pre_campaign_state": _thaw(self.pre_campaign_state), "temperatures": _thaw(self.temperatures),
            "power": _thaw(self.power), "clocks": _thaw(self.clocks), "memory": _thaw(self.memory),
            "throughput": _thaw(self.throughput), "analysis": _thaw(self.analysis),
            "proposed_profile": _thaw(self.proposed_profile), "adoption": _thaw(self.adoption),
        }

    @property
    def rejected_samples(self) -> Mapping[int, str]:
        """Per-offset reasons excluded samples could not influence analysis."""
        raw = self.analysis.get("rejected_samples", {})
        if not isinstance(raw, Mapping):
            return FrozenMapping({})
        return MappingProxyType({int(offset): reason for offset, reason in raw.items()})

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "CampaignRecord":
        version = value.get("schema_version")
        if not isinstance(version, int):
            raise ValueError("campaign schema_version must be an integer")
        if version > CAMPAIGN_SCHEMA_VERSION:
            raise ValueError(f"future campaign schema {version} is unsupported")
        if version != CAMPAIGN_SCHEMA_VERSION:
            raise ValueError(f"unsupported campaign schema {version}")
        data = dict(value)
        data["spec"] = CampaignSpec.from_dict(data["spec"])
        data["restore"] = RestoreOutcome.from_dict(data["restore"])
        data["samples"] = tuple(CampaignSample.from_dict(item) for item in data.get("samples", ()))
        return cls(**data)


def save_campaign(record: CampaignRecord, directory: str) -> str:
    """Atomically persist a schema-checked campaign and return its pathname."""
    if not isinstance(record, CampaignRecord):
        raise TypeError("record must be a CampaignRecord")
    os.makedirs(directory, exist_ok=True)
    safe_id = "".join(char if char.isalnum() or char in "-_" else "-" for char in record.id)
    path = os.path.join(directory, f"campaign-{safe_id}.json")
    fd, temporary = tempfile.mkstemp(prefix=f".{safe_id}-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record.to_dict(), handle, indent=2, sort_keys=True, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    return path


def load_campaign(path: str) -> CampaignRecord:
    """Load a supported campaign schema; future records deliberately fail closed."""
    with open(path, encoding="utf-8") as handle:
        raw = json.load(handle)
    if not isinstance(raw, Mapping):
        raise ValueError("campaign record must be a JSON object")
    return CampaignRecord.from_dict(raw)


def _sample_step(sample: CampaignSample) -> dict[str, Any]:
    """Adapt one complete sample to the existing pure sweep interfaces."""
    efficiency: float | None = None
    if sample.mean_power_w not in (None, 0) and sample.mean_gfx_clock_mhz is not None and sample.mean_busy_pct is not None:
        efficiency = sample.mean_gfx_clock_mhz * sample.mean_busy_pct / sample.mean_power_w
    return {
        "index": sample.index,
        "voltage_offset_mv": sample.voltage_offset_mv,
        "stable": True,
        "mean_power_w": sample.mean_power_w,
        "tokens_per_joule": sample.tokens_per_joule,
        "efficiency": efficiency,
    }


def _campaign_source(record: CampaignRecord) -> str:
    return f"campaign-{record.id}.json"


def finalise_campaign(record: CampaignRecord) -> CampaignRecord:
    """Derive immutable analysis and a review-only evidence profile.

    Only complete, stable samples below the campaign's thermal bound reach
    the established sweep analysis/profile builders. This function has no
    daemon interaction and deliberately leaves ``adoption`` untouched.
    """
    if not isinstance(record, CampaignRecord):
        raise TypeError("record must be a CampaignRecord")

    valid_steps: list[dict[str, Any]] = []
    rejected: dict[int, str] = {}
    for sample in record.samples:
        if not sample.complete:
            rejected[sample.voltage_offset_mv] = "incomplete"
        elif not sample.stable:
            rejected[sample.voltage_offset_mv] = "unstable"
        elif sample.max_junction_c is None or sample.max_junction_c > record.spec.max_junction_c:
            rejected[sample.voltage_offset_mv] = "thermal limit"
        else:
            valid_steps.append(_sample_step(sample))

    # Local imports preserve campaign.py as a durable-data module at import
    # time and make the existing pure helpers the sole selection path.
    from client.analysis import analyse_sweep
    from shared.profiles import profile_from_sweep_steps
    from shared.protocol import ProfileProvenance

    cap_w = record.profile_inputs.get("power_cap_w")
    verdict = analyse_sweep(valid_steps, cap_w=cap_w)
    analysis = verdict.to_dict()
    analysis["rejected_samples"] = rejected
    analysis["accepted_samples"] = len(valid_steps)

    hardware_identity = _thaw(record.hardware)
    workload_identity = _thaw(record.workload)
    driver_identity = _thaw(record.driver)
    gpu = record.hardware.get("gpu") or record.hardware.get("id")
    # A partial run remains useful evidence, but never becomes a selectable
    # tuning proposal. The runner can confirm restoration only from daemon
    # read-back, so an unconfirmed restore also leaves analysis review-only.
    profile = None
    if record.outcome == "completed" and record.restore.confirmed:
        profile = profile_from_sweep_steps(
            valid_steps,
            gpu=str(gpu) if gpu is not None else None,
            source=_campaign_source(record),
            timestamp=record.finished_at or record.started_at,
            power_cap_w=cap_w if isinstance(cap_w, (int, float)) and not isinstance(cap_w, bool) else None,
        )
    proposal: dict[str, Any] | None = None
    if profile is not None and profile.provenance is not None:
        identity_note = (
            f"campaign identity workload={json.dumps(workload_identity, sort_keys=True)}; "
            f"hardware={json.dumps(hardware_identity, sort_keys=True)}; "
            f"driver={json.dumps(driver_identity, sort_keys=True)}"
        )
        profile.provenance = ProfileProvenance(
            source=profile.provenance.source,
            timestamp=profile.provenance.timestamp,
            score_key=profile.provenance.score_key,
            score_value=profile.provenance.score_value,
            note=f"{profile.provenance.note}; {identity_note}",
        )
        proposal = profile.to_dict()

    # Re-apply history is observed evidence the runner captured from the
    # daemon; recomputing analysis must not erase it. Absent stays absent —
    # the report renders that as unavailable, never as "nothing re-applied".
    if "reapply_history" in record.analysis:
        analysis["reapply_history"] = record.analysis["reapply_history"]

    data = record.to_dict()
    data["analysis"] = analysis
    data["proposed_profile"] = proposal
    return CampaignRecord.from_dict(data)

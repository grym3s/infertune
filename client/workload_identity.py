"""Immutable, hardware-free identity for a discovered AI workload."""

from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass
from typing import Literal

from shared.evidence import EvidenceDatum


GpuConfidence = Literal["verified", "inferred", "unavailable"]
ModelFileState = Literal["present", "missing", "unreadable", "unmounted", "unavailable"]
_GPU_CONFIDENCES = frozenset(("verified", "inferred", "unavailable"))
_MODEL_FILE_STATES = frozenset(("present", "missing", "unreadable", "unmounted", "unavailable"))


@dataclass(frozen=True)
class ProcessIdentity:
    """The local listener process, or a reason it could not be identified."""

    pid: int | None
    command: str | None
    executable: str | None
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.pid is not None and (isinstance(self.pid, bool) or self.pid <= 0):
            raise ValueError("pid must be a positive integer when available")
        if (self.pid is None or self.command is None or self.executable is None) and not _has_reason(
            self.reason
        ):
            raise ValueError("partial or unavailable process identity requires a reason")

    def to_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class ModelFileEvidence:
    """Read-only evidence about the model's backing file and mount."""

    path: str | None
    state: ModelFileState
    mountpoint: str | None
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.state not in _MODEL_FILE_STATES:
            raise ValueError(f"state must be one of {sorted(_MODEL_FILE_STATES)}")
        if self.state == "present" and not _has_text(self.path):
            raise ValueError("present model file evidence requires a path")
        if self.state != "present" and not _has_reason(self.reason):
            raise ValueError("non-present model file evidence requires a reason")

    def to_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class GpuCorrelation:
    """The evidence-backed relationship between a workload and one GPU."""

    gpu: str | None
    confidence: GpuConfidence
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.confidence not in _GPU_CONFIDENCES:
            raise ValueError(f"confidence must be one of {sorted(_GPU_CONFIDENCES)}")
        if self.confidence == "verified" and not _has_text(self.gpu):
            raise ValueError("verified GPU correlation requires a GPU")
        if self.confidence != "verified" and not _has_reason(self.reason):
            raise ValueError("non-verified GPU correlation requires a reason")

    def to_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class WorkloadIdentity:
    """One discovered server expressed as facts suitable for selection and export."""

    endpoint: str
    adapter: str
    server_kind: str
    model_ids: tuple[str, ...]
    context: EvidenceDatum
    slots: EvidenceDatum
    process: EvidenceDatum
    gpu: GpuCorrelation
    model_file: ModelFileEvidence
    observed_at: float

    def __post_init__(self) -> None:
        for name, value in (
            ("endpoint", self.endpoint),
            ("adapter", self.adapter),
            ("server_kind", self.server_kind),
        ):
            if not _has_text(value):
                raise ValueError(f"{name} must be a non-empty string")
        if any(not _has_text(model_id) for model_id in self.model_ids):
            raise ValueError("model_ids must contain non-empty strings")
        if not isinstance(self.context, EvidenceDatum) or not isinstance(self.slots, EvidenceDatum):
            raise TypeError("context and slots must be EvidenceDatum instances")
        if not isinstance(self.process, EvidenceDatum):
            raise TypeError("process must be an EvidenceDatum instance")
        if not isinstance(self.gpu, GpuCorrelation) or not isinstance(self.model_file, ModelFileEvidence):
            raise TypeError("gpu and model_file must be workload evidence instances")
        _validate_timestamp(self.observed_at)

    def to_dict(self) -> dict[str, object]:
        return {
            "endpoint": self.endpoint,
            "adapter": self.adapter,
            "server_kind": self.server_kind,
            "model_ids": list(self.model_ids),
            "context": self.context.to_dict(),
            "slots": self.slots.to_dict(),
            "process": _serialise(self.process),
            "gpu": self.gpu.to_dict(),
            "model_file": self.model_file.to_dict(),
            "observed_at": self.observed_at,
        }


@dataclass(frozen=True)
class WorkloadSelection:
    """A user's selected identity and the exact throughput adapter specification."""

    identity: WorkloadIdentity
    throughput_spec: str

    def __post_init__(self) -> None:
        if not isinstance(self.identity, WorkloadIdentity):
            raise TypeError("identity must be a WorkloadIdentity instance")
        if not _has_text(self.throughput_spec):
            raise ValueError("throughput_spec must be a non-empty string")

    def to_dict(self) -> dict[str, object]:
        return {"identity": self.identity.to_dict(), "throughput_spec": self.throughput_spec}


def _serialise(value: object) -> object:
    if isinstance(value, EvidenceDatum):
        return value.to_dict()
    if isinstance(value, ProcessIdentity):
        return value.to_dict()
    return value


def _has_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _has_reason(value: str | None) -> bool:
    return _has_text(value)


def _validate_timestamp(value: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("observed_at timestamp must be a finite number")

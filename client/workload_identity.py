"""Immutable, hardware-free identity for a discovered AI workload."""

from __future__ import annotations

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
        if self.pid is not None and (
            isinstance(self.pid, bool) or not isinstance(self.pid, int) or self.pid <= 0
        ):
            raise ValueError("pid must be a positive integer when available")
        for name, value in (("command", self.command), ("executable", self.executable)):
            if value is not None and not _has_text(value):
                raise ValueError(f"{name} must be a non-empty string when provided")
        if self.reason is not None and not _has_reason(self.reason):
            raise ValueError("reason must be a non-empty string when provided")
        if self.pid is not None and (not _has_text(self.command) or not _has_text(self.executable)):
            raise ValueError("available process identity requires command and executable")
        if self.pid is not None and self.reason is not None:
            raise ValueError("available process identity requires no reason")
        if self.pid is None and not _has_reason(self.reason):
            raise ValueError("partial or unavailable process identity requires a reason")

    def to_dict(self) -> dict[str, object]:
        return {"pid": self.pid, "command": self.command, "executable": self.executable, "reason": self.reason}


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
        if self.path is not None and not _has_text(self.path):
            raise ValueError("path must be a non-empty string when provided")
        if self.mountpoint is not None and not _has_text(self.mountpoint):
            raise ValueError("mountpoint must be a non-empty string when provided")
        if self.state == "present" and (not _has_text(self.path) or not _has_text(self.mountpoint) or self.reason is not None):
            raise ValueError("present model file evidence requires path and mountpoint with no reason")
        if self.state != "present" and not _has_reason(self.reason):
            raise ValueError("non-present model file evidence requires a reason")

    def to_dict(self) -> dict[str, object]:
        return {"path": self.path, "state": self.state, "mountpoint": self.mountpoint, "reason": self.reason}


@dataclass(frozen=True)
class GpuCorrelation:
    """The evidence-backed relationship between a workload and one GPU."""

    gpu: str | None
    confidence: GpuConfidence
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.confidence not in _GPU_CONFIDENCES:
            raise ValueError(f"confidence must be one of {sorted(_GPU_CONFIDENCES)}")
        if self.gpu is not None and not _has_text(self.gpu):
            raise ValueError("gpu must be a non-empty string when provided")
        if self.confidence == "verified":
            if not _has_text(self.gpu) or self.reason is not None:
                raise ValueError("verified GPU correlation requires a GPU and no reason")
        elif self.confidence == "inferred":
            if not _has_text(self.gpu) or not _has_reason(self.reason):
                raise ValueError("inferred GPU correlation requires a GPU and a reason")
        elif self.gpu is not None or not _has_reason(self.reason):
            raise ValueError("unavailable GPU correlation requires no GPU and a reason")

    def to_dict(self) -> dict[str, object]:
        return {"gpu": self.gpu, "confidence": self.confidence, "reason": self.reason}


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
        if isinstance(self.model_ids, list):
            object.__setattr__(self, "model_ids", tuple(self.model_ids))
        elif not isinstance(self.model_ids, tuple):
            raise TypeError("model_ids must be a tuple or list")
        if any(not _has_text(model_id) for model_id in self.model_ids):
            raise ValueError("model_ids must contain non-empty strings")
        if not isinstance(self.context, EvidenceDatum) or not isinstance(self.slots, EvidenceDatum):
            raise TypeError("context and slots must be EvidenceDatum instances")
        if not isinstance(self.process, EvidenceDatum):
            raise TypeError("process must be an EvidenceDatum instance")
        if self.process.value is not None and not isinstance(self.process.value, ProcessIdentity):
            raise TypeError("process evidence value must be a ProcessIdentity")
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

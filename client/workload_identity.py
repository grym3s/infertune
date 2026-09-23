"""Immutable, hardware-free identity for a discovered AI workload."""

from __future__ import annotations

import math
import os
from urllib.parse import urlsplit
from dataclasses import dataclass
from typing import Literal

from shared.evidence import EvidenceDatum
from .discovery import ListeningEndpoint, is_loopback_address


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


def find_listener_process(
    endpoint: ListeningEndpoint, *, proc_root: str = "/proc", now: float = 0.0,
    max_pids: int = 4096, max_fds_per_process: int = 4096,
) -> EvidenceDatum:
    """Correlate a *loopback* listener inode to process fd links, read-only."""
    for name, value in (("max_pids", max_pids), ("max_fds_per_process", max_fds_per_process)):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"{name} must be a positive integer")
    if not is_loopback_address(endpoint.address):
        return EvidenceDatum.unavailable(
            source="procfs", reason="endpoint is not a local loopback listener", at=now
        )
    if endpoint.inode is None:
        return EvidenceDatum.unavailable(source="procfs", reason="listener inode was not available", at=now)
    try:
        entries = os.listdir(proc_root)
    except OSError as exc:
        return EvidenceDatum.unavailable(
            source="procfs",
            reason=f"proc root unreadable: {exc.strerror or exc.__class__.__name__}",
            at=now,
        )
    matches: list[int] = []
    unreadable: list[str] = []
    target = f"socket:[{endpoint.inode}]"
    names = sorted((entry for entry in entries if entry.isdecimal()), key=int)
    truncated = len(names) > max_pids
    for name in names[:max_pids]:
        fd_dir = os.path.join(proc_root, name, "fd")
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            unreadable.append(name)
            continue
        if len(fds) > max_fds_per_process:
            unreadable.append(name)
        for fd in sorted(fds)[:max_fds_per_process]:
            try:
                if os.readlink(os.path.join(fd_dir, fd)) == target:
                    matches.append(int(name)); break
            except OSError:
                unreadable.append(name)
    if len(matches) != 1:
        if len(matches) > 1:
            return EvidenceDatum.partial(
                None, source="procfs",
                reason=f"listener inode matched multiple processes: {', '.join(map(str, matches))}", at=now,
            )
        if unreadable or truncated:
            return EvidenceDatum.partial(
                None, source="procfs",
                reason=(f"process fd tree unreadable: {', '.join(sorted(set(unreadable)))}"
                        + ("; pid scan truncated" if truncated else "")), at=now,
            )
        return EvidenceDatum.unavailable(source="procfs", reason="no process held the listener inode", at=now)
    pid = matches[0]
    try:
        raw = open(os.path.join(proc_root, str(pid), "cmdline"), "rb").read()
    except OSError as exc:
        return EvidenceDatum.partial(
            None, source="procfs",
            reason=f"matched process cmdline unreadable: {exc.strerror or exc.__class__.__name__}", at=now,
        )
    try:
        executable = os.readlink(os.path.join(proc_root, str(pid), "exe"))
    except OSError as exc:
        return EvidenceDatum.partial(
            None, source="procfs",
            reason=f"matched process executable unreadable: {exc.strerror or exc.__class__.__name__}", at=now,
        )
    command = " ".join(part.decode("utf-8", "replace") for part in raw.split(b"\0") if part).strip()
    if not command or not executable:
        return EvidenceDatum.partial(None, source="procfs", reason="matched process did not expose command or executable", at=now)
    identity = ProcessIdentity(pid=pid, command=command, executable=executable)
    if unreadable or truncated:
        details = []
        if unreadable:
            details.append(f"process fd tree unreadable: {', '.join(sorted(set(unreadable), key=int))}")
        if truncated:
            details.append("pid scan truncated")
        return EvidenceDatum.partial(identity, source="procfs", reason="; ".join(details), at=now)
    return EvidenceDatum.available(identity, source="procfs", at=now)


def _unescape_mount(value: str) -> str:
    return value.replace("\\040", " ").replace("\\011", "\t").replace("\\012", "\n").replace("\\134", "\\")


def inspect_model_path(
    path: str | None, *, mountinfo_path: str = "/proc/self/mountinfo", stat_fn=os.stat,
    now: float = 0.0, expected_mountpoint: str | None = None,
) -> ModelFileEvidence:
    if not _has_text(path):
        return ModelFileEvidence(path=None, state="unavailable", mountpoint=None, reason="server did not report a model path")
    try:
        lines = open(mountinfo_path, encoding="utf-8", errors="replace").read().splitlines()
    except OSError as exc:
        return ModelFileEvidence(path=path, state="unavailable", mountpoint=None, reason=f"mountinfo unreadable: {exc.strerror or exc.__class__.__name__}")
    mounts: list[str] = []
    for line in lines:
        fields = line.split()
        if len(fields) >= 5 and " - " in line:
            mounts.append(_unescape_mount(fields[4]))
    normalized = os.path.normpath(path)
    if expected_mountpoint is not None:
        expected_mountpoint = os.path.normpath(expected_mountpoint)
        if not (normalized == expected_mountpoint or normalized.startswith(expected_mountpoint.rstrip("/") + "/")):
            return ModelFileEvidence(path=path, state="unavailable", mountpoint=None, reason="expected mountpoint does not cover model path")
        if expected_mountpoint not in mounts:
            return ModelFileEvidence(path=path, state="unmounted", mountpoint=expected_mountpoint, reason="expected mountpoint is absent")
    candidates = [mount for mount in mounts if normalized == mount or normalized.startswith(mount.rstrip("/") + "/") or mount == "/"]
    if not candidates:
        return ModelFileEvidence(path=path, state="unmounted", mountpoint=None, reason="no mount entry covers model path")
    mountpoint = max(candidates, key=len)
    try:
        stat_fn(path)
    except FileNotFoundError:
        return ModelFileEvidence(path=path, state="missing", mountpoint=mountpoint, reason="model path does not exist")
    except PermissionError:
        return ModelFileEvidence(path=path, state="unreadable", mountpoint=mountpoint, reason="model path is unreadable")
    except OSError as exc:
        return ModelFileEvidence(path=path, state="unreadable", mountpoint=mountpoint, reason=f"model path unavailable: {exc.strerror or exc.__class__.__name__}")
    return ModelFileEvidence(path=path, state="present", mountpoint=mountpoint)


def build_workload_identity(
    server: object, endpoint: ListeningEndpoint, *, proc_root: str = "/proc",
    mountinfo_path: str = "/proc/self/mountinfo", daemon_status: object = None,
    now: float = 0.0, model_path_mapping: dict[str, str] | None = None,
    mountpoint_mapping: dict[str, str] | None = None,
) -> WorkloadIdentity:
    """Build immutable evidence without guessing paths, PIDs, or GPUs."""
    base_url = str(getattr(server, "base_url", endpoint.base_url))
    model_ids = tuple(getattr(server, "model_ids", ()) or ())
    path = getattr(server, "model_path", None)
    if path is None and model_path_mapping:
        path = model_path_mapping.get(base_url)
    process = _bound_process(server, endpoint, proc_root, now)
    context_value = getattr(server, "n_ctx", None)
    context = EvidenceDatum.available(context_value, source="server", at=now) if isinstance(context_value, int) else EvidenceDatum.unavailable(source="server", reason="context not reported", at=now)
    slots_value = getattr(server, "slots_total", None)
    slots = EvidenceDatum.available(slots_value, source="server", at=now) if isinstance(slots_value, int) else EvidenceDatum.unavailable(source="server", reason="slot count not reported", at=now)
    gpu = GpuCorrelation(gpu=None, confidence="unavailable", reason="daemon did not provide per-GPU process correlation")
    if isinstance(daemon_status, dict) and isinstance(process.value, ProcessIdentity):
        matches = []
        runtime = daemon_status.get("runtime_evidence")
        for gpu_name, evidence in (runtime.items() if isinstance(runtime, dict) else ()):
            if isinstance(evidence, dict) and process.value.pid in evidence.get("pids", evidence.get("processes", ())):
                matches.append(str(gpu_name))
        if len(matches) == 1:
            gpu = GpuCorrelation(gpu=matches[0], confidence="verified")
        elif len(matches) > 1:
            gpu = GpuCorrelation(gpu=None, confidence="unavailable", reason="process is reported against multiple GPUs")
        elif not matches:
            gpus = daemon_status.get("gpus")
            if isinstance(gpus, list) and len(gpus) == 1:
                gpu = GpuCorrelation(gpu=str(gpus[0]), confidence="inferred", reason="only reported GPU is not a verified process link")
    expected = mountpoint_mapping.get(base_url) if mountpoint_mapping else None
    return WorkloadIdentity(endpoint=base_url, adapter=f"{getattr(server, 'kind', 'server')}:{base_url}", server_kind=str(getattr(server, "kind", "unknown")), model_ids=model_ids, context=context, slots=slots, process=process, gpu=gpu, model_file=inspect_model_path(path, mountinfo_path=mountinfo_path, now=now, expected_mountpoint=expected), observed_at=now)


def _bound_process(server: object, endpoint: ListeningEndpoint, proc_root: str, now: float) -> EvidenceDatum:
    try:
        parts = urlsplit(str(getattr(server, "base_url", endpoint.base_url)))
        host = parts.hostname
        if parts.scheme not in ("http", "https"):
            raise ValueError("unsupported URL scheme")
        port = parts.port or (80 if parts.scheme == "http" else 443)
    except ValueError:
        host = port = None
    host_is_loopback = host == "localhost" or (host is not None and is_loopback_address(host))
    if host is None or port != endpoint.port or not host_is_loopback or not is_loopback_address(endpoint.address):
        return EvidenceDatum.unavailable(source="procfs", reason="server URL does not match local listener endpoint", at=now)
    return find_listener_process(endpoint, proc_root=proc_root, now=now)

"""Contracts for truthful, serialisable AI workload observations."""

from __future__ import annotations

import json
from dataclasses import dataclass

import pytest

from client.workload_identity import (
    GpuCorrelation,
    ModelFileEvidence,
    ProcessIdentity,
    WorkloadIdentity,
    WorkloadSelection,
)
from shared.evidence import EvidenceDatum


@dataclass(frozen=True)
class _FrozenMutableWrapper:
    values: list[str]

    def to_dict(self) -> dict[str, object]:
        return {"values": list(self.values)}


def test_evidence_keeps_unavailable_distinct_from_zero():
    missing = EvidenceDatum.unavailable(source="procfs", reason="permission denied", at=10.0)
    blocked = EvidenceDatum.blocked(source="filesystem", reason="mount not available", at=10.5)
    measured = EvidenceDatum.available(0, source="daemon", at=11.0)

    assert missing.to_dict()["value"] is None
    assert missing.to_dict()["availability"] == "unavailable"
    assert blocked.to_dict()["availability"] == "blocked"
    assert blocked.to_dict()["reason"] == "mount not available"
    assert measured.to_dict()["value"] == 0
    assert measured.to_dict()["availability"] == "available"


@pytest.mark.parametrize("availability", ("partial", "unavailable", "blocked", "stale"))
def test_non_available_evidence_requires_a_reason(availability):
    with pytest.raises(ValueError, match="reason"):
        EvidenceDatum(value=None, availability=availability, source="procfs", observed_at=1.0)


def test_evidence_rejects_invalid_source_timestamp_and_availability():
    with pytest.raises(ValueError, match="source"):
        EvidenceDatum.available(1, source="", at=1.0)
    with pytest.raises(ValueError, match="timestamp"):
        EvidenceDatum.available(1, source="procfs", at=float("nan"))
    with pytest.raises(ValueError, match="availability"):
        EvidenceDatum(value=1, availability="guessed", source="procfs", observed_at=1.0)
    with pytest.raises(ValueError, match="finite"):
        EvidenceDatum.available(float("inf"), source="procfs", at=1.0)


@pytest.mark.parametrize(
    ("value", "availability", "reason"),
    (
        (None, "available", None),
        (1, "available", "contradiction"),
        (1, "unavailable", "not sampled"),
        (1, "blocked", "permission denied"),
    ),
)
def test_evidence_rejects_contradictory_direct_construction(value, availability, reason):
    with pytest.raises(ValueError):
        EvidenceDatum(value=value, availability=availability, source="procfs", observed_at=1.0, reason=reason)


@pytest.mark.parametrize("value", (["mutable"], {"mutable": True}, {"mutable"}))
def test_evidence_rejects_mutable_values(value):
    with pytest.raises(TypeError, match="immutable"):
        EvidenceDatum.available(value, source="procfs", at=1.0)


def test_evidence_rejects_frozen_wrapper_with_mutable_field_before_it_can_change():
    wrapper = _FrozenMutableWrapper(values=["model-a"])

    with pytest.raises(TypeError, match="immutable"):
        EvidenceDatum.available(wrapper, source="procfs", at=1.0)

    wrapper.values.append("model-b")
    assert wrapper.values == ["model-a", "model-b"]


def test_evidence_serializes_tuples_and_frozen_typed_values_as_json():
    process = ProcessIdentity(pid=123, command="server", executable="/usr/bin/server")
    evidence = EvidenceDatum.available(("model", process), source="procfs", at=1.0)

    assert evidence.to_dict()["value"] == ["model", process.to_dict()]
    json.dumps(evidence.to_dict())


def test_workload_identity_requires_reason_for_non_verified_gpu():
    with pytest.raises(ValueError, match="reason"):
        GpuCorrelation(gpu=None, confidence="unavailable", reason="")


@pytest.mark.parametrize(
    ("pid", "command", "executable"),
    ((True, "server", "/usr/bin/server"), (1, "", "/usr/bin/server"), (1, "server", "")),
)
def test_available_process_identity_requires_positive_integer_and_text_fields(pid, command, executable):
    with pytest.raises(ValueError):
        ProcessIdentity(pid=pid, command=command, executable=executable)


@pytest.mark.parametrize("reason", ([], {"reason"}, object(), "contradiction"))
def test_pid_present_process_identity_rejects_any_reason(reason):
    with pytest.raises(ValueError, match="reason"):
        ProcessIdentity(pid=1, command="server", executable="/usr/bin/server", reason=reason)


def test_pid_present_process_identity_rejects_mutable_reason_before_it_can_change():
    reason: list[str] = []

    with pytest.raises(ValueError, match="reason"):
        ProcessIdentity(pid=1, command="server", executable="/usr/bin/server", reason=reason)

    reason.append("later mutation")
    assert reason == ["later mutation"]


@pytest.mark.parametrize("field", (["server"], {"command": "server"}, {"server"}, object()))
@pytest.mark.parametrize("name", ("command", "executable"))
def test_pid_absent_process_identity_rejects_non_text_known_fields(name, field):
    kwargs = {"command": None, "executable": None, name: field}
    with pytest.raises(ValueError, match=name):
        ProcessIdentity(pid=None, reason="procfs inaccessible", **kwargs)


def test_partial_process_identity_remains_json_safe_when_carried_by_workload_identity():
    process = ProcessIdentity(pid=None, command="server", executable=None, reason="pid unavailable")
    identity = WorkloadIdentity(
        endpoint="http://127.0.0.1:1248",
        adapter="vllm:http://127.0.0.1:1248",
        server_kind="openai-compatible",
        model_ids=("model-a",),
        context=EvidenceDatum.available(0, source="server", at=2.0),
        slots=EvidenceDatum.available(1, source="server", at=2.0),
        process=EvidenceDatum.available(process, source="procfs", at=2.0),
        gpu=GpuCorrelation(gpu="GPU 0", confidence="verified"),
        model_file=ModelFileEvidence(path="/models/a.gguf", state="present", mountpoint="/models"),
        observed_at=2.0,
    )

    assert identity.process.value is process
    json.dumps(identity.to_dict())


@pytest.mark.parametrize(
    ("path", "mountpoint"), (("/models/a.gguf", None), ("", "/mnt/models")))
def test_present_model_file_requires_path_and_mountpoint(path, mountpoint):
    with pytest.raises(ValueError):
        ModelFileEvidence(path=path, state="present", mountpoint=mountpoint)


@pytest.mark.parametrize(
    ("gpu", "confidence", "reason"),
    ((None, "verified", None), (None, "inferred", "heuristic"), ("GPU 0", "unavailable", "not correlated")),
)
def test_gpu_correlation_rejects_contradictory_pairs(gpu, confidence, reason):
    with pytest.raises(ValueError):
        GpuCorrelation(gpu=gpu, confidence=confidence, reason=reason)


def test_workload_identity_serializes_nested_objects_and_collections_as_json_lists():
    identity = WorkloadIdentity(
        endpoint="http://127.0.0.1:1248",
        adapter="vllm:http://127.0.0.1:1248",
        server_kind="openai-compatible",
        model_ids=("model-a", "model-b"),
        context=EvidenceDatum.available(0, source="server", at=2.0),
        slots=EvidenceDatum.partial(
            0, source="server", reason="slot detail unavailable", at=2.0
        ),
        process=EvidenceDatum.unavailable(
            source="procfs", reason="remote endpoint", at=2.0
        ),
        gpu=GpuCorrelation(gpu=None, confidence="unavailable", reason="no local process"),
        model_file=ModelFileEvidence(
            path=None, state="unavailable", mountpoint=None, reason="server did not report a path"
        ),
        observed_at=2.0,
    )
    selection = WorkloadSelection(identity=identity, throughput_spec="vllm:http://127.0.0.1:1248")

    payload = selection.to_dict()
    assert payload["identity"]["model_ids"] == ["model-a", "model-b"]
    assert payload["identity"]["context"]["value"] == 0
    assert payload["identity"]["slots"]["availability"] == "partial"
    assert payload["identity"]["process"]["reason"] == "remote endpoint"
    assert payload["throughput_spec"] == "vllm:http://127.0.0.1:1248"
    json.dumps(identity.to_dict())
    json.dumps(selection.to_dict())


def test_workload_identity_normalizes_list_model_ids_and_rejects_mutable_or_wrong_carried_values():
    identity = WorkloadIdentity(
        endpoint="http://127.0.0.1:1248",
        adapter="vllm:http://127.0.0.1:1248",
        server_kind="openai-compatible",
        model_ids=["model-a"],
        context=EvidenceDatum.available(0, source="server", at=2.0),
        slots=EvidenceDatum.available(1, source="server", at=2.0),
        process=EvidenceDatum.available(
            ProcessIdentity(pid=1, command="server", executable="/usr/bin/server"), source="procfs", at=2.0
        ),
        gpu=GpuCorrelation(gpu="GPU 0", confidence="verified"),
        model_file=ModelFileEvidence(path="/models/a.gguf", state="present", mountpoint="/models"),
        observed_at=2.0,
    )

    assert identity.model_ids == ("model-a",)
    with pytest.raises((TypeError, ValueError)):
        WorkloadIdentity(**{**identity.__dict__, "model_ids": "model-a"})
    with pytest.raises((TypeError, ValueError)):
        WorkloadIdentity(**{**identity.__dict__, "model_ids": {"model-a"}})
    with pytest.raises(TypeError, match="ProcessIdentity"):
        WorkloadIdentity(**{**identity.__dict__, "process": EvidenceDatum.available("server", source="procfs", at=2.0)})


@pytest.mark.parametrize("factory", (ProcessIdentity, ModelFileEvidence, GpuCorrelation))
def test_individual_identity_models_are_json_serializable(factory):
    values = {
        ProcessIdentity: dict(pid=1, command="server", executable="/usr/bin/server"),
        ModelFileEvidence: dict(path="/models/a.gguf", state="present", mountpoint="/models"),
        GpuCorrelation: dict(gpu="GPU 0", confidence="verified"),
    }
    json.dumps(factory(**values[factory]).to_dict())


@pytest.mark.parametrize("state", ("missing", "unreadable", "unmounted", "unavailable"))
def test_non_present_model_file_state_requires_a_reason(state):
    with pytest.raises(ValueError, match="reason"):
        ModelFileEvidence(path=None, state=state, mountpoint=None, reason="")


def test_process_identity_requires_reason_when_pid_is_unavailable():
    with pytest.raises(ValueError, match="reason"):
        ProcessIdentity(pid=None, command=None, executable=None, reason="")

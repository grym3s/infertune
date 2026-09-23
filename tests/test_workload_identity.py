"""Contracts for truthful, serialisable AI workload observations."""

from __future__ import annotations

import pytest

from client.workload_identity import (
    GpuCorrelation,
    ModelFileEvidence,
    ProcessIdentity,
    WorkloadIdentity,
    WorkloadSelection,
)
from shared.evidence import EvidenceDatum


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


def test_workload_identity_requires_reason_for_non_verified_gpu():
    with pytest.raises(ValueError, match="reason"):
        GpuCorrelation(gpu=None, confidence="unavailable", reason="")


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


@pytest.mark.parametrize("state", ("missing", "unreadable", "unmounted", "unavailable"))
def test_non_present_model_file_state_requires_a_reason(state):
    with pytest.raises(ValueError, match="reason"):
        ModelFileEvidence(path=None, state=state, mountpoint=None, reason="")


def test_process_identity_requires_reason_when_pid_is_unavailable():
    with pytest.raises(ValueError, match="reason"):
        ProcessIdentity(pid=None, command=None, executable=None, reason="")

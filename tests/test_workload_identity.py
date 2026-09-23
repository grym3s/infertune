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
    build_workload_identity,
    find_listener_process,
    inspect_model_path,
)
from client.discovery import ListeningEndpoint
from shared.evidence import EvidenceDatum


def test_listener_inode_maps_to_exact_process(tmp_path):
    proc = tmp_path / "proc"
    fd = proc / "42" / "fd"
    fd.mkdir(parents=True)
    (proc / "42" / "cmdline").write_bytes(b"vllm\0serve\0model.gguf\0")
    (proc / "42" / "exe").symlink_to("/usr/bin/vllm")
    (fd / "3").symlink_to("socket:[991]")
    observed = find_listener_process(ListeningEndpoint("tcp", "127.0.0.1", 1248, inode=991), proc_root=str(proc), now=5.0)
    assert observed.availability == "available"
    assert observed.value.pid == 42


def test_remote_listener_never_claims_a_local_process(tmp_path):
    observed = find_listener_process(ListeningEndpoint("tcp", "10.0.0.2", 1248, inode=991), proc_root=str(tmp_path), now=5.0)
    assert observed.availability == "unavailable"
    assert "loopback" in observed.reason


def test_ambiguous_listener_inode_is_partial_not_an_arbitrary_pid(tmp_path):
    for pid in (7, 9):
        fd = tmp_path / str(pid) / "fd"
        fd.mkdir(parents=True)
        (fd / "3").symlink_to("socket:[991]")
    observed = find_listener_process(ListeningEndpoint("tcp6", "::1", 1248, inode=991), proc_root=str(tmp_path), now=5.0)
    assert observed.availability == "partial"
    assert "multiple" in observed.reason


@pytest.mark.parametrize("keyword, limit", (("max_pids", 0), ("max_pids", -1), ("max_pids", True), ("max_pids", 1.5), ("max_fds_per_process", 0), ("max_fds_per_process", True)))
def test_listener_process_rejects_invalid_scan_bounds(tmp_path, keyword, limit):
    endpoint = ListeningEndpoint("tcp", "127.0.0.1", 1248, inode=991)
    with pytest.raises(ValueError, match=keyword):
        find_listener_process(endpoint, proc_root=str(tmp_path), **{keyword: limit})


def test_unique_match_with_unreadable_peer_is_partial_and_keeps_identity(tmp_path):
    fd = tmp_path / "7" / "fd"
    fd.mkdir(parents=True)
    (fd / "3").symlink_to("socket:[991]")
    (tmp_path / "7" / "cmdline").write_bytes(b"server\0")
    (tmp_path / "7" / "exe").symlink_to("/usr/bin/server")
    (tmp_path / "9").mkdir()
    observed = find_listener_process(ListeningEndpoint("tcp", "127.0.0.1", 1248, 991), proc_root=str(tmp_path))
    assert observed.availability == "partial"
    assert observed.value == ProcessIdentity(7, "server", "/usr/bin/server")
    assert "fd tree unreadable: 9" in observed.reason


def test_server_url_requires_same_effective_loopback_host_and_port(tmp_path):
    class Server:
        base_url = "https://localhost"
        kind = "openai-compatible"; model_ids = (); n_ctx = None; slots_total = None; model_path = None
    identity = build_workload_identity(Server(), ListeningEndpoint("tcp", "127.0.0.1", 1248, 1), proc_root=str(tmp_path))
    assert identity.process.availability == "unavailable"
    assert "does not match" in identity.process.reason


def test_mount_escapes_and_expected_mount_intent(tmp_path):
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text("1 0 0:1 / /models\\040a\\011b\\012c\\134d rw - ext4 /dev/x rw\n")
    path = "/models a\tb\nc\\d/file.gguf"
    evidence = inspect_model_path(path, mountinfo_path=str(mountinfo), stat_fn=lambda _: object(), expected_mountpoint="/models a\tb\nc\\d")
    assert evidence.state == "present"
    assert evidence.mountpoint == "/models a\tb\nc\\d"
    missing = inspect_model_path(path, mountinfo_path=str(mountinfo), stat_fn=lambda _: object(), expected_mountpoint="/external")
    assert missing.state == "unavailable"


def test_model_path_mapping_and_mountpoint_mapping_are_explicit_endpoint_evidence(tmp_path):
    class Server:
        base_url = "http://127.0.0.1:1248"
        kind = "openai-compatible"; model_ids = ("only-a-label",); n_ctx = None; slots_total = None; model_path = None
    fd = tmp_path / "42" / "fd"; fd.mkdir(parents=True)
    (fd / "3").symlink_to("socket:[991]")
    (tmp_path / "42" / "cmdline").write_bytes(b"server\0")
    (tmp_path / "42" / "exe").symlink_to("/usr/bin/server")
    mountinfo = tmp_path / "mountinfo"; mountinfo.write_text("1 0 0:1 / /models rw - ext4 /dev/x rw\n")
    identity = build_workload_identity(Server(), ListeningEndpoint("tcp", "127.0.0.1", 1248, 991),
        proc_root=str(tmp_path), mountinfo_path=str(mountinfo), model_path_mapping={"http://127.0.0.1:1248": "/models/a.gguf"},
        mountpoint_mapping={"http://127.0.0.1:1248": "/models"})
    assert identity.model_file.path == "/models/a.gguf"
    assert identity.model_file.state == "missing"
    assert identity.model_file.mountpoint == "/models"


def test_truncated_no_match_and_empty_process_fields_are_explicit(tmp_path):
    for pid in ("1", "2"):
        (tmp_path / pid / "fd").mkdir(parents=True)
    incomplete = find_listener_process(ListeningEndpoint("tcp", "127.0.0.1", 1248, 991), proc_root=str(tmp_path), max_pids=1)
    assert incomplete.availability == "partial" and "truncated" in incomplete.reason
    (tmp_path / "3" / "fd").mkdir(parents=True)
    (tmp_path / "3" / "fd" / "x").symlink_to("socket:[992]")
    (tmp_path / "3" / "cmdline").write_bytes(b"")
    (tmp_path / "3" / "exe").symlink_to("/usr/bin/server")
    empty = find_listener_process(ListeningEndpoint("tcp", "127.0.0.1", 1248, 992), proc_root=str(tmp_path))
    assert empty.availability == "partial" and "command or executable" in empty.reason


@pytest.mark.parametrize(
    ("exc", "state"),
    ((None, "present"), (FileNotFoundError(), "missing"), (PermissionError(), "unreadable")),
)
def test_model_path_states_preserve_mount_and_stat_evidence(tmp_path, exc, state):
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text("1 0 0:1 / /models\\040disk rw - ext4 /dev/x rw\n")
    def stat_fn(path):
        if exc:
            raise exc
        return object()
    evidence = inspect_model_path("/models disk/a.gguf", mountinfo_path=str(mountinfo), stat_fn=stat_fn, now=6.0)
    assert evidence.state == state
    assert evidence.mountpoint == "/models disk"


def test_model_path_without_a_covering_mount_is_unmounted(tmp_path):
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text("1 0 0:1 / /other rw - ext4 /dev/x rw\n")
    evidence = inspect_model_path("/models/a.gguf", mountinfo_path=str(mountinfo), stat_fn=lambda _: object(), now=6.0)
    assert evidence.state == "unmounted"


def test_build_identity_only_verifies_one_explicit_daemon_gpu_match(tmp_path):
    class Server:
        base_url = "http://127.0.0.1:1248"
        kind = "openai-compatible"
        model_ids = ("name-is-not-a-path",)
        n_ctx = 4096
        slots_total = 2
        model_path = None
    fd = tmp_path / "42" / "fd"
    fd.mkdir(parents=True)
    (fd / "3").symlink_to("socket:[991]")
    (tmp_path / "42" / "cmdline").write_bytes(b"server\0")
    (tmp_path / "42" / "exe").symlink_to("/usr/bin/server")
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text("1 0 0:1 / / rw - ext4 /dev/x rw\n")
    identity = build_workload_identity(Server(), ListeningEndpoint("tcp", "127.0.0.1", 1248, inode=991), proc_root=str(tmp_path), mountinfo_path=str(mountinfo), daemon_status={"gpus": ["GPU 0", "GPU 1"], "runtime_evidence": {"GPU 0": {"pids": [42]}}}, now=8.0)
    assert identity.gpu == GpuCorrelation(gpu="GPU 0", confidence="verified")
    assert identity.model_file.state == "unavailable"
    json.dumps(identity.to_dict())


def test_build_identity_rejects_remote_server_url_for_local_listener(tmp_path):
    class Server:
        base_url = "http://10.0.0.5:1248"
        kind = "openai-compatible"
        model_ids = ()
        n_ctx = None
        slots_total = None
        model_path = None
    identity = build_workload_identity(Server(), ListeningEndpoint("tcp", "127.0.0.1", 1248, inode=1), proc_root=str(tmp_path), now=1.0)
    assert identity.process.availability == "unavailable"
    assert "does not match" in identity.process.reason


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

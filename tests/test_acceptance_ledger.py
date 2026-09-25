from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from shared.acceptance import (
    AcceptanceLedger,
    AcceptanceRun,
    AcceptanceRunActive,
    EvidenceReceipt,
    PHYSICAL_REQUIRED_CASES,
    RELEASE_GATES,
    artifact_hashes,
    sha256_file,
    _trusted_window_receipt,
)


VERSION = "1.0.0"
COMMIT = "a" * 40
WINDOW_START = "2026-09-25T10:00:00+00:00"
CASE_CAPTURED = "2026-09-25T10:01:00+00:00"
WINDOW_END = "2026-09-25T10:02:00+00:00"
AFTER_WINDOW = "2026-09-25T10:03:00+00:00"


def receipt(gate: str, passed: bool | None = True, **observations):
    return EvidenceReceipt.create(
        gate=gate,
        evidence_class=7 if gate == "physical-linux" else 5,
        command=("synthetic", gate),
        exit_code=0 if passed else None,
        passed=passed,
        observations=observations,
        artifacts={"synthetic-evidence": "a" * 64},
    )


def test_receipts_are_hash_linked_and_tamper_evident(tmp_path):
    path = tmp_path / "acceptance.jsonl"
    ledger = AcceptanceLedger(path)
    ledger.append(receipt("canonical-integration"))
    ledger.append(receipt("clean-checkout"))
    assert ledger.verify_chain()
    lines = path.read_text().splitlines()
    first = json.loads(lines[0])
    first["gate"] = "package-lifecycle"
    lines[0] = json.dumps(first)
    path.write_text("\n".join(lines) + "\n")
    assert not ledger.verify_chain()
    with pytest.raises(ValueError, match="chain"):
        ledger.append(receipt("telemetry-honesty"))


def test_latest_superseding_receipt_controls_gate(tmp_path):
    ledger = AcceptanceLedger(tmp_path / "acceptance.jsonl")
    artifact = tmp_path / "evidence.json"
    artifact.write_text('{"passed": true}\n')
    old = ledger.append(EvidenceReceipt.create(gate="clean-checkout", evidence_class=5,
                                               passed=False, artifacts=artifact_hashes(artifact),
                                               version=VERSION, commit=COMMIT))
    ledger.append(EvidenceReceipt.create(gate="clean-checkout", evidence_class=5,
                                        command=("synthetic",), exit_code=0,
                                        passed=True, supersedes=old.id,
                                        artifacts=artifact_hashes(artifact),
                                        version=VERSION, commit=COMMIT))
    assert ledger.verify(("clean-checkout",)).passed
    with pytest.raises(ValueError, match="supersedes"):
        ledger.append(EvidenceReceipt.create(gate="clean-checkout", evidence_class=5,
                                            command=("synthetic",), exit_code=0,
                                            passed=True, supersedes="unknown"))


def test_verify_gates_rejects_skipped_physical_evidence(tmp_path):
    ledger = AcceptanceLedger(tmp_path / "acceptance.jsonl")
    for gate in RELEASE_GATES:
        if gate != "physical-linux":
            ledger.append(receipt(gate))
    ledger.append(receipt("physical-linux", None, reason="not run"))
    result = ledger.verify(RELEASE_GATES)
    assert not result.passed
    assert "physical-linux" in result.missing


def test_gate_rejects_unhashed_or_lower_class_evidence(tmp_path):
    ledger = AcceptanceLedger(tmp_path / "acceptance.jsonl")
    first = ledger.append(EvidenceReceipt.create(gate="physical-linux", evidence_class=7,
                         command=("synthetic",), exit_code=0, passed=True))
    assert "physical-linux" in ledger.verify(("physical-linux",)).missing
    ledger.append(EvidenceReceipt.create(gate="physical-linux", evidence_class=5,
                  command=("synthetic",), exit_code=0, passed=True,
                  artifacts={"evidence": "a" * 64}, supersedes=first.id))
    assert "physical-linux" in ledger.verify(("physical-linux",)).missing


def test_only_one_acceptance_run_can_hold_the_lease(tmp_path):
    first = AcceptanceRun.begin(tmp_path, run_id="run-a")
    assert not (first.root / "window-key").exists()
    assert AcceptanceRun.current(tmp_path) == first.root
    with pytest.raises(AcceptanceRunActive):
        AcceptanceRun.begin(tmp_path, run_id="run-b")
    first.end()
    with pytest.raises(ValueError, match="active"):
        AcceptanceRun.current(tmp_path)


def test_lease_rejects_path_escape_and_tampered_lease(tmp_path):
    with pytest.raises(ValueError):
        AcceptanceRun.begin(tmp_path, run_id="../escape")
    run = AcceptanceRun.begin(tmp_path, run_id="run-a")
    (run.root / "lease.json").write_text('{"root":"/tmp/elsewhere"}')
    with pytest.raises(ValueError, match="lease"):
        AcceptanceRun.open(run.root)


def test_receipt_rejects_non_boolean_verdict_and_non_hash_artifact(tmp_path):
    ledger = AcceptanceLedger(tmp_path / "acceptance.jsonl")
    with pytest.raises(ValueError, match="receipt"):
        ledger.append(EvidenceReceipt.create(gate="physical-linux", evidence_class=7,
                      passed=1, artifacts={"file": "a" * 64}))
    with pytest.raises(ValueError, match="artifact"):
        ledger.append(EvidenceReceipt.create(gate="physical-linux", evidence_class=7,
                      passed=True, artifacts={"file": "not-a-hash"}))


def test_physical_case_contract_covers_every_required_matrix_row():
    assert PHYSICAL_REQUIRED_CASES == (
        "ownership", "telemetry-correlation", "mutation-readback",
        "fan-clean", "fan-term", "fan-kill", "fan-crash",
        "runtime-pm", "eviction-headroom", "inference-soak",
        "campaign-abort-restore", "final-stock-restore",
    )


def test_trusted_window_names_allow_root_controlled_result_sibling(monkeypatch):
    root = Path("/var/lib/radeontune-acceptance/run/maintenance")
    monkeypatch.setattr(Path, "lstat", lambda self: SimpleNamespace(st_uid=0, st_mode=0o644))
    monkeypatch.setattr(Path, "is_symlink", lambda self: False)
    monkeypatch.setattr(Path, "is_file", lambda self: True)
    nonce = "a" * 32
    assert _trusted_window_receipt(root / f"{nonce}.json")
    assert _trusted_window_receipt(root / f"{nonce}.result.json")
    assert not _trusted_window_receipt(root / f"{nonce}.other.json")


@pytest.mark.parametrize("mutation", ("change", "delete"))
def test_verify_rehashes_current_gate_artifact(tmp_path, mutation):
    ledger = AcceptanceLedger(tmp_path / "acceptance.jsonl")
    artifact = tmp_path / "evidence.json"
    artifact.write_text('{"passed": true}\n')
    ledger.append(EvidenceReceipt.create(gate="clean-checkout", evidence_class=5,
                                         passed=True, artifacts=artifact_hashes(artifact),
                                         version=VERSION, commit=COMMIT))
    assert ledger.verify(("clean-checkout",)).passed
    if mutation == "change":
        artifact.write_text('{"passed": false}\n')
    else:
        artifact.unlink()
    assert "clean-checkout" in ledger.verify(("clean-checkout",)).missing


def test_verify_rejects_mixed_or_missing_release_candidate(tmp_path):
    ledger = AcceptanceLedger(tmp_path / "acceptance.jsonl")
    artifact = tmp_path / "evidence.json"
    artifact.write_text('{"passed": true}\n')
    hashes = artifact_hashes(artifact)
    ledger.append(EvidenceReceipt.create(gate="clean-checkout", evidence_class=5,
                                         passed=True, artifacts=hashes,
                                         version=VERSION, commit=COMMIT))
    ledger.append(EvidenceReceipt.create(gate="artifacts-provenance", evidence_class=5,
                                         passed=True, artifacts=hashes,
                                         version=VERSION, commit="b" * 40))
    assert not ledger.verify(("clean-checkout",)).passed
    assert not ledger.verify(("artifacts-provenance",)).passed
    prior = ledger.records()[-1]
    ledger.append(EvidenceReceipt.create(gate="artifacts-provenance", evidence_class=5,
                                         passed=True, artifacts=hashes,
                                         supersedes=prior.id, version=VERSION, commit=None))
    assert not ledger.verify(("clean-checkout", "artifacts-provenance")).passed


def _maintenance_preflight(ledger: AcceptanceLedger, root: Path) -> Path:
    owner = root / "maintenance-preflight.json"
    owner.write_text('{"passed": true}\n')
    ledger.append(EvidenceReceipt.create(
        gate="maintenance-preflight", evidence_class=7, exit_code=0, passed=True,
        artifacts=artifact_hashes(owner), version=VERSION, commit=COMMIT,
    ))
    return owner


def _maintenance_window(ledger: AcceptanceLedger, owner: Path, *, script: str,
                        retained: bool = False, signed_child: str | None = None,
                        write_result: bool = True, result_passed: bool = True,
                        result_receipt_hash: str | None = None,
                        result_disposition: str | None = None) -> Path:
    command = ("/usr/bin/python3", f"/repo/tools/{script}")
    signed_path = owner.parent / "maintenance" / ("a" * 32 + ".json")
    signed_path.parent.mkdir(exist_ok=True)
    payload = {"run_root": str(owner.parent), "owner_unit": "r9700-tunerd.service",
               "owner_receipt_sha256": sha256_file(owner), "opened_at": CASE_CAPTURED,
               "child_command": list(command if signed_child is None else
                                     ("/usr/bin/python3", f"/repo/tools/{signed_child}")),
               "approved_input_sha256": {str(owner): sha256_file(owner)},
               "ship_to_production_approved": retained,
               "retain_external_stopped_on_success": retained}
    signed_path.write_text(json.dumps({"payload": payload, "signature": "f" * 64}) + "\n")
    result_path = signed_path.with_suffix(".result.json")
    if write_result:
        result_path.write_text(json.dumps({
            "payload": {"window_receipt_sha256": result_receipt_hash or sha256_file(signed_path),
                        "child_exit_code": 0 if result_passed else 1,
                        "passed": result_passed, "finished_at": WINDOW_END,
                        "owner_disposition": result_disposition or
                            ("retained_stopped" if retained else "restored_healthy")},
            "signature": "e" * 64,
        }) + "\n")
    ledger.append(EvidenceReceipt.create(
        gate="maintenance-window", evidence_class=7,
        command=command,
        exit_code=0, passed=True,
        observations={"owner_unit": "r9700-tunerd.service", "approval_operator": "operator",
                      "external_owner_retained_stopped": retained,
                      "signed_window_path": str(signed_path),
                      "signed_result_path": str(result_path) if write_result else None},
        artifacts={**artifact_hashes(owner), **artifact_hashes(signed_path),
                   **(artifact_hashes(result_path) if write_result else {})},
        version=VERSION, commit=COMMIT,
        started_at=WINDOW_START, finished_at=WINDOW_END,
    ))
    return signed_path


def _trust_fixture_window(monkeypatch, signed: Path) -> None:
    monkeypatch.setattr("shared.acceptance._trusted_window_receipt",
                        lambda path: path in (signed, signed.with_suffix(".result.json")))


def _physical_receipt(ledger: AcceptanceLedger, root: Path) -> list[dict]:
    row_root = root / "physical-linux"
    row_root.mkdir()
    rows = []
    for name in PHYSICAL_REQUIRED_CASES:
        path = row_root / f"{name}.json"
        path.write_text(json.dumps({"name": name, "status": "pass"}) + "\n")
        rows.append({"name": name, "status": "pass", "artifact": str(path),
                     "sha256": sha256_file(path)})
    summary = {"passed": True, "captured_at": CASE_CAPTURED,
               "artifact_version": VERSION, "artifact_commit": COMMIT,
               "rows": rows}
    path = root / "physical-linux.json"
    path.write_text(json.dumps(summary) + "\n")
    ledger.append(EvidenceReceipt.create(
        gate="physical-linux", evidence_class=7, command=("record-observation", str(path)),
        exit_code=None, passed=True, observations=summary, artifacts=artifact_hashes(path),
        version=VERSION, commit=COMMIT, started_at=AFTER_WINDOW, finished_at=AFTER_WINDOW,
    ))
    return rows


def test_physical_gate_requires_linked_maintenance_window(tmp_path, monkeypatch):
    ledger = AcceptanceLedger(tmp_path / "acceptance.jsonl")
    owner = _maintenance_preflight(ledger, tmp_path)
    _physical_receipt(ledger, tmp_path)
    assert "physical-linux" in ledger.verify(("physical-linux",)).missing
    signed = _maintenance_window(ledger, owner, script="physical_linux_matrix.py")
    _trust_fixture_window(monkeypatch, signed)
    assert "physical-linux" in ledger.verify(("physical-linux",)).missing


@pytest.mark.parametrize("mutation", ("change", "delete"))
def test_physical_gate_rehashes_every_case_row(tmp_path, mutation, monkeypatch):
    ledger = AcceptanceLedger(tmp_path / "acceptance.jsonl")
    owner = _maintenance_preflight(ledger, tmp_path)
    signed = _maintenance_window(ledger, owner, script="physical_linux_matrix.py")
    _trust_fixture_window(monkeypatch, signed)
    rows = _physical_receipt(ledger, tmp_path)
    assert ledger.verify(("physical-linux",)).passed
    row = Path(rows[3]["artifact"])
    if mutation == "change":
        row.write_text('{"name":"fan-clean","status":"fail"}\n')
    else:
        row.unlink()
    assert "physical-linux" in ledger.verify(("physical-linux",)).missing


def test_host_gate_requires_linked_final_maintenance_window(tmp_path, monkeypatch):
    ledger = AcceptanceLedger(tmp_path / "acceptance.jsonl")
    owner = _maintenance_preflight(ledger, tmp_path)
    artifact = tmp_path / "final-install.json"
    artifact.write_text('{"passed": true}\n')
    ledger.append(EvidenceReceipt.create(
        gate="final-install-health", evidence_class=7,
        command=("final-host-lifecycle", "final-install-health"),
        exit_code=0, passed=True, artifacts=artifact_hashes(artifact),
        version=VERSION, commit=COMMIT,
        started_at=CASE_CAPTURED, finished_at=CASE_CAPTURED,
    ))
    assert "final-install-health" in ledger.verify(("final-install-health",)).missing
    signed = _maintenance_window(ledger, owner, script="final_host_lifecycle.py", retained=True)
    _trust_fixture_window(monkeypatch, signed)
    assert ledger.verify(("final-install-health",)).passed


def test_untrusted_window_file_cannot_promote_physical_gate(tmp_path):
    ledger = AcceptanceLedger(tmp_path / "acceptance.jsonl")
    owner = _maintenance_preflight(ledger, tmp_path)
    _maintenance_window(ledger, owner, script="physical_linux_matrix.py")
    _physical_receipt(ledger, tmp_path)
    assert "physical-linux" in ledger.verify(("physical-linux",)).missing


def test_signed_window_payload_must_match_child_command(tmp_path, monkeypatch):
    ledger = AcceptanceLedger(tmp_path / "acceptance.jsonl")
    owner = _maintenance_preflight(ledger, tmp_path)
    signed = _maintenance_window(ledger, owner, script="physical_linux_matrix.py",
                                 signed_child="unrelated.py")
    _trust_fixture_window(monkeypatch, signed)
    _physical_receipt(ledger, tmp_path)
    assert "physical-linux" in ledger.verify(("physical-linux",)).missing


@pytest.mark.parametrize("result_kind", ("missing", "failed", "tampered", "wrong_receipt",
                                         "wrong_disposition"))
def test_physical_gate_requires_trusted_successful_window_result(tmp_path, monkeypatch,
                                                                 result_kind):
    ledger = AcceptanceLedger(tmp_path / "acceptance.jsonl")
    owner = _maintenance_preflight(ledger, tmp_path)
    signed = _maintenance_window(ledger, owner, script="physical_linux_matrix.py",
                                 write_result=result_kind != "missing",
                                 result_passed=result_kind != "failed",
                                 result_receipt_hash="0" * 64 if result_kind == "wrong_receipt" else None,
                                 result_disposition="retained_stopped" if result_kind == "wrong_disposition" else None)
    _trust_fixture_window(monkeypatch, signed)
    _physical_receipt(ledger, tmp_path)
    result = signed.with_suffix(".result.json")
    if result_kind == "tampered":
        result.write_text('{"passed": true}\n')
    assert "physical-linux" in ledger.verify(("physical-linux",)).missing

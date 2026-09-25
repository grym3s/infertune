from __future__ import annotations

import json

import pytest

from shared.acceptance import (
    AcceptanceLedger,
    AcceptanceRun,
    AcceptanceRunActive,
    EvidenceReceipt,
    RELEASE_GATES,
)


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
    old = ledger.append(receipt("physical-linux", False))
    ledger.append(EvidenceReceipt.create(gate="physical-linux", evidence_class=7,
                                        command=("synthetic",), exit_code=0,
                                        passed=True, supersedes=old.id,
                                        artifacts={"synthetic-evidence": "a" * 64}))
    assert ledger.verify(("physical-linux",)).passed
    with pytest.raises(ValueError, match="supersedes"):
        ledger.append(EvidenceReceipt.create(gate="physical-linux", evidence_class=7,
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

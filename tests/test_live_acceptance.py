from __future__ import annotations

import json
from pathlib import Path

import pytest

from shared.acceptance import AcceptanceRun
from tools.live_acceptance import MaintenanceWrapper, _radeontune_gpu_handles, main
from tools.physical_linux_matrix import PhysicalMatrix, UnsafeOwnership
from tools.final_host_lifecycle import LifecycleRunner


class Owner:
    def __init__(self):
        self.events = []

    def stop(self): self.events.append("stop")
    def prove_stopped(self): self.events.append("prove-stopped")
    def start(self): self.events.append("start")
    def health(self): self.events.append("health")


def test_maintenance_restores_external_owner_when_child_fails():
    owner = Owner()
    result = MaintenanceWrapper().run(owner, child=lambda: 7)
    assert result.exit_code == 7
    assert owner.events == ["stop", "prove-stopped", "start", "health"]


def test_maintenance_restores_external_owner_when_child_raises():
    owner = Owner()
    def failing(): raise RuntimeError("cancelled")
    with pytest.raises(RuntimeError, match="cancelled"):
        MaintenanceWrapper().run(owner, child=failing)
    assert owner.events == ["stop", "prove-stopped", "start", "health"]


def test_maintenance_attempts_restore_after_partial_stop_failure():
    owner = Owner()
    def partial_stop():
        owner.events.append("stop")
        raise RuntimeError("partial stop")
    owner.stop = partial_stop
    with pytest.raises(RuntimeError, match="partial stop"):
        MaintenanceWrapper().run(owner, child=lambda: 0)
    assert owner.events == ["stop", "start", "health"]


def test_physical_runner_refuses_mutation_without_exclusive_owner(tmp_path):
    matrix = PhysicalMatrix(tmp_path)
    with pytest.raises(UnsafeOwnership):
        matrix.run_mutation_cases()


def test_lifecycle_refuses_artifact_change_before_transition(tmp_path):
    artifact = tmp_path / "release"
    artifact.mkdir()
    (artifact / "payload").write_text("release A")
    run = AcceptanceRun.begin(tmp_path / "runs")
    runner = LifecycleRunner(run.root, artifact)
    runner.lock_artifact(expected_tree_sha256=runner._manifest()["tree_sha256"])
    (artifact / "payload").write_text("release B")
    called = []
    with pytest.raises(ValueError, match="artifact"):
        runner.transition("install", lambda: called.append(True) or 0)
    assert not called


def test_lifecycle_rejects_artifact_symlink_escape(tmp_path):
    artifact = tmp_path / "release"
    artifact.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("external")
    (artifact / "payload").symlink_to(outside)
    runner = LifecycleRunner(tmp_path / "run", artifact)
    with pytest.raises(ValueError, match="symlink"):
        runner._manifest()


def test_preflight_finds_radeontune_handle_without_opening_device(tmp_path):
    proc = tmp_path / "proc"
    process = proc / "42"
    (process / "fd").mkdir(parents=True)
    (process / "cmdline").write_bytes(b"/usr/bin/python\0-m\0daemon.tunerd\0")
    (process / "fd" / "3").symlink_to("/dev/dri/card9")
    assert _radeontune_gpu_handles(proc_root=proc, device_nodes={"/dev/dri/card9"}) == [42]


def test_cli_run_requires_explicit_root_and_records_observation(tmp_path, capsys):
    out = tmp_path / "runs"
    assert main(["begin", "--out-root", str(out), "--run-id", "run-a"]) == 0
    root = Path(capsys.readouterr().out.strip())
    assert main(["current", "--out-root", str(out)]) == 0
    assert Path(capsys.readouterr().out.strip()) == root
    observation = tmp_path / "observation.json"
    observation.write_text(json.dumps({"passed": True, "sample": "synthetic"}))
    assert main(["record-observation", "--run-root", str(root), "--gate", "telemetry-honesty",
                 "--evidence-class", "5", "--json", str(observation)]) == 0
    records = AcceptanceRun.open(root).ledger.records()
    assert records[-1].artifacts[str(observation.resolve())]
    assert records[-1].observations["sample"] == "synthetic"
    assert main(["end", "--run-root", str(root)]) == 0


def test_cli_refuses_skipped_observation_as_pass(tmp_path):
    run = AcceptanceRun.begin(tmp_path)
    observation = tmp_path / "observation.json"
    observation.write_text(json.dumps({"passed": None, "reason": "not run"}))
    assert main(["record-observation", "--run-root", str(run.root), "--gate", "physical-linux",
                 "--evidence-class", "7", "--json", str(observation)]) == 0
    assert main(["verify-gates", "--run-root", str(run.root), "--through", "physical-linux"]) == 1


def test_record_command_hashes_its_output_transcript(tmp_path):
    import sys
    run = AcceptanceRun.begin(tmp_path / "runs")
    assert main(["record-command", "--run-root", str(run.root),
                 "--gate", "clean-checkout", "--evidence-class", "5",
                 "--", sys.executable, "-c", "print('release proof')"]) == 0
    entry = run.ledger.records()[-1]
    transcript = [Path(path) for path in entry.artifacts if path.endswith("stdout.txt")]
    assert len(transcript) == 1
    assert transcript[0].read_text().strip() == "release proof"

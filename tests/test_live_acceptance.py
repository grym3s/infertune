from __future__ import annotations

import json
import datetime as dt
import hashlib
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from shared.acceptance import AcceptanceRun, canonical, sha256_file
from shared.version import __version__
from tools.live_acceptance import MaintenanceWrapper, _git_identity, _one_shot_interrupt_handler, _radeontune_gpu_handles, _replacement_stopped, _trusted_root_owned_file, _validated_approval, main
from tools import live_acceptance as acceptance_module, physical_linux_matrix as physical_module
from tools.physical_linux_matrix import PhysicalMatrix, UnsafeOwnership
from tools.final_host_lifecycle import LifecycleRunner


class Owner:
    def __init__(self):
        self.events = []

    def stop(self): self.events.append("stop")
    def prove_stopped(self): self.events.append("prove-stopped")
    def start(self): self.events.append("start")
    def health(self): self.events.append("health")


def test_acceptance_identity_uses_dynamic_release_version():
    version, commit = _git_identity()
    assert version == __version__
    assert commit is None or len(commit) == 40


def test_maintenance_restores_external_owner_when_child_fails():
    owner = Owner()
    result = MaintenanceWrapper(replacement_stopped=lambda: True).run(owner, child=lambda: 7)
    assert result.exit_code == 7
    assert owner.events == ["stop", "prove-stopped", "start", "health"]


def test_maintenance_restores_external_owner_when_child_raises():
    owner = Owner()
    def failing(): raise RuntimeError("cancelled")
    with pytest.raises(RuntimeError, match="cancelled"):
        MaintenanceWrapper(replacement_stopped=lambda: True).run(owner, child=failing)
    assert owner.events == ["stop", "prove-stopped", "start", "health"]


def test_maintenance_attempts_restore_after_partial_stop_failure():
    owner = Owner()
    def partial_stop():
        owner.events.append("stop")
        raise RuntimeError("partial stop")
    owner.stop = partial_stop
    with pytest.raises(RuntimeError, match="partial stop"):
        MaintenanceWrapper(replacement_stopped=lambda: True).run(owner, child=lambda: 0)
    assert owner.events == ["stop", "start", "health"]


def test_maintenance_blocks_old_owner_restart_while_replacement_may_run():
    owner = Owner()
    states = iter((True, True, False))
    with pytest.raises(RuntimeError, match="restart blocked"):
        MaintenanceWrapper(replacement_stopped=lambda: next(states)).run(owner, child=lambda: 7)
    assert owner.events == ["stop", "prove-stopped"]


def test_maintenance_refuses_competing_writer_before_stopping_owner():
    owner = Owner()
    with pytest.raises(RuntimeError, match="before external owner stop"):
        MaintenanceWrapper(replacement_stopped=lambda: False).run(owner, child=lambda: 0)
    assert owner.events == []


def test_maintenance_refuses_competing_writer_after_stop():
    owner = Owner()
    states = iter((True, False, False))
    with pytest.raises(RuntimeError, match="restart blocked"):
        MaintenanceWrapper(replacement_stopped=lambda: next(states)).run(owner, child=lambda: 0)
    assert owner.events == ["stop", "prove-stopped"]


def test_second_cancellation_cannot_interrupt_owner_restoration(monkeypatch):
    installed = []
    monkeypatch.setattr(signal, "signal", lambda signum, handler: installed.append((signum, handler)))
    handler = _one_shot_interrupt_handler((signal.SIGTERM, signal.SIGHUP))
    with pytest.raises(KeyboardInterrupt, match="interrupted"):
        handler(signal.SIGTERM, None)
    handler(signal.SIGHUP, None)
    assert installed == [(signal.SIGTERM, signal.SIG_IGN),
                         (signal.SIGHUP, signal.SIG_IGN)]


@pytest.mark.parametrize("state,pid,unit_file,expected", [
    ("inactive", "0", "disabled", True), ("active", "42", "disabled", False),
    ("inactive", "42", "disabled", False), ("activating", "0", "disabled", False),
    ("inactive", "0", "enabled", False),
])
def test_replacement_guard_requires_stopped_unit_and_no_process(
    tmp_path, monkeypatch, state, pid, unit_file, expected,
):
    import tools.live_acceptance as acceptance
    monkeypatch.setattr(
        acceptance, "_systemctl",
        lambda *args: subprocess.CompletedProcess(args, 0, f"ActiveState={state}\nMainPID={pid}\nUnitFileState={unit_file}\n", ""),
    )
    monkeypatch.setattr(acceptance, "_radeontune_gpu_handles", lambda: [])
    assert _replacement_stopped(proc_root=tmp_path) is expected
    if expected:
        process = tmp_path / "42"
        process.mkdir()
        (process / "cmdline").write_bytes(b"/opt/radeontune/current/frozen/tunerd/tunerd\0")
        assert _replacement_stopped(proc_root=tmp_path) is False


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


def test_maintenance_approval_binds_command_and_input_bytes(tmp_path):
    owner = tmp_path / "owner.json"
    owner.write_text('{"passed": true}')
    artifact = tmp_path / "release"
    artifact.mkdir()
    manifest = artifact / "build-manifest.json"
    manifest.write_text('{"version": "1.0.0"}')
    workload = tmp_path / "workload.json"
    workload.write_text(json.dumps({"model": "selected", "model_path": "/etc/hosts", "load_command": ["/usr/bin/true"],
                                    "pressure_command": ["/usr/bin/false"]}))
    command = (sys.executable, str(Path(physical_module.__file__).resolve()), "--artifact", str(artifact),
               "--workload-spec", str(workload))
    approval_file = tmp_path / "approval.json"
    approval = {
        "approved": True, "operator": "test operator",
        "owner_receipt_sha256": sha256_file(owner),
        "child_command_sha256": hashlib.sha256(canonical(list(command))).hexdigest(),
        "input_sha256": {str(manifest): sha256_file(manifest), str(workload): sha256_file(workload),
                         str(Path('/etc/hosts').resolve()): sha256_file(Path('/etc/hosts').resolve()),
                         str(Path('/usr/bin/true').resolve()): sha256_file(Path('/usr/bin/true').resolve()),
                         str(Path('/usr/bin/false').resolve()): sha256_file(Path('/usr/bin/false').resolve()),
                         str(Path(acceptance_module.__file__).resolve()): sha256_file(Path(acceptance_module.__file__)),
                         str(Path(physical_module.__file__).resolve()): sha256_file(Path(physical_module.__file__)),
                         str(Path(sys.executable).resolve()): sha256_file(Path(sys.executable))},
        "expires_at": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=30)).isoformat(),
    }
    approval_file.write_text(json.dumps(approval))
    assert _validated_approval(approval_file, owner, command=command, ship=False) == approval
    missing_executable = json.loads(json.dumps(approval))
    missing_executable["input_sha256"].pop(str(Path('/usr/bin/false').resolve()))
    approval_file.write_text(json.dumps(missing_executable))
    with pytest.raises(ValueError, match="bytes changed"):
        _validated_approval(approval_file, owner, command=command, ship=False)
    approval_file.write_text(json.dumps(approval))
    with pytest.raises(ValueError, match="child command"):
        _validated_approval(approval_file, owner, command=(*command, "--extra"), ship=False)
    workload.write_text(json.dumps({"model": "changed", "model_path": "/etc/hosts", "load_command": ["/usr/bin/true"],
                                    "pressure_command": ["/usr/bin/false"]}))
    with pytest.raises(ValueError, match="bytes changed"):
        _validated_approval(approval_file, owner, command=command, ship=False)


def test_root_trust_rejects_mutable_alias_to_root_interpreter(tmp_path):
    alias = tmp_path / "python"
    alias.symlink_to("/usr/bin/python3")
    assert _trusted_root_owned_file(alias) is False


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

"""Fake-system proof for the final host lifecycle; never touches host services."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import socket
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from shared.acceptance import (AcceptanceRun, EvidenceReceipt, GATE_GROUPS,
                               PHYSICAL_REQUIRED_CASES, artifact_hashes, canonical,
                               sha256_file, utc_now)
from shared.protocol import ClockSample, GpuInfo, GpuSupports, TelemetrySample, TempSample
from tools.final_host_lifecycle import HostPaths, LifecycleRunner, RealHost, EXPECTED_GPU


class FakeHost:
    def __init__(self):
        self.events = []
        self.installed = False
        self.data = False
        self.fail_health = False
        self.rollback_called = False

    def require_root(self): self.events.append("root")
    def verify_interpreter(self, path): self.events.append(("python", str(path)))
    def validate_release(self, artifact): self.events.append("release")
    def before(self):
        self.events.append("before")
        return {"external_owner_active": False, "external_owner_enabled_before": True}
    def install(self, artifact, version, python_bin):
        self.events.append("install")
        self.installed = self.data = True
        return 0
    def uninstall(self, artifact, *, keep_data):
        self.events.append("keep-data" if keep_data else "uninstall")
        self.installed = False
        if not keep_data:
            self.data = False
        return 0
    def installed_health(self, version):
        self.events.append("health")
        return {"passed": self.installed and not self.fail_health, "version": version}
    def absence(self, *, keep_data):
        self.events.append("absence-keep" if keep_data else "absence")
        return {"passed": not self.installed and self.data == keep_data}
    def final_ownership(self):
        self.events.append("sole-owner")
        return {"passed": self.installed, "external_owner_active": False,
                "external_owner_enabled": False, "new_owner_active": True}
    def rollback(self, *, external_enabled_before):
        self.events.append("rollback")
        self.rollback_called = True
        self.installed = False


def write_signed_result(window, *, finished_at, owner_disposition):
    payload = {"window_receipt_sha256": sha256_file(window),
               "child_exit_code": 0, "passed": True,
               "finished_at": finished_at, "owner_disposition": owner_disposition}
    signature = hmac.new(window.with_suffix(".key").read_bytes(), canonical(payload),
                         hashlib.sha256).hexdigest()
    result = window.with_suffix(".result.json")
    result.write_text(json.dumps({"payload": payload, "signature": signature}) + "\n")
    return result


def prepared_run(tmp_path, monkeypatch, *, manifest_commit=None, preflight_commit=None):
    run = AcceptanceRun.begin(tmp_path / "runs")
    artifact = tmp_path / "release" / "1.0.0"
    artifact.mkdir(parents=True)
    (artifact / "payload").write_text("verified release")
    python_bin = tmp_path / "python3.12"
    python_bin.write_text("approved interpreter bytes")
    commit = "a" * 40
    (artifact / "build-manifest.json").write_text(json.dumps({
        "version": "1.0.0", "commit": manifest_commit or commit, "dirty": False,
    }))
    hashes = artifact_hashes(artifact)
    for gate in GATE_GROUPS["physical-linux"]:
        if gate == "physical-linux":
            continue
        run.ledger.append(EvidenceReceipt.create(
            gate=gate, evidence_class=7, passed=True, exit_code=0,
            artifacts=hashes, version="1.0.0", commit=commit,
        ))
    owner_receipt = run.root / "maintenance-preflight.json"
    owner_receipt.write_text('{"passed":true}\n')
    run.ledger.append(EvidenceReceipt.create(
        gate="maintenance-preflight", evidence_class=7, passed=True, exit_code=0,
        artifacts={str(owner_receipt): sha256_file(owner_receipt)},
        version="1.0.0", commit=preflight_commit or commit,
    ))
    maintenance = tmp_path / "root-private-stage/maintenance"
    maintenance.mkdir(parents=True)
    monkeypatch.setattr("shared.acceptance._trusted_window_receipt",
                        lambda path: path.parent == maintenance and path.is_file())

    def signed_window(name, *, opened_at, child_command, ship):
        path = maintenance / f"{name}.json"
        key = path.with_suffix(".key")
        key.write_bytes(os.urandom(32))
        payload = {
            "run_root": str(run.root), "owner_unit": "r9700-tunerd.service",
            "owner_receipt_sha256": sha256_file(owner_receipt),
            "opened_at": opened_at, "child_command": list(child_command),
            "approved_input_sha256": {str(artifact / "build-manifest.json"):
                                      sha256_file(artifact / "build-manifest.json"),
                                      str(python_bin): sha256_file(python_bin)},
            "ship_to_production_approved": ship,
            "retain_external_stopped_on_success": ship,
        }
        signature = hmac.new(key.read_bytes(), canonical(payload), hashlib.sha256).hexdigest()
        path.write_text(json.dumps({"payload": payload, "signature": signature}))
        return path

    physical_command = ("/usr/bin/python3", "/repo/tools/physical_linux_matrix.py")
    physical_window = signed_window(
        "physical-window", opened_at="2026-09-25T10:01:00+00:00",
        child_command=physical_command, ship=False,
    )
    physical_result = write_signed_result(
        physical_window, finished_at="2026-09-25T10:02:00+00:00",
        owner_disposition="restored_healthy",
    )
    run.ledger.append(EvidenceReceipt.create(
        gate="maintenance-window", evidence_class=7, passed=True, exit_code=0,
        command=physical_command,
        observations={"owner_unit": "r9700-tunerd.service", "approval_operator": "operator",
                      "external_owner_retained_stopped": False,
                      "signed_window_path": str(physical_window),
                      "signed_result_path": str(physical_result)},
        artifacts={str(owner_receipt): sha256_file(owner_receipt),
                   str(physical_window): sha256_file(physical_window),
                   str(physical_result): sha256_file(physical_result)},
        version="1.0.0", commit=commit,
        started_at="2026-09-25T10:00:00+00:00",
        finished_at="2026-09-25T10:02:00+00:00",
    ))
    physical_dir = run.root / "physical-linux"
    physical_dir.mkdir()
    rows = []
    for name in PHYSICAL_REQUIRED_CASES:
        path = physical_dir / f"{name}.json"
        path.write_text(json.dumps({"name": name, "status": "pass"}) + "\n")
        rows.append({"name": name, "status": "pass", "artifact": str(path),
                     "sha256": sha256_file(path)})
    summary = {"passed": True, "captured_at": "2026-09-25T10:01:00+00:00",
               "artifact_version": "1.0.0", "artifact_commit": commit, "rows": rows}
    summary_path = run.root / "physical-linux.json"
    summary_path.write_text(json.dumps(summary) + "\n")
    run.ledger.append(EvidenceReceipt.create(
        gate="physical-linux", evidence_class=7, passed=True,
        observations=summary, artifacts=artifact_hashes(summary_path),
        version="1.0.0", commit=commit,
        started_at="2026-09-25T10:03:00+00:00",
        finished_at="2026-09-25T10:03:00+00:00",
    ))
    final_command = ("/usr/bin/python3", str(Path(__file__).parents[1] / "tools/final_host_lifecycle.py"),
                     "--run-root", str(run.root), "--artifact", str(artifact),
                     "--python-bin", str(python_bin))
    window = signed_window("final-window", opened_at=utc_now(),
                           child_command=final_command, ship=True)
    monkeypatch.setattr(LifecycleRunner, "_private_window_key",
                        staticmethod(lambda _run, path: path.with_suffix(".key")))
    return run, artifact, window


def approved_python(window):
    return Path(json.loads(window.read_text())["payload"]["child_command"][-1])


def test_final_lifecycle_runs_hash_locked_sequence_and_records_gates(tmp_path, monkeypatch):
    run, artifact, window = prepared_run(tmp_path, monkeypatch)
    runner = LifecycleRunner(run.root, artifact)
    host = FakeHost()
    result = runner.run(host, python_bin=approved_python(window), window_receipt=window)
    assert result["passed"] is True
    assert host.events.count("install") == 3
    assert host.events.count("uninstall") == 2  # destructive plus idempotence proof
    assert host.events.index("keep-data") < host.events.index("uninstall")
    assert host.events[-1] == "sole-owner"
    assert not host.rollback_called
    assert (run.root / "final-install.json").is_file()
    assert {"uninstall", "final-install-health", "old-surface-absence"}.issubset(
        {entry.gate for entry in run.ledger.records()})
    for receipt in run.ledger.records():
        if receipt.gate.startswith("host-") or receipt.gate in (
            "uninstall", "final-install-health", "old-surface-absence"
        ):
            assert (receipt.version, receipt.commit) == ("1.0.0", "a" * 40)
    for gate in ("uninstall", "final-install-health", "old-surface-absence"):
        recorded = next(entry for entry in run.ledger.records() if entry.gate == gate)
        assert recorded.artifacts[str(window)] == sha256_file(window)
        assert recorded.observations["exclusive_window_receipt"] == str(window)
    owner_receipt = run.root / "maintenance-preflight.json"
    final_result = write_signed_result(window, finished_at=utc_now(),
                                       owner_disposition="retained_stopped")
    run.ledger.append(EvidenceReceipt.create(
        gate="maintenance-window", evidence_class=7, passed=True, exit_code=0,
        command=tuple(json.loads(window.read_text())["payload"]["child_command"]),
        observations={"owner_unit": "r9700-tunerd.service", "approval_operator": "operator",
                      "external_owner_retained_stopped": True,
                      "signed_window_path": str(window),
                      "signed_result_path": str(final_result)},
        artifacts={**artifact_hashes(owner_receipt), **artifact_hashes(window),
                   **artifact_hashes(final_result)},
        version="1.0.0", commit="a" * 40,
        supersedes=next(entry.id for entry in reversed(run.ledger.records())
                        if entry.gate == "maintenance-window"),
        started_at=json.loads(window.read_text())["payload"]["opened_at"],
        finished_at=utc_now(),
    ))
    assert run.ledger.verify(("uninstall", "final-install-health", "old-surface-absence")).passed


def test_final_lifecycle_refuses_artifact_change_before_next_transition(tmp_path, monkeypatch):
    run, artifact, window = prepared_run(tmp_path, monkeypatch)
    runner = LifecycleRunner(run.root, artifact)
    host = FakeHost()

    def mutate_after_first_install(_version):
        (artifact / "payload").write_text("tampered")
        return {"passed": True}

    host.installed_health = mutate_after_first_install
    with pytest.raises(ValueError, match="artifact hash changed"):
        runner.run(host, python_bin=approved_python(window), window_receipt=window)
    assert host.events.count("install") == 1
    assert host.rollback_called


def test_final_lifecycle_refuses_artifact_and_lock_replacement_mid_run(tmp_path, monkeypatch):
    run, artifact, window = prepared_run(tmp_path, monkeypatch)
    runner = LifecycleRunner(run.root, artifact)
    host = FakeHost()

    def replace_both(_version):
        (artifact / "payload").write_text("unapproved replacement")
        runner.lock_path.write_bytes(canonical(runner._manifest()) + b"\n")
        return {"passed": True}

    host.installed_health = replace_both
    with pytest.raises(ValueError, match="artifact hash changed"):
        runner.run(host, python_bin=approved_python(window), window_receipt=window)
    assert host.events.count("install") == 1
    assert host.rollback_called


def test_final_lifecycle_requires_ship_approved_signed_window(tmp_path, monkeypatch):
    run, artifact, window = prepared_run(tmp_path, monkeypatch)
    signed = json.loads(window.read_text())
    signed["payload"]["ship_to_production_approved"] = False
    window.write_text(json.dumps(signed))
    host = FakeHost()
    with pytest.raises(ValueError, match="exclusive-window"):
        LifecycleRunner(run.root, artifact).run(
            host, python_bin=approved_python(window), window_receipt=window)
    assert host.events == []


def test_final_lifecycle_refuses_wrong_candidate_identity_before_mutation(tmp_path, monkeypatch):
    run, artifact, window = prepared_run(tmp_path, monkeypatch, manifest_commit="bad")
    host = FakeHost()
    with pytest.raises(ValueError, match="candidate|artifact"):
        LifecycleRunner(run.root, artifact).run(
            host, python_bin=approved_python(window), window_receipt=window)
    assert "install" not in host.events


def test_final_lifecycle_refuses_maintenance_checkout_candidate_mismatch(tmp_path, monkeypatch):
    run, artifact, window = prepared_run(tmp_path, monkeypatch, preflight_commit="b" * 40)
    host = FakeHost()
    with pytest.raises(ValueError, match="checkout differs"):
        LifecycleRunner(run.root, artifact).run(
            host, python_bin=approved_python(window), window_receipt=window)
    assert host.events == []


def test_final_lifecycle_refuses_approved_interpreter_byte_change(tmp_path, monkeypatch):
    run, artifact, window = prepared_run(tmp_path, monkeypatch)
    python_bin = approved_python(window)
    python_bin.write_text("changed after approval")
    host = FakeHost()
    with pytest.raises(ValueError, match="approved artifact or interpreter"):
        LifecycleRunner(run.root, artifact).run(
            host, python_bin=python_bin, window_receipt=window)
    assert host.events == []


def test_final_lifecycle_refuses_untimed_signed_window(tmp_path, monkeypatch):
    run, artifact, window = prepared_run(tmp_path, monkeypatch)
    signed = json.loads(window.read_text())
    signed["payload"]["opened_at"] = "2026-09-26T00:00:00"
    signed["signature"] = hmac.new(
        window.with_suffix(".key").read_bytes(), canonical(signed["payload"]), hashlib.sha256
    ).hexdigest()
    window.write_text(json.dumps(signed))
    with pytest.raises(ValueError, match="timezone"):
        LifecycleRunner(run.root, artifact).run(
            FakeHost(), python_bin=approved_python(window), window_receipt=window)


def test_private_window_rejects_user_owned_receipt_and_key(tmp_path, monkeypatch):
    if os.getuid() == 0:
        pytest.skip("user-owned fixture requires non-root test user")
    import tools.final_host_lifecycle as lifecycle

    run = AcceptanceRun.begin(tmp_path / "runs")
    stage = tmp_path / "stage"
    maintenance = stage / run.root.name / "maintenance"
    maintenance.mkdir(parents=True)
    receipt = maintenance / ("a" * 32 + ".json")
    receipt.write_text("{}")
    receipt.chmod(0o644)
    key = receipt.with_suffix(".key")
    key.write_bytes(b"synthetic")
    key.chmod(0o600)
    monkeypatch.setattr(lifecycle, "MAINTENANCE_STAGE_ROOT", stage)
    with pytest.raises(ValueError, match="root-owned"):
        LifecycleRunner._private_window_key(run, receipt)


def test_final_lifecycle_stops_new_owner_before_external_restore_on_health_failure(tmp_path, monkeypatch):
    run, artifact, window = prepared_run(tmp_path, monkeypatch)
    host = FakeHost()
    host.fail_health = True
    with pytest.raises(RuntimeError, match="installed health"):
        LifecycleRunner(run.root, artifact).run(
            host, python_bin=approved_python(window), window_receipt=window)
    assert host.rollback_called
    assert host.installed is False


def fake_paths(tmp_path):
    return HostPaths(
        prefix=tmp_path / "opt/radeontune", unit=tmp_path / "systemd/tunerd.service",
        socket=tmp_path / "run/tunerd/tunerd.sock", runtime=tmp_path / "run/tunerd",
        state=tmp_path / "state/tunerd", desktop=tmp_path / "apps/radeontune.desktop",
        icon=tmp_path / "icons/radeontune.svg", home_root=tmp_path / "homes",
        root_home=tmp_path / "root-home", user_runtime_root=tmp_path / "users",
    )


def test_real_adapter_uses_only_staged_scripts_and_handover_flag(tmp_path):
    artifact = tmp_path / "artifact"
    scripts = artifact / "packaging"
    scripts.mkdir(parents=True)
    for name in ("install-linux.sh", "uninstall-linux.sh"):
        (scripts / name).write_text("#!/bin/sh\nexit 0\n")
    python_bin = tmp_path / "python3.12"
    python_bin.write_text("fake")
    calls = []

    def command_runner(command, **kwargs):
        calls.append((command, kwargs.get("env")))
        return subprocess.CompletedProcess(command, 0, "", "")

    host = RealHost(tmp_path / "run-root", paths=fake_paths(tmp_path), command_runner=command_runner)
    assert host.install(artifact, "1.0.0", python_bin) == 0
    assert calls[0][0][1] == str(scripts / "install-linux.sh")
    assert "--handover-legacy" in calls[0][0]
    assert calls[0][1]["PYTHON_BIN"] == str(python_bin)
    assert host.uninstall(artifact, keep_data=True) == 0
    assert calls[1][0][1] == str(scripts / "uninstall-linux.sh")
    assert "--keep-data" in calls[1][0]


def test_private_release_copy_matches_locked_bytes_and_is_removed(tmp_path):
    artifact = tmp_path / "release/1.0.0"
    artifact.mkdir(parents=True)
    (artifact / "payload").write_text("approved")
    staging = tmp_path / "private"
    staging.mkdir()
    host = RealHost(tmp_path / "run-root", paths=replace(fake_paths(tmp_path), staging_root=staging))
    manifest = LifecycleRunner(tmp_path / "run-root", artifact)._manifest()
    frozen = host.freeze_artifact(artifact, manifest)
    assert frozen != artifact
    assert (frozen / "payload").read_text() == "approved"
    (artifact / "payload").write_text("changed after copy")
    assert (frozen / "payload").read_text() == "approved"
    host.cleanup_artifact()
    assert not frozen.exists()


def installed_adapter(tmp_path):
    paths = fake_paths(tmp_path)
    release = paths.prefix / "releases/1.0.0"
    release.mkdir(parents=True)
    (paths.prefix / "current").symlink_to("releases/1.0.0")
    for path in (paths.unit, paths.desktop, paths.icon):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("installed")
    old_unit = tmp_path / "systemd/r9700-tunerd.service"
    old_unit.write_text("external owner retained")
    gpu = GpuInfo(
        id=EXPECTED_GPU, name="R9700", vendor_id="0x1002", device_id="0x7551",
        subsystem=None, bus=EXPECTED_GPU, driver="amdgpu", vram_mb=32768,
        supports=GpuSupports(True, True, True, True, True),
    ).to_dict()
    telemetry = TelemetrySample(
        gpu=EXPECTED_GPU, ts=1.0, awake=True,
        temp_c=TempSample(50.0, 45.0, None), power_w=100.0,
        fan_rpm=1200.0, fan_pwm_pct=40.0, clock_mhz=ClockSample(1800.0, 1000.0),
        busy_pct=25.0, vram_used_mb=5000.0, voltage_mv=None,
    ).to_dict()
    hello = {
        "name": "tunerd", "version": "1.0.0", "platform": "linux", "mock": False,
        "pid": 42, "socket": str(paths.socket), "driver": "amdgpu", "protocol": "1.0",
        "capabilities": {"runtime_evidence": 1, "eviction_guard": 1},
    }
    response = {"hello": hello, "gpus": [gpu], "telemetry": telemetry}
    host = RealHost(tmp_path / "run-root", paths=paths, ipc_probe=lambda _socket, _gpu: response)
    host._unit = lambda name: (
        {"load": "loaded", "active": "active", "enabled": "enabled",
         "pid": 42, "fragment": str(paths.unit)}
        if name == "tunerd.service" else
        {"load": "loaded", "active": "inactive", "enabled": "disabled",
         "pid": 0, "fragment": str(old_unit)}
    )
    host._socket_observation = lambda: {"mode": 0o660, "uid": 0}
    host._candidate_processes = lambda: [{"pid": 42, "command": "daemon.tunerd"}]
    host._desktop_launch = lambda: {"exit_code": 0, "user": "operator"}
    return host, response


def test_real_adapter_health_rejects_wrong_hello_and_accepts_exact_identity(tmp_path):
    host, response = installed_adapter(tmp_path)
    assert host.installed_health("1.0.0")["passed"] is True
    response["hello"]["version"] = "0.1.0"
    with pytest.raises(RuntimeError, match="IPC hello"):
        host.installed_health("1.0.0")
    response["hello"]["version"] = "1.0.0"
    response["hello"]["capabilities"].pop("eviction_guard")
    with pytest.raises(RuntimeError, match="safety capabilities"):
        host.installed_health("1.0.0")
    response["hello"]["capabilities"]["eviction_guard"] = 1
    host._candidate_processes = lambda: [
        {"pid": 42, "command": "daemon.tunerd"},
        {"pid": 43, "command": "r9700-tunerd watch"},
    ]
    with pytest.raises(RuntimeError, match="another RadeonTune"):
        host.installed_health("1.0.0")


def test_real_adapter_socket_probe_rejects_wrong_permissions(tmp_path, monkeypatch):
    paths = fake_paths(tmp_path)
    paths.socket.parent.mkdir(parents=True)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(paths.socket))
        os.chmod(paths.socket, 0o666)
        monkeypatch.setattr("tools.final_host_lifecycle.grp.getgrnam",
                            lambda _name: SimpleNamespace(gr_gid=paths.socket.stat().st_gid))
        with pytest.raises(RuntimeError, match="socket owner"):
            RealHost(tmp_path / "run-root", paths=paths)._socket_observation()


def test_real_adapter_socket_probe_rejects_symlink(tmp_path):
    paths = fake_paths(tmp_path)
    paths.socket.parent.mkdir(parents=True)
    paths.socket.symlink_to(tmp_path / "elsewhere.sock")
    with pytest.raises(RuntimeError, match="symlink"):
        RealHost(tmp_path / "run-root", paths=paths)._socket_observation()


def test_real_adapter_sole_owner_rejects_duplicate_user_socket(tmp_path):
    host, _response = installed_adapter(tmp_path)
    host._candidate_processes = lambda: [{"pid": 42, "command": "daemon.tunerd"}]
    assert host.final_ownership()["passed"] is True
    duplicate = host.paths.user_runtime_root / "1000/tunerd/tunerd.sock"
    duplicate.parent.mkdir(parents=True)
    duplicate.write_text("stale")
    result = host.final_ownership()
    assert result["passed"] is False
    assert str(duplicate) in result["duplicate_sockets"]


def test_uninstall_absence_requires_external_owner_stopped_and_disabled(tmp_path):
    host, _response = installed_adapter(tmp_path)
    host._candidate_processes = lambda: []
    paths = host.paths
    for path in (paths.prefix, paths.unit, paths.desktop, paths.icon):
        if path.is_dir():
            import shutil
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    old = host._unit("r9700-tunerd.service")
    new = {"load": "not-found", "active": "inactive", "enabled": "disabled",
           "pid": 0, "fragment": ""}
    host._unit = lambda name: (
        new if name == "tunerd.service" else old
    )
    assert host.absence(keep_data=False)["passed"] is True
    new["enabled"] = "enabled-runtime"
    assert host.absence(keep_data=False)["passed"] is False
    new["enabled"] = "disabled"
    paths.state.parent.mkdir(parents=True)
    paths.state.symlink_to(tmp_path / "missing-state")
    assert host.absence(keep_data=False)["passed"] is False
    paths.state.unlink()
    old["enabled"] = "enabled"
    assert host.absence(keep_data=False)["passed"] is False
    old["enabled"] = "disabled"
    old["active"] = "active"
    old["pid"] = 7
    assert host.absence(keep_data=False)["passed"] is False


def test_interpreter_rejects_user_writable_ancestor_before_execution(tmp_path):
    python_bin = tmp_path / "python3.12"
    python_bin.write_text("fake")
    python_bin.chmod(0o755)
    calls = []
    host = RealHost(tmp_path / "run-root", paths=fake_paths(tmp_path),
                    command_runner=lambda *args, **kwargs: calls.append(args))
    with pytest.raises(ValueError, match="root-owned"):
        host.verify_interpreter(python_bin)
    assert not calls


def test_desktop_entry_launch_requires_fresh_nonce_bound_tray_report(tmp_path, monkeypatch):
    if os.getuid() == 0:
        pytest.skip("fake non-root desktop report requires non-root test user")
    paths = fake_paths(tmp_path)
    paths.desktop.parent.mkdir(parents=True)
    paths.desktop.write_text(
        f"[Desktop Entry]\nExec={paths.prefix}/current/venv/bin/python {paths.prefix}/current/run.py\n"
    )
    runtime = paths.user_runtime_root / str(os.getuid())
    runtime.mkdir(parents=True)
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
    monkeypatch.setattr("tools.final_host_lifecycle.pwd.getpwnam",
                        lambda _name: SimpleNamespace(pw_uid=os.getuid(), pw_dir=str(tmp_path)))
    stale = False

    def command_runner(command, **kwargs):
        assert command[:6] == (
            "runuser", "-u", "operator", "--",
            f"{paths.prefix}/current/venv/bin/python", f"{paths.prefix}/current/run.py",
        )
        assert command[-2:] == ("--gpu", EXPECTED_GPU)
        env = kwargs["env"]
        report = Path(env["RADEONTUNE_ACCEPTANCE_SELFTEST_REPORT"])
        data = {"nonce": "stale" if stale else env["RADEONTUNE_ACCEPTANCE_SELFTEST_NONCE"],
                "passed": True, "connected": True, "gpu": EXPECTED_GPU,
                "window_visible": True, "tray_started": True, "tray_available": True,
                "controller_started": True, "controller_owns_lease": True}
        report.write_text(json.dumps(data))
        report.chmod(0o600)
        return subprocess.CompletedProcess(command, 0, "", "")

    host = RealHost(tmp_path / "run-root", paths=paths, command_runner=command_runner,
                    desktop_user="operator")
    assert host._desktop_launch()["report"]["passed"] is True
    assert not list(runtime.glob("radeontune-acceptance-*.json"))
    stale = True
    with pytest.raises(RuntimeError, match="did not prove readiness"):
        host._desktop_launch()
    assert not list(runtime.glob("radeontune-acceptance-*.json"))


def test_failure_cleanup_never_enables_external_while_new_daemon_runs(tmp_path):
    commands = []
    def runner(command, **_kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")
    host = RealHost(tmp_path / "run-root", paths=fake_paths(tmp_path), command_runner=runner)
    host._unit = lambda name: (
        {"active": "active", "enabled": "disabled", "pid": 42}
        if name == "tunerd.service" else {"active": "inactive", "enabled": "disabled", "pid": 0}
    )
    with pytest.raises(RuntimeError, match="remains active"):
        host.rollback(external_enabled_before=True)
    assert ("systemctl", "enable", "r9700-tunerd.service") not in commands


def test_failure_cleanup_restores_prior_enablement_after_new_owner_stops(tmp_path):
    commands = []
    old_enabled = False
    def runner(command, **_kwargs):
        nonlocal old_enabled
        commands.append(command)
        if command == ("systemctl", "enable", "r9700-tunerd.service"):
            old_enabled = True
        return subprocess.CompletedProcess(command, 0, "", "")
    host = RealHost(tmp_path / "run-root", paths=fake_paths(tmp_path), command_runner=runner)
    host._unit = lambda name: (
        {"active": "inactive", "enabled": "disabled", "pid": 0}
        if name == "tunerd.service" else
        {"active": "inactive", "enabled": "enabled" if old_enabled else "disabled", "pid": 0}
    )
    host.rollback(external_enabled_before=True)
    assert commands[-1] == ("systemctl", "enable", "r9700-tunerd.service")
    assert ("systemctl", "start", "r9700-tunerd.service") not in commands

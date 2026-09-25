"""Release transactions run entirely inside a temporary package root."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

_coordinator_path = Path(__file__).resolve().parents[1] / "packaging/release/coordinator.py"
_spec = importlib.util.spec_from_file_location("radeontune_release_coordinator", _coordinator_path)
_module = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _module
_spec.loader.exec_module(_module)
InvalidRelease = _module.InvalidRelease
ReleaseCoordinator = _module.ReleaseCoordinator
UpgradeRolledBack = _module.UpgradeRolledBack
RecoveryFailed = _module.RecoveryFailed
from tests.package_sandbox import FakeService, SandboxRoot, UnsafeSandboxPath, run_lifecycle


def _stage(root: Path, version: str) -> Path:
    stage = root / "incoming" / version
    stage.mkdir(parents=True)
    payload = stage / "run.py"
    payload.write_text(f"# {version}\n")
    digest = hashlib.sha256(payload.read_bytes()).hexdigest()
    (stage / "build-manifest.json").write_text(json.dumps({
        "version": version, "artifacts": {"run.py": digest},
    }))
    return stage


def _prepare(release: Path) -> None:
    python = release / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\n")


@pytest.fixture
def layout(tmp_path):
    sandbox = SandboxRoot(tmp_path)
    service = FakeService()
    coordinator = ReleaseCoordinator(
        prefix=sandbox.path("opt/radeontune"),
        service=service,
        health=lambda timeout: service.hello(timeout),
        prepare=_prepare,
        health_timeout=0.2,
    )
    return sandbox, service, coordinator


def test_upgrade_switches_only_after_validation_and_preparation(layout):
    sandbox, service, coordinator = layout
    coordinator.install(_stage(sandbox.root, "1.0.0"), "1.0.0")
    service.events.clear()
    stage = _stage(sandbox.root, "1.1.0")
    receipt = coordinator.upgrade(stage, "1.1.0")
    assert coordinator.current_version == "1.1.0"
    assert receipt.health_confirmed is True
    assert receipt.previous_version == "1.0.0"
    assert service.events == ["stop", "start", "health"]
    assert (coordinator.prefix / "releases/1.1.0/venv/bin/python").is_file()
    assert (coordinator.prefix / "current").is_symlink()


def test_bad_checksum_does_not_touch_running_service(layout):
    sandbox, service, coordinator = layout
    coordinator.install(_stage(sandbox.root, "1.0.0"), "1.0.0")
    service.events.clear()
    stage = _stage(sandbox.root, "1.1.0")
    (stage / "run.py").write_text("tampered\n")
    with pytest.raises(InvalidRelease):
        coordinator.upgrade(stage, "1.1.0")
    assert service.events == []
    assert coordinator.current_version == "1.0.0"


def test_prepared_release_is_rechecked_before_service_transition(layout):
    sandbox, service, coordinator = layout
    coordinator.prepare_stage(_stage(sandbox.root, "1.0.0"), "1.0.0")
    (coordinator.prefix / "releases/1.0.0/run.py").write_text("changed after prepare\n")
    with pytest.raises(InvalidRelease):
        coordinator.activate_prepared("1.0.0")
    assert service.events == []
    assert coordinator.current_version is None


def test_failed_health_restores_previous_link_and_service(layout):
    sandbox, service, coordinator = layout
    coordinator.install(_stage(sandbox.root, "1.0.0"), "1.0.0")
    service.events.clear()
    service.fail_next_health = True
    with pytest.raises(UpgradeRolledBack) as error:
        coordinator.upgrade(_stage(sandbox.root, "1.1.0"), "1.1.0")
    assert coordinator.current_version == "1.0.0"
    assert service.active
    assert service.events[:2] == ["stop", "start"]
    assert service.events.count("stop") == 2
    assert service.events.count("start") == 2
    assert service.events[-2:] == ["start", "health"]
    assert error.value.receipt.health_confirmed is False
    assert error.value.receipt.status == "rolled_back"
    assert json.loads((coordinator.prefix / "last-receipt.json").read_text())["status"] == "installed"
    assert not (coordinator.releases / "1.1.0").exists()


def test_failed_upgrade_keeps_prior_rollback_edge_and_can_retry_same_version(layout):
    sandbox, service, coordinator = layout
    coordinator.install(_stage(sandbox.root, "1.0.0"), "1.0.0")
    coordinator.upgrade(_stage(sandbox.root, "1.1.0"), "1.1.0")
    service.fail_next_health = True
    with pytest.raises(UpgradeRolledBack) as error:
        coordinator.upgrade(_stage(sandbox.root, "1.2.0"), "1.2.0")
    assert error.value.receipt.version == "1.2.0"
    assert error.value.receipt.status == "rolled_back"
    assert coordinator.current_version == "1.1.0"
    assert not (coordinator.releases / "1.2.0").exists()
    assert coordinator._read_receipt() == _module.ReleaseReceipt(
        "1.1.0", "1.0.0", "installed", True,
    )

    retry = coordinator.upgrade(sandbox.path("incoming/1.2.0"), "1.2.0")
    assert retry.status == "installed"
    assert coordinator.current_version == "1.2.0"


def test_failed_upgrade_still_allows_explicit_rollback_of_current_release(layout):
    sandbox, service, coordinator = layout
    coordinator.install(_stage(sandbox.root, "1.0.0"), "1.0.0")
    coordinator.upgrade(_stage(sandbox.root, "1.1.0"), "1.1.0")
    service.fail_next_health = True
    with pytest.raises(UpgradeRolledBack):
        coordinator.upgrade(_stage(sandbox.root, "1.2.0"), "1.2.0")

    receipt = coordinator.rollback()
    assert receipt.status == "rolled_back"
    assert coordinator.current_version == "1.0.0"
    assert service.active


def test_failed_activate_prepared_removes_attempt_for_same_version_prepare(layout):
    sandbox, service, coordinator = layout
    coordinator.install(_stage(sandbox.root, "1.0.0"), "1.0.0")
    stage = _stage(sandbox.root, "1.1.0")
    coordinator.prepare_stage(stage, "1.1.0")
    service.fail_next_health = True
    with pytest.raises(UpgradeRolledBack):
        coordinator.activate_prepared("1.1.0")

    assert not (coordinator.releases / "1.1.0").exists()
    coordinator.prepare_stage(stage, "1.1.0")
    receipt = coordinator.activate_prepared("1.1.0")
    assert receipt.status == "installed"


def test_failed_explicit_rollback_keeps_target_and_successful_edge(layout):
    sandbox, service, coordinator = layout
    coordinator.install(_stage(sandbox.root, "1.0.0"), "1.0.0")
    coordinator.upgrade(_stage(sandbox.root, "1.1.0"), "1.1.0")
    service.fail_next_health = True
    with pytest.raises(UpgradeRolledBack) as error:
        coordinator.rollback()

    assert error.value.receipt.status == "rolled_back"
    assert coordinator.current_version == "1.1.0"
    assert (coordinator.releases / "1.0.0").is_dir()
    assert coordinator._read_receipt() == _module.ReleaseReceipt(
        "1.1.0", "1.0.0", "installed", True,
    )
    assert coordinator.rollback().status == "rolled_back"
    assert coordinator.current_version == "1.0.0"


def test_first_install_failure_removes_only_new_release(layout):
    sandbox, service, coordinator = layout
    unrelated = sandbox.path("opt/another-product/keep")
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text("keep")
    service.fail_next_health = True
    with pytest.raises(UpgradeRolledBack):
        coordinator.install(_stage(sandbox.root, "1.0.0"), "1.0.0")
    assert not (coordinator.prefix / "current").exists()
    assert not (coordinator.prefix / "releases/1.0.0").exists()
    assert unrelated.read_text() == "keep"


def test_explicit_rollback_returns_to_previous_release(layout):
    sandbox, service, coordinator = layout
    coordinator.install(_stage(sandbox.root, "1.0.0"), "1.0.0")
    coordinator.upgrade(_stage(sandbox.root, "1.1.0"), "1.1.0")
    receipt = coordinator.rollback()
    assert coordinator.current_version == "1.0.0"
    assert receipt.status == "rolled_back"
    assert service.active


def test_outer_handover_abort_restores_link_without_restarting_service(layout):
    sandbox, service, coordinator = layout
    coordinator.install(_stage(sandbox.root, "1.0.0"), "1.0.0")
    coordinator.upgrade(_stage(sandbox.root, "1.1.0"), "1.1.0")
    service.stop()
    service.events.clear()
    receipt = coordinator.abort_handover("required GPU guard was not ready")
    assert coordinator.current_version == "1.0.0"
    assert receipt.status == "rolled_back"
    assert not service.active
    assert service.events == []


def test_outer_handover_abort_on_first_install_removes_new_release(layout):
    sandbox, service, coordinator = layout
    coordinator.install(_stage(sandbox.root, "1.0.0"), "1.0.0")
    service.stop()
    coordinator.abort_handover("required GPU guard was not ready")
    assert coordinator.current_version is None
    assert not (coordinator.prefix / "releases/1.0.0").exists()
    assert not service.active


def test_uninstall_preserves_state_when_requested_and_is_idempotent(layout):
    sandbox, service, coordinator = layout
    coordinator.install(_stage(sandbox.root, "1.0.0"), "1.0.0")
    state = coordinator.prefix / "state.json"
    state.write_text("{}")
    coordinator.uninstall(keep_data=True)
    coordinator.uninstall(keep_data=True)
    assert state.read_text() == "{}"
    assert not (coordinator.prefix / "releases").exists()
    assert not (coordinator.prefix / "current").exists()
    assert not service.active


def test_sandbox_rejects_writes_through_symlink(tmp_path):
    sandbox = SandboxRoot(tmp_path / "sandbox")
    outside = tmp_path / "outside"
    outside.mkdir()
    (sandbox.root / "escape").symlink_to(outside, target_is_directory=True)
    with pytest.raises(UnsafeSandboxPath):
        sandbox.path("escape/file")


def test_subprocess_lifecycle_uses_ipc_and_restores_failed_upgrade(tmp_path):
    outcome = run_lifecycle(tmp_path / "package-root")
    assert outcome == {
        "upgrade": "releases/1.1.0",
        "failure_exit": 1,
        "failure_restored": "releases/1.0.0",
        "rollback_exit": 0,
        "rollback_target": "releases/1.0.0",
        "uninstall_exit": 0,
        "current_removed": True,
        "release_tree_removed": True,
    }


def test_failed_stop_during_first_install_recovery_keeps_active_release_files(tmp_path):
    class StubbornService(FakeService):
        def stop(self):
            if self._unhealthy:
                self.events.append("stop")
                raise OSError("service refuses to stop")
            super().stop()

    service = StubbornService()
    coordinator = ReleaseCoordinator(
        tmp_path / "opt/radeontune", service, service.hello, _prepare,
        health_timeout=0.1,
    )
    service.fail_next_health = True
    with pytest.raises(RecoveryFailed):
        coordinator.install(_stage(tmp_path, "1.0.0"), "1.0.0")
    assert coordinator.current_version == "1.0.0"
    assert (coordinator.prefix / "releases/1.0.0/venv/bin/python").is_file()
    assert json.loads((coordinator.prefix / "last-receipt.json").read_text())["status"] == "recovery_failed"

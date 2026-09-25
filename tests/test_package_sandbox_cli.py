"""Artifact-aware package lifecycle evidence stays inside an isolated root."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_release_provenance import release_dir
from tools.build_release import assemble_release
from tools.verify_release import verify_release
from tests.package_sandbox import SandboxRoot, UnsafeSandboxPath, _rootless_command


REPO_ROOT = Path(__file__).resolve().parents[1]
MATRIX = "fresh,upgrade,failed-upgrade,keep-data-uninstall,uninstall,reinstall"


@pytest.fixture
def runnable_artifact(release_dir):
    for name in (
        "packaging/install-linux.sh",
        "packaging/uninstall-linux.sh",
        "packaging/release/coordinator.py",
        "packaging/tunerd.service",
        "packaging/radeontune.svg",
        "packaging/io.github.radeontune.RadeonTune.desktop",
        "tools/verify_release.py",
    ):
        destination = release_dir / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / name, destination)
    archive = next(release_dir.glob("RadeonTune-*.tar.gz"))
    for name in (archive.name, "build-manifest.json", "SHA256SUMS", "sbom.cdx.json", "changelog-excerpt.md"):
        (release_dir / name).unlink()
    assemble_release(release_dir, release_dir.parent / "wheels", commit="a" * 40,
                     source_date_epoch=1, commands=["pytest -q", "PyInstaller packaging/radeontune.spec"],
                     tests_passed=12, python_version="3.12.14")
    assert verify_release(release_dir, run_selftest=False) == []
    return release_dir


def test_cli_refuses_missing_artifact_without_creating_a_package_root(tmp_path):
    root = tmp_path / "package-root"
    out = tmp_path / "package-lifecycle.json"
    result = subprocess.run(
        [sys.executable, "-m", "tests.package_sandbox", "--artifact", str(tmp_path / "missing"),
         "--matrix", MATRIX, "--root", str(root), "--out", str(out)],
        cwd=REPO_ROOT, text=True, capture_output=True, timeout=10,
    )
    assert result.returncode != 0
    assert not root.exists()
    assert not out.exists()


def test_cli_exercises_verified_artifact_matrix_and_writes_truthful_receipts(tmp_path, runnable_artifact):
    root = tmp_path / "package-root"
    out = tmp_path / "package-lifecycle.json"
    result = subprocess.run(
        [sys.executable, "-m", "tests.package_sandbox", "--artifact", str(runnable_artifact),
         "--matrix", MATRIX, "--root", str(root), "--out", str(out)],
        cwd=REPO_ROOT, text=True, capture_output=True, timeout=60,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    report = json.loads(out.read_text())
    assert report["passed"] is True
    assert report["artifact"]["version"] == "1.0.0"
    assert report["artifact"]["manifest_sha256"] == hashlib.sha256(
        (runnable_artifact / "build-manifest.json").read_bytes()
    ).hexdigest()
    cases = {case["name"]: case for case in report["cases"]}
    assert list(cases) == MATRIX.split(",")
    assert all(case["passed"] is True for case in cases.values())
    assert cases["fresh"]["source"] == "verified-artifact"
    assert cases["upgrade"]["source"] == "derived-fixture"
    assert cases["failed-upgrade"]["restored_version"] == cases["upgrade"]["version"]
    assert cases["failed-upgrade"]["healthy_ipc_version"] == cases["upgrade"]["version"]
    assert cases["keep-data-uninstall"]["retained"] == ["var/lib/tunerd"]
    assert cases["uninstall"]["owned_surfaces_remaining"] == []
    assert cases["reinstall"]["version"] == "1.0.0"
    assert (root / "opt/radeontune/current").is_symlink()
    assert out.parent == root.parent


def test_cli_rejects_output_outside_acceptance_run_root(tmp_path, runnable_artifact):
    root = tmp_path / "package-root"
    out = tmp_path / "other" / "package-lifecycle.json"
    result = subprocess.run(
        [sys.executable, "-m", "tests.package_sandbox", "--artifact", str(runnable_artifact),
         "--matrix", MATRIX, "--root", str(root), "--out", str(out)],
        cwd=REPO_ROOT, text=True, capture_output=True, timeout=10,
    )
    assert result.returncode != 0
    assert not root.exists()
    assert not out.exists()


def test_cli_rejects_output_equal_to_package_root_before_mutation(tmp_path, runnable_artifact):
    root = tmp_path / "package-root"
    result = subprocess.run(
        [sys.executable, "-m", "tests.package_sandbox", "--artifact", str(runnable_artifact),
         "--matrix", MATRIX, "--root", str(root), "--out", str(root)],
        cwd=REPO_ROOT, text=True, capture_output=True, timeout=60,
    )
    assert result.returncode != 0
    assert not root.exists()


def test_sandbox_rejects_resolved_write_and_remove_outside_root(tmp_path):
    sandbox = SandboxRoot(tmp_path / "package-root")
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "keep.txt"
    marker.write_text("keep")
    (sandbox.root / "escape").symlink_to(outside, target_is_directory=True)
    with pytest.raises(UnsafeSandboxPath):
        sandbox.write_bytes("escape/new.txt", b"unsafe")
    with pytest.raises(UnsafeSandboxPath):
        sandbox.remove("escape/keep.txt")
    assert marker.read_text() == "keep"
    assert not (outside / "new.txt").exists()


def test_rootless_probe_does_not_execute_a_path_injected_unshare(tmp_path, monkeypatch):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    marker = tmp_path / "injected-command-ran"
    fake = fake_bin / "unshare"
    fake.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")
    command = _rootless_command()
    assert Path(command[0]).resolve() == Path("/usr/bin/unshare").resolve()
    assert not marker.exists()

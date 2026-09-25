"""Offline release provenance checks; no pip, PyInstaller, service, or GPU work."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from tools.build_release import BuildError, DirtyCheckout, _wheel_metadata, assemble_release, check_clean_checkout
from tools.verify_release import frozen_selftest, main as verify_main, verify_release


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, text=True, capture_output=True, check=True).stdout.strip()


@pytest.fixture
def clean_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Release Test")
    (repo / "tracked.txt").write_text("committed\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "initial")
    return repo


def test_release_builder_refuses_dirty_checkout(clean_repo):
    (clean_repo / "untracked.txt").write_text("dirty")
    with pytest.raises(DirtyCheckout):
        check_clean_checkout(clean_repo)


def test_release_builder_rejects_modified_tracked_file(clean_repo):
    (clean_repo / "tracked.txt").write_text("modified")
    with pytest.raises(DirtyCheckout):
        check_clean_checkout(clean_repo)


def test_release_builder_requires_git_root(clean_repo):
    subdirectory = clean_repo / "subdirectory"
    subdirectory.mkdir()
    with pytest.raises(BuildError, match="Git root"):
        check_clean_checkout(subdirectory)


def test_sbom_reads_distribution_metadata_without_vendored_metadata(tmp_path):
    wheel = tmp_path / "example-1.2.3-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("example-1.2.3.dist-info/METADATA", "Name: example\nVersion: 1.2.3\nLicense: MIT\n")
        archive.writestr("example/_vendor/other-9.0.dist-info/METADATA", "Name: other\nVersion: 9.0\n")
    assert _wheel_metadata(wheel)["name"] == "example"


def test_build_cli_refuses_dirty_checkout_without_publishing(clean_repo, tmp_path):
    (clean_repo / "untracked.txt").write_text("dirty")
    tool = Path(__file__).resolve().parents[1] / "tools/build_release.py"
    out = tmp_path / "out"
    result = subprocess.run(
        [sys.executable, str(tool), "--repo", str(clean_repo), "--commit", "HEAD",
         "--out", str(out), "--work-root", str(tmp_path / "work")],
        text=True, capture_output=True,
    )
    assert result.returncode == 2
    assert "clean Git checkout" in result.stderr
    assert not out.exists()


def test_build_cli_rejects_invalid_revision(clean_repo, tmp_path):
    tool = Path(__file__).resolve().parents[1] / "tools/build_release.py"
    out = tmp_path / "out"
    result = subprocess.run(
        [sys.executable, str(tool), "--repo", str(clean_repo), "--commit", "missing-ref",
         "--out", str(out), "--work-root", str(tmp_path / "work")],
        text=True, capture_output=True,
    )
    assert result.returncode == 2
    assert "git rev-parse" in result.stderr
    assert not out.exists()


def test_build_cli_preserves_existing_nonempty_version(clean_repo, tmp_path):
    (clean_repo / "shared").mkdir()
    (clean_repo / "shared/version.py").write_text('__version__ = "1.0.0"\n')
    _git(clean_repo, "add", ".")
    _git(clean_repo, "commit", "-qm", "add version")
    out = tmp_path / "out"
    existing = out / "1.0.0"
    existing.mkdir(parents=True)
    marker = existing / "keep.txt"
    marker.write_text("existing release")
    tool = Path(__file__).resolve().parents[1] / "tools/build_release.py"
    result = subprocess.run(
        [sys.executable, str(tool), "--repo", str(clean_repo), "--commit", "HEAD",
         "--out", str(out), "--work-root", str(tmp_path / "work")],
        text=True, capture_output=True,
    )
    assert result.returncode == 2
    assert "non-empty" in result.stderr
    assert marker.read_text() == "existing release"


@pytest.fixture
def release_dir(tmp_path):
    stage = tmp_path / "1.0.0"
    (stage / "shared").mkdir(parents=True)
    (stage / "frozen/radeontune").mkdir(parents=True)
    (stage / "frozen/tunerd").mkdir(parents=True)
    (stage / "shared/version.py").write_text('__version__ = "1.0.0"\n')
    (stage / "pyproject.toml").write_text('[project]\nname = "radeontune"\ndynamic = ["version"]\n')
    (stage / "requirements.lock").write_text("example==1.2.3 --hash=sha256:" + "a" * 64 + "\n")
    (stage / "CHANGELOG.md").write_text("# Changelog\n\n## [1.0.0]\n\n- Initial release.\n")
    (stage / "LICENSE").write_text("MIT\n")
    for name in (
        "packaging/install-linux.sh",
        "packaging/release/coordinator.py",
        "packaging/tunerd.service",
        "packaging/radeontune.svg",
        "packaging/io.github.radeontune.RadeonTune.desktop",
        "tools/verify_release.py",
    ):
        path = stage / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"test release asset: {name}\n")
    gui = stage / "frozen/radeontune/radeontune"
    gui.write_text("""#!/usr/bin/env python3
import json
import os
import sys
if sys.argv[1:] != ['--mock', '--selftest']:
    sys.exit(1)
with open(os.environ['RADEONTUNE_ACCEPTANCE_SELFTEST_REPORT'], 'w') as output:
    json.dump({
        'nonce': os.environ['RADEONTUNE_ACCEPTANCE_SELFTEST_NONCE'],
        'passed': True, 'connected': True, 'gpu': '0000:c7:00.0',
        'window_visible': True, 'tray_started': True,
        'controller_started': True, 'controller_owns_lease': True,
        'mock_child_pid': os.getpid(), 'mock_child_exit_code': None,
    }, output)
""")
    gui.chmod(0o755)
    daemon = stage / "frozen/tunerd/tunerd"
    daemon.write_text("#!/usr/bin/env python3\n")
    daemon.chmod(0o755)
    wheel_dir = tmp_path / "wheels"
    wheel_dir.mkdir()
    wheel = wheel_dir / "example-1.2.3-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("example-1.2.3.dist-info/METADATA", "Name: example\nVersion: 1.2.3\nLicense: MIT\nHome-page: https://example.invalid/source\n")
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    (stage / "requirements.lock").write_text(f"example==1.2.3 --hash=sha256:{digest}\n")
    assemble_release(stage, wheel_dir, commit="a" * 40, source_date_epoch=1,
                     commands=["pytest -q", "PyInstaller packaging/radeontune.spec"], tests_passed=12,
                     python_version="3.12.14")
    return stage


def test_manifest_matches_every_artifact(release_dir):
    assert verify_release(release_dir) == []
    manifest = json.loads((release_dir / "build-manifest.json").read_text())
    files = {p.relative_to(release_dir).as_posix() for p in release_dir.rglob("*") if p.is_file()}
    assert set(manifest["artifacts"]) == files - {"build-manifest.json", "SHA256SUMS"}
    sbom = json.loads((release_dir / "sbom.cdx.json").read_text())
    assert sbom["bomFormat"] == "CycloneDX"
    assert sbom["components"][0]["licenses"]
    assert sbom["components"][0]["externalReferences"]


def test_release_tree_satisfies_coordinator_stage_contract(release_dir, tmp_path):
    path = Path(__file__).resolve().parents[1] / "packaging/release/coordinator.py"
    spec = importlib.util.spec_from_file_location("release_coordinator_provenance_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    coordinator = module.ReleaseCoordinator(tmp_path / "prefix", service=None, health=lambda _: True, prepare=lambda _: None)
    coordinator._validate_stage(release_dir, "1.0.0")


def test_metadata_and_archive_are_byte_stable_for_same_inputs(release_dir, tmp_path):
    rebuilt = tmp_path / "rebuilt" / "1.0.0"
    shutil.copytree(release_dir, rebuilt)
    archive_name = next(release_dir.glob("RadeonTune-*.tar.gz")).name
    for name in (archive_name, "build-manifest.json", "SHA256SUMS", "sbom.cdx.json", "changelog-excerpt.md"):
        (rebuilt / name).unlink()
    assemble_release(rebuilt, release_dir.parent / "wheels", commit="a" * 40,
                     source_date_epoch=1, commands=["pytest -q", "PyInstaller packaging/radeontune.spec"],
                     tests_passed=12, python_version="3.12.14")
    for name in (archive_name, "build-manifest.json", "SHA256SUMS", "sbom.cdx.json"):
        assert (rebuilt / name).read_bytes() == (release_dir / name).read_bytes()


def test_verifier_rejects_wrong_version_directory(release_dir):
    renamed = release_dir.with_name("2.0.0")
    release_dir.rename(renamed)
    assert "version" in " ".join(verify_release(renamed)).lower()


@pytest.mark.parametrize("name", (
    "packaging/install-linux.sh",
    "packaging/release/coordinator.py",
    "packaging/tunerd.service",
    "packaging/radeontune.svg",
    "packaging/io.github.radeontune.RadeonTune.desktop",
    "tools/verify_release.py",
))
def test_verifier_requires_installer_assets(release_dir, name):
    (release_dir / name).unlink()
    assert f"required file missing: {name}" in verify_release(release_dir)


def test_verifier_rejects_missing_build_evidence(release_dir):
    path = release_dir / "build-manifest.json"
    manifest = json.loads(path.read_text())
    manifest["tests"] = {"passed": 0}
    manifest["commands"] = []
    path.write_text(json.dumps(manifest))
    failures = " ".join(verify_release(release_dir)).lower()
    assert "test" in failures and "commands" in failures


def test_verifier_rejects_wrong_python_build_version(release_dir):
    path = release_dir / "build-manifest.json"
    manifest = json.loads(path.read_text())
    manifest["python"] = "3.14.7"
    path.write_text(json.dumps(manifest))
    assert "python" in " ".join(verify_release(release_dir)).lower()


def test_verifier_rejects_corrupt_archive_even_if_hash_updated(release_dir):
    archive = next(release_dir.glob("RadeonTune-*.tar.gz"))
    archive.write_bytes(b"not a tar archive")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest_path = release_dir / "build-manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["artifacts"][archive.name] = digest
    manifest_path.write_text(json.dumps(manifest))
    (release_dir / "SHA256SUMS").write_text("".join(
        f"{value}  {name}\n" for name, value in sorted(manifest["artifacts"].items())
    ))
    assert "archive" in " ".join(verify_release(release_dir)).lower()


@pytest.mark.parametrize("mutate,expected", [
    (lambda release: (release / "LICENSE").write_text("changed"), "checksum"),
    (lambda release: (release / "extra.txt").write_text("extra"), "unlisted"),
    (lambda release: (release / "sbom.cdx.json").unlink(), "sbom"),
    (lambda release: (release / "frozen/radeontune/radeontune").write_text("#!/bin/sh\nexit 1\n"), "checksum"),
])
def test_verifier_rejects_tampering(release_dir, mutate, expected):
    mutate(release_dir)
    assert expected in " ".join(verify_release(release_dir)).lower()


def test_verifier_checks_frozen_mock_selftest_even_with_updated_hash(release_dir):
    gui = release_dir / "frozen/radeontune/radeontune"
    gui.write_text("#!/bin/sh\nexit 1\n")
    gui.chmod(0o755)
    archive_name = next(release_dir.glob("RadeonTune-*.tar.gz")).name
    for name in (archive_name, "build-manifest.json", "SHA256SUMS", "sbom.cdx.json", "changelog-excerpt.md"):
        (release_dir / name).unlink()
    assemble_release(release_dir, release_dir.parent / "wheels", commit="a" * 40,
                     source_date_epoch=1, commands=["pytest -q", "PyInstaller packaging/radeontune.spec"],
                     tests_passed=12, python_version="3.12.14")
    assert verify_release(release_dir, run_selftest=False) == []
    assert "mock self-test" in " ".join(verify_release(release_dir)).lower()


@pytest.mark.parametrize("body, expected", [
    ("import sys; sys.exit(0)\n", "no valid report"),
    ("import json, os\njson.dump({'nonce': 'wrong', 'passed': True}, open(os.environ['RADEONTUNE_ACCEPTANCE_SELFTEST_REPORT'], 'w'))\n", "nonce-bound"),
    ("import json, os\njson.dump({'nonce': os.environ['RADEONTUNE_ACCEPTANCE_SELFTEST_NONCE'], 'passed': True, 'connected': True}, open(os.environ['RADEONTUNE_ACCEPTANCE_SELFTEST_REPORT'], 'w'))\n", "nonce-bound"),
])
def test_frozen_selftest_requires_runtime_report(tmp_path, body, expected):
    executable = tmp_path / "fake-gui"
    executable.write_text("#!/usr/bin/env python3\n" + body)
    executable.chmod(0o755)
    _, failure = frozen_selftest(executable, cwd=tmp_path)
    assert failure is not None and expected in failure


def test_frozen_selftest_ignores_desktop_gtk_theme_in_offscreen_mode(tmp_path):
    executable = tmp_path / "theme-sensitive-gui"
    executable.write_text("""#!/usr/bin/env python3
import json
import os
import sys
if os.environ.get('QT_QPA_PLATFORMTHEME'):
    sys.exit(9)
with open(os.environ['RADEONTUNE_ACCEPTANCE_SELFTEST_REPORT'], 'w') as output:
    json.dump({
        'nonce': os.environ['RADEONTUNE_ACCEPTANCE_SELFTEST_NONCE'],
        'passed': True, 'connected': True, 'gpu': '0000:c7:00.0',
        'window_visible': True, 'tray_started': True,
        'controller_started': True, 'controller_owns_lease': True,
        'mock_child_pid': os.getpid(), 'mock_child_exit_code': None,
    }, output)
""")
    executable.chmod(0o755)
    _, failure = frozen_selftest(
        executable, cwd=tmp_path,
        env={**os.environ, "QT_QPA_PLATFORMTHEME": "gtk3"},
    )
    assert failure is None


def test_verifier_does_not_execute_failed_stage(release_dir, tmp_path):
    marker = tmp_path / "executed"
    gui = release_dir / "frozen/radeontune/radeontune"
    gui.write_text(f"#!/bin/sh\ntouch {marker}\n")
    gui.chmod(0o755)
    failures = verify_release(release_dir)
    assert any("checksum" in failure for failure in failures)
    assert not marker.exists()


def test_installer_safe_verifier_mode_skips_frozen_code(release_dir, monkeypatch, capsys):
    def forbidden_run(*args, **kwargs):
        raise AssertionError("installer-safe verification must not execute staged code")

    monkeypatch.setattr("tools.verify_release.subprocess.run", forbidden_run)
    assert verify_main(["--no-selftest", str(release_dir)]) == 0
    assert "verified release" in capsys.readouterr().out


def test_verify_cli_prints_failures(release_dir):
    (release_dir / "LICENSE").write_text("changed")
    tool = Path(__file__).resolve().parents[1] / "tools/verify_release.py"
    result = subprocess.run([sys.executable, str(tool), str(release_dir)], text=True, capture_output=True)
    assert result.returncode == 1
    assert "checksum" in result.stdout.lower()

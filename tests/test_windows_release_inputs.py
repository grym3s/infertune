"""Windows wheel lock and source package contract for the PowerShell installer."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tools.build_windows_release import build_windows_release
from tools.lock_windows_release import windows_requirements


ROOT = Path(__file__).resolve().parents[1]
PWSH = shutil.which("pwsh")


def _source(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    files = {
        "client/__init__.py": "",
        "client/cli.py": "# client",
        "client/ipc_client.py": "# pipe client",
        "daemon/__init__.py": "",
        "daemon/windows_service.py": "# service",
        "daemon/tunerd.py": "# daemon",
        "daemon/ipc_server.py": "# pipe server",
        "shared/__init__.py": "",
        "shared/protocol.py": "# protocol",
        "shared/version.py": '__version__ = "1.0.0"\n',
        "run.py": "# launcher",
        "packaging/windows/install-service.ps1": "# installer",
        "README.md": "RadeonTune",
        "LICENSE": "MIT",
        "pyproject.toml": (
            '[build-system]\nrequires=["setuptools>=68"]\n[project]\n'
            'name="radeontune"\ndynamic=["version"]\n'
            '[tool.setuptools.dynamic]\nversion={attr="shared.version.__version__"}\n'
        ),
        "requirements-windows.lock": "".join(
            f"{name}==1.0 --hash=sha256:{'a' * 64}\n"
            for name in ("numpy", "pyqtgraph", "pyside6", "pywin32", "setuptools")
        ),
    }
    for name, body in files.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    return source


def test_windows_requirements_include_win32_marker_and_build_backend() -> None:
    project = {
        "dependencies": ["numpy>=1.24", "pywin32>=308; sys_platform == 'win32'"],
        "optional-dependencies": {},
    }
    assert windows_requirements(project) == ["numpy>=1.24", "pywin32>=308", "setuptools>=68"]


def test_windows_lock_has_exact_sorted_hashed_wheels() -> None:
    lines = (ROOT / "requirements-windows.lock").read_text().splitlines()
    names = [line.partition("==")[0] for line in lines]
    assert names == sorted(set(names))
    assert {"pywin32", "setuptools", "pyside6", "numpy"} <= set(names)
    assert all(" --hash=sha256:" in line and len(line.rsplit(":", 1)[1]) == 64 for line in lines)


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 is unavailable")
def test_built_windows_package_passes_installer_verifier(tmp_path: Path) -> None:
    package, archive = build_windows_release(_source(tmp_path), tmp_path / "out")
    result = subprocess.run(
        [PWSH, "-NoProfile", "-File", str(ROOT / "packaging/windows/Test-RadeonTunePackage.ps1"),
         "-PackageDir", str(package)],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    manifest = json.loads((package / "build-manifest.json").read_text())
    assert manifest["version"] == "1.0.0"
    assert manifest["artifacts"]["run.py"] == hashlib.sha256(b"# launcher").hexdigest()
    assert archive.is_file()


def test_windows_archive_is_reproducible(tmp_path: Path) -> None:
    source = _source(tmp_path)
    _, first = build_windows_release(source, tmp_path / "out1")
    _, second = build_windows_release(source, tmp_path / "out2")
    assert first.read_bytes() == second.read_bytes()


def test_builder_rejects_symlink_in_selected_source(tmp_path: Path) -> None:
    source = _source(tmp_path)
    (source / "client" / "outside").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        build_windows_release(source, tmp_path / "out")


def test_release_cli_uses_only_a_clean_commit(tmp_path: Path) -> None:
    source = _source(tmp_path)
    for command in (
        ["git", "init", "-q", str(source)],
        ["git", "-C", str(source), "config", "user.email", "build@example.test"],
        ["git", "-C", str(source), "config", "user.name", "Build Test"],
        ["git", "-C", str(source), "add", "."],
        ["git", "-C", str(source), "commit", "-qm", "source"],
    ):
        subprocess.run(command, check=True, capture_output=True)
    command = [sys.executable, "-m", "tools.build_windows_release", "--repo", str(source),
               "--out", str(tmp_path / "out")]
    built = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    assert built.returncode == 0, built.stderr
    assert (tmp_path / "out" / "1.0.0" / "build-manifest.json").is_file()
    (source / "run.py").write_text("dirty")
    refused = subprocess.run(command[:-1] + [str(tmp_path / "other")], cwd=ROOT,
                             capture_output=True, text=True)
    assert refused.returncode != 0
    assert "clean Git checkout" in refused.stderr

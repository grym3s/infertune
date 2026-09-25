"""Windows package validation on Linux; SCM lifecycle needs a Windows runner."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
WINDOWS = ROOT / "packaging" / "windows"
PWSH = shutil.which("pwsh")


def _package(tmp_path: Path) -> Path:
    package = tmp_path / "package"
    files = {
        "client/__init__.py": b"",
        "daemon/__init__.py": b"",
        "daemon/windows_service.py": b"service host",
        "shared/__init__.py": b"",
        "run.py": b"launcher",
        "pyproject.toml": b"project",
        "requirements-windows.lock": b"\n".join(
            name.encode() + b"==1.0 --hash=sha256:" + b"a" * 64
            for name in ("numpy", "pyqtgraph", "pyside6", "pywin32", "setuptools")
        ) + b"\n",
    }
    artifacts = {}
    for name, data in files.items():
        target = package / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        artifacts[name] = hashlib.sha256(data).hexdigest()
    (package / "build-manifest.json").write_text(
        json.dumps({"version": "1.0.0", "artifacts": artifacts})
    )
    return package


def _validate(package: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [PWSH, "-NoProfile", "-File", str(WINDOWS / "Test-RadeonTunePackage.ps1"),
         "-PackageDir", str(package)],
        capture_output=True,
        text=True,
        timeout=30,
    )


def _stage_host_files(tmp_path: Path) -> tuple[Path, Path]:
    release = tmp_path / "release"
    site = release / "venv" / "Lib" / "site-packages"
    base = tmp_path / "base-python"
    for relative in (
        "win32/pythonservice.exe", "pywin32_system32/pywintypes312.dll",
        "pywin32_system32/pythoncom312.dll",
    ):
        path = site / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(relative.encode())
    (release / "venv" / "Scripts").mkdir(parents=True)
    base.mkdir()
    for name in ("python312.dll", "VCRUNTIME140.dll", "VCRUNTIME140_1.dll"):
        (base / name).write_bytes(name.encode())
    return release, base


def _copy_host_files(release: Path, base: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, RADEONTUNE_PS_SCRIPT=str(WINDOWS / "install-service.ps1"),
               RADEONTUNE_FAKE_RELEASE=str(release), RADEONTUNE_FAKE_BASE=str(base))
    command = r'''
$tokens=$null; $errors=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile($env:RADEONTUNE_PS_SCRIPT,[ref]$tokens,[ref]$errors)
if($errors.Count){throw $errors[0]}
$definitions=$ast.FindAll({param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -in @('Install-Pywin32Host','Assert-Pywin32Host')},$true)
foreach($definition in $definitions){Invoke-Expression $definition.Extent.Text}
function Get-PythonDllTag { '312' }
function Get-ReleasePython { 'FakePython' }
function FakePython {
    $global:LASTEXITCODE=0
    if(($args -join ' ') -match 'sys.base_prefix'){Join-Path $env:RADEONTUNE_FAKE_BASE 'python312.dll'}else{'312'}
}
Install-Pywin32Host $env:RADEONTUNE_FAKE_RELEASE
Assert-Pywin32Host $env:RADEONTUNE_FAKE_RELEASE
'''
    return subprocess.run([PWSH, "-NoProfile", "-Command", command], env=env,
                          capture_output=True, text=True, timeout=30)


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 is unavailable")
def test_valid_package_passes_manifest_verification(tmp_path: Path) -> None:
    result = _validate(_package(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "1.0.0" in result.stdout


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 is unavailable")
def test_tampered_package_is_rejected(tmp_path: Path) -> None:
    package = _package(tmp_path)
    (package / "run.py").write_text("modified")
    result = _validate(package)
    assert result.returncode != 0
    assert "run.py" in result.stderr


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 is unavailable")
def test_manifest_path_escape_is_rejected(tmp_path: Path) -> None:
    package = _package(tmp_path)
    manifest = json.loads((package / "build-manifest.json").read_text())
    manifest["artifacts"] = {"../outside.py": "0" * 64, **manifest["artifacts"]}
    (package / "build-manifest.json").write_text(json.dumps(manifest))
    result = _validate(package)
    assert result.returncode != 0
    assert "outside.py" in result.stderr


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 is unavailable")
def test_unlisted_package_file_is_rejected(tmp_path: Path) -> None:
    package = _package(tmp_path)
    (package / "surprise.py").write_text("extra")
    result = _validate(package)
    assert result.returncode != 0
    assert "surprise.py" in result.stderr


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 is unavailable")
def test_missing_build_backend_lock_is_rejected(tmp_path: Path) -> None:
    package = _package(tmp_path)
    lock = package / "requirements-windows.lock"
    lock.write_text("\n".join(lock.read_text().splitlines()[:-1]) + "\n")
    manifest = json.loads((package / "build-manifest.json").read_text())
    manifest["artifacts"]["requirements-windows.lock"] = hashlib.sha256(lock.read_bytes()).hexdigest()
    (package / "build-manifest.json").write_text(json.dumps(manifest))
    result = _validate(package)
    assert result.returncode != 0
    assert "setuptools" in result.stderr


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 is unavailable")
def test_package_directory_symlink_is_rejected(tmp_path: Path) -> None:
    package = _package(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (package / "extra").symlink_to(outside, target_is_directory=True)
    result = _validate(package)
    assert result.returncode != 0
    assert "extra" in result.stderr


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 is unavailable")
def test_staged_service_host_copies_direct_loader_dependencies(tmp_path: Path) -> None:
    release, base = _stage_host_files(tmp_path)
    result = _copy_host_files(release, base)
    assert result.returncode == 0, result.stderr
    scripts = release / "venv" / "Scripts"
    for name in (
        "pythonservice.exe", "pywintypes312.dll", "pythoncom312.dll",
        "python312.dll", "VCRUNTIME140.dll", "VCRUNTIME140_1.dll",
    ):
        assert (scripts / name).is_file(), name
    assert (scripts / "python312.dll").read_bytes() == (base / "python312.dll").read_bytes()


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 is unavailable")
def test_staging_refuses_missing_vc_runtime(tmp_path: Path) -> None:
    release, base = _stage_host_files(tmp_path)
    (base / "VCRUNTIME140_1.dll").unlink()
    result = _copy_host_files(release, base)
    assert result.returncode != 0
    assert "VCRUNTIME140_1.dll" in result.stderr


@pytest.mark.skipif(PWSH is None, reason="PowerShell 7 is unavailable")
def test_windows_scripts_parse(tmp_path: Path) -> None:
    for name in ("install-service.ps1", "uninstall-service.ps1", "Test-RadeonTunePackage.ps1"):
        env = dict(os.environ, RADEONTUNE_PS_SCRIPT=str(WINDOWS / name))
        result = subprocess.run(
            [PWSH, "-NoProfile", "-Command",
             "$tokens=$null; $errors=$null; "
             "$null=[System.Management.Automation.Language.Parser]::ParseFile("
             "$env:RADEONTUNE_PS_SCRIPT,[ref]$tokens,[ref]$errors); "
             "if($errors.Count){$errors | ForEach-Object {Write-Error $_}; exit 1}"],
            env=env, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, f"{name}: {result.stderr}"


def test_installer_targets_service_host_and_current_release() -> None:
    source = (WINDOWS / "install-service.ps1").read_text()
    assert "daemon.windows_service" in source
    assert "tunerd-service.bat" not in source
    assert "sc.exe create" not in source
    assert "Test-RadeonTunePackage.ps1" in source
    assert "releases" in source and "current" in source
    assert "pywin32_system32" in source
    assert "venv\\Scripts" in source and "pythonservice.exe" in source
    assert "sys.base_prefix" in source and '"python$tag.dll"' in source
    assert "VCRUNTIME140.dll" in source and "VCRUNTIME140_1.dll" in source
    assert "pywin32_postinstall" not in source


def test_uninstaller_is_present_and_scoped() -> None:
    source = (WINDOWS / "uninstall-service.ps1").read_text()
    assert "-KeepData" in source or "[switch]$KeepData" in source
    assert "daemon.windows_service" in source
    assert "RadeonTune.lnk" in source

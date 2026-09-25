"""Build a deterministic Windows beta source package for install-service.ps1.

The CLI archives a committed clean Git tree. It does not install or start the
service. The package manifest covers every file copied into the release ZIP.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIRS = ("client", "daemon", "shared", "packaging/windows")
PACKAGE_FILES = ("run.py", "pyproject.toml", "README.md", "LICENSE", "requirements-windows.lock")
REQUIRED_FILES = (
    "client/__init__.py", "client/cli.py", "client/ipc_client.py",
    "daemon/__init__.py", "daemon/windows_service.py", "daemon/tunerd.py",
    "daemon/ipc_server.py", "shared/__init__.py", "shared/protocol.py",
    "shared/version.py", *PACKAGE_FILES,
)
LOCK_LINE = re.compile(r"^[a-z0-9][a-z0-9-]*==[^\s]+ --hash=sha256:[0-9a-f]{64}$")
SAFE_VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?$")


def _version(source: Path) -> str:
    project = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))
    declared = project.get("tool", {}).get("setuptools", {}).get("dynamic", {}).get("version")
    if project["project"].get("dynamic") != ["version"] or declared != {
        "attr": "shared.version.__version__"
    }:
        raise ValueError("pyproject.toml must use shared.version.__version__")
    tree = ast.parse((source / "shared/version.py").read_text(encoding="utf-8"))
    values = [
        node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "__version__" for target in node.targets)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    ]
    if len(values) != 1 or not SAFE_VERSION.fullmatch(values[0]):
        raise ValueError("shared.version.__version__ must be one safe literal version")
    return values[0]


def _validate_lock(source: Path) -> None:
    lines = [line.strip() for line in (source / "requirements-windows.lock").read_text().splitlines()]
    entries = [line for line in lines if line and not line.startswith("#")]
    if not entries or any(not LOCK_LINE.fullmatch(line) for line in entries):
        raise ValueError("Windows lock must contain exact SHA-256 wheel pins")
    names = [line.partition("==")[0] for line in entries]
    required = {"numpy", "pyqtgraph", "pyside6", "pywin32", "setuptools"}
    if names != sorted(set(names)) or not required <= set(names):
        raise ValueError("Windows lock must be sorted, unique, and include runtime/build dependencies")


def _files_to_copy(source: Path) -> list[Path]:
    files = [source / item for item in PACKAGE_FILES]
    for directory in PACKAGE_DIRS:
        base = source / directory
        if not base.is_dir():
            raise FileNotFoundError(base)
        for path in base.rglob("*"):
            if path.is_symlink():
                raise ValueError(f"release source contains a symlink: {path}")
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                files.append(path)
    for item in REQUIRED_FILES:
        if not (source / item).is_file():
            raise FileNotFoundError(source / item)
    for path in files:
        if path.is_symlink() or any(parent.is_symlink() for parent in path.parents if parent != source):
            raise ValueError(f"release source contains a symlink: {path}")
    return sorted(files, key=lambda path: path.relative_to(source).as_posix())


def _write_zip(package: Path, target: Path) -> None:
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in sorted(package.rglob("*")):
            if not path.is_file():
                continue
            info = zipfile.ZipInfo(path.relative_to(package).as_posix(), date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)


def build_windows_release(source: Path, output_root: Path, *, commit: str | None = None) -> tuple[Path, Path]:
    """Build a manifest-covered source directory and byte-stable ZIP."""
    source = source.resolve()
    version = _version(source)
    _validate_lock(source)
    files = _files_to_copy(source)
    output_root.mkdir(parents=True, exist_ok=True)
    package = output_root / version
    archive = output_root / f"RadeonTune-{version}-win_amd64.zip"
    if package.exists() or archive.exists():
        raise FileExistsError(f"release output already exists for {version}")
    with tempfile.TemporaryDirectory(prefix=".winpackage-", dir=output_root) as scratch:
        stage = Path(scratch) / version
        stage.mkdir()
        artifacts: dict[str, str] = {}
        for path in files:
            relative = path.relative_to(source)
            destination = stage / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)
            artifacts[relative.as_posix()] = hashlib.sha256(destination.read_bytes()).hexdigest()
        manifest = {"version": version, "platform": "win_amd64", "artifacts": artifacts}
        if commit:
            manifest["commit"] = commit
        (stage / "build-manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        staged_archive = Path(scratch) / archive.name
        _write_zip(stage, staged_archive)
        stage.rename(package)
        try:
            staged_archive.rename(archive)
        except Exception:
            shutil.rmtree(package)
            raise
    return package, archive


def _committed_source(repo: Path, commit: str, destination: Path) -> str:
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout
    if status.strip():
        raise ValueError("Windows release requires a clean Git checkout")
    revision = subprocess.run(
        ["git", "rev-parse", "--verify", f"{commit}^{{commit}}"],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()
    payload = subprocess.run(
        ["git", "archive", "--format=tar", revision], cwd=repo, capture_output=True, check=True
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:") as archive:
        for member in archive.getmembers():
            target = (destination / member.name).resolve()
            if not target.is_relative_to(destination) or not (member.isfile() or member.isdir()):
                raise ValueError(f"unsafe Git archive member: {member.name}")
        archive.extractall(destination, filter="data")
    return revision


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("--commit", default="HEAD")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="radeontune-winbuild-") as scratch:
        source = Path(scratch)
        revision = _committed_source(args.repo.resolve(), args.commit, source)
        package, archive = build_windows_release(source, args.out, commit=revision)
    print(f"built {package} and {archive} from {revision}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Build a manifest-covered Linux release from one clean Git revision."""

from __future__ import annotations

import argparse
import gzip
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from email.parser import Parser
from pathlib import Path

try:
    from tools.verify_release import _lock, _version, frozen_selftest, sha256_file, verify_release
except ModuleNotFoundError:  # direct `python tools/build_release.py` invocation
    from verify_release import _lock, _version, frozen_selftest, sha256_file, verify_release


ROOT = Path(__file__).resolve().parents[1]


class BuildError(RuntimeError):
    """A release input or build step failed before publication."""


class DirtyCheckout(BuildError):
    """Tracked or untracked files differ from the selected Git checkout."""


def check_clean_checkout(repo: Path) -> None:
    root = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=repo, text=True, capture_output=True,
    )
    if root.returncode != 0 or Path(root.stdout.strip()).resolve() != repo.resolve():
        raise BuildError("release source must be the Git root")
    result = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=repo, text=True, capture_output=True,
    )
    if result.returncode != 0:
        raise BuildError(f"cannot inspect Git checkout: {result.stderr.strip()}")
    if result.stdout.strip():
        raise DirtyCheckout("release requires a clean Git checkout, including no untracked files")


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, text=True, capture_output=True)
    if result.returncode != 0:
        raise BuildError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _extract_archive(archive_path: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path) as archive:
        for member in archive.getmembers():
            relative = Path(member.name)
            if relative.is_absolute() or ".." in relative.parts or not (member.isfile() or member.isdir()):
                raise BuildError(f"unsafe Git archive member: {member.name}")
        archive.extractall(destination, filter="data")


def _wheel_metadata(wheel: Path) -> dict[str, str]:
    with zipfile.ZipFile(wheel) as archive:
        names = [name for name in archive.namelist()
                 if name.count("/") == 1 and name.endswith(".dist-info/METADATA")]
        if len(names) != 1:
            raise BuildError(f"wheel has no unique METADATA: {wheel.name}")
        metadata = Parser().parsestr(archive.read(names[0]).decode("utf-8"))
    name, version = metadata.get("Name"), metadata.get("Version")
    if not name or not version:
        raise BuildError(f"wheel metadata lacks name/version: {wheel.name}")
    source = metadata.get("Home-page") or next(
        (part.split(",", 1)[1].strip() for part in metadata.get_all("Project-URL", []) if part.lower().startswith("source,")),
        f"https://pypi.org/project/{name}/{version}/",
    )
    return {
        "name": re.sub(r"[-_.]+", "-", name).lower(),
        "version": version,
        "license": metadata.get("License-Expression") or metadata.get("License") or "NOASSERTION",
        "source": source,
    }


def _sbom(lock_path: Path, wheel_dir: Path, version: str) -> dict:
    locked = _lock(lock_path)
    components = []
    matched: set[tuple[str, str]] = set()
    for wheel in sorted(wheel_dir.glob("*.whl")):
        info = _wheel_metadata(wheel)
        key = info["name"], info["version"]
        digest = sha256_file(wheel)
        if key not in locked or locked[key] != digest or key in matched:
            raise BuildError(f"wheel differs from requirements.lock: {wheel.name}")
        matched.add(key)
        components.append({
            "type": "library", "name": info["name"], "version": info["version"],
            "purl": f"pkg:pypi/{info['name']}@{info['version']}",
            "hashes": [{"alg": "SHA-256", "content": digest}],
            "licenses": [{"license": {"name": info["license"]}}],
            "externalReferences": [{"type": "distribution", "url": info["source"]}],
            "properties": [{"name": "radeontune:wheel", "value": wheel.name}],
        })
    if matched != set(locked):
        raise BuildError(f"missing locked wheels: {sorted(set(locked) - matched)}")
    return {
        "bomFormat": "CycloneDX", "specVersion": "1.5", "version": 1,
        "metadata": {"component": {"type": "application", "name": "radeontune", "version": version}},
        "components": components,
    }


def _changelog_excerpt(stage: Path, version: str) -> str:
    content = (stage / "CHANGELOG.md").read_text(encoding="utf-8")
    marker = re.search(rf"^##\s+\[?{re.escape(version)}\]?\b.*$", content, re.MULTILINE)
    if marker is None:
        raise BuildError(f"CHANGELOG.md has no {version} entry")
    next_entry = re.search(r"^##\s+", content[marker.end():], re.MULTILINE)
    end = marker.end() + next_entry.start() if next_entry else len(content)
    return content[marker.start():end].strip() + "\n"


def _write_archive(stage: Path, name: str, source_date_epoch: int) -> None:
    target = stage / name
    with target.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
        with tarfile.open(mode="w", fileobj=compressed) as archive:
            for path in sorted(stage.rglob("*")):
                if not path.is_file() or path == target:
                    continue
                relative = path.relative_to(stage).as_posix()
                info = tarfile.TarInfo(relative)
                info.size = path.stat().st_size
                info.mode = 0o755 if os.access(path, os.X_OK) else 0o644
                info.mtime = source_date_epoch
                info.uid = info.gid = 0
                with path.open("rb") as source:
                    archive.addfile(info, source)


def assemble_release(
    stage: Path, wheel_dir: Path, *, commit: str, source_date_epoch: int,
    commands: list[str], tests_passed: int, python_version: str | None = None,
) -> None:
    """Add reproducible metadata to an extracted source and frozen bundles."""
    stage = Path(stage)
    version = _version(stage / "shared/version.py")
    sbom = _sbom(stage / "requirements.lock", Path(wheel_dir), version)
    (stage / "sbom.cdx.json").write_text(json.dumps(sbom, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (stage / "changelog-excerpt.md").write_text(_changelog_excerpt(stage, version), encoding="utf-8")
    archive_name = f"RadeonTune-{version}-linux_x86_64.tar.gz"
    _write_archive(stage, archive_name, source_date_epoch)
    artifacts = {
        path.relative_to(stage).as_posix(): sha256_file(path)
        for path in sorted(stage.rglob("*"))
        if path.is_file() and path.relative_to(stage).as_posix() not in {"build-manifest.json", "SHA256SUMS"}
    }
    manifest = {
        "version": version, "commit": commit, "dirty": False,
        "python": python_version or sys.version.split()[0], "platform": sys.platform,
        "source_date_epoch": source_date_epoch, "commands": commands,
        "tests": {"passed": tests_passed}, "evidence_class": "clean_checkout_mock_offscreen",
        "flatpak": "experimental_not_included", "artifacts": artifacts,
    }
    (stage / "build-manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (stage / "SHA256SUMS").write_text(
        "".join(f"{digest}  {name}\n" for name, digest in sorted(artifacts.items())), encoding="utf-8"
    )


def _run_step(command: list[str], *, cwd: Path, env: dict[str, str], log_path: Path, timeout: int = 1800) -> str:
    result = subprocess.run(command, cwd=cwd, env=env, text=True, capture_output=True, timeout=timeout)
    log_path.write_text(result.stdout + result.stderr, encoding="utf-8")
    if result.returncode != 0:
        raise BuildError(f"{' '.join(command)} failed ({result.returncode}); see {log_path}")
    return result.stdout + result.stderr


def build_release(repo: Path, *, commit: str, out: Path, work_root: Path) -> Path:
    """Build into OUT/VERSION atomically; keep isolated work for inspection."""
    repo, out, work_root = Path(repo).resolve(), Path(out).resolve(), Path(work_root).resolve()
    check_clean_checkout(repo)
    revision = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}")
    source_date_epoch = int(_git(repo, "show", "-s", "--format=%ct", revision))
    work_root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="build-", dir=work_root))
    archive_path = work / "source.tar"
    with archive_path.open("wb") as archive:
        result = subprocess.run(["git", "archive", "--format=tar", revision], cwd=repo, stdout=archive, stderr=subprocess.PIPE)
    if result.returncode != 0:
        raise BuildError(f"git archive failed: {result.stderr.decode(errors='replace')}")
    checkout = work / "checkout"
    _extract_archive(archive_path, checkout)
    version = _version(checkout / "shared/version.py")
    final = out / version
    if final.exists() and (not final.is_dir() or any(final.iterdir())):
        raise BuildError(f"release output already exists and is non-empty: {final}")
    if sys.version_info[:2] != (3, 12):
        raise BuildError("Linux release build requires Python 3.12 to match requirements.lock")
    if sys.platform != "linux" or platform.machine() != "x86_64":
        raise BuildError("Linux release build requires a Linux x86_64 host")
    if not (checkout / "requirements.lock").is_file():
        raise BuildError("requirements.lock is missing from selected commit")
    venv = work / "venv"
    wheels = work / "wheels"
    wheels.mkdir()
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", SOURCE_DATE_EPOCH=str(source_date_epoch))
    commands = []
    def run(command: list[str], log_name: str, *, timeout: int = 1800) -> str:
        commands.append(" ".join(
            part.replace(str(checkout), "$CHECKOUT").replace(str(work), "$WORK").replace(sys.executable, "python3.12")
            for part in command
        ))
        return _run_step(command, cwd=checkout, env=env, log_path=work / log_name, timeout=timeout)
    run([sys.executable, "-m", "venv", str(venv)], "venv.log")
    python = venv / "bin/python"
    run([str(python), "-m", "pip", "download", "--require-hashes", "--only-binary=:all:", "-r", "requirements.lock", "-d", str(wheels)], "download.log")
    run([str(python), "-m", "pip", "install", "--no-index", "--find-links", str(wheels), "--require-hashes", "-r", "requirements.lock"], "install.log")
    test_output = run([str(python), "-m", "pytest", "-q"], "pytest.log", timeout=3600)
    test_match = re.search(r"(\d+) passed", test_output)
    if test_match is None:
        raise BuildError("pytest completed without a passed-test count")
    dist = work / "dist"
    run([str(python), "-m", "PyInstaller", "--noconfirm", "--distpath", str(dist), "--workpath", str(work / "pyinstaller"), "packaging/radeontune.spec"], "pyinstaller.log", timeout=3600)
    frozen_gui = dist / "radeontune/radeontune"
    frozen_daemon = dist / "tunerd/tunerd"
    if not frozen_gui.is_file() or not frozen_daemon.is_file():
        raise BuildError("PyInstaller did not produce both frozen executables")
    commands.append("$WORK/dist/radeontune/radeontune --mock --selftest [nonce-bound report]")
    smoke_output, smoke_failure = frozen_selftest(frozen_gui, cwd=checkout, env=env)
    (work / "selftest.log").write_text(smoke_output, encoding="utf-8")
    if smoke_failure:
        raise BuildError(smoke_failure + f"; see {work / 'selftest.log'}")
    out.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".staging-", dir=out))
    try:
        _extract_archive(archive_path, stage)
        frozen = stage / "frozen"
        frozen.mkdir()
        shutil.copytree(dist / "radeontune", frozen / "radeontune", symlinks=False)
        shutil.copytree(dist / "tunerd", frozen / "tunerd", symlinks=False)
        assemble_release(stage, wheels, commit=revision, source_date_epoch=source_date_epoch,
                         commands=commands, tests_passed=int(test_match.group(1)))
        failures = verify_release(stage, require_dir_name=False)
        if failures:
            raise BuildError("built release failed verification: " + "; ".join(failures))
        if final.exists():
            final.rmdir()
        stage.rename(final)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return final


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--work-root", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        output = build_release(args.repo, commit=args.commit, out=args.out, work_root=args.work_root)
    except (BuildError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
        print(f"release build refused: {exc}", file=sys.stderr)
        return 2
    print(f"built {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

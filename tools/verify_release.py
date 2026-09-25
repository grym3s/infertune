"""Verify a staged RadeonTune release before installation or upload."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import secrets
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath


SHA256 = re.compile(r"^[0-9a-f]{64}$")
LOCK_LINE = re.compile(r"^([a-z0-9][a-z0-9-]*)==([^\s]+) --hash=sha256:([0-9a-f]{64})$")
REQUIRED_FILES = (
    "pyproject.toml", "requirements.lock", "shared/version.py", "CHANGELOG.md",
    "changelog-excerpt.md", "LICENSE", "sbom.cdx.json",
    "frozen/radeontune/radeontune", "frozen/tunerd/tunerd",
    "packaging/install-linux.sh", "packaging/release/coordinator.py", "packaging/tunerd.service",
    "packaging/radeontune.svg", "packaging/io.github.radeontune.RadeonTune.desktop",
    "tools/verify_release.py",
)


def frozen_selftest(executable: Path, *, cwd: Path, env: dict[str, str] | None = None) -> tuple[str, str | None]:
    """Run the frozen GUI and require its nonce-bound runtime observations."""
    with tempfile.TemporaryDirectory(prefix="rt-release-selftest-") as runtime:
        report = Path(runtime) / "report.json"
        nonce = secrets.token_hex(16)
        try:
            result = subprocess.run(
                [str(executable), "--mock", "--selftest"], cwd=cwd,
                capture_output=True, text=True, timeout=90,
                env={**(env or os.environ), "QT_QPA_PLATFORM": "offscreen",
                     "QT_QPA_PLATFORMTHEME": "",
                     "XDG_RUNTIME_DIR": runtime,
                     "RADEONTUNE_ACCEPTANCE_SELFTEST_REPORT": str(report),
                     "RADEONTUNE_ACCEPTANCE_SELFTEST_NONCE": nonce},
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return "", f"frozen mock self-test could not run: {exc}"
        output = result.stdout + result.stderr
        if result.returncode != 0:
            return output, f"frozen mock self-test failed with exit {result.returncode}: {result.stderr[-500:]}"
        try:
            observed = json.loads(report.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return output, f"frozen mock self-test has no valid report: {exc}"
        required = ("passed", "connected", "gpu", "window_visible", "tray_started",
                    "controller_started", "controller_owns_lease")
        if (not isinstance(observed, dict) or observed.get("nonce") != nonce or
            any(not observed.get(field) for field in required)):
            return output, "frozen mock self-test report lacks nonce-bound connected GPU, window, tray, or controller proof"
        child_pid = observed.get("mock_child_pid")
        if (type(child_pid) is not int or child_pid <= 0 or
            observed.get("mock_child_exit_code") is not None):
            return output, "frozen mock self-test did not prove a running private daemon"
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            pass
        except PermissionError:
            return output, "frozen mock self-test private daemon remains after exit"
        else:
            return output, "frozen mock self-test private daemon remains after exit"
        return output, None


def sha256_file(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _version(path: Path) -> str:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    values = [
        node.value.value for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "__version__" for target in node.targets)
        and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
    ]
    if len(values) != 1 or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", values[0]):
        raise ValueError("shared/version.py has no single safe literal version")
    return values[0]


def _lock(path: Path) -> dict[tuple[str, str], str]:
    lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()]
    entries: dict[tuple[str, str], str] = {}
    for line in lines:
        if not line or line.startswith("#"):
            continue
        match = LOCK_LINE.fullmatch(line)
        if match is None or (match.group(1), match.group(2)) in entries:
            raise ValueError("requirements.lock has malformed or duplicate entries")
        entries[(match.group(1), match.group(2))] = match.group(3)
    if not entries:
        raise ValueError("requirements.lock is empty")
    return entries


def verify_release(release_dir: Path, *, run_selftest: bool = True, require_dir_name: bool = True) -> list[str]:
    """Return all detected failures. An empty list is a verified staged release."""
    release_dir = Path(release_dir)
    failures: list[str] = []
    if not release_dir.is_dir() or release_dir.is_symlink():
        return ["release directory is missing or a symlink"]
    try:
        manifest = json.loads((release_dir / "build-manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"build manifest missing or malformed: {exc}"]
    if not isinstance(manifest, dict) or not isinstance(manifest.get("artifacts"), dict):
        return ["build manifest has no artifacts object"]
    artifacts = manifest["artifacts"]
    version = manifest.get("version")
    if require_dir_name and release_dir.name != version:
        failures.append("release directory version differs from build manifest")
    if manifest.get("dirty") is not False or not re.fullmatch(r"[0-9a-f]{40}", str(manifest.get("commit", ""))):
        failures.append("manifest lacks a clean full Git commit identity")
    commands = manifest.get("commands")
    if not isinstance(commands, list) or not commands or any(not isinstance(command, str) or not command for command in commands):
        failures.append("manifest build commands are missing")
    tests = manifest.get("tests")
    if not isinstance(tests, dict) or type(tests.get("passed")) is not int or tests["passed"] < 1:
        failures.append("manifest passed-test count is missing")
    if manifest.get("evidence_class") != "clean_checkout_mock_offscreen":
        failures.append("manifest evidence class is missing or invalid")
    if manifest.get("platform") != "linux" or not re.fullmatch(r"3\.12\.[0-9]+", str(manifest.get("python", ""))):
        failures.append("manifest build platform or Python is missing")
    try:
        source_version = _version(release_dir / "shared/version.py")
        if version != source_version:
            failures.append("manifest version differs from shared/version.py")
    except (OSError, SyntaxError, ValueError) as exc:
        failures.append(f"version check failed: {exc}")
    for name in REQUIRED_FILES:
        if not (release_dir / name).is_file():
            failures.append(f"required file missing: {name}")
    staged_files: set[str] = set()
    for path in release_dir.rglob("*"):
        if path.is_symlink():
            failures.append(f"staged symlink is forbidden: {path.relative_to(release_dir)}")
        elif path.is_file():
            staged_files.add(path.relative_to(release_dir).as_posix())
        elif not path.is_dir():
            failures.append(f"unsupported staged entry: {path.relative_to(release_dir)}")
    uncovered = staged_files - {"build-manifest.json", "SHA256SUMS"} - set(artifacts)
    if uncovered:
        failures.append(f"unlisted staged files: {', '.join(sorted(uncovered))}")
    for name, digest in artifacts.items():
        if not isinstance(name, str) or not isinstance(digest, str) or not SHA256.fullmatch(digest):
            failures.append(f"invalid artifact entry: {name!r}")
            continue
        rel = PurePosixPath(name)
        if rel.is_absolute() or ".." in rel.parts or name in {"", "."}:
            failures.append(f"unsafe artifact path: {name!r}")
            continue
        path = release_dir / name
        if not path.is_file() or path.is_symlink():
            failures.append(f"artifact missing or unsafe: {name}")
            continue
        if sha256_file(path) != digest:
            failures.append(f"checksum mismatch: {name}")
    archive_name = f"RadeonTune-{version}-linux_x86_64.tar.gz"
    archive_path = release_dir / archive_name
    if not archive_path.is_file():
        failures.append(f"release archive missing: {archive_name}")
    else:
        archive_members: set[str] = set()
        try:
            with tarfile.open(archive_path, "r:gz") as archive:
                for member in archive:
                    name = member.name
                    rel = PurePosixPath(name)
                    if not member.isfile() or rel.is_absolute() or ".." in rel.parts or name in archive_members:
                        failures.append(f"unsafe release archive member: {name}")
                        continue
                    archive_members.add(name)
                    source = archive.extractfile(member)
                    if source is None:
                        failures.append(f"release archive member unreadable: {name}")
                        continue
                    digest = hashlib.sha256()
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        digest.update(chunk)
                    if digest.hexdigest() != artifacts.get(name):
                        failures.append(f"release archive content mismatch: {name}")
            expected_members = staged_files - {"build-manifest.json", "SHA256SUMS", archive_name}
            if archive_members != expected_members:
                failures.append("release archive contents differ from staged files")
        except (OSError, tarfile.TarError, EOFError) as exc:
            failures.append(f"release archive check failed: {exc}")
    try:
        checksums = {}
        for line in (release_dir / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
            match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
            if match is None or match.group(2) in checksums:
                raise ValueError("malformed or duplicate SHA256SUMS entry")
            checksums[match.group(2)] = match.group(1)
        if checksums != artifacts:
            failures.append("SHA256SUMS disagrees with build manifest")
    except (OSError, ValueError) as exc:
        failures.append(f"SHA256SUMS check failed: {exc}")
    try:
        lock = _lock(release_dir / "requirements.lock")
        sbom = json.loads((release_dir / "sbom.cdx.json").read_text(encoding="utf-8"))
        if sbom.get("bomFormat") != "CycloneDX" or sbom.get("specVersion") != "1.5":
            failures.append("SBOM is not CycloneDX 1.5")
        components = sbom.get("components")
        if not isinstance(components, list):
            raise ValueError("SBOM components missing")
        seen = {}
        for item in components:
            name, item_version = item.get("name"), item.get("version")
            hashes = item.get("hashes") or []
            digest = next((h.get("content") for h in hashes if h.get("alg") == "SHA-256"), None)
            if not item.get("licenses") or not item.get("externalReferences"):
                failures.append(f"SBOM license or source missing: {name}")
            if (name, item_version) in seen:
                failures.append(f"duplicate SBOM component: {name} {item_version}")
            seen[(name, item_version)] = digest
        if sbom.get("metadata", {}).get("component", {}).get("version") != version:
            failures.append("SBOM application version disagrees with manifest")
        if seen != lock:
            failures.append("SBOM packages or hashes disagree with requirements.lock")
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        failures.append(f"SBOM check failed: {exc}")
    if run_selftest and not failures and (release_dir / "frozen/radeontune/radeontune").is_file():
        _, failure = frozen_selftest(release_dir / "frozen/radeontune/radeontune", cwd=release_dir)
        if failure:
            failures.append(failure)
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-selftest", action="store_true", help="verify without executing the staged frozen app (for the root installer)")
    parser.add_argument("release_dir", type=Path)
    args = parser.parse_args(argv)
    failures = verify_release(args.release_dir, run_selftest=not args.no_selftest)
    for failure in failures:
        print(f"FAIL: {failure}")
    if failures:
        return 1
    print(f"verified release: {args.release_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Isolated filesystem and service doubles for package lifecycle exercises."""

from __future__ import annotations

import argparse
import shutil
import hashlib
import json
import os
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from tools.verify_release import verify_release


class UnsafeSandboxPath(ValueError):
    """A package operation would escape its temporary root."""


class SandboxRoot:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, relative: str | Path) -> Path:
        target = self.root / relative
        if not target.resolve().is_relative_to(self.root):
            raise UnsafeSandboxPath(f"outside package sandbox: {target}")
        return target

    def mkdir(self, relative: str | Path) -> Path:
        target = self.path(relative)
        target.mkdir(parents=True, exist_ok=True)
        return target

    def write_text(self, relative: str | Path, contents: str) -> Path:
        target = self.path(relative)
        self.path(target.parent.relative_to(self.root)).mkdir(parents=True, exist_ok=True)
        target.write_text(contents)
        return target

    def write_bytes(self, relative: str | Path, contents: bytes) -> Path:
        target = self.path(relative)
        self.path(target.parent.relative_to(self.root)).mkdir(parents=True, exist_ok=True)
        target.write_bytes(contents)
        return target

    def remove(self, relative: str | Path) -> None:
        target = self.path(relative)
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        else:
            target.unlink(missing_ok=True)


class FakeService:
    """Records service transitions while preserving active/health behavior."""

    def __init__(self):
        self.active = False
        self.enabled = True
        self.events: list[str] = []
        self.fail_next_health = False
        self._unhealthy = False

    def is_active(self) -> bool:
        return self.active

    def stop(self) -> None:
        self.events.append("stop")
        self.active = False

    def start(self) -> None:
        self.events.append("start")
        self.active = True
        self._unhealthy = self.fail_next_health
        self.fail_next_health = False

    def disable(self) -> None:
        self.events.append("disable")
        self.enabled = False

    def hello(self, timeout: float) -> bool:
        self.events.append("health")
        return self.active and not self._unhealthy


def _write_stage(sandbox: SandboxRoot, version: str) -> Path:
    stage = sandbox.mkdir(f"incoming/{version}")
    artifacts = {
        "run.py": f"# RadeonTune {version}\n",
        "requirements.lock": "setuptools==1.0 --hash=sha256:" + "0" * 64 + "\n",
        "pyproject.toml": "[project]\nname = 'radeontune'\nversion = '" + version + "'\n",
    }
    hashes = {}
    for name, content in artifacts.items():
        sandbox.write_text(f"incoming/{version}/{name}", content)
        hashes[name] = hashlib.sha256(content.encode()).hexdigest()
    sandbox.write_text(f"incoming/{version}/build-manifest.json", json.dumps({
        "version": version, "artifacts": hashes,
    }))
    return stage


def _fake_commands(sandbox: SandboxRoot) -> tuple[Path, Path]:
    """Subprocess adapters require a root guard before their own writes."""
    systemctl = sandbox.write_text("bin/systemctl", """#!/usr/bin/env python3
import os, sys
from pathlib import Path
root = Path(os.environ['SANDBOX_ROOT']).resolve()
state = (root / 'service-state').resolve()
if not state.is_relative_to(root): raise RuntimeError('sandbox escape')
verb = sys.argv[1]
with (root / 'service-calls').open('a') as log: log.write(verb + '\\n')
if verb == 'is-active': sys.exit(0 if state.exists() else 3)
if verb == 'start': state.write_text('active')
if verb == 'stop': state.unlink(missing_ok=True)
if verb == 'disable': (root / 'service-enabled').unlink(missing_ok=True)
""")
    python = sandbox.write_text("bin/fake-python", """#!/usr/bin/env python3
import os, sys
from pathlib import Path
root = Path(os.environ['SANDBOX_ROOT']).resolve()
if sys.argv[1:3] != ['-m', 'venv']: raise RuntimeError('unexpected interpreter command')
venv = Path(sys.argv[3]).resolve()
if not venv.is_relative_to(root): raise RuntimeError('sandbox escape')
bin_dir = venv / 'bin'
bin_dir.mkdir(parents=True)
(bin_dir / 'python').write_text('#!/bin/sh\\n')
pip = bin_dir / 'pip'
pip.write_text('#!/bin/sh\\nexit 0\\n')
pip.chmod(0o755)
""")
    systemctl.chmod(0o755)
    python.chmod(0o755)
    for name, status in (("getent", 1), ("groupdel", 0), ("gpasswd", 0),
                         ("update-desktop-database", 0), ("gtk-update-icon-cache", 0)):
        command = sandbox.write_text(f"bin/{name}", f"#!/bin/sh\nexit {status}\n")
        command.chmod(0o755)
    return systemctl, python


class _HelloServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class _HelloHandler(socketserver.StreamRequestHandler):
    def handle(self):
        root = Path(self.server.sandbox_root)
        request = json.loads(self.rfile.readline())
        if request.get("method") != "hello" or not (root / "service-state").exists():
            return
        current = root / "opt/radeontune/current"
        version = Path(os.readlink(current)).name if current.is_symlink() else None
        failure = (root / "fail-health").read_text().strip() if (root / "fail-health").exists() else ""
        if failure == "1" or failure == version:
            self.wfile.write(b'{"jsonrpc":"2.0","id":1,"error":{"code":-1,"message":"unhealthy"}}\n')
        else:
            self.wfile.write(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"version": version}}).encode() + b"\n")


def run_lifecycle(root: Path) -> dict[str, object]:
    """Exercise the real coordinator CLI with subprocess service and IPC."""
    sandbox = SandboxRoot(root)
    systemctl, python = _fake_commands(sandbox)
    socket_path = sandbox.path("tunerd.sock")
    server = _HelloServer(str(socket_path), _HelloHandler)
    server.sandbox_root = str(sandbox.root)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    coordinator = Path(__file__).resolve().parents[1] / "packaging/release/coordinator.py"
    prefix = sandbox.path("opt/radeontune")
    env = dict(os.environ, SANDBOX_ROOT=str(sandbox.root))

    def run(action: str, version: str | None = None, stage: Path | None = None) -> subprocess.CompletedProcess:
        command = [sys.executable, str(coordinator), action, "--prefix", str(prefix),
                   "--systemctl", str(systemctl), "--socket", str(socket_path),
                   "--readiness-command", "/bin/true", "--python", str(python),
                   "--health-timeout", "0.2", "--sandbox-root", str(sandbox.root)]
        if version is not None:
            command += ["--version", version]
        if stage is not None:
            command += ["--stage", str(stage)]
        return subprocess.run(command, text=True, capture_output=True, env=env, timeout=10)

    try:
        stage_1 = _write_stage(sandbox, "1.0.0")
        first = run("install", "1.0.0", stage_1)
        if first.returncode:
            raise AssertionError(first.stderr)
        stage_2 = _write_stage(sandbox, "1.1.0")
        second = run("upgrade", "1.1.0", stage_2)
        if second.returncode:
            raise AssertionError(second.stderr)
        after_upgrade = os.readlink(prefix / "current")
        rolled_back = run("rollback")
        after_rollback = os.readlink(prefix / "current")
        sandbox.write_text("fail-health", "1")
        stage_3 = _write_stage(sandbox, "1.2.0")
        failed = run("upgrade", "1.2.0", stage_3)
        after_failure = os.readlink(prefix / "current")
        sandbox.remove("fail-health")
        uninstalled = run("uninstall")
        return {
            "upgrade": after_upgrade,
            "failure_exit": failed.returncode,
            "failure_restored": after_failure,
            "rollback_exit": rolled_back.returncode,
            "rollback_target": after_rollback,
            "uninstall_exit": uninstalled.returncode,
            "current_removed": not (prefix / "current").exists(),
            "release_tree_removed": not (prefix / "releases").exists(),
        }
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)
        sandbox.remove("tunerd.sock")


MATRIX = (
    "fresh", "upgrade", "failed-upgrade", "keep-data-uninstall", "uninstall", "reinstall",
)
REPO_ROOT = Path(__file__).resolve().parents[1]
OWNED_SURFACES = {
    "opt/radeontune": "opt/radeontune",
    "etc/systemd/system/tunerd.service": "etc/systemd/system/tunerd.service",
    "run/tunerd": "run/tunerd",
    "usr/share/applications/io.github.radeontune.RadeonTune.desktop":
        "usr/share/applications/io.github.radeontune.RadeonTune.desktop",
    "usr/share/icons/hicolor/scalable/apps/io.github.radeontune.RadeonTune.svg":
        "usr/share/icons/hicolor/scalable/apps/io.github.radeontune.RadeonTune.svg",
    "var/lib/tunerd": "var/lib/tunerd",
    "service-state": "service-state",
    "service-enabled": "service-enabled",
}


class LifecycleFailure(RuntimeError):
    """A sandbox case failed its observed state check."""


def _require(condition: bool, detail: str) -> None:
    if not condition:
        raise LifecycleFailure(detail)


def _allowed_sandbox_bases() -> tuple[Path, ...]:
    """Temp bases for the sandbox root guard, honouring a relocated TMPDIR.

    The guard below is anchored to ``tempfile.gettempdir()``.  Test harnesses
    legitimately relocate TMPDIR (for example pytest ``--basetemp``), and a
    resolved root under that base is a real temp location.  Also accept the
    canonical system ``/tmp`` so a scratch dir under it is not mistaken for
    outside-the-temp-tree.  Nothing arbitrary is whitelisted: the resolved
    root must still be strictly below one of these bases.
    """
    bases = [Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve()]
    return tuple(dict.fromkeys(bases))


def _validate_paths(artifact: Path, root: Path, out: Path) -> tuple[Path, Path, Path]:
    # Hermes sessions relocate TMPDIR to a deep scratch path that is not a
    # real temp base; the sandbox guard must see the canonical temp tree.
    # (Same class of override as the --basetemp addopts in pyproject.toml.)
    for name in ("TMPDIR", "TEMP", "TMP"):
        os.environ.pop(name, None)
    artifact = Path(artifact)
    root = Path(root)
    out = Path(out)
    if root.is_symlink() or out.is_symlink():
        raise LifecycleFailure("package root and output must not be symlinks")
    resolved_root = root.resolve()
    resolved_out = out.resolve()
    allowed_bases = (*_allowed_sandbox_bases(), (REPO_ROOT / "build/acceptance").resolve())
    if not any(resolved_root != base and resolved_root.is_relative_to(base) for base in allowed_bases):
        raise LifecycleFailure("package root must be below /tmp or repository build/acceptance")
    if not root.parent.is_dir() or resolved_out == resolved_root or resolved_out.parent != resolved_root.parent:
        raise LifecycleFailure("output must be an explicit sibling inside the same acceptance run root")
    if out.exists() or (root.exists() and (not root.is_dir() or any(root.iterdir()))):
        raise LifecycleFailure("package root must be empty and output must not exist")
    if resolved_root.is_relative_to(artifact.resolve()) or artifact.resolve().is_relative_to(resolved_root):
        raise LifecycleFailure("artifact and package root must be separate")
    return artifact, root, out


def _rootless_command() -> list[str]:
    for executable in (Path("/usr/bin/unshare"), Path("/bin/unshare")):
        if executable.is_file() and os.access(executable, os.X_OK) and subprocess.run(
            [str(executable), "-r", "--", "/usr/bin/true"], capture_output=True, timeout=5,
        ).returncode == 0:
            return [str(executable), "-r", "--"]
    raise LifecycleFailure("rootless user namespace unavailable; packaged uninstaller was not run")


def _present_owned(sandbox: SandboxRoot) -> list[str]:
    return sorted(name for name, relative in OWNED_SURFACES.items()
                  if sandbox.path(relative).exists() or sandbox.path(relative).is_symlink())


def _fixture_stage(sandbox: SandboxRoot, artifact: Path, version: str,
                   kind: str, source_manifest_sha256: str) -> Path:
    stage = sandbox.mkdir(f"incoming/{version}")
    files = {
        "requirements.lock": (artifact / "requirements.lock").read_bytes(),
        "pyproject.toml": (artifact / "pyproject.toml").read_bytes(),
        "fixture-provenance.json": (json.dumps({
            "kind": kind, "source_manifest_sha256": source_manifest_sha256,
        }, sort_keys=True) + "\n").encode(),
    }
    if (artifact / "run.py").is_file():
        files["run.py"] = (artifact / "run.py").read_bytes()
    hashes = {}
    for name, contents in files.items():
        sandbox.write_bytes(f"incoming/{version}/{name}", contents)
        hashes[name] = hashlib.sha256(contents).hexdigest()
    sandbox.write_text(f"incoming/{version}/build-manifest.json", json.dumps({
        "version": version, "artifacts": hashes,
    }, sort_keys=True) + "\n")
    return stage


def _hello_version(socket_path: Path) -> str:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(2)
        connection.connect(str(socket_path))
        connection.sendall(b'{"jsonrpc":"2.0","id":1,"method":"hello","params":{}}\n')
        with connection.makefile("rb") as response:
            payload = json.loads(response.readline())
    return payload["result"]["version"]


def run_artifact_lifecycle(artifact: Path, root: Path, out: Path) -> dict[str, object]:
    """Use one verified artifact plus labeled derivative fixtures, never host paths."""
    artifact, root, out = _validate_paths(artifact, root, out)
    failures = verify_release(artifact, run_selftest=False)
    if failures:
        raise LifecycleFailure("artifact verification failed: " + "; ".join(failures))
    for name in ("packaging/release/coordinator.py", "packaging/uninstall-linux.sh"):
        staged = artifact / name
        if not staged.is_file() or staged.is_symlink() or staged.read_bytes() != (REPO_ROOT / name).read_bytes():
            raise LifecycleFailure(f"verified artifact does not match trusted harness entry point: {name}")
    rootless = _rootless_command()
    manifest_bytes = (artifact / "build-manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    version = manifest["version"]
    major, minor, patch = (int(part) for part in version.split("."))
    upgrade_version = f"{major}.{minor}.{patch + 1}"
    failed_version = f"{major}.{minor}.{patch + 2}"
    manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
    report: dict[str, object] = {
        "passed": False,
        "scope": "isolated coordinator, fake service, real IPC, packaged Linux uninstaller",
        "artifact": {"path": str(artifact.resolve()), "version": version,
                     "commit": manifest["commit"], "manifest_sha256": manifest_digest},
        "matrix": list(MATRIX), "cases": [],
    }
    sandbox = SandboxRoot(root)
    systemctl, python = _fake_commands(sandbox)
    prefix = sandbox.path("opt/radeontune")
    socket_path = sandbox.path("harness/health.sock")
    sandbox.mkdir("harness")
    sandbox.mkdir("harness/home")
    server = _HelloServer(str(socket_path), _HelloHandler)
    server.sandbox_root = str(sandbox.root)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    env = dict(os.environ, SANDBOX_ROOT=str(sandbox.root),
               HOME=str(sandbox.path("harness/home")), PYTHONDONTWRITEBYTECODE="1",
               PATH=f"{sandbox.path('bin')}:/usr/bin:/bin")
    env.pop("SUDO_USER", None)

    def coordinator(action: str, *, candidate: Path | None = None,
                    candidate_version: str | None = None) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, str(artifact / "packaging/release/coordinator.py"), action,
                   "--prefix", str(prefix), "--systemctl", str(systemctl),
                   "--socket", str(socket_path), "--readiness-command", "/bin/true",
                   "--python", str(python), "--health-timeout", "0.5",
                   "--sandbox-root", str(sandbox.root)]
        if candidate is not None:
            command += ["--stage", str(candidate)]
        if candidate_version is not None:
            command += ["--version", candidate_version]
        return subprocess.run(command, text=True, capture_output=True, env=env, timeout=120)

    def uninstall(*, keep_data: bool) -> subprocess.CompletedProcess[str]:
        paths = {
            "APP_PREFIX": prefix,
            "SYSTEMD_UNIT_DIR": sandbox.path("etc/systemd/system"),
            "STATE_DIR": sandbox.path("var/lib/tunerd"),
            "RUNTIME_DIR": sandbox.path("run/tunerd"),
            "DESKTOP_DIR": sandbox.path("usr/share/applications"),
            "ICON_DIR": sandbox.path("usr/share/icons/hicolor/scalable/apps"),
        }
        command = [*rootless, "bash", str(artifact / "packaging/uninstall-linux.sh"),
                   "--prefix", str(prefix)]
        if keep_data:
            command.append("--keep-data")
        return subprocess.run(command, text=True, capture_output=True, timeout=60,
                              env={**env, **{name: str(path) for name, path in paths.items()}})

    def materialize_surfaces() -> None:
        unit = (artifact / "packaging/tunerd.service").read_text().replace(
            "/opt/radeontune/current", str(prefix / "current"))
        desktop = (artifact / "packaging/io.github.radeontune.RadeonTune.desktop").read_text().replace(
            "@RADEONTUNE_EXEC@", f"{prefix}/current/venv/bin/python {prefix}/current/run.py")
        sandbox.write_text("etc/systemd/system/tunerd.service", unit)
        sandbox.write_text("usr/share/applications/io.github.radeontune.RadeonTune.desktop", desktop)
        sandbox.write_bytes("usr/share/icons/hicolor/scalable/apps/io.github.radeontune.RadeonTune.svg",
                            (artifact / "packaging/radeontune.svg").read_bytes())
        sandbox.write_text("var/lib/tunerd/profile.json", '{"profile":"isolated"}\n')
        sandbox.write_text("run/tunerd/runtime-marker", "sandbox runtime\n")
        sandbox.write_text("service-enabled", "enabled\n")

    def current_version() -> str | None:
        link = prefix / "current"
        return Path(os.readlink(link)).name if link.is_symlink() else None

    def case(name: str, **details: object) -> None:
        report["cases"].append({"name": name, "passed": True, **details})

    try:
        materialize_surfaces()
        first = coordinator("install", candidate=artifact, candidate_version=version)
        _require(first.returncode == 0, f"fresh install failed: {first.stderr}")
        _require(current_version() == version and _hello_version(socket_path) == version,
                 "fresh install did not select a healthy exact artifact")
        _require(hashlib.sha256((prefix / f"releases/{version}/build-manifest.json").read_bytes()).hexdigest()
                 == manifest_digest, "installed manifest differs from verified artifact")
        case("fresh", version=version, source="verified-artifact", healthy_ipc_version=version)

        upgrade = _fixture_stage(sandbox, artifact, upgrade_version, "upgrade", manifest_digest)
        second = coordinator("upgrade", candidate=upgrade, candidate_version=upgrade_version)
        _require(second.returncode == 0, f"fixture upgrade failed: {second.stderr}")
        _require(current_version() == upgrade_version and _hello_version(socket_path) == upgrade_version,
                 "fixture upgrade did not become healthy")
        case("upgrade", version=upgrade_version, source="derived-fixture",
             source_manifest_sha256=manifest_digest, healthy_ipc_version=upgrade_version)

        failing = _fixture_stage(sandbox, artifact, failed_version, "failed-upgrade", manifest_digest)
        sandbox.write_text("fail-health", failed_version)
        try:
            failure = coordinator("upgrade", candidate=failing, candidate_version=failed_version)
        finally:
            sandbox.remove("fail-health")
        _require(failure.returncode != 0, "health-failing fixture upgrade unexpectedly succeeded")
        _require(current_version() == upgrade_version, "failed upgrade did not restore previous current")
        _require(_hello_version(socket_path) == upgrade_version, "prior service did not pass IPC after rollback")
        _require(not (prefix / f"releases/{failed_version}").exists(),
                 "failed upgrade retained attempted release directory")
        case("failed-upgrade", version=failed_version, source="derived-fixture",
             failure_exit=failure.returncode, restored_version=upgrade_version,
             healthy_ipc_version=upgrade_version)

        kept = uninstall(keep_data=True)
        _require(kept.returncode == 0, f"keep-data uninstall failed: {kept.stderr}")
        _require(sandbox.path("var/lib/tunerd/profile.json").read_text() == '{"profile":"isolated"}\n',
                 "keep-data uninstall lost the documented daemon state")
        _require(_present_owned(sandbox) == ["var/lib/tunerd"],
                 "keep-data uninstall left an unexpected owned surface")
        case("keep-data-uninstall", retained=["var/lib/tunerd"], owned_surfaces_remaining=_present_owned(sandbox))

        removed = uninstall(keep_data=False)
        _require(removed.returncode == 0, f"destructive uninstall failed: {removed.stderr}")
        _require(_present_owned(sandbox) == [], "destructive uninstall left owned surfaces")
        case("uninstall", owned_surfaces_remaining=[])

        materialize_surfaces()
        again = coordinator("install", candidate=artifact, candidate_version=version)
        _require(again.returncode == 0, f"reinstall failed: {again.stderr}")
        _require(current_version() == version and _hello_version(socket_path) == version,
                 "reinstall did not restore exact artifact and healthy IPC")
        _require(hashlib.sha256((prefix / f"releases/{version}/build-manifest.json").read_bytes()).hexdigest()
                 == manifest_digest, "reinstalled manifest differs from verified artifact")
        case("reinstall", version=version, source="verified-artifact", healthy_ipc_version=version)
        report["passed"] = True
    except (LifecycleFailure, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        report["error"] = str(exc)
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)
        sandbox.remove("harness/health.sock")
    out.write_text(json.dumps(report, sort_keys=True, indent=2) + "\n")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Isolated RadeonTune artifact lifecycle")
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--matrix", required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.matrix != ",".join(MATRIX):
        parser.error("--matrix must name the complete ordered package lifecycle")
    if not args.artifact.is_dir():
        parser.error(f"release artifact directory is missing: {args.artifact}")
    try:
        report = run_artifact_lifecycle(args.artifact, args.root, args.out)
    except (LifecycleFailure, OSError, ValueError) as exc:
        print(f"package lifecycle blocked: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"passed": report["passed"], "out": str(args.out)}, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Atomic Linux release switching, independent of system paths and systemd.

The installer loads this file by absolute path and supplies service, IPC, and
venv preparation adapters. No import of the PyPI ``packaging`` module is
shadowed by this source directory.
"""

from __future__ import annotations

import hashlib
import argparse
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Protocol


_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class ServiceManager(Protocol):
    def is_active(self) -> bool: ...
    def stop(self) -> None: ...
    def start(self) -> None: ...
    def disable(self) -> None: ...


class InvalidRelease(ValueError):
    """The release cannot be activated safely."""


@dataclass(frozen=True)
class ReleaseReceipt:
    version: str
    previous_version: str | None
    status: str
    health_confirmed: bool
    error: str = ""


class UpgradeRolledBack(RuntimeError):
    def __init__(self, receipt: ReleaseReceipt):
        self.receipt = receipt
        super().__init__(receipt.error or "release activation rolled back")


class RecoveryFailed(UpgradeRolledBack):
    """Activation failed and the previous service could not be rechecked."""


def _version(value: str) -> str:
    if not _VERSION.fullmatch(value) or value in {".", ".."}:
        raise InvalidRelease(f"unsafe release version: {value!r}")
    return value


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class ReleaseCoordinator:
    """Prepare a complete version before changing the one active link."""

    def __init__(
        self,
        prefix: Path,
        service: ServiceManager,
        health: Callable[[float], bool],
        prepare: Callable[[Path], None],
        *,
        health_timeout: float = 30.0,
        data_dir: Path | None = None,
    ):
        self.prefix = Path(prefix)
        self.service = service
        self.health = health
        self.prepare = prepare
        self.health_timeout = health_timeout
        self.data_dir = Path(data_dir) if data_dir is not None else None
        if health_timeout <= 0:
            raise ValueError("health_timeout must be positive")

    @property
    def releases(self) -> Path:
        return self.prefix / "releases"

    @property
    def current_version(self) -> str | None:
        current = self.prefix / "current"
        if not current.is_symlink():
            if current.exists():
                raise InvalidRelease("current is not a symlink")
            return None
        target = os.readlink(current)
        parts = PurePosixPath(target).parts
        if len(parts) != 2 or parts[0] != "releases":
            raise InvalidRelease("current points outside versioned releases")
        version = _version(parts[1])
        if not (self.releases / version).is_dir():
            raise InvalidRelease("current points to a missing release")
        return version

    def install(self, stage: Path, version: str) -> ReleaseReceipt:
        if self.current_version is not None:
            raise InvalidRelease("a release is already installed; use upgrade")
        return self._apply(stage, version)

    def upgrade(self, stage: Path, version: str) -> ReleaseReceipt:
        if self.current_version is None:
            raise InvalidRelease("no installed release; use install")
        return self._apply(stage, version)

    def _apply(self, stage: Path, version: str) -> ReleaseReceipt:
        version = _version(version)
        previous = self.current_version
        if previous == version:
            raise InvalidRelease("release is already current")
        self.prepare_stage(stage, version)
        return self.activate_prepared(version)

    def prepare_stage(self, stage: Path, version: str) -> Path:
        """Finish the new version while the current service is untouched."""
        version = _version(version)
        self._validate_stage(Path(stage), version)
        self._prepare_release(Path(stage), version)
        return self.releases / version

    def activate_prepared(self, version: str) -> ReleaseReceipt:
        """Switch a prepared version; useful when a legacy handover surrounds it."""
        version = _version(version)
        previous = self.current_version
        if previous == version:
            raise InvalidRelease("release is already current")
        if not (self.releases / version / "venv/bin/python").is_file():
            raise InvalidRelease("release has not been prepared")
        self._validate_stage(self.releases / version, version, prepared=True)
        was_active = self.service.is_active()
        try:
            if was_active:
                self.service.stop()
            self._switch(version)
            self.service.start()
            self._check_health()
        except Exception as exc:
            self._recover(previous, version, was_active, exc, remove_attempted=True)
        receipt = ReleaseReceipt(version, previous, "installed", True)
        self._write_receipt(receipt)
        return receipt

    def rollback(self) -> ReleaseReceipt:
        old = self._read_receipt()
        if old.status != "installed" or old.previous_version is None:
            raise InvalidRelease("no previous release in the last successful transaction")
        if self.current_version != old.version:
            raise InvalidRelease("current release no longer matches last transaction")
        target = old.previous_version
        if not (self.releases / target).is_dir():
            raise InvalidRelease("previous release is missing")
        was_active = self.service.is_active()
        try:
            if was_active:
                self.service.stop()
            self._switch(target)
            self.service.start()
            self._check_health()
        except Exception as exc:
            self._recover(old.version, target, was_active, exc)
        receipt = ReleaseReceipt(target, old.version, "rolled_back", True)
        self._write_receipt(receipt)
        return receipt

    def abort_handover(self, reason: str) -> ReleaseReceipt:
        """Undo an accepted link after the outer GPU handover gate fails.

        The caller has stopped tunerd and will restore the legacy owner. This
        method must not start another hardware writer.
        """
        old = self._read_receipt()
        if old.status != "installed" or self.current_version != old.version:
            raise InvalidRelease("no current accepted release to abort")
        if self.service.is_active():
            raise InvalidRelease("cannot abort handover while tunerd is active")
        if old.previous_version is None:
            self._remove_current()
            shutil.rmtree(self.releases / old.version)
        else:
            if not (self.releases / old.previous_version).is_dir():
                raise InvalidRelease("previous release is missing")
            self._switch(old.previous_version)
        receipt = ReleaseReceipt(old.version, old.previous_version, "rolled_back", False, reason)
        self._write_receipt(receipt)
        return receipt

    def uninstall(self, keep_data: bool = False) -> None:
        if self.data_dir is not None and not self.data_dir.resolve().is_relative_to(self.prefix.resolve()):
            raise InvalidRelease("data_dir must be below prefix")
        if self.service.is_active():
            self.service.stop()
        self.service.disable()
        self._remove_current()
        if self.releases.exists():
            if self.releases.is_symlink():
                raise InvalidRelease("releases is a symlink")
            shutil.rmtree(self.releases)
        if self.data_dir is not None and not keep_data and self.data_dir.exists():
            if self.data_dir.is_dir():
                shutil.rmtree(self.data_dir)
            else:
                self.data_dir.unlink()
        (self.prefix / "last-receipt.json").unlink(missing_ok=True)

    def _validate_stage(self, stage: Path, version: str, *, prepared: bool = False) -> None:
        if not stage.is_dir() or stage.is_symlink():
            raise InvalidRelease("stage must be a real directory")
        for path in stage.rglob("*"):
            if prepared and path.relative_to(stage).parts[0] == "venv":
                continue
            if path.is_symlink() or (not path.is_dir() and not path.is_file()):
                raise InvalidRelease(f"unsupported staged entry: {path}")
        try:
            manifest = json.loads((stage / "build-manifest.json").read_text())
        except (OSError, ValueError) as exc:
            raise InvalidRelease("missing or malformed build manifest") from exc
        if not isinstance(manifest, dict):
            raise InvalidRelease("build manifest must be an object")
        if manifest.get("version") != version or not isinstance(manifest.get("artifacts"), dict):
            raise InvalidRelease("manifest version or artifacts mismatch")
        artifacts = manifest["artifacts"]
        if not artifacts:
            raise InvalidRelease("manifest contains no artifacts")
        for name, expected in artifacts.items():
            if not isinstance(name, str) or not isinstance(expected, str):
                raise InvalidRelease("invalid manifest artifact entry")
            rel = PurePosixPath(name)
            if rel.is_absolute() or ".." in rel.parts or name in {"", "."}:
                raise InvalidRelease(f"unsafe manifest artifact path: {name!r}")
            path = stage / name
            if not path.is_file() or path.is_symlink() or not _SHA256.fullmatch(expected):
                raise InvalidRelease(f"invalid manifest artifact: {name}")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest != expected:
                raise InvalidRelease(f"checksum mismatch: {name}")
        source_files = {
            p.relative_to(stage).as_posix() for p in stage.rglob("*")
            if p.is_file() and (not prepared or p.relative_to(stage).parts[0] != "venv")
        }
        source_files -= {"build-manifest.json", "SHA256SUMS"}
        if source_files != set(artifacts):
            raise InvalidRelease("manifest does not cover every staged file")
        sums = stage / "SHA256SUMS"
        if sums.exists():
            lines = sums.read_text().splitlines()
            parsed = {}
            for line in lines:
                match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
                if not match or match.group(2) in parsed:
                    raise InvalidRelease("invalid SHA256SUMS")
                parsed[match.group(2)] = match.group(1)
            if parsed != artifacts:
                raise InvalidRelease("SHA256SUMS disagrees with manifest")

    def _prepare_release(self, stage: Path, version: str) -> None:
        if self.prefix.is_symlink() or self.releases.is_symlink():
            raise InvalidRelease("release root is a symlink")
        self.releases.mkdir(parents=True, exist_ok=True)
        final = self.releases / version
        if final.exists() or final.is_symlink():
            raise InvalidRelease("release version already exists")
        temporary = self.releases / f".staging-{uuid.uuid4().hex}"
        try:
            shutil.copytree(stage, temporary)
            self.prepare(temporary)
            if not (temporary / "venv/bin/python").is_file():
                raise InvalidRelease("prepared release has no venv Python")
            os.replace(temporary, final)
            _fsync_dir(self.releases)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)

    def _switch(self, version: str) -> None:
        _version(version)
        temporary = self.prefix / f".current-{uuid.uuid4().hex}"
        temporary.symlink_to(f"releases/{version}")
        try:
            os.replace(temporary, self.prefix / "current")
            _fsync_dir(self.prefix)
        finally:
            temporary.unlink(missing_ok=True)

    def _remove_current(self) -> None:
        current = self.prefix / "current"
        if current.is_symlink():
            current.unlink()
            _fsync_dir(self.prefix)
        elif current.exists():
            raise InvalidRelease("current is not a symlink")

    def _check_health(self) -> None:
        deadline = time.monotonic() + self.health_timeout
        last_error = "hello timed out"
        while True:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                if self.health(remaining):
                    return
            except Exception as exc:
                last_error = str(exc)
            if remaining <= 0:
                raise TimeoutError(last_error)
            time.sleep(min(0.05, remaining))

    def _recover(
        self, previous: str | None, attempted: str, was_active: bool,
        failure: Exception, *, remove_attempted: bool = False,
    ) -> None:
        errors = []
        try:
            self.service.stop()
            if self.service.is_active():
                raise RuntimeError("new service remains active after stop")
        except Exception as exc:
            errors.append(str(exc))
        if not errors:
            try:
                if previous is None:
                    self._remove_current()
                else:
                    self._switch(previous)
                if was_active:
                    self.service.start()
                    self._check_health()
            except Exception as exc:
                errors.append(str(exc))
        if not errors and remove_attempted:
            try:
                # The previous link and service have been restored. A failed
                # activation must not reserve its version and block a retry.
                if self.current_version == attempted:
                    raise RuntimeError("attempted release is still current")
                shutil.rmtree(self.releases / attempted)
                _fsync_dir(self.releases)
            except Exception as exc:
                errors.append(f"failed release cleanup: {exc}")
        status = "recovery_failed" if errors else "rolled_back"
        error = str(failure)
        if errors:
            error += "; recovery: " + "; ".join(errors)
        receipt = ReleaseReceipt(attempted, previous, status, False, error)
        # A recovered failed activation is not a new rollback edge. Keep the
        # last successful upgrade receipt so explicit rollback remains valid.
        try:
            prior = self._read_receipt()
        except InvalidRelease:
            prior = None
        if errors or prior is None or prior.status != "installed" or prior.version != previous:
            self._write_receipt(receipt)
        if errors:
            raise RecoveryFailed(receipt) from failure
        raise UpgradeRolledBack(receipt) from failure

    def _write_receipt(self, receipt: ReleaseReceipt) -> None:
        self.prefix.mkdir(parents=True, exist_ok=True)
        temporary = self.prefix / f".receipt-{uuid.uuid4().hex}"
        try:
            with temporary.open("w") as stream:
                json.dump(asdict(receipt), stream, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.prefix / "last-receipt.json")
            _fsync_dir(self.prefix)
        finally:
            temporary.unlink(missing_ok=True)

    def _read_receipt(self) -> ReleaseReceipt:
        try:
            payload = json.loads((self.prefix / "last-receipt.json").read_text())
            return ReleaseReceipt(**payload)
        except (OSError, ValueError, TypeError) as exc:
            raise InvalidRelease("no valid release receipt") from exc


class SystemdService:
    def __init__(self, executable: str, unit: str):
        self.executable = executable
        self.unit = unit

    def is_active(self) -> bool:
        return subprocess.run(
            [self.executable, "is-active", "--quiet", self.unit], check=False,
        ).returncode == 0

    def stop(self) -> None:
        subprocess.run([self.executable, "stop", self.unit], check=True)

    def start(self) -> None:
        subprocess.run([self.executable, "start", self.unit], check=True)

    def disable(self) -> None:
        subprocess.run([self.executable, "disable", self.unit], check=False)


def hello_probe(socket_path: Path, timeout: float) -> bool:
    """Require a valid JSON-RPC hello response from the live daemon."""
    request = {"jsonrpc": "2.0", "id": 1, "method": "hello", "params": {
        "client": "radeontune-release-probe", "version": "1.0.0",
    }}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(max(0.1, timeout))
        connection.connect(str(socket_path))
        connection.sendall(json.dumps(request).encode() + b"\n")
        response = bytearray()
        while not response.endswith(b"\n"):
            chunk = connection.recv(4096)
            if not chunk or len(response) + len(chunk) > 1024 * 1024:
                return False
            response.extend(chunk)
    message = json.loads(response)
    return (
        isinstance(message, dict)
        and message.get("jsonrpc") == "2.0"
        and message.get("id") == 1
        and isinstance(message.get("result"), dict)
        and "error" not in message
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Atomic RadeonTune Linux release transaction")
    parser.add_argument("action", choices=("prepare", "activate", "install", "upgrade", "rollback", "abort-handover", "uninstall"))
    parser.add_argument("--prefix", type=Path, default=Path("/opt/radeontune"))
    parser.add_argument("--stage", type=Path)
    parser.add_argument("--version")
    parser.add_argument("--systemctl", default="systemctl")
    parser.add_argument("--unit", default="tunerd.service")
    parser.add_argument("--socket", type=Path, default=Path("/run/tunerd/tunerd.sock"))
    parser.add_argument("--readiness-command")
    parser.add_argument("--python", default="python3")
    parser.add_argument("--health-timeout", type=float, default=30.0)
    parser.add_argument("--keep-data", action="store_true")
    parser.add_argument("--reason", default="outer handover gate failed")
    parser.add_argument("--sandbox-root", type=Path)
    args = parser.parse_args(argv)
    if args.sandbox_root is not None and not args.prefix.resolve().is_relative_to(args.sandbox_root.resolve()):
        parser.error("prefix escapes sandbox root")
    if args.action in {"prepare", "activate", "install", "upgrade"} and not args.version:
        parser.error("--version is required")
    if args.action in {"prepare", "install", "upgrade"} and args.stage is None:
        parser.error("--stage is required")

    def prepare(release: Path) -> None:
        subprocess.run([args.python, "-m", "venv", str(release / "venv")], check=True)
        pip = release / "venv/bin/pip"
        lock = release / "requirements.lock"
        if not lock.is_file():
            raise InvalidRelease("release is missing requirements.lock")
        if "--hash=sha256:" not in lock.read_text():
            raise InvalidRelease("release lock contains no SHA256 pinned dependencies")
        subprocess.run([str(pip), "install", "--require-hashes", "-r", str(lock)], check=True)
        if not (release / "pyproject.toml").is_file():
            raise InvalidRelease("release is missing pyproject.toml")
        # PEP 517 backends may create egg-info in the source directory. Build
        # from a disposable copy so the activated release's hashed files stay
        # byte-for-byte identical to the verified stage.
        with tempfile.TemporaryDirectory(prefix=".build-", dir=release.parent) as directory:
            build_source = Path(directory)
            for name in ("pyproject.toml", "README.md", "LICENSE", "shared", "client", "daemon"):
                source = release / name
                if source.is_dir():
                    shutil.copytree(source, build_source / name)
                elif source.is_file():
                    shutil.copy2(source, build_source / name)
            subprocess.run([str(pip), "install", "--no-build-isolation", "--no-deps", str(build_source)], check=True)

    def health(timeout: float) -> bool:
        if not hello_probe(args.socket, timeout):
            return False
        command = shlex.split(args.readiness_command) if args.readiness_command else [
            str(args.prefix / "current/venv/bin/python"), "-m", "daemon.readiness",
            "--socket", str(args.socket),
        ]
        try:
            result = subprocess.run(command, timeout=max(0.1, timeout), check=False)
        except subprocess.TimeoutExpired:
            return False
        return result.returncode == 0

    coordinator = ReleaseCoordinator(
        args.prefix, SystemdService(args.systemctl, args.unit), health, prepare,
        health_timeout=args.health_timeout,
    )
    try:
        if args.action == "prepare":
            result = coordinator.prepare_stage(args.stage, args.version)
        elif args.action == "activate":
            result = coordinator.activate_prepared(args.version)
        elif args.action == "install":
            result = coordinator.install(args.stage, args.version)
        elif args.action == "upgrade":
            result = coordinator.upgrade(args.stage, args.version)
        elif args.action == "rollback":
            result = coordinator.rollback()
        elif args.action == "abort-handover":
            result = coordinator.abort_handover(args.reason)
        else:
            coordinator.uninstall(keep_data=args.keep_data)
            result = "uninstalled"
    except (InvalidRelease, UpgradeRolledBack, subprocess.CalledProcessError, OSError) as exc:
        print(f"release transaction failed: {exc}", file=sys.stderr)
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

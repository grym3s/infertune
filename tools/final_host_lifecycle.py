"""Final Linux host install, uninstall proof, and reinstall under maintenance."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import grp
import hashlib
import hmac
import json
import os
import pathlib
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from typing import Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from shared.acceptance import (
    AcceptanceRun, EvidenceReceipt, GATE_GROUPS, artifact_hashes, canonical,
    sha256_file, utc_now,
)


EXPECTED_VERSION = "1.0.0"
EXTERNAL_UNIT = "r9700-tunerd.service"
NEW_UNIT = "tunerd.service"
EXPECTED_GPU = "0000:c7:00.0"
INACTIVE_UNIT_FILE_STATES = frozenset(("", "disabled", "not-found"))
MAINTENANCE_STAGE_ROOT = pathlib.Path("/var/lib/radeontune-acceptance")


@dataclass(frozen=True)
class HostPaths:
    prefix: pathlib.Path = pathlib.Path("/opt/radeontune")
    unit: pathlib.Path = pathlib.Path("/etc/systemd/system/tunerd.service")
    socket: pathlib.Path = pathlib.Path("/run/tunerd/tunerd.sock")
    runtime: pathlib.Path = pathlib.Path("/run/tunerd")
    state: pathlib.Path = pathlib.Path("/var/lib/tunerd")
    desktop: pathlib.Path = pathlib.Path("/usr/share/applications/io.github.radeontune.RadeonTune.desktop")
    icon: pathlib.Path = pathlib.Path("/usr/share/icons/hicolor/scalable/apps/io.github.radeontune.RadeonTune.svg")
    home_root: pathlib.Path = pathlib.Path("/home")
    root_home: pathlib.Path = pathlib.Path("/root")
    user_runtime_root: pathlib.Path = pathlib.Path("/run/user")
    staging_root: pathlib.Path = pathlib.Path("/var/tmp")


def _live_ipc_probe(endpoint: str, gpu_id: str) -> dict:
    """One read-only handshake, discovery, and telemetry sample."""
    from client.ipc_client import AsyncIpcClient

    async def probe() -> dict:
        client = AsyncIpcClient(endpoint, request_timeout=5.0)
        try:
            hello = await client.connect(timeout=5.0)
            gpus = await client.request("list_gpus", {}, timeout=5.0)
            telemetry = await client.request("get_telemetry", {"gpu": gpu_id}, timeout=5.0)
            return {"hello": hello.to_dict(), "gpus": gpus, "telemetry": telemetry}
        finally:
            await client.close()

    return asyncio.run(probe())


class RealHost:
    """Narrow host adapter. Unit tests inject a fake instead of using this."""

    def __init__(self, run_root: pathlib.Path, *, paths: HostPaths | None = None,
                 command_runner=None, ipc_probe=None, desktop_user: str | None = None):
        self.run_root = pathlib.Path(run_root)
        self.paths = paths or HostPaths()
        self.command_runner = command_runner or subprocess.run
        self.ipc_probe = ipc_probe or _live_ipc_probe
        self.desktop_user = desktop_user or os.environ.get("SUDO_USER")
        self.last_command: tuple[str, ...] = ()
        self.last_transcript: pathlib.Path | None = None
        self._frozen_root: pathlib.Path | None = None

    def freeze_artifact(self, artifact: pathlib.Path, manifest: dict) -> pathlib.Path:
        """Copy approved bytes into a root-private tree before shell reads them."""
        root = pathlib.Path(tempfile.mkdtemp(prefix="radeontune-final-", dir=self.paths.staging_root))
        stage = root / artifact.name
        try:
            shutil.copytree(artifact, stage, symlinks=True)
            copied = artifact_hashes(stage)
            relative_copy = {str(pathlib.Path(path).relative_to(stage)): digest
                             for path, digest in copied.items()}
            relative_approved = {str(pathlib.Path(path).relative_to(artifact)): digest
                                 for path, digest in manifest["files"].items()}
            if relative_copy != relative_approved:
                raise ValueError("private release stage differs from hash-locked artifact")
        except BaseException:
            shutil.rmtree(root)
            raise
        self._frozen_root = root
        return stage

    def cleanup_artifact(self) -> None:
        if self._frozen_root is not None:
            shutil.rmtree(self._frozen_root)
            self._frozen_root = None

    def _run(self, command: tuple[str, ...], *, timeout: float = 1800,
             env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        self.last_command = command
        result = self.command_runner(command, text=True, capture_output=True,
                                     check=False, timeout=timeout, env=env)
        transcript = self.run_root / "host-transcripts" / f"{uuid.uuid4().hex}.json"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text(json.dumps({"command": command, "exit_code": result.returncode,
                                          "stdout": result.stdout, "stderr": result.stderr},
                                         indent=2, sort_keys=True) + "\n")
        self.last_transcript = transcript
        return result

    def require_root(self) -> None:
        if os.geteuid() != 0:
            raise PermissionError("final host lifecycle requires root maintenance wrapper")

    def verify_interpreter(self, path: pathlib.Path) -> None:
        original = pathlib.Path(path)
        if not original.is_absolute():
            raise ValueError("release interpreter path must be absolute")
        for part in (original, *original.parents):
            info = part.lstat()
            if info.st_uid != 0 or (not stat.S_ISLNK(info.st_mode) and info.st_mode & 0o022):
                raise ValueError("release interpreter path is not root-owned and immutable to users")
        resolved = original.resolve(strict=True)
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            raise ValueError("release interpreter is not executable")
        for part in (resolved, *resolved.parents):
            mode = part.stat()
            if mode.st_uid != 0 or mode.st_mode & 0o022:
                raise ValueError("release interpreter path is not root-owned and immutable to users")
        identity = self._run((str(resolved), "-c",
                              "import platform,sys; print(sys.implementation.name, "
                              "f'{sys.version_info.major}.{sys.version_info.minor}', "
                              "sys.platform, platform.machine().lower(), platform.libc_ver()[0])"), timeout=10)
        if identity.returncode != 0 or identity.stdout.strip() != "cpython 3.12 linux x86_64 glibc":
            raise ValueError("release interpreter is not trusted Linux CPython 3.12 x86_64")

    def validate_release(self, artifact: pathlib.Path) -> None:
        from tools.verify_release import verify_release

        failures = verify_release(artifact, run_selftest=False)
        if failures:
            raise ValueError("release verification failed: " + "; ".join(failures))

    def _unit(self, name: str) -> dict:
        result = self._run(("systemctl", "show", name,
                            "--property=LoadState,ActiveState,UnitFileState,MainPID,FragmentPath", "--no-pager"), timeout=10)
        if result.returncode != 0:
            raise RuntimeError(f"could not inspect {name}: {result.stderr.strip()}")
        fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if not {"LoadState", "ActiveState", "UnitFileState", "MainPID", "FragmentPath"}.issubset(fields):
            raise RuntimeError(f"incomplete systemd state for {name}")
        try:
            pid = int(fields["MainPID"])
        except ValueError as exc:
            raise RuntimeError(f"invalid MainPID for {name}") from exc
        return {"load": fields["LoadState"], "active": fields["ActiveState"],
                "enabled": fields["UnitFileState"], "pid": pid,
                "fragment": fields["FragmentPath"]}

    def before(self) -> dict:
        old = self._unit(EXTERNAL_UNIT)
        new = self._unit(NEW_UNIT)
        if (old["load"] != "loaded" or not old["fragment"] or
            not pathlib.Path(old["fragment"]).is_file() or
            old["active"] != "inactive" or old["pid"] != 0 or
            old["enabled"] not in ("enabled", "disabled") or
            new["load"] != "not-found" or new["active"] != "inactive" or new["pid"] != 0 or
            new["enabled"] not in INACTIVE_UNIT_FILE_STATES or self.paths.unit.exists()):
            raise RuntimeError("exclusive owner window is not clean before install")
        if self.paths.prefix.exists() or self.paths.prefix.is_symlink():
            raise RuntimeError("fresh install requires absent /opt/radeontune")
        return {"external_owner_active": False,
                "external_owner_enabled_before": old["enabled"] == "enabled",
                "external_unit": old, "new_unit": new}

    def install(self, artifact: pathlib.Path, version: str, python_bin: pathlib.Path) -> int:
        script = artifact / "packaging/install-linux.sh"
        if not script.is_file() or script.is_symlink():
            raise ValueError("staged installer is missing or unsafe")
        env = dict(os.environ)
        env["PYTHON_BIN"] = str(python_bin.resolve(strict=True))
        command = ("bash", str(script), "--release-stage", str(artifact),
                   "--version", version, "--prefix", str(self.paths.prefix),
                   "--handover-legacy")
        return self._run(command, env=env).returncode

    def uninstall(self, artifact: pathlib.Path, *, keep_data: bool) -> int:
        script = artifact / "packaging/uninstall-linux.sh"
        if not script.is_file() or script.is_symlink():
            raise ValueError("staged uninstaller is missing or unsafe")
        command = ("bash", str(script), "--prefix", str(self.paths.prefix))
        if keep_data:
            command += ("--keep-data",)
        return self._run(command).returncode

    def _socket_observation(self) -> dict:
        if self.paths.socket.is_symlink():
            raise RuntimeError("installed socket path is a symlink")
        info = self.paths.socket.stat()
        expected_gid = grp.getgrnam("tunerd").gr_gid
        observed = {"path": str(self.paths.socket), "uid": info.st_uid, "gid": info.st_gid,
                    "mode": stat.S_IMODE(info.st_mode), "is_socket": stat.S_ISSOCK(info.st_mode)}
        if not observed["is_socket"] or observed["uid"] != 0 or observed["gid"] != expected_gid or observed["mode"] != 0o660:
            raise RuntimeError("installed socket owner, group, or mode is unsafe")
        return observed

    def _desktop_launch(self) -> dict:
        if not self.desktop_user or self.desktop_user == "root":
            raise RuntimeError("desktop selftest requires an identified non-root login user")
        account = pwd.getpwnam(self.desktop_user)
        if account.pw_uid == 0:
            raise RuntimeError("desktop selftest cannot run as root")
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            raise RuntimeError("desktop selftest requires a live graphical session")
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            raise RuntimeError("desktop selftest cannot claim offscreen rendering as host launch")
        entry = self.paths.desktop.read_text()
        line = next((line.removeprefix("Exec=") for line in entry.splitlines() if line.startswith("Exec=")), None)
        expected = (str(self.paths.prefix / "current/venv/bin/python"),
                    str(self.paths.prefix / "current/run.py"))
        if line is None or tuple(shlex.split(line)) != expected:
            raise RuntimeError("desktop entry does not launch the installed release")
        runtime_dir = self.paths.user_runtime_root / str(account.pw_uid)
        if not runtime_dir.is_dir() or runtime_dir.stat().st_uid != account.pw_uid:
            raise RuntimeError("desktop user's runtime directory is unavailable")
        nonce = uuid.uuid4().hex
        report_path = runtime_dir / f"radeontune-acceptance-{nonce}.json"
        if report_path.exists() or report_path.is_symlink():
            raise RuntimeError("desktop acceptance report path already exists")
        env = dict(os.environ)
        env["XDG_RUNTIME_DIR"] = str(runtime_dir)
        env["HOME"] = account.pw_dir
        env["RADEONTUNE_ACCEPTANCE_SELFTEST_REPORT"] = str(report_path)
        env["RADEONTUNE_ACCEPTANCE_SELFTEST_NONCE"] = nonce
        command = ("runuser", "-u", self.desktop_user, "--", *expected,
                   "--selftest", "--socket", str(self.paths.socket), "--gpu", EXPECTED_GPU)
        try:
            result = self._run(command, timeout=25, env=env)
            if result.returncode != 0 or not report_path.is_file():
                raise RuntimeError("installed desktop entry selftest failed or omitted its report")
            report_stat = report_path.stat()
            if report_stat.st_uid != account.pw_uid or stat.S_IMODE(report_stat.st_mode) != 0o600:
                raise RuntimeError("desktop acceptance report owner or mode is unsafe")
            report = json.loads(report_path.read_text())
            if (report.get("nonce") != nonce or report.get("passed") is not True or
                report.get("connected") is not True or report.get("gpu") != EXPECTED_GPU or
                report.get("window_visible") is not True or report.get("tray_started") is not True or
                report.get("tray_available") is not True or
                report.get("controller_started") is not True or
                report.get("controller_owns_lease") is not True):
                raise RuntimeError("installed desktop, tray, or controller did not prove readiness")
            return {"user": self.desktop_user, "command": list(command),
                    "exit_code": result.returncode, "report": report}
        finally:
            report_path.unlink(missing_ok=True)

    def installed_health(self, version: str) -> dict:
        from shared.protocol import GpuInfo, HelloResult, TelemetrySample

        new = self._unit(NEW_UNIT)
        old = self._unit(EXTERNAL_UNIT)
        current = self.paths.prefix / "current"
        if (new["load"] != "loaded" or new["fragment"] != str(self.paths.unit) or
            new["active"] != "active" or new["enabled"] != "enabled" or new["pid"] <= 0 or
            old["load"] != "loaded" or not old["fragment"] or
            not pathlib.Path(old["fragment"]).is_file() or
            old["active"] != "inactive" or old["pid"] != 0 or old["enabled"] != "disabled" or
            not current.is_symlink() or os.readlink(current) != f"releases/{version}" or
            not (self.paths.prefix / "releases" / version).is_dir() or
            not self.paths.unit.is_file() or not self.paths.desktop.is_file() or not self.paths.icon.is_file()):
            raise RuntimeError("installed service, assets, release link, or owner state is wrong")
        sock = self._socket_observation()
        ipc = self.ipc_probe(str(self.paths.socket), EXPECTED_GPU)
        hello, gpus, telemetry = ipc.get("hello"), ipc.get("gpus"), ipc.get("telemetry")
        gpu = next((item for item in gpus if item.get("id") == EXPECTED_GPU), None) if isinstance(gpus, list) else None
        if (not isinstance(hello, dict) or hello.get("version") != version or
            hello.get("name") != "tunerd" or hello.get("platform") != "linux" or
            hello.get("mock") is not False or hello.get("driver") != "amdgpu" or
            hello.get("socket") != str(self.paths.socket) or hello.get("pid") != new["pid"] or
            gpu is None or gpu.get("vendor_id") != "0x1002" or gpu.get("device_id") != "0x7551" or
            not isinstance(telemetry, dict) or telemetry.get("gpu") != EXPECTED_GPU):
            raise RuntimeError("installed IPC hello, GPU identity, or telemetry is wrong")
        negotiated = HelloResult.from_dict(hello)
        GpuInfo.from_dict(gpu)
        TelemetrySample.from_dict(telemetry)
        if not negotiated.supports("eviction_guard") or not negotiated.supports("runtime_evidence"):
            raise RuntimeError("installed daemon lacks required safety capabilities")
        processes = self._candidate_processes()
        if any(item["pid"] != new["pid"] for item in processes):
            raise RuntimeError("another RadeonTune or external GPU owner process remains")
        desktop = self._desktop_launch()
        return {"passed": True, "unit": new, "external_unit": old, "socket": sock,
                "hello": hello, "gpu": gpu, "telemetry": telemetry,
                "candidate_processes": processes, "desktop": desktop}

    def absence(self, *, keep_data: bool) -> dict:
        new = self._unit(NEW_UNIT)
        old = self._unit(EXTERNAL_UNIT)
        owned = (self.paths.prefix, self.paths.unit, self.paths.socket,
                 self.paths.runtime, self.paths.desktop, self.paths.icon)
        remaining = [str(path) for path in owned if path.exists() or path.is_symlink()]
        processes = self._candidate_processes()
        state_retained = self.paths.state.is_dir() and not self.paths.state.is_symlink()
        state_absent = not self.paths.state.exists() and not self.paths.state.is_symlink()
        passed = (new["load"] == "not-found" and new["active"] == "inactive" and new["pid"] == 0 and
                  new["enabled"] in INACTIVE_UNIT_FILE_STATES and not remaining and not processes and
                  (state_retained if keep_data else state_absent) and old["load"] == "loaded" and
                  bool(old["fragment"]) and pathlib.Path(old["fragment"]).is_file() and
                  old["active"] == "inactive" and old["pid"] == 0 and old["enabled"] == "disabled")
        return {"passed": passed, "unit": new, "external_unit": old, "remaining": remaining,
                "state_retained": state_retained, "state_absent": state_absent,
                "keep_data": keep_data, "candidate_processes": processes}

    def _candidate_processes(self) -> list[dict]:
        found = []
        for path in pathlib.Path("/proc").iterdir():
            if not path.name.isdecimal():
                continue
            try:
                argv = (path / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
            except OSError:
                continue
            if ("daemon.tunerd" in argv or "r9700-tunerd watch" in argv or
                "/opt/radeontune/" in argv):
                found.append({"pid": int(path.name), "command": argv})
        return found

    def final_ownership(self) -> dict:
        new = self._unit(NEW_UNIT)
        old = self._unit(EXTERNAL_UNIT)
        current = self.paths.prefix / "current"
        release_entries = sorted(path.name for path in (self.paths.prefix / "releases").iterdir())
        flat = [str(self.paths.prefix / name) for name in ("daemon", "client", "shared", "venv", ".venv", "run.py")
                if (self.paths.prefix / name).exists()]
        old_launchers = []
        for home in (self.paths.root_home, *self.paths.home_root.glob("*")):
            for relative in (".local/share/applications/io.github.radeontune.RadeonTune.desktop",
                             ".local/bin/radeontune", ".config/systemd/user/tunerd-user.service"):
                path = home / relative
                if path.exists() or path.is_symlink():
                    old_launchers.append(str(path))
        duplicate_sockets = [str(path) for path in self.paths.user_runtime_root.glob("*/tunerd/tunerd.sock")]
        processes = self._candidate_processes()
        wrong_processes = [item for item in processes if item["pid"] != new["pid"]]
        passed = (new["load"] == "loaded" and new["fragment"] == str(self.paths.unit) and
                  new["active"] == "active" and new["enabled"] == "enabled" and new["pid"] > 0 and
                  old["load"] == "loaded" and bool(old["fragment"]) and
                  pathlib.Path(old["fragment"]).is_file() and
                  old["active"] == "inactive" and old["pid"] == 0 and old["enabled"] == "disabled" and
                  current.is_symlink() and os.readlink(current) == f"releases/{EXPECTED_VERSION}" and
                  release_entries == [EXPECTED_VERSION] and not flat and not old_launchers and
                  not duplicate_sockets and not wrong_processes)
        return {"passed": passed, "new_unit": new, "external_unit": old,
                "releases": release_entries, "flat_paths": flat,
                "old_launchers": old_launchers, "duplicate_sockets": duplicate_sockets,
                "candidate_processes": processes}

    def rollback(self, *, external_enabled_before: bool | None) -> None:
        # The parent maintenance wrapper restores the earlier owner only after
        # separately proving this replacement is stopped. Never start it here.
        for operation in ("stop", "disable"):
            self._run(("systemctl", operation, NEW_UNIT), timeout=30)
        new = self._unit(NEW_UNIT)
        if (new["active"] != "inactive" or new["pid"] != 0 or
            new["enabled"] not in INACTIVE_UNIT_FILE_STATES):
            raise RuntimeError("new GPU owner remains active or enabled after rollback")
        if external_enabled_before is not None:
            operation = "enable" if external_enabled_before else "disable"
            result = self._run(("systemctl", operation, EXTERNAL_UNIT), timeout=30)
            if result.returncode != 0 or (self._unit(EXTERNAL_UNIT)["enabled"] == "enabled") != external_enabled_before:
                raise RuntimeError("could not restore external owner's enablement")


class LifecycleRunner:
    def __init__(self, run_root: pathlib.Path, artifact: pathlib.Path):
        self.run_root = pathlib.Path(run_root).resolve()
        self.artifact = pathlib.Path(artifact).resolve()
        self.lock_path = self.run_root / "verified-artifact.json"
        self._locked_manifest: dict | None = None

    def _manifest(self) -> dict:
        files = artifact_hashes(self.artifact)
        return {"artifact": str(self.artifact), "files": files,
                "tree_sha256": hashlib.sha256(canonical(files)).hexdigest()}

    def _candidate_identity(self) -> tuple[str, str]:
        candidate = json.loads((self.artifact / "build-manifest.json").read_text())
        version, commit = candidate.get("version"), candidate.get("commit")
        if (version != EXPECTED_VERSION or candidate.get("dirty") is not False or
            not isinstance(commit, str) or re.fullmatch(r"[0-9a-f]{40}", commit) is None):
            raise ValueError("release candidate lacks a clean version and commit identity")
        return version, commit

    @staticmethod
    def _private_window_key(run: AcceptanceRun, path: pathlib.Path) -> pathlib.Path:
        """Accept only the wrapper's root-owned staged receipt and secret."""
        expected = MAINTENANCE_STAGE_ROOT / run.root.name / "maintenance"
        if (not path.is_absolute() or path.parent != expected or
            re.fullmatch(r"[0-9a-f]{32}\.json", path.name) is None or
            path != path.resolve(strict=True)):
            raise ValueError("exclusive-window receipt is outside the root-private maintenance stage")
        key = path.with_suffix(".key")
        for item in (path, key, *path.parents):
            info = item.lstat()
            if info.st_uid != 0 or stat.S_ISLNK(info.st_mode):
                raise ValueError("exclusive-window receipt/key path is not root-owned and symlink-free")
            mode = stat.S_IMODE(info.st_mode)
            if item == path and (not stat.S_ISREG(info.st_mode) or mode != 0o644):
                raise ValueError("exclusive-window receipt permissions are unsafe")
            if item == key and (not stat.S_ISREG(info.st_mode) or mode != 0o600):
                raise ValueError("exclusive-window key permissions are unsafe")
            if item not in (path, key) and (not stat.S_ISDIR(info.st_mode) or mode & 0o022):
                raise ValueError("exclusive-window ancestor is writable by another user")
        return key

    def lock_artifact(self, *, expected_tree_sha256: str) -> dict:
        manifest = self._manifest()
        if manifest["tree_sha256"] != expected_tree_sha256:
            raise ValueError("artifact hash does not match verified release")
        if self.lock_path.exists():
            raise ValueError("artifact lock already exists")
        fd = os.open(self.lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, canonical(manifest) + b"\n")
            os.fsync(fd)
        finally:
            os.close(fd)
        self._locked_manifest = manifest
        return manifest

    def verify_artifact(self) -> dict:
        if not self.lock_path.is_file():
            raise ValueError("verified artifact lock is missing")
        locked = json.loads(self.lock_path.read_text())
        current = self._manifest()
        if current != locked or (self._locked_manifest is not None and current != self._locked_manifest):
            raise ValueError("artifact hash changed before host transition")
        return current

    def transition(self, name: str, action: Callable[[], int], *, observations: dict | None = None) -> int:
        if name not in ("install", "uninstall-keep-data", "uninstall", "reinstall"):
            raise ValueError("unknown host transition")
        manifest = self.verify_artifact()
        version, commit = self._candidate_identity()
        run = AcceptanceRun.open(self.run_root)
        started = utc_now()
        prior = [entry for entry in run.ledger.records() if entry.gate == f"host-{name}"]
        try:
            code = int(action())
        except BaseException as exc:
            code = 1
            if observations is not None:
                observations["error"] = str(exc)
            raise
        finally:
            record_artifacts = dict(manifest["files"])
            if observations is not None and observations.get("action_transcript"):
                transcript = pathlib.Path(observations["action_transcript"])
                if transcript.is_file():
                    record_artifacts[str(transcript)] = sha256_file(transcript)
            recorded_command = (observations or {}).get("action_command")
            run.ledger.append(EvidenceReceipt.create(
                gate=f"host-{name}", evidence_class=7, started_at=started,
                command=tuple(recorded_command) if recorded_command else ("final-host-lifecycle", name),
                exit_code=code,
                passed=code == 0, observations=dict(observations or {}),
                artifacts=record_artifacts,
                supersedes=prior[-1].id if prior else None,
                version=version, commit=commit))
        return code

    def _exclusive_window(self, run: AcceptanceRun, window_receipt: pathlib.Path) -> dict:
        path = pathlib.Path(window_receipt)
        key_path = self._private_window_key(run, path)
        signed = json.loads(path.read_text())
        payload = signed["payload"]
        expected = hmac.new(key_path.read_bytes(), canonical(payload), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signed["signature"]):
            raise ValueError("exclusive-window signature is invalid")
        opened = dt.datetime.fromisoformat(payload["opened_at"])
        if opened.tzinfo is None:
            raise ValueError("exclusive-window receipt has no timezone")
        age = dt.datetime.now(dt.timezone.utc) - opened
        if not dt.timedelta(0) <= age <= dt.timedelta(minutes=15):
            raise ValueError("exclusive-window receipt is expired or future-dated")
        if (payload.get("run_root") != str(run.root) or payload.get("owner_unit") != EXTERNAL_UNIT or
            payload.get("ship_to_production_approved") is not True or
            payload.get("retain_external_stopped_on_success") is not True):
            raise ValueError("exclusive-window ship approval or owner identity is missing")
        command = payload.get("child_command")
        if (not isinstance(command, list) or len(command) < 6 or
            any(not isinstance(part, str) for part in command) or
            pathlib.Path(command[1]).resolve() != pathlib.Path(__file__).resolve()):
            raise ValueError("exclusive-window child command is not this run")
        try:
            command_run_root = pathlib.Path(command[command.index("--run-root") + 1]).resolve()
            command_artifact = pathlib.Path(command[command.index("--artifact") + 1]).resolve()
            command_python = pathlib.Path(command[command.index("--python-bin") + 1]).resolve()
        except (ValueError, IndexError) as exc:
            raise ValueError("exclusive-window child command lacks run or artifact") from exc
        if command_run_root != run.root:
            raise ValueError("exclusive-window child command is not this run")
        if command_artifact != self.artifact:
            raise ValueError("exclusive-window artifact identity mismatch")
        approved_inputs = payload.get("approved_input_sha256")
        manifest_path = self.artifact / "build-manifest.json"
        if (not isinstance(approved_inputs, dict) or
            approved_inputs.get(str(manifest_path)) != sha256_file(manifest_path) or
            approved_inputs.get(str(command_python)) != sha256_file(command_python)):
            raise ValueError("exclusive-window approved artifact or interpreter bytes changed")
        payload = {**payload, "approved_python_bin": str(command_python)}
        prior = [entry for entry in run.ledger.records() if entry.gate == "maintenance-preflight"]
        if not prior or prior[-1].passed is not True or payload.get("owner_receipt_sha256") not in prior[-1].artifacts.values():
            raise ValueError("exclusive-window owner preflight is not ledger-verified")
        if (prior[-1].version, prior[-1].commit) != self._candidate_identity():
            raise ValueError("exclusive-window checkout differs from release candidate")
        return payload

    def _lock_verified_artifact(self, run: AcceptanceRun) -> dict:
        if not run.ledger.verify(GATE_GROUPS["physical-linux"]).passed:
            raise ValueError("pre-install, package, and physical acceptance gates have not passed")
        manifest = self._manifest()
        candidates = [entry for entry in run.ledger.records() if entry.gate == "clean-checkout"]
        if not candidates or candidates[-1].passed is not True:
            raise ValueError("verified clean-checkout artifact receipt is missing")
        recorded = candidates[-1].artifacts
        if not manifest["files"] or any(recorded.get(path) != digest for path, digest in manifest["files"].items()):
            raise ValueError("release artifact differs from clean-checkout receipt")
        if self.lock_path.exists():
            locked = self.verify_artifact()
            if locked != manifest:
                raise ValueError("artifact lock differs from verified release")
            self._locked_manifest = manifest
            return manifest
        return self.lock_artifact(expected_tree_sha256=manifest["tree_sha256"])

    @staticmethod
    def _require_passed(observation: dict, label: str) -> None:
        if observation.get("passed") is not True:
            raise RuntimeError(f"{label} did not pass")

    def _record_gate(self, run: AcceptanceRun, gate: str, observations: dict,
                     files: dict[str, str], *, version: str, commit: str,
                     window_receipt: pathlib.Path) -> None:
        prior = [entry for entry in run.ledger.records() if entry.gate == gate]
        linked = {**files, str(window_receipt): sha256_file(window_receipt)}
        run.ledger.append(EvidenceReceipt.create(
            gate=gate, evidence_class=7, command=("final-host-lifecycle", gate),
            exit_code=0, passed=True,
            observations={**observations, "exclusive_window_receipt": str(window_receipt)},
            artifacts=linked,
            supersedes=prior[-1].id if prior else None,
            version=version, commit=commit,
        ))

    def run(self, host, *, python_bin: pathlib.Path, window_receipt: pathlib.Path) -> dict:
        """Execute the approved host matrix. The injected host is fake in tests."""
        run = AcceptanceRun.open(self.run_root)
        window = self._exclusive_window(run, window_receipt)
        if pathlib.Path(window["approved_python_bin"]) != pathlib.Path(python_bin).resolve():
            raise ValueError("exclusive-window release interpreter mismatch")
        host.require_root()
        host.verify_interpreter(python_bin)
        manifest = self._lock_verified_artifact(run)
        version, commit = self._candidate_identity()
        host.validate_release(self.artifact)
        if self.artifact.name != EXPECTED_VERSION:
            raise ValueError("release artifact is not version 1.0.0")
        before = host.before()
        if before.get("external_owner_active") is not False:
            raise RuntimeError("external GPU owner is active or unknown")

        freeze = getattr(host, "freeze_artifact", None)
        staged_artifact = freeze(self.artifact, manifest) if callable(freeze) else self.artifact

        transitions: list[dict] = []

        def step(name: str, action, probe, label: str) -> dict:
            observation: dict = {"transition": name}

            def checked_action() -> int:
                code = int(action())
                if getattr(host, "last_command", ()):
                    observation["action_command"] = list(host.last_command)
                if getattr(host, "last_transcript", None) is not None:
                    observation["action_transcript"] = str(host.last_transcript)
                if code != 0:
                    observation["action_exit_code"] = code
                    return code
                evidence = probe()
                observation.update(evidence)
                self._require_passed(evidence, label)
                return code

            code = self.transition(name, checked_action, observations=observation)
            if code != 0:
                raise RuntimeError(f"{name} command failed ({code})")
            transitions.append(observation)
            return observation

        install = lambda: host.install(staged_artifact, EXPECTED_VERSION, python_bin)
        try:
            step("install", install, lambda: host.installed_health(EXPECTED_VERSION), "installed health")
            step("uninstall-keep-data", lambda: host.uninstall(staged_artifact, keep_data=True),
                 lambda: host.absence(keep_data=True), "keep-data uninstall")
            step("reinstall", install, lambda: host.installed_health(EXPECTED_VERSION), "reinstalled health")
            destructive = step("uninstall", lambda: host.uninstall(staged_artifact, keep_data=False),
                               lambda: host.absence(keep_data=False), "destructive uninstall")
            step("uninstall", lambda: host.uninstall(staged_artifact, keep_data=False),
                 lambda: host.absence(keep_data=False), "idempotent uninstall")
            final_health = step("reinstall", install,
                                lambda: host.installed_health(EXPECTED_VERSION), "final installed health")
            ownership = host.final_ownership()
            self._require_passed(ownership, "final sole-owner proof")
            self.verify_artifact()
            cleanup = getattr(host, "cleanup_artifact", None)
            if callable(cleanup):
                cleanup()
            result = {"passed": True, "version": EXPECTED_VERSION, "artifact": manifest,
                      "before": before, "transitions": transitions,
                      "final_health": final_health, "final_ownership": ownership}
            output = run.root / "final-install.json"
            output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
            files = {**manifest["files"], str(output): sha256_file(output)}
            self._record_gate(run, "uninstall", destructive, files, version=version,
                              commit=commit, window_receipt=window_receipt)
            self._record_gate(run, "final-install-health", final_health, files, version=version,
                              commit=commit, window_receipt=window_receipt)
            self._record_gate(run, "old-surface-absence", ownership, files, version=version,
                              commit=commit, window_receipt=window_receipt)
            return result
        except BaseException:
            try:
                host.rollback(external_enabled_before=before.get("external_owner_enabled_before"))
            finally:
                cleanup = getattr(host, "cleanup_artifact", None)
                if callable(cleanup):
                    cleanup()
            raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-root", type=pathlib.Path, required=True)
    parser.add_argument("--artifact", type=pathlib.Path, required=True)
    parser.add_argument("--python-bin", type=pathlib.Path, required=True)
    args = parser.parse_args(argv)
    try:
        run = AcceptanceRun.open(args.run_root)
        runner = LifecycleRunner(run.root, args.artifact)
        receipt = os.environ.get("RADEONTUNE_EXCLUSIVE_WINDOW_RECEIPT")
        if not receipt:
            raise ValueError("signed exclusive-window receipt is required")
        runner.run(RealHost(run.root), python_bin=args.python_bin,
                   window_receipt=pathlib.Path(receipt))
        output = run.root / "final-install.json"
        print(output)
        return 0
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(f"final host lifecycle: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

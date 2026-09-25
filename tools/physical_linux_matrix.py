"""Physical R9700 acceptance under one signed, exclusive maintenance window.

Without the window this command only writes pending read-only preparation.
Each physical case has its own hashed receipt. Any failed safety case stops
later cases, while a final Stock reset is attempted even after daemon death.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlsplit

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared.acceptance import (AcceptanceRun, PHYSICAL_REQUIRED_CASES, artifact_hashes,
                               canonical, sha256_file, utc_now)

GPU_ID = "0000:c7:00.0"
PRIVATE_STAGE_ROOT = Path("/var/lib/radeontune-acceptance")
REQUIRED_CASES = PHYSICAL_REQUIRED_CASES


def workload_environment(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Pass only fixed basics and the spec-validated GPU selector."""
    return {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", **(extra or {})}


class UnsafeOwnership(RuntimeError):
    pass


class CaseFailure(RuntimeError):
    def __init__(self, message: str, observations: dict | None = None):
        super().__init__(message)
        self.observations = observations or {}


@dataclass(frozen=True)
class WorkloadSpec:
    endpoint: str
    model_id: str
    model_path: str
    expected_mountpoint: str
    throughput_source: str
    load_command: tuple[str, ...]
    pressure_command: tuple[str, ...]
    pressure_limit_mb: int
    max_duration_s: int
    workload_uid: int
    workload_gid: int
    server_command: tuple[str, ...] | None
    server_environment: dict[str, str]
    server_start_timeout_s: int

    @classmethod
    def from_dict(cls, value: dict) -> "WorkloadSpec":
        if not isinstance(value, dict):
            raise ValueError("workload spec must be an object")
        endpoint = value.get("endpoint")
        parts = urlsplit(endpoint if isinstance(endpoint, str) else "")
        if (parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "::1") or
            not parts.port or parts.path not in ("", "/") or parts.query or parts.fragment):
            raise ValueError("workload endpoint must be an explicit loopback HTTP URL")
        for name in ("model_id", "model_path", "expected_mountpoint", "throughput_source"):
            if not isinstance(value.get(name), str) or not value[name].strip():
                raise ValueError(f"workload {name} is required")
        for name in ("model_path", "expected_mountpoint"):
            if not Path(value[name]).is_absolute():
                raise ValueError(f"{name} must be absolute")
        source = value["throughput_source"]
        if not source.startswith(("llamacpp:", "vllm:", "cmd:")):
            raise ValueError("explicit live throughput source is required")
        if source.startswith(("llamacpp:", "vllm:")) and source.split(":", 1)[1].rstrip("/") != endpoint.rstrip("/"):
            raise ValueError("throughput source must identify the selected endpoint")
        if source.startswith("cmd:") and not Path(source.rpartition("@")[2]).is_absolute():
            raise ValueError("command throughput source needs an absolute output path")
        commands = {}
        for name in ("load_command", "pressure_command"):
            raw = value.get(name)
            if not isinstance(raw, list) or not raw or any(not isinstance(p, str) or not p for p in raw):
                raise ValueError(f"{name} must be a nonempty argv list")
            if not Path(raw[0]).is_absolute():
                raise ValueError(f"{name} executable must be absolute")
            commands[name] = tuple(raw)
        server_raw = value.get("server_command")
        if server_raw is not None:
            if (not isinstance(server_raw, list) or not server_raw or
                any(not isinstance(p, str) or not p for p in server_raw) or
                not Path(server_raw[0]).is_absolute()):
                raise ValueError("server_command must be an absolute executable argv list")
            if value["model_path"] not in server_raw:
                raise ValueError("server_command must name the exact staged model path")
        server_environment = value.get("server_environment", {})
        if (not isinstance(server_environment, dict) or
            any(key != "MESA_VK_DEVICE_SELECT" or selected != "1002:7551!"
                for key, selected in server_environment.items()) or
            (server_environment and server_raw is None)):
            raise ValueError("server_environment permits only MESA_VK_DEVICE_SELECT=1002:7551! with server_command")
        for name in ("workload_uid", "workload_gid"):
            if type(value.get(name)) is not int or value[name] < 1:
                raise ValueError(f"explicit non-root {name} is required")
        start_timeout = value.get("server_start_timeout_s", 90)
        if type(start_timeout) is not int or not 5 <= start_timeout <= 180:
            raise ValueError("server_start_timeout_s must be in 5..180")
        pressure_argv = commands["pressure_command"]
        if (len(pressure_argv) != 7 or pressure_argv[1:5] !=
            ("--pci", GPU_ID, "--max-mb", "{max_mb}") or
            pressure_argv[5] != "--hold-seconds" or
            not pressure_argv[6].isdecimal() or
            not 1 <= int(pressure_argv[6]) <= 30):
            raise ValueError("pressure command needs exact R9700 --pci, --max-mb {max_mb}, and 1..30 second hold")
        pressure = value.get("pressure_limit_mb")
        if type(pressure) is not int or not 1 <= pressure <= 1024:
            raise ValueError("pressure_limit_mb must be in 1..1024")
        duration = value.get("max_duration_s")
        if type(duration) is not int or not 600 <= duration <= 1200:
            raise ValueError("max_duration_s must be in 600..1200")
        return cls(endpoint, value["model_id"], value["model_path"],
                   value["expected_mountpoint"], source,
                   commands["load_command"], commands["pressure_command"],
                   pressure, duration, value["workload_uid"], value["workload_gid"],
                   tuple(server_raw) if server_raw is not None else None,
                   dict(server_environment), start_timeout)

    def to_dict(self) -> dict:
        return {
            "endpoint": self.endpoint, "model_id": self.model_id,
            "model_path": self.model_path, "expected_mountpoint": self.expected_mountpoint,
            "throughput_source": self.throughput_source,
            "load_command": list(self.load_command),
            "pressure_command": list(self.pressure_command),
            "pressure_limit_mb": self.pressure_limit_mb,
            "max_duration_s": self.max_duration_s,
            "workload_uid": self.workload_uid, "workload_gid": self.workload_gid,
            "server_command": list(self.server_command) if self.server_command else None,
            "server_environment": dict(self.server_environment),
            "server_start_timeout_s": self.server_start_timeout_s,
        }


def choose_bounded_value(current: float, lower: float | None, upper: float | None, *,
                         step: float) -> float:
    values = (current, lower, upper, step)
    if any(v is None or isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
           for v in values) or lower >= upper or step <= 0:
        raise CaseFailure("safe mutation bounds are unavailable")
    if not lower <= current <= upper:
        raise CaseFailure("current setting is outside reported limits")
    candidate = current + step if current + step <= upper else current - step
    if not lower <= candidate <= upper or candidate == current:
        raise CaseFailure("no distinct bounded mutation value")
    return candidate


def controlled_guard_margin(vram_used_bytes: int, gtt_total_bytes: int,
                            pressure_limit_mb: int) -> tuple[float, int, int]:
    """Pick an earlier hold with release below baseline using <= half the load budget.

    The configured margin only makes the candidate guard *more* conservative.
    Return margin, engage bytes, and the allowed pressure allocation in MB.
    """
    from shared import safety
    if (type(vram_used_bytes) is not int or type(gtt_total_bytes) is not int or
        vram_used_bytes < 0 or gtt_total_bytes <= 0 or
        type(pressure_limit_mb) is not int or not 1 <= pressure_limit_mb <= 1024):
        raise CaseFailure("guard baseline or bounded pressure limit is unavailable")
    allowed_mb = min(pressure_limit_mb, int(gtt_total_bytes * 0.05 / 1_048_576))
    allowance = allowed_mb * 1_048_576
    if allowance < 4 * 1_048_576:
        raise CaseFailure("safe pressure allowance is too small for controlled guard proof")
    half_allowance = allowance // 2
    engage = max(int(vram_used_bytes * 1.30) + 1_048_576,
                 vram_used_bytes + min(half_allowance, 256 * 1_048_576))
    release = int(engage * safety.EVICT_GUARD_RELEASE_FRACTION)
    if (engage > vram_used_bytes + half_allowance or
        release <= vram_used_bytes + 1_048_576 or
        engage >= int(gtt_total_bytes * safety.EVICT_GUARD_MARGIN_DEFAULT)):
        raise CaseFailure("baseline VRAM is too high for bounded earlier-hold proof")
    margin = engage / gtt_total_bytes
    safety.validate_evict_guard_margin(margin)
    return margin, engage, allowed_mb


def summarize_rows(rows: list[dict]) -> dict:
    by_name = {row["name"]: row for row in rows}
    failed = [name for name in REQUIRED_CASES if by_name.get(name, {}).get("status") == "fail"]
    pending = [name for name in REQUIRED_CASES if by_name.get(name, {}).get("status") not in ("pass", "fail")]
    return {"passed": False if failed else None if pending else True,
            "failed_cases": failed, "pending_cases": pending, "rows": rows}


def require_private_runtime(source_root: Path, interpreter: Path, script: Path) -> None:
    """Reject a privileged run from a mutable user checkout or Python env."""
    source_root = Path(source_root).absolute()
    interpreter = Path(interpreter).absolute()
    script = Path(script).absolute()
    if os.geteuid() != 0 or not interpreter.is_relative_to(source_root) or not script.is_relative_to(source_root):
        raise CaseFailure("physical run needs a root-private interpreter and source clone")
    items = [source_root, script, interpreter,
             source_root / "client", source_root / "shared", source_root / ".git"]
    if interpreter.is_symlink():
        items.append(interpreter.resolve(strict=True))
    for item in items:
        for ancestor in (item, *item.parents):
            try:
                metadata = ancestor.lstat()
            except OSError as exc:
                raise CaseFailure(f"physical source/runtime path unavailable: {ancestor}") from exc
            if metadata.st_uid != 0 or (
                not stat.S_ISLNK(metadata.st_mode) and
                metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            ):
                raise CaseFailure(f"physical source/runtime is not root-owned and private: {ancestor}")


def require_private_artifact(artifact: Path) -> None:
    """Only a root-owned staged release may be launched as root."""
    artifact = Path(artifact).absolute()
    if os.geteuid() != 0 or not artifact.is_dir():
        raise CaseFailure("packaged daemon requires a root-private staged release")
    for item in (artifact, *artifact.parents, *artifact.rglob("*")):
        metadata = item.lstat()
        if metadata.st_uid != 0 or (
            not stat.S_ISLNK(metadata.st_mode) and
            metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        ):
            raise CaseFailure(f"staged release is not root-owned and private: {item}")


def require_approved_executable(executable: str, pinned: dict) -> Path:
    """Recheck signed ELF bytes and root-controlled ancestry before launch."""
    path = Path(executable)
    if not path.is_absolute() or ".." in path.parts:
        raise UnsafeOwnership("approved executable path is not absolute and canonical")
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_file():
            raise UnsafeOwnership("approved executable is not a regular file")
        for item in (path, *path.parents, resolved, *resolved.parents):
            mode = item.lstat()
            if mode.st_uid != 0 or (not stat.S_ISLNK(mode.st_mode) and
                                    mode.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
                raise UnsafeOwnership(f"approved executable is not root controlled: {item}")
        with resolved.open("rb") as source:
            if source.read(4) != b"\x7fELF":
                raise UnsafeOwnership("approved executable is not direct ELF")
        if not isinstance(pinned, dict) or pinned.get(str(resolved)) != sha256_file(resolved):
            raise UnsafeOwnership(f"approved executable bytes changed: {resolved}")
        return resolved
    except OSError as exc:
        raise UnsafeOwnership(f"approved executable unavailable: {path}") from exc


def require_approved_model(model_path: str, mountpoint: str, pinned: dict,
                           stage: Path) -> Path:
    """Bind the selected model bytes to the signed, root-controlled stage."""
    from client.workload_identity import inspect_model_path
    model = Path(model_path)
    models = stage / "models"
    if (not model.is_absolute() or ".." in model.parts or
        model.parent != models or not Path(mountpoint).is_absolute()):
        raise UnsafeOwnership("selected model must be in this run's root-private models directory")
    try:
        resolved = model.resolve(strict=True)
        if resolved != model or not resolved.is_file():
            raise UnsafeOwnership("selected model path is not a regular canonical file")
        for item in (model, *model.parents):
            metadata = item.lstat()
            if metadata.st_uid != 0 or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                raise UnsafeOwnership(f"selected model is not root controlled: {item}")
        if not isinstance(pinned, dict) or pinned.get(str(model)) != sha256_file(model):
            raise UnsafeOwnership("selected model bytes changed after approval")
        evidence = inspect_model_path(str(model), expected_mountpoint=mountpoint)
        if evidence.state != "present" or evidence.mountpoint != mountpoint:
            raise UnsafeOwnership("selected model mountpoint is not the actual mounted filesystem")
        return model
    except OSError as exc:
        raise UnsafeOwnership(f"selected model unavailable: {model}") from exc


def require_private_window(receipt: Path, *, run_id: str) -> Path:
    """A user-owned run directory must never hold the maintenance HMAC key."""
    receipt = Path(receipt)
    if (not receipt.is_absolute() or ".." in receipt.parts or
        receipt.absolute() != receipt.resolve(strict=True) or
        receipt.parent != PRIVATE_STAGE_ROOT / run_id / "maintenance" or
        receipt.suffix != ".json"):
        raise UnsafeOwnership("exclusive-window receipt is not in this run's root-private stage")
    key = receipt.with_suffix(".key")
    if os.geteuid() != 0:
        raise UnsafeOwnership("exclusive-window validation requires root")
    for item in (receipt, key, *receipt.parents):
        try:
            metadata = item.lstat()
        except OSError as exc:
            raise UnsafeOwnership(f"exclusive-window path unavailable: {item}") from exc
        if metadata.st_uid != 0 or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise UnsafeOwnership(f"exclusive-window path is not root-private: {item}")
        if item == key and metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise UnsafeOwnership(f"exclusive-window key is not mode 0600: {item}")
    return key


class PhysicalMatrix:
    def __init__(self, run_root: Path):
        self.run_root = Path(run_root).resolve()
        self.row_root = self.run_root / "physical-linux"

    def _exclusive_window(self) -> dict:
        receipt_name = os.environ.get("RADEONTUNE_EXCLUSIVE_WINDOW_RECEIPT")
        if not receipt_name:
            raise UnsafeOwnership("signed exclusive-window receipt is required")
        path = Path(receipt_name)
        key_path = require_private_window(path, run_id=self.run_root.name)
        signed = json.loads(path.read_text())
        payload = signed["payload"]
        key = key_path.read_bytes()
        expected = hmac.new(key, canonical(payload), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signed["signature"]):
            raise UnsafeOwnership("exclusive-window signature is invalid")
        if payload["run_root"] != str(self.run_root) or payload["owner_unit"] != "r9700-tunerd.service":
            raise UnsafeOwnership("exclusive-window identity mismatch")
        run = AcceptanceRun.open(self.run_root)
        preflights = [entry for entry in run.ledger.records()
                      if entry.gate == "maintenance-preflight"]
        if not preflights or preflights[-1].passed is not True:
            raise UnsafeOwnership("exclusive-window has no passing owner preflight")
        matching = [Path(name) for name, digest in preflights[-1].artifacts.items()
                    if digest == payload.get("owner_receipt_sha256") and
                    Path(name).parent == self.run_root]
        if (len(matching) != 1 or not matching[0].is_file() or
            sha256_file(matching[0]) != payload.get("owner_receipt_sha256")):
            raise UnsafeOwnership("exclusive-window owner preflight hash mismatch")
        opened = dt.datetime.fromisoformat(payload["opened_at"])
        age = dt.datetime.now(dt.timezone.utc) - opened
        if not dt.timedelta(0) <= age <= dt.timedelta(minutes=15):
            raise UnsafeOwnership("exclusive-window receipt expired")
        if payload.get("ship_to_production_approved") or payload.get("retain_external_stopped_on_success"):
            raise UnsafeOwnership("physical matrix cannot use a final-install window")
        child = payload.get("child_command", [])
        if (not isinstance(child, list) or len(child) < 2 or
            Path(child[0]).resolve() != Path(sys.executable).resolve() or
            Path(child[1]).resolve() != Path(__file__).resolve() or
            child[2:] != sys.argv[1:]):
            raise UnsafeOwnership("exclusive-window receipt is for another child")
        state = subprocess.run(("systemctl", "is-active", "r9700-tunerd.service"),
                               text=True, capture_output=True, check=False)
        if state.stdout.strip() != "inactive":
            raise UnsafeOwnership("external owner is active or unknown")
        return payload

    def _verify_artifact(self, artifact: Path) -> dict:
        from tools.verify_release import verify_release
        stage = PRIVATE_STAGE_ROOT / self.run_root.name
        if artifact != stage / "release" / artifact.name:
            raise CaseFailure("staged release is outside this run's root-private stage")
        require_private_artifact(artifact)
        failures = verify_release(artifact, run_selftest=False)
        if failures:
            raise CaseFailure("release verification failed: " + "; ".join(failures))
        manifest = json.loads((artifact / "build-manifest.json").read_text())
        run = AcceptanceRun.open(self.run_root)
        if not run.ledger.verify(("artifacts-provenance",)).passed:
            raise CaseFailure("accepted artifact provenance no longer verifies")
        proven = [entry for entry in run.ledger.records()
                  if entry.gate == "artifacts-provenance" and entry.passed is True]
        if not proven:
            raise CaseFailure("no passing artifacts-provenance receipt")
        originals = [Path(name).parent for name in proven[-1].artifacts
                     if Path(name).name == "build-manifest.json"]
        if len(originals) != 1:
            raise CaseFailure("accepted provenance has no unique release root")
        original_root = originals[0]
        accepted = {str(Path(name).relative_to(original_root)): digest
                    for name, digest in proven[-1].artifacts.items()
                    if Path(name).is_relative_to(original_root)}
        current = {str(Path(name).relative_to(artifact)): digest
                   for name, digest in artifact_hashes(artifact).items()}
        if current != accepted:
            raise CaseFailure("release artifact differs from accepted provenance")
        source_root = Path(__file__).resolve().parent.parent
        if source_root != stage / "source":
            raise CaseFailure("campaign client source is outside this run's root-private stage")
        require_private_runtime(source_root, Path(sys.executable), Path(__file__))
        commit = subprocess.run(("git", "rev-parse", "HEAD"), cwd=source_root,
                                text=True, capture_output=True, check=False)
        if commit.returncode or commit.stdout.strip() != manifest.get("commit"):
            raise CaseFailure("campaign client source commit differs from release artifact")
        clean = subprocess.run(("git", "status", "--porcelain", "--untracked-files=no", "--",
                                "client", "shared", "tools/physical_linux_matrix.py"),
                               cwd=source_root, text=True, capture_output=True, check=False)
        if clean.returncode or clean.stdout.strip():
            raise CaseFailure("campaign client or runner source differs from accepted commit")
        return manifest

    def _check_approved_inputs(self, window: dict, artifact: Path, workload_path: Path,
                               parsed_digest: str) -> None:
        pinned = window.get("approved_input_sha256")
        if not isinstance(pinned, dict):
            raise UnsafeOwnership("exclusive-window has no approved input hashes")
        inputs = (Path(__file__), Path(sys.executable),
                  artifact / "build-manifest.json", workload_path)
        for input_path in inputs:
            path = input_path.resolve(strict=True)
            actual = sha256_file(path)
            if pinned.get(str(path)) != actual:
                raise UnsafeOwnership(f"approved input changed: {path}")
            if input_path == workload_path and actual != parsed_digest:
                raise UnsafeOwnership("selected workload changed after parsing")
        workload = WorkloadSpec.from_dict(json.loads(workload_path.read_text()))
        require_approved_model(workload.model_path, workload.expected_mountpoint,
                               pinned, PRIVATE_STAGE_ROOT / self.run_root.name)
        if Path(workload.pressure_command[0]) != (PRIVATE_STAGE_ROOT / self.run_root.name /
                                                  "tools" / "vram-pressure"):
            raise UnsafeOwnership("pressure helper must be this run's staged vram-pressure")
        for command in (workload.pressure_command, workload.load_command, workload.server_command):
            if command is not None:
                require_approved_executable(command[0], pinned)

    def _write_row(self, name: str, status: str, observations: dict) -> dict:
        self.row_root.mkdir(parents=True, exist_ok=True)
        row = {"name": name, "status": status, "captured_at": utc_now(),
               "observations": observations}
        path = self.row_root / f"{name}.json"
        path.write_text(json.dumps(row, sort_keys=True, indent=2, allow_nan=False) + "\n")
        row["artifact"] = str(path)
        row["sha256"] = sha256_file(path)
        return row

    def _case_ownership(self, backend: object, manifest: dict) -> dict:
        hello = backend.rpc("hello", {"client": "physical-matrix", "version": manifest["version"],
                                      "protocol": "1.0", "capabilities": {}})
        gpus = backend.rpc("list_gpus", {})
        status = backend.rpc("daemon_status", {})
        match = next((gpu for gpu in gpus if gpu.get("id") == GPU_ID), None)
        if (hello.get("mock") is not False or hello.get("driver") != "amdgpu" or
            hello.get("version") != manifest.get("version") or not match or
            str(match.get("vendor_id")).lower() not in ("1002", "0x1002") or
            str(match.get("device_id")).lower() not in ("7551", "0x7551") or
            status.get("driver") != "amdgpu"):
            raise CaseFailure("packaged daemon did not identify the exact live R9700")
        if not all(match.get("supports", {}).get(field) is True
                   for field in ("power_cap", "fan_control", "runtime_pm")):
            raise CaseFailure("required R9700 capabilities are absent")
        return {"hello": hello, "gpu": match, "daemon_status": status,
                "artifact_commit": manifest.get("commit")}

    def _case_telemetry(self, backend: object, workload: WorkloadSpec) -> dict:
        backend.ensure_server(workload)
        identity = backend.discover_workload(workload)
        if identity.get("process_gpu_verified") is not True:
            raise CaseFailure("selected model server is not verified on the R9700", identity)
        if identity.get("process_model_verified") is not True:
            raise CaseFailure("selected model process does not name the staged GGUF", identity)
        sample = backend.rpc("get_telemetry", {"gpu": GPU_ID})
        second = backend.sysfs_telemetry()
        if sample.get("awake") is not True or sample.get("stale_s", 0) > 2:
            raise CaseFailure("telemetry is asleep or stale")
        for label, key, tolerance in (("power", "power_w", 15), ("fan", "fan_rpm", 250)):
            first, other = sample.get(key), second.get(key)
            if first is None or other is None or abs(first - other) > tolerance:
                raise CaseFailure(f"{label} telemetry does not correlate with sysfs")
        junction = sample.get("temp_c", {}).get("junction")
        if junction is None or second.get("junction_c") is None or abs(junction - second["junction_c"]) > 8:
            raise CaseFailure("junction temperature does not correlate with sysfs")
        return {"model_identity": identity, "daemon": sample, "sysfs": second}

    def _case_mutation(self, backend: object, gpu: str) -> dict:
        before = backend.rpc("get_state", {"gpu": gpu})
        limits = backend.rpc("get_limits", {"gpu": gpu})
        observations = {"before": before, "limits": limits}
        try:
            cap = limits.get("power_cap_w", {})
            target = choose_bounded_value(before.get("power_cap_w"), cap.get("min"), cap.get("max"), step=5)
            applied = backend.rpc("set_power_cap", {"gpu": gpu, "watts": target, "wake": True})
            readback = backend.rpc("get_state", {"gpu": gpu})
            sysfs = backend.sysfs_power_w()
            observations["power"] = {"requested": target, "applied": applied,
                                      "readback": readback, "sysfs_w": sysfs}
            if readback.get("power_cap_w") is None or abs(readback["power_cap_w"] - target) > 1 or abs(sysfs - target) > 1:
                raise CaseFailure("power mutation read-back mismatch", observations)
            infos = backend.rpc("list_gpus", {})
            info = next((item for item in infos if item.get("id") == gpu), {})
            supports = info.get("supports", {})
            field = ("voltage_offset_mv" if supports.get("voltage_offset") else
                     "clock_offset_mhz" if supports.get("clock_offset") else None)
            if field is None:
                observations["offset"] = {"status": "unsupported"}
            else:
                bounds = limits.get(field) or {}
                key = "mv" if field == "voltage_offset_mv" else "mhz"
                method = "set_voltage_offset" if key == "mv" else "set_clock_offset"
                offset = choose_bounded_value(before.get(field), bounds.get("min"), bounds.get("max"), step=10)
                backend.rpc(method, {"gpu": gpu, key: int(offset), "wake": True})
                state = backend.rpc("get_state", {"gpu": gpu})
                sysfs_offset = backend.sysfs_offset(field)
                observations["offset"] = {"field": field, "requested": offset,
                                           "readback": state.get(field), "sysfs": sysfs_offset}
                if state.get(field) != offset or sysfs_offset != offset:
                    raise CaseFailure("offset mutation read-back mismatch", observations)
            return observations
        finally:
            backend.ensure_stock()

    def _case_fan_exit(self, backend: object, gpu: str, mode: str) -> dict:
        from shared.fan_presets import PRESETS
        from shared.profiles import WORKLOAD_INFERENCE
        curve = [list(point) for point in PRESETS[WORKLOAD_INFERENCE].points]
        before = backend.sysfs_fan()
        observations = {"before": before, "curve": curve, "exit": mode}
        try:
            applied = backend.rpc("set_fan_curve", {"gpu": gpu, "points": curve, "wake": True})
            state = backend.rpc("get_state", {"gpu": gpu})
            committed = backend.sysfs_fan()
            observations.update({"applied": applied, "state": state, "committed": committed})
            if state.get("fan", {}).get("mode") != "curve" or committed == before:
                raise CaseFailure("fan curve was not committed and read back", observations)
            backend.stop(mode)
            after = backend.sysfs_fan()
            observations["after_exit"] = after
            if after != before:
                raise CaseFailure(f"fan fallback absent after {mode} exit", observations)
            return observations
        finally:
            backend.ensure_stock()

    def _case_runtime_pm(self, backend: object, workload: WorkloadSpec) -> dict:
        readings = backend.observe_idle(min(120, workload.max_duration_s // 6))
        if not any(item.get("runtime_status") == "suspended" for item in readings):
            raise CaseFailure("runtime PM did not suspend in the bounded idle window")
        original_control = readings[0].get("control")
        state = backend.rpc("get_state", {"gpu": GPU_ID})
        bounds = backend.rpc("get_limits", {"gpu": GPU_ID})["power_cap_w"]
        target = choose_bounded_value(state.get("power_cap_w"), bounds.get("min"), bounds.get("max"), step=5)
        try:
            backend.rpc("set_power_cap", {"gpu": GPU_ID, "watts": target, "wake": True})
            awake = backend.read_pm()
            if awake.get("runtime_status") != "active":
                raise CaseFailure("wake mutation did not bring GPU active")
        finally:
            backend.ensure_stock()
        released = backend.read_pm()
        if released.get("control") != original_control:
            raise CaseFailure("temporary runtime PM hold was not released")
        return {"idle": readings, "awake": awake, "released": released}

    def _case_guard(self, backend: object, workload: WorkloadSpec) -> dict:
        from shared import safety
        from client.headroom import assess_headroom
        default = backend.wait_guard_ready(safety.EVICT_GUARD_MARGIN_DEFAULT)
        default_guard = default["eviction_guard"]
        r9700 = default_guard["gpus"][GPU_ID]
        if r9700.get("holding") is not False:
            raise CaseFailure("R9700 is already held at the production guard margin")
        headroom = assess_headroom(
            vram_used_bytes=r9700.get("vram_used_bytes"),
            gtt_total_bytes=r9700.get("gtt_total_bytes"),
            margin=default_guard.get("margin"),
        ).to_dict()
        if headroom.get("known") is not True:
            raise CaseFailure("default-margin R9700 headroom is unavailable")
        margin, engage, allowed_mb = controlled_guard_margin(
            r9700.get("vram_used_bytes"), r9700.get("gtt_total_bytes"),
            workload.pressure_limit_mb,
        )
        observations = {
            "default_margin": safety.EVICT_GUARD_MARGIN_DEFAULT,
            "default_status": default,
            "default_headroom": headroom,
            "controlled_margin": margin,
            "controlled_engage_bytes": engage,
            "controlled_pressure_limit_mb": allowed_mb,
            "controlled_config_scope": "private candidate only; earlier hold",
        }
        switched = False
        try:
            switched = True
            controlled = backend.switch_guard_margin(margin)
            observations["controlled_start"] = controlled
            if controlled["eviction_guard"]["gpus"][GPU_ID].get("holding") is not False:
                raise CaseFailure("controlled guard holds before pressure")
            pressure = backend.run_pressure(workload)
            observations["controlled_pressure"] = pressure
            states = pressure["during"]
            after = pressure["after"]
            observations["controlled_after"] = after
            gpu_states = [state.get("eviction_guard", {}).get("gpus", {}).get(GPU_ID, {})
                          for state in states]
            if not any(item.get("holding") is True for item in gpu_states):
                raise CaseFailure("bounded pressure did not engage earlier-hold guard")
            if after.get("eviction_guard", {}).get("gpus", {}).get(GPU_ID, {}).get("holding") is not False:
                raise CaseFailure("controlled guard did not release after pressure")
        except BaseException as exc:
            observations["error"] = str(exc)
            raise CaseFailure(str(exc), observations) from exc
        finally:
            if switched:
                try:
                    restored = backend.switch_guard_margin(None)
                    observations["restored_default_status"] = restored
                except BaseException as exc:
                    observations["default_restore_error"] = str(exc)
                    raise CaseFailure("default guard configuration was not restored", observations) from exc
        restored_guard = observations["restored_default_status"]["eviction_guard"]
        if (abs(restored_guard.get("margin", -1) - safety.EVICT_GUARD_MARGIN_DEFAULT) > 1e-9 or
            restored_guard.get("gpus", {}).get(GPU_ID, {}).get("holding") is not False):
            raise CaseFailure("default-margin guard did not return to ready/released state", observations)
        return observations

    def _case_inference(self, backend: object, workload: WorkloadSpec) -> dict:
        backend.ensure_server(workload)
        identity = backend.discover_workload(workload)
        if (identity.get("model_id") != workload.model_id or
            identity.get("process_gpu_verified") is not True or
            identity.get("process_model_verified") is not True or
            identity.get("model_mount_present") is not True or
            identity.get("model_file", {}).get("path") != workload.model_path):
            raise CaseFailure("selected model process, GPU, or mount correlation is unverified")
        campaign = backend.run_campaign(workload, abort=False)
        if (campaign.get("outcome") != "completed" or
            campaign.get("restore_confirmed") is not True or
            campaign.get("proposal") is None or campaign.get("baseline") is None or
            campaign.get("report") is None or campaign.get("measured_tokens_per_joule") is None or
            campaign.get("measured_decode_tps") is None or
            not campaign.get("analysis") or
            campaign.get("baseline", {}).get("score_key") != "tokens_per_joule" or
            any(campaign.get(name) is None for name in
                ("measured_prefill_tps", "max_junction_c", "mean_power_w",
                 "mean_gfx_clock_mhz", "min_memory_headroom_mb"))):
            raise CaseFailure("AI soak did not produce complete measured and restored evidence")
        return {"identity": identity, "campaign": campaign}

    def _case_campaign_abort(self, backend: object, workload: WorkloadSpec) -> dict:
        before = backend.rpc("get_state", {"gpu": GPU_ID})
        campaign = backend.run_campaign(workload, abort=True)
        after = backend.rpc("get_state", {"gpu": GPU_ID})
        if (campaign.get("outcome") != "aborted" or campaign.get("restore_confirmed") is not True or
            before.get("voltage_offset_mv") != after.get("voltage_offset_mv") or
            before.get("power_cap_w") != after.get("power_cap_w")):
            raise CaseFailure("aborted campaign did not restore pre-campaign profile")
        return {"before": before, "campaign": campaign, "after": after}

    def run_mutation_cases(self, *, artifact: Path | None = None, workload: WorkloadSpec | None = None,
                           backend: object | None = None,
                           workload_spec_path: Path | None = None,
                           workload_sha256: str | None = None,
                           verify_artifact: Callable[[Path], dict] | None = None) -> dict:
        window = self._exclusive_window()
        if artifact is None or workload is None:
            raise ValueError("verified artifact and selected workload are required")
        artifact = Path(artifact).resolve(strict=True)
        if verify_artifact is None:
            if workload_spec_path is None or workload_sha256 is None:
                raise UnsafeOwnership("selected workload file and parsed hash are required")
            self._check_approved_inputs(window, artifact, workload_spec_path, workload_sha256)
        manifest = (verify_artifact or self._verify_artifact)(artifact)
        # Catch a missing Qt runtime before the packaged daemon can touch a GPU.
        if backend is None:
            try:
                import PySide6  # noqa: F401 - the campaign runner requires QtCore
            except ImportError as exc:
                raise CaseFailure("physical child Python needs PySide6 for the AI campaign") from exc
            from client.workload import NullThroughput, build_throughput_source
            if isinstance(build_throughput_source(workload.throughput_source), NullThroughput):
                raise CaseFailure("selected throughput source is invalid")
            for executable in (workload.load_command[0], workload.pressure_command[0]):
                if not Path(executable).is_file() or not os.access(executable, os.X_OK):
                    raise CaseFailure(f"selected workload executable is unavailable: {executable}")
            if workload.server_command is not None and (
                not Path(workload.server_command[0]).is_file() or
                not os.access(workload.server_command[0], os.X_OK)
            ):
                raise CaseFailure("selected server executable is unavailable")
        backend = backend or LinuxBackend(artifact, self.run_root,
                                          approved_inputs=window.get("approved_input_sha256"))
        rows = []
        cases = [
            ("ownership", lambda: self._case_ownership(backend, manifest)),
            ("runtime-pm", lambda: self._case_runtime_pm(backend, workload)),
            ("eviction-headroom", lambda: self._case_guard(backend, workload)),
            ("telemetry-correlation", lambda: self._case_telemetry(backend, workload)),
            ("mutation-readback", lambda: self._case_mutation(backend, GPU_ID)),
            *((f"fan-{mode}", lambda mode=mode: self._case_fan_exit(backend, GPU_ID, mode))
              for mode in ("clean", "term", "kill", "crash")),
            ("inference-soak", lambda: self._case_inference(backend, workload)),
            ("campaign-abort-restore", lambda: self._case_campaign_abort(backend, workload)),
        ]
        started = False
        aborted = False
        old_term = signal.getsignal(signal.SIGTERM)
        old_alarm = signal.getsignal(signal.SIGALRM)
        old_int = signal.getsignal(signal.SIGINT)
        def interrupted(signum: int, _frame: object) -> None:
            raise KeyboardInterrupt(f"physical matrix interrupted by signal {signum}")
        signal.signal(signal.SIGTERM, interrupted)
        signal.signal(signal.SIGALRM, interrupted)
        # One full AI soak may use most of max_duration_s. Reserve separately
        # for idle/guard, server start, four fan restarts, and abort cleanup.
        overall_timeout_s = workload.max_duration_s + workload.server_start_timeout_s + 420
        signal.setitimer(signal.ITIMER_REAL, overall_timeout_s)
        try:
            try:
                backend.start()
                started = True
            except BaseException as exc:
                rows.append(self._write_row("ownership", "fail", {"error": str(exc), "phase": "daemon start"}))
                aborted = True
            for name, case in cases:
                if name == "ownership" and rows:
                    continue
                if aborted:
                    rows.append(self._write_row(name, "pending", {"reason": "earlier case failed"}))
                    continue
                try:
                    rows.append(self._write_row(name, "pass", case()))
                except BaseException as exc:
                    observations = {"error": str(exc)}
                    observations.update(getattr(exc, "observations", {}))
                    rows.append(self._write_row(name, "fail", observations))
                    aborted = True
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            server_stop_error = None
            try:
                if hasattr(backend, "stop_server"):
                    backend.stop_server()
            except BaseException as exc:
                server_stop_error = str(exc)
            try:
                if started or getattr(backend, "process", None) is not None:
                    restored = backend.ensure_stock()
                    rows.append(self._write_row("final-stock-restore", "fail" if server_stop_error else "pass",
                                                {"stock": restored, "server_stop_error": server_stop_error}))
                else:
                    rows.append(self._write_row("final-stock-restore", "pending", {"reason": "candidate never started"}))
            except BaseException as exc:
                rows.append(self._write_row("final-stock-restore", "fail",
                                            {"error": str(exc), "server_stop_error": server_stop_error}))
            try:
                backend.close()
            except BaseException as exc:
                rows = [row for row in rows if row["name"] != "final-stock-restore"]
                rows.append(self._write_row("final-stock-restore", "fail",
                                            {"error": f"candidate stop failed: {exc}"}))
            if verify_artifact is None:
                try:
                    require_approved_model(workload.model_path, workload.expected_mountpoint,
                                           window.get("approved_input_sha256"),
                                           PRIVATE_STAGE_ROOT / self.run_root.name)
                except BaseException as exc:
                    rows = [row for row in rows if row["name"] != "final-stock-restore"]
                    rows.append(self._write_row("final-stock-restore", "fail",
                                                {"error": f"selected model integrity failed: {exc}"}))
            signal.signal(signal.SIGTERM, old_term)
            signal.signal(signal.SIGALRM, old_alarm)
            signal.signal(signal.SIGINT, old_int)
            summary = summarize_rows(rows)
            summary.update({"captured_at": utc_now(), "artifact": str(artifact),
                            "artifact_version": manifest.get("version"),
                            "artifact_commit": manifest.get("commit"),
                            "runner_sha256": sha256_file(Path(__file__)),
                            "python": sys.executable,
                            "overall_timeout_s": overall_timeout_s,
                            "workload": workload.to_dict()})
            (self.run_root / "physical-linux.json").write_text(
                json.dumps(summary, sort_keys=True, indent=2, allow_nan=False) + "\n")
        return summary

    def prepare(self, artifact: Path) -> dict:
        pci = Path(f"/sys/bus/pci/devices/{GPU_ID}")
        def read(name: str) -> str | None:
            try:
                return (pci / name).read_text().strip()
            except OSError:
                return None
        state = subprocess.run(("systemctl", "is-active", "r9700-tunerd.service"),
                               text=True, capture_output=True, check=False)
        result = {"passed": None, "reason": "physical matrix has not run",
                  "captured_at": utc_now(), "evidence_class": 7,
                  "pci_id": pci.name, "vendor": read("vendor"), "device": read("device"),
                  "driver": str((pci / "driver").resolve()) if (pci / "driver").exists() else None,
                  "external_owner_state": state.stdout.strip() or "unknown",
                  "artifact_hashes": artifact_hashes(artifact), "pending_cases": list(REQUIRED_CASES)}
        self.run_root.mkdir(parents=True, exist_ok=True)
        (self.run_root / "physical-linux.json").write_text(
            json.dumps(result, sort_keys=True, indent=2, allow_nan=False) + "\n")
        return result


class LinuxBackend:
    """Packaged daemon IPC and read-only hardware evidence for one R9700."""

    def __init__(self, artifact: Path, run_root: Path, *, device_root: Path | None = None,
                 runtime_root: Path | None = None, approved_inputs: dict | None = None):
        self.artifact = Path(artifact)
        self.root = runtime_root or PRIVATE_STAGE_ROOT / Path(run_root).name / "physical-runtime"
        self.socket_path = self.root / "tunerd.sock"
        self.device = device_root or Path(f"/sys/bus/pci/devices/{GPU_ID}")
        self.default_config = self.root / "guard-default.conf"
        self.controlled_config = self.root / "guard-controlled.conf"
        self.config_path = self.default_config
        self.process: subprocess.Popen | None = None
        self.server_process: subprocess.Popen | None = None
        self.log = None
        self.server_log = None
        self.approved_inputs = approved_inputs

    def verify_executable(self, command: tuple[str, ...]) -> Path:
        return require_approved_executable(command[0], self.approved_inputs)

    def start(self) -> None:
        if self.process is not None and self.process.poll() is None:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        self._write_config(self.default_config, 0.90)
        if self.config_path != self.default_config and not self.config_path.is_file():
            raise CaseFailure("controlled guard config is missing")
        self.socket_path.unlink(missing_ok=True)
        if self.log is not None:
            self.log.close()
        self.log = (self.root / "tunerd.log").open("ab")
        binary = self.artifact / "frozen" / "tunerd" / "tunerd"
        self.process = subprocess.Popen(
            (str(binary), "--socket", str(self.socket_path), "--state-dir", str(self.root / "state")),
            stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT,
            start_new_session=True, env={**workload_environment(),
                                         "TUNERD_CONFIG": str(self.config_path)},
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise CaseFailure(f"packaged daemon exited during startup: {self.process.returncode}")
            if self.socket_path.exists():
                try:
                    self.rpc("hello", {"client": "physical-matrix", "version": "1.0.0", "protocol": "1.0"})
                    return
                except (OSError, CaseFailure):
                    pass
            time.sleep(0.1)
        raise CaseFailure("packaged daemon did not expose IPC within 15 seconds")

    def _write_config(self, path: Path, margin: float) -> None:
        from shared import safety
        safety.validate_evict_guard_margin(margin)
        content = f"EVICT_GUARD=1\nEVICT_GUARD_MARGIN={margin:.15g}\n"
        if path.exists():
            if path.read_text() == content:
                return
            if path != self.controlled_config:
                raise CaseFailure("default guard config changed in private runtime")
            path.unlink()
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.write(descriptor, content.encode())
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def wait_guard_ready(self, margin: float, timeout_s: float = 15) -> dict:
        deadline = time.monotonic() + timeout_s
        last = {}
        while time.monotonic() < deadline:
            last = self.rpc("daemon_status", {})
            guard = last.get("eviction_guard", {})
            r9700 = guard.get("gpus", {}).get(GPU_ID, {})
            if (guard.get("enabled") is True and guard.get("ready") is True and
                r9700.get("evaluated") is True and
                isinstance(guard.get("margin"), (int, float)) and
                abs(guard["margin"] - margin) < 1e-9):
                return last
            time.sleep(0.5)
        raise CaseFailure(f"guard did not become ready at margin {margin}: {last}")

    def switch_guard_margin(self, margin: float | None) -> dict:
        """Stock-reset and restart only the private candidate with a chosen threshold."""
        self.ensure_stock()
        self.stop("clean")
        if margin is None:
            self.config_path = self.default_config
            expected = 0.90
        else:
            self._write_config(self.controlled_config, margin)
            self.config_path = self.controlled_config
            expected = margin
        self.start()
        return self.wait_guard_ready(expected)

    def rpc(self, method: str, params: dict | None = None) -> object:
        from shared.protocol import make_request
        payload = json.dumps(make_request(method, params or {}, 1)).encode() + b"\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(10)
            conn.connect(str(self.socket_path))
            conn.sendall(payload)
            line = bytearray()
            while not line.endswith(b"\n") and len(line) <= 4_000_000:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                line.extend(chunk)
        if not line.endswith(b"\n") or len(line) > 4_000_000:
            raise CaseFailure(f"{method} IPC response missing or oversized")
        reply = json.loads(line)
        if reply.get("id") != 1:
            raise CaseFailure(f"{method} IPC response id mismatch")
        if "error" in reply:
            raise CaseFailure(f"{method} IPC error: {reply['error']}")
        return reply["result"]

    def stop(self, mode: str) -> None:
        process = self.process
        if process is None or process.poll() is not None:
            return
        if mode == "clean":
            self.rpc("shutdown", {})
        else:
            signum = {"term": signal.SIGTERM, "kill": signal.SIGKILL,
                      "crash": signal.SIGABRT}.get(mode)
            if signum is None:
                raise ValueError(f"unknown daemon exit mode {mode}")
            os.killpg(process.pid, signum)
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)
            raise CaseFailure(f"daemon failed to stop after {mode}")
        self.socket_path.unlink(missing_ok=True)

    def ensure_stock(self) -> dict:
        if self.process is None or self.process.poll() is not None:
            self.start()
        result = self.rpc("reset_defaults", {"gpu": GPU_ID, "wake": True})
        state = self.rpc("get_state", {"gpu": GPU_ID})
        if state.get("stock") is not True or state.get("fan", {}).get("mode") != "auto":
            raise CaseFailure("daemon did not confirm Stock and automatic fan restoration")
        return {"reset": result, "readback": state, "fan_sysfs": self.sysfs_fan()}

    def close(self) -> None:
        server_error = None
        try:
            self.stop_server()
        except BaseException as exc:
            server_error = exc
        try:
            if self.process is not None and self.process.poll() is None:
                try:
                    self.stop("clean")
                except BaseException:
                    if self.process.poll() is None:
                        os.killpg(self.process.pid, signal.SIGKILL)
                        self.process.wait(timeout=5)
                    raise
        finally:
            if self.log is not None:
                self.log.close()
                self.log = None
        if server_error is not None:
            raise server_error

    def ensure_server(self, workload: WorkloadSpec) -> None:
        """Start only the operator-selected local model server, if requested."""
        if workload.server_command is None:
            return
        if self.server_process is not None and self.server_process.poll() is None:
            return
        from client.models import ModelServerScanner
        from client.discovery import scan_listening_sockets
        if any(entry.base_url.rstrip("/") == workload.endpoint.rstrip("/")
               for entry in scan_listening_sockets().endpoints):
            raise CaseFailure("selected server endpoint is already occupied before launch")
        self.verify_executable(workload.server_command)
        self.server_log = (self.root / "model-server.log").open("ab")
        self.server_process = subprocess.Popen(
            workload.server_command, stdin=subprocess.DEVNULL, stdout=self.server_log,
            stderr=subprocess.STDOUT, start_new_session=True,
            user=workload.workload_uid, group=workload.workload_gid, extra_groups=[],
            env=workload_environment(workload.server_environment),
        )
        deadline = time.monotonic() + workload.server_start_timeout_s
        while time.monotonic() < deadline:
            if self.server_process.poll() is not None:
                raise CaseFailure(f"selected model server exited: {self.server_process.returncode}")
            scan = ModelServerScanner(seeds=(workload.endpoint,), discover=False).scan()
            if any(server.reachable and workload.model_id in server.model_ids
                   for server in scan.model_servers
                   if server.base_url.rstrip("/") == workload.endpoint.rstrip("/")):
                return
            time.sleep(2)
        raise CaseFailure("selected model server did not expose selected model before startup deadline")

    def stop_server(self) -> None:
        try:
            process = self.server_process
            if process is not None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)
                    raise CaseFailure("selected model server required SIGKILL during teardown")
        finally:
            if self.server_log is not None:
                self.server_log.close()
                self.server_log = None

    def read_pm(self) -> dict:
        def read(path: str) -> str | None:
            try:
                return (self.device / path).read_text().strip()
            except OSError:
                return None
        return {"runtime_status": read("power/runtime_status"),
                "control": read("power/control"),
                "runtime_suspended_time": read("power/runtime_suspended_time"),
                "power_state": read("power_state")}

    def observe_idle(self, seconds: int) -> list[dict]:
        readings = []
        deadline = time.monotonic() + seconds
        while True:
            readings.append({"at": utc_now(), **self.read_pm()})
            if readings[-1]["runtime_status"] == "suspended" or time.monotonic() >= deadline:
                return readings
            time.sleep(min(5, deadline - time.monotonic()))

    def _hwmon(self) -> Path:
        if self.read_pm()["runtime_status"] != "active":
            raise CaseFailure("refusing hwmon access while GPU is not active")
        roots = sorted((self.device / "hwmon").glob("hwmon*"))
        if len(roots) != 1:
            raise CaseFailure("R9700 hwmon directory is missing or ambiguous")
        return roots[0]

    def sysfs_power_w(self) -> float:
        return int((self._hwmon() / "power1_cap").read_text().strip()) / 1_000_000

    def sysfs_fan(self) -> str:
        if self.read_pm()["runtime_status"] != "active":
            raise CaseFailure("refusing fan sysfs access while GPU is not active")
        path = self.device / "gpu_od" / "fan_ctrl" / "fan_curve"
        if path.exists():
            return path.read_text().strip()
        return (self._hwmon() / "pwm1_enable").read_text().strip()

    def sysfs_offset(self, field: str) -> int:
        if self.read_pm()["runtime_status"] != "active":
            raise CaseFailure("refusing OD sysfs access while GPU is not active")
        section = "OD_VDDGFX_OFFSET" if field == "voltage_offset_mv" else "OD_SCLK"
        unit = "mV" if field == "voltage_offset_mv" else "Mhz"
        content = (self.device / "pp_od_clk_voltage").read_text()
        match = re.search(rf"(?m)^{section}:\s*\n\s*(-?\d+)\s*{unit}\s*$", content, re.I)
        if not match:
            raise CaseFailure(f"hardware {field} read-back is unavailable")
        return int(match.group(1))

    def sysfs_telemetry(self) -> dict:
        hwmon = self._hwmon()
        def number(name: str, divisor: float) -> float | None:
            try:
                return int((hwmon / name).read_text().strip()) / divisor
            except OSError:
                return None
        power = number("power1_average", 1_000_000)
        if power is None:
            power = number("power1_input", 1_000_000)
        junction = None
        for label in hwmon.glob("temp*_label"):
            if label.read_text().strip().lower() in ("junction", "hotspot"):
                junction = number(label.name.replace("_label", "_input"), 1000)
                break
        return {"power_w": power, "fan_rpm": number("fan1_input", 1),
                "junction_c": junction}

    def run_pressure(self, workload: WorkloadSpec) -> dict:
        before = self.rpc("daemon_status", {})
        gpu = before.get("eviction_guard", {}).get("gpus", {}).get(GPU_ID, {})
        gtt = gpu.get("gtt_total_bytes")
        baseline = gpu.get("vram_used_bytes")
        if (type(gtt) is not int or gtt <= 0 or
            type(baseline) is not int or baseline < 0):
            raise CaseFailure("R9700 GTT capacity or baseline VRAM is unavailable")
        allowed = min(workload.pressure_limit_mb, int(gtt * 0.05 / 1_048_576))
        if allowed < 1:
            raise CaseFailure("bounded pressure allowance is below 1 MB")
        argv = [part.replace("{max_mb}", str(allowed)) for part in workload.pressure_command]
        if Path(argv[0]) != self.root.parent / "tools" / "vram-pressure":
            raise CaseFailure("pressure helper is outside this run's private tools stage")
        self.verify_executable(workload.pressure_command)
        states = []
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True,
                                user=workload.workload_uid, group=workload.workload_gid,
                                extra_groups=[], env=workload_environment())
        try:
            deadline = time.monotonic() + int(argv[6]) + 10
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                states.append(self.rpc("daemon_status", {}))
                time.sleep(0.5)
            if proc.poll() is None:
                raise CaseFailure("bounded VRAM pressure helper exceeded its hold deadline")
            exit_code = proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=5)
        if exit_code != 0:
            raise CaseFailure(f"bounded VRAM pressure helper exited {exit_code}")
        observed = [item.get("eviction_guard", {}).get("gpus", {}).get(GPU_ID, {}).get("vram_used_bytes")
                    for item in states]
        peak = max((value for value in observed if type(value) is int), default=None)
        minimum_rise = max(4 * 1_048_576, min(allowed * 1_048_576 // 4, 32 * 1_048_576))
        if peak is None or peak - baseline < minimum_rise:
            raise CaseFailure("selected R9700 VRAM did not measurably rise while pressure helper held its BO")
        tolerance = max(16 * 1_048_576, allowed * 1_048_576 // 20)
        if peak - baseline > allowed * 1_048_576 + tolerance:
            raise CaseFailure("selected R9700 VRAM rise exceeded approved pressure bound")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            state = self.rpc("daemon_status", {})
            after_gpu = state.get("eviction_guard", {}).get("gpus", {}).get(GPU_ID, {})
            if (after_gpu.get("holding") is False and
                type(after_gpu.get("vram_used_bytes")) is int and
                abs(after_gpu["vram_used_bytes"] - baseline) <= tolerance):
                break
            time.sleep(0.5)
        else:
            raise CaseFailure("selected R9700 VRAM or guard hold did not return near baseline")
        return {"before": before, "during": states, "after": state,
                "peak_vram_used_bytes": peak, "vram_rise_bytes": peak - baseline,
                "baseline_vram_used_bytes": baseline, "return_tolerance_bytes": tolerance,
                "allowed_pressure_mb": allowed, "helper_exit_code": exit_code,
                "pressure_argv": argv}

    def discover_workload(self, workload: WorkloadSpec) -> dict:
        from client.models import ModelServerScanner
        from client.discovery import scan_listening_sockets
        from client.workload_identity import build_workload_identity
        scan = ModelServerScanner(seeds=(workload.endpoint,), discover=True).scan()
        server = next((server for server in scan.model_servers
                       if server.base_url.rstrip("/") == workload.endpoint.rstrip("/")
                       and server.reachable and workload.model_id in server.model_ids), None)
        listener = next((entry for entry in scan_listening_sockets().endpoints
                         if entry.base_url.rstrip("/") == workload.endpoint.rstrip("/")), None)
        if server is None or listener is None:
            raise CaseFailure("selected live endpoint/model is not discovered on a local listener")
        identity = build_workload_identity(
            server, listener, daemon_status=self.rpc("daemon_status", {}), now=time.time(),
            model_path_mapping={server.base_url: workload.model_path},
            mountpoint_mapping={server.base_url: workload.expected_mountpoint},
        )
        evidence = identity.to_dict()
        pid = evidence.get("process", {}).get("value", {}).get("pid")
        gpu_nodes = set()
        for entry in Path("/sys/class/drm").glob("*"):
            if (entry / "device").resolve() == self.device.resolve():
                gpu_nodes.add(str(Path("/dev/dri") / entry.name))
        process_gpu = False
        if isinstance(pid, int) and gpu_nodes:
            for fd in Path(f"/proc/{pid}/fd").glob("*"):
                try:
                    if os.readlink(fd).removesuffix(" (deleted)") in gpu_nodes:
                        process_gpu = True
                        break
                except OSError:
                    pass
        evidence["model_id"] = workload.model_id
        evidence["process_gpu_verified"] = process_gpu or (
            evidence.get("gpu", {}).get("confidence") == "verified" and
            evidence.get("gpu", {}).get("gpu") == GPU_ID)
        evidence["model_mount_present"] = (
            evidence.get("model_file", {}).get("state") == "present" and
            evidence.get("model_file", {}).get("mountpoint") == workload.expected_mountpoint)
        process_command = evidence.get("process", {}).get("value", {}).get("command")
        evidence["process_model_verified"] = (
            isinstance(process_command, str) and workload.model_path in process_command)
        evidence["gpu_nodes"] = sorted(gpu_nodes)
        return evidence

    def run_campaign(self, workload: WorkloadSpec, *, abort: bool) -> dict:
        from PySide6.QtCore import QCoreApplication
        from client.binner import BinnerRunner
        from client.campaign import AI_SOAK_PRESET, save_campaign
        from client.optimization import baseline_from_campaign
        from client.report import write_report
        from client.workload import build_throughput_source

        self.verify_executable(workload.load_command)

        application = QCoreApplication.instance() or QCoreApplication([])
        results_dir = self.root / "campaigns"
        runner = BinnerRunner(
            str(self.socket_path), GPU_ID, floor_mv=-25, step_mv=25,
            warmup_s=AI_SOAK_PRESET.warmup_s, seconds=AI_SOAK_PRESET.duration_s,
            cooldown_s=AI_SOAK_PRESET.cooldown_s, repeats=AI_SOAK_PRESET.repeats,
            randomise_order=AI_SOAK_PRESET.randomise_order,
            workload_cmd=shlex.join((
                "/usr/bin/env", "-i", "PATH=/usr/bin:/bin", "LC_ALL=C.UTF-8",
                "/usr/bin/timeout", "--signal=TERM", "--kill-after=5s", "120s",
                "/usr/bin/setpriv", "--reuid", str(workload.workload_uid),
                "--regid", str(workload.workload_gid), "--clear-groups", "--",
                *workload.load_command,
            )),
            throughput=build_throughput_source(workload.throughput_source),
            results_dir=str(results_dir),
        )
        finished = []
        runner.campaign_finished.connect(finished.append)
        async def drive() -> None:
            async def request_abort() -> None:
                await asyncio.sleep(AI_SOAK_PRESET.warmup_s + 5)
                runner.stop()
            abort_task = asyncio.create_task(request_abort()) if abort else None
            try:
                await asyncio.wait_for(runner._run(), timeout=workload.max_duration_s)
            finally:
                if abort_task is not None:
                    abort_task.cancel()
        try:
            asyncio.run(drive())
            if len(finished) != 1:
                raise CaseFailure("campaign produced no final evidence record")
            record = finished[0]
            campaign_path = save_campaign(record, str(results_dir))
            measured = [sample for sample in record.samples if sample.complete and sample.stable]
            decode = [sample.tokens_per_s for sample in measured if sample.tokens_per_s is not None]
            prefill = [sample.prompt_tokens_per_s for sample in measured if sample.prompt_tokens_per_s is not None]
            efficiency = [sample.tokens_per_joule for sample in measured if sample.tokens_per_joule is not None]
            power = [sample.mean_power_w for sample in measured if sample.mean_power_w is not None]
            clocks = [sample.mean_gfx_clock_mhz for sample in measured if sample.mean_gfx_clock_mhz is not None]
            junctions = [sample.max_junction_c for sample in measured if sample.max_junction_c is not None]
            headroom = [sample.memory_headroom_mb for sample in measured if sample.memory_headroom_mb is not None]
            baseline = baseline_from_campaign(record, recorded_at=time.time())
            report = None
            if not abort and record.outcome == "completed":
                report = write_report(campaign_path, str(results_dir))
            return {
                "id": record.id, "outcome": record.outcome,
                "restore_confirmed": record.restore.confirmed,
                "restore": record.restore.to_dict(), "campaign_file": campaign_path,
                "campaign_sha256": sha256_file(Path(campaign_path)),
                "proposal": dict(record.proposed_profile) if record.proposed_profile else None,
                "baseline": baseline.to_dict() if baseline is not None else None,
                "report": list(report) if report is not None else None,
                "report_sha256": {path: sha256_file(Path(path)) for path in report} if report else None,
                "analysis": record.to_dict()["analysis"],
                "measured_decode_tps": sum(decode) / len(decode) if decode else None,
                "measured_prefill_tps": sum(prefill) / len(prefill) if prefill else None,
                "measured_tokens_per_joule": sum(efficiency) / len(efficiency) if efficiency else None,
                "max_junction_c": max(junctions) if junctions else None,
                "mean_power_w": sum(power) / len(power) if power else None,
                "mean_gfx_clock_mhz": sum(clocks) / len(clocks) if clocks else None,
                "min_memory_headroom_mb": min(headroom) if headroom else None,
            }
        finally:
            runner.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--workload-spec", type=Path)
    args = parser.parse_args(argv)
    matrix = PhysicalMatrix(args.run_root)
    if args.workload_spec is None:
        result = matrix.prepare(args.artifact)
    else:
        raw_workload = args.workload_spec.read_bytes()
        workload = WorkloadSpec.from_dict(json.loads(raw_workload))
        result = matrix.run_mutation_cases(
            artifact=args.artifact, workload=workload,
            workload_spec_path=args.workload_spec,
            workload_sha256=hashlib.sha256(raw_workload).hexdigest(),
        )
    print(json.dumps(result, sort_keys=True, indent=2, allow_nan=False))
    return 0 if result.get("passed") is True else 3 if result.get("passed") is None else 1


if __name__ == "__main__":
    raise SystemExit(main())

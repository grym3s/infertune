"""Acceptance CLI. Read-only until an approved maintenance command is invoked."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import hmac
import json
import os
import pathlib
import signal
import subprocess
import sys
import tomllib
import uuid
from typing import Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from shared.acceptance import (AcceptanceRun, EvidenceReceipt, GATE_GROUPS,
                               RELEASE_GATES, artifact_hashes, sha256_file, utc_now)


OWNER_UNIT = "r9700-tunerd.service"


@dataclasses.dataclass(frozen=True)
class ChildResult:
    exit_code: int


class MaintenanceWrapper:
    def run(self, owner: object, *, child: Callable[[], int],
            retain_external_stopped_on_success: bool = False) -> ChildResult:
        stopped = False
        success = False
        try:
            stopped = True
            owner.stop()
            owner.prove_stopped()
            code = int(child())
            success = code == 0
            return ChildResult(code)
        finally:
            if stopped and not (success and retain_external_stopped_on_success):
                owner.start()
                owner.health()


def _systemctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(("systemctl", *args), text=True, capture_output=True, check=False)


def _owner_snapshot() -> dict:
    result = _systemctl("show", OWNER_UNIT, "--property=Id,ActiveState,MainPID,FragmentPath", "--no-pager")
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    pid = int(fields.get("MainPID") or 0)
    cmdline = ""
    cgroup = ""
    if pid > 0:
        try:
            cmdline = pathlib.Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode().strip()
            cgroup = pathlib.Path(f"/proc/{pid}/cgroup").read_text()
        except OSError:
            pass
    identified = (result.returncode == 0 and fields.get("Id") == OWNER_UNIT and
                  fields.get("ActiveState") == "active" and pid > 0 and
                  OWNER_UNIT in cgroup and "r9700-tunerd" in cmdline)
    return {
        "unit": OWNER_UNIT, "active_state": fields.get("ActiveState"),
        "main_pid": pid, "command_line": cmdline,
        "fragment_path": fields.get("FragmentPath"), "cgroup": cgroup,
        "identified_reversible_service": identified,
        "stop_command": ["systemctl", "stop", OWNER_UNIT],
        "start_command": ["systemctl", "start", OWNER_UNIT],
        "health_command": ["systemctl", "is-active", OWNER_UNIT],
    }


def _radeontune_gpu_handles(*, proc_root: pathlib.Path = pathlib.Path("/proc"),
                             device_nodes: set[str] | None = None) -> list[int]:
    if device_nodes is None:
        drm = pathlib.Path("/sys/bus/pci/devices/0000:c7:00.0/drm")
        device_nodes = {str(pathlib.Path("/dev/dri") / entry.name)
                        for entry in drm.iterdir()} if drm.is_dir() else set()
    owners = []
    for process in proc_root.iterdir():
        if not process.name.isdecimal():
            continue
        try:
            command = (process / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            if not ("daemon.tunerd" in command or "/opt/radeontune/" in command or
                    "radeontune-cli" in command):
                continue
            for fd in (process / "fd").iterdir():
                if str(fd.resolve()) in device_nodes:
                    owners.append(int(process.name))
                    break
        except (OSError, PermissionError):
            continue
    return sorted(owners)


def _preflight() -> dict:
    owner = _owner_snapshot()
    tunerd = _systemctl("show", "tunerd.service", "--property=ActiveState,MainPID", "--no-pager")
    pci = pathlib.Path("/sys/bus/pci/devices/0000:c7:00.0")
    def pci_read(name: str) -> str | None:
        try:
            return (pci / name).read_text().strip()
        except OSError:
            return None
    driver = pci / "driver"
    radeontune_handles = _radeontune_gpu_handles()
    return {
        "captured_at": utc_now(), "external_owner": owner,
        "radeontune_service": tunerd.stdout.strip(),
        "radeontune_opt_exists": pathlib.Path("/opt/radeontune").exists(),
        "gpu_pci_id": pci.name, "vendor": pci_read("vendor"),
        "device": pci_read("device"),
        "driver": driver.resolve().name if driver.exists() else None,
        "radeontune_gpu_handle_pids": radeontune_handles,
        "passed": bool(owner["identified_reversible_service"] and
                       "ActiveState=active" not in tunerd.stdout and
                       pci_read("vendor") == "0x1002" and
                       pci_read("device") == "0x7551" and
                       driver.exists() and driver.resolve().name == "amdgpu" and
                       not radeontune_handles and
                       not pathlib.Path("/opt/radeontune").exists()),
    }


class SystemdOwner:
    def __init__(self, receipt: dict):
        self.receipt = receipt
        owner = receipt["external_owner"]
        expected = {
            "unit": OWNER_UNIT,
            "stop_command": ["systemctl", "stop", OWNER_UNIT],
            "start_command": ["systemctl", "start", OWNER_UNIT],
            "health_command": ["systemctl", "is-active", OWNER_UNIT],
        }
        if not all(owner.get(k) == v for k, v in expected.items()) or not owner.get("identified_reversible_service"):
            raise ValueError("external owner command identity is not verified")
        current = _owner_snapshot()
        if not current["identified_reversible_service"] or current["unit"] != owner["unit"] or current["main_pid"] != owner["main_pid"]:
            raise ValueError("external owner changed since preflight")

    def stop(self) -> None:
        result = _systemctl("stop", OWNER_UNIT)
        if result.returncode:
            raise RuntimeError(f"external owner stop failed: {result.stderr.strip()}")

    def prove_stopped(self) -> None:
        snapshot = _owner_snapshot()
        if snapshot["active_state"] != "inactive" or snapshot["main_pid"] != 0:
            raise RuntimeError("external owner is not stopped")
        pgrep = subprocess.run(("pgrep", "-af", "^/usr/local/sbin/r9700-tunerd watch$"),
                               text=True, capture_output=True, check=False)
        if pgrep.returncode == 0:
            raise RuntimeError("external owner process still runs")

    def start(self) -> None:
        result = _systemctl("start", OWNER_UNIT)
        if result.returncode:
            raise RuntimeError(f"external owner restore failed: {result.stderr.strip()}")

    def health(self) -> None:
        if not _owner_snapshot()["identified_reversible_service"]:
            raise RuntimeError("external owner did not recover")


def _git_identity() -> tuple[str | None, str | None]:
    root = pathlib.Path(__file__).resolve().parent.parent
    commit = subprocess.run(("git", "rev-parse", "HEAD"), cwd=root,
                            text=True, capture_output=True, check=False)
    try:
        version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    except (OSError, KeyError, ValueError):
        version = None
    return (version, commit.stdout.strip() or None)


def _record(run: AcceptanceRun, *, gate: str, evidence_class: int,
            command: tuple[str, ...], exit_code: int | None, passed: bool | None,
            observations: dict | None = None, artifacts: dict | None = None,
            started_at: str | None = None, supersedes: str | None = None) -> EvidenceReceipt:
    version, commit = _git_identity()
    if gate.startswith("maintenance-") and supersedes is None:
        prior = [entry for entry in run.ledger.records() if entry.gate == gate]
        supersedes = prior[-1].id if prior else None
    return run.ledger.append(EvidenceReceipt.create(
        gate=gate, evidence_class=evidence_class, command=command,
        exit_code=exit_code, passed=passed, observations=observations,
        artifacts=artifacts, started_at=started_at, supersedes=supersedes,
        version=version, commit=commit))


def _validated_approval(path: pathlib.Path, owner_receipt: pathlib.Path,
                        *, ship: bool) -> dict:
    approval = json.loads(path.read_text())
    if approval.get("approved") is not True or not approval.get("operator") or approval.get("owner_receipt_sha256") != sha256_file(owner_receipt):
        raise ValueError("explicit approval for this owner receipt is required")
    if ship and approval.get("ship_to_production") is not True:
        raise ValueError("Ship to production approval is required")
    return approval


def _run_child(command: tuple[str, ...], *, env: dict | None = None) -> int:
    process = subprocess.Popen(command, start_new_session=True, env=env)
    try:
        return process.wait()
    except BaseException:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    begin = sub.add_parser("begin")
    begin.add_argument("--out-root", type=pathlib.Path, default=pathlib.Path("build/acceptance"))
    begin.add_argument("--run-id")
    current = sub.add_parser("current")
    current.add_argument("--out-root", type=pathlib.Path, default=pathlib.Path("build/acceptance"))
    for name in ("end", "preflight", "maintenance", "record-command", "record-observation", "verify-gates"):
        sub.add_parser(name).add_argument("--run-root", type=pathlib.Path, required=True)
    sub.choices["preflight"].add_argument("--out", type=pathlib.Path, required=True)
    maintenance = sub.choices["maintenance"]
    maintenance.add_argument("--owner-receipt", type=pathlib.Path, required=True)
    maintenance.add_argument("--approval-file", type=pathlib.Path, required=True)
    maintenance.add_argument("--retain-external-stopped-on-success", action="store_true")
    maintenance.add_argument("command", nargs=argparse.REMAINDER)
    for name in ("record-command", "record-observation"):
        entry = sub.choices[name]
        entry.add_argument("--gate", choices=RELEASE_GATES, required=True)
        entry.add_argument("--evidence-class", type=int, required=True)
        entry.add_argument("--supersedes")
    command = sub.choices["record-command"]
    command.add_argument("--artifact-root", type=pathlib.Path)
    command.add_argument("command", nargs=argparse.REMAINDER)
    observation = sub.choices["record-observation"]
    observation.add_argument("--json", type=pathlib.Path, required=True)
    verify = sub.choices["verify-gates"]
    verify.add_argument("--through", choices=tuple(GATE_GROUPS))
    verify.add_argument("--all", action="store_true")
    verify.add_argument("--write-summary", type=pathlib.Path)
    args = parser.parse_args(argv)
    try:
        if args.action == "begin":
            print(AcceptanceRun.begin(args.out_root, run_id=args.run_id).root)
            return 0
        if args.action == "current":
            print(AcceptanceRun.current(args.out_root))
            return 0
        run = AcceptanceRun.open(args.run_root)
        if args.action == "end":
            run.end()
            return 0
        if args.action == "preflight":
            snapshot = _preflight()
            args.out.write_text(json.dumps(snapshot, indent=2, sort_keys=True) + "\n")
            _record(run, gate="maintenance-preflight", evidence_class=7,
                    command=("preflight",), exit_code=0, passed=snapshot["passed"],
                    observations=snapshot, artifacts=artifact_hashes(args.out))
            return 0 if snapshot["passed"] else 1
        if args.action == "record-observation":
            data = json.loads(args.json.read_text())
            if not isinstance(data, dict) or "passed" not in data:
                raise ValueError("observation must contain passed: true, false, or null")
            passed = data["passed"]
            if type(passed) not in (bool, type(None)):
                raise ValueError("observation must contain passed: true, false, or null")
            _record(run, gate=args.gate, evidence_class=args.evidence_class,
                    command=("record-observation", str(args.json)), exit_code=None,
                    passed=passed, observations=data,
                    artifacts=artifact_hashes(args.json), supersedes=args.supersedes)
            return 0
        if args.action == "record-command":
            cmd = tuple(args.command[1:] if args.command[:1] == ["--"] else args.command)
            if not cmd:
                raise ValueError("command required")
            started = utc_now()
            result = subprocess.run(cmd, check=False, text=True, capture_output=True)
            transcript_root = run.root / "command-transcripts" / uuid.uuid4().hex
            transcript_root.mkdir(parents=True)
            stdout = transcript_root / "stdout.txt"
            stderr = transcript_root / "stderr.txt"
            stdout.write_text(result.stdout)
            stderr.write_text(result.stderr)
            print(result.stdout, end="")
            print(result.stderr, end="", file=sys.stderr)
            artifacts = artifact_hashes(transcript_root)
            if args.artifact_root:
                artifacts.update(artifact_hashes(args.artifact_root))
            _record(run, gate=args.gate, evidence_class=args.evidence_class,
                    command=cmd, exit_code=result.returncode, passed=result.returncode == 0,
                    observations={"stdout": str(stdout), "stderr": str(stderr)},
                    artifacts=artifacts, started_at=started, supersedes=args.supersedes)
            return result.returncode
        if args.action == "verify-gates":
            gates = GATE_GROUPS[args.through] if args.through else RELEASE_GATES
            result = run.ledger.verify(gates)
            print(result.markdown(), end="")
            if args.write_summary:
                args.write_summary.write_text(result.markdown())
            return 0 if result.passed else 1
        if args.action == "maintenance":
            cmd = tuple(args.command[1:] if args.command[:1] == ["--"] else args.command)
            if not cmd:
                raise ValueError("one child command required")
            owner_receipt = json.loads(args.owner_receipt.read_text())
            if not owner_receipt.get("passed"):
                raise ValueError("owner preflight did not pass")
            receipt_path = str(args.owner_receipt.resolve())
            recorded = [entry for entry in run.ledger.records()
                        if entry.gate == "maintenance-preflight"]
            if not recorded or recorded[-1].artifacts.get(receipt_path) != sha256_file(args.owner_receipt):
                raise ValueError("owner preflight does not match the acceptance ledger")
            ship = args.retain_external_stopped_on_success
            approval = _validated_approval(args.approval_file, args.owner_receipt, ship=ship)
            if ship and (len(cmd) < 2 or
                         pathlib.Path(cmd[0]).resolve() != pathlib.Path(sys.executable).resolve() or
                         pathlib.Path(cmd[1]).resolve() != pathlib.Path(__file__).with_name("final_host_lifecycle.py").resolve()):
                raise ValueError("retain option is reserved for final host lifecycle")
            owner = SystemdOwner(owner_receipt)
            started = utc_now()
            def child() -> int:
                # This file is created only after the owner has been proven stopped.
                key = (run.root / "window-key").read_bytes()
                payload = {"run_root": str(run.root), "owner_unit": OWNER_UNIT,
                           "owner_receipt_sha256": sha256_file(args.owner_receipt),
                           "opened_at": utc_now(), "child_command": list(cmd)}
                signed = {"payload": payload,
                          "signature": hmac.new(key, json.dumps(payload, sort_keys=True,
                          separators=(",", ":")).encode(), hashlib.sha256).hexdigest()}
                receipt_path = run.root / "exclusive-window.json"
                receipt_path.write_text(json.dumps(signed, sort_keys=True) + "\n")
                env = dict(os.environ)
                env["RADEONTUNE_EXCLUSIVE_WINDOW_RECEIPT"] = str(receipt_path)
                return _run_child(cmd, env=env)
            old_handler = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, lambda _signum, _frame: (_ for _ in ()).throw(KeyboardInterrupt("terminated")))
            try:
                try:
                    result = MaintenanceWrapper().run(owner, child=child,
                                                      retain_external_stopped_on_success=ship)
                    code = result.exit_code
                    error = None
                except BaseException as exc:
                    code = 1
                    error = exc
                _record(run, gate="maintenance-window", evidence_class=7,
                        command=cmd, exit_code=code, passed=code == 0 and error is None,
                        observations={"owner_unit": OWNER_UNIT, "approval_operator": approval["operator"],
                                      "external_owner_retained_stopped": ship and code == 0,
                                      "error": str(error) if error else None},
                        artifacts=artifact_hashes(args.owner_receipt), started_at=started)
                if error:
                    raise error
                return code
            finally:
                signal.signal(signal.SIGTERM, old_handler)
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        print(f"acceptance: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

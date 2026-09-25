"""Append-only Linux release evidence and one-run lease.

This module has no device access. A receipt describes evidence; it does not
promote a mock result into installed or physical proof.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import fcntl
import hashlib
import json
import os
import pathlib
import re
import uuid
from typing import Mapping


RELEASE_GATES = (
    "canonical-integration", "icm-cold-walk", "clean-checkout", "ai-end-to-end",
    "telemetry-honesty", "package-lifecycle", "artifacts-provenance",
    "accessibility-scales", "physical-linux", "uninstall",
    "final-install-health", "old-surface-absence",
)
PHYSICAL_REQUIRED_CASES = (
    "ownership", "telemetry-correlation", "mutation-readback",
    "fan-clean", "fan-term", "fan-kill", "fan-crash",
    "runtime-pm", "eviction-headroom", "inference-soak",
    "campaign-abort-restore", "final-stock-restore",
)
GATE_MIN_CLASS = {
    **dict.fromkeys(RELEASE_GATES[:2], 3),
    **dict.fromkeys(RELEASE_GATES[2:5], 5),
    "package-lifecycle": 6, "artifacts-provenance": 5,
    "accessibility-scales": 5, "physical-linux": 7,
    "uninstall": 7, "final-install-health": 7, "old-surface-absence": 7,
}
GATE_GROUPS = {
    "pre-install": RELEASE_GATES[:5] + RELEASE_GATES[6:8],
    "package": RELEASE_GATES[:8],
    "physical-linux": RELEASE_GATES[:9],
}


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def artifact_hashes(path: pathlib.Path) -> dict[str, str]:
    path = path.resolve(strict=True)
    if path.is_file():
        return {str(path): sha256_file(path)}
    if not path.is_dir():
        raise ValueError("artifact must be a file or directory")
    hashes = {}
    for item in sorted(path.rglob("*")):
        if item.is_symlink():
            if not item.resolve(strict=True).is_relative_to(path):
                raise ValueError("artifact symlink escapes release tree")
            hashes[str(item)] = hashlib.sha256(b"link\0" + os.readlink(item).encode()).hexdigest()
        elif item.is_file():
            hashes[str(item)] = sha256_file(item)
    return hashes


def _artifacts_match_current_bytes(artifacts: Mapping[str, str]) -> bool:
    if not artifacts:
        return False
    for name, expected in artifacts.items():
        if not isinstance(name, str) or not pathlib.Path(name).is_absolute() or not isinstance(expected, str):
            return False
        path = pathlib.Path(name)
        try:
            if path.is_symlink():
                actual = hashlib.sha256(b"link\0" + os.readlink(path).encode()).hexdigest()
            elif path.is_file():
                actual = sha256_file(path)
            else:
                return False
        except (OSError, ValueError):
            return False
        if actual != expected:
            return False
    return True


def _candidate_identity(receipt: "EvidenceReceipt") -> tuple[str, str] | None:
    if (not isinstance(receipt.version, str) or
        not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", receipt.version) or
        not isinstance(receipt.commit, str) or
        not re.fullmatch(r"[0-9a-f]{40}", receipt.commit)):
        return None
    return receipt.version, receipt.commit


def _timestamp(value: object) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _trusted_window_receipt(path: pathlib.Path) -> bool:
    """A signed window is trusted only from root-controlled private staging."""
    if (not path.is_absolute() or ".." in path.parts or
        path.parent.name != "maintenance" or
        path.parent.parent.parent != pathlib.Path("/var/lib/radeontune-acceptance") or
        not re.fullmatch(r"[0-9a-f]{32}(?:\.result)?\.json", path.name)):
        return False
    try:
        for part in (path, *path.parents):
            info = part.lstat()
            if info.st_uid != 0 or info.st_mode & 0o022 or part.is_symlink():
                return False
        return path.is_file()
    except OSError:
        return False


@dataclasses.dataclass(frozen=True)
class EvidenceReceipt:
    id: str
    gate: str
    evidence_class: int
    started_at: str
    finished_at: str
    command: tuple[str, ...]
    exit_code: int | None
    passed: bool | None
    observations: Mapping[str, object]
    artifacts: Mapping[str, str]
    previous_hash: str | None = None
    supersedes: str | None = None
    version: str | None = None
    commit: str | None = None

    @classmethod
    def create(cls, *, gate: str, evidence_class: int, command: tuple[str, ...] = (),
               exit_code: int | None = None, passed: bool | None = None,
               observations: Mapping[str, object] | None = None,
               artifacts: Mapping[str, str] | None = None,
               started_at: str | None = None, finished_at: str | None = None,
               supersedes: str | None = None, version: str | None = None,
               commit: str | None = None) -> "EvidenceReceipt":
        now = utc_now()
        return cls(str(uuid.uuid4()), gate, evidence_class, started_at or now,
                   finished_at or now, tuple(command), exit_code, passed,
                   dict(observations or {}), dict(artifacts or {}), None,
                   supersedes, version, commit)


@dataclasses.dataclass(frozen=True)
class GateResult:
    passed: bool
    missing: tuple[str, ...]
    satisfied: tuple[str, ...]

    def markdown(self) -> str:
        rows = ["# RadeonTune Linux acceptance", "", f"Overall: **{'PASS' if self.passed else 'BLOCKED'}**", ""]
        rows.extend(f"- {gate}: {'PASS' if gate in self.satisfied else 'MISSING or FAILED'}"
                    for gate in self.satisfied + self.missing)
        return "\n".join(rows) + "\n"


class AcceptanceLedger:
    def __init__(self, path: pathlib.Path):
        self.path = pathlib.Path(path)

    @staticmethod
    def _read(path: pathlib.Path) -> list[dict]:
        if not path.exists():
            return []
        lines = path.read_bytes().splitlines(keepends=True)
        if any(not line.endswith(b"\n") for line in lines):
            raise ValueError("incomplete acceptance chain")
        records = []
        previous = None
        for line in lines:
            try:
                record = json.loads(line)
                digest = record.pop("hash")
                if record["previous_hash"] != previous or hashlib.sha256(canonical(record)).hexdigest() != digest:
                    raise ValueError("invalid acceptance chain")
                records.append(record)
                previous = digest
            except (json.JSONDecodeError, KeyError, TypeError) as exc:
                raise ValueError("invalid acceptance chain") from exc
        return records

    def verify_chain(self) -> bool:
        try:
            self._read(self.path)
            return True
        except ValueError:
            return False

    def records(self) -> list[EvidenceReceipt]:
        return [EvidenceReceipt(**{**record, "command": tuple(record["command"])})
                for record in self._read(self.path)]

    def append(self, receipt: EvidenceReceipt) -> EvidenceReceipt:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            records = self._read(self.path)
            ids = {record["id"] for record in records}
            if receipt.id in ids:
                raise ValueError("duplicate receipt id")
            if receipt.supersedes and receipt.supersedes not in ids:
                raise ValueError("supersedes unknown receipt")
            latest = next((record for record in reversed(records) if record["gate"] == receipt.gate), None)
            if latest and receipt.supersedes != latest["id"]:
                raise ValueError("rerun must supersede latest receipt")
            if (type(receipt.evidence_class) is not int or receipt.evidence_class < 0 or
                type(receipt.passed) not in (bool, type(None)) or
                type(receipt.exit_code) not in (int, type(None)) or
                not receipt.gate or any(type(part) is not str for part in receipt.command)):
                raise ValueError("invalid evidence receipt")
            if any(not path or not re.fullmatch(r"[0-9a-f]{64}", digest)
                   for path, digest in receipt.artifacts.items()):
                raise ValueError("invalid artifact hash")
            previous = None if not records else hashlib.sha256(canonical(records[-1])).hexdigest()
            linked = dataclasses.replace(receipt, previous_hash=previous)
            data = dataclasses.asdict(linked)
            data["hash"] = hashlib.sha256(canonical(data)).hexdigest()
            os.write(fd, canonical(data) + b"\n")
            os.fsync(fd)
            return linked
        finally:
            os.close(fd)

    def _physical_evidence_matches(self, receipt: EvidenceReceipt,
                                   candidate: tuple[str, str]) -> bool:
        summary_path = self.path.parent.resolve() / "physical-linux.json"
        if receipt.artifacts.get(str(summary_path)) is None:
            return False
        try:
            summary = json.loads(summary_path.read_text())
        except (OSError, ValueError):
            return False
        if (not isinstance(summary, dict) or summary != receipt.observations or
            summary.get("passed") is not True or
            (summary.get("artifact_version"), summary.get("artifact_commit")) != candidate):
            return False
        rows = summary.get("rows")
        if not isinstance(rows, list) or len(rows) != len(PHYSICAL_REQUIRED_CASES):
            return False
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict) or row.get("status") != "pass":
                return False
            name = row.get("name")
            if name not in PHYSICAL_REQUIRED_CASES or name in seen:
                return False
            seen.add(name)
            path = self.path.parent.resolve() / "physical-linux" / f"{name}.json"
            if row.get("artifact") != str(path) or row.get("sha256") is None:
                return False
            try:
                if sha256_file(path) != row["sha256"]:
                    return False
                stored = json.loads(path.read_text())
            except (OSError, ValueError):
                return False
            if stored != {key: value for key, value in row.items()
                          if key not in ("artifact", "sha256")}:
                return False
        return seen == set(PHYSICAL_REQUIRED_CASES)

    def _has_maintenance_link(self, receipt: EvidenceReceipt, records: list[EvidenceReceipt],
                              candidate: tuple[str, str]) -> bool:
        physical = receipt.gate == "physical-linux"
        script = "physical_linux_matrix.py" if physical else "final_host_lifecycle.py"
        gate_index = records.index(receipt)
        event_time = _timestamp(receipt.observations.get("captured_at") if physical
                                else receipt.started_at)
        if event_time is None:
            return False
        for window_index, window in enumerate(records):
            if (window.gate != "maintenance-window" or window.passed is not True or
                window.evidence_class < 7 or window.exit_code != 0 or
                _candidate_identity(window) != candidate or
                not _artifacts_match_current_bytes(window.artifacts) or
                len(window.command) < 2 or pathlib.Path(window.command[1]).name != script):
                continue
            if (physical and window_index >= gate_index) or (not physical and window_index <= gate_index):
                continue
            if (window.observations.get("owner_unit") != "r9700-tunerd.service" or
                not window.observations.get("approval_operator") or
                (not physical and window.observations.get("external_owner_retained_stopped") is not True)):
                continue
            signed_name = window.observations.get("signed_window_path")
            result_name = window.observations.get("signed_result_path")
            if not isinstance(signed_name, str) or not isinstance(result_name, str):
                continue
            signed_path = pathlib.Path(signed_name)
            result_path = pathlib.Path(result_name)
            # The complete artifact map was rehashed above. Keep this check
            # tied to that same map rather than reopening a mutable path here.
            if (not _trusted_window_receipt(signed_path) or
                signed_name not in window.artifacts or
                result_path != signed_path.with_suffix(".result.json") or
                not _trusted_window_receipt(result_path) or
                result_name not in window.artifacts):
                continue
            try:
                signed = json.loads(signed_path.read_text())
                payload = signed["payload"]
                signature = signed["signature"]
                result = json.loads(result_path.read_text())
                result_payload = result["payload"]
                result_signature = result["signature"]
            except (OSError, ValueError, KeyError, TypeError):
                continue
            inputs = payload.get("approved_input_sha256") if isinstance(payload, dict) else None
            if (not isinstance(signature, str) or not re.fullmatch(r"[0-9a-f]{64}", signature) or
                not isinstance(inputs, dict) or not inputs or
                any(not isinstance(path, str) or not pathlib.Path(path).is_absolute() or
                    not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                    for path, digest in inputs.items()) or
                payload.get("run_root") != str(self.path.parent.resolve()) or
                payload.get("owner_unit") != "r9700-tunerd.service" or
                payload.get("child_command") != list(window.command) or
                payload.get("ship_to_production_approved") is not (not physical) or
                payload.get("retain_external_stopped_on_success") is not (not physical)):
                continue
            if (not isinstance(result_payload, dict) or
                not isinstance(result_signature, str) or
                not re.fullmatch(r"[0-9a-f]{64}", result_signature) or
                result_payload.get("window_receipt_sha256") != window.artifacts[signed_name] or
                result_payload.get("passed") is not True or
                type(result_payload.get("child_exit_code")) is not int or
                result_payload["child_exit_code"] != 0 or
                result_payload.get("owner_disposition") !=
                    ("restored_healthy" if physical else "retained_stopped")):
                continue
            started, finished = _timestamp(window.started_at), _timestamp(window.finished_at)
            recorded = _timestamp(receipt.started_at)
            opened = _timestamp(payload.get("opened_at"))
            result_finished = _timestamp(result_payload.get("finished_at"))
            if (started is None or finished is None or recorded is None or
                opened is None or result_finished is None or
                not started <= opened <= result_finished <= finished or
                not started <= event_time <= finished or
                (physical and recorded < finished)):
                continue
            for preflight in records[:window_index]:
                if (preflight.gate == "maintenance-preflight" and preflight.passed is True and
                    preflight.evidence_class >= 7 and preflight.exit_code == 0 and
                    _candidate_identity(preflight) == candidate and
                    _artifacts_match_current_bytes(preflight.artifacts) and
                    any(window.artifacts.get(path) == digest == payload.get("owner_receipt_sha256")
                        for path, digest in preflight.artifacts.items())):
                    return True
        return False

    def verify(self, gates: tuple[str, ...] = RELEASE_GATES) -> GateResult:
        records = self.records()
        latest = {record.gate: record for record in records}
        candidate_ids = {
            _candidate_identity(receipt) for gate, receipt in latest.items()
            if (gate in RELEASE_GATES or gate.startswith("host-")) and receipt.passed is True
        }
        candidate = next(iter(candidate_ids)) if len(candidate_ids) == 1 else None
        if candidate is None:
            candidate_ids = set()

        def accepted(gate: str) -> bool:
            receipt = latest.get(gate)
            if receipt is None or receipt.passed is not True:
                return False
            minimum = 7 if gate.startswith("host-") else GATE_MIN_CLASS.get(gate, 0)
            if receipt.evidence_class < minimum or not _artifacts_match_current_bytes(receipt.artifacts):
                return False
            if gate in RELEASE_GATES or gate.startswith("host-"):
                if not candidate_ids or _candidate_identity(receipt) != candidate:
                    return False
            if gate == "physical-linux":
                return (self._physical_evidence_matches(receipt, candidate) and
                        self._has_maintenance_link(receipt, records, candidate))
            if gate in ("uninstall", "final-install-health", "old-surface-absence") or gate.startswith("host-"):
                return self._has_maintenance_link(receipt, records, candidate)
            return True

        satisfied = tuple(gate for gate in gates if accepted(gate))
        missing = tuple(gate for gate in gates if gate not in satisfied)
        return GateResult(not missing, missing, satisfied)


class AcceptanceRunActive(RuntimeError):
    pass


class AcceptanceRun:
    def __init__(self, root: pathlib.Path):
        self.root = pathlib.Path(root).resolve()
        self.ledger = AcceptanceLedger(self.root / "acceptance.jsonl")

    @classmethod
    def begin(cls, out_root: pathlib.Path, *, run_id: str | None = None) -> "AcceptanceRun":
        out_root = pathlib.Path(out_root).resolve()
        out_root.mkdir(parents=True, exist_ok=True)
        run_id = run_id or dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", run_id) or run_id in (".", ".."):
            raise ValueError("invalid run id")
        root = out_root / run_id
        active = out_root / ".active-lease.json"
        try:
            fd = os.open(active, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise AcceptanceRunActive("an acceptance run is already active") from exc
        try:
            root.mkdir(mode=0o700)
            lease = {"root": str(root), "run_id": run_id, "created_at": utc_now()}
            (root / "lease.json").write_bytes(canonical(lease) + b"\n")
            os.write(fd, canonical(lease) + b"\n")
            os.fsync(fd)
            return cls(root)
        except Exception:
            active.unlink(missing_ok=True)
            raise
        finally:
            os.close(fd)

    @classmethod
    def current(cls, out_root: pathlib.Path) -> pathlib.Path:
        out_root = pathlib.Path(out_root).resolve()
        active = out_root / ".active-lease.json"
        if not active.is_file():
            raise ValueError("no active acceptance run")
        try:
            lease = json.loads(active.read_text())
            root = pathlib.Path(lease["root"]).resolve(strict=True)
            if root.parent != out_root or json.loads((root / "lease.json").read_text()) != lease:
                raise ValueError("invalid run lease")
        except (json.JSONDecodeError, KeyError, OSError) as exc:
            raise ValueError("invalid run lease") from exc
        return root

    @classmethod
    def open(cls, root: pathlib.Path) -> "AcceptanceRun":
        root = pathlib.Path(root).resolve(strict=True)
        if cls.current(root.parent) != root:
            raise ValueError("run lease does not match")
        return cls(root)

    def end(self) -> None:
        if self.current(self.root.parent) != self.root:
            raise ValueError("run lease does not match")
        if not self.ledger.verify_chain():
            raise ValueError("invalid acceptance chain")
        (self.root.parent / ".active-lease.json").unlink()

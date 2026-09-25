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

    def verify(self, gates: tuple[str, ...] = RELEASE_GATES) -> GateResult:
        records = self.records()
        latest = {record.gate: record for record in records}
        satisfied = tuple(gate for gate in gates if gate in latest and
                          latest[gate].passed is True and
                          latest[gate].evidence_class >= GATE_MIN_CLASS.get(gate, 0) and
                          bool(latest[gate].artifacts))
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
            (root / "window-key").write_bytes(os.urandom(32))
            (root / "window-key").chmod(0o600)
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

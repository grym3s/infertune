"""One-shot legacy runtime-PM ownership transfer (installer/daemon boundary)."""
from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
import uuid
from .state import DaemonState

VERSION = 1
FILENAME = "legacy-pm-handover.json"
_PCI = re.compile(r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]$")


def path(state_dir: str) -> str:
    return os.path.join(state_dir, FILENAME)


def _write(state_dir: str, payload: dict) -> None:
    os.makedirs(state_dir, mode=0o750, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".handover-", dir=state_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, sort_keys=True)
            f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path(state_dir))
    finally:
        if os.path.exists(tmp): os.unlink(tmp)


def create(state_dir: str, gpus: list[str]) -> None:
    normalized = sorted({gpu.lower() for gpu in gpus})
    if not normalized or any(not _PCI.fullmatch(gpu) for gpu in normalized):
        raise ValueError("handover GPUs must be exact PCI IDs")
    state = DaemonState(state_dir); state.create_handover(str(uuid.uuid4()), normalized)


def load(state_dir: str) -> dict[str, str]:
    try:
        with open(path(state_dir), encoding="utf-8") as f: raw = json.load(f)
    except FileNotFoundError: return {}
    except (OSError, json.JSONDecodeError) as exc: raise ValueError(f"invalid handover record: {exc}")
    holds = raw.get("holds") if isinstance(raw, dict) and raw.get("version") == VERSION else None
    if not isinstance(holds, dict) or not holds or any(not _PCI.fullmatch(k) or v != "auto" for k, v in holds.items()):
        raise ValueError("invalid or unsupported handover record")
    return {k.lower(): v for k, v in holds.items()}


def consume(state_dir: str, gpu: str) -> str | None:
    holds = load(state_dir); gpu = gpu.lower()
    restore = holds.pop(gpu, None)
    if restore is None: return None
    if holds: _write(state_dir, {"version": VERSION, "holds": holds})
    else:
        try: os.unlink(path(state_dir))
        except FileNotFoundError: pass
    return restore


def revoke(state_dir: str) -> None:
    state = DaemonState(state_dir)
    if state._handover: state.revoke_handover(state._handover["id"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("action", choices=("create", "revoke")); parser.add_argument("--state-dir", required=True); parser.add_argument("--gpu", action="append", default=[])
    args = parser.parse_args(argv)
    if args.action == "create": create(args.state_dir, args.gpu)
    else: revoke(args.state_dir)
    return 0

if __name__ == "__main__": raise SystemExit(main())

"""Read-only R9700 matrix preparation and fail-closed ownership boundary.

The physical case actions belong to Plan 8 Task 5. This Task 1 runner records
what can be inspected without a maintenance window and cannot claim a pass.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import json
import os
import pathlib
import subprocess
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from shared.acceptance import AcceptanceRun, artifact_hashes, canonical, utc_now


class UnsafeOwnership(RuntimeError):
    pass


class PhysicalMatrix:
    def __init__(self, run_root: pathlib.Path):
        self.run_root = pathlib.Path(run_root).resolve()

    def _exclusive_window(self) -> dict:
        receipt_name = os.environ.get("RADEONTUNE_EXCLUSIVE_WINDOW_RECEIPT")
        if not receipt_name:
            raise UnsafeOwnership("signed exclusive-window receipt is required")
        path = pathlib.Path(receipt_name).resolve(strict=True)
        if path != self.run_root / "exclusive-window.json":
            raise UnsafeOwnership("exclusive-window receipt belongs to another run")
        signed = json.loads(path.read_text())
        payload = signed["payload"]
        key = (self.run_root / "window-key").read_bytes()
        expected = hmac.new(key, canonical(payload), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signed["signature"]):
            raise UnsafeOwnership("exclusive-window signature is invalid")
        if payload["run_root"] != str(self.run_root) or payload["owner_unit"] != "r9700-tunerd.service":
            raise UnsafeOwnership("exclusive-window identity mismatch")
        opened = dt.datetime.fromisoformat(payload["opened_at"])
        if dt.datetime.now(dt.timezone.utc) - opened > dt.timedelta(minutes=15):
            raise UnsafeOwnership("exclusive-window receipt expired")
        state = subprocess.run(("systemctl", "is-active", "r9700-tunerd.service"),
                               text=True, capture_output=True, check=False)
        if state.stdout.strip() != "inactive":
            raise UnsafeOwnership("external owner is active or unknown")
        return payload

    def run_mutation_cases(self) -> None:
        self._exclusive_window()
        raise NotImplementedError("physical mutation cases require Plan 8 Task 5 implementation")

    def prepare(self, artifact: pathlib.Path) -> dict:
        pci = pathlib.Path("/sys/bus/pci/devices/0000:c7:00.0")
        def read(name: str) -> str | None:
            try:
                return (pci / name).read_text().strip()
            except OSError:
                return None
        state = subprocess.run(("systemctl", "is-active", "r9700-tunerd.service"),
                               text=True, capture_output=True, check=False)
        return {
            "passed": None, "reason": "physical matrix has not run",
            "captured_at": utc_now(), "evidence_class": 7,
            "pci_id": pci.name, "vendor": read("vendor"), "device": read("device"),
            "driver": str((pci / "driver").resolve()) if (pci / "driver").exists() else None,
            "external_owner_state": state.stdout.strip() or "unknown",
            "artifact_hashes": artifact_hashes(artifact),
            "pending_cases": ["ownership", "telemetry-correlation", "mutation-readback",
                              "fan-clean", "fan-term", "fan-kill", "fan-crash",
                              "runtime-pm", "eviction-headroom", "inference-soak",
                              "campaign-abort-restore"],
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-root", type=pathlib.Path, required=True)
    parser.add_argument("--artifact", type=pathlib.Path, required=True)
    args = parser.parse_args(argv)
    try:
        run = AcceptanceRun.open(args.run_root)
        result = PhysicalMatrix(run.root).prepare(args.artifact)
        output = run.root / "physical-linux.json"
        output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
        print(output)
        return 3  # pending, never a successful physical gate
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"physical matrix: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

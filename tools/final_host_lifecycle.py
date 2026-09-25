"""Hash-locked host transition recorder for Plan 8 final lifecycle.

Task 1 supplies the boundary and read-only preparation. Plan 8 Task 6 must
define and approve each actual install/uninstall action before calling it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import sys
from typing import Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from shared.acceptance import AcceptanceRun, EvidenceReceipt, artifact_hashes, canonical, utc_now


class LifecycleRunner:
    def __init__(self, run_root: pathlib.Path, artifact: pathlib.Path):
        self.run_root = pathlib.Path(run_root).resolve()
        self.artifact = pathlib.Path(artifact).resolve()
        self.lock_path = self.run_root / "verified-artifact.json"

    def _manifest(self) -> dict:
        files = artifact_hashes(self.artifact)
        return {"artifact": str(self.artifact), "files": files,
                "tree_sha256": hashlib.sha256(canonical(files)).hexdigest()}

    def lock_artifact(self, *, expected_tree_sha256: str) -> dict:
        manifest = self._manifest()
        if manifest["tree_sha256"] != expected_tree_sha256:
            raise ValueError("artifact hash does not match verified release")
        if self.lock_path.exists():
            raise ValueError("artifact lock already exists")
        self.lock_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        return manifest

    def verify_artifact(self) -> dict:
        if not self.lock_path.is_file():
            raise ValueError("verified artifact lock is missing")
        locked = json.loads(self.lock_path.read_text())
        current = self._manifest()
        if current != locked:
            raise ValueError("artifact hash changed before host transition")
        return current

    def transition(self, name: str, action: Callable[[], int], *, observations: dict | None = None) -> int:
        if name not in ("install", "uninstall-keep-data", "uninstall", "reinstall"):
            raise ValueError("unknown host transition")
        manifest = self.verify_artifact()
        run = AcceptanceRun.open(self.run_root)
        started = utc_now()
        prior = [entry for entry in run.ledger.records() if entry.gate == f"host-{name}"]
        try:
            code = int(action())
        except BaseException:
            code = 1
            raise
        finally:
            run.ledger.append(EvidenceReceipt.create(
                gate=f"host-{name}", evidence_class=7, started_at=started,
                command=("final-host-lifecycle", name), exit_code=code,
                passed=code == 0, observations=dict(observations or {}),
                artifacts=manifest["files"],
                supersedes=prior[-1].id if prior else None))
        return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-root", type=pathlib.Path, required=True)
    parser.add_argument("--artifact", type=pathlib.Path, required=True)
    args = parser.parse_args(argv)
    try:
        run = AcceptanceRun.open(args.run_root)
        runner = LifecycleRunner(run.root, args.artifact)
        manifest = runner._manifest()
        output = run.root / "final-install-preparation.json"
        output.write_text(json.dumps({"passed": None, "reason": "host lifecycle not run",
                                      "artifact": manifest}, indent=2, sort_keys=True) + "\n")
        print(output)
        return 3  # no host transition has been exercised
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"final host lifecycle: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

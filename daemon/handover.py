"""State-owned legacy runtime-PM ownership transfer CLI.

The transaction and every claimed hold live together in ``state.json``.  This
module intentionally owns no second manifest: the installer creates/revokes
that one atomic state transaction, and the watchdog claims its exact devices.
"""
from __future__ import annotations

import argparse
import uuid
from .state import DaemonState


def create(state_dir: str, gpus: list[str]) -> None:
    DaemonState(state_dir).create_handover(str(uuid.uuid4()), gpus)


def revoke(state_dir: str) -> None:
    DaemonState(state_dir).revoke_current_handover()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("action", choices=("create", "revoke")); parser.add_argument("--state-dir", required=True); parser.add_argument("--gpu", action="append", default=[])
    args = parser.parse_args(argv)
    if args.action == "create": create(args.state_dir, args.gpu)
    else: revoke(args.state_dir)
    return 0

if __name__ == "__main__": raise SystemExit(main())

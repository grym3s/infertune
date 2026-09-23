"""State-owned legacy runtime-PM ownership transfer CLI.

The transaction and every claimed hold live together in ``state.json``.  This
module intentionally owns no second manifest: the installer creates/revokes
that one atomic state transaction, and the watchdog claims its exact devices.
"""
from __future__ import annotations

import argparse
import uuid
from .state import DaemonState


def create(state_dir: str, gpus: list[str]) -> str:
    transaction = str(uuid.uuid4())
    DaemonState(state_dir).create_handover(transaction, gpus)
    return transaction


def revoke(state_dir: str, transaction: str) -> None:
    DaemonState(state_dir).revoke_handover(transaction)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(); parser.add_argument("action", choices=("create", "revoke")); parser.add_argument("--state-dir", required=True); parser.add_argument("--gpu", action="append", default=[]); parser.add_argument("--transaction")
    args = parser.parse_args(argv)
    if args.action == "create": print(create(args.state_dir, args.gpu))
    elif not args.transaction: parser.error("revoke requires --transaction")
    else: revoke(args.state_dir, args.transaction)
    return 0

if __name__ == "__main__": raise SystemExit(main())

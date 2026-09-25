"""Guard-readiness probe for a running tunerd (docs/SAFETY.md S7/S8).

`packaging/install-linux.sh` retires a legacy sibling daemon (`r9700-tunerd`)
while preserving the discrete GPU's runtime-PM hold. The one thing that makes
that safe is that the replacement daemon has established its own eviction
guard before the old one releases its hold, and "the unit is active" is not
enough to know that: a daemon can be up and serving while its guard has not
looked at the card yet. This module is the check the installer waits for. It
asks the daemon for its status and exits 0 only when the guard reports it
finished a synchronous initial evaluation (`eviction_guard.ready`, with every
GPU's own `evaluated` flag set).

Exit codes:
    0  the daemon answered and the guard-readiness contract holds
    1  the daemon answered but the contract does not hold (not ready)
    2  the daemon could not be reached or did not answer (fail closed)

Usage:
    python -m daemon.readiness [--socket PATH] [--mock] [--timeout SECONDS] [--json]

The probe never raises and never writes anything: it opens one connection,
asks once, and reports. It deliberately does not import the Qt client, so it
runs with only the daemon side of the tree installed.

POSIX endpoints (UNIX sockets) only: it exists for the Linux installer.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from shared.protocol import (
    METHOD_DAEMON_STATUS,
    decode,
    encode,
    make_request,
    resolve_endpoint,
)
from shared.version import __version__

EXIT_READY = 0
EXIT_NOT_READY = 1
EXIT_UNREACHABLE = 2

#: Reported to the daemon's `hello`-less status call; the probe is not a
#: tuning client, so it keeps its own name and never claims the client's.
PROBE_NAME = "tunerd-readiness-probe"
PROBE_VERSION = __version__

#: Default per-step timeout, in seconds.
DEFAULT_TIMEOUT_S = 5.0


def evaluate_status(status: object, required_gpus: tuple[str, ...] = ()) -> tuple[bool, str]:
    """Decide whether a `daemon_status` answer satisfies the readiness
    contract, and describe the answer either way.

    Fails closed on everything it cannot positively verify: a missing
    `eviction_guard` block (an older daemon), `ready` that is not exactly
    True, or any GPU the guard has not evaluated.
    """
    if not isinstance(status, dict):
        return False, "the daemon's status answer was not an object"
    guard = status.get("eviction_guard")
    if not isinstance(guard, dict):
        return False, (
            "the daemon did not report an eviction_guard block; it predates the "
            "guard-readiness contract, so its readiness cannot be verified"
        )
    if guard.get("ready") is not True:
        reason = guard.get("ready_reason") or "the daemon reported no reason"
        return False, f"the eviction guard is not ready: {reason}"
    gpus = guard.get("gpus")
    if required_gpus:
        if not isinstance(gpus, dict):
            return False, "the daemon did not report required GPUs"
        for gpu in required_gpus:
            info = gpus.get(gpu)
            if not isinstance(info, dict) or info.get("evaluated") is not True or info.get("holding") is not True:
                return False, f"required handover GPU is not evaluated and held: {gpu}"
    if isinstance(gpus, dict) and gpus:
        unevaluated = sorted(
            gpu for gpu, info in gpus.items() if not (isinstance(info, dict) and info.get("evaluated") is True)
        )
        if unevaluated:
            return False, "the eviction guard has not evaluated: " + ", ".join(unevaluated)
        holding = [gpu for gpu, info in gpus.items() if isinstance(info, dict) and info.get("holding") is True]
        detail = f"eviction guard ready; {len(gpus)} GPU(s) evaluated"
        if holding:
            detail += f"; holding {', '.join(sorted(holding))}"
        return True, detail
    return True, "eviction guard ready; the daemon reports no GPUs, so there was nothing to evaluate"


async def _connect(socket_path: str):
    if sys.platform == "win32":
        # The Windows endpoint is a named pipe and asyncio's Proactor loop has
        # no public pipe client here; the probe exists for the Linux
        # installer, so on Windows it fails closed rather than guessing.
        raise OSError("the readiness probe supports UNIX socket endpoints only")
    return await asyncio.open_unix_connection(path=socket_path)


async def probe(socket_path: str, *, timeout: float = DEFAULT_TIMEOUT_S, required_gpus: tuple[str, ...] = ()) -> tuple[int, str]:
    """Ask the daemon at `socket_path` for its status and evaluate it."""
    try:
        reader, writer = await asyncio.wait_for(_connect(socket_path), timeout=timeout)
    except Exception as exc:
        return EXIT_UNREACHABLE, f"cannot reach tunerd at {socket_path!r}: {exc}"
    try:
        writer.write(encode(make_request(METHOD_DAEMON_STATUS, None, 1)))
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=timeout)
        if not line:
            return EXIT_UNREACHABLE, f"tunerd at {socket_path!r} closed the connection without answering"
        response = decode(line)
    except Exception as exc:
        return EXIT_UNREACHABLE, f"tunerd at {socket_path!r} did not answer the status request: {exc}"
    finally:
        try:
            writer.close()
        except Exception:
            pass

    if "error" in response:
        return EXIT_NOT_READY, f"tunerd refused the status request: {response['error']}"
    ready, detail = evaluate_status(response.get("result"), required_gpus)
    return (EXIT_READY if ready else EXIT_NOT_READY), detail


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m daemon.readiness",
        description=(
            "exit 0 when a running tunerd reports its eviction guard has finished its initial "
            "evaluation, 1 when it answered but is not ready, 2 when it could not be reached"
        ),
    )
    parser.add_argument("--socket", default=None, help="IPC endpoint path override")
    parser.add_argument("--mock", action="store_true", help="probe the dev/--mock tunerd endpoint")
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"per-step timeout in seconds (default {DEFAULT_TIMEOUT_S})",
    )
    parser.add_argument("--json", action="store_true", help="print the guard block as JSON")
    parser.add_argument("--require-gpu", action="append", default=[], help="require this exact GPU to be evaluated and held")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    socket_path = args.socket or resolve_endpoint(args.mock)
    try:
        code, detail = asyncio.run(probe(socket_path, timeout=args.timeout, required_gpus=tuple(args.require_gpu)))
    except KeyboardInterrupt:
        return EXIT_UNREACHABLE
    if args.json:
        print(json.dumps({"ready": code == EXIT_READY, "socket": socket_path, "detail": detail}, sort_keys=True))
    else:
        print(f"{PROBE_NAME} {PROBE_VERSION}: {detail}")
    return code


if __name__ == "__main__":
    sys.exit(main())

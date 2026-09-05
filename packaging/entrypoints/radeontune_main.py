"""PyInstaller entry point for the `radeontune` GUI executable.

`client/app.py` uses package-relative imports (`from .ipc_client import
...`), so it can't be run directly as a PyInstaller script (which executes
it as `__main__` outside any package). This thin wrapper imports the real
package entry point and calls it instead.

It also gives the frozen bundle the same "start a daemon if none is
answering" behaviour that `run.py` gives the from-source launch
(docs/ARCHITECTURE.md "Runtime flow" step 1): a frozen `dist/radeontune/
radeontune` has no `daemon` package bundled into it (radeontune.spec only
lists `client.*` hiddenimports for that Analysis -- `daemon.*` is a
separate `dist/tunerd/tunerd` bundle), so unlike the source path it never
answered a `hello` probe on its own; it just showed the disconnected
banner. `client.app.launch_tunerd` already knows how to find and exec the
sibling frozen `tunerd` binary (see `client.app._frozen_tunerd_path`), so
this wrapper calls it before entering the GUI event loop, exactly as
`run.py`'s `spawn_daemon` does for the source path. The probe itself is
inlined (rather than importing top-level `run.py`) since `run.py` is not
part of the `client`/`shared` package tree this executable's Analysis
bundles.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time

from shared.protocol import resolve_endpoint

#: How long to wait for a freshly-spawned frozen tunerd to start answering
#: `hello` before giving up and starting the GUI anyway (it will show the
#: disconnected banner and keep retrying via IpcBridge's reconnect loop).
#: Matches run.py's DAEMON_START_TIMEOUT_S.
_DAEMON_START_TIMEOUT_S = 8.0
_HELLO_PROBE_TIMEOUT_S = 1.0


async def _probe_hello(endpoint: str) -> bool:
    from client.ipc_client import AsyncIpcClient

    client = AsyncIpcClient(endpoint, request_timeout=_HELLO_PROBE_TIMEOUT_S)
    try:
        await client.connect(timeout=_HELLO_PROBE_TIMEOUT_S)
        return True
    except Exception:
        return False
    finally:
        await client.close()


def _probe_daemon(endpoint: str) -> bool:
    return asyncio.run(_probe_hello(endpoint))


def _probe_and_maybe_launch(argv: list[str]) -> None:
    """Best-effort: if no daemon is answering at the resolved endpoint,
    spawn one via `client.app.launch_tunerd` (mock or privileged/mock
    fallback, same policy as the manual banner button) and wait briefly
    for it to come up. Never raises; a failure here just means the GUI
    starts showing the disconnected banner, same as before this wrapper
    existed.
    """
    try:
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--mock", action="store_true")
        parser.add_argument("--socket", default=None)
        args, _ = parser.parse_known_args(argv)

        endpoint = args.socket or resolve_endpoint(args.mock)
        if _probe_daemon(endpoint):
            return

        from client.app import launch_tunerd

        launch_tunerd(mock=args.mock)
        deadline = time.monotonic() + _DAEMON_START_TIMEOUT_S
        while time.monotonic() < deadline:
            if _probe_daemon(endpoint):
                return
            time.sleep(0.3)
    except Exception:
        # Best-effort only -- the GUI's own reconnect loop and banner
        # handle a still-absent daemon; never block startup on this.
        pass


if __name__ == "__main__":
    _probe_and_maybe_launch(sys.argv[1:])
    from client.app import main

    sys.exit(main())

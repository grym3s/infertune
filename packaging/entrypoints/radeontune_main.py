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
import errno
import sys
import time

from shared.protocol import resolve_endpoint

#: How long to wait for a freshly-spawned frozen tunerd to start answering
#: `hello` before giving up and starting the GUI anyway (it will show the
#: disconnected banner and keep retrying via IpcBridge's reconnect loop).
#: Matches run.py's DAEMON_START_TIMEOUT_S.
_DAEMON_START_TIMEOUT_S = 8.0
_HELLO_PROBE_TIMEOUT_S = 1.0
_CONNECTED = "connected"
_PERMISSION_DENIED = "permission_denied"
_NOT_RUNNING = "not_running"


async def _probe_hello(endpoint: str) -> str:
    from client.ipc_client import AsyncIpcClient

    client = AsyncIpcClient(endpoint, request_timeout=_HELLO_PROBE_TIMEOUT_S)
    try:
        await client.connect(timeout=_HELLO_PROBE_TIMEOUT_S)
        return _CONNECTED
    except PermissionError:
        return _PERMISSION_DENIED
    except OSError as exc:
        if exc.errno == errno.EACCES or "permission denied" in str(exc).lower() or "errno 13" in str(exc).lower():
            return _PERMISSION_DENIED
        return _NOT_RUNNING
    except Exception:
        return _NOT_RUNNING
    finally:
        await client.close()


def _probe_daemon(endpoint: str) -> str:
    return asyncio.run(_probe_hello(endpoint))


def _probe_and_maybe_launch(argv: list[str]) -> None:
    """Best-effort: if no daemon is answering at the resolved endpoint,
    spawn one via `client.app.launch_tunerd` (mock or privileged/mock
    fallback, same policy as the manual banner button) and wait briefly
    for it to come up. An inaccessible socket is a running daemon whose
    session access needs fixing, so it must never trigger another launch.
    Never raises; the GUI's reconnect loop shows the access or disconnected
    banner for any probe failure.
    """
    try:
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--mock", action="store_true")
        parser.add_argument("--selftest", action="store_true")
        parser.add_argument("--socket", default=None)
        args, _ = parser.parse_known_args(argv)

        if args.selftest:
            # The GUI owns the private mock child and its cleanup for this
            # bounded release check. Do not probe or start the regular daemon.
            return

        endpoint = args.socket or resolve_endpoint(args.mock)
        status = _probe_daemon(endpoint)
        if status == _CONNECTED:
            return
        if status == _PERMISSION_DENIED:
            print(
                "radeontune: tunerd socket access denied; log out and back in after joining "
                f"the tunerd group (or run: newgrp tunerd), then reconnect. Endpoint: {endpoint}",
                file=sys.stderr,
            )
            return

        from client.app import launch_tunerd

        launch_tunerd(mock=args.mock)
        deadline = time.monotonic() + _DAEMON_START_TIMEOUT_S
        while time.monotonic() < deadline:
            if _probe_daemon(endpoint) != _NOT_RUNNING:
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

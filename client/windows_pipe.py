"""Bounded Windows named-pipe connector; never falls back to TCP."""

from __future__ import annotations

import asyncio
import time

from daemon.windows_pipe import LOCAL_PIPE_PREFIX, PIPE_CLIENT_ACCESS, PIPE_USER_GROUP, _PipeHandle, _load_api
from shared.jsonline_transport import JsonLineStreamReader, JsonLineStreamWriter, WindowsPipeUnavailable

_RETRY_ERRORS = {2, 121, 231}  # missing pipe, timeout, all instances busy


async def open_windows_pipe(
    path: str,
    *,
    timeout: float = 5.0,
    _api=None,
) -> tuple[JsonLineStreamReader, JsonLineStreamWriter]:
    """Open one local pipe within ``timeout`` seconds or raise repair guidance."""
    if not path.startswith(LOCAL_PIPE_PREFIX):
        raise WindowsPipeUnavailable("RadeonTune IPC requires a local Windows named-pipe path")
    api = _api or _load_api()
    _, _, win32con, win32file, win32pipe, _ = api
    deadline = time.monotonic() + max(timeout, 0.0)
    last_error: Exception | None = None
    while True:
        try:
            handle = await asyncio.to_thread(
                win32file.CreateFile, path, PIPE_CLIENT_ACCESS, 0, None, win32con.OPEN_EXISTING, 0, None
            )
            pipe = _PipeHandle(api, handle)
            return JsonLineStreamReader(pipe.read), JsonLineStreamWriter(pipe.write, pipe.close)
        except Exception as exc:
            last_error = exc
            code = getattr(exc, "winerror", None)
            if code not in _RETRY_ERRORS:
                raise WindowsPipeUnavailable(
                    f"Cannot access RadeonTune named pipe {path!r}; check service health and '{PIPE_USER_GROUP}' membership"
                ) from exc
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                await asyncio.to_thread(win32pipe.WaitNamedPipe, path, min(int(remaining * 1000), 250))
            except Exception:
                await asyncio.sleep(min(0.05, remaining))
    raise WindowsPipeUnavailable(f"RadeonTune named pipe {path!r} did not become available within {timeout:g}s") from last_error

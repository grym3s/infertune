"""Bounded newline framing for byte-stream IPC transports."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable

from shared.protocol import FramingError, MAX_MESSAGE_BYTES


class WindowsPipeUnavailable(ConnectionError):
    """Named-pipe support or access is unavailable; no TCP fallback exists."""


class JsonLineReader:
    """Collect complete lines while bounding even an unterminated frame."""

    def __init__(self, max_bytes: int = MAX_MESSAGE_BYTES) -> None:
        self.max_bytes = max_bytes
        self._pending = bytearray()

    def feed(self, data: bytes) -> list[bytes]:
        lines: list[bytes] = []
        for part in data.split(b"\n")[:-1]:
            if len(self._pending) + len(part) + 1 > self.max_bytes:
                raise FramingError(f"incoming line exceeds {self.max_bytes} bytes")
            self._pending.extend(part)
            self._pending.append(10)
            lines.append(bytes(self._pending))
            self._pending.clear()
        tail = data.rsplit(b"\n", 1)[-1]
        if len(self._pending) + len(tail) >= self.max_bytes:
            raise FramingError(f"incoming line exceeds {self.max_bytes} bytes")
        self._pending.extend(tail)
        return lines

    def finish(self) -> bytes:
        """Return a final partial line at EOF, like asyncio.StreamReader."""
        line = bytes(self._pending)
        self._pending.clear()
        return line


class JsonLineWriter:
    """Validate one complete outbound frame before handing it to a pipe."""

    def __init__(self, max_bytes: int = MAX_MESSAGE_BYTES) -> None:
        self.max_bytes = max_bytes

    def frame(self, data: bytes) -> bytes:
        if not data.endswith(b"\n") or data.count(b"\n") != 1:
            raise FramingError("outbound message must be one newline-terminated frame")
        if len(data) > self.max_bytes:
            raise FramingError(f"outbound line exceeds {self.max_bytes} bytes")
        return data


class JsonLineStreamReader:
    """Async readline adapter around a blocking byte-stream read callback."""

    def __init__(self, read_chunk: Callable[[], bytes]) -> None:
        self._read_chunk = read_chunk
        self._framer = JsonLineReader()
        self._ready: deque[bytes] = deque()
        self._eof = False

    async def readline(self) -> bytes:
        while not self._ready:
            if self._eof:
                return b""
            chunk = await asyncio.to_thread(self._read_chunk)
            if not chunk:
                self._eof = True
                last = self._framer.finish()
                if last:
                    return last
                return b""
            self._ready.extend(self._framer.feed(chunk))
        return self._ready.popleft()


class JsonLineStreamWriter:
    """Async drain adapter with the StreamWriter methods used by IPC."""

    def __init__(self, write_chunk: Callable[[bytes], None], close_handle: Callable[[], None]) -> None:
        self._write_chunk = write_chunk
        self._close_handle = close_handle
        self._framer = JsonLineWriter()
        self._pending: deque[bytes] = deque()
        self._closing = False
        self._write_lock = asyncio.Lock()

    def write(self, data: bytes) -> None:
        if self._closing:
            raise ConnectionResetError("pipe is closed")
        self._pending.append(self._framer.frame(data))

    async def drain(self) -> None:
        async with self._write_lock:
            while self._pending and not self._closing:
                await asyncio.to_thread(self._write_chunk, self._pending.popleft())

    def close(self) -> None:
        if not self._closing:
            self._closing = True
            self._pending.clear()
            self._close_handle()

    async def wait_closed(self) -> None:
        self.close()

    def is_closing(self) -> bool:
        return self._closing

    def get_extra_info(self, name: str, default: object = None) -> object:
        return default

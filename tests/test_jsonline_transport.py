"""Framing tests shared by Unix sockets and Windows byte-mode pipes."""

import asyncio
import queue

import pytest

from shared.jsonline_transport import JsonLineReader, JsonLineStreamReader, JsonLineStreamWriter, JsonLineWriter
from shared.protocol import FramingError, MAX_MESSAGE_BYTES


def test_reader_preserves_partial_frames_and_multiple_lines():
    reader = JsonLineReader()
    assert reader.feed(b'{"id":1') == []
    assert reader.feed(b'}\n{"id":2}\n') == [b'{"id":1}\n', b'{"id":2}\n']
    assert reader.finish() == b""


def test_reader_rejects_unterminated_oversized_frame():
    reader = JsonLineReader(max_bytes=5)
    assert reader.feed(b"1234") == []
    with pytest.raises(FramingError, match="exceeds"):
        reader.feed(b"5")


def test_reader_accepts_exact_cap_and_rejects_oversized_complete_line():
    reader = JsonLineReader(max_bytes=5)
    assert reader.feed(b"1234\n") == [b"1234\n"]
    with pytest.raises(FramingError, match="exceeds"):
        reader.feed(b"12345\n")


def test_writer_requires_one_bounded_complete_frame():
    writer = JsonLineWriter()
    assert writer.frame(b"{}\n") == b"{}\n"
    for data in (b"{}", b"{}\n{}\n", b"x" * MAX_MESSAGE_BYTES + b"\n"):
        with pytest.raises(FramingError):
            writer.frame(data)


@pytest.mark.asyncio
async def test_stream_adapters_read_split_frames_and_close():
    incoming = queue.Queue()
    sent = []
    closed = []
    reader = JsonLineStreamReader(incoming.get)
    writer = JsonLineStreamWriter(sent.append, lambda: closed.append(True))
    incoming.put(b'{"id":1')
    incoming.put(b'}\n{"id":2}\n')
    assert await asyncio.wait_for(reader.readline(), 1) == b'{"id":1}\n'
    assert await reader.readline() == b'{"id":2}\n'
    writer.write(b"{}\n")
    await writer.drain()
    assert sent == [b"{}\n"]
    incoming.put(b"")
    assert await reader.readline() == b""
    writer.close()
    await writer.wait_closed()
    assert closed == [True]

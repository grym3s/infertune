"""Linux-side Win32 API simulation plus an optional real Windows pipe proof."""

from __future__ import annotations

import asyncio
import queue
import sys
import threading
from types import SimpleNamespace

import pytest

from client.windows_pipe import open_windows_pipe
from daemon.windows_pipe import PIPE_CLIENT_ACCESS, PIPE_FULL_ACCESS, PIPE_USER_GROUP, WindowsPipeServer
from shared.jsonline_transport import WindowsPipeUnavailable
from shared.protocol import decode, encode, make_request, make_result


class WinError(OSError):
    def __init__(self, code):
        super().__init__(code, "fake Win32 error")
        self.winerror = code


class FakeHandle:
    def __init__(self):
        self.incoming = queue.Queue()
        self.connected = threading.Event()
        self.peer = None
        self.closed = False

    def Close(self):
        self.closed = True


class FakeSecurity:
    def __init__(self):
        self.entries = []
        self.dacl = None

    def AddAccessAllowedAce(self, revision, access, sid):
        self.entries.append((access, sid))

    def SetSecurityDescriptorDacl(self, present, dacl, defaulted):
        self.dacl = dacl


class FakePipeApi:
    def __init__(self, *, group_exists=True):
        self.group_exists = group_exists
        self.group_lookup = None
        self.listeners = []
        self.security = []
        self._lock = threading.Lock()
        self.pywintypes = SimpleNamespace(SECURITY_ATTRIBUTES=lambda: SimpleNamespace())
        self.win32api = SimpleNamespace(GetComputerName=lambda: "FAKEPC", GetCurrentProcess=lambda: "process")
        self.win32con = SimpleNamespace(TOKEN_QUERY=8, OPEN_EXISTING=3)
        self.win32file = SimpleNamespace(
            ReadFile=self.read_file,
            WriteFile=self.write_file,
            CloseHandle=self.close_handle,
            CreateFile=self.create_file,
            CancelIoEx=lambda handle, overlap: self.close_handle(handle),
        )
        self.win32pipe = SimpleNamespace(
            PIPE_ACCESS_DUPLEX=3,
            PIPE_TYPE_BYTE=0,
            PIPE_READMODE_BYTE=0,
            PIPE_WAIT=0,
            CreateNamedPipe=self.create_named_pipe,
            ConnectNamedPipe=lambda handle, overlap: handle.connected.wait(),
            WaitNamedPipe=lambda path, ms: None,
        )
        self.win32security = SimpleNamespace(
            WinLocalSystemSid=1,
            WinBuiltinAdministratorsSid=2,
            SidTypeAlias=4,
            TokenUser=1,
            ACL_REVISION=2,
            CreateWellKnownSid=lambda name, domain: {1: "SYSTEM", 2: "ADMINS"}[name],
            LookupAccountName=self.lookup_group,
            OpenProcessToken=lambda process, access: FakeHandle(),
            GetTokenInformation=lambda token, token_type: ("USER",),
            ACL=FakeSecurity,
            SECURITY_DESCRIPTOR=FakeSecurity,
        )

    @property
    def modules(self):
        return (
            self.pywintypes,
            self.win32api,
            self.win32con,
            self.win32file,
            self.win32pipe,
            self.win32security,
        )

    def lookup_group(self, host, name):
        self.group_lookup = name
        if not self.group_exists:
            raise WinError(1332)
        return "USERS", "FAKEPC", 4

    def create_named_pipe(self, path, access, mode, instances, out_size, in_size, timeout, security):
        handle = FakeHandle()
        with self._lock:
            if access & 0x00080000 and any(not item.closed for item in self.listeners):
                raise WinError(5)  # FILE_FLAG_FIRST_PIPE_INSTANCE rejects another owner.
            self.listeners.append(handle)
            self.security.append(security)
        return handle

    def create_file(self, path, access, share, attrs, disposition, flags, template):
        with self._lock:
            for listener in self.listeners:
                if not listener.connected.is_set() and not listener.closed:
                    client = FakeHandle()
                    listener.peer = client
                    client.peer = listener
                    listener.connected.set()
                    return client
        raise WinError(2)

    def read_file(self, handle, size):
        data = handle.incoming.get(timeout=2)
        return 0, data

    def write_file(self, handle, data):
        if handle.closed or handle.peer is None or handle.peer.closed:
            raise WinError(109)
        handle.peer.incoming.put(data)
        return 0, len(data)

    def close_handle(self, handle):
        if handle.closed:
            return
        handle.closed = True
        handle.incoming.put(b"")
        if handle.peer is not None:
            handle.peer.incoming.put(b"")


@pytest.mark.asyncio
async def test_fake_win32_pipe_round_trip_acl_stop_and_reconnect():
    fake = FakePipeApi()
    path = r"\\.\pipe\tunerd-test"

    async def echo(reader, writer):
        while line := await reader.readline():
            writer.write(line)
            await writer.drain()

    server = WindowsPipeServer(path, echo, _api=fake.modules)
    await server.start()
    assert fake.group_lookup == f"FAKEPC\\{PIPE_USER_GROUP}"
    entries = fake.security[0].SECURITY_DESCRIPTOR.dacl.entries
    assert entries == [(PIPE_FULL_ACCESS, "SYSTEM"), (PIPE_FULL_ACCESS, "ADMINS"), (PIPE_CLIENT_ACCESS, "USERS")]
    reader, writer = await open_windows_pipe(path, _api=fake.modules)
    writer.write(b'{"method":"hello"}\n')
    await writer.drain()
    assert await asyncio.wait_for(reader.readline(), 2) == b'{"method":"hello"}\n'
    await server.stop()
    assert await asyncio.wait_for(reader.readline(), 2) == b""
    writer.close()
    await server.start()
    reader2, writer2 = await open_windows_pipe(path, _api=fake.modules)
    writer2.write(b"{}\n")
    await writer2.drain()
    assert await asyncio.wait_for(reader2.readline(), 2) == b"{}\n"
    writer2.close()
    await server.stop()


@pytest.mark.asyncio
async def test_missing_local_group_fails_closed():
    fake = FakePipeApi(group_exists=False)
    server = WindowsPipeServer(r"\\.\pipe\tunerd", lambda r, w: None, _api=fake.modules)
    with pytest.raises(WindowsPipeUnavailable, match="RadeonTune Users"):
        await server.start()
    assert fake.listeners == []


@pytest.mark.asyncio
async def test_connector_has_bounded_failure_without_tcp():
    fake = FakePipeApi()
    with pytest.raises(WindowsPipeUnavailable, match="did not become available"):
        await open_windows_pipe(r"\\.\pipe\absent", timeout=0, _api=fake.modules)
    with pytest.raises(WindowsPipeUnavailable, match="local Windows named-pipe"):
        await open_windows_pipe("127.0.0.1:12345", _api=fake.modules)


@pytest.mark.asyncio
async def test_daemon_startup_probe_uses_the_secured_windows_pipe(monkeypatch):
    from daemon import tunerd, windows_pipe

    fake = FakePipeApi()
    path = r"\\.\pipe\tunerd-probe"
    monkeypatch.setattr(windows_pipe, "_load_api", lambda: fake.modules)

    async def hello(reader, writer):
        request = decode(await reader.readline())
        writer.write(encode(make_result(request["id"], {"name": "tunerd"})))
        await writer.drain()

    server = WindowsPipeServer(path, hello, mock=True, _api=fake.modules)
    await server.start()
    try:
        assert await tunerd._probe_existing_daemon(path, "windows", timeout=0.5) is True
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_daemon_windows_probe_never_uses_tcp(monkeypatch):
    from daemon import tunerd

    async def forbidden_tcp(*args, **kwargs):
        pytest.fail("Windows startup probe tried TCP")

    monkeypatch.setattr(asyncio, "open_connection", forbidden_tcp)
    assert await tunerd._probe_existing_daemon("127.0.0.1:12345", "windows", timeout=0.1) is False


@pytest.mark.asyncio
async def test_daemon_claims_pipe_before_selecting_windows_driver(monkeypatch, tmp_path):
    from daemon import tunerd, windows_pipe
    from types import SimpleNamespace

    fake = FakePipeApi()
    path = r"\\.\pipe\tunerd-race"
    monkeypatch.setattr(windows_pipe, "_load_api", lambda: fake.modules)
    monkeypatch.setattr(tunerd, "_platform_name", lambda: "windows")
    monkeypatch.setattr(tunerd, "detect_sibling_daemon", lambda **kwargs: SimpleNamespace(detected=False))

    async def missed_probe(*args, **kwargs):
        return False

    monkeypatch.setattr(tunerd, "_probe_existing_daemon", missed_probe)
    selected = []
    monkeypatch.setattr(tunerd, "select_driver", lambda *args: selected.append(args))
    owner = WindowsPipeServer(path, lambda reader, writer: None, mock=True, _api=fake.modules)
    await owner.start()
    try:
        args = tunerd.parse_args(["--mock", "--socket", path, "--state-dir", str(tmp_path)])
        with pytest.raises(WindowsPipeUnavailable, match="Cannot bind"):
            await tunerd.amain(args)
        assert selected == []
    finally:
        await owner.stop()


@pytest.mark.asyncio
async def test_daemon_keeps_the_claimed_pipe_for_hello_and_releases_it_on_stop(monkeypatch, tmp_path):
    from daemon import tunerd, windows_pipe
    from types import SimpleNamespace

    fake = FakePipeApi()
    path = r"\\.\pipe\tunerd-owned"
    monkeypatch.setattr(windows_pipe, "_load_api", lambda: fake.modules)
    monkeypatch.setattr(tunerd, "_platform_name", lambda: "windows")
    monkeypatch.setattr(tunerd, "detect_sibling_daemon", lambda **kwargs: SimpleNamespace(detected=False))

    class Driver:
        name = "test-driver"

        def list_gpus(self):
            return []

    def select_driver(*args):
        assert fake.listeners and not fake.listeners[0].closed
        return Driver()

    class Watchdog:
        def __init__(self, *args, **kwargs):
            pass

        async def start(self):
            pass

        async def stop(self):
            pass

        def is_locked(self, gpu):
            return False

    monkeypatch.setattr(tunerd, "select_driver", select_driver)
    monkeypatch.setattr(tunerd, "Watchdog", Watchdog)
    args = tunerd.parse_args(["--mock", "--socket", path, "--state-dir", str(tmp_path)])
    ready = asyncio.Event()
    stop = asyncio.Event()
    task = asyncio.create_task(tunerd.amain(args, ready_event=ready, stop_event=stop))
    writer = None
    try:
        await asyncio.wait_for(ready.wait(), 2)
        reader, writer = await open_windows_pipe(path, _api=fake.modules)
        writer.write(encode(make_request("hello", {"client": "test", "version": "0.1.0"}, 1)))
        await writer.drain()
        response = decode(await asyncio.wait_for(reader.readline(), 2))
        assert response["result"]["name"] == "tunerd"
        assert response["result"]["driver"] == "test-driver"
        stop.set()
        assert await asyncio.wait_for(task, 2) == 0
        assert await asyncio.wait_for(reader.readline(), 2) == b""
    finally:
        if writer is not None:
            writer.close()
        stop.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.skipif(sys.platform != "win32", reason="real named-pipe proof requires Windows")
@pytest.mark.asyncio
async def test_real_windows_mock_pipe_hello_stop_and_reconnect():
    import uuid

    path = rf"\\.\pipe\tunerd-test-{uuid.uuid4().hex}"

    async def hello(reader, writer):
        while line := await reader.readline():
            request = decode(line)
            if request["method"] == "hello":
                writer.write(encode(make_result(request["id"], {"name": "tunerd"})))
                await writer.drain()

    server = WindowsPipeServer(path, hello, mock=True)
    await server.start()
    try:
        reader, writer = await open_windows_pipe(path)
        writer.write(encode(make_request("hello", {"client": "test", "version": "0.1.0"}, 1)))
        await writer.drain()
        assert decode(await asyncio.wait_for(reader.readline(), 3))["result"]["name"] == "tunerd"
        await server.stop()
        assert await asyncio.wait_for(reader.readline(), 3) == b""
        writer.close()
        await server.start()
        reader2, writer2 = await open_windows_pipe(path)
        writer2.write(encode(make_request("hello", {"client": "test", "version": "0.1.0"}, 2)))
        await writer2.drain()
        assert decode(await asyncio.wait_for(reader2.readline(), 3))["result"]["name"] == "tunerd"
        writer2.close()
    finally:
        await server.stop()

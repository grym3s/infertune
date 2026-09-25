"""Exercises AsyncIpcClient against a live `tunerd --mock` (an in-process
IpcServer bound to a tmp UNIX socket), per tests/test_daemon_ipc.py's
fixture pattern: hello handshake, subscribe/telemetry notifications, and
reconnect-with-backoff after the daemon restarts on the same socket path.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

import client.ipc_client as ipc_module
import client.windows_pipe as windows_pipe
from client.ipc_client import AsyncIpcClient, ConnectionClosed, IpcBridge
from daemon.drivers import select_driver
from daemon.ipc_server import IpcServer
from daemon.state import DaemonState
from daemon.watchdog import Watchdog
from shared.protocol import METHOD_SUBSCRIBE, JsonRpcError
from shared.version import __version__


def test_client_hello_version_uses_shared_release_version():
    assert ipc_module.CLIENT_VERSION == __version__


class _StalledWriter:
    """Minimal stream-writer double whose async operations wait for release."""

    def __init__(self):
        self.release = asyncio.Event()
        self.closed = False

    def write(self, data: bytes) -> None:
        pass

    async def drain(self) -> None:
        await self.release.wait()

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        await self.release.wait()


async def _finish_cleanup_after_cancel(release: asyncio.Event) -> None:
    """Simulate a read loop completing asynchronous cleanup after cancel."""
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        await release.wait()


async def _start_daemon(tmp_path, socket_path: str):
    driver = select_driver(True, "linux")
    state = DaemonState(str(tmp_path / "state"))
    gpu_ids = [g.id for g in driver.list_gpus()]
    stopped = asyncio.Event()

    async def on_shutdown():
        stopped.set()

    server = IpcServer(driver, state, socket_path, mock=True, platform="linux", hz_max=2.0, on_shutdown=on_shutdown)
    watchdog = Watchdog(driver, state, server.notify_all, gpu_ids, poll_interval_s=5.0)
    server.watchdog = watchdog
    await watchdog.start()
    await server.start()
    return server, watchdog, driver, gpu_ids, stopped


@pytest.fixture
async def daemon_env(tmp_path):
    socket_path = str(tmp_path / "tunerd.sock")
    server, watchdog, driver, gpu_ids, stopped = await _start_daemon(tmp_path, socket_path)
    try:
        yield server, watchdog, driver, socket_path, gpu_ids, stopped
    finally:
        await watchdog.stop()
        await server.stop()


@pytest.mark.asyncio
async def test_hello_handshake(daemon_env):
    server, watchdog, driver, socket_path, gpu_ids, stopped = daemon_env
    client = AsyncIpcClient(socket_path)
    info = await client.connect(timeout=5.0)
    assert info.name == "tunerd"
    assert info.mock is True
    assert client.connected is True
    assert client.supports("runtime_evidence")
    assert not client.supports("unknown_feature")
    await client.close()
    assert not client.supports("runtime_evidence")


@pytest.mark.asyncio
async def test_protocol_major_mismatch_has_specific_error(daemon_env):
    _, _, _, socket_path, _, _ = daemon_env
    client = AsyncIpcClient(socket_path)
    client.protocol_version = "2.0"
    with pytest.raises(JsonRpcError) as error:
        await client.connect(timeout=5.0)
    assert error.value.code == 1008
    assert client.connected is False


@pytest.mark.asyncio
async def test_windows_endpoint_uses_bounded_named_pipe(monkeypatch):
    reader, writer = object(), object()
    calls = []

    async def fake_open(path, *, timeout):
        calls.append((path, timeout))
        return reader, writer

    monkeypatch.setattr(ipc_module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(windows_pipe, "open_windows_pipe", fake_open)
    endpoint = r"\\.\pipe\tunerd"
    client = AsyncIpcClient(endpoint, request_timeout=2.5)
    assert await client._open_connection() == (reader, writer)
    assert calls == [(endpoint, 2.5)]


@pytest.mark.asyncio
async def test_windows_pipe_failure_has_no_tcp_fallback(monkeypatch):
    async def unavailable(_path, *, timeout):
        raise windows_pipe.WindowsPipeUnavailable("pipe unavailable")

    async def unexpected_tcp(*_args, **_kwargs):
        raise AssertionError("TCP fallback must not run")

    monkeypatch.setattr(ipc_module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(windows_pipe, "open_windows_pipe", unavailable)
    monkeypatch.setattr(ipc_module.asyncio, "open_connection", unexpected_tcp)
    with pytest.raises(windows_pipe.WindowsPipeUnavailable):
        await AsyncIpcClient(r"\\.\pipe\tunerd")._open_connection()


@pytest.mark.asyncio
async def test_subscribe_receives_telemetry(daemon_env):
    server, watchdog, driver, socket_path, gpu_ids, stopped = daemon_env
    gpu = gpu_ids[0]
    driver.set_test_load_override(gpu, 60.0)

    received: list[dict] = []

    def on_notification(method: str, params: dict) -> None:
        if method == "telemetry":
            received.append(params)

    client = AsyncIpcClient(socket_path, on_notification=on_notification)
    await client.connect(timeout=5.0)
    result = await client.request(METHOD_SUBSCRIBE, {"gpu": gpu, "hz": 2.0})
    assert result == {"subscribed": True}

    for _ in range(50):
        if len(received) >= 3:
            break
        await asyncio.sleep(0.1)

    assert len(received) >= 3
    assert all(sample["gpu"] == gpu for sample in received)
    await client.close()


@pytest.mark.asyncio
async def test_request_timeout_raises(daemon_env):
    server, watchdog, driver, socket_path, gpu_ids, stopped = daemon_env
    client = AsyncIpcClient(socket_path, request_timeout=5.0)
    await client.connect(timeout=5.0)

    # Make the daemon-side handler for daemon_status hang so the client's
    # own request() timeout path (not just asyncio.wait_for in isolation)
    # actually fires.
    async def _hang(conn, params):
        await asyncio.sleep(10.0)

    server._dispatch["daemon_status"] = _hang
    with pytest.raises(asyncio.TimeoutError):
        await client.request("daemon_status", timeout=0.1)
    await client.close()


@pytest.mark.asyncio
async def test_request_times_out_while_writer_drain_stalls():
    """A blocked write must use the client's request timeout and release its id."""
    client = AsyncIpcClient("unused", request_timeout=0.01)
    client._writer = _StalledWriter()

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(client.request("daemon_status"), timeout=0.1)

    assert client._pending == {}


@pytest.mark.asyncio
async def test_close_times_out_stalled_cleanup_and_releases_pending():
    """Shutdown must finish disconnected even when reader cleanup and close stall."""
    client = AsyncIpcClient("unused", request_timeout=0.01)
    writer = _StalledWriter()
    client._writer = writer
    client.connected = True
    pending = asyncio.get_running_loop().create_future()
    client._pending[1] = pending
    client._read_task = asyncio.create_task(_finish_cleanup_after_cancel(asyncio.Event()))

    await asyncio.wait_for(client.close(), timeout=0.1)

    assert writer.closed is True
    assert client.connected is False
    assert client._pending == {}
    assert pending.done()
    with pytest.raises(ConnectionClosed):
        pending.result()


def test_bridge_operation_delivers_result_on_gui_thread(qtbot, daemon_thread):
    """Operations run on the bridge loop while their result returns to Qt."""
    main_thread = threading.current_thread()
    bridge = IpcBridge(daemon_thread.socket_path)
    try:
        with qtbot.waitSignal(bridge.connected, timeout=5000):
            bridge.start()

        results = []

        async def operation(client):
            return await client.request("list_gpus")

        bridge.call_operation(operation, lambda result: results.append((result, threading.current_thread())))
        qtbot.waitUntil(lambda: bool(results), timeout=5000)

        result, callback_thread = results[0]
        assert callback_thread is main_thread
        assert len(result) == len(daemon_thread.gpu_ids)
    finally:
        bridge.close()


@pytest.mark.asyncio
async def test_request_raises_after_disconnect(daemon_env):
    server, watchdog, driver, socket_path, gpu_ids, stopped = daemon_env
    client = AsyncIpcClient(socket_path)
    await client.connect(timeout=5.0)
    await server.stop()
    await watchdog.stop()
    with pytest.raises((ConnectionClosed, ConnectionError, OSError)):
        for _ in range(20):
            await client.request("daemon_status")
    await client.close()


@pytest.mark.asyncio
async def test_reconnect_after_daemon_restart(tmp_path):
    socket_path = str(tmp_path / "tunerd.sock")
    server, watchdog, driver, gpu_ids, stopped = await _start_daemon(tmp_path, socket_path)

    connected_infos = []
    disconnect_reasons = []
    connected_event = asyncio.Event()
    reconnected_event = asyncio.Event()

    async def on_connected(info):
        connected_infos.append(info)
        if len(connected_infos) == 1:
            connected_event.set()
        elif len(connected_infos) >= 2:
            reconnected_event.set()

    async def on_disconnected(reason: str):
        disconnect_reasons.append(reason)

    client = AsyncIpcClient(socket_path, backoff_min=0.1, backoff_max=0.5)
    run_task = asyncio.create_task(client.run_forever(on_connected=on_connected, on_disconnected=on_disconnected))

    try:
        await asyncio.wait_for(connected_event.wait(), timeout=5.0)
        assert client.connected is True

        # Kill the daemon out from under the client, then start a fresh one
        # on the same socket path; the client's reconnect loop must notice
        # the drop and reconnect with backoff.
        await watchdog.stop()
        await server.stop()

        await asyncio.sleep(0.2)

        server2, watchdog2, driver2, gpu_ids2, stopped2 = await _start_daemon(tmp_path, socket_path)
        try:
            await asyncio.wait_for(reconnected_event.wait(), timeout=10.0)
            assert len(connected_infos) >= 2
            assert len(disconnect_reasons) >= 1
            assert client.connected is True
        finally:
            await watchdog2.stop()
            await server2.stop()
    finally:
        await client.stop_and_close()
        run_task.cancel()
        try:
            await run_task
        except asyncio.CancelledError:
            pass

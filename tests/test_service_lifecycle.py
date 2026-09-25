"""SCM lifecycle behavior exercised without Windows or GPU access."""

import asyncio
import json
import sys
import threading

import pytest

from daemon.service_lifecycle import ServiceLifecycle


class RecordingReporter:
    def __init__(self):
        self.states = []
        self.failure = None
        self.failure_code = None

    def report_state(self, state):
        self.states.append(state)

    def report_failure(self, reason, code):
        self.failure = reason
        self.failure_code = code


def run_in_thread(lifecycle):
    result = []
    thread = threading.Thread(target=lambda: result.append(lifecycle.run()))
    thread.start()
    return thread, result


def test_running_waits_for_daemon_readiness_and_stop_closes_loop():
    reporter = RecordingReporter()
    startup_gate = threading.Event()
    started = threading.Event()
    stopped = threading.Event()
    loops = []

    async def daemon(ready, stop):
        loops.append(asyncio.get_running_loop())
        started.set()
        await asyncio.to_thread(startup_gate.wait)
        ready.set()
        await stop.wait()
        stopped.set()
        return 0

    lifecycle = ServiceLifecycle(daemon, reporter)
    thread, result = run_in_thread(lifecycle)
    assert started.wait(2)
    assert reporter.states == ["start-pending"]
    startup_gate.set()
    for _ in range(100):
        if "running" in reporter.states:
            break
        threading.Event().wait(0.01)
    assert reporter.states == ["start-pending", "running"]
    lifecycle.request_stop()
    thread.join(2)
    assert not thread.is_alive()
    assert result == [0]
    assert stopped.is_set()
    assert reporter.states == ["start-pending", "running", "stop-pending", "stopped"]
    assert loops[0].is_closed()


def test_start_exception_reports_failure_without_running():
    reporter = RecordingReporter()

    async def daemon(ready, stop):
        raise RuntimeError("IPC failed")

    lifecycle = ServiceLifecycle(daemon, reporter)
    assert lifecycle.run() == 1
    assert lifecycle.failure_reason == "IPC failed"
    assert reporter.failure == "IPC failed"
    assert reporter.failure_code == 1
    assert reporter.states == ["start-pending", "stopped"]


def test_nonzero_start_exit_keeps_daemon_failure_code():
    reporter = RecordingReporter()

    async def daemon(ready, stop):
        return 4

    lifecycle = ServiceLifecycle(daemon, reporter)
    assert lifecycle.run() == 4
    assert reporter.failure_code == 4
    assert reporter.states == ["start-pending", "stopped"]


def test_stop_during_startup_never_reports_running():
    reporter = RecordingReporter()
    entered = threading.Event()

    async def daemon(ready, stop):
        entered.set()
        await stop.wait()
        return 0

    lifecycle = ServiceLifecycle(daemon, reporter)
    thread, result = run_in_thread(lifecycle)
    assert entered.wait(2)
    lifecycle.request_stop()
    thread.join(2)
    assert result == [0]
    assert reporter.states == ["start-pending", "stop-pending", "stopped"]


def test_daemon_requested_shutdown_is_a_clean_service_stop():
    reporter = RecordingReporter()
    release = threading.Event()
    running = threading.Event()

    async def daemon(ready, stop):
        ready.set()
        running.set()
        await asyncio.to_thread(release.wait)
        return 0

    lifecycle = ServiceLifecycle(daemon, reporter)
    thread, result = run_in_thread(lifecycle)
    assert running.wait(2)
    for _ in range(100):
        if "running" in reporter.states:
            break
        threading.Event().wait(0.01)
    release.set()
    thread.join(2)
    assert not thread.is_alive()
    assert result == [0]
    assert reporter.states == ["start-pending", "running", "stop-pending", "stopped"]


@pytest.mark.skipif(sys.platform == "win32", reason="Unix mock IPC fixture")
@pytest.mark.asyncio
async def test_tunerd_readiness_hook_waits_for_mock_ipc_and_external_stop(tmp_path):
    from daemon.tunerd import amain, parse_args

    socket_path = tmp_path / "tunerd.sock"
    args = parse_args([
        "--mock", "--socket", str(socket_path), "--state-dir", str(tmp_path / "state")
    ])
    ready = asyncio.Event()
    stop = asyncio.Event()
    task = asyncio.create_task(amain(args, ready_event=ready, stop_event=stop))
    try:
        await asyncio.wait_for(ready.wait(), 3)
        reader, writer = await asyncio.open_unix_connection(str(socket_path))
        writer.close()
        await writer.wait_closed()
        stop.set()
        assert await asyncio.wait_for(task, 3) == 0
        assert not socket_path.exists()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.skipif(sys.platform == "win32", reason="Unix mock IPC fixture")
@pytest.mark.asyncio
async def test_tunerd_external_stop_closes_an_active_subscription(tmp_path):
    from daemon.tunerd import amain, parse_args

    args = parse_args([
        "--mock", "--socket", str(tmp_path / "tunerd.sock"),
        "--state-dir", str(tmp_path / "state"),
    ])
    ready = asyncio.Event()
    stop = asyncio.Event()
    task = asyncio.create_task(amain(args, ready_event=ready, stop_event=stop))
    writer = None
    try:
        await asyncio.wait_for(ready.wait(), 3)
        reader, writer = await asyncio.open_unix_connection(args.socket)

        async def call(method, params, req_id):
            writer.write((json.dumps({
                "jsonrpc": "2.0", "method": method, "params": params, "id": req_id,
            }) + "\n").encode())
            await writer.drain()
            while True:
                response = json.loads(await asyncio.wait_for(reader.readline(), 3))
                if response.get("id") == req_id:
                    return response

        gpus = (await call("list_gpus", {}, 1))["result"]
        response = await call("subscribe", {"gpu": gpus[0]["id"], "hz": 2.0}, 2)
        assert response["result"] == {"subscribed": True}
        stop.set()
        assert await asyncio.wait_for(task, 3) == 0
        while await asyncio.wait_for(reader.readline(), 3):
            pass  # Drain any telemetry queued just before the stop.
        assert writer.is_closing() or reader.at_eof()
    finally:
        stop.set()
        if writer is not None:
            writer.close()
            await writer.wait_closed()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

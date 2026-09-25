"""Starts tunerd --mock in-process on a tmp UNIX socket and exercises the
full JSON-RPC surface over a real asyncio socket connection: hello,
list_gpus, get_limits, get_state, subscribe (>=3 telemetry notifications
with changing values at ~2 Hz), set_power_cap, set_voltage_offset,
set_fan_curve (valid + OutOfRange + malformed), apply_profile,
reset_defaults, daemon_status, and shutdown authorization.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import threading

import pytest

from daemon.drivers import select_driver
from daemon.ipc_server import IpcServer
from daemon.readiness import PROBE_VERSION
from daemon.state import DaemonState
from daemon.watchdog import Watchdog
from shared.protocol import ERROR_INCOMPATIBLE_PROTOCOL, ERROR_OUT_OF_RANGE, ERROR_UNAUTHORIZED, PROTOCOL_VERSION
from shared.version import __version__


class RpcClient:
    """A tiny raw JSON-RPC line client for exercising IpcServer directly."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer
        self._next_id = 1
        self._pending_notifications: list[dict] = []

    async def call(self, method: str, params: dict | None = None) -> dict:
        req_id = self._next_id
        self._next_id += 1
        msg = {"jsonrpc": "2.0", "method": method, "params": params or {}, "id": req_id}
        self.writer.write((json.dumps(msg) + "\n").encode())
        await self.writer.drain()
        while True:
            line = await asyncio.wait_for(self.reader.readline(), timeout=5.0)
            resp = json.loads(line)
            if resp.get("id") == req_id:
                return resp
            if "id" not in resp:
                # A notification arrived interleaved with our response;
                # buffer it so read_notification() can still see it.
                self._pending_notifications.append(resp)
                continue
            # A response for some other id (shouldn't happen on our own
            # reader, but be defensive rather than deadlocking).
            continue

    async def read_notification(self, method: str | None = None, timeout: float = 5.0) -> dict:
        for i, msg in enumerate(self._pending_notifications):
            if method is None or msg.get("method") == method:
                return self._pending_notifications.pop(i)
        while True:
            line = await asyncio.wait_for(self.reader.readline(), timeout=timeout)
            msg = json.loads(line)
            if "id" in msg:
                continue
            if method is None or msg.get("method") == method:
                return msg
            self._pending_notifications.append(msg)


@pytest.fixture
async def daemon_env(tmp_path):
    socket_path = str(tmp_path / "tunerd.sock")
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
    try:
        yield server, driver, socket_path, gpu_ids, stopped
    finally:
        await watchdog.stop()
        await server.stop()


async def _connect(socket_path: str) -> RpcClient:
    reader, writer = await asyncio.open_unix_connection(path=socket_path)
    return RpcClient(reader, writer)


@pytest.mark.asyncio
async def test_hello(daemon_env):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    client = await _connect(socket_path)
    resp = await client.call("hello", {"client": "pytest", "version": "0.0"})
    assert "result" in resp
    info = resp["result"]
    assert info["name"] == "tunerd"
    assert info["version"] == PROBE_VERSION == __version__
    assert info["mock"] is True
    assert info["driver"] == "mock"
    assert info["protocol"] == PROTOCOL_VERSION
    assert info["capabilities"]["runtime_evidence"] == 1
    client.writer.close()


@pytest.mark.asyncio
async def test_hello_rejects_major_mismatch_before_mutation(daemon_env):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    client = await _connect(socket_path)
    response = await client.call("hello", {"client": "pytest", "version": "1.0", "protocol": "2.0"})
    assert response["error"]["code"] == ERROR_INCOMPATIBLE_PROTOCOL
    assert response["error"]["data"] == {"client_protocol": "2.0", "daemon_protocol": PROTOCOL_VERSION}
    client.writer.close()


@pytest.mark.asyncio
async def test_list_gpus_and_limits_and_state(daemon_env):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    client = await _connect(socket_path)
    resp = await client.call("list_gpus")
    gpus = resp["result"]
    assert len(gpus) == len(gpu_ids)
    gpu = gpus[0]["id"]

    limits_resp = await client.call("get_limits", {"gpu": gpu})
    assert limits_resp["result"]["gpu"] == gpu
    assert limits_resp["result"]["power_cap_w"]["max"] > limits_resp["result"]["power_cap_w"]["min"]

    state_resp = await client.call("get_state", {"gpu": gpu})
    assert state_resp["result"]["gpu"] == gpu
    assert state_resp["result"]["stock"] is True
    client.writer.close()


@pytest.mark.asyncio
async def test_list_gpus_exposes_driver_operation_reasons(daemon_env):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    driver.get_capabilities = lambda gpu: {"fan": {"supported": False, "reason": "fan API unavailable"}}
    client = await _connect(socket_path)
    response = await client.call("list_gpus")
    assert response["result"][0]["capabilities"]["fan"] == {"supported": False, "reason": "fan API unavailable"}
    client.writer.close()


@pytest.mark.asyncio
async def test_daemon_status_exposes_driver_binding_failure(daemon_env):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    driver.binding_capability = lambda: dataclasses.make_dataclass("Binding", [("supported", bool), ("reason", str)])(False, "amdadlx64.dll missing")
    client = await _connect(socket_path)
    response = await client.call("daemon_status")
    assert response["result"]["driver_capability"] == {"supported": False, "reason": "amdadlx64.dll missing"}
    client.writer.close()


@pytest.mark.asyncio
async def test_subscribe_receives_multiple_changing_telemetry(daemon_env):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    gpu = gpu_ids[0]
    driver.set_test_load_override(gpu, 60.0)
    client = await _connect(socket_path)
    resp = await client.call("subscribe", {"gpu": gpu, "hz": 2.0})
    assert resp["result"] == {"subscribed": True}

    samples = []
    for _ in range(4):
        notif = await client.read_notification("telemetry", timeout=5.0)
        samples.append(notif["params"])

    assert len(samples) >= 3
    assert all(s["gpu"] == gpu for s in samples)
    timestamps = [s["ts"] for s in samples]
    assert timestamps == sorted(timestamps)
    assert len(set(round(t, 3) for t in timestamps)) > 1

    unsub = await client.call("unsubscribe", {"gpu": gpu})
    assert unsub["result"] == {"subscribed": False}
    client.writer.close()


@pytest.mark.asyncio
async def test_set_power_cap_and_voltage_offset(daemon_env):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    gpu = gpu_ids[0]
    client = await _connect(socket_path)

    limits = (await client.call("get_limits", {"gpu": gpu}))["result"]
    target = (limits["power_cap_w"]["min"] + limits["power_cap_w"]["max"]) / 2

    resp = await client.call("set_power_cap", {"gpu": gpu, "watts": target})
    assert resp["result"]["power_cap_w"] == target

    resp2 = await client.call("set_voltage_offset", {"gpu": gpu, "mv": -80})
    assert resp2["result"]["voltage_offset_mv"] == -80

    # state_changed notifications were broadcast for both mutations.
    n1 = await client.read_notification("state_changed")
    assert n1["params"]["gpu"] == gpu
    client.writer.close()


@pytest.mark.asyncio
async def test_set_fan_curve_valid_and_errors(daemon_env):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    gpu = gpu_ids[0]
    client = await _connect(socket_path)

    ok = await client.call("set_fan_curve", {"gpu": gpu, "points": [[30, 20], [60, 40], [90, 85]]})
    assert ok["result"]["fan"]["mode"] == "curve"

    bad_range = await client.call(
        "set_fan_curve", {"gpu": gpu, "points": [[30, 20], [60, 40], [90, 10]]}
    )
    assert "error" in bad_range
    assert bad_range["error"]["code"] == ERROR_OUT_OF_RANGE

    bad_shape = await client.call("set_fan_curve", {"gpu": gpu, "points": [[30, 20]]})
    assert "error" in bad_shape
    assert bad_shape["error"]["code"] == ERROR_OUT_OF_RANGE
    client.writer.close()


@pytest.mark.asyncio
async def test_apply_profile_and_reset_defaults(daemon_env):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    gpu = gpu_ids[0]
    client = await _connect(socket_path)

    profiles_resp = await client.call("list_profiles")
    profiles = profiles_resp["result"]
    assert any(p["name"] == "Efficiency" for p in profiles)
    efficiency = next(p for p in profiles if p["name"] == "Efficiency")

    applied = await client.call("apply_profile", {"gpu": gpu, "profile": efficiency})
    assert applied["result"]["voltage_offset_mv"] == -100
    assert applied["result"]["profile"] == "Efficiency"
    assert applied["result"]["fan"]["mode"] == "curve"

    reset = await client.call("reset_defaults", {"gpu": gpu})
    assert reset["result"]["voltage_offset_mv"] == 0
    assert reset["result"]["stock"] is True
    client.writer.close()


@pytest.mark.asyncio
async def test_get_state_waits_for_disconnected_client_apply_to_finish(daemon_env):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    gpu = gpu_ids[0]
    client = await _connect(socket_path)
    profiles = (await client.call("list_profiles"))["result"]
    efficiency = next(profile for profile in profiles if profile["name"] == "Efficiency")
    started = threading.Event()
    release = threading.Event()
    original = driver.set_voltage_offset

    def delayed_voltage(*args, **kwargs):
        started.set()
        if not release.wait(3):
            raise TimeoutError("test never released delayed mutation")
        return original(*args, **kwargs)

    driver.set_voltage_offset = delayed_voltage
    apply_task = asyncio.create_task(client.call("apply_profile", {"gpu": gpu, "profile": efficiency}))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        client.writer.close()
        await client.writer.wait_closed()
        apply_task.cancel()
        await asyncio.gather(apply_task, return_exceptions=True)

        next_client = await _connect(socket_path)
        read_task = asyncio.create_task(next_client.call("get_state", {"gpu": gpu}))
        await asyncio.sleep(0.05)
        assert not read_task.done(), "get_state must wait while prior apply can still change hardware"
        release.set()
        read_back = await asyncio.wait_for(read_task, timeout=2)
        assert read_back["result"]["voltage_offset_mv"] == -100
        assert server.state.last_applied(gpu).voltage_offset_mv == -100
        next_client.writer.close()
    finally:
        release.set()


@pytest.mark.asyncio
async def test_stop_drains_active_mutation_and_rejects_queued_write(daemon_env):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    gpu = gpu_ids[0]
    first_client = await _connect(socket_path)
    second_client = await _connect(socket_path)
    started = threading.Event()
    release = threading.Event()
    second_wrote = threading.Event()
    original_power = driver.set_power_cap
    original_voltage = driver.set_voltage_offset

    def held_power(*args, **kwargs):
        started.set()
        if not release.wait(3):
            raise TimeoutError("test never released first mutation")
        return original_power(*args, **kwargs)

    def counted_voltage(*args, **kwargs):
        second_wrote.set()
        return original_voltage(*args, **kwargs)

    driver.set_power_cap = held_power
    driver.set_voltage_offset = counted_voltage
    first = asyncio.create_task(first_client.call("set_power_cap", {"gpu": gpu, "watts": 200.0}))
    second = None
    try:
        assert await asyncio.to_thread(started.wait, 1)
        second = asyncio.create_task(second_client.call("set_voltage_offset", {"gpu": gpu, "mv": -50}))
        await asyncio.sleep(0.05)
        assert not second.done(), "second mutation must be queued behind the active one"
        stopping = asyncio.create_task(server.stop())
        await asyncio.sleep(0.05)
        assert not stopping.done(), "stop must wait for the active hardware write"
        release.set()
        await asyncio.wait_for(stopping, timeout=2)
        await asyncio.sleep(0.05)
        assert not second_wrote.is_set(), "queued write must not start after shutdown begins"
        applied = server.state.last_applied(gpu)
        assert applied is not None and applied.power_cap_w == 200.0
        assert applied.voltage_offset_mv == 0
    finally:
        release.set()
        first_client.writer.close()
        second_client.writer.close()
        await asyncio.gather(first, *([second] if second is not None else []), return_exceptions=True)


@pytest.mark.asyncio
async def test_daemon_status(daemon_env):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    client = await _connect(socket_path)
    resp = await client.call("daemon_status")
    status = resp["result"]
    assert status["driver"] == "mock"
    assert set(status["gpus"]) == set(gpu_ids)
    assert status["watchdog"]["armed"] is True
    assert status["connections"] >= 1
    assert set(status["runtime_evidence"]) == set(gpu_ids)
    for gpu in gpu_ids:
        evidence = status["runtime_evidence"][gpu]
        assert evidence["memory"]["availability"] in {"available", "partial", "unavailable", "stale"}
        assert evidence["guard_coverage"] in {"complete", "partial", "unavailable"}
    client.writer.close()


@pytest.mark.asyncio
async def test_daemon_status_uses_cached_ids_and_never_calls_hardware_probes(daemon_env):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    forbidden = (
        "list_gpus", "get_state", "get_telemetry", "measure_vram_in_use",
        "read_gtt_total_bytes", "is_awake", "read_runtime_suspended_time_s",
    )
    calls: list[str] = []
    for name in forbidden:
        def forbidden_call(*args, _name=name, **kwargs):
            calls.append(_name)
            raise AssertionError(f"daemon_status called hardware method {_name}")
        setattr(driver, name, forbidden_call)

    client = await _connect(socket_path)
    status = (await client.call("daemon_status"))["result"]

    assert set(status["runtime_evidence"]) == set(gpu_ids)
    assert calls == []
    client.writer.close()


@pytest.mark.asyncio
async def test_daemon_status_bounds_reapply_history_and_keeps_gpu_confirmed_time(daemon_env):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    gpu = gpu_ids[0]
    for index in range(25):
        server.state.record_reapply("voltage_offset_mv", -index, float(index), "wake from D3cold", gpu=gpu)
    server.state.record_applied(driver.get_state(gpu))

    client = await _connect(socket_path)
    evidence = (await client.call("daemon_status"))["result"]["runtime_evidence"][gpu]

    assert len(evidence["reapply_history"]) == 20
    assert evidence["reapply_history"][0]["at"] == 5.0
    assert evidence["confirmed_at"] is not None
    client.writer.close()


def test_runtime_history_is_filtered_to_the_requested_gpu_and_omits_unattributed_legacy_events(tmp_path):
    state = DaemonState(str(tmp_path / "state"))
    state.record_reapply("voltage_offset_mv", -50, 1.0, "wake", gpu="gpu-a")
    state.record_reapply("power_cap_w", 200, 2.0, "wake", gpu="gpu-b")
    state.record_reapply("fan_curve", [], 3.0, "legacy wake")

    assert [event["setting"] for event in state.recent_reapply_history("gpu-a")] == ["voltage_offset_mv"]
    assert [event["setting"] for event in state.recent_reapply_history("gpu-b")] == ["power_cap_w"]


@pytest.mark.asyncio
async def test_shutdown_authorized_from_socket_owner(daemon_env):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    client = await _connect(socket_path)
    resp = await client.call("shutdown")
    assert resp["result"] == {"ok": True}
    await asyncio.wait_for(stopped.wait(), timeout=5.0)
    client.writer.close()


@pytest.mark.asyncio
async def test_shutdown_rejected_from_other_uid(daemon_env, monkeypatch):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    client = await _connect(socket_path)
    # Force the peer-uid check to look like a different user.
    monkeypatch.setattr(IpcServer, "_peer_uid", staticmethod(lambda writer: os.getuid() + 12345))
    # Reconnect so the new connection picks up the patched uid resolution.
    client.writer.close()
    client = await _connect(socket_path)
    resp = await client.call("shutdown")
    assert "error" in resp
    assert resp["error"]["code"] == ERROR_UNAUTHORIZED
    assert not stopped.is_set()
    client.writer.close()


@pytest.mark.asyncio
async def test_locked_gpu_rejects_mutations(daemon_env):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    gpu = gpu_ids[0]
    server.watchdog._locked[gpu] = True
    client = await _connect(socket_path)
    resp = await client.call("set_voltage_offset", {"gpu": gpu, "mv": -50})
    assert "error" in resp
    assert resp["error"]["code"] == 1006
    client.writer.close()

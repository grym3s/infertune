"""The optional user controller owns one lease and shuts down cleanly."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from client.controller_service import (
    ControllerAlreadyRunning,
    ControllerLease,
    _RequestClient,
    _prepare_runtime,
    evidence_from_application,
    run_service,
)
from client.controller_runtime import ApplicationEvidence
from client.appdetect import ForegroundApp
from client.controller_config import CONTROLLER_CONFIG_VERSION, ControllerConfig, save_controller_config
from client.mode_controller import WorkloadEvidence
from shared.profiles import builtin_profiles
from tests.test_daemon_ipc import daemon_env


def test_second_controller_cannot_acquire_live_lease(tmp_path):
    path = tmp_path / "controller.lock"
    first = ControllerLease.acquire(path)
    try:
        with pytest.raises(ControllerAlreadyRunning):
            ControllerLease.acquire(path)
    finally:
        first.release()
    second = ControllerLease.acquire(path)
    second.release()


def test_stale_pid_file_is_reclaimed_without_profile_apply(tmp_path):
    path = tmp_path / "controller.lock"
    path.write_text(json.dumps({"pid": 999999}))
    lease = ControllerLease.acquire(path)
    assert lease.acquired
    assert json.loads(path.read_text())["pid"] != 999999
    lease.release()


def test_live_lease_blocks_a_second_process(tmp_path):
    path = tmp_path / "controller.lock"
    first = ControllerLease.acquire(path)
    try:
        child = subprocess.run(
            [sys.executable, "-c", (
                "from client.controller_service import ControllerLease, ControllerAlreadyRunning; "
                f"from pathlib import Path; p = Path({str(path)!r}); "
                "\ntry: ControllerLease.acquire(p)\nexcept ControllerAlreadyRunning: raise SystemExit(23)"
            )],
            capture_output=True,
            text=True,
        )
        assert child.returncode == 23, child.stderr
    finally:
        first.release()


def test_known_game_window_is_evidence_but_unknown_window_is_degraded():
    app = ForegroundApp("steam", None, "Game", 123, True, "focused window")
    game = evidence_from_application(ApplicationEvidence("window", "focused", app), 10.0)
    assert game.complete and game.gaming_active and not game.inference_active

    unknown = evidence_from_application(ApplicationEvidence("process", "unavailable"), 11.0)
    assert not unknown.complete
    assert not unknown.gaming_active

    processes = evidence_from_application(
        ApplicationEvidence("process", "matched", workloads=frozenset({"gaming", "inference"})),
        12.0,
    )
    assert processes.complete
    assert processes.gaming_active and processes.inference_active


def test_background_client_refuses_ambiguous_gpu_and_closes_ipc(monkeypatch):
    clients = []

    class FakeIpc:
        def __init__(self, _endpoint):
            self.closed = False
            clients.append(self)

        async def connect(self, timeout):
            return None

        async def request(self, method, _params):
            assert method == "list_gpus"
            return [{"id": "gpu-1"}, {"id": "gpu-2"}]

        async def close(self):
            self.closed = True

    monkeypatch.setattr("client.controller_service.AsyncIpcClient", FakeIpc)
    with pytest.raises(RuntimeError, match="requires --gpu"):
        asyncio.run(_RequestClient("test.sock").request("list_gpus", {}))
    assert len(clients) == 1 and clients[0].closed


def test_stop_interrupts_inflight_discovery_and_closes_ipc(monkeypatch):
    stop_event = threading.Event()
    clients = []

    class SlowIpc:
        def __init__(self, _endpoint, **_kwargs):
            self.closed = False
            clients.append(self)

        async def connect(self, timeout):
            await asyncio.sleep(30)

        async def close(self):
            self.closed = True

    monkeypatch.setattr("client.controller_service.AsyncIpcClient", SlowIpc)
    timer = threading.Timer(0.05, stop_event.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(InterruptedError):
            asyncio.run(_RequestClient("test.sock", stop_event).request("list_gpus", {}))
    finally:
        timer.join()
    assert time.monotonic() - started < 1.0
    assert clients[0].closed


def test_stop_waits_for_inflight_apply_receipt(monkeypatch):
    stop_event = threading.Event()

    class SlowApplyIpc:
        def __init__(self, _endpoint, **_kwargs):
            self.closed = False

        async def connect(self, timeout):
            return None

        async def request(self, method, _params, **_kwargs):
            assert method == "apply_profile"
            stop_event.set()
            await asyncio.sleep(0.05)
            return {"profile": "Performance"}

        async def close(self):
            self.closed = True

    monkeypatch.setattr("client.controller_service.AsyncIpcClient", SlowApplyIpc)
    result = asyncio.run(_RequestClient("test.sock", stop_event).request("apply_profile", {}))
    assert result["profile"] == "Performance"


def test_restarted_service_restores_live_confirmed_profile_without_duplicate_apply(tmp_path):
    path = tmp_path / "controller.json"
    save_controller_config(
        ControllerConfig(
            schema_version=CONTROLLER_CONFIG_VERSION,
            controller_state={"gpu": "gpu-1", "mode": "gaming-active", "confirmed_profile": "Performance"},
        ),
        path,
    )
    live = {
        "gpu": "gpu-1", "profile": None, "stock": False, "power_cap_w": 110,
        "voltage_offset_mv": 0, "clock_offset_mhz": 0, "fan": {"mode": "auto"},
    }

    class FakeIpc:
        def __init__(self):
            self.applies = 0

        async def request(self, method, _params):
            if method == "list_gpus":
                return [{"id": "gpu-1"}]
            if method == "get_state":
                return live
            if method == "daemon_status":
                return {"applied": {"gpu-1": live | {"profile": "Performance"}}}
            if method == "apply_profile":
                self.applies += 1
                return {"profile": "Performance"}
            raise AssertionError(method)

    ipc = FakeIpc()
    for _ in range(2):
        runtime, config, selected_gpu = _prepare_runtime(path, ipc, None)
        assert selected_gpu == "gpu-1"
        assert runtime.controller.snapshot.confirmed_profile == "Performance"
        runtime.poll_once_sync(
            WorkloadEvidence(gaming_active=True, observed_at=10),
            env={"XDG_CURRENT_DESKTOP": "unsupported"},
        )
        config.controller_state = runtime.controller.export_state()
        config.controller_state["gpu"] = selected_gpu
        save_controller_config(config, path)
    assert ipc.applies == 0


@pytest.mark.parametrize("failure", ["mismatched_gpu", "timeout"])
def test_invalid_live_readback_stops_before_automatic_apply(tmp_path, failure):
    class InvalidIpc:
        def __init__(self):
            self.applies = 0

        async def request(self, method, _params):
            if method == "list_gpus":
                return [{"id": "gpu-1"}]
            if method == "get_state":
                if failure == "timeout":
                    raise TimeoutError("get_state timed out")
                return {"gpu": "other", "stock": True}
            if method == "apply_profile":
                self.applies += 1
            raise AssertionError(method)

    ipc = InvalidIpc()
    with pytest.raises(RuntimeError, match="read-back"):
        _prepare_runtime(tmp_path / "controller.json", ipc, None)
    assert ipc.applies == 0


@pytest.mark.asyncio
async def test_timed_out_apply_barrier_prevents_duplicate_after_lease_transfer(
    daemon_env, tmp_path, monkeypatch,
):
    _server, driver, socket_path, gpu_ids, _stopped = daemon_env
    gpu = gpu_ids[0]
    profile = next(p for p in builtin_profiles() if p.name == "Efficiency")
    config_path = tmp_path / "controller.json"
    lock_path = tmp_path / "controller.lock"
    save_controller_config(
        ControllerConfig(
            schema_version=CONTROLLER_CONFIG_VERSION,
            controller_state={"gpu": gpu, "mode": "inference-active", "confirmed_profile": "Stock"},
        ),
        config_path,
    )
    monkeypatch.setattr("client.controller_service.IPC_RESPONSE_TIMEOUT_S", 0.1)
    started = threading.Event()
    release = threading.Event()
    calls = 0
    original = driver.set_voltage_offset

    def delayed_voltage(*args, **kwargs):
        nonlocal calls
        calls += 1
        started.set()
        if not release.wait(3):
            raise TimeoutError("delayed mock mutation was not released")
        return original(*args, **kwargs)

    driver.set_voltage_offset = delayed_voltage

    def first_owner():
        with ControllerLease.acquire(lock_path):
            with pytest.raises(TimeoutError):
                asyncio.run(_RequestClient(socket_path).request(
                    "apply_profile", {"gpu": gpu, "profile": profile.to_dict()}
                ))

    def second_owner():
        with ControllerLease.acquire(lock_path):
            runtime, _config, selected_gpu = _prepare_runtime(
                config_path, _RequestClient(socket_path), gpu
            )
            assert selected_gpu == gpu
            assert runtime.controller.snapshot.confirmed_profile == "Efficiency"
            runtime.poll_once_sync(
                WorkloadEvidence(inference_active=True, observed_at=10),
                env={"XDG_CURRENT_DESKTOP": "unsupported"},
            )

    try:
        first = asyncio.create_task(asyncio.to_thread(first_owner))
        assert await asyncio.to_thread(started.wait, 1)
        await asyncio.wait_for(first, timeout=2)
        monkeypatch.setattr("client.controller_service.IPC_RESPONSE_TIMEOUT_S", 8.0)
        second = asyncio.create_task(asyncio.to_thread(second_owner))
        await asyncio.sleep(0.05)
        assert not second.done(), "new owner's get_state must wait for the old apply"
        release.set()
        await asyncio.wait_for(second, timeout=3)
        assert calls == 1
    finally:
        release.set()


class _Runtime:
    def __init__(self, stop_event):
        self.stop_event = stop_event
        self.started = False
        self.stopped = False
        self.polls = 0

    def start(self):
        self.started = True

    def poll_once_sync(self, evidence, env=None):
        assert self.started
        self.polls += 1
        self.stop_event.set()

    def stop(self):
        self.stopped = True


def test_service_releases_lease_after_stop(tmp_path):
    path = tmp_path / "controller.lock"
    stop_event = threading.Event()
    runtime = _Runtime(stop_event)
    run_service(
        runtime,
        stop_event,
        lease_path=path,
        evidence_source=lambda: None,
        poll_interval=0.01,
    )
    assert runtime.started and runtime.stopped and runtime.polls == 1
    lease = ControllerLease.acquire(path)
    lease.release()


def test_service_releases_lease_if_poll_raises(tmp_path):
    path = tmp_path / "controller.lock"
    stop_event = threading.Event()
    runtime = _Runtime(stop_event)

    def fail():
        raise RuntimeError("evidence failed")

    with pytest.raises(RuntimeError, match="evidence failed"):
        run_service(runtime, stop_event, lease_path=path, evidence_source=fail)
    assert runtime.stopped
    lease = ControllerLease.acquire(path)
    lease.release()


def test_service_does_not_load_state_before_lease(tmp_path):
    path = tmp_path / "controller.lock"
    calls = []
    first = ControllerLease.acquire(path)
    try:
        with pytest.raises(ControllerAlreadyRunning):
            run_service(lambda: calls.append("loaded"), threading.Event(), lease_path=path)
    finally:
        first.release()
    assert calls == []


def test_sigterm_stops_service_and_releases_lease(tmp_path):
    env = os.environ | {
        "XDG_RUNTIME_DIR": str(tmp_path),
        "XDG_CURRENT_DESKTOP": "unsupported-test-desktop",
    }
    runner = (
        "import signal, threading; "
        "from client.controller_service import run_service; "
        "from client.mode_controller import WorkloadEvidence\n"
        "stop = threading.Event()\n"
        "signal.signal(signal.SIGTERM, lambda *_: stop.set())\n"
        "class Runtime:\n"
        "    def start(self): pass\n"
        "    def stop(self): pass\n"
        "    def poll_once_sync(self, evidence, env=None): pass\n"
        "run_service(Runtime(), stop, evidence_source=lambda: WorkloadEvidence(complete=False), poll_interval=0.01)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", runner],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    lock_path = tmp_path / "radeontune" / "controller.lock"
    try:
        deadline = time.monotonic() + 3
        while not lock_path.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert lock_path.exists(), process.communicate(timeout=1)
        process.send_signal(signal.SIGTERM)
        _out, err = process.communicate(timeout=3)
        assert process.returncode == 0, err
        lease = ControllerLease.acquire(lock_path)
        lease.release()
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=3)

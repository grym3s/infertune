from __future__ import annotations

import json
import hashlib
import hmac
from pathlib import Path
import signal
import socket
import stat
import threading
from types import SimpleNamespace

import pytest

from tools.physical_linux_matrix import (
    CaseFailure, LinuxBackend, PhysicalMatrix, UnsafeOwnership, WorkloadSpec,
    choose_bounded_value, controlled_guard_margin, require_private_artifact, require_private_runtime,
    require_private_window, require_approved_executable, require_approved_model, summarize_rows,
)
from shared.acceptance import canonical, sha256_file


def spec_dict():
    return {
        "endpoint": "http://127.0.0.1:1248", "model_id": "chosen-model",
        "model_path": "/models/chosen.gguf", "expected_mountpoint": "/models",
        "throughput_source": "llamacpp:http://127.0.0.1:1248",
        "load_command": ["/usr/bin/model-load", "--model", "chosen-model"],
        "pressure_command": ["/usr/bin/bounded-pressure", "--pci", "0000:c7:00.0",
                             "--max-mb", "{max_mb}", "--hold-seconds", "15"],
        "pressure_limit_mb": 256, "max_duration_s": 900,
        "workload_uid": 1000, "workload_gid": 1000,
    }


def test_workload_spec_rejects_remote_or_unbounded_commands():
    data = spec_dict()
    data["endpoint"] = "https://example.com"
    with pytest.raises(ValueError, match="loopback"):
        WorkloadSpec.from_dict(data)
    data = spec_dict()
    data["pressure_limit_mb"] = 999999
    with pytest.raises(ValueError, match="pressure"):
        WorkloadSpec.from_dict(data)
    data = spec_dict()
    data["pressure_command"] = ["/usr/bin/bounded-pressure", "999999"]
    with pytest.raises(ValueError, match="exact R9700"):
        WorkloadSpec.from_dict(data)
    data = spec_dict()
    data["pressure_command"][-1] = "31"
    with pytest.raises(ValueError, match="hold"):
        WorkloadSpec.from_dict(data)
    data = spec_dict()
    data["workload_uid"] = 0
    with pytest.raises(ValueError, match="non-root"):
        WorkloadSpec.from_dict(data)
    data = spec_dict()
    data["server_command"] = ["relative-server"]
    with pytest.raises(ValueError, match="server_command"):
        WorkloadSpec.from_dict(data)
    data = spec_dict()
    data["server_command"] = ["/usr/bin/selected-model-server", "--model", data["model_path"]]
    data["server_environment"] = {"MESA_VK_DEVICE_SELECT": "1002:7551!"}
    assert WorkloadSpec.from_dict(data).server_environment == data["server_environment"]
    data["server_environment"] = {"LD_PRELOAD": "/tmp/lib.so"}
    with pytest.raises(ValueError, match="server_environment"):
        WorkloadSpec.from_dict(data)


def test_bounded_value_is_inside_limits_and_differs_from_current():
    assert choose_bounded_value(200, 100, 300, step=5) == 205
    assert choose_bounded_value(300, 100, 300, step=5) == 295
    with pytest.raises(CaseFailure):
        choose_bounded_value(200, None, 300, step=5)


def test_controlled_guard_margin_proves_early_hold_with_small_budget():
    gtt = 32 * 1024**3
    baseline = 41 * 1024**2
    margin, engage, allowed_mb = controlled_guard_margin(baseline, gtt, 1024)
    assert allowed_mb == 1024
    assert 0 < margin < 0.90
    assert baseline < int(engage * 0.8)
    assert engage < baseline + (allowed_mb * 1024**2 // 2)
    assert engage < gtt * 0.90
    with pytest.raises(CaseFailure, match="too high"):
        controlled_guard_margin(3 * 1024**3, gtt, 1024)


def test_guard_case_restores_default_threshold_after_controlled_pressure(tmp_path):
    baseline = 41 * 1024**2
    gtt = 32 * 1024**3
    def status(margin, holding):
        return {"eviction_guard": {"enabled": True, "ready": True, "margin": margin,
                "gpus": {"0000:c7:00.0": {"evaluated": True, "holding": holding,
                                           "vram_used_bytes": baseline,
                                           "gtt_total_bytes": gtt}}}}
    class Backend:
        def __init__(self, fail=False): self.calls = []; self.margin = None; self.fail = fail
        def wait_guard_ready(self, margin):
            self.calls.append(("ready", margin))
            return status(margin, False)
        def switch_guard_margin(self, margin):
            self.calls.append(("switch", margin))
            self.margin = margin
            return status(0.90 if margin is None else margin, False)
        def run_pressure(self, _workload):
            self.calls.append(("pressure", self.margin))
            if self.fail: raise CaseFailure("pressure helper failed")
            during = status(self.margin, True)
            during["eviction_guard"]["gpus"]["0000:c7:00.0"]["vram_used_bytes"] += 256 * 1024**2
            return {"before": status(self.margin, False), "during": [during],
                    "after": status(self.margin, False), "helper_exit_code": 0}
        def rpc(self, method, _params):
            assert method == "daemon_status"
            return status(self.margin, False)
    backend = Backend()
    result = PhysicalMatrix(tmp_path)._case_guard(backend, WorkloadSpec.from_dict(spec_dict()))
    assert result["default_margin"] == 0.90
    assert 0 < result["controlled_margin"] < 0.90
    assert result["restored_default_status"]["eviction_guard"]["margin"] == 0.90
    assert backend.calls[-1] == ("switch", None)
    failing = Backend(fail=True)
    with pytest.raises(CaseFailure, match="pressure helper failed"):
        PhysicalMatrix(tmp_path)._case_guard(failing, WorkloadSpec.from_dict(spec_dict()))
    assert failing.calls[-1] == ("switch", None)


def test_missing_window_refuses_before_backend_or_artifact_access(tmp_path):
    calls = []
    class Backend:
        def start(self): calls.append("start")
    matrix = PhysicalMatrix(tmp_path)
    with pytest.raises(UnsafeOwnership):
        matrix.run_mutation_cases(artifact=tmp_path / "release", workload=WorkloadSpec.from_dict(spec_dict()),
                                  backend=Backend(), verify_artifact=lambda _path: calls.append("verify"))
    assert calls == []


def test_mutation_restores_stock_on_sysfs_readback_mismatch(tmp_path):
    class Backend:
        def __init__(self): self.calls = []
        def rpc(self, method, params=None):
            self.calls.append(method)
            if method == "get_state": return {"power_cap_w": 200, "voltage_offset_mv": 0,
                                               "clock_offset_mhz": 0, "stock": False, "fan": {"mode": "auto"}}
            if method == "get_limits": return {"power_cap_w": {"min": 100, "max": 300},
                                                "voltage_offset_mv": {"min": -300, "max": 0}}
            return {"power_cap_w": 205}
        def sysfs_power_w(self): return 199
        def ensure_stock(self): self.calls.append("restore-stock")
    backend = Backend()
    with pytest.raises(CaseFailure, match="power"):
        PhysicalMatrix(tmp_path)._case_mutation(backend, "0000:c7:00.0")
    assert backend.calls[-1] == "restore-stock"


def test_failed_fan_fallback_still_restarts_candidate_to_restore_stock(tmp_path):
    class Backend:
        def __init__(self): self.events = []
        def rpc(self, method, params=None):
            self.events.append(method)
            if method == "get_state": return {"fan": {"mode": "curve", "curve": [[35, 30], [99, 89]]}}
            return {}
        def sysfs_fan(self):
            return "firmware" if "set_fan_curve" not in self.events else "still-custom"
        def stop(self, mode): self.events.append("stop-" + mode)
        def ensure_stock(self): self.events.append("restore-stock")
        def start(self): self.events.append("restart")
    backend = Backend()
    with pytest.raises(CaseFailure, match="fallback"):
        PhysicalMatrix(tmp_path)._case_fan_exit(backend, "0000:c7:00.0", "kill")
    assert backend.events[-1] == "restore-stock"


def test_pending_case_blocks_physical_summary():
    result = summarize_rows([{"name": "ownership", "status": "pass"},
                             {"name": "fan-kill", "status": "pending"}])
    assert result["passed"] is None
    assert "fan-kill" in result["pending_cases"]


def test_linux_backend_rpc_uses_actual_jsonrpc_wire_and_reports_error(tmp_path):
    backend = LinuxBackend(tmp_path, tmp_path, runtime_root=tmp_path / "runtime")
    path = backend.socket_path
    path.parent.mkdir(parents=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(2)
    observed = []
    def serve():
        for result in ({"result": {"driver": "amdgpu"}},
                       {"error": {"code": 1003, "message": "unsupported"}}):
            conn, _ = listener.accept()
            with conn:
                line = b""
                while not line.endswith(b"\n"):
                    line += conn.recv(4096)
                observed.append(json.loads(line))
                conn.sendall(json.dumps({"jsonrpc": "2.0", "id": 1, **result}).encode() + b"\n")
        listener.close()
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    assert backend.rpc("daemon_status", {}) == {"driver": "amdgpu"}
    with pytest.raises(CaseFailure, match="unsupported"):
        backend.rpc("set_clock_offset", {"gpu": "0000:c7:00.0", "mhz": -10})
    thread.join(timeout=2)
    assert [entry["method"] for entry in observed] == ["daemon_status", "set_clock_offset"]
    assert observed[1]["params"]["mhz"] == -10


def test_backend_sysfs_reads_correlate_and_refuse_sleeping_hwmon(tmp_path):
    device = tmp_path / "device"
    (device / "power").mkdir(parents=True)
    (device / "power" / "runtime_status").write_text("active\n")
    hwmon = device / "hwmon" / "hwmon0"
    hwmon.mkdir(parents=True)
    (hwmon / "power1_cap").write_text("205000000\n")
    (hwmon / "power1_average").write_text("151000000\n")
    (hwmon / "fan1_input").write_text("1100\n")
    (hwmon / "temp2_label").write_text("junction\n")
    (hwmon / "temp2_input").write_text("64000\n")
    (device / "pp_od_clk_voltage").write_text("OD_SCLK:\n-10Mhz\nOD_VDDGFX_OFFSET:\n-20mV\n")
    backend = LinuxBackend(tmp_path, tmp_path, device_root=device)
    assert backend.sysfs_power_w() == 205
    assert backend.sysfs_offset("voltage_offset_mv") == -20
    assert backend.sysfs_offset("clock_offset_mhz") == -10
    assert backend.sysfs_telemetry() == {"power_w": 151, "fan_rpm": 1100, "junction_c": 64}
    (device / "power" / "runtime_status").write_text("suspended\n")
    with pytest.raises(CaseFailure, match="asleep|active"):
        backend.sysfs_telemetry()


def test_sigterm_records_failure_and_restores_candidate_before_return(tmp_path, monkeypatch):
    artifact = tmp_path / "release"
    artifact.mkdir()
    class Backend:
        def __init__(self): self.events = []; self.process = object()
        def start(self):
            self.events.append("start")
            signal.raise_signal(signal.SIGTERM)
        def ensure_stock(self): self.events.append("stock"); return {"stock": True}
        def close(self): self.events.append("close")
    backend = Backend()
    matrix = PhysicalMatrix(tmp_path)
    monkeypatch.setattr(matrix, "_exclusive_window", lambda: {})
    result = matrix.run_mutation_cases(
        artifact=artifact, workload=WorkloadSpec.from_dict(spec_dict()), backend=backend,
        verify_artifact=lambda _path: {"version": "1.0.0", "commit": "f" * 40},
    )
    assert result["passed"] is False
    assert result["failed_cases"] == ["ownership"]
    assert backend.events == ["start", "stock", "close"]
    assert json.loads((tmp_path / "physical-linux.json").read_text())["passed"] is False


def test_signed_window_binds_owner_child_and_inactive_service(tmp_path, monkeypatch):
    import tools.physical_linux_matrix as physical
    owner = tmp_path / "preflight-physical.json"
    owner.write_text('{"passed": true}\n')
    monkeypatch.setattr(physical.AcceptanceRun, "open", lambda _root: SimpleNamespace(
        ledger=SimpleNamespace(records=lambda: [SimpleNamespace(
            gate="maintenance-preflight", passed=True,
            artifacts={str(owner): sha256_file(owner)})])))
    key = b"fake-test-only-key"
    private = tmp_path / "maintenance"
    private.mkdir()
    key_path = private / "signed.key"
    key_path.write_bytes(key)
    monkeypatch.setattr(physical.sys, "argv", [str(physical.__file__), "--run-root", str(tmp_path)])
    payload = {
        "run_root": str(tmp_path), "owner_unit": "r9700-tunerd.service",
        "owner_receipt_sha256": sha256_file(owner), "opened_at": physical.utc_now(),
        "child_command": [physical.sys.executable, str(physical.__file__), "--run-root", str(tmp_path)],
        "ship_to_production_approved": False, "retain_external_stopped_on_success": False,
    }
    signature = hmac.new(key, canonical(payload), hashlib.sha256).hexdigest()
    receipt = private / "signed.json"
    receipt.write_text(json.dumps({"payload": payload, "signature": signature}))
    monkeypatch.setenv("RADEONTUNE_EXCLUSIVE_WINDOW_RECEIPT", str(receipt))
    monkeypatch.setattr(physical, "require_private_window", lambda _path, **_kw: key_path)
    monkeypatch.setattr(physical.subprocess, "run", lambda *_a, **_kw: SimpleNamespace(stdout="inactive\n"))
    assert PhysicalMatrix(tmp_path)._exclusive_window() == payload
    owner.write_text('{"passed": false}\n')
    with pytest.raises(UnsafeOwnership, match="hash"):
        PhysicalMatrix(tmp_path)._exclusive_window()


def test_private_runtime_rejects_mutable_source_or_external_python(tmp_path, monkeypatch):
    import tools.physical_linux_matrix as physical
    source = tmp_path / "private-source"
    script = source / "tools" / "physical_linux_matrix.py"
    interpreter = source / ".venv" / "bin" / "python"
    for path in (script.parent, interpreter.parent, source / "client", source / "shared", source / ".git"):
        path.mkdir(parents=True, exist_ok=True)
    script.touch()
    interpreter.touch()
    monkeypatch.setattr(physical.os, "geteuid", lambda: 0)
    real_lstat = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda path: SimpleNamespace(st_uid=0, st_mode=0o755))
    require_private_runtime(source, interpreter, script)
    with pytest.raises(CaseFailure, match="root-private"):
        require_private_runtime(source, Path("/usr/bin/python3"), script)
    monkeypatch.setattr(Path, "lstat", lambda path: SimpleNamespace(
        st_uid=0, st_mode=(0o777 if path == source else 0o755)))
    with pytest.raises(CaseFailure, match="not root-owned and private"):
        require_private_runtime(source, interpreter, script)
    monkeypatch.setattr(Path, "lstat", real_lstat)


def test_private_artifact_checks_all_staged_release_files(tmp_path, monkeypatch):
    import tools.physical_linux_matrix as physical
    artifact = tmp_path / "release"
    artifact.mkdir()
    (artifact / "build-manifest.json").write_text("{}\n")
    monkeypatch.setattr(physical.os, "geteuid", lambda: 0)
    monkeypatch.setattr(Path, "lstat", lambda path: SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o644))
    require_private_artifact(artifact)
    monkeypatch.setattr(Path, "lstat", lambda path: SimpleNamespace(
        st_uid=1000 if path.name == "build-manifest.json" else 0,
        st_mode=stat.S_IFREG | 0o644))
    with pytest.raises(CaseFailure, match="staged release"):
        require_private_artifact(artifact)


def test_exclusive_window_requires_root_owned_secret_and_nonwritable_path(tmp_path, monkeypatch):
    import tools.physical_linux_matrix as physical
    monkeypatch.setattr(physical, "PRIVATE_STAGE_ROOT", tmp_path)
    receipt = tmp_path / "run-123" / "maintenance" / "abc.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text("{}")
    key = receipt.with_suffix(".key")
    key.write_bytes(b"secret")
    monkeypatch.setattr(physical.os, "geteuid", lambda: 0)
    monkeypatch.setattr(Path, "lstat", lambda path: SimpleNamespace(
        st_uid=0, st_mode=stat.S_IFREG | (0o600 if path == key else 0o755)))
    assert require_private_window(receipt, run_id="run-123") == key
    monkeypatch.setattr(Path, "lstat", lambda path: SimpleNamespace(
        st_uid=0, st_mode=stat.S_IFREG | (0o644 if path == key else 0o755)))
    with pytest.raises(UnsafeOwnership, match="key"):
        require_private_window(receipt, run_id="run-123")


def test_approved_workload_bytes_cannot_change_after_parse(tmp_path, monkeypatch):
    import tools.physical_linux_matrix as physical
    script = tmp_path / "physical_linux_matrix.py"
    interpreter = tmp_path / "python"
    artifact = tmp_path / "release"
    artifact.mkdir()
    manifest = artifact / "build-manifest.json"
    workload = tmp_path / "workload-spec.json"
    for path in (script, interpreter, manifest):
        path.write_text(path.name)
    selected = spec_dict()
    selected["pressure_command"][0] = str(tmp_path / "tools" / "vram-pressure")
    workload.write_text(json.dumps(selected))
    monkeypatch.setattr(physical, "__file__", str(script))
    monkeypatch.setattr(physical.sys, "executable", str(interpreter))
    monkeypatch.setattr(physical, "PRIVATE_STAGE_ROOT", tmp_path.parent)
    paths = (script, interpreter, manifest, workload)
    signed = {str(path.resolve()): sha256_file(path) for path in paths}
    matrix = PhysicalMatrix(tmp_path)
    monkeypatch.setattr(physical, "require_approved_executable", lambda path, pinned: Path(path))
    monkeypatch.setattr(physical, "require_approved_model", lambda *args: None)
    matrix._check_approved_inputs({"approved_input_sha256": signed}, artifact,
                                  workload, sha256_file(workload))
    workload.write_text("changed")
    with pytest.raises(UnsafeOwnership, match="approved input changed"):
        matrix._check_approved_inputs({"approved_input_sha256": signed}, artifact,
                                      workload, signed[str(workload.resolve())])


def test_pressure_executable_rechecked_against_signed_root_controlled_elf(tmp_path, monkeypatch):
    executable = tmp_path / "vram-pressure"
    executable.write_bytes(b"\x7fELFapproved")
    monkeypatch.setattr(Path, "lstat", lambda _path: SimpleNamespace(
        st_uid=0, st_mode=stat.S_IFREG | 0o755))
    pinned = {str(executable.resolve()): sha256_file(executable)}
    assert require_approved_executable(str(executable), pinned) == executable
    executable.write_bytes(b"\x7fELFchanged")
    with pytest.raises(UnsafeOwnership, match="bytes changed"):
        require_approved_executable(str(executable), pinned)


def test_staged_model_rechecked_against_signed_bytes(tmp_path, monkeypatch):
    from client.workload_identity import inspect_model_path
    stage = tmp_path / "stage"
    models = stage / "models"
    models.mkdir(parents=True)
    model = models / "selected.gguf"
    model.write_bytes(b"approved model")
    monkeypatch.setattr(Path, "lstat", lambda _path: SimpleNamespace(
        st_uid=0, st_mode=stat.S_IFREG | 0o755))
    pinned = {str(model): sha256_file(model)}
    mountpoint = inspect_model_path(str(model)).mountpoint
    assert require_approved_model(str(model), mountpoint, pinned, stage) == model
    model.write_bytes(b"changed model")
    with pytest.raises(UnsafeOwnership, match="bytes changed"):
        require_approved_model(str(model), mountpoint, pinned, stage)


@pytest.mark.parametrize("rise_mb,exit_code,return_offset_mb,expected", [
    (128, 0, 0, None),
    (0, 0, 0, "measurably rise"),
    (300, 0, 0, "exceeded approved pressure bound"),
    (128, 1, 0, "exited 1"),
    (128, 0, 128, "return near baseline"),
    (128, 0, -128, "return near baseline"),
])
def test_pressure_needs_selected_vram_rise_clean_exit_and_return(
    tmp_path, monkeypatch, rise_mb, exit_code, return_offset_mb, expected,
):
    import tools.physical_linux_matrix as physical
    baseline = 41 * 1024**2
    def status(used, holding=False):
        return {"eviction_guard": {"gpus": {"0000:c7:00.0": {
            "gtt_total_bytes": 32 * 1024**3, "vram_used_bytes": used,
            "holding": holding}}}}
    class Process:
        pid = 123456
        def __init__(self): self.polls = 0
        def poll(self):
            self.polls += 1
            return None if self.polls < 3 else exit_code
        def wait(self, timeout): return exit_code
    backend = LinuxBackend(tmp_path, tmp_path, runtime_root=tmp_path / "runtime")
    monkeypatch.setattr(backend, "verify_executable", lambda _command: None)
    samples = iter((status(baseline), status(baseline + rise_mb * 1024**2, True),
                    status(baseline + rise_mb * 1024**2, True)))
    backend.rpc = lambda _method, _params: next(samples, status(
        baseline + return_offset_mb * 1024**2))
    monkeypatch.setattr(physical.subprocess, "Popen", lambda *_args, **_kwargs: Process())
    monkeypatch.setattr(physical.time, "sleep", lambda _seconds: None)
    ticks = iter(range(1000))
    monkeypatch.setattr(physical.time, "monotonic", lambda: float(next(ticks)))
    selected = spec_dict()
    selected["pressure_command"][0] = str(tmp_path / "tools" / "vram-pressure")
    workload = WorkloadSpec.from_dict(selected)
    if expected:
        with pytest.raises(CaseFailure, match=expected):
            backend.run_pressure(workload)
    else:
        result = backend.run_pressure(workload)
        assert result["vram_rise_bytes"] == 128 * 1024**2
        assert result["helper_exit_code"] == 0
        assert result["after"]["eviction_guard"]["gpus"]["0000:c7:00.0"]["vram_used_bytes"] == baseline


def test_selected_server_lifecycle_drops_privilege_and_stops_group(tmp_path, monkeypatch):
    import client.discovery
    import client.models
    import tools.physical_linux_matrix as physical
    data = spec_dict()
    data["server_command"] = ["/usr/bin/selected-model-server", "--model", data["model_path"]]
    data["server_environment"] = {"MESA_VK_DEVICE_SELECT": "1002:7551!"}
    workload = WorkloadSpec.from_dict(data)
    monkeypatch.setattr(client.discovery, "scan_listening_sockets",
                        lambda: SimpleNamespace(endpoints=()))
    class Scanner:
        def __init__(self, **_kwargs): pass
        def scan(self):
            server = SimpleNamespace(base_url=workload.endpoint, reachable=True,
                                     model_ids=(workload.model_id,))
            return SimpleNamespace(model_servers=(server,))
    monkeypatch.setattr(client.models, "ModelServerScanner", Scanner)
    events = []
    class Process:
        pid = 123456
        returncode = 0
        alive = True
        def poll(self): return None if self.alive else self.returncode
        def wait(self, timeout): self.alive = False
    process = Process()
    monkeypatch.setattr(physical.subprocess, "Popen", lambda argv, **kwargs:
                        events.append((tuple(argv), kwargs)) or process)
    monkeypatch.setattr(physical.os, "killpg", lambda pid, sig: events.append((pid, sig)))
    monkeypatch.setenv("LD_PRELOAD", "/tmp/unapproved.so")
    backend = LinuxBackend(tmp_path, tmp_path, runtime_root=tmp_path / "runtime")
    monkeypatch.setattr(backend, "verify_executable", lambda _command: None)
    backend.root.mkdir(parents=True)
    backend.ensure_server(workload)
    assert events[0][1]["user"] == 1000
    assert events[0][1]["group"] == 1000
    assert events[0][1]["extra_groups"] == []
    assert events[0][1]["env"]["MESA_VK_DEVICE_SELECT"] == "1002:7551!"
    assert "LD_PRELOAD" not in events[0][1]["env"]
    backend.stop_server()
    assert events[-1] == (process.pid, signal.SIGTERM)

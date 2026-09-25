"""Runs client.cli.main() in-process against a live `tunerd --mock` (on a
tmp UNIX socket) and asserts stdout/stderr and exit codes, per docs/
BUILDER-RULES.md; also checks the exit-code-2 "cannot connect" path with
its launch hint, entirely without a daemon.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
from dataclasses import dataclass

import pytest

from client import cli
from client.campaign import CampaignRecord, CampaignSample, CampaignSpec, RestoreOutcome, finalise_campaign, save_campaign
from client.optimization import baseline_from_campaign
from client.regression import save_baseline
from daemon.drivers import select_driver
from daemon.ipc_server import IpcServer
from daemon.state import DaemonState
from daemon.watchdog import Watchdog
from client.discovery import ListeningEndpoint
from client.models import DiscoveredServer, KIND_LLAMA_CPP, ScanResult, SOURCE_LISTENING
from client.workload_identity import (
    GpuCorrelation,
    ModelFileEvidence,
    WorkloadIdentity,
)
from shared.evidence import EvidenceDatum
from shared.protocol import ERROR_INCOMPATIBLE_PROTOCOL, JsonRpcError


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


async def _run_cli(argv: list[str], capsys) -> int:
    parser = cli.build_parser()
    args = parser.parse_args(argv)
    return await cli._run(args)


@dataclass
class _StaticScanner:
    result: ScanResult

    def scan(self) -> ScanResult:
        return self.result


def _discovered_server(endpoint: str = "http://127.0.0.1:1248") -> DiscoveredServer:
    return DiscoveredServer(
        base_url=endpoint,
        source=SOURCE_LISTENING,
        kind=KIND_LLAMA_CPP,
        reachable=True,
        role="router",
        build="test",
        model_ids=("test-model",),
        n_ctx=8192,
        slots_total=1,
        slots_busy=0,
        note=None,
    )


def _discovered_identity(endpoint: str = "http://127.0.0.1:1248") -> WorkloadIdentity:
    return WorkloadIdentity(
        endpoint=endpoint,
        adapter=f"llama.cpp:{endpoint}",
        server_kind="llama.cpp",
        model_ids=("test-model",),
        context=EvidenceDatum.available(8192, source="server", at=12.0),
        slots=EvidenceDatum.available(1, source="server", at=12.0),
        process=EvidenceDatum.unavailable(source="procfs", reason="test process unavailable", at=12.0),
        gpu=GpuCorrelation(gpu="GPU 0", confidence="inferred", reason="only reported GPU is not a verified process link"),
        model_file=ModelFileEvidence(path=None, state="unavailable", mountpoint=None, reason="model path unavailable"),
        observed_at=12.0,
    )


def _two_gpu_status() -> dict:
    return {
        "eviction_guard": {
            "margin": 0.9,
            "gpus": {
                "GPU 0": {"vram_used_bytes": 1, "gtt_total_bytes": 10},
                "GPU 1": {"vram_used_bytes": 1, "gtt_total_bytes": 10},
            },
        }
    }


@pytest.mark.asyncio
async def test_workload_discover_json_keeps_correlation_reason(daemon_env, capsys, monkeypatch):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    discovered = _discovered_server()
    identity = _discovered_identity()
    result = ScanResult(1, 1, (discovered,), (), True, None)
    monkeypatch.setattr(cli, "ModelServerScanner", lambda: _StaticScanner(result))
    monkeypatch.setattr(cli, "build_workload_identity", lambda *args, **kwargs: identity)

    code = await _run_cli(["--socket", socket_path, "--json", "workload", "discover"], capsys)

    assert code == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["gpu"]["confidence"] == "inferred"
    assert payload[0]["gpu"]["reason"]


@pytest.mark.asyncio
async def test_workload_inspect_human_output_includes_evidence_fields(daemon_env, capsys, monkeypatch):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    discovered = _discovered_server()
    identity = _discovered_identity()
    result = ScanResult(1, 1, (discovered,), (), True, None)
    monkeypatch.setattr(cli, "ModelServerScanner", lambda: _StaticScanner(result))
    monkeypatch.setattr(cli, "build_workload_identity", lambda *args, **kwargs: identity)

    code = await _run_cli(["--socket", socket_path, "workload", "inspect", identity.endpoint], capsys)

    assert code == cli.EXIT_OK
    output = capsys.readouterr().out
    for label in ("value:", "availability:", "source:", "observed_at:", "reason:"):
        assert label in output


@pytest.mark.asyncio
async def test_workload_headroom_requires_explicit_gpu_when_multiple_exist(daemon_env, capsys, monkeypatch):
    server, driver, socket_path, gpu_ids, stopped = daemon_env

    async def status(*args, **kwargs):
        return _two_gpu_status()

    monkeypatch.setattr(cli, "_daemon_status", status)
    code = await _run_cli(["--socket", socket_path, "workload", "headroom"], capsys)

    assert code == cli.EXIT_CANNOT_CONNECT
    assert "choose --gpu" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_status_human_output(daemon_env, capsys):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    code = await _run_cli(["--socket", socket_path, "status"], capsys)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert "driver:" in out
    assert "mock" in out


@pytest.mark.asyncio
async def test_windows_status_labels_beta_support(daemon_env, capsys, monkeypatch):
    original_connect = cli._connect

    async def windows_connect(args):
        client = await original_connect(args)
        client.last_daemon_info.platform = "windows"
        return client

    monkeypatch.setattr(cli, "_connect", windows_connect)
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    code = await _run_cli(["--socket", socket_path, "status"], capsys)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert "Windows beta" in out


@pytest.mark.asyncio
async def test_status_json_output(daemon_env, capsys):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    code = await _run_cli(["--socket", socket_path, "--json", "status"], capsys)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    parsed = json.loads(out)
    assert parsed["driver"] == "mock"


@pytest.mark.asyncio
async def test_cli_reports_protocol_mismatch_instead_of_launch_hint(capsys, monkeypatch):
    async def incompatible(_args):
        raise JsonRpcError(ERROR_INCOMPATIBLE_PROTOCOL, "client protocol 2.0 is incompatible with daemon protocol 1.0")

    monkeypatch.setattr(cli, "_connect", incompatible)
    code = await _run_cli(["status"], capsys)
    error = capsys.readouterr().err
    assert code == cli.EXIT_CANNOT_CONNECT
    assert "IncompatibleProtocol" in error
    assert "Launch it" not in error


@pytest.mark.asyncio
async def test_gpus_list(daemon_env, capsys):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    code = await _run_cli(["--socket", socket_path, "gpus"], capsys)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    for gpu in gpu_ids:
        assert gpu in out


@pytest.mark.asyncio
async def test_gpus_show_unsupported_operation_reason(daemon_env, capsys):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    driver.get_capabilities = lambda gpu: {"fan": {"supported": False, "reason": "ADLX fan API unavailable"}}
    code = await _run_cli(["--socket", socket_path, "gpus"], capsys)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert "fan: unsupported by connected daemon (ADLX fan API unavailable)" in out


@pytest.mark.asyncio
async def test_gpus_show_driver_binding_reason_when_discovery_empty(daemon_env, capsys):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    driver.list_gpus = lambda: []
    driver.binding_capability = lambda: type("Binding", (), {"supported": False, "reason": "amdadlx64.dll missing"})()
    code = await _run_cli(["--socket", socket_path, "gpus"], capsys)
    assert code == cli.EXIT_OK
    assert "unsupported by connected daemon (amdadlx64.dll missing)" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_cli_refuses_unsupported_fan_mutation_with_reason(daemon_env, capsys):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    driver.get_capabilities = lambda gpu: {"fan": {"supported": False, "reason": "ADLX fan API unavailable"}}
    code = await _run_cli(["--socket", socket_path, "--gpu", gpu_ids[0], "set", "fan-mode", "auto"], capsys)
    assert code == cli.EXIT_ERROR
    assert "unsupported by connected daemon" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_headroom_reports_missing_daemon_capability(capsys):
    class OldDaemon:
        def supports(self, name: str, min_version: int = 1) -> bool:
            return False

        async def request(self, method: str, params=None):
            return {"gpus": []}

    args = cli.build_parser().parse_args(["workload", "headroom"])
    code = await cli._cmd_workload(OldDaemon(), args)
    assert code == cli.EXIT_ERROR
    assert "unsupported by connected daemon" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_telemetry_single_sample(daemon_env, capsys):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    code = await _run_cli(["--socket", socket_path, "--gpu", gpu_ids[0], "telemetry"], capsys)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert "awake=" in out


@pytest.mark.asyncio
async def test_set_voltage_offset_and_read_back(daemon_env, capsys):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    code = await _run_cli(
        ["--socket", socket_path, "--gpu", gpu_ids[0], "--json", "set", "voltage-offset", "-50"], capsys
    )
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    state = json.loads(out)
    assert state["voltage_offset_mv"] == -50


@pytest.mark.asyncio
async def test_set_voltage_offset_out_of_range_exit_1(daemon_env, capsys):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    code = await _run_cli(["--socket", socket_path, "--gpu", gpu_ids[0], "set", "voltage-offset", "9999"], capsys)
    captured = capsys.readouterr()
    assert code == cli.EXIT_ERROR
    assert "OutOfRange" in captured.err


@pytest.mark.asyncio
async def test_fan_curve_set_and_show(daemon_env, capsys):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    gpu = gpu_ids[0]
    code = await _run_cli(["--socket", socket_path, "--gpu", gpu, "fan", "curve-set", "30:20,60:40,90:85"], capsys)
    capsys.readouterr()
    assert code == cli.EXIT_OK

    code2 = await _run_cli(["--socket", socket_path, "--gpu", gpu, "--json", "fan", "curve-show"], capsys)
    out = capsys.readouterr().out
    assert code2 == cli.EXIT_OK
    fan = json.loads(out)
    assert fan["mode"] == "curve"
    assert fan["curve"] == [[30.0, 20.0], [60.0, 40.0], [90.0, 85.0]]


@pytest.mark.asyncio
async def test_profile_list_apply_save_delete(daemon_env, capsys):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    gpu = gpu_ids[0]

    code = await _run_cli(["--socket", socket_path, "profile", "list"], capsys)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert "Efficiency" in out

    code = await _run_cli(["--socket", socket_path, "--gpu", gpu, "--json", "profile", "apply", "Efficiency"], capsys)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    state = json.loads(out)
    assert state["voltage_offset_mv"] == -100
    assert state["profile"] == "Efficiency"

    code = await _run_cli(["--socket", socket_path, "--gpu", gpu, "profile", "save", "MyProfile", "--description", "test"], capsys)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert "MyProfile" in out

    code = await _run_cli(["--socket", socket_path, "profile", "list"], capsys)
    out = capsys.readouterr().out
    assert "MyProfile" in out

    code = await _run_cli(["--socket", socket_path, "profile", "delete", "MyProfile"], capsys)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert "deleted" in out


@pytest.mark.asyncio
async def test_profile_export_import(daemon_env, capsys, tmp_path):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    export_path = str(tmp_path / "exported.json")

    code = await _run_cli(["--socket", socket_path, "profile", "export", "Balanced", export_path], capsys)
    capsys.readouterr()
    assert code == cli.EXIT_OK
    assert os.path.exists(export_path)

    with open(export_path) as f:
        data = json.load(f)
    data["name"] = "ImportedProfile"
    with open(export_path, "w") as f:
        json.dump(data, f)

    code = await _run_cli(["--socket", socket_path, "profile", "import", export_path], capsys)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert "ImportedProfile" in out

    code = await _run_cli(["--socket", socket_path, "profile", "list"], capsys)
    out = capsys.readouterr().out
    assert "ImportedProfile" in out


@pytest.mark.asyncio
async def test_daemon_status_alias(daemon_env, capsys):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    code = await _run_cli(["--socket", socket_path, "daemon", "status"], capsys)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert "driver:" in out


@pytest.mark.asyncio
async def test_daemon_shutdown(daemon_env, capsys):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    code = await _run_cli(["--socket", socket_path, "daemon", "shutdown"], capsys)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert "shutdown requested" in out
    await asyncio.wait_for(stopped.wait(), timeout=5.0)


@pytest.mark.asyncio
async def test_cannot_connect_exit_code_2_with_launch_hint(tmp_path, capsys):
    socket_path = str(tmp_path / "no-daemon-here.sock")
    code = await _run_cli(["--socket", socket_path], capsys) if False else None
    parser = cli.build_parser()
    args = parser.parse_args(["--socket", socket_path, "status"])
    code = await cli._run(args)
    captured = capsys.readouterr()
    assert code == cli.EXIT_CANNOT_CONNECT
    assert "cannot connect" in captured.err
    assert "daemon.tunerd" in captured.err


def _pin_asleep(driver, gpu: str):
    """Force the mock GPU into runtime-suspended and keep it there: pin the
    simulated load below the idle threshold so the driver's own `_step()`
    (called on every `get_state`/`set_*` round trip) does not wake it back up
    (the pattern tests/test_oc_sliders.py uses for the same reason)."""
    driver.set_test_load_override(gpu, 5.0)
    model = driver._model(gpu)
    model.awake = False
    model.last_active_ts = model.last_step_ts - 999.0
    return model


@pytest.mark.asyncio
async def test_set_power_cap_wakes_a_sleeping_card_and_says_so(daemon_env, capsys):
    """docs/PROTOCOL.md error 1005: the client offers "wake and apply", so a
    `set` on a runtime-suspended card succeeds, and the terminal says the
    daemon resumed the card rather than waking it silently."""
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    gpu = gpu_ids[0]
    model = _pin_asleep(driver, gpu)

    code = await _run_cli(["--socket", socket_path, "--gpu", gpu, "set", "power-cap", "200"], capsys)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert model.awake is True, "the daemon must have resumed the card"
    assert "was runtime-suspended" in out
    assert "200.0" in out


@pytest.mark.asyncio
async def test_set_power_cap_json_stays_parseable_when_it_wakes(daemon_env, capsys):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    gpu = gpu_ids[0]
    _pin_asleep(driver, gpu)

    code = await _run_cli(
        ["--socket", socket_path, "--gpu", gpu, "--json", "set", "power-cap", "200"], capsys
    )
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert json.loads(out)["power_cap_w"] == 200.0


@pytest.mark.asyncio
async def test_set_power_cap_no_wake_refuses_with_the_gpu_asleep_error(daemon_env, capsys):
    """`--no-wake` asks for the refusal instead, and the card stays down."""
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    gpu = gpu_ids[0]
    model = _pin_asleep(driver, gpu)

    code = await _run_cli(
        ["--socket", socket_path, "--gpu", gpu, "set", "power-cap", "200", "--no-wake"], capsys
    )
    captured = capsys.readouterr()
    assert code == cli.EXIT_ERROR
    assert "GpuAsleep" in captured.err
    assert model.awake is False, "a refused mutation must not wake the card"


def _saved_cli_campaign(tmp_path):
    record = CampaignRecord(
        schema_version=1,
        id="cli-campaign-1",
        spec=CampaignSpec("AI soak", 0.0, 1.0, 0.0, 1, False, 90.0),
        workload={"model_ids": ["model-a"], "source": "llama.cpp"},
        hardware={"gpu": "gpu-0"},
        driver={"name": "amdgpu"},
        profile_inputs={},
        randomized_order=(),
        seed=None,
        samples=(),
        errors=(),
        outcome="completed",
        restore=RestoreOutcome(True, True, "Before", None),
        started_at="2026-09-23T00:00:00Z",
        finished_at="2026-09-23T00:01:00Z",
        analysis={"reason": "No measured gain"},
    )
    return record, save_campaign(record, str(tmp_path))


def test_campaign_show_reads_saved_evidence_without_daemon(tmp_path, capsys):
    record, path = _saved_cli_campaign(tmp_path)

    code = cli.main(["--socket", str(tmp_path / "missing.sock"), "campaign", "show", path])

    captured = capsys.readouterr()
    assert code == cli.EXIT_OK
    assert captured.err == ""
    for fact in (record.id, "model-a", "completed", "No measured gain", "confirmed"):
        assert fact in captured.out


def test_campaign_show_prints_volatility_lines_from_reapply_history(tmp_path, capsys):
    record, path = _saved_cli_campaign(tmp_path)
    data = record.to_dict()
    data["analysis"]["reapply_history"] = [{
        "setting": "voltage_offset_mv", "value": -20,
        "at": 1758600000.0, "reason": "wake from D3cold",
    }]
    (tmp_path / "campaign.json").write_text(json.dumps(data))
    path = str(tmp_path / "campaign.json")

    code = cli.main(["campaign", "show", path])

    captured = capsys.readouterr()
    assert code == cli.EXIT_OK
    assert "volatility: Re-applied voltage_offset_mv (wake from D3cold)" in captured.out
    assert "does not survive D3cold" in captured.out


def test_campaign_show_says_volatility_unavailable_when_history_absent(tmp_path, capsys):
    _, path = _saved_cli_campaign(tmp_path)

    code = cli.main(["campaign", "show", path])

    captured = capsys.readouterr()
    assert code == cli.EXIT_OK
    assert "volatility: Re-apply history is unavailable" in captured.out


def test_campaign_show_json_is_canonical_record_without_daemon(tmp_path, capsys):
    record, path = _saved_cli_campaign(tmp_path)

    code = cli.main(["--json", "campaign", "show", path])

    assert code == cli.EXIT_OK
    assert json.loads(capsys.readouterr().out) == record.to_dict()


def test_campaign_report_writes_both_canonical_formats_without_daemon(tmp_path, capsys):
    record, path = _saved_cli_campaign(tmp_path)
    output = tmp_path / "reports"

    code = cli.main(["campaign", "report", path, "--out", str(output)])

    assert code == cli.EXIT_OK
    captured = capsys.readouterr()
    assert captured.err == ""
    markdown = output / "campaign-cli-campaign-1.md"
    html = output / "campaign-cli-campaign-1.html"
    assert str(markdown) in captured.out
    assert str(html) in captured.out
    assert record.id in markdown.read_text()
    assert record.id in html.read_text()
    assert "model-a" in markdown.read_text()
    assert "model-a" in html.read_text()


def test_campaign_show_missing_file_reports_error_without_daemon(tmp_path, capsys):
    code = cli.main(["campaign", "show", str(tmp_path / "missing.json")])

    assert code == cli.EXIT_ERROR
    assert "error:" in capsys.readouterr().err


def test_campaign_regression_without_adopted_baseline_is_not_comparable(tmp_path, capsys):
    _record, path = _saved_cli_campaign(tmp_path)

    code = cli.main(["--json", "campaign", "regression", path])

    assert code == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["label"] == "not-comparable"
    assert payload["verdict"]["compared"] is False
    assert "baseline" in payload["verdict"]["reason"].lower()


def test_campaign_regression_uses_adopted_baseline_without_daemon(tmp_path, capsys):
    original, _path = _saved_cli_campaign(tmp_path)
    samples = [
        CampaignSample(0, 0, 0, True, True, 100.0, 70.0, tokens_per_joule=4.0),
        CampaignSample(1, -20, 0, True, True, 100.0, 70.0, tokens_per_joule=5.0),
    ]
    record = finalise_campaign(CampaignRecord.from_dict({
        **original.to_dict(), "samples": [sample.to_dict() for sample in samples],
    }))
    path = save_campaign(record, str(tmp_path))
    baseline = baseline_from_campaign(record, recorded_at=1.0)
    assert baseline is not None
    save_baseline(baseline, str(tmp_path / "baselines"))

    code = cli.main(["--json", "campaign", "regression", path])

    assert code == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["label"] == "healthy"
    assert payload["verdict"]["compared"] is True


def test_campaign_show_prints_measured_volatile_settings(tmp_path, capsys):
    record, path = _saved_cli_campaign(tmp_path)

    code = cli.main(["campaign", "show", path])

    captured = capsys.readouterr()
    assert code == cli.EXIT_OK
    assert "volatile table: voltage_offset_mv lost-on-suspend" in captured.out
    assert "volatile table: power_cap_w lost-on-cold-boot" in captured.out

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

import pytest

from client import cli
from daemon.drivers import select_driver
from daemon.ipc_server import IpcServer
from daemon.state import DaemonState
from daemon.watchdog import Watchdog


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


@pytest.mark.asyncio
async def test_status_human_output(daemon_env, capsys):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    code = await _run_cli(["--socket", socket_path, "status"], capsys)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    assert "driver:" in out
    assert "mock" in out


@pytest.mark.asyncio
async def test_status_json_output(daemon_env, capsys):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    code = await _run_cli(["--socket", socket_path, "--json", "status"], capsys)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    parsed = json.loads(out)
    assert parsed["driver"] == "mock"


@pytest.mark.asyncio
async def test_gpus_list(daemon_env, capsys):
    server, driver, socket_path, gpu_ids, stopped = daemon_env
    code = await _run_cli(["--socket", socket_path, "gpus"], capsys)
    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    for gpu in gpu_ids:
        assert gpu in out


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

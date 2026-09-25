"""Tests for shared.protocol: method constants, dataclass round-trips,
error codes, framing, message helpers, and endpoint resolution."""

from __future__ import annotations

import json
import math
import os

import pytest

from shared import protocol as proto


# ---------------------------------------------------------------------------
# Method constants
# ---------------------------------------------------------------------------


def test_all_documented_request_methods_present():
    expected = {
        "hello", "list_gpus", "get_limits", "get_state", "get_telemetry",
        "subscribe", "unsubscribe", "set_power_cap", "set_voltage_offset",
        "set_clock_offset", "set_fan_mode", "set_fan_curve", "apply_profile",
        "reset_defaults", "list_profiles", "save_profile", "delete_profile",
        "set_auto_switch", "daemon_status", "shutdown", "mock_load",
    }
    assert proto.REQUEST_METHODS == expected
    assert proto.METHOD_HELLO == "hello"
    assert proto.METHOD_SHUTDOWN == "shutdown"


def test_all_documented_notification_methods_present():
    expected = {"telemetry", "state_changed", "watchdog", "daemon_log"}
    assert proto.NOTIFICATION_METHODS == expected
    assert proto.NOTIFY_TELEMETRY == "telemetry"


# ---------------------------------------------------------------------------
# Error codes
# ---------------------------------------------------------------------------


def test_error_code_table_matches_protocol_doc():
    assert proto.ERROR_METHOD_NOT_FOUND == -32601
    assert proto.ERROR_INVALID_PARAMS == -32602
    assert proto.ERROR_GPU_NOT_FOUND == 1001
    assert proto.ERROR_OUT_OF_RANGE == 1002
    assert proto.ERROR_UNSUPPORTED == 1003
    assert proto.ERROR_DRIVER_ERROR == 1004
    assert proto.ERROR_GPU_ASLEEP == 1005
    assert proto.ERROR_LOCKED == 1006
    assert proto.ERROR_UNAUTHORIZED == 1007
    for code, name in proto.ERROR_NAMES.items():
        assert isinstance(code, int)
        assert isinstance(name, str) and name


def test_json_rpc_error_round_trip_and_name():
    err = proto.JsonRpcError(proto.ERROR_OUT_OF_RANGE, "bad value", {"field": "x", "value": 1, "min": 0, "max": 10})
    d = err.to_dict()
    assert d == {"code": 1002, "message": "bad value", "data": {"field": "x", "value": 1, "min": 0, "max": 10}}
    back = proto.JsonRpcError.from_dict(d)
    assert back == err
    assert back.name == "OutOfRange"


def test_json_rpc_error_without_data_omits_data_key():
    err = proto.JsonRpcError(proto.ERROR_GPU_NOT_FOUND, "no such gpu")
    d = err.to_dict()
    assert "data" not in d
    back = proto.JsonRpcError.from_dict(d)
    assert back.data is None


def test_out_of_range_helper_shape():
    err = proto.JsonRpcError.out_of_range("voltage_offset_mv", -500, -300, 0)
    assert err.code == proto.ERROR_OUT_OF_RANGE
    assert err.data == {"field": "voltage_offset_mv", "value": -500, "min": -300, "max": 0}


# ---------------------------------------------------------------------------
# Framing
# ---------------------------------------------------------------------------


def test_encode_decode_round_trip():
    msg = proto.make_request(proto.METHOD_HELLO, {"client": "radeontune", "version": "0.1.0"}, id=1)
    data = proto.encode(msg)
    assert data.endswith(b"\n")
    assert data.count(b"\n") == 1
    decoded = proto.decode(data)
    assert decoded == msg


def test_decode_accepts_bytes_or_str_and_missing_trailing_newline():
    msg = {"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}
    line_bytes = json.dumps(msg).encode("utf-8")
    line_str = json.dumps(msg)
    assert proto.decode(line_bytes) == msg
    assert proto.decode(line_str) == msg


def test_decode_rejects_non_object_json():
    with pytest.raises(proto.FramingError):
        proto.decode(b"[1, 2, 3]\n")
    with pytest.raises(proto.FramingError):
        proto.decode(b'"just a string"\n')


def test_decode_rejects_invalid_json():
    with pytest.raises(proto.FramingError):
        proto.decode(b"{not json}\n")


def test_encode_rejects_oversized_message():
    huge = {"jsonrpc": "2.0", "id": 1, "result": {"blob": "x" * (proto.MAX_MESSAGE_BYTES + 10)}}
    with pytest.raises(proto.FramingError):
        proto.encode(huge)


def test_decode_rejects_oversized_line():
    huge_line = b'{"jsonrpc":"2.0","id":1,"result":"' + b"x" * proto.MAX_MESSAGE_BYTES + b'"}\n'
    with pytest.raises(proto.FramingError):
        proto.decode(huge_line)


def test_size_cap_is_one_mebibyte():
    assert proto.MAX_MESSAGE_BYTES == 1024 * 1024


# ---------------------------------------------------------------------------
# Message helpers
# ---------------------------------------------------------------------------


def test_make_request_shape_and_id_required():
    req = proto.make_request(proto.METHOD_GET_STATE, {"gpu": "gpu0"}, id=42)
    assert req == {"jsonrpc": "2.0", "method": "get_state", "params": {"gpu": "gpu0"}, "id": 42}
    with pytest.raises(ValueError):
        proto.make_request(proto.METHOD_GET_STATE, {}, id=None)


def test_make_request_defaults_params_to_empty_dict():
    req = proto.make_request(proto.METHOD_LIST_GPUS, None, id="abc")
    assert req["params"] == {}


def test_make_notification_has_no_id():
    note = proto.make_notification(proto.NOTIFY_TELEMETRY, {"gpu": "gpu0"})
    assert "id" not in note
    assert proto.is_notification(note)


def test_make_result_and_make_error():
    result = proto.make_result(1, {"connected": True})
    assert result == {"jsonrpc": "2.0", "id": 1, "result": {"connected": True}}
    assert not proto.is_error(result)

    err = proto.JsonRpcError.out_of_range("watts", 999, 50, 300)
    err_msg = proto.make_error(1, err)
    assert err_msg["error"]["code"] == 1002
    assert proto.is_error(err_msg)

    err_no_id = proto.make_error(None, err)
    assert err_no_id["id"] is None


def test_request_response_round_trip_through_wire():
    req = proto.make_request(proto.METHOD_SET_POWER_CAP, {"gpu": "gpu0", "watts": 200.0}, id=7)
    wire = proto.encode(req)
    back = proto.decode(wire)
    assert back == req

    result = proto.make_result(7, {"gpu": "gpu0"})
    wire2 = proto.encode(result)
    back2 = proto.decode(wire2)
    assert back2 == result


# ---------------------------------------------------------------------------
# Dataclass round-trips
# ---------------------------------------------------------------------------


def test_daemon_info_round_trip():
    info = proto.DaemonInfo(
        name="tunerd", version="0.1.0", platform="linux", mock=True,
        pid=1234, socket="/tmp/tunerd.sock", driver="mock",
    )
    d = info.to_dict()
    back = proto.DaemonInfo.from_dict(d)
    assert back == info
    with pytest.raises(ValueError):
        proto.DaemonInfo(name="x", version="1", platform="macos", mock=False, pid=1, socket="s", driver="d")


def test_hello_result_accepts_additive_1x_capabilities():
    result = proto.HelloResult.from_dict({
        "name": "tunerd", "version": "1.4.0", "protocol": "1.1",
        "capabilities": {"runtime_evidence": 1, "future_feature": 2},
    })
    assert result.protocol_major == 1
    assert result.supports("runtime_evidence")
    assert result.supports("future_feature", min_version=2)
    assert not result.supports("future_feature", min_version=3)
    assert result.to_dict()["capabilities"]["future_feature"] == 2


def test_hello_result_defaults_for_legacy_daemon():
    result = proto.HelloResult.from_dict({"name": "tunerd", "version": "0.1.0"})
    assert result.protocol == proto.PROTOCOL_VERSION
    assert result.capabilities == {}
    assert not result.supports("runtime_evidence")


def test_hello_result_rejects_malformed_capability_version():
    with pytest.raises((TypeError, ValueError)):
        proto.HelloResult.from_dict({"name": "tunerd", "version": "1.0", "capabilities": {"runtime_evidence": True}})


def test_gpu_info_round_trip():
    supports = proto.GpuSupports(power_cap=True, voltage_offset=True, clock_offset=True, fan_control=True, runtime_pm=True)
    gpu = proto.GpuInfo(
        id="0000:03:00.0", name="Radeon RX 9700", vendor_id="1002", device_id="7550",
        subsystem=None, bus="0000:03:00.0", driver="amdgpu", vram_mb=16384, supports=supports,
    )
    d = gpu.to_dict()
    assert d["supports"] == supports.to_dict()
    back = proto.GpuInfo.from_dict(d)
    assert back == gpu


def test_gpu_info_optional_operation_capabilities():
    supports = proto.GpuSupports(True, False, False, False, False)
    gpu = proto.GpuInfo("gpu0", "AMD", "1002", "1234", None, None, "adlx", None, supports,
                        capabilities={"fan": {"supported": False, "reason": "ADLX fan API unavailable"}})
    assert proto.GpuInfo.from_dict(gpu.to_dict()) == gpu
    legacy = gpu.to_dict()
    legacy.pop("capabilities")
    assert proto.GpuInfo.from_dict(legacy).capabilities == {}


def test_limits_round_trip_with_optional_clock_offset():
    limits = proto.Limits(
        gpu="gpu0",
        power_cap_w=proto.Range(min=50, max=300, default=250),
        voltage_offset_mv=proto.Range(min=-300, max=0),
        clock_offset_mhz=None,
        fan_pwm_pct=proto.Range(min=0, max=100),
        temp_c=proto.TempLimits(max_safe=90, emergency=95),
    )
    d = limits.to_dict()
    assert d["clock_offset_mhz"] is None
    back = proto.Limits.from_dict(d)
    assert back == limits


def test_gpu_state_round_trip():
    state = proto.GpuState(
        gpu="gpu0", power_cap_w=250.0, voltage_offset_mv=-50, clock_offset_mhz=25,
        fan=proto.FanState(mode="curve", pwm_pct=None, curve=[[30, 20], [90, 85]]),
        profile="Balanced", runtime_pm=proto.RuntimePmState(status="active", control="auto"),
        stock=False, ts=1700000000.0,
    )
    d = state.to_dict()
    back = proto.GpuState.from_dict(d)
    assert back == state
    # curve preserved as list-of-lists (not tuples) through JSON
    wire = json.loads(json.dumps(d))
    back2 = proto.GpuState.from_dict(wire)
    assert back2 == state


def test_gpu_state_carries_its_read_back_stamp_round_trip():
    """`verified_at` (docs/PROTOCOL.md): the moment the daemon read the tunables
    back. Present when it was read, null when it was not, and absent from an
    older payload without breaking the parse."""
    stamp = "2026-09-13T09:15:04"
    state = proto.GpuState(
        gpu="gpu0", power_cap_w=250.0, voltage_offset_mv=-50, clock_offset_mhz=25,
        fan=proto.FanState(mode="curve", pwm_pct=None, curve=[[30, 20], [90, 85]]),
        profile=None, runtime_pm=proto.RuntimePmState(status="active", control="auto"),
        stock=False, ts=1700000000.0, verified_at=stamp,
    )
    d = state.to_dict()
    assert d["verified_at"] == stamp
    assert proto.GpuState.from_dict(json.loads(json.dumps(d))) == state

    # A daemon that predates the field (or a suspended read with no stamp at
    # all) still parses: the key's absence means "not reported".
    legacy = dict(d)
    legacy.pop("verified_at")
    parsed = proto.GpuState.from_dict(legacy)
    assert parsed.verified_at is None
    assert parsed.power_cap_w == state.power_cap_w


def test_fan_state_rejects_bad_mode():
    with pytest.raises(ValueError):
        proto.FanState(mode="turbo", pwm_pct=50, curve=None)


def test_telemetry_sample_round_trip():
    sample = proto.TelemetrySample(
        gpu="gpu0", ts=1700000000.5, awake=True,
        temp_c=proto.TempSample(junction=72.5, edge=65.0, memory=68.0),
        power_w=180.2, fan_rpm=1800.0, fan_pwm_pct=55.0,
        clock_mhz=proto.ClockSample(gfx=2400.0, mem=1200.0),
        busy_pct=87.0, vram_used_mb=4096.0, voltage_mv=950.0,
    )
    d = sample.to_dict()
    back = proto.TelemetrySample.from_dict(d)
    assert back == sample


def test_telemetry_sample_asleep_has_nulls():
    sample = proto.TelemetrySample(
        gpu="gpu0", ts=1700000000.5, awake=False,
        temp_c=proto.TempSample(junction=None, edge=None, memory=None),
        power_w=None, fan_rpm=None, fan_pwm_pct=None,
        clock_mhz=proto.ClockSample(gfx=None, mem=None),
        busy_pct=None, vram_used_mb=None, voltage_mv=None,
    )
    d = sample.to_dict()
    back = proto.TelemetrySample.from_dict(d)
    assert back == sample
    assert back.awake is False


def test_telemetry_sample_carries_who_is_driving_the_fan():
    """`fan_control` is additive and optional: it round-trips, an absent key
    means the daemon said nothing (None), and a value this client does not
    know degrades to None rather than failing the whole sample."""
    sample = proto.TelemetrySample(
        gpu="gpu0", ts=1700000000.5, awake=True,
        temp_c=proto.TempSample(junction=72.5, edge=65.0, memory=68.0),
        power_w=180.2, fan_rpm=1800.0, fan_pwm_pct=55.0,
        clock_mhz=proto.ClockSample(gfx=2400.0, mem=1200.0),
        busy_pct=87.0, vram_used_mb=4096.0, voltage_mv=950.0,
        fan_control=proto.FAN_CONTROL_CURVE,
    )
    back = proto.TelemetrySample.from_dict(sample.to_dict())
    assert back.fan_control == proto.FAN_CONTROL_CURVE
    assert back == sample

    partial = sample.to_dict()
    del partial["fan_control"]
    assert proto.TelemetrySample.from_dict(partial).fan_control is None

    unknown = sample.to_dict()
    unknown["fan_control"] = "radiator"
    assert proto.TelemetrySample.from_dict(unknown).fan_control is None

    with pytest.raises(ValueError):
        proto.TelemetrySample(
            gpu="gpu0", ts=1.0, awake=True,
            temp_c=proto.TempSample(junction=None, edge=None, memory=None),
            power_w=None, fan_rpm=None, fan_pwm_pct=None,
            clock_mhz=proto.ClockSample(gfx=None, mem=None),
            busy_pct=None, vram_used_mb=None, voltage_mv=None,
            fan_control="radiator",
        )


def test_profile_round_trip():
    profile = proto.Profile(
        name="Balanced", description="desc", power_cap_w=220.0, voltage_offset_mv=-50,
        clock_offset_mhz=0, fan=proto.FanState(mode="curve", pwm_pct=None, curve=[[30, 25], [90, 85]]),
        created="2026-01-01T00:00:00+00:00", source="builtin",
    )
    d = profile.to_dict()
    back = proto.Profile.from_dict(d)
    assert back == profile


def test_profile_rejects_empty_name_and_bad_source():
    with pytest.raises(ValueError):
        proto.Profile(name="", description="", power_cap_w=None, voltage_offset_mv=None,
                       clock_offset_mhz=None, fan=None, created="now", source="builtin")
    with pytest.raises(ValueError):
        proto.Profile(name="X", description="", power_cap_w=None, voltage_offset_mv=None,
                       clock_offset_mhz=None, fan=None, created="now", source="magic")


def test_auto_switch_rule_round_trip():
    rule = proto.AutoSwitchRule(process="game.exe", profile="Performance", enabled=True)
    d = rule.to_dict()
    back = proto.AutoSwitchRule.from_dict(d)
    assert back == rule


def test_daemon_status_round_trip():
    state = proto.GpuState(
        gpu="gpu0", power_cap_w=250.0, voltage_offset_mv=0, clock_offset_mhz=None,
        fan=proto.FanState(mode="auto", pwm_pct=None, curve=None), profile=None,
        runtime_pm=proto.RuntimePmState(status="active", control=None), stock=True, ts=1.0,
    )
    status = proto.DaemonStatus(
        uptime_s=3600.0, connections=2, driver="mock", gpus=["gpu0"],
        watchdog=proto.WatchdogState(armed=True, last_event=None),
        applied={"gpu0": state},
    )
    d = status.to_dict()
    back = proto.DaemonStatus.from_dict(d)
    assert back == status
    # survives an actual JSON round trip too (dict keys must stay strings)
    wire = json.loads(json.dumps(d))
    back2 = proto.DaemonStatus.from_dict(wire)
    assert back2 == status


def test_old_daemon_status_without_runtime_evidence_still_parses():
    state = proto.GpuState(
        gpu="gpu0", power_cap_w=250.0, voltage_offset_mv=0, clock_offset_mhz=None,
        fan=proto.FanState(mode="auto", pwm_pct=None, curve=None), profile=None,
        runtime_pm=proto.RuntimePmState(status="active", control=None), stock=True, ts=1.0,
    )
    legacy = {
        "uptime_s": 1.0, "connections": 0, "driver": "mock", "gpus": ["gpu0"],
        "watchdog": {"armed": False, "last_event": None},
        "applied": {"gpu0": state.to_dict()},
    }
    assert proto.DaemonStatus.from_dict(legacy).runtime_evidence == {}


def test_runtime_evidence_preserves_partial_zero_and_stale_memory_round_trip():
    partial = proto.RuntimeEvidence.from_dict({
        "memory": {"value": 0, "availability": "partial", "reason": "one fdinfo unreadable", "observed_at": 12.0, "source": "procfs"},
        "guard_ready": True, "guard_coverage": "partial", "held_awake_reason": None,
        "reapply_history": [], "confirmed_at": None,
    })
    assert partial.memory.value == 0
    assert partial.memory.availability == "partial"
    stale = proto.RuntimeEvidence.from_dict({
        "memory": {"value": 17, "availability": "stale", "reason": "card is suspended", "observed_at": 9.0, "source": "watchdog cache"},
        "guard_ready": False, "guard_coverage": "unavailable", "held_awake_reason": "guard hold",
        "reapply_history": [{"setting": "voltage", "value": -50, "at": 4.0, "reason": "wake"}], "confirmed_at": 3.0,
    })
    assert proto.RuntimeEvidence.from_dict(stale.to_dict()) == stale


@pytest.mark.parametrize("history,confirmed_at", [
    ("not a history", None),
    ({"setting": "voltage"}, None),
    ([{"setting": "voltage", "value": -50, "at": "soon", "reason": "wake"}], None),
    ([{"setting": "voltage", "value": -50, "at": 1.0, "reason": "wake"}], True),
    ([{"setting": "voltage", "value": -50, "at": 1.0, "reason": "wake"}], math.inf),
])
def test_runtime_evidence_rejects_malformed_history_and_confirmed_timestamp(history, confirmed_at):
    payload = {
        "memory": {"value": 1, "availability": "available", "reason": None, "observed_at": 1.0, "source": "cache"},
        "guard_ready": True, "guard_coverage": "complete", "held_awake_reason": None,
        "reapply_history": history, "confirmed_at": confirmed_at,
    }
    with pytest.raises((TypeError, ValueError)):
        proto.RuntimeEvidence.from_dict(payload)


def test_dataclass_from_dict_missing_keys_raises():
    with pytest.raises(ValueError):
        proto.GpuSupports.from_dict({"power_cap": True})


# ---------------------------------------------------------------------------
# Endpoint resolution
# ---------------------------------------------------------------------------


def test_resolve_endpoint_linux_mock_uses_xdg_runtime_dir(monkeypatch):
    monkeypatch.setattr(proto, "_current_platform", lambda: "linux")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    ep = proto.resolve_endpoint(mock=True)
    assert ep == "/run/user/1000/tunerd.sock"


def test_resolve_endpoint_linux_mock_falls_back_to_tmp(monkeypatch):
    monkeypatch.setattr(proto, "_current_platform", lambda: "linux")
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    ep = proto.resolve_endpoint(mock=True)
    assert ep.endswith("tunerd.sock")
    assert "tunerd-" in ep


def test_resolve_endpoint_linux_production():
    ep = proto.resolve_endpoint(mock=False) if os.name != "nt" else None
    # production endpoint is fixed regardless of environment
    import shared.protocol as p
    assert p.resolve_endpoint(mock=False).startswith("/run/tunerd/") or p.resolve_endpoint(mock=False).startswith("\\\\.\\pipe\\")


def test_resolve_endpoint_windows_mock_and_production(monkeypatch):
    monkeypatch.setattr(proto, "_current_platform", lambda: "windows")
    monkeypatch.setenv("USERNAME", "alice")
    assert proto.resolve_endpoint(mock=True) == r"\\.\pipe\tunerd-alice"
    assert proto.resolve_endpoint(mock=False) == r"\\.\pipe\tunerd"

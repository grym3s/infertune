"""Tests for client.volatility (the measured volatility table and the
re-apply event model) and for the bounded re-apply history that
daemon/state.py persists alongside the applied state.
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from client.volatility import (
    LOST_ON_COLD_BOOT,
    LOST_ON_SUSPEND,
    SURVIVES_SUSPEND,
    VOLATILITY,
    ReapplyEvent,
    describe,
    parse_reapply_events,
    summarise_reapplies,
    volatile_settings,
)
from daemon.state import MAX_REAPPLY_HISTORY, STATE_FILENAME, DaemonState
from shared.schema import UnsupportedSchemaVersion
from shared.protocol import FanState, GpuState, RuntimePmState

NOW = 10_000.0


def _event(setting: str, at: float, *, value: object = 1, reason: str = "wake from D3cold") -> ReapplyEvent:
    return ReapplyEvent(setting=setting, value=value, at=at, reason=reason)


def _gpu_state(gpu: str = "0000:03:00.0") -> GpuState:
    return GpuState(
        gpu=gpu,
        power_cap_w=210.0,
        voltage_offset_mv=-50,
        clock_offset_mhz=0,
        fan=FanState(mode="auto", pwm_pct=None, curve=None),
        profile=None,
        runtime_pm=RuntimePmState(status="active", control="auto"),
        stock=False,
        ts=123.0,
    )


# ---------------------------------------------------------------------------
# The volatility table
# ---------------------------------------------------------------------------


def test_voltage_offset_is_lost_on_suspend():
    v = describe("voltage_offset_mv")
    assert v.behaviour == LOST_ON_SUSPEND
    assert v.behaviour == VOLATILITY["voltage_offset_mv"].behaviour
    assert "D3cold" in v.explanation


def test_power_cap_is_lost_on_cold_boot_only():
    v = describe("power_cap_w")
    assert v.behaviour == LOST_ON_COLD_BOOT
    assert v.behaviour != LOST_ON_SUSPEND
    assert "cold boot" in v.explanation


def test_fan_mode_and_curve_are_lost_on_suspend():
    for setting in ("fan_mode", "fan_curve"):
        assert describe(setting).behaviour == LOST_ON_SUSPEND


def test_describe_unknown_setting_does_not_raise_and_says_uncharacterised():
    v = describe("no_such_setting")
    assert v.setting == "no_such_setting"
    assert v.behaviour in (SURVIVES_SUSPEND, LOST_ON_SUSPEND, LOST_ON_COLD_BOOT)
    lowered = v.explanation.lower()
    assert "not char" in lowered
    assert v.explanation.strip()


def test_every_table_entry_has_a_behaviour_and_a_readable_explanation():
    for setting, v in VOLATILITY.items():
        assert v.setting == setting
        assert v.behaviour in (SURVIVES_SUSPEND, LOST_ON_SUSPEND, LOST_ON_COLD_BOOT)
        assert isinstance(v.explanation, str) and v.explanation.strip()


def test_volatile_settings_contains_the_documented_settings():
    settings = volatile_settings()
    assert isinstance(settings, tuple)
    for documented in ("voltage_offset_mv", "power_cap_w", "fan_mode", "fan_curve"):
        assert documented in settings
    # A setting known to survive is never reported as volatile.
    for setting in settings:
        assert describe(setting).behaviour != SURVIVES_SUSPEND


# ---------------------------------------------------------------------------
# parse_reapply_events
# ---------------------------------------------------------------------------


def test_parse_good_list_preserves_order_and_fields():
    raw = [
        {"setting": "voltage_offset_mv", "value": -50, "at": 1.0, "reason": "wake from D3cold"},
        {"setting": "fan_curve", "value": [[30, 20], [90, 85]], "at": 2.5, "reason": "wake from D3cold"},
    ]
    events = parse_reapply_events(raw)
    assert events == [
        ReapplyEvent("voltage_offset_mv", -50, 1.0, "wake from D3cold"),
        ReapplyEvent("fan_curve", [[30, 20], [90, 85]], 2.5, "wake from D3cold"),
    ]
    assert events[0].at == 1.0


def test_parse_empty_list_is_empty():
    assert parse_reapply_events([]) == []


@pytest.mark.parametrize(
    "raw",
    [None, {}, "not a list", 5, 1.5],
)
def test_parse_non_list_input_is_empty(raw):
    assert parse_reapply_events(raw) == []


def test_parse_frozen_record_tuple_parses_like_its_json_twin():
    entry = {"setting": "voltage_offset_mv", "value": -20, "at": 1.0, "reason": "wake from D3cold"}
    assert parse_reapply_events((entry,)) == parse_reapply_events([entry])
    assert len(parse_reapply_events((entry,))) == 1


def test_parse_skips_non_dict_entries():
    raw = [
        "nope",
        5,
        None,
        {"setting": "voltage_offset_mv", "value": -50, "at": 1.0, "reason": "wake from D3cold"},
    ]
    events = parse_reapply_events(raw)
    assert [e.setting for e in events] == ["voltage_offset_mv"]


def test_parse_skips_entries_missing_required_keys():
    raw = [
        {"value": 1, "at": 1.0, "reason": "r"},  # no setting
        {"setting": "a", "at": 1.0, "reason": "r"},  # no value
        {"setting": "a", "value": 1, "reason": "r"},  # no at
        {"setting": "a", "value": 1, "at": 1.0},  # no reason
    ]
    assert parse_reapply_events(raw) == []


def test_parse_skips_bad_timestamps():
    raw = [
        {"setting": "a", "value": 1, "at": "soon", "reason": "r"},
        {"setting": "a", "value": 1, "at": True, "reason": "r"},
        {"setting": "a", "value": 1, "at": None, "reason": "r"},
        {"setting": "a", "value": 1, "at": float("nan"), "reason": "r"},
    ]
    assert parse_reapply_events(raw) == []


def test_parse_skips_empty_setting_or_reason():
    raw = [
        {"setting": "", "value": 1, "at": 1.0, "reason": "r"},
        {"setting": "a", "value": 1, "at": 1.0, "reason": ""},
    ]
    assert parse_reapply_events(raw) == []


def test_parse_keeps_a_present_null_value_as_unknown():
    raw = [{"setting": "clock_offset_mhz", "value": None, "at": 3.0, "reason": "value unknown"}]
    events = parse_reapply_events(raw)
    assert len(events) == 1
    assert events[0].value is None


# ---------------------------------------------------------------------------
# ReapplyEvent.age_seconds
# ---------------------------------------------------------------------------


def test_age_seconds_after_the_event():
    event = _event("voltage_offset_mv", at=NOW - 30)
    assert event.age_seconds(NOW) == 30.0


def test_age_seconds_before_the_event_is_negative():
    event = _event("voltage_offset_mv", at=NOW + 5)
    assert event.age_seconds(NOW) == -5.0


def test_age_seconds_at_the_event_is_zero():
    event = _event("voltage_offset_mv", at=NOW)
    assert event.age_seconds(NOW) == 0.0


def test_reapply_event_is_immutable():
    event = _event("voltage_offset_mv", at=NOW)
    with pytest.raises(dataclasses.FrozenInstanceError):
        event.setting = "other"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# summarise_reapplies
# ---------------------------------------------------------------------------


def test_summarise_empty_says_nothing_was_reapplied():
    sentence = summarise_reapplies([], now=NOW)
    assert sentence
    assert "Nothing was re-applied" in sentence
    assert sentence.endswith(".")


def test_summarise_single_event():
    events = [_event("voltage_offset_mv", at=NOW - 30)]
    sentence = summarise_reapplies(events, now=NOW)
    assert "1 re-apply happened" in sentence
    assert "voltage_offset_mv" in sentence
    assert sentence.endswith(".")


def test_summarise_many_events_lists_settings():
    events = [
        _event("voltage_offset_mv", at=NOW - 5),
        _event("fan_mode", at=NOW - 10, value="auto"),
        _event("voltage_offset_mv", at=NOW - 15),
    ]
    sentence = summarise_reapplies(events, now=NOW)
    assert "3 re-applies happened" in sentence
    assert "voltage_offset_mv" in sentence
    assert "fan_mode" in sentence


def test_summarise_window_excludes_old_events():
    old = _event("power_cap_w", at=NOW - 7200, value=210.0, reason="cold boot")
    assert "Nothing was re-applied" in summarise_reapplies([old], now=NOW, window_s=3600.0)

    fresh = _event("voltage_offset_mv", at=NOW - 30)
    sentence = summarise_reapplies([old, fresh], now=NOW, window_s=3600.0)
    assert "1 re-apply happened" in sentence
    assert "voltage_offset_mv" in sentence
    assert "power_cap_w" not in sentence


def test_summarise_formats_a_minute_window():
    events = [_event("fan_curve", at=NOW - 20, value=[[30, 20]])]
    sentence = summarise_reapplies(events, now=NOW, window_s=60.0)
    assert "last 1 minute" in sentence


# ---------------------------------------------------------------------------
# daemon/state.py re-apply history
# ---------------------------------------------------------------------------


def test_daemon_records_and_reloads_reapply_history(tmp_path):
    state = DaemonState(str(tmp_path / "state"))
    state.record_reapply("voltage_offset_mv", -50, 1_000.0, "wake from D3cold")
    state.record_reapply("fan_curve", [[30, 20], [90, 85]], 1_001.5, "wake from D3cold")

    reloaded = DaemonState(str(tmp_path / "state"))
    history = reloaded.reapply_history()
    assert [entry["setting"] for entry in history] == ["voltage_offset_mv", "fan_curve"]
    assert history[0] == {
        "setting": "voltage_offset_mv",
        "value": -50,
        "at": 1_000.0,
        "reason": "wake from D3cold",
    }
    assert history[1]["value"] == [[30, 20], [90, 85]]


def test_daemon_history_does_not_disturb_applied_state(tmp_path):
    state = DaemonState(str(tmp_path / "state"))
    state.record_applied(_gpu_state())
    state.record_reapply("voltage_offset_mv", -50, 5.0, "wake from D3cold")

    reloaded = DaemonState(str(tmp_path / "state"))
    assert reloaded.last_applied("0000:03:00.0") == _gpu_state()
    assert reloaded.reapply_history()[0]["setting"] == "voltage_offset_mv"


def test_daemon_history_is_capped_keeping_the_newest(tmp_path):
    state = DaemonState(str(tmp_path / "state"))
    for i in range(MAX_REAPPLY_HISTORY + 5):
        state.record_reapply("voltage_offset_mv", i, float(i), "wake from D3cold")

    history = state.reapply_history()
    assert len(history) == MAX_REAPPLY_HISTORY
    assert history[0]["value"] == 5  # the first five were dropped
    assert history[-1]["value"] == MAX_REAPPLY_HISTORY + 4

    reloaded = DaemonState(str(tmp_path / "state"))
    assert len(reloaded.reapply_history()) == MAX_REAPPLY_HISTORY
    assert reloaded.reapply_history()[0]["value"] == 5


def test_daemon_missing_state_file_starts_clean(tmp_path):
    state = DaemonState(str(tmp_path / "state"))
    assert state.reapply_history() == []


def test_daemon_migrates_legacy_state_and_preserves_original(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    path = state_dir / STATE_FILENAME
    original = b'{"applied": {}, "pm_hold": {"0000:03:00.0": "auto"}}\n'
    path.write_bytes(original)

    state = DaemonState(str(state_dir))

    assert state.pm_hold_recorded("0000:03:00.0") == "auto"
    assert json.loads(path.read_text())["schema_version"] == 1
    assert (state_dir / "state.json.last-good").read_bytes() == original


def test_daemon_refuses_future_state_without_rewriting(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    path = state_dir / STATE_FILENAME
    original = b'{"schema_version": 9, "applied": {}}\n'
    path.write_bytes(original)

    with pytest.raises(UnsupportedSchemaVersion, match="9"):
        DaemonState(str(state_dir))

    assert path.read_bytes() == original


def test_daemon_refuses_to_start_if_state_migration_cannot_write(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    path = state_dir / STATE_FILENAME
    original = b'{"applied": {}}\n'
    path.write_bytes(original)

    def deny_replace(source, destination):
        raise OSError("state migration blocked")

    monkeypatch.setattr("shared.schema.os.replace", deny_replace)

    with pytest.raises(OSError, match="state migration blocked"):
        DaemonState(str(state_dir))

    assert path.read_bytes() == original


def test_daemon_corrupt_state_file_is_tolerated(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    (state_dir / STATE_FILENAME).write_text("{ this is not valid json", encoding="utf-8")

    state = DaemonState(str(state_dir))
    assert state.all_applied() == {}
    assert state.reapply_history() == []

    state.record_reapply("power_cap_w", 210.0, 9.0, "cold boot")
    reloaded = DaemonState(str(state_dir))
    assert reloaded.reapply_history() == [
        {"setting": "power_cap_w", "value": 210.0, "at": 9.0, "reason": "cold boot"}
    ]


def test_daemon_skips_malformed_stored_entries(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    good = {"setting": "voltage_offset_mv", "value": -50, "at": 1.0, "reason": "wake from D3cold"}
    payload = {
        "applied": {},
        "auto_switch": [],
        "reapply_history": [
            good,
            "not a dict",
            {"setting": "x"},  # missing fields
            {"setting": 5, "value": 1, "at": 2.0, "reason": "r"},  # bad setting
            {"setting": "y", "value": 1, "at": "soon", "reason": "r"},  # bad at
            {"setting": "z", "value": 1, "at": 3.0, "reason": ""},  # empty reason
        ],
    }
    (state_dir / STATE_FILENAME).write_text(json.dumps(payload), encoding="utf-8")

    state = DaemonState(str(state_dir))
    assert state.reapply_history() == [good]


def test_daemon_record_reapply_rejects_bad_input(tmp_path):
    state = DaemonState(str(tmp_path / "state"))
    with pytest.raises(ValueError):
        state.record_reapply("", -50, 1.0, "wake")
    with pytest.raises(ValueError):
        state.record_reapply("voltage_offset_mv", -50, 1.0, "")
    with pytest.raises(ValueError):
        state.record_reapply("voltage_offset_mv", -50, "soon", "wake")  # type: ignore[arg-type]

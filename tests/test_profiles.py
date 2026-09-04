"""Tests for shared.profiles: JSON (de)serialization, validation, builtin
profiles, ProfileStore atomic persistence, and auto-switch evaluation."""

from __future__ import annotations

import json
import os

import pytest

from shared import profiles as profmod
from shared.protocol import AutoSwitchRule, FanState, JsonRpcError, Profile


# ---------------------------------------------------------------------------
# JSON (de)serialization + validation
# ---------------------------------------------------------------------------


def _sample_profile(**overrides) -> Profile:
    base = dict(
        name="Custom",
        description="a test profile",
        power_cap_w=200.0,
        voltage_offset_mv=-75,
        clock_offset_mhz=25,
        fan=FanState(mode="curve", pwm_pct=None, curve=[[30, 20], [90, 85]]),
        created="2026-01-01T00:00:00+00:00",
        source="user",
    )
    base.update(overrides)
    return Profile(**base)


def test_profile_to_json_and_back():
    profile = _sample_profile()
    text = profmod.profile_to_json(profile)
    parsed = json.loads(text)
    assert parsed["name"] == "Custom"
    back = profmod.profile_from_json(text)
    assert back == profile


def test_profile_from_json_rejects_invalid_json():
    with pytest.raises(JsonRpcError):
        profmod.profile_from_json("{not valid json")


def test_validate_profile_curve_mode_requires_curve():
    bad = _sample_profile(fan=FanState(mode="curve", pwm_pct=None, curve=None))
    with pytest.raises(JsonRpcError):
        profmod.validate_profile(bad)


def test_validate_profile_enforces_safety_curve_rule():
    bad = _sample_profile(fan=FanState(mode="curve", pwm_pct=None, curve=[[30, 20], [90, 50]]))
    with pytest.raises(JsonRpcError):
        profmod.validate_profile(bad)


def test_validate_profile_rejects_voltage_outside_hard_limits():
    bad = _sample_profile(voltage_offset_mv=-500)
    with pytest.raises(JsonRpcError):
        profmod.validate_profile(bad)
    bad2 = _sample_profile(voltage_offset_mv=10)
    with pytest.raises(JsonRpcError):
        profmod.validate_profile(bad2)


def test_validate_profile_rejects_pwm_out_of_bounds():
    bad = _sample_profile(fan=FanState(mode="manual", pwm_pct=150, curve=None))
    with pytest.raises(JsonRpcError):
        profmod.validate_profile(bad)


def test_validate_profile_accepts_good_profile():
    good = _sample_profile()
    assert profmod.validate_profile(good) is good


# ---------------------------------------------------------------------------
# Builtin profiles
# ---------------------------------------------------------------------------


def test_builtin_profiles_names_and_source():
    names = {p.name for p in profmod.builtin_profiles()}
    assert names == {"Stock", "Efficiency", "Balanced", "Performance"}
    for p in profmod.builtin_profiles():
        assert p.source == "builtin"
        profmod.validate_profile(p)  # every builtin must itself validate


def test_builtin_profiles_returns_fresh_instances():
    a = profmod.builtin_profiles()
    b = profmod.builtin_profiles()
    a[0].description = "mutated"
    assert b[0].description != "mutated"


def test_builtin_profile_names_constant_matches():
    assert profmod.BUILTIN_PROFILE_NAMES == {p.name for p in profmod.builtin_profiles()}


def test_stock_profile_is_neutral():
    stock = next(p for p in profmod.builtin_profiles() if p.name == "Stock")
    assert stock.voltage_offset_mv == 0
    assert stock.clock_offset_mhz == 0
    assert stock.fan.mode == "auto"


def test_performance_profile_has_positive_clock_offset():
    perf = next(p for p in profmod.builtin_profiles() if p.name == "Performance")
    assert perf.clock_offset_mhz is not None and perf.clock_offset_mhz > 0
    assert perf.voltage_offset_mv == 0


def test_efficiency_profile_undervolts():
    eff = next(p for p in profmod.builtin_profiles() if p.name == "Efficiency")
    assert eff.voltage_offset_mv is not None and eff.voltage_offset_mv < 0


# ---------------------------------------------------------------------------
# ProfileStore
# ---------------------------------------------------------------------------


def test_profile_store_save_load_delete_round_trip(tmp_path):
    store = profmod.ProfileStore(str(tmp_path))
    profile = _sample_profile(name="My Gaming Profile")
    store.save(profile)

    assert store.exists("My Gaming Profile")
    loaded = store.load("My Gaming Profile")
    assert loaded == profile

    all_profiles = store.load_all()
    assert len(all_profiles) == 1
    assert all_profiles[0] == profile

    assert store.delete("My Gaming Profile") is True
    assert store.exists("My Gaming Profile") is False
    assert store.delete("My Gaming Profile") is False  # already gone


def test_profile_store_save_is_atomic_no_partial_file_left(tmp_path):
    store = profmod.ProfileStore(str(tmp_path))
    profile = _sample_profile(name="Atomic Test")
    store.save(profile)
    entries = os.listdir(tmp_path)
    assert entries == ["atomic-test.json"]  # no leftover .tmp- files


def test_profile_store_load_missing_raises():
    store = profmod.ProfileStore.__new__(profmod.ProfileStore)  # avoid mkdir side effect ordering issues
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        store = profmod.ProfileStore(d)
        with pytest.raises(JsonRpcError):
            store.load("does-not-exist")


def test_profile_store_load_all_ignores_non_json_and_tmp_files(tmp_path):
    store = profmod.ProfileStore(str(tmp_path))
    store.save(_sample_profile(name="Keep Me"))
    (tmp_path / "readme.txt").write_text("not a profile")
    (tmp_path / ".tmp-abc.json").write_text("{garbage")
    all_profiles = store.load_all()
    assert [p.name for p in all_profiles] == ["Keep Me"]


def test_profile_store_save_validates_before_writing(tmp_path):
    store = profmod.ProfileStore(str(tmp_path))
    bad = _sample_profile(name="Bad", voltage_offset_mv=-9999)
    with pytest.raises(JsonRpcError):
        store.save(bad)
    assert store.load_all() == []


def test_profile_store_slug_collision_overwrites():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        store = profmod.ProfileStore(d)
        store.save(_sample_profile(name="Same Name", description="first"))
        store.save(_sample_profile(name="Same Name", description="second"))
        assert len(store.load_all()) == 1
        assert store.load("Same Name").description == "second"


# ---------------------------------------------------------------------------
# Auto-switch evaluation
# ---------------------------------------------------------------------------


def test_evaluate_auto_switch_matches_running_process():
    rules = [
        AutoSwitchRule(process="game.exe", profile="Performance", enabled=True),
        AutoSwitchRule(process="blender.exe", profile="Efficiency", enabled=True),
    ]
    assert profmod.evaluate_auto_switch(rules, ["explorer.exe", "game.exe"]) == "Performance"


def test_evaluate_auto_switch_is_case_insensitive():
    rules = [AutoSwitchRule(process="Game.EXE", profile="Performance", enabled=True)]
    assert profmod.evaluate_auto_switch(rules, ["game.exe"]) == "Performance"


def test_evaluate_auto_switch_skips_disabled_rules():
    rules = [AutoSwitchRule(process="game.exe", profile="Performance", enabled=False)]
    assert profmod.evaluate_auto_switch(rules, ["game.exe"]) is None


def test_evaluate_auto_switch_no_match_returns_none():
    rules = [AutoSwitchRule(process="game.exe", profile="Performance", enabled=True)]
    assert profmod.evaluate_auto_switch(rules, ["explorer.exe"]) is None


def test_evaluate_auto_switch_first_match_wins():
    rules = [
        AutoSwitchRule(process="game.exe", profile="Performance", enabled=True),
        AutoSwitchRule(process="game.exe", profile="Balanced", enabled=True),
    ]
    assert profmod.evaluate_auto_switch(rules, ["game.exe"]) == "Performance"


def test_evaluate_auto_switch_empty_rules():
    assert profmod.evaluate_auto_switch([], ["anything.exe"]) is None

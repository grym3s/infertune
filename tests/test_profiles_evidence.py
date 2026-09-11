"""Tests for profiles that carry their provenance and for workload-class
switching.

These pin two things:

- a Profile's optional provenance record never breaks the serialisation of
  a profile that has none (byte-identical output, proven against a literal
  captured from before the field existed), and
- profile switching can key off the workload class that is actually running
  (inference, gaming, idle) instead of a process name, without changing the
  existing process-name auto-switch path.
"""

from __future__ import annotations

import json

import pytest

from shared import profiles as profmod
from shared.protocol import (
    AutoSwitchRule,
    FanState,
    Profile,
    ProfileProvenance,
)

# ---------------------------------------------------------------------------
# The exact JSON a profile with no provenance produced before this change.
# Captured from profile_to_json() on the unmodified code with
# json.dumps(..., indent=2, sort_keys=True). It must still be byte-identical.
# ---------------------------------------------------------------------------

_OLD_PROFILE_JSON = """{
  "clock_offset_mhz": 25,
  "created": "2026-01-01T00:00:00+00:00",
  "description": "a test profile",
  "fan": {
    "curve": [
      [
        30,
        20
      ],
      [
        90,
        85
      ]
    ],
    "mode": "curve",
    "pwm_pct": null
  },
  "name": "Custom",
  "power_cap_w": 200.0,
  "source": "user",
  "voltage_offset_mv": -75
}"""


def _old_profile() -> Profile:
    """A profile exactly as the code before provenance built one."""
    return Profile(
        name="Custom",
        description="a test profile",
        power_cap_w=200.0,
        voltage_offset_mv=-75,
        clock_offset_mhz=25,
        fan=FanState(mode="curve", pwm_pct=None, curve=[[30, 20], [90, 85]]),
        created="2026-01-01T00:00:00+00:00",
        source="user",
    )


def _old_profile_dict() -> dict:
    """The pre-provenance on-disk shape, as the old to_dict() produced it."""
    return json.loads(_OLD_PROFILE_JSON)


def _step(
    index: int,
    offset_mv: int,
    *,
    stable: bool = True,
    tokens_per_joule: float | None = None,
    efficiency: float | None = None,
    mean_power_w: float | None = 210.0,
    tokens_per_s: float | None = None,
) -> dict:
    """One step dict with the exact keys BinnerStepResult.to_dict() emits."""
    return {
        "index": index,
        "voltage_offset_mv": offset_mv,
        "mean_power_w": mean_power_w,
        "max_junction_c": 70.0,
        "mean_gfx_clock_mhz": 2000.0,
        "mean_busy_pct": 90.0,
        "stable": stable,
        "efficiency": efficiency,
        "watchdog_event": None,
        "driver_error": None,
        "samples": 10,
        "tokens_per_s": tokens_per_s,
        "prompt_tokens_per_s": None,
        "tokens_per_joule": tokens_per_joule,
        "throughput_note": None,
        "repeat_index": 0,
    }


# ---------------------------------------------------------------------------
# Part 1: backwards-compatible serialisation
# ---------------------------------------------------------------------------


def test_old_profile_without_provenance_serialises_byte_identically():
    profile = _old_profile()
    assert profile.provenance is None
    # The key must be absent entirely, not present as null.
    assert "provenance" not in profile.to_dict()
    # Byte-for-byte the same string the pre-change code produced.
    assert profmod.profile_to_json(profile) == _OLD_PROFILE_JSON


def test_old_profile_without_provenance_round_trips():
    back = profmod.profile_from_json(_OLD_PROFILE_JSON)
    assert back == _old_profile()
    assert back.provenance is None
    # And it re-serialises to the same bytes.
    assert profmod.profile_to_json(back) == _OLD_PROFILE_JSON


def test_builtin_profiles_are_unchanged_by_provenance():
    for profile in profmod.builtin_profiles():
        assert profile.provenance is None
        assert "provenance" not in profile.to_dict()
        assert Profile.from_dict(profile.to_dict()) == profile


def test_profile_with_full_provenance_round_trips():
    provenance = ProfileProvenance(
        source="~/.local/share/radeontune/binner/binner-gpu0-20260101T000000.json",
        timestamp="2026-01-01T00:00:00+00:00",
        score_key="tokens_per_joule",
        score_value=8.6,
        note="best tokens_per_joule 8.6000 at -50 mV from 5 stable offset(s)",
    )
    profile = Profile(
        name="Binner 2026-01-01T00:00:00+00:00",
        description="Binner sweep on gpu0: best tokens_per_joule 8.6000 at -50 mV",
        power_cap_w=210.0,
        voltage_offset_mv=-50,
        clock_offset_mhz=None,
        fan=None,
        created="2026-01-01T00:00:00+00:00",
        source="binner",
        provenance=provenance,
    )

    d = profile.to_dict()
    assert d["provenance"] == provenance.to_dict()
    assert Profile.from_dict(d) == profile
    assert Profile.from_dict(d).provenance == provenance

    text = profmod.profile_to_json(profile)
    assert json.loads(text)["provenance"]["score_key"] == "tokens_per_joule"
    assert profmod.profile_from_json(text) == profile


def test_partial_provenance_does_not_explode():
    # Only one inner key present: the rest stay None.
    partial = _old_profile_dict()
    partial["provenance"] = {"score_key": "efficiency"}
    profile = Profile.from_dict(partial)
    assert profile.provenance is not None
    assert profile.provenance.score_key == "efficiency"
    assert profile.provenance.source is None
    assert profile.provenance.timestamp is None
    assert profile.provenance.score_value is None
    assert profile.provenance.note is None

    # Empty object is a present-but-empty record, not a failure.
    empty = _old_profile_dict()
    empty["provenance"] = {}
    assert Profile.from_dict(empty).provenance == ProfileProvenance()

    # Wrong-typed inner values are dropped, not fatal.
    junk = _old_profile_dict()
    junk["provenance"] = {"source": 5, "score_value": "not a number", "note": ""}
    junk_profile = Profile.from_dict(junk)
    assert junk_profile.provenance is not None
    assert junk_profile.provenance.source is None
    assert junk_profile.provenance.score_value is None
    assert junk_profile.provenance.note is None

    # A non-dict provenance is treated as absent rather than aborting the parse.
    odd = _old_profile_dict()
    odd["provenance"] = "oops"
    assert Profile.from_dict(odd).provenance is None


# ---------------------------------------------------------------------------
# Part 1: the builder from a finished sweep
# ---------------------------------------------------------------------------


def _measured_scenario() -> list[dict]:
    """The real measured characterisation.

    Offsets 0, -25, -50, -75, -100 mV. The gain is captured at -50 mV
    (about 7.5 percent over baseline here) and everything deeper is flat:
    -75 mV and -100 mV reach exactly the same tokens_per_joule because the
    card is power-bound at its cap.
    """
    return [
        _step(0, 0, tokens_per_joule=8.00, mean_power_w=205.0, tokens_per_s=1640.0),
        _step(1, -25, tokens_per_joule=8.20, mean_power_w=208.0, tokens_per_s=1705.6),
        _step(2, -50, tokens_per_joule=8.60, mean_power_w=210.0, tokens_per_s=1806.0),
        _step(3, -75, tokens_per_joule=8.60, mean_power_w=210.0, tokens_per_s=1806.0),
        _step(4, -100, tokens_per_joule=8.60, mean_power_w=210.0, tokens_per_s=1806.0),
    ]


def test_builder_picks_the_shallowest_best_offset_and_records_tokens_per_joule():
    profile = profmod.profile_from_sweep_steps(
        _measured_scenario(),
        gpu="gpu0",
        source="binner-gpu0-20260101T000000.json",
        timestamp="2026-01-01T00:00:00+00:00",
        power_cap_w=210.0,
    )

    assert profile is not None
    assert profile.source == "binner"
    # -50 mV captures the gain; -75 and -100 are flat, so the shallowest
    # offset that reaches the best score must win.
    assert profile.voltage_offset_mv == -50
    assert profile.provenance is not None
    assert profile.provenance.score_key == "tokens_per_joule"
    assert profile.provenance.score_value == pytest.approx(8.60)
    assert profile.provenance.source == "binner-gpu0-20260101T000000.json"
    assert profile.provenance.timestamp == "2026-01-01T00:00:00+00:00"
    assert "tokens_per_joule" in profile.provenance.note
    assert "-50 mV" in profile.description


def test_builder_falls_back_to_the_proxy_and_says_so():
    # No step measured throughput: only the clock-times-busy proxy is usable.
    steps = [
        _step(0, 0, efficiency=900.0),
        _step(1, -25, efficiency=950.0),
        _step(2, -50, efficiency=1000.0),
        _step(3, -75, efficiency=990.0),
        _step(4, -100, efficiency=985.0),
    ]
    profile = profmod.profile_from_sweep_steps(steps, gpu="gpu0")

    assert profile is not None
    assert profile.voltage_offset_mv == -50
    assert profile.provenance is not None
    assert profile.provenance.score_key == "efficiency"
    assert profile.provenance.score_value == pytest.approx(1000.0)
    # The choice must be labelled as the proxy, so the profile can be judged
    # on its own terms.
    assert "proxy" in profile.description.lower()
    assert "no throughput" in profile.provenance.note or "proxy" in profile.provenance.note


def test_builder_returns_none_when_no_step_is_usable():
    # Stable but no score at all.
    no_score = [_step(0, 0), _step(1, -25)]
    assert profmod.profile_from_sweep_steps(no_score) is None

    # Nothing stable.
    all_unstable = [_step(0, 0, stable=False, tokens_per_joule=9.0)]
    assert profmod.profile_from_sweep_steps(all_unstable) is None

    # Degenerate inputs.
    assert profmod.profile_from_sweep_steps([]) is None
    assert profmod.profile_from_sweep_steps(None) is None
    assert profmod.profile_from_sweep_steps([{"stable": True}]) is None


def test_builder_ignores_an_unstable_best_scoring_step():
    steps = [
        _step(0, 0, tokens_per_joule=8.0),
        _step(1, -25, tokens_per_joule=8.3),
        # Highest score by far, but the step is unstable, so it must not win.
        _step(2, -50, stable=False, tokens_per_joule=99.0),
    ]
    profile = profmod.profile_from_sweep_steps(steps)

    assert profile is not None
    assert profile.voltage_offset_mv == -25
    assert profile.provenance is not None
    assert profile.provenance.score_key == "tokens_per_joule"
    assert profile.provenance.score_value == pytest.approx(8.3)


def test_builder_ignores_an_unstable_step_when_choosing_the_score_column():
    # Only the unstable step reported throughput; the stable steps only have
    # the proxy, so the choice must fall back to the proxy rather than trust
    # the unstable number.
    steps = [
        _step(0, 0, efficiency=900.0),
        _step(1, -25, efficiency=980.0),
        _step(2, -50, stable=False, tokens_per_joule=99.0, efficiency=999.0),
    ]
    profile = profmod.profile_from_sweep_steps(steps)

    assert profile is not None
    assert profile.provenance is not None
    assert profile.provenance.score_key == "efficiency"
    assert profile.voltage_offset_mv == -25


def test_builder_averages_repeats_per_offset():
    # Offset 0 has one lucky high repeat and one dead repeat (mean 50),
    # offset -25 is steady at 60, so -25 wins only through averaging.
    steps = [
        _step(0, 0, tokens_per_joule=100.0, tokens_per_s=20200.0),
        _step(1, 0, tokens_per_joule=0.0, tokens_per_s=0.0),
        _step(2, -25, tokens_per_joule=60.0, tokens_per_s=12600.0),
        _step(3, -25, tokens_per_joule=60.0, tokens_per_s=12600.0),
    ]
    profile = profmod.profile_from_sweep_steps(steps)

    assert profile is not None
    assert profile.voltage_offset_mv == -25


# ---------------------------------------------------------------------------
# Part 1: the evidence sentence
# ---------------------------------------------------------------------------


def test_evidence_sentence_is_non_empty_for_known_provenance():
    profile = profmod.profile_from_sweep_steps(
        _measured_scenario(), gpu="gpu0", source="sweep-1"
    )
    assert profile is not None
    sentence = profmod.describe_profile_evidence(profile)
    assert sentence
    assert "tokens_per_joule" in sentence
    assert "sweep-1" in sentence


def test_evidence_sentence_is_non_empty_for_unknown_provenance():
    builtin = profmod.builtin_profiles()[0]
    sentence = profmod.describe_profile_evidence(builtin)
    assert sentence
    assert "no measurement" in sentence

    # An old profile with no provenance says the same.
    assert "no measurement" in profmod.describe_profile_evidence(_old_profile())

    # A present but partial record still yields a sentence.
    partial = Profile(
        name="Partial",
        description="",
        power_cap_w=None,
        voltage_offset_mv=-50,
        clock_offset_mhz=None,
        fan=None,
        created="2026-01-01T00:00:00+00:00",
        source="user",
        provenance=ProfileProvenance(score_key="efficiency"),
    )
    partial_sentence = profmod.describe_profile_evidence(partial)
    assert partial_sentence
    assert "efficiency" in partial_sentence

    # A wholly empty record also yields a sentence, never a blank string.
    empty = Profile(
        name="Empty",
        description="",
        power_cap_w=None,
        voltage_offset_mv=-50,
        clock_offset_mhz=None,
        fan=None,
        created="2026-01-01T00:00:00+00:00",
        source="user",
        provenance=ProfileProvenance(),
    )
    assert profmod.describe_profile_evidence(empty)


# ---------------------------------------------------------------------------
# Part 2: workload classification
# ---------------------------------------------------------------------------

_GAMING = ["Cyberpunk2077.exe", "steam_game.exe"]


def test_classify_inference_busy():
    assert (
        profmod.classify_workload(
            inference_reachable=True,
            inference_slots_busy=2,
            running_processes=["explorer.exe"],
            gaming_processes=_GAMING,
        )
        == profmod.WORKLOAD_INFERENCE
    )


def test_classify_inference_reachable_but_idle():
    assert (
        profmod.classify_workload(
            inference_reachable=True,
            inference_slots_busy=0,
            gaming_processes=_GAMING,
        )
        == profmod.WORKLOAD_IDLE
    )
    # A reachable server with unknown slot state is not evidence of inference.
    assert (
        profmod.classify_workload(inference_reachable=True, inference_slots_busy=None)
        == profmod.WORKLOAD_IDLE
    )


def test_classify_gaming():
    assert (
        profmod.classify_workload(
            inference_reachable=False,
            running_processes=["explorer.exe", "cyberpunk2077.exe"],
            gaming_processes=_GAMING,
        )
        == profmod.WORKLOAD_GAMING
    )
    # Case-insensitive, like evaluate_auto_switch.
    assert (
        profmod.classify_workload(
            running_processes=["STEAM_GAME.EXE"], gaming_processes=_GAMING
        )
        == profmod.WORKLOAD_GAMING
    )


def test_classify_idle():
    assert (
        profmod.classify_workload(
            inference_reachable=False,
            inference_slots_busy=0,
            running_processes=["explorer.exe", "firefox.exe"],
            gaming_processes=_GAMING,
        )
        == profmod.WORKLOAD_IDLE
    )


def test_classify_contradictory_and_missing_evidence_falls_through():
    # Busy slots reported by a server that did not answer: contradictory.
    assert (
        profmod.classify_workload(inference_reachable=False, inference_slots_busy=3)
        == profmod.WORKLOAD_IDLE
    )
    assert (
        profmod.classify_workload(inference_reachable=None, inference_slots_busy=3)
        == profmod.WORKLOAD_IDLE
    )
    # A boolean slot count is not a slot count.
    assert (
        profmod.classify_workload(inference_reachable=True, inference_slots_busy=True)
        == profmod.WORKLOAD_IDLE
    )
    # No evidence at all is idle, not an error.
    assert profmod.classify_workload() == profmod.WORKLOAD_IDLE

    # Contradictory inference evidence still lets a running game win.
    assert (
        profmod.classify_workload(
            inference_reachable=None,
            inference_slots_busy=3,
            running_processes=["cyberpunk2077.exe"],
            gaming_processes=_GAMING,
        )
        == profmod.WORKLOAD_GAMING
    )


def test_classify_precedence_inference_beats_gaming():
    assert (
        profmod.classify_workload(
            inference_reachable=True,
            inference_slots_busy=1,
            running_processes=["cyberpunk2077.exe"],
            gaming_processes=_GAMING,
        )
        == profmod.WORKLOAD_INFERENCE
    )


# ---------------------------------------------------------------------------
# Part 2: workload-rule evaluation
# ---------------------------------------------------------------------------


def test_evaluate_workload_switch_picks_the_inference_rule_over_gaming():
    rules = [
        profmod.WorkloadRule(profmod.WORKLOAD_GAMING, "Performance"),
        profmod.WorkloadRule(profmod.WORKLOAD_INFERENCE, "Balanced"),
    ]
    assert (
        profmod.evaluate_workload_switch(
            rules,
            inference_reachable=True,
            inference_slots_busy=1,
            running_processes=["cyberpunk2077.exe"],
            gaming_processes=_GAMING,
        )
        == "Balanced"
    )


def test_evaluate_workload_switch_picks_the_current_class_rule():
    rules = [
        profmod.WorkloadRule(profmod.WORKLOAD_INFERENCE, "Balanced"),
        profmod.WorkloadRule(profmod.WORKLOAD_GAMING, "Performance"),
        profmod.WorkloadRule(profmod.WORKLOAD_IDLE, "Efficiency"),
    ]
    assert (
        profmod.evaluate_workload_switch(
            rules,
            inference_reachable=True,
            inference_slots_busy=0,
            running_processes=["cyberpunk2077.exe"],
            gaming_processes=_GAMING,
        )
        == "Performance"
    )
    assert (
        profmod.evaluate_workload_switch(
            rules, inference_reachable=False, gaming_processes=_GAMING
        )
        == "Efficiency"
    )


def test_evaluate_workload_switch_returns_none_when_no_rule_matches():
    # Inference is running, but only a gaming rule exists: no guessing.
    rules = [profmod.WorkloadRule(profmod.WORKLOAD_GAMING, "Performance")]
    assert (
        profmod.evaluate_workload_switch(
            rules, inference_reachable=True, inference_slots_busy=1
        )
        is None
    )
    # No rules at all.
    assert profmod.evaluate_workload_switch([], inference_reachable=True, inference_slots_busy=1) is None
    # Disabled rules are skipped.
    disabled = [
        profmod.WorkloadRule(profmod.WORKLOAD_IDLE, "Efficiency", enabled=False)
    ]
    assert profmod.evaluate_workload_switch(disabled) is None


def test_evaluate_workload_switch_honours_the_reachability_requirement():
    rules = [
        profmod.WorkloadRule(
            profmod.WORKLOAD_IDLE, "Quiet", requires_inference_reachable=False
        ),
        profmod.WorkloadRule(profmod.WORKLOAD_IDLE, "Fallback"),
    ]
    # Server reachable and idle: the False-requirement rule does not apply,
    # so the unrestricted rule wins.
    assert (
        profmod.evaluate_workload_switch(
            rules, inference_reachable=True, inference_slots_busy=0
        )
        == "Fallback"
    )
    # Server not reachable: the requirement is met.
    assert profmod.evaluate_workload_switch(rules, inference_reachable=False) == "Quiet"
    # Unknown reachability never satisfies a False requirement; only the
    # unrestricted rule applies.
    assert profmod.evaluate_workload_switch(rules, inference_reachable=None) == "Fallback"


def test_workload_rule_validates_and_round_trips():
    rule = profmod.WorkloadRule(
        profmod.WORKLOAD_INFERENCE,
        "Balanced",
        enabled=False,
        requires_inference_reachable=True,
    )
    assert profmod.WorkloadRule.from_dict(rule.to_dict()) == rule
    assert profmod.WorkloadRule.from_dict({"workload": "gaming", "profile": "Performance"}) == (
        profmod.WorkloadRule(profmod.WORKLOAD_GAMING, "Performance")
    )
    with pytest.raises(ValueError):
        profmod.WorkloadRule("nonsense", "Balanced")
    with pytest.raises(ValueError):
        profmod.WorkloadRule(profmod.WORKLOAD_GAMING, "")


# ---------------------------------------------------------------------------
# The existing process-name auto-switch path is unchanged
# ---------------------------------------------------------------------------


def test_evaluate_auto_switch_still_matches_process_names_case_insensitively():
    rules = [
        AutoSwitchRule(process="game.exe", profile="Performance", enabled=True),
        AutoSwitchRule(process="blender.exe", profile="Efficiency", enabled=True),
    ]
    assert (
        profmod.evaluate_auto_switch(rules, ["explorer.exe", "Game.EXE"])
        == "Performance"
    )


def test_evaluate_auto_switch_still_skips_disabled_and_returns_none_when_unmatched():
    disabled = [AutoSwitchRule(process="game.exe", profile="Performance", enabled=False)]
    assert profmod.evaluate_auto_switch(disabled, ["game.exe"]) is None

    unmatched = [AutoSwitchRule(process="game.exe", profile="Performance", enabled=True)]
    assert profmod.evaluate_auto_switch(unmatched, ["explorer.exe"]) is None
    assert profmod.evaluate_auto_switch([], ["game.exe"]) is None


def test_auto_switch_rule_shape_and_round_trip_are_unchanged():
    rule = AutoSwitchRule(process="game.exe", profile="Performance", enabled=True)
    # Exactly the three original keys: no extra field was added.
    assert rule.to_dict() == {"process": "game.exe", "profile": "Performance", "enabled": True}
    assert AutoSwitchRule.from_dict(rule.to_dict()) == rule

"""Tests for shared.fan_presets.

The point of these tests is that the presets are trustworthy starting points
built on the project's own rules, not hand-waved numbers: every preset passes
shared.safety.validate_fan_curve, every preset is detectable when broken in
each way it can be, and nothing a caller can touch mutates the module's data.
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from shared import safety
from shared.fan_presets import (
    FAN_PRESET_ENGAGE_MAX_C,
    FAN_PRESET_HYSTERESIS_MAX_C,
    FanPreset,
    PRESETS,
    describe_preset,
    preset_for,
    preset_names,
    to_fan_dict,
    validate_preset,
)
from shared.profiles import (
    WORKLOAD_GAMING,
    WORKLOAD_IDLE,
    WORKLOAD_INFERENCE,
    WORKLOADS,
)

WORKLOAD_IDS = sorted(PRESETS)

#: Every distinct way a preset can be deliberately broken.
BROKEN_KINDS = (
    "too_few_points",
    "non_increasing_temps",
    "decreasing_pwm",
    "missing_high_temperature_point",
    "engage_out_of_range",
    "first_point_above_engage",
)


def _pwm_at(points: tuple[tuple[float, float], ...], temp: float) -> float:
    """Linearly interpolate a curve's pwm at a temperature, flat past the ends."""
    if temp <= points[0][0]:
        return points[0][1]
    if temp >= points[-1][0]:
        return points[-1][1]
    for (t0, p0), (t1, p1) in zip(points, points[1:]):
        if t0 <= temp <= t1:
            if t1 == t0:
                return max(p0, p1)
            return p0 + (p1 - p0) * (temp - t0) / (t1 - t0)
    return points[-1][1]


def _broken(preset: FanPreset, kind: str) -> FanPreset:
    """A deliberately broken copy of a preset, broken in exactly one way."""
    points = preset.points
    if kind == "too_few_points":
        return dataclasses.replace(preset, points=points[:1])
    if kind == "non_increasing_temps":
        repeated = (points[0], (points[0][0], points[1][1])) + points[2:]
        return dataclasses.replace(preset, points=repeated)
    if kind == "decreasing_pwm":
        return dataclasses.replace(preset, points=((40.0, 40.0), (99.0, 20.0)))
    if kind == "missing_high_temperature_point":
        return dataclasses.replace(preset, points=points[:-1])
    if kind == "engage_out_of_range":
        return dataclasses.replace(preset, engage_c=FAN_PRESET_ENGAGE_MAX_C + 1.0)
    if kind == "first_point_above_engage":
        return dataclasses.replace(preset, engage_c=points[0][0] - 1.0)
    raise AssertionError(f"unknown broken kind {kind!r}")


# ---------------------------------------------------------------------------
# Coverage and the project's own validator
# ---------------------------------------------------------------------------


def test_presets_cover_exactly_the_three_workload_classes():
    assert set(PRESETS) == {WORKLOAD_INFERENCE, WORKLOAD_GAMING, WORKLOAD_IDLE}
    assert set(PRESETS) == set(WORKLOADS)
    assert len(PRESETS) == 3
    assert set(preset_names()) == set(WORKLOADS)
    assert isinstance(preset_names(), tuple)
    # precedence order from shared.profiles, so callers can rely on it
    assert preset_names() == (WORKLOAD_INFERENCE, WORKLOAD_GAMING, WORKLOAD_IDLE)


@pytest.mark.parametrize("workload", WORKLOAD_IDS)
def test_every_preset_passes_the_project_validator(workload):
    preset = PRESETS[workload]
    # the real rules, called directly, accept the curve with no wrapping
    safety.validate_fan_curve([list(point) for point in preset.points])
    assert validate_preset(preset) == ()


@pytest.mark.parametrize("workload", WORKLOAD_IDS)
def test_preset_for_returns_the_preset_and_nothing_for_unknown(workload):
    assert preset_for(workload) is PRESETS[workload]
    assert preset_for("not-a-workload") is None
    assert preset_for("") is None
    # no guessing, not even by case: an unknown key is None
    assert preset_for("INFERENCE") is None


# ---------------------------------------------------------------------------
# Deliberate breakage is detected
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("workload", WORKLOAD_IDS)
@pytest.mark.parametrize("kind", BROKEN_KINDS)
def test_broken_presets_fail_validation(workload, kind):
    broken = _broken(PRESETS[workload], kind)
    problems = validate_preset(broken)
    assert problems, f"{kind} on {workload!r} unexpectedly validated clean"


def test_breakages_report_the_matching_rule():
    gaming = PRESETS[WORKLOAD_GAMING]

    too_few = " ".join(validate_preset(_broken(gaming, "too_few_points")))
    assert "points" in too_few

    temps = " ".join(validate_preset(_broken(gaming, "non_increasing_temps")))
    assert "temp" in temps

    pwm = " ".join(validate_preset(_broken(gaming, "decreasing_pwm")))
    assert "pwm" in pwm

    top = " ".join(validate_preset(_broken(gaming, "missing_high_temperature_point")))
    assert "hot end" in top

    engage = " ".join(validate_preset(_broken(gaming, "engage_out_of_range")))
    assert "engage_c" in engage

    first = " ".join(validate_preset(_broken(gaming, "first_point_above_engage")))
    assert "never gets a chance to spin" in first


def test_validate_preset_does_not_raise_on_a_wholly_malformed_preset():
    broken = FanPreset(
        workload="nonsense",
        name="",
        points=(),  # type: ignore[arg-type]
        engage_c=-5.0,
        hysteresis_c=99.0,
        description="",
    )
    problems = validate_preset(broken)
    assert problems
    assert any("engage_c" in problem for problem in problems)
    assert any("workload" in problem for problem in problems)


# ---------------------------------------------------------------------------
# The curves themselves
# ---------------------------------------------------------------------------


def test_idle_preset_does_not_spin_the_fan_below_its_engage_threshold():
    idle = PRESETS[WORKLOAD_IDLE]
    below = [point for point in idle.points if point[0] < idle.engage_c]
    # the test is only meaningful if the idle curve actually reaches below
    assert below, "the idle preset should hold 0 pwm below its engage threshold"
    assert all(pwm == 0 for _, pwm in below)


def test_inference_preset_is_at_least_as_aggressive_as_idle():
    inference = PRESETS[WORKLOAD_INFERENCE]
    idle = PRESETS[WORKLOAD_IDLE]

    shared = sorted({t for t, _ in inference.points} & {t for t, _ in idle.points})
    assert shared, "the two curves should share temperatures for a real comparison"
    for temp in shared:
        assert _pwm_at(inference.points, temp) >= _pwm_at(idle.points, temp)

    lo = max(inference.points[0][0], idle.points[0][0])
    hi = min(inference.points[-1][0], idle.points[-1][0])
    for temp in sorted(t for t, _ in inference.points + idle.points if lo <= t <= hi):
        assert _pwm_at(inference.points, temp) >= _pwm_at(idle.points, temp)


def test_gaming_preset_keeps_the_curve_known_to_work_on_this_card():
    assert PRESETS[WORKLOAD_GAMING].points == (
        (40.0, 0.0),
        (46.0, 21.0),
        (54.0, 30.0),
        (64.0, 43.0),
        (75.0, 54.0),
        (86.0, 68.0),
        (99.0, 89.0),
    )


def test_quiet_presets_run_the_fan_to_zero_at_or_below_35c():
    """The owner's rule for a quiet preset: its curve asks for 0 pwm at or
    below 35 C, anchored as its first point, rather than starting its zero
    region at 40 C. The 0 is real, not a floor: it validates back out as 0.

    The inference and gaming presets are not quiet on purpose (they trade
    noise for cooling, and gaming is the exact working curve), so this rule
    does not rewrite their intent.
    """
    from shared import fan_presets

    quiet = fan_presets.QUIET_PRESET_WORKLOADS
    assert quiet, "the quiet set must name at least one preset"
    assert quiet <= set(PRESETS)
    assert WORKLOAD_IDLE in quiet

    for workload in sorted(quiet):
        preset = PRESETS[workload]
        first_temp, first_pwm = preset.points[0]
        assert first_temp <= 35.0, f"{workload} starts at {first_temp:g} C"
        assert first_pwm == 0.0, f"{workload} starts at {first_pwm:g} %"
        validated = safety.validate_fan_curve([list(p) for p in preset.points])
        assert validated[0] == [float(first_temp), 0.0]
        assert validate_preset(preset) == ()


def test_a_quiet_preset_whose_zero_region_starts_above_35c_is_reported():
    """The rule is enforced by the preset validator, not only by the shipped
    data: a quiet preset that opens its zero region at 40 C is reported."""
    idle = PRESETS[WORKLOAD_IDLE]
    late = dataclasses.replace(idle, points=((40.0, 0.0),) + idle.points[1:])
    problems = " ".join(validate_preset(late))
    assert "35" in problems

    # and a quiet preset that starts at 35 C with a nonzero pwm is reported too
    nonzero = dataclasses.replace(idle, points=((35.0, 20.0),) + idle.points[1:])
    assert validate_preset(nonzero)


# ---------------------------------------------------------------------------
# Descriptions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("workload", WORKLOAD_IDS)
def test_descriptions_are_present_and_readable(workload):
    preset = PRESETS[workload]
    assert preset.name.strip()
    assert preset.description.strip()
    text = describe_preset(preset)
    assert isinstance(text, str)
    assert text.strip()
    assert preset.name in text
    assert preset.workload in text


# ---------------------------------------------------------------------------
# to_fan_dict is plain, serialisable data
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("workload", WORKLOAD_IDS)
def test_to_fan_dict_is_json_serialisable_plain_data(workload):
    preset = PRESETS[workload]
    shaped = to_fan_dict(preset)
    assert isinstance(shaped, dict)

    text = json.dumps(shaped)
    round_tripped = json.loads(text)
    assert round_tripped["mode"] == "curve"
    assert isinstance(round_tripped["curve"], list)
    assert all(isinstance(pair, list) and len(pair) == 2 for pair in round_tripped["curve"])
    assert [tuple(pair) for pair in round_tripped["curve"]] == [tuple(p) for p in preset.points]
    assert round_tripped == shaped


# ---------------------------------------------------------------------------
# Immutability: a caller cannot corrupt the module's data
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("workload", WORKLOAD_IDS)
def test_module_data_cannot_be_corrupted_by_a_caller(workload):
    preset = PRESETS[workload]
    original_points = preset.points
    original_description = preset.description

    # the preset itself is frozen
    with pytest.raises(dataclasses.FrozenInstanceError):
        preset.name = "corrupted"  # type: ignore[misc]

    # points are tuples, so there is no nested list to mutate
    assert isinstance(preset.points, tuple)
    assert all(isinstance(point, tuple) for point in preset.points)

    # to_fan_dict hands back fresh containers on every call
    first = to_fan_dict(preset)
    first["curve"].append([500.0, 500.0])
    first["curve"][0][1] = 99.0
    first["name"] = "corrupted"
    first["workload"] = WORKLOAD_GAMING

    second = to_fan_dict(preset)
    assert second["name"] == preset.name
    assert second["workload"] == preset.workload
    assert [tuple(pair) for pair in second["curve"]] == [tuple(p) for p in preset.points]
    assert second["curve"] is not first["curve"]

    # and the module's own data never moved
    assert PRESETS[workload] is preset
    assert PRESETS[workload].points == original_points
    assert PRESETS[workload].description == original_description
    assert PRESETS[workload] == preset


@pytest.mark.parametrize("workload", WORKLOAD_IDS)
def test_preset_names_and_for_hand_back_immutable_or_copied_data(workload):
    names = preset_names()
    assert isinstance(names, tuple)
    with pytest.raises(TypeError):
        names[0] = "corrupted"  # type: ignore[index]

    # preset_for returns the frozen shared instance, which is safe to share
    fetched = preset_for(workload)
    assert isinstance(fetched, FanPreset)
    with pytest.raises(dataclasses.FrozenInstanceError):
        fetched.engage_c = 1.0  # type: ignore[misc]


# ---------------------------------------------------------------------------
# What a curve can do: it may contain 0, and a 0 stops the fan
# ---------------------------------------------------------------------------


def test_the_module_records_that_a_curve_can_stop_the_fan():
    """A 0 in a curve stops the fan on this card, and the module says so.

    This pins the standing ruling: a curve may contain 0, a 0 commands no
    airflow, and the owner stops the fan with it on this hardware. An earlier
    revision of this module asserted the opposite (that the card clamped every
    curve to a 30 percent manual floor and that only D3cold stopped the fan);
    that assertion was wrong, and this test exists so it cannot come back.
    """
    from shared import fan_presets

    assert fan_presets.CURVE_CAN_STOP_FAN is True
    assert fan_presets.CURVE_PWM_MIN_PCT == 0.0
    # D3cold also reaches 0 RPM, but as a separate mechanism rather than a
    # precondition, so the name that said "requires" is gone as well.
    assert fan_presets.FAN_STOPS_ON_D3COLD is True
    assert not hasattr(fan_presets, "FAN_MANUAL_FLOOR_PCT")
    assert not hasattr(fan_presets, "FAN_STOP_REQUIRES_D3COLD")


#: Every phrasing that asserts what a curve cannot do. The ruling replaced the
#: claim, so no module or preset text may carry one of these any more.
IMPOSSIBILITY_PHRASES = (
    "cannot stop the fan",
    "can not stop the fan",
    "no curve can",
    "clamps every curve",
    "30 percent manual floor",
    "30 percent floor",
    "rejects zero-rpm",
    "rejects zero rpm",
    "none of them can",
    "stopped fan happens only",
    "stopped fan comes only",
)


def test_the_descriptive_text_does_not_deny_a_stopped_fan():
    """The module and class text states the ruling instead of contradicting it."""
    from shared import fan_presets

    blob = f"{fan_presets.__doc__ or ''}\n{FanPreset.__doc__ or ''}".lower()
    assert blob.strip()
    for phrase in IMPOSSIBILITY_PHRASES:
        assert phrase not in blob, f"shared.fan_presets still asserts {phrase!r}"
    # Silence would not be enough: the text has to say what is true.
    assert "a 0 in a curve is a real, deliberate value" in blob
    assert "stops the fan" in blob


@pytest.mark.parametrize("workload", WORKLOAD_IDS)
def test_no_preset_text_denies_that_a_curve_can_stop_the_fan(workload):
    """A preset description may describe a stopped fan without any disclaimer."""
    preset = PRESETS[workload]
    text = f"{preset.description} {describe_preset(preset)}".lower()
    for phrase in IMPOSSIBILITY_PHRASES:
        assert phrase not in text, (
            f"{workload} still asserts {phrase!r}: {preset.description}"
        )


@pytest.mark.parametrize("workload", WORKLOAD_IDS)
def test_every_preset_keeps_its_zero_through_validation_and_shaping(workload):
    """A preset's 0 comes back as 0 from the project validator and to_fan_dict,
    so it is carried to the daemon as a deliberate stop rather than a floor."""
    preset = PRESETS[workload]
    zeros = [(temp, pwm) for temp, pwm in preset.points if pwm == 0.0]
    assert zeros, f"{workload} is supposed to hold a real 0 in its curve"

    validated = safety.validate_fan_curve([list(p) for p in preset.points])
    assert validated == [list(p) for p in preset.points]
    assert any(pwm == 0.0 for _temp, pwm in validated)

    shaped = to_fan_dict(preset)["curve"]
    assert shaped == [list(p) for p in preset.points]
    assert any(pair[1] == 0.0 for pair in shaped)

    assert validate_preset(preset) == ()

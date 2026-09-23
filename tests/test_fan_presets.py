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
    FAN_POLICY_AI_SUSTAINED,
    FAN_POLICY_GAMING,
    FAN_POLICY_QUIET,
    FAN_POLICY_STOCK,
    FAN_PRESET_ENGAGE_MAX_C,
    FAN_PRESET_HYSTERESIS_MAX_C,
    FanPreset,
    PRESETS,
    describe_preset,
    fan_policy_fan_dict,
    fan_policy_names,
    preset_for_policy,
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
    "holds_a_zero",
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
    if kind == "holds_a_zero":
        # The measured kernel EINVAL: a 0 point cannot be committed to this
        # card's fan table, so a preset holding one could never be applied.
        return dataclasses.replace(preset, points=((35.0, 0.0),) + points[1:])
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


def test_user_facing_policy_names_reuse_validated_curves_and_stock_releases_firmware():
    """Policy labels are stable UI/IPC names, while Stock is deliberately
    not a curve: it asks the daemon to return the fan table to firmware auto.
    """
    assert fan_policy_names() == (
        FAN_POLICY_AI_SUSTAINED,
        FAN_POLICY_GAMING,
        FAN_POLICY_QUIET,
        FAN_POLICY_STOCK,
    )
    assert preset_for_policy(FAN_POLICY_AI_SUSTAINED) is PRESETS[WORKLOAD_INFERENCE]
    assert preset_for_policy(FAN_POLICY_GAMING) is PRESETS[WORKLOAD_GAMING]
    assert preset_for_policy(FAN_POLICY_QUIET) is PRESETS[WORKLOAD_IDLE]
    assert preset_for_policy(FAN_POLICY_STOCK) is None
    assert preset_for_policy("unknown") is None

    for name in fan_policy_names()[:-1]:
        shaped = fan_policy_fan_dict(name)
        assert shaped == to_fan_dict(preset_for_policy(name))
        assert validate_preset(preset_for_policy(name)) == ()

    stock = fan_policy_fan_dict(FAN_POLICY_STOCK)
    assert stock == {"mode": "auto", "pwm_pct": None, "curve": None}
    assert stock["curve"] is not [[0.0, 0.0]]
    assert fan_policy_fan_dict("unknown") is None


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


def test_idle_preset_hands_the_fan_to_the_firmware_below_the_engage_threshold():
    """The quiet idle preset is the gentlest curve this table can hold: nothing
    below the table's 30 % floor, no fabricated 0 point, and an engage
    threshold at the owner's 35 C so the firmware keeps the fan below it."""
    from shared import fan_presets

    idle = PRESETS[WORKLOAD_IDLE]
    assert idle.engage_c <= fan_presets.FAN_PRESET_FIRMWARE_MAX_C
    assert all(pwm >= fan_presets.FAN_PRESET_TABLE_PWM_MIN_PCT for _t, pwm in idle.points)
    # the idle curve is flat on the floor for its first two points: the
    # quietest shape the table accepts
    assert idle.points[0][1] == idle.points[1][1] == fan_presets.FAN_PRESET_TABLE_PWM_MIN_PCT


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


def test_gaming_preset_keeps_the_working_curve_rendered_for_this_table():
    """The historical 7-point working curve (40:0, 46:21, 54:30, 64:43, 75:54,
    86:68, 99:89) as this card's table can take it: the two points that sat
    below the table's 30 % floor are lifted onto it (0 and 21), the curve opens
    at the 35 C engage threshold, and 54 C and up is unchanged.

    The old 0 and 21 cannot be committed (the kernel refuses a 0 point with
    EINVAL and the floor is 30 %), and the region below 35 C is firmware-owned
    anyway, so nothing about the visible shape is traded away.
    """
    assert PRESETS[WORKLOAD_GAMING].points == (
        (35.0, 30.0),
        (46.0, 30.0),
        (54.0, 30.0),
        (64.0, 43.0),
        (75.0, 54.0),
        (86.0, 68.0),
        (99.0, 89.0),
    )
    # the top of the curve is the historical shape, unchanged
    assert PRESETS[WORKLOAD_GAMING].points[-4:] == (
        (64.0, 43.0),
        (75.0, 54.0),
        (86.0, 68.0),
        (99.0, 89.0),
    )


def test_no_shipped_preset_holds_a_zero_or_a_sub_floor_pwm():
    """Every preset curve is one this card's fan table can actually take.

    Measured 2026-09-14: the table's `FAN_CURVE(fan speed)` floor is 30 % and
    the kernel refuses a fan-curve write containing pwm=0 with EINVAL, in any
    slot. A shipped preset holding either could never be applied, so none does;
    the fan-to-0-below-35-C outcome is the engage policy's job (the table is
    left with the firmware there), never a 0 curve point.
    """
    from shared import fan_presets

    assert fan_presets.FAN_PRESET_TABLE_PWM_MIN_PCT == 30.0
    for workload, preset in PRESETS.items():
        for temp, pwm in preset.points:
            assert pwm >= fan_presets.FAN_PRESET_TABLE_PWM_MIN_PCT, (
                f"{workload} holds {pwm:g} % at {temp:g} C, below the table's floor"
            )
        assert not [pwm for _t, pwm in preset.points if pwm == 0.0], (
            f"{workload} still holds a 0 point, which this card's table refuses (EINVAL)"
        )


def test_every_preset_engages_at_or_below_the_owner_threshold_35c():
    from shared import fan_presets

    assert fan_presets.FAN_PRESET_FIRMWARE_MAX_C == 35.0
    quiet = fan_presets.QUIET_PRESET_WORKLOADS
    assert quiet, "the quiet set must name at least one preset"
    assert quiet <= set(PRESETS)
    assert WORKLOAD_IDLE in quiet
    for workload, preset in PRESETS.items():
        assert 0.0 <= preset.engage_c <= fan_presets.FAN_PRESET_FIRMWARE_MAX_C, workload


def test_a_quiet_preset_that_engages_above_35c_is_reported():
    """The rule is enforced by the preset validator, not only by the shipped
    data: a quiet preset that would take the table over above 35 C is reported.
    """
    idle = PRESETS[WORKLOAD_IDLE]
    late = dataclasses.replace(idle, engage_c=40.0)
    problems = " ".join(validate_preset(late))
    assert "35" in problems


def test_a_preset_holding_a_pwm_zero_is_reported():
    """A preset curve with a 0 point is reported by the validator: the table
    cannot take one, so the data is wrong before it ever reaches the daemon."""
    idle = PRESETS[WORKLOAD_IDLE]
    zero = dataclasses.replace(idle, points=((35.0, 0.0),) + idle.points[1:])
    problems = " ".join(validate_preset(zero))
    assert "EINVAL" in problems
    assert "firmware-owned" in problems
    # ... and a sub-floor but non-zero value is reported too
    low = dataclasses.replace(idle, points=((35.0, 20.0),) + idle.points[1:])
    assert validate_preset(low)
    assert validate_preset(idle) == ()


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
# What a curve can do: it is never silently floored, and it cannot hold pwm 0
# ---------------------------------------------------------------------------


def test_the_module_records_what_stops_the_fan_on_this_card():
    """Measured 2026-09-14 on the R9700: a 0 curve point cannot be committed
    (the kernel refuses it with EINVAL and the table's floor is 30 %), and true
    0 RPM is the firmware's own automatic mode - which the daemon uses by
    leaving the table with the firmware below the engage threshold.

    An earlier revision of this module asserted that a 0 in a curve stopped the
    fan on this card; the measurement replaced that claim, and this test exists
    so the measured facts are what the module reads back.
    """
    from shared import fan_presets

    assert fan_presets.CURVE_CAN_STOP_FAN is False
    assert fan_presets.FIRMWARE_STOPS_FAN_AT_IDLE is True
    assert fan_presets.CURVE_PWM_MIN_PCT == 0.0
    # D3cold also reaches 0 RPM, but as a separate mechanism rather than a
    # precondition, so the name that said "requires" is gone as well.
    assert fan_presets.FAN_STOPS_ON_D3COLD is True
    assert not hasattr(fan_presets, "FAN_MANUAL_FLOOR_PCT")
    assert not hasattr(fan_presets, "FAN_STOP_REQUIRES_D3COLD")
    # the pre-measurement zero-region rule is gone with the claim it served
    assert not hasattr(fan_presets, "FAN_PRESET_ZERO_MAX_C")


#: Claims the 2026-09-14 measurement retired. The revision replaced them, so no
#: module or preset text may carry one of these any more.
STALE_ZERO_CLAIMS = (
    "hardware honours it",
    "stops the fan on this card",
    "commands the fan to stop",
    "commands no airflow",
    "clamps every curve",
    "30 percent manual floor",
    "rejects zero-rpm",
    "rejects zero rpm",
)


def test_the_descriptive_text_states_the_measured_fan_facts():
    """The module and class text states what was measured instead of carrying a
    retired claim, and says what actually stops the fan."""
    from shared import fan_presets

    blob = f"{fan_presets.__doc__ or ''}\n{FanPreset.__doc__ or ''}"
    assert blob.strip()
    lowered = blob.lower()
    for phrase in STALE_ZERO_CLAIMS:
        assert phrase not in lowered, f"shared.fan_presets still asserts {phrase!r}"
    # Silence would not be enough: the text has to say what is measured.
    assert "einval" in lowered
    assert "30 %" in blob
    assert "firmware" in lowered
    assert "0 rpm" in lowered


@pytest.mark.parametrize("workload", WORKLOAD_IDS)
def test_no_preset_text_carries_a_stale_zero_claim(workload):
    """A preset description may describe a stopped fan, but not with a retired
    claim about how a curve stops one."""
    preset = PRESETS[workload]
    text = f"{preset.description} {describe_preset(preset)}".lower()
    for phrase in STALE_ZERO_CLAIMS:
        assert phrase not in text, (
            f"{workload} still asserts {phrase!r}: {preset.description}"
        )


@pytest.mark.parametrize("workload", WORKLOAD_IDS)
def test_every_preset_curve_validates_and_shapes_unchanged(workload):
    """A preset is data the card can take: the project validator and
    to_fan_dict hand back exactly the preset's own values, floor and all, and a
    preset never needs a 0 to express its no-spin region."""
    preset = PRESETS[workload]
    validated = safety.validate_fan_curve([list(p) for p in preset.points])
    assert validated == [list(p) for p in preset.points]
    assert all(pwm >= 30.0 for _temp, pwm in validated)

    shaped = to_fan_dict(preset)["curve"]
    assert shaped == [list(p) for p in preset.points]
    assert all(pair[1] >= 30.0 for pair in shaped)

    assert validate_preset(preset) == ()

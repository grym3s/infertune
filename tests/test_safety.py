"""Tests for shared.safety: hard limits, clamp/validate helpers, curve
validation, and thermal thresholds, per docs/SAFETY.md S1."""

from __future__ import annotations

import pytest

from shared import safety
from shared.protocol import JsonRpcError


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


def test_hard_limit_constants_match_safety_doc():
    assert safety.VOLTAGE_OFFSET_HARD_MIN_MV == -300
    assert safety.VOLTAGE_OFFSET_HARD_MAX_MV == 0
    assert safety.FAN_PWM_MIN_PCT == 0
    assert safety.FAN_PWM_MAX_PCT == 100
    assert safety.FAN_FLOOR_JUNCTION_TEMP_C == 60
    assert safety.FAN_FLOOR_PWM_PCT == 20
    assert safety.FAN_CURVE_MIN_POINTS == 2
    assert safety.FAN_CURVE_HIGH_TEMP_C == 90
    assert safety.FAN_CURVE_HIGH_TEMP_MIN_PWM_PCT == 80
    assert safety.THERMAL_EMERGENCY_JUNCTION_C == 95
    assert safety.THERMAL_EMERGENCY_EDGE_FALLBACK_C == 90
    assert safety.THERMAL_WARNING_C == 90
    assert safety.THERMAL_CAUTION_C == 80
    assert safety.THERMAL_RECOVERY_HOLD_S == 30


# ---------------------------------------------------------------------------
# clamp()
# ---------------------------------------------------------------------------


def test_clamp_basic():
    assert safety.clamp(5, 0, 10) == 5
    assert safety.clamp(-5, 0, 10) == 0
    assert safety.clamp(15, 0, 10) == 10


def test_clamp_rejects_inverted_range():
    with pytest.raises(ValueError):
        safety.clamp(5, 10, 0)


# ---------------------------------------------------------------------------
# Voltage offset
# ---------------------------------------------------------------------------


def test_validate_voltage_offset_within_hard_limits():
    assert safety.validate_voltage_offset_mv(-100) == -100
    assert safety.validate_voltage_offset_mv(0) == 0
    assert safety.validate_voltage_offset_mv(-300) == -300


def test_validate_voltage_offset_below_hard_floor_raises():
    with pytest.raises(JsonRpcError) as exc_info:
        safety.validate_voltage_offset_mv(-301)
    err = exc_info.value
    assert err.code == 1002
    assert err.name == "OutOfRange"
    assert err.data == {"field": "voltage_offset_mv", "value": -301, "min": -300, "max": 0}


def test_validate_voltage_offset_above_hard_ceiling_raises():
    with pytest.raises(JsonRpcError):
        safety.validate_voltage_offset_mv(1)


def test_validate_voltage_offset_respects_narrower_driver_range():
    # driver only allows down to -150; hard limit of -300 doesn't help here
    with pytest.raises(JsonRpcError) as exc_info:
        safety.validate_voltage_offset_mv(-200, driver_min=-150, driver_max=0)
    assert exc_info.value.data["min"] == -150
    assert safety.validate_voltage_offset_mv(-100, driver_min=-150, driver_max=0) == -100


def test_clamp_voltage_offset_mv():
    assert safety.clamp_voltage_offset_mv(-1000) == -300
    assert safety.clamp_voltage_offset_mv(500) == 0
    assert safety.clamp_voltage_offset_mv(-50, driver_min=-40, driver_max=0) == -40


# ---------------------------------------------------------------------------
# Power cap
# ---------------------------------------------------------------------------


def test_validate_power_cap_within_driver_range():
    assert safety.validate_power_cap_w(200, driver_min=50, driver_max=300) == 200


def test_validate_power_cap_outside_driver_range_raises():
    with pytest.raises(JsonRpcError) as exc_info:
        safety.validate_power_cap_w(400, driver_min=50, driver_max=300)
    assert exc_info.value.code == 1002
    assert exc_info.value.data == {"field": "power_cap_w", "value": 400, "min": 50, "max": 300}

    with pytest.raises(JsonRpcError):
        safety.validate_power_cap_w(10, driver_min=50, driver_max=300)


def test_validate_power_cap_unsupported_when_driver_has_no_range():
    with pytest.raises(JsonRpcError):
        safety.validate_power_cap_w(200, driver_min=None, driver_max=None)


# ---------------------------------------------------------------------------
# Clock offset
# ---------------------------------------------------------------------------


def test_validate_clock_offset_within_range():
    assert safety.validate_clock_offset_mhz(50, driver_min=-100, driver_max=150) == 50


def test_validate_clock_offset_outside_range_raises():
    with pytest.raises(JsonRpcError):
        safety.validate_clock_offset_mhz(200, driver_min=-100, driver_max=150)


def test_validate_clock_offset_unsupported_when_no_range():
    with pytest.raises(JsonRpcError):
        safety.validate_clock_offset_mhz(0, driver_min=None, driver_max=None)


# ---------------------------------------------------------------------------
# Fan pwm and floor
# ---------------------------------------------------------------------------


def test_validate_fan_pwm_basic_bounds():
    assert safety.validate_fan_pwm_pct(0) == 0
    assert safety.validate_fan_pwm_pct(100) == 100
    with pytest.raises(JsonRpcError):
        safety.validate_fan_pwm_pct(-1)
    with pytest.raises(JsonRpcError):
        safety.validate_fan_pwm_pct(101)


def test_fan_pwm_floor_enforced_above_60c():
    # at 61C, pwm floor is 20%
    with pytest.raises(JsonRpcError) as exc_info:
        safety.validate_fan_pwm_pct(10, junction_temp_c=61)
    assert exc_info.value.data["min"] == 20
    assert safety.validate_fan_pwm_pct(20, junction_temp_c=61) == 20


def test_fan_pwm_floor_not_enforced_at_or_below_60c():
    assert safety.validate_fan_pwm_pct(5, junction_temp_c=60) == 5
    assert safety.validate_fan_pwm_pct(0, junction_temp_c=None) == 0


def test_clamp_fan_pwm_pct_applies_floor():
    assert safety.clamp_fan_pwm_pct(5, junction_temp_c=70) == 20
    assert safety.clamp_fan_pwm_pct(150, junction_temp_c=70) == 100
    assert safety.clamp_fan_pwm_pct(-5, junction_temp_c=None) == 0


# ---------------------------------------------------------------------------
# Fan curve validation
# ---------------------------------------------------------------------------


def test_validate_fan_curve_valid():
    curve = [[30, 20], [50, 35], [65, 50], [80, 70], [90, 85]]
    out = safety.validate_fan_curve(curve)
    assert out == [[30.0, 20.0], [50.0, 35.0], [65.0, 50.0], [80.0, 70.0], [90.0, 85.0]]


def test_validate_fan_curve_requires_at_least_two_points():
    with pytest.raises(JsonRpcError):
        safety.validate_fan_curve([[50, 50]])
    with pytest.raises(JsonRpcError):
        safety.validate_fan_curve([])


def test_validate_fan_curve_temps_must_be_strictly_increasing():
    with pytest.raises(JsonRpcError):
        safety.validate_fan_curve([[50, 30], [50, 40]])
    with pytest.raises(JsonRpcError):
        safety.validate_fan_curve([[60, 30], [50, 40]])


def test_validate_fan_curve_pwm_must_be_non_decreasing():
    with pytest.raises(JsonRpcError):
        safety.validate_fan_curve([[30, 50], [60, 40]])
    # equal pwm between points is fine (non-decreasing, not strictly increasing)
    safety.validate_fan_curve([[30, 50], [60, 50], [95, 85]])


def test_validate_fan_curve_accepts_a_zero_pwm_point():
    """A 0 in a curve is a real, deliberate value: it commands a stopped fan.

    The ruling this pins: a curve may contain 0, so the project validator
    accepts it and hands it back unchanged rather than raising it to a floor.
    """
    out = safety.validate_fan_curve([[30, 0], [50, 35], [95, 85]])
    assert out == [[30.0, 0.0], [50.0, 35.0], [95.0, 85.0]]
    assert out[0][1] == 0.0

    # several 0 points in a row are fine (pwm must be non-decreasing)
    assert safety.validate_fan_curve([[30, 0], [60, 0], [95, 90]]) == [
        [30.0, 0.0],
        [60.0, 0.0],
        [95.0, 90.0],
    ]


def test_the_junction_floor_is_a_manual_pwm_rule_and_never_a_curve_rule():
    """A different mechanism, kept: the temp-triggered floor applies to a
    requested manual pwm at a hot junction, and to nothing in a curve."""
    with pytest.raises(JsonRpcError):
        safety.validate_fan_pwm_pct(0, junction_temp_c=70)
    assert safety.clamp_fan_pwm_pct(0, junction_temp_c=70) == 20
    # the same 0 written as a curve point is still valid
    assert safety.validate_fan_curve([[70, 0], [95, 90]]) == [[70.0, 0.0], [95.0, 90.0]]


def test_a_zero_at_35c_survives_validation_and_clamp():
    """The owner's rule: the fan runs to 0 at or below 35 C.

    A curve point of 0 at 35 C (and anywhere below it) is accepted by the
    curve validator and comes back as 0, never raised to a floor; and the
    manual-pwm floor that starts above 60 C does not touch it either.
    """
    curve = [[35.0, 0.0], [50.0, 20.0], [65.0, 50.0], [80.0, 70.0], [90.0, 85.0]]
    out = safety.validate_fan_curve(curve)
    assert out == [[35.0, 0.0], [50.0, 20.0], [65.0, 50.0], [80.0, 70.0], [90.0, 85.0]]
    assert out[0] == [35.0, 0.0]

    # the whole zero region below 35 C is expressible, not just the 35 C point
    for temp in (0.0, 20.0, 34.9, 35.0):
        assert safety.validate_fan_curve([[temp, 0.0], [90.0, 85.0]]) == [[temp, 0.0], [90.0, 85.0]]

    # 0 at 35 C is in range for the manual control too: the 60 C floor sits
    # above it, so the clamp returns the 0 it was given rather than a floor.
    assert safety.validate_fan_pwm_pct(0, junction_temp_c=35) == 0
    assert safety.clamp_fan_pwm_pct(0, junction_temp_c=35) == 0
    assert safety.clamp_fan_pwm_pct(-10, junction_temp_c=35) == 0


def test_validate_fan_curve_temp_bounds():
    with pytest.raises(JsonRpcError):
        safety.validate_fan_curve([[-1, 20], [90, 85]])
    with pytest.raises(JsonRpcError):
        safety.validate_fan_curve([[20, 20], [111, 85]])


def test_validate_fan_curve_high_temp_rule_enforced():
    # a point at >=90C with pwm below 80% must fail
    with pytest.raises(JsonRpcError) as exc_info:
        safety.validate_fan_curve([[30, 20], [90, 60]])
    assert exc_info.value.code == 1002

    with pytest.raises(JsonRpcError):
        safety.validate_fan_curve([[30, 20], [95, 75]])

    # exactly 80% at 90C is fine
    safety.validate_fan_curve([[30, 20], [90, 80]])


def test_validate_fan_curve_rejects_malformed_points():
    with pytest.raises(JsonRpcError):
        safety.validate_fan_curve([[30], [90, 85]])
    with pytest.raises(JsonRpcError):
        safety.validate_fan_curve("not a list")


# ---------------------------------------------------------------------------
# Thermal emergency
# ---------------------------------------------------------------------------


def test_is_thermal_emergency_junction_threshold():
    assert safety.is_thermal_emergency(junction_c=95, edge_c=None) is True
    assert safety.is_thermal_emergency(junction_c=94.9, edge_c=None) is False


def test_is_thermal_emergency_edge_fallback_when_junction_missing():
    assert safety.is_thermal_emergency(junction_c=None, edge_c=90) is True
    assert safety.is_thermal_emergency(junction_c=None, edge_c=89.9) is False


def test_is_thermal_emergency_edge_ignored_when_junction_present():
    # junction below threshold: not an emergency even if edge is very high,
    # because junction (when available) is authoritative.
    assert safety.is_thermal_emergency(junction_c=70, edge_c=200) is False


def test_is_thermal_emergency_no_data_is_false():
    assert safety.is_thermal_emergency(junction_c=None, edge_c=None) is False


def test_is_recovered_threshold():
    assert safety.is_recovered(79.9) is True
    assert safety.is_recovered(80.0) is False
    assert safety.is_recovered(85.0) is False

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
    """The ruling holds where it can: a curve point of 0 is valid *data*.

    A 0 at 35 C (and anywhere below it) is accepted by the curve validator and
    comes back as 0, never raised to a floor, and the manual-pwm floor that
    starts above 60 C does not touch it either. What the measured hardware
    does with it is a different layer: the OD fan table refuses a 0 point
    (EINVAL), so the daemon refuses the curve with a message that says so
    rather than silently changing the value - see the engage policy below and
    `LinuxSysfsDriver._od_curve_refusal_message`.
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


# ---------------------------------------------------------------------------
# Fan engage / release policy (firmware-owned 0 RPM)
# ---------------------------------------------------------------------------


def test_engage_constants_are_the_owners_numbers():
    assert safety.FAN_ENGAGE_C == 35.0
    assert safety.FAN_HYSTERESIS_C == 3.0
    assert safety.FAN_ENGAGE_C_MAX == 95.0
    # 0 is meaningful (it disables the gate) and past FAN_ENGAGE_C_MAX the
    # controller would only ever engage inside the thermal emergency band
    assert safety.validate_fan_engage_c(0) == 0.0
    assert safety.validate_fan_engage_c(46) == 46.0
    assert safety.validate_fan_engage_c(95.0) == 95.0
    with pytest.raises(JsonRpcError):
        safety.validate_fan_engage_c(-1)
    with pytest.raises(JsonRpcError):
        safety.validate_fan_engage_c(95.1)
    with pytest.raises(JsonRpcError):
        safety.validate_fan_engage_c("hot")
    with pytest.raises(JsonRpcError):
        safety.validate_fan_engage_c(True)


def test_hysteresis_validation_bounds():
    assert safety.validate_fan_hysteresis_c(0) == 0.0
    assert safety.validate_fan_hysteresis_c(3) == 3.0
    assert safety.validate_fan_hysteresis_c(25) == 25.0
    with pytest.raises(JsonRpcError):
        safety.validate_fan_hysteresis_c(-0.1)
    with pytest.raises(JsonRpcError):
        safety.validate_fan_hysteresis_c(25.1)
    with pytest.raises(JsonRpcError):
        safety.validate_fan_hysteresis_c("wide")


def test_engage_cool_card_holds_on_firmware():
    """Below the threshold and not engaged: no write, firmware keeps the fan -
    that is how it reaches 0 RPM."""
    d = safety.evaluate_fan_engage(junction_c=30.0, curve_configured=True, currently_engaged=False)
    assert d.action == "hold"
    assert d.engaged is False
    assert "firmware" in d.reason


def test_engage_crossing_the_threshold_commits():
    d = safety.evaluate_fan_engage(junction_c=35.0, curve_configured=True, currently_engaged=False)
    assert d.action == "commit"
    assert d.engaged is True
    assert "35" in d.reason
    # above it, same commit
    assert safety.evaluate_fan_engage(
        junction_c=60.0, curve_configured=True, currently_engaged=False
    ).action == "commit"


def test_engage_release_at_or_below_engage_minus_hysteresis():
    """<= engage - hysteresis releases, so the firmware's 0 RPM idle resumes."""
    d = safety.evaluate_fan_engage(junction_c=32.0, curve_configured=True, currently_engaged=True)
    assert d.action == "release"
    assert d.engaged is False
    assert "0 RPM" in d.reason
    # a hair under the release threshold releases too
    assert safety.evaluate_fan_engage(
        junction_c=31.9, curve_configured=True, currently_engaged=True
    ).action == "release"


def test_engage_hysteresis_band_holds_the_committed_curve():
    """Inside (engage - hysteresis, engage) the curve stays committed: no
    churn, no release, no re-write."""
    d = safety.evaluate_fan_engage(junction_c=33.5, curve_configured=True, currently_engaged=True)
    assert d.action == "hold"
    assert d.engaged is True
    assert "band" in d.reason


def test_engage_never_releases_while_cool_but_unengaged():
    """A cool, unengaged card holds silently: released-and-cool must not
    re-write the table every poll (or release a table it never took over)."""
    for temp in (0.0, 20.0, 32.0, 34.9):
        d = safety.evaluate_fan_engage(
            junction_c=temp, curve_configured=True, currently_engaged=False
        )
        assert d.action == "hold"
        assert d.engaged is False


def test_engage_zero_threshold_disables_the_gate():
    d = safety.evaluate_fan_engage(
        junction_c=20.0, curve_configured=True, currently_engaged=False, engage_c=0.0
    )
    assert d.action == "commit"
    assert d.engaged is True
    # already engaged: nothing to do, and still engaged
    d = safety.evaluate_fan_engage(
        junction_c=20.0, curve_configured=True, currently_engaged=True, engage_c=0.0
    )
    assert d.action == "hold"
    assert d.engaged is True


def test_engage_no_curve_is_a_hold_on_firmware():
    for engaged in (False, True):
        d = safety.evaluate_fan_engage(
            junction_c=30.0, curve_configured=False, currently_engaged=engaged
        )
        assert d.action == "hold"
        assert d.engaged is False


def test_engage_missing_temperature_holds_the_current_state():
    """Never release a committed curve on a reading that does not exist."""
    d = safety.evaluate_fan_engage(junction_c=None, curve_configured=True, currently_engaged=True)
    assert d.action == "hold"
    assert d.engaged is True
    d = safety.evaluate_fan_engage(junction_c=None, curve_configured=True, currently_engaged=False)
    assert d.action == "hold"
    assert d.engaged is False


def test_engage_custom_threshold_and_hysteresis_are_used():
    # a 46 C gate with a 3 C band: releases at or below 43, engages at 46
    assert safety.evaluate_fan_engage(
        junction_c=43.0, curve_configured=True, currently_engaged=True, engage_c=46.0, hysteresis_c=3.0
    ).action == "release"
    assert safety.evaluate_fan_engage(
        junction_c=43.1, curve_configured=True, currently_engaged=True, engage_c=46.0, hysteresis_c=3.0
    ).action == "hold"
    assert safety.evaluate_fan_engage(
        junction_c=46.0, curve_configured=True, currently_engaged=False, engage_c=46.0, hysteresis_c=3.0
    ).action == "commit"


def test_negative_hysteresis_cannot_make_the_release_unreachable():
    """A negative band is clamped to 0 rather than making the release
    condition impossible: the safe direction is to keep releasing."""
    d = safety.evaluate_fan_engage(
        junction_c=20.0, curve_configured=True, currently_engaged=True, hysteresis_c=-5.0
    )
    assert d.action == "release"


def test_od_table_floor_is_recorded_as_measured():
    """Measured 2026-09-14: the OD fan table's FAN_CURVE(fan speed) floor is
    30 %, and the kernel refuses a 0 point (EINVAL). The constant names the
    table's floor; FAN_PWM_MIN_PCT (the curve data floor) stays 0."""
    assert safety.FAN_CURVE_TABLE_PWM_MIN_PCT == 30
    assert safety.FAN_PWM_MIN_PCT == 0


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


# ---------------------------------------------------------------------------
# Runtime-PM hold ownership across daemon lives (docs/SAFETY.md S2/S7)
# ---------------------------------------------------------------------------


def test_pm_hold_startup_none_without_a_readable_control_file():
    decision = safety.evaluate_pm_hold_startup(control=None, ours_recorded=False)
    assert decision.action == safety.PM_HOLD_NONE
    assert decision.ours is False
    assert decision.control is None
    assert "unreadable" in decision.reason


def test_pm_hold_startup_adopts_only_a_hold_we_recorded():
    decision = safety.evaluate_pm_hold_startup(control="on", ours_recorded=True)
    assert decision.action == safety.PM_HOLD_ADOPT
    assert decision.ours is True
    assert decision.reason


def test_pm_hold_startup_leaves_a_pin_that_is_not_ours():
    """An `on` with no record of ours may be an operator's or the sibling
    daemon's (S8): it is reported, never written to."""
    decision = safety.evaluate_pm_hold_startup(control="on", ours_recorded=False)
    assert decision.action == safety.PM_HOLD_LEAVE
    assert decision.ours is False
    assert "left alone" in decision.reason
    assert "operator" in decision.reason


def test_pm_hold_startup_normalises_the_value_it_reads():
    # The kernel's own file carries a trailing newline; the decision is the
    # same for any spelling of the two values.
    for value in ("on\n", "ON", " on "):
        assert safety.evaluate_pm_hold_startup(control=value, ours_recorded=True).action == (
            safety.PM_HOLD_ADOPT
        )


def test_pm_hold_startup_drops_a_stale_record_when_control_reads_auto():
    decision = safety.evaluate_pm_hold_startup(control="auto", ours_recorded=True)
    assert decision.action == safety.PM_HOLD_NONE
    assert decision.ours is False
    assert "stale" in decision.reason


def test_pm_hold_startup_is_quiet_when_the_card_is_on_its_own_runtime_pm():
    decision = safety.evaluate_pm_hold_startup(control="auto", ours_recorded=False)
    assert decision.action == safety.PM_HOLD_NONE
    assert decision.ours is False
    assert "nothing to adopt" in decision.reason


def test_pm_hold_startup_reason_is_non_empty_in_every_branch():
    for control in (None, "", "on", "auto", "unsupported"):
        for ours in (True, False):
            decision = safety.evaluate_pm_hold_startup(control=control, ours_recorded=ours)
            assert decision.action in (
                safety.PM_HOLD_ADOPT,
                safety.PM_HOLD_LEAVE,
                safety.PM_HOLD_NONE,
            )
            assert decision.reason.strip()

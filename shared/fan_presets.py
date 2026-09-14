"""Fan-curve presets for RadeonTune, one per workload class.

Each preset is an engineering starting point, not a measured optimum. Every
curve is derived from a 7-point curve known to work on this card
(40:0, 46:21, 54:30, 64:43, 75:54, 86:68, 99:89) and from the hardware's
documented behaviour.

What a curve can and cannot do on this card, because the difference is easy to
get backwards:

- There is no hwmon pwm1_enable. Curves go through gpu_od/fan_ctrl/fan_curve,
  writing an anchor selects manual mode, and resetting the table hands control
  back to the firmware.
- A 0 in a curve is a real, deliberate value: it commands no airflow, the
  hardware honours it, and it stops the fan. The owner does this on this card
  routinely. Nothing in this project raises a curve's 0 to a floor: the curve's
  pwm floor is 0, and gpu_od/fan_ctrl/fan_minimum_pwm is a knob for the
  firmware's own automatic mode, not a floor under a committed curve.
- gpu_od/fan_ctrl/fan_zero_rpm_enable exists but writes to it return ENOTSUPP.
  That is a statement about that attribute, not about curves: zero RPM cannot
  be switched on through that knob, and a curve does not need it.
- The card also reaches 0 RPM when it suspends into D3cold, because a suspended
  card is not driving its fan. That is a property of the POWER STATE and a
  separate mechanism; it is not a precondition for a stopped fan, and it is
  not the only way to stop one.

So a preset is a cooling policy, and a preset whose curve contains a 0 asks the
fan to stop. Whether it has stopped is a READING, never an intent: the RPM the
device reports back is the answer, and this module never prints one.

A quiet preset's zero region is anchored by the owner's rule, which is why the
idle curve opens at 35 C with 0 pwm rather than starting its zero region at
40 C: 0 pwm at or below 35 C is what "the fan runs to 0 when below 35" means as
data. The rule is scoped to the quiet presets; inference and gaming trade noise
for cooling on purpose and keep their own zero points.

Nothing here has been measured against a specific card. A preset is a
defensible place to start, so a user does not have to design a cooling curve
by hand for a sustained inference soak versus a gaming session; it is not a
claim that a curve was validated on hardware.

This module is pure data and pure functions. It never touches the GPU, the
daemon, sysfs, or a profile store: every preset is immutable, to_fan_dict only
shapes data, and validate_preset reuses the project's own fan-curve rules in
shared.safety instead of restating them.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from shared import safety
from shared.profiles import (
    WORKLOAD_GAMING,
    WORKLOAD_IDLE,
    WORKLOAD_INFERENCE,
    WORKLOAD_PRECEDENCE,
    WORKLOADS,
)
from shared.protocol import FAN_MODE_CURVE, JsonRpcError

# ---------------------------------------------------------------------------
# Preset-specific bounds
# ---------------------------------------------------------------------------
#
# These sit on top of the project-wide fan-curve rules in shared.safety. The
# safety rules own what makes a curve safe; these own what makes a *preset*
# something a user can trust as a starting point.

#: The engage threshold is the junction temperature above which the daemon's
#: curve controller takes over from the firmware. 0 C is the lowest meaningful
#: value; above 95 C the controller would only engage inside the thermal
#: emergency band, which is far too late.
FAN_PRESET_ENGAGE_MIN_C = 0.0
FAN_PRESET_ENGAGE_MAX_C = 95.0

#: Hysteresis must be a real, sane band. Negative hysteresis is meaningless,
#: and a band wider than 25 C would keep the fan running long after the load
#: has gone.
FAN_PRESET_HYSTERESIS_MIN_C = 0.0
FAN_PRESET_HYSTERESIS_MAX_C = 25.0

#: A preset must reach the emergency junction temperature, so the curve is
#: still commanding airflow at the point the watchdog would trip. Capping the
#: curve below this leaves the card under-cooled when it matters most.
FAN_PRESET_MIN_TOP_TEMP_C = float(safety.THERMAL_EMERGENCY_JUNCTION_C)

#: The temperature at or below which the fan runs to 0, the owner's rule. A
#: quiet preset's curve holds 0 pwm from here down, anchored as its first
#: curve point, so its zero region is expressed at 35 C rather than starting
#: 5 C later. This constrains the quiet presets only: a preset is a cooling
#: policy first, and the ones that trade noise for cooling keep their own
#: zero points.
FAN_PRESET_ZERO_MAX_C = 35.0

#: The presets whose intent is quiet/low-noise, and therefore the ones the
#: zero rule above is a data rule for: validate_preset reports a quiet preset
#: whose curve does not hold 0 pwm at or below FAN_PRESET_ZERO_MAX_C. Gaming
#: is the exact 7-point curve known to work on this card and inference trades
#: more fan noise for lower junction temperature, so neither is in this set.
QUIET_PRESET_WORKLOADS: frozenset[str] = frozenset({WORKLOAD_IDLE})

#: The 7-point curve known to work on this card. Any preset that departs from
#: it must say in its description what it is trading.
WORKING_CURVE: tuple[tuple[float, float], ...] = (
    (40.0, 0.0),
    (46.0, 21.0),
    (54.0, 30.0),
    (64.0, 43.0),
    (75.0, 54.0),
    (86.0, 68.0),
    (99.0, 89.0),
)

#: The pwm floor a preset's curve may reach, in percent: 0. A curve point of 0
#: is valid, deliberate, and honoured by this hardware, so this is the floor
#: every preset is written against. There is no higher one, and a
#: driver-reported manual minimum does not raise a curve point either.
CURVE_PWM_MIN_PCT = 0.0

#: True: a 0 in a curve stops the fan on this card. The owner does it
#: routinely. An earlier revision of this module asserted the opposite (that
#: the card clamped every curve to a 30 percent manual floor); that assertion
#: was wrong, and this named fact is here so callers and tests read it rather
#: than re-deriving it from a curve.
CURVE_CAN_STOP_FAN = True

#: True, and a DIFFERENT mechanism from a stopped-by-curve fan: a suspended
#: card is not driving its fan, so suspending into D3cold also reaches 0 RPM.
#: It is not required for a stopped fan and a curve does not depend on it.
FAN_STOPS_ON_D3COLD = True


@dataclasses.dataclass(frozen=True)
class FanPreset:
    """One immutable cooling preset for a workload class.

    `workload` is one of shared.profiles.WORKLOAD_INFERENCE,
    WORKLOAD_GAMING or WORKLOAD_IDLE. `points` is a tuple of
    (temp_c, pwm_pct) pairs, low temperature first. `engage_c` is the
    junction temperature above which the daemon's curve controller engages;
    below it the curve is not applied at all and the firmware's own automatic
    behaviour runs. A point of 0 in `points` is a deliberate stop command, not
    a missing value: it is written with the curve intact, and whether the fan
    has actually stopped is read back as RPM rather than assumed from the
    curve. `hysteresis_c` is the band the controller holds before it
    disengages again.
    """

    workload: str
    name: str
    points: tuple[tuple[float, float], ...]
    engage_c: float
    hysteresis_c: float
    description: str


PRESETS: dict[str, FanPreset] = {
    WORKLOAD_INFERENCE: FanPreset(
        workload=WORKLOAD_INFERENCE,
        name="Inference soak",
        points=(
            (40.0, 0.0),
            (46.0, 28.0),
            (54.0, 40.0),
            (64.0, 52.0),
            (75.0, 64.0),
            (86.0, 78.0),
            (99.0, 96.0),
        ),
        engage_c=44.0,
        hysteresis_c=3.0,
        description=(
            "Long steady soak for an inference server that holds the card at"
            " its power cap for hours. Reaches meaningful airflow earlier than"
            " the working curve (28 percent at 46 C against 21) and holds a"
            " higher pwm at every shared temperature, so it trades more fan"
            " noise for lower junction temperature. The engage threshold drops"
            " to 44 C on purpose: a soak needs airflow sooner than a bursty"
            " load does."
        ),
    ),
    WORKLOAD_GAMING: FanPreset(
        workload=WORKLOAD_GAMING,
        name="Gaming burst",
        points=WORKING_CURVE,
        engage_c=46.0,
        hysteresis_c=4.0,
        description=(
            "Bursty gaming load. Keeps the exact 7-point curve known to work"
            " on this card (40:0, 46:21, 54:30, 64:43, 75:54, 86:68, 99:89),"
            " which ramps promptly through the 46 to 64 C band where a burst"
            " lands and stays less aggressive at the top than the inference"
            " preset. No trade away from the working curve: this is the"
            " evidence-backed baseline, not a new design."
        ),
    ),
    WORKLOAD_IDLE: FanPreset(
        workload=WORKLOAD_IDLE,
        name="Quiet idle",
        points=(
            (35.0, 0.0),
            (52.0, 0.0),
            (58.0, 20.0),
            (68.0, 32.0),
            (78.0, 45.0),
            (88.0, 62.0),
            (92.0, 80.0),
            (99.0, 88.0),
        ),
        engage_c=55.0,
        hysteresis_c=5.0,
        description=(
            "Quiet idle. A later, gentler ramp for a light desktop: the curve"
            " holds 0 pwm from 35 C down (its first point, the owner's zero"
            " rule) and again through 52 C, the controller does not engage"
            " until 55 C, and above it the curve stays under the working curve"
            " at low temperatures, trading a slower temperature rise for less"
            " noise, then still meets the 80 percent floor above 90 C so a"
            " sudden load is cooled. The 0 percent points below the threshold"
            " are real values, not place holders: a 0 in a curve commands no"
            " airflow and stops the fan on this card, which is exactly what"
            " this preset asks for at a light idle. Whether the fan has"
            " stopped is a reading, so the reported RPM says what the device"
            " did; this text claims nothing about it."
        ),
    ),
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is_number(value: Any) -> bool:
    """True for a real int/float, and False for bools and everything else."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _format_point(point: Any) -> str:
    """Format one point as `temp:pwm`, or its repr when it is not a pair."""
    try:
        temp, pwm = point
        return f"{float(temp):g}:{float(pwm):g}"
    except (TypeError, ValueError):
        return repr(point)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def preset_for(workload: str) -> FanPreset | None:
    """Return the preset for a workload class, or None when there is none.

    Never guesses: an unknown or unrecognised workload returns None rather
    than falling back to a default curve.
    """
    return PRESETS.get(workload)


def preset_names() -> tuple[str, ...]:
    """The workload classes that have a preset, in project precedence order.

    Inference, then gaming, then idle, matching
    shared.profiles.WORKLOAD_PRECEDENCE. Any key not in the precedence list
    (there is none today) is appended afterwards in sorted order so a preset
    can never be silently dropped from this listing.
    """
    ordered = [workload for workload in WORKLOAD_PRECEDENCE if workload in PRESETS]
    extra = sorted(workload for workload in PRESETS if workload not in WORKLOAD_PRECEDENCE)
    return tuple(ordered + extra)


def validate_preset(preset: FanPreset) -> tuple[str, ...]:
    """Return every problem with a preset as a tuple of strings, empty if clean.

    The fan curve itself is checked by the project's own validator,
    shared.safety.validate_fan_curve, and its rejection is reported verbatim.
    On top of that this adds the preset-specific rules: the workload must be a
    known class, engage_c must be inside [0, 95] C, hysteresis_c inside
    [0, 25] C, the first curve point must not sit above the engage
    temperature (otherwise the fan never gets a chance to spin before the
    controller engages), a preset named in QUIET_PRESET_WORKLOADS must hold
    0 pwm at or below FAN_PRESET_ZERO_MAX_C as its first point (the owner's
    zero rule: the fan runs to 0 below 35 C), and the curve must reach the
    emergency junction temperature so the fan is still commanding airflow at
    the hot end.

    This never raises: a malformed preset is described in the returned
    problems, not thrown.
    """
    problems: list[str] = []

    if not isinstance(preset.name, str) or not preset.name.strip():
        problems.append("name must be a non-empty string")
    if not isinstance(preset.description, str) or not preset.description.strip():
        problems.append("description must be a non-empty string")

    if preset.workload not in WORKLOADS:
        problems.append(
            f"workload {preset.workload!r} is not one of the known classes {sorted(WORKLOADS)}"
        )

    curve_pairs: list[list[float]] | None = None
    try:
        curve_pairs = [[float(temp), float(pwm)] for temp, pwm in preset.points]
    except (TypeError, ValueError):
        problems.append("points must be a sequence of (temp_c, pwm_pct) pairs")

    if curve_pairs is not None:
        try:
            safety.validate_fan_curve(curve_pairs)
        except JsonRpcError as exc:
            problems.append(f"fan curve rejected by shared.safety: {exc.message}")

    if not _is_number(preset.engage_c) or not (
        FAN_PRESET_ENGAGE_MIN_C <= float(preset.engage_c) <= FAN_PRESET_ENGAGE_MAX_C
    ):
        problems.append(
            f"engage_c {preset.engage_c!r} is outside"
            f" [{FAN_PRESET_ENGAGE_MIN_C}, {FAN_PRESET_ENGAGE_MAX_C}]"
        )

    if not _is_number(preset.hysteresis_c) or not (
        FAN_PRESET_HYSTERESIS_MIN_C <= float(preset.hysteresis_c) <= FAN_PRESET_HYSTERESIS_MAX_C
    ):
        problems.append(
            f"hysteresis_c {preset.hysteresis_c!r} is outside"
            f" [{FAN_PRESET_HYSTERESIS_MIN_C}, {FAN_PRESET_HYSTERESIS_MAX_C}]"
        )

    if curve_pairs and _is_number(preset.engage_c):
        first_temp = curve_pairs[0][0]
        if first_temp > float(preset.engage_c):
            problems.append(
                f"first curve point {first_temp:g} C is above engage_c"
                f" {float(preset.engage_c):g} C, so the fan never gets a chance"
                " to spin before the controller engages"
            )

    if curve_pairs and preset.workload in QUIET_PRESET_WORKLOADS:
        first_temp, first_pwm = curve_pairs[0]
        if first_temp > FAN_PRESET_ZERO_MAX_C or first_pwm != 0.0:
            problems.append(
                f"quiet preset {preset.workload!r} must run the fan to 0 at or"
                f" below {FAN_PRESET_ZERO_MAX_C:g} C, but its first curve point"
                f" is {first_temp:g} C at {first_pwm:g} % pwm"
            )

    if not curve_pairs:
        problems.append(
            f"curve must reach {FAN_PRESET_MIN_TOP_TEMP_C:g} C so the fan is"
            " still commanding airflow at the hot end"
        )
    elif curve_pairs[-1][0] < FAN_PRESET_MIN_TOP_TEMP_C:
        problems.append(
            f"curve top temperature {curve_pairs[-1][0]:g} C is below"
            f" {FAN_PRESET_MIN_TOP_TEMP_C:g} C, so a preset would leave the"
            " card under-cooled at the hot end"
        )

    return tuple(problems)


def describe_preset(preset: FanPreset) -> str:
    """One readable sentence describing a preset, never an empty string.

    Includes the workload, the curve, the engage and hysteresis thresholds,
    whether the preset currently validates clean, and the preset's own
    description.
    """
    curve = ", ".join(_format_point(point) for point in preset.points)
    problems = validate_preset(preset)
    if problems:
        status = "INVALID: " + "; ".join(problems)
    else:
        status = "valid"
    return (
        f"{preset.name} ({preset.workload}): curve {curve}"
        f" | engage {preset.engage_c:g} C, hysteresis {preset.hysteresis_c:g} C"
        f" | {status} | {preset.description}"
    )


def to_fan_dict(preset: FanPreset) -> dict[str, Any]:
    """Shape a preset into a plain, JSON-serialisable fan dict.

    Only shapes data: the result is a fresh dict with fresh nested lists, so a
    caller can mutate it freely without touching the module's own preset. The
    shape mirrors shared.protocol.FanState for the curve fields (mode, pwm_pct,
    curve) and adds the engage and hysteresis thresholds alongside them.
    """
    return {
        "mode": FAN_MODE_CURVE,
        "pwm_pct": None,
        "curve": [[float(temp), float(pwm)] for temp, pwm in preset.points],
        "engage_c": float(preset.engage_c),
        "hysteresis_c": float(preset.hysteresis_c),
        "name": preset.name,
        "workload": preset.workload,
    }

"""Fan-curve presets for RadeonTune, one per workload class.

Each preset is an engineering starting point, not a measured optimum. Every
curve is derived from a 7-point curve known to work on this card
(40:0, 46:21, 54:30, 64:43, 75:54, 86:68, 99:89) and from the hardware's
documented behaviour.

What a curve can and cannot do on this card, because the difference is easy to
get backwards. Measured 2026-09-14 on the R9700:

- There is no hwmon pwm1_enable. Curves go through gpu_od/fan_ctrl/fan_curve,
  writing an anchor selects manual mode, and resetting the table ("r") hands
  control back to the firmware.
- The table's own floor is 30 % (`FAN_CURVE(fan speed)`), and the kernel
  refuses a fan-curve write containing pwm=0 with EINVAL, in any slot. A 0 is
  still a valid curve *value* and nothing in this project silently raises it;
  it simply cannot be committed to this card's table. A curve that contains
  one is refused by the daemon with a message that names the constraint.
- True 0 RPM is firmware-owned: the firmware's own automatic mode stops the
  fan at idle, and the daemon reaches 0 by leaving the table with the firmware
  below FAN_PRESET_FIRMWARE_MAX_C (the owner's 35 C engage threshold). At or
  above it the configured curve is committed, and at or below (threshold minus
  hysteresis) the table is released again.
- gpu_od/fan_ctrl/fan_zero_rpm_enable exists but writes to it return ENOTSUPP.
  That is a statement about that attribute: zero RPM cannot be switched on
  through that knob.
- The card also reaches 0 RPM when it suspends into D3cold, because a
  suspended card is not driving its fan. That is a property of the POWER STATE
  and a separate mechanism; it is not a precondition for a stopped fan, and it
  is not the only way to stop one.

So a preset is a cooling policy, and every preset curve must be one this card
can actually take: no pwm of 0, nothing below the table's 30 % floor. Whether
the fan has stopped is a READING, never an intent: the RPM the device reports
back is the answer, and this module never prints one.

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
#: value; above FAN_ENGAGE_C_MAX the controller would only engage inside the
#: thermal emergency band, which is far too late.
FAN_PRESET_ENGAGE_MIN_C = 0.0
FAN_PRESET_ENGAGE_MAX_C = float(safety.FAN_ENGAGE_C_MAX)

#: Hysteresis must be a real, sane band. Negative hysteresis is meaningless,
#: and a band wider than 25 C would keep the fan running long after the load
#: has gone.
FAN_PRESET_HYSTERESIS_MIN_C = 0.0
FAN_PRESET_HYSTERESIS_MAX_C = 25.0

#: A preset must reach the emergency junction temperature, so the curve is
#: still commanding airflow at the point the watchdog would trip. Capping the
#: curve below this leaves the card under-cooled when it matters most.
FAN_PRESET_MIN_TOP_TEMP_C = float(safety.THERMAL_EMERGENCY_JUNCTION_C)

#: The card's OD fan table floor, percent (measured 2026-09-14: the table's
#: `FAN_CURVE(fan speed)` range starts at 30 %, and the kernel refuses a 0
#: point with EINVAL). Every preset curve must be one this card can take, so
#: no preset may hold a value below this - and none holds a 0, because a 0
#: cannot be committed at all.
FAN_PRESET_TABLE_PWM_MIN_PCT = float(safety.FAN_CURVE_TABLE_PWM_MIN_PCT)

#: The owner's no-spin threshold, °C: at or below it the fan runs to 0 because
#: the table is left with the firmware. A quiet preset's own engage threshold
#: may not sit above it, so a quiet preset never asks for the table to be
#: committed inside the region the owner wants silent.
FAN_PRESET_FIRMWARE_MAX_C = float(safety.FAN_ENGAGE_C)

#: The presets whose intent is quiet/low-noise, and therefore the ones the
#: threshold rule above is a data rule for: validate_preset reports a quiet
#: preset whose engage_c sits above FAN_PRESET_FIRMWARE_MAX_C. Gaming and
#: inference trade noise for cooling and keep their own engage thresholds.
QUIET_PRESET_WORKLOADS: frozenset[str] = frozenset({WORKLOAD_IDLE})

#: The hysteresis a preset ships with: the daemon's own default (3 C), so the
#: preset data and the controller's release band agree.
FAN_PRESET_HYSTERESIS_DEFAULT_C = float(safety.FAN_HYSTERESIS_C)

#: The 7-point curve known to work on this card, rendered so this card's table
#: can take it: the two points that sat below the table's floor in the
#: historical shape (0 at 40 C, 21 at 46 C) are lifted onto the floor (30 %),
#: the first point opens at the engage threshold, and every other value is
#: unchanged. The shape above 54 C is the original one. A preset that departs
#: from it must say in its description what it is trading.
WORKING_CURVE: tuple[tuple[float, float], ...] = (
    (35.0, 30.0),
    (46.0, 30.0),
    (54.0, 30.0),
    (64.0, 43.0),
    (75.0, 54.0),
    (86.0, 68.0),
    (99.0, 89.0),
)

#: The pwm floor a preset's curve may reach, in percent: 0. A curve point of 0
#: is valid *data* and nothing in this project raises it, but it cannot be
#: committed to this card's table (see FAN_PRESET_TABLE_PWM_MIN_PCT), so no
#: shipped preset holds one.
CURVE_PWM_MIN_PCT = 0.0

#: Measured 2026-09-14: a 0 in a curve cannot be committed to this card's OD
#: table, so a curve cannot stop the fan here; the firmware can, and does, at
#: idle. An earlier revision of this module asserted the opposite; the
#: measurement replaced that claim, and this named fact is here so callers and
#: tests read it rather than re-deriving it from a curve.
CURVE_CAN_STOP_FAN = False

#: True, and the mechanism that actually stops the fan: the firmware's own
#: automatic mode reaches true 0 RPM at idle, which the daemon uses by leaving
#: the table with the firmware below the engage threshold.
FIRMWARE_STOPS_FAN_AT_IDLE = True

#: True, and a DIFFERENT mechanism from a stopped-by-firmware fan: a suspended
#: card is not driving its fan, so suspending into D3cold also reaches 0 RPM.
#: It is not required for a stopped fan and a curve does not depend on it.
FAN_STOPS_ON_D3COLD = True


@dataclasses.dataclass(frozen=True)
class FanPreset:
    """One immutable cooling preset for a workload class.

    `workload` is one of shared.profiles.WORKLOAD_INFERENCE,
    WORKLOAD_GAMING or WORKLOAD_IDLE. `points` is a tuple of
    (temp_c, pwm_pct) pairs, low temperature first. `engage_c` is the
    junction temperature at or above which the daemon's curve controller
    commits the curve; below (engage_c - hysteresis_c) it releases the table
    back to the firmware, whose own automatic mode reaches true 0 RPM at
    idle. A curve point may not hold a pwm below the table's own floor (30 %,
    and a 0 is refused by the kernel outright), so the below-threshold
    no-spin region is expressed by `engage_c` and never by a 0 curve point.
    `hysteresis_c` is the band the controller holds before it disengages
    again.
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
            (35.0, 30.0),
            (46.0, 32.0),
            (54.0, 40.0),
            (64.0, 52.0),
            (75.0, 64.0),
            (86.0, 78.0),
            (99.0, 96.0),
        ),
        engage_c=FAN_PRESET_FIRMWARE_MAX_C,
        hysteresis_c=FAN_PRESET_HYSTERESIS_DEFAULT_C,
        description=(
            "Long steady soak for an inference server that holds the card at"
            " its power cap for hours. Reaches meaningful airflow earlier than"
            " the working curve (32 percent at 46 C against 30) and holds a"
            " higher pwm at every shared temperature, so it trades more fan"
            " noise for lower junction temperature. The table's floor is 30"
            " percent, so nothing in the curve can go below that, and below the"
            " 35 C engage threshold the table is left with the firmware, which"
            " reaches true 0 RPM at idle."
        ),
    ),
    WORKLOAD_GAMING: FanPreset(
        workload=WORKLOAD_GAMING,
        name="Gaming burst",
        points=WORKING_CURVE,
        engage_c=FAN_PRESET_FIRMWARE_MAX_C,
        hysteresis_c=FAN_PRESET_HYSTERESIS_DEFAULT_C,
        description=(
            "Bursty gaming load. The exact 7-point curve known to work on this"
            " card (40:0, 46:21, 54:30, 64:43, 75:54, 86:68, 99:89), rendered"
            " for this card's table: the two points that sat below the table's"
            " 30 percent floor are lifted onto it, the curve opens at the 35 C"
            " engage threshold, and everything from 54 C up is unchanged. The"
            " table cannot hold their old 0 and 21, and the region below 35 C"
            " is firmware-owned anyway, so the visible shape is the same and"
            " nothing is traded away from the working curve."
        ),
    ),
    WORKLOAD_IDLE: FanPreset(
        workload=WORKLOAD_IDLE,
        name="Quiet idle",
        points=(
            (35.0, 30.0),
            (58.0, 30.0),
            (72.0, 40.0),
            (86.0, 62.0),
            (95.0, 82.0),
        ),
        engage_c=FAN_PRESET_FIRMWARE_MAX_C,
        hysteresis_c=FAN_PRESET_HYSTERESIS_DEFAULT_C,
        description=(
            "Quiet idle. The gentlest curve this card's table can hold: flat on"
            " the 30 percent floor from 35 C to 58 C (30 percent is the table's"
            " own floor; the kernel refuses anything below it, a 0 included),"
            " then a slow ramp that stays under the working curve until the top,"
            " where it still meets the 80 percent floor above 90 C so a sudden"
            " load is cooled. Below the 35 C engage threshold the fan table is"
            " left with the firmware, and that is what reaches true 0 RPM at"
            " idle: the 0 is the firmware's, not a table point. Whether the fan"
            " has stopped is a reading, so the reported RPM says what the device"
            " did; this text claims nothing about it."
        ),
    ),
}


# User-facing policy names are intentionally separate from workload classes.
# The former are stable choices suitable for UI and IPC; the latter describe
# observed workload evidence.  Keeping this table as aliases prevents a second
# set of hand-maintained curves from drifting out of validation.
FAN_POLICY_AI_SUSTAINED = "ai-sustained"
FAN_POLICY_GAMING = "gaming"
FAN_POLICY_QUIET = "quiet"
FAN_POLICY_STOCK = "stock"

FAN_POLICY_NAMES = (
    FAN_POLICY_AI_SUSTAINED,
    FAN_POLICY_GAMING,
    FAN_POLICY_QUIET,
    FAN_POLICY_STOCK,
)

_POLICY_PRESET_WORKLOADS: dict[str, str] = {
    FAN_POLICY_AI_SUSTAINED: WORKLOAD_INFERENCE,
    FAN_POLICY_GAMING: WORKLOAD_GAMING,
    FAN_POLICY_QUIET: WORKLOAD_IDLE,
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


def fan_policy_names() -> tuple[str, ...]:
    """Return stable user-facing fan-policy names in display order.

    ``stock`` is present even though it has no curve: it returns control to
    firmware automatic mode rather than inventing a zero-PWM curve.
    """
    return FAN_POLICY_NAMES


def preset_for_policy(name: str) -> FanPreset | None:
    """Return the validated preset behind a user-facing policy, if any.

    ``stock`` and unknown names deliberately return ``None``.  Stock is not
    an idle curve; it means firmware automatic mode owns the fan table.
    """
    workload = _POLICY_PRESET_WORKLOADS.get(name)
    return PRESETS.get(workload) if workload is not None else None


def fan_policy_fan_dict(name: str) -> dict[str, Any] | None:
    """Shape a policy into daemon fan fields without doing I/O.

    The curve policies reuse :func:`to_fan_dict` exactly.  ``stock`` is the
    explicit firmware-release request, never a zero-PWM curve.  Unknown names
    return ``None`` so callers must reject them instead of guessing.
    """
    if name == FAN_POLICY_STOCK:
        return {"mode": "auto", "pwm_pct": None, "curve": None}
    preset = preset_for_policy(name)
    return to_fan_dict(preset) if preset is not None else None


def validate_preset(preset: FanPreset) -> tuple[str, ...]:
    """Return every problem with a preset as a tuple of strings, empty if clean.

    The fan curve itself is checked by the project's own validator,
    shared.safety.validate_fan_curve, and its rejection is reported verbatim.
    On top of that this adds the preset-specific rules: the workload must be a
    known class, engage_c must be inside [0, 95] C, hysteresis_c inside
    [0, 25] C, the first curve point must not sit above the engage
    temperature (otherwise the fan never gets a chance to spin before the
    controller engages), every pwm must be one this card's fan table can take
    (at least FAN_PRESET_TABLE_PWM_MIN_PCT: the table's floor is 30 % and the
    kernel refuses a 0 point with EINVAL, so a preset may hold neither), a
    quiet preset's engage_c must sit at or below FAN_PRESET_FIRMWARE_MAX_C
    (the owner's 35 C no-spin threshold, below which the fan is firmware-owned),
    and the curve must reach the emergency junction temperature so the fan is
    still commanding airflow at the hot end.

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
        if _is_number(preset.engage_c) and float(preset.engage_c) > FAN_PRESET_FIRMWARE_MAX_C:
            problems.append(
                f"quiet preset {preset.workload!r} must not hold the fan table below"
                f" {FAN_PRESET_FIRMWARE_MAX_C:g} C (the fan is firmware-owned there and"
                f" reaches 0 RPM), but its engage_c is {float(preset.engage_c):g} C"
            )

    if curve_pairs:
        # Every point has to be one this card's table can take. The table's
        # floor is 30 % and the kernel refuses a 0 point with EINVAL, so a
        # preset holding either could never be applied.
        below_floor = [
            (temp, pwm) for temp, pwm in curve_pairs if pwm < FAN_PRESET_TABLE_PWM_MIN_PCT
        ]
        if below_floor:
            values = ", ".join(f"{temp:g} C at {pwm:g} %" for temp, pwm in below_floor)
            problems.append(
                f"every curve point must be one this card's fan table can take"
                f" (at least {FAN_PRESET_TABLE_PWM_MIN_PCT:g} %: the table's floor is"
                f" {FAN_PRESET_TABLE_PWM_MIN_PCT:g} % and the kernel refuses a 0 point"
                f" with EINVAL), but this curve holds {values}; the <= "
                f"{FAN_PRESET_FIRMWARE_MAX_C:g} C no-spin region is firmware-owned and"
                f" needs no curve point"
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

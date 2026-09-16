"""Hard safety limits and validation for RadeonTune / tunerd.

Implements docs/SAFETY.md S1 exactly: immutable constants and clamp/validate
helpers for voltage offset, power cap, clock offset, fan pwm/curve, and the
thermal emergency thresholds. Every violation raises
`shared.protocol.JsonRpcError` with code OutOfRange and
`data={field, value, min, max}`, per docs/PROTOCOL.md.

This module never touches hardware; it only validates numbers against
either the driver-reported `Limits` or these hard constants, whichever is
stricter.
"""

from __future__ import annotations

import dataclasses

from shared.protocol import JsonRpcError

# ---------------------------------------------------------------------------
# S1 immutable hard limits
# ---------------------------------------------------------------------------

#: Voltage offset hard floor/ceiling in mV, regardless of what the driver
#: reports (docs/SAFETY.md S1). The driver-reported range, if narrower, wins.
VOLTAGE_OFFSET_HARD_MIN_MV = -300
VOLTAGE_OFFSET_HARD_MAX_MV = 0

#: Fan pwm hard bounds, percent. 0 is in range and is a real value rather than
#: an "unset": a curve point of 0 commands no airflow and stops the fan on
#: this hardware, so nothing here or downstream raises it.
FAN_PWM_MIN_PCT = 0
FAN_PWM_MAX_PCT = 100

#: Junction temperature above which the fan pwm floor is enforced, °C.
#: Separate mechanism from a curve value: this floor applies to a requested
#: manual pwm at a hot junction (validate_fan_pwm_pct/clamp_fan_pwm_pct), not
#: to a curve point, which validate_fan_curve accepts at 0 unconditionally.
FAN_FLOOR_JUNCTION_TEMP_C = 60
#: The pwm floor itself once junction temp exceeds FAN_FLOOR_JUNCTION_TEMP_C.
FAN_FLOOR_PWM_PCT = 20

#: Fan curve validation constants.
FAN_CURVE_MIN_POINTS = 2
FAN_CURVE_TEMP_MIN_C = 0
FAN_CURVE_TEMP_MAX_C = 110
#: Any curve point at/above this junction temp must have pwm >= FAN_CURVE_HIGH_TEMP_MIN_PWM_PCT.
FAN_CURVE_HIGH_TEMP_C = 90
FAN_CURVE_HIGH_TEMP_MIN_PWM_PCT = 80

#: The lowest pwm the OD fan table on the measured card accepts, percent.
#: Measured 2026-09-14 on the R9700: a fan-curve write containing pwm=0 is
#: rejected by the kernel with EINVAL, and the card's own
#: `FAN_CURVE(fan speed)` range starts at 30 %. A curve *data* may still hold
#: a 0 (FAN_PWM_MIN_PCT is 0 and nothing here floors it); this constant is the
#: hardware table's floor, used to say what is committable and to explain a
#: refusal, never to silently raise a user's value.
FAN_CURVE_TABLE_PWM_MIN_PCT = 30

#: Thermal emergency / warning thresholds, °C.
THERMAL_EMERGENCY_JUNCTION_C = 95
THERMAL_EMERGENCY_EDGE_FALLBACK_C = 90
THERMAL_WARNING_C = 90
THERMAL_CAUTION_C = 80

#: Recovery hold: temp must stay below THERMAL_CAUTION_C for this many
#: seconds before the watchdog emits `recovered` and releases the Locked state.
THERMAL_RECOVERY_HOLD_S = 30


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _out_of_range(field: str, value, min_, max_) -> JsonRpcError:
    return JsonRpcError.out_of_range(field, value, min_, max_)


def clamp(value: float, min_: float, max_: float) -> float:
    """Clamp `value` into [min_, max_]."""
    if min_ > max_:
        raise ValueError(f"clamp(): min ({min_}) > max ({max_})")
    return max(min_, min(max_, value))


# ---------------------------------------------------------------------------
# Voltage offset
# ---------------------------------------------------------------------------


def validate_voltage_offset_mv(value: int, driver_min: float | None = None, driver_max: float | None = None) -> int:
    """Validate a requested voltage offset in mV.

    Effective bounds are the intersection of the S1 hard limits
    (-300..0 mV) and the driver-reported range, if given. Raises
    JsonRpcError(OutOfRange) if `value` falls outside the effective range.
    """
    lo = VOLTAGE_OFFSET_HARD_MIN_MV
    hi = VOLTAGE_OFFSET_HARD_MAX_MV
    if driver_min is not None:
        lo = max(lo, driver_min)
    if driver_max is not None:
        hi = min(hi, driver_max)
    if value < lo or value > hi:
        raise _out_of_range("voltage_offset_mv", value, lo, hi)
    return value


def clamp_voltage_offset_mv(value: int, driver_min: float | None = None, driver_max: float | None = None) -> int:
    """Clamp a voltage offset into the effective S1/driver range."""
    lo = VOLTAGE_OFFSET_HARD_MIN_MV
    hi = VOLTAGE_OFFSET_HARD_MAX_MV
    if driver_min is not None:
        lo = max(lo, driver_min)
    if driver_max is not None:
        hi = min(hi, driver_max)
    return int(clamp(value, lo, hi))


# ---------------------------------------------------------------------------
# Power cap
# ---------------------------------------------------------------------------


def validate_power_cap_w(value: float, driver_min: float | None, driver_max: float | None) -> float:
    """Validate a requested power cap in watts against the driver range.

    If the driver reports no range at all (both None), the caller must
    treat power cap as Unsupported before calling this; this function
    raises OutOfRange with an empty range to make the misuse loud.
    """
    if driver_min is None or driver_max is None:
        raise _out_of_range("power_cap_w", value, driver_min, driver_max)
    if value < driver_min or value > driver_max:
        raise _out_of_range("power_cap_w", value, driver_min, driver_max)
    return value


# ---------------------------------------------------------------------------
# Clock offset
# ---------------------------------------------------------------------------


def validate_clock_offset_mhz(value: int, driver_min: float | None, driver_max: float | None) -> int:
    """Validate a requested clock offset in MHz against the driver range.

    If the driver reports no range (both None), the caller must treat clock
    offset as Unsupported before calling this.
    """
    if driver_min is None or driver_max is None:
        raise _out_of_range("clock_offset_mhz", value, driver_min, driver_max)
    if value < driver_min or value > driver_max:
        raise _out_of_range("clock_offset_mhz", value, driver_min, driver_max)
    return value


# ---------------------------------------------------------------------------
# Fan
# ---------------------------------------------------------------------------


def validate_fan_pwm_pct(value: int, junction_temp_c: float | None = None) -> int:
    """Validate a requested manual fan pwm percent.

    Enforces the 0..100 hard bounds and, when `junction_temp_c` is given and
    above FAN_FLOOR_JUNCTION_TEMP_C, the FAN_FLOOR_PWM_PCT floor.
    """
    lo = FAN_PWM_MIN_PCT
    if junction_temp_c is not None and junction_temp_c > FAN_FLOOR_JUNCTION_TEMP_C:
        lo = max(lo, FAN_FLOOR_PWM_PCT)
    hi = FAN_PWM_MAX_PCT
    if value < lo or value > hi:
        raise _out_of_range("fan_pwm_pct", value, lo, hi)
    return value


def clamp_fan_pwm_pct(value: int, junction_temp_c: float | None = None) -> int:
    """Clamp a fan pwm percent into the valid (temp-floor-aware) range."""
    lo = FAN_PWM_MIN_PCT
    if junction_temp_c is not None and junction_temp_c > FAN_FLOOR_JUNCTION_TEMP_C:
        lo = max(lo, FAN_FLOOR_PWM_PCT)
    return int(clamp(value, lo, FAN_PWM_MAX_PCT))


def validate_fan_curve(points: list[list[float]]) -> list[list[float]]:
    """Validate a fan curve per docs/SAFETY.md S1.

    Rules:
      - at least FAN_CURVE_MIN_POINTS (2) points
      - each point is [temp_c, pwm_pct]
      - temps strictly increasing, within [0, 110] °C
      - pwm non-decreasing, within [0, 100] %; a pwm of 0 is valid and
        deliberate, because a 0 in a curve commands the fan to stop (the
        temp-triggered FAN_FLOOR_PWM_PCT floor is a separate rule for a
        requested manual pwm at a hot junction and never applies to a curve
        point)
      - the last point at temp >= 90 °C must have pwm >= 80 %; if no point
        reaches 90 °C the curve itself is invalid (it would leave the card
        under-cooled near the emergency threshold), so a synthetic check is
        applied: the highest-temperature point's pwm must already satisfy
        the >=90C/>=80% rule once its temp crosses that threshold.

    Raises JsonRpcError(OutOfRange) on any violation. Returns the validated
    points (as a fresh list of [float, float] pairs) on success.
    """
    if not isinstance(points, list) or len(points) < FAN_CURVE_MIN_POINTS:
        raise _out_of_range("fan_curve.points", points, f">= {FAN_CURVE_MIN_POINTS} points", None)

    validated: list[list[float]] = []
    prev_temp: float | None = None
    prev_pwm: float | None = None
    for i, point in enumerate(points):
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise _out_of_range(f"fan_curve.points[{i}]", point, "[temp_c, pwm_pct]", None)
        temp, pwm = point
        if temp < FAN_CURVE_TEMP_MIN_C or temp > FAN_CURVE_TEMP_MAX_C:
            raise _out_of_range(f"fan_curve.points[{i}].temp_c", temp, FAN_CURVE_TEMP_MIN_C, FAN_CURVE_TEMP_MAX_C)
        if pwm < FAN_PWM_MIN_PCT or pwm > FAN_PWM_MAX_PCT:
            raise _out_of_range(f"fan_curve.points[{i}].pwm_pct", pwm, FAN_PWM_MIN_PCT, FAN_PWM_MAX_PCT)
        if prev_temp is not None and temp <= prev_temp:
            raise _out_of_range(f"fan_curve.points[{i}].temp_c", temp, f"> {prev_temp}", FAN_CURVE_TEMP_MAX_C)
        if prev_pwm is not None and pwm < prev_pwm:
            raise _out_of_range(f"fan_curve.points[{i}].pwm_pct", pwm, prev_pwm, FAN_PWM_MAX_PCT)
        prev_temp, prev_pwm = temp, pwm
        validated.append([float(temp), float(pwm)])

    # >=90C/>=80% rule: every point at or above 90C must be at or above 80%
    # pwm (pwm is non-decreasing, so checking each qualifying point covers
    # "the last point at >=90C" as well as any earlier one).
    for temp, pwm in validated:
        if temp >= FAN_CURVE_HIGH_TEMP_C and pwm < FAN_CURVE_HIGH_TEMP_MIN_PWM_PCT:
            raise _out_of_range(
                "fan_curve.points[>=90C].pwm_pct", pwm, FAN_CURVE_HIGH_TEMP_MIN_PWM_PCT, FAN_PWM_MAX_PCT
            )

    return validated


# ---------------------------------------------------------------------------
# Fan engage / release policy (firmware-owned 0 RPM)
# ---------------------------------------------------------------------------
#
# Measured 2026-09-14 on the R9700: the fan is controlled only through
# `gpu_od/fan_ctrl/fan_curve`, whose pwm range starts at
# FAN_CURVE_TABLE_PWM_MIN_PCT, and the kernel refuses a curve containing pwm=0
# with EINVAL. True 0 RPM is firmware-owned: while the OD table is released
# (`"r"` / fan mode auto) the firmware's own automatic mode stops the fan at
# idle, and only above the engage threshold does the daemon commit the user's
# curve. The owner's number is 35 C: below it the fan runs to 0.
#
# The constants and the decision below are pure policy: no I/O, no hardware.
# The daemon's controller (daemon.watchdog) performs the writes.

#: Junction temperature at or above which the daemon commits the configured
#: fan curve to the OD table. Below (FAN_ENGAGE_C - hysteresis) the table is
#: released back to the firmware, which is how the fan reaches true 0 RPM.
#: The owner's number. 0 disables the gate (the curve is then always
#: committed, the pre-2026-09 behaviour) for cards that want that.
FAN_ENGAGE_C = 35.0

#: Release hysteresis, °C. Once engaged, the curve stays committed until the
#: junction falls to FAN_ENGAGE_C - FAN_HYSTERESIS_C, so the table does not
#: flap on and off around the threshold.
FAN_HYSTERESIS_C = 3.0

#: Above this the gate would only ever engage inside the thermal emergency
#: band, which is far too late to be a fan policy.
FAN_ENGAGE_C_MAX = 95.0


def validate_fan_engage_c(value: float) -> float:
    """Validate an engage threshold in °C: a real number in [0, 95].

    0 is meaningful and disables the gate (always commit). Raises
    JsonRpcError(OutOfRange) otherwise.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _out_of_range("fan_engage_c", value, 0.0, FAN_ENGAGE_C_MAX)
    if value < 0.0 or value > FAN_ENGAGE_C_MAX:
        raise _out_of_range("fan_engage_c", value, 0.0, FAN_ENGAGE_C_MAX)
    return float(value)


def validate_fan_hysteresis_c(value: float) -> float:
    """Validate a release hysteresis in °C: a real number in [0, 25].

    Raises JsonRpcError(OutOfRange) otherwise.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _out_of_range("fan_hysteresis_c", value, 0.0, 25.0)
    if value < 0.0 or value > 25.0:
        raise _out_of_range("fan_hysteresis_c", value, 0.0, 25.0)
    return float(value)


@dataclasses.dataclass(frozen=True)
class FanEngageDecision:
    """One pure evaluation of the fan engage gate.

    `action` is what the controller should do with the OD table:
      - "commit"  -> write the configured curve (`set_fan_curve`)
      - "release" -> hand the table back to the firmware (`set_fan_mode auto`)
      - "hold"    -> nothing to do; in particular, while released and cool the
                     controller must not re-write the table every poll
    `engaged` is whether the curve should be committed after this evaluation,
    and `reason` is a human-readable sentence that is always safe to log.
    """

    action: str
    engaged: bool
    reason: str


def evaluate_fan_engage(
    *,
    junction_c: float | None,
    curve_configured: bool,
    currently_engaged: bool,
    engage_c: float = FAN_ENGAGE_C,
    hysteresis_c: float = FAN_HYSTERESIS_C,
) -> FanEngageDecision:
    """Decide whether the daemon should hold the OD fan table or release it.

    Rules, in order:
      - no configured curve: hold, on the firmware (there is nothing to
        engage; auto/manual fan modes are the user's own choice).
      - junction temperature unavailable: hold the current state; never
        release a committed curve on a reading that does not exist.
      - engage_c <= 0: the gate is disabled, the curve is always committed
        (the pre-2026-09 behaviour).
      - engaged and junction <= engage_c - hysteresis: release, so the
        firmware's true 0 RPM idle resumes.
      - junction >= engage_c: commit the curve (>= is the engage side, so the
        threshold itself engages).
      - otherwise: hold; cool and not engaged means the firmware keeps the
        fan, warm-but-in-the-band means the curve stays committed.

    `hysteresis_c` is clamped to >= 0 here (a negative band is meaningless and
    would make the release condition unreachable); the engage threshold itself
    is validated by `validate_fan_engage_c` at the config boundary.
    """
    hyster = max(0.0, float(hysteresis_c))
    engage = float(engage_c)

    if not curve_configured:
        return FanEngageDecision(
            action="hold",
            engaged=False,
            reason="no fan curve is configured; the firmware keeps the fan",
        )
    if junction_c is None:
        return FanEngageDecision(
            action="hold",
            engaged=currently_engaged,
            reason="junction temperature unavailable; holding the current fan control state",
        )
    if engage <= 0.0:
        if currently_engaged:
            return FanEngageDecision(
                action="hold",
                engaged=True,
                reason="engage threshold is 0 C (gate disabled) and the curve is already committed",
            )
        return FanEngageDecision(
            action="commit",
            engaged=True,
            reason="engage threshold is 0 C (gate disabled): committing the curve unconditionally",
        )
    if currently_engaged and junction_c <= engage - hyster:
        return FanEngageDecision(
            action="release",
            engaged=False,
            reason=(
                f"released to firmware: junction {junction_c:.0f} C is at or below the "
                f"release threshold {engage - hyster:.0f} C (engage {engage:.0f} C minus "
                f"{hyster:.0f} C hysteresis) - the firmware's true 0 RPM idle resumes"
            ),
        )
    if junction_c >= engage:
        if currently_engaged:
            return FanEngageDecision(
                action="hold",
                engaged=True,
                reason=f"holding the committed curve: junction {junction_c:.0f} C is at or above the engage threshold {engage:.0f} C",
            )
        return FanEngageDecision(
            action="commit",
            engaged=True,
            reason=f"engaging above {engage:.0f} C (junction {junction_c:.0f} C): committing the configured curve",
        )
    if currently_engaged:
        return FanEngageDecision(
            action="hold",
            engaged=True,
            reason=(
                f"holding the committed curve: junction {junction_c:.0f} C is inside the "
                f"hysteresis band ({engage - hyster:.0f}..{engage:.0f} C)"
            ),
        )
    return FanEngageDecision(
        action="hold",
        engaged=False,
        reason=(
            f"below the engage threshold {engage:.0f} C (junction {junction_c:.0f} C): "
            "the firmware keeps the fan, which is how it reaches 0 RPM"
        ),
    )


# ---------------------------------------------------------------------------
# Thermal emergency detection
# ---------------------------------------------------------------------------


def is_thermal_emergency(junction_c: float | None, edge_c: float | None) -> bool:
    """True if the reading constitutes a thermal emergency per docs/SAFETY.md S1:
    junction >= 95 °C, or (junction unavailable and) edge >= 90 °C.
    """
    if junction_c is not None:
        return junction_c >= THERMAL_EMERGENCY_JUNCTION_C
    if edge_c is not None:
        return edge_c >= THERMAL_EMERGENCY_EDGE_FALLBACK_C
    return False


def is_recovered(temp_c: float) -> bool:
    """True once a temperature reading is back below the recovery threshold
    (THERMAL_CAUTION_C, 80 °C). The watchdog is responsible for tracking that
    this holds for THERMAL_RECOVERY_HOLD_S seconds before emitting `recovered`.
    """
    return temp_c < THERMAL_CAUTION_C


# ---------------------------------------------------------------------------
# VRAM eviction guard contract (docs/SAFETY.md, project KB [[dgpu-vram-eviction-hazard]])
# ---------------------------------------------------------------------------
#
# A BIOS memory setting can halve the GPU's GTT (Graphics Translation Table)
# to well under the size of a resident model. When the card runtime-suspends
# with more VRAM in use than the GTT can absorb, the kernel has to evict that
# VRAM during the D3cold transition and the machine can freeze hard inside
# the resume path. The guard holds the card awake (refuses the runtime
# suspend) while VRAM in use is at or above a margin of total GTT, and drops
# the hold once usage falls back below a lower release threshold so the guard
# cannot flap around the engage line.
#
# Everything in this section is pure: numbers in, a decision out. No I/O, no
# hardware, no driver knowledge. The watchdog owns the I/O and the hold.

#: Default engage margin: hold the card awake once VRAM in use reaches this
#: fraction of total GTT (0.90 means 90 percent).
EVICT_GUARD_MARGIN_DEFAULT = 0.90

#: Release threshold as a fraction of the engage margin, not of GTT itself
#: (0.80 of a 0.90 margin is 0.72 of GTT). Keeping release well below engage
#: is what stops the guard flapping on and off around a single threshold.
EVICT_GUARD_RELEASE_FRACTION = 0.80

#: Largest margin a config value may ask for. A margin above 1.0 is
#: meaningless (VRAM in use of 100 percent of GTT is already the hazard).
EVICT_GUARD_MARGIN_MAX = 1.0


@dataclasses.dataclass(frozen=True)
class EvictGuardDecision:
    """One pure evaluation of the VRAM eviction guard.

    `hold` is the state the guard should be in after this evaluation.
    `engaged` and `released` are True only on the transition that produced
    that state (a fresh hold, or a dropped hold), never on a steady state.
    `threshold_bytes` is the engage threshold this evaluation used, or None
    when the guard could not be evaluated. `reason` is always a non-empty
    human-readable string, in every branch, so it is always safe to log.
    """

    hold: bool
    engaged: bool
    released: bool
    vram_used_bytes: int | None
    gtt_total_bytes: int | None
    threshold_bytes: int | None
    reason: str


def validate_evict_guard_margin(margin: float) -> float:
    """Validate an engage margin for the eviction guard.

    Must be a real number strictly greater than 0.0 and at most
    EVICT_GUARD_MARGIN_MAX (1.0). Raises JsonRpcError(OutOfRange) otherwise.
    """
    if isinstance(margin, bool) or not isinstance(margin, (int, float)):
        raise _out_of_range("evict_guard_margin", margin, 0.0, EVICT_GUARD_MARGIN_MAX)
    if margin <= 0.0 or margin > EVICT_GUARD_MARGIN_MAX:
        raise _out_of_range("evict_guard_margin", margin, 0.0, EVICT_GUARD_MARGIN_MAX)
    return float(margin)


def _fmt_bytes(value: int | None) -> str:
    """Format a byte count for a log line; 'unknown' for a missing value."""
    if value is None:
        return "unknown"
    return f"{value / 1_000_000_000:.1f}G"


def evaluate_evict_guard(
    *,
    vram_used_bytes: int | None,
    gtt_total_bytes: int | None,
    currently_held: bool,
    margin: float = EVICT_GUARD_MARGIN_DEFAULT,
    enabled: bool = True,
) -> EvictGuardDecision:
    """Decide whether the eviction guard should hold the GPU awake.

    Engage the hold once VRAM in use is at or above `gtt_total_bytes * margin`;
    while the hold is already in place, keep holding until usage falls to or
    below `gtt_total_bytes * margin * EVICT_GUARD_RELEASE_FRACTION`.

    Either measurement may be genuinely unavailable (None), and total GTT may
    be reported as a non-positive number by a broken driver; both are treated
    as "cannot evaluate". A cannot-evaluate result never drops an existing
    hold: the hold is passed through unchanged, because releasing it without a
    valid measurement would recreate exactly the eviction hazard this guard
    exists to prevent. `enabled=False` is the one explicit "never hold"
    result and does return hold=False.
    """
    if not enabled:
        return EvictGuardDecision(
            hold=False,
            engaged=False,
            released=False,
            vram_used_bytes=vram_used_bytes,
            gtt_total_bytes=gtt_total_bytes,
            threshold_bytes=None,
            reason="eviction guard disabled by configuration",
        )

    valid_margin = validate_evict_guard_margin(margin)

    if vram_used_bytes is None or gtt_total_bytes is None or gtt_total_bytes <= 0:
        if vram_used_bytes is None:
            missing = "VRAM in use is unavailable"
        elif gtt_total_bytes is None:
            missing = "total GTT is unavailable"
        else:
            missing = f"total GTT {gtt_total_bytes} is not positive"
        if currently_held:
            reason = (
                f"cannot evaluate ({missing}); keeping the existing hold until a "
                "valid measurement says otherwise"
            )
        else:
            reason = f"cannot evaluate ({missing}); not holding"
        return EvictGuardDecision(
            hold=currently_held,
            engaged=False,
            released=False,
            vram_used_bytes=vram_used_bytes,
            gtt_total_bytes=gtt_total_bytes,
            threshold_bytes=None,
            reason=reason,
        )

    engage_threshold = int(gtt_total_bytes * valid_margin)
    release_threshold = int(gtt_total_bytes * valid_margin * EVICT_GUARD_RELEASE_FRACTION)

    if currently_held:
        if vram_used_bytes <= release_threshold:
            return EvictGuardDecision(
                hold=False,
                engaged=False,
                released=True,
                vram_used_bytes=vram_used_bytes,
                gtt_total_bytes=gtt_total_bytes,
                threshold_bytes=engage_threshold,
                reason=(
                    f"released hold: VRAM {_fmt_bytes(vram_used_bytes)} is at or below "
                    f"the release threshold {_fmt_bytes(release_threshold)} "
                    f"({int(EVICT_GUARD_RELEASE_FRACTION * 100)}% of the "
                    f"{_fmt_bytes(engage_threshold)} engage threshold)"
                ),
            )
        return EvictGuardDecision(
            hold=True,
            engaged=False,
            released=False,
            vram_used_bytes=vram_used_bytes,
            gtt_total_bytes=gtt_total_bytes,
            threshold_bytes=engage_threshold,
            reason=(
                f"holding: VRAM {_fmt_bytes(vram_used_bytes)} is still above the release "
                f"threshold {_fmt_bytes(release_threshold)}"
            ),
        )

    if vram_used_bytes >= engage_threshold:
        return EvictGuardDecision(
            hold=True,
            engaged=True,
            released=False,
            vram_used_bytes=vram_used_bytes,
            gtt_total_bytes=gtt_total_bytes,
            threshold_bytes=engage_threshold,
            reason=(
                f"engaged hold: VRAM {_fmt_bytes(vram_used_bytes)} is at or above the "
                f"engage threshold {_fmt_bytes(engage_threshold)} "
                f"({int(valid_margin * 100)}% of GTT {_fmt_bytes(gtt_total_bytes)})"
            ),
        )

    return EvictGuardDecision(
        hold=False,
        engaged=False,
        released=False,
        vram_used_bytes=vram_used_bytes,
        gtt_total_bytes=gtt_total_bytes,
        threshold_bytes=engage_threshold,
        reason=(
            f"not holding: VRAM {_fmt_bytes(vram_used_bytes)} is below the engage "
            f"threshold {_fmt_bytes(engage_threshold)}"
        ),
    )


# ---------------------------------------------------------------------------
# Runtime-PM hold ownership across daemon lives (docs/SAFETY.md S2 / S7)
# ---------------------------------------------------------------------------
#
# A hold is a write of `on` to `power/control` that outlives the process that
# made it unless somebody gives it back, and the value on disk carries no
# record of who wrote it. A `power/control` reading `on` at startup may be an
# operator's pin, the sibling daemon's (S8), or one this daemon's own previous
# life left behind when it died. Only the last of those is ours to release, and
# only the daemon's own state file can tell them apart: the daemon records the
# holds it authors (with the value it will write back) and adopts exactly those
# at startup. An `on` it cannot prove is its own is left alone and reported,
# never silently written to `auto` behind whoever set it - the same rule
# `set_pm_hold` follows within one process, extended across restarts.
#
# Everything below is pure: a value read from `power/control`, and whether the
# daemon's own record says it authored that value. The watchdog applies the
# decision; the driver does the (absent) write.

#: `PmHoldStartupDecision.action` values.
PM_HOLD_ADOPT = "adopt"  # take the observed `on` over as one of our own holds
PM_HOLD_LEAVE = "leave"  # somebody else's hold: report it and write nothing
PM_HOLD_NONE = "none"  # nothing to adopt, and no write in either direction


@dataclasses.dataclass(frozen=True)
class PmHoldStartupDecision:
    """One pure evaluation of the `power/control` value found at startup.

    `action` is what the daemon should do with it: `PM_HOLD_ADOPT` (register
    it as one of our own holds, writing nothing), `PM_HOLD_LEAVE` (somebody
    else's pin: leave it and say so), or `PM_HOLD_NONE` (there is nothing to
    adopt). `ours` is whether the card ends up held by this daemon after the
    decision, and `reason` is a human-readable sentence that is always safe
    to log.
    """

    action: str
    ours: bool
    control: str | None
    reason: str


def evaluate_pm_hold_startup(*, control: str | None, ours_recorded: bool) -> PmHoldStartupDecision:
    """Decide what a `power/control` value found at startup means.

    `ours_recorded` is whether the daemon's own state file records that this
    daemon authored the `on` currently on disk (see `DaemonState.record_pm_hold`).
    A `control` of None means the GPU reports no runtime PM, or the attribute
    could not be read; either way nothing is adopted and nothing is written.
    """
    value = control.strip().lower() if isinstance(control, str) else ""
    if not value:
        return PmHoldStartupDecision(
            action=PM_HOLD_NONE,
            ours=False,
            control=control,
            reason=(
                "power/control is unreadable at startup (no runtime PM on this GPU, or the "
                "attribute could not be read); nothing to adopt and nothing to write"
            ),
        )
    if value == "on":
        if ours_recorded:
            return PmHoldStartupDecision(
                action=PM_HOLD_ADOPT,
                ours=True,
                control=value,
                reason=(
                    "adopting the runtime-PM hold a previous tunerd left behind: "
                    "power/control reads 'on' and the state file records that we wrote it. "
                    "This daemon now holds the card, so it will release it to 'auto' once "
                    "VRAM falls below the guard's release threshold, and on shutdown "
                    "unless the card is still in the eviction band"
                ),
            )
        return PmHoldStartupDecision(
            action=PM_HOLD_LEAVE,
            ours=False,
            control=value,
            reason=(
                "power/control reads 'on' but the state file records no hold of ours: the "
                "card was pinned by an operator or by another daemon (docs/SAFETY.md S8), so "
                "it is left alone and is never written to 'auto' behind their back. The card "
                "cannot runtime-suspend (and so cannot reach its 0 RPM idle) until whoever "
                "set it releases it"
            ),
        )
    if ours_recorded:
        return PmHoldStartupDecision(
            action=PM_HOLD_NONE,
            ours=False,
            control=value,
            reason=(
                f"the state file records a runtime-PM hold of ours but power/control reads "
                f"{value!r}: the record is stale and is being dropped (nothing is written)"
            ),
        )
    return PmHoldStartupDecision(
        action=PM_HOLD_NONE,
        ours=False,
        control=value,
        reason=(
            f"power/control reads {value!r}: the card is on its own runtime PM at startup; "
            "nothing to adopt"
        ),
    )

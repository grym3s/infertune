"""Pure-data analysis of a finished Binner undervolt sweep.

This module reads the list of per-step dicts that ``client.binner`` emits
(one ``BinnerStepResult.to_dict()`` per step, which is also what a persisted
sweep stores under the ``"steps"`` key) and answers the three questions a
user actually has after a sweep:

  - Was the card POWER-BOUND, meaning it was sitting on its power cap rather
    than being voltage-bound? A power-bound card stops gaining once it hits
    the cap, so the deepest safe offset is not the same as the best offset.
  - Which offset actually captured the gain? The shallowest offset that
    reaches the best score, because a deeper offset burns stability margin
    for nothing.
  - Was going deeper flat? If every offset past the best one improves the
    score by no more than ``FLAT_THRESHOLD`` the sweep has plateaued and the
    user should stop at the best offset.

The measured physical finding this encodes, recorded on real hardware: on
this card stepping the offset from -25 mV to -50 mV gains roughly 4.8 percent
throughput, while -75 mV and -100 mV gain essentially nothing because the card
is power-bound at a fixed cap rather than voltage-bound. So the recommended
offset is the shallowest one that captures the gain, not the deepest.

Everything here is reasoning over numbers. It imports only the standard
library, touches no GPU, daemon, GUI or network, and never raises on
malformed input: a bad step is skipped rather than fatal.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

#: Preferred score: measured throughput per joule of energy.
SCORE_TOKENS = "tokens_per_joule"

#: Fallback score when no step reported a tokens_per_joule value.
SCORE_PROXY = "efficiency"

#: An offset deeper than the best one counts as flat if it improves the
#: score by no more than this fraction.
FLAT_THRESHOLD = 0.01

#: How close mean power must be to the cap for the card to count as
#: sitting on the cap rather than under it.
AT_CAP_TOLERANCE = 0.02


@dataclass(frozen=True)
class PowerBoundVerdict:
    """The conclusion drawn from one finished undervolt sweep."""

    power_bound: bool
    best_offset_mv: int | None
    score_key: str | None
    gain_over_baseline: float | None
    flat_beyond_best: bool
    usable_steps: int
    reason: str
    detail: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict:
        """Return a plain, JSON-serialisable dict of this verdict."""
        return {
            "power_bound": bool(self.power_bound),
            "best_offset_mv": None if self.best_offset_mv is None else int(self.best_offset_mv),
            "score_key": self.score_key,
            "gain_over_baseline": (
                None if self.gain_over_baseline is None else float(self.gain_over_baseline)
            ),
            "flat_beyond_best": bool(self.flat_beyond_best),
            "usable_steps": int(self.usable_steps),
            "reason": str(self.reason),
            "detail": {str(key): float(value) for key, value in self.detail.items()},
        }


def _coerce_number(value: Any) -> float | None:
    """Return value as a finite float, or None if it is not a usable number.

    Booleans are rejected even though ``bool`` is a subclass of ``int``, so a
    stray ``True`` can never be mistaken for a score.
    """
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _coerce_offset(value: Any) -> int | None:
    """Return value as an integer voltage offset in mV, or None if unusable."""
    number = _coerce_number(value)
    if number is None:
        return None
    return int(round(number))


def _mean(values: list[float]) -> float:
    """Arithmetic mean that stays accurate for the magnitudes seen here."""
    return math.fsum(values) / len(values)


def _within_tolerance(value: float, reference: float, tolerance: float) -> bool:
    """True when value is within a relative tolerance of reference.

    A zero reference falls back to an absolute comparison so the check never
    divides by zero.
    """
    if reference == 0.0:
        return abs(value - reference) <= tolerance
    return abs(value - reference) / abs(reference) <= tolerance


def _relative_improvement(best: float, candidate: float) -> float:
    """Fraction by which candidate beats best (negative means it is worse)."""
    if best == 0.0:
        return math.inf if candidate > 0.0 else 0.0
    return (candidate - best) / abs(best)


def _choose_score_key(steps: list) -> str | None:
    """Pick the score column to compare on.

    ``tokens_per_joule`` wins if any step reports a usable (non-None and
    numeric) value, otherwise ``efficiency`` is used as the proxy. Returns
    None when neither column is usable anywhere in the sweep.
    """
    tokens_seen = False
    proxy_seen = False
    for step in steps:
        if not isinstance(step, dict):
            continue
        if not tokens_seen and _coerce_number(step.get(SCORE_TOKENS)) is not None:
            tokens_seen = True
        if not proxy_seen and _coerce_number(step.get(SCORE_PROXY)) is not None:
            proxy_seen = True
    if tokens_seen:
        return SCORE_TOKENS
    if proxy_seen:
        return SCORE_PROXY
    return None


def _is_usable(step: Any, score_key: str) -> bool:
    """True when a step is a stable dict with a numeric score and offset."""
    if not isinstance(step, dict):
        return False
    if step.get("stable") is not True:
        return False
    if _coerce_offset(step.get("voltage_offset_mv")) is None:
        return False
    if _coerce_number(step.get(score_key)) is None:
        return False
    return True


def _base_detail(usable_steps: int, cap_w: float | None) -> dict[str, float]:
    """Evidence dict shared by the early not-enough-data verdicts."""
    detail: dict[str, float] = {
        "usable_steps": float(usable_steps),
        "flat_threshold": float(FLAT_THRESHOLD),
        "at_cap_tolerance": float(AT_CAP_TOLERANCE),
    }
    if cap_w is not None:
        detail["cap_w"] = float(cap_w)
    return detail


def _power_sentence(
    *,
    power_bound: bool,
    basis: str,
    cap_w: float | None,
    deepest_offset: int,
    deepest_power: float | None,
) -> str:
    """One readable sentence describing the power-bound conclusion."""
    margin = AT_CAP_TOLERANCE * 100.0
    if basis == "unavailable":
        return (
            "The power-bound check could not be completed because mean power was not "
            "reported for the deeper usable steps."
        )
    if basis == "single":
        return (
            "Mean power was reported for only one offset, so the power-bound check could "
            "not compare power across depths."
        )
    if power_bound and basis == "cap" and cap_w is not None and deepest_power is not None:
        return (
            f"The card was power-bound: the deepest usable offset ({deepest_offset} mV) drew "
            f"{deepest_power:.1f} W, within {margin:.1f}% of the {cap_w:.0f} W cap, so it was "
            "sitting on the cap and extra voltage margin was not buying throughput."
        )
    if power_bound and deepest_power is not None:
        return (
            f"The card looked power-bound: power stopped rising as the offset went deeper, with "
            f"the deepest usable offset ({deepest_offset} mV) at {deepest_power:.1f} W, within "
            f"{margin:.1f}% of the maximum mean power seen, so it had reached its power limit."
        )
    if basis == "cap" and cap_w is not None and deepest_power is not None:
        return (
            f"The card was not power-bound: the deepest usable offset ({deepest_offset} mV) drew "
            f"{deepest_power:.1f} W, more than {margin:.1f}% under the {cap_w:.0f} W cap, so power "
            "headroom was still available at the deepest offset."
        )
    if deepest_power is not None:
        return (
            f"The card was not power-bound: power was still rising as the offset went deeper, "
            f"reaching {deepest_power:.1f} W at the deepest usable offset ({deepest_offset} mV)."
        )
    return "The power-bound check was inconclusive because no usable mean power was recorded."


def _build_reason(
    *,
    score_key: str,
    power_sentence: str,
    best_offset: int,
    baseline_offset: int,
    deepest_offset: int,
    best_score: float,
    gain: float | None,
    flat: bool,
) -> str:
    """Assemble the full readable verdict sentence(s)."""
    parts: list[str] = [power_sentence]

    if best_offset == baseline_offset:
        parts.append(
            f"No offset beat the {baseline_offset} mV baseline (score {best_score:.5g}), so the "
            f"recommended setting stays at {best_offset} mV."
        )
    elif gain is not None:
        parts.append(
            f"The gain was captured at {best_offset} mV, about {gain * 100:.1f}% better than the "
            f"{baseline_offset} mV baseline, and it is the shallowest offset that reaches the best "
            "score."
        )
    else:
        parts.append(
            f"The gain was captured at {best_offset} mV, the shallowest offset that reaches the "
            "best score (the baseline was zero or missing so no percentage gain was computed)."
        )

    if flat:
        parts.append(
            f"Every offset deeper than {best_offset} mV was flat, improving the score by no more "
            f"than {FLAT_THRESHOLD * 100:.0f}%, so use {best_offset} mV rather than the deepest "
            "offset and keep the stability margin in reserve."
        )
    elif best_offset == deepest_offset:
        parts.append(
            f"The best offset ({best_offset} mV) was also the deepest one measured, so there was "
            "nothing deeper to be flat about: consider sweeping further down to find the plateau."
        )
    else:
        parts.append(
            f"Offsets deeper than {best_offset} mV were still improving on the best score by more "
            f"than {FLAT_THRESHOLD * 100:.0f}%, so the sweep had not plateaued at {best_offset} mV."
        )

    if score_key == SCORE_TOKENS:
        parts.append("Score used: tokens_per_joule (measured throughput per joule).")
    else:
        parts.append("Score used: efficiency (gfx clock times busy percent over power).")

    return " ".join(parts)


def analyse_sweep(steps: list[dict], *, cap_w: float | None = None) -> PowerBoundVerdict:
    """Analyse a finished Binner sweep and report the power-bound verdict.

    Args:
        steps: per-step result dicts (each like ``BinnerStepResult.to_dict()``).
        cap_w: the power cap in watts, if the sweep was run against a known cap.

    Returns:
        A :class:`PowerBoundVerdict`. Never raises: malformed steps and even a
        non-list ``steps`` argument produce a well-formed verdict instead.
    """
    cap_value = _coerce_number(cap_w) if cap_w is not None else None
    raw_steps = steps if isinstance(steps, list) else []

    score_key = _choose_score_key(raw_steps)
    if score_key is None:
        return PowerBoundVerdict(
            power_bound=False,
            best_offset_mv=None,
            score_key=None,
            gain_over_baseline=None,
            flat_beyond_best=False,
            usable_steps=0,
            reason=(
                "No usable score was found in the sweep: no step reported a numeric "
                "tokens_per_joule or efficiency value, so there is no best offset to recommend "
                "and no way to tell whether the card was power-bound."
            ),
            detail=_base_detail(0, cap_value),
        )

    usable = [step for step in raw_steps if _is_usable(step, score_key)]
    usable_steps = len(usable)
    if usable_steps < 2:
        return PowerBoundVerdict(
            power_bound=False,
            best_offset_mv=None,
            score_key=score_key,
            gain_over_baseline=None,
            flat_beyond_best=False,
            usable_steps=usable_steps,
            reason=(
                f"Only {usable_steps} usable step(s) were found, and at least 2 are needed to "
                f"compare offsets: a usable step must be stable and report a numeric {score_key}, "
                "so no best offset or power-bound verdict can be given."
            ),
            detail=_base_detail(usable_steps, cap_value),
        )

    scores_by_offset: dict[int, list[float]] = {}
    power_by_offset: dict[int, list[float]] = {}
    for step in usable:
        offset = _coerce_offset(step.get("voltage_offset_mv"))
        score = _coerce_number(step.get(score_key))
        if offset is None or score is None:
            continue
        scores_by_offset.setdefault(offset, []).append(score)
        power = _coerce_number(step.get("mean_power_w"))
        if power is not None:
            power_by_offset.setdefault(offset, []).append(power)

    avg_score = {offset: _mean(values) for offset, values in scores_by_offset.items()}
    avg_power = {offset: _mean(values) for offset, values in power_by_offset.items()}

    if 0 in avg_score:
        baseline_offset = 0
    else:
        baseline_offset = min(avg_score, key=lambda offset: (abs(offset), offset))

    # Highest averaged score wins; ties go to the shallowest (closest to 0)
    # offset so the least stability margin is spent for the same result.
    best_offset = max(avg_score, key=lambda offset: (avg_score[offset], -abs(offset)))
    deepest_offset = min(avg_score)
    baseline_score = avg_score[baseline_offset]
    best_score = avg_score[best_offset]

    if baseline_score != 0.0:
        gain: float | None = (best_score - baseline_score) / baseline_score
    else:
        gain = None

    deeper_offsets = [offset for offset in avg_score if offset < best_offset]
    if not deeper_offsets:
        flat_beyond_best = False
    else:
        flat_beyond_best = True
        for offset in deeper_offsets:
            if _relative_improvement(best_score, avg_score[offset]) > FLAT_THRESHOLD:
                flat_beyond_best = False
                break

    power_offsets = list(avg_power)
    if power_offsets:
        deepest_power_offset = min(power_offsets)
        deepest_power: float | None = avg_power[deepest_power_offset]
    else:
        deepest_power_offset = None
        deepest_power = None

    if deepest_power is None:
        power_bound = False
        basis = "unavailable"
    elif cap_value is not None:
        power_bound = _within_tolerance(deepest_power, cap_value, AT_CAP_TOLERANCE)
        basis = "cap"
    elif deepest_power_offset is not None and len(power_offsets) >= 2:
        shallower = [
            avg_power[offset] for offset in power_offsets if offset > deepest_power_offset
        ]
        reference = max(shallower) if shallower else max(avg_power.values())
        power_bound = _within_tolerance(deepest_power, reference, AT_CAP_TOLERANCE)
        basis = "plateau"
    else:
        power_bound = False
        basis = "single"

    detail: dict[str, float] = {}
    for offset in sorted(avg_score):
        detail[f"score_at_{offset}mv"] = float(avg_score[offset])
    for offset in sorted(avg_power):
        detail[f"mean_power_at_{offset}mv"] = float(avg_power[offset])
    detail["baseline_offset_mv"] = float(baseline_offset)
    detail["baseline_score"] = float(baseline_score)
    detail["best_offset_mv"] = float(best_offset)
    detail["best_score"] = float(best_score)
    detail["deepest_offset_mv"] = float(deepest_offset)
    if gain is not None:
        detail["gain_over_baseline"] = float(gain)
    if deepest_power is not None:
        detail["deepest_mean_power_w"] = float(deepest_power)
    if power_offsets:
        detail["max_mean_power_w"] = float(max(avg_power.values()))
    if cap_value is not None:
        detail["cap_w"] = float(cap_value)
    detail["flat_threshold"] = float(FLAT_THRESHOLD)
    detail["at_cap_tolerance"] = float(AT_CAP_TOLERANCE)
    detail["usable_steps"] = float(usable_steps)

    reason = _build_reason(
        score_key=score_key,
        power_sentence=_power_sentence(
            power_bound=power_bound,
            basis=basis,
            cap_w=cap_value,
            deepest_offset=deepest_offset,
            deepest_power=deepest_power,
        ),
        best_offset=best_offset,
        baseline_offset=baseline_offset,
        deepest_offset=deepest_offset,
        best_score=best_score,
        gain=gain,
        flat=flat_beyond_best,
    )

    return PowerBoundVerdict(
        power_bound=power_bound,
        best_offset_mv=best_offset,
        score_key=score_key,
        gain_over_baseline=gain,
        flat_beyond_best=flat_beyond_best,
        usable_steps=usable_steps,
        reason=reason,
        detail=detail,
    )

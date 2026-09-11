"""VRAM headroom: how much room is left between the VRAM a model has in use
and the VRAM eviction guard's engage margin of total GTT.

This module is the read-only counterpart of the guard in `shared.safety`. It
answers, in plain English, the three questions an AI user actually has:

  - does the loaded model fit in this card's GTT at all,
  - how close is the card to the margin at which the guard freezes the hold,
  - is the daemon currently holding the card awake, and why.

It is deliberately pure: standard library only, no I/O, no GUI, no driver
knowledge, numbers in and an assessment out. The `would_hold` decision is not
reimplemented here, it is taken straight from `shared.safety.evaluate_evict_guard`,
so this view and the daemon's enforcement can never disagree.

Missing, zero or negative measurements are never turned into a zero: they
produce `known=False` with a reason that names what was missing. A negative
`free_bytes` (VRAM in use beyond the whole GTT) is the dangerous case and is
represented as-is, never clamped.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import cast

from shared import safety

#: A hold is worth warning about once usage is this close to the margin.
MARGIN_WARNING_FRACTION = 0.95

#: The daemon status key under which the eviction guard reports its state
#: (see `daemon.ipc_server` and `daemon.watchdog.Watchdog.guard_status`).
EVICTION_GUARD_STATUS_KEY = "eviction_guard"

_GIB = 1024 ** 3


def format_bytes(value: int | None) -> str:
    """Render a byte count in GiB, or the literal ``unknown`` for None."""
    if value is None:
        return "unknown"
    return f"{value / _GIB:.2f} GiB"


def _is_real_number(value) -> bool:
    """True for an int or float that is not a bool."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _as_int_or_none(value) -> int | None:
    """The value as an int when it is a real number, else None.

    Never invents a value: a None stays None, and a non-number (including a
    bool) becomes None rather than raising.
    """
    if not _is_real_number(value):
        return None
    return int(value)


def _valid_margin(margin) -> float:
    """The margin to use, falling back to the documented default.

    An unusable margin never raises here: it falls back to
    `shared.safety.EVICT_GUARD_MARGIN_DEFAULT`, which is the same value the
    daemon's own config layer uses when a configured margin is rejected.
    """
    try:
        return float(safety.validate_evict_guard_margin(margin))
    except Exception:
        return float(safety.EVICT_GUARD_MARGIN_DEFAULT)


def _missing_reason(vram_used_bytes, gtt_total_bytes) -> str | None:
    """A readable sentence naming what is missing, or None when both are usable."""
    problems: list[str] = []
    if vram_used_bytes is None:
        problems.append("VRAM in use is unavailable")
    elif not _is_real_number(vram_used_bytes):
        problems.append("VRAM in use is not a usable measurement")
    elif vram_used_bytes <= 0:
        problems.append(
            f"VRAM in use reads {vram_used_bytes}, which is not a usable "
            "measurement (zero or negative)"
        )

    if gtt_total_bytes is None:
        problems.append("total GTT is unavailable")
    elif not _is_real_number(gtt_total_bytes):
        problems.append("total GTT is not a usable measurement")
    elif gtt_total_bytes <= 0:
        problems.append(
            f"total GTT reads {gtt_total_bytes}, which is not a usable "
            "measurement (zero or negative)"
        )

    if not problems:
        return None
    if len(problems) == 1:
        return f"{problems[0]}, so VRAM headroom cannot be assessed."
    return f"{problems[0]} and {problems[1]}, so VRAM headroom cannot be assessed."


def _unknown(
    vram_used_bytes: int | None,
    gtt_total_bytes: int | None,
    margin: float,
    reason: str,
) -> HeadroomAssessment:
    return HeadroomAssessment(
        known=False,
        vram_used_bytes=vram_used_bytes,
        gtt_total_bytes=gtt_total_bytes,
        margin=margin,
        engage_at_bytes=None,
        free_bytes=None,
        used_fraction=None,
        would_hold=False,
        near_margin=False,
        verdict="unknown",
        reason=reason,
    )


@dataclass(frozen=True)
class HeadroomAssessment:
    """One read-only assessment of VRAM headroom against the eviction margin.

    `known` is False when either measurement is missing or unusable, in
    which case every derived field is None and `reason` says what was
    missing. `would_hold` is the guard's own engage decision (usage at or
    above the engage margin); `near_margin` is True once usage is within
    `MARGIN_WARNING_FRACTION` of that engage point. `reason` is always a
    non-empty readable sentence, in every branch.
    """

    known: bool
    vram_used_bytes: int | None
    gtt_total_bytes: int | None
    margin: float
    engage_at_bytes: int | None
    free_bytes: int | None
    used_fraction: float | None
    would_hold: bool
    near_margin: bool
    verdict: str
    reason: str

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


def assess_headroom(
    *,
    vram_used_bytes: int | None,
    gtt_total_bytes: int | None,
    margin: float = safety.EVICT_GUARD_MARGIN_DEFAULT,
) -> HeadroomAssessment:
    """Assess VRAM headroom for one pair of measurements.

    The `would_hold` result is taken from `shared.safety.evaluate_evict_guard`
    with `currently_held=False` (a fresh evaluation), so it agrees with the
    guard by construction. Missing, None, zero or negative measurements yield
    `known=False` and a reason naming what is missing; they never raise and
    never divide by zero.
    """
    valid_margin = _valid_margin(margin)

    missing = _missing_reason(vram_used_bytes, gtt_total_bytes)
    if missing is not None:
        return _unknown(
            _as_int_or_none(vram_used_bytes),
            _as_int_or_none(gtt_total_bytes),
            valid_margin,
            missing,
        )

    # _missing_reason has already proven both are real numbers above zero;
    # the casts keep that fact visible to a type checker without a runtime
    # assertion that could ever fire.
    vram = int(cast("int", vram_used_bytes))
    gtt = int(cast("int", gtt_total_bytes))

    decision = safety.evaluate_evict_guard(
        vram_used_bytes=vram,
        gtt_total_bytes=gtt,
        currently_held=False,
        margin=valid_margin,
    )
    would_hold = decision.hold
    engage_at = decision.threshold_bytes
    if engage_at is None:
        engage_at = int(gtt * valid_margin)

    free_bytes = gtt - vram
    used_fraction = vram / gtt
    near_margin = vram >= gtt * valid_margin * MARGIN_WARNING_FRACTION

    percent = int(round(valid_margin * 100))
    if would_hold:
        over_margin = vram - engage_at
        reason = (
            f"VRAM in use {format_bytes(vram)} is at or above the {percent}% engage margin "
            f"of total GTT {format_bytes(gtt)}, which is {format_bytes(engage_at)}: about "
            f"{format_bytes(over_margin)} over the margin. The daemon holds the card awake "
            "to avoid the D3cold eviction freeze."
        )
        if free_bytes < 0:
            reason += (
                f" Usage is also {format_bytes(-free_bytes)} beyond the whole GTT, which "
                "is the dangerous case."
            )
        verdict = "over the freeze margin"
    elif near_margin:
        reason = (
            f"VRAM in use {format_bytes(vram)} is close to the {percent}% engage margin of "
            f"total GTT {format_bytes(gtt)} ({format_bytes(engage_at)}). The daemon is not "
            f"holding the card awake yet, but a hold would engage with "
            f"{format_bytes(engage_at - vram)} more usage."
        )
        verdict = "close to the freeze margin"
    else:
        reason = (
            f"VRAM in use {format_bytes(vram)} is well below the {percent}% engage margin of "
            f"total GTT {format_bytes(gtt)} ({format_bytes(engage_at)}). The daemon is not "
            "holding the card awake."
        )
        verdict = "safe headroom"

    return HeadroomAssessment(
        known=True,
        vram_used_bytes=vram,
        gtt_total_bytes=gtt,
        margin=valid_margin,
        engage_at_bytes=engage_at,
        free_bytes=free_bytes,
        used_fraction=used_fraction,
        would_hold=would_hold,
        near_margin=near_margin,
        verdict=verdict,
        reason=reason,
    )


def assess_from_status(status: dict) -> HeadroomAssessment:
    """Assess headroom from a `daemon_status` dict.

    Reads the `eviction_guard` block the daemon reports (see
    `daemon.watchdog.Watchdog.guard_status` and `daemon.ipc_server`). When
    that block is absent (an older daemon), the status is not a dict, or the
    guard has no measurements yet, the result is `known=False` with a clear
    reason rather than a fabricated value. With more than one GPU reported,
    the first GPU id (sorted) is used.
    """
    if not isinstance(status, dict):
        return _unknown(
            None,
            None,
            float(safety.EVICT_GUARD_MARGIN_DEFAULT),
            "the daemon status is not a mapping, so the eviction guard state cannot be read.",
        )

    block = status.get(EVICTION_GUARD_STATUS_KEY)
    if not isinstance(block, dict):
        return _unknown(
            None,
            None,
            float(safety.EVICT_GUARD_MARGIN_DEFAULT),
            "the daemon status has no eviction_guard block, so VRAM headroom cannot be "
            "assessed (an older daemon may not report it).",
        )

    margin = _valid_margin(block.get("margin"))

    gpus = block.get("gpus")
    if not isinstance(gpus, dict) or not gpus:
        return _unknown(
            None,
            None,
            margin,
            "the daemon's eviction guard has not reported any per-GPU measurements yet, "
            "so VRAM headroom cannot be assessed.",
        )

    keys = [key for key in gpus if isinstance(key, str)]
    if not keys:
        return _unknown(
            None,
            None,
            margin,
            "the daemon's eviction guard reported measurements under no usable GPU id, "
            "so VRAM headroom cannot be assessed.",
        )
    gpu = sorted(keys)[0]
    entry = gpus[gpu]
    if not isinstance(entry, dict):
        return _unknown(
            None,
            None,
            margin,
            f"the daemon's eviction guard entry for {gpu} is not usable, so VRAM headroom "
            "cannot be assessed.",
        )

    return assess_headroom(
        vram_used_bytes=_as_int_or_none(entry.get("vram_used_bytes")),
        gtt_total_bytes=_as_int_or_none(entry.get("gtt_total_bytes")),
        margin=margin,
    )


def will_fit(required_bytes: int | None, gtt_total_bytes: int | None) -> bool | None:
    """Whether `required_bytes` fits in `gtt_total_bytes`.

    Returns None when either input is unknown or non-positive (a missing
    measurement is never guessed, and zero is never assumed to fit), True
    when the requirement fits (equal sizes fit), else False.
    """
    required = _as_int_or_none(required_bytes)
    if required is None or required <= 0:
        return None
    total = _as_int_or_none(gtt_total_bytes)
    if total is None or total <= 0:
        return None
    return required <= total

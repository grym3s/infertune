"""Regression watch: remember the throughput a GPU reached at its adopted
tuning, then warn when a later measurement has drifted below it.

A card can degrade silently. A model file lives on an exFAT drive that
unmounts, a thermal pad dries out, a driver update changes the clocking
behaviour, and throughput falls by a fifth without anyone noticing because
nothing wrote down what the machine used to do. This module is the memory:

  - :func:`extract_baseline` reads a finished Binner sweep (the JSON that
    ``client.binner`` persists, see ``BinnerRunner._persist``) and records
    the score and the tuning in force at the best stable step, as a
    :class:`Baseline`.
  - :func:`save_baseline` / :func:`load_baseline` persist one small JSON
    file per GPU under a caller-supplied directory, written through a
    temporary file and an atomic rename so a crash never leaves a half
    written baseline behind.
  - :func:`compare` measures a later :class:`Baseline` against the recorded
    one and returns a :class:`DriftVerdict` saying whether performance has
    degraded, improved, or stayed inside the noise threshold.

The single most important rule here is that a comparison is only made
between like measurements. The sweep scores on ``tokens_per_joule`` when a
throughput source produced a real number, and falls back to the
``efficiency`` proxy (gfx clock times busy percent over power) when it did
not. Comparing that proxy against real throughput would produce a
confident and completely wrong warning, so :func:`compare` refuses it and
reports ``compared=False`` with a reason instead.

Nothing here touches a GPU, a daemon, a GUI or the network, and no number
is ever invented: a value that was not measured is ``None`` (or a
non-positive sentinel rejected as "not a measurement"), never a stand-in
zero. The score-choice and coercion conventions are shared with
``client.analysis`` rather than reimplemented.
"""

from __future__ import annotations

import datetime
import json
import os
import tempfile
from dataclasses import dataclass
from typing import Any

from .analysis import SCORE_PROXY, SCORE_TOKENS, _coerce_number, _coerce_offset

#: A drop larger than this fraction of the recorded baseline is flagged.
#:
#: Ten percent sits comfortably above ordinary run-to-run noise on a fixed
#: workload (a few percent) and well above the roughly five percent a single
#: one-step voltage move is worth on the card this was measured on, while
#: still being small enough to catch a real degradation (a dried thermal pad,
#: a driver regression, an unmounted model drive) long before it would
#: otherwise be discovered.
DEFAULT_DRIFT_THRESHOLD = 0.10

#: The score keys this module understands, in preference order. Mirrors
#: ``client.analysis``: real throughput per joule wins, the efficiency proxy
#: is the fallback.
SCORE_KEYS = (SCORE_TOKENS, SCORE_PROXY)


def _usable_score(value: Any) -> float | None:
    """Return ``value`` as a positive finite float, or None.

    ``None`` means "not measured" and a non-positive number is not a
    measurement either (a throughput of zero means nothing ran, and an
    efficiency of zero means no work was observed), so both are rejected.
    Booleans and non-numbers are rejected by the underlying coercion.
    """
    number = _coerce_number(value)
    if number is None or number <= 0.0:
        return None
    return number


def _format_recorded_at(recorded_at: float) -> str:
    """Render an epoch-seconds timestamp as a readable UTC string."""
    number = _coerce_number(recorded_at)
    if number is None:
        return f"epoch {recorded_at!r}"
    try:
        moment = datetime.datetime.fromtimestamp(number, tz=datetime.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return f"epoch {number:.0f}"
    return moment.strftime("%Y-%m-%d %H:%M:%S UTC")


def _sanitise_gpu(gpu: str) -> str:
    """Fold a GPU id into a single safe file-name component.

    Path separators and colons become hyphens (a PCI bus id such as
    ``0000:03:00.0`` is the common case), so the result can never escape
    the directory it is joined onto and is reproducible across platforms.
    """
    safe = str(gpu)
    for character in ("/", "\\", ":"):
        safe = safe.replace(character, "-")
    safe = safe.strip()
    return safe or "unknown-gpu"


@dataclass(frozen=True)
class Baseline:
    """The throughput a GPU reached at a tuning, as a reference point.

    ``score_key`` says which column ``score`` was taken from, so a later
    comparison can refuse to mix a proxy with real throughput. ``source``
    records the evidence file for the user's benefit; ``adapter_identity``
    is the stable workload adapter identifier used for comparison.
    ``recorded_at`` is epoch seconds so a degraded verdict can name the
    moment it is measuring against.
    """

    gpu: str
    voltage_offset_mv: int | None
    power_cap_w: float | None
    score_key: str
    score: float
    recorded_at: float
    source: str
    adapter_identity: str | None = None
    # Optional identities preserve compatibility with baselines written before
    # campaign provenance existed.  When known, they make comparison fail
    # closed instead of comparing measurements from different environments.
    model_identity: str | None = None
    hardware_identity: str | None = None

    def to_dict(self) -> dict:
        """Return a plain, JSON-serialisable dict of this baseline."""
        data = {
            "gpu": str(self.gpu),
            "voltage_offset_mv": (
                None if self.voltage_offset_mv is None else int(self.voltage_offset_mv)
            ),
            "power_cap_w": None if self.power_cap_w is None else float(self.power_cap_w),
            "score_key": str(self.score_key),
            "score": float(self.score),
            "recorded_at": float(self.recorded_at),
            "source": str(self.source),
        }
        if self.model_identity is not None:
            data["model_identity"] = self.model_identity
        if self.hardware_identity is not None:
            data["hardware_identity"] = self.hardware_identity
        if self.adapter_identity is not None:
            data["adapter_identity"] = self.adapter_identity
        return data


@dataclass(frozen=True)
class DriftVerdict:
    """The conclusion drawn from comparing two baselines.

    ``compared`` is False whenever the two measurements could not be put on
    the same footing, in which case ``drift_fraction`` is None and neither
    ``degraded`` nor ``improved`` is set. ``reason`` is always a non-empty,
    readable sentence a user can act on.
    """

    compared: bool
    drift_fraction: float | None
    threshold: float
    degraded: bool
    improved: bool
    reason: str

    def to_dict(self) -> dict:
        """Return a plain, JSON-serialisable dict of this verdict."""
        return {
            "compared": bool(self.compared),
            "drift_fraction": (
                None if self.drift_fraction is None else float(self.drift_fraction)
            ),
            "threshold": float(self.threshold),
            "degraded": bool(self.degraded),
            "improved": bool(self.improved),
            "reason": str(self.reason),
        }


def _choose_score_key(stable_steps: list[dict]) -> str | None:
    """Pick the score column to record, using the project's preference.

    ``tokens_per_joule`` wins as soon as any stable step carries a usable
    value, otherwise ``efficiency`` is the proxy. Returns None when neither
    column holds a usable value anywhere in the stable steps.
    """
    for key in SCORE_KEYS:
        if any(_usable_score(step.get(key)) is not None for step in stable_steps):
            return key
    return None


def extract_baseline(sweep: dict, *, source: str, now: float) -> Baseline | None:
    """Record the best stable step of a finished sweep as a baseline.

    The score is chosen the way the rest of the project chooses it: real
    ``tokens_per_joule`` when any stable step reported one, otherwise the
    ``efficiency`` proxy. The tuning recorded is that of the best stable
    step (highest score; a tie goes to the shallowest offset, matching the
    project's preference for not spending stability margin for nothing),
    taken from the step's own ``voltage_offset_mv`` and, when present, a
    ``power_cap_w`` on the step, the sweep top level, or the embedded
    profile.

    Returns None when the sweep is not a dict, has no usable GPU id, has no
    list of steps, has no stable step carrying a usable score, or when no
    usable step also carries a voltage offset. A missing or non-positive
    score is never turned into a number.
    """
    if not isinstance(sweep, dict):
        return None

    gpu = sweep.get("gpu")
    if not isinstance(gpu, str) or not gpu:
        return None

    recorded_at = _coerce_number(now)
    if recorded_at is None:
        return None

    steps = sweep.get("steps")
    if not isinstance(steps, list):
        return None

    stable_steps = [step for step in steps if isinstance(step, dict) and step.get("stable") is True]
    if not stable_steps:
        return None

    score_key = _choose_score_key(stable_steps)
    if score_key is None:
        return None

    candidates: list[tuple[float, int, dict]] = []
    for step in stable_steps:
        score = _usable_score(step.get(score_key))
        if score is None:
            continue
        offset = _coerce_offset(step.get("voltage_offset_mv"))
        if offset is None:
            continue
        candidates.append((score, offset, step))
    if not candidates:
        return None

    # Highest score wins; a tie goes to the shallowest offset.
    score, offset, best_step = max(candidates, key=lambda item: (item[0], -abs(item[1])))

    power_cap_w = _coerce_number(best_step.get("power_cap_w"))
    if power_cap_w is None:
        power_cap_w = _coerce_number(sweep.get("power_cap_w"))
    if power_cap_w is None:
        profile = sweep.get("profile")
        if isinstance(profile, dict):
            power_cap_w = _coerce_number(profile.get("power_cap_w"))

    return Baseline(
        gpu=gpu,
        voltage_offset_mv=offset,
        power_cap_w=power_cap_w,
        score_key=score_key,
        score=score,
        recorded_at=recorded_at,
        source=str(source),
    )


def compare(
    baseline: Baseline,
    current: Baseline,
    *,
    threshold: float = DEFAULT_DRIFT_THRESHOLD,
) -> DriftVerdict:
    """Compare a later measurement against a recorded baseline.

    Refuses to compare across different score keys, because measuring real
    throughput against the proxy (or the reverse) would give a confident but
    meaningless answer. Refuses when the baseline or the current score is
    missing or non-positive, since neither is a measurement.

    ``degraded`` is set when the score fell by more than ``threshold`` of
    the baseline; ``improved`` when it rose by more than ``threshold``. A
    change inside the threshold (including exactly at it) is neither.
    """
    effective = _coerce_number(threshold)
    effective = abs(effective) if effective is not None else DEFAULT_DRIFT_THRESHOLD

    for label, recorded, observed in (
        ("GPU", baseline.gpu, current.gpu),
        ("adapter", baseline.adapter_identity, current.adapter_identity),
        ("model", baseline.model_identity, current.model_identity),
        ("hardware", baseline.hardware_identity, current.hardware_identity),
    ):
        # Unknown legacy identity is not invented.  A known mismatch is an
        # explicit refusal, never a potentially misleading drift verdict.
        if recorded is not None and observed is not None and recorded != observed:
            return DriftVerdict(
                compared=False, drift_fraction=None, threshold=effective,
                degraded=False, improved=False,
                reason=(f"Not comparable: {label} identity differs between the "
                        f"baseline ({recorded!r}) and current measurement ({observed!r})."),
            )

    if baseline.score_key != current.score_key:
        reason = (
            f"Not comparable: the baseline was recorded on score key "
            f"{baseline.score_key!r} but the current measurement used "
            f"{current.score_key!r}, and comparing a proxy against real throughput "
            "would produce a confident but wrong answer."
        )
        return DriftVerdict(
            compared=False,
            drift_fraction=None,
            threshold=effective,
            degraded=False,
            improved=False,
            reason=reason,
        )

    if baseline.score_key not in SCORE_KEYS:
        reason = (
            f"Not comparable: {baseline.score_key!r} is not a score key this regression "
            "watch understands, so no drift can be measured."
        )
        return DriftVerdict(
            compared=False,
            drift_fraction=None,
            threshold=effective,
            degraded=False,
            improved=False,
            reason=reason,
        )

    base_score = _coerce_number(baseline.score)
    if base_score is None:
        reason = (
            "Not compared: the recorded baseline has no score, so there is nothing to "
            "measure drift against."
        )
        return DriftVerdict(
            compared=False,
            drift_fraction=None,
            threshold=effective,
            degraded=False,
            improved=False,
            reason=reason,
        )
    if base_score <= 0.0:
        reason = (
            f"Not compared: the recorded baseline score is {baseline.score!r}, which is not a "
            "positive measurement, so there is nothing to measure drift against."
        )
        return DriftVerdict(
            compared=False,
            drift_fraction=None,
            threshold=effective,
            degraded=False,
            improved=False,
            reason=reason,
        )

    current_score = _coerce_number(current.score)
    when = _format_recorded_at(baseline.recorded_at)
    if current_score is None:
        reason = (
            f"Not compared: the current measurement has no score, so it cannot be measured "
            f"against the baseline of {base_score:.5g} recorded at {when}."
        )
        return DriftVerdict(
            compared=False,
            drift_fraction=None,
            threshold=effective,
            degraded=False,
            improved=False,
            reason=reason,
        )
    if current_score <= 0.0:
        reason = (
            f"Not compared: the current score is {current.score!r}, which is not a positive "
            f"measurement, so it cannot be measured against the baseline of {base_score:.5g} "
            f"recorded at {when}."
        )
        return DriftVerdict(
            compared=False,
            drift_fraction=None,
            threshold=effective,
            degraded=False,
            improved=False,
            reason=reason,
        )

    drift_fraction = (current_score - base_score) / base_score
    degraded = drift_fraction < 0.0 and abs(drift_fraction) > effective
    improved = drift_fraction > effective
    threshold_pct = effective * 100.0

    if degraded:
        reason = (
            f"Performance degraded: {baseline.score_key} fell "
            f"{abs(drift_fraction) * 100.0:.1f}% from the baseline of {base_score:.5g} recorded "
            f"at {when} (now {current_score:.5g}), a drop larger than the "
            f"{threshold_pct:.0f}% drift threshold."
        )
    elif improved:
        reason = (
            f"Performance improved: {baseline.score_key} rose "
            f"{drift_fraction * 100.0:.1f}% above the baseline of {base_score:.5g} recorded at "
            f"{when} (now {current_score:.5g}), beyond the {threshold_pct:.0f}% drift threshold."
        )
    else:
        reason = (
            f"No meaningful drift: {baseline.score_key} changed {drift_fraction * 100.0:+.1f}% "
            f"(baseline {base_score:.5g} recorded at {when}, now {current_score:.5g}), inside "
            f"the {threshold_pct:.0f}% drift threshold."
        )

    return DriftVerdict(
        compared=True,
        drift_fraction=drift_fraction,
        threshold=effective,
        degraded=degraded,
        improved=improved,
        reason=reason,
    )


def verdict_label(verdict: DriftVerdict) -> str:
    """Render the four review labels without discarding the detailed reason."""
    if not verdict.compared:
        return "not-comparable"
    if verdict.degraded:
        return "regressed"
    if verdict.drift_fraction is not None and verdict.drift_fraction < 0:
        return "warning"
    return "healthy"


def baseline_path(gpu: str, directory: str) -> str:
    """Return the absolute path of the baseline file for ``gpu``.

    One file per GPU, named deterministically from the sanitised GPU id so
    a PCI bus id such as ``0000:03:00.0`` cannot introduce a path separator
    or an absolute component.
    """
    filename = f"baseline-{_sanitise_gpu(gpu)}.json"
    return os.path.abspath(os.path.join(directory, filename))


def save_baseline(baseline: Baseline, directory: str) -> str:
    """Persist ``baseline`` as JSON under ``directory`` and return its path.

    The directory is created if needed. The file is written to a temporary
    file in the same directory and then atomically renamed into place, so a
    reader never sees a partial write and a crash leaves no half-written
    baseline (any leftover temporary file is removed on failure).
    """
    os.makedirs(directory, exist_ok=True)
    path = baseline_path(baseline.gpu, directory)
    data = baseline.to_dict()
    handle, tmp_path = tempfile.mkstemp(
        prefix=f"{os.path.basename(path)}.", suffix=".tmp", dir=directory
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return os.path.abspath(path)


def _baseline_from_dict(data: Any) -> Baseline | None:
    """Rebuild a Baseline from a loaded JSON object, or None if unusable."""
    if not isinstance(data, dict):
        return None
    gpu = data.get("gpu")
    if not isinstance(gpu, str) or not gpu:
        return None
    score_key = data.get("score_key")
    if score_key not in SCORE_KEYS:
        return None
    score = _usable_score(data.get("score"))
    if score is None:
        return None
    recorded_at = _coerce_number(data.get("recorded_at"))
    if recorded_at is None:
        return None
    source = data.get("source")
    if source is None:
        source = ""
    if not isinstance(source, str):
        return None
    return Baseline(
        gpu=gpu,
        voltage_offset_mv=_coerce_offset(data.get("voltage_offset_mv")),
        power_cap_w=_coerce_number(data.get("power_cap_w")),
        score_key=score_key,
        score=score,
        recorded_at=recorded_at,
        source=source,
        model_identity=data.get("model_identity") if isinstance(data.get("model_identity"), str) else None,
        hardware_identity=data.get("hardware_identity") if isinstance(data.get("hardware_identity"), str) else None,
        adapter_identity=data.get("adapter_identity") if isinstance(data.get("adapter_identity"), str) else None,
    )


def load_baseline(gpu: str, directory: str) -> Baseline | None:
    """Load the recorded baseline for ``gpu``, or None if it cannot be read.

    Returns None when the file is missing, is a directory rather than a
    file, is not valid JSON, or does not carry a usable baseline. It never
    raises for any of those cases.
    """
    path = baseline_path(gpu, directory)
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return None
    try:
        return _baseline_from_dict(data)
    except Exception:
        return None

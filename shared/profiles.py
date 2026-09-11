"""Profile model: JSON (de)serialization, builtin profiles, on-disk store,
and auto-switch evaluation.

Builds on `shared.protocol.Profile` / `shared.protocol.FanState` for the
data shape and `shared.protocol.AutoSwitchRule` for auto-switch rules.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import math
import os
import tempfile
from typing import Any, Iterable

from shared.protocol import (
    AutoSwitchRule,
    FanState,
    JsonRpcError,
    PROFILE_SOURCE_BINNER,
    PROFILE_SOURCE_BUILTIN,
    Profile,
    ProfileProvenance,
)

# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate_profile(profile: Profile) -> Profile:
    """Validate a Profile beyond what its dataclass __post_init__ already
    enforces: fan curve shape (if a curve is present) and basic sanity on
    numeric fields. Delegates curve validation to shared.safety so the same
    >=90C/>=80% rule applies here as on a live set_fan_curve call.

    Raises JsonRpcError(InvalidParams) on structural problems.
    """
    from shared import safety  # local import: avoids a hard cycle at module load

    if profile.fan is not None and profile.fan.mode == "curve":
        if not profile.fan.curve:
            raise JsonRpcError(-32602, "profile.fan.curve is required when fan.mode == 'curve'")
        safety.validate_fan_curve(profile.fan.curve)

    if profile.voltage_offset_mv is not None:
        if profile.voltage_offset_mv > 0 or profile.voltage_offset_mv < safety.VOLTAGE_OFFSET_HARD_MIN_MV:
            raise JsonRpcError.out_of_range(
                "voltage_offset_mv",
                profile.voltage_offset_mv,
                safety.VOLTAGE_OFFSET_HARD_MIN_MV,
                safety.VOLTAGE_OFFSET_HARD_MAX_MV,
            )

    if profile.fan is not None and profile.fan.pwm_pct is not None:
        if profile.fan.pwm_pct < safety.FAN_PWM_MIN_PCT or profile.fan.pwm_pct > safety.FAN_PWM_MAX_PCT:
            raise JsonRpcError.out_of_range(
                "fan.pwm_pct", profile.fan.pwm_pct, safety.FAN_PWM_MIN_PCT, safety.FAN_PWM_MAX_PCT
            )

    return profile


def profile_from_json(text: str) -> Profile:
    """Parse and validate a Profile from a JSON string."""
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise JsonRpcError(-32602, f"invalid profile JSON: {exc}") from exc
    profile = Profile.from_dict(raw)
    return validate_profile(profile)


def profile_to_json(profile: Profile, *, indent: int | None = 2) -> str:
    """Serialize a Profile to a JSON string."""
    return json.dumps(profile.to_dict(), indent=indent, sort_keys=True)


# ---------------------------------------------------------------------------
# Builtin profiles
# ---------------------------------------------------------------------------


def _builtin_created_ts() -> str:
    # Builtins are timeless; use the epoch so they sort first and never
    # appear as "just created" in a UI.
    return datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc).isoformat()


def _builtin(name: str, description: str, power_cap_w: float | None, voltage_offset_mv: int | None,
             clock_offset_mhz: int | None, fan: FanState | None) -> Profile:
    return Profile(
        name=name,
        description=description,
        power_cap_w=power_cap_w,
        voltage_offset_mv=voltage_offset_mv,
        clock_offset_mhz=clock_offset_mhz,
        fan=fan,
        created=_builtin_created_ts(),
        source=PROFILE_SOURCE_BUILTIN,
    )


def _builtin_profiles() -> list[Profile]:
    """Build the four builtin profiles fresh (generic, conservative AMD
    RDNA values; the daemon clamps against the real driver Limits on apply).
    """
    return [
        _builtin(
            "Stock",
            "Untouched vendor defaults: no offsets, firmware fan control.",
            power_cap_w=None,
            voltage_offset_mv=0,
            clock_offset_mhz=0,
            fan=FanState(mode="auto", pwm_pct=None, curve=None),
        ),
        _builtin(
            "Efficiency",
            "Lower power draw and a mild undervolt for better perf/watt.",
            power_cap_w=None,  # daemon clamps to driver default * 0.85 on apply
            voltage_offset_mv=-100,
            clock_offset_mhz=0,
            fan=FanState(
                mode="curve",
                pwm_pct=None,
                curve=[[30, 20], [50, 30], [65, 45], [80, 65], [90, 85]],
            ),
        ),
        _builtin(
            "Balanced",
            "Modest undervolt with stock power and clocks; quiet under load.",
            power_cap_w=None,
            voltage_offset_mv=-50,
            clock_offset_mhz=0,
            fan=FanState(
                mode="curve",
                pwm_pct=None,
                curve=[[30, 25], [50, 35], [65, 50], [80, 70], [90, 85]],
            ),
        ),
        _builtin(
            "Performance",
            "Stock voltage with a positive clock offset and an aggressive fan curve.",
            power_cap_w=None,  # daemon clamps to driver max on apply
            voltage_offset_mv=0,
            clock_offset_mhz=75,
            fan=FanState(
                mode="curve",
                pwm_pct=None,
                curve=[[30, 30], [50, 45], [65, 60], [80, 80], [90, 95]],
            ),
        ),
    ]


#: The four builtin profiles, generated fresh each access so callers never
#: accidentally mutate a shared instance.
def builtin_profiles() -> list[Profile]:
    return _builtin_profiles()


BUILTIN_PROFILE_NAMES = frozenset({"Stock", "Efficiency", "Balanced", "Performance"})


# ---------------------------------------------------------------------------
# ProfileStore: user profiles on disk
# ---------------------------------------------------------------------------


class ProfileStore:
    """Loads/saves/deletes user Profile JSON files atomically in a directory.

    One file per profile, named `<slug>.json` where slug is the profile
    name lowercased with non-alphanumerics collapsed to `-`. Builtin
    profiles are never persisted here; `list_profiles()` on the daemon
    combines `builtin_profiles()` with `ProfileStore.load_all()`.
    """

    def __init__(self, directory: str):
        self.directory = directory
        os.makedirs(self.directory, exist_ok=True)

    @staticmethod
    def _slug(name: str) -> str:
        out = []
        prev_dash = False
        for ch in name.strip().lower():
            if ch.isalnum():
                out.append(ch)
                prev_dash = False
            elif not prev_dash:
                out.append("-")
                prev_dash = True
        slug = "".join(out).strip("-")
        if not slug:
            raise JsonRpcError(-32602, f"profile name {name!r} produces an empty slug")
        return slug

    def _path(self, name: str) -> str:
        return os.path.join(self.directory, f"{self._slug(name)}.json")

    def save(self, profile: Profile) -> Profile:
        """Validate and atomically write a profile to disk, overwriting any
        existing file for the same (slugified) name."""
        validate_profile(profile)
        path = self._path(profile.name)
        text = profile_to_json(profile)
        fd, tmp_path = tempfile.mkstemp(dir=self.directory, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
        except BaseException:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise
        return profile

    def load(self, name: str) -> Profile:
        path = self._path(name)
        if not os.path.exists(path):
            raise JsonRpcError(-32602, f"no such profile: {name!r}")
        with open(path, "r", encoding="utf-8") as f:
            return profile_from_json(f.read())

    def load_all(self) -> list[Profile]:
        profiles: list[Profile] = []
        if not os.path.isdir(self.directory):
            return profiles
        for entry in sorted(os.listdir(self.directory)):
            if not entry.endswith(".json") or entry.startswith(".tmp-"):
                continue
            path = os.path.join(self.directory, entry)
            with open(path, "r", encoding="utf-8") as f:
                profiles.append(profile_from_json(f.read()))
        return profiles

    def delete(self, name: str) -> bool:
        path = self._path(name)
        if not os.path.exists(path):
            return False
        os.remove(path)
        return True

    def exists(self, name: str) -> bool:
        return os.path.exists(self._path(name))


# ---------------------------------------------------------------------------
# Auto-switch evaluation
# ---------------------------------------------------------------------------


def evaluate_auto_switch(rules: list[AutoSwitchRule], running_processes: list[str]) -> str | None:
    """Given the configured auto-switch rules and a list of currently
    running process names (as reported by the client, e.g. from a process
    scan), return the profile name of the first enabled rule whose
    `process` matches (case-insensitive) a running process name, or None
    if no rule matches.

    Rule order is priority order: the first match in `rules` wins.
    """
    running_lower = {p.lower() for p in running_processes}
    for rule in rules:
        if not rule.enabled:
            continue
        if rule.process.lower() in running_lower:
            return rule.profile
    return None


# ---------------------------------------------------------------------------
# Profiles that carry their provenance
# ---------------------------------------------------------------------------

#: Score column: measured throughput per joule. Preferred whenever any
#: stable sweep step reports it, because for an AI workload it is the number
#: worth optimising.
SCORE_KEY_TOKENS = "tokens_per_joule"

#: Score column: the gfx-clock-times-busy proxy over mean power. Used only
#: when no step produced a token measurement.
SCORE_KEY_EFFICIENCY = "efficiency"


def _coerce_number(value: Any) -> float | None:
    """Return value as a finite float, or None when it is not a usable number.

    Booleans, NaN and the infinities are all rejected so a stray value can
    never be mistaken for a score.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _coerce_offset_mv(value: Any) -> int | None:
    """Return value as an integer voltage offset in mV, or None if unusable."""
    number = _coerce_number(value)
    if number is None:
        return None
    return int(round(number))


def _choose_sweep_score_key(steps: list[dict]) -> str | None:
    """Pick the column to choose the best offset on.

    `tokens_per_joule` wins if any of the supplied (already stable) steps
    reports a usable value, otherwise `efficiency` is the proxy. None when
    neither column is usable anywhere.
    """
    if any(_coerce_number(step.get(SCORE_KEY_TOKENS)) is not None for step in steps):
        return SCORE_KEY_TOKENS
    if any(_coerce_number(step.get(SCORE_KEY_EFFICIENCY)) is not None for step in steps):
        return SCORE_KEY_EFFICIENCY
    return None


def _score_label(score_key: str) -> str:
    """A readable name for a score column, for descriptions and notes."""
    if score_key == SCORE_KEY_TOKENS:
        return "measured throughput per joule"
    return "the clock-times-busy proxy (no throughput measured)"


def profile_from_sweep_steps(
    steps: list[dict],
    *,
    gpu: str | None = None,
    source: str | None = None,
    timestamp: str | None = None,
    power_cap_w: float | None = None,
    clock_offset_mhz: int | None = None,
    fan: FanState | None = None,
) -> Profile | None:
    """Build a Profile, carrying its provenance, from a finished sweep.

    `steps` are the exact dicts ``BinnerStepResult.to_dict`` produces (also
    what a persisted sweep stores under its ``"steps"`` key). The best
    offset is chosen the way the Binner chooses it:

    - unstable steps and steps with no usable score are ignored;
    - ``tokens_per_joule`` is preferred whenever any stable step reports it,
      and ``efficiency`` is the fallback only when none do;
    - repeats at the same offset are averaged, and the shallowest offset wins
      a tie, so a plateau deeper down does not spend stability margin for
      nothing.

    Returns a ``Profile(source="binner")`` carrying a
    :class:`~shared.protocol.ProfileProvenance`, or None when no step is
    usable (nothing is invented).

    Args:
        steps: per-step result dicts from a finished sweep.
        gpu: the GPU the sweep ran on, recorded in the description and note.
        source: identifier of the sweep or measurement (e.g. its results
            file path), recorded in the provenance.
        timestamp: when the measurement was taken (ISO-8601). Defaults to
            the current UTC time.
        power_cap_w: power cap to store on the profile, if any.
        clock_offset_mhz: clock offset to store on the profile, if any.
        fan: fan state to store on the profile, if any.
    """
    raw_steps = steps if isinstance(steps, list) else []
    stable = [
        step
        for step in raw_steps
        if isinstance(step, dict) and step.get("stable") is True
    ]
    score_key = _choose_sweep_score_key(stable)
    if score_key is None:
        return None

    scores_by_offset: dict[int, list[float]] = {}
    for step in stable:
        offset = _coerce_offset_mv(step.get("voltage_offset_mv"))
        score = _coerce_number(step.get(score_key))
        if offset is None or score is None:
            continue
        scores_by_offset.setdefault(offset, []).append(score)
    if not scores_by_offset:
        return None

    mean_by_offset = {
        offset: math.fsum(values) / len(values) for offset, values in scores_by_offset.items()
    }
    # Highest averaged score wins; ties go to the shallowest (closest to 0)
    # offset so the least stability margin is spent for the same result,
    # mirroring client.analysis.analyse_sweep's tie-break.
    best_offset = max(mean_by_offset, key=lambda offset: (mean_by_offset[offset], -abs(offset)))
    best_score = mean_by_offset[best_offset]
    offset_count = len(mean_by_offset)

    created = timestamp or datetime.datetime.now(datetime.timezone.utc).isoformat()
    where = f" on {gpu}" if gpu else ""
    description = (
        f"Binner sweep{where}: best {score_key} {best_score:.4f} at {best_offset} mV"
        f" from {offset_count} measured offset(s), chosen on {_score_label(score_key)}."
    )
    note = (
        f"best {score_key} {best_score:.4f} at {best_offset} mV from"
        f" {offset_count} stable offset(s), chosen on {_score_label(score_key)}"
    )
    if gpu:
        note += f" on {gpu}"

    provenance = ProfileProvenance(
        source=source,
        timestamp=created,
        score_key=score_key,
        score_value=best_score,
        note=note,
    )
    return Profile(
        name=f"Binner {created}",
        description=description,
        power_cap_w=power_cap_w,
        voltage_offset_mv=best_offset,
        clock_offset_mhz=clock_offset_mhz,
        fan=fan,
        created=created,
        source=PROFILE_SOURCE_BINNER,
        provenance=provenance,
    )


def describe_profile_evidence(profile: Profile) -> str:
    """One readable sentence describing the measurement a profile carries.

    Never returns an empty string. A profile with no provenance (a builtin,
    or one saved before provenance existed) gets an explicit sentence saying
    it carries no measurement, so a caller can display the result directly
    without a special case.
    """
    provenance = getattr(profile, "provenance", None)
    name = getattr(profile, "name", None) or "This profile"
    if provenance is None:
        return (
            f"{name} carries no measurement evidence: it was not built from"
            " a recorded sweep."
        )

    parts: list[str] = []
    source = getattr(provenance, "source", None)
    timestamp = getattr(provenance, "timestamp", None)
    score_key = getattr(provenance, "score_key", None)
    score_value = getattr(provenance, "score_value", None)
    note = getattr(provenance, "note", None)

    if source:
        parts.append(f"measured from {source}")
    if timestamp:
        parts.append(f"recorded {timestamp}")
    if score_key:
        shown = _coerce_number(score_value)
        if shown is not None:
            parts.append(f"chosen on {score_key} = {shown:.4f}")
        else:
            parts.append(f"chosen on {score_key}")
    if note:
        parts.append(note)

    if not parts:
        return f"{name} carries a provenance record, but it holds no usable detail."
    return f"{name}: " + "; ".join(parts) + "."


# ---------------------------------------------------------------------------
# Workload-class switching
# ---------------------------------------------------------------------------

#: Workload the card is currently running, from the evidence a caller
#: supplies. An inference job with busy slots beats a running game, which
#: beats an idle card.
WORKLOAD_INFERENCE = "inference"
WORKLOAD_GAMING = "gaming"
WORKLOAD_IDLE = "idle"

WORKLOADS = frozenset({WORKLOAD_INFERENCE, WORKLOAD_GAMING, WORKLOAD_IDLE})

#: Highest precedence first. Used to document and test the ordering that
#: classify_workload encodes.
WORKLOAD_PRECEDENCE = (WORKLOAD_INFERENCE, WORKLOAD_GAMING, WORKLOAD_IDLE)


def _inference_is_active(inference_reachable: bool | None, inference_slots_busy: int | None) -> bool:
    """True only when a server answered and reported at least one busy slot.

    Unknown or contradictory evidence is not inference: reachability unknown,
    an unknown slot count, or a busy slot count for a server that never
    answered all fail here and fall through to the next class.
    """
    if inference_reachable is not True:
        return False
    if isinstance(inference_slots_busy, bool) or not isinstance(inference_slots_busy, int):
        return False
    return inference_slots_busy > 0


def _gaming_is_running(running_processes: Iterable[str], gaming_processes: Iterable[str]) -> bool:
    """True when a supplied gaming process name is in the running set.

    Matching is case-insensitive, mirroring evaluate_auto_switch. A missing
    or empty gaming list means no gaming process is recognised.
    """
    names = {name.lower() for name in (gaming_processes or ()) if isinstance(name, str)}
    if not names:
        return False
    return any(
        isinstance(name, str) and name.lower() in names for name in (running_processes or ())
    )


def classify_workload(
    *,
    inference_reachable: bool | None = None,
    inference_slots_busy: int | None = None,
    running_processes: Iterable[str] = (),
    gaming_processes: Iterable[str] = (),
) -> str:
    """Classify the current situation into one of the WORKLOAD_* classes.

    Pure: it does no I/O of its own and never raises. The caller supplies the
    evidence: whether an inference server was reachable, how many of its
    slots are busy, the process names currently running, and the process
    names that count as gaming.

    Precedence is inference, then gaming, then idle. Unknown or contradictory
    evidence simply fails the earlier test and falls through to the next
    class rather than raising.
    """
    if _inference_is_active(inference_reachable, inference_slots_busy):
        return WORKLOAD_INFERENCE
    if _gaming_is_running(running_processes, gaming_processes):
        return WORKLOAD_GAMING
    return WORKLOAD_IDLE


@dataclasses.dataclass(frozen=True)
class WorkloadRule:
    """A rule mapping a workload class to a profile name.

    `requires_inference_reachable` optionally narrows the rule to evidence
    where the inference server was (True) or was not (False) reachable;
    None (the default) places no reachability requirement.
    """

    workload: str
    profile: str
    enabled: bool = True
    requires_inference_reachable: bool | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.workload, str):
            raise TypeError(f"WorkloadRule.workload must be str, got {type(self.workload).__name__}")
        if self.workload not in WORKLOADS:
            raise ValueError(
                f"WorkloadRule.workload must be one of {sorted(WORKLOADS)}, got {self.workload!r}"
            )
        if not isinstance(self.profile, str) or not self.profile:
            raise ValueError("WorkloadRule.profile must be a non-empty string")
        if not isinstance(self.enabled, bool):
            raise TypeError(f"WorkloadRule.enabled must be bool, got {type(self.enabled).__name__}")
        if self.requires_inference_reachable is not None and not isinstance(
            self.requires_inference_reachable, bool
        ):
            raise TypeError("WorkloadRule.requires_inference_reachable must be bool or None")

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "WorkloadRule":
        if not isinstance(d, dict):
            raise TypeError(f"WorkloadRule.from_dict() expects a dict, got {type(d).__name__}")
        missing = [key for key in ("workload", "profile") if key not in d]
        if missing:
            raise ValueError(f"WorkloadRule.from_dict() missing required keys: {missing}")
        return cls(
            workload=d["workload"],
            profile=d["profile"],
            enabled=bool(d.get("enabled", True)),
            requires_inference_reachable=d.get("requires_inference_reachable"),
        )


def _reachability_requirement_met(rule: WorkloadRule, inference_reachable: bool | None) -> bool:
    """True when a rule places no requirement, or the evidence matches it.

    Identity is used so a requirement of False is met only by evidence that
    the server was not reachable, never by unknown evidence.
    """
    required = rule.requires_inference_reachable
    if required is None:
        return True
    return inference_reachable is required


def evaluate_workload_switch(
    rules: list[WorkloadRule],
    *,
    inference_reachable: bool | None = None,
    inference_slots_busy: int | None = None,
    running_processes: Iterable[str] = (),
    gaming_processes: Iterable[str] = (),
) -> str | None:
    """Pick the profile name for the workload class now running.

    The class is decided by :func:`classify_workload` (inference beats gaming
    beats idle) from the supplied evidence, and the first enabled rule for
    that class whose reachability requirement is met wins. Returns None when
    no rule matches: a profile name is never guessed.
    """
    workload = classify_workload(
        inference_reachable=inference_reachable,
        inference_slots_busy=inference_slots_busy,
        running_processes=running_processes,
        gaming_processes=gaming_processes,
    )
    for rule in rules or []:
        if not isinstance(rule, WorkloadRule) or not rule.enabled:
            continue
        if rule.workload != workload:
            continue
        if not _reachability_requirement_met(rule, inference_reachable):
            continue
        return rule.profile
    return None

"""Startup interlock: detect a sibling `r9700-tunerd` before tunerd touches
hardware.

A machine can end up with two privileged tuner daemons installed at once:
this project's `tunerd` (systemd unit `tunerd.service`) and the older
`r9700-tunerd` (unit `r9700-tunerd.service`). Both write the same AMD Radeon
attributes:

    pp_od_clk_voltage             voltage offset
    power1_cap                    power cap
    gpu_od/fan_ctrl/fan_curve     fan curve
    power/control                 runtime PM

Running both at once makes one daemon silently undo the other's work: a
restore-to-firmware reset on one side wipes the fan curve the other side just
committed, and the two contend for ownership of `power/control`. That is
worse than duplicated tuning, so `daemon/tunerd.py` refuses to start while a
sibling is clearly live, unless the operator opts out with
`TUNERD_ALLOW_SIBLING`.

`detect_sibling_daemon()` gathers two independent pieces of evidence (a
fresh, non-empty sibling state file, and a systemd unit that reports active
or activating) and returns a `SiblingDaemon` verdict. A stale state file
alone is deliberately not treated as the sibling running: a daemon that died
hours ago leaves its file behind, and refusing to start forever because of a
stale file would be its own bug.

This module only ever reads. It never writes a file, a sysfs attribute, or
any other state, and its default unit probe never calls `sudo`.
"""

from __future__ import annotations

import inspect
import os
import subprocess
import time
from dataclasses import dataclass
from typing import Callable

#: Default path of the sibling daemon's runtime state file. The sibling holds
#: the card awake here (its state reads ACTIVE_HELD while VRAM is resident),
#: so a fresh file is evidence that it is managing the GPU right now.
DEFAULT_STATE_PATH = "/run/r9700-tunerd/state"

#: Default systemd unit name of the sibling daemon.
DEFAULT_UNIT_NAME = "r9700-tunerd.service"

#: A state file older than this many seconds is treated as stale. A daemon
#: that died hours ago leaves its file behind, so age is what separates a
#: live owner from a corpse.
DEFAULT_STALE_AFTER_S = 900.0

#: `systemctl is-active` output strings that mean the unit is running or on
#: its way up.
UNIT_ACTIVE_STATES = ("active", "activating")

#: Environment variable overriding the sibling state file path (read by
#: `daemon/tunerd.py`, not by `detect_sibling_daemon` itself).
STATE_PATH_ENV = "TUNERD_SIBLING_STATE_PATH"

#: Environment variable overriding the sibling unit name.
UNIT_NAME_ENV = "TUNERD_SIBLING_UNIT"

#: Environment variable that downgrades a detected sibling from a refusal to
#: a loud warning when it holds one of `ALLOW_SIBLING_TRUE_TOKENS`.
ALLOW_SIBLING_ENV = "TUNERD_ALLOW_SIBLING"

#: Tokens (compared case-insensitively, after stripping) that set
#: `TUNERD_ALLOW_SIBLING`.
ALLOW_SIBLING_TRUE_TOKENS = ("1", "true")

#: Evidence tags recorded in `SiblingDaemon.evidence`; each entry is the tag,
#: a colon, and a human-readable detail.
EVIDENCE_STATE_FILE_FRESH = "state-file-fresh"
EVIDENCE_UNIT_ACTIVE = "unit-active"
EVIDENCE_UNIT_ACTIVATING = "unit-activating"

#: Timeout for the default `systemctl is-active` probe, in seconds.
_SYSTEMCTL_TIMEOUT_S = 5.0


@dataclass(frozen=True)
class SiblingDaemon:
    """The detector's verdict.

    `detected` is True when at least one piece of evidence fired. `evidence`
    records every piece that fired (so an operator can see whether one or
    both of the independent signals agreed). `state_file`/`state_mtime` echo
    what was observed on disk, or None when there was no file. `reason` is
    always a non-empty human-readable explanation, whether or not a sibling
    was detected.
    """

    detected: bool
    evidence: tuple[str, ...]
    state_file: str | None
    state_mtime: float | None
    reason: str


def default_unit_state_probe(unit_name: str) -> str:
    """Return the systemd state of `unit_name` as a lowercase string.

    Runs `systemctl is-active <unit_name>` read-only (never `sudo`, never a
    start/stop/enable/disable). It never raises: a missing `systemctl`, a
    timeout, an unreadable exit status, or any output that is not one of
    `UNIT_ACTIVE_STATES` is reported as "inactive", so a broken probe can
    never be the thing that blocks startup.
    """
    try:
        result = subprocess.run(
            ["systemctl", "is-active", unit_name],
            capture_output=True,
            text=True,
            timeout=_SYSTEMCTL_TIMEOUT_S,
            check=False,
        )
    except Exception:
        return "inactive"
    lines = (result.stdout or "").strip().splitlines()
    state = lines[0].strip().lower() if lines else ""
    if state in UNIT_ACTIVE_STATES:
        return state
    return "inactive"


def _invoke_probe(probe: Callable[..., str], unit_name: str) -> str:
    """Call an injected probe with the unit name when it accepts one, or with
    no arguments when it does not. Keeps `detect_sibling_daemon` testable
    with either `lambda: "active"` or `lambda unit: "active"`.
    """
    try:
        signature = inspect.signature(probe)
    except (TypeError, ValueError):
        return probe()
    accepts_positional = any(
        p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        for p in signature.parameters.values()
    )
    if accepts_positional:
        return probe(unit_name)
    return probe()


def _unit_state(probe: Callable[..., str], unit_name: str) -> str:
    """Coerce whatever the probe returns into a known state string.

    Any exception from the probe, a None return, or unrecognised output is
    treated as "inactive" rather than propagated: an injected or default
    probe must never turn a startup check into a crash.
    """
    try:
        raw = _invoke_probe(probe, unit_name)
    except Exception:
        return "inactive"
    if raw is None:
        return "inactive"
    try:
        state = str(raw).strip().lower()
    except Exception:
        return "inactive"
    if state in UNIT_ACTIVE_STATES:
        return state
    return "inactive"


def _build_reason(
    detected: bool,
    evidence: tuple[str, ...],
    state_path: str,
    unit_name: str,
    state_note: str | None,
) -> str:
    """Always return a non-empty explanation of the verdict."""
    if detected:
        joined = "; ".join(evidence)
        return (
            f"sibling daemon detected for unit {unit_name}: {len(evidence)} piece(s) of "
            f"evidence [{joined}]. {unit_name} and this daemon both write the same GPU "
            "attributes (voltage offset, power cap, fan curve, power/control), so only "
            "one of them may run at a time"
        )
    if state_note is not None:
        return f"no sibling daemon detected: {state_note}; systemd unit {unit_name} is not active"
    return (
        f"no sibling daemon detected: no state file at {state_path} and systemd unit "
        f"{unit_name} is not active"
    )


def detect_sibling_daemon(
    *,
    state_path: str = DEFAULT_STATE_PATH,
    unit_name: str = DEFAULT_UNIT_NAME,
    unit_state_probe: Callable[..., str] | None = None,
    stale_after_s: float = DEFAULT_STALE_AFTER_S,
    time_fn: Callable[[], float] | None = None,
) -> SiblingDaemon:
    """Detect whether the sibling `r9700-tunerd` daemon owns this GPU.

    All inputs are optional keyword arguments so the whole check is testable
    against `tmp_path` without touching the real system:

    `state_path`
        The sibling's runtime state file (default
        `/run/r9700-tunerd/state`).
    `unit_name`
        The sibling's systemd unit (default `r9700-tunerd.service`).
    `unit_state_probe`
        A callable returning the unit state (default
        `default_unit_state_probe`, which runs `systemctl is-active`). Tests
        inject a fake instead of running systemctl.
    `stale_after_s`
        A state file older than this is stale and is not evidence.
    `time_fn`
        Clock used for the freshness comparison (default `time.time`).

    Detection is by evidence, and every piece that fired is recorded in the
    result's `evidence`:

    * `state-file-fresh`: the state file exists, is non-empty, and was
      written within `stale_after_s`.
    * `unit-active` / `unit-activating`: the unit reports active or
      activating.

    A stale state file in isolation is not detection: its age is explained
    in `reason` instead, so a daemon that has been dead for hours cannot
    block startup forever.
    """
    probe = unit_state_probe or default_unit_state_probe
    now = time.time() if time_fn is None else time_fn()

    evidence: list[str] = []
    state_file: str | None = None
    state_mtime: float | None = None
    state_note: str | None = None

    try:
        stat_result = os.stat(state_path)
    except OSError:
        stat_result = None

    if stat_result is not None:
        state_file = state_path
        state_mtime = stat_result.st_mtime
        age = max(0.0, now - state_mtime)
        if stat_result.st_size <= 0:
            state_note = (
                f"a state file exists at {state_path} but it is empty, so it carries no "
                "evidence that the sibling daemon is running"
            )
        elif age <= stale_after_s:
            evidence.append(
                f"{EVIDENCE_STATE_FILE_FRESH}: {state_path} exists, is non-empty, and was "
                f"written {age:.0f}s ago (<= {stale_after_s:.0f}s)"
            )
        else:
            state_note = (
                f"a state file exists at {state_path} but it is stale (written {age:.0f}s "
                f"ago, older than the {stale_after_s:.0f}s limit), and a daemon that died "
                "hours ago leaves its state file behind, so a stale file alone is not "
                "treated as the sibling running"
            )

    unit_state = _unit_state(probe, unit_name)
    if unit_state == "activating":
        evidence.append(f"{EVIDENCE_UNIT_ACTIVATING}: systemd unit {unit_name} reports activating")
    elif unit_state == "active":
        evidence.append(f"{EVIDENCE_UNIT_ACTIVE}: systemd unit {unit_name} reports active")

    evidence_tuple = tuple(evidence)
    reason = _build_reason(
        bool(evidence_tuple), evidence_tuple, state_path, unit_name, state_note
    )
    return SiblingDaemon(
        detected=bool(evidence_tuple),
        evidence=evidence_tuple,
        state_file=state_file,
        state_mtime=state_mtime,
        reason=reason,
    )


def sibling_state_path_from_env() -> str:
    """Return the sibling state path, honouring `TUNERD_SIBLING_STATE_PATH`."""
    return os.environ.get(STATE_PATH_ENV) or DEFAULT_STATE_PATH


def sibling_unit_name_from_env() -> str:
    """Return the sibling unit name, honouring `TUNERD_SIBLING_UNIT`."""
    return os.environ.get(UNIT_NAME_ENV) or DEFAULT_UNIT_NAME


def allow_sibling_from_env() -> bool:
    """True when `TUNERD_ALLOW_SIBLING` is set to a truthy token (1 or true)."""
    raw = os.environ.get(ALLOW_SIBLING_ENV)
    if raw is None:
        return False
    return raw.strip().lower() in ALLOW_SIBLING_TRUE_TOKENS

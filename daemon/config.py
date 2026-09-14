"""tunerd's KEY=VALUE configuration file, and its validation.

The daemon reads one plain `KEY=VALUE` file (comments start with `#`, blank
lines ignored), matching the format the sibling r9700-tunerd daemon uses:

    # enable (1) or disable (0) the VRAM eviction guard
    EVICT_GUARD=1
    # hold the card awake once VRAM in use reaches this fraction of GTT
    EVICT_GUARD_MARGIN=0.90
    # fan engage gate, degrees C below which the firmware keeps the fan
    # (true 0 RPM) and at/above which the user's curve is committed
    FAN_ENGAGE_C=35
    FAN_HYSTERESIS_C=3

The path defaults to `/etc/tunerd/tunerd.conf` and can be overridden with
the `TUNERD_CONFIG` environment variable. A missing file, a missing key, or
an invalid value never stops the daemon: the key falls back to its
documented default and the problem is reported in `DaemonConfig.problems`
so the daemon can log it. That mirrors how the rest of the daemon treats
on-disk state (`daemon.state._load` swallows a corrupt `state.json` rather
than refusing to start), and matches the safety rule that a bad config must
fall back to the conservative default, not disable a safety feature.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from shared import safety
from shared.protocol import JsonRpcError

#: Default config file path, overridable with TUNERD_CONFIG.
DEFAULT_CONFIG_PATH = "/etc/tunerd/tunerd.conf"

#: Environment variable naming an alternative config file path.
CONFIG_PATH_ENV = "TUNERD_CONFIG"

#: Key enabling/disabling the VRAM eviction guard (0 or 1).
EVICT_GUARD_KEY = "EVICT_GUARD"
#: Key setting the eviction guard's engage margin (fraction of total GTT).
EVICT_GUARD_MARGIN_KEY = "EVICT_GUARD_MARGIN"
#: Key setting the fan engage threshold in °C (0 disables the gate).
FAN_ENGAGE_C_KEY = "FAN_ENGAGE_C"
#: Key setting the fan release hysteresis in °C.
FAN_HYSTERESIS_C_KEY = "FAN_HYSTERESIS_C"

#: Documented default for EVICT_GUARD: enabled.
EVICT_GUARD_DEFAULT_ENABLED = True

#: Documented default for FAN_ENGAGE_C: the owner's 35 C (below it the fan
#: runs to 0 because the OD table is left with the firmware).
FAN_ENGAGE_C_DEFAULT = safety.FAN_ENGAGE_C
#: Documented default for FAN_HYSTERESIS_C.
FAN_HYSTERESIS_C_DEFAULT = safety.FAN_HYSTERESIS_C

#: The tokens EVICT_GUARD accepts, per the sibling daemon's format.
_TRUE_TOKENS = ("1",)
_FALSE_TOKENS = ("0",)


@dataclass(frozen=True)
class DaemonConfig:
    """Validated daemon configuration.

    `problems` carries one human-readable line per rejected key/value; it is
    empty when the file (or each present key) validated cleanly. Every field
    always holds a usable value, so callers never have to reason about
    invalid input.
    """

    evict_guard: bool = EVICT_GUARD_DEFAULT_ENABLED
    evict_guard_margin: float = safety.EVICT_GUARD_MARGIN_DEFAULT
    #: Fan engage gate: at/above this junction temperature the daemon commits
    #: the configured fan curve; below (this - hysteresis) it releases the OD
    #: table back to the firmware, which is how the card reaches true 0 RPM.
    fan_engage_c: float = FAN_ENGAGE_C_DEFAULT
    fan_hysteresis_c: float = FAN_HYSTERESIS_C_DEFAULT
    problems: tuple[str, ...] = ()


def default_config_path() -> str:
    """Return the config file path the daemon should read."""
    return os.environ.get(CONFIG_PATH_ENV) or DEFAULT_CONFIG_PATH


def parse_config_text(text: str) -> dict[str, str]:
    """Parse KEY=VALUE config text into a dict.

    Blank lines and `#` comments are ignored; a line without `=` is ignored
    too (it cannot carry a value). Later occurrences of a key win.
    """
    parsed: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key:
            continue
        parsed[key] = value.strip()
    return parsed


def load_config_dict(path: str | None = None) -> dict[str, str]:
    """Read and parse the config file, returning {} if it cannot be read."""
    config_path = path or default_config_path()
    try:
        with open(config_path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return {}
    return parse_config_text(text)


def validate_daemon_config(raw: dict[str, str]) -> DaemonConfig:
    """Validate a parsed config dict, collecting problems.

    EVICT_GUARD accepts exactly "0" or "1" (default 1, enabled) and
    EVICT_GUARD_MARGIN must satisfy `shared.safety.validate_evict_guard_margin`.
    FAN_ENGAGE_C must satisfy `shared.safety.validate_fan_engage_c` (0 disables
    the gate and commits the curve always) and FAN_HYSTERESIS_C must satisfy
    `shared.safety.validate_fan_hysteresis_c`. Any rejected value falls back to
    its default and contributes one line to `DaemonConfig.problems`.
    """
    problems: list[str] = []

    enabled = EVICT_GUARD_DEFAULT_ENABLED
    if EVICT_GUARD_KEY in raw:
        token = raw[EVICT_GUARD_KEY]
        normalized = token.lower()
        if normalized in _TRUE_TOKENS:
            enabled = True
        elif normalized in _FALSE_TOKENS:
            enabled = False
        else:
            problems.append(
                f"{EVICT_GUARD_KEY}={token!r} is not 0 or 1; "
                f"using default {int(EVICT_GUARD_DEFAULT_ENABLED)} (enabled)"
            )

    margin = safety.EVICT_GUARD_MARGIN_DEFAULT
    if EVICT_GUARD_MARGIN_KEY in raw:
        token = raw[EVICT_GUARD_MARGIN_KEY]
        try:
            candidate = float(token)
        except ValueError:
            problems.append(
                f"{EVICT_GUARD_MARGIN_KEY}={token!r} is not a valid number; "
                f"using default {safety.EVICT_GUARD_MARGIN_DEFAULT}"
            )
        else:
            try:
                margin = safety.validate_evict_guard_margin(candidate)
            except JsonRpcError:
                problems.append(
                    f"{EVICT_GUARD_MARGIN_KEY}={token!r} is out of range "
                    f"(must be > 0.0 and <= {safety.EVICT_GUARD_MARGIN_MAX}); "
                    f"using default {safety.EVICT_GUARD_MARGIN_DEFAULT}"
                )

    # The fan engage gate (0 C disables it and commits the curve always). Both
    # values share the shape of the margin above: a non-number or an
    # out-of-range value falls back to the documented default and is reported.
    fan_engage_c = FAN_ENGAGE_C_DEFAULT
    if FAN_ENGAGE_C_KEY in raw:
        token = raw[FAN_ENGAGE_C_KEY]
        try:
            candidate = float(token)
        except ValueError:
            problems.append(
                f"{FAN_ENGAGE_C_KEY}={token!r} is not a valid number; "
                f"using default {FAN_ENGAGE_C_DEFAULT:g}"
            )
        else:
            try:
                fan_engage_c = safety.validate_fan_engage_c(candidate)
            except JsonRpcError:
                problems.append(
                    f"{FAN_ENGAGE_C_KEY}={token!r} is out of range "
                    f"(must be 0.0..{safety.FAN_ENGAGE_C_MAX:g} C); "
                    f"using default {FAN_ENGAGE_C_DEFAULT:g}"
                )

    fan_hysteresis_c = FAN_HYSTERESIS_C_DEFAULT
    if FAN_HYSTERESIS_C_KEY in raw:
        token = raw[FAN_HYSTERESIS_C_KEY]
        try:
            candidate = float(token)
        except ValueError:
            problems.append(
                f"{FAN_HYSTERESIS_C_KEY}={token!r} is not a valid number; "
                f"using default {FAN_HYSTERESIS_C_DEFAULT:g}"
            )
        else:
            try:
                fan_hysteresis_c = safety.validate_fan_hysteresis_c(candidate)
            except JsonRpcError:
                problems.append(
                    f"{FAN_HYSTERESIS_C_KEY}={token!r} is out of range "
                    f"(must be 0.0..25.0 C); using default {FAN_HYSTERESIS_C_DEFAULT:g}"
                )

    return DaemonConfig(
        evict_guard=enabled,
        evict_guard_margin=margin,
        fan_engage_c=fan_engage_c,
        fan_hysteresis_c=fan_hysteresis_c,
        problems=tuple(problems),
    )


def load_daemon_config(path: str | None = None) -> DaemonConfig:
    """Read, parse, and validate the daemon config file."""
    return validate_daemon_config(load_config_dict(path))

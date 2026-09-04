"""Profile model: JSON (de)serialization, builtin profiles, on-disk store,
and auto-switch evaluation.

Builds on `shared.protocol.Profile` / `shared.protocol.FanState` for the
data shape and `shared.protocol.AutoSwitchRule` for auto-switch rules.
"""

from __future__ import annotations

import datetime
import json
import os
import tempfile

from shared.protocol import (
    AutoSwitchRule,
    FanState,
    JsonRpcError,
    PROFILE_SOURCE_BUILTIN,
    Profile,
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

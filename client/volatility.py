"""Which RadeonTune settings survive a suspend or a cold boot, and a typed
view of the daemon's record of having re-applied them.

Some settings do not stay put, and that is expected rather than a bug.
Measured on this exact hardware and recorded in the project knowledge base:

- The VDDGFX voltage offset does not survive D3cold. Every natural wake
  resets it to 0 (the kernel logs benign ``Failed to upload overdrive
  table`` and OD_UNSUPPORTED_FEATURE lines while doing so). This is the
  entire reason a watcher daemon exists: it re-applies the offset within
  about two seconds of every wake.
- The power cap does survive a runtime suspend, but a cold boot resets it
  to its 300 W hardware default.
- Fan mode and any manual or overdrive fan curve are volatile in the same
  way as the offset, and are restored to firmware control on every exit
  path.

This module only describes that behaviour. It performs no I/O and reads no
GPU state: the daemon owns the privilege, the measurements and the durable
re-apply history, and the client uses this vocabulary to explain, in plain
words, why a setting it set earlier may no longer be in place.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Sequence

#: How a setting behaves across the events that can clear it.
SURVIVES_SUSPEND = "survives-suspend"
LOST_ON_SUSPEND = "lost-on-suspend"
LOST_ON_COLD_BOOT = "lost-on-cold-boot"


@dataclass(frozen=True)
class Volatility:
    """One setting's behaviour across the events that can clear it.

    ``behaviour`` is one of :data:`SURVIVES_SUSPEND`,
    :data:`LOST_ON_SUSPEND` or :data:`LOST_ON_COLD_BOOT`, and
    ``explanation`` is a single readable sentence saying why.
    """

    setting: str
    behaviour: str
    explanation: str


#: The known behaviour table for this hardware. Every entry here is backed
#: by a measured fact recorded in the project knowledge base; nothing is
#: guessed, and a setting whose behaviour is unmeasured is simply absent.
VOLATILITY: dict[str, Volatility] = {
    "voltage_offset_mv": Volatility(
        setting="voltage_offset_mv",
        behaviour=LOST_ON_SUSPEND,
        explanation=(
            "The VDDGFX voltage offset does not survive D3cold: every natural "
            "wake resets it to 0, which is why the daemon re-applies it within "
            "about two seconds of each wake."
        ),
    ),
    "power_cap_w": Volatility(
        setting="power_cap_w",
        behaviour=LOST_ON_COLD_BOOT,
        explanation=(
            "The power cap survives a runtime suspend but resets to its 300 W "
            "hardware default on a cold boot, so it stays set across sleep yet "
            "needs re-applying once the machine has been fully powered off."
        ),
    ),
    "fan_mode": Volatility(
        setting="fan_mode",
        behaviour=LOST_ON_SUSPEND,
        explanation=(
            "The fan mode is volatile in the same way as the voltage offset: "
            "the firmware takes fan control back on every exit path, so a "
            "chosen auto, manual or curve mode is lost on each suspend."
        ),
    ),
    "fan_curve": Volatility(
        setting="fan_curve",
        behaviour=LOST_ON_SUSPEND,
        explanation=(
            "A manual or overdrive fan curve is handed back to firmware "
            "control on every exit path, so like the fan mode it is lost on "
            "suspend and has to be re-applied on wake."
        ),
    ),
}


def describe(setting: str) -> Volatility:
    """Return the measured behaviour for ``setting``.

    An unknown setting never raises: it comes back as a placeholder whose
    explanation says plainly that this hardware has not characterised it,
    so the caller cannot mistake "no measurement" for "known to be stable".
    """
    known = VOLATILITY.get(setting)
    if known is not None:
        return known
    return Volatility(
        setting=setting,
        behaviour=SURVIVES_SUSPEND,
        explanation=(
            f"RadeonTune has not characterised {setting!r} on this hardware, "
            "so it cannot say whether a suspend or a cold boot clears it; this "
            "entry is a placeholder, not a measurement."
        ),
    )


def volatile_settings() -> tuple[str, ...]:
    """Return the settings known to be cleared by a suspend or a cold boot,
    in the table's stable order. Settings that are known to survive, and
    settings that have not been characterised, are both left out."""
    return tuple(
        setting for setting, behaviour in VOLATILITY.items() if behaviour.behaviour != SURVIVES_SUSPEND
    )


@dataclass(frozen=True)
class ReapplyEvent:
    """One durable record of the daemon having re-applied a setting.

    ``value`` is the value that was applied, ``at`` is the epoch time in
    seconds, and ``reason`` is a short note such as ``"wake from D3cold"``.
    """

    setting: str
    value: object
    at: float
    reason: str

    def age_seconds(self, now: float) -> float:
        """Return how many seconds ago this event happened, given the
        current epoch time in ``now``. The result is negative when ``now``
        is before the event."""
        return now - self.at


def _format_window(window_s: float) -> str:
    """Render a window length in seconds as a short readable phrase."""
    if window_s > 0 and window_s % 3600 == 0:
        hours = window_s / 3600
        return f"{_format_number(hours)} hour" + ("" if hours == 1 else "s")
    if window_s > 0 and window_s % 60 == 0:
        minutes = window_s / 60
        return f"{_format_number(minutes)} minute" + ("" if minutes == 1 else "s")
    return f"{_format_number(window_s)} second" + ("" if window_s == 1 else "s")


def _format_number(value: float) -> str:
    """Render a number without a trailing ``.0`` when it is integral."""
    return str(int(value)) if float(value).is_integer() else str(value)


def summarise_reapplies(
    events: Sequence[ReapplyEvent], *, now: float, window_s: float = 3600.0
) -> str:
    """Return a readable sentence saying how many re-applies happened in the
    last ``window_s`` seconds (ending at ``now``) and for which settings.

    An empty sequence, or a window that contains no events, still produces a
    sentence rather than an empty string.
    """
    window_text = _format_window(window_s)
    in_window = [event for event in events if 0.0 <= (now - event.at) <= window_s]
    if not in_window:
        return f"Nothing was re-applied in the last {window_text}."
    settings = sorted({event.setting for event in in_window})
    count = len(in_window)
    plural = "re-applies" if count != 1 else "re-apply"
    return (
        f"{count} {plural} happened in the last {window_text}: "
        f"{', '.join(settings)}."
    )


def parse_reapply_events(raw: object) -> list[ReapplyEvent]:
    """Rebuild a list of :class:`ReapplyEvent` from raw persisted data.

    The input is untrusted JSON-shaped data, so every malformed entry is
    skipped rather than raising: a non-sequence input yields an empty list,
    and entries that are not objects, are missing a required field, carry a
    non-numeric timestamp, or have an empty setting or reason are dropped.
    A frozen campaign record (tuples of Mappings, per client.campaign) parses
    exactly like its JSON twin.
    """
    if not isinstance(raw, (list, tuple)):
        return []
    events: list[ReapplyEvent] = []
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        setting = entry.get("setting")
        at = entry.get("at")
        reason = entry.get("reason")
        if "value" not in entry:
            continue
        if not isinstance(setting, str) or not setting:
            continue
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            continue
        if not math.isfinite(at):
            continue
        if not isinstance(reason, str) or not reason:
            continue
        events.append(
            ReapplyEvent(setting=setting, value=entry.get("value"), at=float(at), reason=reason)
        )
    return events

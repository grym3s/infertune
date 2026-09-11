"""Auto-revert safety net: turn daemon instability notifications into a single,
rate-limited fall back to the last known-good profile.

Aggressive tuning is only safe to try if a bad result undoes itself. The daemon
already reacts to a thermal emergency and to a driver reset (see
``daemon/watchdog.py``); this module is the client half that notices those
events, decides whether the tuning the user applied should be rolled back to a
profile that was known to be good, does that at most once per cooldown, and
produces a plain-English sentence explaining exactly what happened and why.

Two pieces:

  - :func:`classify_notification` turns a raw daemon notification into an
    :class:`InstabilityEvent`, or None for anything that is not a sign of
    instability. It never raises on a missing or oddly-typed payload: an
    unrecognised shape is None.
  - :func:`decide_revert` is the pure decision. Given the events seen so far,
    the cooldown bookkeeping and the recorded safe profile, it returns a
    :class:`RevertDecision` whose ``reason`` is always a readable sentence.

:class:`AutoRevertWatcher` binds those two to Qt signals. It is deliberately
dumb about transport: it never opens a socket and never calls the daemon. The
caller feeds it events and registers an apply callback, so it is fully testable
without a daemon and cannot touch hardware on its own.

This module is standard library plus PySide6 signals. It has no GUI widgets and
no hardware access.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass

from PySide6.QtCore import QObject, Signal

from shared.protocol import (
    NOTIFY_WATCHDOG,
    WATCHDOG_EVENT_DRIVER_RESET,
    WATCHDOG_EVENT_THERMAL_EMERGENCY,
)

#: How many instability events for one GPU, inside the window, force a revert.
DEFAULT_TRIGGER_COUNT = 2

#: How far back, in seconds, an event still counts towards the trigger count.
DEFAULT_WINDOW_S = 600.0

#: How long after a revert any further revert is suppressed, in seconds. This
#: is what stops a revert loop from thrashing a card that is genuinely failing.
DEFAULT_COOLDOWN_S = 1800.0

#: kind for an event that came from the daemon watchdog's own notifications
#: (a thermal emergency), as opposed to a detected driver reset.
KIND_WATCHDOG = "watchdog"

#: kind for a detected driver reset or device loss.
KIND_DRIVER_RESET = "driver_reset"

__all__ = [
    "DEFAULT_TRIGGER_COUNT",
    "DEFAULT_WINDOW_S",
    "DEFAULT_COOLDOWN_S",
    "KIND_WATCHDOG",
    "KIND_DRIVER_RESET",
    "InstabilityEvent",
    "RevertDecision",
    "classify_notification",
    "decide_revert",
    "AutoRevertWatcher",
]


@dataclass(frozen=True)
class InstabilityEvent:
    """One sign that the GPU misbehaved at the tuning currently applied.

    ``kind`` is ``"watchdog"`` or ``"driver_reset"``; ``gpu`` is the GPU id the
    daemon named, or an empty string when it did not name one; ``detail`` is a
    human sentence from the daemon (or one this module supplies); ``at`` is the
    epoch time the client saw the event. Frozen because an event records
    something that already happened.
    """

    kind: str
    gpu: str
    detail: str
    at: float


@dataclass(frozen=True)
class RevertDecision:
    """The outcome of one evaluation, with a reason a user can act on.

    ``should_revert`` is True only when enough events for one GPU arrived inside
    the window, a last known-good profile is recorded and the cooldown is over.
    ``target_profile`` is that profile name when a revert is due, else None (a
    profile name is never invented). ``events_considered`` is how many
    in-window events counted towards the trigger for the GPU in question.
    ``suppressed_by_cooldown`` is True when a recent revert is what stopped it.
    ``reason`` is always a readable, non-empty sentence.
    """

    should_revert: bool
    target_profile: str | None
    reason: str
    events_considered: int
    suppressed_by_cooldown: bool


# ---------------------------------------------------------------------------
# Small coercion helpers (never raise)
# ---------------------------------------------------------------------------


def _as_float(value) -> float | None:
    """The value as a finite float, or None when it is not a usable number.

    Booleans, NaN and the infinities are rejected so a stray payload can never
    be mistaken for a timestamp or a threshold.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _as_duration(value, default: float) -> float:
    """A non-negative duration in seconds, falling back to the default.

    A missing, negative or non-numeric duration is never allowed to shorten a
    safety window or a cooldown: it falls back to the documented default.
    """
    number = _as_float(value)
    if number is None or number < 0:
        return default
    return number


def _as_trigger_count(value) -> int:
    """The trigger count as an int at least 1, falling back to the default.

    A zero or negative count would let a single stale event revert a card, so
    anything below 1 falls back to DEFAULT_TRIGGER_COUNT.
    """
    number = _as_float(value)
    if number is None or number < 1:
        return DEFAULT_TRIGGER_COUNT
    return int(number)


def _token(value) -> str:
    """Normalise a notification's event name for tolerant matching.

    A non-string, an empty string, or a name with spaces or dashes in place of
    underscores normalises to a canonical lower-case token; anything unusable
    becomes the empty string, which matches no known event.
    """
    if not isinstance(value, str):
        return ""
    return value.strip().lower().replace("-", "_").replace(" ", "_")


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def _event_from(kind: str, params: dict, at: float, default_detail: str) -> InstabilityEvent:
    """Build an InstabilityEvent from a notification's params, defensively.

    A missing or non-string ``gpu`` becomes an empty string (the GPU is
    unknown, never invented), and a missing or empty ``detail`` becomes the
    supplied default sentence.
    """
    raw_gpu = params.get("gpu")
    gpu = raw_gpu.strip() if isinstance(raw_gpu, str) else ""
    raw_detail = params.get("detail")
    if isinstance(raw_detail, str) and raw_detail.strip():
        detail = raw_detail
    else:
        detail = default_detail
    return InstabilityEvent(kind=kind, gpu=gpu, detail=detail, at=at)


def classify_notification(method: str, params: dict, *, now: float) -> InstabilityEvent | None:
    """Turn one daemon notification into an InstabilityEvent, or None.

    Recognises the daemon watchdog's instability notifications (a thermal
    emergency, which forces the fan to auto and the voltage offset to 0, and a
    detected driver reset) and anything else that clearly names a driver reset.
    A watchdog ``recovered`` notification signals that the card came back, not
    that it is unstable, so it is None here: this module must never revert on
    good news.

    Never raises. A payload that is not a dict, an ``event`` that is missing or
    not a string, or a method that is not a string all yield None.
    """
    at = _as_float(now)
    if at is None:
        at = 0.0
    if not isinstance(params, dict):
        return None

    token = _token(params.get("event"))
    method_name = method if isinstance(method, str) else ""

    if method_name == NOTIFY_WATCHDOG:
        if token == WATCHDOG_EVENT_THERMAL_EMERGENCY:
            return _event_from(
                KIND_WATCHDOG,
                params,
                at,
                "the daemon watchdog reported a thermal emergency",
            )
        if token == WATCHDOG_EVENT_DRIVER_RESET:
            return _event_from(
                KIND_DRIVER_RESET,
                params,
                at,
                "the daemon watchdog reported a driver reset",
            )
        return None

    # A driver reset named outside the watchdog method (a different transport
    # or a flattened notification) is still clearly a driver reset.
    if token == WATCHDOG_EVENT_DRIVER_RESET:
        return _event_from(
            KIND_DRIVER_RESET,
            params,
            at,
            "a daemon notification reported a driver reset",
        )
    return None


# ---------------------------------------------------------------------------
# The decision
# ---------------------------------------------------------------------------


def _seen(count: int, gpu_label: str) -> str:
    """A sentence-ready clause: how many instability events were seen, and for
    which GPU. Never empty."""
    if count <= 0:
        return f"no instability events were seen for {gpu_label}"
    if count == 1:
        return f"1 instability event was seen for {gpu_label}"
    return f"{count} instability events were seen for {gpu_label}"


def _start_capital(clause: str) -> str:
    """Upper-case only the first character of a clause.

    ``str.capitalize()`` cannot be used here: it would lower-case the rest of
    the sentence, mangling a GPU id or a profile name embedded in it.
    """
    if not clause:
        return clause
    return clause[0].upper() + clause[1:]


def _subject_gpu(events, now: float, window: float) -> tuple[str | None, int]:
    """The GPU with the most in-window events, and that count.

    Only events whose ``at`` falls inside ``[now - window, now]`` and whose
    ``gpu`` is a string are considered. Events for other GPUs never add to one
    another's count: the subject is the single GPU with the most in-window
    events, ties broken by the most recent event. Returns (None, 0) when
    nothing qualifies. Never raises, whatever the input iterable holds.
    """
    if events is None:
        return None, 0
    try:
        iterator = iter(events)
    except TypeError:
        return None, 0

    counts: dict[str, int] = {}
    latest: dict[str, float] = {}
    for event in iterator:
        gpu = getattr(event, "gpu", None)
        at = _as_float(getattr(event, "at", None))
        if not isinstance(gpu, str) or at is None:
            continue
        if at < now - window or at > now:
            continue
        counts[gpu] = counts.get(gpu, 0) + 1
        previous = latest.get(gpu)
        if previous is None or at > previous:
            latest[gpu] = at

    if not counts:
        return None, 0
    subject = max(counts, key=lambda gpu: (counts[gpu], latest.get(gpu, 0.0)))
    return subject, counts[subject]


def decide_revert(
    events,
    *,
    now,
    last_revert_at,
    last_known_good,
    trigger_count=DEFAULT_TRIGGER_COUNT,
    window_s=DEFAULT_WINDOW_S,
    cooldown_s=DEFAULT_COOLDOWN_S,
) -> RevertDecision:
    """Decide whether the tuning should be rolled back to the last known-good
    profile, and explain the decision in a readable sentence.

    Only events for the same GPU, inside ``window_s`` of ``now``, count, and a
    revert needs ``trigger_count`` of them. A cooldown since the last revert
    suppresses a revert that would otherwise happen. A revert also requires a
    recorded last known-good profile name: without one, nothing is reverted and
    the reason says so, rather than falling back to something arbitrary.

    Pure: no I/O, no clock of its own (``now`` is supplied), never raises.
    """
    now_f = _as_float(now)
    if now_f is None:
        now_f = 0.0
    window = _as_duration(window_s, DEFAULT_WINDOW_S)
    cooldown = _as_duration(cooldown_s, DEFAULT_COOLDOWN_S)
    threshold = _as_trigger_count(trigger_count)

    subject, count = _subject_gpu(events, now_f, window)
    gpu_label = subject if subject else "the GPU"

    # Cooldown first: a recent revert is the most immediate and actionable
    # reason a further revert will not happen, however many events arrive.
    last_f = _as_float(last_revert_at)
    if last_f is not None:
        elapsed = now_f - last_f
        if elapsed < cooldown:
            remaining = max(0.0, cooldown - elapsed)
            reason = (
                f"A revert was applied {elapsed:.0f} s ago and the "
                f"{cooldown:.0f} s cooldown still has {remaining:.0f} s to run, so "
                f"{gpu_label} was left as it is rather than risk a revert loop on "
                "a card that may be failing."
            )
            return RevertDecision(False, None, reason, count, True)

    # A revert needs a destination. Without a recorded known-good profile there
    # is nothing safe to fall back to, and a profile name is never invented.
    target = (
        last_known_good
        if isinstance(last_known_good, str) and last_known_good.strip()
        else None
    )
    if target is None:
        reason = (
            f"{_start_capital(_seen(count, gpu_label))}, but no last known-good "
            "profile is recorded, so there is nothing safe to fall back to."
        )
        return RevertDecision(False, None, reason, count, False)

    if count < threshold:
        reason = (
            f"{_start_capital(_seen(count, gpu_label))} within the last "
            f"{window:.0f} s, and a revert needs {threshold}."
        )
        return RevertDecision(False, None, reason, count, False)

    reason = (
        f"{_start_capital(_seen(count, gpu_label))} within the last {window:.0f} s, "
        f"which reached the threshold of {threshold}, so {gpu_label} was returned "
        f"to the last known-good profile {target!r}."
    )
    return RevertDecision(True, target, reason, count, False)


# ---------------------------------------------------------------------------
# The Qt-facing watcher
# ---------------------------------------------------------------------------


class AutoRevertWatcher(QObject):
    """Watches instability events and applies at most one revert per cooldown.

    Transport-free by design: the caller feeds events in with
    :meth:`note_event` (normally from an ``IpcBridge.watchdog`` notification,
    after :func:`classify_notification`) and registers the apply action with
    :meth:`apply_callback`. This class never opens a socket, never calls the
    daemon and never touches hardware, so it is fully testable with synthetic
    events.

    Every evaluation emits :attr:`decided` with the decision as a dict, so a UI
    can show what was considered even when nothing happened. When a revert is
    due it records the time, emits :attr:`reverted` with the target profile and
    invokes the apply callback once, then stays quiet until the cooldown
    expires.
    """

    #: The target profile name, when a revert is applied.
    reverted = Signal(str)
    #: Every evaluation, as a RevertDecision.to_dict()-style dict.
    decided = Signal(dict)
    #: A problem this watcher hit (an unusable event, a failing callback).
    error = Signal(str)

    def __init__(
        self,
        *,
        last_known_good=None,
        trigger_count=DEFAULT_TRIGGER_COUNT,
        window_s=DEFAULT_WINDOW_S,
        cooldown_s=DEFAULT_COOLDOWN_S,
        parent=None,
    ):
        super().__init__(parent)
        #: The recorded safe profile to fall back to, or None. Public so a UI
        #: can set it once the user has a good profile selected.
        self.last_known_good = last_known_good
        self.trigger_count = trigger_count
        self.window_s = window_s
        self.cooldown_s = cooldown_s
        self._events: list[InstabilityEvent] = []
        self._last_revert_at: float | None = None
        self._callback = None

    # -- wiring -----------------------------------------------------------

    def apply_callback(self, callback) -> None:
        """Register the action that applies a profile, or None to clear it.

        The callback is called with the target profile name exactly once per
        revert. Keeping the apply action here (rather than calling the daemon
        from this module) is what keeps the watcher free of transport and
        testable without a daemon.
        """
        if callback is not None and not callable(callback):
            raise TypeError("apply_callback() expects a callable, or None to clear it")
        self._callback = callback

    def reset_cooldown(self) -> None:
        """Forget the last revert time, so the next due revert is not
        suppressed. For an explicit user action: "try the revert again"."""
        self._last_revert_at = None

    # -- feed -------------------------------------------------------------

    def note_event(self, event, *, now=None) -> RevertDecision:
        """Feed one event in, evaluate, and act if a revert is due.

        Returns the :class:`RevertDecision` for this evaluation. Emits
        :attr:`decided` every time, and, when a revert is due, records the time,
        emits :attr:`reverted` and invokes the apply callback once. An event
        that is not an :class:`InstabilityEvent` is reported on :attr:`error`
        and ignored; it never raises.
        """
        now_f = _as_float(now)
        if now_f is None:
            now_f = time.time()

        if isinstance(event, InstabilityEvent):
            self._events.append(event)
        else:
            self.error.emit("ignored a notification that was not an InstabilityEvent")

        # Keep only what can still count, so the list cannot grow without bound
        # over a long session.
        window = _as_duration(self.window_s, DEFAULT_WINDOW_S)
        kept: list[InstabilityEvent] = []
        for stored in self._events:
            at = _as_float(stored.at)
            if at is not None and at >= now_f - window:
                kept.append(stored)
        self._events = kept

        decision = decide_revert(
            self._events,
            now=now_f,
            last_revert_at=self._last_revert_at,
            last_known_good=self.last_known_good,
            trigger_count=self.trigger_count,
            window_s=self.window_s,
            cooldown_s=self.cooldown_s,
        )
        self.decided.emit(asdict(decision))

        if decision.should_revert and decision.target_profile:
            self._last_revert_at = now_f
            self.reverted.emit(decision.target_profile)
            self._invoke_callback(decision.target_profile)

        return decision

    # -- internals --------------------------------------------------------

    def _invoke_callback(self, profile: str) -> None:
        """Call the registered apply callback once, reporting any failure.

        A failing apply must not take the watcher (or the UI) down: the failure
        is reported on :attr:`error` and the method returns normally.
        """
        callback = self._callback
        if callback is None:
            return
        try:
            callback(profile)
        except Exception as exc:
            self.error.emit(f"the apply callback failed for {profile!r}: {exc}")

"""Detect which application the user is actually looking at, so RadeonTune
can pick a tuning profile per application.

This module looks at the FOCUSED window only, on a Hyprland session: it asks
``hyprctl activewindow -j`` through an injectable command runner and reads
the ``class``, ``initialClass`` and ``title`` out of the JSON it prints. It
does not watch every window, it does not scan processes, and it knows
nothing about windows that are not focused.

Switching is the caller's job. This module only answers "which application is
focused right now" and "which rule matches it"; applying a profile,
remembering the previous one, and deciding when to re-check are all left to
the caller.

A missed detection is harmless. When the focused window cannot be read (no
``hyprctl``, no Hyprland session, a timeout, JSON that is not an object, or a
window that reports none of class, initialClass and title) the detector says
so with a reason and matching finds no rule. That simply means no switch
happens: the caller leaves whatever tuning is already in effect, and the next
poll can still succeed. Nothing is guessed and no application name is ever
invented.

Design rules, enforced by tests:

- **Never fabricate.** An unreadable window is ``known=False`` with a reason;
  an unrecognised application matches no rule and :func:`profile_for_app`
  returns ``None`` rather than a fallback profile.
- **No new dependency.** Standard library only: ``subprocess`` and ``json``.
- **Injectable.** The command runner is a constructor argument, so a test
  never touches the live Hyprland session.

Rule precedence is the order of the ``rules`` sequence: :func:`match_rule`
returns the first rule whose ``match`` is a case-insensitive substring of the
window class (or of ``initialClass`` when the class is absent). Put the more
specific rules first; a later rule can never override an earlier one.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from shared.profiles import (
    WORKLOAD_GAMING,
    WORKLOAD_INFERENCE,
)

__all__ = [
    "ACTIVE_WINDOW_COMMAND",
    "DEFAULT_RULES",
    "DEFAULT_TIMEOUT_S",
    "AppRule",
    "ForegroundApp",
    "ForegroundDetector",
    "match_rule",
    "profile_for_app",
]

#: The exact command a Hyprland session answers with the focused window's
#: JSON: ``hyprctl activewindow -j``.
ACTIVE_WINDOW_COMMAND: tuple[str, ...] = ("hyprctl", "activewindow", "-j")

#: How long the default runner waits for ``hyprctl`` before giving up. The
#: command is local and returns at once, so this is a stuck-session guard.
DEFAULT_TIMEOUT_S = 2.0

#: A runner takes an argv list and returns the command's stdout text. It is
#: expected to report a failure by raising (``FileNotFoundError`` for a
#: missing binary, ``subprocess.TimeoutExpired`` for a timeout,
#: ``subprocess.CalledProcessError`` for a non-zero exit, any other
#: ``Exception`` otherwise); :meth:`ForegroundDetector.detect` turns every
#: one of those into a ``known=False`` result rather than letting it escape.
Runner = Callable[[list[str]], str]


@dataclass(frozen=True)
class ForegroundApp:
    """The focused window, as far as it could be read.

    ``known`` is True when the window reported at least one of ``class``,
    ``initialClass`` and ``title``. The other fields are independent: a
    window with a title but no class is still known, and ``pid`` is an int
    when it was present and parseable, otherwise ``None``.

    ``reason`` is always a non-empty sentence describing what was found, or
    why nothing could be read. It is never empty, on any branch.
    """

    window_class: str | None
    initial_class: str | None
    title: str | None
    pid: int | None
    known: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_class": self.window_class,
            "initial_class": self.initial_class,
            "title": self.title,
            "pid": self.pid,
            "known": self.known,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AppRule:
    """One application-to-profile rule.

    ``match`` is matched case-insensitively as a substring of the focused
    window's class (or ``initialClass``, when the class is absent).
    ``profile`` is the profile name the caller should switch to, and
    ``workload`` is one of the ``shared.profiles`` WORKLOAD_* class constants
    so this composes with the workload switching there. ``description``
    justifies the entry.
    """

    match: str
    profile: str
    workload: str
    description: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "match": self.match,
            "profile": self.profile,
            "workload": self.workload,
            "description": self.description,
        }


#: Starter table of real, well-known window classes. It is deliberately
#: small: a class that is not certain to appear would only ever fail to
#: match, so guessing names buys nothing. Order is precedence, first match
#: wins, so a specific class goes above a generic one.
#:
#: The profiles named here are the builtin profiles from
#: ``shared.profiles``: a gaming session wants Performance, a long inference
#: session wants the quieter Efficiency.
DEFAULT_RULES: tuple[AppRule, ...] = (
    AppRule(
        match="steam",
        profile="Performance",
        workload=WORKLOAD_GAMING,
        description=(
            "Steam (window class Steam) is the launcher, store and overlay"
            " for most games on Linux, and its class also covers the"
            " steam_app_* windows a running game uses, so a focused Steam"
            " window is the clearest sign of a gaming session, which wants"
            " the Performance profile."
        ),
    ),
    AppRule(
        match="lutris",
        profile="Performance",
        workload=WORKLOAD_GAMING,
        description=(
            "Lutris (window class lutris) is a well-known Linux game manager"
            " and game runner; while it, or a game it launched, holds focus"
            " the machine is gaming, so Performance."
        ),
    ),
    AppRule(
        match="lm-studio",
        profile="Efficiency",
        workload=WORKLOAD_INFERENCE,
        description=(
            "LM Studio (window class lm-studio) is a well-known desktop"
            " application for running local language models; an inference"
            " session in it is long running and latency bound, so the quiet"
            " Efficiency profile fits better than Performance."
        ),
    ),
)


def _text_or_none(value: Any) -> str | None:
    """A non-empty stripped string, or None for anything else.

    A missing key, a null, an empty string and a non-string value all become
    None, so a blank field never looks like a real class name.
    """
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _int_or_none(value: Any) -> int | None:
    """An int for a present, parseable pid, otherwise None.

    Plain ints are kept (booleans are rejected: ``True`` is not a pid), and a
    numeric string or an integral float is parsed. Anything else, including a
    non-numeric string, is None rather than a guess.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _unknown(reason: str) -> ForegroundApp:
    """A result for a window that could not be read, with the given reason."""
    return ForegroundApp(
        window_class=None,
        initial_class=None,
        title=None,
        pid=None,
        known=False,
        reason=reason,
    )


def _known_reason(window_class: str | None, initial_class: str | None, title: str | None) -> str:
    """A non-empty sentence naming what the focused window did report."""
    if window_class is not None:
        return f"focused window class {window_class!r}"
    if initial_class is not None:
        return f"focused window reported no class, only initialClass {initial_class!r}"
    return f"focused window reported no class or initialClass, only title {title!r}"


class ForegroundDetector:
    """Reads the focused window once, on demand.

    ``detect()`` runs :data:`ACTIVE_WINDOW_COMMAND` through ``runner`` and
    parses the JSON it returns. Every failure comes back as a
    :class:`ForegroundApp` with ``known=False`` and a reason naming what
    happened; ``detect()`` itself never raises.
    """

    def __init__(self, *, runner: Runner | None = None, timeout_s: float = DEFAULT_TIMEOUT_S) -> None:
        self.timeout_s = float(timeout_s)
        self._runner: Runner = runner if runner is not None else self._subprocess_runner

    def detect(self) -> ForegroundApp:
        """Return the focused window as a :class:`ForegroundApp`.

        Never raises. A missing ``hyprctl``, a non-zero exit, a timeout, an
        empty print, output that is not JSON, and JSON that is not an object
        each produce ``known=False`` with a reason saying which it was.
        """
        try:
            stdout = self._runner(list(ACTIVE_WINDOW_COMMAND))
        except FileNotFoundError as exc:
            return _unknown(f"hyprctl is not installed or not on PATH: {exc}")
        except subprocess.TimeoutExpired:
            return _unknown(f"hyprctl did not answer within {self.timeout_s:g} seconds")
        except subprocess.CalledProcessError as exc:
            return _unknown(f"hyprctl exited with status {exc.returncode}")
        except OSError as exc:
            return _unknown(f"could not run hyprctl: {exc}")
        except Exception as exc:  # noqa: BLE001 - detect() must never raise
            return _unknown(f"the command runner raised {type(exc).__name__}: {exc}")

        if not isinstance(stdout, str):
            return _unknown(f"the command runner returned {type(stdout).__name__}, not text")
        text = stdout.strip()
        if not text:
            return _unknown("hyprctl printed nothing for the active window")

        try:
            payload = json.loads(text)
        except ValueError as exc:
            return _unknown(f"hyprctl printed output that is not JSON: {exc}")
        if not isinstance(payload, dict):
            return _unknown(f"hyprctl printed JSON {type(payload).__name__}, not an object")

        return self._from_payload(payload)

    def _from_payload(self, payload: dict[str, Any]) -> ForegroundApp:
        """Build a result from a parsed ``activewindow`` JSON object."""
        window_class = _text_or_none(payload.get("class"))
        initial_class = _text_or_none(payload.get("initialClass"))
        title = _text_or_none(payload.get("title"))
        pid = _int_or_none(payload.get("pid"))

        if window_class is None and initial_class is None and title is None:
            return _unknown(
                "the focused window reported no class, initialClass or title,"
                " so it cannot be identified"
            )
        return ForegroundApp(
            window_class=window_class,
            initial_class=initial_class,
            title=title,
            pid=pid,
            known=True,
            reason=_known_reason(window_class, initial_class, title),
        )

    def _subprocess_runner(self, argv: list[str]) -> str:
        """The default runner: run ``argv`` with :mod:`subprocess`.

        Reports failures by raising subprocess's own exceptions, which
        ``detect()`` converts into reasons: ``FileNotFoundError`` when the
        binary is missing, ``subprocess.TimeoutExpired`` on the timeout, and
        ``subprocess.CalledProcessError`` for a non-zero exit. It does not
        itself let an exception escape a ``detect()`` call.
        """
        completed = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=self.timeout_s,
            check=False,
        )
        if completed.returncode != 0:
            raise subprocess.CalledProcessError(
                completed.returncode,
                list(argv),
                output=completed.stdout,
                stderr=completed.stderr,
            )
        return completed.stdout or ""


def match_rule(app: ForegroundApp, rules: Sequence[AppRule] = DEFAULT_RULES) -> AppRule | None:
    """Return the first rule matching ``app``, or None when none does.

    ``match`` is compared case-insensitively as a substring of the window
    class, falling back to ``initialClass`` when the class is absent. Not
    matching the class does not retry against ``initialClass``: the fallback
    is only for a window whose class is missing.

    Rules are tried in the order given, so the first match wins and the order
    is the precedence mechanism. An unrecognised application returns None;
    no rule is ever guessed.
    """
    if not isinstance(app, ForegroundApp):
        return None
    if app.window_class:
        target = app.window_class
    elif app.initial_class:
        target = app.initial_class
    else:
        return None
    target_lower = target.casefold()

    for rule in rules or ():
        needle = getattr(rule, "match", None)
        if not isinstance(needle, str) or not needle:
            continue
        if needle.casefold() in target_lower:
            return rule
    return None


def profile_for_app(app: ForegroundApp, rules: Sequence[AppRule] = DEFAULT_RULES) -> str | None:
    """Return the profile name the matched rule names, or None.

    Exactly :func:`match_rule`'s rule's ``profile`` is returned, so a profile
    name no rule provides is never produced. An unknown application returns
    None: the caller keeps its current tuning rather than switching.
    """
    rule = match_rule(app, rules)
    if rule is None:
        return None
    profile = getattr(rule, "profile", None)
    if not isinstance(profile, str) or not profile:
        return None
    return profile

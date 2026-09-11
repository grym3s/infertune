"""Exercises `client.appdetect`: focused-window detection and rule matching.

The point of these tests is that a detection that could not be taken is
reported as unknown with a reason, never guessed, and that the real
`hyprctl` is never run: every test injects its own command runner, and the
one test that covers the default runner patches `subprocess.run` so no
process is spawned and no Hyprland session is touched.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from client.appdetect import (
    ACTIVE_WINDOW_COMMAND,
    DEFAULT_RULES,
    DEFAULT_TIMEOUT_S,
    AppRule,
    ForegroundApp,
    ForegroundDetector,
    match_rule,
    profile_for_app,
)
from shared.profiles import (
    WORKLOAD_GAMING,
    WORKLOAD_IDLE,
    WORKLOAD_INFERENCE,
    WORKLOADS,
)

EXPECTED_ARGV = ["hyprctl", "activewindow", "-j"]

#: A realistic `hyprctl activewindow -j` object, key order and extra keys
#: included: a real dump carries many more keys than the four read here.
REALISTIC_PAYLOAD = {
    "address": "0x55c1e2f3a4b5",
    "mapped": True,
    "hidden": False,
    "at": [592, 148],
    "size": [1920, 1080],
    "workspace": {"id": 2, "name": "2"},
    "floating": False,
    "pseudo": False,
    "monitor": 0,
    "class": "firefox",
    "initialClass": "firefox",
    "title": "Mozilla Firefox",
    "initialTitle": "Mozilla Firefox",
    "pid": 4242,
    "xwayland": False,
    "pinned": False,
    "fullscreen": 0,
    "grouped": [],
}


def _returning(text, calls=None):
    """A fake runner that records argv and returns `text` once per call."""

    def runner(argv):
        if calls is not None:
            calls.append(list(argv))
        return text

    return runner


def _raising(exc):
    """A fake runner that raises `exc` every time it is called."""

    def runner(argv):
        raise exc

    return runner


def _detector(text=None, *, calls=None, exc=None):
    runner = _raising(exc) if exc is not None else _returning(text, calls)
    return ForegroundDetector(runner=runner, timeout_s=1.5)


def _app(window_class=None, initial_class=None, title=None, *, known=True):
    return ForegroundApp(
        window_class=window_class,
        initial_class=initial_class,
        title=title,
        pid=None,
        known=known,
        reason="built directly by the test",
    )


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


def test_detect_reads_a_realistic_hyprland_payload():
    calls = []
    app = _detector(json.dumps(REALISTIC_PAYLOAD), calls=calls).detect()

    assert app.known is True
    assert app.window_class == "firefox"
    assert app.initial_class == "firefox"
    assert app.title == "Mozilla Firefox"
    assert app.pid == 4242
    assert app.reason
    assert calls == [EXPECTED_ARGV]


def test_detect_title_only_window_is_known():
    app = _detector(json.dumps({"title": "Some window"})).detect()

    assert app.known is True
    assert app.window_class is None
    assert app.initial_class is None
    assert app.title == "Some window"
    assert app.pid is None
    assert app.reason
    assert "title" in app.reason


def test_detect_window_without_class_initialclass_or_title_is_unknown():
    app = _detector(json.dumps({"pid": 999, "monitor": 0, "class": ""})).detect()

    assert app.known is False
    assert app.window_class is None
    assert app.initial_class is None
    assert app.title is None
    assert "no class" in app.reason


def test_detect_malformed_json_is_unknown():
    app = _detector("{not really json").detect()

    assert app.known is False
    assert app.reason
    assert "not JSON" in app.reason


def test_detect_empty_output_is_unknown():
    for empty in ("", "   \n\t "):
        app = _detector(empty).detect()
        assert app.known is False
        assert app.reason
        assert "printed nothing" in app.reason


def test_detect_json_that_is_not_an_object_is_unknown():
    for payload in ("[1, 2, 3]", '"just a string"', "42", "null"):
        app = _detector(payload).detect()
        assert app.known is False, payload
        assert app.reason
        assert "not an object" in app.reason


def test_detect_non_zero_exit_is_unknown():
    exc = subprocess.CalledProcessError(3, EXPECTED_ARGV, output="", stderr="boom")
    app = _detector(exc=exc).detect()

    assert app.known is False
    assert app.reason
    assert "3" in app.reason


def test_detect_missing_hyprctl_is_unknown():
    app = _detector(exc=FileNotFoundError("hyprctl")).detect()

    assert app.known is False
    assert app.reason
    assert "not installed" in app.reason


def test_detect_runner_that_raises_is_unknown():
    app = _detector(exc=RuntimeError("kaboom")).detect()

    assert app.known is False
    assert app.reason
    assert "RuntimeError" in app.reason
    assert "kaboom" in app.reason


def test_detect_runner_timeout_is_unknown():
    exc = subprocess.TimeoutExpired(EXPECTED_ARGV, 1.5)
    app = _detector(exc=exc).detect()

    assert app.known is False
    assert app.reason
    assert "did not answer" in app.reason


def test_detect_runner_returning_non_text_is_unknown():
    def runner(argv):
        return b'{"class": "firefox"}'

    app = ForegroundDetector(runner=runner).detect()

    assert app.known is False
    assert app.reason


def test_pid_is_an_int_only_when_parseable():
    for raw, expected in [(4242, 4242), ("4242", 4242), ("  77 ", 77), (42.0, 42), ("abc", None),
                          (42.5, None), (None, None), (True, None), ({"pid": 1}, None)]:
        payload = {"title": "t", "pid": raw}
        app = _detector(json.dumps(payload)).detect()
        assert app.pid == expected, raw


def test_missing_pid_key_leaves_pid_none():
    app = _detector(json.dumps({"class": "firefox", "title": "t"})).detect()

    assert app.known is True
    assert app.pid is None


# ---------------------------------------------------------------------------
# The command and the default runner
# ---------------------------------------------------------------------------


def test_injected_runner_receives_the_default_argv():
    calls = []
    _detector(json.dumps(REALISTIC_PAYLOAD), calls=calls).detect()

    assert calls == [EXPECTED_ARGV]
    assert list(ACTIVE_WINDOW_COMMAND) == EXPECTED_ARGV


def test_default_runner_invokes_hyprctl_with_the_timeout(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = list(argv)
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0, json.dumps(REALISTIC_PAYLOAD), "")

    monkeypatch.setattr(subprocess, "run", fake_run)

    detector = ForegroundDetector(timeout_s=1.5)
    app = detector.detect()

    assert seen["argv"] == EXPECTED_ARGV
    assert seen["kwargs"]["timeout"] == 1.5
    assert app.known is True
    assert app.window_class == "firefox"


def test_default_runner_reports_a_non_zero_exit(monkeypatch):
    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 7, "", "no active window")

    monkeypatch.setattr(subprocess, "run", fake_run)

    app = ForegroundDetector().detect()

    assert app.known is False
    assert "7" in app.reason


def test_default_timeout_is_two_seconds():
    assert DEFAULT_TIMEOUT_S == 2.0
    assert ForegroundDetector().timeout_s == DEFAULT_TIMEOUT_S


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------


def test_matching_is_case_insensitive_both_ways():
    rules = (
        AppRule(match="FireFox", profile="P1", workload=WORKLOAD_IDLE, description="d1"),
        AppRule(match="steam", profile="P2", workload=WORKLOAD_GAMING, description="d2"),
    )

    assert match_rule(_app(window_class="firefox"), rules).profile == "P1"
    assert match_rule(_app(window_class="FIREFOX"), rules).profile == "P1"
    assert match_rule(_app(window_class="Steam_App_123"), rules).profile == "P2"


def test_matches_on_class_or_initial_class_fallback():
    assert match_rule(_app(window_class="Steam"), DEFAULT_RULES).profile == "Performance"
    assert match_rule(_app(initial_class="lutris"), DEFAULT_RULES).profile == "Performance"
    assert match_rule(_app(window_class="lm-studio"), DEFAULT_RULES).profile == "Efficiency"


def test_initial_class_is_only_a_fallback_when_class_is_absent():
    # The class is present and matches nothing, so the initialClass that
    # would match is deliberately not consulted.
    app = _app(window_class="unknown-app", initial_class="Steam")

    assert match_rule(app, DEFAULT_RULES) is None
    assert profile_for_app(app, DEFAULT_RULES) is None


def test_first_matching_rule_wins_so_order_is_precedence():
    first = AppRule(match="steam", profile="GameProfile", workload=WORKLOAD_GAMING, description="specific")
    second = AppRule(match="team", profile="OtherProfile", workload=WORKLOAD_GAMING, description="overlapping")

    app = _app(window_class="steam_app_123")
    assert match_rule(app, (first, second)).profile == "GameProfile"
    # Reversed order: the same overlapping rule now wins, proving order is
    # the only precedence mechanism.
    assert match_rule(app, (second, first)).profile == "OtherProfile"


def test_overlapping_rules_first_match_in_default_order():
    steam = next(r for r in DEFAULT_RULES if r.match == "steam")
    rules = (
        AppRule(match="team", profile="Early", workload=WORKLOAD_GAMING, description="first"),
        steam,
    )

    assert match_rule(_app(window_class="steam"), rules).profile == "Early"


def test_no_match_returns_none():
    assert match_rule(_app(window_class="kitty"), DEFAULT_RULES) is None
    assert match_rule(_app(title="a window with only a title"), DEFAULT_RULES) is None
    assert match_rule(_app(), DEFAULT_RULES) is None
    assert match_rule(_app(window_class="unknown-app", known=False), DEFAULT_RULES) is None


def test_unknown_app_never_guesses_a_rule_for_default_rules():
    for payload in (
        json.dumps({"class": "kitty", "title": "~"}),
        json.dumps({"title": "untitled"}),
    ):
        app = _detector(payload).detect()
        assert match_rule(app, DEFAULT_RULES) is None
        assert profile_for_app(app, DEFAULT_RULES) is None


def test_profile_for_app_returns_exactly_the_rule_profile():
    rules = (
        AppRule(match="krita", profile="My Custom Profile", workload=WORKLOAD_IDLE, description="d"),
    )

    assert profile_for_app(_app(window_class="krita"), rules) == "My Custom Profile"
    for rule in DEFAULT_RULES:
        assert profile_for_app(_app(window_class=rule.match), DEFAULT_RULES) == rule.profile


def test_profile_for_app_returns_none_for_unknown_app():
    assert profile_for_app(_app(window_class="some-random-app"), DEFAULT_RULES) is None
    assert profile_for_app(_app(), DEFAULT_RULES) is None


def test_empty_match_rule_never_matches_everything():
    rules = (AppRule(match="", profile="P", workload=WORKLOAD_IDLE, description="d"),)

    assert match_rule(_app(window_class="anything"), rules) is None


# ---------------------------------------------------------------------------
# The shipped table and the no-empty-reason rule
# ---------------------------------------------------------------------------


def test_default_rules_are_justified_and_use_valid_workloads():
    assert DEFAULT_RULES, "the starter table must not be empty"
    for rule in DEFAULT_RULES:
        assert isinstance(rule, AppRule)
        assert rule.match
        assert rule.profile
        assert rule.description.strip()
        assert rule.workload in WORKLOADS
        assert rule.workload in (WORKLOAD_INFERENCE, WORKLOAD_GAMING, WORKLOAD_IDLE)


def test_default_rules_cover_both_gaming_and_inference():
    workloads = {rule.workload for rule in DEFAULT_RULES}

    assert WORKLOAD_GAMING in workloads
    assert WORKLOAD_INFERENCE in workloads


def test_default_rules_do_not_duplicate_matches():
    matches = [rule.match.casefold() for rule in DEFAULT_RULES]

    assert len(matches) == len(set(matches))


def test_every_reason_is_non_empty_in_every_branch():
    apps = [
        _detector(json.dumps(REALISTIC_PAYLOAD)).detect(),
        _detector(json.dumps({"title": "only a title"})).detect(),
        _detector(json.dumps({"pid": 1})).detect(),
        _detector(json.dumps({"class": ""})).detect(),
        _detector("{oops").detect(),
        _detector("").detect(),
        _detector("[]").detect(),
        _detector(exc=subprocess.CalledProcessError(1, EXPECTED_ARGV)).detect(),
        _detector(exc=FileNotFoundError("hyprctl")).detect(),
        _detector(exc=PermissionError("denied")).detect(),
        _detector(exc=RuntimeError("boom")).detect(),
        _detector(exc=subprocess.TimeoutExpired(EXPECTED_ARGV, 1.5)).detect(),
        _app(),
    ]

    assert len(apps) >= 10
    for app in apps:
        assert isinstance(app.reason, str)
        assert app.reason.strip(), f"empty reason for {app!r}"


def test_to_dict_round_trips_every_field():
    app = _detector(json.dumps(REALISTIC_PAYLOAD)).detect()
    as_dict = app.to_dict()

    assert set(as_dict) == {"window_class", "initial_class", "title", "pid", "known", "reason"}
    assert as_dict["window_class"] == "firefox"
    assert as_dict["pid"] == 4242
    assert as_dict["known"] is True


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))

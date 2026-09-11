"""tests/test_autorevert.py: the auto-revert safety net (client/autorevert.py).

Covers classification of daemon notifications (including malformed payloads,
which must never raise), the pure revert decision (per-GPU counting inside the
window, the missing safe profile, the cooldown), and the transport-free
watcher's signals and callback.
"""

from __future__ import annotations

import pytest

pytest.importorskip("pytestqt")

from client.autorevert import (
    DEFAULT_COOLDOWN_S,
    DEFAULT_TRIGGER_COUNT,
    DEFAULT_WINDOW_S,
    AutoRevertWatcher,
    InstabilityEvent,
    RevertDecision,
    classify_notification,
    decide_revert,
)
from shared.protocol import (
    NOTIFY_DAEMON_LOG,
    NOTIFY_TELEMETRY,
    NOTIFY_WATCHDOG,
    WATCHDOG_EVENT_DRIVER_RESET,
    WATCHDOG_EVENT_RECOVERED,
    WATCHDOG_EVENT_THERMAL_EMERGENCY,
    make_notification,
)

GPU = "gpu-0"
OTHER_GPU = "gpu-1"
SAFE = "Balanced"


def ev(gpu: str = GPU, at: float = 0.0, kind: str = "watchdog", detail: str = "unstable") -> InstabilityEvent:
    return InstabilityEvent(kind=kind, gpu=gpu, detail=detail, at=at)


def two_events(at: float = 1000.0) -> tuple[InstabilityEvent, InstabilityEvent]:
    return ev(at=at), ev(at=at + 1.0)


# ---------------------------------------------------------------------------
# classify_notification
# ---------------------------------------------------------------------------


def test_classify_real_watchdog_thermal_notification():
    # The exact shape daemon/watchdog.py _trigger_emergency sends.
    params = {
        "gpu": GPU,
        "event": WATCHDOG_EVENT_THERMAL_EMERGENCY,
        "detail": "junction/edge temperature reached the emergency threshold",
    }
    msg = make_notification(NOTIFY_WATCHDOG, params)
    event = classify_notification(msg["method"], msg["params"], now=1000.0)

    assert isinstance(event, InstabilityEvent)
    assert event.kind == "watchdog"
    assert event.gpu == GPU
    assert event.detail == "junction/edge temperature reached the emergency threshold"
    assert event.at == 1000.0


def test_classify_driver_reset_notification():
    # The exact shape daemon/watchdog.py _handle_driver_reset sends.
    params = {
        "gpu": GPU,
        "event": WATCHDOG_EVENT_DRIVER_RESET,
        "detail": f"GPU {GPU} disappeared: [1001] GpuNotFound",
    }
    event = classify_notification(NOTIFY_WATCHDOG, params, now=42.0)

    assert isinstance(event, InstabilityEvent)
    assert event.kind == "driver_reset"
    assert event.gpu == GPU
    assert "disappeared" in event.detail
    assert event.at == 42.0


def test_classify_driver_reset_named_outside_the_watchdog_method():
    # A flattened notification still clearly names a driver reset.
    event = classify_notification(
        NOTIFY_DAEMON_LOG, {"gpu": GPU, "event": WATCHDOG_EVENT_DRIVER_RESET}, now=7.0
    )
    assert isinstance(event, InstabilityEvent)
    assert event.kind == "driver_reset"


def test_classify_tolerates_dashes_and_case_in_the_event_name():
    event = classify_notification(NOTIFY_WATCHDOG, {"gpu": GPU, "event": "Driver-Reset"}, now=1.0)
    assert isinstance(event, InstabilityEvent)
    assert event.kind == "driver_reset"


def test_classify_unrelated_notifications_return_none():
    telemetry = make_notification(NOTIFY_TELEMETRY, {"gpu": GPU, "ts": 1.0})
    assert classify_notification(telemetry["method"], telemetry["params"], now=1.0) is None

    log = make_notification(NOTIFY_DAEMON_LOG, {"level": "info", "message": "eviction guard released"})
    assert classify_notification(log["method"], log["params"], now=1.0) is None

    # A recovery is good news, never a reason to revert.
    recovered = {"gpu": GPU, "event": WATCHDOG_EVENT_RECOVERED, "detail": "temperature held"}
    assert classify_notification(NOTIFY_WATCHDOG, recovered, now=1.0) is None

    # A watchdog notification with no recognised event.
    assert classify_notification(NOTIFY_WATCHDOG, {"gpu": GPU}, now=1.0) is None


def test_classify_missing_keys_does_not_raise():
    assert classify_notification(NOTIFY_WATCHDOG, {}, now=1.0) is None
    assert classify_notification(NOTIFY_WATCHDOG, {"gpu": GPU}, now=1.0) is None

    # An event with no gpu is still an event; the GPU is simply unknown.
    event = classify_notification(
        NOTIFY_WATCHDOG, {"event": WATCHDOG_EVENT_THERMAL_EMERGENCY}, now=1.0
    )
    assert isinstance(event, InstabilityEvent)
    assert event.gpu == ""
    assert event.detail  # a default sentence is supplied, never empty

    # Oddly typed fields must not raise.
    assert classify_notification(NOTIFY_WATCHDOG, {"gpu": None, "event": 5, "detail": ["x"]}, now=1.0) is None
    assert classify_notification(NOTIFY_WATCHDOG, {"gpu": [GPU], "event": WATCHDOG_EVENT_DRIVER_RESET}, now=1.0).gpu == ""


def test_classify_non_dict_payload_does_not_raise():
    for payload in (None, "watchdog", ["watchdog"], 5, 3.14, object(), ()):
        assert classify_notification(NOTIFY_WATCHDOG, payload, now=1.0) is None


# ---------------------------------------------------------------------------
# decide_revert: counting, window, GPU
# ---------------------------------------------------------------------------


def test_a_single_event_does_not_trigger():
    decision = decide_revert(
        [ev(at=1000.0)], now=1001.0, last_revert_at=None, last_known_good=SAFE
    )
    assert decision.should_revert is False
    assert decision.target_profile is None
    assert decision.events_considered == 1
    assert decision.suppressed_by_cooldown is False
    assert "1 instability event" in decision.reason
    assert str(DEFAULT_TRIGGER_COUNT) in decision.reason


def test_exactly_the_trigger_count_inside_the_window_triggers():
    first, second = two_events()
    decision = decide_revert(
        [first, second], now=1001.0, last_revert_at=None, last_known_good=SAFE
    )
    assert decision.should_revert is True
    assert decision.target_profile == SAFE
    assert decision.events_considered == 2
    assert decision.suppressed_by_cooldown is False
    assert SAFE in decision.reason


def test_the_same_count_spread_outside_the_window_does_not_trigger():
    now = 5000.0
    events = [ev(at=now - DEFAULT_WINDOW_S - 10.0), ev(at=now - DEFAULT_WINDOW_S - 500.0)]
    decision = decide_revert(events, now=now, last_revert_at=None, last_known_good=SAFE)
    assert decision.should_revert is False
    assert decision.events_considered == 0
    assert "no instability events" in decision.reason.lower()


def test_one_inside_and_one_outside_the_window_does_not_trigger():
    now = 5000.0
    events = [ev(at=now - 5.0), ev(at=now - DEFAULT_WINDOW_S - 5.0)]
    decision = decide_revert(events, now=now, last_revert_at=None, last_known_good=SAFE)
    assert decision.should_revert is False
    assert decision.events_considered == 1


def test_events_for_a_different_gpu_do_not_count_together():
    events = [ev(gpu=GPU, at=1000.0), ev(gpu=OTHER_GPU, at=1001.0)]
    decision = decide_revert(events, now=1002.0, last_revert_at=None, last_known_good=SAFE)
    assert decision.should_revert is False
    assert decision.events_considered == 1


def test_the_gpu_with_enough_of_its_own_events_is_the_one_that_triggers():
    events = [
        ev(gpu=OTHER_GPU, at=1000.0),
        ev(gpu=GPU, at=1000.5),
        ev(gpu=GPU, at=1001.0),
    ]
    decision = decide_revert(events, now=1002.0, last_revert_at=None, last_known_good=SAFE)
    assert decision.should_revert is True
    assert decision.events_considered == 2
    assert GPU in decision.reason


def test_future_events_do_not_count():
    decision = decide_revert(
        [ev(at=2000.0), ev(at=2001.0)], now=1000.0, last_revert_at=None, last_known_good=SAFE
    )
    assert decision.should_revert is False
    assert decision.events_considered == 0


# ---------------------------------------------------------------------------
# decide_revert: no safe profile
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("missing", [None, "", "   "])
def test_no_last_known_good_means_no_revert_with_an_explanation(missing):
    first, second = two_events()
    decision = decide_revert(
        [first, second], now=1001.0, last_revert_at=None, last_known_good=missing
    )
    assert decision.should_revert is False
    assert decision.target_profile is None
    assert decision.suppressed_by_cooldown is False
    assert "no last known-good profile is recorded" in decision.reason
    assert "nothing safe to fall back to" in decision.reason


# ---------------------------------------------------------------------------
# decide_revert: cooldown
# ---------------------------------------------------------------------------


def test_cooldown_suppresses_a_would_be_revert_and_reports_it():
    first, second = two_events()
    decision = decide_revert(
        [first, second], now=1002.0, last_revert_at=1001.0, last_known_good=SAFE
    )
    assert decision.should_revert is False
    assert decision.suppressed_by_cooldown is True
    assert decision.target_profile is None
    assert "cooldown" in decision.reason.lower()
    # 1 s elapsed of an 1800 s cooldown leaves 1799 s.
    assert "1799" in decision.reason


def test_cooldown_expiring_allows_a_revert_again():
    events = [ev(at=3000.0), ev(at=3001.0)]
    decision = decide_revert(
        events, now=3002.0, last_revert_at=1001.0, last_known_good=SAFE
    )
    assert decision.should_revert is True
    assert decision.suppressed_by_cooldown is False
    assert decision.target_profile == SAFE


def test_cooldown_is_over_exactly_at_the_boundary():
    events = [ev(at=2800.0), ev(at=2801.0)]
    decision = decide_revert(
        events,
        now=2802.0,
        last_revert_at=1002.0,
        last_known_good=SAFE,
        cooldown_s=1800.0,
    )
    assert decision.should_revert is True
    assert decision.suppressed_by_cooldown is False


# ---------------------------------------------------------------------------
# decide_revert: every branch has a reason
# ---------------------------------------------------------------------------


def test_every_branch_returns_a_readable_non_empty_reason():
    now = 2000.0
    events = [ev(at=1990.0), ev(at=1991.0)]
    decisions = [
        # No revert: not enough events.
        decide_revert([ev(at=1990.0)], now=now, last_revert_at=None, last_known_good=SAFE),
        # No revert: no safe profile.
        decide_revert(events, now=now, last_revert_at=None, last_known_good=None),
        # No revert: suppressed by the cooldown.
        decide_revert(events, now=now, last_revert_at=1999.0, last_known_good=SAFE),
        # Revert.
        decide_revert(events, now=now, last_revert_at=None, last_known_good=SAFE),
        # No events at all.
        decide_revert([], now=now, last_revert_at=None, last_known_good=SAFE),
    ]
    for decision in decisions:
        assert isinstance(decision, RevertDecision)
        assert isinstance(decision.reason, str)
        assert decision.reason.strip() == decision.reason  # no stray whitespace
        assert len(decision.reason) > 10  # a sentence, not a bare code
        assert " " in decision.reason


def test_decide_revert_survives_odd_arguments_without_raising():
    # Unusable thresholds and durations fall back to the safe defaults.
    decision = decide_revert(
        [ev(at=1000.0), ev(at=1001.0)],
        now=1001.0,
        last_revert_at="yesterday",
        last_known_good=SAFE,
        trigger_count=0,
        window_s=-5.0,
        cooldown_s=None,
    )
    assert isinstance(decision, RevertDecision)
    assert decision.should_revert is True
    assert decision.reason


def test_decide_revert_ignores_objects_that_are_not_events():
    decision = decide_revert(
        [None, "event", 5, object(), ev(at=1000.0), ev(at=1001.0)],
        now=1001.0,
        last_revert_at=None,
        last_known_good=SAFE,
    )
    assert decision.should_revert is True
    assert decision.events_considered == 2


# ---------------------------------------------------------------------------
# AutoRevertWatcher
# ---------------------------------------------------------------------------


def test_watcher_invokes_the_callback_once_and_emits_the_signals(qtbot):
    applied: list[str] = []
    reverted: list[str] = []
    decisions: list[dict] = []

    watcher = AutoRevertWatcher(
        last_known_good=SAFE,
        trigger_count=2,
        window_s=DEFAULT_WINDOW_S,
        cooldown_s=DEFAULT_COOLDOWN_S,
    )
    watcher.apply_callback(applied.append)
    watcher.reverted.connect(reverted.append)
    watcher.decided.connect(decisions.append)

    first, second = two_events()

    with qtbot.waitSignal(watcher.reverted, timeout=1000) as blocker:
        first_decision = watcher.note_event(first, now=1000.0)
        second_decision = watcher.note_event(second, now=1001.0)

    assert first_decision.should_revert is False
    assert second_decision.should_revert is True
    assert blocker.args == [SAFE]
    assert reverted == [SAFE]
    assert applied == [SAFE]  # exactly once
    # decided fires for every evaluation.
    assert len(decisions) == 2
    assert decisions[0]["should_revert"] is False
    assert decisions[1]["should_revert"] is True
    assert decisions[1]["target_profile"] == SAFE
    assert decisions[1]["reason"]

    # A third event inside the cooldown must not apply again.
    third = ev(at=1002.0)
    third_decision = watcher.note_event(third, now=1002.0)
    assert third_decision.should_revert is False
    assert third_decision.suppressed_by_cooldown is True
    assert applied == [SAFE]
    assert reverted == [SAFE]
    assert len(decisions) == 3


def test_watcher_without_a_callback_does_not_raise():
    watcher = AutoRevertWatcher(last_known_good=SAFE, trigger_count=2)
    first, second = two_events(at=1000.0)
    watcher.note_event(first, now=1000.0)
    decision = watcher.note_event(second, now=1001.0)
    assert decision.should_revert is True


def test_watcher_reset_cooldown_allows_an_immediate_revert_again():
    watcher = AutoRevertWatcher(last_known_good=SAFE, trigger_count=1, cooldown_s=1800.0)
    applied: list[str] = []
    watcher.apply_callback(applied.append)

    first = watcher.note_event(ev(at=100.0), now=100.0)
    assert first.should_revert is True

    suppressed = watcher.note_event(ev(at=101.0), now=101.0)
    assert suppressed.suppressed_by_cooldown is True

    watcher.reset_cooldown()
    again = watcher.note_event(ev(at=102.0), now=102.0)
    assert again.should_revert is True
    assert applied == [SAFE, SAFE]


def test_watcher_ignores_an_unusable_event_and_reports_it(qtbot):
    errors: list[str] = []
    watcher = AutoRevertWatcher(last_known_good=SAFE)
    watcher.error.connect(errors.append)

    decision = watcher.note_event("not an event", now=1.0)
    assert decision.should_revert is False
    assert errors and errors[0]


def test_watcher_reports_a_failing_callback_instead_of_raising(qtbot):
    errors: list[str] = []
    reverted: list[str] = []

    def boom(profile: str) -> None:
        raise RuntimeError("no daemon")

    watcher = AutoRevertWatcher(last_known_good=SAFE, trigger_count=1)
    watcher.apply_callback(boom)
    watcher.error.connect(errors.append)
    watcher.reverted.connect(reverted.append)

    decision = watcher.note_event(ev(at=1.0), now=1.0)
    assert decision.should_revert is True
    assert reverted == [SAFE]
    assert errors and "no daemon" in errors[0]


def test_watcher_apply_callback_rejects_a_non_callable():
    watcher = AutoRevertWatcher(last_known_good=SAFE)
    with pytest.raises(TypeError):
        watcher.apply_callback(42)
    watcher.apply_callback(None)  # clearing is allowed

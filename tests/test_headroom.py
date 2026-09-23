"""Tests for the live VRAM headroom view and its daemon-side source.

`client.headroom` is pure: numbers in, an assessment out. It must agree with
the eviction guard in `shared.safety` (so the view and the enforcement can
never drift), must never invent a value (a missing measurement is None with a
reason, never zero), and must represent the dangerous over-GTT case rather
than clamping it.

The daemon side (`Watchdog.guard_status`, the `eviction_guard` key added to
`daemon_status`) is read-only and purely additive; these tests pin that it
reports the guard's state honestly and leaves the existing keys alone.

The GUI page is driven directly through `set_status`, so these tests touch no
network and no real hardware.
"""

from __future__ import annotations

import pytest

from client.headroom import (
    EVICTION_GUARD_STATUS_KEY,
    MARGIN_WARNING_FRACTION,
    assess_from_status,
    assess_headroom,
    will_fit,
)
from daemon.config import DaemonConfig
from daemon.drivers.mock_driver import MockDriver
from daemon.ipc_server import IpcServer
from daemon.state import DaemonState
from daemon.watchdog import Watchdog
from shared import safety

GIB = 1024 ** 3

#: The live hazard: about 29.45 GiB of VRAM in use against a 15.49 GiB GTT.
FREEZE_VRAM_BYTES = int(29.45 * GIB)
FREEZE_GTT_BYTES = int(15.49 * GIB)
ENGAGE_BYTES = int(FREEZE_GTT_BYTES * safety.EVICT_GUARD_MARGIN_DEFAULT)


# ---------------------------------------------------------------------------
# Pure assessment
# ---------------------------------------------------------------------------


def test_over_margin_freeze_scenario():
    assessment = assess_headroom(
        vram_used_bytes=FREEZE_VRAM_BYTES, gtt_total_bytes=FREEZE_GTT_BYTES
    )

    assert assessment.known is True
    assert assessment.would_hold is True
    assert assessment.free_bytes == FREEZE_GTT_BYTES - FREEZE_VRAM_BYTES
    assert assessment.free_bytes is not None and assessment.free_bytes < 0
    assert assessment.near_margin is True
    assert assessment.used_fraction is not None and assessment.used_fraction > 1.0
    assert assessment.verdict == "over the freeze margin"
    assert assessment.engage_at_bytes == ENGAGE_BYTES
    assert assessment.margin == safety.EVICT_GUARD_MARGIN_DEFAULT
    # reason is always a full, non-empty sentence that names the hold.
    assert assessment.reason
    assert assessment.reason.endswith(".")
    assert "hold" in assessment.reason.lower()
    # to_dict round-trips every field for a JSON-RPC style consumer.
    assert assessment.to_dict()["would_hold"] is True
    assert assessment.to_dict()["free_bytes"] == assessment.free_bytes


def test_healthy_case_well_under_the_margin():
    assessment = assess_headroom(vram_used_bytes=1 * GIB, gtt_total_bytes=FREEZE_GTT_BYTES)

    assert assessment.known is True
    assert assessment.would_hold is False
    assert assessment.near_margin is False
    assert assessment.free_bytes == FREEZE_GTT_BYTES - 1 * GIB
    assert assessment.free_bytes is not None and assessment.free_bytes > 0
    assert assessment.used_fraction is not None and 0.0 < assessment.used_fraction < 0.9
    assert assessment.verdict == "safe headroom"
    assert assessment.reason
    assert "not holding" in assessment.reason


def test_near_margin_band_flags_an_imminent_hold():
    warning_bytes = int(FREEZE_GTT_BYTES * safety.EVICT_GUARD_MARGIN_DEFAULT * MARGIN_WARNING_FRACTION)

    approaching = assess_headroom(
        vram_used_bytes=warning_bytes + 1, gtt_total_bytes=FREEZE_GTT_BYTES
    )
    assert approaching.known is True
    assert approaching.would_hold is False
    assert approaching.near_margin is True
    assert approaching.verdict == "close to the freeze margin"
    assert approaching.reason

    clear = assess_headroom(
        vram_used_bytes=max(1, warning_bytes - FREEZE_GTT_BYTES // 1000),
        gtt_total_bytes=FREEZE_GTT_BYTES,
    )
    assert clear.near_margin is False
    assert clear.reason


def test_agrees_with_evaluate_evict_guard_across_a_sweep():
    gtt_values = [1_000_000, 16_600_000_000, FREEZE_GTT_BYTES, 64 * GIB]
    margins = [0.5, safety.EVICT_GUARD_MARGIN_DEFAULT, safety.EVICT_GUARD_MARGIN_MAX]

    for gtt in gtt_values:
        for margin in margins:
            engage = int(gtt * margin)
            candidates = {
                1,
                max(1, engage - 1),
                max(1, engage),
                max(1, engage + 1),
                max(1, int(gtt * margin * 1.5)),
                gtt,
                gtt + 1,
            }
            for vram in sorted(candidates):
                assessment = assess_headroom(
                    vram_used_bytes=vram, gtt_total_bytes=gtt, margin=margin
                )
                decision = safety.evaluate_evict_guard(
                    vram_used_bytes=vram,
                    gtt_total_bytes=gtt,
                    currently_held=False,
                    margin=margin,
                )
                assert assessment.known is True
                # The core contract: whenever the view says a hold would
                # engage, the guard agrees, and the two match on every value.
                assert assessment.would_hold == decision.hold
                if assessment.would_hold:
                    assert decision.hold is True


def test_missing_zero_negative_and_none_never_mislead():
    cases = [
        (None, FREEZE_GTT_BYTES),
        (FREEZE_VRAM_BYTES, None),
        (None, None),
        (0, FREEZE_GTT_BYTES),
        (FREEZE_VRAM_BYTES, 0),
        (-1, FREEZE_GTT_BYTES),
        (FREEZE_VRAM_BYTES, -4096),
        (0, 0),
    ]
    for vram, gtt in cases:
        assessment = assess_headroom(vram_used_bytes=vram, gtt_total_bytes=gtt)
        assert assessment.known is False
        assert isinstance(assessment.reason, str) and assessment.reason
        assert assessment.used_fraction is None
        assert assessment.free_bytes is None
        assert assessment.engage_at_bytes is None
        assert assessment.would_hold is False
        assert assessment.near_margin is False
        assert assessment.verdict == "unknown"


def test_non_numeric_measurements_never_raise():
    junk = [
        ("lots", FREEZE_GTT_BYTES),
        (FREEZE_VRAM_BYTES, "big"),
        (True, FREEZE_GTT_BYTES),
        (FREEZE_VRAM_BYTES, False),
    ]
    for vram, gtt in junk:
        assessment = assess_headroom(vram_used_bytes=vram, gtt_total_bytes=gtt)
        assert assessment.known is False
        assert assessment.reason
        assert assessment.used_fraction is None


def test_will_fit_covers_fits_does_not_fit_and_unknown():
    assert will_fit(10 * GIB, FREEZE_GTT_BYTES) is True
    assert will_fit(FREEZE_GTT_BYTES, FREEZE_GTT_BYTES) is True
    assert will_fit(FREEZE_VRAM_BYTES, FREEZE_GTT_BYTES) is False
    assert will_fit(16 * GIB, FREEZE_GTT_BYTES) is False

    assert will_fit(None, FREEZE_GTT_BYTES) is None
    assert will_fit(10 * GIB, None) is None
    assert will_fit(None, None) is None
    assert will_fit(0, FREEZE_GTT_BYTES) is None
    assert will_fit(10 * GIB, 0) is None
    assert will_fit(-1, FREEZE_GTT_BYTES) is None
    assert will_fit(10 * GIB, -1) is None


# ---------------------------------------------------------------------------
# assess_from_status against the daemon status shape
# ---------------------------------------------------------------------------


def _guard_status(
    vram: int | None = FREEZE_VRAM_BYTES,
    gtt: int | None = FREEZE_GTT_BYTES,
    *,
    holding=True,
    margin=0.90,
):
    return {
        EVICTION_GUARD_STATUS_KEY: {
            "enabled": True,
            "margin": margin,
            "gpus": {
                "gpu0": {
                    "holding": holding,
                    "vram_used_bytes": vram,
                    "gtt_total_bytes": gtt,
                    "evaluated": True,
                }
            },
        }
    }


def test_assess_from_status_uses_the_real_daemon_keys():
    assessment = assess_from_status(_guard_status())

    assert assessment.known is True
    assert assessment.would_hold is True
    assert assessment.free_bytes is not None and assessment.free_bytes < 0
    assert assessment.near_margin is True
    assert assessment.margin == 0.90
    assert assessment.reason
    assert "hold" in assessment.reason.lower()


def test_assess_from_status_without_the_guard_block():
    for status in ({"driver": "mock"}, {}, {"watchdog": {"armed": True}}, {"gpus": ["gpu0"]}):
        assessment = assess_from_status(status)
        assert assessment.known is False
        assert assessment.reason
        assert "eviction_guard" in assessment.reason
        assert assessment.used_fraction is None


def test_assess_from_status_with_a_guard_block_but_no_measurements():
    status = {EVICTION_GUARD_STATUS_KEY: {"enabled": True, "margin": 0.90, "gpus": {}}}
    assessment = assess_from_status(status)
    assert assessment.known is False
    assert assessment.reason

    unevaluated = _guard_status(vram=None, gtt=None, holding=False)
    assessment = assess_from_status(unevaluated)
    assert assessment.known is False
    assert assessment.reason


def test_assess_from_status_non_dict_never_raises():
    for bad in (None, "nope", 42, [], object()):
        assessment = assess_from_status(bad)  # type: ignore[arg-type]
        assert assessment.known is False
        assert assessment.reason


# ---------------------------------------------------------------------------
# Daemon side: watchdog exposure and the daemon_status addition
# ---------------------------------------------------------------------------


def _noop_notifier():
    async def _notify(method: str, params: dict) -> None:
        return None

    return _notify


def test_watchdog_guard_status_reports_each_gpu(tmp_path):
    driver = MockDriver(num_gpus=1, seed=101)
    gpu = driver.list_gpus()[0].id
    watchdog = Watchdog(
        driver,
        DaemonState(str(tmp_path / "state")),
        _noop_notifier(),
        [gpu],
        guard_config=DaemonConfig(evict_guard=True, evict_guard_margin=0.90),
    )

    block = watchdog.guard_status()
    assert block["enabled"] is True
    assert block["margin"] == 0.90
    # Never run yet: reported honestly, not as a fake measurement.
    # The two vram_* keys were added when the guard moved to the PM-safe
    # fdinfo source: that source is a lower bound (it cannot see a ROCm/KFD
    # client), so the status now says whether the measurement covered the
    # whole device, and in whose words, instead of publishing a bare integer.
    # Never-run still means nulls throughout, which is what this asserts.
    assert block["gpus"][gpu] == {
        "holding": False,
        "vram_used_bytes": None,
        "gtt_total_bytes": None,
        "evaluated": False,
        "vram_coverage_complete": None,
        "vram_reason": None,
        "reason": "the eviction guard has not evaluated this GPU yet",
    }
    assert block["ready"] is False
    assert block["ready_reason"]

    watchdog._guard_state[gpu].held = True
    watchdog._guard_state[gpu].last_vram = FREEZE_VRAM_BYTES
    watchdog._guard_state[gpu].last_gtt = FREEZE_GTT_BYTES
    watchdog._guard_state[gpu].evaluated = True

    entry = watchdog.guard_status()["gpus"][gpu]
    assert entry["holding"] is True
    assert entry["vram_used_bytes"] == FREEZE_VRAM_BYTES
    assert entry["gtt_total_bytes"] == FREEZE_GTT_BYTES
    assert entry["evaluated"] is True


def test_watchdog_guard_status_reports_disabled(tmp_path):
    driver = MockDriver(num_gpus=1, seed=102)
    gpu = driver.list_gpus()[0].id
    watchdog = Watchdog(
        driver,
        DaemonState(str(tmp_path / "state")),
        _noop_notifier(),
        [gpu],
        guard_config=DaemonConfig(evict_guard=False),
    )
    block = watchdog.guard_status()
    assert block["enabled"] is False
    assert block["gpus"][gpu]["evaluated"] is False


@pytest.mark.asyncio
async def test_daemon_status_adds_the_eviction_guard_block(tmp_path):
    driver = MockDriver(num_gpus=1, seed=103)
    gpu = driver.list_gpus()[0].id
    state = DaemonState(str(tmp_path / "state"))
    server = IpcServer(driver, state, str(tmp_path / "tunerd.sock"), mock=True, platform="linux")
    watchdog = Watchdog(
        driver, state, server.notify_all, [gpu], poll_interval_s=5.0, guard_config=DaemonConfig()
    )
    server.watchdog = watchdog

    result = await server._h_daemon_status(None, {})  # type: ignore[arg-type]

    # Every pre-existing key and its meaning is untouched.
    assert result["driver"] == "mock"
    assert result["gpus"] == [gpu]
    assert result["watchdog"]["armed"] is False
    assert set(("uptime_s", "connections", "driver", "gpus", "watchdog", "applied")).issubset(result)

    # The new key is additive and honest about a guard that has not run.
    block = result["eviction_guard"]
    assert block["enabled"] is True
    assert block["margin"] == safety.EVICT_GUARD_MARGIN_DEFAULT
    assert block["gpus"][gpu]["evaluated"] is False
    assert block["gpus"][gpu]["vram_used_bytes"] is None
    assert block["gpus"][gpu]["holding"] is False


@pytest.mark.asyncio
async def test_daemon_status_guard_block_is_honest_without_a_watchdog(tmp_path):
    driver = MockDriver(num_gpus=1, seed=104)
    state = DaemonState(str(tmp_path / "state"))
    server = IpcServer(driver, state, str(tmp_path / "tunerd.sock"), mock=True, platform="linux")

    result = await server._h_daemon_status(None, {})  # type: ignore[arg-type]

    assert result["eviction_guard"]["enabled"] is False
    assert result["eviction_guard"]["gpus"] == {}


# ---------------------------------------------------------------------------
# GUI page
# ---------------------------------------------------------------------------

pytest.importorskip("pytestqt")

from client.ui.widgets.headroom_page import HeadroomPage  # noqa: E402


def _known_daemon_status():
    return _guard_status(holding=True)


def test_headroom_page_renders_a_known_status(qtbot):
    page = HeadroomPage()
    qtbot.addWidget(page)

    page.set_status(_known_daemon_status())

    assert "29.45" in page.row_value("VRAM used")
    assert "15.49" in page.row_value("GTT total")
    assert page.row_value("Free").startswith("-")
    assert "over the GTT total" in page.row_value("Free")
    assert page.row_value("Used fraction") not in ("", "unknown")
    assert page.row_value("Engage threshold") not in ("", "unknown")
    assert page.row_value("Hold active").startswith("yes")
    assert page.row_value("Verdict") == "over the freeze margin"
    assert page.reason_label.text()
    assert "hold" in page.reason_label.text().lower()


def test_headroom_page_renders_unknown_values_and_an_empty_dict(qtbot):
    page = HeadroomPage()
    qtbot.addWidget(page)

    unknown = _guard_status(vram=None, gtt=None, holding=False)
    page.set_status(unknown)
    assert page.row_value("VRAM used") == "unknown"
    assert page.row_value("GTT total") == "unknown"
    assert page.row_value("Free") == "unknown"
    assert page.row_value("Used fraction") == "unknown"
    assert page.row_value("Engage threshold") == "unknown"
    # holding is a real False reading here, so it renders as "no".
    assert page.row_value("Hold active") == "no"
    assert page.reason_label.text()

    # No gpu entry at all: every derived row, including the hold, is unknown.
    page.set_status({EVICTION_GUARD_STATUS_KEY: {"enabled": True, "margin": 0.90, "gpus": {}}})
    assert page.row_value("Hold active") == "unknown"
    assert page.row_value("Verdict") == "unknown"
    assert page.reason_label.text()

    page.set_status({})
    assert page.row_value("VRAM used") == "unknown"
    assert page.row_value("Hold active") == "unknown"
    assert page.row_value("Verdict") == "unknown"
    assert page.reason_label.text()

    for bad in (None, "not a status", []):
        page.set_status(bad)  # type: ignore[arg-type]
        assert page.row_value("Verdict") == "unknown"
        assert page.reason_label.text()


def test_headroom_page_explains_the_hold_is_protective(qtbot):
    page = HeadroomPage()
    qtbot.addWidget(page)
    note = page.note_label.text()
    assert "intentional" in note
    assert "not an error" in note

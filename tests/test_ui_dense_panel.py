"""tests/test_ui_dense_panel.py: the dense panel, driven offscreen through the
real `MainWindow`, the app's own stylesheet loader, and the app's own
navigation API.

This is the acceptance artefact for the redesign
(docs/UI-REDESIGN-SPEC-2026-09-09.md). It does three things, and the third is
the one that matters:

  * renders every page and writes a PNG of it to build/screenshots-dense/, so
    a reviewer can look at the result rather than at a file listing;
  * asserts the structure in code, because a prettier screenshot proves
    nothing about behaviour: five pages, the nav API selecting them, the
    tokens actually reaching the stylesheet, and the four verification states
    (fresh, stale, failed, disconnected) each rendering their own words;
  * pins the hard constraint that shapes the whole design: no UI timer may
    read a device attribute, because reading the card wakes it and the
    product's claim is that it leaves the card able to sleep.

The states that matter most are the ugly ones. A connected screenshot with
real numbers is the easy case; a sleeping card and a dead daemon are the
normal cases, and both are captured here.
"""

from __future__ import annotations

import ast
import contextlib
import datetime
import os
import pathlib

import pytest

pytest.importorskip("pytestqt")

from PySide6.QtCore import QObject, QPoint, Signal
from PySide6.QtWidgets import QApplication, QLabel

from client.app import load_stylesheet
from client.ipc_client import IpcBridge
from client.ui import tokens
from client.ui.primitives import (
    HeroValue,
    VerifiedValue,
    Verification,
    VerificationState,
    stamp_hhmm,
)
from client.ui.widgets import telemetry_hud as hud_module
from client.ui import primitives as primitives_module
from client.ui.main_window import MainWindow, NAV_PAGES
from client.ui.widgets.oc_sliders import OcSliders, _CONTROLS
from shared.protocol import (
    ClockSample,
    FanState,
    GpuState,
    Limits,
    Range,
    RuntimePmState,
    TempLimits,
    TempSample,
    TelemetrySample,
    verification_stamp,
)

SCREENSHOT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "build", "screenshots-dense"
)

#: The four states the acknowledgement must render, the word each one owns,
#: and the sentence it renders. `stale` is the one state whose display is a
#: phrase rather than the bare word (spec sec 4.2/4.3: the row reads
#: "last verified 14 min ago" with a dashed underline), so the sentence is
#: asserted against the spec's own wording.
FOUR_STATES = {
    VerificationState.FRESH: ("verified", "verified "),
    VerificationState.STALE: ("stale", "last verified "),
    VerificationState.FAILED: ("failed", "failed:"),
    VerificationState.DISCONNECTED: ("disconnected", "disconnected"),
}


def _window(qtbot, *, socket_path: str = "/nonexistent/tunerd.sock") -> MainWindow:
    """One real MainWindow, styled by the app's own loader and laid out."""
    bridge = IpcBridge(socket_path)
    window = MainWindow(bridge, mock=True)
    qtbot.addWidget(window)
    window.resize(1400, 860)
    window.show()
    qtbot.waitExposed(window)
    QApplication.processEvents()
    return window


def _shot(window: MainWindow, name: str) -> str:
    """Select nothing, just grab the window as it stands and save it."""
    os.makedirs(SCREENSHOT_DIR, exist_ok=True)
    path = os.path.join(SCREENSHOT_DIR, name)
    assert window.grab().save(path), f"could not write {path}"
    assert os.path.getsize(path) > 0
    return path


@contextlib.contextmanager
def application_stylesheet(app: QApplication | None = None):
    """Install the application's own rendered stylesheet, then restore the one
    that was in force before.

    This is the harness every capture in this module is taken with, and both
    halves are load-bearing. Installing it is what makes a PNG evidence at all:
    the first round of hard-state captures built a real `MainWindow` against an
    unstyled `QApplication`, so the 34 px hero treatment the density contract
    is about simply was not in the images, and the fan's state heroes rendered
    as small unlabeled numbers. Restoring it matters because every GUI module
    in this suite shares one `QApplication`: a sheet left behind would render
    another module's widgets to this module's intent.

    `app.setStyleSheet` re-polishes the live widgets, so this reaches the
    widgets and not only the application object.
    """
    app = app or QApplication.instance() or QApplication([])
    assert app is not None, "a QApplication is required to render a styled capture"
    previous = app.styleSheet()
    app.setStyleSheet(load_stylesheet())
    try:
        yield app
    finally:
        app.setStyleSheet(previous)


@pytest.fixture(autouse=True)
def styled_application():
    """Render every window this module builds through the app's own stylesheet.

    Module-wide rather than per-test because `_window()` and the capture
    harness both construct a real `MainWindow`: a capture of an unstyled window
    is not evidence of the styled design, which is exactly how the first round
    of PNGs turned out invalid.
    """
    with application_stylesheet() as app:
        yield app


def _telemetry(gpu: str, *, awake: bool = True, ts: float = 1000.0) -> TelemetrySample:
    if not awake:
        return TelemetrySample(
            gpu=gpu, ts=ts, awake=False,
            temp_c=TempSample(junction=None, edge=None, memory=None),
            power_w=None, fan_rpm=None, fan_pwm_pct=None,
            clock_mhz=ClockSample(gfx=None, mem=None),
            busy_pct=None, vram_used_mb=None, voltage_mv=None,
        )
    return TelemetrySample(
        gpu=gpu, ts=ts, awake=True,
        temp_c=TempSample(junction=61.0, edge=48.0, memory=54.0),
        power_w=186.0, fan_rpm=1240.0, fan_pwm_pct=38.0,
        clock_mhz=ClockSample(gfx=2410.0, mem=1218.0),
        busy_pct=72.0, vram_used_mb=8192.0, voltage_mv=812.0,
    )


def _state(
    gpu: str,
    *,
    verified_at: str | None = None,
    runtime_pm: str = "active",
    fan: FanState | None = None,
    power_cap_w: float | None = 210.0,
    voltage_offset_mv: int | None = -50,
) -> GpuState:
    return GpuState(
        gpu=gpu,
        power_cap_w=power_cap_w,
        voltage_offset_mv=voltage_offset_mv,
        clock_offset_mhz=None,
        fan=fan or FanState(mode="curve", pwm_pct=None, curve=[[30.0, 25.0], [50.0, 35.0], [65.0, 50.0], [80.0, 70.0], [90.0, 85.0]]),
        profile=None,
        runtime_pm=RuntimePmState(status=runtime_pm, control="auto"),
        stock=False,
        ts=1000.0,
        verified_at=verified_at,
    )


def _minutes_ago(minutes: float) -> str:
    moment = datetime.datetime.now() - datetime.timedelta(minutes=minutes)
    return moment.isoformat(timespec="seconds")


def _control_spec(key: str):
    """The `_ControlSpec` for one slider row, as `OcSliders._on_apply` takes."""
    return next(spec for spec in _CONTROLS if spec.key == key)


def _limits(gpu: str) -> Limits:
    return Limits(
        gpu=gpu,
        power_cap_w=Range(min=100.0, max=300.0, default=250.0),
        voltage_offset_mv=Range(min=-200.0, max=0.0),
        clock_offset_mhz=Range(min=-200.0, max=200.0),
        fan_pwm_pct=Range(min=0.0, max=100.0),
        temp_c=TempLimits(max_safe=90.0, emergency=95.0),
    )


class _DisagreeingBridge:
    """A bridge whose device read-back disagrees with the request.

    Every `set_*` answers with 250 W whatever was asked for. The real mock
    daemon honours the requests it accepts, so its read-back can never
    disagree with the request and the receipt's binding could not be probed
    through it; this stands in for the hardware that reports something other
    than what was asked, which is the case the receipt exists to make visible.
    """

    def __init__(self, limits: Limits, readback: GpuState):
        self.limits = limits
        self.readback = readback
        self.calls: list[tuple[str, dict]] = []

    def call(self, method, params, on_result, on_error) -> None:
        self.calls.append((method, dict(params)))
        if method == "get_limits":
            on_result(self.limits.to_dict())
        else:
            on_result(self.readback.to_dict())


class _ProfileBarBridge(QObject):
    """A bridge that answers the two profile calls the compact bar makes and
    records them, plus the signals `MainWindow` wires, so the bar's own wiring
    is asserted without a daemon standing behind it."""

    connected = Signal(object)
    disconnected = Signal(str)
    telemetry = Signal(object)
    state = Signal(object)
    watchdog = Signal(object)
    log = Signal(object)

    def __init__(self, readback: GpuState):
        super().__init__()
        self.endpoint = "/nonexistent/tunerd.sock"
        self.readback = readback
        self.calls: list[tuple[str, dict]] = []

    def call(self, method, params, on_result, on_error) -> None:
        self.calls.append((method, dict(params)))
        if method == "list_profiles":
            on_result([{"name": "Balanced", "source": "builtin", "description": ""}])
        elif method == "apply_profile":
            on_result(self.readback.to_dict())

    def subscribe(self, *_args, **_kwargs) -> None:
        return None

    def start(self) -> None:
        return None

    def close(self) -> None:
        return None


# ---------------------------------------------------------------------------
# The tokens reach the application's own stylesheet.
# ---------------------------------------------------------------------------


def test_tokens_render_into_the_application_stylesheet():
    """`styles.qss` is a template and `load_stylesheet()` renders it, with the
    app's own palette (the owner's ruling) and its density values."""
    stylesheet = load_stylesheet()
    assert stylesheet, "the stylesheet must render, not come back empty"
    # The palette is unchanged: the owner kept the app's own values.
    assert tokens.BG_BASE in stylesheet
    assert tokens.BG_PANEL in stylesheet
    assert tokens.ACCENT in stylesheet
    assert tokens.ACCENT == "#ff6a00"
    assert tokens.BG_BASE == "#0f1115"
    # No placeholder survived: a typo would otherwise silently drop a rule.
    assert "{{" not in stylesheet and "}}" not in stylesheet
    # The state colours the acknowledgement needs are in the same stylesheet.
    assert tokens.OK in stylesheet
    assert tokens.ERR in stylesheet
    # Density: the hero number is 34 px, up from 24.
    assert f"font-size: {tokens.NUM_HERO_PX}px" in stylesheet
    assert tokens.NUM_HERO_PX == 34
    # An error must not be the same colour as the primary action.
    assert tokens.ERR != tokens.ACCENT


def test_missing_stylesheet_still_renders_nothing_and_never_raises(tmp_path):
    assert load_stylesheet(str(tmp_path / "absent.qss")) == ""


def test_the_capture_harness_installs_the_rendered_stylesheet_and_restores_it(qtbot):
    """The property the PNG evidence depends on, asserted instead of assumed.

    `test_screenshots_of_every_page_and_every_hard_state` writes the captures
    this redesign is accepted from. It builds a real `MainWindow`, so the
    application's own stylesheet has to be in force while it runs: without it
    the hero numbers render at the default size and every claim the captures
    are read for (the 34 px hero treatment, the state colours) is absent from
    the pixels. Both halves are checked here: the rendered sheet is installed
    while the harness is open and it reaches the widgets, and the sheet that
    was there before is put back so the next module does not inherit it.
    """
    app = QApplication.instance()
    assert app is not None
    # Whatever is in force now is what the harness must put back.
    before = app.styleSheet()
    # Drop to the unstyled default first, so the install below has something to
    # change and neither half of this test can pass by accident.
    app.setStyleSheet("")

    hero = HeroValue("%")
    qtbot.addWidget(hero)
    hero.show()
    QApplication.processEvents()
    # Unstyled, the hero number is the default widget font, not the token.
    assert hero.value_label.font().pixelSize() != tokens.NUM_HERO_PX

    with application_stylesheet(app):
        assert app.styleSheet() == load_stylesheet()
        assert app.styleSheet().strip(), "the harness must install a real sheet"
        # Reaching the widgets, not just the application object: the hero
        # number renders at the size the stylesheet carries (spec sec 2).
        QApplication.processEvents()
        assert hero.value_label.font().pixelSize() == tokens.NUM_HERO_PX

    assert app.styleSheet() == ""
    QApplication.processEvents()
    assert hero.value_label.font().pixelSize() != tokens.NUM_HERO_PX
    hero.hide()
    # Hand the module's stylesheet back: the fixture owns it from here.
    app.setStyleSheet(before)


# ---------------------------------------------------------------------------
# Five pages, selected through the app's own navigation API.
# ---------------------------------------------------------------------------


def test_the_nav_is_five_pages_and_each_one_selects_through_it(qtbot):
    window = _window(qtbot)
    try:
        assert NAV_PAGES == ["Dashboard", "Tuning", "Fan", "Workload", "Daemon"]
        assert window.nav.count() == 5
        assert window.stack.count() == 5
        assert window.page_names() == NAV_PAGES
        for name in NAV_PAGES:
            page = window.select_page(name)
            assert page is window.stack.currentWidget()
            assert page is not None
    finally:
        window._bridge.close()


def test_the_absorbed_widgets_are_still_live_on_their_new_pages(qtbot):
    """Nine pages became five by hosting the same widgets, not by deleting
    them: anything that reached them before still reaches them."""
    window = _window(qtbot)
    try:
        assert window.telemetry_hud is window.select_page("Dashboard")
        tuning = window.select_page("Tuning")
        assert window.oc_sliders.parent() is not None
        assert window.profiles_page in tuning.findChildren(type(window.profiles_page))
        fan = window.select_page("Fan")
        assert fan is window.fan_page
        workload = window.select_page("Workload")
        for widget in (window.models_page, window.headroom_page, window.binner_page):
            assert widget in workload.findChildren(type(widget))
        daemon = window.select_page("Daemon")
        for widget in (window.daemon_page, window.pm_page):
            assert widget in daemon.findChildren(type(widget))
    finally:
        window._bridge.close()


# ---------------------------------------------------------------------------
# The four states, resolved in one place.
# ---------------------------------------------------------------------------


def test_the_four_states_each_carry_their_own_word():
    """Fresh, stale, failed and disconnected, and nothing else pretending to
    be one of them: a value the daemon has not confirmed is never current."""
    fresh = Verification.from_stamp(verification_stamp(datetime.datetime.now().timestamp()))
    stale = Verification.from_stamp(
        (datetime.datetime.now() - datetime.timedelta(minutes=14)).isoformat(timespec="seconds")
    )
    failed = Verification.failed("write to power1_cap returned EACCES (permission denied)")
    disconnected = Verification.disconnected()

    for verification, expected in (
        (fresh, VerificationState.FRESH),
        (stale, VerificationState.STALE),
        (failed, VerificationState.FAILED),
        (disconnected, VerificationState.DISCONNECTED),
    ):
        word, sentence = FOUR_STATES[expected]
        assert verification.state is expected
        assert verification.word == word
        assert sentence in verification.text

    # Fresh names the moment; stale names the age in words, not a clock time.
    assert "verified " in fresh.text
    assert "14 min ago" in stale.text
    assert stale.is_verified is False
    assert fresh.is_verified is True
    # The failed state keeps the raw reason, unwrapped.
    assert "EACCES" in failed.text
    # A value with no stamp is unverified rather than current.
    assert Verification.from_stamp(None).state is VerificationState.UNVERIFIED


def test_a_stamp_that_cannot_be_shown_current_never_resolves_fresh():
    """Freshness is the one state that may not be awarded on a guess, so two
    stamps that carry no evidence of age resolve unverified:

      * one that will not parse at all (the raw string is named, no age is
        invented, but nothing supports calling it current);
      * one dated ahead of this process's clock, which an NTP step back, a DST
        fall-back or a fast daemon clock produces. Clamping that to age zero
        rendered the least-evidenced case in the most favourable state.
    """
    unreadable = Verification.from_stamp("not-a-timestamp")
    assert unreadable.state is VerificationState.UNVERIFIED
    assert unreadable.is_verified is False
    assert "not-a-timestamp" in unreadable.text  # named verbatim, not hidden
    assert "min ago" not in unreadable.text  # and no age invented for it
    assert "just now" not in unreadable.text

    future_stamp = (
        datetime.datetime.now() + datetime.timedelta(hours=2)
    ).isoformat(timespec="seconds")
    future = Verification.from_stamp(future_stamp)
    assert future.state is VerificationState.UNVERIFIED
    assert future.is_verified is False
    assert "2 h in the future" in future.text  # the gap is named, not clamped away
    assert future.age_s is not None and future.age_s < 0.0  # not a zero age

    # A few seconds ahead is still just now: the daemon and the view share a
    # clock, so sub-second rounding must not turn a fresh read-back into an
    # alarm. Only a stamp this process cannot compare with its own is refused.
    nearly_now = (
        datetime.datetime.now() + datetime.timedelta(seconds=5)
    ).isoformat(timespec="seconds")
    assert Verification.from_stamp(nearly_now).state is VerificationState.FRESH

    # Neither case is upgraded by being asleep either: asleep is its own
    # state, not a licence to claim freshness.
    assert Verification.from_stamp(future_stamp, asleep=True).state is VerificationState.ASLEEP
    assert Verification.from_stamp("not-a-timestamp", asleep=True).state is VerificationState.ASLEEP


def test_every_stamp_is_rendered_on_the_same_clock():
    """One moment, written the two ways this app writes moments (the daemon's
    naive local stamp, and a profile's UTC-aware `created`), renders as one
    time. Rendering the aware form verbatim put the same instant on two clocks
    on the one page that shows both."""
    moment = datetime.datetime.now().replace(microsecond=0)
    daemon_style = moment.isoformat(timespec="seconds")
    profile_style = moment.astimezone(datetime.timezone.utc).isoformat()
    assert stamp_hhmm(daemon_style) == stamp_hhmm(profile_style)
    assert stamp_hhmm(daemon_style) == moment.strftime("%H:%M")


def test_asleep_is_its_own_state_and_never_reads_as_a_failure():
    """The card being asleep is the product working, so it must not look like
    an error, and staleness never applies to it (spec sec 9.3)."""
    old = (datetime.datetime.now() - datetime.timedelta(hours=2)).isoformat(timespec="seconds")
    asleep = Verification.from_stamp(old, asleep=True)
    assert asleep.state is VerificationState.ASLEEP
    assert "card asleep" in asleep.text
    assert "2 h ago" in asleep.text
    assert asleep.state is not VerificationState.FAILED
    assert asleep.state is not VerificationState.STALE


# ---------------------------------------------------------------------------
# The same four states, as the pages actually render them.
# ---------------------------------------------------------------------------


def test_dashboard_renders_fresh_stale_asleep_and_disconnected(qtbot):
    window = _window(qtbot)
    try:
        hud = window.telemetry_hud
        hud.set_gpu("gpu-0")
        hud.set_connected(True)

        # Fresh: a stamp from just now.
        hud.on_state(_state("gpu-0", verified_at=verification_stamp(datetime.datetime.now().timestamp())))
        assert hud.readback_state() == "fresh"
        assert "verified" in hud.readback_text()

        # Stale: the same read-back, 20 minutes later.
        hud.on_state(_state("gpu-0", verified_at=_minutes_ago(20)))
        assert hud.readback_state() == "stale"
        assert "20 min ago" in hud.readback_text()

        # Asleep: the card is suspended, which is not an error.
        hud.on_state(_state("gpu-0", verified_at=_minutes_ago(6), runtime_pm="suspended"))
        assert hud.readback_state() == "asleep"
        assert "card asleep" in hud.readback_text()

        # Disconnected: nothing can have been read back.
        hud.set_disconnected("socket closed")
        assert hud.readback_state() == "disconnected"
        assert "disconnected" in hud.readback_text()

        # A read-back with no stamp is unverified, never current.
        hud.set_connected(True)
        hud.on_state(_state("gpu-0", verified_at=None))
        assert hud.readback_state() == "unverified"
    finally:
        window._bridge.close()


def test_dashboard_shows_a_dash_rather_than_a_guess_for_the_asleep_share(qtbot):
    """The suspended share is the product's headline claim, and the Dashboard
    cannot measure it. It renders what the Sleep card measured, or a dash, and
    because that number is this client's own reading rather than the daemon's
    it says who measured it and how long ago."""
    window = _window(qtbot)
    try:
        hud = window.telemetry_hud
        assert hud.asleep_share_text() == "not measured yet"
        hud.set_asleep_share(0.69)
        assert "69 %" in hud.asleep_share_text()
        # A value with no moment says so: it cannot pass as current.
        assert "time not reported" in hud.asleep_share_text()
        hud.set_asleep_share(0.69, measured_at=_minutes_ago(3))
        assert "69 %" in hud.asleep_share_text()
        assert "3 min ago" in hud.asleep_share_text()
        hud.set_asleep_share(None)
        assert hud.asleep_share_text() == "not measured yet"
    finally:
        window._bridge.close()


def test_the_runtime_pm_card_does_not_attribute_a_client_measurement_to_the_daemon(qtbot):
    """The card's note says which values came from where, and the asleep share
    row names its own measurer with the age.

    Half of the note used to be false: the card said "reported by the daemon;
    this view reads nothing itself" while the asleep share in the same card is
    measured by this client (on the Sleep card's Refresh) and forwarded with no
    moment at all, so a client measurement could sit under a daemon-provenance
    note with no age.
    """
    window = _window(qtbot)
    try:
        hud = window.telemetry_hud
        note = hud.pm_note_text()
        assert "asleep share" in note, note
        assert "client" in note, note
        assert not note.startswith("reported by the daemon; this view reads nothing")

        hud.set_asleep_share(0.69, measured_at=verification_stamp(datetime.datetime.now().timestamp()))
        text = hud.asleep_share_text()
        assert "69 %" in text
        assert "this client" in text, text  # provenance, not the daemon's
        assert "just now" in text

        # The age comes from the stamp carried with the value, recomputed from
        # this process's own clock, so it ages on screen instead of standing
        # as current: the render loop re-renders the same sentence.
        hud._render_once()
        assert "this client" in hud.asleep_share_text()
    finally:
        window._bridge.close()


def test_tuning_rows_render_fresh_stale_and_disconnected(qtbot):
    window = _window(qtbot)
    try:
        sliders = window.oc_sliders
        row = sliders.rows["power_cap_w"]

        row.set_verification(
            Verification.from_stamp(verification_stamp(datetime.datetime.now().timestamp()))
        )
        assert row.verify_label.property("state") == "fresh"
        assert "verified" in row.verify_label.text()

        row.set_verification(Verification.from_stamp(_minutes_ago(30)))
        assert row.verify_label.property("state") == "stale"
        assert "30 min ago" in row.verify_label.text()

        sliders.set_disconnected("socket closed")
        assert row.verify_label.property("state") == "disconnected"
        assert row.ack_label.text() == ""
    finally:
        window._bridge.close()


def test_the_acknowledgement_names_the_read_back_and_its_time(qtbot):
    """The receipt says what the device reported, not what was asked for, and
    it names when it was verified (spec sec 4.3)."""
    window = _window(qtbot)
    try:
        row = window.oc_sliders.rows["power_cap_w"]
        stamp = verification_stamp(datetime.datetime.now().timestamp())
        row.set_readback(250.0)
        row.set_verification(Verification.from_stamp(stamp))
        line = row.acknowledgement_for()
        assert line.startswith("Saved. Read back: power cap = 250 W")
        assert line.rstrip(".").endswith(f"at {stamp[11:16]}")

        # A failure keeps the raw reason, never "something went wrong".
        row.set_verification(Verification.failed("write returned EACCES (permission denied)"))
        failed = row.acknowledgement_for()
        assert failed == "Apply failed: write returned EACCES (permission denied)"

        # No stamp: the line says so rather than inventing a time.
        row.set_verification(Verification.unverified())
        assert "read-back time not reported" in row.acknowledgement_for()
    finally:
        window._bridge.close()


def test_the_receipt_is_bound_to_the_rows_own_read_back(qtbot):
    """The property the commit is named for, driven through the real apply
    path rather than asserted on the widget's API surface.

    The device reports 250 W and the request asks for 210 W, so a receipt
    composed from the read-back and a receipt composed from the request are
    distinguishable. The binding is inverted easily and invisibly (compose the
    line from the value the user asked for, or from a parameter a caller
    supplies), and before this test that inversion passed the whole suite.
    """
    gpu = "gpu-0"
    stamp = verification_stamp(datetime.datetime.now().timestamp())
    readback = _state(gpu, power_cap_w=250.0, verified_at=stamp)
    bridge = _DisagreeingBridge(_limits(gpu), readback)
    sliders = OcSliders(bridge)
    qtbot.addWidget(sliders)
    sliders.confirm_fn = lambda _message: True
    sliders.set_gpu(gpu)

    row = sliders.rows["power_cap_w"]
    # Configured from the daemon's read-back, not from a default.
    assert row.last_applied_value == 250.0
    assert row.readback_label.text() == "read-back: 250 W"

    row.slider.setValue(210)  # what the user asks for
    sliders._on_apply(_control_spec("power_cap_w"), wake=False)

    assert bridge.calls[-1][0] == "set_power_cap"
    assert bridge.calls[-1][1]["watts"] == 210.0  # the request really was 210 W
    line = row.ack_label.text()
    assert "250 W" in line, line  # the receipt names the read-back
    assert "210" not in line, line  # and never the requested value
    assert line.rstrip(".").endswith(f"at {stamp[11:16]}")
    # The sentence and the row above it agree, which is the point of it.
    assert row.readback_label.text() == "read-back: 250 W"


def test_the_verified_value_receipt_cannot_disagree_with_its_own_row(qtbot):
    """`VerifiedValue` composes its receipt from the value it is showing, so
    there is no argument through which a caller can put a number on screen
    that the read-back did not produce."""
    value = VerifiedValue("power cap", "W")
    qtbot.addWidget(value)
    value.set_value(250.0)
    stamp = verification_stamp(datetime.datetime.now().timestamp())
    line = value.acknowledge("power cap", Verification.from_stamp(stamp))
    assert value.text() in line  # the row's own rendered value
    assert "250 W" in line
    assert line.rstrip(".").endswith(f"at {stamp[11:16]}")

    # With nothing read back the placeholder is named, never a number.
    value.set_value(None)
    assert tokens.UNKNOWN_TEXT in value.acknowledge("power cap", Verification.unverified())


def test_fan_page_shows_its_state_first_and_carries_its_states(qtbot):
    """The fan page opens with the measured state, and its own read-back
    carries the same verification treatment as a slider (spec sec 6)."""
    window = _window(qtbot)
    try:
        fan = window.fan_page
        fan.set_gpu("gpu-0")
        fan.update_telemetry(_telemetry("gpu-0", ts=datetime.datetime.now().timestamp()))
        assert fan.pwm_hero.text() == "38"
        assert fan.rpm_hero.text() == "1240"
        assert fan.junction_hero.text() == "61"
        assert "verified" in fan.pwm_hero.verification_label.text()

        # A held-back reading shows its real age, not a fresh one.
        held = _telemetry("gpu-0", ts=datetime.datetime.now().timestamp())
        held.stale_s = 600.0
        fan.update_telemetry(held)
        assert "10 min ago" in fan.pwm_hero.verification_label.text()

        # Asleep: no numbers, and no alarm.
        fan.update_telemetry(_telemetry("gpu-0", awake=False, ts=datetime.datetime.now().timestamp()))
        assert fan.pwm_hero.text() == "--"
        assert "card asleep" in fan.pwm_hero.verification_label.text()

        # Failed: the raw reason, unwrapped.
        fan._on_apply_error("write to pwm1 returned EACCES (permission denied)")
        assert fan.acknowledgement_text() == "Apply failed: write to pwm1 returned EACCES (permission denied)"

        # Disconnected.
        fan.set_disconnected("socket closed")
        assert fan.verification_text().startswith("disconnected")
        assert fan.verify_label.property("state") == "disconnected"
    finally:
        window._bridge.close()


def test_the_fan_state_heroes_name_what_each_number_measures(qtbot):
    """`61 °C`, `38 %`, `1240` on their own say what the number is, not what it
    measures: three unlabeled hero numbers are three ambiguous numbers.

    The page's whole reason for existing is the measured state of the fan, so
    each hero carries the word for the thing it measures (spec sec 6): the fan
    output in PWM, the fan speed in RPM, and the junction temperature (not the
    edge or memory sensor, which this card also reports).
    """
    window = _window(qtbot)
    try:
        fan = window.select_page("Fan")
        fan.set_gpu("gpu-0")
        fan.update_telemetry(_telemetry("gpu-0", ts=datetime.datetime.now().timestamp()))
        QApplication.processEvents()

        pwm_caption = fan.pwm_hero.caption_text().lower()
        rpm_caption = fan.rpm_hero.caption_text().lower()
        junction_caption = fan.junction_hero.caption_text().lower()
        assert "fan output" in pwm_caption, pwm_caption
        assert "pwm" in pwm_caption, pwm_caption
        assert "rpm" in rpm_caption, rpm_caption
        assert "junction" in junction_caption, junction_caption
        # A caption nobody can see is not a caption: this is the visible page.
        for hero in (fan.pwm_hero, fan.rpm_hero, fan.junction_hero):
            assert hero.caption.isVisible(), hero.caption_text()
    finally:
        window._bridge.close()


def test_the_tuning_page_is_a_compact_bar_plus_all_three_tunables(qtbot):
    """At 1400x860 the page is a compact profile bar and the three tunables,
    and nothing has to be scrolled to reach them (spec sec 7).

    The first version of this page put the whole legacy profile manager (the
    table plus the auto-switch rules) in a 300 px card above the sliders, which
    pushed the third tunable below an 860 px viewport: the page's own headline
    content was off screen on the window it was designed for. The manager is a
    collapsed disclosure behind the bar's own button now: reachable, unchanged,
    and no longer the first thing the page spends itself on.
    """
    window = _window(qtbot)
    try:
        tuning = window.select_page("Tuning")
        QApplication.processEvents()

        bar = tuning.profile_bar
        assert bar.height() > 100, "a save/load bar squeezed to nothing is not a bar"
        assert bar.height() <= 200, f"the bar is not compact: {bar.height()} px"

        # The manager is collapsed by default, one click away, and still live.
        assert not window.profiles_page.isVisible()
        assert not tuning.profiles_toggle.isChecked()
        tuning.profiles_toggle.setChecked(True)
        qtbot.waitUntil(lambda: window.profiles_page.isVisible(), timeout=2000)
        assert window.profiles_page.table.isVisible()
        assert window.profiles_page.rules_table.isVisible()
        tuning.profiles_toggle.setChecked(False)
        qtbot.waitUntil(lambda: not window.profiles_page.isVisible(), timeout=2000)

        # Everything the page is for is inside the first viewport: no scrolling
        # is needed to reach the third tunable.
        viewport = tuning.scroll_area.viewport()
        qtbot.waitUntil(lambda: tuning.scroll_area.verticalScrollBar().maximum() == 0, timeout=2000)
        assert tuning.scroll_area.verticalScrollBar().maximum() == 0, (
            "the page scrolls at 1400x860: "
            f"needs {tuning.content.sizeHint().height()} px in {viewport.height()} px"
        )
        for key in ("power_cap_w", "voltage_offset_mv", "clock_offset_mhz"):
            row = window.oc_sliders.rows[key]
            top = row.mapTo(viewport, QPoint(0, 0)).y()
            assert top >= 0, (key, top)
            assert top + row.height() <= viewport.height(), (
                key,
                top + row.height(),
                viewport.height(),
            )
    finally:
        window._bridge.close()


def test_the_compact_profile_bar_loads_through_the_managers_own_apply_path(qtbot):
    """The bar is a profile load control, not a decoration: its Load button
    makes the same `apply_profile` call the manager's own Apply button makes,
    for the profile named in the bar."""
    bridge = _ProfileBarBridge(_state("pending", power_cap_w=250.0, verified_at=_minutes_ago(1)))
    window = MainWindow(bridge, mock=True)
    qtbot.addWidget(window)
    window.resize(1400, 860)
    window.show()
    QApplication.processEvents()

    tuning = window.select_page("Tuning")
    window.profiles_page.refresh()
    QApplication.processEvents()
    assert tuning.profile_combo.currentText() == "Balanced"

    tuning.load_button.click()
    QApplication.processEvents()
    applied = [params for method, params in bridge.calls if method == "apply_profile"]
    assert applied, bridge.calls
    assert applied[-1]["profile"]["name"] == "Balanced"


def test_the_dashboard_reflows_with_the_width_instead_of_clipping(qtbot):
    """The metric cards reflow with the width (spec sec 5: "the grid reflows,
    cards never shrink their type"), and every part of the page keeps its
    minimum inside the viewport it has, so nothing is pushed off the edge.

    The header and the trace header do not rearrange: they wrap. A wrapping
    label's minimum width is its longest word, which is what lets a narrow
    window keep a complete status pill instead of half of one.
    """
    hud = hud_module.TelemetryHud()
    qtbot.addWidget(hud)
    hud.show()
    qtbot.waitExposed(hud)

    for width, columns in ((1400, 3), (1200, 3), (1024, 2), (900, 2), (700, 1)):
        hud.resize(width, 820)
        QApplication.processEvents()
        assert hud.width() == width
        assert hud._card_columns == columns, f"at {width}px"

        # Every part's minimum fits the width it has been given.
        viewport = hud.scroll_area.viewport().width()
        assert hud.content.minimumSizeHint().width() <= viewport, f"at {width}px"
        assert hud.header.minimumSizeHint().width() <= hud.header.width(), f"at {width}px"
        # The pills still carry their whole wording, never a truncated stub.
        assert hud.power_pill_text().startswith("power: ")
        assert hud.daemon_pill_text().startswith("daemon: ")


def test_fan_page_curve_read_back_is_verified_with_its_time(qtbot):
    window = _window(qtbot)
    try:
        fan = window.fan_page
        fan.set_gpu("gpu-0")
        state = _state("gpu-0", verified_at=verification_stamp(datetime.datetime.now().timestamp()))
        fan.on_state_changed(state)
        assert fan.verification.state is VerificationState.FRESH
        assert "verified" in fan.verification_text()
        # The rule the whole page exists for: how fast the fan is turning.
        assert fan.mode_row.text() in ("auto", "manual", "curve")
        assert "points" in fan.curve_row.text()
    finally:
        window._bridge.close()


def test_binner_save_names_what_was_stored_and_claims_no_read_back(qtbot):
    """A profile save reads no device: `save_profile` stores the profile and
    returns it, and applies nothing. So the line names the stored measurement
    and never a read-back, and it renders its time on the same local clock a
    device read-back uses."""
    stamp = "2026-09-13T15:04:07+08:00"
    line = window_binner_saved_line(
        {
            "name": "Undervolt 1",
            "voltage_offset_mv": -75,
            "power_cap_w": 180.0,
            "created": stamp,
        }
    )
    assert line.startswith("Saved profile 'Undervolt 1': -75 mV / 180 W, measured ")
    rendered = stamp_hhmm(stamp)
    assert rendered is not None and rendered in line  # the one convention, here too
    assert "read back" not in line.lower(), line
    # An absent stamp says so rather than inventing a time.
    assert "measurement time not reported" in window_binner_saved_line(
        {"name": "X", "voltage_offset_mv": None, "power_cap_w": None, "created": None}
    )


def window_binner_saved_line(saved: dict) -> str:
    from client.ui.widgets.binner_page import BinnerPage

    return BinnerPage._saved_line(saved)


# ---------------------------------------------------------------------------
# The hard constraint: no UI timer reads a device attribute.
# ---------------------------------------------------------------------------


#: Every substring that names a device *path* on this hardware. Reading any of
#: these takes a runtime-PM reference and keeps the card awake.
DEVICE_PATH_MARKERS = ("/sys/", "/proc/", "/dev/")

#: Every substring that names a device attribute or a project module that
#: reaches one. The Dashboard's own docstring explains this rule in words
#: ("Reading hwmon, pp_od_*, gpu_busy_percent or mem_info_* ..."), so a raw
#: text search over the whole file would flag the policy statement as a
#: breach; the timer check below therefore searches the file's *code* only.
DEVICE_WORD_MARKERS = (
    "hwmon",
    "pp_od_clk_voltage",
    "gpu_busy_percent",
    "mem_info_",
    *DEVICE_PATH_MARKERS,
)

#: The exact marker set tests/test_dashboard_density.py already pins on the
#: Dashboard's own source: paths, and the project's device-reading modules.
SENSOR_ACCESS_MARKERS = (*DEVICE_PATH_MARKERS, "pmdiag", "sysfs", "read_text", "open(")

#: The markers applied to a module that owns a timer. The device *word*
#: markers alone were bypassable: a page could import this project's own
#: device reader (`from ..pmdiag import diagnose`) and call it from a timer
#: without tripping the pin, because "pmdiag" was not in the list. "open(" is
#: deliberately left out of this set (it is in `SENSOR_ACCESS_MARKERS`, for
#: the Dashboard's own file): `subprocess.Popen(` contains it, and a module
#: that starts a process is not reading a device.
TIMER_DEVICE_MARKERS = (*DEVICE_WORD_MARKERS, "pmdiag", "sysfs", "read_text")

UI_DIR = pathlib.Path(str(hud_module.__file__)).resolve().parent.parent


def _code_only(path: pathlib.Path) -> str:
    """A module's code with every docstring removed.

    Identifiers and non-docstring string literals are kept, so a real device
    read (`open("/sys/...")`, `driver.read_telemetry`) is still visible, while
    the prose that *explains* the rule is not mistaken for the rule being
    broken. That distinction matters: the Dashboard's docstring names every
    attribute it must not read, on purpose.

    Imported module and alias names count as code too: without them
    `from ..pmdiag import diagnose` left no trace at all in this text, so a
    module that owns a timer could import the project's own device reader and
    call it without tripping the pin that exists to stop exactly that.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
                docstrings.add(id(body[0].value))
    words: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docstrings:
                words.append(node.value)
        elif isinstance(node, ast.Name):
            words.append(node.id)
        elif isinstance(node, ast.Attribute):
            words.append(node.attr)
        elif isinstance(node, ast.Import):
            words.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            words.append(node.module or "")
            words.extend(alias.name for alias in node.names)
    return " ".join(words)


def test_the_new_shared_modules_have_no_timer_and_no_device_path():
    """`tokens.py` and `primitives.py` are constants, string formatting and
    pure widgets: no timer, and no path to a device at all."""
    for module in (tokens, primitives_module):
        text = pathlib.Path(str(module.__file__)).read_text(encoding="utf-8")
        assert "QTimer" not in text, module.__file__
        for marker in DEVICE_WORD_MARKERS:
            assert marker not in text, f"{module.__file__} names {marker}"


def test_no_ui_module_pairs_a_timer_with_a_device_read():
    """The constraint, asserted structurally over the whole `client/ui` tree so
    a new page cannot quietly add a polling sensor read. A timer that only
    redraws buffers it was handed is fine and is what the Dashboard uses; a
    timer in a module whose code names a device attribute, a device path or
    this project's own device reader is the failure this pins. Prose is
    excluded deliberately (see `_code_only`)."""
    offenders: list[str] = []
    for path in sorted(UI_DIR.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "QTimer" not in text:
            continue
        code = _code_only(path)
        for marker in TIMER_DEVICE_MARKERS:
            if marker in code:
                offenders.append(f"{path.name}: names {marker} in code")
    assert not offenders, "a module that owns a timer reaches a device:\n" + "\n".join(offenders)


def test_the_dashboard_still_has_no_path_to_a_sensor_at_all():
    """Repeated here, deliberately: this is the property the redesign was most
    likely to break, because the fast way to make a page feel live is to have
    it poll. Same marker set the Dashboard's own density test pins."""
    text = pathlib.Path(str(hud_module.__file__)).read_text(encoding="utf-8")
    for marker in SENSOR_ACCESS_MARKERS:
        assert marker not in text, f"telemetry_hud.py names {marker}"


# ---------------------------------------------------------------------------
# The captures. Written last so a reviewer has every state on disk.
# ---------------------------------------------------------------------------


def test_screenshots_of_every_page_and_every_hard_state(qtbot, daemon_thread):
    """Every page plus every hard state, against a live `tunerd --mock`.

    The daemon is real, so the status bar and the connected pill are honest and
    the Dashboard's trace draws from genuine samples. The stale and failed
    states are then injected deterministically on top, because waiting for a
    real stale read-back would take five minutes and a real failure needs a
    device to say no.
    """
    gpu = daemon_thread.gpu_ids[0]
    daemon_thread.driver.set_test_load_override(gpu, 70.0)

    # Clear the capture directory first, so a PNG from an earlier revision can
    # never be mistaken for a capture of this one.
    if os.path.isdir(SCREENSHOT_DIR):
        for stale in pathlib.Path(SCREENSHOT_DIR).glob("*.png"):
            stale.unlink()

    bridge = IpcBridge(daemon_thread.socket_path)
    window = MainWindow(bridge, mock=True)
    qtbot.addWidget(window)
    window.resize(1400, 860)
    window.show()
    try:
        # The application's own stylesheet is in force for every frame below
        # (`styled_application`), which is what makes these PNGs evidence of the
        # dense design rather than of an unstyled QApplication. Stated here as
        # well, because this is the harness the acceptance reads.
        assert QApplication.instance().styleSheet() == load_stylesheet()
        with qtbot.waitSignal(bridge.connected, timeout=10000):
            bridge.start()
        qtbot.waitUntil(lambda: window._current_gpu == gpu, timeout=10000)
        hud = window.telemetry_hud

        # A run of real samples, so the trace is a line rather than a single
        # point, and a 30 s window so that line is a visible fraction of the
        # axis rather than a dot at the right edge.
        qtbot.waitUntil(lambda: hud.sample_count >= 8, timeout=15000)
        hud.set_window_s(30.0)
        QApplication.processEvents()

        captured: list[str] = []

        def _hold_live_feed(hold: bool) -> None:
            """Hold or resume the daemon's own telemetry/state broadcasts.

            The hard states below are injected deterministically, and the real
            daemon keeps broadcasting at 2 Hz throughout the capture. A live
            sample landing between an injection and the assertion that checks it
            turned the Dashboard's power pill back to `active` under a test that
            asserts `asleep` (one failure in a few full-suite runs), and it
            could equally refresh the fan's own read-outs mid-capture. So the
            slots the window wires to that live feed are unhooked while an
            injected state is being captured, and hooked back up wherever the
            capture is of the live window again (PySide6 has no per-signal
            `blockSignals`, and blocking the bridge object would stop its
            `connected`/`disconnected` signals too, which the disconnect
            capture below needs).
            """
            connections = (
                (bridge.telemetry, hud.on_telemetry),
                (bridge.telemetry, fan.update_telemetry),
                (bridge.state, window._on_state_changed),
                (bridge.state, window.oc_sliders.on_state),
                (bridge.state, hud.on_state),
            )
            for signal_, slot in connections:
                if hold:
                    signal_.disconnect(slot)
                else:
                    signal_.connect(slot)

        # -- Dashboard, connected and awake --------------------------------
        window.select_page("Dashboard")
        QApplication.processEvents()
        assert window.connection_label.text() == "connected"
        assert hud.readback_state() == "fresh", hud.readback_text()
        assert hud.metric_text("junction_c") != "--"
        captured.append(_shot(window, "dashboard-connected-awake.png"))

        # The fan's own read-outs are injected in the fan captures below too.
        fan = window.fan_page

        # Everything from here to the reconnected captures below is an injected
        # state, not a live one.
        _hold_live_feed(True)

        # -- Dashboard, asleep: the normal case, and it must stay legible ---
        hud.on_telemetry(_telemetry(gpu, awake=False, ts=100000.0))
        hud.on_state(_state(gpu, verified_at=_minutes_ago(6), runtime_pm="suspended"))
        QApplication.processEvents()
        assert hud.readback_state() == "asleep"
        assert hud.power_pill_state() == "asleep"
        captured.append(_shot(window, "dashboard-card-asleep.png"))

        # -- Dashboard, disconnected: every value a dash, nothing collapsed --
        # Emitted on the bridge rather than calling the window's handler, so
        # every slot the real disconnect path reaches is exercised.
        bridge.disconnected.emit("socket closed")
        QApplication.processEvents()
        assert hud.readback_state() == "disconnected"
        assert hud.metric_text("power_cap_w") != "0 W"
        captured.append(_shot(window, "dashboard-disconnected.png"))
        # Reconnect, so the remaining captures are of a connected window.
        _hold_live_feed(False)
        bridge.connected.emit(_daemon_info())
        window._on_gpus_result([gpu_info_dict(g) for g in daemon_thread.driver.list_gpus()])
        QApplication.processEvents()
        assert window.connection_label.text() == "connected"
        # The readback state comes back over the IPC round-trip (the HUD asked
        # the daemon for a fresh state after the reconnect); give the reply a
        # bounded window to land instead of assuming it arrives within one
        # event-loop pass, which a loaded full-suite run can starve.
        qtbot.waitUntil(lambda: hud.readback_state() in ("fresh", "stale"), timeout=5000)

        # -- Fan, verified after an apply ----------------------------------
        # Injected read-outs again (the fan's own telemetry and state), so the
        # live feed is held for these three captures too.
        _hold_live_feed(True)
        fan.set_gpu(gpu)
        fan.update_telemetry(_telemetry(gpu, ts=datetime.datetime.now().timestamp()))
        window.select_page("Fan")
        # The verified capture must follow FanCurveEditor.apply() through the
        # mock daemon's set-curve/set-mode callbacks; injecting a state would
        # prove only the renderer can display a receipt-shaped state.
        fan.apply()
        qtbot.waitUntil(
            lambda: fan.acknowledgement_text().startswith("Saved. Read back: fan curve ="),
            timeout=10000,
        )
        QApplication.processEvents()
        assert fan.verification.state is VerificationState.FRESH
        assert fan.ack_label.isVisible()
        # The three state heroes, rendered by the real stylesheet: the 34 px
        # hero treatment (spec sec 2) and the semantic caption that says which
        # sensor each number came from, so `61 °C` is not ambiguous in the PNG.
        assert fan.pwm_hero.text() == "38"
        assert fan.rpm_hero.text() == "1240"
        assert fan.junction_hero.text() == "61"
        for hero in (fan.pwm_hero, fan.rpm_hero, fan.junction_hero):
            assert hero.value_label.font().pixelSize() == tokens.NUM_HERO_PX, hero.caption_text()
            assert hero.caption.isVisible(), hero.caption_text()
        assert "junction" in fan.junction_hero.caption_text().lower()
        captured.append(_shot(window, "fan-verified.png"))

        # -- Fan, a failed apply: the raw reason, visible -------------------
        fan._on_apply_error("write to pwm1 returned EACCES (permission denied)")
        QApplication.processEvents()
        assert "EACCES" in fan.acknowledgement_text()
        captured.append(_shot(window, "fan-failed-apply.png"))

        # -- Fan, a stale value past the threshold -------------------------
        fan.on_state_changed(_state(gpu, verified_at=_minutes_ago(42)))
        QApplication.processEvents()
        assert fan.verification.state is VerificationState.STALE
        assert "42 min ago" in fan.verification_text()
        captured.append(_shot(window, "fan-stale.png"))

        # The injected read-outs are done; the live window is captured from
        # here on (the Tuning apply below runs through the real daemon).
        _hold_live_feed(False)

        # -- Tuning, with the profile bar and a real acknowledgement --------
        # The apply goes through this window's own bridge to the daemon, so
        # the capture is the apply path rather than a hand-written sentence:
        # the number in the receipt is the daemon's read-back, and the
        # assertion below fails if it is composed from the request instead.
        # (The older version of this capture injected the literal 210.0 while
        # the row showed the daemon's 250 W, so the PNG named "acknowledged"
        # proved nothing.)
        sliders = window.oc_sliders
        sliders.confirm_fn = lambda _message: True
        row = sliders.rows["power_cap_w"]
        assert row.last_applied_value is not None, "the daemon's read-back must be configured"
        # A quarter of the way up the range is inside the safe band, so the
        # apply needs no confirmation, and the mock honours it, so the
        # read-back the receipt names is the one the device reports.
        requested = row.min_value + 0.25 * (row.max_value - row.min_value)
        row.slider.setValue(int(requested))
        sliders._on_apply(_control_spec("power_cap_w"), wake=False)
        qtbot.waitUntil(lambda: row.ack_label.text().startswith("Saved. Read back:"), timeout=10000)
        window.select_page("Tuning")
        QApplication.processEvents()
        assert f"{row.last_applied_value:g} W" in row.ack_label.text()
        stamp = row.verification.stamp
        assert stamp is not None
        assert row.ack_label.text().rstrip(".").endswith(stamp[11:16])
        # The profiles bar must actually be on screen: a save/load bar that
        # renders at zero height is not a bar. It is the compact bar now, and
        # the legacy manager it replaced is a collapsed disclosure, so the
        # capture shows the bar and all three tunables rather than a table.
        assert window.tuning_page.profile_bar.height() > 100
        assert not window.profiles_page.isVisible()
        assert window.tuning_page.profiles_toggle.isChecked() is False
        window.tuning_page.profiles_toggle.setChecked(True)
        QApplication.processEvents()
        assert window.profiles_page.table.isVisible()
        window.tuning_page.profiles_toggle.setChecked(False)
        qtbot.waitUntil(lambda: not window.profiles_page.isVisible(), timeout=2000)
        tuning_viewport = window.tuning_page.scroll_area.viewport()
        qtbot.waitUntil(
            lambda: window.tuning_page.scroll_area.verticalScrollBar().maximum() == 0,
            timeout=5000,
        )
        for key in ("power_cap_w", "voltage_offset_mv", "clock_offset_mhz"):
            tunable = sliders.rows[key]
            top = tunable.mapTo(tuning_viewport, QPoint(0, 0)).y()
            assert top >= 0, (key, top)
            assert top + tunable.height() <= tuning_viewport.height(), (
                key,
                top + tunable.height(),
                tuning_viewport.height(),
            )
        captured.append(_shot(window, "tuning-acknowledged.png"))

        # -- Workload and Daemon -------------------------------------------
        window.select_page("Workload")
        QApplication.processEvents()
        captured.append(_shot(window, "workload.png"))

        window.select_page("Daemon")
        QApplication.processEvents()
        assert window.daemon_page.status_label.text() != ""
        captured.append(_shot(window, "daemon-with-sleep.png"))

        # -- Narrow and wide, the reflow the layout promises ---------------
        window.resize(760, 760)
        window.select_page("Dashboard")
        QApplication.processEvents()
        # No horizontal clipping at 760 px: a row whose unit is cut off (`70`
        # for `70 %`) is a value that misstates its own quantity, and a clipped
        # label still looks like a complete one in a screenshot.
        clipped = [
            label.text()
            for label in hud.findChildren(QLabel)
            if label.isVisible() and label.text() and not label.wordWrap()
            and label.width() < label.sizeHint().width()
        ]
        assert not clipped, f"clipped in the 760 px capture: {clipped}"
        captured.append(_shot(window, "dashboard-narrow-760.png"))
        window.resize(1400, 860)
        QApplication.processEvents()
        captured.append(_shot(window, "dashboard-wide-1400.png"))

        assert len(captured) == 11
        for path in captured:
            assert os.path.isfile(path) and os.path.getsize(path) > 0, path
    finally:
        bridge.close()


def _daemon_info():
    """A `DaemonInfo` for reconnecting the window after the disconnected
    capture, so the remaining screenshots are of a connected window."""
    from shared.protocol import DaemonInfo

    return DaemonInfo(
        name="tunerd",
        version="0.1.0",
        platform="linux",
        mock=True,
        pid=1,
        socket="/nonexistent/tunerd.sock",
        driver="mock",
    )


def gpu_info_dict(info) -> dict:
    """One `GpuInfo` as `list_gpus` puts it on the wire."""
    return info.to_dict() if hasattr(info, "to_dict") else dict(info)


def test_a_real_daemon_capture_carries_a_real_read_back(qtbot, daemon_thread):
    """The live capture against a real `tunerd --mock`: the values on screen and
    the stamp beside them come from the daemon, not from the test."""
    gpu = daemon_thread.gpu_ids[0]
    daemon_thread.driver.set_test_load_override(gpu, 70.0)

    bridge = IpcBridge(daemon_thread.socket_path)
    window = MainWindow(bridge, mock=True)
    qtbot.addWidget(window)
    window.resize(1400, 860)
    window.show()
    try:
        with qtbot.waitSignal(bridge.connected, timeout=10000):
            bridge.start()
        qtbot.waitUntil(lambda: window._current_gpu == gpu, timeout=10000)
        qtbot.waitUntil(lambda: window.telemetry_hud.sample_count >= 8, timeout=15000)
        window.telemetry_hud.set_window_s(30.0)
        QApplication.processEvents()

        # The daemon's own read-back carries a verification stamp, so the
        # Dashboard can say when the values were read.
        def _verified():
            assert window.telemetry_hud.readback_state() in ("fresh", "stale")
            assert "verified" in window.telemetry_hud.readback_text()

        qtbot.waitUntil(_verified, timeout=10000)

        # Tuning too, so the profile bar and a live read-back are captured
        # together against a real daemon. The bar's combo comes from the
        # daemon's own `list_profiles`, so this capture shows a save/load
        # control and the three tunables rather than the legacy manager.
        window.select_page("Tuning")
        qtbot.waitUntil(lambda: window.tuning_page.profile_combo.count() > 0, timeout=10000)
        QApplication.processEvents()
        assert window.tuning_page.profile_combo.currentText() in window.profiles_page.profile_names()
        tuning_viewport = window.tuning_page.scroll_area.viewport()
        for key in ("power_cap_w", "voltage_offset_mv", "clock_offset_mhz"):
            tunable = window.oc_sliders.rows[key]
            top = tunable.mapTo(tuning_viewport, QPoint(0, 0)).y()
            assert top + tunable.height() <= tuning_viewport.height(), (key, top + tunable.height())
        os.makedirs(SCREENSHOT_DIR, exist_ok=True)
        tuning_path = os.path.join(SCREENSHOT_DIR, "tuning-live-mock-daemon.png")
        assert window.grab().save(tuning_path)
        assert os.path.getsize(tuning_path) > 0

        # And the same page with the full manager disclosed, so the advanced
        # half of the contract (still reachable, unchanged) has a capture of
        # its own rather than only an assertion.
        window.tuning_page.profiles_toggle.setChecked(True)
        qtbot.waitUntil(lambda: window.profiles_page.table.isVisible(), timeout=5000)
        QApplication.processEvents()
        assert window.profiles_page.rules_table.isVisible()
        expanded_path = os.path.join(SCREENSHOT_DIR, "tuning-profiles-expanded.png")
        assert window.grab().save(expanded_path)
        assert os.path.getsize(expanded_path) > 0
        window.tuning_page.profiles_toggle.setChecked(False)
        qtbot.waitUntil(lambda: not window.profiles_page.isVisible(), timeout=5000)
        assert window.tuning_page.profile_bar.height() > 100

        window.select_page("Dashboard")
        QApplication.processEvents()
        os.makedirs(SCREENSHOT_DIR, exist_ok=True)
        path = os.path.join(SCREENSHOT_DIR, "dashboard-live-mock-daemon.png")
        assert window.grab().save(path)
        assert os.path.getsize(path) > 0

        # And the values are the daemon's, not placeholder text.
        assert window.telemetry_hud.metric_text("junction_c") != "--"
    finally:
        bridge.close()

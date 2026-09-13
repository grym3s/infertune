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
import datetime
import os
import pathlib

import pytest

pytest.importorskip("pytestqt")

from PySide6.QtWidgets import QApplication

from client.app import load_stylesheet
from client.ipc_client import IpcBridge
from client.ui import tokens
from client.ui.primitives import Verification, VerificationState
from client.ui.widgets import telemetry_hud as hud_module
from client.ui import primitives as primitives_module
from client.ui.main_window import MainWindow, NAV_PAGES
from shared.protocol import (
    ClockSample,
    FanState,
    GpuState,
    RuntimePmState,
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
    cannot measure it. It renders what the Sleep card measured, or a dash."""
    window = _window(qtbot)
    try:
        hud = window.telemetry_hud
        assert hud.asleep_share_text() == "not measured yet"
        hud.set_asleep_share(0.69)
        assert "69 %" in hud.asleep_share_text()
        hud.set_asleep_share(None)
        assert hud.asleep_share_text() == "not measured yet"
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
        row.set_verification(Verification.from_stamp(stamp))
        line = row.acknowledgement_for(210.0)
        assert line.startswith("Saved. Read back: power cap = 210 W")
        assert line.rstrip(".").endswith(f"at {stamp[11:16]}")

        # A failure keeps the raw reason, never "something went wrong".
        row.set_verification(Verification.failed("write returned EACCES (permission denied)"))
        failed = row.acknowledgement_for(210.0)
        assert failed == "Apply failed: write returned EACCES (permission denied)"

        # No stamp: the line says so rather than inventing a time.
        row.set_verification(Verification.unverified())
        assert "read-back time not reported" in row.acknowledgement_for(210.0)
    finally:
        window._bridge.close()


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


def test_binner_save_names_what_the_daemon_stored_not_just_saved(qtbot):
    """`Saved profile X.` was the one acknowledgement with no read-back."""
    line = window_binner_saved_line(
        {
            "name": "Undervolt 1",
            "voltage_offset_mv": -75,
            "power_cap_w": 180.0,
            "created": "2026-09-13T15:04:07+08:00",
        }
    )
    assert line.startswith("Saved profile 'Undervolt 1'. Read back: -75 mV / 180 W at 15:04")
    # An absent stamp says so rather than inventing a time.
    assert "saved time not reported" in window_binner_saved_line(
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

UI_DIR = pathlib.Path(str(hud_module.__file__)).resolve().parent.parent


def _code_only(path: pathlib.Path) -> str:
    """A module's code with every docstring removed.

    Identifiers and non-docstring string literals are kept, so a real device
    read (`open("/sys/...")`, `driver.read_telemetry`) is still visible, while
    the prose that *explains* the rule is not mistaken for the rule being
    broken. That distinction matters: the Dashboard's docstring names every
    attribute it must not read, on purpose.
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
    timer in a module whose code names a device attribute is the failure this
    pins. Prose is excluded deliberately (see `_code_only`)."""
    offenders: list[str] = []
    for path in sorted(UI_DIR.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "QTimer" not in text:
            continue
        code = _code_only(path)
        for marker in DEVICE_WORD_MARKERS:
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

        # -- Dashboard, connected and awake --------------------------------
        window.select_page("Dashboard")
        QApplication.processEvents()
        assert window.connection_label.text() == "connected"
        assert hud.readback_state() == "fresh", hud.readback_text()
        assert hud.metric_text("junction_c") != "--"
        captured.append(_shot(window, "dashboard-connected-awake.png"))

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
        bridge.connected.emit(_daemon_info())
        window._on_gpus_result([gpu_info_dict(g) for g in daemon_thread.driver.list_gpus()])
        QApplication.processEvents()
        assert window.connection_label.text() == "connected"
        assert hud.readback_state() in ("fresh", "stale")

        # -- Fan, verified after an apply ----------------------------------
        fan = window.fan_page
        fan.set_gpu(gpu)
        fan.update_telemetry(_telemetry(gpu, ts=datetime.datetime.now().timestamp()))
        fan.on_state_changed(
            _state(gpu, verified_at=verification_stamp(datetime.datetime.now().timestamp()))
        )
        window.select_page("Fan")
        QApplication.processEvents()
        assert fan.verification.state is VerificationState.FRESH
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

        # -- Tuning, with the profile bar and its own acknowledgement ------
        row = window.oc_sliders.rows["power_cap_w"]
        row.set_verification(
            Verification.from_stamp(verification_stamp(datetime.datetime.now().timestamp()))
        )
        row.set_acknowledgement(row.acknowledgement_for(210.0))
        window.select_page("Tuning")
        QApplication.processEvents()
        # The profiles bar must actually be on screen: a save/load bar that
        # renders at zero height is not a bar.
        assert window.tuning_page.profile_bar.height() > 100
        assert window.profiles_page.table.isVisible()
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
        # together against a real daemon.
        window.select_page("Tuning")
        QApplication.processEvents()
        os.makedirs(SCREENSHOT_DIR, exist_ok=True)
        tuning_path = os.path.join(SCREENSHOT_DIR, "tuning-live-mock-daemon.png")
        assert window.grab().save(tuning_path)
        assert os.path.getsize(tuning_path) > 0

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

"""tests/test_tray.py: the optional system tray controller.

Every test runs offscreen and injects both the tray availability and the
icon factory, so nothing here depends on whether the machine running the
suite actually has a system tray. The primary path is the no-tray one,
because that is the normal condition under the offscreen test platform.

The controller reports intent through signals only; these tests drive its
menu actions directly rather than through a real tray.
"""

from __future__ import annotations

import pytest

pytest.importorskip("pytestqt")

from PySide6.QtGui import QIcon

from client.tray import TOOLTIP_MAX_CHARS, UNKNOWN, TrayController


@pytest.fixture(autouse=True)
def _qt_app(qapp):
    """Every test runs with pytest-qt's shared QApplication, as the real app
    does: the context menu is a QWidget and needs one. The tooltip and the
    in-memory state deliberately do not."""
    return qapp


def _controller(**kwargs) -> TrayController:
    """A controller with no tray and a no-op icon factory (the default test
    setup). Callers can override either injection point."""
    kwargs.setdefault("tray_available", False)
    kwargs.setdefault("icon_factory", lambda: QIcon())
    return TrayController(**kwargs)


# ---------------------------------------------------------------------------
# Construction and availability
# ---------------------------------------------------------------------------


def test_construction_with_injected_factory_and_no_tray():
    controller = _controller()
    assert controller.available is False
    assert isinstance(controller, TrayController)


def test_available_is_decided_once_from_the_injected_source():
    calls = []

    def source() -> bool:
        calls.append(1)
        return True

    controller = TrayController(tray_available=source, icon_factory=lambda: QIcon())
    assert controller.available is True
    # Never re-evaluated: reading the property does not consult the source.
    assert calls == [1]
    assert controller.available is True
    assert calls == [1]


# ---------------------------------------------------------------------------
# start() / stop()
# ---------------------------------------------------------------------------


def test_start_returns_false_without_a_tray():
    controller = _controller()
    assert controller.start() is False
    assert controller.available is False


def test_icon_factory_is_never_called_without_a_tray():
    calls = []

    def factory() -> QIcon:
        calls.append(1)
        return QIcon()

    controller = TrayController(tray_available=False, icon_factory=factory)
    assert controller.start() is False
    assert calls == []


def test_start_is_idempotent():
    calls = []

    def factory() -> QIcon:
        calls.append(1)
        return QIcon()

    controller = TrayController(tray_available=True, icon_factory=factory)
    try:
        assert controller.start() is True
        first = controller._tray
        assert first is not None
        assert controller.start() is True
        assert controller._tray is first
        assert calls == [1]
    finally:
        controller.stop()


def test_stop_before_start_is_safe():
    controller = _controller()
    controller.stop()
    controller.stop()
    assert controller.available is False


def test_stop_twice_after_start_is_safe():
    controller = TrayController(tray_available=True, icon_factory=lambda: QIcon())
    assert controller.start() is True
    controller.stop()
    controller.stop()
    assert controller._tray is None


# ---------------------------------------------------------------------------
# Status and profiles without a tray
# ---------------------------------------------------------------------------


def test_set_status_and_profiles_work_without_a_tray():
    controller = _controller()
    controller.set_profiles(["Silent", "Performance"])
    controller.set_status(
        gpu="gpu0",
        profile="Silent",
        power_cap_w=180,
        voltage_offset_mv=-50,
        junction_c=64,
        fan_rpm=1200,
        held_awake=True,
    )

    tooltip = controller.tooltip_text()
    assert "GPU: gpu0" in tooltip
    assert "Profile: Silent" in tooltip
    assert "Power cap: 180 W" in tooltip
    assert "Voltage offset: -50 mV" in tooltip
    assert "Junction temp: 64 C" in tooltip
    assert "Fan: 1200 rpm" in tooltip
    assert "the card is being held awake" in tooltip
    assert controller.profile_action("Silent") is not None


def test_tooltip_before_any_status():
    controller = _controller()
    tooltip = controller.tooltip_text()
    assert isinstance(tooltip, str)
    assert tooltip.startswith("RadeonTune")
    assert UNKNOWN in tooltip
    assert len(tooltip) <= TOOLTIP_MAX_CHARS


def test_every_unknown_field_renders_unknown():
    controller = _controller()
    lines = controller.tooltip_text().splitlines()
    # Header plus one labelled line per field.
    assert len(lines) == 8
    for line in lines[1:]:
        label, _, value = line.partition(": ")
        assert label, line
        assert value == UNKNOWN, line

    # An explicit all-None status is identical: unknown, never a zero or "".
    controller.set_status()
    lines = controller.tooltip_text().splitlines()
    for line in lines[1:]:
        _, _, value = line.partition(": ")
        assert value == UNKNOWN, line


@pytest.mark.parametrize(
    ("held_awake", "expected"),
    [
        (True, "the card is being held awake"),
        (False, "the card can sleep"),
        (None, UNKNOWN),
    ],
)
def test_held_awake_renders_a_runtime_pm_line(held_awake, expected):
    controller = _controller()
    controller.set_status(held_awake=held_awake)
    pm_line = next(line for line in controller.tooltip_text().splitlines() if line.startswith("Runtime PM: "))
    assert pm_line == f"Runtime PM: {expected}"


def test_tooltip_is_plain_text_only():
    controller = _controller()
    controller.set_status(gpu="gpu0", profile="Silent", junction_c=64, held_awake=True)
    tooltip = controller.tooltip_text()
    assert tooltip.isascii()
    assert "\x1b" not in tooltip  # no ANSI colour codes
    assert "<" not in tooltip and ">" not in tooltip  # no markup
    assert len(tooltip) <= TOOLTIP_MAX_CHARS


def test_tooltip_stays_bounded_for_a_long_gpu_id():
    controller = _controller()
    controller.set_status(gpu="x" * 2000, profile="Silent")
    assert len(controller.tooltip_text()) <= TOOLTIP_MAX_CHARS


def test_state_survives_stop():
    controller = _controller()
    controller.set_profiles(["Silent"])
    controller.set_status(gpu="gpu0", profile="Silent")
    controller.stop()
    assert "GPU: gpu0" in controller.tooltip_text()
    assert controller.profile_action("Silent") is not None


# ---------------------------------------------------------------------------
# Menu contents and signals (driven directly, no real tray)
# ---------------------------------------------------------------------------


def test_menu_has_header_show_and_quit():
    controller = _controller()
    controller.set_profiles(["Silent", "Performance"])
    controller.set_status(profile="Performance")

    header = controller._header_action
    assert header is not None and header.isEnabled() is False
    assert "Performance" in header.text()

    assert controller._show_action is not None
    assert controller._show_action.text() == "Show RadeonTune"
    assert controller._quit_action is not None
    assert controller._quit_action.text() == "Quit"


def test_current_profile_is_checked(qtbot):
    controller = _controller()
    controller.set_profiles(["Silent", "Performance"])
    controller.set_status(profile="Performance")
    performance = controller.profile_action("Performance")
    silent = controller.profile_action("Silent")
    assert performance is not None and silent is not None
    assert performance.isChecked() is True
    assert silent.isChecked() is False

    # Moving the current profile moves the tick.
    controller.set_status(profile="Silent")
    performance = controller.profile_action("Performance")
    silent = controller.profile_action("Silent")
    assert silent is not None and performance is not None
    assert silent.isChecked() is True
    assert performance.isChecked() is False


def test_selecting_a_profile_emits_profile_selected(qtbot):
    controller = _controller()
    controller.set_profiles(["Silent", "Performance"])
    action = controller.profile_action("Performance")
    assert action is not None
    with qtbot.waitSignal(controller.profile_selected) as blocker:
        action.trigger()
    assert blocker.args == ["Performance"]


def test_show_action_emits_show_window_requested(qtbot):
    controller = _controller()
    assert controller._show_action is not None
    with qtbot.waitSignal(controller.show_window_requested):
        controller._show_action.trigger()


def test_quit_action_emits_quit_requested(qtbot):
    controller = _controller()
    assert controller._quit_action is not None
    with qtbot.waitSignal(controller.quit_requested):
        controller._quit_action.trigger()


def test_set_profiles_replaces_rather_than_appends():
    controller = _controller()
    controller.set_profiles(["Silent", "Performance"])
    assert controller.profile_action("Silent") is not None

    controller.set_profiles(["Quiet"])
    assert controller.profile_action("Silent") is None
    assert controller.profile_action("Performance") is None
    assert controller.profile_action("Quiet") is not None
    quiet = controller.profile_action("Quiet")
    assert quiet is not None
    assert quiet.text() == "Quiet"


# ---------------------------------------------------------------------------
# The non-injected path
# ---------------------------------------------------------------------------


def test_real_defaults_do_not_raise_without_a_tray():
    """Constructing with the real defaults must not raise in an environment
    with no tray (the usual offscreen case): construction, status, profiles,
    start, stop and tooltip all stay safe either way."""
    controller = TrayController()
    try:
        assert isinstance(controller.available, bool)
        controller.set_profiles(["Silent", "Performance"])
        controller.set_status(gpu="gpu0", profile="Silent", held_awake=False)
        assert isinstance(controller.tooltip_text(), str)
        started = controller.start()
        assert isinstance(started, bool)
    finally:
        controller.stop()
        controller.stop()

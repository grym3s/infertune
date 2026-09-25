"""tests/test_tray_modes.py: the tray's mode/profile actions and the
"Return to Stock" action, plus a truthful current-mode status line.

The tray reports intent through signals only; these tests drive its menu
actions directly and assert the signals and the status text.
"""

from __future__ import annotations

import pytest

pytest.importorskip("pytestqt")

from PySide6.QtGui import QIcon

from client.controller_runtime import DEFAULT_PROFILE_FOR_MODE
from client.tray import TrayController


@pytest.fixture
def tray(qapp):
    controller = TrayController(icon_factory=lambda: QIcon(), tray_available=True)
    controller.set_modes(DEFAULT_PROFILE_FOR_MODE)
    return controller


def test_mode_selected_signal(tray, qtbot):
    tray.set_mode("inference-active")
    with qtbot.waitSignal(tray.mode_selected) as blocker:
        tray.mode_action("inference-active").trigger()
    assert blocker.args == ["inference-active"]


def test_return_to_stock_routes_through_controller(tray, qtbot):
    with qtbot.waitSignal(tray.return_to_stock) as blocker:
        tray.return_to_stock_action.trigger()
    assert blocker.args == []


def test_current_mode_status_is_truthful(tray):
    tray.set_mode("gaming-active")
    assert "gaming-active" in tray.tooltip_text()
    tray.set_mode("idle")
    assert "idle" in tray.tooltip_text()


def test_mode_action_checkmarks_follow_current_mode(tray):
    tray.set_mode("inference-active")
    assert tray.mode_action("inference-active").isChecked()
    assert not tray.mode_action("gaming-active").isChecked()


def test_mutating_actions_can_be_disabled_when_another_controller_owns_lease(tray):
    tray.set_profiles(["Stock"])
    tray.set_actions_enabled(False)
    assert not tray.mode_action("gaming-active").isEnabled()
    assert not tray.profile_action("Stock").isEnabled()
    assert not tray.return_to_stock_action.isEnabled()

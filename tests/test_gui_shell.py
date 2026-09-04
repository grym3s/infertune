"""tests/test_gui_shell.py: window builds, nav switches pages, the
disconnected banner appears when the socket is missing and disappears
after connect (docs body: test_gui_shell.py)."""

from __future__ import annotations

import pytest

pytest.importorskip("pytestqt")

from client.app import load_stylesheet
from client.ipc_client import IpcBridge
from client.ui.main_window import MainWindow, NAV_PAGES


def test_window_builds_and_stylesheet_loads(qtbot):
    bridge = IpcBridge("/nonexistent/tunerd.sock")
    try:
        window = MainWindow(bridge, mock=True)
        qtbot.addWidget(window)
        assert window.windowTitle() == "RadeonTune"
        assert window.nav.count() == len(NAV_PAGES)
        assert window.stack.count() == len(NAV_PAGES)
        stylesheet = load_stylesheet()
        assert "#0f1115" in stylesheet
        assert "#171a21" in stylesheet
        assert "#ff6a00" in stylesheet
    finally:
        bridge.close()


def test_nav_switches_pages(qtbot):
    bridge = IpcBridge("/nonexistent/tunerd.sock")
    try:
        window = MainWindow(bridge, mock=True)
        qtbot.addWidget(window)
        for i, name in enumerate(NAV_PAGES):
            window.nav.setCurrentRow(i)
            assert window.stack.currentIndex() == i
            assert window.nav.item(i).text() == name
    finally:
        bridge.close()


def test_banner_appears_on_disconnect_and_hides_on_connect(qtbot, daemon_thread):
    bridge = IpcBridge(daemon_thread.socket_path)
    try:
        window = MainWindow(bridge, mock=True)
        qtbot.addWidget(window)
        window.show()

        with qtbot.waitSignal(bridge.connected, timeout=5000):
            bridge.start()
        qtbot.waitUntil(lambda: not window.banner.isVisible(), timeout=5000)
        assert window.connection_label.text() == "connected"

        with qtbot.waitSignal(bridge.disconnected, timeout=5000):
            daemon_thread.stop_server()
        qtbot.waitUntil(lambda: window.banner.isVisible(), timeout=5000)
        assert window.connection_label.text() == "disconnected"
    finally:
        bridge.close()


def test_banner_missing_socket_never_connects(qtbot):
    bridge = IpcBridge("/nonexistent/tunerd.sock")
    try:
        window = MainWindow(bridge, mock=True)
        qtbot.addWidget(window)
        window.show()
        with qtbot.waitSignal(bridge.disconnected, timeout=5000):
            bridge.start()
        assert window.banner.isVisible()
        assert window.connection_label.text() == "disconnected"
    finally:
        bridge.close()

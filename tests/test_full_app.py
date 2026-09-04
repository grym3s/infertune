"""Full-app offscreen acceptance test (docs body): starts a real `tunerd
--mock`, launches the GUI through `client.app.main(['--mock', ...])` using
its `on_window_ready` test hook to obtain the live window, waits for a
real connection, asserts every page renders live (never hardcoded) values,
performs a slider apply, a fan curve apply, and a profile apply -- each
verified via the daemon's read-back -- and saves a screenshot of every
page to build/screenshots/*.png via QWidget.grab().
"""

from __future__ import annotations

import os
import time

import pytest

pytest.importorskip("pytestqt")

from PySide6.QtCore import QTimer

from client import app as client_app
from client.ui.main_window import NAV_PAGES

SCREENSHOT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "build", "screenshots")


def _run_app_and_collect(qtbot, daemon_thread, drive_fn):
    """Runs `client.app.main` with a synchronous `on_window_ready` hook
    that calls `drive_fn(window, app, qtbot)` and then quits the app."""
    errors: list[BaseException] = []

    def _on_ready(window, qapp) -> None:
        try:
            drive_fn(window, qapp, qtbot)
        except BaseException as exc:  # noqa: BLE001 - re-raised after app.exec() returns
            errors.append(exc)
        finally:
            QTimer.singleShot(0, qapp.quit)

    exit_code = client_app.main(
        ["--mock", "--socket", daemon_thread.socket_path], on_window_ready=_on_ready
    )
    if errors:
        raise errors[0]
    return exit_code


def test_full_app_offscreen(qtbot, daemon_thread):
    os.makedirs(SCREENSHOT_DIR, exist_ok=True)
    gpu = daemon_thread.gpu_ids[0]
    daemon_thread.driver.set_test_load_override(gpu, 55.0)

    def _drive(window, qapp, qtbot):
        # -- connect ---------------------------------------------------
        with qtbot.waitSignal(window._bridge.connected, timeout=10000):
            pass
        qtbot.waitUntil(lambda: not window.banner.isVisible(), timeout=5000)
        assert window.connection_label.text() == "connected"
        qtbot.waitUntil(lambda: window._current_gpu == gpu, timeout=5000)

        # -- Dashboard: telemetry timestamps advance --------------------
        qtbot.waitUntil(lambda: window.telemetry_hud.sample_count >= 4, timeout=10000)
        _, junction_times = window.telemetry_hud.chart_series("junction_c")
        assert len(junction_times) >= 2
        assert junction_times == sorted(junction_times)
        assert junction_times[-1] > junction_times[0]
        assert window.telemetry_hud.gauges["junction_c"]._value_label.text() != "--"

        # -- Tuning: sliders bounded by real Limits ----------------------
        def _oc_configured():
            assert window.oc_sliders.rows["power_cap_w"].last_applied_value is not None

        qtbot.waitUntil(_oc_configured, timeout=5000)
        power_row = window.oc_sliders.rows["power_cap_w"]
        assert power_row.slider.minimum() < power_row.slider.maximum()
        assert power_row.min_value < power_row.max_value

        # -- Profiles: table populated ------------------------------------
        def _profiles_loaded():
            assert window.profiles_page.table.rowCount() > 0

        qtbot.waitUntil(_profiles_loaded, timeout=5000)
        profile_names = {
            window.profiles_page._profiles[i]["name"] for i in range(window.profiles_page.table.rowCount())
        }
        assert {"Stock", "Efficiency", "Balanced", "Performance"}.issubset(profile_names)

        # -- Fan: curve loaded from state ---------------------------------
        assert window.fan_page.gpu_id == gpu
        assert len(window.fan_page.points) >= 2
        assert window.fan_page.is_valid

        # -- Binner page wired to this gpu ---------------------------------
        assert window.binner_page._gpu == gpu

        # -- Daemon page: live status -------------------------------------
        qtbot.waitUntil(lambda: "driver:" in window.daemon_page.status_label.text(), timeout=5000)
        assert "uptime_s" in window.daemon_page.status_label.text()

        # -- screenshots of every page before mutating anything ------------
        for i, name in enumerate(NAV_PAGES):
            window.nav.setCurrentRow(i)
            qtbot.wait(50)
            page = window.stack.widget(i)
            pixmap = page.grab()
            pixmap.save(os.path.join(SCREENSHOT_DIR, f"{name.lower()}.png"))

        # -- slider apply + read-back verification -------------------------
        initial_power = power_row.last_applied_value
        new_power = power_row.min_value if initial_power != power_row.min_value else power_row.max_value
        power_row.slider.setValue(int(new_power))
        from client.ui.widgets.oc_sliders import _CONTROLS

        power_spec = next(s for s in _CONTROLS if s.key == "power_cap_w")
        window.oc_sliders._on_apply(power_spec, wake=False)

        def _power_readback_changed():
            assert power_row.last_applied_value != initial_power

        qtbot.waitUntil(_power_readback_changed, timeout=5000)
        assert power_row.last_applied_value == int(new_power) or power_row.last_applied_value == new_power

        # -- fan curve apply + read-back verification -----------------------
        window.nav.setCurrentRow(NAV_PAGES.index("Fan"))
        fan_editor = window.fan_page
        fan_editor.mode_combo.setCurrentText("manual")
        fan_editor.manual_slider.setValue(77)
        assert fan_editor.manual_pwm == 77

        with qtbot.waitSignal(fan_editor.applied, timeout=5000) as blocker:
            fan_editor.apply()
        fan_state = blocker.args[0]
        assert fan_state.fan.mode == "manual"
        assert fan_state.fan.pwm_pct == 77

        # -- profile apply + read-back verification --------------------------
        manager = window.profiles_page
        eff_row = next(
            i for i in range(manager.table.rowCount()) if manager._profiles[i]["name"] == "Efficiency"
        )
        manager.table.selectRow(eff_row)
        with qtbot.waitSignal(manager.applied, timeout=5000) as blocker:
            manager._on_apply_clicked()
        applied_state = blocker.args[0]
        assert applied_state.profile == "Efficiency"
        assert applied_state.voltage_offset_mv == -100

    exit_code = _run_app_and_collect(qtbot, daemon_thread, _drive)
    assert exit_code == 0

    for name in NAV_PAGES:
        path = os.path.join(SCREENSHOT_DIR, f"{name.lower()}.png")
        assert os.path.isfile(path), f"missing screenshot for {name}"
        assert os.path.getsize(path) > 0

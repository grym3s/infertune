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
from types import SimpleNamespace

import pytest

pytest.importorskip("pytestqt")

from PySide6.QtCore import QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from client import app as client_app
from client import controller_service
from client.controller_runtime import ApplicationEvidence
from client.mode_controller import WorkloadEvidence
from client.tray import TrayController
from client.ui.main_window import NAV_PAGES

SCREENSHOT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "build", "screenshots")


@pytest.fixture(autouse=True)
def isolated_controller_lease(tmp_path, monkeypatch):
    """Give every app test its own lease instead of the live desktop path."""
    monkeypatch.setattr(controller_service, "default_lease_path", lambda: tmp_path / "controller.lock")


def _run_app_and_collect(qtbot, daemon_thread, drive_fn, *, mock=True):
    """Run the app and drive it after Qt's event loop starts. The synchronous
    ready hook only schedules the drive; it never nests an event loop."""
    errors: list[BaseException] = []

    def _drive_after_loop_starts(window, qapp) -> None:
        try:
            drive_fn(window, qapp, qtbot)
        except BaseException as exc:  # noqa: BLE001 - re-raised after app.exec() returns
            errors.append(exc)
        finally:
            QTimer.singleShot(0, qapp.quit)

    def _on_ready(window, qapp) -> None:
        QTimer.singleShot(0, lambda: _drive_after_loop_starts(window, qapp))

    exit_code = client_app.main(
        (["--mock"] if mock else []) + ["--socket", daemon_thread.socket_path], on_window_ready=_on_ready
    )
    if errors:
        raise errors[0]
    return exit_code


@pytest.fixture
def app_harness(qtbot, daemon_thread):
    """Run the real app on the Qt thread; inspect it inside its ready hook."""
    class AppHarness:
        tray = None
        controller = None

        def start(self, drive):
            def inspect(window, qapp, qtbot):
                self.tray = client_app._tray
                self.controller = client_app._controller
                drive(window, qapp, qtbot)

            return _run_app_and_collect(qtbot, daemon_thread, inspect)

    return AppHarness()


def test_app_constructs_one_tray_and_one_controller(app_harness, monkeypatch):
    monkeypatch.setattr(
        client_app,
        "TrayController",
        lambda: TrayController(icon_factory=lambda: QIcon(), tray_available=True),
    )

    def drive(window, qapp, qtbot):
        assert app_harness.tray.start_count == 1
        assert app_harness.controller.start_count == 1
        window.close()
        assert window.isHidden()
        assert app_harness.tray.is_running is True

    assert app_harness.start(drive) == 0
    assert app_harness.tray.is_running is False
    assert app_harness.controller.is_running is False


def test_app_teardown_releases_its_qt_objects(app_harness, monkeypatch):
    monkeypatch.setattr(
        client_app,
        "TrayController",
        lambda: TrayController(icon_factory=lambda: QIcon(), tray_available=True),
    )
    owned = {}

    def drive(window, _qapp, _qtbot):
        owned["window"] = window
        owned["menu"] = app_harness.tray.menu
        owned["icon"] = app_harness.tray._tray
        assert owned["menu"] is not None
        assert owned["icon"] is not None

    assert app_harness.start(drive) == 0
    assert not isValid(owned["window"])
    assert not isValid(owned["menu"])
    assert not isValid(owned["icon"])
    qapp = QApplication.instance()
    assert qapp is not None
    assert getattr(qapp, "tray", None) is None
    assert getattr(qapp, "controller", None) is None


def test_return_to_stock_routes_through_controller(app_harness):
    def drive(window, qapp, qtbot):
        qtbot.waitUntil(lambda: window.connection_label.text() == "connected", timeout=10000)
        qtbot.waitUntil(lambda: window._current_gpu is not None, timeout=5000)
        qtbot.waitUntil(lambda: bool(window.profiles_page._profiles), timeout=5000)
        gpu = window._current_gpu
        limits = window._bridge.call_sync("get_limits", {"gpu": gpu})
        default_cap = limits["power_cap_w"]["default"]
        changed_cap = limits["power_cap_w"]["min"]
        if changed_cap == default_cap:
            changed_cap = limits["power_cap_w"]["max"]
        window._bridge.call_sync("set_power_cap", {"gpu": gpu, "watts": changed_cap})
        before = window._bridge.call_sync("get_state", {"gpu": gpu})
        assert before["stock"] is False
        app_harness.tray.return_to_stock_action.trigger()
        assert app_harness.controller.requests == [("idle", "Stock")]
        assert app_harness.controller.controller.snapshot.confirmed_profile == "Stock"
        after = window._bridge.call_sync("get_state", {"gpu": gpu})
        assert after["stock"] is True
        assert after["power_cap_w"] == default_cap
        assert window.mode_label.text() == "Mode: idle"
        assert window.mode_receipt_label.text() == "Profile: Stock (confirmed)"

    assert app_harness.start(drive) == 0


def test_mode_action_applies_a_real_builtin_profile(app_harness):
    def drive(window, qapp, qtbot):
        qtbot.waitUntil(lambda: window.connection_label.text() == "connected", timeout=10000)
        qtbot.waitUntil(lambda: window._current_gpu is not None, timeout=5000)
        qtbot.waitUntil(lambda: bool(window.profiles_page._profiles), timeout=5000)
        app_harness.tray.mode_action("gaming-active").trigger()
        snapshot = app_harness.controller.controller.snapshot
        assert app_harness.controller.requests == [("gaming-active", "Performance")]
        assert snapshot.confirmed_profile == "Performance"
        assert window.mode_label.text() == "Mode: gaming-active"
        assert window.mode_receipt_label.text() == "Profile: Performance (confirmed)"

    assert app_harness.start(drive) == 0


def test_desktop_poll_applies_observed_mode_once(app_harness, monkeypatch):
    class Provider:
        def gather(self):
            return ApplicationEvidence(source="window", reason="test")

    monkeypatch.setattr(client_app, "select_provider", lambda _env: Provider(), raising=False)
    monkeypatch.setattr(
        client_app,
        "evidence_from_application",
        lambda _app, at: WorkloadEvidence(inference_active=True, complete=True, observed_at=at),
        raising=False,
    )

    def drive(window, qapp, qtbot):
        qtbot.waitUntil(lambda: window.connection_label.text() == "connected", timeout=10000)
        qtbot.waitUntil(lambda: window._current_gpu is not None, timeout=5000)
        applies = []
        applier = app_harness.controller.applier
        original_apply = applier.apply

        def count_apply(profile):
            applies.append(profile)
            return original_apply(profile)

        monkeypatch.setattr(applier, "apply", count_apply)
        client_app._poll_mode()
        client_app._poll_mode()
        snapshot = app_harness.controller.controller.snapshot
        assert snapshot.mode == "inference-active"
        assert snapshot.confirmed_profile == "Efficiency"
        assert applies == ["Efficiency"]
        assert window.mode_label.text() == "Mode: inference-active"

    assert app_harness.start(drive) == 0


def test_desktop_handoff_seeds_live_profile_without_duplicate_apply(qtbot, daemon_thread, tmp_path, monkeypatch):
    config_path = tmp_path / "controller.json"
    lease_path = tmp_path / "controller.lock"
    monkeypatch.setattr(client_app, "default_config_path", lambda: config_path)
    monkeypatch.setattr(controller_service, "default_lease_path", lambda: lease_path)

    class Provider:
        def gather(self):
            return ApplicationEvidence(source="window", reason="test")

    monkeypatch.setattr(client_app, "select_provider", lambda _env: Provider())
    monkeypatch.setattr(
        client_app,
        "evidence_from_application",
        lambda _app, at: WorkloadEvidence(inference_active=True, complete=True, observed_at=at),
    )
    applies = []
    original_apply = client_app.DaemonApplier.apply

    def count_apply(self, profile):
        applies.append(profile)
        return original_apply(self, profile)

    monkeypatch.setattr(client_app.DaemonApplier, "apply", count_apply)

    def drive(window, _qapp, qtbot):
        qtbot.waitUntil(lambda: window.connection_label.text() == "connected", timeout=10000)
        qtbot.waitUntil(lambda: window._current_gpu is not None, timeout=5000)
        client_app._poll_mode()
        assert client_app._controller.controller.snapshot.confirmed_profile == "Efficiency"

    assert _run_app_and_collect(qtbot, daemon_thread, drive, mock=False) == 0
    assert config_path.is_file()
    assert _run_app_and_collect(qtbot, daemon_thread, drive, mock=False) == 0
    assert applies == ["Efficiency"]


def test_desktop_readback_failure_blocks_mode_apply(app_harness, monkeypatch):
    from shared.protocol import JsonRpcError

    def drive(window, _qapp, qtbot):
        qtbot.waitUntil(lambda: window.connection_label.text() == "connected", timeout=10000)
        qtbot.waitUntil(lambda: window._current_gpu is not None, timeout=5000)
        applier = app_harness.controller.applier
        monkeypatch.setattr(
            applier,
            "confirmed_profile_from_readback",
            lambda: (_ for _ in ()).throw(JsonRpcError(1007, "readback unavailable")),
        )
        app_harness.tray.mode_action("gaming-active").trigger()
        assert app_harness.controller.requests == []
        assert client_app._controller_seeded is False

    assert app_harness.start(drive) == 0


def test_gpu_capability_reason_keeps_supported_telemetry_active(app_harness):
    def drive(window, _qapp, qtbot):
        qtbot.waitUntil(lambda: window.connection_label.text() == "connected", timeout=10000)
        qtbot.waitUntil(lambda: bool(window._known_gpus), timeout=5000)
        gpu = window._known_gpus[0].to_dict()
        gpu["capabilities"] = {
            "telemetry": {"supported": True, "reason": None},
            "fan": {"supported": False, "reason": "ADLX.dll cannot tune fan"},
        }
        window._on_gpus_result([gpu])
        assert "fan" in window.capability_label.text().lower()
        assert "ADLX.dll" in window.capability_label.toolTip()
        assert not window.fan_page.isEnabled()
        assert window.telemetry_hud.isEnabled()

        gpu["capabilities"]["fan"] = {"supported": True, "reason": None}
        window._on_gpus_result([gpu])
        assert window.fan_page.isEnabled()

    assert app_harness.start(drive) == 0


def test_windows_daemon_shows_beta_badge(app_harness):
    def drive(window, _qapp, qtbot):
        qtbot.waitUntil(lambda: window.connection_label.text() == "connected", timeout=10000)
        info = SimpleNamespace(platform="windows", pid=123, version="1.0.0", driver="ADLX")
        window._on_connected(info)
        assert window.beta_label.isVisible()
        info.platform = "linux"
        window._on_connected(info)
        assert not window.beta_label.isVisible()

    assert app_harness.start(drive) == 0


def test_empty_gpu_list_shows_driver_binding_failure(app_harness, daemon_thread):
    daemon_thread.driver.list_gpus = lambda: []
    daemon_thread.driver.binding_capability = lambda: SimpleNamespace(
        supported=False, reason="amdadlx64.dll missing"
    )

    def drive(window, _qapp, qtbot):
        qtbot.waitUntil(lambda: window.connection_label.text() == "connected", timeout=10000)
        qtbot.waitUntil(
            lambda: "amdadlx64.dll missing" in window.capability_label.text(), timeout=5000
        )
        assert "amdadlx64.dll missing" in window.gpu_combo.toolTip()
        assert window.gpu_combo.count() == 0
        assert not window.fan_page.isEnabled()
        assert "amdadlx64.dll missing" in window.capability_label.accessibleDescription()

    assert app_harness.start(drive) == 0


def test_mode_status_preserves_selected_gpu_name(app_harness):
    def drive(window, qapp, qtbot):
        qtbot.waitUntil(lambda: window.connection_label.text() == "connected", timeout=10000)
        qtbot.waitUntil(lambda: window.gpu_combo.count() > 0, timeout=5000)
        window.resize(960, 720)
        for mode in ("conflict", "degraded"):
            window.update_mode_status(mode, "Performance")
            qapp.processEvents()
            assert "Performance" in window.mode_receipt_label.text()
            gpu_text = window.gpu_combo.currentText()
            assert window.gpu_combo.width() >= window.gpu_combo.fontMetrics().horizontalAdvance(gpu_text) + 28

    assert app_harness.start(drive) == 0


def test_mock_desktop_does_not_stop_service_when_lease_is_held(tmp_path, monkeypatch):
    path = tmp_path / "controller.lock"
    monkeypatch.setattr(controller_service, "default_lease_path", lambda: path)
    calls = []
    monkeypatch.setattr(client_app, "_systemctl_user", lambda *args: calls.append(args) or True)
    first = controller_service.ControllerLease.acquire(path)
    try:
        assert client_app._acquire_desktop_lease(mock=True) is None
        assert calls == []
    finally:
        first.release()


def test_desktop_handoff_restores_active_user_service(tmp_path, monkeypatch):
    path = tmp_path / "controller.lock"
    monkeypatch.setattr(controller_service, "default_lease_path", lambda: path)
    first = controller_service.ControllerLease.acquire(path)
    calls = []

    def systemctl(*args):
        calls.append(args)
        if args == ("stop",):
            first.release()
        return True

    monkeypatch.setattr(client_app, "_systemctl_user", systemctl)
    lease = client_app._acquire_desktop_lease(mock=False)
    assert lease is not None and lease.acquired
    assert calls == [("is-active", "--quiet"), ("stop",)]
    client_app._lease = lease
    client_app._release_desktop_lease()
    assert not lease.acquired
    assert calls[-1] == ("start",)


def test_desktop_waits_for_lease_after_systemctl_stop_times_out(tmp_path, monkeypatch):
    path = tmp_path / "controller.lock"
    monkeypatch.setattr(controller_service, "default_lease_path", lambda: path)
    first = controller_service.ControllerLease.acquire(path)
    calls = []

    def systemctl(*args):
        calls.append(args)
        if args == ("stop",):
            first.release()
            return False  # systemctl client timed out, but stop completed
        return True

    monkeypatch.setattr(client_app, "_systemctl_user", systemctl)
    lease = client_app._acquire_desktop_lease(mock=False)
    assert lease is not None and lease.acquired
    client_app._lease = lease
    client_app._release_desktop_lease()
    assert calls[-1] == ("start",)


def test_desktop_retries_lease_when_service_goes_inactive_during_check(tmp_path, monkeypatch):
    path = tmp_path / "controller.lock"
    monkeypatch.setattr(controller_service, "default_lease_path", lambda: path)
    monkeypatch.setattr(client_app, "_resume_user_service", False)
    first = controller_service.ControllerLease.acquire(path)
    calls = []

    def systemctl(*args):
        calls.append(args)
        if args == ("is-active", "--quiet"):
            first.release()  # Service exits between lock contention and status check.
            return False
        return True

    monkeypatch.setattr(client_app, "_systemctl_user", systemctl)
    try:
        lease = client_app._acquire_desktop_lease(mock=False)
        assert lease is not None and lease.acquired
        client_app._lease = lease
        client_app._release_desktop_lease()
        assert calls == [("is-active", "--quiet")]
    finally:
        first.release()
        if client_app._lease is not None:
            client_app._release_desktop_lease()


def test_desktop_stays_read_only_after_bounded_inactive_owner_wait(tmp_path, monkeypatch):
    path = tmp_path / "controller.lock"
    monkeypatch.setattr(controller_service, "default_lease_path", lambda: path)
    monkeypatch.setattr(client_app, "_resume_user_service", False)
    monkeypatch.setattr(client_app, "LEASE_HANDOFF_WAIT_S", 0.06)
    calls = []
    monkeypatch.setattr(client_app, "_systemctl_user", lambda *args: calls.append(args) or False)
    first = controller_service.ControllerLease.acquire(path)
    try:
        assert client_app._acquire_desktop_lease(mock=False) is None
        assert first.acquired
        assert calls == [("is-active", "--quiet")]
        assert client_app._resume_user_service is False
    finally:
        first.release()


def test_desktop_stops_service_that_becomes_active_during_retry(tmp_path, monkeypatch):
    path = tmp_path / "controller.lock"
    monkeypatch.setattr(controller_service, "default_lease_path", lambda: path)
    monkeypatch.setattr(client_app, "_resume_user_service", False)
    first = controller_service.ControllerLease.acquire(path)
    calls = []

    def systemctl(*args):
        calls.append(args)
        if args == ("is-active", "--quiet"):
            return calls.count(args) > 1
        if args == ("stop",):
            first.release()
        return True

    monkeypatch.setattr(client_app, "_systemctl_user", systemctl)
    try:
        lease = client_app._acquire_desktop_lease(mock=False)
        assert lease is not None and lease.acquired
        client_app._lease = lease
        client_app._release_desktop_lease()
        assert calls == [
            ("is-active", "--quiet"),
            ("is-active", "--quiet"),
            ("stop",),
            ("start",),
        ]
    finally:
        first.release()
        if client_app._lease is not None:
            client_app._release_desktop_lease()


def test_startup_failure_closes_bridge_and_releases_lease(daemon_thread, monkeypatch):
    import pytest

    created = []
    original_bridge = client_app.IpcBridge

    def make_bridge(endpoint):
        bridge = original_bridge(endpoint)
        created.append(bridge)
        return bridge

    monkeypatch.setattr(client_app, "IpcBridge", make_bridge)

    def fail_before_event_loop(_window, _app):
        raise RuntimeError("startup hook failed")

    try:
        with pytest.raises(RuntimeError, match="startup hook failed"):
            client_app.main(
                ["--mock", "--socket", daemon_thread.socket_path],
                on_window_ready=fail_before_event_loop,
            )
        assert created and created[0]._thread.isRunning() is False
        assert client_app._controller.is_running is False
        assert client_app._tray.is_running is False
        assert client_app._lease is None
    finally:
        if created and created[0]._thread.isRunning():
            created[0].close()
        if client_app._lease is not None:
            client_app._release_desktop_lease()


def test_acceptance_selftest_reports_connected_controller_and_tray(daemon_thread, tmp_path, monkeypatch):
    import json

    report = tmp_path / "selftest.json"
    monkeypatch.setenv("RADEONTUNE_ACCEPTANCE_SELFTEST_REPORT", str(report))
    monkeypatch.setenv("RADEONTUNE_ACCEPTANCE_SELFTEST_NONCE", "test-nonce")
    monkeypatch.setattr(client_app, "SELFTEST_DURATION_MS", 1000)
    assert client_app.main(["--mock", "--socket", daemon_thread.socket_path, "--selftest"]) == 0
    data = json.loads(report.read_text())
    assert data["passed"] is True
    assert data["nonce"] == "test-nonce"
    assert data["connected"] is True
    assert data["gpu"] in daemon_thread.gpu_ids
    assert data["tray_started"] is True
    assert data["controller_started"] is True
    assert data["controller_owns_lease"] is True


def test_selftest_requires_report_contract(daemon_thread, monkeypatch):
    monkeypatch.delenv("RADEONTUNE_ACCEPTANCE_SELFTEST_REPORT", raising=False)
    monkeypatch.delenv("RADEONTUNE_ACCEPTANCE_SELFTEST_NONCE", raising=False)
    assert client_app.main(["--mock", "--socket", daemon_thread.socket_path, "--selftest"]) != 0


def test_selftest_owns_private_mock_child_and_reaps_it(tmp_path, monkeypatch):
    import json

    report = tmp_path / "selftest.json"
    monkeypatch.setenv("RADEONTUNE_ACCEPTANCE_SELFTEST_REPORT", str(report))
    monkeypatch.setenv("RADEONTUNE_ACCEPTANCE_SELFTEST_NONCE", "owned-child")
    monkeypatch.setattr(client_app, "SELFTEST_DURATION_MS", 1500)
    assert client_app.main(["--mock", "--selftest"]) == 0
    data = json.loads(report.read_text())
    assert data["passed"] is True
    assert data["mock_child_pid"] > 0
    with pytest.raises(ProcessLookupError):
        os.kill(data["mock_child_pid"], 0)


def test_selftest_fails_when_sibling_mock_daemon_exits(tmp_path, monkeypatch):
    import json
    import sys

    report = tmp_path / "selftest.json"
    monkeypatch.setenv("RADEONTUNE_ACCEPTANCE_SELFTEST_REPORT", str(report))
    monkeypatch.setenv("RADEONTUNE_ACCEPTANCE_SELFTEST_NONCE", "broken-child")
    monkeypatch.setattr(client_app, "SELFTEST_DURATION_MS", 250)
    monkeypatch.setattr(client_app, "_tunerd_launch_argv", lambda mock: [sys.executable, "-c", "import sys; sys.exit(42)"])
    assert client_app.main(["--mock", "--selftest"]) != 0
    data = json.loads(report.read_text())
    assert data["passed"] is False
    assert data["connected"] is False
    assert data["mock_child_exit_code"] == 42


def test_frozen_selftest_fails_when_sibling_is_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("RADEONTUNE_ACCEPTANCE_SELFTEST_REPORT", str(tmp_path / "report.json"))
    monkeypatch.setenv("RADEONTUNE_ACCEPTANCE_SELFTEST_NONCE", "missing-sibling")
    monkeypatch.setattr(client_app.sys, "frozen", True, raising=False)
    monkeypatch.setattr(client_app, "_frozen_tunerd_path", lambda: None)
    assert client_app.main(["--mock", "--selftest"]) == 2
    assert not (tmp_path / "report.json").exists()


def test_full_app_offscreen(qtbot, daemon_thread):
    os.makedirs(SCREENSHOT_DIR, exist_ok=True)
    gpu = daemon_thread.gpu_ids[0]
    daemon_thread.driver.set_test_load_override(gpu, 55.0)

    def _drive(window, qapp, qtbot):
        # -- connect ---------------------------------------------------
        qtbot.waitUntil(lambda: window.connection_label.text() == "connected", timeout=10000)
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

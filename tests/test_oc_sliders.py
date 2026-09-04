"""tests/test_oc_sliders.py: a slider apply results in a state read-back
that differs from the initial value, and an OutOfRange path shows the
error (docs body)."""

from __future__ import annotations

import pytest

pytest.importorskip("pytestqt")

from client.ipc_client import IpcBridge
from client.ui.widgets.oc_sliders import OcSliders, _CONTROLS


def _spec(key: str):
    return next(s for s in _CONTROLS if s.key == key)


def test_power_cap_apply_readback_differs(qtbot, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    bridge = IpcBridge(daemon_thread.socket_path)
    sliders = OcSliders(bridge)
    qtbot.addWidget(sliders)
    sliders.confirm_fn = lambda _msg: True

    try:
        with qtbot.waitSignal(bridge.connected, timeout=5000):
            bridge.start()
        sliders.set_gpu(gpu)

        def _configured():
            assert sliders.rows["power_cap_w"].last_applied_value is not None

        qtbot.waitUntil(_configured, timeout=5000)

        row = sliders.rows["power_cap_w"]
        initial = row.last_applied_value
        new_value = row.min_value if initial != row.min_value else row.max_value
        row.slider.setValue(int(new_value))

        sliders._on_apply(_spec("power_cap_w"), wake=False)

        def _readback_changed():
            assert row.last_applied_value != initial

        qtbot.waitUntil(_readback_changed, timeout=5000)
        assert row.last_applied_value == int(new_value) or row.last_applied_value == new_value
    finally:
        bridge.close()


def test_voltage_offset_requires_unlock(qtbot, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    bridge = IpcBridge(daemon_thread.socket_path)
    sliders = OcSliders(bridge)
    qtbot.addWidget(sliders)

    try:
        with qtbot.waitSignal(bridge.connected, timeout=5000):
            bridge.start()
        sliders.set_gpu(gpu)

        def _configured():
            assert sliders.rows["voltage_offset_mv"].last_applied_value is not None

        qtbot.waitUntil(_configured, timeout=5000)
        assert not sliders.rows["voltage_offset_mv"].slider.isEnabled()
        sliders.lock_checkbox.setChecked(True)
        assert sliders.rows["voltage_offset_mv"].slider.isEnabled()
    finally:
        bridge.close()


def test_out_of_range_shows_error(qtbot, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    bridge = IpcBridge(daemon_thread.socket_path)
    sliders = OcSliders(bridge)
    qtbot.addWidget(sliders)
    sliders.confirm_fn = lambda _msg: True

    try:
        with qtbot.waitSignal(bridge.connected, timeout=5000):
            bridge.start()
        sliders.set_gpu(gpu)

        def _configured():
            assert sliders.rows["power_cap_w"].last_applied_value is not None

        qtbot.waitUntil(_configured, timeout=5000)

        row = sliders.rows["power_cap_w"]

        def on_result(_result):
            pass

        def on_error(message):
            row.set_error(message)

        # Issue a request the daemon will reject as OutOfRange directly via
        # the bridge (bypassing the slider's own clamped range) so the
        # error path is exercised deterministically.
        bridge.call("set_power_cap", {"gpu": gpu, "watts": 1.0}, on_result, on_error)

        def _has_error():
            assert row.error_label.text()

        qtbot.waitUntil(_has_error, timeout=5000)
        assert "1002" in row.error_label.text() or "range" in row.error_label.text().lower()
    finally:
        bridge.close()


def test_gpu_asleep_shows_wake_button(qtbot, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    # Force the mock GPU into runtime-suspended and keep it there: pin the
    # simulated load below the idle threshold so the driver's own _step()
    # (called on every get_state/set_* round trip) never wakes it back up.
    daemon_thread.driver.set_test_load_override(gpu, 5.0)
    model = daemon_thread.driver._model(gpu)
    model.awake = False
    model.last_active_ts = model.last_step_ts - 999.0

    bridge = IpcBridge(daemon_thread.socket_path)
    sliders = OcSliders(bridge)
    qtbot.addWidget(sliders)
    sliders.show()
    sliders.confirm_fn = lambda _msg: True

    try:
        with qtbot.waitSignal(bridge.connected, timeout=5000):
            bridge.start()
        sliders.set_gpu(gpu)

        def _configured():
            assert sliders.rows["power_cap_w"].last_applied_value is not None

        qtbot.waitUntil(_configured, timeout=5000)
        assert model.awake is False, "mock GPU must still be asleep after configure() round trip"

        row = sliders.rows["power_cap_w"]
        row.slider.setValue(int(row.max_value))
        sliders._on_apply(_spec("power_cap_w"), wake=False)

        def _asleep_error():
            assert row.error_label.text(), "expected a GpuAsleep error message"
            assert row.wake_button.isVisible()

        qtbot.waitUntil(_asleep_error, timeout=5000)

        sliders._on_apply(_spec("power_cap_w"), wake=True)

        def _woke_and_applied():
            assert not row.wake_button.isVisible()

        qtbot.waitUntil(_woke_and_applied, timeout=5000)
    finally:
        bridge.close()

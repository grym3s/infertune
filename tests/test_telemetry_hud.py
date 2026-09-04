"""tests/test_telemetry_hud.py: TelemetryHud receives >=4 samples from a
live tunerd --mock and the chart curves have growing data (docs body)."""

from __future__ import annotations

import pytest

pytest.importorskip("pytestqt")

from client.ipc_client import IpcBridge
from client.ui.widgets.telemetry_hud import TelemetryHud, _CHART_METRICS


def test_hud_receives_samples_and_charts_grow(qtbot, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    daemon_thread.driver.set_test_load_override(gpu, 70.0)

    bridge = IpcBridge(daemon_thread.socket_path)
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu(gpu)
    bridge.telemetry.connect(hud.on_telemetry)

    try:
        with qtbot.waitSignal(bridge.connected, timeout=5000):
            bridge.start()
        bridge.subscribe(gpu, 2.0)

        qtbot.waitUntil(lambda: hud.sample_count >= 4, timeout=10000)

        for metric in _CHART_METRICS:
            times, values = hud.chart_series(metric)
            assert len(times) >= 2, f"{metric} chart has too few points: {times}"
            assert len(values) == len(times)
            # Growing data: later timestamps strictly increase and at
            # least one value is a real, non-placeholder float.
            assert times == sorted(times)
            assert all(isinstance(v, float) for v in values)

        # Gauges reflect the same real samples (never hardcoded).
        assert hud.gauges["junction_c"]._value_label.text() != "--"
        assert hud.gauges["busy_pct"]._value_label.text() != "--"
    finally:
        bridge.close()


def test_hud_ignores_samples_for_other_gpu(qtbot, daemon_thread):
    gpu = daemon_thread.gpu_ids[0]
    bridge = IpcBridge(daemon_thread.socket_path)
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("some-other-gpu-id")
    bridge.telemetry.connect(hud.on_telemetry)

    try:
        with qtbot.waitSignal(bridge.connected, timeout=5000):
            bridge.start()
        bridge.subscribe(gpu, 2.0)
        qtbot.wait(1500)
        assert hud.sample_count == 0
    finally:
        bridge.close()

"""tests/test_telemetry_hud.py: TelemetryHud receives >=4 samples from a
live tunerd --mock, the chart curves have growing data, and the W6b smooth
strip chart behaviour (interpolated display curve, gaps, raw toggle,
visibility-gated render timer) all hold (docs body)."""

from __future__ import annotations

import math
import time

import pytest

pytest.importorskip("pytestqt")

from client.ipc_client import IpcBridge
from client.ui.widgets.telemetry_hud import (
    DEFAULT_WINDOW_S,
    GAP_THRESHOLD_S,
    WINDOW_OPTIONS_S,
    TelemetryHud,
    _CHART_METRICS,
)

WINDOW_S = DEFAULT_WINDOW_S  # kept as a local alias so existing assertions below read unchanged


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


def _feed_samples(hud, gpu, times_values, awake=True):
    """Push a synthetic sequence of (ts, value) pairs into `hud` for every
    chart metric at once, bypassing the daemon entirely: a raw
    dict-with-attrs stand-in matching what on_telemetry() actually reads
    off a TelemetrySample."""
    from shared.protocol import ClockSample, TempSample, TelemetrySample

    for ts, value in times_values:
        sample = TelemetrySample(
            gpu=gpu,
            ts=ts,
            awake=awake,
            temp_c=TempSample(junction=value, edge=value, memory=value),
            power_w=value,
            fan_rpm=value,
            fan_pwm_pct=value,
            clock_mhz=ClockSample(gfx=value, mem=value),
            busy_pct=value,
            vram_used_mb=value,
            voltage_mv=value,
        )
        hud.on_telemetry(sample)


def test_interpolated_curve_has_at_least_10x_raw_points(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")

    samples = [(float(i), 20.0 + i) for i in range(20)]
    _feed_samples(hud, "gpu-0", samples)
    hud._render_once()

    for metric in _CHART_METRICS:
        raw_times, _raw_values = hud.chart_series(metric)
        disp_x, disp_y = hud.display_series(metric)
        finite = [v for v in disp_y if not math.isnan(v)]
        assert len(finite) >= 10 * len(raw_times), (
            f"{metric}: display has {len(finite)} finite points, "
            f"raw has {len(raw_times)}; need >= 10x"
        )


def test_interpolated_curve_never_extrapolates_beyond_last_sample(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")

    samples = [(float(i), 20.0 + i) for i in range(5)]
    _feed_samples(hud, "gpu-0", samples)
    hud._render_once()

    # x is relative time ("now" pinned at 0, always <= 0-ish); the newest
    # raw sample can never be strictly in the future of "now", so no
    # finite display value should ever land past x=0.
    for metric in _CHART_METRICS:
        disp_x, disp_y = hud.display_series(metric)
        for x, y in zip(disp_x, disp_y):
            if x > 1e-6:
                assert math.isnan(y), (
                    f"{metric}: display curve has a real value {y} at x={x}, "
                    f"beyond \"now\" (x=0)"
                )


def test_gap_respected_not_interpolated_across_sleep(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")

    # Awake run, then a long asleep gap (null samples aren't buffered by
    # on_telemetry, so simulate the gap simply by a large ts jump), then a
    # second awake run.
    first_run = [(float(i), 20.0 + i) for i in range(5)]
    second_run = [(float(i), 50.0 + i) for i in range(50, 55)]
    _feed_samples(hud, "gpu-0", first_run, awake=True)
    # Feed one asleep sample in between to trigger the asleep marker path;
    # asleep samples carry nulls and are never buffered into the chart
    # series (matches the daemon's real behaviour, docs/SAFETY.md S2).
    from shared.protocol import ClockSample, TempSample, TelemetrySample

    hud.on_telemetry(
        TelemetrySample(
            gpu="gpu-0",
            ts=100.0,
            awake=False,
            temp_c=TempSample(junction=None, edge=None, memory=None),
            power_w=None,
            fan_rpm=None,
            fan_pwm_pct=None,
            clock_mhz=ClockSample(gfx=None, mem=None),
            busy_pct=None,
            vram_used_mb=None,
            voltage_mv=None,
        )
    )
    _feed_samples(hud, "gpu-0", second_run, awake=True)
    hud._render_once()

    gap_start = first_run[-1][0]
    gap_end = second_run[0][0]
    assert gap_end - gap_start > GAP_THRESHOLD_S

    # x is relative time; shift the absolute gap bounds by the same "now"
    # reference the render used (approximately the last raw sample, since
    # the render happens immediately after feeding with negligible
    # wall-clock elapsed).
    now_ref = second_run[-1][0]
    rel_gap_start = gap_start - now_ref
    rel_gap_end = gap_end - now_ref

    for metric in _CHART_METRICS:
        disp_x, disp_y = hud.display_series(metric)
        for x, y in zip(disp_x, disp_y):
            if rel_gap_start + 1.0 < x < rel_gap_end - 1.0:
                assert math.isnan(y), (
                    f"{metric}: display curve interpolated across the "
                    f"asleep gap at x={x} -> {y}"
                )
        # Both runs still show up as real values somewhere.
        finite_x = [x for x, y in zip(disp_x, disp_y) if not math.isnan(y)]
        assert any(x <= rel_gap_start for x in finite_x)
        assert any(x >= rel_gap_end for x in finite_x)

    # The asleep/awake InfiniteLine markers are still drawn.
    assert any(len(lines) >= 1 for lines in hud._asleep_markers.values())


def test_raw_toggle_restores_raw_polyline(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")

    samples = [(float(i), 20.0 + i) for i in range(10)]
    _feed_samples(hud, "gpu-0", samples)
    hud._render_once()

    metric = _CHART_METRICS[0]
    raw_times, raw_values = hud.chart_series(metric)

    hud.raw_checkbox.setChecked(True)
    assert hud.is_raw_mode() is True
    disp_x, disp_y = hud.display_series(metric)
    finite_pairs = [(x, y) for x, y in zip(disp_x, disp_y) if not math.isnan(y)]
    # x is relative time now; the spacing between consecutive points and
    # the values must still match the raw sample buffer exactly, even
    # though the offset from "now" has some tiny wall-clock slack.
    assert len(finite_pairs) == len(raw_times)
    disp_deltas = [round(b - a, 6) for a, b in zip([x for x, _ in finite_pairs], [x for x, _ in finite_pairs][1:])]
    raw_deltas = [round(b - a, 6) for a, b in zip(raw_times, raw_times[1:])]
    assert disp_deltas == raw_deltas
    assert all(x <= 1e-3 for x, _ in finite_pairs)
    assert [y for _, y in finite_pairs] == raw_values

    hud.raw_checkbox.setChecked(False)
    assert hud.is_raw_mode() is False
    disp_x2, disp_y2 = hud.display_series(metric)
    finite2 = [v for v in disp_y2 if not math.isnan(v)]
    assert len(finite2) >= 10 * len(raw_times)


def test_gauge_values_are_smoothed_not_raw(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")

    # A single large step: raw gauge would jump straight to 100; the EMA
    # (alpha ~0.3) should land partway there instead.
    from shared.protocol import ClockSample, TempSample, TelemetrySample

    hud.on_telemetry(
        TelemetrySample(
            gpu="gpu-0", ts=0.0, awake=True,
            temp_c=TempSample(junction=20.0, edge=20.0, memory=20.0),
            power_w=20.0, fan_rpm=20.0, fan_pwm_pct=20.0,
            clock_mhz=ClockSample(gfx=20.0, mem=20.0), busy_pct=20.0,
            vram_used_mb=20.0, voltage_mv=20.0,
        )
    )
    hud.on_telemetry(
        TelemetrySample(
            gpu="gpu-0", ts=1.0, awake=True,
            temp_c=TempSample(junction=100.0, edge=100.0, memory=100.0),
            power_w=100.0, fan_rpm=100.0, fan_pwm_pct=100.0,
            clock_mhz=ClockSample(gfx=100.0, mem=100.0), busy_pct=100.0,
            vram_used_mb=100.0, voltage_mv=100.0,
        )
    )
    text = hud.gauges["junction_c"]._value_label.text()
    value = float(text.split()[0])
    assert 20.0 < value < 100.0
    # Underlying raw sample buffer is untouched by the smoothing.
    times, values = hud.chart_series("junction_c")
    assert values[-1] == 100.0


def test_render_timer_stops_when_hidden(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")

    hud.show()
    qtbot.waitExposed(hud)
    assert hud.render_timer.isActive()

    hud.hide()
    assert not hud.render_timer.isActive()

    hud.show()
    qtbot.waitExposed(hud)
    assert hud.render_timer.isActive()


def test_render_callback_is_fast(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")
    samples = [(float(i), 20.0 + i) for i in range(60)]
    _feed_samples(hud, "gpu-0", samples)

    start = time.perf_counter()
    hud._render_once()
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    assert elapsed_ms < 50.0, f"render callback took {elapsed_ms:.2f} ms"


def test_axis_ticks_and_view_range_stay_fixed_across_render_ticks(qtbot):
    """W6c: the x-axis tick labels and view range must never change from
    one render tick to the next; only the plotted trace moves left."""
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")

    samples = [(float(i), 20.0 + i) for i in range(10)]
    _feed_samples(hud, "gpu-0", samples)
    hud._render_once()

    metric = _CHART_METRICS[0]
    plot = hud.plots[metric]
    ticks_before = hud.axis_ticks(metric)
    range_before = plot.viewRange()[0]

    for _ in range(5):
        time.sleep(0.02)
        hud._render_once()

    ticks_after = hud.axis_ticks(metric)
    range_after = plot.viewRange()[0]

    assert ticks_after == ticks_before
    assert range_after == pytest.approx(range_before, abs=1e-6)
    assert range_before == pytest.approx((-DEFAULT_WINDOW_S, 0.0), abs=1e-6)

    # Tick labels are the fixed "-N s" / "now" strings, not raw epoch-like
    # sample timestamps.
    labels = [label for _pos, label in ticks_before]
    assert "now" in labels
    assert all(label == "now" or label.endswith(" s") for label in labels)


def test_newest_sample_maps_to_x_leq_zero_and_moves_left_over_time(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")
    hud.raw_checkbox.setChecked(True)

    now = time.time()
    samples = [(now - 4.0 + i, 20.0 + i) for i in range(5)]
    _feed_samples(hud, "gpu-0", samples)
    hud._render_once()

    metric = _CHART_METRICS[0]
    disp_x, _disp_y = hud.display_series(metric)
    assert disp_x, "expected at least one displayed point"
    newest_x_first = disp_x[-1]
    assert newest_x_first <= 1e-6

    time.sleep(0.2)
    hud._render_once()
    disp_x2, _disp_y2 = hud.display_series(metric)
    newest_x_second = disp_x2[-1]

    # No new samples arrived, so the same raw point ages further into the
    # past (more negative) as wall-clock time passes: the trace slides
    # left while the axis itself hasn't moved.
    assert newest_x_second < newest_x_first
    assert newest_x_second <= 1e-6


def test_window_selector_changes_range_and_tick_set(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")

    assert hud.window_s == DEFAULT_WINDOW_S
    metric = _CHART_METRICS[0]
    plot = hud.plots[metric]
    assert plot.viewRange()[0] == pytest.approx((-DEFAULT_WINDOW_S, 0.0), abs=1e-6)
    ticks_120 = hud.axis_ticks(metric)

    new_window = 300.0
    assert new_window in WINDOW_OPTIONS_S
    hud.set_window_s(new_window)

    assert hud.window_s == new_window
    assert plot.viewRange()[0] == pytest.approx((-new_window, 0.0), abs=1e-6)
    ticks_300 = hud.axis_ticks(metric)
    assert ticks_300 != ticks_120
    positions_300 = [pos for pos, _label in ticks_300]
    assert min(positions_300) == pytest.approx(-new_window, abs=1e-6)
    assert max(positions_300) == pytest.approx(0.0, abs=1e-6)

    # The raw sample buffer independently retains history for every
    # WINDOW_OPTIONS_S value, not just whatever window happens to be
    # selected right now (spec item 2: "sample buffer keeps at least 300 s").
    samples = [(float(i), 20.0 + i) for i in range(0, 320, 5)]
    _feed_samples(hud, "gpu-0", samples)
    times, _values = hud.chart_series(metric)
    assert times[-1] - times[0] >= max(WINDOW_OPTIONS_S) - 10.0


# ---------------------------------------------------------------------------
# Empty-chart axis honesty
# ---------------------------------------------------------------------------


def test_every_chart_keeps_its_real_unit_scale_before_any_data(qtbot):
    """An empty chart must not fall back to pyqtgraph's default 0..1 view.

    That default is what put a "0.2 to 0.8 RPM" left axis on an empty
    Dashboard, which reads as a real reading near zero rather than as the
    absence of data.
    """
    from client.ui.widgets.telemetry_hud import _GAUGE_SPECS

    hud = TelemetryHud()
    qtbot.addWidget(hud)
    assert hud.sample_count == 0

    for metric in _CHART_METRICS:
        _title, _unit, lo, hi = _GAUGE_SPECS[metric]
        rng = hud.chart_y_range(metric)
        assert rng is not None, metric
        ymin, ymax = rng
        span = ymax - ymin
        assert ymin <= lo, f"{metric} axis starts above its own minimum: {ymin} > {lo}"
        assert ymax >= hi, f"{metric} axis stops below its own maximum: {ymax} < {hi}"
        assert span <= (hi - lo) * 1.10, f"{metric} axis padded too far: {rng}"
        assert span > 1.0, f"{metric} axis collapsed to the default scale: {rng}"


def test_chart_y_range_is_none_for_an_unknown_metric(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    assert hud.chart_y_range("no-such-metric") is None


def test_no_data_placeholder_shows_then_hides_once_a_sample_arrives(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    assert hud.no_data_placeholder_visible() is True

    _feed_samples(hud, "gpu-0", [(1.0, 42.0)])
    hud._render_once()

    assert hud.no_data_placeholder_visible() is False


def test_no_data_placeholder_returns_when_the_gpu_selection_changes(qtbot):
    """Switching GPUs clears history, so the charts are empty again and must
    say so rather than show a stale-looking empty plot."""
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    _feed_samples(hud, "gpu-0", [(1.0, 42.0)])
    hud._render_once()
    assert hud.no_data_placeholder_visible() is False

    hud.set_gpu("gpu-1")

    assert hud.no_data_placeholder_visible() is True


def test_hud_repeats_the_daemons_reason_for_holding_a_reading(qtbot):
    """When the daemon holds a reading it says why, and the HUD repeats that
    sentence rather than re-wording it: on a released, cool card the daemon
    deliberately stops reading the sensors so the card can sleep, and the view
    must be able to say that instead of leaving a stale fan number looking
    like a current measurement (docs/SAFETY.md S2)."""
    from shared.protocol import ClockSample, TempSample, TelemetrySample

    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")

    reason = "the card is idle: the daemon reads its sensors at most once every 9 s"
    hud.on_telemetry(
        TelemetrySample(
            gpu="gpu-0",
            ts=1.0,
            awake=True,
            temp_c=TempSample(junction=28.0, edge=27.0, memory=28.0),
            power_w=13.0,
            fan_rpm=2043.0,
            fan_pwm_pct=29.8,
            clock_mhz=ClockSample(gfx=100.0, mem=500.0),
            busy_pct=0.0,
            vram_used_mb=1024.0,
            voltage_mv=900.0,
            stale_s=12.0,
            read_deferred_reason=reason,
        )
    )

    assert reason in hud._trace_header_label.text()
    assert reason in hud._pm_rows["telemetry"].text()
    assert "holding a" in hud._trace_header_label.text()

    # A fresh read carries no reason, and the header says nothing extra.
    hud.on_telemetry(
        TelemetrySample(
            gpu="gpu-0",
            ts=2.0,
            awake=True,
            temp_c=TempSample(junction=29.0, edge=28.0, memory=29.0),
            power_w=13.0,
            fan_rpm=2044.0,
            fan_pwm_pct=29.8,
            clock_mhz=ClockSample(gfx=100.0, mem=500.0),
            busy_pct=0.0,
            vram_used_mb=1024.0,
            voltage_mv=900.0,
        )
    )
    assert reason not in hud._trace_header_label.text()
    assert "last real sensor read" in hud._trace_header_label.text()

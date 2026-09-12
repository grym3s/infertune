"""TelemetryHud: live gauges + pyqtgraph strip charts for one GPU, fed by
`IpcBridge.telemetry` notifications (docs/ARCHITECTURE.md: gauges for
junction temp, power, fan rpm, gfx clock, busy%; strip charts with a
selectable rolling window; awake/asleep marker; every value comes from a
real `TelemetrySample`, never a hardcoded constant).

The UI thread never blocks: `on_telemetry()` is a plain slot invoked by Qt's
queued signal delivery from `IpcBridge`, so it only ever does O(1) label/
buffer updates (append to a deque, update a gauge label). Actual chart
rendering is decoupled onto a ~30 fps `QTimer` (W6b): the daemon only ever
emits samples at 0.5-2 Hz (docs/PROTOCOL.md), so redrawing the strip charts
straight off `on_telemetry()` made the trace visibly step every ~500 ms.
Instead the render timer re-evaluates a monotone-cubic interpolation of the
raw sample buffer onto a dense grid for the visible window, so the line
glides between samples. The raw sample buffer (`chart_series()`), tooltip
values, and test assertions are always the untouched raw data; only the
*displayed* curve and the gauge numbers are smoothed.

W6c: the x-axis is plotted in RELATIVE time (seconds before "now", always
<= 0) instead of the sample's absolute epoch-like timestamp. The view range
is pinned at [-window, 0] and the tick positions/labels are fixed via
`AxisItem.setTicks`; only the trace's data values move each render tick, so
the axis itself never appears to race. A header combo box lets the operator
pick the visible window (30/60/120/300 s, default 120); the raw sample
buffer always retains at least `BUFFER_S` seconds regardless of the
selected window, so switching to a wider window doesn't need new samples
before it fills in.
"""

from __future__ import annotations

import time
from collections import deque

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QEvent, Qt, QTimer, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QVBoxLayout,
    QWidget,
)

from client.ui.widgets.strip_chart_math import build_interp_grid, build_raw_gapped, ema_update
from shared.protocol import TelemetrySample

#: pyqtgraph antialiasing is a global config flag (W6b spec item 3); safe to
#: set at import time since the whole app only ever wants smooth lines.
pg.setConfigOptions(antialias=True)

#: `useOpenGL` is only ever turned on if PyOpenGL is actually importable
#: (W6b spec: "guard the import; default off"). Even then it stays off
#: unless a caller explicitly opts in via `TelemetryHud(use_opengl=True)`;
#: most boxes running this HUD don't have a GL-capable PyOpenGL install and
#: the software renderer is plenty fast at 30 fps for four small strips.
try:
    import OpenGL.GL as _OpenGL_GL  # noqa: F401

    HAS_OPENGL = True
except ImportError:
    HAS_OPENGL = False

#: Selectable strip-chart display windows, seconds (W6c spec item 2).
WINDOW_OPTIONS_S: tuple[float, ...] = (30.0, 60.0, 120.0, 300.0)

#: Default visible window (docs/ARCHITECTURE.md "120 s window").
DEFAULT_WINDOW_S = 120.0

#: The raw sample buffer always retains at least this much history so that
#: switching to a wider display window shows real back-history immediately
#: instead of needing to wait for new samples to accumulate (W6c spec item
#: 2: "the sample buffer keeps at least 300 s").
BUFFER_S = max(WINDOW_OPTIONS_S)

#: Render loop cadence (W6b spec: "~30 fps (configurable)").
DEFAULT_RENDER_FPS = 30

#: Points on the dense interpolation grid per second of visible window.
#: Fixed regardless of how many raw samples are currently buffered, so the
#: display curve is always densely sampled (spec: ">= 10x more points than
#: raw samples over the window"). The protocol's fastest allowed subscribe
#: rate is 2 Hz (docs/PROTOCOL.md); 12.5 points/s comfortably clears 10x
#: that (1500 points over the default 120 s window) while staying cheap for
#: numpy to evaluate every render tick, and scales with the selected window
#: so a 300 s view stays just as densely sampled as the 120 s default.
DISPLAY_POINTS_PER_S = 12.5

#: Floor on the interpolation grid size so tiny windows still render a
#: visibly smooth curve.
MIN_DISPLAY_POINTS = 200

#: A gap between two consecutive raw samples of a metric wider than this is
#: an awake/asleep transition, not a slow sample: never interpolate across
#: it (spec item 4). The protocol's slowest allowed subscribe rate is
#: 0.5 Hz (2 s period), so 3x that gives headroom over normal jitter while
#: still catching real sleep gaps quickly.
GAP_THRESHOLD_S = 3.0

#: Exponential smoothing factor for the *gauge* numbers only (spec item 2:
#: "light exponential smoothing (alpha ~0.3) for the gauge numbers only").
GAUGE_EMA_ALPHA = 0.3

#: (title, unit, min, max) for each gauge/chart metric. Ranges are display
#: scaling only (for the progress-bar gauges); the plotted/reported value is
#: always the raw sample field, never clamped or invented.
_GAUGE_SPECS = {
    "junction_c": ("Junction Temp", "\u00b0C", 20.0, 105.0),
    "power_w": ("Power", "W", 0.0, 400.0),
    "fan_rpm": ("Fan Speed", "RPM", 0.0, 4000.0),
    "gfx_mhz": ("GFX Clock", "MHz", 0.0, 3000.0),
    "busy_pct": ("GPU Busy", "%", 0.0, 100.0),
}

#: The four metrics charted as strip charts (docs body: "four ... strip
#: charts (temp, power, fan rpm, gfx clock)"; busy% is gauge-only).
_CHART_METRICS = ("junction_c", "power_w", "fan_rpm", "gfx_mhz")


def _build_ticks(window_s: float) -> list[tuple[float, str]]:
    """Fixed tick positions/labels for a relative-time x-axis spanning
    [-window_s, 0]: five evenly spaced ticks, "now" at 0 and "-N s"
    elsewhere (W6c spec item 1: "e.g. -120, -90, -60, -30, 0 for 120 s").
    """
    step = window_s / 4.0
    ticks: list[tuple[float, str]] = []
    for i in range(5):
        pos = -window_s + i * step
        if i == 4:
            pos = 0.0
        label = "now" if pos == 0.0 else f"{pos:.0f} s"
        ticks.append((pos, label))
    return ticks


class Gauge(QFrame):
    """One live readout: title, big monospace value, and a bounded progress
    bar as the visual gauge. Shows real formatted numbers only; "--" when a
    sample has not yet arrived or the field is null (asleep GPU)."""

    def __init__(self, title: str, unit: str, min_value: float, max_value: float, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("Panel")
        self._unit = unit
        self._min = min_value
        self._max = max_value

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        self._title_label = QLabel(title)
        self._title_label.setStyleSheet("color: #b7bcc7; font-weight: 600;")
        self._value_label = QLabel("--")
        self._value_label.setProperty("numeric", "true")
        self._value_label.setStyleSheet("font-size: 22px;")
        self._bar = QProgressBar()
        self._bar.setRange(0, 1000)
        self._bar.setTextVisible(False)
        self._bar.setValue(0)

        layout.addWidget(self._title_label)
        layout.addWidget(self._value_label)
        layout.addWidget(self._bar)

    def set_value(self, value: float | None) -> None:
        if value is None:
            self._value_label.setText("--")
            self._bar.setValue(0)
            return
        self._value_label.setText(f"{value:.1f} {self._unit}")
        span = self._max - self._min
        frac = 0.0 if span <= 0 else (value - self._min) / span
        frac = max(0.0, min(1.0, frac))
        self._bar.setValue(int(round(frac * 1000)))


class TelemetryHud(QWidget):
    """Dashboard page: a row of `Gauge`s plus four pyqtgraph strip charts
    (selectable rolling window), all fed by `on_telemetry()`.

    A `QTimer`-driven render loop (~`render_fps`) redraws the four strip
    charts independently of when samples actually arrive, so the trace
    scrolls smoothly in wall-clock time between the daemon's 0.5-2 Hz
    telemetry notifications. The x-axis is relative time ([-window, 0],
    "now" pinned at x=0): the view range and tick labels never change from
    one render tick to the next, only the plotted data slides left (W6c).
    The timer only ever runs while the widget is genuinely on screen: it
    stops on `hideEvent` and whenever the containing top-level window is
    minimized, and restarts on `showEvent` / restore.
    """

    def __init__(
        self,
        parent: QWidget | None = None,
        render_fps: int = DEFAULT_RENDER_FPS,
        use_opengl: bool = False,
    ):
        super().__init__(parent)
        self._gpu: str | None = None
        self._sample_count = 0
        self._asleep_markers: dict[str, list[pg.InfiniteLine]] = {m: [] for m in _CHART_METRICS}
        self._asleep_marker_ts: dict[str, list[float]] = {m: [] for m in _CHART_METRICS}
        self._was_awake: bool | None = None

        self._times: dict[str, deque] = {m: deque() for m in _CHART_METRICS}
        self._values: dict[str, deque] = {m: deque() for m in _CHART_METRICS}

        #: Selected strip-chart display window (W6c spec item 2), remembered
        #: for the lifetime of this widget (i.e. per session).
        self._window_s: float = DEFAULT_WINDOW_S

        #: Wall-clock anchor for the continuously-scrolling x-axis: the ts
        #: of the most recent sample (any metric) and the local monotonic
        #: time it was received at, so the render tick can extrapolate
        #: "now" in the sample's own time base without touching the clock.
        self._last_sample_ts: float | None = None
        self._last_sample_wall: float | None = None

        #: Exponential-smoothing state for gauge display only (spec item 2).
        #: The raw sample buffers above, and everything `chart_series()`
        #: returns, are never touched by this.
        self._gauge_ema: dict[str, float | None] = {key: None for key in _GAUGE_SPECS}

        #: The exact (pos, label) tick set last applied to each plot's
        #: bottom axis, cached here (rather than reaching into pyqtgraph's
        #: private AxisItem internals) so `axis_ticks()` can assert it is
        #: stable across render ticks.
        self._axis_ticks: dict[str, list[tuple[float, str]]] = {m: [] for m in _CHART_METRICS}

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(12)

        self.gauges: dict[str, Gauge] = {}
        gauge_row = QGridLayout()
        gauge_row.setSpacing(10)
        for col, (key, (title, unit, lo, hi)) in enumerate(_GAUGE_SPECS.items()):
            gauge = Gauge(title, unit, lo, hi)
            self.gauges[key] = gauge
            gauge_row.addWidget(gauge, 0, col)
        outer.addLayout(gauge_row)

        header_row = QHBoxLayout()
        self._awake_label = QLabel("awaiting telemetry\u2026")
        self._awake_label.setStyleSheet("color: #b7bcc7;")
        header_row.addWidget(self._awake_label)
        header_row.addStretch(1)

        window_label = QLabel("Window:")
        window_label.setStyleSheet("color: #b7bcc7;")
        header_row.addWidget(window_label)
        self.window_combo = QComboBox()
        for window_s in WINDOW_OPTIONS_S:
            self.window_combo.addItem(f"{int(window_s)} s", window_s)
        self.window_combo.setCurrentIndex(WINDOW_OPTIONS_S.index(DEFAULT_WINDOW_S))
        self.window_combo.currentIndexChanged.connect(self._on_window_changed)
        header_row.addWidget(self.window_combo)

        self.raw_checkbox = QCheckBox("Raw")
        self.raw_checkbox.setToolTip(
            "Show the raw sample polyline instead of the smoothed interpolated trace"
        )
        self.raw_checkbox.toggled.connect(self._on_raw_toggled)
        header_row.addWidget(self.raw_checkbox)
        outer.addLayout(header_row)

        self.plots: dict[str, pg.PlotWidget] = {}
        self.curves: dict[str, pg.PlotDataItem] = {}
        self._no_data_items: dict[str, pg.TextItem] = {}
        chart_grid = QGridLayout()
        chart_grid.setSpacing(10)
        for i, key in enumerate(_CHART_METRICS):
            title, unit, lo, hi = _GAUGE_SPECS[key]
            plot = pg.PlotWidget(title=f"{title} ({unit})")
            plot.showGrid(x=True, y=True, alpha=0.2)
            plot.setBackground("#171a21")
            plot.getAxis("left").setPen(pg.mkPen("#b7bcc7"))
            bottom_axis = plot.getAxis("bottom")
            bottom_axis.setPen(pg.mkPen("#b7bcc7"))
            #: Fixed tick set only (W6c spec item 3): no auto range, no
            #: auto SI-prefix relabeling as the values change each frame.
            bottom_axis.enableAutoSIPrefix(False)
            #: Pin the y range to this metric's own display bounds. Without
            #: this an empty chart falls back to pyqtgraph's default 0..1 view
            #: and renders ticks at 0.2/0.4/0.6/0.8, which reads as a real
            #: "0.2 to 0.8 RPM" fan axis and is a lie about the state.
            plot.setYRange(lo, hi, padding=0.02)
            if use_opengl and HAS_OPENGL:
                plot.useOpenGL(True)
            plot_item = plot.getPlotItem()
            plot_item.setClipToView(True)
            plot_item.setDownsampling(auto=True, mode="peak")
            plot_item.getViewBox().setMouseEnabled(x=False, y=False)
            curve = plot.plot([], [], pen=pg.mkPen("#ff6a00", width=2), connect="finite")
            no_data = pg.TextItem("no data yet", color="#6f7683", anchor=(0.5, 0.5))
            no_data.setZValue(30)
            #: addItem goes through the PlotItem here: PlotWidget.addItem takes
            #: only *args, so passing ignoreBounds to it raises TypeError.
            plot_item.addItem(no_data, ignoreBounds=True)
            self._no_data_items[key] = no_data
            self.plots[key] = plot
            self.curves[key] = curve
            chart_grid.addWidget(plot, i // 2, i % 2)
        outer.addLayout(chart_grid)
        self._apply_window_axis()

        self._render_interval_ms = max(1, round(1000.0 / render_fps))
        self._render_timer = QTimer(self)
        self._render_timer.setInterval(self._render_interval_ms)
        self._render_timer.timeout.connect(self._on_render_tick)

    # -- public API --------------------------------------------------------

    def set_gpu(self, gpu_id: str | None) -> None:
        """Select which GPU's samples this HUD renders; samples for any
        other gpu id are ignored by `on_telemetry`. Switching GPUs clears
        the rolling history so old data from a different card never bleeds
        into the new charts."""
        if gpu_id == self._gpu:
            return
        self._gpu = gpu_id
        self._sample_count = 0
        self._was_awake = None
        self._last_sample_ts = None
        self._last_sample_wall = None
        for key in _CHART_METRICS:
            self._times[key].clear()
            self._values[key].clear()
            self.curves[key].setData([], [])
            for line in self._asleep_markers[key]:
                self.plots[key].removeItem(line)
            self._asleep_markers[key].clear()
            self._asleep_marker_ts[key].clear()
        for key, gauge in self.gauges.items():
            gauge.set_value(None)
            self._gauge_ema[key] = None
        self._awake_label.setText("awaiting telemetry\u2026")
        self._set_no_data_visible(True)

    @property
    def sample_count(self) -> int:
        return self._sample_count

    @property
    def window_s(self) -> float:
        """Currently selected strip-chart display window, seconds."""
        return self._window_s

    def set_window_s(self, window_s: float) -> None:
        """Programmatically select the display window (must be one of
        `WINDOW_OPTIONS_S`); keeps the header combo box in sync."""
        idx = self.window_combo.findData(window_s)
        if idx < 0:
            raise ValueError(f"window_s must be one of {WINDOW_OPTIONS_S}, got {window_s}")
        self.window_combo.setCurrentIndex(idx)

    @property
    def render_timer(self) -> QTimer:
        """Exposed for tests: assert the render loop starts/stops with
        widget visibility without reaching into a private attribute."""
        return self._render_timer

    def chart_series(self, metric: str) -> tuple[list[float], list[float]]:
        """Return (times, values) currently buffered for `metric`; this is
        always the raw, un-interpolated, un-smoothed sample data (used by
        tests and tooltips), regardless of what the chart is displaying.
        Times are absolute sample timestamps (not relative to "now")."""
        return list(self._times[metric]), list(self._values[metric])

    def chart_y_range(self, metric: str) -> tuple[float, float] | None:
        """Left-axis (ymin, ymax) currently shown on `metric`'s chart, or
        None when there is no such chart.

        Exposed so a test (or a future diagnostics view) can assert the axis
        is on the metric's real unit scale instead of pyqtgraph's default
        0..1 view, which is what made an empty Fan Speed chart read as a
        "0.2 to 0.8 RPM" axis.
        """
        plot = self.plots.get(metric)
        if plot is None:
            return None
        ymin, ymax = plot.getViewBox().viewRange()[1]
        return float(ymin), float(ymax)

    def no_data_placeholder_visible(self) -> bool:
        """True when the "no data yet" placeholders are currently showing.

        They show until the first sample for the selected GPU arrives, and
        return when the GPU selection changes (which clears the history).
        """
        if not self._no_data_items:
            return False
        return all(item.isVisible() for item in self._no_data_items.values())

    def display_series(self, metric: str) -> tuple[list[float], list[float]]:
        """Return the (x, y) actually plotted on `metric`'s curve right
        now: the dense interpolated grid normally, or the raw gapped
        polyline when the "Raw" toggle is checked. x is relative time in
        seconds before "now" (<= 0)."""
        x, y = self.curves[metric].getData()
        if x is None:
            return [], []
        return list(x), list(y)

    def is_raw_mode(self) -> bool:
        return self.raw_checkbox.isChecked()

    def axis_ticks(self, metric: str) -> list[tuple[float, str]]:
        """The fixed (pos, label) tick set currently applied to `metric`'s
        bottom axis; exposed for tests asserting the tick set is stable
        across render ticks and changes only when the window changes."""
        return list(self._axis_ticks[metric])

    @Slot(object)
    def on_telemetry(self, sample: TelemetrySample) -> None:
        if self._gpu is not None and sample.gpu != self._gpu:
            return
        self._sample_count += 1
        self._last_sample_ts = sample.ts
        self._last_sample_wall = time.monotonic()

        raw_values = {
            "junction_c": sample.temp_c.junction,
            "power_w": sample.power_w,
            "fan_rpm": sample.fan_rpm,
            "gfx_mhz": sample.clock_mhz.gfx,
            "busy_pct": sample.busy_pct,
        }
        for key, raw in raw_values.items():
            smoothed = ema_update(self._gauge_ema[key], raw, GAUGE_EMA_ALPHA)
            self._gauge_ema[key] = smoothed
            self.gauges[key].set_value(smoothed)

        if sample.awake:
            self._awake_label.setText(f"awake \u2014 last sample ts={sample.ts:.1f}")
        else:
            self._awake_label.setText(f"asleep (runtime-suspended) \u2014 last sample ts={sample.ts:.1f}")

        for key in _CHART_METRICS:
            value = raw_values[key]
            if value is not None:
                self._times[key].append(sample.ts)
                self._values[key].append(value)
                #: The raw buffer always retains BUFFER_S seconds (W6c spec
                #: item 2), independent of whichever window is currently
                #: selected for display, so switching to a wider window
                #: doesn't need to wait for new samples to backfill it.
                while self._times[key] and sample.ts - self._times[key][0] > BUFFER_S:
                    self._times[key].popleft()
                    self._values[key].popleft()

        if self._was_awake is not None and self._was_awake != sample.awake:
            for key in _CHART_METRICS:
                line = pg.InfiniteLine(
                    pos=0.0,
                    angle=90,
                    pen=pg.mkPen("#5c6270", style=Qt.DashLine),
                    label="asleep" if not sample.awake else "awake",
                )
                self.plots[key].addItem(line)
                self._asleep_markers[key].append(line)
                self._asleep_marker_ts[key].append(sample.ts)
        self._was_awake = sample.awake

        # Between-sample rendering is the render timer's job; but draw
        # immediately on the very first sample(s) too, so a HUD that is
        # visible but whose timer hasn't ticked yet doesn't sit empty.
        if not self._render_timer.isActive():
            self._render_once()

    # -- render loop ---------------------------------------------------

    @Slot(bool)
    def _on_raw_toggled(self, _checked: bool) -> None:
        self._render_once()

    @Slot(int)
    def _on_window_changed(self, index: int) -> None:
        window_s = self.window_combo.itemData(index)
        if window_s is None:
            return
        self._window_s = float(window_s)
        self._apply_window_axis()
        self._render_once()

    def _apply_window_axis(self) -> None:
        """Apply the currently selected window to every plot's fixed view
        range and tick set (W6c spec item 3). Called once at construction
        and again only when the window selector changes -- never on every
        render tick -- so the axis never appears to move on its own.

        The y range is re-pinned here too, from each metric's own display
        bounds, so the left axis always carries its real unit.
        """
        ticks = _build_ticks(self._window_s)
        for key, plot in self.plots.items():
            plot.getAxis("bottom").setTicks([ticks])
            plot.setXRange(-self._window_s, 0.0, padding=0)
            _title, _unit, lo, hi = _GAUGE_SPECS[key]
            plot.setYRange(lo, hi, padding=0.02)
            self._place_no_data_label(key)
            self._axis_ticks[key] = ticks

    def _place_no_data_label(self, key: str) -> None:
        """Centre one metric's placeholder text in its current view range."""
        item = self._no_data_items.get(key)
        if item is None:
            return
        _title, _unit, lo, hi = _GAUGE_SPECS[key]
        item.setPos(-self._window_s / 2.0, (lo + hi) / 2.0)

    def _set_no_data_visible(self, visible: bool) -> None:
        """Show or hide every chart's "no data yet" placeholder."""
        for item in self._no_data_items.values():
            item.setVisible(visible)

    def _on_render_tick(self) -> None:
        self._render_once()

    def _render_once(self) -> None:
        if self._last_sample_ts is None:
            return
        self._set_no_data_visible(False)
        elapsed = time.monotonic() - self._last_sample_wall
        now_ts = self._last_sample_ts + max(0.0, elapsed)
        window = self._window_s
        num_points = max(MIN_DISPLAY_POINTS, round(window * DISPLAY_POINTS_PER_S))

        raw_mode = self.raw_checkbox.isChecked()
        for key in _CHART_METRICS:
            times = list(self._times[key])
            values = list(self._values[key])
            #: Transform to relative time (W6c spec item 1) each tick: the
            #: view range and ticks stay fixed at [-window, 0]; only these
            #: x values (and hence where the trace lands) change.
            rel_times = [t - now_ts for t in times]
            if raw_mode:
                x, y = build_raw_gapped(rel_times, values, GAP_THRESHOLD_S)
            else:
                grid_x, grid_y = build_interp_grid(
                    rel_times, values, GAP_THRESHOLD_S, -window, 0.0, num_points
                )
                x, y = grid_x, grid_y
            self.curves[key].setData(x, y, connect="finite")
            self.plots[key].setXRange(-window, 0.0, padding=0)
            for line, ts in zip(self._asleep_markers[key], self._asleep_marker_ts[key]):
                line.setPos(ts - now_ts)

    # -- visibility-gated timer -----------------------------------------

    def _window_minimized(self) -> bool:
        win = self.window()
        return bool(win is not None and win.isMinimized())

    def _sync_render_timer(self) -> None:
        should_run = self.isVisible() and not self._window_minimized()
        if should_run and not self._render_timer.isActive():
            self._render_timer.start(self._render_interval_ms)
        elif not should_run and self._render_timer.isActive():
            self._render_timer.stop()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_render_timer()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._render_timer.stop()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange:
            self._sync_render_timer()

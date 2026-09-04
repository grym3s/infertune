"""TelemetryHud: live gauges + pyqtgraph strip charts for one GPU, fed by
`IpcBridge.telemetry` notifications (docs/ARCHITECTURE.md: gauges for
junction temp, power, fan rpm, gfx clock, busy%; four 120 s strip charts;
awake/asleep marker; every value comes from a real `TelemetrySample`, never
a hardcoded constant).

The UI thread never blocks: `on_telemetry()` is a plain slot invoked by Qt's
queued signal delivery from `IpcBridge`, so it only ever does O(1) label/
curve updates.
"""

from __future__ import annotations

from collections import deque

import pyqtgraph as pg
from PySide6.QtCore import Qt, Slot
from PySide6.QtWidgets import QFrame, QGridLayout, QLabel, QProgressBar, QVBoxLayout, QWidget

from shared.protocol import TelemetrySample

#: Strip chart time window, seconds (docs/ARCHITECTURE.md "120 s window").
WINDOW_S = 120.0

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
    (120 s rolling window), all fed by `on_telemetry()`."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._gpu: str | None = None
        self._sample_count = 0
        self._asleep_markers: dict[str, list[pg.InfiniteLine]] = {m: [] for m in _CHART_METRICS}
        self._was_awake: bool | None = None

        self._times: dict[str, deque] = {m: deque() for m in _CHART_METRICS}
        self._values: dict[str, deque] = {m: deque() for m in _CHART_METRICS}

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

        self._awake_label = QLabel("awaiting telemetry\u2026")
        self._awake_label.setStyleSheet("color: #b7bcc7;")
        outer.addWidget(self._awake_label)

        self.plots: dict[str, pg.PlotWidget] = {}
        self.curves: dict[str, pg.PlotDataItem] = {}
        chart_grid = QGridLayout()
        chart_grid.setSpacing(10)
        for i, key in enumerate(_CHART_METRICS):
            title, unit, _lo, _hi = _GAUGE_SPECS[key]
            plot = pg.PlotWidget(title=f"{title} ({unit})")
            plot.showGrid(x=True, y=True, alpha=0.2)
            plot.setBackground("#171a21")
            plot.getAxis("left").setPen(pg.mkPen("#b7bcc7"))
            plot.getAxis("bottom").setPen(pg.mkPen("#b7bcc7"))
            curve = plot.plot([], [], pen=pg.mkPen("#ff6a00", width=2))
            self.plots[key] = plot
            self.curves[key] = curve
            chart_grid.addWidget(plot, i // 2, i % 2)
        outer.addLayout(chart_grid)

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
        for key in _CHART_METRICS:
            self._times[key].clear()
            self._values[key].clear()
            self.curves[key].setData([], [])
            for line in self._asleep_markers[key]:
                self.plots[key].removeItem(line)
            self._asleep_markers[key].clear()
        for gauge in self.gauges.values():
            gauge.set_value(None)
        self._awake_label.setText("awaiting telemetry\u2026")

    @property
    def sample_count(self) -> int:
        return self._sample_count

    def chart_series(self, metric: str) -> tuple[list[float], list[float]]:
        """Return (times, values) currently plotted for `metric`; used by
        tests to assert the curves are actually growing with real data."""
        return list(self._times[metric]), list(self._values[metric])

    @Slot(object)
    def on_telemetry(self, sample: TelemetrySample) -> None:
        if self._gpu is not None and sample.gpu != self._gpu:
            return
        self._sample_count += 1

        self.gauges["junction_c"].set_value(sample.temp_c.junction)
        self.gauges["power_w"].set_value(sample.power_w)
        self.gauges["fan_rpm"].set_value(sample.fan_rpm)
        self.gauges["gfx_mhz"].set_value(sample.clock_mhz.gfx)
        self.gauges["busy_pct"].set_value(sample.busy_pct)

        if sample.awake:
            self._awake_label.setText(f"awake \u2014 last sample ts={sample.ts:.1f}")
        else:
            self._awake_label.setText(f"asleep (runtime-suspended) \u2014 last sample ts={sample.ts:.1f}")

        metric_values = {
            "junction_c": sample.temp_c.junction,
            "power_w": sample.power_w,
            "fan_rpm": sample.fan_rpm,
            "gfx_mhz": sample.clock_mhz.gfx,
        }
        for key, value in metric_values.items():
            if value is not None:
                self._times[key].append(sample.ts)
                self._values[key].append(value)
                while self._times[key] and sample.ts - self._times[key][0] > WINDOW_S:
                    self._times[key].popleft()
                    self._values[key].popleft()
                self.curves[key].setData(list(self._times[key]), list(self._values[key]))

        if self._was_awake is not None and self._was_awake != sample.awake:
            for key in _CHART_METRICS:
                line = pg.InfiniteLine(
                    pos=sample.ts,
                    angle=90,
                    pen=pg.mkPen("#5c6270", style=Qt.DashLine),
                    label="asleep" if not sample.awake else "awake",
                )
                self.plots[key].addItem(line)
                self._asleep_markers[key].append(line)
        self._was_awake = sample.awake

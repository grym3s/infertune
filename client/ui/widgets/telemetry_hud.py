"""TelemetryHud: the Dashboard page for one GPU.

Density first, but only out of data the daemon already sends:

  * a device header strip: an accent block, the GPU name, the card's
    address, and two status pills (daemon connection, power state);
  * compact metric cards: one big primary value with its unit, then small
    label/value rows underneath (junction, edge, memory, power, fan, gfx
    clock, mclk, busy, and the daemon's tuned cap and offset);
  * a live trace panel: four strip charts whose header states, in plain
    words, how the samples actually arrive;
  * a Runtime PM panel carrying what the daemon reports (the awake/asleep
    state from telemetry, the tuned values from its
    `state_changed`/`get_state` response, and the wake reports it sends on
    `NOTIFY_WATCHDOG`, `event: "woke"` with `reapplied`) plus one row that is
    not the daemon's: the asleep share, which this client measured on the
    Sleep card's explicit Refresh and shows with the moment it was measured;
  * a journal pane, collapsed by default, fed by the `daemon_log`
    notifications the bridge already delivers.

The page is taller than a short window can show (the compositor hands the
app roughly 1181x608 when it asks for 1200x800), so the content lives in a
`QScrollArea` and the page scrolls instead of clipping its own charts: a
window that hides two of its four charts misrepresents the card's state,
which is the same failure class as an axis that shows a fabricated scale.
Qt's own scrolling does that job here. The strip charts have a fixed y
range and no mouse interaction, so a wheel gesture over one is handed to
that scroll area rather than being swallowed by the plot.

The one rule this page must never break: it does not read sensors itself,
and it must not gain a way to. Reading hwmon, `pp_od_*`, `gpu_busy_percent`
or `mem_info_*` on this hardware takes a runtime-PM reference and keeps the
card awake, so a view that refreshes on a timer must never do it
(docs/SAFETY.md S2; measured on this card). Every value here arrives over
IPC, except the asleep share, which is this client's own read made on
another page's explicit Refresh and forwarded with the moment it was
measured; every absent measurement stays "--" (or the word unknown) rather
than a fabricated number, and the render timer only ever redraws buffers
that already arrived. tests/test_dashboard_density.py asserts that both ways:
dynamically, with spies on every sensor-reading entry point the project has,
and statically, by reading this file and refusing to find a sensor path in
it.

Render loop (unchanged from W6b/W6c): `on_telemetry()` is a plain slot
invoked by Qt's queued signal delivery from `IpcBridge`, so it only ever
does O(1) label/buffer updates (append to a deque, set a label). Actual
chart drawing is decoupled onto a ~30 fps `QTimer`: the daemon emits
samples at 0.5-2 Hz, so redrawing straight off `on_telemetry()` made the
trace visibly step. The timer re-evaluates a monotone-cubic interpolation
of the raw sample buffer onto a dense grid, so the line glides between
samples; the raw buffer (`chart_series()`), tooltip values and test
assertions stay the untouched raw data.

The x-axis is plotted in RELATIVE time (seconds before "now", always
<= 0); the view range is pinned at [-window, 0] with fixed tick
positions/labels via `AxisItem.setTicks`, and each chart's y range is
pinned to its own metric's real display bounds (an empty chart must not
fall back to pyqtgraph's 0..1 view, which reads as a "0.2 to 0.8 RPM"
axis). A header combo box picks the visible window (30/60/120/300 s,
default 120) while the raw buffer always retains `BUFFER_S` seconds.
"""

from __future__ import annotations

import logging
import re
import time
from collections import deque
from datetime import datetime

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from client.ui import tokens
from client.ui.accessibility import name_control, set_status_text, set_tab_chain
from client.ui.primitives import Verification, human_age, parse_stamp
from client.ui.widgets.strip_chart_math import build_interp_grid, build_raw_gapped, ema_update
from shared.protocol import (
    GpuInfo,
    GpuState,
    RUNTIME_PM_SUSPENDED,
    TelemetrySample,
    WATCHDOG_EVENT_WOKE,
)

log = logging.getLogger("client.ui.dashboard")

#: pyqtgraph antialiasing is a global config flag (W6b spec item 3); safe to
#: set at import time since the whole app only ever wants smooth lines.
pg.setConfigOptions(antialias=True)

#: `useOpenGL` is only ever turned on if PyOpenGL is actually importable
#: (W6b spec: "guard the import; default off"). Even then it stays off
#: unless a caller explicitly opts in via `TelemetryHud(use_opengl=True)`.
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
#: Fixed regardless of how many raw samples are buffered, so the display
#: curve stays >= 10x more densely sampled than the raw data over the
#: window (the protocol's fastest allowed subscribe rate is 2 Hz).
DISPLAY_POINTS_PER_S = 12.5

#: Floor on the interpolation grid size so tiny windows still render a
#: visibly smooth curve.
MIN_DISPLAY_POINTS = 200

#: A gap between two consecutive raw samples of a metric wider than this is
#: an awake/asleep transition, not a slow sample: never interpolate across
#: it. The protocol's slowest allowed subscribe rate is 0.5 Hz (2 s
#: period), so 3x that leaves headroom over jitter while still catching
#: real sleep gaps quickly.
GAP_THRESHOLD_S = 3.0

#: Exponential smoothing factor for the *displayed* numbers only (spec item
#: 2: "light exponential smoothing (alpha ~0.3) for the gauge numbers").
#: The raw sample buffer is never touched by this.
GAUGE_EMA_ALPHA = 0.3

#: The placeholder for a genuinely absent value. Never a 0: an unknown
#: reading has to look unknown.
UNKNOWN_TEXT = "--"

#: Device-header defaults, used until the daemon reports the device.
UNKNOWN_GPU_NAME = "GPU not reported yet"
UNKNOWN_ADDRESS = "address not reported yet"

#: Runtime PM panel defaults, used until the daemon reports the state.
NO_WAKE_REPORTED = "no wake reported yet"
NO_SAMPLES_YET = "no samples yet"

#: The suspended share: the fraction of the card's time it has been able to
#: spend asleep. Measured by the Sleep card on an explicit Refresh and
#: forwarded here, never read by this page (spec sec 5).
NO_ASLEEP_SHARE_YET = "not measured yet"

#: The card that owns the daemon's read-back of the tuned values. Its line
#: states when those values were verified, so a stale read-back cannot pass
#: for a current one (spec sec 4).
NO_READBACK_YET = "no read-back reported yet"

#: How the compact metric cards reflow with the available width (spec sec 5):
#: three columns at or above this many px, two below it, one below
#: `CARD_COLUMNS_ONE`. The thresholds are on the page's own width, since the
#: page is what the cards have to fit in.
CARD_COLUMNS_WIDE = 1100
CARD_COLUMNS_ONE = 760

#: Status pill states (matched by the [state="..."] rules in styles.qss).
PILL_UNKNOWN = "unknown"
PILL_OK = "ok"
PILL_DOWN = "down"
PILL_ACTIVE = "active"
PILL_ASLEEP = "asleep"
PILL_HELD = "held"

#: How many `daemon_log` lines the journal pane keeps before dropping the
#: oldest. The pane is a tail, not an archive.
JOURNAL_MAX_LINES = 200

#: How many wake reports the Runtime PM panel remembers (newest first).
WAKE_HISTORY_MAX = 8

#: The smallest height a strip chart may be squeezed to, px. Below this the
#: title, the axes and the trace itself stop being legible, so a short
#: window scrolls the page instead of shrinking the charts any further: a
#: chart that cannot show its own axis is the same failure as an axis that
#: shows a fabricated scale.
MIN_CHART_HEIGHT = 96

#: How the Runtime PM panel and the journal pane share their row: of the
#: width, PM_PANEL_STRETCH : JOURNAL_PANEL_STRETCH (3:2), with both columns
#: filling the row's full height so there is no dead region between them.
#: Stated here so the split is a decision rather than whatever the layouts
#: happened to do.
PM_PANEL_STRETCH = 3
JOURNAL_PANEL_STRETCH = 2

#: A PCI address, e.g. "0000:03:00.0". On the Linux driver a GPU's identity
#: *is* its PCI address; anything that is not this shape is reported as a
#: plain id rather than dressed up as an address.
_PCI_ADDRESS_RE = re.compile(r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]$")

#: (title, unit, min, max) for every metric this page can render. Ranges are
#: display scaling only (the progress bar and the charts' y bounds); the
#: reported value is always the sample's own field, never clamped or
#: invented. The five original gauges keep their exact entries.
_GAUGE_SPECS = {
    "junction_c": ("Junction Temp", "\u00b0C", 20.0, 105.0),
    "power_w": ("Power", "W", 0.0, 400.0),
    "fan_rpm": ("Fan Speed", "RPM", 0.0, 4000.0),
    "gfx_mhz": ("GFX Clock", "MHz", 0.0, 3000.0),
    "busy_pct": ("GPU Busy", "%", 0.0, 100.0),
    # Small card rows (never charted, but they still need a unit).
    "edge_c": ("Edge Temp", "\u00b0C", 20.0, 105.0),
    "memory_c": ("Memory Temp", "\u00b0C", 20.0, 105.0),
    "mem_mhz": ("Memory Clock", "MHz", 0.0, 3000.0),
}

#: The four metrics charted as strip charts (docs body: "four ... strip
#: charts (temp, power, fan rpm, gfx clock)"; busy% is a card row only).
_CHART_METRICS = ("junction_c", "power_w", "fan_rpm", "gfx_mhz")

#: The metrics that come from a telemetry sample.
_SAMPLE_METRICS = (
    "junction_c",
    "edge_c",
    "memory_c",
    "power_w",
    "fan_rpm",
    "gfx_mhz",
    "mem_mhz",
    "busy_pct",
)

#: The two values that come from the daemon's state response instead (they
#: are the daemon's own read-back of the applied tuning, which is why this
#: page can show them without measuring anything itself).
_STATE_METRICS = ("power_cap_w", "voltage_offset_mv")

#: (card title, primary metric key, (row metric key, short row label) pairs).
#: The compact cards' shape, matching the sibling panel's density: one big
#: value, then small rows underneath.
_CARD_SPECS = (
    ("Power", "power_w", (("power_cap_w", "cap"), ("busy_pct", "busy"))),
    ("Thermals", "junction_c", (("edge_c", "edge"), ("memory_c", "memory"), ("fan_rpm", "fan"))),
    (
        "Clocks and voltage",
        "gfx_mhz",
        (("mem_mhz", "mclk"), ("voltage_offset_mv", "VDDGFX offset")),
    ),
)

#: Units for the rows whose value arrives in the daemon's GpuState rather
#: than in a telemetry sample.
_STATE_ROW_UNITS = {"power_cap_w": "W", "voltage_offset_mv": "mV"}

#: Runtime PM panel rows: key -> label. `readback` is the verification line
#: for the daemon's read-back of the tuned values, and `asleep_share` is the
#: measured fraction of time the card spent suspended.
_PM_ROWS = (
    ("telemetry", "telemetry"),
    ("daemon_state", "daemon state"),
    ("readback", "read-back"),
    ("asleep_share", "asleep share"),
    ("latest_wake", "latest wake"),
)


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


def _repolish(widget: QWidget) -> None:
    """Re-apply the stylesheet to `widget` after a dynamic property changed,
    so its [property="value"] rules take effect at runtime."""
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)


def _set_pill(label: QLabel, text: str, state: str, tooltip: str = "") -> None:
    """Render one status pill: its text, its stylesheet state, and a tooltip
    that carries the longer explanation when there is one."""
    label.setText(text)
    label.setToolTip(tooltip)
    label.setAccessibleName(text)
    label.setAccessibleDescription(f"{text}. {tooltip}" if tooltip else text)
    label.setProperty("state", state)
    _repolish(label)


def _address_text(info: GpuInfo) -> str:
    """The device-header address for `info`.

    On the Linux driver a GPU's identity is its PCI address, so that is
    shown verbatim. An identity that is not an address (the mock driver,
    ADLX handles) is labelled as an id instead of being passed off as one.
    """
    if info.bus and _PCI_ADDRESS_RE.match(info.bus):
        return info.bus
    if _PCI_ADDRESS_RE.match(info.id):
        return info.id
    return f"id {info.id}"


class _WheelScrollRelay(QObject):
    """Hand a wheel gesture made over a strip chart to the page's own
    scroll area.

    A plot view consumes wheel events for its own zoom, which is exactly
    what must not happen here: these charts have a fixed y range and their
    view boxes already refuse mouse interaction, so there is no zoom worth
    having, and swallowing the gesture would leave the page unscrollable
    wherever the pointer happened to be sitting on a chart. The filter is
    installed on each plot's own viewport, so it sees the gesture before
    the plot does, and the page scrolls by that wheel step instead.
    """

    def __init__(self, scroll_area: QScrollArea):
        super().__init__(scroll_area)
        self._scroll = scroll_area

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt's spelling
        if event.type() != QEvent.Type.Wheel:
            return super().eventFilter(watched, event)
        step = event.angleDelta().y() or event.angleDelta().x()
        bar = self._scroll.verticalScrollBar()
        if bar is not None and step:
            # QScrollBar values are pixels here, and a positive wheel step
            # means "towards the top of the page".
            bar.setValue(bar.value() - step)
        event.accept()
        return True


class MetricValue(QWidget):
    """One metric's current reading, rendered either as a compact card's big
    primary value or as a small label/value row underneath.

    `set_value(None)` renders the `--` placeholder and empties a primary
    value's bar, so an absent measurement stays absent instead of showing a
    0 that would read as a real reading.
    """

    def __init__(
        self,
        title: str,
        unit: str,
        *,
        primary: bool = False,
        minimum: float = 0.0,
        maximum: float = 0.0,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.unit = unit
        self.primary = primary
        self._min = minimum
        self._max = maximum
        self._title_label: QLabel | None = None
        self.bar: QProgressBar | None = None

        self._value_label = QLabel(UNKNOWN_TEXT)
        self.setAccessibleName(title)
        self.setAccessibleDescription(f"{title}: {UNKNOWN_TEXT}")
        self._value_label.setProperty("numeric", "true")

        if primary:
            layout = QVBoxLayout(self)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(3)
            #: The one size change that does most of the work the redesign
            #: asked for: a hero number is 34 px, up from 24 (spec sec 2).
            self._value_label.setStyleSheet(
                f"font-size: {tokens.NUM_HERO_PX}px; font-weight: 700;"
            )
            layout.addWidget(self._value_label)
            bar = QProgressBar()
            bar.setRange(0, 1000)
            bar.setTextVisible(False)
            bar.setFixedHeight(5)
            bar.setValue(0)
            self.bar = bar
            layout.addWidget(bar)
        else:
            layout = QHBoxLayout(self)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(6)
            self._title_label = QLabel(title)
            self._title_label.setObjectName("RowLabel")
            self._value_label.setStyleSheet(f"font-size: {tokens.NUM_ROW_PX}px;")
            layout.addWidget(self._title_label)
            layout.addStretch(1)
            layout.addWidget(self._value_label)

    def text(self) -> str:
        """The exact text this metric is showing right now."""
        return self._value_label.text()

    def set_value(self, value: float | None) -> None:
        if value is None:
            self._value_label.setText(UNKNOWN_TEXT)
            if not self.primary:
                self._value_label.setMinimumWidth(self._value_label.sizeHint().width())
            self.setAccessibleDescription(f"{self.accessibleName()}: {UNKNOWN_TEXT}")
            if self.bar is not None:
                self.bar.setValue(0)
            return
        if self.primary:
            self._value_label.setText(f"{value:.1f} {self.unit}")
        else:
            self._value_label.setText(f"{value:.0f} {self.unit}")
            # A sample can land just before a resize or screenshot. Reserve
            # the new text width now so Qt's deferred layout cannot show a
            # truncated value/unit for one frame.
            self._value_label.setMinimumWidth(self._value_label.sizeHint().width())
        self.setAccessibleDescription(f"{self.accessibleName()}: {self._value_label.text()}")
        if self.bar is not None:
            span = self._max - self._min
            frac = 0.0 if span <= 0 else (value - self._min) / span
            frac = max(0.0, min(1.0, frac))
            self.bar.setValue(int(round(frac * 1000)))


class MetricCard(QFrame):
    """One compact metric card: a small uppercase title, a big primary value
    with a slim bar, then small label/value rows.

    The card is handed one value at a time through `values[key]`, never
    computes or invents one of its own (it only formats what it is given),
    and hugs its contents vertically (size policy Maximum) so a row of cards
    does not stretch into dead space.
    """

    def __init__(
        self,
        title: str,
        primary_key: str,
        primary_unit: str,
        primary_range: tuple[float, float],
        rows: tuple[tuple[str, str, str], ...],
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setObjectName("Panel")
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(2)

        title_label = QLabel(title.upper())
        title_label.setObjectName("CardTitle")
        layout.addWidget(title_label)

        lo, hi = primary_range
        self.values: dict[str, MetricValue] = {
            primary_key: MetricValue(
                title, primary_unit, primary=True, minimum=lo, maximum=hi
            )
        }
        layout.addWidget(self.values[primary_key])
        for key, row_title, unit in rows:
            value = MetricValue(row_title, unit)
            self.values[key] = value
            layout.addWidget(value)


class DeviceHeader(QFrame):
    """The Dashboard's device strip: an accent block, the GPU name, the
    card's address, and two status pills.

    Every field starts as an honest unknown and only fills in from what the
    daemon reports: name and address from `list_gpus`, the connection pill
    from the connection banner (so the disconnected wording is the banner's,
    never a second copy of it), and the power pill from telemetry plus the
    daemon's eviction-guard status.
    """

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("DeviceHeader")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 7, 10, 7)
        layout.setSpacing(10)

        self.accent = QLabel()
        self.accent.setObjectName("DeviceAccent")
        self.accent.setFixedSize(6, 34)
        layout.addWidget(self.accent)

        name_box = QVBoxLayout()
        name_box.setContentsMargins(0, 0, 0, 0)
        name_box.setSpacing(0)
        self.name_label = QLabel(UNKNOWN_GPU_NAME)
        self.name_label.setObjectName("DeviceName")
        self.address_label = QLabel(UNKNOWN_ADDRESS)
        self.address_label.setObjectName("DeviceAddress")
        name_box.addWidget(self.name_label)
        name_box.addWidget(self.address_label)
        layout.addLayout(name_box)
        layout.addStretch(1)

        #: The daemon's version, so the header (the most permanent slot on
        #: screen) carries it instead of only the status bar's developer line.
        self.version_label = QLabel("")
        self.version_label.setObjectName("DeviceAddress")
        self.version_label.setVisible(False)
        layout.addWidget(self.version_label)

        self.daemon_pill = QLabel()
        self.daemon_pill.setObjectName("StatusPill")
        self.power_pill = QLabel()
        self.power_pill.setObjectName("StatusPill")
        layout.addWidget(self.daemon_pill)
        layout.addWidget(self.power_pill)

        #: Every label in the header wraps. That is what lets the header shrink
        #: with the window: a label with word wrap has a minimum width of its
        #: longest word, so a narrow window makes the name and the pills take a
        #: second line instead of being squeezed off the right edge. A status
        #: pill cut in half is a status pill that is not there.
        for wrapping in (self.name_label, self.address_label, self.version_label, self.daemon_pill, self.power_pill):
            wrapping.setWordWrap(True)

        self.set_device(None, None)
        _set_pill(self.daemon_pill, f"daemon: {PILL_UNKNOWN}", PILL_UNKNOWN, "the daemon has not reported its state yet")
        _set_pill(self.power_pill, f"power: {PILL_UNKNOWN}", PILL_UNKNOWN, "no telemetry has arrived yet")

    def set_version(self, text: str) -> None:
        """The daemon's version, in the header rather than only in the status
        bar's developer line (spec sec 5)."""
        self.version_label.setText(text or "")
        self.version_label.setVisible(bool(text))

    def set_device(self, name: str | None, address: str | None) -> None:
        """Show the device identity, or the honest unknown when the daemon
        has not reported a GPU yet."""
        self.name_label.setText(name or UNKNOWN_GPU_NAME)
        self.address_label.setText(address or UNKNOWN_ADDRESS)


class TelemetryHud(QWidget):
    """Dashboard page: device header, compact metric cards, four strip
    charts, the Runtime PM panel and the daemon journal.

    The page is one `QScrollArea` holding one content widget, so a window
    too short for the page scrolls it rather than clipping it; each strip
    chart is floored at `MIN_CHART_HEIGHT`, and the Runtime PM panel and
    the journal share their row in the stated
    `PM_PANEL_STRETCH` : `JOURNAL_PANEL_STRETCH` proportion, both filling
    its height.

    A `QTimer`-driven render loop (~`render_fps`) redraws the strip charts
    independently of when samples arrive, so the trace scrolls smoothly in
    wall-clock time between the daemon's 0.5-2 Hz telemetry notifications.
    The timer only ever re-reads buffers that already arrived; it never asks
    anyone for a measurement. It runs only while the widget is genuinely on
    screen (stopped on `hideEvent` and while the top-level window is
    minimized, restarted on `showEvent` / restore).
    """

    def __init__(
        self,
        parent: QWidget | None = None,
        render_fps: int = DEFAULT_RENDER_FPS,
        use_opengl: bool = False,
        bridge=None,
    ):
        super().__init__(parent)
        #: Optional, and only ever read for its local subscription
        #: bookkeeping (the requested notification rate): the trace header
        #: states the cadence the bridge actually asked for, without this
        #: page issuing a request of its own.
        self._bridge = bridge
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
        #: time it was received at.
        self._last_sample_ts: float | None = None
        self._last_sample_wall: float | None = None

        #: The daemon's own age for the last reading it sent (`stale_s`):
        #: 0.0 means it was read from hardware just now, > 0.0 means the
        #: daemon repeated a cached reading to hold the notification cadence
        #: while it backs its sensor reads off so the card can sleep.
        self._last_sample_stale_s: float | None = None
        self._max_stale_s: float = 0.0
        #: The daemon's own words for why it is holding that reading
        #: (`read_deferred_reason`), or None when it did not say. Rendered
        #: beside the age so the reason a number is old is the daemon's
        #: sentence, not this page's guess.
        self._last_deferred_reason: str | None = None

        #: Exponential-smoothing state for the displayed numbers only.
        self._gauge_ema: dict[str, float | None] = {key: None for key in _SAMPLE_METRICS}

        #: The exact (pos, label) tick set last applied to each plot's
        #: bottom axis, cached so `axis_ticks()` can assert it is stable
        #: across render ticks.
        self._axis_ticks: dict[str, list[tuple[float, str]]] = {m: [] for m in _CHART_METRICS}

        #: What the daemon has told us about this GPU, or None. Every field
        #: here is the daemon's report, never this process's own reading.
        self._state: GpuState | None = None
        self._awake: bool | None = None
        self._power_hold: bool | None = None
        self._wake_lines: deque[str] = deque(maxlen=WAKE_HISTORY_MAX)
        self._journal_count = 0

        #: Connection outcome, for the sec 4 disconnected state. None until
        #: the window reports one, which is the honest initial answer.
        self._connected: bool | None = None
        #: The suspended share the Sleep card measured and forwarded, or None
        #: when it has not measured one, with the moment that read happened.
        #: This page never measures it (reading the card's power state is what
        #: wakes it), so the value is one this client took elsewhere and the
        #: stamp is what keeps it from being presented as current forever.
        self._asleep_share: float | None = None
        self._asleep_share_measured_at: str | None = None
        #: The verification record behind the read-back row, so a caller can
        #: assert the state rather than parse the sentence.
        self._readback = Verification.unverified()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(6)

        #: Qt's own scrolling, never a hand-rolled one: the page is taller
        #: than a short window can show, and when it is, the window scrolls
        #: rather than clipping the part that does not fit. Nothing here
        #: measures anything or polls anything.
        self.scroll_area = QScrollArea()
        self.scroll_area.setObjectName("DashboardScroll")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        #: The cards, the header and the trace controls all reflow with the
        #: width (see `_reflow`), so this bar is a backstop rather than the
        #: mechanism: if a page ever ends up a few pixels wider than its
        #: viewport, the content stays reachable instead of being silently
        #: clipped, because a window that hides its own content
        #: misrepresents the card's state.
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        outer.addWidget(self.scroll_area, 1)

        #: The scrollable page itself, holding every card in order.
        self.content = QWidget()
        self.content.setObjectName("DashboardContent")
        body = QVBoxLayout(self.content)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(6)

        #: Wheel gestures over a chart are routed to the scroll area above
        #: (see `_WheelScrollRelay`).
        self._wheel_relay = _WheelScrollRelay(self.scroll_area)

        self.header = DeviceHeader()
        body.addWidget(self.header, 0)

        # -- compact metric cards ------------------------------------------
        #: A grid rather than a row, because the cards reflow with the width
        #: (spec sec 5): three columns at >= `CARD_COLUMNS_WIDE` px, two below
        #: that, one below `CARD_COLUMNS_ONE`. A row of cards that cannot wrap
        #: is a row that gets clipped in a narrow window, which is the same
        #: failure class as a chart drawn on a fabricated axis. Cards never
        #: shrink their type; the grid moves them instead.
        self.gauges: dict[str, MetricValue] = {}
        self.cards: dict[str, MetricCard] = {}
        self._card_grid = QGridLayout()
        self._card_grid.setContentsMargins(0, 0, 0, 0)
        self._card_grid.setSpacing(6)
        self._card_order: list[str] = []
        for title, primary_key, rows in _CARD_SPECS:
            _p_title, primary_unit, lo, hi = _GAUGE_SPECS[primary_key]
            row_specs = []
            for key, label in rows:
                unit = _GAUGE_SPECS[key][1] if key in _GAUGE_SPECS else _STATE_ROW_UNITS[key]
                row_specs.append((key, label, unit))
            card = MetricCard(title, primary_key, primary_unit, (lo, hi), tuple(row_specs))
            self.cards[title] = card
            self._card_order.append(title)
            for key, value in card.values.items():
                self.gauges[key] = value
        self._card_columns = 0
        self._reflow_cards()
        body.addLayout(self._card_grid, 0)

        # -- live trace panel ----------------------------------------------
        trace_panel = QFrame()
        trace_panel.setObjectName("Panel")
        trace_layout = QVBoxLayout(trace_panel)
        trace_layout.setContentsMargins(8, 6, 8, 6)
        trace_layout.setSpacing(4)

        trace_header = QHBoxLayout()
        trace_header.setContentsMargins(0, 0, 0, 0)
        trace_header.setSpacing(8)
        trace_title = QLabel("LIVE TRACE")
        trace_title.setObjectName("CardTitle")
        self._trace_header_label = QLabel("no samples yet")
        self._trace_header_label.setObjectName("TraceHint")
        #: Wraps, like the device header's labels: in a narrow window this
        #: sentence is the longest thing in the row, and a wrapping label has a
        #: minimum width of its longest word, so the row fits by taking a
        #: second line rather than by clipping the window selector beside it.
        self._trace_header_label.setWordWrap(True)
        trace_header.addWidget(trace_title)
        trace_header.addWidget(self._trace_header_label, 1)

        window_label = QLabel("Window:")
        window_label.setObjectName("RowLabel")
        trace_header.addWidget(window_label)
        self.window_combo = QComboBox()
        for window_s in WINDOW_OPTIONS_S:
            self.window_combo.addItem(f"{int(window_s)} s", window_s)
        self.window_combo.setCurrentIndex(WINDOW_OPTIONS_S.index(DEFAULT_WINDOW_S))
        self.window_combo.currentIndexChanged.connect(self._on_window_changed)
        trace_header.addWidget(self.window_combo)

        self.raw_checkbox = QCheckBox("Raw")
        self.raw_checkbox.setToolTip(
            "Show the raw sample polyline instead of the smoothed interpolated trace"
        )
        self.raw_checkbox.toggled.connect(self._on_raw_toggled)
        trace_header.addWidget(self.raw_checkbox)
        trace_layout.addLayout(trace_header)

        self.plots: dict[str, pg.PlotWidget] = {}
        self.curves: dict[str, pg.PlotDataItem] = {}
        self._no_data_items: dict[str, pg.TextItem] = {}
        self._chart_grid = QGridLayout()
        self._chart_grid.setContentsMargins(0, 0, 0, 0)
        self._chart_grid.setSpacing(6)
        for i, key in enumerate(_CHART_METRICS):
            title, unit, lo, hi = _GAUGE_SPECS[key]
            plot = pg.PlotWidget(title=f"{title} ({unit})")
            plot.showGrid(x=True, y=True, alpha=0.2)
            plot.setBackground("#171a21")
            #: A floor on the chart's height: below it the title and the
            #: axes stop being legible, so a short window scrolls the page
            #: rather than squeezing the charts into a sliver.
            plot.setMinimumHeight(MIN_CHART_HEIGHT)
            #: The chart takes whatever height the grid gives it and asks
            #: for nothing for itself. pyqtgraph's own preferred height is
            #: large, and because these cards hold word-wrapped labels the
            #: page has a height-for-width: with the plots' preference in
            #: play the scroll area sized the page to the charts' wishes
            #: instead of to the window, so the page was always taller than
            #: the window and always scrolled.
            plot.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored)
            #: The plot's own view (the scene view, not the view box) is
            #: told to leave wheel events alone too: a chart with a fixed y
            #: range has no zoom worth having, and the relay above already
            #: gives the gesture to the page.
            plot.mouseEnabled = False
            #: Wheel gestures over a chart belong to the page, not to the
            #: plot (see `_WheelScrollRelay`).
            plot.viewport().installEventFilter(self._wheel_relay)
            plot.getAxis("left").setPen(pg.mkPen("#b7bcc7"))
            bottom_axis = plot.getAxis("bottom")
            bottom_axis.setPen(pg.mkPen("#b7bcc7"))
            #: Fixed tick set only (W6c spec item 3): no auto range, no
            #: auto SI-prefix relabeling as the values change each frame.
            bottom_axis.enableAutoSIPrefix(False)
            #: Pin the y range to this metric's own display bounds. Without
            #: this an empty chart falls back to pyqtgraph's default 0..1
            #: view and renders ticks at 0.2/0.4/0.6/0.8, which reads as a
            #: real "0.2 to 0.8 RPM" fan axis and is a lie about the state.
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
            #: addItem goes through the PlotItem here: PlotWidget.addItem
            #: takes only *args, so passing ignoreBounds to it raises
            #: TypeError.
            plot_item.addItem(no_data, ignoreBounds=True)
            self._no_data_items[key] = no_data
            self.plots[key] = plot
            self.curves[key] = curve
            self._chart_grid.addWidget(plot, i // 2, i % 2)
        trace_layout.addLayout(self._chart_grid, 1)
        body.addWidget(trace_panel, 1)
        self._apply_window_axis()

        # -- Runtime PM panel + journal -------------------------------------
        #: The two columns fill the row's width in the stated
        #: PM_PANEL_STRETCH : JOURNAL_PANEL_STRETCH proportion and its full
        #: height (their size policies are Expanding), so the row has no
        #: dead region between them at any window size.
        bottom_row = QHBoxLayout()
        bottom_row.setContentsMargins(0, 0, 0, 0)
        bottom_row.setSpacing(6)
        self.pm_panel = self._build_pm_panel()
        self.journal_panel = self._build_journal_panel()
        bottom_row.addWidget(self.pm_panel, PM_PANEL_STRETCH)
        bottom_row.addWidget(self.journal_panel, JOURNAL_PANEL_STRETCH)
        #: Exposed so a test can assert the row's own geometry (and its
        #: spacing) rather than guessing it.
        self.bottom_row = bottom_row
        body.addLayout(bottom_row, 0)

        self.scroll_area.setWidget(self.content)
        name_control(self.scroll_area, "Dashboard content", "Scroll through GPU telemetry, runtime PM, and the daemon journal")
        name_control(self.window_combo, "Live trace time window", "Choose how many recent seconds of telemetry the charts show")
        name_control(self.window_combo.view(), "Live trace window choices", "Choose the chart time window in seconds")
        name_control(self.raw_checkbox, "Show raw telemetry trace", "Show raw samples instead of smoothed traces")
        name_control(self.journal_toggle, "Toggle daemon journal", "Show or hide daemon event log lines")
        name_control(self.journal_view, "Daemon journal", "Read daemon events in chronological order")
        self._trace_header_label.setAccessibleName("Live trace status")
        for key, plot in self.plots.items():
            title = _GAUGE_SPECS[key][0]
            name_control(plot, f"{title} trace", f"Visual telemetry history for {title}; current value appears in the metric card")
            plot.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            plot.viewport().setFocusPolicy(Qt.FocusPolicy.NoFocus)
        set_tab_chain(
            self.scroll_area, self.window_combo, self.raw_checkbox,
            self.journal_toggle, self.journal_view,
        )

        self._render_power_pill()
        self._update_trace_header()
        self._render_readback()
        self._render_asleep_share()

        self._render_interval_ms = max(1, round(1000.0 / render_fps))
        self._render_timer = QTimer(self)
        self._render_timer.setInterval(self._render_interval_ms)
        self._render_timer.timeout.connect(self._on_render_tick)

    # -- construction helpers ---------------------------------------------

    def _card_columns_for_width(self, width: int) -> int:
        """The column count the card grid should use at `width` px."""
        if width >= CARD_COLUMNS_WIDE:
            return 3
        if width >= CARD_COLUMNS_ONE:
            return 2
        return 1

    def _reflow_cards(self) -> None:
        """Re-place the metric cards for the current width.

        Only the cards need this: their arrangement genuinely changes with the
        width, and the header and the trace header handle a narrow window by
        wrapping their own labels instead. Idempotent, so a resize storm does
        not churn the grid. Re-reading the window width is not a device read
        and starts no timer.
        """
        columns = self._card_columns_for_width(self.width())
        if columns == self._card_columns:
            return
        self._card_columns = columns
        for index, title in enumerate(self._card_order):
            card = self.cards[title]
            self._card_grid.removeWidget(card)
            self._card_grid.addWidget(card, index // columns, index % columns)
        for column in range(max(3, columns)):
            self._card_grid.setColumnStretch(column, 1 if column < columns else 0)
        for row in range(len(self._card_order)):
            self._card_grid.setRowStretch(row, 0)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt's spelling
        super().resizeEvent(event)
        self._reflow_cards()

    def _build_pm_panel(self) -> QFrame:
        """The Runtime PM card: the daemon's own account of the card's power
        management, with the one exception the card's note names.

        Every row here is what the daemon reported, except `asleep share`,
        which is this client's own read of the card (made on the Sleep card's
        Refresh, then forwarded with the moment it was measured). That row
        says who measured it and how old it is, because a client-measured
        value must not borrow the daemon's provenance or pass itself off as
        current.

        It fills its row's full height (Expanding), so the row it shares
        with the journal pane has no dead region: the width split between
        the two is the row's stated PM_PANEL_STRETCH : JOURNAL_PANEL_STRETCH.
        """
        panel = QFrame()
        panel.setObjectName("Panel")
        panel.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 7, 10, 7)
        layout.setSpacing(3)

        title = QLabel("RUNTIME PM")
        title.setObjectName("CardTitle")
        layout.addWidget(title)
        note = QLabel("daemon-reported; the asleep share is this client's own measurement")
        note.setObjectName("RowLabel")
        #: Wrapped, not clipped: this sentence states which values in the card
        #: came from where, and half of it is exactly the part a reader needs
        #: (the asleep share is not the daemon's). Exposed as `pm_note_text()`
        #: so a test can assert the provenance claim rather than only the row.
        note.setWordWrap(True)
        self.pm_note = note
        layout.addWidget(note)

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(2)
        grid.setColumnStretch(1, 1)
        self._pm_rows: dict[str, QLabel] = {}
        initials = {
            "telemetry": NO_SAMPLES_YET,
            "daemon_state": UNKNOWN_TEXT,
            "readback": NO_READBACK_YET,
            "asleep_share": NO_ASLEEP_SHARE_YET,
            "latest_wake": NO_WAKE_REPORTED,
        }
        for row, (key, label) in enumerate(_PM_ROWS):
            row_label = QLabel(label)
            row_label.setObjectName("RowLabel")
            initial = initials[key]
            value_label = QLabel(initial)
            value_label.setProperty("numeric", "true")
            value_label.setWordWrap(True)
            value_label.setAccessibleName(label)
            value_label.setAccessibleDescription(initial)
            value_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            if key == "readback":
                # The verification line is the one row whose whole job is to
                # state how fresh the read-back is, so it carries the sec 4
                # treatment rather than the plain numeric one.
                value_label.setObjectName("VerificationLine")
            grid.addWidget(row_label, row, 0)
            grid.addWidget(value_label, row, 1)
            self._pm_rows[key] = value_label
        layout.addLayout(grid)

        self._wake_history_label = QLabel("")
        self._wake_history_label.setObjectName("WakeHistory")
        self._wake_history_label.setWordWrap(True)
        self._wake_history_label.setAccessibleName("Earlier GPU wake events")
        layout.addWidget(self._wake_history_label)
        return panel

    def _build_journal_panel(self) -> QFrame:
        """The journal card: the `daemon_log` notifications the bridge
        already delivers, collapsed by default, newest at the bottom.

        Like the Runtime PM panel it fills its row's full height, so the
        two columns share the row (3:2 of the width) with no dead region
        between them.
        """
        panel = QFrame()
        panel.setObjectName("Panel")
        panel.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 7, 10, 7)
        layout.setSpacing(3)

        self.journal_toggle = QPushButton(self._journal_label_text())
        self.journal_toggle.setCheckable(True)
        self.journal_toggle.setChecked(False)
        self.journal_toggle.setToolTip("Show or hide the daemon's log lines")
        self.journal_toggle.toggled.connect(self._on_journal_toggled)
        layout.addWidget(self.journal_toggle)

        self.journal_view = QPlainTextEdit()
        self.journal_view.setObjectName("JournalView")
        self.journal_view.setReadOnly(True)
        self.journal_view.setMaximumBlockCount(JOURNAL_MAX_LINES)
        self.journal_view.setPlaceholderText("no daemon log lines received yet")
        self.journal_view.setVisible(False)
        self.journal_view.setMinimumHeight(96)
        layout.addWidget(self.journal_view)
        # Keep the toggle at the top of the card rather than letting the
        # layout centre it in whatever height the bottom row ends up with.
        layout.addStretch(1)
        return panel

    # -- public API --------------------------------------------------------

    def set_gpu(self, gpu_id: str | None) -> None:
        """Select which GPU's samples this HUD renders; samples for any
        other gpu id are ignored by `on_telemetry`. Switching GPUs clears
        the rolling history, the daemon state and the wake history so old
        data from a different card never bleeds into the new view."""
        if gpu_id == self._gpu:
            return
        self._gpu = gpu_id
        self._sample_count = 0
        self._was_awake = None
        self._last_sample_ts = None
        self._last_sample_wall = None
        self._last_sample_stale_s = None
        self._max_stale_s = 0.0
        self._last_deferred_reason = None
        self._awake = None
        self._power_hold = None
        self._state = None
        self._wake_lines.clear()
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
            if key in self._gauge_ema:
                self._gauge_ema[key] = None
        set_status_text(self._pm_rows["telemetry"], NO_SAMPLES_YET)
        set_status_text(self._pm_rows["daemon_state"], UNKNOWN_TEXT)
        self._wake_lines.clear()
        self._render_wake_history()
        self._render_power_pill()
        self._update_trace_header()
        self._set_no_data_visible(True)
        # A different card has not been read back here, and any share the
        # previous card measured does not describe this one.
        self._asleep_share = None
        self._asleep_share_measured_at = None
        self._render_readback()
        self._render_asleep_share()

    def set_gpu_info(self, info: GpuInfo | None) -> None:
        """The device identity for the header strip, from `list_gpus`."""
        if info is None:
            self.header.set_device(None, None)
            return
        self.header.set_device(info.name, _address_text(info))

    @Slot(str, str, str)
    def set_daemon_pill(self, text: str, state: str = PILL_UNKNOWN, tooltip: str = "") -> None:
        """Slot for `ConnectionBanner.pill_changed`: the compact daemon pill
        repeats the banner's own wording instead of inventing a second
        description of the same connection state."""
        _set_pill(self.header.daemon_pill, f"daemon: {text}", state, tooltip)

    def set_guard_holding(self, holding: bool | None) -> None:
        """Whether the daemon's VRAM eviction guard is currently holding
        this card awake, as reported in its `daemon_status`. `None` means
        the daemon has not said, and the pill then claims nothing."""
        self._power_hold = holding
        self._render_power_pill()

    def set_daemon_version(self, text: str) -> None:
        """The daemon's version, for the device header (spec sec 5)."""
        self.header.set_version(text)

    def set_connected(self, connected: bool) -> None:
        """Record the connection outcome. While disconnected every value on
        this page is in the sec 4 disconnected state: nothing can have been
        read back, so nothing may look current."""
        self._connected = connected
        self._render_readback()

    def set_disconnected(self, _reason: str = "") -> None:
        """Slot for `IpcBridge.disconnected`."""
        self._connected = False
        self._render_readback()

    def set_asleep_share(self, fraction: float | None, *, measured_at: str | None = None) -> None:
        """Render the suspended share the Sleep card measured (0..1), or the
        placeholder when it has not measured one.

        This page never measures it: reading the card's power state is what
        wakes it. The number and the moment it was measured travel here from
        the one place that did the read, on an explicit user action, and
        `measured_at` is that moment (`PmDiagnosis.measured_at`). The row
        names this client as the measurer and carries the age, so a
        client-measured value cannot sit on the Dashboard under the card's
        daemon-provenance note with no age at all. Without a stamp the row
        says the time was not reported rather than implying the value is
        current.
        """
        self._asleep_share = None if fraction is None else float(fraction)
        self._asleep_share_measured_at = measured_at
        self._render_asleep_share()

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

    def metric_text(self, key: str) -> str:
        """The exact text one metric (card value or row) is showing."""
        gauge = self.gauges.get(key)
        return gauge.text() if gauge is not None else UNKNOWN_TEXT

    # -- header / panel text (read by tests and by the window) -------------

    def daemon_pill_text(self) -> str:
        return self.header.daemon_pill.text()

    def power_pill_text(self) -> str:
        return self.header.power_pill.text()

    def power_pill_state(self) -> str:
        return str(self.header.power_pill.property("state") or PILL_UNKNOWN)

    def header_name_text(self) -> str:
        return self.header.name_label.text()

    def header_address_text(self) -> str:
        return self.header.address_label.text()

    def header_version_text(self) -> str:
        """The daemon version the header is showing ("" until it reports)."""
        return self.header.version_label.text()

    def readback_text(self) -> str:
        """The verification sentence for the daemon's read-back (sec 4)."""
        return self._pm_rows["readback"].text()

    def readback_state(self) -> str:
        """The sec 4 state behind that sentence, as its own word."""
        return self._readback.state.value

    def readback_verification(self) -> Verification:
        """The whole verification record, for callers that want the age."""
        return self._readback

    def asleep_share_text(self) -> str:
        """The suspended share row as rendered."""
        return self._pm_rows["asleep_share"].text()

    def pm_note_text(self) -> str:
        """The Runtime PM card's provenance note, as rendered.

        Exposed because the note is a claim about where the card's values came
        from, and the asleep share row is not the daemon's: a test has to be
        able to read the claim, not just the value it qualifies.
        """
        return self.pm_note.text()

    def trace_header_text(self) -> str:
        """The live trace card's plain-words statement of the sampling
        discipline, derived from the daemon's own `stale_s` and the
        subscribed rate the bridge asked for."""
        return self._trace_header_label.text()

    def pm_rows(self) -> dict[str, str]:
        """The Runtime PM panel's rows as currently rendered."""
        return {key: label.text() for key, label in self._pm_rows.items()}

    def wake_history_lines(self) -> list[str]:
        """Wake reports remembered, newest first."""
        return list(self._wake_lines)

    def journal_lines(self) -> list[str]:
        """The daemon log lines currently in the journal pane."""
        return [line for line in self.journal_view.toPlainText().splitlines() if line]

    def journal_count(self) -> int:
        return self._journal_count

    def journal_is_collapsed(self) -> bool:
        """True while the journal body is hidden, which is the default.

        Keyed on the toggle rather than on the widget's on-screen
        visibility, so it gives the same answer whether or not the window
        is currently shown.
        """
        return not self.journal_toggle.isChecked()

    # -- telemetry ---------------------------------------------------------

    @Slot(object)
    def on_telemetry(self, sample: TelemetrySample) -> None:
        if self._gpu is not None and sample.gpu != self._gpu:
            return
        self._sample_count += 1
        self._last_sample_ts = sample.ts
        self._last_sample_wall = time.monotonic()
        self._last_sample_stale_s = float(sample.stale_s)
        self._max_stale_s = max(self._max_stale_s, float(sample.stale_s))
        self._last_deferred_reason = sample.read_deferred_reason or None

        raw_values = {
            "junction_c": sample.temp_c.junction,
            "edge_c": sample.temp_c.edge,
            "memory_c": sample.temp_c.memory,
            "power_w": sample.power_w,
            "fan_rpm": sample.fan_rpm,
            "gfx_mhz": sample.clock_mhz.gfx,
            "mem_mhz": sample.clock_mhz.mem,
            "busy_pct": sample.busy_pct,
        }
        for key, raw in raw_values.items():
            smoothed = ema_update(self._gauge_ema[key], raw, GAUGE_EMA_ALPHA)
            self._gauge_ema[key] = smoothed
            self.gauges[key].set_value(smoothed)

        self._awake = bool(sample.awake)
        self._render_power_pill()
        self._render_telemetry_row(sample)
        self._update_trace_header()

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

    @Slot(object)
    def on_state(self, state: GpuState) -> None:
        """Slot for `IpcBridge.state` (`state_changed`), and fed once from a
        `get_state` on GPU selection: the daemon's own read-back of what is
        applied, which is where this page's tuned offset and power cap come
        from. Nothing here is measured by this process."""
        if self._gpu is not None and state.gpu != self._gpu:
            return
        self._state = state
        cap = state.power_cap_w
        offset = state.voltage_offset_mv
        self.gauges["power_cap_w"].set_value(cap)
        self.gauges["voltage_offset_mv"].set_value(offset)
        set_status_text(self._pm_rows["daemon_state"], self._tuned_text())
        # The read-back now carries a verification state and a time, so a
        # stale reading cannot pass for a current one (spec sec 4).
        self._render_readback()
        # The offset is what a wake line names, so re-render the wake report
        # once the daemon's state has caught up with it.
        self._render_wake_history()

    @Slot(dict)
    def on_watchdog(self, event: dict) -> None:
        """Slot for `IpcBridge.watchdog` (`NOTIFY_WATCHDOG`). Only the wake
        report belongs here (`event: "woke"` with `reapplied`); the thermal
        and driver-reset events are the alert bar's business."""
        if event.get("event") != WATCHDOG_EVENT_WOKE:
            return
        if self._gpu is not None and event.get("gpu") not in (None, self._gpu):
            return
        self._wake_lines.appendleft(self._wake_line(event))
        self._render_wake_history()

    @Slot(dict)
    def on_daemon_log(self, entry: dict) -> None:
        """Slot for `IpcBridge.log` (`NOTIFY_DAEMON_LOG`): the journal tail,
        newest at the bottom, bounded at `JOURNAL_MAX_LINES`."""
        level = str(entry.get("level", "info"))
        message = str(entry.get("message", ""))
        self._journal_count += 1
        self.journal_view.appendPlainText(f"[{level}] {message}")
        scrollbar = self.journal_view.verticalScrollBar()
        if scrollbar is not None:
            scrollbar.setValue(scrollbar.maximum())
        self.journal_toggle.setText(self._journal_label_text())
        self.journal_toggle.setAccessibleDescription(
            f"Show or hide daemon journal; {self._journal_label_text()}"
        )

    # -- rendering helpers -------------------------------------------------

    def _render_readback(self) -> None:
        """Render the sec 4 state of the daemon's read-back.

        Driven only by what the daemon last sent plus this process's own clock:
        no timer here reads anything, and the render loop calling this only
        recomputes an age from a stamp it was already given. A read-back with
        no stamp is shown as unverified rather than as current, which is the
        honest degradation the spec asks for.
        """
        if self._connected is False:
            verification = Verification.disconnected()
        elif self._state is None:
            verification = Verification.unverified()
        else:
            verification = Verification.from_stamp(
                self._state.verified_at,
                asleep=self._state.runtime_pm.status == RUNTIME_PM_SUSPENDED,
            )
        self._readback = verification
        label = self._pm_rows["readback"]
        # Only touch the widget when the sentence actually changed: this runs
        # from the ~30 fps render loop, and a repolish every frame would be
        # work for nothing.
        if label.text() != verification.text or label.property("state") != verification.state.value:
            set_status_text(label, verification.text)
            label.setProperty("state", verification.state.value)
            _repolish(label)

    def _render_asleep_share(self) -> None:
        """Render the suspended share the Sleep card measured, or the
        placeholder. Never a guess, never a measured-zero standing in for
        "not measured".

        The row states who measured it and how long ago, because this is the
        one value in this card that is this client's own reading rather than
        the daemon's: without that, the value could sit here indefinitely
        under the card's daemon-provenance note with nothing to say it is old.
        Only touched when the sentence changes, since the render loop calls
        it every frame.
        """
        label = self._pm_rows["asleep_share"]
        if self._asleep_share is None:
            text = NO_ASLEEP_SHARE_YET
            tooltip = "The Sleep card measures this on an explicit Refresh; it has not yet."
        else:
            pct = max(0.0, min(1.0, self._asleep_share)) * 100.0
            text = f"{pct:.0f} % of the card's time spent asleep {self._asleep_share_age_text()}"
            tooltip = (
                "Measured by this client's own read of the card on the Sleep card's "
                "Refresh button, then forwarded here. The daemon did not report it."
            )
        if label.text() != text:
            set_status_text(label, text)
        if label.toolTip() != tooltip:
            label.setToolTip(tooltip)

    def _asleep_share_age_text(self) -> str:
        """Who measured the suspended share, and how long ago, as words.

        An unreadable or absent stamp says so instead of implying the value
        is current: this is a client-side measurement, so the age is the only
        thing that keeps it honest on a page that is otherwise the daemon's
        account of the card.
        """
        parsed = parse_stamp(self._asleep_share_measured_at)
        if parsed is None:
            return "(measured by this client; time not reported)"
        age_s = max(0.0, (datetime.now() - parsed).total_seconds())
        return f"(measured by this client {human_age(age_s)})"

    def _render_power_pill(self) -> None:
        """Render the power-state pill, and claim nothing it was not told."""
        if self._awake is None:
            _set_pill(
                self.header.power_pill,
                f"power: {PILL_UNKNOWN}",
                PILL_UNKNOWN,
                "no telemetry has arrived yet",
            )
            return
        if not self._awake:
            _set_pill(
                self.header.power_pill,
                "power: asleep (runtime-suspended)",
                PILL_ASLEEP,
                "the daemon reports the card runtime-suspended",
            )
            return
        if self._power_hold is True:
            _set_pill(
                self.header.power_pill,
                "power: active, held awake",
                PILL_HELD,
                "the daemon's VRAM eviction guard is holding the card awake on purpose",
            )
            return
        detail = "the daemon reports the card active"
        if self._power_hold is None:
            detail += "; it has not reported whether the eviction guard is holding it"
        _set_pill(self.header.power_pill, "power: active", PILL_ACTIVE, detail)

    def _render_telemetry_row(self, sample: TelemetrySample) -> None:
        state = "awake" if sample.awake else "asleep (runtime-suspended)"
        text = f"{state}, last sample ts={sample.ts:.1f}"
        if sample.stale_s > 0.0:
            text += f", a reading the daemon is holding ({sample.stale_s:.0f} s old)"
        if sample.read_deferred_reason:
            text += f"\nwhy: {sample.read_deferred_reason}"
        set_status_text(self._pm_rows["telemetry"], text)

    def _tuned_text(self) -> str:
        """The daemon's tuned values, as its own state response carries
        them, or the placeholder when it has not reported any."""
        state = self._state
        if state is None:
            return UNKNOWN_TEXT
        parts: list[str] = []
        if state.voltage_offset_mv is not None:
            parts.append(f"{int(state.voltage_offset_mv):+d} mV")
        if state.power_cap_w is not None:
            parts.append(f"{state.power_cap_w:g} W")
        if not parts:
            return UNKNOWN_TEXT
        return "tuned to " + " / ".join(parts)

    def _wake_line(self, event: dict) -> str:
        """One wake report as a readable line. `reapplied` decides between
        the two honest outcomes; when the daemon did re-apply and we know
        the offset it re-applied, the line names it."""
        reapplied = event.get("reapplied")
        if reapplied is True:
            offset = self._state.voltage_offset_mv if self._state is not None else None
            if offset is None:
                return "woke and re-applied the tuning"
            return f"woke and re-applied {int(offset):+d} mV"
        if reapplied is False:
            return "woke and re-apply FAILED"
        return "woke from runtime suspend (no re-apply result reported)"

    def _render_wake_history(self) -> None:
        set_status_text(self._pm_rows["latest_wake"],
            self._wake_lines[0] if self._wake_lines else NO_WAKE_REPORTED
        )
        if len(self._wake_lines) > 1:
            older = "\n".join(f"  {line}" for line in list(self._wake_lines)[1:])
            set_status_text(self._wake_history_label, f"older wakes:\n{older}")
        else:
            set_status_text(self._wake_history_label, "")

    def _subscribed_hz(self) -> float | None:
        """The notification rate the bridge has asked the daemon for, read
        from the bridge's own local bookkeeping. Reading it never touches
        the daemon and never touches hardware, which is why the trace header
        can state the cadence without anyone polling anything."""
        if self._bridge is None or self._gpu is None:
            return None
        getter = getattr(self._bridge, "subscribed_hz", None)
        if getter is None:
            return None
        try:
            return getter(self._gpu)
        except Exception:  # noqa: BLE001 - an unreadable cadence is not fatal
            log.debug("could not read the subscribed telemetry rate", exc_info=True)
            return None

    def _interval_text(self) -> str:
        hz = self._subscribed_hz()
        if hz is None or hz <= 0:
            return "at the daemon's chosen rate"
        return f"every {1.0 / hz:.1f} s"

    def _update_trace_header(self) -> None:
        """State the sampling discipline in plain words, from what actually
        arrived: the rate the bridge subscribed at, and how old the reading
        in the last sample is (the daemon's own `stale_s` plus the time
        since it arrived). When the daemon is holding a reading it says why,
        in its own words, and those are repeated here verbatim rather than
        re-worded by this page."""
        if self._last_sample_stale_s is None:
            set_status_text(self._trace_header_label,
                "no samples yet; this view never reads the sensors itself"
            )
            return
        elapsed = max(0.0, time.monotonic() - (self._last_sample_wall or 0.0))
        age = self._last_sample_stale_s + elapsed
        interval = self._interval_text()
        if self._last_sample_stale_s > 0.0:
            held = (
                f"notifying {interval}, holding a {age:.0f} s old reading so the card can sleep "
                f"(longest real gap seen: {self._max_stale_s:.0f} s)"
            )
            if self._last_deferred_reason:
                held += f"\n{self._last_deferred_reason}"
            set_status_text(self._trace_header_label, held)
            return
        set_status_text(self._trace_header_label,
            f"notifying {interval}, last real sensor read {age:.0f} s ago"
        )

    def _journal_label_text(self) -> str:
        if self._journal_count <= 0:
            return "Journal: no events yet"
        plural = "event" if self._journal_count == 1 else "events"
        return f"Journal: {self._journal_count} {plural}"

    @Slot(bool)
    def _on_journal_toggled(self, checked: bool) -> None:
        self.journal_view.setVisible(checked)

    # -- render loop -------------------------------------------------------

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
        and again only when the window selector changes, never on every
        render tick, so the axis never appears to move on its own.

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
        # Recomputed from a stamp the daemon already sent plus this process's
        # own clock: a read-back's age grows on screen without anything being
        # read again, which is the whole reason the stamp is on the wire.
        # Same for the asleep share, whose stamp records when this client
        # measured it rather than when it was forwarded here.
        self._render_readback()
        self._render_asleep_share()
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

"""tests/test_dashboard_short_window.py: the Dashboard in a window shorter
than the page it wants.

The compositor gave the app 1181x608 (the window asks for 1200x800), and
the Dashboard silently clipped the second row of strip charts: no
scrollbar, no way to reach them. A window that hides its own content
misrepresents the card's state, which is the same failure class as an axis
that displays a fabricated scale, so this module pins the two properties
that fix it:

  * the page uses Qt's own scrolling (a `QScrollArea` around one content
    widget) and never shrinks a chart below `MIN_CHART_HEIGHT`, so at every
    tested size all four charts, their titles and their axes are reachable,
    either inside the viewport or by scrolling within the page;
  * a wheel gesture over a chart scrolls the page instead of being
    swallowed by the plot (these charts have a fixed y range and no mouse
    interaction, so there is no zoom worth having);
  * the Runtime PM panel and the journal pane share their row in the stated
    `PM_PANEL_STRETCH` : `JOURNAL_PANEL_STRETCH` proportion and both fill
    its height, so there is no dead region between them.

Everything here is offscreen geometry. Nothing reads a sensor, and the
no-sensor-read property itself is still driven by
tests/test_dashboard_density.py.
"""

from __future__ import annotations

import pytest

pytest.importorskip("pytestqt")

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QApplication

from client.ui.main_window import MainWindow
from client.ui.widgets.telemetry_hud import (
    JOURNAL_PANEL_STRETCH,
    MIN_CHART_HEIGHT,
    PM_PANEL_STRETCH,
    TelemetryHud,
)

#: (metric key, the exact title the chart draws) for the four strip charts,
#: in the page's own order.
CHARTED = (
    ("junction_c", "Junction Temp (\u00b0C)"),
    ("power_w", "Power (W)"),
    ("fan_rpm", "Fan Speed (RPM)"),
    ("gfx_mhz", "GFX Clock (MHz)"),
)

#: Every window size this page must survive: the widths the compositor
#: actually hands it (1181 is what a 1200px request became) and the short
#: heights below, including 608, the height that clipped the chart row.
TEST_SIZES = (
    (1181, 800),
    (900, 800),
    (1181, 700),
    (900, 700),
    (1181, 608),
    (900, 608),
    (1181, 560),
    (900, 560),
    (1181, 480),
    (900, 480),
)

#: The smallest window in the matrix, used for the "titles are still there"
#: assertion.
SMALLEST_SIZE = (900, 480)

#: How much horizontal dead space is tolerated between the Runtime PM panel
#: and the journal pane (the row's own spacing is the only gap expected).
GAP_TOLERANCE_PX = 8

#: How far off the row's edges a column's geometry may be, px.
EDGE_TOLERANCE_PX = 2

#: One wheel notch, in the units QScrollBar values are counted in here.
WHEEL_NOTCH = 120


def _dashboard_at(qtbot, width: int, height: int, **kwargs) -> TelemetryHud:
    """One offscreen Dashboard, laid out at exactly the size under test."""
    hud = TelemetryHud(**kwargs)
    qtbot.addWidget(hud)
    hud.resize(width, height)
    hud.show()
    qtbot.waitExposed(hud)
    QApplication.processEvents()
    assert (hud.width(), hud.height()) == (width, height), (
        "the page must be laid out at the size under test, not clamped to a larger minimum"
    )
    return hud


def _title_text(hud: TelemetryHud, metric: str) -> str:
    """The exact title the chart is drawing, from the plot item's own
    title label (not the metric key it was built from)."""
    return str(hud.plots[metric].getPlotItem().titleLabel.text)


def _scroll_showing(hud: TelemetryHud, widget) -> int:
    """How far the page has to be scrolled for `widget` to be fully inside
    the viewport, clamped to the scrollable range."""
    bar = hud.scroll_area.verticalScrollBar()
    top = widget.mapTo(hud.content, QPoint(0, 0)).y()
    viewport_h = hud.scroll_area.viewport().height()
    return max(0, min(top, top + widget.height() - viewport_h, bar.maximum()))


def _inside_viewport(hud: TelemetryHud, widget) -> bool:
    """True when `widget`'s whole rect sits inside the page's visible
    viewport right now, mapped through the content widget so this is real
    geometry rather than a visibility flag."""
    top_left = widget.mapTo(hud.scroll_area.viewport(), QPoint(0, 0))
    viewport = hud.scroll_area.viewport().rect()
    return (
        top_left.x() >= viewport.left()
        and top_left.y() >= viewport.top()
        and top_left.x() + widget.width() <= viewport.right() + 1
        and top_left.y() + widget.height() <= viewport.bottom() + 1
    )


def _widget_rect_in(hud: TelemetryHud, widget, ancestor) -> list[int]:
    """`widget`'s rect as [x, y, w, h] in `ancestor`'s coordinates."""
    top_left = widget.mapTo(ancestor, QPoint(0, 0))
    return [top_left.x(), top_left.y(), widget.width(), widget.height()]


def _wheel_event(delta_y: int) -> QWheelEvent:
    """One non-spontaneous wheel notch, as Qt delivers it to a widget."""
    position = QPointF(40.0, 40.0)
    return QWheelEvent(
        position,
        position,
        QPoint(0, 0),
        QPoint(0, delta_y),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.ScrollUpdate,
        False,
    )


# ---------------------------------------------------------------------------
# Nothing is clipped: every chart is present and reachable at every size.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("width,height", TEST_SIZES)
def test_every_tested_size_presents_every_chart(qtbot, width, height):
    """At each size the page either fits or scrolls, and either way all four
    charts keep a usable height and can be brought fully into view, titles
    and axes included."""
    hud = _dashboard_at(qtbot, width, height)
    bar = hud.scroll_area.verticalScrollBar()
    viewport_h = hud.scroll_area.viewport().height()
    content_h = hud.content.height()

    # Qt's own scrolling, sizing the single page widget.
    assert hud.scroll_area.widgetResizable() is True
    assert hud.scroll_area.widget() is hud.content

    # The page is not allowed to be taller than the window without also
    # being scrollable to its own bottom.
    if content_h > viewport_h:
        assert bar.maximum() >= content_h - viewport_h, (
            f"the page is {content_h} tall in a {viewport_h} viewport but only scrolls {bar.maximum()}"
        )
    else:
        assert bar.maximum() == 0
        assert content_h == viewport_h

    for metric, title in CHARTED:
        plot = hud.plots[metric]
        assert plot.height() >= MIN_CHART_HEIGHT, f"{metric} collapsed to {plot.height()} px"
        assert _title_text(hud, metric) == title

        # Scrolling to this chart brings the whole chart, title and axes
        # included, into the viewport.
        bar.setValue(_scroll_showing(hud, plot))
        QApplication.processEvents()
        assert _inside_viewport(hud, plot), f"{metric} is clipped at {width}x{height}"

        # ... and it is still the same chart: fixed ticks, its own y range.
        assert len(hud.axis_ticks(metric)) == 5
        assert hud.axis_ticks(metric)[-1][1] == "now"
        assert hud.chart_y_range(metric) is not None

    bar.setValue(0)


@pytest.mark.parametrize("width,height", TEST_SIZES)
def test_the_scrollable_range_reaches_the_bottom_of_the_page(qtbot, width, height):
    """The Runtime PM row is the page's last row: scrolling to the bottom
    has to put it, all of it, inside the viewport."""
    hud = _dashboard_at(qtbot, width, height)
    bar = hud.scroll_area.verticalScrollBar()
    bar.setValue(bar.maximum())
    QApplication.processEvents()

    for widget in (hud.pm_panel, hud.journal_panel):
        assert _inside_viewport(hud, widget), f"{widget.objectName()} is unreachable at {width}x{height}"

    # The page's own bottom is inside the viewport at the maximum scroll.
    content_top = hud.content.mapTo(hud.scroll_area.viewport(), QPoint(0, 0)).y()
    assert content_top + hud.content.height() <= hud.scroll_area.viewport().height() + 1


def test_the_four_chart_titles_are_present_and_readable_at_the_smallest_size(qtbot):
    """The smallest tested window still names every chart, and each title
    sits inside its own chart's drawn area (a title clipped off the top of
    its chart would be as invisible as a missing one)."""
    hud = _dashboard_at(qtbot, *SMALLEST_SIZE)
    bar = hud.scroll_area.verticalScrollBar()

    for metric, title in CHARTED:
        assert _title_text(hud, metric) == title, metric
        plot = hud.plots[metric]
        # The title label and the bottom axis are both inside the plot's own
        # viewport rect, so neither can be cut off by the chart's edges.
        for item, name in ((plot.getPlotItem().titleLabel, "title"), (plot.getAxis("bottom"), "x axis")):
            rect = plot.mapFromScene(item.sceneBoundingRect()).boundingRect()
            # The scene rect of a graphics item rounds outwards, so allow a
            # pixel or two at the chart's own edge.
            area = plot.viewport().rect().adjusted(-2, -2, 2, 2)
            assert area.contains(rect), f"{metric} {name} is outside its chart"

        bar.setValue(_scroll_showing(hud, plot))
        QApplication.processEvents()
        assert _inside_viewport(hud, plot), metric


def test_the_page_minimum_is_no_taller_than_the_smallest_tested_window(qtbot):
    """A page whose own minimum height is taller than the window gets
    clipped by it (that is exactly what happened at 1181x608). The page's
    minimum is the scroll area's, so the window can always be that short."""
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    assert hud.minimumSizeHint().height() <= SMALLEST_SIZE[1]


def test_the_window_at_the_compositors_size_presents_the_whole_dashboard(qtbot):
    """The real defect: the compositor gave the window 1181x608 and the page
    clipped its second chart row. The window takes that size, and the page
    inside it fits or scrolls, with every chart at a usable height."""
    from client.ipc_client import IpcBridge

    bridge = IpcBridge("/nonexistent/tunerd.sock")
    try:
        window = MainWindow(bridge, mock=True)
        qtbot.addWidget(window)
        window.resize(1181, 608)
        window.show()
        qtbot.waitExposed(window)
        QApplication.processEvents()

        assert window.height() == 608, "the window must be able to take the size it is given"
        hud = window.telemetry_hud
        assert hud.minimumSizeHint().height() <= hud.height()

        bar = hud.scroll_area.verticalScrollBar()
        viewport_h = hud.scroll_area.viewport().height()
        if hud.content.height() > viewport_h:
            assert bar.maximum() >= hud.content.height() - viewport_h

        for metric, _title in CHARTED:
            plot = hud.plots[metric]
            assert plot.height() >= MIN_CHART_HEIGHT, metric
            bar.setValue(_scroll_showing(hud, plot))
            QApplication.processEvents()
            assert _inside_viewport(hud, plot), metric
    finally:
        bridge.close()


# ---------------------------------------------------------------------------
# The Runtime PM row: two columns, no dead region.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("width,height", TEST_SIZES)
def test_runtime_pm_and_journal_share_their_row_without_a_dead_gap(qtbot, width, height):
    hud = _dashboard_at(qtbot, width, height)
    row = hud.bottom_row.geometry()
    pm = _widget_rect_in(hud, hud.pm_panel, hud.content)
    journal = _widget_rect_in(hud, hud.journal_panel, hud.content)

    # Both columns are in the row, filling its width: the PM panel starts at
    # its left edge, the journal reaches its right edge, and the only space
    # between them is the row's own spacing.
    assert abs(pm[0] - row.left()) <= EDGE_TOLERANCE_PX
    assert abs((journal[0] + journal[2] - 1) - row.right()) <= EDGE_TOLERANCE_PX
    gap = journal[0] - (pm[0] + pm[2])
    assert 0 <= gap <= GAP_TOLERANCE_PX, f"{gap} px of dead space between the PM panel and the journal"

    # ... and filling its height, so there is no empty region above or below
    # either one (the journal used to sit bottom-aligned, leaving one).
    assert abs(pm[1] - row.top()) <= EDGE_TOLERANCE_PX
    assert abs((pm[1] + pm[3] - 1) - row.bottom()) <= EDGE_TOLERANCE_PX
    assert abs(journal[1] - pm[1]) <= EDGE_TOLERANCE_PX
    assert abs((journal[1] + journal[3]) - (pm[1] + pm[3])) <= EDGE_TOLERANCE_PX

    # The stated 3:2 proportion, rather than whatever the two size hints
    # happened to give.
    assert journal[2] > 0
    assert pm[2] / journal[2] == pytest.approx(PM_PANEL_STRETCH / JOURNAL_PANEL_STRETCH, abs=0.02)


# ---------------------------------------------------------------------------
# A wheel over a chart belongs to the page.
# ---------------------------------------------------------------------------


def test_a_wheel_over_a_chart_scrolls_the_page_and_never_zooms_it(qtbot):
    """pyqtgraph consumes wheel events for its own zoom, which would leave
    the page unscrollable wherever the pointer sat on a chart. These charts
    have a fixed y range and no mouse interaction, so the gesture goes to
    the page instead."""
    hud = _dashboard_at(qtbot, 900, 480)
    bar = hud.scroll_area.verticalScrollBar()
    assert bar.maximum() > 0, "this test needs a page that actually scrolls"

    plot = hud.plots["gfx_mhz"]
    bar.setValue(0)
    QApplication.processEvents()
    y_range_before = hud.chart_y_range("gfx_mhz")
    view_before = plot.transform()

    down = _wheel_event(-WHEEL_NOTCH)
    down.ignore()
    QApplication.sendEvent(plot.viewport(), down)
    QApplication.processEvents()

    assert down.isAccepted(), "the chart swallowed the wheel gesture"
    assert bar.value() > 0, "the page did not scroll"
    assert bar.value() <= bar.maximum()
    assert hud.chart_y_range("gfx_mhz") == y_range_before, "the chart zoomed on the wheel"
    assert plot.transform() == view_before, "the plot's own view zoomed on the wheel"

    up = _wheel_event(WHEEL_NOTCH)
    up.ignore()
    QApplication.sendEvent(plot.viewport(), up)
    QApplication.processEvents()
    assert up.isAccepted()
    assert bar.value() == 0, "the wheel back up the page did not scroll"


def test_a_wheel_over_the_page_itself_still_scrolls_it(qtbot):
    """The chart relay is not the only way down the page: Qt's scroll area
    handles a wheel over its own viewport by itself."""
    hud = _dashboard_at(qtbot, 900, 480)
    bar = hud.scroll_area.verticalScrollBar()
    assert bar.maximum() > 0
    bar.setValue(0)
    QApplication.processEvents()

    down = _wheel_event(-WHEEL_NOTCH)
    QApplication.sendEvent(hud.scroll_area.viewport(), down)
    QApplication.processEvents()
    assert bar.value() > 0

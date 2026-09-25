"""Deterministic, offscreen UI acceptance captures. No daemon or GPU access.

Run ``python -m tests.ui_acceptance --scale 1.5 --out build/ui-acceptance/1.5``.
Each scene uses a fresh styled MainWindow and synthetic inputs. The resulting
images prove Qt rendering only; the manifests name that evidence boundary.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import sys


def nearest_scroll_area(widget):
    from PySide6.QtWidgets import QScrollArea

    parent = widget.parentWidget()
    while parent is not None:
        if isinstance(parent, QScrollArea):
            return parent
        parent = parent.parentWidget()
    return None


def can_reveal(scroll, widget) -> bool:
    """Use Qt's own scroll operation, then check the complete control rect."""
    from PySide6.QtCore import QPoint, QRect
    from PySide6.QtWidgets import QApplication

    if scroll is None:
        return widget.isVisible()
    scroll.ensureWidgetVisible(widget, 0, 0)
    QApplication.processEvents()
    viewport = scroll.viewport()
    for _ in range(2):
        top_left = widget.mapTo(viewport, QPoint(0, 0))
        rect = QRect(top_left, widget.size())
        visible = QRect(QPoint(0, 0), viewport.size())
        if visible.contains(rect):
            return True
        scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().value() + max(0, rect.bottom() - visible.bottom()) + min(0, rect.top()))
        scroll.horizontalScrollBar().setValue(scroll.horizontalScrollBar().value() + max(0, rect.right() - visible.right()) + min(0, rect.left()))
        QApplication.processEvents()
    return QRect(QPoint(0, 0), viewport.size()).contains(QRect(widget.mapTo(viewport, QPoint(0, 0)), widget.size()))


def tab_sequence(root):
    """Return focusable descendants in Qt's tab chain, once each."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QWidget

    start = root.nextInFocusChain()
    current = start
    seen = set()
    result = []
    while current not in seen:
        seen.add(current)
        if (isinstance(current, QWidget) and current is not root
                and root.isAncestorOf(current) and current.isVisible()
                and current.isEnabled() and current.focusPolicy() & Qt.FocusPolicy.TabFocus):
            result.append(current)
        current = current.nextInFocusChain()
    return result


SCENES = (
    ("dashboard-connected", "Dashboard", "connected"),
    ("dashboard-disconnected", "Dashboard", "disconnected"),
    ("dashboard-stale", "Dashboard", "stale"),
    ("dashboard-partial", "Dashboard", "partial_telemetry"),
    ("tuning-unsupported", "Tuning", "unsupported_capability"),
    ("mode-inference", "Dashboard", "inference_active"),
    ("mode-gaming", "Dashboard", "gaming_active"),
    ("mode-conflict", "Dashboard", "conflict"),
    ("mode-degraded", "Dashboard", "degraded"),
    ("fan-failed", "Fan", "failed_apply"),
    ("tuning-confirmed", "Tuning", "confirmed_apply"),
    ("workload-campaign", "Workload", "campaign_review"),
    ("workload-aborted", "Workload", "aborted_restore"),
    ("workload-regression", "Workload", "regression"),
)


def _fixture_data():
    from shared.protocol import (
        ClockSample, FanState, GpuInfo, GpuState, GpuSupports, Limits, Range,
        RuntimePmState, TempLimits, TempSample, TelemetrySample,
    )

    gpu = "0000:03:00.0"
    now = dt.datetime.now().astimezone()
    info = GpuInfo(
        id=gpu, name="Acceptance GPU", vendor_id="1002", device_id="7550",
        subsystem=None, bus=gpu, driver="mock", vram_mb=32768,
        supports=GpuSupports(True, True, False, True, True),
    )
    state = GpuState(
        gpu=gpu, power_cap_w=210.0, voltage_offset_mv=-50,
        clock_offset_mhz=None, fan=FanState(mode="curve", pwm_pct=None,
                                             curve=[[35, 30], [50, 35], [65, 50], [80, 70], [90, 85]]),
        profile="Balanced", runtime_pm=RuntimePmState(status="active", control="auto"),
        stock=False, ts=now.timestamp(), verified_at=now.isoformat(timespec="seconds"),
    )
    limits = Limits(
        gpu=gpu, power_cap_w=Range(min=100, max=300, default=250),
        voltage_offset_mv=Range(min=-200, max=0), clock_offset_mhz=None,
        fan_pwm_pct=Range(min=0, max=100),
        temp_c=TempLimits(max_safe=90, emergency=95),
    )
    telemetry = TelemetrySample(
        gpu=gpu, ts=now.timestamp(), awake=True,
        temp_c=TempSample(junction=61.0, edge=48.0, memory=54.0),
        power_w=186.0, fan_rpm=1240.0, fan_pwm_pct=38.0,
        clock_mhz=ClockSample(gfx=2410.0, mem=1218.0),
        busy_pct=72.0, vram_used_mb=8192.0, voltage_mv=812.0,
    )
    return info, state, limits, telemetry


def _bridge(info, state, limits):
    from PySide6.QtCore import QObject, Signal
    from shared.protocol import DaemonInfo

    class CaptureBridge(QObject):
        connected = Signal(object)
        disconnected = Signal(str)
        telemetry = Signal(object)
        state = Signal(object)
        watchdog = Signal(object)
        log = Signal(object)

        endpoint = "capture://mock"

        def call(self, method, params, on_result, on_error):
            responses = {
                "list_gpus": [info.to_dict()],
                "get_limits": limits.to_dict(),
                "get_state": state.to_dict(),
                "list_profiles": [],
                "daemon_status": {
                    "uptime_s": 120.0, "connections": 1, "driver": "mock",
                    "gpus": [info.id], "watchdog": {"armed": True, "last_event": None},
                    "eviction_guard": {"gpus": {}},
                },
                "daemon_log": [],
            }
            if method in responses:
                on_result(responses[method])
            elif method.startswith("set_"):
                # A deterministic read-back that differs from the 220 W
                # request. The receipt must report the returned 210 W.
                on_result(state.to_dict())
            else:
                on_error(f"capture bridge has no {method} response")

        def subscribe(self, *_args, **_kwargs):
            pass

    daemon_info = DaemonInfo("tunerd", "capture", "linux", True, 1234, "capture://mock", "mock")
    return CaptureBridge(), daemon_info


def _campaign(outcome, *, confirmed, regression=False):
    from client.campaign import CAMPAIGN_SCHEMA_VERSION, CampaignRecord, CampaignSpec, RestoreOutcome

    return CampaignRecord(
        schema_version=CAMPAIGN_SCHEMA_VERSION, id=f"capture-{outcome}",
        spec=CampaignSpec("AI soak", 0, 1, 0, 1, False, 90),
        workload={"model_ids": ["model-a"]}, hardware={"gpu": "0000:03:00.0"},
        driver={"name": "mock"}, profile_inputs={"power_cap_w": 210},
        randomized_order=[-20], seed=1, samples=[],
        errors=["regression threshold exceeded"] if regression else [],
        outcome=outcome,
        restore=RestoreOutcome(True, confirmed, "Balanced" if confirmed else None,
                               None if confirmed else "restore not confirmed"),
        started_at="2026-09-23T00:00:00+00:00", finished_at="2026-09-23T00:01:00+00:00",
        analysis={"rejected_samples": {"-20": "regression threshold exceeded"}} if regression else {},
        proposed_profile={"power_cap_w": 210, "provenance": {"campaign": "capture-completed"}}
        if outcome == "completed" and confirmed and not regression else None,
    )


def _set_scene(window, bridge, daemon_info, state, telemetry, scene):
    from dataclasses import replace
    from PySide6.QtWidgets import QApplication

    if scene == "disconnected":
        bridge.disconnected.emit("socket closed")
        return

    bridge.connected.emit(daemon_info)
    bridge.state.emit(state)
    for second in range(8):
        bridge.telemetry.emit(replace(telemetry, ts=telemetry.ts - 7 + second))

    if scene == "stale":
        old = (dt.datetime.now().astimezone() - dt.timedelta(minutes=42)).isoformat(timespec="seconds")
        stale = replace(state, verified_at=old)
        window.telemetry_hud.on_state(stale)
        window.oc_sliders.on_state(stale)
        window.fan_page.on_state_changed(stale)
    elif scene == "partial_telemetry":
        partial = replace(telemetry, ts=telemetry.ts + 1, power_w=None, fan_rpm=None,
                          clock_mhz=replace(telemetry.clock_mhz, gfx=None))
        window.telemetry_hud.on_telemetry(partial)
        window.fan_page.update_telemetry(partial)
    elif scene in {"inference_active", "gaming_active", "conflict", "degraded"}:
        window.update_mode_status(scene.replace("_", "-"), "Balanced")
    elif scene == "failed_apply":
        window.fan_page._on_apply_error("EACCES: permission denied by mock fixture")
    elif scene == "confirmed_apply":
        from client.ui.widgets.oc_sliders import _CONTROLS

        row = window.oc_sliders.rows["power_cap_w"]
        window.oc_sliders.confirm_fn = lambda _message: True
        row.slider.setValue(220)
        spec = next(item for item in _CONTROLS if item.key == "power_cap_w")
        window.oc_sliders._on_apply(spec, wake=False)
        assert "210 W" in row.ack_label.text(), row.ack_label.text()
    elif scene in {"campaign_review", "aborted_restore", "regression"}:
        campaign = _campaign("aborted" if scene == "aborted_restore" else "failed" if scene == "regression" else "completed",
                             confirmed=scene != "aborted_restore", regression=scene == "regression")
        window.binner_page._on_campaign_finished(campaign)
        QApplication.processEvents()
        window.workload_page.scroll_area.ensureWidgetVisible(window.binner_page.campaign_outcome_label, 0, 0)


def _control_record(window, widget):
    from PySide6.QtCore import QPoint, QRect
    from PySide6.QtWidgets import QAbstractButton, QComboBox, QLabel, QLineEdit

    point = widget.mapTo(window, QPoint(0, 0))
    text = ""
    if isinstance(widget, (QAbstractButton, QLabel, QLineEdit)):
        text = widget.text()
    elif isinstance(widget, QComboBox):
        text = widget.currentText()
    rect = QRect(point, widget.size())
    window_rect = QRect(QPoint(0, 0), window.size())
    on_window = window_rect.intersects(rect)
    fully_visible = window_rect.contains(rect)
    scroll = nearest_scroll_area(widget)
    if scroll is not None:
        viewport = scroll.viewport()
        viewport_rect = QRect(viewport.mapTo(window, QPoint(0, 0)), viewport.size())
        on_window = on_window and viewport_rect.intersects(rect)
        fully_visible = fully_visible and viewport_rect.contains(rect)
    return {
        "class": widget.metaObject().className(),
        "name": widget.accessibleName() or widget.objectName() or text,
        "description": widget.accessibleDescription(),
        "text": text,
        "geometry": {"x": point.x(), "y": point.y(), "width": widget.width(), "height": widget.height()},
        "visible": widget.isVisibleTo(window) and on_window,
        "fully_visible": widget.isVisibleTo(window) and fully_visible,
        "enabled": widget.isEnabled(),
        "text_clipped": (
            isinstance(widget, QLabel) and bool(text) and not widget.wordWrap()
            and widget.width() < widget.sizeHint().width()
        ) or (
            isinstance(widget, QComboBox) and bool(text)
            and widget.fontMetrics().horizontalAdvance(text) + 28 > widget.width()
        ),
    }


def _capture(app, out: Path, scale: float, spec):
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QImageWriter
    from PySide6.QtWidgets import QWidget
    from client.ui.main_window import MainWindow

    filename, page, scene = spec
    info, state, limits, telemetry = _fixture_data()
    bridge, daemon_info = _bridge(info, state, limits)
    window = MainWindow(bridge, mock=True)
    window.resize(960, 720)
    window.show()
    try:
        _set_scene(window, bridge, daemon_info, state, telemetry, scene)
        window.select_page(page)
        # Qt queues a second layout pass after metric text changes. A single
        # processEvents() can grab 12 px value labels before their 38 px size
        # hints are applied, creating false clipping evidence.
        for _ in range(3):
            app.processEvents()
        if scene == "stale":
            window.telemetry_hud.scroll_area.ensureWidgetVisible(window.telemetry_hud._pm_rows["readback"], 0, 150)
            app.processEvents()
        image = out / f"{filename}.png"
        pixmap = window.grab()
        writer = QImageWriter(str(image), b"PNG")
        if pixmap.isNull() or not writer.write(pixmap.toImage()) or image.stat().st_size == 0:
            raise RuntimeError(f"empty capture: {image}; window={window.size()}, pixmap={pixmap.size()}, writer={writer.errorString()}")
        widgets = [window, *window.findChildren(QWidget)]
        controls = [_control_record(window, widget) for widget in widgets if widget.isVisibleTo(window)]
        critical = {
            "Dashboard": (window.telemetry_hud.window_combo, window.telemetry_hud.raw_checkbox),
            "Tuning": (window.tuning_page.load_button, window.oc_sliders.rows["power_cap_w"].apply_button),
            "Fan": (window.fan_page.apply_button, window.fan_page.revert_button),
            "Workload": (window.models_page.refresh_button, window.binner_page.start_button,
                         window.binner_page.adopt_proposal_button),
            "Daemon": (window.daemon_page.refresh_button, window.pm_page.refresh_button),
        }
        reachability = [
            {"name": widget.accessibleName() or widget.text(),
             "can_reveal": can_reveal(nearest_scroll_area(widget), widget)}
            for widget in critical[page]
        ]
        detail = {
            "scale": scale, "page": page, "state": scene, "evidence_class": "offscreen_qt",
            "source": "synthetic Qt fixture; no daemon, installation, or physical GPU",
            "pixel_size": {"width": pixmap.width(), "height": pixmap.height()},
            "controls": controls,
            "critical_actions": reachability,
            "tab_sequence": [widget.accessibleName() or widget.objectName() or widget.metaObject().className()
                             for widget in tab_sequence(window.stack.currentWidget())],
        }
        manifest = out / f"{filename}.json"
        manifest.write_text(json.dumps(detail, indent=2, sort_keys=True) + "\n")
        return {"state": scene, "page": page, "png": image.name, "manifest": manifest.name}
    finally:
        window.daemon_page.set_connected(False)
        window.close()
        window.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scale", type=float, choices=(1.0, 1.5, 2.0), required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    # Qt reads the scale at QApplication construction. One process per scale.
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ["QT_SCALE_FACTOR"] = str(args.scale)
    from PySide6.QtWidgets import QApplication
    from client.app import load_stylesheet

    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(load_stylesheet())
    args.out.mkdir(parents=True, exist_ok=True)
    for old in (*args.out.glob("*.png"), *args.out.glob("*.json")):
        old.unlink()
    captures = [_capture(app, args.out, args.scale, spec) for spec in SCENES]
    index = {"scale": args.scale, "evidence_class": "offscreen_qt", "captures": captures}
    (args.out / "manifest.json").write_text(json.dumps(index, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

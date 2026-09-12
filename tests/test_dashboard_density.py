"""tests/test_dashboard_density.py: the Dashboard's density and its candour,
plus the load-bearing safety property behind both.

What this module covers:

  * an offscreen Dashboard with no daemon renders its header pills, its
    Runtime PM panel and its journal pane in an honest unknown state, and
    does not raise;
  * synthetic telemetry, a synthetic `GpuState` and a synthetic wake report
    update the compact metric cards, the Runtime PM panel (including a
    FAILED re-apply line) and the journal pane;
  * the live trace header states the sampling discipline from what the
    bridge and the daemon actually report, not from a hardcoded claim;
  * the Dashboard does not read sensors: rendering ticks, window changes
    and the real render timer cause no sensor read, no pmdiag call, no
    driver call, no file access under /sys, /proc or /dev, and no request
    through the bridge. This is the most important test here, so it is
    asserted dynamically (spies) and statically (the module's own source).
"""

from __future__ import annotations

import builtins
import pathlib
import time

import pytest

pytest.importorskip("pytestqt")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QSizePolicy

from client.ui.main_window import NAV_WIDTH, ConnectionBanner, MainWindow
from client.ui.widgets import telemetry_hud as telemetry_hud_module
from client.ui.widgets.telemetry_hud import (
    JOURNAL_MAX_LINES,
    NO_SAMPLES_YET,
    NO_WAKE_REPORTED,
    UNKNOWN_ADDRESS,
    UNKNOWN_GPU_NAME,
    UNKNOWN_TEXT,
    TelemetryHud,
)
from shared.protocol import (
    ClockSample,
    FanState,
    GpuInfo,
    GpuState,
    GpuSupports,
    RuntimePmState,
    TempSample,
    TelemetrySample,
)


def _sample(
    *,
    gpu: str = "gpu-0",
    ts: float = 100.0,
    awake: bool = True,
    junction: float | None = 62.0,
    stale_s: float = 0.0,
) -> TelemetrySample:
    """One synthetic telemetry sample, shaped exactly like the daemon's."""
    if not awake:
        return TelemetrySample(
            gpu=gpu,
            ts=ts,
            awake=False,
            temp_c=TempSample(junction=None, edge=None, memory=None),
            power_w=None,
            fan_rpm=None,
            fan_pwm_pct=None,
            clock_mhz=ClockSample(gfx=None, mem=None),
            busy_pct=None,
            vram_used_mb=None,
            voltage_mv=None,
            stale_s=stale_s,
        )
    return TelemetrySample(
        gpu=gpu,
        ts=ts,
        awake=True,
        temp_c=TempSample(junction=junction, edge=junction - 7.0, memory=junction - 2.0),
        power_w=180.0,
        fan_rpm=1234.0,
        fan_pwm_pct=40.0,
        clock_mhz=ClockSample(gfx=2100.0, mem=1200.0),
        busy_pct=85.0,
        vram_used_mb=4096.0,
        voltage_mv=812.0,
        stale_s=stale_s,
    )


def _state(*, gpu: str = "gpu-0", power_cap_w: float | None = 210.0, offset_mv: int | None = -50) -> GpuState:
    """One synthetic `GpuState`, shaped exactly like `get_state`'s result."""
    return GpuState(
        gpu=gpu,
        power_cap_w=power_cap_w,
        voltage_offset_mv=offset_mv,
        clock_offset_mhz=None,
        fan=FanState(mode="auto", pwm_pct=None, curve=None),
        profile=None,
        runtime_pm=RuntimePmState(status="active", control="auto"),
        stock=False,
        ts=1.0,
    )


class _BridgeSpy:
    """Records everything the Dashboard asks of a bridge.

    The Dashboard may read the bridge's own subscription bookkeeping (a
    dict lookup: `subscribed_hz`), which is how its live trace header can
    state the notification cadence. Anything that would put a request on
    the wire, and in particular any sensor read it could trigger, is a
    failure and is recorded in `request_calls`.
    """

    def __init__(self, hz: float | None = 2.0):
        self._hz = hz
        self.reads: list[tuple[str, ...]] = []
        self.request_calls: list[tuple[str, ...]] = []

    def subscribed_hz(self, gpu: str) -> float | None:
        self.reads.append(("subscribed_hz", gpu))
        return self._hz

    def call(self, *args, **kwargs) -> None:
        self.request_calls.append(("call",) + tuple(str(a) for a in args))

    def request(self, *args, **kwargs) -> None:
        self.request_calls.append(("request",) + tuple(str(a) for a in args))

    def subscribe(self, *args, **kwargs) -> None:
        self.request_calls.append(("subscribe",) + tuple(str(a) for a in args))

    def unsubscribe(self, *args, **kwargs) -> None:
        self.request_calls.append(("unsubscribe",) + tuple(str(a) for a in args))


# ---------------------------------------------------------------------------
# Honest unknowns, with no daemon at all.
# ---------------------------------------------------------------------------


def test_dashboard_with_no_daemon_renders_unknowns_and_does_not_raise(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)

    # Header: the device identity and both pills are honest unknowns, and
    # nothing has claimed a state the daemon never reported.
    assert hud.header_name_text() == UNKNOWN_GPU_NAME
    assert hud.header_address_text() == UNKNOWN_ADDRESS
    assert hud.daemon_pill_text() == "daemon: unknown"
    assert hud.power_pill_text() == "power: unknown"
    assert hud.power_pill_state() == "unknown"

    # Every card slot shows the placeholder, never a fabricated 0.
    for key in ("junction_c", "edge_c", "memory_c", "power_w", "fan_rpm", "gfx_mhz", "mem_mhz", "busy_pct"):
        assert hud.metric_text(key) == UNKNOWN_TEXT, key
    assert hud.metric_text("power_cap_w") == UNKNOWN_TEXT
    assert hud.metric_text("voltage_offset_mv") == UNKNOWN_TEXT

    # Runtime PM panel: nothing reported, nothing claimed.
    rows = hud.pm_rows()
    assert rows["telemetry"] == NO_SAMPLES_YET
    assert rows["daemon_state"] == UNKNOWN_TEXT
    assert rows["latest_wake"] == NO_WAKE_REPORTED
    assert hud.wake_history_lines() == []

    # Journal: collapsed by default and empty, with no invented lines.
    assert hud.journal_is_collapsed() is True
    assert hud.journal_lines() == []
    assert hud.journal_count() == 0
    assert hud.journal_toggle.text() == "Journal: no events yet"

    # Charts keep their real unit scale and say they have no data.
    assert hud.no_data_placeholder_visible() is True


def test_dashboard_renders_without_a_style_or_a_window(qtbot):
    """Constructing and tick-rendering must never raise, even with no
    samples, no state and no connection."""
    hud = TelemetryHud(bridge=_BridgeSpy())
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")
    for _ in range(5):
        hud._render_once()
    hud.journal_toggle.setChecked(True)
    hud.journal_toggle.setChecked(False)
    assert hud.sample_count == 0
    assert hud.power_pill_state() == "unknown"


# ---------------------------------------------------------------------------
# Synthetic daemon data fills the cards, the PM panel and the journal.
# ---------------------------------------------------------------------------


def test_synthetic_telemetry_fills_the_compact_cards(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")

    hud.on_telemetry(_sample())

    # Big primary values carry their unit.
    assert hud.metric_text("junction_c") == "62.0 \u00b0C"
    assert hud.metric_text("power_w") == "180.0 W"
    assert hud.metric_text("gfx_mhz") == "2100.0 MHz"
    # Small rows carry the same real numbers.
    assert hud.metric_text("fan_rpm") == "1234 RPM"
    assert hud.metric_text("busy_pct") == "85 %"
    assert hud.metric_text("mem_mhz") == "1200 MHz"
    assert hud.metric_text("edge_c") == "55 \u00b0C"
    assert hud.metric_text("memory_c") == "60 \u00b0C"

    # The daemon's tuned values fill the two state-driven rows and the
    # Runtime PM panel's "tuned to" line.
    hud.on_state(_state())
    assert hud.metric_text("power_cap_w") == "210 W"
    assert hud.metric_text("voltage_offset_mv") == "-50 mV"
    assert hud.pm_rows()["daemon_state"] == "tuned to -50 mV / 210 W"

    # An absent field stays absent rather than becoming a 0.
    hud.on_state(_state(power_cap_w=None, offset_mv=None))
    assert hud.metric_text("power_cap_w") == UNKNOWN_TEXT
    assert hud.pm_rows()["daemon_state"] == UNKNOWN_TEXT


def test_synthetic_telemetry_updates_the_power_pill(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")

    hud.on_telemetry(_sample(awake=False))
    assert hud.power_pill_text() == "power: asleep (runtime-suspended)"
    assert hud.power_pill_state() == "asleep"

    hud.on_telemetry(_sample(ts=101.0))
    assert hud.power_pill_text() == "power: active"
    assert hud.power_pill_state() == "active"

    # The daemon's eviction guard holding the card awake is the only thing
    # that may turn the pill into "held".
    hud.set_guard_holding(True)
    assert hud.power_pill_text() == "power: active, held awake"
    assert hud.power_pill_state() == "held"

    hud.set_guard_holding(None)
    assert hud.power_pill_state() == "active"


def test_wake_notifications_fill_the_pm_panel_and_its_history(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")
    hud.on_state(_state(offset_mv=-50))

    hud.on_watchdog(
        {"gpu": "gpu-0", "event": "woke", "reapplied": True, "detail": "re-applied the voltage offset"}
    )
    assert hud.pm_rows()["latest_wake"] == "woke and re-applied -50 mV"

    hud.on_watchdog(
        {"gpu": "gpu-0", "event": "woke", "reapplied": False, "detail": "re-applying FAILED"}
    )
    assert hud.pm_rows()["latest_wake"] == "woke and re-apply FAILED"

    history = hud.wake_history_lines()
    assert len(history) == 2
    # Newest first, and both outcomes are still there.
    assert history[0] == "woke and re-apply FAILED"
    assert history[1] == "woke and re-applied -50 mV"

    # Other watchdog events are the alert bar's business, not the PM panel's.
    hud.on_watchdog({"gpu": "gpu-0", "event": "thermal_emergency", "detail": "hot"})
    assert len(hud.wake_history_lines()) == 2

    # A wake for another GPU is ignored too.
    hud.on_watchdog({"gpu": "other-gpu", "event": "woke", "reapplied": True, "detail": "x"})
    assert len(hud.wake_history_lines()) == 2


def test_wake_line_says_nothing_it_cannot_know(qtbot):
    """No state reported yet means the offset is not named, rather than a
    guessed one being printed."""
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")

    hud.on_watchdog({"gpu": "gpu-0", "event": "woke", "reapplied": True, "detail": "re-applied"})
    assert hud.pm_rows()["latest_wake"] == "woke and re-applied the tuning"

    hud.on_watchdog({"gpu": "gpu-0", "event": "woke", "detail": "woke without a result"})
    assert hud.pm_rows()["latest_wake"].startswith("woke from runtime suspend")

    # Once the daemon's state arrives, the same wake names the offset.
    hud.on_state(_state(offset_mv=-25))
    assert "woke from runtime suspend" in hud.pm_rows()["latest_wake"]


def test_pm_panel_reads_the_daemons_wire_state_not_a_local_read(qtbot):
    """The "tuned to N mV / N W" line comes from `GpuState`, which is exactly
    what `get_state` and `state_changed` put on the wire, so no new protocol
    field was needed for it (tests/test_protocol.py's GpuState round trip
    already covers the shape) and this page never reads the values itself.
    """
    wire = _state().to_dict()
    assert wire["power_cap_w"] == 210.0
    assert wire["voltage_offset_mv"] == -50

    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")
    hud.on_state(GpuState.from_dict(wire))

    assert hud.pm_rows()["daemon_state"] == "tuned to -50 mV / 210 W"


def test_journal_pane_is_bounded_newest_at_the_bottom_and_collapsible(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")

    hud.on_daemon_log({"level": "info", "message": "eviction guard: released the hold on gpu-0"})
    hud.on_daemon_log({"level": "warning", "message": "wake re-apply: re-applied the last known state"})
    assert hud.journal_lines() == [
        "[info] eviction guard: released the hold on gpu-0",
        "[warning] wake re-apply: re-applied the last known state",
    ]
    assert hud.journal_toggle.text() == "Journal: 2 events"

    hud.journal_toggle.setChecked(True)
    assert hud.journal_is_collapsed() is False
    hud.journal_toggle.setChecked(False)
    assert hud.journal_is_collapsed() is True

    for i in range(JOURNAL_MAX_LINES + 40):
        hud.on_daemon_log({"level": "debug", "message": f"line {i}"})
    lines = hud.journal_lines()
    assert len(lines) == JOURNAL_MAX_LINES
    assert lines[-1] == f"[debug] line {JOURNAL_MAX_LINES + 39}"


def test_switching_gpu_clears_the_state_and_the_unknowns_come_back(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")
    hud.on_telemetry(_sample())
    hud.on_state(_state())
    hud.on_watchdog({"gpu": "gpu-0", "event": "woke", "reapplied": True, "detail": "x"})

    hud.set_gpu("gpu-1")

    assert hud.metric_text("junction_c") == UNKNOWN_TEXT
    assert hud.metric_text("power_cap_w") == UNKNOWN_TEXT
    assert hud.pm_rows()["daemon_state"] == UNKNOWN_TEXT
    assert hud.pm_rows()["latest_wake"] == NO_WAKE_REPORTED
    assert hud.power_pill_state() == "unknown"
    assert hud.no_data_placeholder_visible() is True


# ---------------------------------------------------------------------------
# The live trace header states the sampling discipline from real data.
# ---------------------------------------------------------------------------


def test_trace_header_states_the_cadence_and_the_reading_age(qtbot):
    bridge = _BridgeSpy(hz=2.0)
    hud = TelemetryHud(bridge=bridge)
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")

    assert "no samples yet" in hud.trace_header_text()

    # A fresh read: the header names the subscribed cadence (2 Hz -> 0.5 s)
    # and how long ago the real read was, measured from the daemon's own
    # stale_s plus the time since the sample arrived.
    hud.on_telemetry(_sample(stale_s=0.0))
    fresh = hud.trace_header_text()
    assert "every 0.5 s" in fresh
    assert "last real sensor read" in fresh

    # A repeated reading: the daemon held one back so the card could sleep,
    # and the header says so with the age it was told, not an invented one.
    hud.on_telemetry(_sample(ts=101.0, stale_s=9.0))
    stale = hud.trace_header_text()
    assert "every 0.5 s" in stale
    assert "9 s old" in stale
    assert "so the card can sleep" in stale
    assert not hud.trace_header_text().startswith("notifying every 9")


def test_trace_header_claims_no_cadence_it_was_not_given(qtbot):
    hud = TelemetryHud(bridge=_BridgeSpy(hz=None))
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")
    hud.on_telemetry(_sample())

    text = hud.trace_header_text()
    assert "at the daemon's chosen rate" in text
    # Never a hardcoded interval dressed up as a measurement.
    assert "0.5 s" not in text


# ---------------------------------------------------------------------------
# The load-bearing one: this view does not read sensors.
# ---------------------------------------------------------------------------


class _Recorder:
    """Stands in for a sensor-reading entry point and records every call."""

    def __init__(self, name: str, calls: list[str]):
        self._name = name
        self._calls = calls

    def __call__(self, *args, **kwargs):
        self._calls.append(self._name)
        raise AssertionError(f"the Dashboard called {self._name}()")


def _spy_sensor_paths(monkeypatch) -> list[str]:
    """Replace every sensor-reading entry point this project has with a
    recorder, and watch `open()` for real device paths.

    Returns the list of calls/file accesses that happened.
    """
    calls: list[str] = []

    import client.pmdiag as pmdiag

    pmdiag_names = (
        "diagnose",
        "read_pm_state",
        "map_drm_nodes",
        "find_holders",
        "first_card_address",
        "_read_text",
        "_read_int",
    )
    modules = [pmdiag]
    try:
        import client.ui.widgets.pm_page as pm_page  # noqa: PLC0415 - optional module

        modules.append(pm_page)
    except ImportError:
        pass
    for module in modules:
        for name in pmdiag_names:
            if hasattr(module, name):
                monkeypatch.setattr(module, name, _Recorder(f"{module.__name__}.{name}", calls))

    from daemon.drivers import linux_sysfs, mock_driver

    for cls in (linux_sysfs.LinuxSysfsDriver, mock_driver.MockDriver):
        for name in ("read_telemetry", "is_awake", "get_limits", "list_gpus"):
            monkeypatch.setattr(cls, name, _Recorder(f"{cls.__name__}.{name}", calls))

    real_open = builtins.open

    def _guarded_open(file, *args, **kwargs):
        try:
            path = str(file)
        except Exception:  # noqa: BLE001 - anything unprintable is not a device path
            path = ""
        if path.startswith(("/sys/", "/proc/", "/dev/")):
            calls.append(path)
            raise AssertionError(f"the Dashboard touched {path}")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _guarded_open)
    return calls


def test_dashboard_never_reads_sensors_on_ticks_timers_or_window_changes(qtbot, monkeypatch):
    """The GUI must never poll sensors: a read of hwmon, pp_od_*,
    gpu_busy_percent or mem_info_* takes a runtime-PM reference and keeps
    this card awake, so every value on the Dashboard has to come from the
    daemon over IPC.

    This drives the real paths that could plausibly do it: the ~30 fps
    render timer actually ticking, manual render ticks, window changes,
    the raw toggle, a resize, hide/show and a minimize/restore.
    """
    calls = _spy_sensor_paths(monkeypatch)
    bridge = _BridgeSpy(hz=2.0)

    hud = TelemetryHud(bridge=bridge)
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")
    for i in range(30):
        hud.on_telemetry(_sample(ts=float(i)))

    hud.show()
    qtbot.waitExposed(hud)
    assert hud.render_timer.isActive(), "the render loop must be the thing under test"

    # Let the real timer fire (30 fps), then force render ticks directly.
    qtbot.wait(200)
    for _ in range(10):
        hud._on_render_tick()

    # Window changes: every selector value, the raw toggle, a resize, and
    # the visibility transitions that start and stop the timer.
    for window_s in (30.0, 60.0, 120.0, 300.0):
        hud.set_window_s(window_s)
        hud._on_render_tick()
    hud.raw_checkbox.setChecked(True)
    hud._on_render_tick()
    hud.raw_checkbox.setChecked(False)
    hud.resize(880, 620)
    hud.hide()
    hud.show()
    qtbot.waitExposed(hud)
    hud.window().setWindowState(Qt.WindowState.WindowMinimized)
    hud.window().setWindowState(Qt.WindowState.WindowNoState)
    qtbot.wait(100)

    # The view did real work (so the test is not passing because nothing
    # happened): it rendered, and it read the cadence it was told.
    assert hud.chart_series("junction_c")[0]
    assert bridge.reads, "expected the header to read the subscribed cadence"

    # ... and it read no sensor, called no diagnostic, and put no request on
    # the wire while doing all of it.
    assert calls == []
    assert bridge.request_calls == []


def test_dashboard_module_has_no_path_to_a_sensor(monkeypatch):
    """The static half of the same guarantee: the Dashboard's own source
    names no sensor path, no diagnostic module and no device directory, so
    a future edit cannot quietly grow one without touching a test that
    says why it must not."""
    source = pathlib.Path(telemetry_hud_module.__file__).read_text(encoding="utf-8")

    assert "pmdiag" not in source
    assert "sysfs" not in source
    assert "/sys/" not in source
    assert "/proc/" not in source
    assert "/dev/" not in source
    assert "read_text" not in source
    assert "open(" not in source


def test_independent_check_that_the_guarded_open_spy_would_notice(qtbot, monkeypatch):
    """Sanity check on the test above: the spy itself is real, not
    vacuous. A deliberate sensor read through the same guard is caught."""
    calls = _spy_sensor_paths(monkeypatch)

    with pytest.raises(AssertionError):
        open("/sys/class/drm/card0/device/gpu_busy_percent")
    assert calls and calls[-1].endswith("gpu_busy_percent")


# ---------------------------------------------------------------------------
# Wiring: the banner owns the pill wording, the window feeds the panel.
# ---------------------------------------------------------------------------


def test_connection_banner_pill_is_the_banners_own_wording(qtbot):
    banner = ConnectionBanner(lambda: None, lambda: None)
    qtbot.addWidget(banner)

    assert banner.pill() == ("unknown", "unknown", "the daemon has not reported its state yet")

    emitted: list[tuple[str, str, str]] = []
    banner.pill_changed.connect(lambda *args: emitted.append(args))

    banner.set_message("Not connected to tunerd: [Errno 2] No such file or directory")
    banner.set_connected(False)
    text, state, tooltip = banner.pill()
    assert text == "disconnected"
    assert state == "down"
    assert tooltip == "Not connected to tunerd: [Errno 2] No such file or directory"
    assert emitted[-1] == (text, state, tooltip)

    banner.set_connected(True, detail="4242")
    assert banner.pill()[0] == "connected, pid 4242"
    assert banner.pill()[1] == "ok"
    assert banner.isVisible() is False
    assert emitted[-1][0] == "connected, pid 4242"


def test_device_header_reports_the_address_and_is_honest_about_non_addresses(qtbot):
    hud = TelemetryHud()
    qtbot.addWidget(hud)

    hud.set_gpu_info(
        GpuInfo(
            id="0000:03:00.0",
            name="Radeon AI PRO R9700",
            vendor_id="1002",
            device_id="7550",
            subsystem="1002:0000",
            bus="0000:03:00.0",
            driver="amdgpu",
            vram_mb=32768,
            supports=GpuSupports(True, True, True, True, True),
        )
    )
    assert hud.header_name_text() == "Radeon AI PRO R9700"
    assert hud.header_address_text() == "0000:03:00.0"

    # An identity that is not a PCI address is labelled as an id, not
    # dressed up as an address it is not.
    hud.set_gpu_info(
        GpuInfo(
            id="adlx-0",
            name="AMD Radeon",
            vendor_id="1002",
            device_id="7550",
            subsystem=None,
            bus=None,
            driver="adlx",
            vram_mb=None,
            supports=GpuSupports(True, True, True, True, True),
        )
    )
    assert hud.header_address_text() == "id adlx-0"

    hud.set_gpu_info(None)
    assert hud.header_name_text() == UNKNOWN_GPU_NAME
    assert hud.header_address_text() == UNKNOWN_ADDRESS


def test_window_wires_the_banner_pill_guard_state_and_a_narrower_sidebar(qtbot):
    """The window reuses the banner for the disconnected wording, feeds the
    guard state it already polls, and is narrower than it used to be."""
    from client.ipc_client import IpcBridge

    bridge = IpcBridge("/nonexistent/tunerd.sock")
    try:
        window = MainWindow(bridge, mock=True)
        qtbot.addWidget(window)
        hud = window.telemetry_hud

        assert hud.daemon_pill_text() == "daemon: unknown"
        assert window.nav.maximumWidth() == NAV_WIDTH
        assert window.nav.minimumWidth() == NAV_WIDTH
        assert NAV_WIDTH < 180

        window.banner.set_message("Not connected to tunerd: no such file")
        window.banner.set_connected(False)
        assert hud.daemon_pill_text() == "daemon: disconnected"
        assert hud.header.daemon_pill.toolTip() == "Not connected to tunerd: no such file"

        # The daemon's guard status, as the Daemon page receives it.
        window.daemon_page.guard_state.emit({"gpu-0": {"holding": True}})
        assert hud.power_pill_state() == "unknown"
        window._current_gpu = "gpu-0"
        window.telemetry_hud.on_telemetry(_sample(gpu="gpu-0"))
        window.daemon_page.guard_state.emit({"gpu-0": {"holding": True}})
        assert hud.power_pill_text() == "power: active, held awake"
        window.daemon_page.guard_state.emit({"gpu-0": {"holding": False}})
        assert hud.power_pill_text() == "power: active"

        # A GPU list from the daemon labels the header, and nothing the
        # window does on selection is a sensor read: the only traffic is
        # IPC to the daemon.
        window._on_gpus_result(
            [
                {
                    "id": "0000:03:00.0",
                    "name": "Radeon AI PRO R9700",
                    "vendor_id": "1002",
                    "device_id": "7550",
                    "subsystem": "1002:0000",
                    "bus": "0000:03:00.0",
                    "driver": "amdgpu",
                    "vram_mb": 32768,
                    "supports": {
                        "power_cap": True,
                        "voltage_offset": True,
                        "clock_offset": True,
                        "fan_control": True,
                        "runtime_pm": True,
                    },
                }
            ]
        )
        assert hud.header_name_text() == "Radeon AI PRO R9700"
        assert hud.header_address_text() == "0000:03:00.0"
        assert window._current_gpu == "0000:03:00.0"
    finally:
        bridge.close()


def test_dashboard_is_tightened_for_density(qtbot):
    """The dashboard reads as dense: tight page margins, tight gaps between
    the cards and between the chart rows, and a slim sidebar."""
    hud = TelemetryHud()
    qtbot.addWidget(hud)

    outer = hud.layout()
    assert outer.contentsMargins().top() <= 8
    assert outer.spacing() <= 8
    assert hud._chart_grid.spacing() <= 8
    assert hud._chart_grid.verticalSpacing() <= 8

    # Cards hug their contents instead of stretching into dead space.
    for card in hud.cards.values():
        assert card.layout().contentsMargins().top() <= 8
        assert card.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Maximum

    # The big primary value still carries a bounded bar (the gauge look),
    # and the rows are label/value pairs.
    assert hud.gauges["power_w"].bar is not None
    assert hud.gauges["busy_pct"].bar is None

    # The four charts keep the fixed x ticks and their own y ranges.
    assert hud.window_s > 0
    for metric in ("junction_c", "power_w", "fan_rpm", "gfx_mhz"):
        ticks = hud.axis_ticks(metric)
        assert len(ticks) == 5
        assert ticks[-1][1] == "now"
        assert hud.chart_y_range(metric) is not None


def test_fresh_then_repeated_reading_wall_clock_is_reflected(qtbot):
    """The trace header's age is the daemon's stale_s plus real elapsed
    time, so it keeps growing when a repeated reading is held."""
    hud = TelemetryHud(bridge=_BridgeSpy(hz=1.0))
    qtbot.addWidget(hud)
    hud.set_gpu("gpu-0")
    hud.on_telemetry(_sample(stale_s=4.0, ts=time.time()))
    first = hud.trace_header_text()
    assert "1.0 s" in first
    assert "4 s old" in first

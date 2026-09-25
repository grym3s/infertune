"""Acceptance captures prove rendered Qt states and retain their evidence limits."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QScrollArea, QWidget

from tests.ui_acceptance import can_reveal, nearest_scroll_area, tab_sequence


STATE_MARKERS = {
    "connected": "186.0 W",
    "disconnected": "Not connected to tunerd",
    "stale": "last verified 42 min ago",
    "partial_telemetry": "--",
    "unsupported_capability": "unsupported by driver",
    "inference_active": "Mode: inference-active",
    "gaming_active": "Mode: gaming-active",
    "conflict": "Policy: keep Balanced",
    "degraded": "Degraded: keep Balanced",
    "failed_apply": "EACCES: permission denied",
    "confirmed_apply": "Saved. Read back: power cap = 210 W",
    "campaign_review": "Campaign outcome: completed",
    "aborted_restore": "Pre-campaign restore: NOT confirmed",
    "regression": "regression threshold exceeded",
}


@pytest.fixture
def capture_dir():
    # Other pytest processes in this shared checkout can reset the project's
    # fixed --basetemp=/tmp/rt-suite while a Qt subprocess writes PNGs.
    with tempfile.TemporaryDirectory(prefix="radeontune-ui-scale-") as directory:
        yield Path(directory)


@pytest.mark.parametrize("scale", [1.0, 1.5, 2.0])
def test_capture_matrix_has_images_and_semantic_manifests(capture_dir, scale):
    out = capture_dir / f"scale-{scale}"
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
    result = subprocess.run(
        [sys.executable, "-m", "tests.ui_acceptance", "--scale", str(scale), "--out", str(out)],
        env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Traceback" not in result.stderr, result.stderr
    index = json.loads((out / "manifest.json").read_text())
    assert index["scale"] == scale
    assert index["evidence_class"] == "offscreen_qt"
    assert {"connected", "disconnected", "stale", "partial_telemetry", "unsupported_capability",
            "inference_active", "gaming_active", "conflict", "degraded", "failed_apply",
            "confirmed_apply", "campaign_review", "aborted_restore", "regression"} <= {
        item["state"] for item in index["captures"]
    }
    for item in index["captures"]:
        png = out / item["png"]
        detail = json.loads((out / item["manifest"]).read_text())
        assert png.stat().st_size > 1000
        assert detail["scale"] == scale
        assert detail["page"] and detail["state"] == item["state"]
        assert detail["evidence_class"] == "offscreen_qt"
        assert detail["pixel_size"] == {"width": int(960 * scale), "height": int(720 * scale)}
        assert detail["controls"]
        assert any("geometry" in control and "text" in control for control in detail["controls"])
        assert any(STATE_MARKERS[item["state"]] in control["text"] and control["fully_visible"]
                   for control in detail["controls"]), item["state"]
        assert all(action["can_reveal"] for action in detail["critical_actions"]), item["state"]
        if item["state"] == "connected":
            clipped_values = [control["text"] for control in detail["controls"]
                              if control["visible"] and control["text_clipped"]
                              and control["text"] in {"210 W", "72 %", "48 °C", "54 °C",
                                                      "1240 RPM", "1218 MHz", "-50 mV"}]
            assert not clipped_values, clipped_values
        if item["state"] in {"conflict", "degraded"}:
            gpu_selector = [control for control in detail["controls"]
                            if control["class"] == "QComboBox"
                            and control["text"] == "Acceptance GPU (0000:03:00.0)"]
            assert len(gpu_selector) == 1
            assert not gpu_selector[0]["text_clipped"], gpu_selector[0]


def test_scroll_traversal_reveals_control(qtbot):
    scroll = QScrollArea()
    content = QWidget()
    content.resize(400, 1000)
    target = QWidget(content)
    target.move(10, 900)
    target.resize(100, 30)
    scroll.setWidget(content)
    scroll.resize(300, 200)
    qtbot.addWidget(scroll)
    scroll.show()
    assert nearest_scroll_area(target) is scroll
    assert can_reveal(scroll, target)


def test_tab_sequence_ignores_hidden_and_disabled_controls(qtbot):
    from PySide6.QtWidgets import QPushButton, QVBoxLayout

    root = QWidget()
    layout = QVBoxLayout(root)
    first, hidden, disabled, last = [QPushButton(name) for name in ("first", "hidden", "disabled", "last")]
    for button in (first, hidden, disabled, last):
        layout.addWidget(button)
    hidden.hide()
    disabled.setEnabled(False)
    qtbot.addWidget(root)
    root.show()
    order = tab_sequence(root)
    assert first in order and last in order
    assert hidden not in order and disabled not in order


def test_metric_row_reveals_new_reading_before_deferred_layout(qtbot):
    """A live sample may arrive immediately before a resize/capture."""
    from PySide6.QtWidgets import QApplication
    from client.ui.widgets.telemetry_hud import MetricValue

    row = MetricValue("fan", "RPM")
    row.resize(160, 26)
    qtbot.addWidget(row)
    row.show()
    QApplication.processEvents()
    row.set_value(675)
    assert row._value_label.width() >= row._value_label.sizeHint().width()

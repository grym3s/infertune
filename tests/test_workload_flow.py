"""Regression coverage for the one selected AI workload UI flow."""

from __future__ import annotations

import pytest

pytest.importorskip("pytestqt")

from PySide6.QtWidgets import QApplication
from client.ipc_client import IpcBridge
from client.ui.main_window import MainWindow
from client.ui.widgets.binner_page import BinnerPage
from client.ui.widgets.headroom_page import HeadroomPage
from client.ui.widgets.models_page import ModelsPage
from client.ui.widgets.workload_flow import WorkloadFlow
from client.workload_identity import (
    GpuCorrelation,
    ModelFileEvidence,
    ProcessIdentity,
    WorkloadIdentity,
    WorkloadSelection,
)
from shared.evidence import EvidenceDatum


def _selection(*, gpu: GpuCorrelation | None = None) -> WorkloadSelection:
    identity = WorkloadIdentity(
        endpoint="http://127.0.0.1:1248",
        adapter="openai-compatible:http://127.0.0.1:1248",
        server_kind="openai-compatible",
        model_ids=("model-a",),
        context=EvidenceDatum.stale(0, source="server", reason="context timestamp is stale", at=1.0),
        slots=EvidenceDatum.partial(None, source="server", reason="slot endpoint did not reply", at=1.0),
        process=EvidenceDatum.unavailable(source="procfs", reason="process evidence unreadable", at=1.0),
        gpu=gpu or GpuCorrelation(gpu="GPU 1", confidence="inferred", reason="single-GPU fallback is not a verified process link"),
        model_file=ModelFileEvidence(path="/models/a.gguf", state="unmounted", mountpoint="/models", reason="model storage is unmounted"),
        observed_at=1.0,
    )
    return WorkloadSelection(identity=identity, throughput_spec="vllm:http://127.0.0.1:1248")


@pytest.fixture
def selection() -> WorkloadSelection:
    return _selection()


@pytest.fixture
def flow(qtbot):
    models = ModelsPage(base_urls=("http://127.0.0.1:1248",))
    headroom = HeadroomPage()
    binner = BinnerPage(None, "ipc", "pending")
    widget = WorkloadFlow(models, headroom, binner)
    qtbot.addWidget(widget)
    return widget


def test_selected_server_drives_binner_source_and_exact_gpu(flow, selection):
    identity = selection.identity
    flow.select(selection)
    assert flow.binner.workload_selection.identity.endpoint == identity.endpoint
    assert flow.binner.throughput_spec == selection.throughput_spec
    assert flow.binner.gpu == identity.gpu.gpu
    assert flow.headroom.gpu == identity.gpu.gpu
    assert "inferred" in flow.correlation_label.text().lower()


def test_hard_evidence_states_are_visible_without_numeric_zero(flow, selection):
    flow.select(selection)
    rendered = flow.evidence_label.text().lower()
    for reason in (
        "process evidence unreadable",
        "model storage is unmounted",
        "slot endpoint did not reply",
        "context timestamp is stale",
    ):
        assert reason in rendered
    assert "0" not in rendered


def test_unavailable_gpu_never_retargets_headroom_to_an_implicit_default(flow):
    selection = _selection(gpu=GpuCorrelation(gpu=None, confidence="unavailable", reason="process maps to multiple GPUs"))
    flow.headroom.set_gpu("GPU 9")
    flow.binner.set_gpu("GPU 9")
    flow.select(selection)
    assert flow.headroom.gpu == "GPU 9"
    assert flow.binner.gpu == "GPU 9"
    assert "process maps to multiple gpus" in flow.correlation_label.text().lower()


def test_workload_flow_stays_shrinkable_while_its_tall_cards_scroll(flow):
    """A non-current Workload page must not raise the window minimum height."""
    assert flow.minimumSizeHint().height() < 608


def test_workload_flow_scroll_reaches_its_bottom_at_compositor_size(qtbot):
    bridge = IpcBridge("/nonexistent/tunerd.sock")
    try:
        window = MainWindow(bridge, mock=True)
        qtbot.addWidget(window)
        window.resize(1181, 608)
        window.show()
        qtbot.waitExposed(window)
        QApplication.processEvents()
        assert window.height() == 608
        flow = window.select_page("Workload")
        bar = flow.scroll_area.verticalScrollBar()
        bar.setValue(bar.maximum())
        QApplication.processEvents()
        top = flow.content.mapTo(flow.scroll_area.viewport(), flow.content.rect().bottomLeft()).y()
        assert top <= flow.scroll_area.viewport().rect().bottom()
    finally:
        bridge.close()

"""One selected workload flowing from discovery to headroom and Binner."""

from __future__ import annotations

from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from ...workload_identity import WorkloadSelection


class WorkloadFlow(QWidget):
    """Keep selection correlation explicit; never invent a GPU default."""

    def __init__(self, models, headroom, binner, parent: QWidget | None = None):
        super().__init__(parent)
        self.models = models
        self.headroom = headroom
        self.binner = binner
        layout = QVBoxLayout(self)
        self.correlation_label = QLabel("No workload selected.")
        self.correlation_label.setWordWrap(True)
        self.evidence_label = QLabel("Select a scanned model server to inspect its evidence.")
        self.evidence_label.setWordWrap(True)
        layout.addWidget(self.correlation_label)
        layout.addWidget(self.evidence_label)
        layout.addWidget(models)
        layout.addWidget(headroom)
        layout.addWidget(binner)
        models.workload_selected.connect(self.select)

    def select(self, selection: WorkloadSelection) -> None:
        identity = selection.identity
        self.binner.set_workload(selection)
        if identity.gpu.gpu is not None:
            self.headroom.set_gpu(identity.gpu.gpu)
        correlation = identity.gpu.confidence
        reason = f": {identity.gpu.reason}" if identity.gpu.reason else ""
        self.correlation_label.setText(
            f"Selected {identity.endpoint}; GPU correlation {correlation}{reason}"
        )
        evidence = (identity.process, identity.context, identity.slots)
        parts = [
            f"process {item.availability}: {item.reason}"
            for item in evidence if item.reason
        ]
        if identity.model_file.reason:
            parts.append(f"model storage {identity.model_file.state}: {identity.model_file.reason}")
        self.evidence_label.setText("; ".join(parts) or "All selected workload evidence is available.")

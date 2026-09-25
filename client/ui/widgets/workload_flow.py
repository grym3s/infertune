"""One selected workload flowing from discovery to headroom and Binner."""

from __future__ import annotations

from PySide6.QtWidgets import QFrame, QLabel, QScrollArea, QVBoxLayout, QWidget

from ...workload_identity import WorkloadSelection
from .. import tokens
from ..accessibility import name_control, set_status_text, set_tab_chain
from ..primitives import Card


class WorkloadFlow(QWidget):
    """Keep selection correlation explicit; never invent a GPU default."""

    def __init__(self, models, headroom, binner, parent: QWidget | None = None):
        super().__init__(parent)
        self.models = models
        self.headroom = headroom
        self.binner = binner
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        outer.addWidget(scroll)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(tokens.SPACE_2, tokens.SPACE_2, tokens.SPACE_2, tokens.SPACE_2)
        layout.setSpacing(tokens.CARD_GAP)
        selection_card = Card("Selected workload", dense=True)
        self.correlation_label = QLabel("No workload selected.")
        self.correlation_label.setWordWrap(True)
        self.evidence_label = QLabel("Select a scanned model server to inspect its evidence.")
        self.evidence_label.setWordWrap(True)
        selection_card.body.addWidget(self.correlation_label)
        selection_card.body.addWidget(self.evidence_label)
        layout.addWidget(selection_card)
        for title, widget, note in (
            ("Models: what is resident", models, "probed on demand; nothing here is inferred"),
            ("Headroom: what still fits", headroom, "the eviction guard's own measurement"),
            ("Binner: what was measured", binner, "a sweep writes only through the daemon"),
        ):
            card = Card(title, dense=True)
            heading = getattr(widget, "heading", None)
            if heading is not None:
                heading.setVisible(False)
            card.body.addWidget(widget)
            card.set_note(note)
            layout.addWidget(card)
        layout.addStretch(1)
        scroll.setWidget(content)
        self.scroll_area = scroll
        self.content = content
        name_control(scroll, "Workload workflow", "Scroll through model discovery, headroom, and benchmark review")
        self.correlation_label.setAccessibleName("Selected workload and GPU correlation")
        self.evidence_label.setAccessibleName("Selected workload evidence")
        set_status_text(self.correlation_label, self.correlation_label.text())
        set_status_text(self.evidence_label, self.evidence_label.text())
        models.workload_selected.connect(self.select)
        set_tab_chain(
            models.refresh_button, models.table,
            headroom.refresh_button, headroom.table,
            binner.floor_spin, binner.step_spin, binner.seconds_spin,
            binner.cooldown_spin, binner.repeats_spin, binner.randomise_check,
            binner.workload_edit, binner.throughput_edit,
            binner.start_button, binner.stop_button, binner.save_button,
            binner.save_proposal_button, binner.adopt_proposal_button, binner.table,
        )

    def select(self, selection: WorkloadSelection) -> None:
        identity = selection.identity
        self.binner.set_workload(selection)
        if identity.gpu.gpu is not None:
            self.binner.set_gpu(identity.gpu.gpu)
            self.headroom.set_gpu(identity.gpu.gpu)
        correlation = identity.gpu.confidence
        reason = f": {identity.gpu.reason}" if identity.gpu.reason else ""
        set_status_text(self.correlation_label,
            f"Selected {identity.endpoint}; GPU correlation {correlation}{reason}"
        )
        evidence = (identity.process, identity.context, identity.slots)
        parts = [
            f"process {item.availability}: {item.reason}"
            for item in evidence if item.reason
        ]
        if identity.model_file.reason:
            parts.append(f"model storage {identity.model_file.state}: {identity.model_file.reason}")
        set_status_text(self.evidence_label, "; ".join(parts) or "All selected workload evidence is available.")

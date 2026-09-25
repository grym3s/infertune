"""Campaign-review controls remain review-only until an explicit adoption."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from PySide6.QtCore import QObject, Signal

pytest.importorskip("pytestqt")

from client.campaign import (
    CAMPAIGN_SCHEMA_VERSION,
    CampaignRecord,
    CampaignSample,
    CampaignSpec,
    RestoreOutcome,
    finalise_campaign,
)
from client.ui.widgets.binner_page import BinnerPage
from shared.protocol import METHOD_APPLY_PROFILE, METHOD_SAVE_PROFILE, Profile


class _Rpc:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def request(self, method: str, params: dict) -> dict:
        self.calls.append(method)
        if method == METHOD_SAVE_PROFILE:
            return params["profile"]
        if method == METHOD_APPLY_PROFILE:
            profile = params["profile"]
            return {
                "gpu": params["gpu"], "profile": profile["name"],
                **{key: profile.get(key) for key in ("power_cap_w", "voltage_offset_mv", "clock_offset_mhz")},
            }
        raise AssertionError(method)


class _Bridge(QObject):
    connected = Signal(object)
    disconnected = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.rpc = _Rpc()

    def call_operation(self, operation, on_result, on_error) -> None:
        try:
            on_result(asyncio.run(operation(self.rpc)))
        except Exception as exc:  # pragma: no cover - assertion targets the UI contract
            on_error(str(exc))


def _campaign() -> CampaignRecord:
    return finalise_campaign(CampaignRecord(
        schema_version=CAMPAIGN_SCHEMA_VERSION, id="campaign-ui",
        spec=CampaignSpec("AI soak", 0, 1, 0, 1, False, 90),
        workload={"model_ids": ["model-a"]}, hardware={"gpu": "gpu-0"},
        driver={"name": "mock"}, profile_inputs={"power_cap_w": 200},
        randomized_order=[-20], seed=1,
        samples=[CampaignSample(0, -20, 0, True, True, 190, 70, tokens_per_joule=5.0)],
        errors=[], outcome="completed", restore=RestoreOutcome(True, True, "before", None),
        started_at="2026-09-23T00:00:00+00:00", finished_at="2026-09-23T00:01:00+00:00",
    ))


def test_campaign_review_renders_canonical_evidence_and_never_enables_adoption_offline(qtbot):
    """Removing restore/outcome gating must fail this: unsafe evidence cannot be adopted."""
    page = BinnerPage(None, "ipc", "gpu-0")
    qtbot.addWidget(page)

    page._on_campaign_finished(_campaign())

    assert "completed" in page.campaign_outcome_label.text().lower()
    assert "confirmed" in page.restore_label.text().lower()
    assert "-20" in page.proposal_label.text()
    assert "tokens_per_joule" in page.proposal_label.text()
    assert not page.save_proposal_button.isEnabled()
    assert not page.adopt_proposal_button.isEnabled()


def test_campaign_review_never_enables_adoption_for_failed_or_unrestored_campaign(qtbot):
    """Changing the safe gate to only check for a proposal must fail this."""
    page = BinnerPage(None, "ipc", "gpu-0")
    qtbot.addWidget(page)
    page._daemon_connected = True
    campaign = replace(
        _campaign(), outcome="failed", proposed_profile=None,
        restore=RestoreOutcome(True, False, "before", "read-back failed"),
    )

    page._on_campaign_finished(campaign)

    assert "failed" in page.campaign_outcome_label.text().lower()
    assert "read-back failed" in page.restore_label.text().lower()
    assert "no proposal" in page.proposal_label.text().lower()
    assert "outcome is failed" in page.proposal_label.text().lower()
    assert not page.adopt_proposal_button.isEnabled()


def test_review_controls_save_then_explicitly_adopt_through_controller(qtbot):
    """Replacing explicit adoption with an automatic apply must fail this."""
    bridge = _Bridge()
    page = BinnerPage(bridge, "ipc", "gpu-0")
    qtbot.addWidget(page)
    page._on_campaign_finished(_campaign())
    bridge.connected.emit(object())

    page.save_proposal_button.click()
    assert bridge.rpc.calls == [METHOD_SAVE_PROFILE]
    assert "not applied" in page.status_label.text().lower()

    page.adopt_proposal_button.click()
    assert bridge.rpc.calls == [METHOD_SAVE_PROFILE, METHOD_SAVE_PROFILE, METHOD_APPLY_PROFILE]
    assert "read-back confirmation" in page.status_label.text().lower()


def test_switching_gpu_discards_prior_campaign_before_adoption(qtbot):
    """A GPU switch must not leave the previous GPU's campaign actionable."""
    bridge = _Bridge()
    page = BinnerPage(bridge, "ipc", "gpu-0")
    qtbot.addWidget(page)
    page._on_finished(Profile(
        name="gpu-0-result", description="GPU 0 sweep", power_cap_w=200,
        voltage_offset_mv=-20, clock_offset_mhz=None, fan=None,
        created="2026-09-23T00:01:00+00:00", source="binner",
    ))
    page._on_campaign_finished(_campaign())
    bridge.connected.emit(object())
    assert page.save_button.isEnabled()
    assert page.adopt_proposal_button.isEnabled()

    page.set_gpu("gpu-1")

    assert page.gpu == "gpu-1"
    assert not page.save_button.isEnabled()
    assert not page.save_proposal_button.isEnabled()
    assert not page.adopt_proposal_button.isEnabled()
    assert "gpu-1" in page.status_label.text().lower()
    assert "no campaign" in page.campaign_outcome_label.text().lower()
    assert "no reviewed campaign" in page.adopt_proposal_button.accessibleDescription().lower()
    page._on_adopt_proposal_clicked()
    assert bridge.rpc.calls == []


def test_campaign_for_another_gpu_cannot_be_adopted(qtbot):
    """A delayed campaign signal must not activate review on another GPU."""
    bridge = _Bridge()
    page = BinnerPage(bridge, "ipc", "gpu-1")
    qtbot.addWidget(page)
    bridge.connected.emit(object())

    page._on_campaign_finished(_campaign())

    assert not page.save_proposal_button.isEnabled()
    assert not page.adopt_proposal_button.isEnabled()
    page._on_adopt_proposal_clicked()
    assert bridge.rpc.calls == []

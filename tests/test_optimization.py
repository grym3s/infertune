"""The explicit review/adoption boundary never mutates a GPU by surprise."""

from __future__ import annotations

import pytest

from client.campaign import (
    CAMPAIGN_SCHEMA_VERSION, CampaignRecord, CampaignSample, CampaignSpec,
    RestoreOutcome, finalise_campaign,
)
from client.optimization import OptimizationController
from shared.protocol import METHOD_APPLY_PROFILE, METHOD_SAVE_PROFILE


class FakeRpc:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def request(self, method: str, params: dict) -> dict:
        self.calls.append((method, params))
        if method == METHOD_SAVE_PROFILE:
            return params["profile"]
        if method == METHOD_APPLY_PROFILE:
            profile = params["profile"]
            return {
                "gpu": params["gpu"], "power_cap_w": profile["power_cap_w"],
                "voltage_offset_mv": profile["voltage_offset_mv"],
                "clock_offset_mhz": profile["clock_offset_mhz"],
            }
        raise AssertionError(method)


def campaign() -> CampaignRecord:
    return finalise_campaign(CampaignRecord(
        schema_version=CAMPAIGN_SCHEMA_VERSION, id="c1",
        spec=CampaignSpec("AI", 0, 1, 0, 1, False, 90),
        workload={"model_ids": ["model-a"], "throughput_source": "metrics"},
        hardware={"gpu": "gpu-0", "device": "R9700"}, driver={"name": "mock"},
        profile_inputs={"power_cap_w": 200}, randomized_order=[-20], seed=1,
        samples=[CampaignSample(0, -20, 0, True, True, 190, 70, tokens_per_joule=5.0)],
        errors=[], outcome="completed", restore=RestoreOutcome(True, True, None, None),
        started_at="2026-09-23T00:00:00+00:00", finished_at="2026-09-23T00:01:00+00:00",
    ))


@pytest.mark.asyncio
async def test_review_and_save_proposal_never_apply_profile(tmp_path):
    rpc = FakeRpc()
    controller = OptimizationController(rpc, str(tmp_path), now=lambda: 100.0)

    controller.review(campaign())
    assert rpc.calls == []

    await controller.save_proposal()
    assert [method for method, _ in rpc.calls] == [METHOD_SAVE_PROFILE]


@pytest.mark.asyncio
async def test_adopt_saves_applies_confirms_and_then_creates_baseline(tmp_path):
    rpc = FakeRpc()
    controller = OptimizationController(rpc, str(tmp_path), now=lambda: 100.0)
    controller.review(campaign())

    receipt = await controller.adopt_proposal()

    assert [method for method, _ in rpc.calls] == [METHOD_SAVE_PROFILE, METHOD_APPLY_PROFILE]
    assert receipt.readback_confirmed is True
    assert controller.record.adoption["readback_confirmed"] is True
    assert controller.load_baseline() is not None
    with pytest.raises(TypeError):
        controller.record.adoption["readback_confirmed"] = False


"""The explicit review/adoption boundary never mutates a GPU by surprise."""

from __future__ import annotations

import dataclasses

import pytest

from client.campaign import (
    CAMPAIGN_SCHEMA_VERSION, CampaignRecord, CampaignSample, CampaignSpec,
    RestoreOutcome, finalise_campaign,
)
from client.optimization import OptimizationController, baseline_from_campaign
from client.regression import compare
from shared.fan_presets import FAN_POLICY_AI_SUSTAINED, to_fan_dict, preset_for_policy
from shared.protocol import (
    METHOD_APPLY_PROFILE, METHOD_GET_STATE, METHOD_SAVE_PROFILE,
    METHOD_SET_FAN_CURVE, METHOD_SET_FAN_MODE,
)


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
                "profile": profile["name"],
            }
        raise AssertionError(method)


class SavedProfileMismatchRpc(FakeRpc):
    async def request(self, method: str, params: dict) -> dict:
        response = await super().request(method, params)
        if method == METHOD_SAVE_PROFILE:
            return {**response, "power_cap_w": 999}
        return response


class ReadbackProfileMismatchRpc(FakeRpc):
    async def request(self, method: str, params: dict) -> dict:
        response = await super().request(method, params)
        if method == METHOD_APPLY_PROFILE:
            return {**response, "profile": "other-profile"}
        return response


def campaign(campaign_id: str = "c1", *, throughput_source: str = "metrics") -> CampaignRecord:
    return finalise_campaign(CampaignRecord(
        schema_version=CAMPAIGN_SCHEMA_VERSION, id=campaign_id,
        spec=CampaignSpec("AI", 0, 1, 0, 1, False, 90),
        workload={"model_ids": ["model-a"], "throughput_source": throughput_source},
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


@pytest.mark.asyncio
async def test_adopt_refuses_saved_profile_different_from_review_before_apply(tmp_path):
    rpc = SavedProfileMismatchRpc()
    controller = OptimizationController(rpc, str(tmp_path), now=lambda: 100.0)
    controller.review(campaign())

    with pytest.raises(ValueError, match="reviewed proposal"):
        await controller.adopt_proposal()

    assert [method for method, _ in rpc.calls] == [METHOD_SAVE_PROFILE]


@pytest.mark.asyncio
async def test_adopt_refuses_readback_for_a_different_profile_identity(tmp_path):
    rpc = ReadbackProfileMismatchRpc()
    controller = OptimizationController(rpc, str(tmp_path), now=lambda: 100.0)
    controller.review(campaign())

    with pytest.raises(ValueError, match="profile identity"):
        await controller.adopt_proposal()

    assert [method for method, _ in rpc.calls] == [METHOD_SAVE_PROFILE, METHOD_APPLY_PROFILE]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ("aborted", "failed"))
async def test_adopt_refuses_non_completed_campaign_before_daemon_calls(tmp_path, outcome):
    rpc = FakeRpc()
    controller = OptimizationController(rpc, str(tmp_path), now=lambda: 100.0)
    controller.review(dataclasses.replace(campaign(), outcome=outcome))

    with pytest.raises(ValueError, match="completed"):
        await controller.adopt_proposal()

    assert rpc.calls == []


@pytest.mark.asyncio
async def test_adopt_validates_baseline_before_saving_or_applying_profile(tmp_path):
    rpc = FakeRpc()
    controller = OptimizationController(rpc, str(tmp_path), now=lambda: 100.0)
    unusable = dataclasses.replace(
        campaign(),
        proposed_profile={
            "name": "invalid-baseline", "power_cap_w": 200,
            "voltage_offset_mv": -20, "clock_offset_mhz": None,
            "provenance": {"source": "campaign-c1.json", "score_key": "tokens_per_joule", "score_value": 0},
        },
    )
    controller.review(unusable)

    with pytest.raises(ValueError, match="comparable measured baseline"):
        await controller.adopt_proposal()

    assert rpc.calls == []


def test_campaign_baselines_compare_across_evidence_files_for_same_workload_adapter():
    baseline = baseline_from_campaign(campaign("campaign-a"), recorded_at=100.0)
    current = baseline_from_campaign(campaign("campaign-b"), recorded_at=200.0)

    assert baseline is not None and current is not None
    assert baseline.source != current.source
    assert baseline.adapter_identity == current.adapter_identity == "metrics"
    assert compare(baseline, current).compared is True


class FakeFanRpc(FakeRpc):
    """Fan-capable daemon: set handlers echo a GpuState the caller pins."""

    def __init__(self, readback_fan: dict | None = None) -> None:
        super().__init__()
        self.readback_fan = readback_fan
        self._last_fan: dict = {"mode": "auto", "pwm_pct": None, "curve": None}

    async def request(self, method: str, params: dict) -> dict:
        if method in (METHOD_SET_FAN_MODE, METHOD_SET_FAN_CURVE, METHOD_GET_STATE):
            self.calls.append((method, params))
            if method == METHOD_SET_FAN_MODE:
                self._last_fan = {"mode": params["mode"], "pwm_pct": params.get("pwm_pct"), "curve": None}
            elif method == METHOD_SET_FAN_CURVE:
                self._last_fan = {"mode": "curve", "pwm_pct": None, "curve": [list(p) for p in params["points"]]}
            fan = dict(self.readback_fan) if self.readback_fan is not None else dict(self._last_fan)
            return {
                "gpu": params["gpu"], "power_cap_w": 200, "voltage_offset_mv": None,
                "clock_offset_mhz": None, "fan": fan, "profile": None,
                "runtime_pm": {"status": "active", "control": None}, "stock": False, "ts": 1.0,
            }
        return await super().request(method, params)


@pytest.mark.asyncio
async def test_stock_policy_releases_firmware_control(tmp_path):
    rpc = FakeFanRpc({"mode": "auto", "pwm_pct": None, "curve": None})
    controller = OptimizationController(rpc, str(tmp_path), now=lambda: 100.0)

    receipt = await controller.select_fan_policy("stock", gpu="gpu-0")

    assert [method for method, _ in rpc.calls] == [METHOD_SET_FAN_MODE, METHOD_GET_STATE]
    assert rpc.calls[0][1]["mode"] == "auto"
    assert receipt.readback_confirmed is True
    assert receipt.confirmed_state["fan"]["mode"] == "auto"


@pytest.mark.asyncio
async def test_ai_preset_uses_daemon_rpc_and_reports_readback(tmp_path):
    preset = preset_for_policy(FAN_POLICY_AI_SUSTAINED)
    rpc = FakeFanRpc()
    controller = OptimizationController(rpc, str(tmp_path), now=lambda: 100.0)

    receipt = await controller.select_fan_policy(FAN_POLICY_AI_SUSTAINED, gpu="gpu-0")

    assert [method for method, _ in rpc.calls] == [METHOD_SET_FAN_CURVE, METHOD_GET_STATE]
    assert rpc.calls[0][1]["points"] == to_fan_dict(preset)["curve"]
    assert receipt.readback_confirmed is True
    assert receipt.policy == FAN_POLICY_AI_SUSTAINED


@pytest.mark.asyncio
async def test_policy_receipt_marks_mismatched_readback_unconfirmed(tmp_path):
    # set succeeds but the state read-back disagrees: receipt stays honest.
    rpc = FakeFanRpc({"mode": "auto", "pwm_pct": None, "curve": None})
    controller = OptimizationController(rpc, str(tmp_path), now=lambda: 100.0)

    receipt = await controller.select_fan_policy("gaming", gpu="gpu-0")

    assert receipt.readback_confirmed is False
    assert receipt.reason


@pytest.mark.asyncio
async def test_unknown_policy_is_refused_before_any_rpc(tmp_path):
    rpc = FakeFanRpc()
    controller = OptimizationController(rpc, str(tmp_path), now=lambda: 100.0)

    with pytest.raises(ValueError, match="unknown fan policy"):
        await controller.select_fan_policy("turbo", gpu="gpu-0")

    assert rpc.calls == []


def test_campaign_baselines_refuse_different_workload_adapters():
    baseline = baseline_from_campaign(campaign("campaign-a", throughput_source="metrics-a"), recorded_at=100.0)
    current = baseline_from_campaign(campaign("campaign-b", throughput_source="metrics-b"), recorded_at=200.0)

    assert baseline is not None and current is not None
    verdict = compare(baseline, current)
    assert verdict.compared is False
    assert "adapter" in verdict.reason.lower()

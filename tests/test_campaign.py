"""Canonical, durable evidence records for AI soak campaigns."""

from __future__ import annotations

import json

import pytest

from client.campaign import (
    AI_SOAK_PRESET,
    CAMPAIGN_SCHEMA_VERSION,
    CampaignRecord,
    CampaignSample,
    CampaignSpec,
    RestoreOutcome,
    finalise_campaign,
    load_campaign,
    save_campaign,
)
from shared import safety


def _record(
    *, outcome: str = "completed", restore_confirmed: bool = True, workload: dict | None = None,
) -> CampaignRecord:
    """A hand-derived, JSON-safe record used to test the public boundary."""
    return CampaignRecord(
        schema_version=CAMPAIGN_SCHEMA_VERSION,
        id="campaign-1",
        spec=CampaignSpec("AI soak", 1.0, 2.0, 1.0, 3, True, 90.0),
        workload=workload or {"model_ids": ["model-a"], "adapter": "metrics:http://localhost"},
        hardware={"gpu": "gpu-0"},
        driver={"name": "mock"},
        profile_inputs={"voltage_offset_mv": 0},
        randomized_order=[0, -25],
        seed=7,
        samples=(
            CampaignSample(
                index=0, voltage_offset_mv=0, repeat_index=0, stable=True,
                complete=True, mean_power_w=0.0, max_junction_c=70.0,
                tokens_per_s=0.0,
            ),
        ),
        errors=(),
        outcome=outcome,
        restore=RestoreOutcome(True, restore_confirmed, None, None),
        started_at="2026-09-23T00:00:00+00:00",
        finished_at="2026-09-23T00:00:03+00:00",
    )


def _sample(
    offset: int,
    *,
    stable: bool = True,
    complete: bool = True,
    max_junction_c: float = 70.0,
    tokens_per_joule: float = 5.0,
) -> CampaignSample:
    return CampaignSample(
        index=abs(offset), voltage_offset_mv=offset, repeat_index=0,
        stable=stable, complete=complete, mean_power_w=200.0,
        max_junction_c=max_junction_c, tokens_per_joule=tokens_per_joule,
    )


def test_ai_soak_preset_is_repeated_randomised_and_thermally_bounded():
    preset = AI_SOAK_PRESET
    assert preset.repeats >= 3
    assert preset.randomise_order is True
    assert preset.warmup_s > 0
    assert preset.cooldown_s > 0
    assert preset.max_junction_c <= safety.THERMAL_EMERGENCY_JUNCTION_C


def test_aborted_campaign_records_confirmed_restore():
    record = _record(outcome="aborted", restore_confirmed=True)
    assert record.restore.attempted is True
    assert record.restore.confirmed is True
    assert record.outcome == "aborted"


def test_campaign_round_trip_is_atomic_json_safe_and_preserves_measured_zero(tmp_path):
    path = save_campaign(_record(), str(tmp_path))
    assert not list(tmp_path.glob("*.tmp"))
    assert json.loads(open(path, encoding="utf-8").read())["samples"][0]["tokens_per_s"] == 0.0
    loaded = load_campaign(path)
    assert loaded.samples[0].tokens_per_s == 0.0
    assert loaded.samples[0].mean_power_w == 0.0
    assert loaded.workload["model_ids"] == ("model-a",)


def test_future_campaign_schema_is_rejected(tmp_path):
    path = tmp_path / "future.json"
    path.write_text(json.dumps({"schema_version": CAMPAIGN_SCHEMA_VERSION + 1}), encoding="utf-8")
    with pytest.raises(ValueError, match="future campaign schema"):
        load_campaign(str(path))


@pytest.mark.parametrize("value", (float("nan"), float("inf"), float("-inf")))
def test_campaign_record_rejects_nonfinite_nested_values_at_construction(value):
    with pytest.raises(ValueError, match="finite"):
        _record(workload={"identity": {"score": value}})


def test_finalise_rejects_incomplete_and_thermal_samples():
    record = _record()
    record = CampaignRecord(**{**record.__dict__, "samples": (
        _sample(-20, tokens_per_joule=5.0),
        _sample(-30, complete=False, tokens_per_joule=8.0),
        _sample(-40, max_junction_c=101.0, tokens_per_joule=9.0),
    )})

    result = finalise_campaign(record)

    assert result.proposed_profile.voltage_offset_mv == -20
    assert result.rejected_samples == {-30: "incomplete", -40: "thermal limit"}
    assert result.adoption is None


@pytest.mark.parametrize(
    "outcome,restore_confirmed",
    (("aborted", True), ("failed", True), ("completed", False)),
)
def test_finalise_keeps_incomplete_or_unrestored_run_as_evidence_only(outcome, restore_confirmed):
    original = _record(outcome=outcome, restore_confirmed=restore_confirmed)
    record = CampaignRecord(**{**original.__dict__, "samples": (_sample(-20),)})

    result = finalise_campaign(record)

    assert result.analysis["accepted_samples"] == 1
    assert result.proposed_profile is None


def test_finalise_averages_repeats_and_chooses_shallowest_equal_gain():
    record = _record()
    record = CampaignRecord(**{**record.__dict__, "samples": (
        _sample(-20, tokens_per_joule=5.0),
        _sample(-20, tokens_per_joule=7.0),
        _sample(-30, tokens_per_joule=6.0),
        _sample(-30, tokens_per_joule=6.0),
    )})

    result = finalise_campaign(record)

    assert result.proposed_profile.voltage_offset_mv == -20
    assert result.analysis["detail"]["score_at_-20mv"] == pytest.approx(6.0)
    assert result.proposed_profile.provenance.source == "campaign-campaign-1.json"
    assert "model-a" in result.proposed_profile.provenance.note
    assert "gpu-0" in result.proposed_profile.provenance.note


def test_finalised_campaign_round_trips_immutable_analysis_and_proposal(tmp_path):
    result = finalise_campaign(CampaignRecord(**{**_record().__dict__, "samples": (
        _sample(-20, tokens_per_joule=5.0), _sample(-30, tokens_per_joule=4.0),
    )}))

    with pytest.raises(TypeError):
        result.analysis["reason"] = "mutated"
    with pytest.raises(TypeError):
        result.proposed_profile.provenance.note = "mutated"

    loaded = load_campaign(save_campaign(result, str(tmp_path)))
    assert loaded.proposed_profile == result.proposed_profile
    assert loaded.analysis == result.analysis

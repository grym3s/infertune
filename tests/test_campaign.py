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

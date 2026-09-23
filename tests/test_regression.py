"""Unit tests for `client.regression`.

Every sweep and baseline here is synthetic, built in this file in the exact
shape `client.binner.BinnerRunner._persist` writes and `BinnerStepResult`
carries. No hardware, daemon, GUI or network is touched.
"""

from __future__ import annotations

import datetime
import json
import os
from typing import Any

import pytest

from client.regression import (
    DEFAULT_DRIFT_THRESHOLD,
    Baseline,
    DriftVerdict,
    baseline_path,
    compare,
    extract_baseline,
    load_baseline,
    save_baseline,
    verdict_label,
)

GPU = "0000:03:00.0"
SWEEP_SOURCE = "binner-0000-03-00.0-20260101T120000000000.json"
NOW = 1_700_000_000.0


def make_step(
    index: Any,
    mv: Any,
    *,
    tokens_per_joule: Any = 0.3000,
    efficiency: Any = 100.0,
    mean_power_w: Any = 209.0,
    stable: Any = True,
    power_cap_w: Any = None,
) -> dict:
    """One synthetic sweep step in the shape of BinnerStepResult.to_dict()."""
    return {
        "index": index,
        "voltage_offset_mv": mv,
        "mean_power_w": mean_power_w,
        "max_junction_c": 70.0,
        "mean_gfx_clock_mhz": 2000.0,
        "mean_busy_pct": 99.0,
        "stable": stable,
        "efficiency": efficiency,
        "watchdog_event": None,
        "driver_error": None,
        "samples": 20,
        "tokens_per_s": 63.0 if tokens_per_joule is not None else None,
        "prompt_tokens_per_s": 400.0,
        "tokens_per_joule": tokens_per_joule,
        "throughput_note": None,
        "repeat_index": 0,
        "power_cap_w": power_cap_w,
    }


def make_sweep(gpu: Any = GPU, steps: Any = None, **extra: Any) -> dict:
    """A persisted-sweep-shaped dict around the given steps."""
    sweep = {
        "gpu": gpu,
        "floor_mv": -150,
        "step_mv": 25,
        "seconds": 30.0,
        "cooldown_s": 0.0,
        "repeats": 1,
        "randomise_order": False,
        "seed": None,
        "workload_cmd": "llama-cli -m model.gguf",
        "throughput_source": "llama.cpp at http://127.0.0.1:1248 via prometheus /metrics",
        "steps": [] if steps is None else steps,
        "profile": {
            "name": "Binner 2026-01-01T12:00:00+00:00",
            "description": "Binner sweep on 0000:03:00.0: stable down to -50 mV",
            "power_cap_w": None,
            "voltage_offset_mv": -50,
            "clock_offset_mhz": None,
            "fan": None,
            "created": "2026-01-01T12:00:00+00:00",
            "source": "binner",
        },
        "final_state": None,
    }
    sweep.update(extra)
    return sweep


def adopted_sweep() -> dict:
    """The real adopted configuration: -50 mV best, 210 W cap, real throughput."""
    return make_sweep(
        power_cap_w=210.0,
        steps=[
            make_step(0, 0, tokens_per_joule=0.3000, efficiency=95.0, mean_power_w=208.0),
            make_step(1, -25, tokens_per_joule=0.3082, efficiency=98.0, mean_power_w=209.0),
            make_step(2, -50, tokens_per_joule=0.3145, efficiency=100.0, mean_power_w=209.5),
            make_step(3, -75, tokens_per_joule=0.3143, efficiency=99.9, mean_power_w=209.4),
            make_step(4, -100, tokens_per_joule=0.3140, efficiency=99.7, mean_power_w=209.2),
        ],
    )


def make_baseline(
    *,
    gpu: str = GPU,
    voltage_offset_mv: Any = -50,
    power_cap_w: Any = 210.0,
    score_key: str = "tokens_per_joule",
    score: Any = 0.3145,
    recorded_at: float = NOW,
    source: str = SWEEP_SOURCE,
) -> Baseline:
    return Baseline(
        gpu=gpu,
        voltage_offset_mv=voltage_offset_mv,
        power_cap_w=power_cap_w,
        score_key=score_key,
        score=score,
        recorded_at=recorded_at,
        source=source,
    )


def expected_time(recorded_at: float) -> str:
    return datetime.datetime.fromtimestamp(recorded_at, tz=datetime.timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S UTC"
    )


# ---------------------------------------------------------------------------
# extract_baseline
# ---------------------------------------------------------------------------


def test_default_threshold_is_ten_percent():
    assert DEFAULT_DRIFT_THRESHOLD == 0.10


def test_extract_from_real_adopted_configuration_picks_best_step_and_tokens():
    baseline = extract_baseline(adopted_sweep(), source=SWEEP_SOURCE, now=NOW)
    assert baseline is not None
    assert baseline.gpu == GPU
    assert baseline.score_key == "tokens_per_joule"
    assert baseline.score == pytest.approx(0.3145)
    assert baseline.voltage_offset_mv == -50
    assert baseline.power_cap_w == pytest.approx(210.0)
    assert baseline.recorded_at == NOW
    assert baseline.source == SWEEP_SOURCE


def test_extract_ignores_unstable_steps_even_when_they_score_higher():
    sweep = make_sweep(
        steps=[
            make_step(0, 0, tokens_per_joule=0.3000),
            make_step(1, -25, tokens_per_joule=0.9999, stable=False),
            make_step(2, -50, tokens_per_joule=0.3145),
        ]
    )
    baseline = extract_baseline(sweep, source=SWEEP_SOURCE, now=NOW)
    assert baseline is not None
    assert baseline.voltage_offset_mv == -50
    assert baseline.score == pytest.approx(0.3145)


def test_extract_falls_back_to_the_proxy_and_labels_the_key():
    sweep = make_sweep(
        steps=[
            make_step(0, 0, tokens_per_joule=None, efficiency=95.0),
            make_step(1, -25, tokens_per_joule=None, efficiency=99.5),
            make_step(2, -50, tokens_per_joule=None, efficiency=99.0),
        ]
    )
    baseline = extract_baseline(sweep, source=SWEEP_SOURCE, now=NOW)
    assert baseline is not None
    assert baseline.score_key == "efficiency"
    assert baseline.voltage_offset_mv == -25
    assert baseline.score == pytest.approx(99.5)
    assert baseline.power_cap_w is None


def test_extract_tie_goes_to_the_shallowest_offset():
    sweep = make_sweep(
        steps=[
            make_step(0, 0, tokens_per_joule=0.3000),
            make_step(1, -25, tokens_per_joule=0.3200),
            make_step(2, -50, tokens_per_joule=0.3200),
        ]
    )
    baseline = extract_baseline(sweep, source=SWEEP_SOURCE, now=NOW)
    assert baseline is not None
    assert baseline.voltage_offset_mv == -25


def test_extract_reads_power_cap_from_the_step_first_then_the_top_level():
    step_capped = make_sweep(
        power_cap_w=210.0,
        steps=[make_step(0, -50, tokens_per_joule=0.3145, power_cap_w=180.0)],
    )
    baseline = extract_baseline(step_capped, source=SWEEP_SOURCE, now=NOW)
    assert baseline is not None
    assert baseline.power_cap_w == pytest.approx(180.0)

    top_capped = make_sweep(
        power_cap_w=210.0,
        steps=[make_step(0, -50, tokens_per_joule=0.3145)],
    )
    assert extract_baseline(top_capped, source=SWEEP_SOURCE, now=NOW).power_cap_w == 210.0


def test_extract_reads_power_cap_from_the_embedded_profile():
    sweep = make_sweep(steps=[make_step(0, -50, tokens_per_joule=0.3145)])
    profile = sweep["profile"]
    assert isinstance(profile, dict)
    profile["power_cap_w"] = 165.0
    baseline = extract_baseline(sweep, source=SWEEP_SOURCE, now=NOW)
    assert baseline is not None
    assert baseline.power_cap_w == pytest.approx(165.0)


def test_extract_returns_none_without_stable_steps():
    sweep = make_sweep(
        steps=[
            make_step(0, 0, tokens_per_joule=0.3000, stable=False),
            make_step(1, -25, tokens_per_joule=0.3100, stable=0),
            make_step(2, -50, tokens_per_joule=0.3200, stable="yes"),
        ]
    )
    assert extract_baseline(sweep, source=SWEEP_SOURCE, now=NOW) is None


def test_extract_returns_none_when_no_stable_step_has_a_usable_score():
    sweep = make_sweep(
        steps=[
            make_step(0, 0, tokens_per_joule=None, efficiency=None),
            make_step(1, -25, tokens_per_joule=None, efficiency=None),
        ]
    )
    assert extract_baseline(sweep, source=SWEEP_SOURCE, now=NOW) is None


def test_extract_never_treats_zero_as_a_measurement():
    zero_scores = make_sweep(
        steps=[make_step(0, -50, tokens_per_joule=0.0, efficiency=0.0)]
    )
    assert extract_baseline(zero_scores, source=SWEEP_SOURCE, now=NOW) is None

    zero_tokens_with_proxy = make_sweep(
        steps=[
            make_step(0, 0, tokens_per_joule=0.0, efficiency=95.0),
            make_step(1, -25, tokens_per_joule=0.0, efficiency=99.0),
        ]
    )
    baseline = extract_baseline(zero_tokens_with_proxy, source=SWEEP_SOURCE, now=NOW)
    assert baseline is not None
    assert baseline.score_key == "efficiency"
    assert baseline.score == pytest.approx(99.0)


@pytest.mark.parametrize(
    "bad_sweep",
    [
        None,
        "not a dict",
        123,
        [],
        {},
        {"gpu": GPU},
        {"gpu": GPU, "steps": []},
        {"gpu": GPU, "steps": None},
        {"gpu": GPU, "steps": "not a list"},
        {"gpu": GPU, "steps": [None, "x", 7, []]},
        {"gpu": None, "steps": [make_step(0, -50)]},
        {"gpu": "", "steps": [make_step(0, -50)]},
        {"steps": [make_step(0, -50)]},
        {"gpu": GPU, "steps": [make_step(0, -50, tokens_per_joule=None, efficiency=None)]},
        {"gpu": GPU, "steps": [make_step(0, None, tokens_per_joule=0.3145)]},
        {"gpu": GPU, "steps": [make_step(0, "bad", tokens_per_joule=0.3145)]},
    ],
)
def test_extract_returns_none_for_empty_or_malformed_sweep(bad_sweep):
    assert extract_baseline(bad_sweep, source=SWEEP_SOURCE, now=NOW) is None


def test_extract_returns_none_when_now_is_not_a_number():
    assert extract_baseline(adopted_sweep(), source=SWEEP_SOURCE, now=None) is None  # type: ignore[arg-type]
    assert extract_baseline(adopted_sweep(), source=SWEEP_SOURCE, now="soon") is None  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# compare
# ---------------------------------------------------------------------------


def test_compare_small_drop_is_not_degraded():
    baseline = make_baseline(score=0.3000)
    current = make_baseline(score=0.3000 * 0.97)
    verdict = compare(baseline, current)
    assert verdict.compared is True
    assert verdict.drift_fraction == pytest.approx(-0.03)
    assert verdict.degraded is False
    assert verdict.improved is False
    assert verdict.threshold == DEFAULT_DRIFT_THRESHOLD
    assert verdict.reason.strip()


def test_compare_large_drop_is_degraded_with_percentage_and_time():
    baseline = make_baseline(score=0.3000, recorded_at=NOW)
    current = make_baseline(score=0.3000 * 0.75)
    verdict = compare(baseline, current)
    assert verdict.compared is True
    assert verdict.drift_fraction == pytest.approx(-0.25)
    assert verdict.degraded is True
    assert verdict.improved is False
    assert "25.0%" in verdict.reason
    assert "degraded" in verdict.reason.lower()
    assert expected_time(NOW) in verdict.reason


def test_compare_large_gain_is_improved():
    baseline = make_baseline(score=0.3000)
    current = make_baseline(score=0.3000 * 1.30)
    verdict = compare(baseline, current)
    assert verdict.compared is True
    assert verdict.drift_fraction == pytest.approx(0.30)
    assert verdict.degraded is False
    assert verdict.improved is True
    assert "30.0%" in verdict.reason


def test_compare_refuses_to_mix_real_throughput_with_the_proxy():
    baseline = make_baseline(score_key="tokens_per_joule", score=0.3000)
    current = make_baseline(score_key="efficiency", score=0.01)
    verdict = compare(baseline, current)
    assert verdict.compared is False
    assert verdict.drift_fraction is None
    assert verdict.degraded is False
    assert verdict.improved is False
    assert "not comparable" in verdict.reason.lower()
    assert "tokens_per_joule" in verdict.reason
    assert "efficiency" in verdict.reason


def test_compare_refuses_to_mix_the_proxy_with_real_throughput():
    baseline = make_baseline(score_key="efficiency", score=100.0)
    current = make_baseline(score_key="tokens_per_joule", score=0.001)
    verdict = compare(baseline, current)
    assert verdict.compared is False
    assert verdict.drift_fraction is None
    assert verdict.degraded is False
    assert "not comparable" in verdict.reason.lower()


@pytest.mark.parametrize(
    ("drift", "label"), [(0.02, "healthy"), (-0.07, "warning"), (-0.15, "regressed")],
)
def test_verdict_label_distinguishes_healthy_warning_and_regressed(drift, label):
    baseline = make_baseline(score=100.0)
    assert verdict_label(compare(baseline, make_baseline(score=100.0 * (1 + drift)))) == label


@pytest.mark.parametrize("field", ("gpu", "adapter_identity", "model_identity", "hardware_identity"))
def test_compare_refuses_different_measurement_identity(field):
    baseline = make_baseline(source="campaign-a")
    current = make_baseline(source="campaign-a")
    baseline = Baseline(**{**baseline.__dict__, "adapter_identity": "metrics", "model_identity": "model-a", "hardware_identity": "R9700"})
    current = Baseline(**{**current.__dict__, "adapter_identity": "metrics", "model_identity": "model-a", "hardware_identity": "R9700"})
    changed = {**current.__dict__, field: "different"}
    verdict = compare(baseline, Baseline(**changed))
    assert verdict_label(verdict) == "not-comparable"
    assert field.split("_")[0] in verdict.reason.lower()


def test_compare_zero_or_missing_baseline_score_is_not_compared():
    zero = compare(make_baseline(score=0.0), make_baseline(score=0.3000))
    assert zero.compared is False
    assert zero.drift_fraction is None
    assert zero.degraded is False
    assert zero.improved is False
    assert zero.reason.strip()

    missing = compare(make_baseline(score=None), make_baseline(score=0.3000))
    assert missing.compared is False
    assert missing.drift_fraction is None
    assert missing.degraded is False
    assert missing.reason.strip()


def test_compare_zero_or_missing_current_score_is_not_compared():
    zero = compare(make_baseline(score=0.3000), make_baseline(score=0.0))
    assert zero.compared is False
    assert zero.drift_fraction is None
    assert zero.degraded is False
    assert zero.reason.strip()

    missing = compare(make_baseline(score=0.3000), make_baseline(score=None))
    assert missing.compared is False
    assert missing.drift_fraction is None
    assert missing.degraded is False
    assert missing.reason.strip()


def test_compare_threshold_boundaries():
    baseline = make_baseline(score=100.0)

    at_floor = compare(baseline, make_baseline(score=90.0))
    assert at_floor.compared is True
    assert at_floor.drift_fraction == pytest.approx(-0.10)
    assert at_floor.degraded is False
    assert at_floor.improved is False

    past_floor = compare(baseline, make_baseline(score=89.0))
    assert past_floor.degraded is True
    assert past_floor.improved is False

    at_ceiling = compare(baseline, make_baseline(score=110.0))
    assert at_ceiling.drift_fraction == pytest.approx(0.10)
    assert at_ceiling.improved is False
    assert at_ceiling.degraded is False

    past_ceiling = compare(baseline, make_baseline(score=111.0))
    assert past_ceiling.improved is True
    assert past_ceiling.degraded is False


def test_compare_honours_a_custom_threshold():
    baseline = make_baseline(score=100.0)
    mild = compare(baseline, make_baseline(score=85.0), threshold=0.20)
    assert mild.threshold == pytest.approx(0.20)
    assert mild.degraded is False

    steep = compare(baseline, make_baseline(score=75.0), threshold=0.20)
    assert steep.threshold == pytest.approx(0.20)
    assert steep.degraded is True


def test_compare_rejects_an_unrecognised_score_key():
    baseline = make_baseline(score_key="made_up", score=1.0)
    current = make_baseline(score_key="made_up", score=1.0)
    verdict = compare(baseline, current)
    assert verdict.compared is False
    assert verdict.drift_fraction is None
    assert verdict.reason.strip()


def test_every_compare_branch_returns_a_non_empty_reason():
    baseline = make_baseline(score=100.0)
    cases = [
        compare(baseline, make_baseline(score=100.0)),
        compare(baseline, make_baseline(score=80.0)),
        compare(baseline, make_baseline(score=130.0)),
        compare(baseline, make_baseline(score_key="efficiency", score=1.0)),
        compare(make_baseline(score=0.0), baseline),
        compare(make_baseline(score=None), baseline),
        compare(baseline, make_baseline(score=0.0)),
        compare(baseline, make_baseline(score=None)),
        compare(make_baseline(score_key="x", score=1.0), make_baseline(score_key="x", score=1.0)),
    ]
    for verdict in cases:
        assert isinstance(verdict, DriftVerdict)
        assert isinstance(verdict.reason, str)
        assert verdict.reason.strip()
        if not verdict.compared:
            assert verdict.drift_fraction is None


# ---------------------------------------------------------------------------
# persistence
# ---------------------------------------------------------------------------


def test_default_threshold_fraction_is_reported_on_a_verdict():
    verdict = compare(make_baseline(score=100.0), make_baseline(score=100.0))
    assert verdict.threshold == pytest.approx(DEFAULT_DRIFT_THRESHOLD)


def test_save_then_load_round_trips(tmp_path):
    directory = str(tmp_path)
    baseline = make_baseline()
    path = save_baseline(baseline, directory)
    assert os.path.isabs(path)
    assert path == baseline_path(GPU, directory)

    loaded = load_baseline(GPU, directory)
    assert loaded is not None
    assert loaded == baseline
    assert loaded.to_dict() == baseline.to_dict()


def test_save_creates_the_directory(tmp_path):
    directory = tmp_path / "nested" / "baselines"
    assert not directory.exists()
    path = save_baseline(make_baseline(), str(directory))
    assert directory.is_dir()
    assert os.path.isfile(path)


def test_save_leaves_no_temporary_files_behind(tmp_path):
    directory = str(tmp_path)
    save_baseline(make_baseline(), directory)
    leftovers = [name for name in os.listdir(directory) if name.endswith(".tmp")]
    assert leftovers == []


def test_save_replaces_an_existing_baseline_atomically(tmp_path):
    directory = str(tmp_path)
    save_baseline(make_baseline(score=0.3000), directory)
    save_baseline(make_baseline(score=0.3145), directory)
    loaded = load_baseline(GPU, directory)
    assert loaded is not None
    assert loaded.score == pytest.approx(0.3145)
    assert [name for name in os.listdir(directory) if name.endswith(".tmp")] == []


def test_load_missing_file_returns_none(tmp_path):
    assert load_baseline(GPU, str(tmp_path)) is None


def test_load_corrupt_file_returns_none(tmp_path):
    path = baseline_path(GPU, str(tmp_path))
    with open(path, "w", encoding="utf-8") as stream:
        stream.write("{ this is not json")
    assert load_baseline(GPU, str(tmp_path)) is None


def test_load_json_that_is_not_a_usable_baseline_returns_none(tmp_path):
    path = baseline_path(GPU, str(tmp_path))
    for payload in ("[]", '"a string"', "42", "{}", '{"gpu": 5}', '{"gpu": "x"}'):
        with open(path, "w", encoding="utf-8") as stream:
            stream.write(payload)
        assert load_baseline(GPU, str(tmp_path)) is None


def test_load_directory_shaped_path_returns_none(tmp_path):
    path = baseline_path(GPU, str(tmp_path))
    os.makedirs(path)
    assert os.path.isdir(path)
    assert load_baseline(GPU, str(tmp_path)) is None


def test_baseline_path_sanitises_colons_and_slashes(tmp_path):
    directory = str(tmp_path)
    colon_path = baseline_path("0000:03:00.0", directory)
    assert os.path.basename(colon_path) == "baseline-0000-03-00.0.json"
    assert os.path.dirname(colon_path) == os.path.abspath(directory)

    slash_path = baseline_path("pci/0000:03:00.0", directory)
    assert os.path.basename(slash_path) == "baseline-pci-0000-03-00.0.json"
    assert os.path.dirname(slash_path) == os.path.abspath(directory)

    backslash_path = baseline_path(r"pci\0000:03:00.0", directory)
    assert os.path.basename(backslash_path) == "baseline-pci-0000-03-00.0.json"
    assert os.path.dirname(backslash_path) == os.path.abspath(directory)


def test_save_and_load_round_trip_for_a_gpu_id_with_a_colon_and_slash(tmp_path):
    directory = tmp_path / "inside"
    gpu = "pci/0000:03:00.0"
    path = save_baseline(make_baseline(gpu=gpu), str(directory))
    assert os.path.dirname(path) == str(directory)
    assert ":" not in os.path.basename(path)
    assert "/" not in os.path.basename(path)

    loaded = load_baseline(gpu, str(directory))
    assert loaded is not None
    assert loaded.gpu == gpu
    assert loaded.score == pytest.approx(0.3145)


def test_baseline_path_is_deterministic_for_the_same_gpu_id(tmp_path):
    directory = str(tmp_path)
    assert baseline_path(GPU, directory) == baseline_path(GPU, directory)
    assert baseline_path(GPU, directory).endswith("baseline-0000-03-00.0.json")


# ---------------------------------------------------------------------------
# to_dict / serialisation
# ---------------------------------------------------------------------------


def test_baseline_to_dict_round_trips_through_json():
    data = make_baseline().to_dict()
    assert json.loads(json.dumps(data)) == data
    assert data == {
        "gpu": GPU,
        "voltage_offset_mv": -50,
        "power_cap_w": 210.0,
        "score_key": "tokens_per_joule",
        "score": 0.3145,
        "recorded_at": NOW,
        "source": SWEEP_SOURCE,
    }


def test_baseline_to_dict_handles_missing_tuning():
    data = make_baseline(voltage_offset_mv=None, power_cap_w=None).to_dict()
    assert data["voltage_offset_mv"] is None
    assert data["power_cap_w"] is None
    assert json.loads(json.dumps(data)) == data


def test_drift_verdict_to_dict_round_trips_through_json():
    compared = compare(make_baseline(score=100.0), make_baseline(score=75.0)).to_dict()
    assert json.loads(json.dumps(compared)) == compared
    assert compared["compared"] is True
    assert compared["degraded"] is True
    assert isinstance(compared["drift_fraction"], float)
    assert isinstance(compared["reason"], str) and compared["reason"].strip()

    not_compared = compare(
        make_baseline(score_key="tokens_per_joule", score=1.0),
        make_baseline(score_key="efficiency", score=1.0),
    ).to_dict()
    assert json.loads(json.dumps(not_compared)) == not_compared
    assert not_compared["compared"] is False
    assert not_compared["drift_fraction"] is None
    assert not_compared["degraded"] is False
    assert not_compared["improved"] is False

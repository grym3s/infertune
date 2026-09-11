"""Unit tests for `client.analysis.analyse_sweep`.

All inputs are synthetic step dicts in the exact shape `client.binner`
emits. No hardware, daemon, GUI or network is touched.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from client.analysis import (
    SCORE_PROXY,
    SCORE_TOKENS,
    PowerBoundVerdict,
    analyse_sweep,
)


def make_step(
    index: Any,
    mv: Any,
    *,
    tokens_per_joule: Any = 0.3000,
    efficiency: Any = 100.0,
    mean_power_w: Any = 320.0,
    stable: Any = True,
):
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
        "tokens_per_s": 96.0,
        "tokens_per_joule": tokens_per_joule,
        "throughput_note": None,
    }


def real_sweep():
    """The measured shape: -50 mV best, -75/-100 flat, all near a 320 W cap."""
    return [
        make_step(0, 0, tokens_per_joule=0.3000, efficiency=95.4, mean_power_w=319.5),
        make_step(1, -25, tokens_per_joule=0.3082, efficiency=98.0, mean_power_w=320.1),
        make_step(2, -50, tokens_per_joule=0.3145, efficiency=100.0, mean_power_w=320.4),
        make_step(3, -75, tokens_per_joule=0.3143, efficiency=99.9, mean_power_w=320.2),
        make_step(4, -100, tokens_per_joule=0.3140, efficiency=99.7, mean_power_w=320.3),
    ]


def test_real_measured_sweep_is_power_bound_flat_and_best_at_minus_50():
    verdict = analyse_sweep(real_sweep())
    assert verdict.score_key == SCORE_TOKENS
    assert verdict.power_bound is True
    assert verdict.best_offset_mv == -50
    assert verdict.flat_beyond_best is True
    assert verdict.usable_steps == 5
    assert verdict.gain_over_baseline is not None
    assert 0.03 < verdict.gain_over_baseline < 0.06
    assert "-50" in verdict.reason
    assert verdict.reason.strip()


def test_real_measured_sweep_with_explicit_cap_is_power_bound():
    capped = analyse_sweep(real_sweep(), cap_w=320.0)
    assert capped.power_bound is True
    assert capped.best_offset_mv == -50
    assert "power-bound" in capped.reason
    assert capped.detail["cap_w"] == 320.0
    assert capped.reason.strip()


def test_continued_gains_at_depth_are_not_flat_and_not_power_bound():
    steps = [
        make_step(0, 0, tokens_per_joule=0.3000, mean_power_w=200.0),
        make_step(1, -25, tokens_per_joule=0.3200, mean_power_w=230.0),
        make_step(2, -50, tokens_per_joule=0.3450, mean_power_w=260.0),
        make_step(3, -75, tokens_per_joule=0.3720, mean_power_w=290.0),
    ]
    verdict = analyse_sweep(steps)
    assert verdict.best_offset_mv == -75
    assert verdict.flat_beyond_best is False
    assert verdict.power_bound is False
    assert verdict.reason.strip()
    assert analyse_sweep(steps, cap_w=400.0).power_bound is False


def test_power_plateau_without_cap_counts_as_power_bound():
    steps = [
        make_step(0, 0, tokens_per_joule=0.3000, mean_power_w=318.0),
        make_step(1, -25, tokens_per_joule=0.3100, mean_power_w=320.0),
        make_step(2, -50, tokens_per_joule=0.3120, mean_power_w=320.5),
        make_step(3, -75, tokens_per_joule=0.3121, mean_power_w=320.4),
    ]
    verdict = analyse_sweep(steps)
    assert verdict.power_bound is True
    assert verdict.reason.strip()


def test_fewer_than_two_usable_steps():
    steps = [
        make_step(0, 0, tokens_per_joule=0.3000),
        make_step(1, -25, tokens_per_joule=None),
        make_step(2, -50, tokens_per_joule=0.3100, stable=False),
    ]
    verdict = analyse_sweep(steps)
    assert verdict.usable_steps == 1
    assert verdict.power_bound is False
    assert verdict.best_offset_mv is None
    assert verdict.score_key == SCORE_TOKENS
    assert verdict.flat_beyond_best is False
    assert verdict.reason.strip()


def test_no_usable_score_at_all():
    steps = [
        make_step(0, 0, tokens_per_joule=None, efficiency=None),
        make_step(1, -25, tokens_per_joule=None, efficiency=None),
    ]
    verdict = analyse_sweep(steps)
    assert verdict.score_key is None
    assert verdict.usable_steps == 0
    assert verdict.power_bound is False
    assert verdict.best_offset_mv is None
    assert verdict.gain_over_baseline is None
    assert verdict.reason.strip()


def test_empty_sweep_is_reported_not_raised():
    verdict = analyse_sweep([])
    assert verdict.usable_steps == 0
    assert verdict.score_key is None
    assert verdict.power_bound is False
    assert verdict.reason.strip()


def test_repeats_at_same_offset_are_averaged():
    steps = [
        make_step(0, 0, tokens_per_joule=0.3000),
        make_step(1, -25, tokens_per_joule=0.3100),
        make_step(2, -25, tokens_per_joule=0.3300),
        make_step(3, -50, tokens_per_joule=0.3150),
        make_step(4, -50, tokens_per_joule=0.3170),
    ]
    verdict = analyse_sweep(steps)
    assert verdict.usable_steps == 5
    assert verdict.best_offset_mv == -25
    assert verdict.detail["score_at_-25mv"] == pytest.approx(0.3200)
    assert verdict.detail["score_at_-50mv"] == pytest.approx(0.3160)
    assert verdict.reason.strip()


def test_ties_go_to_the_shallowest_offset():
    steps = [
        make_step(0, 0, tokens_per_joule=0.3000),
        make_step(1, -25, tokens_per_joule=0.3200),
        make_step(2, -50, tokens_per_joule=0.3200),
    ]
    verdict = analyse_sweep(steps)
    assert verdict.best_offset_mv == -25
    assert verdict.detail["score_at_-25mv"] == verdict.detail["score_at_-50mv"]
    assert verdict.reason.strip()


def test_falls_back_to_efficiency_proxy_when_tokens_absent():
    steps = [
        make_step(0, 0, tokens_per_joule=None, efficiency=95.0),
        make_step(1, -25, tokens_per_joule=None, efficiency=99.0),
        make_step(2, -50, tokens_per_joule=None, efficiency=99.5),
    ]
    verdict = analyse_sweep(steps)
    assert verdict.score_key == SCORE_PROXY
    assert verdict.best_offset_mv == -50
    assert verdict.reason.strip()


def test_best_offset_at_baseline_has_zero_gain():
    steps = [
        make_step(0, 0, tokens_per_joule=0.4000),
        make_step(1, -25, tokens_per_joule=0.3800),
        make_step(2, -50, tokens_per_joule=0.3600),
    ]
    verdict = analyse_sweep(steps)
    assert verdict.best_offset_mv == 0
    assert verdict.gain_over_baseline == 0.0
    assert verdict.flat_beyond_best is True
    assert verdict.reason.strip()


def test_shallowest_offset_is_baseline_when_zero_is_missing():
    steps = [
        make_step(0, -25, tokens_per_joule=0.3100),
        make_step(1, -50, tokens_per_joule=0.3250),
        make_step(2, -75, tokens_per_joule=0.3251),
    ]
    verdict = analyse_sweep(steps)
    assert verdict.detail["baseline_offset_mv"] == -25.0
    assert verdict.best_offset_mv == -75
    assert verdict.gain_over_baseline == pytest.approx((0.3251 - 0.3100) / 0.3100)
    assert verdict.reason.strip()


def test_malformed_input_never_raises_and_always_has_a_reason():
    cases = [
        None,
        "not a list",
        123,
        3.5,
        {},
        (),
        [None, "x", 7, [], ()],
        [{"stable": True, "voltage_offset_mv": None, "tokens_per_joule": None}],
        [make_step(0, "bad-offset")],
        [make_step(0, 0, mean_power_w=None), make_step(1, -25, tokens_per_joule=None)],
        [make_step(0, 0, stable=1), make_step(1, -25, stable="yes")],
    ]
    for bad in cases:
        verdict = analyse_sweep(bad)
        assert isinstance(verdict, PowerBoundVerdict)
        assert verdict.reason.strip()
        assert verdict.score_key in (None, SCORE_TOKENS, SCORE_PROXY)


def test_to_dict_round_trips_to_plain_json_types():
    verdict = analyse_sweep(real_sweep(), cap_w=320.0)
    data = verdict.to_dict()
    assert json.loads(json.dumps(data)) == data
    assert isinstance(data["power_bound"], bool)
    assert isinstance(data["flat_beyond_best"], bool)
    assert isinstance(data["usable_steps"], int)
    assert data["best_offset_mv"] == -50
    assert isinstance(data["reason"], str) and data["reason"].strip()
    assert data["detail"]
    assert all(isinstance(key, str) for key in data["detail"])
    assert all(isinstance(value, float) for value in data["detail"].values())


def test_to_dict_round_trips_for_the_degenerate_verdict():
    for bad in (None, [], [make_step(0, 0, tokens_per_joule=None, efficiency=None)]):
        data = analyse_sweep(bad).to_dict()
        assert json.loads(json.dumps(data)) == data
        assert data["detail"]
        assert all(isinstance(value, float) for value in data["detail"].values())

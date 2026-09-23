"""Explicit, review-first adoption of a measured campaign proposal.

This service is deliberately independent of Qt and actual hardware.  Its RPC
dependency is the existing async client's ``request`` method, making the
order of persistence, application, and daemon-returned read-back testable.
"""

from __future__ import annotations

import dataclasses
import json
import time
from dataclasses import dataclass
from typing import Any, Mapping

from client.campaign import CampaignRecord, finalise_campaign
from client.regression import Baseline, DriftVerdict, compare, load_baseline, save_baseline, verdict_label
from shared.fan_presets import fan_policy_fan_dict
from shared.protocol import (
    METHOD_APPLY_PROFILE,
    METHOD_GET_STATE,
    METHOD_SAVE_PROFILE,
    METHOD_SET_FAN_CURVE,
    METHOD_SET_FAN_MODE,
)


@dataclass(frozen=True)
class FanPolicyReceipt:
    """Requested policy kept separate from what the daemon confirmed."""

    policy: str
    requested_fan: dict
    readback_confirmed: bool
    confirmed_state: dict | None
    reason: str | None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class AdoptionReceipt:
    campaign_id: str
    profile_name: str
    readback_confirmed: bool
    adopted_at: float

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _identity(value: Mapping[str, Any]) -> str:
    return json.dumps(dict(value), sort_keys=True, separators=(",", ":"), default=str)


def baseline_from_campaign(record: CampaignRecord, *, recorded_at: float) -> Baseline | None:
    """Build a comparable baseline solely from finalized measured evidence."""
    proposal = record.proposed_profile
    if not isinstance(proposal, Mapping):
        return None
    provenance = proposal.get("provenance")
    if not isinstance(provenance, Mapping):
        return None
    score_key, score = provenance.get("score_key"), provenance.get("score_value")
    if not isinstance(score_key, str) or isinstance(score, bool) or not isinstance(score, (int, float)) or score <= 0:
        return None
    gpu = record.hardware.get("gpu") or record.hardware.get("id")
    if not isinstance(gpu, str) or not gpu:
        return None
    source = provenance.get("source")
    if not isinstance(source, str) or not source:
        return None
    adapter_identity = record.workload.get("throughput_source")
    if not isinstance(adapter_identity, str) or not adapter_identity:
        adapter_identity = None
    return Baseline(
        gpu=gpu, voltage_offset_mv=proposal.get("voltage_offset_mv"),
        power_cap_w=proposal.get("power_cap_w"), score_key=score_key, score=float(score),
        recorded_at=recorded_at, source=source,
        adapter_identity=adapter_identity,
        model_identity=_identity(record.workload), hardware_identity=_identity(record.hardware),
    )


class OptimizationController:
    """Keep review passive until an explicit adoption request succeeds."""

    def __init__(self, rpc: Any, baseline_directory: str, *, now: Any = time.time):
        self.rpc = rpc
        self.baseline_directory = baseline_directory
        self._now = now
        self.record: CampaignRecord | None = None

    def review(self, record: CampaignRecord) -> CampaignRecord:
        if not isinstance(record, CampaignRecord):
            raise TypeError("review requires a CampaignRecord")
        self.record = record if record.proposed_profile is not None else finalise_campaign(record)
        return self.record

    def _proposal_and_gpu(self) -> tuple[CampaignRecord, dict[str, Any], str]:
        if self.record is None or not isinstance(self.record.proposed_profile, Mapping):
            raise ValueError("no proposed profile is available for review")
        proposal = dict(self.record.proposed_profile)
        gpu = self.record.hardware.get("gpu") or self.record.hardware.get("id")
        if not isinstance(gpu, str) or not gpu:
            raise ValueError("campaign has no GPU identity")
        return self.record, proposal, gpu

    async def save_proposal(self) -> Mapping[str, Any]:
        _record, proposal, _gpu = self._proposal_and_gpu()
        saved = await self.rpc.request(METHOD_SAVE_PROFILE, {"profile": proposal})
        if not isinstance(saved, Mapping):
            raise ValueError("daemon returned an invalid saved profile")
        return saved

    async def adopt_proposal(self) -> AdoptionReceipt:
        record, proposal, gpu = self._proposal_and_gpu()
        if record.outcome != "completed":
            raise ValueError("refusing adoption because campaign was not completed")
        if not record.restore.confirmed:
            raise ValueError("refusing adoption because campaign restore was not confirmed")
        adopted_at = float(self._now())
        baseline = baseline_from_campaign(record, recorded_at=adopted_at)
        if baseline is None:
            raise ValueError("confirmed adoption lacks a comparable measured baseline")
        saved = await self.rpc.request(METHOD_SAVE_PROFILE, {"profile": proposal})
        if not isinstance(saved, Mapping):
            raise ValueError("daemon returned an invalid saved profile")
        if dict(saved) != proposal:
            raise ValueError("daemon saved a profile different from the reviewed proposal")
        name = saved.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("saved proposal has no profile name")
        readback = await self.rpc.request(METHOD_APPLY_PROFILE, {"gpu": gpu, "profile": dict(saved), "wake": True})
        if not isinstance(readback, Mapping):
            raise ValueError("daemon returned no profile read-back")
        matches = readback.get("gpu") == gpu and readback.get("profile") == name and all(
            readback.get(key) == saved.get(key)
            for key in ("power_cap_w", "voltage_offset_mv", "clock_offset_mhz")
            if saved.get(key) is not None
        )
        if not matches:
            raise ValueError("daemon read-back did not match the adopted profile identity or tuning")
        receipt = AdoptionReceipt(record.id, name, True, adopted_at)
        self.record = dataclasses.replace(record, adoption=receipt.to_dict())
        save_baseline(baseline, self.baseline_directory)
        return receipt

    def load_baseline(self) -> Baseline | None:
        if self.record is None:
            return None
        gpu = self.record.hardware.get("gpu") or self.record.hardware.get("id")
        return load_baseline(gpu, self.baseline_directory) if isinstance(gpu, str) else None

    def assess_regression(self, current: Baseline) -> tuple[str, DriftVerdict]:
        baseline = self.load_baseline()
        if baseline is None:
            verdict = DriftVerdict(False, None, 0.10, False, False, "Not comparable: no adopted baseline exists.")
        else:
            verdict = compare(baseline, current)
        return verdict_label(verdict), verdict

    async def select_fan_policy(self, policy: str, *, gpu: str | None = None) -> FanPolicyReceipt:
        """Apply one named fan policy and report exactly what was confirmed.

        The requested shape and the daemon read-back stay separate in the
        receipt; a refusal or mismatch never silently rewrites intent.
        """
        requested = fan_policy_fan_dict(policy)
        if requested is None:
            raise ValueError(f"unknown fan policy {policy!r}")
        if gpu is None:
            gpu = (self.record.hardware.get("gpu") or self.record.hardware.get("id")
                   if self.record is not None else None)
        if not isinstance(gpu, str) or not gpu:
            raise ValueError("no GPU identity for fan policy selection")
        if requested["mode"] == "auto":
            await self.rpc.request(METHOD_SET_FAN_MODE, {"gpu": gpu, "mode": "auto", "wake": True})
        else:
            await self.rpc.request(METHOD_SET_FAN_CURVE, {"gpu": gpu, "points": requested["curve"], "wake": True})
        try:
            state = await self.rpc.request(METHOD_GET_STATE, {"gpu": gpu})
        except Exception as exc:  # noqa: BLE001 - an honest receipt beats a crash
            return FanPolicyReceipt(policy, requested, False, None, f"read-back failed: {exc}")
        fan = state.get("fan") if isinstance(state, Mapping) else None
        if requested["mode"] == "auto":
            confirmed = isinstance(fan, Mapping) and fan.get("mode") == "auto"
        else:
            confirmed = (isinstance(fan, Mapping) and fan.get("mode") == "curve"
                         and [list(p) for p in (fan.get("curve") or [])]
                         == [list(p) for p in requested["curve"]])
        reason = None if confirmed else "daemon fan read-back did not match the requested policy"
        return FanPolicyReceipt(policy, requested, confirmed, dict(state) if isinstance(state, Mapping) else None, reason)

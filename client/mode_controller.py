"""The deterministic mode controller state machine.

Pure rule evaluation and state transitions live here. Platform providers
(see ``controller_runtime``) only produce evidence; this module reduces
that evidence to a mode, applies hysteresis between automatic
non-conflict states, and drives a ``ProfileApplier``.

Invariants:

- ``conflict`` and ``degraded`` never invoke the applier.
- A failed or timed-out apply preserves the last confirmed profile and
  records a receipt with a non-empty reason.
- A successful apply updates the confirmed profile only after read-back.
- Simultaneous gaming and inference enters ``conflict``; it does not
  guess.
"""

from __future__ import annotations

import math
from abc import abstractmethod
from dataclasses import dataclass, field
from time import monotonic, time as wall_time
from typing import Any, Mapping, Protocol

from client.controller_config import ControllerConfig

MODES = {
    "idle",
    "inference-loading",
    "inference-active",
    "gaming-active",
    "conflict",
    "degraded",
}


class ProfileApplier(Protocol):
    """Applies a profile and reports the read-back result."""

    @abstractmethod
    def profile_for_mode(self, mode: str) -> str | None:  # pragma: no cover
        ...

    @abstractmethod
    def apply(self, profile: str) -> "ApplyReceipt":  # pragma: no cover
        ...


#: Default mode-to-profile mapping when no config is supplied.
_DEFAULT_PROFILE_FOR_MODE = {
    "idle": "Stock",
    "inference-loading": "AI",
    "inference-active": "AI",
    "gaming-active": "Game",
}


@dataclass(frozen=True)
class WorkloadEvidence:
    """One observation of workload facts, with a completeness flag."""

    inference_active: bool = False
    inference_loading: bool = False
    gaming_active: bool = False
    complete: bool = True
    observed_at: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ApplyReceipt:
    """The outcome of one apply attempt, including the read-back."""

    requested_profile: str
    confirmed_profile: str | None
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.reason is None and self.confirmed_profile is not None


@dataclass
class ModeState:
    """The controller's current, observable state."""

    mode: str = "idle"
    confirmed_profile: str | None = None
    pending_choice: bool = False
    last_receipt: ApplyReceipt | None = None
    hysteresis_deadline: float = 0.0
    observed_at: float = 0.0
    evidence: WorkloadEvidence | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "confirmed_profile": self.confirmed_profile,
            "pending_choice": self.pending_choice,
            "last_receipt": (
                None
                if self.last_receipt is None
                else {
                    "requested_profile": self.last_receipt.requested_profile,
                    "confirmed_profile": self.last_receipt.confirmed_profile,
                    "reason": self.last_receipt.reason,
                }
            ),
            "hysteresis_deadline": self.hysteresis_deadline,
            "observed_at": self.observed_at,
        }


def decide_mode(evidence: WorkloadEvidence) -> str:
    """Reduce one evidence observation to a mode."""
    if not evidence.complete:
        return "degraded"
    if evidence.inference_active and evidence.gaming_active:
        return "conflict"
    if evidence.inference_loading:
        return "inference-loading"
    if evidence.inference_active:
        return "inference-active"
    if evidence.gaming_active:
        return "gaming-active"
    return "idle"


def _stored_time(value: object) -> float:
    """Reject invalid or negative persisted monotonic timestamps."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return 0.0
    return max(0.0, float(value))


class ModeController:
    """The deterministic controller. Feed it evidence; read its snapshot."""

    def __init__(
        self,
        config: ControllerConfig | None = None,
        hysteresis_seconds: float = 5.0,
        applier: ProfileApplier | None = None,
    ) -> None:
        self._config = config
        self._hysteresis = hysteresis_seconds
        self._applier = applier
        self._state = ModeState()
        self._override: tuple[str, str] | None = None

    # -- read side ---------------------------------------------------------

    @property
    def snapshot(self) -> ModeState:
        return self._state

    @property
    def applier(self) -> ProfileApplier | None:
        return self._applier

    def export_state(self) -> dict[str, Any]:
        """Return JSON-ready state for the shared controller config file."""
        result = self._state.to_dict()
        result["clock_origin"] = wall_time() - monotonic()
        result["override"] = (
            None if self._override is None
            else {"mode": self._override[0], "profile": self._override[1]}
        )
        if self._state.evidence is not None:
            evidence = self._state.evidence
            result["evidence"] = {
                "inference_active": evidence.inference_active,
                "inference_loading": evidence.inference_loading,
                "gaming_active": evidence.gaming_active,
                "complete": evidence.complete,
                "observed_at": evidence.observed_at,
                "raw": evidence.raw,
            }
        return result

    def restore_state(self, payload: Mapping[str, Any], *, confirmed_profile: str | None) -> None:
        """Restore policy state; only live daemon read-back confirms hardware."""
        if not isinstance(payload, Mapping):
            raise ValueError("controller state must be an object")
        mode = payload.get("mode", "idle")
        if not isinstance(mode, str) or mode not in MODES:
            raise ValueError(f"unknown persisted mode: {mode!r}")
        override = payload.get("override")
        restored_override = None
        if override is not None:
            if not isinstance(override, Mapping):
                raise ValueError("persisted override must be an object")
            override_mode = override.get("mode")
            override_profile = override.get("profile")
            if (not isinstance(override_mode, str) or override_mode not in MODES
                    or not isinstance(override_profile, str) or not override_profile):
                raise ValueError("persisted override needs a valid mode and profile")
            restored_override = (override_mode, override_profile)
            mode = override_mode
        if confirmed_profile is not None and (not isinstance(confirmed_profile, str) or not confirmed_profile):
            raise ValueError("live confirmed profile must be a non-empty string")
        now = monotonic()
        observed_at = _stored_time(payload.get("observed_at", 0.0))
        deadline = _stored_time(payload.get("hysteresis_deadline", 0.0))
        saved_origin = payload.get("clock_origin")
        same_clock = (
            isinstance(saved_origin, (int, float))
            and not isinstance(saved_origin, bool)
            and math.isfinite(saved_origin)
            and abs(saved_origin - (wall_time() - now)) <= 2.0
        )
        if not same_clock or observed_at > now:
            # A reboot or wall-clock adjustment invalidates the old window.
            observed_at = 0.0
            deadline = 0.0
        elif not (deadline > now and 0 < deadline - observed_at <= self._hysteresis):
            deadline = 0.0
        receipt = None
        stored_receipt = payload.get("last_receipt")
        if isinstance(stored_receipt, Mapping):
            requested = stored_receipt.get("requested_profile")
            confirmed = stored_receipt.get("confirmed_profile")
            reason = stored_receipt.get("reason")
            if (isinstance(requested, str) and requested
                    and (confirmed is None or isinstance(confirmed, str))
                    and (reason is None or isinstance(reason, str) and bool(reason))):
                receipt = ApplyReceipt(requested, confirmed, reason)
                if receipt.ok and receipt.confirmed_profile != confirmed_profile:
                    receipt = None
        evidence = payload.get("evidence")
        restored_evidence = None
        if isinstance(evidence, Mapping):
            raw = evidence.get("raw", {})
            if not isinstance(raw, Mapping):
                raise ValueError("persisted evidence raw must be an object")
            restored_evidence = WorkloadEvidence(
                inference_active=bool(evidence.get("inference_active", False)),
                inference_loading=bool(evidence.get("inference_loading", False)),
                gaming_active=bool(evidence.get("gaming_active", False)),
                complete=False,  # persisted evidence cannot authorize a new apply
                observed_at=observed_at,
                raw=dict(raw),
            )
        pending_choice = bool(payload.get("pending_choice", False))
        if restored_override is not None and confirmed_profile != restored_override[1]:
            mode = "degraded"
            pending_choice = True
            receipt = ApplyReceipt(
                requested_profile=restored_override[1],
                confirmed_profile=confirmed_profile,
                reason="manual override requires confirmation after daemon state changed",
            )
        self._override = restored_override
        self._state = ModeState(
            mode=mode,
            confirmed_profile=confirmed_profile,
            pending_choice=pending_choice,
            last_receipt=receipt,
            hysteresis_deadline=deadline,
            observed_at=observed_at,
            evidence=restored_evidence,
        )

    # -- user override -----------------------------------------------------

    def select_mode(self, mode: str, profile: str) -> ModeState:
        """A user explicitly selects a mode and profile. This wins until
        ``release_override`` is called."""
        if mode not in MODES:
            raise ValueError(f"unknown mode: {mode!r}")
        self._override = (mode, profile)
        self._state.mode = mode
        self._state.confirmed_profile = profile
        self._state.pending_choice = False
        return self._state

    def release_override(self) -> ModeState:
        """Release the user override; re-derive from the last evidence."""
        self._override = None
        if self._state.evidence is not None:
            self._observe(self._state.evidence)
        return self._state

    # -- main loop ---------------------------------------------------------

    def observe(self, evidence: WorkloadEvidence) -> ModeState:
        self._observe(evidence)
        return self._state

    def _observe(self, evidence: WorkloadEvidence) -> ModeState:
        desired = decide_mode(evidence)
        current = self._state.mode

        if self._override is not None:
            # An explicit selection wins; do not change mode or apply.
            self._state.evidence = evidence
            self._state.observed_at = evidence.observed_at
            return self._state

        # Conflict and degraded are immediate (no hysteresis).
        if desired in ("conflict", "degraded"):
            self._state.mode = desired
            self._state.evidence = evidence
            self._state.observed_at = evidence.observed_at
            if desired == "conflict":
                self._state.pending_choice = True
            # Never apply on conflict or degraded.
            return self._state

        rule_profile, ambiguous = self._matching_rule_profile(desired, evidence)
        if ambiguous:
            self._state.mode = "conflict"
            self._state.pending_choice = True
            self._state.evidence = evidence
            self._state.observed_at = evidence.observed_at
            return self._state

        # Automatic non-conflict: apply hysteresis.
        if desired != current:
            if current in ("conflict", "degraded") or evidence.observed_at >= self._state.hysteresis_deadline:
                self._state.mode = desired
                self._state.hysteresis_deadline = (
                    evidence.observed_at + self._hysteresis
                )
        # Same mode: do not reset the deadline.

        self._state.evidence = evidence
        self._state.observed_at = evidence.observed_at
        self._state.pending_choice = False

        if desired != self._state.mode:
            # Hysteresis held the previous mode and its confirmed profile.
            return self._state

        # Drive the applier for a desired automatic profile.
        desired_profile = self._desired_profile(desired, rule_profile)
        if (
            self._applier is not None
            and desired_profile is not None
            and desired_profile != self._state.confirmed_profile
        ):
            receipt = self._applier.apply(desired_profile)
            self._state.last_receipt = receipt
            if receipt.ok:
                self._state.confirmed_profile = receipt.confirmed_profile
        return self._state

    def _matching_rule_profile(self, mode: str, evidence: WorkloadEvidence) -> tuple[str | None, bool]:
        if self._config is None:
            return None, False
        raw = evidence.raw
        application = raw.get("application")
        app = application.get("app") if isinstance(application, Mapping) else None
        application_id = raw.get("application_id")
        if application_id is None and isinstance(app, Mapping):
            application_id = app.get("window_class") or app.get("initial_class")
        identities = {
            "endpoint": raw.get("endpoint"),
            "model": raw.get("model"),
            "application": application_id,
            "workload-class": "gaming" if mode == "gaming-active" else (
                "inference" if mode in ("inference-active", "inference-loading") else None
            ),
        }
        matches = []
        for rule in self._config.rules:
            if not rule.enabled:
                continue
            selector = rule.selector
            if selector.kind == "idle":
                matched = mode == "idle"
            else:
                actual = identities.get(selector.kind)
                expected = getattr(selector, {
                    "application": "application_id", "workload-class": "workload_class",
                }.get(selector.kind, selector.kind))
                matched = (
                    isinstance(actual, str) and isinstance(expected, str)
                    and actual.casefold() == expected.casefold()
                )
            if matched:
                matches.append(rule)
        if not matches:
            return None, False
        priority = max(rule.priority for rule in matches)
        profiles = {rule.profile for rule in matches if rule.priority == priority}
        return (next(iter(profiles)), False) if len(profiles) == 1 else (None, True)

    def _desired_profile(self, mode: str, rule_profile: str | None) -> str | None:
        if rule_profile is not None:
            return rule_profile
        if self._config is not None and mode == "idle" and self._config.idle_profile:
            return self._config.idle_profile
        # 2. The applier's own mapping, if it provides one.
        if self._applier is not None:
            from_mode = self._applier.profile_for_mode(mode)
            if from_mode is not None:
                return from_mode
        # 3. The default mapping.
        return _DEFAULT_PROFILE_FOR_MODE.get(mode)

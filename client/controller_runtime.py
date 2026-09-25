"""Portable application providers and the controller runtime.

The runtime is the thin adapter between the pure state machine
(``mode_controller``) and the platform. It:

- selects an evidence provider (window metadata when the desktop
  supports it, process evidence otherwise),
- feeds the workload evidence to the state machine, and
- drives a daemon-backed applier whose read-back is recorded as a
  receipt.

Providers only produce evidence; they never apply a profile.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from client.appdetect import ForegroundApp, ForegroundDetector
from client.mode_controller import (
    ApplyReceipt,
    ModeController,
    WorkloadEvidence,
)

#: Desktops whose window manager we can query for the focused window.
_WINDOW_DESKTOPS = ("hyprland",)


@dataclass(frozen=True)
class ApplicationEvidence:
    """One observation of application facts, from a named source."""

    source: str  # "window" or "process"
    reason: str
    app: ForegroundApp | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "reason": self.reason,
            "app": None if self.app is None else self.app.to_dict(),
        }


@dataclass
class RuntimeSnapshot:
    """The runtime's observable state after one poll."""

    mode: str
    confirmed_profile: str | None
    last_receipt: ApplyReceipt | None
    application_evidence: ApplicationEvidence
    pending_choice: bool = False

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
            "application_evidence": self.application_evidence.to_dict(),
        }


def _run_sync(coro):
    """Run an awaitable from a synchronous context, robustly."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


@dataclass(frozen=True)
class RevertReceipt:
    """The outcome of one auto-revert attempt, persisted with state."""

    event_ids: tuple[str, ...]
    requested_profile: str | None
    confirmed_profile: str | None
    attempted_at: float
    confirmed: bool
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_ids": list(self.event_ids),
            "requested_profile": self.requested_profile,
            "confirmed_profile": self.confirmed_profile,
            "attempted_at": self.attempted_at,
            "confirmed": self.confirmed,
            "reason": self.reason,
        }


def _event_token(event_id: str | None, event: Any) -> str:
    """A stable dedup token: the event ID when supplied, else the event's
    kind/gpu/at signature."""
    if event_id:
        return f"id:{event_id}"
    kind = getattr(event, "kind", None)
    gpu = getattr(event, "gpu", None)
    at = getattr(event, "at", None)
    return f"sig:{kind}:{gpu}:{at}"


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------


class ProcessProvider:
    """Process-evidence provider: no window metadata, identity by process."""

    def gather(self) -> ApplicationEvidence:
        return ApplicationEvidence(
            source="process",
            reason="window matching unavailable; using process evidence",
        )


class HyprlandProvider:
    """Window-evidence provider: wraps the existing ForegroundDetector."""

    def __init__(self, detector: ForegroundDetector | None = None) -> None:
        self._detector = detector or ForegroundDetector()

    def gather(self) -> ApplicationEvidence:
        app = self._detector.detect()
        if app.known:
            return ApplicationEvidence(
                source="window",
                reason=f"focused window: {app.reason}",
                app=app,
            )
        # The window could not be read; fall back to process evidence and
        # explain the limitation rather than guessing.
        return ApplicationEvidence(
            source="process",
            reason="window matching unavailable; using process evidence",
            app=app,
        )


def select_provider(env: Mapping[str, str]) -> ProcessProvider | HyprlandProvider:
    """Choose the evidence provider for the current desktop."""
    desktop = str(env.get("XDG_CURRENT_DESKTOP", "")).lower()
    for known in _WINDOW_DESKTOPS:
        if known in desktop:
            return HyprlandProvider()
    return ProcessProvider()


# ---------------------------------------------------------------------------
# Applier
# ---------------------------------------------------------------------------


class DaemonApplier:
    """A ProfileApplier backed by the daemon's apply_profile RPC.

    A successful apply is confirmed only after the read-back matches the
    requested profile; a mismatch or a daemon error produces a degraded
    receipt with a non-empty reason.
    """

    def __init__(self, ipc_client) -> None:
        self._ipc = ipc_client

    def profile_for_mode(self, mode: str) -> str | None:
        return None

    def apply(self, profile: str) -> ApplyReceipt:
        try:
            result = _run_sync(
                self._ipc.request("apply_profile", {"profile": profile})
            )
        except Exception as exc:  # noqa: BLE001 - any RPC failure degrades
            return ApplyReceipt(
                requested_profile=profile, confirmed_profile=None, reason=str(exc)
            )
        confirmed = result.get("confirmed") if isinstance(result, Mapping) else None
        if confirmed == profile:
            return ApplyReceipt(
                requested_profile=profile, confirmed_profile=confirmed, reason=None
            )
        return ApplyReceipt(
            requested_profile=profile,
            confirmed_profile=confirmed,
            reason=f"read-back {confirmed!r} != requested {profile!r}",
        )


# ---------------------------------------------------------------------------
# Runtime
# ---------------------------------------------------------------------------


class ControllerRuntime:
    """Owns the provider, the applier, and the state machine."""

    def __init__(
        self,
        applier: DaemonApplier | None = None,
        provider_factory: Callable[[Mapping[str, str]], Any] | None = None,
        controller: ModeController | None = None,
        hysteresis_seconds: float = 5.0,
        watcher: Any | None = None,
    ) -> None:
        self._applier = applier
        self._watcher = watcher
        self._seen_event_ids: set[str] = set()
        self._provider_factory = provider_factory or select_provider
        self._controller = controller or ModeController(
            applier=applier, hysteresis_seconds=hysteresis_seconds
        )
        self._last_application_evidence: ApplicationEvidence | None = None
        self._last_requested: str | None = None
        self._last_receipt: RevertReceipt | None = None
        if watcher is not None and hasattr(watcher, "apply_callback"):
            self._install_receipt_capture(watcher)

    def _install_receipt_capture(self, watcher: Any) -> None:
        """Take ownership of the watcher's apply action so the runtime
        records exactly one receipt per revert. The runtime is the adapter
        that owns daemon RPC, so it performs the apply itself and does not
        also invoke a previously registered callback (which would apply a
        second time)."""

        def capturing(profile: str) -> None:
            self._last_requested = profile
            receipt = (
                self._applier.apply(profile)
                if self._applier is not None
                else None
            )
            if receipt is not None:
                self._last_receipt = RevertReceipt(
                    event_ids=(),
                    requested_profile=profile,
                    confirmed_profile=receipt.confirmed_profile,
                    attempted_at=time.time(),
                    confirmed=receipt.ok,
                    reason=receipt.reason,
                )

        watcher.apply_callback(capturing)

    @property
    def last_revert_receipt(self) -> RevertReceipt | None:
        return self._last_receipt

    @property
    def applier(self) -> DaemonApplier | None:
        return self._applier

    @property
    def watcher(self) -> Any | None:
        return self._watcher

    @property
    def controller(self) -> ModeController:
        return self._controller

    @property
    def last_application_evidence(self) -> ApplicationEvidence | None:
        return self._last_application_evidence

    def start(self) -> None:
        """No-op for the synchronous runtime; present for the service."""

    def stop(self) -> None:
        """No-op for the synchronous runtime; present for the service."""

    def poll_once_sync(
        self,
        evidence: WorkloadEvidence,
        env: Mapping[str, str] | None = None,
    ) -> RuntimeSnapshot:
        """Gather application evidence, feed the state machine, and return
        the resulting snapshot."""
        env = dict(env or {})
        provider = self._provider_factory(env)
        app_evidence = provider.gather()
        self._last_application_evidence = app_evidence
        state = self._controller.observe(evidence)
        return RuntimeSnapshot(
            mode=state.mode,
            confirmed_profile=state.confirmed_profile,
            last_receipt=state.last_receipt,
            application_evidence=app_evidence,
            pending_choice=state.pending_choice,
        )

    def note_event(self, event, *, id: str | None = None) -> RevertReceipt | None:
        """Feed a watchdog/reset event to the auto-revert watcher.

        A stable event ID (or the event's kind/gpu/at signature) deduplicates
        the same event, so a repeated notification applies the revert exactly
        once. Returns the :class:`RevertReceipt` when a revert was applied,
        else None.
        """
        token = _event_token(id, event)
        if token in self._seen_event_ids:
            return self._last_receipt
        self._seen_event_ids.add(token)
        if self._watcher is None:
            return None
        at = getattr(event, "at", None)
        self._watcher.note_event(event, now=at)
        if self._last_receipt is not None:
            self._last_receipt = RevertReceipt(
                event_ids=(token,),
                requested_profile=self._last_receipt.requested_profile,
                confirmed_profile=self._last_receipt.confirmed_profile,
                attempted_at=self._last_receipt.attempted_at,
                confirmed=self._last_receipt.confirmed,
                reason=self._last_receipt.reason,
            )
        return self._last_receipt

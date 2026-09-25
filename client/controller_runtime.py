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
    ) -> None:
        self._applier = applier
        self._provider_factory = provider_factory or select_provider
        self._controller = controller or ModeController(
            applier=applier, hysteresis_seconds=hysteresis_seconds
        )
        self._last_application_evidence: ApplicationEvidence | None = None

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

    def note_event(self, event) -> Any:
        """Forward a watchdog/reset event to the auto-revert watcher."""
        if self._controller is not None and hasattr(self._controller, "note_event"):
            return self._controller.note_event(event)
        return None

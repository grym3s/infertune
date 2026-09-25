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
from pathlib import Path
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from client.appdetect import DEFAULT_RULES, ForegroundApp, ForegroundDetector
from client.mode_controller import (
    ApplyReceipt,
    MODES,
    ModeController,
    WorkloadEvidence,
)

# These are profiles that the daemon actually ships. A user profile can still
# be selected explicitly, but automatic modes must work on a fresh install.
DEFAULT_PROFILE_FOR_MODE = {
    "idle": "Stock",
    "inference-loading": "Efficiency",
    "inference-active": "Efficiency",
    "gaming-active": "Performance",
}

#: Desktops whose window manager we can query for the focused window.
_WINDOW_DESKTOPS = ("hyprland",)


@dataclass(frozen=True)
class ApplicationEvidence:
    """One observation of application facts, from a named source."""

    source: str  # "window" or "process"
    reason: str
    app: ForegroundApp | None = None
    workloads: frozenset[str] = frozenset()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "reason": self.reason,
            "app": None if self.app is None else self.app.to_dict(),
            "workloads": sorted(self.workloads),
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

    def __init__(self, proc_root: str | Path = "/proc") -> None:
        self._proc_root = Path(proc_root)

    def gather(self) -> ApplicationEvidence:
        known = {rule.match.casefold(): rule.workload for rule in DEFAULT_RULES}
        matched: set[str] = set()
        workloads: set[str] = set()
        try:
            entries = self._proc_root.iterdir()
            for entry in entries:
                if not entry.name.isdigit():
                    continue
                try:
                    with (entry / "comm").open(encoding="utf-8", errors="replace") as stream:
                        name = stream.read(64).strip().casefold()
                except (OSError, UnicodeError):
                    continue  # A process may exit between listing and reading.
                workload = known.get(name)
                if workload is not None:
                    matched.add(name)
                    workloads.add(workload)
        except OSError as exc:
            return ApplicationEvidence(
                source="process",
                reason=f"window matching unavailable; process table unavailable: {exc}",
            )
        return ApplicationEvidence(
            source="process",
            reason=(
                "window matching unavailable; matched running processes: " + ", ".join(sorted(matched))
                if matched else "window matching unavailable; no known workload processes"
            ),
            workloads=frozenset(workloads),
        )


class HyprlandProvider:
    """Window-evidence provider: wraps the existing ForegroundDetector."""

    def __init__(
        self,
        detector: ForegroundDetector | None = None,
        process_provider: ProcessProvider | None = None,
    ) -> None:
        self._detector = detector or ForegroundDetector()
        self._process_provider = process_provider or ProcessProvider()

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
        process = self._process_provider.gather()
        return ApplicationEvidence(
            source="process",
            reason=f"{app.reason}; {process.reason}",
            app=app,
            workloads=process.workloads,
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

    def __init__(
        self,
        ipc_client,
        *,
        gpu_supplier: Callable[[], str | None] | None = None,
        profile_supplier: Callable[[str], Mapping[str, Any] | None] | None = None,
    ) -> None:
        self._ipc = ipc_client
        self._gpu_supplier = gpu_supplier
        self._profile_supplier = profile_supplier

    def profile_for_mode(self, mode: str) -> str | None:
        return DEFAULT_PROFILE_FOR_MODE.get(mode)

    def _request(self, method: str, params: dict[str, Any]) -> Any:
        call_sync = getattr(self._ipc, "call_sync", None)
        if callable(call_sync):
            return call_sync(method, params)
        return _run_sync(self._ipc.request(method, params))

    def _target_gpu(self) -> str:
        if self._gpu_supplier is not None:
            gpu = self._gpu_supplier()
            if not gpu:
                raise ValueError("no GPU selected")
            return gpu
        gpus = self._request("list_gpus", {})
        if not isinstance(gpus, list) or not gpus:
            raise ValueError("no GPU available")
        gpu = gpus[0].get("id") if isinstance(gpus[0], Mapping) else None
        if not isinstance(gpu, str) or not gpu:
            raise ValueError("daemon returned no GPU ID")
        return gpu

    def _profile(self, name: str) -> Mapping[str, Any]:
        if self._profile_supplier is not None:
            profile = self._profile_supplier(name)
            if profile is not None:
                return profile
        profiles = self._request("list_profiles", {})
        if isinstance(profiles, list):
            for profile in profiles:
                if isinstance(profile, Mapping) and profile.get("name") == name:
                    return profile
        raise ValueError(f"profile {name!r} is unavailable")

    def confirmed_profile_from_readback(self) -> str | None:
        """Seed controller state from live hardware plus daemon apply history."""
        gpu = self._target_gpu()
        live = self._request("get_state", {"gpu": gpu})
        _require_live_state(live, gpu)
        if isinstance(live, Mapping) and live.get("stock") is True:
            return "Stock"
        status = self._request("daemon_status", {})
        return _confirmed_profile(live, status, gpu)

    def apply(self, profile: str) -> ApplyReceipt:
        try:
            gpu = self._target_gpu()
            if profile == "Stock":
                result = self._request("reset_defaults", {"gpu": gpu})
                if isinstance(result, Mapping) and result.get("stock") is True:
                    return ApplyReceipt(profile, "Stock")
                return ApplyReceipt(profile, None, "reset read-back did not confirm stock settings")
            profile_dict = self._profile(profile)
            result = self._request(
                "apply_profile", {"gpu": gpu, "profile": dict(profile_dict)}
            )
        except Exception as exc:  # noqa: BLE001 - any RPC failure degrades
            return ApplyReceipt(
                requested_profile=profile, confirmed_profile=None, reason=str(exc)
            )
        confirmed = result.get("profile") if isinstance(result, Mapping) else None
        if confirmed == profile:
            return ApplyReceipt(
                requested_profile=profile, confirmed_profile=confirmed, reason=None
            )
        return ApplyReceipt(
            requested_profile=profile,
            confirmed_profile=confirmed,
            reason=f"read-back {confirmed!r} != requested {profile!r}",
        )


def _require_live_state(live: Any, gpu: str) -> None:
    if not isinstance(live, Mapping) or live.get("gpu") != gpu or not isinstance(live.get("stock"), bool):
        raise ValueError(f"live GPU state unavailable for {gpu}")


def _confirmed_profile(live: Any, status: Any, gpu: str) -> str | None:
    if live.get("stock") is True:
        return "Stock"
    applied = status.get("applied", {}).get(gpu) if isinstance(status, Mapping) else None
    if not isinstance(applied, Mapping):
        return None
    profile = applied.get("profile")
    if not isinstance(profile, str) or not profile:
        return None
    direct = live.get("profile")
    if direct not in (None, profile):
        return None
    for field in ("power_cap_w", "voltage_offset_mv", "clock_offset_mhz", "fan", "stock"):
        if live.get(field) != applied.get(field):
            return None
    return profile


async def confirmed_profile_from_daemon(request_async, gpu: str) -> str | None:
    """Async variant for the background service's IPC client."""
    live = await request_async("get_state", {"gpu": gpu})
    _require_live_state(live, gpu)
    if isinstance(live, Mapping) and live.get("stock") is True:
        return "Stock"
    status = await request_async("daemon_status", {})
    return _confirmed_profile(live, status, gpu)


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
        self._requests: list = []
        self._start_count = 0
        self._running = False
        if watcher is not None and hasattr(watcher, "apply_callback"):
            self._install_receipt_capture(watcher)

    @property
    def start_count(self) -> int:
        """How many times `start()` has been called (idempotent; a second
        call does not increment)."""
        return self._start_count

    @property
    def is_running(self) -> bool:
        """Whether the runtime is in its started state."""
        return self._running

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

    # -- user-facing routing (tray actions land here) -----------------------

    def select_mode(self, mode: str, profile: str) -> ApplyReceipt:
        """A user explicitly selects a workload mode and its profile. This
        wins until the override is released. The request is recorded so a
        caller can audit what was asked of the controller."""
        if mode not in MODES:
            raise ValueError(f"unknown mode: {mode!r}")
        self._requests.append((mode, profile))
        if self._applier is None:
            receipt = ApplyReceipt(profile, None, "no profile applier")
        else:
            receipt = self._applier.apply(profile)
        self._controller.snapshot.last_receipt = receipt
        if receipt.ok:
            self._controller.select_mode(mode, profile)
        return receipt

    def apply_profile(self, profile: str) -> ApplyReceipt:
        """Apply a profile through the applier and record the request. Used
        by the tray's 'Return to Stock' action (profile='Stock')."""
        self._requests.append(profile)
        receipt = self._applier.apply(profile) if self._applier else ApplyReceipt(profile, None, "no profile applier")
        self._controller.snapshot.last_receipt = receipt
        if receipt.ok:
            self._controller.snapshot.confirmed_profile = receipt.confirmed_profile
        return receipt

    @property
    def requests(self) -> list:
        """The user-facing requests routed through this runtime, in order.
        A mode selection is recorded as a ``(mode, profile)`` tuple; a bare
        profile apply (e.g. 'Return to Stock') is recorded as the profile
        string."""
        return self._requests

    def start(self) -> None:
        """Begin the runtime. Idempotent: a second call does not restart
        anything and does not increment `start_count`."""
        if not self._running:
            self._start_count += 1
        self._running = True

    def stop(self) -> None:
        """Stop the runtime. Safe before start() and safe twice."""
        self._running = False

    def poll_once_sync(
        self,
        evidence: WorkloadEvidence,
        env: Mapping[str, str] | None = None,
        application_evidence: ApplicationEvidence | None = None,
    ) -> RuntimeSnapshot:
        """Gather application evidence, feed the state machine, and return
        the resulting snapshot."""
        env = dict(env or {})
        app_evidence = application_evidence
        if app_evidence is None:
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

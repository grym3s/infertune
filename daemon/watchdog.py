"""Watchdog: thermal emergency (S1), driver reset / device-lost detection
(S4), crash-recovery re-apply on daemon start (S4), and the VRAM eviction
guard (the fix for the D3cold eviction freeze, project KB note
[[dgpu-vram-eviction-hazard]]).

Runs as one asyncio task per daemon (not per GPU) polling every known GPU's
telemetry each `poll_interval_s`. Every code path here is wrapped so the
task itself **never raises**: emergencies, driver errors, and even bugs in
notification delivery are caught, logged via `daemon_log`, and the loop
keeps going, per docs/SAFETY.md S4 ("emergency actions never raise").

Thermal emergency handling and the 30s recovery hold are timed through an
injectable `time_fn` (defaults to `time.monotonic`) so tests can advance a
fake clock instantly instead of sleeping for real seconds; `poll_interval_s`
governs only how often the loop wakes up to *check*, independent of that.

docs/SAFETY.md S2/S4 idle safety: the watchdog itself must never be the
thing that keeps a GPU awake. When a GPU has telemetry subscribers (per
`telemetry_source.has_subscribers()`), the watchdog's thermal check
piggy-backs on the samples that loop already read (`latest_sample()`) —
it never reads sensors on its own for that GPU. With no subscriber, it
reads sensors at most every `NO_SUBSCRIBER_SENSOR_INTERVAL_S` and only
after confirming (via the PM-safe-only `driver.is_awake()`) that the card
is already active; it never wakes a sleeping card just to check its
temperature. See docs/SAFETY.md S4 for the trade-off this implies: a GPU
with no subscriber and no watchdog-triggered wake can, in principle, stay
in a genuine thermal emergency undetected until either something
subscribes or the card wakes on its own; this is accepted because the
alternative (periodic watchdog-only sensor polling) is exactly the bug
this card fixes (a poll that never lets the card sleep).

Post-wake re-apply (the measured D3cold protocol): the VDDGFX voltage
offset does not survive a runtime suspend, so the watchdog watches each
GPU's monotonic `power/runtime_suspended_time` counter (a PM-safe read, so
this never wakes the card), and when the counter advances while the card
is active it re-applies the last known state once: settle, re-verify the
card is active, re-apply the offset with a bounded retry on transient
errors, then check the power cap (which survives suspend and is only
rewritten when it actually came back wrong). The woken event and whether
the re-apply succeeded are reported on `NOTIFY_WATCHDOG`.

The same wake moment is also when the limits a card could not report while
it was asleep are filled in: once the settle has elapsed and the card has
been re-verified active, the watchdog asks the driver for
`refresh_limits()`. That is the only place it is called, so these reads
happen exactly once per detected wake, with the card genuinely up, and a
card that stays asleep is never woken just to be measured. It is not a
timer and not a poll, and a failure there is logged and leaves the limits
honestly unknown with their reason instead of taking the task down.

The same loop is also the fan controller, because the daemon has no separate
one. Measured 2026-09-14 on the R9700: the fan is controlled only through
`gpu_od/fan_ctrl/fan_curve`, whose pwm floor is 30 %, and the kernel refuses a
curve containing pwm=0 with EINVAL -- so a committed table can never stop the
fan. True 0 RPM is the firmware's own automatic mode, and the daemon reaches
it by leaving the table with the firmware while the card is cool: at/above
`FAN_ENGAGE_C` (35 C, the owner's number) the configured curve is committed,
and once the junction falls to `FAN_ENGAGE_C - FAN_HYSTERESIS_C` the table is
released (`"r"` via fan mode auto) so the firmware's 0 RPM idle resumes. While
released and cool nothing is written. The decision itself is pure
(`shared.safety.evaluate_fan_engage`), and it runs on the telemetry this check
already has: the controller never reads a sensor on its own account.

The same gate answers the telemetry loop (`telemetry_quiet()`): while the table
is released and the last reading is at or below the release point, the loop's
sensor reads are the only thing keeping the card awake — a read lands, takes a
runtime-PM reference, and re-arms the card's 5 s autosuspend, so at the 9 s
idle floor the card sat in D0 for five seconds of every nine and the fan (which
stops only in D3cold) never stopped. In that state the loop is told to hold its
reads for `QUIET_SENSOR_INTERVAL_S` and to poll only the PM files in between,
so a card that has finally suspended is reported as asleep at once. Nothing
here claims that a card which is cool will stay cool: the reply is recomputed
from the last decision every poll, a workload that starts is served by the
firmware's own curve while the table is released, and a workload that makes the
card busy is read at the busy cadence (its own `gpu_busy_percent` is what
decides that), which is how the configured curve comes back within half a
minute.
"""

from __future__ import annotations

import asyncio
import dataclasses
import errno
import logging
import time
from typing import Any, Awaitable, Callable

from shared import safety
from shared.protocol import (
    FAN_CONTROL_CURVE,
    FAN_CONTROL_FIRMWARE,
    JsonRpcError,
    NOTIFY_DAEMON_LOG,
    NOTIFY_STATE_CHANGED,
    NOTIFY_WATCHDOG,
    WATCHDOG_EVENT_DRIVER_RESET,
    WATCHDOG_EVENT_RECOVERED,
    WATCHDOG_EVENT_THERMAL_EMERGENCY,
    WATCHDOG_EVENT_WOKE,
    WatchdogState,
)

from .config import DaemonConfig, load_daemon_config
from .drivers.base import BaseDriver, VramInUseMeasurement
from .state import DaemonState

log = logging.getLogger("tunerd.watchdog")

#: How often the watchdog polls each known GPU's telemetry, in seconds.
DEFAULT_POLL_INTERVAL_S = 1.0

#: With no telemetry subscriber, the minimum spacing between the
#: watchdog's own sensor reads, in seconds (docs body item 1).
NO_SUBSCRIBER_SENSOR_INTERVAL_S = 30.0

#: Measured value: 350 ms after a D3cold wake was enough for the device to
#: be usable again, so a wake re-apply waits this long before it writes.
#: Injectable through `Watchdog(sleep_fn=...)` so a test never really sleeps.
WAKE_SETTLE_S = 0.35

#: Bounded retry budget for a wake re-apply: a few transient failures right
#: after a resume are normal, an unbounded retry loop is not.
WAKE_REAPPLY_MAX_ATTEMPTS = 3

#: Spacing between those retries, in seconds.
WAKE_REAPPLY_RETRY_DELAY_S = 0.1

#: A power cap within this many watts of the last known value counts as
#: unchanged. The cap survives a runtime suspend, so it is only rewritten
#: when it actually came back wrong.
POWER_CAP_COMPARE_TOLERANCE_W = 1.0

#: errno values a wake re-apply treats as transient (and retries). These are
#: the plausible post-resume races; every other error is a real failure and
#: is never retried.
TRANSIENT_REAPPLY_ERRNOS = frozenset({errno.EBUSY, errno.EAGAIN, errno.EIO, errno.ETIMEDOUT})

#: Smallest spacing between two coverage confirms of the same GPU, in
#: seconds. The confirm reads `mem_info_vram_used`, which re-arms the card's
#: 5 s autosuspend timer, so it is rate-limited; a minute is short enough
#: that a hold blocked on missing coverage terminates promptly and long
#: enough that the read cannot be what keeps the card awake.
GUARD_CONFIRM_INTERVAL_S = 60.0

NotifyFn = Callable[[str, dict], Awaitable[None]]


@dataclasses.dataclass
class _GuardState:
    """Everything the eviction guard remembers about one GPU.

    One object per GPU rather than a row of parallel dicts: every field here
    is keyed by the same GPU and mutated in the same place, so keeping them
    together is what makes it possible to see the guard's whole memory of a
    card at once.
    """

    #: Whether the guard is currently holding this card awake.
    held: bool = False
    #: Whether the guard has ever evaluated this GPU. Observational only, so
    #: `guard_status()` can tell "never ran" from "ran and saw nothing".
    evaluated: bool = False
    #: The last VRAM-in-use and total-GTT values seen while awake. A
    #: suspended card is never measured, so these are what an existing hold
    #: is kept on.
    last_vram: int | None = None
    last_gtt: int | None = None
    #: Whether the last measurement covered the whole device, and its own
    #: words. None until the guard has measured this GPU once.
    last_complete: bool | None = None
    last_reason: str | None = None
    #: Monotonic time at which the cached measurement was recorded.
    last_observed_at: float | None = None
    #: Guard action/readiness explanation, separate from the measurement
    #: provenance that `vram_reason` exposes to clients.
    last_outcome_reason: str | None = None
    coverage_ready: bool = False
    #: De-duplication keys for the two rate-limited reports. Each is a stable
    #: tuple of gap KINDS, never a rendered string: a report whose text
    #: carries a live byte count changes on nearly every poll, and keying on
    #: it would emit one warning per poll forever.
    unknown_key: tuple | None = None
    incomplete_key: tuple | None = None
    #: When the coverage confirm last SUCCEEDED for this GPU, or None if it
    #: never has. A failed confirm does not stamp this, because a failed
    #: attempt is not a confirmation of any value and must never be published
    #: as one. The rate limit is NOT this field: see
    #: `last_confirm_attempt_ts`.
    last_confirm_ts: float | None = None
    #: When the coverage confirm was last ATTEMPTED for this GPU, whether it
    #: answered or not, or None if it never has. This is what bounds the read
    #: rate: `mem_info_vram_used` is PM-referencing, so the interval has to
    #: hold for an attempt that fails or raises as well as for one that
    #: answers. Stamping only the successes would let a driver whose attribute
    #: exists but errors be read on every poll, which at
    #: `DEFAULT_POLL_INTERVAL_S` is the 1 Hz re-arming read the guard exists
    #: to prevent (docs/SAFETY.md S2/S7).
    last_confirm_attempt_ts: float | None = None


@dataclasses.dataclass
class _FanEngageState:
    """Everything the fan engage controller remembers about one GPU.

    `applied_revision` is the `DaemonState.applied_revision` the controller
    last processed; `committed` is whether the controller believes the OD fan
    table currently holds the configured curve; `verified` is whether that
    belief rests on something this run actually did (a write it made, or an
    apply it watched) rather than on the state loaded from disk; `last_action`
    is the action it last carried out ("commit" / "release" / None), so a
    steady state is not re-logged on every poll.
    """

    #: -1 so the first observation of any recorded state is treated as a
    #: fresh apply (at daemon start the crash recovery has re-applied the
    #: curve, and the controller must know that before it can release it).
    applied_revision: int = -1
    committed: bool = False
    verified: bool = False
    last_action: str | None = None
    #: The junction (or edge, when the junction was unreadable) of the last
    #: sample this controller decided on, in °C, or None when it was decided
    #: on a reading that did not exist. It is what `telemetry_quiet()`
    #: answers the telemetry loop with: the reads that produced it are the
    #: ones the daemon is deliberately NOT repeating while the table is
    #: released and this temperature is at or below the release point.
    last_junction_c: float | None = None


def _is_transient_reapply_error(exc: BaseException) -> bool:
    """True when `exc`, or anything in its cause chain, carries one of the
    transient errnos a wake re-apply may retry (`EBUSY`, `EAGAIN`, `EIO`,
    `ETIMEDOUT`). False for every other error.

    Drivers wrap the underlying `OSError` in a `JsonRpcError`, which keeps
    the original as `__cause__`, so the chain is walked rather than only the
    top-level exception.
    """
    current: BaseException | None = exc
    depth = 0
    while current is not None and depth < 5:
        if isinstance(current, OSError) and current.errno in TRANSIENT_REAPPLY_ERRNOS:
            return True
        current = current.__cause__
        depth += 1
    return False

#: `telemetry_source` (constructor arg below) is duck-typed rather than a
#: formal ABC/Protocol: any object exposing `has_subscribers(gpu) -> bool`
#: and `latest_sample(gpu) -> TelemetrySample | None` works (normally
#: `daemon.ipc_server.IpcServer`, or the fake used by
#: tests/test_watchdog.py). This lets the watchdog piggy-back its thermal
#: check on subscriber-driven sensor reads instead of polling sensors
#: itself (docs/SAFETY.md S2/S4).


class Watchdog:
    """Owns thermal-emergency lockout and driver-reset detection for every
    GPU the daemon manages, crash-recovery re-apply on start, and the
    post-wake re-apply that puts the user's tuning back after the card
    returns from runtime suspend (D3cold)."""

    def __init__(
        self,
        driver: BaseDriver,
        state: DaemonState,
        notify: NotifyFn,
        gpu_ids: list[str],
        *,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        time_fn: Callable[[], float] = time.monotonic,
        telemetry_source: Any | None = None,
        guard_config: DaemonConfig | None = None,
        wake_settle_s: float = WAKE_SETTLE_S,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        fan_engage_c: float | None = None,
        fan_hysteresis_c: float | None = None,
    ):
        self._driver = driver
        self._state = state
        self._notify = notify
        self._gpu_ids = list(gpu_ids)
        self._poll_interval_s = poll_interval_s
        self._time = time_fn
        #: How long a wake re-apply waits before its first write
        #: (`WAKE_SETTLE_S` is the measured 350 ms) and the sleep used to
        #: wait, injectable so tests advance a fake clock instead of really
        #: sleeping.
        self._wake_settle_s = wake_settle_s
        self._sleep = sleep_fn
        #: Optional source of subscriber telemetry (normally the
        #: `IpcServer`); when set, lets the watchdog piggy-back its
        #: thermal check on subscriber-driven sensor reads instead of
        #: polling sensors itself (docs/SAFETY.md S2/S4).
        self._telemetry_source = telemetry_source
        #: Last time (per `time_fn`) the watchdog itself read sensors for
        #: a gpu with no telemetry subscriber (docs body item 1).
        self._last_own_sensor_read: dict[str, float] = {}

        #: Validated daemon config supplying the eviction guard's enable flag
        #: and engage margin. When the caller does not supply one (the
        #: daemon path, and most tests), it is loaded from the standard
        #: config file, whose absence simply means the documented defaults.
        self._guard = guard_config if guard_config is not None else load_daemon_config()
        #: The fan engage gate. At/above `_fan_engage_c` the controller
        #: commits the configured curve to the OD table; once the junction
        #: falls to `_fan_engage_c - _fan_hysteresis_c` it releases the table
        #: back to the firmware, which is how this card reaches true 0 RPM
        #: (the table's pwm floor is 30 % and the kernel refuses a 0 point).
        #: The owner's number is 35 C; both are overridable per instance and
        #: come from the daemon config otherwise.
        self._fan_engage_c = (
            self._guard.fan_engage_c if fan_engage_c is None else float(fan_engage_c)
        )
        self._fan_hysteresis_c = (
            self._guard.fan_hysteresis_c if fan_hysteresis_c is None else float(fan_hysteresis_c)
        )
        #: The controller's per-GPU memory of the fan engage gate, keyed like
        #: `_guard_state`. See `_FanEngageState`.
        self._fan_engage: dict[str, _FanEngageState] = {
            gpu: _FanEngageState() for gpu in self._gpu_ids
        }
        #: The eviction guard's entire memory of each GPU: the hold, the last
        #: measurements it saw while the card was awake (reused, never
        #: re-read, while the card is suspended, per docs/SAFETY.md S2), the
        #: coverage of those measurements, and its two report de-duplication
        #: keys. See `_GuardState`.
        self._guard_state: dict[str, _GuardState] = {gpu: _GuardState() for gpu in self._gpu_ids}
        # Readiness is published only after the synchronous startup pass has
        # established a documented outcome for every device.
        self._guard_ready = False
        self._guard_ready_reason = "the eviction guard has not been evaluated yet"
        self._guard_failed: dict[str, bool] = {gpu: False for gpu in self._gpu_ids}
        self._handover_invalid = False

        #: Last value seen of each GPU's monotonic `runtime_suspended_time`
        #: counter (PM-safe, docs/SAFETY.md S2), or None until first looked
        #: at. An increase, seen while the card is active, proves a
        #: suspend/wake cycle happened between two looks even when a poll
        #: never observed the `suspended` state (measured: a 2 s poll misses
        #: 3 of 5 back-to-back cycles).
        self._last_suspended_time: dict[str, float | None] = {gpu: None for gpu in self._gpu_ids}

        self._locked: dict[str, bool] = {gpu: False for gpu in self._gpu_ids}
        self._recover_since: dict[str, float | None] = {gpu: None for gpu in self._gpu_ids}
        self._last_event: str | None = None
        self._armed = False
        self._task: asyncio.Task | None = None

    # -- public status ---------------------------------------------------

    def is_locked(self, gpu: str) -> bool:
        return self._locked.get(gpu, False)

    def status(self) -> WatchdogState:
        return WatchdogState(armed=self._armed, last_event=self._last_event)

    def guard_status(self) -> dict:
        """Read-only snapshot of the VRAM eviction guard's current state.

        Purely observational: it returns the guard's enable flag and margin
        plus, per GPU, whether the guard is currently holding the card
        awake, the last VRAM and GTT values it saw, and whether the guard
        has evaluated that GPU at all. A GPU the guard has never looked at
        reports `evaluated=False` with null measurements, rather than a
        fabricated reading. This method never reads hardware and never
        changes any enforcement state.

        Each GPU also reports whether its last measurement covered the whole
        device (`vram_coverage_complete`) and that measurement's own words
        (`vram_reason`, the variable part only: which clients, which gaps).
        The invariable half, the blind spot the PM-safe source has by
        construction, is `procfs_vram.BLIND_SPOT_NOTE`, a compile-time
        constant a client holds itself rather than one this status ships
        again on every poll. A UI showing the number should show both.
        """
        gpus: dict[str, dict] = {}
        for gpu in self._gpu_ids:
            state = self._guard_state.get(gpu) or _GuardState()
            gpus[gpu] = {
                "holding": state.held,
                "vram_used_bytes": state.last_vram,
                "gtt_total_bytes": state.last_gtt,
                "evaluated": state.evaluated,
                "vram_coverage_complete": state.last_complete,
                "vram_reason": state.last_reason,
                "reason": self._guard_reason(gpu, state),
            }
        return {
            "enabled": bool(self._guard.evict_guard),
            "margin": float(self._guard.evict_guard_margin),
            "ready": self._guard_ready,
            "ready_reason": self._guard_ready_reason,
            "gpus": gpus,
        }

    def runtime_evidence_snapshot(self) -> dict[str, dict]:
        """Return cached per-GPU guard facts without touching the driver."""
        snapshot: dict[str, dict] = {}
        now = self._time()
        for gpu in self._gpu_ids:
            state = self._guard_state.get(gpu) or _GuardState()
            coverage = "complete" if state.last_complete is True else "partial" if state.last_complete is False else "unavailable"
            observed_at = state.last_observed_at if state.last_observed_at is not None else now
            if state.last_vram is None:
                memory = {"value": None, "availability": "unavailable", "source": "watchdog cache", "observed_at": observed_at,
                          "reason": (state.last_reason or "the eviction guard has no cached VRAM measurement")[:512]}
            elif state.last_complete:
                memory = {"value": state.last_vram, "availability": "available", "source": "watchdog cache", "observed_at": observed_at, "reason": None}
            else:
                memory = {"value": state.last_vram, "availability": "partial", "source": "watchdog cache", "observed_at": observed_at,
                          "reason": (state.last_reason or "the cached VRAM measurement is not device-wide")[:512]}
            snapshot[gpu] = {
                "memory": memory, "guard_ready": bool(self._guard_ready and state.coverage_ready),
                "guard_coverage": coverage,
                "held_awake_reason": (self._guard_reason(gpu, state)[:512] if state.held else None),
            }
        return snapshot

    @staticmethod
    def _guard_reason(gpu: str, state: _GuardState) -> str:
        if not state.evaluated:
            return "the eviction guard has not evaluated this GPU yet"
        if state.last_outcome_reason:
            return state.last_outcome_reason
        return "the eviction guard evaluated this GPU"

    # -- lifecycle --------------------------------------------------------

    async def start(self) -> None:
        """Re-apply crash-recovery state, then start the polling loop."""
        for problem in self._guard.problems:
            await self._log("warning", f"config: {problem}")
        if self._guard.evict_guard:
            await self._log(
                "info",
                f"eviction guard enabled (margin {self._guard.evict_guard_margin})",
            )
        else:
            await self._log("info", "eviction guard disabled by configuration")
        await self._adopt_pm_holds()
        await self.initial_guard_evaluation()
        await self._recover_crash_state()
        self._armed = True
        self._task = asyncio.create_task(self._run(), name="tunerd-watchdog")

    async def initial_guard_evaluation(self) -> bool:
        """Synchronously establish the guard outcome used by installer handover."""
        if not self._guard.evict_guard:
            self._guard_ready = True
            self._guard_ready_reason = "the eviction guard is disabled by configuration, so there is no hold to establish"
            await self._announce_guard_readiness()
            return True
        failures: list[str] = []
        if self._handover_invalid:
            failures.append("the runtime-PM handover record is invalid")
        if not self._gpu_ids:
            failures.append("no GPUs were discovered")
        for gpu in self._gpu_ids:
            self._guard_failed[gpu] = False
            try:
                await self._check_evict_guard(gpu)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._guard_failed[gpu] = True
                failures.append(f"{gpu}: the guard check itself raised ({exc})")
        for gpu in self._gpu_ids:
            if (self._guard_failed.get(gpu) or not self._guard_state[gpu].coverage_ready) and not any(item.startswith(f"{gpu}:") for item in failures):
                failures.append(f"{gpu}: {self._guard_reason(gpu, self._guard_state[gpu])}")
        self._guard_ready = not failures
        self._guard_ready_reason = (
            "the initial eviction guard evaluation completed for every GPU"
            if self._guard_ready else "; ".join(failures)
        )
        await self._announce_guard_readiness()
        return self._guard_ready

    async def _announce_guard_readiness(self) -> None:
        if not self._guard_ready:
            await self._announce_one("error", f"eviction guard not ready: {self._guard_ready_reason}")
            return
        if not self._guard.evict_guard:
            await self._announce_one("info", "eviction guard ready: disabled by configuration, no hold is established by this daemon")
            return
        for gpu in self._gpu_ids:
            state = self._guard_state[gpu]
            line = (
                f"eviction guard {'not ready' if self._guard_failed.get(gpu) else 'ready'}: "
                f"gpu={gpu} evaluated={state.evaluated} holding={state.held} "
                f"reason={self._guard_reason(gpu, state)}"
            )
            await self._announce_one("error" if self._guard_failed.get(gpu) else "info", line)

    async def _announce_one(self, level: str, message: str) -> None:
        getattr(log, level, log.info)("%s", message)
        await self._log(level, message)

    async def stop(self) -> None:
        self._armed = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self._release_pm_holds_on_shutdown()

    # -- runtime-PM hold ownership (docs/SAFETY.md S2 / S7) ---------------

    async def _adopt_pm_holds(self) -> None:
        """Take over the runtime-PM holds a previous daemon life left behind.

        A hold is a write of `on` to `power/control` that outlives the process
        that made it, and this daemon's release path only ever fires for a
        hold it is holding: a hold left by a previous life (a crash, a SIGKILL,
        a boot) used to pin the card awake with no owner at all, and a pinned
        card can never reach the firmware's 0 RPM idle. So at startup the
        daemon reads `power/control` (PM-safe, S2) and adopts the hold when its
        own state file proves it wrote it, after which the ordinary guard poll
        releases it as soon as VRAM allows.

        A value it cannot prove is its own - an operator's pin, or another
        daemon's (S8) - is reported and left completely alone: writing `auto`
        there would drop somebody else's hold behind their back. Nothing here
        writes to the device.
        """
        for gpu in list(self._gpu_ids):
            try:
                control = await self._call_driver(self._driver.read_pm_control, gpu)
            except Exception as exc:
                await self._log(
                    "warning",
                    f"runtime PM at startup: reading {gpu}'s power/control failed: {exc}",
                )
                continue
            recorded = self._state.pm_hold_recorded(gpu)
            # The installer is the only producer of this manifest. It names
            # exact legacy-held devices and owes `auto`; no other `on` value
            # is eligible for this path.
            transfer = self._state.handover_restore(gpu)
            if recorded is None and transfer is not None:
                if control != "on":
                    await self._log("error", f"runtime PM handover: {gpu} is no longer held; refusing transfer")
                    continue
                transaction, _restore = transfer
                self._state.claim_handover(gpu, transaction)
                recorded = "auto"
                await self._log("info", f"runtime PM handover: adopted installer-transferred hold for {gpu}")
            decision = safety.evaluate_pm_hold_startup(
                control=control, ours_recorded=recorded is not None
            )
            if decision.action == safety.PM_HOLD_ADOPT:
                try:
                    adopted = await self._call_driver(self._driver.adopt_pm_hold, gpu, recorded)
                except Exception as exc:
                    await self._log(
                        "warning",
                        f"runtime PM at startup: adopting {gpu}'s hold failed: {exc}",
                    )
                    continue
                if adopted is None:
                    self._state.clear_pm_hold(gpu)
                    await self._log(
                        "warning",
                        f"runtime PM at startup: {gpu}'s power/control does not read 'on' "
                        "any more; the recorded hold is dropped and nothing is written",
                    )
                    continue
                if not self._guard.evict_guard:
                    # This daemon is configured never to hold a card awake
                    # (docs/SAFETY.md S7), so the hold it just adopted - which
                    # it now provably owns - is given straight back instead of
                    # being kept for the whole run.
                    try:
                        await self._call_driver(self._driver.set_pm_hold, gpu, False)
                    except Exception as exc:
                        await self._log(
                            "error",
                            f"runtime PM at startup: releasing the adopted hold on {gpu} failed: {exc}",
                        )
                        continue
                    await self._log(
                        "warning",
                        f"runtime PM at startup: gave back the hold a previous tunerd left on "
                        f"{gpu} (power/control=auto); the eviction guard is disabled here, so "
                        "this daemon never holds a card awake",
                    )
                    continue
                self._guard_state.setdefault(gpu, _GuardState()).held = True
                await self._log("warning", f"runtime PM at startup: {decision.reason}")
            elif decision.action == safety.PM_HOLD_LEAVE:
                await self._log("warning", f"runtime PM at startup: {decision.reason}")
            elif recorded is not None:
                self._state.clear_pm_hold(gpu)
                await self._log("info", f"runtime PM at startup: {decision.reason}")

    async def _release_pm_holds_on_shutdown(self) -> None:
        """Give back every runtime-PM hold this daemon is still holding.

        The daemon must not be the thing that keeps a card awake (S2), and a
        hold is exactly that, so it goes back before the process exits. The one
        case that keeps it is a card still inside the eviction band: releasing
        there would let it runtime-suspend with more VRAM in use than GTT can
        absorb, the freeze this guard exists to prevent. That hold stays *with
        its record*, so the next daemon start adopts it and releases it as soon
        as VRAM allows, instead of leaving it pinned by nobody forever.

        The release is the guard's own rule applied once more: a measurement
        that does not cover the whole device may not release a hold (S7), and
        VRAM at or below the release threshold may.
        """
        for gpu in list(self._gpu_ids):
            state = self._guard_state.get(gpu)
            if state is None or not state.held:
                continue
            try:
                measurement = await self._call_driver(self._driver.measure_vram_in_use, gpu)
                gtt = await self._call_driver(self._driver.read_gtt_total_bytes, gpu)
            except Exception as exc:
                await self._log(
                    "warning",
                    f"shutdown: {gpu} is held awake and could not be measured ({exc}); "
                    "leaving the hold for the next daemon start to adopt",
                )
                continue
            decision = safety.evaluate_evict_guard(
                vram_used_bytes=measurement.bytes,
                gtt_total_bytes=gtt,
                currently_held=True,
                margin=self._guard.evict_guard_margin,
            )
            if not measurement.complete or decision.hold:
                reason = (
                    "the measurement does not cover the whole device, and a lower bound "
                    "may not release a hold"
                    if not measurement.complete
                    else decision.reason
                )
                await self._log(
                    "warning",
                    f"shutdown: leaving {gpu} held awake ({reason}); the hold is recorded, "
                    "so the next daemon start adopts and releases it",
                )
                continue
            try:
                await self._call_driver(self._driver.set_pm_hold, gpu, False)
            except Exception as exc:
                await self._log(
                    "error", f"shutdown: failed to release the runtime-PM hold on {gpu}: {exc}"
                )
                continue
            state.held = False
            await self._log("info", f"shutdown: released the runtime-PM hold on {gpu}; {decision.reason}")

    # -- driver call helper (never blocks the event loop) -----------------

    async def _call_driver(self, fn, *args, **kwargs):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: fn(*args, **kwargs))

    async def _safe_notify(self, method: str, params: dict) -> None:
        try:
            await self._notify(method, params)
        except Exception:
            # Notification delivery failures must never take the watchdog down.
            pass

    async def _log(self, level: str, message: str) -> None:
        await self._safe_notify(NOTIFY_DAEMON_LOG, {"level": level, "message": message})

    # -- crash recovery (S4) ----------------------------------------------

    async def _recover_crash_state(self) -> None:
        try:
            current = await self._call_driver(self._driver.list_gpus)
        except Exception as exc:
            await self._log("warning", f"crash recovery: could not list GPUs: {exc}")
            return
        current_ids = {g.id for g in current}
        for gpu in self._gpu_ids:
            last = self._state.last_applied(gpu)
            if last is None or gpu not in current_ids:
                continue
            try:
                await self._call_driver(self._driver.set_power_cap, gpu, last.power_cap_w)
                await self._call_driver(self._driver.set_voltage_offset, gpu, last.voltage_offset_mv)
                if last.clock_offset_mhz is not None:
                    await self._call_driver(self._driver.set_clock_offset, gpu, last.clock_offset_mhz)
                if last.fan.mode == "curve" and last.fan.curve:
                    # Deliberately not committed here. The engage gate owns the
                    # table, and the state file cannot say what the previous
                    # process left it in, so the curve is left to the first
                    # awake poll: it commits the curve at/above the engage
                    # threshold and releases the table to the firmware below it
                    # (see `_check_fan_engage`). Re-committing here would spin
                    # the fan at an idle-desk temperature for the second or so
                    # before that poll, which is exactly the behaviour the gate
                    # exists to remove.
                    await self._log(
                        "info",
                        f"crash recovery: {gpu}'s fan curve is left to the engage gate "
                        f"(committed at/above {self._fan_engage_c:g} C, released to the "
                        "firmware below it, where the fan reaches 0 RPM)",
                    )
                elif last.fan.mode == "manual" and last.fan.pwm_pct is not None:
                    await self._call_driver(self._driver.set_fan_mode, gpu, "manual", last.fan.pwm_pct)
                else:
                    await self._call_driver(self._driver.set_fan_mode, gpu, "auto")
                await self._log("info", f"crash recovery: re-applied last known state for {gpu}")
            except Exception as exc:
                await self._log("warning", f"crash recovery failed for {gpu}: {exc}")

    # -- polling loop -------------------------------------------------------

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._poll_interval_s)
            for gpu in list(self._gpu_ids):
                try:
                    await self._check_gpu(gpu)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # Per S4, the watchdog task itself must never die.
                    await self._log("error", f"watchdog check failed for {gpu}: {exc}")
                try:
                    await self._check_wake(gpu)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # The wake re-apply is best effort: a failure is logged
                    # and the loop continues, never taking the task down.
                    await self._log("error", f"wake check failed for {gpu}: {exc}")
                if not self._guard.evict_guard:
                    continue
                try:
                    await self._check_evict_guard(gpu)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    await self._log("error", f"eviction guard check failed for {gpu}: {exc}")

    async def _check_gpu(self, gpu: str) -> None:
        telemetry = await self._get_telemetry_for_check(gpu)
        if telemetry is None:
            return

        if not telemetry.awake:
            # docs/SAFETY.md S2: no thermal judgement while asleep, no data.
            return

        junction = telemetry.temp_c.junction
        edge = telemetry.temp_c.edge

        if self.is_locked(gpu):
            await self._check_recovery(gpu, junction, edge)
            return

        if safety.is_thermal_emergency(junction, edge):
            await self._trigger_emergency(gpu)
            return

        # Fan engage gate: while the card is cool the OD table stays with the
        # firmware (true 0 RPM); at/above the threshold the configured curve
        # is committed. Runs on the telemetry this check already has, and
        # never on an asleep card (returned above).
        await self._check_fan_engage(gpu, telemetry)

    # -- fan engage / release (firmware-owned 0 RPM) -------------------------

    async def _check_fan_engage(self, gpu: str, telemetry) -> None:
        """Commit or release the configured fan curve around the engage gate.

        Measured 2026-09-14 on the R9700: the OD table's pwm floor is 30 % and
        the kernel refuses a curve containing pwm=0 with EINVAL, so a
        committed table can never stop the fan; true 0 RPM is the firmware's
        own automatic mode. The gate is therefore: at/above
        `_fan_engage_c` (35 C, the owner's number) commit the user's curve;
        once the junction falls to `_fan_engage_c - _fan_hysteresis_c` release
        the table back to the firmware (`set_fan_mode auto` -> `"r"`). While
        released and cool the controller writes nothing: the firmware already
        has the table, and re-writing it every poll would be pure churn.

        What the controller believes the table holds comes from two places:
        its own commit/release actions, and `DaemonState.applied_revision` -
        an apply this process recorded (a user's set_fan_curve, a profile
        apply, the emergency fan-auto) wrote the hardware, so the moment the
        revision moves the controller re-syncs to what that write left behind
        (a curve => committed, anything else => released). The decision itself
        is pure and lives in `shared.safety.evaluate_fan_engage`.
        """
        state = self._fan_engage.setdefault(gpu, _FanEngageState())
        last = self._state.last_applied(gpu)

        revision = self._state.applied_revision(gpu)
        if revision != state.applied_revision:
            # An apply happened that the controller did not make. On this
            # card a curve apply commits the table immediately, and any other
            # mode (auto/manual) leaves the firmware in control. A state that
            # was merely *loaded* at daemon start (the revision has never
            # moved this run) says nothing about the table: the previous
            # process may have left it committed, released, or reset by a
            # driver reload, so that belief stays unverified until this run
            # asserts it once, below.
            fresh_apply = state.applied_revision >= 0
            state.applied_revision = revision
            state.committed = bool(
                last is not None and last.fan.mode == "curve" and last.fan.curve
            )
            state.verified = fresh_apply
            state.last_action = None

        curve = (
            [list(point) for point in last.fan.curve]
            if last is not None and last.fan.mode == "curve" and last.fan.curve
            else None
        )
        junction = telemetry.temp_c.junction
        if junction is None:
            junction = telemetry.temp_c.edge
        state.last_junction_c = junction

        decision = safety.evaluate_fan_engage(
            junction_c=junction,
            curve_configured=bool(curve),
            currently_engaged=state.committed,
            engage_c=self._fan_engage_c,
            hysteresis_c=self._fan_hysteresis_c,
        )

        action = decision.action
        if not state.verified and curve is not None and action == "hold":
            # First look at a table this run has not touched: assert what the
            # gate wants rather than trusting the state file. Warm commits the
            # curve (an idempotent write if it was already there, which also
            # covers a driver reload having reset it); cool releases to the
            # firmware, which is how the fan reaches 0 RPM and also clears a
            # table a previous run left committed. A missing reading takes the
            # gate's engaged side: with nothing to read, the curve - not a
            # silent table - is the safe choice.
            if decision.engaged:
                action = "commit"
            else:
                action = "release"
            self._fan_engage[gpu].verified = True

        if action == "commit" and curve is not None:
            try:
                await self._call_driver(self._driver.set_fan_curve, gpu, curve)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self._log(
                    "warning", f"fan engage: committing the curve for {gpu} failed: {exc}"
                )
                return
            state.committed = True
            state.verified = True
            if state.last_action != "commit":
                await self._log("info", f"fan curve: {decision.reason}")
                state.last_action = "commit"
            return

        if action == "release":
            try:
                await self._call_driver(self._driver.set_fan_mode, gpu, "auto")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self._log(
                    "warning", f"fan engage: releasing {gpu} to the firmware failed: {exc}"
                )
                return
            state.committed = False
            state.verified = True
            if state.last_action != "release":
                await self._log("info", f"fan engage: {decision.reason}")
                state.last_action = "release"
            return

        # hold: nothing to write. The one transition worth a line is a commit
        # that this poll decided to keep (so a steady engaged state is not
        # silent about it only once).
        if decision.engaged and state.committed and state.last_action is None:
            state.last_action = "commit"

    def fan_control(self, gpu: str) -> str | None:
        """Who is driving this card's fan speed right now, as this run's fan
        controller has it: `FAN_CONTROL_CURVE` when the configured curve is
        committed to the OD fan table, `FAN_CONTROL_FIRMWARE` when the table is
        with the firmware, or `None` when the controller has not asserted a
        side for this GPU this run.

        Cheap and read-only: answered from in-memory gate state, so the
        telemetry loop can attach it to every sample (including the ones it
        holds) without touching hardware. It is deliberately not derived from
        `FanState.mode`: that is the *configured* mode, so a card configured
        for "curve" reports `mode == "curve"` while the firmware owns the fan,
        and a viewer asking "is my curve driving the fan?" needs this answer
        rather than that one.

        `verified` is what makes `None` honest. Before this run has decided
        (or watched an apply), the belief in `committed` comes from the state
        file, and a card whose previous run left the table committed looks
        exactly like one that was released - so the daemon says nothing rather
        than naming a side it has not asserted.
        """
        state = self._fan_engage.get(gpu)
        if state is None or not state.verified:
            return None
        return FAN_CONTROL_CURVE if state.committed else FAN_CONTROL_FIRMWARE

    def telemetry_quiet(self, gpu: str) -> tuple[bool, str | None]:
        """Whether the daemon should stop reading this GPU's sensors, and why.

        `(True, reason)` means: the OD fan table is with the firmware, this
        run knows that, and the last temperature it read is at or below the
        release point. In that state a sensor read is not a measurement, it is
        the thing that keeps the card awake. Measured on the R9700
        (2026-09-15): every hwmon/`pp_*` read takes a runtime-PM reference and
        re-arms the card's autosuspend, whose delay is
        `power/autosuspend_delay_ms = 5000`, so a subscriber reading on the
        nine-second idle floor still left the card in D0 for five seconds of
        every nine and the fan never stopped. That is the own-goal the
        telemetry loop must not commit: while the table is released the
        firmware owns the fan, and a card allowed to sleep stops it entirely
        (docs/SAFETY.md S2, docs/ACCEPTANCE-RADEONTUNE.md step 4b).

        `(False, None)` means "read normally", and is the answer for every
        state this is not exactly:
          - the curve is committed: the user's points are driving the fan and
            the temperature is what the gate decides on;
          - a curve is configured but this run has not yet asserted which side
            of the gate the table is on (the next poll does that);
          - the last decision was made on a reading that did not exist: with
            nothing to read the gate takes the engaged side, and so does this;
          - the card is in the thermal emergency lock: the samples that clear
            the lock are exactly the reads this would defer.

        A card with no configured curve is quiet while it is cool: the daemon
        never commits anything in that state, so there is no gate belief it
        needs before it can stop being the thing that wakes the card.
        """
        state = self._fan_engage.get(gpu)
        if state is None:
            return False, None
        if self._locked.get(gpu, False):
            return False, None
        if state.committed:
            return False, None
        last = self._state.last_applied(gpu)
        curve_configured = bool(
            last is not None and last.fan.mode == "curve" and last.fan.curve
        )
        if curve_configured and not state.verified:
            return False, None
        junction = state.last_junction_c
        if junction is None:
            return False, None
        release_c = self._fan_engage_c - self._fan_hysteresis_c
        if junction > release_c:
            return False, None
        return True, (
            f"the OD fan table is with the firmware and the last reading was "
            f"{junction:g} C, at or below the {release_c:g} C release point"
        )

    async def _get_telemetry_for_check(self, gpu: str):
        """Return the `TelemetrySample` to run the thermal check against,
        or `None` if there is nothing safe to check right now.

        docs/SAFETY.md S2/S4: piggy-backs on subscriber telemetry whenever
        one exists (never reads sensors itself in that case); with no
        subscriber, reads sensors at most every
        `NO_SUBSCRIBER_SENSOR_INTERVAL_S` and only when the PM-safe-only
        `is_awake()` check already reports the card active — it never
        wakes a sleeping card just to look at its temperature.
        """
        source = self._telemetry_source
        if source is not None and source.has_subscribers(gpu):
            try:
                return source.latest_sample(gpu)
            except Exception as exc:
                await self._handle_driver_reset(gpu, exc)
                return None

        # No subscriber: rate-limited, wake-never sensor read.
        now = self._time()
        last = self._last_own_sensor_read.get(gpu)
        if last is not None and (now - last) < NO_SUBSCRIBER_SENSOR_INTERVAL_S:
            return None
        try:
            awake = await self._call_driver(self._driver.is_awake, gpu)
        except Exception as exc:
            await self._handle_driver_reset(gpu, exc)
            return None
        if not awake:
            # Never wake the card just to check it (docs/SAFETY.md S2).
            return None
        self._last_own_sensor_read[gpu] = now
        try:
            return await self._call_driver(self._driver.read_telemetry, gpu)
        except Exception as exc:
            await self._handle_driver_reset(gpu, exc)
            return None

    async def _check_recovery(self, gpu: str, junction: float | None, edge: float | None) -> None:
        ref_temp = junction if junction is not None else edge
        if ref_temp is None or not safety.is_recovered(ref_temp):
            self._recover_since[gpu] = None
            return
        since = self._recover_since.get(gpu)
        now = self._time()
        if since is None:
            self._recover_since[gpu] = now
            return
        if now - since >= safety.THERMAL_RECOVERY_HOLD_S:
            self._locked[gpu] = False
            self._recover_since[gpu] = None
            self._last_event = WATCHDOG_EVENT_RECOVERED
            await self._safe_notify(
                NOTIFY_WATCHDOG,
                {"gpu": gpu, "event": WATCHDOG_EVENT_RECOVERED, "detail": "temperature held below threshold"},
            )

    async def _trigger_emergency(self, gpu: str) -> None:
        already_locked = self._locked.get(gpu, False)
        self._locked[gpu] = True
        self._recover_since[gpu] = None
        # The emergency response hands the fan to the firmware; the engage
        # controller must not believe the curve is still committed.
        fan_state = self._fan_engage.setdefault(gpu, _FanEngageState())
        fan_state.committed = False
        fan_state.last_action = None
        try:
            await self._call_driver(self._driver.set_fan_mode, gpu, "auto")
            await self._call_driver(self._driver.set_voltage_offset, gpu, 0)
            limits = await self._call_driver(self._driver.get_limits, gpu)
            default_cap = limits.power_cap_w.default
            if default_cap is None:
                default_cap = limits.power_cap_w.max
            new_state = await self._call_driver(self._driver.set_power_cap, gpu, default_cap)
            self._state.record_applied(new_state)
            await self._safe_notify(NOTIFY_STATE_CHANGED, new_state.to_dict())
        except Exception as exc:
            await self._log("error", f"thermal emergency response failed for {gpu}: {exc}")

        if not already_locked:
            self._last_event = WATCHDOG_EVENT_THERMAL_EMERGENCY
            await self._safe_notify(
                NOTIFY_WATCHDOG,
                {
                    "gpu": gpu,
                    "event": WATCHDOG_EVENT_THERMAL_EMERGENCY,
                    "detail": "junction/edge temperature reached the emergency threshold",
                },
            )

    # -- wake from runtime suspend (D3cold) ---------------------------------

    async def _check_wake(self, gpu: str) -> None:
        """Detect a wake from runtime suspend and re-apply the last known
        state exactly once.

        docs/SAFETY.md S2: this never reads a sensor and never wakes the
        card. It reads only the PM-safe `runtime_suspended_time` counter
        (monotonic, safe at any rate) plus `is_awake()`. The counter only
        grows for time the device actually spent suspended, so a strictly
        larger reading, taken while the card is active, proves it suspended
        and resumed in between even when a poll never observed the
        `suspended` state itself. Sampling `runtime_status` alone cannot
        prove that: on the measured hardware a 2 s poll hides 3 of 5
        back-to-back sleep cycles.

        A card that is still (or again) asleep is not a wake to act on: the
        counter keeps growing while it stays down, and the sleep cycle that
        matters is the one that ends with the device active again.
        """
        try:
            suspended_s = await self._call_driver(self._driver.read_runtime_suspended_time_s, gpu)
        except Exception as exc:
            await self._handle_driver_reset(gpu, exc)
            return
        if suspended_s is None:
            # The driver cannot report the counter at all; nothing to compare.
            return
        previous = self._last_suspended_time.get(gpu)
        self._last_suspended_time[gpu] = suspended_s
        if previous is None or suspended_s <= previous:
            return
        try:
            awake = await self._call_driver(self._driver.is_awake, gpu)
        except Exception as exc:
            self._guard_failed[gpu] = True
            state.last_outcome_reason = f"the PM-safe awake check failed ({exc})"
            await self._handle_driver_reset(gpu, exc)
            return
        if not awake:
            return
        await self._reapply_after_wake(gpu)

    async def _refresh_limits_after_wake(self, gpu: str) -> list[str]:
        """Fill in the limits `gpu` could not report while it was asleep.

        Called from `_reapply_after_wake` only, i.e. from the existing wake
        detector and only after the settle has elapsed and the card has been
        re-verified active (docs/SAFETY.md S2/S4). A card discovered in
        D3cold has no power cap range and no OD range yet, and this is the
        documented moment to read them: the card is already up, so the read
        provokes no wake, and the card is never measured just to find out.
        It is deliberately not a timer and not a periodic poll.

        Returns the names of the fields that were unknown before and are
        known now. A failure is logged and swallowed: the limits stay
        unknown with their reasons, the caller carries on, and the watchdog
        task is never taken down by a read failure.
        """
        try:
            filled = await self._call_driver(self._driver.refresh_limits, gpu)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._log(
                "error",
                f"wake: filling in the limits that were unknown while {gpu} was asleep "
                f"failed: {exc}; they stay unknown and are still reported with their reason",
            )
            return []
        filled_names = list(filled) if filled else []
        if filled_names:
            await self._log(
                "info",
                f"wake: the limits of {gpu} that were unknown while it was asleep are now "
                f"known: {', '.join(filled_names)}",
            )
        return filled_names

    async def _reapply_after_wake(self, gpu: str) -> None:
        """Re-apply the last known state for `gpu` after a D3cold wake, and
        fill in any limits that were unknown while the card was asleep.

        Measured order: settle first (350 ms), re-verify the card is
        active, fill in the previously unknown limits (the card is provably
        up by now, so no read here provokes a wake), then re-apply the
        voltage offset (the one setting D3cold resets) and only then check
        the power cap (which survives suspend, so it is rewritten only when
        it actually came back wrong). Exactly one attempt per wake; a
        failure is logged and reported, never raised.
        """
        await self._sleep(self._wake_settle_s)

        try:
            awake = await self._call_driver(self._driver.is_awake, gpu)
        except Exception as exc:
            await self._log("warning", f"wake re-apply: could not confirm {gpu} is active: {exc}")
            await self._emit_wake(
                gpu,
                reapplied=False,
                detail=f"the card woke but its state could not be re-applied: {exc}",
            )
            return
        if not awake:
            await self._log(
                "warning",
                f"wake re-apply: {gpu} went back to sleep before its state could be re-applied",
            )
            await self._emit_wake(
                gpu,
                reapplied=False,
                detail="the card woke but went back to sleep before its state could be re-applied",
            )
            return

        # The card is provably active and settled: fill in the limits that
        # were unknown when it was discovered asleep. This runs even when
        # no state is recorded for the GPU, because a card that was only
        # ever discovered in D3cold still needs its real ranges before any
        # mutation can be validated against them.
        filled = await self._refresh_limits_after_wake(gpu)

        last = self._state.last_applied(gpu)
        if last is None:
            await self._log(
                "info",
                f"wake: {gpu} woke from runtime suspend, but no last known state is "
                "recorded for it, so there is nothing to re-apply",
            )
            await self._emit_wake(
                gpu,
                reapplied=False,
                detail="the card woke but no last known state is recorded, so nothing was re-applied",
            )
            return

        reapplied = await self._reapply_voltage_offset(gpu, last.voltage_offset_mv)
        if reapplied:
            await self._reapply_power_cap_if_needed(gpu, last.power_cap_w)
            await self._log("info", f"wake re-apply: re-applied the last known state for {gpu}")
            detail = "the card woke from runtime suspend and its voltage offset was re-applied"
            if filled:
                detail += f"; limits filled in: {', '.join(filled)}"
            await self._emit_wake(gpu, reapplied=True, detail=detail)
        else:
            await self._emit_wake(
                gpu,
                reapplied=False,
                detail="the card woke from runtime suspend but re-applying its voltage offset FAILED",
            )

    async def _reapply_voltage_offset(self, gpu: str, mv: int | None) -> bool:
        """Re-apply `mv` as the voltage offset for `gpu`.

        Validates the target against the live OD range first, then writes,
        commits and reads back (the driver's own `set_voltage_offset`), and
        retries a bounded number of times on the transient errors `EBUSY`,
        `EAGAIN`, `EIO` and `ETIMEDOUT`. Any other error is not retried.
        Returns True on success (including when there is nothing to apply)
        and False on any failure.
        """
        if mv is None:
            return True
        try:
            limits = await self._call_driver(self._driver.get_limits, gpu)
            safety.validate_voltage_offset_mv(
                mv, limits.voltage_offset_mv.min, limits.voltage_offset_mv.max
            )
        except Exception as exc:
            await self._log(
                "warning",
                f"wake re-apply: {gpu} voltage offset {mv} mV did not validate against "
                f"the live OD range: {exc}",
            )
            return False

        attempts = 0
        while True:
            attempts += 1
            try:
                await self._call_driver(self._driver.set_voltage_offset, gpu, mv)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if attempts >= WAKE_REAPPLY_MAX_ATTEMPTS or not _is_transient_reapply_error(exc):
                    await self._log(
                        "warning",
                        f"wake re-apply: {gpu} voltage offset {mv} mV failed after "
                        f"{attempts} attempt(s): {exc}",
                    )
                    return False
                await self._sleep(WAKE_REAPPLY_RETRY_DELAY_S)
                continue
            try:
                self._state.record_reapply(
                    "voltage_offset_mv", mv, time.time(), "wake from D3cold", gpu=gpu
                )
            except Exception:
                pass
            return True

    async def _reapply_power_cap_if_needed(self, gpu: str, cap_w: float | None) -> bool | None:
        """Verify the power cap after a wake, rewriting it only if it came
        back wrong.

        The cap survives a runtime suspend, so a correct value must be left
        alone; it is read and compared first. Returns True when the cap is
        correct, False when it could not be checked or rewritten, and None
        when there was no cap to check.
        """
        if cap_w is None:
            return None
        try:
            current = await self._call_driver(self._driver.get_state, gpu)
        except Exception as exc:
            await self._log("warning", f"wake re-apply: could not read the power cap of {gpu}: {exc}")
            return False
        measured = current.power_cap_w
        # The cap survives suspend, so a value that already matches is left
        # alone. An unknown reading (None) is not a confirmed match, so the
        # cap is written to the last known value rather than left to chance.
        if measured is not None and abs(measured - cap_w) <= POWER_CAP_COMPARE_TOLERANCE_W:
            return True
        try:
            await self._call_driver(self._driver.set_power_cap, gpu, cap_w)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._log("warning", f"wake re-apply: rewriting the power cap of {gpu} failed: {exc}")
            return False
        try:
            self._state.record_reapply("power_cap_w", cap_w, time.time(), "wake from D3cold", gpu=gpu)
        except Exception:
            pass
        return True

    async def _emit_wake(self, gpu: str, *, reapplied: bool, detail: str) -> None:
        """Report a wake and whether its re-apply succeeded on the existing
        watchdog notification, so a client can surface it without a new
        transport (docs/PROTOCOL.md)."""
        self._last_event = WATCHDOG_EVENT_WOKE
        await self._safe_notify(
            NOTIFY_WATCHDOG,
            {
                "gpu": gpu,
                "event": WATCHDOG_EVENT_WOKE,
                "reapplied": bool(reapplied),
                "detail": detail,
            },
        )

    # -- VRAM eviction guard ------------------------------------------------

    async def _check_evict_guard(self, gpu: str) -> None:
        """Evaluate and enforce the eviction guard for `gpu` (docs/SAFETY.md
        S7 and the project KB note [[dgpu-vram-eviction-hazard]]).

        The guard holds the card awake while VRAM in use is at or above the
        configured margin of total GTT, and drops the hold once usage falls
        back below the release threshold. It is the only policy holder of
        `power/control`: the driver also takes a momentary hold there to resume
        a sleeping card for a `wake=true` mutation (docs/SAFETY.md S2), and the
        two are reference-counted so neither release can drop the other's. The
        guard never touches fan, voltage or power cap, so it cannot override,
        block or suppress the thermal emergency response
        above (which, if anything, wants the card awake so the fan can be
        driven).

        PM safety (docs/SAFETY.md S2/S7): the measurement comes from a
        PM-safe source (on Linux, procfs DRM fdinfo; the driver method is
        `measure_vram_in_use`), because the amdgpu `mem_info_vram_used`
        attribute takes a runtime-PM reference and pins the card awake when a
        poll loop reads it. Total GTT is a static, cached value. While the
        card is runtime-suspended nothing is measured at all: an existing
        hold is kept using the last measurements seen while awake, and no new
        hold is engaged.

        THE BLIND SPOT this guard knowingly has, and what answers it. The
        PM-safe source measures a smaller quantity than the
        `mem_info_vram_used` the thresholds were calibrated against, and the
        difference is two separate gaps (`procfs_vram`'s module docstring
        gives each its measured bound). The one that matters is the per-client
        KFD gap: a client allocating through ROCm/KFD publishes no `drm-`
        fields at all, so it is invisible, and a resident 17.7 GiB model can
        read as zero. It is unbounded, so no threshold can absorb it. The
        other, a device-wide baseline of order tens of MB, is noise against a
        14.9 GB engage threshold and changes no decision.

        The error is therefore always UNDER-measurement, the direction that
        reintroduces the freeze, and a bare inequality on an under-measured
        value is wrong in BOTH directions: it releases a hold it should keep,
        and it fails to engage one it should take. So a measurement that is
        `complete=False` for this device is not a number the guard acts on at
        all, with one exception:

        1. A measurement that does not cover the device but ALREADY meets the
           engage threshold engages the hold. If it is a lower bound, the
           truth is at least that large, so holding cannot be wrong; if it is
           the larger of two disagreeing sources it is above the truth, and
           over-holding costs a sleep cycle where releasing on a number too
           small is the freeze.
        2. Any other incomplete measurement, in either direction, is a
           cannot-evaluate: the existing hold is kept, no new hold is
           engaged, and the guard says so (`_report_guard_incomplete`). An
           831 KB scan against a 14.9 GB threshold is never quietly reported
           as an idle card. The one case that is not a cannot-evaluate is a
           measurement that carries `device_wide_bytes` (the confirm answered
           with a figure SMALLER than the published per-client sum, so the sum
           is an upper bound on the device-wide figure) and whose published
           value does not itself meet the engage threshold: the release is
           decided on that device-wide figure, because holding there holds the
           card awake on a figure the guard has just measured to be idle,
           without limit, which is the fan-never-stops bug entered from the
           other side. Where the published value still meets the engage
           threshold the one-sided rule in item 1 is what applies, and holding
           there costs a sleep cycle; releasing under it would only be undone
           by the next poll's own engage.
        3. An incomplete measurement OBLIGES the guard to obtain a complete
           one, which is what `_confirm_coverage` does: it reads the
           device-wide `mem_info_vram_used` when, and only when, the PM-safe
           scan came back incomplete for this device, at most one attempt per
           `GUARD_CONFIRM_INTERVAL_S`. That is the terminating path out of
           every hold: without it a hold taken over an unattributable client
           would last exactly as long as an unrelated process chose to keep
           its fd open, which is the fan-never-stops bug. The confirm costs
           no sleep in the state that matters, because while a hold is in
           force `power/control` is already `on` and there is no autosuspend
           timer to re-arm; and on a card with no unattributable client the
           scan is complete, so the confirm never runs and full D3cold is
           preserved.

        An unavailable PM-safe measurement (`bytes is None`) is an incomplete
        one and takes the same route, confirm included. When the confirm
        supplies a value, the measurement that results says plainly, in its
        reason, that it came from `mem_info_vram_used`; a number from a
        PM-referencing read is never published as if the PM-safe source had
        produced it. When no confirm is available, the unknown stays an
        unknown: an existing hold is kept, no new hold is engaged, and it is
        never treated as 0, which would look like a safe, idle card.

        Every gap is scoped to THIS device (`procfs_vram`). An unattributable
        DRM fd belonging to another card, which is what a compositor holding
        an iGPU fd for the life of a session looks like, is discarded rather
        than making this card's measurement incomplete.

        The thresholds themselves are unchanged at 0.90 engage / 0.72
        release. Moving them cannot compensate for a blind spot: the missing
        amount is not a bounded offset but an entire invisible client, so no
        margin short of absurd would cover a 17.7 GiB model that reads as
        zero, while a lower margin would hold the card awake more often for
        no gain. Coverage is the fix (docs/SAFETY.md S7).
        """
        state = self._guard_state.setdefault(gpu, _GuardState())
        held = state.held
        # Observational only: record that the guard actually looked at this
        # GPU, so `guard_status()` can distinguish "never ran" from "ran and
        # saw nothing". This does not affect the enforcement below.
        state.evaluated = True
        try:
            awake = await self._call_driver(self._driver.is_awake, gpu)
        except Exception as exc:
            await self._handle_driver_reset(gpu, exc)
            return

        vram = state.last_vram
        gtt = state.last_gtt

        if not awake:
            if not held:
                # Nothing to enforce: a suspended card cannot be measured
                # and there is no hold to protect.
                state.last_outcome_reason = "the card is runtime-suspended and no hold is engaged"
                return
            decision = safety.evaluate_evict_guard(
                vram_used_bytes=vram,
                gtt_total_bytes=gtt,
                currently_held=True,
                margin=self._guard.evict_guard_margin,
            )
            await self._log(
                "info",
                f"eviction guard: {gpu} is runtime-suspended; keeping the hold on the "
                f"last known measurements ({decision.reason})",
            )
            state.last_outcome_reason = f"the card is runtime-suspended; the hold is kept ({decision.reason})"
            return

        try:
            measurement = await self._call_driver(self._driver.measure_vram_in_use, gpu)
            gtt_now = await self._call_driver(self._driver.read_gtt_total_bytes, gpu)
        except Exception as exc:
            self._guard_failed[gpu] = True
            state.last_outcome_reason = f"the PM-safe VRAM measurement failed ({exc})"
            await self._handle_driver_reset(gpu, exc)
            return
        measurement = await self._confirm_coverage(gpu, measurement, state)
        state.last_complete = bool(measurement.complete)
        state.last_reason = measurement.reason
        state.last_observed_at = self._time()
        state.coverage_ready = bool(measurement.complete or measurement.device_wide_bytes is not None)
        if gtt_now is not None:
            gtt = gtt_now
            state.last_gtt = gtt_now
        # A pass is eligible for readiness only with both threshold inputs.
        state.coverage_ready = bool(state.coverage_ready and gtt is not None and gtt > 0)

        if measurement.bytes is None:
            # Neither the PM-safe source nor the confirm could produce a
            # value. Report the unknown with its reason, keep any existing
            # hold, and never engage a new one.
            decision = safety.evaluate_evict_guard(
                vram_used_bytes=None,
                gtt_total_bytes=gtt,
                currently_held=held,
                margin=self._guard.evict_guard_margin,
            )
            await self._report_guard_unknown(
                gpu, measurement.reason, decision.reason, ("measurement",) + measurement.gaps
            )
            state.last_outcome_reason = f"VRAM in use is unknown ({measurement.reason}); {decision.reason}"
            return

        vram = measurement.bytes
        state.last_vram = vram
        state.unknown_key = None
        if measurement.complete:
            state.incomplete_key = None

        decision = safety.evaluate_evict_guard(
            vram_used_bytes=vram,
            gtt_total_bytes=gtt,
            currently_held=held,
            margin=self._guard.evict_guard_margin,
        )

        if decision.threshold_bytes is None:
            # A measured VRAM value with no usable total GTT is still a
            # cannot-evaluate: same rules, same honest report.
            await self._report_guard_unknown(
                gpu,
                "total GTT is not known yet; the driver reports it once, while the card is awake",
                decision.reason,
                ("gtt",),
            )
            state.last_outcome_reason = f"total GTT is not known yet; {decision.reason}"
            return

        release_source = ""
        if not measurement.complete and not decision.engaged:
            # A measurement that does not cover the device is usable for
            # exactly one thing on its own, engaging (handled below, because
            # the truth is either at least this large or the published figure
            # is the larger of two disagreeing sources and so is above the
            # truth as well). It may not release a hold on that value: on a
            # lower bound the card would suspend on a number known to be too
            # small, and it may not be read as an idle card either, because
            # the client it cannot see is precisely the 17.7 GiB kind.
            #
            # The one exception is a measurement carrying `device_wide_bytes`,
            # which `_confirm_coverage` sets only when the confirm answered
            # with a figure SMALLER than the published one. There the
            # published value is an upper bound on the device-wide figure
            # (that is the branch that set the field), so the device-wide
            # figure is known, and the release is decided on IT and not on
            # the per-client sum: a release on a figure the device-wide read
            # has measured to be at or below the release threshold is sound,
            # while keeping the hold there holds the card awake on a figure
            # the guard has just measured to be idle, without limit, which is
            # the fan-never-stops bug entered from the other side.
            #
            # The device-wide figure does not override an engage claim the
            # published value itself makes. Where the published value still
            # meets the engage threshold the one-sided engage rule is what
            # applies (item 1 above): a release there is undone by the very
            # next poll, which sees the same sum, finds no hold and engages
            # again, so the guard would drop and re-take the hold around every
            # confirm, writing power/control both ways on every confirm
            # interval for as long as the over-counting lasts. Below that
            # threshold there is no engage claim to defend, and that is the
            # whole of the state the guard was holding on a figure its own
            # device-wide read contradicted.
            device_wide = measurement.device_wide_bytes
            release_decision = None
            if device_wide is not None and held and vram < decision.threshold_bytes:
                release_decision = safety.evaluate_evict_guard(
                    vram_used_bytes=device_wide,
                    gtt_total_bytes=gtt,
                    currently_held=True,
                    margin=self._guard.evict_guard_margin,
                )
            if release_decision is None or not release_decision.released:
                await self._report_guard_incomplete(gpu, measurement, decision.reason, held)
                state.last_outcome_reason = f"measurement is not device-wide; {decision.reason}"
                return
            # Fall out to the release below, decided on the device-wide figure
            # rather than on the larger per-client sum. It is smaller than a
            # figure that did not reach the engage threshold, so this decision
            # cannot engage and the release branch is the one it takes.
            decision = release_decision
            release_source = (
                " (decided on the device-wide figure the coverage confirm read, "
                "not on the larger per-client sum that contradicts it)"
            )

        if decision.engaged:
            try:
                await self._call_driver(self._driver.set_pm_hold, gpu, True)
            except Exception as exc:
                self._guard_failed[gpu] = True
                state.last_outcome_reason = f"the hold could not be engaged ({exc})"
                await self._log("error", f"eviction guard: failed to hold {gpu} awake: {exc}")
                return
            state.held = True
            self._guard_failed[gpu] = False
            state.last_outcome_reason = f"holding the card awake; {decision.reason}"
            coverage = "" if measurement.complete else " (on a measurement that is not device-wide)"
            await self._log(
                "warning",
                f"eviction guard: holding {gpu} awake{coverage}; {decision.reason}",
            )
        elif decision.released:
            try:
                await self._call_driver(self._driver.set_pm_hold, gpu, False)
            except Exception as exc:
                self._guard_failed[gpu] = True
                state.last_outcome_reason = f"the hold could not be released ({exc})"
                await self._log("error", f"eviction guard: failed to release the hold on {gpu}: {exc}")
                return
            state.held = False
            self._guard_failed[gpu] = False
            state.last_outcome_reason = f"released the hold; {decision.reason}{release_source}"
            await self._log(
                "info",
                f"eviction guard: released the hold on {gpu}; {decision.reason}{release_source}",
            )
        else:
            state.last_outcome_reason = decision.reason
            self._guard_failed[gpu] = False
        if self._armed:
            await self._refresh_guard_readiness()

    async def _refresh_guard_readiness(self) -> None:
        """Recompute readiness after a poll without re-announcing startup."""
        if not self._guard.evict_guard:
            return
        failures = [
            f"{gpu}: {self._guard_reason(gpu, self._guard_state[gpu])}"
            for gpu in self._gpu_ids
            if self._guard_failed.get(gpu) or not self._guard_state[gpu].coverage_ready
        ]
        self._guard_ready = not failures and bool(self._gpu_ids)
        self._guard_ready_reason = (
            "the eviction guard has current complete coverage for every GPU"
            if self._guard_ready else "; ".join(failures) or "no GPUs were discovered"
        )

    async def _report_guard_unknown(
        self, gpu: str, source_reason: str, decision_reason: str, key: tuple
    ) -> None:
        """Report an eviction-guard measurement that is honestly unknown.

        Nothing is enforced here: when neither the PM-safe source nor the
        coverage confirm can produce a value, the result is an unknown with a
        reason, not a fabricated 0 (which would look like a safe, idle card).
        Any existing hold is kept untouched, and no new hold is engaged.

        `key` is a stable tuple naming the KIND of unknown (the measurement's
        gap kinds, or the missing total GTT), and the report is logged once
        per distinct key. The rendered report is not usable as the key: it
        embeds counts and byte totals that change on nearly every poll, so
        keying on it would emit one warning per poll for as long as the
        condition lasted.
        """
        state = self._guard_state.setdefault(gpu, _GuardState())
        if state.unknown_key == key:
            return
        state.unknown_key = key
        await self._log(
            "warning",
            f"eviction guard: {gpu} VRAM in use is unknown ({source_reason}); "
            f"{decision_reason}; no new hold",
        )

    async def _report_guard_incomplete(
        self, gpu: str, measurement: VramInUseMeasurement, decision_reason: str, held: bool
    ) -> None:
        """Report a decision a measurement that is not device-wide was not
        allowed to make.

        A measurement whose coverage is incomplete for this device either
        misses clients (so the true figure is at least `bytes`) or, when the
        device-wide confirm answered with a smaller number, is a per-client
        sum that exceeds what is resident. Neither covers the device, so on
        its own such a measurement justifies at most one thing, engaging the
        hold once it is already over the engage threshold. Everything else is
        a cannot-evaluate, and the caller reaches here only when the
        measurement justified nothing: it may not drop a hold by itself (on a
        lower bound the card would be let go to sleep on a number known to be
        too small, which is the eviction hazard itself) and it may not be read
        as an idle card. That includes the disagreement case whose carried
        device-wide figure is still above the release threshold, the case
        whose published value still meets the engage threshold (the one-sided
        engage rule applies there, and a release under it would be undone by
        the next poll), and the case with no hold to drop: in each of them the
        release is decided on the device-wide figure when the rules above
        allow one, and otherwise nothing is written, so the existing hold, if
        any, stays exactly as it was.

        Rate-limited on the measurement's gap KINDS plus the hold, which are
        stable while the situation is, rather than on the rendered text,
        which is not.
        """
        state = self._guard_state.setdefault(gpu, _GuardState())
        key = ("incomplete", held) + measurement.gaps
        if state.incomplete_key == key:
            return
        state.incomplete_key = key
        outcome = (
            "the existing hold is kept" if held else "no new hold is engaged"
        )
        await self._log(
            "warning",
            f"eviction guard: {gpu} VRAM in use is not a device-wide figure "
            f"({measurement.reason}) and the coverage confirm did not turn it into "
            f"one, so it cannot be acted on: "
            f"{outcome}; the value alone would have said: {decision_reason}",
        )

    async def _confirm_coverage(
        self, gpu: str, measurement: VramInUseMeasurement, state: _GuardState
    ) -> VramInUseMeasurement:
        """Obtain the device-wide `mem_info_vram_used` WHEN, AND ONLY WHEN,
        the PM-safe scan came back incomplete for this device, at most one
        attempt per `GUARD_CONFIRM_INTERVAL_S`.

        Conditional, not scheduled, and not configurable. A complete scan
        returns here untouched and no device attribute is read at all, so on
        a card with no unattributable client the guard's poll path stays
        entirely PM-safe and the measured D3cold behaviour is exactly what it
        was. The confirm exists for the one state where the guard is blind
        and being wrong freezes the machine, and that state is detectable:
        `complete=False` is its signal.

        There is no sleep to trade away in the states that need it. While a
        hold is in force `power/control` is already `on`, so there is no
        armed autosuspend timer for this read to re-arm and the confirm costs
        nothing at all. With no DRM client of the device open the scan is
        complete and zero, so the confirm never runs. The one state where the
        read does cost the card a sleep cycle is an unattributable client on
        an awake, unheld card, which is exactly the state worth paying for.

        It never wakes a sleeping card: the caller only reaches here after
        `is_awake()`, and the driver re-checks and returns None on a
        suspended card. The interval bounds ATTEMPTS, not only answers: it is
        stamped before the read, so a confirm that fails, that is unsupported
        or that raises cannot be retried on the next poll. That is what the
        interval is for, since `mem_info_vram_used` is PM-referencing: a
        driver whose attribute exists but errors would otherwise be read at
        `DEFAULT_POLL_INTERVAL_S`, which is the 1 Hz re-arming read this guard
        exists to prevent. Only a SUCCESSFUL confirm stamps
        `last_confirm_ts`: a failed attempt is not a confirmation of any
        value, changes no measurement, and is never published as one.

        A confirmed measurement REPLACES the PM-safe one, including when the
        PM-safe one was unknown, and says in its reason exactly which source
        the published number came from. A value from a PM-referencing read is
        never published as if the PM-safe source had produced it, and the two
        sources disagreeing is reported rather than hidden. Taking it is
        the point: an unknown here is a ROCm/KFD client the fdinfo scan
        cannot see at all, and leaving it unknown is what would let a card
        with a 17.7 GiB model resident enter D3cold.

        When the confirm answers with the same number the PM-safe scan
        produced, or a larger one, the confirmed value is device-wide and the
        published measurement says so (`complete=True`). When the PM-safe
        per-client sum comes back LARGER than the device-wide figure, the
        larger one is still what gets acted on (over-measuring costs a sleep
        cycle, under-measuring freezes the machine), but that number is a sum
        over clients, not a device-wide figure, so the published measurement
        no longer claims to be one: it stays `complete=False` and keeps the
        PM-safe scan's gap kinds. What it carries instead is the confirm's own
        smaller figure, as `device_wide_bytes`: the published value is then an
        upper bound on the device-wide figure, so that figure is the one the
        guard's release rule keys on, and a hold is dropped here rather than
        kept on a sum the device-wide read has just contradicted (unless the
        published sum still meets the engage threshold, where the one-sided
        engage rule keeps the hold; `_check_evict_guard` says why). Keeping the
        honest `complete=False` flag while the release uses the figure the
        flag's own branch proves the published value exceeds is what leaves
        the release rule single: a hold is only ever dropped on a device-wide
        figure. The reason string names both figures and the disagreement.
        """
        if measurement.complete:
            return measurement
        now = self._time()
        last_attempt = state.last_confirm_attempt_ts
        if last_attempt is not None and (now - last_attempt) < GUARD_CONFIRM_INTERVAL_S:
            return measurement
        # Stamp the ATTEMPT, before the read, not the answer: the interval
        # bounds how often this PM-referencing attribute may be touched at
        # all, so it has to hold for an attempt that fails or raises exactly
        # as it does for one that answers. `last_confirm_ts` is stamped below
        # and only on success, so a failed attempt is still not treated as a
        # confirmation of anything.
        state.last_confirm_attempt_ts = now
        try:
            confirmed = await self._call_driver(self._driver.read_vram_in_use_confirm_bytes, gpu)
        except Exception:
            # A failed confirm is not a driver fault worth resetting over:
            # the PM-safe measurement still stands, as a lower bound.
            confirmed = None
        if confirmed is None:
            return measurement
        state.last_confirm_ts = now
        if measurement.bytes is not None and measurement.bytes > confirmed:
            # The two sources disagree, and not in the direction the device-wide
            # figure being a superset would predict: `drm-total-vram` counts a
            # buffer shared between clients once per importing client, so the
            # per-client sum can exceed what is physically resident. Say so and
            # publish the larger, because over-measuring costs the card a sleep
            # cycle while under-measuring is what freezes the machine. What is
            # NOT said is that this number is device-wide, because it is not: it
            # is a sum over clients, so the measurement stays incomplete and
            # keeps the PM-safe scan's gap kinds. What IS said, by carrying
            # `device_wide_bytes`, is that this number is an upper bound on the
            # device-wide figure the confirm just read: the published value is
            # above the device-wide truth, so the guard may release a hold on
            # that truth and may not hold the card awake on the sum. A published
            # number that does not cover the device may engage the hold (the
            # guard's engage rule is one-sided) and may not release it by
            # itself, which is the same rule every other not-device-wide
            # measurement gets.
            value = measurement.bytes
            detail = (
                f"{value} bytes, the larger of two disagreeing sources: the per-client "
                f"fdinfo sum said {measurement.bytes} and device-wide mem_info_vram_used "
                f"said {confirmed} (a buffer shared between clients is counted once per "
                f"client); the larger is used because under-measurement is the direction "
                f"that freezes the machine, and it is an upper bound on the device-wide "
                f"figure, which is the figure the release is decided on"
            )
            return VramInUseMeasurement(
                value,
                f"{detail} because the PM-safe scan was incomplete ({measurement.reason})",
                complete=False,
                gaps=measurement.gaps,
                device_wide_bytes=confirmed,
            )
        return VramInUseMeasurement(
            confirmed,
            f"{confirmed} bytes device-wide, read from mem_info_vram_used because the "
            f"PM-safe scan was incomplete ({measurement.reason})",
            complete=True,
        )

    async def _handle_driver_reset(self, gpu: str, exc: Exception) -> None:
        if isinstance(exc, JsonRpcError) and exc.code == 1001:
            # GpuNotFound during polling means the device vanished mid-run.
            detail = f"GPU {gpu} disappeared: {exc}"
        else:
            detail = f"driver read failed for {gpu}: {exc}"
        self._last_event = WATCHDOG_EVENT_DRIVER_RESET
        await self._safe_notify(
            NOTIFY_WATCHDOG, {"gpu": gpu, "event": WATCHDOG_EVENT_DRIVER_RESET, "detail": detail}
        )

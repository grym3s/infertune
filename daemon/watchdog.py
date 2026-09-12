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
"""

from __future__ import annotations

import asyncio
import errno
import time
from typing import Any, Awaitable, Callable

from shared import safety
from shared.protocol import (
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

NotifyFn = Callable[[str, dict], Awaitable[None]]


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
        #: Whether the guard currently holds each GPU awake, and the last
        #: measurements it saw while the card was awake (reused, never
        #: re-read, while the card is suspended, per docs/SAFETY.md S2).
        self._guard_held: dict[str, bool] = {gpu: False for gpu in self._gpu_ids}
        self._guard_last_vram: dict[str, int | None] = {gpu: None for gpu in self._gpu_ids}
        self._guard_last_gtt: dict[str, int | None] = {gpu: None for gpu in self._gpu_ids}
        #: Whether the guard has actually evaluated each GPU at least once.
        #: Read-only bookkeeping for `guard_status()`: it lets a client tell
        #: "the guard never ran" apart from "the guard ran and saw nothing",
        #: so an unrun guard is reported honestly instead of as a fake value.
        self._guard_evaluated: dict[str, bool] = {gpu: False for gpu in self._gpu_ids}
        #: The last unknown-measurement report logged per GPU, so an
        #: unavailable PM-safe measurement is stated honestly, once, instead
        #: of either being swallowed or repeated on every poll tick.
        self._guard_unknown_reason: dict[str, str | None] = {gpu: None for gpu in self._gpu_ids}
        #: What the last VRAM measurement was built from, and whether it
        #: covered the whole device, per GPU. Reported through
        #: `guard_status()` so a client (and the UI) can see that a number
        #: came from a source with a known blind spot instead of trusting a
        #: bare integer. None until the guard has measured that GPU once.
        self._guard_last_sources: dict[str, tuple[str, ...]] = {gpu: () for gpu in self._gpu_ids}
        self._guard_last_complete: dict[str, bool | None] = {gpu: None for gpu in self._gpu_ids}
        self._guard_last_reason: dict[str, str | None] = {gpu: None for gpu in self._gpu_ids}
        #: The last partial-measurement report logged per GPU, rate-limited
        #: exactly like `_guard_unknown_reason` above.
        self._guard_partial_reason: dict[str, str | None] = {gpu: None for gpu in self._gpu_ids}
        #: When the opt-in coverage confirm last ran per GPU, or None if it
        #: never has. Only used when `EVICT_GUARD_CONFIRM_S` is configured;
        #: with the default 0 the confirm never runs and this stays None.
        self._guard_last_confirm_ts: dict[str, float | None] = {gpu: None for gpu in self._gpu_ids}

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

        Each GPU also reports where its VRAM figure came from
        (`vram_sources`), whether that measurement covered the whole device
        (`vram_coverage_complete`) and the measurement's own words
        (`vram_reason`), which state the residual blind spot: the PM-safe
        fdinfo aggregate is a lower bound and cannot see a ROCm/KFD client at
        all. A UI showing the number should show that with it.
        """
        gpus: dict[str, dict] = {}
        for gpu in self._gpu_ids:
            gpus[gpu] = {
                "holding": bool(self._guard_held.get(gpu, False)),
                "vram_used_bytes": self._guard_last_vram.get(gpu),
                "gtt_total_bytes": self._guard_last_gtt.get(gpu),
                "evaluated": bool(self._guard_evaluated.get(gpu, False)),
                "vram_sources": list(self._guard_last_sources.get(gpu, ())),
                "vram_coverage_complete": self._guard_last_complete.get(gpu),
                "vram_reason": self._guard_last_reason.get(gpu),
            }
        return {
            "enabled": bool(self._guard.evict_guard),
            "margin": float(self._guard.evict_guard_margin),
            "confirm_interval_s": int(self._guard.evict_guard_confirm_s),
            "gpus": gpus,
        }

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
        await self._recover_crash_state()
        self._armed = True
        self._task = asyncio.create_task(self._run(), name="tunerd-watchdog")

    async def stop(self) -> None:
        self._armed = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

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
                    await self._call_driver(self._driver.set_fan_curve, gpu, last.fan.curve)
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
                    "voltage_offset_mv", mv, time.time(), "wake from D3cold"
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
            self._state.record_reapply("power_cap_w", cap_w, time.time(), "wake from D3cold")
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
        back below the release threshold. It is the only thing that writes
        `power/control`; it never touches fan, voltage or power cap, so it
        cannot override, block or suppress the thermal emergency response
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

        An unavailable PM-safe measurement never falls back to a
        PM-referencing read on this timer. It is reported as unknown with its
        reason, an existing hold is kept, and no new hold is engaged. A
        measurement that is not honestly available is never treated as 0,
        which would look like a safe, idle card.

        THE BLIND SPOT this guard knowingly has. The PM-safe source measures
        a different, smaller quantity than the `mem_info_vram_used` the
        thresholds were first calibrated against. It sums per-client
        `drm-total-vram`, so it does not see device-wide allocations (scanout
        and display buffers, kernel allocations, buffers whose owning client
        has no live fd) and it does not see clients that allocate through
        ROCm/KFD, which publish no `drm-` fields at all. That last one is
        verified on the target machine and it covers exactly the AI workloads
        this project is for. Measured side by side on that card while idle:
        the fdinfo aggregate reported 831,488 bytes where
        `mem_info_vram_used` reported 59,912,192 bytes.

        The error is therefore always UNDER-measurement, which is the
        direction that reintroduces the freeze. Three things answer it:

        1. Every measurement is treated as a LOWER BOUND. A hold may be
           engaged on an incomplete measurement (the truth is at least that
           large, so engaging stays on the safe side) but a hold is NEVER
           released on one: releasing on an under-measurement is the unsafe
           direction, so the hold survives until a complete measurement says
           it can go.
        2. The coverage is reported, not hidden: `guard_status()` carries
           the sources, the completeness flag and the measurement's own
           reason, so a client can show that the number is a lower bound.
        3. `EVICT_GUARD_CONFIRM_S` (opt-in, off by default) re-reads the
           device-wide `mem_info_vram_used` at most once per interval, and
           only on an already-awake card, restoring full coverage at the cost
           of waking the card once per interval.

        The thresholds themselves are unchanged at 0.90 engage / 0.72
        release. Moving them cannot compensate for this: the missing amount
        is not a bounded offset but an entire invisible client, so no margin
        short of absurd would cover a 17.7 GiB model that reads as zero,
        while a lower margin would hold the card awake more often for no
        gain. Coverage is the fix, and that is what the confirm is for
        (docs/SAFETY.md S7).
        """
        held = self._guard_held.get(gpu, False)
        # Observational only: record that the guard actually looked at this
        # GPU, so `guard_status()` can distinguish "never ran" from "ran and
        # saw nothing". This does not affect the enforcement below.
        self._guard_evaluated[gpu] = True
        try:
            awake = await self._call_driver(self._driver.is_awake, gpu)
        except Exception as exc:
            await self._handle_driver_reset(gpu, exc)
            return

        vram = self._guard_last_vram.get(gpu)
        gtt = self._guard_last_gtt.get(gpu)

        if not awake:
            if not held:
                # Nothing to enforce: a suspended card cannot be measured
                # and there is no hold to protect.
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
            return

        try:
            measurement = await self._call_driver(self._driver.measure_vram_in_use, gpu)
            gtt_now = await self._call_driver(self._driver.read_gtt_total_bytes, gpu)
        except Exception as exc:
            await self._handle_driver_reset(gpu, exc)
            return
        measurement = await self._confirm_coverage(gpu, measurement)
        self._guard_last_sources[gpu] = tuple(measurement.sources)
        self._guard_last_complete[gpu] = bool(measurement.complete)
        self._guard_last_reason[gpu] = measurement.reason
        if gtt_now is not None:
            gtt = gtt_now
            self._guard_last_gtt[gpu] = gtt_now

        if measurement.bytes is None:
            # The PM-safe source is unavailable. Report the unknown with its
            # reason, keep any existing hold, and never engage a new one.
            decision = safety.evaluate_evict_guard(
                vram_used_bytes=None,
                gtt_total_bytes=gtt,
                currently_held=held,
                margin=self._guard.evict_guard_margin,
            )
            await self._report_guard_unknown(gpu, measurement.reason, decision.reason)
            return

        vram = measurement.bytes
        self._guard_last_vram[gpu] = vram
        self._guard_unknown_reason[gpu] = None
        if measurement.complete:
            self._guard_partial_reason[gpu] = None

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
            )
            return

        if decision.released and not measurement.complete:
            # The measurement is a lower bound, so it cannot justify dropping
            # a hold: the true VRAM in use is at least this, and possibly a
            # whole invisible ROCm/KFD client more. Keep holding and say so.
            await self._report_guard_partial(gpu, measurement.reason, decision.reason)
            return

        if decision.engaged:
            try:
                await self._call_driver(self._driver.set_pm_hold, gpu, True)
            except Exception as exc:
                await self._log("error", f"eviction guard: failed to hold {gpu} awake: {exc}")
                return
            self._guard_held[gpu] = True
            coverage = "" if measurement.complete else " (on a lower-bound measurement)"
            await self._log(
                "warning",
                f"eviction guard: holding {gpu} awake{coverage}; {decision.reason}",
            )
        elif decision.released:
            try:
                await self._call_driver(self._driver.set_pm_hold, gpu, False)
            except Exception as exc:
                await self._log("error", f"eviction guard: failed to release the hold on {gpu}: {exc}")
                return
            self._guard_held[gpu] = False
            await self._log("info", f"eviction guard: released the hold on {gpu}; {decision.reason}")

    async def _report_guard_unknown(self, gpu: str, source_reason: str, decision_reason: str) -> None:
        """Report an eviction-guard measurement that is honestly unknown.

        Nothing is enforced here: the guard never measures a suspended card
        and never falls back to a PM-referencing read on its poll timer, so
        when the PM-safe source is unavailable the result is an unknown with
        a reason, not a fabricated 0 (which would look like a safe, idle
        card). Any existing hold is kept untouched, and no new hold is
        engaged. The report is logged once per distinct reason so a poll
        every second cannot flood the log.
        """
        report = (
            f"eviction guard: {gpu} VRAM in use is unknown ({source_reason}); "
            f"{decision_reason}; no new hold"
        )
        if self._guard_unknown_reason.get(gpu) == report:
            return
        self._guard_unknown_reason[gpu] = report
        await self._log("warning", report)

    async def _report_guard_partial(self, gpu: str, source_reason: str, decision_reason: str) -> None:
        """Report a release that a partial measurement was not allowed to make.

        A measurement whose coverage is incomplete is a lower bound on the
        VRAM actually resident, so it may never be used to drop a hold: the
        card would be allowed to suspend on a number that is known to be too
        small, which is exactly the eviction hazard. The hold stays exactly as
        it was, nothing is written, and the report is logged once per distinct
        reason so a poll every second cannot flood the log.
        """
        report = (
            f"eviction guard: keeping the hold on {gpu}; the measurement that would have "
            f"released it is incomplete, so it is only a lower bound ({source_reason}); "
            f"the value alone would have said: {decision_reason}"
        )
        if self._guard_partial_reason.get(gpu) == report:
            return
        self._guard_partial_reason[gpu] = report
        await self._log("warning", report)

    async def _confirm_coverage(self, gpu: str, measurement: VramInUseMeasurement):
        """Optionally confirm a PM-safe measurement against the device-wide
        `mem_info_vram_used`, at most once per `EVICT_GUARD_CONFIRM_S`.

        OFF BY DEFAULT (`EVICT_GUARD_CONFIRM_S=0`): with no confirm
        configured this returns the measurement untouched and the guard's
        poll path stays entirely PM-safe, which is what lets the card reach
        D3cold. Its real cost when enabled is stated plainly: the confirm
        read takes a runtime-PM reference and re-arms the card's 5 s
        autosuspend timer, so the card is woken (or kept awake) once per
        interval. At the 60 s minimum that still leaves roughly 55 s of every
        60 available to sleep, against 0 with the old once-a-second read.

        It never wakes a sleeping card: the caller only reaches here after
        `is_awake()`, and the driver re-checks and returns None on a
        suspended card. A confirm that fails or is unsupported changes
        nothing, and the measurement stays the lower bound it already was.
        """
        interval = int(self._guard.evict_guard_confirm_s)
        if interval <= 0:
            return measurement
        now = self._time()
        last = self._guard_last_confirm_ts.get(gpu)
        if last is not None and (now - last) < interval:
            return measurement
        self._guard_last_confirm_ts[gpu] = now
        try:
            confirmed = await self._call_driver(self._driver.read_vram_in_use_confirm_bytes, gpu)
        except Exception:
            # A failed confirm is not a driver fault worth resetting over:
            # the PM-safe measurement still stands, as a lower bound.
            confirmed = None
        if confirmed is None:
            return measurement
        # The device-wide figure includes everything the per-client sum
        # misses, so it can only be larger; take the larger of the two rather
        # than assuming, and the result covers the whole device.
        best = confirmed if measurement.bytes is None else max(measurement.bytes, confirmed)
        return VramInUseMeasurement(
            best,
            f"{best} bytes device-wide, confirmed against mem_info_vram_used every "
            f"{interval}s (the PM-safe source said: {measurement.reason})",
            sources=tuple(measurement.sources) + ("sysfs-mem_info_vram_used",),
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

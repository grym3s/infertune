"""Watchdog: thermal emergency (S1), driver reset / device-lost detection
(S4), and crash-recovery re-apply on daemon start (S4).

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
"""

from __future__ import annotations

import asyncio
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
    WatchdogState,
)

from .drivers.base import BaseDriver
from .state import DaemonState

#: How often the watchdog polls each known GPU's telemetry, in seconds.
DEFAULT_POLL_INTERVAL_S = 1.0

#: With no telemetry subscriber, the minimum spacing between the
#: watchdog's own sensor reads, in seconds (docs body item 1).
NO_SUBSCRIBER_SENSOR_INTERVAL_S = 30.0

NotifyFn = Callable[[str, dict], Awaitable[None]]

#: `telemetry_source` (constructor arg below) is duck-typed rather than a
#: formal ABC/Protocol: any object exposing `has_subscribers(gpu) -> bool`
#: and `latest_sample(gpu) -> TelemetrySample | None` works (normally
#: `daemon.ipc_server.IpcServer`, or the fake used by
#: tests/test_watchdog.py). This lets the watchdog piggy-back its thermal
#: check on subscriber-driven sensor reads instead of polling sensors
#: itself (docs/SAFETY.md S2/S4).


class Watchdog:
    """Owns thermal-emergency lockout and driver-reset detection for every
    GPU the daemon manages, plus crash-recovery re-apply on start."""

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
    ):
        self._driver = driver
        self._state = state
        self._notify = notify
        self._gpu_ids = list(gpu_ids)
        self._poll_interval_s = poll_interval_s
        self._time = time_fn
        #: Optional source of subscriber telemetry (normally the
        #: `IpcServer`); when set, lets the watchdog piggy-back its
        #: thermal check on subscriber-driven sensor reads instead of
        #: polling sensors itself (docs/SAFETY.md S2/S4).
        self._telemetry_source = telemetry_source
        #: Last time (per `time_fn`) the watchdog itself read sensors for
        #: a gpu with no telemetry subscriber (docs body item 1).
        self._last_own_sensor_read: dict[str, float] = {}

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

    # -- lifecycle --------------------------------------------------------

    async def start(self) -> None:
        """Re-apply crash-recovery state, then start the polling loop."""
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

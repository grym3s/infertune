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
"""

from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable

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

NotifyFn = Callable[[str, dict], Awaitable[None]]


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
    ):
        self._driver = driver
        self._state = state
        self._notify = notify
        self._gpu_ids = list(gpu_ids)
        self._poll_interval_s = poll_interval_s
        self._time = time_fn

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
        try:
            telemetry = await self._call_driver(self._driver.read_telemetry, gpu)
        except Exception as exc:
            await self._handle_driver_reset(gpu, exc)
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

"""Automated undervolt sweep and efficiency benchmarker.

`BinnerRunner(QObject)` sweeps `set_voltage_offset` from 0 mV down to a
user-supplied floor in `step_mv` decrements. At each step it applies the
offset (with read-back), runs a workload for `seconds` seconds (a
user-supplied shell command, or in `--mock` mode a call to the mock
driver's load schedule via the `mock_load` protocol seam,
docs/PROTOCOL.md), samples telemetry throughout the run, and computes:

  - mean power (W)
  - max junction temperature (C)
  - mean gfx clock (MHz)
  - **real throughput** (tokens/s and prompt tokens/s) when a throughput
    source is configured (`client/workload.py`), plus tokens per joule
  - stability: no watchdog event during the step, no driver error, and
    (for every step after the baseline step 0) no more than a 5% drop in
    mean gfx clock versus the step-0 baseline
  - an efficiency score: `(mean gfx clock MHz * mean busy%) / mean power W`
    when no throughput source is available, and **tokens per joule** when
    one is

The primary score is tokens/joule whenever a throughput source produced a
real measurement, because for an AI workload that is the number worth
optimising; the clock-times-busy proxy is only the fallback.

The sweep stops on the first unstable step (an offset counts as unstable
if any of its repeats is unstable), backs off one step (does not descend
further), and restores the daemon to the last stable offset before
finishing. Every step is emitted via the `progress` signal; the final
result is persisted as JSON under `~/.local/share/radeontune/binner/`
(`%LOCALAPPDATA%\\radeontune\\binner` on Windows) and emitted as a
`Profile(source="binner")` via the `finished` signal.

A sustained soak mode measures several repeats per offset and waits
`cooldown_s` seconds between steps with no workload running (the applied
offset is left in place while it cools), so thermal history is not
confounded with the voltage offset. `randomise_order` then visits the
same offsets in a seeded, reproducible order instead of strictly
descending, with the baseline 0 mV step always measured first.

Runs entirely on its own `QThread` with a private asyncio event loop (same
pattern as `client.ipc_client.IpcBridge._LoopThread`), so the GUI thread
issuing `start()`/`stop()` never blocks (docs/ARCHITECTURE.md "Threading").
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import random
import shlex
import statistics
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QObject, QThread, Signal, Slot

from shared.protocol import (
    GpuState,
    JsonRpcError,
    METHOD_GET_STATE,
    METHOD_GET_TELEMETRY,
    METHOD_MOCK_LOAD,
    METHOD_SET_VOLTAGE_OFFSET,
    NOTIFY_WATCHDOG,
    Profile,
    TelemetrySample,
)

from .campaign import (
    CAMPAIGN_SCHEMA_VERSION,
    CampaignRecord,
    CampaignSample,
    CampaignSpec,
    RestoreOutcome,
    save_campaign,
)
from .ipc_client import AsyncIpcClient
from .workload import NullThroughput, ThroughputReading, ThroughputSource

log = logging.getLogger("client.binner")

#: A step's mean gfx clock must not fall more than this fraction below the
#: step-0 baseline or it is judged unstable (kanban card: "no clock drop
#: >5% vs step 0").
MAX_CLOCK_DROP_FRACTION = 0.05

#: How often to sample telemetry during a workload run, in seconds.
SAMPLE_INTERVAL_S = 0.2

#: Simulated load percent pinned via `mock_load` while a step's workload
#: runs in --mock mode (a sustained heavy load, per docs/SAFETY.md S6).
MOCK_WORKLOAD_LOAD_PCT = 92.0

#: Default sweep parameters.
DEFAULT_FLOOR_MV = -150
DEFAULT_STEP_MV = 25
DEFAULT_SECONDS = 5.0

#: Default soak parameters. `cooldown_s=0.0`, `repeats=1` and
#: `randomise_order=False` reproduce the pre-soak sweep exactly: one short
#: step per offset, descending, with no enforced cool-down.
DEFAULT_COOLDOWN_S = 0.0
DEFAULT_REPEATS = 1

# Finalization must not leave a hardware restore request running forever.
FINALIZATION_TIMEOUT_S = 5.0
FINALIZATION_REAP_TIMEOUT_S = 0.1


def default_results_dir() -> str:
    """Where binner sweep results are persisted (per-platform)."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
        return os.path.join(base, "radeontune", "binner")
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "radeontune", "binner")


@dataclass
class BinnerStepResult:
    """One sweep step's aggregated telemetry and stability verdict."""

    index: int
    voltage_offset_mv: int
    mean_power_w: float | None
    max_junction_c: float | None
    mean_gfx_clock_mhz: float | None
    mean_busy_pct: float | None
    stable: bool
    efficiency: float | None
    watchdog_event: str | None
    driver_error: str | None
    samples: int
    #: Real generation throughput from the configured source, or None when
    #: no source was configured or the measurement could not be taken.
    tokens_per_s: float | None = None
    prompt_tokens_per_s: float | None = None
    #: tokens_per_s / mean_power_w. The score the sweep actually picks on
    #: when it is available.
    tokens_per_joule: float | None = None
    #: Why a throughput measurement is missing, or any detail worth keeping.
    throughput_note: str | None = None
    #: Which repeat at this offset this measurement is (0-based). With the
    #: default `repeats=1` every step is repeat 0.
    repeat_index: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "voltage_offset_mv": self.voltage_offset_mv,
            "mean_power_w": self.mean_power_w,
            "max_junction_c": self.max_junction_c,
            "mean_gfx_clock_mhz": self.mean_gfx_clock_mhz,
            "mean_busy_pct": self.mean_busy_pct,
            "stable": self.stable,
            "efficiency": self.efficiency,
            "watchdog_event": self.watchdog_event,
            "driver_error": self.driver_error,
            "samples": self.samples,
            "tokens_per_s": self.tokens_per_s,
            "prompt_tokens_per_s": self.prompt_tokens_per_s,
            "tokens_per_joule": self.tokens_per_joule,
            "throughput_note": self.throughput_note,
            "repeat_index": self.repeat_index,
        }


class _LoopThread(QThread):
    """A QThread whose run() owns a fresh asyncio event loop for its
    lifetime (mirrors `client.ipc_client.IpcBridge._LoopThread`)."""

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self.loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()

    def run(self) -> None:  # noqa: D102 - QThread override
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.loop = loop
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            loop.close()

    def wait_ready(self, timeout: float = 5.0) -> bool:
        return self._ready.wait(timeout)

    def request_stop(self) -> None:
        loop = self.loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)


class BinnerRunner(QObject):
    """Drives one undervolt sweep against a running tunerd connection.

    Owns its own `AsyncIpcClient` connection (separate from any
    `IpcBridge` the rest of the GUI uses) so the sweep's sequential
    apply/run/sample/decide control flow can `await` freely without
    interfering with the app's live telemetry subscription.
    """

    started = Signal()
    #: One BinnerStepResult.to_dict() per completed step.
    progress = Signal(dict)
    #: Final Profile (or None if the sweep produced no steps, e.g. it
    #: failed to connect) once the sweep is fully done, including restore.
    finished = Signal(object)
    #: Final immutable evidence record. Emitted after the daemon restore path.
    campaign_finished = Signal(object)
    error = Signal(str)
    log = Signal(str)

    def __init__(
        self,
        endpoint: str,
        gpu: str,
        *,
        floor_mv: int = DEFAULT_FLOOR_MV,
        step_mv: int = DEFAULT_STEP_MV,
        seconds: float = DEFAULT_SECONDS,
        workload_cmd: str | None = None,
        throughput: ThroughputSource | None = None,
        results_dir: str | None = None,
        client_name: str = "radeontune-binner",
        cooldown_s: float = DEFAULT_COOLDOWN_S,
        repeats: int = DEFAULT_REPEATS,
        randomise_order: bool = False,
        seed: int | None = None,
        warmup_s: float = 0.0,
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        if step_mv <= 0:
            raise ValueError("step_mv must be a positive number of mV per step")
        if floor_mv > 0:
            raise ValueError("floor_mv must be <= 0")
        if seconds <= 0:
            raise ValueError("seconds must be > 0")
        if repeats < 1:
            raise ValueError("repeats must be >= 1")
        if cooldown_s < 0:
            raise ValueError("cooldown_s must be >= 0")
        if warmup_s < 0:
            raise ValueError("warmup_s must be >= 0")
        self.endpoint = endpoint
        self.gpu = gpu
        self.floor_mv = int(floor_mv)
        self.step_mv = int(step_mv)
        self.seconds = float(seconds)
        self.workload_cmd = workload_cmd
        self.throughput = throughput or NullThroughput()
        self.results_dir = results_dir or default_results_dir()
        self.cooldown_s = float(cooldown_s)
        self.repeats = int(repeats)
        self.randomise_order = bool(randomise_order)
        self.seed = seed
        self.warmup_s = float(warmup_s)
        self._client_name = client_name
        self._stop_requested = False
        self._running = False

        self._thread = _LoopThread(self)
        self._thread.start()
        self._thread.wait_ready()

    @property
    def running(self) -> bool:
        return self._running

    def close(self) -> None:
        """Stop the background loop thread. Safe to call more than once."""
        self._thread.request_stop()
        self._thread.wait(5000)

    # -- slots -------------------------------------------------------------

    @Slot()
    def start(self) -> None:
        """Begin the sweep. Ignored if a sweep is already running."""
        if self._running:
            return
        self._stop_requested = False
        self._running = True
        loop = self._thread.loop
        assert loop is not None
        asyncio.run_coroutine_threadsafe(self._run(), loop)

    @Slot()
    def stop(self) -> None:
        """Request an early stop; the current step finishes, the daemon is
        restored to the last stable offset, and `finished` still fires."""
        self._stop_requested = True

    # -- sweep ---------------------------------------------------------------

    async def _run(self) -> None:
        self.started.emit()
        client = AsyncIpcClient(self.endpoint, client_name=self._client_name)
        results: list[BinnerStepResult] = []
        watchdog_events: list[dict] = []
        started_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        pre_campaign_state: GpuState | None = None
        restore = RestoreOutcome(False, False, None, "daemon connection was not established")
        campaign_errors: list[str] = []
        connected = False
        daemon_info: dict[str, Any] = {}
        phase = "setup"

        def _on_notification(method: str, params: dict) -> None:
            if method == NOTIFY_WATCHDOG and params.get("gpu") == self.gpu:
                watchdog_events.append(dict(params))

        client.on_notification = _on_notification

        last_stable_mv = 0
        baseline_gfx_clock: float | None = None
        profile: Profile | None = None
        try:
            phase = "connect"
            daemon_info = (await client.connect(timeout=10.0)).to_dict()
            connected = True
            raw_pre_state = await client.request(METHOD_GET_STATE, {"gpu": self.gpu})
            pre_campaign_state = GpuState.from_dict(raw_pre_state)
            last_stable_mv = pre_campaign_state.voltage_offset_mv or 0

            if self.warmup_s > 0:
                phase = "warmup"
                self.log.emit("binner: warming workload for %.3gs" % self.warmup_s)
                if await self._warmup(client):
                    self.log.emit("binner: stop requested during warmup")
                    self._stop_requested = True

            plan = self._measurement_plan()
            for index, (mv, repeat_index) in enumerate(plan):
                if self._stop_requested:
                    self.log.emit("binner: stop requested before step %d" % index)
                    break

                if index > 0 and self.cooldown_s > 0:
                    phase = "cooldown"
                    self.log.emit(
                        "binner: cooling down %.3gs before offset %dmV" % (self.cooldown_s, mv)
                    )
                    if await self._cooldown():
                        self.log.emit(
                            "binner: stop requested during cooldown before step %d" % index
                        )
                        break

                watchdog_events.clear()
                driver_error: str | None = None
                applied_mv = mv
                phase = "measurement"

                try:
                    result = await client.request(
                        METHOD_SET_VOLTAGE_OFFSET, {"gpu": self.gpu, "mv": mv, "wake": True}
                    )
                    # The daemon may report no offset (e.g. it is holding the
                    # requested one but cannot read it back while asleep); keep
                    # the requested value rather than storing None in an int
                    # field, which would also lose the step's label.
                    read_back = GpuState.from_dict(result).voltage_offset_mv
                    if read_back is not None:
                        applied_mv = read_back
                except JsonRpcError as exc:
                    driver_error = str(exc)

                samples: list[TelemetrySample] = []
                workload_proc = None
                reading = ThroughputReading(note="step did not run")
                if driver_error is None:
                    if self.workload_cmd:
                        workload_proc = await self._start_workload_process()
                    else:
                        try:
                            await client.request(
                                METHOD_MOCK_LOAD, {"gpu": self.gpu, "pct": MOCK_WORKLOAD_LOAD_PCT}
                            )
                        except JsonRpcError as exc:
                            driver_error = str(exc)

                    # Baseline the throughput counters as the load starts, then
                    # read them before the load is torn down, so the measured
                    # window matches the sampled window as closely as possible.
                    await asyncio.to_thread(self.throughput.begin)
                    deadline = time.monotonic() + self.seconds
                    sample_interval = min(SAMPLE_INTERVAL_S, max(0.01, self.seconds / 4.0))
                    while time.monotonic() < deadline:
                        try:
                            tel = await client.request(METHOD_GET_TELEMETRY, {"gpu": self.gpu})
                            samples.append(TelemetrySample.from_dict(tel))
                        except JsonRpcError as exc:
                            driver_error = driver_error or str(exc)
                        await asyncio.sleep(sample_interval)
                    reading = await asyncio.to_thread(self.throughput.read)

                    if self.workload_cmd:
                        await self._stop_workload_process(workload_proc)
                    else:
                        try:
                            await client.request(METHOD_MOCK_LOAD, {"gpu": self.gpu, "pct": None})
                        except JsonRpcError:
                            pass

                step = self._build_step(
                    index,
                    applied_mv,
                    samples,
                    driver_error,
                    watchdog_events,
                    baseline_gfx_clock,
                    reading,
                    repeat_index,
                )
                if index == 0:
                    baseline_gfx_clock = step.mean_gfx_clock_mhz
                results.append(step)
                self.progress.emit(step.to_dict())

                self._record_step_failure(step, campaign_errors)

                if not step.stable:
                    self.log.emit(f"binner: step {index} at {applied_mv}mV unstable, backing off")
                    break
                last_stable_mv = applied_mv

            if results:
                profile = self._build_profile(results, last_stable_mv)
        except asyncio.CancelledError:
            message = f"cancelled during {phase}"
            campaign_errors.append(message)
            self._stop_requested = True
            self.log.emit(f"binner: {message}")
        except Exception as exc:  # noqa: BLE001 - surface every failure, never crash the loop thread
            log.exception("binner sweep failed")
            campaign_errors.append(str(exc))
            self.error.emit(str(exc))
        finally:
            if connected:
                phase = "restore"
                try:
                    (_final_state, restore), cancelled = await self._bounded_finalization(
                        self._restore_pre_campaign_state(client, pre_campaign_state)
                    )
                    if cancelled:
                        message = "cancelled during restore"
                        campaign_errors.append(message)
                        self._stop_requested = True
                        self.log.emit(f"binner: {message}")
                except asyncio.CancelledError:
                    message = "cancelled during restore"
                    campaign_errors.append(message)
                    self._stop_requested = True
                    restore = RestoreOutcome(
                        True, False,
                        pre_campaign_state.profile if pre_campaign_state is not None else None,
                        message,
                    )
                    self.log.emit(f"binner: {message}")
                except Exception as exc:  # transport failure must not skip finalization
                    restore = RestoreOutcome(
                        True, False,
                        pre_campaign_state.profile if pre_campaign_state is not None else None,
                        str(exc),
                    )
                if not restore.confirmed:
                    message = f"failed to restore pre-campaign state: {restore.reason}"
                    campaign_errors.append(message)
                    self.error.emit(message)
            try:
                phase = "close"
                _unused, cancelled = await self._bounded_finalization(client.close())
                if cancelled:
                    message = "cancelled during close"
                    campaign_errors.append(message)
                    self._stop_requested = True
                    self.log.emit(f"binner: {message}")
            except asyncio.CancelledError:
                message = "cancelled during close"
                campaign_errors.append(message)
                self._stop_requested = True
                self.log.emit(f"binner: {message}")
            except Exception as exc:  # noqa: BLE001 - recording a failure must not strand the runner
                self.error.emit(f"failed to close binner connection: {exc}")
            outcome = self._campaign_outcome(self._stop_requested, campaign_errors)
            campaign = self._campaign_record(
                results, pre_campaign_state, daemon_info, restore, campaign_errors, outcome, started_at,
            )
            try:
                phase = "persistence"
                path, cancelled = await self._bounded_finalization(
                    asyncio.to_thread(self._persist, campaign)
                )
                self.log.emit(f"binner: campaign written to {path}")
                if cancelled:
                    self.error.emit("cancelled during persistence")
            except asyncio.CancelledError:
                self.error.emit("cancelled during persistence")
            except Exception as exc:  # recording a failure must not strand the runner
                self.error.emit(f"failed to persist campaign: {exc}")
            finally:
                self._running = False
                self.campaign_finished.emit(campaign)
                self.finished.emit(profile)

    @staticmethod
    async def _bounded_finalization(awaitable: Any) -> tuple[Any, bool]:
        """Finish cleanup within one deadline, even when our caller is cancelled."""
        task = asyncio.create_task(awaitable)
        deadline = asyncio.get_running_loop().time() + FINALIZATION_TIMEOUT_S
        caller_cancelled = False
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                result = await asyncio.wait_for(asyncio.shield(task), remaining)
            except asyncio.CancelledError:
                if task.done():
                    task.result()
                caller_cancelled = True
                continue
            return result, caller_cancelled

        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), FINALIZATION_REAP_TIMEOUT_S)
        except asyncio.CancelledError:
            caller_cancelled = True
        except asyncio.TimeoutError:
            task.add_done_callback(self._consume_finalization_result)
        except Exception:
            pass
        raise asyncio.TimeoutError("binner finalization timed out")

    @staticmethod
    def _consume_finalization_result(task: asyncio.Task[Any]) -> None:
        """Consume a non-cooperative timed-out cleanup task when it finally ends."""
        try:
            task.result()
        except (asyncio.CancelledError, Exception):
            pass

    @staticmethod
    def _record_step_failure(step: BinnerStepResult, errors: list[str]) -> None:
        """Retain incomplete measurement evidence so it cannot look completed."""
        if step.driver_error:
            errors.append(f"step {step.index}: {step.driver_error}")
        elif step.samples == 0:
            errors.append(f"step {step.index}: no telemetry samples")

    @staticmethod
    def _campaign_outcome(stop_requested: bool, errors: list[str]) -> str:
        """An explicit abort wins; otherwise any campaign error is a failure."""
        return "aborted" if stop_requested else ("failed" if errors else "completed")

    async def _warmup(self, client: AsyncIpcClient) -> bool:
        """Run an unmeasured warmup, stopping promptly without leaving load set."""
        if self.workload_cmd:
            proc = await self._start_workload_process()
        else:
            proc = None
            await client.request(METHOD_MOCK_LOAD, {"gpu": self.gpu, "pct": MOCK_WORKLOAD_LOAD_PCT})
        try:
            deadline = time.monotonic() + self.warmup_s
            while time.monotonic() < deadline:
                if self._stop_requested:
                    return True
                await asyncio.sleep(min(0.1, deadline - time.monotonic()))
            return self._stop_requested
        finally:
            if self.workload_cmd:
                await self._stop_workload_process(proc)
            else:
                try:
                    await client.request(METHOD_MOCK_LOAD, {"gpu": self.gpu, "pct": None})
                except JsonRpcError:
                    pass

    async def _restore_pre_campaign_state(
        self, client: AsyncIpcClient, pre_state: GpuState | None
    ) -> tuple[GpuState | None, RestoreOutcome]:
        """One restore path; success means a fresh daemon state read-back agrees."""
        profile = pre_state.profile if pre_state is not None else None
        if pre_state is None or pre_state.voltage_offset_mv is None:
            return None, RestoreOutcome(False, False, profile, "pre-campaign state was unavailable")
        try:
            await client.request(
                METHOD_SET_VOLTAGE_OFFSET,
                {"gpu": self.gpu, "mv": pre_state.voltage_offset_mv, "wake": True},
            )
            readback = GpuState.from_dict(await client.request(METHOD_GET_STATE, {"gpu": self.gpu}))
        except (ConnectionError, JsonRpcError, ValueError, KeyError) as exc:
            return None, RestoreOutcome(True, False, profile, str(exc))
        confirmed = readback.voltage_offset_mv == pre_state.voltage_offset_mv
        reason = None if confirmed else "daemon read-back did not match pre-campaign voltage offset"
        return readback, RestoreOutcome(True, confirmed, profile, reason)

    def _campaign_record(
        self, results: list[BinnerStepResult], pre_state: GpuState | None, daemon_info: dict[str, Any],
        restore: RestoreOutcome, errors: list[str], outcome: str, started_at: str,
    ) -> CampaignRecord:
        plan = self._measurement_plan()
        samples = tuple(
            CampaignSample(
                index=result.index, voltage_offset_mv=result.voltage_offset_mv,
                repeat_index=result.repeat_index, stable=result.stable,
                complete=result.samples > 0 and result.driver_error is None,
                mean_power_w=result.mean_power_w, max_junction_c=result.max_junction_c,
                mean_gfx_clock_mhz=result.mean_gfx_clock_mhz, mean_busy_pct=result.mean_busy_pct,
                tokens_per_s=result.tokens_per_s, prompt_tokens_per_s=result.prompt_tokens_per_s,
                tokens_per_joule=result.tokens_per_joule,
                error=result.driver_error or result.watchdog_event,
            ) for result in results
        )
        return CampaignRecord(
            schema_version=CAMPAIGN_SCHEMA_VERSION,
            id=datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%f"),
            spec=CampaignSpec("Binner sweep", self.warmup_s, self.seconds, self.cooldown_s,
                              self.repeats, self.randomise_order, 90.0),
            workload={"command": self.workload_cmd, "throughput_source": self.throughput.description},
            hardware={"gpu": self.gpu}, driver=daemon_info,
            profile_inputs=pre_state.to_dict() if pre_state is not None else {},
            randomized_order=[mv for mv, _repeat in plan], seed=self.seed, samples=samples,
            errors=tuple(errors), outcome=outcome, restore=restore, started_at=started_at,
            finished_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            pre_campaign_state=pre_state.to_dict() if pre_state is not None else {},
        )

    def _measurement_plan(self) -> list[tuple[int, int]]:
        """The ordered `(voltage_offset_mv, repeat_index)` pairs to measure.

        Always begins with the baseline 0 mV measurement, because every
        later step is compared against it. The remaining offsets are the
        descending set the sweep would visit plus, when `randomise_order`
        is on and there is more than one repeat per offset, a seeded
        shuffle of that set. The floor clamp is applied before shuffling.
        """
        offsets = [0]
        mv = 0
        while True:
            next_mv = max(self.floor_mv, mv - self.step_mv)
            if next_mv == mv:
                break
            offsets.append(next_mv)
            mv = next_mv
            if mv <= self.floor_mv:
                break

        rest = offsets[1:]
        if self.randomise_order and self.repeats > 1:
            random.Random(self.seed).shuffle(rest)

        plan: list[tuple[int, int]] = []
        for offset in offsets[:1] + rest:
            for repeat_index in range(self.repeats):
                plan.append((offset, repeat_index))
        return plan

    async def _cooldown(self) -> bool:
        """Wait `cooldown_s` with no workload running, leaving the last
        applied offset in place.

        No telemetry is sampled and nothing is scored while it waits. Stop
        requests are honoured without waiting out the whole interval.
        Returns True when a stop was requested.
        """
        deadline = time.monotonic() + self.cooldown_s
        while True:
            if self._stop_requested:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(0.1, remaining))

    def _build_step(
        self,
        index: int,
        applied_mv: int,
        samples: list[TelemetrySample],
        driver_error: str | None,
        watchdog_events: list[dict],
        baseline_gfx_clock: float | None,
        reading: ThroughputReading,
        repeat_index: int = 0,
    ) -> BinnerStepResult:
        powers = [s.power_w for s in samples if s.power_w is not None]
        junctions = [s.temp_c.junction for s in samples if s.temp_c.junction is not None]
        gfx_clocks = [s.clock_mhz.gfx for s in samples if s.clock_mhz.gfx is not None]
        busys = [s.busy_pct for s in samples if s.busy_pct is not None]

        mean_power = statistics.fmean(powers) if powers else None
        max_junction = max(junctions) if junctions else None
        mean_gfx = statistics.fmean(gfx_clocks) if gfx_clocks else None
        mean_busy = statistics.fmean(busys) if busys else None

        clock_ok = True
        if index > 0 and baseline_gfx_clock and mean_gfx is not None:
            clock_ok = mean_gfx >= baseline_gfx_clock * (1.0 - MAX_CLOCK_DROP_FRACTION)

        watchdog_event = watchdog_events[-1]["event"] if watchdog_events else None
        stable = (
            driver_error is None
            and watchdog_event is None
            and clock_ok
            and mean_power is not None
            and bool(samples)
        )

        efficiency = None
        if stable and mean_power and mean_power > 0 and mean_gfx is not None and mean_busy is not None:
            efficiency = (mean_gfx * mean_busy) / mean_power

        # Throughput is recorded whenever it was measured, including on a step
        # that turned out unstable: "it was fast and then it crashed" is
        # information, and suppressing it would hide the interesting case.
        tokens_per_joule = None
        if reading.tokens_per_s is not None and mean_power and mean_power > 0:
            tokens_per_joule = reading.tokens_per_s / mean_power

        return BinnerStepResult(
            index=index,
            voltage_offset_mv=applied_mv,
            mean_power_w=mean_power,
            max_junction_c=max_junction,
            mean_gfx_clock_mhz=mean_gfx,
            mean_busy_pct=mean_busy,
            stable=stable,
            efficiency=efficiency,
            watchdog_event=watchdog_event,
            driver_error=driver_error,
            samples=len(samples),
            tokens_per_s=reading.tokens_per_s,
            prompt_tokens_per_s=reading.prompt_tokens_per_s,
            tokens_per_joule=tokens_per_joule,
            throughput_note=reading.note,
            repeat_index=repeat_index,
        )

    async def _start_workload_process(self) -> subprocess.Popen | None:
        assert self.workload_cmd is not None
        loop = asyncio.get_running_loop()

        def _spawn() -> subprocess.Popen:
            return subprocess.Popen(
                shlex.split(self.workload_cmd), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )

        try:
            return await loop.run_in_executor(None, _spawn)
        except OSError as exc:
            self.error.emit(f"failed to launch workload command: {exc}")
            return None

    async def _stop_workload_process(self, proc: subprocess.Popen | None) -> None:
        if proc is None:
            return
        loop = asyncio.get_running_loop()

        def _stop() -> None:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=5.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

        await loop.run_in_executor(None, _stop)

    @staticmethod
    def _group_by_offset(steps: list[BinnerStepResult]) -> dict[int, list[BinnerStepResult]]:
        """Group steps by offset, preserving the order offsets were first seen."""
        groups: dict[int, list[BinnerStepResult]] = {}
        for step in steps:
            groups.setdefault(step.voltage_offset_mv, []).append(step)
        return groups

    @staticmethod
    def _mean(values: list[float | None]) -> float | None:
        present = [v for v in values if v is not None]
        return statistics.fmean(present) if present else None

    def _build_profile(self, results: list[BinnerStepResult], last_stable_mv: int) -> Profile:
        stable = [r for r in results if r.stable]
        created = datetime.datetime.now(datetime.timezone.utc).isoformat()
        description = f"Binner sweep on {self.gpu}: stable down to {last_stable_mv} mV"

        # Prefer the real measurement. Only fall back to the clock-times-busy
        # proxy when no step produced a throughput number, and say which one
        # was used so a saved profile can be judged on its own terms.
        #
        # When there is more than one repeat at an offset the repeats are
        # averaged first, per offset, so a single lucky measurement cannot
        # win the sweep; with the default single repeat this is unchanged.
        by_tokens = [r for r in stable if r.tokens_per_joule is not None]
        if by_tokens:
            best_group: list[BinnerStepResult] | None = None
            best_tokens_per_joule: float | None = None
            for group in self._group_by_offset(by_tokens).values():
                mean_score = self._mean([g.tokens_per_joule for g in group])
                if mean_score is None:
                    continue
                if best_tokens_per_joule is None or mean_score > best_tokens_per_joule:
                    best_tokens_per_joule = mean_score
                    best_group = group
            if best_group is not None and best_tokens_per_joule is not None:
                power = self._mean([g.mean_power_w for g in best_group]) or 0.0
                tokens = self._mean([g.tokens_per_s for g in best_group]) or 0.0
                description += (
                    f"; best {best_tokens_per_joule:.4f} tok/J at"
                    f" {best_group[0].voltage_offset_mv} mV"
                    f" ({tokens:.1f} tok/s at {power:.1f} W)"
                )
        else:
            scored = [r for r in stable if r.efficiency is not None]
            best_proxy_group: list[BinnerStepResult] | None = None
            best_efficiency: float | None = None
            for group in self._group_by_offset(scored).values():
                mean_score = self._mean([g.efficiency for g in group])
                if mean_score is None:
                    continue
                if best_efficiency is None or mean_score > best_efficiency:
                    best_efficiency = mean_score
                    best_proxy_group = group
            if best_proxy_group is not None and best_efficiency is not None:
                description += (
                    f"; best proxy efficiency {best_efficiency:.3f} at"
                    f" {best_proxy_group[0].voltage_offset_mv} mV (no throughput measured)"
                )
        return Profile(
            name=f"Binner {created}",
            description=description,
            power_cap_w=None,
            voltage_offset_mv=last_stable_mv,
            clock_offset_mhz=None,
            fan=None,
            created=created,
            source="binner",
        )

    def _persist(self, campaign: CampaignRecord) -> str:
        """Persist only the canonical evidence record, atomically."""
        return save_campaign(campaign, self.results_dir)

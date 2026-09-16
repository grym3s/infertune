"""Dynamic mock GPU driver per docs/SAFETY.md S6.

Simulates a small AMD RDNA-class card with a genuinely time-varying thermal
and load model: a repeating idle/medium/heavy workload schedule (with
noise) drives power draw, which drives junction/edge/memory temperature via
a simple heat-in/cooling-out integration stepped on wall-clock delta each
time telemetry is read; clocks follow load and the configured clock offset;
fan RPM follows the effective pwm (manual, curve-evaluated, or firmware
auto-curve); and the card emulates Linux runtime PM by going "suspended"
after sustained idle and waking on load or an explicit `wake=True` request.

No telemetry value here is a constant: every number handed back from
`read_telemetry()`/`get_state()` is derived from the stepped model.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field

from shared.protocol import (
    ClockSample,
    FanState,
    GpuInfo,
    GpuState,
    GpuSupports,
    JsonRpcError,
    Limits,
    Range,
    RuntimePmState,
    TelemetrySample,
    TempLimits,
    TempSample,
    verification_stamp,
)
from shared import safety

from .base import BaseDriver, VramInUseMeasurement

#: Simulated ambient temperature, degrees C (docs/SAFETY.md S6).
AMBIENT_C = 28.0

#: Workload schedule: (phase name, duration_s, (load_min_pct, load_max_pct)).
#: Cycles idle -> medium -> heavy -> repeat, purely a function of wall time
#: so the schedule is reproducible given an injected clock.
LOAD_SCHEDULE = (
    ("idle", 8.0, (2.0, 15.0)),
    ("medium", 8.0, (35.0, 60.0)),
    ("heavy", 8.0, (75.0, 100.0)),
)
_CYCLE_S = sum(phase[1] for phase in LOAD_SCHEDULE)

#: Seconds of sustained idle load before the card is considered
#: runtime-suspended (docs/SAFETY.md S6 "goes suspended after 20 s idle").
IDLE_SUSPEND_S = 20.0
#: Load percent below which the card counts as "idle" for PM purposes.
IDLE_LOAD_THRESHOLD_PCT = 20.0

#: Firmware auto fan curve used when fan mode is "auto".
AUTO_FAN_CURVE = [[30.0, 20.0], [50.0, 30.0], [65.0, 45.0], [80.0, 65.0], [95.0, 100.0]]

#: Thermal model coefficients (docs/SAFETY.md S6), each step:
#:   d_temp = (power_w * HEAT_COEF - COOL_COEF * (pwm/100 + 0.15) * (T - AMBIENT_C)) * dt
#: i.e. a lumped RC thermal model: heat_in scales linearly with power, and
#: cooling scales with fan effectiveness (pwm/100, plus a 0.15 passive-cooling
#: floor so a stalled fan still sheds some heat) times the temp delta above
#: ambient. Solving for equilibrium (d_temp/dt = 0) gives
#:   T_eq = AMBIENT_C + power_w * HEAT_COEF / (COOL_COEF * (pwm/100 + 0.15))
#: These constants (HEAT_COEF=0.006, COOL_COEF=0.035) were picked to hit the
#: contract in docs/SAFETY.md / the W2b card:
#:   - 250 W (rated heavy load) + firmware auto curve: climbs ~1.5 C/s from
#:     idle and settles around 80-85 C (well under the 90 C warning / 95 C
#:     emergency thresholds under normal operation) -- T_eq(250, pwm~66) ~ 81 C
#:   - 250 W + fan pinned to 100 %: settles around 65-70 C -- T_eq(250, 100) ~ 65 C
#:   - ~30 W idle + auto curve: settles around 40-45 C -- T_eq(30, pwm~25) ~ 41 C
#: The previous HEAT_COEF (0.055) implied a heavy-load card racing into the
#: 95 C emergency about 3 s after a heavy phase started, tripping the
#: watchdog lock constantly; tests/test_watchdog.py instead forces an
#: emergency deterministically by writing `model.junction_c` directly, so
#: retuning these constants does not affect that test seam.
HEAT_COEF = 0.006
COOL_COEF = 0.035

#: Base (idle, boost) clocks in MHz and base voltage in mV, before offsets.
GFX_CLOCK_IDLE_MHZ = 300.0
GFX_CLOCK_BOOST_MHZ = 2700.0
MEM_CLOCK_IDLE_MHZ = 200.0
MEM_CLOCK_BOOST_MHZ = 1200.0
BASE_VOLTAGE_MV = 1100.0

#: Fan RPM at 100% pwm.
FAN_MAX_RPM = 3200.0

#: Simulated total GTT (Graphics Translation Table) size in bytes. 16.6 GB
#: (15.5 GiB) matches the hazard hardware this driver models: a BIOS memory
#: setting halved the real card's GTT to about this size, and a larger model
#: resident in VRAM then froze the machine during a D3cold eviction.
#: See shared.safety's eviction guard section and the project KB note
#: [[dgpu-vram-eviction-hazard]].
DEFAULT_GTT_TOTAL_BYTES = 16_600_000_000


def _eval_fan_curve(points: list[list[float]], temp_c: float) -> float:
    """Piecewise-linear interpolation of a fan curve at `temp_c`."""
    pts = sorted((float(t), float(p)) for t, p in points)
    if temp_c <= pts[0][0]:
        return pts[0][1]
    if temp_c >= pts[-1][0]:
        return pts[-1][1]
    for (t0, p0), (t1, p1) in zip(pts, pts[1:]):
        if t0 <= temp_c <= t1:
            if t1 == t0:
                return p1
            frac = (temp_c - t0) / (t1 - t0)
            return p0 + frac * (p1 - p0)
    return pts[-1][1]


@dataclass
class _MockGpuModel:
    info: GpuInfo
    limits: Limits
    rng: random.Random

    power_cap_w: float
    voltage_offset_mv: int = 0
    clock_offset_mhz: int = 0
    fan_mode: str = "auto"
    fan_pwm_pct: int | None = None
    fan_curve: list[list[float]] | None = None
    profile: str | None = None

    junction_c: float = AMBIENT_C
    edge_c: float = AMBIENT_C
    memory_c: float = AMBIENT_C
    power_w: float = 0.0
    busy_pct: float = 0.0
    gfx_clock_mhz: float = GFX_CLOCK_IDLE_MHZ
    mem_clock_mhz: float = MEM_CLOCK_IDLE_MHZ
    fan_pwm_effective_pct: float = 0.0
    fan_rpm: float = 0.0
    vram_used_mb: float = 512.0
    #: Total GTT in bytes this simulated card reports to the eviction guard.
    gtt_total_bytes: int = DEFAULT_GTT_TOTAL_BYTES
    #: When set, overrides the load-derived `vram_used_mb` (test seam only;
    #: the daemon never sets this). Used to reproduce the freeze scenario
    #: (a model larger than GTT resident in VRAM).
    vram_used_override_mb: float | None = None
    #: True while the eviction guard holds this card awake: the simulated
    #: runtime PM refuses to suspend (docs/SAFETY.md S2 / eviction guard).
    pm_hold: bool = False

    awake: bool = True
    last_active_ts: float = 0.0
    last_step_ts: float = 0.0
    #: When set, overrides the scheduled load percent (test seam only; the
    #: daemon never sets this).
    load_override_pct: float | None = None
    #: Monotonic count of simulated time this card has spent suspended, in
    #: seconds, mirroring the Linux `power/runtime_suspended_time` counter
    #: (docs/SAFETY.md S2). It only grows while the card is already asleep,
    #: the same way the kernel accounts suspended time.
    runtime_suspended_time_s: float = 0.0

    def phase_load_pct(self, now: float) -> float:
        if self.load_override_pct is not None:
            return self.load_override_pct
        t = now % _CYCLE_S
        acc = 0.0
        for _name, duration, (lo, hi) in LOAD_SCHEDULE:
            if t < acc + duration:
                # Deterministic-but-varying position within the phase drives
                # the noise so two reads at different times differ.
                frac = (t - acc) / duration
                span = hi - lo
                base = lo + span * (0.5 + 0.5 * (frac - 0.5))
                noise = self.rng.uniform(-span * 0.08, span * 0.08)
                return max(0.0, min(100.0, base + noise))
            acc += duration
        return LOAD_SCHEDULE[-1][2][0]


class MockDriver(BaseDriver):
    """Dynamic in-memory GPU emulator, no real hardware access whatsoever."""

    name = "mock"

    def __init__(self, num_gpus: int = 1, now_fn=time.monotonic, seed: int = 20260905):
        self._now = now_fn
        self._models: dict[str, _MockGpuModel] = {}
        base_seed = seed
        for i in range(max(1, num_gpus)):
            gpu_id = f"0000:{3 + i:02x}:00.0"
            supports = GpuSupports(
                power_cap=True, voltage_offset=True, clock_offset=True, fan_control=True, runtime_pm=True
            )
            info = GpuInfo(
                id=gpu_id,
                name=f"AMD Mock RDNA GPU {i}",
                vendor_id="1002",
                device_id=f"7{i}80",
                subsystem="1002:0000",
                bus=gpu_id,
                driver="mock",
                vram_mb=16384,
                supports=supports,
            )
            limits = Limits(
                gpu=gpu_id,
                power_cap_w=Range(min=100.0, max=300.0, default=250.0),
                voltage_offset_mv=Range(min=safety.VOLTAGE_OFFSET_HARD_MIN_MV, max=safety.VOLTAGE_OFFSET_HARD_MAX_MV),
                clock_offset_mhz=Range(min=-200.0, max=200.0),
                fan_pwm_pct=Range(min=float(safety.FAN_PWM_MIN_PCT), max=float(safety.FAN_PWM_MAX_PCT)),
                temp_c=TempLimits(max_safe=90.0, emergency=95.0),
            )
            now = self._now()
            model = _MockGpuModel(
                info=info,
                limits=limits,
                rng=random.Random(base_seed + i),
                power_cap_w=limits.power_cap_w.default,
                last_active_ts=now,
                last_step_ts=now,
            )
            self._models[gpu_id] = model

    # -- internal helpers ---------------------------------------------

    def _model(self, gpu: str) -> _MockGpuModel:
        model = self._models.get(gpu)
        if model is None:
            raise JsonRpcError(1001, f"no such GPU: {gpu!r}")
        return model

    def _is_stock(self, model: _MockGpuModel) -> bool:
        return (
            model.power_cap_w == model.limits.power_cap_w.default
            and model.voltage_offset_mv == 0
            and model.clock_offset_mhz == 0
            and model.fan_mode == "auto"
        )

    def _effective_pwm(self, model: _MockGpuModel) -> float:
        if model.fan_mode == "manual" and model.fan_pwm_pct is not None:
            pwm = float(model.fan_pwm_pct)
        elif model.fan_mode == "curve" and model.fan_curve:
            pwm = _eval_fan_curve(model.fan_curve, model.junction_c)
        else:
            pwm = _eval_fan_curve(AUTO_FAN_CURVE, model.junction_c)
        if model.junction_c > safety.FAN_FLOOR_JUNCTION_TEMP_C:
            pwm = max(pwm, safety.FAN_FLOOR_PWM_PCT)
        return safety.clamp(pwm, safety.FAN_PWM_MIN_PCT, safety.FAN_PWM_MAX_PCT)

    def _step(self, model: _MockGpuModel) -> None:
        """Advance the physical model to "now" using elapsed wall time."""
        now = self._now()
        dt = now - model.last_step_ts
        if dt < 0:
            dt = 0.0
        model.last_step_ts = now

        load_pct = model.phase_load_pct(now)
        model.busy_pct = load_pct

        # Runtime PM: track activity, flip suspended/awake. An eviction-guard
        # hold pins the card awake exactly as a real `power/control=on` would.
        was_awake = model.awake
        if model.pm_hold:
            model.last_active_ts = now
            model.awake = True
        elif load_pct >= IDLE_LOAD_THRESHOLD_PCT:
            model.last_active_ts = now
            model.awake = True
        elif now - model.last_active_ts >= IDLE_SUSPEND_S:
            model.awake = False
        # Account the elapsed step to the suspended-time counter only for a
        # step that began with the card already asleep, mirroring the kernel
        # (which accumulates suspended time while the device stays down).
        if not was_awake and not model.awake:
            model.runtime_suspended_time_s += dt

        # Power: idle floor plus load-scaled headroom, capped by power_cap.
        idle_power = model.limits.power_cap_w.min * 0.25
        rated_max = model.limits.power_cap_w.max
        target_power = idle_power + (load_pct / 100.0) * (rated_max - idle_power)
        power = min(target_power, model.power_cap_w)
        power *= 1.0 + model.rng.uniform(-0.02, 0.02)
        model.power_w = max(0.0, power)

        # Fan effective pwm, computed from *current* temp before stepping it.
        pwm = self._effective_pwm(model)
        model.fan_pwm_effective_pct = pwm
        model.fan_rpm = max(0.0, FAN_MAX_RPM * (pwm / 100.0) * (1.0 + model.rng.uniform(-0.03, 0.03)))

        # Thermal integration: heat in from power, cooling from fan + ambient delta.
        if dt > 0:
            heat_in = model.power_w * HEAT_COEF
            cooling = COOL_COEF * (pwm / 100.0 + 0.15) * max(0.0, model.junction_c - AMBIENT_C)
            d_temp = (heat_in - cooling) * dt
            model.junction_c = safety.clamp(model.junction_c + d_temp, AMBIENT_C, 120.0)
        model.edge_c = safety.clamp(model.junction_c - 5.0, AMBIENT_C, 115.0)
        model.memory_c = safety.clamp(model.junction_c - 3.0, AMBIENT_C, 118.0)

        # Clocks follow load and the configured offset.
        gfx = GFX_CLOCK_IDLE_MHZ + (load_pct / 100.0) * (GFX_CLOCK_BOOST_MHZ - GFX_CLOCK_IDLE_MHZ)
        model.gfx_clock_mhz = max(0.0, gfx + model.clock_offset_mhz)
        mem = MEM_CLOCK_IDLE_MHZ + (load_pct / 100.0) * (MEM_CLOCK_BOOST_MHZ - MEM_CLOCK_IDLE_MHZ)
        model.mem_clock_mhz = max(0.0, mem)

        # VRAM usage tracks load loosely, unless a test has pinned it (the
        # override bypasses the card-size clamp so a model larger than the
        # card can be simulated, which is the hazard scenario).
        if model.vram_used_override_mb is not None:
            model.vram_used_mb = max(0.0, float(model.vram_used_override_mb))
        else:
            model.vram_used_mb = 512.0 + (load_pct / 100.0) * 4096.0 + model.rng.uniform(-64.0, 64.0)
            model.vram_used_mb = max(0.0, min(float(model.info.vram_mb or 16384), model.vram_used_mb))

    def _check_awake_for_mutation(self, model: _MockGpuModel, wake: bool) -> None:
        if not model.awake and not wake:
            raise JsonRpcError(1005, f"gpu {model.info.id} is runtime-suspended; pass wake=true to apply")
        if not model.awake and wake:
            model.awake = True
            model.last_active_ts = self._now()

    def _state(self, model: _MockGpuModel) -> GpuState:
        fan = FanState(
            mode=model.fan_mode,
            pwm_pct=model.fan_pwm_pct if model.fan_mode == "manual" else None,
            curve=[list(p) for p in model.fan_curve] if model.fan_curve else None,
        )
        return GpuState(
            gpu=model.info.id,
            power_cap_w=model.power_cap_w,
            voltage_offset_mv=model.voltage_offset_mv,
            clock_offset_mhz=model.clock_offset_mhz,
            fan=fan,
            profile=model.profile,
            runtime_pm=RuntimePmState(status="active" if model.awake else "suspended", control="on" if model.pm_hold else "auto"),
            stock=self._is_stock(model),
            ts=self._now(),
            #: The mock reads its own model at this instant, so this is a
            #: genuine read-back moment for the simulated card, exactly as the
            #: real driver stamps a hwmon/pp_od read.
            #:
            #: Wall clock, not the simulator's clock: `self._now()` is a
            #: monotonic timeline (so telemetry ages are stable under a
            #: test-injected clock), and a view computes a read-back's age
            #: against real time, so a monotonic stamp would read as 1970.
            verified_at=verification_stamp(time.time()),
        )

    # -- public test seam (never exercised by the daemon itself) ------

    def set_test_load_override(self, gpu: str, pct: float | None) -> None:
        """Pin (or release, with `pct=None`) the simulated load percent.

        Used only by tests to force a heavy or idle phase deterministically
        instead of waiting on the wall-clock schedule; the daemon never
        calls this.
        """
        self._model(gpu).load_override_pct = pct

    def set_test_vram_used_mb(self, gpu: str, mb: float | None) -> None:
        """Pin (or release, with `mb=None`) the simulated VRAM-in-use value.

        Used only by tests to reproduce the eviction hazard (a resident
        model larger than total GTT); the daemon never calls this.
        """
        self._model(gpu).vram_used_override_mb = mb

    # -- BaseDriver -----------------------------------------------------

    def list_gpus(self) -> list[GpuInfo]:
        return [m.info for m in self._models.values()]

    def measure_vram_in_use(self, gpu: str) -> VramInUseMeasurement:
        """VRAM in use in bytes, from the same stepped model telemetry uses.

        The mock has no sysfs or procfs, so this stands in for the Linux
        PM-safe procfs measurement (docs/SAFETY.md S7). It never returns an
        unknown, and it is always complete: the simulated card knows all of
        its own VRAM, so it has none of the real fdinfo source's blind spot
        (which is a property of the kernel interface, not of the guard).
        """
        model = self._model(gpu)
        self._step(model)
        measured = int(model.vram_used_mb * 1024 * 1024)
        return VramInUseMeasurement(
            measured,
            f"simulated VRAM in use on {gpu}",
            complete=True,
        )

    def read_vram_in_use_confirm_bytes(self, gpu: str) -> int | None:
        """Device-wide VRAM in use, standing in for `mem_info_vram_used`.

        The mock's PM-safe measurement already covers the whole simulated
        device, so this returns the same number; it exists so the confirm
        path can be exercised without real hardware. Like the real one it is
        only ever called on an awake card, and only when a PM-safe
        measurement came back incomplete, which the mock's own never is.
        """
        model = self._model(gpu)
        self._step(model)
        return int(model.vram_used_mb * 1024 * 1024)

    def read_gtt_total_bytes(self, gpu: str) -> int | None:
        """Simulated total GTT in bytes."""
        return self._model(gpu).gtt_total_bytes

    def read_pm_control(self, gpu: str) -> str | None:
        """The simulated `power/control`: `on` while the model is held, `auto`
        otherwise (docs/SAFETY.md S2).

        The mock has no state file, so it holds no record of which holds are
        its own: `adopt_pm_hold` takes the value it is given (``restore``),
        and the daemon-level record stays with the real driver."""
        return "on" if self._model(gpu).pm_hold else "auto"

    def adopt_pm_hold(self, gpu: str, restore: str) -> str | None:
        """Adopt the simulated hold a previous daemon life left, without
        changing the model: the card is already pinned, so only ownership
        moves (mirrors `LinuxSysfsDriver.adopt_pm_hold`)."""
        model = self._model(gpu)
        if model.pm_hold:
            return restore or "auto"
        return None

    def set_pm_hold(self, gpu: str, hold: bool) -> None:
        """Pin the simulated card awake (`hold=True`) or let it suspend
        again (`hold=False`), mirroring `power/control` on real hardware."""
        model = self._model(gpu)
        model.pm_hold = bool(hold)
        if model.pm_hold:
            model.awake = True
            model.last_active_ts = self._now()

    def get_limits(self, gpu: str) -> Limits:
        return self._model(gpu).limits

    def get_state(self, gpu: str) -> GpuState:
        model = self._model(gpu)
        self._step(model)
        return self._state(model)

    def is_awake(self, gpu: str) -> bool:
        return self._model(gpu).awake

    def read_runtime_suspended_time_s(self, gpu: str) -> float | None:
        """The simulated monotonic suspended-time counter, in seconds
        (docs/SAFETY.md S2).

        Like the real `power/runtime_suspended_time` read this touches no
        sensor and does not step the thermal model: it is a cheap PM-only
        read, so the watchdog can call it at any rate without waking or
        advancing the card.
        """
        return self._model(gpu).runtime_suspended_time_s

    def read_telemetry(self, gpu: str) -> TelemetrySample:
        model = self._model(gpu)
        self._step(model)
        if not model.awake:
            # docs/SAFETY.md S2: a sleeping GPU reports awake=False and nulls
            # for everything that would require a sensor/hwmon read.
            return TelemetrySample(
                gpu=model.info.id,
                ts=self._now(),
                awake=False,
                temp_c=TempSample(junction=None, edge=None, memory=None),
                power_w=None,
                fan_rpm=None,
                fan_pwm_pct=None,
                clock_mhz=ClockSample(gfx=None, mem=None),
                busy_pct=None,
                vram_used_mb=None,
                voltage_mv=None,
            )
        return TelemetrySample(
            gpu=model.info.id,
            ts=self._now(),
            awake=True,
            temp_c=TempSample(junction=model.junction_c, edge=model.edge_c, memory=model.memory_c),
            power_w=model.power_w,
            fan_rpm=model.fan_rpm,
            fan_pwm_pct=model.fan_pwm_effective_pct,
            clock_mhz=ClockSample(gfx=model.gfx_clock_mhz, mem=model.mem_clock_mhz),
            busy_pct=model.busy_pct,
            vram_used_mb=model.vram_used_mb,
            voltage_mv=BASE_VOLTAGE_MV + model.voltage_offset_mv,
        )

    def set_power_cap(self, gpu: str, watts: float, *, wake: bool = False) -> GpuState:
        model = self._model(gpu)
        self._check_awake_for_mutation(model, wake)
        snapshot = model.power_cap_w
        validated = safety.validate_power_cap_w(watts, model.limits.power_cap_w.min, model.limits.power_cap_w.max)
        try:
            model.power_cap_w = validated
            self._step(model)
        except Exception:
            model.power_cap_w = snapshot
            raise
        return self._state(model)

    def set_voltage_offset(self, gpu: str, mv: int, *, wake: bool = False) -> GpuState:
        model = self._model(gpu)
        self._check_awake_for_mutation(model, wake)
        snapshot = model.voltage_offset_mv
        validated = safety.validate_voltage_offset_mv(
            mv, model.limits.voltage_offset_mv.min, model.limits.voltage_offset_mv.max
        )
        try:
            model.voltage_offset_mv = validated
            self._step(model)
        except Exception:
            model.voltage_offset_mv = snapshot
            raise
        return self._state(model)

    def set_clock_offset(self, gpu: str, mhz: int, *, wake: bool = False) -> GpuState:
        model = self._model(gpu)
        self._check_awake_for_mutation(model, wake)
        if model.limits.clock_offset_mhz is None:
            raise JsonRpcError(1003, "clock offset is not supported by this driver")
        snapshot = model.clock_offset_mhz
        validated = safety.validate_clock_offset_mhz(
            mhz, model.limits.clock_offset_mhz.min, model.limits.clock_offset_mhz.max
        )
        try:
            model.clock_offset_mhz = validated
            self._step(model)
        except Exception:
            model.clock_offset_mhz = snapshot
            raise
        return self._state(model)

    def set_fan_mode(self, gpu: str, mode: str, pwm_pct: int | None = None, *, wake: bool = False) -> GpuState:
        model = self._model(gpu)
        self._check_awake_for_mutation(model, wake)
        if mode not in ("auto", "manual", "curve"):
            raise JsonRpcError(-32602, f"invalid fan mode {mode!r}")
        if mode == "manual" and pwm_pct is None:
            raise JsonRpcError(-32602, "fan mode 'manual' requires pwm_pct")
        if mode == "curve" and not model.fan_curve:
            raise JsonRpcError(-32602, "fan mode 'curve' requires a curve to already be set via set_fan_curve")
        snapshot = (model.fan_mode, model.fan_pwm_pct)
        try:
            if mode == "manual":
                validated = safety.validate_fan_pwm_pct(pwm_pct, model.junction_c)
                model.fan_pwm_pct = validated
            model.fan_mode = mode
            self._step(model)
        except Exception:
            model.fan_mode, model.fan_pwm_pct = snapshot
            raise
        return self._state(model)

    def set_fan_curve(self, gpu: str, points: list[list[float]], *, wake: bool = False) -> GpuState:
        model = self._model(gpu)
        self._check_awake_for_mutation(model, wake)
        snapshot = (model.fan_curve, model.fan_mode)
        validated = safety.validate_fan_curve(points)
        try:
            model.fan_curve = validated
            model.fan_mode = "curve"
            self._step(model)
        except Exception:
            model.fan_curve, model.fan_mode = snapshot
            raise
        return self._state(model)

    def reset_defaults(self, gpu: str, *, wake: bool = False) -> GpuState:
        model = self._model(gpu)
        self._check_awake_for_mutation(model, wake)
        snapshot = (
            model.power_cap_w,
            model.voltage_offset_mv,
            model.clock_offset_mhz,
            model.fan_mode,
            model.fan_pwm_pct,
            model.fan_curve,
            model.profile,
        )
        try:
            model.power_cap_w = model.limits.power_cap_w.default
            model.voltage_offset_mv = 0
            model.clock_offset_mhz = 0
            model.fan_mode = "auto"
            model.fan_pwm_pct = None
            model.fan_curve = None
            model.profile = None
            self._step(model)
        except Exception:
            (
                model.power_cap_w,
                model.voltage_offset_mv,
                model.clock_offset_mhz,
                model.fan_mode,
                model.fan_pwm_pct,
                model.fan_curve,
                model.profile,
            ) = snapshot
            raise
        return self._state(model)

"""Startup and limit probing when the target GPU is in runtime suspend (D3cold).

The daemon used to die at startup whenever the R9700 eGPU was in D3cold: a
single unreadable attribute raised out of `LinuxSysfsDriver._probe_device`,
out of `list_gpus()` and out of `tunerd.amain`, and the process exited 1:

    File "daemon/tunerd.py", line 212, in amain
        gpu_infos = driver.list_gpus()
    File "daemon/drivers/linux_sysfs.py", line 293, in list_gpus
        handle = self._probe_device(device_dir)
    File "daemon/drivers/linux_sysfs.py", line 405, in _probe_device
        lo = int(self._read(cmin)) / 1_000_000
    shared.protocol.JsonRpcError: [1004] failed reading
        .../hwmon/hwmon3/power1_cap_min: [Errno 1] Operation not permitted

On this machine the card spends about 88 percent of its time in D3cold, so
that was the normal case, not an edge case. These tests pin the replacement
behaviour (docs/SAFETY.md S2/S4):

  - a card that is not provably active at startup is DISCOVERED, never
    probed: no sensor, hwmon, `pp_od_*`, `gpu_busy_percent` or `mem_info_*`
    content is read while it is down, because those reads take a runtime-PM
    reference and destroy the idle behaviour the project protects;
  - one unreadable attribute degrades to an honest unknown for that single
    field, WITH a reason, instead of ending the process;
  - the limits that were unknown while it was asleep are filled in once, on
    the watchdog's existing wake detector, and never on a new timer or a
    periodic poll;
  - a method that needs a still-unknown limit refuses by name rather than
    validating against a default or a fabricated range, and resumes the card
    itself when the request carries `wake=true` (which is what makes the
    limits readable in the first place);
  - a read failure is logged and neither the daemon nor the watchdog task
    stops serving.

Everything here runs against the synthetic sysfs tree in tests/fake_sysfs.py
or the in-memory mock driver: no real GPU, no service, no root, no writes to
any real /sys or /proc path.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import pathlib
import re
import signal
import subprocess
import sys
import time

import pytest

from daemon.config import DaemonConfig
from daemon.drivers.linux_sysfs import LinuxSysfsDriver
from daemon.drivers.mock_driver import MockDriver
from daemon.state import DaemonState
from daemon.watchdog import Watchdog
from shared.protocol import (
    ERROR_DRIVER_ERROR,
    ERROR_GPU_ASLEEP,
    ERROR_UNSUPPORTED,
    NOTIFY_DAEMON_LOG,
    NOTIFY_WATCHDOG,
    WATCHDOG_EVENT_WOKE,
    JsonRpcError,
    Limits,
    Range,
    TempLimits,
)
from tests.fake_sysfs import DISCRETE_PCI_ID, AccessTrackingPath, build_fake_sysfs

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


#: docs/SAFETY.md S2: the only files this driver may read while the card is
#: not provably active. Everything else must be an existence check (which
#: never invokes the attribute's show() and never wakes the card).
_PM_SAFE_RELATIVE = {
    f"bus/pci/devices/{DISCRETE_PCI_ID}/power/runtime_status",
    f"bus/pci/devices/{DISCRETE_PCI_ID}/power_state",
    f"bus/pci/devices/{DISCRETE_PCI_ID}/power/control",
    f"bus/pci/devices/{DISCRETE_PCI_ID}/power/runtime_suspended_time",
}

#: Path fragments that only ever appear in a sensor or limit attribute. A
#: read of any of these while the card is asleep is the bug this module
#: exists to prevent.
_SENSOR_OR_LIMIT_MARKERS = (
    "hwmon",
    "pp_od_clk_voltage",
    "pp_dpm_",
    "gpu_busy_percent",
    "mem_info_",
)


class _FakeClock:
    """Injected monotonic clock: tests advance it instead of sleeping."""

    def __init__(self, start: float = 0.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class _Notifier:
    """Captures every notification the watchdog emits."""

    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    async def __call__(self, method: str, params: dict) -> None:
        self.events.append((method, params))

    def messages(self) -> list[str]:
        return [p.get("message", "") for m, p in self.events if m == NOTIFY_DAEMON_LOG]


def _watchdog_for(driver, tmp_path, clock: _FakeClock, notifier: _Notifier, gpu_ids: list[str]) -> Watchdog:
    """A watchdog with the eviction guard off, a fake clock, and a settle
    that advances that clock instead of really sleeping."""
    state = DaemonState(str(tmp_path / "state"))

    async def _sleep(seconds: float) -> None:
        clock.advance(seconds)
        await asyncio.sleep(0)

    return Watchdog(
        driver,
        state,
        notifier,
        gpu_ids,
        poll_interval_s=0.01,
        time_fn=clock,
        telemetry_source=None,
        guard_config=DaemonConfig(evict_guard=False),
        sleep_fn=_sleep,
    )


def _make_unreadable(path: pathlib.Path) -> None:
    """Replace one synthetic sysfs attribute with a directory of the same name.

    The attribute still exists (`exists()` is True, so the PM-safe capability
    detection and any `stat()` are unaffected), but reading its content
    raises `IsADirectoryError`. That is the same shape of failure as the
    measured `EPERM` from the D3cold card: the attribute is there and the
    read is refused.
    """
    path.unlink()
    path.mkdir()


def _discrete_reads(paths: list[str]) -> list[str]:
    return [path for path in paths if DISCRETE_PCI_ID in path]


def no_em_dash(text: str) -> bool:
    """True when `text` contains no em dash (house style: plain English)."""
    return not re.search("\u2014", text)


def _assert_no_sensor_or_limit_read(paths: list[str]) -> None:
    """None of the recorded read paths may be a sensor or limit attribute.

    Uses the exact list from the module docstring so a new read sneaking into
    the asleep path fails loudly instead of silently taking a runtime-PM
    reference.
    """
    for path in paths:
        for marker in _SENSOR_OR_LIMIT_MARKERS:
            assert marker not in path, f"read a sensor or limit attribute while the card was asleep: {path}"


# ---------------------------------------------------------------------------
# Startup with the card asleep
# ---------------------------------------------------------------------------


def test_startup_with_the_target_card_asleep_lists_it_instead_of_raising(tmp_path):
    """The regression test for the traceback above: `list_gpus()` at startup
    must return the sleeping card as an entry, not raise."""
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)

    gpus = driver.list_gpus()  # must not raise

    entry = next(g for g in gpus if g.id == DISCRETE_PCI_ID)
    assert entry.driver == "amdgpu"
    # Capabilities come from PM-safe existence checks, so the GUI still sees
    # what the card can do even though nothing of it was read.
    assert entry.supports.power_cap is True
    assert entry.supports.runtime_pm is True
    assert driver.is_awake(DISCRETE_PCI_ID) is False


def test_startup_with_a_mock_gpu_asleep_succeeds_and_yields_an_entry(tmp_path):
    """The same startup step against the mock driver with its emulated
    runtime PM actually suspended."""
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=11)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 0.0)
    clock.advance(60.0)  # well past the mock's 20 s idle-suspend threshold
    driver.get_state(gpu)  # step the model so its PM state is evaluated
    assert driver.is_awake(gpu) is False

    gpus = driver.list_gpus()  # must not raise
    assert [g.id for g in gpus] == [gpu]
    assert driver.read_runtime_suspended_time_s(gpu) is not None


def test_an_unreadable_power1_cap_min_degrades_to_an_unknown_with_a_reason(tmp_path):
    """The exact measured failure: `power1_cap_min` exists but its read fails.
    The range becomes an honest unknown with a reason, and the process lives."""
    sysfs_root = build_fake_sysfs(tmp_path)
    hwmon = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "hwmon" / "hwmon0"
    _make_unreadable(hwmon / "power1_cap_min")
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)

    gpus = driver.list_gpus()  # must not raise

    entry = next(g for g in gpus if g.id == DISCRETE_PCI_ID)
    assert entry.supports.power_cap is True, "the attribute exists, so the card has a power cap"

    limits = driver.get_limits(DISCRETE_PCI_ID)
    assert limits.power_cap_w.min is None
    assert limits.power_cap_w.max is None
    reason = limits.unknown_reasons["power_cap_range_w"]
    assert reason, "an unknown limit must always carry a non-empty reason"
    assert "power1_cap_min" in reason
    # Never a fabricated value: a 0 W range would look clamp-acceptable.
    assert limits.power_cap_w.min != 0.0
    assert limits.power_cap_w.max != 0.0


def test_startup_with_the_card_asleep_performs_no_sensor_or_hwmon_read(tmp_path):
    """A driver spy on the single read funnel proves the whole startup path
    touches no sensor and no hwmon content while the card is not active.

    Those reads are what take a runtime-PM reference, so a single one of them
    during discovery destroys the D3cold idle behaviour the project protects.
    """
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)

    reads: list[str] = []
    real_read = driver._read

    def spy(path):
        reads.append(str(path))
        return real_read(path)

    driver._read = spy  # type: ignore[assignment]
    try:
        gpus = driver.list_gpus()
        driver.get_limits(DISCRETE_PCI_ID)
        driver.get_state(DISCRETE_PCI_ID)
        assert driver.is_awake(DISCRETE_PCI_ID) is False
    finally:
        driver._read = real_read

    assert gpus, "the sleeping card must still be discovered"
    discrete = _discrete_reads(reads)
    assert discrete, "expected the PM-safe identity files to be read"
    _assert_no_sensor_or_limit_read(discrete)


def test_startup_access_tracking_confirms_the_pm_safe_read_set(tmp_path):
    """The same guarantee through the fake sysfs tree's own access tracker:
    the sleeping card's reads are the PM-safe files and the identity files,
    and nothing else."""
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)

    log: list = []
    AccessTrackingPath.install(log, sysfs_root)
    try:
        driver.list_gpus()
        driver.get_limits(DISCRETE_PCI_ID)
    finally:
        AccessTrackingPath.uninstall()

    touched = {path for kind, path in log if kind == "read" and DISCRETE_PCI_ID in path}
    _assert_no_sensor_or_limit_read(sorted(touched))
    allowed = _PM_SAFE_RELATIVE | {
        f"bus/pci/devices/{DISCRETE_PCI_ID}/{name}"
        for name in ("vendor", "device", "class", "subsystem_vendor", "subsystem_device")
    }
    assert touched <= allowed, f"unexpected reads while the card was asleep: {touched - allowed}"


# ---------------------------------------------------------------------------
# The unknown limits are filled in on the existing wake detection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_wake_refills_the_limits_that_were_unknown_while_asleep(tmp_path):
    """After the counter advances exactly as the wake detector expects and the
    card is active again, the previously unknown limits become known, and no
    sensor was read while it was asleep."""
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    gpu = DISCRETE_PCI_ID

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = _watchdog_for(driver, tmp_path, clock, notifier, [gpu])

    log: list = []
    AccessTrackingPath.install(log, sysfs_root)
    try:
        driver.list_gpus()
        # First look: records the baseline counter only, card still asleep.
        await watchdog._check_wake(gpu)
        assert driver.get_limits(gpu).power_cap_w.min is None
    finally:
        AccessTrackingPath.uninstall()
    _assert_no_sensor_or_limit_read(sorted(p for p in {path for kind, path in log if kind == "read"} if gpu in p))

    before = driver.get_limits(gpu)
    assert before.power_cap_w.min is None
    assert before.voltage_offset_mv.min is None
    assert before.unknown_reasons

    # Simulate the wake the same way the detector measures it: the monotonic
    # runtime_suspended_time counter advances, and the card is active again.
    suspended_path = sysfs_root / "bus" / "pci" / "devices" / gpu / "power" / "runtime_suspended_time"
    assert suspended_path.read_text().strip() == "12345"
    suspended_path.write_text(str(12345 + 5000) + "\n")
    (sysfs_root / "bus" / "pci" / "devices" / gpu / "power" / "runtime_status").write_text("active\n")

    await watchdog._check_wake(gpu)

    after = driver.get_limits(gpu)
    assert after.power_cap_w.min == 100.0
    assert after.power_cap_w.max == 300.0
    assert after.voltage_offset_mv.min == -300.0
    assert not after.unknown_reasons, after.unknown_reasons
    assert driver.degraded_reasons(gpu) == {}
    assert any("now known" in message for message in notifier.messages())


@pytest.mark.asyncio
async def test_the_wake_fill_in_is_not_a_timer_and_runs_once_per_wake(tmp_path):
    """Several polls after the wake must not keep re-reading the limits: the
    fill-in is hooked to the wake event, not to a periodic poll."""
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    gpu = DISCRETE_PCI_ID
    driver.list_gpus()

    refreshes: list[str] = []
    real_refresh = driver.refresh_limits

    def counting_refresh(gpu_id: str):
        refreshes.append(gpu_id)
        return real_refresh(gpu_id)

    driver.refresh_limits = counting_refresh  # type: ignore[assignment]

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = _watchdog_for(driver, tmp_path, clock, notifier, [gpu])

    await watchdog._check_wake(gpu)  # baseline only
    assert refreshes == []

    (sysfs_root / "bus" / "pci" / "devices" / gpu / "power" / "runtime_status").write_text("active\n")
    (sysfs_root / "bus" / "pci" / "devices" / gpu / "power" / "runtime_suspended_time").write_text("17345\n")
    await watchdog._check_wake(gpu)
    assert len(refreshes) == 1

    await watchdog._check_wake(gpu)  # no further movement: no second fill-in
    await watchdog._check_wake(gpu)
    assert len(refreshes) == 1


# ---------------------------------------------------------------------------
# Refusing honestly when a limit is still unknown
# ---------------------------------------------------------------------------


def test_a_method_needing_an_unknown_limit_refuses_without_wake_and_fills_it_in_with_wake(tmp_path):
    """A card discovered asleep has no known power cap range and no known OD
    range, so a mutation that needs one cannot validate against anything.

    Without `wake` it must refuse, naming the state it read and the reason
    (docs/SAFETY.md S1/S2), and write nothing. With `wake=true` the daemon
    resumes the card itself, which is what makes those ranges readable at all,
    so the same call then proceeds against live limits. The refusal was always
    a statement about the card being down, never a verdict on the value.
    """
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, wake_settle_s=0.0)
    driver.list_gpus()

    handle = driver._handles[DISCRETE_PCI_ID]
    assert handle.hwmon_dir is not None
    cap_path = handle.hwmon_dir / "power1_cap"
    # The cap attribute cannot be read while the card is down (measured:
    # EBUSY), so compare the bytes through a plain Path, which is outside the
    # fake's runtime-PM model.
    cap_before = pathlib.Path(str(cap_path)).read_text()

    with pytest.raises(JsonRpcError) as cap_error:
        driver.set_power_cap(DISCRETE_PCI_ID, 200.0)
    assert cap_error.value.code == ERROR_GPU_ASLEEP
    cap_message = str(cap_error.value)
    assert "power/runtime_status reads 'suspended'" in cap_message
    assert "hwmon and OD attributes cannot be read" in cap_message
    assert "wake=true" in cap_message
    assert pathlib.Path(str(cap_path)).read_text() == cap_before, "a refused mutation must not write anything"

    with pytest.raises(JsonRpcError) as voltage_error:
        driver.set_voltage_offset(DISCRETE_PCI_ID, -100)
    assert voltage_error.value.code == ERROR_GPU_ASLEEP
    assert "runtime-suspended" in str(voltage_error.value)

    with pytest.raises(JsonRpcError) as clock_error:
        driver.set_clock_offset(DISCRETE_PCI_ID, -50)
    assert clock_error.value.code == ERROR_GPU_ASLEEP
    assert "runtime-suspended" in str(clock_error.value)

    # And the limits themselves stay honestly unknown while it sleeps, never
    # defaulted.
    limits = driver.get_limits(DISCRETE_PCI_ID)
    assert limits.power_cap_w.min is None
    assert limits.power_cap_w.default is None
    assert limits.unknown_reasons

    # With wake=true the daemon resumes the card, the probe fills the ranges
    # in, and the mutation lands.
    state = driver.set_power_cap(DISCRETE_PCI_ID, 200.0, wake=True)
    assert state.power_cap_w == 200.0
    assert driver.is_awake(DISCRETE_PCI_ID) is True
    filled = driver.get_limits(DISCRETE_PCI_ID)
    assert filled.power_cap_w.min is not None
    assert filled.power_cap_w.max is not None
    assert not filled.unknown_reasons.get("power_cap_range_w")


def test_a_read_failure_while_active_is_logged_and_degrades_that_field(tmp_path, caplog):
    """docs/SAFETY.md S4/S5: a failed read is logged, that one field degrades
    to an honest unknown, and a mutation needing it refuses rather than
    writing against a guessed range."""
    sysfs_root = build_fake_sysfs(tmp_path)
    hwmon = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "hwmon" / "hwmon0"
    _make_unreadable(hwmon / "power1_cap_min")
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)

    with caplog.at_level(logging.WARNING, logger="tunerd.driver.linux_sysfs"):
        driver.list_gpus()

    assert any(
        "power1_cap_min" in record.getMessage() for record in caplog.records
    ), "a failed read must be logged, not silently swallowed"

    cap_path = driver._handles[DISCRETE_PCI_ID].hwmon_dir
    assert cap_path is not None
    cap_file = cap_path / "power1_cap"
    cap_before = cap_file.read_text()
    with pytest.raises(JsonRpcError) as exc_info:
        driver.set_power_cap(DISCRETE_PCI_ID, 220.0)
    assert exc_info.value.code == ERROR_DRIVER_ERROR
    message = str(exc_info.value)
    assert "power cap range" in message
    assert "active" in message
    assert cap_file.read_text() == cap_before

    # The driver keeps serving: another card in the same tree is unaffected.
    assert driver.get_limits("0000:00:08.0").gpu == "0000:00:08.0"


# ---------------------------------------------------------------------------
# A failure during the late fill-in
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_late_fill_in_is_logged_and_the_loop_survives(tmp_path):
    """A read failure while filling the limits in is logged and leaves the
    limits honestly unknown; the watchdog task keeps running (S4)."""
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=True)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    gpu = DISCRETE_PCI_ID
    driver.list_gpus()

    def boom(gpu_id: str):
        raise JsonRpcError(ERROR_DRIVER_ERROR, "failed reading power1_cap_min: [Errno 1] Operation not permitted")

    driver.refresh_limits = boom  # type: ignore[assignment]

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = _watchdog_for(driver, tmp_path, clock, notifier, [gpu])

    await watchdog.start()
    try:
        await asyncio.sleep(0.03)  # the loop records its baseline counter
        (sysfs_root / "bus" / "pci" / "devices" / gpu / "power" / "runtime_status").write_text("active\n")
        (sysfs_root / "bus" / "pci" / "devices" / gpu / "power" / "runtime_suspended_time").write_text("17345\n")
        await asyncio.sleep(0.08)

        assert watchdog._task is not None
        assert not watchdog._task.done(), "the watchdog task must survive a failed late fill-in"
        assert any(
            "filling in the limits" in message for message in notifier.messages()
        ), notifier.messages()
        woke = [
            params
            for method, params in notifier.events
            if method == NOTIFY_WATCHDOG and params.get("event") == WATCHDOG_EVENT_WOKE
        ]
        assert woke, "the wake itself must still be reported"
    finally:
        await watchdog.stop()


# ---------------------------------------------------------------------------
# The wire contract for "unknown, and here is why"
# ---------------------------------------------------------------------------


def test_unknown_reasons_survive_the_wire_only_when_present():
    """`Limits.unknown_reasons` is the caller-visible half of the fix: an
    unknown field arrives with a reason instead of a bare null, and a limits
    message where everything is known is byte-for-byte what it was before."""
    unknown = Limits(
        gpu="0000:c7:00.0",
        power_cap_w=Range(min=None, max=None, default=None),
        voltage_offset_mv=Range(min=None, max=None),
        clock_offset_mhz=Range(min=None, max=None),
        fan_pwm_pct=Range(min=0.0, max=100.0),
        temp_c=TempLimits(max_safe=90.0, emergency=95.0),
        unknown_reasons={"power_cap_range_w": "power1_cap_min unreadable while the card is asleep"},
    )
    payload = unknown.to_dict()
    assert payload["unknown_reasons"]["power_cap_range_w"]
    assert no_em_dash(payload["unknown_reasons"]["power_cap_range_w"])
    restored = Limits.from_dict(payload)
    assert restored.unknown_reasons == unknown.unknown_reasons
    assert restored.power_cap_w.min is None

    known = Limits(
        gpu="0000:03:00.0",
        power_cap_w=Range(min=100.0, max=300.0, default=250.0),
        voltage_offset_mv=Range(min=-300.0, max=0.0),
        clock_offset_mhz=Range(min=-500.0, max=500.0),
        fan_pwm_pct=Range(min=0.0, max=100.0),
        temp_c=TempLimits(max_safe=90.0, emergency=95.0),
    )
    assert "unknown_reasons" not in known.to_dict()


# ---------------------------------------------------------------------------
# The measured EPERM class, end to end: deduplicated warnings, an honestly
# unsupported missing attribute, and N fresh daemon starts
# ---------------------------------------------------------------------------


def _make_missing(path: pathlib.Path) -> None:
    """Remove one synthetic sysfs attribute entirely (the missing case, as
    opposed to `_make_unreadable`'s present-but-refused case)."""
    path.unlink()


def test_the_measured_eperm_class_is_survivable_and_reported_once(tmp_path, caplog):
    """The exact measured failure (2026-09-12): reading `power1_cap_min` on a
    D3cold card raises `[Errno 1] Operation not permitted`. Injecting that
    errno at the single read funnel reproduces it without depending on the
    runner's privileges, and proves the whole class: the card is still
    listed with its capability, the daemon still answers, the range is an
    honest unknown with a reason, the warning appears once, and a dependent
    mutation refuses instead of inventing bounds."""
    sysfs_root = build_fake_sysfs(tmp_path)
    target = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "hwmon" / "hwmon0" / "power1_cap_min"
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    real_read = driver._read

    def eperm_read(path):
        if str(path) == str(target):
            raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
        return real_read(path)

    driver._read = eperm_read  # type: ignore[assignment]

    with caplog.at_level(logging.WARNING, logger="tunerd.driver.linux_sysfs"):
        for _ in range(2):
            gpus = driver.list_gpus()
        limits = driver.get_limits(DISCRETE_PCI_ID)
        state = driver.get_state(DISCRETE_PCI_ID)

    entry = next(g for g in gpus if g.id == DISCRETE_PCI_ID)
    assert entry.supports.power_cap is True, "the attribute exists; only its read was refused"
    assert limits.power_cap_w.min is None
    assert limits.power_cap_w.max is None
    assert "power1_cap_min" in limits.unknown_reasons["power_cap_range_w"]
    assert state.gpu == DISCRETE_PCI_ID, "the daemon keeps answering for a card with an unreadable attribute"

    warnings = [record.getMessage() for record in caplog.records if "power1_cap_min" in record.getMessage()]
    assert len(warnings) == 1, f"expected exactly one warning, got {warnings}"

    cap_file = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "hwmon" / "hwmon0" / "power1_cap"
    cap_before = cap_file.read_text()
    with pytest.raises(JsonRpcError) as exc_info:
        driver.set_power_cap(DISCRETE_PCI_ID, 200.0)
    assert exc_info.value.code == ERROR_DRIVER_ERROR
    assert "power cap range" in str(exc_info.value)
    assert cap_file.read_text() == cap_before, "a refused mutation must not write anything"


def test_repeated_probes_warn_once_per_attribute_and_reason(tmp_path, caplog):
    """docs/SAFETY.md S2/S4: one unreadable attribute degrades that field and
    is reported once per (device, attribute, reason) for the driver's
    lifetime. A repeated list/probe (or a poll loop) must not be able to
    flood the log, and a fresh process (a fresh daemon start) warns again."""
    sysfs_root = build_fake_sysfs(tmp_path)
    hwmon = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "hwmon" / "hwmon0"
    _make_unreadable(hwmon / "power1_cap_min")
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)

    with caplog.at_level(logging.WARNING, logger="tunerd.driver.linux_sysfs"):
        for _ in range(3):
            driver.list_gpus()
        driver.get_limits(DISCRETE_PCI_ID)
        driver.get_state(DISCRETE_PCI_ID)
        driver.read_telemetry(DISCRETE_PCI_ID)

    warnings = [record.getMessage() for record in caplog.records if "power1_cap_min" in record.getMessage()]
    assert len(warnings) == 1, f"expected exactly one warning, got {warnings}"


def test_a_missing_power_cap_range_is_unsupported_with_an_honest_reason(tmp_path):
    """The other half of the same class: the attribute is not there at all.
    The card stays listed, the capability is reported as unsupported rather
    than invented, the reason is non-empty, and a dependent mutation refuses
    without writing anything."""
    sysfs_root = build_fake_sysfs(tmp_path)
    hwmon = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "hwmon" / "hwmon0"
    for name in ("power1_cap_min", "power1_cap_max", "power1_cap_default"):
        _make_missing(hwmon / name)
    cap_before = (hwmon / "power1_cap").read_text()
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)

    entry = next(g for g in driver.list_gpus() if g.id == DISCRETE_PCI_ID)
    assert entry.supports.power_cap is False, "no power cap attributes means no power cap support"

    limits = driver.get_limits(DISCRETE_PCI_ID)
    assert limits.power_cap_w.min is None
    assert limits.power_cap_w.max is None
    reason = limits.unknown_reasons.get("power_cap_range_w")
    assert reason, "an unsupported/missing range must still carry a non-empty reason"
    assert "power1_cap_min" in reason, reason

    cap_file = hwmon / "power1_cap"
    with pytest.raises(JsonRpcError) as exc_info:
        driver.set_power_cap(DISCRETE_PCI_ID, 200.0)
    assert exc_info.value.code == ERROR_UNSUPPORTED
    assert cap_file.read_text() == cap_before


def _daemon_env(tmp_path) -> dict:
    """A hermetic environment for one simulated daemon start: the synthetic
    sysfs tree, no sibling evidence to trip the interlock, config defaults
    (eviction guard enabled), and nothing pointing at the real machine."""
    env = dict(os.environ)
    env["TUNERD_SYSFS_ROOT"] = str(tmp_path / "sys")
    env["TUNERD_CONFIG"] = str(tmp_path / "no-such-tunerd.conf")
    env["TUNERD_SIBLING_STATE_PATH"] = str(tmp_path / "no-such-sibling-state")
    env["TUNERD_SIBLING_UNIT"] = "no-such-sibling.service"
    # This subprocess intentionally exercises a synthetic sysfs tree; the
    # host's real sibling tuner is outside that fixture. Keep production
    # interlock behavior intact while explicitly acknowledging this test-only
    # override in its captured output.
    env["TUNERD_ALLOW_SIBLING"] = "1"
    return env


def test_n_fresh_daemon_starts_survive_an_unreadable_hwmon_attribute(tmp_path):
    """The measured systemd crash-loop (9 restarts in 27 s, 2026-09-12) is
    reproduced here against real processes: N fresh daemon starts against a
    card whose `power1_cap_min` read is refused. Every start must come up,
    stay up, serve, log exactly one warning for that attribute, publish its
    eviction-guard readiness, and shut down cleanly (exit 0) so systemd has
    nothing to restart. No start may exit non-zero."""
    sysfs_root = build_fake_sysfs(tmp_path)
    _make_unreadable(sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "hwmon" / "hwmon0" / "power1_cap_min")

    starts = 3
    for index in range(starts):
        socket_path = tmp_path / f"tunerd-{index}.sock"
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "daemon.tunerd",
                "--socket",
                str(socket_path),
                "--state-dir",
                str(tmp_path / f"state-{index}"),
                "--log-level",
                "INFO",
            ],
            cwd=REPO_ROOT,
            env=_daemon_env(tmp_path),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        output = ""
        try:
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline and not socket_path.exists():
                assert proc.poll() is None, f"start {index} exited early ({proc.returncode})"
                time.sleep(0.05)
            assert socket_path.exists(), f"start {index} never created its socket"
            assert proc.poll() is None, f"start {index} is not running"
            proc.send_signal(signal.SIGTERM)
            output, _ = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
                output, _ = proc.communicate()

        assert proc.returncode == 0, f"start {index} exited {proc.returncode}:\n{output}"
        assert "tunerD_allow_sibling".lower() in output.lower(), output
        warnings = [line for line in output.splitlines() if "power1_cap_min" in line]
        assert len(warnings) == 1, f"start {index} warned {len(warnings)} times:\n{output}"
        assert "eviction guard not ready" in output, f"start {index} did not publish fail-closed readiness:\n{output}"
        assert "total GTT is not known" in output, output

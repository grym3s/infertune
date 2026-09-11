"""Tests for the VRAM eviction guard: the pure decision contract in
`shared.safety`, the driver measurements, the daemon config that enables it,
and the watchdog that enforces the hold.

The guard exists because a card that runtime-suspends (D3cold) with more
VRAM in use than its GTT can absorb can freeze the whole machine during the
eviction inside the kernel resume path (project KB note
[[dgpu-vram-eviction-hazard]]). The exact numbers of that incident are used
below: a 17.7 GiB model resident against a 15.5 GiB (16.6 GB) GTT.
"""

from __future__ import annotations

import asyncio

import pytest

from daemon.config import (
    DaemonConfig,
    load_daemon_config,
    parse_config_text,
    validate_daemon_config,
)
from daemon.drivers.linux_sysfs import LinuxSysfsDriver
from daemon.drivers.mock_driver import DEFAULT_GTT_TOTAL_BYTES, MockDriver
from daemon.state import DaemonState
from daemon.watchdog import Watchdog
from shared import safety
from shared.protocol import JsonRpcError
from tests.fake_sysfs import (
    DISCRETE_PCI_ID,
    IGPU_PCI_ID,
    AccessTrackingPath,
    build_fake_sysfs,
)

GIB = 1024 ** 3
#: The hazard card's total GTT: 16.6 GB, i.e. 15.5 GiB.
HAZARD_GTT_BYTES = 16_600_000_000
#: A 17.7 GiB model resident in VRAM, the size that froze the machine.
HAZARD_VRAM_BYTES = int(17.7 * GIB)
#: Engage threshold at the default 0.90 margin.
ENGAGE_BYTES = int(HAZARD_GTT_BYTES * safety.EVICT_GUARD_MARGIN_DEFAULT)
#: Release threshold: 80 percent of the engage margin, i.e. 0.72 of GTT.
RELEASE_BYTES = int(
    HAZARD_GTT_BYTES * safety.EVICT_GUARD_MARGIN_DEFAULT * safety.EVICT_GUARD_RELEASE_FRACTION
)


# ---------------------------------------------------------------------------
# Pure decision contract
# ---------------------------------------------------------------------------


def test_freeze_scenario_engages_a_hold():
    decision = safety.evaluate_evict_guard(
        vram_used_bytes=HAZARD_VRAM_BYTES,
        gtt_total_bytes=HAZARD_GTT_BYTES,
        currently_held=False,
    )
    assert decision.hold is True
    assert decision.engaged is True
    assert decision.released is False
    assert decision.threshold_bytes == ENGAGE_BYTES
    assert decision.vram_used_bytes == HAZARD_VRAM_BYTES
    assert decision.gtt_total_bytes == HAZARD_GTT_BYTES
    assert decision.reason


def test_healthy_scenario_does_not_engage():
    decision = safety.evaluate_evict_guard(
        vram_used_bytes=int(2 * GIB),
        gtt_total_bytes=HAZARD_GTT_BYTES,
        currently_held=False,
    )
    assert decision.hold is False
    assert decision.engaged is False
    assert decision.released is False
    assert decision.reason


def test_engage_threshold_is_inclusive():
    decision = safety.evaluate_evict_guard(
        vram_used_bytes=ENGAGE_BYTES,
        gtt_total_bytes=HAZARD_GTT_BYTES,
        currently_held=False,
    )
    assert decision.hold is True
    assert decision.engaged is True

    just_below = safety.evaluate_evict_guard(
        vram_used_bytes=ENGAGE_BYTES - 1,
        gtt_total_bytes=HAZARD_GTT_BYTES,
        currently_held=False,
    )
    assert just_below.hold is False
    assert just_below.engaged is False


def test_hysteresis_keeps_a_hold_between_release_and_engage():
    # Above the release threshold but below the engage threshold: a fresh
    # evaluation would not engage, but an existing hold must not drop.
    between = safety.evaluate_evict_guard(
        vram_used_bytes=RELEASE_BYTES + 1,
        gtt_total_bytes=HAZARD_GTT_BYTES,
        currently_held=True,
    )
    assert between.hold is True
    assert between.engaged is False
    assert between.released is False
    assert between.reason

    # Well below engage, still above release.
    still = safety.evaluate_evict_guard(
        vram_used_bytes=ENGAGE_BYTES - 1,
        gtt_total_bytes=HAZARD_GTT_BYTES,
        currently_held=True,
    )
    assert still.hold is True
    assert still.released is False


def test_hysteresis_releases_at_or_below_the_release_threshold():
    at_release = safety.evaluate_evict_guard(
        vram_used_bytes=RELEASE_BYTES,
        gtt_total_bytes=HAZARD_GTT_BYTES,
        currently_held=True,
    )
    assert at_release.hold is False
    assert at_release.released is True
    assert at_release.engaged is False
    assert at_release.reason

    just_above = safety.evaluate_evict_guard(
        vram_used_bytes=RELEASE_BYTES + 1,
        gtt_total_bytes=HAZARD_GTT_BYTES,
        currently_held=True,
    )
    assert just_above.hold is True
    assert just_above.released is False

    empty = safety.evaluate_evict_guard(
        vram_used_bytes=0,
        gtt_total_bytes=HAZARD_GTT_BYTES,
        currently_held=True,
    )
    assert empty.hold is False
    assert empty.released is True


def test_engaged_and_released_only_on_transitions():
    # A hold that is already engaged does not re-report engaged.
    already = safety.evaluate_evict_guard(
        vram_used_bytes=HAZARD_VRAM_BYTES,
        gtt_total_bytes=HAZARD_GTT_BYTES,
        currently_held=True,
    )
    assert already.hold is True
    assert already.engaged is False
    assert already.released is False

    # A value that never held and stays low reports neither transition.
    idle = safety.evaluate_evict_guard(
        vram_used_bytes=int(GIB),
        gtt_total_bytes=HAZARD_GTT_BYTES,
        currently_held=False,
    )
    assert idle.engaged is False
    assert idle.released is False


def test_disabled_never_holds():
    not_held = safety.evaluate_evict_guard(
        vram_used_bytes=HAZARD_VRAM_BYTES,
        gtt_total_bytes=HAZARD_GTT_BYTES,
        currently_held=False,
        enabled=False,
    )
    assert not_held.hold is False
    assert not_held.engaged is False
    assert not_held.released is False
    assert not_held.reason

    # Even a hold that was in place is explicitly dropped when disabled.
    was_held = safety.evaluate_evict_guard(
        vram_used_bytes=HAZARD_VRAM_BYTES,
        gtt_total_bytes=HAZARD_GTT_BYTES,
        currently_held=True,
        enabled=False,
    )
    assert was_held.hold is False
    assert was_held.reason


@pytest.mark.parametrize(
    "vram,gtt",
    [
        (None, HAZARD_GTT_BYTES),
        (HAZARD_VRAM_BYTES, None),
        (None, None),
        (HAZARD_VRAM_BYTES, 0),
        (HAZARD_VRAM_BYTES, -1),
        (None, 0),
    ],
)
def test_missing_or_invalid_measurements_never_release_an_existing_hold(vram, gtt):
    held = safety.evaluate_evict_guard(
        vram_used_bytes=vram,
        gtt_total_bytes=gtt,
        currently_held=True,
    )
    assert held.hold is True, "a hold must survive a missing measurement"
    assert held.released is False
    assert held.engaged is False
    assert held.threshold_bytes is None
    assert held.reason

    not_held = safety.evaluate_evict_guard(
        vram_used_bytes=vram,
        gtt_total_bytes=gtt,
        currently_held=False,
    )
    assert not_held.hold is False
    assert not_held.released is False
    assert not_held.reason


def test_reason_is_non_empty_in_every_branch():
    cases = [
        {"vram_used_bytes": HAZARD_VRAM_BYTES, "gtt_total_bytes": HAZARD_GTT_BYTES, "currently_held": False},
        {"vram_used_bytes": HAZARD_VRAM_BYTES, "gtt_total_bytes": HAZARD_GTT_BYTES, "currently_held": True},
        {"vram_used_bytes": int(GIB), "gtt_total_bytes": HAZARD_GTT_BYTES, "currently_held": False},
        {"vram_used_bytes": int(GIB), "gtt_total_bytes": HAZARD_GTT_BYTES, "currently_held": True},
        {"vram_used_bytes": None, "gtt_total_bytes": HAZARD_GTT_BYTES, "currently_held": True},
        {"vram_used_bytes": None, "gtt_total_bytes": None, "currently_held": False},
        {"vram_used_bytes": HAZARD_VRAM_BYTES, "gtt_total_bytes": 0, "currently_held": True},
        {"vram_used_bytes": HAZARD_VRAM_BYTES, "gtt_total_bytes": HAZARD_GTT_BYTES, "currently_held": True, "enabled": False},
        {"vram_used_bytes": None, "gtt_total_bytes": None, "currently_held": False, "margin": 0.5},
    ]
    for case in cases:
        decision = safety.evaluate_evict_guard(**case)
        assert isinstance(decision.reason, str)
        assert decision.reason.strip(), f"empty reason for {case}"


def test_custom_margin_moves_the_thresholds():
    decision = safety.evaluate_evict_guard(
        vram_used_bytes=7_000_000_000,
        gtt_total_bytes=10_000_000_000,
        currently_held=False,
        margin=0.75,
    )
    assert decision.threshold_bytes == 7_500_000_000
    assert decision.hold is False

    over = safety.evaluate_evict_guard(
        vram_used_bytes=7_500_000_000,
        gtt_total_bytes=10_000_000_000,
        currently_held=False,
        margin=0.75,
    )
    assert over.hold is True


def test_margin_validator_accepts_valid_and_rejects_invalid():
    assert safety.validate_evict_guard_margin(0.90) == 0.90
    assert safety.validate_evict_guard_margin(0.5) == 0.5
    assert safety.validate_evict_guard_margin(1.0) == 1.0
    for bad in (0.0, -0.1, 1.01, 2.0, True, "0.9", None):
        with pytest.raises(JsonRpcError):
            safety.validate_evict_guard_margin(bad)


def test_evaluate_rejects_an_invalid_margin():
    with pytest.raises(JsonRpcError):
        safety.evaluate_evict_guard(
            vram_used_bytes=1,
            gtt_total_bytes=1,
            currently_held=False,
            margin=1.5,
        )


# ---------------------------------------------------------------------------
# Driver measurements against the fake sysfs tree
# ---------------------------------------------------------------------------


def _tracking_driver(tmp_path, suspended=False):
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=suspended)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()
    return driver, sysfs_root


def test_linux_driver_reports_the_measurements_when_present(tmp_path):
    driver, sysfs_root = _tracking_driver(tmp_path)
    device_dir = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID
    gtt_bytes = 16_600_000_000
    (device_dir / "mem_info_gtt_total").write_text(str(gtt_bytes) + "\n")

    assert driver.read_gtt_total_bytes(DISCRETE_PCI_ID) == gtt_bytes
    # The fake discrete card reports 2 GiB in mem_info_vram_used.
    assert driver.read_vram_in_use_bytes(DISCRETE_PCI_ID) == 2 * GIB


def test_linux_driver_reports_none_not_zero_when_measurements_absent(tmp_path):
    driver, sysfs_root = _tracking_driver(tmp_path)
    device_dir = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID
    # A card that exposes neither attribute must answer None (never a
    # fabricated 0, which would look like a safe idle card).
    for name in ("mem_info_gtt_total", "mem_info_vram_used"):
        path = device_dir / name
        if path.exists():
            path.unlink()

    assert driver.read_gtt_total_bytes(DISCRETE_PCI_ID) is None
    assert driver.read_vram_in_use_bytes(DISCRETE_PCI_ID) is None

    # The iGPU in the fake tree has no mem_info_gtt_total at all.
    assert driver.read_gtt_total_bytes(IGPU_PCI_ID) is None


def test_linux_driver_does_not_read_measurements_while_suspended(tmp_path):
    driver, sysfs_root = _tracking_driver(tmp_path, suspended=True)

    log: list = []
    AccessTrackingPath.install(log, sysfs_root)
    try:
        handle = driver._handles[DISCRETE_PCI_ID]
        handle.device_dir = AccessTrackingPath(str(handle.device_dir))
        gtt = driver.read_gtt_total_bytes(DISCRETE_PCI_ID)
        vram = driver.read_vram_in_use_bytes(DISCRETE_PCI_ID)
    finally:
        AccessTrackingPath.uninstall()

    assert gtt is None
    assert vram is None
    reads = {path for kind, path in log if kind == "read"}
    assert not any("mem_info" in path for path in reads), reads
    pm_safe = {
        f"bus/pci/devices/{DISCRETE_PCI_ID}/power/runtime_status",
        f"bus/pci/devices/{DISCRETE_PCI_ID}/power_state",
        f"bus/pci/devices/{DISCRETE_PCI_ID}/power/control",
        f"bus/pci/devices/{DISCRETE_PCI_ID}/power/runtime_suspended_time",
    }
    assert reads <= pm_safe, reads


def test_linux_driver_set_pm_hold_writes_power_control(tmp_path):
    driver, sysfs_root = _tracking_driver(tmp_path)
    control_path = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "power" / "control"

    driver.set_pm_hold(DISCRETE_PCI_ID, True)
    assert control_path.read_text().strip() == "on"

    driver.set_pm_hold(DISCRETE_PCI_ID, False)
    assert control_path.read_text().strip() == "auto"


def test_mock_driver_reports_plausible_measurements(tmp_path):
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=5)
    gpu = driver.list_gpus()[0].id

    assert driver.read_gtt_total_bytes(gpu) == DEFAULT_GTT_TOTAL_BYTES
    vram = driver.read_vram_in_use_bytes(gpu)
    assert vram is not None and vram > 0

    driver.set_test_vram_used_mb(gpu, 17.7 * 1024)
    assert driver.read_vram_in_use_bytes(gpu) == int((17.7 * 1024) * 1024 * 1024)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_parse_config_text_ignores_comments_and_blanks():
    parsed = parse_config_text(
        "# comment\n"
        "\n"
        "EVICT_GUARD=1\n"
        "  EVICT_GUARD_MARGIN = 0.80 \n"
        "not-a-key-value\n"
        "=novalue\n"
    )
    assert parsed == {"EVICT_GUARD": "1", "EVICT_GUARD_MARGIN": "0.80"}


def test_validate_config_defaults_when_absent():
    config = validate_daemon_config({})
    assert config.evict_guard is True
    assert config.evict_guard_margin == safety.EVICT_GUARD_MARGIN_DEFAULT
    assert config.problems == ()


def test_validate_config_reads_both_keys():
    config = validate_daemon_config({"EVICT_GUARD": "0", "EVICT_GUARD_MARGIN": "0.75"})
    assert config.evict_guard is False
    assert config.evict_guard_margin == 0.75
    assert config.problems == ()


@pytest.mark.parametrize(
    "raw",
    [
        {"EVICT_GUARD": "2"},
        {"EVICT_GUARD": "yes"},
        {"EVICT_GUARD_MARGIN": "abc"},
        {"EVICT_GUARD_MARGIN": "1.5"},
        {"EVICT_GUARD_MARGIN": "0"},
    ],
)
def test_validate_config_falls_back_and_reports_problems(raw):
    config = validate_daemon_config(raw)
    assert config.problems
    # Falls back to the conservative documented defaults.
    assert config.evict_guard is True
    assert config.evict_guard_margin == safety.EVICT_GUARD_MARGIN_DEFAULT


def test_load_daemon_config_from_file(tmp_path):
    path = tmp_path / "tunerd.conf"
    path.write_text("# config\nEVICT_GUARD=0\nEVICT_GUARD_MARGIN=0.95\n")
    config = load_daemon_config(str(path))
    assert config.evict_guard is False
    assert config.evict_guard_margin == 0.95
    assert config.problems == ()

    # A missing file is not an error: it means the documented defaults.
    missing = load_daemon_config(str(tmp_path / "nope.conf"))
    assert missing.evict_guard is True
    assert missing.evict_guard_margin == safety.EVICT_GUARD_MARGIN_DEFAULT


# ---------------------------------------------------------------------------
# Watchdog enforcement
# ---------------------------------------------------------------------------


class _FakeClock:
    def __init__(self, start: float = 0.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class _Notifier:
    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    async def __call__(self, method: str, params: dict) -> None:
        self.events.append((method, params))

    def messages(self) -> list[str]:
        return [p.get("message", "") for m, p in self.events if m == "daemon_log"]


def _guard_config(enabled: bool = True, margin: float = 0.90) -> DaemonConfig:
    return DaemonConfig(evict_guard=enabled, evict_guard_margin=margin)


async def _poll_until(predicate, clock, ticks: int = 30) -> bool:
    for _ in range(ticks):
        clock.advance(0.5)
        await asyncio.sleep(0.005)
        if predicate():
            return True
    return predicate()


@pytest.mark.asyncio
async def test_watchdog_engages_and_releases_the_hold(tmp_path):
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=11)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)  # keep the card active
    driver.set_test_vram_used_mb(gpu, 17.7 * 1024)  # 17.7 GiB resident

    state = DaemonState(str(tmp_path / "state"))
    notifier = _Notifier()
    watchdog = Watchdog(
        driver,
        state,
        notifier,
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        guard_config=_guard_config(),
    )

    await watchdog.start()
    try:
        assert await _poll_until(lambda: driver._model(gpu).pm_hold, clock)
        assert driver.get_state(gpu).runtime_pm.control == "on"
        assert any("holding" in message for message in notifier.messages())

        driver.set_test_vram_used_mb(gpu, 1.0 * 1024)  # model unloaded
        assert await _poll_until(lambda: not driver._model(gpu).pm_hold, clock)
        assert driver.get_state(gpu).runtime_pm.control == "auto"
        assert any("released the hold" in message for message in notifier.messages())
    finally:
        await watchdog.stop()


@pytest.mark.asyncio
async def test_watchdog_keeps_the_hold_through_the_hysteresis_band(tmp_path):
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=12)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)
    driver.set_test_vram_used_mb(gpu, 17.7 * 1024)

    state = DaemonState(str(tmp_path / "state"))
    watchdog = Watchdog(
        driver,
        state,
        _Notifier(),
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        guard_config=_guard_config(),
    )

    await watchdog.start()
    try:
        assert await _poll_until(lambda: driver._model(gpu).pm_hold, clock)

        # Drop to a value between the release and engage thresholds: the
        # hold must survive (hysteresis), not flap off.
        between_mb = (RELEASE_BYTES + 1) / (1024 * 1024)
        driver.set_test_vram_used_mb(gpu, between_mb)
        for _ in range(15):
            clock.advance(0.5)
            await asyncio.sleep(0.005)
        assert driver._model(gpu).pm_hold is True
    finally:
        await watchdog.stop()


@pytest.mark.asyncio
async def test_watchdog_disabled_never_holds(tmp_path):
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=13)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)
    driver.set_test_vram_used_mb(gpu, 17.7 * 1024)

    state = DaemonState(str(tmp_path / "state"))
    watchdog = Watchdog(
        driver,
        state,
        _Notifier(),
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        guard_config=_guard_config(enabled=False),
    )

    await watchdog.start()
    try:
        for _ in range(15):
            clock.advance(0.5)
            await asyncio.sleep(0.005)
        assert driver._model(gpu).pm_hold is False
        assert driver.get_state(gpu).runtime_pm.control == "auto"
    finally:
        await watchdog.stop()


@pytest.mark.asyncio
async def test_watchdog_does_not_measure_or_engage_while_suspended(tmp_path):
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=14)
    gpu = driver.list_gpus()[0].id
    # Drive the card to sleep: idle load long enough to clear the timeout.
    driver.set_test_load_override(gpu, 0.0)
    for _ in range(50):
        clock.advance(1.0)
        driver.read_telemetry(gpu)
    assert driver.is_awake(gpu) is False

    # A stale, dangerously high reading must not cause a measurement while
    # the card is asleep (mem_info_* reads are forbidden by S2).
    driver.set_test_vram_used_mb(gpu, 17.7 * 1024)
    reads = {"vram": 0, "gtt": 0}
    real_vram = driver.read_vram_in_use_bytes
    real_gtt = driver.read_gtt_total_bytes

    def counting_vram(g):
        reads["vram"] += 1
        return real_vram(g)

    def counting_gtt(g):
        reads["gtt"] += 1
        return real_gtt(g)

    driver.read_vram_in_use_bytes = counting_vram  # type: ignore[assignment]
    driver.read_gtt_total_bytes = counting_gtt  # type: ignore[assignment]

    state = DaemonState(str(tmp_path / "state"))
    notifier = _Notifier()
    watchdog = Watchdog(
        driver,
        state,
        notifier,
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        guard_config=_guard_config(),
    )

    await watchdog.start()
    try:
        for _ in range(15):
            clock.advance(0.5)
            await asyncio.sleep(0.005)
        assert reads == {"vram": 0, "gtt": 0}
        assert driver._model(gpu).pm_hold is False
    finally:
        await watchdog.stop()


@pytest.mark.asyncio
async def test_watchdog_keeps_an_existing_hold_while_suspended(tmp_path):
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=15)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 0.0)
    for _ in range(50):
        clock.advance(1.0)
        driver.read_telemetry(gpu)
    assert driver.is_awake(gpu) is False

    state = DaemonState(str(tmp_path / "state"))
    notifier = _Notifier()
    watchdog = Watchdog(
        driver,
        state,
        notifier,
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        guard_config=_guard_config(),
    )
    # Simulate a hold that was engaged before the card suspended, with the
    # last measurements seen while it was awake.
    watchdog._guard_held[gpu] = True
    watchdog._guard_last_vram[gpu] = HAZARD_VRAM_BYTES
    watchdog._guard_last_gtt[gpu] = HAZARD_GTT_BYTES

    await watchdog._check_evict_guard(gpu)

    assert any("runtime-suspended" in message for message in notifier.messages())
    assert any("last known" in message for message in notifier.messages())


@pytest.mark.asyncio
async def test_watchdog_adopts_config_problems_into_the_log(tmp_path):
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=16)
    gpu = driver.list_gpus()[0].id
    config = validate_daemon_config({"EVICT_GUARD_MARGIN": "9.9"})
    assert config.problems

    notifier = _Notifier()
    watchdog = Watchdog(
        driver,
        DaemonState(str(tmp_path / "state")),
        notifier,
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        guard_config=config,
    )
    await watchdog.start()
    try:
        assert any("config:" in message for message in notifier.messages())
    finally:
        await watchdog.stop()


def test_daemon_thread_runs_with_the_guard_enabled_and_idle(daemon_thread):
    """The real `tunerd --mock` wiring constructs the guard enabled, and an
    idle mock card (VRAM far below the margin of GTT) is never held."""
    watchdog = daemon_thread.watchdog
    assert watchdog is not None
    assert watchdog._guard.evict_guard is True
    for gpu in daemon_thread.gpu_ids:
        assert watchdog._guard_held[gpu] is False
        assert daemon_thread.driver._model(gpu).pm_hold is False

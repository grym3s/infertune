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
import pathlib
import shutil

import pytest

from daemon.config import (
    DaemonConfig,
    load_daemon_config,
    parse_config_text,
    validate_daemon_config,
)
from daemon.drivers.base import BaseDriver, VramInUseMeasurement
from daemon.drivers.linux_sysfs import LinuxSysfsDriver
from daemon.drivers.mock_driver import DEFAULT_GTT_TOTAL_BYTES, MockDriver
from daemon.drivers.procfs_vram import measure_vram_in_use_bytes, parse_kib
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
# Driver measurements: PM-safe procfs fdinfo + cached static total GTT
# ---------------------------------------------------------------------------


def _fdinfo_text(
    pci_id: str = DISCRETE_PCI_ID,
    client_id: str = "7",
    total_kib: int | None = None,
    memory_kib: int | None = None,
) -> str:
    """One synthetic DRM fdinfo block, shaped like the real kernel's."""
    lines = [
        "pos:\t0",
        "flags:\t02100002",
        "mnt_id:\t24",
        "ino:\t1234",
        "drm-driver:\tamdgpu",
        f"drm-pdev:\t{pci_id}",
        f"drm-client-id:\t{client_id}",
    ]
    if memory_kib is not None:
        lines.append(f"drm-memory-vram:\t{memory_kib} KiB")
    if total_kib is not None:
        lines.append(f"drm-total-vram:\t{total_kib} KiB")
    return "\n".join(lines) + "\n"


def _add_proc_fd(
    proc_root,
    pid: int,
    fd: int,
    *,
    target: str = "/dev/dri/renderD128",
    content: str | None = None,
):
    """Add one (pid, fd) to a synthetic /proc tree.

    The fd symlink is created even when no fdinfo block is written, which is
    how a mid-scan closed fd or an unreadable block shows up in practice.
    """
    fd_dir = pathlib.Path(proc_root) / str(pid) / "fd"
    fd_dir.mkdir(parents=True, exist_ok=True)
    link = fd_dir / str(fd)
    if link.is_symlink():
        link.unlink()
    link.symlink_to(target)
    if content is not None:
        fdinfo_dir = pathlib.Path(proc_root) / str(pid) / "fdinfo"
        fdinfo_dir.mkdir(parents=True, exist_ok=True)
        (fdinfo_dir / str(fd)).write_text(content)
    return link


def test_fdinfo_aggregation_sums_unique_clients_across_processes(tmp_path):
    """Multiple processes, multiple fds: each DRM client is counted once."""
    proc_root = tmp_path / "proc"
    # One client with two fds (render node + card node), larger value wins.
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=1000))
    _add_proc_fd(proc_root, 100, 4, content=_fdinfo_text(client_id="7", total_kib=1200))
    # A second client in another process, carrying only drm-memory-vram.
    _add_proc_fd(proc_root, 200, 9, content=_fdinfo_text(client_id="8", memory_kib=500))

    result = measure_vram_in_use_bytes(DISCRETE_PCI_ID, proc_root=proc_root)

    assert result.bytes == (1200 + 500) * 1024
    assert result.reason


def test_fdinfo_aggregation_ignores_other_devices_and_non_drm_fds(tmp_path):
    proc_root = tmp_path / "proc"
    # Another GPU of the same machine (the iGPU) and a non-DRM fd: neither
    # may contribute to the discrete card's total.
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(pci_id=IGPU_PCI_ID, client_id="1", total_kib=9999))
    _add_proc_fd(proc_root, 101, 4, target="/tmp/not-a-gpu", content="not drm at all\n")
    _add_proc_fd(proc_root, 102, 5, content=_fdinfo_text(client_id="2", total_kib=10))

    result = measure_vram_in_use_bytes(DISCRETE_PCI_ID, proc_root=proc_root)

    assert result.bytes == 10 * 1024, "the iGPU client must not be counted"


def test_fdinfo_aggregation_reports_a_missing_field_as_unknown_not_zero(tmp_path):
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7"))

    result = measure_vram_in_use_bytes(DISCRETE_PCI_ID, proc_root=proc_root)

    assert result.bytes is None, "a client with no VRAM field is unknown, never 0"
    assert "unknown" in result.reason
    assert "7" not in result.reason  # a client id is not a measurement


def test_fdinfo_aggregation_notes_an_unreadable_block_but_keeps_the_rest(tmp_path):
    proc_root = tmp_path / "proc"
    # fd 3 exists as a DRM fd but its fdinfo block is gone (closed mid-scan).
    _add_proc_fd(proc_root, 100, 3, content=None)
    _add_proc_fd(proc_root, 100, 4, content=_fdinfo_text(client_id="7", total_kib=42))

    result = measure_vram_in_use_bytes(DISCRETE_PCI_ID, proc_root=proc_root)

    assert result.bytes == 42 * 1024
    assert "unreadable" in result.reason


def test_fdinfo_aggregation_is_unknown_when_no_block_could_be_read(tmp_path):
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=None)

    result = measure_vram_in_use_bytes(DISCRETE_PCI_ID, proc_root=proc_root)

    assert result.bytes is None
    assert "could not be read" in result.reason


def test_fdinfo_aggregation_is_unknown_without_a_drm_pdev_field(tmp_path):
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content="drm-client-id:\t7\ndrm-total-vram:\t10 KiB\n")

    result = measure_vram_in_use_bytes(DISCRETE_PCI_ID, proc_root=proc_root)

    assert result.bytes is None, "clients cannot be attributed to a device, so this is unknown"
    assert "drm-pdev" in result.reason


def test_fdinfo_aggregation_is_unknown_when_proc_is_unreadable(tmp_path):
    result = measure_vram_in_use_bytes(DISCRETE_PCI_ID, proc_root=tmp_path / "no-such-proc")

    assert result.bytes is None
    assert "could not be listed" in result.reason


def test_fdinfo_aggregation_reports_zero_when_a_complete_scan_finds_no_client(tmp_path):
    proc_root = tmp_path / "proc"
    (proc_root / "100" / "fd").mkdir(parents=True)  # a process with no fds open
    (proc_root / "self").mkdir()  # non-numeric entry, must be skipped

    result = measure_vram_in_use_bytes(DISCRETE_PCI_ID, proc_root=proc_root)

    assert result.bytes == 0
    assert result.reason


def test_fdinfo_aggregation_reports_zero_when_only_another_device_is_open(tmp_path):
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(pci_id=IGPU_PCI_ID, client_id="1", total_kib=9999))

    result = measure_vram_in_use_bytes(DISCRETE_PCI_ID, proc_root=proc_root)

    assert result.bytes == 0, "another device's clients are not this card's resident VRAM"


#: An fdinfo block shaped like a ROCm/KFD client's: a live DRM fd whose
#: block carries no `drm-` fields at all. Verified on the target machine
#: against the running llama-server holding the R9700.
_ROCM_FDINFO_TEXT = "pos:\t0\nflags:\t02100002\nmnt_id:\t24\nino:\t1234\n"


def test_fdinfo_aggregation_is_complete_only_when_the_scan_missed_nothing(tmp_path):
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=1000))

    result = measure_vram_in_use_bytes(DISCRETE_PCI_ID, proc_root=proc_root)

    assert result.bytes == 1000 * 1024
    assert result.complete is True
    assert result.sources == ("procfs-drm-fdinfo",)


def test_fdinfo_aggregation_states_the_blind_spot_in_its_reason(tmp_path):
    """Even a complete scan is only a lower bound on device-wide VRAM, and
    the reason string (which the UI can show) has to say so."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=1000))

    reason = measure_vram_in_use_bytes(DISCRETE_PCI_ID, proc_root=proc_root).reason

    assert "lower bound" in reason
    assert "ROCm/KFD" in reason
    assert "scanout" in reason


def test_fdinfo_aggregation_is_incomplete_when_a_rocm_client_is_present(tmp_path):
    """A ROCm/KFD client holds a DRM fd but publishes no drm- fields, so it
    cannot be attributed or counted. It must make the scan incomplete rather
    than silently vanishing from the total."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=1000))
    _add_proc_fd(proc_root, 200, 5, content=_ROCM_FDINFO_TEXT)

    result = measure_vram_in_use_bytes(DISCRETE_PCI_ID, proc_root=proc_root)

    assert result.bytes == 1000 * 1024, "what can be attributed is still reported"
    assert result.complete is False
    assert "ROCm/KFD" in result.reason


def test_fdinfo_aggregation_is_unknown_when_only_a_rocm_client_is_open(tmp_path):
    """With nothing but unattributable clients open, reporting 0 would be a
    fabricated idle card: the answer is an honest unknown."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(pci_id=IGPU_PCI_ID, client_id="1", total_kib=1))
    _add_proc_fd(proc_root, 200, 5, content=_ROCM_FDINFO_TEXT)

    result = measure_vram_in_use_bytes(DISCRETE_PCI_ID, proc_root=proc_root)

    assert result.bytes is None
    assert result.complete is False
    assert "unknown" in result.reason


def test_an_unknown_measurement_can_never_claim_completeness():
    with pytest.raises(ValueError):
        VramInUseMeasurement(None, "nothing was readable", complete=True)


def test_parse_kib_rejects_garbage_and_negatives():
    assert parse_kib("4096 KiB") == 4096
    assert parse_kib("0 KiB") == 0
    assert parse_kib("") is None
    assert parse_kib("not-a-number KiB") is None
    assert parse_kib("-1 KiB") is None


def _tracking_driver(tmp_path, suspended=False):
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=suspended)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False)
    driver.list_gpus()
    return driver, sysfs_root


def _linux_driver(tmp_path, proc_root=None, suspended=False):
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=suspended)
    if proc_root is None:
        proc_root = tmp_path / "proc"
    pathlib.Path(proc_root).mkdir(parents=True, exist_ok=True)
    driver = LinuxSysfsDriver(
        sysfs_root=sysfs_root,
        require_root=False,
        proc_root=proc_root,
    )
    driver.list_gpus()
    return driver, sysfs_root


def test_linux_driver_measures_vram_from_procfs_not_sysfs(tmp_path):
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=2000))
    driver, sysfs_root = _linux_driver(tmp_path, proc_root=proc_root)
    device_dir = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID

    # The fake card's mem_info_vram_used says 2 GiB; the PM-safe measurement
    # must report the fdinfo total instead, and must not read that attribute.
    assert (device_dir / "mem_info_vram_used").exists()
    log: list = []
    AccessTrackingPath.install(log, sysfs_root)
    try:
        measurement = driver.measure_vram_in_use(DISCRETE_PCI_ID)
    finally:
        AccessTrackingPath.uninstall()

    assert measurement.bytes == 2000 * 1024
    assert measurement.reason
    reads = {path for kind, path in log if kind == "read"}
    assert not any("mem_info" in path for path in reads), reads


def test_linux_driver_reports_the_gtt_total_when_present(tmp_path):
    driver, sysfs_root = _linux_driver(tmp_path)
    device_dir = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID
    gtt_bytes = 16_600_000_000
    (device_dir / "mem_info_gtt_total").write_text(str(gtt_bytes) + "\n")

    assert driver.read_gtt_total_bytes(DISCRETE_PCI_ID) == gtt_bytes


def test_linux_driver_caches_the_static_gtt_total_after_one_read(tmp_path):
    """Total GTT cannot change while the machine is up, so it is read once."""
    driver, sysfs_root = _linux_driver(tmp_path)
    device_dir = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID
    gtt_bytes = 16_600_000_000
    (device_dir / "mem_info_gtt_total").write_text(str(gtt_bytes) + "\n")

    reads: list[str] = []
    real_read = driver._mem_info_bytes

    def counting_read(handle, attribute):
        reads.append(attribute)
        return real_read(handle, attribute)

    driver._mem_info_bytes = counting_read  # type: ignore[assignment]

    observed = [driver.read_gtt_total_bytes(DISCRETE_PCI_ID) for _ in range(5)]

    assert observed == [gtt_bytes] * 5
    assert reads == ["mem_info_gtt_total"], f"expected exactly one attribute read, got {reads}"


def test_linux_driver_retries_an_invalid_gtt_total_instead_of_caching_it(tmp_path):
    driver, sysfs_root = _linux_driver(tmp_path)
    device_dir = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID
    path = device_dir / "mem_info_gtt_total"

    path.write_text("0\n")
    assert driver.read_gtt_total_bytes(DISCRETE_PCI_ID) is None
    path.write_text("not a number\n")
    assert driver.read_gtt_total_bytes(DISCRETE_PCI_ID) is None
    path.write_text("16600000000\n")
    assert driver.read_gtt_total_bytes(DISCRETE_PCI_ID) == 16_600_000_000


def test_linux_driver_reports_none_not_zero_when_measurements_absent(tmp_path):
    driver, sysfs_root = _linux_driver(tmp_path)
    device_dir = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID
    # A card that exposes no mem_info_gtt_total must answer None (never a
    # fabricated 0, which would look like a safe idle card).
    path = device_dir / "mem_info_gtt_total"
    if path.exists():
        path.unlink()

    assert driver.read_gtt_total_bytes(DISCRETE_PCI_ID) is None
    # The iGPU in the fake tree has no mem_info_gtt_total at all.
    assert driver.read_gtt_total_bytes(IGPU_PCI_ID) is None

    # An empty proc tree is measured, and honestly reports nothing resident.
    measurement = driver.measure_vram_in_use(DISCRETE_PCI_ID)
    assert measurement.bytes == 0
    assert measurement.reason


def test_linux_driver_reads_no_sysfs_measurement_while_suspended(tmp_path):
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    driver, sysfs_root = _linux_driver(tmp_path, proc_root=proc_root, suspended=True)

    log: list = []
    AccessTrackingPath.install(log, sysfs_root)
    try:
        handle = driver._handles[DISCRETE_PCI_ID]
        handle.device_dir = AccessTrackingPath(str(handle.device_dir))
        gtt = driver.read_gtt_total_bytes(DISCRETE_PCI_ID)
        vram = driver.measure_vram_in_use(DISCRETE_PCI_ID)
    finally:
        AccessTrackingPath.uninstall()

    # A suspended card's PM-referencing attributes are never read, so the
    # static GTT stays unknown until the card is next awake.
    assert gtt is None
    assert vram.bytes == 0 and vram.reason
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
    measurement = driver.measure_vram_in_use(gpu)
    assert measurement.bytes is not None and measurement.bytes > 0
    assert measurement.reason

    driver.set_test_vram_used_mb(gpu, 17.7 * 1024)
    assert driver.measure_vram_in_use(gpu).bytes == int((17.7 * 1024) * 1024 * 1024)


def test_base_driver_without_a_pm_safe_source_reports_unknown_with_a_reason():
    """A backend with no PM-safe VRAM measurement (e.g. ADLX) must say so
    rather than invent a value: unknown plus a reason, never 0."""

    class _NoMeasurementDriver(MockDriver):
        pass

    driver = _NoMeasurementDriver(num_gpus=1, seed=6)
    gpu = driver.list_gpus()[0].id
    measurement = BaseDriver.measure_vram_in_use(driver, gpu)

    assert measurement.bytes is None
    assert "PM-safe" in measurement.reason and gpu in measurement.reason


# ---------------------------------------------------------------------------
# The guard's poll path must stay off every PM-referencing source
# ---------------------------------------------------------------------------


_PM_REFERENCING_METHODS = (
    "read_telemetry",
    "get_state",
    "get_limits",
    "read_vram_in_use_bytes",
    "read_mem_info",
    "read_hwmon",
)

#: Every driver method the guard's poll path is allowed to call: two
#: PM-safe reads, the cached static total GTT, and the single hold write.
_GUARD_POLL_ALLOWED = {
    "is_awake",
    "measure_vram_in_use",
    "read_gtt_total_bytes",
    "set_pm_hold",
}


class _RecordingDriver:
    """Wrap a driver and record every method the watchdog calls on it."""

    def __init__(self, inner):
        self._inner = inner
        self.calls: list[str] = []

    def __getattr__(self, name: str):
        attribute = getattr(self._inner, name)
        if not callable(attribute):
            return attribute

        def record(*args, **kwargs):
            self.calls.append(name)
            return attribute(*args, **kwargs)

        return record


def _guard_watchdog(
    driver, tmp_path, gpu: str, clock, notifier, margin: float = 0.90, confirm_s: int = 0
):
    return Watchdog(
        driver,
        DaemonState(str(tmp_path / "state")),
        notifier,
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        guard_config=_guard_config(margin=margin, confirm_s=confirm_s),
    )


@pytest.mark.asyncio
async def test_guard_poll_path_calls_no_pm_referencing_driver_method(tmp_path):
    """The regression test for the pin: the guard's poll path must use the
    PM-safe VRAM measurement and the cached GTT only, and must never reach
    for a method that reads sensors or `mem_info_*` (docs/SAFETY.md S2/S7)."""
    clock = _FakeClock()
    inner = MockDriver(num_gpus=1, now_fn=clock, seed=31)
    gpu = inner.list_gpus()[0].id
    inner.set_test_load_override(gpu, 60.0)  # keep the card active
    inner.set_test_vram_used_mb(gpu, 17.7 * 1024)
    driver = _RecordingDriver(inner)
    notifier = _Notifier()
    watchdog = _guard_watchdog(driver, tmp_path, gpu, clock, notifier)

    for _ in range(5):
        clock.advance(1.0)
        await watchdog._check_evict_guard(gpu)

    assert inner._model(gpu).pm_hold is True, "the fdinfo-driven value must engage the hold"
    assert set(driver.calls) <= _GUARD_POLL_ALLOWED, driver.calls
    assert driver.calls.count("is_awake") == 5
    assert driver.calls.count("measure_vram_in_use") == 5
    assert driver.calls.count("set_pm_hold") == 1
    forbidden = [name for name in driver.calls if name in _PM_REFERENCING_METHODS]
    assert not forbidden, f"the guard polled a PM-referencing source: {forbidden}"
    assert not [name for name in driver.calls if "mem_info" in name or "hwmon" in name]
    assert not [name for name in driver.calls if "pp_od" in name or "gpu_busy" in name]


@pytest.mark.asyncio
async def test_linux_guard_poll_reads_no_mem_info_hwmon_pp_or_busy_sysfs(tmp_path):
    """End to end on the fake sysfs tree: many guard polls may read the
    PM-safe files, and the static GTT exactly once, and nothing else."""
    proc_root = tmp_path / "proc"
    # 15,000,000 KiB is comfortably above 90 percent of the fake card's GTT.
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=15_000_000))
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, proc_root=proc_root)
    driver.list_gpus()

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = _guard_watchdog(driver, tmp_path, DISCRETE_PCI_ID, clock, notifier)

    log: list = []
    AccessTrackingPath.install(log, sysfs_root)
    try:
        handle = driver._handles[DISCRETE_PCI_ID]
        handle.device_dir = AccessTrackingPath(str(handle.device_dir))
        for _ in range(5):
            clock.advance(1.0)
            await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    finally:
        AccessTrackingPath.uninstall()

    reads = [path for kind, path in log if kind == "read"]
    # The only PM-referencing file touched at all is the static GTT, and
    # exactly once: every later poll is served from the cache.
    gtt_path = f"bus/pci/devices/{DISCRETE_PCI_ID}/mem_info_gtt_total"
    offending = [
        path
        for path in reads
        if ("mem_info" in path or "hwmon" in path or "pp_od" in path or "gpu_busy" in path)
        and path != gtt_path
    ]
    assert offending == [], f"PM-referencing sysfs reads on the poll path: {offending}"
    assert reads.count(gtt_path) == 1, f"the static GTT must be read once, got: {reads}"
    assert not [p for p in reads if "mem_info_vram_used" in p], reads
    assert driver._gtt_total_cache, "the static GTT must be cached after the first read"
    assert watchdog._guard_held[DISCRETE_PCI_ID] is True
    assert any("holding" in message for message in notifier.messages())


@pytest.mark.asyncio
async def test_guard_releases_a_held_card_when_the_client_exits(tmp_path):
    """A hold must not outlive the client that caused it: once the process
    holding the large model is gone, the fdinfo scan reports a complete zero
    and the hold is dropped (otherwise the card would stay pinned awake)."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=15_000_000))
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, proc_root=proc_root)
    driver.list_gpus()

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = _guard_watchdog(driver, tmp_path, DISCRETE_PCI_ID, clock, notifier)

    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog._guard_held[DISCRETE_PCI_ID] is True
    assert driver.get_state(DISCRETE_PCI_ID).runtime_pm.control == "on"

    shutil.rmtree(proc_root / "100")  # the model's process exits

    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog._guard_held[DISCRETE_PCI_ID] is False
    assert driver.get_state(DISCRETE_PCI_ID).runtime_pm.control == "auto"


@pytest.mark.asyncio
async def test_linux_guard_hysteresis_is_driven_by_the_fdinfo_value(tmp_path):
    """Hold above the margin, keep it through the hysteresis band, release
    below the release threshold, all driven by the fdinfo measurement."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=15_000_000))
    fdinfo_path = proc_root / "100" / "fdinfo" / "3"
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, proc_root=proc_root)
    driver.list_gpus()

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = _guard_watchdog(driver, tmp_path, DISCRETE_PCI_ID, clock, notifier)

    # Engage: 15,000,000 KiB is above 90 percent of the fake card's GTT.
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog._guard_held[DISCRETE_PCI_ID] is True

    # Inside the hysteresis band (above release, below engage): keep holding.
    release_kib = int(HAZARD_GTT_BYTES * 0.90 * 0.80 / 1024)
    fdinfo_path.write_text(_fdinfo_text(client_id="7", total_kib=release_kib + 1000))
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog._guard_held[DISCRETE_PCI_ID] is True, "a hold must survive the band"

    # At or below the release threshold: drop the hold.
    fdinfo_path.write_text(_fdinfo_text(client_id="7", total_kib=release_kib - 1))
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog._guard_held[DISCRETE_PCI_ID] is False
    assert any("released the hold" in message for message in notifier.messages())


@pytest.mark.asyncio
async def test_guard_never_releases_a_hold_on_an_incomplete_measurement(tmp_path):
    """The PM-safe source under-measures (it cannot see a ROCm/KFD client),
    so a measurement it knows to be incomplete is a lower bound. A lower
    bound may not drop a hold: the card would be let go to sleep on a number
    that is known to be too small, which is the freeze hazard itself."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=15_000_000))
    fdinfo_path = proc_root / "100" / "fdinfo" / "3"
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, proc_root=proc_root)
    driver.list_gpus()

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = _guard_watchdog(driver, tmp_path, DISCRETE_PCI_ID, clock, notifier)

    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog._guard_held[DISCRETE_PCI_ID] is True

    # The counted client shrinks to nothing, but a ROCm/KFD client appears:
    # its VRAM is invisible, so the low total is only a lower bound.
    fdinfo_path.write_text(_fdinfo_text(client_id="7", total_kib=10))
    _add_proc_fd(proc_root, 200, 5, content=_ROCM_FDINFO_TEXT)
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)

    assert watchdog._guard_held[DISCRETE_PCI_ID] is True, "a lower bound must not release"
    assert driver.get_state(DISCRETE_PCI_ID).runtime_pm.control == "on"
    assert any("lower bound" in message for message in notifier.messages())

    # The invisible client exits: now the scan is complete and may release.
    shutil.rmtree(proc_root / "200")
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)

    assert watchdog._guard_held[DISCRETE_PCI_ID] is False
    assert driver.get_state(DISCRETE_PCI_ID).runtime_pm.control == "auto"


@pytest.mark.asyncio
async def test_guard_still_engages_on_an_incomplete_measurement(tmp_path):
    """The asymmetry that makes the lower bound usable: engaging on one is
    safe (the truth is at least this large), so an incomplete measurement
    that is already over the threshold still takes the hold."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=15_000_000))
    _add_proc_fd(proc_root, 200, 5, content=_ROCM_FDINFO_TEXT)
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, proc_root=proc_root)
    driver.list_gpus()

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = _guard_watchdog(driver, tmp_path, DISCRETE_PCI_ID, clock, notifier)

    await watchdog._check_evict_guard(DISCRETE_PCI_ID)

    assert watchdog._guard_held[DISCRETE_PCI_ID] is True
    assert driver.get_state(DISCRETE_PCI_ID).runtime_pm.control == "on"
    assert any("lower-bound" in message for message in notifier.messages())


@pytest.mark.asyncio
async def test_guard_status_exposes_the_sources_and_the_coverage(tmp_path):
    """An honest measurement says what it was built from and whether it
    covered the whole device, so the UI can show the blind spot with it."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=1000))
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, proc_root=proc_root)
    driver.list_gpus()

    clock = _FakeClock()
    watchdog = _guard_watchdog(driver, tmp_path, DISCRETE_PCI_ID, clock, _Notifier())
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)

    entry = watchdog.guard_status()["gpus"][DISCRETE_PCI_ID]
    assert entry["vram_sources"] == ["procfs-drm-fdinfo"]
    assert entry["vram_coverage_complete"] is True
    assert "lower bound" in entry["vram_reason"]
    assert "ROCm/KFD" in entry["vram_reason"]

    # A ROCm/KFD client turns up: the coverage flag says partial.
    _add_proc_fd(proc_root, 200, 5, content=_ROCM_FDINFO_TEXT)
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog.guard_status()["gpus"][DISCRETE_PCI_ID]["vram_coverage_complete"] is False


# ---------------------------------------------------------------------------
# The opt-in, off-by-default coverage confirm
# ---------------------------------------------------------------------------


class _PartialVramDriver(MockDriver):
    """A mock whose PM-safe measurement under-reports and knows it, the way
    the real fdinfo source does when a ROCm/KFD client is resident."""

    def measure_vram_in_use(self, gpu: str) -> VramInUseMeasurement:
        return VramInUseMeasurement(
            1024,
            "one visible client; a ROCm/KFD client is open and cannot be counted",
            sources=("procfs-drm-fdinfo",),
            complete=False,
        )


@pytest.mark.asyncio
async def test_the_confirm_is_off_by_default_and_never_reads_the_device(tmp_path):
    """The default must keep the card able to sleep: with no confirm
    configured the guard never touches mem_info_vram_used at all."""
    clock = _FakeClock()
    inner = MockDriver(num_gpus=1, now_fn=clock, seed=41)
    gpu = inner.list_gpus()[0].id
    inner.set_test_load_override(gpu, 60.0)
    inner.set_test_vram_used_mb(gpu, 17.7 * 1024)
    driver = _RecordingDriver(inner)
    watchdog = _guard_watchdog(driver, tmp_path, gpu, clock, _Notifier())
    assert watchdog._guard.evict_guard_confirm_s == 0

    for _ in range(5):
        clock.advance(60.0)
        await watchdog._check_evict_guard(gpu)

    assert "read_vram_in_use_confirm_bytes" not in driver.calls
    assert set(driver.calls) <= _GUARD_POLL_ALLOWED, driver.calls


@pytest.mark.asyncio
async def test_the_confirm_runs_at_most_once_per_configured_interval(tmp_path):
    clock = _FakeClock()
    inner = MockDriver(num_gpus=1, now_fn=clock, seed=42)
    gpu = inner.list_gpus()[0].id
    inner.set_test_load_override(gpu, 60.0)
    inner.set_test_vram_used_mb(gpu, 1.0 * 1024)
    driver = _RecordingDriver(inner)
    watchdog = _guard_watchdog(
        driver, tmp_path, gpu, clock, _Notifier(), confirm_s=60
    )

    # Ten polls one second apart: one confirm, not ten.
    for _ in range(10):
        clock.advance(1.0)
        await watchdog._check_evict_guard(gpu)
    assert driver.calls.count("read_vram_in_use_confirm_bytes") == 1

    # Past the interval: exactly one more.
    clock.advance(61.0)
    await watchdog._check_evict_guard(gpu)
    assert driver.calls.count("read_vram_in_use_confirm_bytes") == 2


@pytest.mark.asyncio
async def test_the_confirm_restores_coverage_and_lets_the_guard_act(tmp_path):
    """What the confirm buys: a partial lower bound that could never release
    a hold becomes a complete, device-wide measurement that can."""
    clock = _FakeClock()
    driver = _PartialVramDriver(num_gpus=1, now_fn=clock, seed=43)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)
    driver.set_test_vram_used_mb(gpu, 1.0 * 1024)  # the device-wide truth

    notifier = _Notifier()
    watchdog = _guard_watchdog(driver, tmp_path, gpu, clock, notifier, confirm_s=60)
    watchdog._guard_held[gpu] = True

    # Without a confirm yet due, the partial measurement cannot release.
    watchdog._guard_last_confirm_ts[gpu] = clock.t
    clock.advance(1.0)
    await watchdog._check_evict_guard(gpu)
    assert watchdog._guard_held[gpu] is True
    assert watchdog.guard_status()["gpus"][gpu]["vram_coverage_complete"] is False

    # Once the interval is up the confirm runs and the hold can be dropped.
    clock.advance(120.0)
    await watchdog._check_evict_guard(gpu)
    assert watchdog._guard_held[gpu] is False
    entry = watchdog.guard_status()["gpus"][gpu]
    assert entry["vram_coverage_complete"] is True
    assert entry["vram_sources"] == ["procfs-drm-fdinfo", "sysfs-mem_info_vram_used"]
    assert "mem_info_vram_used" in entry["vram_reason"]


@pytest.mark.asyncio
async def test_the_confirm_never_runs_on_a_suspended_card(tmp_path):
    """The confirm is awake-only: it may cost the card its next sleep, but
    it may never be the thing that wakes it (docs/SAFETY.md S2)."""
    clock = _FakeClock()
    inner = MockDriver(num_gpus=1, now_fn=clock, seed=44)
    gpu = inner.list_gpus()[0].id
    inner.set_test_load_override(gpu, 0.0)
    for _ in range(50):
        clock.advance(1.0)
        inner.read_telemetry(gpu)
    assert inner.is_awake(gpu) is False

    driver = _RecordingDriver(inner)
    watchdog = _guard_watchdog(driver, tmp_path, gpu, clock, _Notifier(), confirm_s=60)

    for _ in range(3):
        clock.advance(120.0)
        await watchdog._check_evict_guard(gpu)

    assert "read_vram_in_use_confirm_bytes" not in driver.calls
    assert "measure_vram_in_use" not in driver.calls


def test_linux_driver_confirm_reads_mem_info_vram_used_only_while_awake(tmp_path):
    """The confirm is the one deliberately PM-referencing read the guard
    owns: it reads mem_info_vram_used on an awake card and answers None
    (never a fabricated 0) on a suspended one."""
    driver, sysfs_root = _linux_driver(tmp_path)
    device_dir = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID
    device_dir.joinpath("mem_info_vram_used").write_text(str(3 * GIB) + "\n")

    assert driver.read_vram_in_use_confirm_bytes(DISCRETE_PCI_ID) == 3 * GIB

    asleep, _ = _linux_driver(tmp_path / "asleep", suspended=True)
    assert asleep.read_vram_in_use_confirm_bytes(DISCRETE_PCI_ID) is None


@pytest.mark.asyncio
async def test_guard_reports_unknown_and_never_engages_without_a_safe_source(tmp_path):
    """No PM-safe source (here: an unlistable /proc) means an honest unknown
    with a reason: no new hold, no exception, and any existing hold kept."""
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    device_dir = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID
    (device_dir / "mem_info_gtt_total").write_text("16600000000\n")

    class _UnavailableVramDriver(LinuxSysfsDriver):
        def measure_vram_in_use(self, gpu):
            return VramInUseMeasurement(None, "the process table is not readable here")

    driver = _UnavailableVramDriver(
        sysfs_root=sysfs_root, require_root=False, proc_root=tmp_path / "no-such-proc"
    )
    driver.list_gpus()

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = _guard_watchdog(driver, tmp_path, DISCRETE_PCI_ID, clock, notifier)
    # A stale high reading from an earlier, honest measurement must not be
    # reused to engage a fresh hold while the source is unavailable.
    watchdog._guard_last_vram[DISCRETE_PCI_ID] = HAZARD_VRAM_BYTES
    watchdog._guard_last_gtt[DISCRETE_PCI_ID] = HAZARD_GTT_BYTES

    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)

    assert watchdog._guard_held[DISCRETE_PCI_ID] is False
    assert driver.get_state(DISCRETE_PCI_ID).runtime_pm.control == "auto"
    unknown_logs = [m for m in notifier.messages() if "unknown" in m]
    assert len(unknown_logs) == 1, f"one report per distinct reason, not one per poll: {unknown_logs}"
    assert "process table is not readable" in unknown_logs[0]
    assert "no new hold" in unknown_logs[0]

    # A hold taken before the source went away is kept, never silently dropped.
    watchdog._guard_held[DISCRETE_PCI_ID] = True
    watchdog._guard_unknown_reason[DISCRETE_PCI_ID] = None
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog._guard_held[DISCRETE_PCI_ID] is True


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


def test_validate_config_defaults_the_confirm_to_off():
    """The coverage confirm reads mem_info_vram_used, which re-arms the
    card's autosuspend timer, so it must be opt-in: the default is no
    confirm at all, and the card keeps its measured ability to sleep."""
    assert validate_daemon_config({}).evict_guard_confirm_s == 0


def test_validate_config_accepts_a_confirm_at_or_above_the_minimum():
    assert validate_daemon_config({"EVICT_GUARD_CONFIRM_S": "60"}).evict_guard_confirm_s == 60
    assert validate_daemon_config({"EVICT_GUARD_CONFIRM_S": "300"}).evict_guard_confirm_s == 300
    explicit_off = validate_daemon_config({"EVICT_GUARD_CONFIRM_S": "0"})
    assert explicit_off.evict_guard_confirm_s == 0
    assert explicit_off.problems == ()


@pytest.mark.parametrize("raw", ["30", "-1", "abc", "60.0"])
def test_validate_config_rejects_a_confirm_that_would_stop_the_card_sleeping(raw):
    config = validate_daemon_config({"EVICT_GUARD_CONFIRM_S": raw})
    assert config.problems
    assert config.evict_guard_confirm_s == 0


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


def _guard_config(
    enabled: bool = True, margin: float = 0.90, confirm_s: int = 0
) -> DaemonConfig:
    return DaemonConfig(
        evict_guard=enabled, evict_guard_margin=margin, evict_guard_confirm_s=confirm_s
    )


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
    real_vram = driver.measure_vram_in_use
    real_gtt = driver.read_gtt_total_bytes

    def counting_vram(g):
        reads["vram"] += 1
        return real_vram(g)

    def counting_gtt(g):
        reads["gtt"] += 1
        return real_gtt(g)

    driver.measure_vram_in_use = counting_vram  # type: ignore[assignment]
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

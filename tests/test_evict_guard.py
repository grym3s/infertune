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
from daemon.drivers.procfs_vram import (
    BLIND_SPOT_NOTE,
    GAP_UNATTRIBUTABLE_FD,
    measure_vram_in_use_bytes,
    parse_kib,
)
from daemon.state import DaemonState
from daemon import handover
from daemon.watchdog import GUARD_CONFIRM_INTERVAL_S, Watchdog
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


def _add_drm_node(drm_class_root, node: str, pci_addr: str):
    """Add `<drm_class_root>/<node>/device -> .../<pci_addr>`, the symlink the
    scan `readlink()`s to find out which card a `/dev/dri/<node>` fd is on."""
    drm_class_root = pathlib.Path(drm_class_root)
    device_dir = drm_class_root.parent / "devices" / pci_addr
    device_dir.mkdir(parents=True, exist_ok=True)
    node_dir = drm_class_root / node
    node_dir.mkdir(parents=True, exist_ok=True)
    link = node_dir / "device"
    if link.is_symlink():
        link.unlink()
    link.symlink_to(device_dir)
    return drm_class_root


def _measure(proc_root, *, pci_addr: str = DISCRETE_PCI_ID, drm_class_root=None):
    """Run the PM-safe scan over a synthetic `/proc`.

    `drm_class_root` defaults to a tree that does not exist, so no DRM node
    resolves to a PCI address and every DRM fd is treated as one that could
    be this device's. That is the conservative reading, and the one the
    aggregation tests below are about; the tests that are specifically about
    device scoping build a tree with `_add_drm_node` and pass it.
    """
    if drm_class_root is None:
        drm_class_root = pathlib.Path(proc_root).parent / "no-such-drm-class"
    return measure_vram_in_use_bytes(
        pci_addr, proc_root=proc_root, drm_class_root=drm_class_root
    )


def test_fdinfo_aggregation_sums_unique_clients_across_processes(tmp_path):
    """Multiple processes, multiple fds: each DRM client is counted once."""
    proc_root = tmp_path / "proc"
    # One client with two fds (render node + card node), larger value wins.
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=1000))
    _add_proc_fd(proc_root, 100, 4, content=_fdinfo_text(client_id="7", total_kib=1200))
    # A second client in another process, carrying only drm-memory-vram.
    _add_proc_fd(proc_root, 200, 9, content=_fdinfo_text(client_id="8", memory_kib=500))

    result = _measure(proc_root)

    assert result.bytes == (1200 + 500) * 1024
    assert result.reason


def test_fdinfo_aggregation_ignores_other_devices_and_non_drm_fds(tmp_path):
    proc_root = tmp_path / "proc"
    # Another GPU of the same machine (the iGPU) and a non-DRM fd: neither
    # may contribute to the discrete card's total.
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(pci_id=IGPU_PCI_ID, client_id="1", total_kib=9999))
    _add_proc_fd(proc_root, 101, 4, target="/tmp/not-a-gpu", content="not drm at all\n")
    _add_proc_fd(proc_root, 102, 5, content=_fdinfo_text(client_id="2", total_kib=10))

    result = _measure(proc_root)

    assert result.bytes == 10 * 1024, "the iGPU client must not be counted"


def test_fdinfo_aggregation_reports_a_missing_field_as_unknown_not_zero(tmp_path):
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7"))

    result = _measure(proc_root)

    assert result.bytes is None, "a client with no VRAM field is unknown, never 0"
    assert "unknown" in result.reason
    assert "7" not in result.reason  # a client id is not a measurement


def test_fdinfo_aggregation_notes_an_unreadable_block_but_keeps_the_rest(tmp_path):
    proc_root = tmp_path / "proc"
    # fd 3 exists as a DRM fd but its fdinfo block is gone (closed mid-scan).
    _add_proc_fd(proc_root, 100, 3, content=None)
    _add_proc_fd(proc_root, 100, 4, content=_fdinfo_text(client_id="7", total_kib=42))

    result = _measure(proc_root)

    assert result.bytes == 42 * 1024
    assert "unreadable" in result.reason


def test_fdinfo_aggregation_is_unknown_when_no_block_could_be_read(tmp_path):
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=None)

    result = _measure(proc_root)

    assert result.bytes is None
    assert "could not be read" in result.reason


def test_fdinfo_aggregation_is_unknown_without_a_drm_pdev_field(tmp_path):
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content="drm-client-id:\t7\ndrm-total-vram:\t10 KiB\n")

    result = _measure(proc_root)

    assert result.bytes is None, "clients cannot be attributed to a device, so this is unknown"
    assert "drm-pdev" in result.reason


def test_fdinfo_aggregation_is_unknown_when_proc_is_unreadable(tmp_path):
    result = _measure(tmp_path / "no-such-proc")

    assert result.bytes is None
    assert "could not be listed" in result.reason


def test_fdinfo_aggregation_reports_zero_when_a_complete_scan_finds_no_client(tmp_path):
    proc_root = tmp_path / "proc"
    (proc_root / "100" / "fd").mkdir(parents=True)  # a process with no fds open
    (proc_root / "self").mkdir()  # non-numeric entry, must be skipped

    result = _measure(proc_root)

    assert result.bytes == 0
    assert result.reason


def test_fdinfo_aggregation_reports_zero_when_only_another_device_is_open(tmp_path):
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(pci_id=IGPU_PCI_ID, client_id="1", total_kib=9999))

    result = _measure(proc_root)

    assert result.bytes == 0, "another device's clients are not this card's resident VRAM"


#: An fdinfo block shaped like a ROCm/KFD client's: a live DRM fd whose
#: block carries no `drm-` fields at all. Verified on the target machine
#: against the running llama-server holding the R9700.
_ROCM_FDINFO_TEXT = "pos:\t0\nflags:\t02100002\nmnt_id:\t24\nino:\t1234\n"


def test_fdinfo_aggregation_is_complete_only_when_the_scan_missed_nothing(tmp_path):
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=1000))

    result = _measure(proc_root)

    assert result.bytes == 1000 * 1024
    assert result.complete is True
    assert result.gaps == ()


def test_the_blind_spot_note_is_a_constant_and_not_in_any_reason(tmp_path):
    """Even a complete scan is only a lower bound on device-wide VRAM, and a
    UI showing the number must show that. It is a compile-time constant the
    client holds itself, not prose re-sent with every measurement: it is the
    same words every time, and embedding it made the note present in one
    branch's reason and absent from the two that return a complete zero."""
    proc_root = tmp_path / "proc"
    (proc_root / "100" / "fd").mkdir(parents=True)
    empty = _measure(proc_root).reason
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=1000))
    with_client = _measure(proc_root).reason

    assert "lower bound" in BLIND_SPOT_NOTE
    assert "ROCm/KFD" in BLIND_SPOT_NOTE
    assert "scanout" in BLIND_SPOT_NOTE
    for reason in (empty, with_client):
        assert BLIND_SPOT_NOTE not in reason
        assert "lower bound" not in reason


def test_fdinfo_aggregation_is_incomplete_when_a_rocm_client_is_present(tmp_path):
    """A ROCm/KFD client holds a DRM fd but publishes no drm- fields, so it
    cannot be attributed or counted. It must make the scan incomplete rather
    than silently vanishing from the total."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=1000))
    _add_proc_fd(proc_root, 200, 5, content=_ROCM_FDINFO_TEXT)

    result = _measure(proc_root)

    assert result.bytes == 1000 * 1024, "what can be attributed is still reported"
    assert result.complete is False
    assert "ROCm/KFD" in result.reason


def test_fdinfo_aggregation_is_unknown_when_only_a_rocm_client_is_open(tmp_path):
    """With nothing but unattributable clients open, reporting 0 would be a
    fabricated idle card: the answer is an honest unknown."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(pci_id=IGPU_PCI_ID, client_id="1", total_kib=1))
    _add_proc_fd(proc_root, 200, 5, content=_ROCM_FDINFO_TEXT)

    result = _measure(proc_root)

    assert result.bytes is None
    assert result.complete is False
    assert "unknown" in result.reason


def test_an_unknown_measurement_can_never_claim_completeness():
    with pytest.raises(ValueError):
        VramInUseMeasurement(None, "nothing was readable", complete=True)


def test_a_complete_measurement_can_never_carry_a_gap():
    with pytest.raises(ValueError):
        VramInUseMeasurement(0, "nothing is resident", complete=True, gaps=("unattributable-fd",))


def test_a_device_wide_figure_is_only_carried_when_it_is_smaller():
    """`device_wide_bytes` means "the published value is an upper bound on this
    figure", so it is only ever set below that value. A figure that is not
    below it is a programming error, not a measurement."""
    with pytest.raises(ValueError):
        VramInUseMeasurement(1024, "a per-client sum", device_wide_bytes=1024)
    with pytest.raises(ValueError):
        VramInUseMeasurement(1024, "a per-client sum", device_wide_bytes=4096)
    with pytest.raises(ValueError):
        VramInUseMeasurement(1024, "a per-client sum", device_wide_bytes=-1)
    with pytest.raises(ValueError):
        VramInUseMeasurement(None, "nothing was readable", device_wide_bytes=0)


def test_a_complete_measurement_can_never_carry_a_smaller_device_wide_figure():
    """A complete measurement IS the device-wide figure, so a smaller one
    beside it would be a contradiction, not extra information."""
    with pytest.raises(ValueError):
        VramInUseMeasurement(
            2048, "the device-wide figure", complete=True, device_wide_bytes=1024
        )


def test_an_unattributable_fd_of_another_card_is_not_this_cards_gap(tmp_path):
    """The forever-hold this rule reintroduced, at its source. A compositor
    holds a DRM fd of the iGPU for the life of the session, and on some
    drivers that fd's fdinfo carries no usable drm- attribution at all. It
    must not make THIS card's measurement incomplete: that measurement is
    what a hold is released on, so an unrelated process's fd would otherwise
    pin this card awake until the session ended."""
    proc_root = tmp_path / "proc"
    drm = _add_drm_node(tmp_path / "drm", "renderD129", IGPU_PCI_ID)
    _add_drm_node(drm, "renderD128", DISCRETE_PCI_ID)
    _add_proc_fd(proc_root, 100, 3, target="/dev/dri/renderD129", content=_ROCM_FDINFO_TEXT)
    _add_proc_fd(
        proc_root, 200, 4, target="/dev/dri/renderD128",
        content=_fdinfo_text(client_id="7", total_kib=1000),
    )

    result = _measure(proc_root, drm_class_root=drm)

    assert result.bytes == 1000 * 1024
    assert result.complete is True, "another card's unattributable fd is not this card's gap"
    assert result.gaps == ()


def test_an_unattributable_fd_of_this_card_is_this_cards_gap(tmp_path):
    """The same fd on this card's node is the ROCm/KFD case, and stays one."""
    proc_root = tmp_path / "proc"
    drm = _add_drm_node(tmp_path / "drm", "renderD128", DISCRETE_PCI_ID)
    _add_proc_fd(proc_root, 100, 3, target="/dev/dri/renderD128", content=_ROCM_FDINFO_TEXT)

    result = _measure(proc_root, drm_class_root=drm)

    assert result.bytes is None
    assert result.complete is False
    assert result.gaps == (GAP_UNATTRIBUTABLE_FD,)


def test_an_fd_naming_another_device_is_discarded_even_without_a_client_id(tmp_path):
    """A block that carries drm-pdev for another card but no drm-client-id
    named its device: it is that card's fd, and not this card's gap, whatever
    the node resolution says."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(
        proc_root, 100, 3,
        content=f"drm-pdev:\t{IGPU_PCI_ID}\ndrm-total-vram:\t9999 KiB\n",
    )
    _add_proc_fd(proc_root, 200, 4, content=_fdinfo_text(client_id="7", total_kib=1000))

    result = _measure(proc_root)

    assert result.bytes == 1000 * 1024
    assert result.complete is True


def test_an_unresolvable_node_is_treated_as_possibly_this_cards(tmp_path):
    """Resolution is best effort, and its failure may only ever be read the
    conservative way: an fd whose node cannot be resolved could be this
    card's, so it makes the scan incomplete rather than being discarded."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, target="/dev/dri/renderD200", content=_ROCM_FDINFO_TEXT)

    result = _measure(proc_root, drm_class_root=tmp_path / "empty-drm-class")

    assert result.complete is False
    assert result.gaps == (GAP_UNATTRIBUTABLE_FD,)


def test_no_drm_fd_found_is_not_reported_as_every_fd_being_unreadable(tmp_path):
    """With an unreadable process fd directory and no DRM fd found at all,
    the scan is unknown, but it may not say that the fdinfo of every DRM fd
    it found was unreadable: it found none."""
    proc_root = tmp_path / "proc"
    # An fd directory that cannot be listed, which on a real machine is a
    # `hidepid=` mount or a process owned by another user.
    (proc_root / "100").mkdir(parents=True)
    (proc_root / "100" / "fd").write_text("not a directory\n")

    result = _measure(proc_root)

    assert result.bytes is None
    assert "every DRM fd" not in result.reason
    assert "fd director(ies) were unreadable" in result.reason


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


def _guard_watchdog(driver, tmp_path, gpu: str, clock, notifier, margin: float = 0.90):
    return Watchdog(
        driver,
        DaemonState(str(tmp_path / "state")),
        notifier,
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        guard_config=_guard_config(margin=margin),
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
    assert watchdog._guard_state[DISCRETE_PCI_ID].held is True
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
    assert watchdog._guard_state[DISCRETE_PCI_ID].held is True
    assert driver.get_state(DISCRETE_PCI_ID).runtime_pm.control == "on"

    shutil.rmtree(proc_root / "100")  # the model's process exits

    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog._guard_state[DISCRETE_PCI_ID].held is False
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
    assert watchdog._guard_state[DISCRETE_PCI_ID].held is True

    # Inside the hysteresis band (above release, below engage): keep holding.
    release_kib = int(HAZARD_GTT_BYTES * 0.90 * 0.80 / 1024)
    fdinfo_path.write_text(_fdinfo_text(client_id="7", total_kib=release_kib + 1000))
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog._guard_state[DISCRETE_PCI_ID].held is True, "a hold must survive the band"

    # At or below the release threshold: drop the hold.
    fdinfo_path.write_text(_fdinfo_text(client_id="7", total_kib=release_kib - 1))
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog._guard_state[DISCRETE_PCI_ID].held is False
    assert any("released the hold" in message for message in notifier.messages())


@pytest.mark.asyncio
async def test_guard_never_releases_a_hold_on_an_unconfirmed_lower_bound(tmp_path):
    """The PM-safe source under-measures (it cannot see a ROCm/KFD client),
    so a measurement it knows to be incomplete is a lower bound. A lower
    bound may not drop a hold: the card would be let go to sleep on a number
    that is known to be too small, which is the freeze hazard itself. Here
    the card exposes no mem_info_vram_used, so no confirm can resolve it."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=15_000_000))
    fdinfo_path = proc_root / "100" / "fdinfo" / "3"
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    (sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "mem_info_vram_used").unlink()
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, proc_root=proc_root)
    driver.list_gpus()

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = _guard_watchdog(driver, tmp_path, DISCRETE_PCI_ID, clock, notifier)

    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog._guard_state[DISCRETE_PCI_ID].held is True

    # The counted client shrinks to nothing, but a ROCm/KFD client appears:
    # its VRAM is invisible, so the low total is only a lower bound.
    fdinfo_path.write_text(_fdinfo_text(client_id="7", total_kib=10))
    _add_proc_fd(proc_root, 200, 5, content=_ROCM_FDINFO_TEXT)
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)

    assert watchdog._guard_state[DISCRETE_PCI_ID].held is True, "a lower bound must not release"
    assert driver.get_state(DISCRETE_PCI_ID).runtime_pm.control == "on"
    assert any("not a device-wide figure" in message for message in notifier.messages())

    # The invisible client exits: now the scan is complete and may release.
    shutil.rmtree(proc_root / "200")
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)

    assert watchdog._guard_state[DISCRETE_PCI_ID].held is False
    assert driver.get_state(DISCRETE_PCI_ID).runtime_pm.control == "auto"


@pytest.mark.asyncio
async def test_a_hold_terminates_on_the_confirm_not_on_another_process(tmp_path):
    """The invariant: every hold has a release path that does not depend on
    another process's behaviour. A ROCm client that opens the card and frees
    everything blocks the PM-safe scan from ever being complete, so without
    the confirm the hold would last exactly as long as that process chose to
    live. The device-wide read ends it, inside one rate-limit interval."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=15_000_000))
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    device_dir = sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, proc_root=proc_root)
    driver.list_gpus()

    clock = _FakeClock()
    watchdog = _guard_watchdog(driver, tmp_path, DISCRETE_PCI_ID, clock, _Notifier())

    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog._guard_state[DISCRETE_PCI_ID].held is True

    # The model is freed but the client keeps its (unattributable) fd open.
    shutil.rmtree(proc_root / "100")
    _add_proc_fd(proc_root, 200, 5, content=_ROCM_FDINFO_TEXT)
    device_dir.joinpath("mem_info_vram_used").write_text(str(GIB) + "\n")

    clock.advance(61.0)
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)

    assert watchdog._guard_state[DISCRETE_PCI_ID].held is False
    assert driver.get_state(DISCRETE_PCI_ID).runtime_pm.control == "auto"


@pytest.mark.asyncio
async def test_another_cards_unattributable_fd_cannot_pin_this_card_awake(tmp_path):
    """End to end on the fake sysfs tree, the forever-hold the device-scoped
    gap removes: an unrelated long-lived process holds an unattributable DRM
    fd of the iGPU while this card's client exits completely. The scan is
    complete (that fd is not this device's), so the hold is dropped."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=15_000_000))
    # The compositor, holding an iGPU fd with no drm- attribution, for the
    # life of the session.
    _add_proc_fd(proc_root, 300, 9, target="/dev/dri/renderD129", content=_ROCM_FDINFO_TEXT)
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, proc_root=proc_root)
    driver.list_gpus()

    clock = _FakeClock()
    watchdog = _guard_watchdog(driver, tmp_path, DISCRETE_PCI_ID, clock, _Notifier())

    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog._guard_state[DISCRETE_PCI_ID].held is True

    shutil.rmtree(proc_root / "100")  # the model's process exits completely
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)

    entry = watchdog.guard_status()["gpus"][DISCRETE_PCI_ID]
    assert entry["vram_coverage_complete"] is True
    assert watchdog._guard_state[DISCRETE_PCI_ID].held is False
    assert driver.get_state(DISCRETE_PCI_ID).runtime_pm.control == "auto"


@pytest.mark.asyncio
async def test_guard_still_engages_on_an_incomplete_measurement(tmp_path):
    """The asymmetry that makes the lower bound usable: engaging on one is
    safe (the truth is at least this large), so an incomplete measurement
    that is already over the threshold still takes the hold, with or without
    a confirm. Here the card exposes no mem_info_vram_used at all."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=15_000_000))
    _add_proc_fd(proc_root, 200, 5, content=_ROCM_FDINFO_TEXT)
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    (sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "mem_info_vram_used").unlink()
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, proc_root=proc_root)
    driver.list_gpus()

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = _guard_watchdog(driver, tmp_path, DISCRETE_PCI_ID, clock, notifier)

    await watchdog._check_evict_guard(DISCRETE_PCI_ID)

    assert watchdog._guard_state[DISCRETE_PCI_ID].held is True
    assert driver.get_state(DISCRETE_PCI_ID).runtime_pm.control == "on"
    assert any("not device-wide" in message for message in notifier.messages())


@pytest.mark.asyncio
async def test_guard_status_exposes_the_coverage_and_the_measurements_words(tmp_path):
    """An honest measurement says whether it covered the whole device and in
    what words, so a UI can show the blind spot (a constant it holds itself)
    next to the number."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=1000))
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=False)
    driver = LinuxSysfsDriver(sysfs_root=sysfs_root, require_root=False, proc_root=proc_root)
    driver.list_gpus()

    clock = _FakeClock()
    watchdog = _guard_watchdog(driver, tmp_path, DISCRETE_PCI_ID, clock, _Notifier())
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)

    entry = watchdog.guard_status()["gpus"][DISCRETE_PCI_ID]
    assert entry["vram_coverage_complete"] is True
    assert DISCRETE_PCI_ID in entry["vram_reason"]
    assert BLIND_SPOT_NOTE not in entry["vram_reason"], "the constant half is not shipped per poll"
    assert "confirm_interval_s" not in watchdog.guard_status()

    # A ROCm/KFD client of this card turns up and no confirm can be had: the
    # coverage flag says partial.
    (sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "mem_info_vram_used").unlink()
    _add_proc_fd(proc_root, 200, 5, content=_ROCM_FDINFO_TEXT)
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog.guard_status()["gpus"][DISCRETE_PCI_ID]["vram_coverage_complete"] is False


@pytest.mark.asyncio
async def test_runtime_evidence_snapshot_uses_each_gpu_cached_measurement_without_driver_calls(tmp_path):
    """Status must use per-GPU watchdog memory only, including measured zero."""
    clock = _FakeClock()
    driver = MockDriver(num_gpus=2, now_fn=clock, seed=81)
    gpu0, gpu1 = [gpu.id for gpu in driver.list_gpus()]
    watchdog = _guard_watchdog(driver, tmp_path, gpu0, clock, _Notifier())
    watchdog._gpu_ids = [gpu0, gpu1]
    watchdog._guard_state[gpu0].evaluated = True
    watchdog._guard_state[gpu0].last_vram = 0
    watchdog._guard_state[gpu0].last_complete = True
    watchdog._guard_state[gpu0].last_reason = "measured zero"
    watchdog._guard_state[gpu0].last_observed_at = 3.0
    watchdog._guard_state[gpu1] = type(watchdog._guard_state[gpu0])(
        evaluated=True, last_vram=7, last_complete=False, last_reason="one fdinfo unreadable", last_observed_at=4.0,
    )
    calls_before = dict(driver.__dict__)

    snapshot = watchdog.runtime_evidence_snapshot()

    assert snapshot[gpu0]["memory"]["value"] == 0
    assert snapshot[gpu0]["memory"]["availability"] == "available"
    assert snapshot[gpu1]["memory"]["value"] == 7
    assert snapshot[gpu1]["memory"]["availability"] == "partial"
    assert dict(driver.__dict__) == calls_before


# ---------------------------------------------------------------------------
# The coverage confirm: conditional on an incomplete scan, rate-limited
# ---------------------------------------------------------------------------


class _PartialVramDriver(MockDriver):
    """A mock whose PM-safe measurement under-reports and knows it, the way
    the real fdinfo source does when a ROCm/KFD client is resident."""

    #: What the PM-safe scan reports: one small visible client, and a gap
    #: where the client holding the model would be.
    LOWER_BOUND_BYTES = 1024

    def measure_vram_in_use(self, gpu: str) -> VramInUseMeasurement:
        return VramInUseMeasurement(
            self.LOWER_BOUND_BYTES,
            "one visible client; a ROCm/KFD client is open and cannot be counted",
            complete=False,
            gaps=(GAP_UNATTRIBUTABLE_FD,),
        )


class _UnknownVramDriver(MockDriver):
    """A mock whose PM-safe measurement cannot see anything at all: the
    reproduced ROCm case, where the only client of the card publishes no
    drm- fields, so nothing can be attributed to the device."""

    def measure_vram_in_use(self, gpu: str) -> VramInUseMeasurement:
        return VramInUseMeasurement(
            None,
            "no DRM fdinfo block could be attributed to this device",
            gaps=(GAP_UNATTRIBUTABLE_FD,),
        )


@pytest.mark.asyncio
async def test_the_confirm_never_runs_on_a_complete_measurement(tmp_path):
    """The confirm is conditional, not scheduled. A complete scan needs no
    confirming, so the guard's poll path touches mem_info_vram_used not at
    all and the card keeps its measured ability to reach D3cold."""
    clock = _FakeClock()
    inner = MockDriver(num_gpus=1, now_fn=clock, seed=41)
    gpu = inner.list_gpus()[0].id
    inner.set_test_load_override(gpu, 60.0)
    inner.set_test_vram_used_mb(gpu, 17.7 * 1024)
    driver = _RecordingDriver(inner)
    watchdog = _guard_watchdog(driver, tmp_path, gpu, clock, _Notifier())

    for _ in range(5):
        clock.advance(60.0)
        await watchdog._check_evict_guard(gpu)

    assert inner.measure_vram_in_use(gpu).complete is True
    assert "read_vram_in_use_confirm_bytes" not in driver.calls
    assert set(driver.calls) <= _GUARD_POLL_ALLOWED, driver.calls


@pytest.mark.asyncio
async def test_the_confirm_runs_at_most_once_a_minute_while_incomplete(tmp_path):
    """It is rate-limited, because the read re-arms the card's autosuspend
    timer: an incomplete scan every second is still one confirm a minute."""
    clock = _FakeClock()
    inner = _PartialVramDriver(num_gpus=1, now_fn=clock, seed=42)
    gpu = inner.list_gpus()[0].id
    inner.set_test_load_override(gpu, 60.0)
    inner.set_test_vram_used_mb(gpu, 1.0 * 1024)
    driver = _RecordingDriver(inner)
    watchdog = _guard_watchdog(driver, tmp_path, gpu, clock, _Notifier())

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
async def test_a_failed_confirm_is_not_retried_more_often_than_the_interval(tmp_path):
    """The interval bounds the ATTEMPT rate, not only the success rate. The
    read the confirm makes is PM-referencing: `mem_info_vram_used` re-arms
    the card's autosuspend timer, so a confirm that returns nothing may not
    be retried on the next poll, or a driver whose attribute exists but
    errors would be read at the poll interval, which is the 1 Hz pattern the
    guard exists to prevent. A failed attempt is still not a confirmation: it
    stamps no success and publishes no value."""
    clock = _FakeClock()

    class _FailingConfirmDriver(_PartialVramDriver):
        def read_vram_in_use_confirm_bytes(self, gpu: str) -> int | None:
            return None

    inner = _FailingConfirmDriver(num_gpus=1, now_fn=clock, seed=45)
    gpu = inner.list_gpus()[0].id
    inner.set_test_load_override(gpu, 60.0)
    driver = _RecordingDriver(inner)
    watchdog = _guard_watchdog(driver, tmp_path, gpu, clock, _Notifier())

    # Three one-second polls inside the interval: one attempt, not three.
    for _ in range(3):
        clock.advance(1.0)
        await watchdog._check_evict_guard(gpu)

    assert driver.calls.count("read_vram_in_use_confirm_bytes") == 1, (
        "a confirm that returned nothing may not be retried on the next poll"
    )
    assert watchdog._guard_state[gpu].last_confirm_ts is None, (
        "a failed attempt is not a confirmation of any value"
    )

    # Past the interval the next attempt is allowed, and it is still not a
    # confirmation.
    clock.advance(GUARD_CONFIRM_INTERVAL_S)
    await watchdog._check_evict_guard(gpu)
    assert driver.calls.count("read_vram_in_use_confirm_bytes") == 2
    assert watchdog._guard_state[gpu].last_confirm_ts is None


@pytest.mark.asyncio
async def test_a_failing_confirm_never_exceeds_one_attempt_per_interval(tmp_path):
    """The bound has to hold against a driver that can never answer, which is
    what a per-poll retry would turn into a PM-referencing read at the poll
    interval for as long as the failure lasts. Two minutes of one-second
    polls may touch the attribute at most twice, and nothing about the failed
    attempt may be published as a confirmation of the value."""
    clock = _FakeClock()

    class _FailingConfirmDriver(_PartialVramDriver):
        def read_vram_in_use_confirm_bytes(self, gpu: str) -> int | None:
            return None

    inner = _FailingConfirmDriver(num_gpus=1, now_fn=clock, seed=50)
    gpu = inner.list_gpus()[0].id
    inner.set_test_load_override(gpu, 60.0)
    driver = _RecordingDriver(inner)
    watchdog = _guard_watchdog(driver, tmp_path, gpu, clock, _Notifier())

    for _ in range(120):
        clock.advance(1.0)
        await watchdog._check_evict_guard(gpu)

    calls = driver.calls.count("read_vram_in_use_confirm_bytes")
    # The first poll attempts, the poll at t=61 is the one the interval
    # allows, and the next one would be at t=121, past the 120th poll.
    assert calls == 2, f"at most one attempt per interval, not one per poll: {calls} calls"
    state = watchdog._guard_state[gpu]
    assert state.last_confirm_attempt_ts == 61.0
    assert state.last_confirm_ts is None
    entry = watchdog.guard_status()["gpus"][gpu]
    assert entry["vram_coverage_complete"] is False
    assert "mem_info_vram_used" not in entry["vram_reason"], (
        "a failed confirm resolved nothing, so nothing may quote it"
    )


@pytest.mark.asyncio
async def test_the_confirm_restores_coverage_and_lets_the_guard_act(tmp_path):
    """What the confirm buys: a partial lower bound that could never release
    a hold becomes a complete, device-wide measurement that can. This is the
    terminating path out of a hold, and it does not depend on the process
    holding the unattributable fd ever going away."""
    clock = _FakeClock()
    driver = _PartialVramDriver(num_gpus=1, now_fn=clock, seed=43)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)
    driver.set_test_vram_used_mb(gpu, 1.0 * 1024)  # the device-wide truth

    notifier = _Notifier()
    watchdog = _guard_watchdog(driver, tmp_path, gpu, clock, notifier)
    watchdog._guard_state[gpu].held = True

    # Inside the rate limit, the partial measurement cannot release. The
    # interval is keyed on the last ATTEMPT, which is what bounds the read.
    watchdog._guard_state[gpu].last_confirm_attempt_ts = clock.t
    clock.advance(1.0)
    await watchdog._check_evict_guard(gpu)
    assert watchdog._guard_state[gpu].held is True
    assert watchdog.guard_status()["gpus"][gpu]["vram_coverage_complete"] is False

    # Once the interval is up the confirm runs and the hold can be dropped.
    clock.advance(120.0)
    await watchdog._check_evict_guard(gpu)
    assert watchdog._guard_state[gpu].held is False
    entry = watchdog.guard_status()["gpus"][gpu]
    assert entry["vram_coverage_complete"] is True
    assert "mem_info_vram_used" in entry["vram_reason"]


@pytest.mark.asyncio
async def test_the_confirm_reports_a_disagreement_instead_of_hiding_it(tmp_path):
    """When the two sources disagree, the larger is used (over-measuring
    costs a sleep cycle, under-measuring freezes the machine) and the
    disagreement is named. What the reason may not do is call that number
    device-wide and confirmed: `drm-total-vram` counts a shared buffer once
    per importing client, so the per-client sum can exceed what is
    physically resident, and then max() of the two is neither. The
    completeness flag agrees with the reason: a per-client sum is not a
    device-wide figure, so the published measurement is incomplete and
    carries the PM-safe scan's gap kinds."""
    clock = _FakeClock()

    class _OverCountingDriver(_PartialVramDriver):
        LOWER_BOUND_BYTES = 9 * GIB

        def read_vram_in_use_confirm_bytes(self, gpu: str) -> int | None:
            return 2 * GIB

    driver = _OverCountingDriver(num_gpus=1, now_fn=clock, seed=46)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)
    watchdog = _guard_watchdog(driver, tmp_path, gpu, clock, _Notifier())

    clock.advance(1.0)
    await watchdog._check_evict_guard(gpu)

    entry = watchdog.guard_status()["gpus"][gpu]
    assert entry["vram_used_bytes"] == 9 * GIB, "the larger of two sources is the one acted on"
    assert entry["vram_coverage_complete"] is False, (
        "the per-client sum does not cover the device, so the published "
        "measurement may not claim that it does"
    )
    reason = entry["vram_reason"]
    assert str(2 * GIB) in reason and str(9 * GIB) in reason, "both sources are named"
    assert "disagreeing" in reason
    assert f"{9 * GIB} bytes device-wide" not in reason, "the larger figure is not device-wide"


@pytest.mark.asyncio
async def test_a_disagreeing_per_client_sum_still_releases_a_sound_hold(tmp_path):
    """The release path of the disagreement branch: the parent's sound release
    restored with the honest flag kept. When the per-client sum exceeds the
    device-wide figure it is an UPPER bound on that figure, so a hold whose
    device-wide figure is at or below the release threshold must be dropped,
    and must stay dropped, even though the published value is the larger sum.
    Holding it instead is the fan-never-stops bug entered from the other side,
    and nothing in that state ends it: each confirm answers with the same
    contradiction, so the hold would last as long as the over-counting did,
    with the guard's own device-wide read saying the card is idle throughout.

    The fixture is the reviewer's: 9 GiB per-client sum, 2 GiB device-wide
    confirm, the hazard card's 16.6 GB GTT (release threshold 11.952e9), a hold
    already set, and a 400-poll one-second window. At the parent commit the
    hold was released on the first poll and stayed off for the remaining 399;
    at 3e81c2b it was never released, while the guard logged that it knew the
    release it was withholding was sound."""
    assert 9 * GIB <= RELEASE_BYTES, "the fixture's per-client sum is below the release threshold"
    assert 2 * GIB <= RELEASE_BYTES, "so is the device-wide figure the confirm reads"
    clock = _FakeClock()

    class _OverCountingDriver(_PartialVramDriver):
        LOWER_BOUND_BYTES = 9 * GIB

        def read_vram_in_use_confirm_bytes(self, gpu: str) -> int | None:
            return 2 * GIB

    inner = _OverCountingDriver(num_gpus=1, now_fn=clock, seed=51)
    gpu = inner.list_gpus()[0].id
    inner.set_test_load_override(gpu, 60.0)
    driver = _RecordingDriver(inner)
    notifier = _Notifier()
    watchdog = _guard_watchdog(driver, tmp_path, gpu, clock, notifier)
    watchdog._guard_state[gpu].held = True

    # Poll 1: the confirm answers, the two sources disagree, and the hold is
    # dropped on the device-wide figure.
    clock.advance(1.0)
    await watchdog._check_evict_guard(gpu)

    state = watchdog._guard_state[gpu]
    assert state.held is False, "the device-wide figure says idle, so the hold may not be kept"
    entry = watchdog.guard_status()["gpus"][gpu]
    assert entry["vram_used_bytes"] == 9 * GIB, "the larger of two sources is the number acted on"
    assert entry["vram_coverage_complete"] is False, (
        "the per-client sum is not a device-wide figure, and the honest flag stays False"
    )
    reason = entry["vram_reason"]
    assert "disagreeing" in reason and str(2 * GIB) in reason and str(9 * GIB) in reason
    assert f"{9 * GIB} bytes device-wide" not in reason, (
        "the reason may not claim a device-wide confirmation of the per-client sum"
    )

    # The rest of the window: the release was sound, so it stays released, and
    # the guard writes power/control exactly once, for that release.
    for _ in range(399):
        clock.advance(1.0)
        await watchdog._check_evict_guard(gpu)

    assert watchdog._guard_state[gpu].held is False
    assert driver.calls.count("set_pm_hold") == 1, f"one write, the release: {driver.calls}"
    released = [m for m in notifier.messages() if "released the hold" in m]
    assert len(released) == 1, f"one release, not one per poll: {released}"
    assert not [m for m in notifier.messages() if f"holding {gpu} awake" in m], (
        "a per-client sum its own device-wide read contradicts may not hold the card awake"
    )

    # The published measurement itself carries the scan's gaps, the honest
    # coverage flag, and the device-wide figure the release was decided on.
    clock.advance(GUARD_CONFIRM_INTERVAL_S + 1.0)
    published = await watchdog._confirm_coverage(gpu, inner.measure_vram_in_use(gpu), state)
    assert published.bytes == 9 * GIB
    assert published.complete is False
    assert published.gaps == (GAP_UNATTRIBUTABLE_FD,)
    assert published.device_wide_bytes == 2 * GIB, "the figure the release is decided on"
    assert state.last_confirm_ts is not None, "the confirm did answer, so it counts as one"


@pytest.mark.asyncio
async def test_a_disagreeing_sum_does_not_release_when_the_device_wide_figure_does_not(tmp_path):
    """The other half of the same rule, which is what keeps it from being a
    blanket "a disagreement releases": the release is decided on the
    device-wide figure, not on the per-client sum, so when that figure is
    still above the release threshold the hold stays exactly as it was. Both
    numbers here sit in the hysteresis band, where the published value alone
    would also have kept the hold, so the assertion is about which figure
    decides and that nothing is written."""
    clock = _FakeClock()

    class _OverCountingDriver(_PartialVramDriver):
        LOWER_BOUND_BYTES = int(13.5 * GIB)

        def read_vram_in_use_confirm_bytes(self, gpu: str) -> int | None:
            return int(12.5 * GIB)

    inner = _OverCountingDriver(num_gpus=1, now_fn=clock, seed=53)
    gpu = inner.list_gpus()[0].id
    inner.set_test_load_override(gpu, 60.0)
    driver = _RecordingDriver(inner)
    notifier = _Notifier()
    watchdog = _guard_watchdog(driver, tmp_path, gpu, clock, notifier)
    watchdog._guard_state[gpu].held = True

    assert RELEASE_BYTES < int(12.5 * GIB) < ENGAGE_BYTES, "the fixture sits between the thresholds"

    clock.advance(1.0)
    await watchdog._check_evict_guard(gpu)

    assert watchdog._guard_state[gpu].held is True, (
        "the device-wide figure is above the release threshold, so the hold stays"
    )
    assert "set_pm_hold" not in driver.calls, "nothing was written"
    assert not [m for m in notifier.messages() if "released the hold" in m]
    warnings = [m for m in notifier.messages() if "not a device-wide figure" in m]
    assert len(warnings) == 1, warnings
    assert "the existing hold is kept" in warnings[0]


@pytest.mark.asyncio
async def test_a_disagreement_never_flaps_between_the_engage_and_release_rules(tmp_path):
    """The one-sided engage rule is not overridden by the device-wide figure.
    A per-client sum can sit above the engage threshold while the device-wide
    read says the card is idle; releasing there is undone on the very next
    poll, which sees the same sum, finds no hold and engages again, so the
    guard would drop and re-take the hold around every confirm, writing
    power/control both ways once per confirm interval for as long as the
    over-counting lasted. The hold is kept instead, the report says so, and
    nothing is written: the cost is a sleep cycle, which is the direction the
    guard deliberately takes on an over-measurement, and never the freeze."""
    clock = _FakeClock()

    class _OverCountingDriver(_PartialVramDriver):
        LOWER_BOUND_BYTES = 20 * GIB

        def read_vram_in_use_confirm_bytes(self, gpu: str) -> int | None:
            return 2 * GIB

    inner = _OverCountingDriver(num_gpus=1, now_fn=clock, seed=54)
    gpu = inner.list_gpus()[0].id
    inner.set_test_load_override(gpu, 60.0)
    driver = _RecordingDriver(inner)
    notifier = _Notifier()
    watchdog = _guard_watchdog(driver, tmp_path, gpu, clock, notifier)
    watchdog._guard_state[gpu].held = True

    assert 20 * GIB >= ENGAGE_BYTES, "the published sum meets the engage threshold"
    assert 2 * GIB <= RELEASE_BYTES, "while the device-wide figure says idle"

    for _ in range(120):
        clock.advance(1.0)
        await watchdog._check_evict_guard(gpu)

    assert watchdog._guard_state[gpu].held is True, "the engage rule keeps the hold"
    assert "set_pm_hold" not in driver.calls, f"nothing is written, so nothing flaps: {driver.calls}"
    assert not [m for m in notifier.messages() if "released the hold" in m]
    warnings = [m for m in notifier.messages() if "not a device-wide figure" in m]
    assert len(warnings) == 1, warnings
    assert "the existing hold is kept" in warnings[0]


@pytest.mark.asyncio
async def test_the_confirm_says_where_a_promoted_unknown_came_from(tmp_path):
    """The reproduced ROCm case: the PM-safe scan can attribute nothing, so
    it is unknown, and an unknown never engages. The confirm is what makes
    the card guardable at all there, and the value it supplies is published
    as what it is, a PM-referencing read, never as the PM-safe source's."""
    clock = _FakeClock()
    driver = _UnknownVramDriver(num_gpus=1, now_fn=clock, seed=47)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)
    driver.set_test_vram_used_mb(gpu, 17.7 * 1024)
    watchdog = _guard_watchdog(driver, tmp_path, gpu, clock, _Notifier())

    clock.advance(1.0)
    await watchdog._check_evict_guard(gpu)

    assert watchdog._guard_state[gpu].held is True, "a 17.7 GiB model must engage the hold"
    entry = watchdog.guard_status()["gpus"][gpu]
    assert entry["vram_used_bytes"] == int(17.7 * GIB)
    assert "mem_info_vram_used" in entry["vram_reason"]


@pytest.mark.asyncio
async def test_an_incomplete_low_reading_is_never_read_as_an_idle_card(tmp_path):
    """The engage-side half of the lower-bound rule. A scan that reports 831
    KB while a ROCm client holds gigabytes must not pass the engage
    comparison as a card with nothing on it. With no confirm available there
    is no honest number, so it is a cannot-evaluate, said out loud, and the
    card is never reported as free to sleep on that basis."""
    clock = _FakeClock()

    class _BlindDriver(_PartialVramDriver):
        def read_vram_in_use_confirm_bytes(self, gpu: str) -> int | None:
            return None

    driver = _BlindDriver(num_gpus=1, now_fn=clock, seed=48)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)
    notifier = _Notifier()
    watchdog = _guard_watchdog(driver, tmp_path, gpu, clock, notifier)

    clock.advance(1.0)
    await watchdog._check_evict_guard(gpu)

    assert watchdog._guard_state[gpu].held is False, "a lower bound below the threshold cannot engage"
    assert watchdog.guard_status()["gpus"][gpu]["vram_coverage_complete"] is False
    warnings = [m for m in notifier.messages() if "not a device-wide figure" in m]
    assert len(warnings) == 1, warnings
    assert "cannot be acted on" in warnings[0]
    assert "no new hold is engaged" in warnings[0]


@pytest.mark.asyncio
async def test_an_incomplete_report_is_logged_once_not_once_per_poll(tmp_path):
    """The report is rate-limited on the KINDS of gap, which are stable while
    the situation is, not on the rendered text, which carries a live byte
    total and changes on nearly every tick. Sixty polls of a jittering client
    are one warning, not sixty."""
    clock = _FakeClock()

    class _JitteringDriver(_PartialVramDriver):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.tick = 0

        def measure_vram_in_use(self, gpu: str) -> VramInUseMeasurement:
            self.tick += 1
            return VramInUseMeasurement(
                1024 * self.tick,
                f"1 DRM client holds {1024 * self.tick} bytes (1 unattributable DRM fd)",
                complete=False,
                gaps=(GAP_UNATTRIBUTABLE_FD,),
            )

        def read_vram_in_use_confirm_bytes(self, gpu: str) -> int | None:
            return None

    driver = _JitteringDriver(num_gpus=1, now_fn=clock, seed=49)
    gpu = driver.list_gpus()[0].id
    driver.set_test_load_override(gpu, 60.0)
    notifier = _Notifier()
    watchdog = _guard_watchdog(driver, tmp_path, gpu, clock, notifier)

    for _ in range(60):
        clock.advance(1.0)
        await watchdog._check_evict_guard(gpu)

    warnings = [m for m in notifier.messages() if "not a device-wide figure" in m]
    assert len(warnings) == 1, f"one warning per distinct gap, not one per poll: {len(warnings)}"


@pytest.mark.asyncio
async def test_the_confirm_never_runs_on_a_suspended_card(tmp_path):
    """The confirm is awake-only: it may cost the card its next sleep, but
    it may never be the thing that wakes it (docs/SAFETY.md S2)."""
    clock = _FakeClock()
    inner = _PartialVramDriver(num_gpus=1, now_fn=clock, seed=44)
    gpu = inner.list_gpus()[0].id
    inner.set_test_load_override(gpu, 0.0)
    for _ in range(50):
        clock.advance(1.0)
        inner.read_telemetry(gpu)
    assert inner.is_awake(gpu) is False

    driver = _RecordingDriver(inner)
    watchdog = _guard_watchdog(driver, tmp_path, gpu, clock, _Notifier())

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
    watchdog._guard_state[DISCRETE_PCI_ID].last_vram = HAZARD_VRAM_BYTES
    watchdog._guard_state[DISCRETE_PCI_ID].last_gtt = HAZARD_GTT_BYTES

    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)

    assert watchdog._guard_state[DISCRETE_PCI_ID].held is False
    assert driver.get_state(DISCRETE_PCI_ID).runtime_pm.control == "auto"
    unknown_logs = [m for m in notifier.messages() if "unknown" in m]
    assert len(unknown_logs) == 1, f"one report per distinct reason, not one per poll: {unknown_logs}"
    assert "process table is not readable" in unknown_logs[0]
    assert "no new hold" in unknown_logs[0]

    # A hold taken before the source went away is kept, never silently dropped.
    watchdog._guard_state[DISCRETE_PCI_ID].held = True
    watchdog._guard_state[DISCRETE_PCI_ID].unknown_key = None
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog._guard_state[DISCRETE_PCI_ID].held is True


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
    # the fan engage gate defaults to the owner's numbers: 35 C, 3 C band
    assert config.fan_engage_c == 35.0 == safety.FAN_ENGAGE_C
    assert config.fan_hysteresis_c == 3.0 == safety.FAN_HYSTERESIS_C
    assert config.problems == ()


def test_validate_config_reads_the_fan_engage_keys():
    config = validate_daemon_config({"FAN_ENGAGE_C": "46", "FAN_HYSTERESIS_C": "4.5"})
    assert config.fan_engage_c == 46.0
    assert config.fan_hysteresis_c == 4.5
    assert config.problems == ()
    # 0 is meaningful: it disables the gate (the curve is always committed)
    assert validate_daemon_config({"FAN_ENGAGE_C": "0"}).fan_engage_c == 0.0


@pytest.mark.parametrize(
    "raw",
    [
        {"FAN_ENGAGE_C": "hot"},
        {"FAN_ENGAGE_C": "96"},
        {"FAN_ENGAGE_C": "-1"},
        {"FAN_HYSTERESIS_C": "wide"},
        {"FAN_HYSTERESIS_C": "26"},
    ],
)
def test_validate_config_falls_back_on_bad_fan_engage_values(raw):
    config = validate_daemon_config(raw)
    assert config.problems
    assert config.fan_engage_c == safety.FAN_ENGAGE_C
    assert config.fan_hysteresis_c == safety.FAN_HYSTERESIS_C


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
    watchdog._guard_state[gpu].held = True
    watchdog._guard_state[gpu].last_vram = HAZARD_VRAM_BYTES
    watchdog._guard_state[gpu].last_gtt = HAZARD_GTT_BYTES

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
        assert watchdog._guard_state[gpu].held is False
        assert daemon_thread.driver._model(gpu).pm_hold is False


# ---------------------------------------------------------------------------
# Runtime-PM hold ownership across daemon lives
# ---------------------------------------------------------------------------
#
# A hold is a write of `on` to `power/control` that outlives the process that
# made it, and the file carries no record of who wrote it: a previous daemon
# life's hold, an operator's pin and the sibling daemon's (S8) all look alike.
# Before this, the daemon only ever released a hold it was holding, so a hold
# left by a daemon that died pinned the card awake with no owner at all -
# which is also, on this hardware, why the fan never stopped: a card that is
# held awake can never reach the firmware's 0 RPM idle (docs/SAFETY.md S2/S7).


def _control_path(sysfs_root):
    return sysfs_root / "bus" / "pci" / "devices" / DISCRETE_PCI_ID / "power" / "control"


def _pm_driver(tmp_path, *, state, proc_root=None, suspended=False):
    sysfs_root = build_fake_sysfs(tmp_path, discrete_suspended=suspended)
    if proc_root is None:
        proc_root = tmp_path / "proc"
    pathlib.Path(proc_root).mkdir(parents=True, exist_ok=True)
    driver = LinuxSysfsDriver(
        sysfs_root=sysfs_root,
        require_root=False,
        proc_root=proc_root,
        state=state,
    )
    driver.list_gpus()
    return driver, sysfs_root


def _pm_watchdog(driver, state, gpu, clock, notifier, margin: float = 0.90):
    return Watchdog(
        driver,
        state,
        notifier,
        [gpu],
        poll_interval_s=0.01,
        time_fn=clock,
        guard_config=_guard_config(margin=margin),
    )


def test_linux_driver_records_the_hold_it_authors_and_forgets_it_on_release(tmp_path):
    state = DaemonState(str(tmp_path / "state"))
    driver, sysfs_root = _pm_driver(tmp_path, state=state)
    control = _control_path(sysfs_root)
    assert control.read_text().strip() == "auto"

    driver.set_pm_hold(DISCRETE_PCI_ID, True)
    assert control.read_text().strip() == "on"
    assert state.pm_hold_recorded(DISCRETE_PCI_ID) == "auto", (
        "the `on` this driver wrote must be recorded as ours"
    )
    assert DaemonState(str(tmp_path / "state")).pm_hold_recorded(DISCRETE_PCI_ID) == "auto", (
        "and the record must survive the process that wrote it"
    )

    driver.set_pm_hold(DISCRETE_PCI_ID, False)
    assert control.read_text().strip() == "auto"
    assert state.pm_hold_recorded(DISCRETE_PCI_ID) is None


def test_handover_claim_is_idempotent_and_normal_release_revokes_its_stale_transaction(tmp_path):
    """If a claimed transfer is released before a retry, its stale
    transaction must not later turn a new operator pin into tunerd ownership."""
    state_dir = tmp_path / "state"
    handover.create(str(state_dir), [DISCRETE_PCI_ID])
    state = DaemonState(str(state_dir))
    transaction, restore = state.handover_restore(DISCRETE_PCI_ID) or (None, None)
    assert restore == "auto"
    assert transaction

    state.claim_handover(DISCRETE_PCI_ID, transaction)
    state.claim_handover(DISCRETE_PCI_ID, transaction)  # crash/retry: same claim
    assert DaemonState(str(state_dir)).pm_hold_recorded(DISCRETE_PCI_ID) == "auto"

    state.clear_pm_hold(DISCRETE_PCI_ID)  # the normal release completed
    restarted = DaemonState(str(state_dir))
    assert restarted.pm_hold_recorded(DISCRETE_PCI_ID) is None
    assert restarted.handover_restore(DISCRETE_PCI_ID) is None


def test_handover_rollback_revokes_only_its_claim_after_replacement_stops(tmp_path):
    """Rollback owns only the transaction-tagged PM record.  An unrelated
    normal hold survives the state-owned transaction cleanup."""
    state_dir = tmp_path / "state"
    handover.create(str(state_dir), [DISCRETE_PCI_ID])
    state = DaemonState(str(state_dir))
    transaction, _ = state.handover_restore(DISCRETE_PCI_ID) or (None, None)
    assert transaction
    state.claim_handover(DISCRETE_PCI_ID, transaction)
    state.record_pm_hold(IGPU_PCI_ID, "auto")

    replacement_events = ["stopped"]  # installer stops/verifies it before revoke
    handover.revoke(str(state_dir), transaction)

    restarted = DaemonState(str(state_dir))
    assert replacement_events == ["stopped"]
    assert restarted.handover_restore(DISCRETE_PCI_ID) is None
    assert restarted.pm_hold_recorded(DISCRETE_PCI_ID) is None
    assert restarted.pm_hold_recorded(IGPU_PCI_ID) == "auto"


def test_handover_creation_refuses_to_replace_pending_or_claimed_generation(tmp_path):
    state = DaemonState(str(tmp_path / "state"))
    state.create_handover("generation-one", [DISCRETE_PCI_ID])
    with pytest.raises(ValueError, match="handover transaction already exists"):
        state.create_handover("generation-two", [IGPU_PCI_ID])
    assert state.handover_restore(DISCRETE_PCI_ID) == ("generation-one", "auto")

    state.claim_handover(DISCRETE_PCI_ID, "generation-one")
    with pytest.raises(ValueError, match="handover transaction already exists"):
        state.create_handover("generation-two", [IGPU_PCI_ID])
    assert state.pm_hold_recorded(DISCRETE_PCI_ID) == "auto"
    assert state.handover_restore(IGPU_PCI_ID) is None


def test_handover_creation_refuses_orphan_tagged_ownership_then_succeeds_clean(tmp_path):
    state = DaemonState(str(tmp_path / "state"))
    state._pm_hold[DISCRETE_PCI_ID] = {"restore": "auto", "transaction": "orphan"}
    state._save()
    with pytest.raises(ValueError, match="transaction-tagged PM ownership exists"):
        state.create_handover("generation-two", [IGPU_PCI_ID])

    state.clear_pm_hold(DISCRETE_PCI_ID)
    state.create_handover("generation-two", [IGPU_PCI_ID])
    assert state.handover_restore(IGPU_PCI_ID) == ("generation-two", "auto")


def test_handover_revoke_requires_its_exact_generation(tmp_path):
    state_dir = tmp_path / "state"
    transaction = handover.create(str(state_dir), [DISCRETE_PCI_ID])
    with pytest.raises(ValueError, match="does not match"):
        handover.revoke(str(state_dir), "wrong-generation")
    assert DaemonState(str(state_dir)).handover_restore(DISCRETE_PCI_ID) == (transaction, "auto")
    handover.revoke(str(state_dir), transaction)
    assert DaemonState(str(state_dir)).handover_restore(DISCRETE_PCI_ID) is None


def test_linux_driver_does_not_record_a_hold_it_found_already_taken(tmp_path):
    """An `on` somebody else set stays theirs (S8): the driver records
    nothing, so a later daemon start cannot adopt and release it."""
    state = DaemonState(str(tmp_path / "state"))
    driver, sysfs_root = _pm_driver(tmp_path, state=state)
    control = _control_path(sysfs_root)
    control.write_text("on\n")  # an operator, or the sibling daemon

    driver.set_pm_hold(DISCRETE_PCI_ID, True)
    assert state.pm_hold_recorded(DISCRETE_PCI_ID) is None

    driver.set_pm_hold(DISCRETE_PCI_ID, False)
    assert control.read_text().strip() == "on", "and its release never writes over it"


def test_linux_driver_adopts_a_recorded_hold_without_writing_and_can_release_it(tmp_path):
    """The defect: a hold left by a previous daemon life had no owner, so
    nothing could ever write `auto` back for it. Adoption gives it one."""
    state = DaemonState(str(tmp_path / "state"))
    state.record_pm_hold(DISCRETE_PCI_ID, "auto")  # the previous life's record
    driver, sysfs_root = _pm_driver(tmp_path, state=state)
    control = _control_path(sysfs_root)
    control.write_text("on\n")  # ... and the pin it left behind

    writes: list[tuple[str, str]] = []
    real_write = driver.write_sysfs

    def recording_write(path, value):
        writes.append((path.name, value.strip()))
        return real_write(path, value)

    driver.write_sysfs = recording_write  # type: ignore[assignment]

    assert driver.adopt_pm_hold(DISCRETE_PCI_ID, "auto") == "auto"
    assert driver.read_pm_control(DISCRETE_PCI_ID) == "on"
    assert writes == [], "adoption must write nothing to the device"

    driver.set_pm_hold(DISCRETE_PCI_ID, False)
    assert ("control", "auto") in writes
    assert control.read_text().strip() == "auto"
    assert state.pm_hold_recorded(DISCRETE_PCI_ID) is None


def test_linux_driver_adopts_nothing_it_cannot_see_on_disk(tmp_path):
    state = DaemonState(str(tmp_path / "state"))
    driver, sysfs_root = _pm_driver(tmp_path, state=state)
    control = _control_path(sysfs_root)

    writes: list[str] = []

    def recording_write(path, value):
        writes.append(path.name)

    driver.write_sysfs = recording_write  # type: ignore[assignment]

    assert driver.adopt_pm_hold(DISCRETE_PCI_ID, "auto") is None, "control reads auto"
    assert driver._pm_holds.get(DISCRETE_PCI_ID, 0) == 0, "no hold is taken for nothing"
    assert writes == []
    assert control.read_text().strip() == "auto"


@pytest.mark.asyncio
async def test_watchdog_adopts_the_hold_its_previous_life_left_and_releases_it(tmp_path):
    """The card's scenario end to end: a previous daemon held the card while a
    model was resident and died before releasing it. The next daemon adopts
    that hold from its own record (writing nothing), and releases it once the
    client is gone instead of leaving it pinned awake forever."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=15_000_000))
    state = DaemonState(str(tmp_path / "state"))
    state.record_pm_hold(DISCRETE_PCI_ID, "auto")

    driver, sysfs_root = _pm_driver(tmp_path, state=state, proc_root=proc_root)
    control = _control_path(sysfs_root)
    control.write_text("on\n")  # the pin the previous life left behind

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = _pm_watchdog(driver, state, DISCRETE_PCI_ID, clock, notifier)

    try:
        await watchdog.start()
        assert watchdog._guard_state[DISCRETE_PCI_ID].held is True, "the hold is adopted"
        assert control.read_text().strip() == "on", "adoption writes nothing to the device"
        assert any("adopting" in message for message in notifier.messages())

        shutil.rmtree(proc_root / "100")  # the model's client exits
        assert await _poll_until(lambda: control.read_text().strip() == "auto", clock)
        assert watchdog._guard_state[DISCRETE_PCI_ID].held is False
        assert state.pm_hold_recorded(DISCRETE_PCI_ID) is None
    finally:
        await watchdog.stop()


@pytest.mark.asyncio
async def test_watchdog_leaves_a_pin_it_cannot_prove_is_its_own(tmp_path):
    """An `on` with no record of ours is an operator's or another daemon's:
    startup reports it and writes nothing, and neither does a guard poll."""
    state = DaemonState(str(tmp_path / "state"))
    driver, sysfs_root = _pm_driver(tmp_path, state=state)
    control = _control_path(sysfs_root)
    control.write_text("on\n")

    writes: list[tuple[str, str]] = []
    real_write = driver.write_sysfs
    driver.write_sysfs = lambda path, value: (  # type: ignore[assignment]
        writes.append((path.name, value.strip())),
        real_write(path, value),
    )[-1]

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = _pm_watchdog(driver, state, DISCRETE_PCI_ID, clock, notifier)

    await watchdog._adopt_pm_holds()
    assert watchdog._guard_state[DISCRETE_PCI_ID].held is False
    assert control.read_text().strip() == "on"
    assert any("left alone" in message for message in notifier.messages())

    # A guard poll on the same card (VRAM far below the margin) writes nothing
    # in either direction either.
    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert control.read_text().strip() == "on"
    assert writes == [], writes
    assert state.pm_hold_recorded(DISCRETE_PCI_ID) is None


@pytest.mark.asyncio
async def test_watchdog_drops_a_stale_hold_record_without_writing(tmp_path):
    """A record whose `power/control` came back `auto` (a crash between the
    record and the write) is reported and dropped, never acted on."""
    state = DaemonState(str(tmp_path / "state"))
    state.record_pm_hold(DISCRETE_PCI_ID, "auto")
    driver, sysfs_root = _pm_driver(tmp_path, state=state)

    writes: list[str] = []
    real_write = driver.write_sysfs
    driver.write_sysfs = lambda path, value: (  # type: ignore[assignment]
        writes.append(path.name),
        real_write(path, value),
    )[-1]

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = _pm_watchdog(driver, state, DISCRETE_PCI_ID, clock, notifier)

    await watchdog._adopt_pm_holds()
    assert watchdog._guard_state[DISCRETE_PCI_ID].held is False
    assert state.pm_hold_recorded(DISCRETE_PCI_ID) is None, "the stale record is dropped"
    assert writes == []
    assert any("stale" in message for message in notifier.messages())


@pytest.mark.asyncio
async def test_watchdog_gives_back_an_adopted_hold_when_the_guard_is_disabled(tmp_path):
    """`EVICT_GUARD=0` means this daemon never holds a card awake (S7), so a
    hold of ours left by a previous life is released at startup rather than
    kept for the whole run."""
    state = DaemonState(str(tmp_path / "state"))
    state.record_pm_hold(DISCRETE_PCI_ID, "auto")
    driver, sysfs_root = _pm_driver(tmp_path, state=state)
    control = _control_path(sysfs_root)
    control.write_text("on\n")

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = Watchdog(
        driver,
        state,
        notifier,
        [DISCRETE_PCI_ID],
        poll_interval_s=0.01,
        time_fn=clock,
        guard_config=_guard_config(enabled=False),
    )

    await watchdog._adopt_pm_holds()

    assert control.read_text().strip() == "auto"
    assert watchdog._guard_state[DISCRETE_PCI_ID].held is False
    assert state.pm_hold_recorded(DISCRETE_PCI_ID) is None
    assert any("eviction guard is disabled here" in message for message in notifier.messages())


@pytest.mark.asyncio
async def test_watchdog_releases_its_own_hold_on_shutdown(tmp_path):
    """A hold must not outlive the daemon that took it: it keeps the card out
    of the 0 RPM idle it is the whole point of reaching (S2/S7)."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=15_000_000))
    state = DaemonState(str(tmp_path / "state"))
    driver, sysfs_root = _pm_driver(tmp_path, state=state, proc_root=proc_root)
    control = _control_path(sysfs_root)

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = _pm_watchdog(driver, state, DISCRETE_PCI_ID, clock, notifier)

    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog._guard_state[DISCRETE_PCI_ID].held is True
    assert control.read_text().strip() == "on"
    assert state.pm_hold_recorded(DISCRETE_PCI_ID) is not None

    # The model's client exits and the daemon is stopped before its next poll,
    # so this hold is only ever given back by the shutdown path.
    shutil.rmtree(proc_root / "100")
    await watchdog.stop()

    assert watchdog._guard_state[DISCRETE_PCI_ID].held is False
    assert control.read_text().strip() == "auto"
    assert state.pm_hold_recorded(DISCRETE_PCI_ID) is None
    assert any("released the runtime-PM hold" in message for message in notifier.messages())


@pytest.mark.asyncio
async def test_watchdog_keeps_the_hold_on_shutdown_while_vram_is_in_the_hazard_band(tmp_path):
    """A model still resident at shutdown is exactly the state that froze the
    machine (S7): the hold stays - with its record, so the next daemon start
    adopts it and releases it as soon as VRAM allows."""
    proc_root = tmp_path / "proc"
    _add_proc_fd(proc_root, 100, 3, content=_fdinfo_text(client_id="7", total_kib=15_000_000))
    state = DaemonState(str(tmp_path / "state"))
    driver, sysfs_root = _pm_driver(tmp_path, state=state, proc_root=proc_root)
    control = _control_path(sysfs_root)

    clock = _FakeClock()
    notifier = _Notifier()
    watchdog = _pm_watchdog(driver, state, DISCRETE_PCI_ID, clock, notifier)

    await watchdog._check_evict_guard(DISCRETE_PCI_ID)
    assert watchdog._guard_state[DISCRETE_PCI_ID].held is True

    await watchdog.stop()

    assert control.read_text().strip() == "on", "a suspend here is the freeze of S7"
    assert state.pm_hold_recorded(DISCRETE_PCI_ID) is not None, "the hold keeps its owner"
    assert any("leaving" in message and "held awake" in message for message in notifier.messages())


def test_mock_driver_reports_and_adopts_its_simulated_runtime_pm_hold(tmp_path):
    clock = _FakeClock()
    driver = MockDriver(num_gpus=1, now_fn=clock, seed=23)
    gpu = driver.list_gpus()[0].id

    assert driver.read_pm_control(gpu) == "auto"
    assert driver.adopt_pm_hold(gpu, "auto") is None, "nothing pinned, nothing to adopt"

    driver.set_pm_hold(gpu, True)
    assert driver.read_pm_control(gpu) == "on"
    assert driver.adopt_pm_hold(gpu, "auto") == "auto"

    driver.set_pm_hold(gpu, False)
    assert driver.read_pm_control(gpu) == "auto"

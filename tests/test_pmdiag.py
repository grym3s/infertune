"""Tests for `client.pmdiag` and the Sleep page.

`client.pmdiag` answers, read-only, whether a card can reach D3cold and what
is in the way. Every path root is injectable, so these tests build synthetic
DRM, proc and sysfs trees under tmp_path and never touch the host's devices:
the machine this runs on has a real /sys/class/drm, a real /proc and a real
r9700, and nothing here may read them.

The requirement these tests protect hardest is honesty: a card that has
effectively never suspended, with no named blocker, must come back as
BLOCKER_UNKNOWN with `can_sleep=None` and a reason that says no cause was
found (plus the transient-opener hypothesis), never as a clean pass. A
"reason" is non-empty in every branch, and `to_dict` stays JSON-serialisable.
"""

from __future__ import annotations

import json
import os
import pathlib

import pytest

from client.pmdiag import (
    BLOCKER_CONTROL,
    BLOCKER_DISPLAY,
    BLOCKER_GUARD,
    BLOCKER_PROCESS,
    BLOCKER_UNKNOWN,
    MIN_ACTIVE_MS_FOR_NEVER_SUSPENDED,
    Holder,
    diagnose,
    find_holders,
    map_drm_nodes,
    read_pm_state,
)

PCI = "0000:c7:00.0"
OTHER_PCI = "0000:c9:00.0"

#: The live pain: about 10.15 hours active against 30.6 seconds suspended.
NEVER_SLEEP_ACTIVE_MS = 36_540_000
NEVER_SLEEP_SUSPENDED_MS = 30_600


# ---------------------------------------------------------------------------
# Synthetic tree builders
# ---------------------------------------------------------------------------


def _write(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _bind_node(drm_root, node: str, pci: str, devices_root):
    """Create drm_root/<node>/device as a symlink to devices_root/<pci>."""
    node_dir = drm_root / node
    node_dir.mkdir(parents=True, exist_ok=True)
    target = devices_root / pci
    target.mkdir(parents=True, exist_ok=True)
    link = node_dir / "device"
    if link.is_symlink() or link.exists():
        return
    link.symlink_to(target)


def _build_drm(tmp_path, *, connectors=(("card0-DP-1", "disconnected", "disabled"),)):
    """A synthetic /sys/class/drm: card0 and renderD128 belong to PCI, card1
    to another device, plus connector entries for card0."""
    drm_root = tmp_path / "class" / "drm"
    drm_root.mkdir(parents=True, exist_ok=True)
    devices_root = tmp_path / "devices"
    _bind_node(drm_root, "card0", PCI, devices_root)
    _bind_node(drm_root, "renderD128", PCI, devices_root)
    _bind_node(drm_root, "card1", OTHER_PCI, devices_root)
    # A node whose device symlink is broken: must be ignored, not raise.
    broken = drm_root / "card2"
    broken.mkdir(parents=True, exist_ok=True)
    broken_link = broken / "device"
    if not (broken_link.is_symlink() or broken_link.exists()):
        broken_link.symlink_to(tmp_path / "does-not-exist" / "0000:ff:00.0")

    for name, status, enabled in connectors:
        conn = drm_root / name
        conn.mkdir(parents=True, exist_ok=True)
        _write(conn / "status", status + "\n")
        _write(conn / "enabled", enabled + "\n")
    return drm_root


def _build_pm(
    tmp_path,
    *,
    control="auto",
    runtime_status="active",
    power_state="D0",
    active_ms=1000,
    suspended_ms=0,
    delay_ms=5000,
    include=None,
):
    """A synthetic /sys/bus/pci/devices tree for PCI. `include=None` writes
    every attribute; otherwise only the named ones (None values skipped)."""
    if include is None:
        include = (
            "control",
            "runtime_status",
            "power_state",
            "runtime_active_time",
            "runtime_suspended_time",
            "autosuspend_delay_ms",
        )
    sys_root = tmp_path / "bus" / "pci" / "devices"
    power = sys_root / PCI / "power"
    power.mkdir(parents=True, exist_ok=True)
    values = {
        "control": control,
        "runtime_status": runtime_status,
        "power_state": power_state,
        "runtime_active_time": None if active_ms is None else str(active_ms),
        "runtime_suspended_time": None if suspended_ms is None else str(suspended_ms),
        "autosuspend_delay_ms": None if delay_ms is None else str(delay_ms),
    }
    for key in include:
        value = values.get(key)
        if value is None:
            continue
        target = sys_root / PCI / "power_state" if key == "power_state" else power / key
        _write(target, value + "\n")
    return sys_root


def _build_proc(tmp_path, *, holders=(), comm="relay-console"):
    """A synthetic /proc. Each holder is (pid, device_path, comm_name)."""
    proc_root = tmp_path / "proc"
    proc_root.mkdir(parents=True, exist_ok=True)
    for pid, device_path, name in holders:
        pid_dir = proc_root / str(pid)
        (pid_dir / "fd").mkdir(parents=True, exist_ok=True)
        _write(pid_dir / "comm", name + "\n")
        (pid_dir / "fd" / "3").symlink_to(device_path)
    return proc_root


def _build_node_root(tmp_path):
    """Synthetic /dev/dri with card0 and renderD128 device nodes."""
    node_root = tmp_path / "dev" / "dri"
    node_root.mkdir(parents=True, exist_ok=True)
    for node in ("card0", "renderD128"):
        (node_root / node).write_text("")
    return node_root


# ---------------------------------------------------------------------------
# map_drm_nodes
# ---------------------------------------------------------------------------


def test_map_drm_nodes_finds_this_cards_nodes_only(tmp_path):
    drm_root = _build_drm(tmp_path)

    nodes = map_drm_nodes(PCI, drm_root=str(drm_root))

    assert nodes == ("card0", "renderD128")
    # The other device's node and the broken symlink are both excluded.
    assert "card1" not in nodes
    assert "card2" not in nodes


def test_map_drm_nodes_unknown_and_unreadable_root(tmp_path):
    drm_root = _build_drm(tmp_path)

    assert map_drm_nodes("0000:ff:00.0", drm_root=str(drm_root)) == ()
    assert map_drm_nodes(PCI, drm_root=str(tmp_path / "no-such-root")) == ()
    assert map_drm_nodes(None, drm_root=str(drm_root)) == ()
    assert map_drm_nodes("", drm_root=str(drm_root)) == ()


# ---------------------------------------------------------------------------
# find_holders
# ---------------------------------------------------------------------------


def test_find_holders_finds_a_holder_and_ignores_elsewhere(tmp_path):
    node_root = _build_node_root(tmp_path)
    card0 = str(node_root / "card0")
    other_file = tmp_path / "somewhere" / "not-a-device.txt"
    other_file.parent.mkdir(parents=True, exist_ok=True)
    other_file.write_text("x")

    proc_root = _build_proc(
        tmp_path,
        holders=[(1234, card0, "relay-console"), (9999, str(other_file), "bash")],
    )

    holders = find_holders([card0], proc_root=str(proc_root), node_root=str(node_root))

    assert holders == (Holder(pid=1234, command="relay-console", device=card0),)


def test_find_holders_skips_an_unreadable_fd_directory(tmp_path):
    node_root = _build_node_root(tmp_path)
    card0 = str(node_root / "card0")
    proc_root = _build_proc(tmp_path, holders=[(1234, card0, "relay-console")])

    # A pid whose fd directory exists but cannot be listed.
    blocked = proc_root / "4321"
    (blocked / "fd").mkdir(parents=True, exist_ok=True)
    _write(blocked / "comm", "hidden\n")
    os.chmod(str(blocked / "fd"), 0o000)
    try:
        holders = find_holders([card0], proc_root=str(proc_root), node_root=str(node_root))
    finally:
        os.chmod(str(blocked / "fd"), 0o755)

    # The unreadable pid is skipped silently; the readable holder still shows.
    assert holders == (Holder(pid=1234, command="relay-console", device=card0),)


def test_find_holders_reads_unknown_comm_and_missing_proc(tmp_path):
    node_root = _build_node_root(tmp_path)
    card0 = str(node_root / "card0")
    proc_root = tmp_path / "proc"
    pid_dir = proc_root / "777"
    (pid_dir / "fd").mkdir(parents=True, exist_ok=True)
    (pid_dir / "fd" / "5").symlink_to(card0)

    holders = find_holders([card0], proc_root=str(proc_root), node_root=str(node_root))

    assert holders == (Holder(pid=777, command="unknown", device=card0),)
    assert find_holders([card0], proc_root=str(tmp_path / "nope"), node_root=str(node_root)) == ()


# ---------------------------------------------------------------------------
# read_pm_state
# ---------------------------------------------------------------------------


def test_read_pm_state_full_values(tmp_path):
    sys_root = _build_pm(
        tmp_path,
        control="auto",
        runtime_status="suspended",
        power_state="D3cold",
        active_ms=36_540_000,
        suspended_ms=9_135_000,
        delay_ms=5000,
    )

    state = read_pm_state(PCI, sys_root=str(sys_root))

    assert state["control"] == "auto"
    assert state["runtime_status"] == "suspended"
    assert state["power_state"] == "D3cold"
    assert state["active_ms"] == 36_540_000
    assert state["suspended_ms"] == 9_135_000
    assert state["autosuspend_delay_ms"] == 5000
    assert state["suspended_fraction"] == pytest.approx(0.2)


def test_read_pm_state_missing_files_are_none(tmp_path):
    sys_root = tmp_path / "bus" / "pci" / "devices"
    (sys_root / PCI).mkdir(parents=True, exist_ok=True)

    state = read_pm_state(PCI, sys_root=str(sys_root))

    assert state == {
        "control": None,
        "runtime_status": None,
        "power_state": None,
        "active_ms": None,
        "suspended_ms": None,
        "autosuspend_delay_ms": None,
        "suspended_fraction": None,
    }


def test_read_pm_state_zero_totals_do_not_divide_by_zero(tmp_path):
    sys_root = _build_pm(tmp_path / "zero", active_ms=0, suspended_ms=0)

    state = read_pm_state(PCI, sys_root=str(sys_root))

    assert state["active_ms"] == 0
    assert state["suspended_ms"] == 0
    assert state["suspended_fraction"] is None

    # One side missing means the fraction cannot be computed either.
    partial = _build_pm(tmp_path / "partial", include=("runtime_active_time",))
    state = read_pm_state(PCI, sys_root=str(partial))
    assert state["active_ms"] == 1000
    assert state["suspended_ms"] is None
    assert state["suspended_fraction"] is None


# ---------------------------------------------------------------------------
# diagnose: the verdict rules
# ---------------------------------------------------------------------------


def _diagnose(tmp_path, **overrides):
    """A healthy, asleep baseline with every root injected and overridable."""
    kwargs = {
        "pci_address": PCI,
        "sys_root": None,
        "proc_root": None,
        "drm_root": None,
        "node_root": None,
    }
    kwargs.update(overrides)
    if kwargs["proc_root"] is None:
        kwargs["proc_root"] = str(tmp_path / "proc")
    if kwargs["drm_root"] is None:
        kwargs["drm_root"] = str(_build_drm(tmp_path))
    if kwargs["node_root"] is None:
        kwargs["node_root"] = str(_build_node_root(tmp_path))
    if kwargs["sys_root"] is None:
        kwargs["sys_root"] = str(
            _build_pm(
                tmp_path,
                control="auto",
                runtime_status="suspended",
                power_state="D3cold",
                active_ms=1000,
                suspended_ms=9000,
            )
        )
    return diagnose(**kwargs)


def test_reason_is_non_empty_and_to_dict_is_json_everywhere(tmp_path):
    cases = [
        _diagnose(tmp_path),  # healthy asleep
        _diagnose(tmp_path, pci_address="0000:ff:00.0"),  # nothing available for the address
        _diagnose(tmp_path, guard_holding=True, pci_address="0000:ff:00.0"),
    ]

    for diagnosis in cases:
        assert isinstance(diagnosis.reason, str) and diagnosis.reason
        assert diagnosis.verdict
        json.dumps(diagnosis.to_dict())  # must not raise


def test_control_on_is_a_blocker(tmp_path):
    sys_root = _build_pm(
        tmp_path, control="on", runtime_status="active", active_ms=NEVER_SLEEP_ACTIVE_MS
    )
    diagnosis = _diagnose(tmp_path, sys_root=str(sys_root))

    assert BLOCKER_CONTROL in diagnosis.blockers
    assert diagnosis.can_sleep is False
    assert diagnosis.reason
    assert "control" in diagnosis.reason


def test_holders_are_named_by_pid_and_command_in_the_reason(tmp_path):
    node_root = _build_node_root(tmp_path)
    proc_root = _build_proc(
        tmp_path,
        holders=[
            (4321, str(node_root / "renderD128"), "relay-console"),
            (8765, str(node_root / "card0"), "punktfunk-host"),
        ],
    )
    diagnosis = _diagnose(tmp_path, proc_root=str(proc_root), node_root=str(node_root))

    assert BLOCKER_PROCESS in diagnosis.blockers
    assert len(diagnosis.holders) == 2
    # An open descriptor is a candidate, not proof of the cause: this hardware
    # was measured to suspend around a permanently-open render node, so the
    # tool must not claim to know why the card is awake.
    assert diagnosis.can_sleep is None
    assert diagnosis.verdict == "held open, cause unproven"
    for holder in diagnosis.holders:
        assert f"pid {holder.pid}" in diagnosis.reason
        assert holder.command in diagnosis.reason
    assert "not proof" in diagnosis.reason


def test_connected_and_enabled_display_is_a_blocker(tmp_path):
    drm_root = _build_drm(tmp_path, connectors=(("card0-DP-1", "connected", "enabled"),))
    diagnosis = _diagnose(tmp_path, drm_root=str(drm_root))

    assert diagnosis.connected_display is True
    assert BLOCKER_DISPLAY in diagnosis.blockers
    assert diagnosis.can_sleep is False
    assert diagnosis.reason


def test_disconnected_display_is_not_a_blocker(tmp_path):
    diagnosis = _diagnose(tmp_path)  # default connectors: disconnected / disabled

    assert diagnosis.connected_display is False
    assert BLOCKER_DISPLAY not in diagnosis.blockers


def test_guard_holding_is_reported_as_protective(tmp_path):
    diagnosis = _diagnose(tmp_path, guard_holding=True)

    assert BLOCKER_GUARD in diagnosis.blockers
    assert diagnosis.can_sleep is False
    assert "protective" in diagnosis.reason
    assert "intentional" in diagnosis.reason


def test_no_blockers_but_never_suspends_is_unexplained(tmp_path):
    sys_root = _build_pm(
        tmp_path,
        control="auto",
        runtime_status="active",
        power_state="D0",
        active_ms=NEVER_SLEEP_ACTIVE_MS,
        suspended_ms=NEVER_SLEEP_SUSPENDED_MS,
        delay_ms=5000,
    )
    diagnosis = _diagnose(tmp_path, sys_root=str(sys_root))

    # The whole point: no clean bill of health the evidence does not support.
    assert BLOCKER_UNKNOWN in diagnosis.blockers
    assert diagnosis.can_sleep is None
    assert diagnosis.verdict == "no cause found"
    assert "no cause was found" in diagnosis.reason
    assert "autosuspend" in diagnosis.reason
    assert "single sample" in diagnosis.reason


def test_healthy_asleep_card_can_sleep(tmp_path):
    diagnosis = _diagnose(tmp_path)  # suspended / D3cold / 90% suspended

    assert diagnosis.blockers == ()
    assert diagnosis.can_sleep is True
    assert diagnosis.verdict == "asleep"
    assert diagnosis.reason


def test_recently_suspended_card_can_sleep_even_when_active_now(tmp_path):
    sys_root = _build_pm(
        tmp_path,
        control="auto",
        runtime_status="active",
        power_state="D0",
        active_ms=1000,
        suspended_ms=9000,
    )
    diagnosis = _diagnose(tmp_path, sys_root=str(sys_root))

    assert diagnosis.blockers == ()
    assert diagnosis.can_sleep is True
    assert diagnosis.verdict == "sleeps when idle"
    assert diagnosis.reason


def test_active_with_no_history_yet_is_not_a_pass(tmp_path):
    sys_root = _build_pm(
        tmp_path,
        control="auto",
        runtime_status="active",
        power_state="D0",
        active_ms=10,  # tiny: has not been idle long enough to judge
        suspended_ms=0,
    )
    diagnosis = _diagnose(tmp_path, sys_root=str(sys_root))

    assert diagnosis.can_sleep is None
    assert diagnosis.verdict == "not asleep"
    assert diagnosis.reason


def test_nothing_available_is_honest_unknown(tmp_path):
    diagnosis = diagnose(
        pci_address=PCI,
        sys_root=str(tmp_path / "missing-sys"),
        proc_root=str(tmp_path / "missing-proc"),
        drm_root=str(tmp_path / "missing-drm"),
        node_root=str(tmp_path / "missing-dev"),
    )

    assert diagnosis.drm_nodes == ()
    assert diagnosis.can_sleep is None
    assert BLOCKER_UNKNOWN in diagnosis.blockers
    assert diagnosis.verdict == "state unknown"
    assert diagnosis.reason
    json.dumps(diagnosis.to_dict())


def test_unreadable_fd_directory_is_stated_as_a_blind_spot(tmp_path):
    node_root = _build_node_root(tmp_path)
    proc_root = _build_proc(tmp_path, holders=[])
    blocked = proc_root / "2222"
    (blocked / "fd").mkdir(parents=True, exist_ok=True)
    _write(blocked / "comm", "hidden\n")
    os.chmod(str(blocked / "fd"), 0o000)
    try:
        truly_unreadable = False
        try:
            os.listdir(str(blocked / "fd"))
        except OSError:
            truly_unreadable = True

        diagnosis = _diagnose(tmp_path, proc_root=str(proc_root), node_root=str(node_root))
    finally:
        os.chmod(str(blocked / "fd"), 0o755)

    assert diagnosis.reason
    if truly_unreadable:
        assert "Blind spot" in diagnosis.reason


def test_unsized_active_time_does_not_trigger_the_unknown_rule(tmp_path):
    sys_root = _build_pm(
        tmp_path,
        control="auto",
        runtime_status="active",
        power_state="D0",
        active_ms=MIN_ACTIVE_MS_FOR_NEVER_SUSPENDED - 1,
        suspended_ms=0,
    )
    diagnosis = _diagnose(tmp_path, sys_root=str(sys_root))

    assert BLOCKER_UNKNOWN not in diagnosis.blockers
    assert diagnosis.can_sleep is None


# ---------------------------------------------------------------------------
# GUI page
# ---------------------------------------------------------------------------

pytest.importorskip("pytestqt")

from client.ui.widgets.pm_page import PmPage  # noqa: E402


def _gui_case(tmp_path, *, runtime_status="suspended", power_state="D3cold"):
    """A complete synthetic world a PmPage can be driven against."""
    drm_root = _build_drm(tmp_path)
    node_root = _build_node_root(tmp_path)
    sys_root = _build_pm(
        tmp_path,
        control="auto",
        runtime_status=runtime_status,
        power_state=power_state,
        active_ms=1000,
        suspended_ms=9000,
    )
    proc_root = _build_proc(
        tmp_path, holders=[(1234, str(node_root / "renderD128"), "relay-console")]
    )
    return {
        "pci_address": PCI,
        "sys_root": str(sys_root),
        "proc_root": str(proc_root),
        "drm_root": str(drm_root),
        "node_root": str(node_root),
    }


def _make_page(case) -> PmPage:
    return PmPage(
        pci_address=case["pci_address"],
        sys_root=case["sys_root"],
        proc_root=case["proc_root"],
        drm_root=case["drm_root"],
        node_root=case["node_root"],
    )


def test_pm_page_renders_synthetic_data(qtbot, tmp_path):
    page = _make_page(_gui_case(tmp_path))
    qtbot.addWidget(page)

    page.refresh()

    assert page.row_value("PCI address") == PCI
    assert "card0" in page.row_value("DRM nodes")
    assert "renderD128" in page.row_value("DRM nodes")
    assert page.row_value("control") == "auto"
    assert page.row_value("runtime status") == "suspended"
    assert page.row_value("power state") == "D3cold"
    assert page.row_value("Suspended share").endswith("%")
    assert page.row_value("Autosuspend delay") == "5000 ms"
    assert page.row_value("Connected display") == "no"
    assert page.row_value("Can sleep") == "unknown"  # an open fd is not proof
    assert page.row_value("Verdict") == "held open, cause unproven"
    assert page.holders_table.rowCount() == 1
    pid_item = page.holders_table.item(0, 0)
    command_item = page.holders_table.item(0, 1)
    assert pid_item is not None and pid_item.text() == "1234"
    assert command_item is not None and command_item.text() == "relay-console"
    assert BLOCKER_PROCESS in page.blockers_label.text()
    assert page.reason_label.text()
    assert "pid 1234" in page.reason_label.text()


def test_pm_page_refresh_button_re_diagnoses(qtbot, tmp_path):
    case = _gui_case(tmp_path)
    page = _make_page(case)
    qtbot.addWidget(page)

    page.refresh()
    assert page.row_value("Verdict") == "held open, cause unproven"

    # Clear the holder and make the card healthy asleep, then click Refresh.
    holders_dir = os.path.join(case["proc_root"], "1234")
    os.rename(holders_dir, holders_dir + ".gone")
    _write(pathlib.Path(case["sys_root"]) / PCI / "power" / "runtime_status", "suspended\n")

    page.refresh_button.click()

    assert page.row_value("Verdict") == "asleep"
    assert page.row_value("Can sleep") == "yes"
    assert page.holders_table.rowCount() == 0


def test_pm_page_renders_with_nothing_available(qtbot, tmp_path):
    page = PmPage(
        pci_address=None,
        sys_root=str(tmp_path / "missing-sys"),
        proc_root=str(tmp_path / "missing-proc"),
        drm_root=str(tmp_path / "missing-drm"),
        node_root=str(tmp_path / "missing-dev"),
    )
    qtbot.addWidget(page)

    page.refresh()
    assert page.reason_label.text()
    assert page.row_value("Verdict") == "state unknown"
    assert page.row_value("Can sleep") == "unknown"
    assert page.holders_table.rowCount() == 0

    # Refreshing a second time still works and still explains itself.
    page.refresh()
    assert page.reason_label.text()


def test_pm_page_explains_an_unexplained_awake_card(qtbot, tmp_path):
    case = _gui_case(tmp_path)
    case["sys_root"] = str(
        _build_pm(
            tmp_path,
            control="auto",
            runtime_status="active",
            power_state="D0",
            active_ms=NEVER_SLEEP_ACTIVE_MS,
            suspended_ms=NEVER_SLEEP_SUSPENDED_MS,
        )
    )
    case["proc_root"] = str(tmp_path / "empty-proc")
    page = _make_page(case)
    qtbot.addWidget(page)

    page.refresh()

    assert page.row_value("Verdict") == "no cause found"
    assert page.row_value("Can sleep") == "unknown"
    assert BLOCKER_UNKNOWN in page.blockers_label.text()
    assert page.reason_label.text()

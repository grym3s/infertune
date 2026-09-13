"""Runtime power-management diagnosis: can this GPU actually reach D3cold
right now, and if not, who or what is stopping it.

This module exists because working that out by hand takes about fifteen
commands. It gathers the same facts in one pass and turns them into a
verdict a person can read: the DRM nodes that belong to a PCI address, the
raw power-management state, every process holding the device node open, and
whether a display is lit on one of this card's connectors.

It is deliberately pure and read-only: no GUI, no network, no writes, no
signals, and (beyond the stamp helper in `shared.protocol`, which is the one
definition of the read-back timestamp format) nothing but the standard
library. Every path root is a keyword argument so a test can point it at a
synthetic tree and never touch the real machine.

The one rule that matters is honesty about an unexplained result. A card
that reports `suspended` once is not proof it can sleep, and a card that has
been awake for hours with no named blocker is *not* a clean bill of health:
that case reports `BLOCKER_UNKNOWN`, `can_sleep=None`, and the reason says
plainly that no cause was found rather than inventing a pass. A single
sample cannot see a process that opens the device and closes it again faster
than the autosuspend delay, and that blind spot is stated, not hidden.

The second rule is that an open device node is evidence, not a verdict. This
hardware was measured to suspend around a process that keeps the render node
open permanently, so BLOCKER_PROCESS is reported as a candidate to test, and a
card whose only finding is an open descriptor gets `can_sleep=None` and the
verdict "held open, cause unproven" rather than a confident claim about what is
at fault.
"""

from __future__ import annotations

import dataclasses
import os
import time
from dataclasses import dataclass

from shared.protocol import verification_stamp

# -- blocker kinds -----------------------------------------------------------

#: A process has one of this card's device nodes open. This is a CANDIDATE
#: signal, not proof: an open descriptor alone was measured not to prevent
#: D3cold on this hardware (an inference server keeps the render node open
#: permanently while the card still suspends around it). Reported so a user can
#: test it, never as the verdict.
BLOCKER_PROCESS = "process-holds-device"

#: A display is connected and enabled on one of this card's connectors.
BLOCKER_DISPLAY = "display-connected"

#: The tuner's own VRAM eviction guard is holding the card awake on purpose.
BLOCKER_GUARD = "eviction-guard-holding"

#: No blocker was found, yet the card is not sleeping: unexplained.
BLOCKER_UNKNOWN = "unexplained"

#: Runtime power management is switched off by the operator (`control` is
#: `on`), so nothing can ever runtime-suspend the card.
BLOCKER_CONTROL = "runtime-pm-disabled"

#: Below this suspended share of the total runtime, the card is treated as
#: having effectively never suspended (30 seconds in 10 hours reads as 0.08%).
SUSPENDED_FRACTION_THRESHOLD = 0.05

#: `active_ms` at least this large is what makes "never suspended" meaningful
#: rather than a card that simply has not been idle yet.
MIN_ACTIVE_MS_FOR_NEVER_SUSPENDED = 60_000

#: Default path roots (the real machine). All overridable per call.
DEFAULT_SYS_ROOT = "/sys/bus/pci/devices"
DEFAULT_PROC_ROOT = "/proc"
DEFAULT_DRM_ROOT = "/sys/class/drm"
DEFAULT_NODE_ROOT = "/dev/dri"


@dataclass(frozen=True)
class Holder:
    """One process holding one of this card's device nodes open."""

    pid: int
    command: str
    device: str

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class PmDiagnosis:
    """One read-only assessment of whether a card can reach D3cold.

    Every measurement that could not be read is None, never a zero. `reason`
    is a readable sentence in every branch and is never empty. `can_sleep` is
    True only when no blocker was found *and* the card is currently asleep or
    has a real suspend history; otherwise it is False (a blocker is in the
    way) or None (the evidence does not support either answer).
    """

    pci_address: str
    drm_nodes: tuple[str, ...]
    control: str | None
    runtime_status: str | None
    power_state: str | None
    active_ms: int | None
    suspended_ms: int | None
    autosuspend_delay_ms: int | None
    suspended_fraction: float | None
    holders: tuple[Holder, ...]
    connected_display: bool | None
    blockers: tuple[str, ...]
    can_sleep: bool | None
    verdict: str
    reason: str
    #: When this diagnosis was measured, as an ISO 8601 local-time stamp
    #: (`shared.protocol.verification_stamp`), or None for a hand-built
    #: diagnosis (the function always stamps it). This is a value this
    #: client read from the device itself, so it must travel with the moment
    #: it was read: a consumer that forwards the number without this stamp
    #: can only present it as current, however old it is.
    measured_at: str | None = None

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


# -- small read-only helpers -------------------------------------------------


def _read_text(path: str) -> str | None:
    """The stripped contents of `path`, or None when it cannot be read.

    Never raises: a missing, unreadable or non-text file is simply unknown.
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except (OSError, ValueError):
        return None


def _read_int(path: str) -> int | None:
    """The integer in `path`, or None when it is absent or not a number."""
    text = _read_text(path)
    if text is None:
        return None
    try:
        return int(text.strip())
    except ValueError:
        return None


def format_duration_ms(value: int | None) -> str:
    """Render a millisecond count readably, or the literal ``unknown``."""
    if value is None:
        return "unknown"
    seconds = value / 1000.0
    if seconds < 1.0:
        return f"{value} ms"
    if seconds < 60.0:
        return f"{seconds:.1f} s"
    minutes = seconds / 60.0
    if minutes < 60.0:
        return f"{minutes:.1f} min"
    return f"{minutes / 60.0:.1f} h"


def _is_low_power_state(power_state: str | None) -> bool:
    """True when a `power_state` reading names a suspended (D3) state."""
    if not power_state:
        return False
    return power_state.upper().startswith("D3")


# -- DRM node mapping --------------------------------------------------------


def map_drm_nodes(pci_address, *, drm_root: str = DEFAULT_DRM_ROOT) -> tuple[str, ...]:
    """The DRM node names that belong to `pci_address`, sorted.

    For every entry under `drm_root` (card0, card0-DP-1, renderD128, and so
    on) the symlink `drm_root/<entry>/device` is resolved and its final path
    component compared with `pci_address`. Only real card and render nodes
    have such a link, and connectors resolve through their card, so anything
    that does not match is dropped. An unknown address, an unreadable root or
    a broken link yields an empty tuple rather than an exception.
    """
    if not pci_address:
        return ()
    try:
        entries = os.listdir(drm_root)
    except OSError:
        return ()

    found: list[str] = []
    for entry in entries:
        device_link = os.path.join(drm_root, entry, "device")
        try:
            target = os.path.realpath(device_link)
        except OSError:
            continue
        # A broken or dangling link resolves lexically; only a target that
        # actually exists names a real device.
        if not os.path.exists(target):
            continue
        if os.path.basename(target) == pci_address:
            found.append(entry)
    return tuple(sorted(found))


def first_card_address(*, drm_root: str = DEFAULT_DRM_ROOT) -> str | None:
    """The PCI address of the first real card node under `drm_root`.

    Used only to pick a default target when the caller injected no address.
    Returns None when no card node is present or readable.
    """
    try:
        entries = sorted(os.listdir(drm_root))
    except OSError:
        return None
    for entry in entries:
        if not entry.startswith("card") or "-" in entry:
            continue
        try:
            target = os.path.realpath(os.path.join(drm_root, entry, "device"))
        except OSError:
            continue
        if target:
            return os.path.basename(target)
    return None


# -- device holders ----------------------------------------------------------


def _wanted_realpaths(device_paths, node_root: str) -> dict:
    """Map every resolved form of each device path back to the given path.

    Both the path as handed in and its alias under `node_root` are resolved,
    so a caller can pass either a full `/dev/dri/...` path or a bare node
    name and still match a process's file descriptors.
    """
    wanted: dict[str, str] = {}
    for device in device_paths:
        if not device:
            continue
        try:
            wanted[os.path.realpath(device)] = device
        except OSError:
            continue
        alias = os.path.join(node_root, os.path.basename(device))
        if alias != device:
            try:
                wanted[os.path.realpath(alias)] = device
            except OSError:
                continue
    return wanted


def _scan_proc(device_paths, *, proc_root: str, node_root: str) -> tuple[tuple[Holder, ...], int]:
    """Return (holders, unreadable_fd_dirs) for the given device paths.

    A process whose fd directory cannot be listed is skipped silently (its
    files might hold the device, but this pass cannot see them); the count is
    returned so the caller can state it as a possible blind spot.
    """
    wanted = _wanted_realpaths(device_paths, node_root)
    holders: dict[tuple[int, str], Holder] = {}
    unreadable = 0

    try:
        entries = os.listdir(proc_root)
    except OSError:
        return (), 0

    for name in sorted(entries):
        if not name.isdigit():
            continue
        pid = int(name)
        fd_dir = os.path.join(proc_root, name, "fd")
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            # Only an fd directory that exists but cannot be listed is a
            # blind spot (a kernel thread has none at all, which is normal).
            if os.path.isdir(fd_dir):
                unreadable += 1
            continue
        command = _read_text(os.path.join(proc_root, name, "comm")) or "unknown"
        for fd in fds:
            try:
                target = os.path.realpath(os.path.join(fd_dir, fd))
            except OSError:
                continue
            device = wanted.get(target)
            if device is None:
                continue
            holders[(pid, device)] = Holder(pid=pid, command=command, device=device)

    return tuple(holders[key] for key in sorted(holders)), unreadable


def find_holders(
    device_paths, *, proc_root: str = DEFAULT_PROC_ROOT, node_root: str = DEFAULT_NODE_ROOT
) -> tuple[Holder, ...]:
    """One `Holder` per (pid, device) whose file descriptors reach the device.

    Every `proc_root/<pid>/fd/*` symlink is resolved and compared with the
    resolved device paths. A process whose fd directory is unreadable is
    skipped silently rather than raising, which is why the caller should
    state that blind spot in its reasoning. The process name comes from
    `proc_root/<pid>/comm`, or "unknown" when that cannot be read.
    """
    holders, _unreadable = _scan_proc(device_paths, proc_root=proc_root, node_root=node_root)
    return holders


# -- raw power-management state ----------------------------------------------


def read_pm_state(pci_address, *, sys_root: str = DEFAULT_SYS_ROOT) -> dict:
    """The raw runtime-PM values for a PCI address, each None when absent.

    Reads only the attributes this machine actually has: `power/control`,
    `power/runtime_status`, `power_state`, the two cumulative times, and
    `power/autosuspend_delay_ms`. `suspended_fraction` is derived from the
    two times and is None when neither is readable or their total is zero
    (no division by zero, and no invented value).
    """
    state: dict[str, object] = {
        "control": None,
        "runtime_status": None,
        "power_state": None,
        "active_ms": None,
        "suspended_ms": None,
        "autosuspend_delay_ms": None,
        "suspended_fraction": None,
    }
    if not pci_address:
        return state

    device_dir = os.path.join(sys_root, pci_address)
    power_dir = os.path.join(device_dir, "power")
    state["control"] = _read_text(os.path.join(power_dir, "control"))
    state["runtime_status"] = _read_text(os.path.join(power_dir, "runtime_status"))
    state["power_state"] = _read_text(os.path.join(device_dir, "power_state"))
    state["autosuspend_delay_ms"] = _read_int(os.path.join(power_dir, "autosuspend_delay_ms"))

    active_ms = _read_int(os.path.join(power_dir, "runtime_active_time"))
    suspended_ms = _read_int(os.path.join(power_dir, "runtime_suspended_time"))
    state["active_ms"] = active_ms
    state["suspended_ms"] = suspended_ms
    if active_ms is not None and suspended_ms is not None:
        total = active_ms + suspended_ms
        if total > 0:
            state["suspended_fraction"] = suspended_ms / total
    return state


def _connected_display(drm_root: str, card_nodes: tuple[str, ...]) -> bool | None:
    """Whether a connected and enabled display sits on one of this card's
    connectors. None when this card has no readable connectors at all."""
    if not card_nodes:
        return None
    try:
        entries = sorted(os.listdir(drm_root))
    except OSError:
        return None

    found_any = False
    connected = False
    for entry in entries:
        for card in card_nodes:
            if not entry.startswith(card + "-"):
                continue
            found_any = True
            status = _read_text(os.path.join(drm_root, entry, "status"))
            enabled = _read_text(os.path.join(drm_root, entry, "enabled"))
            if status == "connected" and enabled == "enabled":
                connected = True
    if not found_any:
        return None
    return connected


# -- the diagnosis -----------------------------------------------------------


def _has_any_state(state: dict) -> bool:
    """True when at least one of the core power-management values was read."""
    for key in ("control", "runtime_status", "power_state", "active_ms", "suspended_ms"):
        if state.get(key) is not None:
            return True
    return False


def _blind_spot_sentence(unreadable_fd_dirs: int) -> str:
    if unreadable_fd_dirs <= 0:
        return ""
    return (
        f" Blind spot: the fd directories of {unreadable_fd_dirs} process(es) could not be "
        "read, so a holder could be hidden there."
    )


def diagnose(
    *,
    pci_address,
    sys_root: str = DEFAULT_SYS_ROOT,
    proc_root: str = DEFAULT_PROC_ROOT,
    drm_root: str = DEFAULT_DRM_ROOT,
    node_root: str = DEFAULT_NODE_ROOT,
    guard_holding: bool | None = None,
) -> PmDiagnosis:
    """Diagnose whether this card can reach D3cold right now, and why not.

    Read-only. `guard_holding=True` records the tuner's own eviction guard as
    a blocker, but explains it as intentional and protective rather than a
    fault. `reason` is a readable sentence in every branch, and names every
    holder by pid and command so "something is holding the GPU" is never the
    whole story.
    """
    nodes = map_drm_nodes(pci_address, drm_root=drm_root)
    device_paths = tuple(os.path.join(node_root, node) for node in nodes)
    holders, unreadable_fd_dirs = _scan_proc(device_paths, proc_root=proc_root, node_root=node_root)
    state = read_pm_state(pci_address, sys_root=sys_root)
    connected_display = _connected_display(drm_root, nodes)

    control = state["control"]
    runtime_status = state["runtime_status"]
    power_state = state["power_state"]
    active_ms = state["active_ms"]
    suspended_ms = state["suspended_ms"]
    delay_ms = state["autosuspend_delay_ms"]
    fraction = state["suspended_fraction"]

    blockers: list[str] = []
    problems: list[str] = []

    if control == "on":
        blockers.append(BLOCKER_CONTROL)
        problems.append(
            "runtime power management is switched off (power/control reads \"on\"), which an "
            "operator or a program set and which stops the card from ever suspending"
        )
    if guard_holding is True:
        blockers.append(BLOCKER_GUARD)
        problems.append(
            "the VRAM eviction guard is holding the card awake on purpose, which is intentional "
            "and protective rather than a fault (a D3cold eviction with a model overflowing the "
            "GTT is what freezes the machine)"
        )
    if connected_display is True:
        blockers.append(BLOCKER_DISPLAY)
        problems.append(
            "a display is connected and enabled on one of this card's connectors, and a lit "
            "output keeps the GPU powered"
        )
    holder_note = ""
    if holders:
        blockers.append(BLOCKER_PROCESS)
        named = "; ".join(
            f"pid {holder.pid} ({holder.command}) on {holder.device}" for holder in holders
        )
        holder_note = (
            f" {len(holders)} process(es) have one of this card's device nodes open: {named}."
            " That is a candidate, not proof: an open descriptor alone was measured NOT to"
            " prevent D3cold on this hardware, since a server keeps the render node open"
            " permanently and the card still suspends around it. What does take a"
            " power-management reference is the act of opening a node and reads of"
            " PM-referencing sysfs files, and one sample cannot see either, so treat these as"
            " something to test by closing rather than as the cause."
        )

    blind_spot = _blind_spot_sentence(unreadable_fd_dirs)

    if problems:
        can_sleep: bool | None = False
        verdict = "held awake"
        reason = (
            "The card cannot reach D3cold right now: "
            + "; ".join(problems)
            + "."
            + holder_note
            + blind_spot
        )
    elif holders:
        can_sleep = None
        verdict = "held open, cause unproven"
        reason = (
            "The card is not asleep and no proven blocker was found, but this is not a clean"
            " result either." + holder_note + blind_spot
        )
    elif not _has_any_state(state):
        blockers = [BLOCKER_UNKNOWN]
        can_sleep = None
        verdict = "state unknown"
        reason = (
            "No blocker was identified, but the card's runtime power state could not be read at "
            "all, so it is not possible to say whether it can reach D3cold. Check the PCI "
            "address and that the sysfs path roots are readable." + blind_spot
        )
    else:
        currently_asleep = runtime_status == "suspended" or _is_low_power_state(power_state)
        recently_suspended = fraction is not None and fraction >= SUSPENDED_FRACTION_THRESHOLD
        never_suspended = (
            fraction is not None
            and fraction < SUSPENDED_FRACTION_THRESHOLD
            and active_ms is not None
            and active_ms >= MIN_ACTIVE_MS_FOR_NEVER_SUSPENDED
        )
        if currently_asleep:
            can_sleep = True
            verdict = "asleep"
            reason = (
                "The card is asleep right now (runtime status "
                f"{runtime_status or 'unknown'}, power state {power_state or 'unknown'}), nothing "
                "is holding it awake, so it can reach D3cold." + blind_spot
            )
        elif recently_suspended:
            can_sleep = True
            verdict = "sleeps when idle"
            reason = (
                f"The card is active now, but it has already spent {fraction:.1%} of its runtime "
                "suspended, so it can and does reach D3cold when idle. Nothing is holding it "
                "awake." + blind_spot
            )
        elif never_suspended:
            blockers = [BLOCKER_UNKNOWN]
            can_sleep = None
            verdict = "no cause found"
            delay_text = (
                f"{delay_ms} ms" if delay_ms is not None else "unknown (autosuspend_delay_ms unreadable)"
            )
            reason = (
                "No blocker was identified, but the card has effectively never suspended: it has "
                f"been active for {format_duration_ms(active_ms)} and suspended for "
                f"{format_duration_ms(suspended_ms)}. No process held the device open and no "
                "display was connected at this sample, so no cause was found for it. A process "
                f"that opens the device and closes it again faster than the {delay_text} autosuspend "
                "delay would be invisible to a single sample; watching over a longer window, or "
                "raising the autosuspend delay, is what would catch it. Treat this as an open "
                "question, not a clean result." + blind_spot
            )
        else:
            can_sleep = None
            verdict = "not asleep"
            reason = (
                "The card is not asleep and there is not enough suspend history to say whether it "
                "can reach D3cold; nothing is holding it awake at this sample. Check again after a "
                "period of idle." + blind_spot
            )

    return PmDiagnosis(
        pci_address=pci_address if isinstance(pci_address, str) else "",
        drm_nodes=nodes,
        control=control,
        runtime_status=runtime_status,
        power_state=power_state,
        active_ms=active_ms,
        suspended_ms=suspended_ms,
        autosuspend_delay_ms=delay_ms,
        suspended_fraction=fraction,
        holders=holders,
        connected_display=connected_display,
        blockers=tuple(blockers),
        can_sleep=can_sleep,
        verdict=verdict,
        reason=reason,
        measured_at=verification_stamp(time.time()),
    )

"""PM-safe VRAM-in-use measurement, aggregated from the kernel's DRM fdinfo
blocks under `/proc/<pid>/fdinfo/<fd>`.

Why this module exists (docs/SAFETY.md S2/S7): reading the amdgpu
`mem_info_vram_used` sysfs attribute takes a runtime-PM reference and re-arms
the card's 5 s autosuspend timer, so a caller that reads it once a second can
hold the card in D0 forever. Measured on the target hardware: with the daemon
stopped the card slept about 100 percent of a 60 s window, while with the
daemon running (no telemetry subscribers) it slept 0 ms of 90 s and stayed
`status=active`, `power_state=D0`, fan 2044 RPM. The DRM fdinfo blocks
describe the same clients' VRAM without touching the device at all, so this
source is safe to read at any rate and at any time, including while the card
is runtime-suspended.

Fields (Linux 6.x amdgpu DRM fdinfo):

    drm-pdev:        0000:03:00.0   PCI device the client belongs to
    drm-client-id:   34             the DRM file's client id
    drm-total-vram:  4096 KiB       VRAM attributed to this client (preferred)
    drm-memory-vram: 512 KiB        VRAM currently resident (fallback)

Pitfalls this parser handles (the sibling `r9700-tunerd` daemon has used the
same aggregation correctly for months):

- Count each `drm-client-id` once. One client can appear on many fds (its
  render node, its card node, a duplicated fd), so summing per fd would
  multiply its usage. The largest value seen for a client wins.
- A missing field is unknown, never zero. A client whose block carries
  neither VRAM field is not counted as 0; a scan that found DRM fds but could
  not attribute any of them to a device (`drm-pdev` absent from every block)
  or could not read the fdinfo of DRM fds it did find is unknown (`None` plus
  a reason) rather than a fabricated "the card is idle". Zero is reported
  only when the scan was complete: every process was looked at, and no client
  fd for that device was open (the case that lets a hold be dropped once the
  client that caused it exits).
- Reading `/proc` never opens `/dev/dri/*`: only `readlink()` of the fd and
  `read_text()` of its fdinfo block, per docs/SAFETY.md S2.
- Every failure is per item and never raises: a process can exit mid-scan, a
  fd can be closed between readdir and readlink, and `/proc` itself can be
  unreadable. None of those may end the daemon.

THE RESIDUAL BLIND SPOT, which every caller has to know about
------------------------------------------------------------
This is not the same quantity the guard used to measure, and it is smaller.
`mem_info_vram_used` is the device-wide allocation: scanout and display
buffers, kernel allocations, and buffers whose owning client no longer has a
live file descriptor. This module sums per-client `drm-total-vram` instead,
so anything the kernel does not attribute to a live DRM client is missing,
and so is every client that exposes no `drm-` fields at all. Verified on the
target machine: a process allocating through ROCm/KFD (the live llama-server
holding the R9700) publishes NO `drm-` fields, so the aggregate is blind to
exactly the AI workloads this project exists for. Measured side by side on
that card while idle: this aggregate reported 831,488 bytes where
`mem_info_vram_used` reported 59,912,192 bytes.

The error direction is therefore always UNDER-measurement. Every value this
module returns is a LOWER BOUND, which is why `VramInUseMeasurement.complete`
exists and why the reason string says so: the guard may engage a hold on a
lower bound (the truth is at least that large) but must never release one on
a partial measurement. Closing the gap needs coverage, not a different
threshold: see the opt-in `EVICT_GUARD_CONFIRM_S` confirm in
`daemon/config.py` and docs/SAFETY.md S7.
"""

from __future__ import annotations

import pathlib

from daemon.drivers.base import VramInUseMeasurement

#: Where the process table lives. Injectable so tests can point the parser at
#: a synthetic tree instead of the machine's real `/proc`.
PROC_ROOT = pathlib.Path("/proc")

#: An fd is a DRM client fd when its symlink target points into this tree.
DRM_FD_TARGET_PREFIX = "/dev/dri/"

BYTES_PER_KIB = 1024

#: Name this source reports in `VramInUseMeasurement.sources`.
SOURCE_NAME = "procfs-drm-fdinfo"

#: The residual blind spot, in the words the daemon logs and the UI shows.
#: Deliberately part of every reason string this module returns, so nobody
#: can read the number as a device-wide total (see the module docstring).
BLIND_SPOT_NOTE = (
    "a lower bound: clients allocating through ROCm/KFD expose no drm- fields, and "
    "device-wide allocations (scanout, display, kernel) belong to no client, so "
    "neither is counted"
)

_FIELD_PDEV = "drm-pdev"
_FIELD_CLIENT_ID = "drm-client-id"
_FIELD_TOTAL_VRAM = "drm-total-vram"
_FIELD_MEMORY_VRAM = "drm-memory-vram"


def parse_kib(value: str) -> int | None:
    """Parse a DRM fdinfo byte count like "4096 KiB" into 4096, else None.

    None means "this field is not a byte count I can trust", never 0: a
    truncated or reworded field must not be summed as zero.
    """
    parts = value.split()
    if not parts:
        return None
    try:
        kib = int(parts[0])
    except ValueError:
        return None
    if kib < 0:
        return None
    return kib


def _parse_fdinfo_block(text: str) -> tuple[str | None, str | None, int | None]:
    """Parse one fdinfo block into `(drm-pdev, drm-client-id, KiB)`.

    KiB is `drm-total-vram` when the block carries it, otherwise
    `drm-memory-vram`, otherwise None (a missing field is unknown, never
    zero). A repeated field keeps the last value, matching the kernel's
    single-block-per-fd format.
    """
    pdev: str | None = None
    client_id: str | None = None
    total_kib: int | None = None
    memory_kib: int | None = None
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        if not separator:
            continue
        key = key.strip()
        value = value.strip()
        if key == _FIELD_PDEV:
            pdev = value
        elif key == _FIELD_CLIENT_ID:
            client_id = value
        elif key == _FIELD_TOTAL_VRAM:
            total_kib = parse_kib(value)
        elif key == _FIELD_MEMORY_VRAM:
            memory_kib = parse_kib(value)
    kib = total_kib if total_kib is not None else memory_kib
    return pdev, client_id, kib


def measure_vram_in_use_bytes(
    pci_addr: str,
    *,
    proc_root: pathlib.PurePath | str = PROC_ROOT,
    fd_target_prefix: str = DRM_FD_TARGET_PREFIX,
) -> VramInUseMeasurement:
    """Measure the VRAM in use on `pci_addr` in bytes, reading only procfs.

    Returns a `VramInUseMeasurement`: `.bytes` is the summed VRAM of every
    unique DRM client of that device (0 when the scan is complete and no
    client has the device open), or None when that cannot be honestly
    measured, with `.reason` always explaining which it is.

    `.complete` is True only when the scan covered everything it found: every
    process fd directory listed, every DRM fdinfo block read, every block
    carrying both an attribution (`drm-pdev` plus `drm-client-id`) and a VRAM
    field. A DRM fd whose block carries no `drm-` fields at all, which is how
    a ROCm/KFD client appears, makes the result incomplete: it is an
    unattributable client that may be holding any amount of VRAM. Even a
    complete result is still a lower bound on device-wide usage, per
    `BLIND_SPOT_NOTE` and the module docstring.
    """
    proc_root = pathlib.Path(proc_root)
    try:
        entries = list(proc_root.iterdir())
    except OSError as exc:
        return VramInUseMeasurement(
            None, f"the process table under {proc_root} could not be listed ({exc})"
        )

    #: Largest KiB seen per unique DRM client id of this device.
    clients: dict[str, int] = {}
    #: Client ids of this device whose block carries no VRAM field at all.
    fieldless_clients: set[str] = set()
    #: DRM fds found for this scan, whether or not their block was readable.
    drm_fds_seen = 0
    #: DRM fds whose fdinfo block exists but could not be read.
    unreadable_blocks = 0
    #: fdinfo blocks that were read and parsed, successfully.
    blocks_parsed = 0
    #: Process fd directories that could not be listed, so the scan may have
    #: missed clients and must not claim the card is idle.
    unreadable_fd_dirs = 0
    #: Whether any fdinfo block at all carried `drm-pdev`. Without it no
    #: client can be attributed to a device, so the whole scan is unknown.
    pdev_seen = False
    #: DRM fdinfo blocks that were read but carry no usable attribution
    #: (`drm-pdev` or `drm-client-id` missing). This is how a ROCm/KFD client
    #: shows up: a live DRM fd whose block has no `drm-` fields at all. Such
    #: a client may hold any amount of VRAM on this device, so its presence
    #: makes the scan incomplete rather than being silently ignored.
    unattributed_blocks = 0

    for entry in entries:
        if not entry.name.isdigit():
            continue
        fd_dir = entry / "fd"
        try:
            fds = list(fd_dir.iterdir())
        except FileNotFoundError:
            # The process exited between readdir and here: it holds no DRM
            # fd any more, so there is nothing of its to measure.
            continue
        except OSError:
            # Permissions, for example a `hidepid=` mount: this scan may be
            # missing clients, which is an unknown, not an idle card.
            unreadable_fd_dirs += 1
            continue
        for fd in fds:
            try:
                target = str(fd.readlink())
            except OSError:
                continue
            if not target.startswith(fd_target_prefix):
                continue
            drm_fds_seen += 1
            try:
                text = (entry / "fdinfo" / fd.name).read_text(encoding="utf-8", errors="replace")
            except OSError:
                unreadable_blocks += 1
                continue
            blocks_parsed += 1
            pdev, client_id, kib = _parse_fdinfo_block(text)
            if pdev is not None:
                pdev_seen = True
            if pdev is None or client_id is None:
                unattributed_blocks += 1
                continue
            if pdev != pci_addr:
                continue
            if kib is None:
                fieldless_clients.add(client_id)
                continue
            if client_id not in clients or kib > clients[client_id]:
                clients[client_id] = kib

    gaps: list[str] = []
    if fieldless_clients:
        gaps.append(f"{len(fieldless_clients)} client(s) without a VRAM field were not counted")
    if unattributed_blocks:
        gaps.append(
            f"{unattributed_blocks} DRM fd(s) expose no drm- attribution at all "
            "(a ROCm/KFD client looks exactly like this) and may hold VRAM on this device"
        )
    if unreadable_blocks:
        gaps.append(f"{unreadable_blocks} fdinfo block(s) were unreadable")
    if unreadable_fd_dirs:
        gaps.append(f"{unreadable_fd_dirs} process fd director(ies) were unreadable")

    if drm_fds_seen == 0 and unreadable_fd_dirs == 0:
        # The scan looked at every process and found no DRM fd at all: no
        # client has a GPU open, so nothing of ours is resident. This is the
        # complete-scan case where 0 is the honest measurement (and the case
        # that lets a hold be dropped after the client that caused it exits).
        return VramInUseMeasurement(
            0,
            f"no DRM client fd is open under {proc_root}, so nothing is resident",
            sources=(SOURCE_NAME,),
            complete=True,
        )

    if blocks_parsed == 0:
        # Nothing was readable, so there is nothing to attribute: this is an
        # unknown before it is anything else, whatever the blocks would have
        # said. Checked ahead of the drm-pdev branch below, which only makes
        # sense once at least one block has actually been parsed.
        return VramInUseMeasurement(
            None,
            f"the DRM fdinfo of every DRM fd found under {proc_root} could not be read "
            f"({unreadable_blocks} block(s), {unreadable_fd_dirs} process fd director(ies)), "
            "so VRAM in use is unknown",
        )

    if not pdev_seen:
        return VramInUseMeasurement(
            None,
            "no DRM fdinfo block exposed a drm-pdev field, so no client can be "
            f"attributed to {pci_addr}",
        )

    if clients:
        total_kib = sum(clients.values())
        detail = f" ({'; '.join(gaps)})" if gaps else ""
        return VramInUseMeasurement(
            total_kib * BYTES_PER_KIB,
            f"{len(clients)} DRM client(s) of {pci_addr} hold "
            f"{total_kib * BYTES_PER_KIB} bytes{detail}; {BLIND_SPOT_NOTE}",
            sources=(SOURCE_NAME,),
            complete=not gaps,
        )

    if fieldless_clients:
        return VramInUseMeasurement(
            None,
            f"{len(fieldless_clients)} DRM client(s) of {pci_addr} expose neither "
            "drm-total-vram nor drm-memory-vram, so their VRAM in use is unknown",
        )

    if gaps:
        # Nothing was attributed to this device and the scan has holes in it.
        # Reporting 0 here would be a fabricated "idle card": the missing
        # pieces are exactly where a ROCm/KFD client would have been.
        return VramInUseMeasurement(
            None,
            f"DRM fdinfo under {proc_root} could not be read completely "
            f"({'; '.join(gaps)}), so VRAM in use is unknown",
        )

    return VramInUseMeasurement(
        0,
        f"no DRM client fd for {pci_addr} is open under {proc_root}, so nothing is resident",
        sources=(SOURCE_NAME,),
        complete=True,
    )

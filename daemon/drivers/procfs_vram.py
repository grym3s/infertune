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
            if pdev != pci_addr or client_id is None:
                continue
            if kib is None:
                fieldless_clients.add(client_id)
                continue
            if client_id not in clients or kib > clients[client_id]:
                clients[client_id] = kib

    if drm_fds_seen == 0 and unreadable_fd_dirs == 0:
        # The scan looked at every process and found no DRM fd at all: no
        # client has a GPU open, so nothing of ours is resident. This is the
        # complete-scan case where 0 is the honest measurement (and the case
        # that lets a hold be dropped after the client that caused it exits).
        return VramInUseMeasurement(
            0, f"no DRM client fd is open under {proc_root}, so nothing is resident"
        )

    if drm_fds_seen and blocks_parsed == 0:
        # DRM fds were found, but not one of their fdinfo blocks could be
        # read. Nothing about their contents is known -- not even whether
        # they carried a `drm-pdev` -- so saying "no block exposed a
        # drm-pdev field" here would assert a fact this scan never saw.
        # The honest answer is that the blocks could not be read.
        return VramInUseMeasurement(
            None,
            f"DRM fdinfo under {proc_root} could not be read "
            f"({unreadable_blocks} block(s), {unreadable_fd_dirs} process fd "
            "director(ies)), so VRAM in use is unknown",
        )

    if drm_fds_seen and not pdev_seen:
        return VramInUseMeasurement(
            None,
            "no DRM fdinfo block exposed a drm-pdev field, so no client can be "
            f"attributed to {pci_addr}",
        )

    if clients:
        total_kib = sum(clients.values())
        notes: list[str] = []
        if fieldless_clients:
            notes.append(
                f"{len(fieldless_clients)} client(s) without a VRAM field were not counted"
            )
        if unreadable_blocks:
            notes.append(f"{unreadable_blocks} fdinfo block(s) were unreadable")
        if unreadable_fd_dirs:
            notes.append(f"{unreadable_fd_dirs} process fd director(ies) were unreadable")
        detail = f" ({'; '.join(notes)})" if notes else ""
        return VramInUseMeasurement(
            total_kib * BYTES_PER_KIB,
            f"{len(clients)} DRM client(s) of {pci_addr} hold "
            f"{total_kib * BYTES_PER_KIB} bytes{detail}",
        )

    if fieldless_clients:
        return VramInUseMeasurement(
            None,
            f"{len(fieldless_clients)} DRM client(s) of {pci_addr} expose neither "
            "drm-total-vram nor drm-memory-vram, so their VRAM in use is unknown",
        )

    if unreadable_blocks or unreadable_fd_dirs:
        return VramInUseMeasurement(
            None,
            f"DRM fdinfo under {proc_root} could not be read "
            f"({unreadable_blocks} block(s), {unreadable_fd_dirs} process fd director(ies)), "
            "so VRAM in use is unknown",
        )

    return VramInUseMeasurement(
        0,
        f"no DRM client fd for {pci_addr} is open under {proc_root}, so nothing is resident",
    )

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
  neither VRAM field is not counted as 0; a scan that found DRM fds of this
  device it could not attribute, or could not read the fdinfo of DRM fds it
  did find, is unknown (`None` plus a reason) rather than a fabricated "the
  card is idle". Zero is reported only when the scan was complete: every
  process was looked at, and no client fd for that device was open (the case
  that lets a hold be dropped once the client that caused it exits).
- Every gap is scoped to the device being measured. A block that carries no
  `drm-` fields at all cannot name its device, so the fd's DRM node
  (`/dev/dri/renderD128`, from the `readlink()` the scan already did) is
  resolved to a PCI address through `/sys/class/drm/<node>/device`, which is
  a symlink read and so still takes no runtime-PM reference. An
  unattributable fd of ANOTHER card (a compositor holding an iGPU fd for the
  life of the session is the everyday case) is then discarded instead of
  making this card's measurement incomplete. Only a gap that could be this
  device's counts as this device's gap.
- Reading `/proc` never opens `/dev/dri/*`: only `readlink()` of the fd and
  `read_text()` of its fdinfo block, per docs/SAFETY.md S2.
- Every failure is per item and never raises: a process can exit mid-scan, a
  fd can be closed between readdir and readlink, and `/proc` itself can be
  unreadable. None of those may end the daemon.

THE RESIDUAL BLIND SPOT, which every caller has to know about
------------------------------------------------------------
This is not the same quantity the guard used to measure, and it is smaller.
`mem_info_vram_used` is the device-wide allocation; this module sums
per-client `drm-total-vram`. The difference is TWO distinct gaps, with
different causes, different magnitudes and different consequences. They are
worth keeping apart, because only the second one is dangerous:

1. A DEVICE-WIDE BASELINE that belongs to no live DRM client: scanout and
   display buffers, kernel allocations, buffers whose owning client has no
   live fd. It is of order tens of MB and roughly constant. Measured on the
   target card at idle with no KFD client resident: this aggregate reported
   831,488 bytes where `mem_info_vram_used` reported 59,912,192 bytes, so
   the baseline was about 59 MB. Against a 14.9 GB engage threshold that is
   noise, and it is why this gap does not change any decision. (The 1.4%
   ratio those two numbers make is a single sample of a quantity with no
   stable value, not a property of the source: with a 17.7 GiB model loaded
   through ROCm the same ratio is ~0.005%, and under a Vulkan workload it is
   ~95%. It is quoted here as a bound on the baseline, and for nothing else.)

2. A PER-CLIENT KFD BLIND SPOT that is UNBOUNDED and fatal. Verified on the
   target machine: a process allocating through ROCm/KFD (the live
   llama-server holding the R9700) publishes NO `drm-` fields at all, so an
   entire client is invisible, and a 17.7 GiB model can read as zero. This
   is the gap the design has to answer, and the whole of the reason it
   cannot be answered by moving a threshold: the missing amount is not a
   bounded offset, it is a whole client.

The error direction is therefore always UNDER-measurement. Every value this
module returns is a LOWER BOUND, which is why `VramInUseMeasurement.complete`
exists: gap 2 is detectable (an unattributable DRM fd of this device is
exactly its signature) even though its size is not, so the scan can at least
say it is incomplete. Closing it needs coverage, not a different threshold,
and the coverage is the guard's conditional `mem_info_vram_used` confirm,
taken when and only when this scan comes back incomplete for the device
(`daemon/watchdog.py`, docs/SAFETY.md S7).
"""

from __future__ import annotations

import pathlib

from daemon.drivers.base import VramInUseMeasurement

#: Where the process table lives. Injectable so tests can point the parser at
#: a synthetic tree instead of the machine's real `/proc`.
PROC_ROOT = pathlib.Path("/proc")

#: Where DRM nodes (`card0`, `renderD128`) are listed, each with a `device`
#: symlink into its PCI device directory. Read with `readlink()` only, which
#: runs no attribute `show()` and so takes no runtime-PM reference.
DRM_CLASS_ROOT = pathlib.Path("/sys/class/drm")

#: An fd is a DRM client fd when its symlink target points into this tree.
DRM_FD_TARGET_PREFIX = "/dev/dri/"

BYTES_PER_KIB = 1024

#: The residual blind spot, in the words a UI can show. A compile-time
#: constant, deliberately NOT embedded in the per-measurement reason strings:
#: it is the same prose every time, and shipping it with every status poll
#: would be several hundred bytes of constant text per GPU per second. A
#: client that displays a measurement should display this alongside it.
BLIND_SPOT_NOTE = (
    "a lower bound: clients allocating through ROCm/KFD expose no drm- fields, and "
    "device-wide allocations (scanout, display, kernel) belong to no client, so "
    "neither is counted"
)

#: Stable slugs for the kinds of coverage hole a scan can hit. They go into
#: `VramInUseMeasurement.gaps`, which is what a caller keys log de-duplication
#: on: unlike the reason string, these do not change when a byte count does.
GAP_UNATTRIBUTABLE_FD = "unattributable-fd"
GAP_FIELDLESS_CLIENT = "fieldless-client"
GAP_UNREADABLE_FDINFO = "unreadable-fdinfo"
GAP_UNREADABLE_FD_DIR = "unreadable-fd-dir"
GAP_PROC_UNREADABLE = "proc-unreadable"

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


class _NodeResolver:
    """Resolves a `/dev/dri/<node>` fd target to the node's PCI address.

    `/sys/class/drm/<node>/device` is a symlink to the PCI device directory,
    so its basename is the address (`0000:03:00.0`). Reading a symlink runs
    no sysfs `show()` method and so takes no runtime-PM reference: this stays
    PM-safe (docs/SAFETY.md S2).

    Returns None when the node cannot be resolved (no such link, no sysfs, a
    target that is not a PCI address). None means "I cannot tell which device
    this fd belongs to", which the caller must treat as "it could be mine",
    never as "it is someone else's". Results are cached per scan: a machine
    with a hundred DRM fds has two or three distinct nodes.
    """

    def __init__(self, drm_class_root: pathlib.Path, fd_target_prefix: str):
        self._root = drm_class_root
        self._prefix = fd_target_prefix
        self._cache: dict[str, str | None] = {}

    def pci_address(self, fd_target: str) -> str | None:
        node = fd_target[len(self._prefix) :].strip("/")
        if not node or "/" in node:
            return None
        if node in self._cache:
            return self._cache[node]
        address: str | None = None
        try:
            target = (self._root / node / "device").readlink()
        except OSError:
            target = None
        if target is not None:
            candidate = pathlib.PurePath(target).name
            # A PCI address, not a `usb1` or a platform node: only an address
            # can be compared with the one the caller asked about.
            if candidate.count(":") == 2 and "." in candidate:
                address = candidate
        self._cache[node] = address
        return address


def measure_vram_in_use_bytes(
    pci_addr: str,
    *,
    proc_root: pathlib.PurePath | str = PROC_ROOT,
    drm_class_root: pathlib.PurePath | str = DRM_CLASS_ROOT,
    fd_target_prefix: str = DRM_FD_TARGET_PREFIX,
) -> VramInUseMeasurement:
    """Measure the VRAM in use on `pci_addr` in bytes, reading only procfs
    (plus `readlink()` of the DRM class symlinks, which is equally PM-safe).

    Returns a `VramInUseMeasurement`: `.bytes` is the summed VRAM of every
    unique DRM client of that device (0 when the scan is complete and no
    client has the device open), or None when that cannot be honestly
    measured, with `.reason` always explaining which it is.

    `.complete` is True only when the scan covered everything it found FOR
    THIS DEVICE: every process fd directory listed, every DRM fdinfo block of
    this device read, every such block carrying both an attribution
    (`drm-pdev` plus `drm-client-id`) and a VRAM field. A DRM fd whose block
    carries no `drm-` fields at all, which is how a ROCm/KFD client appears,
    makes the result incomplete when it could be this device's: it is an
    unattributable client that may be holding any amount of VRAM. The same fd
    on a node that resolves to a DIFFERENT card is discarded instead, so an
    iGPU compositor fd cannot make this card's measurement incomplete (and so
    cannot, through the guard's release rule, pin this card awake for the life
    of the session). `.gaps` names the kinds of hole found, as stable slugs.

    Even a complete result is still a lower bound on device-wide usage, per
    `BLIND_SPOT_NOTE` and the module docstring.
    """
    proc_root = pathlib.Path(proc_root)
    resolver = _NodeResolver(pathlib.Path(drm_class_root), fd_target_prefix)
    try:
        entries = list(proc_root.iterdir())
    except OSError as exc:
        return VramInUseMeasurement(
            None,
            f"the process table under {proc_root} could not be listed ({exc})",
            gaps=(GAP_PROC_UNREADABLE,),
        )

    #: Largest KiB seen per unique DRM client id of this device.
    clients: dict[str, int] = {}
    #: Client ids of this device whose block carries no VRAM field at all.
    fieldless_clients: set[str] = set()
    #: DRM fds that could belong to this device, whether or not their block
    #: was readable. Another card's fds are not counted here at all.
    drm_fds_seen = 0
    #: DRM fds of this device whose fdinfo block exists but was unreadable.
    unreadable_blocks = 0
    #: fdinfo blocks that were read and parsed, successfully.
    blocks_parsed = 0
    #: Process fd directories that could not be listed, so the scan may have
    #: missed clients and must not claim the card is idle.
    unreadable_fd_dirs = 0
    #: DRM fdinfo blocks that were read but carry no usable attribution
    #: (`drm-pdev` or `drm-client-id` missing) AND could not be excluded by
    #: their DRM node. This is how a ROCm/KFD client shows up: a live DRM fd
    #: whose block has no `drm-` fields at all. Such a client may hold any
    #: amount of VRAM on this device, so its presence makes the scan
    #: incomplete rather than being silently ignored.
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
            node_pci = resolver.pci_address(target)
            if node_pci is not None and node_pci != pci_addr:
                # Provably another card's fd, decided by its DRM node BEFORE
                # its fdinfo block is read. The node is what scopes a
                # descriptor to a device, and it is checked first, so it wins
                # over the block: a block naming this card cannot pull another
                # card's fd back into this device's gaps. Whatever its block
                # does or does not say, it is not this device's client and not
                # this device's gap.
                continue
            drm_fds_seen += 1
            try:
                text = (entry / "fdinfo" / fd.name).read_text(encoding="utf-8", errors="replace")
            except OSError:
                unreadable_blocks += 1
                continue
            blocks_parsed += 1
            pdev, client_id, kib = _parse_fdinfo_block(text)
            if pdev is not None and pdev != pci_addr:
                # The block names another device, so this is not this device's
                # client either. The node check above runs first and decides
                # device scope on its own, so this is the narrower case: a
                # descriptor whose node resolved to this device, or did not
                # resolve at all, while the block itself names a different
                # one. It cannot rescue an fd the node already excluded.
                continue
            if pdev is None or client_id is None:
                unattributed_blocks += 1
                continue
            if kib is None:
                fieldless_clients.add(client_id)
                continue
            if client_id not in clients or kib > clients[client_id]:
                clients[client_id] = kib

    gaps: list[str] = []
    details: list[str] = []
    if fieldless_clients:
        gaps.append(GAP_FIELDLESS_CLIENT)
        details.append(f"{len(fieldless_clients)} client(s) without a VRAM field were not counted")
    if unattributed_blocks:
        gaps.append(GAP_UNATTRIBUTABLE_FD)
        details.append(
            f"{unattributed_blocks} DRM fd(s) that could be this device's expose no "
            "drm-pdev and drm-client-id pair that attributes them to it (a ROCm/KFD "
            "client looks exactly like this) and may hold VRAM on it"
        )
    if unreadable_blocks:
        gaps.append(GAP_UNREADABLE_FDINFO)
        details.append(f"{unreadable_blocks} fdinfo block(s) were unreadable")
    if unreadable_fd_dirs:
        gaps.append(GAP_UNREADABLE_FD_DIR)
        details.append(f"{unreadable_fd_dirs} process fd director(ies) were unreadable")

    if drm_fds_seen == 0 and unreadable_fd_dirs == 0:
        # The scan looked at every process and found no DRM fd that could be
        # this card's, so nothing of ours is resident. This is the
        # complete-scan case where 0 is the honest measurement (and the case
        # that lets a hold be dropped after the client that caused it exits).
        return VramInUseMeasurement(
            0,
            f"no DRM client fd of {pci_addr} is open under {proc_root}, so nothing is resident",
            complete=True,
        )

    if drm_fds_seen > 0 and blocks_parsed == 0 and unreadable_blocks > 0:
        # Every DRM fd that could be ours was found and none of their blocks
        # could be read, so there is nothing to attribute: an unknown before
        # it is anything else. Guarded on having actually found a DRM fd,
        # because with none found this sentence would be a false statement
        # about an empty set.
        return VramInUseMeasurement(
            None,
            f"the DRM fdinfo of every DRM fd of {pci_addr} found under {proc_root} could not "
            f"be read ({'; '.join(details)}), so VRAM in use is unknown",
            gaps=tuple(gaps),
        )

    if clients:
        total_kib = sum(clients.values())
        detail = f" ({'; '.join(details)})" if details else ""
        return VramInUseMeasurement(
            total_kib * BYTES_PER_KIB,
            f"{len(clients)} DRM client(s) of {pci_addr} hold "
            f"{total_kib * BYTES_PER_KIB} bytes{detail}",
            complete=not gaps,
            gaps=tuple(gaps),
        )

    if fieldless_clients and not (unattributed_blocks or unreadable_blocks or unreadable_fd_dirs):
        return VramInUseMeasurement(
            None,
            f"{len(fieldless_clients)} DRM client(s) of {pci_addr} expose neither "
            "drm-total-vram nor drm-memory-vram, so their VRAM in use is unknown",
            gaps=tuple(gaps),
        )

    if gaps:
        # Nothing was attributed to this device and the scan has holes in it
        # that could be this device's. Reporting 0 here would be a fabricated
        # "idle card": the missing pieces are exactly where a ROCm/KFD client
        # would have been.
        return VramInUseMeasurement(
            None,
            f"DRM fdinfo under {proc_root} could not be read completely for {pci_addr} "
            f"({'; '.join(details)}), so VRAM in use is unknown",
            gaps=tuple(gaps),
        )

    return VramInUseMeasurement(
        0,
        f"no DRM client fd for {pci_addr} is open under {proc_root}, so nothing is resident",
        complete=True,
    )

"""Find the model servers that are actually listening, instead of assuming.

The Models page used to report on a hardcoded pair of endpoints, which said
nothing about the servers that were really running: a live model server on
another port stayed invisible, and two dead defaults made the page look as if
the machine had nothing at all. This module answers the question that comes
first: which local TCP ports are listening?

It reads the kernel's own socket tables, ``/proc/net/tcp`` and
``/proc/net/tcp6``, and keeps the loopback listeners: 127.0.0.0/8 and ``::1``,
including an IPv4-mapped loopback address. A wildcard listener on 0.0.0.0 is
deliberately not included: a socket open to the world is not by itself evidence
that a model server exists, and adding every wildcard port of a desktop session
would bury the real model servers in noise.

This is a **procfs read, not a GPU read**. It never opens anything under
``/sys``: not hwmon, not ``pp_od_clk_voltage``, not ``gpu_busy_percent`` and
not ``mem_info_*``. Those reads take a runtime-PM reference and would keep the
card awake, which is the exact thing this project exists to prevent. A
listening socket is a fact about processes, not about the GPU.

Everything here is stdlib, pure and read-only, and nothing raises: a table that
cannot be read is named in the result, so the caller can report "could not
enumerate" rather than pretending there was nothing there. The proc root is a
parameter, so a test supplies a synthetic table and never depends on what this
machine happens to be running.
"""

from __future__ import annotations

import dataclasses
import ipaddress
import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass

log = logging.getLogger("client.discovery")

#: Where the kernel's socket tables live. A parameter everywhere it is used,
#: so a test can point at a synthetic tree and never read the real machine.
DEFAULT_PROC_ROOT = "/proc"

#: The two tables carrying local TCP sockets: the v4 one and the v6 one.
TCP_TABLE_FILES: tuple[tuple[str, str], ...] = (("net/tcp", "tcp"), ("net/tcp6", "tcp6"))

#: Socket state 0A is TCP_LISTEN. Everything else (established, time-wait) is
#: not something to probe.
_STATE_LISTEN = "0A"

#: How many discovered endpoints are ever turned into candidates. A desktop
#: session can hold dozens of loopback listeners (a DNS stub, a printer, an IPC
#: socket), so the list is capped and the caller states the truncation.
MAX_DISCOVERED_ENDPOINTS = 32


@dataclass(frozen=True)
class ListeningEndpoint:
    """One listening TCP socket on a loopback address."""

    family: str
    address: str
    port: int
    inode: int | None = None

    @property
    def base_url(self) -> str:
        """``http://127.0.0.1:8080``, with the brackets an IPv6 literal needs."""
        host = f"[{self.address}]" if ":" in self.address else self.address
        return f"http://{host}:{self.port}"

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class ListeningScan:
    """One read of the kernel's TCP tables.

    ``unreadable`` names the table paths that could not be read, so a caller
    can report "the tables were not readable" rather than "no servers exist".
    An empty tuple with an empty ``unreadable`` means the tables were read and
    really hold no loopback listener.
    """

    endpoints: tuple[ListeningEndpoint, ...]
    unreadable: tuple[str, ...]


def is_loopback_address(address: str) -> bool:
    """True for 127.0.0.0/8, ``::1``, and an IPv4-mapped loopback address.

    Anything that will not parse as an IP address is False rather than an
    error, because a malformed table line must never end the scan.
    """
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    if parsed.is_loopback:
        return True
    mapped = getattr(parsed, "ipv4_mapped", None)
    return bool(mapped is not None and mapped.is_loopback)


def _decode_hex_address(raw: str, *, family: str) -> str | None:
    """Decode the hex address procfs prints, or None when it is malformed.

    procfs prints each 32-bit word of the sockaddr in host byte order, so the
    bytes of every four-hex-digit group are reversed before parsing. The v4
    table carries one group, the v6 table four.
    """
    text = raw.strip().lower()
    expected = 8 if family == "tcp" else 32
    if len(text) != expected:
        return None
    try:
        chunks = bytes.fromhex(text)
    except ValueError:
        return None
    swapped = b"".join(chunks[index : index + 4][::-1] for index in range(0, len(chunks), 4))
    try:
        if family == "tcp":
            return str(ipaddress.IPv4Address(swapped))
        return str(ipaddress.IPv6Address(swapped))
    except ValueError:
        return None


def parse_listening_endpoints(
    text: str, *, family: str = "tcp", loopback_only: bool = True
) -> tuple[ListeningEndpoint, ...]:
    """Every LISTEN socket in one table dump, in the order it appears.

    ``loopback_only`` keeps the default honest to this module's job: only the
    local machine's own servers (127.0.0.0/8 and ::1). Pass False to inspect a
    wildcard listener as well, which is only useful in a test.

    A header line, a line with too few columns, an unparsable address or port,
    and a state that is not LISTEN are all skipped, so a partial or truncated
    read yields fewer endpoints instead of raising.
    """
    found: list[ListeningEndpoint] = []
    for raw in text.splitlines():
        fields = raw.split()
        if len(fields) < 4:
            continue
        if fields[3].upper() != _STATE_LISTEN:
            continue
        address_hex, separator, port_hex = fields[1].rpartition(":")
        if not separator:
            continue
        address = _decode_hex_address(address_hex, family=family)
        if address is None:
            continue
        if loopback_only and not is_loopback_address(address):
            continue
        try:
            port = int(port_hex, 16)
        except ValueError:
            continue
        if not 0 < port < 65536:
            continue
        inode: int | None = None
        # tcp rows place the inode at field 9 (the header's final column).
        if len(fields) > 9:
            try:
                candidate = int(fields[9])
                if candidate > 0:
                    inode = candidate
            except ValueError:
                pass
        found.append(ListeningEndpoint(family=family, address=address, port=port, inode=inode))
    return tuple(found)


def scan_listening_sockets(proc_root: str = DEFAULT_PROC_ROOT) -> ListeningScan:
    """Read both TCP tables under ``proc_root`` and keep the loopback listeners.

    Never raises: a table that cannot be read is recorded in ``unreadable``.
    The endpoints come back deduped and sorted by port, so a URL list built
    from them is stable across calls.
    """
    endpoints: list[ListeningEndpoint] = []
    unreadable: list[str] = []
    for relative, family in TCP_TABLE_FILES:
        path = os.path.join(proc_root, relative)
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError as exc:
            log.debug("could not read %s: %s", path, exc)
            unreadable.append(path)
            continue
        endpoints.extend(parse_listening_endpoints(text, family=family))

    unique: dict[tuple[str, int, str], ListeningEndpoint] = {}
    for endpoint in endpoints:
        unique[(endpoint.address, endpoint.port, endpoint.family)] = endpoint
    ordered = sorted(unique.values(), key=lambda entry: (entry.port, entry.address, entry.family))
    return ListeningScan(endpoints=tuple(ordered), unreadable=tuple(unreadable))


def loopback_candidate_urls(
    endpoints: Sequence[ListeningEndpoint], *, limit: int = MAX_DISCOVERED_ENDPOINTS
) -> tuple[str, ...]:
    """Base URLs for the discovered endpoints, deduped and capped at ``limit``.

    A v4 and a v6 socket on the same port are different URLs and both are kept;
    the same URL twice is not. Sorted by port so the low, memorable ports a
    model server usually takes are probed before a session's random high ones.
    """
    bound = max(1, int(limit))
    urls: list[str] = []
    seen: set[str] = set()
    for endpoint in sorted(endpoints, key=lambda entry: (entry.port, entry.address, entry.family)):
        url = endpoint.base_url
        if url in seen:
            continue
        seen.add(url)
        urls.append(url)
        if len(urls) >= bound:
            break
    return tuple(urls)

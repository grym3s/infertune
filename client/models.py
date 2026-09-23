"""What the model servers on this machine actually have resident.

An AI user watching a sweep wants to know which model is loaded where, how
much context it was started with, whether its slots are busy, and whether
the files behind it are still on disk. None of that is a GPU reading, so
this module never touches the daemon or the render node: it asks each
server directly over HTTP and reports what came back.

Which servers? Not an assumed pair. :class:`ModelServerScanner` enumerates the
loopback listeners in the kernel's TCP tables (see :mod:`client.discovery`),
adds the configured URLs as seeds so a server on another host or on a
non-loopback port can still be watched, identifies every candidate against the
two cheap identity endpoints, and reports on the ones that really are model
servers. A listener that is not a model server is never dressed up as one.

Design rules, both enforced by tests:

- **Never fabricate a value.** A field that could not be read is ``None``
  plus a ``note`` saying why. "no slot state reported" and "zero slots
  busy" are different things, and a router with no model loaded must not
  look like an idle server with room to spare.
- **No new dependency.** The probe is stdlib ``urllib`` plus ``json``.

The endpoints, checked against the live servers on this machine rather
than assumed:

- ``/props`` returns a JSON object carrying ``role`` (the R9700 server
  says ``"router"``), ``build_info``, and ``default_generation_settings``.
  It is the llama.cpp identity and reachability test: a JSON object
  carrying at least one llama.cpp-specific key means a llama.cpp server
  is up even if nothing else answers. Valid JSON on its own is not an
  identification, because any web application can answer 200 with JSON.
- ``/v1/models`` returns ``{"data": [{"id": ...}, ...]}``. An
  OpenAI-compatible server (vLLM, LM Studio, llama.cpp's own server)
  answers this with a model list, which is how a candidate with no
  ``/props`` is still identified as a model server rather than assumed
  dead. Identification requires a list under ``data`` holding at least one
  entry with a string ``id``: a paginated REST API with a catch-all route
  answers ``{"data": [], "meta": {...}}`` and is NOT a model server, and an
  empty list is not an identity. A router with no model loaded may answer
  with an error instead, which leaves ``model_ids`` empty without making
  the server unreachable.
- ``/slots`` returns a JSON list of slot objects (``id``, ``is_processing``,
  ``n_ctx``, ``n_prompt_tokens``, ``next_token``, ``speculative``). A
  router with no model loaded answers 400 with a JSON error, so "no slot
  state" is normal there, not a fault.

Nothing here reads ``/sys``. A scan reads procfs TCP tables and makes
localhost HTTP requests only, so it can never take a runtime-PM reference and
wake the GPU, which is the whole point of the project.
"""

from __future__ import annotations

import concurrent.futures
import ipaddress
import json
import logging
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

from .discovery import (
    DEFAULT_PROC_ROOT,
    MAX_DISCOVERED_ENDPOINTS,
    ListeningEndpoint,
    loopback_candidate_urls,
    scan_listening_sockets,
)

log = logging.getLogger("client.models")

#: The servers this machine is configured to watch, as seen from elsewhere on
#: the network. These are SEEDS, not the answer: the Models page discovers the
#: live listeners itself and adds these as explicit candidates, so a server on
#: another host or a non-loopback port can still be watched. Nothing should
#: read this as the set of servers that are running.
SEED_SERVER_URLS: tuple[str, ...] = ("http://127.0.0.1:1246", "http://127.0.0.1:1248")

#: The name this list had before the Models page learned to scan. Kept because
#: callers pass it, and equal to :data:`SEED_SERVER_URLS`: it is still only a
#: seed list, never the definitive set of servers.
DEFAULT_SERVER_URLS: tuple[str, ...] = SEED_SERVER_URLS

#: How long a single endpoint request may take before it is treated as
#: unreachable, for a caller that probes a fixed list it already knows.
DEFAULT_TIMEOUT_S = 2.0

#: How long one request to a DISCOVERED endpoint may take during a scan. A
#: scan asks ports it has never spoken to, and a listener that accepts a
#: connection and then says nothing (a DNS stub on port 53 does exactly this)
#: must not hold the scan for the full two seconds, or the model servers
#: further up the port list never get probed. Over loopback, an HTTP server
#: answers in well under a millisecond.
DEFAULT_SCAN_TIMEOUT_S = 0.5

#: How long one request to a CONFIGURED seed may take. A seed can be a server
#: on another host, so it gets the normal timeout rather than the loopback one.
DEFAULT_SEED_TIMEOUT_S = DEFAULT_TIMEOUT_S

#: The wall-clock budget for one scan. It is a DEADLINE for the whole pass, not
#: a per-candidate guillotine: candidates are probed concurrently, so a silent
#: listener on a low port cannot consume the budget that a model server on a
#: high port needs. Whatever had not answered when the deadline passed is named
#: in the result's note, and everything found before it is kept. The application
#: runs a discovery scan on the Qt thread pool, so this bound is not a freeze.
DEFAULT_SCAN_BUDGET_S = 5.0

#: How many candidates a scan probes at once. Small: a scan is a burst of
#: loopback connects, and the point of the pool is that one listener which
#: accepts and then says nothing cannot hold up the rest of the list. Bounded
#: so a machine with dozens of listeners does not open dozens of threads.
SCAN_WORKERS = 8

#: What a candidate turned out to be.
KIND_LLAMA_CPP = "llama.cpp"
KIND_OPENAI = "openai-compatible"
KIND_NOT_MODEL = "not a model server"
KIND_UNREACHABLE = "unreachable"

#: Where a candidate came from.
SOURCE_LISTENING = "listening"
SOURCE_CONFIGURED = "configured"

#: A parsed-JSON transport: ``url -> object``, raising on failure. The seam a
#: test replaces so no test needs a socket.
Transport = Callable[[str], object]


@dataclass(frozen=True)
class ServerInfo:
    """One llama.cpp server, as last seen.

    ``reachable`` is decided solely by ``/props`` answering with a JSON
    object. Every other field is independent: a router that is up but has
    no model loaded is reachable with empty ``model_ids`` and unknown
    slots, and the ``note`` says why anything is unknown.
    """

    base_url: str
    reachable: bool
    role: str | None
    build: str | None
    model_ids: tuple[str, ...]
    n_ctx: int | None
    slots_total: int | None
    slots_busy: int | None
    note: str | None

    def to_dict(self) -> dict:
        return {
            "base_url": self.base_url,
            "reachable": self.reachable,
            "role": self.role,
            "build": self.build,
            "model_ids": list(self.model_ids),
            "n_ctx": self.n_ctx,
            "slots_total": self.slots_total,
            "slots_busy": self.slots_busy,
            "note": self.note,
        }


@dataclass(frozen=True)
class EndpointRead:
    """One endpoint request attempt.

    ``payload`` is the parsed JSON when an HTTP response arrived and parsed, and
    ``failure`` is a one-clause reason when it did not. ``responded`` records
    whether an HTTP response arrived at all, which is what separates "a
    listener that is not a model server" from "nothing there": both fail, but
    only the first answered.
    """

    payload: object | None
    failure: str | None
    responded: bool


@dataclass(frozen=True)
class DiscoveredServer:
    """One candidate that a scan probed.

    ``kind`` is what the identity endpoints actually said: a ``llama.cpp``
    server, an OpenAI-compatible one, a listener that answered HTTP but is not
    a model API at all, or nothing that answered. ``reachable`` is True only
    when a model server answered, so a random local listener is never counted
    as a reachable model server. Every field that could not be read is ``None``
    and ``note`` names the endpoint that failed and why.
    """

    base_url: str
    source: str
    kind: str
    reachable: bool
    role: str | None
    build: str | None
    model_ids: tuple[str, ...]
    n_ctx: int | None
    slots_total: int | None
    slots_busy: int | None
    note: str | None
    # Only an explicit server report is retained.  Model IDs are labels, not paths.
    model_path: str | None = None

    @property
    def is_model_server(self) -> bool:
        return self.kind in (KIND_LLAMA_CPP, KIND_OPENAI)

    def to_dict(self) -> dict:
        return {
            "base_url": self.base_url,
            "source": self.source,
            "kind": self.kind,
            "reachable": self.reachable,
            "role": self.role,
            "build": self.build,
            "model_ids": list(self.model_ids),
            "n_ctx": self.n_ctx,
            "slots_total": self.slots_total,
            "slots_busy": self.slots_busy,
            "note": self.note,
            "model_path": self.model_path,
        }


@dataclass(frozen=True)
class ScanResult:
    """What one scan of this machine found.

    ``servers`` holds every model server found plus every configured endpoint,
    because a configured endpoint is worth showing whether or not it answered.
    A discovered listener that is not a model server is not a row: it is
    counted and named in ``not_model_urls``, so the page can say how many
    endpoints it ruled out without dressing one of them up as a model server.
    ``answered_not_model_urls`` is the subset that actually sent an HTTP
    response, which is a different fact from a port that accepted a connection
    and then said nothing: the first is somebody else's service, the second may
    be a model server that was too slow or too sick to answer.
    """

    listening_endpoints: int
    candidate_count: int
    servers: tuple[DiscoveredServer, ...]
    not_model_urls: tuple[str, ...]
    discovery_enabled: bool
    note: str | None
    answered_not_model_urls: tuple[str, ...] = ()
    #: Exact listener records read for this scan, including their procfs
    #: inodes. Kept additively so a later selection never needs a second
    #: socket-table read that could observe a rebind instead.
    listener_endpoints: tuple[ListeningEndpoint, ...] = ()

    @property
    def model_servers(self) -> tuple[DiscoveredServer, ...]:
        return tuple(server for server in self.servers if server.is_model_server)

    @property
    def reachable_count(self) -> int:
        return sum(1 for server in self.servers if server.reachable)

    @property
    def not_model_labels(self) -> tuple[str, ...]:
        """``host:port`` for each candidate that was not a model server."""
        return tuple(short_url(url) for url in self.not_model_urls)

    @property
    def answered_not_model_labels(self) -> tuple[str, ...]:
        """``host:port`` for each ruled-out candidate that answered HTTP."""
        return tuple(short_url(url) for url in self.answered_not_model_urls)

    @property
    def silent_labels(self) -> tuple[str, ...]:
        """``host:port`` for each ruled-out candidate that answered nothing."""
        answered = set(self.answered_not_model_urls)
        return tuple(short_url(url) for url in self.not_model_urls if url not in answered)

    @property
    def status_text(self) -> str:
        """The one-line story: what was scanned, what was found, what was ruled out."""
        found = len(self.model_servers)
        reachable = self.reachable_count
        if self.discovery_enabled:
            parts = [
                f"scanned {self.listening_endpoints} listening local endpoint(s)",
                f"found {found} model server(s)",
                f"{reachable} reachable",
            ]
        else:
            parts = [
                f"probed {self.candidate_count} configured endpoint(s)",
                f"found {found} model server(s)",
                f"{reachable} reachable",
            ]
        if self.not_model_urls:
            parts.append(
                f"{len(self.not_model_urls)} listening endpoint(s) did not identify as model servers"
            )
        text = "; ".join(parts) + "."
        if self.note:
            text = f"{text} {self.note}"
        return text


def short_url(url: str) -> str:
    """``http://127.0.0.1:8080`` -> ``127.0.0.1:8080``, for a compact label."""
    text = str(url)
    for prefix in ("http://", "https://"):
        if text.startswith(prefix):
            return text[len(prefix) :]
    return text


#: The one loopback address a v4 listener is reachable on, and the v6 address
#: that is the same socket. ``::ffff:127.0.0.1`` is the v4-mapped spelling of
#: that address, which is what a dual-stack socket reports for a v4 connection.
_IPV4_LOOPBACK = ipaddress.IPv4Address("127.0.0.1")
_IPV6_LOOPBACK = ipaddress.IPv6Address("::1")


def _dual_stack_pair_port(url: str) -> int | None:
    """The port when ``url`` is one half of the v4/v6 pair this module collapses.

    A server bound via ``getaddrinfo("localhost")`` is listening on both
    ``127.0.0.1:P`` and ``[::1]:P`` (a dual-stack socket may report the
    v4-mapped ``[::ffff:127.0.0.1]:P``), which is what lets those spellings of
    one listener be recognised as one. Only those addresses pair. Any other
    loopback literal is a different socket: ``127.0.0.53:53`` and
    ``127.0.0.54:53`` are two listeners, and calling them a pair on the port
    alone drops one of them from the report. A name
    (``http://localhost:1248``) or another host gives None, because this module
    must not resolve anything to find out.
    """
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not host or port is None:
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address):
        if address == _IPV6_LOOPBACK or address.ipv4_mapped == _IPV4_LOOPBACK:
            return port
        return None
    return port if address == _IPV4_LOOPBACK else None


def _identity_key(server: "DiscoveredServer") -> tuple:
    """What makes two candidates the same server, for the dual-stack collapse.

    A server bound via ``getaddrinfo("localhost")`` is listening on both
    ``127.0.0.1:P`` and ``[::1]:P``, and probing both produces two identical
    classifications of one server. Two rows and a doubled "found N model
    server(s)" is a false report about the machine.

    The key is everything the classification learned EXCEPT the URL and the
    live slot occupancy (which can legitimately differ between two reads a
    moment apart), plus the loopback pair port, which is non-None only for a URL
    that could be one half of such a pair. Anything that answers differently on
    the two families is a genuinely distinct server and keeps its own row.
    """
    return (
        _dual_stack_pair_port(server.base_url),
        server.kind,
        server.reachable,
        server.role,
        server.build,
        server.model_ids,
        server.n_ctx,
        server.note,
    )


def _collapse_dual_stack(
    found: Sequence["DiscoveredServer"],
) -> tuple[tuple["DiscoveredServer", ...], tuple[tuple[str, str], ...]]:
    """Collapse the v4/v6 pair of one server.

    Returns the kept list and the ``(kept_url, dropped_url)`` pairs that were
    collapsed, so the caller can name what it paired instead of describing a
    pairing that did not happen. Only a URL that could be one half of the pair
    is ever considered (``_dual_stack_pair_port``); every other loopback literal
    is kept, because two distinct sockets on one port are two servers.
    """
    kept: list[DiscoveredServer] = []
    seen: dict[tuple, DiscoveredServer] = {}
    paired: list[tuple[str, str]] = []
    for server in found:
        if _dual_stack_pair_port(server.base_url) is None:
            kept.append(server)
            continue
        key = _identity_key(server)
        twin = seen.get(key)
        if twin is not None:
            paired.append((twin.base_url, server.base_url))
            continue
        seen[key] = server
        kept.append(server)
    return tuple(kept), tuple(paired)


def _short_reason(exc: BaseException) -> str:
    """A one-clause reason for a failed request, for the ``note`` field."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        return f"unreachable ({exc.reason})"
    if isinstance(exc, ValueError):  # includes json.JSONDecodeError
        return "response was not valid JSON"
    return str(exc) or exc.__class__.__name__


def _responded(exc: BaseException) -> bool:
    """Whether a failure means an HTTP response arrived (as opposed to none).

    An HTTP error is a response from a living listener. A connection refusal, a
    timeout or a dead socket is not.
    """
    if isinstance(exc, urllib.error.HTTPError):
        return True
    if isinstance(exc, (urllib.error.URLError, OSError)):
        return False
    if isinstance(exc, ValueError):
        return True
    return False


def _n_ctx_from_props(payload: dict) -> int | None:
    """``default_generation_settings`` -> ``n_ctx`` when it is a positive int."""
    settings = payload.get("default_generation_settings")
    if not isinstance(settings, dict):
        return None
    value = settings.get("n_ctx")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _n_ctx_from_models_payload(payload: object) -> int | None:
    """The context size an OpenAI-compatible model list reports, when it does.

    llama.cpp's OpenAI-compatible listing carries ``data[i]["meta"]["n_ctx"]``;
    vLLM's carries nothing. ``None`` when no entry reports one, so the caller
    records unknown rather than guessing from a model name.
    """
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, list):
        return None
    for entry in data:
        if not isinstance(entry, dict):
            continue
        meta = entry.get("meta")
        if not isinstance(meta, dict):
            continue
        value = meta.get("n_ctx")
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        if value > 0:
            return value
    return None


def _model_ids_from_payload(payload: object) -> tuple[str, ...] | None:
    """``/v1/models`` payload -> the ids, or None when the shape is wrong.

    An empty tuple is a known (empty) list; None means the payload was not
    the expected ``{"data": [...]}`` shape, which the caller records as a
    note rather than as "no models".
    """
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, list):
        return None
    ids: list[str] = []
    for entry in data:
        if isinstance(entry, dict):
            value = entry.get("id")
            if isinstance(value, str) and value:
                ids.append(value)
    return tuple(ids)


#: The keys a llama.cpp ``/props`` answer carries that a generic web
#: application does not. Identification needs one of them: "the response parsed
#: as JSON" identifies nothing, since any REST API answers 200 with a JSON
#: object and would otherwise be labelled a llama.cpp server.
_PROPS_MARKERS: tuple[str, ...] = (
    "model_path",
    "build_info",
    "chat_template",
    "default_generation_settings",
    "n_ctx",
    "total_slots",
)


def _identifies_as_props(payload: object) -> bool:
    """Whether a ``/props`` answer is really llama.cpp's, not merely JSON.

    True when the payload is a JSON object carrying at least one llama.cpp
    marker of the right type: a string ``model_path``, ``build_info`` or
    ``chat_template``, a ``default_generation_settings`` object, or a numeric
    ``n_ctx``/``total_slots``. ``n_ctx: 0`` counts: a server reporting zero
    context is still a server reporting context, which is exactly what the
    llama-swap router on this machine does.
    """
    if not isinstance(payload, dict):
        return False
    for key in _PROPS_MARKERS:
        if key not in payload:
            continue
        value = payload[key]
        if key in ("model_path", "build_info", "chat_template"):
            if isinstance(value, str) and value:
                return True
        elif key == "default_generation_settings":
            if isinstance(value, dict) and value:
                return True
        elif not isinstance(value, bool) and isinstance(value, (int, float)):
            return True
    # llama.cpp nests n_ctx under default_generation_settings on some builds,
    # which the branch above already accepts as an object; this catches the
    # case where that object is present but empty of everything else.
    settings = payload.get("default_generation_settings")
    return isinstance(settings, dict) and "n_ctx" in settings


def _identifies_as_model_list(payload: object) -> tuple[str, ...] | None:
    """The model ids when a payload really is an OpenAI model list, else None.

    Stricter than :func:`_model_ids_from_payload`, and for a different job:
    this one decides whether an unknown listener IS a model server, so it
    demands positive evidence. The top level must be a JSON object, ``data``
    must be a LIST, and at least one entry must be an object with a non-empty
    string ``id``.

    An empty list is not an identity. ``{"data": [], "meta": {"page": 1}}`` is
    what a paginated REST API with a catch-all route answers, and calling that
    a model server puts a row on the Models page, a "yes" under Reachable and a
    tick in "found N model server(s)" for something that has never seen a model.
    """
    ids = _model_ids_from_payload(payload)
    if not ids:
        return None
    return ids


def _slot_counts_from_payload(payload: object) -> tuple[int, int] | None:
    """``/slots`` payload -> ``(total, busy)``, or None when it is not a list.

    Busy counts entries whose ``is_processing`` is truthy. A wrong shape is
    unavailable, never zero slots. This is the one slot reader in the module,
    shared by the llama.cpp path and the OpenAI-compatible one.
    """
    if not isinstance(payload, list):
        return None
    total = len(payload)
    busy = 0
    for slot in payload:
        if isinstance(slot, dict) and slot.get("is_processing"):
            busy += 1
    return total, busy


class LlamaServerProbe:
    """Asks llama.cpp servers what they have resident.

    The probe never raises: connection refused, a timeout, an HTTP error,
    HTML, and malformed JSON all become a :class:`ServerInfo` with
    ``reachable=False`` or with the affected field left ``None`` and a
    ``note`` explaining which endpoint failed.
    """

    #: Endpoint paths. Kept here so a test can see exactly what is asked.
    PATH_PROPS = "/props"
    PATH_MODELS = "/v1/models"
    PATH_SLOTS = "/slots"

    def __init__(
        self,
        base_urls: Sequence[str] = DEFAULT_SERVER_URLS,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        transport: Transport | None = None,
    ) -> None:
        self.base_urls: tuple[str, ...] = tuple(str(url).rstrip("/") for url in base_urls)
        self.timeout_s = float(timeout_s)
        self._transport = transport

    @property
    def description(self) -> str:
        return f"llama.cpp servers ({', '.join(self.base_urls) or 'none configured'})"

    # -- transport ----------------------------------------------------------

    def get_json(self, base_url: str, path: str) -> object:
        """One GET of ``base_url + path``, parsed as JSON. Raises on failure.

        This is the transport seam: a test injects a callable of
        ``url -> parsed JSON`` and nothing here touches a socket. The default
        uses stdlib urllib with :attr:`timeout_s`.
        """
        url = f"{base_url}{path}"
        if self._transport is not None:
            return self._transport(url)
        with urllib.request.urlopen(url, timeout=self.timeout_s) as response:
            raw = response.read().decode("utf-8", "replace")
        return json.loads(raw)

    # -- single-endpoint reads ----------------------------------------------

    def read_props(self, base_url: str) -> EndpointRead:
        """GET ``/props``: the llama.cpp identity endpoint.

        A JSON object carrying a llama.cpp marker means a llama.cpp-family
        server answered. A JSON object without one is somebody else's API
        answering a path it does not know about, and is a failure with a
        reason, not an identification.
        """
        try:
            payload = self.get_json(base_url, self.PATH_PROPS)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return EndpointRead(
                payload=None,
                failure=f"{self.PATH_PROPS} did not answer with a JSON object: {_short_reason(exc)}",
                responded=_responded(exc),
            )
        if not isinstance(payload, dict):
            return EndpointRead(
                payload=None,
                failure=f"{self.PATH_PROPS} answered with JSON {type(payload).__name__}, not an object",
                responded=True,
            )
        if not _identifies_as_props(payload):
            return EndpointRead(
                payload=None,
                failure=(
                    f"{self.PATH_PROPS} answered with a JSON object carrying no llama.cpp field"
                    " (no model_path, build_info, chat_template, default_generation_settings,"
                    " n_ctx or total_slots)"
                ),
                responded=True,
            )
        return EndpointRead(payload=payload, failure=None, responded=True)

    def read_models(self, base_url: str) -> EndpointRead:
        """GET ``/v1/models``.

        The payload is the raw JSON, left for :func:`_model_ids_from_payload` to
        judge, because the OpenAI-compatible context size lives in the same
        object and both callers need it.
        """
        try:
            payload = self.get_json(base_url, self.PATH_MODELS)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return EndpointRead(
                payload=None,
                failure=f"no model list: {self.PATH_MODELS} {_short_reason(exc)}",
                responded=_responded(exc),
            )
        return EndpointRead(payload=payload, failure=None, responded=True)

    def read_slots(self, base_url: str) -> EndpointRead:
        """GET ``/slots``. The payload is the raw JSON for
        :func:`_slot_counts_from_payload` to judge."""
        try:
            payload = self.get_json(base_url, self.PATH_SLOTS)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return EndpointRead(
                payload=None,
                failure=f"slot state unavailable: {self.PATH_SLOTS} {_short_reason(exc)}",
                responded=_responded(exc),
            )
        return EndpointRead(payload=payload, failure=None, responded=True)

    # -- probing ------------------------------------------------------------

    def probe(self) -> list[ServerInfo]:
        """One :class:`ServerInfo` per configured URL, in the order given."""
        results: list[ServerInfo] = []
        for base_url in self.base_urls:
            try:
                results.append(self._probe_one(base_url))
            except Exception as exc:  # noqa: BLE001 - probe() must never raise
                log.debug("probe of %s failed: %s", base_url, exc)
                results.append(self._unreachable(base_url, f"probe failed: {exc!r}"))
        return results

    @staticmethod
    def _unreachable(base_url: str, note: str) -> ServerInfo:
        return ServerInfo(
            base_url=base_url,
            reachable=False,
            role=None,
            build=None,
            model_ids=(),
            n_ctx=None,
            slots_total=None,
            slots_busy=None,
            note=note,
        )

    def _probe_one(self, base_url: str) -> ServerInfo:
        read = self.read_props(base_url)
        props = read.payload if isinstance(read.payload, dict) else None
        if props is None:
            return self._unreachable(base_url, read.failure or f"{self.PATH_PROPS} gave nothing")
        return self.info_from_props(base_url, props)

    def info_from_props(self, base_url: str, props: dict) -> ServerInfo:
        """A :class:`ServerInfo` for a server whose ``/props`` already answered.

        Reads ``/v1/models`` for the ids and ``/slots`` for the occupancy. Both
        are optional and their failures become notes, because a router with no
        model loaded answers an error on both and is still a healthy, reachable
        router.

        The model list is read BEFORE the context size is decided, because a
        llama-swap router reports ``n_ctx: 0`` in ``/props`` while carrying the
        real context under ``data[i].meta.n_ctx`` in the very listing this
        method already fetched. Reporting unknown about a value in hand is its
        own kind of dishonesty, so the listing is the fallback, and the note
        says which endpoint the number came from.
        """
        notes: list[str] = []

        role = props.get("role")
        if not isinstance(role, str) or not role:
            role = None
            notes.append(f"{self.PATH_PROPS} did not report a role")

        build = props.get("build_info")
        if not isinstance(build, str) or not build:
            build = None
            notes.append(f"{self.PATH_PROPS} did not report build_info")

        model_ids: tuple[str, ...] = ()
        models_payload: object | None = None
        models_read = self.read_models(base_url)
        if models_read.failure is not None:
            notes.append(models_read.failure)
        else:
            ids = _model_ids_from_payload(models_read.payload)
            if ids is None:
                notes.append(f"no model list: {self.PATH_MODELS} had an unexpected shape")
            else:
                model_ids = ids
                models_payload = models_read.payload

        n_ctx = _n_ctx_from_props(props)
        if n_ctx is None:
            n_ctx = _n_ctx_from_models_payload(models_payload)
            if n_ctx is None:
                notes.append(f"context size not reported by {self.PATH_PROPS}")
            else:
                notes.append(
                    f"context size came from {self.PATH_MODELS}, not {self.PATH_PROPS}"
                )

        slots_total: int | None = None
        slots_busy: int | None = None
        # HAZARD, deliberate and measured. /slots is sent to every server that
        # identified, including a llama-swap proxy (role "router"). llama-swap
        # answers /slots itself with HTTP 400 when no model is loaded, so today
        # this request never reaches an upstream and never loads a model. If it
        # ever DID route upstream, a Refresh would trigger a model load, which
        # is the one action guaranteed to wake the card that this whole project
        # exists to keep asleep. That safety is a property of llama-swap's
        # routing, not of this code. If llama-swap ever proxies /slots, this
        # call must be skipped when props reports role "router" and the slot
        # fields must go to None with a note, never to 0/0.
        slots_read = self.read_slots(base_url)
        if slots_read.failure is not None:
            notes.append(slots_read.failure)
        else:
            counts = _slot_counts_from_payload(slots_read.payload)
            if counts is None:
                notes.append(f"slot state unavailable: {self.PATH_SLOTS} had an unexpected shape")
            else:
                slots_total, slots_busy = counts

        return ServerInfo(
            base_url=base_url,
            reachable=True,
            role=role,
            build=build,
            model_ids=model_ids,
            n_ctx=n_ctx,
            slots_total=slots_total,
            slots_busy=slots_busy,
            note="; ".join(notes) if notes else None,
        )


class ModelServerScanner:
    """Finds the model servers that are running, then reports what each holds.

    The candidate list has two parts: every loopback listener in the kernel's
    TCP tables (what "scan for live models" means), and the configured seed
    URLs, so a server on another host or a non-loopback port can still be
    watched. Seeds are probed first, so a wall-clock budget can never starve
    an endpoint the user explicitly configured.

    ``scan()`` never raises and never runs away: each request to a discovered
    endpoint is bounded by :attr:`timeout_s` (short, because loopback answers in
    microseconds), a configured seed by :attr:`seed_timeout_s` (the normal
    timeout, because a seed can be on another host), the number of discovered
    endpoints by ``max_discovered``, and the whole pass by :attr:`budget_s`,
    checked between candidates. Anything the budget cut off is named in
    :attr:`ScanResult.note` rather than dropped silently.

    A candidate that answered but is not a model server is classified as such
    (``KIND_NOT_MODEL``), and a candidate that answered nothing is
    ``KIND_UNREACHABLE``; neither is ever shown as a model server.
    """

    def __init__(
        self,
        seeds: Sequence[str] = SEED_SERVER_URLS,
        *,
        discover: bool = True,
        timeout_s: float = DEFAULT_SCAN_TIMEOUT_S,
        seed_timeout_s: float = DEFAULT_SEED_TIMEOUT_S,
        proc_root: str = DEFAULT_PROC_ROOT,
        max_discovered: int = MAX_DISCOVERED_ENDPOINTS,
        budget_s: float = DEFAULT_SCAN_BUDGET_S,
        transport: Transport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.seed_urls: tuple[str, ...] = tuple(str(url).rstrip("/") for url in seeds)
        self.discover = bool(discover)
        self.timeout_s = float(timeout_s)
        self.seed_timeout_s = float(seed_timeout_s)
        self.proc_root = proc_root
        self.max_discovered = max(1, int(max_discovered))
        self.budget_s = max(0.0, float(budget_s))
        self._local_probe = LlamaServerProbe((), timeout_s=self.timeout_s, transport=transport)
        self._seed_probe = LlamaServerProbe((), timeout_s=self.seed_timeout_s, transport=transport)
        self._clock = clock

    @property
    def description(self) -> str:
        if not self.discover:
            return f"configured model servers ({', '.join(self.seed_urls) or 'none'})"
        seeds = f"{len(self.seed_urls)} configured seed(s)" if self.seed_urls else "no configured seeds"
        return f"local model servers (the loopback listeners in {self.proc_root}/net/tcp, plus {seeds})"

    # -- the scan -----------------------------------------------------------

    def scan(self) -> ScanResult:
        """Probe every candidate and report what was found. Never raises."""
        try:
            return self._scan()
        except Exception as exc:  # noqa: BLE001 - a scan failure is a report, not a crash
            log.warning("model-server scan failed: %s", exc)
            return ScanResult(
                listening_endpoints=0,
                candidate_count=0,
                servers=(),
                not_model_urls=(),
                discovery_enabled=self.discover,
                note=f"scan failed: {exc!r}",
            )

    def _discover_candidates(self, notes: list[str]) -> tuple[tuple[ListeningEndpoint, ...], tuple[str, ...]]:
        """The discovered endpoints and their URLs, with any truncation noted."""
        sockets = scan_listening_sockets(self.proc_root)
        if sockets.unreadable:
            # Per table, and the sentence has to match what actually happened.
            # A kernel booted ipv6.disable=1 has no /proc/net/tcp6 at all, and
            # saying "only the configured seeds were probed" there would be
            # false on every scan of such a machine, right after discovering
            # and probing every v4 listener on it.
            tables = ", ".join(sockets.unreadable)
            if sockets.endpoints:
                notes.append(
                    f"could not read {tables}, so a listener recorded only there was missed"
                )
            else:
                notes.append(
                    f"could not read {tables}, so only the configured seeds were probed"
                )
        urls = loopback_candidate_urls(sockets.endpoints, limit=self.max_discovered)
        all_urls = {endpoint.base_url for endpoint in sockets.endpoints}
        if len(all_urls) > len(urls):
            notes.append(f"only the first {len(urls)} of {len(all_urls)} listening endpoints were probed")
        return sockets.endpoints, urls

    def _candidates(self, discovered: Sequence[str]) -> tuple[tuple[str, str], ...]:
        """``(url, source)`` pairs: seeds first, then the discovered listeners."""
        candidates: list[tuple[str, str]] = []
        seen: set[str] = set()
        for url in self.seed_urls:
            if url and url not in seen:
                seen.add(url)
                candidates.append((url, SOURCE_CONFIGURED))
        for url in discovered:
            if url not in seen:
                seen.add(url)
                candidates.append((url, SOURCE_LISTENING))
        return tuple(candidates)

    def _scan(self) -> ScanResult:
        started = self._clock()
        notes: list[str] = []
        endpoints: tuple[ListeningEndpoint, ...] = ()
        discovered: tuple[str, ...] = ()
        if self.discover:
            endpoints, discovered = self._discover_candidates(notes)

        candidates = self._candidates(discovered)
        classified, unprobed = self._probe_candidates(candidates, started=started)
        if unprobed:
            notes.append(
                f"the {self.budget_s:g}s scan budget ran out before "
                f"{len(unprobed)} candidate(s) had answered: "
                + ", ".join(short_url(url) for url in unprobed)
            )

        kept, paired = _collapse_dual_stack(classified)
        if paired:
            named = ", ".join(
                f"{short_url(kept_url)} and {short_url(dropped_url)}"
                for kept_url, dropped_url in paired
            )
            notes.append(
                f"{len(paired)} candidate(s) were the same endpoint on two"
                f" loopback addresses and are listed once: {named}"
            )

        servers: list[DiscoveredServer] = []
        not_model: list[str] = []
        answered_not_model: list[str] = []
        for found in kept:
            if found.is_model_server or found.source == SOURCE_CONFIGURED:
                servers.append(found)
                continue
            not_model.append(found.base_url)
            if found.kind == KIND_NOT_MODEL:
                answered_not_model.append(found.base_url)

        return ScanResult(
            listening_endpoints=len(endpoints),
            candidate_count=len(candidates),
            servers=tuple(servers),
            not_model_urls=tuple(not_model),
            discovery_enabled=self.discover,
            note=" ".join(notes) if notes else None,
            answered_not_model_urls=tuple(answered_not_model),
            listener_endpoints=endpoints,
        )

    def _probe_candidates(
        self, candidates: Sequence[tuple[str, str]], *, started: float
    ) -> tuple[tuple[DiscoveredServer, ...], tuple[str, ...]]:
        """Classify every candidate concurrently, bounded by the whole-scan
        deadline. Returns what was classified, in candidate order, and the URLs
        that had not answered by the deadline.

        Concurrency is the point. Walking the list serially in ascending port
        order means a couple of silent low-numbered listeners (a DNS stub on
        127.0.0.53:53 accepts the connection and then says nothing, costing the
        full per-request timeout twice) spend the budget before the scan ever
        reaches the high port a model server is actually on. The premise that
        model servers live on low ports is false: the llama-swap backend on
        this machine sits on 44343.

        The budget is a deadline, never a reason to throw away an answer: a
        candidate that finished before it expired is kept even if a later one
        did not, and only what genuinely never answered is reported as not
        probed.
        """
        if not candidates:
            return (), ()
        deadline = started + self.budget_s
        workers = min(SCAN_WORKERS, len(candidates))
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
        try:
            futures = [
                pool.submit(self._identify, url, source=source) for url, source in candidates
            ]
            classified: list[DiscoveredServer] = []
            unprobed: list[str] = []
            for (url, _source), future in zip(candidates, futures):
                remaining = deadline - self._clock()
                found: DiscoveredServer | None = None
                if remaining > 0:
                    try:
                        found = future.result(timeout=remaining)
                    except concurrent.futures.TimeoutError:
                        found = None
                elif future.done():
                    # Past the deadline, but this one already answered. The
                    # budget bounds how long a scan takes, not which results
                    # are allowed to count.
                    found = future.result()
                if found is None:
                    future.cancel()
                    unprobed.append(url)
                else:
                    classified.append(found)
            return tuple(classified), tuple(unprobed)
        finally:
            # Do not wait. A request that is still hanging is bounded by the
            # probe's own timeout and will end on its own; blocking here would
            # hand the wall-clock back to exactly the listener the budget
            # exists to escape.
            pool.shutdown(wait=False, cancel_futures=True)

    # -- identity -----------------------------------------------------------

    def _probe_for(self, source: str) -> LlamaServerProbe:
        """The probe for a candidate: the normal timeout for a configured seed
        (it can be on another host), the short loopback one for a discovered
        local listener."""
        return self._seed_probe if source == SOURCE_CONFIGURED else self._local_probe

    def _identify(self, base_url: str, *, source: str) -> DiscoveredServer:
        """Classify one candidate. One bad candidate never ends the scan."""
        try:
            return self._classify(base_url, source=source)
        except Exception as exc:  # noqa: BLE001 - a report, not an exception
            log.debug("could not identify %s: %s", base_url, exc)
            return self._unknown(base_url, source=source, note=f"identity probe failed: {exc!r}")

    def _classify(self, base_url: str, *, source: str) -> DiscoveredServer:
        probe = self._probe_for(source)
        props_read = probe.read_props(base_url)
        props = props_read.payload if isinstance(props_read.payload, dict) else None
        if props is not None:
            return self._llama_cpp(base_url, source=source, probe=probe, props=props)

        models_read = probe.read_models(base_url)
        ids = _identifies_as_model_list(models_read.payload)
        if ids is not None:
            return self._openai_compatible(
                base_url,
                source=source,
                probe=probe,
                props_failure=props_read.failure or f"{probe.PATH_PROPS} did not answer",
                models_payload=models_read.payload,
            )

        reasons = "; ".join(
            reason for reason in (props_read.failure, models_read.failure) if reason
        ) or "no reason was reported"
        if props_read.responded or models_read.responded:
            return self._unknown(
                base_url,
                source=source,
                kind=KIND_NOT_MODEL,
                note=f"answered, but not a model server: {reasons}",
            )
        return self._unknown(base_url, source=source, note=f"nothing answered: {reasons}")

    def _llama_cpp(
        self, base_url: str, *, source: str, probe: LlamaServerProbe, props: dict
    ) -> DiscoveredServer:
        info = probe.info_from_props(base_url, props)
        return DiscoveredServer(
            base_url=base_url,
            source=source,
            kind=KIND_LLAMA_CPP,
            reachable=True,
            role=info.role,
            build=info.build,
            model_ids=info.model_ids,
            n_ctx=info.n_ctx,
            slots_total=info.slots_total,
            slots_busy=info.slots_busy,
            note=info.note,
            model_path=props.get("model_path") if isinstance(props.get("model_path"), str) and props.get("model_path") else None,
        )

    def _openai_compatible(
        self,
        base_url: str,
        *,
        source: str,
        probe: LlamaServerProbe,
        props_failure: str,
        models_payload: object,
    ) -> DiscoveredServer:
        notes = [f"identified by {probe.PATH_MODELS} ({props_failure})"]
        model_ids = _model_ids_from_payload(models_payload) or ()
        if model_ids:
            notes.append(f"{len(model_ids)} model(s) listed")
        else:
            notes.append(f"{probe.PATH_MODELS} listed no model")

        n_ctx = _n_ctx_from_models_payload(models_payload)
        if n_ctx is None:
            notes.append("context size not reported by the model list")

        slots_total: int | None = None
        slots_busy: int | None = None
        slots_read = probe.read_slots(base_url)
        if slots_read.failure is not None:
            notes.append(slots_read.failure)
        else:
            counts = _slot_counts_from_payload(slots_read.payload)
            if counts is None:
                notes.append(f"slot state unavailable: {probe.PATH_SLOTS} had an unexpected shape")
            else:
                slots_total, slots_busy = counts

        return DiscoveredServer(
            base_url=base_url,
            source=source,
            kind=KIND_OPENAI,
            reachable=True,
            role=None,
            build=None,
            model_ids=model_ids,
            n_ctx=n_ctx,
            slots_total=slots_total,
            slots_busy=slots_busy,
            note="; ".join(notes),
        )

    @staticmethod
    def _unknown(
        base_url: str, *, source: str, note: str, kind: str = KIND_UNREACHABLE
    ) -> DiscoveredServer:
        """A candidate that is not a model server: either a listener that
        answered and is not a model API (``KIND_NOT_MODEL``), or one that
        answered nothing at all (``KIND_UNREACHABLE``, the default)."""
        return DiscoveredServer(
            base_url=base_url,
            source=source,
            kind=kind,
            reachable=False,
            role=None,
            build=None,
            model_ids=(),
            n_ctx=None,
            slots_total=None,
            slots_busy=None,
            note=note,
        )


def check_file_present(path: str) -> bool:
    """True when a model's backing file (or the mount holding it) exists."""
    if not path:
        return False
    try:
        return os.path.exists(os.path.expanduser(path))
    except (OSError, ValueError):
        return False

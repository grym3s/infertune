"""What the local llama.cpp servers actually have resident.

An AI user watching a sweep wants to know which model is loaded where, how
much context it was started with, whether its slots are busy, and whether
the files behind it are still on disk. None of that is a GPU reading, so
this module never touches the daemon or the render node: it asks each
server directly over HTTP and reports what came back.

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
  It is the reachability test: a JSON object here means the server is up
  even if nothing else answers.
- ``/v1/models`` returns ``{"data": [{"id": ...}, ...]}``. A router with
  no model loaded may answer with an error instead, which leaves
  ``model_ids`` empty without making the server unreachable.
- ``/slots`` returns a JSON list of slot objects (``id``, ``is_processing``,
  ``n_ctx``, ``n_prompt_tokens``, ``next_token``, ``speculative``). A
  router with no model loaded answers 400 with a JSON error, so "no slot
  state" is normal there, not a fault.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Sequence

log = logging.getLogger("client.models")

#: The two servers this machine runs by default. Only defaults; the user
#: can point the probe anywhere.
DEFAULT_SERVER_URLS: tuple[str, ...] = ("http://127.0.0.1:1246", "http://127.0.0.1:1248")

#: How long a single endpoint request may take before it is treated as
#: unreachable.
DEFAULT_TIMEOUT_S = 2.0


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


def _short_reason(exc: BaseException) -> str:
    """A one-clause reason for a failed request, for the ``note`` field."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        return f"unreachable ({exc.reason})"
    if isinstance(exc, ValueError):  # includes json.JSONDecodeError
        return "response was not valid JSON"
    return str(exc) or exc.__class__.__name__


def _n_ctx_from_props(payload: dict) -> int | None:
    """``default_generation_settings`` -> ``n_ctx`` when it is a positive int."""
    settings = payload.get("default_generation_settings")
    if not isinstance(settings, dict):
        return None
    value = settings.get("n_ctx")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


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


def _slot_counts_from_payload(payload: object) -> tuple[int, int] | None:
    """``/slots`` payload -> ``(total, busy)``, or None when it is not a list.

    Busy counts entries whose ``is_processing`` is truthy. A wrong shape is
    unavailable, never zero slots.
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
    """Asks a list of llama.cpp servers what they have resident.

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
    ) -> None:
        self.base_urls: tuple[str, ...] = tuple(str(url).rstrip("/") for url in base_urls)
        self.timeout_s = float(timeout_s)

    @property
    def description(self) -> str:
        return f"llama.cpp servers ({', '.join(self.base_urls) or 'none configured'})"

    # -- transport ----------------------------------------------------------

    def _get_json(self, base_url: str, path: str) -> object:
        url = f"{base_url}{path}"
        with urllib.request.urlopen(url, timeout=self.timeout_s) as response:
            raw = response.read().decode("utf-8", "replace")
        return json.loads(raw)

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
        notes: list[str] = []

        # /props decides reachability. Anything other than a JSON object
        # (a refusal, a timeout, an HTTP error, HTML, malformed JSON, or a
        # JSON array) means the server is not usable.
        try:
            props = self._get_json(base_url, self.PATH_PROPS)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return self._unreachable(
                base_url,
                f"{self.PATH_PROPS} did not answer with a JSON object: {_short_reason(exc)}",
            )
        if not isinstance(props, dict):
            return self._unreachable(
                base_url,
                f"{self.PATH_PROPS} answered with JSON {type(props).__name__}, not an object",
            )

        role = props.get("role")
        if not isinstance(role, str) or not role:
            role = None
            notes.append(f"{self.PATH_PROPS} did not report a role")

        build = props.get("build_info")
        if not isinstance(build, str) or not build:
            build = None
            notes.append(f"{self.PATH_PROPS} did not report build_info")

        n_ctx = _n_ctx_from_props(props)
        if n_ctx is None:
            notes.append(f"context size not reported by {self.PATH_PROPS}")

        # /v1/models is optional: a router with no model loaded errors here.
        model_ids: tuple[str, ...] = ()
        try:
            models_payload = self._get_json(base_url, self.PATH_MODELS)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            notes.append(f"no model list: {self.PATH_MODELS} {_short_reason(exc)}")
        else:
            ids = _model_ids_from_payload(models_payload)
            if ids is None:
                notes.append(f"no model list: {self.PATH_MODELS} had an unexpected shape")
            else:
                model_ids = ids

        # /slots is optional: a router with no model loaded errors here too.
        slots_total: int | None = None
        slots_busy: int | None = None
        try:
            slots_payload = self._get_json(base_url, self.PATH_SLOTS)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            notes.append(f"slot state unavailable: {self.PATH_SLOTS} {_short_reason(exc)}")
        else:
            counts = _slot_counts_from_payload(slots_payload)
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


def check_file_present(path: str) -> bool:
    """True when a model's backing file (or the mount holding it) exists."""
    if not path:
        return False
    try:
        return os.path.exists(os.path.expanduser(path))
    except (OSError, ValueError):
        return False

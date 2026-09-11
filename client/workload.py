"""Throughput sources: where the Binner reads real workload numbers from.

The Binner historically scored a sweep with
``(mean_gfx_clock_MHz * mean_busy%) / mean_power_W``, which is a synthetic
proxy for "does this offset help". For an AI workload the number that
matters is throughput per joule, and that number already exists: a
llama.cpp server publishes token counters, either on ``/metrics`` (when
started with ``--metrics``) or on ``/slots`` (no flags needed). This
module is the seam that lets the sweep read them.

Design rules, both enforced by tests:

- **Never fabricate a number.** A reading that could not be taken is
  ``None`` plus a ``note`` saying why. Zero and None are different things,
  and "I could not measure" must never look like "the workload did not run".
- **No new dependency.** Prometheus text format is parsed with the stdlib.

A source is only asked for throughput; it never drives the load and never
touches the GPU. The daemon keeps its privilege monopoly.
"""

from __future__ import annotations

import abc
import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

log = logging.getLogger("client.workload")

#: The on-demand router this machine serves models from (see the vault's
#: local-model-serving note). Only a default; the user can point elsewhere.
DEFAULT_LLAMA_BASE_URL = "http://127.0.0.1:1248"

#: How long a single scrape may take before it is treated as unreachable.
DEFAULT_TIMEOUT_S = 2.0

# llama.cpp Prometheus counter names. They are counters, so a rate needs
# two reads; the names have been stable across recent builds but a missing
# name is handled as "not measured" rather than an error.
METRIC_TOKENS_PREDICTED_TOTAL = "llamacpp:tokens_predicted_total"
METRIC_PROMPT_TOKENS_TOTAL = "llamacpp:prompt_tokens_total"
METRIC_REQUESTS_PROCESSING = "llamacpp:requests_processing"
METRIC_KV_CACHE_USAGE = "llamacpp:kv_cache_usage_ratio"

#: Metric families carried through to the step result as extra detail.
DETAIL_METRICS = (METRIC_REQUESTS_PROCESSING, METRIC_KV_CACHE_USAGE)


def parse_prometheus(text: str) -> dict[str, float]:
    """Parse a Prometheus text exposition into ``{name: value}``.

    A metric carrying a label set is summed across its label sets, which
    is what you want for a server-wide token counter across slots. Blank
    lines and ``#`` comments are ignored, and a single malformed line is
    skipped rather than failing the whole scrape, so one odd sample does
    not void an otherwise good measurement.
    """
    totals: dict[str, float] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        brace = line.find("{")
        if brace != -1:
            name = line[:brace].strip()
            close = line.rfind("}")
            rest = line[close + 1 :] if close != -1 else line[brace + 1 :]
        else:
            parts = line.split(None, 1)
            name = parts[0].strip()
            rest = parts[1] if len(parts) > 1 else ""
        fields = rest.split()
        if not fields or not name:
            continue
        try:
            value = float(fields[0])
        except ValueError:
            continue
        totals[name] = totals.get(name, 0.0) + value
    return totals


@dataclass
class ThroughputReading:
    """One throughput observation.

    ``tokens_per_s`` is average generation throughput over the measured
    window; ``prompt_tokens_per_s`` is the prefill rate over the same
    window. ``None`` means not measured, and ``note`` says why.
    """

    tokens_per_s: float | None = None
    prompt_tokens_per_s: float | None = None
    detail: dict[str, float] = field(default_factory=dict)
    note: str | None = None

    @property
    def measured(self) -> bool:
        return self.tokens_per_s is not None

    def to_dict(self) -> dict:
        return {
            "tokens_per_s": self.tokens_per_s,
            "prompt_tokens_per_s": self.prompt_tokens_per_s,
            "detail": dict(self.detail),
            "note": self.note,
        }


class ThroughputSource(abc.ABC):
    """A place the Binner can read real workload throughput from.

    Lifecycle per sweep step: ``begin()`` when the step's load starts,
    ``read()`` before the load is stopped, ``close()`` when the sweep ends.
    """

    #: Short human-readable identity, persisted alongside the results so a
    #: saved sweep can be told apart from one scored on the old proxy.
    description = "none"

    @abc.abstractmethod
    def begin(self) -> None:
        """Establish the baseline a later ``read()`` measures against."""

    @abc.abstractmethod
    def read(self) -> ThroughputReading:
        """Return throughput since ``begin()``. Never invent a value."""

    def close(self) -> None:
        """Release any resources. Safe to call more than once."""
        return None


class NullThroughput(ThroughputSource):
    """No throughput source: the sweep still records power, temp and clock.

    This is the honest default. A sweep run without one produces the old
    proxy score and says so, instead of silently reporting numbers that
    look like throughput but are not.
    """

    description = "none (the sweep records power, temp and clock only)"

    def begin(self) -> None:
        return None

    def read(self) -> ThroughputReading:
        return ThroughputReading(note="no throughput source configured")


class LlamaCppMetrics(ThroughputSource):
    """Real token rates from a llama.cpp server.

    Two endpoints can carry the numbers, and which one exists depends on
    how the server was launched. This was checked against the live
    servers on this machine rather than assumed:

    - ``/metrics`` (Prometheus) when the server runs with ``--metrics``.
      Exact and server-wide, but **off by default**, and a server without
      it answers 400 or 501 with an explanatory JSON error.
    - ``/slots``, which needs no flags. Each slot reports
      ``n_prompt_tokens`` and ``next_token[].n_decoded``, which are the
      counters needed for prompt and generation rates.

    The source probes both at ``begin()`` and stays with whichever
    answered for the rest of the step, so a single measurement window is
    never mixed across two different endpoints. Which one was used is
    recorded in :attr:`description`, so a saved sweep states where its
    numbers came from. A server with neither reports not-measured, never
    a zero.
    """

    #: Endpoint identities, recorded on the reading and in the description.
    KIND_PROMETHEUS = "prometheus /metrics"
    KIND_SLOTS = "slots"

    def __init__(self, base_url: str = DEFAULT_LLAMA_BASE_URL, *, timeout_s: float = DEFAULT_TIMEOUT_S):
        self.base_url = base_url.rstrip("/")
        self.timeout_s = float(timeout_s)
        self._kind: str | None = None
        self._baseline: dict[str, float] | None = None
        self._baseline_ts: float | None = None

    @property
    def description(self) -> str:
        kind = self._kind or "no endpoint answered"
        return f"llama.cpp at {self.base_url} via {kind}"

    # -- transport ----------------------------------------------------------

    def _get_text(self, path: str) -> str:
        url = f"{self.base_url}{path}"
        with urllib.request.urlopen(url, timeout=self.timeout_s) as response:
            return response.read().decode("utf-8", "replace")

    def _get_json(self, path: str) -> object:
        return json.loads(self._get_text(path))

    # -- endpoint probing ---------------------------------------------------

    @staticmethod
    def _totals_from_slots(payload: object) -> dict[str, float] | None:
        """Map a ``/slots`` payload onto the same canonical counter names the
        Prometheus scrape produces, so the rate maths is shared."""
        if not isinstance(payload, list):
            return None
        predicted = 0.0
        prompt = 0.0
        found = False
        for slot in payload:
            if not isinstance(slot, dict):
                continue
            prompt_tokens = slot.get("n_prompt_tokens")
            if isinstance(prompt_tokens, (int, float)):
                prompt += float(prompt_tokens)
                found = True
            next_token = slot.get("next_token")
            entries = next_token if isinstance(next_token, list) else [next_token]
            for entry in entries:
                if isinstance(entry, dict):
                    decoded = entry.get("n_decoded")
                    if isinstance(decoded, (int, float)):
                        predicted += float(decoded)
                        found = True
        if not found:
            return None
        return {
            METRIC_TOKENS_PREDICTED_TOTAL: predicted,
            METRIC_PROMPT_TOKENS_TOTAL: prompt,
        }

    def _probe(self) -> tuple[str | None, dict[str, float] | None]:
        """Return the first endpoint that actually carries token counters."""
        try:
            totals = parse_prometheus(self._get_text("/metrics"))
            if METRIC_TOKENS_PREDICTED_TOTAL in totals:
                return self.KIND_PROMETHEUS, totals
        except (urllib.error.URLError, OSError, ValueError):
            pass
        try:
            totals = self._totals_from_slots(self._get_json("/slots"))
            if totals is not None:
                return self.KIND_SLOTS, totals
        except (urllib.error.URLError, OSError, ValueError):
            pass
        return None, None

    def _fetch(self) -> dict[str, float] | None:
        """Re-read whichever endpoint ``begin()`` settled on."""
        if self._kind == self.KIND_PROMETHEUS:
            return parse_prometheus(self._get_text("/metrics"))
        if self._kind == self.KIND_SLOTS:
            return self._totals_from_slots(self._get_json("/slots"))
        return None

    # -- ThroughputSource ---------------------------------------------------

    def begin(self) -> None:
        """Probe for an endpoint and take the baseline counters. A failure
        here is recorded, not raised, so a metrics outage degrades the sweep
        instead of killing it."""
        self._kind = None
        self._baseline = None
        try:
            self._kind, self._baseline = self._probe()
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.debug("throughput baseline probe failed: %s", exc)
        self._baseline_ts = time.monotonic()

    def read(self) -> ThroughputReading:
        if self._baseline is None or self._baseline_ts is None or self._kind is None:
            return ThroughputReading(
                note=(
                    f"no baseline: neither /metrics nor /slots on {self.base_url} "
                    "carried token counters at step start"
                )
            )
        try:
            current = self._fetch()
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return ThroughputReading(note=f"{self._kind} unreachable at step end: {exc}")
        if current is None:
            return ThroughputReading(note=f"{self._kind} returned no counters at step end")

        elapsed = time.monotonic() - self._baseline_ts
        if elapsed <= 0:
            return ThroughputReading(note="zero measurement window")

        tokens_per_s = self._rate(METRIC_TOKENS_PREDICTED_TOTAL, current, elapsed)
        prompt_per_s = self._rate(METRIC_PROMPT_TOKENS_TOTAL, current, elapsed)
        counter_reset = tokens_per_s is None and METRIC_TOKENS_PREDICTED_TOTAL in current

        detail = {name: current[name] for name in DETAIL_METRICS if name in current}
        note = None
        if tokens_per_s is None:
            note = (
                f"{METRIC_TOKENS_PREDICTED_TOTAL} went backwards on {self._kind}"
                " (a new task started mid-step)"
                if counter_reset
                else f"{METRIC_TOKENS_PREDICTED_TOTAL} missing from {self._kind}"
            )
        return ThroughputReading(
            tokens_per_s=tokens_per_s,
            prompt_tokens_per_s=prompt_per_s,
            detail=detail,
            note=note,
        )

    def _rate(self, name: str, current: dict[str, float], elapsed: float) -> float | None:
        assert self._baseline is not None
        before = self._baseline.get(name)
        after = current.get(name)
        if before is None or after is None:
            return None
        delta = after - before
        if delta < 0:
            return None
        return delta / elapsed


def build_throughput_source(spec: str | None) -> ThroughputSource:
    """Turn a user-supplied spec into a source.

    Accepted forms::

        ""  or  "none"                 no throughput source
        "llamacpp"                     llama.cpp at the default router URL
        "llamacpp:http://host:port"    llama.cpp at an explicit base URL
        "http://host:port"             shorthand for the line above

    An unrecognised spec is reported by :class:`NullThroughput` rather than
    guessed at, because a wrongly-guessed endpoint silently produces no
    measurement and the user would never know why.
    """
    text = (spec or "").strip()
    if not text or text.lower() == "none":
        return NullThroughput()
    lowered = text.lower()
    if lowered.startswith("llamacpp"):
        _, _, remainder = text.partition(":")
        base_url = remainder.strip() or DEFAULT_LLAMA_BASE_URL
        if not base_url.startswith("http"):
            base_url = f"http://{base_url}"
        return LlamaCppMetrics(base_url)
    if lowered.startswith("http://") or lowered.startswith("https://"):
        return LlamaCppMetrics(text)
    log.warning("unrecognised throughput source spec %r; recording no throughput", spec)
    return NullThroughput()

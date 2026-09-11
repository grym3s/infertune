"""Throughput sources: where the Binner reads real workload numbers from.

The Binner historically scored a sweep with
``(mean_gfx_clock_MHz * mean_busy%) / mean_power_W``, which is a synthetic
proxy for "does this offset help". For an AI workload the number that
matters is throughput per joule, and that number already exists: a
llama.cpp server publishes token counters, either on ``/metrics`` (when
started with ``--metrics``) or on ``/slots`` (no flags needed). This
module is the seam that lets the sweep read them.

The adapters here are platform agnostic by construction. Every source is
a plain HTTP GET through :mod:`urllib` or a plain file read through the
standard library; none of them touches a driver, a device node or a
POSIX-only API. They therefore already cover Windows: the same source
classes measure throughput on Windows and on Linux with no conditional
imports and no separate code path, so Windows parity of throughput
measurement needs no platform-specific code. This is why the feature is
useful on other inference servers too: vLLM speaks the same Prometheus
text format, and the command adapter reads whatever file a user's own
workload chooses to write.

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
import math
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

log = logging.getLogger("client.workload")

#: The on-demand router this machine serves models from (see the vault's
#: local-model-serving note). Only a default; the user can point elsewhere.
DEFAULT_LLAMA_BASE_URL = "http://127.0.0.1:1248"

#: Where a vLLM OpenAI server listens unless told otherwise. Only a
#: default, same convention as the llama.cpp URL above: a bare ``vllm``
#: spec uses it, ``vllm:<url>`` overrides it.
DEFAULT_VLLM_BASE_URL = "http://127.0.0.1:8000"

#: How long a single scrape may take before it is treated as unreachable.
DEFAULT_TIMEOUT_S = 2.0

# llama.cpp Prometheus counter names. They are counters, so a rate needs
# two reads; the names have been stable across recent builds but a missing
# name is handled as "not measured" rather than an error.
METRIC_TOKENS_PREDICTED_TOTAL = "llamacpp:tokens_predicted_total"
METRIC_PROMPT_TOKENS_TOTAL = "llamacpp:prompt_tokens_total"
METRIC_REQUESTS_PROCESSING = "llamacpp:requests_processing"
METRIC_KV_CACHE_USAGE = "llamacpp:kv_cache_usage_ratio"

# vLLM Prometheus counters. The canonical, current names are the
# ``_total`` counters below, but vLLM has renamed its metrics across
# versions (older builds dropped or added a ``_total`` suffix). The
# resolver looks the counter up by family prefix and accepts any variant
# that ends in ``_total``, so a rename does not read as an idle server.
METRIC_VLLM_GENERATION_TOKENS_TOTAL = "vllm:generation_tokens_total"
METRIC_VLLM_PROMPT_TOKENS_TOTAL = "vllm:prompt_tokens_total"
METRIC_VLLM_REQUEST_SUCCESS_TOTAL = "vllm:request_success_total"

#: How many bytes of the tail of a command workload file are scanned. A
#: small file is read whole; a long log is only tailed, because the most
#: recent line is the current value and the file may grow without bound.
MAX_COMMAND_TAIL_BYTES = 1 << 20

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


def _resolve_counter_name(totals: dict[str, float], expected_total: str) -> str | None:
    """Find the counter a Prometheus dump actually carries.

    ``expected_total`` is the canonical ``_total`` name a current server
    uses. Metric families have been renamed across server versions, so the
    lookup falls back to the family prefix (the canonical name without its
    ``_total`` suffix) and accepts any name in ``totals`` that starts with
    that prefix and ends in ``_total``. Returns ``None`` when nothing
    matches, which the caller turns into a missing-counter note rather
    than a zero.
    """
    if expected_total in totals:
        return expected_total
    suffix = "_total"
    family = expected_total[: -len(suffix)] if expected_total.endswith(suffix) else expected_total
    candidates = sorted(name for name in totals if name.startswith(family) and name.endswith(suffix))
    return candidates[0] if candidates else None


def _counter_delta_rate(before: float | None, after: float | None, elapsed: float) -> float | None:
    """Tokens per second from two counter reads, or ``None``.

    ``None`` on either side means the counter was not present for that
    read. A negative delta means the counter restarted mid-window, which
    is not a rate, so it is also ``None`` rather than a made-up number.
    """
    if before is None or after is None:
        return None
    delta = after - before
    if delta < 0:
        return None
    return delta / elapsed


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


class VllmMetrics(ThroughputSource):
    """Real token rates from a vLLM OpenAI server.

    vLLM serves the same Prometheus text format llama.cpp does, on
    ``/metrics`` (always on, no flag), so the numbers come from one
    endpoint rather than the probe-and-fall-back dance llama.cpp needs.
    The counters are ``vllm:generation_tokens_total`` and
    ``vllm:prompt_tokens_total``, with ``vllm:request_success_total``
    carried through as extra detail. Those are counters, so a rate needs
    two reads and the same honesty rules as :class:`LlamaCppMetrics`: a
    counter that restarted mid-window (negative delta) is not a rate, and
    a counter that is absent is ``None`` with a note naming it, never a
    zero.

    Because vLLM has renamed its metrics across versions, the counters are
    looked up by family prefix and any variant ending in ``_total`` is
    accepted, so a rename reads as missing (with the canonical name in the
    note) rather than as an idle server. Which endpoint was used is
    recorded in :attr:`description`.
    """

    #: Endpoint identity, recorded on the reading and in the description.
    KIND_PROMETHEUS = "prometheus /metrics"

    def __init__(self, base_url: str = DEFAULT_VLLM_BASE_URL, *, timeout_s: float = DEFAULT_TIMEOUT_S):
        self.base_url = base_url.rstrip("/")
        self.timeout_s = float(timeout_s)
        self._kind: str | None = None
        self._baseline: dict[str, float] | None = None
        self._baseline_ts: float | None = None

    @property
    def description(self) -> str:
        kind = self._kind or "no endpoint answered"
        return f"vLLM at {self.base_url} via {kind}"

    # -- transport ----------------------------------------------------------

    def _get_text(self, path: str) -> str:
        url = f"{self.base_url}{path}"
        with urllib.request.urlopen(url, timeout=self.timeout_s) as response:
            return response.read().decode("utf-8", "replace")

    # -- rate maths ---------------------------------------------------------

    def _rate_for_family(self, family: str, current: dict[str, float], elapsed: float) -> float | None:
        """Rate for one counter family, resolving each read independently so
        a family renamed between the two scrapes still lines up."""
        assert self._baseline is not None
        name_before = _resolve_counter_name(self._baseline, family)
        name_after = _resolve_counter_name(current, family)
        if name_before is None or name_after is None:
            return None
        return _counter_delta_rate(self._baseline[name_before], current[name_after], elapsed)

    # -- ThroughputSource ---------------------------------------------------

    def begin(self) -> None:
        """Take the baseline counters. A failure here is recorded, not
        raised, so a metrics outage degrades the sweep instead of killing
        it. The endpoint kind is fixed here so one window is never mixed
        across two scrapes of different shapes."""
        self._kind = None
        self._baseline = None
        try:
            totals = parse_prometheus(self._get_text("/metrics"))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.debug("vLLM throughput baseline scrape failed: %s", exc)
            totals = None
        if totals is not None:
            self._kind = self.KIND_PROMETHEUS
            self._baseline = totals
        self._baseline_ts = time.monotonic()

    def read(self) -> ThroughputReading:
        if self._baseline is None or self._baseline_ts is None or self._kind is None:
            return ThroughputReading(
                note=f"no baseline: /metrics on {self.base_url} did not answer at step start"
            )
        try:
            current = parse_prometheus(self._get_text("/metrics"))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return ThroughputReading(note=f"{self._kind} unreachable at step end: {exc}")

        elapsed = time.monotonic() - self._baseline_ts
        if elapsed <= 0:
            return ThroughputReading(note="zero measurement window")

        tokens_per_s = self._rate_for_family(METRIC_VLLM_GENERATION_TOKENS_TOTAL, current, elapsed)
        prompt_per_s = self._rate_for_family(METRIC_VLLM_PROMPT_TOKENS_TOTAL, current, elapsed)

        detail: dict[str, float] = {}
        success_name = _resolve_counter_name(current, METRIC_VLLM_REQUEST_SUCCESS_TOTAL)
        if success_name is not None:
            detail[METRIC_VLLM_REQUEST_SUCCESS_TOTAL] = current[success_name]

        note = None
        if tokens_per_s is None:
            if _resolve_counter_name(current, METRIC_VLLM_GENERATION_TOKENS_TOTAL) is None:
                note = f"{METRIC_VLLM_GENERATION_TOKENS_TOTAL} missing from {self._kind}"
            elif _resolve_counter_name(self._baseline, METRIC_VLLM_GENERATION_TOKENS_TOTAL) is None:
                note = (
                    f"{METRIC_VLLM_GENERATION_TOKENS_TOTAL} was absent from the baseline scrape"
                    f" on {self._kind}"
                )
            else:
                note = (
                    f"{METRIC_VLLM_GENERATION_TOKENS_TOTAL} went backwards on {self._kind}"
                    " (the server restarted or a new task started mid-step)"
                )
        return ThroughputReading(
            tokens_per_s=tokens_per_s,
            prompt_tokens_per_s=prompt_per_s,
            detail=detail,
            note=note,
        )


class CommandThroughput(ThroughputSource):
    """Throughput read from a file the user's own workload writes.

    This is the escape hatch for any server or workload that is not
    llama.cpp or vLLM. The caller names a regular expression with exactly
    one capture group (the number) and a file path; the workload is
    responsible for writing its current throughput into that file or log,
    one value per line as it proceeds. The source reports the value
    captured from the LAST match in the file, because a workload appends
    and the most recent line is the current value, not a stale average.

    The expression is compiled once, at construction, and a pattern with
    no capture group, or one that will not compile, raises ``ValueError``
    there: a bad pattern is a configuration mistake and should surface
    where it is made, not silently produce no measurement at sweep time.
    Everything that can go wrong *during* a read (file not there yet, file
    empty, nothing matches, the captured text is not a number, the file is
    locked or being rewritten by the writer) is reported as not-measured:
    ``None`` with a note saying which case it was. A read never raises and
    never reports a zero it did not actually read.
    """

    def __init__(
        self,
        pattern: str,
        path: str | os.PathLike[str],
        *,
        max_tail_bytes: int = MAX_COMMAND_TAIL_BYTES,
    ):
        try:
            compiled = re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"command throughput pattern {pattern!r} will not compile: {exc}") from exc
        if compiled.groups < 1:
            raise ValueError(
                f"command throughput pattern {pattern!r} has no capture group;"
                " it needs exactly one, around the number"
            )
        self.pattern = pattern
        self._regex = compiled
        self.path = os.fspath(path)
        self.max_tail_bytes = max(1, int(max_tail_bytes))
        self._begun_ts: float | None = None

    @property
    def description(self) -> str:
        return f"command workload file {self.path} (pattern {self.pattern!r})"

    # -- ThroughputSource ---------------------------------------------------

    def begin(self) -> None:
        """Nothing to baseline: the file carries the current value, not a
        counter to delta. Record the window start for completeness."""
        self._begun_ts = time.monotonic()

    def read(self) -> ThroughputReading:
        value, note = self._read_last_match()
        if value is None:
            return ThroughputReading(note=note)
        return ThroughputReading(tokens_per_s=value)

    # -- file reading -------------------------------------------------------

    def _read_last_match(self) -> tuple[float | None, str | None]:
        """Return the number captured by the last regex match, or a reason.

        Every failure comes back as ``(None, note)``; this method never
        raises, so a writer holding the file open cannot kill a sweep.
        """
        try:
            size = os.path.getsize(self.path)
        except FileNotFoundError:
            return None, f"throughput file {self.path} does not exist yet"
        except OSError as exc:
            return None, f"throughput file {self.path} is not readable: {exc}"
        if size == 0:
            return None, f"throughput file {self.path} is empty"
        try:
            with open(self.path, "rb") as handle:
                if size > self.max_tail_bytes:
                    handle.seek(size - self.max_tail_bytes)
                raw = handle.read()
        except OSError as exc:
            return None, f"could not read throughput file {self.path} (it may be in use): {exc}"
        text = raw.decode("utf-8", "replace")
        matches = list(self._regex.finditer(text))
        if not matches:
            return None, f"no line in {self.path} matched {self.pattern!r}"
        captured = matches[-1].group(1)
        try:
            value = float(captured.strip())
        except (AttributeError, TypeError, ValueError):
            return None, f"last match in {self.path} was not a number: {captured!r}"
        if not math.isfinite(value):
            return None, f"last match in {self.path} was not a finite number: {captured!r}"
        return value, None


def build_throughput_source(spec: str | None) -> ThroughputSource:
    """Turn a user-supplied spec into a source.

    Accepted forms::

        ""  or  "none"                 no throughput source
        "llamacpp"                     llama.cpp at the default router URL
        "llamacpp:http://host:port"    llama.cpp at an explicit base URL
        "llamacpp:host:port"           explicit base URL, scheme assumed http
        "vllm"                         vLLM at the default vLLM URL
        "vllm:http://host:port"        vLLM at an explicit base URL
        "vllm:host:port"               explicit base URL, scheme assumed http
        "cmd:<regex>@<path>"           a number the user's workload writes
        "http://host:port"             shorthand for a llama.cpp base URL

    The ``vllm`` forms follow the same convention as ``llamacpp``: the bare
    word uses :data:`DEFAULT_VLLM_BASE_URL`, and the suffix after the colon
    is an explicit base URL with ``http://`` assumed when no scheme is
    given.

    For ``cmd:`` the spec is split on the LAST ``@``, so a regular
    expression may itself contain ``@`` characters. Everything before that
    last ``@`` is the regex (with exactly one capture group, around the
    number) and everything after it is the file or log path. A ``cmd:``
    spec with no ``@``, or with an empty regex or an empty path, is not
    recognised, and a bad regex falls back too rather than raising out of a
    sweep.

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
    if lowered == "vllm" or lowered.startswith("vllm:"):
        _, _, remainder = text.partition(":")
        base_url = remainder.strip() or DEFAULT_VLLM_BASE_URL
        if not base_url.startswith("http"):
            base_url = f"http://{base_url}"
        return VllmMetrics(base_url)
    if lowered.startswith("cmd:"):
        body = text[len("cmd:") :]
        pattern, separator, path = body.rpartition("@")
        if not separator or not pattern.strip() or not path.strip():
            log.warning(
                "unrecognised command throughput spec %r (needs cmd:<regex>@<path>);"
                " recording no throughput",
                spec,
            )
            return NullThroughput()
        try:
            return CommandThroughput(pattern.strip(), path.strip())
        except ValueError as exc:
            log.warning("bad command throughput spec %r: %s; recording no throughput", spec, exc)
            return NullThroughput()
    if lowered.startswith("http://") or lowered.startswith("https://"):
        return LlamaCppMetrics(text)
    log.warning("unrecognised throughput source spec %r; recording no throughput", spec)
    return NullThroughput()

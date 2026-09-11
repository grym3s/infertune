"""Exercises `client.workload`: the Prometheus parser, the llama.cpp metrics
source, and the spec factory.

The point of these tests is the no-fabrication rule. A source that cannot
measure must report None with a reason, never a zero and never a guess, so
these tests assert on the difference between "0 tokens/s" and "not
measured" as much as on the arithmetic.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from client.workload import (
    LlamaCppMetrics,
    METRIC_KV_CACHE_USAGE,
    METRIC_PROMPT_TOKENS_TOTAL,
    METRIC_REQUESTS_PROCESSING,
    METRIC_TOKENS_PREDICTED_TOTAL,
    NullThroughput,
    build_throughput_source,
    parse_prometheus,
)


class _FakeLlamaCpp:
    """A minimal stand-in for a llama.cpp server's /metrics endpoint.

    Counters are mutable so a test can advance them between `begin()` and
    `read()` and assert on the derived rate.
    """

    def __init__(self) -> None:
        self.tokens_predicted = 0.0
        self.prompt_tokens = 0.0
        self.requests_processing = 1.0
        self.kv_cache_usage = 0.42
        self.fail = False
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _body(self) -> str:
        return (
            "# HELP llamacpp:tokens_predicted_total tokens\n"
            "# TYPE llamacpp:tokens_predicted_total counter\n"
            f"{METRIC_TOKENS_PREDICTED_TOTAL} {self.tokens_predicted}\n"
            f"{METRIC_PROMPT_TOKENS_TOTAL} {self.prompt_tokens}\n"
            f'{METRIC_REQUESTS_PROCESSING}{{slot_id="0"}} {self.requests_processing}\n'
            f"{METRIC_KV_CACHE_USAGE} {self.kv_cache_usage}\n"
        )

    def start(self) -> None:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                wants_metrics = self.path == "/metrics"
                if outer.fail or not wants_metrics:
                    self.send_error(404)
                    return
                body = outer._body().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return None

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None


# -- parser -----------------------------------------------------------------


def test_parse_prometheus_reads_plain_gauges():
    parsed = parse_prometheus("llamacpp:kv_cache_usage_ratio 0.75\n")
    assert parsed[METRIC_KV_CACHE_USAGE] == 0.75


def test_parse_prometheus_skips_comments_blank_lines_and_garbage():
    text = (
        "# HELP something help text\n"
        "# TYPE something counter\n"
        "\n"
        "   \n"
        "garbage_without_value\n"
        "good_metric 3.5\n"
        "bad_metric not_a_number\n"
    )
    parsed = parse_prometheus(text)
    assert parsed == {"good_metric": 3.5}


def test_parse_prometheus_sums_label_sets():
    """A server-wide token counter is split across slots, so the total is
    what the labels add up to."""
    text = (
        'llamacpp:tokens_predicted_total{slot_id="0"} 100\n'
        'llamacpp:tokens_predicted_total{slot_id="1"} 25\n'
    )
    parsed = parse_prometheus(text)
    assert parsed[METRIC_TOKENS_PREDICTED_TOTAL] == 125


def test_parse_prometheus_accepts_a_trailing_timestamp():
    parsed = parse_prometheus("some_counter 42 1699999999000\n")
    assert parsed["some_counter"] == 42.0


# -- llama.cpp source -------------------------------------------------------


def test_llama_cpp_source_measures_a_real_rate():
    server = _FakeLlamaCpp()
    server.start()
    try:
        source = LlamaCppMetrics(server.base_url)
        source.begin()

        # Pin the window so the arithmetic is checkable rather than timing
        # dependent, then advance the counters by a known amount.
        source._baseline_ts = time.monotonic() - 2.0
        server.tokens_predicted = 100.0
        server.prompt_tokens = 400.0

        reading = source.read()
        assert reading.measured
        assert reading.note is None
        # 100 tokens over ~2s. Allow slack for the real elapsed time being a
        # hair over 2.0 and for scheduling jitter.
        tokens_per_s = reading.tokens_per_s
        prompt_per_s = reading.prompt_tokens_per_s
        assert tokens_per_s is not None and 45.0 <= tokens_per_s <= 55.0
        assert prompt_per_s is not None and 180.0 <= prompt_per_s <= 220.0
        assert reading.detail[METRIC_REQUESTS_PROCESSING] == 1.0
        assert reading.detail[METRIC_KV_CACHE_USAGE] == 0.42
    finally:
        server.stop()


def test_llama_cpp_source_reports_zero_when_the_workload_is_genuinely_idle():
    """Zero is a real measurement and must be distinguishable from None."""
    server = _FakeLlamaCpp()
    server.start()
    try:
        source = LlamaCppMetrics(server.base_url)
        source.begin()
        source._baseline_ts = time.monotonic() - 2.0
        reading = source.read()
        assert reading.tokens_per_s == 0.0
        assert reading.measured
    finally:
        server.stop()


def test_llama_cpp_source_never_invents_a_number_when_unreachable():
    server = _FakeLlamaCpp()
    server.start()
    try:
        source = LlamaCppMetrics(server.base_url)
        source.begin()
        server.fail = True
        reading = source.read()
        assert reading.tokens_per_s is None
        assert not reading.measured
        assert reading.note is not None and "unreachable" in reading.note
    finally:
        server.stop()


def test_llama_cpp_source_reports_no_baseline_when_the_server_was_down_at_start():
    source = LlamaCppMetrics("http://127.0.0.1:1")  # nothing listening
    source.begin()
    reading = source.read()
    assert reading.tokens_per_s is None
    assert reading.note is not None and "no baseline" in reading.note


def test_llama_cpp_source_treats_a_counter_reset_as_not_measured():
    """A llama.cpp restart resets the counters; a negative delta is not a
    rate and must not be reported as one."""
    server = _FakeLlamaCpp()
    server.start()
    try:
        source = LlamaCppMetrics(server.base_url)
        server.tokens_predicted = 500.0
        source.begin()
        source._baseline_ts = time.monotonic() - 2.0
        server.tokens_predicted = 10.0  # server restarted
        reading = source.read()
        assert reading.tokens_per_s is None
        assert reading.note is not None and "backwards" in reading.note
    finally:
        server.stop()


def test_llama_cpp_source_reports_missing_counter_explicitly():
    server = _FakeLlamaCpp()
    server.start()
    try:
        source = LlamaCppMetrics(server.base_url)
        source.begin()
        # Rewrite the body so the predicted-tokens counter is absent.
        server._body = lambda: "llamacpp:other_metric 1\n"  # type: ignore[method-assign]
        reading = source.read()
        assert reading.tokens_per_s is None
        assert reading.note is not None
        assert METRIC_TOKENS_PREDICTED_TOTAL in reading.note
    finally:
        server.stop()


def test_llama_cpp_source_returns_none_rates_when_only_the_readback_is_missing():
    """A counter present at the end but not at the start is not a rate."""
    server = _FakeLlamaCpp()
    server.start()
    try:
        source = LlamaCppMetrics(server.base_url)
        source.begin()
        source._baseline = {}  # baseline scrape had no counters at all
        source._baseline_ts = time.monotonic() - 2.0
        server.tokens_predicted = 100.0
        reading = source.read()
        assert reading.tokens_per_s is None
        assert reading.prompt_tokens_per_s is None
    finally:
        server.stop()


# -- the default and the factory --------------------------------------------


def test_null_source_reports_not_measured():
    reading = NullThroughput().read()
    assert reading.tokens_per_s is None
    assert reading.note == "no throughput source configured"


def test_build_throughput_source_none_and_blank_are_the_null_source():
    assert isinstance(build_throughput_source(None), NullThroughput)
    assert isinstance(build_throughput_source(""), NullThroughput)
    assert isinstance(build_throughput_source("   "), NullThroughput)
    assert isinstance(build_throughput_source("none"), NullThroughput)


def test_build_throughput_source_default_llamacpp_uses_the_router_url():
    source = build_throughput_source("llamacpp")
    assert isinstance(source, LlamaCppMetrics)
    assert source.base_url == "http://127.0.0.1:1248"


def test_build_throughput_source_accepts_an_explicit_url():
    source = build_throughput_source("llamacpp:http://127.0.0.1:9999")
    assert isinstance(source, LlamaCppMetrics)
    assert source.base_url == "http://127.0.0.1:9999"


def test_build_throughput_source_accepts_a_bare_url():
    source = build_throughput_source("http://127.0.0.1:8080")
    assert isinstance(source, LlamaCppMetrics)
    assert source.base_url == "http://127.0.0.1:8080"


def test_build_throughput_source_accepts_a_host_port_shorthand():
    source = build_throughput_source("llamacpp:127.0.0.1:9999")
    assert isinstance(source, LlamaCppMetrics)
    assert source.base_url == "http://127.0.0.1:9999"


def test_build_throughput_source_falls_back_rather_than_guessing():
    """An unrecognised spec must not silently become some arbitrary endpoint:
    the user would see no measurement and have no idea why."""
    source = build_throughput_source("vllm-or-something")
    assert isinstance(source, NullThroughput)


def test_description_names_the_endpoint_so_a_saved_sweep_is_self_describing():
    source = build_throughput_source("llamacpp:127.0.0.1:9999")
    assert "127.0.0.1:9999" in source.description
    assert "not" not in NullThroughput().description.lower().split("(")[0]


# -- the /slots fallback ----------------------------------------------------
#
# Observed on the live servers on this machine: the R9700 router and the
# Strix server both answer /metrics with an explanatory 400/501 because
# they were not started with `--metrics`, while /slots answers with real
# per-slot counters. The fallback is what makes the feature work without
# a config change, so it gets the same scrutiny as the primary path.


class _FakeLlamaSlots:
    """A fake server that has no /metrics but a real /slots payload.

    The slot shape is copied from the live Strix server so the parser is
    tested against what llama.cpp actually emits, not an invented shape.
    """

    def __init__(self) -> None:
        self.n_decoded = 0.0
        self.n_prompt_tokens = 0.0
        self.metrics_error_code = 501
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _slots_body(self) -> str:
        return json.dumps(
            [
                {
                    "id": 0,
                    "id_task": 12442,
                    "is_processing": False,
                    "n_ctx": 262144,
                    "n_prompt_tokens": self.n_prompt_tokens,
                    "n_prompt_tokens_cache": 0,
                    "n_prompt_tokens_processed": 0,
                    "next_token": [
                        {"has_next_token": False, "has_new_line": False, "n_remain": -1, "n_decoded": self.n_decoded}
                    ],
                    "speculative": True,
                },
                {
                    "id": 1,
                    "id_task": 0,
                    "is_processing": False,
                    "n_ctx": 262144,
                    "n_prompt_tokens": 0,
                    "next_token": [{"n_decoded": 0}],
                    "speculative": True,
                },
            ]
        )

    def start(self) -> None:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                if self.path == "/slots":
                    body = outer._slots_body().encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                error = json.dumps(
                    {
                        "error": {
                            "code": outer.metrics_error_code,
                            "message": "This server does not support metrics endpoint. "
                            "Start it with `--metrics`",
                            "type": "not_supported_error",
                        }
                    }
                ).encode("utf-8")
                self.send_response(outer.metrics_error_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(error)))
                self.end_headers()
                self.wfile.write(error)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return None

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server = server
        self.port = server.server_address[1]
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None


def test_llama_cpp_falls_back_to_slots_when_metrics_is_not_enabled():
    server = _FakeLlamaSlots()
    server.start()
    try:
        source = LlamaCppMetrics(server.base_url)
        source.begin()
        assert source._kind == LlamaCppMetrics.KIND_SLOTS

        source._baseline_ts = time.monotonic() - 2.0
        server.n_decoded = 60.0
        server.n_prompt_tokens = 600.0
        reading = source.read()

        assert reading.measured
        assert reading.note is None
        tokens_per_s = reading.tokens_per_s
        prompt_per_s = reading.prompt_tokens_per_s
        assert tokens_per_s is not None and 27.0 <= tokens_per_s <= 33.0
        assert prompt_per_s is not None and 270.0 <= prompt_per_s <= 330.0
        assert "slots" in source.description
    finally:
        server.stop()


def test_llama_cpp_slots_fallback_handles_a_400_from_metrics_too():
    """The R9700 router answers 400 (not 501) for /metrics; both must fall
    through to /slots."""
    server = _FakeLlamaSlots()
    server.metrics_error_code = 400
    server.start()
    try:
        source = LlamaCppMetrics(server.base_url)
        source.begin()
        assert source._kind == LlamaCppMetrics.KIND_SLOTS
        assert source.read().tokens_per_s == 0.0
    finally:
        server.stop()


def test_llama_cpp_probes_metrics_first_when_both_are_available():
    """The Prometheus path is the more accurate one, so it wins when it works."""
    server = _FakeLlamaCpp()
    server.start()
    try:
        source = LlamaCppMetrics(server.base_url)
        source.begin()
        assert source._kind == LlamaCppMetrics.KIND_PROMETHEUS
        assert "prometheus" in source.description
    finally:
        server.stop()


def test_slots_mapping_sums_across_slots_and_tolerates_odd_shapes():
    totals = LlamaCppMetrics._totals_from_slots(
        [
            {"n_prompt_tokens": 100, "next_token": [{"n_decoded": 10}]},
            {"n_prompt_tokens": 5, "next_token": [{"n_decoded": 2}]},
        ]
    )
    assert totals is not None
    assert totals[METRIC_TOKENS_PREDICTED_TOTAL] == 12.0
    assert totals[METRIC_PROMPT_TOKENS_TOTAL] == 105.0


def test_slots_mapping_returns_none_rather_than_zero_for_a_payload_without_counters():
    assert LlamaCppMetrics._totals_from_slots([]) is None
    assert LlamaCppMetrics._totals_from_slots({"not": "a list"}) is None
    assert LlamaCppMetrics._totals_from_slots([{"unrelated": 1}]) is None


def test_slots_mapping_accepts_a_bare_next_token_object():
    """Some builds emit next_token as an object rather than a list."""
    totals = LlamaCppMetrics._totals_from_slots(
        [{"n_prompt_tokens": 7, "next_token": {"n_decoded": 3}}]
    )
    assert totals is not None
    assert totals[METRIC_TOKENS_PREDICTED_TOTAL] == 3.0
    assert totals[METRIC_PROMPT_TOKENS_TOTAL] == 7.0


def test_llama_cpp_reports_no_baseline_when_neither_endpoint_works():
    """A server with no usable endpoint must say so, not report idle."""
    server = _FakeLlamaSlots()
    server.start()
    try:
        source = LlamaCppMetrics(server.base_url)
        original = source._get_json

        def _no_slots(path: str) -> object:
            if path == "/slots":
                raise ValueError("no slots here")
            return original(path)

        source._get_json = _no_slots  # type: ignore[method-assign]
        source.begin()
        reading = source.read()
        assert reading.tokens_per_s is None
        assert reading.note is not None
        assert "neither /metrics nor /slots" in reading.note
    finally:
        server.stop()

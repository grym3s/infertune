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

import pytest

from client.workload import (
    CommandThroughput,
    DEFAULT_VLLM_BASE_URL,
    LlamaCppMetrics,
    METRIC_KV_CACHE_USAGE,
    METRIC_PROMPT_TOKENS_TOTAL,
    METRIC_REQUESTS_PROCESSING,
    METRIC_TOKENS_PREDICTED_TOTAL,
    METRIC_VLLM_GENERATION_TOKENS_TOTAL,
    METRIC_VLLM_PROMPT_TOKENS_TOTAL,
    METRIC_VLLM_REQUEST_SUCCESS_TOTAL,
    NullThroughput,
    VllmMetrics,
    _resolve_counter_name,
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


# -- the vLLM source --------------------------------------------------------
#
# vLLM serves Prometheus on /metrics with no flag, so unlike llama.cpp there
# is only one endpoint. The fake below emits the real metric family names
# (vllm:generation_tokens_total, vllm:prompt_tokens_total,
# vllm:request_success_total) with a label set, the way a live server does.


class _FakeVllm:
    """A minimal stand-in for a vLLM server's /metrics endpoint."""

    def __init__(self) -> None:
        self.generation_tokens = 0.0
        self.prompt_tokens = 0.0
        self.request_success = 0.0
        self.include_generation = True
        self.fail = False
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _body(self) -> str:
        lines = [
            "# HELP vllm:generation_tokens_total generation tokens",
            "# TYPE vllm:generation_tokens_total counter",
        ]
        if self.include_generation:
            lines.append(
                f'{METRIC_VLLM_GENERATION_TOKENS_TOTAL}{{model_name="qwen"}} {self.generation_tokens}'
            )
        lines.append(f'{METRIC_VLLM_PROMPT_TOKENS_TOTAL}{{model_name="qwen"}} {self.prompt_tokens}')
        lines.append(
            f'{METRIC_VLLM_REQUEST_SUCCESS_TOTAL}{{finished_reason="stop"}} {self.request_success}'
        )
        return "\n".join(lines) + "\n"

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


def test_vllm_source_measures_generation_and_prompt_rates():
    server = _FakeVllm()
    server.start()
    try:
        source = VllmMetrics(server.base_url)
        source.begin()

        # Pin the window so the arithmetic is checkable rather than timing
        # dependent, then advance the counters by a known amount.
        source._baseline_ts = time.monotonic() - 2.0
        server.generation_tokens = 100.0
        server.prompt_tokens = 400.0
        server.request_success = 7.0

        reading = source.read()
        assert reading.measured
        assert reading.note is None
        tokens_per_s = reading.tokens_per_s
        prompt_per_s = reading.prompt_tokens_per_s
        assert tokens_per_s is not None and 45.0 <= tokens_per_s <= 55.0
        assert prompt_per_s is not None and 180.0 <= prompt_per_s <= 220.0
        assert reading.detail[METRIC_VLLM_REQUEST_SUCCESS_TOTAL] == 7.0
        assert "prometheus" in source.description
        assert VllmMetrics.KIND_PROMETHEUS in source.description
    finally:
        server.stop()


def test_vllm_counter_resolution_accepts_a_family_variant():
    """The exact suffixed names have varied across vLLM versions. A name
    that still ends in _total and shares the family prefix is the counter,
    and a family with no _total counter resolves to None (not a zero)."""
    variant = {"vllm:generation_tokens_served_total": 5.0, "vllm:prompt_tokens_total": 9.0}
    assert (
        _resolve_counter_name(variant, METRIC_VLLM_GENERATION_TOKENS_TOTAL)
        == "vllm:generation_tokens_served_total"
    )
    canonical = {METRIC_VLLM_GENERATION_TOKENS_TOTAL: 5.0, "vllm:generation_tokens_total_created": 1.0}
    assert _resolve_counter_name(canonical, METRIC_VLLM_GENERATION_TOKENS_TOTAL) == (
        METRIC_VLLM_GENERATION_TOKENS_TOTAL
    )
    assert _resolve_counter_name({"vllm:generation_tokens": 5.0}, METRIC_VLLM_GENERATION_TOKENS_TOTAL) is None
    assert build_throughput_source("vllm").description.startswith("vLLM at")


def test_vllm_source_names_the_missing_generation_counter_instead_of_zero():
    server = _FakeVllm()
    server.include_generation = False
    server.start()
    try:
        source = VllmMetrics(server.base_url)
        source.begin()
        source._baseline_ts = time.monotonic() - 2.0
        server.prompt_tokens = 400.0

        reading = source.read()
        assert reading.tokens_per_s is None
        assert reading.tokens_per_s != 0.0
        assert not reading.measured
        assert reading.note is not None
        assert METRIC_VLLM_GENERATION_TOKENS_TOTAL in reading.note
        # The prompt counter was still there, so that rate is real.
        prompt_per_s = reading.prompt_tokens_per_s
        assert prompt_per_s is not None and 180.0 <= prompt_per_s <= 220.0
    finally:
        server.stop()


def test_vllm_source_treats_a_counter_reset_as_not_measured():
    """A vLLM restart resets the counters; a negative delta is not a rate."""
    server = _FakeVllm()
    server.start()
    try:
        source = VllmMetrics(server.base_url)
        server.generation_tokens = 500.0
        source.begin()
        source._baseline_ts = time.monotonic() - 2.0
        server.generation_tokens = 10.0  # server restarted
        reading = source.read()
        assert reading.tokens_per_s is None
        assert reading.note is not None and "backwards" in reading.note
    finally:
        server.stop()


def test_vllm_source_reports_no_baseline_when_the_server_was_down_at_start():
    source = VllmMetrics("http://127.0.0.1:1")  # nothing listening
    source.begin()
    reading = source.read()
    assert reading.tokens_per_s is None
    assert reading.note is not None and "no baseline" in reading.note


def test_vllm_source_reports_unreachable_at_step_end():
    server = _FakeVllm()
    server.start()
    try:
        source = VllmMetrics(server.base_url)
        source.begin()
        server.fail = True
        reading = source.read()
        assert reading.tokens_per_s is None
        assert reading.note is not None and "unreachable" in reading.note
    finally:
        server.stop()


# -- the command source -----------------------------------------------------


def test_command_source_uses_the_last_match_when_a_workload_appends(tmp_path):
    log_path = tmp_path / "tps.log"
    log_path.write_text("tps=10.0\nother line\ntps=20.5\ntps=30.25\n")
    source = CommandThroughput(r"tps=([0-9.]+)", log_path)
    source.begin()
    reading = source.read()
    assert reading.tokens_per_s == 30.25
    assert reading.measured
    assert reading.note is None
    assert str(log_path) in source.description


def test_command_source_tails_a_long_log_and_still_sees_the_last_line(tmp_path):
    log_path = tmp_path / "big.log"
    log_path.write_text(("filler line\n" * 5000) + "tps=42.5\n")
    source = CommandThroughput(r"tps=([0-9.]+)", log_path, max_tail_bytes=1024)
    reading = source.read()
    assert reading.tokens_per_s == 42.5


def test_command_source_rejects_a_pattern_without_a_capture_group(tmp_path):
    with pytest.raises(ValueError):
        CommandThroughput(r"tps=[0-9.]+", tmp_path / "tps.log")


def test_command_source_rejects_a_pattern_that_will_not_compile(tmp_path):
    with pytest.raises(ValueError):
        CommandThroughput(r"tps=(unclosed", tmp_path / "tps.log")


def test_command_source_missing_file_is_not_measured_with_a_note(tmp_path):
    source = CommandThroughput(r"tps=([0-9.]+)", tmp_path / "not-there.log")
    reading = source.read()
    assert reading.tokens_per_s is None
    assert not reading.measured
    assert reading.note is not None and "does not exist" in reading.note


def test_command_source_empty_file_is_not_measured_with_a_note(tmp_path):
    log_path = tmp_path / "empty.log"
    log_path.write_text("")
    source = CommandThroughput(r"tps=([0-9.]+)", log_path)
    reading = source.read()
    assert reading.tokens_per_s is None
    assert not reading.measured
    assert reading.note is not None and "empty" in reading.note


def test_command_source_no_matching_line_is_not_measured_with_a_note(tmp_path):
    log_path = tmp_path / "no-match.log"
    log_path.write_text("this line has no number for the pattern\n")
    source = CommandThroughput(r"tps=([0-9.]+)", log_path)
    reading = source.read()
    assert reading.tokens_per_s is None
    assert reading.note is not None and "matched" in reading.note


def test_command_source_non_numeric_capture_is_not_measured_with_a_note(tmp_path):
    log_path = tmp_path / "bad.log"
    log_path.write_text("tps=fast\n")
    source = CommandThroughput(r"tps=(\S+)", log_path)
    reading = source.read()
    assert reading.tokens_per_s is None
    assert reading.tokens_per_s != 0.0
    assert not reading.measured
    assert reading.note is not None and "not a number" in reading.note


def test_command_source_reports_an_unreadable_file_without_raising(tmp_path):
    """A writer holding the file, or a path that is not a readable file, is
    a not-measured reading, not a crash."""
    source = CommandThroughput(r"tps=([0-9.]+)", tmp_path)  # a directory
    reading = source.read()
    assert reading.tokens_per_s is None
    assert reading.note is not None


def test_command_source_reports_a_genuinely_zero_value_as_measured(tmp_path):
    """Zero is a real measurement, not the same as not measured."""
    log_path = tmp_path / "idle.log"
    log_path.write_text("tps=0.0\n")
    source = CommandThroughput(r"tps=([0-9.]+)", log_path)
    reading = source.read()
    assert reading.tokens_per_s == 0.0
    assert reading.measured


# -- the new spec strings ---------------------------------------------------


def test_build_throughput_source_default_vllm_uses_the_default_url():
    source = build_throughput_source("vllm")
    assert isinstance(source, VllmMetrics)
    assert source.base_url == DEFAULT_VLLM_BASE_URL


def test_build_throughput_source_accepts_a_vllm_url_and_shorthand():
    explicit = build_throughput_source("vllm:http://127.0.0.1:9999")
    assert isinstance(explicit, VllmMetrics)
    assert explicit.base_url == "http://127.0.0.1:9999"

    shorthand = build_throughput_source("vllm:127.0.0.1:9999")
    assert isinstance(shorthand, VllmMetrics)
    assert shorthand.base_url == "http://127.0.0.1:9999"


def test_build_throughput_source_accepts_a_cmd_spec(tmp_path):
    log_path = tmp_path / "tps.log"
    source = build_throughput_source(rf"cmd:tps=([0-9.]+)@{log_path}")
    assert isinstance(source, CommandThroughput)
    assert source.pattern == r"tps=([0-9.]+)"
    assert source.path == str(log_path)


def test_build_throughput_source_cmd_splits_on_the_last_at_sign(tmp_path):
    """A regex may itself contain @, so only the final @ separates the
    pattern from the path."""
    log_path = tmp_path / "tps.log"
    log_path.write_text("rate@42.0\n")
    source = build_throughput_source(rf"cmd:rate@([0-9.]+)@{log_path}")
    assert isinstance(source, CommandThroughput)
    assert source.pattern == r"rate@([0-9.]+)"
    assert source.path == str(log_path)
    assert source.read().tokens_per_s == 42.0


def test_build_throughput_source_unrecognised_cmd_specs_fall_back():
    """No @, or an empty path after it, is not a spec we can honour: fall
    back rather than guess."""
    assert isinstance(build_throughput_source("cmd:tps=([0-9.]+)"), NullThroughput)
    assert isinstance(build_throughput_source("cmd:tps=([0-9.]+)@"), NullThroughput)
    assert isinstance(build_throughput_source("cmd:@/tmp/x.log"), NullThroughput)
    # A bad regex in a spec falls back too: a sweep must not raise.
    assert isinstance(build_throughput_source("cmd:tps=(unclosed@/tmp/x.log"), NullThroughput)


def test_build_throughput_source_existing_specs_are_unchanged():
    """Regression: every pre-existing accepted form must still build the
    same class, with the same URLs, after the new forms were added."""
    assert isinstance(build_throughput_source(None), NullThroughput)
    assert isinstance(build_throughput_source(""), NullThroughput)
    assert isinstance(build_throughput_source("none"), NullThroughput)

    default_llama = build_throughput_source("llamacpp")
    assert isinstance(default_llama, LlamaCppMetrics)
    assert default_llama.base_url == "http://127.0.0.1:1248"

    explicit_llama = build_throughput_source("llamacpp:http://127.0.0.1:9999")
    assert isinstance(explicit_llama, LlamaCppMetrics)
    assert explicit_llama.base_url == "http://127.0.0.1:9999"

    shorthand_llama = build_throughput_source("llamacpp:127.0.0.1:9999")
    assert isinstance(shorthand_llama, LlamaCppMetrics)
    assert shorthand_llama.base_url == "http://127.0.0.1:9999"

    bare_url = build_throughput_source("http://127.0.0.1:8080")
    assert isinstance(bare_url, LlamaCppMetrics)
    assert bare_url.base_url == "http://127.0.0.1:8080"

    # An unknown spec still falls back rather than guessing, including the
    # "vllm-ish" string the old suite used, which must not now look like
    # a real vllm spec.
    assert isinstance(build_throughput_source("vllm-or-something"), NullThroughput)
    assert isinstance(build_throughput_source("cmdnotaspec"), NullThroughput)

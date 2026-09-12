"""Exercises the live-discovery half of the Models page.

`tests/test_models.py` covers the probe against a real local fake HTTP server.
This module covers the part that has to be independent of the machine it runs
on: the procfs listener scan, the identity classification, the bounds that keep
a scan from running away, and the page that populates itself from the result.

Every test here injects both halves of the outside world: a synthetic
``/proc/net/tcp`` tree and a fake JSON transport. Nothing reads the real
``/proc``, nothing opens a socket, and no test can pass merely because this
machine happens to have a model server up.

The one rule the whole module enforces, besides the scan never raising, is that
the scan reads procfs TCP tables and nothing else. It must never open a path
under ``/sys``: a hwmon, pp_od_clk_voltage, gpu_busy_percent or mem_info_* read
takes a runtime-PM reference and would keep the GPU awake, which is the exact
thing RadeonTune exists to avoid.
"""

from __future__ import annotations

import builtins
import json
import os
import urllib.error

import pytest

from client.discovery import (
    ListeningEndpoint,
    is_loopback_address,
    loopback_candidate_urls,
    parse_listening_endpoints,
    scan_listening_sockets,
)
from client.models import (
    DEFAULT_SERVER_URLS,
    KIND_LLAMA_CPP,
    KIND_NOT_MODEL,
    KIND_OPENAI,
    KIND_UNREACHABLE,
    SEED_SERVER_URLS,
    SOURCE_CONFIGURED,
    SOURCE_LISTENING,
    ModelServerScanner,
)

# -- synthetic procfs ---------------------------------------------------------

_HEADER = (
    "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt"
    "   uid  timeout inode"
)
_HEADER6 = (
    "  sl  local_address                         remote_address"
    "                        st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode"
)

#: 127.0.0.1 and 0.0.0.0 in the byte order procfs prints a v4 sockaddr in.
_ADDR_ANY_V4 = "00000000"
_ADDR_LOOPBACK_V4 = "0100007F"
#: ::1 as the four 32-bit words procfs prints for a v6 sockaddr.
_ADDR_LOOPBACK_V6 = "00000000000000000000000001000000"
#: fe80::1, a link-local address that is not loopback.
_ADDR_LINK_LOCAL_V6 = "0080FE00000000000000000001000000"


def _row(address_hex: str, port: int, *, state: str = "0A", extra: str = "") -> str:
    line = (
        f"   0: {address_hex}:{port:04X} 00000000:0000 {state} 00000000:00000000"
        " 00:00000000 00000000  1000        0 24176 1 000000004be7c2ae 100 0 0 10 0"
    )
    return f"{line} {extra}" if extra else line


def _write_tables(proc_root, *, tcp=(), tcp6=()):
    """Write a synthetic proc tree with the two socket tables."""
    net = proc_root / "net"
    net.mkdir(parents=True, exist_ok=True)
    (net / "tcp").write_text("\n".join([_HEADER, *tcp, ""]), encoding="utf-8")
    (net / "tcp6").write_text("\n".join([_HEADER6, *tcp6, ""]), encoding="utf-8")


# -- fake JSON transport ------------------------------------------------------


class FakeTransport:
    """``url -> parsed JSON``, raising URLError for anything not configured."""

    def __init__(self, routes: dict | None = None):
        self.routes = dict(routes or {})
        self.requested: list[str] = []

    def __call__(self, url: str) -> object:
        self.requested.append(url)
        result = self.routes.get(url, urllib.error.URLError("connection refused"))
        if isinstance(result, BaseException):
            raise result
        return result


def _http_error(url: str, code: int = 404) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, "not found", {}, None)


def _props(role: str | None = "router", build: str | None = "b1", n_ctx: int | None = 8192) -> dict:
    settings: dict[str, object] = {"temperature": 0.8}
    if n_ctx is not None:
        settings["n_ctx"] = n_ctx
    payload: dict[str, object] = {"default_generation_settings": settings}
    if role is not None:
        payload["role"] = role
    if build is not None:
        payload["build_info"] = build
    return payload


def _models(ids: list[str], n_ctx: int | None = None) -> dict:
    entries: list[dict] = []
    for model_id in ids:
        entry: dict[str, object] = {"id": model_id, "object": "model"}
        if n_ctx is not None:
            entry["meta"] = {"n_ctx": n_ctx}
        entries.append(entry)
    return {"object": "list", "data": entries}


def _slots(busy_flags: list[bool]) -> list:
    return [{"id": index, "is_processing": busy} for index, busy in enumerate(busy_flags)]


def _llama_routes(base_url: str, ids: list[str], busy_flags: list[bool], **props: object) -> dict:
    return {
        f"{base_url}/props": _props(**props),
        f"{base_url}/v1/models": _models(ids),
        f"{base_url}/slots": _slots(busy_flags),
    }


class _CountingClock:
    """A clock that jumps a fixed step per read, to drive the budget."""

    def __init__(self, step: float):
        self.step = step
        self.now = 0.0

    def __call__(self) -> float:
        self.now += self.step
        return self.now


# -- parsing the kernel tables ------------------------------------------------


def test_loopback_addresses_are_recognised_and_others_are_not():
    assert is_loopback_address("127.0.0.1") is True
    assert is_loopback_address("127.0.0.53") is True
    assert is_loopback_address("::1") is True
    assert is_loopback_address("::ffff:127.0.0.1") is True
    assert is_loopback_address("0.0.0.0") is False
    assert is_loopback_address("192.168.1.5") is False
    assert is_loopback_address("fe80::1") is False
    assert is_loopback_address("not-an-address") is False


def test_parse_keeps_loopback_listeners_and_drops_everything_else():
    text = "\n".join(
        [
            _HEADER,
            _row(_ADDR_LOOPBACK_V4, 8080),
            _row(_ADDR_ANY_V4, 47990),
            _row("C0A80105", 9999),  # 192.168.1.5, not loopback
            _row(_ADDR_LOOPBACK_V4, 631, state="01"),  # ESTABLISHED, not a listener
            _row("0100007F", 70000),  # port out of range
            "   1: garbage",
            "",
        ]
    )
    endpoints = parse_listening_endpoints(text)
    assert [(entry.address, entry.port) for entry in endpoints] == [("127.0.0.1", 8080)]
    assert endpoints[0].family == "tcp"
    assert endpoints[0].base_url == "http://127.0.0.1:8080"


def test_parse_can_keep_a_wildcard_listener_when_asked_but_does_not_by_default():
    text = "\n".join([_HEADER, _row(_ADDR_ANY_V4, 47990)])
    assert parse_listening_endpoints(text) == ()
    kept = parse_listening_endpoints(text, loopback_only=False)
    assert [(entry.address, entry.port) for entry in kept] == [("0.0.0.0", 47990)]


def test_parse_decodes_a_v6_loopback_listener_and_brackets_its_url():
    text = "\n".join([_HEADER6, _row(_ADDR_LOOPBACK_V6, 8000), _row(_ADDR_LINK_LOCAL_V6, 9000)])
    endpoints = parse_listening_endpoints(text, family="tcp6")
    assert [(entry.address, entry.port) for entry in endpoints] == [("::1", 8000)]
    assert endpoints[0].base_url == "http://[::1]:8000"


def test_a_truncated_table_yields_fewer_endpoints_and_never_raises():
    assert parse_listening_endpoints("") == ()
    assert parse_listening_endpoints("sl local_address") == ()
    assert parse_listening_endpoints("   0: 0100007F:zzzz 00000000:0000 0A x y z") == ()
    assert parse_listening_endpoints("   0: 0100007F:1F90") == ()


def test_scan_listening_sockets_reads_both_tables_from_a_synthetic_root(tmp_path):
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 8080)], tcp6=[_row(_ADDR_LOOPBACK_V6, 631)])
    result = scan_listening_sockets(str(tmp_path))
    assert result.unreadable == ()
    assert [(entry.address, entry.port) for entry in result.endpoints] == [
        ("::1", 631),
        ("127.0.0.1", 8080),
    ]


def test_scan_listening_sockets_names_an_unreadable_table_instead_of_raising(tmp_path):
    result = scan_listening_sockets(str(tmp_path))
    assert result.endpoints == ()
    assert len(result.unreadable) == 2
    assert any(path.endswith("net/tcp") for path in result.unreadable)


def test_loopback_candidate_urls_dedupe_and_cap():
    endpoints = [
        ListeningEndpoint(family="tcp", address="127.0.0.1", port=8080),
        ListeningEndpoint(family="tcp", address="127.0.0.1", port=8080),
        ListeningEndpoint(family="tcp6", address="::1", port=8000),
        ListeningEndpoint(family="tcp", address="127.0.0.1", port=631),
    ]
    assert loopback_candidate_urls(endpoints) == (
        "http://127.0.0.1:631",
        "http://[::1]:8000",
        "http://127.0.0.1:8080",
    )
    assert loopback_candidate_urls(endpoints, limit=1) == ("http://127.0.0.1:631",)


# -- the scan -----------------------------------------------------------------


def _discovery_scanner(tmp_path, transport: FakeTransport, *, seeds=(), **kwargs) -> ModelServerScanner:
    return ModelServerScanner(
        seeds=seeds,
        timeout_s=0.1,
        seed_timeout_s=0.1,
        proc_root=str(tmp_path),
        transport=transport,
        **kwargs,
    )


def test_scan_finds_the_listening_model_server_and_counts_the_other_listeners(tmp_path):
    _write_tables(
        tmp_path,
        tcp=[
            _row(_ADDR_LOOPBACK_V4, 8080),
            _row(_ADDR_LOOPBACK_V4, 631),
            _row(_ADDR_ANY_V4, 47990),
        ],
    )
    transport = FakeTransport(
        {
            **_llama_routes("http://127.0.0.1:8080", ["qwen3"], [True, False], role="router", n_ctx=262144),
            "http://127.0.0.1:631/props": _http_error("http://127.0.0.1:631/props"),
            "http://127.0.0.1:631/v1/models": _http_error("http://127.0.0.1:631/v1/models"),
        }
    )
    result = _discovery_scanner(tmp_path, transport).scan()

    assert result.listening_endpoints == 2
    assert result.candidate_count == 2
    assert [server.base_url for server in result.servers] == ["http://127.0.0.1:8080"]
    assert result.not_model_urls == ("http://127.0.0.1:631",)
    assert result.not_model_labels == ("127.0.0.1:631",)
    assert result.status_text == (
        "scanned 2 listening local endpoint(s); found 1 model server(s); 1 reachable;"
        " 1 listening endpoint(s) did not identify as model servers."
    )

    server = result.servers[0]
    assert server.source == SOURCE_LISTENING
    assert server.kind == KIND_LLAMA_CPP
    assert server.reachable is True
    assert server.is_model_server is True
    assert server.role == "router"
    assert server.model_ids == ("qwen3",)
    assert server.n_ctx == 262144
    assert (server.slots_total, server.slots_busy) == (2, 1)
    assert server.note is None

    # The wildcard listener is not a candidate at all.
    assert not any("47990" in url for url in transport.requested)


def test_scan_finds_a_model_server_the_hardcoded_defaults_never_looked_at(tmp_path):
    """The defect: a live server on a port nobody configured used to be invisible."""
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 1249)])
    transport = FakeTransport(_llama_routes("http://127.0.0.1:1249", ["heretic-vision"], [False]))
    scanner = _discovery_scanner(tmp_path, transport, seeds=DEFAULT_SERVER_URLS)
    result = scanner.scan()

    urls = [server.base_url for server in result.servers]
    assert "http://127.0.0.1:1249" in urls
    discovered = next(server for server in result.servers if server.base_url == "http://127.0.0.1:1249")
    assert discovered.model_ids == ("heretic-vision",)
    # The two configured seeds are still probed, and are still reported.
    configured = [server for server in result.servers if server.source == SOURCE_CONFIGURED]
    assert [server.base_url for server in configured] == list(DEFAULT_SERVER_URLS)
    assert all(server.kind == KIND_UNREACHABLE for server in configured)
    assert "unreachable" in configured[0].note


def test_an_openai_compatible_server_is_identified_by_its_model_list(tmp_path):
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 8000)])
    transport = FakeTransport(
        {
            "http://127.0.0.1:8000/props": _http_error("http://127.0.0.1:8000/props"),
            "http://127.0.0.1:8000/v1/models": _models(["mistral-7b"], n_ctx=4096),
            "http://127.0.0.1:8000/slots": _http_error("http://127.0.0.1:8000/slots"),
        }
    )
    server = _discovery_scanner(tmp_path, transport).scan().servers[0]
    assert server.kind == KIND_OPENAI
    assert server.source == SOURCE_LISTENING
    assert server.reachable is True
    assert server.is_model_server is True
    assert server.model_ids == ("mistral-7b",)
    assert server.n_ctx == 4096
    assert server.slots_total is None and server.slots_busy is None
    assert "/props" in server.note
    assert "slot state unavailable" in server.note


def test_a_listener_that_is_not_a_model_server_is_never_dressed_up_as_one(tmp_path):
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 7970)])
    html = ValueError("response was not valid JSON")
    transport = FakeTransport(
        {
            "http://127.0.0.1:7970/props": html,
            "http://127.0.0.1:7970/v1/models": html,
        }
    )
    result = _discovery_scanner(tmp_path, transport).scan()
    assert result.servers == ()
    assert result.model_servers == ()
    assert result.reachable_count == 0
    assert result.not_model_urls == ("http://127.0.0.1:7970",)


def test_a_hung_listener_is_unreachable_and_says_nothing_answered(tmp_path):
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 55432)])
    transport = FakeTransport({})  # every request refuses
    result = _discovery_scanner(tmp_path, transport, seeds=("http://127.0.0.1:55432",)).scan()
    server = result.servers[0]
    assert server.source == SOURCE_CONFIGURED
    assert server.kind == KIND_UNREACHABLE
    assert server.reachable is False
    assert "nothing answered" in server.note


def test_a_configured_endpoint_that_is_not_a_model_server_is_still_shown(tmp_path):
    """A user who configured an endpoint gets told it is not a model server,
    while a discovered stranger is only counted."""
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 631), _row(_ADDR_LOOPBACK_V4, 7970)])
    transport = FakeTransport(
        {
            "http://127.0.0.1:631/props": _http_error("http://127.0.0.1:631/props"),
            "http://127.0.0.1:631/v1/models": _http_error("http://127.0.0.1:631/v1/models"),
            "http://127.0.0.1:7970/props": _http_error("http://127.0.0.1:7970/props"),
            "http://127.0.0.1:7970/v1/models": _http_error("http://127.0.0.1:7970/v1/models"),
        }
    )
    result = _discovery_scanner(tmp_path, transport, seeds=("http://127.0.0.1:631",)).scan()
    assert [server.base_url for server in result.servers] == ["http://127.0.0.1:631"]
    assert result.servers[0].kind == KIND_NOT_MODEL
    assert result.servers[0].reachable is False
    assert result.not_model_urls == ("http://127.0.0.1:7970",)
    assert "not a model server" in result.servers[0].note


def test_a_router_with_no_model_loaded_is_reachable_with_empty_ids(tmp_path):
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 1248)])
    transport = FakeTransport(
        {
            "http://127.0.0.1:1248/props": _props(role="router"),
            "http://127.0.0.1:1248/v1/models": _http_error("http://127.0.0.1:1248/v1/models", 400),
            "http://127.0.0.1:1248/slots": _http_error("http://127.0.0.1:1248/slots", 400),
        }
    )
    server = _discovery_scanner(tmp_path, transport).scan().servers[0]
    assert server.reachable is True
    assert server.model_ids == ()
    assert server.slots_total is None
    assert "no model list" in server.note
    assert "slot state unavailable" in server.note


def test_a_broken_transport_is_reported_and_never_raised(tmp_path):
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 8080)])

    class Exploding:
        def __call__(self, url: str) -> object:
            raise RuntimeError("the transport itself is broken")

    scanner = _discovery_scanner(tmp_path, Exploding(), seeds=("http://127.0.0.1:8080",))
    result = scanner.scan()
    assert [server.base_url for server in result.servers] == ["http://127.0.0.1:8080"]
    assert result.servers[0].kind == KIND_UNREACHABLE
    assert "identity probe failed" in result.servers[0].note


def test_the_scan_budget_stops_a_scan_with_a_reason(tmp_path):
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 8080), _row(_ADDR_LOOPBACK_V4, 8000)])
    transport = FakeTransport(_llama_routes("http://127.0.0.1:8080", ["qwen3"], [False]))
    scanner = _discovery_scanner(
        tmp_path, transport, seeds=("http://127.0.0.1:1246",), budget_s=1.0, clock=_CountingClock(10.0)
    )
    result = scanner.scan()
    assert result.servers == ()
    assert result.note is not None
    assert "scan budget" in result.note
    assert "not probed" in result.note
    assert result.candidate_count == 3


def test_more_listeners_than_the_cap_are_reported_as_truncated(tmp_path):
    rows = [_row(_ADDR_LOOPBACK_V4, 8000 + index) for index in range(4)]
    _write_tables(tmp_path, tcp=rows)
    transport = FakeTransport(_llama_routes("http://127.0.0.1:8000", ["qwen3"], [False]))
    result = _discovery_scanner(tmp_path, transport, max_discovered=2).scan()
    assert result.listening_endpoints == 4
    assert result.candidate_count == 2
    assert result.note is not None and "only the first 2 of 4" in result.note


def test_a_discovery_scan_only_ever_opens_the_procfs_tables(tmp_path, monkeypatch):
    """No /sys, no hwmon, no pp_od_*, no gpu_busy_percent, no mem_info_*.

    Those reads take a runtime-PM reference. A scan is a procfs read plus local
    HTTP, and this test fails if that ever stops being true.
    """
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 8080)])
    transport = FakeTransport(_llama_routes("http://127.0.0.1:8080", ["qwen3"], [False]))
    opened: list[tuple[str, str]] = []
    real_open = builtins.open

    def recording_open(file, *args, **kwargs):
        try:
            path = os.fspath(file)
        except TypeError:
            path = repr(file)
        mode = kwargs.get("mode", args[0] if args else "r")
        opened.append((path, mode))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", recording_open)
    scanner = _discovery_scanner(tmp_path, transport, seeds=DEFAULT_SERVER_URLS)
    result = scanner.scan()
    monkeypatch.undo()

    assert result.model_servers, "the scan should have found the synthetic model server"
    forbidden = ("/sys", "hwmon", "pp_od", "gpu_busy_percent", "mem_info")
    assert [path for path, _ in opened if any(token in path for token in forbidden)] == []
    assert opened, "the scan must have read the synthetic TCP tables"
    assert all(path.startswith(str(tmp_path)) for path, _ in opened)
    assert all("w" not in mode and "a" not in mode and "+" not in mode for _, mode in opened)


def test_the_configured_urls_are_seeds_not_the_answer():
    assert DEFAULT_SERVER_URLS == SEED_SERVER_URLS
    assert DEFAULT_SERVER_URLS is SEED_SERVER_URLS
    assert SEED_SERVER_URLS == ("http://127.0.0.1:1246", "http://127.0.0.1:1248")
    # The scanner discovers by default and treats the same URLs as extra seeds.
    scanner = ModelServerScanner()
    assert scanner.discover is True
    assert scanner.seed_urls == SEED_SERVER_URLS


def test_a_seed_on_another_host_gets_the_longer_timeout(tmp_path):
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 8080)])
    scanner = ModelServerScanner(
        seeds=("http://192.0.2.10:8080",),
        timeout_s=0.1,
        seed_timeout_s=2.5,
        proc_root=str(tmp_path),
        transport=FakeTransport({}),
    )
    assert scanner._probe_for(SOURCE_CONFIGURED).timeout_s == 2.5
    assert scanner._probe_for(SOURCE_LISTENING).timeout_s == 0.1


# -- the page -----------------------------------------------------------------

pytest.importorskip("pytestqt")

from client.ui.widgets.models_page import ModelsPage  # noqa: E402


def _page(tmp_path, transport: FakeTransport, **kwargs) -> ModelsPage:
    return ModelsPage(
        base_urls=(),
        discover=True,
        proc_root=str(tmp_path),
        scan_timeout_s=0.1,
        timeout_s=0.1,
        transport=transport,
        **kwargs,
    )


def test_building_the_page_neither_scans_nor_touches_procfs(tmp_path, qtbot, monkeypatch):
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 8080)])
    transport = FakeTransport(_llama_routes("http://127.0.0.1:8080", ["qwen3"], [False]))
    opened: list[str] = []
    real_open = builtins.open

    def recording_open(file, *args, **kwargs):
        try:
            opened.append(os.fspath(file))
        except TypeError:
            pass
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", recording_open)
    page = _page(tmp_path, transport)
    qtbot.addWidget(page)
    monkeypatch.undo()

    assert page.table.rowCount() == 0
    assert page.last_result is None
    assert transport.requested == []
    assert [path for path in opened if path.startswith(("/proc", "/sys"))] == []
    assert "Not scanned yet" in page.status_label.text()
    assert page.discovery_enabled is True


def test_the_page_populates_from_the_discovered_server_not_the_seeds(tmp_path, qtbot):
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 8080), _row(_ADDR_LOOPBACK_V4, 631)])
    transport = FakeTransport(
        {
            **_llama_routes("http://127.0.0.1:8080", ["qwen3-coder"], [True, False], role="router", n_ctx=262144),
            "http://127.0.0.1:631/props": _http_error("http://127.0.0.1:631/props"),
            "http://127.0.0.1:631/v1/models": _http_error("http://127.0.0.1:631/v1/models"),
        }
    )
    page = _page(tmp_path, transport)
    qtbot.addWidget(page)
    page.refresh()

    assert page.table.rowCount() == 1
    assert page.table.item(0, 0).text() == "http://127.0.0.1:8080"
    assert page.table.item(0, 1).text() == "yes"
    assert page.table.item(0, 2).text() == "router"
    assert page.table.item(0, 3).text() == "qwen3-coder"
    assert page.table.item(0, 4).text() == "262144"
    assert page.table.item(0, 5).text() == "1/2"

    status = page.status_label.text()
    assert "scanned 2 listening local endpoint(s)" in status
    assert "found 1 model server(s)" in status
    assert "1 reachable" in status
    assert "1 listening endpoint(s) did not identify as model servers" in status
    assert "127.0.0.1:631" in page.detail_label.text()


def test_the_page_omits_a_listener_that_is_not_a_model_server(tmp_path, qtbot):
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 7970)])
    transport = FakeTransport(
        {
            "http://127.0.0.1:7970/props": _http_error("http://127.0.0.1:7970/props"),
            "http://127.0.0.1:7970/v1/models": _http_error("http://127.0.0.1:7970/v1/models"),
        }
    )
    page = _page(tmp_path, transport)
    qtbot.addWidget(page)
    page.refresh()
    assert page.table.rowCount() == 0
    assert "found 0 model server(s)" in page.status_label.text()
    assert "127.0.0.1:7970" in page.detail_label.text()


def test_the_page_reports_a_scan_failure_instead_of_raising(qtbot):
    class BrokenScanner:
        def scan(self):
            raise RuntimeError("procfs went away")

    page = ModelsPage(base_urls=(), discover=True, scanner=BrokenScanner())
    qtbot.addWidget(page)
    page.refresh()
    assert page.table.rowCount() == 0
    assert "scan failed" in page.status_label.text()
    assert "procfs went away" in page.status_label.text()


def test_the_refresh_button_runs_the_scan_off_the_gui_thread(tmp_path, qtbot):
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 1249)])
    transport = FakeTransport(_llama_routes("http://127.0.0.1:1249", ["heretic-vision"], [False]))
    page = _page(tmp_path, transport)
    qtbot.addWidget(page)
    assert page.table.rowCount() == 0

    page.refresh_button.click()
    qtbot.waitUntil(lambda: page.table.rowCount() > 0, timeout=5000)

    assert page.table.item(0, 0).text() == "http://127.0.0.1:1249"
    assert page.table.item(0, 3).text() == "heretic-vision"
    assert page.refresh_button.isEnabled() is True


def test_a_page_on_a_fixed_candidate_list_stays_synchronous(tmp_path, qtbot):
    """A caller that named its endpoints gets the table filled on the click."""
    transport = FakeTransport(_llama_routes("http://127.0.0.1:8080", ["qwen3"], [False]))
    page = ModelsPage(base_urls=("http://127.0.0.1:8080",), transport=transport)
    qtbot.addWidget(page)
    assert page.discovery_enabled is False

    page.refresh_button.click()
    assert page.table.rowCount() == 1
    assert page.table.item(0, 0).text() == "http://127.0.0.1:8080"
    assert page.table.item(0, 3).text() == "qwen3"
    assert page.status_label.text().startswith("probed 1 configured endpoint(s)")
    assert "scanned" not in page.status_label.text()


def test_a_page_with_no_configured_seeds_still_scans(tmp_path, qtbot):
    """An empty candidate list means no seeds, not a page that does nothing."""
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 8080)])
    transport = FakeTransport(_llama_routes("http://127.0.0.1:8080", ["qwen3"], [False]))
    page = ModelsPage(base_urls=(), proc_root=str(tmp_path), scan_timeout_s=0.1, transport=transport)
    qtbot.addWidget(page)
    assert page.discovery_enabled is True
    page.refresh()
    assert page.table.rowCount() == 1
    assert page.table.item(0, 0).text() == "http://127.0.0.1:8080"


def test_an_unreachable_seed_still_gets_a_row_with_unknown_fields(qtbot):
    transport = FakeTransport({})
    page = ModelsPage(base_urls=("http://127.0.0.1:1",), transport=transport)
    qtbot.addWidget(page)
    page.refresh()
    assert page.table.rowCount() == 1
    assert page.table.item(0, 1).text() == "no"
    assert page.table.item(0, 2).text() == "-"
    assert page.table.item(0, 3).text() == "-"
    assert page.table.item(0, 4).text() == "-"
    assert page.table.item(0, 5).text() == "unknown"


def test_the_openai_page_row_has_no_invented_context(tmp_path, qtbot):
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 8000)])
    transport = FakeTransport(
        {
            "http://127.0.0.1:8000/props": _http_error("http://127.0.0.1:8000/props"),
            "http://127.0.0.1:8000/v1/models": _models(["mistral-7b"]),
            "http://127.0.0.1:8000/slots": _http_error("http://127.0.0.1:8000/slots"),
        }
    )
    page = _page(tmp_path, transport)
    qtbot.addWidget(page)
    page.refresh()
    assert page.table.rowCount() == 1
    assert page.table.item(0, 1).text() == "yes"
    assert page.table.item(0, 2).text() == "openai-compatible"
    assert page.table.item(0, 3).text() == "mistral-7b"
    assert page.table.item(0, 4).text() == "-"
    assert page.table.item(0, 5).text() == "unknown"


def test_the_page_reports_a_status_note_when_the_budget_runs_out(tmp_path, qtbot):
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 8080)])
    transport = FakeTransport(_llama_routes("http://127.0.0.1:8080", ["qwen3"], [False]))
    scanner = _discovery_scanner(
        tmp_path, transport, seeds=(), budget_s=1.0, clock=_CountingClock(10.0)
    )
    page = ModelsPage(base_urls=(), discover=True, scanner=scanner)
    qtbot.addWidget(page)
    page.refresh()
    assert "scan budget" in page.status_label.text()
    assert page.table.rowCount() == 0


def test_the_discovered_json_payload_is_what_the_probe_asked_for(tmp_path, qtbot):
    _write_tables(tmp_path, tcp=[_row(_ADDR_LOOPBACK_V4, 8080)])
    transport = FakeTransport(_llama_routes("http://127.0.0.1:8080", ["qwen3"], [False]))
    page = _page(tmp_path, transport)
    qtbot.addWidget(page)
    page.refresh()
    assert "http://127.0.0.1:8080/props" in transport.requested
    assert json.loads(json.dumps(page.last_result.model_servers[0].to_dict()))["base_url"] == (
        "http://127.0.0.1:8080"
    )

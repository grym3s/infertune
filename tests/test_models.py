"""Exercises `client.models`: the llama.cpp server probe and the backing-file
check, plus the ModelsPage that renders the results.

The point of these tests is the no-fabrication rule, the same one
`tests/test_workload.py` enforces for throughput. A server that cannot be
read must report ``reachable=False`` or a ``None`` field with a reason,
never a zero and never a made-up value, so these tests assert on the
difference between "zero slots busy" and "no slot state at all" as much as
on the field values.

Every fake server here is bound to 127.0.0.1 port 0 on a daemon thread; no
test in this module talks to a real llama.cpp server.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from client.models import (
    DEFAULT_SERVER_URLS,
    DiscoveredServer,
    LlamaServerProbe,
    ScanResult,
    ServerInfo,
    check_file_present,
)
from client.discovery import ListeningEndpoint
from client.workload_identity import build_workload_identity
from shared.protocol import DaemonStatus, WatchdogState


def test_real_server_and_daemon_status_keep_single_gpu_as_inferred(tmp_path):
    server = DiscoveredServer("http://localhost:1248", "configured", "openai-compatible", True,
        None, None, ("model-id-not-a-path",), None, None, None, None)
    proc = tmp_path / "42" / "fd"; proc.mkdir(parents=True)
    (proc / "3").symlink_to("socket:[991]")
    (tmp_path / "42" / "cmdline").write_bytes(b"server\0")
    (tmp_path / "42" / "exe").symlink_to("/usr/bin/server")
    mountinfo = tmp_path / "mountinfo"; mountinfo.write_text("1 0 0:1 / / rw - ext4 /dev/x rw\n")
    status = DaemonStatus(0.0, 0, "test", ["GPU 0"], WatchdogState(False, None), {}).to_dict()
    identity = build_workload_identity(server, ListeningEndpoint("tcp", "127.0.0.1", 1248, 991), proc_root=str(tmp_path), mountinfo_path=str(mountinfo), daemon_status=status)
    assert identity.gpu.confidence == "inferred"
    assert "not a verified" in identity.gpu.reason

# -- fake llama.cpp HTTP endpoints ------------------------------------------
#
# The payload shapes are copied from the live servers on this machine (see
# client/models.py), not invented: /props carries role + build_info +
# default_generation_settings, /v1/models carries {"data": [{"id": ...}]},
# and /slots carries a JSON list of slot objects with is_processing.


def _props_body(role: str | None = "router", build: str | None = "b4000-abcdef", n_ctx: int | None = 262144) -> str:
    settings: dict[str, object] = {"temperature": 0.8}
    if n_ctx is not None:
        settings["n_ctx"] = n_ctx
    payload: dict[str, object] = {
        "default_generation_settings": settings,
        "total_slots": 2,
    }
    if role is not None:
        payload["role"] = role
    if build is not None:
        payload["build_info"] = build
    return json.dumps(payload)


def _models_body(model_ids: list[str]) -> str:
    return json.dumps(
        {"object": "list", "data": [{"id": model_id, "object": "model"} for model_id in model_ids]}
    )


def _slots_body(busy_flags: list[bool]) -> str:
    slots = []
    for index, is_processing in enumerate(busy_flags):
        slots.append(
            {
                "id": index,
                "id_task": 12442 if is_processing else 0,
                "is_processing": is_processing,
                "n_ctx": 262144,
                "n_prompt_tokens": 512 if is_processing else 0,
                "n_prompt_tokens_cache": 0,
                "n_prompt_tokens_processed": 0,
                "next_token": [{"has_next_token": False, "n_remain": -1, "n_decoded": 0}],
                "speculative": True,
            }
        )
    return json.dumps(slots)


def _error_body(code: int, message: str) -> str:
    return json.dumps({"error": {"code": code, "message": message, "type": "invalid_request_error"}})


class _FakeServer:
    """A minimal stand-in for a llama.cpp HTTP endpoint.

    Routes are a path -> (status, content-type, body) table so a test can
    shape any endpoint independently (healthy JSON, a 400 JSON error, HTML,
    or a wrong JSON shape) without a second server class.
    """

    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, str, str]] = {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                status, content_type, body = outer.routes.get(
                    self.path, (404, "application/json", _error_body(404, "not found"))
                )
                payload = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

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


def _healthy_routes(model_ids: list[str], busy_flags: list[bool], **props: object) -> dict:
    return {
        "/props": (200, "application/json", _props_body(**props)),  # type: ignore[arg-type]
        "/v1/models": (200, "application/json", _models_body(model_ids)),
        "/slots": (200, "application/json", _slots_body(busy_flags)),
    }


# -- probe: healthy and ordered ---------------------------------------------


def test_probe_reads_a_healthy_server():
    server = _FakeServer()
    server.routes = _healthy_routes(
        ["qwen3-coder-30b"], [True, False], role="router", build="b4000-abcdef", n_ctx=262144
    )
    server.start()
    try:
        infos = LlamaServerProbe([server.base_url]).probe()
        assert len(infos) == 1
        info = infos[0]
        assert info.base_url == server.base_url
        assert info.reachable is True
        assert info.role == "router"
        assert info.build == "b4000-abcdef"
        assert info.model_ids == ("qwen3-coder-30b",)
        assert info.n_ctx == 262144
        assert info.slots_total == 2
        assert info.slots_busy == 1
        assert info.note is None
    finally:
        server.stop()


def test_probe_returns_one_info_per_url_in_the_order_given():
    first = _FakeServer()
    first.routes = _healthy_routes(["model-a"], [False, False], role="router", build="b1")
    second = _FakeServer()
    second.routes = _healthy_routes(["model-b", "model-c"], [True, True], role="worker", build="b2")
    first.start()
    second.start()
    try:
        infos = LlamaServerProbe([first.base_url, second.base_url]).probe()
        assert [info.base_url for info in infos] == [first.base_url, second.base_url]
        assert [info.role for info in infos] == ["router", "worker"]
        assert infos[0].model_ids == ("model-a",)
        assert infos[1].model_ids == ("model-b", "model-c")
        assert infos[1].slots_busy == 2
    finally:
        first.stop()
        second.stop()


def test_router_without_a_model_is_reachable_but_slots_unknown():
    """The live router answers 400 with a JSON error for /slots and for
    /v1/models when no model is loaded. That is a normal idle router, not an
    unreachable server."""
    server = _FakeServer()
    server.routes = {
        "/props": (200, "application/json", _props_body(role="router", build="b4000-abcdef")),
        "/v1/models": (400, "application/json", _error_body(400, "model name is missing from the request")),
        "/slots": (400, "application/json", _error_body(400, "model name is missing from the request")),
    }
    server.start()
    try:
        info = LlamaServerProbe([server.base_url]).probe()[0]
        assert info.reachable is True
        assert info.role == "router"
        assert info.model_ids == ()
        assert info.slots_total is None
        assert info.slots_busy is None
        assert info.note is not None
        assert "/slots" in info.note
    finally:
        server.stop()


# -- probe: every failure mode becomes a note, never an exception -----------


def test_json_error_for_every_endpoint_is_unreachable_and_never_raises():
    server = _FakeServer()
    error = _error_body(400, "bad request")
    server.routes = {
        "/props": (400, "application/json", error),
        "/v1/models": (400, "application/json", error),
        "/slots": (400, "application/json", error),
    }
    server.start()
    try:
        info = LlamaServerProbe([server.base_url]).probe()[0]
        assert info.reachable is False
        assert info.role is None
        assert info.build is None
        assert info.model_ids == ()
        assert info.n_ctx is None
        assert info.slots_total is None
        assert info.slots_busy is None
        assert info.note is not None
        assert "/props" in info.note
    finally:
        server.stop()


def test_html_is_not_mistaken_for_json():
    """A reverse proxy or a wrong port can answer HTML on every path; that
    must read as unreachable, not as a malformed success."""
    server = _FakeServer()
    html = "<html><body>hello, this is not a llama.cpp server</body></html>"
    server.routes = {
        "/props": (200, "text/html", html),
        "/v1/models": (200, "text/html", html),
        "/slots": (200, "text/html", html),
    }
    server.start()
    try:
        info = LlamaServerProbe([server.base_url]).probe()[0]
        assert info.reachable is False
        assert info.note is not None and "/props" in info.note
    finally:
        server.stop()


def test_unreachable_port_is_reported_with_a_reason():
    infos = LlamaServerProbe(["http://127.0.0.1:1"]).probe()
    assert len(infos) == 1
    info = infos[0]
    assert info.base_url == "http://127.0.0.1:1"
    assert info.reachable is False
    assert info.role is None
    assert info.model_ids == ()
    assert info.n_ctx is None
    assert info.note is not None


def test_a_malformed_url_does_not_raise():
    infos = LlamaServerProbe(["not-a-url"]).probe()
    assert infos[0].reachable is False
    assert infos[0].note is not None


# -- probe: wrong shapes are unavailable, not zero --------------------------


def test_wrong_slots_shape_is_unavailable_not_zero_slots():
    server = _FakeServer()
    server.routes = {
        "/props": (200, "application/json", _props_body(role="router", build="b4000-abcdef")),
        "/v1/models": (200, "application/json", _models_body(["qwen3-coder-30b"])),
        "/slots": (200, "application/json", json.dumps({"slots": []})),
    }
    server.start()
    try:
        info = LlamaServerProbe([server.base_url]).probe()[0]
        assert info.reachable is True
        assert info.slots_total is None
        assert info.slots_busy is None
        assert info.note is not None and "/slots" in info.note
    finally:
        server.stop()


def test_missing_context_is_reported_as_unknown_not_invented():
    server = _FakeServer()
    server.routes = _healthy_routes(["qwen3-coder-30b"], [False], role="router", build="b1", n_ctx=None)
    server.start()
    try:
        info = LlamaServerProbe([server.base_url]).probe()[0]
        assert info.reachable is True
        assert info.n_ctx is None
        assert info.note is not None and "context" in info.note
    finally:
        server.stop()


def test_wrong_models_shape_leaves_ids_empty_with_a_note():
    server = _FakeServer()
    server.routes = {
        "/props": (200, "application/json", _props_body(role="router", build="b4000-abcdef")),
        "/v1/models": (200, "application/json", json.dumps(["not", "the", "expected", "shape"])),
        "/slots": (200, "application/json", _slots_body([False, False])),
    }
    server.start()
    try:
        info = LlamaServerProbe([server.base_url]).probe()[0]
        assert info.reachable is True
        assert info.model_ids == ()
        assert info.note is not None and "/v1/models" in info.note
    finally:
        server.stop()


# -- dataclass / defaults ----------------------------------------------------


def test_default_server_urls_are_the_two_local_servers():
    assert DEFAULT_SERVER_URLS == ("http://127.0.0.1:1246", "http://127.0.0.1:1248")
    assert LlamaServerProbe().base_urls == DEFAULT_SERVER_URLS


def test_server_info_to_dict_matches_the_dataclass_fields():
    info = ServerInfo(
        base_url="http://127.0.0.1:1248",
        reachable=True,
        role="router",
        build="b1",
        model_ids=("m",),
        n_ctx=4096,
        slots_total=2,
        slots_busy=1,
        note=None,
    )
    assert info.to_dict() == {
        "base_url": "http://127.0.0.1:1248",
        "reachable": True,
        "role": "router",
        "build": "b1",
        "model_ids": ["m"],
        "n_ctx": 4096,
        "slots_total": 2,
        "slots_busy": 1,
        "note": None,
    }


# -- backing files -----------------------------------------------------------


def test_check_file_present_true_for_an_existing_file(tmp_path):
    backing = tmp_path / "model.gguf"
    backing.write_text("weights", encoding="utf-8")
    assert check_file_present(str(backing)) is True


def test_check_file_present_true_for_an_existing_mount_directory(tmp_path):
    """A served model's path can be the mount holding it, not a file."""
    assert check_file_present(str(tmp_path)) is True


def test_check_file_present_false_for_a_missing_path(tmp_path):
    assert check_file_present(str(tmp_path / "gone.gguf")) is False


def test_check_file_present_false_for_a_blank_path():
    assert check_file_present("") is False


# -- the GUI page -----------------------------------------------------------
#
# Only the page tests need Qt, so pytest.importorskip is called here rather
# than at module import: the probe tests above stay runnable without it.

pytest.importorskip("pytestqt")

from client.ui.widgets.models_page import ModelsPage  # noqa: E402


def test_models_page_constructs_without_probing_and_renders_no_rows(qtbot):
    page = ModelsPage(base_urls=("http://127.0.0.1:1",))
    qtbot.addWidget(page)
    # Construction is side-effect free: no request, so no rows yet.
    assert page.table.rowCount() == 0
    assert page.table.columnCount() == 6


def test_models_page_renders_the_fake_server(qtbot):
    server = _FakeServer()
    server.routes = _healthy_routes(
        ["qwen3-coder-30b"], [True, False], role="router", build="b4000-abcdef", n_ctx=262144
    )
    server.start()
    try:
        page = ModelsPage(base_urls=(server.base_url,))
        qtbot.addWidget(page)
        page.refresh()

        assert page.table.rowCount() == 1
        assert page.table.item(0, 0).text() == server.base_url
        assert page.table.item(0, 1).text() == "yes"
        assert page.table.item(0, 2).text() == "router"
        assert page.table.item(0, 3).text() == "qwen3-coder-30b"
        assert page.table.item(0, 4).text() == "262144"
        assert page.table.item(0, 5).text() == "1/2"
    finally:
        server.stop()


def test_models_page_emits_only_a_currently_scanned_workload(qtbot):
    server = _FakeServer()
    server.routes = _healthy_routes(["model-a"], [False], role="router", build="b1")
    server.start()
    try:
        page = ModelsPage(base_urls=(server.base_url,))
        qtbot.addWidget(page)
        page.refresh()
        with qtbot.waitSignal(page.workload_selected, timeout=1000) as emitted:
            page.table.selectRow(0)
        selection = emitted.args[0]
        assert selection.identity.endpoint == server.base_url
        assert selection.throughput_spec == f"llamacpp:{server.base_url}"
    finally:
        server.stop()


def test_models_page_selection_keeps_scan_socket_and_cached_gpu_evidence(qtbot, tmp_path):
    """Selection carries the listener inode from this scan into procfs correlation."""
    server = _FakeServer()
    server.routes = _healthy_routes(["model-a"], [False], role="router", build="b1")
    server.start()
    try:
        inode = 24176
        net = tmp_path / "net"
        net.mkdir()
        (net / "tcp").write_text(
            "sl local_address rem_address st tx_queue rx_queue tr tm->when retrnsmt uid timeout inode\n"
            f"0: 0100007F:{server.port:04X} 00000000:0000 0A 00000000:00000000 00:00000000 00000000 1000 0 {inode} 1 000000004be7c2ae 100 0 0 10 0\n"
        )
        (net / "tcp6").write_text("sl local_address rem_address st\n")
        fd = tmp_path / "42" / "fd"
        fd.mkdir(parents=True)
        (fd / "3").symlink_to(f"socket:[{inode}]")
        (tmp_path / "42" / "cmdline").write_bytes(b"server\0")
        (tmp_path / "42" / "exe").symlink_to("/usr/bin/server")

        page = ModelsPage(base_urls=(), discover=True, proc_root=str(tmp_path))
        qtbot.addWidget(page)
        page.set_daemon_status({"runtime_evidence": {"GPU 7": {"pids": [42]}}})
        page.refresh()
        with qtbot.waitSignal(page.workload_selected, timeout=1000) as emitted:
            page.table.selectRow(0)
        identity = emitted.args[0].identity
        assert identity.process.value is not None, identity.process.reason
        assert identity.process.value.pid == 42
        assert identity.gpu.gpu == "GPU 7"
        assert identity.gpu.confidence == "verified"
    finally:
        server.stop()


def test_models_page_selection_uses_retained_scan_endpoint_without_rescanning(qtbot, tmp_path, monkeypatch):
    """A later port rebind cannot replace the inode recorded by this scan."""
    inode = 771
    endpoint = ListeningEndpoint("tcp", "127.0.0.1", 1248, inode)
    server = DiscoveredServer(
        endpoint.base_url, "listening", "openai-compatible", True,
        None, None, ("model-a",), 4096, 1, 0, None,
    )
    result = ScanResult(1, 1, (server,), (), True, None, listener_endpoints=(endpoint,))

    class Scanner:
        def scan(self):
            return result

    fd = tmp_path / "42" / "fd"
    fd.mkdir(parents=True)
    (fd / "3").symlink_to(f"socket:[{inode}]")
    (tmp_path / "42" / "cmdline").write_bytes(b"server\0")
    (tmp_path / "42" / "exe").symlink_to("/usr/bin/server")
    import client.ui.widgets.models_page as models_page

    monkeypatch.setattr(
        models_page, "scan_listening_sockets", lambda *_: pytest.fail("must not rescan procfs"),
        raising=False,
    )
    page = ModelsPage(scanner=Scanner(), proc_root=str(tmp_path))
    qtbot.addWidget(page)
    page.set_daemon_status({"runtime_evidence": {"GPU 7": {"pids": [42]}}})
    page.refresh()
    with qtbot.waitSignal(page.workload_selected, timeout=1000) as emitted:
        page.table.selectRow(0)
    identity = emitted.args[0].identity
    assert identity.process.value is not None and identity.process.value.pid == 42
    assert identity.gpu.gpu == "GPU 7"


def test_models_page_refresh_button_reprobes(qtbot):
    server = _FakeServer()
    server.routes = _healthy_routes(["model-a"], [False], role="router", build="b1")
    server.start()
    try:
        page = ModelsPage(base_urls=(server.base_url,))
        qtbot.addWidget(page)
        assert page.table.rowCount() == 0

        page.refresh_button.click()
        assert page.table.rowCount() == 1
        assert page.table.item(0, 3).text() == "model-a"
    finally:
        server.stop()


def test_models_page_renders_with_no_server_reachable(qtbot):
    page = ModelsPage(base_urls=("http://127.0.0.1:1",))
    qtbot.addWidget(page)
    page.refresh()

    assert page.table.rowCount() == 1
    assert page.table.item(0, 1).text() == "no"
    assert page.table.item(0, 2).text() == "-"
    assert page.table.item(0, 3).text() == "-"
    assert page.table.item(0, 4).text() == "-"
    assert page.table.item(0, 5).text() == "unknown"

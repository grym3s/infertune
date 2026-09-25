"""The frozen GUI launcher must not mistake an inaccessible daemon for an absent one."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

from client.ipc_client import AsyncIpcClient


_ENTRYPOINT = Path(__file__).resolve().parents[1] / "packaging/entrypoints/radeontune_main.py"
_SPEC = importlib.util.spec_from_file_location("frozen_radeontune_main", _ENTRYPOINT)
assert _SPEC is not None and _SPEC.loader is not None
launcher = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(launcher)


@pytest.mark.parametrize("error", [
    PermissionError(13, "Permission denied"),
    OSError("[Errno 13] Permission denied"),
])
def test_inaccessible_socket_shows_setup_guidance_without_starting_daemon(monkeypatch, capsys, error):
    async def denied(self, timeout=None):
        raise error

    launches = []
    monkeypatch.setattr(AsyncIpcClient, "connect", denied)
    monkeypatch.setitem(sys.modules, "client.app", types.SimpleNamespace(
        launch_tunerd=lambda **kwargs: launches.append(kwargs),
    ))

    launcher._probe_and_maybe_launch(["--socket", "/run/tunerd/tunerd.sock"])

    assert launches == []
    guidance = capsys.readouterr().err
    assert "tunerd" in guidance
    assert "log out and back in" in guidance
    assert "newgrp tunerd" in guidance


def test_missing_socket_still_launches_daemon(monkeypatch):
    async def missing(self, timeout=None):
        raise FileNotFoundError(2, "No such file or directory")

    launches = []
    monkeypatch.setattr(AsyncIpcClient, "connect", missing)
    monkeypatch.setitem(sys.modules, "client.app", types.SimpleNamespace(
        launch_tunerd=lambda **kwargs: launches.append(kwargs),
    ))
    monkeypatch.setattr(launcher, "_DAEMON_START_TIMEOUT_S", 0)

    launcher._probe_and_maybe_launch(["--mock", "--socket", "/tmp/missing-tunerd.sock"])

    assert launches == [{"mock": True}]


def test_selftest_leaves_mock_daemon_lifecycle_to_gui(monkeypatch):
    def probe(_endpoint):
        pytest.fail("selftest must not probe the regular daemon endpoint")

    launches = []
    monkeypatch.setattr(launcher, "_probe_daemon", probe)
    monkeypatch.setitem(sys.modules, "client.app", types.SimpleNamespace(
        launch_tunerd=lambda **kwargs: launches.append(kwargs),
    ))

    launcher._probe_and_maybe_launch(["--mock", "--selftest"])

    assert launches == []

"""Launch-path gate (GUI live-wire follow-on): the GUI's banner/restart
launch path must never spawn a pkexec'd Python daemon.tunerd when the Rust
ship daemon is available — it spawns `infertuned` against the endpoint
instead (read-only; INFERUNTD_CAP_WRITER is never set here).
"""

from __future__ import annotations

import subprocess

import pytest

import client.app as app_module

FAKE_BIN = "/fake/infertuned"


class _FakeProc:
    pid = -1

    def poll(self):
        return None


class _NoSpawn:
    def __init__(self):
        self.calls = []
        self.envs = {}

    def Popen(self, argv, **kwargs):
        self.calls.append(list(argv))
        self.envs[len(self.calls) - 1] = kwargs.get("env")
        return _FakeProc()


def test_hardware_launch_prefers_infertuned_binary(monkeypatch, tmp_path):
    binpath = tmp_path / "infertuned"
    binpath.write_text("#!/bin/sh\n")
    monkeypatch.setattr(app_module, "_infertuned_binary", lambda: str(binpath))
    fake = _NoSpawn()
    monkeypatch.setattr(app_module.subprocess, "Popen", fake.Popen)
    monkeypatch.setattr(subprocess, "list2cmdline", lambda argv: " ".join(argv), raising=False)
    monkeypatch.setattr(app_module.os, "environ", {})

    spawned, message = app_module.launch_tunerd(mock=False, socket="/tmp/rt-live.sock")

    assert fake.calls, "expected launch_tunerd to attempt a spawn"
    assert fake.calls[0][0] == str(binpath)
    assert "--socket" in fake.calls[0] and "/tmp/rt-live.sock" in fake.calls[0]
    assert not any("daemon.tunerd" in arg for call in fake.calls for arg in call)
    assert not any(call[0].endswith(("pkexec", "sudo")) for call in fake.calls)
    assert "infertuned" in message


def test_mock_launch_never_touches_infertuned(monkeypatch):
    monkeypatch.setattr(app_module, "_infertuned_binary", lambda: FAKE_BIN)
    fake = _NoSpawn()
    monkeypatch.setattr(app_module.subprocess, "Popen", fake.Popen)

    app_module.launch_tunerd(mock=True)

    assert fake.calls, "expected the mock launch to attempt a spawn"
    assert not any(arg == FAKE_BIN for call in fake.calls for arg in call)


def test_infertuned_launch_never_sets_cap_writer(monkeypatch):
    monkeypatch.setattr(app_module, "_infertuned_binary", lambda: FAKE_BIN)

    fake = _NoSpawn()
    monkeypatch.setattr(app_module.subprocess, "Popen", fake.Popen)
    monkeypatch.setattr(app_module.os, "environ", {})

    app_module.launch_tunerd(mock=False, socket="/tmp/x.sock")

    assert fake.calls
    assert "INFERUNTD_CAP_WRITER" not in (fake.envs[0] or {})

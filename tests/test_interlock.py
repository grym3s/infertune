"""Startup interlock tests (docs/SAFETY.md S8): the sibling `r9700-tunerd`
detector and the `tunerd` refusal path.

Every path passed to the detector points into `tmp_path`; no test touches the
real `/run/r9700-tunerd/state`, the real systemd, or any GPU attribute. The
subprocess integration tests inject a fake `systemctl` on `PATH` so the
default probe never reaches the live machine's systemd.
"""

from __future__ import annotations

import json
import os
import pathlib
import socket
import subprocess
import sys
import threading
import time

import pytest

from daemon import sibling
from daemon.sibling import (
    ALLOW_SIBLING_ENV,
    DEFAULT_STALE_AFTER_S,
    DEFAULT_STATE_PATH,
    DEFAULT_UNIT_NAME,
    EVIDENCE_PROCESS_LIVE,
    EVIDENCE_STATE_FILE_FRESH,
    EVIDENCE_UNIT_ACTIVATING,
    EVIDENCE_UNIT_ACTIVE,
    SiblingDaemon,
    allow_sibling_from_env,
    default_unit_state_probe,
    detect_sibling_daemon,
    sibling_state_path_from_env,
    sibling_unit_name_from_env,
)
from daemon.tunerd import EXIT_ALREADY_RUNNING, EXIT_SIBLING_DAEMON

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

#: A unit name that does not exist on any real system, used to prove the
#: default probe handles a missing unit without raising.
_ABSENT_UNIT = "radeontune-nonexistent-interlock-test.service"


def _write_state(path: pathlib.Path, *, age_s: float = 0.0, content: str = "ACTIVE_HELD\n") -> pathlib.Path:
    """Write a sibling state file and back-date its mtime by `age_s`."""
    path.write_text(content, encoding="utf-8")
    if age_s:
        mtime = time.time() - age_s
        os.utime(path, (mtime, mtime))
    return path


def _snapshot(root: pathlib.Path) -> dict:
    """Every path under `root` with its type and byte content, for a
    before/after comparison (the detector must write nothing)."""
    entries: dict = {}
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        if path.is_dir():
            entries[rel] = ("dir", None)
        else:
            entries[rel] = ("file", path.read_bytes())
    return entries


# ---------------------------------------------------------------------------
# Host independence
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate_host_processes(monkeypatch):
    """Never let a real sibling daemon change a result in this module.

    The default process probe scans `/proc`, and the machine this project is
    developed on genuinely runs `r9700-tunerd`, so without this every test
    asserting "nothing is running" would detect it and fail for a reason that
    has nothing to do with the code under test. Tests that exercise the
    process signal inject their own probe explicitly.
    """
    monkeypatch.setattr(sibling, "default_process_probe", lambda: ())


# ---------------------------------------------------------------------------
# Detector branches
# ---------------------------------------------------------------------------


def test_fresh_state_file_and_active_unit_detects_with_both_evidence(tmp_path):
    state = _write_state(tmp_path / "state", age_s=5.0)
    result = detect_sibling_daemon(
        state_path=str(state),
        unit_name="r9700-tunerd.service",
        unit_state_probe=lambda: "active",
        stale_after_s=900.0,
    )

    assert isinstance(result, SiblingDaemon)
    assert result.detected is True
    assert len(result.evidence) == 2
    assert any(EVIDENCE_STATE_FILE_FRESH in item for item in result.evidence)
    assert any(EVIDENCE_UNIT_ACTIVE in item for item in result.evidence)
    assert result.state_file == str(state)
    assert result.state_mtime is not None
    assert result.reason


def test_fresh_state_file_with_inactive_unit_is_not_detected(tmp_path):
    """A fresh state file alone must NOT refuse startup.

    The sibling's `ExecStopPost` runs `release-hold`, which rewrites this file
    while it shuts down, so a freshly written file can belong to a daemon that
    has already exited. Treating freshness as liveness made this interlock
    block the takeover for the whole staleness window, which is exactly when
    an operator wants this daemon to start.
    """
    state = _write_state(tmp_path / "state", age_s=10.0)
    result = detect_sibling_daemon(
        state_path=str(state),
        unit_state_probe=lambda unit: "inactive",
        stale_after_s=900.0,
    )

    assert result.detected is False
    # The file is still observed and reported, but only as corroboration.
    assert any(EVIDENCE_STATE_FILE_FRESH in item for item in result.evidence)
    assert not any(EVIDENCE_UNIT_ACTIVE in item for item in result.evidence)
    assert not any(EVIDENCE_UNIT_ACTIVATING in item for item in result.evidence)
    assert result.state_file == str(state)
    assert "not proof of a live owner" in result.reason


def test_active_unit_without_state_file_still_detects(tmp_path):
    missing = tmp_path / "no-such-state"
    result = detect_sibling_daemon(
        state_path=str(missing),
        unit_name="r9700-tunerd.service",
        unit_state_probe=lambda: "active",
    )

    assert result.detected is True
    assert result.state_file is None
    assert result.state_mtime is None
    assert any(EVIDENCE_UNIT_ACTIVE in item for item in result.evidence)
    assert not any(EVIDENCE_STATE_FILE_FRESH in item for item in result.evidence)


def test_activating_unit_is_recorded_as_its_own_evidence(tmp_path):
    result = detect_sibling_daemon(
        state_path=str(tmp_path / "no-such-state"),
        unit_state_probe=lambda: "activating",
    )

    assert result.detected is True
    assert any(EVIDENCE_UNIT_ACTIVATING in item for item in result.evidence)
    assert not any(EVIDENCE_UNIT_ACTIVE in item for item in result.evidence)


def test_stale_state_file_alone_is_not_detected_and_reason_explains_staleness(tmp_path):
    state = _write_state(tmp_path / "state", age_s=7200.0)
    result = detect_sibling_daemon(
        state_path=str(state),
        unit_name="r9700-tunerd.service",
        unit_state_probe=lambda: "inactive",
        stale_after_s=900.0,
    )

    assert result.detected is False
    assert not any(EVIDENCE_STATE_FILE_FRESH in item for item in result.evidence)
    assert result.evidence == ()
    # The file *was* observed, so its path and mtime are echoed, but a stale
    # file on its own never blocks startup.
    assert result.state_file == str(state)
    assert result.state_mtime is not None
    assert str(state) in result.reason
    assert "stale" in result.reason.lower()


def test_freshness_boundary_just_inside_is_not_detected(tmp_path):
    """Freshness is not liveness at any age, including just inside the
    window, because the sibling refreshes the file as it shuts down."""
    state = _write_state(tmp_path / "state", age_s=DEFAULT_STALE_AFTER_S - 30.0)
    result = detect_sibling_daemon(
        state_path=str(state),
        unit_state_probe=lambda: "inactive",
        stale_after_s=DEFAULT_STALE_AFTER_S,
    )
    assert result.detected is False


def test_freshness_boundary_just_outside_is_not_detected(tmp_path):
    state = _write_state(tmp_path / "state", age_s=DEFAULT_STALE_AFTER_S + 30.0)
    result = detect_sibling_daemon(
        state_path=str(state),
        unit_state_probe=lambda: "inactive",
        stale_after_s=DEFAULT_STALE_AFTER_S,
    )
    assert result.detected is False


def test_no_state_file_and_inactive_unit_is_not_detected(tmp_path):
    missing = tmp_path / "absent"
    result = detect_sibling_daemon(
        state_path=str(missing),
        unit_name="r9700-tunerd.service",
        unit_state_probe=lambda: "inactive",
    )

    assert result.detected is False
    assert result.evidence == ()
    assert result.state_file is None
    assert result.state_mtime is None
    assert result.reason
    assert str(missing) in result.reason


def test_empty_state_file_is_not_detected(tmp_path):
    state = _write_state(tmp_path / "state", age_s=0.0, content="")
    result = detect_sibling_daemon(
        state_path=str(state),
        unit_state_probe=lambda: "inactive",
    )

    assert result.detected is False
    assert result.evidence == ()
    assert result.state_file == str(state)
    assert "empty" in result.reason.lower()


def test_empty_state_file_with_active_unit_detects_from_unit_only(tmp_path):
    state = _write_state(tmp_path / "state", age_s=0.0, content="")
    result = detect_sibling_daemon(
        state_path=str(state),
        unit_state_probe=lambda: "active",
    )

    assert result.detected is True
    assert any(EVIDENCE_UNIT_ACTIVE in item for item in result.evidence)
    assert not any(EVIDENCE_STATE_FILE_FRESH in item for item in result.evidence)


def test_unit_probe_that_raises_is_treated_as_not_active(tmp_path):
    def _boom(unit_name=None):
        raise RuntimeError("systemctl exploded")

    missing = tmp_path / "absent"
    result = detect_sibling_daemon(state_path=str(missing), unit_state_probe=_boom)

    assert result.detected is False
    assert result.reason


def test_unit_probe_with_no_arguments_that_raises_is_treated_as_not_active(tmp_path):
    def _boom():
        raise OSError("no dbus")

    result = detect_sibling_daemon(state_path=str(tmp_path / "absent"), unit_state_probe=_boom)
    assert result.detected is False


def test_unit_probe_returning_garbage_is_treated_as_not_active(tmp_path):
    result = detect_sibling_daemon(
        state_path=str(tmp_path / "absent"),
        unit_state_probe=lambda: "Failed to connect to bus",
    )
    assert result.detected is False


def test_unit_probe_returning_none_is_treated_as_not_active(tmp_path):
    result = detect_sibling_daemon(
        state_path=str(tmp_path / "absent"),
        unit_state_probe=lambda: None,
    )
    assert result.detected is False


def test_unit_probe_that_raises_does_not_promote_the_state_file(tmp_path):
    """A broken unit probe must not make the state file a deciding signal."""
    state = _write_state(tmp_path / "state", age_s=1.0)

    def _boom():
        raise RuntimeError("probe unavailable")

    result = detect_sibling_daemon(state_path=str(state), unit_state_probe=_boom)
    assert result.detected is False
    assert any(EVIDENCE_STATE_FILE_FRESH in item for item in result.evidence)


def test_live_process_alone_detects_without_unit_or_state(tmp_path):
    """A live sibling process is a deciding signal on its own, which covers a
    daemon started outside systemd."""
    result = detect_sibling_daemon(
        state_path=str(tmp_path / "absent"),
        unit_state_probe=lambda: "inactive",
        process_probe=lambda: ("pid 1234: /usr/local/sbin/r9700-tunerd watch",),
    )

    assert result.detected is True
    assert any(EVIDENCE_PROCESS_LIVE in item for item in result.evidence)
    assert "r9700-tunerd" in result.reason


def test_process_probe_that_raises_is_tolerated(tmp_path):
    def _boom():
        raise RuntimeError("proc unavailable")

    result = detect_sibling_daemon(
        state_path=str(tmp_path / "absent"),
        unit_state_probe=lambda: "inactive",
        process_probe=_boom,
    )
    assert result.detected is False
    assert result.reason


def test_process_probe_returning_nothing_is_not_detected(tmp_path):
    result = detect_sibling_daemon(
        state_path=str(tmp_path / "absent"),
        unit_state_probe=lambda: "inactive",
        process_probe=lambda: (),
    )
    assert result.detected is False
    assert not any(EVIDENCE_PROCESS_LIVE in item for item in result.evidence)


def test_default_process_probe_never_reports_its_own_process():
    """The probe must not detect the process calling it, or the daemon would
    refuse to start because of itself."""
    found = sibling.default_process_probe()
    assert isinstance(found, tuple)
    for item in found:
        assert f"pid {os.getpid()}:" not in item


def test_default_process_probe_is_robust_and_never_raises():
    """Smoke the real probe. It must return a tuple of strings whatever the
    host looks like, since it runs on every daemon start."""
    found = sibling.default_process_probe()
    assert isinstance(found, tuple)
    for item in found:
        assert isinstance(item, str)
        assert item.startswith("pid ")


def test_default_probe_reports_not_active_for_absent_unit_without_raising():
    state = default_unit_state_probe(_ABSENT_UNIT)
    assert state == "inactive"
    assert state not in sibling.UNIT_ACTIVE_STATES


def test_detected_result_counts_evidence_and_names_the_unit(tmp_path):
    state = _write_state(tmp_path / "state", age_s=2.0)
    result = detect_sibling_daemon(
        state_path=str(state),
        unit_name="r9700-tunerd.service",
        unit_state_probe=lambda: "active",
    )
    assert result.detected is True
    assert "r9700-tunerd.service" in result.reason
    # The count names live evidence only; the state file is reported as
    # corroboration, because its freshness alone cannot decide the verdict.
    assert "1 piece" in result.reason
    assert "Also observed" in result.reason


# ---------------------------------------------------------------------------
# reason is non-empty in every branch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "scenario",
    [
        "both",
        "fresh_state_only",
        "active_unit_only",
        "activating_unit_only",
        "stale_state_only",
        "empty_state_only",
        "nothing",
        "probe_raises",
    ],
)
def test_reason_is_non_empty_in_every_branch(tmp_path, scenario):
    state = tmp_path / "state"

    def _raises():
        raise RuntimeError("boom")

    kwargs = {"state_path": str(state), "unit_name": "r9700-tunerd.service"}
    if scenario == "both":
        _write_state(state, age_s=1.0)
        kwargs["unit_state_probe"] = lambda: "active"
    elif scenario == "fresh_state_only":
        _write_state(state, age_s=1.0)
        kwargs["unit_state_probe"] = lambda: "inactive"
    elif scenario == "active_unit_only":
        kwargs["unit_state_probe"] = lambda: "active"
    elif scenario == "activating_unit_only":
        kwargs["unit_state_probe"] = lambda: "activating"
    elif scenario == "stale_state_only":
        _write_state(state, age_s=100000.0)
        kwargs["unit_state_probe"] = lambda: "inactive"
    elif scenario == "empty_state_only":
        _write_state(state, age_s=1.0, content="")
        kwargs["unit_state_probe"] = lambda: "inactive"
    elif scenario == "nothing":
        kwargs["unit_state_probe"] = lambda: "inactive"
    elif scenario == "probe_raises":
        kwargs["unit_state_probe"] = _raises

    result = detect_sibling_daemon(**kwargs)
    assert isinstance(result.reason, str)
    assert result.reason.strip()


# ---------------------------------------------------------------------------
# The detector writes nothing
# ---------------------------------------------------------------------------


def test_detector_writes_nothing_to_the_filesystem(tmp_path):
    state = _write_state(tmp_path / "state", age_s=0.0)
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "extra.txt").write_text("untouched", encoding="utf-8")
    before = _snapshot(tmp_path)

    detect_sibling_daemon(
        state_path=str(state),
        unit_name="r9700-tunerd.service",
        unit_state_probe=lambda: "active",
    )
    detect_sibling_daemon(
        state_path=str(tmp_path / "missing"),
        unit_state_probe=lambda: "inactive",
    )

    after = _snapshot(tmp_path)
    assert before == after


# ---------------------------------------------------------------------------
# Environment helpers
# ---------------------------------------------------------------------------


def test_allow_sibling_from_env_accepts_only_documented_tokens(monkeypatch):
    monkeypatch.delenv(ALLOW_SIBLING_ENV, raising=False)
    assert allow_sibling_from_env() is False
    for token in ("1", "true", "TRUE", " True "):
        monkeypatch.setenv(ALLOW_SIBLING_ENV, token)
        assert allow_sibling_from_env() is True, token
    for token in ("0", "false", "", "no", "yes"):
        monkeypatch.setenv(ALLOW_SIBLING_ENV, token)
        assert allow_sibling_from_env() is False, token


def test_env_path_overrides(monkeypatch):
    monkeypatch.delenv(sibling.STATE_PATH_ENV, raising=False)
    monkeypatch.delenv(sibling.UNIT_NAME_ENV, raising=False)
    assert sibling_state_path_from_env() == DEFAULT_STATE_PATH
    assert sibling_unit_name_from_env() == DEFAULT_UNIT_NAME
    monkeypatch.setenv(sibling.STATE_PATH_ENV, "/tmp/other-state")
    monkeypatch.setenv(sibling.UNIT_NAME_ENV, "other.service")
    assert sibling_state_path_from_env() == "/tmp/other-state"
    assert sibling_unit_name_from_env() == "other.service"


# ---------------------------------------------------------------------------
# Integration: the real daemon startup path refuses, then the override lets
# it continue.
#
# The subprocess is run in non-mock mode so the interlock (not the mock
# exemption) is what is under test, but this suite never lets it reach real
# hardware:
#   * the refusal run exits from the interlock, before DaemonState, before
#     socket binding and before driver selection / list_gpus();
#   * the override run binds nothing itself. A pre-bound listening socket
#     that speaks just enough JSON-RPC makes the daemon hit its existing
#     `hello` probe (EXIT_ALREADY_RUNNING) after the interlock and before
#     driver selection, so it stops without touching /sys.
# A complete hardware-backed start is deliberately NOT exercised here.
# ---------------------------------------------------------------------------


def _fake_systemctl_dir(tmp_path: pathlib.Path, *, active: bool = False) -> pathlib.Path:
    """A PATH-first `systemctl` that answers `is-active` from a fixed token.

    It never reaches the live machine's systemd and never consults the host:
    the answer is decided by the caller. That matters because the sibling
    verdict rests on the unit or a live process (see daemon/sibling.py, where a
    fresh state file is corroboration only). Defaulting to inactive keeps the
    probe away from the real systemd, and a test that WANTS a detected sibling
    must now ask for active explicitly instead of relying on this machine
    happening to run the sibling.
    """
    bindir = tmp_path / "fake-bin"
    bindir.mkdir()
    script = bindir / "systemctl"
    state = "active" if active else "inactive"
    script.write_text(f"#!/bin/sh\necho {state}\n", encoding="utf-8")
    script.chmod(0o755)
    return bindir


def _start_hello_responder(socket_path: pathlib.Path):
    """Bind `socket_path` and answer one JSON-RPC hello with a result, so
    tunerd's existing-daemon probe returns True without any real server."""
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(socket_path))
    server.listen(1)

    def _serve():
        try:
            server.settimeout(30.0)
            conn, _ = server.accept()
        except Exception:
            return
        try:
            conn.settimeout(30.0)
            handle = conn.makefile("rwb")
            handle.readline()
            handle.write((json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}) + "\n").encode())
            handle.flush()
        except Exception:
            return
        finally:
            try:
                conn.close()
            except Exception:
                pass

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    return server, thread


def _run_tunerd(
    tmp_path: pathlib.Path,
    *,
    allow_sibling: bool,
    with_listener: bool,
    unit_active: bool = False,
):
    sibling_state = _write_state(tmp_path / "sibling-state", age_s=1.0)
    socket_path = tmp_path / "tunerd.sock"
    state_dir = tmp_path / "daemon-state"
    bindir = _fake_systemctl_dir(tmp_path, active=unit_active)

    env = dict(os.environ)
    env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
    env["TUNERD_SIBLING_STATE_PATH"] = str(sibling_state)
    env["TUNERD_SIBLING_UNIT"] = "r9700-tunerd.service"
    env.pop(ALLOW_SIBLING_ENV, None)
    if allow_sibling:
        env[ALLOW_SIBLING_ENV] = "1"

    server = thread = None
    if with_listener:
        server, thread = _start_hello_responder(socket_path)
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "daemon.tunerd",
                "--socket",
                str(socket_path),
                "--state-dir",
                str(state_dir),
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        if server is not None:
            try:
                server.close()
            except Exception:
                pass
        if thread is not None:
            thread.join(timeout=10)

    return proc, socket_path, state_dir


def test_tunerd_subprocess_refuses_when_sibling_detected(tmp_path):
    # unit_active=True supplies the sibling evidence this test needs. It used
    # to come from this machine actually running r9700-tunerd, so the test only
    # passed on a host with a live sibling.
    proc, socket_path, state_dir = _run_tunerd(
        tmp_path, allow_sibling=False, with_listener=False, unit_active=True
    )
    combined = proc.stdout + proc.stderr

    assert proc.returncode == EXIT_SIBLING_DAEMON
    assert proc.returncode != 0
    assert "r9700-tunerd.service" in combined
    assert "refusing to start" in combined.lower()
    assert ALLOW_SIBLING_ENV in combined
    # The refusal path exits before DaemonState, socket binding or hardware:
    # nothing was created for this daemon.
    assert not state_dir.exists()
    assert not socket_path.exists()


def test_tunerd_override_does_not_exit_on_the_interlock(tmp_path):
    proc, _socket_path, _state_dir = _run_tunerd(
        tmp_path, allow_sibling=True, with_listener=True, unit_active=True
    )
    combined = proc.stdout + proc.stderr

    # Not blocked by the interlock. With the pre-bound hello responder it
    # stops at the existing-daemon probe instead, still before any hardware
    # access, which is exactly the proof that it got past the interlock.
    assert proc.returncode != EXIT_SIBLING_DAEMON
    assert proc.returncode == EXIT_ALREADY_RUNNING
    assert ALLOW_SIBLING_ENV in combined
    assert "r9700-tunerd.service" in combined
    assert "downgrading" in combined.lower()

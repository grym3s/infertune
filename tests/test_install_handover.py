"""Tests for packaging/install-linux.sh's legacy-daemon handover (SAFETY.md S8).

The 2026-09-12 OOM happened around exactly this step: the deploy stopped the
legacy `r9700-tunerd` (whose `ExecStopPost` runs `release-hold`, rewriting
`power/control` back to `auto`), the replacement daemon never came up, and 22
seconds later the dGPU evicted ~18 GB of VRAM into system RAM. These tests
pin the transaction that replaces that step.

They never touch the real system. Every location the script uses is pointed at
a throwaway tree under tmp_path (`SYSTEMD_UNIT_DIR`, `RUN_SYSTEMD_DIR`,
`STATE_DIR`, `DESKTOP_DIR`, `ICON_DIR`, `SYSFS_ROOT`) and a stub `systemctl`
sits first on PATH, so the fake systemd *is* the system under test:

  - the stub logs every call, so ordering can be asserted exactly;
  - it simulates the real hazard: stopping the legacy unit rewrites the dGPU's
    `power/control` to `auto` unless the temporary drop-in that clears
    `ExecStopPost` is in place at that moment;
  - fault injection is a list of "verb unit" lines that must fail.

Real runs need the script's root guard to pass, so they go through
`unshare -r` (a user namespace where EUID is 0 without privileges).
"""

from __future__ import annotations

import os
import pathlib
import shutil
import signal
import subprocess
import time
from types import SimpleNamespace

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "packaging" / "install-linux.sh"

LEGACY_UNIT = "r9700-tunerd.service"
NEW_UNIT = "tunerd.service"
GPU = "0000:c7:00.0"
DROPIN_NAME = "zz-radeontune-handover.conf"


def _fake_root_prefix() -> list[str] | None:
    if shutil.which("unshare"):
        probe = subprocess.run(["unshare", "-r", "true"], capture_output=True)
        if probe.returncode == 0:
            return ["unshare", "-r", "--"]
    if shutil.which("fakeroot"):
        return ["fakeroot", "--"]
    return None


FAKE_ROOT_PREFIX = _fake_root_prefix()

requires_root_sim = pytest.mark.skipif(
    FAKE_ROOT_PREFIX is None,
    reason="needs 'unshare -r' or 'fakeroot' to simulate root for a real install",
)


# ---------------------------------------------------------------------------
# The fake system
# ---------------------------------------------------------------------------


SYSTEMCTL_STUB = r"""#!/usr/bin/env bash
# Fake systemctl: file-backed unit state, call log, fault injection, and a
# faithful simulation of the legacy unit's release-hold ExecStopPost.
set -u
log() { printf '%s\n' "$*" >> "${FAKE_LOG}"; }
marker() { printf '%s/%s.%s' "${FAKE_SYSTEMD_STATE}" "$1" "$2"; }
verb="${1:-}"
shift || true
unit=""
for arg in "$@"; do case "$arg" in --*|-*) ;; *) unit="$arg";; esac; done
log "systemctl ${verb} $*"
if [[ -f "${FAKE_FAIL}" ]] && grep -qx "${verb} ${unit}" "${FAKE_FAIL}"; then
    log "fault-injected ${verb} ${unit}"
    exit 1
fi
case "${verb}" in
    daemon-reload) exit 0 ;;
    is-active)
        if [[ -f "$(marker "${unit}" active)" ]]; then echo active; exit 0; fi
        echo inactive
        exit 3
        ;;
    is-enabled)
        if [[ -f "$(marker "${unit}" enabled)" ]]; then echo enabled; exit 0; fi
        if [[ -f "$(marker "${unit}" present)" ]]; then echo disabled; exit 1; fi
        echo not-found
        exit 1
        ;;
    start) touch "$(marker "${unit}" active)" ;;
    restart)
        rm -f "$(marker "${unit}" active)"
        touch "$(marker "${unit}" active)"
        ;;
    stop)
        if [[ "${unit}" == "${FAKE_LEGACY_UNIT}" ]]; then
            dropin="${FAKE_RUN_SYSTEMD_DIR}/${unit}.d/${FAKE_DROPIN_NAME}"
            if [[ -f "${dropin}" && "${FAKE_ALWAYS_RELEASE:-0}" != "1" ]]; then
                log "legacy-stop: hold-preserved (drop-in present)"
            else
                log "legacy-stop: released-hold into auto"
                printf 'auto\n' > "${FAKE_SYSFS_ROOT}/bus/pci/devices/${FAKE_GPU}/power/control"
            fi
        fi
        rm -f "$(marker "${unit}" active)"
        ;;
    enable) touch "$(marker "${unit}" enabled)"; touch "$(marker "${unit}" present)" ;;
    disable) rm -f "$(marker "${unit}" enabled)" ;;
    *) : ;;
esac
exit 0
"""

READINESS_STUB = r"""#!/usr/bin/env bash
printf '%s\n' "readiness-probe: ran" >> "${FAKE_LOG}"
if [[ -n "${FAKE_READINESS_SLEEP:-}" ]]; then
    printf '%s\n' "readiness-probe: waiting" >> "${FAKE_LOG}"
    sleep "${FAKE_READINESS_SLEEP}"
fi
exit "${FAKE_READINESS_EXIT:-0}"
"""

PYTHON_STUB = r"""#!/usr/bin/env bash
printf '%s\n' "python $*" >> "${FAKE_LOG}"
if [[ "${1:-}" == "-m" && "${2:-}" == "venv" && -n "${3:-}" ]]; then
    mkdir -p "${3}/bin"
    printf '#!/bin/sh\nexit 0\n' > "${3}/bin/python"
    printf '#!/bin/sh\nexit 0\n' > "${3}/bin/pip"
    chmod +x "${3}/bin/python" "${3}/bin/pip"
fi
exit 0
"""

SIMPLE_STUB = r"""#!/usr/bin/env bash
printf '%s\n' "$0 $*" >> "${FAKE_LOG}"
exit 0
"""


def _write_stub(directory: pathlib.Path, name: str, body: str) -> pathlib.Path:
    path = directory / name
    path.write_text(body)
    path.chmod(0o755)
    return path


def _make_tree(
    tmp_path: pathlib.Path,
    *,
    legacy_active: bool = False,
    legacy_enabled: bool = False,
    legacy_present: bool = False,
    control: str = "on",
    readiness_exit: int = 0,
    readiness_sleep: str = "",
    always_release: bool = False,
    run_systemd_dir: pathlib.Path | None = None,
) -> SimpleNamespace:
    base = tmp_path / "fake-system"
    app_prefix = base / "opt" / "radeontune"
    unit_dir = base / "etc" / "systemd" / "system"
    state_dir = base / "var" / "lib" / "tunerd"
    runtime_dir = run_systemd_dir if run_systemd_dir is not None else base / "run" / "systemd" / "system"
    desktop_dir = base / "usr" / "share" / "applications"
    icon_dir = base / "usr" / "share" / "icons" / "hicolor" / "scalable" / "apps"
    sysfs_root = base / "sys"
    systemd_state = tmp_path / "fake-systemd-state"
    bin_dir = tmp_path / "fake-bin"
    log = tmp_path / "calls.log"
    fail_file = tmp_path / "fail-commands.txt"

    unit_dir.mkdir(parents=True)
    state_dir.mkdir(parents=True)
    (state_dir / "state.json").write_text("{}\n")
    runtime_dir.mkdir(parents=True)
    desktop_dir.mkdir(parents=True)
    icon_dir.mkdir(parents=True)
    systemd_state.mkdir(parents=True)
    bin_dir.mkdir()
    log.write_text("")
    fail_file.write_text("")

    device_dir = sysfs_root / "bus" / "pci" / "devices" / GPU
    (device_dir / "power").mkdir(parents=True)
    (device_dir / "power" / "control").write_text(control + "\n")

    if legacy_present:
        (systemd_state / f"{LEGACY_UNIT}.present").write_text("")
        (unit_dir / LEGACY_UNIT).write_text("[Unit]\nDescription=legacy\n")
    if legacy_enabled:
        (systemd_state / f"{LEGACY_UNIT}.enabled").write_text("")
    if legacy_active:
        (systemd_state / f"{LEGACY_UNIT}.active").write_text("")

    _write_stub(bin_dir, "systemctl", SYSTEMCTL_STUB)
    _write_stub(bin_dir, "readiness-probe", READINESS_STUB)
    _write_stub(bin_dir, "fake-python", PYTHON_STUB)
    for name in ("getent", "groupadd", "usermod", "chown", "gtk-update-icon-cache", "update-desktop-database"):
        _write_stub(bin_dir, name, SIMPLE_STUB)

    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "SYSTEMCTL": str(bin_dir / "systemctl"),
        "SYSTEMD_UNIT_DIR": str(unit_dir),
        "RUN_SYSTEMD_DIR": str(runtime_dir),
        "STATE_DIR": str(state_dir),
        "DESKTOP_DIR": str(desktop_dir),
        "ICON_DIR": str(icon_dir),
        "SYSFS_ROOT": str(sysfs_root),
        "TUNERD_SOCKET": str(tmp_path / "tunerd.sock"),
        "READINESS_CMD": str(bin_dir / "readiness-probe"),
        "READINESS_TIMEOUT_S": "5",
        "HANDOVER_TIMEOUT_S": "5",
        "PYTHON_BIN": str(bin_dir / "fake-python"),
        "FAKE_LOG": str(log),
        "FAKE_FAIL": str(fail_file),
        "FAKE_SYSTEMD_STATE": str(systemd_state),
        "FAKE_SYSFS_ROOT": str(sysfs_root),
        "FAKE_RUN_SYSTEMD_DIR": str(runtime_dir),
        "FAKE_LEGACY_UNIT": LEGACY_UNIT,
        "FAKE_DROPIN_NAME": DROPIN_NAME,
        "FAKE_GPU": GPU,
        "FAKE_READINESS_EXIT": str(readiness_exit),
        "FAKE_ALWAYS_RELEASE": "1" if always_release else "0",
    }
    if readiness_sleep:
        env["FAKE_READINESS_SLEEP"] = readiness_sleep

    return SimpleNamespace(
        base=base,
        env=env,
        log=log,
        fail_file=fail_file,
        app_prefix=app_prefix,
        unit_dir=unit_dir,
        systemd_state=systemd_state,
        runtime_dir=runtime_dir,
        state_dir=state_dir,
        sysfs_root=sysfs_root,
        readiness_stub=bin_dir / "readiness-probe",
        control_file=device_dir / "power" / "control",
        dropin=runtime_dir / f"{LEGACY_UNIT}.d" / DROPIN_NAME,
    )


def _run(tree: SimpleNamespace, args: list[str], *, as_root: bool = True) -> subprocess.CompletedProcess:
    prefix = list(FAKE_ROOT_PREFIX) if as_root and FAKE_ROOT_PREFIX else []
    return subprocess.run(
        [*prefix, "bash", str(SCRIPT), "--prefix", str(tree.app_prefix), *args],
        capture_output=True,
        text=True,
        env=tree.env,
        timeout=120,
    )


def _calls(tree: SimpleNamespace) -> str:
    return tree.log.read_text()


def _order(haystack: str, needle: str, start: int = 0) -> int:
    """Line index of the first logged line at or after `start` containing
    `needle` (line indices, never character offsets: several calls share
    prefixes)."""
    for index, line in enumerate(haystack.splitlines()):
        if index >= start and needle in line:
            return index
    raise AssertionError(f"expected {needle!r} at or after line {start} in the call log:\n{haystack}")


def _control(tree: SimpleNamespace) -> str:
    return tree.control_file.read_text().strip()


# ---------------------------------------------------------------------------
# Static checks
# ---------------------------------------------------------------------------


def test_script_is_executable_and_passes_bash_n():
    assert SCRIPT.exists()
    assert os.access(SCRIPT, os.X_OK), "installer must be executable"
    result = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_help_documents_the_handover_flag_and_overrides():
    result = subprocess.run(["bash", str(SCRIPT), "--help"], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    out = result.stdout
    for token in ("--prefix", "--handover-legacy", "SYSFS_ROOT", "READINESS_CMD", "LEGACY_UNIT"):
        assert token in out, f"--help must document {token}"


def test_no_hardcoded_sysfs_path_outside_the_override():
    """Every sysfs access must go through $SYSFS_ROOT, so a test (or an
    unusual install) can never be tricked into writing the real /sys."""
    source = SCRIPT.read_text()
    assert "/sys/bus" not in source, "sysfs paths must be built from $SYSFS_ROOT"
    assert 'SYSFS_ROOT="${SYSFS_ROOT:-/sys}"' in source


# ---------------------------------------------------------------------------
# Refusal without the opt-in flag
# ---------------------------------------------------------------------------


@requires_root_sim
def test_a_running_legacy_daemon_without_the_flag_is_refused_untouched(tmp_path):
    """Nothing may stop a running r9700-tunerd behind the operator's back:
    that is exactly the step that dropped the hold on 2026-09-12."""
    tree = _make_tree(tmp_path, legacy_active=True, legacy_present=True)
    result = _run(tree, [], as_root=True)

    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "--handover-legacy" in combined
    assert _control(tree) == "on"
    calls = _calls(tree)
    assert "stop " not in calls.replace("systemctl is-active", "")
    assert not tree.dropin.exists()


# ---------------------------------------------------------------------------
# The success path
# ---------------------------------------------------------------------------


@requires_root_sim
def test_handover_success_keeps_the_hold_and_retires_the_legacy_unit(tmp_path):
    tree = _make_tree(tmp_path, legacy_active=True, legacy_enabled=True, legacy_present=True)
    result = _run(tree, ["--handover-legacy"], as_root=True)

    assert result.returncode == 0, (result.stdout, result.stderr)
    calls = _calls(tree)

    # The hazard simulation reported the hold preserved across the stop: the
    # drop-in clearing ExecStopPost was in place *before* the stop.
    assert "legacy-stop: hold-preserved (drop-in present)" in calls
    assert "legacy-stop: released-hold" not in calls

    # Exact ordering around the hazardous step: stop legacy -> verify it is
    # down -> start/health/guard-ready new daemon -> disable legacy -> remove
    # the drop-in (the daemon-reload after the disable).
    legacy_stop = _order(calls, f"systemctl stop {LEGACY_UNIT}")
    assert _order(calls, "systemctl daemon-reload") < legacy_stop
    down_check = _order(calls, f"systemctl is-active --quiet {LEGACY_UNIT}", legacy_stop + 1)
    new_start = _order(calls, f"systemctl start {NEW_UNIT}", legacy_stop + 1)
    readiness = _order(calls, "readiness-probe: ran", legacy_stop + 1)
    legacy_disable = _order(calls, f"systemctl disable {LEGACY_UNIT}", legacy_stop + 1)
    dropin_removal = _order(calls, "systemctl daemon-reload", legacy_disable + 1)
    assert legacy_stop < down_check < new_start < readiness < legacy_disable < dropin_removal

    # The drop-in is gone again, the legacy unit is retired, the hold stands.
    assert not tree.dropin.exists()
    assert not (tree.systemd_state / f"{LEGACY_UNIT}.enabled").exists()
    assert (tree.systemd_state / f"{NEW_UNIT}.enabled").exists()
    assert (tree.systemd_state / f"{NEW_UNIT}.active").exists()
    assert _control(tree) == "on"
    assert "handover complete" in result.stdout

    # The new unit was never started before the legacy one was down.
    assert new_start > legacy_stop


@requires_root_sim
def test_handover_with_an_inactive_legacy_unit_needs_no_dropin(tmp_path):
    """Enabled-but-not-running: there is no hold to preserve, so the
    transaction only has to retire the unit after the replacement is ready."""
    tree = _make_tree(tmp_path, legacy_active=False, legacy_enabled=True, legacy_present=True)
    result = _run(tree, ["--handover-legacy"], as_root=True)

    assert result.returncode == 0, (result.stdout, result.stderr)
    calls = _calls(tree)
    assert f"systemctl stop {LEGACY_UNIT}" not in calls
    assert not tree.dropin.exists()
    assert _order(calls, "readiness-probe: ran") < _order(calls, f"systemctl disable {LEGACY_UNIT}")
    assert _control(tree) == "on"


@requires_root_sim
def test_normal_install_without_a_legacy_unit_never_touches_sysfs(tmp_path):
    """Compatibility: no legacy unit at all, no flag. The install must behave
    as it always did, and must not write the dGPU's power/control (the owner's
    static `on` survives because nobody touches it)."""
    tree = _make_tree(tmp_path, legacy_present=False, control="on")
    result = _run(tree, [], as_root=True)

    assert result.returncode == 0, (result.stdout, result.stderr)
    calls = _calls(tree)
    assert f"systemctl restart {NEW_UNIT}" in calls
    assert "stop" not in calls
    assert "readiness-probe" not in calls
    assert not tree.dropin.exists()
    assert _control(tree) == "on"


# ---------------------------------------------------------------------------
# Failure paths: fail closed, restore first, clean up last
# ---------------------------------------------------------------------------


@requires_root_sim
def test_a_new_daemon_that_never_proves_readiness_rolls_back(tmp_path):
    """The daemon starts but never reports guard readiness: the handover must
    not complete, the hold must be restored, and the legacy daemon must be
    running again before the drop-in is removed."""
    tree = _make_tree(
        tmp_path,
        legacy_active=True,
        legacy_enabled=True,
        legacy_present=True,
        readiness_exit=1,
    )
    result = _run(tree, ["--handover-legacy"], as_root=True)

    assert result.returncode != 0
    calls = _calls(tree)
    assert "handover complete" not in result.stdout

    # Fail closed: the hold is still on, the legacy guard is back up, and the
    # legacy unit is still enabled exactly as it was.
    assert _control(tree) == "on"
    assert (tree.systemd_state / f"{LEGACY_UNIT}.active").exists()
    assert (tree.systemd_state / f"{LEGACY_UNIT}.enabled").exists()
    legacy_restart = _order(calls, f"systemctl start {LEGACY_UNIT}")
    assert legacy_restart > _order(calls, f"systemctl stop {LEGACY_UNIT}")
    # The replacement is stopped again, so it cannot crash-loop next to the
    # restored legacy daemon.
    assert f"systemctl stop {NEW_UNIT}" in calls
    assert not tree.dropin.exists()
    assert "handover aborted" in result.stderr


@requires_root_sim
def test_a_lost_hold_is_restored_before_the_legacy_guard_is_retired(tmp_path):
    """Simulate the disaster case: the hold went back to `auto` during the
    stop anyway. The installer must notice, write `on` back, restart and
    verify the legacy daemon, and only then remove the drop-in."""
    tree = _make_tree(
        tmp_path,
        legacy_active=True,
        legacy_enabled=True,
        legacy_present=True,
        always_release=True,
    )
    result = _run(tree, ["--handover-legacy"], as_root=True)

    assert result.returncode != 0
    calls = _calls(tree)
    assert "legacy-stop: released-hold into auto" in calls
    # The hold is back on, and that happened before the cleanup.
    assert _control(tree) == "on"
    restore_index = _order(calls, f"systemctl start {LEGACY_UNIT}")
    assert restore_index > _order(calls, f"systemctl stop {LEGACY_UNIT}")
    assert f"systemctl stop {NEW_UNIT}" in calls
    assert not tree.dropin.exists()
    assert "handover aborted" in result.stderr


@requires_root_sim
def test_a_failed_legacy_stop_does_not_start_the_replacement(tmp_path):
    tree = _make_tree(tmp_path, legacy_active=True, legacy_enabled=True, legacy_present=True)
    tree.fail_file.write_text(f"stop {LEGACY_UNIT}\n")
    result = _run(tree, ["--handover-legacy"], as_root=True)

    assert result.returncode != 0
    calls = _calls(tree)
    assert f"systemctl start {NEW_UNIT}" not in calls
    assert f"systemctl restart {NEW_UNIT}" not in calls
    assert _control(tree) == "on"
    assert "handover aborted" in result.stderr


@requires_root_sim
def test_an_unrestartable_legacy_unit_keeps_its_dropin(tmp_path):
    """If the legacy daemon cannot be brought back, the drop-in must stay in
    place (so a later stop still cannot release the hold) and the run must
    fail loudly."""
    tree = _make_tree(tmp_path, legacy_active=True, legacy_enabled=True, legacy_present=True, readiness_exit=1)
    tree.fail_file.write_text(f"start {LEGACY_UNIT}\n")
    result = _run(tree, ["--handover-legacy"], as_root=True)

    assert result.returncode != 0
    assert tree.dropin.exists(), "the drop-in must survive a failed legacy restore"
    assert _control(tree) == "on"
    assert "did not come back up" in result.stderr


@requires_root_sim
def test_interrupting_the_readiness_wait_rolls_back(tmp_path):
    """An interrupted handover (operator Ctrl-C, a killed deploy) must run the
    same fail-closed rollback: the hold stays on, the legacy daemon comes
    back, and the drop-in is removed only afterwards."""
    tree = _make_tree(
        tmp_path,
        legacy_active=True,
        legacy_enabled=True,
        legacy_present=True,
        readiness_exit=1,
        readiness_sleep="3",
    )
    # A long readiness budget, so it is the *interrupt* that triggers the
    # rollback in this test and not the timeout.
    tree.env["READINESS_TIMEOUT_S"] = "20"
    prefix = list(FAKE_ROOT_PREFIX)
    proc = subprocess.Popen(
        [*prefix, "bash", str(SCRIPT), "--prefix", str(tree.app_prefix), "--handover-legacy"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=tree.env,
    )
    try:
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline and "readiness-probe: ran" not in _calls(tree):
            if proc.poll() is not None:
                raise AssertionError(f"installer exited early ({proc.returncode}):\n{_calls(tree)}")
            time.sleep(0.05)
        assert "readiness-probe: ran" in _calls(tree), _calls(tree)
        proc.send_signal(signal.SIGTERM)
        output, _ = proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
            output, _ = proc.communicate()

    assert proc.returncode != 0, output
    calls = _calls(tree)
    assert _control(tree) == "on"
    assert (tree.systemd_state / f"{LEGACY_UNIT}.active").exists()
    assert f"systemctl start {LEGACY_UNIT}" in calls
    assert not tree.dropin.exists()
    assert "handover aborted" in output


# ---------------------------------------------------------------------------
# The readiness command the installer ships
# ---------------------------------------------------------------------------


def test_default_readiness_command_is_the_daemon_probe(tmp_path):
    """The installer's default health gate is the daemon's own readiness
    probe, not a log grep: assert the module it names exists and is the one
    the daemon side ships."""
    source = SCRIPT.read_text()
    assert "daemon.readiness" in source
    assert "READINESS_CMD=" in source
    probe = REPO_ROOT / "daemon" / "readiness.py"
    assert probe.exists(), "the readiness probe module must ship with the daemon"

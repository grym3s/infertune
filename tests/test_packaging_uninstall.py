"""Tests for packaging/uninstall-linux.sh, the system-install uninstaller.

These tests must never touch a real system path. Every invocation points the
script's environment overrides (APP_PREFIX, SYSTEMD_UNIT_DIR, STATE_DIR,
RUNTIME_DIR, DESKTOP_DIR, ICON_DIR) at a throwaway tree under tmp_path, and
puts stub ``systemctl`` / ``gpasswd`` / ``groupdel`` / ``getent`` /
cache-refresh helpers / ``sudo`` binaries first on PATH so even a bug in the
script cannot reach the real system:

  - the stubs log every call, so tests can assert exactly what was invoked;
  - a stub ``sudo`` exits non-zero and logs, so any internal sudo call would
    fail the run and show up in the log (the script must never call sudo).

Real removals require the script's root guard to pass. Since the test
process is an unprivileged user (and EUID is a read-only bash variable, so a
stubbed ``id`` cannot fake it), real runs go through ``unshare -r`` (or
``fakeroot``), which gives the child a user namespace where EUID is 0 while
remaining fully unprivileged. Sites where neither is available skip the
real-run tests (the dry-run and refusal tests still run).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "packaging" / "uninstall-linux.sh"
USER_SCRIPT = REPO_ROOT / "packaging" / "install-user.sh"
CONTROLLER_UNIT = REPO_ROOT / "packaging" / "radeontune-controller.service"

DESKTOP_NAME = "io.github.radeontune.RadeonTune.desktop"
ICON_NAME = "io.github.radeontune.RadeonTune.svg"
SERVICE_NAME = "tunerd.service"


def _fake_root_prefix() -> list[str] | None:
    """A command prefix that makes the child see EUID 0 without privileges."""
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
    reason="needs 'unshare -r' or 'fakeroot' to simulate root for real removals",
)


def _write_stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)


def _make_tree(tmp_path: Path, *, sudo_user: str | None = None,
               group_line: str = "") -> SimpleNamespace:
    """Build a fake system tree plus fake PATH tools under tmp_path.

    ``group_line`` is what the stub ``getent group tunerd`` prints (empty
    means 'group does not exist').
    """
    base = tmp_path / "fake-system"
    app_prefix = base / "opt" / "radeontune"
    unit_dir = base / "etc" / "systemd" / "system"
    state_dir = base / "var" / "lib" / "tunerd"
    runtime_dir = base / "run" / "tunerd"
    desktop_dir = base / "usr" / "share" / "applications"
    icon_dir = base / "usr" / "share" / "icons" / "hicolor" / "scalable" / "apps"

    # application tree
    (app_prefix / "venv" / "bin").mkdir(parents=True)
    (app_prefix / "venv" / "bin" / "python").write_text("#!/bin/sh\n")
    (app_prefix / "run.py").write_text("# launcher\n")

    # systemd unit dir (with an unrelated unit that must survive)
    unit_dir.mkdir(parents=True)
    unit_file = unit_dir / SERVICE_NAME
    unit_file.write_text("[Unit]\nDescription=tunerd\n")
    unrelated_unit = unit_dir / "unrelated.service"
    unrelated_unit.write_text("[Unit]\nDescription=unrelated\n")

    # state dir (with an unrelated file)
    state_dir.mkdir(parents=True)
    state_file = state_dir / "state.json"
    state_file.write_text("{}\n")

    # runtime dir (with a socket)
    runtime_dir.mkdir(parents=True)
    runtime_file = runtime_dir / "tunerd.sock"
    runtime_file.write_text("")

    # desktop entries (with an unrelated entry)
    desktop_dir.mkdir(parents=True)
    desktop_file = desktop_dir / DESKTOP_NAME
    desktop_file.write_text("[Desktop Entry]\n")
    unrelated_desktop = desktop_dir / "unrelated.desktop"
    unrelated_desktop.write_text("[Desktop Entry]\n")

    # icons (with an unrelated icon)
    icon_dir.mkdir(parents=True)
    icon_file = icon_dir / ICON_NAME
    icon_file.write_text("<svg/>\n")
    unrelated_icon = icon_dir / "unrelated.svg"
    unrelated_icon.write_text("<svg/>\n")

    # fake tools
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    log.write_text("")

    for name in ("systemctl", "gpasswd", "groupdel",
                 "gtk-update-icon-cache", "update-desktop-database"):
        _write_stub(
            bin_dir, name,
            f'printf "%s\\n" "{name} $*" >> "${{FAKE_LOG}}"\nexit 0\n',
        )
    # Any internal sudo call should fail loudly and be visible in the log.
    _write_stub(
        bin_dir, "sudo",
        'printf "%s\\n" "sudo $*" >> "${FAKE_LOG}"\nexit 1\n',
    )
    _write_stub(
        bin_dir, "getent",
        'if [[ "${1:-}" == "group" && -n "${FAKE_GROUP_LINE:-}" ]]; then\n'
        '    printf "%s\\n" "${FAKE_GROUP_LINE}"\n'
        'fi\n'
        'exit 0\n',
    )

    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "APP_PREFIX": str(app_prefix),
        "SYSTEMD_UNIT_DIR": str(unit_dir),
        "STATE_DIR": str(state_dir),
        "RUNTIME_DIR": str(runtime_dir),
        "DESKTOP_DIR": str(desktop_dir),
        "ICON_DIR": str(icon_dir),
        "FAKE_LOG": str(log),
        "FAKE_GROUP_LINE": group_line,
    }
    if sudo_user is not None:
        env["SUDO_USER"] = sudo_user

    return SimpleNamespace(
        base=base,
        env=env,
        log=log,
        app_prefix=app_prefix,
        unit_dir=unit_dir,
        unit_file=unit_file,
        unrelated_unit=unrelated_unit,
        state_dir=state_dir,
        state_file=state_file,
        runtime_dir=runtime_dir,
        runtime_file=runtime_file,
        desktop_dir=desktop_dir,
        desktop_file=desktop_file,
        unrelated_desktop=unrelated_desktop,
        icon_dir=icon_dir,
        icon_file=icon_file,
        unrelated_icon=unrelated_icon,
    )


def _run(tree: SimpleNamespace, args: list[str], *, as_root: bool) -> subprocess.CompletedProcess:
    prefix = list(FAKE_ROOT_PREFIX) if as_root and FAKE_ROOT_PREFIX else []
    return subprocess.run(
        [*prefix, "bash", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=tree.env,
    )


def _snapshot(path: Path) -> list[str]:
    """Every entry under ``path`` as a sorted relative-path string list."""
    return sorted(str(p.relative_to(path)) for p in path.rglob("*"))


def _calls(tree: SimpleNamespace) -> str:
    return tree.log.read_text()


def test_controller_user_unit_is_unprivileged_and_does_not_start_tunerd():
    unit = CONTROLLER_UNIT.read_text()
    assert "ExecStart=@RADEONTUNE_PREFIX@/venv/bin/radeontune-controller" in unit
    assert "NoNewPrivileges=yes" in unit
    assert "ExecStart=@RADEONTUNE_PREFIX@/venv/bin/radeontune-controller --mock" not in unit
    assert "tunerd --mock" not in unit
    assert "TimeoutStopSec=15s" in unit
    assert "WantedBy=default.target" in unit


@pytest.mark.parametrize("enabled,active", [(False, False), (True, False), (False, True), (True, True)])
def test_user_installer_preserves_controller_enablement_and_activity(tmp_path, enabled, active):
    data = tmp_path / "data"
    config = tmp_path / "config"
    user_units = config / "systemd" / "user"
    user_units.mkdir(parents=True)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "user-calls.log"
    log.write_text("")
    _write_stub(fake_bin, "systemctl", (
        'printf "%s\\n" "$*" >> "$FAKE_LOG"\n'
        'if [[ "$*" == "--user is-enabled --quiet radeontune-controller.service" ]]; then [[ "$FAKE_ENABLED" == 1 ]]; exit $?; fi\n'
        'if [[ "$*" == "--user is-active --quiet radeontune-controller.service" ]]; then [[ "$FAKE_ACTIVE" == 1 ]]; exit $?; fi\n'
        'exit 0\n'
    ))
    _write_stub(fake_bin, "python-stub", (
        'if [[ "$1" == "-m" && "$2" == "venv" ]]; then\n'
        '  mkdir -p "$3/bin"\n'
        '  printf "#!/bin/sh\\nexit 0\\n" > "$3/bin/pip"\n'
        '  printf "#!/bin/sh\\nexit 0\\n" > "$3/bin/radeontune-controller"\n'
        '  chmod +x "$3/bin/pip" "$3/bin/radeontune-controller"\n'
        'fi\n'
    ))
    env = os.environ | {
        "HOME": str(tmp_path), "XDG_DATA_HOME": str(data),
        "XDG_CONFIG_HOME": str(config), "PATH": f"{fake_bin}:/usr/bin:/bin",
        "PYTHON_BIN": str(fake_bin / "python-stub"), "FAKE_LOG": str(log),
        "FAKE_ENABLED": "1" if enabled else "0", "FAKE_ACTIVE": "1" if active else "0",
    }
    result = subprocess.run(["bash", str(USER_SCRIPT)], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert (user_units / "radeontune-controller.service").exists()
    assert "--user start radeontune-controller.service" not in log.read_text()
    assert "--user enable radeontune-controller.service" not in log.read_text()

    log.write_text("")
    result = subprocess.run(["bash", str(USER_SCRIPT)], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines()
    assert ("--user stop radeontune-controller.service" in calls) is active
    assert "--user daemon-reload" in calls
    assert ("--user start radeontune-controller.service" in calls) is active
    assert "--user enable radeontune-controller.service" not in calls
    assert "--user disable radeontune-controller.service" not in calls
    if active:
        assert calls.index("--user stop radeontune-controller.service") < calls.index("--user daemon-reload") < calls.index("--user start radeontune-controller.service")
    assert (user_units / "radeontune-controller.service").exists()

    log.write_text("")
    result = subprocess.run(["bash", str(USER_SCRIPT), "--uninstall"], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines()
    assert "--user stop radeontune-controller.service" in calls
    assert "--user disable radeontune-controller.service" in calls
    assert not (user_units / "radeontune-controller.service").exists()


# --------------------------------------------------------------------------
# Static / always-runnable checks
# --------------------------------------------------------------------------

def test_script_is_executable_and_passes_bash_n():
    assert SCRIPT.exists()
    assert os.access(SCRIPT, os.X_OK), "uninstaller must be executable"
    result = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_set_euo_pipefail_and_root_guard_present():
    source = SCRIPT.read_text()
    assert "set -euo pipefail" in source
    # The EUID guard is what refuses a non-root run (see the runtime test
    # below); EUID is a read-only bash variable, so we assert on the source
    # here as well.
    assert "EUID" in source
    assert "-ne 0" in source


def test_help_exits_zero_and_mentions_flags(tmp_path):
    tree = _make_tree(tmp_path)
    result = _run(tree, ["--help"], as_root=False)
    assert result.returncode == 0, result.stderr
    out = result.stdout
    for flag in ("--prefix", "--dry-run", "--keep-data", "--help"):
        assert flag in out, f"--help must document {flag}"
    # It should also document the overridable locations.
    for var in ("APP_PREFIX", "SYSTEMD_UNIT_DIR", "STATE_DIR",
                "RUNTIME_DIR", "DESKTOP_DIR", "ICON_DIR"):
        assert var in out, f"--help must document {var}"


def test_unknown_flag_is_rejected(tmp_path):
    tree = _make_tree(tmp_path)
    result = _run(tree, ["--nope"], as_root=False)
    assert result.returncode != 0
    assert "unknown argument" in (result.stdout + result.stderr).lower()


# --------------------------------------------------------------------------
# Refusal without root
# --------------------------------------------------------------------------

def test_running_without_root_is_refused(tmp_path):
    """Run as the real (unprivileged) user: the guard must fire before any
    action, leaving the fake tree untouched.

    We cannot fake root via a stubbed ``id``: the guard reads bash's EUID,
    a read-only builtin that always reflects the real uid. Instead we run
    for real as a non-root user and assert nothing happened.
    """
    tree = _make_tree(tmp_path, sudo_user="testuser",
                      group_line="tunerd:x:958:testuser")
    before = _snapshot(tree.base)
    result = _run(tree, [], as_root=False)
    assert result.returncode != 0
    assert "root" in (result.stdout + result.stderr).lower()
    assert _snapshot(tree.base) == before, "refused run must change nothing"
    assert _calls(tree) == "", "refused run must not invoke any tool"


# --------------------------------------------------------------------------
# Dry run
# --------------------------------------------------------------------------

@requires_root_sim
def test_dry_run_changes_nothing_and_prints_paths(tmp_path):
    tree = _make_tree(tmp_path, sudo_user="testuser",
                      group_line="tunerd:x:958:testuser")
    before = _snapshot(tree.base)
    result = _run(tree, ["--dry-run"], as_root=True)
    assert result.returncode == 0, result.stderr

    out = result.stdout
    for path in (tree.app_prefix, tree.unit_file, tree.desktop_file,
                 tree.icon_file, tree.state_dir, tree.runtime_dir):
        assert str(path) in out, f"dry run should mention {path}"

    assert _snapshot(tree.base) == before, "dry run must leave every file in place"
    # Not even the service may be stopped.
    assert _calls(tree) == "", "dry run must not invoke systemctl or any other tool"


# --------------------------------------------------------------------------
# Real removals (as simulated root)
# --------------------------------------------------------------------------

@requires_root_sim
def test_real_run_removes_expected_and_spares_unrelated(tmp_path):
    tree = _make_tree(tmp_path, sudo_user="testuser",
                      group_line="tunerd:x:958:testuser")
    result = _run(tree, [], as_root=True)
    assert result.returncode == 0, result.stderr

    # Removed: unit, app tree, runtime dir, desktop entry, icon, state dir.
    assert not tree.unit_file.exists()
    assert not tree.app_prefix.exists()
    assert not tree.runtime_dir.exists()
    assert not tree.desktop_file.exists()
    assert not tree.icon_file.exists()
    assert not tree.state_dir.exists()

    # Spared: unrelated files living in the same directories.
    assert tree.unrelated_unit.exists()
    assert tree.unrelated_desktop.exists()
    assert tree.unrelated_icon.exists()

    calls = _calls(tree)
    assert "systemctl stop tunerd.service" in calls
    assert "systemctl disable tunerd.service" in calls
    assert "systemctl daemon-reload" in calls
    assert "update-desktop-database" in calls
    assert "gtk-update-icon-cache" in calls
    assert "gpasswd -d testuser tunerd" in calls
    assert "groupdel tunerd" in calls
    # The script must never invoke sudo itself.
    assert "sudo" not in calls


@requires_root_sim
def test_keep_data_preserves_state_dir(tmp_path):
    tree = _make_tree(tmp_path, sudo_user="testuser",
                      group_line="tunerd:x:958:testuser,otheruser")
    result = _run(tree, ["--keep-data"], as_root=True)
    assert result.returncode == 0, result.stderr

    # State dir survives with its contents.
    assert tree.state_dir.is_dir()
    assert tree.state_file.exists()

    # Everything else is still removed.
    assert not tree.unit_file.exists()
    assert not tree.app_prefix.exists()
    assert not tree.runtime_dir.exists()
    assert not tree.desktop_file.exists()
    assert not tree.icon_file.exists()

    calls = _calls(tree)
    assert "gpasswd -d testuser tunerd" in calls
    # otheruser is still a member, so the group must NOT be deleted.
    assert "groupdel" not in calls


@requires_root_sim
def test_group_is_kept_when_other_members_remain(tmp_path):
    tree = _make_tree(tmp_path, sudo_user="testuser",
                      group_line="tunerd:x:958:alice,testuser,bob")
    result = _run(tree, [], as_root=True)
    assert result.returncode == 0, result.stderr
    calls = _calls(tree)
    assert "gpasswd -d testuser tunerd" in calls
    assert "groupdel" not in calls
    assert "alice" in result.stdout or "bob" in result.stdout


@requires_root_sim
def test_second_consecutive_run_is_a_noop(tmp_path):
    tree = _make_tree(tmp_path, sudo_user="testuser",
                      group_line="tunerd:x:958:testuser")
    first = _run(tree, [], as_root=True)
    assert first.returncode == 0, first.stderr
    after_first = _snapshot(tree.base)

    second = _run(tree, [], as_root=True)
    assert second.returncode == 0, second.stderr
    assert _snapshot(tree.base) == after_first, "second run must be a no-op"


@requires_root_sim
def test_dry_run_then_real_run_then_dry_run(tmp_path):
    """A dry run before and after a real run never mutates anything."""
    tree = _make_tree(tmp_path, sudo_user="testuser",
                      group_line="tunerd:x:958:testuser")
    before = _snapshot(tree.base)
    assert _run(tree, ["--dry-run"], as_root=True).returncode == 0
    assert _snapshot(tree.base) == before

    assert _run(tree, [], as_root=True).returncode == 0
    after = _snapshot(tree.base)

    assert _run(tree, ["--dry-run"], as_root=True).returncode == 0
    assert _snapshot(tree.base) == after


@requires_root_sim
def test_prefix_flag_overrides_app_prefix(tmp_path):
    tree = _make_tree(tmp_path, sudo_user="testuser", group_line="")
    alternative = tmp_path / "other-prefix"
    alternative.mkdir()
    (alternative / "marker").write_text("x\n")

    result = _run(tree, ["--prefix", str(alternative), "--dry-run"], as_root=True)
    assert result.returncode == 0, result.stderr
    assert str(alternative) in result.stdout
    # The env-derived prefix is untouched by the dry run, and the override
    # target is only mentioned (dry run changes nothing).
    assert tree.app_prefix.exists()
    assert alternative.exists()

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
import hashlib
import json
import pathlib
import shutil
import signal
import socketserver
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from tests.package_sandbox import SandboxRoot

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
dropin_present() { [[ -f "${FAKE_RUN_SYSTEMD_DIR}/${FAKE_LEGACY_UNIT}.d/${FAKE_DROPIN_NAME}" ]]; }
# Rendezvous hook for the interrupt tests: when the script reaches the call the
# test armed, park here until the test has delivered the signal to the whole
# process group. A real Ctrl-C reaches every process in the group, including
# this stub, so the interrupted window is deterministic instead of raced.
signal_at() {
    [[ "${FAKE_SIGNAL_AT:-}" == "$1" ]] || return 0
    printf '%s\n' "$1" > "${FAKE_SIGNAL_REACHED}"
    sleep "${FAKE_SIGNAL_HOLD:-20}"
}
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
    daemon-reload)
        # The reload that happens while the drop-in is installed is the one the
        # transaction does right after writing it.
        dropin_present && signal_at "daemon-reload --handover"
        exit 0
        ;;
    is-active)
        # Armed only once the transaction is underway (drop-in installed), so
        # the pre-transaction flag read can never be mistaken for the wait.
        dropin_present && signal_at "is-active ${unit} --handover"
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
    enable) signal_at "enable ${unit}"; touch "$(marker "${unit}" enabled)"; touch "$(marker "${unit}" present)" ;;
    disable) rm -f "$(marker "${unit}" enabled)" ;;
    *) : ;;
esac
exit 0
"""

READINESS_STUB = r"""#!/usr/bin/env bash
printf '%s\n' "readiness-probe: ran $*" >> "${FAKE_LOG}"
if [[ "${FAKE_SIGNAL_AT:-}" == "readiness-probe" ]]; then
    printf '%s\n' "readiness-probe" > "${FAKE_SIGNAL_REACHED}"
    sleep "${FAKE_SIGNAL_HOLD:-20}"
fi
if [[ -n "${FAKE_READINESS_SLEEP:-}" ]]; then
    printf '%s\n' "readiness-probe: waiting" >> "${FAKE_LOG}"
    sleep "${FAKE_READINESS_SLEEP}"
fi
if [[ "${FAKE_FAIL_REQUIRED_GPU:-0}" == "1" && " $* " == *" --require-gpu "* ]]; then
    exit 1
fi
exit "${FAKE_READINESS_EXIT:-0}"
"""

PYTHON_STUB = r"""#!/usr/bin/env bash
printf '%s\n' "python $*" >> "${FAKE_LOG}"
if [[ "${1:-}" == "-c" ]]; then
    printf '%s\n' "${FAKE_PYTHON_IDENTITY:-cpython 3.12 linux x86_64 glibc 2.28}"
    exit 0
fi
if [[ "${1:-}" == "-m" && "${2:-}" == "venv" && -n "${3:-}" ]]; then
    mkdir -p "${3}/bin"
    cat > "${3}/bin/python" <<'PYTHON'
#!/usr/bin/env bash
printf '%s\n' "venv-python $*" >> "${FAKE_LOG}"
if [[ "${1:-}" == "-m" && "${2:-}" == "daemon.handover" && "${3:-}" == "create" ]]; then
    printf '%s\n' "${FAKE_HANDOVER_TRANSACTION}"
fi
exit 0
PYTHON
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
    signal_at: str = "",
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
    signal_marker = tmp_path / "interrupt-rendezvous"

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
    (device_dir / "vendor").write_text("0x1002\n")
    (device_dir / "class").write_text("0x030000\n")
    legacy_state = base / "run" / "r9700-tunerd" / "state"
    legacy_state.parent.mkdir(parents=True, exist_ok=True)
    legacy_state.write_text(f"pci={GPU}\n")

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
        "LEGACY_PYTHON_TUNERD": "1",  # explicit opt-in required by install-linux.sh (ship-path decision 2026-10-01)
        "SYSTEMCTL": str(bin_dir / "systemctl"),
        "SYSTEMD_UNIT_DIR": str(unit_dir),
        "RUN_SYSTEMD_DIR": str(runtime_dir),
        "STATE_DIR": str(state_dir),
        "DESKTOP_DIR": str(desktop_dir),
        "ICON_DIR": str(icon_dir),
        "SYSFS_ROOT": str(sysfs_root),
        "LEGACY_STATE_PATH": str(legacy_state),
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
        "FAKE_HANDOVER_TRANSACTION": "11111111-1111-1111-1111-111111111111",
    }
    if readiness_sleep:
        env["FAKE_READINESS_SLEEP"] = readiness_sleep
    env["FAKE_SIGNAL_REACHED"] = str(signal_marker)
    env["FAKE_SIGNAL_HOLD"] = "20"
    if signal_at:
        env["FAKE_SIGNAL_AT"] = signal_at

    return SimpleNamespace(
        base=base,
        env=env,
        log=log,
        fail_file=fail_file,
        signal_marker=signal_marker,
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
        [*prefix, "bash", str(SCRIPT), "--source-dev", "--prefix", str(tree.app_prefix), *args],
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


def _state(tree: SimpleNamespace) -> dict[str, object]:
    """The observable transaction state: the hold, both units, the drop-in."""
    return {
        "control": _control(tree),
        "legacy_active": (tree.systemd_state / f"{LEGACY_UNIT}.active").exists(),
        "legacy_enabled": (tree.systemd_state / f"{LEGACY_UNIT}.enabled").exists(),
        "new_active": (tree.systemd_state / f"{NEW_UNIT}.active").exists(),
        "new_enabled": (tree.systemd_state / f"{NEW_UNIT}.enabled").exists(),
        "dropin": tree.dropin.exists(),
    }


def _run_until_interrupt(
    tree: SimpleNamespace, sig: int
) -> tuple[subprocess.Popen, str, dict[str, object]]:
    """Run the handover in its own process group, wait until the installer
    reaches the call this tree armed (`signal_at`), then deliver `sig` to the
    whole group: what Ctrl-C does in the operator's terminal, and what a
    dropped SSH session does to every process it started.

    Deliberately `start_new_session=True` + `os.killpg`, never
    `Popen.send_signal`: the interrupt has to reach the shell *and* the stub it
    is waiting for, like the real thing. Returns (process, output, state
    captured just before the signal).
    """
    prefix = list(FAKE_ROOT_PREFIX) if FAKE_ROOT_PREFIX else []
    proc = subprocess.Popen(
        [*prefix, "bash", str(SCRIPT), "--source-dev", "--prefix", str(tree.app_prefix), "--handover-legacy"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=tree.env,
        start_new_session=True,
    )
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline and not tree.signal_marker.exists():
        if proc.poll() is not None:
            raise AssertionError(f"installer exited early ({proc.returncode}):\n{_calls(tree)}")
        time.sleep(0.02)
    assert tree.signal_marker.exists(), f"installer never reached the interrupt window:\n{_calls(tree)}"
    before = _state(tree)
    os.killpg(os.getpgid(proc.pid), sig)
    try:
        output, _ = proc.communicate(timeout=90)
    except subprocess.TimeoutExpired:
        proc.kill()
        output, _ = proc.communicate()
    return proc, output, before


def _assert_failed_closed(tree: SimpleNamespace, proc: subprocess.Popen | subprocess.CompletedProcess, output: str) -> None:
    """The contract every interrupted handover must satisfy (docs/SAFETY.md S8):
    non-zero exit, no success claim, the rollback reported, the hold intact,
    the legacy guard running again with its enablement untouched, the
    replacement stopped, and the drop-in gone."""
    assert proc.returncode != 0, output
    assert "handover complete" not in output, output
    assert "handover aborted" in output or "handover did not complete" in output, output
    assert "fail-closed rollback" in output, output

    assert _control(tree) == "on", output
    assert (tree.systemd_state / f"{LEGACY_UNIT}.active").exists(), output
    assert (tree.systemd_state / f"{LEGACY_UNIT}.enabled").exists(), output
    assert f"systemctl start {LEGACY_UNIT}" in _calls(tree), _calls(tree)
    assert not (tree.systemd_state / f"{NEW_UNIT}.active").exists(), output
    assert f"systemctl stop {NEW_UNIT}" in _calls(tree), _calls(tree)
    assert not tree.dropin.exists(), _calls(tree)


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


def test_default_system_install_requires_release_stage(tmp_path):
    tree = _make_tree(tmp_path)
    result = subprocess.run(
        ["bash", str(SCRIPT), "--prefix", str(tree.app_prefix)],
        capture_output=True, text=True, env=tree.env,
    )
    assert result.returncode != 0
    assert "requires --release-stage and --version" in result.stderr
    assert not tree.app_prefix.exists()


@requires_root_sim
@pytest.mark.parametrize("identity", [
    "cpython 3.13 linux x86_64 glibc 2.28",
    "cpython 3.12 linux x86_64 glibc 2.27",
    "pypy 3.12 linux x86_64 glibc 2.28",
    "cpython 3.12 linux aarch64 glibc 2.28",
])
def test_release_install_refuses_wrong_python_before_service_action(tmp_path, identity):
    tree = _make_tree(tmp_path, legacy_active=True, legacy_present=True)
    tree.env["FAKE_PYTHON_IDENTITY"] = identity
    tree.env["SANDBOX_ROOT"] = str(tmp_path)
    result = subprocess.run(
        [*FAKE_ROOT_PREFIX, "bash", str(SCRIPT), "--prefix", str(tree.app_prefix),
         "--release-stage", str(tmp_path / "missing-stage"), "--version", "1.0.0",
         "--handover-legacy"],
        capture_output=True, text=True, env=tree.env,
    )
    assert result.returncode != 0
    assert "CPython 3.12" in result.stderr
    assert "systemctl" not in _calls(tree)
    assert (tree.systemd_state / f"{LEGACY_UNIT}.active").exists()


@requires_root_sim
def test_release_install_refuses_untrusted_explicit_python_before_execution(tmp_path):
    tree = _make_tree(tmp_path, legacy_active=True, legacy_present=True)
    result = subprocess.run(
        [*FAKE_ROOT_PREFIX, "bash", str(SCRIPT), "--prefix", str(tree.app_prefix),
         "--release-stage", str(tmp_path / "missing-stage"), "--version", "1.0.0",
         "--handover-legacy"],
        capture_output=True, text=True, env=tree.env,
    )
    assert result.returncode != 0
    assert "Untrusted PYTHON_BIN" in result.stderr
    assert "python -c" not in _calls(tree)
    assert "systemctl" not in _calls(tree)
    assert (tree.systemd_state / f"{LEGACY_UNIT}.active").exists()


@requires_root_sim
def test_release_install_refuses_untrusted_coordinator_python_before_service_action(tmp_path):
    tree = _make_tree(tmp_path, legacy_active=True, legacy_present=True)
    trusted_test_python = tree.base / "bin" / "fake-python"
    trusted_test_python.parent.mkdir(parents=True)
    shutil.copy2(tmp_path / "fake-bin" / "fake-python", trusted_test_python)
    tree.env.update({
        "SANDBOX_ROOT": str(tree.base),
        "PYTHON_BIN": str(trusted_test_python),
        "COORDINATOR_PYTHON": str(tmp_path / "fake-bin" / "fake-python"),
        "TUNERD_SOCKET": str(tree.base / "run" / "tunerd.sock"),
    })
    result = subprocess.run(
        [*FAKE_ROOT_PREFIX, "bash", str(SCRIPT), "--prefix", str(tree.app_prefix),
         "--release-stage", str(tmp_path / "missing-stage"), "--version", "1.0.0",
         "--handover-legacy"],
        capture_output=True, text=True, env=tree.env,
    )
    assert result.returncode != 0
    assert "Untrusted COORDINATOR_PYTHON" in result.stderr
    assert "systemctl" not in _calls(tree)
    assert (tree.systemd_state / f"{LEGACY_UNIT}.active").exists()


@requires_root_sim
def test_release_verifier_override_rejects_broad_sandbox_root(tmp_path):
    tree = _make_tree(tmp_path, legacy_active=True, legacy_present=True)
    tree.env["SANDBOX_ROOT"] = "/"
    tree.env["RELEASE_VERIFY_CMD"] = str(tmp_path / "fake-bin" / "readiness-probe")
    result = subprocess.run(
        [*FAKE_ROOT_PREFIX, "bash", str(SCRIPT), "--prefix", str(tree.app_prefix),
         "--release-stage", str(tmp_path / "missing-stage"), "--version", "1.0.0",
         "--handover-legacy"],
        capture_output=True, text=True, env=tree.env,
    )
    assert result.returncode != 0
    assert "isolated test root" in result.stderr
    assert "systemctl" not in _calls(tree)


@requires_root_sim
def test_release_install_does_not_execute_untrusted_uv_fallback(tmp_path):
    tree = _make_tree(tmp_path, legacy_active=True, legacy_present=True)
    tree.env.pop("PYTHON_BIN")
    fake_uv = tmp_path / "fake-bin" / "uv"
    _write_stub(fake_uv.parent, fake_uv.name, "#!/bin/sh\necho invoked >> \"$FAKE_LOG\"\nexit 1\n")
    result = subprocess.run(
        [*FAKE_ROOT_PREFIX, "bash", str(SCRIPT), "--prefix", str(tree.app_prefix),
         "--release-stage", str(tmp_path / "missing-stage"), "--version", "1.0.0",
         "--handover-legacy"],
        capture_output=True, text=True, env=tree.env,
    )
    assert result.returncode != 0
    assert "No trusted system CPython 3.12" in result.stderr
    assert "invoked" not in _calls(tree)
    assert "systemctl" not in _calls(tree)


@requires_root_sim
def test_release_stage_install_upgrade_and_failed_health_restore(tmp_path):
    tree = _make_tree(tmp_path, legacy_active=True, legacy_enabled=True, legacy_present=True)
    sandbox = SandboxRoot(tmp_path)
    verifier = sandbox.write_text("fake-system/bin/release-verifier", "#!/bin/sh\nexit 0\n")
    verifier.chmod(0o755)
    coordinator_python = sandbox.path("fake-system/bin/coordinator-python")
    shutil.copy2("/usr/bin/python3", coordinator_python)
    coordinator_python.chmod(0o755)

    class HelloHandler(socketserver.StreamRequestHandler):
        def handle(self):
            request = json.loads(self.rfile.readline())
            if request.get("method") != "hello":
                return
            if not (tree.systemd_state / f"{NEW_UNIT}.active").exists():
                return
            target = os.readlink(tree.app_prefix / "current")
            if target.endswith("1.2.0"):
                self.wfile.write(b'{"jsonrpc":"2.0","id":1,"error":{"code":-1}}\n')
            else:
                self.wfile.write(b'{"jsonrpc":"2.0","id":1,"result":{"version":"1.0.0"}}\n')

    class HelloServer(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

    server = HelloServer(tree.env["TUNERD_SOCKET"], HelloHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def stage(version):
        release = sandbox.mkdir(f"incoming/{version}")
        files = {
            "run.py": f"# {version}\n",
            "requirements.lock": "setuptools==1.0 --hash=sha256:" + "0" * 64 + "\n",
            "pyproject.toml": f"[project]\nname = 'radeontune'\nversion = '{version}'\n",
        }
        for name in (
            "packaging/install-linux.sh",
            "packaging/release/coordinator.py",
            "packaging/tunerd.service",
            "packaging/radeontune.svg",
            "packaging/io.github.radeontune.RadeonTune.desktop",
            "tools/verify_release.py",
        ):
            files[name] = (REPO_ROOT / name).read_text()
        files["packaging/tunerd.service"] += f"\n# staged-version: {version}\n"
        files["packaging/radeontune.svg"] += f"\n<!-- staged-version: {version} -->\n"
        files["packaging/io.github.radeontune.RadeonTune.desktop"] += f"\n# staged-version: {version}\n"
        hashes = {}
        for name, contents in files.items():
            sandbox.write_text(f"incoming/{version}/{name}", contents)
            hashes[name] = hashlib.sha256(contents.encode()).hexdigest()
        sandbox.write_text(f"incoming/{version}/build-manifest.json", json.dumps({
            "version": version, "artifacts": hashes,
        }))
        return release

    def install(version, *, handover=False, full_verify=False, mismatched_checkout=False):
        env = dict(tree.env, SANDBOX_ROOT=str(sandbox.root), COORDINATOR_PYTHON=str(coordinator_python))
        if not full_verify:
            env["RELEASE_VERIFY_CMD"] = str(verifier)
        release = stage(version)
        if mismatched_checkout:
            tool_path = release / "tools/verify_release.py"
            tool_path.write_text(tool_path.read_text() + "\n# differs from caller\n")
            manifest_path = release / "build-manifest.json"
            manifest = json.loads(manifest_path.read_text())
            manifest["artifacts"]["tools/verify_release.py"] = hashlib.sha256(tool_path.read_bytes()).hexdigest()
            manifest_path.write_text(json.dumps(manifest))
        options = ["--handover-legacy"] if handover else []
        return subprocess.run(
            [*FAKE_ROOT_PREFIX, "bash", str(SCRIPT), "--prefix", str(tree.app_prefix),
             "--release-stage", str(release), "--version", version, *options],
            env=env, text=True, capture_output=True, timeout=20,
        )

    try:
        mismatch = install("1.0.0", handover=True, mismatched_checkout=True)
        assert mismatch.returncode != 0
        assert "release stage differs from trusted installer checkout: tools/verify_release.py" in mismatch.stderr
        assert not (tree.app_prefix / "releases/1.0.0").exists()
        assert f"systemctl stop {LEGACY_UNIT}" not in _calls(tree)
        forged = install("1.0.0", handover=True, full_verify=True)
        assert forged.returncode != 0
        assert "FAIL:" in forged.stdout
        assert not (tree.app_prefix / "releases/1.0.0").exists()
        assert f"systemctl stop {LEGACY_UNIT}" not in _calls(tree)
        fake_bin = tmp_path / "fake-bin"
        _write_stub(fake_bin, "getent", "#!/bin/sh\nexit 1\n")
        _write_stub(fake_bin, "groupadd", "#!/bin/sh\nexit 1\n")
        group_failed = install("1.0.0", handover=True)
        assert group_failed.returncode != 0
        assert not (tree.app_prefix / "releases/1.0.0").exists()
        assert not (tree.app_prefix / "current").exists()
        assert (tree.systemd_state / f"{LEGACY_UNIT}.active").exists()
        assert f"systemctl stop {LEGACY_UNIT}" not in _calls(tree)
        _write_stub(fake_bin, "getent", SIMPLE_STUB)
        _write_stub(fake_bin, "groupadd", SIMPLE_STUB)
        tree.env["FAKE_FAIL_REQUIRED_GPU"] = "1"
        rejected = install("1.0.0", handover=True)
        assert rejected.returncode != 0
        assert not (tree.app_prefix / "current").exists()
        assert not (tree.app_prefix / "releases/1.0.0").exists()
        assert (tree.systemd_state / f"{LEGACY_UNIT}.active").exists(), (rejected.stdout, rejected.stderr, _calls(tree))
        assert not (tree.systemd_state / f"{NEW_UNIT}.enabled").exists()
        assert not (tree.unit_dir / NEW_UNIT).exists()
        assert not (pathlib.Path(tree.env["ICON_DIR"]) / "io.github.radeontune.RadeonTune.svg").exists()
        assert not (pathlib.Path(tree.env["DESKTOP_DIR"]) / "io.github.radeontune.RadeonTune.desktop").exists()
        assert not tree.dropin.exists()
        assert _control(tree) == "on"
        tree.env.pop("FAKE_FAIL_REQUIRED_GPU")
        tree.fail_file.write_text(f"disable {LEGACY_UNIT}\n")
        disable_failed = install("1.0.0", handover=True)
        assert disable_failed.returncode != 0
        assert not (tree.app_prefix / "current").exists()
        assert not (tree.app_prefix / "releases/1.0.0").exists()
        assert (tree.systemd_state / f"{LEGACY_UNIT}.active").exists()
        assert (tree.systemd_state / f"{LEGACY_UNIT}.enabled").exists()
        assert not (tree.systemd_state / f"{NEW_UNIT}.active").exists()
        assert not (tree.systemd_state / f"{NEW_UNIT}.enabled").exists()
        assert not tree.dropin.exists()
        assert _control(tree) == "on"
        tree.fail_file.write_text("")
        first = install("1.0.0", handover=True)
        assert first.returncode == 0, first.stderr
        assert os.readlink(tree.app_prefix / "current") == "releases/1.0.0"
        assert f"{tree.app_prefix}/current/venv/bin/python" in (tree.unit_dir / NEW_UNIT).read_text()
        assert "# staged-version: 1.0.0" in (tree.unit_dir / NEW_UNIT).read_text()
        assert "<!-- staged-version: 1.0.0 -->" in (pathlib.Path(tree.env["ICON_DIR"]) / "io.github.radeontune.RadeonTune.svg").read_text()
        assert "# staged-version: 1.0.0" in (pathlib.Path(tree.env["DESKTOP_DIR"]) / "io.github.radeontune.RadeonTune.desktop").read_text()
        assert not (tree.systemd_state / f"{LEGACY_UNIT}.active").exists()
        assert not (tree.systemd_state / f"{LEGACY_UNIT}.enabled").exists()
        assert _control(tree) == "on"
        icon_dir = pathlib.Path(tree.env["ICON_DIR"])
        desktop_dir = pathlib.Path(tree.env["DESKTOP_DIR"])
        icon_path = icon_dir / "io.github.radeontune.RadeonTune.svg"
        desktop_path = desktop_dir / "io.github.radeontune.RadeonTune.desktop"
        previous_icon = icon_path.read_bytes()
        previous_desktop = desktop_path.read_bytes()
        _write_stub(fake_bin, "sed", '#!/usr/bin/env bash\nif [[ "$*" == *".desktop"* ]]; then exit 1; fi\nexec /usr/bin/sed "$@"\n')
        desktop_failed = install("1.4.0")
        assert desktop_failed.returncode != 0
        assert os.readlink(tree.app_prefix / "current") == "releases/1.0.0"
        assert icon_path.read_bytes() == previous_icon
        assert desktop_path.read_bytes() == previous_desktop
        assert not (tree.app_prefix / "releases/1.4.0").exists()
        assert (tree.systemd_state / f"{NEW_UNIT}.active").exists()
        (fake_bin / "sed").unlink()
        shutil.rmtree(icon_dir)
        icon_dir.write_text("blocks icon installation")
        asset_failed = install("1.3.0")
        assert asset_failed.returncode != 0
        assert os.readlink(tree.app_prefix / "current") == "releases/1.0.0"
        assert not (tree.app_prefix / "releases/1.3.0").exists()
        assert (tree.systemd_state / f"{NEW_UNIT}.active").exists()
        icon_dir.unlink()
        icon_dir.mkdir(parents=True)
        second = install("1.1.0")
        assert second.returncode == 0, second.stderr
        assert os.readlink(tree.app_prefix / "current") == "releases/1.1.0"
        failed = install("1.2.0")
        assert failed.returncode != 0
        assert os.readlink(tree.app_prefix / "current") == "releases/1.1.0"
        assert (tree.systemd_state / f"{NEW_UNIT}.active").exists()
        assert "staged-version: 1.1.0" in icon_path.read_text()
        assert "staged-version: 1.1.0" in desktop_path.read_text()
        receipt = json.loads((tree.app_prefix / "last-receipt.json").read_text())
        assert receipt["status"] == "installed"
        assert receipt["version"] == "1.1.0"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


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


@requires_root_sim
@pytest.mark.parametrize(
    "evidence",
    (
        "missing-state",
        "malformed-pci",
        "ambiguous-pci",
        "missing-device",
        "wrong-vendor",
        "non-display-class",
        "missing-control",
        "unreadable-control",
    ),
)
def test_handover_rejects_invalid_legacy_gpu_evidence_before_stopping_or_starting(tmp_path, evidence):
    """Changing validation to accept an imprecise legacy identity must not
    reach either hardware writer: the legacy process stays up and tunerd is
    never started."""
    tree = _make_tree(tmp_path, legacy_active=True, legacy_enabled=True, legacy_present=True)
    device = tree.sysfs_root / "bus" / "pci" / "devices" / GPU
    state_path = pathlib.Path(tree.env["LEGACY_STATE_PATH"])
    if evidence == "missing-state":
        state_path.unlink()
    elif evidence == "malformed-pci":
        state_path.write_text("pci=not-a-pci-id\n")
    elif evidence == "ambiguous-pci":
        state_path.write_text(f"pci={GPU} pci=0000:c8:00.0\n")
    elif evidence == "missing-device":
        shutil.rmtree(device)
    elif evidence == "wrong-vendor":
        (device / "vendor").write_text("0x10de\n")
    elif evidence == "non-display-class":
        (device / "class").write_text("0x020000\n")
    elif evidence == "missing-control":
        (device / "power" / "control").unlink()
    elif evidence == "unreadable-control":
        (device / "power" / "control").unlink()
        (device / "power" / "control").mkdir()

    result = _run(tree, ["--handover-legacy"], as_root=True)

    assert result.returncode != 0
    assert (tree.systemd_state / f"{LEGACY_UNIT}.active").exists()
    calls = _calls(tree)
    assert f"systemctl stop {LEGACY_UNIT}" not in calls
    assert f"systemctl start {NEW_UNIT}" not in calls
    assert f"systemctl restart {NEW_UNIT}" not in calls


@requires_root_sim
def test_preflight_abort_does_not_revoke_a_prior_handover_transaction(tmp_path):
    tree = _make_tree(tmp_path, legacy_active=True, legacy_enabled=True, legacy_present=True)
    pathlib.Path(tree.env["LEGACY_STATE_PATH"]).write_text("pci=invalid\n")
    (tree.state_dir / "state.json").write_text(
        '{"handover":{"version":1,"id":"prior","holds":{"0000:c7:00.0":"pending"}},"pm_hold":{}}\n'
    )
    result = _run(tree, ["--handover-legacy"], as_root=True)
    assert result.returncode != 0
    assert "daemon.handover revoke" not in _calls(tree)
    assert '"id":"prior"' in (tree.state_dir / "state.json").read_text()


@requires_root_sim
def test_handover_transfers_only_the_exact_legacy_amd_display_gpu(tmp_path):
    """An unrelated AMD device or operator pin must not become part of a
    legacy transaction merely because it is also held awake."""
    tree = _make_tree(tmp_path, legacy_active=True, legacy_enabled=True, legacy_present=True)
    other = "0000:c8:00.0"
    other_device = tree.sysfs_root / "bus" / "pci" / "devices" / other
    (other_device / "power").mkdir(parents=True)
    (other_device / "power" / "control").write_text("on\n")
    (other_device / "vendor").write_text("0x1002\n")
    (other_device / "class").write_text("0x020000\n")  # AMD, but not display

    result = _run(tree, ["--handover-legacy"], as_root=True)

    assert result.returncode == 0, (result.stdout, result.stderr)
    calls = _calls(tree)
    assert f"--gpu {GPU}" in calls
    assert f"--require-gpu {GPU}" in calls
    assert other not in calls
    assert (other_device / "power" / "control").read_text().strip() == "on"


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
def test_failed_legacy_disable_aborts_and_restores_single_owner(tmp_path):
    tree = _make_tree(tmp_path, legacy_active=True, legacy_enabled=True, legacy_present=True)
    tree.fail_file.write_text(f"disable {LEGACY_UNIT}\n")

    result = _run(tree, ["--handover-legacy"], as_root=True)

    _assert_failed_closed(tree, result, result.stdout + result.stderr)
    assert not (tree.systemd_state / f"{NEW_UNIT}.enabled").exists()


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
    replacement_stop = _order(calls, f"systemctl stop {NEW_UNIT}")
    assert replacement_stop < legacy_restart, "rollback must stop replacement before restoring legacy writer"
    assert legacy_restart > _order(calls, f"systemctl stop {LEGACY_UNIT}")
    # The replacement is stopped again, so it cannot crash-loop next to the
    # restored legacy daemon.
    assert f"systemctl stop {NEW_UNIT}" in calls
    assert "daemon.handover revoke" in calls
    assert "--transaction 11111111-1111-1111-1111-111111111111" in calls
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
        [*prefix, "bash", str(SCRIPT), "--source-dev", "--prefix", str(tree.app_prefix), "--handover-legacy"],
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
# Process-group interrupts: a real Ctrl-C, and a terminal that goes away
# ---------------------------------------------------------------------------
# The single-process test above covers a deploy that is signalled directly.
# These cover what an operator actually does - Ctrl-C in the terminal that runs
# the installer, or closing that terminal / losing the SSH session - where the
# signal goes to the *whole process group* and lands on whatever command is
# running at that moment, not just inside a wait loop.


@requires_root_sim
def test_group_sigint_on_the_enable_rolls_back(tmp_path):
    """Ctrl-C landing on the top-level `systemctl enable tunerd.service`: the
    legacy daemon is already stopped and the drop-in installed, so this is the
    window that used to strand the host (rc=130 and no rollback at all)."""
    tree = _make_tree(
        tmp_path,
        legacy_active=True,
        legacy_enabled=True,
        legacy_present=True,
        signal_at=f"enable {NEW_UNIT}",
    )
    proc, output, before = _run_until_interrupt(tree, signal.SIGINT)

    # The signal landed exactly on the hazardous window: legacy down, drop-in
    # in place, replacement not yet started.
    assert before == {
        "control": "on",
        "legacy_active": False,
        "legacy_enabled": True,
        "new_active": False,
        "new_enabled": False,
        "dropin": True,
    }, before

    _assert_failed_closed(tree, proc, output)

    # Ordering inside the rollback: the legacy daemon is stopped *before* the
    # interrupt, restarted after it, and the drop-in is only removed after that
    # restart was verified.
    calls = _calls(tree)
    legacy_stop = _order(calls, f"systemctl stop {LEGACY_UNIT}")
    legacy_restart = _order(calls, f"systemctl start {LEGACY_UNIT}")
    legacy_verified = _order(calls, f"systemctl is-active --quiet {LEGACY_UNIT}", legacy_restart)
    dropin_reload = _order(calls, "systemctl daemon-reload", legacy_restart + 1)
    assert legacy_stop < legacy_restart < legacy_verified < dropin_reload


@requires_root_sim
def test_group_sigint_on_the_dropin_reload_rolls_back(tmp_path):
    """Ctrl-C on the `systemctl daemon-reload` that installs the temporary
    drop-in. The file was written but never reloaded, and the legacy daemon has
    not been touched yet: the run must still clean up its half-written state."""
    tree = _make_tree(
        tmp_path,
        legacy_active=True,
        legacy_enabled=True,
        legacy_present=True,
        signal_at="daemon-reload --handover",
    )
    proc, output, before = _run_until_interrupt(tree, signal.SIGINT)

    # The signal landed with the drop-in on disk and the legacy daemon still
    # running: nothing hazardous had happened yet, but the transaction owns the
    # drop-in now and must not leave it behind.
    assert before["dropin"] is True, before
    assert before["legacy_active"] is True, before
    assert before["control"] == "on", before

    _assert_failed_closed(tree, proc, output)
    assert f"systemctl stop {LEGACY_UNIT}" not in _calls(tree), _calls(tree)


@requires_root_sim
def test_sighup_during_the_active_wait_rolls_back(tmp_path):
    """A terminal that goes away (SIGHUP) while the installer waits for tunerd
    to become active. SIGHUP used to kill the script outright (rc=-1) with the
    legacy daemon stopped, the replacement not started, and the drop-in
    stranded in /run/systemd/system."""
    tree = _make_tree(
        tmp_path,
        legacy_active=True,
        legacy_enabled=True,
        legacy_present=True,
        signal_at=f"is-active {NEW_UNIT} --handover",
    )
    proc, output, before = _run_until_interrupt(tree, signal.SIGHUP)

    # The window: the legacy daemon is down and the replacement is already
    # started (service health is exactly what the installer was waiting for).
    assert before["legacy_active"] is False, before
    assert before["new_active"] is True, before

    _assert_failed_closed(tree, proc, output)


@requires_root_sim
def test_sighup_during_the_readiness_wait_rolls_back(tmp_path):
    """The same session loss while the installer waits for the new daemon's
    eviction-guard readiness - the last gate before the legacy unit is retired,
    and a window SIGHUP was not trapped in at all."""
    tree = _make_tree(
        tmp_path,
        legacy_active=True,
        legacy_enabled=True,
        legacy_present=True,
        signal_at="readiness-probe",
    )
    proc, output, before = _run_until_interrupt(tree, signal.SIGHUP)

    assert before["new_active"] is True, before

    _assert_failed_closed(tree, proc, output)


@requires_root_sim
def test_a_failed_enable_rolls_back_from_the_exit_path(tmp_path):
    """The non-signal half of the same defect: before this, a top-level command
    failing outside any `if` (here the `enable`) left through `set -e` with no
    rollback at all. The exit trap is what covers it now - asserted by the
    'did not complete' wording, which only the exit handler prints."""
    tree = _make_tree(tmp_path, legacy_active=True, legacy_enabled=True, legacy_present=True)
    tree.fail_file.write_text(f"enable {NEW_UNIT}\n")
    result = _run(tree, ["--handover-legacy"], as_root=True)

    output = result.stdout + result.stderr
    assert "handover did not complete" in output, output
    _assert_failed_closed(tree, result, result.stdout + result.stderr)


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

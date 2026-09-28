# Windows Beta Repair Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the invalid console-process service registration with a real SCM host, prove named-pipe lifecycle, provide transactional install/upgrade/uninstall, and present unsupported ADLX capabilities honestly while retaining beta status.

**Architecture:** A platform-neutral service lifecycle core is unit-tested everywhere; a pywin32 `ServiceFramework` adapter reports SCM states and owns one tunerd event loop on Windows. A documented named-pipe transport has no undiscoverable TCP fallback. Windows packaging uses versioned directories/current junction and rolls back on service/IPC health failure.

**Tech Stack:** Python 3.12+, pywin32 on Windows, asyncio, PowerShell, pytest, GitHub Actions Windows runner

**Spec:** `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md`

## Global Constraints

- Windows remains beta until real Windows and AMD-hardware evidence exists.
- The SCM process must report `StartPending`, `Running`, `StopPending`, `Stopped`, and failure correctly.
- Production IPC is `\\.\pipe\tunerd`; no silent ephemeral-TCP fallback is allowed.
- Unsupported ADLX features stay visible with a reason.
- Installer/uninstaller modify only owned service, release, shortcut, and state paths.

## Review Focus

- Service startup failure before IPC readiness must become an SCM failure, not a stuck Starting state.
- Stop during an active subscription must close connections and the event loop cleanly.
- Named-pipe access must be restricted to Administrators and the intended RadeonTune users, not Everyone.
- Failed upgrade must restore the previous junction and service binary before reporting completion.
- Missing ADLX DLL and unsupported tuning ranges must not disable unrelated telemetry or imply zero capability.

---

### Task 1: Add a real SCM-compatible service host

**Files:**
- Create: `daemon/service_lifecycle.py`
- Create: `daemon/windows_service.py`
- Modify: `pyproject.toml`
- Create: `tests/test_service_lifecycle.py`
- Create: `tests/test_windows_service.py`

**Interfaces:**
- Consumes: `daemon.tunerd` startup/shutdown callable and SCM stop signal.
- Produces: `ServiceLifecycle.run()`, `.request_stop()`, `ServiceReporter`, and pywin32 `TunerDService(win32serviceutil.ServiceFramework)`.

- [x] **Step 1: Write platform-neutral lifecycle tests**

```python
def test_service_reports_pending_running_and_stopped(lifecycle, reporter):
    lifecycle.start_for_test()
    assert reporter.states[:2] == ["start-pending", "running"]
    lifecycle.request_stop()
    lifecycle.join()
    assert reporter.states[-2:] == ["stop-pending", "stopped"]


def test_start_exception_reports_failure(lifecycle, reporter):
    lifecycle.daemon.raise_on_start(RuntimeError("IPC failed"))
    assert lifecycle.run() == 1
    assert reporter.failure == "IPC failed"
    assert reporter.states[-1] == "stopped"
```

- [x] **Step 2: Implement one-loop lifecycle core**

The core starts a new event loop, awaits daemon readiness before `running`, sets a thread-safe stop event from SCM, awaits daemon shutdown, cancels remaining tasks, closes the loop, and reports the original exception/failure code.

- [x] **Step 3: Add the pywin32 host**

```python
class TunerDService(win32serviceutil.ServiceFramework):
    _svc_name_ = "tunerd"
    _svc_display_name_ = "tunerD (RadeonTune GPU daemon)"

    def SvcStop(self) -> None:
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        self._lifecycle.request_stop()

    def SvcDoRun(self) -> None:
        exit_code = self._lifecycle.run()
        if exit_code:
            raise RuntimeError(self._lifecycle.failure_reason)
```

Add `pywin32` as a Windows-only dependency marker. `python -m daemon.windows_service install|update|remove|start|stop` delegates to `HandleCommandLine`.

- [x] **Step 4: Run and commit**

```bash
.venv/bin/python -m pytest -q tests/test_service_lifecycle.py tests/test_windows_service.py tests/test_daemon_ipc.py
git add daemon/service_lifecycle.py daemon/windows_service.py pyproject.toml tests/test_service_lifecycle.py tests/test_windows_service.py
git commit -m "feat: host tunerd as a real Windows service"
```

### Task 2: Implement and verify the named-pipe transport

**Files:**
- Create: `shared/jsonline_transport.py`
- Create: `daemon/windows_pipe.py`
- Create: `client/windows_pipe.py`
- Modify: `daemon/ipc_server.py`
- Modify: `client/ipc_client.py`
- Create: `tests/test_jsonline_transport.py`
- Create: `tests/test_windows_pipe_integration.py`
- Modify: `.github/workflows/verify.yml`

**Interfaces:**
- Consumes: newline-delimited JSON-RPC bytes and `\\.\pipe\tunerd`.
- Produces: `JsonLineReader`, `JsonLineWriter`, `WindowsPipeServer.start()/stop()`, `open_windows_pipe(path)`, and explicit `WindowsPipeUnavailable`.

- [x] **Step 1: Write framing/lifecycle tests**

```python
def test_jsonline_reader_preserves_partial_frames():
    reader = JsonLineReader()
    assert reader.feed(b'{"id":1') == []
    assert reader.feed(b'}\n{"id":2}\n') == [b'{"id":1}', b'{"id":2}']


@pytest.mark.skipif(sys.platform != "win32", reason="real named-pipe proof requires Windows")
async def test_service_pipe_hello_stop_and_reconnect(pipe_service):
    client = AsyncIpcClient(r"\\.\pipe\tunerd")
    info = await client.connect()
    assert info.name == "tunerd"
    await pipe_service.stop()
    await assert_connection_closes(client)
    await pipe_service.start()
    assert (await client.connect()).name == "tunerd"
```

- [x] **Step 2: Implement secured pipe creation**

Create the pipe with an explicit security descriptor granting full access to LocalSystem/Administrators and read/write to the configured RadeonTune group. The server accepts multiple clients, converts complete lines to the existing dispatch path, and closes all handles on stop. The client performs bounded connect/retry and exposes the same reader/writer contract as Unix IPC.

- [x] **Step 3: Remove the ephemeral TCP fallback**

If named-pipe APIs or pywin32 are unavailable, daemon startup and client connection fail with `WindowsPipeUnavailable` and repair guidance. Update `docs/PROTOCOL.md` to describe the one transport and DACL.

- [x] **Step 4: Add the Windows CI job and commit**

```bash
.venv/bin/python -m pytest -q tests/test_jsonline_transport.py tests/test_ipc_client.py tests/test_daemon_ipc.py
git add shared/jsonline_transport.py daemon/windows_pipe.py client/windows_pipe.py daemon/ipc_server.py client/ipc_client.py tests/test_jsonline_transport.py tests/test_windows_pipe_integration.py .github/workflows/verify.yml docs/PROTOCOL.md
git commit -m "feat: verify tunerd named-pipe IPC on Windows"
```

The Windows job runs `tests/test_windows_pipe_integration.py`; Linux skip output is not Windows evidence.

### Task 3: Replace Windows install/upgrade/uninstall lifecycle

**Files:**
- Replace: `packaging/windows/install-service.ps1`
- Create: `packaging/windows/uninstall-service.ps1`
- Create: `packaging/windows/Test-RadeonTunePackage.ps1`
- Create: `tests/test_windows_packaging.py`
- Modify: `.github/workflows/verify.yml`

**Interfaces:**
- Consumes: versioned release archive, manifest/checksums, `daemon.windows_service` commands, IPC health command.
- Produces: versioned `%ProgramFiles%\RadeonTune\releases\${VERSION}`, atomic `current` junction, service/shortcut/state lifecycle, rollback receipt.

- [x] **Step 1: Write static and Windows sandbox tests**

```python
def test_installer_uses_service_host_not_batch_wrapper():
    source = Path("packaging/windows/install-service.ps1").read_text()
    assert "daemon.windows_service" in source
    assert "tunerd-service.bat" not in source
    assert "sc.exe create" not in source


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell lifecycle requires Windows")
def test_failed_upgrade_restores_previous_service(windows_sandbox):
    windows_sandbox.install("1.0.0")
    result = windows_sandbox.upgrade("1.1.0", fail_health=True)
    assert result.failed
    assert windows_sandbox.current_version == "1.0.0"
    assert windows_sandbox.pipe_hello().version == "1.0.0"
```

- [x] **Step 2: Implement staged lifecycle**

Validate checksum/manifest, build the complete venv with hash-locked dependencies, invoke `daemon.windows_service update`, stop the service, switch `current`, start, and run pipe hello. On failure, stop, restore prior junction/service command, start, and recheck. First-install failure removes only the staged release.

- [x] **Step 3: Implement owned-path idempotent uninstall**

Stop/remove the service through the service host, delete the RadeonTune shortcut and current/releases tree, preserve state with `-KeepData`, and leave unrelated groups/files untouched. Running twice succeeds.

- [x] **Step 4: Run and commit**

```bash
.venv/bin/python -m pytest -q tests/test_windows_packaging.py tests/test_release_inputs.py
git add packaging/windows/install-service.ps1 packaging/windows/uninstall-service.ps1 packaging/windows/Test-RadeonTunePackage.ps1 tests/test_windows_packaging.py .github/workflows/verify.yml
git commit -m "feat: make Windows package lifecycle transactional"
```

### Task 4: Expose ADLX capability honesty and capture beta evidence

**Files:**
- Modify: `daemon/drivers/win_adlx.py`
- Modify: `shared/protocol.py`
- Modify: `client/ui/main_window.py`
- Modify: `client/cli.py`
- Modify: `tests/test_win_adlx.py`
- Modify: `tests/test_full_app.py`
- Modify: `tests/test_cli.py`
- Modify: `README.md`
- Modify: `docs/USER-GUIDE.md`
- Create: `docs/acceptance/windows-beta.md`

**Interfaces:**
- Consumes: ADLX binding discovery and per-operation `Unsupported` errors.
- Produces: per-GPU `capabilities` with supported/unsupported reason, UI/CLI beta badge, and a Windows evidence checklist.

- [x] **Step 1: Write capability rendering tests**

```python
def test_missing_adlx_dll_reports_unavailable_not_zero(fake_binding_loader):
    fake_binding_loader.fail(FileNotFoundError("ADLX.dll"))
    capability = discover_adlx_capability()
    assert capability.supported is False
    assert "ADLX.dll" in capability.reason


def test_ui_keeps_telemetry_when_fan_tuning_is_unsupported(window, windows_status):
    window.set_status(windows_status(telemetry=True, fan_tuning=False))
    assert window.telemetry_hud.isEnabled()
    assert "unsupported" in window.fan_page.status_text.lower()
```

- [x] **Step 2: Publish per-operation capability evidence**

Driver discovery reports availability/reason for telemetry, power, clock, voltage, fan, reset, and read-back independently. Protocol adds these as optional fields. UI/CLI render the reason and keep unrelated supported surfaces active.

- [x] **Step 3: Correct documentation claims**

README and user guide label Windows beta and name exactly which evidence remains absent. `docs/acceptance/windows-beta.md` records OS/build, package version, SCM transitions, pipe ACL/hello, install/upgrade/rollback/uninstall, GPU/driver, discovery, telemetry, mutation/read-back, reset, and recovery with artifact links.

- [x] **Step 4: Run focused and full suites**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_win_adlx.py tests/test_windows_service.py tests/test_jsonline_transport.py tests/test_windows_packaging.py tests/test_full_app.py tests/test_cli.py
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
git add daemon/drivers/win_adlx.py shared/protocol.py client/ui/main_window.py client/cli.py tests/test_win_adlx.py tests/test_full_app.py tests/test_cli.py README.md docs/USER-GUIDE.md docs/acceptance/windows-beta.md
git commit -m "feat: present Windows ADLX capability truthfully"
```

Expected: automation passes on Linux and Windows CI; the product remains labelled Windows beta until the physical acceptance checklist contains real evidence.

## Ledger closure — 2026-09-28 (agent: halo/Hermes)

All four tasks landed at HEAD `a273aab` (`ec4a6fc`): `daemon/service_lifecycle.py`,
`daemon/windows_service.py`, `shared/jsonline_transport.py`,
`daemon/windows_pipe.py`, `client/windows_pipe.py`,
`packaging/windows/uninstall-service.ps1` + `Test-RadeonTunePackage.ps1`,
ADLX per-operation capability honesty, and the beta-evidence doc
`docs/acceptance/windows-beta.md` with every physical gate recorded Pending.
Fresh evidence (this closure, Linux): `tests/test_service_lifecycle.py
test_windows_packaging.py test_jsonline_transport.py test_win_adlx.py` →
**79 passed, exit 0**. Windows remains beta by design: the real-SCM/pipe/ADLX
rows in `docs/acceptance/windows-beta.md` are unrunnable here (no Windows host)
and keep their Pending status — that is the plan's own terminal state for this
evidence class, not a closed gate.

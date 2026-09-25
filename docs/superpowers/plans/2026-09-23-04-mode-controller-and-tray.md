# Mode Controller and Tray Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a deterministic unprivileged controller for AI, gaming, idle, conflict, and degraded modes, then expose it through the desktop, tray, optional user service, and exactly-once auto-revert receipts.

**Architecture:** Pure rule evaluation and state transitions live in `client/mode_controller.py`; platform providers only produce evidence. A small runtime adapter owns daemon RPC and persistence. The desktop and optional user service instantiate the same controller, while a single-instance lock prevents two controllers from applying profiles concurrently.

**Tech Stack:** Python dataclasses/JSON, asyncio, PySide6, systemd user service, existing JSON-RPC client

**Spec:** `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md`

## Global Constraints

- The controller is unprivileged and never accesses a hardware driver directly.
- Explicit user selection wins until explicitly released.
- Simultaneous gaming and inference enters `conflict`; it does not guess.
- Every transition stores evidence, selected profile, apply receipt, and hysteresis deadline.
- A reset/instability event invokes auto-revert exactly once per decision window.

## Review Focus

- Two eligible rules at the same time must retain the last confirmed safe profile and ask for policy.
- A daemon disconnect during an apply leaves the prior confirmed state and produces a degraded receipt.
- Restarting desktop/background ownership cannot produce duplicate profile application.
- Unsupported window providers fall back to process evidence and explain the limitation.
- A user override survives automatic evidence changes until release and is schema-migrated on restart.

---

### Task 1: Define typed workload rules and versioned controller configuration

**Files:**
- Create: `client/controller_config.py`
- Modify: `shared/profiles.py`
- Create: `tests/test_controller_config.py`
- Modify: `tests/test_profiles_evidence.py`

**Interfaces:**
- Consumes: legacy `WorkloadRule` values.
- Produces: `RuleSelector(kind, endpoint, model, application_id)`, `TypedWorkloadRule(id, selector, profile, enabled, priority)`, `ControllerConfig(schema_version, rules, idle_profile, override)`, `load_controller_config`, `save_controller_config`, `migrate_controller_config`.

- [x] **Step 1: Write round-trip, legacy migration, and future-version tests**

```python
def test_rule_selector_requires_fields_for_its_kind():
    with pytest.raises(ValueError, match="endpoint"):
        RuleSelector(kind="endpoint", endpoint=None)


def test_legacy_workload_rule_migrates_without_guessing_identity(tmp_path):
    path = write_json(tmp_path, {"rules": [{"workload": "gaming", "profile": "Game", "enabled": True}]})
    config = load_controller_config(path)
    assert config.rules[0].selector.kind == "workload-class"
    assert config.rules[0].selector.application_id is None


def test_future_config_fails_closed_and_preserves_file(tmp_path):
    path = write_json(tmp_path, {"schema_version": 99, "rules": []})
    before = path.read_bytes()
    with pytest.raises(UnsupportedConfigVersion):
        load_controller_config(path)
    assert path.read_bytes() == before
```

- [x] **Step 2: Implement schema version 1 and atomic saves**

```python
CONTROLLER_CONFIG_VERSION = 1


@dataclass(frozen=True)
class RuleSelector:
    kind: Literal["endpoint", "model", "application", "idle", "workload-class"]
    endpoint: str | None = None
    model: str | None = None
    application_id: str | None = None
```

Validate selector-specific required fields, unique rule IDs, known profiles at activation time, and unknown future versions. Atomic save uses a sibling temporary file, flush/fsync, then `os.replace`.

- [x] **Step 3: Run and commit**

```bash
.venv/bin/python -m pytest -q tests/test_controller_config.py tests/test_profiles_evidence.py
git add client/controller_config.py shared/profiles.py tests/test_controller_config.py tests/test_profiles_evidence.py
git commit -m "feat: persist typed workload rules"
```

### Task 2: Implement the deterministic controller state machine

**Files:**
- Create: `client/mode_controller.py`
- Create: `tests/test_mode_controller.py`

**Interfaces:**
- Consumes: `ControllerConfig`, `WorkloadIdentity`, foreground/process evidence, clock, `ProfileApplier` protocol.
- Produces: `ModeState`, `TransitionEvidence`, `ApplyReceipt`, `ControllerSnapshot`, `ModeController.observe(evidence)`, `.select_mode(mode, profile)`, `.release_override()`.

- [x] **Step 1: Write transition-table tests**

```python
@pytest.mark.parametrize("inference,gaming,expected", [
    (False, False, "idle"),
    (True, False, "inference-active"),
    (False, True, "gaming-active"),
    (True, True, "conflict"),
])
def test_transition_table(controller, inference, gaming, expected):
    snapshot = controller.observe(evidence(inference=inference, gaming=gaming, at=10.0))
    assert snapshot.mode == expected


def test_conflict_keeps_last_confirmed_profile(controller):
    controller.observe(evidence(inference=True, gaming=False, at=10.0))
    before = controller.snapshot.confirmed_profile
    after = controller.observe(evidence(inference=True, gaming=True, at=11.0))
    assert after.confirmed_profile == before
    assert after.pending_choice is True


def test_override_wins_until_released(controller):
    controller.select_mode("gaming-active", "Game")
    controller.observe(evidence(inference=True, gaming=False, at=12.0))
    assert controller.snapshot.mode == "gaming-active"
    controller.release_override()
    assert controller.snapshot.mode == "inference-active"
```

- [x] **Step 2: Implement pure state reduction**

```python
MODES = {"idle", "inference-loading", "inference-active", "gaming-active", "conflict", "degraded"}


def decide_mode(evidence: WorkloadEvidence) -> str:
    if not evidence.complete:
        return "degraded"
    if evidence.inference_active and evidence.gaming_active:
        return "conflict"
    if evidence.inference_loading:
        return "inference-loading"
    if evidence.inference_active:
        return "inference-active"
    if evidence.gaming_active:
        return "gaming-active"
    return "idle"
```

Apply hysteresis only between automatic non-conflict states. Store the deciding evidence and deadline. `conflict` and `degraded` never invoke `ProfileApplier`; successful applies update confirmed profile only after read-back.

- [x] **Step 3: Add disconnected/timeouts tests**

Test timeout, rejected RPC, mismatched read-back, and recovery. Each preserves the old confirmed profile and records a degraded receipt with a non-empty reason.

- [x] **Step 4: Run and commit**

```bash
.venv/bin/python -m pytest -q tests/test_mode_controller.py
git add client/mode_controller.py tests/test_mode_controller.py
git commit -m "feat: add deterministic AI and gaming mode controller"
```

### Task 3: Add portable application providers and controller runtime

**Files:**
- Modify: `client/appdetect.py`
- Create: `client/controller_runtime.py`
- Create: `tests/test_controller_runtime.py`
- Modify: `tests/test_appdetect.py`

**Interfaces:**
- Consumes: `ForegroundDetector`, process table, workload scanner, `AsyncIpcClient`.
- Produces: `ApplicationProvider` protocol, `HyprlandProvider`, `ProcessProvider`, `ControllerRuntime.start()`, `.poll_once()`, `.stop()`.

- [x] **Step 1: Write provider fallback and apply-receipt tests**

```python
def test_unsupported_desktop_falls_back_to_process_provider(runtime):
    snapshot = runtime.poll_once(env={"XDG_CURRENT_DESKTOP": "GNOME"})
    assert snapshot.application_evidence.source == "process"
    assert "window matching unavailable" in snapshot.application_evidence.reason


async def test_profile_apply_records_daemon_readback(runtime, fake_daemon):
    fake_daemon.apply_result = confirmed_state(profile="AI")
    snapshot = await runtime.poll_once(evidence=inference_evidence())
    assert snapshot.last_receipt.requested_profile == "AI"
    assert snapshot.last_receipt.confirmed_profile == "AI"
```

- [x] **Step 2: Implement provider selection and bounded polling**

The Hyprland provider wraps current `ForegroundDetector`; the process provider uses application identity rules without window metadata. Each poll obtains read-only evidence, feeds the state machine, and invokes a normal `METHOD_APPLY_PROFILE` only when the desired profile differs from the last confirmed one.

- [x] **Step 3: Run and commit**

```bash
.venv/bin/python -m pytest -q tests/test_controller_runtime.py tests/test_appdetect.py tests/test_mode_controller.py tests/test_ipc_client.py
git add client/appdetect.py client/controller_runtime.py tests/test_controller_runtime.py tests/test_appdetect.py
git commit -m "feat: run workload modes from portable evidence providers"
```

### Task 4: Integrate exactly-once auto-revert receipts

**Files:**
- Modify: `client/autorevert.py`
- Modify: `client/controller_runtime.py`
- Modify: `tests/test_autorevert.py`
- Modify: `tests/test_controller_runtime.py`

**Interfaces:**
- Consumes: watchdog/reset notifications, `AutoRevertWatcher`, last confirmed profile.
- Produces: `RevertReceipt(event_ids, requested_profile, confirmed_profile, attempted_at, confirmed, reason)` persisted with controller state.

- [x] **Step 1: Write duplicate-event and failed-readback tests**

```python
def test_same_reset_event_applies_stock_once(runtime):
    event = notification(id="reset-7", method="watchdog_event")
    runtime.note_event(event)
    runtime.note_event(event)
    assert runtime.applier.requested_profiles == ["Stock"]


def test_revert_readback_failure_is_visible(runtime):
    runtime.applier.return_mismatch("Stock", confirmed="Game")
    receipt = runtime.note_event(notification(id="reset-8", method="watchdog_event"))
    assert receipt.confirmed is False
    assert receipt.reason
```

- [x] **Step 2: Persist event identity and receipt**

Deduplicate by stable event ID when supplied, otherwise by the existing event-window decision token. Persist the receipt before another poll can schedule a second apply. Keep the existing cooldown/rate limit.

- [x] **Step 3: Run and commit**

```bash
.venv/bin/python -m pytest -q tests/test_autorevert.py tests/test_controller_runtime.py
git add client/autorevert.py client/controller_runtime.py tests/test_autorevert.py tests/test_controller_runtime.py
git commit -m "feat: record exactly-once auto-revert outcomes"
```

### Task 5: Wire the desktop and tray lifecycle

**Files:**
- Modify: `client/tray.py`
- Modify: `client/app.py`
- Modify: `client/ui/main_window.py`
- Modify: `tests/test_tray.py`
- Modify: `tests/test_full_app.py`

**Interfaces:**
- Consumes: `ControllerRuntime`, `TrayController` signals, MainWindow status.
- Produces: tray mode/profile actions, Return to Stock, show/hide, quit, and live truthful tooltip.

- [x] **Step 1: Write lifecycle/action tests**

```python
def test_app_constructs_one_tray_and_one_controller(qtbot, app_harness):
    window = app_harness.start()
    assert app_harness.tray.start_count == 1
    assert app_harness.controller.start_count == 1
    window.close()
    assert app_harness.tray.is_running is True


def test_return_to_stock_routes_through_controller(tray, controller):
    tray.return_to_stock_action.trigger()
    assert controller.requests == [("idle", "Stock")]
```

- [x] **Step 2: Extend and wire `TrayController`**

Add `mode_selected`, `return_to_stock`, and current-mode status. Construct tray/controller in `client.app.main`, attach them to the Qt application lifecycle, and stop both on explicit Quit. A window close hides to tray when the tray is available.

- [x] **Step 3: Run and commit**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_tray.py tests/test_full_app.py tests/test_gui_shell.py tests/test_controller_runtime.py
git add client/tray.py client/app.py client/ui/main_window.py tests/test_tray.py tests/test_full_app.py
git commit -m "feat: wire RadeonTune modes into the tray lifecycle"
```

### Task 6: Add the optional background user service and single-owner handoff

**Files:**
- Create: `client/controller_service.py`
- Modify: `pyproject.toml`
- Create: `packaging/radeontune-controller.service`
- Modify: `packaging/install-user.sh`
- Create: `tests/test_controller_service.py`
- Modify: `tests/test_packaging_uninstall.py`

**Interfaces:**
- Consumes: `ControllerRuntime`, XDG runtime/config paths.
- Produces: console entry point `radeontune-controller`, user unit, and `ControllerLease.acquire(path)` single-owner lock.

- [x] **Step 1: Write single-owner and graceful-handoff tests**

```python
def test_second_controller_cannot_acquire_live_lease(tmp_path):
    first = ControllerLease.acquire(tmp_path / "controller.lock")
    with pytest.raises(ControllerAlreadyRunning):
        ControllerLease.acquire(tmp_path / "controller.lock")
    first.release()


def test_stale_pid_file_is_reclaimed_without_profile_apply(tmp_path):
    write_stale_lease(tmp_path / "controller.lock", pid=999999)
    lease = ControllerLease.acquire(tmp_path / "controller.lock")
    assert lease.acquired
```

- [x] **Step 2: Implement signal-safe service lifecycle**

The entry point acquires the lease, starts the runtime, handles TERM/INT, stops polling, closes IPC, and releases the lease. The user unit starts only this unprivileged controller and never `tunerd`.

- [x] **Step 3: Update installer behavior**

Install the unit disabled by default. If enabled on upgrade, stop it before replacing files, reload the user manager, then restart it after validation. Uninstall stops/disables before deletion.

- [x] **Step 4: Run focused and full suites**

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_controller_service.py tests/test_controller_runtime.py tests/test_mode_controller.py tests/test_tray.py tests/test_autorevert.py tests/test_packaging_uninstall.py
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
git add client/controller_service.py pyproject.toml packaging/radeontune-controller.service packaging/install-user.sh tests/test_controller_service.py tests/test_packaging_uninstall.py
git commit -m "feat: add optional background workload controller"
```

## Ledger closure — 2026-09-26 (agent: halo/Hermes)

All six tasks are implemented and landed on `feat/infertune-1.0-release-candidate`
(main is an ancestor of the branch): Task 1 `136ea81` (typed rules + versioned
controller config, 11 tests), Task 2 `136ea81`/`bdcd614` (pure state machine, 14
tests), Task 3 `aa4e691` (portable providers + runtime), Task 4 `5fcad18`
(exactly-once `RevertReceipt` + `note_event()` dedup), Task 5 (tray mode API,
`_wire_mode_controller()` in `main()`, `app_harness` with both plan tests in
`tests/test_full_app.py`, plus lifecycle fixes `d73743b`/`c06f0d3`/`8573ea9`),
Task 6 `85f7743`+`ec4a6fc` (`client/controller_service.py`,
`packaging/radeontune-controller.service` installed disabled-by-default with
enablement preserved across upgrades, `ControllerLease` single-owner flock).

Evidence (fresh, this closure): canonical offscreen full suite at HEAD `94eaade`
— `TMPDIR=/tmp QT_QPA_PLATFORM=offscreen PYTHONPATH=.venv/lib/python3.14/site-packages
python3.14 -m pytest -q -p no:cacheprovider tests/` → **1796 passed, 1 skipped,
exit 0** (156.9 s). Note: under the Hermes session TMPDIR override one
package-sandbox test fails on its own `/tmp`-root guard (environment artifact,
not code); `TMPDIR=/tmp` is the canonical run. RadeonTune remains uninstalled;
`r9700-tunerd.service` untouched and still owns the R9700.

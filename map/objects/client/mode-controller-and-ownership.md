---
type: object
cluster: client
universe: live
status: verified
verified_at: 2026-09-26
branch: main
entity: client/mode_controller.py
---

# Workload mode controller and ownership

InferTune's RadeonTune app turns AI, gaming, and idle evidence into one
confirmed daemon profile through the unprivileged mode controller.

## Why this shape

The desktop and optional background service must make the same policy decision
without becoming competing GPU writers. A lease admits one controller; the
daemon alone applies and reads back hardware state.

## Shape

- `ModeController` reduces workload evidence, handles conflict/degraded states,
  hysteresis, explicit overrides, profile rules, receipts, and persisted
  controller state. Citations: `client/mode_controller.py:112`,
  `client/mode_controller.py:159`, `client/mode_controller.py:179`,
  `client/mode_controller.py:284`.
- `ControllerRuntime` selects a provider and routes the chosen profile through
  daemon RPC. A process provider remains available when window matching is
  unavailable. Citations: `client/controller_runtime.py:139`,
  `client/controller_runtime.py:222`, `client/controller_runtime.py:352`.
- The desktop and optional user service share a `ControllerLease`; service
  operation requires a selected GPU when discovery is ambiguous. Citations:
  `client/app.py:201`, `client/app.py:256`, `client/controller_service.py:79`,
  `client/controller_service.py:138`.

## Connected to

- **owns:** unprivileged workload-to-profile policy and controller ownership.
- **owned-by:** desktop lifecycle or the optional background user service.
- **joins:** [desktop and CLI](desktop-and-cli.md), [workload evidence](workload-profiles-and-evidence.md), [IPC contract](../contracts/ipc-contract.md), and [safety contract](../contracts/safety-contract.md).
- **looks-like-but-is-not:** a selected profile is a request; only daemon
  read-back establishes a confirmed hardware result.

## If you change this

- **Hits:** mode rules/config migration, provider evidence, desktop/tray
  display, background service, controller lease, apply receipts, and handoff
  tests in `tests/test_mode_controller.py`, `tests/test_controller_runtime.py`,
  `tests/test_controller_service.py`, and `tests/test_full_app.py`.
- **Does not hit:** direct GPU mutation or the predecessor `r9700-tunerd`;
  those hardware boundaries are owned by the daemon and release handover.

## Surfaces

| Surface | Role |
|---|---|
| Desktop/tray | Selects a mode and renders evidence and receipts. |
| Background service | Applies automatic policy while it owns the lease. |
| `tunerd` | Validates, writes, and reads back hardware state. |

## See

- Source: `client/mode_controller.py`
- Source: `client/controller_runtime.py`
- Source: `client/controller_service.py`
- Tests: `tests/test_mode_controller.py`, `tests/test_controller_service.py`

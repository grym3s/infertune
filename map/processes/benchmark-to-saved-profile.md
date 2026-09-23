---
type: process
universe: live
status: verified
verified_at: 2026-09-23
branch: feat/pm-safe-vram-and-model-discovery
consumes:
  - ../objects/client/workload-profiles-and-evidence.md
  - ../objects/contracts/ipc-contract.md
produces:
  - ../objects/client/workload-profiles-and-evidence.md
  - ../objects/runtime/daemon-control-plane.md
---

# Benchmark to saved profile

A user-initiated Binner sweep measures daemon-controlled offsets, restores its
last stable offset, writes a local sweep record, and may separately store the
resulting profile through the daemon.

## Input → Movement → Output

The input is a Workload-page user pressing Start with Binner settings. The page
constructs and starts a `BinnerRunner`; its separate async IPC client applies
each requested offset, samples telemetry and an optional throughput source,
then restores the last stable offset. If there were results, it emits a
`source="binner"` profile and atomically writes a JSON sweep record; pressing
Save is a second user action that persists the profile, not an apply or device
read-back.

## Why this shape

The runner owns a separate IPC connection so its sequential apply/sample/restore
loop cannot block the desktop telemetry bridge. A saved measurement must remain
distinct from current device state: the save RPC only validates and stores the
profile object.

## Steps

1. `client/ui/widgets/binner_page.py:202-236` reads the user settings, creates
   `BinnerRunner`, connects progress/error/finished signals, and starts it.
2. `client/binner.py:296-399` connects to `tunerd`, requests each voltage
   offset with `wake: True`, samples daemon telemetry and the configured
   throughput reader, then emits each measured step; a driver error marks that
   step rather than fabricating a successful reading.
3. `client/binner.py:401-424` stops on an unstable step, requests restoration
   to the last stable offset, emits an explicit restore error if needed, and
   emits the finished profile only after the client closes.
4. `client/binner.py:583-639` constructs the `source="binner"` profile; then
   `client/binner.py:641-668` atomically persists its steps, profile, and final
   daemon state as a local JSON record.
5. `client/ui/widgets/binner_page.py:307-332` sends the separately clicked
   save request. `daemon/ipc_server.py:839-850` validates it, rejects builtin
   names, and delegates to the daemon store; `shared/profiles.py:204-221`
   validates and atomically replaces the profile JSON before returning it.

## If you change this

- **Hits:** Binner controls and receipts (`client/ui/widgets/binner_page.py:202-332`);
  sweep ordering, restore, and result schema (`client/binner.py:296-417`,
  `client/binner.py:641-668`); daemon profile validation/persistence
  (`daemon/ipc_server.py:839-850`, `shared/profiles.py:204-221`).
- **Does not hit:** automatic workload classification or profile switching;
  ledger, provenance, regression, volatility, auto-revert, analysis, and
  report generation are helper-only and have no production invocation here.
  It also does not establish physical-hardware acceptance: its checked path
  uses `tunerd --mock` (`tests/test_binner.py:1-4`).

## Surfaces

| Surface | Role |
|---|---|
| Workload/Binner page | Starts, displays, stops, and separately saves a sweep. |
| Binner runner | Owns the sequential daemon request, measurement, restore, and JSON record. |
| tunerd profile RPC/store | Validates and persists a user profile; does not apply it. |
| Throughput source | Read-only measurement input; never starts or controls a model server. |

## See

- Objects: [workload, profiles, and evidence](../objects/client/workload-profiles-and-evidence.md), [IPC contract](../objects/contracts/ipc-contract.md), [daemon control plane](../objects/runtime/daemon-control-plane.md)
- Source: `client/binner.py:296`, `client/ui/widgets/binner_page.py:307`
- Tests: `tests/test_binner.py:98-148`

---
type: process
universe: live
status: verified
verified_at: 2026-09-23
branch: feat/pm-safe-vram-and-model-discovery
consumes:
  - ../objects/runtime/launcher-and-lifecycle.md
  - ../objects/client/desktop-and-cli.md
  - ../objects/contracts/ipc-contract.md
produces:
  - ../objects/runtime/daemon-control-plane.md
  - ../objects/runtime/runtime-pm-and-eviction-guard.md
---

# Start, connect, and subscribe

The launcher reuses or starts this project's daemon, then the desktop bridge
connects and requests per-GPU telemetry; it does not make the desktop client a
hardware owner.

## Input → Movement → Output

`run.py` receives launch options and probes the resolved endpoint. It reuses a
daemon that answers `hello`, otherwise starts one (with visible mock fallback),
then forwards the effective endpoint/mode to the GUI. After the GUI selects a
daemon-reported GPU, `IpcBridge` records and sends `subscribe`; `tunerd`
validates the GPU and emits telemetry notifications while a subscriber remains.

## Why this shape

The initial probe avoids a competing RadeonTune daemon; the bridge's retained
subscription is replayed after reconnect. Daemon-owned telemetry cadence also
avoids putting sensor reads or runtime-PM wake pressure in the UI process.

## Steps

1. `run.py:271` resolves the endpoint; `run.py:279` probes it before a child is
   considered, and `run.py:293` starts only when the endpoint did not answer.
2. `run.py:321` invokes the GUI with the effective mock/socket/GPU arguments;
   `client/ipc_client.py:407` starts the bridge reconnect loop.
3. `client/ui/main_window.py:701-736` wires bridge notifications, and
   `client/ui/main_window.py:817-851` records the selected GPU, subscribes,
   and retargets every GPU-aware widget including Binner, Headroom, and PM.
4. `client/ipc_client.py:535` retains the requested rate and sends `subscribe`
   when connected; `client/ipc_client.py:430` repeats retained subscriptions
   after reconnect.
5. `daemon/ipc_server.py:670` validates the requested GPU and clamps the rate,
   then starts one per-GPU telemetry task at `daemon/ipc_server.py:678`.
6. `daemon/ipc_server.py:542` keeps the task only while subscribers exist;
   `daemon/ipc_server.py:578` reads telemetry and `daemon/ipc_server.py:606`
   publishes its notification. Idle or quiet samples may be held/stale rather
   than freshly read (`daemon/ipc_server.py:562`).

## If you change this

- **Hits:** launcher duplicate avoidance and fallback messaging; GUI reconnect,
  selected-GPU telemetry, daemon subscriber lifecycle, and sensor cadence.
- **Does not hit:** tuning writes, driver limit validation, profile persistence,
  or the lifecycle of external `r9700-tunerd`.

## Surfaces

| Surface | Role |
|---|---|
| `run.py` | probes/optionally starts this project's daemon and starts the GUI |
| `IpcBridge` | owns connection/reconnect and requested subscriptions |
| `tunerd` IPC server | validates subscriptions and owns the telemetry task |
| GPU driver | supplies telemetry only when the daemon elects to read it |

## See

- Objects: [launcher](../objects/runtime/launcher-and-lifecycle.md),
  [desktop and CLI](../objects/client/desktop-and-cli.md),
  [IPC contract](../objects/contracts/ipc-contract.md), and
  [daemon control plane](../objects/runtime/daemon-control-plane.md).
- Source: `run.py:267`, `client/ipc_client.py:407`,
  `daemon/ipc_server.py:542`.
- Tests: `tests/test_daemon_ipc.py:129`; `tests/test_ipc_client.py:61` prove a
  temporary-socket mock flow, not installed or physical-hardware runtime.

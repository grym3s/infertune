---
type: object
cluster: client
universe: live
status: verified
verified_at: 2026-09-26
branch: main
entity: client/app.py
---

# Desktop and CLI

The Qt desktop client, tray, optional controller service, and one-shot CLI are
unprivileged user surfaces over the daemon's JSON-RPC contract.

## Why this shape

UI state must be responsive and must not become a second hardware owner. The
desktop bridge puts IPC/reconnect work on a QThread and returns notifications
and callbacks to Qt; the CLI opens one `AsyncIpcClient` per command. Both ask
`tunerd` to perform reads and mutations.

## Shape

- `client/app.py` parses GUI `--mock`, `--socket`, `--gpu`, and `--selftest`,
  creates `IpcBridge` and `MainWindow`, then starts/closes the bridge.
  Citations: `client/app.py:38`, `client/app.py:157`
- `MainWindow` hosts five navigation pages, constructs the live widgets, and
  fans bridge signals into their display handlers; changing GPU retargets all
  GPU-aware widgets and subscribes at 2 Hz.
  Citations: `client/ui/main_window.py:605-675`, `client/ui/main_window.py:701-736`, `client/ui/main_window.py:817-851`
- `IpcBridge` owns the asynchronous connection/reconnect loop, converts typed
  notifications to Qt signals, and schedules `call()` callbacks on the GUI
  thread.
  Citations: `client/ipc_client.py:346`, `client/ipc_client.py:407`, `client/ipc_client.py:440`, `client/ipc_client.py:474`
- `radeontune-cli` exposes status, GPU, telemetry, tuning, fan, profile, and
  daemon commands; its set/profile-apply mutations default to asking the
  daemon to wake a suspended card and can be refused with `--no-wake`.
  Citations: `client/cli.py:74`, `client/cli.py:268`, `client/cli.py:326`, `client/cli.py:435`
- The desktop tray and optional user service coordinate one controller lease.
  They seed decisions from live daemon state, preserve mode/override across
  restart, and show pending or degraded state when apply/readback disagrees.
  Citations: `client/app.py`, `client/controller_runtime.py`,
  `client/controller_service.py`, `client/tray.py`.
- The desktop negotiates protocol/capabilities before enabling actions; the
  Windows client uses the named-pipe transport. Citations:
  `client/ipc_client.py`, `client/windows_pipe.py`.

## Connected to

- **owns:** Qt bootstrap/window composition, tray and service lifecycle, CLI
  parsing and presentation.
- **owned-by:** `client/app.py` GUI entry point and `client/cli.py` console
  entry point.
- **joins:** [IPC contract](../contracts/ipc-contract.md),
  [daemon control plane](../runtime/daemon-control-plane.md), and the
  [workload/profile card](workload-profiles-and-evidence.md) and
  [mode controller](mode-controller-and-ownership.md).
- **looks-like-but-is-not:** the UI/CLI do not read driver files or apply
  tuning directly; the GUI's optional daemon launch only starts a subprocess
  and connection success is still handled by the bridge.
  Citation: `client/app.py:121`

## If you change this

- **Hits:** command grammar/output and exit handling (`client/cli.py:435`);
  GUI lifecycle and daemon-launch affordances (`client/app.py:157`); widget
  composition, selected-GPU propagation, and signal rendering
  (`client/ui/main_window.py:605-675`, `client/ui/main_window.py:701-736`, `client/ui/main_window.py:824-851`); IPC
  callback/thread affinity (`client/ipc_client.py:474`).
- **Does not hit:** JSON-RPC method semantics, daemon-side safety validation,
  driver access, or profile persistence; those remain behind the IPC and
  safety boundaries.

## Surfaces

| Surface | Role |
|---|---|
| desktop GUI | Reads daemon state/notifications; requests daemon operations through `IpcBridge`. |
| desktop tray and controller service | Coordinate the single controller lease and mode policy. |
| `radeontune-cli` | Reads and requests one command through `AsyncIpcClient`; prints human or JSON output. |
| `tunerd` | Owns request execution, safety decisions, storage, and hardware access. |
| operator | Chooses endpoint/GPU/mock mode and invokes commands or widgets. |

## See

- Source: `client/app.py:157`
- Source: `client/cli.py:74`
- Source: `client/ipc_client.py:346`
- Source: `client/ui/main_window.py:701-736`
- Source: `client/ui/main_window.py:824-851`
- Tests: `tests/test_cli.py`, `tests/test_ipc_bridge.py`, `tests/test_full_app.py`

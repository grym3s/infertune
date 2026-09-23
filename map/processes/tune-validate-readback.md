---
type: process
universe: live
status: verified
verified_at: 2026-09-23
branch: feat/pm-safe-vram-and-model-discovery
consumes:
  - ../objects/client/desktop-and-cli.md
  - ../objects/contracts/ipc-contract.md
  - ../objects/contracts/safety-contract.md
produces:
  - ../objects/runtime/daemon-control-plane.md
  - ../objects/runtime/hardware-driver-boundary.md
---

# Tune, validate, and read back

A tuning request crosses IPC to `tunerd`, which checks policy and delegates the
write to the selected driver; the response is the driver's returned state, not
the caller's requested value.

## Input → Movement → Output

A client requests a mutation such as `set_power_cap` with GPU, value, and
optional wake intent. `tunerd` checks request shape and watchdog lock, calls
the driver, records the returned state, broadcasts it, and returns it. On Linux
the driver validates known live limits, snapshots, writes, verifies read-back,
restores on failure, then returns a fresh `get_state` result while still awake.

## Why this shape

Accepting the requested value as success could report a kernel-refused or
clamped write as applied. The driver boundary keeps validation, rollback, and
hardware confirmation behind the daemon's sole write authority.

## Steps

1. The IPC dispatch table maps `set_power_cap` to its handler at
   `daemon/ipc_server.py:205`; `daemon/ipc_server.py:340` turns malformed or
   failed handler work into a JSON-RPC error rather than a daemon crash.
2. `daemon/ipc_server.py:686` validates GPU/value shape and watchdog lock;
   `daemon/ipc_server.py:693` calls the selected driver's mutation.
3. `daemon/ipc_server.py:389` records the returned state and broadcasts
   `state_changed`; `daemon/ipc_server.py:695` returns that same state payload.
4. For Linux hardware, `daemon/drivers/linux_sysfs.py:1964` requires privilege,
   holds/resumes only when requested, and validates driver-reported limits at
   `daemon/drivers/linux_sysfs.py:1974`.
5. `daemon/drivers/linux_sysfs.py:1977` snapshots the prior value;
   `daemon/drivers/linux_sysfs.py:1980` writes and reads it back, while
   `daemon/drivers/linux_sysfs.py:1983` restores the snapshot on failure.
6. `daemon/drivers/linux_sysfs.py:1992` explicitly distinguishes confirmation
   from cache and returns a fresh driver `get_state` at
   `daemon/drivers/linux_sysfs.py:1997`.

## If you change this

- **Hits:** mutation errors, wake semantics, state persistence/notifications,
  Linux sysfs validation/read-back/rollback, and client-visible applied state.
- **Does not hit:** client-side direct hardware access, subscription cadence,
  or a mock-driver test becoming evidence of a physical GPU write.

## Surfaces

| Surface | Role |
|---|---|
| desktop GUI / CLI | requests a value; does not write hardware |
| `tunerd` IPC server | validates request shape/lock and publishes returned state |
| selected driver | enforces device-specific validation, write, rollback, and state read |
| Linux sysfs | physical hardware boundary for the Linux driver |

## See

- Objects: [desktop and CLI](../objects/client/desktop-and-cli.md),
  [IPC contract](../objects/contracts/ipc-contract.md),
  [safety contract](../objects/contracts/safety-contract.md), and
  [hardware boundary](../objects/runtime/hardware-driver-boundary.md).
- Source: `daemon/ipc_server.py:686`,
  `daemon/drivers/linux_sysfs.py:1964`.
- Tests: `tests/test_daemon_ipc.py:154` proves returned mock state and
  `state_changed` on a temporary socket; it does not prove a Linux sysfs
  read-back on a physical GPU.

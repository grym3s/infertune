---
type: process
universe: live
status: verified
verified_at: 2026-09-23
branch: feat/pm-safe-vram-and-model-discovery
consumes:
  - ../objects/contracts/safety-contract.md
  - ../objects/runtime/daemon-control-plane.md
  - ../objects/runtime/runtime-pm-and-eviction-guard.md
produces:
  - ../objects/runtime/hardware-driver-boundary.md
---

# Watchdog startup and sibling-daemon interlock

Before RadeonTune selects a hardware driver, it refuses real startup when the
earlier InferTune `r9700-tunerd` implementation is live; a permitted startup
then arms the watchdog.

## Input → Movement → Output

A `tunerd` invocation supplies mock/real mode and the sibling detector gathers
read-only systemd and process evidence. A detected live sibling makes real
startup return the dedicated error before hardware/state/socket work; mock and
an explicit override warn and continue. A non-refused startup creates the
driver, IPC server, and watchdog, whose polling failures are logged without
terminating the watchdog task.

## Why this shape

Both daemons can write fan, power-cap, voltage, and `power/control` state;
allowing silent concurrent ownership can make each undo the other. A stale
state file alone cannot identify a live sibling, so it is corroboration only.

## Steps

1. `daemon/tunerd.py:149` performs sibling detection before `DaemonState`,
   endpoint probing, driver selection, or hardware access.
2. `daemon/sibling.py:125` runs the read-only, bounded `systemctl is-active`
   probe; `daemon/sibling.py:220` scans `/proc` for an absolute executable
   argument named `r9700-tunerd` and skips this process/ancestors.
3. Only active/activating unit or live-process evidence decides the verdict
   (`daemon/sibling.py:88`); a fresh sibling state file is corroboration only
   (`daemon/sibling.py:88`).
4. When detected, `daemon/tunerd.py:160` permits `--mock` because it writes no
   hardware; `daemon/tunerd.py:169` permits the explicit environment override
   with a warning; otherwise `daemon/tunerd.py:179` returns
   `EXIT_SIBLING_DAEMON` at `daemon/tunerd.py:195`.
5. A non-refused startup then selects the driver at `daemon/tunerd.py:211`,
   wires the watchdog to IPC notifications at `daemon/tunerd.py:220`, and
   starts watchdog then server at `daemon/tunerd.py:244`.
6. The watchdog starts by adopting only recorded PM holds or an exact
   transaction-tagged installer handover, synchronously establishes
   fail-closed guard readiness, then recovers state
   (`daemon/watchdog.py:406-450`, `daemon/watchdog.py:488-532`).

## If you change this

- **Hits:** real daemon startup, GPU-owner safety, mock startup behavior,
  watchdog availability, IPC lifecycle, and operator diagnostics.
- **Does not hit:** lifecycle of the predecessor `r9700-tunerd`, its state format, or
  a claim that an override/mocked test safely co-runs real hardware daemons.

## Surfaces

| Surface | Role |
|---|---|
| `tunerd` | owns the refusal, override, and local watchdog composition |
| sibling detector | reads systemd, procfs, and corroborating state only |
| `r9700-tunerd` | predecessor hardware owner; never launched/stopped here |
| watchdog/IPC | starts only after the local startup path is allowed |

## See

- Objects: [safety contract](../objects/contracts/safety-contract.md),
  [daemon control plane](../objects/runtime/daemon-control-plane.md),
  [runtime PM and eviction guard](../objects/runtime/runtime-pm-and-eviction-guard.md),
  [hardware driver boundary](../objects/runtime/hardware-driver-boundary.md)
- Source: `daemon/tunerd.py`, `daemon/sibling.py`, `daemon/watchdog.py`
- Evidence: `tests/test_interlock.py:1` is source-level test evidence only;
  it does not prove concurrent installed-service or physical-GPU behavior.

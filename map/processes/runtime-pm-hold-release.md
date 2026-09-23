---
type: process
universe: live
status: verified
verified_at: 2026-09-23
branch: feat/pm-safe-vram-and-model-discovery
consumes:
  - ../objects/contracts/safety-contract.md
  - ../objects/runtime/hardware-driver-boundary.md
  - ../objects/runtime/runtime-pm-and-eviction-guard.md
produces:
  - ../objects/runtime/daemon-control-plane.md
---

# Runtime-PM hold, release, and wake recovery

`tunerd` takes a temporary hold only for an explicit waking mutation, while
the watchdog independently persists and releases an eviction-guard hold.

## Input → Movement → Output

A sleeping-card mutation with `wake=true`, or a complete VRAM/GTT measurement
that crosses the guard threshold, enters the driver/watchdog. The driver holds
`power/control=on` only around that mutation; the watchdog uses the pure guard
decision and records its separate hold. The output is a completed mutation with
its temporary hold released, or a reported guard hold that remains until a
complete measurement permits release.

## Why this shape

A single unscoped `power/control` write would let a mutation release the
eviction hold (or vice versa). Missing or incomplete measurements must not
make a held GPU look idle and permit the eviction freeze.

## Steps

1. `daemon/drivers/linux_sysfs.py:1873-1902` refuses a sleeping mutation
   without `wake`; with it, `daemon/drivers/linux_sysfs.py:1824-1871` takes a
   temporary hold, waits for active, and releases it on every failed wake.
2. `daemon/watchdog.py:1290-1577` first checks PM state without waking a
   suspended GPU, takes PM-safe VRAM/GTT measurements only when awake, then
   evaluates and applies the guard decision.
4. `shared/safety.py:506-575` engages at the configured GTT margin and
   releases only at the lower hysteresis threshold; an unavailable input
   preserves an existing hold at `shared/safety.py:541-563`.
5. The driver reference-counts guard and mutation holds separately
   (`daemon/drivers/linux_sysfs.py:1214-1294`).
6. At startup, the watchdog adopts only its recorded hold or the exact
   transaction-tagged installer handover; it leaves an unproven external hold
   untouched (`daemon/watchdog.py:488-532`, `daemon/state.py:213-258`).
7. Separately, wake detection invokes reapply in the watchdog loop
   (`daemon/watchdog.py:1068-1078`); the reapply path refreshes limits, then
   verifies the power cap before rewriting and records bounded history
   (`daemon/watchdog.py:1116-1180`, `daemon/watchdog.py:1238-1268`). This is
   not a PM-hold release.

## If you change this

- **Hits:** runtime autosuspend, mutation failure/retry behavior, VRAM
  headroom status, persisted state, wake recovery, and the watchdog lifecycle.
- **Does not hit:** fan-policy decisions, external daemon ownership, or proof
  on physical hardware; the cited tests use mock/fake-sysfs evidence.

## Surfaces

| Surface | Role |
|---|---|
| Linux sysfs driver | takes/releases request-scoped wake holds |
| watchdog | evaluates, persists, adopts, and releases guard holds |
| daemon state | records only RadeonTune-authored guard holds/reapply history |
| client IPC | requests a mutation; has no direct `power/control` write |

## See

- Objects: [safety contract](../objects/contracts/safety-contract.md),
  [hardware driver boundary](../objects/runtime/hardware-driver-boundary.md),
  [runtime PM and eviction guard](../objects/runtime/runtime-pm-and-eviction-guard.md),
  [daemon control plane](../objects/runtime/daemon-control-plane.md)
- Source: `daemon/watchdog.py`, `daemon/drivers/linux_sysfs.py`,
  `daemon/state.py`, `shared/safety.py`
- Evidence: `tests/test_evict_guard.py:949`; fake/mock coverage is not
  installed-service or physical-GPU proof.

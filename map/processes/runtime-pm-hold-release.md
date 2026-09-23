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

1. `daemon/drivers/linux_sysfs.py:1823` refuses a sleeping mutation without
   `wake`; with it, `daemon/drivers/linux_sysfs.py:1844` resumes the card.
2. `daemon/drivers/linux_sysfs.py:1773` writes a momentary hold and waits for
   `runtime_status=active`; `daemon/drivers/linux_sysfs.py:1800` releases it
   on a failed wake, while `daemon/drivers/linux_sysfs.py:1832` releases it on
   context exit after the mutation.
3. `daemon/watchdog.py:1294` first checks PM state without waking a suspended
   GPU; `daemon/watchdog.py:1321` takes PM-safe VRAM/GTT measurements only
   when awake, then `daemon/watchdog.py:1354` evaluates the guard.
4. `shared/safety.py:516` engages at the configured GTT margin and
   `shared/safety.py:568` releases only at the lower hysteresis threshold;
   an unavailable input preserves an existing hold at `shared/safety.py:541`.
5. On a changed decision, `daemon/watchdog.py:1386` applies the guard hold or
   `daemon/watchdog.py:1398` releases it. The driver-owned reference counting
   keeps this separate from the mutation hold (`daemon/watchdog.py:1203`).
6. At shutdown, `daemon/watchdog.py:506` remeasures; `daemon/watchdog.py:521`
   keeps an unsafe or incomplete hold for the next daemon, otherwise
   `daemon/watchdog.py:535` releases it. Startup adopts only its recorded
   hold (`daemon/watchdog.py:411`, `daemon/state.py:184`) and leaves an
   unproven external hold untouched (`daemon/watchdog.py:480`).
7. Separately, wake detection invokes reapply in the watchdog loop
   (`daemon/watchdog.py:616`); the power-cap path verifies before rewriting
   (`daemon/watchdog.py:1147`, `daemon/watchdog.py:1167`) and records a
   bounded reapply event (`daemon/watchdog.py:1177`). This is not a PM-hold
   release.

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

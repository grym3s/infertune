---
type: object
cluster: contracts
universe: live
status: verified
verified_at: 2026-09-23
branch: feat/pm-safe-vram-and-model-discovery
entity: shared/safety.py
---

# Safety contract

`shared/safety.py` is the pure, hardware-free policy boundary for values and
decisions that every hardware mutation must satisfy.

## Why this shape

Keeping numeric checks and fail-safe decisions free of I/O makes the stricter
of immutable and driver-reported limits reusable by every driver, daemon path,
and test without granting this module hardware authority.

## Shape

- Immutable voltage, fan, curve, and thermal thresholds pair with clamp and
  validation helpers; violations use the IPC `OutOfRange` error shape.
  Citations: `shared/safety.py:26`, `shared/safety.py:32`, `shared/safety.py:61`, `shared/safety.py:76`, `shared/safety.py:92`, `shared/safety.py:186`
- Thermal helpers identify an emergency from junction temperature, or edge
  temperature only when junction data is unavailable, and define recovery.
  Citations: `shared/safety.py:416`, `shared/safety.py:427`
- Fan engagement is a pure commit/release/hold decision with a configurable
  threshold and hysteresis; missing junction data holds the existing state.
  Citations: `shared/safety.py:260`, `shared/safety.py:298`, `shared/safety.py:315`
- The VRAM eviction guard evaluates measured VRAM and GTT against a validated
  margin with hysteresis; missing measurements never release an existing hold.
  Citations: `shared/safety.py:436`, `shared/safety.py:453`, `shared/safety.py:466`, `shared/safety.py:486`, `shared/safety.py:506`
- Startup PM-hold ownership distinguishes a daemon-recorded hold to adopt from
  an external hold that must be left alone.
  Citations: `shared/safety.py:646`, `shared/safety.py:652`, `shared/safety.py:669`

## Connected to

- **owns:** hard constraints and pure validation, thermal, fan, VRAM-guard,
  and PM-hold decisions.
- **owned-by:** `shared/safety.py`.
- **joins:** drivers that apply values, `daemon/watchdog.py` that owns I/O and
  PM holds, and IPC errors from `shared/protocol.py`.
- **looks-like-but-is-not:** it neither reads sensors nor writes sysfs/ADLX;
  `docs/SAFETY.md` is a policy companion, not executable authority.

## If you change this

- **Hits:** daemon mutation paths and watchdog actions, driver implementations,
  fan presets, headroom rendering, safety and eviction-guard tests. The
  watchdog calls the PM-hold and eviction evaluations before controlling holds.
  Citations: `daemon/watchdog.py:438`, `daemon/watchdog.py:515`, `client/headroom.py:159`, `tests/test_safety.py:17`, `tests/test_evict_guard.py:64`
- **Does not hit:** JSON-RPC framing, method names, endpoint selection, or
  socket access control; those are the IPC contract and server lifecycle.

## Surfaces

| Surface | Role |
|---|---|
| `daemon/drivers/*` | reads validation decisions before hardware mutation |
| `daemon/watchdog.py` | reads pure decisions; performs measurements and holds |
| `client/headroom.py` | reads guard decisions for a non-authoritative preview |
| `shared/protocol.py` | supplies the structured error type |
| `docs/SAFETY.md` | companion documentation; not code authority |

## See

- Source: `shared/safety.py`
- Tests: `tests/test_safety.py`, `tests/test_evict_guard.py`
- Companion: `docs/SAFETY.md`

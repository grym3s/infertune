---
type: object
cluster: runtime
universe: live
status: verified
verified_at: 2026-09-23
branch: feat/pm-safe-vram-and-model-discovery
entity: daemon/watchdog.py
---

# Runtime PM and eviction guard

The watchdog preserves runtime suspend while it observes PM state, and holds a
GPU awake only when its VRAM/GTT eviction policy says protection is needed.

## Why this shape

Sensor and `mem_info_vram_used` reads can take a runtime-PM reference; the
guard therefore uses PM-safe measurements, caches static GTT, and bounds any
coverage confirmation rather than turning observation into a permanent wake.

## Shape

- Watchdog uses subscriber samples or PM-safe awake checks; it never wakes a
  sleeping GPU merely to inspect temperature.
- On a detected wake it settles, refreshes formerly unknown limits once, and
  re-applies volatile voltage/power state with bounded retries. At startup it
  adopts only a state-proven RadeonTune hold or the exact installer handover
  transaction; other external holds remain untouched.
- The guard holds `power/control` when VRAM is near configured total-GTT
  margin, preserves a hold while suspended, and reference-counts its hold with
  a mutation's temporary wake hold.
- Linux VRAM accounting is procfs DRM fdinfo; coverage confirmation that must
  read VRAM is rate-limited. The headroom client only renders daemon status.

Citations: `daemon/watchdog.py:357-394`, `daemon/watchdog.py:406-450`, `daemon/watchdog.py:488-532`, `daemon/watchdog.py:1057-1078`, `daemon/watchdog.py:1080-1180`, `daemon/watchdog.py:1188-1236`, `daemon/watchdog.py:1238-1268`, `daemon/watchdog.py:1290-1577`, `daemon/drivers/procfs_vram.py:1-85`, `daemon/drivers/linux_sysfs.py:1095-1148`, `client/headroom.py:1`

## Connected to

- **owns:** daemon-side PM observation, wake recovery, eviction hold policy.
- **owned-by:** [daemon control plane](daemon-control-plane.md).
- **joins:** [hardware driver boundary](hardware-driver-boundary.md), daemon state, IPC status, and headroom UI.
- **looks-like-but-is-not:** a PM hold is RadeonTune's protective state, not
  the predecessor `r9700-tunerd`'s ownership; model discovery scans procfs only and
  does not inspect GPU sysfs.

## If you change this

- **Hits:** autosuspend behavior, post-wake tuning, VRAM headroom reporting,
  telemetry cadence, persisted PM holds, eviction-freeze protection, daemon
  composition/start/stop in `daemon/tunerd.py`, status/notifications in
  `daemon/ipc_server.py`, their transport through
  `client/ipc_client.py`, and watchdog-event consumers in
  `client/ui/main_window.py`, `client/binner.py`, and related UI widgets.
- **Does not hit:** fan curve policy ownership, predecessor daemon control, or
  proof that a fake-sysfs/mock result occurred on the physical R9700.

## Surfaces

| Surface | Role |
|---|---|
| watchdog | reads PM-safe status; writes protective holds via driver |
| Linux procfs parser | reads DRM fdinfo accounting |
| headroom client | reads/render daemon eviction status only |
| predecessor `r9700-tunerd` | none; separate owner guarded at startup |

## See

- Source: `daemon/watchdog.py`
- Source: `daemon/drivers/procfs_vram.py`
- Source: `client/headroom.py`
- Evidence: `tests/test_daemon_startup_asleep.py:36` uses fake sysfs/in-memory mock only; `tests/test_model_discovery.py:8` uses synthetic procfs and fake transport only.

---
type: object
cluster: runtime
universe: live
status: verified
verified_at: 2026-09-23
branch: feat/pm-safe-vram-and-model-discovery
entity: daemon/tunerd.py
---

# Daemon control plane

`tunerd` is the privileged owner that selects one driver, serves IPC, persists
state, and starts the watchdog around the GPUs it discovers.

## Why this shape

Hardware ownership, durable recovery state, and async transport stay together
so an unprivileged client cannot bypass policy or race another tuner.

## Shape

- Before hardware, startup refuses a live external `r9700-tunerd` unless the
  explicit override is set; `--mock` logs but does not block because it writes
  no hardware.
- Startup also probes its endpoint and returns rather than creating a second
  `tunerd`; it then wires driver, state, IPC server, and watchdog.
- `DaemonState` atomically stores applied state, PM holds, and bounded
  re-apply history; IPC constrains the Unix socket to mock 0600 or production
  0660/root:`tunerd`.
- SIGTERM/SIGINT stops the watchdog/server and forces fan auto for an
  emergency-locked GPU.

Citations: `daemon/tunerd.py:146`, `daemon/tunerd.py:203`, `daemon/tunerd.py:220`, `daemon/tunerd.py:254`, `daemon/state.py:64`, `daemon/state.py:80`, `daemon/ipc_server.py:223`

## Connected to

- **owns:** daemon startup/shutdown composition and hardware ownership.
- **owned-by:** launcher, `tunerd.service`, or direct daemon invocation.
- **joins:** [hardware driver boundary](hardware-driver-boundary.md), [runtime PM and eviction guard](runtime-pm-and-eviction-guard.md), and the IPC contract.
- **looks-like-but-is-not:** external `r9700-tunerd` is neither this daemon nor
  its state/service; it is an interlocked competing owner.

## If you change this

- **Hits:** service startup, socket access, crash recovery, all IPC clients,
  watchdog lifecycle, and sibling-daemon safety.
- **Does not hit:** GPU register/sysfs implementation details or a mock/fake
  test result becoming installed-runtime or physical-hardware evidence.

## Surfaces

| Surface | Role |
|---|---|
| `daemon/tunerd.py` | writes hardware only through selected driver |
| `daemon/ipc_server.py` | reads requests; dispatches controlled daemon actions |
| `daemon/state.py` | writes durable RadeonTune state |
| external `r9700-tunerd` | none; detected and refused when it owns the GPU |

## See

- Source: `daemon/tunerd.py`
- Source: `daemon/ipc_server.py`
- Source: `daemon/watchdog.py`
- Source: `daemon/state.py`
- Evidence: `tests/test_daemon_ipc.py:1` exercises a tmp-socket `--mock` daemon only.

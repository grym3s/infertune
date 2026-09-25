---
type: object
cluster: runtime
universe: live
status: verified
verified_at: 2026-09-23
branch: feat/pm-safe-vram-and-model-discovery
entity: run.py
---

# Launcher and lifecycle

`run.py` connects to an existing `tunerd` before it starts a child, then hands
the resolved endpoint and effective mock state to the unprivileged Qt client.

## Why this shape

One launcher owns duplicate-daemon avoidance and child cleanup; the client can
therefore reconnect without gaining hardware-write authority.

## Shape

- `run.py` resolves/probes the endpoint, distinguishes denied access from an
  absent daemon, and does not escalate into a second daemon on EACCES.
- Linux tries a privileged real daemon, otherwise visibly falls back to
  `tunerd --mock`; Windows has the corresponding elevated/fallback path.
- A launcher-owned child is terminated at GUI exit unless `--keep-daemon`.
- The installed system unit is real-hardware `tunerd`; the user unit is
  deliberately mock-only. The predecessor `r9700-tunerd` is not a launcher target.

Citations: `run.py:134`, `run.py:188`, `run.py:267`, `run.py:307`, `client/app.py:71`, `packaging/tunerd.service:6`, `packaging/tunerd-user.service:12`

## Connected to

- **owns:** endpoint probe, optional child lifecycle, GUI argument forwarding.
- **owned-by:** source invocation, installed desktop entry, or systemd.
- **joins:** [daemon control plane](daemon-control-plane.md) and the Qt client.
- **looks-like-but-is-not:** `r9700-tunerd` is the earlier InferTune GPU owner;
  it is detected by this project's daemon, never launched as RadeonTune.

## If you change this

- **Hits:** endpoint selection, privilege/fallback messaging, GUI connection,
  child shutdown, packaging smoke paths.
- **Does not hit:** IPC method semantics, driver mutations, or predecessor
  `r9700-tunerd` lifecycle.

## Surfaces

| Surface | Role |
|---|---|
| `run.py` | reads endpoint; may start/stop this project's daemon |
| desktop client | reads daemon through IPC; no hardware write |
| `tunerd.service` | starts privileged real `tunerd` |
| `tunerd-user.service` | starts mock-only user daemon |

## See

- Source: `run.py`
- Source: `client/app.py`
- Source: `daemon/tunerd.py`
- Source: `packaging/tunerd.service`
- Evidence: `tests/test_full_app.py:1` is offscreen live-`--mock` proof, not installed or physical-hardware proof.

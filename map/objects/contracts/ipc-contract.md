---
type: object
cluster: contracts
universe: live
status: verified
verified_at: 2026-09-23
branch: feat/pm-safe-vram-and-model-discovery
entity: shared/protocol.py
---

# IPC contract

`shared/protocol.py` is the single code authority for the newline-framed
JSON-RPC 2.0 messages shared by RadeonTune clients and `tunerd`.

## Why this shape

One typed wire vocabulary keeps an unprivileged client from depending on a
daemon implementation detail, while preserving structured failures and
read-back state across the privilege boundary.

## Shape

- One UTF-8 JSON object per newline-delimited message, capped at 1 MiB;
  malformed, non-object, or oversized input is a framing error.
  Citations: `shared/protocol.py:26`, `shared/protocol.py:35`, `shared/protocol.py:50`
- `REQUEST_METHODS` names client-to-daemon calls; `NOTIFICATION_METHODS` names
  id-less daemon events. Requests, results, errors, and notifications are
  constructed as JSON-RPC 2.0 objects.
  Citations: `shared/protocol.py:86`, `shared/protocol.py:114`, `shared/protocol.py:144`, `shared/protocol.py:150`, `shared/protocol.py:996`
- `JsonRpcError` carries numeric code, message, and optional structured data;
  typed models serialize with `to_dict()` and reconstruct with `from_dict()`.
  Citations: `shared/protocol.py:174`, `shared/protocol.py:198`, `shared/protocol.py:260`, `shared/protocol.py:589`, `shared/protocol.py:684`
- `Limits.source` distinguishes live, cached, and unknown values; optional
  state and telemetry fields preserve absence as unknown rather than a guess.
  Citations: `shared/protocol.py:423`, `shared/protocol.py:435`, `shared/protocol.py:617`, `shared/protocol.py:696`

## Connected to

- **owns:** method names, notification names, error codes, framing, endpoint
  resolution, and all wire data models.
- **owned-by:** `shared/protocol.py`.
- **joins:** `client/ipc_client.py` request/notification handling and
  `daemon/ipc_server.py` dispatch.
- **looks-like-but-is-not:** `docs/PROTOCOL.md` is the rendered companion;
  daemon dispatch and socket permissions are runtime implementation, not this
  contract.

## If you change this

- **Hits:** direct importers in `client/`, `daemon/`, drivers, and shared
  policy/profile/preset modules: `client/ipc_client.py`, `client/cli.py`,
  `shared/safety.py`, `shared/profiles.py`, `shared/fan_presets.py`,
  `daemon/config.py`, `daemon/state.py`, `daemon/tunerd.py`,
  `daemon/ipc_server.py`, and `daemon/drivers/`. It also hits protocol tests
  and the rendered protocol companion. The server directly decodes, validates
  params, dispatches methods, and returns contract errors/results.
  Citations: `daemon/ipc_server.py:197`, `daemon/ipc_server.py:340`, `daemon/ipc_server.py:347`
- **Does not hit:** the numeric meaning of hardware limits or pure safety
  decisions unless a protocol type/error they import changes; policy remains
  owned by `shared/safety.py` below the transport boundary.

## Surfaces

| Surface | Role |
|---|---|
| `client/ipc_client.py` | writes requests; reads results, errors, and notifications |
| `daemon/ipc_server.py` | reads requests; writes results, errors, and notifications |
| `shared/protocol.py` | owns serialization, parsing, names, errors, and models |
| `docs/PROTOCOL.md` | companion documentation; not code authority |

## See

- Source: `shared/protocol.py`
- Tests: `tests/test_protocol.py`
- Companion: `docs/PROTOCOL.md`

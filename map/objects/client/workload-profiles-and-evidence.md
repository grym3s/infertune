---
type: object
cluster: client
universe: live
status: verified
verified_at: 2026-09-23
branch: feat/pm-safe-vram-and-model-discovery
entity: client/workload.py
---

# Workload, profiles, and evidence

The wired workload page combines model-server discovery and Binner sweeps;
profiles preserve daemon-owned tuning settings, while several evidence helpers
remain library/test-only rather than automatic product behavior.

## Why this shape

Throughput is client-side workload evidence, not a GPU control path. The Binner
uses a separate IPC client to sequence daemon-approved offsets and telemetry,
and its source adapters only read HTTP/files. A missing measurement stays
`None`, preventing “unmeasured” from becoming a fabricated zero.

## Shape

- `ModelsPage` is wired into the Workload page and, by default, scans candidate
  listeners in a Qt thread-pool; `ModelServerScanner` reports only identified
  model servers and never accesses the daemon or render node.
  Citations: `client/ui/main_window.py:595`, `client/ui/main_window.py:608`, `client/ui/widgets/models_page.py:121`, `client/models.py:1`
- `BinnerPage` builds a `BinnerRunner` from user settings and can save its
  returned profile through `save_profile`; the save acknowledgement explicitly
  is not a device read-back or an apply.
  Citations: `client/ui/widgets/binner_page.py:202`, `client/ui/widgets/binner_page.py:307`
- `BinnerRunner` has its own asynchronous daemon connection, applies offsets
  with `wake: True`, samples telemetry, restores the last stable offset, and
  atomically persists a sweep JSON record with the generated profile.
  Citations: `client/binner.py:199`, `client/binner.py:296`, `client/binner.py:406`, `client/binner.py:641`
- `ThroughputSource` adapters parse llama.cpp/vLLM counters or a user-written
  file; they only measure, never drive a workload or touch a driver.
  Citations: `client/workload.py:1`, `client/workload.py:181`, `client/workload.py:608`
- The daemon wires `ProfileStore` for persisted profiles. Profile provenance
  selection, workload classification/switch rules, ledger, regression,
  volatility, auto-revert, analysis, and reporting are helper-only today:
  no production path invokes an automatic workload-switch or a
  ledger/report/regression/volatility/auto-revert pipeline.
  Citations: `daemon/state.py:21`, `shared/profiles.py:333`, `shared/profiles.py:521`, `shared/ledger.py:1`, `client/regression.py:103`, `client/volatility.py:36`, `client/autorevert.py:381`, `client/report.py:520`

## Connected to

- **owns:** workload measurement adapters, model-server observation, Binner
  results/profile proposal, and helper-only evidence formats/decisions.
- **owned-by:** the desktop Workload page and the daemon's profile RPC/store.
- **joins:** [desktop and CLI](desktop-and-cli.md),
  [IPC contract](../contracts/ipc-contract.md),
  [safety contract](../contracts/safety-contract.md), and
  [test/acceptance evidence](../delivery/test-and-acceptance-evidence.md).
- **looks-like-but-is-not:** Binner's persisted sweep/profile is measurement
  evidence, not physical-card verification; the Models scan is HTTP/procfs
  observation, not GPU discovery; helper-only rules do not cause a profile
  apply until an integration calls them.

## If you change this

- **Hits:** Workload-page composition and Binner controls
  (`client/ui/main_window.py:608`, `client/ui/widgets/binner_page.py:202`);
  sweep sequencing/restore and its JSON schema (`client/binner.py:296`,
  `client/binner.py:641`); throughput adapter semantics (`client/workload.py:181`);
  model-scan identity/budgets (`client/models.py:105`); profile provenance or
  helper-only workload selection (`shared/profiles.py:333`, `shared/profiles.py:606`).
- **Does not hit:** direct driver policy or hardware safety limits; those are
  daemon-owned. Editing a helper-only module does not change live behavior
  without first wiring it into a client or daemon path.

## Surfaces

| Surface | Role |
|---|---|
| Workload page | Wires Models, Headroom, and Binner widgets; starts scans/sweeps on user action. |
| model servers | Read-only HTTP identity, slot, and model evidence. |
| Binner | Requests daemon operations and records client-measured sweep evidence. |
| daemon profile store | Persists/returns profiles; only daemon application mutates device state. |
| helper modules | Pure or file-format utilities; currently not auto-invoked by production flows. |

## See

- Source: `client/workload.py:181`
- Source: `client/binner.py:199`
- Source: `client/models.py:1`
- Source: `shared/profiles.py:333`
- Source: `shared/ledger.py:1`
- Tests: `tests/test_workload.py`, `tests/test_binner.py`, `tests/test_models.py`, `tests/test_profiles_evidence.py`

# Task 1 Workload Identity Review Repair

## Scope

Only the typed evidence and workload identity models and their focused tests
changed. No services, installation state, hardware controls, or acceptance
ledger entries changed.

## Corrected guarantees

- `EvidenceDatum` distinguishes available, partial, stale, unavailable, and
  blocked observations without allowing contradictory value/reason pairs. Its
  carried value is immutable, finite where numeric, and recursively safe for
  JSON export.
- `ProcessIdentity`, model-file evidence, and GPU correlation reject
  contradictory availability claims. Process evidence can carry only a
  `ProcessIdentity` when non-null.
- Workload model IDs are immutable tuples (list input is normalized), all
  explicit endpoint/adapter/server/throughput strings are required, and every
  model's `to_dict()` is JSON serializable.

## Test evidence

- Red replay at `6f927dd936cb83c8dbd810e39ebf1cfefaf6c70e`: 15 failed, 18 passed.
- Green focused run: 33 passed, 1 pre-existing pytest configuration warning.
- Full-suite isolated run with the declared GUI/test dependencies: 936 passed,
  17 skipped in 58.00 seconds.

The final commit SHA is reported with the delivery of this repair.

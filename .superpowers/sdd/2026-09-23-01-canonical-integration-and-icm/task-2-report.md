# Task 2 implementer report

## Final design

The installer treats a running legacy `r9700-tunerd.service` as an explicit,
fail-closed ownership-transfer transaction. Before stopping it, the installer
requires one—and only one—exact PCI BDF from the legacy state file. That BDF
must exist in the supplied sysfs tree, be AMD (`0x1002`), be a display-class
device, and have a readable `power/control=on`. It does not enumerate or
adopt other AMD devices or independent operator pins.

The transaction has exactly one durable protocol: `DaemonState` stores both
the handover record and transaction-tagged PM ownership in one atomically
renamed `state.json`. `daemon.handover` is only the installer CLI for
creating/revoking that state transaction; the obsolete separate-manifest API
was removed. A watchdog claim is idempotent for its same tagged transaction,
cannot overwrite an existing normal owner, and normal release removes the
corresponding claimed transaction entry so a later retry cannot claim a new
foreign/operator pin.

On rollback, the installer stops and verifies the replacement before it
revokes the transaction, restores the exact pre-held device, and restarts the
legacy writer. Transaction revocation removes only PM records tagged by that
transaction; normal PM ownership remains intact.

## Integrated and correction commits

- Readiness integration/reconciliation: `2b2c4d5`, `ce558f0`, `e0345d1`,
  `fde05e7`, `c24be9e`.
- Eviction/PM integration/reconciliation: `2f60393`, `f210db7`, `3e28891`,
  `eba4d71`, `b829cec`, `13f1ce2`.
- First review corrections: `9ad0ddb`, `c292e78`, `88c7dee`, `eab0e48`.
- Second-review completion: `e580baf28cfe0bee02d979219599ecd5fb14e61f`
  (`fix: harden legacy PM handover evidence`).

`559099d` was verified as an ancestor of `d53fe41`; the duplicate
`wt/t_549fa357` readiness branch was not separately integrated.

## Review-fix resolution

- Negative fake-system cases cover absent legacy state, malformed, ambiguous,
  and invalid PCI evidence, absent sysfs device, wrong vendor, non-display
  class, and missing/unreadable `power/control`. Every case aborts before a
  legacy stop or replacement start.
- A mixed-device fake-system handover transfers only the exact legacy AMD
  display GPU; unrelated AMD/non-GPU `on` pins are absent from handover and
  readiness arguments and remain unchanged.
- State/API coverage proves a claim persists atomically with its transaction,
  is idempotent across a crash/retry, and is removed after normal release;
  stale data cannot claim a later foreign hold.
- State/API rollback coverage proves that after replacement stop, revocation
  removes the transaction and only its tagged PM hold while an unrelated
  normal hold survives. Installer integration coverage pins the no-overlap
  stop-before-legacy-restart order.

## Verification

Executed exactly:

```
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_guard_readiness.py tests/test_install_handover.py tests/test_daemon_startup_asleep.py tests/test_headroom.py tests/test_evict_guard.py tests/test_watchdog.py tests/test_pm_idle_safety.py tests/test_linux_driver.py tests/test_interlock.py
```

Result: `332 passed in 47.42s`.

Also passed after the final red/green change: the focused handover/state set
(`11 passed`) plus `bash -n packaging/install-linux.sh` and `git diff --check`.

## Final state and residual limitations

Final Task 2 implementation HEAD:
`e580baf28cfe0bee02d979219599ecd5fb14e61f`.

This is hermetic fake-system evidence, not proof on the target GPU or a real
systemd installation. RadeonTune remains uninstalled. The external
`/usr/local/sbin/r9700-tunerd watch` process was neither stopped nor altered.
The user-owned untracked `docs/UI-REDESIGN-SPEC-2026-09-09.md` remains
untouched.

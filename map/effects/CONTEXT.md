# Change-impact catalog

Use this only to route an edit. Source remains authoritative: classify the
target with [the map context](../CONTEXT.md), open the named object card first,
then follow the listed process and evidence links. Do not infer a higher
evidence class from a lower one.

| Change group | Open first | Then inspect first-order effects |
|---|---|---|
| Protocol, framing, models, errors | [IPC contract](../objects/contracts/ipc-contract.md) | Direct importers in `client/`, `daemon/`, drivers, `shared/safety.py`, `shared/profiles.py`, and `shared/fan_presets.py`; then [tune/read-back](../processes/tune-validate-readback.md), [start/connect](../processes/start-connect-subscribe.md), [protocol tests](../../tests/test_protocol.py), and [protocol companion](../../docs/PROTOCOL.md). |
| Limits, thermal/fan policy, guard decisions | [Safety contract](../objects/contracts/safety-contract.md) | [Tune/read-back](../processes/tune-validate-readback.md), [PM hold/release](../processes/runtime-pm-hold-release.md), [safety tests](../../tests/test_safety.py), [eviction tests](../../tests/test_evict_guard.py), and [safety companion](../../docs/SAFETY.md). |
| Daemon lifecycle, durable state, socket IPC | [Daemon control plane](../objects/runtime/daemon-control-plane.md) | [Watchdog/interlock](../processes/watchdog-and-sibling-interlock.md), [start/connect](../processes/start-connect-subscribe.md), [daemon IPC tests](../../tests/test_daemon_ipc.py), [launcher](../objects/runtime/launcher-and-lifecycle.md), and [system unit](../../packaging/tunerd.service). |
| Linux/Windows/mock drivers, sysfs or procfs | [Hardware driver boundary](../objects/runtime/hardware-driver-boundary.md) | [Tune/read-back](../processes/tune-validate-readback.md), [PM hold/release](../processes/runtime-pm-hold-release.md), [driver tests](../../tests/test_linux_driver.py), [startup-asleep tests](../../tests/test_daemon_startup_asleep.py), and [acceptance model](../../docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md). |
| Runtime PM, watchdog, wake recovery, eviction guard | [Runtime PM and eviction guard](../objects/runtime/runtime-pm-and-eviction-guard.md) | `daemon/tunerd.py` composition and `daemon/ipc_server.py` → `client/ipc_client.py` → `client/ui/main_window.py` plus watchdog-event UI/Binner consumers; inspect `daemon/readiness.py` and the transaction-tagged `daemon/state.py` handover path before changing installer ownership transfer; then [PM hold/release](../processes/runtime-pm-hold-release.md), [watchdog/interlock](../processes/watchdog-and-sibling-interlock.md), [eviction tests](../../tests/test_evict_guard.py), [handover tests](../../tests/test_install_handover.py), and [safety contract](../objects/contracts/safety-contract.md). |
| GUI, CLI, tray, bridge, or app detection | [Desktop and CLI](../objects/client/desktop-and-cli.md) | [Start/connect](../processes/start-connect-subscribe.md), [tune/read-back](../processes/tune-validate-readback.md), [CLI tests](../../tests/test_cli.py), [bridge tests](../../tests/test_ipc_bridge.py), [full-app tests](../../tests/test_full_app.py), and [launcher](../objects/runtime/launcher-and-lifecycle.md). |
| Workload scanner, Binner, profiles, or evidence helpers | [Workload, profiles, and evidence](../objects/client/workload-profiles-and-evidence.md) | [Benchmark/profile](../processes/benchmark-to-saved-profile.md), [workload tests](../../tests/test_workload.py), [Binner tests](../../tests/test_binner.py), [model tests](../../tests/test_models.py), and [profile/evidence tests](../../tests/test_profiles_evidence.py). |
| Test doubles, test selection, or acceptance claims | [Test and acceptance evidence](../objects/delivery/test-and-acceptance-evidence.md) | [Test/hardware acceptance](../processes/test-and-hardware-acceptance.md), [pytest configuration](../../pyproject.toml), [architecture evidence boundary](../../docs/ARCHITECTURE.md), and [release acceptance model](../../docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md). |
| Linux/user install, uninstall, Flatpak, Windows, dependencies | [Packaging and installation](../objects/delivery/packaging-and-installation.md) | [Package install/uninstall](../processes/package-install-uninstall.md), packaging tests and inputs, plus operator commands in [README](../../README.md), [user guide](../../docs/USER-GUIDE.md), and [acceptance procedure](../../docs/ACCEPTANCE-RADEONTUNE.md). |
| README, operator procedure, release/design narrative | [Operator and project records](../objects/delivery/operator-and-project-records.md) | [Test/hardware acceptance](../processes/test-and-hardware-acceptance.md), [README](../../README.md), [acceptance procedure](../../docs/ACCEPTANCE-RADEONTUNE.md), [build report](../../docs/BUILD-REPORT-2026-09-05.md), and [release design](../../docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md). Reconcile narrative to code; preserve leftover evidence as historical. |
| `run.py`, launch/reuse/fallback, service handoff | [Launcher and lifecycle](../objects/runtime/launcher-and-lifecycle.md) | [Start/connect](../processes/start-connect-subscribe.md), [package install/uninstall](../processes/package-install-uninstall.md), [full-app tests](../../tests/test_full_app.py), [system unit](../../packaging/tunerd.service), and [user unit](../../packaging/tunerd-user.service). |
| `.worktrees/` snapshots or archive/removal work | [Map context](../CONTEXT.md) | Classify the target there before opening any source-owned card. |

## External-consumer boundary

- Active `r9700-tunerd` is a separate runtime owner, not a RadeonTune path
  consumer; open [watchdog/interlock](../processes/watchdog-and-sibling-interlock.md)
  before changing related detection or ownership behavior.
- Codex/session logs are historical references, not runtime path consumers.
- Canonical absolute paths used by a final installation are release evidence,
  not source authority; route installation changes through
  [packaging and installation](../objects/delivery/packaging-and-installation.md).

---
type: process
universe: live
status: verified
verified_at: 2026-09-26
branch: main
consumes: [../objects/delivery/packaging-and-installation.md, ../objects/runtime/launcher-and-lifecycle.md]
produces: [../objects/delivery/test-and-acceptance-evidence.md]
---

# Package install and uninstall

InferTune's RadeonTune successor uses a verified release stage for the Linux
system install, with explicit handover from the earlier R9700 service. The
user install remains mock-only. Windows beta has its own package lifecycle.

## Input → Movement → Output

`tools/build_release.py` builds from a clean commit and records provenance.
`tools/verify_release.py` verifies the stage. `packaging/install-linux.sh`
requires `--release-stage` and `--version` for the normal privileged path;
`packaging/release/coordinator.py` prepares a versioned release, switches the
`current` symlink, checks health, and rolls back failures. `--source-dev` is
an explicit mutable developer path. `packaging/uninstall-linux.sh` removes
owned files with dry-run and state-retention options.

## Why this shape

The privileged daemon alone writes GPU state. Package verification precedes
service or hardware contact. The controller service is optional and shares a
single lease with the desktop, while a legacy R9700 handover keeps a bounded
rollback path.

## Steps

1. **Build and verify.** Build a candidate from a clean commit; verify its
   manifest, hashes, dependency lock, and package inputs. Citations:
   `tools/build_release.py`, `tools/verify_release.py`.
2. **Prepare.** Validate root, interpreter, release stage/version, destination,
   service state, and any exact-GPU legacy handover preconditions. Construct
   the new version under the release prefix before stopping the current
   service. Citations: `packaging/install-linux.sh`,
   `packaging/release/coordinator.py`.
3. **Activate.** Stop the old GPU writer before starting `tunerd`; switch the
   version link, require daemon readiness and guard health, and restore the
   previous owner/version on failure. Preserve an acceptance receipt. Citations:
   `packaging/install-linux.sh`, `packaging/release/coordinator.py`.
4. **Remove.** Preview with `--dry-run` or uninstall scoped service, desktop,
   and release files; `--keep-data` retains the state directory. The user
   installer removes only its XDG targets. Citations:
   `packaging/uninstall-linux.sh`, `packaging/install-user.sh`.
5. **Prove.** Simulated-root lifecycle and package tests establish script
   behavior. The installed host, physical R9700 matrix, and real Windows
   service/ADLX gates need separate acceptance records. Citations:
   `tests/package_sandbox.py`, `docs/acceptance/`.

## If you change this

- **Hits:** release manifest and lock, unit paths, rollback, group/socket
  access, desktop assets, uninstall scope, and acceptance evidence.
- **Does not hit:** daemon safety limits or direct hardware access by the
  desktop/controller. Windows and Flatpak retain independent acceptance.

## Surfaces

| Surface | Role |
|---|---|
| Linux release builder/verifier | Produces and validates immutable candidate evidence. |
| Linux system installer | Prepares and activates a versioned privileged daemon. |
| Optional controller service | Runs unprivileged mode policy under one lease. |
| Linux system uninstaller | Removes scoped owned targets or retains data. |
| User installer | Creates mock-only user files. |
| Windows beta package | Separate ZIP, SCM, pipe, upgrade, rollback, and uninstall path. |

## See

- Objects: [packaging and installation](../objects/delivery/packaging-and-installation.md)
- Objects: [launcher and lifecycle](../objects/runtime/launcher-and-lifecycle.md)
- Objects: [test and acceptance evidence](../objects/delivery/test-and-acceptance-evidence.md)
- Source: `packaging/install-linux.sh`
- Source: `packaging/install-user.sh`
- Source: `packaging/uninstall-linux.sh`

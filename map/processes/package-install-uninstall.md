---
type: process
universe: live
status: verified
verified_at: 2026-09-23
branch: feat/pm-safe-vram-and-model-discovery
consumes: [../objects/delivery/packaging-and-installation.md, ../objects/runtime/launcher-and-lifecycle.md]
produces: [../objects/delivery/test-and-acceptance-evidence.md]
---

# Package install and uninstall

Linux installer entry points turn a checked-out source tree into either a
privileged system service or a mock-only user session; their matching removal
paths remove only the paths they own.

## Input → Movement → Output

`packaging/install-linux.sh` accepts root and an optional destination prefix,
then provisions the real-hardware system installation. `packaging/install-user.sh`
accepts a non-root user and creates a user-local, deliberately mock-only
installation, or removes those user-local files with `--uninstall`.
`packaging/uninstall-linux.sh` accepts root and removes the system service and
owned files with dry-run, state-retention, and bounded-path protections.

## Why this shape

The system daemon alone has the service account, `tunerd` group, and sysfs
access required for real hardware; a user session cannot safely acquire those
permissions. Keeping the removal targets explicit prevents an installation
cleanup from widening into unrelated system or user files.

## Steps

1. **System install gates and access.** `packaging/install-linux.sh:115-118`
   rejects non-root callers; `packaging/install-linux.sh:359-372` creates or
   reuses the `tunerd` group and adds the invoking sudo user, whose new group
   membership requires a new login session.
2. **System install tree and unit.** `packaging/install-linux.sh:374-404`
   copies selected source inputs to the requested prefix, builds its venv, and
   creates `/var/lib/tunerd` with `root:tunerd` ownership. `packaging/install-linux.sh:460-489`
   renders, reloads, enables, and restarts `tunerd.service`; its privileged
   command and runtime/state directories are defined by `packaging/tunerd.service:6-28`.
3. **Legacy-owner handover.** `packaging/install-linux.sh:156-176` accepts
   only one exact PCI BDF with readable AMD/display-class evidence and an
   existing `power/control=on` hold. When a live `r9700-tunerd.service` is
   detected, `packaging/install-linux.sh:411-454` creates the handover and
   stops the sibling before RadeonTune starts; `packaging/install-linux.sh:462-489`
   waits for readiness before retiring it. `packaging/install-linux.sh:235-273`
   stops RadeonTune before revoking only its transaction and restoring the
   legacy owner on rollback. This is fake-system/installer-test evidence, not
   a live maintenance-window proof.
4. **System desktop surface.** `packaging/install-linux.sh:491-519` installs
   the icon and a launcher with the prefix substituted, then refreshes desktop
   and icon caches when their helpers are present. The resulting launcher starts
   the installed `run.py`, which connects to an existing daemon before trying a
   child (`run.py:267-333`).
5. **User install is mock-only.** `packaging/install-user.sh:32-46` rejects
   root and derives its XDG data/config destinations. `packaging/install-user.sh:67-82`
   copies the same selected sources and installs a private venv; `packaging/install-user.sh:84-96`
   renders but does not enable or start the user unit. That unit always invokes
   `tunerd --mock`, because the user session has no sysfs write access
   (`packaging/tunerd-user.service:7-20`). `packaging/install-user.sh:98-120`
   writes its desktop assets and tells the owner how to opt in.
6. **User uninstall.** `packaging/install-user.sh:52-62` removes its XDG
   prefix, desktop entry, icon, and user unit only, then tells the owner to
   disable a previously enabled user service before retrying. It does not stop
   or delete the service itself.
7. **System uninstall validation.** `packaging/uninstall-linux.sh:76-125`
   parses `--prefix`, `--dry-run`, and `--keep-data`, requires root, and rejects
   empty or `/` targets. `packaging/uninstall-linux.sh:127-143` treats absent
   paths as a successful no-op and makes dry-run report without mutation.
8. **System uninstall effects.** `packaging/uninstall-linux.sh:151-210`
   stops/disables and removes this `tunerd.service`, reloads systemd, removes
   the configured application/runtime/desktop/icon paths, refreshes caches,
   and either removes or preserves the state directory. `packaging/uninstall-linux.sh:213-270`
   removes only `SUDO_USER` from `tunerd` and deletes the group only when no
   members remain.
9. **Current proof boundary.** `tests/test_packaging_uninstall.py:263-278`
   proves dry-run behavior in a throwaway tree, while
   `tests/test_packaging_uninstall.py:285-363` proves simulated-root scoped
   removal, preserved unrelated files, `--keep-data`, and idempotence. This is
   script behavior, not a fresh host installation or hardware acceptance.

## If you change this

- **Hits:** Linux install destinations, service lifecycle, `tunerd` group and
  socket access, desktop integration, owned-file removal, and packaging tests.
- **Does not hit:** daemon safety/IPC semantics or the external
  `r9700-tunerd` lifecycle. Windows installation is not an accepted process:
  `packaging/windows/install-service.ps1:48-115` is an input script, but the
  release design requires a real SCM host plus install/upgrade/uninstall and
  hardware acceptance (`docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md:223-226`).
  Flatpak is likewise a manifest, not a verified install: it only locates an
  already-running host daemon (`packaging/flatpak/io.github.radeontune.RadeonTune.yml:36-44`)
  and was not built (`docs/BUILD-REPORT-2026-09-05.md:54-63`).

## Surfaces

| Surface | Role |
|---|---|
| Linux system installer | Creates the privileged service, group, state, and shared desktop assets. |
| Linux system uninstaller | Removes only configured RadeonTune targets; can preview or retain state. |
| Linux user installer | Creates user-local GUI/mock files and an opt-in mock user unit. |
| Linux user uninstall | Removes installed user-local files; owner disables an enabled unit. |
| Flatpak manifest | Sandboxed GUI input; host daemon connection and build are unaccepted. |
| Windows PowerShell script | Installer input; no accepted SCM or hardware lifecycle proof. |

## See

- Objects: [packaging and installation](../objects/delivery/packaging-and-installation.md)
- Objects: [launcher and lifecycle](../objects/runtime/launcher-and-lifecycle.md)
- Objects: [test and acceptance evidence](../objects/delivery/test-and-acceptance-evidence.md)
- Source: `packaging/install-linux.sh`
- Source: `packaging/install-user.sh`
- Source: `packaging/uninstall-linux.sh`

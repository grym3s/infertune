---
type: object
cluster: delivery
universe: live
status: verified
verified_at: 2026-09-23
branch: feat/pm-safe-vram-and-model-discovery
entity: packaging
---

# Packaging and installation

The source-owned Linux, user-session, Flatpak, and Windows packaging inputs
that define how RadeonTune may become installed software.

## Why this shape

Packaging crosses privilege, service, desktop, and filesystem boundaries; it
therefore belongs apart from application code and needs installed-environment
proof before it supports a release claim.

## Shape

- `pyproject.toml` defines the package and three console entry points.
  Citations: `pyproject.toml:5-10`, `pyproject.toml:26-32`.
- System Linux install copies source to `/opt/radeontune`, creates the group,
  installs/enables `tunerd.service`, and installs desktop assets.  If a live
  legacy `r9700-tunerd.service` owns a held exact GPU, an explicit
  `--handover-legacy` transaction preserves that hold, starts the replacement
  only after the sibling is down, and requires guard readiness; rollback stops
  the replacement before restoring the legacy owner. Citations:
  `packaging/install-linux.sh:359-404`, `packaging/install-linux.sh:411-489`,
  `packaging/install-linux.sh:491-519`; rollback is
  `packaging/install-linux.sh:235-273`.
- The system unit runs the privileged daemon from `/opt/radeontune`; the user
  unit is deliberately mock-only. Citations: `packaging/tunerd.service:6-24`,
  `packaging/tunerd-user.service:12-20`.
- System uninstall has root, dry-run, keep-data, idempotence, and bounded-path
  guards. Citations: `packaging/uninstall-linux.sh:1-25`,
  `packaging/uninstall-linux.sh:106-127`.
- Flatpak and Windows installer inputs exist, but their runtime acceptance is
  separate. Citation: `docs/ARCHITECTURE.md:78-85`.

## Connected to

- **owns:** install/uninstall scripts, units, desktop metadata, icon, Flatpak,
  Windows installer, and frozen entry points.
- **owned-by:** repository delivery sources; a package manager or systemd owns
  effects only after an install executes.
- **joins:** `map/objects/runtime/launcher-and-lifecycle.md`,
  `map/objects/delivery/test-and-acceptance-evidence.md`.
- **looks-like-but-is-not:** an installer script, manifest, or simulated-root
  test is not a fresh installed-service or Windows acceptance result.

## If you change this

- **Hits:** installation paths, service lifecycle, socket/permission behavior,
  desktop entry/icon, removal behavior, packaging tests, and operator commands
  in `README.md`, `docs/USER-GUIDE.md`, and
  `docs/ACCEPTANCE-RADEONTUNE.md`.
- **Does not hit:** daemon safety rules or client hardware access; only
  `tunerd` writes hardware. Citation: `README.md:11-16`.

## Surfaces

| Surface | Role |
|---|---|
| Linux system installer | writes `/opt`, systemd, group, desktop assets |
| User installer | installs an unprivileged mock-oriented session |
| Flatpak/Windows inputs | declare alternate delivery paths; require separate proof |
| Uninstaller | removes only its configured RadeonTune targets |

## See

- Source: `packaging/install-linux.sh:359-404`
- Source: `packaging/install-linux.sh:411-489`
- Source: `packaging/uninstall-linux.sh:146-200`
- Source: `tests/test_packaging_uninstall.py:285-314`
- Acceptance gates: `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md:296-306`

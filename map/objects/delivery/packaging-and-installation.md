---
type: object
cluster: delivery
universe: live
status: verified
verified_at: 2026-09-26
branch: main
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
- A normal system install requires `--release-stage` and `--version`. The
  verifier checks the build manifest before activation. The coordinator stages
  immutable versioned releases and switches `current` with rollback and health
  checks. `--source-dev` is the explicit mutable developer path. Citations:
  `packaging/install-linux.sh`, `packaging/release/coordinator.py`,
  `tools/verify_release.py`.
- The Linux system unit runs the privileged daemon from the active release;
  an optional user controller service owns mode policy under a lease. The user
  daemon unit is mock-only. Citations: `packaging/tunerd.service`,
  `packaging/radeontune-controller.service`, `packaging/tunerd-user.service`.
- A handover from live `r9700-tunerd.service` remains an explicit transaction:
  stop old writer, activate replacement, prove readiness and guard, then
  retain rollback evidence. Citation: `packaging/install-linux.sh`.
- System uninstall has root, dry-run, keep-data, idempotence, and bounded-path
  guards. Citations: `packaging/uninstall-linux.sh:1-25`,
  `packaging/uninstall-linux.sh:106-127`.
- Windows beta ZIP and PowerShell install/rollback/uninstall inputs exist;
  actual Windows service/pipe/ADLX acceptance is still pending. Citations:
  `tools/build_windows_release.py`, `packaging/windows/install-service.ps1`,
  `docs/acceptance/windows-beta.md`.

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
| Linux system installer | verifies a release stage, writes versioned `/opt` tree and service assets |
| User installer | installs an unprivileged mock-oriented session |
| Flatpak/Windows inputs | declare alternate delivery paths; require separate proof |
| Uninstaller | removes only its configured RadeonTune targets |

## See

- Source: `packaging/install-linux.sh`
- Source: `packaging/release/coordinator.py`
- Source: `packaging/uninstall-linux.sh`
- Source: `tools/build_release.py`
- Acceptance gates: `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md:296-306`

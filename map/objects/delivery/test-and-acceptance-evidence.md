---
type: object
cluster: delivery
universe: live
status: verified
verified_at: 2026-09-26
branch: main
entity: tests
---

# Test and acceptance evidence

The proof ladder that says what a RadeonTune result establishes, without
promoting mock or historical evidence into installed or physical-card proof.

## Why this shape

Tests, packaging checks, and live-card acceptance have different owners and
failure modes. Keeping their evidence classes separate prevents a green Qt
offscreen run from being reported as a real GPU, installer, or Windows result.

## Shape

- Static/schema and pure-unit proof live in `tests/`; the project declares that
  suite as its test path. Citations: `pyproject.toml:34-36`.
- Mock-driver and fake-sysfs integration exercise a real local socket or fake
  tree; they are not hardware. Citations: `docs/ARCHITECTURE.md:69-74`.
- Offscreen GUI evidence starts a mock daemon, drives widgets, verifies
  read-back, and writes generated captures under `build/screenshots/`.
  Citations: `tests/test_full_app.py:1-7`, `tests/test_full_app.py:100-154`.
- Packaging/uninstall tests use a throwaway tree and simulated root; they prove
  scoped script behavior, not an installed host. Citations:
  `tests/test_packaging_uninstall.py:263-278`,
  `tests/test_packaging_uninstall.py:285-314`.
- Installed service/socket/permission and physical Linux or Windows/ADLX proof
  require their own captured acceptance evidence. Citations:
  `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md:267-282`.
- Release provenance binds a clean source commit to a wheel, frozen build,
  hashes, manifest, SBOM, and verification report. A hash-linked acceptance
  ledger records each gate without treating a pending gate as a pass.
  Citations: `tools/build_release.py`, `tools/verify_release.py`,
  `docs/acceptance/`, `tests/test_release_provenance.py`.
- UI captures cover 100%, 150%, and 200% scale and conflicting/degraded
  states. Those captures prove layout and text visibility in an offscreen mock
  session only. Citations: `tests/ui_acceptance.py`,
  `tests/test_ui_scale_acceptance.py`.

## Connected to

- **owns:** evidence-class vocabulary and the release-claim boundary.
- **owned-by:** `tests/`, acceptance procedure, and release design; no map card
  owns test behavior.
- **joins:** `map/objects/runtime/hardware-driver-boundary.md`,
  `map/objects/delivery/packaging-and-installation.md`.
- **looks-like-but-is-not:** a mock/offscreen pass is not installed-runtime or
  physical-hardware acceptance; fake ADLX tests are not Windows validation.

## If you change this

- **Hits:** relevant focused tests, the full-suite command, and the evidence
  class required before changing any release claim. The documented full-suite
  command is offscreen pytest. Citation: `README.md:252-255`.
- **Does not hit:** live hardware, system services, installed files, or a
  release merely by passing local tests.

## Surfaces

| Surface | Role |
|---|---|
| Developer/CI | runs static, unit, integration, and offscreen checks |
| Release owner | supplies verified package, installed, and physical acceptance artifacts |
| User | relies only on claims backed by the stated evidence class |

## See

- Source: `tests/test_full_app.py:1-7`
- Source: `tests/test_packaging_uninstall.py:285-314`
- Procedure (mixed: historical results plus unrun owner steps): `docs/ACCEPTANCE-RADEONTUNE.md:1-8`
- Design acceptance model: `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md:267-306`

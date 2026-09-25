---
type: process
universe: live
status: verified
verified_at: 2026-09-26
branch: main
consumes:
  - ../objects/delivery/test-and-acceptance-evidence.md
  - ../objects/runtime/hardware-driver-boundary.md
produces:
  - ../objects/delivery/test-and-acceptance-evidence.md
---

# Test and hardware acceptance

RadeonTune’s current checks produce class-scoped test evidence; a release or
hardware claim advances only when its own installed or physical evidence is
captured, not when a lower class passes.

## Input → Movement → Output

The input is a developer or release owner requesting confidence in a behavior.
The configured test suite exercises unit, mock-driver/fake-sysfs, offscreen UI,
and simulated-root packaging paths. A hash-linked acceptance ledger records
the outcome of each gate, while pending installed-service, physical Linux GPU,
and physical Windows/ADLX gates remain unpassed.

## Why this shape

The mocks deliberately substitute the driver and filesystem, while the GUI
uses Qt offscreen. Treating those runs as card, installer, permissions, or
Windows proof would make a release claim stronger than its evidence.

## Steps

1. `pyproject.toml:34-36` declares `tests` as pytest’s suite entry. The test
   architecture explicitly distinguishes mock driver/socket, fake sysfs, and
   offscreen Qt widget execution (`docs/ARCHITECTURE.md:69-76`).
2. `tests/test_binner.py:1-4` and `tests/test_binner.py:98-148` run a Binner
   sweep against `tunerd --mock`, checking persisted data and the mock-driver
   restored state. This produces mock/offscreen integration evidence only.
3. `tests/test_full_app.py:1-7` and `tests/test_full_app.py:48-154` drive real
   widgets against a mock daemon, verify mock read-backs, and generate local
   screenshots. This produces offscreen GUI evidence, not a display-server or
   physical-card result.
4. `tests/test_packaging_uninstall.py:263-278` and
   `tests/test_packaging_uninstall.py:285-314` exercise an isolated simulated
   root, including scoped removals. This produces script-behavior evidence, not
   host installation, service, ownership, or permission evidence.
5. `tools/build_release.py` assembles a clean-commit candidate and
   `tools/verify_release.py` checks its provenance. `tests/package_sandbox.py`
   exercises the isolated lifecycle. `tests/ui_acceptance.py` captures 100%,
   150%, and 200% offscreen layouts.
6. `shared/acceptance.py` and `tools/live_acceptance.py` write append-only,
   hash-linked receipts and reject skipped gates. The physical and final host
   runners remain pending until their actual maintenance and install windows.

## If you change this

- **Hits:** the focused test(s), full-suite selection, and the evidence class
  allowed in the resulting claim (`pyproject.toml:34-36`,
  `docs/ARCHITECTURE.md:69-76`).
- **Does not hit:** a host install, systemd service, real GPU mutation,
  physical telemetry correlation, hardware fallback, or Windows/ADLX behavior.
  Passing tests cannot reinstate RadeonTune or satisfy a physical release gate.

## Surfaces

| Surface | Role |
|---|---|
| Developer/CI | Runs static, unit, mock/fake-sysfs, offscreen, and simulated-root checks. |
| Release owner | Captures installed-runtime and physical-card evidence for the claim being made. |
| Linux GPU / Windows ADLX host | Supplies evidence not substitutable by test doubles. |

## See

- Objects: [test and acceptance evidence](../objects/delivery/test-and-acceptance-evidence.md), [hardware/driver boundary](../objects/runtime/hardware-driver-boundary.md)
- Source: `tests/test_full_app.py`, `tests/package_sandbox.py`
- Source: `shared/acceptance.py`, `tools/live_acceptance.py`
- Acceptance model: `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md:267`

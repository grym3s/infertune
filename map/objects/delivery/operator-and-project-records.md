---
type: object
cluster: delivery
universe: live
status: verified
verified_at: 2026-09-23
branch: feat/pm-safe-vram-and-model-discovery
entity: README.md
---

# Operator and project records

The guides, procedures, reports, roadmaps, and release design that route work
to source and label what is current, historical, proposed, or externally observed.

## Why this shape

Narrative records help an operator act, but code and tests remain authoritative.
Classifying record status prevents an old machine result or roadmap from silently
becoming a current source or release fact.

## Shape

- **Live guide:** `README.md` documents the product boundary and the current
  source/mock run and install paths. Citations: `README.md:3-25`,
  `README.md:40-107`.
- **Mixed procedure:** `docs/ACCEPTANCE-RADEONTUNE.md` retains prior agent-side
  results yet labels its owner hardware steps NOT RUN; use its steps, not its
  old status, for new acceptance. Citations:
  `docs/ACCEPTANCE-RADEONTUNE.md:5-8`,
  `docs/ACCEPTANCE-RADEONTUNE.md:16-33`.
- **Leftover report/roadmap:** the 2026-09-05 build report names old commits and
  historical mock/fake-binding limits; the roadmap is grounded in `main` at an
  older commit. Citations: `docs/BUILD-REPORT-2026-09-05.md:36-63`,
  `docs/ROADMAP-AI-FIRST.md:1-12`.
- **Proposed design record:** the `docs/superpowers/` design is an approved
  direction awaiting owner review, not executable product state.
  Citations: `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md:3-6`,
  `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md:17-20`.
- **External observation:** RadeonTune is currently uninstalled during this
  development phase; this is a deployment-state observation, never inferred
  from scripts or this card. The design sets the corresponding release gate.
  Citation: `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md:34-36`.

## Connected to

- **owns:** navigation and evidence-status labels for human records.
- **owned-by:** their individual Markdown files; source/tests own behavior.
- **joins:** `map/objects/delivery/test-and-acceptance-evidence.md`,
  `map/objects/delivery/packaging-and-installation.md`.
- **looks-like-but-is-not:** a report is not a current test run; a roadmap or
  untracked design is not an implementation; an installation observation is
  not a source fact.

## If you change this

- **Hits:** operator instructions, release claims, source citations, and the
  evidence required before reinstalling.
- **Does not hit:** runtime behavior, package contents, or hardware state
  without the cited source or a fresh external measurement.

## Surfaces

| Surface | Role |
|---|---|
| Operator | follows procedures and captures owner-only evidence |
| Developer | follows live source routes and updates records with code changes |
| Release owner | evaluates gates; does not substitute old reports for new proof |

## See

- Live guide: `README.md:241-258`
- Mixed procedure: `docs/ACCEPTANCE-RADEONTUNE.md:546-560`
- Leftover report: `docs/BUILD-REPORT-2026-09-05.md:54-63`
- Release design: `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md:284-306`

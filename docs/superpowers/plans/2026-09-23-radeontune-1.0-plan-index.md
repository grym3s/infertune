# RadeonTune 1.0 Implementation Plan Index

RadeonTune is the broader app in the owner's InferTune AMD Radeon AI workload
tuning product. The installed `r9700-tunerd` is its earlier R9700-specific
implementation and remains a separate hardware owner until the release
handover in plan 8.

**Approved design:** `docs/superpowers/specs/2026-09-23-radeontune-ai-first-1.0-design.md`

Execute these plans in order. Each slice must pass its focused tests and the
full offscreen suite before the next slice begins. Mock, offscreen, packaging,
installed-runtime, Linux hardware, and Windows hardware evidence remain
separate; a lower evidence class never satisfies a higher one.

1. `2026-09-23-01-canonical-integration-and-icm.md`
2. `2026-09-23-02-ai-workload-truth.md`
3. `2026-09-23-03-optimization-and-provenance.md`
4. `2026-09-23-04-mode-controller-and-tray.md`
5. `2026-09-23-05-accessibility-and-interface-acceptance.md`
6. `2026-09-23-06-transactional-delivery.md`
7. `2026-09-23-07-windows-beta-repair.md`
8. `2026-09-23-08-linux-release-acceptance-and-reinstall.md`

RadeonTune stays uninstalled through plans 1–7 and through the pre-install
portion of plan 8. Stopping the external `r9700-tunerd`, installing software,
or changing the live GPU requires the explicit maintenance/release gate in
plan 8.

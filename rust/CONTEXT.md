# rust/ — InferTune Rust lane (contract)

- **What it is:** the Rust workspace (`crates/`: infertune-core, infertuned,
  infertune-cli, infertune-tui, infertune-amdgpu) reconciled from the old
  standalone `infertune-rs` tree (commit 9676c65). Part of the radeontune
  repo; follow `../map/CLAUDE.md` for repo-wide routing.
- **Reads:** `BRIEF.md` / `BRIEF-DAEMON.md` / `BRIEF-RECONCILE.md` (task
  contracts), `GROUND-TRUTH.md` (live-sysfs acceptance values),
  `../docs/RUST-ARCHITECTURE.md`.
- **Does:** `cargo build --release && cargo test --release` in this dir;
  acceptance = `tools/verify_phase1.sh <cli>` (read-only, live hardware) and
  `tools/verify_daemon.py <socket>` (protocol v1.0). Mutations only via the
  sanctioned writer path (`INFERUNTD_CAP_WRITER`), guard-idle window only.
- **Writes:** `target/` (generated), evidence snippets into the current
  `../docs/HANDOFF-*.md`. `tools/legacy/` holds pre-reconcile verify scripts —
  reference only, they fail against the current interface.
- **Human check:** any live-hardware mutation run; release gating per
  `../docs/superpowers/plans/`.
- **Open items:** see `../docs/HANDOFF-2026-09-30-evening.md` (cap-writer
  exec bit + full-app live mutation test; Python suite re-run).

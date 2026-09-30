# Task: InferTune Rust Phase-1 kickoff (devices / capabilities / telemetry)

Repo: /run/media/grymes/T9/AI Folders/AI Project Folders/Infertune/radeontune
(git branch main @ 8d9cb17, clean except untracked docs/). Create everything under
`rust/` ONLY. Do not modify, move, or reformat any file outside `rust/`.

## Goal (from docs/RUST-ARCHITECTURE.md, "Phase 1" + "Initial implementation milestone")
A Cargo workspace at `rust/` with three crates:
- `infertune-core` — plain data types: `GpuInfo` (pci addr, vendor/device id, subsystem ids, drm card name, product name if known, is_igpu flag), `GpuCapabilities`, `Telemetry` (temperature, current gfx/mclk clocks, power draw, VRAM used/total, fan rpm, runtime-PM awake state).
- `infertune-amdgpu` — read-only discovery + telemetry by walking `/sys/bus/pci/devices/*` (filter vendor 0x1002, class 0x03xxxx) and each device's `drm/card*`, hwmon dirs. NO writes to /sys, ever.
- `infertune-cli` — binary `infertune-cli` with subcommands:
  - `devices` — one line per AMD GPU: card name, PCI addr, device id, human name (map 0x7551 → "Radeon AI PRO R9700 (gfx1201)", 0x1586 → "Radeon 8060S Graphics / Strix Halo iGPU (gfx1151)"), igpu/dgpu.
  - `capabilities <card>` — e.g. `capabilities card1`: which controls exist (pp_od_clk_voltage present?, power1_cap + range from power1_cap_min/max/default, fan control: pp_fan_speed_curve or fan*_auto presence, gpu_metrics file present + version byte, dpm states). Show ranges where readable.
  - `telemetry <card>` — one snapshot then `--watch` for continuous (1s). Read temps from the card's hwmon temp*_input (label-mapped like gpu edge/hotspot/junction if labels exist), clocks from pp_dpm_sclk current state, power from hwmon power1_input or device power1_average (µW → W), vram from `mem_info_vram_used/total`, fan rpm from fan*_input.
  - MUST NOT wake a runtime-suspended GPU: if `/sys/bus/pci/devices/<addr>/power/runtime_status` is `suspended` (and card's `device/power_state` is D3), report `runtime-suspended` for telemetry instead of forcing reads.

## Constraints
- stdlib only. NO external crates (no clap — hand-roll the 3-arg arg parsing; no serde). Keep dependency-free and offline-buildable.
- Read-only hardware access. Never open /dev/dri/*, no ioctl, no writes. This machine has a live production daemon owning the R9700 — a stray write or device open is a hard fail.
- Rust 1.98, edition 2021. `cargo`/`rustc` at ~/.local/bin (also on PATH).
- Layout exactly: `rust/Cargo.toml` (workspace), `rust/crates/infertune-core`, `rust/crates/infertune-amdgpu`, `rust/crates/infertune-cli`. `rust/README.md` with build/run commands. Add `rust/.gitignore` (target/).
- Unit tests: parsing helpers tested against fixture strings (don't require hardware); at least: PCI class/vendor filter logic, hwmon label mapping, power µW→W conversion, pp_dpm_sclk "0: 1200MHz *current" line parse, gpu_metrics version byte.

## Acceptance (run these, they must pass)
1. `cd rust && cargo build --release` → exit 0.
2. `cd rust && cargo test` → exit 0.
3. `./target/release/infertune-cli devices` → lists exactly card1 (0x7551, R9700, dgpu) and card2 (0x1586, 8060S, igpu) on this box.
4. `./target/release/infertune-cli capabilities card1` and `capabilities card2` → exit 0, output differs appropriately (dgpu has fan+od curve; igpu fewer controls).
5. `./target/release/infertune-cli telemetry card1` → exit 0 with plausible values (junction temp 30-90C, power 0-300W, vram total ~32GB for the R9700). `telemetry card2` likewise.
6. `grep -rn "OpenOptions\|write\|File::create" rust/crates --include='*.rs' | grep -v test` shows no code path opening anything for write.

Commit nothing. When done, print a summary: files created, acceptance command outputs (trimmed), any capability differences you observed between the two cards.

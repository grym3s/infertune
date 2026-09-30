# InferTune Rust (Phase 1)

Read-only AMD GPU discovery, capabilities, and telemetry. Stdlib only, no
external crates, offline-buildable. Never writes to /sys, never opens
/dev/dri/*, no ioctls.

## Layout

- `crates/infertune-core` — plain data types (GpuInfo, GpuCapabilities, Telemetry)
- `crates/infertune-amdgpu` — sysfs discovery + telemetry (read-only)
- `crates/infertune-cli` — the `infertune-cli` binary

## Build

```sh
cd rust
cargo build --release
cargo test
```

## Run

```sh
./target/release/infertune-cli devices
./target/release/infertune-cli capabilities card1
./target/release/infertune-cli telemetry card1
./target/release/infertune-cli telemetry card1 --watch
```

## Safety

The CLI is strictly read-only: it only reads files under /sys (bus/pci,
hwmon, drm card dirs). A runtime-suspended GPU (pci power/runtime_status
"suspended" + card device/power_state D3) is reported as
`runtime-suspended` instead of being woken by reads.

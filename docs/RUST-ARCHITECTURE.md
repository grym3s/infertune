# InferTune Rust target architecture

**Status:** Accepted ship architecture (owner decision 2026-10-01)  
**Scope:** InferTune / Radeon GPU tuning engine  
**Ship daemon:** Rust `infertuned` + `infertune-cli` (this workspace, `rust/`) speaking protocol v1.0; the PySide6 client connects to it. The Python daemon in `daemon/tunerd` is **deprecated for hardware writes** — legacy reference only; no new features, never a handover writer.  
**Goal:** Move the hardware-control, safety, telemetry and optimization core to Rust without weakening the existing privilege separation or safety contract.

## Decision

InferTune should use **Rust as the primary language for the hardware-facing core**.

Rust does not bypass the kernel and freely "talk directly to the chip." On Linux, the normal control path remains:

```text
InferTune
   ↓
AMDGPU userspace interfaces
   ↓
amdgpu kernel driver
   ↓
SMU / GPU firmware
   ↓
Radeon GPU
```

The first-class interfaces are sysfs/hwmon, DRM/AMDGPU ioctls and driver-exposed PowerPlay/OverDrive controls. Direct SMU/MMIO access is an explicitly experimental, ASIC-specific tier and must remain isolated from the normal tuning path.

The privileged daemon remains the **only process allowed to mutate GPU state**.

## Why Rust

InferTune is not just a GUI over sysfs. The target product is a long-running hardware-aware optimization engine that:

- discovers multiple Radeon devices and their ASIC-specific capabilities;
- reads telemetry continuously at low overhead;
- applies power, clock, voltage and fan changes transactionally;
- runs autonomous tuning/search loops;
- detects hangs, resets and thermal emergencies;
- rolls back failed tuning attempts;
- exposes one stable protocol to the CLI, desktop UI and optimizer;
- can evolve toward lower-level AMDGPU/SMU integration where justified.

That makes Rust a strong fit for the core: native Linux interfaces, predictable latency, strong type modelling, safe concurrency, minimal runtime overhead, and a small auditable `unsafe` boundary for FFI or genuinely low-level access.

## Target component layout

```text
infertune/
│
├── crates/
│   │
│   ├── infertune-core/
│   │   ├── device model
│   │   ├── capability model
│   │   ├── telemetry types
│   │   ├── tuning requests
│   │   ├── profiles
│   │   ├── validation
│   │   └── transactional state model
│   │
│   ├── infertune-amdgpu/
│   │   ├── PCI / DRM discovery
│   │   ├── sysfs
│   │   ├── hwmon
│   │   ├── gpu_metrics
│   │   ├── DRM / AMDGPU ioctls
│   │   ├── PowerPlay / OverDrive
│   │   └── runtime-PM handling
│   │
│   ├── infertune-smu/
│   │   ├── experimental SMU access
│   │   ├── ASIC-specific capability tables
│   │   ├── Strix Halo support
│   │   ├── RDNA-family support
│   │   └── tightly-contained unsafe / FFI code
│   │
│   ├── infertune-safety/
│   │   ├── thermal watchdog
│   │   ├── driver-reset detection
│   │   ├── validation policy
│   │   ├── rollback
│   │   └── recovery state machine
│   │
│   ├── infertune-optimizer/
│   │   ├── experiment planner
│   │   ├── benchmark/workload integration
│   │   ├── stability scoring
│   │   ├── efficiency scoring
│   │   └── search / tuning strategies
│   │
│   ├── infertune-protocol/
│   │   ├── request/response models
│   │   ├── events
│   │   ├── version negotiation
│   │   └── serialization
│   │
│   ├── infertuned/
│   │   ├── privileged daemon
│   │   ├── GPU registry
│   │   ├── IPC server
│   │   ├── telemetry scheduler
│   │   ├── transaction executor
│   │   └── watchdog supervisor
│   │
│   └── infertune-cli/
│       └── terminal client using the same protocol
│
├── desktop/
│   └── Tauri frontend
│       ├── dashboard
│       ├── tuning
│       ├── fan control
│       ├── profiles
│       ├── optimizer
│       └── daemon diagnostics
│
└── docs/
    ├── ARCHITECTURE.md
    ├── RUST-ARCHITECTURE.md
    ├── PROTOCOL.md
    └── SAFETY.md
```

The exact crate split can be consolidated during implementation; the important architectural boundary is that hardware access, policy, protocol and presentation remain separate.

## Capability-driven hardware model

InferTune must not assume that all AMD GPUs expose the same controls.

An integrated Strix Halo GPU and a discrete Radeon Pro card can share one API while advertising different capabilities:

```rust
pub struct GpuCapabilities {
    pub gfx_clock: Option<ClockRange>,
    pub memory_clock: Option<ClockRange>,
    pub voltage_offset: Option<VoltageRange>,
    pub power_limit: Option<PowerRange>,
    pub fan_control: FanCapabilities,
    pub power_profiles: Vec<PowerProfile>,
    pub gpu_metrics_version: Option<u8>,
}
```

The daemon discovers what the installed driver and ASIC actually expose. The UI and optimizer consume that capability description rather than containing GPU-specific assumptions.

This is essential for InferTune because support must span APUs such as Strix Halo and discrete Radeon GPUs without pretending their power, clock, voltage, fan, memory or runtime-PM models are identical.

## Hardware access tiers

InferTune should deliberately separate hardware access into three levels.

### Tier 1 — stable driver interfaces

Default production path:

- sysfs;
- hwmon;
- `gpu_metrics`;
- `pp_od_clk_voltage`;
- `power1_cap`;
- DPM and power-profile interfaces;
- runtime-PM state.

This is the safest and most portable route because AMDGPU remains the owner of the device.

### Tier 2 — advanced AMDGPU/DRM interfaces

Used when the kernel exposes capabilities more cleanly through DRM/AMDGPU ioctls or libdrm-style interfaces.

This layer should still cooperate with the kernel driver rather than bypass it.

### Tier 3 — experimental ASIC-specific access

Only when a required capability is unavailable through supported interfaces:

- SMU messages;
- firmware tables;
- ASIC-specific registers;
- carefully justified MMIO/FFI.

Tier 3 must be isolated in `infertune-smu`, feature-gated where practical, and never silently used as the generic path.

Raw PCI BAR/MMIO writes while `amdgpu` owns the device are **not** the normal design. They risk racing the driver, hanging the GPU or resetting the machine.

## Transactional tuning engine

Every mutation should be a transaction.

```text
Snapshot current state
        ↓
Validate request
        ↓
Resolve request against device capabilities
        ↓
Apply mutation
        ↓
Read back hardware state
        ↓
Run stability / safety observation
        ↓
   ┌──────────────┬───────────────┐
   │ stable       │ failure       │
   ↓              ↓
Commit state   Restore snapshot
                  ↓
              Report cause
```

A request is not considered successful merely because a write call returned successfully. InferTune must confirm what actually landed.

This preserves the current safety invariant from the Python daemon while making it a first-class Rust state machine.

## Optimizer boundary

The optimizer should request **intent**, not perform hardware writes itself.

Example:

```text
Optimizer proposal
  +100 MHz gfx offset
  -20 mV voltage offset
  150 W power cap
  memory unchanged
          ↓
infertune-core validates
          ↓
infertuned executes transaction
          ↓
telemetry + benchmark observations
          ↓
optimizer scores result
          ↓
next experiment or commit profile
```

This allows future Bayesian search, hill climbing, workload-specific tuning, token-per-watt optimization or AI-generated proposals without granting the optimizer unrestricted hardware access.

## Safety invariants

The Rust migration must preserve or strengthen the rules already documented in [SAFETY.md](SAFETY.md):

1. Only `infertuned` writes hardware.
2. Driver-reported ranges are never treated as permission to exceed InferTune hard safety limits.
3. Every mutation uses snapshot → validate → write → read-back → commit/rollback.
4. Thermal emergencies override optimizer or UI requests.
5. Runtime-PM semantics are respected; a sleeping GPU is not accidentally pinned awake by telemetry.
6. Driver/GPU reset detection invalidates stale assumed state.
7. Persisted profiles are data, never executable instructions.
8. Experimental SMU/MMIO functionality is explicit and cannot silently replace the safe driver path.
9. `unsafe` Rust is confined to the smallest practical FFI/MMIO boundary and reviewed separately.
10. A failed or crashed optimizer cannot leave the daemon without an independent watchdog.

## IPC and privilege model

The process boundary should remain:

```text
Desktop UI ─┐
CLI ────────┼── unprivileged protocol ──> infertuned ──> hardware
Optimizer ──┘
```

On Linux, `infertuned` is a system service with only the permissions required for the hardware interfaces it owns.

The desktop UI should never need root privileges.

The protocol should remain versioned and transport-independent enough that a CLI, Tauri desktop client, test harness or external automation can use the same contract.

## Desktop strategy

The Rust core does not require the entire UI to be rewritten immediately.

Target desktop architecture:

```text
Tauri
  ├── web frontend
  └── unprivileged Rust bridge
            ↓
       InferTune protocol
            ↓
        infertuned
```

A staged migration can keep the existing PySide6 client talking to the new daemon until the Rust core is proven. UI replacement is therefore decoupled from hardware-core migration.

## Windows strategy

Windows should preserve the same logical layers, but hardware access is platform-specific.

```text
infertune-core
      ↓
platform hardware backend
   ├── Linux: AMDGPU / DRM / sysfs
   └── Windows: ADLX / supported driver APIs
```

Do not force Linux-specific direct-hardware assumptions into the cross-platform core.

## Migration from the current Python implementation

The existing implementation is useful as a behavioral specification. Rewriting everything at once would unnecessarily discard working safety and test coverage.

### Phase 1 — Rust discovery and telemetry

Build:

- `infertune-core`;
- `infertune-amdgpu`;
- `infertune-cli`.

Acceptance:

- enumerate the same GPUs as the Python daemon;
- identify PCI/ASIC/device information;
- expose capabilities;
- read telemetry without waking runtime-suspended devices unexpectedly;
- validate specifically on the development Strix Halo iGPU and Radeon discrete GPU systems.

### Phase 2 — Rust mutation engine

Implement one control family at a time:

1. power cap;
2. fan mode/curve;
3. clock controls;
4. voltage controls;
5. power profiles.

For each control, parity requires validation, snapshot, apply, read-back and rollback tests before replacing the Python implementation.

### Phase 3 — `infertuned`

Move IPC, watchdog and state management into the Rust daemon while retaining protocol compatibility where practical.

The existing GUI can then talk to the Rust daemon.

### Phase 4 — optimizer

Move tuning experiments behind the daemon transaction API:

- workload runner;
- stability gates;
- efficiency metrics;
- search strategy;
- automatic rollback;
- profile creation.

### Phase 5 — desktop migration

Move the desktop client to Tauri only after the hardware daemon is stable. The UI should not block the Rust-core migration.

### Phase 6 — advanced ASIC support

Add `infertune-smu` only for capabilities with a demonstrated requirement that cannot be met by supported AMDGPU interfaces.

## Initial implementation milestone

The first useful Rust milestone is deliberately small:

```text
infertune-cli devices
infertune-cli capabilities <gpu>
infertune-cli telemetry <gpu>
```

It should correctly enumerate and describe both integrated and discrete AMDGPU devices, continuously read telemetry, and prove that the capability abstraction works across materially different Radeon devices.

After that, add a single transactional mutation such as power-cap control and prove rollback behavior before expanding the writable surface.

## Non-goals

The Rust migration is **not**:

- a reason to bypass the AMDGPU driver by default;
- a reason to mix UI code with privileged hardware code;
- permission for the optimizer to perform arbitrary writes;
- a requirement to rewrite every component simultaneously;
- a replacement for the existing safety contract.

The goal is to make InferTune's hardware engine smaller, safer, faster, more explicit about hardware capabilities, and better suited to autonomous workload-aware Radeon optimization.

# RadeonTune AI-First 1.0 Design

**Date:** 2026-09-23
**Release scope:** Linux production 1.0; Windows beta
**Canonical repository:** this `radeontune/` checkout in the InferTune workspace
**Status:** approved by owner on 2026-09-23

## Intent

RadeonTune is the broader successor app for the owner's InferTune product.
It will be the AMD GPU control application for a machine that serves
AI inference for long periods and also plays games. It must measure the
workload's real output, choose and hold evidence-backed settings, explain
runtime-power and memory risk, and return the card to a safe known state.
Gaming uses the same safety and evidence model rather than a second tuning
path.

The release is not complete because helper modules exist or tests pass in
isolation. A capability counts only when a user can reach it, its state is
truthful, its failure path is safe, and its required evidence class has been
captured.

## Product boundaries

1. `tunerd` is the only process allowed to write GPU hardware.
2. The desktop, CLI, tray, and background workload controller are
   unprivileged clients of the same versioned protocol.
3. Workload discovery and process inspection remain unprivileged. Hardware
   accounting and tuning remain daemon-owned.
4. Missing, blocked, stale, or unsupported telemetry is reported with a
   reason and timestamp; it is never converted to zero.
5. Linux is the production target for 1.0. Windows keeps the shared client,
   protocol, and ADLX adapter but is labelled beta until real Windows service,
   IPC, installer, and AMD-hardware evidence exists.
6. RadeonTune remains uninstalled during development. A fresh installation
   occurs only after the clean-checkout automated, packaging, and live Linux
   acceptance gates pass.
7. The earlier InferTune `r9700-tunerd` is currently a separate installed
   hardware owner. RadeonTune must refuse competing ownership, and final live
   acceptance requires an explicit maintenance window and safe handover.

## Architecture

### 1. Privileged control plane

The existing daemon split remains. `daemon.tunerd` owns startup arbitration,
driver selection, persistent state, the watchdog, and the IPC server. All
mutations follow one transaction:

1. Validate the request and current ownership.
2. Check safety limits and lock state.
3. Acquire a temporary runtime-PM hold only when the operation requires it.
4. Snapshot the affected settings.
5. Apply through the selected driver.
6. Read back the device result.
7. Persist and publish only confirmed state.
8. Roll back on partial failure and release temporary ownership.

The watchdog continues to own thermal emergency behavior, post-wake reapply,
fan ownership, and the VRAM/GTT eviction guard. New workload features may
request policy intent but may not bypass these rules.

The daemon status response will expose bounded, read-only evidence needed by
the client: reapply history, guard readiness/coverage, held-awake reason,
per-GPU memory accounting, and the latest confirmed settings. It will not
expose arbitrary process data or accept shell commands.

### 2. Unprivileged workload controller

A single reusable controller will run inside the desktop/tray process and in
an optional user service when the GUI is closed. It will compose the existing
discovery, app-detection, workload-source, regression, profile, and
auto-revert modules instead of duplicating them.

The controller owns a deterministic state machine:

- `idle`
- `inference-loading`
- `inference-active`
- `gaming-active`
- `conflict`
- `degraded`

Every transition records the deciding evidence, selected profile, apply
receipt, and hysteresis deadline. Explicit user selection wins over automatic
rules until released. `conflict` never guesses between simultaneous gaming
and inference activity; it keeps the last confirmed safe profile and asks the
user to choose a policy.

Rules are persisted as typed workload rules, not only process-name strings.
They may match a discovered server endpoint/model, an application identity,
or idle state. Evaluation happens unprivileged; profile application remains a
normal daemon RPC with read-back.

### 3. AI workload model

The current workload adapters become one end-to-end workflow:

1. Discover local llama.cpp, vLLM/OpenAI-compatible, and configured command
   sources.
2. Identify endpoint, process, model, context, slots, and source capability.
3. Correlate the process with a GPU and PM-safe VRAM/GTT accounting where the
   operating system exposes enough evidence.
4. Resolve backing model paths and mount availability without waking a
   sleeping GPU.
5. Let the user select that discovered workload directly as the Binner source.
6. Measure prefill/decode throughput and energy with provenance.

The UI distinguishes these facts:

- server reachable;
- model resident;
- request currently active;
- GPU correlation verified, inferred, or unavailable;
- model file present/mounted, missing, or unreadable;
- memory measurement complete, lower-bound, or unavailable.

No inferred value is presented as daemon-confirmed hardware state.

### 4. Evidence-backed optimization

The Binner gains an explicit `AI soak` preset while retaining manual expert
controls. A campaign records workload identity, model, source adapter,
hardware/driver identity, profile inputs, randomized order, warm-up,
cool-down, duration, repeats, temperatures, power, clocks, memory headroom,
prefill/decode rates, errors, and abort/restore outcome.

Campaign completion performs four linked operations:

1. Aggregate repeats and reject incomplete or thermally invalid samples.
2. Run power-bound/voltage-bound analysis.
3. Choose the shallowest stable setting that captures the measured gain.
4. Create an evidence-backed profile with immutable provenance.

The chosen profile is not automatically activated. The user reviews the
result and explicitly adopts it. Adoption creates a regression baseline.
Subsequent comparable workloads produce `healthy`, `warning`, `regressed`, or
`not-comparable` verdicts with reasons. Reports export the same canonical
campaign object to Markdown and self-contained HTML.

### 5. AI and gaming modes

AI and gaming are user-facing intents over the same profile and safety
system:

- **AI mode** shows the selected server/model, GPU correlation, throughput,
  tokens per joule, headroom, hold-awake reason, active profile, and regression
  verdict.
- **Gaming mode** shows the selected application rule, active profile,
  confirmed clocks/power/fan state, and automatic-revert readiness.
- **Idle mode** returns to Stock or a user-selected idle profile and makes PM
  eligibility explicit.

Per-game detection will support the current Hyprland path plus a portable
process/window provider interface. Unsupported desktop environments report
that limitation and retain process-based rules. Instability/reset events
trigger the existing rate-limited auto-revert path exactly once and publish a
receipt.

Fan presets become selectable policy inputs for AI sustained load, gaming,
quiet, and Stock/firmware control. Presets still pass through daemon safety,
read-back, and ownership transitions.

### 6. Desktop, tray, CLI, and accessibility

The five-page information architecture remains:

1. Dashboard
2. Tuning and Profiles
3. Fan
4. Workload
5. Daemon and Runtime PM

The Workload page becomes the coherent AI workflow: discover → select →
check fit/headroom → benchmark/soak → review analysis → adopt profile → watch
regression → export report. Existing helper pages and dialogs are folded into
that sequence rather than added as more navigation.

The existing tray controller is wired into application lifecycle. It exposes
read-only current status, mode/profile selection, return-to-Stock, show/hide,
and quit. A mini-HUD is optional and read-only; it is not a release blocker.

CLI parity covers model/workload discovery, PM/headroom diagnosis, campaign
status, regression verdict, reports, and mode/profile receipts. Mutating CLI
commands keep the existing confirmation and daemon validation behavior.

Accessibility is part of 1.0: named controls, descriptions for status icons,
logical tab order, visible focus, keyboard operation for critical actions,
non-colour-only states, and usable layouts at 100%, 150%, and 200% scale.

### 7. Configuration, state, and compatibility

Daemon state and user-controller configuration gain explicit schema versions.
Migrations are forward-only, tested, and preserve the last known-good copy.
An unknown future schema fails closed with a clear error instead of silently
discarding fields.

Protocol evolution remains backwards-compatible within the 1.x series:
additive fields use defaults, capability discovery gates optional behavior,
and unsupported features remain visible as unsupported. The client and daemon
show a specific incompatibility error when their major protocol versions do
not match.

### 8. Packaging and upgrades

Linux system installation uses versioned release directories under
`/opt/radeontune/releases/<version>` and an atomic `current` link. Upgrade
stages a complete environment, validates it, stops the service, switches the
link, starts the new version, checks IPC health, and rolls back the link and
service if health fails. State/config migration occurs before activation with
a verified backup.

User installation follows the same stop-before-delete rule and never leaves
an enabled service pointing at removed files. System and user uninstallers
remove only owned paths, support preserving state where documented, reload
service managers, and are idempotent.

Dependencies are locked with hashes for release builds. Release artifacts
carry a single sourced version, checksums, an SBOM, changelog, and build
manifest. PyInstaller artifacts are rebuilt from a clean checkout. Flatpak is
shipped only if a clean build and secure host-daemon connection are proven;
otherwise the manifest is labelled experimental and excluded from 1.0.

Windows beta replaces the invalid console-process `sc.exe` registration with
an actual Windows Service Control Manager host, supplies install/upgrade/
uninstall operations, and uses the shared protocol capability model. It does
not graduate from beta without real Windows and AMD-hardware acceptance.

## Error handling and truthful state

- Every externally visible datum carries source, verification time, and
  availability/reason where applicable.
- Disconnect invalidates mutation acknowledgements.
- A timeout is not success and does not update confirmed state.
- Partial tuning failure restores the snapshot or enters a visible locked
  safe state if restoration cannot be confirmed.
- Campaign abort restores the pre-campaign profile and records whether that
  restore was confirmed.
- Discovery failure is local to one endpoint/provider and never erases other
  valid discoveries.
- A permission error offers permission repair guidance, not a second daemon.
- A competing hardware owner causes startup refusal before driver access.

## Delivery slices

The implementation is divided into independently reviewable slices; each
receives a detailed test-first plan after this design is approved.

1. **Canonical integration and ICM completion** — integrate preserved branch
   work, reconcile PM safety, archive ghost worktrees, and finish the system
   map.
2. **AI workload truth** — endpoint selection, model/process/GPU/mount
   correlation, daemon evidence, and coherent Workload page/CLI flow.
3. **Optimization and provenance** — AI soak preset, analysis integration,
   evidence profiles, regression, volatility, reports, and fan presets.
4. **Mode controller and tray** — typed workload rules, AI/gaming/idle state
   machine, background user service, tray integration, and auto-revert.
5. **Accessibility and interface acceptance** — keyboard, assistive labels,
   scaling, hard-state captures, documentation, and visual review.
6. **Transactional delivery** — schema migrations, locked dependencies,
   atomic upgrades, Linux packaging, release provenance, CI, and artifacts.
7. **Windows beta repair** — real service host, IPC lifecycle, installer,
   uninstaller, capability honesty, and beta evidence.
8. **Linux release acceptance and reinstall** — clean-checkout proof, controlled
   R9700 maintenance window, live safety/inference matrix, fresh install,
   upgrade, uninstall, final reinstall, and post-install health verification.

## Verification model

Evidence classes are never collapsed:

1. Static/schema validation.
2. Pure unit tests.
3. Mock-driver and fake-sysfs integration.
4. Offscreen GUI flow and generated captures.
5. Clean-checkout packaging/build reproduction.
6. Installed service/socket/permission integration.
7. Physical Linux GPU acceptance.
8. Physical Windows/ADLX acceptance.

Every slice runs focused red-green tests followed by the full suite. Product
completion additionally requires clean artifacts and the applicable higher
evidence classes.

## Linux 1.0 acceptance gates

All of these must be true before reinstalling RadeonTune as the final app:

- Canonical repository contains all accepted branch/PM fixes and no loose
  project worktrees remain outside its managed area.
- ICM cold walk passes and every live card cites current source.
- Full automated suite passes from a clean checkout.
- Workload discovery, tokens/s, tokens/J, AI soak, analysis, evidence profile,
  regression, volatility, report, mode switch, tray, fan preset, and rollback
  are user-reachable and covered end to end.
- Missing/stale/partial telemetry remains honest across UI, CLI, and reports.
- Linux package fresh install, upgrade, failed-upgrade rollback, uninstall,
  keep-data, and reinstall pass in an isolated environment.
- PyInstaller release artifacts pass mock self-test and carry checksums,
  version, SBOM, and build manifest.
- Keyboard/accessibility and 100/150/200% visual checks pass.
- With competing tuners safely drained, the live R9700 matrix proves daemon
  ownership, telemetry correlation, real mutation/read-back, fan fallback on
  clean/TERM/KILL exits, runtime-PM idle/wake/release, eviction guard/headroom,
  sustained inference measurement, campaign abort restore, and uninstall.
- Final installation starts the intended version, passes IPC health, opens
  from the desktop entry, and leaves no old RadeonTune installation surface.

## Windows beta gates

- A real SCM-compatible service host starts, stops, and reports failure.
- Named-pipe or documented Windows IPC works end to end.
- Install, upgrade, rollback, and uninstall pass on a clean Windows machine.
- The GUI and CLI expose unsupported ADLX capabilities honestly.
- Real AMD hardware discovery, telemetry, representative mutation/read-back,
  safe reset, and service recovery are captured before any production claim.

## Non-goals

- RGB, skins, vendor stores, frame capture, or in-game overlays.
- A second hardware-write path outside `tunerd`.
- Invented ROCm-specific behavior on a Vulkan/RADV deployment.
- Automatic activation of a newly measured profile without human review.
- Calling Windows production-ready based only on fake bindings or mock tests.
- Reinstalling or shipping merely because unit tests pass.

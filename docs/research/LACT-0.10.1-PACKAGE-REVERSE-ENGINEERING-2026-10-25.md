# LACT 0.10.1 — package reverse engineering (for InferTune)

Date: 2026-10-25. Author: Halo. Status: analysis complete; read-only study.

## Why this document exists

Brian supplied `lact-0.10.1-0.amd64.debian-13.deb` and asked for a reverse
engineering of it for InferTune. LACT (`lactd`) is disabled on this host and
stays disabled (owner decision 2026-10-01). Nothing here was installed or run.
The analysis is static: package extraction plus string/symbol inspection of the
stripped binary.

## Artifact identity (verified)

- File: `lact-0.10.1-0.amd64.debian-13.deb`, 3,784,048 bytes.
- SHA-256: `44f25c6e95ad6d0fb869b36ae10c593bb22b7d021cd3f1f282cc677ed883248d`
- Debian binary package 2.0, xz. No maintainer scripts (no postinst/prerm).
- Maintainer `ilya-zlobintsev`; homepage `github.com/ilya-zlobintsev/lact`.
- Metainfo declares project license MIT; release 0.10.1 dated 2026-08-29.
- Depends: libdrm2, hwdata, libadwaita-1-0, vulkan-tools, libgtk-4-1, clinfo,
  libdisplay-info2, libdrm-amdgpu1. Conflicts: `lact-headless`.

## Package layout (verified)

One binary plus integration files:

- `/usr/bin/lact` — 11.6 MB, ELF PIE, stripped, dynamically linked
  (GTK4, libadwaita, GStreamer, zbus-linked). GUI + daemon + CLI in one binary.
- `/usr/lib/systemd/system/lactd.service` — `ExecStart=lact daemon`,
  `Nice=-10`, `Restart=on-failure`, `WantedBy=multi-user.target`.
- polkit action `io.github.ilya_zlobintsev.LACT.profile-hook`,
  `auth_admin_keep` — root profile hooks need polkit authorization.
- `.desktop`, icons, metainfo.

## Crate architecture (from embedded module paths)

- `lact-daemon` — privileged daemon: `server.rs`, `server/handler.rs`,
  `server/gpu_controller/{amd,nvidia,intel}.rs`, `server/profiles*`,
  `server/metrics.rs`, `socket.rs`, `config.rs`, `suspend.rs`, `system.rs`.
- `lact-client` — client connection layer (`connection/unix.rs`,
  `connection/tcp.rs`).
- `lact-gui` — relm4/GTK4 app (pages: info, oc, thermals, software, displays,
  crash; graphs window, process monitor, service setup, overdrive dialog).
- `lact-cli` — `lact-cli/src/subcommands.rs`.
- `lact-schema` — shared serde request/response types.
- `lact-assets` — Fluent i18n (24 locales), CSS, SVG.

CLI surface (verified from clap strings): `lact daemon|gui|cli`;
`cli` subcommands: `list-gpus`, `info`, `stats`, `snapshot`, `power-limit`,
`profile`, `detach`, `reattach`; flags `--gpu-id`, `--log-level`,
`--tcp-address`.

## IPC (verified from strings; framing inferred)

- Transport: Unix socket; embedded path fragment `/lactd.sock` plus env
  override `LACT_DAEMON_SOCKET_PATH`. Optional TCP via config
  `daemon.tcp_listen_address`. (Exact default directory is runtime-constructed;
  upstream docs use `/var/run/lactd.sock` — inferred, not seen whole.)
- Protocol: serde-tagged Request/Response enum over the socket, plus
  `SignalMessage` notifications. Observed request variants include:
  `list_devices`, `system_info`, `device_info`, `device_api_info`,
  `device_stats`, `displays_info`, `device_clocks_info`,
  `device_power_profile_modes`, `set_fan_control`, `reset_pmfw`,
  `set_power_cap`, `set_performance_level`, `set_clocks_value`,
  `batch_set_clocks_value`, `set_power_profile_mode`, `get_power_states`,
  `set_enabled_power_states`, `vbios_dump`, profile CRUD
  (`list/get/set/create/delete/move_profile`), `hold_profile`,
  `release_profile`, `evaluate_profile_rule`, `set_profile_rule`,
  `get/set_gpu_config`, `detach_gpu`, `reattach_gpu`, `disable_overdrive`,
  `generate_snapshot`, `confirm_pending_config` (confirm/revert),
  `restart_config`, `process_list`.
- GUI and CLI are thin clients of the same daemon API. One root daemon owns
  all writes.

## Config (verified)

- `/etc/lact/config.yaml`; override `LACT_DAEMON_CONFIG_DIR`; sandbox route
  `/run/host/root/etc/lact/config.yaml` (Flatpak/Flatbox, `nsenter` helper).
- Hot reload: filesystem watcher with self-change suppression
  ("ignoring fs event after self-inflicted config change").
- Daemon keys: `admin_user`, `admin_groups` (socket chown), `tcp_listen_address`,
  `disable_clocks_cleanup`, `disable_nvapi`, `metrics.collector_address`.
- Per-GPU config: fan (`control_enabled`, `control_mode` static/curve,
  curve points, `temperature_key`, `spindown_delay_ms`, `auto_threshold`),
  `power_cap`, `power_profile_mode_index` + `custom_power_profile_mode_hueristics`
  (sic, upstream typo), power-state mask, clocks table (offsets, locked clocks,
  VF curve points, `voltage_boost`), PMFW options, profiles with rules and hooks.

## AMD hardware paths (verified strings)

- sysfs writes: `pp_od_clk_voltage`, `fan_minimum_pwm`,
  `pp_dpm_{sclk,mclk,socclk,fclk,dcefclk,pcie}`, `pp_power_profile_mode`,
  `power_dpm_force_performance_level`.
- debugfs: `gpu_metrics` (binary stats blob), `amdgpu_vbios` (VBIOS dump),
  firmware fan attributes (`fw_info`/`fw_options`: `acoustic_limit`,
  `acoustic_target`, `target_temp`, `minimum_pwm`, `zero_rpm_enable`,
  `zero_rpm_temperature`) — firmware-based (PMFW) fan control.
- Overdrive enable: writes amdgpu `ppfeaturemask` module config
  (`/sys/module/amdgpu/parameters/ppfeaturemask` read-back), regenerates
  initramfs via dracut/mkinitcpio, distro branches for Debian, rpm-ostree,
  NixOS ("Overdrive should be toggled through system config on NixOS").
- Stats: `gpu_busy_percent`, hwmon sensors, `libdrm_amdgpu`
  (`amdgpu_query_sensor_info`, `amdgpu_query_info`), KFD topology
  (`/sys/class/kfd/kfd/topology/nodes`), PCI scan (`/sys/bus/pci/devices`),
  per-process VRAM via DRM fdinfo (`gpu_controller/common/fdinfo.rs`).
- LACT opens DRM render devices through libdrm_amdgpu. That takes a runtime-PM
  reference. InferTune's rule "never open /dev/dri/card*/renderD* from tuner
  tools" is exactly the hazard LACT manages with detach/reattach (below).

## Safety mechanisms worth copying (verified strings)

1. Pending-config confirm/revert: `confirm_pending_config` with
   `confirm_ms` countdown in the GUI ("There is an unconfirmed configuration
   change pending", "Failed to apply config", "Failed to confirm config").
   A bad OC setting auto-reverts if not confirmed.
2. Atomic apply with rollback: "Could not apply settings, and could not reset
   to previous settings" is the worst-case branch; normal path resets to
   previous settings on failure.
3. Clocks cleanup on daemon exit; opt-out `disable_clocks_cleanup`.
4. `detach_gpu` / `reattach_gpu`: daemon releases its DRM fd so the card can
   reach low-power states; CLI exposes it. This is the same runtime-PM problem
   in `docs/diagnostics/2026-10-09-gpu-sleep/`.
5. Single writer: one root daemon; GUI/CLI cannot write hardware directly.
6. polkit-gated root hooks; socket ownership via `admin_user`/`admin_groups`.
7. Debug snapshot: `lact cli snapshot` and GUI action zip config + logs +
   system info ("Debug snapshot saved at ...").

## Profiles and automation (verified)

- Named profiles: CRUD, reorder, import/export
  (`LACT-profile-<name>.json`), hold/release pinning.
- Rules: process-name match (`ProcessProfileRule`, process list polling) and
  Feral GameMode (`com.feralinteractive.GameMode` D-Bus, games list).
- `apply_settings_time` timed switching; profile hooks
  (`activated`/`deactivated` commands run as root, polkit-gated, no desktop
  environment — documented in the GUI note).
- Profile watcher state machine (`ProfileWatcherState`, auto-switch flag).

## System integration (verified)

- Suspend/resume: logind D-Bus (`org.freedesktop.login1.Manager`) subscription;
  config reapply after resume (`suspend.rs`, "reapplying").
- power-profiles-daemon: detects and disables conflicting actions
  ("could not disable conflicting power-profiles-daemon action").
- GUI service setup: start/stop/enable/restart `lactd` via systemd D-Bus,
  show unit logs via `journalctl -u`, version-match warning between GUI and
  daemon.
- Metrics: `lact_gpu_*` gauges (clockspeed, temperature, fan speed/percent,
  power usage/cap, voltage, VRAM used/total, usage) exported to a
  `collector_address`; embedded OTLP-style field names (`dataPoints`,
  `timeUnixNano`). No Prometheus strings found.
- Monitoring UI: historical charts (`plots_time_period`, `plots_per_row`,
  `stats_poll_interval_ms`), process monitor window, display/EDID info via
  libdisplay-info.

## Comparison with InferTune (assessment)

- Same shape: single privileged Rust daemon, thin clients, serde protocol,
  sysfs/debugfs AMD writes, profiles with rules, fan curve, power cap, VF
  curve editing.
- InferTune is already stronger on: bounded power-cap trials with leases and
  hard deadlines, read-back verification (`GpuState` is the read-back),
  capability-gated methods, sole-writer policy with runtime-PM acceptance,
  AI-workload modes.
- Worth adopting from LACT:
  1. Confirm/revert countdown for risky writes (maps to a
     `confirm_pending_config` style method; complements the trial lease).
  2. Detach/reattach GPU so the daemon can drop its DRM reference and let the
     card sleep — direct fit for the 2026-10-09 GPU-sleep work.
  3. PMFW `fw_options` fan control (acoustic limits, target temp, zero-RPM
     threshold) as an alternative to software fan loops on newer cards.
  4. One-command debug snapshot (config + logs + system info) for support.
  5. power-profiles-daemon conflict detection at daemon start.
  6. Post-resume config reapply via logind `PrepareForSleep`.
  7. `disable_clocks_cleanup`-style explicit opt-out for cleanup-on-exit.
- Do not copy: LACT keeps DRM device handles open by default (runtime-PM
  hazard), runs one daemon for three vendors (InferTune is AMD-focused), and
  has no confirmation gate tied to a lease — InferTune's trial lease is the
  better primitive; combine the two ideas.

## Disassembly pass (2026-10-25, second pass)

Method: `objdump -d` full disassembly (1,827,699 instructions), capstone 5.0.7,
string-vaddr mapping (`.rodata` at vaddr 0xe7000, identity-mapped), RIP-relative
`lea` cross-reference scan, RELA addend chain for tracing descriptors. Binary
SHA-256 `3b819579781952c0507dfb016fc285de2c27d4f24be9b08cc3b826c5d6e9036a`,
BuildID `23db8d65850898f1e5162f90297ee958393c75dd`.

### Hypotheses resolved by disassembly

1. **Socket path (proven).** Default is `$XDG_RUNTIME_DIR` (fallback
   `/run/user/<uid>`) + `/lactd.sock`. Adjacent literals `/run/user/` and
   `/lactd.sock` sit at 0x102243/0x10224e; the path is built at runtime, not
   stored whole.
2. **Framing (proven).** Newline-delimited JSON. Client read path at 0x43b93f:
   `mov $0xa,%esi` + indirect `read_until` call. No bincode, postcard, rmpv,
   ciborium, or cbor crate strings anywhere; serde_json-1.0.150 present.
3. **Response encoding (proven).** Serde container strings: "adjacently tagged
   enum Response" (`{"tag":...,"content":...}`), "internally tagged enum
   ConfirmCommand".
4. **One request per exchange (proven).** Client enforces it: "Another request
   was not processed properly" (0x13d957, xrefs 0x43b78c, 0x43c980).

### New findings

5. **Full Request enum** (serde variant table): ListDevices, SystemInfo,
   DevicePowerProfileModes, SetFanControl, SetPowerCap, SetPerformanceLevel,
   SetClocksValue, BatchSetClocksValue, SetPowerProfileMode, GetPowerStates,
   SetEnabledPowerStates, VbiosDump, ListProfiles, GetProfile, SetProfile,
   HoldProfile, ReleaseProfile, EvaluateProfileRule, GetGpuConfig,
   SetGpuConfig, DetachGpu, ReattachGpu, ConfirmPendingConfig, RestConfig
   (sic — variant name typo present in the binary).
6. **Module map** from tracing/panic strings: lact-cli; lact-client
   (connection.rs, connection/tcp.rs, connection/unix.rs); lact-daemon
   (server.rs, server/handler.rs ~1650 lines, gpu_controller/{amd,nvidia,
   intel}.rs, profiles/{gamemode,process}.rs, socket.rs, suspend.rs,
   system.rs, system/power_profiles_daemon.rs, metrics.rs, opencl.rs,
   vulkan.rs, display.rs, gpu_controller/common/{fdinfo,fan_control}.rs);
   lact-gui.
7. **TCP is opt-in.** Config key `tcp_listen_address`; client string
   "connecting to remote TCP service". No default-port constant in the binary;
   7357 is a docs convention, not a compiled default.
8. **amdgpu-sysfs-0.21.0** crate — typed sysfs access layer under the AMD
   controller.
9. **Key crate versions:** serde_json-1.0.150, zbus-5.17.0, relm4-0.11.0,
   gtk4-rs 0.11.4, glib 0.22.8, clap 4.6.0, jiff-0.2.32, inotify-0.11.4,
   libdisplay-info-0.3.0, libdrm_amdgpu_sys-0.8.16.
10. **Daemon→client push signals:** SignalMessage/SignalMessagePayload structs
    (stats updates without polling).
11. **fdinfo process attribution:** wheelClientContext, pid_fd, Uid, points,
    allowed_ranges — per-client DRM fd accounting.
12. **OTLP metrics confirmed:** timeUnixNano/asInt/stringValue/scopeMetrics/
    resourceMetrics strings; `collector_address` config key.

Still inferred, not proven: write-side framing is symmetric with the read side
(`serde_json::to_writer` + `\n`). No execution was performed; `lactd` stayed
disabled per owner decision.

## Pass 3 — REA (morluto/rea `rea-agents` 6.7.0) canonical Evidence, 2026-10-25

Re-run through REA tooling after installing it host-wide. Target identity
re-confirmed: SHA-256 `3b819579781952c0507dfb016fc285de2c27d4f24be9b08cc3b826c5d6e9036a`,
11,646,720 bytes, ELF64 ET_DYN x86-64, stripped, BuildID `23db8d65…`.

REA Evidence IDs (canonical, reproducible from the same file):

| Evidence | Operation | Key facts |
|---|---|---|
| `ev_c900b5eb210b2fac964413749d9c667f60bd320c09debf95080f2af0aa009aba` | `inspect-rust-binary` | `auditable_metadata: null` — binary is NOT cargo-auditable (no `.dep-v0` section). Crate list from Pass 1 stays string-derived. rustc commit inferred from `/rustc/` path: `2d8144b7880597b6e6d3dfd63a9a9efae3f533d3` = rustc 1.97.0 (2026-07-07, LLVM 22.1.6, corroborated via rust-lang issue reports). |
| `ev_4a7878f394a4066cbee31711c1f1af8af1840c35ce0ed8ffcda5563410e4bbc9` | `inspect-binary-layout` (pwntools 4.15.0 provider) | Entry `0x316c00`; 12 segments, 33 sections. Mitigations (inferred): PIE yes, NX yes, Full RELRO, no stack-canary indicator, no execstack. 12 NEEDED libs: libadwaita-1, libgtk-4, libpango, libcairo, libgraphene, libgio/gobject/glib, libdisplay-info-2, libgcc_s, libm, libc. |
| `ev_601782f16c030bfe419324c1d159c43f60c7f4b574beec1086eb4f25d0ccbebb` | `inspect-with-objdump section_headers` | Section inventory retained as raw Evidence. |
| `ev_b38a7f4a5d49b900cf50fc9eee5670f30138bc53fc9a331290a5788b3fa12d8c` | `inspect-with-objdump symbols` | Symbol table empty — confirms stripped build. |

New structural fact from the package: one binary serves all roles. The
package installs `/usr/bin/lact` only; `lactd.service` runs
`ExecStart=lact daemon` (Nice=-10, Restart=on-failure). The GTK4/libadwaita
link confirms GUI, CLI and daemon share one image.

Toolchain/environment notes (for future REA runs):

- `rea doctor`: no deep engine on this host (Hopper, Ghidra, IDA all
  `missing_analysis_engine`). Function-level decompilation is unavailable;
  static Evidence above is what REA can produce here.
- `inspect-binary-layout` needs `REA_PWNTOOLS_PYTHON` pointing at a Python
  with pwntools 4.15.0 + pyelftools 0.33 + Unicorn 2.1.2. System Python 3.14
  cannot build unicorn; a uv-managed Python 3.12 venv works.
- REA 6.7.0 has no `inspect-elf-notes`; `inspect-artifact` rejects `.deb`
  (ar archive). Extraction stays with `dpkg-deb`. Skill v49 (repo main)
  describes tools newer than the pinned npm release.

## Method and limits

- Pass 1: `dpkg-deb` extraction, `strings`, embedded Rust module paths, serde
  struct field lists, Fluent UI strings, metainfo, polkit/systemd units.
- Pass 2: full `objdump -d` disassembly + xref analysis (section above).
- Pass 3: REA `rea-agents` 6.7.0 CLI Evidence (rust-binary, binary-layout,
  objdump section/symbol Evidence); findings reconcile with Passes 1–2, no
  contradictions.
- No execution, no install.
- LACT is MIT-licensed (metainfo). Ideas and patterns are free to adopt with
  attribution; copying code requires keeping the MIT license notice.

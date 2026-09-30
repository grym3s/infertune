# Ground truth for Phase-1 acceptance (captured 2026-09-29, live sysfs, unprivileged)

Collected independently by halo via direct sysfs reads. `infertune-cli devices`,
`capabilities` and `telemetry` output MUST match these values on this machine.

## Device enumeration (vendor 0x1002, class 0x03xxxx)

| GPU | PCI | DRM card | device id | VRAM total (bytes) |
|---|---|---|---|---|
| Radeon R9700 (dGPU) | 0000:c7:00.0 | card1 | 0x7551 | 34208743424 |
| Radeon 8060S (Strix Halo iGPU) | 0000:c9:00.0 | card0 | 0x1586 | 103079215104 |

Pitfalls confirmed on this host:
- PCI also shows 0x1002 non-GPU functions: c5:00.0/c6:00.0 (class 0x060400
  bridges), c7:00.1 + c9:00.1 (class 0x040300 audio). Filter on class 0x03*.
- DRM-to-PCI mapping via `readlink /sys/class/drm/cardN/device` works for both.
- card numbering is NOT ordered by discreteness: card0 = iGPU, card1 = dGPU.

## Capability probe locations

Probe hwmon via `card*/device/hwmon/*` (the hwmon dir is a child of the PCI
device, not the card dir itself).

| Control | R9700 (card1, hwmon3) | 8060S (card0, hwmon4) |
|---|---|---|
| power1_cap / cap_min / cap_max | present: 300W / 210W / 330W | absent |
| power1_average | present (µW) | absent |
| power1_input | present | present (~47W sample) |
| pp_od_clk_voltage | present (device dir) | present |
| pp_dpm_sclk / mclk / socclk / dcefclk / fclk / pcie | present | present |
| gpu_metrics | present, 4096 bytes | present, 4096 bytes |
| pp_features, pp_power_profile_mode, pp_cur_state, pp_force_state, pp_num_states | present | present |

## hwmon temp labels (R9700, hwmon3)

- temp1_label=edge, temp2_label=junction, temp3_label=mem
- sample values while dGPU loaded: edge 67C, junction 87C, power 126W, freq1_input 2924 MHz

## Constraints

- READ-ONLY acceptance run. Never write any sysfs file; never open /dev/dri.
- sudo -n is unavailable (password required) — everything must work unprivileged.
- Rust toolchain: cargo/rustc 1.98.1 on PATH (~/.local/bin, mise-backed).

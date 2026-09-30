//! Read-only AMD GPU discovery, capabilities, and telemetry.
//!
//! Walks /sys/bus/pci/devices/* (vendor 0x1002, class 0x03xxxx) and each
//! device's drm/card* + hwmon dirs. Read-only: never modifies /sys,
//! never opens /dev/dri/*, no ioctls.

use std::fs;
use std::path::{Path, PathBuf};

use infertune_core::{GpuCapabilities, GpuInfo, Telemetry};

pub const AMD_VENDOR: u16 = 0x1002;

/// PCI class filter: display controller (0x03xxxx).
pub fn is_amdgpu_pci(vendor: u16, class: &str) -> bool {
    vendor == AMD_VENDOR && class.starts_with("0x03")
}

/// Human names for known device ids.
pub fn human_name(device_id: u16) -> Option<&'static str> {
    match device_id {
        0x7551 => Some("Radeon AI PRO R9700 (gfx1201)"),
        0x1586 => Some("Radeon 8060S Graphics / Strix Halo iGPU (gfx1151)"),
        _ => None,
    }
}

/// Parse a PCI device id string like "0x7551".
pub fn parse_hex_u16(s: &str) -> Option<u16> {
    let t = s.trim().strip_prefix("0x").unwrap_or(s.trim());
    u16::from_str_radix(t, 16).ok()
}

/// Parse a pp_dpm_sclk / pp_dpm_mclk file; returns the clock (MHz) of the
/// line marked "*current" (the asterisk may be before or after the value,
/// "MHz" may be lowercase).
pub fn parse_dpm_current_mhz(content: &str) -> Option<u64> {
    for line in content.lines() {
        let line = line.trim();
        if !line.contains('*') {
            continue;
        }
        // e.g. "0: 1200MHz *current" or "S: 40Mhz *": the marker is
        // "*current" or "*" and the value is always the last token of the
        // prefix.
        let (prefix, _suffix) = line.split_once('*').unwrap_or((line, ""));
        let value = prefix.trim().split_whitespace().last()?;
        let upper = value.to_uppercase();
        let value = upper.strip_suffix("MHZ")?;
        return value.parse::<u64>().ok();
    }
    None
}

/// hwmon label mapping: prefer the *_label file; fall back to a default
/// name when the label is empty or unreadable.
pub fn map_hwmon_label(label: Option<&str>, default: &str) -> String {
    match label.map(str::trim).filter(|l| !l.is_empty()) {
        Some(l) => l.to_string(),
        None => default.to_string(),
    }
}

/// hwmon power files report µW; convert to W.
pub fn microwatts_to_w(uw: u64) -> f64 {
    uw as f64 / 1_000_000.0
}

/// gpu_metrics version byte: first byte of the file.
pub fn gpu_metrics_version(content: &[u8]) -> Option<u8> {
    content.first().copied()
}

/// One PCI device as read from sysfs (raw, pre-mapping).
#[derive(Debug, Clone)]
pub struct RawPciDevice {
    pub pci_addr: String,
    pub vendor: u16,
    pub class: String,
    pub device_id: u16,
    pub subsystem_vendor: Option<u16>,
    pub subsystem_device: Option<u16>,
    /// path to the drm/cardN symlink target dir (e.g. .../drm/card1/device)
    pub card_dir: Option<PathBuf>,
    pub card_name: Option<String>,
}

fn read_to_string(path: &Path) -> Option<String> {
    fs::read_to_string(path).ok()
}

fn read_u16(path: &Path) -> Option<u16> {
    read_to_string(path).and_then(|s| parse_hex_u16(&s))
}

/// Discover AMD GPUs by walking /sys/bus/pci/devices/*.
pub fn discover(sysfs_root: &Path) -> Vec<GpuInfo> {
    let devices_dir = sysfs_root.join("bus/pci/devices");
    let entries = match fs::read_dir(&devices_dir) {
        Ok(e) => e,
        Err(_) => return Vec::new(),
    };
    let mut out = Vec::new();
    for entry in entries.flatten() {
        let dir = entry.path();
        let pci_addr = entry.file_name().to_string_lossy().to_string();
        let vendor = match read_u16(&dir.join("vendor")) {
            Some(v) => v,
            None => continue,
        };
        let class = match read_to_string(&dir.join("class")) {
            Some(c) => c.trim().to_string(),
            None => continue,
        };
        if !is_amdgpu_pci(vendor, &class) {
            continue;
        }
        let device_id = match read_u16(&dir.join("device")) {
            Some(d) => d,
            None => continue,
        };
        // Find the drm/cardN symlink under this device.
        let (card_name, card_dir) = find_drm_card(&dir);
        if card_name.is_none() {
            continue;
        }
        let card_name = card_name.unwrap();
        let card_dir = card_dir.unwrap();
        let is_igpu = class.starts_with("0x038");
        out.push(GpuInfo {
            pci_addr,
            vendor_id: vendor,
            device_id,
            subsystem_vendor: read_u16(&dir.join("subsystem_vendor")),
            subsystem_device: read_u16(&dir.join("subsystem_device")),
            card_name: card_name.clone(),
            product_name: human_name(device_id).map(str::to_string),
            is_igpu,
        });
        let _ = &card_dir;
    }
    out
}

/// Find the drm/cardN symlink for a PCI device; returns (card name,
/// path to the card's device dir).
pub fn find_drm_card(pci_dir: &Path) -> (Option<String>, Option<PathBuf>) {
    let drm = pci_dir.join("drm");
    let entries = match fs::read_dir(&drm) {
        Ok(e) => e,
        Err(_) => return (None, None),
    };
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().to_string();
        if name.starts_with("card") {
            let card_dir = entry.path().join("device");
            if card_dir.is_dir() {
                return (Some(name), Some(card_dir));
            }
        }
    }
    (None, None)
}

/// Read capabilities for one card.
pub fn capabilities(info: &GpuInfo, sysfs_root: &Path) -> GpuCapabilities {
    let pci_dir = sysfs_root.join(format!("bus/pci/devices/{}", info.pci_addr));
    let (card_name, card_dir) = find_drm_card(&pci_dir);
    let card_dir = match card_dir {
        Some(d) => d,
        None => {
            return GpuCapabilities {
                card_name: info.card_name.clone(),
                ..Default::default()
            }
        }
    };
    let _ = &card_name;
    let mut caps = GpuCapabilities {
        card_name: info.card_name.clone(),
        ..Default::default()
    };
    caps.od_clk_voltage = card_dir.join("pp_od_clk_voltage").exists();
    caps.fan_speed_curve = card_dir.join("pp_fan_speed_curve").exists();
    caps.dpm_states =
        card_dir.join("pp_num_states").exists() || card_dir.join("pp_dpm_sclk").exists();

    // hwmon: first hwmonN dir under device/hwmon
    if let Some(hwmon) = first_hwmon(&card_dir) {
        caps.power_cap = hwmon.join("power1_cap").exists();
        if caps.power_cap {
            let min = read_u64(&hwmon.join("power1_cap_min"));
            let max = read_u64(&hwmon.join("power1_cap_max"));
            let def = read_u64(&hwmon.join("power1_cap_default"));
            if let (Some(mn), Some(mx)) = (min, max) {
                caps.power_cap_range = Some((mn, mx, def.unwrap_or(mn)));
            }
        }
        caps.fan_auto = (1..=8).any(|i| hwmon.join(format!("fan{i}_auto")).exists());
        caps.fan_input = (1..=8).any(|i| hwmon.join(format!("fan{i}_input")).exists());
    }

    // gpu_metrics lives in the PCI device dir, not the card dir.
    let gm = pci_dir.join("gpu_metrics");
    if gm.exists() {
        caps.gpu_metrics = true;
        if let Ok(bytes) = fs::read(&gm) {
            caps.gpu_metrics_version = gpu_metrics_version(&bytes);
        }
    }
    caps
}

fn first_hwmon(card_dir: &Path) -> Option<PathBuf> {
    let hwmon = card_dir.join("hwmon");
    let entries = fs::read_dir(&hwmon).ok()?;
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().to_string();
        if name.starts_with("hwmon") {
            return Some(entry.path());
        }
    }
    None
}

fn read_u64(path: &Path) -> Option<u64> {
    read_to_string(path)?.trim().parse().ok()
}

/// Read one telemetry snapshot. Never wakes a runtime-suspended GPU:
/// if pci power/runtime_status is "suspended" and the card's
/// device/power_state is D3, report runtime_suspended and skip reads.
pub fn telemetry(info: &GpuInfo, sysfs_root: &Path) -> Telemetry {
    let pci_dir = sysfs_root.join(format!("bus/pci/devices/{}", info.pci_addr));
    let (card_name, card_dir) = find_drm_card(&pci_dir);
    let card_dir = match card_dir {
        Some(d) => d,
        None => {
            return Telemetry {
                card_name: info.card_name.clone(),
                ..Default::default()
            }
        }
    };
    let _ = &card_name;

    let runtime_status =
        read_to_string(&pci_dir.join("power/runtime_status")).map(|s| s.trim().to_string());
    let power_state = read_to_string(&card_dir.join("power_state")).map(|s| s.trim().to_string());
    if runtime_status.as_deref() == Some("suspended") && power_state.as_deref() == Some("D3") {
        return Telemetry {
            card_name: info.card_name.clone(),
            runtime_suspended: true,
            ..Default::default()
        };
    }

    let mut t = Telemetry {
        card_name: info.card_name.clone(),
        ..Default::default()
    };

    // temps from hwmon temp*_input with label mapping
    if let Some(hwmon) = first_hwmon(&card_dir) {
        for i in 1..=8 {
            let input = hwmon.join(format!("temp{i}_input"));
            let value = match read_to_string(&input).and_then(|s| s.trim().parse::<i64>().ok()) {
                Some(v) => v,
                None => continue,
            };
            let label = read_to_string(&hwmon.join(format!("temp{i}_label")));
            let name = map_hwmon_label(label.as_deref(), &format!("temp{i}"));
            t.temps.push((name, value));
        }
        // fan rpm
        for i in 1..=8 {
            let input = hwmon.join(format!("fan{i}_input"));
            if let Ok(v) = fs::read_to_string(&input) {
                if let Ok(rpm) = v.trim().parse::<u64>() {
                    t.fan_rpm = Some(rpm);
                    break;
                }
            }
        }
        // power: hwmon power1_input, else power1_average
        let power_uw = fs::read_to_string(&hwmon.join("power1_input"))
            .ok()
            .and_then(|s| s.trim().parse::<u64>().ok())
            .or_else(|| {
                fs::read_to_string(&hwmon.join("power1_average"))
                    .ok()
                    .and_then(|s| s.trim().parse::<u64>().ok())
            });
        if let Some(uw) = power_uw {
            t.power_w = Some(microwatts_to_w(uw));
        }
    }

    // clocks from pp_dpm_sclk / pp_dpm_mclk current state
    if let Some(content) = read_to_string(&card_dir.join("pp_dpm_sclk")) {
        t.gfx_clock_mhz = parse_dpm_current_mhz(&content);
    }
    if let Some(content) = read_to_string(&card_dir.join("pp_dpm_mclk")) {
        t.mclk_mhz = parse_dpm_current_mhz(&content);
    }

    // vram from the card's mem_info files. They live in the PCI device
    // dir, the card's device dir, or /sys/class/drm/cardN — check all.
    let drm_class = sysfs_root.join(format!("class/drm/{}", info.card_name));
    for base in [pci_dir.clone(), card_dir.clone(), drm_class] {
        if t.vram_total.is_none() {
            if let Some(v) = read_u64(&base.join("mem_info_vram_total")) {
                t.vram_total = Some(v);
            }
        }
        if t.vram_used.is_none() {
            if let Some(v) = read_u64(&base.join("mem_info_vram_used")) {
                t.vram_used = Some(v);
            }
        }
    }
    t
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pci_class_vendor_filter() {
        assert!(is_amdgpu_pci(0x1002, "0x030000"));
        assert!(is_amdgpu_pci(0x1002, "0x038000"));
        assert!(!is_amdgpu_pci(0x1002, "0x060400"));
        assert!(!is_amdgpu_pci(0x10de, "0x030000"));
        assert!(!is_amdgpu_pci(0x1002, "0x040300"));
    }

    #[test]
    fn hex_u16_parsing() {
        assert_eq!(parse_hex_u16("0x7551"), Some(0x7551));
        assert_eq!(parse_hex_u16("0x1586"), Some(0x1586));
        assert_eq!(parse_hex_u16(" 0x1002 "), Some(0x1002));
        assert_eq!(parse_hex_u16("garbage"), None);
    }

    #[test]
    fn dpm_current_line_parse() {
        assert_eq!(
            parse_dpm_current_mhz("S: 40Mhz *\n1: 500Mhz \n2: 2350Mhz \n"),
            Some(40)
        );
        assert_eq!(
            parse_dpm_current_mhz("0: 600Mhz \n1: 883Mhz *\n2: 2900Mhz \n"),
            Some(883)
        );
        assert_eq!(
            parse_dpm_current_mhz("0: 1200MHz *current\n1: 2400MHz\n"),
            Some(1200)
        );
        assert_eq!(parse_dpm_current_mhz("0: 600Mhz \n1: 883Mhz \n"), None);
    }

    #[test]
    fn hwmon_label_mapping() {
        assert_eq!(map_hwmon_label(Some("junction"), "temp2"), "junction");
        assert_eq!(map_hwmon_label(Some("  "), "temp2"), "temp2");
        assert_eq!(map_hwmon_label(None, "temp2"), "temp2");
    }

    #[test]
    fn power_uw_to_w() {
        assert!((microwatts_to_w(53_000_000) - 53.0).abs() < 1e-9);
        assert!((microwatts_to_w(300_000_000) - 300.0).abs() < 1e-9);
        assert_eq!(microwatts_to_w(0), 0.0);
    }

    #[test]
    fn gpu_metrics_version_byte() {
        assert_eq!(gpu_metrics_version(&[0x78, 0x00, 0x01]), Some(0x78));
        assert_eq!(gpu_metrics_version(&[0x08]), Some(0x08));
        assert_eq!(gpu_metrics_version(&[]), None);
    }

    #[test]
    fn human_name_map() {
        assert_eq!(human_name(0x7551), Some("Radeon AI PRO R9700 (gfx1201)"));
        assert_eq!(
            human_name(0x1586),
            Some("Radeon 8060S Graphics / Strix Halo iGPU (gfx1151)")
        );
        assert_eq!(human_name(0x1234), None);
    }
}

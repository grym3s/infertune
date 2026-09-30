//! Plain data types for InferTune (no external crates).
//!
//! Also carries the transactional mutation / optimizer / watchdog / gpu_metrics
//! modules ported from the R9700 tree (all self-contained: std only).
pub mod tx;
pub mod optimize;
pub mod watchdog;
pub mod gpu_metrics;

/// A discovered AMD GPU.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GpuInfo {
    /// PCI address, e.g. "0000:c7:00.0".
    pub pci_addr: String,
    /// PCI vendor id (0x1002 for AMD).
    pub vendor_id: u16,
    /// PCI device id (e.g. 0x7551 for R9700).
    pub device_id: u16,
    /// PCI subsystem vendor id, if present.
    pub subsystem_vendor: Option<u16>,
    /// PCI subsystem device id, if present.
    pub subsystem_device: Option<u16>,
    /// DRM card name, e.g. "card1".
    pub card_name: String,
    /// Human name, if known from the device-id map.
    pub product_name: Option<String>,
    /// Integrated (iGPU) vs discrete.
    pub is_igpu: bool,
}

/// Which controls exist on a card (presence + ranges where readable).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct GpuCapabilities {
    pub card_name: String,
    /// pp_od_clk_voltage present.
    pub od_clk_voltage: bool,
    /// power1_cap present in hwmon.
    pub power_cap: bool,
    /// (min, max, default) in µW, if readable.
    pub power_cap_range: Option<(u64, u64, u64)>,
    /// Fan control: pp_fan_speed_curve present.
    pub fan_speed_curve: bool,
    /// Fan control: any fan*_auto present.
    pub fan_auto: bool,
    /// Fan input present (fan1_input etc.).
    pub fan_input: bool,
    /// gpu_metrics file present.
    pub gpu_metrics: bool,
    /// gpu_metrics version byte (first byte of file).
    pub gpu_metrics_version: Option<u8>,
    /// DPM states present (pp_num_states / pp_dpm_sclk).
    pub dpm_states: bool,
}

/// One telemetry snapshot.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Telemetry {
    pub card_name: String,
    /// Runtime-suspended GPUs report this instead of forcing reads.
    pub runtime_suspended: bool,
    /// temps in 0.1°C (millidegrees) with labels, e.g. ("junction", 70000).
    pub temps: Vec<(String, i64)>,
    /// Current gfx clock in MHz, from pp_dpm_sclk "*current" line.
    pub gfx_clock_mhz: Option<u64>,
    /// Current mem clock in MHz, from pp_dpm_mclk "*current" line.
    pub mclk_mhz: Option<u64>,
    /// Power draw in W (converted from µW).
    pub power_w: Option<f64>,
    /// (used, total) VRAM bytes.
    pub vram_used: Option<u64>,
    pub vram_total: Option<u64>,
    /// Fan rpm, if a fan input exists.
    pub fan_rpm: Option<u64>,
}

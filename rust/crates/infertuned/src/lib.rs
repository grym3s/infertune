//! infertuned: a read-only Rust daemon speaking the existing protocol v1.0.
//!
//! Serves `hello`, `list_gpus`, `get_telemetry`, `get_state`, `get_limits`,
//! `subscribe`, `unsubscribe` and `daemon_status` over a Unix socket using
//! newline-delimited JSON-RPC. Every mutation method except `set_power_cap`
//! (gated behind `INFERUNTD_CAP_WRITER`; see `set_power_cap`) answers the
//! canonical `1003 Unsupported` error; an unknown method answers `-32601`.
//!
//! Read-only otherwise: never writes `/sys` directly, never opens
//! `/dev/dri/*`. Reuses `infertune-amdgpu` for discovery and the sysfs read
//! helpers.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;
use std::time::Instant;

use serde_json::{json, Value};

use infertune_amdgpu::{find_drm_card, human_name, parse_dpm_current_mhz};
use infertune_core::tx::HwCap;

/// The daemon protocol version we speak.
pub const PROTOCOL_VERSION: &str = "1.0";
/// The daemon version identity (mirrors shared/version.py).
pub const DAEMON_VERSION: &str = "1.0.0";
/// The driver name we report.
pub const DRIVER_NAME: &str = "amdgpu";
/// The daemon name we report in `hello`.
pub const DAEMON_NAME: &str = "infertuned";

/// Canonical error codes (shared/protocol.py).
pub const ERR_METHOD_NOT_FOUND: i64 = -32601;
pub const ERR_INVALID_PARAMS: i64 = -32602;
pub const ERR_PARSE_ERROR: i64 = -32700;
pub const ERR_GPU_NOT_FOUND: i64 = 1001;
pub const ERR_UNSUPPORTED: i64 = 1003;
pub const ERR_GPU_ASLEEP: i64 = 1005;
pub const ERR_INCOMPATIBLE_PROTOCOL: i64 = 1008;

/// The canonical message for every mutation method on this read-only core.
pub const UNSUPPORTED_MSG: &str = "Unsupported: read-only Rust core (Phase 1)";

/// Methods that mutate hardware and are therefore all `1003` on this core.
pub const MUTATION_METHODS: &[&str] = &[
    "set_power_cap",
    "set_voltage_offset",
    "set_clock_offset",
    "set_fan_mode",
    "set_fan_curve",
    "apply_profile",
    "reset_defaults",
    "list_profiles",
    "save_profile",
    "delete_profile",
    "set_auto_switch",
    "shutdown",
    "mock_load",
];

/// One discovered GPU as the daemon sees it (raw sysfs, pre-mapping).
#[derive(Debug, Clone)]
pub struct GpuRecord {
    /// PCI address, e.g. "0000:c7:00.0".
    pub pci_addr: String,
    /// The PCI device dir under /sys/bus/pci/devices.
    pub pci_dir: PathBuf,
    /// The card's device dir (…/drm/cardN/device).
    pub card_dir: PathBuf,
    /// The first hwmon dir under the card, if any.
    pub hwmon_dir: Option<PathBuf>,
    pub device_id: u16,
    pub subsystem_vendor: Option<u16>,
    pub subsystem_device: Option<u16>,
    /// Product name (from the device-id map) or "AMD GPU 0x%04x".
    pub name: String,
    /// VRAM total in MB, if readable.
    pub vram_mb: Option<i64>,
}

/// Per-GPU derived capabilities (the protocol `supports` block).
#[derive(Debug, Clone, Default)]
pub struct Supports {
    pub power_cap: bool,
    pub voltage_offset: bool,
    pub clock_offset: bool,
    pub fan_control: bool,
    pub runtime_pm: bool,
}

impl Supports {
    fn to_json(&self) -> Value {
        json!({
            "power_cap": self.power_cap,
            "voltage_offset": self.voltage_offset,
            "clock_offset": self.clock_offset,
            "fan_control": self.fan_control,
            "runtime_pm": self.runtime_pm,
        })
    }
}

/// The parsed `pp_od_clk_voltage` content, mirroring the Python
/// `_parse_od_clk_voltage`. Only the presence flags matter for `supports`.
#[derive(Debug, Clone, Default)]
pub struct OdInfo {
    /// A `VDDGFX_OFFSET: a mV b mV` range line was present.
    pub vddgfx_offset_range: bool,
    /// An `SCLK_OFFSET: a Mhz b Mhz` range line was present.
    pub sclk_offset_range: bool,
    /// A single `<n>Mhz` line under `OD_SCLK` (the RDNA3/4 offset form).
    pub sclk_offset_present: bool,
    /// The actual `(min, max)` mV pair from the `VDDGFX_OFFSET` range line,
    /// when present — used by `get_limits` to report a real range instead
    /// of just the presence flag above.
    pub vddgfx_offset_range_mv: Option<(f64, f64)>,
    /// The actual `(min, max)` MHz pair from the `SCLK_OFFSET` range line,
    /// when present — used by `get_limits`.
    pub sclk_offset_range_mhz: Option<(f64, f64)>,
}

fn read_trim(path: &std::path::Path) -> Option<String> {
    std::fs::read_to_string(path).ok().map(|s| s.trim().to_string())
}

fn read_i64(path: &std::path::Path) -> Option<i64> {
    read_trim(path).and_then(|s| s.parse().ok())
}

/// Parse `pp_od_clk_voltage` text. Mirrors `linux_sysfs._parse_od_clk_voltage`.
pub fn parse_od_clk_voltage(text: &str) -> OdInfo {
    let mut info = OdInfo::default();
    let mut section: Option<String> = None;
    let mut sclk_lines: Vec<String> = Vec::new();

    for raw in text.lines() {
        let line = raw.trim();
        if line.is_empty() {
            continue;
        }
        let upper = line.to_uppercase();
        let key = upper.trim_end_matches(':');
        if line.ends_with(':')
            && matches!(
                key,
                "OD_SCLK" | "OD_VDDGFX_OFFSET" | "OD_RANGE"
            )
        {
            section = Some(key.to_string());
            continue;
        }
        match section.as_deref() {
            Some("OD_SCLK") => sclk_lines.push(line.to_string()),
            Some("OD_VDDGFX_OFFSET") => {
                if od_number_unit(line, "mV") {
                    // vddgfx offset value present (not a range); the range flag
                    // is set separately below.
                }
            }
            Some("OD_RANGE") => {
                // "NAME: a Mhz b Mhz"
                if let Some((name, a, b)) = od_range_line(line, "Mhz") {
                    if name.eq_ignore_ascii_case("SCLK_OFFSET") {
                        info.sclk_offset_range = true;
                        info.sclk_offset_range_mhz = Some((a as f64, b as f64));
                        continue;
                    }
                }
                // "NAME: a mV b mV"
                if let Some((name, a, b)) = od_range_line(line, "mV") {
                    if name.eq_ignore_ascii_case("VDDGFX_OFFSET") {
                        info.vddgfx_offset_range = true;
                        info.vddgfx_offset_range_mv = Some((a as f64, b as f64));
                    }
                }
            }
            _ => {}
        }
    }

    if sclk_lines.len() == 1 {
        if od_number_unit(&sclk_lines[0], "Mhz") {
            info.sclk_offset_present = true;
        }
    }
    info
}

/// Does `line` match `^\s*(-?\d+)\s*<unit>\s*$` (case-insensitive unit)?
fn od_number_unit(line: &str, unit: &str) -> bool {
    let trimmed = line.trim();
    let lower = trimmed.to_lowercase();
    let unit_l = unit.to_lowercase();
    let rest = match lower.strip_suffix(unit_l.as_str()) {
        Some(r) => r,
        None => return false,
    };
    // rest must be "<digits><space>..."; the last non-space token before the
    // unit must be an (optional sign) integer.
    let rest = rest.trim_end();
    let last = rest.split_whitespace().last().unwrap_or("");
    let last = last.trim_end_matches(' ');
    let digits = last.strip_prefix('-').unwrap_or(last);
    !digits.is_empty() && digits.bytes().all(|b| b.is_ascii_digit())
}

/// Does `line` match `^\s*([A-Z_]+):\s*(-?\d+)\s*<unit>\s+(-?\d+)\s*<unit>\s*$`?
///
/// The number and unit may be glued (`-200mv`) or separated (`-200 mV`); the
/// real R9700 `pp_od_clk_voltage` uses the glued form, and Python's
/// `_OD_RANGE_MV_LINE_RE` / `_OD_RANGE_LINE_RE` match both via `\s*`.
fn od_range_line(line: &str, unit: &str) -> Option<(String, i64, i64)> {
    let trimmed = line.trim();
    let (name, rest) = trimmed.split_once(':')?;
    let name = name.trim().to_string();
    if name.is_empty() || !name.chars().all(|c| c.is_ascii_uppercase() || c == '_') {
        return None;
    }
    let tokens = rest.split_whitespace().collect::<Vec<_>>();
    let (a, b) = match tokens.len() {
        // Separated form: "num unit num unit".
        4 => {
            let a = tokens[0].parse::<i64>().ok()?;
            if !tokens[1].eq_ignore_ascii_case(unit) {
                return None;
            }
            let b = tokens[2].parse::<i64>().ok()?;
            if !tokens[3].eq_ignore_ascii_case(unit) {
                return None;
            }
            (a, b)
        }
        // Glued form: "numunit numunit".
        2 => {
            let a = glued_number_unit(tokens[0], unit)?;
            let b = glued_number_unit(tokens[1], unit)?;
            (a, b)
        }
        _ => return None,
    };
    Some((name, a, b))
}

/// Parse a glued `<num><unit>` token (e.g. `-200mv`) into an i64, checking the
/// unit suffix case-insensitively. Returns None unless the token is a signed
/// integer immediately followed by exactly the expected unit.
fn glued_number_unit(token: &str, unit: &str) -> Option<i64> {
    let lower = token.to_lowercase();
    let unit_l = unit.to_lowercase();
    let num_part = lower.strip_suffix(unit_l.as_str())?;
    let num_part = num_part.trim_end();
    if num_part.is_empty() {
        return None;
    }
    let digits = num_part.strip_prefix('-').unwrap_or(num_part);
    if !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    num_part.parse::<i64>().ok()
}

/// Derive the protocol `supports` block for one GPU from the raw files.
pub fn derive_supports(rec: &GpuRecord) -> Supports {
    let mut s = Supports::default();
    if let Some(hwmon) = &rec.hwmon_dir {
        s.power_cap = hwmon.join("power1_cap_min").exists() && hwmon.join("power1_cap_max").exists();
    }
    // OD content-based voltage/clock support.
    let od_path = rec.card_dir.join("pp_od_clk_voltage");
    if let Some(text) = read_trim(&od_path) {
        let od = parse_od_clk_voltage(&text);
        s.voltage_offset = od.vddgfx_offset_range;
        s.clock_offset = od.sclk_offset_range && od.sclk_offset_present;
    }
    // Fan control: the OD fan-curve interface, or the legacy pwm1+pwm1_enable.
    let od_fan = rec.card_dir.join("gpu_od/fan_ctrl/fan_curve").exists();
    let legacy = rec
        .hwmon_dir
        .as_ref()
        .map(|h| h.join("pwm1").exists() && h.join("pwm1_enable").exists())
        .unwrap_or(false);
    s.fan_control = od_fan || legacy;
    // Runtime PM: power/control reads "auto".
    let control = read_trim(&rec.pci_dir.join("power/control"));
    s.runtime_pm = control.as_deref() == Some("auto");
    s
}

/// Is the card provably awake? `power/runtime_status` reads exactly "active".
pub fn is_awake(pci_dir: &std::path::Path) -> bool {
    read_trim(&pci_dir.join("power/runtime_status")).as_deref() == Some("active")
}

/// InferTune hard power ceiling (watts). Safety invariant: driver ranges are
/// never permission to exceed this; `power_cap_tx` intersects them.
pub const HARD_MAX_W: u64 = 400;

/// `Limits.source` values (shared/protocol.py `LIMITS_SOURCE_*`): the ranges
/// were just read from awake hardware, or they are genuinely unknown because
/// the card is asleep and this read-only core keeps no on-disk cache
/// (docs/SAFETY.md S2: a sleeping card is never woken just to answer
/// `get_limits`, and an unknown range is a null, never a guessed zero).
pub const LIMITS_SOURCE_LIVE: &str = "live";
pub const LIMITS_SOURCE_UNKNOWN: &str = "unknown";

/// Read `power1_cap_min`/`power1_cap_max`/`power1_cap_default` (microwatts)
/// from a hwmon dir, converting to watts. `None` if either bound is
/// missing or unreadable; the default is independently optional.
fn power_cap_range_w(hwmon: &std::path::Path) -> Option<(f64, f64, Option<f64>)> {
    let lo = read_i64(&hwmon.join("power1_cap_min"))?;
    let hi = read_i64(&hwmon.join("power1_cap_max"))?;
    let dflt = read_i64(&hwmon.join("power1_cap_default")).map(|d| d as f64 / 1_000_000.0);
    Some((lo as f64 / 1_000_000.0, hi as f64 / 1_000_000.0, dflt))
}

/// Build a `range` JSON object (shared/protocol.py `Range`); `default` is
/// omitted entirely when `None`, matching `Range.to_dict()`.
fn range_json(min: Option<f64>, max: Option<f64>, default: Option<f64>) -> Value {
    let mut m = serde_json::Map::new();
    m.insert("min".to_string(), min.map(Value::from).unwrap_or(Value::Null));
    m.insert("max".to_string(), max.map(Value::from).unwrap_or(Value::Null));
    if let Some(d) = default {
        m.insert("default".to_string(), Value::from(d));
    }
    Value::Object(m)
}

/// Build the `get_limits` result for one GPU (shared/protocol.py `Limits`).
///
/// Read-only and PM-safe: while the GPU is asleep, S2 forbids reading
/// hwmon/`pp_od_clk_voltage` at all (that read can itself be what wakes the
/// card on some driver versions), so every range is an honest `unknown`
/// with a reason rather than a value read while suspended or a fabricated
/// zero. This read-only core carries no on-disk Limits cache (unlike the
/// Python driver's per-identity cache), so "asleep" always answers
/// `source: "unknown"`; it never guesses a stale cached range.
pub fn get_limits_json(rec: &GpuRecord, supports: &Supports) -> Value {
    let mut unknown_reasons = serde_json::Map::new();
    let (power_cap_w, voltage_offset_mv, clock_offset_mhz, source);

    if is_awake(&rec.pci_dir) {
        source = LIMITS_SOURCE_LIVE;

        power_cap_w = match rec.hwmon_dir.as_ref().and_then(|h| power_cap_range_w(h)) {
            Some((lo, hi, dflt)) => range_json(Some(lo), Some(hi), dflt),
            None => {
                unknown_reasons.insert(
                    "power_cap_w".to_string(),
                    json!("power1_cap_min/power1_cap_max are missing or unreadable; the power cap range is unknown"),
                );
                range_json(None, None, None)
            }
        };

        let od_info = read_trim(&rec.card_dir.join("pp_od_clk_voltage")).map(|t| parse_od_clk_voltage(&t));

        voltage_offset_mv = match od_info.as_ref().and_then(|o| o.vddgfx_offset_range_mv) {
            Some((lo, hi)) => range_json(Some(lo), Some(hi), None),
            None => {
                unknown_reasons.insert(
                    "voltage_offset_mv".to_string(),
                    json!("pp_od_clk_voltage has no VDDGFX_OFFSET range; the voltage offset range is unknown"),
                );
                range_json(None, None, None)
            }
        };

        clock_offset_mhz = if supports.clock_offset {
            match od_info.as_ref().and_then(|o| o.sclk_offset_range_mhz) {
                Some((lo, hi)) => range_json(Some(lo), Some(hi), None),
                None => {
                    unknown_reasons.insert(
                        "clock_offset_mhz".to_string(),
                        json!("pp_od_clk_voltage has no SCLK_OFFSET range; the clock offset range is unknown"),
                    );
                    range_json(None, None, None)
                }
            }
        } else {
            Value::Null
        };
    } else {
        source = LIMITS_SOURCE_UNKNOWN;
        let asleep_reason = "gpu is asleep (runtime-suspended); the range cannot be read without waking it";
        power_cap_w = range_json(None, None, None);
        unknown_reasons.insert("power_cap_w".to_string(), json!(asleep_reason));
        voltage_offset_mv = range_json(None, None, None);
        unknown_reasons.insert("voltage_offset_mv".to_string(), json!(asleep_reason));
        clock_offset_mhz = if supports.clock_offset {
            unknown_reasons.insert("clock_offset_mhz".to_string(), json!(asleep_reason));
            range_json(None, None, None)
        } else {
            Value::Null
        };
    }

    let mut out = serde_json::Map::new();
    out.insert("gpu".to_string(), json!(rec.pci_addr));
    out.insert("power_cap_w".to_string(), power_cap_w);
    out.insert("voltage_offset_mv".to_string(), voltage_offset_mv);
    out.insert("clock_offset_mhz".to_string(), clock_offset_mhz);
    out.insert("fan_pwm_pct".to_string(), range_json(Some(0.0), Some(100.0), None));
    out.insert("temp_c".to_string(), json!({ "max_safe": 90.0, "emergency": 95.0 }));
    if source != LIMITS_SOURCE_LIVE {
        out.insert("source".to_string(), json!(source));
    }
    if !unknown_reasons.is_empty() {
        out.insert("unknown_reasons".to_string(), Value::Object(unknown_reasons));
    }
    Value::Object(out)
}

/// ISO-8601 local timestamp (e.g. `2026-09-30T15:30:00+0800`) via libc FFI,
/// so `verified_at` is timezone-aware without pulling in chrono.
fn now_iso8601_local() -> String {
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let mut t = libc::time_t::try_from(secs).unwrap_or(0);
    let mut tm = unsafe { std::mem::zeroed::<libc::tm>() };
    unsafe {
        libc::localtime_r(&mut t, &mut tm);
    }
    let mut buf = [0u8; 64];
    unsafe {
        libc::strftime(
            buf.as_mut_ptr().cast::<i8>(),
            buf.len(),
            b"%Y-%m-%dT%H:%M:%S%z\0".as_ptr().cast::<i8>(),
            &tm,
        );
    }
    String::from_utf8_lossy(&buf)
        .trim_end_matches('\0')
        .to_string()
}

/// Build the protocol `list_gpus` entry for one GPU.
pub fn gpu_info_json(rec: &GpuRecord, supports: &Supports) -> Value {
    let subsystem = match (rec.subsystem_vendor, rec.subsystem_device) {
        (Some(v), Some(d)) => Some(format!("{:04X}:{:04X}", v, d)),
        _ => None,
    };
    json!({
        "id": rec.pci_addr,
        "name": rec.name,
        "vendor_id": "0x1002",
        "device_id": format!("0x{:04X}", rec.device_id),
        "subsystem": subsystem,
        "bus": rec.pci_addr,
        "driver": DRIVER_NAME,
        "vram_mb": rec.vram_mb,
        "supports": supports.to_json(),
        "capabilities": {},
    })
}

/// Build a `hello` result.
pub fn hello_json(ctx: &DaemonCtx) -> Value {
    json!({
        "name": DAEMON_NAME,
        "version": DAEMON_VERSION,
        "platform": "linux",
        "mock": false,
        "pid": std::process::id(),
        "socket": ctx.socket_path,
        "driver": DRIVER_NAME,
        "protocol": PROTOCOL_VERSION,
        "capabilities": {},
    })
}

/// Build a `daemon_status` result.
pub fn daemon_status_json(ctx: &DaemonCtx, gpu_ids: &[String]) -> Value {
    json!({
        "uptime_s": ctx.start.elapsed().as_secs_f64(),
        "connections": ctx.connections.load(Ordering::Relaxed),
        "driver": DRIVER_NAME,
        "gpus": gpu_ids,
        "watchdog": { "armed": false, "last_event": null },
        "applied": {},
        "runtime_evidence": {},
    })
}

/// Build the `get_state` result for one GPU (the amendment shape).
pub fn get_state_json(rec: &GpuRecord, verified_at: Option<&str>) -> Value {
    let awake = is_awake(&rec.pci_dir);
    let power_cap_w = if awake {
        rec.hwmon_dir
            .as_ref()
            .and_then(|h| read_i64(&h.join("power1_cap")))
            .map(|uw| uw as f64 / 1_000_000.0)
    } else {
        None
    };
    // runtime_pm.status: only "active"/"suspended" are surfaced verbatim.
    let status_raw = read_trim(&rec.pci_dir.join("power/runtime_status"));
    let status = match status_raw.as_deref() {
        Some("active") => "active",
        Some("suspended") => "suspended",
        _ => "unknown",
    };
    json!({
        "gpu": rec.pci_addr,
        "power_cap_w": power_cap_w,
        "voltage_offset_mv": null,
        "clock_offset_mhz": null,
        "fan": { "mode": "auto", "pwm_pct": null, "curve": null },
        "profile": null,
        "runtime_pm": { "status": status, "control": null },
        "stock": true,
        "ts": std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0),
        "verified_at": verified_at.map(Value::from).unwrap_or(Value::Null),
    })
}

/// Build a `get_telemetry` sample for one GPU (the protocol TelemetrySample).
pub fn get_telemetry_json(rec: &GpuRecord) -> Value {
    let hwmon = rec.hwmon_dir.clone();
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);

    // temps: hwmon temp*_label -> temp*_input (millidegrees / 1000).
    let mut junction = None;
    let mut edge = None;
    let mut memory = None;
    if let Some(hwmon) = &hwmon {
        for i in 1..=8 {
            let input = hwmon.join(format!("temp{i}_input"));
            let value = match read_i64(&input) {
                Some(v) => v,
                None => continue,
            };
            let label = read_trim(&hwmon.join(format!("temp{i}_label")))
                .map(|l| l.to_lowercase())
                .unwrap_or_default();
            let c = value as f64 / 1000.0;
            match label.as_str() {
                "junction" => junction = Some(c),
                "edge" => edge = Some(c),
                "mem" | "memory" => memory = Some(c),
                _ => {}
            }
        }
    }

    // power: power1_average else power1_input (µW -> W).
    let power_w = hwmon.as_ref().and_then(|h| {
        read_i64(&h.join("power1_average"))
            .or_else(|| read_i64(&h.join("power1_input")))
            .map(|uw| uw as f64 / 1_000_000.0)
    });

    // fan rpm + pwm.
    let fan_rpm = hwmon.as_ref().and_then(|h| read_i64(&h.join("fan1_input")));
    let fan_pwm_pct = hwmon
        .as_ref()
        .and_then(|h| read_i64(&h.join("pwm1")))
        .map(|raw| (raw as f64 / 255.0 * 100.0).round() / 10.0);

    // clocks: hwmon freq1/2_input (µHz -> MHz) else DPM current.
    let gfx = hwmon
        .as_ref()
        .and_then(|h| read_i64(&h.join("freq1_input")))
        .map(|uhz| uhz as f64 / 1_000_000.0)
        .or_else(|| {
            read_trim(&rec.card_dir.join("pp_dpm_sclk"))
                .and_then(|c| parse_dpm_current_mhz(&c).map(|m| m as f64))
        });
    let mem = hwmon
        .as_ref()
        .and_then(|h| read_i64(&h.join("freq2_input")))
        .map(|uhz| uhz as f64 / 1_000_000.0)
        .or_else(|| {
            read_trim(&rec.card_dir.join("pp_dpm_mclk"))
                .and_then(|c| parse_dpm_current_mhz(&c).map(|m| m as f64))
        });

    // busy %.
    let busy_pct = read_i64(&rec.pci_dir.join("gpu_busy_percent")).map(|v| v as f64);

    // vram used MB.
    let vram_used_mb = read_i64(&rec.pci_dir.join("mem_info_vram_used"))
        .or_else(|| read_i64(&rec.card_dir.join("mem_info_vram_used")))
        .map(|b| (b / (1024 * 1024)) as i64);

    // voltage mV.
    let voltage_mv = hwmon
        .as_ref()
        .and_then(|h| read_i64(&h.join("in0_input")))
        .map(|v| v as f64);

    json!({
        "gpu": rec.pci_addr,
        "ts": now,
        "awake": true,
        "temp_c": { "junction": junction, "edge": edge, "memory": memory },
        "power_w": power_w,
        "fan_rpm": fan_rpm,
        "fan_pwm_pct": fan_pwm_pct,
        "clock_mhz": { "gfx": gfx, "mem": mem },
        "busy_pct": busy_pct,
        "vram_used_mb": vram_used_mb,
        "voltage_mv": voltage_mv,
    })
}

/// Shared daemon context for request handlers.
pub struct DaemonCtx {
    pub socket_path: String,
    pub start: Instant,
    pub connections: AtomicUsize,
    /// Discovered GPUs (pci_addr -> record).
    pub gpus: HashMap<String, GpuRecord>,
    /// Derived supports per GPU (pci_addr -> Supports).
    pub supports: HashMap<String, Supports>,
    /// Last verified power-cap timestamp per GPU (pci_addr -> ISO-8601 local).
    /// Set only after a successful write-path apply; otherwise stays null.
    pub verified_at: Mutex<HashMap<String, String>>,
}

impl DaemonCtx {
    pub fn new(socket_path: String) -> Self {
        Self {
            socket_path,
            start: Instant::now(),
            connections: AtomicUsize::new(0),
            gpus: HashMap::new(),
            supports: HashMap::new(),
            verified_at: Mutex::new(HashMap::new()),
        }
    }

    /// Discover GPUs from a sysfs root.
    pub fn discover(&mut self, sysfs_root: &std::path::Path) {
        for info in infertune_amdgpu::discover(sysfs_root) {
            let pci_dir = sysfs_root.join(format!("bus/pci/devices/{}", info.pci_addr));
            let (_, card_dir) = find_drm_card(&pci_dir);
            let card_dir = match card_dir {
                Some(d) => d,
                None => continue,
            };
            let hwmon_dir = first_hwmon(&card_dir);
            let name = info
                .product_name
                .clone()
                .or_else(|| human_name(info.device_id).map(str::to_string))
                .unwrap_or_else(|| format!("AMD GPU 0x{:04X}", info.device_id));
            let vram_mb = [pci_dir.clone(), card_dir.clone()]
                .iter()
                .find_map(|base| read_i64(&base.join("mem_info_vram_total")))
                .map(|b| (b / (1024 * 1024)) as i64);
            let rec = GpuRecord {
                pci_addr: info.pci_addr.clone(),
                pci_dir,
                card_dir,
                hwmon_dir,
                device_id: info.device_id,
                subsystem_vendor: info.subsystem_vendor,
                subsystem_device: info.subsystem_device,
                name,
                vram_mb,
            };
            let supports = derive_supports(&rec);
            self.supports.insert(rec.pci_addr.clone(), supports);
            self.gpus.insert(rec.pci_addr.clone(), rec);
        }
    }

    fn gpu_ids(&self) -> Vec<String> {
        let mut ids: Vec<String> = self.gpus.keys().cloned().collect();
        ids.sort();
        ids
    }
}

fn first_hwmon(card_dir: &std::path::Path) -> Option<PathBuf> {
    let hwmon = card_dir.join("hwmon");
    let entries = std::fs::read_dir(&hwmon).ok()?;
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().to_string();
        if name.starts_with("hwmon") {
            return Some(entry.path());
        }
    }
    None
}

/// Dispatch a JSON-RPC method. Returns either a `result` value or an
/// `(code, message)` error. `params` is the (possibly empty) params object.
pub fn dispatch(ctx: &DaemonCtx, method: &str, params: &Value) -> Result<Value, (i64, String)> {
    match method {
        "hello" => {
            let client = params.get("client").and_then(Value::as_str);
            let version = params.get("version").and_then(Value::as_str);
            if client.is_none() || version.is_none() {
                return Err((
                    ERR_INVALID_PARAMS,
                    "hello requires {client: str, version: str}".to_string(),
                ));
            }
            let client_protocol = params
                .get("protocol")
                .and_then(Value::as_str)
                .unwrap_or(PROTOCOL_VERSION);
            if protocol_major(client_protocol) != protocol_major(PROTOCOL_VERSION) {
                return Err((
                    ERR_INCOMPATIBLE_PROTOCOL,
                    format!(
                        "client protocol {client_protocol} is incompatible with daemon protocol {PROTOCOL_VERSION}"
                    ),
                ));
            }
            Ok(hello_json(ctx))
        }
        "list_gpus" => {
            let ids = ctx.gpu_ids();
            let mut arr = Vec::new();
            for id in &ids {
                if let (Some(rec), Some(sup)) = (ctx.gpus.get(id), ctx.supports.get(id)) {
                    arr.push(gpu_info_json(rec, sup));
                }
            }
            Ok(Value::Array(arr))
        }
        "get_telemetry" => {
            let gpu = require_gpu_param(params)?;
            let rec = ctx
                .gpus
                .get(&gpu)
                .cloned()
                .ok_or((ERR_GPU_NOT_FOUND, format!("unknown gpu {gpu}")))?;
            if !is_awake(&rec.pci_dir) {
                return Err((ERR_GPU_ASLEEP, format!("gpu {gpu} is asleep")));
            }
            Ok(get_telemetry_json(&rec))
        }
        "get_state" => {
            let gpu = require_gpu_param(params)?;
            let rec = ctx
                .gpus
                .get(&gpu)
                .cloned()
                .ok_or((ERR_GPU_NOT_FOUND, format!("unknown gpu {gpu}")))?;
            let va = ctx.verified_at.lock().unwrap().get(&gpu).cloned();
            Ok(get_state_json(&rec, va.as_deref()))
        }
        "subscribe" => {
            let gpu = require_gpu_param(params)?;
            if !ctx.gpus.contains_key(&gpu) {
                return Err((ERR_GPU_NOT_FOUND, format!("unknown gpu {gpu}")));
            }
            Ok(json!({ "subscribed": true }))
        }
        "unsubscribe" => {
            let gpu = require_gpu_param(params)?;
            if !ctx.gpus.contains_key(&gpu) {
                return Err((ERR_GPU_NOT_FOUND, format!("unknown gpu {gpu}")));
            }
            Ok(json!({ "subscribed": false }))
        }
        "daemon_status" => Ok(daemon_status_json(ctx, &ctx.gpu_ids())),
        "get_limits" => {
            let gpu = require_gpu_param(params)?;
            let rec = ctx
                .gpus
                .get(&gpu)
                .cloned()
                .ok_or((ERR_GPU_NOT_FOUND, format!("unknown gpu {gpu}")))?;
            let supports = ctx.supports.get(&gpu).cloned().unwrap_or_default();
            Ok(get_limits_json(&rec, &supports))
        }
        "set_power_cap" => set_power_cap(ctx, params),
        m if MUTATION_METHODS.contains(&m) => Err((ERR_UNSUPPORTED, UNSUPPORTED_MSG.to_string())),
        _ => Err((
            ERR_METHOD_NOT_FOUND,
            format!("method not found: {method}"),
        )),
    }
}

fn require_gpu_param(params: &Value) -> Result<String, (i64, String)> {
    match params.get("gpu").and_then(Value::as_str) {
        Some(g) if !g.is_empty() => Ok(g.to_string()),
        _ => Err((
            ERR_INVALID_PARAMS,
            "'gpu' must be a non-empty string".to_string(),
        )),
    }
}

/// Optional power-cap write path (Phase 2). Active only when
/// `INFERUNTD_CAP_WRITER` is set (a command; the value in microwatts arrives on
/// stdin — same contract as OLD SudoTeeCap). Writer unset -> `1003 Unsupported`,
/// exactly as the read-only Phase 1. Never writes `/sys` directly: the only
/// mutation route is the injected writer command. Applies only to
/// `power1_cap`-capable cards (the R9700); the iGPU stays `1003`.
fn set_power_cap(ctx: &DaemonCtx, params: &Value) -> Result<Value, (i64, String)> {
    // Writer env first: unset -> 1003, regardless of params or gpu. This keeps
    // the writer-off regression (mutation_methods_unsupported, verify_daemon.py)
    // green, since they call set_power_cap with no env set.
    let Some(writer) = std::env::var("INFERUNTD_CAP_WRITER").ok().filter(|s| !s.is_empty()) else {
        return Err((ERR_UNSUPPORTED, UNSUPPORTED_MSG.to_string()));
    };
    let gpu = require_gpu_param(params)?;
    let rec = ctx
        .gpus
        .get(&gpu)
        .cloned()
        .ok_or((ERR_GPU_NOT_FOUND, format!("unknown gpu {gpu}")))?;
    // R9700-only: the write path applies only to power1_cap-capable cards.
    if !ctx.supports.get(&gpu).map(|s| s.power_cap).unwrap_or(false) {
        return Err((ERR_UNSUPPORTED, UNSUPPORTED_MSG.to_string()));
    }
    let power_w = params
        .get("power_w")
        .and_then(Value::as_u64)
        .ok_or((
            ERR_INVALID_PARAMS,
            "'power_w' must be a non-negative integer".to_string(),
        ))?;
    // Fake-dir override for tests (mirrors OLD INFERUNTD_FAKE_DIR).
    let dir: PathBuf = std::env::var("INFERUNTD_FAKE_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|_| rec.hwmon_dir.clone().unwrap_or_default());
    let hw = infertune_core::tx::SudoTeeCap { dir: &dir, write_cmd: &writer };
    // Snapshot (previous) before the tx.
    let previous_power_w = hw.read().map(|(c, _, _)| c / 1_000_000);
    // Run the ported transaction: snapshot -> validate -> write -> readback ->
    // commit/rollback.
    match infertune_core::tx::power_cap_tx(&hw, power_w, HARD_MAX_W) {
        Ok(w) => {
            let readback_power_w = hw.read().map(|(c, _, _)| c / 1_000_000);
            ctx.verified_at.lock().unwrap().entry(gpu.clone()).or_insert_with(now_iso8601_local);
            Ok(json!({
                "gpu": gpu,
                "applied_power_w": w,
                "previous_power_w": previous_power_w.map(Value::from).unwrap_or(Value::Null),
                "readback_power_w": readback_power_w.map(Value::from).unwrap_or(Value::Null),
                "rolled_back": false,
            }))
        }
        Err(e) => {
            let readback_power_w = hw.read().map(|(c, _, _)| c / 1_000_000);
            Ok(json!({
                "gpu": gpu,
                "applied_power_w": Value::Null,
                "previous_power_w": previous_power_w.map(Value::from).unwrap_or(Value::Null),
                "readback_power_w": readback_power_w.map(Value::from).unwrap_or(Value::Null),
                "rolled_back": true,
                "error": e.to_string(),
            }))
        }
    }
}

/// The major part of a "N.M" protocol string, or an error.
pub fn protocol_major(v: &str) -> i64 {
    v.split('.')
        .next()
        .and_then(|s| s.parse::<i64>().ok())
        .unwrap_or(0)
}

/// Build a JSON-RPC response line for a request id.
pub fn response_line(id: &Value, result: Result<Value, (i64, String)>) -> Value {
    match result {
        Ok(r) => json!({ "jsonrpc": "2.0", "id": id, "result": r }),
        Err((code, message)) => json!({
            "jsonrpc": "2.0",
            "id": id,
            "error": { "code": code, "message": message }
        }),
    }
}

/// Build a telemetry notification (no id).
pub fn telemetry_notification(rec: &GpuRecord) -> Value {
    json!({ "jsonrpc": "2.0", "method": "telemetry", "params": get_telemetry_json(rec) })
}

/// Parse one request line into (id, method, params). A notification (no id)
/// has id = Null.
pub fn parse_request(line: &str) -> Result<(Value, String, Value), (i64, String)> {
    let v: Value = serde_json::from_str(line)
        .map_err(|e| (ERR_PARSE_ERROR, format!("invalid json: {e}")))?;
    let method = v
        .get("method")
        .and_then(Value::as_str)
        .ok_or((ERR_PARSE_ERROR, "missing method".to_string()))?
        .to_string();
    let id = v.get("id").cloned().unwrap_or(Value::Null);
    let params = v.get("params").cloned().unwrap_or(Value::Object(
        serde_json::Map::new(),
    ));
    Ok((id, method, params))
}

/// The max request line size (1 MiB), per the transport spec.
pub const MAX_REQUEST_BYTES: usize = 1024 * 1024;

#[cfg(test)]
mod tests {
    use super::*;

    /// Serializes tests that mutate process env (INFERUNTD_CAP_WRITER /
    /// INFERUNTD_FAKE_DIR), since Rust runs tests in parallel threads.
    static ENV_LOCK: Mutex<()> = Mutex::new(());

    fn ctx() -> DaemonCtx {
        let mut c = DaemonCtx::new("/tmp/test.sock".to_string());
        // Two fake GPUs so handlers can be exercised without /sys.
        // Paths point at a non-existent base so is_awake() is false and
        // runtime_status reads fail deterministically (no real /sys needed).
        let base = "/nonexistent/infertuned-test";
        let rec1 = GpuRecord {
            pci_addr: "0000:c7:00.0".to_string(),
            pci_dir: PathBuf::from(format!("{base}/0000:c7:00.0")),
            card_dir: PathBuf::from(format!("{base}/0000:c7:00.0/drm/card1/device")),
            hwmon_dir: Some(PathBuf::from(
                format!("{base}/0000:c7:00.0/drm/card1/device/hwmon/hwmon3"),
            )),
            device_id: 0x7551,
            subsystem_vendor: Some(0x1002),
            subsystem_device: Some(0x0001),
            name: "Radeon AI PRO R9700 (gfx1201)".to_string(),
            vram_mb: Some(32624),
        };
        let rec2 = GpuRecord {
            pci_addr: "0000:c9:00.0".to_string(),
            pci_dir: PathBuf::from(format!("{base}/0000:c9:00.0")),
            card_dir: PathBuf::from(format!("{base}/0000:c9:00.0/drm/card2/device")),
            hwmon_dir: Some(PathBuf::from(
                format!("{base}/0000:c9:00.0/drm/card2/device/hwmon/hwmon4"),
            )),
            device_id: 0x1586,
            subsystem_vendor: None,
            subsystem_device: None,
            name: "AMD GPU 0x1586".to_string(),
            vram_mb: Some(98304),
        };
        c.supports.insert(
            rec1.pci_addr.clone(),
            Supports {
                power_cap: true,
                voltage_offset: true,
                clock_offset: false,
                fan_control: true,
                runtime_pm: false,
            },
        );
        c.supports.insert(
            rec2.pci_addr.clone(),
            Supports {
                power_cap: false,
                voltage_offset: false,
                clock_offset: false,
                fan_control: false,
                runtime_pm: false,
            },
        );
        c.gpus.insert(rec1.pci_addr.clone(), rec1);
        c.gpus.insert(rec2.pci_addr.clone(), rec2);
        c
    }

    /// Build a fake hwmon dir (power1_cap/min/max in microwatts) plus a writer
    /// script that tees stdin into power1_cap and appends to a marker file.
    /// `corrupt` makes the writer write a wrong value so the read-back mismatches.
    /// Returns (dir, writer_cmd, marker_path).
    fn fake_hwmon(
        t: &tempfile::TempDir,
        cap_uw: u64,
        min_uw: u64,
        max_uw: u64,
        corrupt: bool,
    ) -> (PathBuf, String, PathBuf) {
        let dir = t.path().join("hwmon");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("power1_cap"), format!("{cap_uw}")).unwrap();
        std::fs::write(dir.join("power1_cap_min"), format!("{min_uw}")).unwrap();
        std::fs::write(dir.join("power1_cap_max"), format!("{max_uw}")).unwrap();
        let marker = t.path().join("writer_invoked");
        let wscript = t.path().join("writer.sh");
        let value = if corrupt { "999999999" } else { "$val" };
        let body = format!(
            "val=$(cat); echo \"{value}\" > {}/power1_cap; touch {}\n",
            dir.display(),
            marker.display()
        );
        std::fs::write(&wscript, body).unwrap();
        let writer_cmd = format!("sh {}", wscript.display());
        (dir, writer_cmd, marker)
    }

    /// Set the writer env for the duration of the test, restoring it after.
    fn with_writer<F: FnOnce()>(writer: &str, dir: &PathBuf, f: F) {
        let _g = ENV_LOCK.lock().unwrap();
        std::env::set_var("INFERUNTD_CAP_WRITER", writer);
        std::env::set_var("INFERUNTD_FAKE_DIR", dir.as_os_str());
        f();
        std::env::remove_var("INFERUNTD_CAP_WRITER");
        std::env::remove_var("INFERUNTD_FAKE_DIR");
    }

    #[test]
    fn set_power_cap_writer_unset_is_1003() {
        let _g = ENV_LOCK.lock().unwrap();
        std::env::remove_var("INFERUNTD_CAP_WRITER");
        std::env::remove_var("INFERUNTD_FAKE_DIR");
        let c = ctx();
        let (code, msg) = dispatch(
            &c,
            "set_power_cap",
            &json!({"gpu":"0000:c7:00.0","power_w":250}),
        )
        .unwrap_err();
        assert_eq!(code, ERR_UNSUPPORTED);
        assert_eq!(msg, UNSUPPORTED_MSG);
    }

    #[test]
    fn set_power_cap_happy_path_applies_and_verifies() {
        let t = tempfile::tempdir().unwrap();
        let (dir, writer, marker) = fake_hwmon(&t, 300_000_000, 210_000_000, 330_000_000, false);
        with_writer(&writer, &dir, || {
            let c = ctx();
            let r = dispatch(
                &c,
                "set_power_cap",
                &json!({"gpu":"0000:c7:00.0","power_w":250}),
            )
            .unwrap();
            assert_eq!(r["gpu"], "0000:c7:00.0");
            assert_eq!(r["applied_power_w"], 250);
            assert_eq!(r["previous_power_w"], 300);
            assert_eq!(r["readback_power_w"], 250);
            assert_eq!(r["rolled_back"], false);
            assert!(marker.exists(), "writer must be invoked on success");
            // verified_at becomes an ISO-8601 local string.
            let va = c.verified_at.lock().unwrap().get("0000:c7:00.0").cloned();
            assert!(va.is_some(), "verified_at must be set after success");
            assert!(va.unwrap().contains("T"), "must be ISO-8601");
        });
    }

    #[test]
    fn set_power_cap_corrupt_readback_rolls_back() {
        let t = tempfile::tempdir().unwrap();
        let (dir, writer, _marker) = fake_hwmon(&t, 300_000_000, 210_000_000, 330_000_000, true);
        with_writer(&writer, &dir, || {
            let c = ctx();
            let r = dispatch(
                &c,
                "set_power_cap",
                &json!({"gpu":"0000:c7:00.0","power_w":250}),
            )
            .unwrap();
            assert_eq!(r["rolled_back"], true);
            assert!(r["error"].as_str().is_some(), "must carry an error");
            // verified_at stays null on rollback.
            assert!(c.verified_at.lock().unwrap().get("0000:c7:00.0").is_none());
        });
    }

    #[test]
    fn set_power_cap_out_of_range_refuses_without_writer() {
        let t = tempfile::tempdir().unwrap();
        let (dir, writer, marker) = fake_hwmon(&t, 300_000_000, 210_000_000, 330_000_000, false);
        with_writer(&writer, &dir, || {
            let c = ctx();
            // 400 > hw max 330 -> refused before the writer is invoked.
            let r = dispatch(
                &c,
                "set_power_cap",
                &json!({"gpu":"0000:c7:00.0","power_w":400}),
            )
            .unwrap();
            assert_eq!(r["rolled_back"], true);
            assert!(r["error"].as_str().is_some());
            assert!(!marker.exists(), "out-of-range must not invoke the writer");
        });
    }

    #[test]
    fn fan_methods_stay_unsupported_even_with_cap_writer_active() {
        // Owner correction 2026-10-01: INFERUNTD_CAP_WRITER is a transitional
        // power-cap-only path. Fan engage/curve policy stays on r9700-tunerd
        // until plan-8, so infertuned must never grow a second fan writer --
        // not even once a power-cap writer is configured.
        let t = tempfile::tempdir().unwrap();
        let (dir, writer, _marker) = fake_hwmon(&t, 300_000_000, 210_000_000, 330_000_000, false);
        with_writer(&writer, &dir, || {
            let c = ctx();
            for m in ["set_fan_mode", "set_fan_curve"] {
                let (code, msg) = dispatch(&c, m, &json!({"gpu":"0000:c7:00.0"})).unwrap_err();
                assert_eq!(code, ERR_UNSUPPORTED, "{m} must stay 1003 even with a power-cap writer configured");
                assert_eq!(msg, UNSUPPORTED_MSG);
            }
        });
    }

    #[test]
    fn set_power_cap_igpu_stays_1003() {
        let t = tempfile::tempdir().unwrap();
        let (dir, writer, _marker) = fake_hwmon(&t, 300_000_000, 210_000_000, 330_000_000, false);
        with_writer(&writer, &dir, || {
            let c = ctx();
            // The iGPU (0000:c9:00.0) has power_cap=false -> 1003 regardless.
            let (code, msg) = dispatch(
                &c,
                "set_power_cap",
                &json!({"gpu":"0000:c9:00.0","power_w":250}),
            )
            .unwrap_err();
            assert_eq!(code, ERR_UNSUPPORTED);
            assert_eq!(msg, UNSUPPORTED_MSG);
        });
    }

    #[test]
    fn parse_request_ok() {
        let (id, method, params) =
            parse_request(r#"{"jsonrpc":"2.0","id":1,"method":"get_telemetry","params":{"gpu":"0000:c7:00.0"}}"#)
                .unwrap();
        assert_eq!(id, json!(1));
        assert_eq!(method, "get_telemetry");
        assert_eq!(params["gpu"], "0000:c7:00.0");
    }

    #[test]
    fn parse_request_notification_has_null_id() {
        let (id, method, _) =
            parse_request(r#"{"jsonrpc":"2.0","method":"subscribe","params":{"gpu":"x"}}"#)
                .unwrap();
        assert_eq!(id, Value::Null);
        assert_eq!(method, "subscribe");
    }

    #[test]
    fn parse_request_bad_json() {
        let (code, _) = parse_request("not json").unwrap_err();
        assert_eq!(code, ERR_PARSE_ERROR);
    }

    #[test]
    fn od_parser_vddgfx_range() {
        let text = "OD_VDDGFX_OFFSET:\n0 mV\nOD_RANGE:\nVDDGFX_OFFSET: -200 mV 200 mV\nSCLK_OFFSET: 0 Mhz 250 Mhz\n";
        let od = parse_od_clk_voltage(text);
        assert!(od.vddgfx_offset_range);
        assert!(od.sclk_offset_range);
        assert!(!od.sclk_offset_present);
    }

    #[test]
    fn od_parser_sclk_offset_form() {
        let text = "OD_SCLK:\n100 Mhz\nOD_RANGE:\nSCLK_OFFSET: 0 Mhz 250 Mhz\n";
        let od = parse_od_clk_voltage(text);
        assert!(od.sclk_offset_range);
        assert!(od.sclk_offset_present);
        assert!(!od.vddgfx_offset_range);
    }

    #[test]
    fn od_parser_r9700_glued_real_content() {
        // The real R9700 (0000:c7:00.0) pp_od_clk_voltage content. The number
        // and unit are GLUED ("VDDGFX_OFFSET: -200mv 0mv", "SCLK_OFFSET:
        // -500Mhz 1000Mhz") — the Python daemon matches both glued and
        // separated forms via `\s*`, so voltage_offset must be true.
        let text = "OD_SCLK_OFFSET:\n0Mhz\nOD_MCLK:\n0: 97Mhz\n1: 1259MHz\nOD_RANGE:\nSCLK_OFFSET:    -500Mhz       1000Mhz\nMCLK:      97Mhz       1500Mhz\nVDDGFX_OFFSET:    -200mv          0mv\nOD_VDDGFX_OFFSET:\n0mV\n";
        let od = parse_od_clk_voltage(text);
        assert!(od.vddgfx_offset_range, "R9700 glued VDDGFX_OFFSET range must parse");
        assert!(od.sclk_offset_range);
        assert!(!od.sclk_offset_present, "OD_SCLK_OFFSET header is not OD_SCLK; no single-line offset");
    }

    #[test]
    fn od_parser_8060s_all_false() {
        // The real 8060S (0000:c9:00.0) pp_od_clk_voltage content: OD_SCLK has
        // two "N: freq" lines (legacy absolute-clock form, not an offset) and
        // OD_RANGE has only "SCLK:" (not SCLK_OFFSET) with no VDDGFX range.
        let text = "OD_SCLK:\n0:        600Mhz\n1:       2900Mhz\nOD_RANGE:\nSCLK:     600Mhz       2900Mhz\n";
        let od = parse_od_clk_voltage(text);
        assert!(!od.vddgfx_offset_range);
        assert!(!od.sclk_offset_range);
        assert!(!od.sclk_offset_present, "two-line OD_SCLK is the legacy absolute form, not an offset");
    }

    #[test]
    fn derive_supports_r9700_glued() {
        // End-to-end: a GpuRecord whose pp_od_clk_voltage holds the real R9700
        // glued content must derive voltage_offset=true, clock_offset=false.
        let dir = tempfile::tempdir().unwrap();
        let pci = dir.path().join("0000:c7:00.0");
        let card = pci.join("drm/card1/device");
        std::fs::create_dir_all(&card).unwrap();
        std::fs::write(
            card.join("pp_od_clk_voltage"),
            "OD_RANGE:\nVDDGFX_OFFSET:    -200mv          0mv\nSCLK_OFFSET:    -500Mhz       1000Mhz\n",
        )
        .unwrap();
        let rec = GpuRecord {
            pci_addr: "0000:c7:00.0".to_string(),
            pci_dir: pci.clone(),
            card_dir: card.clone(),
            hwmon_dir: Some(card.join("hwmon/hwmon3")),
            device_id: 0x7551,
            subsystem_vendor: Some(0x1002),
            subsystem_device: Some(0x0001),
            name: "Radeon AI PRO R9700 (gfx1201)".to_string(),
            vram_mb: Some(32624),
        };
        let s = derive_supports(&rec);
        assert!(s.voltage_offset, "R9700 glued content -> voltage_offset=true");
        assert!(!s.clock_offset, "no single-line OD_SCLK offset -> clock_offset=false");
    }

    #[test]
    fn hello_shape() {
        let c = ctx();
        let r = dispatch(&c, "hello", &json!({"client":"t","version":"1.0"})).unwrap();
        assert_eq!(r["name"], "infertuned");
        assert_eq!(r["protocol"], "1.0");
        assert_eq!(r["driver"], "amdgpu");
        assert_eq!(r["platform"], "linux");
        assert!(r["capabilities"].is_object());
    }

    #[test]
    fn hello_missing_params() {
        let c = ctx();
        let (code, _) = dispatch(&c, "hello", &json!({})).unwrap_err();
        assert_eq!(code, ERR_INVALID_PARAMS);
    }

    #[test]
    fn hello_incompatible_protocol() {
        let c = ctx();
        let (code, _) = dispatch(
            &c,
            "hello",
            &json!({"client":"t","version":"1.0","protocol":"2.0"}),
        )
        .unwrap_err();
        assert_eq!(code, ERR_INCOMPATIBLE_PROTOCOL);
    }

    #[test]
    fn list_gpus_shape() {
        let c = ctx();
        let r = dispatch(&c, "list_gpus", &json!({})).unwrap();
        let arr = r.as_array().unwrap();
        assert_eq!(arr.len(), 2);
        let ids: Vec<&str> = arr.iter().map(|g| g["id"].as_str().unwrap()).collect();
        assert!(ids.contains(&"0000:c7:00.0"));
        assert!(ids.contains(&"0000:c9:00.0"));
        let r9700 = arr.iter().find(|g| g["id"] == "0000:c7:00.0").unwrap();
        assert_eq!(r9700["vendor_id"], "0x1002");
        assert_eq!(r9700["driver"], "amdgpu");
        assert_eq!(r9700["vram_mb"], 32624);
        assert_eq!(r9700["supports"]["power_cap"], true);
        assert_eq!(r9700["supports"]["voltage_offset"], true);
        assert_eq!(r9700["supports"]["clock_offset"], false);
        assert_eq!(r9700["supports"]["fan_control"], true);
        assert_eq!(r9700["supports"]["runtime_pm"], false);
        assert_eq!(r9700["subsystem"], "1002:0001");
        assert_eq!(r9700["bus"], "0000:c7:00.0");
    }

    #[test]
    fn mutation_methods_unsupported() {
        let c = ctx();
        for m in MUTATION_METHODS {
            let (code, msg) = dispatch(&c, m, &json!({})).unwrap_err();
            assert_eq!(code, ERR_UNSUPPORTED);
            assert_eq!(msg, UNSUPPORTED_MSG);
        }
    }

    #[test]
    fn unknown_method_not_found() {
        let c = ctx();
        let (code, _) = dispatch(&c, "nope", &json!({})).unwrap_err();
        assert_eq!(code, ERR_METHOD_NOT_FOUND);
    }

    #[test]
    fn get_state_shape() {
        let c = ctx();
        let r = dispatch(&c, "get_state", &json!({"gpu":"0000:c7:00.0"}))
            .unwrap();
        assert_eq!(r["gpu"], "0000:c7:00.0");
        assert_eq!(r["voltage_offset_mv"], Value::Null);
        assert_eq!(r["clock_offset_mhz"], Value::Null);
        assert_eq!(r["fan"]["mode"], "auto");
        assert_eq!(r["fan"]["pwm_pct"], Value::Null);
        assert_eq!(r["fan"]["curve"], Value::Null);
        assert_eq!(r["profile"], Value::Null);
        assert_eq!(r["stock"], true);
        assert_eq!(r["verified_at"], Value::Null);
        assert!(r["ts"].as_f64().unwrap() > 0.0);
        // power/control is "on" on this box, so status must be "unknown".
        assert_eq!(r["runtime_pm"]["status"], "unknown");
        assert_eq!(r["runtime_pm"]["control"], Value::Null);
    }

    #[test]
    fn get_state_unknown_gpu() {
        let c = ctx();
        let (code, _) = dispatch(&c, "get_state", &json!({"gpu":"0000:zz:00.0"}))
            .unwrap_err();
        assert_eq!(code, ERR_GPU_NOT_FOUND);
    }

    #[test]
    fn get_limits_is_not_a_mutation_method() {
        // The whole point of this feature: get_limits must answer for real,
        // never the canonical 1003 every other write-side method gets.
        assert!(!MUTATION_METHODS.contains(&"get_limits"));
    }

    #[test]
    fn get_limits_asleep_is_unknown_with_nulls_not_zeros() {
        // The fake ctx()'s GPUs point at a nonexistent /sys base, so
        // is_awake() is false here, matching an asleep (or never-probed)
        // card: S2 forbids reading hwmon/pp_od_clk_voltage in that state,
        // so every range must be null with a reason, never a fabricated 0.
        let c = ctx();
        let r = dispatch(&c, "get_limits", &json!({"gpu":"0000:c7:00.0"})).unwrap();
        assert_eq!(r["gpu"], "0000:c7:00.0");
        assert_eq!(r["source"], "unknown");
        assert_eq!(r["power_cap_w"]["min"], Value::Null);
        assert_eq!(r["power_cap_w"]["max"], Value::Null);
        assert_eq!(r["voltage_offset_mv"]["min"], Value::Null);
        assert_eq!(r["voltage_offset_mv"]["max"], Value::Null);
        // 0000:c7:00.0's fake Supports has clock_offset=false, so the field
        // itself is absent (null), not merely an unknown range.
        assert_eq!(r["clock_offset_mhz"], Value::Null);
        assert_eq!(r["fan_pwm_pct"]["min"], 0.0);
        assert_eq!(r["fan_pwm_pct"]["max"], 100.0);
        assert_eq!(r["temp_c"]["max_safe"], 90.0);
        assert_eq!(r["temp_c"]["emergency"], 95.0);
        let reasons = r["unknown_reasons"].as_object().unwrap();
        assert!(reasons.contains_key("power_cap_w"));
        assert!(reasons.contains_key("voltage_offset_mv"));
        assert!(!reasons.contains_key("clock_offset_mhz"), "unsupported field has no reason, same as Python");
    }

    #[test]
    fn get_limits_awake_reads_real_ranges() {
        // Point the fake R9700 GPU at a temp dir that is "active" and has
        // real power1_cap_min/max/default + pp_od_clk_voltage content, and
        // assert get_limits reads the actual ranges (watts, mV, MHz).
        let tmp = tempfile::tempdir().unwrap();
        let pci_dir = tmp.path().join("0000:c7:00.0");
        let card_dir = pci_dir.join("drm/card1/device");
        let hwmon_dir = card_dir.join("hwmon/hwmon3");
        std::fs::create_dir_all(pci_dir.join("power")).unwrap();
        std::fs::create_dir_all(&hwmon_dir).unwrap();
        std::fs::write(pci_dir.join("power/runtime_status"), "active\n").unwrap();
        std::fs::write(hwmon_dir.join("power1_cap_min"), "210000000").unwrap();
        std::fs::write(hwmon_dir.join("power1_cap_max"), "330000000").unwrap();
        std::fs::write(hwmon_dir.join("power1_cap_default"), "300000000").unwrap();
        std::fs::write(
            card_dir.join("pp_od_clk_voltage"),
            "OD_RANGE:\nVDDGFX_OFFSET:    -200mv          0mv\nSCLK_OFFSET:    -500Mhz       1000Mhz\n",
        )
        .unwrap();

        let mut c = ctx();
        let rec = c.gpus.get_mut("0000:c7:00.0").unwrap();
        rec.pci_dir = pci_dir;
        rec.card_dir = card_dir;
        rec.hwmon_dir = Some(hwmon_dir);
        // The fixture's OD content has a real SCLK_OFFSET range, so flip
        // this GPU's fake Supports to clock_offset=true to exercise that
        // branch too (0000:c9:00.0 already covers "field absent").
        c.supports.get_mut("0000:c7:00.0").unwrap().clock_offset = true;

        let r = dispatch(&c, "get_limits", &json!({"gpu":"0000:c7:00.0"})).unwrap();
        assert_eq!(r["gpu"], "0000:c7:00.0");
        // "live" is the default and is never serialized, matching
        // shared/protocol.py Limits.to_dict().
        assert_eq!(r.get("source"), None);
        assert_eq!(r["power_cap_w"]["min"], 210.0);
        assert_eq!(r["power_cap_w"]["max"], 330.0);
        assert_eq!(r["power_cap_w"]["default"], 300.0);
        assert_eq!(r["voltage_offset_mv"]["min"], -200.0);
        assert_eq!(r["voltage_offset_mv"]["max"], 0.0);
        assert_eq!(r["clock_offset_mhz"]["min"], -500.0);
        assert_eq!(r["clock_offset_mhz"]["max"], 1000.0);
        assert_eq!(r["fan_pwm_pct"]["min"], 0.0);
        assert_eq!(r["fan_pwm_pct"]["max"], 100.0);
        assert!(r.get("unknown_reasons").is_none(), "every field was read; nothing to explain");
    }

    #[test]
    fn get_limits_awake_missing_power_cap_files_is_unknown() {
        // Awake, but no power1_cap_min/max in hwmon (e.g. the iGPU): the
        // power cap range is unknown with a reason, never a guessed 0-0.
        let tmp = tempfile::tempdir().unwrap();
        let pci_dir = tmp.path().join("0000:c9:00.0");
        std::fs::create_dir_all(pci_dir.join("power")).unwrap();
        std::fs::write(pci_dir.join("power/runtime_status"), "active\n").unwrap();

        let mut c = ctx();
        let rec = c.gpus.get_mut("0000:c9:00.0").unwrap();
        rec.pci_dir = pci_dir.clone();
        rec.card_dir = pci_dir.join("drm/card2/device");
        rec.hwmon_dir = None;

        let r = dispatch(&c, "get_limits", &json!({"gpu":"0000:c9:00.0"})).unwrap();
        assert_eq!(r.get("source"), None, "awake is the live default, not serialized");
        assert_eq!(r["power_cap_w"]["min"], Value::Null);
        assert_eq!(r["power_cap_w"]["max"], Value::Null);
        assert_eq!(r["voltage_offset_mv"]["min"], Value::Null);
        assert_eq!(r["clock_offset_mhz"], Value::Null, "0000:c9:00.0's fake Supports has clock_offset=false");
        let reasons = r["unknown_reasons"].as_object().unwrap();
        assert!(reasons.contains_key("power_cap_w"));
        assert!(reasons.contains_key("voltage_offset_mv"));
    }

    #[test]
    fn get_limits_unknown_gpu() {
        let c = ctx();
        let (code, _) = dispatch(&c, "get_limits", &json!({"gpu":"0000:zz:00.0"}))
            .unwrap_err();
        assert_eq!(code, ERR_GPU_NOT_FOUND);
    }

    #[test]
    fn subscribe_unsubscribe() {
        let c = ctx();
        let r = dispatch(&c, "subscribe", &json!({"gpu":"0000:c7:00.0"}))
            .unwrap();
        assert_eq!(r["subscribed"], true);
        let r = dispatch(&c, "unsubscribe", &json!({"gpu":"0000:c7:00.0"}))
            .unwrap();
        assert_eq!(r["subscribed"], false);
        let (code, _) = dispatch(&c, "subscribe", &json!({"gpu":"0000:zz:00.0"}))
            .unwrap_err();
        assert_eq!(code, ERR_GPU_NOT_FOUND);
    }

    #[test]
    fn daemon_status_shape() {
        let c = ctx();
        let r = dispatch(&c, "daemon_status", &json!({})).unwrap();
        assert!(r["uptime_s"].as_f64().unwrap() >= 0.0);
        assert!(r["connections"].as_u64().unwrap() >= 0);
        assert_eq!(r["driver"], "amdgpu");
        assert_eq!(r["watchdog"]["armed"], false);
        assert_eq!(r["watchdog"]["last_event"], Value::Null);
        assert!(r["applied"].is_object());
        assert!(r["runtime_evidence"].is_object());
        let gpus: Vec<&str> = r["gpus"]
            .as_array()
            .unwrap()
            .iter()
            .map(|g| g.as_str().unwrap())
            .collect();
        assert_eq!(gpus.len(), 2);
    }

    #[test]
    fn response_line_shapes() {
        let ok = response_line(&json!(1), Ok(json!({"a":1})));
        assert_eq!(ok["result"]["a"], 1);
        assert_eq!(ok["id"], 1);
        let err = response_line(&json!(2), Err((ERR_UNSUPPORTED, UNSUPPORTED_MSG.to_string())));
        assert_eq!(err["error"]["code"], ERR_UNSUPPORTED);
    }

    #[test]
    fn get_telemetry_asleep_when_not_active() {
        // Use a fake GPU whose pci_dir runtime_status is not "active" (the
        // fake /sys path does not exist, so is_awake is false).
        let c = ctx();
        let (code, _) = dispatch(&c, "get_telemetry", &json!({"gpu":"0000:c7:00.0"}))
            .unwrap_err();
        assert_eq!(code, ERR_GPU_ASLEEP);
    }

    #[test]
    fn get_telemetry_shape_when_awake() {
        // Point the fake GPU at a temp dir whose runtime_status reads "active".
        let tmp = tempfile::tempdir().unwrap();
        let pci_dir = tmp.path().join("0000:c7:00.0");
        std::fs::create_dir_all(pci_dir.join("power")).unwrap();
        std::fs::write(pci_dir.join("power/runtime_status"), "active\n").unwrap();
        let mut c = ctx();
        let rec = c.gpus.get_mut("0000:c7:00.0").unwrap();
        rec.pci_dir = pci_dir.clone();
        rec.card_dir = pci_dir.join("drm/card1/device");
        rec.hwmon_dir = Some(pci_dir.join("drm/card1/device/hwmon/hwmon3"));
        let r = dispatch(&c, "get_telemetry", &json!({"gpu":"0000:c7:00.0"}))
            .unwrap();
        assert_eq!(r["awake"], true);
        assert_eq!(r["gpu"], "0000:c7:00.0");
        assert!(r["temp_c"].is_object());
        assert!(r["clock_mhz"].is_object());
        // No sensor files exist in the temp dir, so all are null.
        assert_eq!(r["power_w"], Value::Null);
        assert_eq!(r["temp_c"]["junction"], Value::Null);
    }
}

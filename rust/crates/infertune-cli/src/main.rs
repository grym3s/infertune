//! infertune-cli — read-only AMD GPU discovery, capabilities, telemetry.
//!
//! Subcommands:
//!   devices
//!   capabilities <card>
//!   telemetry <card> [--watch]
//!
//! Read-only: never modifies /sys, never opens /dev/dri/*, no ioctls.

use std::path::Path;
use std::thread;
use std::time::Duration;

use infertune_amdgpu::{capabilities, discover, telemetry};

fn sysfs_root() -> &'static str {
    "/sys"
}

fn resolve_card<'a>(
    gpus: &'a [infertune_core::GpuInfo],
    name: &str,
) -> Option<&'a infertune_core::GpuInfo> {
    gpus.iter().find(|g| g.card_name == name)
}

fn cmd_devices() -> i32 {
    let gpus = discover(Path::new(sysfs_root()));
    if gpus.is_empty() {
        eprintln!("no AMD GPUs found under /sys/bus/pci/devices");
        return 1;
    }
    for g in &gpus {
        let name = match g.product_name.as_deref() {
            Some(n) => n.to_string(),
            None => format!("unknown (0x{:04x})", g.device_id),
        };
        let kind = if g.is_igpu { "igpu" } else { "dgpu" };
        println!(
            "{}  {}  0x{:04x}  {}  {}",
            g.card_name, g.pci_addr, g.device_id, name, kind
        );
    }
    0
}

fn cmd_capabilities(card: &str) -> i32 {
    let gpus = discover(Path::new(sysfs_root()));
    let g = match resolve_card(&gpus, card) {
        Some(g) => g,
        None => {
            eprintln!("unknown card '{card}'");
            return 1;
        }
    };
    let c = capabilities(g, Path::new(sysfs_root()));
    println!("capabilities {}:", c.card_name);
    println!("  pp_od_clk_voltage:  {}", yesno(c.od_clk_voltage));
    println!("  power1_cap:         {}", yesno(c.power_cap));
    if let Some((mn, mx, df)) = c.power_cap_range {
        println!(
            "    range: {}W - {}W (default {}W)",
            mn / 1_000_000,
            mx / 1_000_000,
            df / 1_000_000
        );
    }
    println!("  fan_speed_curve:    {}", yesno(c.fan_speed_curve));
    println!("  fan_auto:           {}", yesno(c.fan_auto));
    println!("  fan_input:          {}", yesno(c.fan_input));
    println!("  gpu_metrics:        {}", yesno(c.gpu_metrics));
    if let Some(v) = c.gpu_metrics_version {
        println!("    version byte:     0x{v:02x}");
    }
    println!("  dpm_states:         {}", yesno(c.dpm_states));
    0
}

fn yesno(b: bool) -> &'static str {
    if b {
        "yes"
    } else {
        "no"
    }
}

fn print_snapshot(t: &infertune_core::Telemetry) {
    if t.runtime_suspended {
        println!("{}: runtime-suspended", t.card_name);
        return;
    }
    println!("{}:", t.card_name);
    for (label, millideg) in &t.temps {
        println!("  temp[{}]: {:.1} C", label, *millideg as f64 / 1000.0);
    }
    if let Some(mhz) = t.gfx_clock_mhz {
        println!("  gfx clock: {mhz} MHz");
    }
    if let Some(mhz) = t.mclk_mhz {
        println!("  mem clock: {mhz} MHz");
    }
    if let Some(w) = t.power_w {
        println!("  power: {w:.1} W");
    }
    if let (Some(used), Some(total)) = (t.vram_used, t.vram_total) {
        println!(
            "  vram: {:.1} / {:.1} GiB",
            used as f64 / (1u64 << 30) as f64,
            total as f64 / (1u64 << 30) as f64
        );
    }
    if let Some(rpm) = t.fan_rpm {
        println!("  fan: {rpm} rpm");
    }
}

fn cmd_telemetry(card: &str, watch: bool) -> i32 {
    let gpus = discover(Path::new(sysfs_root()));
    let g = match resolve_card(&gpus, card) {
        Some(g) => g,
        None => {
            eprintln!("unknown card '{card}'");
            return 1;
        }
    };
    loop {
        let t = telemetry(g, Path::new(sysfs_root()));
        print_snapshot(&t);
        if !watch {
            break;
        }
        thread::sleep(Duration::from_secs(1));
        print!("\x1b[2J\x1b[H");
    }
    0
}

/// Hand-rolled arg parsing: [subcommand] [card] [--watch].
fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let code = match args.first().map(String::as_str) {
        Some("devices") => cmd_devices(),
        Some("capabilities") => match args.get(1) {
            Some(card) => cmd_capabilities(card),
            None => {
                eprintln!("usage: infertune-cli capabilities <card>");
                1
            }
        },
        Some("telemetry") => {
            let watch = args.iter().any(|a| a == "--watch");
            let card = args.get(1).filter(|a| a.as_str() != "--watch");
            match card {
                Some(card) => cmd_telemetry(card, watch),
                None => {
                    eprintln!("usage: infertune-cli telemetry <card> [--watch]");
                    1
                }
            }
        }
        Some(other) => {
            eprintln!("unknown subcommand '{other}'");
            eprintln!(
                "usage: infertune-cli [devices | capabilities <card> | telemetry <card> [--watch]]"
            );
            2
        }
        None => {
            eprintln!(
                "usage: infertune-cli [devices | capabilities <card> | telemetry <card> [--watch]]"
            );
            2
        }
    };
    std::process::exit(code);
}

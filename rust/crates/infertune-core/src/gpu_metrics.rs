//! gpu_metrics blob header parser (READ-ONLY; never opens /dev/dri).
//!
//! Parses only the verified 8-byte little-endian header of
//! `card*/device/gpu_metrics`. table1/table2 field parsing is deferred
//! until the kernel struct layout is verified (kernel master path moved;
//! do not fetch).
use std::fs;
use std::path::Path;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct GpuMetricsHeader {
    pub structure_major: u8, // @0
    pub structure_minor: u8, // @1
    pub size: u8,            // @2
    pub asic_id: u8,         // @3
    pub current_time_s: u32, // @4..8 LE
}

#[derive(Debug, PartialEq, Eq)]
pub enum GpuMetricsError {
    TooShort { got: usize },
    Read(String),
}

impl std::fmt::Display for GpuMetricsError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::TooShort { got } => write!(f, "gpu_metrics buffer too short: {got} bytes, need 8"),
            Self::Read(e) => write!(f, "read failed: {e}"),
        }
    }
}

impl std::error::Error for GpuMetricsError {}

pub fn parse(buf: &[u8]) -> Result<GpuMetricsHeader, GpuMetricsError> {
    let h = buf
        .get(..8)
        .ok_or(GpuMetricsError::TooShort { got: buf.len() })?;
    Ok(GpuMetricsHeader {
        structure_major: h[0],
        structure_minor: h[1],
        size: h[2],
        asic_id: h[3],
        current_time_s: u32::from_le_bytes([h[4], h[5], h[6], h[7]]),
    })
}

/// Read the gpu_metrics sysfs file (READ-ONLY) and parse its header.
pub fn from_sysfs(card_dev_dir: &Path) -> Result<GpuMetricsHeader, GpuMetricsError> {
    let buf = fs::read(card_dev_dir.join("gpu_metrics"))
        .map_err(|e| GpuMetricsError::Read(e.to_string()))?;
    parse(&buf)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 8+ byte synthetic fixture: 4 header bytes + u32 LE time.
    fn fixture(header: &[u8], time: u32) -> Vec<u8> {
        let mut v = header.to_vec();
        v.extend_from_slice(&time.to_le_bytes());
        v
    }

    #[test]
    fn parses_r9700_live_layout() {
        let h = parse(&fixture(&[120, 0, 1, 3], 5046337)).unwrap();
        assert_eq!(h, GpuMetricsHeader {
            structure_major: 120,
            structure_minor: 0,
            size: 1,
            asic_id: 3,
            current_time_s: 5046337,
        });
    }

    #[test]
    fn parses_igpu_live_layout() {
        let h = parse(&fixture(&[8, 1, 3, 0], 368645562)).unwrap();
        assert_eq!(h, GpuMetricsHeader {
            structure_major: 8,
            structure_minor: 1,
            size: 3,
            asic_id: 0,
            current_time_s: 368645562,
        });
    }

    #[test]
    fn rejects_short_buffers() {
        assert_eq!(parse(&[]), Err(GpuMetricsError::TooShort { got: 0 }));
        assert_eq!(parse(&[1, 2, 3, 4, 5, 6, 7]), Err(GpuMetricsError::TooShort { got: 7 }));
    }

    #[test]
    fn ignores_bytes_beyond_header() {
        // Live blobs are 120/264 bytes; only the first 8 are parsed.
        let mut buf = fixture(&[120, 0, 1, 3], 5046337);
        buf.extend(std::iter::repeat(0xAB).take(112));
        assert_eq!(parse(&buf).unwrap().current_time_s, 5046337);
    }
}

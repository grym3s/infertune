//! Transactional mutation: snapshot -> validate -> write -> read-back -> commit/rollback.
//! Back-end is injected so tests run against a fake sysfs tree and production
//! passes the real hwmon dir. The caller (daemon) must be the single writer.
use std::fs;
use std::io::Write;
use std::path::Path;

/// Read/write surface so a test can simulate flaky hardware.
pub trait HwCap {
    /// Current power1_cap in microwatts, plus hw min/max.
    fn read(&self) -> Option<(u64, u64, u64)>; // (cap, min, max)
    fn write_cap(&self, uw: u64) -> Result<(), String>;
}

pub struct SysfsCap<'a> {
    pub dir: &'a Path,
}

/// Writes via an external command (e.g. `sudo -n tee <path>`, sudoers-granted
/// on this box) reading reads from the sysfs dir. Handover backend.
pub struct SudoTeeCap<'a> {
    pub dir: &'a Path,
    pub write_cmd: &'a str, // shell command; value arrives on stdin
}

fn read_uw(p: &std::path::Path) -> Option<u64> {
    fs::read_to_string(p).ok()?.trim().parse().ok()
}

impl HwCap for SysfsCap<'_> {
    fn read(&self) -> Option<(u64, u64, u64)> {
        Some((
            read_uw(&self.dir.join("power1_cap"))?,
            read_uw(&self.dir.join("power1_cap_min"))?,
            read_uw(&self.dir.join("power1_cap_max"))?,
        ))
    }
    fn write_cap(&self, uw: u64) -> Result<(), String> {
        let mut f = fs::OpenOptions::new().write(true).open(self.dir.join("power1_cap"))
            .map_err(|e| e.to_string())?;
        write!(f, "{uw}").and_then(|_| f.flush()).map_err(|e| e.to_string())
    }
}

impl HwCap for SudoTeeCap<'_> {
    fn read(&self) -> Option<(u64, u64, u64)> {
        Some((
            read_uw(&self.dir.join("power1_cap"))?,
            read_uw(&self.dir.join("power1_cap_min"))?,
            read_uw(&self.dir.join("power1_cap_max"))?,
        ))
    }
    fn write_cap(&self, uw: u64) -> Result<(), String> {
        use std::io::Write as _;
        use std::process::{Command, Stdio};
        let mut child = Command::new("sh")
            .arg("-c").arg(self.write_cmd)
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .spawn()
            .map_err(|e| e.to_string())?;
        child.stdin.as_mut().ok_or("no stdin")?.write_all(format!("{uw}").as_bytes())
            .map_err(|e| e.to_string())?;
        let status = child.wait().map_err(|e| e.to_string())?;
        if status.success() { Ok(()) } else { Err(format!("write command exited {}", status.code().unwrap_or(-1))) }
    }
}

#[derive(Debug, PartialEq)]
pub enum TxError {
    OutOfRange { want: u64, min: u64, max: u64 },
    NoSnapshot,
    Write(String),
    ReadBack { expected: u64, got: u64 },
    RestoreFailed(String),
}

impl std::fmt::Display for TxError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::OutOfRange { want, min, max } => write!(f, "{want}W outside allowed range {min}-{max}W"),
            Self::NoSnapshot => write!(f, "cannot read current power cap"),
            Self::Write(e) => write!(f, "write failed: {e}"),
            Self::ReadBack { expected, got } => write!(f, "read-back mismatch: wrote {expected}W, hw shows {got}W"),
            Self::RestoreFailed(e) => write!(f, "ROLLBACK FAILED: {e}"),
        }
    }
}

/// Allowed ceiling = hw min/max intersected with InferTune hard limit.
/// (Safety invariant 2: driver ranges are never permission to exceed hard limits.)
pub fn allowed_range(min: u64, max: u64, hard_max: u64) -> (u64, u64) {
    (min, max.min(hard_max))
}

/// One power-cap transaction. Returns Ok(committed watts), or rolls back to
/// the snapshot and returns Err.
pub fn power_cap_tx(hw: &dyn HwCap, desired_w: u64, hard_max_w: u64) -> Result<u64, TxError> {
    let (cap_uw, min_uw, max_uw) = hw.read().ok_or(TxError::NoSnapshot)?;
    let (lo, hi) = allowed_range(min_uw / 1_000_000, max_uw / 1_000_000, hard_max_w);
    if desired_w < lo || desired_w > hi {
        return Err(TxError::OutOfRange { want: desired_w, min: lo, max: hi });
    }

    let target_uw = desired_w * 1_000_000;
    hw.write_cap(target_uw).map_err(TxError::Write)?;

    // Success = hardware confirms, not that write() returned 0.
    let got_uw = hw.read().map(|c| c.0);
    if got_uw != Some(target_uw) {
        let got = got_uw.unwrap_or(0) / 1_000_000;
        hw.write_cap(cap_uw).map_err(|e| TxError::RestoreFailed(format!("got {got}W, restore failed: {e}")))?;
        return Err(TxError::ReadBack { expected: desired_w, got });
    }
    Ok(desired_w)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;

    /// Fake hardware: writable; `stubborn` ignores writes (simulates flaky hw).
    struct Fake {
        cap: RefCell<u64>,
        min: u64,
        max: u64,
        stubborn: bool,
        write_fails: bool,
    }
    impl HwCap for Fake {
        fn read(&self) -> Option<(u64, u64, u64)> { Some((*self.cap.borrow(), self.min, self.max)) }
        fn write_cap(&self, uw: u64) -> Result<(), String> {
            if self.write_fails { return Err("EIO".into()); }
            if !self.stubborn { *self.cap.borrow_mut() = uw; }
            Ok(())
        }
    }
    fn fake(cap: u64, stubborn: bool, write_fails: bool) -> Fake {
        Fake { cap: RefCell::new(cap), min: 210_000_000, max: 330_000_000, stubborn, write_fails }
    }

    #[test]
    fn happy_path_commits() {
        let hw = fake(280_000_000, false, false);
        assert_eq!(power_cap_tx(&hw, 250, 330), Ok(250));
        assert_eq!(*hw.cap.borrow(), 250_000_000);
    }

    #[test]
    fn rejects_below_min_and_above_hw_max() {
        let hw = fake(280_000_000, false, false);
        assert!(matches!(power_cap_tx(&hw, 100, 330), Err(TxError::OutOfRange { .. })));
        assert!(matches!(power_cap_tx(&hw, 340, 330), Err(TxError::OutOfRange { .. })));
        assert_eq!(*hw.cap.borrow(), 280_000_000, "rejected request must not write");
    }

    #[test]
    fn hard_max_narrows_hw_range() {
        let hw = fake(280_000_000, false, false);
        // hw allows 330, hard policy 300 -> 320 must be rejected
        assert!(matches!(power_cap_tx(&hw, 320, 300), Err(TxError::OutOfRange { max: 300, .. })));
        assert_eq!(power_cap_tx(&hw, 300, 300), Ok(300));
    }

    #[test]
    fn readback_mismatch_rolls_back_to_snapshot() {
        let hw = fake(280_000_000, true, false); // writes accepted but never land
        let r = power_cap_tx(&hw, 250, 330);
        assert!(matches!(r, Err(TxError::ReadBack { expected: 250, .. })));
        // stubborn hw never changed, snapshot intact; rollback wrote snapshot again — still 280M
        assert_eq!(*hw.cap.borrow(), 280_000_000);
    }

    #[test]
    fn write_error_propagates_without_rollback() {
        let hw = fake(280_000_000, false, true);
        assert!(matches!(power_cap_tx(&hw, 250, 330), Err(TxError::Write(_))));
    }
}

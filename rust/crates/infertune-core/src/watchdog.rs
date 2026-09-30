//! Thermal watchdog (safety invariants 4 & 10): an independent guard that
//! lowers the power cap when the GPU runs hot, regardless of what the
//! optimizer or a client asked for. Injected sensor/writer so tests need no hw.
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

pub trait ThermalSensor: Send + Sync {
    /// Hottest reported temperature in °C, or None if unreadable.
    fn junction_c(&self) -> Option<f64>;
}

pub trait CapWriter: Send + Sync {
    /// Set cap to whole watts (bypasses the normal path: this is the guard).
    fn set_watts(&self, watts: u64);
}

#[derive(Clone, Debug, PartialEq)]
pub struct GuardConfig {
    /// Junction temp at/above which we step the cap down.
    pub hot_c: f64,
    /// Only step down when the cap is above this floor.
    pub floor_w: u64,
    /// Step size per trigger.
    pub step_w: u64,
}

/// One watchdog tick: returns Some(new_watts) if it acted. Pure + testable.
pub fn tick(cfg: &GuardConfig, current_cap_w: u64, temp_c: Option<f64>) -> Option<u64> {
    match temp_c {
        Some(t) if t >= cfg.hot_c && current_cap_w > cfg.floor_w => {
            Some(current_cap_w.saturating_sub(cfg.step_w).max(cfg.floor_w))
        }
        _ => None,
    }
}

/// Spawn the guard loop; returns (stop flag). Every `interval_ms`, if hot,
/// steps the cap down via `writer`. The current cap is re-read from `cap_now`.
pub fn spawn(
    cfg: GuardConfig,
    sensor: Arc<dyn ThermalSensor>,
    cap_now: Arc<dyn Fn() -> Option<u64> + Send + Sync>,
    writer: Arc<dyn CapWriter>,
    interval_ms: u64,
) -> Arc<AtomicBool> {
    let stop = Arc::new(AtomicBool::new(false));
    let stop2 = stop.clone();
    std::thread::spawn(move || {
        while !stop2.load(Ordering::Relaxed) {
            std::thread::sleep(std::time::Duration::from_millis(interval_ms));
            if let Some(new_w) = tick(&cfg, cap_now().unwrap_or(0), sensor.junction_c()) {
                eprintln!("watchdog: hot — lowering cap to {new_w}W");
                writer.set_watts(new_w);
            }
        }
    });
    stop
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex as StdMutex;

    use std::sync::Mutex;
    struct FakeSensor(Mutex<Option<f64>>);
    impl ThermalSensor for FakeSensor {
        fn junction_c(&self) -> Option<f64> { *self.0.lock().unwrap() }
    }
    #[derive(Default)]
    struct FakeWriter(StdMutex<Vec<u64>>);
    impl CapWriter for FakeWriter {
        fn set_watts(&self, w: u64) { self.0.lock().unwrap().push(w); }
    }

    fn cfg() -> GuardConfig { GuardConfig { hot_c: 85.0, floor_w: 220, step_w: 25 } }

    #[test]
    fn no_action_when_cool_or_unknown() {
        assert_eq!(tick(&cfg(), 300, Some(60.0)), None);
        assert_eq!(tick(&cfg(), 300, None), None);
    }

    #[test]
    fn steps_down_when_hot() {
        assert_eq!(tick(&cfg(), 300, Some(86.0)), Some(275));
        assert_eq!(tick(&cfg(), 300, Some(99.0)), Some(275));
    }

    #[test]
    fn never_below_floor() {
        assert_eq!(tick(&cfg(), 230, Some(90.0)), Some(220));
        assert_eq!(tick(&cfg(), 220, Some(90.0)), None); // at floor: no-op
    }

    #[test]
    fn loop_acts_and_stops() {
        struct W(StdMutex<Vec<u64>>, Arc<StdMutex<u64>>);
        // writer updates the shared cap so successive ticks step down
        impl CapWriter for W {
            fn set_watts(&self, w: u64) { *self.1.lock().unwrap() = w; self.0.lock().unwrap().push(w); }
        }
        let sensor = Arc::new(FakeSensor(Mutex::new(Some(95.0))));
        let cap2 = Arc::new(StdMutex::new(300u64));
        let wcombo = Arc::new(W(StdMutex::new(Vec::new()), cap2.clone()));
        let writer_dyn: Arc<dyn CapWriter> = wcombo.clone();
        let stop = spawn(cfg(), sensor, Arc::new(move || Some(*cap2.lock().unwrap())), writer_dyn, 10);
        std::thread::sleep(std::time::Duration::from_millis(55));
        stop.store(true, Ordering::Relaxed);
        std::thread::sleep(std::time::Duration::from_millis(30));
        let acted = wcombo.0.lock().unwrap().clone();
        assert!(acted.len() >= 2, "expected multiple steps, got {acted:?}");
        assert!(acted.windows(2).all(|w| w[1] <= w[0]), "monotone decrease");
        assert!(*acted.last().unwrap() >= 220, "respects floor");
    }
}

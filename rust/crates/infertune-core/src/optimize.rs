//! Power-cap optimizer: sweep caps, measure a workload metric, pick the best
//! value per the energy-efficiency objective (score/watt) with a perf floor.
//! All hardware interaction goes through injected traits so the search logic
//! is testable and the daemon stays the single writer.
use crate::tx::HwCap;

/// Runs a representative workload at the settled cap and returns a
/// performance score (higher = better; e.g. tokens/s, fps, iterations/s).
pub trait Bench {
    /// May block for the duration of the measurement window.
    fn measure(&mut self) -> Result<f64, String>;
    /// Let clocks/power settle after a cap change before measuring.
    fn settle_secs(&self) -> u64 { 5 }
}

#[derive(Debug, Clone, PartialEq)]
pub struct SweepPoint {
    pub watts: u64,
    pub score: f64,
    pub err: Option<String>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct SweepPlan {
    pub points: Vec<SweepPoint>,
    /// Recommended cap: best score-per-watt among points meeting the floor.
    pub best_watts: Option<u64>,
}

/// Monotone-decreasing candidate caps from `max_w` down to `min_w` in `step_w`.
pub fn sweep_schedule(max_w: u64, min_w: u64, step_w: u64) -> Vec<u64> {
    let mut v = Vec::new();
    let mut w = max_w;
    while w >= min_w {
        v.push(w);
        if w - min_w < step_w { break; }
        w -= step_w;
    }
    if v.last() != Some(&min_w) && min_w < max_w { v.push(min_w); }
    v
}

/// Run the sweep: for each candidate, commit the cap transactionally, settle,
/// measure. Failed commits/measures are recorded and skipped, never fatal.
/// `floor_ratio` drops candidates scoring below floor_ratio * best_score.
pub fn run_sweep(cap: &dyn HwCap, bench: &mut dyn Bench, max_w: u64, min_w: u64,
                 step_w: u64, max_safe_w: u64, floor_ratio: f64) -> SweepPlan {
    let mut points = Vec::new();
    for w in sweep_schedule(max_w, min_w, step_w) {
        match crate::tx::power_cap_tx(cap, w, max_safe_w) {
            Ok(_) => {}
            Err(e) => { points.push(SweepPoint { watts: w, score: 0.0, err: Some(e.to_string()) }); continue; }
        }
        std::thread::sleep(std::time::Duration::from_secs(bench.settle_secs()));
        match bench.measure() {
            Ok(s) => points.push(SweepPoint { watts: w, score: s, err: None }),
            Err(e) => points.push(SweepPoint { watts: w, score: 0.0, err: Some(e) }),
        }
    }
    // restore the highest candidate (safest default end state = max tested)
    let _ = crate::tx::power_cap_tx(cap, max_w, max_safe_w);

    let best_score = points.iter().filter(|p| p.err.is_none()).map(|p| p.score).fold(0.0f64, f64::max);
    let floor = best_score * floor_ratio;
    let mut best: Option<(f64, u64)> = None; // (efficiency, watts)
    for p in points.iter().filter(|p| p.err.is_none() && p.score >= floor && p.score > 0.0) {
        let eff = p.score / p.watts as f64;
        if best.map(|(e, _)| eff > e).unwrap_or(true) {
            best = Some((eff, p.watts));
        }
    }
    SweepPlan { points, best_watts: best.map(|(_, w)| w) }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;
    use std::rc::Rc;

    struct FakeCap { cap: RefCell<u64> }
    impl HwCap for FakeCap {
        fn read(&self) -> Option<(u64, u64, u64)> { Some((*self.cap.borrow(), 210_000_000, 330_000_000)) }
        fn write_cap(&self, uw: u64) -> Result<(), String> { *self.cap.borrow_mut() = uw; Ok(()) }
    }

    /// Score lookup keyed off the cap FakeCap currently holds.
    struct Table { scores: Vec<(u64, f64)>, cap: Rc<FakeCap> }
    impl Bench for Table {
        fn measure(&mut self) -> Result<f64, String> {
            let w = *self.cap.cap.borrow() / 1_000_000;
            self.scores.iter().find(|(cw, _)| *cw == w).map(|(_, s)| *s)
                .ok_or(format!("no score for {w}W"))
        }
        fn settle_secs(&self) -> u64 { 0 }
    }

    #[test]
    fn schedule_covers_endpoints() {
        assert_eq!(sweep_schedule(330, 210, 40), vec![330, 290, 250, 210]);
        assert_eq!(sweep_schedule(300, 300, 10), vec![300]);
        assert_eq!(sweep_schedule(310, 210, 60), vec![310, 250, 210]); // 210 reached exactly
    }

    #[test]
    fn picks_best_efficiency_above_floor() {
        let shared = Rc::new(FakeCap { cap: RefCell::new(300_000_000) });
        let mut bench = Table {
            // 330W fastest but power-hungry; 250W nearly as fast = best score/W
            scores: vec![(330, 100.0), (290, 97.0), (250, 92.0), (210, 60.0)],
            cap: shared.clone(),
        };
        let plan = run_sweep(&*shared, &mut bench, 330, 210, 40, 400, 0.9);
        // floor = 0.9*100 = 90 -> candidates 330(100),290(97),250(92); eff: .303,.334,.368 -> 250
        assert_eq!(plan.best_watts, Some(250));
        // cap restored to max tested at end
        assert_eq!(*shared.cap.borrow(), 330_000_000);
    }

    #[test]
    fn bench_errors_do_not_abort_sweep() {
        let shared = Rc::new(FakeCap { cap: RefCell::new(300_000_000) });
        let mut bench = Table { scores: vec![(330, 50.0), (290, 55.0)], cap: shared.clone() };
        let plan = run_sweep(&*shared, &mut bench, 330, 210, 40, 400, 0.9);
        assert_eq!(plan.points.len(), 4);
        assert_eq!(plan.points[2].err.as_deref(), Some("no score for 250W"));
        assert_eq!(plan.points[3].err.as_deref(), Some("no score for 210W"));
        assert_eq!(plan.best_watts, Some(290)); // 55/290 > 50/330, floor 0.9*55
    }
}

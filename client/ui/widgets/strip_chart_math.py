"""Pure-math helpers for TelemetryHud's smooth strip charts (W6b): monotone
cubic (Fritsch-Carlson) resampling onto a dense time grid, gap detection for
awake/asleep boundaries, and light exponential smoothing for gauge numbers.

Kept free of Qt/pyqtgraph imports so it is unit-testable in isolation and
reusable if other widgets need the same interpolation behaviour.
"""

from __future__ import annotations

import numpy as np


def monotone_cubic_interp(x: np.ndarray, y: np.ndarray, xs: np.ndarray) -> np.ndarray:
    """Evaluate a monotone cubic Hermite spline (Fritsch-Carlson tangents)
    through (x, y) at query points `xs`. Never extrapolates: any `xs` value
    outside [x[0], x[-1]] maps to NaN. Requires len(x) == len(y) >= 2 and
    `x` strictly increasing.
    """
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    xs = np.asarray(xs, dtype=float)
    n = x.size
    if n < 2:
        raise ValueError("monotone_cubic_interp requires at least 2 points")

    h = np.diff(x)
    delta = np.diff(y) / h

    m = np.zeros(n, dtype=float)
    m[0] = delta[0]
    m[-1] = delta[-1]
    if n > 2:
        # Weighted harmonic mean of adjacent secant slopes (Fritsch-Carlson);
        # zero tangent wherever the data isn't locally monotone, so the
        # spline never overshoots between samples.
        same_sign = (delta[:-1] * delta[1:]) > 0
        w1 = 2.0 * h[1:] + h[:-1]
        w2 = h[1:] + 2.0 * h[:-1]
        with np.errstate(divide="ignore", invalid="ignore"):
            harmonic = (w1 + w2) / (w1 / delta[:-1] + w2 / delta[1:])
        m[1:-1] = np.where(same_sign, harmonic, 0.0)

    idx = np.clip(np.searchsorted(x, xs, side="right") - 1, 0, n - 2)
    valid = (xs >= x[0]) & (xs <= x[-1])

    x0 = x[idx]
    x1 = x[idx + 1]
    y0 = y[idx]
    y1 = y[idx + 1]
    hh = x1 - x0
    m0 = m[idx]
    m1 = m[idx + 1]

    with np.errstate(divide="ignore", invalid="ignore"):
        t = np.where(hh > 0, (xs - x0) / hh, 0.0)
    t2 = t * t
    t3 = t2 * t
    h00 = 2 * t3 - 3 * t2 + 1
    h10 = t3 - 2 * t2 + t
    h01 = -2 * t3 + 3 * t2
    h11 = t3 - t2

    out = h00 * y0 + h10 * hh * m0 + h01 * y1 + h11 * hh * m1
    out = np.where(valid, out, np.nan)
    return out


def find_runs(times: list[float], gap_threshold_s: float) -> list[tuple[int, int]]:
    """Split `times` (strictly increasing) into contiguous runs, breaking
    wherever a consecutive gap exceeds `gap_threshold_s`. Returns a list of
    (start_idx, end_idx) half-open index ranges covering every element."""
    n = len(times)
    if n == 0:
        return []
    runs: list[tuple[int, int]] = []
    start = 0
    for i in range(1, n):
        if times[i] - times[i - 1] > gap_threshold_s:
            runs.append((start, i))
            start = i
    runs.append((start, n))
    return runs


def build_raw_gapped(
    times: list[float], values: list[float], gap_threshold_s: float
) -> tuple[list[float], list[float]]:
    """Raw-sample polyline data with a NaN separator spliced in at each
    awake/asleep gap, so pyqtgraph's connect='finite' breaks the line there
    instead of bridging straight across the sleep period."""
    if not times:
        return [], []
    runs = find_runs(times, gap_threshold_s)
    xs: list[float] = []
    ys: list[float] = []
    for run_idx, (s, e) in enumerate(runs):
        if run_idx > 0:
            prev_end = runs[run_idx - 1][1]
            xs.append((times[prev_end - 1] + times[s]) / 2.0)
            ys.append(float("nan"))
        xs.extend(times[s:e])
        ys.extend(values[s:e])
    return xs, ys


def build_interp_grid(
    times: list[float],
    values: list[float],
    gap_threshold_s: float,
    view_start: float,
    view_end: float,
    num_points: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Dense evaluation grid over [view_start, view_end] for the display
    curve: monotone cubic interpolation within each contiguous (gap-free)
    run of raw samples, NaN everywhere else (before the first sample, in an
    asleep gap, past the last sample, or before any data at all)."""
    grid_x = np.linspace(view_start, view_end, num_points)
    grid_y = np.full(num_points, np.nan)
    if not times:
        return grid_x, grid_y

    times_arr = np.asarray(times, dtype=float)
    values_arr = np.asarray(values, dtype=float)
    step = (view_end - view_start) / max(num_points - 1, 1)

    for s, e in find_runs(times, gap_threshold_s):
        run_x = times_arr[s:e]
        run_y = values_arr[s:e]
        if run_x.size >= 2:
            mask = (grid_x >= run_x[0]) & (grid_x <= run_x[-1])
            if mask.any():
                grid_y[mask] = monotone_cubic_interp(run_x, run_y, grid_x[mask])
        elif run_x.size == 1:
            # A single isolated sample can't be splined; if it falls in the
            # visible window, show it as a lone point (neighbours stay NaN
            # so no line is drawn to/from it).
            idx = int(np.argmin(np.abs(grid_x - run_x[0])))
            if abs(grid_x[idx] - run_x[0]) <= max(step * 2, 1e-9):
                grid_y[idx] = run_y[0]

    return grid_x, grid_y


def ema_update(prev: float | None, value: float | None, alpha: float) -> float | None:
    """One step of exponential smoothing. A None reading (asleep GPU) resets
    the smoother so the gauge snaps back to "--" instead of decaying."""
    if value is None:
        return None
    if prev is None:
        return value
    return alpha * value + (1.0 - alpha) * prev

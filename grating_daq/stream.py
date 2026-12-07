"""Headless streaming & lag-corrected binning core for the Grating Ti:sa DAQ.

Zero PyQt5 or hardware dependencies. Used by both the real EMALAB_01 GUI/engine
and the headless simulated DAQ (grating_daq/sim_daq.py), as well as offline
replay verification via replay_events_csv().

Outputs:
  - Per-second stream records (GRATING:sec, 9 floats) emitted ~2 s after each
    integer second completes, with an app-lifetime monotonic sec_seq, persisted
    row-by-row to <run_dir>/seconds.csv.
  - 10 s windowed ToF histogram (GRATING:tof_hist, 404 floats):
    [seq, start_unix_s, 50.0, 400 counts] over 0..20 us flight time AFTER
    subtracting the release-delay shift (D - 18.0102 ms).
  - Lag-corrected cumulative survey spectra (GRATING:spectrum_up and
    GRATING:spectrum_down, every 10 s during surveys):
    [seq, first_bin_cm-1, 0.01, n, dwell_s * n, gated_counts * n] (n <= 600,
    max 1204 floats), where first_bin_cm-1 is the center of bin 0 so bin i has
    center first_bin_cm-1 + i * bin_width.
"""

from __future__ import annotations

import csv
import json
import math
import os
import threading
import time
from collections import deque
from typing import Any, Callable, Optional

import numpy as np

DEFAULT_RELEASE_DELAY_MS = 18.0102
DEFAULT_LAG_S = 0.75
TOF_HIST_N_BINS = 400
TOF_HIST_BIN_NS = 50.0
TOF_HIST_RANGE_S = TOF_HIST_N_BINS * TOF_HIST_BIN_NS * 1e-9  # 20.0 us
SPECTRUM_BIN_WIDTH = 0.01
SPECTRUM_MAX_BINS = 600  # 6.0 cm^-1 / 0.01 -> max 4 + 2*600 = 1204 floats
SEC_EMIT_LAG_S = 2.0
HIST_PERIOD_S = 10.0
SPEC_PERIOD_S = 10.0

SECONDS_CSV_HEADER = [
    "seq",
    "start_unix_s",
    "gated_counts",
    "bg_counts",
    "all_counts",
    "mean_wn",
    "in_band_frac",
    "sweep_dir",
    "markers_count",
]


def tof_shift_s(release_delay_ms: float) -> float:
    """Release-delay ToF shift in seconds: (D - 18.0102 ms) * 1e-3."""
    return (float(release_delay_ms) - DEFAULT_RELEASE_DELAY_MS) * 1e-3


class AppSequenceCounters:
    """Thread-safe app-lifetime monotonic sequence counters (never reset between runs)."""

    def __init__(self, sec_seq: int = 0, tof_seq: int = 0, spec_seq: int = 0):
        self._lock = threading.Lock()
        self._sec_seq = int(sec_seq)
        self._tof_seq = int(tof_seq)
        self._spec_seq = int(spec_seq)

    @property
    def sec_seq(self) -> int:
        with self._lock:
            return self._sec_seq

    @property
    def tof_seq(self) -> int:
        with self._lock:
            return self._tof_seq

    @property
    def spec_seq(self) -> int:
        with self._lock:
            return self._spec_seq

    def next_sec_seq(self) -> int:
        with self._lock:
            self._sec_seq += 1
            return self._sec_seq

    def next_tof_seq(self) -> int:
        with self._lock:
            self._tof_seq += 1
            return self._tof_seq

    def next_spec_seq(self) -> int:
        with self._lock:
            self._spec_seq += 1
            return self._spec_seq


class _SecondBucket:
    __slots__ = (
        "sec_id",
        "gated",
        "bg",
        "all_c",
        "wn_sum",
        "wn_n",
        "in_band_dt",
        "total_dt",
        "dir_up_dt",
        "dir_down_dt",
        "last_dir",
        "markers",
    )

    def __init__(self, sec_id: int):
        self.sec_id = sec_id
        self.gated = 0
        self.bg = 0
        self.all_c = 0
        self.wn_sum = 0.0
        self.wn_n = 0
        self.in_band_dt = 0.0
        self.total_dt = 0.0
        self.dir_up_dt = 0.0
        self.dir_down_dt = 0.0
        self.last_dir = 0
        self.markers = 0


class LagCorrectedSpectrum:
    """Online lag-corrected cumulative survey spectrum binner (up/down separate).

    Each fresh wavemeter reading (t_meas, wn) creates a knot at
    t_knot = t_meas - lag_s. Pending 0.1 s dwell slices and gated events at
    true time t are finalized as soon as a knot with t_knot >= t arrives,
    linearly interpolating wn(t) along the knot path so dwell and counts always
    share the exact same wavenumber trajectory.
    """

    def __init__(
        self,
        wn_lo: float,
        wn_hi: float,
        bin_width: float = SPECTRUM_BIN_WIDTH,
        lag_s: float = DEFAULT_LAG_S,
        max_bins: int = SPECTRUM_MAX_BINS,
        stale_gap_s: float = 15.0,
    ):
        self.bin_width = float(bin_width)
        self.lag_s = float(lag_s)
        self.stale_gap_s = float(stale_gap_s)

        # Align bin edges cleanly to bin_width, capped at max_bins (<= 600 -> 1204 floats)
        lo_aligned = round(math.floor(float(wn_lo) / self.bin_width + 1e-9) * self.bin_width, 6)
        raw_n = int(math.ceil((float(wn_hi) - lo_aligned - 1e-9) / self.bin_width))
        n = max(1, min(int(max_bins), raw_n))
        self.n_bins = n
        self.edge0 = lo_aligned
        self.edges = lo_aligned + np.arange(n + 1, dtype=np.float64) * self.bin_width
        self.centers = lo_aligned + (np.arange(n, dtype=np.float64) + 0.5) * self.bin_width
        self.first_bin = float(self.centers[0])

        self.dwell_up = np.zeros(n, dtype=np.float64)
        self.counts_up = np.zeros(n, dtype=np.float64)
        self.dwell_down = np.zeros(n, dtype=np.float64)
        self.counts_down = np.zeros(n, dtype=np.float64)

        # Wavemeter change knots: (t_knot = t_meas - lag_s, wn_val)
        self._knots: deque[tuple[float, float]] = deque()
        self._last_raw_wn: float = float("nan")
        self._last_meas_t: float = float("-inf")
        # Pending dwell slices: (t_slice, dt, sweep_dir)
        self._pending_dwell: deque[tuple[float, float, int]] = deque()
        # Pending gated events: (t_event, sweep_dir)
        self._pending_events: deque[tuple[float, int]] = deque()
        # Cap pending queues against unbounded memory if wavemeter dies permanently
        self._max_pending_dwell = 20000
        self._max_pending_events = 200000

    def _bin_of(self, wn: float) -> Optional[int]:
        if not np.isfinite(wn):
            return None
        idx = int(math.floor((wn - self.edge0) / self.bin_width))
        if 0 <= idx < self.n_bins:
            return idx
        return None

    def add_wn_reading(self, t_meas: float, wn: float) -> None:
        """Record a wavemeter reading; creates a new knot whenever wn changes."""
        if not np.isfinite(wn):
            return
        changed = (not np.isfinite(self._last_raw_wn)) or (wn != self._last_raw_wn)
        if not changed:
            return
        t_knot = float(t_meas) - self.lag_s
        if self._knots and t_knot <= self._knots[-1][0]:
            # Monotonicity guard for identical timestamps
            t_knot = self._knots[-1][0] + 1e-6
        self._knots.append((t_knot, float(wn)))
        self._last_raw_wn = float(wn)
        self._last_meas_t = float(t_meas)
        self._drain_ready()

    def add_dwell(self, t_slice: float, dt: float, sweep_dir: int) -> None:
        """Queue a 0.1 s dwell slice to be filed at wn(t_slice + lag_s)."""
        if dt <= 0.0:
            return
        if len(self._pending_dwell) >= self._max_pending_dwell:
            self._pending_dwell.popleft()
        self._pending_dwell.append((float(t_slice), float(dt), int(sweep_dir)))
        self._drain_ready()

    def add_gated_event(self, t_event: float, sweep_dir: int) -> None:
        """Queue a gated event to be filed at wn(t_event + lag_s)."""
        if len(self._pending_events) >= self._max_pending_events:
            self._pending_events.popleft()
        self._pending_events.append((float(t_event), int(sweep_dir)))
        self._drain_ready()

    def _interp_at(self, t_val: float, fallback_dir: int) -> Optional[tuple[float, int]]:
        """Interpolate (wn, direction) at t_val using current knots.

        Returns None if t_val falls in a stale gap (> stale_gap_s between knots)
        or before the first knot.
        """
        if len(self._knots) < 2:
            return None
        if t_val < self._knots[0][0]:
            return None
        # Find bracketing segment [k0, k1] with k0[0] <= t_val <= k1[0]
        # Because queues are chronological and old knots are pruned, linear scan
        # from the front is O(1) amortized.
        k_prev = self._knots[0]
        for idx in range(1, len(self._knots)):
            k_cur = self._knots[idx]
            if t_val <= k_cur[0]:
                dt_k = k_cur[0] - k_prev[0]
                if dt_k <= 0.0 or dt_k > self.stale_gap_s:
                    return None
                frac = (t_val - k_prev[0]) / dt_k
                wn = k_prev[1] + frac * (k_cur[1] - k_prev[1])
                if fallback_dir > 0:
                    d = 1
                elif fallback_dir < 0:
                    d = -1
                else:
                    dw = k_cur[1] - k_prev[1]
                    d = 1 if dw >= 0.0 else -1
                return wn, d
            k_prev = k_cur
        return None

    def _drain_ready(self) -> None:
        if len(self._knots) < 2:
            return
        latest_t = self._knots[-1][0]
        first_t = self._knots[0][0]

        while self._pending_dwell and self._pending_dwell[0][0] <= latest_t:
            t_s, dt, sdir = self._pending_dwell.popleft()
            if t_s < first_t:
                continue
            res = self._interp_at(t_s, sdir)
            if res is None:
                continue
            wn, d = res
            bi = self._bin_of(wn)
            if bi is None:
                continue
            if d > 0:
                self.dwell_up[bi] += dt
            elif d < 0:
                self.dwell_down[bi] += dt

        while self._pending_events and self._pending_events[0][0] <= latest_t:
            t_e, sdir = self._pending_events.popleft()
            if t_e < first_t:
                continue
            res = self._interp_at(t_e, sdir)
            if res is None:
                continue
            wn, d = res
            bi = self._bin_of(wn)
            if bi is None:
                continue
            if d > 0:
                self.counts_up[bi] += 1.0
            elif d < 0:
                self.counts_down[bi] += 1.0

        # Prune knots strictly older than the oldest remaining pending item
        # (keeping one knot before min_pending_t for bracketing).
        min_t = latest_t
        if self._pending_dwell:
            min_t = min(min_t, self._pending_dwell[0][0])
        if self._pending_events:
            min_t = min(min_t, self._pending_events[0][0])
        while len(self._knots) > 2 and self._knots[1][0] <= min_t:
            self._knots.popleft()

    def serialize(self, seq: int, direction: int) -> np.ndarray:
        """Serialize as [seq, first_bin_cm-1, bin_width, n, dwell_s*n, gated_counts*n]."""
        dwell = self.dwell_up if direction > 0 else self.dwell_down
        counts = self.counts_up if direction > 0 else self.counts_down
        out = np.empty(4 + 2 * self.n_bins, dtype=np.float64)
        out[0] = float(seq)
        out[1] = self.first_bin
        out[2] = self.bin_width
        out[3] = float(self.n_bins)
        out[4 : 4 + self.n_bins] = dwell
        out[4 + self.n_bins :] = counts
        return out

    def save_csvs(self, run_dir: str) -> tuple[str, str]:
        """Persist lag-corrected up and down spectra to run_dir."""
        up_path = os.path.join(run_dir, "spectrum_lag_up.csv")
        down_path = os.path.join(run_dir, "spectrum_lag_down.csv")
        for path, dwell, counts in (
            (up_path, self.dwell_up, self.counts_up),
            (down_path, self.dwell_down, self.counts_down),
        ):
            with open(path, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["wn_center", "dwell_s", "counts_gated", "rate_gated_hz"])
                for c, d, g in zip(self.centers, dwell, counts):
                    rate = (g / d) if d > 0 else 0.0
                    w.writerow([round(float(c), 6), round(float(d), 6), int(round(g)), round(float(rate), 6)])
        return up_path, down_path


class RunStreamAggregator:
    """Per-run streaming aggregator for seconds, 10 s ToF histogram, and lag spectra.

    Thread-safe: events, wavemeter samples, markers, gate updates, and periodic
    poll/flush calls can arrive from different threads.
    """

    def __init__(
        self,
        mode: str,
        run_dir: Optional[str],
        wn_lo: float,
        wn_hi: float,
        gate_s: tuple[float, float],
        bg_gate_s: Optional[tuple[float, float]] = None,
        release_delay_ms: float = DEFAULT_RELEASE_DELAY_MS,
        lag_s: float = DEFAULT_LAG_S,
        bin_width: float = SPECTRUM_BIN_WIDTH,
        counters: Optional[AppSequenceCounters] = None,
        start_time: Optional[float] = None,
        sec_emit_lag_s: float = SEC_EMIT_LAG_S,
        hist_period_s: float = HIST_PERIOD_S,
        spec_period_s: float = SPEC_PERIOD_S,
        on_sec: Optional[Callable[[np.ndarray, dict[str, Any]], None]] = None,
        on_tof_hist: Optional[Callable[[np.ndarray], None]] = None,
        on_spectrum: Optional[Callable[[np.ndarray, np.ndarray], None]] = None,
    ):
        self.mode = str(mode)
        self.run_dir = run_dir
        self.counters = counters if counters is not None else AppSequenceCounters()
        self.sec_emit_lag_s = float(sec_emit_lag_s)
        self.hist_period_s = float(hist_period_s)
        self.spec_period_s = float(spec_period_s)
        self.lag_s = float(lag_s)

        self._on_sec = on_sec
        self._on_tof_hist = on_tof_hist
        self._on_spectrum = on_spectrum

        self._lock = threading.Lock()
        self._gate_s = (float(gate_s[0]), float(gate_s[1]))
        self._bg_gate_s = (
            (float(bg_gate_s[0]), float(bg_gate_s[1])) if bg_gate_s is not None else None
        )
        self._release_delay_ms = float(release_delay_ms)

        t0 = float(start_time) if start_time is not None else time.time()
        self.start_time = t0
        self._next_sec_id = int(math.floor(t0))
        self._buckets: dict[int, _SecondBucket] = {}
        self._last_sec: Optional[dict[str, Any]] = None
        self.late_items = 0
        self._unwritten_rows: list[np.ndarray] = []   # seconds.csv rows a failed write still owes

        # 10 s ToF histogram window
        self._tof_window_start = t0
        self._tof_counts = np.zeros(TOF_HIST_N_BINS, dtype=np.int64)
        self._last_tof_hist: Optional[np.ndarray] = None

        # Lag-corrected survey spectra (surveys only)
        self.lag_spectrum: Optional[LagCorrectedSpectrum] = None
        if self.mode == "survey":
            self.lag_spectrum = LagCorrectedSpectrum(
                wn_lo=wn_lo,
                wn_hi=wn_hi,
                bin_width=bin_width,
                lag_s=self.lag_s,
            )
        self._last_spec_emit_t = t0
        self._last_spec_up: Optional[np.ndarray] = None
        self._last_spec_down: Optional[np.ndarray] = None

        # seconds.csv initialization
        self.seconds_path: Optional[str] = None
        if self.run_dir is not None:
            os.makedirs(self.run_dir, exist_ok=True)
            self.seconds_path = os.path.join(self.run_dir, "seconds.csv")
            with open(self.seconds_path, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(SECONDS_CSV_HEADER)

    @property
    def last_sec(self) -> Optional[dict[str, Any]]:
        with self._lock:
            return dict(self._last_sec) if self._last_sec is not None else None

    @property
    def last_tof_hist(self) -> Optional[np.ndarray]:
        with self._lock:
            return self._last_tof_hist.copy() if self._last_tof_hist is not None else None

    @property
    def last_spectrum_up(self) -> Optional[np.ndarray]:
        with self._lock:
            return self._last_spec_up.copy() if self._last_spec_up is not None else None

    @property
    def last_spectrum_down(self) -> Optional[np.ndarray]:
        with self._lock:
            return self._last_spec_down.copy() if self._last_spec_down is not None else None

    def set_gates(
        self,
        gate_s: Optional[tuple[float, float]] = None,
        bg_gate_s: Optional[tuple[float, float]] = None,
        clear_bg: bool = False,
        release_delay_ms: Optional[float] = None,
    ) -> None:
        with self._lock:
            if gate_s is not None:
                self._gate_s = (float(gate_s[0]), float(gate_s[1]))
            if clear_bg:
                self._bg_gate_s = None
            elif bg_gate_s is not None:
                self._bg_gate_s = (float(bg_gate_s[0]), float(bg_gate_s[1]))
            if release_delay_ms is not None:
                self._release_delay_ms = float(release_delay_ms)

    def _get_bucket(self, sec_id: int) -> _SecondBucket:
        b = self._buckets.get(sec_id)
        if b is None:
            b = _SecondBucket(sec_id)
            if sec_id < self._next_sec_id:
                # that second was already emitted: count the late data, but never keep the bucket
                # (it would never be finalized and would leak)
                self.late_items += 1
                return b
            self._buckets[sec_id] = b
        return b

    def add_event(
        self,
        wall_time: float,
        tof_s: float,
        wn: float = float("nan"),
        sweep_dir: int = 0,
        park_in_band: Optional[bool] = None,
    ) -> None:
        t = float(wall_time)
        tof = float(tof_s)
        sec_id = int(math.floor(t))
        with self._lock:
            b = self._get_bucket(sec_id)
            b.all_c += 1
            g_lo, g_hi = self._gate_s
            in_species = g_lo <= tof <= g_hi
            if in_species:
                b.gated += 1
            if self._bg_gate_s is not None:
                bg_lo, bg_hi = self._bg_gate_s
                if bg_lo <= tof <= bg_hi:
                    b.bg += 1
            if sweep_dir != 0 and self.mode == "survey":
                b.last_dir = int(sweep_dir)

            # 10 s ToF histogram over 0..20 us flight time AFTER subtracting D shift
            flight_tof = tof - tof_shift_s(self._release_delay_ms)
            if 0.0 <= flight_tof < TOF_HIST_RANGE_S:
                ti = int(math.floor(flight_tof / (TOF_HIST_BIN_NS * 1e-9)))
                if 0 <= ti < TOF_HIST_N_BINS:
                    self._tof_counts[ti] += 1

            # Lag-corrected survey spectrum
            if in_species and self.lag_spectrum is not None:
                self.lag_spectrum.add_gated_event(t, int(sweep_dir))

    def add_sample(
        self,
        wall_time: float,
        wn: float,
        sweep_dir: int = 0,
        park_in_band: Optional[bool] = None,
        dt: float = 0.1,
        wm_stale: bool = False,
    ) -> None:
        t = float(wall_time)
        sec_id = int(math.floor(t))
        dt_f = max(0.0, float(dt))
        with self._lock:
            b = self._get_bucket(sec_id)
            if np.isfinite(wn):
                b.wn_sum += float(wn)
                b.wn_n += 1
            if self.mode == "park":
                b.total_dt += dt_f
                if park_in_band and not wm_stale:
                    b.in_band_dt += dt_f
            elif self.mode == "survey":
                if sweep_dir > 0:
                    b.dir_up_dt += dt_f
                    b.last_dir = 1
                elif sweep_dir < 0:
                    b.dir_down_dt += dt_f
                    b.last_dir = -1

            if self.lag_spectrum is not None and not wm_stale:
                self.lag_spectrum.add_wn_reading(t, wn)
                self.lag_spectrum.add_dwell(t, dt_f, int(sweep_dir))

    def add_marker(self, wall_time: Optional[float] = None) -> None:
        t = time.time() if wall_time is None else float(wall_time)
        sec_id = int(math.floor(t))
        with self._lock:
            b = self._get_bucket(sec_id)
            b.markers += 1

    def _finalize_second_locked(self, sec_id: int) -> tuple[np.ndarray, dict[str, Any]]:
        b = self._buckets.pop(sec_id, None)
        seq = self.counters.next_sec_seq()
        if b is None:
            gated = bg = all_c = markers = 0
            mean_wn = float("nan")
            in_band_frac = float("nan")
            sweep_dir = 0
        else:
            gated = b.gated
            bg = b.bg
            all_c = b.all_c
            markers = b.markers
            mean_wn = (b.wn_sum / b.wn_n) if b.wn_n > 0 else float("nan")
            if self.mode == "park":
                if b.total_dt > 0.0:
                    in_band_frac = float(min(max(b.in_band_dt / b.total_dt, 0.0), 1.0))
                else:
                    in_band_frac = float("nan")
                sweep_dir = 0
            else:
                in_band_frac = float("nan")
                if b.dir_up_dt > b.dir_down_dt:
                    sweep_dir = 1
                elif b.dir_down_dt > b.dir_up_dt:
                    sweep_dir = -1
                else:
                    sweep_dir = b.last_dir

        arr = np.array(
            [
                float(seq),
                float(sec_id),
                float(gated),
                float(bg),
                float(all_c),
                float(mean_wn),
                float(in_band_frac),
                float(sweep_dir),
                float(markers),
            ],
            dtype=np.float64,
        )
        rec = {
            "seq": int(seq),
            "t_start": float(sec_id),
            "gated": int(gated),
            "bg": int(bg),
            "all": int(all_c),
            "mean_wn": None if not np.isfinite(mean_wn) else float(mean_wn),
            "in_band_frac": None if not np.isfinite(in_band_frac) else float(in_band_frac),
            "sweep_dir": int(sweep_dir),
            "markers": int(markers),
        }
        self._last_sec = rec
        return arr, rec

    def _append_seconds_csv(self, rows: list[np.ndarray]) -> None:
        if not rows or self.seconds_path is None:
            return
        with open(self.seconds_path, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            for arr in rows:
                mean_wn_str = "" if not np.isfinite(arr[5]) else f"{arr[5]:.6f}"
                in_band_str = "" if not np.isfinite(arr[6]) else f"{arr[6]:.6f}"
                w.writerow(
                    [
                        int(arr[0]),
                        f"{arr[1]:.3f}",
                        int(arr[2]),
                        int(arr[3]),
                        int(arr[4]),
                        mean_wn_str,
                        in_band_str,
                        int(arr[7]),
                        int(arr[8]),
                    ]
                )

    def poll(self, now: Optional[float] = None, force: bool = False) -> dict[str, Any]:
        """Emit any completed seconds, 10 s ToF histogram, and 10 s survey spectra.

        Returns a dict with keys:
          - 'secs': list of (np.ndarray(9), dict)
          - 'tof_hist': np.ndarray(404) or None
          - 'spectrum_up': np.ndarray or None
          - 'spectrum_down': np.ndarray or None
        """
        t_now = time.time() if now is None else float(now)
        emitted_secs: list[tuple[np.ndarray, dict[str, Any]]] = []
        emitted_tof: Optional[np.ndarray] = None
        emitted_up: Optional[np.ndarray] = None
        emitted_down: Optional[np.ndarray] = None

        with self._lock:
            # 1. Per-second records: emit every integer second whose end + lag <= t_now
            if force:
                max_bucket = max(self._buckets.keys()) if self._buckets else int(math.floor(t_now))
                ready_end = max(int(math.floor(t_now)), max_bucket)
            else:
                ready_end = int(math.floor(t_now - self.sec_emit_lag_s)) - 1

            while self._next_sec_id <= ready_end:
                arr, rec = self._finalize_second_locked(self._next_sec_id)
                emitted_secs.append((arr, rec))
                self._next_sec_id += 1

            # 2. 10 s ToF histogram
            if force or (t_now - self._tof_window_start >= self.hist_period_s):
                if (not force) or (t_now > self._tof_window_start) or (self._tof_counts.sum() > 0):
                    tof_seq = self.counters.next_tof_seq()
                    out_tof = np.empty(3 + TOF_HIST_N_BINS, dtype=np.float64)
                    out_tof[0] = float(tof_seq)
                    out_tof[1] = float(self._tof_window_start)
                    out_tof[2] = float(TOF_HIST_BIN_NS)
                    out_tof[3:] = self._tof_counts.astype(np.float64)
                    emitted_tof = out_tof
                    self._last_tof_hist = out_tof.copy()
                    self._tof_counts.fill(0)
                    self._tof_window_start = t_now

            # 3. 10 s cumulative lag-corrected survey spectra
            if self.lag_spectrum is not None and (
                force or (t_now - self._last_spec_emit_t >= self.spec_period_s)
            ):
                spec_seq = self.counters.next_spec_seq()
                emitted_up = self.lag_spectrum.serialize(spec_seq, +1)
                emitted_down = self.lag_spectrum.serialize(spec_seq, -1)
                self._last_spec_up = emitted_up.copy()
                self._last_spec_down = emitted_down.copy()
                self._last_spec_emit_t = t_now

        # Perform file I/O and callbacks outside lock. A failed seconds.csv write (file open in
        # Excel...) keeps the rows for the next try and never skips the callbacks.
        if emitted_secs or self._unwritten_rows:
            rows = self._unwritten_rows + [a for a, _ in emitted_secs]
            try:
                self._append_seconds_csv(rows)
                self._unwritten_rows = []
            except Exception as e:
                self._unwritten_rows = rows[-3600:]
                print(f"[Stream] seconds.csv write failed ({e}); {len(self._unwritten_rows)} rows kept for retry")
        if emitted_secs:
            if self._on_sec is not None:
                for arr, rec in emitted_secs:
                    self._on_sec(arr, rec)

        if emitted_tof is not None and self._on_tof_hist is not None:
            self._on_tof_hist(emitted_tof)

        if emitted_up is not None and emitted_down is not None and self._on_spectrum is not None:
            self._on_spectrum(emitted_up, emitted_down)

        return {
            "secs": emitted_secs,
            "tof_hist": emitted_tof,
            "spectrum_up": emitted_up,
            "spectrum_down": emitted_down,
        }

    def close(self, now: Optional[float] = None) -> dict[str, Any]:
        """Flush remaining seconds/histograms and save lag-corrected spectrum CSVs."""
        try:
            res = self.poll(now=now, force=True)
        finally:
            if self.lag_spectrum is not None and self.run_dir is not None:
                self.lag_spectrum.save_csvs(self.run_dir)
        return res


def _parse_opt_float(val: str) -> Optional[float]:
    s = (val or "").strip()
    if not s or s.lower() == "nan":
        return None
    v = float(s)
    return None if not np.isfinite(v) else v


def read_seconds(
    run_dir: str,
    from_seq: Optional[int] = None,
    to_seq: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Read per-second rows from <run_dir>/seconds.csv filtered by [from_seq, to_seq]."""
    path = os.path.join(run_dir, "seconds.csv")
    if not os.path.isfile(path):
        return []
    rows: list[dict[str, Any]] = []
    with open(path, "r", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            try:
                seq = int(float(r["seq"]))
            except (KeyError, ValueError, TypeError):
                continue
            if from_seq is not None and seq < from_seq:
                continue
            if to_seq is not None and seq > to_seq:
                continue
            rows.append(
                {
                    "seq": seq,
                    "start_unix_s": float(r["start_unix_s"]),
                    "gated_counts": int(float(r["gated_counts"])),
                    "bg_counts": int(float(r["bg_counts"])),
                    "all_counts": int(float(r["all_counts"])),
                    "mean_wn": _parse_opt_float(r.get("mean_wn", "")),
                    "in_band_frac": _parse_opt_float(r.get("in_band_frac", "")),
                    "sweep_dir": int(float(r.get("sweep_dir", 0) or 0)),
                    "markers_count": int(float(r.get("markers_count", 0) or 0)),
                }
            )
    return rows


def replay_events_csv(
    run_dir: str,
    gate_us: tuple[float, float],
    lag_s: float = DEFAULT_LAG_S,
    bin_width: float = SPECTRUM_BIN_WIDTH,
    bg_gate_us: Optional[tuple[float, float]] = None,
    release_delay_ms: float = DEFAULT_RELEASE_DELAY_MS,
    dt_dwell: float = 0.1,
    stale_gap_s: float = 15.0,
) -> dict[str, Any]:
    """Replay a recorded run folder's events.csv through the exact LagCorrectedSpectrum engine.

    Returns a dictionary containing:
      - centers: np.ndarray of bin centers (cm^-1)
      - dwell_up, counts_up, rate_up
      - dwell_down, counts_down, rate_down
      - dwell_both, counts_both, rate_both
      - spectrum_up, spectrum_down (serialized PV arrays)
      - tof_hist (404-element ToF histogram array over full run)
      - n_events, n_gated, n_knots, lag_s, bin_width, wn_lo, wn_hi
    """
    events_path = os.path.join(run_dir, "events.csv")
    if not os.path.isfile(events_path):
        raise FileNotFoundError(f"events.csv not found in {run_dir}")

    t_list: list[float] = []
    wn_list: list[float] = []
    tof_list: list[float] = []
    sd_list: list[int] = []
    with open(events_path, "r", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            try:
                t_val = float(r["wall_time"])
                wn_val = float(r["wn"])
                tof_val = float(r["tof_s"])
                sd_val = int(float(r.get("sweep_dir", 0) or 0))
            except (KeyError, ValueError, TypeError):
                continue
            t_list.append(t_val)
            wn_list.append(wn_val)
            tof_list.append(tof_val)
            sd_list.append(sd_val)

    if not t_list:
        raise ValueError(f"events.csv in {run_dir} contains no valid rows")

    t_arr = np.asarray(t_list, dtype=np.float64)
    wn_arr = np.asarray(wn_list, dtype=np.float64)
    tof_arr = np.asarray(tof_list, dtype=np.float64)
    sd_arr = np.asarray(sd_list, dtype=np.int32)

    # Determine wn bounds: prefer meta.json params if present, else data range
    wn_lo = None
    wn_hi = None
    meta_path = os.path.join(run_dir, "meta.json")
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            params = meta.get("params", {})
            if "wn_lo" in params and "wn_hi" in params:
                wn_lo = float(params["wn_lo"])
                wn_hi = float(params["wn_hi"])
        except Exception:
            pass
    finite_wn = wn_arr[np.isfinite(wn_arr)]
    if wn_lo is None or wn_hi is None:
        if len(finite_wn) == 0:
            raise ValueError(f"No finite wn values in {events_path}")
        wn_lo = float(np.min(finite_wn))
        wn_hi = float(np.max(finite_wn))

    g_lo = float(gate_us[0]) * 1e-6
    g_hi = float(gate_us[1]) * 1e-6

    spec = LagCorrectedSpectrum(
        wn_lo=wn_lo,
        wn_hi=wn_hi,
        bin_width=bin_width,
        lag_s=lag_s,
        stale_gap_s=stale_gap_s,
    )

    # Extract wavemeter change knots and build chronological 0.1 s dwell grid
    # Interleave dwell slices, gated events, and wavemeter knots chronologically
    t_start = float(t_arr[0])
    t_end = float(t_arr[-1])
    grid = np.arange(t_start, t_end, float(dt_dwell))
    # Map each grid time to the active sweep_dir at that time (preceding event)
    grid_idx = np.clip(np.searchsorted(t_arr, grid, side="right") - 1, 0, len(sd_arr) - 1)
    grid_sd = sd_arr[grid_idx]

    # Pre-queue all dwell slices & gated events, then feed wavemeter readings
    # (Wait: LagCorrectedSpectrum caps queues for live streaming; feed in time
    # order across wavemeter change points so queues stay tiny even for huge files!)
    new_mask = np.zeros(len(wn_arr), dtype=bool)
    last_w = float("nan")
    for i in range(len(wn_arr)):
        w = wn_arr[i]
        if np.isfinite(w) and (not np.isfinite(last_w) or w != last_w):
            new_mask[i] = True
            last_w = w
    knot_indices = np.flatnonzero(new_mask)

    tof_counts = np.zeros(TOF_HIST_N_BINS, dtype=np.int64)
    shift = tof_shift_s(release_delay_ms)
    flight_tofs = tof_arr - shift
    in_tof = (flight_tofs >= 0.0) & (flight_tofs < TOF_HIST_RANGE_S)
    if np.any(in_tof):
        bins = np.floor(flight_tofs[in_tof] / (TOF_HIST_BIN_NS * 1e-9)).astype(np.int64)
        bins = np.clip(bins, 0, TOF_HIST_N_BINS - 1)
        np.add.at(tof_counts, bins, 1)

    gated_mask = (tof_arr >= g_lo) & (tof_arr <= g_hi)
    ev_t = t_arr[gated_mask]
    ev_sd = sd_arr[gated_mask]

    gi = 0
    ei = 0
    n_grid = len(grid)
    n_ev = len(ev_t)
    for ki in knot_indices:
        tk = float(t_arr[ki])
        # Queue dwell and events up to tk (they will be finalized up to tk - lag_s)
        while gi < n_grid and grid[gi] <= tk:
            spec.add_dwell(float(grid[gi]), float(dt_dwell), int(grid_sd[gi]))
            gi += 1
        while ei < n_ev and ev_t[ei] <= tk:
            spec.add_gated_event(float(ev_t[ei]), int(ev_sd[ei]))
            ei += 1
        spec.add_wn_reading(tk, float(wn_arr[ki]))

    # Flush any remaining items
    while gi < n_grid:
        spec.add_dwell(float(grid[gi]), float(dt_dwell), int(grid_sd[gi]))
        gi += 1
    while ei < n_ev:
        spec.add_gated_event(float(ev_t[ei]), int(ev_sd[ei]))
        ei += 1

    dwell_up = spec.dwell_up.copy()
    counts_up = spec.counts_up.copy()
    dwell_down = spec.dwell_down.copy()
    counts_down = spec.counts_down.copy()
    dwell_both = dwell_up + dwell_down
    counts_both = counts_up + counts_down

    with np.errstate(divide="ignore", invalid="ignore"):
        rate_up = np.where(dwell_up > 0, counts_up / dwell_up, 0.0)
        rate_down = np.where(dwell_down > 0, counts_down / dwell_down, 0.0)
        rate_both = np.where(dwell_both > 0, counts_both / dwell_both, 0.0)

    tof_hist = np.empty(3 + TOF_HIST_N_BINS, dtype=np.float64)
    tof_hist[0] = 1.0
    tof_hist[1] = t_start
    tof_hist[2] = float(TOF_HIST_BIN_NS)
    tof_hist[3:] = tof_counts.astype(np.float64)

    return {
        "centers": spec.centers.copy(),
        "dwell_up": dwell_up,
        "counts_up": counts_up,
        "rate_up": rate_up,
        "dwell_down": dwell_down,
        "counts_down": counts_down,
        "rate_down": rate_down,
        "dwell_both": dwell_both,
        "counts_both": counts_both,
        "rate_both": rate_both,
        "spectrum_up": spec.serialize(1, +1),
        "spectrum_down": spec.serialize(1, -1),
        "tof_hist": tof_hist,
        "n_events": int(len(t_arr)),
        "n_gated": int(n_ev),
        "n_knots": int(len(knot_indices)),
        "lag_s": float(lag_s),
        "bin_width": float(bin_width),
        "wn_lo": float(wn_lo),
        "wn_hi": float(wn_hi),
    }

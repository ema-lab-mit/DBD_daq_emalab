"""Engine for the grating-laser DAQ: threads, state, and data recording.

Two goal functions, matched to what the sticky grating drive can actually do:

SURVEY -- a continuous back-and-forth glide between two wavenumber limits.
    The stage NEVER stops mid-range (a moving stage has no stick-slip), so the
    laser sweeps smoothly; every tagger event is stamped with the measured wn
    at that moment, and the spectrum is built as gated_counts / dwell_seconds
    per wn bin. Dwell normalization makes nonuniform sweep speed, lurches, and
    direction asymmetry irrelevant -- a bin the laser rushed through just has
    less dwell, not a fake dip.

PARK -- sit on a resonance for lifetime measurements. Deadband + slow gentle
    nudges ("subtle PID"): inside the deadband we do NOTHING (a stage that
    isn't commanded can't stick-slip); outside it, one small proportional
    nudge toward the target, extra-conservative when moving against the
    drive's preferred (smooth) direction, with a minimum interval between
    nudges. Counts vs time + ToF histogram feed radiative-lifetime analysis;
    NRI-delay markers are logged so runs can be segmented.

Everything is recorded, gated or not: events.csv gets every event (wall time,
channel, ToF, wn, sweep direction); the ToF gate only selects what feeds the
LIVE spectrum and rate displays. Data goes to grating_daq/data/run_<stamp>/.
"""

import csv
import json
import os
import sys
import threading
import time
from collections import deque

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.abspath(os.path.join(_HERE, ".."))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

try:
    import epics
except ImportError:
    epics = None

from src.devices.laser import GratingDevice  # XML-RPC MOV/qPOS to the laser lab
from src.devices.tagger import Tagger


# ----------------------------------------------------------------------------
# Configuration defaults (grating numbers established 2026-07; see memory/docs)
# ----------------------------------------------------------------------------
DEFAULTS = {
    "wm_pv": "LaserLab:wavenumber_3",   # grating Ti:sa is HighFinesse ch3
    "wn_per_unit": 11.0,                 # signed slope, cm^-1 per stage unit
    "preferred_wn_dir": +1,              # smooth (motor-driven) wn direction
    "stage_velocity": 0.001,             # units/s (set by the server at startup)
    "survey_leg": 0.05,                  # glide leg length (stage units)
    "reverse_leg_scale": 0.2,            # conservative leg against preferred dir
    "wn_poll_s": 0.1,                    # wavemeter poll (dwell integration step)
    # Adaptive sweep speed (needs the server's VEL() method):
    #   scan_velocity  : slow glide where the laser responds (dense sampling)
    #   burst_velocity : temporary speed to punch through sticky dead zones
    #   stall_burst_s  : wn flat for this long while gliding -> burst
    "scan_velocity": 0.0005,
    "burst_velocity": 0.004,
    "stall_burst_s": 6.0,
    "park_deadband": 0.03,               # cm^-1: do nothing inside this (default 0.03 per 2026-12-06 spec)
    "park_settle_wait": 12.0,            # s CONTINUOUSLY outside before a poke
    "park_nudge_min_interval": 12.0,     # s between pokes
    "park_poke": 0.0005,                 # stage units: fixed tiny poke size
    "park_poke_max": 0.002,              # escalation cap if persistently out
    "park_avg_samples": 5,               # wn averaging for the park loop
    "lag_s": 0.75,                       # wavemeter lag (s) for lag-corrected survey spectra
    "release_delay_ms": 18.0102,         # RFQ release delay D (ms)
    "grating_epics": {
        "enabled": False,
        "prefix": "GRATING:",
        "ca_addr": "127.0.0.1:5066",
        "lag_s": 0.75,
    },
}


class RunRecorder:
    """Owns the run folder and files: events.csv (every event), markers.csv
    (NRI-delay / user markers), meta.json, and a spectrum.csv snapshot on stop.
    Writes from a dedicated thread draining a queue so DAQ threads never block
    on disk."""

    def __init__(self, mode: str, params: dict, data_dir: str = None, stream=None):
        stamp = time.strftime("%Y%m%d_%H%M%S")
        base_dir = data_dir if data_dir is not None else os.path.join(_HERE, "data")
        run_name = f"run_{stamp}_{mode}"
        candidate = os.path.join(base_dir, run_name)
        suffix = 1
        while os.path.exists(candidate):
            candidate = os.path.join(base_dir, f"{run_name}_{suffix}")
            suffix += 1
        self.dir = candidate
        self.run_id = os.path.basename(self.dir)
        self.stream = stream
        os.makedirs(self.dir, exist_ok=True)
        self.events_path = os.path.join(self.dir, "events.csv")
        self.markers_path = os.path.join(self.dir, "markers.csv")
        self.meta_path = os.path.join(self.dir, "meta.json")
        self._queue = deque()
        self._lock = threading.Lock()
        self._marker_lock = threading.Lock()
        self._stop = threading.Event()
        self.n_written = 0

        with open(self.meta_path, "w") as f:
            json.dump({"run_id": self.run_id, "mode": mode, "started": stamp, "params": params}, f, indent=2)
        with open(self.events_path, "w", newline="") as f:
            csv.writer(f).writerow(
                ["wall_time", "channel", "tof_s", "wn", "sweep_dir", "bunch_id"])
        with open(self.markers_path, "w", newline="") as f:
            csv.writer(f).writerow(["wall_time", "label", "value"])

        self._thread = threading.Thread(target=self._writer_loop, daemon=True)
        self._thread.start()

    def add_event(self, row):
        with self._lock:
            self._queue.append(row)

    def add_marker(self, label: str, value, wall_time: float = None):
        t = time.time() if wall_time is None else float(wall_time)
        with self._marker_lock:
            with open(self.markers_path, "a", newline="") as f:
                csv.writer(f).writerow([t, label, value])
        if self.stream is not None:
            try:
                self.stream.add_marker(t)
            except Exception:
                pass

    def _writer_loop(self):
        while not self._stop.is_set() or self._queue:
            batch = []
            with self._lock:
                while self._queue:
                    batch.append(self._queue.popleft())
            if batch:
                with open(self.events_path, "a", newline="") as f:
                    csv.writer(f).writerows(batch)
                self.n_written += len(batch)
            time.sleep(0.5)

    def save_spectrum(self, centers, dwell, counts, gated):
        path = os.path.join(self.dir, "spectrum.csv")
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["wn_center", "dwell_s", "counts_all", "counts_gated",
                        "rate_gated_hz"])
            for c, d, n, g in zip(centers, dwell, counts, gated):
                rate = (g / d) if d > 0 else 0.0
                w.writerow([c, d, n, g, rate])

    def close(self, extra_meta: dict = None):
        self._stop.set()
        self._thread.join(timeout=5)
        if extra_meta:
            try:
                with open(self.meta_path) as f:
                    meta = json.load(f)
                meta.update(extra_meta)
                with open(self.meta_path, "w") as f:
                    json.dump(meta, f, indent=2)
            except Exception as e:
                print(f"[Recorder] meta update failed: {e}")


class SharedState:
    """Thread-shared live values + histograms, all under one lock."""

    # Fine ToF base resolution: 2000 bins over 20 us (10 ns). The DISPLAY
    # rebins from this base (gate_width/100 per shown bin) and the wn spectrum
    # is re-derived from the 2D histogram under the CURRENT gate -- so moving
    # the gate re-gates ALL data collected so far, not just future events.
    N_TOF = 2000
    TOF_MAX = 20e-6

    def __init__(self, wn_lo, wn_hi, bin_width):
        self.lock = threading.Lock()
        self.wn = float("nan")            # latest wavemeter reading
        # Slow-wavemeter support (2026-07-31, 735 nm coupling updates only
        # every ~0.2-1 s): freshness/velocity estimates published by WnPoller
        # so the sweeper can predict wn between updates instead of trusting a
        # stale value.
        self.wm_period = 0.1              # rolling median wavemeter update period (s)
        self.wn_v_est = 0.0               # cm-1/s from the last two CHANGED readings
        self.wn_change_t = 0.0            # wall time of the last CHANGED reading
        # 2026-11-18: frozen-wavemeter guard. The WLM can stop measuring while its
        # IOC keeps republishing the last value (run_20261118_093141_survey: 160 s
        # of one value on every channel; normal runs never repeat a value > 2 s).
        self.wm_stale = False             # no new wavemeter value for wm_stale_s
        self.wm_stale_since = None        # wall time of the last fresh value
        # Events waiting for wn assignment: (timestamp, tof_bin or -1). The
        # collector queues them and WnPoller retro-bins each batch along the
        # SAME interpolated wn path used for dwell, so the live spectrum's
        # numerator and denominator can never disagree (a mismatch fakes
        # spikes in low-dwell bins).
        self.pending = deque()
        self.sweep_dir = 0                # -1/0/+1, published by the laser thread
        self.gate = (0.0, self.TOF_MAX)   # ToF species gate (s); selects LIVE displays
        self.bg_gate = None               # Optional background ToF gate (lo_s, hi_s)
        self.release_delay_ms = 18.0102   # RFQ release delay D (ms)
        self.stream = None                # Optional RunStreamAggregator
        self.total_events = 0
        self.gated_events = 0
        self.start_time = time.time()
        # Park-mode live gating: when park_target is set, live counting is
        # enabled ONLY while |wn - park_target| <= park_deadband, and
        # park_live_s integrates the seconds actually spent in the deadband
        # (the lifetime measurement's true measurement time).
        self.park_target = None
        self.park_deadband = 0.0
        self.park_active = False
        self.park_live_s = 0.0
        self.tof_edges = np.linspace(0.0, self.TOF_MAX, self.N_TOF + 1)
        self.tof_hist = np.zeros(self.N_TOF, dtype=np.int64)
        self.rebin(wn_lo, wn_hi, bin_width)
        # strip-chart deques: (t, value)
        self.wn_trace = deque(maxlen=3000)
        self.rate_trace = deque(maxlen=3000)

    def tof_shift_s(self) -> float:
        """Release-delay ToF shift in seconds: (D - 18.0102 ms) * 1e-3."""
        return (float(self.release_delay_ms) - 18.0102) * 1e-3

    def rebin(self, wn_lo, wn_hi, bin_width):
        n = max(2, int(round((wn_hi - wn_lo) / bin_width)))
        self.wn_edges = np.linspace(wn_lo, wn_hi, n + 1)
        self.wn_centers = 0.5 * (self.wn_edges[:-1] + self.wn_edges[1:])
        self.dwell = np.zeros(n)          # seconds the laser spent in each bin
        self.counts = np.zeros(n, dtype=np.int64)         # all events
        # 2D histogram (wn bin x fine ToF bin): the gated spectrum is derived
        # from this under whatever gate is set at display time.
        self.hist2d = np.zeros((n, self.N_TOF), dtype=np.int32)

    def gated_spectrum(self):
        """Gated counts per wn bin under the CURRENT gate, from all data."""
        shift = self.tof_shift_s()
        i0 = int(np.searchsorted(self.tof_edges, self.gate[0] - shift) - 1)
        i1 = int(np.searchsorted(self.tof_edges, self.gate[1] - shift))
        i0 = max(0, i0)
        i1 = max(i0, min(self.N_TOF, i1))
        return self.hist2d[:, i0:i1].sum(axis=1)

    def bin_of(self, wn):
        if not np.isfinite(wn):
            return None
        i = np.searchsorted(self.wn_edges, wn) - 1
        if 0 <= i < len(self.wn_centers):
            return int(i)
        return None


class WnPoller(threading.Thread):
    """Reads the wavemeter continuously; publishes state.wn, integrates dwell
    time into the current wn bin, and feeds the wn strip chart.

    PERSISTENT: created once per app and rebound to each run's SharedState via
    set_state(). pyepics CA contexts do not survive thread churn -- spawning a
    fresh caget thread per run made the wn trace die on the second run."""

    def __init__(self, cfg: dict):
        super().__init__(daemon=True)
        self.state = None
        self.pv = cfg["wm_pv"]
        self.poll = float(cfg["wn_poll_s"])
        self.stale_s = float(cfg.get("wm_stale_s", 15.0))
        self.stop_event = threading.Event()
        # Median filter for the park in/out-of-band decision: raw wavemeter
        # jitter (~+/-0.003) is comparable to the deadband, so single-sample
        # gating chatters (randomly dropping counts / undercounting live time
        # while genuinely parked).
        self._park_buf = deque(maxlen=5)

    def set_state(self, state):
        self.state = state
        self._park_buf.clear()

    def read_wn(self):
        try:
            v = float(epics.caget(self.pv))
            return v if v > 0 else float("nan")
        except Exception:
            return float("nan")

    def run(self):
        last = time.time()
        # Slow-wavemeter bookkeeping: a reading only counts as FRESH when the
        # value changes. Dwell is attributed at each fresh reading by
        # distributing the elapsed time along the linear wn path from the
        # previous fresh reading (for a fast wavemeter this reduces to the
        # old per-poll behavior). A genuinely parked laser produces identical
        # readings too, so after PLATEAU_S of no change we fall back to
        # crediting the current bin directly (real plateau, not staleness).
        PLATEAU_S = 5.0
        prev_val, prev_t = float("nan"), time.time()
        chg_intervals = deque(maxlen=20)
        plateau_credited_until = time.time()
        while not self.stop_event.is_set():
            state = self.state
            if state is None:
                last = time.time()
                self.stop_event.wait(self.poll)
                continue
            wn = self.read_wn()
            now = time.time()
            dt = now - last
            last = now
            with state.lock:
                state.wn = wn
                state.wn_trace.append((now, wn))
                dt_ok = dt < 5 * self.poll + 1.0
                changed = (np.isfinite(wn) and
                           (not np.isfinite(prev_val) or wn != prev_val))
                if changed:
                    if np.isfinite(prev_val):
                        span = now - prev_t
                        chg_intervals.append(span)
                        state.wm_period = float(np.median(chg_intervals))
                        if 0 < span < 10.0:
                            state.wn_v_est = (wn - prev_val) / span
                            # distribute the un-credited part of the interval
                            # along the path prev_val -> wn
                            t0 = max(prev_t, plateau_credited_until)
                            credit = now - t0
                            if 0 < credit < 10.0:
                                nsub = max(1, int(credit / self.poll))
                                for k in range(nsub):
                                    frac = (k + 0.5) / nsub
                                    w = prev_val + frac * (wn - prev_val)
                                    i = state.bin_of(w)
                                    if i is not None:
                                        state.dwell[i] += credit / nsub
                        # retro-bin queued events along the same path
                        while state.pending and state.pending[0][0] <= now:
                            te, ti = state.pending.popleft()
                            frac = ((te - prev_t) / span if span > 0 else 1.0)
                            frac = min(max(frac, 0.0), 1.0)
                            w = prev_val + frac * (wn - prev_val)
                            i = state.bin_of(w)
                            if i is not None:
                                state.counts[i] += 1
                                if 0 <= ti < state.hist2d.shape[1]:
                                    state.hist2d[i, ti] += 1
                    else:
                        # first finite reading: assign any backlog to it
                        while state.pending:
                            te, ti = state.pending.popleft()
                            i = state.bin_of(wn)
                            if i is not None:
                                state.counts[i] += 1
                                if 0 <= ti < state.hist2d.shape[1]:
                                    state.hist2d[i, ti] += 1
                    state.wn_change_t = now
                    prev_val, prev_t = wn, now
                # Frozen-wavemeter guard (2026-11-18): no fresh value for
                # stale_s -> flag it; laser moves are held (Park/Survey check
                # state.wm_stale) and nothing is credited to the live spectrum.
                last_ok = state.wn_change_t if state.wn_change_t > 0 else state.start_time
                stale = (now - last_ok) > self.stale_s
                if stale and not state.wm_stale:
                    state.wm_stale, state.wm_stale_since = True, last_ok
                    print(f"[WnPoller] WAVEMETER FROZEN: no new value for {now - last_ok:.0f} s "
                          f"(stuck at {wn}) -> holding laser moves, not crediting the spectrum")
                elif not stale and state.wm_stale:
                    print(f"[WnPoller] wavemeter updating again after "
                          f"{now - (state.wm_stale_since or now):.0f} s")
                    state.wm_stale, state.wm_stale_since = False, None
                if stale:
                    state.pending.clear()      # (still in events.csv with the frozen wn)
                    plateau_credited_until = now
                elif np.isfinite(wn) and dt_ok and (now - prev_t) > PLATEAU_S:
                    # true plateau (parked/stuck long): credit directly
                    i = state.bin_of(wn)
                    if i is not None:
                        state.dwell[i] += dt
                    plateau_credited_until = now
                    while state.pending and state.pending[0][0] <= now:
                        te, ti = state.pending.popleft()
                        if i is not None:
                            state.counts[i] += 1
                            if 0 <= ti < state.hist2d.shape[1]:
                                state.hist2d[i, ti] += 1
                # Park live-time accounting: in the deadband or not? Decide on
                # the MEDIAN of the last few readings (jitter immunity) with
                # hysteresis: enter at the deadband, leave only at 1.5x, so
                # noise at the edge doesn't chatter the live gate.
                if state.park_target is not None and stale:
                    state.park_active = False      # a frozen reading is not "in band"
                elif state.park_target is not None:
                    if np.isfinite(wn):
                        self._park_buf.append(wn)
                    if self._park_buf:
                        dev = abs(float(np.median(self._park_buf))
                                  - state.park_target)
                        if state.park_active:
                            state.park_active = dev <= 1.5 * state.park_deadband
                        else:
                            state.park_active = dev <= state.park_deadband
                    if state.park_active and dt_ok:
                        state.park_live_s += dt
                stream = state.stream
                sample_dir = state.sweep_dir
                sample_in_band = state.park_active if state.park_target is not None else None
                sample_stale = state.wm_stale
            if stream is not None:
                try:
                    stream.add_sample(
                        now,
                        wn,
                        sweep_dir=sample_dir,
                        park_in_band=sample_in_band,
                        dt=dt if dt_ok else self.poll,
                        wm_stale=sample_stale,
                    )
                except Exception:
                    pass
            self.stop_event.wait(self.poll)


class SurveySweeper(threading.Thread):
    """Continuous back-and-forth glide between wn_lo and wn_hi. Keeps one long
    MOV alive in the current direction (re-extended before it runs out) and
    reverses at the limits. The stage only ever stops for the instant of a
    reversal, so stiction has nothing to grab."""

    def __init__(self, laser: GratingDevice, state: SharedState, cfg: dict,
                 wn_lo: float, wn_hi: float):
        super().__init__(daemon=True)
        self.laser = laser
        self.state = state
        self.cfg = cfg
        self.wn_lo = float(wn_lo)
        self.wn_hi = float(wn_hi)
        self.stop_event = threading.Event()

    def _stage_dir(self, wn_dir: int) -> float:
        slope_sign = 1.0 if self.cfg["wn_per_unit"] >= 0 else -1.0
        return wn_dir * slope_sign

    def _k(self) -> float:
        """Slope used by the SURVEY (2026-11-18). Parks need wn_per_unit ~210 (small slews), but
        the survey's bound clamp / margin / MOV cadence ran for weeks at 70; at 210 the clamp let the
        motor lead the grating by only (bound - wn)/210 units, less than the stage's wind-up, and the
        11-18 surveys sat 40-70 s at a time (run_20261118_145505_survey). survey_wn_per_unit in the
        settings.json grating section overrides wn_per_unit here; same sign required."""
        k = float(self.cfg.get("survey_wn_per_unit", self.cfg["wn_per_unit"]))
        if np.sign(k) != np.sign(float(self.cfg["wn_per_unit"])):
            k = float(self.cfg["wn_per_unit"])
        return k

    def _leg(self, wn_dir: int) -> float:
        leg = float(self.cfg["survey_leg"])
        if wn_dir != int(self.cfg["preferred_wn_dir"]):
            leg *= float(self.cfg["reverse_leg_scale"])
        return leg

    def run(self):
        wn_dir = int(self.cfg["preferred_wn_dir"])  # start in the smooth direction
        leg_target = None
        # Anti-dead-time: the drive has spots where the optic sticks while the
        # motor winds through (wn plateaus = wasted scan time). Glide slowly for
        # dense sampling where the laser responds; when wn has been flat for
        # stall_burst_s, temporarily raise the velocity to punch through, then
        # drop back the moment wn moves again.
        scan_v = float(self.cfg["scan_velocity"])
        burst_v = float(self.cfg["burst_velocity"])
        stall_s = float(self.cfg["stall_burst_s"])
        vel_ok = False
        try:
            vel_ok = self.laser.VEL(scan_v)
        except Exception as e:
            print(f"[Survey] VEL failed: {e}")
        if not vel_ok:
            # 2026-10-30: the controller refuses VEL below ~0.001. Without this
            # the stage kept the LAST velocity set - after a park that is the
            # 0.004 burst, so the survey ran 4x too fast. Fall back to the
            # known-good stage velocity and sweep at that.
            try:
                if self.laser.VEL(float(self.cfg["stage_velocity"])):
                    scan_v = float(self.cfg["stage_velocity"])
                    vel_ok = True
                    print(f"[Survey] scan_velocity refused -> using {scan_v}")
            except Exception as e:
                print(f"[Survey] fallback VEL failed: {e}")
        bursting = False
        ref_wn = None
        ref_time = time.time()
        print(f"[Survey] sweeping {self.wn_lo:.4f} <-> {self.wn_hi:.4f} "
              f"(scan_v={scan_v}, burst={'on' if vel_ok else 'UNAVAILABLE'})")
        burst_t0 = 0.0
        # Reversal burst (2026-10-30): after each reversal the optic sits still
        # while the drive takes up its backlash (~20 s at 0.001 units/s = 40% of
        # survey time on 10-30). Take it up at burst speed for a FIXED time
        # (reversal_burst_s), ignoring wn, then drop back to scan speed.
        rev_s = float(self.cfg.get("reversal_burst_s", 5.0))
        rev_until = 0.0
        # Stick-slip defense (2026-07-31): the optic's instantaneous speed
        # during a slip (~150 mK/s measured) far exceeds any commanded VEL, so
        # reversal margins alone cannot prevent overshoot. Anchor a wn<->pos
        # mapping at each fresh wavemeter reading and CLAMP the commanded MOV
        # target to the stage position of the survey bound: the motor itself
        # then stops at the bound, and a slip can only carry the optic up to
        # the motor, not past it.
        loop_s = 0.3
        anchor_pos = None
        anchor_wn = float("nan")
        last_anchor_t = -1.0
        held = False
        while not self.stop_event.is_set():
            with self.state.lock:
                wn = self.state.wn
                wm_period = self.state.wm_period
                v_est = self.state.wn_v_est
                chg_t = self.state.wn_change_t
                stale = self.state.wm_stale
                self.state.sweep_dir = wn_dir
            now = time.time()
            if stale:
                # 2026-11-18: no wavemeter feedback -> stop the stage where it is
                if not held:
                    held = True
                    try:
                        self.laser.MOV(self.laser.qPOS())
                    except Exception as e:
                        print(f"[Survey] hold MOV failed: {e}")
                    print("[Survey] wavemeter frozen -> stage held until it updates")
                self.stop_event.wait(loop_s)
                continue
            if held:
                held = False
                leg_target = None          # re-issue the glide from here
                anchor_pos = None
                print("[Survey] wavemeter back -> resuming the sweep")
            if np.isfinite(wn):
                # Slow-wavemeter support: the latest reading can be up to
                # wm_period stale, and this loop adds up to 1 s more. Predict
                # where the laser actually is, and reverse with a margin so a
                # stale edge check cannot overshoot the survey bounds.
                age = min(max(now - chg_t, 0.0), 3.0 * max(wm_period, 0.1))
                wn_pred = wn + v_est * age
                cur_v = (burst_v if bursting else scan_v) * abs(self._k())
                # stick-slip: the measured slip velocity can exceed the
                # commanded one several-fold -- use whichever is larger
                eff_v = max(cur_v, abs(v_est))
                margin = max(0.0, eff_v * (max(wm_period, 0.1) + loop_s))
                # 2026-11-12: cap the margin at a quarter of the range. At burst
                # speed (0.004 x 70 = 0.28 cm-1/s) with the 0.75 s wavemeter the
                # margin was ~0.29 cm-1; on a 0.5 cm-1 survey both limit zones
                # overlapped in the middle (12624.51-.59), each reversal's burst
                # re-armed the other limit and the sweep flip-flopped in place
                # for minutes (run_20261112_133321_survey). Capped, the two
                # zones can never overlap. (The MOV clamp to the bound's stage
                # position still guards against overshoot.)
                margin = min(margin, 0.25 * (self.wn_hi - self.wn_lo))
                if wn_dir > 0 and wn_pred >= self.wn_hi - margin:
                    wn_dir = -1
                    leg_target = None
                    print(f"[Survey] top limit (pred {wn_pred:.4f}) -> reversing down")
                    rev_until = now + rev_s
                elif wn_dir < 0 and wn_pred <= self.wn_lo + margin:
                    wn_dir = +1
                    leg_target = None
                    print(f"[Survey] bottom limit (pred {wn_pred:.4f}) -> reversing up")
                    rev_until = now + rev_s
                if vel_ok and rev_until > now and not bursting and rev_s > 0:
                    bursting = True
                    burst_t0 = now
                    try:
                        self.laser.VEL(burst_v)
                        print(f"[Survey] reversal: backlash take-up at {burst_v} for {rev_s:g} s")
                    except Exception as e:
                        print(f"[Survey] VEL burst failed: {e}")
                # Stall/burst bookkeeping (only when VEL is available). With a
                # slow wavemeter, require the stall window to cover several
                # update periods, and hard-cap burst duration so a stale
                # "still flat" reading cannot let a burst run away.
                eff_stall = max(stall_s, 4.0 * max(wm_period, 0.1))
                if now < rev_until:
                    ref_wn, ref_time = wn, now   # reversal burst runs its fixed time
                elif ref_wn is None or abs(wn - ref_wn) > 0.01:
                    ref_wn = wn
                    ref_time = now
                    if bursting:
                        bursting = False
                        try:
                            self.laser.VEL(scan_v)
                            print(f"[Survey] wn moving again -> scan speed {scan_v}")
                        except Exception as e:
                            print(f"[Survey] VEL restore failed: {e}")
                elif bursting and (now - burst_t0) > max(2.0, 2.0 * wm_period,
                                                         rev_s if burst_t0 < rev_until else 0.0):
                    bursting = False
                    ref_time = now      # restart the stall clock after the cap
                    try:
                        self.laser.VEL(scan_v)
                        print(f"[Survey] burst time-cap -> scan speed {scan_v}")
                    except Exception as e:
                        print(f"[Survey] VEL restore failed: {e}")
                elif vel_ok and not bursting and (now - ref_time) > eff_stall:
                    bursting = True
                    burst_t0 = now
                    try:
                        self.laser.VEL(burst_v)
                        print(f"[Survey] wn stalled {eff_stall:.0f}s at {wn:.4f} "
                              f"-> burst speed {burst_v} (cap {max(2.0, 2.0*wm_period):.1f}s)")
                    except Exception as e:
                        print(f"[Survey] VEL burst failed: {e}")
            try:
                pos = self.laser.qPOS()
                sd = self._stage_dir(wn_dir)
                # Refresh the wn<->pos anchor whenever a NEW wavemeter reading
                # arrived (chg_t moved). Anchoring at the reading -- not every
                # loop -- matters: during a stick the motor winds forward while
                # wn is flat, and re-anchoring on stale wn would let the clamp
                # creep outward with the wind-up.
                if np.isfinite(wn) and chg_t != last_anchor_t:
                    anchor_pos, anchor_wn = pos, wn
                    last_anchor_t = chg_t
                # (Re)issue the glide when there is no active leg or the stage
                # is within 20% of the current leg's end.
                tgt = leg_target
                if tgt is None or abs(tgt - pos) < 0.2 * self._leg(wn_dir):
                    tgt = pos + sd * self._leg(wn_dir)
                # Clamp the commanded target to the survey bound's stage
                # position (mapped through wn_per_unit from the anchor).
                if anchor_pos is not None and np.isfinite(anchor_wn):
                    bound = self.wn_hi if wn_dir > 0 else self.wn_lo
                    pos_bound = anchor_pos + \
                        (bound - anchor_wn) / self._k()
                    tgt = min(tgt, pos_bound) if sd > 0 else max(tgt, pos_bound)
                # re-issue only on meaningful change (avoid MOV spam while the
                # clamp jitters with wavemeter noise). 2026-11-17: the threshold
                # is ~0.02 cm-1 of travel (max 0.002 units). A fixed 0.002 units
                # was 0.14 cm-1 at wn_per_unit 70 but 0.42 cm-1 at 210 - more
                # than the distance left to a bound, so near a bound the clamped
                # target never changed "enough", no new MOV went out and the
                # survey froze in place (run_20261117_160802_survey at 12625.28).
                # 2026-11-18: with the survey slope (survey_wn_per_unit, 70) this is the
                # pre-11-17 0.002 units again; 0.14 cm-1 only bites at larger slopes.
                reissue = min(0.002, 0.14 / max(abs(self._k()), 1e-9))
                if tgt is not None and (leg_target is None
                                        or abs(tgt - leg_target) > reissue):
                    leg_target = tgt
                    self.laser.MOV(leg_target)
            except Exception as e:
                print(f"[Survey] laser I/O error: {e}")
            self.stop_event.wait(loop_s)
        # Halt in place on stop; restore the server's default speed.
        try:
            self.laser.MOV(self.laser.qPOS())
            if vel_ok:
                self.laser.VEL(float(self.cfg["stage_velocity"]))
        except Exception:
            pass
        print("[Survey] sweeper stopped")


class ParkController(threading.Thread):
    """Hold the laser at target_wn: nudge INTO the deadband, then FREEZE.

    Every commanded move risks a stick-slip lurch far bigger than the
    deadband, so an eager controller ping-pongs the laser across resonance
    (each correction overshoots, triggering the next). Patience over action:

      * inside the deadband -> command NOTHING, ever;
      * drifts out -> WAIT (park_settle_wait of CONTINUOUS out-time) -- it
        usually wanders back on its own;
      * still out -> one tiny FIXED poke toward the target (park_poke, not
        error-proportional: a small poke either does nothing, which is safe,
        or gently releases; a big one lurches), halved against the smooth
        direction, then another long quiet period;
      * persistently out -> escalate the poke slowly (x1.5, capped); any
        re-entry into the deadband resets it to minimum."""

    def __init__(self, laser: GratingDevice, state: SharedState, cfg: dict,
                 target_wn: float):
        super().__init__(daemon=True)
        self.laser = laser
        self.state = state
        self.cfg = cfg
        self.target_wn = float(target_wn)
        self.stop_event = threading.Event()
        self.last_nudge = 0.0
        self.n_nudges = 0

    def set_target(self, wn):
        self.target_wn = float(wn)
        with self.state.lock:
            self.state.park_target = self.target_wn

    def run(self):
        if str(self.cfg.get("park_mode", "catch")) == "catch":
            return self._run_catch()
        return self._run_classic()

    # ------------------------------------------------------------------
    # 2026-12-01 catch-and-retry park (Jackson: "move in controllable steps and
    # infer when to stop so it lands in the right place").
    # Survey data (Nov 2-20, 0.0005 u/s) show the grating does NOT follow the
    # motor: it sticks 40-70 % of the time and moves in random 0.2-0.45 cm-1
    # slips whose stopping points differ every pass (stick-slip, not laser mode
    # hops). No commanded step can be aimed to +/-0.03. So instead:
    #   * always approach from the smooth side (preferred_wn_dir), starting
    #     park_backoff_cm before the target;
    #   * move the stage CONTINUOUSLY (park_creep_v, faster park_creep_v_fast
    #     while further than park_near_cm) and watch every fresh wavemeter value;
    #   * the moment one lands in the deadband, stop the stage (MOV(qPOS())):
    #     right after a slip the drive holds little strain, so it stays there;
    #   * a slip past the band -> stop, back off below again, retry;
    #   * in the band: no moves at all; re-act only after park_settle_wait of
    #     continuous out-of-band time.
    def _fresh(self, after_t: float, timeout: float = 10.0):
        """Next wavemeter value newer than after_t -> (wn, t), or (None, None)
        on timeout / stop / frozen wavemeter."""
        t_end = time.time() + timeout
        while not self.stop_event.is_set() and time.time() < t_end:
            with self.state.lock:
                t, wn, stale = self.state.wn_change_t, self.state.wn, self.state.wm_stale
            if stale:
                return None, None
            if t > after_t and np.isfinite(wn):
                return float(wn), t
            self.stop_event.wait(0.05)
        return None, None

    def _avg_fresh(self, n: int, timeout: float = 15.0):
        vals, t = [], time.time()
        t_end = t + timeout
        while len(vals) < n and time.time() < t_end:
            w, t2 = self._fresh(t, max(0.1, t_end - time.time()))
            if w is None:
                return None
            vals.append(w)
            t = t2
        return float(np.mean(vals)) if vals else None

    def _halt(self):
        try:
            self.laser.MOV(float(self.laser.qPOS()))
        except Exception as e:
            print(f"[Park] halt failed: {e}")

    def _wait_stage(self, tgt_pos: float, timeout: float = 90.0):
        t0, last_p, still = time.time(), None, 0
        while not self.stop_event.is_set() and time.time() - t0 < timeout:
            try:
                p = float(self.laser.qPOS())
            except Exception:
                p = None
            if p is not None and abs(p - tgt_pos) < 2e-4:
                return
            if p is not None and last_p is not None and abs(p - last_p) < 2e-5:
                still += 1
                if still >= 4:
                    return
            else:
                still = 0
            last_p = p
            self.stop_event.wait(0.3)

    def _set_vel(self, v: float) -> float:
        """VEL with the controller's floor: it REFUSES velocities below ~0.001
        u/s (returns False) and then keeps the previous one (2026-12-02: the
        catch park asked for 0.0005, kept 0.002, and every "slow" creep ran at
        0.42 cm-1/s). Returns the velocity actually in force (best guess)."""
        try:
            if self.laser.VEL(v):
                return v
        except Exception as e:
            print(f"[Park] VEL {v} failed: {e}")
        fb = float(self.cfg.get("stage_velocity", 0.001))
        try:
            if fb != v and self.laser.VEL(fb):
                print(f"[Park] VEL {v} refused -> {fb}")
                return fb
        except Exception:
            pass
        print(f"[Park] VEL {v} refused and fallback failed - velocity unknown")
        return v

    def _look(self, n: int, target: float, timeout: float = 15.0):
        """Average of n fresh wavemeter values, or None (stop / frozen) or
        ('bad', value) when a value is implausible (2026-12-01 the WLM read
        10000-29000 cm-1 for minutes and the park chased it 40 times)."""
        sane = float(self.cfg.get("park_sane_cm", 20.0))
        jump_bad = float(self.cfg.get("park_jump_bad_cm", 5.0))
        vals, t = [], time.time()
        t_end = t + timeout
        while len(vals) < n and time.time() < t_end:
            w, t2 = self._fresh(t, max(0.1, t_end - time.time()))
            if w is None:
                return None
            if abs(w - target) > sane or (vals and abs(w - vals[-1]) > jump_bad):
                return ("bad", w)
            vals.append(w)
            t = t2
        return float(np.mean(vals)) if vals else None

    def _run_catch(self):
        """2026-12-02 v2: STEP AND LOOK. v1 crept continuously and tried to stop
        on the in-band reading; it threw the laser 0.3-0.5 cm-1 past every time:
        the controller refuses VEL < 0.001, so the creep ran at 0.002 u/s (0.42
        cm-1/s), a stop takes ~1.2 s of server calls (qPOS + MOV each sleep
        0.5 s) and the wavemeter lags 0.7 s. Now the stage is always STANDING
        STILL when the wavemeter is read:
          * far (> park_near_cm): one move to within ~near/2 of the target;
          * near: steps of park_step_gain x error (>= park_step_min_cm, default
            0.8 x deadband, so a smooth step cannot jump the band; <=
            park_step_max_cm), each followed by a wait for the move + the
            wavemeter lag and a fresh average. In band -> done, the stage is
            already stopped there. Stick-slip (sticks, then 0.2-0.45 cm-1
            slips) just means some steps do nothing and a slip may land past the
            band -> step back from that side;
          * backlash learned on reversals and added to the first step back;
          * in band: no moves; act again only after park_settle_wait out;
          * implausible wavemeter values (> park_sane_cm from target, or a
            > park_jump_bad_cm jump) or a frozen wavemeter -> hold, no moves."""
        cfg, st = self.cfg, self.state
        db = float(cfg["park_deadband"])
        slope = float(cfg["wn_per_unit"])
        aslope = abs(slope)
        pref = 1 if int(cfg["preferred_wn_dir"]) >= 0 else -1
        mdir = pref * (1 if slope > 0 else -1)      # stage direction of the smooth wn direction
        near = float(cfg.get("park_near_cm", 0.6))
        far_max = float(cfg.get("park_far_step_cm", 3.0))
        gain = float(cfg.get("park_step_gain", 0.5))
        step_min = float(cfg.get("park_step_min_cm", 0.8 * db))
        step_max = float(cfg.get("park_step_max_cm", 0.3))
        settle = float(cfg["park_settle_wait"])
        n_avg = int(cfg.get("park_look_samples", 2))
        bl_est = float(cfg.get("park_backlash_init", 0.0))
        bl_frac = float(cfg.get("park_backlash_frac", 0.85))
        v = self._set_vel(float(cfg.get("park_move_v", cfg.get("stage_velocity", 0.001))))
        with st.lock:
            st.park_target, st.park_deadband = self.target_wn, db
        try:
            pos = float(self.laser.qPOS())
        except Exception as e:
            print(f"[Park] qPOS failed ({e}) - not parking")
            return
        print(f"[Park] step-and-look: target {self.target_wn:.5f} +/-{db}, velocity {v} u/s, "
              f"steps {gain:g} x error ({step_min:.3f}-{step_max:.2f} cm-1), stage at {pos:.5f}")
        # stuck steps grow x1.5 (to park_stuck_step_cm): at a sticky spot 0.8 x
        # deadband steps need dozens of looks to build the strain for a slip
        stuck_cap = float(cfg.get("park_stuck_step_cm", 0.1))
        stuck_k, prev_wn = 0, None
        last_d, rev_pos, rev_wn = 0, None, None
        n_steps, n_rev, t0 = 0, 0, time.time()
        out_since, was_in, held, bad_said = None, False, False, False
        try:
            while not self.stop_event.is_set():
                with st.lock:
                    stale = st.wm_stale
                    st.sweep_dir = 0
                    wm_period = max(st.wm_period, 0.1)
                if stale:
                    if not held:
                        held = True
                        print("[Park] wavemeter frozen -> holding (no moves) until it updates")
                    self.stop_event.wait(0.3)
                    continue
                if held:
                    held = False
                    print("[Park] wavemeter back -> park control resumed")
                target = self.target_wn
                wn = self._look(n_avg, target)
                if wn is None:
                    continue
                if isinstance(wn, tuple):
                    if not bad_said:
                        bad_said = True
                        print(f"[Park] implausible wavemeter reading {wn[1]:.4f} -> holding (no moves)")
                    self.stop_event.wait(1.0)
                    continue
                if bad_said:
                    bad_said = False
                    print(f"[Park] wavemeter plausible again ({wn:.4f}) -> resuming")
                err = target - wn
                e = err * pref                              # > 0: below target (smooth side)
                if abs(err) <= db:
                    if not was_in:
                        print(f"[Park] IN BAND: wn={wn:.5f} ({-err:+.4f}) after {n_steps} steps, "
                              f"{n_rev} reversals, {time.time() - t0:.0f} s - holding")
                    out_since, was_in = None, True
                    self.stop_event.wait(0.3)
                    continue
                now = time.time()
                if was_in:
                    if out_since is None:
                        out_since = now
                        print(f"[Park] left the deadband (wn={wn:.5f}); waiting {settle:.0f} s")
                    if now - out_since < settle:
                        self.stop_event.wait(0.3)
                        continue
                    t0, n_steps, n_rev, stuck_k, prev_wn = now, 0, 0, 0, None
                out_since, was_in = None, False
                d = 1 if e > 0 else -1
                ae = abs(e)
                # learn the slack of the last reversal once wn follows
                if rev_pos is not None and (wn - rev_wn) * pref * last_d > max(0.05, 2 * db):
                    eaten = abs(pos - rev_pos) - abs(wn - rev_wn) / aslope
                    eaten = float(np.clip(eaten, 0.0, 0.05))
                    bl_est = eaten if bl_est == 0.0 else 0.5 * (bl_est + eaten)
                    print(f"[Park] backlash learned: {eaten:.4f} units (estimate {bl_est:.4f})")
                    rev_pos = None
                if prev_wn is not None and d == last_d and abs(wn - prev_wn) < max(0.5 * db, 0.005):
                    stuck_k += 1
                else:
                    stuck_k = 0
                prev_wn = wn
                if ae > near:
                    step_cm = min(ae - 0.5 * near, far_max)
                else:
                    step_cm = float(np.clip(gain * ae, step_min, step_max))
                    if stuck_k:
                        step_cm = max(step_cm, min(stuck_cap, step_min * 1.5 ** stuck_k))
                dpos = d * mdir * step_cm / aslope
                reversal = last_d != 0 and d != last_d
                if reversal:
                    n_rev += 1
                    dpos += d * mdir * bl_frac * bl_est
                    rev_pos, rev_wn = pos, wn
                last_d = d
                new = pos + dpos
                try:
                    self.laser.MOV(new)
                except Exception as e2:
                    print(f"[Park] laser I/O error: {e2}")
                    self.stop_event.wait(2.0)
                    continue
                pos = new
                n_steps += 1
                print(f"[Park] step {n_steps}: wn={wn:.5f} ({-err:+.4f}) -> "
                      f"{'up' if d * pref > 0 else 'down'} {step_cm:.3f} cm-1 ({dpos:+.5f} u)"
                      f"{' +slack %.4f' % (bl_frac * bl_est) if reversal and bl_est else ''}")
                # wait for the move to finish + the wavemeter to catch up; the
                # next _look() then reads a stage that is standing still
                self.stop_event.wait(abs(dpos) / max(v, 1e-6) + 0.3 + 0.7 + wm_period)
                if n_steps % 25 == 0:
                    try:
                        p = float(self.laser.qPOS())
                        if abs(p - pos) > 2e-4:
                            print(f"[Park] stage at {p:.5f}, expected {pos:.5f} - resynced")
                        pos = p
                    except Exception:
                        pass
        finally:
            print("[Park] controller stopped")

    def _run_classic(self):
        buf = deque(maxlen=int(self.cfg["park_avg_samples"]))
        deadband = float(self.cfg["park_deadband"])
        settle = float(self.cfg["park_settle_wait"])
        interval = float(self.cfg["park_nudge_min_interval"])
        poke_min = float(self.cfg["park_poke"])
        poke_max = float(self.cfg["park_poke_max"])
        poke = poke_min
        out_since = None            # wall time the laser left the deadband
        approach_ok = 0.0           # earliest time for the next coarse slew
        appr_gain, appr_last_err = 1.0, None   # (kept for the log; see 2026-11-17)
        # 2026-11-17: backlash-aware approach. After a direction reversal the
        # drive takes up its slack (~0.01-0.03 stage units = 2-6 cm-1 at 210
        # cm-1/unit) before the grating moves. The old loop saw those slews as
        # "stuck", DOUBLED the gain up to 8 and, once the slack was taken, all
        # the extra travel came out at once (12624.85 -> 12621 drops, +/-5 cm-1
        # ping-pong; reproduced in an offline plant sim). Now:
        #   * stuck -> creep by at most park_creep units per slew (no doubling),
        #     so the overshoot when the gear engages is <= one creep step;
        #   * the slack taken up after each reversal is MEASURED (motor travel
        #     until wn moves) and 80 % of the learned value is added to the first
        #     slew of the next reversal (starts at 0: never over-compensates);
        #   * steps capped at park_step_cap units (was 0.05 = ~10 cm-1).
        last_dir = 0                # stage direction of the last commanded move
        bl_est = float(self.cfg.get("park_backlash_init", 0.0))   # learned slack (units)
        bl_frac = float(self.cfg.get("park_backlash_frac", 0.85))
        creep = float(self.cfg.get("park_creep", 0.002))          # units (~0.4 cm-1 at 210)
        # 2026-11-18: sticky spots (12624.50 going up: the survey stalls there every
        # up-leg and needs 0.004 u/s bursts of ~0.008 units) swallowed 37 fixed
        # 0.0007-unit creeps (run_20261118_150550_park sat 4+ min at 12624.505). A
        # stuck streak now grows the creep x1.5 per slew up to park_creep_max (the
        # survey's working burst); any slew that moves wn resets it.
        # Only once the stuck travel exceeds the normal slack (park_slack_allow, or 1.5x
        # the learned backlash): escalating during plain backlash take-up made the sim
        # lurch +/-1.2 cm-1 when the gear engaged.
        creep_max = float(self.cfg.get("park_creep_max", 0.008))
        slack_allow = float(self.cfg.get("park_slack_allow", 0.006))   # 5x the slack learned on the real stage (0.0012, 11-17)
        n_stuck, stuck_travel, last_step = 0, 0.0, 0.0
        step_cap = float(self.cfg.get("park_step_cap", 0.012))    # units (~2.5 cm-1 at 210)
        rev_pos = None              # motor position when the current direction started
        last_move = None            # (err before, stage dir, motor pos after the move)
        # 2026-11-13: wait for each MOV to FINISH before measuring again. The old
        # fixed wait (|step|/burst_v + 3 wm periods) was shorter than the real
        # move (a 2 cm-1 slew took 13-17 s), so the controller re-measured
        # mid-move, saw "stuck", doubled the gain and stacked more steps on top
        # -> 4-6 cm-1 swings around a 32S park. Now: poll qPOS until the stage
        # is at the commanded position (or has stopped moving), then let the
        # wavemeter catch up, then measure fresh.
        moving = None               # (commanded position, t0, last qPOS, n still polls)
        with self.state.lock:
            self.state.park_target = self.target_wn
            self.state.park_deadband = deadband
        print(f"[Park] holding {self.target_wn:.5f} (deadband +/-{deadband}; "
              f"freeze-in-band, poke only after {settle:.0f}s out)")
        held = False
        while not self.stop_event.is_set():
            with self.state.lock:
                wn = self.state.wn
                stale = self.state.wm_stale
                self.state.sweep_dir = 0
            if stale and moving is None:
                # 2026-11-18: a frozen reading looks like a stuck grating; the
                # creep would then walk the stage away blind. Hold instead.
                if not held:
                    held = True
                    print("[Park] wavemeter frozen -> holding (no moves) until it updates")
                buf.clear()
                last_move = None
                self.stop_event.wait(0.3)
                continue
            if held and not stale:
                held = False
                approach_ok = time.time() + 2.0
                print("[Park] wavemeter back -> park control resumed")
            if moving is not None:
                now = time.time()
                try:
                    p = float(self.laser.qPOS())
                except Exception:
                    p = None
                tgt_pos, t0, last_p, still = moving
                if p is not None and last_p is not None and abs(p - last_p) < 2e-5:
                    still += 1
                else:
                    still = 0
                arrived = p is not None and abs(p - tgt_pos) < 2e-4
                if arrived or still >= 4 or now - t0 > 90.0:
                    if not arrived:
                        print(f"[Park] stage stopped at {p} (commanded {tgt_pos:.5f}"
                              f"{', timeout' if now - t0 > 90.0 else ''})")
                    with self.state.lock:
                        wm_period = self.state.wm_period
                    approach_ok = now + 3.0 * max(wm_period, 0.1) + 1.0
                    self.last_nudge = now
                    buf.clear()
                    moving = None
                else:
                    moving = (tgt_pos, t0, p, still)
                self.stop_event.wait(0.3)
                continue
            if np.isfinite(wn) and time.time() >= approach_ok:
                buf.append(wn)
            if len(buf) == buf.maxlen:
                avg = sum(buf) / len(buf)
                err = self.target_wn - avg
                now = time.time()
                # 2026-11-12: moves against preferred_wn_dir are eaten by
                # backlash/stiction (tiny pokes never got 12624.94 down to a
                # 12624.90 target in minutes). Approach from the smooth side
                # instead: slew PAST the target by park_overshoot_db deadbands,
                # then the normal pokes bring it back up in the smooth direction.
                pref = int(self.cfg["preferred_wn_dir"])
                lurchy = abs(err) > deadband and int(np.sign(err)) != pref
                over_db = float(self.cfg.get("park_overshoot_db", 3.0))
                if abs(err) <= deadband:
                    appr_gain, appr_last_err = 1.0, None
                    # In the band: freeze. Reset all escalation/waiting.
                    if out_since is not None:
                        print(f"[Park] back in the deadband (wn={avg:.5f}) -> frozen")
                    out_since = None
                    poke = poke_min
                elif abs(err) > 5 * deadband or (
                        out_since is not None and now - out_since > settle):
                    # Coarse approach (2026-07-31): a park started far from the
                    # target would need many minutes of tiny pokes, and
                    # stiction eats pokes entirely. Slew most of the estimated
                    # error in one real MOV through the wn->stage slope, wait
                    # out the move plus a few wavemeter update periods, then
                    # re-measure and repeat. Hands off to the poke logic once
                    # within 5 deadbands. The 0.8 factor and step cap keep a
                    # slope mismatch from overshooting badly.
                    # 2026-11-12 (2): fixed tiny pokes did not add up (a 0.01
                    # deadband park sat 0.046 below target for minutes): close
                    # in, after the settle wait, use the same escalating slews
                    # as the coarse approach (gain x2 while wn does not move).
                    if abs(err) > 5 * deadband or out_since is None:
                        out_since = now
                    # aim past the target on the smooth side when going the lurchy way
                    aim = err - pref * over_db * deadband if lurchy else err
                    if now >= approach_ok:
                        with self.state.lock:
                            wm_period = self.state.wm_period
                        burst_v = float(self.cfg["burst_velocity"])
                        # Stiction escalation (2026-10-30): small slews (~0.002
                        # units) can be eaten entirely and the approach then
                        # repeats the same useless step forever. If the last
                        # slew moved wn by < 30% of what it asked for (same
                        # direction), double the gain (cap 8); reset it as
                        # soon as a slew works or the direction flips.
                        slope = float(self.cfg["wn_per_unit"])
                        base = float(np.clip(0.8 * aim / slope, -step_cap, step_cap))
                        sdir = 1 if base > 0 else -1
                        stuck = False
                        if last_move is not None:
                            # wn change produced by the last move, along that move's direction
                            moved = (last_move[0] - err) * last_move[1] * (1 if slope > 0 else -1)
                            worked = moved >= 0.3 * abs(last_move[3])
                            stuck = (not worked) and last_move[1] == sdir
                            if worked and rev_pos is not None:
                                # first real motion since a reversal: learn the slack
                                eaten = abs(last_move[2] - rev_pos) - max(moved, 0.0) / abs(slope)
                                eaten = float(np.clip(eaten, 0.0, 0.05))
                                bl_est = eaten if bl_est == 0.0 else 0.5 * (bl_est + eaten)
                                print(f"[Park] backlash learned: {eaten:.4f} units (estimate {bl_est:.4f})")
                                rev_pos = None
                        appr_gain = 2.0 if stuck else 1.0
                        appr_last_err = (err, aim)
                        # creep no bigger than ~2x the proportional step (min park_creep_min)
                        # so the overshoot when the gear engages scales with the error
                        c = min(creep, max(float(self.cfg.get("park_creep_min", 0.0005)), 2.0 * abs(base)))
                        if stuck:
                            stuck_travel += abs(last_step)    # the previous slew moved nothing
                        else:
                            stuck_travel, n_stuck = 0.0, 0
                        if stuck and stuck_travel > max(slack_allow, 1.5 * bl_est):
                            n_stuck += 1
                            c = min(max(creep_max, c), c * 1.5 ** n_stuck)
                        step = sdir * max(abs(base), c) if stuck else base
                        reversal = last_dir != 0 and sdir != last_dir
                        if reversal:
                            step += sdir * bl_frac * bl_est   # take up the learned slack
                        last_dir, last_step = sdir, step
                        try:
                            try:
                                self.laser.VEL(burst_v)
                            except Exception:
                                pass
                            pos = self.laser.qPOS()
                            if reversal:
                                rev_pos = pos
                            self.laser.MOV(pos + step)
                            last_move = (err, sdir, pos + step, 0.8 * aim)
                            buf.clear()
                            self.last_nudge = now
                            moving = (pos + step, now, None, 0)
                            approach_ok = now + abs(step) / burst_v   # (estimate, for the log)
                            print(f"[Park] approach{' (overshoot, lurchy side)' if lurchy else ''}: wn={avg:.5f} "
                                  f"err={err:+.4f} aim={aim:+.4f} -> slew {step:+.5f}"
                                  f"{' (creep, stuck)' if stuck else ''}{' (+slack %.4f)' % (bl_frac * bl_est) if reversal and bl_est else ''} "
                                  f"(move ~{approach_ok - now:.0f}s, then re-measure)")
                        except Exception as e:
                            print(f"[Park] laser I/O error: {e}")
                else:
                    if out_since is None:
                        out_since = now
                    # (lurchy-side errors wait here for settle, then take the
                    # overshoot slew above instead of a poke)
                    # Poke only after a long CONTINUOUS excursion + quiet period.
                    if (not lurchy and now - out_since > settle
                            and now - self.last_nudge > interval):
                        # Fixed tiny poke; wn direction -> stage direction via
                        # the slope sign.
                        wn_dir = 1 if err > 0 else -1
                        step = wn_dir * poke * \
                            (1.0 if self.cfg["wn_per_unit"] >= 0 else -1.0)
                        if wn_dir != int(self.cfg["preferred_wn_dir"]):
                            step *= 0.5  # extra conservative on the lurchy side
                        sdir = 1 if step > 0 else -1
                        if last_dir != 0 and sdir != last_dir:
                            step += sdir * bl_frac * bl_est
                        last_dir, last_move, rev_pos = sdir, None, None
                        try:
                            pos = self.laser.qPOS()
                            self.laser.MOV(pos + step)
                            moving = (pos + step, now, None, 0)
                            self.last_nudge = now
                            self.n_nudges += 1
                            buf.clear()
                            print(f"[Park] poke #{self.n_nudges}: wn={avg:.5f} "
                                  f"err={err:+.4f} step={step:+.5f} "
                                  f"(out {now - out_since:.0f}s)")
                            poke = min(poke * 1.5, poke_max)  # slow escalation
                        except Exception as e:
                            print(f"[Park] laser I/O error: {e}")
            self.stop_event.wait(0.3)
        print("[Park] controller stopped")


class EventCollector(threading.Thread):
    """Drains the tagger, stamps each event with the current wn and sweep
    direction, records EVERYTHING, and fills the base histograms (ToF + the
    wn x ToF 2D histogram; the display derives the gated spectrum from the 2D
    histogram under the CURRENT gate, so gate moves re-gate all data).

    PERSISTENT: created once per app; rebind(state, recorder) per run,
    rebind(None, None) between runs."""

    def __init__(self, tagger: Tagger):
        super().__init__(daemon=True)
        self.tagger = tagger
        self.state = None
        self.recorder = None
        self.stop_event = threading.Event()
        self._rate_window = deque(maxlen=4000)  # gated event wall-times

    def rebind(self, state, recorder):
        self.state = state
        self.recorder = recorder
        self._rate_window.clear()

    def run(self):
        while not self.stop_event.is_set():
            state, recorder = self.state, self.recorder
            if state is None:
                # No active run: keep draining the tagger so its buffer never
                # backs up, but discard the packets.
                try:
                    self.tagger.get_data()
                except Exception:
                    pass
                self.stop_event.wait(0.2)
                continue
            try:
                data = self.tagger.get_data()
            except Exception as e:
                print(f"[Collector] tagger error: {e}")
                data = []
            now = time.time()
            if data:
                with state.lock:
                    wn = state.wn
                    sweep_dir = state.sweep_dir
                    g_lo, g_hi = state.gate
                    shift = state.tof_shift_s()
                    stream = state.stream
                    park_in_band = state.park_active if state.park_target is not None else None
                    # Park mode: LIVE counting only while inside the deadband.
                    # (Everything is still recorded to events.csv; wn is saved
                    # per event, so offline cuts can always be re-made.)
                    counting = (state.park_target is None) or state.park_active
                    stream_events = [] if stream is not None else None
                    for d in data:
                        bunch, channel, tof = d[0], d[2], d[-1]
                        if channel == -1:
                            continue  # trigger marker, not an event
                        if recorder is not None:
                            recorder.add_event(
                                [now, channel, tof, wn, sweep_dir, bunch])
                        if stream_events is not None:
                            stream_events.append((now, tof, wn, sweep_dir, park_in_band))
                        if not counting:
                            continue
                        state.total_events += 1
                        flight_tof = tof - shift
                        ti = np.searchsorted(state.tof_edges, flight_tof) - 1
                        if 0 <= ti < len(state.tof_hist):
                            state.tof_hist[ti] += 1
                        else:
                            ti = -1
                        # queue for retro wn assignment by WnPoller (same
                        # interpolated path as dwell); cap the backlog in case
                        # the wavemeter stops publishing entirely
                        if len(state.pending) > 5000:
                            state.pending.popleft()
                        state.pending.append((now, ti))
                        if g_lo <= tof <= g_hi:
                            state.gated_events += 1
                            self._rate_window.append(now)
                if stream is not None and stream_events:
                    for ev_t, ev_tof, ev_wn, ev_sd, ev_ib in stream_events:
                        try:
                            stream.add_event(
                                ev_t, ev_tof, wn=ev_wn, sweep_dir=ev_sd, park_in_band=ev_ib
                            )
                        except Exception:
                            pass
            # gated rate over the last 5 s
            cutoff = now - 5.0
            while self._rate_window and self._rate_window[0] < cutoff:
                self._rate_window.popleft()
            with state.lock:
                state.rate_trace.append((now, len(self._rate_window) / 5.0))
            self.stop_event.wait(0.05)


def load_grating_cfg() -> dict:
    """DEFAULTS overlaid with control_settings.grating and grating_epics from
    the main DAQ's settings.json, so both apps share one source of truth."""
    cfg = dict(DEFAULTS)
    cfg["grating_epics"] = dict(DEFAULTS["grating_epics"])
    try:
        with open(os.path.join(_REPO, "settings.json")) as f:
            raw = json.load(f)
        g = raw.get("control_settings", {}).get("grating", {})
        for k in ("wn_per_unit", "survey_wn_per_unit", "preferred_wn_dir", "reverse_leg_scale",
                  "wavechannel"):
            if k in g:
                cfg[k] = g[k]
        if "wavechannel" in g:
            cfg["wm_pv"] = f"LaserLab:wavenumber_{int(g['wavechannel'])}"
        ep = raw.get("grating_epics")
        if isinstance(ep, dict):
            cfg["grating_epics"].update(ep)
            if "lag_s" in ep:
                cfg["lag_s"] = float(ep["lag_s"])
    except Exception as e:
        print(f"[Config] settings.json not merged ({e}); using defaults")
    return cfg

"""Headless simulated Grating Ti:sa DAQ (zero Qt, zero TimeTagger dependency).

Provides:
  - SimGratingDAQ class (for WP2/WP3/WP4 offline unit and E2E tests)
  - CLI entrypoint: `python -m grating_daq.sim_daq --port ... --pv-prefix ... --ca-addr ...`

Speaks the exact same local HTTP API as grating_daq/api.py, writes real run
folders (events.csv, markers.csv, seconds.csv, spectrum.csv,
spectrum_lag_up.csv, spectrum_lag_down.csv, meta.json), and optionally
publishes all 27 GRATING:* status and stream PVs via grating_daq/epics_pub.py.
"""

from __future__ import annotations

import argparse
import math
import os
import signal
import tempfile
import threading
import time
from collections import deque
from typing import Any, Optional

import numpy as np

from grating_daq.api import (
    ALL_CONFIG_FIELDS,
    IDLE_ONLY,
    MAX_PARK_MOVE,
    MAX_SPAN,
    RELEASE_DELAY_MAX_MS,
    RELEASE_DELAY_MIN_MS,
    ApiError,
    _num,
    _parse_gate_pair,
    build_run_summary,
    format_marker_payload,
    gates_overlap,
    parse_opt_seq,
    resolve_run_dir,
    start_http_server,
    validate_gate_update,
)
from grating_daq.engine import RunRecorder, SharedState
from grating_daq.epics_pub import GratingEpicsPublisher
from grating_daq.stream import (
    DEFAULT_LAG_S,
    DEFAULT_RELEASE_DELAY_MS,
    AppSequenceCounters,
    RunStreamAggregator,
    read_seconds,
    tof_shift_s,
)

# Reference sulfur isotope line parameters (epics_spec.md & AGENT_GUIDE.md §4)
ISOTOPE_LINES: dict[str, dict[str, Any]] = {
    "32S": {
        "mu": 12625.182,
        "sigma": 0.072,
        "A": 68.0,
        "B": 6.0,
        "tof_center_us": 3.90,
        "tof_sigma_us": 0.14,
        "gate_us": (3.50, 4.30),
        "bg_gate_us": (10.0, 15.0),
        "ion_edge_v": 250.0,
        "ion_species_rate": 120.0,
        "ion_other_rate": 260.0,
    },
    "34S": {
        "mu": 12624.889,
        "sigma": 0.072,
        "A": 5.4,
        "B": 0.31,
        "tof_center_us": 4.65,
        "tof_sigma_us": 0.12,
        "gate_us": (4.30, 5.00),
        "bg_gate_us": (10.0, 15.0),
        "ion_edge_v": 250.0,
        "ion_species_rate": 30.0,
        "ion_other_rate": 110.0,
    },
    "36S": {
        "mu": 12624.609,
        "sigma": 0.062,
        "A": 0.032,
        "B": 0.0016,
        "tof_center_us": 5.32,
        "tof_sigma_us": 0.10,
        "gate_us": (5.00, 5.60),
        "bg_gate_us": (10.0, 15.0),
        "ion_edge_v": 150.0,
        "ion_species_rate": 6.0,
        "ion_other_rate": 82.0,
    },
}

# Field numeric limits & decimals matching the GUI spin boxes
_FIELD_SPECS: dict[str, tuple[float, float, int]] = {
    "wn_lo": (10000.0, 20000.0, 5),
    "wn_hi": (10000.0, 20000.0, 5),
    "bin": (0.001, 1.0, 4),
    "scan_minutes": (0.0, 24.0 * 60.0, 1),
    "scan_velocity": (0.0001, 0.002, 5),
    "park_target": (10000.0, 20000.0, 5),
    "deadband": (0.01, 0.1, 4),
}


class SimGratingDAQ:
    """Headless simulated Grating Ti:sa DAQ with HTTP API and EPICS publisher."""

    def __init__(
        self,
        port: Optional[int] = 0,
        token: Optional[str] = None,
        data_dir: Optional[str] = None,
        epics_enabled: bool = False,
        pv_prefix: str = "GRATING:",
        ca_addr: Optional[str] = None,
        ca_addr_exclusive: bool = True,
        time_scale: float = 1.0,
        isotope: str = "32S",
        lag_s: float = DEFAULT_LAG_S,
        u2_volts: float = 2000.0,
        release_delay_ms: float = DEFAULT_RELEASE_DELAY_MS,
        seed: int = 42,
    ):
        if isotope not in ISOTOPE_LINES:
            raise ValueError(f"Unknown isotope {isotope!r}; expected one of {sorted(ISOTOPE_LINES)}")
        self._req_port = port
        self.token = token
        self._owns_temp_dir = data_dir is None
        self.data_dir = data_dir if data_dir is not None else tempfile.mkdtemp(prefix="sim_grating_daq_")
        os.makedirs(self.data_dir, exist_ok=True)

        self.time_scale = max(0.1, float(time_scale))
        self.lag_s = float(lag_s)
        self._rng = np.random.default_rng(seed)

        iso = ISOTOPE_LINES[isotope]
        self._isotope = isotope
        self._u2_volts = float(u2_volts)
        self._rate_multiplier = 1.0
        self._wm_frozen = False
        self._wm_frozen_since: Optional[float] = None
        self._mode_hop_offset = 0.0
        self._grating_server_dropped = False
        self._owns_tagger = True

        # Mutable configuration fields (matching GUI widgets)
        self._lock = threading.RLock()
        self._fields_cfg: dict[str, Any] = {
            "mode": "survey",
            "wn_lo": 12624.70,
            "wn_hi": 12625.60,
            "bin": 0.01,
            "scan_minutes": 0.0,
            "scan_velocity": 0.001,
            "park_target": round(float(iso["mu"]), 2),
            "deadband": 0.03,
            "gate_us": list(iso["gate_us"]),
            "bg_gate_us": None,
            "release_delay_ms": float(release_delay_ms),
        }

        # Runtime state
        self._running = False
        self._run_mode: Optional[str] = None
        self._run_seconds: Optional[float] = None
        self._run_sim_start: float = 0.0
        self._status_text = "idle"
        self._last_stop_reason = ""
        self.last_run: Optional[dict[str, Any]] = None
        self.last_sec: Optional[dict[str, Any]] = None
        self.state: Optional[SharedState] = None
        self.recorder: Optional[RunRecorder] = None
        self.stream: Optional[RunStreamAggregator] = None
        self.stream_counters = AppSequenceCounters()

        # Simulation physics state
        self._sim_t = time.time()
        self._wn_true = float(iso["mu"])
        self._wn_meas = float(iso["mu"])
        self._wn_history: deque[tuple[float, float]] = deque(maxlen=5000)
        self._wn_history.append((self._sim_t, self._wn_true))
        self._last_wm_update_t = self._sim_t
        self._wm_update_period = 0.7
        self._sweep_dir = 1
        self._stick_strain = 0.0
        self._bunch_id = 0
        self._rate_window: deque[float] = deque(maxlen=20000)
        self._last_all_rate_hz = 0.0

        # EPICS publisher: the simulator never writes into the lab's live PV server (port 5066)
        if epics_enabled:
            if not ca_addr:
                raise ValueError("the simulator publishes only to an explicit ca_addr (e.g. 127.0.0.1:5069)")
            if str(ca_addr).strip().rsplit(':', 1)[-1] == '5066' or ':' not in str(ca_addr):
                raise ValueError(f"refusing to publish simulated GRATING:* PVs to {ca_addr}: give host:port, not 5066")
        hb_period = max(0.1, 1.0 / min(self.time_scale, 10.0))
        st_period = max(0.1, 1.0 / min(self.time_scale, 10.0))
        self.epics_pub = GratingEpicsPublisher(
            prefix=pv_prefix,
            ca_addr=ca_addr,
            enabled=epics_enabled,
            ca_addr_exclusive=ca_addr_exclusive,
            heartbeat_period_s=hb_period,
            status_period_s=st_period,
            wn_min_period_s=max(0.05, 0.5 / min(self.time_scale, 10.0)),
        )

        self.httpd = None
        self._stop_event = threading.Event()
        self._sim_thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------ properties
    @property
    def port(self) -> Optional[int]:
        if self.httpd is not None:
            return int(self.httpd.server_address[1])
        return self._req_port

    @property
    def base_url(self) -> Optional[str]:
        if self.httpd is None:
            return None
        return f"http://127.0.0.1:{self.port}"

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def run_dir(self) -> Optional[str]:
        with self._lock:
            return self.recorder.dir if (self._running and self.recorder is not None) else None

    @property
    def sec_seq(self) -> int:
        return self.stream_counters.sec_seq

    # ------------------------------------------------------------ lifecycle
    def start(self) -> "SimGratingDAQ":
        if self._req_port is not None and self.httpd is None:
            self.httpd = start_http_server(
                self, self._req_port, token=self.token, thread_name="sim-grating-api"
            )
        if self.epics_pub.enabled and not self.epics_pub.is_running:
            self.epics_pub.start()
            self._publish_epics_status(force=True)
        if self._sim_thread is None or not self._sim_thread.is_alive():
            self._stop_event.clear()
            self._sim_thread = threading.Thread(
                target=self._sim_loop, daemon=True, name="sim-grating-loop"
            )
            self._sim_thread.start()
        return self

    def stop(self) -> None:
        self.close()

    def close(self) -> None:
        self._stop_event.set()
        if self._sim_thread is not None:
            self._sim_thread.join(timeout=5.0)
            self._sim_thread = None
        with self._lock:
            if self._running:
                self._stop_run_locked(reason="shutdown")
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
        if self.epics_pub is not None:
            self.epics_pub.close()

    def __enter__(self) -> "SimGratingDAQ":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ------------------------------------------------------------ fault / physics hooks
    def set_isotope(self, isotope: str) -> None:
        if isotope not in ISOTOPE_LINES:
            raise ValueError(f"Unknown isotope {isotope!r}")
        with self._lock:
            self._isotope = isotope

    def set_u2(self, volts: float) -> None:
        with self._lock:
            self._u2_volts = max(0.0, float(volts))

    def set_rate_multiplier(self, mult: float) -> None:
        with self._lock:
            self._rate_multiplier = max(0.0, float(mult))

    def set_owns_tagger(self, owns: bool) -> None:
        with self._lock:
            self._owns_tagger = bool(owns)

    def freeze_wavemeter(self, frozen: bool = True) -> None:
        with self._lock:
            prev = self._wm_frozen
            self._wm_frozen = bool(frozen)
            if self._wm_frozen and not prev:
                self._wm_frozen_since = self._sim_t
                if self.state is not None:
                    with self.state.lock:
                        self.state.wm_stale = True
                        self.state.wm_stale_since = self._sim_t
                if self._running and self.recorder is not None:
                    self.recorder.add_marker("wavemeter_frozen", f"{self._sim_t:.1f}", wall_time=self._sim_t)
            elif not self._wm_frozen and prev:
                self._wm_frozen_since = None
                if self.state is not None:
                    with self.state.lock:
                        self.state.wm_stale = False
                        self.state.wm_stale_since = None
                if self._running and self.recorder is not None:
                    self.recorder.add_marker("wavemeter_recovered", f"{self._sim_t:.1f}", wall_time=self._sim_t)
            self._publish_epics_status(force=True)

    def mode_hop(self, delta_cm1: float = 6.5) -> None:
        with self._lock:
            self._mode_hop_offset += float(delta_cm1)
            self._wn_true += float(delta_cm1)
            self._wn_history.append((self._sim_t, self._wn_true))

    def clear_mode_hop(self) -> None:
        with self._lock:
            self._wn_true -= self._mode_hop_offset
            self._mode_hop_offset = 0.0
            self._wn_history.append((self._sim_t, self._wn_true))

    def drop_grating_server(self, dropped: bool = True) -> None:
        with self._lock:
            self._grating_server_dropped = bool(dropped)

    def get_all_event_rate(self) -> float:
        with self._lock:
            return float(self._last_all_rate_hz)

    # ------------------------------------------------------------ physics helpers
    def _ion_rates(self) -> tuple[float, float]:
        """Return (species_ion_rate_hz, other_mass_ion_rate_hz) for current u2_volts."""
        iso = ISOTOPE_LINES[self._isotope]
        edge = float(iso["ion_edge_v"])
        # Logistic turn-on as u2 falls below edge (0 at 2000 V, ~half at edge, ~full near 0 V)
        x = (edge - self._u2_volts) / 18.0
        if x < -40.0:
            frac = 0.0
        elif x > 40.0:
            frac = 1.0
        else:
            frac = 1.0 / (1.0 + math.exp(-x))
        return frac * float(iso["ion_species_rate"]), frac * float(iso["ion_other_rate"])

    def _lookup_lagged_wn(self, t_query: float) -> float:
        hist = self._wn_history
        if not hist:
            return self._wn_true
        if t_query <= hist[0][0]:
            return hist[0][1]
        if t_query >= hist[-1][0]:
            return hist[-1][1]
        # Scan backward from end (usually within last ~10 entries)
        for i in range(len(hist) - 1, 0, -1):
            t1, w1 = hist[i]
            t0, w0 = hist[i - 1]
            if t0 <= t_query <= t1:
                if t1 <= t0:
                    return w1
                frac = (t_query - t0) / (t1 - t0)
                return w0 + frac * (w1 - w0)
        return hist[-1][1]

    def _step_physics_locked(self, dt_sim: float) -> None:
        self._sim_t += dt_sim
        t_now = self._sim_t

        # 1. Advance laser true wavenumber
        if self._running and not self._grating_server_dropped and not self._wm_frozen:
            if self._run_mode == "survey":
                wn_lo = float(self._fields_cfg["wn_lo"]) + self._mode_hop_offset
                wn_hi = float(self._fields_cfg["wn_hi"]) + self._mode_hop_offset
                vel = max(float(self._fields_cfg["scan_velocity"]), 0.001)
                avg_speed = vel * 45.0  # ~0.045 cm^-1/s at 0.001 u/s (~20 s per 0.9 cm^-1 leg)
                # Stick-slip motion: creeps slowly while building strain, then slips cleanly
                creep = 0.25 * avg_speed * dt_sim
                self._stick_strain += 0.75 * avg_speed * dt_sim
                slip = 0.0
                if self._stick_strain >= 0.035:
                    slip = self._stick_strain * float(self._rng.uniform(0.8, 1.05))
                    self._stick_strain = max(0.0, self._stick_strain - slip)
                self._wn_true += self._sweep_dir * (creep + slip)
                if self._wn_true >= wn_hi:
                    self._wn_true = wn_hi
                    self._sweep_dir = -1
                    self._stick_strain = 0.0
                elif self._wn_true <= wn_lo:
                    self._wn_true = wn_lo
                    self._sweep_dir = +1
                    self._stick_strain = 0.0
            elif self._run_mode == "park":
                target = float(self._fields_cfg["park_target"]) + self._mode_hop_offset
                db = float(self._fields_cfg["deadband"])
                err = target - self._wn_true
                if abs(err) > 0.4 * db:
                    # Slew briskly toward target (~1.5 cm^-1/s so a 0.4 cm^-1 move takes ~0.3 s)
                    step = math.copysign(min(abs(err), 1.5 * dt_sim), err)
                    self._wn_true += step
                else:
                    # Gentle jitter inside deadband
                    self._wn_true = target + float(self._rng.normal(0.0, 0.12 * db))
                    self._wn_true = float(np.clip(self._wn_true, target - 0.5 * db, target + 0.5 * db))
                self._sweep_dir = 0

        self._wn_history.append((t_now, self._wn_true))

        # 2. Update wavemeter reading with lag_s (~0.7 s cadence unless frozen)
        wm_changed = False
        if not self._wm_frozen and (t_now - self._last_wm_update_t >= self._wm_update_period):
            lagged = self._lookup_lagged_wn(t_now - self.lag_s)
            new_wn = round(lagged + float(self._rng.normal(0.0, 0.0005)), 5)
            if new_wn == self._wn_meas:
                new_wn = round(new_wn + 0.00001, 5)
            self._wn_meas = new_wn
            self._last_wm_update_t = t_now
            wm_changed = True

        # 3. Compute expected event rates
        iso = ISOTOPE_LINES[self._isotope]
        mu = float(iso["mu"])
        sigma = float(iso["sigma"])
        A = float(iso["A"]) * self._rate_multiplier
        B = float(iso["B"]) * self._rate_multiplier
        r_res = A * math.exp(-0.5 * ((self._wn_true - mu) / sigma) ** 2)
        r_bg_species = B
        # Flat non-resonant background over 0..20 us (so bg_gate sees proportional counts)
        g_lo_us, g_hi_us = self._fields_cfg["gate_us"]
        gate_w_us = max(0.1, float(g_hi_us) - float(g_lo_us))
        # Flat density across 20 us matching B/gate_w_us, with a floor of 0.05/us * mult
        flat_density_per_us = max(B / gate_w_us, 0.05 * self._rate_multiplier)
        r_flat_all = flat_density_per_us * 20.0
        r_ion_sp, r_ion_other = self._ion_rates()
        self._last_all_rate_hz = r_res + r_flat_all + r_ion_sp + r_ion_other

        if not self._running or self.state is None or self.stream is None:
            return

        # 4. Update SharedState (live spectrum, park_active, park_live_s)
        st = self.state
        with st.lock:
            st.wn = self._wn_meas
            st.wm_stale = self._wm_frozen
            st.wm_stale_since = self._wm_frozen_since
            st.wm_period = self._wm_update_period
            st.sweep_dir = self._sweep_dir if self._run_mode == "survey" else 0
            if wm_changed:
                st.wn_change_t = t_now
                st.wn_trace.append((t_now, self._wn_meas))

            if self._run_mode == "park":
                st.park_target = float(self._fields_cfg["park_target"])
                st.park_deadband = float(self._fields_cfg["deadband"])
                if self._wm_frozen:
                    st.park_active = False
                else:
                    dev = abs(self._wn_meas - st.park_target)
                    st.park_active = dev <= (1.5 * st.park_deadband if st.park_active else st.park_deadband)
                if st.park_active:
                    st.park_live_s += dt_sim
                park_in_band: Optional[bool] = bool(st.park_active)
            else:
                st.park_target = None
                st.park_active = False
                park_in_band = None

            if not self._wm_frozen:
                bi = st.bin_of(self._wn_meas)
                if bi is not None:
                    st.dwell[bi] += dt_sim

            g_lo, g_hi = st.gate
            shift = st.tof_shift_s()
            counting = (st.park_target is None) or st.park_active

        # Feed wavemeter sample into stream aggregator
        self.stream.add_sample(
            t_now,
            self._wn_meas,
            sweep_dir=self._sweep_dir if self._run_mode == "survey" else 0,
            park_in_band=park_in_band,
            dt=dt_sim,
            wm_stale=self._wm_frozen,
        )

        # 5. Generate Poisson events for this tick
        n_res = int(self._rng.poisson(max(0.0, r_res * dt_sim)))
        n_flat = int(self._rng.poisson(max(0.0, r_flat_all * dt_sim)))
        n_ion_sp = int(self._rng.poisson(max(0.0, r_ion_sp * dt_sim)))
        n_ion_other = int(self._rng.poisson(max(0.0, r_ion_other * dt_sim)))

        tof_center_s = float(iso["tof_center_us"]) * 1e-6
        tof_sigma_s = float(iso["tof_sigma_us"]) * 1e-6
        tofs: list[float] = []
        if n_res + n_ion_sp > 0:
            vals = self._rng.normal(tof_center_s, tof_sigma_s, size=n_res + n_ion_sp)
            vals = np.clip(vals, 0.0, 19.99e-6) + shift
            tofs.extend(vals.tolist())
        if n_flat > 0:
            vals = self._rng.uniform(0.0, 20.0e-6, size=n_flat) + shift
            tofs.extend(vals.tolist())
        if n_ion_other > 0:
            vals = self._rng.uniform(1.5e-6, 12.0e-6, size=n_ion_other) + shift
            tofs.extend(vals.tolist())

        self._bunch_id += 1
        sdir = self._sweep_dir if self._run_mode == "survey" else 0
        if tofs:
            ev_times = t_now - dt_sim + self._rng.uniform(0.0, dt_sim, size=len(tofs))
            ev_times.sort()
            with st.lock:
                bi = st.bin_of(self._wn_meas)
                for ev_t, ev_tof in zip(ev_times.tolist(), tofs):
                    if self.recorder is not None:
                        self.recorder.add_event([ev_t, 1, ev_tof, self._wn_meas, sdir, self._bunch_id])
                    self.stream.add_event(
                        ev_t,
                        ev_tof,
                        wn=self._wn_meas,
                        sweep_dir=sdir,
                        park_in_band=park_in_band,
                    )
                    if not counting:
                        continue
                    st.total_events += 1
                    flight_tof = ev_tof - shift
                    ti = int(np.searchsorted(st.tof_edges, flight_tof) - 1)
                    if 0 <= ti < len(st.tof_hist):
                        st.tof_hist[ti] += 1
                    else:
                        ti = -1
                    if bi is not None:
                        st.counts[bi] += 1
                        if 0 <= ti < st.hist2d.shape[1]:
                            st.hist2d[bi, ti] += 1
                    if g_lo <= ev_tof <= g_hi:
                        st.gated_events += 1
                        self._rate_window.append(ev_t)

        # Update 5 s gated rate window
        cutoff = t_now - 5.0
        while self._rate_window and self._rate_window[0] < cutoff:
            self._rate_window.popleft()
        with st.lock:
            st.rate_trace.append((t_now, len(self._rate_window) / 5.0))

        # 6. Poll stream aggregator (emits seconds.csv, GRATING:sec, tof_hist, spectrum_up/down)
        self.stream.poll(now=t_now)

        # 7. Auto-stop if timed run finished
        if self._run_seconds is not None:
            if self._run_mode == "park":
                with st.lock:
                    elapsed = st.park_live_s
            else:
                elapsed = t_now - self._run_sim_start
            if elapsed >= self._run_seconds:
                self._stop_run_locked(reason="scan_time")

    def _sim_loop(self) -> None:
        dt_sim = 0.1
        while not self._stop_event.is_set():
            sleep_s = max(0.002, dt_sim / self.time_scale)
            with self._lock:
                self._step_physics_locked(dt_sim)
                self._publish_epics_status(force=False)
            self._stop_event.wait(sleep_s)

    # ------------------------------------------------------------ EPICS publishing
    def _publish_epics_status(self, force: bool = False) -> None:
        if not self.epics_pub.enabled:
            return
        with self._lock:
            running = self._running
            mode = self._run_mode if running and self._run_mode else "idle"
            run_id = os.path.basename(self.recorder.dir) if (running and self.recorder is not None) else ""
            bg = self._fields_cfg["bg_gate_us"]
            g = self._fields_cfg["gate_us"]
            snap: dict[str, Any] = {
                "running": 1 if running else 0,
                "mode": mode,
                "run_id": run_id,
                "last_stop_reason": self._last_stop_reason,
                "wn": float(self._wn_meas),
                "wm_stale": 1 if self._wm_frozen else 0,
                "sweep_dir": int(self._sweep_dir) if (running and self._run_mode == "survey") else 0,
                "wn_lo": float(self._fields_cfg["wn_lo"]),
                "wn_hi": float(self._fields_cfg["wn_hi"]),
                "scan_minutes": float(self._fields_cfg["scan_minutes"]),
                "park_target": float(self._fields_cfg["park_target"]),
                "deadband": float(self._fields_cfg["deadband"]),
                "park_in_band": 0,
                "park_live_s": 0.0,
                "gate_lo_us": float(g[0]),
                "gate_hi_us": float(g[1]),
                "bg_lo_us": float(bg[0]) if bg is not None else 0.0,
                "bg_hi_us": float(bg[1]) if bg is not None else 0.0,
                "gated_events": 0,
                "total_events": 0,
                "rate_5s": 0.0,
            }
            if self.state is not None:
                with self.state.lock:
                    rate = self.state.rate_trace[-1][1] if self.state.rate_trace else 0.0
                    snap.update(
                        {
                            "park_in_band": 1 if self.state.park_active else 0,
                            "park_live_s": float(self.state.park_live_s),
                            "gated_events": int(self.state.gated_events),
                            "total_events": int(self.state.total_events),
                            "rate_5s": float(rate),
                            "gate_lo_us": self.state.gate[0] * 1e6,
                            "gate_hi_us": self.state.gate[1] * 1e6,
                        }
                    )
        self.epics_pub.publish_status(snap, force=force)

    # ------------------------------------------------------------ API implementation
    def _fields_copy_locked(self) -> dict[str, Any]:
        c = dict(self._fields_cfg)
        c["gate_us"] = list(c["gate_us"])
        if c["bg_gate_us"] is not None:
            c["bg_gate_us"] = list(c["bg_gate_us"])
        return c

    def _apply_locked(self, body: dict[str, Any]) -> None:
        unknown = set(body) - ALL_CONFIG_FIELDS
        if unknown:
            raise ApiError(f"unknown field(s): {sorted(unknown)}", 400)
        if self._running and (set(body) & set(IDLE_ONLY)):
            raise ApiError(
                f"{sorted(set(body) & set(IDLE_ONLY))} can only change while idle (POST /stop first)",
                409,
            )

        new: dict[str, Any] = {}
        if "mode" in body:
            if body["mode"] not in ("survey", "park"):
                raise ApiError("mode must be 'survey' or 'park'", 400)
            new["mode"] = body["mode"]

        for key, (lo, hi, dec) in _FIELD_SPECS.items():
            if key in body:
                v = _num(body, key, lo, hi)
                if abs(round(v, dec) - v) > 1e-9:
                    raise ApiError(f"{key}={v} has more than {dec} decimals", 400)
                new[key] = v

        wn_lo = new.get("wn_lo", self._fields_cfg["wn_lo"])
        wn_hi = new.get("wn_hi", self._fields_cfg["wn_hi"])
        if ("wn_lo" in new or "wn_hi" in new) and not (0.0 < wn_hi - wn_lo <= MAX_SPAN):
            raise ApiError(f"need 0 < wn_hi - wn_lo <= {MAX_SPAN} (got {wn_hi - wn_lo:.4f})", 400)

        if "park_target" in new and self._running and self._run_mode == "park":
            if abs(new["park_target"] - self._fields_cfg["park_target"]) > MAX_PARK_MOVE:
                raise ApiError(f"park target move > {MAX_PARK_MOVE} cm^-1 in one call", 400)

        gate_us = tuple(self._fields_cfg["gate_us"])
        bg_gate_us = (
            tuple(self._fields_cfg["bg_gate_us"]) if self._fields_cfg["bg_gate_us"] is not None else None
        )
        release_delay_ms = float(self._fields_cfg["release_delay_ms"])
        gate_changed = False

        if "gate_us" in body:
            gate_us = _parse_gate_pair(body["gate_us"], "gate_us")
            gate_changed = True
        if "bg_gate_us" in body:
            if body["bg_gate_us"] is None:
                bg_gate_us = None
            else:
                bg_gate_us = _parse_gate_pair(body["bg_gate_us"], "bg_gate_us")
            gate_changed = True
        if "release_delay_ms" in body and body["release_delay_ms"] is not None:
            release_delay_ms = _num(body, "release_delay_ms", RELEASE_DELAY_MIN_MS, RELEASE_DELAY_MAX_MS)
            gate_changed = True

        if gate_changed and bg_gate_us is not None and gates_overlap(gate_us, bg_gate_us):
            raise ApiError(
                f"bg_gate_us {list(bg_gate_us)} overlaps species gate_us {list(gate_us)}", 400
            )

        # Commit validated fields
        self._fields_cfg.update(new)
        if gate_changed:
            self._fields_cfg["gate_us"] = list(gate_us)
            self._fields_cfg["bg_gate_us"] = list(bg_gate_us) if bg_gate_us is not None else None
            self._fields_cfg["release_delay_ms"] = release_delay_ms
            if self.state is not None:
                with self.state.lock:
                    self.state.gate = (gate_us[0] * 1e-6, gate_us[1] * 1e-6)
                    self.state.bg_gate = (
                        (bg_gate_us[0] * 1e-6, bg_gate_us[1] * 1e-6) if bg_gate_us is not None else None
                    )
                    self.state.release_delay_ms = release_delay_ms
            if self.stream is not None:
                self.stream.set_gates(
                    gate_s=(gate_us[0] * 1e-6, gate_us[1] * 1e-6),
                    bg_gate_s=(
                        (bg_gate_us[0] * 1e-6, bg_gate_us[1] * 1e-6) if bg_gate_us is not None else None
                    ),
                    clear_bg=(bg_gate_us is None),
                    release_delay_ms=release_delay_ms,
                )
            if self._running and self.recorder is not None:
                self.recorder.add_marker(
                    "gate",
                    f"gate=[{gate_us[0]:.3f},{gate_us[1]:.3f}] "
                    f"bg={list(bg_gate_us) if bg_gate_us else None} D={release_delay_ms:.4f}",
                    wall_time=self._sim_t,
                )

        if "park_target" in new and self._running and self._run_mode == "park":
            if self.state is not None:
                with self.state.lock:
                    self.state.park_target = float(new["park_target"])
            if self.recorder is not None:
                self.recorder.add_marker("park_target", float(new["park_target"]), wall_time=self._sim_t)

    def _start_run_locked(self) -> dict[str, Any]:
        if self._running:
            raise ApiError("already running (POST /stop first)", 409)
        if self._grating_server_dropped:
            raise ApiError("grating server unreachable (simulated drop)", 503)

        mode = str(self._fields_cfg["mode"])
        if mode == "park":
            t = float(self._fields_cfg["park_target"])
            wn_lo, wn_hi = t - 2.5, t + 2.5
            self._wn_true = t + self._mode_hop_offset
            self._wn_meas = self._wn_true
            self._sweep_dir = 0
        else:
            wn_lo = float(self._fields_cfg["wn_lo"])
            wn_hi = float(self._fields_cfg["wn_hi"])
            if wn_hi <= wn_lo:
                raise ApiError("wn high must exceed wn low", 400)
            self._wn_true = wn_lo + self._mode_hop_offset
            self._wn_meas = self._wn_true
            self._sweep_dir = 1

        self._wn_history.clear()
        self._wn_history.append((self._sim_t - self.lag_s - 0.1, self._wn_true))
        self._wn_history.append((self._sim_t, self._wn_true))
        self._last_wm_update_t = self._sim_t - self._wm_update_period
        self._rate_window.clear()

        minutes = float(self._fields_cfg["scan_minutes"])
        self._run_mode = mode
        self._run_seconds = minutes * 60.0 if minutes > 0.0 else None
        self._run_sim_start = self._sim_t

        g_lo_us, g_hi_us = self._fields_cfg["gate_us"]
        bg_us = self._fields_cfg["bg_gate_us"]
        release_delay_ms = float(self._fields_cfg["release_delay_ms"])
        bin_w = float(self._fields_cfg["bin"])

        params = {
            "mode": mode,
            "wn_lo": wn_lo,
            "wn_hi": wn_hi,
            "bin_width": bin_w,
            "scan_minutes": minutes,
            "scan_velocity": float(self._fields_cfg["scan_velocity"]),
            "park_target": float(self._fields_cfg["park_target"]),
            "park_deadband": float(self._fields_cfg["deadband"]),
            "gate_us": [g_lo_us, g_hi_us],
            "bg_gate_us": list(bg_us) if bg_us is not None else None,
            "release_delay_ms": release_delay_ms,
            "lag_s": self.lag_s,
        }

        self.state = SharedState(wn_lo, wn_hi, bin_w)
        self.state.start_time = self._sim_t
        self.state.wn = self._wn_meas
        self.state.wm_stale = self._wm_frozen
        self.state.wm_stale_since = self._wm_frozen_since
        self.state.gate = (g_lo_us * 1e-6, g_hi_us * 1e-6)
        self.state.bg_gate = (bg_us[0] * 1e-6, bg_us[1] * 1e-6) if bg_us is not None else None
        self.state.release_delay_ms = release_delay_ms
        if mode == "park":
            self.state.park_target = float(self._fields_cfg["park_target"])
            self.state.park_deadband = float(self._fields_cfg["deadband"])

        self.recorder = RunRecorder(mode, params, data_dir=self.data_dir)
        self.stream = RunStreamAggregator(
            mode=mode,
            run_dir=self.recorder.dir,
            wn_lo=wn_lo,
            wn_hi=wn_hi,
            gate_s=self.state.gate,
            bg_gate_s=self.state.bg_gate,
            release_delay_ms=release_delay_ms,
            lag_s=self.lag_s,
            bin_width=bin_w,
            counters=self.stream_counters,
            start_time=self._sim_t,
            on_sec=lambda arr, rec: (setattr(self, "last_sec", rec), self.epics_pub.publish_sec(arr)),
            on_tof_hist=self.epics_pub.publish_tof_hist,
            on_spectrum=self.epics_pub.publish_spectrum,
        )
        self.state.stream = self.stream
        self.recorder.stream = self.stream
        self._running = True
        self._status_text = f"RUNNING ({mode})"
        self._publish_epics_status(force=True)
        return {
            "ok": True,
            "run_dir": self.recorder.dir,
            "run_id": self.recorder.run_id,
            "fields": self._fields_copy_locked(),
        }

    def _stop_run_locked(self, reason: str = "api") -> dict[str, Any]:
        if not self._running:
            return {"ok": True, "note": "not running", "last_run": self.last_run}
        self._running = False
        self._last_stop_reason = str(reason)
        if self.stream is not None:
            self.stream.close(now=self._sim_t)
        if self.state is not None and self.recorder is not None:
            with self.state.lock:
                self.recorder.save_spectrum(
                    self.state.wn_centers,
                    self.state.dwell,
                    self.state.counts,
                    self.state.gated_spectrum(),
                )
                gate_us = [round(x * 1e6, 4) for x in self.state.gate]
                bg_us = (
                    [round(x * 1e6, 4) for x in self.state.bg_gate]
                    if self.state.bg_gate is not None
                    else None
                )
                extra = {
                    "stopped": time.strftime("%Y%m%d_%H%M%S"),
                    "stop_reason": reason,
                    "total_events": int(self.state.total_events),
                    "gated_events": int(self.state.gated_events),
                    "gate": list(self.state.gate),
                    "gate_us": gate_us,
                    "bg_gate_us": bg_us,
                    "release_delay_ms": float(self.state.release_delay_ms),
                    "lag_s": float(self.lag_s),
                    "park_live_s": float(self.state.park_live_s),
                }
            self.recorder.close(extra)
            self.last_run = dict(
                extra,
                run_dir=self.recorder.dir,
                run_id=self.recorder.run_id,
                mode=self._run_mode,
                reason=reason,
            )
        self._status_text = "stopped"
        self._publish_epics_status(force=True)
        return {"ok": True, "last_run": self.last_run}

    def _status_locked(self) -> dict[str, Any]:
        run_dir = self.recorder.dir if (self._running and self.recorder is not None) else None
        run_id = os.path.basename(run_dir) if run_dir else None
        bg = self._fields_cfg["bg_gate_us"]
        out: dict[str, Any] = {
            "running": self._running,
            "mode": self._run_mode if self._running else "idle",
            "fields": self._fields_copy_locked(),
            "status_text": self._status_text,
            "run_dir": run_dir,
            "run_id": run_id,
            "last_run": self.last_run,
            "wn": float(self._wn_meas) if np.isfinite(self._wn_meas) else None,
            "wm_stale": bool(self._wm_frozen),
            "wm_period_s": float(self._wm_update_period),
            "sweep_dir": int(self._sweep_dir) if (self._running and self._run_mode == "survey") else 0,
            "gate_us": list(self._fields_cfg["gate_us"]),
            "bg_gate_us": list(bg) if bg is not None else None,
            "release_delay_ms": float(self._fields_cfg["release_delay_ms"]),
            "sec_seq": int(self.stream_counters.sec_seq),
            "last_sec": dict(self.last_sec) if self.last_sec is not None else None,
            "owns_tagger": bool(self._owns_tagger),
            "t": self._sim_t,
        }
        st = self.state
        if st is not None:
            with st.lock:
                g0, g1 = st.gate
                shift = st.tof_shift_s()
                i0 = max(0, int(np.searchsorted(st.tof_edges, g0 - shift) - 1))
                i1 = min(len(st.tof_hist), int(np.searchsorted(st.tof_edges, g1 - shift)))
                rate = st.rate_trace[-1][1] if st.rate_trace else 0.0
                out.update(
                    {
                        "elapsed_s": float(self._sim_t - st.start_time),
                        "total_events": int(st.total_events),
                        "gated_events": int(st.gated_events),
                        "gated_current_gate": int(st.tof_hist[i0:i1].sum()),
                        "rate_5s": float(rate),
                        "park_target": st.park_target,
                        "park_deadband": float(st.park_deadband),
                        "park_in_band": bool(st.park_active),
                        "park_live_s": float(st.park_live_s),
                    }
                )
        return out

    def _default_run_id_locked(self) -> Optional[str]:
        if self.recorder is not None:
            return self.recorder.run_id
        if isinstance(self.last_run, dict) and self.last_run.get("run_id"):
            return str(self.last_run["run_id"])
        return None

    # ------------------------------------------------------------ HTTP dispatcher
    def handle(self, method: str, path: str, query: dict, body: dict) -> dict[str, Any]:
        with self._lock:
            if method == "GET" and path == "/status":
                return self._status_locked()
            if method == "GET" and path == "/spectrum":
                if self.state is None:
                    raise ApiError("no run yet", 404)
                with self.state.lock:
                    c, d = self.state.wn_centers.copy(), self.state.dwell.copy()
                    n, g = self.state.counts.copy(), self.state.gated_spectrum()
                v = d > 0
                return {
                    "wn": c[v].tolist(),
                    "dwell_s": d[v].tolist(),
                    "counts": n[v].tolist(),
                    "gated": g[v].tolist(),
                    "rate_hz": (g[v] / d[v]).tolist(),
                    "note": "live tags lag ~0.75 s; fit centers offline (analyze_survey.py)",
                }
            if method == "GET" and path == "/tof":
                if self.state is None:
                    raise ApiError("no run yet", 404)
                try:
                    bin_ns = float(query.get("bin_ns", ["50"])[0])
                    if not np.isfinite(bin_ns) or bin_ns <= 0:
                        raise ValueError("bin_ns must be > 0")
                except (TypeError, ValueError):
                    raise ApiError("bin_ns must be a positive number", 400)
                with self.state.lock:
                    e, h = self.state.tof_edges.copy(), self.state.tof_hist.copy()
                f = max(1, int(round(bin_ns * 1e-9 / (e[1] - e[0]))))
                nb = len(h) // f
                return {
                    "edges_us": (e[::f][: nb + 1] * 1e6).tolist(),
                    "counts": h[: nb * f].reshape(nb, f).sum(1).tolist(),
                }
            if method == "GET" and path == "/seconds":
                run_id = (query.get("run_id") or [None])[0] or self._default_run_id_locked()
                run_dir = resolve_run_dir(self.data_dir, run_id)
                from_seq = parse_opt_seq(query, "from_seq")
                to_seq = parse_opt_seq(query, "to_seq")
                if from_seq is not None and to_seq is not None and from_seq > to_seq:
                    raise ApiError("from_seq must be <= to_seq", 400)
                rows = read_seconds(run_dir, from_seq=from_seq, to_seq=to_seq)
                return {"ok": True, "run_id": os.path.basename(run_dir), "seconds": rows}
            if method == "GET" and path == "/run_summary":
                run_id = (query.get("run_id") or [None])[0] or self._default_run_id_locked()
                run_dir = resolve_run_dir(self.data_dir, run_id)
                return build_run_summary(run_dir)
            if method == "POST" and path == "/config":
                self._apply_locked(body)
                self._publish_epics_status()
                return {"ok": True, "fields": self._fields_copy_locked()}
            if method == "POST" and path == "/start":
                if self._running:
                    raise ApiError("already running (POST /stop first)", 409)
                if body:
                    self._apply_locked(body)
                return self._start_run_locked()
            if method == "POST" and path == "/stop":
                return self._stop_run_locked(reason="api")
            if method == "POST" and path == "/park_target":
                if "wn" not in body:
                    raise ApiError("need {'wn': value}", 400)
                if not self._running or self._run_mode != "park":
                    raise ApiError("park_target requires an active park run", 409)
                self._apply_locked({"park_target": body["wn"]})
                self._publish_epics_status()
                return {"ok": True, "fields": self._fields_copy_locked()}
            if method == "POST" and path == "/gate":
                gate_us, bg_gate_us, release_delay_ms = validate_gate_update(
                    body,
                    tuple(self._fields_cfg["gate_us"]),
                    tuple(self._fields_cfg["bg_gate_us"])
                    if self._fields_cfg["bg_gate_us"] is not None
                    else None,
                    float(self._fields_cfg["release_delay_ms"]),
                )
                self._apply_locked(
                    {
                        "gate_us": list(gate_us),
                        "bg_gate_us": list(bg_gate_us) if bg_gate_us is not None else None,
                        "release_delay_ms": release_delay_ms,
                    }
                )
                self._publish_epics_status()
                return {
                    "ok": True,
                    "fields": self._fields_copy_locked(),
                    "gate_us": list(gate_us),
                    "bg_gate_us": list(bg_gate_us) if bg_gate_us is not None else None,
                    "release_delay_ms": release_delay_ms,
                }
            if method == "POST" and path == "/marker":
                label, val_str = format_marker_payload(body)
                if not self._running or self.recorder is None:
                    raise ApiError("no run in progress", 409)
                self.recorder.add_marker(label, val_str, wall_time=self._sim_t)
                return {"ok": True, "label": label}
            raise ApiError(f"no route {method} {path}", 404)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Headless simulated Grating Ti:sa DAQ")
    ap.add_argument("--port", type=int, default=8721,
                    help="HTTP API port (0 = ephemeral; never 8720, the real DAQ's port)")
    ap.add_argument("--token", default=None, help="Optional X-Grating-Token auth token")
    ap.add_argument("--data-dir", default=None, help="Directory for run folders (default: temp dir)")
    ap.add_argument("--epics-publish", action="store_true", help="Enable GRATING:* EPICS publisher")
    ap.add_argument("--pv-prefix", default="GRATING:", help="EPICS PV prefix (default: GRATING:)")
    ap.add_argument("--ca-addr", default=None, help="EPICS CA server address (e.g. 127.0.0.1:5069)")
    ap.add_argument("--time-scale", type=float, default=1.0, help="Simulation time acceleration factor")
    ap.add_argument("--isotope", default="32S", choices=sorted(ISOTOPE_LINES), help="Active sulfur isotope")
    ap.add_argument("--lag-s", type=float, default=DEFAULT_LAG_S, help="Wavemeter lag in seconds")
    ap.add_argument("--u2", type=float, default=2000.0, help="Initial deflector u2 voltage (V)")
    ap.add_argument("--seed", type=int, default=42, help="RNG seed")
    args = ap.parse_args(argv)
    if args.port == 8720:
        ap.error("port 8720 belongs to the real grating DAQ; pick another (default 8721)")

    daq = SimGratingDAQ(
        port=args.port,
        token=args.token,
        data_dir=args.data_dir,
        epics_enabled=args.epics_publish,
        pv_prefix=args.pv_prefix,
        ca_addr=args.ca_addr,
        time_scale=args.time_scale,
        isotope=args.isotope,
        lag_s=args.lag_s,
        u2_volts=args.u2,
        seed=args.seed,
    )
    daq.start()
    print(
        f"[SimGratingDAQ] running at {daq.base_url} data_dir={daq.data_dir} "
        f"isotope={args.isotope} time_scale={args.time_scale} "
        f"epics={'on' if args.epics_publish else 'off'}",
        flush=True,
    )

    stop_flag = threading.Event()

    def _sig(_signum, _frame):
        stop_flag.set()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    try:
        while not stop_flag.is_set():
            stop_flag.wait(0.5)
    finally:
        daq.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

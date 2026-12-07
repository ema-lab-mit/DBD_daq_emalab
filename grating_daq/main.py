"""Grating-laser DAQ GUI.

Two modes, selected before starting a run:

  SURVEY  -- continuous back-and-forth glide between two wavenumbers; spectrum
             built as gated counts / dwell time per bin (bird's-eye view).
  PARK    -- deadband hold on one wavenumber for lifetime measurements; counts
             vs time + ToF histogram, with NRI-delay markers logged.

All events are recorded ungated to grating_daq/data/run_<stamp>_<mode>/;
the draggable ToF gate only selects what the live displays count.

Run from the repo root:  python grating_daq/main.py
Requires: grating server (laser lab, :8000), wavemeter IOC, EPICS_CA_ADDR_LIST.
"""

import os
import sys
import time

import numpy as np
from PyQt5 import QtCore, QtWidgets
import pyqtgraph as pg

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.abspath(os.path.join(_HERE, ".."))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from grating_daq.api import GratingApi
from grating_daq.engine import (DEFAULTS, EventCollector, ParkController,
                                RunRecorder, SharedState, SurveySweeper,
                                WnPoller, load_grating_cfg)
from grating_daq.epics_pub import GratingEpicsPublisher
from grating_daq.stream import (AppSequenceCounters, DEFAULT_RELEASE_DELAY_MS,
                                SPECTRUM_BIN_WIDTH, RunStreamAggregator)
from src.devices.laser import GratingDevice
from src.devices.tagger import Tagger

# Matplotlib-like styling (white canvas, dark axes, grids) while keeping
# pyqtgraph's fast redraws -- real matplotlib can't keep up with 0.5 s updates.
pg.setConfigOptions(antialias=True, background="w", foreground="k")

MPL_BLUE = (31, 119, 180)
MPL_ORANGE = (255, 127, 14)
MPL_GREEN = (44, 160, 44)
MPL_RED = (214, 39, 40)


def _style(plot, title):
    plot.setTitle(title, color="k", size="11pt")
    plot.showGrid(x=True, y=True, alpha=0.25)
    for ax in ("bottom", "left"):
        plot.getAxis(ax).setPen(pg.mkPen("k"))
        plot.getAxis(ax).setTextPen(pg.mkPen("k"))


class GratingDAQWindow(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Grating Ti:sa DAQ -- survey & park")
        self.resize(1400, 850)

        self.cfg = load_grating_cfg()
        self.data_dir = os.path.join(_HERE, "data")
        self.laser = None
        self.tagger = None
        self.state = None
        self.recorder = None
        self.threads = []      # per-run laser threads (sweeper / park)
        self.park = None
        # Persistent workers (pyepics CA contexts don't survive thread churn;
        # one poller/collector for the app's lifetime, rebound per run).
        self.wn_poller = None
        self.collector = None
        self.wn0 = None        # center wn for the relative-frequency axis
        self.last_run = None   # summary of the last finished run (also served by the API)
        self.bg_gate_us = None
        self.release_delay_ms = float(self.cfg.get("release_delay_ms", DEFAULT_RELEASE_DELAY_MS))
        self.stream_counters = AppSequenceCounters()
        self.stream = None
        self.last_sec = None
        self._last_stop_reason = ""
        self._suppress_gate_signal = False

        self._build_ui()

        # Optional non-blocking EPICS publisher (off by default via settings.json)
        self.epics_pub = GratingEpicsPublisher.from_cfg(self.cfg)
        self.epics_pub.start()

        # Local control API for agents (grating_daq/api.py, AGENT_GUIDE.md section 8).
        self.api = GratingApi(self)
        self.api.start()

        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self._refresh)
        self.timer.start(500)

    # ------------------------------------------------------------------ UI --
    def _build_ui(self):
        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        root = QtWidgets.QHBoxLayout(central)

        # ---- control panel ----
        panel = QtWidgets.QVBoxLayout()
        root.addLayout(panel, 0)

        self.mode_survey = QtWidgets.QRadioButton("Survey (continuous sweep)")
        self.mode_park = QtWidgets.QRadioButton("Park (hold on resonance)")
        self.mode_survey.setChecked(True)
        panel.addWidget(self.mode_survey)
        panel.addWidget(self.mode_park)

        form = QtWidgets.QFormLayout()
        panel.addLayout(form)

        def dspin(lo, hi, val, dec=5, step=0.01):
            s = QtWidgets.QDoubleSpinBox()
            s.setRange(lo, hi)
            s.setDecimals(dec)
            s.setSingleStep(step)
            s.setValue(val)
            return s

        self.in_wn_lo = dspin(10000, 20000, 12624.8)
        self.in_wn_hi = dspin(10000, 20000, 12625.6)
        self.in_bin = dspin(0.001, 1.0, 0.01, dec=4, step=0.005)
        self.in_minutes = dspin(0, 24 * 60, 0, dec=1, step=5)
        self.in_scan_vel = dspin(0.0001, 0.002, min(float(self.cfg["scan_velocity"]), 0.002),
                                 dec=5, step=0.0001)
        self.in_park = dspin(10000, 20000, 12625.20)
        self.in_deadband = dspin(0.01, 0.1, float(np.clip(self.cfg["park_deadband"], 0.01, 0.1)),
                                 dec=4, step=0.005)
        form.addRow("Survey wn low", self.in_wn_lo)
        form.addRow("Survey wn high", self.in_wn_hi)
        form.addRow("Spectrum bin (cm^-1)", self.in_bin)
        form.addRow("Scan time (min, 0=inf)", self.in_minutes)
        form.addRow("Scan velocity (units/s)", self.in_scan_vel)
        form.addRow("Park target wn", self.in_park)
        form.addRow("Park deadband (cm^-1)", self.in_deadband)

        self.chk_freq = QtWidgets.QCheckBox(
            "Spectrum x-axis: relative frequency (GHz, v0 = range center)")
        panel.addWidget(self.chk_freq)

        self.btn_start = QtWidgets.QPushButton("START")
        self.btn_stop = QtWidgets.QPushButton("STOP")
        self.btn_stop.setEnabled(False)
        panel.addWidget(self.btn_start)
        panel.addWidget(self.btn_stop)
        # lambdas: clicked() would pass checked=False into interactive / reason
        self.btn_start.clicked.connect(lambda: self.start_run(interactive=True))
        self.btn_stop.clicked.connect(lambda: self.stop_run(reason="user"))

        # Park-mode target retune + NRI marker
        panel.addSpacing(10)
        self.btn_retune = QtWidgets.QPushButton("Update park target")
        self.btn_retune.setEnabled(False)
        self.btn_retune.clicked.connect(self._update_park_target)
        panel.addWidget(self.btn_retune)

        nri_row = QtWidgets.QHBoxLayout()
        self.in_nri = QtWidgets.QLineEdit()
        self.in_nri.setPlaceholderText("NRI delay (any units)")
        self.btn_nri = QtWidgets.QPushButton("Log NRI marker")
        self.btn_nri.setEnabled(False)
        self.btn_nri.clicked.connect(self._log_nri)
        nri_row.addWidget(self.in_nri)
        nri_row.addWidget(self.btn_nri)
        panel.addLayout(nri_row)

        panel.addSpacing(10)
        self.lbl_status = QtWidgets.QLabel("idle")
        self.lbl_wn = QtWidgets.QLabel("wn: ---")
        self.lbl_events = QtWidgets.QLabel("events: 0 (gated 0)")
        self.lbl_rate = QtWidgets.QLabel("gated rate: 0.0 /s")
        self.lbl_gate = QtWidgets.QLabel("gate: ---")
        self.lbl_dir = QtWidgets.QLabel("sweep dir: ---")
        self.lbl_live = QtWidgets.QLabel("park live time: ---")
        self.lbl_folder = QtWidgets.QLabel("data: ---")
        self.lbl_folder.setWordWrap(True)
        self.lbl_wn.setWordWrap(True)
        for w in (self.lbl_status, self.lbl_wn, self.lbl_events, self.lbl_rate,
                  self.lbl_gate, self.lbl_dir, self.lbl_live, self.lbl_folder):
            panel.addWidget(w)
        panel.addStretch(1)

        # ---- plots ----
        grid = pg.GraphicsLayoutWidget()
        root.addWidget(grid, 1)

        self.p_tof = grid.addPlot()
        _style(self.p_tof, "ToF spectrum (all events) + gate")
        self.p_tof.setLabel("bottom", "ToF, card time", units="s")
        self._tof_label_d = None
        self.p_tof.setLabel("left", "counts")
        self.tof_curve = self.p_tof.plot(
            stepMode="center", pen=pg.mkPen(MPL_BLUE, width=1.2),
            fillLevel=0, brush=MPL_BLUE + (60,))
        self.gate_region = pg.LinearRegionItem(
            values=(2e-6, 8e-6), brush=(214, 39, 40, 25),
            pen=pg.mkPen(MPL_RED, width=1.5))
        self.p_tof.addItem(self.gate_region)
        # Background gate: shown, not draggable (set it through the API)
        self.bg_region = pg.LinearRegionItem(
            values=(0.0, 1e-6), movable=False, brush=(127, 127, 127, 35),
            pen=pg.mkPen((127, 127, 127), width=1, style=QtCore.Qt.DashLine))
        self.bg_region.setVisible(False)
        self.p_tof.addItem(self.bg_region)
        # Live re-gating while dragging; marker + EPICS status only when the drag ends
        self.gate_region.sigRegionChanged.connect(self._gate_moved)
        self.gate_region.sigRegionChangeFinished.connect(self._gate_move_finished)

        self.p_spec = grid.addPlot()
        _style(self.p_spec, "Wn spectrum: gated counts / dwell time")
        self.p_spec.setLabel("bottom", "wavenumber (cm^-1)")
        self.p_spec.setLabel("left", "rate", units="Hz")
        # Line + points on bin centers (matplotlib errorbar-plot style).
        self.spec_curve = self.p_spec.plot(
            pen=pg.mkPen(MPL_GREEN, width=1.2), symbol="o", symbolSize=5,
            symbolPen=pg.mkPen(MPL_GREEN), symbolBrush=MPL_GREEN)

        grid.nextRow()
        self.p_wn = grid.addPlot()
        _style(self.p_wn, "wavenumber vs time")
        self.p_wn.setLabel("bottom", "t", units="s")
        self.p_wn.setLabel("left", "wn (cm^-1)")
        self.wn_curve = self.p_wn.plot(pen=pg.mkPen(MPL_ORANGE, width=1.3))

        self.p_rate = grid.addPlot()
        _style(self.p_rate, "gated rate vs time (lifetime view)")
        self.p_rate.setLabel("bottom", "t", units="s")
        self.p_rate.setLabel("left", "rate", units="Hz")
        self.rate_curve = self.p_rate.plot(pen=pg.mkPen(MPL_BLUE, width=1.3))

    # ----------------------------------------------------------- run control
    def start_run(self, interactive=True):
        """START. Returns None on success, else an error string (shown in a dialog only if interactive,
        so an API call never blocks the GUI thread on a modal box)."""
        if self.threads:
            return "already running"

        def fail(title, msg):
            if interactive:
                QtWidgets.QMessageBox.warning(self, title, msg)
            return msg

        mode = "survey" if self.mode_survey.isChecked() else "park"
        wn_lo, wn_hi = self.in_wn_lo.value(), self.in_wn_hi.value()
        if mode == "park":
            t = self.in_park.value()
            wn_lo, wn_hi = t - 2.5, t + 2.5  # expanded +/-2.5 cm^-1 window keeps off-resonance moves in-record
        if wn_hi <= wn_lo:
            return fail("Range", "wn high must exceed wn low")

        self.cfg["park_deadband"] = self.in_deadband.value()
        self.cfg["scan_velocity"] = self.in_scan_vel.value()
        minutes = self.in_minutes.value()
        self.run_mode = mode
        # Timed runs: survey counts wall time; park counts LIVE time (seconds
        # actually spent inside the deadband). 0 = run until stopped.
        self.run_seconds = minutes * 60.0 if minutes > 0 else None
        self.run_wall_start = time.time()
        self.run_params = {"wn_lo": wn_lo, "wn_hi": wn_hi, "scan_minutes": minutes,
                           "deadband": self.in_deadband.value()}
        lag_s = float(self.cfg.get("lag_s", 0.75))
        params = dict(self.cfg)
        params.update({"mode": mode, "wn_lo": wn_lo, "wn_hi": wn_hi,
                       "bin_width": self.in_bin.value(),
                       "scan_minutes": minutes,
                       "park_target": self.in_park.value(),
                       "release_delay_ms": self.release_delay_ms,
                       "bg_gate_us": list(self.bg_gate_us) if self.bg_gate_us is not None else None,
                       "lag_s": lag_s})

        try:
            if self.laser is None:
                self.laser = GratingDevice(
                    "Grating", initialization_params={"axis": 1})
            if self.tagger is None:
                self.tagger = Tagger(index=0)
                self.tagger.start_reading()
        except Exception as e:
            return fail("Hardware", f"hardware init failed: {e}")

        self.state = SharedState(wn_lo, wn_hi, self.in_bin.value())
        self.wn0 = 0.5 * (wn_lo + wn_hi)
        g = self.gate_region.getRegion()
        self.state.gate = (min(g), max(g))
        self.state.bg_gate = (
            (self.bg_gate_us[0] * 1e-6, self.bg_gate_us[1] * 1e-6)
            if self.bg_gate_us is not None else None
        )
        self.state.release_delay_ms = self.release_delay_ms
        self.recorder = RunRecorder(mode, params, data_dir=self.data_dir)
        self.stream = RunStreamAggregator(
            mode=mode,
            run_dir=self.recorder.dir,
            wn_lo=wn_lo,
            wn_hi=wn_hi,
            gate_s=self.state.gate,
            bg_gate_s=self.state.bg_gate,
            release_delay_ms=self.release_delay_ms,
            lag_s=lag_s,
            bin_width=SPECTRUM_BIN_WIDTH,
            counters=self.stream_counters,
            start_time=self.run_wall_start,
            on_sec=lambda arr, rec: (setattr(self, "last_sec", rec), self.epics_pub.publish_sec(arr)),
            on_tof_hist=self.epics_pub.publish_tof_hist,
            on_spectrum=self.epics_pub.publish_spectrum,
        )
        self.state.stream = self.stream
        self.recorder.stream = self.stream

        # Persistent workers: start once, rebind to this run.
        if self.wn_poller is None:
            self.wn_poller = WnPoller(self.cfg)
            self.wn_poller.start()
        if self.collector is None:
            self.collector = EventCollector(self.tagger)
            self.collector.start()
        self.wn_poller.set_state(self.state)
        self.collector.rebind(self.state, self.recorder)

        self.threads = []
        if mode == "survey":
            self.threads.append(
                SurveySweeper(self.laser, self.state, self.cfg, wn_lo, wn_hi))
            self.park = None
        else:
            self.park = ParkController(self.laser, self.state, self.cfg,
                                       self.in_park.value())
            self.threads.append(self.park)
        for t in self.threads:
            t.start()

        self.lbl_status.setText(f"RUNNING ({mode})")
        self.lbl_folder.setText(f"data: {self.recorder.dir}")
        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.btn_retune.setEnabled(mode == "park")
        self.btn_nri.setEnabled(True)
        self._publish_epics_status(force=True)
        return None

    def stop_run(self, reason="user"):
        # Unbind the persistent workers first so nothing writes mid-teardown.
        if self.collector is not None:
            self.collector.rebind(None, None)
        if self.wn_poller is not None:
            self.wn_poller.set_state(None)
        for t in self.threads:
            t.stop_event.set()
        for t in self.threads:
            t.join(timeout=5)
        self.threads = []
        self._last_stop_reason = str(reason)
        if self.stream is not None:
            try:
                self.stream.close()
            except Exception as e:
                print(f"[Stream] close failed: {e}")
        if self.state is not None and self.recorder is not None:
            with self.state.lock:
                self.recorder.save_spectrum(
                    self.state.wn_centers, self.state.dwell,
                    self.state.counts, self.state.gated_spectrum())
                gate_us = [round(x * 1e6, 4) for x in self.state.gate]
                bg_us = (
                    [round(x * 1e6, 4) for x in self.state.bg_gate]
                    if self.state.bg_gate is not None else None
                )
                extra = {"stopped": time.strftime("%Y%m%d_%H%M%S"),
                         "stop_reason": reason,
                         "total_events": int(self.state.total_events),
                         "gated_events": int(self.state.gated_events),
                         "gate": list(self.state.gate),
                         "gate_us": gate_us,
                         "bg_gate_us": bg_us,
                         "release_delay_ms": float(self.state.release_delay_ms),
                         "lag_s": float(self.cfg.get("lag_s", 0.75)),
                         "park_live_s": float(self.state.park_live_s)}
            self.recorder.close(extra)
            self.last_run = dict(extra, run_dir=self.recorder.dir,
                                 run_id=os.path.basename(self.recorder.dir),
                                 mode=getattr(self, "run_mode", None),
                                 reason=reason)
        self.lbl_status.setText("stopped")
        self.btn_start.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.btn_retune.setEnabled(False)
        self.btn_nri.setEnabled(False)
        self.park = None
        self._publish_epics_status(force=True)

    def _update_park_target(self):
        if self.park is not None:
            self.park.set_target(self.in_park.value())
            if self.recorder:
                self.recorder.add_marker("park_target", self.in_park.value())

    def _log_nri(self):
        if self.recorder is not None and self.in_nri.text().strip():
            self.recorder.add_marker("nri_delay", self.in_nri.text().strip())
            self.lbl_status.setText(
                f"RUNNING -- NRI marker '{self.in_nri.text().strip()}' logged")

    def set_gates(self, gate_us, bg_gate_us=None, release_delay_ms=None, log_marker=True):
        """Update species gate, optional background gate, and optional release_delay_ms."""
        g0, g1 = float(gate_us[0]), float(gate_us[1])
        self.bg_gate_us = (
            (float(bg_gate_us[0]), float(bg_gate_us[1])) if bg_gate_us is not None else None
        )
        if release_delay_ms is not None:
            self.release_delay_ms = float(release_delay_ms)
        self._suppress_gate_signal = True
        try:
            self.gate_region.setRegion((g0 * 1e-6, g1 * 1e-6))
        finally:
            self._suppress_gate_signal = False
        if self.state is not None:
            with self.state.lock:
                self.state.gate = (g0 * 1e-6, g1 * 1e-6)
                self.state.bg_gate = (
                    (self.bg_gate_us[0] * 1e-6, self.bg_gate_us[1] * 1e-6)
                    if self.bg_gate_us is not None else None
                )
                self.state.release_delay_ms = self.release_delay_ms
        if self.stream is not None:
            self.stream.set_gates(
                gate_s=(g0 * 1e-6, g1 * 1e-6),
                bg_gate_s=(
                    (self.bg_gate_us[0] * 1e-6, self.bg_gate_us[1] * 1e-6)
                    if self.bg_gate_us is not None else None
                ),
                clear_bg=(self.bg_gate_us is None),
                release_delay_ms=self.release_delay_ms,
            )
        self._show_bg_gate()
        if log_marker and self.recorder is not None and self.threads:
            self._add_marker_safe(
                "gate",
                f"gate=[{g0:.3f},{g1:.3f}] bg={list(self.bg_gate_us) if self.bg_gate_us else None} "
                f"D={self.release_delay_ms:.4f}",
            )
        self._publish_epics_status()

    def _show_bg_gate(self):
        if self.bg_gate_us is None:
            self.bg_region.setVisible(False)
            return
        self.bg_region.setRegion((self.bg_gate_us[0] * 1e-6, self.bg_gate_us[1] * 1e-6))
        self.bg_region.setVisible(True)

    def _add_marker_safe(self, label, value):
        """markers.csv may be open in Excel (PermissionError): never let that abort the GUI."""
        try:
            self.recorder.add_marker(label, value)
        except Exception as e:
            print(f"[Marker] could not write {label!r}: {e}")

    def _gate_moved(self):
        if self._suppress_gate_signal:
            return
        if self.state is not None:
            g = self.gate_region.getRegion()
            g_lo, g_hi = min(g), max(g)
            with self.state.lock:
                self.state.gate = (g_lo, g_hi)
            if self.stream is not None:
                self.stream.set_gates(gate_s=(g_lo, g_hi))

    def _gate_move_finished(self):
        if self._suppress_gate_signal:
            return
        if self.state is not None:
            g = self.gate_region.getRegion()
            g_lo, g_hi = min(g), max(g)
            if self.recorder is not None and self.threads:
                self._add_marker_safe("gate", f"gate=[{g_lo*1e6:.3f},{g_hi*1e6:.3f}] D={self.release_delay_ms:.4f}")
            self._publish_epics_status()

    def _publish_epics_status(self, force=False):
        if self.epics_pub is None or not self.epics_pub.enabled:
            return
        running = bool(self.threads)
        mode = getattr(self, "run_mode", "idle") if running else "idle"
        run_id = os.path.basename(self.recorder.dir) if (running and self.recorder is not None) else ""
        g = sorted(self.gate_region.getRegion())
        snap = {
            "running": 1 if running else 0,
            "mode": mode,
            "run_id": run_id,
            "last_stop_reason": self._last_stop_reason,
            "wn_lo": self.in_wn_lo.value(),
            "wn_hi": self.in_wn_hi.value(),
            "scan_minutes": self.in_minutes.value(),
            "park_target": self.in_park.value(),
            "deadband": self.in_deadband.value(),
            "gate_lo_us": g[0] * 1e6,
            "gate_hi_us": g[1] * 1e6,
            "bg_lo_us": self.bg_gate_us[0] if self.bg_gate_us is not None else 0.0,
            "bg_hi_us": self.bg_gate_us[1] if self.bg_gate_us is not None else 0.0,
        }
        if running and getattr(self, "run_params", None):
            snap.update(self.run_params)        # the values in force, not the (idle-only) spin boxes
        if self.state is not None:
            with self.state.lock:
                rate = self.state.rate_trace[-1][1] if self.state.rate_trace else 0.0
                snap.update({
                    "wn": float(self.state.wn),
                    "wm_stale": 1 if self.state.wm_stale else 0,
                    "sweep_dir": int(self.state.sweep_dir),
                    "park_in_band": 1 if self.state.park_active else 0,
                    "park_live_s": float(self.state.park_live_s),
                    "gated_events": int(self.state.gated_events),
                    "total_events": int(self.state.total_events),
                    "rate_5s": float(rate),
                    "gate_lo_us": self.state.gate[0] * 1e6,
                    "gate_hi_us": self.state.gate[1] * 1e6,
                })
                if running and self.state.park_target is not None:
                    snap["park_target"] = float(self.state.park_target)
                    snap["deadband"] = float(self.state.park_deadband)
        self.epics_pub.publish_status(snap, force=force)

    # -------------------------------------------------------------- display
    def _refresh(self):
        if self.stream is not None and self.threads:
            try:
                self.stream.poll()
            except Exception as e:
                print(f"[Stream] poll error: {e}")
        self._publish_epics_status()
        if self.state is None:
            return
        # Timed run: survey stops on wall time; park stops on LIVE (in-deadband)
        # time, so a run that drifted out for a while still gets its full
        # measurement time.
        if self.threads and getattr(self, "run_seconds", None):
            if self.run_mode == "park":
                with self.state.lock:
                    elapsed = self.state.park_live_s
            else:
                elapsed = time.time() - self.run_wall_start
            if elapsed >= self.run_seconds:
                print("[GUI] scan time reached -> stopping run")
                self.stop_run(reason="scan_time")
                self.lbl_status.setText("stopped (scan time reached)")
        with self.state.lock:
            tof_edges = self.state.tof_edges.copy()
            tof_hist = self.state.tof_hist.copy()
            wn_centers = self.state.wn_centers.copy()
            dwell = self.state.dwell.copy()
            # Re-derived from the 2D histogram under the CURRENT gate: moving
            # the gate re-gates everything collected so far.
            gated = self.state.gated_spectrum()
            wn_trace = list(self.state.wn_trace)
            rate_trace = list(self.state.rate_trace)
            wn = self.state.wn
            total = self.state.total_events
            gtot = self.state.gated_events
            gate = self.state.gate
            tof_shift = self.state.tof_shift_s()
            rel_d = float(self.state.release_delay_ms)
            sweep_dir = self.state.sweep_dir
            t0 = self.state.start_time
            park_target = self.state.park_target
            park_active = self.state.park_active
            park_live = self.state.park_live_s
            wm_stale = self.state.wm_stale
            wm_stale_since = self.state.wm_stale_since

        # ToF display: rebin the fine base histogram so ~100 bins span the
        # current gate (finer gate -> finer ToF display).
        base_bw = tof_edges[1] - tof_edges[0]
        factor = int(max(1, min(len(tof_hist), round(((gate[1] - gate[0]) / 100.0) / base_bw))))
        nb = len(tof_hist) // factor
        disp_hist = tof_hist[:nb * factor].reshape(nb, factor).sum(axis=1)
        # The histogram is kept in flight time; the gates are raw card time. Draw the ToF in card
        # time (flight time + (D - 18.0102 ms)) so the gate region sits on the peak it selects.
        disp_edges = tof_edges[::factor][:nb + 1] + tof_shift
        self.tof_curve.setData(disp_edges, disp_hist)
        if self._tof_label_d != rel_d:
            self._tof_label_d = rel_d
            self.p_tof.setLabel("bottom", f"ToF, card time (D = {rel_d:.4f} ms)", units="s")

        with np.errstate(divide="ignore", invalid="ignore"):
            rate = np.where(dwell > 0, gated / np.maximum(dwell, 1e-9), 0.0)
        # Only draw bins the laser has actually visited (dwell > 0) so the
        # line/point spectrum isn't dragged to zero by untouched bins.
        vis = dwell > 0
        if self.chk_freq.isChecked() and self.wn0 is not None:
            xs = (wn_centers - self.wn0) * 29.9792458  # cm^-1 -> GHz
            self.p_spec.setLabel(
                "bottom", f"rel. frequency (GHz, v0 = {self.wn0:.4f} cm^-1)")
        else:
            xs = wn_centers
            self.p_spec.setLabel("bottom", "wavenumber (cm^-1)")
        self.spec_curve.setData(xs[vis], rate[vis])

        if wn_trace:
            ts, ws = zip(*wn_trace)
            ts = np.asarray(ts) - t0
            ws = np.asarray(ws)
            ok = np.isfinite(ws)
            self.wn_curve.setData(ts[ok], ws[ok])
        if rate_trace:
            ts, rs = zip(*rate_trace)
            self.rate_curve.setData(np.asarray(ts) - t0, np.asarray(rs))

        self.lbl_wn.setText(f"wn: {wn:.5f}" if np.isfinite(wn) else "wn: ---")
        # 2026-11-18: frozen-wavemeter warning (+ markers.csv entries)
        if wm_stale:
            self.lbl_wn.setText(
                f"wn: {wn:.5f}  -- WAVEMETER FROZEN {time.time() - (wm_stale_since or time.time()):.0f} s: "
                f"laser held, spectrum paused (check the WLM on the laser-lab PC)")
            self.lbl_wn.setStyleSheet("color: white; background: #c0392b; font-weight: bold")
        else:
            self.lbl_wn.setStyleSheet("")
        if wm_stale != getattr(self, "_wm_stale_prev", False) and self.recorder is not None:
            self.recorder.add_marker("wavemeter_frozen" if wm_stale else "wavemeter_recovered",
                                     f"{wm_stale_since if wm_stale else time.time():.1f}")
        self._wm_stale_prev = wm_stale
        self.lbl_events.setText(f"events: {total} (gated {gtot})")
        if rate_trace:
            self.lbl_rate.setText(f"gated rate: {rate_trace[-1][1]:.1f} /s")
        self.lbl_gate.setText(f"gate: {gate[0]*1e6:.2f} -- {gate[1]*1e6:.2f} us")
        self.lbl_dir.setText({1: "sweep dir: up", -1: "sweep dir: down",
                              0: "sweep dir: parked"}.get(sweep_dir, "---"))
        if park_target is not None:
            self.lbl_live.setText(
                f"park live time: {park_live:.1f} s "
                f"({'IN deadband' if park_active else 'OUT -- not counting'})")
        else:
            self.lbl_live.setText("park live time: --- (survey)")

    def closeEvent(self, event):
        self.api.close()
        if self.threads:
            self.stop_run()
        if self.epics_pub is not None:
            try:
                self._publish_epics_status(force=True)   # running=0 goes out before the publisher drains
            except Exception:
                pass
            self.epics_pub.close()
        for worker in (self.wn_poller, self.collector):
            if worker is not None:
                worker.stop_event.set()
        if self.tagger is not None:
            try:
                self.tagger.stop()
            except Exception:
                pass
        event.accept()


if __name__ == "__main__":
    app = QtWidgets.QApplication(sys.argv)
    win = GratingDAQWindow()
    win.show()
    sys.exit(app.exec_())

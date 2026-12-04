"""Local HTTP control API for the grating DAQ GUI (2026-12-04).

Lets an agent drive the same window an operator uses: every command runs on the Qt thread and changes the
visible widgets, so the GUI always shows what the agent set, and the operator can still click STOP.

Listens on 127.0.0.1:GRATING_API_PORT (default 8720; 0 disables). If GRATING_API_TOKEN is set, every request
needs the header  X-Grating-Token: <token>.  JSON in, JSON out.

  GET  /status                 run state, fields, gate, wn, counters (see AGENT_GUIDE.md section 8)
  GET  /spectrum               live spectrum of the current run (visited bins only)
  GET  /tof?bin_ns=50          ToF histogram of the current run (counted events)
  POST /config   {fields}      set fields while idle (park_target / gate_us also while running)
  POST /start    {fields}      optional fields, then START; returns run_dir
  POST /stop                   STOP (saves spectrum.csv + meta.json)
  POST /park_target {"wn": x}  move the park target of a running park run (= "Update park target")
  POST /gate     {"lo_us": a, "hi_us": b}
  POST /marker   {"label": "note"|"nri_delay", "value": "..."}

Fields: mode ("survey"|"park"), wn_lo, wn_hi, bin, scan_minutes, scan_velocity, park_target, deadband,
gate_us [lo, hi].
"""

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import numpy as np
from PyQt5 import QtCore

DEFAULT_PORT = 8720
MAX_SPAN = 6.0          # cm^-1: widest survey allowed (the broad 32S survey is 3.8)
MAX_PARK_MOVE = 2.5     # cm^-1: largest park-target change in one call
IDLE_ONLY = ("mode", "wn_lo", "wn_hi", "bin", "scan_minutes", "scan_velocity", "deadband")


class ApiError(Exception):
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.code = code


class _Bridge(QtCore.QObject):
    """runs callables on the Qt (GUI) thread and hands the result back to the HTTP thread"""
    call = QtCore.pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.call.connect(self._run, QtCore.Qt.QueuedConnection)

    def _run(self, job):
        job()

    def invoke(self, fn, timeout=20.0):
        done, box = threading.Event(), {}

        def job():
            try:
                box["r"] = fn()
            except Exception as e:            # ApiError or anything else, re-raised in the HTTP thread
                box["e"] = e
            finally:
                done.set()
        self.call.emit(job)
        if not done.wait(timeout):
            raise ApiError("GUI thread did not answer (busy or a dialog is open)", 503)
        if "e" in box:
            raise box["e"]
        return box.get("r")


def _num(body, key, lo, hi):
    try:
        v = float(body[key])
    except (TypeError, ValueError):
        raise ApiError(f"{key} must be a number")
    if not (lo <= v <= hi) or not np.isfinite(v):
        raise ApiError(f"{key}={v} outside [{lo}, {hi}]")
    return v


class GratingApi:
    def __init__(self, win, port=None, token=None):
        self.win = win
        self.port = int(os.environ.get("GRATING_API_PORT", DEFAULT_PORT) if port is None else port)
        self.token = os.environ.get("GRATING_API_TOKEN") if token is None else token
        self.bridge = _Bridge()
        self.httpd = None

    # ------------------------------------------------------------ GUI-thread side
    def _running(self):
        return bool(self.win.threads)

    def _fields(self):
        w = self.win
        return {"mode": "survey" if w.mode_survey.isChecked() else "park",
                "wn_lo": w.in_wn_lo.value(), "wn_hi": w.in_wn_hi.value(), "bin": w.in_bin.value(),
                "scan_minutes": w.in_minutes.value(), "scan_velocity": w.in_scan_vel.value(),
                "park_target": w.in_park.value(), "deadband": w.in_deadband.value(),
                "gate_us": [round(x * 1e6, 4) for x in sorted(w.gate_region.getRegion())]}

    def _apply(self, body):
        """validate everything first, then set the widgets (all or nothing)"""
        w, running = self.win, self._running()
        unknown = set(body) - set(IDLE_ONLY) - {"park_target", "gate_us"}
        if unknown:
            raise ApiError(f"unknown field(s): {sorted(unknown)}")
        if running and set(body) & set(IDLE_ONLY):
            raise ApiError(f"{sorted(set(body) & set(IDLE_ONLY))} can only change while idle (POST /stop first)",
                           409)
        new = {}
        if "mode" in body:
            if body["mode"] not in ("survey", "park"):
                raise ApiError("mode must be 'survey' or 'park'")
            new["mode"] = body["mode"]
        for key, spin in (("wn_lo", w.in_wn_lo), ("wn_hi", w.in_wn_hi), ("bin", w.in_bin),
                          ("scan_minutes", w.in_minutes), ("scan_velocity", w.in_scan_vel),
                          ("park_target", w.in_park), ("deadband", w.in_deadband)):
            if key in body:
                v = _num(body, key, spin.minimum(), spin.maximum())
                if abs(round(v, spin.decimals()) - v) > 1e-9:      # the spin box would round it silently
                    raise ApiError(f"{key}={v} has more than {spin.decimals()} decimals")
                new[key] = v
        lo, hi = new.get("wn_lo", w.in_wn_lo.value()), new.get("wn_hi", w.in_wn_hi.value())
        if ("wn_lo" in new or "wn_hi" in new) and not (0 < hi - lo <= MAX_SPAN):
            raise ApiError(f"need 0 < wn_hi - wn_lo <= {MAX_SPAN} (got {hi - lo:.4f})")
        if "park_target" in new and running and w.park is not None:
            if abs(new["park_target"] - w.in_park.value()) > MAX_PARK_MOVE:
                raise ApiError(f"park target move > {MAX_PARK_MOVE} cm^-1 in one call")
        gate = None
        if "gate_us" in body:
            try:
                g0, g1 = (float(x) for x in body["gate_us"])
            except (TypeError, ValueError):
                raise ApiError("gate_us must be [lo_us, hi_us]")
            if not (0.0 <= g0 < g1 <= 20.0):
                raise ApiError("gate_us needs 0 <= lo < hi <= 20")
            gate = (g0 * 1e-6, g1 * 1e-6)
        # set
        if "mode" in new:
            (w.mode_survey if new["mode"] == "survey" else w.mode_park).setChecked(True)
        for key, spin in (("wn_lo", w.in_wn_lo), ("wn_hi", w.in_wn_hi), ("bin", w.in_bin),
                          ("scan_minutes", w.in_minutes), ("scan_velocity", w.in_scan_vel),
                          ("deadband", w.in_deadband), ("park_target", w.in_park)):
            if key in new:
                spin.setValue(new[key])
        if gate is not None:
            w.gate_region.setRegion(gate)          # fires _gate_moved -> live state follows
        if "park_target" in new and running and w.park is not None:
            w._update_park_target()                # same as the button (logs a park_target marker)

    def _status(self):
        w = self.win
        out = {"running": self._running(), "fields": self._fields(), "status_text": w.lbl_status.text(),
               "run_dir": w.recorder.dir if (w.recorder is not None and self._running()) else None,
               "last_run": getattr(w, "last_run", None), "t": time.time()}
        st = w.state
        if st is not None:
            with st.lock:
                g0, g1 = st.gate
                i0 = max(0, int(np.searchsorted(st.tof_edges, g0) - 1))
                i1 = int(np.searchsorted(st.tof_edges, g1))
                rate = st.rate_trace[-1][1] if st.rate_trace else 0.0
                out.update({
                    "mode": getattr(w, "run_mode", None),
                    "wn": None if not np.isfinite(st.wn) else float(st.wn),
                    "wm_stale": bool(st.wm_stale), "wm_period_s": float(st.wm_period),
                    "sweep_dir": int(st.sweep_dir),
                    "gate_us": [g0 * 1e6, g1 * 1e6],
                    "elapsed_s": time.time() - st.start_time,
                    "total_events": int(st.total_events),          # counted events (park: in-band only)
                    "gated_events": int(st.gated_events),          # gated at the gate in force at the time
                    "gated_current_gate": int(st.tof_hist[i0:i1].sum()),   # all counted events, current gate
                    "rate_5s": float(rate),
                    "park_target": st.park_target, "park_deadband": float(st.park_deadband),
                    "park_in_band": bool(st.park_active), "park_live_s": float(st.park_live_s),
                })
        return out

    def _spectrum(self):
        st = self.win.state
        if st is None:
            raise ApiError("no run yet", 404)
        with st.lock:
            c, d = st.wn_centers.copy(), st.dwell.copy()
            n, g = st.counts.copy(), st.gated_spectrum()
        v = d > 0
        return {"wn": c[v].tolist(), "dwell_s": d[v].tolist(), "counts": n[v].tolist(),
                "gated": g[v].tolist(), "rate_hz": (g[v] / d[v]).tolist(),
                "note": "live tags lag ~0.75 s; fit centers offline (analyze_survey.py)"}

    def _tof(self, bin_ns):
        st = self.win.state
        if st is None:
            raise ApiError("no run yet", 404)
        with st.lock:
            e, h = st.tof_edges.copy(), st.tof_hist.copy()
        f = max(1, int(round(bin_ns * 1e-9 / (e[1] - e[0]))))
        nb = len(h) // f
        return {"edges_us": (e[::f][:nb + 1] * 1e6).tolist(), "counts": h[:nb * f].reshape(nb, f).sum(1).tolist()}

    def _start(self, body):
        if self._running():
            raise ApiError("already running (POST /stop first)", 409)
        if body:
            self._apply(body)
        err = self.win.start_run(interactive=False)
        if err:
            raise ApiError(err, 409)
        return {"ok": True, "run_dir": self.win.recorder.dir, "fields": self._fields()}

    def _stop(self):
        if not self._running():
            return {"ok": True, "note": "not running", "last_run": getattr(self.win, "last_run", None)}
        self.win.stop_run(reason="api")
        return {"ok": True, "last_run": self.win.last_run}

    def _marker(self, body):
        if body.get("label") not in ("note", "nri_delay"):
            raise ApiError("label must be 'note' or 'nri_delay'")
        if self.win.recorder is None or not self._running():
            raise ApiError("no run in progress", 409)
        self.win.recorder.add_marker(body["label"], str(body.get("value", ""))[:500])
        return {"ok": True}

    # ------------------------------------------------------------ HTTP side
    def handle(self, method, path, query, body):
        b = self.bridge.invoke
        if method == "GET" and path == "/status":
            return b(self._status)
        if method == "GET" and path == "/spectrum":
            return b(self._spectrum)
        if method == "GET" and path == "/tof":
            return b(lambda: self._tof(float(query.get("bin_ns", ["50"])[0])))
        if method == "POST" and path == "/config":
            return b(lambda: (self._apply(body), {"ok": True, "fields": self._fields()})[1])
        if method == "POST" and path == "/start":
            return b(lambda: self._start(body))
        if method == "POST" and path == "/stop":
            return b(self._stop)
        if method == "POST" and path == "/park_target":
            if not "wn" in body:
                raise ApiError("need {'wn': value}")
            return b(lambda: (self._apply({"park_target": body["wn"]}), {"ok": True, "fields": self._fields()})[1])
        if method == "POST" and path == "/gate":
            return b(lambda: (self._apply({"gate_us": [body.get("lo_us"), body.get("hi_us")]}),
                              {"ok": True, "fields": self._fields()})[1])
        if method == "POST" and path == "/marker":
            return b(lambda: self._marker(body))
        raise ApiError(f"no route {method} {path}", 404)

    def start(self):
        if self.port <= 0:
            return None
        api = self

        class H(BaseHTTPRequestHandler):
            def _go(self, method):
                try:
                    if api.token and self.headers.get("X-Grating-Token") != api.token:
                        raise ApiError("bad or missing X-Grating-Token", 401)
                    u = urlparse(self.path)
                    body = {}
                    if method == "POST":
                        n = int(self.headers.get("Content-Length") or 0)
                        raw = self.rfile.read(n) if n else b""
                        body = json.loads(raw) if raw.strip() else {}
                        if not isinstance(body, dict):
                            raise ApiError("body must be a JSON object")
                    out, code = api.handle(method, u.path.rstrip("/") or "/", parse_qs(u.query), body), 200
                except ApiError as e:
                    out, code = {"ok": False, "error": str(e)}, e.code
                except json.JSONDecodeError as e:
                    out, code = {"ok": False, "error": f"bad JSON: {e}"}, 400
                except Exception as e:
                    out, code = {"ok": False, "error": f"{type(e).__name__}: {e}"}, 500
                data = json.dumps(out, default=float).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._go("GET")

            def do_POST(self):
                self._go("POST")

            def log_message(self, *a):
                pass

        try:
            self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        except OSError as e:
            print(f"[API] could not listen on 127.0.0.1:{self.port}: {e}")
            return None
        threading.Thread(target=self.httpd.serve_forever, daemon=True, name="grating-api").start()
        print(f"[API] listening on http://127.0.0.1:{self.port}" + (" (token required)" if self.token else ""))
        return self.httpd

    def close(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()

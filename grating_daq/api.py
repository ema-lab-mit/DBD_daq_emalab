"""Local HTTP control API for the grating DAQ (GUI and headless simulator).

Listens on 127.0.0.1:GRATING_API_PORT (default 8720; 0 disables). If
GRATING_API_TOKEN is set, every request needs header X-Grating-Token: <token>.
JSON in, JSON out.

Routes:
  GET  /status
  GET  /spectrum
  GET  /tof?bin_ns=50
  GET  /seconds?run_id=<id>&from_seq=<n>&to_seq=<m>
  GET  /run_summary?run_id=<id>
  POST /config       {fields}
  POST /start        {fields}
  POST /stop
  POST /park_target  {"wn": x}
  POST /gate         {"lo_us": a, "hi_us": b, "bg_lo_us"?: c, "bg_hi_us"?: d, "release_delay_ms"?: D}
  POST /marker       {"label": ..., "value": ...} or {"request_id": ..., "command": ..., "old": ..., "new": ..., "text": ...}
"""

from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

import numpy as np

try:
    from PyQt5 import QtCore
except ImportError:
    QtCore = None

from grating_daq.stream import DEFAULT_RELEASE_DELAY_MS, read_seconds

DEFAULT_PORT = 8720
MAX_SPAN = 6.0              # cm^-1: widest survey allowed (the broad 32S survey is 3.8)
MAX_PARK_MOVE = 2.5         # cm^-1: largest park-target change in one call
MAX_GATE_US = 1600.0        # us: supports D shifts up to 19.5 ms + 20 us flight time
RELEASE_DELAY_MIN_MS = 15.0
RELEASE_DELAY_MAX_MS = 25.0
MAX_MARKER_LEN = 500
IDLE_ONLY = ("mode", "wn_lo", "wn_hi", "bin", "scan_minutes", "scan_velocity", "deadband")
ALL_CONFIG_FIELDS = set(IDLE_ONLY) | {"park_target", "gate_us", "bg_gate_us", "release_delay_ms"}


class ApiError(Exception):
    def __init__(self, msg: str, code: int = 400):
        super().__init__(msg)
        self.code = int(code)


class _DirectBridge:
    """Synchronous invocation bridge for headless backends (e.g. SimGratingDAQ)."""

    def invoke(self, fn, timeout: float = 20.0):
        return fn()


if QtCore is not None:

    class _QtBridge(QtCore.QObject):
        """Runs callables on the Qt (GUI) thread and hands the result back to the HTTP thread."""

        call = QtCore.pyqtSignal(object)

        def __init__(self):
            super().__init__()
            self.call.connect(self._run, QtCore.Qt.QueuedConnection)

        def _run(self, job):
            job()

        def invoke(self, fn, timeout: float = 20.0):
            done, box = threading.Event(), {}

            def job():
                try:
                    box["r"] = fn()
                except Exception as e:
                    box["e"] = e
                finally:
                    done.set()

            self.call.emit(job)
            if not done.wait(timeout):
                raise ApiError("GUI thread did not answer (busy or a dialog is open)", 503)
            if "e" in box:
                raise box["e"]
            return box.get("r")

else:
    _QtBridge = None


def _num(body: dict, key: str, lo: float, hi: float) -> float:
    try:
        v = float(body[key])
    except (TypeError, ValueError, KeyError):
        raise ApiError(f"{key} must be a number", 400)
    if not np.isfinite(v) or not (lo <= v <= hi):
        raise ApiError(f"{key}={v} outside [{lo}, {hi}]", 400)
    return v


def _parse_gate_pair(val: Any, name: str) -> tuple[float, float]:
    try:
        seq = list(val)
        if len(seq) != 2:
            raise ValueError("need 2 elements")
        g0, g1 = float(seq[0]), float(seq[1])
    except (TypeError, ValueError):
        raise ApiError(f"{name} must be [lo_us, hi_us]", 400)
    if not (np.isfinite(g0) and np.isfinite(g1) and 0.0 <= g0 < g1 <= MAX_GATE_US):
        raise ApiError(f"{name} needs 0 <= lo < hi <= {MAX_GATE_US}", 400)
    return g0, g1


def gates_overlap(g: tuple[float, float], bg: tuple[float, float]) -> bool:
    """Return True if open/closed intervals overlap (touching endpoints allowed)."""
    return not (bg[1] <= g[0] or bg[0] >= g[1])


def validate_gate_update(
    body: dict[str, Any],
    cur_gate_us: tuple[float, float],
    cur_bg_gate_us: Optional[tuple[float, float]],
    cur_release_delay_ms: float,
) -> tuple[tuple[float, float], Optional[tuple[float, float]], float]:
    """Validate POST /gate body and return (gate_us, bg_gate_us, release_delay_ms)."""
    if "lo_us" not in body or "hi_us" not in body:
        raise ApiError("POST /gate requires lo_us and hi_us", 400)
    gate_us = _parse_gate_pair([body.get("lo_us"), body.get("hi_us")], "gate_us")

    has_bg_lo = "bg_lo_us" in body
    has_bg_hi = "bg_hi_us" in body
    if has_bg_lo or has_bg_hi:
        if body.get("bg_lo_us") is None and body.get("bg_hi_us") is None:
            bg_gate_us = None
        elif has_bg_lo and has_bg_hi and body.get("bg_lo_us") is not None and body.get("bg_hi_us") is not None:
            bg_gate_us = _parse_gate_pair([body["bg_lo_us"], body["bg_hi_us"]], "bg_gate_us")
        else:
            raise ApiError("both bg_lo_us and bg_hi_us must be provided together", 400)
    else:
        bg_gate_us = cur_bg_gate_us

    if bg_gate_us is not None and gates_overlap(gate_us, bg_gate_us):
        raise ApiError(
            f"bg_gate_us {list(bg_gate_us)} overlaps species gate_us {list(gate_us)}", 400
        )

    if "release_delay_ms" in body and body["release_delay_ms"] is not None:
        release_delay_ms = _num(body, "release_delay_ms", RELEASE_DELAY_MIN_MS, RELEASE_DELAY_MAX_MS)
    else:
        release_delay_ms = float(cur_release_delay_ms)

    return gate_us, bg_gate_us, release_delay_ms


def format_marker_payload(body: dict[str, Any]) -> tuple[str, str]:
    """Validate POST /marker payload and return (label, value_str) for 3-col markers.csv.

    Supports both legacy {label, value} and structured
    {request_id, command, old, new, text} while keeping markers.csv compatible
    with existing 3-column (wall_time,label,value) readers.
    """
    structured_keys = ("request_id", "command", "old", "new", "text")
    has_structured = any(k in body and body[k] is not None for k in structured_keys)

    if "text" in body and body["text"] is not None:
        text_s = str(body["text"])
        if len(text_s) > MAX_MARKER_LEN:
            raise ApiError(f"marker text exceeds {MAX_MARKER_LEN} chars", 400)

    label = body.get("label")
    if label is None:
        if body.get("command"):
            label = str(body["command"])
        elif has_structured:
            label = "note"
        else:
            raise ApiError("marker requires 'label' or structured fields (command/text)", 400)
    if not isinstance(label, str) or not label.strip() or len(label) > 64:
        raise ApiError("label must be a non-empty string (<= 64 chars)", 400)
    label = label.strip()

    if has_structured:
        meta_keys = ("request_id", "command", "old", "new")
        if any(k in body and body[k] is not None for k in meta_keys):
            payload = {k: body[k] for k in structured_keys if k in body and body[k] is not None}
            if "value" in body and body["value"] is not None and "text" not in payload:
                payload["value"] = body["value"]
            val_str = json.dumps(payload, separators=(",", ":"), default=str)
            if len(val_str) > 4 * MAX_MARKER_LEN:
                raise ApiError(f"marker payload exceeds {4 * MAX_MARKER_LEN} chars", 400)
        else:
            val_str = str(body["text"])[:MAX_MARKER_LEN]
    else:
        raw_val = str(body.get("value", ""))
        if len(raw_val) > MAX_MARKER_LEN:
            raise ApiError(f"marker value exceeds {MAX_MARKER_LEN} chars", 400)
        val_str = raw_val

    return label, val_str


def resolve_run_dir(data_dir: str, run_id: str) -> str:
    """Resolve run_id safely inside data_dir; reject traversal and missing dirs."""
    if not run_id or not isinstance(run_id, str):
        raise ApiError("run_id is required", 400)
    clean = run_id.strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean or clean in (".", ".."):
        raise ApiError(f"invalid run_id: {run_id!r}", 400)
    base = os.path.abspath(data_dir)
    path = os.path.abspath(os.path.join(base, clean))
    if os.path.dirname(path) != base:
        raise ApiError(f"invalid run_id: {run_id!r}", 400)
    if not os.path.isdir(path):
        raise ApiError(f"run_id not found: {clean}", 404)
    return path


def parse_opt_seq(query: dict[str, list[str]], key: str) -> Optional[int]:
    vals = query.get(key)
    if not vals or vals[0] == "":
        return None
    try:
        return int(vals[0])
    except (TypeError, ValueError):
        raise ApiError(f"{key} must be an integer", 400)


def build_run_summary(run_dir: str) -> dict[str, Any]:
    """Read <run_dir>/meta.json and return a normalized run summary dict."""
    meta_path = os.path.join(run_dir, "meta.json")
    if not os.path.isfile(meta_path):
        raise ApiError(f"meta.json not found for run {os.path.basename(run_dir)}", 404)
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
    except Exception as exc:
        raise ApiError(f"could not read meta.json: {exc}", 500)

    params = meta.get("params") or {}
    gate_us = meta.get("gate_us")
    if gate_us is None and "gate" in meta and isinstance(meta["gate"], list) and len(meta["gate"]) == 2:
        gate_us = [round(float(x) * 1e6, 4) for x in meta["gate"]]
    bg_gate_us = meta.get("bg_gate_us")
    if bg_gate_us is None and "bg_gate" in meta and isinstance(meta["bg_gate"], list) and len(meta["bg_gate"]) == 2:
        bg_gate_us = [round(float(x) * 1e6, 4) for x in meta["bg_gate"]]

    release_delay_ms = meta.get(
        "release_delay_ms",
        params.get("release_delay_ms", DEFAULT_RELEASE_DELAY_MS),
    )

    return {
        "ok": True,
        "run_id": meta.get("run_id") or os.path.basename(run_dir),
        "run_dir": run_dir,
        "mode": meta.get("mode"),
        "started": meta.get("started"),
        "stopped": meta.get("stopped"),
        "stop_reason": meta.get("stop_reason") or meta.get("reason"),
        "total_events": int(meta.get("total_events", 0)),
        "gated_events": int(meta.get("gated_events", 0)),
        "gate_us": gate_us,
        "bg_gate_us": bg_gate_us,
        "park_live_s": float(meta.get("park_live_s", 0.0)),
        "release_delay_ms": float(release_delay_ms),
        "lag_s": float(meta.get("lag_s", params.get("lag_s", 0.75))),
        "params": params,
    }


def start_http_server(
    handler_obj: Any, port: int, token: Optional[str] = None, thread_name: str = "grating-api"
) -> Optional[ThreadingHTTPServer]:
    """Start a ThreadingHTTPServer delegating to handler_obj.handle(method, path, query, body).

    Supports port == 0 to bind an ephemeral localhost port (inspect server.server_address[1]).
    Passing port < 0 disables the server.
    """
    if port < 0:
        return None

    class H(BaseHTTPRequestHandler):
        def _go(self, method: str):
            try:
                if token and self.headers.get("X-Grating-Token") != token:
                    raise ApiError("bad or missing X-Grating-Token", 401)
                u = urlparse(self.path)
                body = {}
                if method == "POST":
                    n = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(n) if n else b""
                    body = json.loads(raw) if raw.strip() else {}
                    if not isinstance(body, dict):
                        raise ApiError("body must be a JSON object", 400)
                out = handler_obj.handle(method, u.path.rstrip("/") or "/", parse_qs(u.query), body)
                code = 200
            except ApiError as e:
                out, code = {"ok": False, "error": str(e)}, e.code
            except json.JSONDecodeError as e:
                out, code = {"ok": False, "error": f"bad JSON: {e}"}, 400
            except Exception as e:
                out, code = {"ok": False, "error": f"{type(e).__name__}: {e}"}, 500
            data = json.dumps(out, default=float).encode("utf-8")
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
        httpd = ThreadingHTTPServer(("127.0.0.1", int(port)), H)
    except OSError as e:
        print(f"[API] could not listen on 127.0.0.1:{port}: {e}")
        return None
    threading.Thread(target=httpd.serve_forever, daemon=True, name=thread_name).start()
    actual_port = httpd.server_address[1]
    print(f"[API] listening on http://127.0.0.1:{actual_port}" + (" (token required)" if token else ""))
    return httpd


class GratingApi:
    def __init__(self, win, port=None, token=None):
        self.win = win
        self.port = int(os.environ.get("GRATING_API_PORT", DEFAULT_PORT) if port is None else port)
        self.token = os.environ.get("GRATING_API_TOKEN") if token is None else token
        if QtCore is not None and _QtBridge is not None and isinstance(win, QtCore.QObject):
            self.bridge = _QtBridge()
        else:
            self.bridge = _DirectBridge()
        self.httpd = None

    # ------------------------------------------------------------ GUI-thread side
    def _running(self):
        return bool(self.win.threads)

    def _data_dir(self) -> str:
        return getattr(self.win, "data_dir", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))

    def _cur_gate_us(self) -> tuple[float, float]:
        w = self.win
        if w.state is not None:
            with w.state.lock:
                g0, g1 = w.state.gate
            return (round(g0 * 1e6, 4), round(g1 * 1e6, 4))
        g = sorted(w.gate_region.getRegion())
        return (round(g[0] * 1e6, 4), round(g[1] * 1e6, 4))

    def _cur_bg_gate_us(self) -> Optional[tuple[float, float]]:
        bg = getattr(self.win, "bg_gate_us", None)
        if bg is None:
            return None
        return (round(float(bg[0]), 4), round(float(bg[1]), 4))

    def _cur_release_delay_ms(self) -> float:
        return float(getattr(self.win, "release_delay_ms", DEFAULT_RELEASE_DELAY_MS))

    def _fields(self):
        w = self.win
        bg = self._cur_bg_gate_us()
        return {
            "mode": "survey" if w.mode_survey.isChecked() else "park",
            "wn_lo": w.in_wn_lo.value(),
            "wn_hi": w.in_wn_hi.value(),
            "bin": w.in_bin.value(),
            "scan_minutes": w.in_minutes.value(),
            "scan_velocity": w.in_scan_vel.value(),
            "park_target": w.in_park.value(),
            "deadband": w.in_deadband.value(),
            "gate_us": list(self._cur_gate_us()),
            "bg_gate_us": list(bg) if bg is not None else None,
            "release_delay_ms": self._cur_release_delay_ms(),
        }

    def _apply(self, body):
        """Validate everything first, then set the widgets/state (all or nothing)."""
        w, running = self.win, self._running()
        unknown = set(body) - ALL_CONFIG_FIELDS
        if unknown:
            raise ApiError(f"unknown field(s): {sorted(unknown)}")
        if running and set(body) & set(IDLE_ONLY):
            raise ApiError(
                f"{sorted(set(body) & set(IDLE_ONLY))} can only change while idle (POST /stop first)",
                409,
            )
        new = {}
        if "mode" in body:
            if body["mode"] not in ("survey", "park"):
                raise ApiError("mode must be 'survey' or 'park'")
            new["mode"] = body["mode"]
        for key, spin in (
            ("wn_lo", w.in_wn_lo),
            ("wn_hi", w.in_wn_hi),
            ("bin", w.in_bin),
            ("scan_minutes", w.in_minutes),
            ("scan_velocity", w.in_scan_vel),
            ("park_target", w.in_park),
            ("deadband", w.in_deadband),
        ):
            if key in body:
                v = _num(body, key, spin.minimum(), spin.maximum())
                if abs(round(v, spin.decimals()) - v) > 1e-9:
                    raise ApiError(f"{key}={v} has more than {spin.decimals()} decimals")
                new[key] = v
        lo, hi = new.get("wn_lo", w.in_wn_lo.value()), new.get("wn_hi", w.in_wn_hi.value())
        if ("wn_lo" in new or "wn_hi" in new) and not (0 < hi - lo <= MAX_SPAN):
            raise ApiError(f"need 0 < wn_hi - wn_lo <= {MAX_SPAN} (got {hi - lo:.4f})")
        if "park_target" in new and running and w.park is not None:
            if abs(new["park_target"] - w.in_park.value()) > MAX_PARK_MOVE:
                raise ApiError(f"park target move > {MAX_PARK_MOVE} cm^-1 in one call")

        # Validate gates & release_delay_ms together
        gate_us = self._cur_gate_us()
        bg_gate_us = self._cur_bg_gate_us()
        release_delay_ms = self._cur_release_delay_ms()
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

        # Apply
        if "mode" in new:
            (w.mode_survey if new["mode"] == "survey" else w.mode_park).setChecked(True)
        for key, spin in (
            ("wn_lo", w.in_wn_lo),
            ("wn_hi", w.in_wn_hi),
            ("bin", w.in_bin),
            ("scan_minutes", w.in_minutes),
            ("scan_velocity", w.in_scan_vel),
            ("deadband", w.in_deadband),
            ("park_target", w.in_park),
        ):
            if key in new:
                spin.setValue(new[key])
        if gate_changed:
            if hasattr(w, "set_gates"):
                w.set_gates(gate_us, bg_gate_us, release_delay_ms, log_marker=running)
            else:
                w.bg_gate_us = bg_gate_us
                w.release_delay_ms = release_delay_ms
                w.gate_region.setRegion((gate_us[0] * 1e-6, gate_us[1] * 1e-6))
                if w.state is not None:
                    with w.state.lock:
                        w.state.gate = (gate_us[0] * 1e-6, gate_us[1] * 1e-6)
                        w.state.bg_gate = (
                            (bg_gate_us[0] * 1e-6, bg_gate_us[1] * 1e-6) if bg_gate_us is not None else None
                        )
                        w.state.release_delay_ms = release_delay_ms
        if "park_target" in new and running and w.park is not None:
            w._update_park_target()

    def _status(self):
        w = self.win
        running = self._running()
        run_dir = w.recorder.dir if (w.recorder is not None and running) else None
        run_id = os.path.basename(run_dir) if run_dir else None
        counters = getattr(w, "stream_counters", None)
        sec_seq = int(counters.sec_seq) if counters is not None else 0
        stream = getattr(w, "stream", None)
        last_sec = stream.last_sec if stream is not None else getattr(w, "last_sec", None)
        bg = self._cur_bg_gate_us()
        out = {
            "running": running,
            "fields": self._fields(),
            "status_text": w.lbl_status.text(),
            "run_dir": run_dir,
            "run_id": run_id,
            "last_run": getattr(w, "last_run", None),
            "bg_gate_us": list(bg) if bg is not None else None,
            "release_delay_ms": self._cur_release_delay_ms(),
            "sec_seq": sec_seq,
            "last_sec": last_sec,
            "owns_tagger": bool(getattr(w, "tagger", None) is not None),
            "t": time.time(),
        }
        st = w.state
        if st is not None:
            with st.lock:
                g0, g1 = st.gate
                shift = st.tof_shift_s() if hasattr(st, "tof_shift_s") else 0.0
                i0 = max(0, int(np.searchsorted(st.tof_edges, g0 - shift) - 1))
                i1 = min(len(st.tof_hist), int(np.searchsorted(st.tof_edges, g1 - shift)))
                rate = st.rate_trace[-1][1] if st.rate_trace else 0.0
                out.update(
                    {
                        "mode": getattr(w, "run_mode", None),
                        "wn": None if not np.isfinite(st.wn) else float(st.wn),
                        "wm_stale": bool(st.wm_stale),
                        "wm_period_s": float(st.wm_period),
                        "sweep_dir": int(st.sweep_dir),
                        "gate_us": [g0 * 1e6, g1 * 1e6],
                        "elapsed_s": time.time() - st.start_time,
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

    def _spectrum(self):
        st = self.win.state
        if st is None:
            raise ApiError("no run yet", 404)
        with st.lock:
            c, d = st.wn_centers.copy(), st.dwell.copy()
            n, g = st.counts.copy(), st.gated_spectrum()
        v = d > 0
        return {
            "wn": c[v].tolist(),
            "dwell_s": d[v].tolist(),
            "counts": n[v].tolist(),
            "gated": g[v].tolist(),
            "rate_hz": (g[v] / d[v]).tolist(),
            "note": "live tags lag ~0.75 s; fit centers offline (analyze_survey.py)",
        }

    def _tof(self, bin_ns):
        st = self.win.state
        if st is None:
            raise ApiError("no run yet", 404)
        with st.lock:
            e, h = st.tof_edges.copy(), st.tof_hist.copy()
        f = max(1, int(round(bin_ns * 1e-9 / (e[1] - e[0]))))
        nb = len(h) // f
        return {
            "edges_us": (e[::f][: nb + 1] * 1e6).tolist(),
            "counts": h[: nb * f].reshape(nb, f).sum(1).tolist(),
        }

    def _default_run_id(self) -> Optional[str]:
        w = self.win
        if w.recorder is not None:
            return os.path.basename(w.recorder.dir)
        lr = getattr(w, "last_run", None)
        if isinstance(lr, dict) and lr.get("run_dir"):
            return os.path.basename(lr["run_dir"])
        return None

    def _seconds(self, query):
        run_id = (query.get("run_id") or [None])[0] or self._default_run_id()
        run_dir = resolve_run_dir(self._data_dir(), run_id)
        from_seq = parse_opt_seq(query, "from_seq")
        to_seq = parse_opt_seq(query, "to_seq")
        if from_seq is not None and to_seq is not None and from_seq > to_seq:
            raise ApiError("from_seq must be <= to_seq", 400)
        rows = read_seconds(run_dir, from_seq=from_seq, to_seq=to_seq)
        return {"ok": True, "run_id": os.path.basename(run_dir), "seconds": rows}

    def _resolve_query_run(self, query):
        run_id = (query.get("run_id") or [None])[0] or self._default_run_id()
        return resolve_run_dir(self._data_dir(), run_id)

    @staticmethod
    def _seconds_from(run_dir, query):
        from_seq = parse_opt_seq(query, "from_seq")
        to_seq = parse_opt_seq(query, "to_seq")
        if from_seq is not None and to_seq is not None and from_seq > to_seq:
            raise ApiError("from_seq must be <= to_seq", 400)
        rows = read_seconds(run_dir, from_seq=from_seq, to_seq=to_seq)
        return {"ok": True, "run_id": os.path.basename(run_dir), "seconds": rows}

    def _run_summary(self, query):
        run_id = (query.get("run_id") or [None])[0] or self._default_run_id()
        run_dir = resolve_run_dir(self._data_dir(), run_id)
        return build_run_summary(run_dir)

    def _start(self, body):
        if self._running():
            raise ApiError("already running (POST /stop first)", 409)
        if body:
            self._apply(body)
        err = self.win.start_run(interactive=False)
        if err:
            raise ApiError(err, 409)
        return {
            "ok": True,
            "run_dir": self.win.recorder.dir,
            "run_id": os.path.basename(self.win.recorder.dir),
            "fields": self._fields(),
        }

    def _stop(self):
        if not self._running():
            return {"ok": True, "note": "not running", "last_run": getattr(self.win, "last_run", None)}
        self.win.stop_run(reason="api")
        return {"ok": True, "last_run": self.win.last_run}

    def _park_target(self, body):
        if "wn" not in body:
            raise ApiError("need {'wn': value}", 400)
        if not self._running() or self.win.park is None:
            raise ApiError("park_target requires an active park run", 409)
        self._apply({"park_target": body["wn"]})
        return {"ok": True, "fields": self._fields()}

    def _gate(self, body):
        gate_us, bg_gate_us, release_delay_ms = validate_gate_update(
            body,
            self._cur_gate_us(),
            self._cur_bg_gate_us(),
            self._cur_release_delay_ms(),
        )
        self._apply(
            {
                "gate_us": list(gate_us),
                "bg_gate_us": list(bg_gate_us) if bg_gate_us is not None else None,
                "release_delay_ms": release_delay_ms,
            }
        )
        return {
            "ok": True,
            "fields": self._fields(),
            "gate_us": list(gate_us),
            "bg_gate_us": list(bg_gate_us) if bg_gate_us is not None else None,
            "release_delay_ms": release_delay_ms,
        }

    def _marker(self, body):
        label, val_str = format_marker_payload(body)
        if self.win.recorder is None or not self._running():
            raise ApiError("no run in progress", 409)
        self.win.recorder.add_marker(label, val_str)
        return {"ok": True, "label": label}

    # ------------------------------------------------------------ HTTP side
    def handle(self, method, path, query, body):
        b = self.bridge.invoke
        if method == "GET" and path == "/status":
            return b(self._status)
        if method == "GET" and path == "/spectrum":
            return b(self._spectrum)
        if method == "GET" and path == "/tof":
            return b(lambda: self._tof(float(query.get("bin_ns", ["50"])[0])))
        if method == "GET" and path == "/seconds":
            run_dir = b(lambda: self._resolve_query_run(query))
            return self._seconds_from(run_dir, query)
        if method == "GET" and path == "/run_summary":
            run_dir = b(lambda: self._resolve_query_run(query))
            return build_run_summary(run_dir)
        if method == "POST" and path == "/config":
            return b(lambda: (self._apply(body), {"ok": True, "fields": self._fields()})[1])
        if method == "POST" and path == "/start":
            return b(lambda: self._start(body))
        if method == "POST" and path == "/stop":
            return b(self._stop)
        if method == "POST" and path == "/park_target":
            return b(lambda: self._park_target(body))
        if method == "POST" and path == "/gate":
            return b(lambda: self._gate(body))
        if method == "POST" and path == "/marker":
            return b(lambda: self._marker(body))
        raise ApiError(f"no route {method} {path}", 404)

    def start(self):
        if self.port <= 0:
            return None
        self.httpd = start_http_server(self, self.port, token=self.token)
        return self.httpd

    def close(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()

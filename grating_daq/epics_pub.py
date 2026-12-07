"""Non-blocking EPICS Channel Access publisher for GRATING:* PVs.

Publishes all 27 GRATING:* status and stream PVs specified in epics_spec.md from
a dedicated background thread fed by a bounded drop-oldest queue, so EPICS I/O
or PV server outages NEVER block data acquisition or the GUI.

Off by default: controlled by settings.json["grating_epics"]["enabled"].
Zero PyQt5 dependency.
"""

from __future__ import annotations

import os
import platform
import sys
import threading
import time
from collections import deque
from typing import Any, Optional

import numpy as np

# Canonical pcaspy-compatible PV specifications for all 27 GRATING:* PVs
GRATING_PV_SPECS: dict[str, dict[str, Any]] = {
    # Status PVs (22)
    "heartbeat": {"type": "int", "value": 0},
    "running": {"type": "int", "value": 0},
    "mode": {"type": "string", "value": "idle"},
    "run_id": {"type": "string", "value": ""},
    "last_stop_reason": {"type": "string", "value": ""},
    "wn": {"type": "float", "prec": 5, "value": 0.0},
    "wm_stale": {"type": "int", "value": 0},
    "sweep_dir": {"type": "int", "value": 0},
    "wn_lo": {"type": "float", "prec": 5, "value": 0.0},
    "wn_hi": {"type": "float", "prec": 5, "value": 0.0},
    "scan_minutes": {"type": "float", "prec": 2, "value": 0.0},
    "park_target": {"type": "float", "prec": 5, "value": 0.0},
    "deadband": {"type": "float", "prec": 4, "value": 0.03},
    "park_in_band": {"type": "int", "value": 0},
    "park_live_s": {"type": "float", "prec": 2, "value": 0.0},
    "gate_lo_us": {"type": "float", "prec": 4, "value": 0.0},
    "gate_hi_us": {"type": "float", "prec": 4, "value": 0.0},
    "bg_lo_us": {"type": "float", "prec": 4, "value": 0.0},
    "bg_hi_us": {"type": "float", "prec": 4, "value": 0.0},
    "gated_events": {"type": "int", "value": 0},
    "total_events": {"type": "int", "value": 0},
    "rate_5s": {"type": "float", "prec": 3, "value": 0.0},
    # Stream PVs (5)
    "sec": {"type": "float", "count": 9, "value": [0.0] * 9},
    "sec_seq": {"type": "int", "value": 0},
    "tof_hist": {"type": "float", "count": 404, "value": [0.0] * 404},
    "spectrum_up": {"type": "float", "count": 1204, "value": [0.0] * 4},
    "spectrum_down": {"type": "float", "count": 1204, "value": [0.0] * 4},
}

_STRING_PVS = frozenset({"mode", "run_id", "last_stop_reason"})
_INT_PVS = frozenset(
    {
        "heartbeat",
        "running",
        "wm_stale",
        "sweep_dir",
        "park_in_band",
        "gated_events",
        "total_events",
        "sec_seq",
    }
)
_ON_CHANGE_STATUS_PVS = frozenset(
    {
        "running",
        "mode",
        "run_id",
        "last_stop_reason",
        "wm_stale",
        "sweep_dir",
        "wn_lo",
        "wn_hi",
        "scan_minutes",
        "park_target",
        "deadband",
        "park_in_band",
        "gate_lo_us",
        "gate_hi_us",
        "bg_lo_us",
        "bg_hi_us",
    }
)
_PERIODIC_1S_PVS = frozenset({"park_live_s", "gated_events", "total_events", "rate_5s"})


def ensure_libca_env() -> Optional[str]:
    """Ensure PYEPICS_LIBCA points to a valid libca.so on Linux aarch64 if unset."""
    existing = os.environ.get("PYEPICS_LIBCA")
    if existing and os.path.isfile(existing):
        return existing
    if sys.platform.startswith("linux") and platform.machine().lower() in ("aarch64", "arm64"):
        candidates = [
            os.path.join(sys.prefix, "epics", "lib", "linux-aarch64", "libca.so"),
            os.path.join(sys.base_prefix, "epics", "lib", "linux-aarch64", "libca.so"),
        ]
        for path in candidates:
            if os.path.isfile(path):
                os.environ["PYEPICS_LIBCA"] = path
                return path
    return existing


def configure_ca_env(ca_addr: Optional[str], exclusive: bool = False) -> None:
    """Configure EPICS_CA_ADDR_LIST before pyepics initializes libca.

    By default (exclusive=False), merges ca_addr into any existing
    EPICS_CA_ADDR_LIST so EMALAB_01 retains access to both the laser-lab
    wavemeter IOC (10.54.6.1) and SUGUI's local PV server (127.0.0.1:5066).
    For isolated tests, pass exclusive=True to disable broadcast auto-discovery.
    """
    ensure_libca_env()
    if not ca_addr:
        return
    addr_tokens = [tok.strip() for tok in str(ca_addr).split() if tok.strip()]
    if not addr_tokens:
        return
    if exclusive:
        os.environ["EPICS_CA_ADDR_LIST"] = " ".join(addr_tokens)
        os.environ["EPICS_CA_AUTO_ADDR_LIST"] = "NO"
    else:
        cur = [tok.strip() for tok in os.environ.get("EPICS_CA_ADDR_LIST", "").split() if tok.strip()]
        for tok in addr_tokens:
            if tok not in cur:
                cur.append(tok)
        os.environ["EPICS_CA_ADDR_LIST"] = " ".join(cur)


def _coerce_pv_value(suffix: str, value: Any) -> Any:
    if suffix in _STRING_PVS:
        s = "" if value is None else str(value)
        return s[:39]
    if suffix in _INT_PVS:
        return 0 if value is None else int(value)
    if suffix in ("sec", "tof_hist", "spectrum_up", "spectrum_down"):
        return np.asarray(value, dtype=np.float64)
    # Scalar float
    if value is None:
        return 0.0
    return float(value)


def _values_equal(a: Any, b: Any) -> bool:
    if a is b:
        return True
    if a is None or b is None:
        return False
    if isinstance(a, float) and isinstance(b, float):
        if np.isnan(a) and np.isnan(b):
            return True
        return a == b
    return a == b


class GratingEpicsPublisher:
    """Background non-blocking EPICS CA publisher for GRATING:* PVs."""

    def __init__(
        self,
        prefix: str = "GRATING:",
        ca_addr: Optional[str] = None,
        enabled: bool = False,
        ca_addr_exclusive: bool = False,
        max_queue: int = 256,
        heartbeat_period_s: float = 1.0,
        status_period_s: float = 1.0,
        wn_min_period_s: float = 0.5,
    ):
        self.prefix = str(prefix)
        self.ca_addr = ca_addr
        self.enabled = bool(enabled)
        self.ca_addr_exclusive = bool(ca_addr_exclusive)
        self.max_queue = max(16, int(max_queue))
        self.heartbeat_period_s = float(heartbeat_period_s)
        self.status_period_s = float(status_period_s)
        self.wn_min_period_s = float(wn_min_period_s)

        self._lock = threading.Lock()
        self._queue: deque[tuple[str, Any]] = deque(maxlen=self.max_queue)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        # Last sent values for on-change deduplication and reconnect resync
        self._cached_status: dict[str, Any] = {}
        self._last_periodic_t = 0.0
        self._last_wn_t = 0.0
        self._last_wn_val: Optional[float] = None

        # Connection & diagnostic counters
        self._pvs: dict[str, Any] = {}
        self._connected_map: dict[str, bool] = {}
        self._resync_needed = threading.Event()
        self.heartbeat_count = 0
        self.dropped_overflow = 0
        self.dropped_disconnected = 0
        self.put_count = 0
        self.reconnect_count = 0

    @classmethod
    def from_cfg(cls, cfg: dict[str, Any]) -> "GratingEpicsPublisher":
        ep = cfg.get("grating_epics") or {}
        return cls(
            prefix=str(ep.get("prefix", "GRATING:")),
            ca_addr=ep.get("ca_addr", "127.0.0.1:5066"),
            enabled=bool(ep.get("enabled", False)),
            ca_addr_exclusive=bool(ep.get("ca_addr_exclusive", False)),
        )

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def connected_count(self) -> int:
        with self._lock:
            return sum(1 for v in self._connected_map.values() if v)

    def start(self) -> None:
        if not self.enabled or self.is_running:
            return
        configure_ca_env(self.ca_addr, exclusive=self.ca_addr_exclusive)
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._worker_loop, daemon=True, name="grating-epics-pub"
        )
        self._thread.start()

    def close(self, timeout: float = 3.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def enqueue(self, suffix: str, value: Any) -> None:
        """Non-blocking enqueue; drops oldest item if queue is full."""
        if not self.enabled:
            return
        with self._lock:
            if len(self._queue) >= self.max_queue:
                self.dropped_overflow += 1
            self._queue.append((suffix, value))
        self._wake.set()

    def publish_status(self, snapshot: dict[str, Any], force: bool = False) -> None:
        """Apply on-change & cadence rules to a status snapshot dict and enqueue updates."""
        if not self.enabled:
            return
        now = time.monotonic()
        to_send: list[tuple[str, Any]] = []

        with self._lock:
            # 1. On-change PVs
            for key in _ON_CHANGE_STATUS_PVS:
                if key not in snapshot:
                    continue
                val = _coerce_pv_value(key, snapshot[key])
                prev = self._cached_status.get(key, _SENTINEL)
                if force or prev is _SENTINEL or not _values_equal(prev, val):
                    self._cached_status[key] = val
                    to_send.append((key, val))

            # 2. wn (~0.7 s / on change throttled to wn_min_period_s)
            if "wn" in snapshot:
                wn_val = _coerce_pv_value("wn", snapshot["wn"])
                wn_changed = self._last_wn_val is None or not _values_equal(self._last_wn_val, wn_val)
                if force or (wn_changed and (now - self._last_wn_t >= self.wn_min_period_s)) or (
                    now - self._last_wn_t >= 1.0
                ):
                    self._last_wn_val = wn_val
                    self._last_wn_t = now
                    self._cached_status["wn"] = wn_val
                    to_send.append(("wn", wn_val))

            # 3. 1 s periodic counters
            periodic_due = force or (now - self._last_periodic_t >= self.status_period_s)
            if periodic_due:
                self._last_periodic_t = now
                for key in _PERIODIC_1S_PVS:
                    if key not in snapshot:
                        continue
                    val = _coerce_pv_value(key, snapshot[key])
                    self._cached_status[key] = val
                    to_send.append((key, val))

            for item in to_send:
                if len(self._queue) >= self.max_queue:
                    self.dropped_overflow += 1
                self._queue.append(item)

        if to_send:
            self._wake.set()

    def publish_sec(self, sec_array: np.ndarray) -> None:
        """Enqueue GRATING:sec followed atomically by GRATING:sec_seq."""
        if not self.enabled:
            return
        arr = np.asarray(sec_array, dtype=np.float64)
        seq = int(arr[0])
        self.enqueue("_sec_pair", (arr, seq))

    def publish_tof_hist(self, hist_array: np.ndarray) -> None:
        if not self.enabled:
            return
        self.enqueue("tof_hist", np.asarray(hist_array, dtype=np.float64))

    def publish_spectrum(self, up_array: np.ndarray, down_array: np.ndarray) -> None:
        if not self.enabled:
            return
        self.enqueue("_spec_pair", (np.asarray(up_array, dtype=np.float64), np.asarray(down_array, dtype=np.float64)))

    # ------------------------------------------------------------ worker thread
    def _on_conn(self, pvname: str = "", conn: bool = False, **kwargs: Any) -> None:
        suffix = pvname[len(self.prefix) :] if pvname.startswith(self.prefix) else pvname
        with self._lock:
            prev = self._connected_map.get(suffix)
            self._connected_map[suffix] = bool(conn)
            if conn and prev is False:
                self.reconnect_count += 1
                self._resync_needed.set()
            elif conn and prev is None:
                self._resync_needed.set()
        self._wake.set()

    def _put_one(self, epics_mod: Any, suffix: str, val: Any) -> bool:
        pv = self._pvs.get(suffix)
        if pv is None:
            return False
        if not pv.connected:
            self.dropped_disconnected += 1
            return False
        try:
            coerced = _coerce_pv_value(suffix, val)
            pv.put(coerced, wait=False)
            self.put_count += 1
            return True
        except Exception:
            self.dropped_disconnected += 1
            return False

    def _worker_loop(self) -> None:
        try:
            ensure_libca_env()
            import epics  # type: ignore
        except Exception as exc:
            print(f"[EPICS pub] pyepics unavailable ({exc}); publisher disabled")
            return

        try:
            epics.ca.use_initial_context()
        except Exception:
            try:
                epics.ca.create_context(preemptive_callback=True)
            except Exception as exc:
                print(f"[EPICS pub] CA context init failed ({exc}); publisher disabled")
                return

        for suffix in GRATING_PV_SPECS:
            pvname = f"{self.prefix}{suffix}"
            try:
                pv = epics.PV(
                    pvname,
                    auto_monitor=False,
                    connection_callback=self._on_conn,
                )
                self._pvs[suffix] = pv
            except Exception as exc:
                print(f"[EPICS pub] failed creating PV {pvname}: {exc}")

        last_hb_t = 0.0
        while not self._stop.is_set():
            now = time.monotonic()

            # Heartbeat tick
            if now - last_hb_t >= self.heartbeat_period_s:
                last_hb_t = now
                self.heartbeat_count += 1
                self._put_one(epics, "heartbeat", self.heartbeat_count)

            # Re-push cached status PVs after (re)connection
            if self._resync_needed.is_set():
                self._resync_needed.clear()
                with self._lock:
                    cached_items = list(self._cached_status.items())
                for k, v in cached_items:
                    self._put_one(epics, k, v)

            # Drain queue in batch
            batch: list[tuple[str, Any]] = []
            with self._lock:
                while self._queue:
                    batch.append(self._queue.popleft())

            did_put = False
            for suffix, val in batch:
                if suffix == "_sec_pair":
                    arr, seq = val
                    if self._put_one(epics, "sec", arr):
                        self._put_one(epics, "sec_seq", seq)
                        did_put = True
                elif suffix == "_spec_pair":
                    up_arr, down_arr = val
                    ok1 = self._put_one(epics, "spectrum_up", up_arr)
                    ok2 = self._put_one(epics, "spectrum_down", down_arr)
                    did_put = did_put or ok1 or ok2
                else:
                    if self._put_one(epics, suffix, val):
                        did_put = True

            if did_put:
                try:
                    epics.ca.flush_io()
                except Exception:
                    pass

            # Service CA callbacks / reconnect beacons without busy-spinning
            try:
                epics.ca.pend_event(0.02)
            except Exception:
                pass

            self._wake.wait(timeout=min(0.05, max(0.01, self.heartbeat_period_s / 4.0)))
            self._wake.clear()

        # Closing: send what is still queued (e.g. running=0) before the thread ends
        with self._lock:
            batch = list(self._queue)
            self._queue.clear()
        for suffix, val in batch:
            try:
                if suffix == "_sec_pair":
                    arr, seq = val
                    if self._put_one(epics, "sec", arr):
                        self._put_one(epics, "sec_seq", seq)
                elif suffix == "_spec_pair":
                    self._put_one(epics, "spectrum_up", val[0])
                    self._put_one(epics, "spectrum_down", val[1])
                else:
                    self._put_one(epics, suffix, val)
            except Exception:
                pass
        try:
            epics.ca.flush_io()
            epics.ca.pend_io(0.5)
        except Exception:
            pass

        # Best-effort cleanup
        for pv in self._pvs.values():
            try:
                pv.disconnect()
            except Exception:
                pass
        self._pvs.clear()


_SENTINEL = object()

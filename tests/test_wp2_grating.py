"""Comprehensive WP2 tests: streaming, lag-corrected binning, API, SimGratingDAQ,
live pcaspy+pyepics publishing + PV server restart recovery, and Nov 20 replay.

All EPICS tests use an ephemeral localhost port (NEVER port 5066) and an
isolated test PV prefix. Zero connections to EMALAB_01 or laser-lab PC.
"""

from __future__ import annotations

import csv
import json
import math
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from grating_daq.engine import load_grating_cfg
from grating_daq.epics_pub import (
    GRATING_PV_SPECS,
    GratingEpicsPublisher,
    ensure_libca_env,
)
from grating_daq.sim_daq import ISOTOPE_LINES, SimGratingDAQ
from grating_daq.stream import (
    DEFAULT_RELEASE_DELAY_MS,
    AppSequenceCounters,
    LagCorrectedSpectrum,
    RunStreamAggregator,
    read_seconds,
    replay_events_csv,
)


def _http_json(url: str, method: str = "GET", body: dict | None = None, token: str | None = None):
    headers = {}
    data = None
    if token is not None:
        headers["X-Grating-Token"] = token
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_until(predicate, timeout: float = 10.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


# ---------------------------------------------------------------------------
# 1. Settings & Config Safety
# ---------------------------------------------------------------------------
def test_settings_constants_preserved_and_epics_off_by_default():
    settings = json.loads((REPO_ROOT / "settings.json").read_text(encoding="utf-8"))
    grating = settings["control_settings"]["grating"]
    assert grating["wn_per_unit"] == 210
    assert grating["survey_wn_per_unit"] == 70
    assert settings["grating_epics"]["enabled"] is False
    assert settings["grating_epics"]["prefix"] == "GRATING:"
    assert settings["grating_epics"]["lag_s"] == pytest.approx(0.75)

    cfg = load_grating_cfg()
    assert cfg["wn_per_unit"] == 210
    assert cfg["survey_wn_per_unit"] == 70
    assert cfg["park_deadband"] == pytest.approx(0.03)
    assert cfg["lag_s"] == pytest.approx(0.75)
    assert cfg["grating_epics"]["enabled"] is False

    pub = GratingEpicsPublisher.from_cfg(cfg)
    assert pub.enabled is False
    pub.start()
    assert not pub.is_running  # strictly no-op when disabled


# ---------------------------------------------------------------------------
# 2. Per-Second Aggregation, seconds.csv & Monotonic sec_seq
# ---------------------------------------------------------------------------
def test_per_second_aggregation_and_monotonic_seq(tmp_path: Path):
    counters = AppSequenceCounters()
    run1 = tmp_path / "run_1_park"
    t0 = 1700000000.0

    emitted: list[np.ndarray] = []
    agg = RunStreamAggregator(
        mode="park",
        run_dir=str(run1),
        wn_lo=12622.68,
        wn_hi=12627.68,
        gate_s=(3.5e-6, 4.3e-6),
        bg_gate_s=(10.0e-6, 15.0e-6),
        counters=counters,
        start_time=t0,
        sec_emit_lag_s=2.0,
        on_sec=lambda arr, _rec: emitted.append(arr.copy()),
    )

    # Second 0 (t0..t0+1): half in band, half out; 2 gated, 1 bg, 1 outside -> 4 all; 1 marker
    for k in range(10):
        agg.add_sample(t0 + k * 0.1 + 0.05, 12625.18, sweep_dir=0, park_in_band=(k < 5), dt=0.1)
    agg.add_event(t0 + 0.2, 3.9e-6)
    agg.add_event(t0 + 0.3, 4.0e-6)
    agg.add_event(t0 + 0.6, 12.0e-6)
    agg.add_event(t0 + 0.8, 18.0e-6)
    agg.add_marker(t0 + 0.5)

    # Second 1 (t0+1..t0+2): fully in band, 1 gated
    for k in range(10):
        agg.add_sample(t0 + 1.0 + k * 0.1 + 0.05, 12625.19, sweep_dir=0, park_in_band=True, dt=0.1)
    agg.add_event(t0 + 1.4, 3.8e-6)

    # Before 2 s lag after second 0 ends (t0 + 2.9 < t0 + 3.0): nothing emitted yet
    agg.poll(now=t0 + 2.9)
    assert len(emitted) == 0

    # At t0 + 3.05: second 0 emitted, second 1 not yet
    agg.poll(now=t0 + 3.05)
    assert len(emitted) == 1
    s0 = emitted[0]
    assert s0.shape == (9,)
    assert int(s0[0]) == 1
    assert s0[1] == pytest.approx(t0)
    assert int(s0[2]) == 2  # gated
    assert int(s0[3]) == 1  # bg
    assert int(s0[4]) == 4  # all
    assert s0[5] == pytest.approx(12625.18, abs=1e-5)
    assert s0[6] == pytest.approx(0.5, abs=1e-6)
    assert int(s0[7]) == 0
    assert int(s0[8]) == 1  # markers

    # Close flushes second 1
    agg.close(now=t0 + 1.9)
    assert len(emitted) == 2
    assert int(emitted[1][0]) == 2
    assert emitted[1][6] == pytest.approx(1.0)

    # Verify seconds.csv and read_seconds filtering
    rows_all = read_seconds(str(run1))
    assert [r["seq"] for r in rows_all] == [1, 2]
    assert rows_all[0]["gated_counts"] == 2
    assert rows_all[0]["bg_counts"] == 1
    assert rows_all[0]["all_counts"] == 4
    assert rows_all[0]["markers_count"] == 1
    assert rows_all[0]["in_band_frac"] == pytest.approx(0.5)
    assert read_seconds(str(run1), from_seq=2, to_seq=2)[0]["seq"] == 2

    # Second run sharing counters MUST NOT reset sec_seq
    run2 = tmp_path / "run_2_survey"
    agg2 = RunStreamAggregator(
        mode="survey",
        run_dir=str(run2),
        wn_lo=12624.7,
        wn_hi=12625.6,
        gate_s=(3.5e-6, 4.3e-6),
        counters=counters,
        start_time=t0 + 10.0,
    )
    agg2.add_sample(t0 + 10.2, 12625.0, sweep_dir=1, dt=0.1)
    agg2.add_event(t0 + 10.3, 3.9e-6, sweep_dir=1)
    res2 = agg2.close(now=t0 + 10.9)
    first_arr, first_rec = res2["secs"][0]
    assert int(first_arr[0]) == 3  # continues monotonically after 2!
    assert math.isnan(first_arr[6])  # NaN in survey mode
    assert first_rec["in_band_frac"] is None
    assert int(first_arr[7]) == 1


# ---------------------------------------------------------------------------
# 3. 10 s ToF Histogram with Release-Delay D Shift
# ---------------------------------------------------------------------------
def test_tof_histogram_with_release_delay_shift(tmp_path: Path):
    counters = AppSequenceCounters()
    t0 = 1700001000.0
    # D = 18.5102 ms -> +500 us shift
    D_ms = DEFAULT_RELEASE_DELAY_MS + 0.5
    agg = RunStreamAggregator(
        mode="park",
        run_dir=str(tmp_path / "run_tof"),
        wn_lo=12622.7,
        wn_hi=12627.7,
        gate_s=(503.5e-6, 504.3e-6),
        bg_gate_s=(510.0e-6, 515.0e-6),
        release_delay_ms=D_ms,
        counters=counters,
        start_time=t0,
        hist_period_s=10.0,
    )

    # Flight time 3.925 us -> raw ToF = 503.925 us -> bin index floor(3.925 / 0.050) = 78
    for i in range(5):
        agg.add_event(t0 + 1.0 + i * 0.1, (500.0 + 3.925) * 1e-6)
    # Flight time 12.025 us -> raw ToF = 512.025 us -> bin index 240
    for i in range(3):
        agg.add_event(t0 + 2.0 + i * 0.1, (500.0 + 12.025) * 1e-6)

    out = agg.poll(now=t0 + 10.0)
    h = out["tof_hist"]
    assert h is not None
    assert h.shape == (403,)  # [seq, start_unix_s, 50.0] + 400 counts (<= 404 PV capacity)
    assert int(h[0]) == 1
    assert h[1] == pytest.approx(t0)
    assert h[2] == pytest.approx(50.0)
    counts = h[3:]
    assert counts.sum() == pytest.approx(8.0)
    assert counts[78] == pytest.approx(5.0)
    assert counts[240] == pytest.approx(3.0)

    # Next 10 s window starts clean (0 counts carried over)
    agg.add_event(t0 + 11.0, (500.0 + 3.925) * 1e-6)
    out2 = agg.poll(now=t0 + 20.0)
    h2 = out2["tof_hist"]
    assert int(h2[0]) == 2
    assert h2[3:].sum() == pytest.approx(1.0)
    assert h2[3 + 78] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 4. Lag-Corrected Up/Down Survey Binning & Max Span (6 cm^-1 -> 1204 floats)
# ---------------------------------------------------------------------------
def test_lag_corrected_survey_aligns_up_and_down_and_respects_max_size(tmp_path: Path):
    mu = 12625.182
    sigma = 0.072
    lag_s = 0.75
    wn_lo, wn_hi = 12624.70, 12625.60
    speed = 0.08  # cm^-1/s (0.75 s lag -> 0.06 cm^-1 shift each way -> 0.12 cm^-1 split if uncorrected!)

    spec_corr = LagCorrectedSpectrum(wn_lo, wn_hi, bin_width=0.01, lag_s=lag_s)
    spec_uncorr = LagCorrectedSpectrum(wn_lo, wn_hi, bin_width=0.01, lag_s=0.0)

    rng = np.random.default_rng(123)
    # Build 2 full up+down cycles with 0.1 s step and 0.7 s wavemeter updates
    dt = 0.1
    t_vals = []
    w_true_vals = []
    sd_vals = []
    w = wn_lo
    sd = +1
    t = 0.0
    for _ in range(900):  # 90 s
        t_vals.append(t)
        w_true_vals.append(w)
        sd_vals.append(sd)
        w += sd * speed * dt
        if w >= wn_hi:
            w = wn_hi
            sd = -1
        elif w <= wn_lo:
            w = wn_lo
            sd = +1
        t += dt
    t_arr = np.array(t_vals)
    w_true = np.array(w_true_vals)

    last_wm = -10.0
    for i, (ti, wt, sdi) in enumerate(zip(t_vals, w_true_vals, sd_vals)):
        spec_corr.add_dwell(ti, dt, sdi)
        spec_uncorr.add_dwell(ti, dt, sdi)
        rate = 6.0 + 300.0 * math.exp(-0.5 * ((wt - mu) / sigma) ** 2)
        n_ev = int(rng.poisson(rate * dt))
        for _ in range(n_ev):
            spec_corr.add_gated_event(ti, sdi)
            spec_uncorr.add_gated_event(ti, sdi)
        if ti - last_wm >= 0.7 - 1e-9:
            # Wavemeter reports wn_true(ti - lag_s)
            w_meas = float(np.interp(ti - lag_s, t_arr, w_true))
            spec_corr.add_wn_reading(ti, w_meas)
            spec_uncorr.add_wn_reading(ti, w_meas)
            last_wm = ti

    def _peak_centroid(centers, dwell, counts):
        mask = dwell > 0.2
        rates = np.where(mask, counts / np.maximum(dwell, 1e-9), 0.0)
        # Background-subtracted centroid around peak
        bg = np.median(rates[mask])
        excess = np.maximum(rates - bg, 0.0)
        return float(np.sum(centers * excess) / np.sum(excess))

    up_corr = _peak_centroid(spec_corr.centers, spec_corr.dwell_up, spec_corr.counts_up)
    dn_corr = _peak_centroid(spec_corr.centers, spec_corr.dwell_down, spec_corr.counts_down)
    up_uncorr = _peak_centroid(spec_uncorr.centers, spec_uncorr.dwell_up, spec_uncorr.counts_up)
    dn_uncorr = _peak_centroid(spec_uncorr.centers, spec_uncorr.dwell_down, spec_uncorr.counts_down)

    # Uncorrected up & down are separated by ~2 * speed * lag_s = 0.12 cm^-1
    assert abs(up_uncorr - dn_uncorr) > 0.08
    # Lag-corrected up & down agree tightly and sit on mu!
    assert abs(up_corr - dn_corr) < 0.015
    assert abs(0.5 * (up_corr + dn_corr) - mu) < 0.015

    # Serialization check + max 6 cm^-1 span -> n=600 -> 1204 floats
    ser_up = spec_corr.serialize(7, +1)
    n = int(ser_up[3])
    assert int(ser_up[0]) == 7
    assert ser_up[1] == pytest.approx(spec_corr.centers[0])
    assert ser_up[2] == pytest.approx(0.01)
    assert len(ser_up) == 4 + 2 * n <= 1204

    wide = LagCorrectedSpectrum(12622.0, 12628.0, bin_width=0.01, lag_s=0.75)
    assert wide.n_bins == 600
    assert len(wide.serialize(1, +1)) == 1204

    # CSV persistence check
    up_p, dn_p = spec_corr.save_csvs(str(tmp_path))
    assert os.path.isfile(up_p)
    assert os.path.isfile(dn_p)
    with open(up_p, encoding="utf-8") as f:
        header = next(csv.reader(f))
    assert header == ["wn_center", "dwell_s", "counts_gated", "rate_gated_hz"]


# ---------------------------------------------------------------------------
# 5. SimGratingDAQ HTTP API, Park +-2.5 cm^-1, Gates, Markers, Replay & Faults
# ---------------------------------------------------------------------------
def test_sim_daq_http_api_routes_validation_and_replay(tmp_path: Path):
    token = "secret-wp2-token"
    with SimGratingDAQ(
        port=0,
        token=token,
        data_dir=str(tmp_path),
        epics_enabled=False,
        time_scale=30.0,
        isotope="32S",
        seed=7,
    ) as daq:
        base = daq.base_url
        assert base is not None

        # Auth check (401 without/wrong token)
        code, res = _http_json(f"{base}/status")
        assert code == 401 and res["ok"] is False
        code, res = _http_json(f"{base}/status", token="wrong")
        assert code == 401

        # Unknown route -> 404; /spectrum & /tof before any run -> 404
        code, _ = _http_json(f"{base}/does_not_exist", token=token)
        assert code == 404
        code, _ = _http_json(f"{base}/spectrum", token=token)
        assert code == 404
        code, _ = _http_json(f"{base}/tof", token=token)
        assert code == 404

        # Initial /status schema
        code, st = _http_json(f"{base}/status", token=token)
        assert code == 200
        assert st["running"] is False
        assert st["owns_tagger"] is True
        assert st["bg_gate_us"] is None
        assert st["release_delay_ms"] == pytest.approx(DEFAULT_RELEASE_DELAY_MS)
        assert st["sec_seq"] == 0
        assert st["fields"]["deadband"] == pytest.approx(0.03)

        # Validation checks (400s)
        code, _ = _http_json(f"{base}/config", "POST", {"scan_velocity": 0.003}, token)
        assert code == 400
        code, _ = _http_json(f"{base}/config", "POST", {"deadband": 0.005}, token)
        assert code == 400
        code, _ = _http_json(f"{base}/config", "POST", {"deadband": 0.15}, token)
        assert code == 400
        code, _ = _http_json(f"{base}/config", "POST", {"scan_minutes": 0.02}, token)
        assert code == 400  # too many decimals
        code, _ = _http_json(f"{base}/config", "POST", {"wn_lo": 12620.0, "wn_hi": 12627.0}, token)
        assert code == 400  # span > 6 cm^-1
        # Valid edge values
        code, _ = _http_json(
            f"{base}/config", "POST", {"scan_velocity": 0.002, "deadband": 0.03}, token
        )
        assert code == 200

        # Gate validation: 0..1600 us, non-overlapping bg, release_delay_ms
        code, _ = _http_json(
            f"{base}/gate", "POST", {"lo_us": 3.5, "hi_us": 4.3, "bg_lo_us": 4.0, "bg_hi_us": 6.0}, token
        )
        assert code == 400  # overlap!
        code, _ = _http_json(f"{base}/gate", "POST", {"lo_us": 0.0, "hi_us": 1700.0}, token)
        assert code == 400  # > 1600
        code, gres = _http_json(
            f"{base}/gate",
            "POST",
            {"lo_us": 503.5, "hi_us": 504.3, "bg_lo_us": 510.0, "bg_hi_us": 515.0, "release_delay_ms": 18.5102},
            token,
        )
        assert code == 200 and gres["bg_gate_us"] == [510.0, 515.0]
        assert gres["release_delay_ms"] == pytest.approx(18.5102)

        # Reset to standard D=18.0102 for 32S survey
        code, _ = _http_json(
            f"{base}/gate",
            "POST",
            {"lo_us": 3.5, "hi_us": 4.3, "bg_lo_us": 10.0, "bg_hi_us": 15.0, "release_delay_ms": 18.0102},
            token,
        )
        assert code == 200

        # Marker & park_target refused while idle (409)
        code, _ = _http_json(f"{base}/marker", "POST", {"label": "note", "value": "hi"}, token)
        assert code == 409
        code, _ = _http_json(f"{base}/park_target", "POST", {"wn": 12625.2}, token)
        assert code == 409

        # Start survey run
        code, start_res = _http_json(
            f"{base}/start",
            "POST",
            {
                "mode": "survey",
                "wn_lo": 12624.80,
                "wn_hi": 12625.55,
                "bin": 0.01,
                "scan_minutes": 0.0,
                "scan_velocity": 0.001,
            },
            token,
        )
        assert code == 200
        survey_run_id = start_res["run_id"]
        survey_dir = Path(start_res["run_dir"])

        # Double start -> 409; idle-only config while running -> 409; park_target in survey -> 409
        assert _http_json(f"{base}/start", "POST", {}, token)[0] == 409
        assert _http_json(f"{base}/config", "POST", {"wn_lo": 12624.9}, token)[0] == 409
        assert _http_json(f"{base}/park_target", "POST", {"wn": 12625.2}, token)[0] == 409

        # Write both legacy and structured markers while running
        assert _http_json(f"{base}/marker", "POST", {"label": "note", "value": "tune 1"}, token)[0] == 200
        assert (
            _http_json(
                f"{base}/marker",
                "POST",
                {"request_id": "req-42", "command": "beam.set_u2", "old": 2000, "new": 1800, "text": "test"},
                token,
            )[0]
            == 200
        )

        # Wait for at least ~35 sim seconds (covers up & down legs across 32S line)
        assert _wait_until(lambda: daq.sec_seq >= 35, timeout=10.0)

        # /status, /spectrum, /tof, /seconds while running
        code, st = _http_json(f"{base}/status", token=token)
        assert code == 200
        assert st["running"] is True
        assert st["sec_seq"] >= 35
        assert st["last_sec"] is not None
        assert set(("seq", "t_start", "gated", "bg", "all")).issubset(st["last_sec"].keys())

        code, spec_live = _http_json(f"{base}/spectrum", token=token)
        assert code == 200 and len(spec_live["wn"]) > 10
        code, tof_live = _http_json(f"{base}/tof?bin_ns=50", token=token)
        assert code == 200 and sum(tof_live["counts"]) > 0

        # Stop survey
        code, stop_res = _http_json(f"{base}/stop", "POST", {}, token)
        assert code == 200
        assert stop_res["last_run"]["stop_reason"] == "api"

        # Verify all expected files exist and formats match
        for fname in (
            "events.csv",
            "markers.csv",
            "seconds.csv",
            "spectrum.csv",
            "spectrum_lag_up.csv",
            "spectrum_lag_down.csv",
            "meta.json",
        ):
            assert (survey_dir / fname).is_file(), f"missing {fname}"

        # spectrum.csv preserves exact existing 5-column header
        with open(survey_dir / "spectrum.csv", encoding="utf-8") as f:
            assert next(csv.reader(f)) == ["wn_center", "dwell_s", "counts_all", "counts_gated", "rate_gated_hz"]

        # markers.csv preserves exact 3-column CSV format even with structured marker
        with open(survey_dir / "markers.csv", encoding="utf-8") as f:
            mrows = list(csv.reader(f))
        assert mrows[0] == ["wall_time", "label", "value"]
        assert len(mrows) >= 3
        for r in mrows[1:]:
            assert len(r) == 3

        # /seconds & /run_summary routes + error checks
        code, sec_resp = _http_json(
            f"{base}/seconds?run_id={survey_run_id}&from_seq=5&to_seq=10", token=token
        )
        assert code == 200
        assert [r["seq"] for r in sec_resp["seconds"]] == [5, 6, 7, 8, 9, 10]
        assert _http_json(f"{base}/seconds?run_id=../etc", token=token)[0] == 400
        assert _http_json(f"{base}/seconds?run_id=no_such_run", token=token)[0] == 404
        assert _http_json(f"{base}/seconds?run_id={survey_run_id}&from_seq=10&to_seq=5", token=token)[0] == 400

        code, summary = _http_json(f"{base}/run_summary?run_id={survey_run_id}", token=token)
        assert code == 200
        assert summary["run_id"] == survey_run_id
        assert summary["stop_reason"] == "api"
        assert summary["gate_us"] == [3.5, 4.3]
        assert summary["bg_gate_us"] == [10.0, 15.0]
        assert summary["release_delay_ms"] == pytest.approx(18.0102)
        assert summary["total_events"] > 0

        # Replay the recorded events.csv through replay_events_csv()
        rep = replay_events_csv(str(survey_dir), gate_us=(3.5, 4.3), lag_s=0.75, bin_width=0.01)
        assert rep["n_events"] > 50
        assert rep["dwell_up"].sum() > 2.0
        assert rep["dwell_down"].sum() > 2.0
        peak_wn = float(rep["centers"][int(np.argmax(rep["rate_both"]))])
        assert abs(peak_wn - ISOTOPE_LINES["32S"]["mu"]) < 0.08

        # ---------------- Park mode: +-2.5 cm^-1 binning, park_target move, scan_minutes=0
        seq_before_park = daq.sec_seq
        code, p_start = _http_json(
            f"{base}/start",
            "POST",
            {"mode": "park", "park_target": 12625.18, "deadband": 0.03, "scan_minutes": 0.0},
            token,
        )
        assert code == 200
        assert daq.state.wn_edges[0] == pytest.approx(12625.18 - 2.5, abs=1e-4)
        assert daq.state.wn_edges[-1] == pytest.approx(12625.18 + 2.5, abs=1e-4)

        # Move park_target > 2.5 cm^-1 -> 400; valid move to off-resonance 12625.55 -> 200
        assert _http_json(f"{base}/park_target", "POST", {"wn": 12628.0}, token)[0] == 400
        assert _http_json(f"{base}/park_target", "POST", {"wn": 12625.55}, token)[0] == 200

        # Verify scan_minutes=0 keeps running and monotonic sec_seq continues
        assert _wait_until(lambda: daq.sec_seq >= seq_before_park + 5, timeout=5.0)
        assert daq.running is True

        # Fault hooks: u2 drop raises all-event rate, freeze_wavemeter sets wm_stale, mode_hop shifts wn
        rate_full_deflect = daq.get_all_event_rate()
        daq.set_u2(0.0)
        time.sleep(0.05)
        assert daq.get_all_event_rate() > rate_full_deflect + 150.0
        daq.set_u2(2000.0)

        daq.freeze_wavemeter(True)
        _, st_frozen = _http_json(f"{base}/status", token=token)
        assert st_frozen["wm_stale"] is True
        daq.freeze_wavemeter(False)

        daq.set_owns_tagger(False)
        _, st_no_tagger = _http_json(f"{base}/status", token=token)
        assert st_no_tagger["owns_tagger"] is False
        daq.set_owns_tagger(True)

        assert _http_json(f"{base}/stop", "POST", {}, token)[0] == 200

        # drop_grating_server returns 503 on /start
        daq.drop_grating_server(True)
        assert _http_json(f"{base}/start", "POST", {"mode": "park"}, token)[0] == 503
        daq.drop_grating_server(False)

        # Timed park run auto-stops with stop_reason == "scan_time"
        code, _ = _http_json(
            f"{base}/start",
            "POST",
            {"mode": "park", "park_target": 12625.18, "deadband": 0.03, "scan_minutes": 0.1},
            token,
        )
        assert code == 200
        assert _wait_until(lambda: not daq.running, timeout=5.0)
        assert daq.last_run["stop_reason"] == "scan_time"


# ---------------------------------------------------------------------------
# 6. Live Localhost pcaspy + pyepics Publishing & PV Server Restart Recovery
# ---------------------------------------------------------------------------
_PCASPY_SERVER_CODE = r"""
import json, os, signal, sys
port = int(sys.argv[1])
prefix = sys.argv[2]
specs = json.loads(sys.argv[3])
os.environ["EPICS_CAS_SERVER_PORT"] = str(port)
os.environ["EPICS_CAS_INTF_ADDR_LIST"] = "127.0.0.1"
os.environ["EPICS_CAS_BEACON_ADDR_LIST"] = "127.0.0.1"
os.environ["EPICS_CAS_AUTO_BEACON_ADDR_LIST"] = "NO"
from pcaspy import Driver, SimpleServer

server = SimpleServer()
server.createPV(prefix, specs)
class _PassThrough(Driver):
    pass
_PassThrough()
stop = False
def _sig(_s, _f):
    global stop
    stop = True
signal.signal(signal.SIGTERM, _sig)
signal.signal(signal.SIGINT, _sig)
print("READY", flush=True)
while not stop:
    server.process(0.02)
"""


def _spawn_pv_server(port: int, prefix: str) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-c", _PCASPY_SERVER_CODE, str(port), prefix, json.dumps(GRATING_PV_SPECS)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    line = proc.stdout.readline().strip() if proc.stdout else ""
    if line != "READY":
        err = proc.stderr.read() if proc.stderr else ""
        proc.kill()
        raise RuntimeError(f"pcaspy test server failed to start: stdout={line!r} stderr={err!r}")
    return proc


def test_live_epics_publish_and_pv_server_restart_recovery(tmp_path: Path):
    port = _free_port()
    assert port != 5066
    prefix = f"TESTGRATING_{os.getpid()}:"
    ca_addr = f"127.0.0.1:{port}"

    ensure_libca_env()
    os.environ["EPICS_CA_ADDR_LIST"] = ca_addr
    os.environ["EPICS_CA_AUTO_ADDR_LIST"] = "NO"
    import epics

    srv1 = _spawn_pv_server(port, prefix)
    srv2 = None
    try:
        with SimGratingDAQ(
            port=0,
            data_dir=str(tmp_path),
            epics_enabled=True,
            pv_prefix=prefix,
            ca_addr=ca_addr,
            ca_addr_exclusive=True,
            time_scale=15.0,
            isotope="32S",
            seed=99,
        ) as daq:
            base = daq.base_url
            assert base is not None

            # Wait for publisher PVs to connect
            assert _wait_until(lambda: daq.epics_pub.connected_count >= 20, timeout=10.0), (
                f"Only {daq.epics_pub.connected_count} PVs connected"
            )

            # Configure bg gate and start a survey
            code, _ = _http_json(
                f"{base}/gate",
                "POST",
                {"lo_us": 3.5, "hi_us": 4.3, "bg_lo_us": 10.0, "bg_hi_us": 15.0},
            )
            assert code == 200
            code, start_res = _http_json(
                f"{base}/start",
                "POST",
                {
                    "mode": "survey",
                    "wn_lo": 12624.80,
                    "wn_hi": 12625.55,
                    "bin": 0.01,
                    "scan_minutes": 0.0,
                    "scan_velocity": 0.001,
                },
            )
            assert code == 200
            run_id = start_res["run_id"]
            run_dir = Path(start_res["run_dir"])

            # Create reader PVs
            pv_hb = epics.PV(f"{prefix}heartbeat")
            pv_running = epics.PV(f"{prefix}running")
            pv_mode = epics.PV(f"{prefix}mode")
            pv_run_id = epics.PV(f"{prefix}run_id")
            pv_sec_seq = epics.PV(f"{prefix}sec_seq")
            pv_sec = epics.PV(f"{prefix}sec")
            pv_tof = epics.PV(f"{prefix}tof_hist")
            pv_spec_up = epics.PV(f"{prefix}spectrum_up")
            pv_spec_dn = epics.PV(f"{prefix}spectrum_down")
            pv_bg_lo = epics.PV(f"{prefix}bg_lo_us")

            # Wait until stream PVs have all been published (10+ sim seconds ~ 0.7 s wall time)
            def _streams_ready():
                s_seq = pv_sec_seq.get(timeout=0.5)
                tof = pv_tof.get(timeout=0.5)
                sup = pv_spec_up.get(timeout=0.5)
                return (
                    s_seq is not None
                    and int(s_seq) >= 12
                    and tof is not None
                    and len(tof) in (403, 404)
                    and tof[0] >= 1
                    and sup is not None
                    and len(sup) >= 8
                    and sup[0] >= 1
                )

            assert _wait_until(_streams_ready, timeout=12.0, interval=0.1)

            assert int(pv_hb.get(timeout=2.0)) >= 1
            assert int(pv_running.get(timeout=2.0)) == 1
            assert str(pv_mode.get(as_string=True, timeout=2.0)) == "survey"
            assert str(pv_run_id.get(as_string=True, timeout=2.0)) == run_id
            assert float(pv_bg_lo.get(timeout=2.0)) == pytest.approx(10.0)

            sec_before_val = pv_sec.get(timeout=2.0)
            seq_before = int(pv_sec_seq.get(timeout=2.0))
            assert len(sec_before_val) == 9
            assert int(sec_before_val[0]) >= 1

            tof_val = pv_tof.get(timeout=2.0)
            assert len(tof_val) == 403
            assert tof_val[2] == pytest.approx(50.0)
            assert float(np.sum(tof_val[3:])) > 0

            up_val = pv_spec_up.get(timeout=2.0)
            dn_val = pv_spec_dn.get(timeout=2.0)
            n_bins = int(up_val[3])
            assert up_val[2] == pytest.approx(0.01)
            assert len(up_val) == 4 + 2 * n_bins <= 1204
            assert len(dn_val) == 4 + 2 * n_bins <= 1204
            assert float(np.sum(up_val[4 : 4 + n_bins])) > 0.0

            # --- Kill PV server mid-run while DAQ keeps acquiring! ---
            srv1.terminate()
            srv1.wait(timeout=5.0)
            srv1 = None

            # Let DAQ acquire undisturbed during outage (~1.2 s wall = ~18 sim seconds)
            seq_at_drop = daq.sec_seq
            assert _wait_until(lambda: daq.sec_seq >= seq_at_drop + 10, timeout=5.0)
            assert daq.running is True

            # --- Restart PV server on the same ephemeral port ---
            srv2 = _spawn_pv_server(port, prefix)

            # Publisher should auto-reconnect, resync status PVs, and resume sec_seq with a clean jump!
            def _resumed_after_restart():
                if not pv_sec_seq.connected or not pv_running.connected:
                    return False
                val = pv_sec_seq.get(timeout=0.5)
                run_v = pv_running.get(timeout=0.5)
                return val is not None and int(val) > seq_at_drop + 10 and run_v == 1

            assert _wait_until(_resumed_after_restart, timeout=15.0, interval=0.2), (
                f"Did not resume after PV restart (reconnects={daq.epics_pub.reconnect_count}, "
                f"connected={daq.epics_pub.connected_count})"
            )
            seq_after = int(pv_sec_seq.get(timeout=2.0))
            assert seq_after > seq_before + 5
            assert str(pv_mode.get(as_string=True, timeout=2.0)) == "survey"
            assert str(pv_run_id.get(as_string=True, timeout=2.0)) == run_id

            # Stop run and verify events.csv intact + seconds.csv has ZERO missing sequences
            code, _ = _http_json(f"{base}/stop", "POST", {})
            assert code == 200

            # Verify events.csv is whole & monotonically non-decreasing in wall_time
            with open(run_dir / "events.csv", encoding="utf-8") as f:
                ev_rows = list(csv.DictReader(f))
            assert len(ev_rows) > 100
            ev_times = [float(r["wall_time"]) for r in ev_rows]
            assert all(ev_times[i] <= ev_times[i + 1] + 1e-6 for i in range(len(ev_times) - 1))

            # Verify /seconds returns EVERY contiguous seq across the PV outage gap!
            code, gap_resp = _http_json(
                f"{base}/seconds?run_id={run_id}&from_seq={seq_before}&to_seq={seq_after}"
            )
            assert code == 200
            gap_seqs = [r["seq"] for r in gap_resp["seconds"]]
            assert gap_seqs == list(range(seq_before, seq_after + 1))

            # Clean up reader PVs
            for p in (pv_hb, pv_running, pv_mode, pv_run_id, pv_sec_seq, pv_sec, pv_tof, pv_spec_up, pv_spec_dn, pv_bg_lo):
                try:
                    p.disconnect()
                except Exception:
                    pass
    finally:
        for srv in (srv1, srv2):
            if srv is not None:
                srv.terminate()
                try:
                    srv.wait(timeout=3.0)
                except Exception:
                    srv.kill()


# ---------------------------------------------------------------------------
# 7. Real 2026-11-20 Reference Run Replay Verification (no synthetic stand-in)
# ---------------------------------------------------------------------------
def _fit_line(centers, counts, dwell, mu0):
    """Gaussian + flat background fitted to counts/dwell (Poisson weights). Returns (mu, sigma_mu)."""
    from scipy.optimize import curve_fit

    centers, counts, dwell = (np.asarray(a, dtype=float) for a in (centers, counts, dwell))
    ok = (dwell > 0) & (np.abs(centers - mu0) < 0.6)
    if ok.sum() < 8:
        return None, None
    x, n, t = centers[ok], counts[ok], dwell[ok]
    rate, err = n / t, np.sqrt(np.maximum(n, 1.0)) / t

    def model(xx, a, mu, sig, b):
        return a * np.exp(-0.5 * ((xx - mu) / sig) ** 2) + b

    p0 = [max(rate.max() - np.median(rate), 1e-3), x[int(np.argmax(rate))], 0.07, float(np.median(rate))]
    try:
        popt, pcov = curve_fit(model, x, rate, p0=p0, sigma=err, absolute_sigma=True, maxfev=20000)
    except Exception:
        return None, None
    if not np.all(np.isfinite(pcov)):
        return None, None
    return float(popt[1]), float(np.sqrt(pcov[1, 1]))


def test_nov20_real_run_replay_if_available():
    replay_root = os.environ.get("GRATING_REPLAY_DIR")
    if not replay_root or not os.path.isdir(replay_root):
        pytest.skip(
            "GRATING_REPLAY_DIR is not set (or does not exist); "
            "point GRATING_REPLAY_DIR to real 2026-11-20 run folders to run replay verification."
        )

    # Known 2026-11-20 survey reference runs & gates (AGENT_GUIDE.md §4)
    reference_runs = [
        ("run_20261120_152017_survey", (3.50, 4.30), 12625.182),
        ("run_20261120_102249_survey", (4.30, 5.00), 12624.889),
        ("run_20261120_132814_survey", (5.00, 5.60), 12624.609),
    ]
    checked = 0
    for run_name, gate_us, expected_mu in reference_runs:
        run_path = os.path.join(replay_root, run_name)
        if not os.path.isfile(os.path.join(run_path, "events.csv")):
            continue
        res = replay_events_csv(run_path, gate_us=gate_us, lag_s=0.75, bin_width=0.01)
        assert res["n_events"] > 0
        assert res["dwell_up"].sum() > 0.0
        assert res["dwell_down"].sum() > 0.0
        assert len(res["spectrum_up"]) <= 1204
        assert len(res["spectrum_down"]) <= 1204
        # Peak rate bin near expected line center
        peak_wn = float(res["centers"][int(np.argmax(res["rate_both"]))])
        assert abs(peak_wn - expected_mu) < 0.15
        # Up and down sweeps, fitted apart, agree at the best wavemeter lag (per-run refit 0.5 - 1.3 s)
        best = None
        for lag in (0.5, 0.65, 0.75, 0.85, 0.95, 1.05, 1.15, 1.3):
            r = replay_events_csv(run_path, gate_us=gate_us, lag_s=lag, bin_width=0.01)
            mu_up, e_up = _fit_line(r["centers"], r["counts_up"], r["dwell_up"], expected_mu)
            mu_dn, e_dn = _fit_line(r["centers"], r["counts_down"], r["dwell_down"], expected_mu)
            if mu_up is None or mu_dn is None:
                continue
            d, e = abs(mu_up - mu_dn), float(np.hypot(e_up, e_dn))
            if best is None or d < best[1]:
                best = (lag, d, e, 0.5 * (mu_up + mu_dn))
        assert best is not None, f"{run_name}: no up/down fit converged"
        lag, d, e, mu = best
        assert d < max(0.02, 2.0 * e), f"{run_name}: up-down {d:.3f} cm-1 (+-{e:.3f}) at best lag {lag} s"
        assert abs(mu - expected_mu) < 0.03, f"{run_name}: mu {mu:.3f} vs {expected_mu:.3f}"
        checked += 1

    if checked == 0:
        pytest.skip(f"No 2026-11-20 reference survey folders found under {replay_root}")


# ---------------------------------------------------------------------------
# 8. Publisher Drop-Oldest Queue Backpressure, GratingApi & CLI Smoke Tests
# ---------------------------------------------------------------------------
def test_publisher_bounded_queue_drops_oldest_without_blocking():
    pub = GratingEpicsPublisher(prefix="TEST:", enabled=True, max_queue=16)
    # Do not start worker thread -> queue fills up immediately; enqueue must never block
    t0 = time.monotonic()
    for i in range(100):
        pub.enqueue("rate_5s", float(i))
    elapsed = time.monotonic() - t0
    assert elapsed < 0.2
    assert pub.dropped_overflow == 100 - 16
    assert len(pub._queue) == 16
    # Oldest dropped, newest 16 retained
    assert [v for _, v in pub._queue] == [float(i) for i in range(84, 100)]


def test_grating_api_headless_bridge_routes(tmp_path: Path):
    """Exercise grating_daq.api.GratingApi directly via its headless _DirectBridge."""
    from grating_daq.api import GratingApi
    from grating_daq.engine import RunRecorder, SharedState

    class _Spin:
        def __init__(self, lo, hi, val, dec):
            self._lo, self._hi, self._val, self._dec = lo, hi, val, dec

        def minimum(self):
            return self._lo

        def maximum(self):
            return self._hi

        def decimals(self):
            return self._dec

        def value(self):
            return self._val

        def setValue(self, v):
            self._val = v

    class _Radio:
        def __init__(self, checked):
            self._c = checked

        def isChecked(self):
            return self._c

        def setChecked(self, v):
            self._c = bool(v)

    class _GateRegion:
        def __init__(self, lo_s, hi_s):
            self._r = (lo_s, hi_s)

        def getRegion(self):
            return self._r

        def setRegion(self, r):
            self._r = tuple(r)

    class _Label:
        def __init__(self, txt):
            self._t = txt

        def text(self):
            return self._t

    class _FakeWin:
        def __init__(self, data_dir):
            self.data_dir = str(data_dir)
            self.mode_survey = _Radio(True)
            self.mode_park = _Radio(False)
            self.in_wn_lo = _Spin(10000, 20000, 12624.7, 5)
            self.in_wn_hi = _Spin(10000, 20000, 12625.6, 5)
            self.in_bin = _Spin(0.001, 1.0, 0.01, 4)
            self.in_minutes = _Spin(0, 1440, 0, 1)
            self.in_scan_vel = _Spin(0.0001, 0.002, 0.001, 5)
            self.in_park = _Spin(10000, 20000, 12625.2, 5)
            self.in_deadband = _Spin(0.01, 0.1, 0.03, 4)
            self.gate_region = _GateRegion(3.5e-6, 4.3e-6)
            self.lbl_status = _Label("RUNNING (survey)")
            self.bg_gate_us = None
            self.release_delay_ms = DEFAULT_RELEASE_DELAY_MS
            self.stream_counters = AppSequenceCounters()
            self.tagger = object()
            self.threads = [object()]
            self.park = None
            self.run_mode = "survey"
            self.state = SharedState(12624.7, 12625.6, 0.01)
            self.state.gate = (3.5e-6, 4.3e-6)
            self.recorder = RunRecorder("survey", {"mode": "survey"}, data_dir=self.data_dir)
            self.stream = RunStreamAggregator(
                mode="survey",
                run_dir=self.recorder.dir,
                wn_lo=12624.7,
                wn_hi=12625.6,
                gate_s=self.state.gate,
                counters=self.stream_counters,
                start_time=1700002000.0,
            )
            self.recorder.stream = self.stream
            self.stream.add_event(1700002000.5, 3.9e-6, sweep_dir=1)
            self.stream.poll(now=1700002003.5)
            self.last_run = None

    win = _FakeWin(tmp_path)
    api = GratingApi(win, port=0)
    try:
        st = api.handle("GET", "/status", {}, {})
        assert st["owns_tagger"] is True
        assert st["sec_seq"] == 1
        assert st["last_sec"]["gated"] == 1

        # Gate update + bg gate + D shift via GratingApi
        gres = api.handle(
            "POST",
            "/gate",
            {},
            {"lo_us": 503.5, "hi_us": 504.3, "bg_lo_us": 510.0, "bg_hi_us": 515.0, "release_delay_ms": 18.5102},
        )
        assert gres["ok"] is True
        assert win.bg_gate_us == (510.0, 515.0)
        assert win.release_delay_ms == pytest.approx(18.5102)

        # Structured marker via GratingApi
        mres = api.handle(
            "POST",
            "/marker",
            {},
            {"request_id": "r1", "command": "tof.set_gate", "old": [3.5, 4.3], "new": [503.5, 504.3]},
        )
        assert mres["ok"] is True

        # /seconds & /run_summary via GratingApi
        run_id = win.recorder.run_id
        sres = api.handle("GET", "/seconds", {"run_id": [run_id], "from_seq": ["1"], "to_seq": ["1"]}, {})
        assert len(sres["seconds"]) == 1
        assert sres["seconds"][0]["seq"] == 1
        rsum = api.handle("GET", "/run_summary", {"run_id": [run_id]}, {})
        assert rsum["ok"] is True and rsum["run_id"] == run_id
    finally:
        win.recorder.close()


def test_review_fixes_seconds_csv_retry_late_buckets_close_and_markers(tmp_path: Path):
    """2026-12-07 review: a failed seconds.csv write keeps the rows and the callbacks; late data never
    leaks a bucket; close() always saves the lag spectra; marker payloads are bounded; the simulator
    never publishes into the live PV server."""
    from grating_daq.api import ApiError, format_marker_payload

    t0 = 1700000000.0
    got = []
    agg = RunStreamAggregator(
        mode="survey", run_dir=str(tmp_path / "run_x_survey"), wn_lo=12624.7, wn_hi=12625.6,
        gate_s=(3.5e-6, 4.3e-6), counters=AppSequenceCounters(), start_time=t0, sec_emit_lag_s=2.0,
        on_sec=lambda arr, rec: got.append(rec["seq"]),
    )
    for k in range(30):
        agg.add_sample(t0 + k * 0.1, 12625.0 + 0.001 * k, sweep_dir=1, park_in_band=None, dt=0.1)
    agg.add_event(t0 + 0.5, 3.9e-6)

    real_append = agg._append_seconds_csv

    def locked(rows):
        raise PermissionError("seconds.csv is open in Excel")
    agg._append_seconds_csv = locked
    agg.poll(now=t0 + 6.0)
    assert got, "on_sec must still run when the CSV write fails"
    owed = len(agg._unwritten_rows)
    assert owed == len(got)
    agg._append_seconds_csv = real_append
    agg.poll(now=t0 + 7.0)
    assert agg._unwritten_rows == []
    assert [r["seq"] for r in read_seconds(agg.run_dir)] == got

    # late event for an already emitted second: counted, not kept
    n_buckets = len(agg._buckets)
    agg.add_event(t0 + 0.7, 3.9e-6)
    assert agg.late_items >= 1 and len(agg._buckets) == n_buckets

    # close() saves the lag spectra even when the final flush fails
    agg._append_seconds_csv = locked
    agg.close(now=t0 + 9.0)
    assert any(name.startswith("spectrum") or "lag" in name for name in os.listdir(agg.run_dir))

    # markers: long structured payloads refused
    with pytest.raises(ApiError):
        format_marker_payload({"command": "x", "old": "a" * 3000, "new": 1})
    assert format_marker_payload({"command": "laser.park_target", "old": 1.0, "new": 2.0})[0] == "laser.park_target"

    # simulator: never the real API port, never the live PV server
    with pytest.raises(ValueError):
        SimGratingDAQ(port=0, epics_enabled=True, ca_addr="127.0.0.1:5066")
    with pytest.raises(ValueError):
        SimGratingDAQ(port=0, epics_enabled=True, ca_addr=None)
    from grating_daq import sim_daq
    with pytest.raises(SystemExit):
        sim_daq.main(["--port", "8720"])


def test_sim_daq_cli_smoke(tmp_path: Path):
    port = _free_port()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "grating_daq.sim_daq",
            "--port",
            str(port),
            "--data-dir",
            str(tmp_path),
            "--time-scale",
            "20",
            "--isotope",
            "34S",
        ],
        cwd=str(REPO_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        base = f"http://127.0.0.1:{port}"
        assert _wait_until(
            lambda: _try_status(base), timeout=8.0, interval=0.1
        ), "CLI SimGratingDAQ did not become ready"
        code, st = _http_json(f"{base}/status")
        assert code == 200 and st["running"] is False and st["owns_tagger"] is True
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except Exception:
            proc.kill()


def _try_status(base: str) -> bool:
    try:
        code, _ = _http_json(f"{base}/status")
        return code == 200
    except Exception:
        return False

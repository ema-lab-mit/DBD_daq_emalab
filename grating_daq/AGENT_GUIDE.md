# Agent guide: grating DAQ for resonance scans during beam optimization

DRAFT 2026-12-04. The values come from the 769 runs in `grating_daq/data/` (Oct 30 – Dec 4 2026, the QMF era).
Read `README.md` first for what survey and park mode do.

**How to drive it:** use the local HTTP API (§8), not mouse clicks. Each API call sets the same widgets an
operator sees, so §3's field rules apply to both. Laser health (inter-laser delay and pulse power) is in §9.

## 1. Your job and the metric

You control the beamline (transport voltages) and use this program to move the grating laser. The goal is the
best **resonance SNR** for one isotope at a time, starting with ³²S. The loop is:

1. **Reference survey.** Measure SNR before you change anything (the baseline).
2. **Park on the line, then optimize.** Park on resonance and tune the beam on the live gated rate.
3. **Check on/off.** Intermittent on- and off-resonance parks show whether signal *above background* went up,
   not just total counts.
4. **Re-survey.** Repeat the reference survey with identical settings and fit SNR. Keep a change only if SNR
   went up beyond the run-to-run scatter.

**SNR definition** (proposed, confirm with Jackson):
- From a pair of parks: `SNR = (R_on − R_off) / sqrt(R_on/T_on + R_off/T_off)`. R is the gated rate (counts/s)
  and T is park live time.
- From a survey: the fitted line amplitude divided by its 1σ error. Fit a Gaussian plus a constant background,
  with Poisson errors on gated counts per dwell bin, after lag correction (§6).
- Always also report `SNR/√(hours)`, so runs of different length compare fairly.

## 2. Preconditions (check, don't fix; ask the operator)

- The grating app is running on EMALAB_01 (window title "Grating Ti:sa DAQ -- survey & park"). If not, launch
  it from the repo root: `$env:EPICS_CA_ADDR_LIST="10.54.6.1"; python grating_daq/main.py`.
  **Never run the main DBD DAQ at the same time**: both would own the tagger.
- On the laser-lab PC (10.54.6.1), `grating_controller.py` (:8000) and the wavemeter IOC
  (`LaserLab:wavenumber_3`) must be up. **Never kill python processes on that PC.**
- The wavemeter updates about every 0.7 s. The `wn:` label changes about once a second.
- Beamline in resonance configuration:
  - **u2 = 2000 V.** The signal is neutrals; u2 removes the ions. Never lower u2 during a resonance run.
  - The laser is on.
  - The QMF is set to the isotope's mass (§4). Compare against
    `IonSource/full_beamline/build/setup_snapshots/resonance_setup_20261130.json`.
- SUGUI snapshot rows are copied into `<run>/sugui_snapshot.csv` automatically while a run is going. Every beam
  setting is therefore recorded with the data.

## 3. The GUI, field by field

| Field | Meaning | Rule |
|---|---|---|
| Survey / Park radio | mode | Choose before START. Mode cannot change mid-run: STOP, switch, START. |
| Survey wn low / high | sweep bounds (cm⁻¹) | Survey only. In park mode the app uses target ± 0.25 itself. |
| Spectrum bin | live-display bin (cm⁻¹) | **0.0100** always. Events are saved unbinned; analysis rebins. |
| Scan time (min, 0=inf) | auto-stop | Survey: wall-clock minutes. Park: **live** minutes (only time inside the deadband counts). 0 = runs until STOP. |
| Scan velocity (units/s) | survey glide speed | **0.00050** always. The controller refuses < 0.001 and falls back to 0.001 u/s, which is about 0.1 cm⁻¹/s. |
| Park target wn | park setpoint | Can be changed mid-run: edit the field, then click **Update park target** (logged in markers.csv). |
| Park deadband | in-band tolerance | **0.0300**. 0.01 rarely settles: runs on 12-02 got 0–2 s of live time. |
| Relative-frequency checkbox | display only | Leave unchecked. |
| ToF gate (red region on the ToF plot) | live gating | **No numeric field.** Drag the two red edges. Check the `gate:` label after START. |
| NRI delay + Log NRI marker | lifetime marker | Not used in optimization runs. |

Fields are read **at START** (deadband and velocity included). The exception is the park target, through
Update park target.

The ToF gate affects only the live displays and `meta.json`. All events are saved **ungated**, so a wrong gate
loses nothing. Fix it by dragging; the live spectrum re-gates everything collected so far.

The status panel shows `RUNNING (mode)`, `wn:`, `events: N (gated M)`, `gated rate:`, `gate:`, `sweep dir:`,
`park live time: … (IN deadband | OUT -- not counting)`, and `data:` (the run folder).
Each run folder holds `events.csv`, `markers.csv`, `meta.json` (final gate and totals, written at STOP),
`spectrum.csv` (written at STOP) and `sugui_snapshot.csv`.

## 4. Per-isotope settings (from past runs)

Line positions below are where the app parks (raw wavemeter, about 10.1 keV beam). Lag-corrected centers
differ by ≤ 0.02 cm⁻¹ (§6).

| | **³²S** (start here) | ³⁴S | ³⁶S |
|---|---|---|---|
| QMF (operator sets) | cmd 30.5, ΔM 4.3, resolving | cmd 32.5, ΔM 4.3 | cmd ≈ 34.5 (34.25–34.75), ΔM 4.2 |
| ToF gate (µs) | **3.50 – 4.30** | **4.30 – 5.00** | **5.00 – 5.60** (fixed, Jackson 11-10) |
| Reference survey bounds | **12624.70 – 12625.60** | 12624.40 – 12625.30 | 12624.30 – 12624.90 |
| Reference survey time | **10 min** | 60 min | 120 min (only about 10–60 gated counts on the line) |
| Park target (5P2) | **12625.20** | 12624.90 | 12624.60 |
| Off-resonance park | 12625.50 | 12625.25 | 12624.30 |
| Park time per point | 2–5 min | 10–30 min | 60–120 min |
| Deadband / bin / velocity | 0.03 / 0.01 / 0.0005 | same | same |
| Broad survey (all three 5P lines) | 12623.60 – 12627.40, 45 min | 12624.50 – 12626.80, 45–120 min | not useful |
| Typical gated rates (Nov surveys/parks) | on line 25–65 /s, background 4–7 /s | on line 3–5 /s, background 0.3–0.7 /s | on line ~0.02 /s, background ~0.001 /s |

³²S reference runs to copy: `run_20261120_152017_survey`, `run_20261204_144327_park`.
³⁴S: `run_20261120_102249_survey`, `run_20261120_153123_park`. ³⁶S: `run_20261120_132814_survey`,
`run_20261120_161306_park`. Other lines (fundamental setpoints, ³²S): 5P1 12623.91, 5P3 12626.77. ³⁴S 5P3 parks
used 12626.50.

**Switching isotope:**
1. STOP.
2. The operator sets the QMF and you confirm it on the SUGUI QMF card.
3. Drag the ToF gate.
4. Enter the bounds and target.
5. Start from that isotope's last good transport tune.
6. Take a new reference survey before optimizing.

## 5. ³²S procedure

1. **Baseline survey.**
   - Survey mode with: low 12624.70, high 12625.60, bin 0.01, time 10, velocity 0.0005, deadband 0.03.
     Gate 3.50–4.30.
   - START and confirm `gate: 3.50 -- 4.30 us` and that `sweep dir:` alternates.
   - It stops by itself after 10 min. Record the run folder.
   - Compute the baseline SNR (§6). **Pass check:** peak at about 12625.2 and peak/background ≥ 3.
     Otherwise stop and ask.
2. **Park on resonance.**
   - Park mode with: target 12625.20, deadband 0.03, time 0 (you will STOP).
   - START, then wait for `IN deadband`. That usually takes under 3 min. If it isn't in band after 10 min,
     STOP and ask.
3. **Optimize while parked.**
   - Objective: the gated rate (`gated rate:` label, or the gate count from `events.csv`) averaged over
     ≥ 60 s of **live** time per setting. At about 3–50 /s on line, 60 s gives ±2–13 %.
   - The source drifts by up to about 1.6× in 30 min. Re-measure a fixed reference setting every 2–3 points
     and score each point relative to its neighbouring references.
   - Only score time spent `IN deadband`. Discard any interval that contains an OUT period or a re-park.
4. **On/off check** every about 15 min or after a kept change:
   - Park on 12625.50 (off resonance) for 2–5 min live, then back on 12625.20.
   - Use **Update park target** rather than restarting, then compute the park-pair SNR.
5. **Re-survey.** Repeat step 1 with identical fields. Keep the new tune only if survey SNR/√h improved by more
   than the scatter between two surveys at the same tune. Measure that scatter once at the start: take two
   back-to-back baseline surveys.

## 6. Analysis notes

- **Wavemeter lag.** Event wn tags lag the true wn by about 0.75 s (0.7–1.24 s per run). Surveys therefore
  shift centers by −v·τ, about 0.075 cm⁻¹. For centers and survey SNR use
  `python grating_daq/analyze_survey.py RUN_DIR --gate 3.50,4.30 --bin 0.02 --lag 0.75` (it keeps up and down
  sweeps separate) or `lagfix_centers.py`. Don't fit the live `spectrum.csv` for centers.
- Parks are unaffected by the lag. The off-resonance rate is the background; nothing needs subtracting from
  the gate.
- A survey SNR fit script does not exist yet (TODO: `snr_fit.py`).

## 7. Stop and ask a human if

- The `wn:` label turns red: **WAVEMETER FROZEN**. The laser is held automatically; the WLM needs a restart on
  the laser-lab PC.
- wn jumps by about 6.5 cm⁻¹ steps. That is a Ti:Sa mode hop.
- The DAQ goes silent right after "Connecting". The grating server is wedged.
- The park stays OUT for > 10 min, or survey edges stall for > 1 min.
- The gated rate drops to background and stays there. Check that the laser is on, u2 = 2000, the QMF setting
  and the beam (FC/MagneTOF) before changing anything else.

**Never change:** `settings.json` grating constants (`wn_per_unit` 210, `survey_wn_per_unit` 70), u2,
QC/RFQ timing, or anything on the laser-lab PC.

## 8. Control API (`grating_daq/api.py`)

The running GUI listens on `http://127.0.0.1:8720` (port from `GRATING_API_PORT`; set it to 0 to disable).
If `GRATING_API_TOKEN` is set, send the header `X-Grating-Token: <token>`. JSON goes in and JSON comes out;
errors return `{"ok": false, "error": ...}` with HTTP 400 (bad value), 401, 404, 409 (wrong state) or 503
(GUI busy).

| Call | Does |
|---|---|
| `GET /status` | `running`, `mode`, `fields`, `gate_us`, `wn`, `wm_stale`, `sweep_dir`, `park_in_band`, `park_live_s`, `total_events`, `gated_events`, `gated_current_gate`, `rate_5s`, `elapsed_s`, `run_dir`, `last_run`. |
| `POST /config {fields}` | Set fields while idle. `park_target` and `gate_us` can also be set while running. |
| `POST /start {fields}` | Optional fields, then START. Returns `run_dir`. |
| `POST /stop` | STOP. Returns `last_run` (dir, reason, totals, gate, live time). |
| `POST /park_target {"wn": x}` | Same as Update park target: moves the running park and logs a marker. At most 2.5 cm⁻¹ per call. |
| `POST /gate {"lo_us": a, "hi_us": b}` | Moves the red gate (any time). |
| `GET /spectrum` | Live spectrum of visited bins: `wn`, `dwell_s`, `gated`, `rate_hz`. Not lag-corrected. |
| `GET /tof?bin_ns=50` | ToF histogram of the current run (use it to check the gate). |
| `POST /marker {"label": "note", "value": "..."}` | Writes a note into markers.csv, e.g. "tune 7 applied". |

**Fields:**
- `mode` is `"survey"` or `"park"`.
- The other fields are `wn_lo`, `wn_hi`, `bin`, `scan_minutes`, `scan_velocity`, `park_target`, `deadband` and
  `gate_us` (`[lo, hi]`).

**Guards:**
- Values outside a field's GUI range are refused, as are values with more decimals than the field shows.
  Scan time has one decimal, so 0.02 min is refused rather than silently becoming 0 (= run forever).
- The survey span is limited to 6 cm⁻¹.
- Idle-only fields return 409 while running.

**Scoring a park window:** read `/status` at the start and end of the window.
`rate = Δgated_events / Δpark_live_s`. In park mode both counters only advance while IN the deadband, so
OUT time is excluded automatically. `gated_events` uses the gate in force when each event arrived, so don't
move the gate inside a scoring window. A timed run stops by itself: `running` goes false and
`last_run.reason == "scan_time"`.

Example: the ³²S baseline survey, then a park.
```
POST /start {"mode":"survey","wn_lo":12624.70,"wn_hi":12625.60,"bin":0.01,"scan_minutes":10,
             "scan_velocity":0.0005,"deadband":0.03,"gate_us":[3.50,4.30]}
... poll GET /status every 10-30 s until running == false ...
POST /start {"mode":"park","park_target":12625.20,"deadband":0.03,"scan_minutes":0}
```

## 9. Inter-laser delay and pulse power (read-only for you)

One photodiode sees both laser pulses on scope channel C4. SUGUI's `laser_delay` system fits one shot every
10 s. **Pulse 1** is the earlier pulse and **pulse 2** comes about 100 ns later.

**Live (SUGUI):** `GET http://127.0.0.1:8600/api/state`, then `systems.laser_delay.pd`:
- `delay_ns`, `err_ns`: the last good shot, pulse peak to pulse peak (about 100 ns; fit ±0.2–1 ns).
- `avg.mean_ns`, `avg.std_ns`: mean and spread of the last 6 shots. Shot jitter is about 5–12 ns, so use the
  mean.
- `peaks[i].height_mv`: pulse heights in time order. Typical values are pulse 1 ≈ 13 mV and pulse 2 ≈ 5.5 mV.
- `ok`, `good_ts`, `clipped` (pulses that hit the scope rail), `snr`.
- `hist`: recent shots as `[ts, delay_ns, err_ns, n_clipped]`.
- The delay *setting* (QC channel A on the laser-lab PC) is at `systems.laser_qc` channel A, `extra.delay` in
  seconds. The NRI Merion trigger is channel E.

**Logged (snapshot CSV and per-run `sugui_snapshot*.csv`, about 0.35–2 s rows, sample-and-hold):**
- `laser_delay_ns`, `laser_delay_mean_ns`, `laser_delay_std_ns`, `laser_delay_err_ns`, `laser_delay_edge_ns`
  (half-rise delay, about 2–15 ns shorter), `laser_delay_clipped`, `laser_delay_t` (shot time).
- `laser_delay_p1_mV`, `laser_delay_p2_mV`: pulse heights, logged since 2026-12-04 16:54.
- `laser_qc_A_delay_s`.
- The same names exist as EPICS PVs `SUGUI:<column>` on CA port 5066. The two `_mV` PVs exist only after the PV
  database is regenerated.

**Relative pulse power:**
- Use a reference: the median height over the baseline survey, or the first 5 min of a run.
- `P_rel(t) = median(height over ≥ 6 shots around t) / reference`, per pulse. Drop shots with
  `laser_delay_clipped != "0"` and repeated `laser_delay_t` values (rows repeat the last shot).
- Peak height tracks pulse energy only while the pulse shape stays the same. Treat it as a relative monitor,
  not an absolute power.

**How to use it in the loop:**
- Record the mean delay and both P_rel values for every survey and park.
- If either pulse's P_rel moved by more than about 15 %, or the mean delay moved by more than about 10 ns,
  between a baseline and a re-survey, the SNR change is not a beam-tuning effect. Note it and re-take the
  baseline instead of crediting the tune.
- **Do not change the delay.** POST `/api/laser_delay/delay_target` moves the laser-lab QC and is the
  operator's call.

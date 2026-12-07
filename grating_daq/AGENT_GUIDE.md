# Agent guide: grating DAQ and the resonance SNR

Rewritten 2026-12-06 for the DGX orchestrator; it replaces the 2026-12-04 draft. The numbers come from the runs in
`grating_daq/data/` (2026-10-30 to 2026-12-06, the QMF era) and the beamline logbooks. Read `README.md` first
for what survey and park mode do.

**Interfaces.** The DGX reaches the lab only through EPICS: read-only status and stream PVs, and signed mailbox
commands. Those are specified in the Claude doc "DGX control of the grating DAQ: EPICS spec"
(https://claude.ai/artifact/DFQELxoXypSiSwWFnuxUci). They are planned, not built; Jose builds them. Today only
the local HTTP API (§12) exists, on EMALAB_01, for localhost callers. This guide uses the mailbox command names,
with the local route beside them where there is one.

## 1. Your job

You are the orchestrator, and you decide how to scan. Your objective is the **SNR of a Gaussian fit to the
resonance, per hour of beam**, one isotope at a time, starting with ³²S.

Inside the lab limits (§6) you choose:
- survey ranges, sweep speed and run lengths;
- park points, deadband and the on/off split;
- the ToF gates and the transport voltages;
- u2, the RFQ release time D and accumulation N, and the inter-laser delay;
- the order of isotopes.

The lab PC only checks limits, writes a marker for every change, and holds when you go silent.

## 2. The metric

**SNR.** Fit gated counts against wavenumber:
- **Data:** gated counts and live time in 0.01 cm⁻¹ bins, wavemeter lag corrected (§9). Both sweep directions go
  in one fit.
- **Model:** r(x) = B + A·exp(−(x − μ)²/(2σ²)), in counts/s.
- **Fit:** Poisson maximum likelihood, minimizing Σ[λᵢ − nᵢ·ln λᵢ] with λᵢ = r(xᵢ)·tᵢ. Never least squares:
  ³⁶S bins hold 0 or 1 count.
- **SNR = A/σ_A.** σ_A comes from the inverse Hessian of the negative log-likelihood. When the line holds fewer
  than about 100 counts, use the profile likelihood instead: the lower half-width of the ΔNLL = 0.5 interval.

SNR ≥ 5 is a detection. **A nice fit** is SNR ≥ 10 with every check below passing:
1. **Width.** σ between 0.045 and 0.11 cm⁻¹. The instrument width is 0.072.
2. **Coverage.** Live time on both flanks out to μ ± 2.5σ, and at least 10 % of the run's live time 4σ or more
   from μ (wings or the off-resonance point). Without it, B is extrapolated, not measured.
3. **Goodness of fit.** Deviance per degree of freedom ≤ 2. If the line holds fewer than 100 counts, simulate
   200 Poisson data sets from the fitted model and refit each; the observed deviance needs p ≥ 0.01.
4. **Lag.** Fitted apart, up and down sweeps agree on μ within 3σ_μ or 0.02 cm⁻¹. If they don't, refit with the
   lag between 0.5 and 1.3 s, keep the lag where they agree, and record it.
5. **Drift.** The all-events rate stays within ±25 % of its run mean in 2-min blocks. If it doesn't, normalize
   the gated counts to it before fitting, and report both fits.

**Planning numbers:**
- **Figure of merit:** FOM = SNR/√h, where h is the hours of live time in the fit. Compare designs and tunes by
  FOM, never by raw SNR. FOM depends on the design, so compare tunes only between runs with the same design.
- **Time to a target:** a run of T hours at SNR s needs about T·[(S/s)² − 1] more hours to reach SNR S.
- **Park pairs**, a quick check and not a fit: Z = (R_on − R_off)/√(R_on/T_on + R_off/T_off), with rates R in
  counts/s and live times T in s. The best split is T_on/T_off = √(R_on/R_off).

## 3. What the past runs say

From Poisson fits of the 2026-11-20 reference runs, with the 0.75 s lag corrected:
- **Line shape.** The line is a clean Gaussian. σ = 0.072 cm⁻¹ (FWHM 0.17 cm⁻¹, 5.1 GHz) for ³²S and ³⁴S, and
  0.062 ± 0.009 for ³⁶S. ³²S has a weak low-wavenumber tail: 25 % over the Gaussian at μ − 0.15.
- **Narrow surveys win.** A survey over μ ± 3σ gives 1.4× the FOM of the reference surveys, which spend most of
  their time on the baseline. That halves the time for the same SNR.
  - Spending 10 to 25 % of the time at the off-resonance point costs nothing and pins B.
  - A three-point park (μ and μ ± 1.2σ, equal times) plus 10 % off is as good as the narrow survey.
- **On/off pairs.** A pair alone gives 1.6× the amplitude significance but no line shape. It checks that a line
  is there; it does not replace the fit.
- **Locate first.** The narrow design needs μ to about ±σ. After a change of beam energy, isotope or tune, run the
  reference survey first. At 5 kV the ³²S line sat near 12621.975, 3.2 cm⁻¹ away (2026-03-24).
- **Drift costs FOM.** The ³⁴S reference survey reached 29/√h where Poisson counting allows 47. The loss came
  from source drift and uneven dwell.
- **Where the time goes.** ³²S and ³⁴S reach SNR 10 in seconds to minutes. ³⁶S gave 4 to 5/√h, about 4 h to
  SNR 10 at the 2026-11-20 beam, so the campaign's time goes to ³⁶S and to the beam that feeds it.
- **Today's beam.** On 2026-12-06 the ³²S park ran at about 170 gated events/s, about 2.3× the 2026-11-20 peak.
  FOM grows about as the square root of the rate.

## 4. Per-isotope settings

| | **³²S** (start here) | ³⁴S | ³⁶S |
|---|---|---|---|
| QMF (operator sets) | cmd 30.5, ΔM 4.3, resolving | cmd 32.5, ΔM 4.3 | cmd ≈ 34.5 (34.25–34.75), ΔM 4.2 |
| ToF gate (µs of flight) | **3.50 – 4.30** | **4.30 – 5.00** | **5.00 – 5.60** (fixed, Jackson 11-10) |
| Line center μ (cm⁻¹, 11-20 fit) | 12625.182 | 12624.889 | 12624.609 ± 0.012 |
| Width σ (cm⁻¹) | 0.072 | 0.072 | 0.062 ± 0.009 |
| Background B / amplitude A (1/s, 11-20) | 6.0 / 68 | 0.31 / 5.4 | 0.0016 / 0.032 |
| Park target, on the line | 12625.18 | 12624.89 | 12624.61 |
| **Off-resonance park** | **12625.55** | **12624.50** | **12624.25** |
| Reference survey (to locate the line) | 12624.70 – 12625.60, 10 min | 12624.40 – 12625.30, 60 min | 12624.30 – 12624.90, 120 min |
| Narrow survey (μ ± 3σ) | 12624.97 – 12625.40 | 12624.67 – 12625.11 | 12624.40 – 12624.82 |
| FOM per √h: reference survey → narrow | 155 → 233 | 29 → 67 | 4.3 → 5.2 |
| Time to SNR 10, narrow, 11-20 rates | under 10 s | about 1.5 min | about 3.7 h |
| Broad survey (all three 5P lines) | 12623.60 – 12627.40, 45 min | 12624.50 – 12626.80, 45–120 min | not useful |

**Wavenumbers.** All wavenumbers are raw wavemeter readings of the Ti:Sa fundamental at about 10.1 keV beam
energy. Line centers move with the beam energy, so re-center from your latest fit.

**Off-resonance points.** Each sits 5σ or more from its line, on the side away from the lighter isotopes:
- ³²S leaks into the ³⁴S gate at 12625.19, about 0.08/s.
- ³⁴S can leak into the ³⁶S gate near 12624.89. For the same reason, keep the ³⁶S narrow survey below 12624.82.
- ³²S has a low-side tail.

Each off point is within 2.5 cm⁻¹ of its line, so one `laser.park_target` reaches it. Other ³²S lines are 5P1
at 12623.91 and 5P3 at 12626.77; ³⁴S 5P3 parks used 12626.50. Keep off points away from all of them.

**Reference runs:**
- ³²S: `run_20261120_152017_survey`, `run_20261204_144327_park`.
- ³⁴S: `run_20261120_102249_survey`, `run_20261120_153123_park`.
- ³⁶S: `run_20261120_132814_survey`, `run_20261120_161306_park`.

**Switching isotope:** `isotope.switch`, which an operator approves. It stops the run and sets the QMF mass, both
gates, the laser window and the scan defaults. Then start from that isotope's last good transport tune, and
locate the line before you narrow.

## 5. Default strategy

Change it whenever the numbers say so.

1. **Check.** The gates agree, u2 = 2000 V, the wavemeter is live, both laser pulses are present, the delay is
   inside its window, and the MagneTOF all-event rate is well under 300/s.
2. **Locate.** Run the reference survey until SNR ≥ 5. Skip it when today's runs already put μ within ±σ.
3. **Refine.** Run a narrow survey over μ ± 3σ, long enough for several legs each way (a leg takes about 30 s).
   Add 10 to 25 % of the time parked at the off point, either as a separate short park run or as parks at the
   start and the end.
4. **Score and forecast** every 10 min from the stream PVs. Stop at a nice fit, or when the forecast passes the
   time budget you set for that isotope.
5. **Raise the rate between runs**, one change at a time:
   - **Tune on the resonance.** Park on the line; ³²S or ³⁴S works as a proxy, then confirm on ³⁶S. Score each
     transport setting from in-band seconds, with at least 60 s live per setting. The source drifts by up to
     about 1.6× in 30 min, so re-measure a fixed reference setting every 2 to 3 points.
   - **Tune on ions.** Lower u2 (§6) and score on the MagneTOF with no laser run going. Put u2 back to 2000 V
     before any resonance run.
   - **Timing and delay.** D, N and the inter-laser delay (§6).

   Keep a change only if the next run with the same design beats the last one's FOM by more than the run-to-run
   scatter. Measure that scatter once per session with two back-to-back runs at identical settings.
6. **Laser health (§10).** If either pulse height moved by more than about 15 %, or the delay mean by more than
   about 10 ns, between two runs you compare, the FOM change is not the beam's. Repeat the reference.
7. **Next isotope.**

## 6. What you may set, and the limits

The lab server enforces these limits. Widening any of them takes Jackson's OK.

| Knob | Mailbox command (local route) | Limits |
|---|---|---|
| Survey | `laser.survey` (`POST /start`, mode survey) | Bounds inside the isotope's window, span ≤ 6 cm⁻¹, bin 0.01, `scan_velocity` ≤ 0.002 units/s. Idle only; each run gets a new folder. |
| Park | `laser.park` (`POST /start`, mode park), `laser.park_target` (`POST /park_target`) | Deadband 0.02 – 0.05 cm⁻¹ (default 0.03). The target moves at most 2.5 cm⁻¹ per call. |
| ToF gates | `tof.set_gate` (`POST /gate`, plus SUGUI's MagneTOF gate) | Given in flight time, 0 ≤ lo < hi ≤ 20 µs; the lab adds the D shift (card time = flight time + (D − 18.0102 ms)), so the DAQ and SUGUI get raw card time, 0 – 1600 µs. The background gate must not overlap. Both gates move together. |
| Transport voltages | `set_voltages`, `set_operating_point`, `bracketed_probe`, `reference_check`, `acquire_science` | The 18 channels, inside `lab_server.json`. |
| u2 | `beam.set_u2` | 0 – 2000 V (hard maximum in code), no step cap. Never an optimizer knob. The 300 events/s cap guards it. Lowering u2 below 2000 V needs a run that is recording (start the park first), so the cap sees a fresh rate every second; it is refused when the rate is already over the cap. When the run ends with u2 lowered by the harness, the lab puts u2 back to 2000 V (a `watchdog` marker and a `u2_restored` event). |
| Release D, accumulation N | `timing.set_release` | D 18.0102 – 19.5 ms; N 1 – 500. |
| Inter-laser delay | `laser.set_delay` (SUGUI `/api/laser_delay/delay_target`) | 70 – 250 ns peak to peak, at most 50 ns per command, at least 3 fresh photodiode shots (about 30 s) between commands. |
| Notes | `daq.marker` (`POST /marker`) | Text ≤ 500 characters, the whole marker ≤ 2000. Allowed while paused, like `laser.stop`, `daq.get_seconds` and `daq.run_summary`; every other resonance command is refused while paused. |

**Sweep speed.** The controller runs any `scan_velocity` below 0.001 units/s at 0.001, so 0.0005 and 0.001 sweep
alike. The grating moves stick-slip either way (§9). Faster sweeps give more legs per run, which averages drift,
but they smear the line through the wavemeter lag.

**Gates.** Never move a gate inside a scoring window. Choose gates from the ToF peak (§9), not by maximizing the
SNR of the same data.

### u2

The signal is neutrals; u2 (`iseg/u2`, the deflector after the CEC) removes the ions. Below full deflection,
ions reach the same gate and the run is marked as mixed.

Full deflection depends on the tune after the RFQ. On 2026-11-02 the ion edge sat near 150 V for the morning's
³⁶S tune. After that evening's Bend1-In change it sat between 335 and 275 V, with ³⁴S going from 0 to 28/s
across that step.

**Staircase.** Measure full deflection before tuning on ions, and again after any change to the optics after the
RFQ:
1. Put the laser at the isotope's off-resonance point. Count the isotope's gate and all events.
2. Step u2 down: 2000, 1000, 600, 450, 400 V, then in 20 V steps, then in 5 V steps once the gated rate passes
   twice its value at 2000 V. Hold 30 to 60 s per step.
3. Stop at your target ion rate, or when the all-event rate nears the cap. Above 300 events/s the lab server
   sets u2 back to 2000 V and pauses.
4. The edge is the highest u2 whose gated rate beats the 2000 V rate by 3σ. Full deflection is the edge plus
   100 V. Write both into a marker.

**Mass-36 ion work** (2026-11-02):

| u2 (V) | ³⁶S (1/s) | All events (1/s) |
|---|---|---|
| 150 | 0.12 | |
| 120 | 3.2 | 22 |
| 90 | 5.7 | 61 |
| 0 | about 6 | about 88 |

³⁶S saturates near u2 90; the rest of the total is other masses. u2 120 was the working value.

### D and N

The ToF clock starts at a fixed ~18.005 ms after T0, and ions leave on D's leading edge. Every gate is therefore
window + (D − 18.0102 ms); the DAQ range reaches about 2000 µs.

**D.** Any D from 18.0102 to 19.5 ms gave the same ³⁶S rate within ±15 % (2026-11-04). At or below 18.000 ms,
nothing is seen. D is not a rate lever with one release per extraction.

**N.** Releasing on 1 of N shots stores ions without loss up to N = 500: about 10 s of storage and about 22 ³⁶S
per bunch. But N > 1 gives no S/B gain yet:
- The ToF gate still opens on the N − 1 empty cycles. The gain needs the lasers to fire only on release cycles
  and the DAQ to skip the empty ones.
- More ions per bunch pile up in the counter, which undercounts many ions per shot.

Leave N = 1 for resonance runs unless you are testing exactly that.

### Inter-laser delay

The photodiode delay (peak to peak, mean of 6 shots) sat at about 100 to 120 ns in November, with about 9 ns of
shot jitter.

The 2026-06-24 delay scan showed:
- The signal rises over about 50 ns as the pulses separate, and halves about 40 ns past its peak.
- NRI-only and grating-only backgrounds are flat in delay.

So scan in 10 to 20 ns steps around the current value. Most of the window above 150 ns only loses signal.
Lifetimes, for context: 6p ⁵P₂ 336(15) ns, ⁵P₃ 327(16) ns, ⁵P₁ 178(24) ns. If the photodiode fit fails after a
move, the lab server writes laser-lab QC channel A back to its last good value.

### Silence and hold

Write the heartbeat every second. After 10 min without a valid beat, the lab holds:
- Voltages, u2, timing and delay stay where they are.
- The running survey or park keeps recording to its own end; an open-ended park runs until you or a person stops
  it.
- A `dgx_silent` marker goes into the run.
- New commands are refused until your beats return.

Re-read the status before you act again.

## 7. Preconditions (check, don't fix; ask the operator)

- **App running.** The grating app runs on EMALAB_01; its window title is "Grating Ti:sa DAQ -- survey & park".
  An operator launches it from the repo root with
  `$env:EPICS_CA_ADDR_LIST="10.54.6.1"; python grating_daq/main.py`.
  **Never run the main DBD DAQ at the same time**: both would own the tagger.
- **Laser-lab PC** (10.54.6.1). `grating_controller.py` (:8000) and the wavemeter IOC (`LaserLab:wavenumber_3`)
  must be up. **Nothing on that PC is yours to restart.**
- **Wavemeter.** It updates about every 0.7 s; the `wn:` label changes about once a second.
- **Resonance configuration.**
  - u2 = 2000 V and the lasers on.
  - The QMF at the isotope's mass (§4).
  - Compare against `IonSource/full_beamline/build/setup_snapshots/resonance_setup_20261130.json`.
- **Snapshot.** SUGUI snapshot rows are copied into `<run>/sugui_snapshot.csv` while a run is going, so every beam
  setting is recorded with the data.

## 8. The GUI, field by field

Fields are read **at START**, deadband and velocity included. The one exception is the park target, which moves
through Update park target.

| Field | Meaning | Rule |
|---|---|---|
| Survey / Park radio | mode | Choose before START. Mode cannot change mid-run: STOP, switch, START. |
| Survey wn low / high | sweep bounds (cm⁻¹) | Survey only. In park mode the app uses target ± 0.25 itself. |
| Spectrum bin | live-display bin (cm⁻¹) | 0.0100. Events are saved unbinned; analysis rebins. |
| Scan time (min, 0=inf) | auto-stop | Survey: wall-clock minutes. Park: **live** minutes, counting only time inside the deadband. 0 runs until STOP. |
| Scan velocity (units/s) | survey glide speed | Up to 0.002. Anything below 0.001 runs at 0.001 (controller floor). |
| Park target wn | park setpoint | Can change mid-run: edit the field, then click **Update park target**. It is logged in `markers.csv`. |
| Park deadband | in-band tolerance | 0.02 to 0.05, default 0.03. 0.01 rarely settles: runs on 12-02 got 0–2 s of live time. |
| Relative-frequency checkbox | display only | Leave unchecked. |
| ToF gate (red region on the ToF plot) | live gating | No numeric field: drag the two red edges, or use `/gate`. Check the `gate:` label after START. |
| NRI delay + Log NRI marker | lifetime marker | Not used in resonance runs. |

**The gate.** It affects only the live displays, `meta.json` and the live counters. All events are saved
**ungated**, so a wrong gate loses nothing; the live spectrum re-gates everything collected so far.

**Status panel.** It shows `RUNNING (mode)`, `wn:`, `events: N (gated M)`, `gated rate:`, `gate:`, `sweep dir:`,
`park live time: … (IN deadband | OUT -- not counting)` and `data:` (the run folder).

**Run folder.** Each holds `events.csv`, `markers.csv`, `meta.json` (final gate and totals, written at STOP),
`spectrum.csv` (written at STOP) and `sugui_snapshot.csv`.

## 9. Analysis notes

- **Wavemeter lag.** Event wavenumbers lag the true wavenumber by about 0.75 s (0.7 – 1.24 s per run).
- **Stick-slip motion.** The grating creeps slowly (about 0.004 cm⁻¹/s), with jumps of 0.2 to 0.7 cm⁻¹/s in
  between. A leg averages 0.02 to 0.04 cm⁻¹/s and takes about 30 s. Without the lag correction, up and down
  sweeps put the line up to 0.10 cm⁻¹ apart (³⁴S, 2026-11-20); with it, ³²S agreed to 0.0001.
- **Lag correction.** Build wn(t) by interpolating between the moments each new wavemeter value first appears,
  shifted back by the lag. Take dwell from the same path.
  - `python grating_daq/analyze_survey.py RUN_DIR --gate 3.50,4.30 --bin 0.02 --lag 0.75` does this, but it
    writes a PNG into the run folder.
  - The planned spectrum PVs arrive lag-corrected.
  - The live `spectrum.csv` and `/spectrum` are **not** lag-corrected. Never fit them for centers or SNR.
- **Gates.** Take them from the ToF peak: on a park on the line, the centroid ± 2.5σ of the background-subtracted
  peak. The ³⁶S centroid moves with u2 (5.34 µs at u2 120, 5.31 µs at 90), so check it after any change after
  the RFQ.
- **Parks.** Parks have no lag. The off-resonance rate is the background.
- **Fit script.** `snr_fit.py` does not exist yet. The fit in §2 is what it should do.

## 10. Laser health: inter-laser delay and pulse power

One photodiode sees both laser pulses on scope channel C4. SUGUI's `laser_delay` system fits one shot every
10 s. **Pulse 1** is the earlier pulse; **pulse 2** comes about 100 ns later. Which laser is which is still open.

**Live (SUGUI)**, under `systems.laser_delay.pd` in `GET http://127.0.0.1:8600/api/state`:
- `delay_ns`, `err_ns`: the last good shot, pulse peak to pulse peak (about 100 ns; fit ±0.2–1 ns).
- `avg.mean_ns`, `avg.std_ns`: mean and spread of the last 6 shots. Shot jitter is about 5–12 ns, so use the
  mean.
- `peaks[i].height_mv`: pulse heights in time order. Typical: pulse 1 ≈ 13 mV, pulse 2 ≈ 5.5 mV.
- `ok`, `good_ts`, `clipped` (pulses that hit the scope rail), `snr`.
- `hist`: recent shots as `[ts, delay_ns, err_ns, n_clipped]`.
- The delay *setting* (laser-lab QC channel A) is at `systems.laser_qc` channel A, `extra.delay` in seconds.
  Channel E is the NRI Merion trigger.

**Logged** in the snapshot CSV and the per-run `sugui_snapshot*.csv`. Rows come every 0.35–2 s and repeat the
last shot until a new one arrives.
- `laser_delay_ns`, `laser_delay_mean_ns`, `laser_delay_std_ns`, `laser_delay_err_ns`.
- `laser_delay_edge_ns`: the half-rise delay, about 2–15 ns shorter.
- `laser_delay_clipped`, `laser_delay_t` (shot time).
- `laser_delay_p1_mV`, `laser_delay_p2_mV`: pulse heights, logged since 2026-12-04 16:54.
- `laser_qc_A_delay_s`.
- The same names exist as EPICS PVs `SUGUI:<column>` on CA port 5066. The two `_mV` PVs exist only after the PV
  database is regenerated.

**Relative pulse power:**
- Take a reference: the median height over a reference survey, or over the first 5 min of a run.
- Per pulse, P_rel(t) = median(height over ≥ 6 shots around t) / reference.
- Drop shots with `laser_delay_clipped != "0"` and rows that repeat a `laser_delay_t`.
- Peak height tracks pulse energy only while the pulse shape stays the same. It is a relative monitor, not an
  absolute power.

**In the loop:**
- Record the mean delay and both P_rel values for every survey and park.
- The delay is yours to set inside its window (§6). Change it only between runs, and never in the middle of a
  comparison.

## 11. Stop and ask a human if

- **Wavemeter frozen.** The `wn:` label turns red with WAVEMETER FROZEN. The laser is held automatically; the WLM
  needs a restart on the laser-lab PC.
- **Mode hop.** wn jumps in steps of about 6.5 cm⁻¹: the Ti:Sa hopped modes.
- **Grating server wedged.** The DAQ goes silent right after "Connecting".
- **Stalls.** A park stays OUT for more than 10 min, or survey edges stall for more than 1 min.
- **No signal.** The gated rate drops to background and stays there. Check the laser, u2 = 2000 V, the QMF
  setting and the beam (FC/MagneTOF) before changing anything else.
- **MagneTOF cap.** The all-event rate passes 300 events/s. The lab server first sets u2 back to 2000 V, or, if u2
  is already there, stops the laser run and parks at the off-resonance point.
- **Photodiode.** The fit keeps failing, or a pulse disappears.

**Never change:**
- the grating constants in `settings.json` (`wn_per_unit` 210, `survey_wn_per_unit` 70);
- HV outputs on or off, trip clearing, or the YAG;
- beamline Quantum Composer T0 (triggered externally from the ablation timing; never switch it to NORM) or
  channels A to C;
- laser-lab QC channel E (NRI trigger), and channel A other than through `laser.set_delay`;
- anything on the laser-lab PC.

## 12. Local control API (`grating_daq/api.py`, EMALAB_01 only)

The running GUI listens on `http://127.0.0.1:8720`. The port comes from `GRATING_API_PORT`; set it to 0 to
disable the API.

If `GRATING_API_TOKEN` is set, send the header `X-Grating-Token: <token>`.

JSON goes in and JSON comes out. Errors return `{"ok": false, "error": ...}` with one of these HTTP codes:
- 400: bad value;
- 401: missing or wrong token;
- 404: unknown route;
- 409: wrong state;
- 503: GUI busy.

| Call | Does |
|---|---|
| `GET /status` | `running`, `mode`, `fields`, `gate_us` (raw card time), `bg_gate_us`, `release_delay_ms`, `wn`, `wm_stale`, `sweep_dir`, `park_target`, `park_deadband`, `park_in_band`, `park_live_s`, `total_events`, `gated_events`, `gated_current_gate`, `rate_5s`, `elapsed_s`, `run_dir`, `run_id`, `last_run`, `sec_seq`, `last_sec` (the newest complete second: `seq`, `t_start`, `gated`, `bg`, `all`, `mean_wn`, `in_band_frac`, `sweep_dir`, `markers`; it comes out about 3 – 4 s after the second ends), `owns_tagger`. |
| `POST /config {fields}` | Sets fields while idle. `park_target` and `gate_us` can also be set while running. |
| `POST /start {fields}` | Optional fields, then START. Returns `run_dir`. |
| `POST /stop` | STOP. Returns `last_run` (dir, reason, totals, gate, live time). |
| `POST /park_target {"wn": x}` | Same as Update park target: moves the running park and logs a marker. At most 2.5 cm⁻¹ per call. |
| `POST /gate {"lo_us": a, "hi_us": b, "bg_lo_us": c, "bg_hi_us": d, "release_delay_ms": D}` | Moves the red gate (and the grey background gate; both null clears it), at any time. Raw card time, 0 – 1600 µs. The ToF plot is drawn in card time with D on its axis, so the gate sits on the peak it selects. Logs a `gate` marker. |
| `GET /spectrum` | Live spectrum of visited bins: `wn`, `dwell_s`, `gated`, `rate_hz`. Not lag-corrected. |
| `GET /tof?bin_ns=50` | ToF histogram of the current run; use it to check the gate. |
| `POST /marker {"label": "...", "value": "..."}` or `{"request_id", "command", "old", "new", "text"}` | Writes a row into `markers.csv`. The structured form stores its fields as compact JSON and uses `command` as the label. Labels you will see: the mailbox command names (`laser.park_target`, `tof.set_gate`, `beam.set_u2`, `timing.set_release`, `laser.set_delay`, `isotope.switch`), the label given to `daq.marker` (default `note`), `mixed_regime`, `watchdog`, `dgx_silent`, `dgx_recovered`, plus the GUI's `gate`, `park_target`, `wavemeter_frozen` / `wavemeter_recovered` and `nri_delay` (lifetime runs only). |
| `GET /seconds?run_id=&from_seq=&to_seq=` | Rows of `seconds.csv`: `seq`, `start_unix_s`, `gated_counts`, `bg_counts`, `all_counts`, `mean_wn`, `in_band_frac`, `sweep_dir`, `markers_count`. Through the mailbox at most 3600 rows per call. |
| `GET /run_summary?run_id=` | Totals, gates, D and lag of one run folder. |

**Fields.** `mode` is `"survey"` or `"park"`. The others are `wn_lo`, `wn_hi`, `bin`, `scan_minutes`,
`scan_velocity`, `park_target`, `deadband` and `gate_us` (`[lo, hi]`).

**API guards.** The API's own checks are the GUI ranges; the tighter lab limits of §6 are enforced by the lab
server on mailbox commands.
- Values outside a field's GUI range are refused.
- Values with more decimals than the field shows are refused. Scan time has one decimal, so 0.02 min is refused
  instead of silently becoming 0 (run forever).
- The survey span is limited to 6 cm⁻¹.
- Idle-only fields return 409 while a run is going.

**Scoring a park window.** Read `/status` at the start and end of the window; the rate is
Δ`gated_events` / Δ`park_live_s`.
- In park mode both counters advance only while IN the deadband, so OUT time is excluded automatically.
- `gated_events` uses the gate in force when each event arrived.
- A timed run stops by itself: `running` goes false and `last_run.reason == "scan_time"`.

**Example:** the ³²S narrow survey, then a park at the off point.
```
POST /start {"mode":"survey","wn_lo":12624.97,"wn_hi":12625.40,"bin":0.01,"scan_minutes":10,
             "scan_velocity":0.001,"deadband":0.03,"gate_us":[3.50,4.30]}
... poll GET /status every 10-30 s until running == false ...
POST /start {"mode":"park","park_target":12625.55,"deadband":0.03,"scan_minutes":2}
```

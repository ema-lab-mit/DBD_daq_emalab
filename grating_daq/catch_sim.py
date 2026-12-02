"""Virtual-time test of grating_daq ParkController against a STICK-SLIP grating
(2026-12-01). The grating is dragged by the motor through a backlash gap B and
only moves when the stored strain exceeds a random threshold, then jumps to
release it - slip sizes drawn to match the Nov 2-20 survey statistics (half
0.2-0.45 cm-1, the rest small). Wavemeter: 0.6 s period, 0.7 s lag, 2 mK noise.

usage: python catch_sim.py <engine.py> [mode catch|classic] [start] [target] [deadband] [T] [seeds]
"""
import importlib.util
import os
import random
import sys
import threading
import types

import numpy as np

path = sys.argv[1]
MODE = sys.argv[2] if len(sys.argv) > 2 else "catch"
START = float(sys.argv[3]) if len(sys.argv) > 3 else 12625.32
TARGET = float(sys.argv[4]) if len(sys.argv) > 4 else 12625.20
DB = float(sys.argv[5]) if len(sys.argv) > 5 else 0.03
T_END = float(sys.argv[6]) if len(sys.argv) > 6 else 900
SEEDS = int(sys.argv[7]) if len(sys.argv) > 7 else 20
S = 210.0
P_BIG = float(os.environ.get("P_BIG", 0.5))
BIG = (float(os.environ.get("BIG_LO", 0.2)) / S, float(os.environ.get("BIG_HI", 0.45)) / S)
B = float(os.environ.get("PLANT_B", 0.002))
JUNK = [float(x) for x in os.environ["JUNK"].split(",")] if os.environ.get("JUNK") else None
OVS = float(os.environ.get("OVERSHOOT", 0.0)) / S   # random extra jump past the release point (cm-1)

for name in ("src", "src.devices", "src.devices.laser", "src.devices.tagger"):
    sys.modules.setdefault(name, types.ModuleType(name))
sys.modules["src.devices.laser"].GratingDevice = object
sys.modules["src.devices.tagger"].Tagger = object
CLOCK = [0.0]
spec = importlib.util.spec_from_file_location("engine_sim", path)
eng = importlib.util.module_from_spec(spec)
sys.modules["engine_sim"] = eng
spec.loader.exec_module(eng)
eng.time = types.SimpleNamespace(time=lambda: CLOCK[0], sleep=lambda s: None)
eng.print = lambda *a, **k: LOG.append((round(CLOCK[0], 1), " ".join(str(x) for x in a)))
LOG = []


def thresh():
    if random.random() < P_BIG:
        return random.uniform(*BIG)
    return random.uniform(0.05 / S, 0.12 / S)


class Plant:
    def __init__(self, wn):
        self.wn0 = wn
        self.m, self.g = B, 0.0          # pushing up (m - g = B)
        self.vel, self.cmd = 0.001, B
        self.T = thresh()

    def MOV(self, p):
        ADV(0.08)
        self.cmd = float(p)
        ADV(0.5)
        return True

    def qPOS(self):
        ADV(0.08)
        m = self.m
        ADV(0.5)
        return m

    def VEL(self, v):
        ADV(0.08)
        if float(v) < 0.001 - 1e-12:      # the real controller refuses < ~0.001
            ADV(0.1)
            return False
        self.vel = float(v)
        ADV(0.1)
        return True

    def step(self, dt):
        d = self.cmd - self.m
        self.m += float(np.clip(d, -self.vel * dt, self.vel * dt))
        up = self.m - B - self.g          # strain pushing up
        dn = self.g - self.m              # strain pushing down
        if up > self.T:
            self.g = self.m - B - random.uniform(0, 0.02 / S) + random.uniform(0, OVS)
            self.T = thresh()
        elif dn > self.T:
            self.g = self.m + random.uniform(0, 0.02 / S) - random.uniform(0, OVS)
            self.T = thresh()

    def wn(self):
        return self.wn0 + S * self.g


def ADV(dt):
    _EV.wait(dt, _raw=True)


class SimEvent:
    def __init__(self):
        self._set = False

    def is_set(self):
        return self._set or CLOCK[0] >= T_END

    def set(self):
        self._set = True

    def wait(self, dt, _raw=False):
        t_end = CLOCK[0] + dt
        while CLOCK[0] < t_end - 1e-9:
            h = min(0.05, t_end - CLOCK[0])
            plant.step(h)
            CLOCK[0] += h
            hist.append((CLOCK[0], plant.wn()))
            if CLOCK[0] >= next_wm[0]:
                tl = CLOCK[0] - 0.7
                old = [w for t, w in hist[-40:] if t <= tl]
                if old:
                    state.wn = old[-1] + random.gauss(0, 0.002)
                    if JUNK and JUNK[0] <= CLOCK[0] < JUNK[1]:
                        state.wn = random.uniform(9000, 29000)
                    state.wn_change_t = CLOCK[0]
                next_wm[0] = CLOCK[0] + 0.6
            trace.append((CLOCK[0], plant.wn()))
        return False if _raw else self.is_set()


res = []
for seed in range(SEEDS):
    random.seed(seed)
    CLOCK[0] = 0.0
    LOG.clear()
    plant = Plant(START)
    state = types.SimpleNamespace(lock=threading.Lock(), wn=START, wn_change_t=0.0, wm_stale=False,
                                  sweep_dir=0, wm_period=0.6, park_target=None, park_deadband=None)
    hist, trace, next_wm = [], [], [0.0]
    cfg = dict(eng.DEFAULTS)
    cfg.update({"wn_per_unit": S, "preferred_wn_dir": 1, "park_deadband": DB, "park_mode": MODE})
    pc = eng.ParkController(plant, state, cfg, TARGET)
    pc.stop_event = SimEvent()
    _EV = pc.stop_event
    pc.run()
    t = np.array([x[0] for x in trace])
    w = np.array([x[1] for x in trace])
    inb = np.abs(w - TARGET) <= DB
    # first time it enters the band and STAYS >= 60 s
    settled = None
    run_start = None
    for ti, ib in zip(t, inb):
        if ib:
            run_start = ti if run_start is None else run_start
            if ti - run_start >= 60:
                settled = run_start
                break
        else:
            run_start = None
    last = t >= T_END - 300
    res.append((seed, settled, inb[last].mean(), np.abs(w[t > (settled or 1e9)] - TARGET).max()
                if settled is not None else float("nan"), sum("try #" in m and "creep" in m for _, m in LOG)))
    if os.environ.get("VERBOSE") and seed == 0:
        for x in LOG[:60]:
            print(*x)

st = [r[1] for r in res if r[1] is not None]
print(f"mode {MODE} db {DB} start {START} target {TARGET} P_BIG {P_BIG} slips {BIG[0]*S:.2f}-{BIG[1]*S:.2f}: "
      f"settled {len(st)}/{len(res)}, median {np.median(st) if st else float('nan'):.0f} s, "
      f"max {max(st) if st else float('nan'):.0f} s; in-band last 300 s {np.mean([r[2] for r in res])*100:.0f}%; "
      f"worst excursion after settle {np.nanmax([r[3] for r in res]) if st else float('nan'):.3f}; "
      f"tries median {np.median([r[4] for r in res]):.0f}")

#!/usr/bin/env python3
"""Fast policy tuning harness: run selected scenarios and print compact results."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.sim_runner import run_simulation
from app.selftest import MATRIX_AUDIO

cases = []
for e in [0, 1, 2, 3, 4, 8, 12, 20, 24, 28, 31]:
    cases.append((f"e{e:02d}", e, None))
for r in [16, 20, 30, 40, 45, 50, 60, 80]:
    cases.append((f"r{r}", 12, r))

worst = 0
for name, e, r in cases:
    res = run_simulation(MATRIX_AUDIO, e, r, max_cycles=320)
    if not res.get("ok"):
        print(f"{name:>6} SIM-ERROR {res.get('error')} {res.get('stderr_tail','')[:200]}")
        continue
    s = res["summary"]
    fails = [c["id"] for c in res["checks"] if not c["ok"]]
    lat = s["ack_latency"]
    if lat is not None and r is None:
        worst = max(worst, lat)
    uv = "UNDERRUN" if any(c["id"] == "no_underrun" and not c["ok"] for c in res["checks"]) else ""
    print(f"{name:>6} pass={str(res['passed']):<5} lat={str(lat):>3} ack={s['ack_cycles']} "
          f"sus={len(s['sus_cycles'])} res={len(s['res_cycles'])} maxfifo={s['max_fifo_level']} "
          f"samples={s['samples_total']} {uv} fails={fails}")
print("worst latency (no-reset subset):", worst)

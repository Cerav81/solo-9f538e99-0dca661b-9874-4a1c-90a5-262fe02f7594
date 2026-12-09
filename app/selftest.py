"""Built-in self-test scenarios and exhaustive timing matrix.

The three headline cases required by the task:
  1. same-beat request:      playback start and erase request both at beat 0;
  2. erase during playback:   erase request at beat 12 (first samples already
                             flowing at beats 8/12/...);
  3. reset during the round:  erase request at 12, synchronous reset at 45
                             (mid playback + mid erase).

The matrix additionally sweeps every legal request beat e=0..31 and a set of
reset beats, to prove the 64-beat receipt deadline and the no-underrun output
cadence for every phase alignment.
"""
from __future__ import annotations

import time
from typing import Any

from .sim_runner import run_simulation

MATRIX_AUDIO = bytes(range(64))  # 0x00..0x3f, easy to read in traces

HEADLINE = [
    {
        "name": "same_beat_request_e0",
        "title": "Playback start and erase request on beat 0",
        "audio": MATRIX_AUDIO,
        "erase_req_cycle": 0,
        "reset_cycle": None,
    },
    {
        "name": "erase_during_playback_e12",
        "title": "Erase request at beat 12 while samples are streaming",
        "audio": MATRIX_AUDIO,
        "erase_req_cycle": 12,
        "reset_cycle": None,
    },
    {
        "name": "reset_mid_round_r45",
        "title": "Synchronous reset at beat 45 cancels playback and erase",
        "audio": MATRIX_AUDIO,
        "erase_req_cycle": 12,
        "reset_cycle": 45,
    },
]

RESET_SWEEP = [8, 20, 40, 45, 60, 80, 120, 200, 262]


def _brief(result: dict[str, Any]) -> dict[str, Any]:
    if not result.get("ok"):
        return {"ok": False, "error": result.get("error"),
                "stderr": result.get("stderr_tail", "")}
    s = result["summary"]
    return {
        "ok": result["passed"],
        "passed": result["passed"],
        "checks_failed": [c["id"] for c in result["checks"] if not c["ok"]],
        "samples": s["samples_total"],
        "ack_cycles": s["ack_cycles"],
        "ack_latency": s["ack_latency"],
        "edone_cycles": s["edone_cycles"],
        "sus_cycles": s["sus_cycles"],
        "res_cycles": s["res_cycles"],
        "max_fifo_level": s["max_fifo_level"],
        "tb_summary": result.get("tb_summary", ""),
    }


def run_headline() -> dict[str, Any]:
    results = []
    t0 = time.time()
    for sc in HEADLINE:
        res = run_simulation(sc["audio"], sc["erase_req_cycle"], sc["reset_cycle"])
        brief = _brief(res)
        results.append({**{k: v for k, v in sc.items() if k != "audio"}, **brief})
    return {
        "suite": "headline",
        "elapsed_s": round(time.time() - t0, 2),
        "all_passed": all(r.get("passed") for r in results),
        "cases": results,
    }


def run_matrix() -> dict[str, Any]:
    cases: list[dict[str, Any]] = []
    t0 = time.time()
    # Every legal request beat without reset.
    for e in range(32):
        res = run_simulation(MATRIX_AUDIO, e, None)
        brief = _brief(res)
        cases.append({"name": f"e{e:02d}_no_reset", "erase_req_cycle": e,
                      "reset_cycle": None, **brief})
    # Reset sweep on the e=12 erase-during-playback scenario.
    for r in RESET_SWEEP:
        res = run_simulation(MATRIX_AUDIO, 12, r)
        brief = _brief(res)
        cases.append({"name": f"e12_reset_r{r}", "erase_req_cycle": 12,
                      "reset_cycle": r, **brief})
    failed = [c for c in cases if not c.get("passed")]
    latencies = [c["ack_latency"] for c in cases
                 if c.get("ack_latency") is not None and c.get("reset_cycle") is None]
    return {
        "suite": "matrix",
        "elapsed_s": round(time.time() - t0, 2),
        "total_cases": len(cases),
        "failed_cases": [c["name"] for c in failed],
        "all_passed": not failed,
        "ack_latency_min": min(latencies) if latencies else None,
        "ack_latency_max": max(latencies) if latencies else None,
        "cases": cases,
    }


def run_all(include_matrix: bool = True) -> dict[str, Any]:
    headline = run_headline()
    matrix = run_matrix() if include_matrix else None
    return {
        "headline": headline,
        "matrix": matrix,
        "all_passed": headline["all_passed"] and (matrix["all_passed"] if matrix else True),
    }

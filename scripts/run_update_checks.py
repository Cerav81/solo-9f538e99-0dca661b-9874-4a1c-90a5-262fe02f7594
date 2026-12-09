#!/usr/bin/env python3
"""Headline + exhaustive matrix checks for the /simulate_update feature.

Runs the Icarus update design through app.update_runner and the independent
power-fail auditor (app.update_checker).

  python scripts/run_update_checks.py                 # headline + matrices
  python scripts/run_update_checks.py --no-matrix    # headline chain cases only
  python scripts/run_update_checks.py --json reports/update_report.json

Also writes reports/update_demo_response.json with the full default demo
response (the same payload POST /simulate_update returns for its defaults).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.models import DEMO_INITIAL_HEX, DEMO_UPDATE1_HEX, DEMO_UPDATE2_HEX  # noqa: E402
from app.sim_runner import tool_versions  # noqa: E402
from app.update_runner import run_update_simulation  # noqa: E402

INITIAL = bytes.fromhex(DEMO_INITIAL_HEX)
AUDIO1 = bytes.fromhex(DEMO_UPDATE1_HEX)   # 0xa0..0xdf
AUDIO2 = bytes.fromhex(DEMO_UPDATE2_HEX)  # 0x20..0x5f

# Headline chains that exercise every required power-fail branch.
HEADLINE = [
    {
        "name": "demo_r1_cut_midwrite_r2_after_ack",
        "title": "Round1 cut at request+60 (mid write) -> initial replays; round2 after receipt -> new plays",
        "initial": INITIAL,
        "rounds": [(AUDIO1, 60), (AUDIO2, None)],
        "expect": ["plays_previous_activated", "plays_new_version"],
    },
    {
        "name": "both_rounds_after_receipt",
        "title": "Both rounds cut after their success receipts: A1 -> B2(U1) -> A3(U2)",
        "initial": INITIAL,
        "rounds": [(AUDIO1, None), (AUDIO2, None)],
        "expect": ["plays_new_version", "plays_new_version"],
    },
    {
        "name": "r1_commits_r2_cut_midwrite",
        "title": "Round1 commits U1 to bank B; round2 aborted mid-write on bank A -> B/U1 replays",
        "initial": INITIAL,
        "rounds": [(AUDIO1, None), (AUDIO2, 70)],
        "expect": ["plays_new_version", "plays_previous_activated"],
    },
    {
        "name": "both_cut_at_request_beat",
        "title": "Both rounds cut at offset 0 (request beat): factory initial prompt plays throughout",
        "initial": INITIAL,
        "rounds": [(AUDIO1, 0), (AUDIO2, 0)],
        "expect": ["plays_previous_activated", "plays_previous_activated"],
    },
    {
        "name": "boundary_commit_vs_ack_cuts",
        "title": "Cut at commit-application beat (off=92, old stays) and at ack beat (off=93, new plays)",
        "initial": INITIAL,
        "rounds": [(AUDIO1, 92), (AUDIO2, 93)],
        "expect": ["plays_previous_activated", "plays_new_version"],
    },
]

# Dense single-round cut-position sweep covers erase/write/commit/ack edges.
OFFSET_SWEEP = list(range(0, 131)) + [150, 200, 300, 500, 800, None]

# Two-round combination matrix (offset per round).
COMBO_MATRIX = [
    (None, None), (0, 0), (60, 60), (None, 60), (60, None),
    (92, 92), (93, 93), (92, 93), (93, 92), (94, 94),
    (25, 25), (26, 26), (28, 28), (91, 91), (100, 100),
    (200, 200), (400, None), (None, 400), (0, None), (None, 0),
    (70, 95), (95, 70), (120, 30), (30, 120),
]


def _brief(res: dict, expect: list[str] | None = None) -> dict:
    if not res.get("ok"):
        return {"ok": False, "passed": False, "error": res.get("error"),
                "stderr": res.get("stderr_tail", "")[:500]}
    rounds = [
        {
            "index": r["index"],
            "offset": r["power_off_after_req"],
            "req_cycle": r["req_cycle"],
            "cut_cycle": r["power_off_cycle"],
            "classification": r["cut_classification"],
            "write_count": r["write_count"],
            "commit_cycle": (r["commit"] or {}).get("cycle"),
            "activate_cycle": r["activate_cycle"],
            "ack_cycle": r["ack_cycle"],
            "outcome": r.get("outcome"),
            "selected_bank": r.get("selected_bank"),
            "selected_version": r.get("selected_version"),
        }
        for r in res["rounds"]
    ]
    sessions = [
        {"index": s["index"], "kind": s["kind"], "trial_start": s["trial_start_cycle"],
         "bank": s["selected_bank"], "version": s["selected_version"],
         "schedule_ok": s["schedule_ok"], "data_ok": s["data_ok_emulator"],
         "samples": len(s["samples"])}
        for s in res["sessions"]
    ]
    outcome_ok = True
    if expect is not None:
        outcome_ok = [r["outcome"] for r in res["rounds"]] == expect
    return {
        "ok": True,
        "passed": bool(res["passed"]) and outcome_ok,
        "audit_passed": bool(res["passed"]),
        "outcome_match": outcome_ok,
        "failed_checks": [c["id"] for c in res["checks"] if not c["ok"]],
        "tb_summary": res.get("tb_summary", ""),
        "rounds": rounds,
        "sessions": sessions,
    }


def run_headline() -> dict:
    cases = []
    t0 = time.time()
    demo_full = None
    for sc in HEADLINE:
        res = run_update_simulation(sc["initial"], sc["rounds"])
        brief = _brief(res, sc["expect"])
        cases.append({"name": sc["name"], "title": sc["title"],
                      "offsets": [o for _, o in sc["rounds"]], **brief})
        if sc["name"] == "demo_r1_cut_midwrite_r2_after_ack" and res.get("ok"):
            demo_full = res
    return {
        "suite": "update_headline",
        "elapsed_s": round(time.time() - t0, 2),
        "all_passed": all(c.get("passed") for c in cases),
        "cases": cases,
        "_demo_full": demo_full,
    }


def run_offset_sweep() -> dict:
    cases = []
    t0 = time.time()
    for off in OFFSET_SWEEP:
        res = run_update_simulation(INITIAL, [(AUDIO1, off)])
        brief = _brief(res)
        r = brief["rounds"][0] if brief.get("rounds") else {}
        cases.append({
            "offset": off,
            "passed": brief.get("passed", False),
            "failed_checks": brief.get("failed_checks", []),
            "classification": r.get("classification"),
            "cut_cycle": r.get("cut_cycle"),
            "req_cycle": r.get("req_cycle"),
            "write_count": r.get("write_count"),
            "activate_cycle": r.get("activate_cycle"),
            "ack_cycle": r.get("ack_cycle"),
            "outcome": r.get("outcome"),
            "selected_bank": r.get("selected_bank"),
            "selected_version": r.get("selected_version"),
        })
    failed = [c for c in cases if not c["passed"]]
    return {
        "suite": "update_offset_sweep",
        "elapsed_s": round(time.time() - t0, 2),
        "total_cases": len(cases),
        "failed_cases": [{"offset": c["offset"], "failed_checks": c["failed_checks"]} for c in failed],
        "all_passed": not failed,
        "outcome_counts": _count(cases, "outcome"),
        "classification_counts": _count(cases, "classification"),
        "cases": cases,
    }


def run_combo_matrix() -> dict:
    cases = []
    t0 = time.time()
    for o1, o2 in COMBO_MATRIX:
        res = run_update_simulation(INITIAL, [(AUDIO1, o1), (AUDIO2, o2)])
        brief = _brief(res)
        cases.append({"offsets": [o1, o2], **brief})
    failed = [c for c in cases if not c.get("passed")]
    return {
        "suite": "update_combo_matrix",
        "elapsed_s": round(time.time() - t0, 2),
        "total_cases": len(cases),
        "failed_cases": [{"offsets": c["offsets"], "failed_checks": c.get("failed_checks")} for c in failed],
        "all_passed": not failed,
        "cases": cases,
    }


def _count(cases: list[dict], key: str) -> dict:
    out: dict[str, int] = {}
    for c in cases:
        v = str(c.get(key))
        out[v] = out.get(v, 0) + 1
    return out


def print_headline(report: dict) -> None:
    print("\n=== Update headline chains ===")
    for c in report["cases"]:
        mark = "PASS" if c.get("passed") else "FAIL"
        print(f"[{mark}] {c['name']}: {c['title']}")
        for r in c.get("rounds", []):
            print(f"       R{r['index']} off={r['offset']} req={r['req_cycle']} cut={r['cut_cycle']} "
                  f"cls={r['classification']} writes={r['write_count']} cw={(r['commit_cycle'])} "
                  f"act={r['activate_cycle']} ack={r['ack_cycle']} -> {r['outcome']} "
                  f"sel={r['selected_bank']}v{r['selected_version']}")
        for s in c.get("sessions", []):
            print(f"       S{s['index']} {s['kind']} t={s['trial_start']} sel={s['bank']}v{s['version']} "
                  f"sched={s['schedule_ok']} data={s['data_ok']} samples={s['samples']}")
        if c.get("failed_checks"):
            print(f"       failed checks: {c['failed_checks']}")
        if c.get("error"):
            print(f"       error: {c['error']} {c.get('stderr','')[:300]}")
    print(f"Update headline all_passed={report['all_passed']} elapsed={report['elapsed_s']}s")


def print_sweep(sweep: dict) -> None:
    print(f"\n=== Offset sweep ({sweep['total_cases']} cases) ===")
    print("outcome counts:", sweep["outcome_counts"])
    print("classification counts:", sweep["classification_counts"])
    if sweep["failed_cases"]:
        for f in sweep["failed_cases"][:20]:
            print("  FAIL", f)
    else:
        print("All offset cases PASS (every cut position yields the correct selected version).")
    print(f"elapsed={sweep['elapsed_s']}s")


def print_combos(matrix: dict) -> None:
    print(f"\n=== Two-round combo matrix ({matrix['total_cases']} cases) ===")
    for c in matrix["cases"]:
        mark = "PASS" if c.get("passed") else "FAIL"
        outs = [(r["outcome"], r["selected_bank"], r["selected_version"]) for r in c.get("rounds", [])]
        print(f"[{mark}] offsets={c['offsets']} outcomes={outs}")
        if c.get("failed_checks"):
            print("   failed:", c["failed_checks"])
    print(f"Combo all_passed={matrix['all_passed']} elapsed={matrix['elapsed_s']}s")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-matrix", action="store_true", help="only the 5 headline chains")
    ap.add_argument("--json", default=str(REPO_ROOT / "reports" / "update_report.json"))
    args = ap.parse_args()

    print("Tool versions:", json.dumps(tool_versions(), indent=2))

    headline = run_headline()
    print_headline(headline)
    demo_full = headline.pop("_demo_full", None)

    sweep = None
    combo = None
    if not args.no_matrix:
        sweep = run_offset_sweep()
        print_sweep(sweep)
        combo = run_combo_matrix()
        print_combos(combo)

    all_passed = headline["all_passed"] and (sweep["all_passed"] if sweep else True) \
        and (combo["all_passed"] if combo else True)

    report = {
        "suite": "update_feature",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "tools": tool_versions(),
        "all_passed": all_passed,
        "headline": {k: v for k, v in headline.items()},
        "offset_sweep": sweep,
        "combo_matrix": combo,
    }
    out = Path(args.json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(f"\nReport written to {out}")

    if demo_full is not None:
        demo_path = REPO_ROOT / "reports" / "update_demo_response.json"
        demo_path.write_text(json.dumps(demo_full, indent=2, default=str), encoding="utf-8")
        print(f"Demo API response written to {demo_path}")

    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Run the headline self-tests and the full e=0..31 / reset matrix.

Usage:
  python scripts/run_checks.py [--no-matrix] [--json build/selftest_report.json]

Uses the app package from the repository root. Icarus/Yosys must be on PATH
(or IVERILOG_BIN/VVP_BIN pointed at them).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app.selftest import run_all, run_headline  # noqa: E402
from app.sim_runner import tool_versions  # noqa: E402


def print_headline(report: dict) -> None:
    print("\n=== Headline self-tests ===")
    for c in report["cases"]:
        mark = "PASS" if c.get("passed") else "FAIL"
        print(f"[{mark}] {c['name']}: {c['title']}")
        print(f"       samples={c.get('samples')} ack_cycles={c.get('ack_cycles')} "
              f"latency={c.get('ack_latency')} sus={c.get('sus_cycles')} res={c.get('res_cycles')} "
              f"max_fifo={c.get('max_fifo_level')}")
        if c.get("checks_failed"):
            print(f"       failed checks: {c['checks_failed']}")
        if not c.get("ok", True) or c.get("error"):
            print(f"       error: {c.get('error')} {c.get('stderr','')[:500]}")
    print(f"Headline all_passed={report['all_passed']} elapsed={report['elapsed_s']}s")


def print_matrix(matrix: dict) -> None:
    print("\n=== Matrix (e=0..31 no-reset + reset sweep) ===")
    hdr = f"{'case':<22} {'pass':<5} {'samples':>7} {'ack':>5} {'lat':>4} {'sus':>4} {'res':>4} {'maxfifo':>7}"
    print(hdr)
    for c in matrix["cases"]:
        print(f"{c['name']:<22} {'PASS' if c.get('passed') else 'FAIL':<5} "
              f"{str(c.get('samples')):>7} {str(c.get('ack_cycles')):>5} "
              f"{str(c.get('ack_latency')):>4} {len(c.get('sus_cycles', [])):>4} "
              f"{len(c.get('res_cycles', [])):>4} {str(c.get('max_fifo_level')):>7}")
        if not c.get("passed"):
            print(f"    failed: {c.get('checks_failed')} err={c.get('error','')}")
    print(f"\nMatrix total={matrix['total_cases']} failed={matrix['failed_cases']} "
          f"ack latency range={matrix['ack_latency_min']}..{matrix['ack_latency_max']} "
          f"elapsed={matrix['elapsed_s']}s")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-matrix", action="store_true", help="only the 3 headline cases")
    ap.add_argument("--json", default=str(REPO_ROOT / "build" / "selftest_report.json"))
    args = ap.parse_args()

    print("Tool versions:", json.dumps(tool_versions(), indent=2))
    if args.no_matrix:
        report = {"headline": run_headline(), "matrix": None}
    else:
        report = run_all(include_matrix=True)

    print_headline(report["headline"])
    if report["matrix"]:
        print_matrix(report["matrix"])

    out = Path(args.json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    if args.no_matrix:
        all_passed = report["headline"]["all_passed"]
    else:
        all_passed = report["all_passed"]
    print(f"\nReport written to {out}")
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())

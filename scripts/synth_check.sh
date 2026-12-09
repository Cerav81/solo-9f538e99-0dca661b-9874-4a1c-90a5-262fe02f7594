#!/usr/bin/env bash
# Synthesize rtl/nor_flash_ctrl.v with Yosys and gate on "no latches".
# Usage: scripts/synth_check.sh
#   YOSYS=/path/to/yosys scripts/synth_check.sh   # override binary
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
mkdir -p build reports

YOSYS_BIN="${YOSYS_BIN:-${YOSYS:-yosys}}"
LOG="build/synth.log"
NETLIST="build/nor_flash_ctrl_synth.v"
RESULT="reports/synth_check.txt"

echo "[synth] using $YOSYS_BIN"
"$YOSYS_BIN" -V | head -1

set +e
"$YOSYS_BIN" -s synth/nor_ctrl.ys >"$LOG" 2>&1
rc=$?
set -e

if [ "$rc" -ne 0 ]; then
  echo "[synth] Yosys failed (rc=$rc); tail of $LOG:"
  tail -40 "$LOG"
  exit "$rc"
fi

# 1) Yosys check pass must report zero problems.
if grep -Eq 'Found and reported [1-9][0-9]* problems' "$LOG"; then
  echo "[synth] FAIL: yosys check reported problems"
  grep -nE 'Found and reported|ERROR' "$LOG" | tail -20
  exit 1
fi

# 2) No latch primitive cells in the statistics or the emitted netlist.
latch_log=$(grep -cE '\$_DLATCH|\\\$latch|DLATCH_' "$LOG" || true)
latch_net=$(grep -cE 'DLATCH|\$latch' "$NETLIST" 2>/dev/null || true)
# The PROC_DLATCH pass prints "No latch inferred" lines; count real inferred
# latch cells in the final statistics block only.
latch_cells=$(awk '/^Printing statistics/{flag=1} flag' "$LOG" | grep -cE '\$_DLATCH' || true)

{
  echo "Yosys synthesis latch audit"
  echo "date: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "yosys: $("$YOSYS_BIN" -V 2>/dev/null | head -1)"
  echo "log: $LOG"
  echo "netlist: $NETLIST"
  echo "latch matches in full log (incl. 'No latch inferred' notes): $latch_log"
  echo "latch cells in final stat block: $latch_cells"
  echo "latch matches in synthesized netlist: $latch_net"
  echo "check pass: $(grep -E 'Found and reported' "$LOG" | tr '\n' ' ')"
  if [ "$latch_cells" -eq 0 ] && [ "$latch_net" -eq 0 ]; then
    echo "RESULT: PASS - no latches inferred; controller is fully synchronous."
  else
    echo "RESULT: FAIL - latch cells present."
  fi
  echo
  echo "--- cell statistics ---"
  sed -n '/^=== nor_flash_ctrl ===/,/^6\. Executing Verilog backend/p' "$LOG" | grep -E '^\s+[0-9]+\s+\$_|wires|cells' || true
} | tee "$RESULT"

if [ "$latch_cells" -ne 0 ] || [ "$latch_net" -ne 0 ]; then
  exit 1
fi
echo "[synth] PASS: no latches."

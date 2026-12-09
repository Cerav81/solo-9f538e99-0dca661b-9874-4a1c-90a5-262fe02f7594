#!/usr/bin/env bash
# Synthesize the synthesizable controllers with Yosys and gate on "no latches":
#   * rtl/nor_flash_ctrl.v      (original playback/erase controller)
#   * rtl/voice_update_ctrl.v   (new audio replacement / power-on selection)
# Usage: scripts/synth_check.sh
#   YOSYS=/path/to/yosys scripts/synth_check.sh   # override binary
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
mkdir -p build reports

YOSYS_BIN="${YOSYS_BIN:-${YOSYS:-yosys}}"
RESULT="reports/synth_check.txt"
: > "$RESULT"

echo "[synth] using $YOSYS_BIN" | tee -a "$RESULT"
"$YOSYS_BIN" -V | head -1 | tee -a "$RESULT"

# check_target <module> <ys-script> <netlist>
check_target() {
  local mod="$1" ys="$2" netlist="$3"
  local log="build/synth_${mod}.log"
  local latch_cells latch_net rc

  echo "" | tee -a "$RESULT"
  echo "=== synthesis target: $mod ($ys) ===" | tee -a "$RESULT"

  set +e
  "$YOSYS_BIN" -s "$ys" >"$log" 2>&1
  rc=$?
  set -e

  if [ "$rc" -ne 0 ]; then
    echo "[synth] FAIL: $mod Yosys failed (rc=$rc); tail of $log:" | tee -a "$RESULT"
    tail -40 "$log" | tee -a "$RESULT"
    return "$rc"
  fi

  # 1) Yosys check pass must report zero problems.
  if grep -Eq 'Found and reported [1-9][0-9]* problems' "$log"; then
    echo "[synth] FAIL: $mod yosys check reported problems" | tee -a "$RESULT"
    grep -nE 'Found and reported|ERROR' "$log" | tail -20 | tee -a "$RESULT"
    return 1
  fi

  # 2) No latch primitive cells in the final statistics block or netlist.
  latch_net=$(grep -cE 'DLATCH|\$latch' "$netlist" 2>/dev/null || true)
  latch_cells=$(awk '/^Printing statistics/{flag=1} flag' "$log" | grep -cE '\$_DLATCH' || true)

  {
    echo "module: $mod"
    echo "log: $log"
    echo "netlist: $netlist"
    echo "latch cells in final stat block: $latch_cells"
    echo "latch matches in synthesized netlist: $latch_net"
    echo "check pass: $(grep -E 'Found and reported' "$log" | tr '\n' ' ')"
    if [ "$latch_cells" -eq 0 ] && [ "$latch_net" -eq 0 ]; then
      echo "RESULT[$mod]: PASS - no latches inferred; controller is fully synchronous."
    else
      echo "RESULT[$mod]: FAIL - latch cells present."
    fi
    echo
    echo "--- cell statistics ---"
    sed -n "/^=== $mod ===/,/^Executing Verilog backend/p" "$log" | grep -E '^\s+[0-9]+\s+\$_|wires|cells' || true
  } | tee -a "$RESULT"

  if [ "$latch_cells" -ne 0 ] || [ "$latch_net" -ne 0 ]; then
    return 1
  fi
  echo "[synth] PASS: $mod has no latches."
}

check_target nor_flash_ctrl synth/nor_ctrl.ys build/nor_flash_ctrl_synth.v
check_target voice_update_ctrl synth/voice_update.ys build/voice_update_ctrl_synth.v

echo "" | tee -a "$RESULT"
echo "OVERALL RESULT: PASS - both controllers synthesize with 0 latches." | tee -a "$RESULT"
echo "[synth] all targets PASS: no latches."

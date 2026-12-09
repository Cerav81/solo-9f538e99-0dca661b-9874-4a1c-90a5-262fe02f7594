"""Compile and run the multi-round audio-replacement / power-cycle scenario.

Compiles rtl/voice_update_ctrl.v + sim/voice_flash_model.v +
sim/tb_update.v once into build/update.vvp (shared, locked). Each API
request gets a private temp working directory with:
  initial_image.hex : 8192 tokens = two 4 KiB voice sectors with the factory
                      initial prompt in bank A and version record 0x01 @0x40;
  upd1.hex/upd2.hex: the up-to-two replacement 64-byte audios.
The TB runs the whole initial-trial + rounds + power-cycle lifecycle in one
vvp process and writes trace.csv; app.update_checker audits it.
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from .update_checker import audit_update, parse_update_rows
from .sim_runner import BUILD_DIR, REPO_ROOT, iverilog_bin, vvp_bin

UPDATE_VVP = BUILD_DIR / "update.vvp"
_UPDATE_LOCK = threading.Lock()
_update_compiled = False

RTL_UPDATE = REPO_ROOT / "rtl" / "voice_update_ctrl.v"
MODEL_UPDATE = REPO_ROOT / "sim" / "voice_flash_model.v"
TB_UPDATE = REPO_ROOT / "sim" / "tb_update.v"

SECTOR_SIZE = 4096
FLASH_SPAN = 2 * SECTOR_SIZE
REC_OFF = 0x40
VER_INIT = 1


def compile_update_design(force: bool = False) -> dict[str, Any]:
    """Compile the update design with Icarus. Returns a compile log dict."""
    global _update_compiled
    with _UPDATE_LOCK:
        if _update_compiled and UPDATE_VVP.exists() and not force:
            return {"compiled": True, "cached": True, "log": ""}
        BUILD_DIR.mkdir(parents=True, exist_ok=True)
        cmd = [
            iverilog_bin(), "-g2012", "-Wall",
            "-I", str(REPO_ROOT / "rtl"),
            "-o", str(UPDATE_VVP),
            str(RTL_UPDATE), str(MODEL_UPDATE), str(TB_UPDATE),
        ]
        p = subprocess.run(cmd, capture_output=True, text=True,
                           cwd=str(REPO_ROOT), timeout=120)
        log = (p.stdout + p.stderr).strip()
        if p.returncode != 0 or not UPDATE_VVP.exists():
            _update_compiled = False
            raise RuntimeError(f"iverilog update compilation failed (rc={p.returncode}):\n{log}")
        _update_compiled = True
        return {"compiled": True, "cached": False, "log": log}


def _hex_lines(data: bytes) -> str:
    return "".join(f"{b:02x}\n" for b in data)


def write_initial_image(path: Path, initial_audio: bytes) -> None:
    """Two 4 KiB sectors: bank A = initial audio + gen-1 record; bank B FF."""
    img = bytearray(b"\xff" * FLASH_SPAN)
    img[0:64] = initial_audio
    img[REC_OFF] = VER_INIT
    path.write_text(_hex_lines(bytes(img)), encoding="ascii")


def compute_max_cycles(rounds: list[tuple[bytes, int | None]], requested: int | None) -> int:
    """Upper-bound the TB loop so the scheduler always reaches the end.

    Conservative per-round budget covers: request alignment, erase (~30),
    64 writes + commit + receipt (~100), the outage (6), power-on selection
    (~6) and a full trial (265) plus the inter-round gap (24). A positive
    power-off offset adds its own wait.
    """
    needed = 600  # initial boot + initial trial + first gap margin
    for _audio, off in rounds:
        needed += 360                       # erase/write/commit/ack + reboot trial
        needed += (off if off is not None else 130)  # cut wait / after-ack delay
    needed += 320                          # final reboot trial + finish tail
    return max(int(requested or 0), needed + 128)


def run_update_simulation(
    initial_audio: bytes,
    rounds: list[tuple[bytes, int | None]],
    max_cycles: int | None = None,
    keep_dir: Path | None = None,
) -> dict[str, Any]:
    """Run one full update scenario and return the audited trace payload."""
    if len(initial_audio) != 64:
        raise ValueError("initial_audio must be exactly 64 bytes")
    if len(rounds) > 2:
        raise ValueError("at most two update rounds are supported")
    for idx, (audio, off) in enumerate(rounds):
        if len(audio) != 64:
            raise ValueError(f"round {idx + 1} audio must be exactly 64 bytes")
        if off is not None and not (0 <= off <= 20000):
            raise ValueError(f"round {idx + 1} power_off_after_req out of range")

    effective_max = compute_max_cycles(rounds, max_cycles)
    compile_update_design()

    if keep_dir is not None:
        case_dir = Path(keep_dir)
        case_dir.mkdir(parents=True, exist_ok=True)
        cleanup = False
    else:
        case_dir = Path(tempfile.mkdtemp(prefix="updcase_",
                                        dir=str(BUILD_DIR) if BUILD_DIR.exists() else None))
        cleanup = True

    try:
        write_initial_image(case_dir / "initial_image.hex", initial_audio)
        for r in range(2):
            audio = rounds[r][0] if r < len(rounds) else bytes(64)
            (case_dir / f"upd{r + 1}.hex").write_text(_hex_lines(audio), encoding="ascii")

        off1 = rounds[0][1] if len(rounds) >= 1 and rounds[0][1] is not None else -1
        off2 = rounds[1][1] if len(rounds) >= 2 and rounds[1][1] is not None else -1
        cmd = [
            vvp_bin(), str(UPDATE_VVP),
            f"+ROUNDS={len(rounds)}",
            f"+OFF1={int(off1)}",
            f"+OFF2={int(off2)}",
            f"+MAX_CYC={int(effective_max)}",
        ]
        proc = subprocess.run(cmd, cwd=str(case_dir), capture_output=True,
                              text=True, timeout=180)
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        trace_file = case_dir / "trace.csv"
        if proc.returncode != 0 or not trace_file.exists():
            return {
                "ok": False,
                "error": f"update vvp failed rc={proc.returncode}",
                "stdout": stdout[-4000:],
                "stderr": stderr[-4000:],
                "case_dir": str(case_dir),
            }

        csv_text = trace_file.read_text(encoding="utf-8", errors="replace")
        rows = parse_update_rows(csv_text)
        audit_result = audit_update(rows, initial_audio, rounds)

        tb_summary = [ln for ln in stdout.splitlines() if ln.startswith("TB_UPDATE_SUMMARY")]
        tb_samples = [ln for ln in stdout.splitlines() if ln.startswith("TB_U_SAMPLE")]
        tb_done = any(ln.startswith("TB_UPDATE_DONE") for ln in stdout.splitlines())
        return {
            "ok": True,
            "endpoint": "/simulate_update",
            "case_dir": str(case_dir),
            "max_cycles_effective": effective_max,
            "tb_done": tb_done,
            "trace_csv": csv_text,
            "tb_summary": tb_summary[-1] if tb_summary else "",
            "tb_samples": tb_samples,
            "stdout_tail": "\n".join(stdout.splitlines()[-8:]),
            "stderr_tail": stderr[-1000:],
            **audit_result,
        }
    finally:
        if cleanup:
            shutil.rmtree(case_dir, ignore_errors=True)

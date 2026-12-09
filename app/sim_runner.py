"""Compile the Verilog design with Icarus and run one scenario.

The compiled simulation binary is shared (compile once, lazily, with a lock).
Each request gets its own temporary working directory containing audio.hex;
vvp writes trace.csv there. The runner is used both by the FastAPI service and
by the offline matrix/self-test scripts.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from .checker import audit, parse_rows

REPO_ROOT = Path(__file__).resolve().parents[1]
RTL_DIR = REPO_ROOT / "rtl"
SIM_DIR = REPO_ROOT / "sim"
BUILD_DIR = REPO_ROOT / "build"
VVP_PATH = BUILD_DIR / "sim.vvp"

_lock = threading.Lock()
_compiled = False


def _tool(name: str, env_var: str) -> str:
    exe = os.environ.get(env_var) or shutil.which(name)
    if not exe:
        raise RuntimeError(f"{name} not found on PATH (set {env_var} or install Icarus Verilog)")
    return exe


def iverilog_bin() -> str:
    return _tool("iverilog", "IVERILOG_BIN")


def vvp_bin() -> str:
    return _tool("vvp", "VVP_BIN")


def tool_versions() -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        p = subprocess.run([iverilog_bin(), "-V"], capture_output=True, text=True, timeout=15)
        out["iverilog"] = (p.stdout or p.stderr).splitlines()[0].strip()
    except Exception as exc:  # pragma: no cover
        out["iverilog"] = f"unavailable: {exc}"
    try:
        p = subprocess.run([vvp_bin(), "-V"], capture_output=True, text=True, timeout=15)
        out["vvp"] = (p.stdout or p.stderr).splitlines()[0].strip()
    except Exception as exc:  # pragma: no cover
        out["vvp"] = f"unavailable: {exc}"
    return out


def compile_design(force: bool = False) -> dict[str, Any]:
    """Compile RTL + model + TB into build/sim.vvp. Returns compile log."""
    global _compiled
    with _lock:
        if _compiled and VVP_PATH.exists() and not force:
            return {"compiled": True, "cached": True, "log": ""}
        BUILD_DIR.mkdir(parents=True, exist_ok=True)
        cmd = [
            iverilog_bin(), "-g2012", "-Wall",
            "-I", str(RTL_DIR),
            "-o", str(VVP_PATH),
            str(RTL_DIR / "nor_flash_ctrl.v"),
            str(SIM_DIR / "nor_flash_model.v"),
            str(SIM_DIR / "tb_nor.v"),
        ]
        p = subprocess.run(cmd, capture_output=True, text=True, cwd=str(REPO_ROOT), timeout=120)
        log = (p.stdout + p.stderr).strip()
        if p.returncode != 0 or not VVP_PATH.exists():
            _compiled = False
            raise RuntimeError(f"iverilog compilation failed (rc={p.returncode}):\n{log}")
        _compiled = True
        return {"compiled": True, "cached": False, "log": log}


def _write_audio_hex(path: Path, audio: bytes) -> None:
    # One whitespace-separated two-digit hex byte per token for $readmemh.
    path.write_text("".join(f"{b:02x}\n" for b in audio), encoding="ascii")


def run_simulation(
    audio: bytes,
    erase_cycle: int,
    reset_cycle: int | None = None,
    max_cycles: int = 320,
    keep_dir: Path | None = None,
) -> dict[str, Any]:
    """Run one scenario and return the audited trace payload."""
    if len(audio) != 64:
        raise ValueError("audio must be exactly 64 bytes")
    if not (0 <= erase_cycle <= 31):
        raise ValueError("erase_req_cycle must be in [0,31]")
    if reset_cycle is not None and not (0 <= reset_cycle <= max_cycles):
        raise ValueError("reset_cycle out of range")

    compile_design()

    if keep_dir is not None:
        case_dir = Path(keep_dir)
        case_dir.mkdir(parents=True, exist_ok=True)
        cleanup = False
    else:
        case_dir = Path(tempfile.mkdtemp(prefix="norcase_", dir=str(BUILD_DIR) if BUILD_DIR.exists() else None))
        cleanup = True

    try:
        _write_audio_hex(case_dir / "audio.hex", audio)
        cmd = [
            vvp_bin(), str(VVP_PATH),
            f"+ERASE_CYC={int(erase_cycle)}",
            f"+RESET_CYC={int(reset_cycle) if reset_cycle is not None else -1}",
            f"+MAX_CYC={int(max_cycles)}",
        ]
        proc = subprocess.run(
            cmd, cwd=str(case_dir), capture_output=True, text=True, timeout=60
        )
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        trace_file = case_dir / "trace.csv"
        if proc.returncode != 0 or not trace_file.exists():
            return {
                "ok": False,
                "error": f"vvp failed rc={proc.returncode}",
                "stdout": stdout[-4000:],
                "stderr": stderr[-4000:],
                "case_dir": str(case_dir),
            }
        csv_text = trace_file.read_text(encoding="utf-8", errors="replace")
        rows = parse_rows(csv_text)
        audit_result = audit(rows, audio, erase_cycle, reset_cycle)

        tb_summary = [line for line in stdout.splitlines() if line.startswith("TB_SUMMARY")]
        tb_samples = [line for line in stdout.splitlines() if line.startswith("TB_SAMPLE")]
        return {
            "ok": True,
            "case_dir": str(case_dir),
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

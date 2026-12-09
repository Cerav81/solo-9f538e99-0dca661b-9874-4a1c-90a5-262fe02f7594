"""FastAPI service: drive the Icarus Verilog NOR-flash controller simulation.

Start locally (with Icarus on PATH):
    uvicorn app.main:app --host 0.0.0.0 --port 8000
or via Docker Compose (see /workspace/docker-compose.yml).

Interactive API docs: http://localhost:8000/docs
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse

from .models import HealthResponse, SimRequest, UpdateSimulationRequest
from .selftest import run_all, run_headline
from .sim_runner import REPO_ROOT, compile_design, run_simulation, tool_versions
from .update_runner import compile_update_design, run_update_simulation

_compile_info: dict = {"compiled": False, "log": ""}
_update_compile_info: dict = {"compiled": False, "log": ""}


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        info = compile_design()
        _compile_info.update(info)
    except Exception as exc:  # surface in /health; /simulate will retry/report
        _compile_info.update({"compiled": False, "log": str(exc)})
    try:
        info = compile_update_design()
        _update_compile_info.update(info)
    except Exception as exc:
        _update_compile_info.update({"compiled": False, "log": str(exc)})
    yield


app = FastAPI(
    title="Voice-board NOR Flash Controller",
    version="1.0.0",
    description=(
        "Cycle-accurate simulation of the synthesizable single-clock NOR Flash "
        "controller. Submit 64 prompt bytes plus the erase-request beat and an "
        "optional reset beat; the service runs Icarus Verilog and returns the "
        "per-beat read addresses, erase state, output samples and completion "
        "receipt, together with an independent invariant audit."
    ),
    lifespan=lifespan,
)


@app.get("/health", response_model=HealthResponse, tags=["meta"])
def health() -> HealthResponse:
    return HealthResponse(
        status="ok" if _compile_info.get("compiled") else "degraded",
        compiled=bool(_compile_info.get("compiled")),
        update_compiled=bool(_update_compile_info.get("compiled")),
        tools=tool_versions(),
        repo_root=str(REPO_ROOT),
    )


@app.get("/", response_class=HTMLResponse, tags=["meta"])
def index() -> str:
    return """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>语音提示板 NOR Flash 控制器 · 仿真服务</title>
<style>body{font-family:system-ui,sans-serif;max-width:900px;margin:2rem auto;padding:0 1rem;line-height:1.6}
code,pre{background:#f4f4f5;border-radius:6px;padding:.15rem .4rem}pre{padding:1rem;overflow:auto}
a{color:#2563eb}</style></head><body>
<h1>语音提示板 · NOR Flash 控制器与停播换音 / 上电选版仿真</h1>
<p>同一颗 NOR Flash 存放 64 字节提示音与选版信息，换音与选版合用至多两个 4 KiB
扇区（A/B 双银行 + 版本记录）。原 <code>POST /simulate</code> 保持不变：第 0 拍起播、
第 8 拍首字节、每 4 拍一个、4 字节待播 FIFO、0..31 拍擦除请求与 64 拍内一次回执。</p>
<p>新增 <code>POST /simulate_update</code>：接收<strong>初装音频</strong>与<strong>最多两轮
换音数据</strong>；每轮可指定<code>power_off_after_req</code>（请求后第几拍断电），
不设则收到成功回执后断电。生效（版本记录写入）前断电，重启仍播上次生效的完整提示音；
生效后断电，重启播完整新版。复电试播沿用同一份闪存内容接下一轮。接口返回逐拍擦写、
生效、回执、复电、就绪与每轮试播结果，新版生效后才给一次成功回执。</p>
<ul>
<li>交互式文档（两个接口都可在 /docs 直接 Try it out）：<a href="/docs">/docs</a></li>
<li>OpenAPI schema：<a href="/openapi.json">/openapi.json</a></li>
<li>健康检查：<a href="/health">/health</a>（含 update_compiled）</li>
<li>原三项自测：<code>POST /selftest</code>（加 <code>?matrix=true</code> 跑全部 41 例）</li>
</ul>
<h2>换音接口 curl（默认两轮链路：第 1 轮请求后 60 拍断电（写入中途），第 2 轮回执后断电）</h2>
<pre>curl -s -X POST http://localhost:8000/simulate_update \
  -H 'Content-Type: application/json' -d '{
  "initial_audio_hex": "101112131415161718191a1b1c1d1e1f202122232425262728292a2b2c2d2e2f303132333435363738393a3b3c3d3e3f404142434445464748494a4b4c4d4e4f",
  "rounds": [
    {"audio_hex": "a0a1a2a3a4a5a6a7a8a9aaabacadaeafb0b1b2b3b4b5b6b7b8b9babbbcbdbebfc0c1c2c3c4c5c6c7c8c9cacbcccdcecfd0d1d2d3d4d5d6d7d8d9dadbdcdddedf",
     "power_off_after_req": 60},
    {"audio_hex": "202122232425262728292a2b2c2d2e2f303132333435363738393a3b3c3d3e3f404142434445464748494a4b4c4d4e4f505152535455565758595a5b5c5d5e5f",
     "power_off_after_req": null}
  ]
}' | python -m json.tool | less</pre>
<p>也可以用 <code>initial_audio</code> 与每轮 <code>audio</code> 整数数组（各 64 个 0..255）
代替 hex；<code>power_off_after_req</code> 省略或为 <code>null</code> 时在成功回执后断电。</p>
<h2>原 /simulate curl 示例</h2>
<pre>curl -s -X POST http://localhost:8000/simulate -H 'Content-Type: application/json' -d '{
  "audio_hex": "404d5a6774818e9ba8b5c2cfdce9f603101d2a3744515e6b7885929facb9c6d3e0edfa0714212e3b4855626f7c8996a3b0bdcad7e4f1fe0b1825323f4c596673",
  "erase_req_cycle": 12,
  "reset_cycle": null
}' | python -m json.tool | less</pre>
</body></html>"""


@app.post("/simulate", tags=["simulation"])
def simulate(req: SimRequest) -> JSONResponse:
    """Run one Icarus Verilog scenario and return the full audited trace."""
    try:
        result = run_simulation(
            audio=req.audio_bytes(),
            erase_cycle=req.erase_req_cycle,
            reset_cycle=req.reset_cycle,
            max_cycles=req.max_cycles,
        )
    except Exception as exc:  # compilation / environment failure
        raise HTTPException(status_code=500, detail=f"simulation runner error: {exc}") from exc

    if not result.get("ok"):
        raise HTTPException(status_code=502, detail=result)

    # Keep the response focused: the full per-cycle rows are under `trace`;
    # `trace_csv` is the exact CSV consumed by the checker.
    return JSONResponse(content=result)


@app.post("/simulate_update", tags=["simulation"])
@app.post("/update", tags=["simulation"])
@app.post("/simulate_audio_update", tags=["simulation"])
def simulate_update(req: UpdateSimulationRequest) -> JSONResponse:
    """Run the 64-byte prompt-replacement + power-cycle scenario.

    Primary path is ``POST /simulate_update``; ``/update`` and
    ``/simulate_audio_update`` are aliases for the same contract.

    Accepts the initial-install audio and up to two replacement rounds. Each
    round may set ``power_off_after_req`` (cut at request+N beats) or leave
    it null (cut after the single success receipt). The one Icarus run covers
    initial power-on version selection/trial, every erase/write/activation/
    receipt event, the power cuts/restores and the post-reboot trials, and
    returns the cycle-by-cycle trace plus an independent power-fail audit.
    """
    rounds = [(r.audio_bytes(), r.power_off_after_req) for r in req.rounds]
    try:
        result = run_update_simulation(
            initial_audio=req.initial_bytes(),
            rounds=rounds,
            max_cycles=req.max_cycles,
        )
    except Exception as exc:  # compilation / environment / validation failure
        raise HTTPException(status_code=500, detail=f"update simulation runner error: {exc}") from exc

    if not result.get("ok"):
        raise HTTPException(status_code=502, detail=result)

    return JSONResponse(content=result)


@app.post("/selftest", tags=["self-test"])
def selftest(matrix: bool = False) -> dict:
    """Run the three required self-tests (and optionally the full matrix)."""
    if matrix:
        return run_all(include_matrix=True)
    return {"headline": run_headline()}


@app.get("/report", tags=["meta"])
def report() -> JSONResponse:
    """Return the last offline self-test report if present (build/)."""
    path = REPO_ROOT / "build" / "selftest_final.json"
    if not path.exists():
        return JSONResponse(status_code=404, content={"error": "run scripts/run_checks.py first"})
    return JSONResponse(content=json.loads(path.read_text(encoding="utf-8")))

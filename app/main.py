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

from .models import HealthResponse, SimRequest
from .selftest import run_all, run_headline
from .sim_runner import REPO_ROOT, compile_design, run_simulation, tool_versions

_compile_info: dict = {"compiled": False, "log": ""}


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        info = compile_design()
        _compile_info.update(info)
    except Exception as exc:  # surface in /health; /simulate will retry/report
        _compile_info.update({"compiled": False, "log": str(exc)})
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
        tools=tool_versions(),
        repo_root=str(REPO_ROOT),
    )


@app.get("/", response_class=HTMLResponse, tags=["meta"])
def index() -> str:
    return """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>语音提示板 NOR Flash 控制器 · 仿真服务</title>
<style>body{font-family:system-ui,sans-serif;max-width:860px;margin:2rem auto;padding:0 1rem;line-height:1.6}
code,pre{background:#f4f4f5;border-radius:6px;padding:.15rem .4rem}pre{padding:1rem;overflow:auto}
a{color:#2563eb}</style></head><body>
<h1>语音提示板 · 单时钟 NOR Flash 控制器</h1>
<p>同一颗 NOR Flash 存放 64 字节提示音与日志扇区；播报第 0 拍起播、第 8 拍送出首字节、
此后每 4 拍一个样本，4 字节已读待播 FIFO；第 0～31 拍可发一次擦除请求，
擦除累计 24 工作拍（开始/恢复后至少 4 拍才接受挂起，挂起/恢复各 2 拍），
回执在请求后 64 拍内只回一次；同步复位取消本轮。</p>
<ul>
<li>交互式文档（从这里送入请求）：<a href="/docs">/docs</a></li>
<li>OpenAPI schema：<a href="/openapi.json">/openapi.json</a></li>
<li>健康检查：<a href="/health">/health</a></li>
<li>内置三项自测：<code>POST /selftest</code>（加 <code>?matrix=true</code> 跑全部 41 例）</li>
</ul>
<h2>curl 示例</h2>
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

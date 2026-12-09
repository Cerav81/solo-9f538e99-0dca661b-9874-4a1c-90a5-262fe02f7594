# 语音提示板 · 单时钟 NOR Flash 控制器（Verilog + Icarus + FastAPI）

同一颗 NOR Flash 同时存放 **64 字节语音提示音**与**日志扇区**。本仓库交付：

- **可综合 Verilog RTL**：`rtl/nor_flash_ctrl.v` —— 单时钟、同步复位的 NOR Flash
  控制器，含 4 字节已读待播 FIFO、固定节拍播放调度、后台擦除/挂起/恢复管理与完成回执；
- **闪存拍级模型**：`sim/nor_flash_model.v` —— 严格实现“空闲/挂起时每拍可读 1 字节、
  擦除累计 24 工作拍、开始/恢复后至少擦 4 拍才接受挂起、挂起/恢复各 2 拍且其间不可读”；
- **周期精确测试平台**：`sim/tb_nor.v` —— 输出逐拍 CSV 轨迹（读地址、擦除状态、
  输出样本、回执等 25 列），场景由 vvp plusarg 选择；
- **FastAPI 服务 + Docker Compose**：从 `/docs` 提交 64 字节提示音、擦除请求拍、
  可选复位拍，服务端调用 Icarus Verilog 仿真并返回逐拍结果与独立不变量审计；
- **Yosys 综合门禁**：`scripts/synth_check.sh` 综合控制器并确认 **0 个锁存器**；
- **全量自测矩阵**：`scripts/run_checks.py` 覆盖擦除请求拍 `e=0..31` 全部相位与
  9 个复位拍，共 41 例，全部通过。

详细实现说明、实测数据与余项见 [`REPORT.md`](REPORT.md)；机器可读结果在
[`reports/`](reports/)。

## 节拍契约（与题目逐条对应）

| 约定 | 实现 / 校验 |
|---|---|
| 起播为第 0 拍 | TB 在复位后第一个有效上升沿标记 cycle 0，`start` 同拍采样 |
| 第 8 拍送出首字节，此后每 4 拍一个 | 样本有效行恰为 `cycle = 8 + 4*j`（j=0..63），数据按序等于输入 64 字节 |
| 已读待播最多 4 字节 | 深度 4 的同步 FIFO，`fifo_level` 全程 0..4，校验器断言不超限 |
| 第 0～31 拍可发一次擦除请求 | API 用 Pydantic 限制 `erase_req_cycle ∈ [0,31]`，TB 只发一个脉冲 |
| 擦完才发回执，请求后 64 拍内只回一次 | `erase_ack` 单周期脉冲，仅在模型 `edone` 之后；实测延迟 57..60 拍 |
| 空闲或擦除已挂起时每拍可读 1 字节 | 模型组合读，`rd=1` 且 `fstate∈{IDLE,SUSP}` 的每拍给出对应字节 |
| 擦除累计 24 工作拍 | 模型 `ework` 计数到 24 才 `edone` 并回 IDLE、把日志扇区填 0xFF |
| 开始/恢复后至少擦 4 拍才接受挂起 | 模型在 `segwork≥4` 时才响应 `sus`；校验器逐脉冲核对 |
| 挂起/恢复各 2 拍，其间不能读 | `FS_SUSW/FS_RESW` 各恰好 2 行；所有读拍的状态必须是 IDLE/SUSP |
| 同步复位取消本轮，播放/擦除回空闲 | `rst` 同步高有效，DUT 与模型同时复位；复位后无样本、无回执、状态全 IDLE |

## 用 Docker Compose 启动（推荐）

```bash
cd /workspace
docker compose up --build
# 服务监听 http://localhost:8000
# 交互式文档：http://localhost:8000/docs
```

镜像基于 `python:3.12-slim`，通过 apt 安装 `iverilog` 与 `yosys`（Debian bookworm
为 Icarus 11.0 / Yosys 0.23），pip 安装 FastAPI/uvicorn/Pydantic。启动时 lifespan
会自动编译一次仿真二进制到 `/app/build/sim.vvp`。

### 从 /docs 送入请求

打开 `http://localhost:8000/docs` → `POST /simulate` → “Try it out”，请求体：

```json
{
  "audio_hex": "404d5a6774818e9ba8b5c2cfdce9f603101d2a3744515e6b7885929facb9c6d3e0edfa0714212e3b4855626f7c8996a3b0bdcad7e4f1fe0b1825323f4c596673",
  "erase_req_cycle": 12,
  "reset_cycle": null,
  "max_cycles": 320
}
```

- `audio_hex`：128 个十六进制字符 = 64 字节（也可用 `audio: [0,1,...]` 传 64 个
  0..255 整数，二者择一，`audio` 优先）；
- `erase_req_cycle`：擦除请求拍，整数 0..31；
- `reset_cycle`：可选复位拍（例如 `45`），`null` 表示不复位；
- Swagger 里该请求已带默认值，可直接 Execute。

也可以用 curl：

```bash
curl -s -X POST http://localhost:8000/simulate \
  -H 'Content-Type: application/json' \
  -d '{"audio_hex":"000102...3f","erase_req_cycle":0}' | jq '.passed, .summary'
```

### 响应内容

`POST /simulate` 返回（节选）：

- `passed`：独立审计是否全部通过；
- `checks[]`：每条不变量的 `{id,title,ok,detail}`（节拍调度、数据顺序、回执时限、
  挂起规则、读地址序列、FIFO 深度、复位语义等）；
- `summary`：请求/复位拍、`ers/sus/res/edone/ack` 脉冲所在拍、回执延迟、状态迁移、
  最大 FIFO 水位；
- `samples[]`：每个输出样本的 `{idx,cycle,data,hex}`；
- `reads[]`：每个读拍的 `{cycle,addr,addr_hex,data,fstate}`；
- `trace[]`：**逐拍行**（与 `trace_csv` 同构），字段见下表；
- `trace_csv`：测试平台写出的原始 CSV；
- `tb_summary`：Testbench 内监视器的 `TB_SUMMARY` 行。

其它端点：`GET /health`（工具版本与编译状态）、`GET /`（中文说明与 curl 示例）、
`POST /selftest`（三项规定自测；`?matrix=true` 追加 41 例矩阵）、
`GET /report`（最近一次离线报告）。

## 本地直接运行（无 Docker）

需要 Icarus Verilog（`iverilog`/`vvp`，建议 11+）与 Python 3.10+：

```bash
pip install fastapi "uvicorn[standard]" pydantic
export PATH=/path/to/iverilog/bin:$PATH      # 若不在 PATH
bash scripts/run_api_local.sh                 # 默认 0.0.0.0:8000，可用 PORT=8001
```

离线自测矩阵（会自动编译，约 20 秒）：

```bash
python scripts/run_checks.py --json reports/selftest_report.json
# 只跑三项规定用例：
python scripts/run_checks.py --no-matrix
```

综合与锁存器门禁：

```bash
# 需要 yosys（0.23+）；Debian: apt install yosys（综合 ABC 还需 berkeley-abc）
scripts/synth_check.sh
# 结果写入 reports/synth_check.txt，网表写入 build/nor_flash_ctrl_synth.v
```

单次仿真手动运行：

```bash
iverilog -g2012 -Wall -I rtl -o build/sim.vvp \
  rtl/nor_flash_ctrl.v sim/nor_flash_model.v sim/tb_nor.v
mkdir -p build/case && cp audio.hex build/case/
(cd build/case && vvp ../sim.vvp +ERASE_CYC=12 +RESET_CYC=-1 +MAX_CYC=320)
# build/case/trace.csv 即逐拍轨迹，stdout 有 TB_SUMMARY / TB_SAMPLE
```

## CSV 逐拍列（`trace.csv`）

`cycle, rst, start, erase_req, ers, sus, res, rd, addr, rdata, fstate, ework,
segwork, trcnt, edone, estatus, fifo_level, sample_data, sample_valid,
erase_ack, play_done, underrun, tick, rd_issue, ers_addr`

- `fstate`（闪存模型状态）：0=IDLE，1=ERASE，2=SUSW（挂起过渡），3=SUSP，
  4=RESW（恢复过渡）；
- `estatus`（控制器擦除相位）：0=IDLE，1=WAITFILL，2=ERASE，3=SUSW，4=SUSP，
  5=RESW，6=DONE；
- `addr`/`rdata` 为该读拍的 24 位字节地址与闪存返回字节；提示音位于
  `0x000000..0x00003F`，日志扇区擦除目标为 `0x100000`（4 KiB）。

## 目录结构

```
app/                FastAPI 服务：main.py / models.py / sim_runner.py / checker.py / selftest.py
rtl/
  nor_flash_ctrl.v  可综合控制器（单时钟、同步复位、单一 always 块）
  flash_defs.vh     节拍常量与状态编码（RTL/模型/TB 共享）
sim/
  nor_flash_model.v 拍级 NOR Flash 模型（仅仿真，不综合）
  tb_nor.v          场景驱动 + CSV 轨迹 + 协议监视器
synth/nor_ctrl.ys   Yosys 综合脚本
scripts/
  run_checks.py     三项自测 + e=0..31/复位矩阵，产出 JSON 报告
  tune.py           策略调参用的快速场景脚本
  synth_check.sh    Yosys 综合 + 锁存器门禁
  run_api_local.sh  本地启动 API
reports/            实测报告（矩阵 JSON、综合审计、API 样例响应）
Dockerfile          镜像（python:3.12-slim + iverilog + yosys + FastAPI）
docker-compose.yml  docker compose up --build → :8000/docs
```

## 验证结论（摘要）

- 41/41 矩阵用例通过（Icarus 13.0 与 Debian bookworm 的 Icarus 11.0 结果一致）；
  无读违规、无 FIFO 下溢、64 个样本节拍/数据全部正确；回执延迟 57..60 拍（≤64）。
- 三项规定自测（同拍请求 e=0、播报中擦除 e=12、复位 R=45）全部 PASS。
- Yosys 0.23 与 0.71 综合均 `check: 0 problems`，最终统计与网表中 **0 个
  `$_DLATCH_*` 锁存单元**。
- 完整数据与分析见 [`REPORT.md`](REPORT.md)。

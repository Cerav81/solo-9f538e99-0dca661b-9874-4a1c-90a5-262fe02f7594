# 实现与实测报告：语音提示板 NOR Flash 控制器

日期：2026-12-08　仓库：`/workspace`（分支 `main`，基线提交 `e3a0d95` 为空的平台归档，
全部工程为本轮新建）。

## 1. 任务要求与交付对照

题目要求用可综合 Verilog 做单时钟 NOR Flash 控制器，同颗闪存并存 64 字节提示音与
日志扇区，播报中后台擦除下一块日志扇区；用 Docker Compose 起 FastAPI，从 `/docs`
送入提示音、擦除请求拍与可选复位拍；Icarus 仿真返回逐拍读地址、擦除状态、输出样本
与完成回执；Yosys 综合确认无锁存器；并自测同拍请求、播报中擦除、复位三种情形。

| 要求 | 交付位置 | 实测结论 |
|---|---|---|
| 可综合单时钟控制器 | `rtl/nor_flash_ctrl.v`（单 `always @(posedge clk)`，全寄存器同步） | Yosys 0.23/0.71 综合 0 锁存、`check` 0 问题 |
| 第 0 拍起播、第 8 拍首字节、每 4 拍一个 | 播放输出 FSM + 槽位比较 `7+4*out_idx` | 64 样本恰在 `8,12,…,260` 拍，数据逐字节一致 |
| 已读待播 ≤4 字节 | 深度 4 同步 FIFO（`fifo_cnt` 0..4） | 全部 41 例 `max_fifo_level=4` 且无下溢 |
| 0..31 拍一次擦除请求 | API 校验 + TB plusarg + RTL 轮询 | 32 个请求相位 `e=0..31` 全部覆盖 |
| 擦完才回执、64 拍内只回一次 | 仅在模型 `edone` 后置 `erase_ack` 单脉冲 | 每例恰好 1 个 ack；延迟 57..60 拍（上限 64） |
| 拍级闪存模型 | `sim/nor_flash_model.v` | 空闲/挂起每拍 1 字节；24 工作拍；min-4；2+2 过渡 |
| 挂起/恢复各 2 拍且不可读 | 模型 `FS_SUSW/FS_RESW` 双拍计数器 + 读门控 | 所有读拍 `fstate∈{IDLE,SUSP}`，过渡段长度全为 2 |
| 同步复位取消本轮 | `rst` 同时接 DUT 与模型，复位分支优先级最高 | 9 个复位相位 + R=0..120 穷举扫描，复位后全 IDLE、无残余回执 |
| Docker Compose + FastAPI + /docs | `Dockerfile`、`docker-compose.yml`、`app/` | 本地用同版本 Debian 工具链与 TestClient/HTTP 实测通过（见 §5 余项） |
| Icarus 仿真与逐拍返回 | `sim/tb_nor.v` + `app/sim_runner.py` + `app/checker.py` | Icarus 13.0 与 Debian bookworm Icarus 11.0 结果一致 |
| Yosys 无锁存器 | `synth/nor_ctrl.ys` + `scripts/synth_check.sh` | `reports/synth_check.txt`：`RESULT: PASS` |
| 三项自测 | `scripts/run_checks.py`、`POST /selftest` | 3/3 PASS；41 例矩阵 41/41 PASS |

## 2. 周期坐标与仿真约定

- 时钟 10 ns 周期；TB 先保持 2 个上升沿的同步复位，随后第一个有效上升沿编号为
  **cycle 0**。cycle c 的激励在其前一个 negedge 驱动，CSV 第 c 行在该上升沿后
  `#1` 采样，即“第 c 拍结束后的稳定寄存器状态”。
- 该坐标与题目节拍口径一致：`start` 在 cycle 0 被采样，首样本 `sample_valid` 出现在
  CSV 第 8 行（由独立检查器逐行验证，而非仅靠 DUT 自报）。
- 场景参数经 vvp plusarg 运行时选择（`+ERASE_CYC`、`+RESET_CYC`、`+MAX_CYC`），
  64 字节音频由 `$readmemh("audio.hex", u_flash.mem, 0, 63)` 载入每个用例独立的
  工作目录；一次编译、矩阵复用。

## 3. 微架构与实现要点

### 3.1 接口与地址映射（`rtl/flash_defs.vh`）

- 提示音基址 `PROMPT_BASE=0x000000`，64 字节；下一块日志扇区
  `LOG_SECTOR_BASE=0x100000`，扇区 4096 字节（模型完成擦除时把该扇区填 `0xFF`）。
- 状态编码：闪存 `FS_IDLE/ERASE/SUSW/SUSP/RESW`（0..4）；控制器 `ES_IDLE/
  WAITFILL/ERASE/SUSW/SUSP/RESW/DONE`（0..6），全部进入 CSV。

### 3.2 播放通路

- `tick` 在 cycle-0 起清零并每拍 +1（CSV 中 `tick[c]=c`）。输出槽 j 的绝对拍为
  `S_j=8+4j`；由于寄存器在沿后更新，槽命中条件写作 `tick == 7+4*out_idx`，
  在 `S_j` 沿弹出 FIFO 最旧字节并置 `sample_valid/sample_data`。
- 读引擎以 1 拍/字节的流水节奏输出 `flash_rd/flash_addr`：模型对当前地址组合返回
  `rdata`，控制器在下一沿把该字节写入 4 深 FIFO；用 `cnt_after = fifo_cnt + push -
  pop` 做同沿收发的水位计算，保证 FIFO 永不超 4、写使能在满且无同沿弹出时被屏蔽。
- 读发出还要求模型当前状态可读且上一拍没有擦除命令脉冲（`cmd_prev`），从时序上保证
  “发出的读拍”在模型更新后仍处于 IDLE/SUSP——检查器在全轨迹上验证零违规。

### 3.3 闪存拍级模型（`sim/nor_flash_model.v`，仅仿真不综合）

- `FS_IDLE` 收到 `ers` 进入 `FS_ERASE`，清零累计/段计数并锁存擦除地址；
- `FS_ERASE` 每拍累加 `ework`（总计 24）与 `segwork`（本段计数）；
  收到 `sus` 且 `segwork≥4` 才进入 `FS_SUSW`；`ework+1≥24` 的工作拍完成：
  `edone` 单脉冲、回 `FS_IDLE`、扇区填 FF；
- `FS_SUSW/FS_RESW` 用 2 拍倒计时（`trcnt=2→1→切换`），期间 `can_rd=0`；
- `FS_SUSP` 可逐拍读；收到 `res` 进 `FS_RESW` 并把 `segwork` 清零（min-4 重新计时）；
- 同步 `rst` 把模型与控制器一起拉回 IDLE。

### 3.4 擦除调度策略（本轮调参的核心）

朴素“按 FIFO 水位频繁挂起”会产生 4 个挂起片段、回执迟到 79 拍（e=0）。最终策略
（常量集中在控制器 `localparam`，可综合）：

1. **WAITFILL 预取**：请求进入后先等 FIFO 达到 4 字节（用 `cnt_after` 即时判定）
   再发 `ers`。因此即使 `erase_req` 与 `start` 同在第 0 拍，首字节节拍也不受影响。
2. **分段长擦 + 低水位保护**：`ES_ERASE` 中，当 `segwork≥4`（模型亦强制）且满足
   “`fifo_cnt≤2`（低水位安全阀）”或“`segwork≥12`（段长目标）”，发 `sus`。
3. **挂起窗口快速补满到 3 字节即恢复**（`RESUME_FILL=3`）：读流在 SUSP 以
   1 字节/拍回填；恢复后下一段的低水位阀会再次提前停车，安全性由全相位矩阵背书。
4. **近完成抑制**：观测到 `flash_ework≥20` 后不再发起新挂起，让最后一段直接跑完
   24 工作拍，避免“只剩 1~2 个工作拍却额外挂起/恢复”的无效开销。
5. 请求只在当前播放轮内被接受（`erase_req && (playing || start)`）：复位后若宿主
   未重新起播，迟到的擦除请求被忽略（对应 R<e 的复位扫描用例）。

最终所有 32 个请求相位都恰好经历 **3 次挂起/恢复**，回执延迟收敛到 57..60 拍。

### 3.5 软件链路

- `app/sim_runner.py`：定位仓库根与工具链（`IVERILOG_BIN/VVP_BIN` 或 PATH），
  进程内加锁编译一次 `build/sim.vvp`；每个请求在独立临时目录写 `audio.hex` 并运行
  `vvp`（约 0.5 s/请求，含进程开销），解析 `trace.csv`。
- `app/checker.py`：**独立于 RTL 策略**的审计器，把 CSV 还原为逐拍结构并校验
  §1 全部不变量，输出每条 `Check` 与事件列表（样本、读、状态迁移、脉冲时刻）。
- `app/models.py`：Pydantic v2 校验 64 字节音频（hex 或整数数组）、e∈[0,31]、
  复位拍范围；`app/main.py` 提供 `/docs`（FastAPI 自带 Swagger）、`/simulate`、
  `/health`、`/selftest`、`/report` 与中文首页。
- `scripts/run_checks.py`：离线矩阵，写 `reports/selftest_report.json`；
  `scripts/synth_check.sh`：Yosys 综合 + 锁存器门禁并写 `reports/synth_check.txt`。

## 4. 实测结果

### 4.1 工具链

| 组件 | 沙箱实测版本 | 说明 |
|---|---|---|
| Icarus Verilog | 13.0（conda-forge，用户态） | 开发与 HTTP 联调 |
| Icarus Verilog（Debian bookworm 包） | **11.0-1.1+b1**（解包 `iverilog_11.0-1.1+b1_amd64.deb` 实测） | 与 Dockerfile 在 bookworm 基线上 `apt install iverilog` 同版本 |
| Yosys | 0.71（conda）与 **0.23-6**（Debian 包 + berkeley-abc 解压实测） | Dockerfile 装的是 0.23 |
| Python / FastAPI / Pydantic | 3.12.16 / 0.165.2 / 2.14.4 | `requirements.txt` 已钉版本 |
| 容器运行时 | 沙箱无 docker/daemon、非 root | 见 §5 余项 |

### 4.2 三项规定自测（Icarus 13，`reports/selftest_report.json`）

| 用例 | 输入 | 样本 | 关键脉冲拍 | 回执 | TB 监视器 |
|---|---|---|---|---|---|
| 同拍请求 | e=0，无复位，音频 00..3F | 64 个，节拍 8+4j 全对 | ers=5；sus=13,29,45；res=20,36,52；edone=59 | **ack=60，延迟 60** | samples=64 acks=1 edones=1 read_viol=0 underrun=0 |
| 播报中擦除 | e=12，无复位 | 64 个全对 | ers=13；sus=21,37,53；res=28,44,60；edone=68 | **ack=69，延迟 57** | 同上全 0 违规 |
| 复位取消 | e=12，R=45 | 10 个（拍 8..44，j=0..9） | 复位前 sus=21,37、res=28,44；R=45 同步清零 | **无 ack、无 edone** | samples=10 acks=0 edones=0 read_viol=0 underrun=0 |

复位用例中第 10 个样本在拍 44（复位前最后一个槽位），拍 45 复位行无样本/回执，
其后 255 行控制器与模型均保持 IDLE（检查器 `reset_returns_idle` 等通过）。

### 4.3 全相位矩阵（41 例，Icarus 13 与 11 结果完全一致）

- `e=0..31` 各一次无复位场景：**32/32 PASS**；每例 64 样本节拍/数据正确、
  读地址恰为 `0x00..0x3f` 连续 64 拍、FIFO 峰值 4、零违规、零下溢、恰好 1 ack。
- 回执延迟（ack 拍 − e）分布：**最小 57、最大 60**（e=0 因同拍预取对齐为 60；
  其余多为 57/58），全部满足 `≤64` 且保留至少 4 拍余量。绝对 ack 拍随 e 平移
  （e=31 时 ack=89，仍在 e+64=95 内）。
- 复位扫描 `R ∈ {8,20,40,45,60,80,120,200,262}`（e=12）：**9/9 PASS**。
  R=8/20 时复位早于擦除启动，仅产出 0/3 个前缀样本且擦除请求被轮次门控忽略；
  R=40/45/60 在擦除/过渡中复位，无回执；R≥80 时擦除已在拍 67 完成（延迟 55），
  复位发生在完成之后，64 样本齐全且唯一 ack 位于复位前，复位后回空闲。
- 额外做了 `R=0..120`（e=12，121 例）与 `R=0..79 + 若干晚拍`（e=0）的穷举扫描：
  200+ 例中仅 R=0 一处被检查器自身的“读前缀必须非空”误判（R=0 与起播同拍，
  复位优先、本轮在任何读之前取消，空前缀本就正确）；修正检查器后该语义通过，
  RTL 行为无需改动。
- Icarus 11.0（Docker bookworm 同款）重跑同一矩阵：`Matrix total=41 failed=[]
  ack latency range=57..60`，报告存 `reports/selftest_report_iverilog11.json`。

### 4.4 Yosys 综合与锁存器

`scripts/synth_check.sh` 用 `synth/nor_ctrl.ys`（`read_verilog -sv -I rtl` →
`hierarchy -top nor_flash_ctrl` → `synth -flatten` → `check` → `stat` →
`write_verilog`）。Yosys 0.23 结果（`reports/synth_check.txt`）：

- `Checking module nor_flash_ctrl... Found and reported 0 problems.`（多次 check 均 0）；
- 最终统计 401 cells / 314 wires，单元全部为触发器（`$_DFF_P_`、`$_DFFE_PP_`、
  `$_SDFF*`）与组合门/`$_MUX_`；
- 最终统计块 `$_DLATCH` 计数 = **0**；输出网表 `build/nor_flash_ctrl_synth.v`
  中 `DLATCH/$latch` 匹配 = **0**；日志中 PROC_DLATCH 对 FIFO 写使能的结论是
  “No latch inferred”。Yosys 0.71 同样 0 锁存、0 问题（378 cells）。

### 4.5 FastAPI / /docs 实测

- 以 appenv（FastAPI 0.165.2）启动 uvicorn，`GET /health` 返回
  `status=ok, compiled=true` 与工具版本；`GET /docs` 返回 200 且为 Swagger UI；
  `/openapi.json` 含 `/`、`/health`、`/simulate`、`/selftest`、`/report`。
- HTTP `POST /simulate`：hex 音频 e=0 → 200 `passed=true`，样本首项
  `(cycle=8,hex=40)`、末项 `(260,73)`（与演示音频一致），ack=60/lat=60；
  整数数组音频 e=12 → passed、lat=57；`reset_cycle=45` → passed、10 样本、无 ack。
- 非法音频（1 字节 hex）与 `erase_req_cycle=32` 均返回 **422**。
- `POST /selftest`（HTTP）三项 headline 全 `passed=true`；TestClient 对最终清理后的
  RTL 再跑 `/simulate`（321 行轨迹、CSV 20 KB）与 `/selftest` 均通过。
- 单次仿真端到端约 0.5 s（含 vvp 进程与 CSV 解析）。

## 5. 收尾核对与余项

### 5.1 改动核对

- 新增工程文件（均在 `/workspace`，git 工作树）：`rtl/`（2）、`sim/`（2）、
  `app/`（5 个 Python + `__init__`）、`scripts/`（4）、`synth/`（1）、
  `Dockerfile`、`docker-compose.yml`、`requirements.txt`、`.dockerignore`、
  `.gitignore`、`README.md`、`REPORT.md`、`reports/`（3 份证据）。
- `build/`（仿真二进制、逐用例 CSV、Yosys 日志/网表）已被 `.gitignore` 忽略，
  可用 `scripts/run_checks.py` 与 `scripts/synth_check.sh` 再生。
- 未做 git commit（按约定仅在用户明确要求时提交）；当前仍在 `main`，基线提交未改动。

### 5.2 已知限制 / 余项

1. **本沙箱没有 Docker 守护进程与 docker CLI，且账户非 root**，因此未能实际执行
   `docker compose up --build`。已做的等价验证：(a) 用 `yaml` 解析校验 compose；
   (b) 从 Debian 官方仓库下载并解包 Dockerfile 将安装的 **Icarus 11.0** 与
   **Yosys 0.23 + berkeley-abc** 实测编译/仿真/综合全部通过；(c) FastAPI 栈用与
   `requirements.txt` 相同的钉版在 Python 3.12 实测 HTTP/TestClient。评测环境若有
   Docker，`docker compose up --build` 应可直接工作；若 `python:3.12-slim` 基线已
   切换到更新的 Debian（trixie，Icarus 12/13、Yosys 更新），代码也已在 Icarus 13 /
   Yosys 0.71 上验证。
2. 综合使用 Yosys 通用门单元映射，未对接具体工艺库/时序约束；“无锁存器”是 RTL
   结构与 Yosys 映射层面的结论（全部状态在时钟沿更新、组合输出完整赋值）。
3. 闪存模型是题目指定的拍级行为模型（读数据按拍组合返回、擦除时间用工作拍计数
   抽象），未建模真实 NOR 的命令时序、页编程、坏块与电气参数；控制器接口（命令
   脉冲/状态/读数据）按该模型定义，接真实闪存时需补命令序列与读延迟适配。
4. 策略常量（段目标 12、低水位 2、恢复水位 3、近完成阈值 20）是在“4 字节 FIFO +
   题给时序”下经 e=0..31 全相位矩阵与 200+ 复位扫描选出的稳妥点（最坏回执延迟
   60/64）；若未来调整 FIFO 深度、样本节拍或擦除拍数，需重跑 `scripts/run_checks.py`
   与 `scripts/tune.py`。
5. API 当前为单进程本地仿真（每请求独立临时目录、共享只读 `sim.vvp`，编译加锁），
   未做鉴权与多副本部署；符合本任务“从 /docs 送入”的定位。

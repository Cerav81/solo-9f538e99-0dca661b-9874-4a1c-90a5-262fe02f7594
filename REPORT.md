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

---

# 第二部分：停播换音与上电选版（`POST /simulate_update`，2026-12-09 新增）

## 6. 新任务要求与交付对照

在原语音板控制器基础上，本轮新增“检修停播更换 64 字节提示音”的完整仿真接口：
接收初装音频与最多两轮换音数据，每轮可指定请求后第几拍断电（不设则收到成功回执
后断电）；复电试播后沿用同一闪存内容接下一轮；生效前断电重启播上次生效的完整
提示音，生效后断电重启播完整新版；提示音与选版信息合用至多两个 4 KiB 扇区；擦除
沿用原时序、写入每拍至多一字节、位只能 1→0、已完成擦写断电保留；可综合无锁存
RTL 完成换音与上电选版；接口返回逐拍擦写/生效/回执/复电/就绪/试播；新版生效后
才给一次成功回执；试播第 8 拍起每 4 拍一字节、已读待播 ≤4；兼容原 `/simulate`；
Docker Compose 可启动。

| 要求 | 交付位置 | 实测结论 |
|---|---|---|
| 新仿真接口（初装 + ≤2 轮 + 每轮断电拍） | `app/models.py` `UpdateSimulationRequest/UpdateRoundRequest`、`app/main.py` `POST /simulate_update` | HTTP 200；`{}` 默认两轮演示 0.55 s 返回 `passed=true` |
| 两扇区容纳提示音+选版信息 | `rtl/update_defs.vh`：银行 A `0x000000`、B `0x001000`，各 4 KiB；音频 @0x00..0x3F、版本记录 @0x40 | 检查器 `two_sector_footprint`：全部 rd/wr/ers 地址在 `0x0..0x1fff` |
| 断电拍语义（请求后第 N 拍 / 回执后） | `sim/tb_update.v` 调度器；`power_off_after_req`；`null`→ack+3 | 137 偏移扫描 + 24 组合逐例断言 `cut == req+off` 或 cut>ack |
| 生效前断电→旧完整版；生效后→新完整版 | A/B + 版本记录提交点；`app/update_checker.py` 闪存重放选版 | 166/166 场景三会话数据与重放选版逐字节一致 |
| 擦除沿用原时序 | `voice_flash_model.v` 复用 `flash_defs.vh` 的 24 工作拍/min-4/2+2 状态机 | 每轮恰 1 次 ers/edone，ework 达 24，单调；截断用例 max ework<24 |
| 每拍最多 1 字节写、位仅 1→0、掉电保留 | 模型写口 `mem[a] <= mem[a] & d`；RTL 每拍一个 `flash_wr`；`rst` 只复位 FSM 不清 mem | 每轮 64 写在连续行、地址/数据顺序正确；检查器重放与全部读回一致 |
| 可综合、无锁存、换音+上电选版 RTL | `rtl/voice_update_ctrl.v`（单 `always @(posedge clk)`） | Yosys 0.71 `check 0 problems`，统计块/网表 `$_DLATCH`=0 |
| 逐拍擦写/生效/回执/复电/就绪/试播返回 | 38 列 `trace.csv` + `rounds[]`/`sessions[]`/`summary` | 事件拍：ready/trial_start、activate、ack、outage 全部分类回报 |
| 新版生效后才一次成功回执 | 提交写→`activate`（+1 行）→`update_ack`（再 +1 行）单脉冲 | 每个完整轮恰 1 activate+1 ack 且顺序严格；边界断电抑制回执亦被审计 |
| 试播节拍/ FIFO 契约 | 复用原槽位 `7+4*out_idx` 与深度 4 FIFO | 166 场景 ×3 会话 = 498 次 64 样本，本地节拍恰 8+4j，max fifo=4，零 underrun |
| 兼容原 `/simulate` | 原 RTL/TB/checker/runner/端点未改契约；`models.py` 仅新增类与 `HealthResponse` 可选字段 | HTTP `/simulate` e=12 passed（ack=69）；`/selftest` 3/3；原矩阵 41/41 |
| Docker Compose 启动 | 现有 `Dockerfile`/`docker-compose.yml` 无需改；新文件均在既有 COPY 目录内；lifespan 增编译 update.vvp | 沙箱无 docker；以同钉版依赖 + Icarus 13/Yosys 0.71 全链路实测（基线另在 Icarus 11/Yosys 0.23 验证过） |

## 7. 微架构与协议

### 7.1 A/B 银行与提交（commit）方案

每个 4 KiB 扇区一个银行：`audio[64]` 在偏移 0，1 字节版本记录在偏移 `0x40`
（其余未用）。初装镜像由 runner 写成 8192 个 hex token 的 `initial_image.hex`
（A 的前 64 字节=初装音频、`mem[0x40]=0x01`，其余 `0xFF`；B 全 `0xFF`），
TB 用 `$readmemh(..., u_flash.mem, 0, 8191)` 一次性载入，避免模型初始化块与
`$readmemh` 的竞态。版本号是普通代次值（目标扇区先整扇区擦除，记录位置回到
`0xFF` 后再写）：初装 A=1，第 1 轮写入非活动银行并记 `sel_gen+1`（=2），
第 2 轮再交替到另一银行记 3。

**原子生效点 = 版本记录那一笔单字节写**。64 个音频字节全部写完后才写记录；
记录写脉冲行 `cw` 由模型在下一沿采样落盘。控制器在 `cw+1` 行发 `activate`
（与记录物理生效同一定点后），`cw+2` 行发唯一 `update_ack`。因此：

- 断电发生在记录生效沿之前（含 `P=cw+1` 的复位沿抢占）→ 目标银行记录仍为
  `0xFF`/旧值，上电选版只认旧的最高有效版本 → 播上次完整提示音；
- 记录已生效（`P>cw+1`）→ 新银行版本号最高 → 播完整新版。

单轮稠密扫描实测的固定相位（请求行 q=290，与 offset 无关的轮内相对时序）：

| 轮内事件 | 相对请求行 | 说明 |
|---|---|---|
| `upd_req`/`ers` 同 row | q+0 | 请求在沿 q 被采样，DUT 同沿置 `flash_ers` |
| 模型 `edone` | q+25 | 24 个擦除工作拍 + 命令采样/完成脉冲对齐（与原控制器同约定） |
| 首个音频写 `wr` | q+28 | DUT 在 edone 脉冲后一行见到完成，进入 WRITE，下一手握手发写 |
| 64 个音频写 | q+28 .. q+91 | 连续 64 行，地址 target+0..63，数据逐字节 |
| 提交记录写 `cw` | q+92（绝对 381） | `waddr=bank+0x40, wdata=新版本` |
| `activate` | q+93（382） | 提交在该沿被模型应用 |
| `update_ack` | q+94（383） | 严格晚于生效一行 |
| `null` 偏移断电 | q+96（386） | ack 后 3 行，断电窗 386..391 |

于是偏移边界行为被精确验证：`off≤25` 擦除段断电；`26..27` 擦完未写；
`28..91` 音频前缀（off=91 时 64 个音频写恰在 P−1 完成、提交行即断电行被
复位抢占）；`off=92` 提交笔的生效沿恰为断电沿（记录未落盘）；`off=93`
记录已落盘且 activate 已发、ack 行恰为断电行（新版生效、回执随断电丢失，
检查器以 `ack_preempted_by_cut` 确认选新版）；`off≥94` 与 `null` 完整回执。

### 7.2 RTL（`rtl/voice_update_ctrl.v`）

单时钟、同步高有效 `rst`、单一 `always @(posedge clk)`；所有输出寄存器在
复位分支或默认脉冲+状态分支中完整赋值，Yosys 推断为纯触发器/组合门，无锁存。
相位 `US_*`（4 bit）：`POR→SEL_A→SEL_AC→SEL_B→SEL_BC→DECIDE→PLAY`
（上电选版与试播）；`PLAY` 中接受 `upd_req` 后
`ERASE→WRITE→COMMIT→COM_WAIT→ACT→DONE`（一轮换音）。

- 选版读序列与播放读复用同一读端口但用 mux 区分：`SEL_A/B` 各发一拍
  `flash_rd/addr=bank+0x40`，随后 `SEL_AC/BC` 用 `flash_rd && flash_can_rd`
  捕获记录到 `sel_rec_a/b`；`DECIDE` 组合比较（双有效取大者，相等取 A；
  仅 B 有效取 B；否则 A 并兜底 v1），置 `sel_bank/sel_gen/ready/ready_ev`，
  同沿启动试播（`playing=1,tick=0,trial_start=1`）。
- 试播通路原样移植原控制器的深度 4 同步 FIFO 与槽位公式
  `slot_tick=7+4*out_idx`（首样本在 trial_start 行 +8），`cnt_after` 同沿
  收发水位计算保证 `fifo_cnt≤4`、槽位不丢字节；FIFO 写入由
  `audio_read_phase=(us==US_PLAY)` 门控，选版记录不会误入音频 FIFO。
- 换音数据走标准 valid/ready 流：`host_ready = (us==US_WRITE)` 组合输出；
  TB 源在握手沿推进字节。WRITE 态每接受一个字节就同沿发一个 `flash_wr`
  （地址 `tgt_base+widx`、数据 `host_data`）并递增 `widx/wr_count`，
  第 64 字节后转 COMMIT——因此**每行至多一个写脉冲、每拍至多一字节**。
- 擦除只发一次 `flash_ers`（目标=非活动银行基址），不挂起/恢复（换音发生在
  停播期，无并发播放），但模型保留完整挂起时序以“沿用原有时序”。

### 7.3 闪存模型（`sim/voice_flash_model.v`，仅仿真）

在原 `nor_flash_model.v` 的擦除 FSM（`FS_IDLE/ERASE/SUSW/SUSP/RESW`、
`EWORK=24`、`MIN_SEG_WORK=4`、过渡 2 拍、edone 单脉冲、完成时扇区填 FF）
基础上增加写口 `wr/waddr/wdata`：时钟沿非复位时
`mem[waddr] = mem[waddr] & wdata`，精确建模 NOR 只能 1→0；`rst` 只清命令
FSM/计数器，`mem` 保持——一次 vvp 运行内的多次断电共享同一模型内存，等价于
闪存内容跨上电保留。TB 对 `sus/res` 接 0（新流程不挂起）。

### 7.4 测试平台调度（`sim/tb_update.v`）

一次编译（`build/update.vvp`）+ 每用例目录三个 hex + plusarg
`+ROUNDS=0..2 +OFF1=n|-1 +OFF2=n|-1 +MAX_CYC=n` 驱动全生命周期。TB 内
调度器（`SP_TRIAL/GAP/REQ/RUN/OUT/FINISH`）在每个周期沿前的 negedge 决定
`rst/pwr/upd_req/src_kick`：请求行发脉冲并记录 `req_q`；显式偏移时在
`req_q+off` 行进入 6 行断电窗（off=0 时请求与断电同沿，复位优先、请求被
忽略）；`-1` 时监视 `update_ack`，在 `ack+3` 断电。断电结束后 DUT 自动
选版+试播，TB 监视 `play_done`，间隔 24 拍发起下一轮；全部会话完成后收尾
`$finish` 并打印 `TB_UPDATE_SUMMARY/TB_U_SAMPLE/TB_UPDATE_DONE`。
主机字节源是独立时钟块：`src_kick+src_round` 装载 64 字节（TB 内存
`upd_mem[0:127]`，两轮各 64），按 `host_valid && host_ready` 握手推进。
CSV 38 列由 `dump_row` 按稳定顺序写出，地址/字节统一 `%06h/%02h`。

### 7.5 软件链路与独立审计

- `app/update_runner.py`：加锁编译 `update.vvp`；每请求临时目录写
  `initial_image.hex`（按请求初装音频构造两扇区镜像）与 `upd1/2.hex`；
  `compute_max_cycles` 按偏移和轮数自动给足轨迹上限（用户 `max_cycles`
  作为下限）；运行 vvp、解析 CSV、调用审计。
- `app/update_checker.py`：**独立于 RTL 策略**。解析 38 列后做一次闪存命令
  重放（初装镜像→按行处理：上一行 wr 在本行非复位沿执行 `mem[a]&d`，
  edone 行按最近 ers 目标扇区填 FF），在每个 `trial_start` 快照记录双记录/
  双银行音频并实现与 RTL 相同的选版规则；随后产出 40 条左右 Check 与
  `rounds/sessions/samples/summary/trace`。关键审计包括：断电拍精确等于
  `q+off`（或 null 时 cut>ack）、断电窗 6 行 pwr/rst 一致、每会话 64 样本
  本地节拍与数据等于重放所选银行、RTL `sel_bank/sel_gen` 与重放一致、
  全部读回等于重放内存、全部访问在两扇区内、每轮擦除 24 拍/唯一 edone、
  64 写连续有序且数据正确、提交记录版本号=上次选版+1 且紧随末写、
  commit→activate→ack 严格有序且每完整轮仅一次、边界断电（提交沿/回执沿
  被复位抢占）分类正确、全局回执计数与轮次状态一致、FIFO≤4/零 underrun/
  读状态门控。

## 8. 本轮实测结果

### 8.1 工具链

沙箱无 root/无 docker/系统无 iverilog；本轮在用户态用 micromamba
（conda-forge）安装 `~/tools/eda`：**Icarus Verilog 13.0**、**Yosys 0.71**、
Python 3.12.16，并 pip 安装与 `requirements.txt` 同钉版的 FastAPI 0.165.2 /
uvicorn 0.55.0 / Pydantic 2.14.4。`scripts/run_api_local.sh` 已能自动发现
该工具链。Docker 路径仍使用镜像内 apt 的 iverilog/yosys 与钉版 pip 依赖；
新增 Verilog 仅用 Verilog-2012 通用构造，且本轮额外解包 Debian bookworm 的
**Icarus 11.0**（`iverilog_11.0-1.1+b1_amd64.deb`）对新三件套做了
`-g2012 -Wall` 编译（零警告）并运行默认两轮演示：`last_cycle=1037`、
事件拍 `trial_start=[5,361,753] / activate=738 / ack=739` 与 Icarus 13
**完全一致**，`update_checker` 审计 38 条全过；原基线此前已在 Icarus 11 /
Yosys 0.23 验证（`reports/selftest_report_iverilog11.json`）。

### 8.2 换音矩阵（`reports/update_report.json`，166 场景全 PASS）

- **5 条头部链路**（`run_update_checks.py`）：默认演示（R1 off=60 写 33 字节
  中断→A/v1 初装重放；R2 null 完整提交 B/v2→U2）、两轮均回执后断电
  （A1→B2(U1)→A3(U2)，ack=383/775）、R1 提交 R2 off=70 中断
  （停在 B/v2=U1）、两轮 off=0 同拍断电（全程 A/v1 初装）、边界组合
  (92,93)（旧版/新版各得其所）。
- **单轮偏移稠密扫描 137 例**（off=0..130 全整数 + 150/200/300/500/800/
  null）：审计 `passed` 137/137；结果分布 `plays_previous_activated` 93
  （off 0..92）、`plays_new_version` 44（off 93..130 与晚拍/null）；
  分类分布 cut_during_erase 26、cut_after_erase_before_write 2、
  cut_during_audio_write 64、commit_not_yet_effective 1（off=92）、
  activated_before_cut 44（含 off=93 回执被断电抢占但生效的 1 例）。
- **两轮组合矩阵 24 例**：覆盖 (null/null)、(0/0)、(60/60)、(null/60)、
  (60/null)、(92/92)、(93/93)、(92/93)、(93/92)、(94/94)、(25/25)、
  (26/26)、(28/28)、(91/91)、(100/100)、(200/200)、(400/null)、
  (null/400)、(0/null)、(null/0)、(70/95)、(95/70)、(120/30)、(30/120)，
  全部 PASS；银行交替/复用与版本号（最高 3）在所有中断组合下均正确。
- 每次仿真 TB 监视器 `read_viol=0 underrun=0`；三会话样本节拍
  `t+8+4j` 全部精确。

### 8.3 综合与服务

- `scripts/synth_check.sh` 现综合两个控制器：`nor_flash_ctrl` 与
  `voice_update_ctrl` 均 `Found and reported 0 problems`，最终统计块与
  网表 `$_DLATCH`/`DLATCH` 计数均为 0，`reports/synth_check.txt` 输出
  `OVERALL RESULT: PASS`；新控制器统计为 576 cells（含 24 个
  `$_SDFFCE_PN0P_` 等触发器）/418 wires，无锁存。
- uvicorn 实测（127.0.0.1:8011）：`GET /health` →
  `compiled=true, update_compiled=true`；`GET /openapi.json` 含
  `/simulate_update`；`POST /simulate_update` `{}` → 200、38 条检查全过、
  1038 行轨迹；整数数组自定义请求（初装 `(i*7+3)&255`、轮音频 `255-i`、
  off=40）→ passed 且复电试播逐字节等于初装数组；3 轮/坏 hex/负偏移均
  422；`/docs` 200；`POST /simulate` e=12 → passed/19 checks/ack=69；
  `POST /selftest` 3/3；原矩阵重跑 41/41（`reports/selftest_report.json`
  已刷新）。
- 证据文件：`reports/update_report.json`（全矩阵）、
  `reports/update_demo_response.json`（默认接口完整响应，含 1038 行 trace）、
  `reports/synth_check.txt`（双控制器门禁）。

## 9. 第二部分余项

1. 沙箱仍无 Docker 守护进程/CLI 与 root，未实际执行 `docker compose up
   --build`；但 Dockerfile/compose 未改动且新文件全部落在既有 `COPY` 目录，
   启动 lifespan 会额外编译 `build/update.vvp`（失败仅在 /health 标
   `update_compiled=false`，首次请求会重试编译并返回 500/502 错误体）。
   评测环境有 Docker 时应可直接 `docker compose up --build`。
2. 断电模型是“同步复位窗 + 内存保持”的周期级抽象（6 拍 rst），未建模真实
   NOR 掉电斜坡、命令中断的电气行为与字节编程耗时（题目约定每拍最多一字节，
   故写命令按 1 拍）；版本记录用单字节代次（最多 v3，恰满足初装+两轮），
   若轮数增加需扩展为多字节/循环 A/B 与磨损均衡。
3. 检查器与 TB 的拍对齐沿用本仓库既定约定（命令脉冲行 s 在沿 s+1 被模型
   采样）；偏移语义定义为“请求脉冲所在行 + N”的断电行，接口文档与检查器
   均按此实现，若评测方对“第几拍后”有相差 1 的坐标约定，只需调整 TB 的
   `cut_p` 与检查器 `power_off_offset` 判定的同一处常量。


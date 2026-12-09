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

## 停播换音 / 上电选版接口（`POST /simulate_update`，本轮新增）

检修人员在停播时更换 64 字节提示音的完整链路已实现为**第二个仿真接口**，与原
`/simulate` 并存且**完全兼容**原请求/响应：

- 请求体接收**初装音频**（`initial_audio_hex`/`initial_audio`，64 字节）与
  **最多两轮**换音数据 `rounds[]`，每轮含 64 字节新音频与可选
  `power_off_after_req`（请求脉冲后第几拍断电；`null` = 收到成功回执后断电）；
- 闪存布局为**合用至多两个 4 KiB 扇区**的 A/B 双银行：`0x000000` 银行 A、
  `0x001000` 银行 B，每扇区偏移 `0x00..0x3F` 存 64 字节提示音、`0x40` 存
  1 字节版本/选版记录（初装 A=v1；每轮换入非活动银行并把版本 +1，最多 v3）；
- 每轮流程：请求 → 擦除目标扇区（**沿用原 24 工作拍等时序**）→ **每拍最多写
  1 字节**顺序写入 64 字节（NOR 位只能 1→0，模型按 `old & data` 落盘）→ 写
  版本记录（**这一笔即生效/提交点**）→ `activate` 脉冲 → **仅在新版生效后**
  发**一次** `update_ack` 成功回执；
- 断电由 TB 在 `请求拍 + offset` 行拉 `rst/pwr=0` 持续 6 拍建模；已完成的擦写
  在模型内存中跨复位保留。复电后 RTL 读两条版本记录、选版本号最高的有效银行
  （**上电选版**），`ready` 后自动**试播**：第 8 拍起每 4 拍一个字节、顺序输出
  64 字节、4 深 FIFO（已读待播 ≤4）；试播后按同一闪存内容接下一轮；
- 断电在生效前（擦除中/写入中/提交笔被复位抢占）→ 重启仍播**上次生效的完整
  提示音**；断电在生效后（含回执拍边界）→ 重启播**完整新版**。检查器用独立的
  闪存命令重放（erase 填 FF、write 按位与）复现断电点内容并逐拍核对选版与试播；
- 响应在原 `passed/checks/trace/trace_csv` 之外，新增 `rounds[]`（每轮请求/
  擦除/逐字节写/提交/生效/回执/断电/复电/选版/试播结论）、`sessions[]`（初装
  与每次复电试播的 64 样本与节拍）、`summary` 事件拍列表与 `samples[]`。

离线验证：`python scripts/run_update_checks.py` —— 5 条头部链路 + 单轮断电偏移
`0..130` 稠密扫描（137 例，覆盖擦除/写入/提交/生效/回执全部边界）+ 24 组两轮
组合，**166/166 全部通过**；Yosys 对 `voice_update_ctrl` 综合同样 **0 锁存**。
机器可读结果在 `reports/update_report.json`，默认演示响应在
`reports/update_demo_response.json`。接口细节见下文[“换音接口”章节](#换音接口-post-simulate_update)
与 [`REPORT.md`](REPORT.md) 第二部分。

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

其它端点：`GET /health`（工具版本与编译状态，含 `update_compiled`）、
`GET /`（中文说明与 curl 示例）、`POST /simulate_update`（换音/断电选版新接口）、
`POST /selftest`（三项规定自测；`?matrix=true` 追加 41 例矩阵）、
`GET /report`（最近一次离线报告）。

## 换音接口 `POST /simulate_update`

请求体（Swagger `/docs` 中该接口已带默认两轮演示，直接 Execute 即可）：

```json
{
  "initial_audio_hex": "10111213...4e4f",
  "initial_audio": null,
  "rounds": [
    {
      "audio_hex": "a0a1a2...ddedf",
      "audio": null,
      "power_off_after_req": 60
    },
    {
      "audio_hex": "202122...5e5f",
      "audio": [32, 33, 34],
      "power_off_after_req": null
    }
  ],
  "max_cycles": null
}
```

字段约定：

| 字段 | 约束 | 含义 |
|---|---|---|
| `initial_audio_hex` / `initial_audio` | 128 hex 字符 / 64 个 0..255 整数，二选一（`audio` 优先） | 初装提示音，仿真开始时已在银行 A 并带 v1 选版记录 |
| `rounds` | 0..2 项（`max_length=2`） | 最多两轮换音；每项同样二选一给 64 字节 |
| `rounds[].power_off_after_req` | 整数 `0..20000` 或 `null` | 断电拍 = 该轮请求脉冲所在行 + 此偏移；`null` 表示在唯一成功回执后 3 拍断电 |
| `max_cycles` | 可空 | 仅作硬上限；runner 按偏移自动估算足够的轨迹长度 |

周期坐标与原接口一致：TB 先做 2 拍初始同步复位，其后第一个有效上升沿为 cycle 0，
CSV 第 c 行在沿后 `#1` 采样。每轮请求由 TB 在“上一试播完成 + 24 拍间隔”后自动
发出（绝对拍由仿真决定并在响应中回报），断电窗口固定 6 行（`pwr=0,rst=1`），
复电后约 6 拍完成选版并在 `trial_start` 行开始试播，故每次试播首样本恰在
`trial_start + 8`，其后 `+4j`。

响应要点（完整逐拍数据在 `trace[]` / `trace_csv`）：

- `passed` / `checks[]`：独立审计 38+ 条不变量（节拍、数据、FIFO、读合法性、
  两扇区足迹、擦除 24 拍、每拍一字节、NOR 1→0 重放、提交/生效/回执顺序、
  断电偏移精确性、跨断电持久化、选版一致性、断电前后版本语义、回执计数）；
- `summary`：`request_cycles / ers_cycles / edone_cycles / activate_cycles /
  ack_cycles / ready_cycles / trial_start_cycles / power_outages[] /
  write_cycles / max_fifo_level` 等逐类事件拍；
- `rounds[]`：每轮 `req_cycle`、`power_off_cycle`、`cut_classification`
  （`cut_during_erase` / `cut_after_erase_before_write` /
  `cut_during_audio_write` / `commit_not_yet_effective` /
  `activated_before_cut`）、`erase{ers_cycle,edone_cycles}`、`writes[]`
  （64 个 `{cycle,addr,hex}` 或断电前前缀）、`commit{cycle,addr,version}`、
  `activate_cycle`、`ack_cycle`、`outcome`（`plays_previous_activated` /
  `plays_new_version`）、`selected_bank/version`、`trial_schedule_ok/data_ok`；
- `sessions[]`：`s0` 初装试播与 `s1..s2` 每次复电试播，含
  `trial_start_cycle`、所选银行/版本、`samples[64]`（`{idx,cycle,local_cycle,
  data,hex}`）与 `schedule_ok/data_ok_emulator`；
- `samples[]`：三个会话全部 192 个样本的扁平列表（带 `session` 编号）。

换音轨迹 CSV 列（`trace.csv`，38 列）：

```
cycle,pwr,rst,sched_phase,upd_req,host_valid,host_ready,host_data,
ers,ers_addr,sus,res,edone,fstate,ework,segwork,
wr,waddr,wdata,rd,addr,rdata,can_rd,
ustatus,sel_bank,sel_gen,ready,ready_ev,trial_start,
fifo_level,sample_data,sample_valid,play_done,underrun,tick,
activate,update_ack,wr_count
```

其中 `fstate` 与原模型同编码（0 IDLE / 1 ERASE / 2 SUSW / 3 SUSP / 4 RESW）；
`ustatus` 为 `US_*` 控制器相位（0 POR、1..4 选版读、5 DECIDE、6 PLAY、
7 ERASE、8 WRITE、9 COMMIT、10 COM_WAIT、11 ACT、12 DONE）；`sched_phase`
为 TB 调度相位。地址均为十六进制：银行 A=`0x000000`、银行 B=`0x001000`、
版本记录=`bank+0x40`。

手动单次运行：

```bash
iverilog -g2012 -Wall -I rtl -o build/update.vvp \
  rtl/voice_update_ctrl.v sim/voice_flash_model.v sim/tb_update.v
mkdir -p build/ucase && python scripts/run_update_checks.py --no-matrix   # 生成用例由 runner 托管
# 或在 build/ucase 内放 initial_image.hex(8192 行)/upd1.hex/upd2.hex 后：
(cd build/ucase && vvp ../update.vvp +ROUNDS=2 +OFF1=60 +OFF2=-1 +MAX_CYC=2000)
```

离线矩阵与综合门禁：

```bash
python scripts/run_update_checks.py                 # 5 链路 + 137 偏移扫描 + 24 两轮组合
scripts/synth_check.sh                             # 同时综合两个控制器并门禁 0 锁存
```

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
                    update_runner.py / update_checker.py（换音接口的编译、运行与独立审计）
rtl/
  nor_flash_ctrl.v      原可综合控制器（单时钟、同步复位、单一 always 块）
  voice_update_ctrl.v   新增：A/B 换音 + 上电选版 + 试播可综合控制器（无锁存器）
  flash_defs.vh         节拍常量与状态编码（原 RTL/模型/TB 共享）
  update_defs.vh        换音子系统：两扇区/A-B 布局、版本编码、US_*/SP_* 相位
sim/
  nor_flash_model.v     原拍级 NOR Flash 模型（仅仿真，不综合）
  tb_nor.v              原场景驱动 + CSV 轨迹 + 协议监视器
  voice_flash_model.v   新增：带字节编程（1→0）与跨复位保持的双扇区拍级模型
  tb_update.v           新增：初装 + 两轮换音 + 断电/复电/试播全链路调度与 38 列 CSV
synth/
  nor_ctrl.ys           原控制器 Yosys 综合脚本
  voice_update.ys       新增：换音控制器 Yosys 综合脚本
scripts/
  run_checks.py         原三项自测 + e=0..31/复位矩阵，产出 JSON 报告
  run_update_checks.py  新增：换音 5 链路 + 137 断电偏移扫描 + 24 两轮组合
  tune.py               策略调参用的快速场景脚本
  synth_check.sh        Yosys 综合 + 双控制器锁存器门禁
  run_api_local.sh      本地启动 API（自动发现 ~/tools/eda 用户态工具链）
reports/            实测报告（原矩阵/综合/API 样例；update_report.json、
                    update_demo_response.json；synth_check.txt 含双控制器结论）
Dockerfile          镜像（python:3.12-slim + iverilog + yosys + FastAPI）
docker-compose.yml  docker compose up --build → :8000/docs
```

## 验证结论（摘要）

**原 `/simulate`（保持兼容，无回归）**

- 41/41 矩阵用例通过（Icarus 13.0 与 Debian bookworm 的 Icarus 11.0 结果一致）；
  无读违规、无 FIFO 下溢、64 个样本节拍/数据全部正确；回执延迟 57..60 拍（≤64）。
- 三项规定自测（同拍请求 e=0、播报中擦除 e=12、复位 R=45）全部 PASS；
  新增代码接入后 HTTP `/simulate` 与 `/selftest` 复测仍全部通过。
- Yosys 0.23 与 0.71 综合原控制器均 `check: 0 problems`，最终统计与网表中
  **0 个 `$_DLATCH_*` 锁存单元**。

**新增 `/simulate_update`（换音 / 断电选版）**

- `scripts/run_update_checks.py` 共 **166 个场景全部 PASS**：5 条头部链路
  （默认两轮演示、两轮均回执后断电、首轮提交次轮中断、两轮同拍断电、提交/回执
  边界断电）、单轮断电偏移 `0..130` 稠密扫描 + 6 个晚拍/`null`（137 例）、
  24 组两轮偏移组合；每个场景的 3 个试播会话均满足 `8+4j` 节拍与数据一致，
  选版与闪存重放完全吻合。
- 关键边界实测（单轮，请求 q=290，完整提交时刻 commit=381/activate=382/ack=383）：
  offset ≤25 断电在擦除段；26..27 擦完未写；28..91 写入前缀（33..64 字节）；
  **92** 提交笔的生效沿恰被复位抢占 → 仍播旧版；**93** 新版本已生效、`activate`
  已发而回执拍恰被断电 → 重启播新版；≥94 或 `null` 完整收到一次回执后断电 →
  播新版。两轮链路正确交替 A(v1 初装)→B(v2)→A(v3)，中断轮次后下一轮沿用同一
  闪存内容并重写同一非活动银行。
- Yosys 0.71 综合 `voice_update_ctrl`：`check` 0 problems、统计块与网表
  **0 个锁存单元**；`scripts/synth_check.sh` 同时门禁两个控制器并写
  `reports/synth_check.txt`（OVERALL PASS）。
- FastAPI 实测（uvicorn + 钉版依赖）：`POST /simulate_update` 默认请求
  `{} ` 200 `passed=true`（38 条检查全过，0.55 s）；整数数组自定义请求、
  422 校验（3 轮/坏 hex/负偏移）、`/docs`、`/health.update_compiled=true`
  均符合预期。
- 完整数据与分析见 [`REPORT.md`](REPORT.md)（含第二部分换音子系统）。

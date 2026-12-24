# gateway 会话冷启动续聊 Spike gate 结论（TKT-0227 / seq78-Spike）

> 日期：2026-11-12 · 结论：**BLOCKED（沙箱不可实跑）— 单测 + 文档论证替代，假设保持成立**
> 上游设计：`resume_from_turn_design.md`「Spike」节 · 实施设计：`/workspace/reports/TKT-0227-design.md` §5.1
> gate 规则：本文件先于 T2 合码评审存在（AC1）；结论为 BLOCKED **不是**静默跳过 ——
> 缺失环境项清单见 §3，替代论证见 §4，残留敞口与回滚面见 §6。

---

## 一、Spike 目标回顾

验证方案成立的两个关键假设（设计 §5.1）：

| # | 假设 | 原定实跑验证方式 |
|---|---|---|
| A1 | 新沙箱冷启动 gateway 后，把上次运行的 `~/.openclaw/agents/**`（sessions）+ per-agent workspace 回灌到**同绝对路径**，续聊即可命中会话上下文（gateway 无独立内存态依赖） | 2 轮任务跑完第 1 轮 SIGKILL → obsutil 回灌 → 断言 `gateway.chat_history(session_key)` 含 turn-1 消息 → `--resume-traj/--run-id` 续跑第 2 轮成功，终局快照 `turns=[1,2]` 且 `turns[0]` 逐字段等于中断前快照 |
| A2 | session jsonl 的 `runId` / 轮计数语义与设计 §4.4 双格式解析规则一致 | 记录实跑 `runId` 字段值 vs harness `_RUN_ID`、实际事件格式（QC 型 / 事件流型 / 混合）、`data.turn` 是否在场 |

## 二、实跑结论：BLOCKED

本沙箱（开发 worktree）无法满足实跑协议的前置条件，判定 **BLOCKED**。§3 逐项列出缺失环境；
按工单允许的替代路径，以单测 + 文档论证替代（§4/§5），**两个关键假设在现有证据下保持成立**，
但「gateway 实跑续聊命中上下文」未获得端到端实证 —— T2 代码可评审合入（gate 放行），
首次真实续跑（平台 resume-failed 首次在生产实例执行）**须按 §6 的观察清单留痕**。

## 三、缺失环境项清单（不许静默跳过 —— 本节即清单）

| # | 缺失项 | 本环境实测证据 | 影响的实跑步骤 |
|---|---|---|---|
| 1 | 沙箱后端服务/凭证：控制面 SDK 指向的 `http://<controlplane-host>:30081` 不可达（curl 连接失败）；daytona-agent-mvp `127.0.0.1:8590` 未运行；docker 不可用 | `curl` 探测均 000；`which docker` 空 | 第 1/2 跑的沙箱创建（`make()`）与全部沙箱内命令 |
| 2 | `execution_client` / `env_sdk` 控制面 SDK 未安装（PEP 668 保护 + 无外网，pip 不可装） | `python3 -c "import execution_client"` ModuleNotFoundError | hive.py 离线不可 import（单测以 sys.modules 桩绕过，见 §4-②） |
| 3 | openclaw 多 harness 镜像（含 node24/openclaw gateway）不可拉取 | 无沙箱后端即无镜像分发 | gateway 冷启动、`chat_history` 断言 |
| 4 | `obsutil` 二进制与 OBS 桶网络通道（`obs://s3-asset-b-hd-cce-aifm-nlp-exp` 等） | `which obsutil` 空；无 OBS 凭证配置 | 中断后 `agents/**`/`logs/` 推 OBS 与新沙箱回灌 |
| 5 | mock_llm OBS 目录（沙箱内 LLM mock，零真实 API 消耗的前提） | 同上（无 OBS 通道即无 mock 目录） | 2 轮任务的 LLM mock 供给 |

## 四、替代论证（单测 + 文档，逐条对应假设）

### ① A1「注入/状态恢复语义」—— T1 侧单测实证

openclaw-task（T1 已合入主干，本工单零改动）`test/test_resume.py` **22 用例全部通过**
（本环境 pytest 实测 `22 passed`），覆盖：

- `--resume-traj`（主开关）/`--resume-from-turn`/`--run-id` 三参数 fail-fast 与透传语义
  （TKT-0121 报告 §三 AC8 为接口权威）；
- 前 1..k 轮深拷贝注入新 Trajectory、outcome 不继承、**逐轮覆盖写**
  `logs/trajectories/<run_id>/<base_session>.json`（相对沙箱 CWD=`<workspace>/<code_stem>`）；
- `User_simulator.export_state()/import_state()` 对话状态导出恢复（跨沙箱续跑的状态侧）。

### ② A1「回灌命令与三参数拼接」—— hive 侧 mock 单测实证（本工单新增）

`platform/test/test_resume_restore.py` + `test_hive_resume.py`（共 27 用例，全部通过）：

- openclaw 布局回灌命令**逐字断言**：
  `obsutil cp obs://<bucket>/<traj_save_path>/<config_stem>/agents /home/ma-user/.openclaw -r -f -exclude=SingletonCookie -exclude=SingletonLock -exclude=SingletonSocket`
  与 per-agent workspace 同构命令 —— OBS 源 → 沙箱**同绝对路径**落地映射被钉死；
- hermes 布局一条 `profiles` 命令恢复全部 agent（框架通用性回归）；
- 回灌目标集 ∩ 下载/配置步产物集 = ∅（`<workspace>/<code_stem>/`、harness 配置、
  data_config、llm-mock-server 不在回灌集）—— 不存在覆盖式解压顺序错误；
- 回灌/快照上传两步的时序被断言在 gateway 启动与主脚本之前；
- `_run_main_script` 命令串：续跑任务尾部按固定顺序追加
  `--resume-traj <沙箱绝对路径> --run-id <原rid> [--resume-from-turn <r>]`，
  且**与非续跑命令逐字节一致（仅注入段差异）**（AC7 红线的结构性验证）；
- 快照上传目标 = harness 逐轮覆盖写的**同一路径**
  `<workspace>/<code_stem>/logs/trajectories/<resume_run_id>/<session_name>.json`
  → 续跑轮次原地追加、OBS 回传覆盖同一对象，run_id 复用不分裂目录。

### ③ A1「gateway 会话状态文件承载」—— 文档论证（既有实证链）

gateway 会话状态**没有独立于磁盘的内存态**，由 `~/.openclaw/agents/**` 文件完整承载，
证据链（全部可指认到既有代码依赖）：

1. **QC 流水线已依赖 session jsonl 逐轮流式写盘**：`qc_orchestrator` 的 stream_qc
   在任务仍在运行时即可读到逐轮追加的事件（`dsh_posthandle/**/traj_to_converted.py`
   按 `session.started…session.ended` 分组消费），说明每轮对话事件即时落盘、无批末回写；
2. **gateway `chat_history` 是文件态的查询接口**：harness 的兜底路径
   （`openclaw-task/src/openclaw_client.py:603` `fetch_history` → `gateway.chat_history`）
   在任何时刻都能取到完整历史 —— 该接口正是 gateway 从其 sessions 存储重建历史的通道；
   harness 正常路径依赖同一存储注入下一轮上下文；
3. **沙箱是全新进程/全新容器**：第 2 跑沙箱里 gateway 进程从零启动（无旧进程可继承内存），
   它能"记住" turn-1 的唯一途径就是回灌到同绝对路径的 `agents/**` 文件 —— 这正是方案
   的回灌设计本身。压缩（compaction）历史与 `agents/<agent>/sessions/*.jsonl` 之外的
   状态（若有）属于已知限制登记（§6），与冷启动假设不冲突。

> 残留不确定性：假设 A1 的"文件承载"链条由上述间接实证支撑；唯一无法离线证明的点是
> gateway 对 sessions 目录**之外**的缓存（如有）的依赖。平台首次真实续跑时按 §6 清单观察即可闭掉。

### ④ A2「runId / 轮计数语义」—— 单测钉死双格式 + 权威锚降风险

`platform/test/test_resume_locator.py`（24 用例，全部通过）把两种已观测事件格式的
轮计数语义分别钉死：

- **事件流格式**（`assistant/message` / `user/message` / `tool/call` / `step/*`，
  `data.turn` 显式轮号，与 `offline_analysis.analyze_trajectory` 同构）：轮完成 ⟺
  存在该轮的 assistant/message 步骤含正文且无伴随 tool/call；
- **QC 调用格式**（`session.started→…→model.completed→session.ended` 每调用 7 事件、
  顶层 `runId/sessionId/sessionKey`，与 `traj_to_converted.group_calls` 同构）：轮起点 =
  编译消息列表末条是新鲜文本 user（非 toolResult / 非 `[Subagent Context]`）；
  轮完成 ⟺ 该轮末调用存在带最终文本、无 pending toolCalls 的 `model.completed`；
- 子代理窗口（`[Subagent Context]` 前缀）整段跳过；末轮 prompt 无最终回复不计入 k；
- **run_id 权威锚 = OBS `logs/trajectories/<run_id>/` 目录名**（harness 写轨迹目录的
  决定权在 harness 自身），session jsonl 顶层 `runId` 字段仅作交叉校验；多目录取交集
  最新、不一致拒绝不猜（`pick_run_id` 单测覆盖）——因此「`runId` 与 harness `_RUN_ID`
  是否同源」即使未实证也不会导致错误续跑：不一致时定位落选、留 failed.jsonl 走整跑。

## 五、单测汇总（本 Spike gate 的可复核证据）

| 套件 | 用例数 | 结论 | 对应 |
|---|---|---|---|
| openclaw-task `test/test_resume.py`（T1 既有） | 22 | 全部通过（本环境 pytest） | §4-① |
| `platform/test/test_resume_restore.py`（新增） | 9 | 全部通过 | §4-② |
| `platform/test/test_hive_resume.py`（新增） | 18 | 全部通过 | §4-② |
| `platform/test/test_resume_locator.py`（新增） | 24 | 全部通过 | §4-④ |
| `platform/test` 全量（含存量 60） | 126 | 与改动前基线**逐一对应零跑红**（存量 6F/4S 均为本环境既有环境性失败：external_validation 探针 4 + offline_analysis parse_blocks 2，与本工单无关） | AC7 |

复现命令：

```bash
cd openclaw-task && python3 -m pytest test/test_resume.py -q
cd openclaw-hive/platform && python3 -m unittest discover -s test -v
```

## 六、残留敞口与首跑观察清单（转 resume_failed_ops.md 的已知限制）

首次真实续跑（生产首个 resume-failed 实例）按此清单留痕，逐条闭掉：

1. 回灌后 gateway `chat_history` 是否含中断前消息（A1 终验）；续跑轮次的 session jsonl
   是否在**同一** session 文件追加（而非新开 session）；
2. session jsonl 实际事件格式与本报告两种 fixture 的吻合度；`data.turn` 是否在场；
3. 顶层 `runId` 与 harness 轨迹目录名是否同源（不同源也不致错，仅确认交叉校验命中率）；
4. 回灌后 per-agent workspace（非 sessions 部分）对 agent 行为的实际影响
   （T1 已登记"跨沙箱无前情"敞口的缓解程度）。

**回滚面**（设计 §5.1 预案）：Spike 结论若被首跑推翻，回滚只涉及
`resume_locator.py` 单文件 + manifest 三字段语义；hive `--resume` 通道、
`_restore_state_from_obs` 回灌与平台编排不受影响（通道本身与解析器解耦，
manifest 可由人工按 §4.1 契约构造）。

# seq78 · Hive 失败轨迹断点续跑 — 设计方案

> 来源：腾讯文档「退火个人问题跟踪」序号 78（表格第 84 行，万轶，P1，OPEN）
> 日期：2026-11-11 · 状态：可行性已确认，分期实现
> 交接记录见 `0829_user_interactions/02-design/hive/2026-11-11_hive_resume_from_turn_handover.html`

## 一、需求

长程多轮任务（如 100 轮）因 API 稳定性在第 N 轮失败后，整条轨迹被判失败；现有
`--failed` 重跑从第 1 轮重新跑，前 1..N-1 轮全部浪费。期望**从失败轮断点续跑**。

- 目的1：减少重跑 API 消耗，提升长程任务批跑成功率。
- 目的2（本期仅保证结构）：前半段为盘古问题轨迹（下游 loss mask、不参与训练），
  由教师模型接续修正。**本期只保证前半段轨迹原样保留、新轮次正确可区分追加**，
  loss mask / 教师模型接续不在本期范围（用户已确认）。
- 约束（表格备注）：独立 workspace / 分支 / 测试环境开发，复用 super-agent 流水线。

## 二、现状与结论（可行性：可行，中难度）

三层执行模型：

| 层 | 位置 | 关键事实 |
|---|---|---|
| 平台 | `openclaw-hive/platform/` (FastAPI+SQLite) | `retry-failed` 端点(`instances.py:1398`)读 failed.jsonl → `hive.py --failed` 重拉 |
| 批跑 | `openclaw-hive/hive.py` | 每任务新建沙箱(`hive.py:922`)且结束即销毁；`--failed` 分支(`hive.py:2069`)整任务从头重跑 |
| 轨迹 | `openclaw-task/src/executor.py` | 轮循环(`executor.py:244`)；**Trajectory 仅循环结束后 save 一次**(`executor.py:353`)，进程被杀即丢 |

轮级断点数据本来就存在：gateway session jsonl 是**逐轮流式写盘**的
（QC 流水线 `stream_qc.json` 已依赖此行为），任务结束兜底上传 OBS。
QC 侧 `qc_orchestrator/tools/resume_nodes.py`（上游产物原地复用、失败节点续跑）
是同构参照。Grok harness 已有 `--resume <session-id>` 先例（`src/grok_client.py:273`）。

## 三、分期实现

### T1（openclaw-task，地基，先行）
1. `src/executor.py`：`execute_queries` 增 `resume_from_turn` / `resume_trajectory`；
   轮循环从断点轮开始，已有 turns 注入新 Trajectory，新轮 append。
2. **Trajectory 逐轮增量落盘**（每 turn 后 save）——所有后续项的前置依赖，
   当前"结束后一次写"在超时/SIGKILL 场景下拿不到任何轨迹。
3. `user_simulator.py`：`export_state()/import_state()`（messages、current query 序列化）。
4. `harness_automation.py`：`--resume-from-turn/--resume-traj/--run-id` 注入
   （续跑复用原 run_id，避免轨迹目录分裂）。
5. 验收：单测覆盖注入/逐轮落盘/状态导出导入；**不传参数时行为与现状完全一致**。

### T2（openclaw-hive，平台侧通道，依赖 T1 合并）
1. `hive.py`：TaskConfig 增 `resume_turn/resume_traj` 并透传 harness 命令行；
   `--resume` 输入通道（读 `outputs/<cfg>/resume.json`）。
2. `_restore_state_from_obs()`：续跑前从 OBS 回灌该 task 的 sessions + per-agent
   workspace 到新沙箱，再走原管线（跳过覆盖式解压中的状态覆盖步骤）。
3. 平台 API：`retry-failed` 扩展 `from_turn`；新增失败轮定位函数（主数据源：
   OBS session jsonl 逐轮解析；注意 `[Subagent Context]` 主/子代理消息区分，
   复用 QC 转换层归一逻辑）。
4. `database.py`：`task_records` 增 `last_turn` 列（复用 migrate 机制）。

### Spike（T2 前置 gate）
gateway 会话冷启动续聊最小验证：2 轮任务 → 跑 1 轮中断 → OBS 回灌 → 续跑成功。
这是方案成立的关键假设，未验证前 T2 的回灌实现视为风险敞口。

## 四、风险登记

| # | 风险 | 等级 | 对策 |
|---|---|---|---|
| 1 | 沙箱每次新建且销毁，OBS 快照不完整（上传时删 skills、排除锁文件） | 高 | 回灌后重跑下载/配置步骤；非快照状态丢失接受并记录 |
| 2 | Trajectory 仅结束时落盘 | 高 | T1 第 2 项逐轮落盘（前置依赖） |
| 3 | `main_python_timeout=7200s`，长程任务可能正是被它杀掉 | 高 | 续跑同样受上限约束，需按剩余轮预算；列为 T2 待决项 |
| 4 | 上下文超限：前 1..N 轮历史必须完整在场，compaction 会改变轨迹语义 | 高 | 记录为已知限制，评估分与原始 run 可能不可比 |
| 5 | user_simulator 内存态重建后 evaluator_use.log 调用计数增加 | 中 | 可接受，文档标注 |
| 6 | 失败轮定位歧义：session 消息序号 ≠ 轮号（子代理消息混入） | 中 | 复用 QC 归一逻辑，单测覆盖 |
| 7 | 双写脏数据：普通 start 会删 failed.jsonl；OBS 旧 run_id 目录累积；QC 去重依赖"首轮 user 相同"指纹，续跑轨迹需确认仍命中 | 中 | 续跑统一走新通道，不复用普通 start；去重规则验证纳入 T2 验收 |
| 8 | `_sync_task_records` 续跑期间可能 insert/update 冲突 | 低 | T2 走 upsert update 路径，单测 |

## 五、决策记录

- 2026-11-11 用户确认：交付范围 = 分析 + 实现；手工提单（`--repo` 增强，04320dd），
  不改表格类型列、不加 repos.json 泛化映射；目的2 仅保证轨迹结构可区分。
- 2026-11-12 T1 交付：流水线把 T1 拆为 TKT-0118~0121 四单并行开发，四分支各自实现
  大范围重叠内容、互相合并冲突，流水线按「分支保留（人工合并）」处理。审合裁定：
  择优合入 TKT-0120（22 离线用例 + 冻结基线全量对照零回归，merge 171548b）；
  0118/0119/0121 分支保留备查。合入后主干实跑：新套件 22 passed，全量
  1F/36P/4E 与冻结基线逐一对应。T2 接口约定以 TKT-0121 测试报告 AC8 为准。
- 2026-11-12 过程缺陷修复：澄清提示词不注入批复输入导致重复追问（af291a8）；
  mergeToBase 遗留冲突态挡死后续合并且 reason 丢失（3f7b827，>10min 陈旧态自愈）。
  运维坑：主 checkout 曾被切到工单分支导致流水线合并全部落错分支（已快进 main
  恢复）；`superagent submit` 实例化 Engine 触发启动清扫会把 watch 在跑的派发误标孤儿。
- 2026-11-12 T2 交付：流水线拆 TKT-0227~0231 五单全部过测；主干以 TKT-0227 实现为基合入
  （d1aa734，其 build_restore_commands 正确处理 obsutil dest=父目录语义，避开 0228 首版
  被打回的 dst 双层嵌套坑）。主干实跑：resume 套件 18 passed，platform 全量 6F/116P/4S
  与环境性基线逐一对应零新增。Spike 结论 BLOCKED（沙箱缺 OBS 凭证），按预案以单测+文档
  论证替代；生产首跑须按 resume_spike_report.md §6 观察清单留痕。
- 2026-11-12 协调记录：T2 审合由并行会话执行（0227 打底+并 0228 路线），其合并中途弃置
  （冲突现场 58 分钟零文件写入）；本会话 abort 该遗留态恢复 main@d1aa734（分支保留可重并）。
  教训：多会话共享 main 时，合并现场超 30 分钟无写入即可判弃置，merge --abort 可逆无损。

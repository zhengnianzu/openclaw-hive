# 断点续跑全链路操作说明（TKT-0227）

> 日期：2026-11-12 · 适用：openclaw harness 实例 · 上游：`resume_from_turn_design.md`
> （seq78）· Spike gate 结论见 `resume_spike_report.md`
> 本文按「一次真实失败实例 → 手工复述全链路」组织，每步含路径 / 命令 / 产物位置。

---

## 〇、全链路一览

```
失败实例(finished/failed)
  │ POST /api/instances/{id}/resume-failed          ← 运维/前端触发（operator 权限）
  ▼
平台后台 _resume_failed_worker（status=preparing）
  ├─ ① obsutil 离线拉取每失败任务的 agents + logs/trajectories → instances/<id>/resume_locate/<config_stem>/
  ├─ ② 解析主 session 定位已完成轮数 k、权威 run_id（trajectories 目录名）
  ├─ ③ 快照原样拷贝 → instances/<id>/outputs/config/resume/<config_name>.json
  ├─ ④ 批级清单原子写 → instances/<id>/outputs/config/resume.json（每任务恰三字段）
  ├─ ⑤ task_records.last_turn = k 回填（UPSERT 幂等）
  └─ ⑥ 拉起 hive.py --config <cfg> --resume → status=running, pid 回填
         ▼
hive --resume（每任务）:
  新沙箱 → 原管线下载/配置 → _restore_state_from_obs（OBS 回灌 sessions+workspace）
  → _upload_resume_snapshot（快照上传到 harness 逐轮覆盖写的同一路径）
  → 命令串尾部: --resume-traj <沙箱快照绝对路径> --run-id <原run_id> [--resume-from-turn <r>]
  → harness(T1) 注入 1..k 轮 + simulator import_state → 从 k+1 轮续跑 → 逐轮覆盖写同一快照
  → 任务结束 _upload_traj_to_obs 回传覆盖同一 OBS 对象（run_id 复用不分裂目录）
```

`openclaw-task` 零改动（T1 契约冻结，接口以 TKT-0121 测试报告 §三 AC8 为准）。

---

## 一、平台 API：`POST /api/instances/{id}/resume-failed`

权限：`require_operator`（与 `retry-failed` 一致，登录用户 / X-API-Key 均可）。

```bash
curl -X POST "https://<platform>/api/instances/<instance_id>/resume-failed" \
     -H "Authorization: Bearer <token>"
# 受理成功（定位耗时不可控, 立即返回, 定位在后台任务内）:
# {"message": "断点续跑已受理: 后台定位失败轮并拉起 hive --resume", "status": "preparing"}
```

各 400/404 分支（design §5.4）：

| 状态码 | 触发条件 | detail |
|---|---|---|
| 404 | 实例不存在 | `实例不存在` |
| 400 | harness_type ≠ openclaw（别名 oc 会先归一） | `暂不支持自动定位: 仅 openclaw 任务支持断点续跑` |
| 400 | status=running 且 pid 存活 | `实例正在运行中` |
| 400 | status=preparing | `实例正在准备中，请稍候` |
| 400 | status=completed 且 resume.json 已存在 | `该实例已全部续跑过 (resume.json 已存在)`（防重复拉起） |
| 400 | 失败任务集为空（failed.jsonl / retry.jsonl / task_records 失败行去重后无剩余） | `没有失败任务可续跑` |

幂等语义：重复调用 = 重新定位 + 重写 manifest（UPSERT 幂等）后再次拉起，等价
retry-failed 的重跑语义；已成功任务（complete.jsonl / task_records 成功行）不会进清单。
启动失败（Popen 异常等）回退触发前状态 + error_summary。

进度观察：`GET /api/instances/{id}`（preparing → running）；定位日志打印在后端
stdout/nohup（`[resume-failed]` 前缀行：定位成功 / 落选清单 / manifest 写入 / 拉起 pid）。

---

## 二、失败定位与产物（后台 worker）

**失败任务集来源**（优先级）：`outputs/config/failed.jsonl` → `retry.jsonl` 兜底 →
`task_records.status IN ('任务失败','任务异常')` 兜底；再与 `complete.jsonl` /
task_records 成功行去重。

**staging 拉取**（每失败任务，obsutil 离线执行，只拉两个小件、不拉 run.log 等大件）：

```
obs://<bucket>/<traj_save_path>/<config_stem>/agents             → <instance_dir>/resume_locate/<config_stem>/agents
obs://<bucket>/<traj_save_path>/<config_stem>/logs/trajectories  → <instance_dir>/resume_locate/<config_stem>/trajectories
```

- staging **先清后用**；拉取失败该任务落选（warning 日志）继续下一任务。
- staging 目录**保留**作排障证据（含落选任务的拉取残留），可手工清理：
  `rm -rf <instance_dir>/resume_locate/<config_stem>`。

**定位规则**（`platform/api/services/resume_locator.py`，纯函数）：

1. 主 session 识别：首轮 user 正文非空且不以 `[Subagent Context]` 开头；
   双主 session 同首轮 user 重跑按最新 ts 取胜；
2. 轮计数兼容两种事件格式（事件流 `data.turn` 主判定 / QC 调用分组兜底）；
   轮完成 = 该轮有"正文 + 无伴随 tool/call"的最终回复；末轮 prompt 无最终回复不计入；
3. run_id 权威锚 = `trajectories/` 目录名；session 顶层 `runId` 仅交叉校验，
   不一致/缺失 → 该任务落选不猜；
4. 快照 turns 数（k_snap）与 session 计数 k 交叉校验，不一致仅告警，
   **resume_from_turn = k_snap + 1（快照内部自洽优先）**。

**产物布局**（与 manifest 契约逐字段一致）：

```
<instance_dir>/outputs/config/
├── resume.json                    # {"<config_name>.json": {三字段}}，tmp+rename 原子写
├── resume/<config_name>.json      # T1 快照正文原样拷贝（不重生成）
├── complete.jsonl / failed.jsonl  # 既有；--resume 通道不读不删 failed.jsonl
└── logs/…
```

resume.json 条目**恰三字段**：

```jsonc
{
  "00001_t1.json": {
    "run_id": "20261112_103012_ab12cd",      // 原次 harness run_id = OBS trajectories 目录名
    "resume_from_turn": 5,                    // = len(快照 turns)+1
    "snapshot_path": "/abs/instance/outputs/config/resume/00001_t1.json"  // 平台侧写绝对路径
  }
}
```

落选任务（定位失败）不进 manifest，落选原因在后端日志 `[resume-failed] 落选清单` 行；
这些任务留在 failed.jsonl，后续 `retry-failed`（`hive --failed`）整跑仍可覆盖。

**last_turn 回填**：入清单任务 UPSERT `task_records.last_turn = k`（幂等）；
`GET /api/instances/{id}/task-records` 返回体含 `last_turn` 字段（只读暴露）；
`_sync_task_records` 的 UPSERT 子句不含该列 → 周期同步不清零；非续跑任务恒 NULL。

---

## 三、`hive.py --resume` 通道

```bash
cd <HIVE_ROOT> && python3 hive.py --config <config.yaml> --resume
```

- 输入集 = manifest keys（`outputs/<config.yaml stem>/resume.json`）；config 文件不在
  `task_input_path` 的条目逐个 `logger.error("[resume] 任务 config 不在输入目录, 跳过")`；
- manifest 缺失 / JSON 非法 / 顶层非 dict → `logger.error("[resume] manifest 缺失或不可解析")`
  并 **exit(2)**（整批明确报错，不静默整跑）；
- **与 `--failed` 并存时 resume 优先**，日志 `RESUME: --resume 与 --failed 并存, 以 --resume
  通道执行, 本次不读不删 failed.jsonl`；
- complete.jsonl 已含的任务照旧跳过（重复拉起安全）；
- **单任务条目缺损回退整跑**（`hive.py` `_resolve_resume_entry`，日志标识
  `RESUME_FALLBACK_FULL: <config_name> (<原因>)`）：条目非 dict / run_id 非空 str /
  snapshot_path 解析后文件存在（相对路径按 task_output_path 兜底）/ 快照 JSON 可解析且
  turns 非空 —— 四条硬校验，任一不过该任务按**普通整跑**执行（这是 T1「快照写盘失败仅
  warning」的二道防线）；`resume_from_turn` 缺省/非 int 不阻断（hive 只按显式 >1 透传）；
- 快照上传 / 回灌失败：快照上传失败走 `[C002]` 显式失败该任务（不在运行期静默回退）；
  OBS 回灌 best-effort（见下节）。

## 四、OBS 状态回灌（`_restore_state_from_obs`，best-effort）

续跑任务在 `_download_s3_mock` 之后、gateway/主脚本之前追加两步（时序有单测钉死）。
回灌命令模板（obsutil cp 追加源 basename 到 dest，故 dest 一律写**父目录**）：

```bash
# openclaw: sessions 树
obsutil cp obs://<bucket>/<traj_save_path>/<config_stem>/agents /home/ma-user/.openclaw \
  -r -f -exclude=SingletonCookie -exclude=SingletonLock -exclude=SingletonSocket
# openclaw: per-agent workspace（workspace_base 父目录, 逐个 agent）
obsutil cp obs://<bucket>/<traj_save_path>/<config_stem>/workspace-<agent> /home/ma-user/.openclaw -r -f ...
# hermes: 一条命令恢复全部 agent 的 sessions/logs/workspace
obsutil cp obs://<bucket>/<traj_save_path>/<config_stem>/profiles /home/ma-user/.hermes -r -f ...
```

- exclude 三件套与上传侧一致（浏览器单例文件不可读）；**skills 不回灌**（上传侧已 purge，
  任务 skills 由既有 `_download_s3_skills` 从 OBS 重新下载）；
- 回灌目标集（harness 状态树 + workspace_*）与下载/配置步产物集
  （`<workspace>/<code_stem>/`、harness 配置、data_config、llm-mock-server）无路径交集，
  先后不构成覆盖（单测断言）；
- **逐条 best-effort**：单条 cp 失败 `RESUME_RESTORE_FAILED: <cmd> (<stderr tail>)` 继续，
  末尾 `RESUME_RESTORE_SUMMARY: total=N failed=M`，不因回灌失败中止任务 —— 该敞口即
  T1 已登记的"跨沙箱被测 agent 无前情"，快照注入仍保证轨迹结构正确。

## 五、harness 三参数（T1 契约，冻结）

命令串尾部固定顺序（`hive.py:_run_main_script`，非续跑任务三值为默认空 ⇒ 命令串与
改造前逐字节一致）：

```
python harness_automation.py --config <data_config> --harness openclaw \
  --resume-traj <workspace>/<code_stem>/logs/trajectories/<run_id>/<session>.json \
  --run-id <原run_id> [--resume-from-turn <r>]
```

| hive 侧值 | harness 参数 | 语义 |
|---|---|---|
| `resume_traj` | `--resume-traj` | 主开关；快照上传后的沙箱内绝对路径 |
| `resume_run_id` | `--run-id` | 复用原次 run_id，轨迹目录不分裂；续跑必填 |
| `resume_turn` | `--resume-from-turn` | 仅显式 >1 透传；缺省由 harness 自动 = 注入轮数 k+1 |

## 六、超时语义标注（重要）

`main_python_timeout=7200s` **不缩放**：续跑任务重新获得完整 7200s 预算（剩余轮数远小于
全量，实践上充足；不按剩余轮缩放，避免误杀）。若原任务正是被 7200s 杀掉
（error_code=T007/S008），续跑后剩余轮预算**重新计满** —— 对应
`resume_from_turn_design.md` 风险表 **#3** 的缓解即"断点后剩余轮数远小于全量"。

## 七、已知限制登记（每条索引上游风险表）

| # | 限制 | 上游风险表 |
|---|---|---|
| 1 | OBS 快照不完整：上传侧 purge skills、排除 Singleton*；回灌 best-effort | #1 |
| 2 | 上下文超限 / compaction：前 1..k 轮必须完整在场；评估分与原始 run 可能不可比 | #4 |
| 3 | 多 query 仅注入第一个匹配（其余全量重跑）；manifest 粒度 = task 级 | #6/#7 |
| 4 | 无 evaluator 不支持续跑（T1 已知限制，2 轮任务构造时须带 evaluate） | — |
| 5 | 教师模型接续、loss mask 不做（前半段轨迹仅保证原样保留、新轮可区分） | —（本期范围外） |
| 6 | gateway 会话状态文件承载的最终实证依赖首次真实续跑（Spike BLOCKED 路径），观察清单见 `resume_spike_report.md` §六 | Spike gate |

## 八、手工复述样例（从一次真实失败实例出发）

```bash
ID=<instance_id>
D=<HIVE_ROOT>/platform/instances/$ID/outputs/config

# 1. 触发
curl -X POST .../api/instances/$ID/resume-failed
# 2. 看 staging 与产物
ls $ID/resume_locate/*/                 # staging（排障证据, 可删）
cat $D/resume.json                      # 批级清单（恰三字段/条目）
cat $D/resume/<某任务>.json | head      # 快照正文（原样 T1 快照）
# 3. 看 DB 断点列
sqlite3 <platform.db> "SELECT config_name,last_turn FROM task_records WHERE instance_id='$ID'"
# 4. 看执行侧日志
tail -f $D/nohup.log                    # hive --resume 进程输出
grep -E "RESUME_|RESUME_FALLBACK_FULL|\[resume\]" $D/logs/main.log
# 5. 观察轨迹（run_id 复用）
# OBS: <bucket>/<traj_save_path>/<config_stem>/logs/trajectories/<run_id>/<session>.json
# 续跑轮次在同一文件原地追加, 轮次 1..k 为注入前段, k+1.. 为新轮
```

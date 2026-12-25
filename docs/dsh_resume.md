# DSH 断点续跑（resume-failed，2026-11-30）

`/api/instances/{id}/resume-failed` 由「仅 openclaw」放开到 **openclaw / dsh**：
只重跑失败任务，并从失败前最后一个已完成 turn 继续，而不是整题从头重跑。

## 定位与恢复

- 定位：DSH 直接消费 harness 每轮覆盖写的
  `logs/trajectories/<run_id>/<session>.json`（`turns` 必须 1..k 连续），
  不解析 gateway session JSONL；多 run_id 取最新、多 session 优先 `main`/`query1`。
- staging：DSH 只拉 `<traj>/<config_stem>/logs/trajectories`，不拉不存在的 `agents/`。
- 回灌：续跑前把 OBS 上一轮的 `logs/` 整棵回灌到 `<workspace>/<code_stem>`，
  恢复 DSH session JSONL，使续跑后的 agent 保有前 r-1 轮记忆。
- 跳过：`T002`（达到最大轮次）不可续，worker 定位前即跳过并记入落选清单。
- 收尾：续跑成功后摘除 `failed.jsonl` 旧行，并在 hive 退出后补一次计数 /
  `task_records` 刷新，实例不会残留“失败 1”。

## 约定

- 只恢复轨迹、会话与 workspace 运行产物；**不恢复运行时进程**（如中断前的浏览器/
  子进程），交由模型自愈。
- 多 session 任务只续主会话，其余仍整题重跑（与 openclaw 一致）。

## 验证（llm-mock 端到端）

剧本 A 第 2 轮返回 `server_error` → `T003` 失败、快照 `turns=1`；
`resume-failed` 定位 `resume_from_turn=2`，续跑从第 2 轮继续，
终局轨迹 `turns=[1,2,3]、outcome=done`，turn1 正文不变，上传 session.jsonl 含
turn1 内容；实例最终 `completed / failed=0`。

单测：`platform/test/test_resume_locator_dsh.py`（新增）及既有 resume 用例共 58 例通过。

## Phase 2：平台判定 native/turn（2026-12-01）

- staging：dsh 除 `logs/trajectories` 外，**最佳努力**拉取
  `logs/dsh_harness/home/sessions`；拉取失败只降级 turn，不判任务落选。
- 定位：`resume_locator.decide_dsh_recover_mode` 按快照 `session_name` + `run_id` 找到
  raw `session.jsonl`（`<agent>_<base>_<run_id>` 目录，header id 精确匹配）；
  `turn/end` 数 ≥ 快照 k → `native`，缺会话 / zstd / 软坏行 / 轮数不足 → `turn`。
- manifest：dsh 条目为 4 字段 `{run_id, resume_from_turn, snapshot_path, mode}`；
  openclaw 保持 3 字段不变。
- 下发：hive 只对 dsh 在续跑命令尾部追加 ` --recover-mode {native|turn}`
  （位于 `--resume-from-turn` 之后）；openclaw 命令串不变。
- 回退：续跑 watcher 在进程结束后，把「mode=native 且本轮仍失败」的任务改写为
  `mode=turn` 的 manifest 并自动再拉起一次 `hive --resume`；只回退一层，turn 再失败
  不再触发（`failed.jsonl` 只保留仍失败任务）。
- 8088 复验（2026-12-01）：native（`2612011631-native_e2e_p2b-358d`，mode=native → 成功）
  与 turn（`2612011643-native_e2e_p2c-30bf`，删 OBS sessions → mode=turn → 成功）均通过；
  细节见交接文档 §4.5。

## 部署注意

平台代码（本模块）直接生效；若某部署用的代码仓是 `code/dsh/261119_tooldiversity_v2`
这一支（无 `--resume-traj` 与逐轮快照），需先把该代码仓升级到带续跑能力的版本。

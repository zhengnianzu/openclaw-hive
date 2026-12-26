"""多步骤流水线单测 —— 不依赖集群。

覆盖：
  1. parse_pipeline 的校验规则（首步 new、只支持 reuse、引用必须指向前序步骤的已声明输出）
  2. normalize_result：没写 result.json 时按退出码兜底；写错时报问题；pass+非零退出以退出码为准
  3. resolve_output：只有 logs/ logs_proxy/ 和代码目录本身有 OBS 地址
  4. _execute_pipeline 的编排：rollout → reformat 同沙箱、输入核实、reject 短路、steps.jsonl
  5. restore 第一步：解析规则、OBS → 原沙箱路径的映射、restore → reformat 编排
"""
import asyncio
import json
import os
import sys
import tempfile
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.pipeline import (  # noqa: E402
    PipelineConfigError,
    PortSpec,
    build_step_input,
    code_root_of,
    normalize_result,
    parse_pipeline,
    resolve_output,
    restore_plan,
    restore_source_root,
)

ROLLOUT = {
    "id": "rollout", "type": "rollout", "sandbox": "new", "harness_start": True,
    "outputs": {
        "task_root": {"path": ".", "kind": "dir"},
        "stats": {"path": "logs/traj_stats_result.json", "kind": "file"},
        "proxy_logs": {"path": "logs_proxy", "kind": "dir"},
    },
}
REFORMAT = {
    "id": "reformat", "type": "reformat", "sandbox": "reuse",
    "code": {"same_as": "rollout", "main_python_file": "scripts/step_reformat.py"},
    "inputs": {"task_root": "rollout.task_root", "stats": "rollout.stats",
               "proxy_logs": "rollout.proxy_logs"},
    "outputs": {"roller": {"path": "logs/roller", "kind": "dir"}},
    "max_concurrency": 2,
}

RESTORE = {
    "id": "restore", "type": "restore", "sandbox": "new", "harness_start": False,
    "params": {"source_traj_path": "cc_trajs/traj_old"},
    "outputs": ROLLOUT["outputs"],
}
REFORMAT_AFTER_RESTORE = dict(REFORMAT, code={"same_as": "restore", "main_python_file": "scripts/step_reformat.py"},
                              inputs={"task_root": "restore.task_root", "stats": "restore.stats",
                                      "proxy_logs": "restore.proxy_logs"})


def _parse(steps, **kw):
    return parse_pipeline({"version": 1, "steps": steps},
                          default_tar="uploads/openclaw-task.tar",
                          default_python_file="harness_automation.py", **kw)


def _expect_error(steps, needle, **kw):
    try:
        _parse(steps, **kw)
    except PipelineConfigError as e:
        assert needle in str(e), f"expected {needle!r} in {e}"
        return
    raise AssertionError(f"expected PipelineConfigError containing {needle!r}")


def test_parse_ok_and_defaults():
    steps = _parse([ROLLOUT, REFORMAT])
    assert [s.id for s in steps] == ["rollout", "reformat"]
    assert steps[0].code_tar == "uploads/openclaw-task.tar"
    assert steps[0].main_python_file == "harness_automation.py"
    assert steps[1].code_same_as == "rollout" and steps[1].max_concurrency == 2
    by_id = {s.id: s for s in steps}
    assert code_root_of(steps[1], by_id, "/home/ma-user/workspace") == "/home/ma-user/workspace/openclaw-task"
    assert _parse([]) == [] and parse_pipeline(None, default_tar="", default_python_file="") == []
    # 后续步骤自带代码仓：包名同为 openclaw-task.tar，必须解压到独立目录，不能覆盖第一步代码
    own = _parse([ROLLOUT, dict(REFORMAT, code={"tar": "/repos/x/openclaw-task.tar",
                                                 "main_python_file": "reformat.py"})])
    by_id = {s.id: s for s in own}
    root = code_root_of(own[1], by_id, "/ws", top_dir_of=lambda tar: "my-reformat")
    assert root == "/ws/_code/reformat/my-reformat", root
    assert code_root_of(own[0], by_id, "/ws") == "/ws/openclaw-task"
    print("OK parse: defaults filled, same_as → rollout dir, own tar → /ws/_code/<step>/")


def test_parse_rejects():
    _expect_error([dict(ROLLOUT, sandbox="reuse")], "第一步必须新建沙箱")
    _expect_error([ROLLOUT, dict(REFORMAT, sandbox="new")], "第二期")
    _expect_error([ROLLOUT, dict(REFORMAT, inputs={"x": "rollout.nope"})], "输出不存在")
    _expect_error([ROLLOUT, dict(REFORMAT, inputs={"x": "later.out"})], "不在它前面")
    _expect_error([ROLLOUT, dict(REFORMAT, id="rollout")], "重复")
    _expect_error([dict(ROLLOUT, max_concurrency=5)], "concurrent_num")
    _expect_error([ROLLOUT, dict(REFORMAT, code={"same_as": "rollout"})], "main_python_file")
    _expect_error([ROLLOUT, REFORMAT], "暂不支持", sandbox_type="windows")
    _expect_error([ROLLOUT, dict(REFORMAT, outputs={"r": {"path": "../x"}})], "..")
    print("OK parse: 9 invalid configs rejected with specific messages")


def test_normalize_result():
    step = _parse([ROLLOUT, REFORMAT])[1]
    r, p = normalize_result(None, step=step, attempt=1, exit_code=0)
    assert not p and r["decision"] == "pass" and r["synthesized"] and r["outputs"]["roller"]["path"] == "logs/roller"
    r, p = normalize_result("", step=step, attempt=1, exit_code=3)
    assert r["decision"] == "error"
    r, p = normalize_result('{"decision": "reject", "params": {"n": 0}}', step=step, attempt=1, exit_code=0)
    assert r["decision"] == "reject" and r["params"] == {"n": 0}
    r, p = normalize_result('{"decision": "pass"}', step=step, attempt=1, exit_code=1)
    assert r["decision"] == "error", "pass + 非零退出应以退出码为准"
    _, p = normalize_result("{not json", step=step, attempt=1, exit_code=0)
    assert "JSON" in p
    _, p = normalize_result('{"decision": "ok"}', step=step, attempt=1, exit_code=0)
    assert "decision" in p
    print("OK normalize_result: fallback by exit code, invalid receipts reported")


def test_resolve_output():
    root, obs = "/ws/openclaw-task", "obs://b/trajs/t1"
    assert resolve_output(PortSpec("dir", "."), root, obs) == {
        "kind": "dir", "format": "", "local_path": "/ws/openclaw-task", "obs_uri": "obs://b/trajs/t1/"}
    assert resolve_output(PortSpec("file", "logs/a.json"), root, obs)["obs_uri"] == "obs://b/trajs/t1/logs/a.json"
    assert resolve_output(PortSpec("dir", "logs_proxy"), root, obs)["obs_uri"] == "obs://b/trajs/t1/logs_proxy/"
    assert resolve_output(PortSpec("dir", "output"), root, obs)["obs_uri"] == "", "不在上传范围的路径没有 OBS 地址"
    assert resolve_output(PortSpec("dir", "/abs/x"), root, obs) == {
        "kind": "dir", "format": "", "local_path": "/abs/x", "obs_uri": ""}
    print("OK resolve_output: OBS uri only for uploaded subdirs")


def test_build_step_input():
    steps = _parse([ROLLOUT, REFORMAT])
    outs = {"rollout": {n: resolve_output(s, "/ws/openclaw-task", "obs://b/t1")
                        for n, s in steps[0].outputs.items()}}
    si = build_step_input(step=steps[1], attempt=1, task={"config_name": "t1.json"},
                          resolved_outputs=outs,
                          upstream_results={"rollout": {"decision": "pass", "params": {"k": 1}}})
    assert si["schema"] == "hive.step-input/v1"
    assert si["inputs"]["stats"]["local_path"] == "/ws/openclaw-task/logs/traj_stats_result.json"
    assert si["inputs"]["stats"]["available_locally"] is True
    assert si["inputs"]["proxy_logs"]["from"] == "rollout.proxy_logs"
    assert si["upstream"]["rollout"] == {"decision": "pass", "params": {"k": 1}}
    assert "api_key" not in json.dumps(si)
    print("OK build_step_input: local paths + obs uris + upstream params")


# ---------------------------------------------------------------------------
# _execute_pipeline 编排：用打桩替换掉所有沙箱交互
# ---------------------------------------------------------------------------

def _make_task(steps, out_dir, *, reformat_result=None, missing=()):
    import hive

    t = object.__new__(hive.OpenClawDistillationTask)
    t.logger = hive.logger
    t.config = SimpleNamespace(
        pipeline_steps=steps,
        step_semaphores={s.id: asyncio.Semaphore(s.max_concurrency) for s in steps if s.max_concurrency},
        sandbox_config=SimpleNamespace(workspace="/ws", data_config_path="/ws/config", harness_type="pi"),
        obs_config=SimpleNamespace(traj_save_path="trajs/run1"),
        task_output_path=out_dir, task_steps_record="steps.jsonl",
        pipeline_resume_steps=False, pipeline_resume={},
        simple_bash_timeout=20, main_python_timeout=100,
    )
    t.client_config = SimpleNamespace(s3=SimpleNamespace(bucket_name="obs://bkt"))
    t._step_env_prefix = ""
    t._main_script_timeout = 0
    t._step_imports = []
    calls = {"execute_task": 0, "scripts": [], "written": {}, "texts": {}, "proxy_stopped": 0}

    async def execute_task(config_file, task_idx):
        calls["execute_task"] += 1
        calls["rollout_env"] = t._step_env_prefix

    async def write_json(path, payload, what):
        calls["written"][path] = payload

    async def write_text(path, text, what):
        calls["texts"][path] = text

    async def sandbox_bash(script, timeout, what):
        if script.startswith("test ") and any(m in script for m in missing):
            return 1, ""
        return 0, ""

    async def exec_sandbox(cmd, timeout):
        calls["scripts"].append(cmd[-1])
        return SimpleNamespace(code=200, data={"exit_code": 0, "stdout": ""})

    async def read_result(path):
        if "/reformat/attempt-" in path and path.endswith("/result.json"):
            return reformat_result
        return None

    async def stop_proxy():
        calls["proxy_stopped"] += 1

    t._execute_task = execute_task
    t._write_sandbox_json = write_json
    t._write_sandbox_text = write_text
    t._sandbox_bash = sandbox_bash
    t._exec_sandbox = exec_sandbox
    t._read_step_result = read_result
    t._stop_llm_proxy_for_handoff = stop_proxy
    return t, calls


def _records(out_dir):
    with open(os.path.join(out_dir, "steps.jsonl"), encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def test_execute_pipeline_pass():
    import hive

    steps = _parse([ROLLOUT, REFORMAT])
    with tempfile.TemporaryDirectory() as d:
        t, calls = _make_task(steps, d, reformat_result=json.dumps(
            {"decision": "pass", "params": {"sft_count": 2}, "outputs": {"roller": {"path": "logs/roller"}}}))
        asyncio.run(t._execute_pipeline("configs/t1.json", 0, "env-1"))
        assert calls["execute_task"] == 1 and calls["proxy_stopped"] == 1
        assert "HIVE_STEP_INPUT=/ws/_steps/rollout/attempt-001/input.json" in calls["rollout_env"]
        (script,) = calls["scripts"]
        assert "cd /ws/openclaw-task" in script and "python scripts/step_reformat.py" in script
        assert "HIVE_STEP_OUTPUT=/ws/_steps/reformat/attempt-001/result.json" in script
        si = calls["written"]["/ws/_steps/reformat/attempt-001/input.json"]
        assert si["inputs"]["task_root"]["obs_uri"] == "obs://bkt/trajs/run1/t1/"
        archived = calls["written"]["/ws/_steps/reformat/attempt-001/result.json"]
        assert archived["outputs"]["roller"]["obs_uri"] == "obs://bkt/trajs/run1/t1/logs/roller/"
        recs = _records(d)
        assert [(r["step_id"], r["decision"], r["env_id"]) for r in recs] == [
            ("rollout", "pass", "env-1"), ("reformat", "pass", "env-1")]
    assert hive.ERROR_CATALOG["P003"]
    print("OK execute_pipeline: rollout→reformat in one sandbox, inputs/outputs wired, 2 step records")


NODE2 = dict(ROLLOUT, id="node2", imports=[{"name": "node1", "obs_root": "obs://bkt/trajs/test1"}])
REFORMAT2 = dict(REFORMAT, code={"same_as": "node2", "main_python_file": "scripts/step_reformat.py"},
                 inputs={k: v.replace("rollout.", "node2.") for k, v in REFORMAT["inputs"].items()})


def test_imports_parse_and_wire():
    import hive
    from utils.pipeline import PipelineConfigError

    steps = _parse([NODE2, REFORMAT2])
    assert [(i.name, i.obs_root) for i in steps[0].imports] == [("node1", "obs://bkt/trajs/test1")]
    for bad in ([dict(NODE2, imports=[{"name": "n", "obs_root": "trajs/x"}])],
                [dict(NODE2, imports=[{"name": "n", "obs_root": "obs://b/x"}] * 2)],
                [ROLLOUT, dict(REFORMAT, imports=[{"name": "n", "obs_root": "obs://b/x"}])]):
        try:
            _parse(bad)
        except PipelineConfigError:
            continue
        raise AssertionError(f"should reject: {bad}")

    with tempfile.TemporaryDirectory() as d:
        t, calls = _make_task(steps, d, reformat_result=json.dumps({"decision": "pass"}))
        seen = {}

        async def execute_task(config_file, task_idx):
            calls["execute_task"] += 1
            seen["env"] = t._step_env_prefix
            seen["imports"] = [i.name for i in t._step_imports]
        t._execute_task = execute_task
        asyncio.run(t._execute_pipeline("configs/t1.json", 0, "env-1"))
        assert seen["imports"] == ["node1"]
        assert "export HIVE_UPSTREAM_DIR=/ws/_upstream/node1 && " in seen["env"]
        si = calls["written"]["/ws/_steps/node2/attempt-001/input.json"]
        assert si["inputs"]["node1"]["local_path"] == "/ws/_upstream/node1"
        assert si["inputs"]["node1"]["obs_uri"] == "obs://bkt/trajs/test1/t1/"

    # 下载：命令带上游样本目录；目录为空 → P002；下载失败 → P004
    for ls_rc, cp_rc, want in ((0, 0, None), (1, 0, "P002"), (0, 1, "P004")):
        t, _ = _make_task(steps, tempfile.mkdtemp())
        t._step_imports = list(steps[0].imports)
        t.client_config.s3.s3_download_script = ""
        t.config.obs_config.download_timeout = 60
        cmds = []

        async def bash(script, timeout, what, _ls=ls_rc, _cp=cp_rc):
            cmds.append(script)
            return (_ls if script.startswith("test -n") else _cp), ""
        t._sandbox_bash = bash
        try:
            asyncio.run(t._import_upstream("configs/t1.json"))
            got = None
        except hive.HiveError as e:
            got = e.code
        assert got == want, (ls_rc, cp_rc, got)
        assert "obsutil cp obs://bkt/trajs/test1/t1/ /ws/_upstream/node1 -r -f -flat" in cmds[0]
    print("OK imports: parsed on first step only, input.json + HIVE_UPSTREAM_DIR, download → P002/P004")


def test_compute_resume_points():
    from utils.pipeline import compute_resume_points

    steps = _parse([ROLLOUT, REFORMAT])
    def rec(cfg, sid, dec, attempt=1):
        return json.dumps({"config_name": cfg, "step_id": sid, "decision": dec, "attempt": attempt})
    lines = [
        rec("a.json", "rollout", "pass"), rec("a.json", "reformat", "error"), rec("a.json", "_upload", "pass"),
        rec("b.json", "rollout", "pass"), rec("b.json", "reformat", "error"),            # 没上传标记
        rec("c.json", "rollout", "error"), rec("c.json", "reformat", "skipped"), rec("c.json", "_upload", "pass"),
        rec("d.json", "rollout", "pass"), rec("d.json", "reformat", "pass"), rec("d.json", "_upload", "pass"),
        rec("e.json", "_upload", "pass"), rec("e.json", "rollout", "pass"), rec("e.json", "reformat", "error"),
        rec("f.json", "rollout", "pass"), rec("f.json", "reformat", "error"), rec("f.json", "_upload", "pass"),
        rec("f.json", "reformat", "error", 2), rec("f.json", "_upload", "pass"),
    ]
    got = {k: (v.start, v.attempt) for k, v in compute_resume_points(lines, steps).items()}
    # a：从 reformat 续跑；b/e：上传标记不在最后一次 pass 之后 → 从头跑；c：rollout 失败；d：全通过
    assert got == {"a.json": (1, 2), "f.json": (1, 3)}, got
    print("OK compute_resume_points: needs upload mark after last pass, attempt = max+1")


def test_execute_pipeline_resume():
    from utils.pipeline import ResumePoint

    steps = _parse([ROLLOUT, REFORMAT])
    with tempfile.TemporaryDirectory() as d:
        t, calls = _make_task(steps, d, reformat_result=json.dumps({"decision": "pass"}))
        t.config.pipeline_resume_steps = True
        t.config.pipeline_resume = {"t1.json": ResumePoint(start=1, attempt=2)}
        restored = {}

        async def restore(config_file, step, task_root, **kw):
            restored.update(kw, task_root=task_root)
        t._execute_restore = restore
        asyncio.run(t._execute_pipeline("configs/t1.json", 0, "env-1"))
        assert calls["execute_task"] == 0 and calls["proxy_stopped"] == 0
        assert restored["source_root"] == "obs://bkt/trajs/run1" and restored["check_stats"] is False
        assert "/ws/openclaw-task/logs/roller" in restored["clean_paths"]
        (script,) = calls["scripts"]
        assert "/ws/_steps/reformat/attempt-002/result.json" in script
        si = calls["written"]["/ws/_steps/reformat/attempt-002/input.json"]
        assert si["inputs"]["stats"]["local_path"] == "/ws/openclaw-task/logs/traj_stats_result.json"
        assert si["step"]["attempt"] == 2
        assert [(r["step_id"], r["decision"], r["attempt"]) for r in _records(d)] == [("reformat", "pass", 2)]
    print("OK execute_pipeline resume: restore own traj, skip rollout, rerun reformat as attempt 2")


def test_include_list():
    import hive

    with tempfile.TemporaryDirectory() as d:
        cfg = SimpleNamespace(task_output_path=d, task_include_record="include.jsonl",
                              run_input_config_files={"a.json", "b.json", "c.json"})
        assert hive._apply_include_list(cfg) is None and len(cfg.run_input_config_files) == 3
        with open(os.path.join(d, "include.jsonl"), "w") as f:
            f.write("a.json\nc.json\nz.json\n\n")
        assert hive._apply_include_list(cfg) == 3
        assert cfg.run_input_config_files == {"a.json", "c.json"}
    print("OK include list: only configs passed upstream")


def test_extra_config_passed_to_scripts():
    """选了 input.yaml 版本的步骤：写成 extra_config.yaml，并注入 HIVE_EXTRA_CONFIG=<路径>；没选的不注入。"""
    rollout = dict(ROLLOUT, extra_config={"repo_id": 1, "version": 3, "content": "seed: 1\n"})
    reformat = dict(REFORMAT, extra_config={"repo_id": 1, "version": 2, "content": "formats: [roller]\n"})
    steps = _parse([rollout, reformat])
    assert (steps[0].extra_config_version, steps[1].extra_config) == (3, "formats: [roller]\n")
    with tempfile.TemporaryDirectory() as d:
        t, calls = _make_task(steps, d, reformat_result=None)
        asyncio.run(t._execute_pipeline("configs/t1.json", 0, "env-1"))
        assert "export HIVE_EXTRA_CONFIG=/ws/_steps/rollout/attempt-001/extra_config.yaml && " in calls["rollout_env"]
        (script,) = calls["scripts"]
        assert "export HIVE_EXTRA_CONFIG=/ws/_steps/reformat/attempt-001/extra_config.yaml && " in script
        assert "python scripts/step_reformat.py >" in script   # 命令行不加参数
        assert calls["texts"] == {
            "/ws/_steps/rollout/attempt-001/extra_config.yaml": "seed: 1\n",
            "/ws/_steps/reformat/attempt-001/extra_config.yaml": "formats: [roller]\n"}

    # 没选版本：不写文件、不注入变量
    steps = _parse([ROLLOUT, REFORMAT])
    with tempfile.TemporaryDirectory() as d:
        t, calls = _make_task(steps, d, reformat_result=None)
        asyncio.run(t._execute_pipeline("configs/t1.json", 0, "env-1"))
        assert "HIVE_EXTRA_CONFIG" not in calls["rollout_env"] and calls["texts"] == {}
        assert "HIVE_EXTRA_CONFIG" not in calls["scripts"][0]
    print("OK extra_config: written per step, HIVE_EXTRA_CONFIG only when a version is selected")


def test_own_code_outputs_resolve_against_task_root():
    import hive

    steps = _parse([ROLLOUT, dict(REFORMAT, code={"tar": "/repos/reformat/openclaw-task.tar",
                                                  "main_python_file": "scripts/step_reformat.py"})])
    old = hive._tar_top_dir
    hive._tar_top_dir = lambda tar: "openclaw-task"   # 打桩：不真的读 tar
    try:
        with tempfile.TemporaryDirectory() as d:
            t, calls = _make_task(steps, d, reformat_result=json.dumps(
                {"decision": "pass", "outputs": {"roller": {"path": "logs/roller"}}}))
            async def upload_code(sandbox_type, tar_path=None, dest_dir=None):
                calls["uploaded"] = (tar_path, dest_dir)
            t._upload_and_extract_code = upload_code
            asyncio.run(t._execute_pipeline("configs/t1.json", 0, "env-1"))
            assert calls["uploaded"] == ("/repos/reformat/openclaw-task.tar", "/ws/_code/reformat")
            (script,) = calls["scripts"]
            assert "cd /ws/_code/reformat/openclaw-task" in script
            archived = calls["written"]["/ws/_steps/reformat/attempt-001/result.json"]
            assert archived["outputs"]["roller"]["local_path"] == "/ws/openclaw-task/logs/roller"
            assert archived["outputs"]["roller"]["obs_uri"] == "obs://bkt/trajs/run1/t1/logs/roller/"
    finally:
        hive._tar_top_dir = old
    print("OK own code package: script runs in _code/reformat, outputs resolve against task root")


def test_execute_pipeline_reject_and_missing():
    import hive

    steps = _parse([ROLLOUT, REFORMAT])
    with tempfile.TemporaryDirectory() as d:
        t, _ = _make_task(steps, d, reformat_result='{"decision": "reject", "error": "0 ACTF"}')
        try:
            asyncio.run(t._execute_pipeline("configs/t1.json", 0, "env-1"))
            raise AssertionError("reject 应抛 HiveError")
        except hive.HiveError as e:
            assert e.code == "P003"
        assert _records(d)[-1]["decision"] == "reject"

    with tempfile.TemporaryDirectory() as d:
        t, calls = _make_task(steps, d, missing=("logs_proxy",))
        try:
            asyncio.run(t._execute_pipeline("configs/t1.json", 0, "env-1"))
            raise AssertionError("缺输入应抛 HiveError")
        except hive.HiveError as e:
            assert e.code == "P002" and "proxy_logs" in e.detail
        assert calls["scripts"] == [], "缺输入时不应运行脚本"
        assert _records(d)[-1]["error_code"] == "P002"

    with tempfile.TemporaryDirectory() as d:
        t, _ = _make_task(steps, d, reformat_result='{"decision": "maybe"}')
        try:
            asyncio.run(t._execute_pipeline("configs/t1.json", 0, "env-1"))
            raise AssertionError("非法 result.json 应抛 HiveError")
        except hive.HiveError as e:
            assert e.code == "P001"
    print("OK execute_pipeline: reject→P003, missing input→P002 (script not run), bad receipt→P001")


def test_rollout_failure_skips_downstream():
    import hive

    steps = _parse([ROLLOUT, REFORMAT])
    with tempfile.TemporaryDirectory() as d:
        t, calls = _make_task(steps, d)

        async def boom(config_file, task_idx):
            raise hive.HiveError("T001", detail="task failed")
        t._execute_task = boom
        try:
            asyncio.run(t._execute_pipeline("configs/t1.json", 0, "env-1"))
            raise AssertionError("rollout 失败应向上抛")
        except hive.HiveError as e:
            assert e.code == "T001"
        assert [(r["step_id"], r["decision"]) for r in _records(d)] == [
            ("rollout", "error"), ("reformat", "skipped")]
        assert calls["proxy_stopped"] == 0
    print("OK execute_pipeline: rollout error → reformat skipped, original error code kept")


# ---------------------------------------------------------------------------
# restore：跳过 rollout，直接用 OBS 上已有的轨迹
# ---------------------------------------------------------------------------

def test_parse_restore():
    steps = _parse([RESTORE, REFORMAT_AFTER_RESTORE])
    assert steps[0].is_restore and not steps[0].is_rollout
    assert steps[0].code_tar == "uploads/openclaw-task.tar", "restore 也要解压第一步代码，reformat same_as 它"
    no_flag = {k: v for k, v in RESTORE.items() if k != "harness_start"}
    assert _parse([no_flag, REFORMAT_AFTER_RESTORE])[0].is_restore, "restore 缺省不启动 harness"
    _expect_error([dict(RESTORE, params={})], "source_traj_path")
    _expect_error([dict(RESTORE, params={"source_traj_path": " / "})], "source_traj_path")
    _expect_error([dict(RESTORE, harness_start=True)], "harness_start 必须为 false")
    _expect_error([ROLLOUT, dict(RESTORE, sandbox="reuse", code={"same_as": "rollout", "main_python_file": "x.py"})],
                  "只能作为第一步")
    _expect_error([dict(RESTORE, type="other")], "第一步必须启动 harness")
    _expect_error([RESTORE, REFORMAT_AFTER_RESTORE], "暂不支持", sandbox_type="windows")
    print("OK parse restore: first-step only, needs source_traj_path, no harness")


def test_restore_plan():
    assert restore_source_root("cc_trajs/old/", "obs://bkt") == "obs://bkt/cc_trajs/old"
    assert restore_source_root("obs://other/x/", "obs://bkt") == "obs://other/x"

    plan = restore_plan(source_root="obs://bkt/cc_trajs/old", config_stem="t1", task_root="/ws/openclaw-task",
                        upload_paths=["/home/ma-user/.claude/projects", "/home/ma-user/.claude/todos"],
                        workspaces=["/home/ma-user/.claude/workspace", "/home/ma-user/.claude/workspace-evaluator.v2"])
    got = [(i.obs_uri, i.local_path, i.kind) for i in plan]
    assert got == [
        ("obs://bkt/cc_trajs/old/t1/logs/", "/ws/openclaw-task/logs", "dir"),
        ("obs://bkt/cc_trajs/old/t1/logs_proxy/", "/ws/openclaw-task/logs_proxy", "dir"),
        ("obs://bkt/cc_trajs/old/t1/workspace/", "/home/ma-user/.claude/workspace", "dir"),
        ("obs://bkt/cc_trajs/old/t1/workspace-evaluator.v2/", "/home/ma-user/.claude/workspace-evaluator.v2", "dir"),
        ("obs://bkt/cc_trajs/old/t1/projects/", "/home/ma-user/.claude/projects", "dir"),
        ("obs://bkt/cc_trajs/old/t1/todos/", "/home/ma-user/.claude/todos", "dir"),
    ], got

    hermes = restore_plan(source_root="obs://b/s", config_stem="t1", task_root="/ws/oc",
                          upload_paths=["/home/ma-user/.hermes/profiles/*/sessions",
                                        "/home/ma-user/.hermes/profiles/*/state.db"],
                          agent_names=["main", "evaluator"], harness="hermes")
    got = [(i.obs_uri, i.local_path, i.kind) for i in hermes[2:]]
    assert got == [
        ("obs://b/s/t1/profiles/main/sessions/", "/home/ma-user/.hermes/profiles/main/sessions", "dir"),
        ("obs://b/s/t1/profiles/evaluator/sessions/", "/home/ma-user/.hermes/profiles/evaluator/sessions", "dir"),
        ("obs://b/s/t1/profiles/main/state.db", "/home/ma-user/.hermes/profiles/main/state.db", "file"),
        ("obs://b/s/t1/profiles/evaluator/state.db", "/home/ma-user/.hermes/profiles/evaluator/state.db", "file"),
    ], got

    oc = restore_plan(source_root="obs://b/s", config_stem="t1", task_root="/ws/oc",
                      upload_paths=["/home/ma-user/.local/share/opencode/opencode.db",
                                    "/home/ma-user/.local/share/opencode/log", "/home/ma-user/.dsh/sessions"])
    assert [(i.obs_uri, i.kind) for i in oc[2:]] == [
        ("obs://b/s/t1/opencode.db", "file"), ("obs://b/s/t1/log/", "dir"), ("obs://b/s/t1/sessions/", "dir")]
    print("OK restore_plan: logs/logs_proxy to task root, sessions back to original paths, hermes profiles")


def _make_restore_task(d, *, stats_missing=False, fail_on=""):
    import hive

    steps = _parse([RESTORE, REFORMAT_AFTER_RESTORE])
    t, calls = _make_task(steps, d, reformat_result=json.dumps(
        {"decision": "pass", "outputs": {"roller": {"path": "logs/roller"}}}))
    t.config.sandbox_config.harness_type = "claude-code"
    t.config.obs_config.download_timeout = 600
    t.client_config.s3.s3_download_script = "obsutil"
    calls["bash"] = []

    async def noop(*a, **k):
        calls.setdefault("setup", []).append(a)

    async def sandbox_bash(script, timeout, what):
        calls["bash"].append(script)
        if fail_on and fail_on in script:
            return 2, ""
        if "traj_stats_result.json" in script and stats_missing:
            return 1, ""
        return 0, ""

    t._setup_linux_obsutil = noop
    t._upload_and_extract_code = noop
    t._sandbox_bash = sandbox_bash
    t._derive_per_agent_workspaces = lambda cfg: ["/home/ma-user/.claude/workspace"]
    t._derive_agent_names = lambda cfg: ["main"]
    hive._FW = {"upload_paths": ["/home/ma-user/.claude/projects"]}
    return t, calls


def test_execute_restore_then_reformat():
    import hive

    old_fw = hive._FW
    try:
        with tempfile.TemporaryDirectory() as d:
            t, calls = _make_restore_task(d)
            asyncio.run(t._execute_pipeline("configs/t1.json", 0, "env-1"))
            assert calls["execute_task"] == 0, "restore 不应跑 rollout 流程"
            downloads = [b for b in calls["bash"] if " cp " in b]
            assert "obsutil cp obs://bkt/cc_trajs/traj_old/t1/logs/ /ws/openclaw-task/logs -r -f -flat" in downloads[0]
            assert any("t1/projects/ /home/ma-user/.claude/projects -r -f -flat" in b for b in downloads)
            assert any("rm -rf /ws/openclaw-task/logs/roller /ws/openclaw-task/logs/panguml" in b for b in calls["bash"])
            (script,) = calls["scripts"]
            assert "cd /ws/openclaw-task" in script and "python scripts/step_reformat.py" in script
            si = calls["written"]["/ws/_steps/reformat/attempt-001/input.json"]
            assert si["inputs"]["stats"]["from"] == "restore.stats"
            assert si["inputs"]["stats"]["local_path"] == "/ws/openclaw-task/logs/traj_stats_result.json"
            # 产物写到新实例的 traj_save_path，而不是源目录
            assert si["inputs"]["task_root"]["obs_uri"] == "obs://bkt/trajs/run1/t1/"
            assert [(r["step_id"], r["decision"]) for r in _records(d)] == [
                ("restore", "pass"), ("reformat", "pass")]

        with tempfile.TemporaryDirectory() as d:
            t, calls = _make_restore_task(d, stats_missing=True)
            try:
                asyncio.run(t._execute_pipeline("configs/t1.json", 0, "env-1"))
                raise AssertionError("源轨迹缺 stats 应抛 HiveError")
            except hive.HiveError as e:
                assert e.code == "P002" and "traj_old/t1" in e.detail
            assert calls["scripts"] == []
            assert [(r["step_id"], r["decision"]) for r in _records(d)] == [
                ("restore", "error"), ("reformat", "skipped")]

        with tempfile.TemporaryDirectory() as d:
            t, _ = _make_restore_task(d, fail_on="/projects/")
            try:
                asyncio.run(t._execute_pipeline("configs/t1.json", 0, "env-1"))
                raise AssertionError("下载失败应抛 HiveError")
            except hive.HiveError as e:
                assert e.code == "P004" and "projects" in e.detail
        assert hive.ERROR_CATALOG["P004"]
    finally:
        hive._FW = old_fw
    print("OK execute_pipeline restore: OBS → original paths, reformat wired, missing stats→P002, download fail→P004")


def main():
    test_parse_ok_and_defaults()
    test_parse_rejects()
    test_normalize_result()
    test_resolve_output()
    test_build_step_input()
    test_execute_pipeline_pass()
    test_extra_config_passed_to_scripts()
    test_imports_parse_and_wire()
    test_compute_resume_points()
    test_execute_pipeline_resume()
    test_include_list()
    test_own_code_outputs_resolve_against_task_root()
    test_execute_pipeline_reject_and_missing()
    test_rollout_failure_skips_downstream()
    test_parse_restore()
    test_restore_plan()
    test_execute_restore_then_reformat()
    print("\nall pipeline tests passed")


if __name__ == "__main__":
    main()

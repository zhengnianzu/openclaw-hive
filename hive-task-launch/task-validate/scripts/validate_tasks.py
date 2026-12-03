#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""阶段三：task 校验（本地离线门禁）。

覆盖 T0.2 / T01–T06（含 T02.1/T02.2：agent md 引用与本地 agents/ 源文件
存在性；T02.4 为平台侧 OBS 口径）/ T05.1–T05.5（evaluator；T05.4/T05.5
为 rubrics_ref / scoring_ref 引用文件的本地口径，平台侧对 OBS 同一文件
复核）+ MAP ↔ 数据盘一致性 + queries[].timeout 与 gateway_timeout >= 14400。
R01–R06 需平台侧输入（模型探测 / config.yaml / 沙箱配置），不在本脚本范围。

用法：
    python3 -I scripts/validate_tasks.py [--task-dir task_configs] \
        [--profile-dir test_profiles] [--sample N|0] [--json]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent   # task-validate
DATA_ROOT = SKILL_DIR.parent                          # 数据根（用例目录）
MIN_TIMEOUT = 14400

# 校验点细化类别（与本 skill SKILL.md 第 1 节的细化类别表同步）
CHECK_CATEGORY = {
    "T0.2": "任务存在性(JSON解析)",
    "T01.1": "字段校验(system)", "T01.2": "字段校验(通信参数)",
    "T01.3": "字段校验(容器类型)",
    "T02.1": "Agent配置(agent_dir)", "T02.2": "Agent配置(md文件)",
    "T02.3": "Agent配置(skill_dir)", "T02.4": "Agent配置(skill存在性)",
    "T02.5": "Agent配置(name唯一)", "T02.6": "Agent配置(model为空)",
    "T03.1": "queries配置(agent声明)", "T03.2": "queries配置(三要素)",
    "T04.1": "Simulator配置(轮次上限)", "T04.2": "Simulator配置(固定路径)",
    "T05.1": "Evaluator(评估agent)", "T05.2": "Evaluator(必需字段)",
    "T05.3": "Evaluator(rubrics)", "T05.4": "Evaluator(rubrics_ref)",
    "T05.5": "Evaluator(scoring_ref)",
    "T06.1": "user_dir路径(首段)", "T06.2": "user_dir路径(画像JSON)",
    "T06.3": "user_dir路径(MAP JSON)", "T06.4": "user_dir路径(数据盘)",
    "MAP": "数据盘映射", "TIMEOUT": "超时门禁(query timeout)",
    "GATEWAY": "超时门禁(gateway)",
}
SEVERITY = {"fail": 0, "warn": 1, "pass": 2, "skip": 3}


class Checks:
    """统一输出格式 {"id","category","status","detail"}；跨文件按最严合并。"""

    def __init__(self):
        self.items: list[dict] = []

    def add(self, cid: str, category: str, status: str, detail: str = "") -> None:
        self.items.append({"id": cid, "category": category,
                           "status": status, "detail": detail})

    def merge(self, other: "Checks", src: str) -> None:
        """把另一份（单文件）结果按最严合并进来，detail 带上文件名。"""
        for it in other.items:
            cur = next((c for c in self.items if c["id"] == it["id"]), None)
            if cur is None:
                self.items.append({**it, "detail": f"{src}: {it['detail']}".strip()})
            elif SEVERITY[it["status"]] < SEVERITY[cur["status"]]:
                cur["status"] = it["status"]
                cur["detail"] = f"{cur['detail']}; {src}: {it['detail']}".strip("; ")

    def worst(self) -> str:
        return min((c["status"] for c in self.items), key=lambda s: SEVERITY[s]) \
            if self.items else "skip"

    def fails(self) -> list[dict]:
        return [c for c in self.items if c["status"] == "fail"]


def check_one(cfg: dict, prof_root: Path,
              agent_src: Path | None = None) -> Checks:
    """校验单个 task.json（相对本地材料包根）。"""
    c = Checks()
    agents = cfg.get("agents") or []
    queries = cfg.get("queries") or []
    names = [a.get("name") for a in agents]

    # T01
    c.add("T01.1", "字段校验", "pass" if (
        isinstance(cfg.get("system"), dict) and cfg["system"].get("platform")
    ) else "fail", "system 必须是对象且含 platform")
    missing = [f for f in ("harness_type", "gateway_ws_url", "gateway_timeout")
               if f not in cfg]
    c.add("T01.2", "字段校验", "fail" if missing else "pass",
          f"缺少 {missing}" if missing else "顶层通信字段齐全")
    types = [("input_dir", dict), ("agents", list), ("queries", list)]
    bad = [f for f, t in types if not isinstance(cfg.get(f), t)]
    c.add("T01.3", "字段校验", "fail" if bad else "pass",
          f"类型错误: {bad}" if bad else "input_dir/agents/queries 类型正确")

    # T02
    skill_dir = (cfg.get("input_dir") or {}).get("skill_dir")
    dup = len(names) != len(set(names))
    c.add("T02.5", "Agent 配置", "fail" if (dup or not all(names)) else "pass",
          "agent name 为空或重复" if (dup or not all(names)) else "agent name 唯一非空")
    has_model = [i for i, a in enumerate(agents) if a.get("model")]
    c.add("T02.6", "Agent 配置", "warn" if has_model else "pass",
          f"agents{has_model}.model 应为空" if has_model else "agents[].model 为空")
    # T02.1 / T02.2（本地口径）：agent md（行为约束）引用与源文件存在
    if agent_src is None:
        agent_src = DATA_ROOT / "agents"
    need_md = [i for i, a in enumerate(agents) if a.get("config")]
    agent_dir_val = (cfg.get("input_dir") or {}).get("agent_dir")
    c.add("T02.1", "Agent 配置",
          "fail" if need_md and not agent_dir_val else "pass",
          f"agents{need_md} 引用 md 但 agent_dir={agent_dir_val!r}"
          if need_md and not agent_dir_val else
          ("无 md 引用" if not need_md else "agent_dir 配置正确"))
    if need_md:
        md_files = sorted({m for a in agents if a.get("config")
                           for m in a["config"]})
        missing_md = [m for m in md_files if not (agent_src / m).is_file()]
        c.add("T02.2", "Agent 配置", "fail" if missing_md else "pass",
              f"md 不存在于 {agent_src}: {missing_md}" if missing_md else
              f"{len(md_files)} 个 md 文件均存在于 {agent_src}")
    else:
        c.add("T02.2", "Agent 配置", "pass", "无 md 引用，不适用")

    need_skill = [i for i, a in enumerate(agents) if a.get("skills")]
    c.add("T02.3", "Agent 配置",
          "fail" if need_skill and not skill_dir else "pass",
          f"agents{need_skill} 引用 skill 但 skill_dir={skill_dir!r}" if need_skill else "")

    # T03
    bad_ref = [i for i, q in enumerate(queries)
               if q.get("agent_name") not in names]
    c.add("T03.1", "queries 配置", "fail" if bad_ref else "pass",
          f"queries{bad_ref}.agent_name 未声明" if bad_ref else "")
    empty = [f"queries[{i}].{f}" for i, q in enumerate(queries)
             for f in ("agent_name", "session_name", "text") if not q.get(f)]
    c.add("T03.2", "queries 配置", "fail" if empty else "pass",
          f"缺少 {empty}" if empty else "query 三要素齐全")

    # T04
    if any(q.get("use_simulator") for q in queries):
        c.add("T04.1", "Simulator 配置",
              "pass" if (cfg.get("user_max_turn") or 0) > 1 else "fail",
              f"user_max_turn={cfg.get('user_max_turn')!r} 必须 >1")
        c.add("T04.2", "Simulator 配置", "pass" if
              cfg.get("simulator_config") == "configs/user_proxy_model.json" else "fail",
              f"simulator_config={cfg.get('simulator_config')!r}")
    else:
        c.add("T04", "Simulator 配置", "skip", "未启用 use_simulator")

    # T05
    evals = [q.get("evaluate") for q in queries if q.get("evaluate")]
    if evals:
        bad_agent = [e.get("agent_name") for e in evals
                     if e.get("agent_name") not in names]
        c.add("T05.1", "Evaluator", "fail" if bad_agent else "pass",
              f"未声明: {bad_agent}" if bad_agent else "")
        miss = [f for e in evals for f in
                ("agent_name", "session_name", "eval_step", "to_simulator")
                if not e.get(f)]
        c.add("T05.2", "Evaluator", "fail" if miss else "pass",
              f"evaluate 缺少 {miss}" if miss else "")
        no_rub = [i for i, e in enumerate(evals)
                  if not (e.get("rubrics") or e.get("rubrics_ref"))]
        c.add("T05.3", "Evaluator", "fail" if no_rub else "pass",
              f"evaluate{no_rub} 缺少 rubrics" if no_rub else "")
        # T05.4 / T05.5 本地口径：引用文件存在于 prof_root/{user_dir.path}/ 下，
        # 可解析为 JSON 且含指针首段指定的顶层键（平台侧对 OBS 同一文件复核）
        ud_path = ((cfg.get("input_dir") or {}).get("user_dir")
                   or {}).get("path")
        env = prof_root / ud_path if ud_path else None
        for cid, field in (("T05.4", "rubrics_ref"), ("T05.5", "scoring_ref")):
            refs = [e.get(field) for e in evals if e.get(field)]
            if not refs:
                c.add(cid, "Evaluator", "skip", f"{field} 未配置")
                continue
            bad = []
            for ref in refs:
                if "#" not in ref or not ref.split("#", 1)[1].startswith("/"):
                    bad.append(f"{ref!r} 非 <文件名>#/<指针> 形态")
                    continue
                fname, pointer = ref.split("#", 1)
                top = pointer.lstrip("/").split("/")[0]
                fpath = env / fname if env else None
                if not fpath or not fpath.is_file():
                    bad.append(f"{ref} 引用的 {fname} 在材料包中不存在")
                    continue
                try:
                    data = json.loads(fpath.read_text(encoding="utf-8"))
                except Exception as exc:
                    bad.append(f"{fname} 不是合法 JSON: {exc}")
                    continue
                if not isinstance(data, dict) or top not in data:
                    bad.append(f"{fname} 缺失顶层键 {top}")
            c.add(cid, "Evaluator", "fail" if bad else "pass",
                  "; ".join(bad) if bad else f"{len(refs)} 个引用文件均含对应顶层键")
    else:
        c.add("T05", "Evaluator", "skip", "无 evaluate 块")

    # T06（本地口径：prof_root 即 user_profile_download_path）
    ud = (cfg.get("input_dir") or {}).get("user_dir") or {}
    path = ud.get("path") or ""
    env = prof_root / path if path else None
    if not env or not env.is_dir():
        c.add("T06.1", "user_dir 路径", "fail", f"user_dir.path={path!r} 在材料包中不存在")
        return c
    c.add("T06.1", "user_dir 路径", "pass", f"{path} 存在")
    if ud.get("profile_file"):
        pf = env / ud["profile_file"]
        ok = pf.is_file()
        if ok:
            try:
                json.loads(pf.read_text(encoding="utf-8"))
            except Exception as exc:
                ok = False
        c.add("T06.2", "user_dir 路径", "pass" if ok else "fail",
              f"{pf} 不存在或不是合法 JSON" if not ok else "画像合法")
    mapf = ud.get("map_file")
    if mapf:
        mp = env / mapf
        ok = mp.is_file()
        mapping = {}
        if ok:
            try:
                mapping = json.loads(mp.read_text(encoding="utf-8"))
            except Exception:
                ok = False
        c.add("T06.3", "user_dir 路径", "pass" if ok else "fail",
              f"{mp} 不是合法 JSON" if not ok else "MAP 合法")
        data_dir = env / env.name
        if not data_dir.is_dir():
            c.add("T06.4", "user_dir 路径", "fail",
                  f"未找到数据盘目录 {data_dir.name}，但 map_file={mapf!r} 非空")
        else:
            c.add("T06.4", "user_dir 路径", "pass", "数据盘目录存在")
            missing_keys = [k for k in mapping
                           if not (data_dir / k).exists()]
            c.add("MAP", "数据盘映射", "fail" if missing_keys else "pass",
                  f"MAP key 在数据盘中不存在: {missing_keys}" if missing_keys
                  else f"{len(mapping)} 条映射均存在")
    else:
        data_dir = env / env.name
        if data_dir.is_dir():
            c.add("T06.4", "user_dir 路径", "warn",
                  "存在数据盘目录但 map_file 为空（不会装配数据盘）")
        else:
            c.add("T06.4", "user_dir 路径", "pass", "无数据盘，map_file 为空")

    # 超时门禁
    timeouts = [q.get("timeout") for q in queries]
    badt = [t for t in timeouts if not isinstance(t, int) or t < MIN_TIMEOUT]
    c.add("TIMEOUT", "超时门禁", "fail" if badt else "pass",
          f"queries[].timeout {badt} 低于 {MIN_TIMEOUT}" if badt else
          f"全部 timeout >= {MIN_TIMEOUT}")
    gw = cfg.get("gateway_timeout")
    c.add("GATEWAY", "超时门禁",
          "fail" if (not isinstance(gw, int) or gw < MIN_TIMEOUT) else "pass",
          f"gateway_timeout={gw!r} 须为整数且 >= {MIN_TIMEOUT}")
    return c


def main() -> int:
    ap = argparse.ArgumentParser(description="阶段三：本地离线门禁校验")
    ap.add_argument("--task-dir", default=str(DATA_ROOT / "task_configs"))
    ap.add_argument("--profile-dir", default=str(DATA_ROOT / "test_profiles"))
    ap.add_argument("--sample", type=int, default=None,
                    help="抽样数量；0=全量；默认全量")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--log", default=None,
                    help="校验点详情日志文件；默认 validate_tasks.log（追加模式）")
    args = ap.parse_args()

    from datetime import datetime
    log_path = args.log or "validate_tasks.log"
    log = open(log_path, "a", encoding="utf-8")
    log.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} 运行 =====\n")

    def report(msg: str = "") -> None:
        """校验点详情同时打印到终端与日志文件。"""
        print(msg)
        log.write(msg + "\n")

    task_dir, prof_root = Path(args.task_dir), Path(args.profile_dir)
    files = sorted(task_dir.glob("*.json"))
    if not files:
        report(f"未找到 task.json: {task_dir}")
        return 2
    if args.sample:
        files = files[:args.sample]

    total = Checks()
    for f in files:
        try:
            cfg = json.loads(f.read_text(encoding="utf-8"))
        except Exception as exc:
            total.add("T0.2", "任务存在性", "fail", f"{f.name} 不是合法 JSON: {exc}")
            continue
        total.merge(check_one(cfg, prof_root), f.name)

    report(f"本地门禁（材料包: {task_dir} / {prof_root}）｜日志: {log_path}")
    if args.json:
        print(json.dumps(total.items, ensure_ascii=False, indent=2))
        log.write(json.dumps(total.items, ensure_ascii=False, indent=2) + "\n")
    else:
        def padw(s, w):
            return s + " " * max(0, w - sum(2 if ord(c) > 0x2E7F else 1 for c in s))
        for it in total.items:
            cat = CHECK_CATEGORY.get(it["id"], it["category"])
            report(f"[{it['status']:4}] {padw(it['id'], 10)} {padw(cat, 24)} {it['detail']}")
    fails = total.fails()
    report(f"\n合计: {len(fails)} fail / {len(total.items)} 项；"
           f"抽样 {len(files)}/{len(list(task_dir.glob('*.json')))} 个文件")
    report("结论: 拒绝启动（修复后重跑）" if fails else
           "结论: 本地门禁通过（R 类由平台侧执行）")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())

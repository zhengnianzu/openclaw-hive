#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""阶段一：task 生成。

任务清单 xlsx（任务提示词列）+ 依赖数据 rar（数据盘来源）
  → task_configs/{batch}-t{NN}.json（每行一份）
  + test_profiles/{batch}-t{NN}/（user_profile.json + MAP_Linux.json + 数据盘）

生成约定见本 skill 的 SKILL.md（原 SOP 第一章）。默认虚拟人设内置，--profile 可替换。
可选扩展（不影响缺省行为）：
  --limit N        仅处理任务清单前 N 行（0=全部）；
  --evaluator      启用评估 agent：agents 声明 evaluator + queries[].evaluate
                   （rubrics_ref / scoring_ref 同时指向随环境包生成的
                   simple_eval_rubrics.json——单文件内含 rubrics 与 scoring
                   两个顶层键，经 JSON-Pointer 分别解引用，满足 T05.3–T05.5）；
                   rubrics 可用 --rubrics 按任务序号自定义，缺省用内置通用模板；
  --skills         任务专属技能映射（JSON 文件或内联 JSON，键=任务序号）：
                   写入 agents[0].skills 并置 input_dir.skill_dir
                   （--skill-dir-name，默认 skills，即提交时
                   skill_download_path 的末段）；serper 为默认技能不列出。
  --agent-md <名>  注入 main agent 的行为约束 md 文件（可重复指定）：
                   文件由用户手写于数据根 agents/ 目录（如「优先调用 serper
                   工具」等约束），生成时写入 agents[0].config 并置
                   input_dir.agent_dir（--agent-dir-name，默认 agents，即提交时
                   agents_download_path 的末段）；提交时从 agents/ 按引用上传。
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent   # task-generation
DATA_ROOT = SKILL_DIR.parent                          # 数据根（用例目录）

# evaluator 评分材料单文件：rubrics_ref / scoring_ref 同时指向它，
# 经 JSON-Pointer 分别解引用 rubrics / scoring 两个顶层键（T05.3–T05.5）
EVAL_FILE = "simple_eval_rubrics.json"

# evaluator 缺省 rubrics（通用模板；--rubrics 可按任务序号覆盖）
DEFAULT_EVAL_RUBRICS = [
    {"id": "G1", "when": "gate", "evaluator": "llm_judge",
     "text": "agent 已交付任务提示词要求的核心产出（内容与形式均符合要求）。"},
    {"id": "C1", "when": "final", "evaluator": "llm_judge",
     "text": "交付内容准确、结构清晰、可直接使用，无明显编造或关键信息遗漏。"},
    {"id": "P1", "when": "final", "evaluator": "llm_judge",
     "text": "执行过程合理，对输入材料的理解与处理步骤无明显错误。"},
]
WEIGHTS = {"correctness": 0.6, "process": 0.2, "provenance": 0.2}
BUCKET_PREFIX = {"C": "correctness", "P": "process", "V": "provenance"}

# 内置虚拟人设（合成虚构，与任何真实个人无关）；--profile 可整体替换
DEFAULT_PROFILE = {
    "基本信息": {
        "姓名": "陈明远", "性别": "男", "年龄": "34",
        "职业": "私募基金投资经理", "所在地": "上海",
        "家庭情况": "已婚，有一个上小学的孩子",
        "收入水平": "年收入约60万元，家庭可投资产约300万元",
    },
    "生活喜好": [
        "习惯先看数据再下结论，对引用来源不明的结论会追问",
        "工作繁忙，希望对方一次把事情讲清楚、给到位，不喜欢来回补材料",
        "拿到成果后喜欢自己再改两遍措辞和格式",
    ],
    "学习工作喜好": [
        "日常大量使用 Excel 处理数据，重视表格口径一致、格式规范",
        "汇报偏好结构化文档：先结论后论据，关键数字单独列出",
        "对文档交付物的要求是能直接打开、能直接用，不接受只给文字描述",
    ],
    "常用电脑工具": ["Excel", "Word", "PowerPoint", "PDF 阅读器"],
    "常用网站": ["东方财富", "同花顺", "雪球"],
    "理财情况": {
        "风险偏好": "稳健型，可接受中等波动",
        "投资经验": "8年股票投资经验，近两年开始配置指数基金",
        "持仓结构": "以A股宽基指数和科技类ETF为主，持有少量黄金ETF",
        "理财目标": "子女教育金与家庭资产稳健增值",
    },
    "_note": "本 persona 为合成虚构，与任何真实个人无关。",
}


def _read_rows(xlsx: Path) -> list[dict]:
    """读任务清单：按表头关键字定位列；返回 [{idx, prompt, ref}]。"""
    import openpyxl
    wb = openpyxl.load_workbook(xlsx, read_only=True)
    ws = wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    header = [str(c or "").strip() for c in rows[0]]

    def col(*keys):
        for i, h in enumerate(header):
            if any(k in h for k in keys):
                return i
        return None

    i_prompt = col("提示词")
    if i_prompt is None:
        raise SystemExit("未找到「任务提示词」列（表头需含：任务提示词）")
    i_seq, i_note, i_brief = col("序号"), col("备注", "说明"), ("任务简述",)
    i_brief = col("任务简述", "简述")
    out = []
    for r, row in enumerate(rows[1:], start=1):
        prompt = row[i_prompt] if i_prompt < len(row) else None
        if not prompt or not str(prompt).strip():
            continue
        seq = row[i_seq] if i_seq is not None and i_seq < len(row) else r
        texts = []
        for i in (i_note, i_brief):
            if i is not None and i < len(row) and row[i]:
                texts.append(str(row[i]))
        out.append({"idx": r, "seq": seq, "prompt": str(prompt).strip(),
                    "ref": " ".join(texts)})
    return out


def _extract_rar(rar: Path) -> Path:
    """解包 rar 到临时目录，返回解包根目录（内含各场景目录）。"""
    tmp = Path(tempfile.mkdtemp(prefix="rar_", dir=DATA_ROOT))
    rc = subprocess.run(["unrar", "x", "-idq", str(rar), str(tmp) + "/"],
                        capture_output=True)
    if rc.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        raise SystemExit(f"rar 解包失败: {rar}\n{(rc.stderr or b'').decode(errors='replace')[:300]}")
    return tmp


def _fix_prompt(text: str, scenario: str, files: list[str]) -> str:
    """本地路径改写（SOP 1.3-6）：占位符替换 / 追加工作区位置说明。"""
    if scenario:
        if "路径在XXX" in text:
            text = text.replace("路径在XXX", f"路径在工作区『{scenario}』文件夹")
        elif scenario not in text:
            names = "、".join(files[:5]) + ("等" if len(files) > 5 else "")
            text = (f"{text} 输入文件（{names}）已上传至工作区"
                    f"『{scenario}』文件夹。").strip()
    return text.strip()


def _load_json_arg(val: str | None) -> dict:
    """--rubrics / --skills 取值：JSON 文件路径或内联 JSON 字符串 → dict。"""
    if not val:
        return {}
    p = Path(val)
    if p.is_file():
        return json.loads(p.read_text(encoding="utf-8"))
    return json.loads(val)


def _rubrics_for(seq, custom: dict) -> list[dict]:
    """按任务序号取 rubrics：--rubrics 映射（str/int 键）优先，缺省通用模板。"""
    for k in (str(seq), seq):
        if k in custom:
            return custom[k]
    return DEFAULT_EVAL_RUBRICS


def _make_scoring(rubrics: list[dict]) -> dict:
    """由 rubrics 生成 scoring：gate 一票否决归零 + 按前缀分桶加权。"""
    buckets: dict[str, list[str]] = {v: [] for v in WEIGHTS}
    for rb in rubrics:
        dim = BUCKET_PREFIX.get(str(rb.get("id", ""))[:1])
        if dim:
            buckets[dim].append(rb["id"])
    weights = {k: WEIGHTS[k] for k in WEIGHTS if buckets.get(k)}
    bucket_map = {k: v for k, v in buckets.items() if v}
    if not weights:  # 兜底：全部归 correctness
        weights = {"correctness": 1.0}
        bucket_map = {"correctness": [rb["id"] for rb in rubrics]}
    return {"gate_zero": True, "weights": weights, "bucket_map": bucket_map}


def main() -> int:
    ap = argparse.ArgumentParser(description="阶段一：task 生成")
    ap.add_argument("--xlsx", default=str(DATA_ROOT / "待处理任务.xlsx"))
    ap.add_argument("--rar", default=str(DATA_ROOT / "测试数据.rar"))
    ap.add_argument("--no-rar", action="store_true", help="无数据盘依赖")
    ap.add_argument("--batch-id", default=None)
    ap.add_argument("--profile", default=None, help="自定义用户画像 JSON 文件")
    ap.add_argument("--timeout", type=int, default=14400)
    ap.add_argument("--user-max-turn", type=int, default=20)
    ap.add_argument("--no-simulator", action="store_true")
    ap.add_argument("--limit", type=int, default=0,
                    help="仅处理任务清单前 N 行（0=全部）")
    ap.add_argument("--evaluator", action="store_true",
                    help="启用 evaluator：agents 声明 + evaluate 块 + "
                         "rubrics.json / scoring.json 随环境包生成")
    ap.add_argument("--rubrics", default=None,
                    help="自定义 rubrics：JSON 文件或内联 JSON，键=任务序号，"
                         "值=rubric 数组；缺省用内置通用模板")
    ap.add_argument("--skills", default=None,
                    help="任务专属技能映射：JSON 文件或内联 JSON，"
                         "如 {\"1\": [\"xlsx\", \"pdf\"]}，键=任务序号")
    ap.add_argument("--skill-dir-name", default="skills",
                    help="input_dir.skill_dir 取值（提交时 skill_download_path "
                         "的末段），默认 skills")
    ap.add_argument("--agent-md", action="append", default=None, metavar="<文件名>",
                    help="注入 main agent 的行为约束 md 文件名（可重复），"
                         "文件须位于数据根 agents/ 目录下；同时置 "
                         "input_dir.agent_dir")
    ap.add_argument("--agent-dir-name", default="agents",
                    help="input_dir.agent_dir 取值（提交时 agents_download_path "
                         "的末段），默认 agents")
    ap.add_argument("--task-out", default=str(DATA_ROOT / "task_configs"))
    ap.add_argument("--profile-out", default=str(DATA_ROOT / "test_profiles"))
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    xlsx = Path(args.xlsx)
    if not xlsx.is_file():
        raise SystemExit(f"任务清单不存在: {xlsx}")
    rows = _read_rows(xlsx)
    if not rows:
        raise SystemExit("任务清单中没有可用的「任务提示词」行")
    if args.limit > 0:
        rows = rows[:args.limit]
    rubrics_map = _load_json_arg(args.rubrics)
    skills_map = _load_json_arg(args.skills)

    batch = args.batch_id or f"task-{datetime.now():%y%m%d}"
    task_dir = Path(args.task_out)
    prof_root = Path(args.profile_out)
    for d in (task_dir, prof_root):
        if d.exists() and any(d.iterdir()) and not args.force:
            raise SystemExit(f"目标目录非空: {d}（--force 覆盖）")

    profile = DEFAULT_PROFILE
    if args.profile:
        profile = json.loads(Path(args.profile).read_text(encoding="utf-8"))

    # 数据盘：解包 rar，顶层目录名 = 场景名；行 -> 场景按 备注/简述 文本匹配
    rar = Path(args.rar)
    scenarios: dict[str, Path] = {}
    rar_tmp = None
    if rar.is_file() and not args.no_rar:
        rar_tmp = _extract_rar(rar)
        scenarios = {p.name: p for p in sorted(rar_tmp.iterdir()) if p.is_dir()}
    matched = {name: 0 for name in scenarios}

    task_dir.mkdir(parents=True, exist_ok=True)
    prof_root.mkdir(parents=True, exist_ok=True)
    for row in rows:
        tag = f"t{row['idx']:02d}"
        name = f"{batch}-{tag}"
        scen = next((s for s in scenarios if s in row["ref"]), None)
        files = [p.name for p in sorted(scenarios[scen].rglob("*")) if p.is_file()] \
            if scen else []

        env = prof_root / name
        env.mkdir(parents=True, exist_ok=True)
        (env / "user_profile.json").write_text(
            json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")

        # evaluator 评分材料：单文件随环境包上传，rubrics_ref / scoring_ref
        # 同时指向它（{user_profile_dir}/{user_dir.path}/ 下相对路径 +
        # JSON-Pointer 解引用，T05.4 / T05.5）
        if args.evaluator:
            rubrics = _rubrics_for(row["seq"], rubrics_map)
            (env / EVAL_FILE).write_text(
                json.dumps({"rubrics": rubrics, "scoring": _make_scoring(rubrics)},
                           ensure_ascii=False, indent=2),
                encoding="utf-8")

        map_file = None
        if scen:
            matched[scen] += 1
            data_dir = env / name
            shutil.copytree(scenarios[scen], data_dir / scen)
            map_file = "MAP_Linux.json"
            (env / map_file).write_text(
                json.dumps({scen: f"~/{scen}"}, ensure_ascii=False, indent=2),
                encoding="utf-8")

        # 任务专属技能（--skills 按任务序号映射；serper 为默认技能不列出）；
        # 行为约束 md（--agent-md，文件手写于数据根 agents/ 目录，批级生效）
        skills = skills_map.get(str(row["seq"]), [])
        agents = [{"name": "main", "config": list(args.agent_md or []),
                   "skills": skills, "system_prompt": None}]
        if args.evaluator:
            agents.append({"name": "evaluator", "config": [], "skills": [],
                           "system_prompt": None})

        query = {
            "agent_name": "main",
            "session_name": name,
            "text": _fix_prompt(row["prompt"], scen, files),
            "use_simulator": not args.no_simulator,
            "timeout": args.timeout,
        }
        if args.evaluator:
            query["evaluate"] = {
                "agent_name": "evaluator",
                "session_name": f"{name}-eval",
                "eval_step": 1,
                "to_simulator": True,
                "rubrics_ref": f"{EVAL_FILE}#/rubrics",
                "scoring_ref": f"{EVAL_FILE}#/scoring",
                "oracle_ref": None,
            }

        task = {
            "system": {"platform": ["linux"], "python": "3.12", "tools": []},
            "harness_type": "openclaw",
            "gateway_ws_url": "ws://127.0.0.1:18789/gateway",
            "gateway_timeout": args.timeout,
            "workspace_base": "/home/ma-user/.openclaw",
            "input_dir": {
                "skill_dir": args.skill_dir_name if skills else None,
                "agent_dir": (args.agent_dir_name if args.agent_md else None),
                "user_dir": {
                    "path": name,
                    "profile_file": "user_profile.json",
                    "map_file": map_file,
                },
            },
            "agents": agents,
            "queries": [query],
            "user_max_turn": args.user_max_turn,
            "simulator_config": "configs/user_proxy_model.json",
        }
        (task_dir / f"{name}.json").write_text(
            json.dumps(task, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"{name}: 数据盘={'有(' + scen + ')' if scen else '无'}"
              + (f"｜rubrics={len(rubrics)}条" if args.evaluator else "")
              + (f"｜skills={skills}" if skills else "")
              + (f"｜agent_md={list(args.agent_md)}" if args.agent_md else ""))

    if rar_tmp:
        shutil.rmtree(rar_tmp, ignore_errors=True)
    unused = [s for s, n in matched.items() if n == 0]
    if unused:
        print(f"[warn] 未匹配到任何行的场景目录: {unused}", file=sys.stderr)
    print(f"完成: {len(rows)} 个任务 → {task_dir} / {prof_root}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

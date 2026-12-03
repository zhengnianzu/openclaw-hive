#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""阶段二：task 提交。

登录平台 → obsutil 上传材料包 → 按取值优先级构造提交体 → POST /api/instances
→ 回读核验。创建与启动分离：默认只创建，--start 才启动。

创建前确认：POST 之前打印提交体与关键取值汇总（操作者/harness 配置方案与版本/
主模型/agents 模型/base_url/invite_code/上传清单/并发等），等待用户确认——
y 创建，其他中止；--yes 跳过确认（非交互环境必须 --yes，否则中止）。

实例名称：用户 --name > {业务类别}_{harness}_{任务名}_{YYMMDD}_{HHMM}——
业务类别经 --category 提供（生学|办公行业|PPT|小艺claw|记忆|多模态|管线测试，
未提供 --name 时必填并显式提示可选项）；任务名段默认用例目录名（--task-label
覆盖）；时间取创建时刻，每次失败重建自动刷新。

材料包扩展（按 task.json 实际引用自动探测，未引用时保持原行为）：
  - 技能引用（任一 input_dir.skill_dir / agents[].skills 非空）：
    按 task.json 引用到的技能名，从技能库（--skill-library，默认
    {数据根}/skills_library）逐个上传到 {obs_prefix}/{input_dir.skill_dir}/，
    提交体 skill_dir 填该桶内相对路径（末段与 input_dir.skill_dir 一致）；
    无本地暂存目录，技能库中缺失被引用技能时中止并显式提示。
  - evaluator（任一 queries[].evaluate 存在）：agents 中追加 evaluator 条目，
    与 user_simulator 各带 invite_code 由平台按 agent 申请 key（R01.3 / SOP 2.4）；
    evaluator 条目须含非空 provider 字段（R01.5，平台约定 local-evaluator），
    取值 --evaluator-provider > 最近实例，无来源时中止并显式提示需提供的参数。

OBS 材料目录版本化（平台缓存机制）：平台对 configs 路径有缓存——路径一致
不会下载更新后的数据，因此每次提交缺省上传到新的版本目录
{用户名}/{用例目录}/{vYYMMDDHHMM}（--data-version 可指定或复用），
且不删除旧版本目录（历史实例引用旧路径 + 可追溯）。材料未变仅重建实例时用
--skip-upload --data-version <已有版本> 复用已上传目录。

取值优先级（SOP 2.4）：用户主动提供 > 该用户最近一次创建的实例 > 默认值。
  invite_code / base_url：无默认值——用户未提供且无最近实例时直接报错要求补充；
  image_name：用户主动提供 > harness 默认镜像（GET /api/images 的 defaults 字段
  标记，平台已实现该功能）；不继承最近实例（避免上一 harness 的镜像被错误复用）；
  未标记默认时不传，由平台处理；
  harness 配置：默认方案的最新已发布版本（API 解析）；
  code_repo_id：openclaw-task/main（259）；
  queue_id：null；concurrent_num = task.json 数量。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent   # task-submit
DATA_ROOT = SKILL_DIR.parent                          # 数据根（用例目录）

DEFAULT_CODE_REPO = 259
# 实例名称业务类别枚举（实例名称格式：
# {业务类别}_{harness}_{任务名}_{YYMMDD}_{HHMM}）
NAME_CATEGORIES = ("生学", "办公行业", "PPT", "小艺claw", "记忆", "多模态", "管线测试")
OBSUTIL = "./obsutil/obsutil" if Path("./obsutil/obsutil").is_file() else "obsutil"


def http_json(platform: str, method: str, path: str, token: str = "",
              body: dict | None = None) -> dict:
    url = f"{platform}{path}"
    req = urllib.request.Request(url, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, data=data, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:400]
        raise SystemExit(f"HTTP {exc.code} {method} {url}\n{detail}")
    except Exception as exc:
        raise SystemExit(f"请求失败 {method} {url}: {exc}")


def login(platform: str, user: str, password: str) -> str:
    out = http_json(platform, "POST", "/api/auth/login",
                    body={"username": user, "password": password})
    token = out.get("access_token", "")
    if not token:
        raise SystemExit(f"登录失败: {out}")
    role = out.get("role", "")
    if role not in ("operator", "admin"):
        print(f"[warn] 角色 {role} 无创建实例权限（需 operator+）", file=sys.stderr)
    return token


def resolve_recent_instance(platform: str, token: str, user: str) -> dict:
    """该用户最近一次创建的实例的 create_params（不区分 harness、不区分状态）。"""
    rows = http_json(platform, "GET", "/api/instances", token)
    mine = [r for r in rows if r.get("created_by") == user]
    if not mine:
        return {}
    target = max(mine, key=lambda r: r.get("created_at") or "")
    return http_json(platform, "GET",
                     f"/api/instances/{target['id']}/create-params", token)


def resolve_default_harness_config(platform: str, token: str,
                                    harness: str) -> tuple[int, int, str, str]:
    """默认方案（is_default=1）的最新已发布版本
    → (config_id, version_id, 方案名, 版本号)。"""
    rows = http_json(platform, "GET", "/api/harness-configs", token)
    cfg = next((r for r in rows
                if r.get("is_default") and r.get("harness_type") == harness), None)
    if not cfg:
        raise SystemExit(f"未找到 {harness} 的默认 harness 配置方案")
    versions = http_json(platform, "GET",
                         f"/api/harness-configs/{cfg['id']}/versions", token)
    published = [v for v in versions if v.get("status") == "published"]
    if not published:
        raise SystemExit(f"方案 {cfg['name']} 没有已发布版本")
    latest = max(published, key=lambda v: v["id"])
    return cfg["id"], latest["id"], cfg.get("name") or "", latest.get("version") or ""


def describe_harness_config(platform: str, token: str,
                            cfg_id: int, ver_id: int) -> tuple[str, str]:
    """按 id 回查方案名与版本号（用户指定 id 时用于确认信息展示）。"""
    rows = http_json(platform, "GET", "/api/harness-configs", token)
    cfg = next((r for r in rows if r.get("id") == cfg_id), {})
    name = cfg.get("name") or f"方案{cfg_id}"
    label = str(ver_id)
    try:
        versions = http_json(platform, "GET",
                             f"/api/harness-configs/{cfg_id}/versions", token)
        v = next((x for x in versions if x.get("id") == ver_id), {})
        label = v.get("version") or label
    except SystemExit:
        pass
    return name, label


def resolve_recommended_image(platform: str, token: str, harness: str):
    """harness 默认镜像（平台已实现该标记）：GET /api/images，取
    defaults 字段含该 harness 的镜像的 address（如 openclaw-tui →
    openclaw:26.10.6-20261102）；未标记默认时不传 image_name，由平台处理。
    注意：不从最近实例继承镜像——上一实例的镜像可能不匹配本批 harness。"""
    try:
        rows = http_json(platform, "GET", "/api/images", token)
    except Exception:
        return None
    hit = next((r for r in rows if harness in (r.get("defaults") or [])), None)
    return (hit.get("address") or hit.get("name")) if hit else None


def confirm_create(skip: bool) -> bool:
    """创建前确认：--yes 直接通过；非交互 stdin 须 --yes；交互输入 y/yes 通过。"""
    if skip:
        return True
    try:
        interactive = sys.stdin.isatty()
    except Exception:
        interactive = False
    if not interactive:
        print("非交互环境：请核对上方汇总后加 --yes 重新执行（--dry-run 仅查看）",
              file=sys.stderr)
        return False
    try:
        ans = input("确认创建实例？输入 y 创建，其他任意键中止: ").strip().lower()
    except EOFError:
        return False
    return ans in ("y", "yes")


def configure_obs(bucket: str) -> None:
    """上传前配置 OBS，并验证目标桶可访问。"""
    config_cmd = [
        OBSUTIL, "config",
        "-i=HPUAEGWMKUI3IZO3HKL0",
        "-k=kuKJHgufvXcXNw7AFgRBFVsKsMCGD0pPFMSB12Tt",
        "-e=http://obs.cn-east-4.myhuaweicloud.com",
    ]
    rc = subprocess.run(config_cmd, capture_output=True, text=True)
    if rc.returncode != 0:
        raise SystemExit(f"obsutil 配置失败:\n{(rc.stderr or rc.stdout)[:400]}")
    verify_cmd = [OBSUTIL, "ls", "-d", f"{bucket.rstrip('/')}/"]
    rc = subprocess.run(verify_cmd, capture_output=True, text=True)
    if rc.returncode != 0:
        raise SystemExit(f"OBS 连通性验证失败: {' '.join(verify_cmd)}\n"
                         f"{(rc.stderr or rc.stdout)[:400]}")
    print(f"OBS 配置及连通性验证通过: {bucket.rstrip('/')}/")


def obs_copy(local: Path, bucket: str, prefix: str) -> None:
    cmd = [OBSUTIL, "cp", str(local), f"{bucket}/{prefix}",
           "-r", "-f"]
    rc = subprocess.run(cmd, capture_output=True, text=True)
    if rc.returncode != 0:
        raise SystemExit(f"obsutil 上传失败: {' '.join(cmd)}\n"
                         f"{(rc.stderr or rc.stdout)[:400]}")
    print(f"已上传: {local.name} → {bucket}/{prefix}/{local.name}/")


def obs_copy_file(local: Path, bucket: str, dest_dir: str) -> None:
    """单文件上传：目标为目录（尾斜杠），落地 {dest_dir}/{文件名}。"""
    dest = f"{bucket}/{dest_dir}".rstrip("/") + "/"
    cmd = [OBSUTIL, "cp", str(local), dest, "-f"]
    rc = subprocess.run(cmd, capture_output=True, text=True)
    if rc.returncode != 0:
        raise SystemExit(f"obsutil 上传失败: {' '.join(cmd)}\n"
                         f"{(rc.stderr or rc.stdout)[:400]}")
    print(f"已上传: {local.name} → {dest}{local.name}")


def obs_file_count(bucket: str, prefix: str, folder: str) -> int:
    rc = subprocess.run([OBSUTIL, "ls", "-s", f"{bucket}/{prefix}/{folder}/"],
                        capture_output=True, text=True)
    m = re.search(r"File number:\s*(\d+)", rc.stdout or "")
    return int(m.group(1)) if m else -1


def scan_task_refs(task_dir: Path) -> dict:
    """扫描 task_configs/*.json，返回材料引用情况：

    {"use_skill", "use_eval", "skill_names"(被引用技能名集合),
     "skill_dir_name"(input_dir.skill_dir),
     "use_md", "md_files"(agents[].config 引用的 md 名集合),
     "agent_dir_name"(input_dir.agent_dir)}

    - 引用技能：任一 input_dir.skill_dir 非空，或任一 agents[].skills 非空。
      此时须把被引用的技能（从技能库 skills_library/ 中取）上传到 OBS 的
      {prefix}/{skill_dir} 目录，并在提交体中填 skill_dir（末段须与
      input_dir.skill_dir 一致）。
    - 引用 agent md：任一 input_dir.agent_dir 非空，或任一 agents[].config
      非空。行为约束 md 文件手写于数据根 agents/ 目录，须把被引用的 md
      上传到 {prefix}/{agent_dir}，并在提交体中填 agent_dir（末段须与
      input_dir.agent_dir 一致）。
    - 启用 evaluator：任一 queries[].evaluate 存在
      （R01.3：evaluate.agent_name 须为 user_proxy_model.json 的 key，
       即提交体 agents 中须有同名条目并各带 invite_code 申请 key）。
    JSON 解析失败的文件跳过（T0.2 由校验阶段把关）。
    """
    refs = {"use_skill": False, "use_eval": False, "skill_names": set(),
            "skill_dir_name": "", "use_md": False, "md_files": set(),
            "agent_dir_name": ""}
    for f in task_dir.glob("*.json"):
        try:
            cfg = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        sd = (cfg.get("input_dir") or {}).get("skill_dir")
        if sd:
            refs["use_skill"] = True
            refs["skill_dir_name"] = refs["skill_dir_name"] or str(sd)
        ad = (cfg.get("input_dir") or {}).get("agent_dir")
        if ad:
            refs["use_md"] = True
            refs["agent_dir_name"] = refs["agent_dir_name"] or str(ad)
        for a in cfg.get("agents") or []:
            if a.get("skills"):
                refs["use_skill"] = True
                refs["skill_names"] |= set(a["skills"])
            if a.get("config"):
                refs["use_md"] = True
                refs["md_files"] |= set(a["config"])
        if any(q.get("evaluate") for q in cfg.get("queries") or []):
            refs["use_eval"] = True
    return refs


def main() -> int:
    ap = argparse.ArgumentParser(description="阶段二：task 提交")
    ap.add_argument("--user", required=True)
    ap.add_argument("--password", required=True)
    ap.add_argument("--harness", default="openclaw")
    ap.add_argument("--platform", default="http://115.120.48.151:8087")
    ap.add_argument("--bucket", default="obs://s3-asset-b-hd-cce-aifm-nlp-exp")
    ap.add_argument("--obs-prefix", default=None,
                    help="桶内前缀（整体覆盖，显式指定时不再自动加版本段）")
    ap.add_argument("--data-version", default=None,
                    help="OBS 材料版本目录名：平台按路径缓存，每次新数据须新目录；"
                         "默认 v{YYMMDDHHMM}；--skip-upload 复用已上传目录时须指定")
    ap.add_argument("--task-dir", default=str(DATA_ROOT / "task_configs"))
    ap.add_argument("--profile-dir", default=str(DATA_ROOT / "test_profiles"))
    ap.add_argument("--skill-library", default=str(DATA_ROOT / "skills_library"),
                    help="技能库目录；task.json 引用技能时按引用逐个上传"
                         "（无需拷贝暂存目录）")
    ap.add_argument("--agent-dir", default=str(DATA_ROOT / "agents"),
                    help="agent md 源目录（行为约束 md 手写于此）；"
                         "task.json 引用 agent md 时按引用上传")
    # 默认值逐项覆盖
    ap.add_argument("--name", default=None,
                    help="实例名称；缺省按 {业务类别}_{harness}_{任务名}_{YYMMDD}_{HHMM} 生成")
    ap.add_argument("--category", default=None,
                    help=f"实例名称业务类别，可选：{'|'.join(NAME_CATEGORIES)}；"
                         "未提供 --name 时必填")
    ap.add_argument("--task-label", default=None,
                    help="实例名称中的任务名段；默认用例目录名")
    ap.add_argument("--task-name", default=None)
    ap.add_argument("--model-id", default=None)
    ap.add_argument("--agents-model-id", default=None,
                    help="user_simulator/evaluator 模型；默认继承最近实例"
                         "（agent 模型 > 主模型），无最近实例时回落主模型")
    ap.add_argument("--evaluator-provider", default=None,
                    help="evaluator 条目的 provider 字段（启用 evaluator 时必填）；"
                         "平台约定取值 local-evaluator；未提供且无可继承的"
                         "最近实例时中止并显式提示")
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--image", default=None)
    ap.add_argument("--invite-code", default=None)
    ap.add_argument("--code-repo-id", type=int, default=None)
    ap.add_argument("--harness-config-id", type=int, default=None)
    ap.add_argument("--harness-config-version-id", type=int, default=None)
    ap.add_argument("--concurrent", type=int, default=None)
    ap.add_argument("--traj", default=None)
    ap.add_argument("--max-ttl", type=int, default=36000)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--yes", action="store_true",
                    help="跳过创建前确认（非交互环境必须）")
    ap.add_argument("--skip-upload", action="store_true")
    ap.add_argument("--start", action="store_true")
    args = ap.parse_args()

    # 实例名称：业务类别校验（不依赖平台，尽早失败并显式提示可选项）
    if args.category and args.category not in NAME_CATEGORIES:
        raise SystemExit(f"--category={args.category!r} 无效，"
                         f"可选：{'|'.join(NAME_CATEGORIES)}")
    if not args.name and not args.category:
        raise SystemExit(
            "实例名称缺少业务类别：请通过 --category 提供"
            f"（可选：{'|'.join(NAME_CATEGORIES)}），或用 --name 自定义完整实例名称")

    task_dir, profile_dir = Path(args.task_dir), Path(args.profile_dir)
    skill_lib = Path(args.skill_library)
    agent_src = Path(args.agent_dir)
    n_tasks = len(list(task_dir.glob("*.json")))
    if not n_tasks:
        raise SystemExit(f"task_configs 为空: {task_dir}")
    refs = scan_task_refs(task_dir)
    use_skill, use_eval = refs["use_skill"], refs["use_eval"]
    skill_names, skill_dir_name = refs["skill_names"], refs["skill_dir_name"]
    use_md, md_files, agent_dir_name = refs["use_md"], refs["md_files"], refs["agent_dir_name"]
    if use_skill and not skill_dir_name:
        raise SystemExit("task.json 引用技能，但 input_dir.skill_dir 为空")
    if use_skill:
        missing = [s for s in sorted(skill_names)
                   if not (skill_lib / s).is_dir()]
        if missing:
            raise SystemExit(f"技能库 {skill_lib} 中未找到被引用的技能: {missing}"
                              "（技能名须为技能库下的文件夹名）")
        print(f"检测到技能引用: 从技能库 {skill_lib} 按引用上传 "
              f"{sorted(skill_names)} → skill_dir={skill_dir_name!r}")
    if use_md and not agent_dir_name:
        raise SystemExit("task.json 引用 agent md，但 input_dir.agent_dir 为空")
    if use_md:
        missing_md = [m for m in sorted(md_files)
                      if not (agent_src / m).is_file()]
        if missing_md:
            raise SystemExit(f"agent md 源目录 {agent_src} 中未找到被引用的文件: "
                             f"{missing_md}（行为约束 md 须手写于该目录下）")
        print(f"检测到 agent md 引用: 从 {agent_src} 按引用上传 "
              f"{sorted(md_files)} → agent_dir={agent_dir_name!r}")
    if use_eval:
        print("检测到 evaluate 块: agents 中补充 evaluator 条目（各带 invite_code）")
    # OBS 材料目录版本化（平台缓存机制）：路径一致不会下载更新后的数据，
    # 每次提交缺省上传到新的版本目录；--obs-prefix 显式指定时整体覆盖；
    # --skip-upload 须配合 --data-version / --obs-prefix 指向已上传的目录
    if args.obs_prefix:
        prefix = args.obs_prefix.strip("/")
    else:
        version = args.data_version or f"v{datetime.now():%y%m%d%H%M}"
        prefix = f"{args.user}/{DATA_ROOT.name}/{version}"
    if args.skip_upload and not (args.obs_prefix or args.data_version):
        raise SystemExit(
            "--skip-upload 须配合 --data-version 或 --obs-prefix 指向已上传的"
            "材料目录：平台按 OBS 路径缓存，缺省每次提交都会生成新的版本目录，"
            "不指定则新实例将指向空目录")
    print(f"OBS 材料目录（版本化，新数据须新目录、旧目录不删除）: {prefix}")

    # ---- ① 登录 + 按优先级取值：用户 > 最近一次创建的实例 > 默认 ----
    token = login(args.platform, args.user, args.password)
    recent = resolve_recent_instance(args.platform, token, args.user)
    model_id = args.model_id or recent.get("model_id") or ""
    # invite_code / base_url 无默认值：用户未提供且最近实例也没有 → 报错要求补充
    invite = args.invite_code or recent.get("invite_code") or ""
    base_url = args.base_url or recent.get("model_base_url") or ""
    # evaluator provider（R01.5）：启用 evaluator 时必填，平台约定 local-evaluator；
    # 取值：用户提供 > 最近实例 evaluator 的 provider，无来源 → 显式提示补充
    ev_provider = args.evaluator_provider or next(
        (a.get("provider") for a in (recent.get("agents") or [])
         if a.get("name") == "evaluator" and a.get("provider")), None)
    # 必填项显式提示：逐项列出「缺什么 / 用哪个参数提供」
    required = [("invite_code", invite, "--invite-code"),
                ("base_url", base_url, "--base-url"),
                ("evaluator provider（启用 evaluator 时）", ev_provider,
                 "--evaluator-provider（平台约定取值 local-evaluator）")]
    missing = [(n, flag) for n, v, flag in required if not v
               and (n != "evaluator provider（启用 evaluator 时）" or use_eval)]
    if missing:
        raise SystemExit(
            "缺少必需项（用户未提供，且无可继承的最近实例，无默认值）：\n"
            + "\n".join(f"  - {n}: 请通过 {flag} 主动提供" for n, flag in missing))
    # image_name：用户主动提供 > harness 默认镜像（/api/images 的 defaults 标记）；
    # 不继承最近实例（上一实例的镜像可能不匹配本批 harness）；
    # 未标记默认时不传，由平台按默认处理
    image = args.image or resolve_recommended_image(args.platform, token,
                                                    args.harness)
    image_src = ("用户提供" if args.image
                 else f"harness 默认镜像（{args.harness}）" if image
                 else "未标记默认，不传（平台处理）")
    # user_simulator/evaluator 模型：用户指定 > 最近实例的 user_simulator 模型
    # > 最近实例主模型 > 主模型兜底
    sim_recent = next((a for a in (recent.get("agents") or [])
                       if a.get("name") == "user_simulator"), {})
    agents_model = (args.agents_model_id or sim_recent.get("model")
                    or recent.get("model_id") or model_id)
    code_repo = args.code_repo_id or DEFAULT_CODE_REPO
    hc_id = args.harness_config_id
    hc_ver = args.harness_config_version_id
    hc_name = hc_label = None
    hc_src = "默认方案最新已发布"
    if hc_id is None or hc_ver is None:
        d_id, d_ver, d_name, d_label = resolve_default_harness_config(
            args.platform, token, args.harness)
        hc_id, hc_ver = hc_id or d_id, hc_ver or d_ver
        hc_name, hc_label = d_name, d_label
    if hc_name is None:
        hc_name, hc_label = describe_harness_config(args.platform, token,
                                                    hc_id, hc_ver)
        hc_src = "用户指定"
    suffix_keys = bool(recent.get("suffix_api_keys", True))
    proxy_enable = bool(recent.get("proxy_enable", True))
    print(f"取值: model={model_id!r} agents_model={agents_model!r} "
          f"base_url={base_url!r} invite_code={invite[:8]}...")
    print(f"image: {image or '（未指定）'}（{image_src}）")
    print(f"harness 配置: 方案 {hc_name}({hc_id}) / 版本 {hc_label}({hc_ver})"
          f"（{hc_src}）")

    # ---- ③ 构造提交体（先于上传与创建，便于创建前确认） ----
    # 实例名称：用户 --name > {业务类别}_{harness}_{任务名}_{YYMMDD}_{HHMM}
    # （时间取创建时刻，每次失败重建自动刷新）
    ts = datetime.now()
    if args.name:
        name = args.name
    else:
        task_label = re.sub(r"[\s/]+", "", args.task_label or DATA_ROOT.name)
        name = f"{args.category}_{args.harness}_{task_label}_{ts:%y%m%d}_{ts:%H%M}"
    task_name = args.task_name or f"{args.user}{ts:%y%m%d%H%M}"
    task_name = re.sub(r"[\s/]+", "", task_name)[:30]
    api_type = "" if args.harness == "taichu" else "openai-completions"
    # agents：user_simulator 必带；启用 evaluator（任一 queries[].evaluate）时
    # 追加同名条目，各带 invite_code 由平台按 agent 申请 key（SOP 2.4）；
    # user_simulator/evaluator 模型用 agents_model（可与主模型不同）
    agents_list = [{
        "name": "user_simulator",
        "model": agents_model,
        "provider": "",
        "base_url": base_url,
        "api_key": "",
        "api": api_type or "openai-completions",
        "invite_code": invite,
    }]
    if use_eval:
        agents_list.append({
            "name": "evaluator",
            "model": agents_model,
            "provider": ev_provider,      # R01.5：必填，无默认值（显式提示提供）
            "base_url": base_url,
            "api_key": "",
            "api": api_type or "openai-completions",
            "invite_code": invite,
        })
    payload = {
        "name": name,
        "task_name": task_name,
        # task.json 引用技能时填技能目录桶内相对路径（末段与
        # input_dir.skill_dir 一致），否则留空
        "skill_dir": f"{prefix}/{skill_dir_name}" if use_skill else "",
        "default_skills": "",
        # task.json 引用 agent md 时填 md 目录桶内相对路径（末段与
        # input_dir.agent_dir 一致），否则留空
        "agent_dir": f"{prefix}/{agent_dir_name}" if use_md else "",
        "user_config_dir": f"{prefix}/{task_dir.name}",
        "user_profile_dir": f"{prefix}/{profile_dir.name}",
        "concurrent_num": args.concurrent or n_tasks,
        "image_name": image,
        "traj_save_path": args.traj or f"{args.harness}_trajs/{args.user}_{DATA_ROOT.name}",
        "start_index": 0, "total_num": 0,
        "max_ttl_second": args.max_ttl,
        "model_api_key": "",
        "model_base_url": base_url,
        "model_id": model_id,
        "model_api_type": api_type,
        "suffix_api_keys": suffix_keys,
        "proxy_enable": proxy_enable,
        "user_proxy_model_name": "", "user_proxy_api_key": "",
        "user_proxy_base_url": "",
        "agents": agents_list,
        "harness_type": args.harness,
        "code_repo_id": code_repo,
        "invite_code": invite,
        "harness_config_id": hc_id,
        "harness_config_version_id": hc_ver,
        "sandbox_config_id": 0,
        "copy_complete_from": None,
        "queue_id": None,
    }
    shown = json.dumps({**payload,
                        "agents": [{**a, "api_key": "***"} for a in agents_list]},
                       ensure_ascii=False, indent=2)
    print(f"提交体（{n_tasks} 个任务）:\n{shown}")

    if args.dry_run:
        print("[dry-run] 跳过确认、上传与创建")
        return 0

    # ---- 创建前确认：返回关键取值汇总，便于用户调整修改 ----
    prof_n = sum(1 for p in profile_dir.rglob("*") if p.is_file())
    skill_n = sum(1 for s in skill_names for p in (skill_lib / s).rglob("*")
                  if p.is_file()) if use_skill else 0
    md_n = len(md_files) if use_md else 0
    upload_note = (f"跳过上传（--skip-upload），材料应已在 OBS: {prefix}"
                   if args.skip_upload else
                   f"将上传 → {args.bucket}/{prefix}/: task_configs({n_tasks}) "
                   f"test_profiles({prof_n})"
                   + (f" skills({skill_n})" if use_skill else "")
                   + (f" agent_md({md_n})" if use_md else ""))
    print(
        "\n=========== 创建实例前确认 ===========\n"
        f"操作者: {args.user}    实例名: {name}    task_name: {task_name}\n"
        f"harness: {args.harness}    配置: {hc_name}({hc_id}) / 版本 "
        f"{hc_label}({hc_ver})\n"
        f"主模型: {model_id}    user_simulator/evaluator 模型: {agents_model}\n"
        + (f"evaluator provider: {ev_provider}\n" if use_eval else "")
        + f"base_url: {base_url}    invite_code: {invite[:8]}...    "
        f"image: {image or '（未指定）'}（{image_src}）\n"
        f"{upload_note}\n"
        f"任务数/并发: {n_tasks}/{payload['concurrent_num']}    "
        f"traj_save_path: {payload['traj_save_path']}    "
        f"max_ttl: {args.max_ttl}s"
        + (f"    skill_dir: {payload['skill_dir']}" if use_skill else "")
        + (f"    agent_dir: {payload['agent_dir']}" if use_md else "") + "\n"
        "可调整后重试: --model-id / --agents-model-id / --evaluator-provider / "
        "--base-url / --invite-code / --image /\n"
        "  --harness-config-id / --harness-config-version-id / --concurrent / "
        "--traj / --name / --task-name / --obs-prefix / --skill-library\n"
        "=======================================")
    if not confirm_create(args.yes):
        raise SystemExit("已中止创建。按上方提示调整参数后重新执行。")

    # ---- ② 上传 OBS ----
    if not args.skip_upload:
        configure_obs(args.bucket)
        for d in (task_dir, profile_dir):
            obs_copy(d, args.bucket, prefix)
        # 技能：按 task.json 引用从技能库逐个上传，落地 {prefix}/{skill_dir_name}/{技能}/
        if use_skill:
            for s in sorted(skill_names):
                obs_copy(skill_lib / s, args.bucket,
                         f"{prefix}/{skill_dir_name}")
        # agent md：按 task.json 引用从源目录逐个上传（单文件，尾斜杠落地）
        if use_md:
            for m in sorted(md_files):
                obs_copy_file(agent_src / m, args.bucket,
                              f"{prefix}/{agent_dir_name}")
        checks = [("task_configs", task_dir), ("test_profiles", profile_dir)]
        for folder, local in checks:
            local_n = sum(1 for p in local.rglob("*") if p.is_file())
            remote_n = obs_file_count(args.bucket, prefix, folder)
            print(f"核对 {folder}: 本地 {local_n} / 远端 {remote_n}")
            if remote_n < local_n:
                raise SystemExit(f"远端文件数少于本地: {folder}")
        if use_skill:
            local_n = skill_n
            remote_n = obs_file_count(args.bucket, prefix, skill_dir_name)
            print(f"核对 {skill_dir_name}（技能 {sorted(skill_names)}）: "
                  f"本地 {local_n} / 远端 {remote_n}")
            if remote_n < local_n:
                raise SystemExit(f"远端文件数少于本地: {skill_dir_name}")
        if use_md:
            remote_n = obs_file_count(args.bucket, prefix, agent_dir_name)
            print(f"核对 {agent_dir_name}（agent md {sorted(md_files)}）: "
                  f"本地 {md_n} / 远端 {remote_n}")
            if remote_n < md_n:
                raise SystemExit(f"远端文件数少于本地: {agent_dir_name}")

    # ---- ④ 创建 + 回读核验 ----
    inst = http_json(args.platform, "POST", "/api/instances", token, payload)
    iid = inst.get("id", "")
    print(f"已创建实例: {iid} 状态 {inst.get('status')}")
    back = http_json(args.platform, "GET",
                     f"/api/instances/{iid}/create-params", token)
    problems = []
    if back.get("user_config_dir") != payload["user_config_dir"]:
        problems.append("user_config_dir 不一致")
    if back.get("user_profile_dir") != payload["user_profile_dir"]:
        problems.append("user_profile_dir 不一致")
    if back.get("skill_dir") != payload["skill_dir"]:
        problems.append(f"skill_dir 不一致（回读 {back.get('skill_dir')!r}）")
    if back.get("agent_dir") != payload["agent_dir"]:
        problems.append(f"agent_dir 不一致（回读 {back.get('agent_dir')!r}）")
    back_agents = back.get("agents") or []
    back_names = [a.get("name") for a in back_agents]
    if "user_simulator" not in back_names:
        problems.append("回读 agents 缺少 user_simulator")
    if use_eval and "evaluator" not in back_names:
        problems.append("回读 agents 缺少 evaluator（R01.3 将失败）")
    if use_eval:
        back_ev = next((a for a in back_agents
                        if a.get("name") == "evaluator"), {})
        if not back_ev.get("provider"):
            problems.append("回读 evaluator 缺少非空 provider 字段（R01.5）")
    sim = next((a for a in back_agents if a.get("name") == "user_simulator"), {})
    if sim.get("name") == "user_simulator" and "provider" in sim \
            and sim.get("provider"):
        problems.append("user_simulator 含 provider 字段（R01.4）")
    print("回读核验: " + ("发现问题: " + "; ".join(problems) if problems else "通过"))
    if problems:
        print(f"按实例处置约定不删除实例：可先 POST {args.platform}/api/instances/"
              f"{iid}/stop 将其置为已停止，调整参数后重新提交创建新实例。")
        return 1

    if args.start:
        out = http_json(args.platform, "POST", f"/api/instances/{iid}/start", token)
        print(f"已启动: {json.dumps(out, ensure_ascii=False)[:200]}")
    else:
        print(f"启动（另行执行）: POST {args.platform}/api/instances/{iid}/start")
    return 0


if __name__ == "__main__":
    sys.exit(main())

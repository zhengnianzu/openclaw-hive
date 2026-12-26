import os
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from ..core.database import get_connection
from ..core.security import get_current_user, require_operator
from ..models.code_repo import (
    CodeRepoCreate,
    CodeRepoInfo,
    CodeRepoInputCreate,
    CodeRepoInputInfo,
    CodeRepoInputValidate,
    CodeRepoTagCreate,
    CodeRepoTagInfo,
    CodeRepoUpdate,
    check_input_yaml,
)
from ..services.code_repo_sync import (
    browse_root,
    ensure_repo_ready,
    is_git,
    is_syncing,
    repo_status,
    resolve_remote_head,
)

router = APIRouter(prefix="/api/code-repos", tags=["code-repos"])


@router.get("", response_model=List[CodeRepoInfo])
def list_code_repos(
    tag: Optional[str] = Query(None, description="按标签精确筛选"),
    version: Optional[str] = Query(None, description="按版本模糊搜索"),
    id: Optional[str] = Query(None, description="按 ID 精确筛选（数字）"),
    user: dict = Depends(get_current_user),
):
    sql = ("SELECT r.*, (SELECT COUNT(*) FROM code_repo_inputs i WHERE i.repo_id = r.id) "
           "AS input_version_count FROM code_repos r")
    where, params = [], []
    if tag:
        where.append("tag = ?")
        params.append(tag.strip())
    if version:
        where.append("version LIKE ?")
        params.append(f"%{version.strip()}%")
    if id and id.strip():
        # 逐字符校验而不是 int() 兜异常：非数字时给出明确报错，
        # 而不是 422 的结构化错误（前端拦截器只取 detail 字符串）。
        if not id.strip().isdigit():
            raise HTTPException(status_code=400, detail="代码仓 ID 必须是数字")
        where.append("id = ?")
        params.append(int(id.strip()))
    if where:
        sql += " WHERE " + " AND ".join(where)
    # 默认代码仓置顶：is_default DESC 让唯一那条默认记录排最前，其余仍按时间倒序。
    # 排序放在 SQL 而不是前端，因为列表是后端分页的（前端只切当前页），
    # 前端排序只能作用于当前页，置顶会失效。
    sql += " ORDER BY is_default DESC, created_at DESC"
    with get_connection() as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
    # 顺带把「是否正在同步」带上：前端据此在状态列显示「同步中」。
    # 只探 git 仓 —— OBS 仓没有同步态，逐个试也会平白建出一堆锁文件。
    out = []
    for r in rows:
        item = dict(r)
        item["syncing"] = is_git(item) and is_syncing(item)
        out.append(item)
    return out


@router.post("", response_model=CodeRepoInfo)
def create_code_repo(req: CodeRepoCreate, user: dict = Depends(require_operator)):
    input_yaml = _input_yaml_or_400(req.input_yaml)
    with get_connection() as conn:
        existing = conn.execute(
            "SELECT id FROM code_repos WHERE name = ? AND version = ?",
            (req.name.strip(), req.version.strip()),
        ).fetchone()
        if existing:
            raise HTTPException(status_code=400, detail=f"代码仓 {req.name.strip()} 版本 {req.version.strip()} 已存在")
        cursor = conn.execute(
            "INSERT INTO code_repos (name, obs_path, version, description, main_python_file, tag, is_default, "
            "source_type, repo_url, branch, subdir, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)",
            (req.name.strip(), req.obs_path.strip(), req.version.strip(), req.description.strip(),
             req.main_python_file.strip(), _check_tag(conn, req.tag),
             req.source_type, req.repo_url.strip(), req.branch.strip(), req.subdir.strip().strip("/"),
             user["username"]),
        )
        if req.is_default:
            _set_default_repo(conn, cursor.lastrowid)
        if input_yaml:
            _add_input_version(conn, cursor.lastrowid, input_yaml, "新建代码仓时填写",
                               user["username"], set_default=True)
    return _repo_row(cursor.lastrowid)


def _input_yaml_or_400(text):
    try:
        return check_input_yaml(text)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _set_default_repo(conn, repo_id: int) -> None:
    """全局默认代码仓唯一: 设新默认前先清掉旧默认。"""
    conn.execute("UPDATE code_repos SET is_default = 0 WHERE is_default = 1 AND id != ?", (repo_id,))
    conn.execute("UPDATE code_repos SET is_default = 1 WHERE id = ?", (repo_id,))


def _check_tag(conn, value: str) -> str:
    """标签必须是字典表里已有的值（空串表示未归类）。

    不做「不存在就自动建」—— 否则一个拼写错误会悄悄长出一个新标签，
    字典表就失去了统一口径的意义。新标签走显式的 POST /tags。
    """
    tag = (value or "").strip()
    if not tag:
        return ""
    if not conn.execute("SELECT 1 FROM code_repo_tags WHERE name = ?", (tag,)).fetchone():
        raise HTTPException(status_code=400, detail=f"标签 {tag} 不存在，请先创建")
    return tag


@router.get("/tags", response_model=List[CodeRepoTagInfo])
def list_code_repo_tags(user: dict = Depends(get_current_user)):
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM code_repo_tags ORDER BY name").fetchall()
    return [dict(r) for r in rows]


@router.post("/tags", response_model=CodeRepoTagInfo)
def create_code_repo_tag(req: CodeRepoTagCreate, user: dict = Depends(require_operator)):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="标签名不能为空")
    with get_connection() as conn:
        if conn.execute("SELECT 1 FROM code_repo_tags WHERE name = ?", (name,)).fetchone():
            raise HTTPException(status_code=400, detail=f"标签 {name} 已存在")
        cursor = conn.execute(
            "INSERT INTO code_repo_tags (name, created_by) VALUES (?, ?)",
            (name, user["username"]),
        )
        row = conn.execute("SELECT * FROM code_repo_tags WHERE id = ?", (cursor.lastrowid,)).fetchone()
    return dict(row)


@router.delete("/tags/{tag_id}")
def delete_code_repo_tag(tag_id: int, user: dict = Depends(require_operator)):
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM code_repo_tags WHERE id = ?", (tag_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="标签不存在")
        used = conn.execute(
            "SELECT COUNT(*) AS cnt FROM code_repos WHERE tag = ?", (row["name"],)
        ).fetchone()["cnt"]
        if used:
            raise HTTPException(status_code=400, detail=f"标签 {row['name']} 仍被 {used} 个代码仓使用，无法删除")
        conn.execute("DELETE FROM code_repo_tags WHERE id = ?", (tag_id,))
    return {"detail": "已删除"}


@router.patch("/{repo_id}", response_model=CodeRepoInfo)
def update_code_repo(repo_id: int, req: CodeRepoUpdate, user: dict = Depends(require_operator)):
    """允许改来源地址 / main_python_file / description / tag，但不允许改 name / version / source_type。

    name+version 决定了 code/src/{name}/{version} 与 code/tar/{name}/{version} 两个目录，
    实例配置里的 main_code_tar 也是这么拼的（见 instances.py 的代码仓分支）。改了会让
    已经下载/打包好的产物对不上，所以要换名称或版本应当新建一条记录。source_type 同理：
    两种来源的目录规则不同（git 多一层 commit），切换会让存量产物对不上。

    只拼请求里实际给了的字段，避免「只改描述」把 obs_path 一起覆盖掉。
    """
    sets, params = [], []
    if req.repo_url is not None:
        sets.append("repo_url = ?")
        params.append(req.repo_url.strip())
    if req.branch is not None:
        sets.append("branch = ?")
        params.append(req.branch.strip())
    if req.subdir is not None:
        sets.append("subdir = ?")
        params.append(req.subdir.strip().strip("/"))
    if req.main_python_file is not None:
        main_py = req.main_python_file.strip()
        if not main_py:
            raise HTTPException(status_code=400, detail="入口文件不能为空")
        sets.append("main_python_file = ?")
        params.append(main_py)
    if req.description is not None:
        sets.append("description = ?")
        params.append(req.description.strip())

    with get_connection() as conn:
        row = conn.execute("SELECT * FROM code_repos WHERE id = ?", (repo_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="代码仓不存在")
        # 「地址不能清空」的判据要看来源：obs 仓离了 obs_path 没法下载，
        # 但 git 仓的 obs_path 本就该是空的，不能照搬原来的非空校验。
        if req.obs_path is not None:
            obs_path = req.obs_path.strip()
            if not obs_path and not is_git(dict(row)):
                raise HTTPException(status_code=400, detail="OBS路径不能为空")
            sets.append("obs_path = ?")
            params.append(obs_path)
        if req.repo_url is not None and not req.repo_url.strip() and is_git(dict(row)):
            raise HTTPException(status_code=400, detail="仓库地址不能为空")
        if req.tag is not None:
            sets.append("tag = ?")
            params.append(_check_tag(conn, req.tag))
        if req.enabled is not None:
            sets.append("enabled = ?")
            params.append(1 if req.enabled else 0)
        if req.default_input_version is not None:
            if not conn.execute("SELECT 1 FROM code_repo_inputs WHERE repo_id = ? AND version = ?",
                                (repo_id, req.default_input_version)).fetchone():
                raise HTTPException(status_code=400,
                                    detail=f"input.yaml 版本 v{req.default_input_version} 不存在")
            sets.append("default_input_version = ?")
            params.append(req.default_input_version)
        if sets:
            conn.execute(
                f"UPDATE code_repos SET {', '.join(sets)} WHERE id = ?",
                (*params, repo_id),
            )
        if req.is_default is not None:
            if req.is_default:
                _set_default_repo(conn, repo_id)
            else:
                conn.execute("UPDATE code_repos SET is_default = 0 WHERE id = ?", (repo_id,))
    return _repo_row(repo_id)


def _repo_row(repo_id: int) -> dict:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT r.*, (SELECT COUNT(*) FROM code_repo_inputs i WHERE i.repo_id = r.id) "
            "AS input_version_count FROM code_repos r WHERE r.id = ?", (repo_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="代码仓不存在")
    return dict(row)


# ── input.yaml 版本 ──
#
# 每份代码可以有多份 input.yaml（v1、v2…），只增不改：流水线模板引用的是版本号，
# 建实例时再快照内容，所以改一个已存版本会让「同一个 v2」在不同实例里含义不同。
# 要改就另存一个新版本，再切默认或在模板里换版本。

def _add_input_version(conn, repo_id: int, content: str, note: str, username: str,
                       set_default: bool) -> int:
    cur = conn.execute("SELECT COALESCE(MAX(version), 0) FROM code_repo_inputs WHERE repo_id = ?",
                       (repo_id,)).fetchone()[0]
    version = int(cur) + 1
    conn.execute(
        "INSERT INTO code_repo_inputs (repo_id, version, content, note, created_by) VALUES (?,?,?,?,?)",
        (repo_id, version, content, (note or "").strip()[:200], username))
    # 首个版本自动成为默认：否则模板里「默认版本」指向空，用户还得再点一次
    if set_default or version == 1:
        conn.execute("UPDATE code_repos SET default_input_version = ? WHERE id = ?", (version, repo_id))
    return version


def _input_info(row, default_version) -> dict:
    item = dict(row)
    item["is_default"] = item["version"] == default_version
    item["lines"] = len((item.get("content") or "").splitlines())
    return item


@router.get("/{repo_id}/inputs", response_model=List[CodeRepoInputInfo])
def list_input_versions(repo_id: int, user: dict = Depends(get_current_user)):
    repo = _repo_row(repo_id)
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT repo_id, version, note, created_by, created_at, content FROM code_repo_inputs "
            "WHERE repo_id = ? ORDER BY version DESC", (repo_id,)).fetchall()
    out = []
    for r in rows:
        item = _input_info(r, repo.get("default_input_version"))
        item.pop("content", None)
        out.append(item)
    return out


@router.get("/{repo_id}/inputs/{version}", response_model=CodeRepoInputInfo)
def get_input_version(repo_id: int, version: int, user: dict = Depends(get_current_user)):
    repo = _repo_row(repo_id)
    with get_connection() as conn:
        row = conn.execute(
            "SELECT repo_id, version, note, created_by, created_at, content FROM code_repo_inputs "
            "WHERE repo_id = ? AND version = ?", (repo_id, version)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"input.yaml 版本 v{version} 不存在")
    return _input_info(row, repo.get("default_input_version"))


@router.post("/{repo_id}/inputs", response_model=CodeRepoInputInfo)
def create_input_version(repo_id: int, req: CodeRepoInputCreate,
                         user: dict = Depends(require_operator)):
    content = _input_yaml_or_400(req.content)
    if not content:
        raise HTTPException(status_code=400, detail="input.yaml 内容不能为空")
    _repo_row(repo_id)
    with get_connection() as conn:
        version = _add_input_version(conn, repo_id, content, req.note, user["username"],
                                     set_default=req.set_default)
    return get_input_version(repo_id, version, user)


@router.delete("/{repo_id}")
def delete_code_repo(repo_id: int, user: dict = Depends(require_operator)):
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM code_repos WHERE id = ?", (repo_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="代码仓不存在")
        conn.execute("DELETE FROM code_repos WHERE id = ?", (repo_id,))
        # 存量实例的 config.yaml 里已快照了 input 内容，删版本不影响它们
        conn.execute("DELETE FROM code_repo_inputs WHERE repo_id = ?", (repo_id,))
    return {"detail": "已删除"}


def _fetch_repo(repo_id: int) -> dict:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM code_repos WHERE id = ?", (repo_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="代码仓不存在")
    return dict(row)


@router.post("/{repo_id}/download")
async def download_code_repo(repo_id: int, user: dict = Depends(require_operator)):
    """惰性下载并打包：产物已在就直接返回，不重复拉取。

    两种来源的实际拉取都在 services/code_repo_sync.ensure_repo_ready 里，
    与实例准备阶段（instances.py）共用同一份实现。
    """
    result = await ensure_repo_ready(_fetch_repo(repo_id))
    return {
        "message": "代码仓已下载并打包" if result["already_exists"] else "下载并打包成功",
        **result,
    }


@router.post("/{repo_id}/sync")
async def sync_code_repo(repo_id: int, user: dict = Depends(require_operator)):
    """同步到来源的最新代码。

    git 仓：先 ls-remote 比对远端 HEAD 与本地 resolved_commit，一致且产物还在就
    直接返回 updated=false（重复点按钮不该白跑一次 clone）；不一致则拉到一个新的
    commit 目录、回写 resolved_commit/synced_at，旧目录保留。
    obs 仓：没有「版本」概念可比，退化为强制重下重打包。
    """
    repo = _fetch_repo(repo_id)
    # wait_lock=False：已有一个同步在跑时立即返回 409「正在同步中」，
    # 而不是让按钮点下去之后长时间无声等待（并发同步会互相破坏，见服务层注释）。
    result = await ensure_repo_ready(repo, force=True, wait_lock=False)
    if result["updated"]:
        msg = f"已同步到 {result['commit'][:12]}" if result["commit"] else "已重新下载并打包"
    else:
        msg = "已是最新，无需同步"
    return {"message": msg, **result}


@router.get("/{repo_id}/remote-head")
async def code_repo_remote_head(repo_id: int, user: dict = Depends(get_current_user)):
    """只读探测远端最新 commit，用于页面提示「远端有新 commit」。

    obs 仓没有远端版本可查，返回 supported=false 让前端不显示该提示。
    """
    repo = _fetch_repo(repo_id)
    if not is_git(repo):
        return {"supported": False, "remote_commit": "", "local_commit": "", "behind": False}
    remote = await resolve_remote_head(repo)
    local = (repo.get("resolved_commit") or "").strip()
    return {
        "supported": True,
        "remote_commit": remote,
        "local_commit": local,
        "behind": remote != local,
    }


@router.get("/{repo_id}/status")
def check_code_repo_status(repo_id: int, user: dict = Depends(get_current_user)):
    return repo_status(_fetch_repo(repo_id))


# ---------------------------------------------------------------------------
# 文件浏览（代码管理页中栏）：只读，限定在 browse_root 之内
# ---------------------------------------------------------------------------

_HIDDEN_NAMES = {".git", "__pycache__", "node_modules", ".pytest_cache", ".mypy_cache"}
MAX_FILE_BYTES = 512 * 1024


def _safe_path(repo: dict, rel: str) -> tuple[str, str]:
    """(root, abs)。rel 是相对 root 的路径；拒绝 .. / 绝对路径 / 软链逃逸。"""
    root = os.path.realpath(browse_root(repo))
    if not os.path.isdir(root):
        raise HTTPException(status_code=404, detail="代码尚未下载到平台，请先点「下载」或「同步最新」")
    rel = (rel or "").strip().lstrip("/")
    target = os.path.realpath(os.path.join(root, rel))
    if target != root and not target.startswith(root + os.sep):
        raise HTTPException(status_code=400, detail="路径越界")
    if any(part in _HIDDEN_NAMES for part in rel.split("/") if part):
        raise HTTPException(status_code=404, detail="路径不存在")
    return root, target


@router.get("/{repo_id}/files")
def list_repo_files(repo_id: int, path: str = Query("", description="相对代码根目录的目录路径"),
                    user: dict = Depends(get_current_user)):
    root, target = _safe_path(_fetch_repo(repo_id), path)
    if not os.path.isdir(target):
        raise HTTPException(status_code=404, detail="目录不存在")
    items = []
    with os.scandir(target) as it:
        for e in it:
            if e.name in _HIDDEN_NAMES:
                continue
            if e.is_symlink():
                real = os.path.realpath(e.path)
                if real != root and not real.startswith(root + os.sep):
                    continue  # 指向代码目录之外的软链不展示（读取也会被 _safe_path 拒绝）
            try:
                is_dir = e.is_dir()
                size = 0 if is_dir else e.stat().st_size
            except OSError:
                continue
            items.append({"name": e.name, "path": os.path.relpath(e.path, root), "is_dir": is_dir, "size": size})
    items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    return {"path": os.path.relpath(target, root) if target != root else "", "items": items}


@router.get("/{repo_id}/file")
def read_repo_file(repo_id: int, path: str = Query(..., description="相对代码根目录的文件路径"),
                   user: dict = Depends(get_current_user)):
    root, target = _safe_path(_fetch_repo(repo_id), path)
    if not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="文件不存在")
    size = os.path.getsize(target)
    with open(target, "rb") as f:
        raw = f.read(MAX_FILE_BYTES)
    rel = os.path.relpath(target, root)
    if b"\0" in raw[:8192]:
        return {"path": rel, "size": size, "binary": True, "truncated": False, "content": ""}
    return {"path": rel, "size": size, "binary": False, "truncated": size > MAX_FILE_BYTES,
            "content": raw.decode("utf-8", errors="replace")}


@router.post("/{repo_id}/inputs/validate")
def validate_input_yaml(repo_id: int, req: CodeRepoInputValidate, user: dict = Depends(get_current_user)):
    """校验一份 input.yaml：YAML 语法 + 按各流水线步骤类型的 params_schema 检查识别到的参数。

    不落库；返回顶层键概览和每种步骤类型的校验结论，供「校验配置」「参数说明」展示。
    """
    from ..services import pipeline_templates as pt
    _fetch_repo(repo_id)
    try:
        params = pt.parse_input_yaml(req.content)
    except pt.PipelineTemplateError as e:
        return {"ok": False, "error": str(e), "keys": [], "steps": []}
    keys = [{"key": k, "type": type(v).__name__, "value": v} for k, v in params.items()]
    steps = []
    for st in pt.list_step_types():
        props = (st.get("params_schema") or {}).get("properties") or {}
        if not props:
            continue
        used = [k for k in props if k in params]
        error = ""
        try:
            pt._check_params({k: params[k] for k in used}, st["params_schema"], st["type"])
        except pt.PipelineTemplateError as e:
            error = str(e)
        steps.append({"type": st["type"], "label": st.get("label", st["type"]),
                      "params": {k: props[k] for k in props}, "used": used, "error": error})
    ok = not any(s["error"] for s in steps)
    return {"ok": ok, "error": "" if ok else "; ".join(s["error"] for s in steps if s["error"]),
            "keys": keys, "steps": steps}


@router.get("/{repo_id}/inputs-diff")
def diff_input_versions(repo_id: int, a: int = Query(..., description="旧版本号"),
                        b: int = Query(..., description="新版本号"),
                        user: dict = Depends(get_current_user)):
    """两个 input.yaml 版本的全文逐行对比（格式与 DiffView 组件一致）。"""
    import difflib
    _repo_row(repo_id)
    with get_connection() as conn:
        rows = {r["version"]: r["content"] or "" for r in conn.execute(
            "SELECT version, content FROM code_repo_inputs WHERE repo_id = ? AND version IN (?, ?)",
            (repo_id, a, b)).fetchall()}
    for v in (a, b):
        if v not in rows:
            raise HTTPException(status_code=404, detail=f"input.yaml 版本 v{v} 不存在")
    old, new = rows[a].splitlines(), rows[b].splitlines()
    lines, old_no, new_no, added, removed = [], 0, 0, 0, 0
    # 全文上下文：配置文件很短，整份展示比折叠成 hunk 更好读，行号也不会错位
    for raw in difflib.ndiff(old, new):
        tag, text = raw[:2], raw[2:]
        if tag == "? ":
            continue
        if tag == "+ ":
            new_no += 1
            added += 1
            lines.append({"type": "add", "text": text, "old_no": None, "new_no": new_no})
        elif tag == "- ":
            old_no += 1
            removed += 1
            lines.append({"type": "del", "text": text, "old_no": old_no, "new_no": None})
        else:
            old_no += 1
            new_no += 1
            lines.append({"type": "ctx", "text": text, "old_no": old_no, "new_no": new_no})
    return {"a": a, "b": b, "identical": rows[a] == rows[b], "added": added, "removed": removed,
            "lines": lines if rows[a] != rows[b] else []}


@router.get("/{repo_id}", response_model=CodeRepoInfo)
def get_code_repo(repo_id: int, user: dict = Depends(get_current_user)):
    """单个代码仓（代码管理工作区页用）。须声明在 /tags 之后，免得把 tags 当成 id。"""
    return _repo_row(repo_id)

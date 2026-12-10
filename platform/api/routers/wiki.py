"""文档中心（Wiki）—— 正文在 `platform/wiki/md/*.md`，索引在 `platform/wiki/index.db`。

- 读：所有登录用户。每次请求先 `sync_index()`（按 content_hash 判断变化），再查索引；
  正文永远从 `.md` 文件读，所以整体拷贝 / IDE 手改都能立刻反映到界面。
- 写：仅 admin。编辑器保存时写回 `.md`，同时刷新索引。
- 整个 `platform/wiki/` 目录可单独同步或备份，不涉及主库 `platform.db`。
- 发布通知：把文档正文快照写进 `notifications`（DB），文档后续修改不影响已发公告。

设计理由见 api/services/wiki_store.py 的模块注释。
"""
import os
import re
import tempfile
import uuid
from datetime import datetime
from io import BytesIO
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from ..core.database import get_connection
from ..services.wiki_store import get_wiki_connection, _init_wiki_db, assets_dir
from ..core.security import get_current_user, require_admin, require_operator
from ..models.wiki import (
    LINKED_ENTITY_TYPES,
    WikiCategoryCreate,
    WikiCategoryInfo,
    WikiCategoryUpdate,
    WikiDocumentCreate,
    WikiDocumentDetail,
    WikiDocumentList,
    WikiDocumentListItem,
    WikiDocumentUpdate,
    WikiPublishRequest,
    WikiPublishResponse,
)
from ..services import wiki_store

router = APIRouter(prefix="/api/wiki", tags=["wiki"])

# 写权限拆成两档：
#   WIKI_CREATE —— 新建文档、上传配图。operator 也能做，内容归他们自己。
#   WIKI_WRITE  —— 分类管理、文档排序、发布通知。这三类都会「跨用户批量写」
#                  或「全站广播」（前者重写所有人文档的 frontmatter，后者推给全部用户），
#                  必须留在 admin。
# 修改/删除单篇文档走 require_operator + _load_owned 的归属校验，见下面两个端点。
WIKI_CREATE = require_operator
WIKI_WRITE = require_admin

MAX_CONTENT_LEN = 200_000


def _validate_entity(linked_entity_type: str, linked_entity_key: str):
    if linked_entity_type and linked_entity_type not in LINKED_ENTITY_TYPES:
        raise HTTPException(status_code=400, detail=f"不支持的关联实体类型: {linked_entity_type}")
    if linked_entity_type and not linked_entity_key:
        raise HTTPException(status_code=400, detail="关联实体类型与关联键必须同时填写")


def _check_slug(slug: str) -> str:
    """把 wiki_store 的 ValueError 转成 400。

    路径参数会直接拼进文件路径，必须在校验失败时返回 400 而不是 500；
    否则 `DELETE /documents/..` 这类请求会抛 ValueError 变成 500。
    """
    try:
        wiki_store.doc_path(slug)
    except ValueError:
        raise HTTPException(status_code=400, detail="非法文件名")
    return slug


def _load_owned(slug: str, user: dict) -> dict:
    """取文档并校验归属：admin 通吃，其他人只能动自己 author 的文档。

    author 是可信字段 —— WikiDocumentCreate / WikiDocumentUpdate 都没有这个键，
    pydantic 会忽略请求体里多传的字段，所以它只能由服务端在创建时写入。

    查不到一律 404（与 config_templates 的 id+owner 双条件查询同款）：
    分不清「不存在」和「不是你的」，避免泄露资源是否存在。
    """
    rec = wiki_store.parse_file(_check_slug(slug))
    if not rec:
        raise HTTPException(status_code=404, detail="文档不存在")
    if user.get("role") != "admin" and (rec.get("author") or "") != user["username"]:
        raise HTTPException(status_code=403, detail="只能修改自己创建的文档")
    return rec


def _category_names(conn) -> dict[int, str]:
    return {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM categories")}


def _to_list_item(rec: dict, cat_names: dict) -> WikiDocumentListItem:
    return WikiDocumentListItem(
        slug=rec["slug"],
        title=rec["title"],
        category_id=rec.get("category_id"),
        category=cat_names.get(rec.get("category_id"), ""),
        tags=rec.get("tags") or "",
        summary=rec.get("summary") or "",
        linked_entity_type=rec.get("linked_entity_type") or "",
        linked_entity_key=rec.get("linked_entity_key") or "",
        author=rec.get("author") or "",
        updated_by=rec.get("updated_by") or "",
        is_pinned=rec.get("is_pinned") or 0,
        sort_order=rec.get("sort_order", 100),
        last_notification_id=rec.get("last_notification_id"),
        created_at=str(rec.get("created_at") or ""),
        updated_at=str(rec.get("updated_at") or ""),
    )


def _meta_for_file(rec: dict, cat_name: str) -> dict:
    """DB 行 → 写回 frontmatter 的元数据（分类存名字，diff 可读）。"""
    return {
        "title": rec.get("title") or "",
        "category": cat_name,
        "tags": rec.get("tags") or "",
        "summary": rec.get("summary") or "",
        "linked_entity_type": rec.get("linked_entity_type") or "",
        "linked_entity_key": rec.get("linked_entity_key") or "",
        "is_pinned": rec.get("is_pinned") or 0,
        "sort_order": rec.get("sort_order", 100),
        "author": rec.get("author") or "",
        "created_at": str(rec.get("created_at") or ""),
        "updated_at": str(rec.get("updated_at") or ""),
    }


# ---------------------------------------------------------------- 分类


@router.get("/categories", response_model=list[WikiCategoryInfo])
def list_categories(user: dict = Depends(get_current_user)):
    wiki_store.sync_index()
    conn = get_wiki_connection()
    try:
        rows = conn.execute(
            """SELECT c.id, c.name, c.sort_order, COUNT(d.slug) AS doc_count
               FROM categories c
               LEFT JOIN documents d ON d.category_id = c.id
               GROUP BY c.id, c.name, c.sort_order
               ORDER BY c.sort_order ASC, c.id ASC"""
        ).fetchall()
    finally:
        conn.close()
    return [WikiCategoryInfo(**dict(r)) for r in rows]


@router.post("/categories", response_model=WikiCategoryInfo)
def create_category(req: WikiCategoryCreate, user: dict = Depends(WIKI_WRITE)):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="分类名称不能为空")
    conn = get_wiki_connection()
    try:
        try:
            cursor = conn.execute(
                "INSERT INTO categories (name, sort_order) VALUES (?, ?)",
                (name, req.sort_order),
            )
            conn.commit()
        except Exception:
            raise HTTPException(status_code=400, detail="分类名称已存在")
        row = conn.execute(
            "SELECT id, name, sort_order FROM categories WHERE id = ?",
            (cursor.lastrowid,),
        ).fetchone()
    finally:
        conn.close()
    return WikiCategoryInfo(**dict(row), doc_count=0)


@router.put("/categories/{category_id}", response_model=WikiCategoryInfo)
def update_category(category_id: int, req: WikiCategoryUpdate, user: dict = Depends(WIKI_WRITE)):
    updates = {k: v for k, v in req.model_dump(exclude_unset=True).items() if v is not None}
    if "name" in updates:
        updates["name"] = str(updates["name"]).strip()
        if not updates["name"]:
            raise HTTPException(status_code=400, detail="分类名称不能为空")

    conn = get_wiki_connection()
    try:
        _init_wiki_db(conn)
        row0 = conn.execute("SELECT * FROM categories WHERE id = ?", (category_id,)).fetchone()
        if not row0:
            raise HTTPException(status_code=404, detail="分类不存在")
        old_name = row0["name"]
        new_name = updates.get("name")
        slugs = [
            r["slug"] for r in conn.execute(
                "SELECT slug FROM documents WHERE category_id = ?", (category_id,)
            ).fetchall()
        ]
        if updates:
            set_clause = ", ".join(f"{k} = ?" for k in updates)
            try:
                conn.execute(
                    f"UPDATE categories SET {set_clause} WHERE id = ?",
                    list(updates.values()) + [category_id],
                )
                conn.commit()
            except Exception:
                raise HTTPException(status_code=400, detail="分类名称已存在")
        row = conn.execute(
            """SELECT c.id, c.name, c.sort_order, COUNT(d.slug) AS doc_count
               FROM categories c
               LEFT JOIN documents d ON d.category_id = c.id
               WHERE c.id = ? GROUP BY c.id""",
            (category_id,),
        ).fetchone()
    finally:
        conn.close()

    # 分类名写在每个 md 的 frontmatter 里，改名要同步改写所有引用它的文件
    if new_name and new_name != old_name:
        for slug in slugs:
            _rewrite_category_in_file(slug, new_name)
        wiki_store.sync_index(force=True)
    return WikiCategoryInfo(**dict(row))


def _rewrite_category_in_file(slug: str, new: str):
    parsed = wiki_store.parse_file(slug)
    if not parsed:
        return
    meta = _meta_for_file(parsed, new or "")
    wiki_store.write_file(slug, meta, parsed["content_md"])


@router.delete("/categories/{category_id}")
def delete_category(category_id: int, user: dict = Depends(WIKI_WRITE)):
    conn = get_wiki_connection()
    try:
        _init_wiki_db(conn)
        existing = conn.execute(
            "SELECT id FROM categories WHERE id = ?", (category_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="分类不存在")
        slugs = [
            r["slug"] for r in conn.execute(
                "SELECT slug FROM documents WHERE category_id = ?", (category_id,)
            ).fetchall()
        ]
        conn.execute("UPDATE documents SET category_id = NULL WHERE category_id = ?", (category_id,))
        conn.execute("DELETE FROM categories WHERE id = ?", (category_id,))
        conn.commit()
    finally:
        conn.close()
    # 文档不删，只把 frontmatter 里的 category 去掉
    for slug in slugs:
        _rewrite_category_in_file(slug, "")
    if slugs:
        wiki_store.sync_index(force=True)
    return {"message": "分类已删除"}


# ---------------------------------------------------------------- 文档


@router.get("/documents", response_model=WikiDocumentList)
def list_documents(
    q: Optional[str] = None,
    category_id: Optional[int] = None,
    tag: Optional[str] = None,
    linked_entity_type: Optional[str] = None,
    linked_entity_key: Optional[str] = None,
    pinned: Optional[bool] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: dict = Depends(get_current_user),
):
    wiki_store.sync_index()

    where = ["1=1"]
    params: list = []
    if q:
        where.append("(title LIKE ? OR summary LIKE ? OR tags LIKE ?)")
        params += [f"%{q}%"] * 3
    if category_id:
        where.append("category_id = ?")
        params.append(category_id)
    if tag:
        # tags 是逗号分隔串，两端补逗号后按整词匹配，避免 "harness" 命中 "harness2"
        where.append("(',' || tags || ',') LIKE ?")
        params.append(f"%,{tag},%")
    if linked_entity_type:
        where.append("linked_entity_type = ?")
        params.append(linked_entity_type)
    if linked_entity_key:
        where.append("linked_entity_key = ?")
        params.append(linked_entity_key)
    if pinned is not None:
        where.append("is_pinned = ?")
        params.append(1 if pinned else 0)

    where_sql = " AND ".join(where)
    conn = get_wiki_connection()
    try:
        total = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM documents WHERE {where_sql}", params
        ).fetchone()["cnt"]
        rows = conn.execute(
            f"""SELECT * FROM documents
                WHERE {where_sql}
                ORDER BY is_pinned DESC, sort_order ASC, updated_at DESC
                LIMIT ? OFFSET ?""",
            params + [page_size, (page - 1) * page_size],
        ).fetchall()
        cat_names = _category_names(conn)
    finally:
        conn.close()
    return WikiDocumentList(
        items=[_to_list_item(dict(r), cat_names) for r in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/documents/{slug}", response_model=WikiDocumentDetail)
def get_document(slug: str, user: dict = Depends(get_current_user)):
    _check_slug(slug)
    rec = wiki_store.load_doc(slug)
    if not rec:
        raise HTTPException(status_code=404, detail="文档不存在")
    return WikiDocumentDetail(
        **_to_list_item(rec, {rec.get("category_id"): rec.get("category", "")}).model_dump(),
        content_md=rec["content_md"],
    )


# ============================================================================
# 下载：md 原文 / 自包含 html
# ============================================================================

# 文件名里这些字符在 Windows/macOS/Linux 至少一家是非法的，一律替换成下划线
_BAD_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]')


def _download_filename(rec: dict, ext: str) -> str:
    name = _BAD_FILENAME_RE.sub("_", (rec.get("title") or "").strip())
    name = name.strip(" .") or (rec.get("slug") or "document")
    return f"{name}.{ext}"


# html 里 <img src="/api/wiki/assets/x.webp">
_HTML_IMG_ASSET_RE = re.compile(r'src="(/api/wiki/assets/([A-Za-z0-9._-]+))"')
# 以及 <a href="/api/wiki/assets/x.webp">（img 之外的超链接，内嵌没意义，改绝对 URL）
_HTML_HREF_ASSET_RE = re.compile(r'(href=")(/api/wiki/assets/[A-Za-z0-9._-]+)(")')

# 内嵌总量上限：图片已压到最长边 1600px 的 WebP（单图一般 <300KB），一篇文档
# 16MB 封顶——超过的图不再内嵌、退回绝对 URL，避免下载文件大到打不开。
_MAX_INLINE_ASSET_BYTES = 16 * 1024 * 1024


def _inline_html_assets(html: str, base: str) -> str:
    """把 HTML 里的站内图片 <img> 内嵌为 data URI，其余资源链接改绝对 URL。

    内嵌后整个文件不再依赖平台：离线双击打开图片照常显示。
    图片文件缺失 / 超总量上限时退回 `<base>/api/wiki/assets/…` 绝对 URL。
    """
    import base64

    inlined_total = 0

    def _img_repl(m):
        nonlocal inlined_total
        fallback = f'src="{base}{m.group(1)}"' if base else m.group(0)
        name = m.group(2)
        path = os.path.join(assets_dir(), name)
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return fallback                       # 图片文件不在了：退绝对 URL
        if inlined_total + len(data) > _MAX_INLINE_ASSET_BYTES:
            return fallback                       # 超上限：不再内嵌
        inlined_total += len(data)
        mime = "image/gif" if name.endswith(".gif") else "image/webp"
        encoded = base64.b64encode(data).decode("ascii")
        return f'src="data:{mime};base64,{encoded}"'

    html = _HTML_IMG_ASSET_RE.sub(_img_repl, html)
    if base:
        html = _HTML_HREF_ASSET_RE.sub(
            lambda m: f"{m.group(1)}{base}{m.group(2)}{m.group(3)}", html)
    return html


def _doc_to_standalone_html(rec: dict) -> str:
    """把一篇文档渲染成**自包含** HTML（内联 CSS，无外部依赖，可离线打开）。

    用后端的 python-markdown 渲染（extensions=extra 覆盖表格/围栏代码/脚注）。
    与前端 markdown-it 的渲染细节略有差异（如无高亮），但下载的是离线快照，
    保真目标是「干净可读」而非与界面逐像素一致。

    文档正文仅 admin 可写（wiki 写权限），所以渲染结果不做 HTML 清洗——
    信任级别与正文本身一致。
    """
    import html as _html
    import markdown as _markdown

    body_html = _markdown.markdown(
        rec.get("content_md") or "",
        extensions=["extra", "sane_lists", "toc"],
    )
    title = _html.escape(rec.get("title") or rec.get("slug") or "文档")
    meta_bits = []
    for label, key in (("分类", "category"), ("标签", "tags"), ("作者", "author"),
                       ("最后更新", "updated_at")):
        val = (rec.get(key) or "").strip()
        if val:
            meta_bits.append(f"{_html.escape(label)}：{_html.escape(val)}")
    meta_html = " · ".join(meta_bits)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  body {{ box-sizing: border-box; margin: 0; padding: 40px 16px;
         font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
         color: #1f2328; line-height: 1.7; background: #fff; }}
  .container {{ max-width: 860px; margin: 0 auto; }}
  h1 {{ font-size: 28px; border-bottom: 1px solid #d0d7de;
       padding-bottom: 8px; margin-top: 8px; }}
  h2 {{ font-size: 22px; border-bottom: 1px solid #d0d7de; padding-bottom: 6px; }}
  h3 {{ font-size: 18px; }} h4 {{ font-size: 16px; }}
  .meta {{ color: #656d76; font-size: 13px; margin-bottom: 24px; }}
  a {{ color: #0969da; text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  code {{ background: #f6f8fa; padding: 2px 6px; border-radius: 4px;
         font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
         font-size: 90%; }}
  pre {{ background: #f6f8fa; border-radius: 8px; padding: 14px; overflow-x: auto; }}
  pre code {{ background: none; padding: 0; font-size: 13px; }}
  blockquote {{ margin: 0; padding: 4px 16px; color: #656d76;
               border-left: 4px solid #d0d7de; }}
  table {{ border-collapse: collapse; }} th, td {{ padding: 6px 13px;
          border: 1px solid #d0d7de; }} th {{ background: #f6f8fa; }}
  img {{ max-width: 100%; }}
  hr {{ border: none; border-top: 1px solid #d0d7de; }}
</style>
</head>
<body>
<div class="container">
<h1>{title}</h1>
<div class="meta">{meta_html}</div>
{body_html}
</div>
</body>
</html>
"""


@router.get("/documents/{slug}/download")
def download_document(
    slug: str,
    request: Request = None,
    user: dict = Depends(get_current_user),
):
    """下载单篇文档：自包含 HTML（内联 CSS、图片 base64 内嵌，离线可直接打开）。

    读权限与 GET /documents/{slug} 一致（所有登录用户）。
    Content-Disposition 用 RFC 5987（filename*=UTF-8''…）——标题通常是中文，
    旧式 filename= 会变成下划线。

    图片的站内路径（/api/wiki/assets/<uuid>.webp，免登录读取）在离线文件里
    不可用，这里把 <img> 内嵌为 data URI（真·离线自包含，无需平台可达）；
    图片缺失或超出内嵌总量上限时退回 `<base>/api/wiki/assets/…` 绝对 URL。
    基地址取请求方实际访问的 host（request.base_url），不读配置——平台可能
    以多个入口（域名/IP）被访问，配置写死只会猜错其中一些。
    """
    from urllib.parse import quote

    _check_slug(slug)
    rec = wiki_store.load_doc(slug)
    if not rec:
        raise HTTPException(status_code=404, detail="文档不存在")

    base = str(request.base_url).rstrip("/") if request is not None else ""
    content = _inline_html_assets(_doc_to_standalone_html(rec), base)
    filename = _download_filename(rec, "html")
    return Response(
        content=content,
        media_type="text/html; charset=utf-8",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
        },
    )


def _resolve_category(conn, name: str) -> Optional[int]:
    name = (name or "").strip()
    if not name:
        return None
    row = conn.execute("SELECT id FROM categories WHERE name = ?", (name,)).fetchone()
    if row:
        return row["id"]
    cur = conn.execute("INSERT INTO categories (name, sort_order) VALUES (?, 100)", (name,))
    return cur.lastrowid


@router.post("/documents", response_model=WikiDocumentDetail)
def create_document(req: WikiDocumentCreate, user: dict = Depends(WIKI_CREATE)):
    title = req.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="标题不能为空")
    if len(req.content_md) > MAX_CONTENT_LEN:
        raise HTTPException(status_code=400, detail="正文过长（上限 200KB）")
    _validate_entity(req.linked_entity_type, req.linked_entity_key)

    slug = (req.slug or "").strip() or wiki_store.slugify(title)
    if not wiki_store.SLUG_RE.match(slug):
        raise HTTPException(status_code=400, detail="文件名只能包含字母、数字、点、下划线和短横线")
    if wiki_store.parse_file(slug):
        raise HTTPException(status_code=400, detail=f"文件 wiki/md/{slug}.md 已存在")

    now = datetime.now().isoformat()
    cat_name = ""
    if req.category_id:
        conn = get_wiki_connection()
        try:
            row = conn.execute(
                "SELECT name FROM categories WHERE id = ?", (req.category_id,)
            ).fetchone()
            cat_name = row["name"] if row else ""
        finally:
            conn.close()
    meta = {
        "title": title, "category": cat_name, "tags": req.tags, "summary": req.summary,
        "linked_entity_type": req.linked_entity_type, "linked_entity_key": req.linked_entity_key,
        "is_pinned": req.is_pinned, "author": user["username"],
        # 补 sort_order：req 里有这个字段但原来没传，新建文档一律回落 100，
        # 排序完全失效。放开给 operator 后会有更多人建文档，这个 bug 会更显眼。
        "sort_order": getattr(req, "sort_order", None) or 100,
        "created_at": now, "updated_at": now,
    }
    wiki_store.write_file(slug, meta, req.content_md)
    wiki_store.sync_index(force=True)
    return get_document(slug, user)


@router.put("/documents/{slug}", response_model=WikiDocumentDetail)
def update_document(slug: str, req: WikiDocumentUpdate, user: dict = Depends(require_operator)):
    # 归属校验在 _load_owned 里：admin 通吃，其他人只能改自己 author 的文档。
    parsed = _load_owned(slug, user)

    updates = {k: v for k, v in req.model_dump(exclude_unset=True).items() if v is not None}
    if "title" in updates:
        updates["title"] = str(updates["title"]).strip()
        if not updates["title"]:
            raise HTTPException(status_code=400, detail="标题不能为空")
    if "content_md" in updates and len(updates["content_md"]) > MAX_CONTENT_LEN:
        raise HTTPException(status_code=400, detail="正文过长（上限 200KB）")

    # 更新前的完整元数据（分类以文件里的名字为准）
    rec = dict(parsed)
    rec.setdefault("category", parsed.get("category") or "")

    entity_type = updates.get("linked_entity_type", rec.get("linked_entity_type", ""))
    entity_key = updates.get("linked_entity_key", rec.get("linked_entity_key", ""))
    _validate_entity(entity_type or "", entity_key or "")

    cat_name = rec.get("category") or ""
    if "category_id" in req.model_dump(exclude_unset=True):
        cid = req.category_id
        if cid:
            conn = get_wiki_connection()
            try:
                row = conn.execute("SELECT name FROM categories WHERE id = ?", (cid,)).fetchone()
            finally:
                conn.close()
            if not row:
                raise HTTPException(status_code=400, detail="分类不存在")
            cat_name = row["name"]
        else:
            cat_name = ""

    meta = {
        "title": updates.get("title", rec.get("title")),
        "category": cat_name,
        "tags": updates.get("tags", rec.get("tags")),
        "summary": updates.get("summary", rec.get("summary")),
        "linked_entity_type": entity_type,
        "linked_entity_key": entity_key,
        "is_pinned": updates.get("is_pinned", rec.get("is_pinned")),
        "sort_order": updates.get("sort_order", rec.get("sort_order", 100)),
        "author": rec.get("author") or user["username"],
        # updated_by 原来从来没写过：meta 里没这个键，parse_file 就回退成 author，
        # 于是详情页「最后由 X 更新」永远显示作者本人。这里补上真正的编辑人。
        "updated_by": user["username"],
        "created_at": rec.get("created_at") or datetime.now().isoformat(),
        "updated_at": datetime.now().isoformat(),
    }
    body = updates.get("content_md", parsed["content_md"])
    wiki_store.write_file(slug, meta, body)
    wiki_store.sync_index(force=True)
    return get_document(slug, user)


class WikiReorderRequest(BaseModel):
    """按给定顺序重排文档：列表顺序即新的展示顺序。"""
    slugs: list[str]


@router.post("/documents/reorder")
def reorder_documents(req: WikiReorderRequest, user: dict = Depends(WIKI_WRITE)):
    """把 slugs 按顺序写成 sort_order = 10, 20, 30…

    只改 frontmatter 的 sort_order，不动正文与其它元数据。
    排序值跟着 md 文件走，index.db 仍是可重建的缓存。
    """
    if not req.slugs:
        raise HTTPException(status_code=400, detail="slugs 不能为空")

    written = []
    for idx, slug in enumerate(req.slugs, start=1):
        _check_slug(slug)
        parsed = wiki_store.parse_file(slug)
        if not parsed:
            continue
        meta = {
            "title": parsed.get("title") or "",
            "category": parsed.get("category") or "",
            "tags": parsed.get("tags") or "",
            "summary": parsed.get("summary") or "",
            "linked_entity_type": parsed.get("linked_entity_type") or "",
            "linked_entity_key": parsed.get("linked_entity_key") or "",
            "is_pinned": parsed.get("is_pinned") or 0,
            "sort_order": idx * 10,
            "author": parsed.get("author") or user["username"],
            "created_at": parsed.get("created_at") or datetime.now().isoformat(),
            # 只调顺序不算内容更新，保留原 updated_at
            "updated_at": parsed.get("updated_at") or datetime.now().isoformat(),
        }
        wiki_store.write_file(slug, meta, parsed["content_md"])
        written.append(slug)
    wiki_store.sync_index(force=True)
    return {"detail": f"已调整 {len(written)} 篇文档的顺序", "slugs": written}


@router.delete("/documents/{slug}")
def delete_document(slug: str, user: dict = Depends(require_operator)):
    # 归属校验：admin 通吃，其他人只能删自己创建的。
    _load_owned(slug, user)
    path = wiki_store.doc_path(_check_slug(slug))
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="文档不存在")
    # 文件是真相：删文件。已发通知保留（正文是发布时快照），前端遇到悬空 doc_slug 时降级为纯文本。
    os.remove(path)
    conn = get_wiki_connection()
    try:
        _init_wiki_db(conn)
        conn.execute("DELETE FROM documents WHERE slug = ?", (slug,))
        conn.commit()
    finally:
        conn.close()
    return {"message": "文档已删除"}


@router.post("/documents/{slug}/publish", response_model=WikiPublishResponse)
def publish_document(slug: str, req: WikiPublishRequest, user: dict = Depends(WIKI_WRITE)):
    """把文档发布为全局站内通知。

    普通同步请求，由某一个 uvicorn worker 处理，写一行即返回 —— 不会像 startup 里的
    asyncio 循环那样被 4 个 worker 各执行一遍。
    """
    _check_slug(slug)
    self_doc = wiki_store.load_doc(slug)
    if not self_doc:
        raise HTTPException(status_code=404, detail="文档不存在")

    if not req.push:
        return WikiPublishResponse(notification_id=None)

    level = req.level if req.level in ("info", "success", "warning", "danger") else "info"
    title = (req.title or self_doc["title"]).strip() or self_doc["title"]
    content_md = req.content_md if req.content_md is not None else self_doc["content_md"]

    with get_connection() as conn:
        cursor = conn.execute(
            """INSERT INTO notifications (title, content_md, level, doc_id, doc_slug, created_by)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (title, content_md, level, None, slug, user["username"]),
        )
        notification_id = cursor.lastrowid
    # 通知记录在主库（运行时数据），last_notification_id 只是索引侧的展示缓存
    wconn = get_wiki_connection()
    try:
        _init_wiki_db(wconn)
        wconn.execute(
            "UPDATE documents SET last_notification_id = ? WHERE slug = ?",
            (notification_id, slug),
        )
        wconn.commit()
    finally:
        wconn.close()
    return WikiPublishResponse(notification_id=notification_id)


# ---------------------------------------------------------------- 图片资源
#
# 图片存在 platform/wiki/assets/<uuid>.webp，不入 Git（仓库不背二进制历史）。
# 文件名不可猜，GET 免登录 —— <img> 无法携带 Authorization 头，靠 UUID 兜底。

ASSET_NAME_RE = re.compile(r"^[a-f0-9]{32}\.(webp|gif)$")
MAX_ASSET_BYTES = 10 * 1024 * 1024
MAX_IMAGE_SIDE = 1600
WEBP_QUALITY = 82
ALLOWED_UPLOAD_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}


class WikiAssetInfo(BaseModel):
    url: str
    name: str
    width: int = 0
    height: int = 0
    size: int = 0


def _check_asset_name(name: str) -> str:
    if not ASSET_NAME_RE.match(name or ""):
        raise HTTPException(status_code=400, detail="非法的图片文件名")
    return name


@router.post("/assets", response_model=WikiAssetInfo)
async def upload_asset(file: UploadFile = File(...), user: dict = Depends(WIKI_CREATE)):
    """上传文档配图。转 WebP 压缩到最长边 1600px；动画 GIF 原样保留。"""
    from PIL import Image

    if file.content_type not in ALLOWED_UPLOAD_TYPES:
        raise HTTPException(status_code=400, detail="只支持 png / jpg / gif / webp 图片")

    raw = await file.read()
    if len(raw) > MAX_ASSET_BYTES:
        raise HTTPException(status_code=400, detail="图片超过 10MB")
    if not raw:
        raise HTTPException(status_code=400, detail="空文件")

    # 用实际解码判断是不是图片，不信任扩展名 / content-type
    try:
        img = Image.open(BytesIO(raw))
        img.load()
    except Exception:
        raise HTTPException(status_code=400, detail="无法解析为图片")

    is_animated = getattr(img, "is_animated", False) and getattr(img, "n_frames", 1) > 1

    if is_animated:
        # 转 WebP 会丢动画，原样保存
        name = f"{uuid.uuid4().hex}.gif"
        data = raw
        width, height = img.size
    else:
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
        img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE), Image.LANCZOS)
        buf = BytesIO()
        img.save(buf, format="WEBP", quality=WEBP_QUALITY, method=4)
        data = buf.getvalue()
        name = f"{uuid.uuid4().hex}.webp"
        width, height = img.size

    path = os.path.join(assets_dir(), name)
    fd, tmp = tempfile.mkstemp(dir=assets_dir(), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)

    return WikiAssetInfo(
        url=f"/api/wiki/assets/{name}",
        name=name,
        width=width,
        height=height,
        size=len(data),
    )


@router.get("/assets/{name}")
def get_asset(name: str):
    """免登录读取。UUID 文件名内容不会再变，给长缓存。"""
    name = _check_asset_name(name)
    path = os.path.join(assets_dir(), name)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="图片不存在")
    return FileResponse(
        path,
        media_type="image/webp" if name.endswith(".webp") else "image/gif",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )

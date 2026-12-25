"""问题单独立小库（issues.db）—— 避免和 3.5GB 的 platform.db 抢写锁。

背景：platform.db 体量大、WAL checkpoint 慢，问题单的一次状态更新曾排队 6～10 秒。
问题单相关 4 张表数据量很小、写入独立，放到同目录的 issues.db 单独建连接，
写锁互不影响。

路径：settings.ISSUE_DB_PATH 可覆盖；默认与主库同目录的 issues.db
（测试会把 DB_PATH 指到临时目录，所以默认值自动跟着隔离）。

首次初始化时如果主库 platform.db 里还存在旧的 issues 表且新库为空，
自动把旧数据有序迁入一次（marker 记在 issue_meta 表，重复启动不会重复迁）。
"""
import os
import sqlite3
from contextlib import contextmanager

from ..core.config import settings

BUSY_TIMEOUT_MS = 5000

_DDL = """
CREATE TABLE IF NOT EXISTS issues (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    code              TEXT UNIQUE NOT NULL,
    title             TEXT NOT NULL,
    description       TEXT NOT NULL DEFAULT '',
    source            TEXT NOT NULL DEFAULT 'manual',
    task_id           TEXT NOT NULL DEFAULT '',
    instance_id       TEXT NOT NULL DEFAULT '',
    reporter          TEXT NOT NULL DEFAULT '',
    severity          TEXT NOT NULL DEFAULT 'P1',
    category          TEXT NOT NULL DEFAULT '缺陷',
    impact            TEXT NOT NULL DEFAULT '',
    root_cause_category TEXT NOT NULL DEFAULT '',
    assignee          TEXT NOT NULL DEFAULT '',
    owner             TEXT NOT NULL DEFAULT '',
    collaborators     TEXT NOT NULL DEFAULT '[]',
    oncall_username   TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'open',
    root_cause        TEXT NOT NULL DEFAULT '',
    resolution        TEXT NOT NULL DEFAULT '',
    action_items      TEXT NOT NULL DEFAULT '[]',
    prevention        TEXT NOT NULL DEFAULT '',
    retrospective     TEXT NOT NULL DEFAULT '',
    resolved_at       TIMESTAMP,
    verified_at       TIMESTAMP,
    closed_at         TIMESTAMP,
    retro_completed_at TIMESTAMP,
    created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_issues_status ON issues(status);
CREATE INDEX IF NOT EXISTS idx_issues_severity ON issues(severity);
CREATE INDEX IF NOT EXISTS idx_issues_assignee ON issues(assignee);
CREATE INDEX IF NOT EXISTS idx_issues_instance ON issues(instance_id);
CREATE INDEX IF NOT EXISTS idx_issues_task ON issues(task_id);

CREATE TABLE IF NOT EXISTS issue_comments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id    INTEGER NOT NULL,
    author      TEXT NOT NULL DEFAULT '',
    content     TEXT NOT NULL,
    is_internal INTEGER NOT NULL DEFAULT 0,
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_issue_comments_issue ON issue_comments(issue_id);

CREATE TABLE IF NOT EXISTS issue_status_histories (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id    INTEGER NOT NULL,
    from_status TEXT NOT NULL DEFAULT '',
    to_status   TEXT NOT NULL,
    operator    TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_issue_hist_issue ON issue_status_histories(issue_id);

CREATE TABLE IF NOT EXISTS oncall_schedules (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    username    TEXT NOT NULL,
    role        TEXT NOT NULL DEFAULT '值班',
    start_date  TEXT NOT NULL,
    end_date    TEXT NOT NULL,
    note        TEXT NOT NULL DEFAULT '',
    created_by  TEXT NOT NULL DEFAULT '',
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_oncall_dates ON oncall_schedules(start_date, end_date);

CREATE TABLE IF NOT EXISTS issue_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
"""

_TABLES = ("issues", "issue_comments", "issue_status_histories", "oncall_schedules")


def get_issue_db_path() -> str:
    override = getattr(settings, "ISSUE_DB_PATH", "")
    if override:
        return override
    base = os.path.dirname(os.path.abspath(settings.DB_PATH))
    return os.path.join(base, "issues.db")


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


@contextmanager
def get_issue_connection():
    conn = _connect(get_issue_db_path())
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _migrate_from_main(path: str) -> None:
    """把 platform.db 里旧的 issue 表数据迁入新库（仅一次）。"""
    from ..core.database import get_connection as get_main_connection

    try:
        with get_main_connection() as main:
            exists = main.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='issues'"
            ).fetchone()
            if not exists:
                return
            rows = {}
            for t in _TABLES:
                has = main.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (t,)
                ).fetchone()
                rows[t] = [dict(r) for r in main.execute(f"SELECT * FROM {t} ORDER BY id").fetchall()] if has else []
    except Exception as e:
        print(f"[issues] 读取旧表跳过: {str(e)[:120]}")
        return
    if not any(rows.values()):
        return
    conn = _connect(path)
    try:
        if conn.execute("SELECT COUNT(*) AS c FROM issues").fetchone()["c"] > 0:
            return
        for t, items in rows.items():
            for d in items:
                cols = list(d.keys())
                conn.execute(
                    f"INSERT INTO {t} ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                    [d[c_] for c_ in cols],
                )
        conn.execute(
            "INSERT OR REPLACE INTO issue_meta (key, value) VALUES ('migrated_from_main', '1')"
        )
        conn.commit()
        print(f"[issues] 已从 platform.db 迁入问题单数据: " +
              ", ".join(f"{t}={len(v)}" for t, v in rows.items()))
    finally:
        conn.close()


def ensure_issue_db() -> None:
    path = get_issue_db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # executescript() 执行前会隐式 commit 并对整个数据库加独占锁，
    # 4 个 uvicorn worker 并发启动时后三个 5s 内等不到锁，直接报
    # database is locked。改用逐条 execute：WAL 模式下 CREATE TABLE
    # IF NOT EXISTS / CREATE INDEX IF NOT EXISTS 是幂等的，并发安全。
    with get_issue_connection() as conn:
        for stmt in _DDL.split(";"):
            stmt = stmt.strip()
            if stmt:
                try:
                    conn.execute(stmt)
                except Exception:
                    pass
        done = conn.execute(
            "SELECT value FROM issue_meta WHERE key='migrated_from_main'"
        ).fetchone()
    if not done:
        _migrate_from_main(path)
        with get_issue_connection() as c:
            c.execute("INSERT OR REPLACE INTO issue_meta (key, value) VALUES ('migrated_from_main', '1')")

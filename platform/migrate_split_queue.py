# -*- coding: utf-8 -*-
"""分库迁移（二）：把离线链路的队列 / 水位 / 心跳表从 platform.db 搬到 database/queue.db。

## 为什么

主库 3.5GB 里 3.55GB 是 shallow_queue（760 万行 + 索引），在线业务表只有几十 MB。
写这些表的全是高频轮询的离线进程（tracker / shallow_worker / 各 worker 心跳），
它们和在线请求抢主库唯一的一把写锁。搬走后主库只剩在线路径自己写，约 35MB。
详细说明见 api/core/database.py 的 QUEUE_TABLES。

## 做法（与 migrate_split_db.py 相同的套路，多了「先建临时文件、最后改名」）

  1. 在 `queue.db.tmp` 按**原始 DDL** 建表、整表 INSERT...SELECT、建回所有索引，
     并把 sqlite_sequence 的水位带过去（AUTOINCREMENT 不能回退，否则会复用已删行的 id）
  2. 校验：小表逐行比对（EXCEPT），shallow_queue 行数 + 随机抽样
  3. 校验全部通过后：临时文件改名为 queue.db → 再 DROP 主库旧表
     顺序不能反：先 DROP 再改名，中间一旦中断，主库没表、queue.db 也不存在，
     应用启动时会建出一套空表，760 万行的去重记忆就丢了。
     先改名的话，中断时两边都有表，查询按 main 优先仍落到旧表，数据一致。
  4. `--vacuum` 回收主库空间（单独一步）

**安全约束**：
  - 迁移期间必须停掉所有读写进程（./run.sh stop）。脚本会检查是否还有别的进程
    打开着 platform.db，有就拒绝执行（--force 跳过检查，不建议）。
  - 主库的备份由调用方负责（见下面的「推荐顺序」），本脚本不做备份。
  - shallow_queue 里 done 的行是去重记忆，**不做任何清理**，原样搬。

用法：
    python migrate_split_queue.py --dry-run            # 看现状与计划
    python migrate_split_queue.py --migrate --yes      # 建库 + 搬数据 + 校验 + 改名 + 删旧表
    python migrate_split_queue.py --vacuum             # 回收主库空间

推荐顺序：
    ./run.sh stop
    python3 -I db_backup.py run                        # 或 sqlite3 .backup 到别处
    python migrate_split_queue.py --dry-run
    python migrate_split_queue.py --migrate --yes
    python migrate_split_queue.py --vacuum
    ./run.sh start
"""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
import time

PLATFORM_DIR = os.path.dirname(os.path.abspath(__file__))
if PLATFORM_DIR not in sys.path:
    sys.path.insert(0, PLATFORM_DIR)

from api.core.database import (  # noqa: E402
    QUEUE_SCHEMA, QUEUE_TABLES, get_db_path, get_queue_db_path)

BUSY_TIMEOUT_MS = 60000
# 超过这个行数的表只做「行数 + 抽样」校验，其余逐行 EXCEPT 比对
FULL_COMPARE_MAX_ROWS = 200_000
TMP_SCHEMA = "qtmp"
# 原始 DDL 里「CREATE TABLE <名>」/「CREATE [UNIQUE] INDEX <名>」，名字可能带引号
_TABLE_RE = re.compile(r'^(\s*CREATE\s+TABLE\s+)("?\w+"?)', re.IGNORECASE)
_INDEX_RE = re.compile(r'^(\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+)("?\w+"?)', re.IGNORECASE)


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None)   # 手动管理事务
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _size(path: str) -> str:
    try:
        return f"{os.path.getsize(path) / 1e9:.2f}GB"
    except OSError:
        return "—"


def _count(conn, table: str, schema: str = "main") -> int:
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {schema}.{table}").fetchone()[0]
    except sqlite3.Error:
        return -1


def _objects_for(conn, table: str, schema: str = "main") -> dict:
    """原始建表 DDL + 索引 DDL（跳过 sqlite_ 自动索引，它们随 UNIQUE/PK 约束自动重建）。"""
    tbl = conn.execute(
        f"SELECT sql FROM {schema}.sqlite_master WHERE type='table' AND name=?",
        (table,)).fetchone()
    idx = conn.execute(
        f"SELECT name, sql FROM {schema}.sqlite_master "
        "WHERE type='index' AND tbl_name=? AND sql IS NOT NULL", (table,)).fetchall()
    return {"table_sql": tbl["sql"] if tbl else None,
            "indexes": [(r["name"], r["sql"]) for r in idx]}


def _other_openers(paths: list[str]) -> list[str]:
    """除本进程外，还有谁打开着这些库文件（含 -wal/-shm）。只看 /proc，Linux 专用。"""
    targets = set()
    for p in paths:
        for suf in ("", "-wal", "-shm"):
            try:
                targets.add(os.path.realpath(p + suf))
            except OSError:
                pass
    me = os.getpid()
    out = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == me:
            continue
        fd_dir = f"/proc/{pid}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                if os.path.realpath(os.path.join(fd_dir, fd)) in targets:
                    with open(f"/proc/{pid}/cmdline", "rb") as f:
                        cmd = f.read().replace(b"\0", b" ").decode("utf-8", "replace")
                    out.append(f"PID {pid}: {cmd[:120]}")
                    break
            except OSError:
                continue
    return out


def show_status() -> None:
    main_path, q_path = get_db_path(), get_queue_db_path()
    print(f"主库   : {main_path}  ({_size(main_path)})")
    print(f"队列库 : {q_path}  ({_size(q_path) if os.path.exists(q_path) else '不存在'})")
    conn = _connect(main_path)
    has_q = os.path.exists(q_path)
    if has_q:
        conn.execute(f"ATTACH DATABASE ? AS {QUEUE_SCHEMA}", (q_path,))
    print(f"\n{'表':24s} {'主库行数':>12s} {'队列库行数':>12s}")
    for t in QUEUE_TABLES:
        m = _count(conn, t, "main")
        n = _count(conn, t, QUEUE_SCHEMA) if has_q else -1
        fmt = lambda v: f"{v:,}" if v >= 0 else "无表"
        print(f"  {t:22s} {fmt(m):>12s} {fmt(n):>12s}")
    conn.close()


def _verify(conn, t: str, rows: int, sample: int) -> bool:
    n = _count(conn, t, TMP_SCHEMA)
    if n != rows:
        print(f"[FAIL] {t}: 行数不一致 主库={rows:,} 新库={n:,}")
        return False
    if rows <= FULL_COMPARE_MAX_ROWS:
        diff = conn.execute(
            f"SELECT COUNT(*) FROM (SELECT * FROM main.{t} EXCEPT "
            f"SELECT * FROM {TMP_SCHEMA}.{t})").fetchone()[0]
        if diff:
            print(f"[FAIL] {t}: {diff} 行内容不一致")
            return False
        print(f"[ok]   {t}: {rows:,} 行，逐行比对一致")
        return True
    # 大表：随机抽样，按 rowid 比对（INTEGER PRIMARY KEY 的表 rowid 就是 id，搬运时保留）
    ids = [r[0] for r in conn.execute(
        f"SELECT rowid FROM main.{t} ORDER BY RANDOM() LIMIT ?", (sample,))]
    marks = ",".join("?" * len(ids))
    a = conn.execute(f"SELECT rowid, * FROM main.{t} WHERE rowid IN ({marks}) "
                     "ORDER BY rowid", ids).fetchall()
    b = conn.execute(f"SELECT rowid, * FROM {TMP_SCHEMA}.{t} WHERE rowid IN ({marks}) "
                     "ORDER BY rowid", ids).fetchall()
    if [tuple(r) for r in a] != [tuple(r) for r in b]:
        print(f"[FAIL] {t}: 抽样 {len(ids)} 行内容不一致")
        return False
    print(f"[ok]   {t}: {rows:,} 行，抽样 {len(ids)} 行一致")
    return True


def do_migrate(sample: int, force: bool) -> bool:
    main_path, q_path = get_db_path(), get_queue_db_path()
    tmp_path = q_path + ".tmp"
    if os.path.exists(q_path):
        print(f"[abort] {q_path} 已存在（已迁移过？）。先 --dry-run 看现状")
        return False
    openers = _other_openers([main_path])
    if openers and not force:
        print("[abort] 还有进程打开着主库，先 ./run.sh stop：")
        for o in openers:
            print("   ", o)
        return False
    for suf in ("", "-wal", "-shm", "-journal"):
        if os.path.exists(tmp_path + suf):
            os.remove(tmp_path + suf)          # 上次中断留下的半成品，本脚本自己建的
    os.makedirs(os.path.dirname(q_path), exist_ok=True)

    conn = _connect(main_path)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    # 临时库用 rollback journal（不开 WAL）：改名时只有一个文件，没有 -wal 要一起搬。
    # 应用 ATTACH 时会把它切成 WAL（见 database._attach_queue）。
    conn.execute(f"ATTACH DATABASE ? AS {TMP_SCHEMA}", (tmp_path,))
    conn.execute(f"PRAGMA {TMP_SCHEMA}.journal_mode=DELETE")
    conn.execute(f"PRAGMA {TMP_SCHEMA}.synchronous=OFF")      # 失败了整个文件重来
    conn.execute(f"PRAGMA {TMP_SCHEMA}.page_size=4096")

    plan = []
    for t in QUEUE_TABLES:
        objs = _objects_for(conn, t)
        if not objs["table_sql"]:
            print(f"[skip] {t}: 主库没有这张表")
            continue
        rows = _count(conn, t)
        ddl, n_sub = _TABLE_RE.subn(rf"\1{TMP_SCHEMA}.\2", objs["table_sql"], count=1)
        if not n_sub:
            print(f"[FAIL] {t}: 无法改写建表 DDL：{objs['table_sql'][:120]}")
            conn.close()
            return False
        t0 = time.time()
        print(f"[copy] {t}: {rows:,} 行 ...", flush=True)
        conn.execute("BEGIN")
        conn.execute(ddl)
        conn.execute(f"INSERT INTO {TMP_SCHEMA}.{t} SELECT * FROM main.{t}")
        conn.execute("COMMIT")
        t1 = time.time()
        for name, isql in objs["indexes"]:
            # sqlite_master 里存的是原文，名字后面常跟换行（多行 DDL），不能按空格替换
            stmt, n_sub = _INDEX_RE.subn(rf"\1{TMP_SCHEMA}.\2", isql, count=1)
            if not n_sub:
                print(f"[FAIL] {t}: 索引 {name} DDL 无法改写")
                conn.close()
                return False
            conn.execute(stmt)
        print(f"       数据 {t1 - t0:.1f}s，索引 {len(objs['indexes'])} 个 "
              f"{time.time() - t1:.1f}s", flush=True)
        if not _verify(conn, t, rows, sample):
            conn.close()
            return False
        plan.append((t, rows))

    # AUTOINCREMENT 水位：新库的 sqlite_sequence 只会记到「搬过来的最大 id」，
    # 而主库里可能更大（末尾的行被删过）。不带过去会复用已删行的 id。
    try:
        seqs = conn.execute("SELECT name, seq FROM main.sqlite_sequence").fetchall()
    except sqlite3.Error:
        seqs = []
    for r in seqs:
        if r["name"] in QUEUE_TABLES:
            conn.execute(f"UPDATE {TMP_SCHEMA}.sqlite_sequence SET seq=MAX(seq, ?) "
                         "WHERE name=?", (r["seq"], r["name"]))
            if conn.execute("SELECT changes()").fetchone()[0] == 0:
                conn.execute(f"INSERT INTO {TMP_SCHEMA}.sqlite_sequence(name, seq) "
                             "VALUES (?,?)", (r["name"], r["seq"]))
            print(f"[seq]  {r['name']}: {r['seq']:,}")
    conn.execute(f"ANALYZE {TMP_SCHEMA}")
    conn.execute(f"DETACH DATABASE {TMP_SCHEMA}")

    # 改名 → 删旧表（顺序见文件头说明）
    os.replace(tmp_path, q_path)
    print(f"[move] {tmp_path} → {q_path}  ({_size(q_path)})")
    conn.execute(f"ATTACH DATABASE ? AS {QUEUE_SCHEMA}", (q_path,))
    conn.execute(f"PRAGMA {QUEUE_SCHEMA}.journal_mode=WAL")
    conn.execute("BEGIN")
    for t, rows in plan:
        n = _count(conn, t, QUEUE_SCHEMA)
        if n != rows:
            conn.execute("ROLLBACK")
            print(f"[abort] {t}: 改名后核对行数不一致 {rows:,} vs {n:,}，主库未删表")
            conn.close()
            return False
        conn.execute(f"DROP TABLE main.{t}")
        print(f"[drop] main.{t}")
    conn.execute("COMMIT")
    conn.close()
    print("\n旧表已删除。主库文件要 --vacuum 之后才会变小。")
    return True


def do_vacuum(force: bool) -> None:
    main_path = get_db_path()
    openers = _other_openers([main_path])
    if openers and not force:
        print("[abort] 还有进程打开着主库：")
        for o in openers:
            print("   ", o)
        return
    print(f"VACUUM 前: {_size(main_path)}", flush=True)
    t0 = time.time()
    conn = _connect(main_path)
    conn.execute("VACUUM")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    print(f"VACUUM 后: {_size(main_path)}  耗时 {time.time() - t0:.1f}s")


def main() -> None:
    ap = argparse.ArgumentParser(description="把队列/水位/心跳表迁到 database/queue.db")
    ap.add_argument("--dry-run", action="store_true", help="只看现状")
    ap.add_argument("--migrate", action="store_true", help="搬数据+校验+改名+删旧表（需 --yes）")
    ap.add_argument("--vacuum", action="store_true", help="回收主库空间")
    ap.add_argument("--yes", action="store_true", help="确认不可逆操作")
    ap.add_argument("--force", action="store_true", help="跳过「主库仍被其它进程打开」检查")
    ap.add_argument("--sample", type=int, default=2000, help="大表抽样行数")
    a = ap.parse_args()
    if not (a.dry_run or a.migrate or a.vacuum):
        ap.print_help()
        return
    show_status()
    print()
    if a.migrate:
        if not a.yes:
            print("--migrate 会删除主库里的旧表，加 --yes 确认")
            return
        t0 = time.time()
        ok = do_migrate(a.sample, a.force)
        print(f"\n{'✅ 迁移完成' if ok else '❌ 迁移未完成，主库未删表'}  总耗时 {time.time() - t0:.1f}s\n")
        show_status()
    if a.vacuum:
        do_vacuum(a.force)


if __name__ == "__main__":
    main()

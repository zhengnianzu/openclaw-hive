# -*- coding: utf-8 -*-
"""tracker 写事务缩短的回归测试。

背景：旧版 read_new_lines 每次无条件 UPSERT 水位，Python sqlite3 在第一条 DML
处隐式 BEGIN，于是整轮几百个实例的 NFS 读都落在写事务里（实测 proxy_tracker
每轮持主库写锁 9.5~12.9s、task_tracker 5.7~6.4s），其它连接等满 busy_timeout
就报 database is locked。这里锁住三条契约：
  - 水位没变时 peek/read 不写库（连接不进入事务）
  - 读文件时连接不在写事务里（task_tracker / proxy_tracker 两条路径）
  - 每个实例提交一次，写锁不跨实例

运行：cd platform && PYTHONPATH=. python -m unittest test.test_short_txn
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PLATFORM_DIR not in sys.path:
    sys.path.insert(0, PLATFORM_DIR)

from api.core.config import settings  # noqa: E402

# 必须在任何 get_connection 之前指向临时库，避免作用到线上 platform.db
_TMP = tempfile.mkdtemp(prefix="short_txn_test_")
settings.DB_PATH = os.path.join(_TMP, "test_platform.db")

from api.core.database import get_connection, init_db, ensure_proxy_tables  # noqa: E402
from offline import task_tracker as tt  # noqa: E402
from offline import proxy_tracker as pt  # noqa: E402

IID = "__short_txn_inst__"
IID2 = "__short_txn_inst2__"


def _write(path, text, mode="a"):
    with open(path, mode, encoding="utf-8") as f:
        f.write(text)


class _Base(unittest.TestCase):
    def setUp(self):
        init_db()
        ensure_proxy_tables()
        self.dir = tempfile.mkdtemp(dir=_TMP)
        with get_connection() as conn:
            for t in ("tracker_state", "proxy_tracker_state", "shallow_queue",
                      "task_proxy_queue"):
                conn.execute(f"DELETE FROM {t} WHERE instance_id IN (?,?)", (IID, IID2))
            conn.commit()


class PeekTest(_Base):
    def test_unchanged_file_does_not_write(self):
        p = os.path.join(self.dir, "complete.jsonl")
        _write(p, "a.json\nb.json\n")
        with get_connection() as conn:
            self.assertEqual(tt.read_new_lines(conn, IID, p), ["a.json", "b.json"])
            conn.commit()
            # 第二次：文件没变 → 不返回新水位、连接不进入写事务
            lines, state = tt.peek_new_lines(conn, IID, p)
            self.assertEqual((lines, state), ([], None))
            self.assertEqual(tt.read_new_lines(conn, IID, p), [])
            self.assertFalse(conn.in_transaction)

    def test_append_then_partial_line(self):
        p = os.path.join(self.dir, "complete.jsonl")
        # 首行 >128 字节：头指纹只看前 128 字节，短文件追加会被当成「原地重写」
        _write(p, "a" * 140 + ".json\n")
        with get_connection() as conn:
            tt.read_new_lines(conn, IID, p)
            conn.commit()
            _write(p, "b.json\nc.js")             # 末行写了一半
            self.assertEqual(tt.read_new_lines(conn, IID, p), ["b.json"])
            conn.commit()
            _write(p, "on\n")
            self.assertEqual(tt.read_new_lines(conn, IID, p), ["c.json"])

    def test_from_start_ignores_saved_offset(self):
        p = os.path.join(self.dir, "complete.jsonl")
        _write(p, "a.json\n")
        with get_connection() as conn:
            tt.read_new_lines(conn, IID, p)
            conn.commit()
            lines, state = tt.peek_new_lines(conn, IID, p, from_start=True)
            self.assertEqual(lines, ["a.json"])
            self.assertIsNotNone(state)          # 一定返回水位（调用方会先清旧行）


class _SpyPeek:
    """包住 peek_new_lines，记录每次调用时连接是否已在事务里。"""

    def __init__(self, real):
        self.real = real
        self.in_txn = []

    def __call__(self, conn, *a, **kw):
        self.in_txn.append(conn.in_transaction)
        return self.real(conn, *a, **kw)


class TaskTrackerTxnTest(_Base):
    def _out_dir(self, name):
        d = os.path.join(self.dir, name)
        os.makedirs(d)
        _write(os.path.join(d, "complete.jsonl"), "x1.json\nx2.json\n")
        _write(os.path.join(d, "failed.jsonl"), "y1.json\n")
        return d

    def test_reads_happen_outside_write_txn(self):
        d = self._out_dir("o1")
        spy = _SpyPeek(tt.peek_new_lines)
        with mock.patch.object(tt, "peek_new_lines", spy), get_connection() as conn:
            n_lines, n_sub = tt._submit_incremental(conn, IID, d, priority=90)
            conn.commit()
        self.assertEqual((n_lines, n_sub), (3, 3))
        self.assertEqual(spy.in_txn, [False, False])

    def test_from_start_rescans_and_saves_offsets(self):
        d = self._out_dir("o2")
        with get_connection() as conn:
            tt._submit_incremental(conn, IID, d, priority=90)
            conn.commit()
            # 增量：没有新行
            self.assertEqual(tt._submit_incremental(conn, IID, d, priority=90)[0], 0)
            # 点击首轮：从头整扫
            self.assertEqual(
                tt._submit_incremental(conn, IID, d, priority=100, from_start=True)[0], 3)
            conn.commit()
            n = conn.execute("SELECT COUNT(*) FROM tracker_state WHERE instance_id=?",
                             (IID,)).fetchone()[0]
            self.assertEqual(n, 2)

    def test_run_once_commits_per_instance(self):
        dirs = {IID: self._out_dir("r1"), IID2: self._out_dir("r2")}
        insts = [{"instance_id": i, "config_path": i, "status": "running",
                  "src": 1, "req_status": "tracking"} for i in dirs]
        spy = _SpyPeek(tt.peek_new_lines)
        with mock.patch.object(tt, "pick_clicked", return_value=insts), \
                mock.patch.object(tt, "resolve_output_dir", side_effect=dirs.get), \
                mock.patch.object(tt, "peek_new_lines", spy):
            st = tt.run_once(0, max_pending=0)
        self.assertEqual(st["submitted"], 6)
        # 第二个实例读文件时，第一个实例的写事务必须已经提交
        self.assertEqual(spy.in_txn, [False] * 4)


class ProxyTrackerTxnTest(_Base):
    def test_reads_outside_txn_and_skip_when_unchanged(self):
        dirs = {}
        for i in (IID, IID2):
            d = os.path.join(self.dir, i)
            os.makedirs(d)
            _write(os.path.join(d, "complete.jsonl"), "t1.json\nt2.json\n")
            dirs[i] = d
        insts = [{"id": i, "config_path": i, "status": "running"} for i in dirs]
        spy = _SpyPeek(pt.peek_new_lines)
        with mock.patch.object(pt, "_proxy_instances", return_value=insts), \
                mock.patch.object(pt, "resolve_output_dir", side_effect=dirs.get), \
                mock.patch.object(pt, "peek_new_lines", spy):
            st = pt.run_once()
            self.assertEqual(st["submitted"], 4)
            self.assertEqual(spy.in_txn, [False, False])
            st = pt.run_once()                   # 文件没变：零投递
            self.assertEqual(st["submitted"], 0)
            self.assertEqual(spy.in_txn, [False] * 4)


if __name__ == "__main__":
    unittest.main()

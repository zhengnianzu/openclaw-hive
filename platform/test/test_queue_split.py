# -*- coding: utf-8 -*-
"""队列表分库（database/queue.db）回归测试。

锁住两件「错了不报错、只会悄悄丢数据」的事：
  - 迁移后任何建表/补列/补索引都不能在主库建出同名空表（会遮蔽 queuedata 的数据）
  - 迁移脚本原样搬数据、保留 AUTOINCREMENT 水位、搬完主库不再有这些表

运行：cd platform/test && PYTHONPATH=.. python -m unittest test_queue_split
"""
import os
import sys
import tempfile
import time
import unittest

PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PLATFORM_DIR not in sys.path:
    sys.path.insert(0, PLATFORM_DIR)

from api.core.config import settings  # noqa: E402

_TMP = tempfile.mkdtemp(prefix="queue_split_test_")
settings.DB_PATH = os.path.join(_TMP, "platform.db")

from api.core import database as db  # noqa: E402
import migrate_split_queue as msq  # noqa: E402
from offline import auto_tracker as at  # noqa: E402
from offline import shallow_query as sq  # noqa: E402
from offline import task_tracker as tt  # noqa: E402
from offline.heartbeat import write_heartbeat  # noqa: E402

IID = "__qsplit_inst__"


def _main_tables(conn):
    marks = ",".join("?" * len(db.QUEUE_TABLES))
    return sorted(r[0] for r in conn.execute(
        f"SELECT name FROM main.sqlite_master WHERE type='table' AND name IN ({marks})",
        db.QUEUE_TABLES))


class QueueSplitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.init_db()
        db.ensure_proxy_tables()
        with db.get_connection() as conn:
            at._ensure_state_table(conn)
            sq._ensure_lru(conn)
            for i in range(50):
                conn.execute(
                    "INSERT INTO shallow_queue (instance_id, config_name, local_state) "
                    "VALUES (?,?,?)", (IID, f"c{i}.json", "done" if i % 2 else "queued"))
            # 末尾的行删掉：AUTOINCREMENT 水位应停在 50，而不是搬过去后的最大 id 40
            conn.execute("DELETE FROM shallow_queue WHERE id > 40")
            conn.execute("INSERT INTO tracker_state (instance_id, file_path, inode, offset, "
                         "head_hash) VALUES (?,?,?,?,?)", (IID, "/x/complete.jsonl", 1, 10, "h"))
            conn.execute("INSERT INTO shallow_requests (instance_id) VALUES (?)", (IID,))
            conn.execute("INSERT INTO auto_tracker_state (instance_id) VALUES (?)", (IID,))
            conn.commit()
        write_heartbeat("qsplit", 1, time.time(), time.time(), 0, 0, "")
        assert not os.path.exists(db.get_queue_db_path())
        cls.ok = msq.do_migrate(sample=10, force=True)

    def test_migrated(self):
        self.assertTrue(self.ok)
        self.assertTrue(os.path.exists(db.get_queue_db_path()))
        self.assertFalse(os.path.exists(db.get_queue_db_path() + ".tmp"))
        with db.get_connection() as conn:
            self.assertEqual(db.queue_schema(conn), "queuedata")
            self.assertEqual(_main_tables(conn), [])
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM shallow_queue WHERE instance_id=?", (IID,)).fetchone()[0], 40)
            # done 行原样保留（去重记忆）
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM shallow_queue WHERE local_state='done'").fetchone()[0], 20)
            seq = conn.execute("SELECT seq FROM queuedata.sqlite_sequence "
                               "WHERE name='shallow_queue'").fetchone()[0]
            self.assertEqual(seq, 50)

    def test_ddl_after_migration_never_shadows(self):
        # 所有建表/自愈路径重跑一遍，主库里都不能冒出这些表
        db.init_db()
        db.ensure_shallow_extra_columns()
        db.ensure_proxy_tables()
        db.ensure_traj_extra_columns()
        with db.get_connection() as conn:
            at._ensure_state_table(conn)
            sq._ensure_lru(conn)
            conn.commit()
            self.assertEqual(_main_tables(conn), [])
            self.assertTrue(db._table_exists(conn, "shallow_queue"))
            self.assertIn("idx_shallow_queue_claim", db._index_names(conn, "shallow_queue"))

    def test_writers_land_in_queue_db(self):
        with db.get_connection() as conn:
            n = tt.submit_batch(conn, IID, ["new1.json"], priority=90)
            conn.commit()
            self.assertEqual(n, 1)
            row = conn.execute("SELECT id FROM queuedata.shallow_queue "
                               "WHERE config_name='new1.json'").fetchone()
            self.assertGreater(row[0], 50)        # 水位没回退，不复用已删行的 id
            # 跨库 JOIN（shallow_requests 在 queuedata，task_instances 在 main）照常可用
            tt.pick_clicked(conn)

    def test_qualify_is_idempotent(self):
        sql = ("CREATE TABLE IF NOT EXISTS shallow_queue (id INTEGER);"
               "CREATE INDEX IF NOT EXISTS idx_x ON shallow_queue(id);"
               "CREATE TABLE IF NOT EXISTS proxy_tracker_state (a TEXT)")
        once = db.qualify_queue_ddl(sql, "queuedata")
        self.assertEqual(once, db.qualify_queue_ddl(once, "queuedata"))
        self.assertIn("EXISTS queuedata.shallow_queue", once)
        self.assertIn("INDEX IF NOT EXISTS queuedata.idx_x ON shallow_queue", once)
        self.assertIn("EXISTS queuedata.proxy_tracker_state", once)
        # tracker_state 是 proxy_tracker_state 的后缀，不能被重复改写
        self.assertNotIn("proxy_queuedata.", once)


if __name__ == "__main__":
    unittest.main()

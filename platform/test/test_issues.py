# -*- coding: utf-8 -*-
"""问题单机制测试（unittest，无 pytest 依赖）。

覆盖：建单默认值、P0/P1 分级、值班默认处理人、非法状态流转、进入 resolved 必填、
闭环复盘完成后才可关闭、排班区间校验、权限依赖。

使用隔离临时 DB。运行：cd platform && python -m unittest test.test_issues -v
"""
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta

PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PLATFORM_DIR not in sys.path:
    sys.path.insert(0, PLATFORM_DIR)

from fastapi import HTTPException  # noqa: E402

from api.core import database as db  # noqa: E402
from api.models.issue import (  # noqa: E402
    IssueCreate,
    IssueRetrospective,
    IssueTransition,
    OncallCreate,
    IssueUpdate,
)
from api.routers import issues as r  # noqa: E402

ADMIN = {"username": "admin", "role": "admin"}
OPERATOR = {"username": "op", "role": "operator"}
VIEWER = {"username": "v", "role": "viewer"}


class IssueTestBase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._old_db_path = db.settings.DB_PATH
        db.settings.DB_PATH = os.path.join(self._tmpdir.name, "test.db")
        db.init_db()

    def tearDown(self):
        db.settings.DB_PATH = self._old_db_path
        self._tmpdir.cleanup()


class CreateIssueTest(IssueTestBase):
    def test_defaults(self):
        d = r.create_issue(IssueCreate(title="任务大面积失败"), VIEWER)
        self.assertEqual(d["status"], "open")
        self.assertEqual(d["severity"], "P1")
        self.assertEqual(d["category"], "缺陷")
        self.assertEqual(d["reporter"], "v")
        self.assertTrue(d["code"].startswith("ISS-"))
        self.assertEqual(len(d["histories"]), 1)
        self.assertEqual(d["histories"][0]["to_status"], "open")
        self.assertEqual(d["collaborators"], [])

    def test_p0_and_code_increments(self):
        a = r.create_issue(IssueCreate(title="A", severity="P0"), VIEWER)
        b = r.create_issue(IssueCreate(title="B", severity="P1"), VIEWER)
        self.assertEqual(a["severity"], "P0")
        self.assertNotEqual(a["code"], b["code"])
        self.assertEqual(int(b["code"].rsplit("-", 1)[1]), int(a["code"].rsplit("-", 1)[1]) + 1)

    def test_invalid_severity_rejected(self):
        with self.assertRaises(HTTPException):
            r.create_issue(IssueCreate(title="x", severity="P9"), VIEWER)

    def test_empty_title_rejected(self):
        with self.assertRaises(HTTPException):
            r.create_issue(IssueCreate(title="  "), VIEWER)

    def test_oncall_default_assignee(self):
        today = date.today().isoformat()
        r.create_oncall(
            OncallCreate(username="duty1", start_date=today, end_date=today), ADMIN
        )
        d = r.create_issue(IssueCreate(title="t"), VIEWER)
        self.assertEqual(d["assignee"], "duty1")
        self.assertEqual(d["oncall_username"], "duty1")

    def test_explicit_assignee_wins(self):
        today = date.today().isoformat()
        r.create_oncall(OncallCreate(username="duty1", start_date=today, end_date=today), ADMIN)
        d = r.create_issue(IssueCreate(title="t", assignee="alice"), VIEWER)
        self.assertEqual(d["assignee"], "alice")


class TransitionTest(IssueTestBase):
    def _create(self):
        return r.create_issue(IssueCreate(title="t"), VIEWER)["id"]

    def test_illegal_transition(self):
        iid = self._create()
        with self.assertRaises(HTTPException) as cm:
            r.transition_issue(iid, IssueTransition(to_status="closed"), OPERATOR)
        self.assertEqual(cm.exception.status_code, 400)

    def test_resolved_requires_root_cause(self):
        iid = self._create()
        r.transition_issue(iid, IssueTransition(to_status="in_progress"), OPERATOR)
        with self.assertRaises(HTTPException):
            r.transition_issue(iid, IssueTransition(to_status="resolved", resolution="修了"), OPERATOR)
        with self.assertRaises(HTTPException):
            r.transition_issue(iid, IssueTransition(to_status="resolved", root_cause="配置错"), OPERATOR)
        d = r.transition_issue(
            iid,
            IssueTransition(to_status="resolved", root_cause="配置错", resolution="改配置"),
            OPERATOR,
        )
        self.assertEqual(d.status, "resolved")
        self.assertIsNotNone(d.resolved_at)
        self.assertEqual(d.root_cause, "配置错")

    def test_close_requires_retrospective(self):
        iid = self._create()
        r.transition_issue(iid, IssueTransition(to_status="in_progress"), OPERATOR)
        r.transition_issue(
            iid, IssueTransition(to_status="resolved", root_cause="r", resolution="s"), OPERATOR
        )
        r.transition_issue(iid, IssueTransition(to_status="verified"), OPERATOR)
        with self.assertRaises(HTTPException):
            r.transition_issue(iid, IssueTransition(to_status="closed"), OPERATOR)
        # 只保存但不完成也不行
        r.save_retrospective(
            iid, IssueRetrospective(root_cause="r", resolution="s", complete=False), OPERATOR
        )
        with self.assertRaises(HTTPException):
            r.transition_issue(iid, IssueTransition(to_status="closed"), OPERATOR)
        r.save_retrospective(
            iid,
            IssueRetrospective(
                root_cause="r",
                resolution="s",
                prevention="加校验",
                action_items=[{"content": "补监控", "owner": "op", "done": False}],
                complete=True,
            ),
            OPERATOR,
        )
        d = r.transition_issue(iid, IssueTransition(to_status="closed", note="已复盘"), OPERATOR)
        self.assertEqual(d.status, "closed")
        self.assertEqual(d.action_items[0]["content"], "补监控")
        self.assertEqual(len(d.histories), 5)


class DirectResolveTest(IssueTestBase):
    def test_open_can_go_directly_to_verified_with_root_cause(self):
        iid = r.create_issue(IssueCreate(title="t", severity="P0"), VIEWER)["id"]
        with self.assertRaises(HTTPException):
            r.transition_issue(iid, IssueTransition(to_status="verified"), OPERATOR)
        d = r.transition_issue(
            iid, IssueTransition(to_status="verified", root_cause="r", resolution="s"), OPERATOR
        )
        self.assertEqual(d.status, "verified")
        self.assertIsNotNone(d.verified_at)
        self.assertIsNotNone(d.resolved_at)


class OncallTest(IssueTestBase):
    def test_rejects_bad_range(self):
        with self.assertRaises(HTTPException):
            r.create_oncall(
                OncallCreate(username="a", start_date="2026-12-10", end_date="2026-12-01"), ADMIN
            )

    def test_current_only_today(self):
        today = date.today()
        past = (today - timedelta(days=10)).isoformat()
        r.create_oncall(
            OncallCreate(username="old", start_date=past, end_date=past), ADMIN
        )
        r.create_oncall(
            OncallCreate(username="now", start_date=today.isoformat(), end_date=today.isoformat()),
            ADMIN,
        )
        cur = r.oncall_current(VIEWER)
        self.assertEqual([c.username for c in cur], ["now"])


class PermissionTest(unittest.TestCase):
    def test_viewer_cannot_assign_or_transition(self):
        from api.core.security import require_operator

        with self.assertRaises(HTTPException):
            require_operator(VIEWER)
        self.assertEqual(require_operator(OPERATOR)["username"], "op")


if __name__ == "__main__":
    unittest.main()

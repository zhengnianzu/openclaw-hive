"""Exercise the authenticated HTTP contract with synthetic data and a real OpenSSL recipient."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

PLATFORM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM))
sys.path.insert(0, str(PLATFORM.parent))
from api.core.security import get_current_user
from api.routers import instances
from utils import student_inbox


class SealedStudentInputTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        db = self.root / "cases.db"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE task_instances (id, config_path, created_by, create_params)")
            for task, harness in [("a", "dsh"), ("b", "dsh"), ("teacher", "openclaw")]:
                instance = self.root / task
                instance.mkdir()
                config = instance / "config.yaml"
                config.touch()
                conn.execute("INSERT INTO task_instances VALUES (?,?,?,?)", (
                    task, str(config), "owner", json.dumps({"harness_type": harness})))

        @contextmanager
        def connection():
            con = sqlite3.connect(db)
            con.row_factory = sqlite3.Row
            try:
                yield con
            finally:
                con.close()

        self.enterContext(patch.object(instances, "get_connection", connection))
        app = FastAPI()
        app.include_router(instances.router)
        self.identity = {"username": "owner", "role": "operator"}
        app.dependency_overrides[get_current_user] = lambda: self.identity
        self.client = self.enterContext(TestClient(app))
        self.path = "/api/instances/a/student-inputs/"
        self.clear = b'{"methodology":{"guidance":"SYNTHETIC_PRIVATE_MARKER"}}'
        self.sha = hashlib.sha256(self.clear).hexdigest()

    def seal(self):
        result = self.client.get(self.path + "recipient")
        self.assertEqual(result.status_code, 200, result.text)
        pem = self.root / "public-cert.pem"
        pem.write_text(result.json()["certificate"])
        return subprocess.run(["openssl", "cms", "-encrypt", "-binary", "-aes-256-gcm",
                               "-outform", "DER", "-recip", str(pem)], input=self.clear,
                              capture_output=True, check=True).stdout

    def put(self, path, data):
        return self.client.put(path, content=data, headers={"Content-Type": "application/pkcs7-mime"})

    def test_retry_and_cross_instance(self):
        sealed = self.seal()
        self.assertNotIn(self.clear, sealed)
        with ThreadPoolExecutor(3) as pool:
            codes = list(pool.map(lambda _: self.put(self.path + self.sha, sealed).status_code, range(3)))
        self.assertEqual(codes, [200, 200, 200])
        self.assertEqual(self.put(self.path.replace("/a/", "/b/") + self.sha, sealed).status_code, 400)
        self.assertEqual(self.put(self.path + "0" * 64, sealed).status_code, 400)
        cfg = self.root / "a/config.yaml"
        self.assertEqual(student_inbox.read(cfg, self.sha), self.clear)
        saved = student_inbox.directory(cfg) / (self.sha + ".cms")
        saved.write_bytes(b"damaged")
        with self.assertRaises(ValueError):
            student_inbox.read(cfg, self.sha)
        self.assertEqual(self.put(self.path + self.sha, sealed).status_code, 200)
        self.assertEqual(student_inbox.read(cfg, self.sha), self.clear)
        for f in student_inbox.directory(cfg).rglob("*"):
            if f.is_file():
                self.assertNotIn(self.clear, f.read_bytes())

    def test_bad_content_and_permissions(self):
        self.assertEqual(self.put(self.path + self.sha, self.clear).status_code, 400)
        self.assertEqual(self.put(self.path + "bad", b"x").status_code, 400)
        self.assertEqual(self.client.put(self.path + self.sha, json={}).status_code, 415)
        self.assertEqual(self.put(self.path + self.sha, b"x" * (16 * 1024 * 1024 + 1)).status_code, 413)
        self.clear = b"[]"
        self.assertEqual(self.put(self.path + hashlib.sha256(self.clear).hexdigest(), self.seal()).status_code, 400)
        self.assertEqual(self.client.get(self.path.replace("/a/", "/teacher/") + "recipient").status_code, 400)
        self.identity["username"] = "someone-else"
        self.assertEqual(self.client.get(self.path + "recipient").status_code, 404)
        self.assertEqual(self.put(self.path + self.sha, self.clear).status_code, 404)
        self.identity["role"] = "viewer"
        self.assertEqual(self.client.get(self.path + "recipient").status_code, 403)
        self.identity["role"] = "admin"
        self.assertEqual(self.client.get(self.path + "recipient").status_code, 200)

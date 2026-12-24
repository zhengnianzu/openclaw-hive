import asyncio
import errno
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from api.services.instance_configs import prepare_configs


class StudentConfigSnapshotTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.shared = self.root / "dataset-cache"
        self.shared.mkdir()
        (self.shared / "case.json").write_text("{}")
        self.uri = "obs://test/batch/task_configs/"
        self.config = {}
        self.calls = 0

    async def download(self, path):
        self.calls += 1
        nested = path / "task_configs"
        nested.mkdir()
        (nested / "case.json").write_text(json.dumps(self.config))

    async def prepare(self, name, *, dsh=True, download=None):
        instance = self.root / name
        instance.mkdir(exist_ok=True)
        return await prepare_configs(instance, self.uri, self.shared, dsh, download or self.download)

    async def test_toggle_at_same_uri_and_retry_existing_run(self):
        plain = await self.prepare("teacher")
        self.config = {"dsh_harness": {"student_assistance": {"ref": "case/assistance.json"}}}
        student = await self.prepare("student")
        self.config = {}
        again = await self.prepare("next-teacher")
        retried = await self.prepare("student")
        self.assertEqual(self.calls, 3)
        self.assertEqual((plain / "case.json").read_text(), "{}")
        self.assertEqual((again / "case.json").read_text(), "{}")
        self.assertIn("student_assistance", (student / "case.json").read_text())
        self.assertEqual(student, retried)
        self.assertEqual((self.shared / "case.json").read_text(), "{}")

    async def test_partial_download_is_not_published(self):
        async def fail(path):
            await self.download(path)
            raise RuntimeError("incomplete transfer")
        with self.assertRaisesRegex(RuntimeError, "incomplete transfer"):
            await self.prepare("retry", download=fail)
        self.assertEqual(list((self.root / "retry").iterdir()), [])
        self.assertTrue((await self.prepare("retry") / "case.json").is_file())
        self.assertEqual(self.calls, 2)

    async def test_concurrent_preparation_uses_one_complete_snapshot(self):
        both_started = asyncio.Event()
        async def download(path):
            await self.download(path)
            if self.calls == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=5)
        a, b = await asyncio.gather(*(self.prepare("same", download=download) for _ in range(2)))
        self.assertEqual(a.resolve(), b.resolve())
        self.assertTrue((a / "case.json").is_file())
        self.assertEqual(len(list((self.root / "same").rglob("case.json"))), 1)

    async def test_cancelled_download_leaves_no_published_snapshot(self):
        started = asyncio.Event()

        async def wait_after_write(path):
            await self.download(path)
            started.set()
            await asyncio.Event().wait()

        pending = asyncio.create_task(self.prepare("interrupted", download=wait_after_write))
        await asyncio.wait_for(started.wait(), timeout=5)
        self.assertFalse((self.root / "interrupted" / "configs").exists())
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertEqual(list((self.root / "interrupted").iterdir()), [])
        self.assertTrue((await self.prepare("interrupted") / "case.json").is_file())

    async def test_other_harness_reuses_shared_cache(self):
        download = AsyncMock()
        result = await self.prepare("hermes", dsh=False, download=download)
        self.assertEqual(result.resolve(), self.shared.resolve())
        download.assert_not_awaited()

    async def test_production_storage_rejects_rename_for_dsh_and_other_harnesses(self):
        failure = PermissionError(errno.EPERM, "rename unsupported on instance volume")
        with patch("os.rename", side_effect=failure), patch("os.replace", side_effect=failure):
            for name, dsh in (("dsh", True), ("hermes", False)):
                with self.subTest(name=name):
                    result = await self.prepare(name, dsh=dsh)
                    self.assertTrue((result / "case.json").is_file())
                    self.assertTrue((self.root / name / "configs").is_symlink())
                    self.assertEqual(await self.prepare(name, dsh=dsh), result)

    async def test_reuse_snapshot_from_previous_version_with_a_stale_cache_link(self):
        instance = self.root / "existing"
        instance.mkdir()
        source_id = hashlib.sha256(self.uri.encode()).hexdigest()
        snapshot = instance / f"dsh-configs-{source_id}"
        snapshot.mkdir()
        (snapshot / "case.json").write_text("frozen")
        (instance / "configs").symlink_to(self.shared, target_is_directory=True)
        result = await self.prepare("existing")
        self.assertEqual((result / "case.json").read_text(), "frozen")
        self.assertEqual(self.calls, 0)

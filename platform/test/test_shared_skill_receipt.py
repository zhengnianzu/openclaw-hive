"""Instance creation resolves only a final, matching shared-library batch receipt."""
import json
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from fastapi import HTTPException
from api.routers import instances, obs


class SharedSkillReceiptTests(unittest.IsolatedAsyncioTestCase):
    async def test_resolve_new_receipt_and_leave_existing_inputs_alone(self):
        bucket = "obs://fixture"
        root = bucket + "/sample/harness-inputs/" + "a" * 64
        cfg = root + "/task_configs/"
        receipt = {"obs_uri": root, "task_configs_uri": cfg, "environments_uri": root + "/environments/",
                   "skill_dir": bucket + "/shared/skills"}
        cat = AsyncMock(return_value=json.dumps(receipt))
        with (
            patch.object(instances.settings, "OBS_BUCKET", bucket),
            patch.object(obs, "_object_size", AsyncMock(return_value=100)) as size,
            patch.object(obs, "run_obsutil", cat),
        ):
            self.assertIsNone(await instances._batch_input_dirs("old/task_configs/"))
            cat.assert_not_awaited()
            size.assert_not_awaited()
            self.assertEqual(await instances._batch_input_dirs(cfg), (receipt["skill_dir"], root))
            cat.assert_awaited_once_with(["cat", root + "/student_batch.json"])
            for invalid in [dict(receipt, obs_uri=bucket + "/other"),
                            dict(receipt, skill_dir="obs://other/skills"),
                            dict(receipt, environments_uri=bucket + "/other/environments/"), {}]:
                cat.return_value = json.dumps(invalid)
                with self.assertRaises(HTTPException):
                    await instances._batch_input_dirs(cfg)
            cat.reset_mock()
            size.return_value = obs.CAT_MAX_BYTES + 1
            with self.assertRaises(HTTPException):
                await instances._batch_input_dirs(cfg)
            cat.assert_not_awaited()


    async def test_create_accepts_receipt_environment_and_keeps_bucket_boundary(self):
        root = "obs://fixture/run/harness-inputs/" + "a" * 64
        class Resolved(Exception):
            pass

        with (
            patch.object(instances, "_batch_input_dirs", AsyncMock(return_value=("library", root))),
            patch.object(instances, "_get_instance_dir", side_effect=Resolved),
        ):
            for profile in ["", root, root + "/environments/", root.removeprefix("obs://fixture/") + "/environments/"]:
                req = SimpleNamespace(user_config_dir=root + "/task_configs/", user_profile_dir=profile, task_name="test")
                with self.assertRaises(Resolved):
                    await instances.create_instance(req, {})
                self.assertEqual((req.user_profile_dir, req.skill_dir), (root + "/", "library"))
            for profile in [root + "/elsewhere", root.replace("fixture", "other") + "/environments/"]:
                req = SimpleNamespace(user_config_dir=root + "/task_configs/", user_profile_dir=profile)
                with self.assertRaises(HTTPException) as error:
                    await instances.create_instance(req, {})
                self.assertEqual(error.exception.status_code, 400)

"""Integration at the platform → Hive runner boundary using synthetic OBS and sandbox I/O."""
import hashlib
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from omegaconf import OmegaConf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from api.routers import instances
from test_resume_restore import _make_task, hive


class StudentHiveEntryTest(IsolatedAsyncioTestCase):
    async def test_platform_preserves_source_for_hive_and_rejects_wrong_template(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            yaml_path = root / "config.yaml"
            origin = "obs://test/jobs/task_configs/"
            hint = b'{"skills":[],"methodology":{}}'
            binding = {"ref": "case/assistance.json", "sha256": hashlib.sha256(hint).hexdigest()}
            case = {"system": {"platform": ["linux"]}, "agents": [{"name": "main"}],
                    "queries": [{"agent_name": "main", "text": "draw"}],
                    "dsh_harness": {"student_assistance": binding}}
            OmegaConf.save(OmegaConf.create({
                "s3": {"bucket_name": "obs://test"},
                "run_config": {"harness_type": "dsh", "task": {}, "obs": {"user_config_download_path": "jobs/task_configs"}},
            }), yaml_path)
            async def download(args, timeout):
                self.assertEqual(args[2], origin)
                (Path(args[3]) / "case.json").write_text(json.dumps(case))
                return 0, "", ""

            with patch.object(instances, "_async_subprocess_run", side_effect=download), \
                    patch.object(instances, "get_connection"):
                n = await instances._prepare_instance("test", {
                    "config_path": str(yaml_path), "create_params": json.dumps({"user_config_dir": "jobs/task_configs/"})
                })
            self.assertEqual(n, 1)
            run = OmegaConf.load(yaml_path).run_config
            task = _make_task("dsh")
            task.config.obs_config = hive.ObsBucketConfig(**run.obs)
            task.config.task_output_path = tmp
            template = Path(__file__).resolve().parents[1] / "settings/sandbox/linux_example.yaml"
            sandbox_key = next(iter(OmegaConf.load(template).sandbox))
            task.config.sandbox_config = hive.SandboxConfig(sandbox_type=sandbox_key, harness_type="dsh")
            task.config.enable_pip_install = False
            task._upload_file = AsyncMock()
            path = str(Path(run.task.task_input_path) / "case.json")
            self.assertEqual(task.config.obs_config.user_config_download_path, "")
            self.assertEqual(task.config.obs_config.user_config_source, origin)
            async def transport(argv, timeout):
                if argv[0] == "openssl":
                    Path(argv[argv.index("-out") + 1]).write_bytes(b"sealed fixture")
                else:
                    self.assertEqual(argv[1:3], ["cp", "obs://test/jobs/private_assistance/case/assistance.json"])
                    Path(argv[3]).write_bytes(hint)

            with patch.dict(os.environ, LEGO_STUDENT_RECIPIENT_CERT=str(root / "fixture.pem")), \
                    patch("utils.student_assistance._run", side_effect=transport) as io, \
                    patch("utils.student_assistance.TemporaryDirectory",
                          side_effect=lambda **kw: TemporaryDirectory(dir=root)):
                (root / "fixture.pem").touch()
                await task._upload_data_config(path)
                self.assertEqual(io.await_count, 2)
                self.assertEqual(task._upload_file.await_args_list[0].args[0], "sealed Student input")
                public = json.loads(Path(task._upload_file.await_args.args[1]).read_bytes())
                self.assertEqual(public["system"]["platform"], ["linux"])
                self.assertEqual(public["dsh_harness"]["student_assistance"], binding)
                # The worker derives the OS from the actual template even when a task claims Linux.
                task.config.sandbox_config.sandbox_type = "windows"
                with self.assertRaisesRegex(ValueError, "Linux DSH main query"):
                    await task._upload_data_config(path)
                task.config.sandbox_config.harness_type = "openclaw"
                with self.assertRaisesRegex(ValueError, "DSH template"):
                    await task._upload_data_config(path)
                self.assertEqual(io.await_count, 2)

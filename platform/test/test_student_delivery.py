"""Instance signing and fail-closed delivery, using synthetic controller/sandbox identities."""
import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from utils import student_assistance, student_cms


class StudentDeliveryTests(unittest.TestCase):
    def test_only_first_controller_can_sign_tickets(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            box = root / "sandbox"
            student_cms.recipient(box)
            cert, key = student_cms.recipient(root / "one")
            second, other_key = student_cms.recipient(root / "two")
            student_cms.bind_signer(box, cert.read_bytes())
            student_cms.bind_signer(box, cert.read_bytes())
            with self.assertRaises(PermissionError):
                student_cms.bind_signer(box, second.read_bytes())
            for signer, private_key in ((cert, key), (second, other_key)):
                signed = subprocess.run(["openssl", "cms", "-sign", "-binary", "-nodetach",
                                         "-outform", "DER", "-signer", str(signer), "-inkey",
                                         str(private_key)], input=b"test", check=True, capture_output=True)
                if signer == cert:
                    self.assertEqual(student_cms.verified_ticket(signed.stdout, box), b"test")
                else:
                    with self.assertRaisesRegex(ValueError, "signature mismatch"):
                        student_cms.verified_ticket(signed.stdout, box)
            with self.assertRaisesRegex(ValueError, "signature mismatch"):
                student_cms.verified_ticket(b"unsigned", box)

    def test_missing_input_stops_before_obs_and_sandbox(self):
        with TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "instance.yaml"
            cfg.touch()
            task = SimpleNamespace(config=SimpleNamespace(run_config_file=str(cfg),
                obs_config=SimpleNamespace(user_config_source="obs://synthetic/set/tasks/")),
                _student_recipient=AsyncMock(), _upload_file=AsyncMock())
            spec = {"ref": "case/assistance.json", "sha256": hashlib.sha256(b"{}").hexdigest()}
            data = {"harness_type": "dsh", "dsh_harness": {"student_assistance": spec,
                    "student_delivery": "managed"}, "system": {"platform": ["linux"]},
                    "queries": [{"agent_name": "main", "text": "test"}]}
            with patch.object(student_assistance, "_run", new_callable=AsyncMock) as run:
                with self.assertRaisesRegex(ValueError, "missing"):
                    asyncio.run(student_assistance.stage(task, "case.json", data))
                run.assert_not_called()
                task._student_recipient.assert_not_called()
                task._upload_file.assert_not_called()

    def test_managed_ticket_is_sealed_to_bound_sandbox(self):
        """AC2/AC3 wiring: inbox → sandbox bind → signed ticket → sealed upload, no plaintext."""
        hint = b'{"methodology":{"guidance":"SYNTHETIC_SEALED_MARKER"}}'
        digest = hashlib.sha256(hint).hexdigest()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "instance" / "config.yaml"
            cfg.parent.mkdir()
            cfg.touch()
            box = root / "sandbox"
            sandbox_cert, sandbox_key = student_cms.recipient(box)
            from utils import student_inbox
            controller_cert, _ = student_inbox.recipient(student_inbox.directory(str(cfg)))
            sealed = subprocess.run(
                ["openssl", "cms", "-encrypt", "-binary", "-aes-256-gcm", "-outform", "DER",
                 "-recip", str(controller_cert)], input=hint, capture_output=True, check=True).stdout
            student_inbox.put(str(cfg), digest, sealed)
            models = root / "models.json"
            models.write_text(json.dumps({"main": {"api": "openai-completions", "model": "m",
                                                   "base_url": "http://127.0.0.1:1", "api_key": "k"}}))
            uploaded = {}

            async def bind(controller_cert):
                student_cms.bind_signer(box, controller_cert)
                return sandbox_cert.read_bytes()

            async def upload(_label, local, _remote):
                uploaded["bytes"] = Path(local).read_bytes()

            task = SimpleNamespace(
                sandbox_suffix="s", resume_traj=False, _student_recipient=bind, _upload_file=upload,
                config=SimpleNamespace(run_config_file=str(cfg), suffix_api_keys=False,
                    sandbox_config=SimpleNamespace(user_proxy_model_local_file=str(models)),
                    obs_config=SimpleNamespace(user_config_source="obs://synthetic/set/tasks/")),
            )
            data = {"harness_type": "dsh", "system": {"platform": ["linux"]},
                    "dsh_harness": {"student_assistance": {"ref": "case/assistance.json",
                                                           "sha256": digest}},
                    "queries": [{"agent_name": "main", "text": "q", "session_name": "main"}]}
            _, sealed_digest = asyncio.run(student_assistance.stage(task, "case.json", data))
            blob = uploaded["bytes"]
            self.assertNotIn(b"SYNTHETIC_SEALED_MARKER", blob)
            self.assertEqual(sealed_digest, hashlib.sha256(blob).hexdigest())
            self.assertTrue(blob.startswith(b"LSA1\0"))
            clear = subprocess.run(
                ["openssl", "cms", "-decrypt", "-binary", "-inform", "DER", "-inkey", str(sandbox_key)],
                input=blob[5:], capture_output=True, check=True).stdout
            # The outer CMS hides the payload; the inner layer is a controller-signed
            # ticket the private worker verifies before exposing any plaintext.
            ticket = json.loads(student_cms.verified_ticket(clear, box))
            self.assertEqual(ticket["sha256"], digest)
            self.assertEqual(ticket["object"], f"instance:{cfg.parent.name}/case/assistance.json")
            self.assertEqual(set(ticket["models"]), {"tracker", "editor", "critic"})
            for route in ticket["models"].values():
                self.assertEqual(route, {"model": "m", "base_url": "http://127.0.0.1:1", "api_key": "k"})
            self.assertEqual(json.loads(ticket["original"]), json.loads(hint))

    def test_managed_accepts_anthropic_messages_and_forwards_api(self):
        hint = b'{"methodology":{"guidance":"SYNTHETIC_ANTHROPIC_MARKER"}}'
        digest = hashlib.sha256(hint).hexdigest()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "instance" / "config.yaml"
            cfg.parent.mkdir()
            cfg.touch()
            box = root / "sandbox"
            sandbox_cert, sandbox_key = student_cms.recipient(box)
            from utils import student_inbox
            controller_cert, _ = student_inbox.recipient(student_inbox.directory(str(cfg)))
            sealed = subprocess.run(
                ["openssl", "cms", "-encrypt", "-binary", "-aes-256-gcm", "-outform", "DER",
                 "-recip", str(controller_cert)], input=hint, capture_output=True, check=True).stdout
            student_inbox.put(str(cfg), digest, sealed)
            models = root / "models.json"
            models.write_text(json.dumps({"main": {"api": "anthropic-messages", "model": "claude-opus-4-7",
                                                   "base_url": "http://127.0.0.1:8082", "api_key": "k"}}))
            uploaded = {}

            async def bind(ctrl_cert):
                student_cms.bind_signer(box, ctrl_cert)
                return sandbox_cert.read_bytes()

            async def upload(_label, local, _remote):
                uploaded["bytes"] = Path(local).read_bytes()

            task = SimpleNamespace(
                sandbox_suffix="s", resume_traj=False, _student_recipient=bind, _upload_file=upload,
                config=SimpleNamespace(run_config_file=str(cfg), suffix_api_keys=False,
                    sandbox_config=SimpleNamespace(user_proxy_model_local_file=str(models)),
                    obs_config=SimpleNamespace(user_config_source="obs://synthetic/set/tasks/")),
            )
            data = {"harness_type": "dsh", "system": {"platform": ["linux"]},
                    "dsh_harness": {"student_assistance": {"ref": "case/assistance.json",
                                                           "sha256": digest}},
                    "queries": [{"agent_name": "main", "text": "q", "session_name": "main"}]}
            asyncio.run(student_assistance.stage(task, "case.json", data))
            clear = subprocess.run(
                ["openssl", "cms", "-decrypt", "-binary", "-inform", "DER", "-inkey", str(sandbox_key)],
                input=uploaded["bytes"][5:], capture_output=True, check=True).stdout
            ticket = json.loads(student_cms.verified_ticket(clear, box))
            for route in ticket["models"].values():
                self.assertEqual(route, {"model": "claude-opus-4-7", "base_url": "http://127.0.0.1:8082",
                                         "api_key": "k", "api": "anthropic-messages"})

    def test_managed_rejects_unsupported_protocol_before_contacting_sandbox(self):
        hint = b"{}"
        digest = hashlib.sha256(hint).hexdigest()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "instance" / "config.yaml"
            cfg.parent.mkdir()
            cfg.touch()
            from utils import student_inbox
            cert, _ = student_inbox.recipient(student_inbox.directory(str(cfg)))
            sealed = subprocess.run(
                ["openssl", "cms", "-encrypt", "-binary", "-aes-256-gcm", "-outform", "DER",
                 "-recip", str(cert)], input=hint, capture_output=True, check=True).stdout
            student_inbox.put(str(cfg), digest, sealed)
            models = root / "models.json"
            models.write_text(json.dumps({"main": {"api": "other-protocol", "model": "m",
                                                   "base_url": "http://127.0.0.1:1"}}))
            task = SimpleNamespace(
                sandbox_suffix="s", resume_traj=False, _student_recipient=AsyncMock(),
                _upload_file=AsyncMock(),
                config=SimpleNamespace(run_config_file=str(cfg), suffix_api_keys=False,
                    sandbox_config=SimpleNamespace(user_proxy_model_local_file=str(models)),
                    obs_config=SimpleNamespace(user_config_source="obs://synthetic/set/tasks/")),
            )
            data = {"harness_type": "dsh", "system": {"platform": ["linux"]},
                    "dsh_harness": {"student_assistance": {"ref": "case/assistance.json",
                                                           "sha256": digest}},
                    "queries": [{"agent_name": "main", "text": "q"}]}
            with self.assertRaisesRegex(ValueError, "OpenAI"):
                asyncio.run(student_assistance.stage(task, "case.json", data))
            task._student_recipient.assert_not_called()
            task._upload_file.assert_not_called()

    def test_role_routes_only_use_trusted_main(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "model.json"
            main = {"api": "openai-completions", "model": "test", "api_key": "synthetic",
                    "base_url": "http://localhost", "ignored": True}
            task = SimpleNamespace(sandbox_suffix="x", config=SimpleNamespace(suffix_api_keys=True,
                sandbox_config=SimpleNamespace(user_proxy_model_local_file=str(path))))
            path.write_text(json.dumps({"main": main, "other": {"model": "wrong"}}))
            routes = student_assistance._main_routes(task)
            self.assertEqual(set(routes), {"editor", "critic", "tracker"})
            for route in routes.values():
                self.assertEqual(route, {"api_key": "synthetic_x", "model": "test",
                                         "base_url": "http://localhost"})
            main["api"] = "other-protocol"
            path.write_text(json.dumps({"main": main}))
            with self.assertRaisesRegex(ValueError, "OpenAI"):
                student_assistance._main_routes(task)

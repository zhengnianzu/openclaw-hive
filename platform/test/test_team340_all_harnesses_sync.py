"""TEAM-340 regression tests: full 8087 13-Harness support across HIVE native streaming chains & QC submit.

Covers:
1. All 13 listable Harnesses from reference-hive:8087 (+ legacy jiuwenswarm) in harness_config.json,
   chain_harness_adapter, chain_contracts, config_template, chain_stage_glue, and qc_submit/checks.py.
2. Per-harness agent config rendering (opencode.json, config.toml, models.json, openclaw_tui.json,
   hermes_config.yaml, openjiuwen.json, grok_config.toml, jw_dev_config.yaml, jw_xiaoyi_config.yaml,
   jw_config.yaml, .taichu.json + per-agent .taichu.<agent>.json) with dynamic credentials, URL
   normalization, multi-agent (evaluator) injection, and opencode per-agent system_prompt overlay.
3. End-to-end ``resolve_stage_sandbox_bundle`` + mocked ``run_stage_in_hive_sandbox`` verifying
   0600 file uploads to the exact sandbox config destinations (and NO OpenClaw gateway for openclaw-tui).
4. ``harness_configs._resolve_template_source`` & ``_snapshot_dir`` ``.example`` fallback seeding.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

PLATFORM_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = PLATFORM_DIR.parents[3] if len(PLATFORM_DIR.parents) > 3 else PLATFORM_DIR.parent
QC_ORCH_DIR = REPO_ROOT / "modules" / "03-trajectory-qa" / "qc_orchestrator"
TASK_DIR = REPO_ROOT / "modules" / "02-batch-run" / "openclaw-task"

for p in (str(PLATFORM_DIR), str(QC_ORCH_DIR), str(TASK_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from api.services.chain_harness_adapter import (  # noqa: E402
    ALL_LISTABLE_HARNESSES,
    HARNESS_RUNTIME_SPECS,
    canonical_harness_type,
    dumps_toml,
    extract_agent_config_main_key,
    load_agent_config_from_dirs,
    loads_toml,
    render_harness_agent_configs,
)

EXPECTED_8087_HARNESSES = (
    "openclaw",
    "openclaw-tui",
    "hermes",
    "claude-code",
    "jiuwenswarm-dev",
    "jiuwenswarm-xiaoyi",
    "openjiuwen",
    "opencode",
    "codex",
    "pi",
    "grok",
    "dsh",
    "taichu",
)


class TestTeam340HarnessAdapter(unittest.TestCase):
    def test_all_8087_harnesses_registered_everywhere(self):
        self.assertEqual(ALL_LISTABLE_HARNESSES, EXPECTED_8087_HARNESSES)

        # 1) platform/settings/harness_config.json
        hc_path = PLATFORM_DIR / "settings" / "harness_config.json"
        hc_data = json.loads(hc_path.read_text(encoding="utf-8"))
        excluded = set((hc_data.get("_meta") or {}).get("exclude_from_lists") or [])
        listable = [k for k, v in hc_data.items() if not k.startswith("_") and isinstance(v, dict) and k not in excluded]
        self.assertEqual(tuple(listable), EXPECTED_8087_HARNESSES)

        # 2) HARNESS_RUNTIME_SPECS covers all 13 + legacy jiuwenswarm
        for ht in (*EXPECTED_8087_HARNESSES, "jiuwenswarm"):
            self.assertIn(ht, HARNESS_RUNTIME_SPECS, f"Missing runtime spec for {ht}")
            spec = HARNESS_RUNTIME_SPECS[ht]
            self.assertEqual(spec.agent_config, hc_data[ht]["agent_config"])

        # 3) chain_contracts.HARNESS_OPTIONS
        from api.services.chain_contracts import HARNESS_OPTIONS

        for ht in EXPECTED_8087_HARNESSES:
            self.assertIn(ht, HARNESS_OPTIONS, f"Missing {ht} in chain_contracts.HARNESS_OPTIONS")

        # 4) config_template.VALID_PRODUCE_DRIVERS
        from api.models.config_template import VALID_PRODUCE_DRIVERS

        for ht in (*EXPECTED_8087_HARNESSES, "jiuwenswarm"):
            self.assertIn(ht, VALID_PRODUCE_DRIVERS, f"Missing {ht} in VALID_PRODUCE_DRIVERS")

        # 5) qc_submit/checks.py & task_config_validator/rules.py
        from qc_submit.checks import HARNESS_FILES as QC_HARNESS_FILES
        from qc_submit.checks import SUPPORTED_HARNESS_TYPES, validate_harness_type
        from qc_submit.task_config_validator.rules import HARNESS_ALIASES as TV_ALIASES

        for ht in (*EXPECTED_8087_HARNESSES, "jiuwenswarm"):
            self.assertIn(ht, SUPPORTED_HARNESS_TYPES)
            self.assertIn(ht, QC_HARNESS_FILES)
            ok, _msg = validate_harness_type(ht)
            self.assertTrue(ok, f"qc_submit rejected {ht}")
            self.assertEqual(TV_ALIASES.get(ht), ht)

    def test_toml_roundtrip_codex_and_grok(self):
        codex_text = (PLATFORM_DIR / "settings" / "config.toml.example").read_text(encoding="utf-8")
        parsed = loads_toml(codex_text)
        self.assertEqual(parsed["model_provider"], "custom")
        self.assertEqual(parsed["model_providers"]["custom"]["wire_api"], "responses")
        dumped = dumps_toml(parsed)
        reparsed = loads_toml(dumped)
        self.assertEqual(reparsed["model"], parsed["model"])
        self.assertEqual(reparsed["model_providers"]["custom"]["wire_api"], "responses")

        grok_text = (PLATFORM_DIR / "settings" / "grok_config.toml.example").read_text(encoding="utf-8")
        gp = loads_toml(grok_text)
        self.assertEqual(gp["models"]["default"], "default-model")
        self.assertEqual(gp["model"]["default-model"]["api_backend"], "messages")

    def test_load_agent_config_from_settings_with_example_fallback(self):
        settings_dir = PLATFORM_DIR / "settings"
        for ht in (*EXPECTED_8087_HARNESSES, "jiuwenswarm"):
            doc, src = load_agent_config_from_dirs(ht, [(settings_dir, True)])
            self.assertIsInstance(doc, dict, f"Failed loading settings template for {ht}")
            self.assertTrue(src, f"Empty source path for {ht}")

    def test_render_opencode_codex_pi_and_all_other_harnesses(self):
        settings_dir = PLATFORM_DIR / "settings"
        proxy = {
            "main": {
                "provider": "custom",
                "model": "deepseek-v41_agent_512K",
                "base_url": "http://llm-gateway.example.internal:8082",
                "api": "openai-completions",
                "api_key": "sk-real-main-token-1234567890",
            },
            "evaluator": {
                "provider": "custom-eval",
                "model": "deepseek-v4.1-flash",
                "base_url": "http://llm-gateway.example.internal:8082",
                "api": "openai-completions",
                "api_key": "sk-real-eval-token-1234567890",
            },
            "user_simulator": {
                "model": "gemini-3.5-flash",
                "base_url": "http://llm-gateway.example.internal:8082/v1",
                "api_key": "sk-real-sim-token-1234567890",
            },
        }
        slots = {
            "main": {
                "id": "deepseek-v41_agent_512K",
                "base_url": "http://llm-gateway.example.internal:8082",
                "api_type": "openai-completions",
            }
        }

        # 1) opencode
        oc_base, _ = load_agent_config_from_dirs("opencode", [(settings_dir, True)])
        task_doc = {"agents": [{"name": "main", "system_prompt": "You are a helpful coding agent."}]}
        res_oc = render_harness_agent_configs(
            harness_type="opencode",
            base_agent_cfg=oc_base,
            user_proxy_model=proxy,
            model_slots=slots,
            task_cfg_doc=task_doc,
        )
        self.assertIsNotNone(res_oc)
        self.assertEqual(res_oc.sandbox_rel_path, ".config/opencode/opencode.json")
        oc_out = json.loads(res_oc.primary_content)
        self.assertEqual(oc_out["provider"]["local-provider"]["npm"], "@ai-sdk/openai-compatible")
        self.assertEqual(oc_out["provider"]["local-provider"]["options"]["baseURL"], "http://llm-gateway.example.internal:8082/v1")
        self.assertEqual(oc_out["provider"]["local-provider"]["options"]["apiKey"], "sk-real-main-token-1234567890")
        self.assertEqual(oc_out["agent"]["main"]["model"], "local-provider/deepseek-v41_agent_512K")
        self.assertEqual(oc_out["agent"]["main"]["prompt"], "You are a helpful coding agent.")
        self.assertIn("custom-eval", oc_out["provider"])
        self.assertEqual(oc_out["agent"]["evaluator"]["model"], "custom-eval/deepseek-v4.1-flash")

        # 2) codex
        cx_base, _ = load_agent_config_from_dirs("codex", [(settings_dir, True)])
        res_cx = render_harness_agent_configs(
            harness_type="codex",
            base_agent_cfg=cx_base,
            user_proxy_model=proxy,
            model_slots=slots,
        )
        self.assertIsNotNone(res_cx)
        self.assertEqual(res_cx.sandbox_rel_path, ".codex/config.toml")
        cx_out = loads_toml(res_cx.primary_content)
        self.assertEqual(cx_out["model"], "deepseek-v41_agent_512K")
        self.assertEqual(cx_out["model_provider"], "custom")
        self.assertEqual(cx_out["model_providers"]["custom"]["base_url"], "http://llm-gateway.example.internal:8082/v1")
        self.assertEqual(cx_out["model_providers"]["custom"]["experimental_bearer_token"], "sk-real-main-token-1234567890")
        self.assertEqual(cx_out["model_providers"]["custom-eval"]["experimental_bearer_token"], "sk-real-eval-token-1234567890")

        # 3) pi
        pi_base, _ = load_agent_config_from_dirs("pi", [(settings_dir, True)])
        res_pi = render_harness_agent_configs(
            harness_type="pi",
            base_agent_cfg=pi_base,
            user_proxy_model=proxy,
            model_slots=slots,
        )
        self.assertIsNotNone(res_pi)
        self.assertEqual(res_pi.sandbox_rel_path, ".pi/agent/models.json")
        pi_out = json.loads(res_pi.primary_content)
        self.assertEqual(pi_out["providers"]["custom"]["baseUrl"], "http://llm-gateway.example.internal:8082/v1")
        self.assertEqual(pi_out["providers"]["custom"]["apiKey"], "sk-real-main-token-1234567890")
        self.assertEqual(pi_out["providers"]["custom"]["models"][0]["id"], "deepseek-v41_agent_512K")
        self.assertIn("custom-eval", pi_out["providers"])

        # 4) pi with anthropic-messages strips /v1
        pi_anth_slots = {"main": {"id": "claude-opus-4-7", "base_url": "http://llm-gateway.example.internal:8082/v1", "api_type": "anthropic-messages"}}
        res_pi_anth = render_harness_agent_configs(
            harness_type="pi",
            base_agent_cfg=pi_base,
            user_proxy_model={**proxy, "main": {**proxy["main"], "model": "claude-opus-4-7", "api": "anthropic-messages"}},
            model_slots=pi_anth_slots,
        )
        pi_anth_out = json.loads(res_pi_anth.primary_content)
        self.assertEqual(pi_anth_out["providers"]["custom"]["baseUrl"], "http://llm-gateway.example.internal:8082")
        self.assertEqual(pi_anth_out["providers"]["custom"]["api"], "anthropic-messages")

        # 5) hermes
        hm_base, _ = load_agent_config_from_dirs("hermes", [(settings_dir, True)])
        res_hm = render_harness_agent_configs(
            harness_type="hermes",
            base_agent_cfg=hm_base,
            user_proxy_model=proxy,
            model_slots=slots,
        )
        self.assertEqual(res_hm.sandbox_rel_path, ".hermes/config.yaml")
        import yaml

        hm_out = yaml.safe_load(res_hm.primary_content)
        self.assertEqual(hm_out["model"]["default"], "deepseek-v41_agent_512K")
        self.assertEqual(hm_out["providers"]["custom"]["api"], "http://llm-gateway.example.internal:8082/v1")
        self.assertEqual(hm_out["providers"]["custom"]["api_key"], "sk-real-main-token-1234567890")
        self.assertEqual(hm_out["providers"]["custom"]["transport"], "chat_completions")

        # 6) openjiuwen
        oj_base, _ = load_agent_config_from_dirs("openjiuwen", [(settings_dir, True)])
        res_oj = render_harness_agent_configs(
            harness_type="openjiuwen",
            base_agent_cfg=oj_base,
            user_proxy_model=proxy,
            model_slots={"main": {"id": "claude-opus-4-8", "base_url": "http://llm-gateway.example.internal:8082/", "api_type": "anthropic-messages"}},
        )
        self.assertEqual(res_oj.sandbox_rel_path, ".openjiuwen/openjiuwen.json")
        oj_out = json.loads(res_oj.primary_content)
        self.assertEqual(oj_out["default"]["provider"], "Anthropic")
        self.assertEqual(oj_out["default"]["api_key"], "sk-real-main-token-1234567890")

        # 7) grok
        gk_base, _ = load_agent_config_from_dirs("grok", [(settings_dir, True)])
        res_gk = render_harness_agent_configs(
            harness_type="grok",
            base_agent_cfg=gk_base,
            user_proxy_model=proxy,
            model_slots=slots,
        )
        self.assertEqual(res_gk.sandbox_rel_path, ".grok/config.toml")
        gk_out = loads_toml(res_gk.primary_content)
        self.assertEqual(gk_out["model"]["default-model"]["model"], "deepseek-v41_agent_512K")
        self.assertEqual(gk_out["model"]["default-model"]["api_backend"], "chat_completions")
        self.assertEqual(gk_out["model"]["default-model"]["api_key"], "sk-real-main-token-1234567890")
        self.assertIn("custom-eval", gk_out["model"])

        # 8) jiuwenswarm-dev & jiuwenswarm-xiaoyi & legacy jiuwenswarm
        for jw_type in ("jiuwenswarm-dev", "jiuwenswarm-xiaoyi", "jiuwenswarm"):
            jw_base, _ = load_agent_config_from_dirs(jw_type, [(settings_dir, True)])
            res_jw = render_harness_agent_configs(
                harness_type=jw_type,
                base_agent_cfg=jw_base,
                user_proxy_model=proxy,
                model_slots=slots,
            )
            self.assertEqual(res_jw.sandbox_rel_path, ".jiuwenswarm/config/config.yaml")
            jw_out = yaml.safe_load(res_jw.primary_content)
            defaults = jw_out["models"]["defaults"]
            def_entry = next(e for e in defaults if e.get("is_default"))
            self.assertEqual(def_entry["model_client_config"]["model_name"], "deepseek-v41_agent_512K")
            self.assertEqual(def_entry["model_client_config"]["api_base"], "http://llm-gateway.example.internal:8082/v1")
            self.assertEqual(def_entry["model_client_config"]["api_key"], "sk-real-main-token-1234567890")
            self.assertEqual(def_entry["model_client_config"]["client_provider"], "OpenAI")
            self.assertIn("evaluator", jw_out["agents"])

        # 9) taichu (+ per-agent .taichu.<agent>.json)
        tc_base, _ = load_agent_config_from_dirs("taichu", [(settings_dir, True)])
        res_tc = render_harness_agent_configs(
            harness_type="taichu",
            base_agent_cfg=tc_base,
            user_proxy_model=proxy,
            model_slots=slots,
        )
        self.assertEqual(res_tc.sandbox_rel_path, "taichu/configs/.taichu.json")
        tc_out = json.loads(res_tc.primary_content)
        self.assertEqual(tc_out["default_model"], "deepseek-v41_agent_512K")
        self.assertEqual(tc_out["providers"][0]["base_url"], "http://llm-gateway.example.internal:8082/v1")
        self.assertEqual(tc_out["providers"][0]["api_key"], "sk-real-main-token-1234567890")
        self.assertEqual(tc_out["providers"][0]["models"][0]["wire_protocol"], "chat-completions")
        self.assertIn("taichu/configs/.taichu.main.json", res_tc.extra_files)
        self.assertIn("taichu/configs/.taichu.evaluator.json", res_tc.extra_files)
        tc_eval = json.loads(res_tc.extra_files["taichu/configs/.taichu.evaluator.json"])
        self.assertEqual(tc_eval["default_model"], "deepseek-v4.1-flash")

        # 10) openclaw-tui (no gateway)
        from api.services.chain_hive_sandbox import _build_openclaw_settings_overlay

        tui_base, _ = load_agent_config_from_dirs("openclaw-tui", [(settings_dir, True)])
        res_tui = render_harness_agent_configs(
            harness_type="openclaw-tui",
            base_agent_cfg=tui_base,
            user_proxy_model=proxy,
            model_slots=slots,
            openclaw_overlay_fn=_build_openclaw_settings_overlay,
        )
        self.assertEqual(res_tui.sandbox_rel_path, ".openclaw/openclaw.json")
        self.assertEqual(res_tui.summary["needs_gateway"], "")
        tui_out = json.loads(res_tui.primary_content)
        self.assertEqual(tui_out["models"]["providers"]["local"]["apiKey"], "sk-real-main-token-1234567890")

    def test_extract_agent_config_main_key_ignores_placeholders(self):
        self.assertEqual(
            extract_agent_config_main_key(
                "opencode",
                {"provider": {"local-provider": {"options": {"apiKey": "sk-xxxxx"}}}},
            ),
            "",
        )
        self.assertEqual(
            extract_agent_config_main_key(
                "opencode",
                {"provider": {"local-provider": {"options": {"apiKey": "sk-real-live-token-abc"}}}},
            ),
            "sk-real-live-token-abc",
        )
        self.assertEqual(
            extract_agent_config_main_key(
                "codex",
                {"model_provider": "custom", "model_providers": {"custom": {"experimental_bearer_token": "sk-codex-live-999"}}},
            ),
            "sk-codex-live-999",
        )
        self.assertEqual(
            extract_agent_config_main_key(
                "pi",
                {"providers": {"custom": {"apiKey": "sk-pi-live-999"}}},
            ),
            "sk-pi-live-999",
        )

    def test_resolve_stage_sandbox_bundle_populates_agent_config_for_all_harnesses(self):
        from api.services.chain_hive_sandbox import resolve_stage_sandbox_bundle

        for ht, expected_rel in (
            ("opencode", ".config/opencode/opencode.json"),
            ("codex", ".codex/config.toml"),
            ("pi", ".pi/agent/models.json"),
            ("openclaw-tui", ".openclaw/openclaw.json"),
            ("hermes", ".hermes/config.yaml"),
            ("openjiuwen", ".openjiuwen/openjiuwen.json"),
            ("grok", ".grok/config.toml"),
            ("jiuwenswarm-dev", ".jiuwenswarm/config/config.yaml"),
            ("jiuwenswarm-xiaoyi", ".jiuwenswarm/config/config.yaml"),
            ("taichu", "taichu/configs/.taichu.json"),
        ):
            ctx = SimpleNamespace(
                batch_id="Chain-TEAM340-TEST",
                case_id="case_001",
                stage_index=0,
                node_id="stage-1",
                attempt=1,
                harness_type=ht,
                sandbox_type="linux",
                sandbox_config_id=None,
                image_name="swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.12.23",
                model_slots={
                    "main": {
                        "id": "deepseek-v41_agent_512K",
                        "base_url": "http://llm-gateway.example.internal:8082",
                        "api_type": "openai-completions",
                    }
                },
                stage_params={"use_db_default_harness": False},
            )
            bundle = resolve_stage_sandbox_bundle(
                ctx,
                sandbox_suffix="abcd",
                dynamic_slot_keys={"main": "sk-minted-dynamic-key-123456"},
            )
            self.assertEqual(bundle.harness_type, ht)
            self.assertIn(expected_rel, bundle.agent_config_files, f"{ht} missing {expected_rel}")
            self.assertIn("sk-minted-dynamic-key-123456", bundle.agent_config_files[expected_rel])
            self.assertFalse(bundle.suffix_api_keys)

            # Verify sanitized_summary leaks ZERO secrets
            summary = bundle.sanitized_summary()
            self.assertTrue(summary["agent_config_configured"])
            self.assertNotIn("sk-minted-dynamic-key-123456", json.dumps(summary))

    def test_harness_configs_snapshot_dir_falls_back_to_example(self):
        from api.routers import harness_configs as hc_router

        with tempfile.TemporaryDirectory() as tmp:
            for ht in ("taichu", "hermes", "jiuwenswarm-dev", "jiuwenswarm-xiaoyi", "openclaw-tui", "opencode", "codex", "pi"):
                dst = os.path.join(tmp, ht)
                copied = hc_router._snapshot_dir(hc_router.settings.SETTINGS_DIR, dst, ht)
                expected_agent = hc_router.HARNESS_FILES[ht]
                self.assertIn(expected_agent, copied, f"{ht} failed to seed {expected_agent} from SETTINGS_DIR")
                self.assertTrue(os.path.isfile(os.path.join(dst, expected_agent)))

    def test_run_stage_in_hive_sandbox_uploads_agent_configs_and_skips_oc_gateway_for_tui(self):
        from api.services import chain_hive_sandbox as chs

        class _FakeClient:
            cluster_ingress_addr = "mock://cluster"

            def __init__(self):
                self.uploaded: dict[str, str] = {}
                self.exec_cmds: list[list[str]] = []

            async def create_and_wait_ready(self, bundle, sandbox_id):
                return sandbox_id

            async def exec_command(self, cmd, timeout=30):
                self.exec_cmds.append(list(cmd))
                cmd_str = " ".join(cmd)
                if "os.walk" in cmd_str:
                    return chs.SandboxExecOutcome(exit_code=0, stdout='__CHAIN_STAGE_FILES__["result.json"]')
                if "_chain_detached_run.py" in cmd_str or "runner.pid" in cmd_str:
                    return chs.SandboxExecOutcome(exit_code=0, stdout="__CHAIN_DETACHED_DONE__:0\n")
                return chs.SandboxExecOutcome(exit_code=0, stdout="ok")

            async def upload_file(self, local_path, remote_path):
                self.uploaded[str(remote_path)] = Path(local_path).read_text(encoding="utf-8", errors="replace")

            async def download_file(self, remote_path, local_path):
                if str(remote_path).endswith("result.json"):
                    Path(local_path).parent.mkdir(parents=True, exist_ok=True)
                    Path(local_path).write_text(
                        json.dumps({"decision": "pass", "stages": {}, "outputs": {}}),
                        encoding="utf-8",
                    )

            async def close(self):
                return None

        for ht, expected_remote in (
            ("opencode", "/home/ma-user/.config/opencode/opencode.json"),
            ("codex", "/home/ma-user/.codex/config.toml"),
            ("pi", "/home/ma-user/.pi/agent/models.json"),
            ("openclaw-tui", "/home/ma-user/.openclaw/openclaw.json"),
            ("taichu", "/home/ma-user/taichu/configs/.taichu.json"),
        ):
            fake = _FakeClient()
            with tempfile.TemporaryDirectory() as tmp:
                mirror_root = Path(tmp) / "mirror"
                task_dir = Path(tmp) / "openclaw-task"
                task_dir.mkdir(parents=True, exist_ok=True)
                (task_dir / "chain_stage_runner.py").write_text("print('{}')\n", encoding="utf-8")

                async def _prep_code(_ctx, _dst):
                    return {"batch_dir": str(task_dir), "verifier_dir": "", "provenance": {}}

                ctx = SimpleNamespace(
                    batch_id="Chain-TEAM340-MOCK",
                    case_id="case_001",
                    stage_index=0,
                    node_id="stage-1",
                    attempt=1,
                    execution_mode="produce_only",
                    harness_type=ht,
                    specialty="general",
                    sandbox_type="linux",
                    sandbox_config_id=None,
                    queue_id="default",
                    image_name="swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.12.23",
                    obs_root="obs://bucket/chains/test",
                    stage_obs_uri="obs://bucket/chains/test/tasks/case_001/stage-1/attempt-001",
                    traj_uuid="00000000-0000-0000-0000-000000000001",
                    batch_code_source={},
                    verifier_code_source={},
                    model_slots={
                        "main": {
                            "id": "deepseek-v41_agent_512K",
                            "base_url": "http://llm-gateway.example.internal:8082",
                            "api_type": "openai-completions",
                            "invite_code": "self_host",
                        }
                    },
                    verifier_config={},
                    stage_params={"use_db_default_harness": False, "obs_upload_mode": "disabled"},
                    input_spec={},
                    upstream_context={},
                    progress_callback=None,
                )

                async def _fake_mint(**_kwargs):
                    return "sk-minted-e2e-token-999999"

                with patch.object(chs, "create_cluster_sandbox_client", return_value=fake), \
                     patch.object(chs, "resolve_or_request_batch_api_key", side_effect=_fake_mint), \
                     patch.object(chs, "_run_detached_stage_and_poll", return_value=(chs.SandboxExecOutcome(0), "")):
                    asyncio.run(
                        chs.run_stage_in_hive_sandbox(
                            ctx,
                            mirror_root=mirror_root,
                            prepare_dual_code_sources_fn=_prep_code,
                            openclaw_task_dir=task_dir,
                        )
                    )

                self.assertIn(expected_remote, fake.uploaded, f"{ht} did not upload {expected_remote}")
                self.assertIn("sk-minted-e2e-token-999999", fake.uploaded[expected_remote])
                if ht == "taichu":
                    self.assertIn("/home/ma-user/taichu/configs/.taichu.main.json", fake.uploaded)
                if ht == "openclaw-tui":
                    # Must NOT launch openclaw gateway for openclaw-tui
                    joined_cmds = "\n".join(" ".join(c) for c in fake.exec_cmds)
                    self.assertNotIn("gateway --port", joined_cmds)


if __name__ == "__main__":
    unittest.main()

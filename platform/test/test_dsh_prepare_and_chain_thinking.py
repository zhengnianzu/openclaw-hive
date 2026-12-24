"""Regression tests for DSH thinking/capacity preservation in prepare_config & chain_hive_sandbox (TEAM-328)."""
from __future__ import annotations

import copy
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
import yaml

HIVE_ROOT = Path(__file__).resolve().parents[2]
PLATFORM_ROOT = HIVE_ROOT / "platform"
for p in (str(HIVE_ROOT), str(PLATFORM_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from prepare_config import _prepare_dsh
from api.services import chain_hive_sandbox


class PrepareDshThinkingTests(unittest.TestCase):
    def test_prepare_dsh_preserves_and_inherits_thinking_across_new_and_existing_providers(self):
        template_yaml = """agent-default-model:
  provider: custom
  model: claude-opus-4-7
llm-pi-ai:
  providers:
    custom:
      displayName: custom
      apiKeyEnv: CUSTOM_API_KEY
      api: anthropic-messages
      baseURL: http://llm-gateway.example.internal:8082/
      reasoning: high
      thinkingBudgets:
        high: 16384
      models:
        - id: claude-opus-4-7
          contextWindow: 200000
          maxTokens: 64000
          reasoningEfforts:
            off:
            low: low
            high: high
credentials:
  CUSTOM_API_KEY: sk-template
"""
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "dsh_settings.yaml"
            settings_path.write_text(template_yaml, encoding="utf-8")
            model_cfg = {
                "main": {
                    "provider": "real-agent",
                    "model": "deepseek-v4.1-flash-1017",
                    "api": "openai-completions",
                    "base_url": "http://127.0.0.1:8080/v1",
                    "api_key": "sk-main-test",
                    "compat": {"thinkingFormat": "deepseek"},
                    "context_window": 131072,
                    "max_tokens": 32768,
                },
                "plain": {
                    "provider": "plain-eval",
                    "model": "plain-model",
                    "api": "openai-completions",
                    "base_url": "http://127.0.0.1:8081/v1",
                    "api_key": "sk-plain-test",
                    "reasoning_efforts": False,
                },
                "custom_second": {
                    "provider": "custom",
                    "model": "claude-sonnet-4-6",
                    "api": "anthropic-messages",
                    "base_url": "http://127.0.0.1:8082",
                    "api_key": "sk-custom-test",
                    "compat": {"thinkingFormat": "deepseek"},
                },
            }
            ctx = SimpleNamespace(
                local_path=str(settings_path),
                model_path="user_proxy_model.json",
                model_cfg=model_cfg,
                data_config_file=None,
            )
            _prepare_dsh(ctx)
            raw_text = settings_path.read_text(encoding="utf-8")
            # YAML 1.1 unquoted `off:` must be normalized to string "off", never `false: null`.
            self.assertNotIn("false: null", raw_text)
            saved = yaml.safe_load(raw_text)

        providers = saved["llm-pi-ai"]["providers"]
        real_p = providers["real-agent"]
        self.assertEqual(real_p["reasoning"], "high")
        # Must NOT leak anthropic-messages template thinkingBudgets into openai-completions route.
        self.assertNotIn("thinkingBudgets", real_p)
        real_m = real_p["models"][0]
        self.assertEqual(real_m["contextWindow"], 131072)
        self.assertEqual(real_m["maxTokens"], 32768)
        self.assertEqual(real_m["compat"], {"thinkingFormat": "deepseek"})
        self.assertEqual(real_m["reasoningEfforts"], {"off": None, "low": "low", "high": "high"})

        plain_p = providers["plain-eval"]
        self.assertNotIn("reasoning", plain_p)
        self.assertIs(plain_p["models"][0]["reasoningEfforts"], False)

        # Existing provider new model must NOT be bare {"id": model_name}, and must strip compat on anthropic.
        custom_models = {m["id"]: m for m in providers["custom"]["models"]}
        self.assertIn("claude-sonnet-4-6", custom_models)
        sonnet = custom_models["claude-sonnet-4-6"]
        self.assertEqual(sonnet["contextWindow"], 200000)
        self.assertEqual(sonnet["maxTokens"], 64000)
        self.assertEqual(sonnet["reasoningEfforts"], {"off": None, "low": "low", "high": "high"})
        self.assertNotIn("compat", sonnet)


class ChainHiveSandboxThinkingSyncTests(unittest.TestCase):
    def test_blueprint_default_syncs_reasoning_and_efforts_to_proxy(self):
        bp = chain_hive_sandbox.DSH_SCHEME_27_BLUEPRINT
        dsh, proxy = chain_hive_sandbox._apply_model_slots_to_dsh_and_proxy(
            dsh_settings=copy.deepcopy(bp["dsh_settings"]),
            user_proxy_model=copy.deepcopy(bp["user_proxy_model"]),
            model_slots={"main": {"id": "deepseek-v4.1-flash-1214"}},
        )
        self.assertEqual(dsh["llm-pi-ai"]["providers"]["custom"]["reasoning"], "high")
        main_proxy = proxy["main"]
        self.assertEqual(main_proxy["reasoning"], "high")
        self.assertEqual(main_proxy["context_window"], 200000)
        self.assertEqual(
            main_proxy["reasoning_efforts"],
            {"low": "low", "medium": "medium", "high": "high"},
        )

    def test_main_slot_overrides_thinking_fields_and_respects_protocol(self):
        bp = chain_hive_sandbox.DSH_SCHEME_27_BLUEPRINT
        dsh, proxy = chain_hive_sandbox._apply_model_slots_to_dsh_and_proxy(
            dsh_settings=copy.deepcopy(bp["dsh_settings"]),
            user_proxy_model=copy.deepcopy(bp["user_proxy_model"]),
            model_slots={
                "main": {
                    "id": "deepseek-v4.1-flash-1017",
                    "api_type": "openai-completions",
                    "context_window": 131072,
                    "max_tokens": 32768,
                    "reasoning": "medium",
                    "reasoning_efforts": {"off": None, "medium": "medium", "high": "high"},
                    "compat": {"thinkingFormat": "deepseek"},
                    "thinking_budgets": {"medium": 8192},
                }
            },
        )
        custom = dsh["llm-pi-ai"]["providers"]["custom"]
        self.assertEqual(dsh["agent-default-model"]["reasoningEffort"], "medium")
        self.assertEqual(custom["reasoning"], "medium")
        self.assertEqual(custom["thinkingBudgets"], {"medium": 8192})
        self.assertEqual(custom["models"][0]["contextWindow"], 131072)
        self.assertEqual(custom["models"][0]["compat"], {"thinkingFormat": "deepseek"})
        self.assertEqual(proxy["main"]["reasoning"], "medium")
        self.assertEqual(proxy["main"]["context_window"], 131072)
        self.assertEqual(proxy["main"]["compat"], {"thinkingFormat": "deepseek"})
        self.assertEqual(proxy["main"]["thinking_budgets"], {"medium": 8192})

        # Switching to anthropic-messages must strip compat from both dsh_settings and proxy["main"].
        dsh2, proxy2 = chain_hive_sandbox._apply_model_slots_to_dsh_and_proxy(
            dsh_settings=dsh,
            user_proxy_model=proxy,
            model_slots={
                "main": {
                    "id": "claude-opus-4-7",
                    "api_type": "anthropic-messages",
                    "compat": {"thinkingFormat": "deepseek"},
                }
            },
        )
        self.assertNotIn("compat", dsh2["llm-pi-ai"]["providers"]["custom"]["models"][0])
        self.assertNotIn("compat", proxy2["main"])

        # Explicit reasoning_efforts=False must clear conflicting reasoning.
        dsh3, proxy3 = chain_hive_sandbox._apply_model_slots_to_dsh_and_proxy(
            dsh_settings=copy.deepcopy(bp["dsh_settings"]),
            user_proxy_model=copy.deepcopy(bp["user_proxy_model"]),
            model_slots={"main": {"id": "plain-model", "reasoning_efforts": False}},
        )
        self.assertIs(dsh3["llm-pi-ai"]["providers"]["custom"]["models"][0]["reasoningEfforts"], False)
        self.assertNotIn("reasoning", dsh3["llm-pi-ai"]["providers"]["custom"])
        self.assertNotIn("reasoningEffort", dsh3["agent-default-model"])
        self.assertIs(proxy3["main"]["reasoning_efforts"], False)
        self.assertNotIn("reasoning", proxy3["main"])


if __name__ == "__main__":
    unittest.main()

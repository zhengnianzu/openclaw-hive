"""Comprehensive offline unit & live Node.js mock E2E suite for TEAM-298 (OpenClaw + oc_qc_v1118).

Verifies all Wave 1B (`oc-adapt`) requirements and every failure branch:
1. `chain_hive_sandbox.py`:
   - `openclaw.json` loading, 6.6 (`agents.list`) & 10.6 (`agents.entries` + `ownership="explicit"`) overlay,
     `/v1` baseUrl normalization, `main` + `evaluator` independent provider injection, `oc_agent_names`
     pre-registration, `key_gen.yaml` dynamic key resolution, and zero plaintext secret leaks.
   - Placeholder secret protection in `_merge_env_entries` (`linux_1.yaml` `SERPER_API_KEY="sk-key"` NEVER
     clobbers a real 51-char search key) + stale `harness-1` `image="xxx"` guard.
   - OpenClaw Gateway startup, readiness polling, port-occupied kill & relaunch retry, early-crash Fail-Fast
     (`OPENCLAW_GATEWAY_START_FAILED`), and timeout (`OPENCLAW_GATEWAY_TIMEOUT`).
2. `chain_stage_glue.py`, `openclaw_segments`, `inline_qc/{normalize,pipeline}.py`:
   - `openclaw_segments.convert()` fixes `FileExistsError` (`exist_ok=True`) & missing `assets/` path.
   - Full OpenClaw session harvest (`*.trajectory.jsonl`, compact `*.jsonl`, `*.jsonl.reset.*`,
     `*trajectory-path.json`, `logs/*.log`, `traj_stats_result.json`, `gateway.log`), mounted `skills/`
     exclusion from `rollout/workspace/`, official `workspace_to_pangu@1017/traj_to_converted.py` +
     `add_eval_info.py` conversion with compact-log stub recovery & `eval_info`/`eval_result` backfill.
   - `oc_qc_v1118` alignment: `rule_filter_v4_oc_general.py` (19 rules) -> `llm_qc_inspection_shared_general.py`
     (8 checks incl. active `search` weight=0 masking) -> `rule_step_mask_v6_shared_general.py` (preserving
     search masks) -> `format_filter` disabled by default on `openclaw` (overrideable when opted in).
3. `chain_template_compiler.py`:
   - `openclaw` default `openai-completions` protocol across `main`/`evaluator`/`simulator`/`qc` and
     `oc_qc_v1118` preset compilation.
4. Full live Node.js `cc_mock_server.mjs` + `_FakeOmniEnvCluster` + `TEAM-295` archive E2E closed loop.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import textwrap
import urllib.request
from typing import Any

import pytest

_HERE = Path(__file__).resolve()
REPO_ROOT = _HERE.parents[5] if len(_HERE.parents) > 5 else _HERE.parents[2]
PLATFORM_DIR = Path(__file__).resolve().parents[1]
TASK_DIR = REPO_ROOT / "modules" / "02-batch-run" / "openclaw-task"
QC_SUBMIT_DIR = REPO_ROOT / "modules" / "03-trajectory-qa" / "qc_orchestrator" / "qc_submit"
QC_SCRIPTS_DIR = REPO_ROOT / "modules" / "03-trajectory-qa" / "qc_scripts"
INLINE_QC_RUNTIME_DIR = REPO_ROOT / "modules" / "03-trajectory-qa" / "orchestration" / "runtime"
CC_MOCK_SCRIPT = REPO_ROOT / "modules" / "02-batch-run" / "llm_mock_server" / "cc_mock_server.mjs"

for p in (str(PLATFORM_DIR), str(TASK_DIR), str(QC_SUBMIT_DIR), str(INLINE_QC_RUNTIME_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from api.core import database as db  # noqa: E402
from api.services import chain_executor, chain_hive_sandbox  # noqa: E402
import chain_template_compiler  # noqa: E402
from inline_qc.normalize import normalize_local_rollout  # noqa: E402
import openclaw_segments  # noqa: E402
from src.chain_stage_glue import (  # noqa: E402
    EXECUTION_MODE_PRODUCE_AND_VERIFY,
    _harvest_real_production_artifacts,
    execute_chain_stage,
)

from test.test_chain_hive_sandbox_obs import _FakeOmniEnvCluster, _wait_batch, hive_chain_env  # noqa: E402,F401


def _write_openclaw_session_fixture(
    agents_root: Path,
    *,
    session_id: str = "sess-oc-001",
    include_compact_stub_recovery: bool = True,
    trigger_search_mask: bool = False,
    include_evaluator_session: bool = True,
) -> tuple[Path, Path]:
    """Create realistic OpenClaw ``*.trajectory.jsonl`` + same-UUID compact ``*.jsonl`` + reset/path files."""
    main_sess_dir = agents_root / "main" / "sessions"
    main_sess_dir.mkdir(parents=True, exist_ok=True)

    t0 = 1797960000000  # 2026-12-22 epoch ms
    search_query_1 = (
        "MOCK_QC_MASK_SEARCH 2026年人工智能检索基准"
        if trigger_search_mask
        else "2026年人工智能检索基准测试指标与最新进展"
    )
    search_query_2 = "2026年12月多智能体检索评测报告详细数据"
    recovered_long_result = (
        "检索结果完整内容：2026年人工智能检索基准测试显示准确率提升至 94.2%，"
        "多轮检索结合证据核验可显著降低幻觉率，相关分析已整理至 report.txt。"
    )

    tool_result_1_in_snapshot: Any = (
        [
            {
                "type": "text",
                "text": {
                    "truncated": True,
                    "reason": "trajectory-field-size-limit",
                    "originalChars": 40000,
                    "limitChars": 32768,
                },
            }
        ]
        if include_compact_stub_recovery
        else [{"type": "text", "text": recovered_long_result}]
    )

    msg_user = {
        "role": "user",
        "timestamp": t0,
        "content": [
            {
                "type": "text",
                "text": "请检索 2026 年人工智能检索基准测试的最新进展，核对数据并生成简短报告 report.txt。",
            }
        ],
    }
    msg_asst_1 = {
        "role": "assistant",
        "timestamp": t0 + 1000,
        "content": [
            {"type": "thinking", "thinking": "先使用搜索工具检索 2026 年人工智能检索基准指标。"},
            {"type": "text", "text": "我先检索 2026 年人工智能检索基准测试指标。"},
            {
                "type": "toolCall",
                "id": "call_search_1",
                "name": "web_search",
                "arguments": {"query": search_query_1},
            },
        ],
    }
    msg_tool_1_snap = {
        "role": "toolResult",
        "toolCallId": "call_search_1",
        "toolName": "web_search",
        "timestamp": t0 + 2000,
        "content": tool_result_1_in_snapshot,
    }
    msg_tool_1_compact = {
        "role": "toolResult",
        "toolCallId": "call_search_1",
        "toolName": "web_search",
        "timestamp": t0 + 2000,
        "content": [{"type": "text", "text": recovered_long_result}],
    }
    msg_asst_2 = {
        "role": "assistant",
        "timestamp": t0 + 3000,
        "content": [
            {"type": "thinking", "thinking": "再补充检索 2026 年 12 月多智能体检索评测报告。"},
            {"type": "text", "text": "继续补充检索 2026 年 12 月的评测报告细节。"},
            {
                "type": "toolCall",
                "id": "call_search_2",
                "name": "exec",
                "arguments": {
                    "command": f"python3 skills/baidu_web/search.py --query '{search_query_2}' && printf 'ok' > report.txt"
                },
            },
        ],
    }
    msg_tool_2 = {
        "role": "toolResult",
        "toolCallId": "call_search_2",
        "toolName": "exec",
        "timestamp": t0 + 4000,
        "content": [{"type": "text", "text": "2026-12 报告：检索召回率 96.5%，已写入 report.txt。"}],
    }
    msg_asst_3 = {
        "role": "assistant",
        "timestamp": t0 + 5000,
        "content": [
            {"type": "thinking", "thinking": "两次检索数据充分且已生成 report.txt，可以完整交付结论。"},
            {
                "type": "text",
                "text": (
                    "已完成 2026 年人工智能检索基准与 2026 年 12 月多智能体检索评测报告的核查："
                    "准确率提升至 94.2%，检索召回率达到 96.5%，详细汇总已保存至 report.txt。"
                ),
            },
        ],
    }

    traj_events = [
        {"type": "session.started", "ts": t0, "seq": 1, "sessionId": session_id, "provider": "local", "modelId": "deepseek-v4.1-flash-1214"},
        {"type": "prompt.submitted", "ts": t0 + 100, "seq": 2, "data": {"systemPrompt": "You are a helpful search assistant."}},
        {
            "type": "model.completed",
            "ts": t0 + 5500,
            "seq": 3,
            "data": {
                "messagesSnapshot": [
                    msg_user,
                    msg_asst_1,
                    msg_tool_1_snap,
                    msg_asst_2,
                    msg_tool_2,
                    msg_asst_3,
                ]
            },
        },
        {"type": "session.ended", "ts": t0 + 6000, "seq": 4, "data": {"reason": "completed"}},
    ]

    traj_path = main_sess_dir / f"{session_id}.trajectory.jsonl"
    traj_path.write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in traj_events) + "\n",
        encoding="utf-8",
    )

    compact_events = [
        {"type": "message", "id": "m1", "timestamp": t0, "message": msg_user},
        {"type": "message", "id": "m2", "timestamp": t0 + 1000, "message": msg_asst_1},
        {"type": "message", "id": "m3", "timestamp": t0 + 2000, "message": msg_tool_1_compact},
        {"type": "message", "id": "m4", "timestamp": t0 + 3000, "message": msg_asst_2},
        {"type": "message", "id": "m5", "timestamp": t0 + 4000, "message": msg_tool_2},
        {"type": "message", "id": "m6", "timestamp": t0 + 5000, "message": msg_asst_3},
    ]
    compact_path = main_sess_dir / f"{session_id}.jsonl"
    compact_path.write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in compact_events) + "\n",
        encoding="utf-8",
    )
    (main_sess_dir / f"{session_id}.jsonl.reset.2026-12-22T18-00-00").write_text("{}\n", encoding="utf-8")
    (main_sess_dir / f"{session_id}.trajectory-path.json").write_text(
        json.dumps({"path": str(traj_path)}, ensure_ascii=False), encoding="utf-8"
    )

    if include_evaluator_session:
        eval_sess_dir = agents_root / "evaluator" / "sessions"
        eval_sess_dir.mkdir(parents=True, exist_ok=True)
        (eval_sess_dir / "eval-001.trajectory.jsonl").write_text(
            json.dumps(traj_events[0]) + "\n", encoding="utf-8"
        )

    return traj_path, compact_path


class TestTeam298OpenClawConfigAndEnvGuards:
    """Verify openclaw.json overlay (6.6 & 10.6), placeholder secret env protection, stale image guard, and compiler."""

    def test_openclaw_json_overlay_supports_66_list_and_106_entries_with_dynamic_keygen(self, hive_chain_env):
        settings_dir: Path = hive_chain_env["settings_dir"]

        # Create an OpenClaw 6.6 scheme (agents.list) and a 10.6 scheme (agents.entries) in DB
        oc66_dir = settings_dir / "harness" / "openclaw" / "harness-101" / "v1"
        oc66_dir.mkdir(parents=True, exist_ok=True)
        (oc66_dir / "openclaw.json").write_text(
            json.dumps(
                {
                    "models": {"mode": "merge", "providers": {"local": {"baseUrl": "http://old.local", "apiKey": "your-api-key", "api": "anthropic-messages", "models": [{"id": "old-model", "name": "old-model", "api": "anthropic-messages"}]}}},
                    "agents": {"defaults": {"model": {"primary": "local/old-model"}}, "list": [{"id": "main"}]},
                    "gateway": {"port": 18789, "mode": "local", "auth": {"mode": "token", "token": "your-token"}},
                    "tools": {"web": {"search": {"enabled": True, "apiKey": "your-api-key"}}},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        oc106_dir = settings_dir / "harness" / "openclaw" / "harness-102" / "v1"
        oc106_dir.mkdir(parents=True, exist_ok=True)
        (oc106_dir / "openclaw.json").write_text(
            json.dumps(
                {
                    "models": {"mode": "merge", "providers": {"local": {"baseUrl": "http://old.local", "apiKey": "sk-xxxxx", "api": "anthropic-messages", "models": [{"id": "old-model", "name": "old-model", "api": "anthropic-messages"}]}}},
                    "agents": {"defaults": {"model": {"primary": "local/old-model"}}, "entries": {"main": {"workspace": "/home/ma-user/.openclaw/workspace"}}},
                    "gateway": {"port": 18789, "mode": "local", "auth": {"mode": "token", "token": "xxxx"}},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO harness_configs (id, harness_type, name, harness_dir, is_default) VALUES (101, 'openclaw', 'oc_66', 'harness/openclaw/harness-101', 1)"
            )
            conn.execute(
                "INSERT INTO harness_config_versions (id, config_id, version, status) VALUES (1001, 101, 'v1', 'published')"
            )
            conn.execute(
                "INSERT INTO harness_configs (id, harness_type, name, harness_dir, is_default) VALUES (102, 'openclaw', 'oc_106', 'harness/openclaw/harness-102', 0)"
            )
            conn.execute(
                "INSERT INTO harness_config_versions (id, config_id, version, status) VALUES (1002, 102, 'v1', 'published')"
            )

        secret_main = "sk" + "-oc-main-minted-99887766554433221100"
        secret_eval = "sk" + "-oc-eval-minted-11223344556677889900"

        async def fake_requester(base_url: str, invite_code: str, key_name: str) -> str:
            return secret_eval if "evaluator" in key_name else secret_main

        chain_hive_sandbox.clear_batch_model_key_cache()
        chain_hive_sandbox.set_model_key_requester(fake_requester)
        try:
            # 1) 6.6 schema (agents.list) loaded via default DB harness
            ctx66 = chain_executor.StageExecutionContext(
                batch_id="Chain-20261222-OC66",
                case_id="000001_q1",
                stage_index=0,
                node_id="s1",
                attempt=1,
                execution_mode="produce_and_verify",
                harness_type="openclaw",
                specialty="search",
                obs_root="obs://test-bucket/chains/Chain-20261222-OC66",
                stage_obs_uri="obs://test-bucket/chains/Chain-20261222-OC66/tasks/000001_q1/s1/attempt-001/",
                traj_uuid="u-oc66",
                image_name="multiharness:26.11.4",
                sandbox_type="linux",
                sandbox_config_id=None,
                code_repo_id=None,
                batch_code_source={},
                verifier_code_source={},
                model_slots={
                    "main": {"id": "deepseek-v4.1-flash-1214", "base_url": "http://llm-gateway.example.internal:8082", "invite_code": "self_host", "route": "template"},
                    "evaluator": {"id": "deepseek-v4.1-flash-1214", "base_url": "http://llm-gateway.example.internal:8082", "invite_code": "self_host", "route": "template"},
                },
                queue_id="",
                verifier_config={"enable_rules": True},
                stage_params={"oc_agent_names": ["main", "evaluator", "helper"]},
                input_spec={},
                upstream_context={},
                runner_mode="hive_sandbox",
            )
            b66 = asyncio.run(chain_hive_sandbox.resolve_stage_sandbox_bundle_async(ctx66, sandbox_suffix="deadbeef"))
            oc66 = b66.openclaw_settings
            assert oc66["models"]["providers"]["local"]["baseUrl"] == "http://llm-gateway.example.internal:8082/v1"
            assert oc66["models"]["providers"]["local"]["api"] == "openai-completions"
            assert oc66["models"]["providers"]["local"]["apiKey"] == secret_main
            assert oc66["models"]["providers"]["local"]["models"][0]["id"] == "deepseek-v4.1-flash-1214"
            assert oc66["models"]["providers"]["custom-eval"]["baseUrl"] == "http://llm-gateway.example.internal:8082/v1"
            assert oc66["models"]["providers"]["custom-eval"]["apiKey"] == secret_eval
            assert "apiKey" not in (oc66.get("tools", {}).get("web", {}).get("search", {}))
            agents_by_id = {e["id"]: e for e in oc66["agents"]["list"]}
            assert agents_by_id["main"]["agentDir"] == "/home/ma-user/.openclaw/agents/main"
            assert agents_by_id["main"]["workspace"] == "/home/ma-user/.openclaw/workspace"
            assert agents_by_id["evaluator"]["agentDir"] == "/home/ma-user/.openclaw/agents/evaluator"
            assert agents_by_id["evaluator"]["model"]["primary"] == "custom-eval/deepseek-v4.1-flash-1214"
            assert agents_by_id["helper"]["workspace"] == "/home/ma-user/.openclaw/workspace-helper"
            assert b66.suffix_api_keys is False

            # Zero plaintext leak in sanitized_summary
            summary_json = json.dumps(b66.sanitized_summary(), ensure_ascii=False)
            assert secret_main not in summary_json
            assert secret_eval not in summary_json
            assert b66.sanitized_summary()["openclaw_settings_configured"] is True
            assert b66.sanitized_summary()["openclaw_model"] == "deepseek-v4.1-flash-1214"

            # 2) 10.6 schema (agents.entries) -> ownership="explicit" and agents/<name>/agent agentDir
            ctx106 = chain_executor.StageExecutionContext(
                **{
                    **ctx66.__dict__,
                    "batch_id": "Chain-20261222-OC106",
                    "stage_params": {"harness_config_id": 102, "openclaw_gateway_port": 18899, "oc_agent_names": ["main", "evaluator"]},
                }
            )
            b106 = asyncio.run(chain_hive_sandbox.resolve_stage_sandbox_bundle_async(ctx106, sandbox_suffix="cafebabe"))
            oc106 = b106.openclaw_settings
            assert oc106["agents"]["ownership"] == "explicit"
            assert oc106["agents"]["entries"]["main"]["agentDir"] == "/home/ma-user/.openclaw/agents/main/agent"
            assert oc106["agents"]["entries"]["evaluator"]["agentDir"] == "/home/ma-user/.openclaw/agents/evaluator/agent"
            assert oc106["gateway"]["port"] == 18899
        finally:
            chain_hive_sandbox.set_model_key_requester(None)
            chain_hive_sandbox.clear_batch_model_key_cache()

    def test_placeholder_secret_env_never_clobbers_real_keys_and_stale_image_ignored(self, hive_chain_env):
        settings_dir: Path = hive_chain_env["settings_dir"]
        real_serper = "sk" + "-real-serper-51chars-0123456789abcdefghijklmnopqrstu"
        real_search = "sk" + "-real-search-51chars-0123456789abcdefghijklmnopqrstu"
        real_vl = "sk" + "-real-vlkey--51chars-0123456789abcdefghijklmnopqrstu"

        # Harness config has valid 51-char search keys, but stale placeholder image="xxx"
        h_dir = settings_dir / "harness" / "openclaw" / "harness-1" / "v1"
        h_dir.mkdir(parents=True, exist_ok=True)
        (h_dir / "config.yaml").write_text(
            textwrap.dedent(
                f"""\
                sandbox:
                  x86_cpu:
                    sandbox:
                      image: "xxx"
                      env:
                        - name: SERPER_API_KEY
                          value: "{real_serper}"
                        - name: SEARCH_API_KEY
                          value: "{real_search}"
                        - name: VL_API_KEY
                          value: "{real_vl}"
                """
            ),
            encoding="utf-8",
        )
        # Default linux_1.yaml sandbox config tries to overwrite SERPER_API_KEY with placeholder "sk-key" & empty SEARCH_API_KEY
        sb_dir = settings_dir / "sandbox"
        sb_dir.mkdir(parents=True, exist_ok=True)
        (sb_dir / "linux_1.yaml").write_text(
            textwrap.dedent(
                """\
                sandbox:
                  x86_cpu:
                    sandbox:
                      env:
                        - name: SERPER_API_KEY
                          value: "sk-key"
                        - name: SEARCH_API_KEY
                          value: ""
                        - name: VL_API_KEY
                          value: "placeholder"
                """
            ),
            encoding="utf-8",
        )

        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO harness_configs (id, harness_type, name, harness_dir, is_default) VALUES (1, 'openclaw', 'oc_legacy', 'harness/openclaw/harness-1', 1)"
            )
            conn.execute(
                "INSERT INTO harness_config_versions (id, config_id, version, status) VALUES (10, 1, 'v1', 'published')"
            )
            conn.execute(
                "INSERT INTO sandbox_configs (id, name, sandbox_type, sandbox_key, file, enabled, is_default) VALUES (1, 'linux_1', 'linux', 'x86_cpu', 'linux_1.yaml', 1, 1)"
            )

        ctx = chain_executor.StageExecutionContext(
            batch_id="Chain-20261222-EnvGuard",
            case_id="000001_q1",
            stage_index=0,
            node_id="s1",
            attempt=1,
            execution_mode="produce_and_verify",
            harness_type="openclaw",
            specialty="search",
            obs_root="obs://test-bucket/chains/Chain-20261222-EnvGuard",
            stage_obs_uri="obs://test-bucket/chains/Chain-20261222-EnvGuard/tasks/000001_q1/s1/attempt-001/",
            traj_uuid="u-envguard",
            image_name="",
            sandbox_type="linux",
            sandbox_config_id=1,
            code_repo_id=None,
            batch_code_source={},
            verifier_code_source={},
            model_slots={},
            queue_id="",
            verifier_config={},
            stage_params={"harness_config_id": 1},
            input_spec={},
            upstream_context={},
            runner_mode="hive_sandbox",
        )
        bundle = chain_hive_sandbox.resolve_stage_sandbox_bundle(ctx)
        env_map = {e["name"]: e["value"] for e in bundle.env}
        assert env_map["SERPER_API_KEY"] == real_serper
        assert env_map["SEARCH_API_KEY"] == real_search
        assert env_map["VL_API_KEY"] == real_vl
        # Stale image="xxx" MUST be ignored in favor of valid default image
        assert bundle.image != "xxx" and "multiharness:" in bundle.image
        # Summary exposes booleans only, ZERO secret values
        summary = bundle.sanitized_summary()
        assert summary["search_keys_configured"] == {
            "SERPER_API_KEY": True,
            "SEARCH_API_KEY": True,
            "VL_API_KEY": True,
        }
        summary_str = json.dumps(summary, ensure_ascii=False)
        assert real_serper not in summary_str and real_search not in summary_str and real_vl not in summary_str

    def test_compiler_openclaw_protocols_and_oc_qc_v1118_preset(self):
        tpl = {
            "id": 298,
            "name": "OpenClaw 搜索最新 OC 质检模板",
            "harness_type": "openclaw",
            "image_name": "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4",
            "tags": ["搜索"],
            "model_config": {
                "main": {"model_name": "deepseek-v4.1-flash-1214", "url": "http://llm-gateway.example.internal:8082/v1", "invite_code": "self_host"},
                "evaluator": {"model_name": "deepseek-v4.1-flash-1214", "url": "http://llm-gateway.example.internal:8082/v1", "invite_code": "self_host"},
                "user": {"model_name": "deepseek-v4.1-flash-1214", "url": "http://llm-gateway.example.internal:8082/v1", "invite_code": "self_host"},
                "qc": {"model_name": "deepseek-v4.1-flash-1214", "url": "http://llm-gateway.example.internal:8082/v1", "invite_code": "self_host"},
            },
            "qc_config": {
                "enabled": True,
                "pipeline": "oc_qc_v1118",
                "repo_url": "https://git.example.com/team/general-agent.git",
                "tag": "release-20261222",
                "subdir": "modules/03-trajectory-qa/qc_scripts",
            },
            "pipeline_config": {"enabled": False, "nodes": []},
            "harness_config": {"harness_type": "openclaw", "concurrent_num": 2},
        }
        payload = chain_template_compiler.compile_template_to_chain_payload(
            {
                "id": 2980,
                "task": "261221_search_oc_test",
                "harness_type": "openclaw",
                "task_path_obs": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/261221/v3_task_submit_test_128/task_configs/",
            },
            tpl,
        )
        assert len(payload["stages"]) == 1
        st = payload["stages"][0]
        vc = st["verifier_config"]
        assert vc["qc_pipeline"] == "oc_qc_v1118"
        assert vc["verifier_script_ref"] == "annealing@20261112/rule_filter_v4_oc_general.py"
        assert vc["enable_normalize_pgml2"] is True
        assert vc["enable_rules"] is True
        assert vc["enable_model_qc"] is True
        assert vc["model_qc_checks"] == "all"
        assert vc["enable_step_mask"] is True
        assert vc["step_mask_version"] == "v6"
        assert vc["enable_format_filter"] is False
        assert vc["frontend"] is False

        slots = st["model_slots"]
        for role in ("main", "evaluator", "simulator", "qc"):
            assert slots[role]["api_type"] == "openai-completions", f"unexpected api_type for {role}: {slots[role]}"

        # Explicit opt-in to enable_format_filter overrides oc_qc_v1118 default
        payload_opt = chain_template_compiler.compile_template_to_chain_payload(
            {"id": 2981, "task": "oc_opt_fmt", "harness_type": "openclaw"},
            tpl,
            overrides={"verifier_config": {"enable_format_filter": True}},
        )
        assert payload_opt["stages"][0]["verifier_config"]["enable_format_filter"] is True


class TestTeam298OpenClawGatewayLifecycle:
    """Verify OpenClaw gateway startup, readiness polling, port-conflict relaunch, early crash, and timeout."""

    def _make_fake_oc_bin(self, path: Path, body: str) -> Path:
        path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
        os.chmod(path, stat.S_IRWXU)
        return path

    def test_gateway_ready_port_retry_early_crash_and_timeout(self, tmp_path: Path):
        cluster = _FakeOmniEnvCluster(tmp_path / "sbx_root")
        cluster.start()
        try:
            def _make_bundle(oc_bin: Path, *, timeout_s: int = 10) -> chain_hive_sandbox.ResolvedSandboxBundle:
                b = chain_hive_sandbox.resolve_stage_sandbox_bundle(
                    type(
                        "Ctx",
                        (),
                        {
                            "harness_type": "openclaw",
                            "sandbox_type": "linux",
                            "sandbox_config_id": None,
                            "image_name": "multiharness:26.11.4",
                            "model_slots": {},
                            "stage_params": {
                                "controlplane_base_url": cluster.cp_url,
                                "openclaw_bash": str(oc_bin),
                                "openclaw_gateway_port": 18789,
                                "openclaw_gateway_timeout": timeout_s,
                                "openclaw_start_timeout": 1,
                            },
                        },
                    )()
                )
                b.controlplane_api_key = "test-cp-runtime-key"
                return b

            # 1) Happy path: gateway prints 'http server listening'
            ok_bin = self._make_fake_oc_bin(
                tmp_path / "oc_ok.sh",
                "echo '[gateway] http server listening on 127.0.0.1:18789'\nsleep 30\n",
            )
            b_ok = _make_bundle(ok_bin)
            client_ok = chain_hive_sandbox.HttpOmniEnvClient(b_ok)
            logs_ok: list[str] = []

            async def _run_ok():
                try:
                    await client_ok.create_and_wait_ready(b_ok, sandbox_id="oc-gw-ok")
                    gw_log = await chain_hive_sandbox._start_openclaw_gateway_in_sandbox(
                        client_ok, bundle=b_ok, remote_ws="/home/ma-user/workspace", log_lines=logs_ok, poll_interval_override=0.1
                    )
                    assert gw_log.endswith("/logs/gateway.log")
                finally:
                    await client_ok.exec_command(["/bin/bash", "-c", "p=$(cat /home/ma-user/workspace/logs/gateway.pid 2>/dev/null || true); [ -n \"$p\" ] && kill -TERM -- -\"$p\" \"$p\" 2>/dev/null || true"], timeout=10)
                    await client_ok.close()

            asyncio.run(_run_ok())
            assert any("OPENCLAW_GW_READY" in ln for ln in logs_ok)

            # 2) Port conflict retry: first invocation reports 'Port 18789 is already in use', second succeeds
            marker_file = tmp_path / "retry_marker"
            retry_bin = self._make_fake_oc_bin(
                tmp_path / "oc_retry.sh",
                f"if [ ! -f {marker_file} ]; then touch {marker_file}; echo 'Error: Port 18789 is already in use'; exit 1; fi\n"
                "echo '[gateway] http server listening on 127.0.0.1:18789'\nsleep 30\n",
            )
            b_retry = _make_bundle(retry_bin)
            client_retry = chain_hive_sandbox.HttpOmniEnvClient(b_retry)
            logs_retry: list[str] = []

            async def _run_retry():
                try:
                    await client_retry.create_and_wait_ready(b_retry, sandbox_id="oc-gw-retry")
                    await chain_hive_sandbox._start_openclaw_gateway_in_sandbox(
                        client_retry, bundle=b_retry, remote_ws="/home/ma-user/workspace", log_lines=logs_retry, poll_interval_override=0.1
                    )
                finally:
                    await client_retry.exec_command(["/bin/bash", "-c", "p=$(cat /home/ma-user/workspace/logs/gateway.pid 2>/dev/null || true); [ -n \"$p\" ] && kill -TERM -- -\"$p\" \"$p\" 2>/dev/null || true"], timeout=10)
                    await client_retry.close()

            asyncio.run(_run_retry())
            assert any("OPENCLAW_GW_PORT_OCCUPIED" in ln for ln in logs_retry)
            assert any("OPENCLAW_GW_READY" in ln for ln in logs_retry)

            # 3) Early crash Fail-Fast -> OPENCLAW_GATEWAY_START_FAILED
            crash_bin = self._make_fake_oc_bin(
                tmp_path / "oc_crash.sh",
                "echo 'FATAL: invalid openclaw.json syntax'\nexit 1\n",
            )
            b_crash = _make_bundle(crash_bin, timeout_s=20)
            client_crash = chain_hive_sandbox.HttpOmniEnvClient(b_crash)

            async def _run_crash():
                try:
                    await client_crash.create_and_wait_ready(b_crash, sandbox_id="oc-gw-crash")
                    await chain_hive_sandbox._start_openclaw_gateway_in_sandbox(
                        client_crash, bundle=b_crash, remote_ws="/home/ma-user/workspace", log_lines=[], poll_interval_override=0.1
                    )
                finally:
                    await client_crash.close()

            with pytest.raises(chain_hive_sandbox.HiveSandboxError) as exc_crash:
                asyncio.run(_run_crash())
            assert exc_crash.value.error_code == "OPENCLAW_GATEWAY_START_FAILED"
            assert "invalid openclaw.json syntax" in str(exc_crash.value)

            # 4) Readiness timeout -> OPENCLAW_GATEWAY_TIMEOUT
            hang_bin = self._make_fake_oc_bin(
                tmp_path / "oc_hang.sh",
                "echo 'booting gateway slowly...'\nsleep 30\n",
            )
            b_hang = _make_bundle(hang_bin, timeout_s=3)
            b_hang.openclaw_gateway_timeout = 1
            client_hang = chain_hive_sandbox.HttpOmniEnvClient(b_hang)

            async def _run_hang():
                try:
                    await client_hang.create_and_wait_ready(b_hang, sandbox_id="oc-gw-hang")
                    await chain_hive_sandbox._start_openclaw_gateway_in_sandbox(
                        client_hang, bundle=b_hang, remote_ws="/home/ma-user/workspace", log_lines=[], poll_interval_override=0.15
                    )
                finally:
                    await client_hang.exec_command(["/bin/bash", "-c", "p=$(cat /home/ma-user/workspace/logs/gateway.pid 2>/dev/null || true); [ -n \"$p\" ] && kill -TERM -- -\"$p\" \"$p\" 2>/dev/null || true"], timeout=10)
                    await client_hang.close()

            with pytest.raises(chain_hive_sandbox.HiveSandboxError) as exc_hang:
                asyncio.run(_run_hang())
            assert exc_hang.value.error_code == "OPENCLAW_GATEWAY_TIMEOUT"
        finally:
            cluster.stop()


class TestTeam298OpenClawHarvestAndPgml2:
    """Verify openclaw_segments bugfix, full session/log harvest, compact recovery, and eval_info backfill."""

    def test_openclaw_segments_handles_existing_target_dir_without_assets(self, tmp_path: Path):
        oc_case = tmp_path / "case_seg"
        _write_openclaw_session_fixture(oc_case / "agents")
        # Pre-create target dir to reproduce original P0-6 FileExistsError bug
        target_dir = tmp_path / "pre_existing_target"
        target_dir.mkdir(parents=True, exist_ok=True)

        buckets = openclaw_segments.convert(oc_case, target_dir, verifier_dir=QC_SCRIPTS_DIR)
        assert buckets["main"].is_file()
        rows = [json.loads(ln) for ln in buckets["main"].read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(rows) == 1
        assert len(rows[0]["messages"]) >= 5

    def test_harvest_and_normalize_openclaw_preserves_compact_reset_logs_and_excludes_skills(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        fake_home = tmp_path / "fake_home"
        monkeypatch.setenv("HOME", str(fake_home))

        # Populate ~/.openclaw/agents + ~/.openclaw/workspace (with mounted skills/ + real deliverable report.txt)
        _write_openclaw_session_fixture(fake_home / ".openclaw" / "agents", include_compact_stub_recovery=True)
        oc_ws = fake_home / ".openclaw" / "workspace"
        (oc_ws / "skills" / "baidu_web").mkdir(parents=True, exist_ok=True)
        (oc_ws / "skills" / "baidu_web" / "SKILL.md").write_text("# mounted input skill\n", encoding="utf-8")
        (oc_ws / "report.txt").write_text("2026 搜索评测报告正文\n", encoding="utf-8")

        task_root = tmp_path / "task_root"
        (task_root / "logs").mkdir(parents=True, exist_ok=True)
        (task_root / "logs" / "evaluator_use.log").write_text(
            "[Evaluator] turn=1 agent=evaluator 输出:\n"
            + json.dumps(
                {"completion": 1.0, "inclination": "satisfied", "rubric_checks": [{"id": "r1", "passed": True}]},
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        gw_log = tmp_path / "logs" / "gateway.log"
        gw_log.parent.mkdir(parents=True, exist_ok=True)
        gw_log.write_text("[gateway] http server listening on 127.0.0.1:18789\n", encoding="utf-8")
        monkeypatch.setenv("CHAIN_OPENCLAW_GATEWAY_LOG", str(gw_log))

        rollout_dir = tmp_path / "stage_art" / "rollout"
        ws_out_dir = rollout_dir / "workspace"
        ws_out_dir.mkdir(parents=True, exist_ok=True)
        logs: list[str] = []

        # Intentionally leave logs/trajectories/<run_id>/ empty to verify fallback to harvested OpenClaw *.trajectory.jsonl!
        traj_file = _harvest_real_production_artifacts(
            task_root=task_root,
            run_id="run-oc-01",
            rollout_dir=rollout_dir,
            workspace_out_dir=ws_out_dir,
            spec={"batch_id": "Chain-OC-Harvest", "case_id": "000001_q1", "node_id": "s1", "attempt": 1, "harness_type": "openclaw"},
            effective_harness="openclaw",
            harness_result={},
            log_lines=logs,
        )
        assert traj_file.is_file()
        # Mounted read-only skills/ excluded from rollout/workspace, actual deliverable report.txt preserved!
        assert (ws_out_dir / "report.txt").is_file()
        assert not (ws_out_dir / "skills" / "baidu_web" / "SKILL.md").exists()

        # All 4 OpenClaw session artifact types & logs preserved under raw_sessions/openclaw/<case_id>/
        oc_saved_main = rollout_dir / "raw_sessions" / "openclaw" / "000001_q1" / "agents" / "main" / "sessions"
        assert (oc_saved_main / "sess-oc-001.trajectory.jsonl").is_file()
        assert (oc_saved_main / "sess-oc-001.jsonl").is_file()
        assert (oc_saved_main / "sess-oc-001.jsonl.reset.2026-12-22T18-00-00").is_file()
        assert (oc_saved_main / "sess-oc-001.trajectory-path.json").is_file()
        oc_saved_logs = rollout_dir / "raw_sessions" / "openclaw" / "000001_q1" / "logs"
        assert (oc_saved_logs / "evaluator_use.log").is_file()
        assert (oc_saved_logs / "gateway.log").is_file()

        # Normalize via official workspace_to_pangu@1017/traj_to_converted.py + add_eval_info.py
        norm = normalize_local_rollout(
            rollout_dir,
            harness="openclaw",
            case_id="000001_q1",
            work_dir=tmp_path / "norm_work",
            verifier_dir=QC_SCRIPTS_DIR,
            local_workspace_dir=ws_out_dir,
            traj_uuid="uuid-oc-000001",
            batch_id="Chain-OC-Harvest",
            node_id="s1",
            attempt=1,
        )
        assert norm.extra["mode"] == "cli_oc_traj_to_converted_1017"
        assert len(norm.records) == 1
        rec = norm.records[0]
        assert rec["format"] == "panguml"
        assert rec["uuid"] == "uuid-oc-000001"
        uinfo = rec["meta_info"]["unique_info"]
        # Compact-log stub recovery succeeded (full text recovered, no truncated stub!)
        tool_msgs = [m for m in rec["messages"] if m.get("role") == "tool"]
        assert any("94.2%" in str(m.get("content", "")) for m in tool_msgs)
        assert uinfo["info"]["field_recovered"] >= 1
        # eval_info & eval_result backfilled from evaluator_use.log!
        assert isinstance(uinfo.get("eval_info"), list) and uinfo["eval_info"][0]["completion"] == 1.0
        assert uinfo["eval_result"]["level"] == "L3"
        # Deliverable report.txt matched into delivery list!
        assert any("report.txt" in d for d in uinfo.get("delivery") or [])


class TestTeam298FullLiveOpenClawOcQcV1118AndArchiveE2E:
    """Live Node.js cc_mock_server.mjs + _FakeOmniEnvCluster + OpenClaw Gateway + oc_qc_v1118 + TEAM-295 Archive E2E."""

    def test_live_openclaw_search_oc_qc_v1118_and_archive_closed_loop(
        self, hive_chain_env, monkeypatch: pytest.MonkeyPatch
    ):
        tmp_path: Path = hive_chain_env["tmp_path"]
        client = hive_chain_env["client"]
        headers = hive_chain_env["headers"]
        secret_oc_key = "sk" + "-live-oc-mock-secret-999888777666555444"

        # 1) Start live Node.js cc_mock_server.mjs (serves all 8 llm_qc_inspection checks incl. search_strategy & search_time!)
        mock_proc = subprocess.Popen(
            ["node", str(CC_MOCK_SCRIPT), "--host", "127.0.0.1", "--port", "0", "--api-key", secret_oc_key],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert mock_proc.stdout is not None
        ready_line = mock_proc.stdout.readline().strip()
        ready_info = json.loads(ready_line)
        mock_base_url = str(ready_info["baseURL"])

        # Fake openclaw gateway executable inside sandbox
        fake_oc_bin = tmp_path / "fake_openclaw_cli.sh"
        fake_oc_bin.write_text(
            "#!/bin/bash\n"
            "echo '[gateway] http server listening on 127.0.0.1:18789'\n"
            "sleep 60\n",
            encoding="utf-8",
        )
        os.chmod(fake_oc_bin, stat.S_IRWXU)

        # Pre-generate realistic OpenClaw session fixtures on host so producer script stays self-contained
        fixture_bank = tmp_path / "oc_fixture_bank"
        for cid, trig_mask in (("000001_q1", False), ("000002_q1", True)):
            _write_openclaw_session_fixture(
                fixture_bank / cid / "agents",
                session_id=f"sess-{cid}",
                include_compact_stub_recovery=True,
                trigger_search_mask=trig_mask,
            )

        # Producer script running inside sandbox: verifies openclaw.json uploaded & writes real OpenClaw session files
        oc_producer_script = tmp_path / "oc_fake_producer.py"
        oc_producer_script.write_text(
            textwrap.dedent(
                f"""\
                import json, os, shutil
                from pathlib import Path

                case_id = os.environ["CHAIN_CASE_ID"]
                rollout_dir = Path(os.environ["CHAIN_ROLLOUT_DIR"])
                oc_cfg_path = Path.home() / ".openclaw" / "openclaw.json"
                assert oc_cfg_path.is_file(), f"missing openclaw.json at {{oc_cfg_path}}"
                oc_cfg = json.loads(oc_cfg_path.read_text(encoding="utf-8"))
                assert oc_cfg["models"]["providers"]["local"]["baseUrl"].endswith("/v1")
                assert oc_cfg["models"]["providers"]["local"]["api"] == "openai-completions"
                assert oc_cfg["gateway"]["port"] == 18789
                gw_log = Path(os.environ.get("CHAIN_OPENCLAW_GATEWAY_LOG", ""))
                assert gw_log.is_file() and "http server listening" in gw_log.read_text(encoding="utf-8").lower()

                oc_case_root = rollout_dir / "raw_sessions" / "openclaw" / case_id
                shutil.copytree(Path({str(fixture_bank)!r}) / case_id / "agents", oc_case_root / "agents", dirs_exist_ok=True)
                (oc_case_root / "logs").mkdir(parents=True, exist_ok=True)
                (oc_case_root / "logs" / "evaluator_use.log").write_text(
                    "[Evaluator] turn=1 agent=evaluator 输出:\\n"
                    + json.dumps({{"completion": 1.0, "rubric_checks": [{{"id": "r1", "passed": True}}]}}, ensure_ascii=False)
                    + "\\n",
                    encoding="utf-8",
                )
                ws_dir = rollout_dir / "workspace"
                ws_dir.mkdir(parents=True, exist_ok=True)
                (ws_dir / "report.txt").write_text("2026 搜索评测报告\\n", encoding="utf-8")
                (rollout_dir / "trajectory.json").write_text(
                    json.dumps({{"case_id": case_id, "harness_type": "openclaw", "messages": []}}, ensure_ascii=False),
                    encoding="utf-8",
                )
                print(f"[oc-producer] produced case={{case_id}} openclaw.json=OK", flush=True)
                """
            ),
            encoding="utf-8",
        )

        cluster = _FakeOmniEnvCluster(tmp_path / "cluster_root")
        cluster.start()
        monkeypatch.setenv("CHAIN_OBS_UPLOAD", "disabled")
        monkeypatch.setenv("HIVE_CHAIN_ARCHIVE_ALLOWED_PREFIXES", "obs://test-bucket/archive")
        monkeypatch.setenv("CHAIN_TEST_OC_KEY", secret_oc_key)

        try:
            # Verify mock server healthz (bypass sandbox HTTP_PROXY for loopback)
            _no_proxy_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with _no_proxy_opener.open(f"{mock_base_url}/healthz", timeout=5) as resp:
                assert resp.status == 200

            # 2) Compile payload via chain_template_compiler with oc_qc_v1118 preset
            tpl = {
                "id": 29800,
                "name": "OC Search oc_qc_v1118 E2E",
                "harness_type": "openclaw",
                "image_name": "multiharness:26.11.4",
                "tags": ["搜索"],
                "model_config": {
                    "main": {"model_name": "deepseek-v4.1-flash-1214", "url": mock_base_url},
                    "evaluator": {"model_name": "deepseek-v4.1-flash-1214", "url": mock_base_url},
                    "user": {"model_name": "deepseek-v4.1-flash-1214", "url": mock_base_url},
                    "qc": {"model_name": "deepseek-v4.1-flash-1214", "url": mock_base_url, "secret_ref": "env:CHAIN_TEST_OC_KEY"},
                },
                "qc_config": {
                    "enabled": True,
                    "pipeline": "oc_qc_v1118",
                },
                "pipeline_config": {"enabled": False, "nodes": []},
                "harness_config": {"harness_type": "openclaw", "concurrent_num": 2},
            }
            compiled = chain_template_compiler.compile_template_to_chain_payload(
                {
                    "id": 29899,
                    "task": "261221_search_oc_test",
                    "harness_type": "openclaw",
                    "chain_archive_target": "obs://test-bucket/archive/team298_oc_e2e",
                },
                tpl,
                overrides={"runner_mode": "hive_sandbox"},
                auto_start=True,
            )
            st0 = compiled["stages"][0]
            st0["model_slots"]["main"]["secret_ref"] = "env:CHAIN_TEST_OC_KEY"
            st0["model_slots"]["evaluator"]["secret_ref"] = "env:CHAIN_TEST_OC_KEY"
            st0["model_slots"]["simulator"]["secret_ref"] = "env:CHAIN_TEST_OC_KEY"
            st0["verifier_config"]["verifier_dir"] = str(QC_SCRIPTS_DIR)
            st0["stage_params"].update(
                {
                    "controlplane_base_url": cluster.cp_url,
                    "controlplane_api_key_ref": "env:CHAIN_TEST_CP_KEY",
                    "obs_upload": "disabled",
                    "obs_upload_mode": "disabled",
                    "poll_interval_seconds": 0.1,
                    "timeout_seconds": 180,
                    "start_openclaw_gateway": True,
                    "openclaw_bash": str(fake_oc_bin),
                    "openclaw_gateway_port": 18789,
                    "openclaw_gateway_poll_interval": 0.1,
                    "oc_agent_names": ["main", "evaluator"],
                    "produce_command": [sys.executable, str(oc_producer_script)],
                }
            )
            monkeypatch.setenv("CHAIN_TEST_CP_KEY", "test-cp-runtime-key")
            compiled.pop("case_count", None)
            compiled["cases"] = [
                {"case_id": "000001_q1", "prompt": "search normal"},
                {"case_id": "000002_q1", "prompt": "search with turn-1 mask"},
            ]
            compiled["archive_config"]["upload_to_obs"] = False

            # 3) Submit & wait for completion
            res = client.post("/api/chains", json=compiled, headers=headers)
            assert res.status_code == 200, res.text
            batch_id = res.json()["id"]
            detail = _wait_batch(client, headers, batch_id, timeout=90.0)
            assert detail["status"] == "completed", detail
            if detail["case_counts"]["completed"] != 2:
                diag = {}
                for cid in ("000001_q1", "000002_q1"):
                    lg = client.get(f"/api/chains/{batch_id}/cases/{cid}/stages/0/logs", headers=headers).json()
                    diag[cid] = {
                        "status": (lg.get("run") or {}).get("status"),
                        "error_code": (lg.get("run") or {}).get("error_code"),
                        "error_message": (lg.get("run") or {}).get("error_message"),
                        "logs_tail": str(lg.get("logs_text") or "")[-1800:],
                    }
                pytest.fail(f"expected 2 completed cases, got counts={detail['case_counts']} diag={json.dumps(diag, ensure_ascii=False)}")
            assert detail["case_counts"]["completed"] == 2, detail
            assert detail["case_counts"]["rejected"] == 0, detail
            assert detail["case_counts"]["failed"] == 0, detail
            assert len(cluster.closed_ids) == 2
            assert any(p.endswith("/.openclaw/openclaw.json") for p in cluster.uploaded_paths)

            # Verify cc_mock_server ACTUALLY received live OpenClaw search Model QC checks!
            with _no_proxy_opener.open(f"{mock_base_url}/__stats", timeout=5) as stats_resp:
                stats_doc = json.loads(stats_resp.read().decode("utf-8"))
            seen_roles = {ev.get("role") for ev in (stats_doc.get("recent") or [])}
            assert "qc_search_strategy" in seen_roles, f"search_strategy check did NOT hit live mock! seen={seen_roles}"
            assert "qc_search_time" in seen_roles, f"search_time check did NOT hit live mock! seen={seen_roles}"
            assert "qc_general" in seen_roles, f"general check did NOT hit live mock! seen={seen_roles}"

            # Inspect both cases' receipts & verified trajectories
            mirror_root = chain_executor.chain_local_mirror_root(batch_id)
            stage_node_id = compiled["stages"][0]["node_id"]
            for cid, expect_w0 in (("000001_q1", False), ("000002_q1", True)):
                stage_dir = mirror_root / "tasks" / cid / stage_node_id / "attempt-001"
                receipt = json.loads((stage_dir / "result.json").read_text(encoding="utf-8"))
                assert receipt["decision"] == "pass", receipt
                assert (stage_dir / "logs" / "gateway.log").is_file()
                qsum = receipt["outputs"]["qc_pipeline_summary"]
                assert qsum["normalize_pgml2"]["status"] == "passed"
                assert qsum["normalize_pgml2"]["mode"] == "cli_oc_traj_to_converted_1017"
                assert qsum["rules"]["status"] == "passed"
                assert "rule_filter_v4_oc_general.py" in qsum["rules"]["script_path"]
                assert qsum["frontend_qc"]["enabled"] is False and qsum["frontend_qc"]["status"] == "skipped"
                assert qsum["model_qc"]["enabled"] is True and qsum["model_qc"]["status"] == "passed"
                assert qsum["step_mask"]["enabled"] is True and qsum["step_mask"]["status"] == "passed"
                assert "rule_step_mask_v6_shared_general.py" in qsum["step_mask"]["script_path"]
                assert qsum["format_filter"]["enabled"] is False and qsum["format_filter"]["status"] == "skipped"

                vfile = stage_dir / "rollout" / "verified_trajectory.jsonl"
                assert vfile.is_file()
                rows = [json.loads(ln) for ln in vfile.read_text(encoding="utf-8").splitlines() if ln.strip()]
                assert len(rows) == 1
                rec = rows[0]
                uinfo = rec["meta_info"]["unique_info"]
                assert uinfo["search_check"]["check_status"] == "success"
                asst_weights = [m.get("weight") for m in rec["messages"] if m.get("role") == "assistant"]
                assert len(asst_weights) == 3
                assert all(w in (0, 1) for w in asst_weights)
                if expect_w0:
                    # Case 2 triggered search_check masking on turn 1, preserved by rule_step_mask_v6!
                    assert uinfo["search_check"]["has_problem"] is True
                    assert 0 in asst_weights and 1 in asst_weights
                else:
                    assert all(w == 1 for w in asst_weights)

            # 4) Trigger TEAM-295 final archive & verify merged trainable .jsonl + uuid_map.jsonl
            arch_res = client.post(
                f"/api/chains/{batch_id}/archive",
                json={"upload_to_obs": False},
                headers=headers,
            )
            assert arch_res.status_code == 200, arch_res.text
            arch_data = arch_res.json()
            assert arch_data["status"] == "completed", arch_data
            assert arch_data["eligible_count"] == 2
            assert arch_data["run_jsonl_lines"] == 2
            run_jsonl = Path(arch_data["artifacts"]["run_jsonl_local_path"])
            arch_jsonl = Path(arch_data["artifacts"]["archive_jsonl_local_path"])
            assert run_jsonl.is_file()
            assert arch_jsonl.is_file()
            merged_rows = [json.loads(ln) for ln in run_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert len(merged_rows) == 2
            # Verify uuid_map entries have non-null verified_trajectory.jsonl URI
            umap_path = Path(arch_data["artifacts"]["uuid_map_jsonl_local_path"])
            umap_rows = [json.loads(ln) for ln in umap_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert len(umap_rows) == 2
            for uentry in umap_rows:
                assert str(uentry.get("trajectory_obs_uri") or "").endswith("/rollout/verified_trajectory.jsonl")
                assert str(uentry.get("workspace_obs") or "").endswith("/rollout/workspace")

            # 5) Zero plaintext secret leakage across ALL SQLite tables, receipts, logs, and archived artifacts
            conn = sqlite3.connect(db.settings.DB_PATH)
            try:
                all_tables = [
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                    if r and r[0] and not str(r[0]).startswith("sqlite_")
                ]
                assert "chain_batches" in all_tables and "chain_cases" in all_tables
                for tbl in all_tables:
                    for row in conn.execute(f'SELECT * FROM "{tbl}"').fetchall():
                        assert secret_oc_key not in str(row), f"secret leaked in {tbl}"
            finally:
                conn.close()
            for fpath in list(mirror_root.rglob("*")) + [run_jsonl, umap_path]:
                if fpath.is_file() and fpath.stat().st_size <= 2 * 1024 * 1024:
                    txt = fpath.read_text(encoding="utf-8", errors="replace")
                    assert secret_oc_key not in txt, f"secret leaked in {fpath}"
        finally:
            cluster.stop()
            mock_proc.terminate()
            try:
                mock_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                mock_proc.kill()

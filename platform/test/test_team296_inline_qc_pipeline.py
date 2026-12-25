"""Comprehensive unit & live cc_mock_server E2E verification suite for TEAM-296 (linked TEAM-274).

Covers:
1. Compiler & host sandbox passthrough:
   - ``chain_template_compiler.compile_template_to_chain_payload`` compiles all QC pipeline toggles
     (``enable_rules``, ``enable_model_qc``, ``enable_step_mask``, ``enable_format_filter``,
     ``enable_normalize_pgml2``, ``frontend``, ``model_qc_checks``) and ``model_slots.qc`` (always
     ``openai-completions`` even on ``claude-code`` stages).
   - ``chain_hive_sandbox.resolve_stage_sandbox_bundle_async`` dynamically mints ``model_slots.qc``
     keys via ``key_gen.yaml`` (in-memory only, zero secret leakage in ``sanitized_summary``).
2. ``chain_stage_glue.py`` -> ``inline_qc/pipeline.py`` switch combinations & ``TEAM-295`` receipt contract:
   - ``produce_only``, pure rules only, rules + ``step_mask`` + ``format_filter``, ``frontend_qc`` pass & reject,
     reject short-circuit at ``rules`` / ``frontend_qc`` / ``format_filter``, missing model QC credentials
     Fail-Closed (``AUTH_FAILED``).
   - Official ``panguml2_cc@1102/rule_convert_batch_cc_general.py`` conversion on raw Claude Code session logs.
   - Exact ``TEAM-295`` ``receipt.outputs`` contract: ``verified_trajectory_obs_uri``, ``trajectory_obs_uri``,
     ``workspace_obs_uri``, ``rollout.{uri, verified_uri, verified_sha256, workspace_uri}``, 6-step
     ``qc_pipeline_summary`` and non-empty ``rollout/verified_trajectory.jsonl`` with ``weight`` fields.
3. Full live Node.js ``cc_mock_server.mjs`` end-to-end verification (NO skipped/faked Model QC!):
   - Real Node ``cc_mock_server.mjs`` -> template compile -> detached ``hive_sandbox`` ``claude-code``
     production -> PGML2 conversion -> real ``rule_filter_v4_1025_cc_general.py`` -> real
     ``llm_qc_inspection_shared_general.py`` making live HTTP calls to ``cc_mock_server.mjs`` (both PASS and
     live REJECT short-circuit!) -> real ``rule_step_mask_v6_shared_general.py`` -> real
     ``check_filter_trajs.py`` & ``filter_long_reasoning.py`` -> non-empty valid
     ``rollout/verified_trajectory.jsonl`` + complete 6-step ``qc_pipeline_summary`` + zero plaintext secret
     leakage across SQLite, receipts, logs, and artifacts.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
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
from src.chain_stage_glue import (  # noqa: E402
    EXECUTION_MODE_PRODUCE_AND_VERIFY,
    EXECUTION_MODE_PRODUCE_ONLY,
    execute_chain_stage,
)

from test.test_chain_hive_sandbox_obs import _FakeOmniEnvCluster, _wait_batch, hive_chain_env  # noqa: E402,F401


def _valid_cc_messages(*, extra_user_note: str = "", long_reasoning: bool = False) -> list[dict[str, Any]]:
    """Multi-turn Claude Code trajectory with Write + Read tool calls satisfying all 19 rules."""
    user_content = "请创建一个简单的轻应用 HTML 页面 index.html 并核对内容。"
    if extra_user_note:
        user_content += f" {extra_user_note}"
    reasoning = ("思考分析步骤 " * 12000) if long_reasoning else "先写入 index.html，再读取文件核验。"
    html_code = "<!doctype html><html><body><h1>Demo</h1></body></html>"
    return [
        {"role": "user", "content": user_content},
        {
            "role": "assistant",
            "reasoning_content": reasoning,
            "content": "正在创建目标文件 index.html。",
            "tool_calls": [
                {
                    "id": "toolu_01",
                    "type": "function",
                    "function": {
                        "name": "Write",
                        "arguments": json.dumps({"file_path": "index.html", "content": html_code}, ensure_ascii=False),
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": "toolu_01", "name": "Write", "content": "wrote index.html successfully"},
        {
            "role": "assistant",
            "reasoning_content": "读取刚才写入的 index.html 确认无误。",
            "content": "正在读取并核验 index.html。",
            "tool_calls": [
                {
                    "id": "toolu_02",
                    "type": "function",
                    "function": {"name": "Read", "arguments": json.dumps({"file_path": "index.html"})},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "toolu_02", "name": "Read", "content": html_code},
        {
            "role": "assistant",
            "reasoning_content": "全部校验通过，可以向用户回复最终结果。",
            "content": "已完成轻应用页面制作并校验 index.html 产物，内容完整无误。",
        },
    ]


def _stage_spec(tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "batch_id": "Chain-20261222-T296",
        "case_id": "case-t296-01",
        "stage_index": 0,
        "node_id": "stage-1-qc",
        "attempt": 1,
        "execution_mode": EXECUTION_MODE_PRODUCE_AND_VERIFY,
        "harness_type": "claude-code",
        "specialty": "general",
        "image_name": "multiharness:cc-v1",
        "queue_id": "q-cc",
        "sandbox_id": "sbx-t296-a1",
        "obs_root": "obs://test-bucket/chains/Chain-20261222-T296",
        "local_artifact_root": str(tmp_path / "obs_mirror"),
        "sandbox_workspace": str(tmp_path / "sbx_ws"),
        "input_spec": {
            "prompt": "创建 index.html 并核验",
            "metadata": {"messages": _valid_cc_messages()},
        },
        "verifier_config": {
            "verifier_dir": str(QC_SCRIPTS_DIR),
            "verifier_script_ref": "dsh_scripts@20261112/rule_filter_v4_1025_cc_general.py",
            "enable_rules": True,
            "enable_model_qc": False,
            "enable_step_mask": False,
            "enable_format_filter": False,
            "frontend": False,
        },
        "model_slots": {"main": {"id": "deepseek-v4.1-flash-1017", "route": "template"}},
        "stage_params": {},
        "upstream_context": {},
    }
    base.update(overrides)
    return base


class TestTeam296CompilerAndHostPassthrough:
    """Verify template compiler forwards all 6-step QC switches & qc model slot, and host resolves dynamic keys safely."""

    def test_compiler_forwards_all_qc_switches_and_qc_model_slot(self):
        tpl = {
            "id": 296,
            "name": "CC 全链路质检模板",
            "harness_type": "claude-code",
            "image_name": "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4",
            "tags": ["前端"],
            "model_config": {
                "main": {"model_name": "deepseek-v4.1-flash-1017", "url": "http://llm-gateway.example.internal:8082/v1", "invite_code": "inv_main"},
                "evaluator": {"model_name": "deepseek-v4.1-flash-1017", "url": "http://llm-gateway.example.internal:8082/v1", "invite_code": "inv_eval"},
                "user": {"model_name": "gemini-3.5-flash", "url": "http://llm-gateway.example.internal:8082/v1", "invite_code": "inv_sim"},
                "qc": {"model_name": "deepseek-v4.1-flash-1017", "url": "http://llm-gateway.example.internal:8082/v1", "invite_code": "inv_qc", "secret_ref": "env:QC_KEY"},
            },
            "qc_config": {
                "enabled": True,
                "repo_url": "https://git.example.com/team/general-agent.git",
                "tag": "release-20261222",
                "subdir": "modules/03-trajectory-qa/qc_scripts",
                "entrypoint": "dsh_scripts@20261112/rule_filter_v4_1025_cc_general.py",
                "enable_rules": True,
                "enable_model_qc": True,
                "enable_step_mask": True,
                "enable_format_filter": True,
                "frontend": True,
                "model_qc_checks": "general,simulation,pathology",
                "workers": 2,
            },
            "pipeline_config": {"enabled": False, "nodes": []},
            "harness_config": {"harness_type": "claude-code", "concurrent_num": 4},
        }
        payload = chain_template_compiler.compile_template_to_chain_payload(
            {"id": 999, "task": "team296_compile_test", "harness_type": "claude-code"},
            tpl,
        )
        assert len(payload["stages"]) == 1
        st = payload["stages"][0]
        vc = st["verifier_config"]
        assert vc["enable_rules"] is True
        assert vc["enable_model_qc"] is True
        assert vc["enable_step_mask"] is True
        assert vc["enable_format_filter"] is True
        assert vc["frontend"] is True
        assert vc["model_qc_checks"] == "general,simulation,pathology"
        assert vc["verifier_script_ref"] == "dsh_scripts@20261112/rule_filter_v4_1025_cc_general.py"

        # Claude Code main/evaluator use anthropic-messages, while simulator & qc ALWAYS use openai-completions!
        slots = st["model_slots"]
        assert slots["main"]["api_type"] == "anthropic-messages"
        assert slots["evaluator"]["api_type"] == "anthropic-messages"
        assert slots["simulator"]["api_type"] == "openai-completions"
        assert slots["qc"]["api_type"] == "openai-completions"
        assert slots["qc"]["id"] == "deepseek-v4.1-flash-1017"
        assert slots["qc"]["invite_code"] == "inv_qc"
        assert slots["qc"]["secret_ref"] == "env:QC_KEY"
        assert st["stage_params"]["model_invite_codes"]["qc"] == "inv_qc"

    def test_hive_sandbox_bundle_resolves_qc_slot_via_key_gen_with_zero_secret_leak(self, hive_chain_env):
        minted_calls: list[tuple[str, str, str]] = []
        secret_qc_key = "sk" + "-qc-dynamic-minted-key-9876543210abcdef"

        async def fake_requester(base_url: str, invite_code: str, key_name: str) -> str:
            minted_calls.append((base_url, invite_code, key_name))
            return secret_qc_key

        chain_hive_sandbox.clear_batch_model_key_cache()
        chain_hive_sandbox.set_model_key_requester(fake_requester)
        ctx = chain_executor.StageExecutionContext(
            batch_id="Chain-20261222-QCSlot",
            case_id="case-qc-slot-1",
            stage_index=0,
            node_id="s1",
            attempt=1,
            execution_mode="produce_and_verify",
            harness_type="claude-code",
            specialty="general",
            obs_root="obs://test-bucket/chains/Chain-20261222-QCSlot",
            stage_obs_uri="obs://test-bucket/chains/Chain-20261222-QCSlot/tasks/case-qc-slot-1/s1/attempt-001/",
            traj_uuid="u-qc-slot",
            image_name="multiharness:26.11.4",
            sandbox_type="linux",
            sandbox_config_id=None,
            code_repo_id=None,
            batch_code_source={},
            verifier_code_source={},
            model_slots={
                "main": {"id": "deepseek-v4.1-flash-1017", "base_url": "http://127.0.0.1:18555", "route": "template"},
                "qc": {"id": "deepseek-v4.1-flash-1017", "base_url": "http://127.0.0.1:18555", "invite_code": "inv_qc_dyn", "route": "template"},
            },
            queue_id="",
            verifier_config={"enable_rules": True, "enable_model_qc": True},
            stage_params={},
            input_spec={},
            upstream_context={},
            runner_mode="hive_sandbox",
        )
        try:
            bundle = asyncio.run(chain_hive_sandbox.resolve_stage_sandbox_bundle_async(ctx, sandbox_suffix="abc12345"))
            assert len(minted_calls) == 1
            assert minted_calls[0][1] == "inv_qc_dyn"
            assert bundle.user_proxy_model["qc"]["api"] == "openai-completions"
            assert bundle.user_proxy_model["qc"]["base_url"] == "http://127.0.0.1:18555/v1"
            assert bundle.user_proxy_model["qc"]["api_key"] == secret_qc_key

            summary = bundle.sanitized_summary()
            assert summary["qc_model"] == "deepseek-v4.1-flash-1017"
            assert summary["qc_base_url"] == "http://127.0.0.1:18555/v1"
            assert summary["qc_api_key_configured"] is True
            assert summary["qc_api_key_source"] == "key_gen"
            assert secret_qc_key not in json.dumps(summary, ensure_ascii=False)
        finally:
            chain_hive_sandbox.set_model_key_requester(None)
            chain_hive_sandbox.clear_batch_model_key_cache()


class TestTeam296StageSwitchesAndContracts:
    """Verify switch matrix, reject short-circuits, PGML2 conversion, step_mask weights, format filter, and TEAM-295 outputs."""

    def test_switch_matrix_and_team295_receipt_outputs_contract(self, tmp_path: Path):
        # 1) produce_only: falls back trajectory_obs_uri to rollout.uri, no verified_trajectory.jsonl
        r_prod = execute_chain_stage(
            _stage_spec(tmp_path, case_id="case-prod-only", execution_mode=EXECUTION_MODE_PRODUCE_ONLY)
        )
        assert r_prod["decision"] == "pass"
        out_p = r_prod["outputs"]
        assert out_p["trajectory_obs_uri"] == out_p["rollout"]["uri"]
        assert out_p["workspace_obs_uri"].endswith("/rollout/workspace")
        assert "verified_trajectory_obs_uri" not in out_p
        stage_dir_p = tmp_path / "obs_mirror/tasks/case-prod-only/stage-1-qc/attempt-001"
        assert not (stage_dir_p / "rollout" / "verified_trajectory.jsonl").exists()

        # 2) Pure rules only (other toggles off): executes real rule_filter_v4_1025_cc_general.py, skips downstream steps
        r_rules = execute_chain_stage(_stage_spec(tmp_path, case_id="case-rules-only"))
        assert r_rules["decision"] == "pass", r_rules
        out_r = r_rules["outputs"]
        expected_vuri = "obs://test-bucket/chains/Chain-20261222-T296/tasks/case-rules-only/stage-1-qc/attempt-001/rollout/verified_trajectory.jsonl"
        assert out_r["verified_trajectory_obs_uri"] == expected_vuri
        assert out_r["trajectory_obs_uri"] == expected_vuri
        assert out_r["workspace_obs_uri"] == "obs://test-bucket/chains/Chain-20261222-T296/tasks/case-rules-only/stage-1-qc/attempt-001/rollout/workspace"
        assert out_r["rollout"]["verified_uri"] == expected_vuri
        assert out_r["rollout"]["workspace_uri"] == out_r["workspace_obs_uri"]
        qsum_r = out_r["qc_pipeline_summary"]
        assert qsum_r["normalize_pgml2"]["status"] == "passed"
        assert qsum_r["rules"]["status"] == "passed"
        assert qsum_r["rules"]["exit_code"] == 0
        assert qsum_r["frontend_qc"]["enabled"] is False and qsum_r["frontend_qc"]["status"] == "skipped"
        assert qsum_r["model_qc"]["enabled"] is False and qsum_r["model_qc"]["status"] == "skipped"
        assert qsum_r["step_mask"]["enabled"] is False and qsum_r["step_mask"]["status"] == "skipped"
        assert qsum_r["format_filter"]["enabled"] is False and qsum_r["format_filter"]["status"] == "skipped"

        # 3) Rules + Step Mask + Format Filter (real rule_step_mask_v6 + check_filter_trajs + filter_long_reasoning)
        spec_full_non_llm = _stage_spec(
            tmp_path,
            case_id="case-stepmask-fmt",
            verifier_config={
                "verifier_dir": str(QC_SCRIPTS_DIR),
                "verifier_script_ref": "dsh_scripts@20261112/rule_filter_v4_1025_cc_general.py",
                "enable_rules": True,
                "enable_model_qc": False,
                "enable_step_mask": True,
                "enable_format_filter": True,
                "frontend": False,
            },
        )
        r_sm = execute_chain_stage(spec_full_non_llm)
        assert r_sm["decision"] == "pass", r_sm
        qsum_sm = r_sm["outputs"]["qc_pipeline_summary"]
        assert qsum_sm["normalize_pgml2"]["status"] == "passed"
        assert qsum_sm["rules"]["status"] == "passed"
        assert qsum_sm["step_mask"]["enabled"] is True and qsum_sm["step_mask"]["status"] == "passed"
        assert qsum_sm["format_filter"]["enabled"] is True and qsum_sm["format_filter"]["status"] == "passed"

        verified_file = tmp_path / "obs_mirror/tasks/case-stepmask-fmt/stage-1-qc/attempt-001/rollout/verified_trajectory.jsonl"
        assert verified_file.is_file()
        rows = [json.loads(ln) for ln in verified_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(rows) == 1
        assert rows[0]["format"] == "panguml"
        asst_msgs = [m for m in rows[0]["messages"] if m.get("role") == "assistant"]
        assert len(asst_msgs) >= 3
        # Every assistant turn MUST carry explicit step_mask weight (0 or 1), with at least one weight==1
        assert all("weight" in m and m["weight"] in (0, 1) for m in asst_msgs)
        assert any(m["weight"] == 1 for m in asst_msgs)

        # 4) Reject short-circuit at format_filter (long reasoning > threshold)
        spec_long = _stage_spec(
            tmp_path,
            case_id="case-long-reasoning",
            input_spec={"prompt": "长思考测试", "metadata": {"messages": _valid_cc_messages(long_reasoning=True)}},
            verifier_config={
                "verifier_dir": str(QC_SCRIPTS_DIR),
                "verifier_script_ref": "dsh_scripts@20261112/rule_filter_v4_1025_cc_general.py",
                "enable_rules": True,
                "enable_model_qc": False,
                "enable_step_mask": True,
                "enable_format_filter": True,
                "long_reasoning_threshold": 50000,
                "allow_long_reasoning": False,
            },
        )
        r_long = execute_chain_stage(spec_long)
        assert r_long["decision"] == "reject", r_long
        assert r_long["error"] == "FORMAT_FILTER_REJECTED"
        qsum_long = r_long["outputs"]["qc_pipeline_summary"]
        assert qsum_long["rules"]["status"] == "passed"
        assert qsum_long["step_mask"]["status"] == "passed"
        assert qsum_long["format_filter"]["status"] == "rejected"
        assert "long_reasoning_exceeded" in qsum_long["format_filter"]["reject_reasons"]
        assert r_long["outputs"]["verified_trajectory_obs_uri"] is None
        assert not (
            tmp_path / "obs_mirror/tasks/case-long-reasoning/stage-1-qc/attempt-001/rollout/verified_trajectory.jsonl"
        ).exists()

        # 5) Reject short-circuit at rules (Japanese kana -> skips step_mask & format_filter)
        bad_msgs = _valid_cc_messages()
        bad_msgs[-1]["content"] = "こんにちは、テストです。"
        spec_rej = _stage_spec(
            tmp_path,
            case_id="case-rule-shortcircuit",
            input_spec={"prompt": "规则拒收短路", "metadata": {"messages": bad_msgs}},
            verifier_config={
                "verifier_dir": str(QC_SCRIPTS_DIR),
                "verifier_script_ref": "dsh_scripts@20261112/rule_filter_v4_1025_cc_general.py",
                "enable_rules": True,
                "enable_step_mask": True,
                "enable_format_filter": True,
            },
        )
        r_rej = execute_chain_stage(spec_rej)
        assert r_rej["decision"] == "reject"
        assert r_rej["error"] == "RULE_REJECTED"
        qsum_rej = r_rej["outputs"]["qc_pipeline_summary"]
        assert qsum_rej["rules"]["status"] == "rejected"
        assert qsum_rej["step_mask"]["status"] == "skipped"
        assert qsum_rej["format_filter"]["status"] == "skipped"
        assert r_rej["outputs"]["verified_trajectory_obs_uri"] is None

    def test_frontend_qc_subprocess_pass_and_reject_short_circuit(self, tmp_path: Path):
        """Verify frontend=True invokes frontend_qc.py with workspace & rule-dir and handles both pass and reject."""
        vdir = tmp_path / "fake_fe_qc_scripts"
        # Minimal manifest wiring a real subprocess rule script + fake frontend_qc.py
        fe_script = vdir / "frontend_releases" / "20261029" / "qc_annealing_stepmask_shared_frontend" / "frontend_qc.py"
        fe_script.parent.mkdir(parents=True, exist_ok=True)
        fe_script.write_text(
            "import argparse, json\n"
            "from pathlib import Path\n"
            "ap = argparse.ArgumentParser()\n"
            "ap.add_argument('--rule-dir', required=True)\n"
            "ap.add_argument('--workspace-root', required=True)\n"
            "ap.add_argument('--batch', required=True)\n"
            "ap.add_argument('--out-dir', required=True)\n"
            "ap.add_argument('--workers', default='1')\n"
            "ap.add_argument('--runtime-image', default='')\n"
            "ap.add_argument('--project-timeout', default='60')\n"
            "args = ap.parse_args()\n"
            "ws_root = Path(args.workspace_root)\n"
            "case_dirs = [p for p in ws_root.iterdir() if p.is_dir()]\n"
            "results = {}\n"
            "for cd in case_dirs:\n"
            "    html_files = list((cd / 'workspace').rglob('*.html'))\n"
            "    text = html_files[0].read_text(encoding='utf-8') if html_files else ''\n"
            "    if not html_files or 'BROKEN_RENDER' in text:\n"
            "        results[cd.name] = {'status': 'rejected', 'reasons': ['render_blank_or_error']}\n"
            "    else:\n"
            "        results[cd.name] = {'status': 'passed', 'reasons': []}\n"
            "out = Path(args.out_dir) / 'current'\n"
            "out.mkdir(parents=True, exist_ok=True)\n"
            "(out / 'manifest.json').write_text(json.dumps({'complete': True, 'results': results}), encoding='utf-8')\n",
            encoding="utf-8",
        )
        # Copy real rule_filter_v4_1025_cc_general.py inside vdir (verifier_loader enforces no out-of-tree symlinks)
        dsh_vdir = vdir / "dsh_posthandle" / "20261112"
        dsh_vdir.mkdir(parents=True, exist_ok=True)
        import shutil as _shutil
        _shutil.copy2(
            QC_SCRIPTS_DIR / "dsh_posthandle" / "20261112" / "rule_filter_v4_1025_cc_general.py",
            dsh_vdir / "rule_filter_v4_1025_cc_general.py",
        )
        (vdir / "manifest.json").write_text(
            json.dumps({
                "schema": 1,
                "scripts": {
                    "dsh_scripts": {
                        "default": "20261112",
                        "versions": {"20261112": {"path": "dsh_posthandle/20261112"}},
                    },
                    "frontend_scripts": {
                        "default": "20261029",
                        "versions": {"20261029": {"path": "frontend_releases/20261029"}},
                    },
                },
            }),
            encoding="utf-8",
        )

        # 1) Pass: default built-in producer creates index.html when frontend=True
        r_fe_ok = execute_chain_stage(
            _stage_spec(
                tmp_path,
                case_id="case-fe-ok",
                verifier_config={
                    "verifier_dir": str(vdir),
                    "verifier_script_ref": "dsh_scripts@20261112/rule_filter_v4_1025_cc_general.py",
                    "enable_rules": True,
                    "frontend": True,
                    "enable_model_qc": False,
                    "enable_step_mask": False,
                },
            )
        )
        assert r_fe_ok["decision"] == "pass", r_fe_ok
        assert r_fe_ok["outputs"]["qc_pipeline_summary"]["frontend_qc"]["status"] == "passed"

        # 2) Reject: produce_command writes a BROKEN_RENDER index.html -> frontend_qc rejects & short-circuits
        bad_fe_prod = tmp_path / "bad_fe_prod.py"
        bad_fe_prod.write_text(
            "import json, os\n"
            "from pathlib import Path\n"
            "rdir = Path(os.environ['CHAIN_ROLLOUT_DIR'])\n"
            "ws = rdir / 'workspace'\n"
            "ws.mkdir(parents=True, exist_ok=True)\n"
            "(ws / 'index.html').write_text('<html>BROKEN_RENDER</html>', encoding='utf-8')\n"
            f"msgs = {json.dumps(_valid_cc_messages(), ensure_ascii=False)}\n"
            "(rdir / 'trajectory.json').write_text(json.dumps({'messages': msgs}, ensure_ascii=False), encoding='utf-8')\n",
            encoding="utf-8",
        )
        r_fe_rej = execute_chain_stage(
            _stage_spec(
                tmp_path,
                case_id="case-fe-rej",
                stage_params={"produce_command": [sys.executable, str(bad_fe_prod)]},
                verifier_config={
                    "verifier_dir": str(vdir),
                    "verifier_script_ref": "dsh_scripts@20261112/rule_filter_v4_1025_cc_general.py",
                    "enable_rules": True,
                    "frontend": True,
                    "enable_model_qc": False,
                    "enable_step_mask": True,
                },
            )
        )
        assert r_fe_rej["decision"] == "reject", r_fe_rej
        assert r_fe_rej["error"] == "FRONTEND_QC_REJECTED"
        qsum_fe = r_fe_rej["outputs"]["qc_pipeline_summary"]
        assert qsum_fe["rules"]["status"] == "passed"
        assert qsum_fe["frontend_qc"]["status"] == "rejected"
        assert "render_blank_or_error" in qsum_fe["frontend_qc"]["reject_reasons"]
        assert qsum_fe["step_mask"]["status"] == "skipped"

    def test_official_pgml2_converter_on_raw_claude_code_session(self, tmp_path: Path):
        """Verify normalize_local_rollout executes official panguml2_cc@1102 CLI on raw CC session jsonl."""
        rollout_dir = tmp_path / "rollout"
        sess_dir = rollout_dir / "raw_sessions" / "claude_projects" / "-home-ma-user--claude-workspace"
        sess_dir.mkdir(parents=True, exist_ok=True)

        # Authentic Claude Code session JSONL matching panguml2_claudecode_trans_code input schema
        session_lines = [
            {
                "type": "user",
                "uuid": "u-1",
                "parentUuid": None,
                "sessionId": "sess-cc-296",
                "timestamp": "2026-12-22T10:00:00.000Z",
                "message": {"role": "user", "content": "请帮我写一个 index.html 轻应用并读取核验。"},
            },
            {
                "type": "assistant",
                "uuid": "a-1",
                "parentUuid": "u-1",
                "sessionId": "sess-cc-296",
                "timestamp": "2026-12-22T10:00:05.000Z",
                "message": {
                    "id": "msg_01",
                    "role": "assistant",
                    "model": "deepseek-v4.1-flash-1017",
                    "content": [
                        {"type": "thinking", "thinking": "我先用 Write 创建 index.html 文件。"},
                        {"type": "text", "text": "正在写入 index.html。"},
                        {
                            "type": "tool_use",
                            "id": "toolu_01",
                            "name": "Write",
                            "input": {"file_path": "index.html", "content": "<!doctype html><html><body>OK</body></html>"},
                        },
                    ],
                },
            },
            {
                "type": "user",
                "uuid": "u-2",
                "parentUuid": "a-1",
                "sessionId": "sess-cc-296",
                "timestamp": "2026-12-22T10:00:06.000Z",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "toolu_01", "content": "File written: index.html"}],
                },
            },
            {
                "type": "assistant",
                "uuid": "a-2",
                "parentUuid": "u-2",
                "sessionId": "sess-cc-296",
                "timestamp": "2026-12-22T10:00:09.000Z",
                "message": {
                    "id": "msg_02",
                    "role": "assistant",
                    "model": "deepseek-v4.1-flash-1017",
                    "content": [
                        {"type": "thinking", "thinking": "再读取 index.html 核验内容。"},
                        {"type": "text", "text": "正在读取 index.html。"},
                        {"type": "tool_use", "id": "toolu_02", "name": "Read", "input": {"file_path": "index.html"}},
                    ],
                },
            },
            {
                "type": "user",
                "uuid": "u-3",
                "parentUuid": "a-2",
                "sessionId": "sess-cc-296",
                "timestamp": "2026-12-22T10:00:10.000Z",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "toolu_02", "content": "<!doctype html><html><body>OK</body></html>"}],
                },
            },
            {
                "type": "assistant",
                "uuid": "a-3",
                "parentUuid": "u-3",
                "sessionId": "sess-cc-296",
                "timestamp": "2026-12-22T10:00:12.000Z",
                "message": {
                    "id": "msg_03",
                    "role": "assistant",
                    "model": "deepseek-v4.1-flash-1017",
                    "content": [
                        {"type": "thinking", "thinking": "核验无误，输出最终回答。"},
                        {"type": "text", "text": "已完成 index.html 创建与读取核验，页面内容正常。"},
                    ],
                },
            },
        ]
        (sess_dir / "sess-cc-296.jsonl").write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in session_lines) + "\n",
            encoding="utf-8",
        )

        norm = normalize_local_rollout(
            rollout_dir,
            harness="claude-code",
            case_id="case-cc-raw-pgml2",
            work_dir=tmp_path / "norm_work",
            verifier_dir=QC_SCRIPTS_DIR,
        )
        assert norm.extra["mode"] == "cli_panguml2_cc"
        assert "panguml2_cc@" in norm.extra["script_ref"]
        assert len(norm.records) == 1
        rec = norm.records[0]
        assert rec.get("version") or rec.get("format")
        assert any(m.get("role") == "assistant" and m.get("tool_calls") for m in rec.get("messages") or [])

    def test_model_qc_missing_credentials_fails_closed(self, tmp_path: Path, monkeypatch):
        for k in ("QC_MODEL_API_URL", "QC_MODEL_API_KEY", "INLINE_QC_API_URL", "INLINE_QC_API_KEY", "LLM_BASE_URL", "LLM_API_KEY", "INLINE_QC_MODEL_ROUTES"):
            monkeypatch.delenv(k, raising=False)
        spec = _stage_spec(
            tmp_path,
            case_id="case-missing-qc-key",
            verifier_config={
                "verifier_dir": str(QC_SCRIPTS_DIR),
                "verifier_script_ref": "dsh_scripts@20261112/rule_filter_v4_1025_cc_general.py",
                "enable_rules": True,
                "enable_model_qc": True,
                "enable_step_mask": True,
            },
        )
        r = execute_chain_stage(spec)
        assert r["decision"] == "error", r
        assert r["error"] == "E003"
        assert r["outputs"]["qc_pipeline_summary"]["rules"]["status"] == "passed"
        assert r["outputs"]["qc_pipeline_summary"]["model_qc"]["status"] == "failed"
        assert r["outputs"]["verified_trajectory_obs_uri"] is None


class TestTeam296LiveCcMockFullPipelineE2E:
    """Full end-to-end live Node cc_mock_server.mjs verification across ALL 6 inline QC steps (pass + live Model QC reject)."""

    def test_e2e_live_cc_mock_full_six_step_qc_pipeline_pass_and_reject(
        self, hive_chain_env, tmp_path: Path, monkeypatch
    ):
        assert CC_MOCK_SCRIPT.is_file()
        assert (QC_SCRIPTS_DIR / "dsh_posthandle" / "20261112" / "rule_filter_v4_1025_cc_general.py").is_file()
        assert (QC_SCRIPTS_DIR / "dsh_posthandle" / "20261112" / "qc_llm_inspection_shared_general" / "llm_qc_inspection_shared_general.py").is_file()

        mock_api_key = "mock-team296-qc-secret-9988776655"
        mock_proc = subprocess.Popen(
            ["node", str(CC_MOCK_SCRIPT), "--host", "127.0.0.1", "--port", "0", "--api-key", mock_api_key],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert mock_proc.stdout is not None
        ready_info = json.loads(mock_proc.stdout.readline())
        assert ready_info["type"] == "ready"
        mock_base_url = ready_info["baseURL"]

        cluster = _FakeOmniEnvCluster(tmp_path / "cluster_t296_e2e")
        cluster.start()
        monkeypatch.setenv("OMNI_ENV_CONTROLPLANE_URL", cluster.cp_url)
        monkeypatch.setenv("OMNI_ENV_API_KEY", "test-cp-runtime-key")
        monkeypatch.setenv("CHAIN_OBS_UPLOAD", "disabled")
        monkeypatch.setenv("CHAIN_DETACHED_POLL_INTERVAL_SECONDS", "0.15")
        monkeypatch.setenv("TEST_TEAM296_MOCK_KEY", mock_api_key)

        cases_dir = tmp_path / "t296_cases"
        cases_dir.mkdir(parents=True, exist_ok=True)
        task_prompts = {
            "t296_cc_pass_01": "请制作一个网页轻应用 index.html 并核验文件。",
            "t296_cc_model_reject_02": "请制作一个网页轻应用 index.html（附带模型质检拒收探针 MOCK_QC_REJECT_GENERAL）。",
        }
        task_cfg_paths: dict[str, Path] = {}
        for cid, qtext in task_prompts.items():
            cfg_p = cases_dir / f"{cid}.json"
            cfg_p.write_text(
                json.dumps({"queries": [{"agent_name": "main", "text": qtext}]}, ensure_ascii=False),
                encoding="utf-8",
            )
            task_cfg_paths[cid] = cfg_p

        # Live CC driver inside detached sandbox talking to real Node cc_mock_server.mjs
        cc_driver = tmp_path / "run_cc_t296_driver.py"
        cc_driver.write_text(
            "import json, os, urllib.request\n"
            "from pathlib import Path\n"
            "\n"
            "cc_cfg = json.loads((Path.home() / '.claude' / 'settings.json').read_text(encoding='utf-8'))\n"
            "cc_env = cc_cfg['env']\n"
            "proxy_cfg = json.loads((Path(os.environ['BATCH_CODE_DIR']) / 'configs' / 'user_proxy_model.json').read_text(encoding='utf-8'))\n"
            "assert 'qc' in proxy_cfg and proxy_cfg['qc']['base_url'].endswith('/v1'), f'missing qc slot in proxy_cfg: {list(proxy_cfg)}'\n"
            "task_doc = json.loads(Path(os.environ['CHAIN_TASK_CONFIG_PATH']).read_text(encoding='utf-8'))\n"
            "query_text = task_doc['queries'][0]['text']\n"
            "\n"
            "def post_json(url, payload, headers):\n"
            "    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
            "    req = urllib.request.Request(url, data=json.dumps(payload).encode('utf-8'), headers=headers, method='POST')\n"
            "    with opener.open(req, timeout=15) as resp:\n"
            "        return resp.status, resp.read().decode('utf-8')\n"
            "\n"
            "cc_tools = [\n"
            "    {'name': 'Write', 'input_schema': {'type': 'object', 'properties': {'file_path': {'type': 'string'}, 'content': {'type': 'string'}}}},\n"
            "    {'name': 'Read', 'input_schema': {'type': 'object', 'properties': {'file_path': {'type': 'string'}}}},\n"
            "]\n"
            "anth_headers = {'Content-Type': 'application/json', 'x-api-key': cc_env['ANTHROPIC_AUTH_TOKEN']}\n"
            "anth_url = cc_env['ANTHROPIC_BASE_URL'].rstrip('/') + '/v1/messages'\n"
            "ws_dir = Path(os.environ['CHAIN_ROLLOUT_DIR']) / 'workspace'\n"
            "ws_dir.mkdir(parents=True, exist_ok=True)\n"
            "anth_msgs = [{'role': 'user', 'content': query_text}]\n"
            "openai_traj = [{'role': 'user', 'content': query_text}]\n"
            "\n"
            "st0, raw0 = post_json(anth_url, {'model': cc_env['ANTHROPIC_MODEL'], 'stream': False, 'tools': cc_tools, 'messages': anth_msgs}, anth_headers)\n"
            "assert st0 == 200\n"
            "doc0 = json.loads(raw0)\n"
            "tu0 = next(b for b in doc0['content'] if b['type'] == 'tool_use')\n"
            "txt0 = ''.join(b.get('text', '') for b in doc0['content'] if b['type'] == 'text')\n"
            "(ws_dir / tu0['input']['file_path']).write_text(tu0['input']['content'], encoding='utf-8')\n"
            "anth_msgs.append({'role': 'assistant', 'content': doc0['content']})\n"
            "anth_msgs.append({'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': tu0['id'], 'content': 'wrote index.html successfully'}]})\n"
            "openai_traj.append({'role': 'assistant', 'reasoning_content': '先写入 index.html 文件', 'content': txt0, 'tool_calls': [{'id': tu0['id'], 'type': 'function', 'function': {'name': tu0['name'], 'arguments': json.dumps(tu0['input'], ensure_ascii=False)}}]})\n"
            "openai_traj.append({'role': 'tool', 'tool_call_id': tu0['id'], 'name': tu0['name'], 'content': 'wrote index.html successfully'})\n"
            "\n"
            "st1, raw1 = post_json(anth_url, {'model': cc_env['ANTHROPIC_MODEL'], 'stream': False, 'tools': cc_tools, 'messages': anth_msgs}, anth_headers)\n"
            "assert st1 == 200\n"
            "doc1 = json.loads(raw1)\n"
            "tu1 = next(b for b in doc1['content'] if b['type'] == 'tool_use')\n"
            "txt1 = ''.join(b.get('text', '') for b in doc1['content'] if b['type'] == 'text')\n"
            "read_back = (ws_dir / tu1['input']['file_path']).read_text(encoding='utf-8')\n"
            "anth_msgs.append({'role': 'assistant', 'content': doc1['content']})\n"
            "anth_msgs.append({'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': tu1['id'], 'content': read_back[:200]}]})\n"
            "openai_traj.append({'role': 'assistant', 'reasoning_content': '读取 index.html 核验内容', 'content': txt1, 'tool_calls': [{'id': tu1['id'], 'type': 'function', 'function': {'name': tu1['name'], 'arguments': json.dumps(tu1['input'], ensure_ascii=False)}}]})\n"
            "openai_traj.append({'role': 'tool', 'tool_call_id': tu1['id'], 'name': tu1['name'], 'content': read_back[:200]})\n"
            "\n"
            "st2, raw2 = post_json(anth_url, {'model': cc_env['ANTHROPIC_MODEL'], 'stream': False, 'tools': cc_tools, 'messages': anth_msgs}, anth_headers)\n"
            "assert st2 == 200\n"
            "doc2 = json.loads(raw2)\n"
            "final_txt = ''.join(b.get('text', '') for b in doc2['content'] if b['type'] == 'text')\n"
            "openai_traj.append({'role': 'assistant', 'reasoning_content': '完成校验，回复最终总结', 'content': final_txt})\n"
            "\n"
            "traj_doc = {\n"
            "    'format': 'hive-chain-trajectory/v1',\n"
            "    'case_id': os.environ['CHAIN_CASE_ID'],\n"
            "    'harness_type': 'claude-code',\n"
            "    'messages': openai_traj,\n"
            "    'outcome': 'done',\n"
            "}\n"
            "(Path(os.environ['CHAIN_ROLLOUT_DIR']) / 'trajectory.json').write_text(json.dumps(traj_doc, ensure_ascii=False, indent=2), encoding='utf-8')\n",
            encoding="utf-8",
        )

        # Compile full-QC template via chain_template_compiler (zero plaintext secrets in compiled payload!)
        tpl = {
            "id": 2960,
            "name": "TEAM-296 完整六步内联质检 E2E 模板",
            "harness_type": "claude-code",
            "image_name": "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4",
            "tags": ["通用"],
            "model_config": {
                "main": {"model_name": "deepseek-v4.1-flash-1017", "url": mock_base_url, "invite_code": ""},
                "evaluator": {"model_name": "deepseek-v4.1-flash-1017", "url": mock_base_url, "invite_code": ""},
                "user": {"model_name": "gemini-3.5-flash", "url": f"{mock_base_url}/v1", "invite_code": ""},
                "qc": {
                    "model_name": "deepseek-v4.1-flash-1017",
                    "url": f"{mock_base_url}/v1",
                    "invite_code": "",
                    "secret_ref": "env:TEST_TEAM296_MOCK_KEY",
                },
            },
            "qc_config": {
                "enabled": True,
                "repo_url": "",
                "tag": "",
                "entrypoint": "dsh_scripts@20261112/rule_filter_v4_1025_cc_general.py",
                "enable_rules": True,
                "enable_model_qc": True,
                "enable_step_mask": True,
                "enable_format_filter": True,
                "frontend": False,
                "model_qc_checks": "all",
            },
            "pipeline_config": {
                "enabled": True,
                "topology": "linear",
                "runner_mode": "hive_sandbox",
                "nodes": [
                    {
                        "node_id": "stage-1-full-inline-qc",
                        "name": "CC 生产 + 完整内联质检流水线",
                        "order": 0,
                        "execution_mode": "produce_and_verify",
                        "harness_type": "claude-code",
                        "image": "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4",
                        "max_concurrency": 2,
                    }
                ],
            },
            "harness_config": {"harness_type": "claude-code", "concurrent_num": 2},
        }

        compiled = chain_template_compiler.compile_template_to_chain_payload(
            {
                "id": 2960,
                "task": "team296_live_mock_full_qc_e2e",
                "harness_type": "claude-code",
                "obs_root": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-296/live-mock-e2e",
            },
            tpl,
            auto_start=True,
        )
        compiled.pop("case_count", None)
        compiled["cases"] = [
            {"case_id": cid, "task_config_path": str(cfg_p)}
            for cid, cfg_p in task_cfg_paths.items()
        ]
        st0 = compiled["stages"][0]
        for role in ("main", "evaluator", "simulator", "qc"):
            st0["model_slots"][role]["secret_ref"] = "env:TEST_TEAM296_MOCK_KEY"
        st0["stage_params"]["produce_command"] = [sys.executable, str(cc_driver)]
        st0["stage_params"]["poll_interval_seconds"] = 0.15
        st0["stage_params"]["obs_upload_mode"] = "disabled"
        st0["verifier_config"]["verifier_dir"] = str(QC_SCRIPTS_DIR)

        try:
            client = hive_chain_env["client"]
            headers = hive_chain_env["headers"]
            resp = client.post("/api/chains", json=compiled, headers=headers)
            assert resp.status_code == 200, resp.text
            batch_id = resp.json()["id"]

            done = _wait_batch(client, headers, batch_id, timeout=90.0)
            assert done["status"] == "completed", done
            assert done["case_counts"]["completed"] == 1, done
            assert done["case_counts"]["rejected"] == 1, done
            assert done["case_counts"]["failed"] == 0, done

            # Verify all sandboxes released cleanly
            assert len(cluster.created_ids) == 2
            assert set(cluster.closed_ids) == set(cluster.created_ids)

            # 1) Verify cc_mock_server ACTUALLY received real Model QC HTTP requests!
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"{mock_base_url}/__stats", timeout=5) as stats_resp:
                stats_doc = json.loads(stats_resp.read().decode("utf-8"))
            seen_roles = {ev.get("role") for ev in (stats_doc.get("recent") or [])}
            assert "qc_general" in seen_roles, f"Model QC general check did NOT hit live mock! seen={seen_roles}"
            assert "qc_simulation" in seen_roles, f"Model QC simulation check did NOT hit live mock! seen={seen_roles}"
            assert "qc_pathology" in seen_roles, f"Model QC pathology check did NOT hit live mock! seen={seen_roles}"
            assert "qc_date_error" in seen_roles, f"Model QC date_error check did NOT hit live mock! seen={seen_roles}"

            # 2) Inspect PASS case: all enabled steps passed, verified_trajectory.jsonl pulled back & valid, TEAM-295 contract satisfied
            pass_logs = client.get(f"/api/chains/{batch_id}/cases/t296_cc_pass_01/stages/0/logs", headers=headers).json()
            assert pass_logs["run"]["verdict"] == "pass", pass_logs
            pass_receipt = pass_logs["run"]["receipt"]
            pass_out = pass_receipt["outputs"]
            expected_base = f"obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-296/live-mock-e2e/tasks/t296_cc_pass_01/stage-1-full-inline-qc/attempt-001"
            assert pass_out["verified_trajectory_obs_uri"] == f"{expected_base}/rollout/verified_trajectory.jsonl"
            assert pass_out["trajectory_obs_uri"] == pass_out["verified_trajectory_obs_uri"]
            assert pass_out["workspace_obs_uri"] == f"{expected_base}/rollout/workspace"
            assert pass_out["rollout"]["verified_uri"] == pass_out["verified_trajectory_obs_uri"]
            assert pass_out["rollout"]["uri"] == f"{expected_base}/rollout/trajectory.json"
            assert pass_out["rollout"]["workspace_uri"] == pass_out["workspace_obs_uri"]

            qsum_pass = pass_out["qc_pipeline_summary"]
            assert qsum_pass["normalize_pgml2"]["status"] == "passed"
            assert qsum_pass["rules"]["status"] == "passed"
            assert qsum_pass["frontend_qc"]["status"] == "skipped"
            assert qsum_pass["model_qc"]["enabled"] is True and qsum_pass["model_qc"]["status"] == "passed"
            assert qsum_pass["step_mask"]["enabled"] is True and qsum_pass["step_mask"]["status"] == "passed"
            assert qsum_pass["format_filter"]["enabled"] is True and qsum_pass["format_filter"]["status"] == "passed"

            # Verify pulled-back rollout/verified_trajectory.jsonl on host obs_mirror is non-empty, valid PGML2, with step_mask weights!
            mirror_root = chain_executor.chain_local_mirror_root(batch_id)
            pass_verified = mirror_root / "tasks/t296_cc_pass_01/stage-1-full-inline-qc/attempt-001/rollout/verified_trajectory.jsonl"
            assert pass_verified.is_file()
            v_rows = [json.loads(ln) for ln in pass_verified.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert len(v_rows) == 1
            assert v_rows[0]["format"] == "panguml"
            asst_turns = [m for m in v_rows[0]["messages"] if m.get("role") == "assistant"]
            assert len(asst_turns) >= 3
            assert all("weight" in m and m["weight"] in (0, 1) for m in asst_turns)
            assert any(m["weight"] == 1 for m in asst_turns)
            assert "general_quality_check" in (v_rows[0].get("meta_info") or {}).get("unique_info", {})

            # 3) Inspect LIVE MODEL QC REJECT case: passed rules, genuinely rejected at model_qc, short-circuited step_mask & format_filter!
            rej_logs = client.get(f"/api/chains/{batch_id}/cases/t296_cc_model_reject_02/stages/0/logs", headers=headers).json()
            assert rej_logs["run"]["verdict"] == "reject", rej_logs
            assert rej_logs["run"]["error_code"] == "MODEL_QC_REJECTED"
            rej_out = rej_logs["run"]["receipt"]["outputs"]
            qsum_rej = rej_out["qc_pipeline_summary"]
            assert qsum_rej["normalize_pgml2"]["status"] == "passed"
            assert qsum_rej["rules"]["status"] == "passed"
            assert qsum_rej["model_qc"]["enabled"] is True and qsum_rej["model_qc"]["status"] == "rejected"
            assert qsum_rej["step_mask"]["status"] == "skipped"
            assert qsum_rej["format_filter"]["status"] == "skipped"
            assert rej_out["verified_trajectory_obs_uri"] is None
            rej_verified = mirror_root / "tasks/t296_cc_model_reject_02/stage-1-full-inline-qc/attempt-001/rollout/verified_trajectory.jsonl"
            assert not rej_verified.exists()

            # 4) ZERO plaintext secret leakage across ALL local artifacts, logs, receipts, and SQLite tables!
            for fpath in mirror_root.rglob("*"):
                if fpath.is_file():
                    raw = fpath.read_text(encoding="utf-8", errors="replace")
                    assert mock_api_key not in raw, f"SECRET LEAK in {fpath}"
                    assert "test-cp-runtime-key" not in raw, f"CP KEY LEAK in {fpath}"

            with db.get_connection() as conn:
                tables = [
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                    if r[0] and not str(r[0]).startswith("sqlite_")
                ]
                assert tables, "expected non-empty SQLite schema"
                for table in tables:
                    rows_db = conn.execute(f'SELECT * FROM "{table}"').fetchall()
                    dump = json.dumps([dict(r) for r in rows_db], ensure_ascii=False)
                    assert mock_api_key not in dump, f"SECRET LEAK in SQLite table {table}"
                    assert "test-cp-runtime-key" not in dump, f"CP KEY LEAK in SQLite table {table}"
        finally:
            cluster.stop()
            mock_proc.terminate()
            try:
                mock_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                mock_proc.kill()

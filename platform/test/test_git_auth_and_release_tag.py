# -*- coding: utf-8 -*-
"""TEAM-277 离线单测：私有 Forgejo / GitHub 按主机隔离鉴权、release-tag 探测与零泄露脱敏。

完全离线，基于本地真实裸仓 + `git http-backend` 搭建带 HTTP Basic 鉴权的本地
Smart HTTP Git 服务端，覆盖：
  1. 主机隔离：FORGEJO_TOKEN 仅发往 FORGEJO_HOSTS，GITHUB_TOKEN 仅发往 GITHUB_HOSTS，
     绝不跨域名串用或泄露；支持 FORGEJO_TOKEN_FILE、FORGEJO_USERNAME、GIT_HOST_TOKENS；
  2. 真实 Smart HTTP 端到端链路：
     - `POST /api/code-repos/validate-release-tag`（模板页质检配置 / QC / PipelineSandbox 代理）
     - `POST /api/chains/validate-release-tag`（Pipeline 节点 / 原生链式编排）
     - `ensure_dual_code_sources_ready`（运行期同时拉取批跑代码仓与质检代码仓）
  3. 零落盘与零泄露：`.repo/.git/config` 绝不写入明文 Token；报错与 `_safe()` 彻底脱敏
     原文 Token、Base64 Basic 串、URL 凭据与 Authorization 头；
  4. 异常路径：无凭据 / 错误 Token 快速失败（不白跑 3 次重试）并返回清晰诊断；
     合法凭据下不存在的 Tag（`release-99999999`）或不合规 Tag 名返回 400 而非鉴权错。

运行：
  cd modules/02-batch-run/openclaw-hive/platform && pytest test/test_git_auth_and_release_tag.py -v
"""
from __future__ import annotations

import asyncio
import base64
import http.server
import os
import subprocess
import sys
import tarfile
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PLATFORM_DIR not in sys.path:
    sys.path.insert(0, PLATFORM_DIR)

from api.core.config import settings  # noqa: E402
from api.core.database import init_db  # noqa: E402
from api.core.security import get_current_user, require_operator  # noqa: E402
from api.routers import chains, code_repos  # noqa: E402
from api.services import code_repo_sync as crs  # noqa: E402


def _git(cmd: list[str], cwd: Path) -> str:
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "Test Bot",
        "GIT_AUTHOR_EMAIL": "test@deepdiver.local",
        "GIT_COMMITTER_NAME": "Test Bot",
        "GIT_COMMITTER_EMAIL": "test@deepdiver.local",
    })
    proc = subprocess.run(
        ["git", *cmd],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _git_http_backend_path() -> str:
    exec_path = subprocess.check_output(["git", "--exec-path"], text=True).strip()
    backend = os.path.join(exec_path, "git-http-backend")
    if not os.path.isfile(backend):
        pytest.skip(f"git-http-backend not found at {backend}")
    return backend


class _AuthGitHTTPServer:
    """本地 Smart HTTP Git 服务端，模拟私有 Forgejo/Gitea 仓库（强制校验 HTTP Basic）。"""

    def __init__(self, project_root: Path, expected_auth_headers: set[str], backend_path: str):
        self.project_root = project_root
        self.expected_auth_headers = expected_auth_headers
        self.backend_path = backend_path
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _handle(self, method: str) -> None:
                auth_header = self.headers.get("Authorization") or ""
                outer.requests.append({
                    "method": method,
                    "path": self.path,
                    "has_auth": bool(auth_header),
                    "auth_matched": auth_header in outer.expected_auth_headers,
                    "auth_header": auth_header,
                })
                if auth_header not in outer.expected_auth_headers:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="Forgejo Private"')
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    body = b"Unauthorized\n"
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                content_length = int(self.headers.get("Content-Length") or "0")
                req_body = self.rfile.read(content_length) if content_length > 0 else b""
                path_only, _, query = self.path.partition("?")
                cgi_env = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "GIT_PROJECT_ROOT": str(outer.project_root),
                    "GIT_HTTP_EXPORT_ALL": "1",
                    "PATH_INFO": path_only,
                    "QUERY_STRING": query,
                    "REQUEST_METHOD": method,
                    "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                    "CONTENT_LENGTH": str(len(req_body)),
                    "REMOTE_USER": "team-hub-deploy-ro",
                }
                proc = subprocess.run(
                    [outer.backend_path],
                    input=req_body,
                    env=cgi_env,
                    capture_output=True,
                    check=False,
                )
                raw = proc.stdout
                sep = b"\r\n\r\n" if b"\r\n\r\n" in raw else b"\n\n"
                head_bytes, _, body_bytes = raw.partition(sep)
                status_code = 200
                headers_out: list[tuple[str, str]] = []
                for line in head_bytes.decode("latin1").splitlines():
                    if ":" not in line:
                        continue
                    k, v = line.split(":", 1)
                    k_strip, v_strip = k.strip(), v.strip()
                    if k_strip.lower() == "status":
                        status_code = int(v_strip.split()[0])
                    else:
                        headers_out.append((k_strip, v_strip))
                self.send_response(status_code)
                for k_out, v_out in headers_out:
                    self.send_header(k_out, v_out)
                self.send_header("Content-Length", str(len(body_bytes)))
                self.end_headers()
                self.wfile.write(body_bytes)

            def do_GET(self) -> None:  # noqa: N802
                self._handle("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._handle("POST")

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.hostport = f"127.0.0.1:{self.port}"
        self.base_url = f"http://{self.hostport}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def clean_git_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_hive_root = tmp_path / "hive_root"
    (fake_hive_root / "platform").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "HIVE_ROOT", str(fake_hive_root))
    monkeypatch.setattr(settings, "GITHUB_TOKEN", "")
    monkeypatch.setattr(settings, "GITHUB_HOSTS", "github.com")
    monkeypatch.setattr(settings, "FORGEJO_TOKEN", "")
    monkeypatch.setattr(settings, "FORGEJO_TOKEN_FILE", "")
    monkeypatch.setattr(settings, "FORGEJO_USERNAME", "")
    monkeypatch.setattr(settings, "FORGEJO_HOSTS", "git.example.com")
    monkeypatch.setattr(settings, "GIT_HOST_TOKENS", "")
    monkeypatch.setattr(settings, "RELEASE_TAG_PATTERNS", "")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    return fake_hive_root


@pytest.fixture
def private_forgejo_http(clean_git_settings: Path, tmp_path: Path):
    backend = _git_http_backend_path()
    project_root = tmp_path / "git_srv_root"
    bare_repo = project_root / "team" / "general-agent.git"
    bare_repo.parent.mkdir(parents=True, exist_ok=True)
    _git(["init", "--bare", str(bare_repo)], cwd=tmp_path)
    _git(["--git-dir", str(bare_repo), "config", "http.uploadpack", "true"], cwd=tmp_path)

    work = tmp_path / "seed_work"
    work.mkdir()
    _git(["init"], cwd=work)
    _git(["checkout", "-b", "develop-1219"], cwd=work)
    _git(["remote", "add", "origin", str(bare_repo)], cwd=work)

    (work / "modules/02-batch-run/openclaw-task").mkdir(parents=True, exist_ok=True)
    (work / "modules/02-batch-run/openclaw-task/harness_automation.py").write_text(
        "BATCH_TAG = 'release-20261217'\n", encoding="utf-8"
    )
    (work / "modules/03-trajectory-qa/qc_scripts").mkdir(parents=True, exist_ok=True)
    (work / "modules/03-trajectory-qa/qc_scripts/rule_filter_v4_dsh_general.py").write_text(
        "QC_TAG = 'release-20261217'\n", encoding="utf-8"
    )
    _git(["add", "."], cwd=work)
    _git(["commit", "-m", "release: 20261217"], cwd=work)
    commit_sha = _git(["rev-parse", "HEAD"], cwd=work)
    _git(["push", "origin", "develop-1219"], cwd=work)
    _git(["tag", "-a", "release-20261217", "-m", "SIT release 20261217"], cwd=work)
    _git(["push", "origin", "refs/tags/release-20261217"], cwd=work)

    token = "fg_ro_secret_token_9876543210abcdef"
    expected_token_as_user = "Basic " + base64.b64encode(f"{token}:".encode("utf-8")).decode("ascii")
    expected_named_user = "Basic " + base64.b64encode(f"team-hub-deploy-ro:{token}".encode("utf-8")).decode("ascii")

    srv = _AuthGitHTTPServer(
        project_root=project_root,
        expected_auth_headers={expected_token_as_user, expected_named_user},
        backend_path=backend,
    )
    other_srv = _AuthGitHTTPServer(
        project_root=project_root,
        expected_auth_headers={expected_token_as_user},
        backend_path=backend,
    )
    try:
        yield {
            "srv": srv,
            "other_srv": other_srv,
            "repo_url": f"{srv.base_url}/team/general-agent.git",
            "other_repo_url": f"{other_srv.base_url}/team/general-agent.git",
            "commit_sha": commit_sha,
            "token": token,
            "expected_b64": base64.b64encode(f"{token}:".encode("utf-8")).decode("ascii"),
            "tmp_path": tmp_path,
        }
    finally:
        srv.close()
        other_srv.close()


class TestHostScopedAuthResolution:
    def test_forgejo_and_github_tokens_strictly_isolated_by_host(self, clean_git_settings, monkeypatch):
        fg_tok = "fg_pat_" + "a" * 32
        gh_tok = "ghp_" + "b" * 36
        monkeypatch.setattr(settings, "FORGEJO_TOKEN", fg_tok)
        monkeypatch.setattr(settings, "GITHUB_TOKEN", gh_tok)

        fg_auth = crs._resolve_git_auth_parts("https://git.example.com/team/general-agent.git")
        assert fg_auth == ("https://git.example.com", fg_tok, "", fg_tok)

        gh_auth = crs._resolve_git_auth_parts("https://github.com/zhengnianzu/openclaw-task.git")
        assert gh_auth == ("https://github.com", "x-access-token", gh_tok, gh_tok)

        # 严禁向未授权第三方域名或非加密非回环 http 注入任意 Token
        assert crs._resolve_git_auth_parts("https://evil.example.com/team/repo.git") is None
        assert crs._resolve_git_auth_parts("http://git.example.com/team/general-agent.git") is None
        assert crs._resolve_git_auth_parts("http://github.com/zhengnianzu/openclaw-task.git") is None

        # _git_url 兼容函数也遵守主机隔离
        assert gh_tok not in crs._git_url({"repo_url": "https://git.example.com/team/general-agent.git"})
        assert fg_tok not in crs._git_url({"repo_url": "https://github.com/zhengnianzu/openclaw-task.git"})

    def test_forgejo_token_file_and_username_and_git_host_tokens_priority(self, clean_git_settings, tmp_path, monkeypatch):
        tok_file = tmp_path / "forgejo-ro.token"
        tok_file.write_text("# comment\nfg_file_token_1234567890\n", encoding="utf-8")
        os.chmod(tok_file, 0o600)
        monkeypatch.setattr(settings, "FORGEJO_TOKEN_FILE", str(tok_file))
        monkeypatch.setattr(settings, "FORGEJO_USERNAME", "team-hub-deploy-ro")

        auth = crs._resolve_git_auth_parts("https://git.example.com/team/general-agent.git")
        assert auth == ("https://git.example.com", "team-hub-deploy-ro", "fg_file_token_1234567890", "fg_file_token_1234567890")

        # GIT_HOST_TOKENS 优先级高于 FORGEJO_TOKEN / FORGEJO_TOKEN_FILE
        monkeypatch.setattr(
            settings,
            "GIT_HOST_TOKENS",
            '{"git.example.com": "ro_user:override_tok_999999", "gitlab.internal": "glpat_1111111111"}',
        )
        auth2 = crs._resolve_git_auth_parts("https://git.example.com/team/general-agent.git")
        assert auth2 == ("https://git.example.com", "ro_user", "override_tok_999999", "override_tok_999999")
        auth3 = crs._resolve_git_auth_parts("https://gitlab.internal/org/repo.git")
        assert auth3 == ("https://gitlab.internal", "glpat_1111111111", "", "glpat_1111111111")

    def test_git_net_env_preserves_home_and_appends_git_config_count(self, clean_git_settings, monkeypatch):
        monkeypatch.setenv("HOME", "/home/qcdeploy")
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "qcdeploy")
        monkeypatch.setattr(settings, "FORGEJO_TOKEN", "fg_env_token_000011112222")

        env, injected = crs._git_net_env("https://git.example.com/team/general-agent.git")
        assert injected is True
        assert env["HOME"] == "/home/qcdeploy"
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert env["GIT_CONFIG_COUNT"] == "2"
        assert env["GIT_CONFIG_KEY_0"] == "user.name"
        assert env["GIT_CONFIG_KEY_1"] == "http.https://git.example.com/.extraHeader"
        assert env["GIT_CONFIG_VALUE_1"].startswith("Authorization: Basic ")

    def test_safe_redacts_tokens_base64_urls_and_auth_headers(self, clean_git_settings, tmp_path, monkeypatch):
        fg_tok = "fg_secret_alpha_1234567890"
        gh_tok = "ghp_secret_beta_0987654321"
        host_tok = "custom_secret_gamma_555666"
        monkeypatch.setattr(settings, "FORGEJO_TOKEN", fg_tok)
        monkeypatch.setattr(settings, "GITHUB_TOKEN", gh_tok)
        monkeypatch.setattr(settings, "GIT_HOST_TOKENS", f"git.corp.local=bot:{host_tok}")

        fg_b64 = base64.b64encode(f"{fg_tok}:".encode("utf-8")).decode("ascii")
        gh_b64 = base64.b64encode(f"x-access-token:{gh_tok}".encode("utf-8")).decode("ascii")
        raw = (
            f"err1={fg_tok} err2={gh_tok} err3={host_tok} "
            f"hdr1=Authorization: Basic {fg_b64} hdr2=Authorization: Bearer {gh_b64} "
            f"url=https://someone:plain_pass_xyz@git.example.com/team/general-agent.git"
        )
        safe = crs._safe(raw, limit=1000)
        for leak in (fg_tok, gh_tok, host_tok, fg_b64, gh_b64, "plain_pass_xyz"):
            assert leak not in safe
        assert "git.example.com/team/general-agent.git" in safe


class TestPrivateSmartHttpEndToEnd:
    @pytest.fixture
    def api_client(self, private_forgejo_http, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        db_file = tmp_path / "test_git_auth.db"
        monkeypatch.setattr(settings, "DB_PATH", str(db_file))
        init_db()
        app = FastAPI()
        app.include_router(code_repos.router)
        app.include_router(chains.router)
        whoami = {"username": "tester", "role": "admin"}
        app.dependency_overrides[get_current_user] = lambda: whoami
        app.dependency_overrides[require_operator] = lambda: whoami
        return TestClient(app)

    def test_validate_release_tag_both_endpoints_succeed_with_forgejo_token(
        self, api_client, private_forgejo_http, monkeypatch
    ):
        srv = private_forgejo_http["srv"]
        repo_url = private_forgejo_http["repo_url"]
        commit_sha = private_forgejo_http["commit_sha"]

        monkeypatch.setattr(settings, "FORGEJO_HOSTS", srv.hostport)
        monkeypatch.setattr(settings, "FORGEJO_TOKEN", private_forgejo_http["token"])

        # 1) 配置模板页 / QC / PipelineSandbox 代理路径
        r_tpl = api_client.post("/api/code-repos/validate-release-tag", json={
            "repo_url": repo_url,
            "release_tag": "release-20261217",
            "subdir": "modules/03-trajectory-qa/qc_scripts",
            "require_release_tag": True,
        })
        assert r_tpl.status_code == 200, r_tpl.text
        body1 = r_tpl.json()
        assert body1["allowed"] is True
        assert body1["tag"] == "release-20261217"
        assert body1["commit"] == commit_sha
        assert body1["is_annotated"] is True

        # 2) 原生链式 / Pipeline 节点校验路径
        r_chain = api_client.post("/api/chains/validate-release-tag", json={
            "repo_url": repo_url,
            "release_tag": "release-20261217",
            "subdir": "modules/02-batch-run/openclaw-task",
            "require_release_tag": True,
        })
        assert r_chain.status_code == 200, r_chain.text
        body2 = r_chain.json()
        assert body2["allowed"] is True
        assert body2["commit"] == commit_sha

        # 3) 反向校验：不存在的 Tag 与非法 Tag 名返回 400（而非鉴权错）
        r_missing = api_client.post("/api/code-repos/validate-release-tag", json={
            "repo_url": repo_url,
            "release_tag": "release-99999999",
            "require_release_tag": True,
        })
        assert r_missing.status_code == 400
        assert "不存在" in r_missing.json()["detail"]

        r_invalid = api_client.post("/api/code-repos/validate-release-tag", json={
            "repo_url": repo_url,
            "ref": "develop-1219",
            "require_release_tag": True,
        })
        assert r_invalid.status_code == 400
        assert "命名规范" in r_invalid.json()["detail"]

    def test_dual_code_sources_runtime_pull_uses_auth_and_writes_zero_token_to_git_config(
        self, private_forgejo_http, monkeypatch
    ):
        srv = private_forgejo_http["srv"]
        repo_url = private_forgejo_http["repo_url"]
        token = private_forgejo_http["token"]
        commit_sha = private_forgejo_http["commit_sha"]

        monkeypatch.setattr(settings, "FORGEJO_HOSTS", srv.hostport)
        monkeypatch.setattr(settings, "FORGEJO_TOKEN", token)
        monkeypatch.setattr(settings, "FORGEJO_USERNAME", "team-hub-deploy-ro")

        dual = asyncio.run(crs.ensure_dual_code_sources_ready(
            batch_source={
                "source_type": "git",
                "repo_url": repo_url,
                "release_tag": "release-20261217",
                "subdir": "modules/02-batch-run/openclaw-task",
                "require_release_tag": True,
            },
            verifier_source={
                "source_type": "git",
                "repo_url": repo_url,
                "release_tag": "release-20261217",
                "subdir": "modules/03-trajectory-qa/qc_scripts",
                "require_release_tag": True,
            },
        ))
        assert dual["batch"]["commit"] == commit_sha
        assert dual["verifier"]["commit"] == commit_sha

        # 确认两个 tar 内容正确且隔离
        with tarfile.open(dual["batch"]["tar_path"], "r") as tf:
            assert any(m.endswith("harness_automation.py") for m in tf.getnames())
        with tarfile.open(dual["verifier"]["tar_path"], "r") as tf:
            assert any(m.endswith("rule_filter_v4_dsh_general.py") for m in tf.getnames())

        # 核心安全断言：两个工作副本的 .git/config 绝不含明文 Token 或 Authorization 头
        for item in (dual["batch"], dual["verifier"]):
            git_cfg = (Path(item["src_path"]) / ".git" / "config").read_text(encoding="utf-8")
            assert token not in git_cfg
            assert "extraHeader" not in git_cfg
            assert "Authorization" not in git_cfg
            assert repo_url in git_cfg

    def test_missing_or_invalid_token_fails_fast_without_leaking_secret(
        self, api_client, private_forgejo_http, monkeypatch
    ):
        srv = private_forgejo_http["srv"]
        other_srv = private_forgejo_http["other_srv"]
        repo_url = private_forgejo_http["repo_url"]
        other_repo_url = private_forgejo_http["other_repo_url"]

        # 1) 无任何凭据：仅发起 1 次探测即快速失败（不白跑 3 次重试），提示缺少鉴权凭据
        srv.requests.clear()
        r_no_auth = api_client.post("/api/code-repos/validate-release-tag", json={
            "repo_url": repo_url,
            "release_tag": "release-20261217",
            "require_release_tag": True,
        })
        assert r_no_auth.status_code == 500
        detail_no_auth = r_no_auth.json()["detail"]
        assert "缺少鉴权凭据" in detail_no_auth
        assert "FORGEJO_TOKEN" in detail_no_auth
        assert "已重试 3 次" not in detail_no_auth
        assert len(srv.requests) == 1

        # 2) 配置了错误 Token：快速失败、提示鉴权未通过、报错零泄露 Token 及 Base64
        bad_tok = "fg_wrong_secret_value_abcdef123456"
        bad_b64 = base64.b64encode(f"{bad_tok}:".encode("utf-8")).decode("ascii")
        monkeypatch.setattr(settings, "FORGEJO_HOSTS", srv.hostport)
        monkeypatch.setattr(settings, "FORGEJO_TOKEN", bad_tok)
        srv.requests.clear()
        r_bad_auth = api_client.post("/api/code-repos/validate-release-tag", json={
            "repo_url": repo_url,
            "release_tag": "release-20261217",
            "require_release_tag": True,
        })
        assert r_bad_auth.status_code == 500
        detail_bad = r_bad_auth.json()["detail"]
        assert "鉴权未通过" in detail_bad
        assert bad_tok not in detail_bad
        assert bad_b64 not in detail_bad
        assert len(srv.requests) == 1

        # 3) 主机隔离验证：配置仅针对 srv.hostport 的合法 Token，访问 other_srv 时绝不携带该 Header
        monkeypatch.setattr(settings, "FORGEJO_HOSTS", srv.hostport)
        monkeypatch.setattr(settings, "FORGEJO_TOKEN", private_forgejo_http["token"])
        other_srv.requests.clear()
        r_other = api_client.post("/api/code-repos/validate-release-tag", json={
            "repo_url": other_repo_url,
            "release_tag": "release-20261217",
            "require_release_tag": True,
        })
        assert r_other.status_code == 500
        assert len(other_srv.requests) == 1
        assert other_srv.requests[0]["has_auth"] is False

    def test_checkout_passes_auth_env_and_skips_lfs_smudge_by_default(
        self, clean_git_settings, monkeypatch, tmp_path: Path
    ):
        """回归验证：_fetch_and_checkout 检出阶段传入主机隔离 env 且默认 GIT_LFS_SKIP_SMUDGE=1。"""
        fg_tok = "fg_lfs_checkout_token_1234567890"
        monkeypatch.setattr(settings, "FORGEJO_HOSTS", "git.example.com")
        monkeypatch.setattr(settings, "FORGEJO_TOKEN", fg_tok)
        monkeypatch.setattr(settings, "FORGEJO_USERNAME", "team-hub-deploy-ro")
        monkeypatch.delenv("GIT_LFS_SKIP_SMUDGE", raising=False)

        captured_envs: list[dict[str, str]] = []

        async def fake_git_net(args, *, cwd=None, timeout=0, what="", repo_url=""):
            return 0, "", ""

        async def fake_run(cmd, *, cwd=None, timeout=0, what="", env=None):
            captured_envs.append(dict(env or {}))
            return 0, "", ""

        monkeypatch.setattr(crs, "_git_net", fake_git_net)
        monkeypatch.setattr(crs, "_run", fake_run)

        ref_info = {
            "ref_kind": "tag",
            "full_ref": "refs/tags/release-20261217",
            "commit": "ef88dde431e24f4c147b0fe4e0f32b3a84100ea0",
        }
        url = "https://git.example.com/team/general-agent.git"
        asyncio.run(crs._fetch_and_checkout(str(tmp_path), url, ref_info))

        assert len(captured_envs) == 1
        env1 = captured_envs[0]
        assert env1.get("GIT_TERMINAL_PROMPT") == "0"
        assert env1.get("GIT_LFS_SKIP_SMUDGE") == "1"
        assert env1.get("GIT_CONFIG_COUNT") == "1"
        assert env1.get("GIT_CONFIG_KEY_0") == "http.https://git.example.com/.extraHeader"
        expected_b64 = base64.b64encode(f"team-hub-deploy-ro:{fg_tok}".encode("utf-8")).decode("ascii")
        assert env1.get("GIT_CONFIG_VALUE_0") == f"Authorization: Basic {expected_b64}"

        # 若外部显式指定 GIT_LFS_SKIP_SMUDGE=0，应尊重覆盖且仍携带主机隔离鉴权头
        monkeypatch.setenv("GIT_LFS_SKIP_SMUDGE", "0")
        captured_envs.clear()
        asyncio.run(crs._fetch_and_checkout(str(tmp_path), url, ref_info))
        assert len(captured_envs) == 1
        assert captured_envs[0].get("GIT_LFS_SKIP_SMUDGE") == "0"
        assert captured_envs[0].get("GIT_CONFIG_KEY_0") == "http.https://git.example.com/.extraHeader"

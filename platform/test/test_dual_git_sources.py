# -*- coding: utf-8 -*-
"""TEAM-246 离线单测：批跑与 Verifier 独立 Git 双源拉取、Tag 解析与 release-tag 准入校验。

完全离线，使用本地 `git init --bare` 裸仓（含分支、lightweight/annotated tag、
双子目录、独立第二仓）及真实 bash 解压验证：
  1. resolve_remote_head / resolve_remote_ref：兼容 branch、lightweight tag、
     annotated tag (^{} 解引用) 与完整 40 位 commit SHA；
  2. validate_release_tag_admission / check_release_tag_admission：SIT 认证
     release-tag 命名白名单 + 远端 refs/tags/ 存在性校验，拦截分支/SHA/非发布 tag；
  3. ensure_dual_code_sources_ready：同仓双子目录与独立双仓 URL 拉取打包及目录隔离；
  4. hive.py 沙箱挂载加载器：双源隔离目录解压（真实 bash 实测）、BATCH_CODE_DIR /
     VERIFIER_CODE_DIR 环境变量暴露，以及旧单源模式 100% 向后兼容；
  5. code_repos API 端点与 InstanceCreate 模型校验。

运行：
  cd modules/02-batch-run/openclaw-hive/platform && pytest test/test_dual_git_sources.py -v
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HIVE_ROOT = os.path.dirname(PLATFORM_DIR)
if PLATFORM_DIR not in sys.path:
    sys.path.insert(0, PLATFORM_DIR)

from api.core.config import settings  # noqa: E402
from api.core.database import init_db  # noqa: E402
from api.core.security import get_current_user, require_operator  # noqa: E402
from api.models.code_repo import CodeRepoCreate, GitCodeSourceSpec  # noqa: E402
from api.models.instance import InstanceCreate  # noqa: E402
from api.routers import code_repos  # noqa: E402
from api.services import code_repo_sync as crs  # noqa: E402


# ---------------------------------------------------------------------------
# 工具：本地裸 Git 仓构造器
# ---------------------------------------------------------------------------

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


def _write_files(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


@pytest.fixture
def bare_git_repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """构建两个本地裸仓，并将 HIVE_ROOT 隔离到 tmp_path 避免污染真实目录。"""
    fake_hive_root = tmp_path / "hive_root"
    (fake_hive_root / "platform").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "HIVE_ROOT", str(fake_hive_root))
    monkeypatch.setattr(settings, "GITHUB_TOKEN", "")
    monkeypatch.setattr(settings, "RELEASE_TAG_PATTERNS", "")

    # ---- 1. Monorepo（模拟 general-agent：同仓双子目录）----
    mono_bare = tmp_path / "general-agent.git"
    mono_work = tmp_path / "mono_work"
    _git(["init", "--bare", str(mono_bare)], cwd=tmp_path)
    mono_work.mkdir()
    _git(["init"], cwd=mono_work)
    _git(["checkout", "-b", "main"], cwd=mono_work)
    _git(["remote", "add", "origin", str(mono_bare)], cwd=mono_work)

    _write_files(mono_work, {
        "modules/02-batch-run/openclaw-task/harness_automation.py": "VERSION = 'v1'\n",
        "modules/02-batch-run/openclaw-task/src/runner.py": "def run(): return 'v1'\n",
        "modules/02-batch-run/openclaw-task/.hidden-marker": "batch-v1\n",
        "modules/03-trajectory-qa/qc_scripts/rule_qc.py": "QC_VERSION = 'v1'\n",
        "README.md": "monorepo root v1\n",
    })
    _git(["add", "."], cwd=mono_work)
    _git(["commit", "-m", "feat: initial v1 batch and verifier"], cwd=mono_work)
    c1 = _git(["rev-parse", "HEAD"], cwd=mono_work)
    _git(["push", "origin", "main"], cwd=mono_work)
    # 轻量 tag 指向 C1
    _git(["tag", "release-20261219-light", c1], cwd=mono_work)
    _git(["push", "origin", "refs/tags/release-20261219-light"], cwd=mono_work)

    # develop-1219 分支上再推进一个 commit C2，并打 annotated tag
    _git(["checkout", "-b", "develop-1219"], cwd=mono_work)
    _write_files(mono_work, {
        "modules/02-batch-run/openclaw-task/harness_automation.py": "VERSION = 'v2-dev1219'\n",
        "modules/03-trajectory-qa/qc_scripts/rule_qc.py": "QC_VERSION = 'v2-sit-passed'\n",
        "modules/03-trajectory-qa/qc_scripts/model_qc.py": "MODEL_QC = True\n",
    })
    _git(["add", "."], cwd=mono_work)
    _git(["commit", "-m", "feat: update batch and verifier for sit"], cwd=mono_work)
    c2 = _git(["rev-parse", "HEAD"], cwd=mono_work)
    _git(["push", "origin", "develop-1219"], cwd=mono_work)

    # annotated release-tag（tag object sha != commit sha）
    _git(["tag", "-a", "release-20261220", "-m", "SIT passed release-20261220"], cwd=mono_work)
    ann_obj_sha = _git(["rev-parse", "refs/tags/release-20261220"], cwd=mono_work)
    assert ann_obj_sha != c2
    _git(["push", "origin", "refs/tags/release-20261220"], cwd=mono_work)

    # semver annotated tag
    _git(["tag", "-a", "v1.2.3", "-m", "semver release"], cwd=mono_work)
    _git(["push", "origin", "refs/tags/v1.2.3"], cwd=mono_work)

    # 非 release 规范 tag（存在于远端 refs/tags/，但应被白名单拦截）
    _git(["tag", "dev-wip-1", c2], cwd=mono_work)
    _git(["push", "origin", "refs/tags/dev-wip-1"], cwd=mono_work)

    # 同名分支伪装成 release-tag（仅存在 refs/heads/，不存在 refs/tags/）
    _git(["checkout", "-b", "release-fake-branch"], cwd=mono_work)
    _git(["push", "origin", "release-fake-branch"], cwd=mono_work)

    # ---- 2. 独立 Verifier 仓（模拟不同 Repo URL）----
    ver_bare = tmp_path / "verifier-agent.git"
    ver_work = tmp_path / "ver_work"
    _git(["init", "--bare", str(ver_bare)], cwd=tmp_path)
    ver_work.mkdir()
    _git(["init"], cwd=ver_work)
    _git(["checkout", "-b", "main"], cwd=ver_work)
    _git(["remote", "add", "origin", str(ver_bare)], cwd=ver_work)

    _write_files(ver_work, {
        "verifier_main.py": "STANDALONE_VERIFIER = '20261220'\n",
        "rules/check.py": "def check(): return True\n",
    })
    _git(["add", "."], cwd=ver_work)
    _git(["commit", "-m", "feat: standalone verifier release"], cwd=ver_work)
    ver_c1 = _git(["rev-parse", "HEAD"], cwd=ver_work)
    _git(["push", "origin", "main"], cwd=ver_work)
    _git(["tag", "-a", "release-verifier-20261220", "-m", "Verifier SIT passed"], cwd=ver_work)
    _git(["push", "origin", "refs/tags/release-verifier-20261220"], cwd=ver_work)

    return {
        "mono_url": str(mono_bare),
        "mono_c1": c1,
        "mono_c2": c2,
        "mono_ann_obj": ann_obj_sha,
        "verifier_url": str(ver_bare),
        "verifier_c1": ver_c1,
        "tmp_path": tmp_path,
    }


def _load_hive_module():
    """带轻量桩加载 hive.py（不依赖 aiofiles / omegaconf / execution_client）。"""
    class _StubRequest:
        def __init__(self, **kw):
            self.__dict__.update(kw)

        def to_dict(self):
            return dict(self.__dict__)

    class _StubErrorCode:
        SUCCESS = (0,)

    def _ensure_stub(name: str, **attrs):
        if name in sys.modules:
            return sys.modules[name]
        mod = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(mod, k, v)
        sys.modules[name] = mod
        return mod

    _ensure_stub("aiofiles", open=open)
    if "omegaconf" not in sys.modules:
        import yaml

        class _DictConfig(dict):
            def __getattr__(self, item):
                try:
                    val = self[item]
                except KeyError as exc:
                    raise AttributeError(item) from exc
                if isinstance(val, dict) and not isinstance(val, _DictConfig):
                    val = _DictConfig(val)
                    self[item] = val
                return val

        class _StubOmegaConf:
            @staticmethod
            def load(path):
                with open(path, "r", encoding="utf-8") as f:
                    data = yaml.safe_load(f) or {}
                return _DictConfig(data)

            @staticmethod
            def create(obj=None):
                return _DictConfig(obj or {})

            @staticmethod
            def to_container(obj, resolve=True):
                return dict(obj) if isinstance(obj, dict) else obj

        _ensure_stub("omegaconf", OmegaConf=_StubOmegaConf, DictConfig=_DictConfig)

    _ensure_stub("execution_client")
    _ensure_stub("execution_client.client", __path__=[])
    _ensure_stub(
        "execution_client.client.client",
        ExecutionClient=type("ExecutionClient", (), {}),
        make=lambda *a, **k: None,
    )
    _ensure_stub("execution_client.core", __path__=[])
    _ensure_stub("execution_client.core.error_code", ErrorCode=_StubErrorCode)
    _ensure_stub(
        "execution_client.core.logger",
        init_logger=lambda *a, **k: None,
        get_logger=lambda: logging.getLogger("hive_dual_git_test"),
    )
    _ensure_stub("execution_client.core.utils", generate_random_port=lambda: 30000)
    _ensure_stub("execution_client.models", __path__=[])
    _ensure_stub(
        "execution_client.models.request",
        EnvMakeRequest=_StubRequest,
        ExtendExecCommand=_StubRequest,
        ExtendUploadFile=_StubRequest,
    )
    _ensure_stub("execution_client.models.response", Result=type("Result", (), {}))
    _ensure_stub("env_sdk", __path__=[])
    _ensure_stub("env_sdk.compat", __path__=[])
    _ensure_stub(
        "env_sdk.compat.legacy_adapter",
        build_make_config=lambda _flavor, config=None: SimpleNamespace(env_make=SimpleNamespace()),
    )

    if HIVE_ROOT not in sys.path:
        sys.path.insert(0, HIVE_ROOT)
    spec = importlib.util.spec_from_file_location("hive_dual_test_mod", os.path.join(HIVE_ROOT, "hive.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hive_dual_test_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. resolve_remote_head & Git Ref/Tag 解析测试
# ---------------------------------------------------------------------------

class TestResolveRemoteHeadAndRefs:
    def test_resolve_branch_short_and_qualified(self, bare_git_repos):
        url = bare_git_repos["mono_url"]
        c2 = bare_git_repos["mono_c2"]

        sha_short = asyncio.run(crs.resolve_remote_head({
            "source_type": "git", "repo_url": url, "branch": "develop-1219",
        }))
        assert sha_short == c2

        info = asyncio.run(crs.resolve_remote_ref({
            "source_type": "git", "repo_url": url, "ref": "refs/heads/develop-1219",
        }))
        assert info["commit"] == c2
        assert info["ref_kind"] == "branch"
        assert info["full_ref"] == "refs/heads/develop-1219"

    def test_resolve_lightweight_tag(self, bare_git_repos):
        url = bare_git_repos["mono_url"]
        c1 = bare_git_repos["mono_c1"]

        info = asyncio.run(crs.resolve_remote_ref({
            "source_type": "git", "repo_url": url, "ref": "release-20261219-light",
        }))
        assert info["commit"] == c1
        assert info["ref_kind"] == "tag"
        assert info["full_ref"] == "refs/tags/release-20261219-light"
        assert info["is_annotated_tag"] is False

        # 兼容通过旧 branch 字段填写 refs/tags/...
        sha = asyncio.run(crs.resolve_remote_head({
            "source_type": "git", "repo_url": url, "branch": "refs/tags/release-20261219-light",
        }))
        assert sha == c1

    def test_resolve_annotated_tag_peels_commit_sha(self, bare_git_repos):
        """annotated tag 必须解引用 ^{} 拿到真实 commit SHA，而非 tag 对象 SHA。"""
        url = bare_git_repos["mono_url"]
        c2 = bare_git_repos["mono_c2"]
        ann_obj = bare_git_repos["mono_ann_obj"]

        info = asyncio.run(crs.resolve_remote_ref({
            "source_type": "git", "repo_url": url, "release_tag": "release-20261220",
        }))
        assert info["commit"] == c2
        assert info["commit"] != ann_obj
        assert info["tag_object_sha"] == ann_obj
        assert info["is_annotated_tag"] is True
        assert info["full_ref"] == "refs/tags/release-20261220"

        sha = asyncio.run(crs.resolve_remote_head({
            "source_type": "git", "repo_url": url, "branch": "release-20261220",
        }))
        assert sha == c2

    def test_resolve_full_commit_sha_and_checkout(self, bare_git_repos):
        url = bare_git_repos["mono_url"]
        c1 = bare_git_repos["mono_c1"]

        info = asyncio.run(crs.resolve_remote_ref({
            "source_type": "git", "repo_url": url, "ref": c1,
        }))
        assert info["commit"] == c1
        assert info["ref_kind"] == "commit"

        # 真正拉取非 HEAD 的历史 commit C1 并打包验证内容是 v1
        res = asyncio.run(crs.ensure_git_source_ready(
            {
                "repo_url": url,
                "ref": c1,
                "subdir": "modules/02-batch-run/openclaw-task",
            },
            role="batch",
        ))
        assert res["commit"] == c1
        with tarfile.open(res["tar_path"], "r") as tf:
            text = tf.extractfile("openclaw-task/harness_automation.py").read().decode()
        assert "VERSION = 'v1'" in text

    def test_resolve_nonexistent_ref_raises_400(self, bare_git_repos):
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(crs.resolve_remote_head({
                "source_type": "git",
                "repo_url": bare_git_repos["mono_url"],
                "ref": "does-not-exist-xyz",
            }))
        assert exc_info.value.status_code == 400


# ---------------------------------------------------------------------------
# 2. SIT 认证 release-tag 准入校验器（B3）
# ---------------------------------------------------------------------------

class TestReleaseTagAdmission:
    def test_unrestricted_when_not_required(self):
        res = crs.validate_release_tag_admission(
            {"repo_url": "https://git.example.com/team/general-agent.git", "ref": "develop-1219", "require_release_tag": False},
            {"refs/heads/develop-1219": "a" * 40},
        )
        assert res["allowed"] is True
        assert res["enforced"] is False

    def test_annotated_and_lightweight_release_tags_pass(self):
        c1 = "1" * 40
        c2 = "2" * 40
        tag_obj = "9" * 40
        ls_remote_raw = (
            f"{c1}\trefs/tags/release-20261219-light\n"
            f"{tag_obj}\trefs/tags/release-20261220\n"
            f"{c2}\trefs/tags/release-20261220^{{}}\n"
            f"{c2}\trefs/tags/v1.2.3\n"
        )
        # 1) annotated tag 解引用
        res_ann = crs.validate_release_tag_admission(
            {"repo_url": "https://git.example.com/team/general-agent.git", "release_tag": "release-20261220", "require_release_tag": True},
            ls_remote_raw,
        )
        assert res_ann["allowed"] is True
        assert res_ann["enforced"] is True
        assert res_ann["commit"] == c2
        assert res_ann["tag_object_sha"] == tag_obj
        assert res_ann["is_annotated"] is True

        # 2) lightweight tag + refs/tags/ 前缀
        res_light = crs.validate_release_tag_admission(
            {"repo_url": "https://git.example.com/team/general-agent.git", "ref": "refs/tags/release-20261219-light", "require_release_tag": True},
            ls_remote_raw,
        )
        assert res_light["allowed"] is True
        assert res_light["commit"] == c1
        assert res_light["is_annotated"] is False

        # 3) semver v* tag
        res_v = crs.validate_release_tag_admission(
            {"repo_url": "https://git.example.com/team/general-agent.git", "ref": "v1.2.3", "require_release_tag": True},
            ls_remote_raw,
        )
        assert res_v["allowed"] is True
        assert res_v["tag"] == "v1.2.3"

    def test_rejects_branch_sha_non_release_and_missing_tags(self):
        remote_refs = {
            "refs/heads/develop-1219": "a" * 40,
            "refs/heads/release-fake-branch": "b" * 40,
            "refs/tags/dev-wip-1": "c" * 40,
            "refs/tags/release-20261220": "d" * 40,
        }
        # 分支名不符合命名规范
        with pytest.raises(crs.ReleaseTagAdmissionError) as e1:
            crs.validate_release_tag_admission(
                {"repo_url": "repo", "ref": "develop-1219", "require_release_tag": True},
                remote_refs,
            )
        assert e1.value.code == "RELEASE_TAG_PATTERN_MISMATCH"

        # 显式 refs/heads/ 分支前缀被禁止（即使名字像 release-*）
        with pytest.raises(crs.ReleaseTagAdmissionError) as e2:
            crs.validate_release_tag_admission(
                {"repo_url": "repo", "ref": "refs/heads/release-fake-branch", "require_release_tag": True},
                remote_refs,
            )
        assert e2.value.code == "RELEASE_TAG_BRANCH_FORBIDDEN"

        # 仅存在同名分支、不存在 refs/tags/ 时明确拦截并提示
        with pytest.raises(crs.ReleaseTagAdmissionError) as e3:
            crs.validate_release_tag_admission(
                {"repo_url": "repo", "ref": "release-fake-branch", "require_release_tag": True},
                remote_refs,
            )
        assert e3.value.code == "RELEASE_TAG_ONLY_BRANCH_EXISTS"
        assert "refs/heads/release-fake-branch" in str(e3.value)

        # 裸 40 位 SHA 被禁止
        with pytest.raises(crs.ReleaseTagAdmissionError) as e4:
            crs.validate_release_tag_admission(
                {"repo_url": "repo", "ref": "a" * 40, "require_release_tag": True},
                remote_refs,
            )
        assert e4.value.code == "RELEASE_TAG_SHA_FORBIDDEN"

        # 远端存在的非发布 tag（dev-wip-1）被白名单拦截
        with pytest.raises(crs.ReleaseTagAdmissionError) as e5:
            crs.validate_release_tag_admission(
                {"repo_url": "repo", "ref": "dev-wip-1", "require_release_tag": True},
                remote_refs,
            )
        assert e5.value.code == "RELEASE_TAG_PATTERN_MISMATCH"

        # 符合命名规范但远端不存在的 tag
        with pytest.raises(crs.ReleaseTagAdmissionError) as e6:
            crs.validate_release_tag_admission(
                {"repo_url": "repo", "release_tag": "release-99999999", "require_release_tag": True},
                remote_refs,
            )
        assert e6.value.code == "RELEASE_TAG_NOT_FOUND"

        # 空引用拦截
        with pytest.raises(crs.ReleaseTagAdmissionError) as e7:
            crs.validate_release_tag_admission(
                {"repo_url": "repo", "require_release_tag": True},
                remote_refs,
            )
        assert e7.value.code == "RELEASE_TAG_MISSING"

    def test_custom_allowlist_patterns(self, monkeypatch):
        refs = {"refs/tags/sit-pass-20261220": "e" * 40, "refs/tags/release-20261220": "f" * 40}
        # 节点级白名单覆盖
        res = crs.validate_release_tag_admission(
            {
                "repo_url": "repo",
                "release_tag": "sit-pass-20261220",
                "require_release_tag": True,
                "allowed_tag_patterns": [r"^sit-pass-\d{8}$"],
            },
            refs,
        )
        assert res["allowed"] is True
        assert res["matched_pattern"] == r"^sit-pass-\d{8}$"

        # 全局配置白名单
        monkeypatch.setattr(settings, "RELEASE_TAG_PATTERNS", r"^sit-pass-\d{8}$")
        with pytest.raises(crs.ReleaseTagAdmissionError):
            crs.validate_release_tag_admission(
                {"repo_url": "repo", "release_tag": "release-20261220", "require_release_tag": True},
                refs,
            )

    def test_live_bare_repo_admission(self, bare_git_repos):
        url = bare_git_repos["mono_url"]
        res = asyncio.run(crs.check_release_tag_admission({
            "repo_url": url,
            "release_tag": "release-20261220",
            "require_release_tag": True,
        }))
        assert res["allowed"] is True
        assert res["commit"] == bare_git_repos["mono_c2"]
        assert res["is_annotated"] is True

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(crs.check_release_tag_admission({
                "repo_url": url,
                "ref": "release-fake-branch",
                "require_release_tag": True,
            }))
        assert exc_info.value.status_code == 400
        assert "refs/heads/release-fake-branch" in exc_info.value.detail


# ---------------------------------------------------------------------------
# 3. 双 Git 源拉取打包与目录隔离（同仓双子目录 & 独立双仓 URL）
# ---------------------------------------------------------------------------

class TestDualGitSourcesPullAndIsolation:
    def test_same_monorepo_two_subdirs_and_annotated_tag(self, bare_git_repos):
        url = bare_git_repos["mono_url"]
        dual = asyncio.run(crs.ensure_dual_code_sources_ready(
            batch_source={
                "repo_url": url,
                "ref": "release-20261219-light",
                "subdir": "modules/02-batch-run/openclaw-task",
                "require_release_tag": True,
            },
            verifier_source={
                "repo_url": url,
                "release_tag": "release-20261220",
                "subdir": "modules/03-trajectory-qa/qc_scripts",
                "require_release_tag": True,
            },
        ))
        assert dual["isolated"] is True
        assert dual["batch"]["commit"] == bare_git_repos["mono_c1"]
        assert dual["verifier"]["commit"] == bare_git_repos["mono_c2"]
        assert dual["verifier"]["is_annotated_tag"] is True
        assert dual["batch"]["tar_path"] != dual["verifier"]["tar_path"]
        assert dual["batch_mount_dir"].endswith("/code/batch")
        assert dual["verifier_mount_dir"].endswith("/code/verifier")

        # 检查 batch tar 只含 openclaw-task 子树且不含 .git / qc_scripts
        with tarfile.open(dual["batch"]["tar_path"], "r") as tf:
            names = tf.getnames()
            assert "openclaw-task/harness_automation.py" in names
            assert "openclaw-task/.hidden-marker" in names
            assert not any("qc_scripts" in n or "rule_qc.py" in n or ".git" in n for n in names)
            assert "VERSION = 'v1'" in tf.extractfile("openclaw-task/harness_automation.py").read().decode()

        # 检查 verifier tar 只含 qc_scripts 子树且为 C2 (release-20261220) 版本
        with tarfile.open(dual["verifier"]["tar_path"], "r") as tf:
            names = tf.getnames()
            assert "qc_scripts/rule_qc.py" in names
            assert "qc_scripts/model_qc.py" in names
            assert not any("harness_automation.py" in n or ".git" in n for n in names)
            assert "v2-sit-passed" in tf.extractfile("qc_scripts/rule_qc.py").read().decode()

        # 二次拉取命中缓存（不重复打包）
        dual_cached = asyncio.run(crs.ensure_dual_code_sources_ready(
            batch_source={
                "repo_url": url,
                "ref": "release-20261219-light",
                "subdir": "modules/02-batch-run/openclaw-task",
                "require_release_tag": True,
            },
            verifier_source={
                "repo_url": url,
                "release_tag": "release-20261220",
                "subdir": "modules/03-trajectory-qa/qc_scripts",
                "require_release_tag": True,
            },
        ))
        assert dual_cached["batch"]["already_exists"] is True
        assert dual_cached["verifier"]["already_exists"] is True

    def test_two_independent_repo_urls(self, bare_git_repos):
        dual = asyncio.run(crs.ensure_dual_code_sources_ready(
            batch_source={
                "repo_url": bare_git_repos["mono_url"],
                "ref": "develop-1219",
                "subdir": "modules/02-batch-run/openclaw-task",
            },
            verifier_source={
                "repo_url": bare_git_repos["verifier_url"],
                "release_tag": "release-verifier-20261220",
                "require_release_tag": True,
            },
        ))
        assert dual["batch"]["commit"] == bare_git_repos["mono_c2"]
        assert dual["verifier"]["commit"] == bare_git_repos["verifier_c1"]

        with tarfile.open(dual["batch"]["tar_path"], "r") as tf:
            assert "v2-dev1219" in tf.extractfile("openclaw-task/harness_automation.py").read().decode()
        with tarfile.open(dual["verifier"]["tar_path"], "r") as tf:
            assert "verifier-agent/verifier_main.py" in tf.getnames()
            assert "20261220" in tf.extractfile("verifier-agent/verifier_main.py").read().decode()

    def test_missing_subdir_raises_400(self, bare_git_repos):
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(crs.ensure_git_source_ready(
                {
                    "repo_url": bare_git_repos["mono_url"],
                    "ref": "develop-1219",
                    "subdir": "modules/nonexistent/subdir",
                },
                role="verifier",
            ))
        assert exc_info.value.status_code == 400
        assert "不存在子目录" in exc_info.value.detail

    def test_non_release_verifier_blocked_when_strict(self, bare_git_repos):
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(crs.ensure_dual_code_sources_ready(
                batch_source={
                    "repo_url": bare_git_repos["mono_url"],
                    "ref": "develop-1219",
                    "subdir": "modules/02-batch-run/openclaw-task",
                },
                verifier_source={
                    "repo_url": bare_git_repos["mono_url"],
                    "ref": "dev-wip-1",
                    "subdir": "modules/03-trajectory-qa/qc_scripts",
                    "require_release_tag": True,
                },
            ))
        assert exc_info.value.status_code == 400
        assert "dev-wip-1" in exc_info.value.detail

    def test_overlapping_mount_dirs_rejected(self):
        with pytest.raises(ValueError, match="冲突"):
            crs.validate_isolated_mount_dirs("code/shared", "code/shared")
        with pytest.raises(ValueError, match="包含关系"):
            crs.validate_isolated_mount_dirs("code/batch", "code/batch/verifier")
        with pytest.raises(ValueError, match="包含关系"):
            crs.validate_isolated_mount_dirs("/workspace/code/batch/sub", "/workspace/code/batch")


# ---------------------------------------------------------------------------
# 4. hive.py 沙箱挂载加载器：隔离解压 + 环境变量暴露 + 旧单源兼容
# ---------------------------------------------------------------------------

class _FakeSandboxClient:
    def __init__(self):
        self.uploads: list[tuple[str, str]] = []
        self.commands: list[list[str]] = []

    async def extend(self, args: dict):
        if "upload_path" in args:
            self.uploads.append((args["upload_path"], args["remote_path"]))
        if "command" in args:
            self.commands.append(args["command"])
        return SimpleNamespace(
            code=0,
            data={"exit_code": 0, "stdout": "ok", "stderr": ""},
        )


class TestHiveSandboxDualMountAndCompat:
    def _make_task(self, hive, tmp_path: Path, **task_kwargs):
        yaml_path = tmp_path / "config.yaml"
        yaml_path.write_text(
            "s3:\n  bucket_name: obs://fake\n  endpoint: ''\n  s3_download_script: obsutil\n"
            "sandbox_id_prefix: t246\n",
            encoding="utf-8",
        )
        hive.set_agent_framework("openclaw")
        obs = hive.ObsBucketConfig(traj_save_path="trajs/test246")
        cfg = hive.TaskConfig(
            run_config_file=str(yaml_path),
            task_input_path=str(tmp_path),
            task_output_path=str(tmp_path / "outputs"),
            main_code_tar=task_kwargs.pop("main_code_tar", "uploads/openclaw-task.tar"),
            obs_config=obs,
            **task_kwargs,
        )
        task = hive.OpenClawDistillationTask(cfg)
        client = _FakeSandboxClient()
        task.execution_client = client
        return task, client

    def test_legacy_single_source_backward_compatible(self, tmp_path: Path):
        """未配置 verifier / 隔离挂载时，上传路径、解压命令和主脚本命令保持 100% 兼容。"""
        hive = _load_hive_module()
        task, client = self._make_task(hive, tmp_path)
        dirs = task._code_dirs("linux")
        assert dirs["isolated"] is False
        assert dirs["batch_dir"] == "/home/ma-user/workspace/openclaw-task"
        assert dirs["verifier_dir"] == ""
        assert dirs["env"] == {}

        asyncio.run(task._upload_and_extract_code("linux"))
        assert client.uploads == [("uploads/openclaw-task.tar", "/home/ma-user/workspace/openclaw-task.tar")]
        assert len(client.commands) == 1
        assert client.commands[0] == ["/bin/bash", "-c", "cd /home/ma-user/workspace && tar -xf openclaw-task.tar"]

        cfg_json = tmp_path / "case1.json"
        cfg_json.write_text(json.dumps({"queries": [{"text": "hi"}]}), encoding="utf-8")
        client.commands.clear()
        asyncio.run(task._run_main_script(str(cfg_json), 0))
        bash_cmd = client.commands[0][2]
        assert "BATCH_CODE_DIR" not in bash_cmd
        assert "VERIFIER_CODE_DIR" not in bash_cmd
        assert "cd /home/ma-user/workspace && mkdir -p /home/ma-user/workspace/workdir && cd openclaw-task &&" in bash_cmd

    def test_dual_source_real_bash_extract_isolation_and_env_vars(self, bare_git_repos, tmp_path: Path):
        """端到端实测：从裸仓打包双 tar -> 在真实 bash 中按 hive.py 脚本解压 -> 校验隔离目录与 env 注入。"""
        hive = _load_hive_module()
        dual = asyncio.run(crs.ensure_dual_code_sources_ready(
            batch_source={
                "repo_url": bare_git_repos["mono_url"],
                "ref": "release-20261219-light",
                "subdir": "modules/02-batch-run/openclaw-task",
                "require_release_tag": True,
            },
            verifier_source={
                "repo_url": bare_git_repos["mono_url"],
                "release_tag": "release-20261220",
                "subdir": "modules/03-trajectory-qa/qc_scripts",
                "require_release_tag": True,
            },
        ))

        sandbox_ws = tmp_path / "sandbox_ws"
        sandbox_ws.mkdir()
        task, client = self._make_task(
            hive,
            tmp_path,
            main_code_tar=dual["batch"]["tar_path"],
            verifier_code_tar=dual["verifier"]["tar_path"],
            batch_code_mount_dir="code/batch",
            verifier_code_mount_dir="code/verifier",
        )
        task.config.sandbox_config.workspace = str(sandbox_ws)
        task.config.sandbox_config.result_workdir = str(sandbox_ws / "workdir")

        dirs = task._code_dirs("linux")
        assert dirs["isolated"] is True
        assert dirs["batch_dir"] == str(sandbox_ws / "code/batch")
        assert dirs["verifier_dir"] == str(sandbox_ws / "code/verifier")
        assert dirs["env"] == {
            "BATCH_CODE_DIR": str(sandbox_ws / "code/batch"),
            "VERIFIER_CODE_DIR": str(sandbox_ws / "code/verifier"),
        }

        asyncio.run(task._upload_and_extract_code("linux"))
        assert len(client.uploads) == 2
        assert client.uploads[0][1] == str(sandbox_ws / "batch_code.tar")
        assert client.uploads[1][1] == str(sandbox_ws / "verifier_code.tar")

        # 真实模拟沙箱文件落盘 + 执行 hive.py 生成的 bash 解压脚本
        for local_src, remote_dst in client.uploads:
            shutil.copy2(local_src, remote_dst)
        for cmd in client.commands:
            subprocess.run(cmd, check=True)

        batch_root = sandbox_ws / "code/batch"
        verifier_root = sandbox_ws / "code/verifier"
        # 批跑目录只包含批跑代码（含隐藏文件），不含 Verifier 代码
        assert (batch_root / "harness_automation.py").is_file()
        assert (batch_root / ".hidden-marker").read_text(encoding="utf-8").strip() == "batch-v1"
        assert not (batch_root / "rule_qc.py").exists()
        # Verifier 目录只包含 Verifier 代码，不含批跑代码
        assert (verifier_root / "rule_qc.py").is_file()
        assert (verifier_root / "model_qc.py").is_file()
        assert not (verifier_root / "harness_automation.py").exists()
        # 远端临时 tar 已清理，且兼容软链指向 batch 目录
        assert not (sandbox_ws / "batch_code.tar").exists()
        assert not (sandbox_ws / "verifier_code.tar").exists()
        compat_link = sandbox_ws / Path(dual["batch"]["tar_path"]).stem
        assert compat_link.is_symlink()
        assert compat_link.resolve() == batch_root.resolve()

        # 校验 _run_main_script 暴露 BATCH_CODE_DIR 与 VERIFIER_CODE_DIR 并切到 batch 目录
        cfg_json = tmp_path / "case2.json"
        cfg_json.write_text(json.dumps({"queries": [{"text": "hi"}]}), encoding="utf-8")
        client.commands.clear()
        asyncio.run(task._run_main_script(str(cfg_json), 0))
        run_bash = client.commands[0][2]
        assert f"BATCH_CODE_DIR={sandbox_ws}/code/batch" in run_bash
        assert f"VERIFIER_CODE_DIR={sandbox_ws}/code/verifier" in run_bash
        assert f"cd {sandbox_ws}/code/batch" in run_bash

    def test_custom_absolute_mount_dirs(self, tmp_path: Path):
        hive = _load_hive_module()
        dirs = hive.resolve_sandbox_code_dirs(
            "/home/ma-user/workspace",
            "uploads/openclaw-task.tar",
            verifier_code_tar="uploads/verifier.tar",
            batch_code_mount_dir="/workspace/code/batch",
            verifier_code_mount_dir="/workspace/code/verifier",
        )
        assert dirs["batch_dir"] == "/workspace/code/batch"
        assert dirs["verifier_dir"] == "/workspace/code/verifier"
        assert dirs["env"]["BATCH_CODE_DIR"] == "/workspace/code/batch"
        assert dirs["env"]["VERIFIER_CODE_DIR"] == "/workspace/code/verifier"

    def test_overlapping_mount_dirs_raise_c001(self, tmp_path: Path):
        hive = _load_hive_module()
        task, _ = self._make_task(
            hive,
            tmp_path,
            verifier_code_tar="uploads/verifier.tar",
            batch_code_mount_dir="code/same",
            verifier_code_mount_dir="code/same",
        )
        with pytest.raises(hive.HiveError) as exc_info:
            asyncio.run(task._upload_and_extract_code("linux"))
        assert exc_info.value.code == "C001"


# ---------------------------------------------------------------------------
# 5. API 端点与 Pydantic 模型契约校验
# ---------------------------------------------------------------------------

class TestApiEndpointsAndModels:
    @pytest.fixture
    def api_client(self, bare_git_repos, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        db_file = tmp_path / "test_platform.db"
        monkeypatch.setattr(settings, "DB_PATH", str(db_file))
        init_db()
        app = FastAPI()
        app.include_router(code_repos.router)
        whoami = {"username": "tester", "role": "admin"}
        app.dependency_overrides[get_current_user] = lambda: whoami
        app.dependency_overrides[require_operator] = lambda: whoami
        return TestClient(app)

    def test_validate_release_tag_endpoint(self, api_client, bare_git_repos):
        url = bare_git_repos["mono_url"]
        ok = api_client.post("/api/code-repos/validate-release-tag", json={
            "repo_url": url,
            "release_tag": "release-20261220",
            "require_release_tag": True,
        })
        assert ok.status_code == 200
        body = ok.json()
        assert body["allowed"] is True
        assert body["commit"] == bare_git_repos["mono_c2"]
        assert body["is_annotated"] is True

        bad = api_client.post("/api/code-repos/validate-release-tag", json={
            "repo_url": url,
            "ref": "develop-1219",
            "require_release_tag": True,
        })
        assert bad.status_code == 400

    def test_code_repo_create_with_release_tag_and_remote_head(self, api_client, bare_git_repos):
        url = bare_git_repos["mono_url"]
        r = api_client.post("/api/code-repos", json={
            "name": "verifier-qc",
            "version": "release-20261220",
            "source_type": "git",
            "repo_url": url,
            "release_tag": "release-20261220",
            "subdir": "modules/03-trajectory-qa/qc_scripts",
            "require_release_tag": True,
        })
        assert r.status_code == 200
        repo = r.json()
        assert repo["branch"] == "refs/tags/release-20261220"

        head = api_client.get(f"/api/code-repos/{repo['id']}/remote-head")
        assert head.status_code == 200
        hdata = head.json()
        assert hdata["supported"] is True
        assert hdata["remote_commit"] == bare_git_repos["mono_c2"]
        assert hdata["ref_kind"] == "tag"
        assert hdata["is_annotated_tag"] is True

        # 创建时若开启 require_release_tag 且填分支名应直接 400
        r_bad = api_client.post("/api/code-repos", json={
            "name": "bad-verifier",
            "version": "dev",
            "source_type": "git",
            "repo_url": url,
            "ref": "develop-1219",
            "require_release_tag": True,
        })
        assert r_bad.status_code == 400

    def test_instance_create_models_accept_dual_and_legacy_payloads(self):
        legacy = InstanceCreate(name="legacy-inst", task_name="t1", code_repo_id=1)
        assert legacy.batch_code_source is None
        assert legacy.verifier_code_source is None

        dual = InstanceCreate(
            name="dual-inst",
            task_name="t2",
            batch_code_source=GitCodeSourceSpec(
                repo_url="https://git.example.com/team/general-agent.git",
                ref="develop-1219",
                subdir="modules/02-batch-run/openclaw-task",
            ),
            verifier_code_source=GitCodeSourceSpec(
                repo_url="https://git.example.com/team/general-agent.git",
                release_tag="release-20261220",
                subdir="modules/03-trajectory-qa/qc_scripts",
                require_release_tag=True,
            ),
        )
        assert dual.batch_code_source.subdir == "modules/02-batch-run/openclaw-task"
        assert dual.verifier_code_source.require_release_tag is True

        with pytest.raises(ValueError, match="路径穿越"):
            GitCodeSourceSpec(repo_url="https://example.com/a.git", subdir="../escape")
        with pytest.raises(ValueError, match="repo_url"):
            GitCodeSourceSpec(source_type="git")
        with pytest.raises(ValueError, match="仓库地址"):
            CodeRepoCreate(name="x", source_type="git")


class TestObsCodeSourceCacheIsolation:
    """TEAM-286 回归：OBS 代码源按 obs_path/version/code_repo_id 隔离缓存键，杜绝跨版本碰撞。"""

    def test_obs_source_cache_key_isolates_distinct_obs_paths_and_versions(self, tmp_path: Path, monkeypatch):
        fake_hive_root = tmp_path / "hive_root"
        (fake_hive_root / "platform").mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(settings, "HIVE_ROOT", str(fake_hive_root))

        repo33 = {
            "id": 33,
            "code_repo_id": 33,
            "source_type": "obs",
            "obs_path": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/code/dsh/261205_vl_env_fallback/openclaw-task",
            "version": "261205_vl_env_fallback",
        }
        repo44 = {
            "id": 44,
            "code_repo_id": 44,
            "source_type": "obs",
            "obs_path": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/code/dsh/student-simulator-trials/261207-f3206af69255d6fd/openclaw-task",
            "version": "261207_student_r10_recovery_f3206af69255d6fd",
        }

        key33 = crs.source_cache_key(repo33, role="batch")
        key44 = crs.source_cache_key(repo44, role="batch")
        assert key33 != key44
        assert "d9999c9563a2" not in key33
        assert "d9999c9563a2" not in key44
        assert key33.startswith("openclaw-task_")
        assert key44.startswith("openclaw-task_")

        # 模板节点仅写 source_type="git" + code_repo_id=44 时，合并 OBS 底层记录应自动识别为 obs 且不撞缓存
        v33 = crs.build_virtual_git_repo({"source_type": "git", "code_repo_id": 33}, role="batch", db_repo=repo33)
        v44 = crs.build_virtual_git_repo({"source_type": "git", "code_repo_id": 44}, role="batch", db_repo=repo44)
        assert v33["source_type"] == "obs"
        assert v44["source_type"] == "obs"
        assert v33["version"] != v44["version"]
        assert crs.repo_tar_path(v33) != crs.repo_tar_path(v44)

        # ensure_git_source_ready 应为 OBS 源返回完整 obs_path / code_repo_id / cache_key 溯源
        seen_versions: list[tuple[str, str]] = []

        async def fake_ensure_obs(virtual_repo: dict, force: bool = False):
            tar_p = Path(crs.repo_tar_path(virtual_repo))
            src_p = Path(crs.content_path(virtual_repo))
            tar_p.parent.mkdir(parents=True, exist_ok=True)
            src_p.mkdir(parents=True, exist_ok=True)
            tar_p.write_bytes(b"fake-tar")
            seen_versions.append((virtual_repo["obs_path"], virtual_repo["version"]))
            return {"tar_path": str(tar_p), "src_path": str(src_p), "already_exists": False, "updated": True}

        monkeypatch.setattr(crs, "_ensure_repo_ready_locked", fake_ensure_obs)
        res33 = asyncio.run(crs.ensure_git_source_ready(repo33, role="batch"))
        res44 = asyncio.run(crs.ensure_git_source_ready(repo44, role="batch"))
        assert res33["tar_path"] != res44["tar_path"]
        assert res33["obs_path"] == repo33["obs_path"]
        assert res44["obs_path"] == repo44["obs_path"]
        assert res33["code_repo_id"] == 33
        assert res44["code_repo_id"] == 44
        assert res33["cache_key"] != res44["cache_key"]
        assert len({v for _, v in seen_versions}) == 2

        # Git 源缓存键仍保持 repo_url + ref + subdir 确定性语义
        git_k1 = crs.source_cache_key({
            "source_type": "git",
            "repo_url": "https://git.example.com/team/general-agent.git",
            "branch": "develop-1219",
            "subdir": "modules/02-batch-run/openclaw-task",
        }, role="batch")
        git_k2 = crs.source_cache_key({
            "source_type": "git",
            "repo_url": "https://git.example.com/team/general-agent.git",
            "release_tag": "release-20261217",
            "subdir": "modules/02-batch-run/openclaw-task",
        }, role="batch")
        assert git_k1 != git_k2
        assert git_k1.startswith("openclaw-task_develop-1219_")
        assert git_k2.startswith("openclaw-task_release-20261217_")

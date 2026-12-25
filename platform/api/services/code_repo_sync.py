# -*- coding: utf-8 -*-
"""代码仓的路径解析与拉取打包（OBS / Git 两种来源的唯一实现）。

抽出本模块之前，「下载到 code/src/{name}/{version} 再 tar 成 openclaw-task.tar」
这件事有两份几乎相同的实现（code_repos.py 的 download_code_repo 与 instances.py
准备阶段的代码仓分支），路径 join 则散落 6 处。加 Git 来源要给 git 仓多插一层
commit 目录，散着改必然漏，所以先在这里收口：

    repo_dirs / repo_tar_path  —— 路径怎么拼，只有这里说得上话
    ensure_repo_ready          —— 拉取 + 打包，router 和 instances 共用
    resolve_remote_head        —— 只读探测远端 HEAD，给「有新版本」提示用

目录规则（两种来源一致，也与 OBS 改动前逐字一致）：
    code/{src,tar}/{name}/{version}/

git 仓的更新方式是**原地 pull**：工作副本长期保留在 src 目录里，同步时
fetch + reset 到远端分支最新，然后重新打包 tar。不按 commit 分目录 ——
历史 sha 的目录没有保留价值，只会让磁盘无限增长。

由此带来的取舍：实例 config.yaml 里的 main_code_tar 路径是固定的，仓库同步后
**新启动的实例会拿到新代码**，而已经在跑的实例因为 tar 已上传进沙箱、不再回读，
不受影响。重复启动同一实例时则会读到新 tar。
"""
from __future__ import annotations

import asyncio
import base64
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import time
from datetime import datetime
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Iterable
from urllib.parse import urlsplit

from fastapi import HTTPException

from ..core.config import settings
from ..core.database import get_connection
from .secrets import mask_secret

TAR_NAME = "openclaw-task.tar"
BATCH_TAR_NAME = "batch-code.tar"
VERIFIER_TAR_NAME = "verifier-code.tar"

DEFAULT_BATCH_MOUNT_DIR = "code/batch"
DEFAULT_VERIFIER_MOUNT_DIR = "code/verifier"

# SIT 认证 release-tag 默认命名规范白名单（B3：dev->main 过完 SIT 后由 CI 打标）
DEFAULT_RELEASE_TAG_PATTERNS: tuple[str, ...] = (
    r"^release-[A-Za-z0-9][A-Za-z0-9._/-]*$",
    r"^v\d+(?:\.\d+)*(?:[-._+][A-Za-z0-9._-]+)?$",
)
_FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")

# 与改动前的超时口径保持一致：OBS/clone 600s，打包 120s。
# PREPARE_TIMEOUT_SECONDS(1800) 的注释正是按「两次 600s 下载 + 120s 打包」算的，
# 改这里要连带复核那个阈值。
FETCH_TIMEOUT = 600
TAR_TIMEOUT = 120

SOURCE_OBS = "obs"
SOURCE_GIT = "git"


class ReleaseTagAdmissionError(ValueError):
    """SIT 认证 release-tag 准入校验失败异常。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "RELEASE_TAG_ADMISSION_FAILED",
        ref: str = "",
        repo_url: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.ref = ref
        self.repo_url = repo_url
        self.reason = message

# Git 网络的健壮性参数。
#
# 实测（2026-11-28）：同一分钟里 `curl` 请求 git 的 /info/refs 只要 0.5s，
# 而 `git ls-remote` 能挂满 60s、`git clone` 卡在 124K 十分钟不动 —— 链路到
# GitHub 有间歇性卡顿。git 默认对「连接建立后不再前进」的传输不设上限，
# 会一路等到我们的 FETCH_TIMEOUT(600s)，于是用户看到的就是「同步没反应」。
#
# 两个措施：
#   1) lowSpeedLimit/Time：30 秒内平均速度低于 1KB/s 就主动放弃这条连接，
#      把一个卡死的十分钟缩短到半分钟；
#   2) 失败/超时后重开一条新连接重试 —— 卡顿多是某条路径的问题，重连经常就通了。
# http.version=HTTP/1.1：部分出口链路上 HTTP/2 的多路复用会卡住（GitHub 官方
# 也建议在网络不稳时降级），降到 1.1 能避开这一类卡顿。这不是根治 —— 根治在链路，
# 但它把「偶发卡死」的频率压低了一个已知来源。
GIT_NET_OPTS = (
    "-c", "http.version=HTTP/1.1",
    "-c", "http.lowSpeedLimit=1000",
    "-c", "http.lowSpeedTime=30",
)
GIT_ATTEMPTS = 3


def _code_dir() -> str:
    return os.path.join(settings.HIVE_ROOT, "platform", "code")


def source_type(repo: dict) -> str:
    """存量行没有这列 / 值为空时一律按 obs 处理。"""
    return (repo.get("source_type") or SOURCE_OBS).strip().lower()


def is_git(repo: dict) -> bool:
    return source_type(repo) == SOURCE_GIT


def _obs_dir_name(obs_path: str) -> str:
    return obs_path.rstrip("/").split("/")[-1]


def content_dir_name(repo: dict) -> str:
    """tar 内唯一的顶层目录名（也是 src_dir 下那层实际内容目录）。

    obs 仓取 obs_path 末段（obsutil cp -r 会在目标下重建该目录）；
    git 仓取 subdir 末段，subdir 为空时退回仓库名。沙箱侧按
    `Path(main_code_tar).stem` 之外的约定找这个目录，所以 git 仓也必须
    打出一个带名字的顶层目录，不能把文件平铺进 tar 根。
    """
    if is_git(repo):
        subdir = (repo.get("subdir") or "").strip().strip("/")
        if subdir:
            return subdir.split("/")[-1]
        url = (repo.get("repo_url") or "").strip().rstrip("/")
        name = url.split("/")[-1] if url else ""
        if name.endswith(".git"):
            name = name[:-4]
        return name or repo["name"]
    return _obs_dir_name(repo.get("obs_path") or "")


def repo_dirs(repo: dict) -> tuple[str, str]:
    """(src_dir, tar_dir)。两种来源同一套路径，不含 commit 层。

    路径不再依赖 resolved_commit：git 仓原地更新，所以「还没同步过」也能
    直接算出 tar 路径，实例创建时不需要先拉一次。
    """
    parts = [repo["name"], repo["version"]]
    base = _code_dir()
    return os.path.join(base, "src", *parts), os.path.join(base, "tar", *parts)


def repo_tar_path(repo: dict) -> str:
    tar_name = (repo.get("tar_name") or "").strip() or TAR_NAME
    return os.path.join(repo_dirs(repo)[1], tar_name)


def content_path(repo: dict) -> str:
    """源码实际落地的目录（src_dir 下那层内容目录）。

    git 仓这个目录本身就是工作副本，内含 .git（打包时排除）。
    """
    return os.path.join(repo_dirs(repo)[0], content_dir_name(repo))


# ---------------------------------------------------------------------------
# 同步互斥锁
#
# 为什么必须有：一次同步会 clone 到 `.clone-{sha}.tmp` 再改名。两个同步并发跑
# 时目标 tmp 路径完全相同（同一 commit），后进来的那个会把先来的半成品目录
# rmtree 掉，git 随即失败 —— 现象就是「点了同步没反应 / 卡住」，而且每多点一次
# 就多一个并发的破坏者。
#
# 用 flock 而不是 asyncio.Lock：uvicorn 是 --workers 4，多个 worker 是**不同进程**，
# 进程内的锁互相看不见。这也与本仓库 db_backup.py / worker_monitor.py 的既有做法一致。
# ---------------------------------------------------------------------------

# 等锁上限：一次同步最坏 `ls-remote 60s + clone 600s + tar 120s`，留点余量。
LOCK_WAIT_SECONDS = 900
LOCK_POLL_SECONDS = 0.5


def _lock_path(repo: dict) -> str:
    """锁文件路径。name/version 已被用作目录名，直接拿来拼是安全的。"""
    return os.path.join(_code_dir(), ".sync-locks", f"{repo['name']}__{repo['version']}.lock")


def _acquire_repo_lock(repo: dict, *, blocking: bool) -> int:
    """拿该代码仓的排他锁，返回持锁的 fd（调用方负责释放）。

    blocking=False 时若已被占用立即抛 409：给「同步」按钮快速反馈，
    而不是让请求挂在那里让用户以为卡死。
    """
    path = _lock_path(repo)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError as e:
            if e.errno not in (errno.EAGAIN, errno.EACCES):
                os.close(fd)
                raise
            if not blocking:
                os.close(fd)
                raise HTTPException(
                    status_code=409,
                    detail=f"代码仓 {repo['name']}/{repo['version']} 正在同步中，请稍后再试",
                )
            if time.monotonic() >= deadline:
                os.close(fd)
                raise HTTPException(
                    status_code=500,
                    detail=f"等待代码仓 {repo['name']}/{repo['version']} 的同步锁超时({LOCK_WAIT_SECONDS}s)",
                )
            time.sleep(LOCK_POLL_SECONDS)


async def _acquire_repo_lock_async(repo: dict, *, blocking: bool) -> int:
    """Async-safe wrapper for acquiring the per-repo flock without blocking the event loop."""
    path = _lock_path(repo)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError as e:
            if e.errno not in (errno.EAGAIN, errno.EACCES):
                os.close(fd)
                raise
            if not blocking:
                os.close(fd)
                raise HTTPException(
                    status_code=409,
                    detail=f"代码仓 {repo['name']}/{repo['version']} 正在同步中，请稍后再试",
                )
            if time.monotonic() >= deadline:
                os.close(fd)
                raise HTTPException(
                    status_code=500,
                    detail=f"等待代码仓 {repo['name']}/{repo['version']} 的同步锁超时({LOCK_WAIT_SECONDS}s)",
                )
            await asyncio.sleep(LOCK_POLL_SECONDS)


def _release_repo_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def is_syncing(repo: dict) -> bool:
    """该代码仓此刻是否有同步在跑（只读探测，不占锁）。

    直接复用同步锁本身作为状态来源：锁被别的进程拿着 = 正在同步。
    这样不需要额外维护一张「同步中」的表，也不会出现锁与状态不一致
    （进程崩了锁自动释放，状态也跟着消失）。

    同进程内若自己正持锁再调用会误报为 True，故只给「别的请求」用，
    不要在同一次同步的调用栈里调它。
    """
    path = _lock_path(repo)
    if not os.path.exists(path):
        return False
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.EACCES):
                return True
            raise
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# 子进程
# ---------------------------------------------------------------------------

async def _run(cmd: list[str], *, cwd: str | None = None, timeout: int = FETCH_TIMEOUT,
               what: str = "命令", env: dict[str, str] | None = None) -> tuple[int, str, str]:
    """跑子进程并返回 (rc, stdout, stderr)。超时直接抛 HTTPException。

    与 instances.py 的 _async_subprocess_run 同款；本模块自带一份是为了不从
    service 反向 import router（那会把两个模块焊在一起）。
    """
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=env,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise HTTPException(status_code=500, detail=f"{what}超时({timeout}s)")
    return proc.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace")


_URL_USERINFO_RE = re.compile(r"(https?://)([^/@\s]+):([^/@\s]+)@")
_AUTH_HEADER_RE = re.compile(r"(?i)(Authorization\s*:\s*(?:Basic|Bearer|token)\s+)\S+")
_GIT_AUTH_ERROR_MARKERS = (
    "could not read username",
    "could not read password",
    "terminal prompts disabled",
    "authentication failed",
    "invalid username or password",
    "http basic: access denied",
    "returned error: 401",
    "returned error: 403",
    "repository not found",
)


def _split_hosts(raw: str) -> tuple[str, ...]:
    items = []
    for part in re.split(r"[,;\s]+", (raw or "").strip()):
        host = part.strip().lower().rstrip("/")
        if host.startswith("https://"):
            host = host[len("https://"):]
        elif host.startswith("http://"):
            host = host[len("http://"):]
        host = host.split("/", 1)[0].strip()
        if host:
            items.append(host)
    return tuple(items)


def _read_secret_file(path_str: str) -> str:
    path = (path_str or "").strip()
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8") as fp:
            for line in fp:
                val = line.strip()
                if val and not val.startswith("#"):
                    return val
    except OSError:
        return ""
    return ""


def _effective_forgejo_token() -> str:
    tok = (getattr(settings, "FORGEJO_TOKEN", "") or "").strip()
    if tok:
        return tok
    return _read_secret_file(getattr(settings, "FORGEJO_TOKEN_FILE", "") or "")


def _parse_git_host_tokens() -> dict[str, str]:
    """解析 GIT_HOST_TOKENS，返回 {normalized_key: raw_cred}（支持 JSON 或 host=cred）。"""
    raw = (getattr(settings, "GIT_HOST_TOKENS", "") or "").strip()
    if not raw:
        return {}
    parsed_map: dict[str, str] = {}
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            for k, v in obj.items():
                key = str(k or "").strip().lower().rstrip("/")
                val = str(v or "").strip()
                if key and val:
                    parsed_map[key] = val
            return parsed_map
    for chunk in re.split(r"[;\n]+", raw):
        item = chunk.strip()
        if not item or "=" not in item:
            continue
        k, v = item.split("=", 1)
        key = k.strip().lower().rstrip("/")
        val = v.strip()
        if key and val:
            parsed_map[key] = val
    return parsed_map


def _host_matches(hostname: str, hostport: str, rules: tuple[str, ...], *, allow_subdomains: bool = False) -> bool:
    for rule in rules:
        if hostport == rule or hostname == rule:
            return True
        if allow_subdomains and hostname.endswith("." + rule):
            return True
    return False


def _is_loopback_host(hostname: str) -> bool:
    return hostname in ("127.0.0.1", "localhost", "::1")


def _parse_http_url(url: str) -> tuple[str, str, str, str, bool] | None:
    """解析 http(s) URL，返回 (scheme, hostname, hostport, origin, has_userinfo)。"""
    raw = (url or "").strip()
    if not raw.startswith(("https://", "http://")):
        return None
    parts = urlsplit(raw)
    if not parts.hostname:
        return None
    scheme = parts.scheme.lower()
    hostname = parts.hostname.lower()
    port = parts.port
    hostport = f"{hostname}:{port}" if port else hostname
    origin = f"{scheme}://{hostport}"
    has_userinfo = bool(parts.username or parts.password)
    return scheme, hostname, hostport, origin, has_userinfo


def _clean_git_url(repo: Any) -> str:
    """返回不注入凭据的仓库地址（用于落盘 .git/config 与命令行 argv）。"""
    spec = _as_dict(repo)
    url = (spec.get("repo_url") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="Git 代码仓缺少仓库地址")
    return url


def _resolve_git_auth_parts(url: str) -> tuple[str, str, str, str] | None:
    """按仓库 Host 解析应注入的只读鉴权凭据，返回 (origin, username, password, raw_token)。

    严禁跨 Host 复用凭据：
      1) GIT_HOST_TOKENS 精确命中（scheme://hostport > hostport > hostname）；
      2) FORGEJO_TOKEN / FORGEJO_TOKEN_FILE 仅命中 FORGEJO_HOSTS（默认 git.example.com）；
         FORGEJO_USERNAME 留空时按 Gitea/Forgejo Basic Auth 规范以 token 为用户名、空密码发送；
      3) GITHUB_TOKEN 仅命中 GITHUB_HOSTS（默认 github.com 及其子域），采用 x-access-token:<token>；
      4) 明文 http:// 仅在回环地址（127.0.0.1/localhost/::1）或 GIT_HOST_TOKENS 显式写明
         http://host 时放行，避免凭据经非加密网络泄露。
    """
    parsed = _parse_http_url(url)
    if not parsed:
        return None
    scheme, hostname, hostport, origin, has_userinfo = parsed
    if has_userinfo:
        return None

    github_hosts = _split_hosts(getattr(settings, "GITHUB_HOSTS", "github.com") or "github.com")
    forgejo_hosts = _split_hosts(getattr(settings, "FORGEJO_HOSTS", "git.example.com") or "git.example.com")

    # 1. 通用按主机映射 GIT_HOST_TOKENS
    host_tokens = _parse_git_host_tokens()
    matched_cred = ""
    explicit_http = False
    if origin in host_tokens:
        matched_cred = host_tokens[origin]
        explicit_http = True
    elif scheme == "https" or _is_loopback_host(hostname):
        matched_cred = host_tokens.get(hostport) or host_tokens.get(hostname) or ""

    if matched_cred and (scheme == "https" or _is_loopback_host(hostname) or explicit_http):
        if ":" in matched_cred:
            user, pwd = matched_cred.split(":", 1)
            return origin, user, pwd, pwd or user
        if _host_matches(hostname, hostport, github_hosts, allow_subdomains=True):
            return origin, "x-access-token", matched_cred, matched_cred
        fg_user = (getattr(settings, "FORGEJO_USERNAME", "") or "").strip()
        if fg_user and _host_matches(hostname, hostport, forgejo_hosts):
            return origin, fg_user, matched_cred, matched_cred
        return origin, matched_cred, "", matched_cred

    if scheme != "https" and not _is_loopback_host(hostname):
        return None

    # 2. Forgejo / Gitea 专用只读 Token（严格限定 FORGEJO_HOSTS）
    fg_token = _effective_forgejo_token()
    if fg_token and _host_matches(hostname, hostport, forgejo_hosts):
        fg_user = (getattr(settings, "FORGEJO_USERNAME", "") or "").strip()
        if fg_user:
            return origin, fg_user, fg_token, fg_token
        return origin, fg_token, "", fg_token

    # 3. GitHub Token（严格限定 GITHUB_HOSTS，绝不发送到 Forgejo/其他域名）
    gh_token = (getattr(settings, "GITHUB_TOKEN", "") or "").strip()
    if gh_token and _host_matches(hostname, hostport, github_hosts, allow_subdomains=True):
        return origin, "x-access-token", gh_token, gh_token

    return None


def _basic_auth_header(username: str, password: str) -> str:
    raw = f"{username}:{password}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _git_net_env(repo_url: str = "") -> tuple[dict[str, str], bool]:
    """构造 git 联网子进程环境变量，返回 (env, auth_injected)。

    - 保留原进程 HOME 等环境（允许服务账号既有 ~/.gitconfig / credential.helper 生效）；
    - 强制 GIT_TERMINAL_PROMPT=0，避免无 TTY 场景下报 No such device or address；
    - 命中主机凭据时通过 GIT_CONFIG_COUNT 注入 http.<origin>/.extraHeader，
      凭据既不落盘到 .git/config，也不暴露在进程命令行 argv 中。
    """
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    auth = _resolve_git_auth_parts(repo_url) if repo_url else None
    if not auth:
        return env, False
    origin, username, password, _ = auth
    try:
        count = int(env.get("GIT_CONFIG_COUNT", "0") or "0")
    except ValueError:
        count = 0
    env[f"GIT_CONFIG_KEY_{count}"] = f"http.{origin}/.extraHeader"
    env[f"GIT_CONFIG_VALUE_{count}"] = f"Authorization: {_basic_auth_header(username, password)}"
    env["GIT_CONFIG_COUNT"] = str(count + 1)
    return env, True


def _collect_git_secrets() -> list[tuple[str, str]]:
    """收集全部已配置的 Git 凭据原文及其 Base64 Basic 形态，用于报错脱敏（按长度降序）。"""
    pairs: dict[str, str] = {}

    def _add_token(tok: str, user: str = "") -> None:
        t = (tok or "").strip()
        if not t:
            return
        masked = mask_secret(t)
        pairs[t] = masked
        for candidate_user, candidate_pwd in (
            ("x-access-token", t),
            (t, ""),
            (user, t) if user else ("", ""),
        ):
            if not candidate_user and not candidate_pwd:
                continue
            b64 = base64.b64encode(f"{candidate_user}:{candidate_pwd}".encode("utf-8")).decode("ascii")
            pairs[b64] = "****"

    _add_token(getattr(settings, "GITHUB_TOKEN", "") or "")
    fg_user = (getattr(settings, "FORGEJO_USERNAME", "") or "").strip()
    _add_token(_effective_forgejo_token(), user=fg_user)
    for val in _parse_git_host_tokens().values():
        if ":" in val:
            u, p = val.split(":", 1)
            pairs[val] = f"{u}:{mask_secret(p)}" if p else mask_secret(u)
            _add_token(p or u, user=u if p else "")
        else:
            _add_token(val, user=fg_user)

    return sorted(pairs.items(), key=lambda kv: len(kv[0]), reverse=True)


def _safe(text: str, limit: int = 500) -> str:
    """报错文本全量脱敏：替换全部已配置 token、Base64 Basic 串、URL 凭据与 Authorization 头。"""
    cleaned = str(text or "")
    for secret, replacement in _collect_git_secrets():
        if secret and secret in cleaned:
            cleaned = cleaned.replace(secret, replacement)
    cleaned = _AUTH_HEADER_RE.sub(r"\1****", cleaned)
    cleaned = _URL_USERINFO_RE.sub(r"\1****:****@", cleaned)
    return cleaned[:limit]


def _is_git_auth_error(err_text: str) -> bool:
    low = (err_text or "").lower()
    return any(marker in low for marker in _GIT_AUTH_ERROR_MARKERS)


async def _git_net(args: list[str], *, cwd: str | None = None, timeout: int = FETCH_TIMEOUT,
                   what: str = "Git 操作", repo_url: str = "") -> tuple[int, str, str]:
    """跑一条**走网络**的 git 命令，带主机隔离凭据注入、鉴权快速失败与低速熔断重试。

    只用于需要联网的子命令（ls-remote / fetch / clone）。rev-parse 这类纯本地操作
    仍走 _run，不该因为网络参数多一层重试。

    重试对网络类失败生效（非零退出、卡顿 early EOF、超时）；命中确定性鉴权失败时
    立即返回脱敏且明确的诊断提示，避免无意义重试 3 次。
    """
    env, auth_injected = _git_net_env(repo_url)
    last = ""
    for attempt in range(1, GIT_ATTEMPTS + 1):
        try:
            rc, out, err = await _run(
                ["git", *GIT_NET_OPTS, *args], cwd=cwd, timeout=timeout, what=what, env=env,
            )
        except HTTPException as e:
            last = _safe(str(e.detail))
        else:
            if rc == 0:
                return rc, out, err
            last = _safe(err)
            if _is_git_auth_error(err):
                parsed = _parse_http_url(repo_url)
                host_label = parsed[2] if parsed else "远端 Git 仓库"
                if auth_injected:
                    raise HTTPException(
                        status_code=500,
                        detail=f"{what}失败：访问 Git 仓库 ({host_label}) 鉴权未通过（Token 无效、已过期、缺少仓库只读权限或仓库不存在）: {last}",
                    )
                hint_var = "GITHUB_TOKEN" if (parsed and _host_matches(parsed[1], parsed[2], _split_hosts(getattr(settings, "GITHUB_HOSTS", "github.com") or "github.com"), allow_subdomains=True)) else "FORGEJO_TOKEN / GIT_HOST_TOKENS"
                raise HTTPException(
                    status_code=500,
                    detail=f"{what}失败：访问私有 Git 仓库 ({host_label}) 缺少鉴权凭据，请在服务端运行环境配置 {hint_var} 或只读 Git 凭据: {last}",
                )
        if attempt < GIT_ATTEMPTS:
            # 递增退避：卡顿通常是短暂的路由抖动，隔一下再试换到别的路径。
            await asyncio.sleep(1.5 * attempt)
    raise HTTPException(
        status_code=500,
        detail=f"{what}失败（已重试 {GIT_ATTEMPTS} 次）: {last}",
    )


# ---------------------------------------------------------------------------
# Git Ref 解析与 SIT release-tag 准入校验（B3 / 1.4）
# ---------------------------------------------------------------------------

def _as_dict(source: Any) -> dict:
    """兼容 dict 与 Pydantic 模型（BaseModel）。"""
    if source is None:
        return {}
    if isinstance(source, dict):
        return dict(source)
    if hasattr(source, "model_dump"):
        return source.model_dump()
    if hasattr(source, "dict"):
        return source.dict()
    raise TypeError(f"不支持的代码源配置类型: {type(source).__name__}")


def _git_url(repo: dict) -> str:
    """按主机隔离返回带凭据的 URL（兼容既有单测/调用；实际联网命令统一走 clean URL + env extraHeader）。"""
    url = _clean_git_url(repo)
    auth = _resolve_git_auth_parts(url)
    if auth and url.startswith(("https://", "http://")):
        scheme, rest = url.split("://", 1)
        _, username, password, _ = auth
        cred = f"{username}:{password}" if password else username
        return f"{scheme}://{cred}@{rest}"
    return url


def _branch(repo: dict) -> str:
    """读取引用名（兼容历史调用：优先 release_tag / ref，再回落 branch / main）。"""
    spec = _as_dict(repo)
    for key in ("release_tag", "ref", "branch"):
        val = (spec.get(key) or "").strip()
        if val:
            return val
    return "main"


def extract_source_ref(source: Any, *, default_main: bool = True) -> tuple[str, str]:
    """从代码源配置中提取 (raw_ref, ref_hint)。

    ref_hint 取值：
      - "tag"               : 明确按 refs/tags/ 解析（显式 release_tag 或 refs/tags/ 前缀）
      - "branch"            : 明确按 refs/heads/ 解析（显式 refs/heads/ 前缀）
      - "commit"            : 完整 40 位 hex commit SHA
      - "auto_tag_first"    : 未带前缀的 ref，优先查 refs/tags/ 再查 refs/heads/
      - "auto_branch_first" : 仅传历史 branch 字段，优先查 refs/heads/ 再查 refs/tags/
      - "empty"             : default_main=False 且未提供任何引用
    """
    spec = _as_dict(source)
    release_tag = (spec.get("release_tag") or "").strip()
    ref = (spec.get("ref") or "").strip()
    branch = (spec.get("branch") or "").strip()

    if release_tag:
        if release_tag.startswith("refs/heads/"):
            return release_tag, "branch"
        if release_tag.startswith("refs/tags/"):
            return release_tag, "tag"
        if _FULL_SHA_RE.fullmatch(release_tag):
            return release_tag.lower(), "commit"
        return release_tag, "tag"

    if ref:
        if ref.startswith("refs/tags/"):
            return ref, "tag"
        if ref.startswith("refs/heads/"):
            return ref, "branch"
        if _FULL_SHA_RE.fullmatch(ref):
            return ref.lower(), "commit"
        return ref, "auto_tag_first"

    if branch:
        if branch.startswith("refs/tags/"):
            return branch, "tag"
        if branch.startswith("refs/heads/"):
            return branch, "branch"
        if _FULL_SHA_RE.fullmatch(branch):
            return branch.lower(), "commit"
        return branch, "auto_branch_first"

    if default_main:
        return "main", "auto_branch_first"
    return "", "empty"


def _strip_ref_prefix(raw_ref: str, prefix: str) -> str:
    return raw_ref[len(prefix):] if raw_ref.startswith(prefix) else raw_ref


def parse_ls_remote_refs(output: str) -> dict[str, str]:
    """解析 `git ls-remote` 输出为 `{full_ref: sha}`（含 annotated tag 的 `^{}` 项）。"""
    refs: dict[str, str] = {}
    for line in (output or "").splitlines():
        line = line.strip()
        if not line or "\t" not in line:
            continue
        sha, ref_name = line.split("\t", 1)
        sha = sha.strip().lower()
        ref_name = ref_name.strip()
        if ref_name:
            refs[ref_name] = sha
    return refs


def normalize_remote_refs(remote_refs: Any) -> dict[str, str]:
    """统一标准化远端 refs 输入（支持 dict / ls-remote 原文 / ref 名集合）。"""
    if remote_refs is None:
        return {}
    if isinstance(remote_refs, dict):
        return {
            str(k).strip(): str(v or "").strip().lower()
            for k, v in remote_refs.items()
            if str(k).strip()
        }
    if isinstance(remote_refs, str):
        return parse_ls_remote_refs(remote_refs)
    if isinstance(remote_refs, Iterable):
        return {str(item).strip(): "" for item in remote_refs if str(item).strip()}
    raise TypeError(f"不支持的 remote_refs 类型: {type(remote_refs).__name__}")


def get_allowed_release_tag_patterns(
    source_spec: Any = None,
    allowed_patterns: Iterable[str] | None = None,
) -> tuple[str, ...]:
    """解析生效的 SIT release-tag 正则白名单。

    优先级：显式参数 > source_spec.allowed_tag_patterns > settings.RELEASE_TAG_PATTERNS > 默认白名单。
    """
    if allowed_patterns is not None:
        cleaned = tuple(str(p).strip() for p in allowed_patterns if str(p).strip())
        if cleaned:
            return cleaned
    spec = _as_dict(source_spec) if source_spec is not None else {}
    for key in ("allowed_tag_patterns", "release_tag_patterns"):
        raw = spec.get(key)
        if isinstance(raw, (list, tuple, set)):
            cleaned = tuple(str(p).strip() for p in raw if str(p).strip())
            if cleaned:
                return cleaned
    if settings.release_tag_patterns:
        return settings.release_tag_patterns
    return DEFAULT_RELEASE_TAG_PATTERNS


def validate_release_tag_format(
    source_spec: Any,
    *,
    allowed_patterns: Iterable[str] | None = None,
) -> tuple[str, str]:
    """纯本地校验 release-tag 命名合法性，返回 (normalized_tag, matched_pattern)。"""
    spec = _as_dict(source_spec)
    repo_url = (spec.get("repo_url") or "").strip()
    raw_ref, ref_hint = extract_source_ref(spec, default_main=False)

    if not raw_ref or ref_hint == "empty":
        raise ReleaseTagAdmissionError(
            f"开启 release-tag 准入校验时必须指定发布 tag（仓库 {repo_url or '<unknown>'}）",
            code="RELEASE_TAG_MISSING",
            ref="",
            repo_url=repo_url,
        )

    if raw_ref.startswith("refs/heads/") or ref_hint == "branch":
        raise ReleaseTagAdmissionError(
            f"引用 '{raw_ref}' 为分支而非发布 tag：开启 release-tag 准入校验时禁止使用 refs/heads/ 分支",
            code="RELEASE_TAG_BRANCH_FORBIDDEN",
            ref=raw_ref,
            repo_url=repo_url,
        )

    if _FULL_SHA_RE.fullmatch(raw_ref) or ref_hint == "commit":
        raise ReleaseTagAdmissionError(
            f"引用 '{raw_ref}' 为裸 commit SHA：开启 release-tag 准入校验时必须使用已通过 SIT 认证的 release-tag",
            code="RELEASE_TAG_SHA_FORBIDDEN",
            ref=raw_ref,
            repo_url=repo_url,
        )

    if raw_ref.startswith("refs/") and not raw_ref.startswith("refs/tags/"):
        raise ReleaseTagAdmissionError(
            f"引用 '{raw_ref}' 不在 refs/tags/ 命名空间下，未通过 release-tag 准入校验",
            code="RELEASE_TAG_INVALID_NAMESPACE",
            ref=raw_ref,
            repo_url=repo_url,
        )

    tag = _strip_ref_prefix(raw_ref, "refs/tags/")
    if not tag or tag.endswith("^{}") or any(ch.isspace() for ch in tag):
        raise ReleaseTagAdmissionError(
            f"发布 tag '{raw_ref}' 格式非法（不能为空、含空白或直接携带 ^{{}}）",
            code="RELEASE_TAG_INVALID_FORMAT",
            ref=raw_ref,
            repo_url=repo_url,
        )

    patterns = get_allowed_release_tag_patterns(spec, allowed_patterns)
    for pat in patterns:
        try:
            if re.fullmatch(pat, tag):
                return tag, pat
        except re.error as exc:
            raise ReleaseTagAdmissionError(
                f"release-tag 白名单正则配置非法 ({pat!r}): {exc}",
                code="RELEASE_TAG_INVALID_PATTERN",
                ref=tag,
                repo_url=repo_url,
            ) from exc

    raise ReleaseTagAdmissionError(
        f"引用 '{tag}' 不符合 SIT 认证 release-tag 命名规范"
        f"（允许模式: {', '.join(patterns)}；仓库 {repo_url or '<unknown>'}）",
        code="RELEASE_TAG_PATTERN_MISMATCH",
        ref=tag,
        repo_url=repo_url,
    )


def validate_release_tag_admission(
    source_spec: Any,
    remote_refs: Any,
    *,
    allowed_patterns: Iterable[str] | None = None,
) -> dict:
    """SIT 认证 release-tag 准入校验器（B3）。

    因为 dev 合入 main 时 CI 已执行完整 SIT 并通过后才会打 release-tag，
    本校验器在提交与拉取阶段不现场重跑 SIT，仅严格校验：
      1. 当 `require_release_tag=True` 时，`ref`/`release_tag` 必须符合发布 tag
         命名规范白名单（默认 `release-*` / `v*`，支持可配置正则白名单）；
      2. 该 tag 必须真实存在于远端 `refs/tags/<tag>` 中（不接受仅存在同名分支）；
      3. 若为 annotated tag，自动解引用 `refs/tags/<tag>^{}` 返回真实 commit SHA。
    """
    spec = _as_dict(source_spec)
    repo_url = (spec.get("repo_url") or "").strip()
    ref_map = normalize_remote_refs(remote_refs)
    enforced = bool(spec.get("require_release_tag", False))

    if not enforced:
        raw_ref, _ = extract_source_ref(spec, default_main=False)
        tag = _strip_ref_prefix(raw_ref, "refs/tags/") if raw_ref else ""
        full_tag = f"refs/tags/{tag}" if tag else ""
        peeled_key = f"{full_tag}^{{}}" if full_tag else ""
        is_annotated = bool(peeled_key and peeled_key in ref_map)
        commit = ref_map.get(peeled_key) or ref_map.get(full_tag, "") if full_tag else ""
        return {
            "allowed": True,
            "enforced": False,
            "tag": tag if full_tag in ref_map else "",
            "full_ref": full_tag if full_tag in ref_map else raw_ref,
            "commit": commit,
            "tag_object_sha": ref_map.get(full_tag, "") if is_annotated else "",
            "is_annotated": is_annotated,
            "matched_pattern": "",
            "reason": "未开启 release-tag 强制门禁，放行",
        }

    tag, matched_pattern = validate_release_tag_format(spec, allowed_patterns=allowed_patterns)
    full_tag = f"refs/tags/{tag}"
    peeled_key = f"{full_tag}^{{}}"

    if full_tag not in ref_map:
        branch_key = f"refs/heads/{tag}"
        if branch_key in ref_map:
            raise ReleaseTagAdmissionError(
                f"release-tag '{tag}' 在远端 refs/tags/ 中不存在（仅存在同名分支 {branch_key}，"
                f"仓库 {repo_url or '<unknown>'}），未通过 SIT 认证发布门禁",
                code="RELEASE_TAG_ONLY_BRANCH_EXISTS",
                ref=tag,
                repo_url=repo_url,
            )
        raise ReleaseTagAdmissionError(
            f"release-tag '{tag}' 在远端 refs/tags/ 中不存在（仓库 {repo_url or '<unknown>'}），"
            f"请确认已合入 main 并通过 CI SIT 打标",
            code="RELEASE_TAG_NOT_FOUND",
            ref=tag,
            repo_url=repo_url,
        )

    is_annotated = peeled_key in ref_map
    tag_object_sha = ref_map[full_tag] if is_annotated else ""
    commit = ref_map[peeled_key] if is_annotated else ref_map[full_tag]
    return {
        "allowed": True,
        "enforced": True,
        "tag": tag,
        "full_ref": full_tag,
        "commit": commit,
        "tag_object_sha": tag_object_sha,
        "is_annotated": is_annotated,
        "matched_pattern": matched_pattern,
        "reason": f"release-tag '{tag}' 已通过命名规范（{matched_pattern}）与远端 refs/tags/ 存在性准入校验",
    }


def resolve_ref_from_remote_refs(source: Any, remote_refs: Any) -> dict:
    """在已拉取的 remote_refs 中解析目标引用（支持 tag/annotated tag/branch/commit SHA）。"""
    spec = _as_dict(source)
    repo_url = (spec.get("repo_url") or "").strip()
    ref_map = normalize_remote_refs(remote_refs)
    raw_ref, ref_hint = extract_source_ref(spec, default_main=True)

    if ref_hint == "commit":
        sha = raw_ref.lower()
        return {
            "commit": sha,
            "ref": sha,
            "full_ref": sha,
            "ref_kind": "commit",
            "tag_object_sha": "",
            "is_annotated_tag": False,
            "remote_refs": ref_map,
        }

    def _try_tag(name: str) -> dict | None:
        full_tag = f"refs/tags/{name}"
        if full_tag not in ref_map:
            return None
        peeled_key = f"{full_tag}^{{}}"
        is_annotated = peeled_key in ref_map
        commit = ref_map[peeled_key] if is_annotated else ref_map[full_tag]
        if not commit:
            return None
        return {
            "commit": commit,
            "ref": name,
            "full_ref": full_tag,
            "ref_kind": "tag",
            "tag_object_sha": ref_map[full_tag] if is_annotated else "",
            "is_annotated_tag": is_annotated,
            "remote_refs": ref_map,
        }

    def _try_branch(name: str) -> dict | None:
        full_branch = f"refs/heads/{name}"
        sha = ref_map.get(full_branch, "")
        if not sha:
            return None
        return {
            "commit": sha,
            "ref": name,
            "full_ref": full_branch,
            "ref_kind": "branch",
            "tag_object_sha": "",
            "is_annotated_tag": False,
            "remote_refs": ref_map,
        }

    if ref_hint == "tag":
        short_tag = _strip_ref_prefix(raw_ref, "refs/tags/")
        hit = _try_tag(short_tag)
        if hit:
            return hit
        raise HTTPException(
            status_code=400,
            detail=f"远端不存在标签 {short_tag}（refs/tags/{short_tag}，仓库 {repo_url}）",
        )

    if ref_hint == "branch":
        short_branch = _strip_ref_prefix(raw_ref, "refs/heads/")
        hit = _try_branch(short_branch)
        if hit:
            return hit
        raise HTTPException(
            status_code=400,
            detail=f"远端不存在分支 {short_branch}（refs/heads/{short_branch}，仓库 {repo_url}）",
        )

    if ref_hint == "auto_tag_first":
        hit = _try_tag(raw_ref) or _try_branch(raw_ref)
    else:
        hit = _try_branch(raw_ref) or _try_tag(raw_ref)

    if hit:
        return hit
    raise HTTPException(
        status_code=400,
        detail=f"远端不存在引用 {raw_ref}（已检查 refs/heads/ 与 refs/tags/，仓库 {repo_url}）",
    )


async def list_remote_refs(repo: Any, patterns: list[str] | None = None) -> dict[str, str]:
    """只读执行 `git ls-remote`，返回 `{full_ref: sha}` 映射。"""
    spec = _as_dict(repo)
    clean_url = _clean_git_url(spec)
    args = ["ls-remote", clean_url]
    if patterns:
        args.extend(patterns)
    else:
        args.extend(["--tags", "--heads"])
    _, out, _ = await _git_net(args, timeout=60, what="探测远端引用", repo_url=clean_url)
    return parse_ls_remote_refs(out)


async def check_release_tag_admission(
    source_spec: Any,
    *,
    allowed_patterns: Iterable[str] | None = None,
) -> dict:
    """联机执行 SIT release-tag 准入校验（格式校验 + 远端 refs/tags/ 存在性校验）。"""
    spec = _as_dict(source_spec)
    if not bool(spec.get("require_release_tag", False)):
        return validate_release_tag_admission(spec, {}, allowed_patterns=allowed_patterns)

    # 先在本地快速拦截格式不合法（无需触发网络 ls-remote）
    try:
        tag, _ = validate_release_tag_format(spec, allowed_patterns=allowed_patterns)
    except ReleaseTagAdmissionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    remote_refs = await list_remote_refs(
        spec,
        patterns=[f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}", f"refs/heads/{tag}"],
    )
    try:
        return validate_release_tag_admission(
            spec, remote_refs, allowed_patterns=allowed_patterns
        )
    except ReleaseTagAdmissionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def resolve_remote_ref(repo: Any) -> dict:
    """只读探测远端引用信息（兼容 refs/tags/ 含 annotated ^{} 解引用、refs/heads/ 与 40 位 SHA）。

    若 `require_release_tag=True`，自动强制执行 SIT release-tag 准入校验。
    """
    spec = _as_dict(repo)
    if bool(spec.get("require_release_tag", False)):
        admission = await check_release_tag_admission(spec)
        return {
            "commit": admission["commit"],
            "ref": admission["tag"],
            "full_ref": admission["full_ref"],
            "ref_kind": "tag",
            "tag_object_sha": admission["tag_object_sha"],
            "is_annotated_tag": admission["is_annotated"],
            "remote_refs": {},
            "admission": admission,
        }

    raw_ref, ref_hint = extract_source_ref(spec, default_main=True)
    if ref_hint == "commit":
        return resolve_ref_from_remote_refs(spec, {})

    query_patterns: list[str] = []
    if ref_hint == "tag":
        short = _strip_ref_prefix(raw_ref, "refs/tags/")
        query_patterns = [f"refs/tags/{short}", f"refs/tags/{short}^{{}}"]
    elif ref_hint == "branch":
        short = _strip_ref_prefix(raw_ref, "refs/heads/")
        query_patterns = [f"refs/heads/{short}"]
    else:
        query_patterns = [
            f"refs/tags/{raw_ref}",
            f"refs/tags/{raw_ref}^{{}}",
            f"refs/heads/{raw_ref}",
        ]

    remote_refs = await list_remote_refs(spec, patterns=query_patterns)
    return resolve_ref_from_remote_refs(spec, remote_refs)


async def resolve_remote_head(repo: dict) -> str:
    """远端引用当前 commit sha（只读，不落盘；兼容 branch、tag 含 annotated 解引用与完整 SHA）。"""
    info = await resolve_remote_ref(repo)
    return info["commit"]


def _cleanup_failed_fetch(src_dir: str) -> None:
    """拉取失败后清掉空壳目录。

    失败会留下空目录，肉眼看起来像「同步过但内容没了」，排查时极易误判。
    只删空目录：里面已有上一次成功的产物时不能动。
    """
    try:
        if os.path.isdir(src_dir) and not os.listdir(src_dir):
            os.rmdir(src_dir)
    except OSError:
        pass


def _work_root(repo: dict) -> str:
    """git 工作副本的根目录。整个仓库一份，长期保留，同步时原地更新。

    放在 src_dir 下的 `.repo`：与 tar 里那层内容目录（content_dir_name）分开，
    subdir 模式下也不会与它重名。
    """
    return os.path.join(repo_dirs(repo)[0], ".repo")


async def _fetch_and_checkout(work: str, url: str, ref_info: dict) -> None:
    """在已 init 的工作副本中拉取目标 ref（tag / branch / commit）并检出到 detached HEAD。"""
    ref_kind = ref_info["ref_kind"]
    full_ref = ref_info["full_ref"]
    target_commit = ref_info["commit"]

    if ref_kind in ("tag", "branch"):
        await _git_net(
            ["-C", work, "fetch", "--depth", "1", "--no-tags", "origin", full_ref],
            timeout=FETCH_TIMEOUT,
            what="代码仓拉取",
            repo_url=url,
        )
        checkout_target = "FETCH_HEAD^{commit}"
    else:
        # 完整 40 位 commit SHA：优先 shallow fetch 指定 SHA，远端不支持 unadvertised SHA 时退回全量 fetch。
        try:
            await _git_net(
                ["-C", work, "fetch", "--depth", "1", "origin", target_commit],
                timeout=FETCH_TIMEOUT,
                what="代码仓按 commit 拉取",
                repo_url=url,
            )
            checkout_target = f"{target_commit}^{{commit}}"
        except HTTPException:
            await _git_net(
                ["-C", work, "fetch", "--tags", "origin"],
                timeout=FETCH_TIMEOUT,
                what="代码仓拉取",
                repo_url=url,
            )
            checkout_target = f"{target_commit}^{{commit}}"

    # 检出工作副本时同样传入主机隔离临时鉴权环境与 GIT_TERMINAL_PROMPT=0，并默认
    # 跳过 Git LFS smudge（_pack_git 基于 git archive 直接导出目标子树，避免单仓
    # 检出阶段拉取无关目录的百兆级 LFS 大文件或在全局启用 git-lfs 时触发无 TTY 报错；
    # 若外部显式设置 GIT_LFS_SKIP_SMUDGE=0，仍可凭借 checkout_env 中的临时鉴权头拉取）。
    checkout_env, _ = _git_net_env(url)
    checkout_env.setdefault("GIT_LFS_SKIP_SMUDGE", "1")
    rc, _, err = await _run(
        ["git", "-C", work, "checkout", "--force", "--detach", checkout_target],
        timeout=60,
        what="检出工作副本",
        env=checkout_env,
    )
    if rc != 0:
        if ref_kind == "commit":
            raise HTTPException(
                status_code=400,
                detail=f"远端不存在 commit {target_commit}（{_safe(err)}）",
            )
        raise HTTPException(status_code=500, detail=f"检出工作副本失败: {_safe(err)}")


async def _git_pull(repo: dict, *, ref_info: dict | None = None) -> tuple[str, str, dict]:
    """把工作副本更新到目标引用（branch / tag / annotated tag / commit SHA），返回 (sha, subject, ref_info)。

    首次在临时目录 init + shallow fetch + detached checkout 再原子 rename；
    后续原地 set-url + shallow fetch + detached checkout，彻底规避 `git clone --branch`
    不认 `refs/tags/` 与裸 commit SHA 的局限。

    调用方必须已持有该仓库的锁。
    """
    resolved = ref_info if ref_info is not None else await resolve_remote_ref(repo)
    work = _work_root(repo)
    src_dir = repo_dirs(repo)[0]
    os.makedirs(src_dir, exist_ok=True)
    # 远端地址保持无凭据（不写入 .git/config），鉴权由 _git_net 临时通过环境变量注入。
    url = _clean_git_url(repo)

    if not os.path.isdir(os.path.join(work, ".git")):
        # 首次：在临时目录完成初始化、拉取与检出再整体 rename，失败不留半成品。
        tmp = work + ".tmp"
        if os.path.isdir(tmp):
            shutil.rmtree(tmp)
        os.makedirs(tmp, exist_ok=True)
        try:
            rc, _, err = await _run(["git", "init", tmp], timeout=30, what="初始化工作副本")
            if rc != 0:
                raise HTTPException(status_code=500, detail=f"初始化工作副本失败: {_safe(err)}")
            rc, _, err = await _run(
                ["git", "-C", tmp, "remote", "add", "origin", url],
                timeout=30,
                what="配置远端地址",
            )
            if rc != 0:
                raise HTTPException(status_code=500, detail=f"配置远端地址失败: {_safe(err)}")
            await _fetch_and_checkout(tmp, url, resolved)
        except HTTPException:
            shutil.rmtree(tmp, ignore_errors=True)
            _cleanup_failed_fetch(src_dir)
            raise
        if os.path.isdir(work):
            shutil.rmtree(work)
        os.replace(tmp, work)
    else:
        # 之后：同步远端地址（兼容 PATCH 修改 repo_url）并只拉目标引用。
        rc, _, err = await _run(
            ["git", "-C", work, "remote", "set-url", "origin", url],
            timeout=30,
            what="更新远端地址",
        )
        if rc != 0:
            raise HTTPException(status_code=500, detail=f"更新远端地址失败: {_safe(err)}")
        await _fetch_and_checkout(work, url, resolved)

    rc, out, err = await _run(
        ["git", "-C", work, "rev-parse", "HEAD^{commit}"], timeout=30, what="读取 commit",
    )
    sha = out.strip().lower() if rc == 0 else ""
    if not sha:
        raise HTTPException(status_code=500, detail=f"读取 commit 失败: {_safe(err)}")

    # 标题取不到不算失败：描述里少一行说明，比让整次同步失败要好得多。
    rc, out, _ = await _run(
        ["git", "-C", work, "log", "-1", "--format=%s"], timeout=30, what="读取 commit 标题",
    )
    subject = out.strip() if rc == 0 else ""
    return sha, subject, resolved


async def _pack_git(repo: dict) -> str:
    """用 git archive 直接产出 tar。

    用 archive 而不是 tar 打包工作副本：
      - .git 天然不进包，不必拼 --exclude；
      - 只含受版本控制的文件，工作区里误留的 __pycache__/日志不会混进沙箱；
      - 顶层目录名由 --prefix 指定，与沙箱侧 `Path(main_code_tar).stem`
        推出的工程目录（code_stem）一致。
    subdir 非空时先校验子树存在再用 `HEAD:<subdir>` 只导出该子树，前缀仍用叶子目录名。
    """
    work = _work_root(repo)
    tar_dir = repo_dirs(repo)[1]
    tar_path = repo_tar_path(repo)
    os.makedirs(tar_dir, exist_ok=True)
    subdir = (repo.get("subdir") or "").strip().strip("/")
    source = f"HEAD:{subdir}" if subdir else "HEAD"
    if subdir:
        rc, obj_type, err = await _run(
            ["git", "-C", work, "cat-file", "-t", source],
            timeout=30,
            what="校验子目录",
        )
        if rc != 0 or obj_type.strip() != "tree":
            raise HTTPException(
                status_code=400,
                detail=f"代码仓 {repo.get('repo_url')} 在当前版本下不存在子目录 {subdir}（{_safe(err)}）",
            )
    tmp_tar = tar_path + ".tmp"
    if os.path.exists(tmp_tar):
        os.unlink(tmp_tar)
    rc, _, err = await _run(
        ["git", "-C", work, "archive", "--format=tar",
         f"--prefix={content_dir_name(repo)}/", "--output", tmp_tar, source],
        timeout=TAR_TIMEOUT,
        what="打包",
    )
    if rc != 0:
        if os.path.exists(tmp_tar):
            try:
                os.unlink(tmp_tar)
            except OSError:
                pass
        raise HTTPException(status_code=500, detail=f"打包失败: {_safe(err)}")
    os.replace(tmp_tar, tar_path)
    return tar_path


# ---------------------------------------------------------------------------
# OBS
# ---------------------------------------------------------------------------

async def _obs_fetch(repo: dict) -> None:
    src_dir, _ = repo_dirs(repo)
    obs_path = (repo.get("obs_path") or "").strip()
    if not obs_path:
        raise HTTPException(status_code=400, detail="OBS 代码仓缺少 OBS 路径")
    os.makedirs(src_dir, exist_ok=True)
    if not obs_path.endswith("/"):
        obs_path += "/"
    rc, _, err = await _run(
        [settings.OBSUTIL_PATH, "cp", obs_path, src_dir, "-r", "-f"],
        timeout=FETCH_TIMEOUT,
        what="OBS下载",
    )
    if rc != 0:
        raise HTTPException(status_code=500, detail=f"OBS下载失败: {_safe(err)}")


# ---------------------------------------------------------------------------
# 打包
# ---------------------------------------------------------------------------

async def _pack_obs(repo: dict) -> str:
    """OBS 来源打包：tar 掉 obsutil 拉到的那层目录。"""
    src_dir, tar_dir = repo_dirs(repo)
    dir_name = content_dir_name(repo)
    tar_path = os.path.join(tar_dir, TAR_NAME)
    os.makedirs(tar_dir, exist_ok=True)
    rc, _, err = await _run(
        ["tar", "cf", tar_path, dir_name],
        cwd=src_dir,
        timeout=TAR_TIMEOUT,
        what="打包",
    )
    if rc != 0:
        raise HTTPException(status_code=500, detail=f"打包失败: {_safe(err)}")
    return tar_path


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------

# 描述首行是自动维护的 commit 摘要，形如：
#   [commit a2816cd1adf1] 校核：精简网关日志与任务状态处理
# 换行之后的才是用户自己写的内容，同步时原样保留 —— 描述是人的字段，
# 只该被「当前 commit 是哪次」这一行覆盖，不能把说明冲掉。
_COMMIT_TAG_RE = re.compile(r"^\[commit [0-9a-f]{7,40}\][^\n]*\n?")


def with_commit_tag(desc: str, commit: str, subject: str = "") -> str:
    """把描述首行的 commit 摘要换成这次的 sha + 标题，保留换行后的用户内容。

    幂等：连着同步两次不会堆出两行标记。
    """
    rest = _COMMIT_TAG_RE.sub("", desc or "").lstrip("\n").strip()
    head = f"[commit {commit[:12]}]"
    if subject:
        head = f"{head} {subject}"
    return f"{head}\n{rest}" if rest else head


def _record_sync(repo_id: int, commit: str, subject: str = "") -> None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT description FROM code_repos WHERE id = ?", (repo_id,)
        ).fetchone()
        desc = with_commit_tag(row["description"] if row else "", commit, subject)
        conn.execute(
            "UPDATE code_repos SET resolved_commit = ?, synced_at = ?, description = ? WHERE id = ?",
            (commit, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), desc, repo_id),
        )


async def ensure_repo_ready(repo: dict, *, force: bool = False, wait_lock: bool = True) -> dict:
    """保证该代码仓的 tar 就位，返回 {tar_path, src_path, commit, already_exists, updated}。

    惰性语义与改动前一致：tar 已存在且 force=False 就直接返回，不重复拉取。
    git 仓在 force 时会先探测远端 HEAD；若与本地 resolved_commit 相同且 tar 已在，
    同样跳过——「同步」按钮点第二次不该白跑一次 clone。

    整段工作在**该仓库的排他锁**内执行（见 _acquire_repo_lock）：并发同步会互相
    清掉对方的临时 clone 目录，是之前「点了没反应」的直接原因。
    wait_lock=False 用于用户手动的「同步」按钮：锁被占用时立即 409，
    而不是陪着排队等上十分钟。实例创建/准备阶段用默认的 wait_lock=True，
    让它们排在正在进行的同步后面，不该因为别人正在同步就创建失败。

    repo 是 code_repos 的一行（dict）。调用方不必关心来源类型。
    """
    fd = await _acquire_repo_lock_async(repo, blocking=wait_lock)
    try:
        return await _ensure_repo_ready_locked(repo, force=force)
    finally:
        _release_repo_lock(fd)


async def _ensure_repo_ready_locked(repo: dict, *, force: bool) -> dict:
    """ensure_repo_ready 的实际逻辑。调用方必须已持有该仓库的锁。"""
    tar_path = repo_tar_path(repo)

    if not is_git(repo):
        src_dir, _ = repo_dirs(repo)
        if os.path.isfile(tar_path) and not force:
            return {
                "tar_path": tar_path,
                "src_path": content_path(repo),
                "commit": "",
                "already_exists": True,
                "updated": False,
            }
        if force or not (os.path.isdir(src_dir) and os.listdir(src_dir)):
            await _obs_fetch(repo)
        tar_path = await _pack_obs(repo)
        return {
            "tar_path": tar_path,
            "src_path": content_path(repo),
            "commit": "",
            "already_exists": False,
            "updated": True,
        }

    local = (repo.get("resolved_commit") or "").strip()
    work = _work_root(repo)
    enforce_tag = bool(repo.get("require_release_tag", False))

    # 非强制且本地已有工作副本与产物（且未要求每次校验 release-tag）：直接用，不碰网络。
    if local and not force and not enforce_tag and os.path.isfile(tar_path) and os.path.isdir(work):
        return {
            "tar_path": tar_path,
            "src_path": work,
            "commit": local,
            "already_exists": True,
            "updated": False,
        }

    # 解析目标引用（兼容 tag/annotated tag/branch/commit，并在 require_release_tag=True 时执行准入校验）
    ref_info = await resolve_remote_ref(repo)
    if (
        not force
        and os.path.isfile(tar_path)
        and os.path.isdir(os.path.join(work, ".git"))
        and local
        and local == ref_info["commit"]
    ):
        return {
            "tar_path": tar_path,
            "src_path": work,
            "commit": local,
            "ref": ref_info["ref"],
            "full_ref": ref_info["full_ref"],
            "ref_kind": ref_info["ref_kind"],
            "is_annotated_tag": ref_info["is_annotated_tag"],
            "already_exists": True,
            "updated": False,
        }

    actual, subject, ref_info = await _git_pull(repo, ref_info=ref_info)

    if actual == local and os.path.isfile(tar_path):
        # 即使没有新 commit 也回写一次：描述首行的摘要可能是旧格式（只有 sha）
        # 或压根没有（历史记录），synced_at 也该反映这次同步。
        # 否则「点同步却什么都没变」会让人以为操作没生效。
        if repo.get("id"):
            _record_sync(repo["id"], actual, subject)
        return {
            "tar_path": tar_path,
            "src_path": work,
            "commit": actual,
            "ref": ref_info["ref"],
            "full_ref": ref_info["full_ref"],
            "ref_kind": ref_info["ref_kind"],
            "is_annotated_tag": ref_info["is_annotated_tag"],
            "already_exists": True,
            "updated": False,
        }

    tar_path = await _pack_git(repo)
    if repo.get("id"):
        _record_sync(repo["id"], actual, subject)
    return {
        "tar_path": tar_path,
        "src_path": work,
        "commit": actual,
        "ref": ref_info["ref"],
        "full_ref": ref_info["full_ref"],
        "ref_kind": ref_info["ref_kind"],
        "is_annotated_tag": ref_info["is_annotated_tag"],
        "already_exists": False,
        "updated": actual != local,
    }


# ---------------------------------------------------------------------------
# 双 Git 源（batch_code_source + verifier_code_source）拉取打包与挂载目录隔离
# ---------------------------------------------------------------------------

def _sanitize_slug(raw: str, max_len: int = 32) -> str:
    slug = _SAFE_SLUG_RE.sub("-", (raw or "").strip()).strip("-.")
    return (slug[:max_len] or "src")


def source_cache_key(source: Any, role: str = "batch") -> str:
    """为独立 Git / OBS 代码源生成确定性缓存键，保证同仓不同子目录、tag 与不同 OBS 路径彻底隔离。"""
    spec = _as_dict(source)
    src_type = (spec.get("source_type") or "").strip().lower()
    repo_url = (spec.get("repo_url") or "").strip()
    obs_path = (spec.get("obs_path") or "").strip().rstrip("/")
    if not src_type:
        src_type = SOURCE_OBS if (obs_path and not repo_url) else SOURCE_GIT
    if src_type == SOURCE_OBS or (obs_path and not repo_url):
        obs_ver = (spec.get("obs_version") or spec.get("version") or "").strip()
        repo_id = spec.get("code_repo_id")
        if repo_id in (None, ""):
            repo_id = spec.get("id")
        repo_id_str = str(repo_id).strip() if repo_id not in (None, "") else ""
        digest = hashlib.sha256(
            f"{role}|obs|{obs_path}|{obs_ver}|{repo_id_str}".encode("utf-8")
        ).hexdigest()[:12]
        leaf = _obs_dir_name(obs_path) if obs_path else "obs"
        tag_slug = _sanitize_slug(
            obs_ver or (f"repo{repo_id_str}" if repo_id_str else "obs"), 24
        )
        return f"{_sanitize_slug(leaf)}_{tag_slug}_{digest}"

    raw_ref, _ = extract_source_ref(spec, default_main=True)
    subdir = (spec.get("subdir") or "").strip().strip("/")
    digest = hashlib.sha256(
        f"{role}|{repo_url}|{raw_ref}|{subdir}".encode("utf-8")
    ).hexdigest()[:12]
    leaf = subdir.split("/")[-1] if subdir else (repo_url.rstrip("/").split("/")[-1].removesuffix(".git"))
    return f"{_sanitize_slug(leaf)}_{_sanitize_slug(raw_ref, 24)}_{digest}"


def build_virtual_git_repo(
    source: Any,
    role: str = "batch",
    *,
    db_repo: dict | None = None,
) -> dict:
    """将 GitCodeSourceSpec（可叠加 code_repo_id 底层记录）转为标准 repo 字典。"""
    spec = _as_dict(source)
    base = dict(db_repo) if db_repo else {}
    repo_url = (spec.get("repo_url") or base.get("repo_url") or "").strip()
    obs_path = (spec.get("obs_path") or base.get("obs_path") or "").strip()
    if not repo_url and obs_path:
        src_type = SOURCE_OBS
    else:
        src_type = (spec.get("source_type") or base.get("source_type") or SOURCE_GIT).strip().lower()
    subdir = (
        spec["subdir"].strip().strip("/")
        if spec.get("subdir") not in (None, "")
        else (base.get("subdir") or "").strip().strip("/")
    )
    release_tag = (spec.get("release_tag") or "").strip()
    ref = (spec.get("ref") or "").strip()
    branch = (spec.get("branch") or "").strip()
    if not (release_tag or ref or branch):
        branch = (base.get("branch") or "").strip()
    code_repo_id = spec.get("code_repo_id")
    if code_repo_id in (None, ""):
        code_repo_id = base.get("id")
    obs_version = (spec.get("obs_version") or spec.get("version") or base.get("version") or "").strip()

    merged: dict[str, Any] = {
        "id": None,
        "code_repo_id": code_repo_id,
        "name": f"source_{_sanitize_slug(role, 16)}",
        "source_type": src_type,
        "obs_path": obs_path,
        "obs_version": obs_version,
        "repo_url": repo_url,
        "release_tag": release_tag,
        "ref": ref,
        "branch": branch,
        "subdir": subdir,
        "main_python_file": (spec.get("main_python_file") or base.get("main_python_file") or "").strip(),
        "mount_dir": (spec.get("mount_dir") or "").strip(),
        "require_release_tag": bool(spec.get("require_release_tag", False)),
        "allowed_tag_patterns": spec.get("allowed_tag_patterns"),
        "tar_name": BATCH_TAR_NAME if role == "batch" else VERIFIER_TAR_NAME,
    }
    merged["version"] = source_cache_key(merged, role=role)
    return merged


def resolve_mount_dir(
    mount_dir: str,
    *,
    role: str = "batch",
    workspace: str = "/home/ma-user/workspace",
    sandbox_type: str = "linux",
) -> str:
    """解析并归一化沙箱内代码挂载目录。"""
    default_rel = DEFAULT_BATCH_MOUNT_DIR if role == "batch" else DEFAULT_VERIFIER_MOUNT_DIR
    raw = (mount_dir or "").strip() or default_rel
    PathCls = PureWindowsPath if sandbox_type == "windows" else PurePosixPath
    if ".." in [p for p in raw.replace("\\", "/").split("/") if p]:
        raise ValueError(f"{role} 挂载目录不允许包含 '..': {raw!r}")
    p = PathCls(raw)
    if not p.is_absolute():
        p = PathCls(workspace, raw)
    return str(p)


def validate_isolated_mount_dirs(
    batch_mount_dir: str,
    verifier_mount_dir: str,
    *,
    workspace: str = "/home/ma-user/workspace",
    sandbox_type: str = "linux",
) -> tuple[str, str]:
    """校验批跑与 Verifier 沙箱挂载目录互不冲突（既不相同、也不互为父子目录）。"""
    batch_path = resolve_mount_dir(
        batch_mount_dir, role="batch", workspace=workspace, sandbox_type=sandbox_type
    )
    verifier_path = resolve_mount_dir(
        verifier_mount_dir, role="verifier", workspace=workspace, sandbox_type=sandbox_type
    )
    PathCls = PureWindowsPath if sandbox_type == "windows" else PurePosixPath
    bp = PathCls(batch_path)
    vp = PathCls(verifier_path)
    b_parts = tuple(p.lower() for p in bp.parts) if sandbox_type == "windows" else bp.parts
    v_parts = tuple(p.lower() for p in vp.parts) if sandbox_type == "windows" else vp.parts

    if b_parts == v_parts:
        raise ValueError(f"批跑与 Verifier 沙箱代码目录冲突（相同路径）: {batch_path}")
    if len(b_parts) < len(v_parts) and v_parts[:len(b_parts)] == b_parts:
        raise ValueError(
            f"批跑与 Verifier 沙箱代码目录存在包含关系（{batch_path} 包含 {verifier_path}），违反隔离要求"
        )
    if len(v_parts) < len(b_parts) and b_parts[:len(v_parts)] == v_parts:
        raise ValueError(
            f"批跑与 Verifier 沙箱代码目录存在包含关系（{verifier_path} 包含 {batch_path}），违反隔离要求"
        )
    return batch_path, verifier_path


async def ensure_git_source_ready(
    source: Any,
    *,
    role: str = "batch",
    db_repo: dict | None = None,
    workspace: str = "/home/ma-user/workspace",
    sandbox_type: str = "linux",
    force: bool = False,
    wait_lock: bool = True,
) -> dict:
    """拉取并打包单个独立代码源（支持 branch / tag / annotated tag / commit SHA / subdir / release-tag 准入）。"""
    virtual_repo = build_virtual_git_repo(source, role=role, db_repo=db_repo)
    mount_dir = resolve_mount_dir(
        virtual_repo.get("mount_dir", ""),
        role=role,
        workspace=workspace,
        sandbox_type=sandbox_type,
    )
    fd = await _acquire_repo_lock_async(virtual_repo, blocking=wait_lock)
    try:
        if not is_git(virtual_repo):
            res = await _ensure_repo_ready_locked(virtual_repo, force=force)
            return {
                "role": role,
                "tar_path": res["tar_path"],
                "src_path": res["src_path"],
                "content_dir": content_dir_name(virtual_repo),
                "commit": "",
                "subject": "",
                "ref": "",
                "full_ref": "",
                "ref_kind": SOURCE_OBS,
                "obs_path": virtual_repo.get("obs_path") or "",
                "obs_version": virtual_repo.get("obs_version") or "",
                "code_repo_id": virtual_repo.get("code_repo_id"),
                "cache_key": virtual_repo.get("version") or "",
                "is_annotated_tag": False,
                "subdir": "",
                "mount_dir": mount_dir,
                "already_exists": res["already_exists"],
                "updated": res["updated"],
            }

        ref_info = await resolve_remote_ref(virtual_repo)
        work = _work_root(virtual_repo)
        tar_path = repo_tar_path(virtual_repo)
        local_commit = ""
        if os.path.isdir(os.path.join(work, ".git")):
            rc, out, _ = await _run(
                ["git", "-C", work, "rev-parse", "HEAD^{commit}"],
                timeout=30,
                what="读取本地缓存 commit",
            )
            if rc == 0:
                local_commit = out.strip().lower()

        if not force and local_commit == ref_info["commit"] and os.path.isfile(tar_path):
            return {
                "role": role,
                "tar_path": tar_path,
                "src_path": work,
                "content_dir": content_dir_name(virtual_repo),
                "commit": local_commit,
                "subject": "",
                "ref": ref_info["ref"],
                "full_ref": ref_info["full_ref"],
                "ref_kind": ref_info["ref_kind"],
                "is_annotated_tag": ref_info["is_annotated_tag"],
                "subdir": virtual_repo["subdir"],
                "mount_dir": mount_dir,
                "already_exists": True,
                "updated": False,
            }

        actual, subject, ref_info = await _git_pull(virtual_repo, ref_info=ref_info)
        tar_path = await _pack_git(virtual_repo)
        return {
            "role": role,
            "tar_path": tar_path,
            "src_path": work,
            "content_dir": content_dir_name(virtual_repo),
            "commit": actual,
            "subject": subject,
            "ref": ref_info["ref"],
            "full_ref": ref_info["full_ref"],
            "ref_kind": ref_info["ref_kind"],
            "is_annotated_tag": ref_info["is_annotated_tag"],
            "subdir": virtual_repo["subdir"],
            "mount_dir": mount_dir,
            "already_exists": False,
            "updated": actual != local_commit,
        }
    finally:
        _release_repo_lock(fd)


async def ensure_dual_code_sources_ready(
    *,
    batch_source: Any = None,
    verifier_source: Any = None,
    batch_db_repo: dict | None = None,
    verifier_db_repo: dict | None = None,
    workspace: str = "/home/ma-user/workspace",
    sandbox_type: str = "linux",
    force: bool = False,
    wait_lock: bool = True,
) -> dict:
    """统一准备批跑与 Verifier 双代码源并校验沙箱目录隔离。"""
    batch_spec = _as_dict(batch_source) if batch_source else None
    verifier_spec = _as_dict(verifier_source) if verifier_source else None

    has_verifier = bool(verifier_spec or verifier_db_repo)
    batch_mount_raw = (batch_spec or {}).get("mount_dir") or DEFAULT_BATCH_MOUNT_DIR
    verifier_mount_raw = (verifier_spec or {}).get("mount_dir") or DEFAULT_VERIFIER_MOUNT_DIR

    if has_verifier:
        try:
            batch_mount_dir, verifier_mount_dir = validate_isolated_mount_dirs(
                batch_mount_raw,
                verifier_mount_raw,
                workspace=workspace,
                sandbox_type=sandbox_type,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        batch_mount_dir = resolve_mount_dir(
            batch_mount_raw, role="batch", workspace=workspace, sandbox_type=sandbox_type
        )
        verifier_mount_dir = ""

    batch_result = None
    if batch_spec:
        batch_result = await ensure_git_source_ready(
            batch_spec,
            role="batch",
            db_repo=batch_db_repo,
            workspace=workspace,
            sandbox_type=sandbox_type,
            force=force,
            wait_lock=wait_lock,
        )
    elif batch_db_repo:
        res = await ensure_repo_ready(batch_db_repo, force=force, wait_lock=wait_lock)
        batch_result = {
            "role": "batch",
            "tar_path": res["tar_path"],
            "src_path": res["src_path"],
            "content_dir": content_dir_name(batch_db_repo),
            "commit": res.get("commit", ""),
            "subject": "",
            "ref": res.get("ref", ""),
            "full_ref": res.get("full_ref", ""),
            "ref_kind": res.get("ref_kind", source_type(batch_db_repo)),
            "is_annotated_tag": res.get("is_annotated_tag", False),
            "subdir": (batch_db_repo.get("subdir") or "").strip().strip("/"),
            "mount_dir": batch_mount_dir,
            "already_exists": res["already_exists"],
            "updated": res["updated"],
        }

    verifier_result = None
    if verifier_spec:
        verifier_result = await ensure_git_source_ready(
            verifier_spec,
            role="verifier",
            db_repo=verifier_db_repo,
            workspace=workspace,
            sandbox_type=sandbox_type,
            force=force,
            wait_lock=wait_lock,
        )
    elif verifier_db_repo:
        res = await ensure_repo_ready(verifier_db_repo, force=force, wait_lock=wait_lock)
        verifier_result = {
            "role": "verifier",
            "tar_path": res["tar_path"],
            "src_path": res["src_path"],
            "content_dir": content_dir_name(verifier_db_repo),
            "commit": res.get("commit", ""),
            "subject": "",
            "ref": res.get("ref", ""),
            "full_ref": res.get("full_ref", ""),
            "ref_kind": res.get("ref_kind", source_type(verifier_db_repo)),
            "is_annotated_tag": res.get("is_annotated_tag", False),
            "subdir": (verifier_db_repo.get("subdir") or "").strip().strip("/"),
            "mount_dir": verifier_mount_dir,
            "already_exists": res["already_exists"],
            "updated": res["updated"],
        }

    return {
        "isolated": bool(batch_spec or has_verifier),
        "batch": batch_result,
        "verifier": verifier_result,
        "batch_mount_dir": batch_mount_dir,
        "verifier_mount_dir": verifier_mount_dir,
    }


def repo_status(repo: dict) -> dict:
    """只读磁盘，判断该仓是否已下载 / 已打包。

    git 仓的「已下载」指工作副本存在（src_dir/.repo 里有 .git），
    因为原地更新的产物就是那个工作副本，不再有按 commit 分的内容目录。
    """
    commit = (repo.get("resolved_commit") or "").strip()
    tar_path = repo_tar_path(repo)
    tar_exists = os.path.isfile(tar_path)

    if is_git(repo):
        work = _work_root(repo)
        src_exists = os.path.isdir(os.path.join(work, ".git"))
        src_path = work
    else:
        src_path = content_path(repo)
        src_exists = os.path.isdir(src_path)

    return {
        "downloaded": src_exists,
        "packaged": tar_exists,
        "tar_path": tar_path if tar_exists else None,
        "src_path": src_path if src_exists else None,
        "commit": commit,
        # 只有 git 仓会长时间同步；OBS 的下载/打包是创建实例时顺手做的，
        # 不该在代码仓列表上闪「同步中」。
        "syncing": is_git(repo) and is_syncing(repo),
    }

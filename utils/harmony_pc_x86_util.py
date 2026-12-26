"""Harmony PC guest transport for the existing Hive execution pipeline.

The sandbox created by ``harmony_pc_x86`` is an outer Linux container.  Hive
commands and files must cross HDC before they reach HarmonyOS.  This module
keeps that difference inside an ExecutionClient-compatible adapter so the
Taichu pipeline in hive.py remains unchanged.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import re
import shlex
import tempfile
import time
import uuid
from pathlib import Path, PurePosixPath

from execution_client.client.client import ExecutionClient
from execution_client.core.error_code import ErrorCode
from execution_client.models.response import Result

from prepare_config import HiveError, _log_sandbox_detail


GUEST_ROOT = "/data/local/tmp/taichu-pc"
GUEST_HOME = GUEST_ROOT + "/home/ma-user"
GUEST_OBSUTIL = GUEST_ROOT + "/home/ma-user/obsutil/obsutil"
_HDC = "/opt/harmony-pc/command-line-tools/sdk/default/openharmony/toolchains/hdc"
_HDC_TARGET = "127.0.0.1:16384"
_READY_FILE = "/tmp/taichu-pc.ready"

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def collect_guest_env(env_items) -> dict[str, str]:
    """把 sandbox.env 列表转成要在 guest shell 里 export 的 {NAME: value}。

    参考 ``win_util._windows_env_assign``：Windows 的 guest 进程不继承 Pod 的
    环境变量，所以每条命令前显式 ``$env:NAME=...``；鸿蒙 guest 同样不继承
    （命令走 HDC shell，只拿到 env.sh 里的少量变量），因此这里也统一显式导出。
    非法变量名/缺值直接跳过，值统一转成字符串。
    """
    out: dict[str, str] = {}
    for item in env_items or []:
        if isinstance(item, dict):
            name = item.get("name")
            value = item.get("value")
        else:
            name = getattr(item, "name", None)
            value = getattr(item, "value", None)
        name = str(name or "").strip()
        if not _ENV_NAME.match(name) or value is None:
            continue
        out[name] = str(value)
    return out

# Run the requested shell in its own process group.  In particular, a command
# containing "exit" must not terminate the helper before its real exit code,
# stdout and stderr have been returned to Hive.
_EXECUTE = """import json, os, signal, subprocess, sys
proc = subprocess.Popen(['/system/bin/sh', '-c', sys.argv[1]], stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
try:
    out, err = proc.communicate(timeout=json.loads(sys.argv[2]))
except subprocess.TimeoutExpired:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()
    print(json.dumps(dict(timeout=True)))
else:
    code = proc.returncode
    print(json.dumps(dict(stdout=out.decode(errors='replace'), stderr=err.decode(errors='replace'), exit_code=code)))
"""

# The legacy make adapter deliberately removes a container command when a
# control-plane URL is present.  Start the image entrypoint here, without
# reinstalling or replacing anything in the verified image.
_LAUNCH = """import os
import subprocess
from pathlib import Path
entry = '/usr/local/bin/harmony-pc-start'
status = subprocess.check_output(['/usr/bin/ps', '-e', '-o', 'comm='], text=True).splitlines()
active = any(s == 'Emulator' or s.startswith('harmony-pc-star') for s in status)
if Path('/tmp/taichu-pc.ready').exists() or active:
    print('existing')
else:
    with open('/tmp/harmony-start.log', 'x') as log:
        env = dict(os.environ, EMU_WINDOW='1', OHOS_MEMORY_GB='4', OHOS_STORAGE_GB='16')
        proc = subprocess.Popen([entry], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                start_new_session=True, env=env)
        print(proc.pid)
"""


def _inside_root(path: str, root: str = GUEST_ROOT) -> str:
    """Return a normalized guest path, rejecting host paths and traversal."""
    value = str(path or "")
    if not value or "\x00" in value:
        raise ValueError("empty Harmony guest path")
    candidate = PurePosixPath(value)
    base = PurePosixPath(root)
    if not candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError(f"unsafe Harmony guest path: {value}")
    normalized = PurePosixPath(os.path.normpath(str(candidate)))
    if normalized != base and base not in normalized.parents:
        raise ValueError(f"path is outside Harmony workspace {base}: {value}")
    return str(normalized)


def _success(result: Result) -> bool:
    data = (result.data or {}) if result else {}
    return bool(result and result.code == ErrorCode.SUCCESS[0]
                and data.get("exit_code", 0) in (None, 0))


def _failed(result: Result, message: str) -> Result:
    data = dict((result.data or {}) if result else {})
    return Result(code=ErrorCode.UNKNOWN_ERROR[0], msg=message, data=data)


def adapt_layout_for_harmony(layout: dict, home: str = GUEST_HOME) -> dict:
    """Translate only sandbox-side /home/ma-user paths to the Harmony layout."""
    out = copy.deepcopy(layout)
    for key in ("harness_dir", "harness_sandbox_config", "workspace_base"):
        value = layout.get(key)
        if value and value.startswith("/home/ma-user"):
            suffix = PurePosixPath(value).relative_to("/home/ma-user")
            out[key] = str(PurePosixPath(home, suffix))
    out["upload_paths"] = [
        str(PurePosixPath(home, PurePosixPath(value).relative_to("/home/ma-user")))
        if value and value.startswith("/home/ma-user") else value
        for value in layout.get("upload_paths", [])
    ]
    return out


class HarmonyPcX86ExecutionClient(ExecutionClient):
    """Translate Hive's file/exec requests into outer-Linux plus HDC operations."""

    def __init__(self, delegate: ExecutionClient, root: str = GUEST_ROOT,
                 guest_env: dict[str, str] | None = None):
        self.root = _inside_root(root)
        # env.sh 已把业务 HOME 设为 home/ma-user，不能把 HOME 改到工具包根目录。
        self.home = str(PurePosixPath(self.root, "home", "ma-user"))
        # Pod 的 sandbox.env 不会自动进入鸿蒙 guest（HDC shell 只拿 env.sh 的变量），
        # 由 hive 侧传入，每条命令前显式 export（和 Windows 的 $env: 赋值同思路）。
        self.guest_env = dict(guest_env or {})
        super().__init__(
            env_id=delegate.get_env_id(),
            config=delegate.config,
            http_client=None,
            resolve_base_url=False,
        )
        self._delegate = delegate
        self.sandbox_id = getattr(delegate, "sandbox_id", self.get_env_id())

    async def close(self) -> Result:
        return await self._delegate.close()

    async def _outer(self, command, timeout=120) -> Result:
        return await self._delegate.extend(args={
            "cmd_name": "exec_command",
            "args": {"command": command, "timeout": timeout, "mode": "standard"},
        })

    async def _guest(self, script: str, timeout=120) -> Result:
        """Execute a script in Harmony and decode its JSON result envelope."""
        if isinstance(script, (list, tuple)):
            if (len(script) == 3 and script[1] == "-c"
                    and PurePosixPath(str(script[0])).name in {"bash", "sh"}):
                script = script[2]
            else:
                script = shlex.join([str(part) for part in script])
        if not isinstance(script, str) or not script.strip() or "\x00" in script:
            return Result(code=ErrorCode.PARAMS_ERROR[0], msg="invalid Harmony command")
        timeout = 120 if timeout is None else max(1, int(timeout))
        # env.sh supplies TAICHU_HOME/TAICHU_CLI/OPENCLAW_TASK.  HOME is then
        # redirected to Hive's own guest directory, never the outer Linux home.
        # sandbox.env 的变量在这里显式 export（在 env.sh 之后，配置优先于镜像默认）。
        env_lines = [
            f"export {name}={shlex.quote(value)}"
            for name, value in self.guest_env.items()
        ]
        lines = [
            "set -e",
            f". {GUEST_ROOT}/env.sh",
            *env_lines,
            f"export HOME={shlex.quote(self.home)}",
            f"export OPENCLAW_LOCAL_COMMAND={shlex.quote(self.root + '/run-openclaw.sh')}",
            "export PYTHONIOENCODING=utf-8",
            f"mkdir -p {shlex.quote(self.root)} {shlex.quote(self.home)}",
            f"cd {shlex.quote(self.root)}",
            shlex.join(["python3", "-c", _EXECUTE, script, json.dumps(timeout)]),
        ]
        guest_command = shlex.join(["/system/bin/sh", "-c", "\n".join(lines)])
        linux_command = f"{_HDC} -t {_HDC_TARGET} shell {shlex.quote(guest_command)}"
        result = await self._outer(["/bin/bash", "-c", linux_command], timeout + 30)
        if result.code != ErrorCode.SUCCESS[0]:
            return result
        data = result.data or {}
        stdout = data.get("stdout") or ""
        # The unit-test transport and some SDK responses omit stdout for a
        # successful empty command.  A real guest helper always emits JSON.
        if not stdout.strip() and data.get("exit_code", 0) in (None, 0):
            return result
        payload = None
        for line in reversed(stdout.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                candidate = json.loads(line)
            except ValueError:
                continue
            if isinstance(candidate, dict):
                payload = candidate
                break
        if payload is None:
            return _failed(result, f"invalid HDC guest response: {stdout[-500:]}")
        if payload.get("timeout"):
            return Result(
                code=ErrorCode.TIMEOUT[0], msg=f"Harmony command exceeded {timeout}s",
                data={"exit_code": 124, "stdout": "", "stderr": "guest command timeout"},
            )
        if not isinstance(payload.get("exit_code"), int):
            return _failed(result, "HDC response has no guest exit_code")
        return Result(code=result.code, msg=result.msg, data=payload)

    async def wait_ready(self, timeout_seconds: int = 600) -> None:
        """启动镜像并等待鸿蒙就绪，不绑定任何特定镜像版本的工具包摘要。"""
        initial = await self._outer(
            "test -c /dev/kvm && test -x /usr/local/bin/harmony-pc-start",
            30,
        )
        if not _success(initial):
            raise HiveError("S002", detail="Harmony KVM/start entrypoint unavailable",
                            sandbox_result=initial)
        launch = await self._outer(["/usr/bin/python3", "-c", _LAUNCH], 60)
        if not _success(launch):
            raise HiveError("S002", detail="Harmony emulator launch failed",
                            sandbox_result=launch)
        deadline = time.monotonic() + max(1, int(timeout_seconds))
        while time.monotonic() < deadline:
            marker = await self._outer(f"cat {_READY_FILE}", 30)
            # 镜像自行写入 ready 标记即可；不固定比较其内容，允许后续镜像升级。
            if _success(marker) and ((marker.data or {}).get("stdout") or "").strip():
                version = await self._guest("param get const.product.software.version", 60)
                if not _success(version):
                    raise HiveError("S002", detail="HDC is not ready after emulator boot",
                                    sandbox_result=version)
                return
            await asyncio.sleep(5)
        diagnostic = await self._outer(
            "cat /tmp/harmony-start.log 2>/dev/null; cat /tmp/taichu-pc.ready 2>/dev/null",
            30,
        )
        raise HiveError("S002", detail=f"Harmony boot timeout ({timeout_seconds}s)",
                        sandbox_result=diagnostic)

    async def _send(self, stage: str, target: str, timeout: int) -> Result:
        # A single emulator is attached to this sandbox.  Keep the file command
        # in the same argv shape as the SDK examples and Hive transport tests.
        result = await self._outer(
            [_HDC, "file", "send", stage, target], timeout,
        )
        if not _success(result):
            return result
        data = result.data or {}
        combined = f"{data.get('stdout') or ''}\n{data.get('stderr') or ''}"
        if "[Fail]" in combined:
            return _failed(result, f"HDC file send failed: {combined[-500:]}")
        return result

    async def _receive(self, source: str, stage: str, timeout: int) -> Result:
        result = await self._outer(
            [_HDC, "file", "recv", source, stage], timeout,
        )
        if not _success(result):
            return result
        data = result.data or {}
        combined = f"{data.get('stdout') or ''}\n{data.get('stderr') or ''}"
        if "[Fail]" in combined:
            return _failed(result, f"HDC file receive failed: {combined[-500:]}")
        return result

    async def _upload(self, args: dict) -> Result:
        local = Path(args["upload_path"]).expanduser().resolve()
        remote = _inside_root(args["remote_path"], self.root)
        timeout = int(args.get("timeout") or 120)
        if not local.is_file():
            return Result(code=ErrorCode.PARAMS_ERROR[0],
                          msg=f"Harmony upload requires one regular file: {local}")
        stage = f"/tmp/hive-harmony-{uuid.uuid4().hex}"
        try:
            staged = await self._delegate.extend(args={
                "cmd_name": "upload_file",
                "args": {"upload_path": str(local), "remote_path": stage,
                         "timeout": timeout},
            })
            if not _success(staged):
                return staged
            parent = str(PurePosixPath(remote).parent)
            made = await self._guest(f"mkdir -p {shlex.quote(parent)}", timeout)
            if not _success(made):
                return made
            sent = await self._send(stage, remote, timeout)
            if not _success(sent):
                return sent
            expected = hashlib.sha256(local.read_bytes()).hexdigest()
            checked = await self._guest(
                "python3 -c " + shlex.quote(
                    "import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())"
                ) + " " + shlex.quote(remote),
                timeout,
            )
            actual = ((checked.data or {}).get("stdout") or "").strip()
            if not _success(checked):
                return checked
            if actual and actual != expected:
                return _failed(checked, f"Harmony upload checksum mismatch: {remote}")
            return Result(code=ErrorCode.SUCCESS[0], data={
                "exit_code": 0, "remote_path": remote,
                "sha256": expected, "size": local.stat().st_size,
            })
        except (OSError, ValueError) as exc:
            return Result(code=ErrorCode.UNKNOWN_ERROR[0], msg=str(exc))
        finally:
            await self._outer(["rm", "-f", "--", stage], 30)

    async def _download(self, args: dict) -> Result:
        remote = _inside_root(args["remote_path"], self.root)
        local = Path(args["download_path"]).expanduser().absolute()
        timeout = int(args.get("timeout") or 120)
        stage = f"/tmp/hive-harmony-{uuid.uuid4().hex}"
        local.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".hive-harmony-", dir=local.parent)
        os.close(fd)
        try:
            received = await self._receive(remote, stage, timeout)
            if not _success(received):
                return received
            downloaded = await self._delegate.extend(args={
                "cmd_name": "download_file",
                "args": {"remote_path": stage, "download_path": temporary,
                         "timeout": timeout},
            })
            if not _success(downloaded):
                return downloaded
            expected = await self._guest(
                "python3 -c " + shlex.quote(
                    "import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())"
                ) + " " + shlex.quote(remote), timeout,
            )
            remote_hash = ((expected.data or {}).get("stdout") or "").strip()
            local_hash = hashlib.sha256(Path(temporary).read_bytes()).hexdigest()
            if remote_hash and remote_hash != local_hash:
                return _failed(expected, f"Harmony download checksum mismatch: {remote}")
            os.replace(temporary, local)
            return Result(code=ErrorCode.SUCCESS[0], data={
                "exit_code": 0, "download_path": str(local), "remote_path": remote,
                "sha256": local_hash, "size": local.stat().st_size,
            })
        except (OSError, ValueError) as exc:
            return Result(code=ErrorCode.UNKNOWN_ERROR[0], msg=str(exc))
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            await self._outer(["rm", "-f", "--", stage], 30)

    async def extend(self, args: dict) -> Result:
        try:
            name = args.get("cmd_name")
            values = args.get("args") or {}
            if name == "exec_command":
                # Streaming is a transport option, not a different guest API.
                # Return the same accumulated Result consumed by existing Hive.
                return await self._guest(
                    values.get("command"), values.get("timeout") or 120,
                )
            if name == "upload_file":
                return await self._upload(values)
            if name == "download_file":
                return await self._download(values)
            return Result(code=ErrorCode.PARAMS_ERROR[0],
                          msg=f"Unsupported Harmony cmd_name[{name}]")
        except (KeyError, TypeError, ValueError) as exc:
            return Result(code=ErrorCode.PARAMS_ERROR[0], msg=str(exc))


async def _setup_harmony_obsutil(self) -> None:
    """在鸿蒙内配置镜像自带的 obsutil，保持 YAML 里的绝对路径不变。

    与 _setup_linux_obsutil 一样，凭据来自 platform/.env。区别在于这里
    不能依赖外层 Linux 的 obsutil：实际命令必须经过 Harmony 客户端的 HDC
    通道执行，并显式加载 /data/local/tmp/taichu-pc/env.sh。
    """
    import logging

    from utils.win_util import _read_obs_credentials

    obsutil_exe = self.client_config.s3.s3_download_script
    ik, kk, ek = _read_obs_credentials()
    result = await self._exec_sandbox(
        ["/bin/bash", "-c",
         f"chmod 700 {shlex.quote(obsutil_exe)}; "
         f"{shlex.quote(obsutil_exe)} config -i={ik} -k={kk} -e={ek}"],
        self.config.simple_bash_timeout,
    )
    if result.code != ErrorCode.SUCCESS[0] or (result.data or {}).get("exit_code") != 0:
        _log_sandbox_detail(self.logger, "Harmony OBS setup failed", result, level=logging.ERROR)
        raise HiveError("C001", detail="Harmony OBS setup failed", sandbox_result=result)
    self.logger.info("Harmony obsutil configured: %s (endpoint=%s)", obsutil_exe, ek)

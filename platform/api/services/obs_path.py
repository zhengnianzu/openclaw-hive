"""公共 OBS 路径工具。

约定：数据库与前端表单一律存完整路径（obs://bucket/a/b/c/）；
      写入 harness config.yaml 前必须剥桶名得到相对路径（a/b/c）。

这里只做字符串变换，不涉及网络或文件系统。
"""

import re

# Windows 盘符绝对路径：C:\dir 或 C:/dir
_WIN_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")


def is_local_abs_path(path: str) -> bool:
    """判断是否为沙箱本地绝对路径（Linux 以 / 开头，Windows 以盘符开头）。

    skill_download_path 支持两种形态（见 hive._download_s3_skills）：
    桶内相对路径 → 下载时拼 obs://桶名/前缀；
    沙箱绝对路径 → 沙箱内直接 cp，不经过 OBS。
    """
    p = str(path or "").strip()
    return bool(p) and (p.startswith("/") or bool(_WIN_ABS_RE.match(p)))


def strip_bucket(path: str) -> str:
    """把 obs://bucket/a/b 或 bucket/a/b 或 a/b 归一成 a/b（无首尾斜杠）。

    等价于前端 obsConfig.js 中的 stripBucket，但不依赖运行时桶配置——
    凡是以 obs:// 开头的路径均剥离桶段，其余直接去首尾斜杠。
    """
    p = str(path or "").strip()
    if p.startswith("obs://"):
        # obs://bucket-name/rest/of/path  →  rest/of/path
        p = re.sub(r'^obs://[^/]+/?', '', p)
    return p.strip("/")


def strip_bucket_keep_abs(path: str) -> str:
    """strip_bucket 的技能目录专用变体：沙箱本地绝对路径原样保留。

    strip_bucket 会剥掉首尾斜杠，把 /home/ma-user/skills_library 破坏成
    home/ma-user/skills_library —— 下游 hive 的 is_local（startswith("/")）
    判断随之失效，会被误当成 OBS 桶内前缀去拼 obs://桶名/。
    这里对本地绝对路径只去尾部斜杠，其余路径行为与 strip_bucket 完全一致。
    """
    p = str(path or "").strip()
    if is_local_abs_path(p):
        return p.rstrip("/\\")
    return strip_bucket(p)


def join_bucket(bucket_root: str, rel: str) -> str:
    """把相对路径拼回完整 OBS 路径（结尾带 /）。

    bucket_root 形如 obs://bucket-name/ 或 obs://bucket-name。
    """
    root = bucket_root.rstrip("/") + "/"
    clean = rel.strip("/")
    return root + (clean + "/" if clean else "")

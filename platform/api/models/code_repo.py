from pydantic import BaseModel, model_validator
from typing import List, Optional


def _validate_relative_subpath(value: str, field_name: str) -> str:
    cleaned = (value or "").strip().strip("/")
    if not cleaned:
        return ""
    parts = [p for p in cleaned.replace("\\", "/").split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ValueError(f"{field_name} 不允许包含 '.' 或 '..' 路径穿越段: {value!r}")
    return "/".join(parts)


class GitCodeSourceSpec(BaseModel):
    """独立的 Git 代码源声明（用于 batch_code_source / verifier_code_source）。

    支持两种指定方式：
      1. 直接指定 repo_url + ref/release_tag/branch + 可选 subdir；
      2. 通过 code_repo_id 引用 platform.db 中已登记的代码仓（可叠加覆盖
         ref/release_tag/subdir/require_release_tag/mount_dir）。
    """
    source_type: str = "git"
    repo_url: str = ""
    # Git 引用：支持分支名、tag 名、refs/tags/<tag>、refs/heads/<branch> 或完整 40 位 commit SHA。
    ref: str = ""
    # 显式指定 release-tag（优先级高于 ref/branch，强制按 refs/tags/ 解析）。
    release_tag: str = ""
    # 向后兼容字段：与 ref 等价（优先级低于 release_tag 与 ref）。
    branch: str = ""
    # 仓内子目录；空 = 仓根。
    subdir: str = ""
    # 可选：引用已登记的 code_repos.id
    code_repo_id: Optional[int] = None
    # 可选：覆盖主入口脚本（仅批跑源有效）
    main_python_file: str = ""
    # 可选：沙箱内挂载目录（相对 workspace 或绝对路径；留空由角色默认 code/batch 或 code/verifier）
    mount_dir: str = ""
    # B3：开启 SIT 认证 release-tag 准入校验（如 Agent 质检节点或严格发布门禁）
    require_release_tag: bool = False
    # 可选：节点/源级覆盖 release-tag 正则白名单
    allowed_tag_patterns: Optional[List[str]] = None

    @model_validator(mode="after")
    def _normalize_and_check(self):
        self.source_type = (self.source_type or "git").strip().lower()
        if self.source_type not in ("git", "obs"):
            raise ValueError("source_type 只能是 git 或 obs")
        self.repo_url = (self.repo_url or "").strip()
        self.ref = (self.ref or "").strip()
        self.release_tag = (self.release_tag or "").strip()
        self.branch = (self.branch or "").strip()
        self.subdir = _validate_relative_subpath(self.subdir, "subdir")
        self.main_python_file = (self.main_python_file or "").strip()
        self.mount_dir = (self.mount_dir or "").strip()
        if self.mount_dir:
            norm_parts = [p for p in self.mount_dir.replace("\\", "/").split("/") if p]
            if any(p == ".." for p in norm_parts):
                raise ValueError(f"mount_dir 不允许包含 '..' 路径穿越段: {self.mount_dir!r}")
        if self.allowed_tag_patterns is not None:
            self.allowed_tag_patterns = [
                str(p).strip() for p in self.allowed_tag_patterns if str(p).strip()
            ]
        if self.source_type == "git" and not self.repo_url and self.code_repo_id is None:
            raise ValueError("Git 代码源必须填写 repo_url 或 code_repo_id")
        return self


class ReleaseTagAdmissionRequest(BaseModel):
    """SIT 认证 release-tag 准入校验请求。"""
    repo_url: str
    ref: str = ""
    release_tag: str = ""
    branch: str = ""
    subdir: str = ""
    require_release_tag: bool = True
    allowed_tag_patterns: Optional[List[str]] = None


class ReleaseTagAdmissionResponse(BaseModel):
    """SIT 认证 release-tag 准入校验结果。"""
    allowed: bool
    enforced: bool
    tag: str = ""
    full_ref: str = ""
    commit: str = ""
    tag_object_sha: str = ""
    is_annotated: bool = False
    matched_pattern: str = ""
    reason: str = ""


class CodeRepoCreate(BaseModel):
    name: str
    # 来源：obs(默认) = 填 obs_path 由 obsutil 拉；git = 填 repo_url/branch(或 ref/release_tag) 由平台 clone。
    source_type: str = "obs"
    obs_path: str = ""
    repo_url: str = ""
    branch: str = ""
    # 兼容新口径：支持直接传 ref 或 release_tag，落库时自动归一到 branch 列（零 DB 迁移）。
    ref: str = ""
    release_tag: str = ""
    # 开启后在创建阶段即校验 tag 符合 release-tag 命名规范（远端存在性在同步/探测时校验）。
    require_release_tag: bool = False
    allowed_tag_patterns: Optional[List[str]] = None
    # 仓内子目录；空 = 仓根。只对 git 来源有意义。
    subdir: str = ""
    version: str = "v1"
    description: str = ""
    main_python_file: str = "harness_automation.py"
    tag: str = ""
    # 全局默认代码仓(唯一): 高级配置选完 harness 后自动填入
    is_default: bool = False

    @model_validator(mode="after")
    def _check_source(self):
        """按来源校验必填项，并把 source_type / branch(ref/release_tag) 归一化。

        放在模型里而不是 router：创建接口和将来可能的批量导入都该走同一套判据。
        """
        self.source_type = (self.source_type or "obs").strip().lower()
        if self.source_type not in ("obs", "git"):
            raise ValueError("source_type 只能是 obs 或 git")
        self.subdir = _validate_relative_subpath(self.subdir, "subdir")
        if self.source_type == "git":
            if not (self.repo_url or "").strip():
                raise ValueError("Git 来源必须填写仓库地址")
            release_tag = (self.release_tag or "").strip()
            ref = (self.ref or "").strip()
            branch = (self.branch or "").strip()
            if release_tag:
                # 显式 release_tag：强制带上 refs/tags/ 前缀存库，后续解析不退回 refs/heads/
                if release_tag.startswith("refs/"):
                    self.branch = release_tag
                else:
                    self.branch = f"refs/tags/{release_tag}"
            elif ref:
                self.branch = ref
            elif branch:
                self.branch = branch
            elif self.require_release_tag:
                raise ValueError("开启 release-tag 准入校验时必须填写 release_tag")
            else:
                # 缺省补 main：绝大多数仓是它，让用户少填一格。
                self.branch = "main"
        elif not (self.obs_path or "").strip():
            raise ValueError("OBS 来源必须填写 OBS 路径")
        return self


class CodeRepoUpdate(BaseModel):
    # 没有 name / version —— 下载目录 code/src/{name}/{version} 与 tar 路径都由它们
    # 拼成（instances.py 生成实例配置时），改了会让已打包的 tar 对不上。
    #
    # 同理没有 source_type：切换来源会让已打包产物与目录规则对不上
    # （obs 不带 commit 层、git 带），要换来源应当新建一条记录。
    obs_path: Optional[str] = None
    repo_url: Optional[str] = None
    branch: Optional[str] = None
    ref: Optional[str] = None
    release_tag: Optional[str] = None
    subdir: Optional[str] = None
    description: Optional[str] = None
    main_python_file: Optional[str] = None
    tag: Optional[str] = None
    is_default: Optional[bool] = None
    # 创建页可见性开关: 停用后高级配置下拉不再列出(存量实例引用不受影响)
    enabled: Optional[bool] = None

    @model_validator(mode="after")
    def _normalize_ref(self):
        if self.subdir is not None:
            self.subdir = _validate_relative_subpath(self.subdir, "subdir")
        if self.release_tag is not None and self.release_tag.strip():
            rt = self.release_tag.strip()
            self.branch = rt if rt.startswith("refs/") else f"refs/tags/{rt}"
        elif self.ref is not None and self.branch is None:
            self.branch = self.ref.strip()
        return self


class CodeRepoInfo(BaseModel):
    id: int
    name: str
    source_type: str = "obs"
    obs_path: str = ""
    repo_url: str = ""
    branch: str = ""
    subdir: str = ""
    resolved_commit: str = ""
    synced_at: Optional[str] = None
    # 此刻是否有同步在跑（由同步锁的占用状态推出）。只对 git 来源有意义。
    syncing: bool = False
    version: str
    description: str = ""
    main_python_file: str = "harness_automation.py"
    tag: str = ""
    is_default: bool = False
    enabled: bool = True
    created_at: str
    created_by: str = ""


class CodeRepoTagCreate(BaseModel):
    name: str


class CodeRepoTagInfo(BaseModel):
    id: int
    name: str
    created_at: str
    created_by: str = ""

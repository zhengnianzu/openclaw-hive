// HIVE 配置模板（config_templates）结构化配置纯逻辑辅助函数（TEAM-277 / TEAM-286 / TEAM-338）
// 保持纯 ESM 零 DOM/Vue 依赖，便于 Node 离线单测直接覆盖。
//
// TEAM-338（方案 B）后端契约说明：
// 1. 容器镜像：模板仅存储已登记镜像的 address；后端 api/routers/images.py 明确地址不可变且作为唯一引用键。
// 2. 运行方式二选一互斥：
//    - 模式 A（image_entrypoint / 镜像内置入口）：node.image + node.entrypoint，保存时严格清空 node.code = {}。
//    - 模式 B（code_repo / 挂载已登记代码仓）：node.image（可继承模板默认）+ node.code.code_repo_id，
//      保存时严格清空 node.entrypoint = ''（后端 chains.py:926 & code_repo_sync.py:1559 会从 code_repos 表
//      自动读取已登记代码仓的 source_type / repo_url / obs_path / branch / subdir / main_python_file，
//      chain_hive_sandbox.py 缺省回退 harness_automation.py，因此代码仓模式不需要也不允许共存镜像 entrypoint）。
// 3. 存量兼容：历史未登记镜像、历史停用镜像/代码仓、历史裸配 Git/OBS 代码仓、以及历史同时混存 entrypoint 与 code
//    的模板，加载时不静默丢失、不报错，给出清晰只读兼容提示，按当前选定模式安全保存。

import { validateArchiveTargetPath } from './chainHelpers.js'

export const PRESET_TEMPLATE_TAGS = ['前端', '搜索', '代码', '金融', '通用', '多模态', '工具调用']

export const DEFAULT_QC_REPO_URL = 'https://git.example.com/team/general-agent.git'
export const DEFAULT_QC_SUBDIR = 'modules/03-trajectory-qa/qc_scripts'
export const DEFAULT_TEMPLATE_TIMEOUT_SECONDS = 35400
export const DEFAULT_NODE_CONCURRENCY = 4

export const NODE_RUN_MODE_IMAGE_ENTRYPOINT = 'image_entrypoint'
export const NODE_RUN_MODE_CODE_REPO = 'code_repo'

export const NODE_RUN_MODE_OPTIONS = [
  {
    value: NODE_RUN_MODE_IMAGE_ENTRYPOINT,
    label: '镜像内置入口',
    shortDesc: '容器镜像已内置执行代码与入口脚本，不挂载外部代码仓',
  },
  {
    value: NODE_RUN_MODE_CODE_REPO,
    label: '挂载已登记代码仓',
    shortDesc: '基于基础镜像挂载「代码管理」已登记代码仓，自动使用该仓入口文件',
  },
]

// 与后端 api/services/code_repo_sync.py DEFAULT_RELEASE_TAG_PATTERNS 保持一致
const RELEASE_TAG_PATTERNS = [
  /^release-[A-Za-z0-9][A-Za-z0-9._/-]*$/,
  /^v\d+(?:\.\d+)*(?:[-._+][A-Za-z0-9._-]+)?$/,
]

export const NODE_EXECUTION_MODES = [
  { value: '', label: '自动（默认生产，链尾自动挂质检）' },
  { value: 'produce_and_verify', label: '生产 + 原沙箱质检 (produce_and_verify)' },
  { value: 'produce_only', label: '纯生产 (produce_only)' },
  { value: 'verify_only', label: '独立质检节点 (verify_only)' },
]

export const RUNNER_MODE_OPTIONS = [
  { value: 'auto', label: 'auto（自动选择后端）' },
  { value: 'hive_sandbox', label: 'hive_sandbox（HIVE 集群沙箱）' },
  { value: 'local_sandbox', label: 'local_sandbox（本地隔离沙箱）' },
]

export const TEMPLATE_SPECIALTY_OPTIONS = [
  { value: '', label: '自动（按默认标签推断）' },
  { value: 'general', label: 'General 通用' },
  { value: 'frontend', label: 'Frontend 前端' },
  { value: 'search', label: 'Search 搜索' },
  { value: 'finance', label: 'Finance 金融' },
]

export const TEMPLATE_ARCHIVE_MODE_OPTIONS = [
  { value: 'auto_streaming', label: '自动流式微批归档（全链通过自动写 uuid_map + 结束兜底）' },
  { value: 'manual', label: '手动触发归档（由批次详情页一键触发）' },
]

export const TEMPLATE_PRODUCE_DRIVER_OPTIONS = [
  { value: 'auto', label: 'auto（集群真跑 / 本地占位）' },
  { value: 'harness_automation', label: 'harness_automation（真实批跑驱动）' },
  { value: 'openclaw', label: 'openclaw（真实 OpenClaw 生产）' },
  { value: 'claude-code', label: 'claude-code（真实 Claude Code 生产）' },
  { value: 'dsh', label: 'dsh（真实 DSH 生产）' },
  { value: 'lego', label: 'lego（真实 Lego/DSH 生产）' },
  { value: 'placeholder', label: 'placeholder（确定性占位）' },
]

export const TEMPLATE_OBS_UPLOAD_OPTIONS = [
  { value: 'auto', label: 'auto（hive_sandbox 自动必传）' },
  { value: 'required', label: 'required（强制上传 OBS 并校验）' },
  { value: 'best_effort', label: 'best_effort（尽力上传 OBS）' },
  { value: 'disabled', label: 'disabled（仅写本地镜像盘）' },
]

export const NODE_HARNESS_OPTIONS = [
  'dsh',
  'lego',
  'claude-code',
  'openclaw',
  'openclaw-tui',
  'hermes',
  'jiuwenswarm-dev',
  'jiuwenswarm-xiaoyi',
  'openjiuwen',
  'opencode',
  'codex',
  'pi',
  'grok',
  'taichu',
  'general',
]

function _trim(val) {
  return String(val ?? '').trim()
}

function _optPositiveInt(val) {
  if (val === null || val === undefined || val === '' || val === 0 || val === '0') return null
  const num = Number(val)
  return Number.isInteger(num) && num > 0 ? num : null
}

export function hasRegisteredCodeRepo(code) {
  if (!code || typeof code !== 'object') return false
  return _optPositiveInt(code.code_repo_id) !== null
}

export function hasLegacyRawCodeFields(code) {
  if (!code || typeof code !== 'object') return false
  return Boolean(
    _trim(code.repo_url) ||
    _trim(code.git_repo) ||
    _trim(code.tag) ||
    _trim(code.release_tag) ||
    _trim(code.branch) ||
    _trim(code.ref) ||
    _trim(code.obs_path),
  )
}

export function hasAnyCodeRepoConfig(code) {
  return hasRegisteredCodeRepo(code) || hasLegacyRawCodeFields(code)
}

export function extractLegacyRawCodeSnapshot(rawCode) {
  if (!rawCode || typeof rawCode !== 'object' || !hasLegacyRawCodeFields(rawCode)) return null
  const repoUrl = _trim(rawCode.repo_url || rawCode.git_repo)
  const obsPath = _trim(rawCode.obs_path)
  const rawType = _trim(rawCode.source_type).toLowerCase()
  const sourceType = rawType === 'obs' || (!repoUrl && obsPath) ? 'obs' : 'git'
  return {
    source_type: sourceType,
    repo_url: repoUrl,
    branch: _trim(rawCode.branch),
    tag: _trim(rawCode.tag || rawCode.release_tag),
    ref: _trim(rawCode.ref),
    subdir: _trim(rawCode.subdir),
    obs_path: obsPath,
    require_release_tag: Boolean(rawCode.require_release_tag),
  }
}

export function extractReleaseTagFromRepoBranch(branchValue) {
  const raw = _trim(branchValue)
  if (!raw) return ''
  if (raw.startsWith('refs/heads/')) return ''
  const stripped = raw.startsWith('refs/tags/') ? raw.slice('refs/tags/'.length) : raw
  if (!stripped || stripped.endsWith('^{}') || /\s/.test(stripped)) return ''
  return RELEASE_TAG_PATTERNS.some((re) => re.test(stripped)) ? stripped : ''
}

export function inferNodeRunMode(rawNode) {
  const node = rawNode && typeof rawNode === 'object' ? rawNode : {}
  const explicitMode = _trim(node.run_mode)
  const rawCode = node.code && typeof node.code === 'object' ? node.code : {}
  const legacyCode = node.legacy_code && typeof node.legacy_code === 'object' ? node.legacy_code : null
  const hasCode = hasAnyCodeRepoConfig(rawCode) || hasLegacyRawCodeFields(legacyCode)
  const entry = _trim(node.entrypoint)
  const hasLegacyRaw = !hasRegisteredCodeRepo(rawCode) && (hasLegacyRawCodeFields(rawCode) || hasLegacyRawCodeFields(legacyCode))

  const runMode =
    explicitMode === NODE_RUN_MODE_IMAGE_ENTRYPOINT || explicitMode === NODE_RUN_MODE_CODE_REPO
      ? explicitMode
      : (hasCode ? NODE_RUN_MODE_CODE_REPO : NODE_RUN_MODE_IMAGE_ENTRYPOINT)

  const hasLegacyMixedConflict =
    node.legacy_mixed_conflict !== undefined
      ? Boolean(node.legacy_mixed_conflict)
      : Boolean(hasCode && entry)

  const legacyMixedEntrypoint =
    node.legacy_mixed_entrypoint !== undefined
      ? _trim(node.legacy_mixed_entrypoint)
      : (hasLegacyMixedConflict ? entry : '')

  return {
    runMode,
    hasCode,
    hasLegacyRaw,
    hasLegacyMixedConflict,
    legacyMixedEntrypoint,
  }
}

export function inspectRegisteredImageState(imageAddress, imageList = [], { loaded = true } = {}) {
  const addr = _trim(imageAddress)
  if (!addr) {
    return { kind: 'empty', address: '', image: null, warning: '' }
  }
  const list = Array.isArray(imageList) ? imageList : []
  const matched = list.find((img) => _trim(img?.address) === addr) || null
  if (matched) {
    if (matched.enabled === false) {
      return {
        kind: 'registered_disabled',
        address: addr,
        image: matched,
        warning: `该镜像「${matched.name || addr}」已在镜像管理中停用，建议改选已启用镜像；暂不修改保存仍保持兼容。`,
      }
    }
    return { kind: 'registered_enabled', address: addr, image: matched, warning: '' }
  }
  if (!loaded) {
    return { kind: 'loading', address: addr, image: null, warning: '' }
  }
  return {
    kind: 'unregistered_legacy',
    address: addr,
    image: null,
    warning: '历史未登记镜像，建议改选「镜像管理」中已登记镜像（未修改时保存保持兼容，不会丢失原配置）。',
  }
}

export function formatRegisteredCodeRepoSummary(repo) {
  if (!repo || typeof repo !== 'object') return null
  const isGit = _trim(repo.source_type || 'obs').toLowerCase() === 'git'
  const commit = _trim(repo.resolved_commit)
  return {
    id: _optPositiveInt(repo.id),
    name: _trim(repo.name),
    version: _trim(repo.version),
    sourceType: isGit ? 'git' : 'obs',
    sourceLabel: isGit ? 'Git' : 'OBS',
    locationLabel: isGit ? '仓库地址' : 'OBS 路径',
    locationValue: isGit ? (_trim(repo.repo_url) || '—') : (_trim(repo.obs_path) || '—'),
    branchOrRef: isGit ? (_trim(repo.branch) || 'main') : '',
    shortCommit: commit ? commit.slice(0, 8) : '',
    subdirDisplay: _trim(repo.subdir) || (isGit ? '仓库根目录' : '—'),
    entrypointDisplay: _trim(repo.main_python_file) || 'harness_automation.py',
    tag: _trim(repo.tag),
    isDefault: Boolean(repo.is_default),
    enabled: repo.enabled !== false,
    releaseTagCandidate: isGit ? extractReleaseTagFromRepoBranch(repo.branch) : '',
  }
}

export function inspectRegisteredCodeRepoState(
  codeOrRepoId,
  codeRepoList = [],
  { loaded = true, legacyCode = null } = {},
) {
  const list = Array.isArray(codeRepoList) ? codeRepoList : []
  const isObj = Boolean(codeOrRepoId && typeof codeOrRepoId === 'object')
  const repoId = isObj ? _optPositiveInt(codeOrRepoId.code_repo_id) : _optPositiveInt(codeOrRepoId)
  const legacySnapshot =
    extractLegacyRawCodeSnapshot(legacyCode) ||
    (isObj ? extractLegacyRawCodeSnapshot(codeOrRepoId) : null)

  if (repoId !== null) {
    const matched = list.find((r) => Number(r?.id) === repoId) || null
    const hasRedundantBareFields = Boolean(legacySnapshot)
    if (matched) {
      const summary = formatRegisteredCodeRepoSummary(matched)
      const releaseTagCandidate = summary?.releaseTagCandidate || ''
      if (matched.enabled === false) {
        return {
          kind: 'registered_disabled',
          repoId,
          repo: matched,
          summary,
          legacySnapshot,
          hasRedundantBareFields,
          releaseTagCandidate,
          canRequireReleaseTag: Boolean(releaseTagCandidate),
          warning: `该代码仓「${matched.name} / ${matched.version}」已在代码管理中停用，建议改选已启用代码仓；暂不修改保存仍保持兼容。`,
        }
      }
      return {
        kind: 'registered_enabled',
        repoId,
        repo: matched,
        summary,
        legacySnapshot,
        hasRedundantBareFields,
        releaseTagCandidate,
        canRequireReleaseTag: Boolean(releaseTagCandidate),
        warning: hasRedundantBareFields
          ? '已关联「代码管理」已登记代码仓，保存时将自动清理历史冗余的手填 Git 字段。'
          : '',
      }
    }
    if (!loaded) {
      return {
        kind: 'loading',
        repoId,
        repo: null,
        summary: null,
        legacySnapshot,
        hasRedundantBareFields,
        releaseTagCandidate: '',
        canRequireReleaseTag: false,
        warning: '',
      }
    }
    return {
      kind: 'registered_missing',
      repoId,
      repo: null,
      summary: null,
      legacySnapshot,
      hasRedundantBareFields,
      releaseTagCandidate: '',
      canRequireReleaseTag: false,
      warning: `历史引用的已登记代码仓 #${repoId} 在「代码管理」中不存在，建议改选已登记代码仓。`,
    }
  }

  if (legacySnapshot) {
    const canRequire =
      legacySnapshot.source_type === 'git' &&
      Boolean(extractReleaseTagFromRepoBranch(legacySnapshot.tag || legacySnapshot.ref))
    return {
      kind: 'legacy_raw',
      repoId: null,
      repo: null,
      summary: null,
      legacySnapshot,
      hasRedundantBareFields: false,
      releaseTagCandidate: extractReleaseTagFromRepoBranch(legacySnapshot.tag || legacySnapshot.ref),
      canRequireReleaseTag: canRequire,
      warning:
        '历史模板使用裸配 Git/OBS 代码仓（未关联「代码管理」）。建议在上方下拉改选已登记代码仓；暂不更换时直接保存仍只读保留原配置以免模板受损。',
    }
  }

  return {
    kind: 'empty',
    repoId: null,
    repo: null,
    summary: null,
    legacySnapshot: null,
    hasRedundantBareFields: false,
    releaseTagCandidate: '',
    canRequireReleaseTag: false,
    warning: '',
  }
}

export function getNodeAdvancedOverrides(node, codeRepoList = []) {
  if (!node || typeof node !== 'object') {
    return { count: 0, items: [], hasOverrides: false }
  }
  const items = []
  if (_trim(node.harness_type)) items.push(`Harness: ${_trim(node.harness_type)}`)
  if (_trim(node.queue_id)) items.push(`队列: ${_trim(node.queue_id)}`)
  if (_optPositiveInt(node.sandbox_config_id) !== null) items.push(`沙箱 #${Number(node.sandbox_config_id)}`)
  const conc = Number(node.max_concurrency)
  if (Number.isFinite(conc) && conc > 0 && conc !== DEFAULT_NODE_CONCURRENCY) {
    items.push(`并发 ${conc}`)
  }
  const timeout = _optPositiveInt(node.timeout_seconds)
  if (timeout !== null) items.push(`超时 ${timeout}s`)
  const driver = _trim(node.produce_driver).toLowerCase()
  if (driver && driver !== 'auto') items.push(`驱动: ${driver}`)
  const obsUp = _trim(node.obs_upload_mode).toLowerCase()
  if (obsUp && obsUp !== 'auto') items.push(`OBS: ${obsUp}`)
  if (node.has_qc_override) items.push('节点质检覆写')

  if (node.run_mode === NODE_RUN_MODE_CODE_REPO) {
    const hasRepoId = hasRegisteredCodeRepo(node.code)
    if (hasRepoId && _trim(node.code?.subdir)) {
      items.push(`子目录覆写: ${_trim(node.code.subdir)}`)
    }
    if (hasRepoId && node.code?.require_release_tag) {
      const repoState = inspectRegisteredCodeRepoState(node.code, codeRepoList, { loaded: false })
      items.push(repoState.releaseTagCandidate ? `强校验 ${repoState.releaseTagCandidate}` : '强校验 tag')
    }
  }

  return {
    count: items.length,
    items,
    hasOverrides: items.length > 0,
  }
}

export function createEmptyQcConfig(overrides = {}) {
  return {
    enabled: false,
    repo_url: '',
    tag: '',
    subdir: '',
    entrypoint: '',
    qc_pipeline: '',
    require_release_tag: false,
    enable_rules: true,
    enable_model_qc: false,
    enable_step_mask: false,
    enable_format_filter: false,
    frontend: false,
    workers: 2,
    min_turns: 1,
    ...overrides,
  }
}

export function createEmptyArchiveConfig(overrides = {}) {
  return {
    enabled: false,
    mode: 'manual',
    target_obs_path: '',
    micro_batch_size: 20,
    allow_override_at_archive: true,
    upload_to_obs: true,
    ...overrides,
  }
}

function hydrateCode(raw) {
  const src = raw && typeof raw === 'object' ? raw : {}
  const repoId = _optPositiveInt(src.code_repo_id)
  const legacySnapshot = extractLegacyRawCodeSnapshot(src)
  // 当历史模板仅保存了裸 Git/OBS（无 code_repo_id）时，把原裸配完整保存在 legacy_code 只读快照，
  // code.subdir / code.require_release_tag 保持干净默认值，避免用户改选已登记代码仓时旧 subdir 串味。
  return {
    code: {
      source_type: _trim(src.source_type || (legacySnapshot?.source_type || 'git')) || 'git',
      code_repo_id: repoId,
      repo_url: repoId !== null ? '' : (legacySnapshot?.repo_url || ''),
      branch: repoId !== null ? '' : (legacySnapshot?.branch || ''),
      tag: repoId !== null ? _trim(src.tag || src.release_tag) : (legacySnapshot?.tag || ''),
      ref: repoId !== null ? '' : (legacySnapshot?.ref || ''),
      subdir: repoId !== null ? _trim(src.subdir) : '',
      obs_path: repoId !== null ? '' : (legacySnapshot?.obs_path || ''),
      require_release_tag: repoId !== null ? Boolean(src.require_release_tag) : false,
    },
    legacy_code: legacySnapshot,
  }
}

export function createEmptyPipelineNode(index = 0, overrides = {}) {
  const num = index + 1
  const rawCode = overrides.code && typeof overrides.code === 'object' ? overrides.code : {}
  const hydratedCode = hydrateCode(rawCode)
  const legacyCode =
    overrides.legacy_code !== undefined
      ? overrides.legacy_code
      : hydratedCode.legacy_code
  const baseNode = {
    node_id: `stage-${num}`,
    name: `阶段 ${num}`,
    order: index,
    execution_mode: '',
    harness_type: '',
    image: '',
    code: hydratedCode.code,
    legacy_code: legacyCode,
    entrypoint: '',
    queue_id: '',
    max_concurrency: DEFAULT_NODE_CONCURRENCY,
    sandbox_config_id: null,
    timeout_seconds: null,
    produce_driver: 'auto',
    harness_config_id: null,
    obs_upload_mode: 'auto',
    scheme_preset: '',
    has_qc_override: false,
    qc_override: createEmptyQcConfig(),
    ...overrides,
    code: hydratedCode.code,
    legacy_code: legacyCode,
  }
  const inferred = inferNodeRunMode(baseNode)
  return {
    ...baseNode,
    run_mode: inferred.runMode,
    legacy_mixed_conflict: inferred.hasLegacyMixedConflict,
    legacy_mixed_entrypoint: inferred.legacyMixedEntrypoint,
  }
}

export function createEmptyTemplateForm() {
  return {
    name: '默认配置',
    description: '',
    harness_type: 'openclaw',
    image_name: '',
    code_repo_id: null,
    pipeline_config: {
      enabled: null,
      topology: 'linear',
      runner_mode: 'auto',
      specialty: '',
      nodes: [],
    },
    qc_config: createEmptyQcConfig(),
    archive_config: createEmptyArchiveConfig(),
    tags: [],
    model_config: {
      main: { model_name: '', url: '', invite_code: 'pangu', secret_ref: '' },
      evaluator: { model_name: '', url: '', invite_code: '', secret_ref: '' },
      user: { model_name: '', url: '', invite_code: '', secret_ref: '' },
      qc: { model_name: '', url: '', invite_code: '', secret_ref: '' },
    },
    harness_config: {
      harness_type: 'openclaw',
      harness_config_id: null,
      harness_config_version_id: null,
      model_api_type: '',
      sandbox_config_id: null,
      queue_id: '',
      concurrent_num: null,
      timeout_seconds: null,
      produce_driver: 'auto',
      obs_upload_mode: 'auto',
      scheme_preset: '',
      extra_params: {},
    },
  }
}

export function movePipelineNode(nodes, index, delta) {
  const list = Array.isArray(nodes) ? [...nodes] : []
  const target = index + delta
  if (index < 0 || index >= list.length || target < 0 || target >= list.length) {
    return list
  }
  const tmp = list[index]
  list[index] = list[target]
  list[target] = tmp
  return list.map((node, idx) => ({ ...node, order: idx }))
}

export function normalizeTagList(rawTags) {
  const list = Array.isArray(rawTags)
    ? rawTags
    : String(rawTags || '').split(/[,，;\n]+/)
  const out = []
  const seen = new Set()
  for (const item of list) {
    const clean = String(item || '').trim()
    if (!clean || seen.has(clean)) continue
    seen.add(clean)
    out.push(clean)
  }
  return out
}

function hydrateQc(raw) {
  const src = raw && typeof raw === 'object' ? raw : {}
  const repoUrl = String(src.repo_url || '').trim()
  const tag = String(src.tag || src.release_tag || '').trim()
  const entrypoint = String(src.entrypoint || '').trim()
  const qcPipeline = String(src.qc_pipeline || src.pipeline || '').trim()
  const enabled = src.enabled !== undefined ? Boolean(src.enabled) : Boolean(repoUrl || tag || entrypoint || qcPipeline)
  return createEmptyQcConfig({
    enabled,
    repo_url: repoUrl,
    tag,
    subdir: String(src.subdir || ''),
    entrypoint,
    qc_pipeline: qcPipeline,
    require_release_tag: Boolean(src.require_release_tag),
    enable_rules: src.enable_rules !== undefined ? Boolean(src.enable_rules) : true,
    enable_model_qc: Boolean(src.enable_model_qc),
    enable_step_mask: Boolean(src.enable_step_mask),
    enable_format_filter:
      src.enable_format_filter !== undefined && src.enable_format_filter !== null
        ? Boolean(src.enable_format_filter)
        : Boolean(src.enable_step_mask),
    frontend: Boolean(src.frontend),
    workers: Math.max(1, Math.min(64, Number(src.workers) || 2)),
    min_turns: Math.max(1, Math.min(1000, Number(src.min_turns) || 1)),
  })
}

function hydrateArchive(raw) {
  const src = raw && typeof raw === 'object' ? raw : {}
  const enabled = Boolean(src.enabled)
  const rawMode = String(src.mode || '').trim().toLowerCase()
  const mode =
    rawMode === 'auto_streaming' || rawMode === 'streaming'
      ? 'auto_streaming'
      : rawMode === 'manual'
        ? 'manual'
        : enabled
          ? 'auto_streaming'
          : 'manual'
  return createEmptyArchiveConfig({
    enabled,
    mode,
    target_obs_path: String(src.target_obs_path || src.target_obs_uri || src.archive_target || '').trim(),
    micro_batch_size: Math.max(1, Math.min(5000, Number(src.micro_batch_size) || 20)),
    allow_override_at_archive:
      src.allow_override_at_archive !== undefined ? Boolean(src.allow_override_at_archive) : true,
    upload_to_obs: src.upload_to_obs !== undefined ? Boolean(src.upload_to_obs) : true,
  })
}

export function hydrateTemplateToForm(row) {
  const base = createEmptyTemplateForm()
  if (!row || typeof row !== 'object') return base

  const harnessType = String(row.harness_type || row.harness_config?.harness_type || 'openclaw')
  const rawPipe = row.pipeline_config && typeof row.pipeline_config === 'object' ? row.pipeline_config : {}
  const rawNodes = Array.isArray(rawPipe.nodes) ? rawPipe.nodes : []
  const nodes = rawNodes.map((n, idx) => {
    const qcOvRaw = n && n.qc_override && typeof n.qc_override === 'object' ? n.qc_override : null
    const hasQcOv = Boolean(
      qcOvRaw &&
      (qcOvRaw.enabled || qcOvRaw.repo_url || qcOvRaw.tag || qcOvRaw.entrypoint || qcOvRaw.qc_pipeline),
    )
    const rawCodeObj = n?.code && typeof n.code === 'object' ? n.code : {}
    const entry = String(n?.entrypoint || '')
    const inferred = inferNodeRunMode({ code: rawCodeObj, entrypoint: entry })
    return createEmptyPipelineNode(idx, {
      node_id: String(n?.node_id || `stage-${idx + 1}`),
      name: String(n?.name || n?.node_id || `阶段 ${idx + 1}`),
      order: idx,
      execution_mode: String(n?.execution_mode || ''),
      harness_type: String(n?.harness_type || ''),
      image: String(n?.image || n?.image_name || ''),
      code: rawCodeObj,
      entrypoint: entry,
      run_mode: inferred.runMode,
      legacy_mixed_conflict: inferred.hasLegacyMixedConflict,
      legacy_mixed_entrypoint: inferred.legacyMixedEntrypoint,
      queue_id: String(n?.queue_id || ''),
      max_concurrency: Math.max(1, Number(n?.max_concurrency) || DEFAULT_NODE_CONCURRENCY),
      sandbox_config_id: n?.sandbox_config_id ? Number(n.sandbox_config_id) : null,
      timeout_seconds: n?.timeout_seconds ? Number(n.timeout_seconds) : null,
      produce_driver: String(n?.produce_driver || 'auto'),
      harness_config_id: n?.harness_config_id ? Number(n.harness_config_id) : null,
      obs_upload_mode: String(n?.obs_upload_mode || n?.obs_upload || 'auto'),
      scheme_preset: String(n?.scheme_preset || ''),
      has_qc_override: hasQcOv,
      qc_override: hasQcOv ? hydrateQc(qcOvRaw) : createEmptyQcConfig(),
    })
  })

  const rawMc = row.model_config && typeof row.model_config === 'object' ? row.model_config : {}
  const mainRole = rawMc.main && typeof rawMc.main === 'object' ? rawMc.main : {}
  const evalRole = rawMc.evaluator && typeof rawMc.evaluator === 'object' ? rawMc.evaluator : {}
  const userRole = rawMc.user && typeof rawMc.user === 'object' ? rawMc.user : {}
  const qcRole =
    (rawMc.qc && typeof rawMc.qc === 'object' ? rawMc.qc : null) ||
    (row.qc_config?.qc_model && typeof row.qc_config.qc_model === 'object' ? row.qc_config.qc_model : {}) ||
    {}

  const rawHc = row.harness_config && typeof row.harness_config === 'object' ? row.harness_config : {}

  return {
    name: String(row.name || '默认配置'),
    description: String(row.description || ''),
    harness_type: harnessType,
    image_name: String(row.image_name || ''),
    code_repo_id: row.code_repo_id ? Number(row.code_repo_id) : null,
    pipeline_config: {
      enabled: rawPipe.enabled !== undefined ? Boolean(rawPipe.enabled) : nodes.length >= 2,
      topology: 'linear',
      runner_mode: String(rawPipe.runner_mode || 'auto'),
      specialty: String(rawPipe.specialty || ''),
      nodes,
    },
    qc_config: hydrateQc(row.qc_config),
    archive_config: hydrateArchive(row.archive_config),
    tags: normalizeTagList(row.tags || []),
    model_config: {
      main: {
        model_name: String(mainRole.model_name || row.model_id || ''),
        url: String(mainRole.url || row.model_base_url || ''),
        invite_code: String(mainRole.invite_code || row.invite_code || 'pangu'),
        secret_ref: String(mainRole.secret_ref || ''),
      },
      evaluator: {
        model_name: String(evalRole.model_name || ''),
        url: String(evalRole.url || ''),
        invite_code: String(evalRole.invite_code || ''),
        secret_ref: String(evalRole.secret_ref || ''),
      },
      user: {
        model_name: String(userRole.model_name || ''),
        url: String(userRole.url || ''),
        invite_code: String(userRole.invite_code || ''),
        secret_ref: String(userRole.secret_ref || ''),
      },
      qc: {
        model_name: String(qcRole.model_name || qcRole.id || ''),
        url: String(qcRole.url || qcRole.base_url || ''),
        invite_code: String(qcRole.invite_code || ''),
        secret_ref: String(qcRole.secret_ref || ''),
      },
    },
    harness_config: {
      harness_type: harnessType,
      harness_config_id: rawHc.harness_config_id ? Number(rawHc.harness_config_id) : null,
      harness_config_version_id: rawHc.harness_config_version_id ? Number(rawHc.harness_config_version_id) : null,
      model_api_type: String(rawHc.model_api_type || row.model_api_type || ''),
      sandbox_config_id: rawHc.sandbox_config_id ? Number(rawHc.sandbox_config_id) : null,
      queue_id: String(rawHc.queue_id || ''),
      concurrent_num: rawHc.concurrent_num ? Number(rawHc.concurrent_num) : null,
      timeout_seconds: rawHc.timeout_seconds ? Number(rawHc.timeout_seconds) : null,
      produce_driver: String(rawHc.produce_driver || rawHc.extra_params?.produce_driver || 'auto'),
      obs_upload_mode: String(rawHc.obs_upload_mode || rawHc.extra_params?.obs_upload_mode || 'auto'),
      scheme_preset: String(rawHc.scheme_preset || rawHc.extra_params?.scheme_preset || ''),
      extra_params: rawHc.extra_params && typeof rawHc.extra_params === 'object' ? { ...rawHc.extra_params } : {},
    },
  }
}

function cleanQcForPayload(qc, label = '质检配置') {
  if (!qc || typeof qc !== 'object') return { data: {}, error: '' }
  const repoUrl = String(qc.repo_url || '').trim()
  const tag = String(qc.tag || '').trim()
  const subdir = String(qc.subdir || '').trim()
  const entrypoint = String(qc.entrypoint || '').trim()
  const qcPipeline = String(qc.qc_pipeline || qc.pipeline || '').trim()
  const explicitEnabled = qc.enabled
  const hasExplicitToggles = Boolean(
    explicitEnabled === true &&
    (qc.enable_rules || qc.enable_model_qc || qc.enable_step_mask || qc.enable_format_filter || qc.frontend),
  )
  const enabled = Boolean(
    explicitEnabled === false
      ? false
      : (explicitEnabled || repoUrl || tag || entrypoint || qcPipeline || hasExplicitToggles),
  )
  if (!enabled) return { data: {}, error: '' }
  if (repoUrl && !tag) {
    return { data: null, error: `${label}已填写 Git 仓，请补充 tag 点` }
  }
  if (tag && !repoUrl) {
    return { data: null, error: `${label}已填写 tag 点，请补充 Git 代码仓地址` }
  }
  const out = {
    enabled: true,
    repo_url: repoUrl,
    tag,
    subdir,
    entrypoint,
    require_release_tag: Boolean(qc.require_release_tag),
  }
  if (qcPipeline) out.qc_pipeline = qcPipeline
  for (const key of ['enable_rules', 'enable_model_qc', 'enable_step_mask', 'enable_format_filter', 'frontend']) {
    if (qc[key] !== undefined && qc[key] !== null) {
      out[key] = Boolean(qc[key])
    }
  }
  if (qc.workers !== undefined && qc.workers !== null && qc.workers !== '') {
    const w = Number(qc.workers)
    if (Number.isInteger(w) && w >= 1 && w <= 64) out.workers = w
  }
  if (qc.min_turns !== undefined && qc.min_turns !== null && qc.min_turns !== '') {
    const mt = Number(qc.min_turns)
    if (Number.isInteger(mt) && mt >= 1 && mt <= 1000) out.min_turns = mt
  }
  return { data: out, error: '' }
}

function cleanArchiveForPayload(arch) {
  if (!arch || typeof arch !== 'object') {
    return { data: createEmptyArchiveConfig(), error: '' }
  }
  const enabled = Boolean(arch.enabled)
  const rawMode = String(arch.mode || (enabled ? 'auto_streaming' : 'manual')).trim().toLowerCase()
  const mode = rawMode === 'streaming' ? 'auto_streaming' : rawMode
  if (mode !== 'auto_streaming' && mode !== 'manual') {
    return { data: null, error: `不支持的默认归档模式: ${arch.mode}` }
  }
  const mb = Number(arch.micro_batch_size ?? 20)
  if (!Number.isInteger(mb) || mb < 1 || mb > 5000) {
    return { data: null, error: '归档微批大小必须为 1..5000 之间的正整数' }
  }
  const pathCheck = validateArchiveTargetPath(arch.target_obs_path ?? '', { allowEmpty: true })
  if (pathCheck.error) return { data: null, error: pathCheck.error }
  return {
    data: {
      enabled,
      mode,
      target_obs_path: pathCheck.normalized,
      micro_batch_size: mb,
      allow_override_at_archive:
        arch.allow_override_at_archive !== undefined ? Boolean(arch.allow_override_at_archive) : true,
      only_final_passed: true,
      upload_to_obs: arch.upload_to_obs !== undefined ? Boolean(arch.upload_to_obs) : true,
    },
    error: '',
  }
}

/**
 * 按节点当前 run_mode（image_entrypoint vs code_repo）执行严格互斥归一化：
 * - image_entrypoint：保留 entrypoint，严格输出 code = {}，不携带任何代码仓字段。
 * - code_repo：严格清空 entrypoint = ''（代码仓入口由 code_repos.main_python_file 自动提供）；
 *   若选中已登记代码仓，仅输出干净的 { source_type, code_repo_id, [subdir], require_release_tag, [tag/release_tag] }，
 *   严禁与历史裸配 repo_url/branch 共存；若为未改选的历史裸配模板，只读保真原 code 避免静默清空受损。
 */
export function normalizeNodeForSavePayload(node, idx, options = {}) {
  const n = node && typeof node === 'object' ? node : {}
  const codeRepoList = Array.isArray(options?.codeRepoList) ? options.codeRepoList : []
  const nid = String(n.node_id || `stage-${idx + 1}`).trim()
  if (!/^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$/.test(nid)) {
    return { node: null, error: `Pipeline 节点 #${idx + 1} 的 node_id 非法: ${nid}` }
  }

  let qcOverridePayload = null
  if (n.has_qc_override) {
    const qcRes = cleanQcForPayload(n.qc_override, `节点 #${idx + 1} 质检覆写`)
    if (qcRes.error) return { node: null, error: qcRes.error }
    if (qcRes.data && qcRes.data.enabled) {
      qcOverridePayload = qcRes.data
    }
  }

  const runMode = inferNodeRunMode(n).runMode
  let codeObj = {}
  let entrypoint = ''

  if (runMode === NODE_RUN_MODE_IMAGE_ENTRYPOINT) {
    // 模式 A：镜像内置入口 —— 严格清空 code，避免与代码仓挂载字段共存
    entrypoint = _trim(n.entrypoint)
    codeObj = {}
  } else {
    // 模式 B：挂载已登记代码仓 —— 严格清空镜像 entrypoint，由已登记代码仓提供入口
    entrypoint = ''
    const c = n.code && typeof n.code === 'object' ? n.code : {}
    const repoId = _optPositiveInt(c.code_repo_id)

    if (repoId !== null) {
      const matchedRepo = codeRepoList.find((r) => Number(r?.id) === repoId) || null
      const sourceType = matchedRepo
        ? (_trim(matchedRepo.source_type).toLowerCase() === 'obs' ? 'obs' : 'git')
        : (_trim(c.source_type).toLowerCase() === 'obs' ? 'obs' : 'git')
      const subdir = _trim(c.subdir)
      const wantRequireTag = Boolean(c.require_release_tag)

      codeObj = {
        source_type: sourceType,
        code_repo_id: repoId,
        require_release_tag: false,
      }
      if (subdir) {
        codeObj.subdir = subdir
      }
      if (wantRequireTag) {
        if (sourceType !== 'git') {
          return {
            node: null,
            error: `Pipeline 节点 #${idx + 1} 所选已登记代码仓为 OBS 来源，不支持强校验 tag`,
          }
        }
        const releaseTag =
          extractReleaseTagFromRepoBranch(matchedRepo?.branch) ||
          extractReleaseTagFromRepoBranch(c.tag || c.release_tag || c.ref)
        if (!releaseTag) {
          return {
            node: null,
            error: `Pipeline 节点 #${idx + 1} 所选已登记代码仓未绑定 release-tag，无法开启强校验 tag`,
          }
        }
        codeObj.tag = releaseTag
        codeObj.release_tag = releaseTag
        codeObj.require_release_tag = true
      }
    } else {
      // 存量兼容：未改选已登记代码仓且存在历史裸配快照时只读保留原裸配，严禁静默清空
      const legacy = extractLegacyRawCodeSnapshot(n.legacy_code) || extractLegacyRawCodeSnapshot(c)
      if (!legacy) {
        return {
          node: null,
          error: `Pipeline 节点 #${idx + 1} 已选择「挂载已登记代码仓」模式，请从「代码管理」选择已登记代码仓，或切换为「镜像内置入口」`,
        }
      }
      codeObj = {
        source_type: legacy.source_type,
        require_release_tag: Boolean(legacy.require_release_tag),
      }
      if (legacy.repo_url) codeObj.repo_url = legacy.repo_url
      if (legacy.branch) codeObj.branch = legacy.branch
      if (legacy.tag) {
        codeObj.tag = legacy.tag
        codeObj.release_tag = legacy.tag
      }
      if (legacy.ref) codeObj.ref = legacy.ref
      if (legacy.subdir) codeObj.subdir = legacy.subdir
      if (legacy.obs_path) codeObj.obs_path = legacy.obs_path
    }
  }

  const nodeEntry = {
    node_id: nid,
    name: String(n.name || nid).trim(),
    order: idx,
    execution_mode: String(n.execution_mode || '').trim(),
    harness_type: String(n.harness_type || '').trim(),
    image: String(n.image || '').trim(),
    code: codeObj,
    entrypoint,
    queue_id: String(n.queue_id || '').trim(),
    max_concurrency: Math.max(1, Number(n.max_concurrency) || DEFAULT_NODE_CONCURRENCY),
    sandbox_config_id: n.sandbox_config_id ? Number(n.sandbox_config_id) : null,
    qc_override: qcOverridePayload,
  }
  if (n.timeout_seconds !== undefined && n.timeout_seconds !== null && n.timeout_seconds !== '') {
    const tSec = Number(n.timeout_seconds)
    if (!Number.isInteger(tSec) || tSec < 15 || tSec > 36000) {
      return { node: null, error: `Pipeline 节点 #${idx + 1} 超时时间必须在 15..36000 秒之间` }
    }
    nodeEntry.timeout_seconds = tSec
  }
  const driver = String(n.produce_driver || '').trim().toLowerCase()
  if (driver && driver !== 'auto') nodeEntry.produce_driver = driver
  const obsUp = String(n.obs_upload_mode || '').trim().toLowerCase()
  if (obsUp && obsUp !== 'auto') nodeEntry.obs_upload_mode = obsUp
  if (n.harness_config_id) nodeEntry.harness_config_id = Number(n.harness_config_id)
  if (String(n.scheme_preset || '').trim()) nodeEntry.scheme_preset = String(n.scheme_preset).trim()

  return { node: nodeEntry, error: '' }
}

export function buildTemplateSavePayload(form, agents = [], options = {}) {
  const name = String(form?.name || '').trim()
  if (!name) return { payload: null, error: '请输入模板名称' }

  const harnessType = String(form?.harness_type || 'openclaw').trim() || 'openclaw'
  const rawNodes = Array.isArray(form?.pipeline_config?.nodes) ? form.pipeline_config.nodes : []
  const seenNodeIds = new Set()
  const nodesPayload = []

  for (let i = 0; i < rawNodes.length; i += 1) {
    const res = normalizeNodeForSavePayload(rawNodes[i], i, options)
    if (res.error || !res.node) {
      return { payload: null, error: res.error || `Pipeline 节点 #${i + 1} 校验失败` }
    }
    if (seenNodeIds.has(res.node.node_id)) {
      return { payload: null, error: `Pipeline 节点 node_id 重复: ${res.node.node_id}` }
    }
    seenNodeIds.add(res.node.node_id)
    nodesPayload.push(res.node)
  }

  const qcRes = cleanQcForPayload(form?.qc_config, '模板级质检配置')
  if (qcRes.error) return { payload: null, error: qcRes.error }

  const archRes = cleanArchiveForPayload(form?.archive_config)
  if (archRes.error) return { payload: null, error: archRes.error }

  const mc = form?.model_config || {}
  const cleanRole = (r) => {
    const out = {
      model_name: String(r?.model_name || '').trim(),
      url: String(r?.url || '').trim(),
      invite_code: String(r?.invite_code || '').trim(),
    }
    const sref = String(r?.secret_ref || '').trim()
    if (sref) out.secret_ref = sref
    return out
  }
  const modelConfig = {
    main: cleanRole(mc.main),
    evaluator: cleanRole(mc.evaluator),
    user: cleanRole(mc.user),
  }
  const qcRoleCleaned = cleanRole(mc.qc)
  if (qcRoleCleaned.model_name || qcRoleCleaned.url || qcRoleCleaned.invite_code || qcRoleCleaned.secret_ref) {
    modelConfig.qc = qcRoleCleaned
  }

  const hc = form?.harness_config || {}
  const harnessConfig = {
    harness_type: harnessType,
    harness_config_id: hc.harness_config_id ? Number(hc.harness_config_id) : null,
    harness_config_version_id: hc.harness_config_version_id ? Number(hc.harness_config_version_id) : null,
    model_api_type: String(hc.model_api_type || '').trim(),
    sandbox_config_id: hc.sandbox_config_id ? Number(hc.sandbox_config_id) : null,
    queue_id: String(hc.queue_id || '').trim(),
    concurrent_num: hc.concurrent_num ? Number(hc.concurrent_num) : null,
    extra_params: hc.extra_params && typeof hc.extra_params === 'object' ? { ...hc.extra_params } : {},
  }
  if (hc.timeout_seconds !== undefined && hc.timeout_seconds !== null && hc.timeout_seconds !== '') {
    const tSec = Number(hc.timeout_seconds)
    if (!Number.isInteger(tSec) || tSec < 15 || tSec > 36000) {
      return { payload: null, error: '默认阶段超时时间必须在 15..36000 秒之间' }
    }
    harnessConfig.timeout_seconds = tSec
  }
  const hcDriver = String(hc.produce_driver || '').trim().toLowerCase()
  if (hcDriver && hcDriver !== 'auto') harnessConfig.produce_driver = hcDriver
  const hcObsUp = String(hc.obs_upload_mode || '').trim().toLowerCase()
  if (hcObsUp && hcObsUp !== 'auto') harnessConfig.obs_upload_mode = hcObsUp
  if (String(hc.scheme_preset || '').trim()) harnessConfig.scheme_preset = String(hc.scheme_preset).trim()

  const tags = normalizeTagList(form?.tags || [])
  const pipeEnabled =
    nodesPayload.length >= 2
      ? form?.pipeline_config?.enabled !== false
      : Boolean(form?.pipeline_config?.enabled && nodesPayload.length > 0)

  const payload = {
    name,
    description: String(form?.description || '').trim(),
    harness_type: harnessType,
    model_id: modelConfig.main.model_name,
    model_base_url: modelConfig.main.url,
    invite_code: modelConfig.main.invite_code || 'pangu',
    model_api_type: harnessConfig.model_api_type,
    image_name: String(form?.image_name || '').trim(),
    code_repo_id: form?.code_repo_id ? Number(form.code_repo_id) : null,
    agents_json: JSON.stringify(Array.isArray(agents) ? agents : []),
    pipeline_config: {
      enabled: pipeEnabled,
      topology: 'linear',
      runner_mode: String(form?.pipeline_config?.runner_mode || 'auto'),
      specialty: String(form?.pipeline_config?.specialty || ''),
      nodes: nodesPayload,
    },
    qc_config: qcRes.data || {},
    archive_config: archRes.data,
    tags,
    model_config: modelConfig,
    harness_config: harnessConfig,
  }
  return { payload, error: '' }
}

export function hasActiveQcConfig(qc) {
  if (!qc || typeof qc !== 'object' || qc.enabled === false) return false
  const repoUrl = String(qc.repo_url || '').trim()
  const tag = String(qc.tag || qc.release_tag || '').trim()
  if ((repoUrl && !tag) || (!repoUrl && tag)) return false
  const entrypoint = String(qc.entrypoint || '').trim()
  const qcPipeline = String(qc.qc_pipeline || qc.pipeline || '').trim()
  if ((repoUrl && tag) || entrypoint || qcPipeline) return true
  if (
    qc.enabled === true &&
    Boolean(qc.enable_rules || qc.enable_model_qc || qc.enable_step_mask || qc.enable_format_filter || qc.frontend)
  ) {
    return true
  }
  return false
}

export function extractQcFlagLabels(qc) {
  if (!qc || typeof qc !== 'object') return []
  const labels = []
  if (qc.enable_rules !== false) labels.push('规则质检')
  if (qc.enable_model_qc) labels.push('模型质检')
  if (qc.enable_step_mask) labels.push('Step Mask')
  if (qc.enable_format_filter) labels.push('格式过滤')
  if (qc.frontend) labels.push('前端渲染')
  return labels
}

export function summarizeTemplate(row) {
  const nodes = Array.isArray(row?.pipeline_config?.nodes) ? row.pipeline_config.nodes : []
  const isMultiNode = row?.pipeline_config?.enabled !== false && nodes.length >= 2
  const qc = row?.qc_config || {}
  const hasTemplateQc = hasActiveQcConfig(qc)
  const singleNodeQcOverride = nodes.length === 1 && hasActiveQcConfig(nodes[0]?.qc_override)
  const isSingleStageQcChain = !isMultiNode && nodes.length <= 1 && (hasTemplateQc || singleNodeQcOverride)
  const routesToChain = isMultiNode || isSingleStageQcChain
  const hasQc = hasTemplateQc || singleNodeQcOverride
  const effQc = singleNodeQcOverride ? (nodes[0]?.qc_override || {}) : qc
  const mc = row?.model_config || {}
  const arch = row?.archive_config && typeof row.archive_config === 'object' ? row.archive_config : {}
  const archiveEnabled = Boolean(arch.enabled)
  const archiveMode = String(arch.mode || 'manual')
  const archiveLabel = archiveEnabled
    ? (archiveMode === 'auto_streaming' ? `自动流式 (${arch.micro_batch_size || 20}题)` : '手动归档')
    : '未开启'
  return {
    nodeCount: nodes.length,
    isMultiNode,
    isSingleStageQcChain,
    routesToChain,
    chainRouteMode: isMultiNode
      ? 'multi_stage_chain'
      : (isSingleStageQcChain ? 'single_stage_qc_chain' : 'single_instance'),
    engineLabel: isMultiNode
      ? `多节点流式链 (${nodes.length} 节点)`
      : (isSingleStageQcChain ? '单阶段流式链 (produce_and_verify)' : '单实例批跑'),
    routeHint: isMultiNode
      ? '自动路由 → /api/chains'
      : (isSingleStageQcChain ? '自动路由 → /api/chains (批跑+质检)' : ''),
    runnerMode: String(row?.pipeline_config?.runner_mode || 'auto'),
    specialty: String(row?.pipeline_config?.specialty || ''),
    hasQc,
    qcLabel: hasQc
      ? `${effQc.tag || effQc.release_tag || effQc.qc_pipeline || '内联质检'}${effQc.entrypoint ? ' · 自定义入口' : ''}${singleNodeQcOverride ? ' · 节点覆写' : ''}`
      : '未配置',
    qcFlags: hasQc ? extractQcFlagLabels(effQc) : [],
    archiveEnabled,
    archiveMode,
    archiveLabel,
    archiveTarget: String(arch.target_obs_path || ''),
    mainModel: mc.main?.model_name || row?.model_id || '—',
    tags: normalizeTagList(row?.tags || []),
  }
}

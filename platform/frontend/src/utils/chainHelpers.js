// HIVE 原生单题流式多阶段链式编排纯逻辑辅助函数（TEAM-273）
// 保持纯 ESM 零 DOM/Vue 依赖，便于 Node 离线单测直接覆盖。

export const BATCH_STATUS_META = {
  created: { label: '待启动', tagType: 'info' },
  running: { label: '运行中', tagType: 'primary' },
  paused: { label: '已暂停', tagType: 'warning' },
  completed: { label: '已完成', tagType: 'success' },
  failed: { label: '有失败', tagType: 'danger' },
  cancelled: { label: '已取消', tagType: 'danger' },
}

export const CASE_STATUS_META = {
  pending: { label: '待调度', tagType: 'info' },
  running: { label: '流转中', tagType: 'primary' },
  completed: { label: '全通过', tagType: 'success' },
  rejected: { label: '质检拒收', tagType: 'warning' },
  failed: { label: '执行失败', tagType: 'danger' },
  cancelled: { label: '已取消', tagType: 'info' },
}

export const STAGE_RUN_STATUS_META = {
  pending: { label: '待执行', tagType: 'info', color: '#94a3b8' },
  queued: { label: '排队中', tagType: 'info', color: '#64748b' },
  running: { label: '运行中', tagType: 'primary', color: '#6366f1' },
  pass: { label: '通过', tagType: 'success', color: '#10b981' },
  reject: { label: '拒收', tagType: 'warning', color: '#f59e0b' },
  error: { label: '异常', tagType: 'danger', color: '#ef4444' },
  skipped: { label: '短路跳过', tagType: 'info', color: '#cbd5e1' },
  cancelled: { label: '已取消', tagType: 'info', color: '#94a3b8' },
}

export const ERROR_CODE_META = {
  MODEL_AUTH_FAILED: {
    label: '模型鉴权失败 (401)',
    tagType: 'danger',
    tip: '请核对模型槽 base_url / invite_code、宿主 settings/key_gen.yaml 规则及是否误开启 suffix_api_keys',
  },
  MODEL_KEY_GEN_FAILED: {
    label: '动态申领 Key 失败',
    tagType: 'danger',
    tip: '请核对模型槽 base_url / invite_code 与宿主 settings/key_gen.yaml 规则及网关连通性',
  },
  SIMULATOR_API_KEY_MISSING: {
    label: '缺少模拟器 API Key',
    tagType: 'warning',
    tip: '请为 simulator 模型槽配置 base_url + invite_code 或 secret_ref，或绑定含凭据的 Harness 方案',
  },
  PRECOMPILED_TOOL_MISSING: {
    label: '镜像缺预编译工具树',
    tagType: 'warning',
    tip: 'Lego 12/21+ 任务请升级至含三 provider 预编译树的 26.12.x 镜像（如 26.12.03-dsh-subagent-2522）',
  },
  PRODUCE_TRAJECTORY_MISSING: {
    label: '未产出有效轨迹',
    tagType: 'danger',
    tip: '请查看 stage.log 定位生产阶段中断原因',
  },
  STAGE_EXEC_TIMEOUT: {
    label: '阶段执行超时（已保现场）',
    tagType: 'danger',
    tip: '已禁止盲目重执行并优先回收实时日志与半途轨迹；可调大阶段 timeout_seconds（默认对齐生产 35400s）后定点补跑',
  },
  SANDBOX_LAUNCH_FAILED: {
    label: '沙箱启动失败',
    tagType: 'danger',
    tip: '请查看实时日志与集群控制面状态后重试',
  },
  OPENCLAW_GATEWAY_START_FAILED: {
    label: 'OpenClaw Gateway 启动失败',
    tagType: 'danger',
    tip: '请查看 gateway.log 与 openclaw.json 模型/端口配置，确认镜像含可执行 openclaw CLI',
  },
  OPENCLAW_GATEWAY_TIMEOUT: {
    label: 'OpenClaw Gateway 就绪超时',
    tagType: 'danger',
    tip: '请查看 gateway.log 确认 18789 端口监听状态，必要时调大 openclaw_gateway_timeout',
  },
}

export function getErrorCodeDisplay(errorCode) {
  const code = String(errorCode || '').trim()
  if (!code) return null
  const hit = ERROR_CODE_META[code]
  if (hit) {
    return { code, ...hit }
  }
  return { code, label: code, tagType: 'danger', tip: '' }
}

export const EXECUTION_MODE_META = {
  produce_and_verify: { label: '生产 + 原沙箱质检', short: '生产+质检', tagType: 'primary' },
  produce_only: { label: '纯生产（无质检）', short: '纯生产', tagType: 'info' },
  verify_only: { label: '独立沙箱 Verifier', short: '独立质检', tagType: 'warning' },
}

export const ARCHIVE_STATUS_META = {
  idle: { label: '未归档', tagType: 'info' },
  running: { label: '归档中', tagType: 'primary' },
  partial: { label: '部分归档', tagType: 'warning' },
  completed: { label: '已归档', tagType: 'success' },
  failed: { label: '归档失败', tagType: 'danger' },
}

export const ARCHIVE_MODE_OPTIONS = [
  { value: 'auto_streaming', label: '自动流式微批归档（全通过自动写 uuid_map + 结束兜底）' },
  { value: 'manual', label: '手动触发归档（由批次详情页一键归档）' },
]

export const SPECIALTY_OPTIONS = [
  { value: 'general', label: 'General 通用' },
  { value: 'frontend', label: 'Frontend 前端' },
  { value: 'search', label: 'Search 搜索' },
  { value: 'finance', label: 'Finance 金融' },
]

export const HARNESS_OPTIONS = [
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

/**
 * 针对 Lego / DSH 12/21+ 任务包评估镜像预编译工具树兼容性并给出轻量提示（TEAM-285）。
 * 返回 null（非 dsh/lego 或标准中性镜像）或 { level: 'warning'|'success'|'info', message }。
 */
export function getLegoImageCompatibilityHint(imageName, harnessType = 'dsh') {
  const h = String(harnessType || '').trim().toLowerCase()
  if (h !== 'lego' && h !== 'dsh') return null
  const raw = String(imageName || '').trim()
  const low = raw.toLowerCase()
  if (!raw) {
    return {
      level: 'info',
      message: 'Lego 12/21+ 任务包建议选用含三 provider 预编译工具树的 26.12.x 镜像（如 multiharness:26.12.03-dsh-subagent-2522）。',
    }
  }
  if (low.includes('26.12.03-dsh-subagent') || low.includes('26.12.02-dsh-tools-fix-v9')) {
    return {
      level: 'success',
      message: '已选含三 provider（hermes/openclaw/pi）预编译工具树的 26.12.x 推荐镜像。',
    }
  }
  if (/26\.(?:8|9|10)\.|26\.11\.(?:4|12|17)(?:[^0-9]|$)/.test(low)) {
    return {
      level: 'warning',
      message: '早期镜像可能缺少 /opt/dsh/vendor 预编译工具树（如 DSH_HERMES_ROOT 0.18.2），Lego 12/21+ 任务包建议改选 26.12.03-dsh-subagent-2522 或 26.12.02-dsh-tools-fix-v9。',
    }
  }
  return null
}

export const PRODUCE_DRIVER_OPTIONS = [
  { value: 'auto', label: 'auto（集群真跑 / 本地占位）' },
  { value: 'harness_automation', label: 'harness_automation（真实批跑驱动）' },
  { value: 'openclaw', label: 'openclaw（真实 OpenClaw 生产）' },
  { value: 'claude-code', label: 'claude-code（真实 Claude Code 生产）' },
  { value: 'dsh', label: 'dsh（真实 DSH 生产）' },
  { value: 'lego', label: 'lego（真实 Lego/DSH 生产）' },
  { value: 'placeholder', label: 'placeholder（确定性占位）' },
]

export const DEFAULT_STAGE_TIMEOUT_SECONDS = 35400
export const MAX_STAGE_TIMEOUT_SECONDS = 36000

export const OBS_UPLOAD_MODE_OPTIONS = [
  { value: 'auto', label: 'auto（hive_sandbox 自动必传，本地关闭）' },
  { value: 'required', label: 'required（强制上传 OBS 并校验）' },
  { value: 'best_effort', label: 'best_effort（尽力上传 OBS）' },
  { value: 'disabled', label: 'disabled（仅写本地镜像盘）' },
]

export const DEFAULT_MAX_CHAIN_CASES = 100000

export const OBS_INPUT_FIELDS = ['task_configs_obs', 'skills_obs', 'agents_obs', 'environments_obs']

export const MODEL_SLOT_KEYS = ['main', 'qc', 'simulator', 'evaluator']

const SECRET_PATTERN_LIST = [
  /(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}/,
  /(?<![A-Za-z0-9])[pr]k_(?:live|test)_[A-Za-z0-9]{16,}/,
  /(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})/,
  /(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{16,}/,
  /(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{20,}/,
  /(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}/,
  /\bbearer\s+[A-Za-z0-9._~+/=-]{12,}/i,
  /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----/,
  /https?:\/\/[^/\s:@]+:[^/\s@]+@/,
]

const FORBIDDEN_SECRET_KEYS = new Set([
  'api_key',
  'apikey',
  'raw_api_key',
  'secret_key',
  'secretkey',
  'access_key',
  'access_key_secret',
  'private_key',
  'auth_token',
  'access_token',
  'bearer_token',
  'password',
  'passwd',
  'client_secret',
  'openai_api_key',
  'anthropic_api_key',
  'deepseek_api_key',
])

const SAFE_SEGMENT_RE = /^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$/
const OBS_BUCKET_RE = /^[a-z0-9][a-z0-9.-]{1,62}$/

/**
 * 校验 OBS 目录 URI（形如 obs://<bucket>/<prefix>），禁止路径穿越、空白字符、凭据与空桶根。
 */
export function isValidObsDirUri(raw) {
  const text = String(raw || '').trim()
  if (!text || !text.startsWith('obs://')) return false
  if (/[\s\x00-\x1f\x7f\\%?#]/.test(text)) return false
  const rest = text.slice('obs://'.length)
  const slashIdx = rest.indexOf('/')
  if (slashIdx <= 0) return false
  const bucket = rest.slice(0, slashIdx)
  if (!OBS_BUCKET_RE.test(bucket) || bucket.includes('@')) return false
  const key = rest.slice(slashIdx + 1).replace(/\/+$/, '')
  if (!key) return false
  const segments = key.split('/')
  if (segments.some((seg) => !seg || seg === '.' || seg === '..')) return false
  return true
}

/**
 * 从 /api/chains/options 返回的 task_registrations 条目中提取四路 OBS 路径。
 */
export function extractRegistrationObsPaths(reg) {
  const r = reg && typeof reg === 'object' ? reg : {}
  return {
    task_configs_obs: String(r.task_configs_obs || r.task_path_obs || '').trim(),
    skills_obs: String(r.skills_obs || r.skill_dir_obs || '').trim(),
    agents_obs: String(r.agents_obs || r.agent_dir_obs || '').trim(),
    environments_obs: String(r.environments_obs || r.user_folder_obs || '').trim(),
    sample_count: Math.max(0, Number(r.sample_count ?? r.data_total ?? 0) || 0),
    name: String(r.name || r.task_name || '').trim(),
    harness_type: String(r.harness_type || '').trim(),
    model_name: String(r.model_name || '').trim(),
  }
}

/**
 * 选中数据集登记记录时，将四路 OBS 路径回填到表单状态。
 */
export function applyRegistrationToForm(form, registration) {
  const extracted = extractRegistrationObsPaths(registration)
  return {
    ...form,
    registration_id: registration?.id !== undefined && registration?.id !== null ? Number(registration.id) : null,
    task_configs_obs: extracted.task_configs_obs,
    skills_obs: extracted.skills_obs,
    agents_obs: extracted.agents_obs,
    environments_obs: extracted.environments_obs,
  }
}

/**
 * 校验四路 OBS 路径并构造 POST /api/chains/obs-cases/preview 请求体。
 */
export function buildObsCasesPreviewPayload(form, options = {}) {
  const maxCases = Math.max(1, Number(options?.maxCases) || DEFAULT_MAX_CHAIN_CASES)
  const regId = form?.registration_id ? Number(form.registration_id) : null
  const taskConfigs = String(form?.task_configs_obs || '').trim()
  const skills = String(form?.skills_obs || '').trim()
  const agents = String(form?.agents_obs || '').trim()
  const envs = String(form?.environments_obs || '').trim()

  if (!taskConfigs && !regId) {
    return { payload: null, error: '请填写 task_configs OBS 路径或选择已登记的数据集' }
  }

  const fieldLabels = {
    task_configs_obs: 'task_configs OBS 路径',
    skills_obs: 'skills OBS 路径',
    agents_obs: 'agents OBS 路径',
    environments_obs: 'environments OBS 路径',
  }
  const pathPairs = [
    ['task_configs_obs', taskConfigs],
    ['skills_obs', skills],
    ['agents_obs', agents],
    ['environments_obs', envs],
  ]
  for (const [key, val] of pathPairs) {
    if (!val) continue
    if (!isValidObsDirUri(val)) {
      return {
        payload: null,
        error: `${fieldLabels[key]} 格式无效（需为 obs://<bucket>/<path>，禁止路径穿越与空白字符）`,
      }
    }
  }

  const payload = {
    task_configs_obs: taskConfigs,
    skills_obs: skills,
    agents_obs: agents,
    environments_obs: envs,
    preview_limit: Math.max(1, Math.min(100, Number(options?.previewLimit) || 10)),
  }
  if (regId) payload.registration_id = regId

  if (form?.enable_sample_limit) {
    const lim = Number(form?.sample_limit)
    if (!Number.isInteger(lim) || lim < 1) {
      return { payload: null, error: '抽样试跑题数必须为 >= 1 的正整数' }
    }
    if (lim > maxCases) {
      return { payload: null, error: `抽样试跑题数不能超过当前上限 (${maxCases})` }
    }
    payload.sample_limit = lim
  }

  const secretErr = detectPlaintextSecret(payload, 'obs_inputs')
  if (secretErr) return { payload: null, error: secretErr }

  return { payload, error: '' }
}

/**
 * 计算当前 HIVE 角色对原生链式编排页的权限矩阵。
 * - viewer: 仅只读浏览（列表/详情/漏斗/单题日志产物）
 * - operator: 创建、启停、恢复、取消、定点补跑
 * - admin: 全部操作（含删除非运行批次）
 */
export function computeChainPermissions(role) {
  const norm = String(role || 'viewer').trim().toLowerCase()
  const isAdmin = norm === 'admin'
  const isOperator = isAdmin || norm === 'operator'
  return {
    role: norm || 'viewer',
    canView: true,
    canCreate: isOperator,
    canControl: isOperator,
    canRerun: isOperator,
    canArchive: isOperator,
    canDelete: isAdmin,
    readOnly: !isOperator,
  }
}

export function createDefaultArchiveConfig(overrides = {}) {
  return {
    enabled: false,
    mode: 'auto_streaming',
    target_obs_path: '',
    micro_batch_size: 20,
    allow_override_at_archive: true,
    upload_to_obs: true,
    ...overrides,
  }
}

export function normalizeArchiveConfigToForm(rawCfg) {
  const src = rawCfg && typeof rawCfg === 'object' ? rawCfg : {}
  const enabled = Boolean(src.enabled)
  const rawMode = String(src.mode || '').trim().toLowerCase()
  const mode =
    rawMode === 'manual'
      ? 'manual'
      : rawMode === 'auto_streaming' || rawMode === 'streaming'
        ? 'auto_streaming'
        : enabled
          ? 'auto_streaming'
          : 'auto_streaming'
  const mb = Math.max(1, Math.min(5000, Number(src.micro_batch_size) || 20))
  return {
    enabled,
    mode,
    target_obs_path: String(src.target_obs_path || src.target_obs_uri || src.archive_target || '').trim(),
    micro_batch_size: mb,
    allow_override_at_archive: src.allow_override_at_archive !== undefined ? Boolean(src.allow_override_at_archive) : true,
    upload_to_obs: src.upload_to_obs !== undefined ? Boolean(src.upload_to_obs) : true,
  }
}

/**
 * 校验并归一化最终归档目标路径（与后端 TEAM-238 / TEAM-251 / TEAM-280 Fail-Closed 口径一致）。
 * 支持完整 obs://bucket/prefix 或相对子目录，拒绝路径穿越、绝对路径、非法协议及空段。
 */
export function validateArchiveTargetPath(rawPath, { allowEmpty = true } = {}) {
  if (rawPath === null || rawPath === undefined) {
    return allowEmpty ? { normalized: '', error: '' } : { normalized: '', error: '归档目标 OBS 路径不能为空' }
  }
  const str = String(rawPath)
  for (let i = 0; i < str.length; i += 1) {
    const code = str.charCodeAt(i)
    if (code < 32 || code === 127) {
      return { normalized: '', error: '归档目标路径包含非法控制字符' }
    }
  }
  const trimmed = str.trim()
  if (!trimmed) {
    return allowEmpty ? { normalized: '', error: '' } : { normalized: '', error: '归档目标 OBS 路径不能为空' }
  }
  if (trimmed.includes('\\') || trimmed.includes('%')) {
    return { normalized: '', error: '归档目标路径禁止包含反斜杠或百分号编码' }
  }
  if (trimmed.startsWith('/')) {
    return { normalized: '', error: '归档目标路径禁止使用绝对本地路径（请填 obs:// 路径或相对子目录）' }
  }
  if (trimmed.includes('://')) {
    if (!trimmed.startsWith('obs://')) {
      return { normalized: '', error: '归档目标仅支持 obs:// 协议路径或相对子目录' }
    }
    const rest = trimmed.slice('obs://'.length)
    if (rest.includes('//')) {
      return { normalized: '', error: '归档目标 OBS 路径包含非法空段 //' }
    }
    if (rest.includes('?') || rest.includes('#')) {
      return { normalized: '', error: '归档目标 OBS 路径不允许包含 query 或 fragment' }
    }
    const slashIdx = rest.indexOf('/')
    if (slashIdx === -1) {
      return { normalized: '', error: '归档目标 OBS 路径不能指向空桶根路径，请包含目录前缀' }
    }
    const bucket = rest.slice(0, slashIdx)
    if (!/^[a-z0-9][a-z0-9.-]{1,62}$/.test(bucket) || bucket.includes('@')) {
      return { normalized: '', error: `无效的 OBS 桶名: ${bucket}` }
    }
    const pathPart = rest.slice(slashIdx + 1).replace(/\/$/, '')
    if (!pathPart) {
      return { normalized: '', error: '归档目标 OBS 路径不能指向空桶根路径，请包含目录前缀' }
    }
    const segs = pathPart.split('/')
    for (const seg of segs) {
      if (!seg || seg === '.' || seg === '..' || seg.includes('..')) {
        return { normalized: '', error: `归档目标 OBS 路径禁止路径穿越或空段: ${trimmed}` }
      }
    }
    return { normalized: `obs://${bucket}/${segs.join('/')}`, error: '' }
  }
  if (trimmed.includes(':')) {
    return { normalized: '', error: '相对归档子目录禁止包含冒号' }
  }
  const cleanRel = trimmed.endsWith('/') && !trimmed.endsWith('//') ? trimmed.slice(0, -1) : trimmed
  if (!cleanRel || cleanRel.endsWith('/') || cleanRel.includes('//')) {
    return { normalized: '', error: '相对归档子目录包含非法空段' }
  }
  const segs = cleanRel.split('/')
  for (const seg of segs) {
    if (!seg || seg === '.' || seg === '..' || seg.includes('..') || !SAFE_SEGMENT_RE.test(seg)) {
      return { normalized: '', error: `相对归档子目录包含非法路径段: ${seg}` }
    }
  }
  return { normalized: segs.join('/'), error: '' }
}

export function buildArchiveConfigPayload(rawCfg) {
  if (!rawCfg || typeof rawCfg !== 'object') {
    return { config: null, error: '' }
  }
  const enabled = Boolean(rawCfg.enabled)
  const rawMode = String(rawCfg.mode || (enabled ? 'auto_streaming' : 'manual')).trim().toLowerCase()
  const mode = rawMode === 'streaming' ? 'auto_streaming' : rawMode
  if (mode !== 'auto_streaming' && mode !== 'manual') {
    return { config: null, error: `不支持的归档模式: ${rawCfg.mode}` }
  }
  const mbNum = Number(rawCfg.micro_batch_size ?? 20)
  if (!Number.isInteger(mbNum) || mbNum < 1 || mbNum > 5000) {
    return { config: null, error: '归档微批大小必须为 1..5000 之间的正整数' }
  }
  const { normalized, error } = validateArchiveTargetPath(rawCfg.target_obs_path ?? '', { allowEmpty: true })
  if (error) return { config: null, error }
  const config = {
    enabled,
    mode,
    target_obs_path: normalized,
    micro_batch_size: mbNum,
    allow_override_at_archive:
      rawCfg.allow_override_at_archive !== undefined ? Boolean(rawCfg.allow_override_at_archive) : true,
    only_final_passed: true,
    upload_to_obs: rawCfg.upload_to_obs !== undefined ? Boolean(rawCfg.upload_to_obs) : true,
  }
  const secretErr = detectPlaintextSecret(config, 'archive_config')
  if (secretErr) return { config: null, error: secretErr }
  return { config, error: '' }
}

export function buildArchiveTriggerPayload({
  targetObsPath = '',
  retryFailed = false,
  caseIds = null,
  uploadToObs = null,
  asyncMode = true,
} = {}) {
  const { normalized, error } = validateArchiveTargetPath(targetObsPath, { allowEmpty: true })
  if (error) return { payload: null, error }
  const payload = {
    retry_failed: Boolean(retryFailed),
    only_final_passed: true,
    async_mode: Boolean(asyncMode),
  }
  if (normalized) {
    payload.target_obs_path = normalized
  }
  if (Array.isArray(caseIds) && caseIds.length > 0) {
    payload.case_ids = caseIds.filter(Boolean)
  }
  if (uploadToObs !== null && uploadToObs !== undefined) {
    payload.upload_to_obs = Boolean(uploadToObs)
  }
  const secretErr = detectPlaintextSecret(payload, 'archive_trigger')
  if (secretErr) return { payload: null, error: secretErr }
  return { payload, error: '' }
}

export function formatDurationMs(ms) {
  if (ms === null || ms === undefined || ms === '') return '—'
  const n = Number(ms)
  if (!Number.isFinite(n) || n < 0) return '—'
  if (n < 1000) return `${Math.round(n)}ms`
  const sec = n / 1000
  if (sec < 60) return `${sec.toFixed(1)}s`
  const mins = Math.floor(sec / 60)
  const remSec = Math.round(sec % 60)
  return `${mins}m ${remSec}s`
}

export function summarizeArchiveProgress(summary) {
  const s = summary && typeof summary === 'object' ? summary : {}
  const cfg = s.archive_config && typeof s.archive_config === 'object' ? s.archive_config : {}
  const rawProg = s.progress && typeof s.progress === 'object' ? s.progress : {}
  const status = String(s.status || 'idle')
  const meta = ARCHIVE_STATUS_META[status] || ARCHIVE_STATUS_META.idle
  const eligibleCount = Math.max(0, Number(s.eligible_count) || 0)
  const archivedCount = Math.max(0, Number(s.archived_count) || 0)
  const pendingCount = Math.max(0, Number(s.pending_count) || 0)
  const failedCount = Math.max(0, Number(s.failed_count) || 0)
  const isRunning = Boolean(s.is_running) || status === 'running'
  const isRetry = !isRunning && status === 'failed'
  let actionLabel = '最终归档'
  if (isRunning) {
    actionLabel = '归档执行中…'
  } else if (isRetry) {
    actionLabel = '重试归档'
  } else if (status === 'partial' && pendingCount > 0) {
    actionLabel = `增量归档 (+${pendingCount})`
  } else if (status === 'completed') {
    actionLabel = '重新归档 / 换目录'
  }
  const enabled = s.enabled !== undefined ? Boolean(s.enabled) : Boolean(cfg.enabled)
  const mode = String(s.mode || cfg.mode || 'manual')
  const targetObsPath = String(s.target_obs_path || cfg.target_obs_path || '')
  const microBatchSize = Math.max(1, Number(s.micro_batch_size || cfg.micro_batch_size) || 20)
  const rawPct = Number(rawProg.percent)
  const fallbackPct =
    status === 'completed'
      ? 100
      : eligibleCount > 0
        ? Math.min(100, Math.round((archivedCount / eligibleCount) * 100))
        : 0
  const progressPercent = Number.isFinite(rawPct) ? Math.max(0, Math.min(100, Math.round(rawPct))) : fallbackPct
  const progressPhase = String(rawProg.phase || (isRunning ? 'queued' : status))
  const progressPhaseLabel = String(rawProg.phase_label || (isRunning ? '后台归档执行中' : meta.label))
  const progressMessage = String(rawProg.message || '')
  const processedCases = Math.max(0, Number(rawProg.processed_cases) || 0)
  const totalCases = Math.max(0, Number(rawProg.total_cases) || eligibleCount)
  const writtenFiles = Math.max(0, Number(rawProg.written_files) || 0)
  const totalFiles = Math.max(1, Number(rawProg.total_files) || 7)
  const uploadedFiles = Math.max(0, Number(rawProg.uploaded_files) || 0)
  const totalUploadFiles = Math.max(1, Number(rawProg.total_upload_files) || 7)
  const currentFile = String(rawProg.current_file || '')
  const currentCaseId = String(rawProg.current_case_id || '')
  const elapsedMs = Math.max(0, Number(rawProg.elapsed_ms) || 0)
  const activeRunId = String(s.active_run_id || rawProg.archive_run_id || '')
  return {
    status,
    isRunning,
    activeRunId,
    label: meta.label,
    tagType: meta.tagType,
    enabled,
    mode,
    targetObsPath,
    microBatchSize,
    eligibleCount,
    archivedCount,
    pendingCount,
    failedCount,
    progressText: `${archivedCount}/${eligibleCount}`,
    progressPercent,
    progressPhase,
    progressPhaseLabel,
    progressMessage,
    processedCases,
    totalCases,
    writtenFiles,
    totalFiles,
    uploadedFiles,
    totalUploadFiles,
    currentFile,
    currentCaseId,
    elapsedMs,
    progress: rawProg,
    isRetry,
    actionLabel,
    lastError: String(s.last_error || ''),
  }
}

export function createEmptyStage(index = 0, overrides = {}) {
  const num = index + 1
  return {
    node_id: `stage-${num}`,
    name: `阶段 ${num}`,
    execution_mode: 'produce_and_verify',
    harness_type: 'dsh',
    image_id: null,
    image_name: '',
    sandbox_config_id: null,
    sandbox_type: 'linux',
    code_repo_id: null,
    queue_id: '',
    max_concurrency: 4,
    batch_code_source: {
      source_type: 'git',
      repo_url: '',
      branch: '',
      tag: '',
      subdir: '',
      require_release_tag: false,
    },
    verifier_code_source: {
      source_type: 'git',
      repo_url: '',
      branch: '',
      tag: '',
      subdir: '',
      require_release_tag: false,
    },
    model_slots: {
      main: { id: '', route: 'template', base_url: '', invite_code: '', secret_ref: '' },
      qc: { id: '', route: 'template', base_url: '', invite_code: '', secret_ref: '' },
      simulator: { id: '', route: 'template', base_url: '', invite_code: '', secret_ref: '' },
      evaluator: { id: '', route: 'template', base_url: '', invite_code: '', secret_ref: '' },
    },
    verifier_config: {
      enabled: true,
      verifier_script_ref: '',
      enable_rules: true,
      enable_model_qc: false,
      enable_step_mask: false,
      enable_format_filter: false,
      frontend: false,
      min_turns: 1,
      workers: 2,
    },
    produce_driver: 'auto',
    harness_config_id: null,
    scheme_preset: 'dsh_scheme_27',
    obs_upload: 'auto',
    timeout_seconds: DEFAULT_STAGE_TIMEOUT_SECONDS,
    ...overrides,
  }
}

export function buildPresetStages(presetKey) {
  if (presetKey === 'three_stage_frontend') {
    return [
      createEmptyStage(0, {
        node_id: 'stage-1-rollout',
        name: '阶段1 生产 + 原沙箱内联质检',
        execution_mode: 'produce_and_verify',
        harness_type: 'dsh',
        max_concurrency: 4,
      }),
      createEmptyStage(1, {
        node_id: 'stage-2-fe-build',
        name: '阶段2 跨沙箱纯生产',
        execution_mode: 'produce_only',
        harness_type: 'claude-code',
        max_concurrency: 2,
        verifier_config: {
          enabled: false,
          verifier_script_ref: '',
          enable_rules: false,
          enable_model_qc: false,
          enable_step_mask: false,
          enable_format_filter: false,
          frontend: true,
          min_turns: 1,
          workers: 2,
        },
      }),
      createEmptyStage(2, {
        node_id: 'stage-3-fe-verify',
        name: '阶段3 独立沙箱前端渲染质检',
        execution_mode: 'verify_only',
        harness_type: 'dsh',
        max_concurrency: 2,
        verifier_config: {
          enabled: true,
          verifier_script_ref: '',
          enable_rules: true,
          enable_model_qc: false,
          enable_step_mask: false,
          enable_format_filter: false,
          frontend: true,
          min_turns: 1,
          workers: 2,
        },
      }),
    ]
  }
  return [
    createEmptyStage(0, {
      node_id: 'stage-1-produce',
      name: '阶段1 生产 + 原沙箱内联质检',
      execution_mode: 'produce_and_verify',
      harness_type: 'dsh',
      max_concurrency: 4,
    }),
    createEmptyStage(1, {
      node_id: 'stage-2-verify',
      name: '阶段2 独立沙箱复检',
      execution_mode: 'verify_only',
      harness_type: 'dsh',
      max_concurrency: 2,
    }),
  ]
}

export function moveStage(stages, index, delta) {
  const list = Array.isArray(stages) ? [...stages] : []
  const target = index + delta
  if (index < 0 || index >= list.length || target < 0 || target >= list.length) {
    return list
  }
  const tmp = list[index]
  list[index] = list[target]
  list[target] = tmp
  return list
}

export function detectPlaintextSecret(value, path = 'payload') {
  if (value === null || value === undefined) return null
  if (Array.isArray(value)) {
    for (let i = 0; i < value.length; i += 1) {
      const hit = detectPlaintextSecret(value[i], `${path}[${i}]`)
      if (hit) return hit
    }
    return null
  }
  if (typeof value === 'object') {
    for (const [k, v] of Object.entries(value)) {
      const normKey = String(k).trim().toLowerCase().replace(/-/g, '_')
      if (FORBIDDEN_SECRET_KEYS.has(normKey)) {
        return `禁止在 ${path}.${k} 中传入明文密钥/凭据，请改用模型槽 secret_ref 引用`
      }
      const hit = detectPlaintextSecret(v, `${path}.${k}`)
      if (hit) return hit
    }
    return null
  }
  if (typeof value === 'string') {
    for (const pat of SECRET_PATTERN_LIST) {
      if (pat.test(value)) {
        return `检测到疑似明文凭据，禁止写入 ${path}`
      }
    }
  }
  return null
}

/**
 * 解析 JSON 数组 / JSONL / 纯文本行（case_id）格式的用例输入。
 * 返回 { cases, error }。
 */
export function parseCasesText(rawText) {
  const text = String(rawText || '').trim()
  if (!text) return { cases: [], error: '' }

  let parsed = []
  if (text.startsWith('[')) {
    try {
      const arr = JSON.parse(text)
      if (!Array.isArray(arr)) {
        return { cases: [], error: 'JSON 根节点必须是数组' }
      }
      parsed = arr
    } catch (err) {
      return { cases: [], error: `JSON 解析失败: ${err.message}` }
    }
  } else {
    const lines = text
      .split(/\r?\n/)
      .map((l) => l.trim())
      .filter(Boolean)
    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i]
      if (line.startsWith('{')) {
        try {
          parsed.push(JSON.parse(line))
        } catch (err) {
          return { cases: [], error: `第 ${i + 1} 行 JSONL 解析失败: ${err.message}` }
        }
      } else {
        parsed.push({ case_id: line })
      }
    }
  }

  const cases = []
  const seen = new Set()
  for (let i = 0; i < parsed.length; i += 1) {
    const item = parsed[i]
    const obj = typeof item === 'string' ? { case_id: item } : item
    if (!obj || typeof obj !== 'object') {
      return { cases: [], error: `第 ${i + 1} 条用例格式无效` }
    }
    const cid = String(obj.case_id || '').trim()
    if (!cid || !SAFE_SEGMENT_RE.test(cid)) {
      return {
        cases: [],
        error: `第 ${i + 1} 条用例 case_id 非法 (${cid || '空'})，仅允许字母数字及 _.-`,
      }
    }
    if (seen.has(cid)) {
      return { cases: [], error: `用例 case_id 重复: ${cid}` }
    }
    seen.add(cid)
    cases.push({
      case_id: cid,
      prompt: String(obj.prompt || ''),
      task_config_path: String(obj.task_config_path || ''),
      artifact_uri: String(obj.artifact_uri || ''),
      metadata: obj.metadata && typeof obj.metadata === 'object' ? obj.metadata : {},
      simulate_by_stage:
        obj.simulate_by_stage && typeof obj.simulate_by_stage === 'object'
          ? obj.simulate_by_stage
          : {},
    })
  }
  return { cases, error: '' }
}

function cleanCodeSource(src) {
  if (!src || typeof src !== 'object') return null
  const repoUrl = String(src.repo_url || '').trim()
  const branch = String(src.branch || '').trim()
  const releaseTag = String(src.release_tag || src.tag || '').trim()
  const ref = String(src.ref || '').trim()
  const subdir = String(src.subdir || '').trim()
  const mountDir = String(src.mount_dir || '').trim()
  const obsPath = String(src.obs_path || '').trim()
  const codeRepoId = src.code_repo_id ? Number(src.code_repo_id) : null
  const requireReleaseTag = Boolean(src.require_release_tag)
  if (!repoUrl && !branch && !releaseTag && !ref && !subdir && !mountDir && !obsPath && !codeRepoId && !requireReleaseTag) {
    return null
  }
  const out = {
    source_type: String(src.source_type || (obsPath && !repoUrl ? 'obs' : 'git')),
    require_release_tag: requireReleaseTag,
  }
  if (codeRepoId) out.code_repo_id = codeRepoId
  if (repoUrl) out.repo_url = repoUrl
  if (branch) out.branch = branch
  if (releaseTag) {
    out.tag = releaseTag
    out.release_tag = releaseTag
  }
  if (ref) out.ref = ref
  if (subdir) out.subdir = subdir
  if (mountDir) out.mount_dir = mountDir
  if (obsPath) out.obs_path = obsPath
  return out
}

function hydrateCodeSourceToForm(src) {
  const obj = src && typeof src === 'object' ? src : {}
  const tagVal = String(obj.release_tag || obj.tag || '').trim()
  return {
    source_type: String(obj.source_type || 'git'),
    repo_url: String(obj.repo_url || ''),
    branch: String(obj.branch || ''),
    tag: tagVal,
    ref: String(obj.ref || ''),
    subdir: String(obj.subdir || ''),
    mount_dir: String(obj.mount_dir || ''),
    obs_path: String(obj.obs_path || ''),
    require_release_tag: Boolean(obj.require_release_tag),
  }
}

function hydrateModelSlotsToForm(slots) {
  const src = slots && typeof slots === 'object' ? slots : {}
  const out = {}
  for (const key of MODEL_SLOT_KEYS) {
    const item = src[key] && typeof src[key] === 'object' ? src[key] : {}
    out[key] = {
      id: String(item.id || ''),
      route: String(item.route || 'template') || 'template',
      base_url: String(item.base_url || item.url || ''),
      invite_code: String(item.invite_code || ''),
      secret_ref: String(item.secret_ref || ''),
    }
  }
  return out
}

/**
 * 将后端返回的 stage 对象（来自 chain_profiles 或历史批次详情）规范化回表单可编辑结构。
 */
export function normalizeStageToForm(stage, index = 0, fallbackDefaults = {}) {
  const s = stage && typeof stage === 'object' ? stage : {}
  const base = createEmptyStage(index)
  const batchSrcRaw = cleanCodeSource(s.batch_code_source) || cleanCodeSource(fallbackDefaults.default_batch_code_source) || {}
  const verifierSrcRaw = cleanCodeSource(s.verifier_code_source) || cleanCodeSource(fallbackDefaults.default_verifier_code_source) || {}
  const vc = s.verifier_config && typeof s.verifier_config === 'object' ? s.verifier_config : {}
  const sp = s.stage_params && typeof s.stage_params === 'object' ? s.stage_params : {}
  const mode = String(s.execution_mode || base.execution_mode)

  return {
    ...base,
    node_id: String(s.node_id || base.node_id),
    name: String(s.name || s.node_id || base.name),
    execution_mode: mode,
    harness_type: String(s.harness_type || 'dsh'),
    image_id: s.image_id !== undefined && s.image_id !== null ? Number(s.image_id) : null,
    image_name: String(s.image_name || ''),
    sandbox_config_id:
      s.sandbox_config_id !== undefined && s.sandbox_config_id !== null
        ? Number(s.sandbox_config_id)
        : null,
    sandbox_type: String(s.sandbox_type || 'linux'),
    code_repo_id: s.code_repo_id !== undefined && s.code_repo_id !== null ? Number(s.code_repo_id) : null,
    queue_id: String(s.queue_id || ''),
    max_concurrency: Math.max(1, Number(s.max_concurrency) || 4),
    batch_code_source: hydrateCodeSourceToForm(batchSrcRaw),
    verifier_code_source: hydrateCodeSourceToForm(verifierSrcRaw),
    model_slots: hydrateModelSlotsToForm(s.model_slots),
    verifier_config: {
      enabled: mode === 'produce_only' ? false : Boolean(vc.enabled ?? true),
      verifier_script_ref: String(vc.verifier_script_ref || vc.qc_script_ref || ''),
      enable_rules: Boolean(vc.enable_rules ?? true),
      enable_model_qc: Boolean(vc.enable_model_qc),
      enable_step_mask: Boolean(vc.enable_step_mask),
      enable_format_filter:
        vc.enable_format_filter !== undefined && vc.enable_format_filter !== null
          ? Boolean(vc.enable_format_filter)
          : Boolean(vc.enable_step_mask),
      frontend: Boolean(vc.frontend),
      min_turns: Math.max(1, Number(vc.min_turns) || 1),
      workers: Math.max(1, Number(vc.workers) || 2),
    },
    produce_driver: String(sp.produce_driver || 'auto').trim() || 'auto',
    harness_config_id:
      sp.harness_config_id !== undefined && sp.harness_config_id !== null
        ? Number(sp.harness_config_id)
        : null,
    scheme_preset: String(sp.scheme_preset || 'dsh_scheme_27').trim() || 'dsh_scheme_27',
    obs_upload: String(sp.obs_upload_mode || sp.obs_upload || 'auto').trim() || 'auto',
    timeout_seconds: Math.max(
      10,
      Math.min(
        MAX_STAGE_TIMEOUT_SECONDS,
        Number(sp.timeout_seconds || s.timeout_seconds) || DEFAULT_STAGE_TIMEOUT_SECONDS,
      ),
    ),
  }
}

/**
 * 构造 release-tag 远端准入预校验请求体（供前端「校验 release-tag」按钮调用）。
 */
export function buildValidateReleaseTagPayload(source, codeRepoId = null) {
  const s = source && typeof source === 'object' ? source : {}
  const repoUrl = String(s.repo_url || '').trim()
  const releaseTag = String(s.release_tag || s.tag || '').trim()
  const ref = String(s.ref || '').trim()
  const branch = String(s.branch || '').trim()
  const subdir = String(s.subdir || '').trim()
  const repoIdNum = codeRepoId ? Number(codeRepoId) : (s.code_repo_id ? Number(s.code_repo_id) : null)

  if (!repoUrl && !repoIdNum) {
    return { payload: null, error: '请先填写 Git repo_url 或选择已登记的代码仓' }
  }
  if (!releaseTag && !ref && !branch) {
    return { payload: null, error: '请先填写待校验的 release-tag（例如 release-20261221）' }
  }
  const payload = {
    repo_url: repoUrl,
    release_tag: releaseTag,
    tag: releaseTag,
    ref,
    branch,
    subdir,
    require_release_tag: true,
  }
  if (repoIdNum) payload.code_repo_id = repoIdNum
  return { payload, error: '' }
}

/**
 * 套用已保存的 chain_profiles 模板到新建链式批次表单（不覆盖用户已填写的用例数据）。
 */
export function buildFormFromChainProfile(profile, currentForm = {}) {
  const p = profile && typeof profile === 'object' ? profile : {}
  const stagesRaw = Array.isArray(p.stages) && p.stages.length > 0 ? p.stages : buildPresetStages('two_stage_default')
  const runCfg = p.run_config && typeof p.run_config === 'object' ? p.run_config : {}
  return {
    ...currentForm,
    specialty: String(p.specialty || currentForm.specialty || 'general'),
    topology: 'linear',
    obs_root: p.obs_root ? String(p.obs_root) : (currentForm.obs_root || ''),
    runner_mode: String(p.runner_mode || 'auto'),
    auto_start: runCfg.auto_start !== undefined ? Boolean(runCfg.auto_start) : Boolean(currentForm.auto_start ?? true),
    archive_config: p.archive_config
      ? normalizeArchiveConfigToForm(p.archive_config)
      : (currentForm.archive_config ? normalizeArchiveConfigToForm(currentForm.archive_config) : createDefaultArchiveConfig()),
    stages: stagesRaw.map((st, idx) =>
      normalizeStageToForm(st, idx, {
        default_batch_code_source: p.default_batch_code_source,
        default_verifier_code_source: p.default_verifier_code_source,
      }),
    ),
  }
}

/**
 * 从历史链式批次克隆配置到新建表单：
 * 完整复现阶段编排、队列/镜像、verifier_script_ref、双代码源、最终归档配置与运行参数，
 * 但绝不复制旧批次 ID、旧 OBS 根目录与旧任务用例数据。
 */
export function buildFormFromHistoricalBatch(batch, currentForm = {}) {
  const b = batch && typeof batch === 'object' ? batch : {}
  const stagesRaw = Array.isArray(b.stages) && b.stages.length > 0 ? b.stages : buildPresetStages('two_stage_default')
  const baseName = String(b.name || b.id || 'chain').trim()
  return {
    ...currentForm,
    name: `${baseName}-clone`,
    description: String(b.description || ''),
    specialty: String(b.specialty || 'general'),
    topology: 'linear',
    obs_root: '', // 绝不复用旧批次 OBS 根目录，防止覆盖历史产物
    runner_mode: String(b.runner_mode || 'auto'),
    auto_start: false,
    archive_config: normalizeArchiveConfigToForm(b.archive_config),
    stages: stagesRaw.map((st, idx) => normalizeStageToForm(st, idx)),
    // 不复制旧批次 cases / registration_id / OBS 路径，保留全新用例录入区
    case_input_mode: currentForm.case_input_mode || 'obs',
    registration_id: null,
    task_configs_obs: '',
    skills_obs: '',
    agents_obs: '',
    environments_obs: '',
    enable_sample_limit: false,
    sample_limit: 10,
  }
}

/**
 * 将当前新建抽屉表单配置打包为 POST / PUT /api/chains/profiles 请求体。
 */
export function buildSaveProfilePayload(form, meta = {}) {
  const profileName = String(meta?.name || '').trim()
  if (!profileName) {
    return { payload: null, error: '请填写团队模板名称' }
  }
  // 复用 buildCreateChainPayload 的阶段、代码源、归档配置与明文密钥校验（用虚拟用例占位）
  const checkRes = buildCreateChainPayload({
    ...form,
    name: profileName,
    case_input_mode: 'text',
    cases_text: 'case-template-placeholder',
  })
  if (checkRes.error || !checkRes.payload) {
    return { payload: null, error: checkRes.error || '阶段配置校验失败' }
  }
  const stages = checkRes.payload.stages
  // 提取首个非空批跑/质检代码源作为模板默认源提示（各阶段自身配置仍完整保留）
  const firstBatchSrc = stages.find((s) => s.batch_code_source)?.batch_code_source || null
  const firstVerifierSrc = stages.find((s) => s.verifier_code_source)?.verifier_code_source || null
  const payload = {
    name: profileName,
    description: String(meta?.description || '').trim(),
    specialty: checkRes.payload.specialty,
    topology: 'linear',
    obs_root: String(form?.obs_root || '').trim(),
    runner_mode: checkRes.payload.runner_mode,
    stages,
    default_batch_code_source: firstBatchSrc,
    default_verifier_code_source: firstVerifierSrc,
    run_config: {
      auto_start: Boolean(form?.auto_start),
    },
    is_default: Boolean(meta?.is_default),
  }
  if (checkRes.payload.archive_config) {
    payload.archive_config = checkRes.payload.archive_config
  }
  const secretErr = detectPlaintextSecret(payload, 'profile')
  if (secretErr) return { payload: null, error: secretErr }
  return { payload, error: '' }
}

function cleanModelSlots(slots) {
  const out = {}
  if (!slots || typeof slots !== 'object') return out
  for (const key of MODEL_SLOT_KEYS) {
    const item = slots[key]
    if (!item || typeof item !== 'object') continue
    const id = String(item.id || '').trim()
    const baseUrl = String(item.base_url || item.url || '').trim()
    const inviteCode = String(item.invite_code || '').trim()
    const secretRef = String(item.secret_ref || '').trim()
    if (!id && !baseUrl && !inviteCode && !secretRef) continue
    out[key] = {
      id,
      route: String(item.route || 'template').trim() || 'template',
    }
    if (baseUrl) out[key].base_url = baseUrl
    if (inviteCode) out[key].invite_code = inviteCode
    if (secretRef) out[key].secret_ref = secretRef
  }
  return out
}

/**
 * 将前端表单状态归一化为 POST /api/chains 请求体，并在提交前进行校验。
 * 返回 { payload, error }。
 */
export function buildCreateChainPayload(form, options = {}) {
  const maxCases = Math.max(1, Number(options?.maxCases) || DEFAULT_MAX_CHAIN_CASES)
  const name = String(form?.name || '').trim()
  if (!name) return { payload: null, error: '请填写链式批次名称' }

  const topology = String(form?.topology || 'linear').trim().toLowerCase()
  if (topology !== 'linear') {
    return { payload: null, error: '首版仅支持单题线性多阶段串联（linear），Fan-in 为二期预留' }
  }

  const rawStages = Array.isArray(form?.stages) ? form.stages : []
  if (rawStages.length === 0) {
    return { payload: null, error: '请至少配置 1 个执行阶段' }
  }

  const seenNodeIds = new Set()
  const stages = []
  for (let i = 0; i < rawStages.length; i += 1) {
    const s = rawStages[i]
    const nodeId = String(s.node_id || '').trim()
    if (!nodeId || !SAFE_SEGMENT_RE.test(nodeId)) {
      return {
        payload: null,
        error: `阶段 #${i + 1} 的 node_id 非法（仅允许字母、数字、_、.、-）`,
      }
    }
    if (seenNodeIds.has(nodeId)) {
      return { payload: null, error: `阶段 node_id 重复: ${nodeId}` }
    }
    seenNodeIds.add(nodeId)

    const mode = String(s.execution_mode || 'produce_and_verify')
    const maxConc = Math.max(1, Math.min(10000, Number(s.max_concurrency) || 1))
    const stageObj = {
      node_id: nodeId,
      name: String(s.name || '').trim() || nodeId,
      execution_mode: mode,
      harness_type: String(s.harness_type || 'dsh').trim() || 'dsh',
      image_id: s.image_id ? Number(s.image_id) : null,
      image_name: String(s.image_name || '').trim(),
      sandbox_config_id: s.sandbox_config_id ? Number(s.sandbox_config_id) : null,
      sandbox_type: String(s.sandbox_type || 'linux').trim() || 'linux',
      code_repo_id: s.code_repo_id ? Number(s.code_repo_id) : null,
      queue_id: String(s.queue_id || '').trim(),
      max_concurrency: maxConc,
      model_slots: cleanModelSlots(s.model_slots),
      stage_params: {},
    }

    const timeoutSec = Number(s.timeout_seconds)
    if (timeoutSec && timeoutSec >= 5) {
      stageObj.stage_params.timeout_seconds = timeoutSec
    }
    const prodDriver = String(s.produce_driver || '').trim()
    if (prodDriver && prodDriver !== 'auto') {
      stageObj.stage_params.produce_driver = prodDriver
    }
    if (s.harness_config_id) {
      stageObj.stage_params.harness_config_id = Number(s.harness_config_id)
    }
    const schemePreset = String(s.scheme_preset || '').trim()
    if (schemePreset) {
      stageObj.stage_params.scheme_preset = schemePreset
    }
    const obsUpload = String(s.obs_upload || '').trim()
    if (obsUpload && obsUpload !== 'auto') {
      stageObj.stage_params.obs_upload_mode = obsUpload
    }

    const batchSrc = cleanCodeSource(s.batch_code_source)
    if (batchSrc) stageObj.batch_code_source = batchSrc
    const verifierSrc = cleanCodeSource(s.verifier_code_source)
    if (verifierSrc) stageObj.verifier_code_source = verifierSrc

    if (mode === 'produce_only') {
      stageObj.verifier_config = { enabled: false, frontend: Boolean(s.verifier_config?.frontend) }
    } else {
      const vc = s.verifier_config || {}
      stageObj.verifier_config = {
        enabled: true,
        verifier_script_ref: String(vc.verifier_script_ref || '').trim(),
        enable_rules: Boolean(vc.enable_rules ?? true),
        enable_model_qc: Boolean(vc.enable_model_qc),
        enable_step_mask: Boolean(vc.enable_step_mask),
        enable_format_filter: Boolean(vc.enable_format_filter),
        frontend: Boolean(vc.frontend),
        min_turns: Math.max(1, Number(vc.min_turns) || 1),
        workers: Math.max(1, Number(vc.workers) || 2),
      }
    }

    stages.push(stageObj)
  }

  const payload = {
    name,
    description: String(form.description || '').trim(),
    specialty: String(form.specialty || 'general').trim() || 'general',
    topology: 'linear',
    obs_root: String(form.obs_root || '').trim(),
    runner_mode: String(form.runner_mode || 'auto').trim() || 'auto',
    auto_start: Boolean(form.auto_start),
    stages,
  }

  if (form?.archive_config && typeof form.archive_config === 'object') {
    const archRes = buildArchiveConfigPayload(form.archive_config)
    if (archRes.error) return { payload: null, error: archRes.error }
    if (archRes.config) {
      payload.archive_config = archRes.config
    }
  }

  const caseInputMode = form.case_input_mode || 'text'
  if (caseInputMode === 'obs') {
    const prevCheck = buildObsCasesPreviewPayload(form, { maxCases })
    if (prevCheck.error || !prevCheck.payload) {
      return { payload: null, error: prevCheck.error || 'OBS 四路径校验失败' }
    }
    const op = prevCheck.payload
    if (op.registration_id) payload.registration_id = op.registration_id
    if (op.task_configs_obs) {
      payload.task_configs_obs = op.task_configs_obs
      payload.dataset_obs_path = op.task_configs_obs
    }
    if (op.skills_obs) payload.skills_obs = op.skills_obs
    if (op.agents_obs) payload.agents_obs = op.agents_obs
    if (op.environments_obs) payload.environments_obs = op.environments_obs
    if (op.sample_limit) payload.sample_limit = op.sample_limit
  } else if (caseInputMode === 'text') {
    const { cases, error } = parseCasesText(form.cases_text)
    if (error) return { payload: null, error }
    if (cases.length === 0) return { payload: null, error: '请至少输入 1 条任务用例（JSON / JSONL 或每行一个 case_id）' }
    if (cases.length > maxCases) return { payload: null, error: `单批次最多支持 ${maxCases} 条任务（当前 ${cases.length} 条）` }
    payload.cases = cases
  } else if (caseInputMode === 'form') {
    const rows = Array.isArray(form.cases_rows) ? form.cases_rows : []
    const cleaned = []
    const seen = new Set()
    for (let i = 0; i < rows.length; i += 1) {
      const cid = String(rows[i]?.case_id || '').trim()
      if (!cid || !SAFE_SEGMENT_RE.test(cid)) {
        return { payload: null, error: `用例表单第 ${i + 1} 行 case_id 非法` }
      }
      if (seen.has(cid)) return { payload: null, error: `用例表单 case_id 重复: ${cid}` }
      seen.add(cid)
      cleaned.push({
        case_id: cid,
        prompt: String(rows[i]?.prompt || ''),
        task_config_path: String(rows[i]?.task_config_path || ''),
        artifact_uri: String(rows[i]?.artifact_uri || ''),
        metadata: {},
      })
    }
    if (cleaned.length === 0) return { payload: null, error: '请至少添加 1 条任务用例' }
    if (cleaned.length > maxCases) return { payload: null, error: `单批次最多支持 ${maxCases} 条任务` }
    payload.cases = cleaned
  } else if (caseInputMode === 'dataset') {
    if (form.registration_id) payload.registration_id = Number(form.registration_id)
    if (form.dataset_obs_path) payload.dataset_obs_path = String(form.dataset_obs_path).trim()
    const cnt = Number(form.case_count)
    if (cnt > 0) {
      if (cnt > maxCases) {
        return { payload: null, error: `单批次最多支持 ${maxCases} 条任务（当前填写 ${cnt} 条）` }
      }
      payload.case_count = cnt
    }
    if (!payload.registration_id && !(cnt > 0)) {
      return { payload: null, error: '请选择数据集登记或指定生成的用例数量' }
    }
  }

  const secretErr = detectPlaintextSecret(payload)
  if (secretErr) return { payload: null, error: secretErr }

  return { payload, error: '' }
}

export function buildRerunPayload({
  caseIds = [],
  stageIndex = null,
  nodeId = '',
  onlyFailedOrRejected = false,
  continueDownstream = true,
  allowWithoutUpstreamPass = false,
} = {}) {
  const payload = {
    case_ids: Array.isArray(caseIds) ? caseIds.filter(Boolean) : [],
    only_failed_or_rejected: Boolean(onlyFailedOrRejected),
    continue_downstream: Boolean(continueDownstream),
    allow_without_upstream_pass: Boolean(allowWithoutUpstreamPass),
  }
  if (stageIndex !== null && stageIndex !== undefined && stageIndex !== '') {
    payload.stage_index = Number(stageIndex)
  } else if (nodeId) {
    payload.node_id = String(nodeId).trim()
  }
  return payload
}

/**
 * 计算漏斗阶段进度条各状态分段占比。
 */
export function computeFunnelSegments(item) {
  const total = Math.max(0, Number(item?.total) || 0)
  if (total === 0) return []
  const defs = [
    { key: 'pass', count: Number(item.pass_count) || 0, color: '#10b981', label: '通过' },
    { key: 'running', count: Number(item.running) || 0, color: '#6366f1', label: '运行中' },
    { key: 'queued', count: Number(item.queued) || 0, color: '#93c5fd', label: '排队中' },
    { key: 'reject', count: Number(item.reject_count) || 0, color: '#f59e0b', label: '拒收' },
    { key: 'error', count: Number(item.error_count) || 0, color: '#ef4444', label: '异常' },
    { key: 'skipped', count: Number(item.skipped_count) || 0, color: '#cbd5e1', label: '短路跳过' },
    { key: 'pending', count: Number(item.pending) || 0, color: '#e2e8f0', label: '待执行' },
  ]
  return defs
    .filter((d) => d.count > 0)
    .map((d) => ({
      ...d,
      pct: Math.max(1, Math.round((d.count / total) * 1000) / 10),
    }))
}

export function formatBytes(bytes) {
  const n = Number(bytes) || 0
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  return `${(n / (1024 * 1024)).toFixed(2)} MB`
}

export function formatTimeShort(ts) {
  if (!ts) return '—'
  const str = String(ts)
  if (str.length >= 19) {
    return str.slice(0, 19).replace('T', ' ')
  }
  return str
}

function _isTemplateQcActive(qc) {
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

function _qcFlagList(qc) {
  if (!qc || typeof qc !== 'object') return []
  const flags = []
  if (qc.enable_rules !== false) flags.push('规则质检')
  if (qc.enable_model_qc) flags.push('模型质检')
  if (qc.enable_step_mask) flags.push('Step Mask')
  if (qc.enable_format_filter) flags.push('格式过滤')
  if (qc.frontend) flags.push('前端渲染')
  return flags
}

/**
 * 为「新建链式任务」极简抽屉生成所选配置模板（config_templates）的只读摘要视图（TEAM-286）。
 * 与服务端 chain_template_compiler.py 保持一致的阶段与默认归档策略语义。
 */
export function buildTemplatePreviewSummary(template) {
  if (!template || typeof template !== 'object') return null
  const pipe = template.pipeline_config && typeof template.pipeline_config === 'object' ? template.pipeline_config : {}
  const qc = template.qc_config && typeof template.qc_config === 'object' ? template.qc_config : {}
  const hc = template.harness_config && typeof template.harness_config === 'object' ? template.harness_config : {}
  const mc = template.model_config && typeof template.model_config === 'object' ? template.model_config : {}
  const arch = template.archive_config && typeof template.archive_config === 'object' ? template.archive_config : {}
  const tags = Array.isArray(template.tags) ? template.tags.filter(Boolean) : []

  const defaultHarness = String(template.harness_type || hc.harness_type || 'dsh').trim() || 'dsh'
  const defaultImage = String(template.image_name || '').trim()
  const defaultQueue = String(hc.queue_id || '').trim()
  const defaultConc = Math.max(1, Number(hc.concurrent_num) || 4)
  const defaultTimeout = Number(hc.timeout_seconds || pipe.timeout_seconds) || DEFAULT_STAGE_TIMEOUT_SECONDS
  const hasTplQc = _isTemplateQcActive(qc)

  const rawNodes = Array.isArray(pipe.nodes) ? [...pipe.nodes] : []
  rawNodes.sort((a, b) => (Number(a?.order ?? 0) || 0) - (Number(b?.order ?? 0) || 0))

  const nodes = rawNodes.length > 0
    ? rawNodes
    : [
        {
          node_id: 'stage-1',
          name: hasTplQc ? '阶段 1：批跑与质检' : '阶段 1：批跑生产',
          execution_mode: hasTplQc ? 'produce_and_verify' : 'produce_only',
          harness_type: defaultHarness,
          image: defaultImage,
          queue_id: defaultQueue,
          max_concurrency: defaultConc,
          timeout_seconds: defaultTimeout,
        },
      ]

  let tailQcIdx = -1
  if (hasTplQc) {
    const lastIdx = nodes.length - 1
    const lastMode = String(nodes[lastIdx]?.execution_mode || '').trim().toLowerCase()
    if (lastMode === 'verify_only') {
      tailQcIdx = lastIdx
    } else {
      for (let i = nodes.length - 1; i >= 0; i -= 1) {
        if (String(nodes[i]?.execution_mode || '').trim().toLowerCase() !== 'verify_only') {
          tailQcIdx = i
          break
        }
      }
      if (tailQcIdx < 0) tailQcIdx = lastIdx
    }
  }

  const stages = nodes.map((node, idx) => {
    const qcOv = node?.qc_override && typeof node.qc_override === 'object' ? node.qc_override : null
    const hasNodeQc = _isTemplateQcActive(qcOv)
    const explicitMode = String(node?.execution_mode || '').trim().toLowerCase()
    let qcSource = 'none'
    let effQc = null
    let execMode = explicitMode
    if (hasNodeQc) {
      qcSource = 'node_override'
      effQc = qcOv
      execMode = explicitMode === 'verify_only' ? 'verify_only' : 'produce_and_verify'
    } else if (hasTplQc && idx === tailQcIdx) {
      qcSource = 'template_default'
      effQc = qc
      execMode = explicitMode === 'verify_only' ? 'verify_only' : 'produce_and_verify'
    } else {
      execMode = ['produce_and_verify', 'produce_only', 'verify_only'].includes(explicitMode)
        ? explicitMode
        : 'produce_only'
    }
    const modeMeta = EXECUTION_MODE_META[execMode] || EXECUTION_MODE_META.produce_and_verify
    const code = node?.code && typeof node.code === 'object' ? node.code : {}
    const codeRef = String(code.tag || code.release_tag || code.branch || code.ref || '').trim()
    return {
      stageIndex: idx,
      nodeId: String(node?.node_id || `stage-${idx + 1}`),
      name: String(node?.name || node?.node_id || `阶段 ${idx + 1}`),
      executionMode: execMode,
      executionModeShort: modeMeta.short,
      executionModeTagType: modeMeta.tagType,
      harnessType: String(node?.harness_type || defaultHarness),
      image: String(node?.image || node?.image_name || defaultImage),
      queueId: String(node?.queue_id || defaultQueue),
      maxConcurrency: Math.max(1, Number(node?.max_concurrency) || defaultConc),
      timeoutSeconds: Number(node?.timeout_seconds) || defaultTimeout,
      batchCodeRef: codeRef,
      qcSource,
      qcLabel: effQc
        ? String(effQc.tag || effQc.release_tag || effQc.qc_pipeline || effQc.entrypoint || '内联质检')
        : '',
      qcFlags: effQc ? _qcFlagList(effQc) : [],
    }
  })

  const roleDefs = [
    ['main', 'Main 主模型', mc.main],
    ['evaluator', 'Evaluator 评测', mc.evaluator],
    ['user', 'User 模拟', mc.user],
    ['qc', 'QC 质检', mc.qc || qc.qc_model],
  ]
  const models = roleDefs
    .map(([key, label, role]) => {
      const r = role && typeof role === 'object' ? role : {}
      const modelName = String(r.model_name || r.id || (key === 'main' ? template.model_id : '') || '').trim()
      const url = String(r.url || r.base_url || (key === 'main' ? template.model_base_url : '') || '').trim()
      const inviteCode = String(r.invite_code || (key === 'main' ? template.invite_code : '') || '').trim()
      const secretRef = String(r.secret_ref || '').trim()
      if (!modelName && !url && !secretRef) return null
      return { key, label, modelName: modelName || '—', url, inviteCode, secretRef }
    })
    .filter(Boolean)

  const archiveEnabled = Boolean(arch.enabled)
  const archiveMode = String(arch.mode || 'manual')
  const archiveMicroBatchSize = Math.max(1, Number(arch.micro_batch_size) || 20)
  const archiveModeLabel = !archiveEnabled
    ? '未开启自动归档（可随时手动归档）'
    : archiveMode === 'auto_streaming'
      ? `自动流式微批归档（每 ${archiveMicroBatchSize} 题 + 结束兜底）`
      : '手动触发归档'

  const tagSpecialtyMap = { 前端: 'frontend', frontend: 'frontend', 搜索: 'search', search: 'search', 金融: 'finance', finance: 'finance' }
  let specialty = String(pipe.specialty || '').trim().toLowerCase()
  if (!specialty) {
    for (const t of tags) {
      if (tagSpecialtyMap[t] || tagSpecialtyMap[String(t).toLowerCase()]) {
        specialty = tagSpecialtyMap[t] || tagSpecialtyMap[String(t).toLowerCase()]
        break
      }
    }
  }
  specialty = specialty || 'general'

  return {
    id: Number(template.id) || 0,
    name: String(template.name || ''),
    description: String(template.description || ''),
    harnessType: defaultHarness,
    runnerMode: String(pipe.runner_mode || 'auto'),
    specialty,
    tags,
    synthesizedSingleStage: rawNodes.length === 0,
    stages,
    models,
    qc: {
      enabled: hasTplQc,
      repoUrl: String(qc.repo_url || ''),
      tag: String(qc.tag || qc.release_tag || ''),
      entrypoint: String(qc.entrypoint || ''),
      qcPipeline: String(qc.qc_pipeline || qc.pipeline || ''),
      flags: hasTplQc ? _qcFlagList(qc) : [],
      workers: Number(qc.workers) || 2,
      minTurns: Number(qc.min_turns) || 1,
    },
    archive: {
      enabled: archiveEnabled,
      mode: archiveMode,
      modeLabel: archiveModeLabel,
      microBatchSize: archiveMicroBatchSize,
      targetObsPath: String(arch.target_obs_path || ''),
      allowOverride: arch.allow_override_at_archive !== undefined ? Boolean(arch.allow_override_at_archive) : true,
      uploadToObs: arch.upload_to_obs !== undefined ? Boolean(arch.upload_to_obs) : true,
    },
  }
}

/**
 * 极简「新建链式任务」表单校验与请求体构造（TEAM-286）。
 * 仅提交 config_template_id + 任务级必需输入，底层阶段/镜像/队列/并发/模型/质检/默认归档策略
 * 全部由服务端基于配置模板编译并固化快照。
 */
export function buildMinimalCreateChainPayload(form, options = {}) {
  const maxCases = Math.max(1, Number(options?.maxCases) || DEFAULT_MAX_CHAIN_CASES)
  const templateId = Number(form?.config_template_id)
  if (!Number.isInteger(templateId) || templateId <= 0) {
    return { payload: null, error: '请先选择一个配置模板（可在「配置模板」页面创建与维护）' }
  }

  const name = String(form?.name || '').trim()
  if (!name) {
    return { payload: null, error: '请填写批次名称' }
  }

  const obsRoot = String(form?.obs_root || '').trim()
  if (obsRoot && !isValidObsDirUri(obsRoot)) {
    return { payload: null, error: 'OBS 根目录格式无效（需为 obs://<bucket>/<prefix>，禁止路径穿越与空白字符）' }
  }

  const archiveTargetCheck = validateArchiveTargetPath(form?.archive_target_obs_path ?? '', { allowEmpty: true })
  if (archiveTargetCheck.error) {
    return { payload: null, error: archiveTargetCheck.error }
  }

  const payload = {
    config_template_id: templateId,
    name,
    description: String(form?.description || '').trim(),
    auto_start: Boolean(form?.auto_start),
  }
  if (obsRoot) {
    payload.obs_root = obsRoot
  }
  if (archiveTargetCheck.normalized) {
    payload.archive_target_obs_path = archiveTargetCheck.normalized
  }

  const caseInputMode = form?.case_input_mode || 'obs'
  if (caseInputMode === 'obs') {
    const prevCheck = buildObsCasesPreviewPayload(form, { maxCases })
    if (prevCheck.error || !prevCheck.payload) {
      return { payload: null, error: prevCheck.error || 'OBS 四路径校验失败' }
    }
    const op = prevCheck.payload
    if (op.registration_id) payload.registration_id = op.registration_id
    if (op.task_configs_obs) {
      payload.task_configs_obs = op.task_configs_obs
      payload.dataset_obs_path = op.task_configs_obs
    }
    if (op.skills_obs) payload.skills_obs = op.skills_obs
    if (op.agents_obs) payload.agents_obs = op.agents_obs
    if (op.environments_obs) payload.environments_obs = op.environments_obs
    if (op.sample_limit) payload.sample_limit = op.sample_limit
  } else if (caseInputMode === 'text') {
    const { cases, error } = parseCasesText(form?.cases_text)
    if (error) return { payload: null, error }
    if (cases.length === 0) return { payload: null, error: '请至少输入 1 条任务用例（JSON / JSONL 或每行一个 case_id）' }
    if (cases.length > maxCases) return { payload: null, error: `单批次最多支持 ${maxCases} 条任务（当前 ${cases.length} 条）` }
    payload.cases = cases
  } else if (caseInputMode === 'form') {
    const rows = Array.isArray(form?.cases_rows) ? form.cases_rows : []
    const cleaned = []
    const seen = new Set()
    for (let i = 0; i < rows.length; i += 1) {
      const cid = String(rows[i]?.case_id || '').trim()
      if (!cid || !SAFE_SEGMENT_RE.test(cid)) {
        return { payload: null, error: `用例表单第 ${i + 1} 行 case_id 非法` }
      }
      if (seen.has(cid)) return { payload: null, error: `用例表单 case_id 重复: ${cid}` }
      seen.add(cid)
      cleaned.push({
        case_id: cid,
        prompt: String(rows[i]?.prompt || ''),
        task_config_path: String(rows[i]?.task_config_path || ''),
        artifact_uri: String(rows[i]?.artifact_uri || ''),
        metadata: {},
      })
    }
    if (cleaned.length === 0) return { payload: null, error: '请至少添加 1 条任务用例' }
    if (cleaned.length > maxCases) return { payload: null, error: `单批次最多支持 ${maxCases} 条任务` }
    payload.cases = cleaned
  } else if (caseInputMode === 'dataset') {
    if (form?.registration_id) payload.registration_id = Number(form.registration_id)
    if (form?.dataset_obs_path) payload.dataset_obs_path = String(form.dataset_obs_path).trim()
    const cnt = Number(form?.case_count)
    if (cnt > 0) {
      if (cnt > maxCases) {
        return { payload: null, error: `单批次最多支持 ${maxCases} 条任务（当前填写 ${cnt} 条）` }
      }
      payload.case_count = cnt
    }
    if (!payload.registration_id && !(cnt > 0)) {
      return { payload: null, error: '请选择数据集登记或指定生成的用例数量' }
    }
  }

  const secretErr = detectPlaintextSecret(payload)
  if (secretErr) return { payload: null, error: secretErr }

  return { payload, error: '' }
}

// ==================== TEAM-329: 全参数多 Tab 表单 / 列表与详情对齐辅助 ====================

export const CHAIN_AGENT_ROLE_OPTIONS = [
  { value: 'simulator', label: '用户模拟 (simulator)' },
  { value: 'evaluator', label: '评测模型 (evaluator)' },
  { value: 'qc', label: '内联质检 (qc)' },
]

/**
 * 将相对路径或 obs:// 路径统一规范为 obs://<bucket>/<path>（不带末尾斜杠）。
 * 兼容 CreateInstance 习惯的相对路径与原生链式编排的完整 obs:// 路径。
 */
export function normalizeObsInputUri(raw, bucketRoot = '') {
  const text = String(raw || '').trim()
  if (!text) return ''
  if (text.startsWith('obs://')) {
    return text.replace(/\/+$/, '')
  }
  if (text.includes('://') || text.startsWith('/')) {
    return text
  }
  const bucket = String(bucketRoot || '').trim().replace(/\/+$/, '')
  if (!bucket) return text
  const rel = text.replace(/^\/+|\/+$/g, '')
  if (!rel) return bucket
  return `${bucket}/${rel}`
}

export function createDefaultAgentSlot(role = 'simulator', overrides = {}) {
  const defaultNames = {
    simulator: 'user_simulator',
    evaluator: 'evaluator',
    qc: 'qc_judge',
  }
  return {
    name: defaultNames[role] || role || 'user_simulator',
    role: ['simulator', 'evaluator', 'qc'].includes(role) ? role : 'simulator',
    model: '',
    provider: '',
    base_url: '',
    api: '',
    invite_code: '',
    secret_ref: '',
    ...overrides,
  }
}

export function inferAgentRole(agent) {
  const explicit = String(agent?.role || '').trim().toLowerCase()
  if (['simulator', 'evaluator', 'qc'].includes(explicit)) return explicit
  const nm = String(agent?.name || '').trim().toLowerCase()
  if (nm.includes('eval')) return 'evaluator'
  if (nm.includes('qc') || nm.includes('judge') || nm.includes('verif')) return 'qc'
  return 'simulator'
}

export function createFullChainForm(overrides = {}) {
  const harness = String(overrides.harness_type || 'dsh')
  const conc = Math.max(1, Number(overrides.concurrent_num) || 16)
  return {
    config_template_id: null,
    name: '',
    task_name: '',
    description: '',
    auto_start: true,
    harness_type: harness,
    harness_config_id: null,
    harness_config_version_id: null,
    concurrent_num: conc,
    // Tab 1: OBS配置 & 任务用例
    case_input_mode: 'obs',
    registration_id: null,
    skills_obs: '',
    default_skills: '',
    agents_obs: '',
    task_configs_obs: '',
    environments_obs: '',
    obs_root: '',
    enable_sample_limit: false,
    sample_limit: 10,
    cases_text: '',
    cases_rows: [{ case_id: 'case-001', prompt: '', task_config_path: '', artifact_uri: '' }],
    case_count: 5,
    // Tab 2: Harness配置（主模型）
    model_base_url: '',
    invite_code: '',
    model_secret_ref: '',
    model_api_type: '',
    model_id: '',
    // Tab 3: 用户模拟配置（子角色模型槽）
    agents: [createDefaultAgentSlot('simulator')],
    // Tab 4: 高级配置
    start_index: 0,
    total_num: 0,
    max_ttl_second: 36000,
    sandbox_config_id: 0,
    image_name: '',
    suffix_api_keys: true,
    proxy_enable: false,
    code_repo_id: null,
    queue_id: '',
    runner_mode: 'auto',
    specialty: 'general',
    produce_driver: 'auto',
    obs_upload: 'auto',
    // Tab 5: 链式编排配置
    topology: 'linear',
    stages: [
      createEmptyStage(0, {
        node_id: 'stage-1-produce',
        name: '阶段1 生产 + 原沙箱内联质检',
        execution_mode: 'produce_and_verify',
        harness_type: harness,
        max_concurrency: conc,
      }),
    ],
    archive_config: createDefaultArchiveConfig(),
    ...overrides,
  }
}

function _buildQcStageFieldsFromTemplateQc(qc) {
  const src = qc && typeof qc === 'object' ? qc : {}
  const repoUrl = String(src.repo_url || '').trim()
  const tag = String(src.tag || src.release_tag || '').trim()
  const subdir = String(src.subdir || '').trim()
  const entrypoint = String(src.entrypoint || '').trim()
  const qcPipeline = String(src.qc_pipeline || src.pipeline || '').trim()

  const verifierCodeSource = {
    source_type: 'git',
    repo_url: repoUrl,
    branch: '',
    tag,
    ref: '',
    subdir,
    mount_dir: '',
    obs_path: '',
    require_release_tag: Boolean(src.require_release_tag),
  }
  const verifierConfig = {
    enabled: true,
    verifier_script_ref: entrypoint && entrypoint.includes('@') ? entrypoint : '',
    qc_pipeline: qcPipeline,
    enable_rules: src.enable_rules !== undefined ? Boolean(src.enable_rules) : true,
    enable_model_qc: Boolean(src.enable_model_qc),
    enable_step_mask: Boolean(src.enable_step_mask),
    enable_format_filter:
      src.enable_format_filter !== undefined && src.enable_format_filter !== null
        ? Boolean(src.enable_format_filter)
        : Boolean(src.enable_step_mask),
    frontend: Boolean(src.frontend),
    min_turns: Math.max(1, Number(src.min_turns) || 1),
    workers: Math.max(1, Number(src.workers) || 2),
  }
  return { verifierCodeSource, verifierConfig }
}

/**
 * 选中 config_templates 后，将其配置自动预填到完整多 Tab 表单（可选预填，用户可继续修改任意字段）。
 * 保留用户已填写的批次名、任务标识、备注和 OBS 输入路径。
 */
export function applyConfigTemplateToFullForm(currentForm, template) {
  const base = createFullChainForm(currentForm || {})
  if (!template || typeof template !== 'object') {
    return { ...base, config_template_id: null }
  }
  const summary = buildTemplatePreviewSummary(template)
  const pipe = template.pipeline_config && typeof template.pipeline_config === 'object' ? template.pipeline_config : {}
  const qc = template.qc_config && typeof template.qc_config === 'object' ? template.qc_config : {}
  const hc = template.harness_config && typeof template.harness_config === 'object' ? template.harness_config : {}
  const mc = template.model_config && typeof template.model_config === 'object' ? template.model_config : {}

  const mainRole = mc.main && typeof mc.main === 'object' ? mc.main : {}
  const evalRole = mc.evaluator && typeof mc.evaluator === 'object' ? mc.evaluator : {}
  const userRole = mc.user && typeof mc.user === 'object' ? mc.user : {}
  const qcRole = (mc.qc && typeof mc.qc === 'object' ? mc.qc : null) || (qc.qc_model && typeof qc.qc_model === 'object' ? qc.qc_model : {}) || {}

  const harnessType = String(template.harness_type || hc.harness_type || base.harness_type || 'dsh').trim() || 'dsh'
  // 与后端 chain_template_compiler.py 保持一致：优先采用首节点 max_concurrency，避免单阶段模板
  // 在节点里配 1000 而 harness_config.concurrent_num 仍为默认值 4 时被反向覆盖回 4。
  const firstNodeConc = Number(summary?.stages?.[0]?.maxConcurrency) || 0
  const conc = Math.max(1, firstNodeConc || Number(hc.concurrent_num) || base.concurrent_num || 16)
  const timeoutSec = Number(hc.timeout_seconds || pipe.timeout_seconds) || DEFAULT_STAGE_TIMEOUT_SECONDS
  const maxTtl = Math.min(36000, Math.max(1800, timeoutSec + 600))

  // 构造用户模拟/评测/质检 agent 列表（绝不带入明文 api_key）
  const agents = []
  const pushRoleIfPresent = (roleKey, name, r) => {
    const model = String(r?.model_name || r?.id || '').trim()
    const url = String(r?.url || r?.base_url || '').trim()
    const inv = String(r?.invite_code || '').trim()
    const sref = String(r?.secret_ref || '').trim()
    if (model || url || inv || sref) {
      agents.push(
        createDefaultAgentSlot(roleKey, {
          name,
          model,
          base_url: url,
          invite_code: inv,
          secret_ref: sref,
          api: String(r?.api || r?.api_type || ''),
          provider: String(r?.provider || ''),
        }),
      )
    }
  }
  pushRoleIfPresent('simulator', 'user_simulator', userRole)
  pushRoleIfPresent('evaluator', 'evaluator', evalRole)
  pushRoleIfPresent('qc', 'qc_judge', qcRole)
  if (agents.length === 0) {
    try {
      const legacyAgents = JSON.parse(template.agents_json || '[]')
      if (Array.isArray(legacyAgents) && legacyAgents.length > 0) {
        legacyAgents.forEach((a) => {
          agents.push(
            createDefaultAgentSlot(inferAgentRole(a), {
              name: String(a.name || 'user_simulator'),
              model: String(a.model || ''),
              provider: String(a.provider || ''),
              base_url: String(a.base_url || ''),
              api: String(a.api || ''),
              invite_code: String(a.invite_code || ''),
              secret_ref: String(a.secret_ref || ''),
            }),
          )
        })
      }
    } catch {
      // ignore invalid legacy agents_json
    }
  }
  if (agents.length === 0) {
    agents.push(createDefaultAgentSlot('simulator'))
  }

  // 编译阶段列表（与服务端 chain_template_compiler.py 保持一致）
  const rawNodes = Array.isArray(pipe.nodes) ? [...pipe.nodes] : []
  rawNodes.sort((a, b) => (Number(a?.order ?? 0) || 0) - (Number(b?.order ?? 0) || 0))
  const hasTplQc = _isTemplateQcActive(qc)
  let tailQcIdx = -1
  if (hasTplQc && rawNodes.length > 0) {
    const lastIdx = rawNodes.length - 1
    if (String(rawNodes[lastIdx]?.execution_mode || '').trim().toLowerCase() === 'verify_only') {
      tailQcIdx = lastIdx
    } else {
      for (let i = rawNodes.length - 1; i >= 0; i -= 1) {
        if (String(rawNodes[i]?.execution_mode || '').trim().toLowerCase() !== 'verify_only') {
          tailQcIdx = i
          break
        }
      }
      if (tailQcIdx < 0) tailQcIdx = lastIdx
    }
  }

  const stages =
    rawNodes.length > 0
      ? rawNodes.map((n, idx) => {
          const qcOv = n?.qc_override && typeof n.qc_override === 'object' ? n.qc_override : null
          const hasNodeQc = _isTemplateQcActive(qcOv)
          const explicitMode = String(n?.execution_mode || '').trim().toLowerCase()
          let effQc = null
          let execMode = explicitMode
          if (hasNodeQc) {
            effQc = qcOv
            execMode = explicitMode === 'verify_only' ? 'verify_only' : 'produce_and_verify'
          } else if (hasTplQc && idx === tailQcIdx) {
            effQc = qc
            execMode = explicitMode === 'verify_only' ? 'verify_only' : 'produce_and_verify'
          } else {
            execMode = ['produce_and_verify', 'produce_only', 'verify_only'].includes(explicitMode)
              ? explicitMode
              : 'produce_only'
          }
          const qcBuilt = effQc ? _buildQcStageFieldsFromTemplateQc(effQc) : null
          const nodeCode = n?.code && typeof n.code === 'object' ? n.code : {}
          return createEmptyStage(idx, {
            node_id: String(n?.node_id || `stage-${idx + 1}`),
            name: String(n?.name || n?.node_id || `阶段 ${idx + 1}`),
            execution_mode: execMode,
            harness_type: String(n?.harness_type || harnessType),
            image_name: String(n?.image || n?.image_name || template.image_name || ''),
            sandbox_config_id: n?.sandbox_config_id ? Number(n.sandbox_config_id) : (hc.sandbox_config_id ? Number(hc.sandbox_config_id) : null),
            code_repo_id: nodeCode.code_repo_id ? Number(nodeCode.code_repo_id) : (template.code_repo_id ? Number(template.code_repo_id) : null),
            queue_id: String(n?.queue_id || hc.queue_id || ''),
            max_concurrency: Math.max(1, Number(n?.max_concurrency) || conc),
            batch_code_source: hydrateCodeSourceToForm(nodeCode),
            verifier_code_source: qcBuilt ? qcBuilt.verifierCodeSource : hydrateCodeSourceToForm({}),
            verifier_config: qcBuilt
              ? qcBuilt.verifierConfig
              : {
                  enabled: execMode !== 'produce_only',
                  verifier_script_ref: '',
                  enable_rules: execMode !== 'produce_only',
                  enable_model_qc: false,
                  enable_step_mask: false,
                  enable_format_filter: false,
                  frontend: false,
                  min_turns: 1,
                  workers: 2,
                },
            produce_driver: String(n?.produce_driver || hc.produce_driver || 'auto'),
            harness_config_id: n?.harness_config_id ? Number(n.harness_config_id) : (hc.harness_config_id ? Number(hc.harness_config_id) : null),
            scheme_preset: String(n?.scheme_preset || hc.scheme_preset || 'dsh_scheme_27'),
            obs_upload: String(n?.obs_upload_mode || n?.obs_upload || hc.obs_upload_mode || 'auto'),
            timeout_seconds: Number(n?.timeout_seconds) || timeoutSec,
          })
        })
      : [
          (() => {
            const qcBuilt = hasTplQc ? _buildQcStageFieldsFromTemplateQc(qc) : null
            return createEmptyStage(0, {
              node_id: 'stage-1',
              name: hasTplQc ? '阶段1 生产 + 原沙箱内联质检' : '阶段1 批跑生产',
              execution_mode: hasTplQc ? 'produce_and_verify' : 'produce_only',
              harness_type: harnessType,
              image_name: String(template.image_name || ''),
              sandbox_config_id: hc.sandbox_config_id ? Number(hc.sandbox_config_id) : null,
              code_repo_id: template.code_repo_id ? Number(template.code_repo_id) : null,
              queue_id: String(hc.queue_id || ''),
              max_concurrency: conc,
              verifier_code_source: qcBuilt ? qcBuilt.verifierCodeSource : hydrateCodeSourceToForm({}),
              verifier_config: qcBuilt
                ? qcBuilt.verifierConfig
                : {
                    enabled: false,
                    verifier_script_ref: '',
                    enable_rules: false,
                    enable_model_qc: false,
                    enable_step_mask: false,
                    enable_format_filter: false,
                    frontend: false,
                    min_turns: 1,
                    workers: 2,
                  },
              produce_driver: String(hc.produce_driver || 'auto'),
              harness_config_id: hc.harness_config_id ? Number(hc.harness_config_id) : null,
              scheme_preset: String(hc.scheme_preset || 'dsh_scheme_27'),
              obs_upload: String(hc.obs_upload_mode || 'auto'),
              timeout_seconds: timeoutSec,
            })
          })(),
        ]

  return {
    ...base,
    config_template_id: Number(template.id) || null,
    harness_type: harnessType,
    harness_config_id: hc.harness_config_id ? Number(hc.harness_config_id) : null,
    harness_config_version_id: hc.harness_config_version_id ? Number(hc.harness_config_version_id) : null,
    concurrent_num: conc,
    model_base_url: String(mainRole.url || template.model_base_url || ''),
    invite_code: String(mainRole.invite_code || template.invite_code || ''),
    model_secret_ref: String(mainRole.secret_ref || ''),
    model_api_type: String(hc.model_api_type || template.model_api_type || ''),
    model_id: String(mainRole.model_name || template.model_id || ''),
    agents,
    max_ttl_second: maxTtl,
    sandbox_config_id: hc.sandbox_config_id ? Number(hc.sandbox_config_id) : 0,
    image_name: String(template.image_name || stages[0]?.image_name || ''),
    code_repo_id: template.code_repo_id ? Number(template.code_repo_id) : null,
    queue_id: String(hc.queue_id || stages[0]?.queue_id || ''),
    runner_mode: String(pipe.runner_mode || summary?.runnerMode || 'auto'),
    specialty: String(summary?.specialty || pipe.specialty || 'general'),
    produce_driver: String(hc.produce_driver || 'auto'),
    obs_upload: String(hc.obs_upload_mode || 'auto'),
    stages,
    archive_config: normalizeArchiveConfigToForm(template.archive_config),
  }
}

/**
 * 从历史链式批次复制配置到全参数多 Tab 表单（?copy_from=<batch_id>）。
 * 不复制旧 obs_root / 旧任务 ID，避免误覆盖历史产物。
 */
export function buildFullChainFormFromBatch(batch, currentForm = {}) {
  const b = batch && typeof batch === 'object' ? batch : {}
  const cp = b.create_params && typeof b.create_params === 'object' ? b.create_params : {}
  const rawStages = Array.isArray(b.stages) && b.stages.length > 0 ? b.stages : []
  const firstStage = rawStages[0] || {}
  const firstSp = firstStage.stage_params && typeof firstStage.stage_params === 'object' ? firstStage.stage_params : {}
  const firstSlots = firstStage.model_slots && typeof firstStage.model_slots === 'object' ? firstStage.model_slots : {}
  const mainSlot = firstSlots.main && typeof firstSlots.main === 'object' ? firstSlots.main : {}

  const agents = []
  for (const [roleKey, defName] of [
    ['simulator', 'user_simulator'],
    ['evaluator', 'evaluator'],
    ['qc', 'qc_judge'],
  ]) {
    const slot = firstSlots[roleKey]
    if (slot && typeof slot === 'object' && (slot.id || slot.base_url || slot.invite_code || slot.secret_ref)) {
      agents.push(
        createDefaultAgentSlot(roleKey, {
          name: defName,
          model: String(slot.id || ''),
          base_url: String(slot.base_url || slot.url || ''),
          api: String(slot.api_type || ''),
          invite_code: String(slot.invite_code || ''),
          secret_ref: String(slot.secret_ref || ''),
        }),
      )
    }
  }
  if (agents.length === 0) {
    agents.push(createDefaultAgentSlot('simulator'))
  }

  const baseName = String(b.name || b.id || 'chain').trim()
  const maxTtl = Number(cp.max_ttl_second || firstSp.max_ttl_seconds) || Math.min(36000, Math.max(1800, (Number(firstSp.timeout_seconds) || DEFAULT_STAGE_TIMEOUT_SECONDS) + 600))

  return createFullChainForm({
    ...currentForm,
    config_template_id: b.config_template_id ? Number(b.config_template_id) : null,
    name: `${baseName}-copy`,
    description: String(b.description || ''),
    auto_start: false,
    harness_type: String(cp.harness_type || firstStage.harness_type || b.harness_type || 'dsh'),
    harness_config_id: cp.harness_config_id ? Number(cp.harness_config_id) : (firstSp.harness_config_id ? Number(firstSp.harness_config_id) : null),
    harness_config_version_id: cp.harness_config_version_id ? Number(cp.harness_config_version_id) : (firstSp.harness_config_version_id ? Number(firstSp.harness_config_version_id) : null),
    concurrent_num: Math.max(1, Number(cp.concurrent_num || firstStage.max_concurrency || b.max_concurrency) || 16),
    task_configs_obs: String(b.task_configs_obs || ''),
    skills_obs: String(b.skills_obs || ''),
    agents_obs: String(b.agents_obs || ''),
    environments_obs: String(b.environments_obs || ''),
    default_skills: String(cp.default_skills || firstSp.default_skills || ''),
    obs_root: '', // 绝不复用旧批次 OBS 根目录
    model_base_url: String(cp.model_base_url || mainSlot.base_url || ''),
    invite_code: String(cp.invite_code || mainSlot.invite_code || ''),
    model_secret_ref: String(cp.model_secret_ref || mainSlot.secret_ref || ''),
    model_api_type: String(cp.model_api_type || mainSlot.api_type || firstSp.model_api_type || ''),
    model_id: String(cp.model_id || mainSlot.id || ''),
    agents,
    start_index: Number(cp.start_index || b.obs_inputs?.start_index || 0) || 0,
    total_num: Number(b.sample_limit || 0) || 0,
    enable_sample_limit: Boolean(b.sample_limit),
    sample_limit: Number(b.sample_limit) || 10,
    max_ttl_second: maxTtl,
    sandbox_config_id: Number(cp.sandbox_config_id ?? firstStage.sandbox_config_id ?? 0) || 0,
    image_name: String(cp.image_name || firstStage.image_name || b.image_name || ''),
    suffix_api_keys: cp.suffix_api_keys !== undefined && cp.suffix_api_keys !== null ? Boolean(cp.suffix_api_keys) : true,
    proxy_enable: Boolean(cp.proxy_enable),
    code_repo_id: cp.code_repo_id ? Number(cp.code_repo_id) : (firstStage.code_repo_id ? Number(firstStage.code_repo_id) : null),
    queue_id: String(cp.queue_id || firstStage.queue_id || b.queue_id || ''),
    runner_mode: String(b.runner_mode || 'auto'),
    specialty: String(b.specialty || 'general'),
    produce_driver: String(cp.produce_driver || firstSp.produce_driver || 'auto'),
    obs_upload: String(cp.obs_upload || firstSp.obs_upload_mode || 'auto'),
    stages: rawStages.length > 0 ? rawStages.map((st, idx) => normalizeStageToForm(st, idx)) : createFullChainForm().stages,
    archive_config: normalizeArchiveConfigToForm(b.archive_config),
  })
}

/**
 * 将独立多 Tab 全参数表单构建为 POST /api/chains 请求体（TEAM-329）。
 * 同时支持：
 * 1) 未选配置模板 -> 纯全参数提交 stages；
 * 2) 选了配置模板（可选预填）并修改参数 -> 携带 config_template_id + allow_stage_overrides=true + stages。
 */
export function buildFullChainCreatePayload(form, options = {}) {
  const maxCases = Math.max(1, Number(options?.maxCases) || DEFAULT_MAX_CHAIN_CASES)
  const bucketRoot = String(options?.obsBucket || '').trim()

  const name = String(form?.name || '').trim()
  if (!name) return { payload: null, error: '请填写任务名称' }

  // 合并全局模型槽（Harness配置 + 用户模拟配置）
  const globalModelSlots = {}
  const mainId = String(form?.model_id || '').trim()
  const mainUrl = String(form?.model_base_url || '').trim()
  const mainInv = String(form?.invite_code || '').trim()
  const mainRef = String(form?.model_secret_ref || '').trim()
  const mainApiType = String(form?.model_api_type || '').trim()
  if (mainId || mainUrl || mainInv || mainRef || mainApiType) {
    globalModelSlots.main = {
      id: mainId,
      route: 'template',
      ...(mainUrl ? { base_url: mainUrl } : {}),
      ...(mainInv ? { invite_code: mainInv } : {}),
      ...(mainRef ? { secret_ref: mainRef } : {}),
      ...(mainApiType ? { api_type: mainApiType } : {}),
    }
  }
  const agentsList = Array.isArray(form?.agents) ? form.agents : []
  for (const ag of agentsList) {
    const role = inferAgentRole(ag)
    const id = String(ag?.model || '').trim()
    const url = String(ag?.base_url || '').trim()
    const inv = String(ag?.invite_code || '').trim()
    const sref = String(ag?.secret_ref || '').trim()
    const apiType = String(ag?.api || '').trim()
    if (!id && !url && !inv && !sref) continue
    if (!globalModelSlots[role]) {
      globalModelSlots[role] = {
        id,
        route: 'template',
        ...(url ? { base_url: url } : {}),
        ...(inv ? { invite_code: inv } : {}),
        ...(sref ? { secret_ref: sref } : {}),
        ...(apiType ? { api_type: apiType } : {}),
      }
    }
  }

  const maxTtlSec = Math.max(1800, Math.min(36000, Number(form?.max_ttl_second) || 36000))
  const derivedTimeoutSec = Math.max(60, Math.min(MAX_STAGE_TIMEOUT_SECONDS, maxTtlSec - 600))
  const globalSandboxId = Number(form?.sandbox_config_id) > 0 ? Number(form.sandbox_config_id) : null
  const globalCodeRepoId = Number(form?.code_repo_id) > 0 ? Number(form.code_repo_id) : null
  const globalQueueId = String(form?.queue_id || '').trim()
  const globalImage = String(form?.image_name || '').trim()
  const globalHarness = String(form?.harness_type || 'dsh').trim() || 'dsh'
  const globalConc = Math.max(1, Number(form?.concurrent_num) || 16)
  const globalDriver = String(form?.produce_driver || 'auto').trim() || 'auto'
  const globalObsUpload = String(form?.obs_upload || 'auto').trim() || 'auto'
  const taskName = String(form?.task_name || '').trim()
  const defaultSkills = String(form?.default_skills || '').trim()

  const rawStages = Array.isArray(form?.stages) && form.stages.length > 0
    ? form.stages
    : [createEmptyStage(0, { node_id: 'stage-1-produce', name: '阶段1 生产 + 原沙箱内联质检' })]
  const isSingleStage = rawStages.length === 1

  const mergedStages = rawStages.map((st, idx) => {
    const mergedSlots = {}
    for (const sk of MODEL_SLOT_KEYS) {
      const stageSlot = st?.model_slots?.[sk]
      const hasStageSlot = stageSlot && (stageSlot.id || stageSlot.base_url || stageSlot.invite_code || stageSlot.secret_ref)
      if (hasStageSlot) {
        mergedSlots[sk] = { ...stageSlot }
      } else if (globalModelSlots[sk]) {
        mergedSlots[sk] = { ...globalModelSlots[sk] }
      }
    }
    const stageTimeout = isSingleStage
      ? derivedTimeoutSec
      : (Number(st.timeout_seconds) || derivedTimeoutSec)

    return {
      ...st,
      harness_type: isSingleStage ? globalHarness : (String(st.harness_type || '').trim() || globalHarness),
      max_concurrency: isSingleStage ? globalConc : (Math.max(1, Number(st.max_concurrency) || globalConc)),
      image_name: isSingleStage ? globalImage : (String(st.image_name || '').trim() || globalImage),
      sandbox_config_id: isSingleStage
        ? globalSandboxId
        : (Number(st.sandbox_config_id) > 0 ? Number(st.sandbox_config_id) : globalSandboxId),
      code_repo_id: isSingleStage
        ? globalCodeRepoId
        : (Number(st.code_repo_id) > 0 ? Number(st.code_repo_id) : globalCodeRepoId),
      queue_id: isSingleStage ? globalQueueId : (String(st.queue_id || '').trim() || globalQueueId),
      produce_driver: isSingleStage ? globalDriver : (String(st.produce_driver || '').trim() || globalDriver),
      obs_upload: isSingleStage ? globalObsUpload : (String(st.obs_upload || '').trim() || globalObsUpload),
      harness_config_id:
        isSingleStage
          ? (form?.harness_config_id ? Number(form.harness_config_id) : null)
          : (st.harness_config_id ? Number(st.harness_config_id) : (form?.harness_config_id ? Number(form.harness_config_id) : null)),
      timeout_seconds: stageTimeout,
      model_slots: mergedSlots,
    }
  })

  // 归一化 OBS 路径（允许用户在表单里输入相对桶路径或完整 obs:// 路径）
  const normTaskConfigs = normalizeObsInputUri(form?.task_configs_obs, bucketRoot)
  const normSkills = normalizeObsInputUri(form?.skills_obs, bucketRoot)
  const normAgents = normalizeObsInputUri(form?.agents_obs, bucketRoot)
  const normEnvs = normalizeObsInputUri(form?.environments_obs, bucketRoot)
  const normObsRoot = normalizeObsInputUri(form?.obs_root, bucketRoot)

  const totalNumLim = Number(form?.total_num) > 0 ? Math.floor(Number(form.total_num)) : null
  const enableSampleLim = Boolean(form?.enable_sample_limit) || totalNumLim !== null
  const effSampleLim = totalNumLim !== null
    ? totalNumLim
    : (form?.enable_sample_limit ? Number(form?.sample_limit) : null)

  const baseRes = buildCreateChainPayload(
    {
      ...form,
      name,
      obs_root: normObsRoot,
      task_configs_obs: normTaskConfigs,
      skills_obs: normSkills,
      agents_obs: normAgents,
      environments_obs: normEnvs,
      enable_sample_limit: enableSampleLim,
      sample_limit: effSampleLim,
      stages: mergedStages,
    },
    { maxCases },
  )
  if (baseRes.error || !baseRes.payload) {
    return baseRes
  }

  const payload = baseRes.payload
  if (taskName) payload.task_name = taskName
  if (defaultSkills) payload.default_skills = defaultSkills
  const startIdx = Math.max(0, Math.floor(Number(form?.start_index) || 0))
  if (startIdx > 0) payload.start_index = startIdx

  // 补齐每个阶段的高级 stage_params（严格无明文密钥）
  payload.stages = payload.stages.map((st, idx) => {
    const sp = { ...(st.stage_params || {}) }
    if (form?.harness_config_version_id && (idx === 0 || st.harness_type === globalHarness)) {
      sp.harness_config_version_id = Number(form.harness_config_version_id)
    }
    sp.max_ttl_seconds = maxTtlSec
    sp.suffix_api_keys = Boolean(form?.suffix_api_keys)
    sp.proxy_enable = Boolean(form?.proxy_enable)
    if (mainApiType && !sp.model_api_type) sp.model_api_type = mainApiType
    if (taskName) sp.task_name = taskName
    if (defaultSkills) sp.default_skills = defaultSkills
    // 透传 model_slots.main.api_type / qc_pipeline 等精细字段
    const ms = { ...(st.model_slots || {}) }
    if (ms.main && mainApiType && !ms.main.api_type) {
      ms.main = { ...ms.main, api_type: mainApiType }
    }
    const vc = { ...(st.verifier_config || {}) }
    const origStage = rawStages[idx] || {}
    if (origStage?.verifier_config?.qc_pipeline) {
      vc.qc_pipeline = String(origStage.verifier_config.qc_pipeline).trim()
    }
    return { ...st, model_slots: ms, verifier_config: vc, stage_params: sp }
  })

  // 可选配置模板溯源：带 config_template_id 时显式开启 allow_stage_overrides=true
  const tplId = Number(form?.config_template_id)
  if (Number.isInteger(tplId) && tplId > 0) {
    payload.config_template_id = tplId
    payload.allow_stage_overrides = true
  }

  // 保存无密钥的 create_params 供详情页「配置信息」完整展示
  payload.create_params = {
    task_name: taskName,
    harness_type: globalHarness,
    harness_config_id: form?.harness_config_id ? Number(form.harness_config_id) : null,
    harness_config_version_id: form?.harness_config_version_id ? Number(form.harness_config_version_id) : null,
    concurrent_num: globalConc,
    default_skills: defaultSkills,
    start_index: startIdx,
    total_num: totalNumLim || 0,
    max_ttl_second: maxTtlSec,
    sandbox_config_id: globalSandboxId || 0,
    image_name: globalImage,
    code_repo_id: globalCodeRepoId,
    queue_id: globalQueueId,
    suffix_api_keys: Boolean(form?.suffix_api_keys),
    proxy_enable: Boolean(form?.proxy_enable),
    model_base_url: mainUrl,
    model_id: mainId,
    model_api_type: mainApiType,
    invite_code: mainInv,
    model_secret_ref: mainRef,
    produce_driver: globalDriver,
    obs_upload: globalObsUpload,
    agents: agentsList
      .filter((a) => a && (a.model || a.base_url || a.invite_code || a.secret_ref))
      .map((a) => ({
        name: String(a.name || ''),
        role: inferAgentRole(a),
        provider: String(a.provider || ''),
        model: String(a.model || ''),
        api: String(a.api || ''),
        base_url: String(a.base_url || ''),
        invite_code: String(a.invite_code || ''),
        secret_ref: String(a.secret_ref || ''),
      })),
  }

  const secretErr = detectPlaintextSecret(payload)
  if (secretErr) return { payload: null, error: secretErr }

  return { payload, error: '' }
}

/**
 * 计算列表页「进度」列口径（对齐 Dashboard.vue）。
 */
export function computeChainBatchProgress(row) {
  const total = Math.max(0, Number(row?.total_cases) || 0)
  const cc = row?.case_counts || {}
  const completed = Math.max(0, Number(cc.completed) || 0)
  const failed = Math.max(0, Number(cc.failed) || 0)
  const rejected = Math.max(0, Number(cc.rejected) || 0)
  const cancelled = Math.max(0, Number(cc.cancelled) || 0)
  const finished = Math.min(total || (completed + failed + rejected + cancelled), completed + failed + rejected + cancelled)
  if (!total) {
    const terminal = ['completed', 'failed', 'cancelled'].includes(row?.status)
    return { pct: terminal ? 100 : 0, finished: 0, total: 0 }
  }
  return {
    pct: Math.min(100, Math.round((finished / total) * 100)),
    finished,
    total,
  }
}

/**
 * 列表页前端筛选与排序（对齐 Dashboard.vue：支持序号精确匹配、状态、队列、Harness、镜像/系统、创建者、日期、关键字）。
 */
export function filterAndSortChainBatches(batches, filters = {}) {
  let list = Array.isArray(batches) ? [...batches] : []

  const seqText = String(filters.seqSearch || '').trim()
  if (seqText) {
    const wanted = new Set(
      seqText
        .split(/[\s,，]+/)
        .map((s) => Number(s))
        .filter((n) => Number.isInteger(n) && n > 0),
    )
    if (wanted.size > 0) {
      list = list.filter((b) => wanted.has(Number(b.seq)))
    }
  }
  if (filters.statusFilter) {
    list = list.filter((b) => b.status === filters.statusFilter)
  }
  if (filters.queueFilter) {
    if (filters.queueFilter === '__none__') {
      list = list.filter((b) => !b.queue_id)
    } else {
      list = list.filter(
        (b) =>
          b.queue_id === filters.queueFilter ||
          (Array.isArray(b.stages_brief) && b.stages_brief.some((s) => s.queue_id === filters.queueFilter)),
      )
    }
  }
  if (filters.harnessFilter) {
    list = list.filter(
      (b) =>
        (b.harness_type || 'dsh') === filters.harnessFilter ||
        (Array.isArray(b.stages_brief) && b.stages_brief.some((s) => s.harness_type === filters.harnessFilter)),
    )
  }
  if (filters.imageFilter) {
    list = list.filter(
      (b) =>
        b.image_name === filters.imageFilter ||
        (Array.isArray(b.stages_brief) && b.stages_brief.some((s) => s.image_name === filters.imageFilter)),
    )
  }
  if (filters.imageOsFilter) {
    list = list.filter((b) => (b.sandbox_type || 'linux') === filters.imageOsFilter)
  }
  if (filters.userFilter) {
    list = list.filter((b) => b.created_by === filters.userFilter)
  }
  if (filters.specialtyFilter) {
    list = list.filter((b) => (b.specialty || 'general') === filters.specialtyFilter)
  }
  if (Array.isArray(filters.dateRange) && filters.dateRange.length === 2) {
    const [start, end] = filters.dateRange
    list = list.filter((b) => {
      const d = String(b.created_at || '').slice(0, 10)
      return d && d >= start && d <= end
    })
  }
  const kw = String(filters.nameSearch || '').trim().toLowerCase()
  if (kw) {
    list = list.filter(
      (b) =>
        String(b.name || '').toLowerCase().includes(kw) ||
        String(b.id || '').toLowerCase().includes(kw) ||
        String(b.description || '').toLowerCase().includes(kw),
    )
  }

  return list.sort((a, b) => {
    const ta = String(a.created_at || '')
    const tb = String(b.created_at || '')
    if (ta === tb) return (Number(b.seq) || 0) - (Number(a.seq) || 0)
    return ta < tb ? 1 : -1
  })
}

/**
 * 为详情页「配置信息」构造对齐 InstanceDetail.vue 的 ParamGroups 数据结构。
 */
export function buildChainDetailParamGroups(batch, { harnessLabelFn = (t) => t || 'dsh', icons = {} } = {}) {
  const b = batch && typeof batch === 'object' ? batch : {}
  const cp = b.create_params && typeof b.create_params === 'object' ? b.create_params : {}
  const stages = Array.isArray(b.stages) ? b.stages : []
  const firstStage = stages[0] || {}
  const firstSlots = firstStage.model_slots && typeof firstStage.model_slots === 'object' ? firstStage.model_slots : {}
  const mainSlot = firstSlots.main && typeof firstSlots.main === 'object' ? firstSlots.main : {}
  const arch = b.archive_config && typeof b.archive_config === 'object' ? b.archive_config : {}

  const kvColumns = () => [
    { prop: 'k', label: '参数', minWidth: 180 },
    { prop: 'v', label: '值', minWidth: 280 },
  ]
  const row = (k, v, tag) => ({ k, v, tag })

  const agentRows = Array.isArray(cp.agents) && cp.agents.length > 0
    ? cp.agents.map((a) => ({
        name: a.name || a.role || '—',
        role: a.role || '—',
        model: a.model || '—',
        api: a.api || '—',
        base_url: a.base_url || '—',
        auth: a.secret_ref ? `secret_ref: ${a.secret_ref}` : (a.invite_code ? `invite: ${a.invite_code}` : '模板默认'),
      }))
    : ['simulator', 'evaluator', 'qc']
        .filter((r) => firstSlots[r] && (firstSlots[r].id || firstSlots[r].base_url || firstSlots[r].invite_code || firstSlots[r].secret_ref))
        .map((r) => ({
          name: r === 'simulator' ? 'user_simulator' : r,
          role: r,
          model: firstSlots[r].id || '—',
          api: firstSlots[r].api_type || '—',
          base_url: firstSlots[r].base_url || '—',
          auth: firstSlots[r].secret_ref
            ? `secret_ref: ${firstSlots[r].secret_ref}`
            : (firstSlots[r].invite_code ? `invite: ${firstSlots[r].invite_code}` : '模板默认'),
        }))

  const stageRows = stages.map((st) => {
    const vc = st.verifier_config || {}
    const qcParts = []
    if (vc.enabled) {
      if (vc.verifier_script_ref) qcParts.push(vc.verifier_script_ref)
      if (vc.enable_rules !== false) qcParts.push('规则')
      if (vc.enable_model_qc) qcParts.push('模型质检')
      if (vc.enable_step_mask) qcParts.push('StepMask')
      if (vc.frontend) qcParts.push('前端')
    }
    return {
      stage: `S${(st.stage_index ?? 0) + 1} · ${st.name || st.node_id}`,
      mode: EXECUTION_MODE_META[st.execution_mode]?.short || st.execution_mode,
      harness: harnessLabelFn(st.harness_type),
      concurrency: st.max_concurrency,
      queue: st.queue_id || '默认',
      image: st.image_name || '默认',
      qc: vc.enabled ? (qcParts.join(' · ') || '已开启') : '关闭',
    }
  })

  const effHarness = cp.harness_type || firstStage.harness_type || b.harness_type || 'dsh'

  return [
    {
      key: 'basic',
      title: '基本配置',
      icon: icons.Setting,
      desc: [harnessLabelFn(effHarness), b.config_template_id ? `模板 #${b.config_template_id}` : '全参数配置'].filter(Boolean).join(' · '),
      columns: kvColumns(),
      rows: [
        row('批次 ID', b.id),
        row('任务标识', cp.task_name || b.task_name),
        row('Harness 类型', harnessLabelFn(effHarness), 'harness'),
        row('配置模板来源', b.config_template_id ? `#${b.config_template_id} ${b.config_template_name || ''}` : '未使用模板（纯全参数）'),
        row('业务专项 / 拓扑', `${b.specialty || 'general'} · ${b.topology || 'linear'}`),
        row('配置方案 ID', cp.harness_config_id ? `#${cp.harness_config_id}${cp.harness_config_version_id ? ` / v${cp.harness_config_version_id}` : ''}` : null),
      ],
    },
    {
      key: 'obs',
      title: 'OBS配置',
      icon: icons.FolderOpened,
      desc: b.task_configs_obs ? '已配置 task_configs' : '自定义用例输入',
      columns: kvColumns(),
      rows: [
        row('技能目录 (skills)', b.skills_obs),
        row('默认技能', cp.default_skills),
        row('Agent 目录 (agents)', b.agents_obs),
        row('用户Config目录 (task_configs)', b.task_configs_obs),
        row('用户Profile/环境目录 (environments)', b.environments_obs),
        row('OBS 根目录 (产物路径)', b.obs_root),
        row('归档目标 OBS 路径', arch.target_obs_path),
      ],
    },
    {
      key: 'model',
      title: '模型配置',
      icon: icons.Cpu,
      desc: cp.model_id || mainSlot.id || '沿用方案默认',
      columns: kvColumns(),
      rows: [
        row('Base URL', cp.model_base_url || mainSlot.base_url),
        row('模型 ID', cp.model_id || mainSlot.id),
        row('API 类型', cp.model_api_type || mainSlot.api_type),
        row('Invite Code', cp.invite_code || mainSlot.invite_code),
        row('凭据引用 (secret_ref)', cp.model_secret_ref || mainSlot.secret_ref),
      ],
    },
    {
      key: 'agents',
      title: '用户模拟与评测',
      icon: icons.User,
      desc: agentRows.length ? `${agentRows.length} 个模型槽` : '未单独配置',
      columns: [
        { prop: 'name', label: '名称', minWidth: 120 },
        { prop: 'role', label: '角色', minWidth: 95 },
        { prop: 'model', label: '模型 ID', minWidth: 160 },
        { prop: 'api', label: 'API 类型', minWidth: 120 },
        { prop: 'base_url', label: 'Base URL', minWidth: 200 },
        { prop: 'auth', label: '鉴权方式', minWidth: 140 },
      ],
      rows: agentRows,
    },
    {
      key: 'advanced',
      title: '高级配置',
      icon: icons.Box,
      desc: `并发 ${b.max_concurrency || cp.concurrent_num || 1} · 引擎 ${b.runner_mode || 'auto'}`,
      columns: kvColumns(),
      rows: [
        row('起始索引', cp.start_index ?? 0),
        row('任务抽样上限', b.sample_limit || cp.total_num || '不限（全量）'),
        row('沙箱存活时间', cp.max_ttl_second ? `${cp.max_ttl_second} 秒` : null),
        row('沙箱配置 ID', cp.sandbox_config_id ? `#${cp.sandbox_config_id} (${b.sandbox_type || 'linux'})` : `默认 (${b.sandbox_type || 'linux'})`),
        row('镜像名称', cp.image_name || b.image_name),
        row('代码仓 ID', cp.code_repo_id),
        row('任务队列', cp.queue_id || b.queue_id || '默认'),
        row('Key 沙箱后缀', cp.suffix_api_keys === false ? '未开启' : '已开启', cp.suffix_api_keys === false ? 'info' : 'success'),
        row('启动本地代理', cp.proxy_enable ? '已开启' : '未开启', cp.proxy_enable ? 'success' : 'info'),
        row('执行引擎 / 驱动', `${b.runner_mode || 'auto'} / ${cp.produce_driver || 'auto'}`),
        row('自动归档', arch.enabled ? `${arch.mode === 'auto_streaming' ? '自动流式' : '手动'} (微批 ${arch.micro_batch_size || 20})` : '未开启', arch.enabled ? 'success' : 'info'),
      ],
    },
    {
      key: 'stages',
      title: '链式阶段定义',
      icon: icons.Share,
      desc: `共 ${stages.length} 个阶段`,
      columns: [
        { prop: 'stage', label: '阶段', minWidth: 160 },
        { prop: 'mode', label: '执行模式', minWidth: 100 },
        { prop: 'harness', label: 'Harness', minWidth: 95 },
        { prop: 'concurrency', label: '并发', width: 70 },
        { prop: 'queue', label: '队列', minWidth: 100 },
        { prop: 'image', label: '镜像', minWidth: 160 },
        { prop: 'qc', label: '质检配置', minWidth: 150 },
      ],
      rows: stageRows,
      data: stages,
    },
  ]
}

/**
 * 格式化队列下拉展示文案，显式呈现软隔离并发上限与实时占用，避免误解并发被卡在队列配额。
 */
export function formatQueueConcurrencyLabel(queue) {
  if (!queue || typeof queue !== 'object') return ''
  const title = String(queue.name || queue.id || '').trim()
  const cap = Number(queue.max_concurrency)
  if (Number.isFinite(cap) && cap > 0) {
    const active = Number(queue.active_concurrency) || 0
    return `${title}（并发上限 ${cap} · 已占 ${active}/${cap}）`
  }
  return `${title}（并发不限）`
}

/**
 * 当阶段/任务并发数大于绑定队列的软隔离上限（或队列已停用/暂停）时返回提示文本。
 */
export function computeQueueConcurrencyWarning(requestedConc, queue) {
  if (!queue || typeof queue !== 'object') return ''
  const qid = String(queue.id || queue.name || '').trim()
  if (queue.enabled === false) {
    return `所选队列 ${qid} 当前已停用，提交后任务将被阻塞。`
  }
  if (queue.paused === true) {
    return `所选队列 ${qid} 当前已暂停，提交后任务将排队等待恢复。`
  }
  const req = Number(requestedConc) || 0
  const cap = Number(queue.max_concurrency)
  if (Number.isFinite(cap) && cap > 0 && req > cap) {
    const active = Number(queue.active_concurrency) || 0
    return `当前配置并发 ${req} 超过队列 ${qid} 的软隔离上限 ${cap}（当前已占 ${active}/${cap}），实际并发将被限制在 ${cap} 以内；如需更高并发请在「队列管理」调大该队列配额或改用不限配额队列。`
  }
  return ''
}

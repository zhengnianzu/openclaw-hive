/**
 * 队列管理前端纯函数工具（TEAM-331）
 *
 * 区分两类队列并发字段：
 *   - max_concurrency：软隔离沙箱并发配额上限（驱动原生链式调度：实际并发 = min(批次/阶段并发上限, 队列 max_concurrency)）；
 *     0 / null 表示「不限」（取消队列软隔离上限），支持大并发值（如 6000），修改后热生效。
 *   - max_concurrent：传统单任务实例槽位并发量（1~99，仅约束传统 /instances 队列槽位）。
 */

export const QUEUE_MAX_CONCURRENCY_PRESETS = Object.freeze([0, 256, 512, 1000, 6000])

export const QUEUE_MAX_CONCURRENCY_HELPER =
  '控制原生链式等任务的活跃沙箱并发配额（实际并发 = min(批次/阶段并发上限, 队列 max_concurrency)）。填 0 表示不限（取消队列软隔离上限），支持大并发值（如 6000）；保存后热生效并自动唤醒排队调度，无需重启服务。'

export const LEGACY_MAX_CONCURRENT_HELPER =
  '仅控制传统任务管理（/instances）同时运行的任务实例槽位数（1~99），实际生效 = min(全局上限, 该值)；与上方「软隔离并发上限 (max_concurrency)」相互独立。'

/**
 * 将后端返回的 max_concurrency（null / undefined / 0 / 正整数）归一化为表单非负整数。
 * 0 表示「不限」。
 */
export function parseQueueMaxConcurrency(value) {
  if (value === null || value === undefined || value === '') return 0
  const n = Number(value)
  if (!Number.isFinite(n) || n <= 0) return 0
  return Math.floor(n)
}

/**
 * 校验表单中的软隔离并发上限输入。
 * 允许：空值 / 0（表示不限）及任意安全正整数（如 256、1000、6000、20000）。
 * 拒绝：负数、小数、NaN、Infinity、布尔值及超安全整数范围的值。
 */
export function validateQueueMaxConcurrency(value) {
  if (value === null || value === undefined || value === '') {
    return { ok: true, value: 0, error: '' }
  }
  if (typeof value === 'boolean') {
    return { ok: false, value: 0, error: '软隔离并发上限必须为非负整数（0 表示不限）' }
  }
  const trimmed = typeof value === 'string' ? value.trim() : value
  if (trimmed === '') {
    return { ok: true, value: 0, error: '' }
  }
  const n = Number(trimmed)
  if (!Number.isFinite(n) || !Number.isInteger(n)) {
    return { ok: false, value: 0, error: '软隔离并发上限必须为整数（0 表示不限）' }
  }
  if (n < 0) {
    return { ok: false, value: 0, error: '软隔离并发上限不能为负数（0 表示不限）' }
  }
  if (!Number.isSafeInteger(n)) {
    return { ok: false, value: 0, error: '软隔离并发上限超出有效整数范围' }
  }
  return { ok: true, value: n, error: '' }
}

/**
 * 格式化队列软隔离沙箱并发配额的列表/详情展示信息。
 */
export function formatQueueMaxConcurrency(queue) {
  const cap = parseQueueMaxConcurrency(queue?.max_concurrency)
  const hasLimit = cap > 0
  const active = Math.max(0, Number(queue?.active_concurrency) || 0)
  const queued = Math.max(0, Number(queue?.queued_concurrency) || 0)
  const rawAvail = queue?.available_concurrency
  const available = hasLimit
    ? (rawAvail !== null && rawAvail !== undefined && Number.isFinite(Number(rawAvail))
        ? Math.max(0, Number(rawAvail))
        : Math.max(0, cap - active))
    : null
  const isFull = hasLimit && active >= cap

  const text = hasLimit ? `${active} / ${cap}` : '不限'
  const capLabel = hasLimit ? String(cap) : '不限'
  const tagType = hasLimit
    ? (isFull ? 'danger' : (active > 0 ? 'primary' : 'info'))
    : 'info'
  const tooltip = hasLimit
    ? `软隔离沙箱并发配额（max_concurrency）：已占 ${active} / 上限 ${cap}（排队 ${queued}，剩余可用 ${available}）。原生链式调度规则：min(批次/阶段并发上限, 队列 max_concurrency)，热生效无需重启。`
    : `未设置队列软隔离上限（max_concurrency = 不限），当前活跃沙箱并发 ${active}、排队 ${queued}；原生链式任务直接按批次/阶段自身并发上限调度。`

  return {
    hasLimit,
    cap: hasLimit ? cap : null,
    active,
    queued,
    available,
    isFull,
    text,
    capLabel,
    tagType,
    tooltip,
  }
}

/**
 * 统一派生队列状态，兼顾软隔离并发配额与传统任务槽位。
 */
export function getQueueStatus(queue) {
  if (queue?.enabled === false) {
    return { key: 'disabled', text: '已停用', tagType: 'info' }
  }
  if (queue?.paused === true) {
    return { key: 'paused', text: '已暂停', tagType: 'warning' }
  }
  const quota = formatQueueMaxConcurrency(queue)
  const activeTasks = Math.max(0, Number(queue?.active_tasks) || 0)
  const effSlots = Math.max(1, Number(queue?.effective_concurrent) || 1)
  const legacyFull = activeTasks >= effSlots

  if (quota.isFull || legacyFull) {
    return { key: 'full', text: '已满', tagType: 'danger' }
  }
  if (quota.active > 0 || activeTasks > 0) {
    return { key: 'running', text: '运行中', tagType: 'success' }
  }
  return { key: 'idle', text: '空闲', tagType: 'info' }
}

/**
 * 队列列表状态筛选匹配。
 */
export function matchesQueueStatusFilter(queue, statusFilter) {
  if (!statusFilter) return true
  return getQueueStatus(queue).key === statusFilter
}

/**
 * 新建队列默认表单状态。
 */
export function createDefaultQueueForm() {
  return {
    id: '',
    max_concurrency: 0,
    max_concurrent: 1,
    description: '',
    tail_skip_enabled: false,
    tail_skip_percent: 10,
  }
}

/**
 * 根据后端队列对象回填编辑弹窗表单状态。
 */
export function buildEditQueueForm(row) {
  return {
    id: String(row?.id || ''),
    max_concurrency: parseQueueMaxConcurrency(row?.max_concurrency),
    active_concurrency: Math.max(0, Number(row?.active_concurrency) || 0),
    queued_concurrency: Math.max(0, Number(row?.queued_concurrency) || 0),
    max_concurrent: Math.max(1, Number(row?.max_concurrent) || 1),
    description: String(row?.description || ''),
    tail_skip_enabled: !!row?.tail_skip_enabled,
    tail_skip_percent: Number.isFinite(Number(row?.tail_skip_percent))
      ? Number(row.tail_skip_percent)
      : 10,
  }
}

function _normalizeLegacySlots(raw) {
  const n = Number(raw)
  if (!Number.isFinite(n) || !Number.isInteger(n) || n < 1) {
    return { ok: false, value: 1, error: '传统任务槽位必须为正整数（1~99）' }
  }
  return { ok: true, value: Math.min(99, n), error: '' }
}

function _normalizeTailPercent(raw) {
  const n = Number(raw)
  if (!Number.isFinite(n)) return 10
  return Math.max(1, Math.min(20, Math.round(n)))
}

/**
 * 构造 POST /api/queues 请求体，显式携带 max_concurrency（0 表示不限，正整数表示软隔离配额上限）。
 */
export function buildCreateQueuePayload(form) {
  const id = String(form?.id || '').trim()
  if (!id) {
    return { payload: null, error: '请填写有效的队列名称' }
  }
  const conc = validateQueueMaxConcurrency(form?.max_concurrency)
  if (!conc.ok) {
    return { payload: null, error: conc.error }
  }
  const slots = _normalizeLegacySlots(form?.max_concurrent ?? 1)
  if (!slots.ok) {
    return { payload: null, error: slots.error }
  }
  return {
    payload: {
      id,
      name: id,
      max_concurrency: conc.value,
      max_concurrent: slots.value,
      description: String(form?.description ?? ''),
      tail_skip_enabled: !!form?.tail_skip_enabled,
      tail_skip_percent: _normalizeTailPercent(form?.tail_skip_percent),
    },
    error: '',
  }
}

/**
 * 构造 PATCH /api/queues/:id 请求体，显式携带整数 max_concurrency：
 *   - 0：清除软隔离并发配额上限（不限）并唤醒队列调度器
 *   - 正整数（如 6000）：热更新软隔离并发配额上限并唤醒队列调度器
 */
export function buildUpdateQueuePayload(form) {
  const conc = validateQueueMaxConcurrency(form?.max_concurrency)
  if (!conc.ok) {
    return { payload: null, error: conc.error }
  }
  const slots = _normalizeLegacySlots(form?.max_concurrent ?? 1)
  if (!slots.ok) {
    return { payload: null, error: slots.error }
  }
  return {
    payload: {
      max_concurrency: conc.value,
      max_concurrent: slots.value,
      description: String(form?.description ?? ''),
      tail_skip_enabled: !!form?.tail_skip_enabled,
      tail_skip_percent: _normalizeTailPercent(form?.tail_skip_percent),
    },
    error: '',
  }
}

/**
 * 当编辑队列把软隔离上限下调到当前已占并发以下时，返回温和提示文案。
 */
export function getLoweringQuotaWarning(newCap, activeConcurrency) {
  const cap = parseQueueMaxConcurrency(newCap)
  const active = Math.max(0, Number(activeConcurrency) || 0)
  if (cap > 0 && active > cap) {
    return `新上限 ${cap} 低于当前已占沙箱并发 ${active}：已在运行的沙箱不会被中断，但新排队任务需待已占并发回落到 ${cap} 以下后才会继续放行。`
  }
  return ''
}

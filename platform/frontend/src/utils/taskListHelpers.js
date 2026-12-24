// 统一「任务管理」混排列表（普通任务 + 原生链式编排）纯逻辑辅助函数（TEAM-329 · 方案 A）
// 保持零 DOM / Vue 依赖，便于 Node 离线单测直接覆盖。

import { HARNESS_OPTIONS, filterAndSortChainBatches } from './chainHelpers.js'

export const TASK_KIND_NORMAL = 'normal'
export const TASK_KIND_CHAIN = 'chain'

export const TASK_TYPE_OPTIONS = [
  { value: 'all', label: '全部任务' },
  { value: 'normal', label: '普通任务' },
  { value: 'chain', label: '链式编排' },
]

export const UNIFIED_STATUS_OPTIONS = [
  { value: '', label: '全部' },
  { value: 'running', label: '运行中' },
  { value: 'preparing', label: '准备中' },
  { value: 'queued', label: '排队中' },
  { value: 'paused', label: '已暂停' },
  { value: 'completed', label: '已完成' },
  { value: 'finished', label: '已结束' },
  { value: 'stopped', label: '已停止' },
  { value: 'cancelled', label: '已取消' },
  { value: 'failed', label: '失败' },
  { value: 'created', label: '待启动' },
]

const STATUS_COLOR_MAP = {
  running: 'success',
  preparing: 'warning',
  queued: 'warning',
  paused: 'warning',
  completed: 'info',
  finished: 'warning',
  stopped: 'danger',
  cancelled: 'danger',
  failed: 'danger',
  created: '',
}

const STATUS_TEXT_MAP = {
  running: '运行中',
  preparing: '准备中',
  queued: '排队中',
  paused: '已暂停',
  completed: '已完成',
  finished: '已结束',
  stopped: '已停止',
  cancelled: '已取消',
  failed: '失败',
  created: '待启动',
}

export function unifiedStatusColor(status) {
  return STATUS_COLOR_MAP[String(status || '')] || ''
}

export function unifiedStatusText(status) {
  const key = String(status || '')
  return STATUS_TEXT_MAP[key] || key
}

export function normalizeTaskTypeFilter(raw) {
  const val = String(raw || '').trim().toLowerCase()
  if (val === 'normal' || val === 'instance' || val === 'instances') return 'normal'
  if (val === 'chain' || val === 'chains' || val === 'native-chain' || val === 'native_chain') return 'chain'
  return 'all'
}

export function shortImageName(addr) {
  const raw = String(addr || '').trim()
  if (!raw) return '—'
  const parts = raw.split('/')
  return parts[parts.length - 1] || raw
}

/**
 * 解析普通任务（naive ISO）与链式任务（UTC ISO `+00:00`/`Z`）的时间戳为统一 epoch 毫秒，
 * 确保两类任务混排排序一致。
 */
export function parseTaskTimestampMs(ts) {
  if (!ts) return 0
  if (typeof ts === 'number') return Number.isFinite(ts) ? ts : 0
  const raw = String(ts).trim()
  if (!raw) return 0
  const iso = raw.includes('T') ? raw : raw.replace(' ', 'T')
  const parsed = Date.parse(iso)
  return Number.isFinite(parsed) ? parsed : 0
}

function pad2(n) {
  return String(n).padStart(2, '0')
}

/**
 * 统一展示创建时间 `YYYY-MM-DD HH:mm:ss`：
 * - 带时区偏移（`Z` / `+HH:MM` / `-HH:MM`）按浏览器本地时区渲染，与普通任务墙钟时间对齐；
 * - 无时区字符串直接截取前 19 位并替换 `T` 为空格。
 */
export function formatTaskCreatedAt(ts) {
  if (!ts) return '—'
  const raw = String(ts).trim()
  if (!raw) return '—'
  if (/(?:Z|[+-]\d{2}:?\d{2})$/i.test(raw)) {
    const ms = Date.parse(raw)
    if (Number.isFinite(ms)) {
      const d = new Date(ms)
      return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`
    }
  }
  if (raw.length >= 19) {
    return raw.slice(0, 19).replace('T', ' ')
  }
  return raw
}

export function normalizeNormalTaskRow(inst) {
  const r = inst && typeof inst === 'object' ? inst : {}
  return {
    ...r,
    task_kind: TASK_KIND_NORMAL,
    row_key: `${TASK_KIND_NORMAL}:${r.id}`,
    sort_ts_ms: parseTaskTimestampMs(r.created_at),
  }
}

export function normalizeChainTaskRow(batch) {
  const b = batch && typeof batch === 'object' ? batch : {}
  return {
    ...b,
    task_kind: TASK_KIND_CHAIN,
    row_key: `${TASK_KIND_CHAIN}:${b.id}`,
    sort_ts_ms: parseTaskTimestampMs(b.created_at),
    concurrent_num: b.concurrent_num || b.max_concurrency || 1,
  }
}

export function compareUnifiedTasksDesc(a, b) {
  const ta = a?.sort_ts_ms ?? parseTaskTimestampMs(a?.created_at)
  const tb = b?.sort_ts_ms ?? parseTaskTimestampMs(b?.created_at)
  if (tb !== ta) return tb - ta
  const sa = Number(a?.seq) || 0
  const sb = Number(b?.seq) || 0
  if (sb !== sa) return sb - sa
  const ia = String(a?.id || '')
  const ib = String(b?.id || '')
  if (ia === ib) return 0
  return ib > ia ? 1 : -1
}

/**
 * 链式任务列表筛选：复用 filterAndSortChainBatches，同时兼容镜像完整地址与短名匹配。
 */
export function filterChainTasksForUnifiedList(batches, filters = {}) {
  const imageFilter = String(filters.imageFilter || '').trim()
  const baseFilters = { ...filters, imageFilter: '' }
  let list = filterAndSortChainBatches(batches, baseFilters)

  if (imageFilter) {
    const wantedShort = shortImageName(imageFilter)
    list = list.filter((b) => {
      const candidates = [b.image_name]
      if (Array.isArray(b.stages_brief)) {
        b.stages_brief.forEach((s) => {
          if (s?.image_name) candidates.push(s.image_name)
        })
      }
      return candidates.some((img) => {
        const val = String(img || '').trim()
        if (!val) return false
        return val === imageFilter || shortImageName(val) === wantedShort
      })
    })
  }

  return list.map(normalizeChainTaskRow).sort(compareUnifiedTasksDesc)
}

/**
 * 计算普通任务 `/api/instances` 拉取计划，支持高效精准混排分页：
 * - `chain`: 不拉取普通任务
 * - `normal`: 直接按 `(page, pageSize)` 走后端标准分页
 * - `all`:
 *   - 常规浏览（`end <= 200`，即前 10 页@20条）仅发 1 次 `page=1&page_size=end`；
 *   - 深翻页（`end > 200`）按 `200` 块计算覆盖 `[max(0, start - chainCount), end)` 的最少页码。
 */
export function computeUnifiedFetchPlan({ taskType = 'all', page = 1, pageSize = 20, chainCount = 0 } = {}) {
  const type = normalizeTaskTypeFilter(taskType)
  const safePage = Math.max(1, Math.floor(Number(page) || 1))
  const safeSize = Math.max(1, Math.min(200, Math.floor(Number(pageSize) || 20)))
  const safeChains = Math.max(0, Math.floor(Number(chainCount) || 0))

  if (type === 'chain') {
    return { fetchNormal: false, requests: [], windowNormalOffset: 0 }
  }
  if (type === 'normal') {
    return {
      fetchNormal: true,
      requests: [{ page: safePage, page_size: safeSize }],
      windowNormalOffset: (safePage - 1) * safeSize,
    }
  }

  const start = (safePage - 1) * safeSize
  const end = safePage * safeSize
  if (end <= 200) {
    return {
      fetchNormal: true,
      requests: [{ page: 1, page_size: end }],
      windowNormalOffset: 0,
    }
  }

  const chunkSize = 200
  const skipNormal = Math.max(0, start - safeChains)
  const startPage = Math.floor(skipNormal / chunkSize) + 1
  const endPage = Math.ceil(end / chunkSize)
  const requests = []
  for (let p = startPage; p <= endPage; p += 1) {
    requests.push({ page: p, page_size: chunkSize })
  }
  return {
    fetchNormal: true,
    requests,
    windowNormalOffset: (startPage - 1) * chunkSize,
  }
}

/**
 * 将已拉取的普通任务窗口与过滤后的链式任务按时间倒序混排并切出当前页。
 */
export function mergeAndSliceUnifiedTasks({
  taskType = 'all',
  page = 1,
  pageSize = 20,
  normalItems = [],
  normalTotal = 0,
  normalWindowOffset = 0,
  filteredChains = [],
} = {}) {
  const type = normalizeTaskTypeFilter(taskType)
  const safePage = Math.max(1, Math.floor(Number(page) || 1))
  const safeSize = Math.max(1, Math.floor(Number(pageSize) || 20))
  const normList = (Array.isArray(normalItems) ? normalItems : []).map((it) =>
    it?.task_kind === TASK_KIND_NORMAL ? it : normalizeNormalTaskRow(it),
  )
  const chainList = (Array.isArray(filteredChains) ? filteredChains : []).map((it) =>
    it?.task_kind === TASK_KIND_CHAIN ? it : normalizeChainTaskRow(it),
  )

  if (type === 'normal') {
    const total = Math.max(0, Number(normalTotal) || normList.length)
    const maxPage = Math.max(1, Math.ceil(total / safeSize))
    return { items: normList, total, maxPage }
  }

  if (type === 'chain') {
    const sorted = [...chainList].sort(compareUnifiedTasksDesc)
    const total = sorted.length
    const maxPage = Math.max(1, Math.ceil(total / safeSize))
    const clampedPage = Math.min(safePage, maxPage)
    const start = (clampedPage - 1) * safeSize
    return {
      items: sorted.slice(start, start + safeSize),
      total,
      maxPage,
    }
  }

  const totalNormal = Math.max(0, Number(normalTotal) || 0)
  const total = totalNormal + chainList.length
  const maxPage = Math.max(1, Math.ceil(total / safeSize))
  const clampedPage = Math.min(safePage, maxPage)
  const start = (clampedPage - 1) * safeSize
  const end = clampedPage * safeSize
  const offset = Math.max(0, Math.floor(Number(normalWindowOffset) || 0))

  if (offset === 0) {
    const merged = [...normList, ...chainList].sort(compareUnifiedTasksDesc)
    return {
      items: merged.slice(start, end),
      total,
      maxPage,
    }
  }

  // 深翻页精确窗口合并：
  // 已知前 `offset` 条普通任务均排在 `normList[0]` 之前；
  // 链式任务中凡排序严格早于 `normList[0]` 的也归入前缀计数，其余与 `normList` 合并排序。
  if (normList.length === 0) {
    // 窗口已超出全部普通任务末尾，剩余位置全部由尚未展示的链式尾部填充
    const sortedChains = [...chainList].sort(compareUnifiedTasksDesc)
    const localStart = Math.max(0, start - totalNormal)
    const localEnd = Math.max(localStart, end - totalNormal)
    return {
      items: sortedChains.slice(localStart, localEnd),
      total,
      maxPage,
    }
  }

  const firstNormal = normList[0]
  let chainsBefore = 0
  const chainsFromWindow = []
  for (const ch of chainList) {
    if (compareUnifiedTasksDesc(ch, firstNormal) < 0) {
      chainsBefore += 1
    } else {
      chainsFromWindow.push(ch)
    }
  }

  const globalPrefixCount = offset + chainsBefore
  const mergedWindow = [...normList, ...chainsFromWindow].sort(compareUnifiedTasksDesc)
  const localStart = Math.max(0, start - globalPrefixCount)
  const localEnd = Math.max(localStart, end - globalPrefixCount)

  return {
    items: mergedWindow.slice(localStart, localEnd),
    total,
    maxPage,
  }
}

/**
 * 合并下拉筛选项：创建者、镜像、Harness。
 */
export function mergeUserOptions(summaryUsers = [], chains = []) {
  const set = new Set()
  ;(Array.isArray(summaryUsers) ? summaryUsers : []).forEach((u) => {
    if (u) set.add(String(u))
  })
  ;(Array.isArray(chains) ? chains : []).forEach((b) => {
    if (b?.created_by) set.add(String(b.created_by))
  })
  return Array.from(set).sort()
}

export function mergeImageOptions(summaryImages = {}, chains = []) {
  const map = new Map()
  if (summaryImages && typeof summaryImages === 'object') {
    Object.entries(summaryImages).forEach(([value, label]) => {
      if (value) map.set(value, label || shortImageName(value))
    })
  }
  ;(Array.isArray(chains) ? chains : []).forEach((b) => {
    const img = String(b?.image_name || '').trim()
    if (img && !map.has(img)) {
      map.set(img, shortImageName(img))
    }
  })
  return Array.from(map, ([value, label]) => ({ value, label })).sort((a, b) => a.label.localeCompare(b.label))
}

export function mergeHarnessOptions(storeTypes = [], chains = []) {
  const set = new Set([...(Array.isArray(storeTypes) ? storeTypes : []), ...HARNESS_OPTIONS])
  ;(Array.isArray(chains) ? chains : []).forEach((b) => {
    if (b?.harness_type) set.add(String(b.harness_type))
  })
  return Array.from(set)
}

/**
 * 汇总顶部 4 卡（沙箱并发 + 任务统计）的普通 + 链式合并指标。
 */
export function computeUnifiedDashboardStats({ summary = {}, chains = [], recentWindow = 200 } = {}) {
  const sum = summary && typeof summary === 'object' ? summary : {}
  const chainList = Array.isArray(chains) ? chains : []
  const recentChains = chainList.slice(0, recentWindow)

  const normalRecent = sum.recent && typeof sum.recent === 'object' ? sum.recent : {}
  const normalRecentTotal = Object.values(normalRecent).reduce((acc, v) => acc + (Number(v) || 0), 0)
  const normalRecentRunning = Number(normalRecent.running) || 0
  const normalRecentQueued = Number(normalRecent.queued) || 0

  const chainRecentRunning = recentChains.filter((b) => b?.status === 'running').length
  const chainRecentWaiting = recentChains.filter((b) => ['created', 'paused'].includes(b?.status)).length

  const normalTotal = Number(sum.total) || 0
  const normalDone = Number(sum.done) || 0
  const normalFailed = Number(sum.failed) || 0

  const chainTotal = chainList.length
  const chainDone = chainList.filter((b) => b?.status === 'completed').length
  const chainFailed = chainList.filter((b) => b?.status === 'failed').length

  const activeChainSandboxes = chainList.reduce((acc, b) => acc + (Number(b?.active_sandboxes) || 0), 0)

  const recentTotal = normalRecentTotal + recentChains.length
  const recentRunning = normalRecentRunning + chainRecentRunning
  const recentWaiting = normalRecentQueued + chainRecentWaiting
  const recentActive = recentRunning + recentWaiting
  const activePercent = recentTotal > 0 ? Math.min(100, (recentActive / recentTotal) * 100) : 0

  return {
    activeChainSandboxes,
    normalTotal,
    chainTotal,
    totalAll: normalTotal + chainTotal,
    doneAll: normalDone + chainDone,
    failedAll: normalFailed + chainFailed,
    recentTotal,
    recentRunning,
    recentWaiting,
    recentActive,
    activePercent,
  }
}

// Hive Platform 导航、权限守卫与旧路由收敛纯逻辑辅助函数（TEAM-329）
// 保持零 DOM / Vue 依赖，便于 Node 离线单测与 Router / Layout / SettingsOverview 共用。

const ROLE_RANK = {
  viewer: 0,
  user: 0,
  operator: 1,
  admin: 2,
}

export function normalizeRole(role) {
  return String(role || '').trim().toLowerCase()
}

export function isAdminRole(role) {
  return normalizeRole(role) === 'admin'
}

export function isOperatorRole(role) {
  const norm = normalizeRole(role)
  return norm === 'admin' || norm === 'operator'
}

/**
 * 侧边栏「全链路批跑」分组（仅保留「批跑录入与审批」）是否可见：仅 admin 可见。
 */
export function shouldShowFullPipelineGroup(role) {
  return isAdminRole(role)
}

/**
 * 路由前置守卫纯判定函数。
 * 返回 null 表示放行；否则返回目标重定向路由对象。
 */
export function resolveRouteGuard({ toName, toMeta, token, role } = {}) {
  const hasToken = Boolean(token)
  if (toName !== 'Login' && toName !== 'Register' && !hasToken) {
    return { name: 'Login' }
  }
  if (!hasToken) {
    return null
  }
  if (toMeta?.adminOnly && !isAdminRole(role)) {
    return { name: 'Dashboard' }
  }
  if (toMeta?.operatorOnly && !isOperatorRole(role)) {
    return { name: 'Dashboard' }
  }
  return null
}

/**
 * 计算侧边栏高亮菜单 index：
 * - 普通任务详情、原生链式详情、新建任务均归属「任务管理」(/dashboard)
 * - 已下线的 /qc-console 与 /pipeline-sandbox 不再占用侧栏高亮
 */
export function resolveActiveMenu(path) {
  const p = String(path || '')
  if (
    p.startsWith('/instance') ||
    p.startsWith('/logs') ||
    p.startsWith('/outputs') ||
    p.startsWith('/create') ||
    p.startsWith('/native-chains') ||
    p.startsWith('/chains')
  ) {
    return '/dashboard'
  }
  if (p.startsWith('/harness')) return '/harness-configs'
  if (p.startsWith('/issues')) return '/issues'
  if (p.startsWith('/wiki')) return '/wiki'
  if (p.startsWith('/task-register') || p.startsWith('/datasets')) return '/registrations'
  return p || '/dashboard'
}

/**
 * 旧 /native-chains 与 /chains 列表链接重定向到统一「任务管理」并自动选中「链式编排」筛选。
 */
export function buildNativeChainsRedirect(query = {}) {
  const q = query && typeof query === 'object' ? { ...query } : {}
  q.type = 'chain'
  return { path: '/dashboard', query: q }
}

/**
 * 旧 /native-chains/create 与 /chains/create 链接重定向到统一「新建任务」页并自动切换「链式编排」模式。
 */
export function buildNativeChainCreateRedirect(query = {}) {
  const q = query && typeof query === 'object' ? { ...query } : {}
  q.mode = 'chain'
  return { path: '/create', query: q }
}

/**
 * 过滤并归一化「系统设置」总览条目：
 * - 移除已下线的 /qc-console 与 /pipeline-sandbox 入口（即使旧后端仍下发也不再展示）
 * - 强制 /qc-submit 仅 admin 可见
 * - 将旧 /native-chains 入口归一化为统一任务管理（链式编排筛选）
 */
export function filterSettingsOverviewItems(items, role) {
  const callerRank = ROLE_RANK[normalizeRole(role)] ?? 0
  const list = Array.isArray(items) ? items : []
  const out = []

  for (const raw of list) {
    if (!raw || typeof raw !== 'object') continue
    const route = String(raw.route || '').trim()
    const key = String(raw.key || '').trim()
    if (
      route === '/qc-console' ||
      route.startsWith('/qc-console/') ||
      route === '/pipeline-sandbox' ||
      route.startsWith('/pipeline-sandbox/') ||
      key === 'pipeline_funnel' ||
      key === 'qc_console'
    ) {
      continue
    }

    let item = { ...raw }
    if (route === '/qc-submit' || key === 'submit_settings') {
      item.role = 'admin'
    } else if (route === '/native-chains' || key === 'native_chains') {
      item.route = '/dashboard?type=chain'
      item.group = 'HIVE 调度与资产'
      item.title = '任务管理（链式编排）'
    }

    const reqRole = normalizeRole(item.role || 'user')
    const reqRank = ROLE_RANK[reqRole] ?? 0
    if (callerRank < reqRank) continue
    out.push(item)
  }

  return out
}

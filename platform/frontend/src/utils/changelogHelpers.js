// HIVE 版本更新日志前端纯函数（与平台后端 api/services/changelog.py 同语义）。
// 语义参考 Team Hub packages/contracts/src/changelog.ts：SemVer + v 前缀 tag + 分类条目。
// 单独拆出便于 node --test 直接覆盖（不依赖 Vue / DOM）。

export const CHANGELOG_CATEGORIES = ['feature', 'improvement', 'fix']

export const CATEGORY_META = {
  feature: { label: '新增功能', tagType: 'primary' },
  improvement: { label: '体验优化', tagType: 'warning' },
  fix: { label: '问题修复', tagType: 'success' },
}

export function categoryLabel(category) {
  return CATEGORY_META[category]?.label || category || '其他'
}

export function categoryTagType(category) {
  return CATEGORY_META[category]?.tagType || 'info'
}

export function formatVersionTag(version) {
  const trimmed = String(version ?? '').trim()
  if (!trimmed) return 'v0.0.0'
  return /^[vV]/.test(trimmed) ? `v${trimmed.slice(1)}` : `v${trimmed}`
}

export function compareSemver(a, b) {
  const parse = (raw) => {
    const cleaned = String(raw ?? '').trim().replace(/^[vV]/, '').split(/[+-]/)[0]
    const m = /^(\d+)\.(\d+)\.(\d+)$/.exec(cleaned)
    if (!m) return null
    return [Number(m[1]), Number(m[2]), Number(m[3])]
  }
  const pa = parse(a)
  const pb = parse(b)
  if (!pa || !pb) return null
  for (let i = 0; i < 3; i += 1) {
    if (pa[i] !== pb[i]) return pa[i] < pb[i] ? -1 : 1
  }
  return 0
}

export function countByCategory(releases) {
  const counts = { all: 0, feature: 0, improvement: 0, fix: 0 }
  for (const release of releases || []) {
    for (const entry of release.entries || []) {
      counts.all += 1
      if (counts[entry.category] !== undefined) counts[entry.category] += 1
    }
  }
  return counts
}

function matchesSearch(release, entry, rawQuery) {
  const q = String(rawQuery || '').trim().toLowerCase()
  if (!q) return true
  const haystack = [
    release.version,
    formatVersionTag(release.version),
    release.date,
    release.title,
    release.summary,
    entry.title,
    entry.description,
    ...(entry.tickets || []),
  ]
    .join(' ')
    .toLowerCase()
  return haystack.includes(q)
}

export function filterReleases(releases, { category = 'all', query = '' } = {}) {
  return (releases || [])
    .map((release) => {
      const entries = (release.entries || []).filter((entry) => {
        if (category !== 'all' && entry.category !== category) return false
        return matchesSearch(release, entry, query)
      })
      return { release, entries }
    })
    .filter((item) => item.entries.length > 0)
}

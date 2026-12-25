import test from 'node:test'
import assert from 'node:assert/strict'

import {
  CHANGELOG_CATEGORIES,
  categoryLabel,
  categoryTagType,
  compareSemver,
  countByCategory,
  filterReleases,
  formatVersionTag,
} from '../src/utils/changelogHelpers.js'

const RELEASES = [
  {
    version: '1.0.0',
    date: '2026-12-24',
    title: '版本号系统与版本更新日志页面上线',
    summary: '引入 SemVer 与结构化 Changelog',
    entries: [
      { category: 'feature', title: '版本更新日志页面', description: '新增 /#/changelog', tickets: ['TEAM-332'] },
      { category: 'improvement', title: '顶栏版本徽标', description: '展示当前版本' },
    ],
  },
  {
    version: '0.9.0',
    date: '2026-12-23',
    title: '1219 原生链式编排合入主线',
    summary: '原生链式编排前端对齐',
    entries: [
      { category: 'feature', title: '原生链式编排前端对齐', description: '对齐任务管理', tickets: ['TEAM-329'] },
      { category: 'fix', title: '归档异步化修复', description: '修复 JSONL 换行', tickets: ['TEAM-307'] },
    ],
  },
]

test('formatVersionTag 补 v 前缀且幂等', () => {
  assert.equal(formatVersionTag('1.0.0'), 'v1.0.0')
  assert.equal(formatVersionTag('v1.0.0'), 'v1.0.0')
  assert.equal(formatVersionTag('V1.0.0'), 'v1.0.0')
  assert.equal(formatVersionTag('  '), 'v0.0.0')
  assert.equal(formatVersionTag(undefined), 'v0.0.0')
})

test('compareSemver 与 Team Hub 同语义', () => {
  assert.equal(compareSemver('1.0.0', '1.0.0'), 0)
  assert.equal(compareSemver('1.0.0', '1.0.1'), -1)
  assert.equal(compareSemver('2.0.0', '1.9.9'), 1)
  assert.equal(compareSemver('v0.9.0', '0.10.0'), -1)
  assert.equal(compareSemver('1.0.0-rc1', '1.0.0'), 0)
  assert.equal(compareSemver('bad', '1.0.0'), null)
})

test('分类元信息覆盖全部合法分类', () => {
  for (const category of CHANGELOG_CATEGORIES) {
    assert.ok(categoryLabel(category))
    assert.ok(categoryTagType(category))
  }
  assert.equal(categoryLabel('unknown'), 'unknown')
  assert.equal(categoryTagType('unknown'), 'info')
})

test('countByCategory 统计全部与各分类条目', () => {
  assert.deepEqual(countByCategory(RELEASES), { all: 4, feature: 2, improvement: 1, fix: 1 })
  assert.deepEqual(countByCategory([]), { all: 0, feature: 0, improvement: 0, fix: 0 })
})

test('filterReleases 按分类过滤并剔除空版本', () => {
  const onlyFix = filterReleases(RELEASES, { category: 'fix' })
  assert.equal(onlyFix.length, 1)
  assert.equal(onlyFix[0].release.version, '0.9.0')
  assert.equal(onlyFix[0].entries.length, 1)
  assert.equal(onlyFix[0].entries[0].title, '归档异步化修复')
})

test('filterReleases 支持关键字搜索（标题/描述/工单）', () => {
  const byTicket = filterReleases(RELEASES, { query: 'team-329' })
  assert.equal(byTicket.length, 1)
  assert.equal(byTicket[0].entries[0].title, '原生链式编排前端对齐')

  const byDesc = filterReleases(RELEASES, { query: 'JSONL' })
  assert.equal(byDesc.length, 1)
  assert.equal(byDesc[0].entries[0].category, 'fix')

  const all = filterReleases(RELEASES, {})
  assert.equal(all.length, 2)
  assert.equal(all[0].entries.length, 2)
})

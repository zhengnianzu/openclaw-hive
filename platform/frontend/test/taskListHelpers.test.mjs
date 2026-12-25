import test from 'node:test'
import assert from 'node:assert/strict'

import {
  TASK_KIND_CHAIN,
  TASK_KIND_NORMAL,
  compareUnifiedTasksDesc,
  computeUnifiedDashboardStats,
  computeUnifiedFetchPlan,
  filterChainTasksForUnifiedList,
  formatTaskCreatedAt,
  mergeAndSliceUnifiedTasks,
  mergeHarnessOptions,
  mergeImageOptions,
  mergeUserOptions,
  normalizeChainTaskRow,
  normalizeNormalTaskRow,
  normalizeTaskTypeFilter,
  parseTaskTimestampMs,
} from '../src/utils/taskListHelpers.js'

test('normalizeTaskTypeFilter accepts canonical values and aliases', () => {
  assert.equal(normalizeTaskTypeFilter(''), 'all')
  assert.equal(normalizeTaskTypeFilter('all'), 'all')
  assert.equal(normalizeTaskTypeFilter('normal'), 'normal')
  assert.equal(normalizeTaskTypeFilter('instance'), 'normal')
  assert.equal(normalizeTaskTypeFilter('chain'), 'chain')
  assert.equal(normalizeTaskTypeFilter('native-chain'), 'chain')
  assert.equal(normalizeTaskTypeFilter('unknown'), 'all')
})

test('parseTaskTimestampMs and formatTaskCreatedAt handle ISO and naive timestamps', () => {
  const t1 = parseTaskTimestampMs('2026-12-24T10:00:00+00:00')
  const t2 = parseTaskTimestampMs('2026-12-24T10:05:00Z')
  assert.ok(t2 > t1)
  assert.equal(t2 - t1, 5 * 60 * 1000)

  assert.equal(formatTaskCreatedAt('2026-12-24T11:22:33.456789'), '2026-12-24 11:22:33')
  assert.equal(formatTaskCreatedAt('2026-12-24 11:22:33'), '2026-12-24 11:22:33')
  assert.match(formatTaskCreatedAt('2026-12-24T10:00:00+00:00'), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/)
  assert.equal(formatTaskCreatedAt(''), '—')
})

test('computeUnifiedFetchPlan optimizes normal fetch for all/normal/chain and deep pages', () => {
  assert.deepEqual(
    computeUnifiedFetchPlan({ taskType: 'chain', page: 1, pageSize: 20, chainCount: 30 }),
    { fetchNormal: false, requests: [], windowNormalOffset: 0 },
  )
  assert.deepEqual(
    computeUnifiedFetchPlan({ taskType: 'normal', page: 3, pageSize: 20, chainCount: 15 }),
    { fetchNormal: true, requests: [{ page: 3, page_size: 20 }], windowNormalOffset: 40 },
  )
  // Fast single-call path when end <= 200
  assert.deepEqual(
    computeUnifiedFetchPlan({ taskType: 'all', page: 1, pageSize: 20, chainCount: 25 }),
    { fetchNormal: true, requests: [{ page: 1, page_size: 20 }], windowNormalOffset: 0 },
  )
  assert.deepEqual(
    computeUnifiedFetchPlan({ taskType: 'all', page: 5, pageSize: 20, chainCount: 25 }),
    { fetchNormal: true, requests: [{ page: 1, page_size: 100 }], windowNormalOffset: 0 },
  )
  // Deep page (page 20 * 20 = 400, start=380, chainCount=25 -> skipNormal=355 -> page 2 only!)
  assert.deepEqual(
    computeUnifiedFetchPlan({ taskType: 'all', page: 20, pageSize: 20, chainCount: 25 }),
    { fetchNormal: true, requests: [{ page: 2, page_size: 200 }], windowNormalOffset: 200 },
  )
})

test('mergeAndSliceUnifiedTasks interleaves normal and chain tasks accurately across modes and pages', () => {
  const normals = [
    { id: 'inst-5', seq: 5, name: 'normal-5', created_at: '2026-12-24T12:00:00Z' },
    { id: 'inst-3', seq: 3, name: 'normal-3', created_at: '2026-12-24T10:00:00Z' },
    { id: 'inst-1', seq: 1, name: 'normal-1', created_at: '2026-12-24T08:00:00Z' },
  ]
  const chains = [
    { id: 'Chain-4', seq: 4, name: 'chain-4', created_at: '2026-12-24T11:00:00Z', max_concurrency: 8 },
    { id: 'Chain-2', seq: 2, name: 'chain-2', created_at: '2026-12-24T09:00:00Z', max_concurrency: 4 },
  ]

  // Mode all, page 1 (size 3)
  const p1 = mergeAndSliceUnifiedTasks({
    taskType: 'all',
    page: 1,
    pageSize: 3,
    normalItems: normals,
    normalTotal: 3,
    normalWindowOffset: 0,
    filteredChains: chains,
  })
  assert.equal(p1.total, 5)
  assert.equal(p1.maxPage, 2)
  assert.deepEqual(
    p1.items.map((x) => [x.task_kind, x.id]),
    [
      [TASK_KIND_NORMAL, 'inst-5'],
      [TASK_KIND_CHAIN, 'Chain-4'],
      [TASK_KIND_NORMAL, 'inst-3'],
    ],
  )

  // Mode all, page 2 (size 3)
  const p2 = mergeAndSliceUnifiedTasks({
    taskType: 'all',
    page: 2,
    pageSize: 3,
    normalItems: normals,
    normalTotal: 3,
    normalWindowOffset: 0,
    filteredChains: chains,
  })
  assert.deepEqual(
    p2.items.map((x) => [x.task_kind, x.id]),
    [
      [TASK_KIND_CHAIN, 'Chain-2'],
      [TASK_KIND_NORMAL, 'inst-1'],
    ],
  )

  // Mode normal only
  const normOnly = mergeAndSliceUnifiedTasks({
    taskType: 'normal',
    page: 1,
    pageSize: 20,
    normalItems: normals,
    normalTotal: 3,
    filteredChains: chains,
  })
  assert.equal(normOnly.total, 3)
  assert.ok(normOnly.items.every((x) => x.task_kind === TASK_KIND_NORMAL))

  // Mode chain only
  const chainOnly = mergeAndSliceUnifiedTasks({
    taskType: 'chain',
    page: 1,
    pageSize: 20,
    normalItems: normals,
    normalTotal: 3,
    filteredChains: chains,
  })
  assert.equal(chainOnly.total, 2)
  assert.ok(chainOnly.items.every((x) => x.task_kind === TASK_KIND_CHAIN))
  assert.equal(chainOnly.items[0].concurrent_num, 8)
})

test('mergeAndSliceUnifiedTasks handles deep page offset window identically to full merge', () => {
  // Build 250 normal items and 10 chain items interleaved at known timestamps
  const baseMs = Date.parse('2026-12-24T00:00:00Z')
  const allNormals = Array.from({ length: 250 }, (_, idx) => {
    const num = 250 - idx
    return {
      id: `inst-${num}`,
      seq: num,
      name: `normal-${num}`,
      created_at: new Date(baseMs + num * 60_000).toISOString(),
    }
  })
  const allChains = [
    { id: 'Chain-top', seq: 10, name: 'chain-top', created_at: new Date(baseMs + 255 * 60_000).toISOString() },
    { id: 'Chain-mid', seq: 9, name: 'chain-mid', created_at: new Date(baseMs + 35.5 * 60_000).toISOString() },
    { id: 'Chain-old', seq: 8, name: 'chain-old', created_at: new Date(baseMs - 10 * 60_000).toISOString() },
  ]

  const oracle = [
    ...allNormals.map(normalizeNormalTaskRow),
    ...allChains.map(normalizeChainTaskRow),
  ].sort(compareUnifiedTasksDesc)

  // Check deep page 12 (pageSize=20 -> global indices [220, 240))
  const plan = computeUnifiedFetchPlan({ taskType: 'all', page: 12, pageSize: 20, chainCount: allChains.length })
  assert.equal(plan.windowNormalOffset, 200)
  const fetchedNormalWindow = allNormals.slice(200, 250)

  const page12 = mergeAndSliceUnifiedTasks({
    taskType: 'all',
    page: 12,
    pageSize: 20,
    normalItems: fetchedNormalWindow,
    normalTotal: allNormals.length,
    normalWindowOffset: plan.windowNormalOffset,
    filteredChains: allChains,
  })
  assert.equal(page12.total, 253)
  assert.deepEqual(
    page12.items.map((x) => x.row_key),
    oracle.slice(220, 240).map((x) => x.row_key),
  )

  // Check last page 13 (global indices [240, 253)) including Chain-old at the very end
  const page13 = mergeAndSliceUnifiedTasks({
    taskType: 'all',
    page: 13,
    pageSize: 20,
    normalItems: fetchedNormalWindow,
    normalTotal: allNormals.length,
    normalWindowOffset: 200,
    filteredChains: allChains,
  })
  assert.deepEqual(
    page13.items.map((x) => x.row_key),
    oracle.slice(240, 260).map((x) => x.row_key),
  )
  assert.equal(page13.items[page13.items.length - 1].id, 'Chain-old')
})

test('filterChainTasksForUnifiedList supports full and short image names along with status/keyword/seq', () => {
  const batches = [
    {
      id: 'Chain-20261224-001',
      seq: 21,
      name: 'frontend-lego-batch',
      status: 'running',
      harness_type: 'lego',
      image_name: 'swr.example.com/team/multiharness:26.12.03-dsh-subagent-2522',
      sandbox_type: 'linux',
      created_by: 'wanyi',
      created_at: '2026-12-24T09:00:00+00:00',
    },
    {
      id: 'Chain-20261224-002',
      seq: 22,
      name: 'general-cc-batch',
      status: 'paused',
      harness_type: 'claude-code',
      image_name: 'multiharness:26.12.03-dsh-subagent-2522',
      sandbox_type: 'linux',
      created_by: 'haochen',
      created_at: '2026-12-24T10:00:00+00:00',
    },
  ]

  // Short image name filter matches full registry path too
  const byImg = filterChainTasksForUnifiedList(batches, {
    imageFilter: 'multiharness:26.12.03-dsh-subagent-2522',
  })
  assert.equal(byImg.length, 2)
  assert.equal(byImg[0].id, 'Chain-20261224-002')

  const byStatus = filterChainTasksForUnifiedList(batches, { statusFilter: 'paused' })
  assert.deepEqual(byStatus.map((b) => b.id), ['Chain-20261224-002'])

  const bySeq = filterChainTasksForUnifiedList(batches, { seqSearch: '21' })
  assert.deepEqual(bySeq.map((b) => b.id), ['Chain-20261224-001'])
})

test('computeUnifiedDashboardStats and option mergers combine normal and chain metadata', () => {
  const stats = computeUnifiedDashboardStats({
    summary: {
      total: 100,
      done: 80,
      failed: 5,
      recent: { running: 2, queued: 3, completed: 15 },
    },
    chains: [
      { status: 'running', active_sandboxes: 12 },
      { status: 'paused', active_sandboxes: 0 },
      { status: 'completed', active_sandboxes: 0 },
      { status: 'failed', active_sandboxes: 0 },
    ],
  })
  assert.equal(stats.activeChainSandboxes, 12)
  assert.equal(stats.normalTotal, 100)
  assert.equal(stats.chainTotal, 4)
  assert.equal(stats.totalAll, 104)
  assert.equal(stats.doneAll, 81)
  assert.equal(stats.failedAll, 6)
  assert.equal(stats.recentRunning, 3)
  assert.equal(stats.recentWaiting, 4)
  assert.equal(stats.recentTotal, 24)

  assert.deepEqual(mergeUserOptions(['bob', 'alice'], [{ created_by: 'wanyi' }, { created_by: 'alice' }]), [
    'alice',
    'bob',
    'wanyi',
  ])
  const imgs = mergeImageOptions(
    { 'reg/a:1': 'a:1' },
    [{ image_name: 'reg/b:2' }, { image_name: 'reg/a:1' }],
  )
  assert.deepEqual(imgs, [
    { value: 'reg/a:1', label: 'a:1' },
    { value: 'reg/b:2', label: 'b:2' },
  ])
  const harnesses = mergeHarnessOptions(['dsh'], [{ harness_type: 'custom-harness' }])
  assert.ok(harnesses.includes('dsh'))
  assert.ok(harnesses.includes('custom-harness'))
})

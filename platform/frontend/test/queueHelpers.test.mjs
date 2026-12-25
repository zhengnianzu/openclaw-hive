import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import {
  LEGACY_MAX_CONCURRENT_HELPER,
  QUEUE_MAX_CONCURRENCY_HELPER,
  QUEUE_MAX_CONCURRENCY_PRESETS,
  buildCreateQueuePayload,
  buildEditQueueForm,
  buildUpdateQueuePayload,
  createDefaultQueueForm,
  formatQueueMaxConcurrency,
  getLoweringQuotaWarning,
  getQueueStatus,
  matchesQueueStatusFilter,
  parseQueueMaxConcurrency,
  validateQueueMaxConcurrency,
} from '../src/utils/queueHelpers.js'

const __dirname = path.dirname(fileURLToPath(import.meta.url))

test('parseQueueMaxConcurrency maps null/0/negative to 0 (unlimited) and keeps large integers', () => {
  assert.equal(parseQueueMaxConcurrency(null), 0)
  assert.equal(parseQueueMaxConcurrency(undefined), 0)
  assert.equal(parseQueueMaxConcurrency(''), 0)
  assert.equal(parseQueueMaxConcurrency(0), 0)
  assert.equal(parseQueueMaxConcurrency(-10), 0)
  assert.equal(parseQueueMaxConcurrency(256), 256)
  assert.equal(parseQueueMaxConcurrency(6000), 6000)
  assert.equal(parseQueueMaxConcurrency(100000), 100000)
})

test('validateQueueMaxConcurrency accepts 0, empty, and large positive integers while rejecting invalid values', () => {
  assert.deepEqual(validateQueueMaxConcurrency(0), { ok: true, value: 0, error: '' })
  assert.deepEqual(validateQueueMaxConcurrency(null), { ok: true, value: 0, error: '' })
  assert.deepEqual(validateQueueMaxConcurrency(''), { ok: true, value: 0, error: '' })
  assert.deepEqual(validateQueueMaxConcurrency(256), { ok: true, value: 256, error: '' })
  assert.deepEqual(validateQueueMaxConcurrency(6000), { ok: true, value: 6000, error: '' })
  assert.deepEqual(validateQueueMaxConcurrency('12000'), { ok: true, value: 12000, error: '' })

  for (const bad of [-1, -6000, 1.5, 'abc', Number.NaN, Number.POSITIVE_INFINITY, true, false]) {
    const res = validateQueueMaxConcurrency(bad)
    assert.equal(res.ok, false, `expected invalid for ${String(bad)}`)
    assert.ok(res.error.length > 0)
  }
})

test('formatQueueMaxConcurrency distinguishes numeric quota, full quota, and unlimited (0/null)', () => {
  const capped = formatQueueMaxConcurrency({
    id: 'prod-default-queue',
    max_concurrency: 6000,
    active_concurrency: 1000,
    queued_concurrency: 11111,
    available_concurrency: 5000,
  })
  assert.equal(capped.hasLimit, true)
  assert.equal(capped.cap, 6000)
  assert.equal(capped.active, 1000)
  assert.equal(capped.queued, 11111)
  assert.equal(capped.available, 5000)
  assert.equal(capped.isFull, false)
  assert.equal(capped.text, '1000 / 6000')
  assert.equal(capped.capLabel, '6000')
  assert.match(capped.tooltip, /min\(批次\/阶段并发上限, 队列 max_concurrency\)/)

  const full = formatQueueMaxConcurrency({
    id: 'prod-default-queue',
    max_concurrency: 256,
    active_concurrency: 256,
    queued_concurrency: 11855,
    available_concurrency: 0,
  })
  assert.equal(full.isFull, true)
  assert.equal(full.tagType, 'danger')
  assert.equal(full.text, '256 / 256')

  const unlimited = formatQueueMaxConcurrency({
    id: 'unlim-q',
    max_concurrency: null,
    active_concurrency: 42,
    queued_concurrency: 0,
    available_concurrency: null,
  })
  assert.equal(unlimited.hasLimit, false)
  assert.equal(unlimited.cap, null)
  assert.equal(unlimited.available, null)
  assert.equal(unlimited.isFull, false)
  assert.equal(unlimited.text, '不限')
  assert.equal(unlimited.capLabel, '不限')
  assert.equal(unlimited.active, 42)
  assert.match(unlimited.tooltip, /不限/)
})

test('getQueueStatus and matchesQueueStatusFilter reflect native-chain soft quota as well as legacy slots', () => {
  const prodFull = {
    id: 'prod-default-queue',
    enabled: true,
    paused: false,
    max_concurrency: 256,
    active_concurrency: 256,
    active_tasks: 0,
    effective_concurrent: 10,
  }
  assert.equal(getQueueStatus(prodFull).key, 'full')
  assert.equal(getQueueStatus(prodFull).text, '已满')
  assert.equal(matchesQueueStatusFilter(prodFull, 'full'), true)
  assert.equal(matchesQueueStatusFilter(prodFull, 'idle'), false)

  const prodRunning = {
    ...prodFull,
    max_concurrency: 6000,
    active_concurrency: 1000,
  }
  assert.equal(getQueueStatus(prodRunning).key, 'running')
  assert.equal(getQueueStatus(prodRunning).text, '运行中')
  assert.equal(matchesQueueStatusFilter(prodRunning, 'running'), true)

  const legacyFull = {
    id: 'legacy-q',
    max_concurrency: null,
    active_concurrency: 0,
    active_tasks: 1,
    effective_concurrent: 1,
  }
  assert.equal(getQueueStatus(legacyFull).key, 'full')

  const idleQueue = {
    id: 'idle-q',
    max_concurrency: 6000,
    active_concurrency: 0,
    active_tasks: 0,
    effective_concurrent: 1,
  }
  assert.equal(getQueueStatus(idleQueue).key, 'idle')

  assert.equal(getQueueStatus({ ...idleQueue, paused: true }).key, 'paused')
  assert.equal(getQueueStatus({ ...idleQueue, enabled: false }).key, 'disabled')
})

test('create and edit queue payload builders handle 0 (unlimited) and large quotas (6000+)', () => {
  const def = createDefaultQueueForm()
  assert.equal(def.max_concurrency, 0)
  assert.equal(def.max_concurrent, 1)

  // Create with 6000
  const c6k = buildCreateQueuePayload({
    ...def,
    id: 'q-high-6k',
    max_concurrency: 6000,
    max_concurrent: 10,
    description: '高并发队列',
  })
  assert.equal(c6k.error, '')
  assert.deepEqual(c6k.payload, {
    id: 'q-high-6k',
    name: 'q-high-6k',
    max_concurrency: 6000,
    max_concurrent: 10,
    description: '高并发队列',
    tail_skip_enabled: false,
    tail_skip_percent: 10,
  })

  // Create with 0 (unlimited)
  const cUnlim = buildCreateQueuePayload({
    ...def,
    id: 'q-unlim',
    max_concurrency: 0,
  })
  assert.equal(cUnlim.error, '')
  assert.equal(cUnlim.payload.max_concurrency, 0)

  // Create rejects missing id or negative max_concurrency
  assert.ok(buildCreateQueuePayload({ ...def, id: '   ' }).error)
  assert.ok(buildCreateQueuePayload({ ...def, id: 'q-bad', max_concurrency: -5 }).error)

  // Hydrate edit form from API row and patch to 6000
  const editForm = buildEditQueueForm({
    id: 'prod-default-queue',
    max_concurrency: 256,
    active_concurrency: 256,
    queued_concurrency: 11855,
    max_concurrent: 99,
    description: '默认队列',
    tail_skip_enabled: false,
    tail_skip_percent: 10,
  })
  assert.equal(editForm.max_concurrency, 256)
  assert.equal(editForm.active_concurrency, 256)
  assert.equal(editForm.max_concurrent, 99)

  const u6k = buildUpdateQueuePayload({ ...editForm, max_concurrency: 6000 })
  assert.equal(u6k.error, '')
  assert.equal(u6k.payload.max_concurrency, 6000)
  assert.equal(u6k.payload.max_concurrent, 99)

  // Patch to 0 explicitly sends 0 (clears soft cap on backend)
  const uZero = buildUpdateQueuePayload({ ...editForm, max_concurrency: 0 })
  assert.equal(uZero.error, '')
  assert.equal(uZero.payload.max_concurrency, 0)

  // Patch with empty string / null normalizes to 0 (unlimited)
  const uEmpty = buildUpdateQueuePayload({ ...editForm, max_concurrency: null })
  assert.equal(uEmpty.error, '')
  assert.equal(uEmpty.payload.max_concurrency, 0)

  // Patch rejects negative or fractional max_concurrency
  assert.ok(buildUpdateQueuePayload({ ...editForm, max_concurrency: -1 }).error)
  assert.ok(buildUpdateQueuePayload({ ...editForm, max_concurrency: 12.5 }).error)
})

test('getLoweringQuotaWarning warns only when lowering positive cap below current active concurrency', () => {
  assert.equal(getLoweringQuotaWarning(6000, 1000), '')
  assert.equal(getLoweringQuotaWarning(0, 1000), '')
  assert.equal(getLoweringQuotaWarning(1000, 1000), '')
  const warn = getLoweringQuotaWarning(256, 1000)
  assert.match(warn, /256/)
  assert.match(warn, /1000/)
  assert.match(warn, /不会被中断/)
})

test('presets and helper copy include 0, 6000 and explain max_concurrency vs max_concurrent clearly', () => {
  assert.ok(QUEUE_MAX_CONCURRENCY_PRESETS.includes(0))
  assert.ok(QUEUE_MAX_CONCURRENCY_PRESETS.includes(6000))
  assert.match(QUEUE_MAX_CONCURRENCY_HELPER, /min\(批次\/阶段并发上限, 队列 max_concurrency\)/)
  assert.match(QUEUE_MAX_CONCURRENCY_HELPER, /热生效/)
  assert.match(LEGACY_MAX_CONCURRENT_HELPER, /1~99/)
})

test('Queues.vue and QueuePicker.vue expose max_concurrency without artificial low :max caps', () => {
  const queuesVue = fs.readFileSync(path.join(__dirname, '../src/views/Queues.vue'), 'utf8')
  const pickerVue = fs.readFileSync(path.join(__dirname, '../src/components/QueuePicker.vue'), 'utf8')

  for (const [name, src] of [['Queues.vue', queuesVue], ['QueuePicker.vue', pickerVue]]) {
    assert.match(src, /max_concurrency/, `${name} must bind max_concurrency`)
    assert.match(src, /buildCreateQueuePayload/, `${name} must use buildCreateQueuePayload`)
    assert.match(src, /formatQueueMaxConcurrency/, `${name} must display formatted max_concurrency`)
    // Ensure max_concurrency input never has an artificial :max="99" or :max="1000" cap
    const inputBlocks = src.match(/<el-input-number[^>]*max_concurrency[^>]*\/>/g) || []
    assert.ok(inputBlocks.length >= 1, `${name} should render el-input-number for max_concurrency`)
    for (const blk of inputBlocks) {
      assert.doesNotMatch(blk, /:max\s*=/, `${name} max_concurrency input must not hard-cap :max`)
    }
  }
  assert.match(queuesVue, /buildUpdateQueuePayload/, 'Queues.vue must use buildUpdateQueuePayload')
})

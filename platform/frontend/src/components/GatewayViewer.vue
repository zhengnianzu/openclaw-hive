<template>
  <div class="gw">
    <!-- 顶部：整体用量 -->
    <div class="gw-stats">
      <div class="gw-stat">
        <span class="gw-stat-label">请求</span>
        <span class="gw-stat-value">{{ stats.total }}</span>
        <span class="gw-stat-sub" :class="{ bad: stats.failed }">{{ stats.failed }} 失败</span>
      </div>
      <div class="gw-stat">
        <span class="gw-stat-label">Input Tokens</span>
        <span class="gw-stat-value">{{ fmtNum(stats.tokIn) }}</span>
        <span class="gw-stat-sub">cached {{ fmtNum(stats.cached) }}</span>
      </div>
      <div class="gw-stat">
        <span class="gw-stat-label">Output Tokens</span>
        <span class="gw-stat-value">{{ fmtNum(stats.tokOut) }}</span>
        <span class="gw-stat-sub">累计</span>
      </div>
      <div class="gw-stat">
        <span class="gw-stat-label">Cache Hit</span>
        <span class="gw-stat-value">{{ fmtPct(stats.cacheHit) }}</span>
        <span class="gw-stat-sub">{{ stats.attempts }} 次上游尝试</span>
      </div>
      <div v-if="!stats.hasData" class="gw-stat is-warn">
        <span class="gw-stat-label">正文数据</span>
        <span class="gw-stat-value">仅索引</span>
        <span class="gw-stat-sub">data/ 未随交付物上传</span>
      </div>
    </div>

    <div v-if="truncated || stats.truncatedFiles" class="gw-warn">
      网关日志内容被截断（文件过大或超过读取上限），仅解析已加载部分；完整内容请下载原始 JSONL。
    </div>

    <div class="gw-main">
      <!-- 左：请求列表 -->
      <aside class="gw-list">
        <div class="gw-list-head">请求列表 <span>{{ requests.length }}</span></div>
        <div class="gw-list-body">
          <div v-for="(r, i) in requests" :key="r.id || i" class="gw-item"
            :class="{ active: i === activeIdx }" @click="activeIdx = i">
            <div class="gw-item-top">
              <span class="gw-idx">#{{ i + 1 }}</span>
              <span class="gw-status" :class="statusClass(r)">{{ statusText(r) }}</span>
              <span class="gw-time">{{ fmtGatewayTs(r.ts).slice(11) }}</span>
            </div>
            <div class="gw-item-mid">
              <span class="gw-model">{{ r.model || '—' }}</span>
              <span class="gw-tokens">{{ fmtNum(r.tokIn) }} → {{ fmtNum(r.tokOut) }}</span>
            </div>
            <div class="gw-item-sub">
              <span v-if="r.attempts > 1" class="gw-badge warn">尝试 {{ r.attempts }}</span>
              <span v-if="!r.data" class="gw-badge">仅索引</span>
              <span class="gw-gap">间隔 {{ fmtGap(r.gapMs) }}</span>
            </div>
          </div>
          <div v-if="!requests.length" class="gw-none">没有解析到网关请求</div>
        </div>
      </aside>

      <!-- 右：单条请求详情 -->
      <section class="gw-detail">
        <template v-if="active">
          <div class="gw-head">
            <div class="gw-head-main">
              <span class="gw-method">{{ active.method }}</span>
              <span class="gw-path">{{ active.path || '(未知路径)' }}</span>
              <span v-if="active.stream" class="gw-chip">stream</span>
              <span class="gw-chip">{{ active.model || '未知模型' }}</span>
              <span class="gw-status" :class="statusClass(active)">{{ statusText(active) }}</span>
            </div>
            <div class="gw-head-meta">
              <span>{{ fmtGatewayTs(active.ts) }}</span>
              <span v-if="active.provider">provider {{ active.provider }}</span>
              <span v-if="active.sessionId">session {{ active.sessionId }}</span>
              <span class="gw-mono">{{ active.id }}</span>
            </div>
            <div class="gw-pills">
              <button v-for="t in TABS" :key="t.id" class="gw-pill"
                :class="{ active: tab === t.id, 'is-err': t.id === 'error' && !active.success }"
                @click="tab = t.id">{{ t.label }}<span v-if="t.id === 'messages'"
                  class="gw-pill-count">{{ messages.length }}</span><span
                  v-if="t.id === 'events' && events.length" class="gw-pill-count">{{ events.length }}</span></button>
            </div>
          </div>

          <div class="gw-body">
            <!-- ===== 概览 ===== -->
            <template v-if="tab === 'overview'">
              <div class="gw-cards">
                <div class="gw-card"><span>Input Tokens</span><b>{{ fmtNum(active.tokIn) }}</b></div>
                <div class="gw-card"><span>Output Tokens</span><b>{{ fmtNum(active.tokOut) }}</b></div>
                <div class="gw-card"><span>Cache Hit</span><b>{{ fmtPct(active.cacheHit) }}</b></div>
                <div class="gw-card"><span>尝试次数</span><b>{{ active.attempts }}</b></div>
              </div>
              <div class="gw-props">
                <div v-for="p in overviewProps" :key="p.k" class="gw-prop">
                  <span>{{ p.k }}</span><span :class="{ 'gw-mono': p.mono }">{{ p.v }}</span>
                </div>
              </div>
              <div v-if="!active.data" class="gw-notice">
                该请求只有索引行（logs_proxy/traj/index.jsonl），正文 data/*.jsonl 未随本次交付物上传，
                Messages / Response / 事件流 不可用。
              </div>
            </template>

            <!-- ===== Messages ===== -->
            <template v-else-if="tab === 'messages'">
              <div v-if="!active.data" class="gw-notice">
                正文未上传，无法展示 messages。索引行仍保留 token 与状态。
              </div>
              <template v-else>
                <div class="gw-toolbar">
                  <div class="gw-seg">
                    <button v-for="f in roleFilters" :key="f.id" class="gw-seg-btn"
                      :class="{ active: roleFilter === f.id }" @click="roleFilter = f.id">
                      {{ f.label }}<span class="gw-seg-count">{{ f.count }}</span>
                    </button>
                  </div>
                  <div class="gw-toolbar-right">
                    <span class="gw-hint">共 {{ messages.length }} 条 · {{ fmtNum(totalChars) }} 字符</span>
                    <el-button size="small" text @click="toggleAllBlocks">{{ allBlocksExpanded ? '全部收起' : '全部展开' }}</el-button>
                  </div>
                </div>

                <div class="gw-params">
                  <span v-for="p in requestParams" :key="p.k" class="gw-param">
                    <span class="gw-param-k">{{ p.k }}</span>
                    <span class="gw-param-v">{{ p.v }}</span>
                  </span>
                </div>

                <!-- 气泡列表：每个 block 独立一个气泡，对齐 TrajBlocks 的层次感 -->
                <div class="gw-bubbles">
                  <template v-for="b in flatBlocks" :key="b.key">
                    <!-- 超多 block 时的截断提示 -->
                    <div v-if="b.role === '__more__'" class="gmb-more">
                      <el-button size="small" text @click="expandMoreBlocks(b.msgIdx)">
                        + {{ b.remaining }} 个更多 block（{{ b.role_label }}）
                      </el-button>
                    </div>
                    <!-- 普通气泡 -->
                    <div v-else class="gmb" :class="`gmb-${b.role}`">
                      <div class="gmb-head" @click="toggleBlock(b.key)">
                        <span class="gmb-role-tag">{{ roleLabel(b.role) }}</span>
                        <span v-if="b.toolName" class="gmb-tool-name">{{ b.toolName }}</span>
                        <span v-if="b.type && b.type !== 'text'" class="gmb-type">{{ b.type }}</span>
                        <span v-if="b.resolvedToolName" class="gmb-tool-id">↑ {{ b.resolvedToolName }}</span>
                        <span v-if="b.toolCallId && !b.resolvedToolName" class="gmb-tool-id">id={{ b.toolCallId.slice(0, 10) }}</span>
                        <span v-if="b.blockOf > 1" class="gmb-of">block {{ b.blockIdx + 1 }}/{{ b.blockOf }}</span>
                        <span class="gmb-chars">{{ fmtNum(b.chars) }} 字符</span>
                        <span class="gmb-fold">{{ openBlocks.has(b.key) ? '▾' : '▸' }}</span>
                      </div>

                      <div v-if="openBlocks.has(b.key)" class="gmb-body">
                        <!-- text block + 可读角色 → MarkdownView 渲染 -->
                        <MarkdownView v-if="b.isMarkdown" class="gmb-md" :content="b.text" />
                        <!-- image block -->
                        <div v-else-if="b.type === 'image_url' || b.type === 'image'" class="gmb-image-hint">
                          [图片数据]
                        </div>
                        <!-- tool_calls args / tool result 等 → <pre> -->
                        <pre v-else class="gw-pre gmb-pre">{{ b.text || '(空)' }}</pre>
                      </div>
                      <div v-else-if="b.preview" class="gmb-preview">{{ b.preview }}</div>
                    </div>
                  </template>

                  <div v-if="!flatBlocks.length" class="gw-none">当前筛选下没有消息</div>
                </div>
              </template>
            </template>

            <!-- ===== Response ===== -->
            <template v-else-if="tab === 'response'">
              <div v-if="!active.data" class="gw-notice">正文未上传，无法展示响应。</div>
              <template v-else>
                <div v-if="response.errorBody" class="gw-section">
                  <div class="gw-section-title">错误响应</div>
                  <pre class="gw-pre is-err">{{ prettyMaybeJson(response.errorBody) }}</pre>
                </div>
                <div class="gw-section">
                  <div class="gw-section-title">
                    助手回复
                    <span v-if="response.finishReason" class="gw-tag">finish_reason={{ response.finishReason }}</span>
                    <span v-if="response.nonStream" class="gw-tag">非流式</span>
                  </div>
                  <pre class="gw-pre">{{ response.text || '(无文本回复)' }}</pre>
                </div>
                <div v-if="response.reasoning" class="gw-section">
                  <div class="gw-section-title">思考内容 (reasoning_content)</div>
                  <pre class="gw-pre gw-reasoning">{{ response.reasoning }}</pre>
                </div>
                <div v-if="response.toolCalls.length" class="gw-section">
                  <div class="gw-section-title">响应中的工具调用</div>
                  <div v-for="tc in response.toolCalls" :key="tc.idx" class="gw-call">
                    <span class="gw-call-name">{{ tc.name }}</span>
                    <pre class="gw-pre gw-call-args">{{ tc.args || '(无参数)' }}</pre>
                  </div>
                </div>
                <div v-if="response.usage" class="gw-section">
                  <div class="gw-section-title">usage</div>
                  <pre class="gw-pre">{{ JSON.stringify(response.usage, null, 2) }}</pre>
                </div>
              </template>
            </template>

            <!-- ===== Tools ===== -->
            <template v-else-if="tab === 'tools'">
              <div v-if="!active.data" class="gw-notice">正文未上传，无法展示工具定义。</div>
              <template v-else>
                <div class="gw-section">
                  <div class="gw-section-title">请求工具定义（{{ requestTools.length }}）</div>
                  <div v-for="(t, i) in requestTools" :key="i" class="gw-tool" @click="toggleTool(i)">
                    <div class="gw-tool-head">
                      <span class="gw-tool-name">{{ t.name }}</span>
                      <span class="gw-tool-desc">{{ t.summary }}</span>
                      <span class="gw-tool-toggle">{{ openTools.has(i) ? '▾' : '▸' }}</span>
                    </div>
                    <pre v-if="openTools.has(i)" class="gw-pre">{{ t.params }}</pre>
                  </div>
                  <div v-if="!requestTools.length" class="gw-none">本次请求没有携带工具定义</div>
                </div>
                <div class="gw-section">
                  <div class="gw-section-title">响应工具调用（{{ response.toolCalls.length }}）</div>
                  <div v-for="tc in response.toolCalls" :key="tc.idx" class="gw-call">
                    <span class="gw-call-name">{{ tc.name }}</span>
                    <pre class="gw-pre gw-call-args">{{ tc.args || '(无参数)' }}</pre>
                  </div>
                  <div v-if="!response.toolCalls.length" class="gw-none">本次响应没有工具调用</div>
                </div>
              </template>
            </template>

            <!-- ===== Raw JSON ===== -->
            <template v-else-if="tab === 'raw'">
              <div class="gw-toolbar">
                <span class="gw-hint">完整记录（鉴权类字段已打码）</span>
                <el-button size="small" @click="copyRaw">复制</el-button>
              </div>
              <pre class="gw-pre is-json" v-html="rawHtml" />
            </template>

            <!-- ===== 事件流 ===== -->
            <template v-else-if="tab === 'events'">
              <div v-if="!events.length" class="gw-notice">没有事件记录（非流式响应只写 res.json）。</div>
              <template v-else>
                <div class="gw-toolbar">
                  <span class="gw-hint">共 {{ events.length }} 个事件{{ events.length > EVENTS_SHOWN ? `，仅显示前 ${EVENTS_SHOWN} 个` : '' }}</span>
                </div>
                <div v-for="(e, i) in events.slice(0, EVENTS_SHOWN)" :key="i" class="gw-event" @click="toggleEvent(i)">
                  <span class="gw-event-idx">{{ i }}</span>
                  <span class="gw-event-type">{{ eventLabel(e) }}</span>
                  <span class="gw-event-brief">{{ eventBrief(e) }}</span>
                  <span class="gw-msg-toggle">{{ openEvents.has(i) ? '▾' : '▸' }}</span>
                  <pre v-if="openEvents.has(i)" class="gw-pre gw-event-raw">{{ JSON.stringify(e, null, 2) }}</pre>
                </div>
              </template>
            </template>

            <!-- ===== 错误 ===== -->
            <template v-else>
              <div v-if="active.success && (active.status == null || active.status < 400)" class="gw-ok">
                本次请求无错误（HTTP {{ active.status }}）。
              </div>
              <template v-else>
                <div class="gw-err-head">
                  <span class="gw-err-code">{{ active.status == null ? '—' : active.status }}</span>
                  <div>
                    <div class="gw-err-title">{{ errorTitle }}</div>
                    <div class="gw-err-sub">
                      上游状态 {{ response.upstreamStatus ?? '—' }} · 尝试 {{ active.attempts }} 次
                      <span v-if="errorKey"> · key {{ errorKey }}</span>
                    </div>
                  </div>
                </div>
                <div class="gw-section">
                  <div class="gw-section-title">错误内容</div>
                  <pre class="gw-pre is-err">{{ errorDetail }}</pre>
                </div>
                <div class="gw-section">
                  <div class="gw-section-title">排查提示</div>
                  <ul class="gw-tips">
                    <li v-if="active.status === 401 || active.status === 403">
                      上游拒绝了鉴权。检查客户端使用的 key 是否属于本任务（带沙箱后缀），
                      以及 OpenClaw auth profile 里是否残留了其它环境的 key。
                    </li>
                    <li v-if="active.status === 429 || active.status === 406">
                      上游限流。网关对 406/429 会自动重试，仍失败说明上游持续拥塞。
                    </li>
                    <li v-if="active.status >= 500">上游服务异常，检查供应商侧健康状态。</li>
                    <li v-if="!active.success && active.status && active.status < 400">
                      网关标记 success=false，但 HTTP 状态是 2xx，检查流是否中途断开。
                    </li>
                    <li>同一时段的多条失败请求可在左侧列表按时间与尝试次数对照。</li>
                  </ul>
                </div>
              </template>
            </template>
          </div>
        </template>

        <div v-else class="gw-none gw-empty">没有可展示的网关请求</div>
      </section>
    </div>
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { highlightJson } from '../utils/artifacts'
import { copyText } from '../utils/clipboard'
import {
  buildGatewayModel, extractResponse, fmtGap, fmtGatewayTs,
  maskSecrets, normalizeMessages, maskSecret,
} from '../utils/gateway'
import MarkdownView from './MarkdownView.vue'

const props = defineProps({
  sources: { type: Array, default: () => [] },   // [{rel, text}]
  focusRel: { type: String, default: '' },       // 用户点开的那个网关文件
  truncated: { type: Boolean, default: false },
})

const TABS = [
  { id: 'overview', label: '概览' },
  { id: 'messages', label: 'Messages' },
  { id: 'response', label: 'Response' },
  { id: 'tools', label: 'Tools' },
  { id: 'raw', label: 'Raw JSON' },
  { id: 'events', label: '事件流' },
  { id: 'error', label: '错误' },
]

const EVENTS_SHOWN = 100

const tab = ref('overview')
const activeIdx = ref(-1)
const roleFilter = ref('all')
const openBlocks = ref(new Set())
const showMoreMsgs = ref(new Map())
const openTools = ref(new Set())
const openEvents = ref(new Set())

const model = computed(() => buildGatewayModel(props.sources))
const requests = computed(() => model.value.requests)
const stats = computed(() => model.value.stats)

const active = computed(() => requests.value[activeIdx.value] || null)
const messages = computed(() => normalizeMessages(active.value?.data?.req))
const response = computed(() => extractResponse(active.value?.data))
const events = computed(() => response.value.events || [])
const requestTools = computed(() => {
  const list = active.value?.data?.req?.tools
  if (!Array.isArray(list)) return []
  return list.map(t => {
    const fn = t.function || t
    const desc = String(fn.description || '')
    return {
      name: fn.name || t.name || 'unknown',
      summary: desc ? desc.split('\n')[0].slice(0, 120) : '',
      params: fn.parameters ? JSON.stringify(fn.parameters, null, 2) : '(无参数 schema)',
    }
  })
})

const totalChars = computed(() => messages.value.reduce((n, m) => n + m.chars, 0))

// ── 气泡展开状态（block 粒度，取代原 message 粒度的 openMsgs）──────────────
const BLOCKS_DEFAULT_SHOW = 3         // user/system 多段时默认只展 3 个
const BLOCKS_THRESHOLD = 5            // 超过 5 个才截断

// toolCallId → toolName 反查表（从 assistant 消息的 toolCalls 建立）
const toolCallMap = computed(() => {
  const map = new Map()
  for (const m of messages.value) {
    if (m.role === 'assistant') {
      for (const tc of m.toolCalls) {
        if (tc.id) map.set(tc.id, tc.name)
      }
    }
  }
  return map
})

// 把 visibleMessages 展平成独立 block 列表，每个 block 有唯一 key
const flatBlocks = computed(() => {
  const tcMap = toolCallMap.value
  const result = []
  for (const m of visibleMessages.value) {
    const msgIdx = m.idx
    const allMsgBlocks = []

    // content blocks
    for (let bi = 0; bi < m.blocks.length; bi++) {
      const b = m.blocks[bi]
      const chars = b.text ? b.text.length : 0
      const isLong = chars > 1200
      const isMarkdown = (m.role === 'system' || m.role === 'user' || m.role === 'assistant')
        && b.type === 'text'
      const preview = b.text ? b.text.replace(/\s+/g, ' ').trim().slice(0, 160) : ''
      allMsgBlocks.push({
        key: `${msgIdx}-b${bi}`,
        msgIdx,
        blockIdx: bi,
        blockOf: 0,          // 填在后面
        role: m.role === 'tool' ? 'toolResult' : m.role,
        type: b.type || 'text',
        text: b.text || '',
        toolName: '',
        toolCallId: m.toolCallId || '',
        resolvedToolName: m.toolCallId ? (tcMap.get(m.toolCallId) || '') : '',
        chars,
        isLong,
        isMarkdown,
        preview: isLong || m.role === 'system' ? preview : '',
      })
    }

    // tool_calls
    for (let ti = 0; ti < m.toolCalls.length; ti++) {
      const tc = m.toolCalls[ti]
      const chars = tc.args ? tc.args.length : 0
      allMsgBlocks.push({
        key: `${msgIdx}-tc${ti}`,
        msgIdx,
        blockIdx: m.blocks.length + ti,
        blockOf: 0,
        role: 'toolCall',
        type: 'function',
        text: tc.args || '(无参数)',
        toolName: tc.name,
        toolCallId: tc.id || '',
        resolvedToolName: '',
        chars,
        isLong: chars > 1200,
        isMarkdown: false,
        preview: tc.name,
      })
    }

    // 修正 blockOf
    for (const b of allMsgBlocks) b.blockOf = allMsgBlocks.length

    // 超过阈值时截断：只展 BLOCKS_DEFAULT_SHOW 个，其余插一条 __more__ 哨兵
    const expanded = showMoreMsgs.value.get(msgIdx)
    if (!expanded && allMsgBlocks.length > BLOCKS_THRESHOLD) {
      result.push(...allMsgBlocks.slice(0, BLOCKS_DEFAULT_SHOW))
      result.push({
        key: `${msgIdx}-more`,
        role: '__more__',
        msgIdx,
        remaining: allMsgBlocks.length - BLOCKS_DEFAULT_SHOW,
        role_label: m.role,
      })
    } else {
      result.push(...allMsgBlocks)
    }
  }
  return result
})

const allBlocksExpanded = computed(() => {
  const real = flatBlocks.value.filter(b => b.role !== '__more__')
  return real.length > 0 && real.every(b => openBlocks.value.has(b.key))
})

function toggleBlock(key) {
  const s = new Set(openBlocks.value)
  s.has(key) ? s.delete(key) : s.add(key)
  openBlocks.value = s
}

function toggleAllBlocks() {
  const real = flatBlocks.value.filter(b => b.role !== '__more__')
  if (allBlocksExpanded.value) {
    openBlocks.value = new Set()
  } else {
    openBlocks.value = new Set(real.map(b => b.key))
  }
}

function expandMoreBlocks(msgIdx) {
  const m = new Map(showMoreMsgs.value)
  m.set(msgIdx, true)
  showMoreMsgs.value = m
}

// 对 messages 重新计算时重置展开状态
const allExpanded = computed(() => allBlocksExpanded.value)   // 兼容旧 toggleAll 引用

const roleFilters = computed(() => {
  const counts = new Map()
  for (const m of messages.value) counts.set(m.role, (counts.get(m.role) || 0) + 1)
  return [{ id: 'all', label: '全部', count: messages.value.length },
    ...[...counts.entries()].map(([role, count]) => ({
      id: role, label: role.charAt(0).toUpperCase() + role.slice(1), count,
    }))]
})
const visibleMessages = computed(() => {
  const list = messages.value.map(m => ({
    ...m,
    preview: previewOf(m),
  }))
  if (roleFilter.value === 'all') return list
  return list.filter(m => m.role === roleFilter.value)
})

const requestParams = computed(() => {
  const req = active.value?.data?.req || {}
  const keys = ['model', 'stream', 'max_tokens', 'temperature', 'reasoning_effort',
    'tool_choice', 'prompt_cache_key']
  return keys
    .filter(k => req[k] !== undefined && req[k] !== null && req[k] !== '')
    .map(k => ({ k, v: typeof req[k] === 'object' ? JSON.stringify(req[k]) : String(req[k]) }))
})

const overviewProps = computed(() => {
  const a = active.value
  if (!a) return []
  const idx = a.index || {}
  return [
    { k: '请求时间', v: fmtGatewayTs(a.ts) },
    { k: '请求 ID', v: a.id || '—', mono: true },
    { k: 'Sandbox ID', v: a.sandboxId || '—', mono: true },
    { k: 'Provider / 协议', v: `${a.provider || '—'} / ${a.protocol || '—'}` },
    { k: '返回状态 / 上游状态', v: `${a.status ?? '—'} / ${response.value.upstreamStatus ?? '—'}` },
    { k: '模型', v: a.model || '—' },
    { k: '流式', v: a.stream ? '是' : '否' },
    { k: '会话 ID', v: a.sessionId || '—' },
    { k: '日志文件', v: a.file || '—', mono: true },
    { k: 'offset / length', v: `${idx.offset ?? '—'} / ${idx.length ?? '—'}` },
    { k: '距上一条', v: fmtGap(a.gapMs) },
  ]
})

const rawText = computed(() => {
  const a = active.value
  if (!a) return ''
  const raw = { ...(a.data || a.index || {}) }
  // __rel 是解析时附带的内部字段，不属于原始日志
  delete raw.__rel
  return JSON.stringify(maskSecrets(raw), null, 2)
})
const rawHtml = computed(() => highlightJson(rawText.value))

const errorKey = computed(() => {
  const auth = active.value?.data?.headers?.authorization
  return auth ? maskSecret(auth) : ''
})
const errorTitle = computed(() => {
  if (active.value?.status === 401) return '鉴权失败（上游拒绝了该 key）'
  if (active.value?.status === 403) return '无权限'
  if (active.value?.status === 429 || active.value?.status === 406) return '上游限流'
  if ((active.value?.status || 0) >= 500) return '上游服务异常'
  return active.value?.success ? '流异常结束' : '请求失败'
})
const errorDetail = computed(() => {
  if (response.value.errorBody) return prettyMaybeJson(response.value.errorBody)
  if (!active.value?.data) return '正文未上传，仅索引可用。'
  return '上游未返回错误正文。'
})

watch(requests, () => {
  resetActive()
}, { immediate: true })

watch(() => props.focusRel, () => { resetActive() })

function resetActive() {
  const list = requests.value
  if (!list.length) { activeIdx.value = -1; return }
  let i = -1
  if (props.focusRel) {
    // 点开哪个每小时文件，就选该文件里的第一条请求；点 index → 默认最后一条
    i = list.findIndex(r => r.file === props.focusRel)
    if (i < 0) i = list.findIndex(r => r.data?.__rel === props.focusRel)
  }
  activeIdx.value = i >= 0 ? i : list.length - 1
  roleFilter.value = 'all'
  resetExpanded()
}

function resetExpanded() {
  const s = new Set()
  // 对 messages 做初始化展开判定：system + 长内容折叠，其余展开
  // 但此时 flatBlocks 依赖 messages，而 messages 依赖 active.value，
  // active 在 resetExpanded 调用时已经是新值，可以直接遍历
  for (const m of messages.value) {
    const allBlocks = [...m.blocks, ...m.toolCalls.map(tc => ({ type: 'toolCall', chars: tc.args.length }))]
    for (let bi = 0; bi < m.blocks.length; bi++) {
      const b = m.blocks[bi]
      const chars = b.text ? b.text.length : 0
      const key = `${m.idx}-b${bi}`
      if (m.role !== 'system' && chars <= 1200) s.add(key)
    }
    for (let ti = 0; ti < m.toolCalls.length; ti++) {
      const tc = m.toolCalls[ti]
      const key = `${m.idx}-tc${ti}`
      if (tc.args.length <= 1200) s.add(key)
    }
  }
  openBlocks.value = s
  showMoreMsgs.value = new Map()
  openTools.value = new Set()
  openEvents.value = new Set()
}

// 切换请求时保留当前 tab：排查 401 时通常要连着看几条的「错误」页，
// 每次点回概览反而碍事。只重置消息展开状态与角色筛选。
watch(active, () => { roleFilter.value = 'all'; resetExpanded() })

function roleLabel(role) {
  const map = { system: 'SYSTEM', user: 'USER', assistant: 'ASSISTANT',
    tool: 'TOOL', toolResult: 'TOOL', toolCall: 'TOOL CALL', developer: 'DEV' }
  return map[role] || (role || 'unknown').toUpperCase()
}

function toggleTool(i) {
  const s = new Set(openTools.value)
  s.has(i) ? s.delete(i) : s.add(i)
  openTools.value = s
}
function toggleEvent(i) {
  const s = new Set(openEvents.value)
  s.has(i) ? s.delete(i) : s.add(i)
  openEvents.value = s
}

function previewOf(m) {
  const first = m.blocks.find(b => b.text) || null
  const text = first ? first.text : (m.toolCalls[0]?.name || '')
  if (!text) return ''
  const one = text.replace(/\s+/g, ' ').trim()
  return one.length > 160 ? `${one.slice(0, 160)}…` : one
}

function statusText(r) {
  if (!r.data && r.status == null) return '索引'
  return r.status == null ? '—' : String(r.status)
}
function statusClass(r) {
  if (r.success) return 'ok'
  if (r.status == null) return ''
  return 'err'
}
function eventLabel(e) {
  if (!e || typeof e !== 'object') return 'event'
  if (e.type) return e.type
  const ch = Array.isArray(e.choices) ? e.choices[0] : null
  if (ch?.delta?.content) return 'delta'
  if (ch?.finish_reason) return 'finish'
  if (e.usage) return 'usage'
  return 'event'
}
function eventBrief(e) {
  if (!e || typeof e !== 'object') return String(e).slice(0, 120)
  if (e.type === 'error_body') return String(e.body || '').slice(0, 120)
  if (e.type) return e.status_code != null ? `status ${e.status_code}` : ''
  const ch = Array.isArray(e.choices) ? e.choices[0] : null
  if (ch?.delta?.content) return String(ch.delta.content).slice(0, 120)
  if (ch?.finish_reason) return `finish_reason=${ch.finish_reason}`
  const u = e.usage
  if (u) return `in ${u.prompt_tokens ?? u.input_tokens ?? 0} / out ${u.completion_tokens ?? u.output_tokens ?? 0}`
  return ''
}

function prettyMaybeJson(s) {
  try { return JSON.stringify(JSON.parse(String(s)), null, 2) } catch { return String(s) }
}
function fmtNum(n) {
  if (n == null) return '—'
  return Number(n).toLocaleString()
}
function fmtPct(v) {
  if (v == null || !Number.isFinite(v)) return '—'
  return `${(v * 100).toFixed(1)}%`
}
async function copyRaw() {
  try {
    await copyText(rawText.value)
    ElMessage.success('已复制（鉴权字段已打码）')
  } catch {
    ElMessage.info('复制失败，请手动选择内容')
  }
}
</script>

<style scoped>
.gw { display: flex; flex-direction: column; height: 100%; min-height: 0; font-size: 12px; color: #28303d; }
.gw-stats { display: flex; gap: 10px; padding: 10px 12px; border-bottom: 1px solid #eef1f6; flex-shrink: 0; flex-wrap: wrap; }
.gw-stat { min-width: 132px; padding: 8px 12px; border-radius: 8px; background: #f7f9fd; display: flex; flex-direction: column; gap: 2px; }
.gw-stat-label { font-size: 11px; color: #8b97a8; }
.gw-stat-value { font-size: 18px; font-weight: 700; color: #1f2b3d; line-height: 1.2; }
.gw-stat-sub { font-size: 11px; color: #9aa6b6; }
.gw-stat-sub.bad { color: #d9534f; }
.gw-stat.is-warn { background: #fff7e8; }
.gw-stat.is-warn .gw-stat-value { font-size: 15px; color: #b07d2f; }
.gw-warn { padding: 6px 12px; font-size: 11px; color: #b07d2f; background: #fdf6e8; border-bottom: 1px solid #f5e7c9; }

.gw-main { flex: 1; display: flex; min-height: 0; }
.gw-list { width: 236px; flex-shrink: 0; border-right: 1px solid #eef1f6; display: flex; flex-direction: column; }
.gw-list-head { padding: 9px 12px; font-weight: 600; border-bottom: 1px solid #eef1f6; color: #5c6b80; }
.gw-list-head span { color: #9aa6b6; font-weight: 400; margin-left: 4px; }
.gw-list-body { flex: 1; overflow: auto; padding: 6px; }
.gw-item { padding: 7px 9px; border-radius: 7px; cursor: pointer; border: 1px solid transparent; }
.gw-item:hover { background: #f7f9fd; }
.gw-item.active { background: #eef4ff; border-color: #d8e5ff; }
.gw-item-top { display: flex; align-items: center; gap: 6px; }
.gw-idx { font-weight: 600; color: #5b6b80; }
.gw-status { font-size: 10px; font-weight: 600; border-radius: 4px; padding: 1px 5px; background: #f0f2f5; color: #8b97a8; }
.gw-status.ok { background: #e8f7f0; color: #159a74; }
.gw-status.err { background: #fdecec; color: #d9534f; }
.gw-time { margin-left: auto; font-size: 10px; color: #a4b1c1; font-variant-numeric: tabular-nums; }
.gw-item-mid { display: flex; justify-content: space-between; gap: 6px; margin-top: 3px; }
.gw-model { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #3c4a5e; }
.gw-tokens { color: #8b97a8; font-variant-numeric: tabular-nums; flex-shrink: 0; }
.gw-item-sub { display: flex; align-items: center; gap: 5px; margin-top: 3px; font-size: 10px; color: #a4b1c1; }
.gw-badge { background: #f0f2f5; color: #7c8a9e; border-radius: 4px; padding: 0 5px; }
.gw-badge.warn { background: #fff2dc; color: #b07d2f; }
.gw-gap { margin-left: auto; }

.gw-detail { flex: 1; min-width: 0; display: flex; flex-direction: column; }
.gw-head { padding: 10px 14px 0; border-bottom: 1px solid #eef1f6; flex-shrink: 0; }
.gw-head-main { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.gw-method { font-weight: 700; color: #3064e7; }
.gw-path { font-family: ui-monospace, monospace; font-size: 12px; color: #28303d; }
.gw-chip { background: #f0f4fb; color: #5c6b80; border-radius: 4px; padding: 1px 6px; font-size: 10px; }
.gw-head-meta { display: flex; gap: 12px; margin-top: 5px; color: #9aa6b6; font-size: 11px; flex-wrap: wrap; }
.gw-mono { font-family: ui-monospace, monospace; }
.gw-pills { display: flex; gap: 4px; margin-top: 9px; flex-wrap: wrap; }
.gw-pill { border: 0; background: transparent; padding: 6px 10px; border-radius: 6px 6px 0 0; color: #7f8da1; cursor: pointer; font-size: 12px; }
.gw-pill.active { background: #eef4ff; color: #3064e7; font-weight: 600; }
.gw-pill.is-err { color: #d9534f; }
.gw-pill-count { margin-left: 4px; font-size: 10px; opacity: .7; }

.gw-body { flex: 1; overflow: auto; padding: 12px 14px 20px; min-height: 0; }
.gw-cards { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; margin-bottom: 12px; }
.gw-card { background: #f7f9fd; border-radius: 8px; padding: 9px 12px; display: flex; flex-direction: column; gap: 3px; }
.gw-card span { font-size: 11px; color: #8b97a8; }
.gw-card b { font-size: 17px; color: #1f2b3d; }
.gw-props { border-top: 1px solid #f0f2f5; }
.gw-prop { display: flex; justify-content: space-between; gap: 16px; padding: 7px 0; border-bottom: 1px solid #f4f6f9; }
.gw-prop > span:first-child { color: #8b97a8; flex-shrink: 0; }
.gw-prop > span:last-child { overflow-wrap: anywhere; text-align: right; }

.gw-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 8px; flex-wrap: wrap; }
.gw-toolbar-right { display: flex; align-items: center; gap: 8px; }
.gw-hint { color: #9aa6b6; font-size: 11px; }
.gw-seg { display: flex; gap: 4px; flex-wrap: wrap; }
.gw-seg-btn { border: 0; background: #f5f7fb; color: #7f8da1; border-radius: 6px; padding: 4px 9px; cursor: pointer; font-size: 11px; }
.gw-seg-btn.active { background: #e8efff; color: #3064e7; font-weight: 600; }
.gw-seg-count { margin-left: 4px; opacity: .7; }

.gw-params { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
.gw-param { display: inline-flex; gap: 5px; background: #f7f9fd; border-radius: 5px; padding: 2px 7px; font-size: 10px; }
.gw-param-k { color: #9aa6b6; }
.gw-param-v { color: #3c4a5e; font-family: ui-monospace, monospace; }

.gw-msgs { display: flex; flex-direction: column; gap: 8px; }
.gw-msg { border: 1px solid #eef1f6; border-radius: 8px; overflow: hidden; }
.gw-msg-head { display: flex; align-items: center; gap: 7px; padding: 7px 10px; cursor: pointer; background: #fbfcfe; flex-wrap: wrap; }
.gw-msg-head:hover { background: #f6f9ff; }
.gw-msg-idx { color: #9aa6b6; }
.gw-role { font-size: 10px; font-weight: 700; border-radius: 4px; padding: 1px 6px; background: #f0f2f5; color: #7c8a9e; }
.gw-role.role-system { background: #eef1f6; color: #5c6b80; }
.gw-role.role-user { background: #e8f0ff; color: #3064e7; }
.gw-role.role-assistant { background: #e8f7f0; color: #159a74; }
.gw-role.role-tool { background: #fff2dc; color: #b07d2f; }
.gw-msg-tags { display: flex; gap: 4px; flex-wrap: wrap; }
.gw-tag { font-size: 10px; background: #f0f4fb; color: #5c6b80; border-radius: 4px; padding: 1px 5px; }
.gw-msg-chars { margin-left: auto; color: #a4b1c1; font-size: 10px; }
.gw-msg-toggle { color: #92a3ba; width: 12px; text-align: center; }
.gw-msg-preview { padding: 6px 12px 9px; color: #7c8a9e; font-size: 11px; overflow-wrap: anywhere; }
.gw-msg-body { padding: 8px 12px 10px; border-top: 1px solid #f0f2f5; display: flex; flex-direction: column; gap: 7px; }
.gw-block-type { font-size: 10px; color: #8b97a8; margin-bottom: 2px; }
.gw-pre { margin: 0; padding: 8px 10px; background: #1e2430; color: #d7dee9; border-radius: 6px; white-space: pre-wrap; overflow-wrap: anywhere; font-family: ui-monospace, monospace; font-size: 11px; line-height: 1.55; max-height: 420px; overflow: auto; }
.gw-pre.is-json { max-height: none; }
.gw-pre.is-err { background: #3a1f22; color: #ffd9d9; }
.gw-reasoning { background: #2a2433; color: #e5d8ff; }

.gw-calls { display: flex; flex-direction: column; gap: 6px; }
.gw-call { border: 1px solid #eef1f6; border-radius: 6px; padding: 6px 8px; }
.gw-call-name { font-family: ui-monospace, monospace; font-weight: 700; color: #3064e7; }
.gw-call-args { margin-top: 5px; background: #f5f7fb; color: #3c4a5e; }

.gw-section { margin-bottom: 14px; }
.gw-section-title { font-weight: 600; color: #5c6b80; margin-bottom: 6px; display: flex; align-items: center; gap: 6px; }
.gw-tool { border: 1px solid #eef1f6; border-radius: 6px; padding: 6px 9px; margin-bottom: 6px; cursor: pointer; }
.gw-tool:hover { background: #f8fafe; }
.gw-tool-head { display: flex; align-items: center; gap: 8px; }
.gw-tool-name { font-family: ui-monospace, monospace; font-weight: 600; color: #3064e7; flex-shrink: 0; }
.gw-tool-desc { color: #8b97a8; font-size: 11px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.gw-tool-toggle { margin-left: auto; color: #92a3ba; }
.gw-tool .gw-pre { margin-top: 6px; }

.gw-event { display: flex; align-items: center; gap: 7px; padding: 4px 6px; border-bottom: 1px solid #f4f6f9; cursor: pointer; flex-wrap: wrap; }
.gw-event:hover { background: #f8fafe; }
.gw-event-idx { color: #a4b1c1; width: 26px; flex-shrink: 0; }
.gw-event-type { font-family: ui-monospace, monospace; font-size: 10px; color: #3064e7; }
.gw-event-brief { color: #7c8a9e; font-size: 11px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; min-width: 0; }
.gw-event-raw { width: 100%; margin-top: 5px; }

.gw-err-head { display: flex; gap: 12px; align-items: center; padding: 12px; border-radius: 8px; background: #fdecec; margin-bottom: 12px; }
.gw-err-code { font-size: 26px; font-weight: 700; color: #d9534f; }
.gw-err-title { font-weight: 600; color: #a03a38; }
.gw-err-sub { color: #b06b69; font-size: 11px; margin-top: 2px; }
.gw-ok { padding: 24px; text-align: center; color: #159a74; background: #eefaf4; border-radius: 8px; }
.gw-tips { margin: 0; padding-left: 18px; color: #5c6b80; line-height: 1.8; }
.gw-tips li { margin-bottom: 2px; }

/* ── Messages Tab：气泡（对齐 TrajBlocks） ─────────────────────────────── */
.gw-bubbles { display: flex; flex-direction: column; gap: 5px; }

.gmb { border-radius: 6px; overflow: hidden; }
.gmb-head {
  display: flex; align-items: center; gap: 7px; padding: 5px 10px;
  font-size: 12px; min-height: 28px; cursor: pointer; user-select: none;
}
.gmb-head:hover { filter: brightness(0.97); }
.gmb-role-tag { font-weight: 700; flex-shrink: 0; }
.gmb-tool-name { font-family: ui-monospace, monospace; font-size: 11px; }
.gmb-type { font-size: 10px; color: #909399; }
.gmb-tool-id { font-family: ui-monospace, monospace; font-size: 10px; color: #a4b1c1; }
.gmb-of { font-size: 10px; color: #b0b8c4; }
.gmb-chars { margin-left: auto; font-size: 11px; color: #a4b1c1; font-variant-numeric: tabular-nums; }
.gmb-fold { color: #92a3ba; flex-shrink: 0; }
.gmb-body { padding: 4px 10px 8px; }
.gmb-preview {
  padding: 3px 10px 7px; color: #7c8a9e; font-size: 11px;
  overflow-wrap: anywhere; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.gmb-pre { max-height: 320px; overflow: auto; }

/* markdown 在气泡里和 TrajBlocks 一样压小尺度 */
.gmb-md { font-size: 12px; }
.gmb-md :deep(.markdown-body) { font-size: 12px; line-height: 1.6; }
.gmb-md :deep(p) { margin: 0 0 0.5em; }
.gmb-md :deep(ul), .gmb-md :deep(ol) { margin: 0 0 0.5em; padding-left: 1.4em; }
.gmb-md :deep(li) { margin: 0.1em 0; }
.gmb-md :deep(h1), .gmb-md :deep(h2), .gmb-md :deep(h3), .gmb-md :deep(h4) { margin: 0.7em 0 0.3em; }
.gmb-md :deep(h1) { font-size: 15px; }
.gmb-md :deep(h2) { font-size: 14px; border-bottom: 0; padding-bottom: 0; }
.gmb-md :deep(h3) { font-size: 13px; }
.gmb-md :deep(code) { font-size: 11px; }
.gmb-md :deep(pre) { margin: 0 0 0.5em; max-height: 320px; overflow: auto; }
.gmb-md :deep(pre code) { font-size: 11px; }
.gmb-md :deep(table) { font-size: 11px; }

.gmb-image-hint { padding: 4px 2px; color: #8b97a8; font-size: 12px; font-style: italic; }

/* 超多 block 时的「更多」入口 */
.gmb-more { display: flex; justify-content: center; padding: 4px 0; }

/* 角色配色（对齐 TrajBlocks.vue 的 .traj-* 色值） */
.gmb-system .gmb-head    { background: rgba(230,162,60,.10); }
.gmb-system .gmb-role-tag { color: #e6a23c; }
.gmb-user .gmb-head      { background: rgba(16,185,129,.10); }
.gmb-user .gmb-role-tag  { color: #10b981; }
.gmb-assistant .gmb-head { background: rgba(99,102,241,.10); }
.gmb-assistant .gmb-role-tag { color: #6366f1; }
.gmb-toolCall .gmb-head  { background: rgba(99,102,241,.06); }
.gmb-toolCall .gmb-role-tag  { color: #6366f1; }
.gmb-tool .gmb-head, .gmb-toolResult .gmb-head { background: #f5f7fa; }
.gmb-tool .gmb-role-tag, .gmb-toolResult .gmb-role-tag { color: #606266; }
.gmb-developer .gmb-head { background: rgba(230,162,60,.10); }
.gmb-developer .gmb-role-tag { color: #e6a23c; }

.gw-notice { padding: 12px; background: #fff8ea; color: #8a6a2f; border-radius: 6px; margin-bottom: 10px; font-size: 11px; line-height: 1.6; }
.gw-none { padding: 14px; color: #a4b1c1; text-align: center; }
.gw-empty { flex: 1; display: flex; align-items: center; justify-content: center; }
</style>

// 本地网关（llm_proxy_lite）交付物的纯解析工具。
//
// 网关在沙箱里把每次模型请求写成两处：
//   logs_proxy/traj/index.jsonl         —— 轻量索引：token、状态码、文件 offset
//   logs_proxy/traj/data/<YYYYMMDDHH>.jsonl —— 完整请求/响应（messages、tools、SSE chunks）
// 这里只做「文本 → 结构」的转换，不发请求、不依赖 Vue，便于在 node 里直接单测
// （platform/test/test_gateway_js.py 就是拿 node 跑的）。

export const GATEWAY_INDEX_REL = 'logs_proxy/traj/index.jsonl'

const GATEWAY_JSONL_RE = /^logs_proxy\/traj\/(?:index\.jsonl|data\/[^/]+\.jsonl)$/
const GATEWAY_DATA_RE = /^logs_proxy\/traj\/data\/([^/]+)\.jsonl$/

/** 是否属于「本地网关」分组的文件（索引、请求正文、网关日志、用量汇总）。 */
export function isGatewayEntry(rel) {
  const r = String(rel || '')
  if (!r) return false
  if (r === 'workdir/proxy.log') return true
  if (r === 'logs_proxy/proxy_summary.txt') return true
  return GATEWAY_JSONL_RE.test(r)
}

/** 是否是需要用请求查看器打开的网关 JSONL（proxy.log / summary 仍走文本预览）。 */
export function isGatewayJsonl(rel) {
  return GATEWAY_JSONL_RE.test(String(rel || ''))
}

export function isGatewayDataEntry(rel) {
  return GATEWAY_DATA_RE.test(String(rel || ''))
}

/** 分组列表里显示的业务名，而不是裸文件名。 */
export function fileLabelOf(rel) {
  const r = String(rel || '')
  if (r === GATEWAY_INDEX_REL) return '请求总览'
  if (r === 'workdir/proxy.log') return '网关运行日志'
  if (r === 'logs_proxy/proxy_summary.txt') return '用量汇总'
  const m = r.match(GATEWAY_DATA_RE)
  if (m) {
    const stamp = m[1]
    if (/^\d{10}$/.test(stamp)) {
      return `${stamp.slice(0, 4)}-${stamp.slice(4, 6)}-${stamp.slice(6, 8)} `
        + `${stamp.slice(8, 10)}:00 时段请求`
    }
    return `${stamp} 请求`
  }
  return r.includes('/') ? r.slice(r.lastIndexOf('/') + 1) : r
}

// ── JSONL 解析 ─────────────────────────────────────────────────────────────

export function parseGatewayJsonl(text, maxLines = 20000) {
  const src = String(text || '')
  if (!src.trim()) return { ok: false, rows: [], total: 0, bad: 0, truncated: false }
  const lines = src.split(/\r?\n/).filter(l => l.trim())
  const limit = Math.min(lines.length, maxLines)
  const rows = []
  let bad = 0
  for (let i = 0; i < limit; i += 1) {
    try {
      const v = JSON.parse(lines[i])
      if (v && typeof v === 'object') rows.push(v)
      else bad += 1
    } catch {
      bad += 1
    }
  }
  return { ok: rows.length > 0, rows, total: lines.length, bad, truncated: lines.length > maxLines }
}

// ── 时间 ───────────────────────────────────────────────────────────────────
// 网关的 ts 是本地时间 `YYYYMMDDHHmmssSSS`，不是 ISO，不能用 Date.parse。

export function parseGatewayTs(ts) {
  const s = String(ts || '')
  if (!/^\d{14}/.test(s)) return null
  const p = (a, b) => Number(s.slice(a, b))
  const ms = s.length >= 17 ? Number(s.slice(14, 17)) : 0
  return new Date(p(0, 4), p(4, 6) - 1, p(6, 8), p(8, 10), p(10, 12), p(12, 14), ms)
}

export function fmtGatewayTs(ts) {
  const d = parseGatewayTs(ts)
  if (!d || Number.isNaN(d.getTime())) return String(ts || '')
  const p = n => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} `
    + `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
    + `.${String(d.getMilliseconds()).padStart(3, '0')}`
}

export function fmtGap(ms) {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return '—'
  if (ms < 1000) return `${Math.round(ms)} ms`
  if (ms < 60000) return `${(ms / 1000).toFixed(1)} s`
  const m = Math.floor(ms / 60000)
  const s = Math.round((ms % 60000) / 1000)
  return `${m}m ${String(s).padStart(2, '0')}s`
}

// ── 脱敏 ───────────────────────────────────────────────────────────────────
// 网关落盘的是客户端原始 headers（含明文 Authorization）。查看器只做展示，
// 展示前必须打码；真正的服务端脱敏是另一件事。

const SECRET_HEADERS = new Set([
  'authorization', 'x-api-key', 'api-key', 'proxy-authorization',
  'cookie', 'set-cookie',
])

export function maskSecret(value) {
  const s = String(value == null ? '' : value)
  if (!s) return ''
  const m = s.match(/^(Bearer\s+)(.+)$/i)
  const prefix = m ? m[1] : ''
  const token = m ? m[2] : s
  if (token.length <= 10) return `${prefix}****`
  return `${prefix}${token.slice(0, 6)}…${token.slice(-4)}`
}

/** 递归复制并给鉴权类字段打码（只看键名，不改其它字段）。 */
export function maskSecrets(value) {
  if (Array.isArray(value)) return value.map(maskSecrets)
  if (!value || typeof value !== 'object') return value
  const out = {}
  for (const [k, v] of Object.entries(value)) {
    if (SECRET_HEADERS.has(k.toLowerCase())) out[k] = maskSecret(v)
    else out[k] = maskSecrets(v)
  }
  return out
}

// ── 请求/响应结构 ──────────────────────────────────────────────────────────

function isObj(v) {
  return v !== null && typeof v === 'object' && !Array.isArray(v)
}

function blockText(block) {
  if (typeof block === 'string') return block
  if (!isObj(block)) return block == null ? '' : String(block)
  if (typeof block.text === 'string') return block.text
  // 图片类 block 的 url 可能是超长 data URI，正文里只给一句说明。
  if (block.type === 'image_url' || block.type === 'image') {
    const url = block.image_url?.url || block.image_url || block.source?.data || ''
    return String(url).startsWith('data:') ? '[image data]' : String(url)
  }
  if (block.type === 'tool_result') {
    if (typeof block.content === 'string') return block.content
    return contentToText(block.content)
  }
  const keys = Object.keys(block)
  return keys.length ? JSON.stringify(block, null, 2) : ''
}

function contentToText(content) {
  if (typeof content === 'string') return content
  if (Array.isArray(content)) return content.map(blockText).filter(Boolean).join('\n')
  if (content == null) return ''
  return isObj(content) ? JSON.stringify(content, null, 2) : String(content)
}

/** 统一 content：字符串 / blocks 数组 → [{type, text}]。 */
export function normalizeBlocks(content) {
  if (typeof content === 'string') {
    return content ? [{ type: 'text', text: content }] : []
  }
  if (Array.isArray(content)) {
    return content.map(b => {
      if (typeof b === 'string') return { type: 'text', text: b }
      return {
        type: String(b?.type || 'block'),
        text: blockText(b),
        raw: b,
      }
    })
  }
  if (isObj(content)) return [{ type: String(content.type || 'block'), text: blockText(content), raw: content }]
  return []
}

export function normalizeToolCalls(toolCalls) {
  if (!Array.isArray(toolCalls)) return []
  return toolCalls.map((tc, i) => {
    const fn = tc?.function || {}
    const name = fn.name || tc?.name || 'unknown'
    let args = fn.arguments ?? tc?.arguments ?? ''
    if (args && typeof args === 'object') args = JSON.stringify(args, null, 2)
    return {
      idx: tc?.index ?? i,
      id: tc?.id || '',
      name,
      args: String(args || ''),
      type: tc?.type || 'function',
    }
  })
}

/** 逐条 message 展开，content 的 blocks 与 tool_calls 分开。 */
export function normalizeMessages(req) {
  const list = Array.isArray(req?.messages) ? req.messages : []
  return list.map((m, i) => {
    const blocks = normalizeBlocks(m?.content)
    const toolCalls = normalizeToolCalls(m?.tool_calls)
    const chars = blocks.reduce((n, b) => n + b.text.length, 0)
      + toolCalls.reduce((n, t) => n + t.args.length, 0)
    return {
      idx: i,
      role: String(m?.role || 'unknown'),
      name: m?.name || '',
      toolCallId: m?.tool_call_id || '',
      blocks,
      toolCalls,
      chars,
      hasBlocks: Array.isArray(m?.content),
    }
  })
}

function mergeToolCallDelta(acc, delta) {
  for (const d of delta || []) {
    const idx = d.index ?? acc.length
    if (!acc[idx]) acc[idx] = { id: '', name: '', args: '', type: 'function' }
    if (d.id) acc[idx].id = d.id
    if (d.function?.name) acc[idx].name += d.function.name
    if (d.function?.arguments) acc[idx].args += d.function.arguments
  }
}

/**
 * 把一次请求的 res 归一成「最终回复 + 工具调用 + 用量 + 错误」。
 * 兼容流式（res.chunks：SSE capture）与非流式（res.json）两种落盘。
 */
export function extractResponse(row) {
  const res = row?.res || {}
  const out = {
    text: '',
    reasoning: '',
    toolCalls: [],
    finishReason: '',
    usage: null,
    upstreamStatus: res.status_code ?? null,
    errorBody: '',
    events: Array.isArray(res.chunks) ? res.chunks : [],
    nonStream: false,
  }

  if (Array.isArray(res.chunks)) {
    const acc = []
    for (const c of res.chunks) {
      if (!isObj(c)) continue
      if (c.type === 'error_body') {
        out.errorBody = typeof c.body === 'string' ? c.body : JSON.stringify(c.body)
        continue
      }
      if (c.type && c.type !== 'openai_passthrough_sse_meta' && c.type !== 'anthropic_passthrough_sse_meta') {
        continue
      }
      if (c.type) {
        // meta chunk：上游真实状态与 headers
        if (c.status_code != null) out.upstreamStatus = c.status_code
        continue
      }
      const choice = Array.isArray(c.choices) ? c.choices[0] : null
      if (choice) {
        const delta = choice.delta || choice.message || {}
        if (typeof delta.content === 'string') out.text += delta.content
        if (typeof delta.reasoning_content === 'string') out.reasoning += delta.reasoning_content
        if (delta.tool_calls) mergeToolCallDelta(acc, delta.tool_calls)
        if (choice.finish_reason) out.finishReason = choice.finish_reason
      }
      if (c.usage) out.usage = c.usage
    }
    out.toolCalls = acc.filter(Boolean)
    return out
  }

  if (isObj(res.json)) {
    out.nonStream = true
    const j = res.json
    if (j.error) {
      out.errorBody = typeof j.error === 'string' ? j.error : JSON.stringify(j.error)
    }
    const choice = Array.isArray(j.choices) ? j.choices[0] : null
    if (choice) {
      const msg = choice.message || {}
      out.text = contentToText(msg.content)
      out.reasoning = String(msg.reasoning_content || '')
      out.toolCalls = normalizeToolCalls(msg.tool_calls)
      out.finishReason = choice.finish_reason || ''
    } else if (Array.isArray(j.content)) {
      // Anthropic 非流式：content 是 blocks 数组
      out.text = contentToText(j.content)
      out.finishReason = j.stop_reason || ''
    }
    if (j.usage) out.usage = j.usage
  }
  return out
}

// ── 合并索引与正文 ─────────────────────────────────────────────────────────

function usageTokens(usage) {
  if (!isObj(usage)) return { tokIn: 0, tokOut: 0, cached: 0 }
  const tokIn = Number(usage.prompt_tokens ?? usage.input_tokens ?? 0) || 0
  const tokOut = Number(usage.completion_tokens ?? usage.output_tokens ?? 0) || 0
  const cached = Number(usage.prompt_tokens_details?.cached_tokens
    ?? usage.cache_read_input_tokens
    ?? usage.prompt_cache_hit_tokens
    ?? 0) || 0
  return { tokIn, tokOut, cached }
}

function statusOf(idx, data) {
  const s = data?.res?.status_code ?? idx?.status_code
  return s == null ? null : Number(s)
}

function sessionIdOf(data) {
  const h = data?.headers || {}
  return h['session-id'] || h['x-session-id'] || h['Session-Id'] || ''
}

/**
 * sources: [{rel, text}] —— 该 task 下所有网关 JSONL（index + data 若干）。
 * 返回按时间排序的请求列表与顶部统计。
 */
export function buildGatewayModel(sources) {
  const indexRows = []
  const dataRows = []
  let bad = 0
  let truncatedFiles = 0
  for (const src of sources || []) {
    const rel = String(src?.rel || '')
    const parsed = parseGatewayJsonl(src?.text)
    if (parsed.truncated) truncatedFiles += 1
    bad += parsed.bad
    if (rel === GATEWAY_INDEX_REL) {
      for (const r of parsed.rows) indexRows.push({ ...r, __rel: rel })
    } else if (isGatewayDataEntry(rel)) {
      for (const r of parsed.rows) dataRows.push({ ...r, __rel: rel })
    }
  }

  const idxById = new Map()
  for (const r of indexRows) if (r.id) idxById.set(r.id, r)

  const merged = []
  const seen = new Set()
  for (const d of dataRows) {
    const idx = d.id ? idxById.get(d.id) || null : null
    if (d.id) seen.add(d.id)
    merged.push(makeRequest(idx, d))
  }
  // 只有索引、正文没随交付物上传的请求也要出现（否则列表会「少几条」而没有任何解释）
  for (const idx of indexRows) {
    if (idx.id && seen.has(idx.id)) continue
    merged.push(makeRequest(idx, null))
  }

  merged.sort((a, b) => (a.ts < b.ts ? -1 : a.ts > b.ts ? 1 : 0))
  let prev = null
  for (const r of merged) {
    const cur = parseGatewayTs(r.ts)
    r.gapMs = prev && cur ? cur.getTime() - prev.getTime() : null
    if (cur) prev = cur
  }

  const failed = merged.filter(r => !r.success).length
  const tokIn = merged.reduce((n, r) => n + r.tokIn, 0)
  const tokOut = merged.reduce((n, r) => n + r.tokOut, 0)
  const cached = merged.reduce((n, r) => n + r.cached, 0)
  return {
    requests: merged,
    stats: {
      total: merged.length,
      failed,
      success: merged.length - failed,
      tokIn,
      tokOut,
      cached,
      cacheHit: tokIn > 0 ? cached / tokIn : null,
      attempts: merged.reduce((n, r) => n + (r.attempts || 0), 0),
      bad,
      truncatedFiles,
      hasData: dataRows.length > 0,
    },
  }
}

function makeRequest(idx, data) {
  const usage = usageTokens(extractResponse(data).usage)
  const tokIn = Number(idx?.tok_in ?? 0) || usage.tokIn
  const tokOut = Number(idx?.tok_out ?? 0) || usage.tokOut
  const status = statusOf(idx, data)
  const success = idx?.success != null ? !!idx.success : (status != null && status < 400)
  const req = data?.req || {}
  return {
    id: data?.id || idx?.id || '',
    ts: data?.ts || idx?.ts || '',
    index: idx || null,
    data: data || null,
    file: data?.__rel || idx?.file || '',
    offset: idx?.offset ?? null,
    sandboxId: data?.sandbox_id || idx?.sandbox_id || '',
    provider: data?.provider || idx?.provider || '',
    protocol: data?.protocol || '',
    method: data?.method || 'POST',
    path: data?.path || '',
    model: req.model || idx?.model || '',
    stream: !!req.stream,
    status,
    success,
    tokIn,
    tokOut,
    cached: usage.cached,
    cacheHit: tokIn > 0 ? usage.cached / tokIn : null,
    attempts: Number(idx?.total_attempts ?? 1) || 1,
    streamStatus: idx?.stream_status || '',
    sessionId: sessionIdOf(data),
  }
}

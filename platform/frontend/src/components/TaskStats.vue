<template>
  <div class="ts-wrap">
    <!-- 标题行 -->
    <div class="ts-head">
      <div>
        <div class="ts-title">
          任务统计
          <span class="ts-sub">Agent 任务执行与轨迹产出统计看板</span>
        </div>
      </div>
      <div class="ts-updated">
        更新时间: {{ generatedAt || '—' }}
        <el-button :icon="Refresh" size="small" circle :loading="loading"
                   title="刷新" @click="load" />
      </div>
    </div>

    <!-- 筛选行 -->
    <div class="ts-filters">
      <el-radio-group v-model="quickDays" size="default" @change="onQuick">
        <el-radio-button :value="7">近 7 天</el-radio-button>
        <el-radio-button :value="14">近 14 天</el-radio-button>
        <el-radio-button :value="30">近 30 天</el-radio-button>
        <el-radio-button :value="0">自定义</el-radio-button>
      </el-radio-group>
      <el-date-picker
        v-model="dateRange" type="daterange" range-separator="~"
        start-placeholder="开始日期" end-placeholder="结束日期"
        value-format="YYYY-MM-DD" size="default" style="width:240px"
        :clearable="false" @change="onRangeChange" />
      <el-select v-model="filters.owner" placeholder="负责人" clearable filterable size="default" style="width:130px">
        <el-option label="全部" value="" />
        <el-option v-for="o in options.owners" :key="o" :label="o" :value="o" />
      </el-select>
      <el-select v-model="filters.harness" placeholder="Harness" clearable filterable size="default" style="width:130px">
        <el-option label="全部" value="" />
        <el-option v-for="h in options.harnesses" :key="h" :label="h" :value="h" />
      </el-select>
      <el-select v-model="filters.model" placeholder="模型" clearable filterable size="default" style="width:150px">
        <el-option label="全部" value="" />
        <el-option v-for="m in options.models" :key="m" :label="m" :value="m" />
      </el-select>
      <el-select v-model="filters.batch" placeholder="任务批次" disabled size="default" style="width:130px">
        <el-option label="全部（待接入）" value="" />
      </el-select>
      <el-button type="primary" @click="load">查询</el-button>
      <el-button @click="resetFilters">重置</el-button>
    </div>

    <!-- 单日提示 -->
    <el-alert v-if="isHour" type="info" :closable="false" show-icon class="ts-alert">
      当前仅选择 1 天数据，趋势图已切换为单日分布视图。
    </el-alert>

    <!-- KPI 行 -->
    <div class="ts-kpi-row" :class="{ 'kpi-8': isHour }">
      <div class="ts-kpi">
        <div class="ts-kpi-label">任务总数</div>
        <div class="ts-kpi-value">{{ fmtNum(s.tasks) }}</div>
        <div class="ts-kpi-sub">{{ isHour ? '当日执行的任务总量' : '区间内发起的任务总量' }}</div>
      </div>
      <div class="ts-kpi">
        <div class="ts-kpi-label">成功任务</div>
        <div class="ts-kpi-value">
          {{ fmtNum(s.ok) }}
          <span class="ts-badge ok">{{ fmtPct(s.ok_rate) }}</span>
        </div>
        <div class="ts-kpi-sub">成功率 = 成功任务 / 任务总数</div>
      </div>
      <div v-if="isHour" class="ts-kpi">
        <div class="ts-kpi-label">成功率</div>
        <div class="ts-kpi-value">{{ fmtPct(s.ok_rate) }}</div>
        <div class="ts-kpi-sub" :class="deltaClass">
          较昨日 {{ deltaText }}
        </div>
      </div>
      <div class="ts-kpi">
        <div class="ts-kpi-label">有效口径成功率</div>
        <div class="ts-kpi-value">{{ fmtPct(s.eff_rate) }}</div>
        <div class="ts-kpi-sub">剔除快速失败 {{ fmtNum(s.fastfail) }} 条后</div>
      </div>
      <div class="ts-kpi">
        <div class="ts-kpi-label">快速失败</div>
        <div class="ts-kpi-value">
          {{ fmtNum(s.fastfail) }}
          <span class="ts-badge warn">{{ fmtPct(s.fastfail_pct) }}</span>
        </div>
        <div class="ts-kpi-sub">占任务总数的 {{ fmtPct(s.fastfail_pct) }}</div>
      </div>
      <div class="ts-kpi">
        <div class="ts-kpi-label">L2+L3 高质量轨迹</div>
        <div class="ts-kpi-value">{{ fmtNum(s.high) }}</div>
        <div class="ts-kpi-sub">已分级轨迹总数 (L2+L3)</div>
      </div>
      <div class="ts-kpi">
        <div class="ts-kpi-label">L3 完全完成</div>
        <div class="ts-kpi-value">
          {{ fmtNum(s.l3) }}
          <span class="ts-badge info">{{ fmtPct(pctOf(s.l3, s.tasks)) }}</span>
        </div>
        <div class="ts-kpi-sub">占任务总数的 {{ fmtPct(pctOf(s.l3, s.tasks)) }}</div>
      </div>
      <div v-if="isHour" class="ts-kpi">
        <div class="ts-kpi-label">活跃负责人</div>
        <div class="ts-kpi-value">{{ s.active_owners || 0 }}</div>
        <div class="ts-kpi-sub">当日有任务执行的负责人</div>
      </div>
    </div>

    <!-- ============ 多日视图 ============ -->
    <template v-if="!isHour">
      <el-row :gutter="16">
        <el-col :xs="24" :lg="8">
          <div class="glass-card panel">
            <div class="panel-head">
              <span class="panel-title">每日任务执行趋势</span>
              <span class="panel-hint">共 {{ daily.length }} 天</span>
            </div>
            <EChart :option="dailyCountOption" height="280px" />
          </div>
        </el-col>
        <el-col :xs="24" :lg="8">
          <div class="glass-card panel">
            <div class="panel-head">
              <span class="panel-title">每日成功率</span>
              <span class="panel-hint"></span>
            </div>
            <EChart :option="dailyRateOption" height="280px" />
          </div>
        </el-col>
        <el-col :xs="24" :lg="8">
          <div class="glass-card panel">
            <div class="panel-head">
              <span class="panel-title">每日轨迹产出</span>
              <span class="panel-hint"></span>
            </div>
            <EChart :option="dailyOutputOption" height="280px" />
          </div>
        </el-col>
      </el-row>

      <el-row :gutter="16">
        <el-col :xs="24" :lg="16">
          <div class="glass-card panel">
            <div class="panel-head">
              <span class="panel-title">每日产出明细</span>
              <el-button size="small" @click="exportDaily">导出</el-button>
            </div>
            <el-table :data="pagedDaily" size="small" max-height="420" show-summary :summary-method="dailySummary" @sort-change="onDailySort">
              <el-table-column prop="date" label="日期" width="110" fixed />
              <el-table-column prop="tasks" label="任务数" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.tasks) }}</template>
              </el-table-column>
              <el-table-column prop="ok" label="成功数" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.ok) }}</template>
              </el-table-column>
              <el-table-column prop="ok_rate" label="成功率" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtPct(row.ok_rate) }}</template>
              </el-table-column>
              <el-table-column prop="eff_rate" label="有效成功率" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtPct(row.eff_rate) }}</template>
              </el-table-column>
              <el-table-column prop="fastfail" label="快速失败" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.fastfail) }}</template>
              </el-table-column>
              <el-table-column prop="high" label="L2+L3" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.high) }}</template>
              </el-table-column>
              <el-table-column prop="l3" label="L3" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.l3) }}</template>
              </el-table-column>
            </el-table>
            <div class="ts-pager">
              <el-pagination layout="total, prev, pager, next" :total="daily.length"
                :page-size="PAGE_SIZE" v-model:current-page="dailyPage" small />
            </div>
          </div>
        </el-col>
        <el-col :xs="24" :lg="8">
          <div class="glass-card panel">
            <div class="panel-head">
              <span class="panel-title">人员任务统计</span>
              <el-button size="small" @click="exportOwners">导出</el-button>
            </div>
            <el-table :data="pagedOwners" size="small" max-height="420" show-summary :summary-method="ownersSummary" @sort-change="onOwnersSort">
              <el-table-column prop="owner" label="负责人" min-width="80" fixed />
              <el-table-column prop="tasks" label="任务数" width="52" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.tasks) }}</template>
              </el-table-column>
              <el-table-column prop="ok" label="成功数" width="52" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.ok) }}</template>
              </el-table-column>
              <el-table-column prop="ok_rate" label="成功率" width="52" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtPct(row.ok_rate) }}</template>
              </el-table-column>
              <el-table-column prop="high" label="L2+L3" width="56" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.high) }}</template>
              </el-table-column>
              <el-table-column prop="l3" label="L3" width="44" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.l3) }}</template>
              </el-table-column>
            </el-table>
            <div class="ts-pager">
              <el-pagination layout="total, prev, pager, next" :total="owners.length"
                :page-size="PAGE_SIZE" v-model:current-page="ownersPage" small />
            </div>
          </div>
        </el-col>
      </el-row>
    </template>

    <!-- ============ 单日视图 ============ -->
    <template v-else>
      <el-row :gutter="16">
        <el-col :xs="24" :lg="8">
          <div class="glass-card panel">
            <div class="panel-head">
              <span class="panel-title">当日任务小时分布</span>
            </div>
            <EChart :option="hourCountOption" height="280px" />
          </div>
        </el-col>
        <el-col :xs="24" :lg="8">
          <div class="glass-card panel">
            <div class="panel-head">
              <span class="panel-title">当日轨迹产出</span>
            </div>
            <EChart :option="hourOutputOption" height="280px" />
          </div>
        </el-col>
        <el-col :xs="24" :lg="8">
          <div class="glass-card panel">
            <div class="panel-head">
              <span class="panel-title">负责人贡献排行</span>
              <el-select v-model="ownerRankBy" size="small" style="width:100px">
                <el-option label="按任务数" value="tasks" />
                <el-option label="按 L2+L3" value="high" />
                <el-option label="按 L3" value="l3" />
              </el-select>
            </div>
            <EChart :option="ownerRankOption" height="280px" />
          </div>
        </el-col>
      </el-row>

      <el-row :gutter="16">
        <el-col :xs="24" :lg="7">
          <div class="glass-card panel">
            <div class="panel-head">
              <span class="panel-title">失败原因分布</span>
            </div>
            <div class="ts-fail-wrap">
              <EChart :option="failurePieOption" height="240px" class="ts-fail-pie" />
              <div class="ts-fail-list">
                <div class="ts-fail-row ts-fail-head">
                  <span>失败原因</span><span>数量</span><span>占失败任务</span>
                </div>
                <div v-for="f in failuresTop" :key="f.code" class="ts-fail-row">
                  <span class="ts-fail-name" :title="f.desc">
                    <i class="ts-dot" :style="{ background: f.color }"></i>{{ f.code }}
                  </span>
                  <span>{{ fmtNum(f.count) }}</span>
                  <span>{{ fmtPct(f.pct) }}</span>
                </div>
              </div>
            </div>
          </div>
        </el-col>
        <el-col :xs="24" :lg="10">
          <div class="glass-card panel">
            <div class="panel-head">
              <span class="panel-title">当日任务明细</span>
              <el-button size="small" @click="exportSegments">导出</el-button>
            </div>
            <el-table :data="pagedSegments" size="small" max-height="300" show-summary :summary-method="segmentsSummary" @sort-change="onSegSort">
              <el-table-column prop="label" label="时间段" width="100" fixed />
              <el-table-column prop="tasks" label="任务数" width="68" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.tasks) }}</template>
              </el-table-column>
              <el-table-column prop="ok" label="成功数" width="68" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.ok) }}</template>
              </el-table-column>
              <el-table-column prop="ok_rate" label="成功率" width="68" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtPct(row.ok_rate) }}</template>
              </el-table-column>
              <el-table-column prop="fastfail" label="快速失败" width="76" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.fastfail) }}</template>
              </el-table-column>
              <el-table-column prop="high" label="L2+L3" width="64" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.high) }}</template>
              </el-table-column>
              <el-table-column prop="l3" label="L3" width="56" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.l3) }}</template>
              </el-table-column>
            </el-table>
            <div class="ts-pager">
              <el-pagination layout="total, prev, pager, next" :total="segments.length"
                :page-size="PAGE_SIZE" v-model:current-page="segPage" small />
            </div>
          </div>
        </el-col>
        <el-col :xs="24" :lg="7">
          <div class="glass-card panel">
            <div class="panel-head">
              <span class="panel-title">负责人任务统计</span>
              <el-button size="small" @click="exportOwners">导出</el-button>
            </div>
            <el-table :data="pagedOwners" size="small" max-height="300" show-summary :summary-method="ownersSummary" @sort-change="onOwnersSort">
              <el-table-column prop="owner" label="负责人" min-width="80" fixed />
              <el-table-column prop="tasks" label="任务数" width="52" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.tasks) }}</template>
              </el-table-column>
              <el-table-column prop="ok" label="成功数" width="52" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.ok) }}</template>
              </el-table-column>
              <el-table-column prop="ok_rate" label="成功率" width="52" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtPct(row.ok_rate) }}</template>
              </el-table-column>
              <el-table-column prop="high" label="L2+L3" width="56" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.high) }}</template>
              </el-table-column>
              <el-table-column prop="l3" label="L3" width="44" align="right" sortable="custom">
                <template #default="{ row }">{{ fmtNum(row.l3) }}</template>
              </el-table-column>
            </el-table>
            <div class="ts-pager">
              <el-pagination layout="total, prev, pager, next" :total="owners.length"
                :page-size="PAGE_SIZE" v-model:current-page="ownersPage" small />
            </div>
          </div>
        </el-col>
      </el-row>
    </template>

    <div class="ts-foot">
      口径：成功 = <code>task_records.status='任务成功'</code>；快速失败 = 执行前失败
      （沙箱创建/网关启动/下载/配置）+ 零工具调用失败；有效口径成功率 = 成功 ÷ (任务数 − 快速失败)。
      已排除任务数 &lt; 10 的调试实例；按任务完成时间 <code>finished_at</code> 分桶。
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { Refresh } from '@element-plus/icons-vue'
import api from '../api'
import EChart from './EChart.vue'

const loading = ref(false)
const quickDays = ref(14)
const dateRange = ref([])
const data = ref({ start: '', end: '', granularity: 'day', daily: [], hourly: [], summary: {}, failures: [], owners: [] })
const generatedAt = ref('')
const options = ref({ owners: [], harnesses: [], models: [] })
const filters = ref({ owner: '', harness: '', model: '', batch: '' })
const ownerRankBy = ref('tasks')

// ---------- 表格分页（每页 10 条）与排序 ----------
// 合计行用 el-table 的 show-summary 固定显示（不参与分页），
// 排序在完整数据上做（sortable="custom"），否则只能排当前页。
const PAGE_SIZE = 10
const dailyPage = ref(1)
const ownersPage = ref(1)
const segPage = ref(1)
const dailySort = ref({ prop: null, order: null })
const ownersSort = ref({ prop: null, order: null })
const segSort = ref({ prop: null, order: null })

const isHour = computed(() => data.value.granularity === 'hour')
const s = computed(() => data.value.summary || {})
const daily = computed(() => data.value.daily || [])
const hourly = computed(() => data.value.hourly || [])
const failures = computed(() => data.value.failures || [])
const owners = computed(() => data.value.owners || [])

function fmtNum(v) {
  if (v === null || v === undefined) return '—'
  return Number(v).toLocaleString('en-US')
}
function fmtPct(v) {
  if (v === null || v === undefined) return '—'
  return `${Number(v).toFixed(1)}%`
}
function pctOf(a, b) {
  if (!b) return null
  return (100 * a) / b
}

function toYmd(d) {
  const p = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}
function applyQuick(days) {
  const end = new Date()
  const start = new Date()
  start.setDate(end.getDate() - (days - 1))
  dateRange.value = [toYmd(start), toYmd(end)]
}
function onQuick(days) {
  if (days === 0) return              // 「自定义」= 不改日期，用户自己选
  applyQuick(days)
  load()
}
function onRangeChange() {
  if (!dateRange.value || dateRange.value.length !== 2) return
  const end = new Date(dateRange.value[1])
  const start = new Date(dateRange.value[0])
  const days = Math.round((end - start) / 86400000) + 1
  quickDays.value = [7, 14, 30].includes(days) ? days : 0
  load()
}
function resetFilters() {
  filters.value = { owner: '', harness: '', model: '', batch: '' }
  quickDays.value = 14
  applyQuick(14)
  load()
}

async function load() {
  if (!dateRange.value || dateRange.value.length !== 2) return
  loading.value = true
  try {
    const [start, end] = dateRange.value
    const params = { start, end }
    if (filters.value.owner) params.owner = filters.value.owner
    if (filters.value.harness) params.harness = filters.value.harness
    if (filters.value.model) params.model = filters.value.model
    const d = await api.get('/stats/tasks', { params })
    data.value = d
    generatedAt.value = (d.generated_at || '').replace('T', ' ')
    dailyPage.value = 1
    ownersPage.value = 1
    segPage.value = 1
  } finally {
    loading.value = false
  }
}

// ---------- 较昨日 ----------
const deltaText = computed(() => {
  const d = s.value.ok_rate_delta
  if (d === null || d === undefined) return '—'
  const sign = d > 0 ? '+' : ''
  return `${sign}${Number(d).toFixed(1)}pct ${d > 0 ? '▲' : (d < 0 ? '▼' : '')}`
})
const deltaClass = computed(() => {
  const d = s.value.ok_rate_delta
  if (d === null || d === undefined || d === 0) return ''
  return d > 0 ? 'delta-up' : 'delta-down'
})

// ---------- 多日视图：排序 + 分页 ----------
function sortRows(rows, sort) {
  if (!sort || !sort.prop || !sort.order) return rows
  const dir = sort.order === 'ascending' ? 1 : -1
  return [...rows].sort((a, b) => {
    const x = a[sort.prop], y = b[sort.prop]
    if (x == null && y == null) return 0
    if (x == null) return 1
    if (y == null) return -1
    if (typeof x === 'number' && typeof y === 'number') return (x - y) * dir
    return String(x).localeCompare(String(y)) * dir
  })
}
const pagedDaily = computed(() => sortRows(daily.value, dailySort.value)
  .slice((dailyPage.value - 1) * PAGE_SIZE, dailyPage.value * PAGE_SIZE))
const pagedOwners = computed(() => sortRows(owners.value, ownersSort.value)
  .slice((ownersPage.value - 1) * PAGE_SIZE, ownersPage.value * PAGE_SIZE))
const pagedSegments = computed(() => sortRows(segments.value, segSort.value)
  .slice((segPage.value - 1) * PAGE_SIZE, segPage.value * PAGE_SIZE))
function onDailySort({ prop, order }) { dailySort.value = { prop, order }; dailyPage.value = 1 }
function onOwnersSort({ prop, order }) { ownersSort.value = { prop, order }; ownersPage.value = 1 }
function onSegSort({ prop, order }) { segSort.value = { prop, order }; segPage.value = 1 }

// ---------- 合计行（show-summary）：取后端区间汇总，不随分页变化 ----------
function summaryRow(columns, firstLabel, map) {
  return columns.map((col, i) => (i === 0 ? firstLabel : (map[col.property] ?? '')))
}
function dailySummary({ columns }) {
  const t = s.value
  return summaryRow(columns, '合计', {
    tasks: fmtNum(t.tasks), ok: fmtNum(t.ok), ok_rate: fmtPct(t.ok_rate),
    eff_rate: fmtPct(t.eff_rate), fastfail: fmtNum(t.fastfail),
    high: fmtNum(t.high), l3: fmtNum(t.l3),
  })
}
function ownersSummary({ columns }) {
  const t = s.value
  return summaryRow(columns, '合计', {
    tasks: fmtNum(t.tasks), ok: fmtNum(t.ok), ok_rate: fmtPct(t.ok_rate),
    high: fmtNum(t.high), l3: fmtNum(t.l3),
  })
}
function segmentsSummary({ columns }) {
  const t = s.value
  return summaryRow(columns, '合计', {
    tasks: fmtNum(t.tasks), ok: fmtNum(t.ok), ok_rate: fmtPct(t.ok_rate),
    fastfail: fmtNum(t.fastfail), high: fmtNum(t.high), l3: fmtNum(t.l3),
  })
}

// ---------- 单日视图：3 小时时间段聚合 ----------
const segments = computed(() => {
  const segs = []
  for (let i = 0; i < 8; i++) {
    const start = i * 3
    const h = hourly.value.slice(start, start + 3)
    const sum = (k) => h.reduce((a, x) => a + (x[k] || 0), 0)
    const tasks = sum('tasks'), ok = sum('ok'), fastfail = sum('fastfail')
    segs.push({
      label: `${String(start).padStart(2, '0')}:00~${String(start + 3).padStart(2, '0')}:00`,
      tasks, ok, ok_rate: tasks ? (100 * ok / tasks) : null,
      fastfail, high: sum('high'), l3: sum('l3'),
    })
  }
  return segs
})

// ---------- 失败原因分布 ----------
const FAIL_COLORS = ['#2a78d6', '#eb6834', '#1baf7a', '#eda100', '#e87ba4', '#8b5cf6']
const failuresTop = computed(() => {
  const rows = failures.value.slice(0, 6).map((f, i) => ({
    ...f,
    label: f.code + (f.desc ? ` ${f.desc}` : ''),
    color: FAIL_COLORS[i % FAIL_COLORS.length],
  }))
  return rows
})
const failurePieOption = computed(() => ({
  tooltip: {
    trigger: 'item',
    formatter: (p) => `${p.name}<br/>${fmtNum(p.value)} 条（${p.percent}%）`,
  },
  series: [{
    type: 'pie', radius: ['55%', '78%'], center: ['50%', '50%'],
    avoidLabelOverlap: true,
    label: { show: false },
    data: failuresTop.value.map(f => ({
      name: f.label, value: f.count, itemStyle: { color: f.color },
    })),
  }],
  graphic: {
    type: 'text', left: 'center', top: 'center',
    style: {
      text: `${fmtNum(s.value.tasks - s.value.ok)}\n失败任务数`,
      textAlign: 'center', fill: '#64748b', fontSize: 13, lineHeight: 20,
    },
  },
}))

// ---------- 负责人贡献排行 ----------
const ownerRankOption = computed(() => {
  const key = ownerRankBy.value
  const rows = [...owners.value].sort((a, b) => (b[key] || 0) - (a[key] || 0)).slice(0, 6)
  const names = rows.map(r => r.owner)
  const vals = rows.map(r => r[key] || 0)
  const total = vals.reduce((a, b) => a + b, 0) || 1
  return {
    grid: { left: 8, right: 60, top: 8, bottom: 8, containLabel: true },
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    xAxis: { type: 'value', show: false },
    yAxis: {
      type: 'category', inverse: true, data: names,
      axisLabel: { color: '#64748b', fontSize: 12 }, axisLine: { show: false }, axisTick: { show: false },
    },
    series: [{
      type: 'bar', data: vals, barWidth: 14,
      itemStyle: { color: '#2a78d6', borderRadius: [0, 4, 4, 0] },
      label: {
        show: true, position: 'right', color: '#64748b', fontSize: 11,
        formatter: (p) => `${fmtNum(p.value)} (${(100 * p.value / total).toFixed(1)}%)`,
      },
    }],
  }
})

// ---------- 图表 ----------
const AXIS = { axisLabel: { color: '#94a3b8', fontSize: 11 }, axisLine: { lineStyle: { color: '#e5e7eb' } } }
const SPLIT = { splitLine: { lineStyle: { color: '#eef2f7' } } }
const dates = computed(() => daily.value.map(d => d.date.slice(5)))

const dailyCountOption = computed(() => ({
  grid: { left: 8, right: 16, top: 36, bottom: 8, containLabel: true },
  tooltip: { trigger: 'axis' },
  legend: { top: 0, icon: 'circle', itemWidth: 8, itemHeight: 8, textStyle: { fontSize: 12 } },
  xAxis: { type: 'category', data: dates.value, ...AXIS },
  yAxis: { type: 'value', ...SPLIT, axisLabel: { color: '#94a3b8', fontSize: 11 } },
  series: [
    {
      name: '成功', type: 'bar', stack: 'tasks', barMaxWidth: 24,
      data: daily.value.map(d => d.ok),
      itemStyle: { color: '#10b981' },
    },
    {
      name: '异常', type: 'bar', stack: 'tasks', barMaxWidth: 24,
      data: daily.value.map(d => Math.max(0, d.tasks - d.ok)),
      itemStyle: { color: '#ef4444' },
    },
  ],
}))

const dailyRateOption = computed(() => ({
  grid: { left: 8, right: 16, top: 36, bottom: 8, containLabel: true },
  tooltip: {
    trigger: 'axis',
    formatter: (ps) => {
      const head = `<b>${ps[0].axisValue}</b>`
      const body = ps.map(p => `${p.marker}${p.seriesName}：${p.value == null ? '—' : p.value + '%'}`).join('<br/>')
      return `${head}<br/>${body}`
    },
  },
  legend: { top: 0, icon: 'circle', itemWidth: 8, itemHeight: 8, textStyle: { fontSize: 12 } },
  xAxis: { type: 'category', data: dates.value, ...AXIS },
  yAxis: { type: 'value', max: 100, ...SPLIT, axisLabel: { color: '#94a3b8', fontSize: 11, formatter: '{value}%' } },
  series: [
    {
      name: '全量成功率', type: 'line', smooth: true, connectNulls: false,
      data: daily.value.map(d => d.ok_rate),
      itemStyle: { color: '#2a78d6' }, lineStyle: { width: 2 },
    },
    {
      name: '有效口径成功率', type: 'line', smooth: true, connectNulls: false,
      data: daily.value.map(d => d.eff_rate),
      itemStyle: { color: '#eb6834' }, lineStyle: { width: 2 },
    },
  ],
}))

const dailyOutputOption = computed(() => ({
  grid: { left: 8, right: 16, top: 36, bottom: 8, containLabel: true },
  tooltip: { trigger: 'axis' },
  legend: { top: 0, icon: 'circle', itemWidth: 8, itemHeight: 8, textStyle: { fontSize: 12 } },
  xAxis: { type: 'category', data: dates.value, ...AXIS },
  yAxis: { type: 'value', ...SPLIT, axisLabel: { color: '#94a3b8', fontSize: 11 } },
  series: [
    {
      name: 'L3 完全完成', type: 'bar', stack: 'out', barMaxWidth: 24,
      data: daily.value.map(d => d.l3),
      itemStyle: { color: '#1c5cab' },
    },
    {
      name: 'L2 高质量', type: 'bar', stack: 'out', barMaxWidth: 24,
      data: daily.value.map(d => Math.max(0, d.high - d.l3)),
      itemStyle: { color: '#86b6ef' },
    },
  ],
}))

// ---------- 单日图表 ----------
const hourLabels = computed(() => hourly.value.map(h => h.label))

const hourCountOption = computed(() => ({
  grid: { left: 8, right: 16, top: 36, bottom: 8, containLabel: true },
  tooltip: { trigger: 'axis' },
  legend: { top: 0, icon: 'circle', itemWidth: 8, itemHeight: 8, textStyle: { fontSize: 12 } },
  xAxis: { type: 'category', data: hourLabels.value, ...AXIS },
  yAxis: { type: 'value', ...SPLIT, axisLabel: { color: '#94a3b8', fontSize: 11 } },
  series: [
    {
      name: '成功', type: 'bar', stack: 'h', barMaxWidth: 18,
      data: hourly.value.map(h => h.ok),
      itemStyle: { color: '#10b981' },
    },
    {
      name: '失败', type: 'bar', stack: 'h', barMaxWidth: 18,
      data: hourly.value.map(h => Math.max(0, h.tasks - h.ok)),
      itemStyle: { color: '#ef4444' },
    },
  ],
}))

const hourOutputOption = computed(() => ({
  grid: { left: 8, right: 16, top: 36, bottom: 8, containLabel: true },
  tooltip: { trigger: 'axis' },
  legend: { top: 0, icon: 'circle', itemWidth: 8, itemHeight: 8, textStyle: { fontSize: 12 } },
  xAxis: { type: 'category', data: hourLabels.value, ...AXIS },
  yAxis: { type: 'value', ...SPLIT, axisLabel: { color: '#94a3b8', fontSize: 11 } },
  series: [
    {
      name: 'L2+L3', type: 'bar', stack: 'h', barMaxWidth: 18,
      data: hourly.value.map(h => h.high),
      itemStyle: { color: '#2a78d6' },
    },
    {
      name: 'L3', type: 'bar', stack: 'h', barMaxWidth: 18,
      data: hourly.value.map(h => h.l3),
      itemStyle: { color: '#1c5cab' },
    },
  ],
}))

// ---------- 导出 ----------
function downloadCsv(name, head, rows) {
  const esc = (v) => {
    const x = v === null || v === undefined ? '' : String(v)
    return /[",\n]/.test(x) ? `"${x.replace(/"/g, '""')}"` : x
  }
  const lines = [head.map(esc).join(',')].concat(rows.map(r => r.map(esc).join(',')))
  const blob = new Blob(['\ufeff' + lines.join('\n')], { type: 'text/csv;charset=utf-8' })
  const a = document.createElement('a')
  a.href = URL.createObjectURL(blob)
  a.download = name
  a.click()
}
function exportDaily() {
  const t = s.value
  const rows = daily.value.map(r => [r.date, r.tasks, r.ok, r.ok_rate, r.eff_rate, r.fastfail, r.high, r.l3])
  rows.push(['合计', t.tasks, t.ok, t.ok_rate, t.eff_rate, t.fastfail, t.high, t.l3])
  downloadCsv(`每日产出明细_${data.value.start}_${data.value.end}.csv`,
    ['日期', '任务数', '成功数', '成功率', '有效成功率', '快速失败', 'L2+L3', 'L3'], rows)
}
function exportOwners() {
  const t = s.value
  const rows = owners.value.map(r => [r.owner, r.tasks, r.ok, r.ok_rate, r.high, r.l3])
  rows.push(['合计', t.tasks, t.ok, t.ok_rate, t.high, t.l3])
  downloadCsv(`负责人任务统计_${data.value.start}_${data.value.end}.csv`,
    ['负责人', '任务数', '成功数', '成功率', 'L2+L3', 'L3'], rows)
}
function exportSegments() {
  const t = s.value
  const rows = segments.value.map(r => [r.label, r.tasks, r.ok, r.ok_rate, r.fastfail, r.high, r.l3])
  rows.push(['合计', t.tasks, t.ok, t.ok_rate, t.fastfail, t.high, t.l3])
  downloadCsv(`当日任务明细_${data.value.start}.csv`,
    ['时间段', '任务数', '成功数', '成功率', '快速失败', 'L2+L3', 'L3'], rows)
}

async function loadOptions() {
  try {
    options.value = await api.get('/stats/tasks/options')
  } catch (e) { /* 选项拉不到不影响主表 */ }
}

onMounted(() => {
  applyQuick(quickDays.value)
  loadOptions()
  load()
})
</script>

<style scoped>
.ts-wrap { display: flex; flex-direction: column; gap: 14px; }
.ts-head { display: flex; justify-content: space-between; align-items: flex-end; }
.ts-title { font-size: 20px; font-weight: 700; color: var(--text-primary, #303133); }
.ts-sub { font-size: 13px; font-weight: 400; color: var(--text-muted, #909399); margin-left: 10px; }
.ts-updated { font-size: 12px; color: var(--text-muted, #909399); display: flex; align-items: center; gap: 8px; }
.ts-filters { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.ts-alert { margin: 0; }

.ts-kpi-row { display: grid; grid-template-columns: repeat(6, 1fr); gap: 12px; }
.ts-kpi-row.kpi-8 { grid-template-columns: repeat(8, 1fr); }
@media (max-width: 1500px) { .ts-kpi-row, .ts-kpi-row.kpi-8 { grid-template-columns: repeat(4, 1fr); } }
@media (max-width: 900px) { .ts-kpi-row, .ts-kpi-row.kpi-8 { grid-template-columns: repeat(2, 1fr); } }
.ts-kpi {
  background: var(--bg-card, #fff);
  border: 1px solid var(--el-border-color-lighter, #ebeef5);
  border-radius: 10px; padding: 14px 16px; min-width: 0;
}
.ts-kpi-label { font-size: 12px; color: #8f9aab; }
.ts-kpi-value {
  font-size: 22px; font-weight: 700; font-variant-numeric: tabular-nums;
  margin: 4px 0 2px; color: var(--text-primary, #303133);
  display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
}
.ts-kpi-sub { font-size: 11px; color: #a0acbb; }
.ts-badge {
  font-size: 11px; font-weight: 600; border-radius: 6px; padding: 1px 6px;
}
.ts-badge.ok { background: #e8f7ee; color: #16a34a; }
.ts-badge.warn { background: #fdecec; color: #dc2626; }
.ts-badge.info { background: #fff5e0; color: #d68e1b; }
.delta-up { color: #16a34a; }
.delta-down { color: #dc2626; }

.panel { padding: 16px; }
.panel-head {
  display: flex; justify-content: space-between; align-items: center;
  margin-bottom: 10px; gap: 8px; flex-wrap: wrap;
}
.panel-title { font-size: 15px; font-weight: 600; color: var(--text-primary, #303133); }
.panel-hint { font-size: 12px; color: var(--text-muted, #909399); }

.ts-fail-wrap { display: flex; align-items: center; gap: 6px; }
.ts-fail-pie { flex: 0 0 42%; min-width: 0; }
.ts-fail-list { font-size: 12px; color: #64748b; }
.ts-fail-row { display: grid; grid-template-columns: 1fr 46px 58px; padding: 3px 0; gap: 4px; font-size: 11px; }
.ts-fail-head { color: #94a3b8; border-bottom: 1px solid #eef2f7; }
.ts-fail-name { display: inline-flex; align-items: center; gap: 6px; overflow: hidden;
  text-overflow: ellipsis; white-space: nowrap; }
.ts-dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; flex: none; }

:deep(.el-table .cell) { padding-left: 4px; padding-right: 4px; }
.ts-pager { display: flex; justify-content: flex-end; margin-top: 10px; }
.ts-foot { font-size: 12px; color: var(--text-muted, #909399); line-height: 1.7; }
.ts-foot code { background: #f1f5f9; padding: 0 4px; border-radius: 3px; font-size: 11px; }
</style>

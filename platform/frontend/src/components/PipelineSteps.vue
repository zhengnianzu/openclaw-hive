<template>
  <div class="glass-card" style="padding:20px">
    <div class="ps-head">
      <div>
        <span class="ps-title">按步骤统计</span>
        <span v-if="data.template" class="muted small" style="margin-left:8px">模板：{{ data.template }}</span>
      </div>
      <el-button size="small" :loading="loading" @click="load">刷新</el-button>
    </div>

    <el-table v-if="(data.config || []).length" :data="data.config" border size="small" style="margin-bottom:16px">
      <el-table-column label="步骤" min-width="120">
        <template #default="{ row, $index }"><span class="mono">{{ $index + 1 }}. {{ row.id }}</span></template>
      </el-table-column>
      <el-table-column prop="type" label="类型" width="90" />
      <el-table-column label="代码仓" min-width="180">
        <template #default="{ row }">
          <span v-if="row.code_repo">{{ row.code_repo }}</span>
          <span v-else class="muted">平台默认 tar</span>
          <span v-if="row.same_as" class="muted small">（与 {{ row.same_as }} 共用）</span>
        </template>
      </el-table-column>
      <el-table-column label="入口" min-width="150">
        <template #default="{ row }"><span class="mono">{{ row.type === 'restore' ? '—' : (row.main_python_file || 'harness_automation.py') }}</span></template>
      </el-table-column>
      <el-table-column label="input 版本" width="110" align="center">
        <template #default="{ row }">
          <el-tag v-if="row.input_version" size="small" effect="plain">v{{ row.input_version }}</el-tag>
          <span v-else class="muted">—</span>
        </template>
      </el-table-column>
      <el-table-column label="沙箱" width="70" align="center">
        <template #default="{ row }">{{ row.sandbox === 'new' ? '新建' : '复用' }}</template>
      </el-table-column>
    </el-table>

    <div v-if="!loading && !rows.length" class="muted">还没有步骤记录（样本跑完第一步后出现）</div>

    <template v-else>
      <!-- 漏斗：每步通过数相对第一步样本数的比例 -->
      <div class="ps-funnel">
        <div v-for="(r, i) in rows" :key="r.step_id" class="ps-funnel-row">
          <span class="ps-step mono">{{ i + 1 }}. {{ r.step_id }}</span>
          <div class="ps-bar-track">
            <div class="ps-bar" :style="{ width: barWidth(r) }" />
          </div>
          <span class="ps-num">{{ r.pass }} / {{ baseTotal }}</span>
        </div>
      </div>

      <el-table :data="rows" border size="small" style="margin-top:16px">
        <el-table-column prop="step_id" label="步骤" min-width="120" />
        <el-table-column prop="total" label="样本" width="80" align="center" />
        <el-table-column label="通过" width="80" align="center">
          <template #default="{ row }"><span class="ok">{{ row.pass }}</span></template>
        </el-table-column>
        <el-table-column label="不合格" width="80" align="center">
          <template #default="{ row }"><span :class="{ warn: row.reject }">{{ row.reject }}</span></template>
        </el-table-column>
        <el-table-column label="失败" width="80" align="center">
          <template #default="{ row }"><span :class="{ bad: row.error }">{{ row.error }}</span></template>
        </el-table-column>
        <el-table-column prop="skipped" label="跳过" width="80" align="center" />
        <el-table-column label="通过率" width="90" align="center">
          <template #default="{ row }">{{ (row.pass_rate * 100).toFixed(1) }}%</template>
        </el-table-column>
        <el-table-column label="平均耗时" width="100" align="center">
          <template #default="{ row }">{{ row.avg_elapsed == null ? '—' : `${row.avg_elapsed}s` }}</template>
        </el-table-column>
        <el-table-column label="错误码" min-width="160">
          <template #default="{ row }">
            <el-tag v-for="(n, code) in row.error_codes" :key="code" size="small" type="danger" effect="plain"
              style="margin-right:4px">{{ code }} × {{ n }}</el-tag>
            <span v-if="!Object.keys(row.error_codes || {}).length" class="muted">—</span>
          </template>
        </el-table-column>
      </el-table>
      <div class="muted small" style="margin-top:8px">
        数据来自实例输出目录的 steps.jsonl，每个样本每步取最新一条。不合格 = 步骤判 reject；跳过 = 前序步骤未通过
      </div>
    </template>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import api from '../api'

const props = defineProps({ instanceId: { type: String, required: true } })

const data = ref({ enabled: false, steps: [], config: [] })
const loading = ref(false)
const rows = computed(() => (data.value.steps || []).filter(r => r.total > 0))
const baseTotal = computed(() => rows.value[0]?.total || 0)

function barWidth(r) {
  if (!baseTotal.value) return '0%'
  return `${Math.round((r.pass / baseTotal.value) * 100)}%`
}

async function load() {
  loading.value = true
  try {
    data.value = await api.get(`/instances/${props.instanceId}/steps`)
  } catch {
    data.value = { enabled: false, steps: [], config: [] }
  } finally {
    loading.value = false
  }
}

onMounted(load)
defineExpose({ load })
</script>

<style scoped>
.ps-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; }
.ps-title { font-weight: 600; font-size: 15px; color: var(--text-primary); }
.ps-funnel { display: flex; flex-direction: column; gap: 8px; }
.ps-funnel-row { display: grid; grid-template-columns: 160px 1fr 90px; align-items: center; gap: 12px; }
.ps-bar-track { height: 14px; background: var(--el-fill-color-light); border-radius: 7px; overflow: hidden; }
.ps-bar { height: 100%; background: var(--el-color-primary); border-radius: 7px; transition: width .3s; }
.ps-num { font-variant-numeric: tabular-nums; text-align: right; font-size: 13px; }
.ps-step { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mono { font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace); font-size: 12px; }
.muted { color: #999; }
.small { font-size: 12px; }
.ok { color: var(--el-color-success); }
.warn { color: var(--el-color-warning); }
.bad { color: var(--el-color-danger); }
</style>

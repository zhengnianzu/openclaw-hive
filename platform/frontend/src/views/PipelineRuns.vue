<template>
  <div>
    <div class="header-row">
      <h2>流水线任务</h2>
      <div class="header-actions">
        <el-button @click="load" :loading="loading">刷新</el-button>
        <el-button v-if="authStore.isOperator" type="primary" @click="$router.push('/create?mode=pipeline')">
          <el-icon><Plus /></el-icon> 新建流水线任务
        </el-button>
      </div>
    </div>

    <div class="filter-bar">
      <el-input v-model="keyword" placeholder="搜索名称 / 模板 / 创建者" clearable style="width:260px">
        <template #prefix><el-icon><Search /></el-icon></template>
      </el-input>
      <el-select v-model="statusFilter" placeholder="状态" clearable style="width:120px">
        <el-option v-for="(v, k) in RUN_STATUS" :key="k" :label="v.label" :value="k" />
      </el-select>
    </div>

    <div class="glass-card" style="padding:0;overflow:hidden">
      <el-table :data="filtered" v-loading="loading && !runs.length" stripe border style="width:100%" @row-dblclick="open">
        <el-table-column prop="id" label="#" width="70" align="center" />
        <el-table-column label="名称" min-width="180" show-overflow-tooltip>
          <template #default="{ row }"><span class="link" @click="open(row)">{{ row.name }}</span></template>
        </el-table-column>
        <el-table-column prop="template_name" label="模板" min-width="140" show-overflow-tooltip />
        <el-table-column label="阶段（通过 / 样本）" min-width="320">
          <template #default="{ row }">
            <span class="muted small">样本 {{ row.dataset_total || 0 }}</span>
            <span v-for="(s, i) in row.stages" :key="i" class="stage-chain">
              <span class="arrow">→</span>
              <el-tag size="small" :type="stageStatus(s.status).type" effect="plain"
                :class="{ cur: i === row.current_stage && ['running', 'pending'].includes(row.status) }">
                {{ s.head }} {{ s.instance_id ? `${s.passed}/${s.total}` : '—' }}
              </el-tag>
            </span>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="100" align="center">
          <template #default="{ row }">
            <el-tooltip :disabled="!row.error" :content="row.error" placement="top">
              <el-tag size="small" :type="runStatus(row.status).type">{{ runStatus(row.status).label }}</el-tag>
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column prop="created_by" label="创建者" width="100" />
        <el-table-column label="创建时间" width="170">
          <template #default="{ row }">{{ (row.created_at || '').replace('T', ' ').slice(0, 19) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="200" align="center" fixed="right">
          <template #default="{ row }">
            <el-button size="small" @click="open(row)">详情</el-button>
            <template v-if="authStore.isOperator">
              <el-button v-if="canResume(row)" size="small" type="primary" plain @click="resume(row)">续跑</el-button>
              <el-button v-if="canStop(row)" size="small" type="danger" plain @click="stop(row)">停止</el-button>
            </template>
          </template>
        </el-table-column>
      </el-table>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import api from '../api'
import { useAuthStore } from '../stores/auth'
import { RUN_STATUS, canResume, canStop, runStatus, stageStatus } from '../utils/pipelineRun'

const router = useRouter()
const authStore = useAuthStore()
const runs = ref([])
const loading = ref(false)
const keyword = ref('')
const statusFilter = ref('')
let timer = null

const filtered = computed(() => {
  const q = keyword.value.trim().toLowerCase()
  return runs.value.filter(r =>
    (!statusFilter.value || r.status === statusFilter.value)
    && (!q || [r.name, r.template_name, r.created_by].some(x => (x || '').toLowerCase().includes(q))))
})

async function load() {
  loading.value = true
  try { runs.value = await api.get('/pipeline-runs') } finally { loading.value = false }
}
const open = (row) => router.push(`/pipeline-runs/${row.id}`)

async function resume(row) {
  try {
    await ElMessageBox.confirm(`续跑流水线任务「${row.name}」？已全部通过的阶段会跳过。`, '续跑', { type: 'info' })
  } catch { return }
  await api.post(`/pipeline-runs/${row.id}/resume`)
  ElMessage.success('已续跑')
  load()
}
async function stop(row) {
  try {
    await ElMessageBox.confirm(`停止流水线任务「${row.name}」？当前阶段的实例会被停止。`, '停止', { type: 'warning' })
  } catch { return }
  await api.post(`/pipeline-runs/${row.id}/stop`)
  ElMessage.success('已停止')
  load()
}

onMounted(() => {
  load()
  timer = setInterval(() => { if (!document.hidden) load() }, 15000)
})
onUnmounted(() => clearInterval(timer))
</script>

<style scoped>
.header-row { display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; }
.header-actions { display: flex; gap: 8px; }
.filter-bar { display: flex; gap: 8px; margin-bottom: 12px; }
.stage-chain { margin-left: 4px; }
.stage-chain .arrow { color: #bbb; margin-right: 4px; }
.cur { font-weight: 600; }
.link { color: var(--el-color-primary); cursor: pointer; }
.muted { color: #999; }
.small { font-size: 12px; }
</style>

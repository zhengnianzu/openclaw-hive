<template>
  <div v-loading="loading && !run">
    <div class="prd-breadcrumb">
      <span class="link" @click="router.push('/pipeline-runs')">流水线任务</span>
      <span class="sep">&gt;</span>
      <span>{{ run?.name || route.params.id }}</span>
    </div>
    <template v-if="run">
      <div class="prd-header">
        <div>
          <h2 class="prd-title">
            #{{ run.id }} {{ run.name }}
            <el-tag :type="runStatus(run.status).type">{{ runStatus(run.status).label }}</el-tag>
          </h2>
          <div class="muted small">
            模板 {{ run.template_name }} · 创建者 {{ run.created_by }} · {{ fmt(run.created_at) }}
            <template v-if="run.updated_at"> · 更新 {{ fmt(run.updated_at) }}</template>
          </div>
        </div>
        <div class="prd-actions">
          <el-button @click="load" :loading="loading">刷新</el-button>
          <template v-if="authStore.isOperator">
            <el-tooltip content="从第一个还有未通过样本的阶段重启；已全部通过的阶段、样本内已通过的步骤都会跳过" placement="bottom">
              <el-button v-if="canResume(run)" type="primary" @click="resume">续跑</el-button>
            </el-tooltip>
            <el-button v-if="canStop(run)" type="danger" plain @click="stop">停止</el-button>
            <el-button @click="copy">复制</el-button>
          </template>
        </div>
      </div>

      <el-alert v-if="run.error && !['running', 'pending'].includes(run.status)" type="error" :closable="false"
        show-icon :title="run.error" style="margin-bottom:12px" />

      <!-- 节点图：每个阶段一个框 -->
      <div class="glass-card prd-flow-card">
        <div class="prd-flow">
          <div class="prd-io">
            <div class="prd-io-title">输入样本</div>
            <div class="prd-big">{{ run.dataset_total || 0 }}</div>
            <div class="muted small mono">{{ run.params?.base?.user_config_dir || '' }}</div>
          </div>
          <template v-for="(s, k) in run.stages" :key="k">
            <span class="prd-arrow">→</span>
            <div class="prd-stage" :class="{ cur: k === run.current_stage && ['running', 'pending'].includes(run.status) }">
              <div class="prd-stage-head">
                <span>阶段 {{ k + 1 }} · {{ s.head }}</span>
                <el-tag size="small" :type="stageStatus(s.status).type" effect="light">{{ stageStatus(s.status).label }}</el-tag>
              </div>
              <div class="mono small">{{ s.step_ids.join(' → ') }}</div>
              <div class="muted small">
                {{ s.harness_type || '—' }}<template v-if="stageReq(k).model_id"> · {{ stageReq(k).model_id }}</template>
              </div>
              <div class="prd-counts">
                <span>通过 <b class="ok">{{ s.passed }}</b></span>
                <span>失败 <b class="bad">{{ s.failed }}</b></span>
                <span>样本 <b>{{ s.total }}</b></span>
              </div>
              <div class="muted small mono prd-path">结果：{{ s.traj_save_path }}</div>
              <div v-if="s.imports.length" class="muted small">导入：{{ s.imports.join('、') }}</div>
              <div v-if="s.error_summary && s.status === 'failed'" class="bad small">{{ s.error_summary }}</div>
              <div class="prd-stage-foot">
                <span v-if="s.instance_id" class="link small" @click="router.push(`/instance/${s.instance_id}`)">
                  查看实例 #{{ s.instance_seq || s.instance_id }}
                </span>
                <span v-else class="muted small">上一阶段结束后创建</span>
              </div>
            </div>
          </template>
        </div>
      </div>

      <!-- 跨阶段漏斗 -->
      <div class="glass-card prd-funnel">
        <div class="prd-section-title">样本漏斗</div>
        <div v-for="row in funnel" :key="row.label" class="prd-funnel-row">
          <span class="prd-funnel-label">{{ row.label }}</span>
          <div class="prd-funnel-bar"><div :style="{ width: row.pct + '%' }" /></div>
          <span class="prd-funnel-num">{{ row.n }}<span class="muted small"> · {{ row.pct }}%</span></span>
        </div>
      </div>

      <!-- 各阶段参数（已脱敏） -->
      <div class="glass-card">
        <div class="prd-section-title">各阶段参数（Key 已打码）</div>
        <el-table :data="run.stages" size="small" border>
          <el-table-column label="阶段" width="120">
            <template #default="{ row, $index }">{{ $index + 1 }}. {{ row.head }}</template>
          </el-table-column>
          <el-table-column label="Harness" width="120">
            <template #default="{ $index }">{{ stageReq($index).harness_type || '—' }}</template>
          </el-table-column>
          <el-table-column label="模型" min-width="160" show-overflow-tooltip>
            <template #default="{ $index }">{{ stageReq($index).model_id || '—' }}</template>
          </el-table-column>
          <el-table-column label="Key" width="130">
            <template #default="{ $index }"><span class="mono">{{ stageReq($index).model_api_key || '—' }}</span></template>
          </el-table-column>
          <el-table-column label="镜像" min-width="200" show-overflow-tooltip>
            <template #default="{ $index }">{{ stageReq($index).image_name || '缺省' }}</template>
          </el-table-column>
          <el-table-column label="代码仓" width="90" align="center">
            <template #default="{ $index }">{{ stageReq($index).code_repo_id ? `#${stageReq($index).code_repo_id}` : '默认' }}</template>
          </el-table-column>
        </el-table>
      </div>
    </template>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import api from '../api'
import { useAuthStore } from '../stores/auth'
import { canResume, canStop, runStatus, stageStatus } from '../utils/pipelineRun'

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()
const run = ref(null)
const loading = ref(false)
let timer = null

const fmt = (t) => (t || '').replace('T', ' ').slice(0, 19)
const stageReq = (k) => run.value?.params?.stages?.[k]?.request || {}

const funnel = computed(() => {
  if (!run.value) return []
  const total = run.value.dataset_total || 0
  const pct = (n) => (total ? Math.round((n / total) * 1000) / 10 : 0)
  const rows = [{ label: '输入样本', n: total, pct: total ? 100 : 0 }]
  run.value.stages.forEach((s, k) => {
    rows.push({ label: `阶段 ${k + 1} ${s.head} 通过`, n: s.passed, pct: pct(s.passed) })
  })
  return rows
})

async function load() {
  loading.value = true
  try { run.value = await api.get(`/pipeline-runs/${route.params.id}`) } finally { loading.value = false }
}
async function resume() {
  try {
    await ElMessageBox.confirm('续跑这个流水线任务？已全部通过的阶段会跳过。', '续跑', { type: 'info' })
  } catch { return }
  run.value = await api.post(`/pipeline-runs/${run.value.id}/resume`)
  ElMessage.success('已续跑')
  load()
}
async function stop() {
  try {
    await ElMessageBox.confirm('停止这个流水线任务？当前阶段的实例会被停止。', '停止', { type: 'warning' })
  } catch { return }
  await api.post(`/pipeline-runs/${run.value.id}/stop`)
  ElMessage.success('已停止')
  load()
}
function copy() {
  // 复制只带模板；数据集、Key 等在新建页重新确认（读接口里的 Key 已打码，不能直接带过去）
  router.push(`/create?mode=pipeline&pipeline_template=${run.value.template_id}`)
}

onMounted(() => {
  load()
  timer = setInterval(() => { if (!document.hidden) load() }, 10000)
})
onUnmounted(() => clearInterval(timer))
</script>

<style scoped>
.prd-breadcrumb { font-size: 13px; color: #888; margin-bottom: 8px; }
.prd-breadcrumb .sep { margin: 0 6px; }
.prd-header { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 12px; }
.prd-title { margin: 0 0 4px; display: flex; align-items: center; gap: 8px; }
.prd-actions { display: flex; gap: 8px; }
.glass-card { margin-bottom: 12px; }
.prd-flow { display: flex; flex-wrap: wrap; gap: 10px; align-items: stretch; }
.prd-io { border: 1px dashed var(--el-border-color); border-radius: 8px; padding: 10px 14px; min-width: 120px; align-self: center; }
.prd-io-title { font-size: 13px; color: #666; }
.prd-big { font-size: 22px; font-weight: 600; }
.prd-arrow { align-self: center; color: #bbb; font-size: 18px; }
.prd-stage {
  border: 1px solid var(--el-border-color); border-radius: 8px; padding: 10px 12px; min-width: 220px; max-width: 320px;
  display: flex; flex-direction: column; gap: 4px;
}
.prd-stage.cur { border-color: var(--el-color-primary); box-shadow: 0 0 0 2px var(--el-color-primary-light-8); }
.prd-stage-head { display: flex; justify-content: space-between; align-items: center; font-weight: 600; font-size: 14px; gap: 8px; }
.prd-counts { display: flex; gap: 12px; font-size: 13px; }
.prd-path { word-break: break-all; }
.prd-stage-foot { margin-top: auto; padding-top: 4px; }
.prd-section-title { font-weight: 600; margin-bottom: 8px; }
.prd-funnel-row { display: flex; align-items: center; gap: 10px; margin: 6px 0; }
.prd-funnel-label { width: 200px; font-size: 13px; }
.prd-funnel-bar { flex: 1; height: 10px; background: var(--el-fill-color-light); border-radius: 5px; overflow: hidden; }
.prd-funnel-bar > div { height: 100%; background: var(--el-color-primary); }
.prd-funnel-num { width: 110px; text-align: right; font-size: 13px; }
.ok { color: var(--el-color-success); }
.bad { color: var(--el-color-danger); }
.link { color: var(--el-color-primary); cursor: pointer; }
.muted { color: #999; }
.small { font-size: 12px; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
</style>

<template>
  <div>
    <div class="header-row">
      <h2>配置模板管理</h2>
      <div style="display:flex;gap:8px;align-items:center">
        <el-radio-group v-model="filterMine" size="small" @change="loadTemplates">
          <el-radio-button :value="false">全部</el-radio-button>
          <el-radio-button :value="true">我创建的</el-radio-button>
        </el-radio-group>
        <el-radio-group v-model="filterKind" size="small" @change="loadTemplates">
          <el-radio-button value="">全部类型</el-radio-button>
          <el-radio-button value="agent">智能体</el-radio-button>
          <el-radio-button value="operator">算子</el-radio-button>
        </el-radio-group>
        <el-button type="primary" @click="openCreateDialog()">
          <el-icon><Plus /></el-icon> 新建模板
        </el-button>
      </div>
    </div>
    <div class="tip">配置模板是共享的：所有人都能查看和选用，创建者和管理员可以修改。模板里不保存任何 Key，Key 在启动任务时按节点填写。</div>

    <div class="glass-card" style="padding:0;overflow:hidden">
      <el-table :data="templates" v-loading="loading" stripe style="width:100%" border>
        <el-table-column prop="name" label="模板名称" min-width="160" />
        <el-table-column label="类型" width="110">
          <template #default="{row}">
            <el-tag v-if="row.kind === 'operator'" type="warning" size="small">算子 · {{ row.params.step_type || 'reformat' }}</el-tag>
            <el-tag v-else size="small">智能体</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="Harness" width="120">
          <template #default="{row}">
            <el-tag v-if="row.kind !== 'operator'" :style="harnessStore.tagStyle(row.harness_type)" size="small">{{ harnessStore.label(row.harness_type) }}</el-tag>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column label="摘要" min-width="260" show-overflow-tooltip>
          <template #default="{row}">{{ summary(row) }}</template>
        </el-table-column>
        <el-table-column prop="owner" label="创建者" width="110" />
        <el-table-column label="默认" width="70" align="center">
          <template #default="{row}">
            <el-tag v-if="row.is_default && row.owner === me" type="success" size="small">默认</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="更新时间" width="150">
          <template #default="{row}">{{ String(row.updated_at || '').replace('T', ' ').slice(0, 16) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="300" fixed="right">
          <template #default="{row}">
            <div style="display:flex;align-items:center;gap:4px">
              <el-button size="small" @click="openEditDialog(row)">{{ row.can_edit ? '编辑' : '查看' }}</el-button>
              <el-button size="small" @click="copyTemplate(row)">复制</el-button>
              <el-button size="small" type="success" v-if="row.kind !== 'operator' && row.owner === me && !row.is_default" @click="setDefault(row)">设默认</el-button>
              <el-button size="small" type="danger" v-if="row.can_edit" @click="deleteTemplate(row)">删除</el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <el-dialog v-model="dialogVisible" :title="dialogTitle" width="760px" destroy-on-close>
      <el-form label-width="130px" :disabled="readonly">
        <el-form-item label="模板名称" required>
          <el-input v-model="name" placeholder="例如：claude-code rollout" />
        </el-form-item>
        <el-form-item label="模板类型">
          <el-radio-group v-model="kind" :disabled="readonly || isEditing" @change="onKindChange">
            <el-radio value="agent">智能体模板（rollout 节点）</el-radio>
            <el-radio value="operator">算子模板（reformat 等）</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item v-if="kind === 'operator'" label="步骤类型">
          <el-select v-model="params.step_type" :disabled="readonly || isEditing" style="width:220px">
            <el-option v-for="t in operatorTypes" :key="t.type" :label="`${t.label}（${t.type}）`" :value="t.type" />
          </el-select>
        </el-form-item>
      </el-form>
      <div v-if="readonly" class="tip">这是 {{ editingOwner }} 创建的模板，只能查看。可以点「复制为我的模板」后修改。</div>
      <ParamTabs :key="formKey" :params="params" :mode="kind" :step-type="params.step_type || 'reformat'" :readonly="readonly" />
      <template #footer>
        <el-button @click="dialogVisible = false">{{ readonly ? '关闭' : '取消' }}</el-button>
        <el-button v-if="readonly" type="primary" @click="copyFromDialog">复制为我的模板</el-button>
        <el-button v-else type="primary" :loading="saving" @click="saveTemplate">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Plus } from '@element-plus/icons-vue'
import api from '../api'
import { useHarnessStore } from '../stores/harness'
import ParamTabs from '../components/ParamTabs.vue'

const harnessStore = useHarnessStore()
const me = localStorage.getItem('username') || ''
const templates = ref([])
const loading = ref(false)
const filterMine = ref(false)
const filterKind = ref('')
const stepTypes = ref([])
const operatorTypes = computed(() => stepTypes.value.filter(t => (t.sandbox?.allowed || []).includes('reuse') && !t.harness_start))

const dialogVisible = ref(false)
const isEditing = ref(false)
const readonly = ref(false)
const saving = ref(false)
const name = ref('')
const kind = ref('agent')
const editingOwner = ref('')
const formKey = ref(0)
let editingId = null
let copyFrom = null   // 复制：源模板 id，后端按它把打码的 invite_code 换回原文
const params = ref({})

const dialogTitle = computed(() => (readonly.value ? '查看模板' : isEditing.value ? '编辑模板' : '新建模板'))

function summary(row) {
  const p = row.params || {}
  const parts = []
  if (row.kind === 'operator') {
    const rules = Object.entries(p.rules || {}).map(([k, v]) => `${k}=${Array.isArray(v) ? v.join('+') : v}`)
    if (rules.length) parts.push(`规则 ${rules.join(' ')}`)
    if (p.code_repo_id) parts.push(`代码仓 #${p.code_repo_id}${p.input_version ? ' v' + p.input_version : ''}`)
    if (p.main_python_file) parts.push(`入口 ${p.main_python_file}`)
    if (p.timeout) parts.push(`超时 ${p.timeout}s`)
    if (p.on_reject) parts.push(`reject→${p.on_reject}`)
  } else {
    if (p.model_id) parts.push(p.model_id)
    if (p.model_base_url) parts.push(p.model_base_url)
    if (p.image_name) parts.push(`镜像 ${p.image_name.split('/').pop()}`)
    if (p.code_repo_id) parts.push(`代码仓 #${p.code_repo_id}${p.input_version ? ' v' + p.input_version : ''}`)
    if ((p.agents || []).length) parts.push(`${p.agents.length} 个用户模拟`)
  }
  return parts.join(' · ') || '（全部用缺省值）'
}

async function loadTemplates() {
  loading.value = true
  try {
    templates.value = await api.get('/config-templates', { params: { mine: filterMine.value, kind: filterKind.value } })
  } finally {
    loading.value = false
  }
}

function resetForm({ id = null, n = '', k = 'agent', p = {}, edit = false, ro = false, owner = '', from = null } = {}) {
  editingId = id
  copyFrom = from
  name.value = n
  kind.value = k
  isEditing.value = edit
  readonly.value = ro
  editingOwner.value = owner
  params.value = JSON.parse(JSON.stringify(p))
  if (k === 'operator' && !params.value.step_type) params.value.step_type = 'reformat'
  formKey.value += 1
  dialogVisible.value = true
}

function onKindChange() {
  // 两类模板字段不同，切换时清空
  params.value = kind.value === 'operator' ? { step_type: 'reformat' } : {}
  formKey.value += 1
}

function openCreateDialog() {
  resetForm({ n: '', k: filterKind.value || 'agent' })
}
function openEditDialog(row) {
  resetForm({ id: row.id, n: row.name, k: row.kind, p: row.params, edit: true, ro: !row.can_edit, owner: row.owner })
}
function copyTemplate(row) {
  resetForm({ n: `${row.name}-副本`, k: row.kind, p: row.params, from: row.id })
}
function copyFromDialog() {
  resetForm({ n: `${name.value}-副本`, k: kind.value, p: params.value, from: editingId })
}

async function saveTemplate() {
  if (!name.value.trim()) {
    ElMessage.warning('请输入模板名称')
    return
  }
  saving.value = true
  try {
    const payload = { name: name.value.trim(), params: JSON.parse(JSON.stringify(params.value)) }
    if (isEditing.value) {
      await api.put(`/config-templates/${editingId}`, payload)
      ElMessage.success('模板已更新')
    } else {
      await api.post('/config-templates', { ...payload, kind: kind.value, copy_from: copyFrom })
      ElMessage.success('模板已创建')
    }
    dialogVisible.value = false
    loadTemplates()
  } finally {
    saving.value = false
  }
}

async function setDefault(row) {
  await api.put(`/config-templates/${row.id}/set-default`)
  ElMessage.success('已设为默认模板（新建任务页自动带入）')
  loadTemplates()
}

async function deleteTemplate(row) {
  await ElMessageBox.confirm(`确认删除模板「${row.name}」？引用它的流水线节点会失效。`, '提示', { type: 'warning' })
  await api.delete(`/config-templates/${row.id}`)
  ElMessage.success('已删除')
  loadTemplates()
}

onMounted(() => {
  harnessStore.load()
  loadTemplates()
  api.get('/pipeline-templates/step-types').then(r => { stepTypes.value = r }).catch(() => {})
})
</script>

<style scoped>
.header-row { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }
h2 { color: var(--text-primary); font-size: 24px; font-weight: 700; }
.tip { font-size: 12px; color: #999; margin: 0 0 12px; }
.muted { color: #bbb; }
</style>

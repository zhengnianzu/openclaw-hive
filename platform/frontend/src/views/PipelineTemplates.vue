<template>
  <div>
    <div class="header-row">
      <h2>流水线管理</h2>
      <div class="header-actions">
        <el-button text @click="$router.push('/wiki/pipeline_steps')">接口说明</el-button>
        <el-button v-if="authStore.isOperator" type="primary" @click="$router.push('/pipeline-templates/new')">
          <el-icon><Plus /></el-icon> 新建流水线
        </el-button>
      </div>
    </div>

    <div class="filter-bar">
      <el-input v-model="keyword" placeholder="搜索名称 / 描述" clearable style="width:240px">
        <template #prefix><el-icon><Search /></el-icon></template>
      </el-input>
      <el-select v-model="statusFilter" placeholder="状态" clearable style="width:120px">
        <el-option label="已发布" value="published" />
        <el-option label="草稿" value="draft" />
      </el-select>
    </div>

    <div class="glass-card" style="padding:0;overflow:hidden">
      <el-table :data="filtered" v-loading="loading" stripe border style="width:100%" @row-dblclick="open">
        <el-table-column prop="id" label="序号" width="80" align="center" />
        <el-table-column label="名称" min-width="180" show-overflow-tooltip>
          <template #default="{ row }">
            <span class="link" @click="open(row)">{{ row.name }}</span>
          </template>
        </el-table-column>
        <el-table-column label="流程" min-width="300">
          <template #default="{ row }">
            <span v-for="(s, i) in row.steps" :key="s.id" class="step-chain">
              <span v-if="i" class="arrow">→</span>
              <el-tag size="small" :type="s.type === 'rollout' ? 'primary' : 'success'" effect="plain">{{ s.id }}</el-tag>
              <span class="muted small">{{ s.sandbox === 'new' ? '新建沙箱' : '复用' }}</span>
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="description" label="描述" min-width="200" show-overflow-tooltip />
        <el-table-column label="状态" width="90" align="center">
          <template #default="{ row }">
            <el-tag :type="row.enabled ? 'success' : 'warning'" size="small">{{ row.enabled ? '已发布' : '草稿' }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="created_by" label="创建者" width="100" />
        <el-table-column label="最近修改" width="170">
          <template #default="{ row }">{{ row.updated_at || row.created_at }}</template>
        </el-table-column>
        <el-table-column label="操作" width="280" align="center" fixed="right">
          <template #default="{ row }">
            <div class="op-cell">
              <el-button size="small" @click="open(row)">{{ authStore.isOperator ? '编辑' : '查看' }}</el-button>
              <template v-if="authStore.isOperator">
                <el-button v-if="row.enabled" size="small" type="primary" plain
                  @click="$router.push(`/create?mode=pipeline&pipeline_template=${row.id}`)">启动</el-button>
                <el-button size="small" @click="toggle(row)">{{ row.enabled ? '下线' : '发布' }}</el-button>
                <el-button size="small" type="danger" plain @click="remove(row)">删除</el-button>
              </template>
            </div>
          </template>
        </el-table-column>
      </el-table>
    </div>
    <div class="muted small" style="margin-top:10px">
      只有「已发布」的流水线会出现在新建任务页的下拉里；下线或删除不影响已经创建的实例（实例保存了展开后的快照）。
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Plus, Search } from '@element-plus/icons-vue'
import api from '../api'
import { useAuthStore } from '../stores/auth'

const router = useRouter()
const authStore = useAuthStore()
const templates = ref([])
const loading = ref(false)
const keyword = ref('')
const statusFilter = ref('')

const filtered = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  return templates.value.filter(t => {
    if (statusFilter.value === 'published' && !t.enabled) return false
    if (statusFilter.value === 'draft' && t.enabled) return false
    if (!kw) return true
    return (t.name || '').toLowerCase().includes(kw) || (t.description || '').toLowerCase().includes(kw)
  })
})

function open(row) {
  router.push(`/pipeline-templates/${row.id}`)
}

async function toggle(row) {
  await api.put(`/pipeline-templates/${row.id}`, { enabled: !row.enabled })
  ElMessage.success(row.enabled ? '已下线' : '已发布')
  load()
}

async function remove(row) {
  try {
    await ElMessageBox.confirm(`确认删除流水线「${row.name}」？已创建的实例不受影响。`, '确认删除', { type: 'warning' })
  } catch { return }
  await api.delete(`/pipeline-templates/${row.id}`)
  ElMessage.success('已删除')
  load()
}

async function load() {
  loading.value = true
  try {
    templates.value = await api.get('/pipeline-templates')
  } finally {
    loading.value = false
  }
}

onMounted(load)
</script>

<style scoped>
.header-row { display: flex; justify-content: space-between; align-items: center; margin-bottom: 20px; }
.header-actions { display: flex; align-items: center; gap: 12px; }
.filter-bar { display: flex; gap: 12px; margin-bottom: 16px; align-items: center; }
h2 { color: var(--text-primary); font-size: 24px; font-weight: 700; }
.op-cell { display: flex; align-items: center; justify-content: center; gap: 6px; white-space: nowrap; }
.step-chain { display: inline-flex; align-items: center; gap: 4px; margin-right: 4px; }
.arrow { color: var(--text-muted); margin: 0 4px; }
.link { color: var(--accent-purple); cursor: pointer; }
.muted { color: var(--text-muted); }
.small { font-size: 12px; }
</style>

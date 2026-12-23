<template>
  <div>
    <div class="header-row" style="display:flex;align-items:center;gap:12px;margin-bottom:16px">
      <h2 style="margin:0">问题单</h2>
      <div style="flex:1"></div>
      <el-button v-if="authStore.isAdmin" @click="$router.push('/issues/oncall')">值班排班</el-button>
      <el-button type="primary" @click="openCreate">新建问题单</el-button>
    </div>

    <el-card shadow="never">
      <el-form inline size="small">
        <el-form-item label="状态">
          <el-select v-model="filters.status" clearable placeholder="全部" style="width:120px" @change="load">
            <el-option v-for="(label, key) in meta.status_labels" :key="key" :label="label" :value="key" />
          </el-select>
        </el-form-item>
        <el-form-item label="级别">
          <el-select v-model="filters.severity" clearable placeholder="全部" style="width:90px" @change="load">
            <el-option v-for="s in meta.severities" :key="s" :label="s" :value="s" />
          </el-select>
        </el-form-item>
        <el-form-item label="分类">
          <el-select v-model="filters.category" clearable placeholder="全部" style="width:110px" @change="load">
            <el-option v-for="c in meta.categories" :key="c" :label="c" :value="c" />
          </el-select>
        </el-form-item>
        <el-form-item label="处理人">
          <el-input v-model="filters.assignee" clearable placeholder="用户名" style="width:120px" @keyup.enter="load" />
        </el-form-item>
        <el-form-item label="关键词">
          <el-input v-model="filters.keyword" clearable placeholder="标题/编号/描述" style="width:200px" @keyup.enter="load" />
        </el-form-item>
        <el-form-item>
          <el-button type="primary" @click="load">查询</el-button>
        </el-form-item>
      </el-form>

      <el-table :data="items" v-loading="loading" stripe border style="width:100%" @row-click="(row) => $router.push(`/issues/${row.id}`)" row-class-name="clickable-row">
        <el-table-column prop="code" label="编号" width="170" />
        <el-table-column prop="title" label="标题" min-width="260" show-overflow-tooltip />
        <el-table-column label="级别" width="80" align="center">
          <template #default="{ row }">
            <el-tag size="small" :type="severityType(row.severity)" effect="dark">{{ row.severity }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="category" label="分类" width="90" />
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <el-tag size="small" :type="statusType(row.status)" effect="plain">{{ meta.status_labels[row.status] || row.status }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="assignee" label="处理人" width="110" />
        <el-table-column prop="oncall_username" label="值班人" width="120" show-overflow-tooltip />
        <el-table-column prop="reporter" label="提单人" width="110" />
        <el-table-column prop="created_at" label="创建时间" width="170" />
      </el-table>

      <div style="display:flex;justify-content:flex-end;margin-top:12px">
        <el-pagination
          v-model:current-page="page"
          :page-size="pageSize"
          :total="total"
          layout="total, prev, pager, next"
          @current-change="load"
        />
      </div>
    </el-card>

    <el-drawer v-model="drawer" title="新建问题单" size="560px">
      <el-form :model="form" label-width="96px">
        <el-form-item label="标题" required>
          <el-input v-model="form.title" maxlength="200" placeholder="一句话描述问题" />
        </el-form-item>
        <el-form-item label="问题描述">
          <el-input v-model="form.description" type="textarea" :rows="5" placeholder="现象、复现步骤、影响（支持 Markdown）" />
        </el-form-item>
        <el-form-item label="级别">
          <el-radio-group v-model="form.severity">
            <el-radio-button v-for="s in meta.severities" :key="s" :value="s">{{ s }}</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="分类">
          <el-select v-model="form.category" style="width:180px">
            <el-option v-for="c in meta.categories" :key="c" :label="c" :value="c" />
          </el-select>
        </el-form-item>
        <el-form-item label="影响范围">
          <el-input v-model="form.impact" placeholder="受影响的实例/用户/范围" />
        </el-form-item>
        <el-form-item label="处理人">
          <el-input v-model="form.assignee" :placeholder="oncallPlaceholder" />
        </el-form-item>
        <el-form-item label="责任归属人">
          <el-input v-model="form.owner" placeholder="可选" />
        </el-form-item>
        <el-form-item label="参与人">
          <el-select v-model="form.collaborators" multiple filterable allow-create default-first-option style="width:100%" placeholder="输入用户名回车添加" />
        </el-form-item>
        <el-form-item label="关联任务 ID">
          <el-input v-model="form.task_id" placeholder="可选" />
        </el-form-item>
        <el-form-item label="关联实例 ID">
          <el-input v-model="form.instance_id" placeholder="可选" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="drawer = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="submitCreate">创建</el-button>
      </template>
    </el-drawer>
  </div>
</template>

<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useAuthStore } from '../stores/auth'
import { createIssue, getIssueMeta, listIssues } from '../api/issues'

const authStore = useAuthStore()
const router = useRouter()

const meta = reactive({
  severities: ['P0', 'P1', 'P2'],
  categories: [],
  status_labels: {},
  oncall_now: [],
})
const filters = reactive({ status: '', severity: '', category: '', assignee: '', keyword: '' })
const items = ref([])
const total = ref(0)
const page = ref(1)
const pageSize = 20
const loading = ref(false)

const drawer = ref(false)
const saving = ref(false)
const form = reactive({
  title: '', description: '', severity: 'P1', category: '缺陷', impact: '',
  assignee: '', owner: '', collaborators: [], task_id: '', instance_id: '',
})

const oncallPlaceholder = computed(() =>
  meta.oncall_now.length ? `留空则默认值班人：${meta.oncall_now.join(', ')}` : '可选',
)

function severityType(s) {
  return s === 'P0' ? 'danger' : s === 'P1' ? 'warning' : 'info'
}
function statusType(s) {
  if (s === 'closed' || s === 'verified') return 'success'
  if (s === 'rejected' || s === 'duplicate') return 'info'
  if (s === 'resolved') return 'primary'
  return 'warning'
}

async function load() {
  loading.value = true
  try {
    const res = await listIssues({ ...filters, page: page.value, page_size: pageSize })
    items.value = res.items
    total.value = res.total
  } finally {
    loading.value = false
  }
}

function openCreate() {
  Object.assign(form, {
    title: '', description: '', severity: 'P1', category: '缺陷', impact: '',
    assignee: '', owner: '', collaborators: [], task_id: '', instance_id: '',
  })
  drawer.value = true
}

async function submitCreate() {
  if (!form.title.trim()) return
  saving.value = true
  try {
    const d = await createIssue({ ...form })
    drawer.value = false
    router.push(`/issues/${d.id}`)
  } finally {
    saving.value = false
  }
}

onMounted(async () => {
  Object.assign(meta, await getIssueMeta())
  await load()
})
</script>

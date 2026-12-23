<template>
  <div>
    <div style="display:flex;align-items:center;gap:12px;margin-bottom:16px">
      <el-button size="small" @click="$router.push('/issues')">← 返回问题单</el-button>
      <h2 style="margin:0">值班排班</h2>
    </div>

    <el-card shadow="never" style="margin-bottom:16px">
      <el-form :model="form" inline>
        <el-form-item label="值班人"><el-input v-model="form.username" placeholder="用户名" style="width:140px" /></el-form-item>
        <el-form-item label="角色">
          <el-select v-model="form.role" style="width:100px">
            <el-option label="值班" value="值班" />
            <el-option label="备份" value="备份" />
            <el-option label="负责人" value="负责人" />
          </el-select>
        </el-form-item>
        <el-form-item label="开始日期">
          <el-date-picker v-model="form.start_date" type="date" value-format="YYYY-MM-DD" style="width:140px" />
        </el-form-item>
        <el-form-item label="结束日期">
          <el-date-picker v-model="form.end_date" type="date" value-format="YYYY-MM-DD" style="width:140px" />
        </el-form-item>
        <el-form-item label="备注"><el-input v-model="form.note" style="width:160px" /></el-form-item>
        <el-form-item>
          <el-button type="primary" :disabled="!form.username || !form.start_date || !form.end_date" @click="submit">添加</el-button>
        </el-form-item>
      </el-form>
    </el-card>

    <el-card shadow="never">
      <el-table :data="rows" stripe border v-loading="loading">
        <el-table-column prop="username" label="值班人" width="140" />
        <el-table-column prop="role" label="角色" width="90" />
        <el-table-column prop="start_date" label="开始" width="130" />
        <el-table-column prop="end_date" label="结束" width="130" />
        <el-table-column prop="note" label="备注" min-width="160" />
        <el-table-column prop="created_by" label="创建人" width="120" />
        <el-table-column label="操作" width="90">
          <template #default="{ row }">
            <el-button type="danger" text size="small" @click="remove(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
    </el-card>
  </div>
</template>

<script setup>
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { createOncall, deleteOncall, listOncall } from '../api/issues'

const rows = ref([])
const loading = ref(false)
const form = reactive({ username: '', role: '值班', start_date: '', end_date: '', note: '' })

async function load() {
  loading.value = true
  try {
    rows.value = await listOncall()
  } finally {
    loading.value = false
  }
}

async function submit() {
  await createOncall({ ...form })
  Object.assign(form, { username: '', role: '值班', start_date: '', end_date: '', note: '' })
  await load()
  ElMessage.success('已添加')
}

async function remove(row) {
  await ElMessageBox.confirm(`删除 ${row.username} 的排班（${row.start_date} ~ ${row.end_date}）？`, '确认删除', { type: 'warning' })
  await deleteOncall(row.id)
  await load()
}

onMounted(load)
</script>

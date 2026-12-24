<template>
  <div v-if="issue">
    <div style="display:flex;align-items:center;gap:12px;margin-bottom:16px">
      <el-button size="small" @click="$router.push('/issues')">← 返回列表</el-button>
      <h2 style="margin:0">{{ issue.code }}</h2>
      <el-tag :type="severityType(issue.severity)" effect="dark">{{ issue.severity }}</el-tag>
      <el-tag :type="statusType(issue.status)" effect="plain">{{ meta.status_labels[issue.status] || issue.status }}</el-tag>
      <el-tag v-if="issue.retro_completed_at" type="success" effect="plain" size="small">已复盘</el-tag>
      <div style="flex:1"></div>
      <el-button v-if="authStore.isOperator" size="small" @click="editOpen = true">编辑基本信息</el-button>
    </div>

    <el-card shadow="never" style="margin-bottom:16px">
      <h3 style="margin-top:0">{{ issue.title }}</h3>
      <el-descriptions :column="3" size="small" border>
        <el-descriptions-item label="级别">{{ issue.severity }}</el-descriptions-item>
        <el-descriptions-item label="分类">{{ issue.category }}</el-descriptions-item>
        <el-descriptions-item label="状态">{{ meta.status_labels[issue.status] || issue.status }}</el-descriptions-item>
        <el-descriptions-item label="处理人">{{ issue.assignee || '-' }}</el-descriptions-item>
        <el-descriptions-item label="责任归属人">{{ issue.owner || '-' }}</el-descriptions-item>
        <el-descriptions-item label="参与人">{{ issue.collaborators.join(', ') || '-' }}</el-descriptions-item>
        <el-descriptions-item label="提单人">{{ issue.reporter }}</el-descriptions-item>
        <el-descriptions-item label="值班人">{{ issue.oncall_username || '-' }}</el-descriptions-item>
        <el-descriptions-item label="创建时间">{{ issue.created_at }}</el-descriptions-item>
        <el-descriptions-item label="影响范围" :span="3">{{ issue.impact || '-' }}</el-descriptions-item>
        <el-descriptions-item label="关联实例" :span="issue.task_id ? 1 : 2">
          <el-link v-if="issue.instance_id" type="primary" @click="$router.push(`/instance/${issue.instance_id}`)">
            实例 {{ issue.instance_id }}
          </el-link>
          <span v-else>-</span>
        </el-descriptions-item>
        <el-descriptions-item v-if="issue.task_id" label="关联任务">
          {{ issue.task_id }}
        </el-descriptions-item>
      </el-descriptions>

      <div v-if="issue.description" style="margin-top:12px">
        <div class="muted" style="margin-bottom:4px">问题描述</div>
        <MarkdownView :content="issue.description" />
      </div>
    </el-card>

    <el-tabs v-model="tab">
      <el-tab-pane label="跟踪" name="track">
        <div v-if="authStore.isOperator" style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px;align-items:center">
          <el-select
            v-model="statusPick"
            size="small"
            style="width:200px"
            placeholder="选择要流转到的状态"
            @change="onStatusPick"
          >
            <el-option
              v-for="st in allStatuses"
              :key="st"
              :label="st === issue.status ? `${meta.status_labels[st] || st}（当前）` : (meta.status_labels[st] || st)"
              :value="st"
              :disabled="st === issue.status || !nextStatuses.includes(st)"
            />
          </el-select>
          <el-button size="small" @click="assignOpen = true">分派</el-button>
        </div>

        <el-card shadow="never" style="margin-bottom:12px">
          <template #header>状态历史</template>
          <el-timeline>
            <el-timeline-item v-for="h in issue.histories" :key="h.id" :timestamp="h.created_at" placement="top">
              <strong>{{ h.operator }}</strong>
              <span v-if="h.from_status">
                {{ meta.status_labels[h.from_status] || h.from_status }} →
              </span>
              {{ meta.status_labels[h.to_status] || h.to_status }}
              <span v-if="h.note" class="muted">：{{ h.note }}</span>
            </el-timeline-item>
          </el-timeline>
        </el-card>

        <el-card shadow="never">
          <template #header>评论 / 进展</template>
          <el-empty v-if="!issue.comments.length" description="暂无评论" :image-size="60" />
          <div v-for="c in issue.comments" :key="c.id" style="padding:8px 0;border-bottom:1px solid #eee">
            <div style="display:flex;gap:8px;align-items:center">
              <strong>{{ c.author }}</strong>
              <span class="muted">{{ c.created_at }}</span>
              <el-tag v-if="c.is_internal" size="small" type="warning" effect="plain">内部</el-tag>
            </div>
            <div style="white-space:pre-wrap;margin-top:4px">{{ c.content }}</div>
          </div>
          <div style="margin-top:12px">
            <el-input v-model="commentText" type="textarea" :rows="3" placeholder="填写进展或评论" />
            <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:8px">
              <el-checkbox v-model="commentInternal">内部备注</el-checkbox>
              <el-button type="primary" size="small" :disabled="!commentText.trim()" @click="submitComment">发表</el-button>
            </div>
          </div>
        </el-card>
      </el-tab-pane>

      <el-tab-pane label="定性" name="triage">
        <el-card shadow="never">
          <el-descriptions :column="2" size="small" border>
            <el-descriptions-item label="级别">{{ issue.severity }}</el-descriptions-item>
            <el-descriptions-item label="分类">{{ issue.category }}</el-descriptions-item>
            <el-descriptions-item label="根因分类">{{ issue.root_cause_category || '-' }}</el-descriptions-item>
            <el-descriptions-item label="影响范围">{{ issue.impact || '-' }}</el-descriptions-item>
            <el-descriptions-item label="根因" :span="2">
              <span style="white-space:pre-wrap">{{ issue.root_cause || '-' }}</span>
            </el-descriptions-item>
            <el-descriptions-item label="解决说明" :span="2">
              <span style="white-space:pre-wrap">{{ issue.resolution || '-' }}</span>
            </el-descriptions-item>
          </el-descriptions>
        </el-card>
      </el-tab-pane>

      <el-tab-pane label="闭环复盘" name="retro">
        <el-card shadow="never">
          <el-form :model="retro" label-width="100px">
            <el-form-item label="根因分类">
              <el-select v-model="retro.root_cause_category" style="width:200px">
                <el-option v-for="c in meta.root_cause_categories" :key="c" :label="c" :value="c" />
              </el-select>
            </el-form-item>
            <el-form-item label="根因">
              <el-input v-model="retro.root_cause" type="textarea" :rows="3" />
            </el-form-item>
            <el-form-item label="解决说明">
              <el-input v-model="retro.resolution" type="textarea" :rows="3" />
            </el-form-item>
            <el-form-item label="改进措施">
              <div style="width:100%">
                <div v-for="(item, idx) in retro.action_items" :key="idx" style="display:flex;gap:8px;margin-bottom:6px">
                  <el-input v-model="item.content" placeholder="措施内容" style="flex:2" />
                  <el-input v-model="item.owner" placeholder="负责人" style="width:120px" />
                  <el-input v-model="item.due" placeholder="截止日期" style="width:130px" />
                  <el-checkbox v-model="item.done">完成</el-checkbox>
                  <el-button type="danger" text @click="retro.action_items.splice(idx, 1)">删除</el-button>
                </div>
                <el-button size="small" @click="retro.action_items.push({ content: '', owner: '', due: '', done: false })">
                  + 添加措施
                </el-button>
              </div>
            </el-form-item>
            <el-form-item label="预防措施">
              <el-input v-model="retro.prevention" type="textarea" :rows="2" />
            </el-form-item>
            <el-form-item label="复盘正文">
              <el-input v-model="retro.retrospective" type="textarea" :rows="5" placeholder="时间线、问题原因、处置过程、改进项（支持 Markdown）" />
            </el-form-item>
            <el-form-item>
              <el-tag v-if="issue.retro_completed_at" type="success" style="margin-right:8px">
                已完成于 {{ issue.retro_completed_at }}
              </el-tag>
              <el-button v-if="authStore.isOperator" @click="saveRetro(false)">保存草稿</el-button>
              <el-button v-if="authStore.isOperator" type="primary" @click="saveRetro(true)">保存并完成复盘</el-button>
            </el-form-item>
          </el-form>
        </el-card>
      </el-tab-pane>
    </el-tabs>

    <el-dialog v-model="transitionOpen" :title="`流转到 ${meta.status_labels[targetStatus] || targetStatus}`" width="480px" @closed="statusPick = issue?.status || ''">
      <el-form label-width="90px">
        <el-form-item v-if="['resolved', 'closed'].includes(targetStatus)" label="根因" required>
          <el-input v-model="transitionForm.root_cause" type="textarea" :rows="3" />
        </el-form-item>
        <el-form-item v-if="['resolved', 'closed'].includes(targetStatus)" label="解决说明" required>
          <el-input v-model="transitionForm.resolution" type="textarea" :rows="3" />
        </el-form-item>
        <el-form-item label="备注">
          <el-input v-model="transitionForm.note" type="textarea" :rows="2" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="transitionOpen = false">取消</el-button>
        <el-button type="primary" :loading="transitionSubmitting" @click="submitTransition">确定</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="assignOpen" title="分派" width="440px">
      <el-form label-width="90px">
        <el-form-item label="处理人"><el-input v-model="assignForm.assignee" /></el-form-item>
        <el-form-item label="责任归属人"><el-input v-model="assignForm.owner" /></el-form-item>
        <el-form-item label="参与人">
          <el-select v-model="assignForm.collaborators" multiple filterable allow-create default-first-option style="width:100%" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="assignOpen = false">取消</el-button>
        <el-button type="primary" @click="submitAssign">确定</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="editOpen" title="编辑基本信息" width="520px">
      <el-form label-width="90px">
        <el-form-item label="标题"><el-input v-model="editForm.title" /></el-form-item>
        <el-form-item label="描述">
          <el-input v-model="editForm.description" type="textarea" :rows="5" />
        </el-form-item>
        <el-form-item label="级别">
          <el-radio-group v-model="editForm.severity">
            <el-radio-button v-for="s in meta.severities" :key="s" :value="s">{{ s }}</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="分类">
          <el-select v-model="editForm.category">
            <el-option v-for="c in meta.categories" :key="c" :label="c" :value="c" />
          </el-select>
        </el-form-item>
        <el-form-item label="影响范围"><el-input v-model="editForm.impact" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="editOpen = false">取消</el-button>
        <el-button type="primary" @click="submitEdit">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import MarkdownView from '../components/MarkdownView.vue'
import { useAuthStore } from '../stores/auth'
import {
  addIssueComment, assignIssue, getIssue, getIssueMeta, saveRetrospective, transitionIssue, updateIssue,
} from '../api/issues'

const route = useRoute()
const authStore = useAuthStore()

const issue = ref(null)
const meta = reactive({
  severities: ['P0', 'P1', 'P2'],
  categories: [],
  root_cause_categories: [],
  status_labels: {},
  transitions: {},
})
const tab = ref('track')

const commentText = ref('')
const commentInternal = ref(false)

const transitionOpen = ref(false)
const targetStatus = ref('')
const transitionForm = reactive({ note: '', root_cause: '', resolution: '' })
const assignOpen = ref(false)
const assignForm = reactive({ assignee: '', owner: '', collaborators: [] })
const editOpen = ref(false)
const editForm = reactive({ title: '', description: '', severity: 'P1', category: '缺陷', impact: '' })

const retro = reactive({
  root_cause_category: '', root_cause: '', resolution: '', prevention: '',
  retrospective: '', action_items: [],
})

const nextStatuses = computed(() =>
  issue.value ? (meta.transitions[issue.value.status] || []) : [],
)

// 状态下拉：全部状态做选项，当前状态和不允许流转的置灰。
const allStatuses = ['open', 'triaged', 'in_progress', 'resolved', 'verified', 'closed', 'rejected', 'duplicate']
const statusPick = ref('')

function onStatusPick(st) {
  if (!st || st === issue.value?.status) return
  if (!nextStatuses.value.includes(st)) {
    statusPick.value = issue.value?.status || ''
    return
  }
  openTransition(st)
}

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
  issue.value = await getIssue(route.params.id)
  Object.assign(retro, {
    root_cause_category: issue.value.root_cause_category || '',
    root_cause: issue.value.root_cause || '',
    resolution: issue.value.resolution || '',
    prevention: issue.value.prevention || '',
    retrospective: issue.value.retrospective || '',
    action_items: JSON.parse(JSON.stringify(issue.value.action_items || [])),
  })
  statusPick.value = issue.value.status
  Object.assign(editForm, {
    title: issue.value.title,
    description: issue.value.description,
    severity: issue.value.severity,
    category: issue.value.category,
    impact: issue.value.impact,
  })
  Object.assign(assignForm, {
    assignee: issue.value.assignee,
    owner: issue.value.owner,
    collaborators: [...issue.value.collaborators],
  })
}

function openTransition(ns) {
  targetStatus.value = ns
  if (!ns) return
  Object.assign(transitionForm, {
    note: '',
    root_cause: issue.value.root_cause || '',
    resolution: issue.value.resolution || '',
  })
  transitionOpen.value = true
}

const transitionSubmitting = ref(false)
async function submitTransition() {
  if (transitionSubmitting.value) return
  transitionSubmitting.value = true
  try {
    await transitionIssue(issue.value.id, { to_status: targetStatus.value, ...transitionForm })
    transitionOpen.value = false
    await load()
    ElMessage.success('状态已更新')
  } finally {
    transitionSubmitting.value = false
  }
}

async function submitAssign() {
  await assignIssue(issue.value.id, { ...assignForm })
  assignOpen.value = false
  await load()
  ElMessage.success('分派已更新')
}

async function submitEdit() {
  await updateIssue(issue.value.id, { ...editForm })
  editOpen.value = false
  await load()
  ElMessage.success('已保存')
}

async function submitComment() {
  await addIssueComment(issue.value.id, { content: commentText.value, is_internal: commentInternal.value })
  commentText.value = ''
  commentInternal.value = false
  await load()
}

async function saveRetro(complete) {
  await saveRetrospective(issue.value.id, { ...retro, complete })
  await load()
  ElMessage.success(complete ? '复盘已记录' : '草稿已保存')
}

watch(() => route.params.id, () => {
  if (route.params.id) load()
}, { immediate: true })

getIssueMeta().then((m) => Object.assign(meta, m))
</script>

<template>
  <div class="glass-card cpr" style="max-width:800px">
    <div class="cpr-row">
      <span class="cpr-label">流水线模板</span>
      <el-select :model-value="templateId" placeholder="选择流水线模板" filterable style="flex:1"
        @update:model-value="v => emit('update:templateId', v)">
        <el-option v-for="t in templates" :key="t.id" :label="t.name" :value="t.id">
          <span>{{ t.name }}</span>
          <span class="muted small" style="float:right">{{ (t.steps || []).map(s => s.id).join(' → ') }}</span>
        </el-option>
      </el-select>
      <el-button :disabled="!templateId" @click="openTemplate">编辑模板</el-button>
    </div>
    <div class="muted small cpr-hint">
      每个智能体节点是一个阶段（一个实例），上一阶段跑完后下一阶段只跑通过的样本。
      节点配置来自流水线模板里选的配置模板；点任一节点可以查看和修改（只对本次任务生效），智能体节点要填 Key。
    </div>

    <div v-if="previewLoading" class="muted small" style="padding:8px 0">加载节点配置…</div>
    <div v-else-if="preview" class="cpr-flow">
      <div class="cpr-io">输入样本<div class="muted small">用户Config目录</div></div>
      <template v-for="(ids, k) in preview.stages" :key="ids[0]">
        <span class="cpr-arrow">→</span>
        <div class="cpr-stage">
          <div class="cpr-stage-title">阶段 {{ k + 1 }}</div>
          <div class="cpr-nodes">
            <template v-for="(id, i) in ids" :key="id">
              <span v-if="i" class="cpr-arrow small">→</span>
              <div class="cpr-node" :class="{ bad: nodeError(id), head: i === 0, active: dialogOpen && dialogNode === id }" @click="openNode(id)">
                <div class="cpr-node-title">
                  <span>{{ id }}</span>
                  <el-tag v-if="nodeError(id)" size="small" type="danger" effect="light">{{ nodeError(id) }}</el-tag>
                  <el-tag v-if="isModified(id)" size="small" type="warning" effect="plain">已修改</el-tag>
                </div>
                <div class="muted small">{{ stepOf(id).config_template_name || (stepOf(id).overrides?.config_template_id ? `模板 #${stepOf(id).overrides.config_template_id}` : '未选配置模板') }}</div>
                <template v-if="i === 0">
                  <div class="muted small">
                    {{ effective(id).harness_type || 'openclaw' }}<template v-if="effective(id).model_id"> · {{ effective(id).model_id }}</template>
                    <template v-if="stepOf(id).type === 'rollout' && nodes[id]?.model_api_key"> · Key 已填</template>
                  </div>
                  <div class="muted small mono cpr-path">{{ trajPath(id) }}</div>
                  <div v-if="(stepOf(id).imports || []).length" class="muted small">导入：{{ stepOf(id).imports.join('、') }}</div>
                </template>
                <div v-else class="muted small">{{ rulesText(id) }}</div>
              </div>
            </template>
          </div>
        </div>
      </template>
    </div>

    <el-dialog v-model="dialogOpen" :title="dialogTitle" width="780px" append-to-body destroy-on-close>
      <template v-if="dialogNode">
        <div class="muted small" style="margin-bottom:10px">
          预填的是配置模板（{{ stepOf(dialogNode).config_template_name || '未选' }}）和流水线节点覆盖项合并后的值。
          这里的修改只对本次任务生效，不改模板。
        </div>
        <ParamTabs :key="dialogSeq" :params="work" :extra="workExtra" launch
          :mode="isHead(dialogNode) ? 'agent' : 'operator'" :step-type="stepOf(dialogNode).type"
          :need-key="stepOf(dialogNode).type === 'rollout'"
          :traj-placeholder="defaultPath(dialogNode, work.harness_type)"
          @new-key="e => emit('new-key', e)" />
      </template>
      <template #footer>
        <el-button :disabled="!isModified(dialogNode) && !hasEditsInDialog" @click="resetNode">恢复模板值</el-button>
        <el-button @click="dialogOpen = false">取消</el-button>
        <el-button type="primary" @click="saveNode">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import api from '../api'
import ParamTabs from './ParamTabs.vue'

const props = defineProps({
  templates: { type: Array, default: () => [] },
  form: { type: Object, required: true },      // 新建任务页的任务级参数（任务标识等）
  templateId: { type: Number, default: null },
  nodes: { type: Object, required: true },     // {步骤id: 本次任务改过的值}，父组件持有，原地改
})
const emit = defineEmits(['update:templateId', 'new-key', 'dataset'])
const router = useRouter()

// 智能体节点弹窗里能改的请求字段（= 智能体模板字段，数据集除外；后端 HEAD_NODE_FIELDS）
const AGENT_KEYS = [
  'harness_type', 'harness_config_id', 'harness_config_version_id',
  'skill_dir', 'default_skills', 'agent_dir', 'user_profile_dir',
  'model_base_url', 'model_api_type', 'model_id', 'invite_code', 'proxy_enable', 'suffix_api_keys',
  'api_wait_enabled', 'serper_api_url', 'image_reading', 'vl_api_url', 'vl_model_id',
  'user_proxy_model_name', 'user_proxy_base_url', 'agents',
  'max_ttl_second', 'sandbox_config_id', 'image_name', 'code_repo_id', 'input_version', 'extra_envs',
]
// reuse 步骤能改的覆盖项（后端 STEP_NODE_FIELDS）
const STEP_KEYS = ['code_repo_id', 'input_version', 'main_python_file', 'timeout', 'step_env', 'rules', 'on_reject']
const EXTRA_KEYS = ['traj_save_path', 'model_api_key']

const preview = ref(null)
const previewLoading = ref(false)
const dialogOpen = ref(false)
const dialogNode = ref('')
const dialogSeq = ref(0)
const work = ref({})
const workExtra = ref({})

const clone = (v) => JSON.parse(JSON.stringify(v ?? null))
const isEmpty = (v) => v === null || v === undefined || v === '' || (Array.isArray(v) && !v.length)
  || (typeof v === 'object' && !Array.isArray(v) && v !== null && !Object.keys(v).length)
const pick = (o, keys) => Object.fromEntries(keys.filter(k => o && !isEmpty(o[k])).map(k => [k, o[k]]))

const stepOf = (id) => preview.value?.steps.find(s => s.id === id) || {}
const headIds = computed(() => (preview.value?.stages || []).map(ids => ids[0]))
const isHead = (id) => headIds.value.includes(id)
const dialogTitle = computed(() => dialogNode.value
  ? `${isHead(dialogNode.value) ? '智能体节点' : '算子节点'} ${dialogNode.value}` : '')

// 模板值：智能体节点 = 配置模板展开的请求字段 + 节点覆盖项；reuse 步骤 = 合并模板后的覆盖项 + on_reject
function prefill(id) {
  const s = stepOf(id)
  if (isHead(id)) return { ...pick(s.template_request, AGENT_KEYS), ...pick(s.overrides, AGENT_KEYS) }
  return { ...pick(s.overrides, STEP_KEYS), ...(s.on_reject ? { on_reject: s.on_reject } : {}) }
}
const edits = (id) => Object.fromEntries(Object.entries(props.nodes[id] || {}).filter(([k]) => !EXTRA_KEYS.includes(k)))
const effective = (id) => ({ ...prefill(id), ...edits(id) })
const isModified = (id) => !!id && Object.keys(edits(id)).length > 0

function rulesText(id) {
  const r = effective(id).rules || {}
  const parts = Object.entries(r).map(([k, v]) => `${k}: ${Array.isArray(v) ? v.join(' + ') : v}`)
  return parts.length ? parts.join('；') : '规则：缺省'
}

const trajPrefix = (h) => (h === 'claude-code' ? 'cc_trajs' : `${h || 'openclaw'}_trajs`)
const stripObs = (p) => String(p || '').trim().replace(/^obs:\/\/[^/]+\//, '').replace(/^\/+|\/+$/g, '')
const defaultPath = (id, harness) =>
  `${trajPrefix(harness ?? effective(id).harness_type)}/traj_${props.form.task_name || '{任务标识}'}_${id}`
const trajPath = (id) => stripObs(props.nodes[id]?.traj_save_path) || defaultPath(id)

function nodeError(id) {
  if (!isHead(id)) return ''
  const p = trajPath(id)
  if (headIds.value.some(h => h !== id && trajPath(h) === p)) return '结果路径重复'
  if (stepOf(id).type === 'rollout' && !props.nodes[id]?.model_api_key) return '未填 Key'
  return ''
}

// ---------- 节点弹窗 ----------
function openNode(id) {
  dialogNode.value = id
  work.value = clone(effective(id))
  workExtra.value = { traj_save_path: props.nodes[id]?.traj_save_path || '', model_api_key: props.nodes[id]?.model_api_key || '' }
  dialogSeq.value += 1
  dialogOpen.value = true
}
function diffFromPrefill(id, values) {
  const base = prefill(id)
  const out = {}
  new Set([...Object.keys(values), ...Object.keys(base)]).forEach(k => {
    const v = values[k]
    if (isEmpty(v)) return                // 清空 = 用模板值（后端忽略空值）
    if (JSON.stringify(v) !== JSON.stringify(base[k])) out[k] = clone(v)
  })
  return out
}
const hasEditsInDialog = computed(() => dialogNode.value && Object.keys(diffFromPrefill(dialogNode.value, work.value)).length > 0)
function setNode(id, values) {
  const n = props.nodes[id] || (props.nodes[id] = {})
  Object.keys(n).forEach(k => delete n[k])
  Object.assign(n, values)
}
function saveNode() {
  const id = dialogNode.value
  const extra = pick(workExtra.value, EXTRA_KEYS)
  if (extra.traj_save_path) extra.traj_save_path = stripObs(extra.traj_save_path)
  setNode(id, { ...diffFromPrefill(id, work.value), ...(isHead(id) ? extra : {}) })
  dialogOpen.value = false
}
function resetNode() {
  const id = dialogNode.value
  work.value = clone(prefill(id))
  dialogSeq.value += 1
}

function openTemplate() {
  window.open(router.resolve(`/pipeline-templates/${props.templateId}`).href, '_blank')
}

// 模板变了：重新取各节点的模板值，清掉本次的修改
async function loadPreview(id) {
  Object.keys(props.nodes).forEach(k => delete props.nodes[k])
  preview.value = null
  if (!id) return
  previewLoading.value = true
  try {
    const res = await api.get('/pipeline-runs/preview', { params: { template_id: id } })
    if (props.templateId !== id) return
    preview.value = res
    res.steps.forEach(s => { props.nodes[s.id] = {} })
    const ds = res.steps[0]?.template_request?.user_config_dir
    if (ds) emit('dataset', ds)
  } catch {
    preview.value = null
  } finally {
    previewLoading.value = false
  }
}
watch(() => props.templateId, loadPreview, { immediate: true })

/** 提交前校验，返回错误文字（空 = 通过）。 */
function validate() {
  if (!props.templateId) return '请选择流水线模板'
  if (!preview.value) return '流水线模板的节点配置还没加载出来'
  for (const id of headIds.value) {
    const err = nodeError(id)
    if (err) return `节点 ${id}：${err}`
  }
  return ''
}
/** 提交用的 nodes：只带改过的项；结果路径没填时用页面上显示的缺省值，与后端规则一致。 */
function payload() {
  return Object.fromEntries(Object.entries(props.nodes)
    .map(([id, n]) => [id, pick(n, Object.keys(n))])
    .filter(([, n]) => Object.keys(n).length))
}
const firstStepType = computed(() => preview.value?.steps?.[0]?.type || '')

defineExpose({ validate, payload, firstStepType })
</script>

<style scoped>
.cpr { margin-bottom: 16px; }
.cpr-row { display: flex; gap: 8px; align-items: center; }
.cpr-label { width: 90px; color: var(--el-text-color-regular); font-size: 14px; }
.cpr-hint { margin: 6px 0 12px 98px; }
.cpr-flow { display: flex; flex-wrap: wrap; align-items: stretch; gap: 8px; }
.cpr-io { border: 1px dashed var(--el-border-color); border-radius: 6px; padding: 8px 10px; font-size: 13px; align-self: center; }
.cpr-arrow { align-self: center; color: #999; }
.cpr-stage { border: 1.5px dashed var(--el-color-primary-light-5); border-radius: 8px; padding: 6px 8px 8px; background: var(--el-color-primary-light-9); }
.cpr-stage-title { font-size: 12px; color: var(--el-color-primary); margin-bottom: 6px; }
.cpr-nodes { display: flex; gap: 6px; align-items: stretch; }
.cpr-node {
  background: #fff; border: 1px solid var(--el-border-color); border-radius: 6px; padding: 6px 10px; min-width: 120px; max-width: 240px;
  cursor: pointer; display: flex; flex-direction: column; gap: 2px;
}
.cpr-node:hover, .cpr-node.active { border-color: var(--el-color-primary); }
.cpr-node.bad { border-color: var(--el-color-danger); }
.cpr-node-title { font-weight: 600; font-size: 13px; display: flex; gap: 4px; align-items: center; flex-wrap: wrap; }
.cpr-path { word-break: break-all; }
.muted { color: #999; }
.small { font-size: 12px; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
</style>

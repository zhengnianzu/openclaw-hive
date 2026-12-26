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
      每个智能体节点是一个阶段（一个实例）：上一阶段跑完后，下一阶段只跑通过的样本。
      下面表单里的 Harness / 模型 / 镜像 / 代码仓是各节点的缺省值，节点的配置模板与覆盖项优先；点节点填结果路径和 Key。
    </div>

    <div v-if="template" class="cpr-flow">
      <div class="cpr-io">输入样本<div class="muted small">用户Config目录</div></div>
      <template v-for="(st, k) in stages" :key="st.head.id">
        <span class="cpr-arrow">→</span>
        <div class="cpr-stage" :class="{ bad: nodeError(st.head.id), active: drawerNode === st.head.id }"
          @click="openNode(st.head.id)">
          <div class="cpr-stage-title">
            阶段 {{ k + 1 }} · {{ st.head.id }}
            <el-tag v-if="nodeError(st.head.id)" size="small" type="danger" effect="light">{{ nodeError(st.head.id) }}</el-tag>
            <el-tag v-else-if="!hasKey(st.head.id) && st.head.type === 'rollout'" size="small" type="warning" effect="light">未填 Key</el-tag>
          </div>
          <div class="cpr-steps">
            <span v-for="(s, i) in st.steps" :key="s.id" class="mono small">{{ i ? ' → ' : '' }}{{ s.id }}</span>
          </div>
          <div class="muted small">
            {{ resolved(st.head.id).harness_type || '—' }}<template v-if="resolved(st.head.id).model_id"> · {{ resolved(st.head.id).model_id }}</template>
          </div>
          <div class="muted small mono cpr-path">{{ trajPath(st.head.id) }}</div>
          <div v-if="(st.head.imports || []).length" class="muted small">导入：{{ st.head.imports.join('、') }}</div>
        </div>
      </template>
    </div>

    <el-drawer v-model="drawerOpen" :title="drawerNode ? `节点 ${drawerNode}` : ''" size="460px" append-to-body>
      <template v-if="drawerNode && nodes[drawerNode]">
        <div class="muted small" style="margin-bottom:12px">
          <template v-if="headStep(drawerNode)?.overrides?.config_template_id">
            配置模板：{{ ctName(headStep(drawerNode).overrides.config_template_id) }}。
          </template>
          留空的项按「节点覆盖项 &gt; 配置模板 &gt; 新建任务页表单」取值（输入框里灰色的就是当前生效值）。
        </div>
        <el-form label-position="top">
          <el-form-item label="结果路径（轨迹保存路径）">
            <el-input v-model="nodes[drawerNode].traj_save_path" :placeholder="defaultPath(drawerNode)" clearable />
            <div class="field-hint">每个节点必须不同；下游节点按这个路径导入本节点的结果</div>
          </el-form-item>
          <el-form-item v-if="headStep(drawerNode)?.type === 'rollout'" label="模型 API Key">
            <div style="display:flex;gap:8px;width:100%">
              <el-input v-if="nodes[drawerNode].model_api_key" :model-value="maskKey(nodes[drawerNode].model_api_key)"
                style="flex:1" readonly />
              <el-input v-else v-model="keyDraft[drawerNode]" style="flex:1" type="password" autocomplete="off"
                :placeholder="form.model_api_key ? `留空 = 表单里的 Key（${maskKey(form.model_api_key)}）` : '粘贴 Key 或新建'"
                @blur="commitKey(drawerNode)" @keyup.enter="commitKey(drawerNode)" />
              <el-button v-if="nodes[drawerNode].model_api_key" @click="nodes[drawerNode].model_api_key = ''">清除</el-button>
              <el-button type="primary" @click="emit('new-key', drawerNode)">新建KEY</el-button>
            </div>
          </el-form-item>
          <el-form-item v-if="headStep(drawerNode)?.type === 'rollout'" label="模型 ID">
            <el-input v-model="nodes[drawerNode].model_id" :placeholder="inherited(drawerNode).model_id || '模板默认'" clearable />
          </el-form-item>
          <el-form-item v-if="headStep(drawerNode)?.type === 'rollout'" label="模型 Base URL">
            <el-input v-model="nodes[drawerNode].model_base_url" :placeholder="inherited(drawerNode).model_base_url || '模板默认'" clearable />
          </el-form-item>
          <el-form-item label="镜像">
            <el-input v-model="nodes[drawerNode].image_name" :placeholder="inherited(drawerNode).image_name || '缺省镜像'" clearable />
          </el-form-item>
          <el-form-item label="代码仓">
            <el-select v-model="nodes[drawerNode].code_repo_id" clearable filterable style="width:100%"
              :placeholder="repoText(inherited(drawerNode).code_repo_id) || '平台默认 tar'">
              <el-option v-for="r in repos.filter(x => x.enabled !== false)" :key="r.id"
                :label="`${r.name} / ${r.version}`" :value="r.id" />
            </el-select>
          </el-form-item>
        </el-form>
      </template>
    </el-drawer>
  </div>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import api from '../api'

const props = defineProps({
  templates: { type: Array, default: () => [] },
  repos: { type: Array, default: () => [] },
  form: { type: Object, required: true },      // 新建任务页表单（各节点的缺省值）
  templateId: { type: Number, default: null },
  nodes: { type: Object, required: true },     // {节点id: {traj_save_path, model_api_key, ...}}，父组件持有
})
const emit = defineEmits(['update:templateId', 'new-key'])
const router = useRouter()

const NODE_KEYS = ['traj_save_path', 'model_api_key', 'model_id', 'model_base_url', 'image_name', 'code_repo_id']
const configTemplates = ref([])
const drawerOpen = ref(false)
const drawerNode = ref('')
const keyDraft = ref({})

const template = computed(() => props.templates.find(t => t.id === props.templateId) || null)
const stages = computed(() => {
  const out = []
  for (const s of template.value?.steps || []) {
    if (s.sandbox === 'new' || !out.length) out.push({ head: s, steps: [] })
    out[out.length - 1].steps.push(s)
  }
  return out
})
const headStep = (id) => stages.value.find(st => st.head.id === id)?.head || null
const ctById = (id) => configTemplates.value.find(t => t.id === id) || null
const ctName = (id) => ctById(id)?.name || `#${id}（不是你创建的配置模板）`
const repoText = (id) => {
  if (!id) return ''
  const r = props.repos.find(x => x.id === id)
  return r ? `${r.name} / ${r.version}` : `#${id}`
}
const nonEmpty = (o) => Object.fromEntries(Object.entries(o || {}).filter(([, v]) => v !== null && v !== undefined && v !== ''))

// 节点不填时的生效值：表单 < 配置模板 < 节点覆盖项（与后端 plan_stages 同序）
function inherited(id) {
  const head = headStep(id)
  const ov = head?.overrides || {}
  const ct = ctById(ov.config_template_id) || {}
  const base = props.form
  return {
    harness_type: base.harness_type, model_id: base.model_id, model_base_url: base.model_base_url,
    image_name: base.image_name, code_repo_id: base.code_repo_id,
    ...nonEmpty({ harness_type: ct.harness_type, model_id: ct.model_id, model_base_url: ct.model_base_url,
      image_name: ct.image_name, code_repo_id: ct.code_repo_id }),
    ...nonEmpty(ov),
  }
}
const resolved = (id) => ({ ...inherited(id), ...nonEmpty(props.nodes[id]) })
const trajPrefix = (h) => (h === 'claude-code' ? 'cc_trajs' : `${h || 'openclaw'}_trajs`)
const stripObs = (p) => String(p || '').trim().replace(/^obs:\/\/[^/]+\//, '').replace(/^\/+|\/+$/g, '')
const defaultPath = (id) => `${trajPrefix(resolved(id).harness_type)}/traj_${props.form.task_name || '{任务标识}'}_${id}`
const trajPath = (id) => stripObs(props.nodes[id]?.traj_save_path) || defaultPath(id)
const hasKey = (id) => !!(props.nodes[id]?.model_api_key || props.form.model_api_key)

function nodeError(id) {
  const p = trajPath(id)
  if (stages.value.some(st => st.head.id !== id && trajPath(st.head.id) === p)) return '结果路径重复'
  return ''
}

function maskKey(key) {
  if (!key) return ''
  if (key.length <= 8) return '****'
  return key.slice(0, 4) + '***' + key.slice(-4)
}
function commitKey(id) {
  const v = String(keyDraft.value[id] || '').trim()
  if (!v) return
  props.nodes[id].model_api_key = v
  keyDraft.value[id] = ''
}

function openNode(id) {
  drawerNode.value = id
  drawerOpen.value = true
}
function openTemplate() {
  window.open(router.resolve(`/pipeline-templates/${props.templateId}`).href, '_blank')
}

// 模板变了：按新节点补齐 / 去掉多余的节点项（父组件持有 nodes，原地改）
watch(stages, (list) => {
  const ids = new Set(list.map(st => st.head.id))
  Object.keys(props.nodes).forEach(k => { if (!ids.has(k)) delete props.nodes[k] })
  ids.forEach(id => {
    if (!props.nodes[id]) props.nodes[id] = Object.fromEntries(NODE_KEYS.map(k => [k, k === 'code_repo_id' ? null : '']))
  })
}, { immediate: true })

/** 提交前校验，返回错误文字（空 = 通过）。 */
function validate() {
  if (!template.value) return '请选择流水线模板'
  for (const st of stages.value) {
    const err = nodeError(st.head.id)
    if (err) return `节点 ${st.head.id}：${err}`
  }
  return ''
}
/** 提交用的 nodes：只带填了的项；结果路径没填时用页面上显示的缺省值，与后端规则一致。 */
function payload() {
  return Object.fromEntries(stages.value.map(st => {
    const n = nonEmpty(props.nodes[st.head.id])
    if (n.traj_save_path) n.traj_save_path = stripObs(n.traj_save_path)
    return [st.head.id, n]
  }))
}
const firstStepType = computed(() => template.value?.steps?.[0]?.type || '')
const nodeBaseUrl = (id) => resolved(id).model_base_url || ''

defineExpose({ validate, payload, firstStepType, nodeBaseUrl })

onMounted(async () => {
  try { configTemplates.value = await api.get('/config-templates') } catch { configTemplates.value = [] }
})
</script>

<style scoped>
.cpr { margin-bottom: 16px; }
.cpr-row { display: flex; gap: 8px; align-items: center; }
.cpr-label { width: 90px; color: var(--el-text-color-regular); font-size: 14px; }
.cpr-hint { margin: 6px 0 12px 98px; }
.cpr-flow { display: flex; flex-wrap: wrap; align-items: stretch; gap: 8px; }
.cpr-io { border: 1px dashed var(--el-border-color); border-radius: 6px; padding: 8px 10px; font-size: 13px; align-self: center; }
.cpr-arrow { align-self: center; color: #999; }
.cpr-stage {
  border: 1px solid var(--el-border-color); border-radius: 8px; padding: 8px 10px; min-width: 180px; cursor: pointer;
  display: flex; flex-direction: column; gap: 2px;
}
.cpr-stage:hover, .cpr-stage.active { border-color: var(--el-color-primary); }
.cpr-stage.bad { border-color: var(--el-color-danger); }
.cpr-stage-title { font-weight: 600; font-size: 13px; display: flex; gap: 6px; align-items: center; }
.cpr-path { word-break: break-all; }
.field-hint { font-size: 12px; color: #999; margin-top: 4px; line-height: 1.5; }
.muted { color: #999; }
.small { font-size: 12px; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
</style>

<template>
  <el-form label-width="140px" :disabled="readonly" class="pt-form">
    <!-- ===== 智能体：顶部 harness 类型 / 配置方案 / 版本 ===== -->
    <template v-if="mode === 'agent'">
      <el-form-item label="Harness 类型">
        <el-select v-model="p.harness_type" style="width:220px" clearable placeholder="缺省 openclaw" @change="onHarnessChange">
          <el-option v-for="t in harnessStore.types" :key="t" :label="harnessStore.label(t)" :value="t" />
        </el-select>
      </el-form-item>
      <el-form-item label="配置方案">
        <el-select v-model="p.harness_config_id" style="width:260px" clearable placeholder="缺省：该 harness 的默认方案"
          @change="onSchemeChange">
          <el-option v-for="hc in schemes" :key="hc.id" :label="hc.name + (hc.is_default ? ' (默认)' : '')" :value="hc.id" />
        </el-select>
      </el-form-item>
      <el-form-item label="配置版本">
        <el-select v-model="p.harness_config_version_id" style="width:260px" clearable placeholder="缺省：最新已发布版本"
          :disabled="readonly || !p.harness_config_id">
          <el-option v-for="v in versions" :key="v.id" :label="`${v.version}${v.published_at ? ' · ' + short(v.published_at) + ' 发布' : ''}`" :value="v.id" />
        </el-select>
      </el-form-item>

      <el-tabs v-model="tab">
        <el-tab-pane label="OBS配置" name="obs">
          <div class="pt-hint">{{ launch ? '数据集（用户Config目录）是整个流水线任务共用的，在页面下方填写' : '都可以不填；数据集（用户Config目录）在启动流水线任务时可以改' }}</div>
          <el-form-item label="技能目录"><el-input v-model="p.skill_dir" clearable /></el-form-item>
          <el-form-item label="默认技能"><el-input v-model="p.default_skills" clearable placeholder="逗号分隔，留空使用模板默认值" /></el-form-item>
          <el-form-item label="Agent 目录"><el-input v-model="p.agent_dir" clearable /></el-form-item>
          <el-form-item v-if="!launch" label="用户Config目录"><el-input v-model="p.user_config_dir" clearable /></el-form-item>
          <el-form-item label="用户Profile目录"><el-input v-model="p.user_profile_dir" clearable /></el-form-item>
          <el-form-item v-if="launch" label="结果路径">
            <el-input v-model="extra.traj_save_path" clearable :placeholder="trajPlaceholder" />
            <div class="pt-hint">本节点的轨迹保存路径；每个节点必须不同，下游节点按它导入本节点的结果</div>
          </el-form-item>
        </el-tab-pane>

        <el-tab-pane label="Harness配置" name="harness">
          <el-form-item label="模型 Base URL"><el-input v-model="p.model_base_url" clearable /></el-form-item>
          <el-form-item v-if="launch && needKey" :label="p.harness_type === 'claude-code' ? '模型 Token' : '模型 API Key'" required>
            <KeyInput v-model="extra.model_api_key" @new-key="done => emit('new-key', { baseUrl: p.model_base_url, done })" />
          </el-form-item>
          <el-form-item v-else-if="!launch" label="模型 API Key">
            <span class="pt-hint">配置模板不保存 Key，启动任务时按节点填写或新建</span>
          </el-form-item>
          <el-form-item label="API 类型">
            <el-select v-model="p.model_api_type" clearable placeholder="留空使用模板默认值" style="width:100%">
              <el-option label="Anthropic Messages" value="anthropic-messages" />
              <el-option label="OpenAI Completions" value="openai-completions" />
              <el-option label="Anthropic（openjiuwen）" value="Anthropic" />
              <el-option label="OpenAI（openjiuwen）" value="OpenAI" />
            </el-select>
          </el-form-item>
          <el-form-item label="模型 ID"><el-input v-model="p.model_id" clearable /></el-form-item>
          <el-form-item label="Invite Code">
            <el-input v-model="p.invite_code" clearable />
            <div v-if="isMasked(p.invite_code)" class="pt-hint">已打码显示，不改就沿用原值；要换就清空后整个重填</div>
          </el-form-item>
        </el-tab-pane>

        <el-tab-pane label="用户模拟配置" name="agents">
          <div class="pt-agents-bar">
            <el-button size="small" text type="primary" @click="addAgent"><el-icon><Plus /></el-icon>添加 Agent</el-button>
          </div>
          <el-tabs v-model="agentTab" type="card" @tab-remove="removeAgent">
            <el-tab-pane v-for="(ag, idx) in p.agents || []" :key="idx" :label="ag.name || '未命名'" :name="String(idx)" :closable="!readonly">
              <el-form-item label="Agent 名称"><el-input v-model="ag.name" /></el-form-item>
              <el-form-item label="模型 Base URL"><el-input v-model="ag.base_url" clearable placeholder="需带 /v1" /></el-form-item>
              <el-form-item v-if="launch" label="模型 API Key">
                <KeyInput v-model="ag.api_key" @new-key="done => emit('new-key', { baseUrl: ag.base_url, done })" />
              </el-form-item>
              <el-form-item label="API 类型">
                <el-select v-model="ag.api" clearable style="width:100%">
                  <el-option label="OpenAI Completions" value="openai-completions" />
                  <el-option label="Anthropic Messages" value="anthropic-messages" />
                </el-select>
              </el-form-item>
              <el-form-item label="模型 ID"><el-input v-model="ag.model" clearable /></el-form-item>
              <el-form-item label="Provider"><el-input v-model="ag.provider" clearable placeholder="可选，例如 local-evaluator" /></el-form-item>
            </el-tab-pane>
          </el-tabs>
          <div v-if="!(p.agents || []).length" class="pt-hint">没有用户模拟 Agent（使用 harness 模板默认值）</div>
        </el-tab-pane>

        <el-tab-pane label="高级配置" name="advanced">
          <el-form-item label="沙箱存活时间（秒）">
            <el-input-number v-model="p.max_ttl_second" :min="1800" :max="36000" :step="600" controls-position="right" />
            <span class="pt-hint" style="margin-left:8px">留空 = 36000</span>
          </el-form-item>
          <el-form-item label="沙箱配置">
            <el-select v-model="p.sandbox_config_id" clearable placeholder="默认（不替换，用模板原样）" style="width:100%">
              <el-option v-for="sb in sandboxes" :key="sb.id" :label="sb.name + (sb.is_default ? ' (默认)' : '')" :value="sb.id" />
            </el-select>
          </el-form-item>
          <el-form-item label="镜像名称">
            <el-select v-model="p.image_name" filterable allow-create default-first-option clearable
              placeholder="缺省：该 harness 的推荐镜像" style="width:100%">
              <el-option v-for="img in images" :key="img.id" :label="img.name" :value="img.address" />
            </el-select>
          </el-form-item>
          <el-form-item v-for="b in BOOL_FIELDS" :key="b.name" :label="b.label">
            <el-radio-group :model-value="p[b.name] ?? ''" size="small" @update:model-value="v => setBool(b.name, v)">
              <el-radio-button value="">缺省（{{ b.dflt }}）</el-radio-button>
              <el-radio-button :value="true">开启</el-radio-button>
              <el-radio-button :value="false">关闭</el-radio-button>
            </el-radio-group>
          </el-form-item>
          <CodeFields :p="p" :repos="repos" />
          <el-form-item label="环境变量">
            <el-input v-model="envText" type="textarea" :rows="3" class="pt-mono" placeholder="每行一个 KEY=VALUE；名字带 KEY / TOKEN / SECRET 的值不会保存到模板" />
          </el-form-item>
        </el-tab-pane>
      </el-tabs>
    </template>

    <!-- ===== 算子：高级配置 + 规则 ===== -->
    <template v-else>
      <el-tabs v-model="tab">
        <el-tab-pane label="高级配置" name="advanced">
          <CodeFields :p="p" :repos="repos" with-entry :entry-placeholder="entryPlaceholder" />
          <el-form-item label="超时时间（秒）">
            <el-input-number v-model="p.timeout" :min="0" controls-position="right" />
            <span class="pt-hint" style="margin-left:8px">0 / 留空 = 沿用实例的脚本超时</span>
          </el-form-item>
          <el-form-item label="环境变量">
            <el-input v-model="stepEnvText" type="textarea" :rows="3" class="pt-mono" placeholder="每行一个 KEY=VALUE，只注入本步脚本进程" />
          </el-form-item>
          <el-form-item label="结论为 reject 时">
            <el-radio-group v-model="p.on_reject">
              <el-radio value="">缺省（停止）</el-radio>
              <el-radio value="stop">样本判失败，停止（P003）</el-radio>
              <el-radio value="continue">继续执行下一步</el-radio>
            </el-radio-group>
          </el-form-item>
        </el-tab-pane>
        <el-tab-pane label="规则" name="rules">
          <div v-if="!ruleFields.length" class="pt-hint">这个步骤类型没有可勾选的规则</div>
          <el-form-item v-for="r in ruleFields" :key="r.name" :label="r.label">
            <div style="width:100%">
            <el-checkbox-group v-if="r.kind === 'multi'" :model-value="ruleValue(r)" @update:model-value="v => setRule(r, v)">
              <el-checkbox v-for="o in r.options" :key="o" :value="o">{{ RULE_LABELS[o] || o }}</el-checkbox>
            </el-checkbox-group>
            <el-checkbox v-else :model-value="!!ruleValue(r)" @update:model-value="v => setRule(r, v)">开启</el-checkbox>
            <div class="pt-hint">
              {{ isRuleSet(r) ? '已设置，覆盖 input.yaml 里的同名参数' : '未设置：按 input.yaml / 脚本缺省' }}
              <span v-if="isRuleSet(r) && !readonly" class="pt-link" @click="clearRule(r)">清除</span>
            </div>
            </div>
          </el-form-item>
        </el-tab-pane>
      </el-tabs>
    </template>
  </el-form>
</template>

<script setup>
/**
 * 配置模板 / 启动页节点弹窗共用的参数表单。
 *
 * params：一份参数对象，组件**原地修改**（父组件持有，传 reactive 对象）。
 *   mode=agent：InstanceCreate 字段（四个页签 + 顶部 harness 方案）；input_version 是本节点代码仓的 input 版本。
 *   mode=operator：step 覆盖项 code_repo_id / input_version / main_python_file / timeout / step_env / rules + on_reject。
 * launch：启动页节点弹窗用，显示结果路径与 Key 输入（写进 extra / agents，模板不存 Key），隐藏数据集。
 */
import { computed, defineComponent, h, onMounted, ref, watch } from 'vue'
import { ElButton, ElFormItem, ElInput, ElOption, ElSelect } from 'element-plus'
import api from '../api'
import { useHarnessStore } from '../stores/harness'

const props = defineProps({
  params: { type: Object, required: true },
  extra: { type: Object, default: () => ({}) },   // 启动页：traj_save_path / model_api_key
  mode: { type: String, default: 'agent' },
  stepType: { type: String, default: 'reformat' },
  launch: { type: Boolean, default: false },     // 启动页节点弹窗：显示结果路径 / Key，隐藏数据集
  needKey: { type: Boolean, default: false },
  readonly: { type: Boolean, default: false },
  trajPlaceholder: { type: String, default: '' },
  entryPlaceholder: { type: String, default: '' },
})
const emit = defineEmits(['new-key'])
const harnessStore = useHarnessStore()
const p = props.params
const extra = props.extra

const tab = ref(props.mode === 'agent' ? 'obs' : 'advanced')
const agentTab = ref('0')
const schemes = ref([])
const versions = ref([])
const images = ref([])
const sandboxes = ref([])
const repos = ref([])
const stepTypes = ref([])
const short = (t) => String(t || '').replace('T', ' ').slice(5, 16)

// ---------- harness 方案 / 版本 / 镜像 ----------
async function loadSchemes() {
  try { schemes.value = await api.get('/harness-configs', { params: { harness_type: p.harness_type || 'openclaw' } }) } catch { schemes.value = [] }
}
async function loadVersions() {
  versions.value = []
  if (!p.harness_config_id) return
  try {
    const all = await api.get(`/harness-configs/${p.harness_config_id}/versions`)
    versions.value = (all || []).filter(v => v.status === 'published')
  } catch { versions.value = [] }
}
async function loadImages() {
  try { images.value = await api.get('/images', { params: { harness_type: p.harness_type || 'openclaw' } }) } catch { images.value = [] }
}
function onHarnessChange() {
  p.harness_config_id = null
  p.harness_config_version_id = null
  loadSchemes(); loadVersions(); loadImages()
}
function onSchemeChange() {
  p.harness_config_version_id = null
  loadVersions()
}

// ---------- 开关：未设置 = 用实例缺省值，所以是三态 ----------
const BOOL_FIELDS = [
  { name: 'suffix_api_keys', label: 'Key 追加沙箱后缀', dflt: '开启' },
  { name: 'proxy_enable', label: '启动本地代理', dflt: '开启' },
  { name: 'api_wait_enabled', label: '模型API轮询恢复', dflt: '开启' },
]
function setBool(name, v) {
  if (v === '') delete p[name]
  else p[name] = v
}

// ---------- agents ----------
function addAgent() {
  if (!Array.isArray(p.agents)) p.agents = []
  p.agents.push({ name: p.agents.length ? `agent${p.agents.length + 1}` : 'user_simulator', model: '', provider: '', base_url: '', api: '', invite_code: '' })
  agentTab.value = String(p.agents.length - 1)
}
function removeAgent(name) {
  const i = Number(name)
  p.agents.splice(i, 1)
  agentTab.value = String(Math.max(0, Math.min(i, p.agents.length - 1)))
}

// ---------- 环境变量（文本 <-> 结构） ----------
const envText = computed({
  get: () => (p.extra_envs || []).map(e => `${e.name}=${e.value ?? ''}`).join('\n'),
  set: (t) => {
    p.extra_envs = String(t || '').split('\n').map(l => l.trim()).filter(l => l && !l.startsWith('#'))
      .map(l => { const i = l.indexOf('='); return i > 0 ? { name: l.slice(0, i).trim(), value: l.slice(i + 1) } : { name: l, value: '' } })
  },
})
const stepEnvText = computed({
  get: () => Object.entries(p.step_env || {}).map(([k, v]) => `${k}=${v}`).join('\n'),
  set: (t) => {
    const env = {}
    String(t || '').split('\n').map(l => l.trim()).filter(l => l && !l.startsWith('#')).forEach(l => {
      const i = l.indexOf('=')
      if (i > 0) env[l.slice(0, i).trim()] = l.slice(i + 1)
    })
    p.step_env = env
  },
})

// ---------- 规则：步骤类型 params_schema 里的 enum 数组 / boolean ----------
const RULE_LABELS = { roller: 'Roller（ACTF 样本）', panguml: 'PanguML' }
const RULE_NAMES = { formats: '导出格式' }
const ruleFields = computed(() => {
  const st = stepTypes.value.find(t => t.type === props.stepType)
  const propsDef = st?.params_schema?.properties || {}
  return Object.entries(propsDef).flatMap(([name, d]) => {
    if (d.type === 'array' && d.items?.enum) return [{ name, kind: 'multi', options: d.items.enum, label: RULE_NAMES[name] || name }]
    if (d.type === 'boolean') return [{ name, kind: 'bool', label: RULE_NAMES[name] || name }]
    return []
  })
})
const isRuleSet = (r) => p.rules && Object.prototype.hasOwnProperty.call(p.rules, r.name)
const ruleValue = (r) => (isRuleSet(r) ? p.rules[r.name] : (r.kind === 'multi' ? [] : false))
function setRule(r, v) {
  p.rules = { ...(p.rules || {}), [r.name]: v }
  if (r.kind === 'multi' && !v.length) clearRule(r)
}
function clearRule(r) {
  const next = { ...(p.rules || {}) }
  delete next[r.name]
  p.rules = next
}

watch(() => p.harness_type, () => { loadImages() })

onMounted(async () => {
  harnessStore.load()
  const jobs = [
    api.get('/code-repos').then(r => { repos.value = r }).catch(() => {}),
  ]
  if (props.mode === 'agent') {
    jobs.push(loadSchemes(), loadVersions(), loadImages(),
      api.get('/sandbox-configs', { params: { enabled_only: true } }).then(r => { sandboxes.value = r }).catch(() => {}))
  } else {
    jobs.push(api.get('/pipeline-templates/step-types').then(r => { stepTypes.value = r }).catch(() => {}))
  }
  await Promise.all(jobs)
})

// ---------- 小组件：Key 输入（只写不回显） / 代码仓 + input 版本 ----------
const isMasked = (v) => { const t = String(v || '').trim(); return t === '****' || (t.length === 11 && t.slice(4, 7) === '***') }
const maskKey = (k) => (!k ? '' : k.length <= 8 ? '****' : `${k.slice(0, 4)}***${k.slice(-4)}`)

const KeyInput = defineComponent({
  props: { modelValue: { type: String, default: '' } },
  emits: ['update:modelValue', 'new-key'],
  setup(kp, { emit: kemit }) {
    const draft = ref('')
    const commit = () => {
      const v = draft.value.trim()
      if (v) { kemit('update:modelValue', v); draft.value = '' }
    }
    return () => h('div', { style: 'display:flex;gap:8px;width:100%' }, [
      kp.modelValue
        ? h(ElInput, { modelValue: maskKey(kp.modelValue), readonly: true, style: 'flex:1' })
        : h(ElInput, { modelValue: draft.value, 'onUpdate:modelValue': v => { draft.value = v }, type: 'password',
          autocomplete: 'off', placeholder: '粘贴 Key 或新建', style: 'flex:1', onBlur: commit,
          onKeyup: e => { if (e.key === 'Enter') commit() } }),
      kp.modelValue ? h(ElButton, { onClick: () => kemit('update:modelValue', '') }, () => '清除') : null,
      h(ElButton, { type: 'primary', onClick: () => kemit('new-key', key => kemit('update:modelValue', key)) }, () => '新建KEY'),
    ])
  },
})

const CodeFields = defineComponent({
  props: { p: Object, repos: Array, withEntry: Boolean, entryPlaceholder: String },
  setup(cp) {
    const inputs = ref({})
    const load = async (rid) => {
      if (!rid || inputs.value[rid]) return
      inputs.value[rid] = []
      try { inputs.value[rid] = await api.get(`/code-repos/${rid}/inputs`) } catch { delete inputs.value[rid] }
    }
    watch(() => cp.p.code_repo_id, (rid) => load(rid), { immediate: true })
    return () => {
      const rid = cp.p.code_repo_id
      const list = (rid && inputs.value[rid]) || []
      return [
        h(ElFormItem, { label: '代码仓' }, () => h(ElSelect, {
          modelValue: cp.p.code_repo_id, clearable: true, filterable: true, style: 'width:100%',
          placeholder: cp.withEntry ? '缺省：与本阶段智能体节点共用代码' : '缺省：harness 默认代码仓',
          'onUpdate:modelValue': v => { cp.p.code_repo_id = v || null; cp.p.input_version = null },
        }, () => (cp.repos || []).filter(r => r.enabled !== false).map(r =>
          h(ElOption, { key: r.id, label: `${r.name} / ${r.version}`, value: r.id })))),
        h(ElFormItem, { label: 'input.yaml 版本' }, () => h(ElSelect, {
          modelValue: cp.p.input_version, clearable: true, disabled: !rid, style: 'width:100%',
          placeholder: rid ? (list.find(v => v.is_default) ? `默认（当前 v${list.find(v => v.is_default).version}）` : '默认版本') : '先选代码仓',
          'onUpdate:modelValue': v => { cp.p.input_version = v || null },
        }, () => list.map(v => h(ElOption, { key: v.version, value: v.version,
          label: `v${v.version}${v.is_default ? '（当前默认）' : ''}${v.note ? ' · ' + v.note : ''}` })))),
        cp.withEntry ? h(ElFormItem, { label: '入口文件' }, () => h(ElInput, {
          modelValue: cp.p.main_python_file, clearable: true, placeholder: cp.entryPlaceholder || '留空 = 步骤类型的缺省入口',
          'onUpdate:modelValue': v => { cp.p.main_python_file = v },
        })) : null,
      ]
    }
  },
})
</script>

<style scoped>
.pt-form :deep(.el-tabs__content) { padding-top: 4px; }
.pt-hint { font-size: 12px; color: #999; line-height: 1.5; }
.pt-agents-bar { text-align: right; margin-bottom: 4px; }
.pt-link { color: var(--el-color-primary); cursor: pointer; margin-left: 6px; }
.pt-mono :deep(textarea) { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
</style>

<template>
  <div class="ws-page" v-loading="loading">
    <div class="ws-breadcrumb">
      <span class="link" @click="router.push('/code-repos')">代码管理</span>
      <span class="sep">/</span>
      <span>{{ repo.name || '…' }}</span>
      <span class="sep">/</span>
      <span>{{ repo.version }}</span>
    </div>
    <div class="ws-header">
      <h2>代码仓管理</h2>
      <div class="muted small">代码浏览与额外配置（input.yaml）的查看、编辑、校验和版本对比</div>
    </div>

    <div v-if="repo.id" class="ws-grid">
      <!-- ===== 左：代码仓信息 + 文件目录 ===== -->
      <div class="glass-card ws-col ws-left">
        <div class="ws-repo-head">
          <el-icon class="ws-repo-icon"><component :is="isGit ? Share : FolderOpened" /></el-icon>
          <span class="ws-repo-name" :title="repo.name">{{ repo.name }}</span>
          <el-tooltip v-if="repo.is_default" content="默认代码仓" placement="top">
            <span class="ws-star">★</span>
          </el-tooltip>
          <span class="flex-1" />
          <el-dropdown v-if="authStore.isOperator" trigger="click" @command="repoCommand">
            <el-icon class="ws-more"><MoreFilled /></el-icon>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item command="edit">编辑基本信息</el-dropdown-item>
                <el-dropdown-item v-if="isGit" command="sync" :disabled="busy !== ''">同步最新</el-dropdown-item>
                <el-dropdown-item command="download" :disabled="busy !== ''">下载并打包</el-dropdown-item>
                <el-dropdown-item command="status">刷新状态</el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
        <div class="ws-chips">
          <span class="ws-chip"><el-icon><component :is="isGit ? Share : Coin" /></el-icon>{{ isGit ? 'Git' : 'OBS' }}</span>
          <span v-if="isGit" class="ws-chip"><el-icon><Share /></el-icon>{{ repo.branch || 'main' }}</span>
          <span v-if="isGit" class="ws-chip mono" :title="repo.resolved_commit">
            最新提交：{{ repo.resolved_commit ? repo.resolved_commit.slice(0, 7) : '未同步' }}
          </span>
          <span v-if="repo.tag" class="ws-chip"><el-icon><PriceTag /></el-icon>{{ repo.tag }}</span>
          <span v-if="repo.enabled === false" class="ws-chip warn">已停用</span>
        </div>
        <div v-if="remoteHead?.behind" class="ws-hint warn">
          远端有新 commit（{{ remoteHead.remote_commit.slice(0, 7) }}），可「同步最新」
        </div>
        <div v-if="repo.description" class="ws-desc">{{ repo.description }}</div>

        <div class="ws-stats">
          <div><div class="muted small">版本</div><div class="ws-stat" :title="repo.version">{{ repo.version }}</div></div>
          <div><div class="muted small">input 版本</div><div class="ws-stat">{{ inputVersions.length }}</div></div>
          <div><div class="muted small">入口</div><div class="ws-stat mono" :title="repo.main_python_file">{{ shortName(repo.main_python_file) }}</div></div>
          <div><div class="muted small">最近更新</div><div class="ws-stat" :title="updatedAt">{{ shortTime(updatedAt) }}</div></div>
        </div>

        <div class="ws-label">当前版本</div>
        <el-select :model-value="repo.id" filterable style="width:100%" @change="id => router.push(`/code-repos/${id}`)">
          <el-option v-for="r in siblings" :key="r.id" :label="r.version" :value="r.id">
            <span>{{ r.version }}</span>
            <span v-if="r.is_default" style="color:#f59e0b;margin-left:4px">★</span>
            <span class="muted small" style="float:right">{{ r.tag || '' }}</span>
          </el-option>
        </el-select>
        <div class="muted small" style="margin-top:4px">同名代码仓的其他版本；版本是独立的记录，互不影响</div>

        <div class="ws-tree-head">
          <span class="ws-label" style="margin:0">文件目录</span>
          <span class="flex-1" />
          <el-tooltip content="刷新" placement="top">
            <el-icon class="ws-icon-btn" @click="reloadTree"><Refresh /></el-icon>
          </el-tooltip>
        </div>
        <el-input v-model="fileQuery" size="small" clearable placeholder="搜索已展开的文件" :prefix-icon="Search" />
        <div class="ws-tree">
          <div v-if="treeError" class="ws-empty">
            <div>{{ treeError }}</div>
            <el-button v-if="authStore.isOperator" size="small" type="primary" plain style="margin-top:8px"
              :loading="busy === 'download'" @click="download">下载并打包</el-button>
          </div>
          <el-tree v-else :key="treeKey" ref="treeRef" lazy :load="loadNode" node-key="path" :props="treeProps"
            :filter-node-method="filterNode" :expand-on-click-node="true" highlight-current
            :current-node-key="currentFile?.path" @node-click="onNodeClick">
            <template #default="{ data }">
              <span class="ws-node" :class="{ active: currentFile?.path === data.path }">
                <el-icon :class="data.is_dir ? 'ic-dir' : 'ic-file'">
                  <component :is="data.is_dir ? Folder : fileIcon(data.name)" />
                </el-icon>
                <span>{{ data.name }}</span>
              </span>
            </template>
          </el-tree>
        </div>
      </div>

      <!-- ===== 中：文件内容 ===== -->
      <div class="glass-card ws-col ws-mid">
        <template v-if="currentFile">
          <div class="ws-file-head">
            <el-icon><component :is="fileIcon(currentFile.path)" /></el-icon>
            <span class="mono ws-file-path">{{ currentFile.path }}</span>
            <el-tag v-if="currentFile.path === repo.main_python_file" size="small" type="success" effect="plain">入口</el-tag>
            <span class="flex-1" />
            <span class="muted small">{{ fmtSize(currentFile.size) }}<template v-if="!currentFile.binary"> · {{ fileLines.length }} 行</template></span>
            <el-tooltip content="复制内容" placement="top">
              <el-icon v-if="!currentFile.binary" class="ws-icon-btn" @click="copy(currentFile.content)"><CopyDocument /></el-icon>
            </el-tooltip>
          </div>
          <div v-if="currentFile.truncated" class="ws-hint warn">文件超过 512 KB，只显示开头部分</div>
          <div v-if="currentFile.binary" class="ws-empty">二进制文件，不展示内容</div>
          <div v-else class="ws-code" v-loading="fileLoading">
            <div v-for="(l, i) in fileLines" :key="i" class="ws-code-line">
              <span class="ln">{{ i + 1 }}</span>
              <span v-if="isYamlFile(currentFile.path)" class="txt" v-html="hlYaml(l)" />
              <span v-else class="txt">{{ l || ' ' }}</span>
            </div>
          </div>
        </template>
        <div v-else class="ws-empty ws-empty-big">
          <el-icon :size="36"><Document /></el-icon>
          <div>{{ treeError ? '代码尚未下载到平台' : '在左侧文件目录中选择文件查看' }}</div>
        </div>
      </div>

      <!-- ===== 右：Extra 配置 / input.yaml ===== -->
      <div class="glass-card ws-col ws-right">
        <div class="ws-cfg-head">
          <el-icon><Document /></el-icon>
          <b>Extra 配置 / input.yaml</b>
          <span class="flex-1" />
          <el-select v-if="inputVersions.length && !editing" v-model="curVersion" size="small" style="width:130px">
            <el-option v-for="v in inputVersions" :key="v.version" :value="v.version"
              :label="`v${v.version}${v.is_default ? '（默认）' : ''}`" />
          </el-select>
        </div>
        <div class="ws-cfg-actions">
          <template v-if="authStore.isOperator && !editing">
            <el-button size="small" @click="startEdit(!!curInput)">
              <el-icon><EditPen /></el-icon>{{ curInput ? '基于此版本编辑' : '新建版本' }}
            </el-button>
            <el-button v-if="curInput && !curInput.is_default" size="small" @click="setDefault">设为默认</el-button>
          </template>
          <span class="flex-1" />
          <el-button size="small" type="primary" :loading="validating" :disabled="!editing && !curInput" @click="validate()">
            <el-icon><CircleCheck /></el-icon>校验配置
          </el-button>
        </div>
        <el-alert v-if="validation" :type="validation.ok ? 'success' : 'error'" :closable="true" show-icon
          class="ws-validate" @close="validation = null"
          :title="validation.ok ? `校验通过：${validation.keys.length} 个参数，流水线步骤可以使用` : '校验未通过'"
          :description="validation.ok ? '' : validation.error" />

        <el-tabs v-model="cfgTab" class="ws-cfg-tabs">
          <el-tab-pane label="配置预览" name="preview">
            <!-- 编辑：另存为新版本 -->
            <template v-if="editing">
              <div class="ws-sub-title">
                {{ editBase ? `基于 v${editBase} 编辑` : '新建版本' }}
                <span class="muted small">保存后成为 v{{ nextVersion }}，已存版本不可修改</span>
              </div>
              <el-input v-model="draft.content" type="textarea" :rows="18" class="mono-input"
                placeholder="YAML 键值映射，例如：&#10;formats: [roller, panguml]" />
              <el-input v-model="draft.note" size="small" maxlength="200" placeholder="备注（可选），例如：加上 panguml 格式"
                style="margin-top:8px" />
              <div class="ws-edit-actions">
                <el-checkbox v-model="draft.set_default">保存后设为默认版本</el-checkbox>
                <span class="flex-1" />
                <el-button size="small" @click="editing = false">取消</el-button>
                <el-button size="small" type="primary" :loading="saving" @click="save">保存为新版本</el-button>
              </div>
            </template>
            <template v-else-if="curInput">
              <div class="ws-box">
                <div class="ws-box-title"><el-icon><Tickets /></el-icon>配置概览</div>
                <table class="ws-kv">
                  <tr>
                    <th>版本</th>
                    <td>v{{ curInput.version }}
                      <el-tag v-if="curInput.is_default" size="small" type="success" effect="plain">默认</el-tag>
                    </td>
                    <th>参数</th><td>{{ topKeys.length }} 个</td>
                  </tr>
                  <tr>
                    <th>创建者</th><td>{{ curInput.created_by || '—' }}</td>
                    <th>创建时间</th><td>{{ shortTime(curInput.created_at) }}</td>
                  </tr>
                  <tr><th>备注</th><td colspan="3">{{ curInput.note || '—' }}</td></tr>
                  <tr><th>传给脚本</th><td colspan="3" class="mono">HIVE_EXTRA_CONFIG=_steps/&lt;阶段&gt;/attempt-NNN/extra_config.yaml</td></tr>
                </table>
              </div>
              <div class="ws-box">
                <div class="ws-box-title">
                  <el-icon><Document /></el-icon>input.yaml
                  <span class="flex-1" />
                  <el-tag size="small" type="info" effect="plain">YAML</el-tag>
                  <span class="muted small">行 1-{{ inputLines.length }}</span>
                  <el-icon class="ws-icon-btn" @click="copy(curInput.content)"><CopyDocument /></el-icon>
                </div>
                <div class="ws-code ws-code-yaml" v-loading="inputLoading">
                  <div v-for="(l, i) in inputLines" :key="i" class="ws-code-line">
                    <span class="ln">{{ i + 1 }}</span>
                    <span class="txt" v-html="hlYaml(l)" />
                  </div>
                </div>
              </div>
            </template>
            <div v-else class="ws-empty">
              这份代码还没有 input.yaml。{{ authStore.isOperator ? '点「新建版本」添加。' : '' }}
              <div class="muted small" style="margin-top:6px">
                流水线模板为每步选「代码 + input 版本」，执行时内容写成文件，路径通过环境变量 HIVE_EXTRA_CONFIG 交给脚本，同时解析成 input.json 的 step.params
              </div>
            </div>
          </el-tab-pane>

          <el-tab-pane label="参数说明" name="params">
            <div v-if="!validation && !validating" class="ws-empty">点「校验配置」解析参数</div>
            <template v-else-if="validation">
              <div class="ws-sub-title">顶层参数</div>
              <el-table :data="paramRows" size="small" border empty-text="没有参数">
                <el-table-column prop="key" label="参数" min-width="110">
                  <template #default="{row}"><span class="mono">{{ row.key }}</span></template>
                </el-table-column>
                <el-table-column prop="type" label="类型" width="70" />
                <el-table-column prop="value" label="值" min-width="120" show-overflow-tooltip>
                  <template #default="{row}"><span class="mono">{{ row.value }}</span></template>
                </el-table-column>
                <el-table-column prop="comment" label="说明（取自注释）" min-width="120" show-overflow-tooltip />
              </el-table>
              <div class="ws-sub-title" style="margin-top:14px">流水线步骤识别的参数</div>
              <div v-for="s in validation.steps" :key="s.type" class="ws-step-param">
                <div>
                  <b>{{ s.label }}</b>
                  <el-tag v-if="s.error" size="small" type="danger" effect="plain">不合法</el-tag>
                  <el-tag v-else-if="s.used.length" size="small" type="success" effect="plain">已提供 {{ s.used.join(', ') }}</el-tag>
                  <el-tag v-else size="small" type="info" effect="plain">未提供（用缺省）</el-tag>
                </div>
                <div v-for="(spec, k) in s.params" :key="k" class="muted small mono">{{ k }}：{{ schemaText(spec) }}</div>
                <div v-if="s.error" class="ws-err small">{{ s.error }}</div>
              </div>
              <div class="muted small" style="margin-top:8px">其余参数平台不解析，原样交给脚本（HIVE_EXTRA_CONFIG 指向的文件 / step.params）</div>
            </template>
          </el-tab-pane>

          <el-tab-pane label="版本对比" name="diff" :disabled="inputVersions.length < 2">
            <div class="ws-diff-bar">
              <el-select v-model="diffA" size="small" style="width:110px">
                <el-option v-for="v in inputVersions" :key="v.version" :value="v.version" :label="`v${v.version}`" />
              </el-select>
              <span class="muted">→</span>
              <el-select v-model="diffB" size="small" style="width:110px">
                <el-option v-for="v in inputVersions" :key="v.version" :value="v.version" :label="`v${v.version}`" />
              </el-select>
              <span class="flex-1" />
              <template v-if="diff">
                <span class="add-n">+{{ diff.added }}</span>
                <span class="del-n">-{{ diff.removed }}</span>
              </template>
            </div>
            <DiffView v-if="diff" :lines="diff.lines" />
          </el-tab-pane>
        </el-tabs>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import {
  CircleCheck, Coin, CopyDocument, Document, EditPen, Folder, FolderOpened, MoreFilled, PriceTag,
  Refresh, Search, Share, Tickets,
} from '@element-plus/icons-vue'
import api from '../api'
import { useAuthStore } from '../stores/auth'
import { copyText } from '../utils/clipboard'
import DiffView from '../components/DiffView.vue'

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()

const loading = ref(false)
const busy = ref('')
const repo = ref({})
const allRepos = ref([])
const remoteHead = ref(null)
const isGit = computed(() => (repo.value.source_type || 'obs') === 'git')
const siblings = computed(() => {
  const list = allRepos.value.filter(r => r.name === repo.value.name)
  return list.length ? list : [repo.value]
})
const updatedAt = computed(() => repo.value.synced_at || repo.value.created_at || '')

const shortName = (p) => (p || '—').split('/').pop()
const shortTime = (t) => (t || '—').replace('T', ' ').slice(0, 16)
const fmtSize = (n) => n >= 1024 * 1024 ? `${(n / 1024 / 1024).toFixed(1)} MB` : n >= 1024 ? `${(n / 1024).toFixed(1)} KB` : `${n || 0} B`
const isYamlFile = (p) => /\.ya?ml$/i.test(p || '')
const fileIcon = () => Document

async function copy(text) {
  try {
    await copyText(text)
    ElMessage.success('已复制')
  } catch {
    ElMessage.warning('复制失败，请手动选择复制')
  }
}

// ---------- YAML 高亮：先转义再包 span，v-html 只会看到转义后的文本 ----------
const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
function hlValue(v) {
  if (!v) return ''
  const t = v.trim()
  if (/^(["']).*\1$/.test(t)) return v.replace(t, `<span class="y-str">${esc(t)}</span>`)
  if (/^(true|false|null|~|-?\d+(\.\d+)?)$/i.test(t)) return v.replace(t, `<span class="y-lit">${esc(t)}</span>`)
  return esc(v)
}
function splitComment(line) {
  let s = false, d = false
  for (let i = 0; i < line.length; i++) {
    const c = line[i]
    if (c === "'" && !d) s = !s
    else if (c === '"' && !s) d = !d
    else if (c === '#' && !s && !d && (i === 0 || /\s/.test(line[i - 1]))) return [line.slice(0, i), line.slice(i)]
  }
  return [line, '']
}
function hlYaml(line) {
  if (!line) return ' '
  const [code, comment] = splitComment(line)
  const m = code.match(/^(\s*(?:-\s+)?)([^\s:#'"][^:#]*?|"[^"]*"|'[^']*')(\s*:)(\s.*|)$/)
  let html
  if (m) html = esc(m[1]) + `<span class="y-key">${esc(m[2])}</span>` + esc(m[3]) + hlValue(m[4])
  else {
    const li = code.match(/^(\s*-\s+)(.*)$/)
    html = li ? esc(li[1]) + hlValue(li[2]) : hlValue(code)
  }
  return html + (comment ? `<span class="y-cmt">${esc(comment)}</span>` : '')
}

// ---------- 代码仓 ----------
async function loadRepo() {
  const id = route.params.id
  loading.value = true
  try {
    repo.value = await api.get(`/code-repos/${id}`)
  } finally {
    loading.value = false
  }
  remoteHead.value = null
  if (isGit.value) api.get(`/code-repos/${id}/remote-head`).then(r => { remoteHead.value = r }).catch(() => {})
}

function repoCommand(cmd) {
  if (cmd === 'edit') router.push({ path: '/code-repos', query: { edit: repo.value.id } })
  else if (cmd === 'sync') syncRepo()
  else if (cmd === 'download') download()
  else if (cmd === 'status') checkStatus()
}

async function syncRepo() {
  busy.value = 'sync'
  try {
    const res = await api.post(`/code-repos/${repo.value.id}/sync`)
    ElMessage[res.updated ? 'success' : 'info'](res.message)
    await loadRepo()
    reloadTree()
  } catch { /* 全局拦截器已提示 */ } finally {
    busy.value = ''
  }
}

async function download() {
  busy.value = 'download'
  try {
    const res = await api.post(`/code-repos/${repo.value.id}/download`)
    ElMessage.success(res.already_exists ? '已打包，无需重复下载' : '下载并打包成功')
    reloadTree()
  } catch { /* 全局拦截器已提示 */ } finally {
    busy.value = ''
  }
}

async function checkStatus() {
  const st = await api.get(`/code-repos/${repo.value.id}/status`)
  ElMessage.info(st.packaged ? `已打包：${st.tar_path}` : st.downloaded ? '已下载未打包' : '尚未下载')
}

// ---------- 文件目录 ----------
const treeRef = ref(null)
const treeKey = ref(0)
const treeError = ref('')
const fileQuery = ref('')
const currentFile = ref(null)
const fileLoading = ref(false)
const treeProps = { label: 'name', isLeaf: (d) => !d.is_dir }
const fileLines = computed(() => (currentFile.value?.content || '').replace(/\n$/, '').split('\n'))

async function loadNode(node, resolve) {
  const path = node.level === 0 ? '' : node.data.path
  try {
    const res = await api.get(`/code-repos/${repo.value.id}/files`, { params: { path }, silent: true })
    if (node.level === 0) treeError.value = ''
    resolve(res.items || [])
  } catch (e) {
    if (node.level === 0) treeError.value = e?.response?.data?.detail || '读取文件目录失败'
    resolve([])
  }
}
function reloadTree() {
  treeError.value = ''
  treeKey.value++
}
const filterNode = (q, data) => !q || data.name.toLowerCase().includes(q.toLowerCase())
watch(fileQuery, (q) => treeRef.value?.filter(q))

function onNodeClick(data) {
  if (!data.is_dir) openFile(data.path)
}
async function openFile(path) {
  fileLoading.value = true
  try {
    currentFile.value = await api.get(`/code-repos/${repo.value.id}/file`, { params: { path }, silent: true })
  } catch (e) {
    if (currentFile.value?.path !== path) currentFile.value = null
  } finally {
    fileLoading.value = false
  }
}

// ---------- input.yaml 版本 ----------
const inputVersions = ref([])
const curVersion = ref(null)
const curInput = ref(null)
const inputLoading = ref(false)
const inputLines = computed(() => (curInput.value?.content || '').replace(/\n$/, '').split('\n'))
const nextVersion = computed(() => inputVersions.value.reduce((m, v) => Math.max(m, v.version), 0) + 1)
const cfgTab = ref('preview')
const editing = ref(false)
const editBase = ref(null)
const draft = ref({ content: '', note: '', set_default: true })
const saving = ref(false)
const validating = ref(false)
const validation = ref(null)
const diffA = ref(null)
const diffB = ref(null)
const diff = ref(null)

async function loadInputs(select) {
  inputVersions.value = await api.get(`/code-repos/${repo.value.id}/inputs`).catch(() => [])
  const def = inputVersions.value.find(v => v.is_default) || inputVersions.value[0]
  curVersion.value = select ?? def?.version ?? null
  if (inputVersions.value.length >= 2) {
    diffB.value = inputVersions.value[0].version
    diffA.value = inputVersions.value[1].version
  }
  if (!curVersion.value) curInput.value = null
}

watch(curVersion, async (v) => {
  validation.value = null
  if (!v) { curInput.value = null; return }
  inputLoading.value = true
  try {
    const full = await api.get(`/code-repos/${repo.value.id}/inputs/${v}`)
    if (curVersion.value === v) curInput.value = full
  } finally {
    inputLoading.value = false
  }
  if (cfgTab.value === 'params') validate(true)
})
watch(cfgTab, (t) => { if (t === 'params' && !validation.value && (editing.value || curInput.value)) validate(true) })
watch([diffA, diffB], async ([a, b]) => {
  diff.value = null
  if (!a || !b) return
  diff.value = await api.get(`/code-repos/${repo.value.id}/inputs-diff`, { params: { a, b } }).catch(() => null)
})

const topKeys = computed(() => inputLines.value.filter(l => /^[^\s#-][^:]*:/.test(l)))

// 参数说明：键的注释取同一行的行尾注释，没有就取紧挨着的上方注释行
function commentsOf(text) {
  const out = {}
  let pending = []
  for (const line of (text || '').split('\n')) {
    if (/^\s*#/.test(line)) { pending.push(line.replace(/^\s*#\s?/, '')); continue }
    const m = line.match(/^([^\s#-][^:]*?)\s*:/)
    if (m) {
      const [, comment] = splitComment(line)
      out[m[1].replace(/^["']|["']$/g, '')] = comment ? comment.replace(/^#\s?/, '') : pending.join(' ')
    }
    if (!/^\s/.test(line)) pending = []
  }
  return out
}
const paramRows = computed(() => {
  const text = editing.value ? draft.value.content : curInput.value?.content
  const comments = commentsOf(text)
  return (validation.value?.keys || []).map(k => ({
    key: k.key,
    type: { list: '列表', dict: '映射', str: '字符串', int: '整数', float: '小数', bool: '布尔', NoneType: '空' }[k.type] || k.type,
    value: typeof k.value === 'object' ? JSON.stringify(k.value) : String(k.value),
    comment: comments[k.key] || '',
  }))
})
function schemaText(spec) {
  if (spec.type === 'array' && spec.items?.enum) return `列表，取值 ${spec.items.enum.join(' / ')}`
  if (spec.enum) return `取值 ${spec.enum.join(' / ')}`
  return { string: '字符串', integer: '整数', number: '数字', boolean: '布尔', array: '列表', object: '映射' }[spec.type] || (spec.type || '任意')
}

async function validate(quiet = false) {
  const content = editing.value ? draft.value.content : curInput.value?.content
  if (content == null) return
  validating.value = true
  try {
    validation.value = await api.post(`/code-repos/${repo.value.id}/inputs/validate`, { content })
    if (!quiet && validation.value.ok) ElMessage.success('校验通过')
  } finally {
    validating.value = false
  }
}

function startEdit(fromCurrent) {
  editBase.value = fromCurrent ? curInput.value.version : null
  draft.value = { content: fromCurrent ? curInput.value.content || '' : '', note: '', set_default: true }
  validation.value = null
  editing.value = true
  cfgTab.value = 'preview'
}

async function save() {
  if (!draft.value.content.trim()) { ElMessage.warning('内容不能为空'); return }
  saving.value = true
  try {
    // 先按步骤 schema 校验：不合法时提示但允许保存（参数可能只给脚本自己用）
    await validate(true)
    if (validation.value && !validation.value.ok && validation.value.keys.length === 0) return  // YAML 本身不合法
    const res = await api.post(`/code-repos/${repo.value.id}/inputs`, draft.value)
    ElMessage.success(`已保存为 v${res.version}${res.is_default ? '（默认）' : ''}`)
    editing.value = false
    await loadInputs(res.version)
    if (res.is_default) repo.value.default_input_version = res.version
  } finally {
    saving.value = false
  }
}

async function setDefault() {
  const v = curInput.value.version
  await api.patch(`/code-repos/${repo.value.id}`, { default_input_version: v })
  ElMessage.success(`默认版本已改为 v${v}（已建实例不受影响）`)
  repo.value.default_input_version = v
  await loadInputs(v)
  curInput.value = { ...curInput.value, is_default: true }
}

// ---------- 加载 ----------
async function loadAll() {
  currentFile.value = null
  editing.value = false
  validation.value = null
  cfgTab.value = 'preview'
  await loadRepo()
  reloadTree()
  await loadInputs()
  if (repo.value.main_python_file) openFile(repo.value.main_python_file)
}

watch(() => route.params.id, (id, old) => { if (id && id !== old) loadAll() })
onMounted(() => {
  loadAll()
  api.get('/code-repos').then(list => { allRepos.value = list || [] }).catch(() => {})
})
</script>

<style scoped>
.ws-breadcrumb { font-size: 13px; color: var(--text-muted); margin-bottom: 6px; }
.ws-breadcrumb .link { cursor: pointer; }
.ws-breadcrumb .link:hover { color: var(--accent-purple); }
.ws-breadcrumb .sep { margin: 0 6px; }
.ws-header { margin-bottom: 14px; }
.ws-header h2 { color: var(--text-primary); font-size: 22px; font-weight: 700; margin-bottom: 4px; }
.ws-grid { display: grid; grid-template-columns: 290px minmax(0, 1fr) 460px; gap: 12px;
  height: calc(100vh - 190px); min-height: 560px; min-width: 1180px; }
.ws-col { padding: 14px; overflow: hidden; display: flex; flex-direction: column; min-height: 0; }
.flex-1 { flex: 1; }
.muted { color: var(--text-muted); }
.small { font-size: 12px; }
.mono { font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace); }

/* 左栏 */
.ws-left { overflow-y: auto; }
.ws-repo-head { display: flex; align-items: center; gap: 6px; }
.ws-repo-icon { font-size: 18px; color: var(--accent-purple); }
.ws-repo-name { font-weight: 700; font-size: 16px; color: var(--text-primary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ws-star { color: #f59e0b; }
.ws-more { cursor: pointer; color: var(--text-muted); font-size: 16px; }
.ws-chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }
.ws-chip { display: inline-flex; align-items: center; gap: 3px; font-size: 12px; padding: 2px 8px; border-radius: 6px;
  background: var(--bg-hover); border: 1px solid var(--border-color); color: var(--text-secondary); }
.ws-chip.warn { color: #b45309; background: #fffbeb; border-color: #fde68a; }
.ws-hint { font-size: 12px; margin-top: 8px; }
.ws-hint.warn { color: #b45309; }
.ws-desc { font-size: 13px; color: var(--text-secondary); margin-top: 10px; white-space: pre-line; line-height: 1.5;
  display: -webkit-box; -webkit-line-clamp: 4; -webkit-box-orient: vertical; overflow: hidden; }
.ws-stats { display: grid; grid-template-columns: 1fr 1fr; gap: 10px 12px; margin: 14px 0; padding: 10px 0;
  border-top: 1px solid var(--border-color-light); border-bottom: 1px solid var(--border-color-light); }
.ws-stat { font-weight: 600; font-size: 13px; color: var(--text-primary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ws-label { font-size: 13px; font-weight: 600; color: var(--text-primary); margin: 4px 0 6px; }
.ws-tree-head { display: flex; align-items: center; margin: 16px 0 6px; }
.ws-icon-btn { cursor: pointer; color: var(--text-muted); }
.ws-icon-btn:hover { color: var(--accent-purple); }
.ws-tree { margin-top: 8px; flex: 1; min-height: 160px; }
.ws-node { display: inline-flex; align-items: center; gap: 5px; font-size: 13px; }
.ws-node.active { color: var(--accent-purple); font-weight: 600; }
.ic-dir { color: #3b82f6; }
.ic-file { color: var(--text-muted); }

/* 中栏 */
.ws-file-head { display: flex; align-items: center; gap: 6px; padding-bottom: 10px; border-bottom: 1px solid var(--border-color-light); }
.ws-file-path { font-size: 13px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ws-code { flex: 1; overflow: auto; font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-size: 12.5px; line-height: 1.65; margin-top: 8px; }
.ws-code-line { display: flex; white-space: pre; }
.ws-code-line .ln { width: 44px; flex-shrink: 0; text-align: right; padding-right: 12px; color: var(--text-muted); user-select: none; }
.ws-code-line .txt { flex: 1; }
.ws-empty { padding: 24px 8px; text-align: center; color: var(--text-muted); font-size: 13px; }
.ws-empty-big { flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 10px; }

/* 右栏 */
.ws-cfg-head { display: flex; align-items: center; gap: 6px; font-size: 15px; color: var(--text-primary); }
.ws-cfg-actions { display: flex; align-items: center; gap: 6px; margin-top: 10px; }
.ws-cfg-actions :deep(.el-icon) { margin-right: 3px; }
.ws-validate { margin-top: 8px; }
.ws-cfg-tabs { flex: 1; min-height: 0; display: flex; flex-direction: column; margin-top: 4px; }
.ws-cfg-tabs :deep(.el-tabs__content) { flex: 1; overflow-y: auto; }
.ws-box { border: 1px solid var(--border-color); border-radius: var(--radius-sm); padding: 10px; margin-bottom: 10px; }
.ws-box-title { display: flex; align-items: center; gap: 6px; font-weight: 600; font-size: 13px; margin-bottom: 8px; }
.ws-kv { width: 100%; border-collapse: collapse; font-size: 12px; }
.ws-kv th, .ws-kv td { border: 1px solid var(--border-color-light); padding: 5px 8px; text-align: left; }
.ws-kv th { background: var(--bg-hover); color: var(--text-secondary); font-weight: 500; width: 64px; white-space: nowrap; }
.ws-code-yaml { max-height: none; margin-top: 0; }
.ws-sub-title { font-weight: 600; font-size: 13px; margin-bottom: 8px; display: flex; gap: 8px; align-items: baseline; }
.ws-edit-actions { display: flex; align-items: center; gap: 8px; margin-top: 8px; }
.mono-input :deep(textarea) { font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace); font-size: 12px; }
.ws-step-param { border: 1px solid var(--border-color-light); border-radius: 6px; padding: 8px; margin-bottom: 6px; }
.ws-step-param > div:first-child { display: flex; gap: 6px; align-items: center; margin-bottom: 4px; font-size: 13px; }
.ws-err { color: var(--danger); margin-top: 4px; }
.ws-diff-bar { display: flex; align-items: center; gap: 8px; margin-bottom: 8px; }
.add-n { color: #16a34a; font-weight: 600; font-size: 12px; }
.del-n { color: #dc2626; font-weight: 600; font-size: 12px; }

:deep(.y-key) { color: #7c3aed; }
:deep(.y-str) { color: #0f766e; }
:deep(.y-lit) { color: #c2410c; }
:deep(.y-cmt) { color: #94a3b8; font-style: italic; }
</style>

<template>
  <el-container style="min-height: 100vh">
    <el-aside width="240px" class="sidebar">
      <div class="logo">
        <span class="logo-text">Hive Platform</span>
      </div>
      <el-menu :default-active="activeMenu" router class="sidebar-menu">
        <template v-if="showFullPipelineGroup">
          <div class="menu-group-label">全链路批跑</div>
          <el-menu-item index="/qc-submit">
            <el-icon><EditPen /></el-icon>
            <span>批跑录入与审批</span>
          </el-menu-item>
        </template>
        <div class="menu-group-label">HIVE 调度与资产</div>
        <el-menu-item index="/dashboard">
          <el-icon><Monitor /></el-icon>
          <span>任务管理</span>
        </el-menu-item>
        <el-menu-item index="/batch">
          <el-icon><Histogram /></el-icon>
          <span>批量实验</span>
        </el-menu-item>
        <el-menu-item v-if="authStore.isOperator" index="/analytics">
          <el-icon><DataAnalysis /></el-icon>
          <span>资源看板</span>
        </el-menu-item>
        <el-menu-item v-if="authStore.isOperator" index="/queues">
          <el-icon><List /></el-icon>
          <span>队列管理</span>
        </el-menu-item>
        <el-menu-item index="/registrations">
          <el-icon><Document /></el-icon>
          <span>数据集管理</span>
        </el-menu-item>
        <el-menu-item index="/issues">
          <el-icon><Notebook /></el-icon>
          <span>问题单</span>
        </el-menu-item>
        <el-menu-item index="/wiki">
          <el-icon><Reading /></el-icon>
          <span>文档中心</span>
        </el-menu-item>
        <el-menu-item index="/config-templates">
          <el-icon><Setting /></el-icon>
          <span>配置模板</span>
        </el-menu-item>
        <el-menu-item index="/harness-configs">
          <el-icon><Files /></el-icon>
          <span>Harness配置</span>
        </el-menu-item>
        <el-menu-item v-if="authStore.isOperator" index="/sandbox-configs">
          <el-icon><Grid /></el-icon>
          <span>沙箱配置</span>
        </el-menu-item>
        <el-menu-item v-if="authStore.isOperator" index="/images">
          <el-icon><Box /></el-icon>
          <span>镜像管理</span>
        </el-menu-item>
        <el-menu-item v-if="authStore.isOperator" index="/code-repos">
          <el-icon><FolderOpened /></el-icon>
          <span>代码管理</span>
        </el-menu-item>
        <el-menu-item index="/changelog">
          <el-icon><Notebook /></el-icon>
          <span>版本更新日志</span>
        </el-menu-item>
        <el-menu-item index="/settings">
          <el-icon><Tools /></el-icon>
          <span>系统设置</span>
        </el-menu-item>
        <el-menu-item v-if="authStore.isAdmin" index="/users">
          <el-icon><User /></el-icon>
          <span>用户管理</span>
        </el-menu-item>
      </el-menu>
      <div v-if="externalTools.length" class="external-tools">
        <div class="menu-group-label">只读外围工具</div>
        <a
          v-for="tool in externalTools"
          :key="tool.key"
          class="external-tool-link"
          :href="tool.url"
          target="_blank"
          rel="noopener noreferrer"
          :title="tool.description"
        >
          <el-icon><Link /></el-icon>
          <span>{{ tool.label }}</span>
        </a>
      </div>
    </el-aside>
    <el-container>
      <el-header class="topbar">
        <div class="topbar-links">
          <template v-for="tool in externalTools" :key="tool.key">
            <a
              class="topbar-tool-chip"
              :href="tool.url"
              target="_blank"
              rel="noopener noreferrer"
              :title="tool.description"
            >
              {{ tool.label }} ↗
            </a>
          </template>
        </div>
        <div class="topbar-actions">
          <router-link v-if="appVersion" to="/changelog" class="version-chip" title="查看版本更新日志">
            {{ appVersionTag }}
          </router-link>
          <NotificationBell />
          <!-- 角色 / 用户名 / 改密码 / API Key / 退出统一收进头像下拉。
               原先五件东西平铺在 topbar 上，宽度一窄就挤成一排小字。 -->
          <el-dropdown trigger="click" placement="bottom-end">
            <span class="avatar-trigger">
              <el-avatar :size="32" class="user-avatar">{{ avatarText }}</el-avatar>
              <span class="username">{{ authStore.username }}</span>
              <el-icon class="caret"><ArrowDown /></el-icon>
            </span>
            <template #dropdown>
              <el-dropdown-menu>
                <div class="dropdown-head">
                  <div class="dropdown-name">{{ authStore.username }}</div>
                  <span class="role-badge" :class="'role-' + authStore.role">{{ roleLabel }}</span>
                </div>
                <el-dropdown-item divided @click="openKeyDialog">
                  <el-icon><Key /></el-icon> API Key
                </el-dropdown-item>
                <el-dropdown-item @click="pwdVisible = true">
                  <el-icon><Lock /></el-icon> 修改密码
                </el-dropdown-item>
                <el-dropdown-item divided @click="logout">
                  <el-icon><SwitchButton /></el-icon> 退出登录
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
      </el-header>
      <el-main class="main-content" :class="{ 'main-content-flush': isFullBleed }">
        <router-view />
      </el-main>
    </el-container>

    <!-- 每人一把：没有则「生成」，有则显示元信息 + 「重新生成」/「吊销」。
         明文只在生成响应里回一次，所以 newKey 只存在内存，关窗即丢。 -->
    <el-dialog v-model="keyVisible" title="API Key（脚本提交任务用）" width="560px" destroy-on-close>
      <el-alert type="info" :closable="false" show-icon style="margin-bottom:12px">
        用于在脚本/CI 里调 <code>POST /openapi/v1/tasks</code> 提交任务。
        用它建的实例，创建人记的就是你。每人同时只有一把有效 key。
      </el-alert>

      <div v-if="newKey" style="margin-bottom:12px">
        <el-alert type="warning" :closable="false" show-icon
          title="明文只显示这一次，请立即复制保存" style="margin-bottom:8px" />
        <el-input v-model="newKey" readonly>
          <template #append>
            <el-button @click="copyKey">复制</el-button>
          </template>
        </el-input>
      </div>

      <el-descriptions v-if="keyInfo" :column="1" border size="small">
        <el-descriptions-item label="前缀">{{ keyInfo.key_prefix }}…</el-descriptions-item>
        <el-descriptions-item label="权限">{{ keyInfo.scopes }}</el-descriptions-item>
        <el-descriptions-item label="创建时间">{{ keyInfo.created_at || '—' }}</el-descriptions-item>
        <el-descriptions-item label="最近使用">{{ keyInfo.last_used_at || '从未使用' }}</el-descriptions-item>
      </el-descriptions>
      <el-empty v-else-if="!keyLoading && !newKey" description="你还没有 API Key" :image-size="60" />

      <template #footer>
        <el-button @click="keyVisible = false">关闭</el-button>
        <el-button v-if="keyInfo" type="danger" plain @click="revokeKey" :loading="keyLoading">吊销</el-button>
        <el-button type="primary" @click="genKey" :loading="keyLoading">
          {{ keyInfo ? '重新生成' : '生成' }}
        </el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="pwdVisible" title="修改密码" width="420px" destroy-on-close>
      <el-form :model="pwdForm" label-width="80px" @submit.prevent>
        <el-form-item label="原密码" required>
          <el-input v-model="pwdForm.old_password" type="password" show-password />
        </el-form-item>
        <el-form-item label="新密码" required>
          <el-input v-model="pwdForm.new_password" type="password" placeholder="至少4个字符" show-password />
        </el-form-item>
        <el-form-item label="确认" required>
          <el-input v-model="pwdForm.confirm" type="password" show-password />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="pwdVisible = false">取消</el-button>
        <el-button type="primary" @click="submitPwd" :loading="pwdLoading">确定</el-button>
      </template>
    </el-dialog>
  </el-container>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import api from '../api'
import { copyText } from '../utils/clipboard'
import { resolveActiveMenu, resolveRouteGuard, shouldShowFullPipelineGroup } from '../utils/navigationHelpers'
import { useAuthStore } from '../stores/auth'
import { useHarnessStore } from '../stores/harness'
import { useNotificationStore } from '../stores/notification'
import NotificationBell from '../components/NotificationBell.vue'

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()
const harnessStore = useHarnessStore()
const notificationStore = useNotificationStore()

const roleLabel = computed(() => {
  const map = { admin: '管理员', operator: '运行者', viewer: '浏览者' }
  return map[authStore.role] || '浏览者'
})

// 头像里放用户名首字（中文取第一个汉字，英文/数字取首字母大写）。
const avatarText = computed(() => {
  const name = (authStore.username || '?').trim()
  return name ? name[0].toUpperCase() : '?'
})

// 侧栏「全链路批跑」分组（仅保留「批跑录入与审批」）：仅对管理员显示
const showFullPipelineGroup = computed(() => shouldShowFullPipelineGroup(authStore.role))

// 侧栏高亮：详情页与新建页（/wiki/3、/instance/xxx、/native-chains/xxx、/create）要让父菜单项亮起来。
const activeMenu = computed(() => resolveActiveMenu(route.path))

// 角色变更兜底：若 /auth/me 刷新后角色被降级（如 admin -> operator），立即撤离受限页
watch(
  () => [authStore.role, route.fullPath],
  () => {
    const redirect = resolveRouteGuard({
      toName: route.name,
      toMeta: route.meta,
      token: authStore.token,
      role: authStore.role,
    })
    if (redirect && redirect.name !== route.name) {
      router.replace(redirect)
    }
  },
)

const isFullBleed = computed(() => !!route.meta?.fullBleed)
const externalTools = ref([])
// 当前平台版本号（来自 GET /api/changelog/version，失败静默隐藏，不阻塞页面）
const appVersion = ref('')
const appVersionTag = computed(() => {
  const v = String(appVersion.value || '').trim()
  if (!v) return ''
  return /^[vV]/.test(v) ? `v${v.slice(1)}` : `v${v}`
})

async function loadUnifiedTools() {
  try {
    const cfg = await api.get('/unified/config', { silent: true })
    externalTools.value = (cfg?.external_tools || []).filter(item => item && item.enabled && item.url)
  } catch {
    externalTools.value = []
  }
}

async function loadAppVersion() {
  try {
    const info = await api.get('/changelog/version', { silent: true })
    appVersion.value = info?.version || ''
  } catch {
    appVersion.value = ''
  }
}

onMounted(() => {
  if (authStore.token) authStore.fetchMe()
  harnessStore.load()
  notificationStore.startPolling()
  loadUnifiedTools()
  loadAppVersion()
})

onUnmounted(() => {
  notificationStore.stopPolling()
})

async function logout() {
  try {
    await api.post('/auth/logout', {}, { silent: true })
  } catch { /* ignore */ }
  authStore.clearAuth()
  router.push('/login')
}

// --- API Key（每人一把，自助签发）---
const keyVisible = ref(false)
const keyLoading = ref(false)
const keyInfo = ref(null)
// 明文：后端只在生成响应里回一次，库里只有哈希，所以只放内存、不落 store。
const newKey = ref('')

async function openKeyDialog() {
  keyVisible.value = true
  newKey.value = ''
  keyLoading.value = true
  try {
    const res = await api.get('/openapi-keys/me')
    keyInfo.value = res.exists ? res.key : null
  } catch {
    keyInfo.value = null
  } finally {
    keyLoading.value = false
  }
}

async function genKey() {
  // 重新生成 = 吊旧发新，用旧 key 的脚本会立刻开始收 401，先让用户确认。
  if (keyInfo.value) {
    try {
      await ElMessageBox.confirm(
        '重新生成会立即吊销当前这把，正在使用它的脚本会收到 401。继续？',
        '重新生成 API Key', { type: 'warning' })
    } catch { return }
  }
  keyLoading.value = true
  try {
    const res = await api.post('/openapi-keys/me')
    newKey.value = res.api_key
    ElMessage.success(res.replaced ? '已重新生成，旧 key 已失效' : '已生成')
    const me = await api.get('/openapi-keys/me')
    keyInfo.value = me.exists ? me.key : null
  } catch { /* shown by interceptor */ } finally {
    keyLoading.value = false
  }
}

async function revokeKey() {
  try {
    await ElMessageBox.confirm(
      '吊销后用它提交任务会立刻失败，且无法恢复（只能重新生成一把新的）。继续？',
      '吊销 API Key', { type: 'warning' })
  } catch { return }
  keyLoading.value = true
  try {
    await api.delete('/openapi-keys/me')
    keyInfo.value = null
    newKey.value = ''
    ElMessage.success('已吊销')
  } catch { /* shown by interceptor */ } finally {
    keyLoading.value = false
  }
}

async function copyKey() {
  try {
    await copyText(newKey.value)
    ElMessage.success('已复制')
  } catch {
    // http 下 clipboard API 不可用（非安全上下文），提示手动复制而不是静默失败
    ElMessage.warning('浏览器不允许自动复制，请手动选中复制')
  }
}

const pwdVisible = ref(false)
const pwdLoading = ref(false)
const pwdForm = ref({ old_password: '', new_password: '', confirm: '' })

async function submitPwd() {
  const f = pwdForm.value
  if (!f.old_password || !f.new_password) {
    ElMessage.warning('请填写完整')
    return
  }
  if (f.new_password !== f.confirm) {
    ElMessage.warning('两次新密码不一致')
    return
  }
  pwdLoading.value = true
  try {
    // 后端回新 token：改密码不会让已签发的 token 失效，但换上新的，
    // 当前会话的有效期就从这一刻重新计算。
    const res = await api.put('/auth/me/password', {
      old_password: f.old_password,
      new_password: f.new_password,
    })
    if (res.access_token) authStore.setAuth(res)
    ElMessage.success('密码已修改')
    pwdVisible.value = false
    pwdForm.value = { old_password: '', new_password: '', confirm: '' }
  } catch { /* shown by interceptor */ } finally {
    pwdLoading.value = false
  }
}
</script>

<style scoped>
.sidebar {
  background: var(--bg-sidebar);
  display: flex;
  flex-direction: column;
  overflow-y: auto;
}

.logo {
  height: 64px;
  display: flex;
  align-items: center;
  justify-content: center;
  border-bottom: 1px solid rgba(255,255,255,0.08);
}

.logo-text {
  font-size: 20px;
  font-weight: 700;
  color: #fff;
  letter-spacing: -0.02em;
}

.sidebar-menu {
  border-right: none !important;
  background: transparent !important;
  padding: 12px 8px;
}

.sidebar-menu .el-menu-item {
  height: 44px;
  line-height: 44px;
  border-radius: var(--radius-sm);
  margin-bottom: 4px;
  color: rgba(255,255,255,0.5);
  font-weight: 500;
  font-size: 14px;
  transition: all 0.2s ease;
}

.sidebar-menu .el-menu-item:hover {
  background: rgba(255, 255, 255, 0.08) !important;
  color: rgba(255,255,255,0.85);
}

.sidebar-menu .el-menu-item.is-active {
  background: rgba(99, 102, 241, 0.2) !important;
  color: #fff !important;
}

.topbar {
  background: #fff;
  border-bottom: 1px solid var(--border-color);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  height: 60px;
  padding: 0 24px;
}

.role-badge {
  font-size: 12px;
  padding: 3px 10px;
  border-radius: 20px;
  font-weight: 600;
}
.role-admin {
  background: #fef2f2;
  color: #dc2626;
}
.role-operator {
  background: #fffbeb;
  color: #d97706;
}
.role-viewer {
  background: #eef2ff;
  color: #4f46e5;
}

.username {
  color: var(--text-secondary);
  font-size: 14px;
  font-weight: 500;
}

/* 头像触发区：整块可点，hover 有反馈，避免只有 32px 的头像能点中 */
.avatar-trigger {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 8px;
  border-radius: 20px;
  cursor: pointer;
  outline: none;
  transition: background 0.15s;
}
.avatar-trigger:hover {
  background: var(--bg-primary);
}
.user-avatar {
  background: #6366f1;
  color: #fff;
  font-weight: 600;
  flex-shrink: 0;
}
.caret {
  color: var(--text-muted);
  font-size: 12px;
  transition: transform 0.15s;
}
.avatar-trigger:hover .caret {
  transform: translateY(1px);
}

/* 下拉菜单头部：用户名 + 角色徽章。不是可点项，所以用普通 div 而不是 el-dropdown-item */
.dropdown-head {
  padding: 10px 16px 8px;
  min-width: 160px;
  border-bottom: 1px solid var(--border-color);
  margin-bottom: 4px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  align-items: flex-start;
}
.dropdown-name {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
}

.main-content {
  background: var(--bg-primary);
  padding: 24px;
  overflow-x: hidden;
}

.main-content-flush {
  padding: 0;
  overflow: hidden;
}

.menu-group-label {
  padding: 10px 16px 4px;
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.04em;
  color: rgba(255, 255, 255, 0.36);
  text-transform: uppercase;
}

.external-tools {
  margin-top: auto;
  padding: 8px 8px 16px;
  border-top: 1px solid rgba(255, 255, 255, 0.08);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.external-tool-link {
  display: flex;
  align-items: center;
  gap: 8px;
  height: 36px;
  padding: 0 14px;
  border-radius: var(--radius-sm);
  color: rgba(255, 255, 255, 0.62);
  font-size: 13px;
  text-decoration: none;
  transition: all 0.2s ease;
}

.external-tool-link:hover {
  background: rgba(255, 255, 255, 0.08);
  color: #fff;
}

.topbar-links {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  overflow-x: auto;
  scrollbar-width: none;
}

.topbar-links::-webkit-scrollbar {
  display: none;
}

.topbar-actions {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-shrink: 0;
}

.topbar-tool-chip {
  font-size: 12px;
  color: var(--text-secondary);
  background: #f3f4f6;
  border: 1px solid var(--border-color);
  border-radius: 999px;
  padding: 3px 10px;
  white-space: nowrap;
  flex-shrink: 0;
  text-decoration: none;
  transition: all 0.15s ease;
}

.topbar-tool-chip:hover {
  color: var(--accent-purple);
  border-color: var(--accent-purple);
  background: #eef2ff;
}

.version-chip {
  font-size: 12px;
  font-weight: 600;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  color: var(--accent-purple);
  background: #eef2ff;
  border: 1px solid #c7d2fe;
  border-radius: 999px;
  padding: 2px 10px;
  white-space: nowrap;
  flex-shrink: 0;
  text-decoration: none;
  transition: all 0.15s ease;
}

.version-chip:hover {
  color: #fff;
  background: var(--accent-gradient);
  border-color: transparent;
}
</style>

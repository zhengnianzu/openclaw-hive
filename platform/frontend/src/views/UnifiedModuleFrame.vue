<template>
  <div v-if="allowed" class="unified-frame-shell">
    <div class="unified-toolbar">
      <div class="toolbar-left">
        <span class="module-title">{{ title }}</span>
        <span class="module-desc">{{ description }}</span>
      </div>
      <div class="toolbar-right">
        <el-tag size="small" type="success" effect="plain">
          HIVE 统一账号: {{ authStore.username }} ({{ roleLabel }})
        </el-tag>
        <el-button size="small" @click="reloadFrame">
          <el-icon><Refresh /></el-icon>
          <span>刷新视图</span>
        </el-button>
        <el-button v-if="moduleEnabled" size="small" type="primary" plain @click="openStandalone">
          <el-icon><Link /></el-icon>
          <span>新窗口打开</span>
        </el-button>
      </div>
    </div>

    <div v-if="loading" class="unified-state">
      正在检测模块状态…
    </div>
    <div v-else-if="!moduleEnabled" class="unified-state">
      <el-empty :description="`模块「${title}」尚未在当前 HIVE 实例启用`">
        <template #default>
          <p class="empty-hint">
            请在 HIVE 环境配置中设置 <code>{{ envHint }}</code> 后重启即可在统一入口使用。
          </p>
        </template>
      </el-empty>
    </div>
    <iframe
      v-else
      :key="frameKey"
      :src="iframeSrc"
      class="unified-iframe"
      :title="title"
      referrerpolicy="same-origin"
    />
  </div>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import api from '../api'
import { useAuthStore } from '../stores/auth'

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()

const loading = ref(true)
const unifiedConfig = ref(null)
const frameSeq = ref(0)

// 纵深防御：即使路由守卫放行后角色在 fetchMe 中变化，也不得渲染或请求管理员专属页
const allowed = computed(() => !route.meta?.adminOnly || authStore.isAdmin)

const title = computed(() => route.meta?.unifiedTitle || '批跑录入与审批')
const description = computed(() => route.meta?.unifiedDesc || '')

const roleLabel = computed(() => {
  const map = { admin: '管理员', operator: '运行者', viewer: '浏览者' }
  return map[authStore.role] || '浏览者'
})

const envHint = 'UNIFIED_QC_URL'

const moduleEnabled = computed(() => {
  const mods = unifiedConfig.value?.modules
  if (!mods) return true
  return !!mods.qc?.enabled
})

const rawPath = '/qc-app/qc'

const iframeSrc = computed(() => `${rawPath}?embed=1`)

const frameKey = computed(() => `${iframeSrc.value}#${frameSeq.value}`)

async function loadConfig() {
  if (!allowed.value) {
    router.replace('/dashboard')
    return
  }
  loading.value = true
  try {
    unifiedConfig.value = await api.get('/unified/config', { silent: true })
  } catch {
    unifiedConfig.value = null
  } finally {
    loading.value = false
  }
}

function reloadFrame() {
  frameSeq.value += 1
}

function openStandalone() {
  window.open(rawPath, '_blank', 'noopener,noreferrer')
}

onMounted(loadConfig)
watch(allowed, (ok) => {
  if (!ok) router.replace('/dashboard')
})
watch(() => route.fullPath, () => {
  if (!allowed.value) {
    router.replace('/dashboard')
    return
  }
  if (!unifiedConfig.value) loadConfig()
})
</script>

<style scoped>
.unified-frame-shell {
  display: flex;
  flex-direction: column;
  height: calc(100vh - 60px);
  background: #fff;
}

.unified-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 8px 18px;
  border-bottom: 1px solid var(--border-color);
  background: #fafbfc;
  flex-shrink: 0;
}

.toolbar-left {
  display: flex;
  align-items: baseline;
  gap: 10px;
  min-width: 0;
}

.module-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
  white-space: nowrap;
}

.module-desc {
  font-size: 12px;
  color: var(--text-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.toolbar-right {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.unified-iframe {
  flex: 1;
  width: 100%;
  border: none;
  background: #fff;
}

.unified-state {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--text-muted);
}

.empty-hint {
  font-size: 13px;
  color: var(--text-secondary);
}
</style>

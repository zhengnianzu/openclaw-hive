<template>
  <div class="create-task-page">
    <div class="create-task-wrap">
      <div class="create-task-head">
        <el-page-header title="返回" @back="router.push('/dashboard')">
          <template #content>
            <div class="head-title-group">
              <span class="page-title-inline">新建任务</span>
              <el-tag
                size="small"
                :type="taskMode === 'chain' ? 'primary' : 'info'"
                effect="plain"
                style="white-space: nowrap"
              >
                {{ taskMode === 'chain' ? '链式编排 · 单题流式多阶段' : '普通任务 · 标准单阶段批跑' }}
              </el-tag>
            </div>
          </template>
        </el-page-header>
        <div class="head-right">
          <el-button size="small" @click="router.push('/config-templates')">
            管理配置模板
          </el-button>
        </div>
      </div>

      <!-- 统一任务模式选择：支持在新建入口直接切换普通任务 / 链式编排 -->
      <div class="mode-switcher" role="radiogroup" aria-label="任务类型">
        <button
          type="button"
          class="mode-card"
          :class="{ active: taskMode === 'normal' }"
          data-testid="create-mode-normal"
          @click="switchMode('normal')"
        >
          <div class="mode-card-top">
            <span class="mode-card-title">普通任务</span>
            <el-tag size="small" type="info" effect="plain">标准批跑</el-tag>
          </div>
          <div class="mode-card-desc">
            单阶段批跑任务实例，支持 OBS 目录/数据集加载、Harness 方案与队列调度
          </div>
        </button>

        <button
          type="button"
          class="mode-card"
          :class="{ active: taskMode === 'chain' }"
          data-testid="create-mode-chain"
          @click="switchMode('chain')"
        >
          <div class="mode-card-top">
            <span class="mode-card-title">链式编排</span>
            <el-tag size="small" type="primary" effect="plain">单题流式 · 多阶段</el-tag>
          </div>
          <div class="mode-card-desc">
            支持配置模板可选预填、多阶段异构编排、内联/独立质检门禁与自动流式归档
          </div>
        </button>
      </div>

      <CreateInstance v-if="taskMode === 'normal'" embedded />
      <CreateNativeChain v-else embedded />
    </div>
  </div>
</template>

<script setup>
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import CreateInstance from './CreateInstance.vue'
import CreateNativeChain from './CreateNativeChain.vue'

const route = useRoute()
const router = useRouter()

function resolveInitialMode(query) {
  const mode = String(query?.mode || '').trim().toLowerCase()
  if (mode === 'chain' || mode === 'native-chain' || mode === 'native_chain') return 'chain'
  if (mode === 'normal' || mode === 'instance') return 'normal'
  if (query?.template_id) return 'chain'
  return 'normal'
}

const taskMode = ref(resolveInitialMode(route.query))

watch(
  () => [route.query.mode, route.query.template_id],
  () => {
    taskMode.value = resolveInitialMode(route.query)
  },
)

function switchMode(nextMode) {
  if (nextMode === taskMode.value) return
  taskMode.value = nextMode
  // 切换模式时剥离仅属于原模式的 copy_from / copy_complete_from / template_id，避免跨类型误拉接口
  const nextQuery = {}
  if (route.query.from_registration) {
    nextQuery.from_registration = route.query.from_registration
  }
  if (nextMode === 'chain') {
    nextQuery.mode = 'chain'
  }
  router.replace({ path: '/create', query: nextQuery })
}
</script>

<style scoped>
.create-task-wrap {
  max-width: 920px;
  margin: 0 auto;
}
.create-task-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 18px;
  gap: 12px;
  flex-wrap: wrap;
}
.head-title-group {
  display: flex;
  align-items: center;
  gap: 10px;
}
.page-title-inline {
  font-size: 22px;
  font-weight: 700;
  color: var(--text-primary);
}
.head-right {
  display: flex;
  align-items: center;
  gap: 8px;
}
.mode-switcher {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 14px;
  margin-bottom: 18px;
}
.mode-card {
  appearance: none;
  text-align: left;
  background: #fff;
  border: 1.5px solid var(--border-color);
  border-radius: var(--radius-md);
  padding: 14px 18px;
  cursor: pointer;
  transition: all 0.18s ease;
  box-shadow: var(--shadow-sm);
}
.mode-card:hover {
  border-color: #a5b4fc;
  background: #fafbff;
}
.mode-card.active {
  border-color: var(--accent-purple);
  background: #f5f3ff;
  box-shadow: 0 0 0 3px rgba(99, 102, 241, 0.12);
}
.mode-card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 6px;
}
.mode-card-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-primary);
}
.mode-card-desc {
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-secondary);
}

@media (max-width: 720px) {
  .mode-switcher {
    grid-template-columns: 1fr;
  }
}
</style>

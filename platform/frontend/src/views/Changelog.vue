<template>
  <div class="changelog-page">
    <div class="header-row">
      <div class="header-title">
        <h2>版本更新日志</h2>
        <div class="sub-hint">HIVE 平台版本号与历史版本变更清单（SemVer + 分类条目，与 Team Hub 版本号语义一致）</div>
      </div>
      <div class="header-meta">
        <span class="version-pill mono" data-testid="changelog-current-version">{{ currentVersionTag }}</span>
        <span class="date-pill">发布于 {{ versionInfo.releasedAt || '—' }}</span>
      </div>
    </div>

    <div v-loading="loading" style="min-height: 160px">
      <el-alert
        v-if="error"
        type="error"
        :closable="false"
        show-icon
        :title="error"
        style="margin-bottom: 16px"
      />

      <!-- 当前版本摘要卡 -->
      <div class="current-card glass-card" v-if="currentRelease">
        <div class="current-head">
          <div class="current-badges">
            <el-tag type="primary" effect="dark" round>{{ currentVersionTag }}</el-tag>
            <el-tag type="success" effect="plain" size="small" round>当前版本</el-tag>
            <span class="current-date">发布日期 {{ currentRelease.date }}</span>
          </div>
          <span class="current-count">{{ totals.all }} 项变更 · {{ releases.length }} 个历史版本</span>
        </div>
        <div class="current-title">{{ currentRelease.title }}</div>
        <div class="current-summary">{{ currentRelease.summary }}</div>
      </div>

      <!-- 筛选栏：分类 pills + 关键字搜索（对齐 WikiList 的 filter-bar 风格） -->
      <div class="filter-bar">
        <el-radio-group v-model="categoryFilter" size="small">
          <el-radio-button value="all">全部 ({{ totals.all }})</el-radio-button>
          <el-radio-button v-for="cat in CHANGELOG_CATEGORIES" :key="cat" :value="cat">
            {{ categoryLabel(cat) }} ({{ totals[cat] || 0 }})
          </el-radio-button>
        </el-radio-group>
        <el-input
          v-model="searchQuery"
          placeholder="搜索版本号 / 标题 / 描述 / 工单"
          clearable
          size="small"
          style="width: 320px"
        >
          <template #prefix><el-icon><Search /></el-icon></template>
        </el-input>
        <el-button v-if="hasFilters" size="small" @click="clearFilters">清空筛选</el-button>
      </div>

      <!-- 版本时间线 -->
      <div v-if="!loading && !filteredReleases.length" class="empty-tip glass-card">
        没有匹配当前筛选条件的变更记录
      </div>

      <div v-for="(item, idx) in filteredReleases" :key="item.release.version" class="release-card glass-card">
        <div class="release-head">
          <div class="release-version-line">
            <span class="release-version mono" :class="{ latest: idx === 0 && !hasFilters }">
              {{ formatVersionTag(item.release.version) }}
            </span>
            <el-tag v-if="idx === 0 && !hasFilters" type="success" size="small" effect="plain" round>最新</el-tag>
            <span class="release-date">{{ item.release.date }}</span>
          </div>
          <div class="release-title">{{ item.release.title }}</div>
          <div class="release-summary">{{ item.release.summary }}</div>
        </div>

        <div class="entry-list">
          <div v-for="(entry, eidx) in item.entries" :key="`${item.release.version}-${eidx}`" class="entry-row">
            <div class="entry-tag-col">
              <el-tag :type="categoryTagType(entry.category)" size="small" effect="light">
                {{ categoryLabel(entry.category) }}
              </el-tag>
            </div>
            <div class="entry-body">
              <div class="entry-title">{{ entry.title }}</div>
              <div class="entry-desc" v-if="entry.description">{{ entry.description }}</div>
              <div class="entry-tickets" v-if="entry.tickets && entry.tickets.length">
                <span v-for="t in entry.tickets" :key="t" class="ticket-chip">{{ t }}</span>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import api from '../api'
import {
  CHANGELOG_CATEGORIES,
  categoryLabel,
  categoryTagType,
  countByCategory,
  filterReleases,
  formatVersionTag,
} from '../utils/changelogHelpers'

const loading = ref(false)
const error = ref('')
const releases = ref([])
const version = ref('')
const releasedAt = ref('')

const categoryFilter = ref('all')
const searchQuery = ref('')

const versionInfo = computed(() => ({ version: version.value, releasedAt: releasedAt.value }))
const currentVersionTag = computed(() => formatVersionTag(version.value))
const currentRelease = computed(() => {
  if (!releases.value.length) return null
  return releases.value.find((r) => r.version === version.value) || releases.value[0]
})
const totals = computed(() => countByCategory(releases.value))
const filteredReleases = computed(() =>
  filterReleases(releases.value, { category: categoryFilter.value, query: searchQuery.value }),
)
const hasFilters = computed(() => categoryFilter.value !== 'all' || !!searchQuery.value.trim())

function clearFilters() {
  categoryFilter.value = 'all'
  searchQuery.value = ''
}

async function loadChangelog() {
  loading.value = true
  error.value = ''
  try {
    const res = await api.get('/changelog', { silent: true })
    releases.value = res.releases || []
    version.value = res.version || ''
    releasedAt.value = res.released_at || ''
  } catch (e) {
    error.value = `加载版本更新日志失败：${e?.response?.data?.detail || e?.message || '未知错误'}`
  } finally {
    loading.value = false
  }
}

onMounted(loadChangelog)
</script>

<style scoped>
.header-row {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 20px;
}
.header-title h2 {
  font-size: 24px;
  font-weight: 700;
}
.sub-hint {
  font-size: 13px;
  color: var(--text-muted);
  margin-top: 6px;
}
.header-meta {
  display: flex;
  align-items: center;
  gap: 8px;
}
.version-pill {
  display: inline-flex;
  align-items: center;
  padding: 4px 12px;
  border-radius: 999px;
  font-size: 13px;
  font-weight: 700;
  color: #fff;
  background: var(--accent-gradient);
  box-shadow: 0 2px 8px rgba(99, 102, 241, 0.25);
}
.date-pill {
  font-size: 12px;
  color: var(--text-secondary);
  background: #f3f4f6;
  border: 1px solid var(--border-color);
  padding: 3px 10px;
  border-radius: 999px;
}
.mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}

.current-card {
  padding: 20px 24px;
  margin-bottom: 16px;
  border-left: 4px solid var(--accent-purple);
}
.current-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 10px;
  flex-wrap: wrap;
}
.current-badges {
  display: flex;
  align-items: center;
  gap: 8px;
}
.current-date,
.current-count {
  font-size: 12px;
  color: var(--text-muted);
}
.current-title {
  font-size: 17px;
  font-weight: 650;
  color: var(--text-primary);
  margin-bottom: 6px;
}
.current-summary {
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-secondary);
}

.filter-bar {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 16px;
}

.empty-tip {
  text-align: center;
  color: var(--text-muted);
  font-size: 13px;
  padding: 40px 24px;
}

.release-card {
  padding: 20px 24px;
  margin-bottom: 16px;
}
.release-head {
  border-bottom: 1px dashed var(--border-color);
  padding-bottom: 12px;
  margin-bottom: 12px;
}
.release-version-line {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}
.release-version {
  font-size: 14px;
  font-weight: 700;
  color: var(--accent-purple);
  background: #eef2ff;
  border: 1px solid #c7d2fe;
  border-radius: 6px;
  padding: 2px 8px;
}
.release-version.latest {
  color: #fff;
  background: var(--accent-gradient);
  border-color: transparent;
}
.release-date {
  font-size: 12px;
  color: var(--text-muted);
}
.release-title {
  font-size: 16px;
  font-weight: 650;
  color: var(--text-primary);
  margin-bottom: 6px;
}
.release-summary {
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-secondary);
}

.entry-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.entry-row {
  display: flex;
  gap: 12px;
  align-items: flex-start;
}
.entry-tag-col {
  flex: 0 0 auto;
  padding-top: 1px;
}
.entry-body {
  flex: 1 1 auto;
  min-width: 0;
}
.entry-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-primary);
  line-height: 1.5;
}
.entry-desc {
  font-size: 13px;
  color: var(--text-secondary);
  line-height: 1.7;
  margin-top: 2px;
}
.entry-tickets {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  margin-top: 4px;
}
.ticket-chip {
  font-size: 11px;
  color: var(--text-secondary);
  background: #f3f4f6;
  border: 1px solid var(--border-color);
  border-radius: 999px;
  padding: 1px 8px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
</style>

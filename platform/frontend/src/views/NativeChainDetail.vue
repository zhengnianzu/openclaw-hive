<template>
  <div v-loading="loading && !batch">
    <!-- 顶栏：与 InstanceDetail.vue 一致的面包屑返回、序号、任务名、徽标与统一操作下拉 -->
    <div class="header-row">
      <el-page-header title="返回" @back="router.push('/dashboard')">
        <template #content>
          <span class="title-row">
            <span v-if="batch?.seq" class="title-seq">#{{ batch.seq }}</span>
            <span class="title-name">{{ batch?.name || batchId }}</span>
            <el-tag v-if="batch?.harness_type" size="small" :style="harnessTagStyle(batch.harness_type)">
              {{ harnessLabel(batch.harness_type) }}
            </el-tag>
            <el-tag v-if="batch" size="small" :type="statusColor(batch.status)">
              {{ statusText(batch.status) }}
            </el-tag>
            <el-tag v-if="batch" size="small" type="info" effect="plain">
              {{ (batch.stages || []).length }} 阶段
            </el-tag>
          </span>
        </template>
      </el-page-header>

      <div class="header-ops">
        <el-button size="small" :loading="loading" @click="loadDetail(true)">
          <el-icon><Refresh /></el-icon>&nbsp;刷新
        </el-button>
        <el-dropdown v-if="perms.canControl || perms.canCreate" trigger="click" @command="handleCommand">
          <el-button type="primary" :loading="opLoading">
            操作<el-icon style="margin-left: 4px"><ArrowDown /></el-icon>
          </el-button>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item v-if="perms.canCreate" command="copy">
                <el-icon><CopyDocument /></el-icon>复制（以此配置新建）
              </el-dropdown-item>
              <el-dropdown-item v-if="perms.canCreate && batch?.config_template_id" command="sameTemplate">
                <el-icon><Setting /></el-icon>同模板新建 (#{{ batch.config_template_id }})
              </el-dropdown-item>
              <el-dropdown-item v-if="perms.canControl" command="start" divided :disabled="!canStartOrResume">
                <el-icon><VideoPlay /></el-icon>
                {{ batch?.status === 'paused' ? '恢复执行' : '启动' }}
              </el-dropdown-item>
              <el-dropdown-item v-if="perms.canControl" command="pause" :disabled="!canPause">
                <el-icon><VideoPause /></el-icon>暂停调度
              </el-dropdown-item>
              <el-dropdown-item v-if="perms.canControl" command="cancel" :disabled="!canCancel">
                <el-icon><CircleCloseFilled /></el-icon>停止 / 取消
              </el-dropdown-item>
              <el-dropdown-item v-if="perms.canRerun" command="rerun" divided>
                <el-icon><RefreshLeft /></el-icon>
                定点补跑{{ failedOrRejectedCount > 0 ? `（${failedOrRejectedCount}）` : '' }}
              </el-dropdown-item>
              <el-dropdown-item v-if="perms.canArchive" command="archive">
                <el-icon><FolderOpened /></el-icon>{{ detailArchiveProgress.actionLabel }}
              </el-dropdown-item>
              <el-dropdown-item
                v-if="perms.canDelete"
                command="delete"
                divided
                :disabled="batch?.status === 'running'"
              >
                删除批次
              </el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
      </div>
    </div>

    <!-- 主体：与 InstanceDetail.vue 完全一致的「配置信息 / 日志 / 输出」多 Tab 结构 -->
    <el-tabs v-model="activeTab" class="detail-tabs">
      <!-- ================= Tab 1: 配置信息 ================= -->
      <el-tab-pane label="配置信息" name="config">
        <!-- 6 张概览统计卡（与 InstanceDetail.vue 完全同构） -->
        <div class="stat-grid">
          <div v-for="s in statCards" :key="s.key" class="stat-card">
            <span class="stat-icon" :style="{ background: s.tint, color: s.color }">
              <el-icon :size="20"><component :is="s.icon" /></el-icon>
            </span>
            <span class="stat-body">
              <span class="stat-label">{{ s.label }}</span>
              <span class="stat-num" :style="{ color: s.color }">{{ s.value }}</span>
            </span>
          </div>
        </div>

        <!-- 三栏核心信息卡（与 InstanceDetail.vue 相同等高三栏布局） -->
        <el-row :gutter="20" class="cfg-row">
          <!-- 左栏：实例信息 -->
          <el-col :span="8">
            <el-card class="sec-card">
              <template #header>
                <span class="sec-head"><el-icon class="sec-head-icon"><Postcard /></el-icon>实例信息</span>
              </template>
              <el-descriptions v-if="batch" :column="1" border label-width="112px" class="info-desc">
                <el-descriptions-item label="批次ID">
                  <span class="clip-text" :title="batch.id" @click="openFullText('批次ID', batch.id)">
                    {{ clipText(batch.id, 24) }}
                  </span>
                </el-descriptions-item>
                <el-descriptions-item label="状态">
                  <el-tag :type="statusColor(batch.status)" size="small">{{ statusText(batch.status) }}</el-tag>
                </el-descriptions-item>
                <el-descriptions-item v-if="batch.error_summary" label="失败原因">
                  <span style="color: #ef4444; white-space: pre-wrap; word-break: break-all">{{ batch.error_summary }}</span>
                </el-descriptions-item>
                <el-descriptions-item label="配置模板">
                  <a v-if="batch.config_template_id" href="#/config-templates" class="obs-link">
                    #{{ batch.config_template_id }} {{ batch.config_template_name || '' }}
                  </a>
                  <span v-else style="color: var(--text-muted)">纯全参数（未绑定模板）</span>
                </el-descriptions-item>
                <el-descriptions-item label="OBS 根目录">
                  <span class="clip-text" :title="batch.obs_root" @click="openFullText('OBS 根目录', batch.obs_root)">
                    {{ clipText(batch.obs_root, 24) }}
                  </span>
                  <a
                    v-if="batch.obs_browser_url"
                    :href="batch.obs_browser_url"
                    target="_blank"
                    rel="noopener noreferrer"
                    class="obs-link"
                    style="margin-left: 6px"
                  >
                    OBS ↗
                  </a>
                </el-descriptions-item>
                <el-descriptions-item label="专项 / 拓扑">
                  {{ batch.specialty || 'general' }} · {{ batch.topology || 'linear' }} ({{ (batch.stages || []).length }} 阶段)
                </el-descriptions-item>
                <el-descriptions-item label="执行引擎">{{ batch.runner_mode || 'auto' }}</el-descriptions-item>
                <el-descriptions-item label="并发 / 活跃">
                  <span>{{ batch.max_concurrency || 1 }}（活跃沙箱 {{ batch.active_sandboxes || 0 }}）</span>
                  <el-tag
                    v-if="batch.queue_capped && batch.queue_max_concurrency"
                    type="warning"
                    size="small"
                    effect="plain"
                    style="margin-left: 6px"
                  >
                    受队列上限 {{ batch.queue_max_concurrency }} 约束
                  </el-tag>
                </el-descriptions-item>
                <el-descriptions-item v-if="batch.queue_throttle_reason" label="并发限流提示">
                  <span style="color: #d97706">{{ batch.queue_throttle_reason }}</span>
                </el-descriptions-item>
                <el-descriptions-item label="创建时间">{{ formatTimeShort(batch.created_at) }}</el-descriptions-item>
                <el-descriptions-item label="启动时间">{{ formatTimeShort(batch.started_at) }}</el-descriptions-item>
                <el-descriptions-item label="完成时间">{{ formatTimeShort(batch.finished_at) }}</el-descriptions-item>
                <el-descriptions-item label="创建者">{{ batch.created_by || '—' }}</el-descriptions-item>
              </el-descriptions>
            </el-card>
          </el-col>

          <!-- 中栏：任务执行情况（环形图 + 图例 + 阶段转化概览） -->
          <el-col :span="8">
            <el-card class="sec-card">
              <template #header>
                <span class="sec-head"><el-icon class="sec-head-icon"><TrendCharts /></el-icon>任务执行情况</span>
              </template>
              <div v-if="outcomeTotal > 0">
                <div class="donut-wrap">
                  <div class="donut-chart">
                    <EChart :option="outcomeOption" height="220px" />
                    <div class="donut-center">
                      <span class="donut-total">{{ outcomeTotal }}</span>
                      <span class="donut-total-label">单题</span>
                    </div>
                  </div>
                  <div class="donut-legend">
                    <div v-for="o in outcomeItems" :key="o.key" class="donut-item">
                      <i class="dot" :style="{ background: o.color }"></i>
                      <span class="donut-name">{{ o.label }}</span>
                      <span class="donut-count">{{ o.value }}</span>
                      <span class="donut-pct">{{ o.pct }}%</span>
                    </div>
                  </div>
                </div>

                <!-- 各阶段转化进度条摘要 -->
                <div class="stage-mini-section">
                  <div class="stage-mini-head">各阶段转化进度</div>
                  <div v-for="st in funnelStages" :key="st.node_id" class="stage-mini-row">
                    <div class="stage-mini-top">
                      <span class="stage-mini-name">S{{ st.stage_index + 1 }} · {{ st.name }}</span>
                      <span class="stage-mini-rate">{{ st.pass_count }}/{{ st.total }} ({{ st.pass_rate }}%)</span>
                    </div>
                    <div class="stacked-bar">
                      <div
                        v-for="seg in computeFunnelSegments(st)"
                        :key="seg.key"
                        class="stacked-seg"
                        :style="{ width: seg.pct + '%', background: seg.color }"
                        :title="`${seg.label}: ${seg.count} (${seg.pct}%)`"
                      />
                    </div>
                  </div>
                </div>
              </div>
              <el-empty v-else description="暂无任务数据" :image-size="60" />
            </el-card>
          </el-col>

          <!-- 右栏：阶段拓扑与归档状态 -->
          <el-col :span="8">
            <el-card class="sec-card">
              <template #header>
                <div class="err-head">
                  <span class="sec-head"><el-icon class="sec-head-icon"><Share /></el-icon>阶段拓扑与门禁</span>
                  <span class="err-head-total">{{ funnelStages.length }} 阶段线性链</span>
                </div>
              </template>
              <div v-if="funnelStages.length" class="topo-list">
                <div v-for="st in funnelStages" :key="st.node_id" class="topo-item">
                  <div class="topo-item-top">
                    <span class="stage-badge">S{{ st.stage_index + 1 }}</span>
                    <strong class="topo-name">{{ st.name }}</strong>
                    <el-tag size="small" :type="modeTagType(st.execution_mode)" effect="plain">
                      {{ modeShort(st.execution_mode) }}
                    </el-tag>
                  </div>
                  <div class="topo-meta">
                    <span>{{ st.harness_type }}</span>
                    <span v-if="st.queue_id">· 队列 {{ st.queue_id }}</span>
                    <span>· 并发≤{{ st.max_concurrency }}</span>
                    <span v-if="st.queue_capped && st.queue_max_concurrency" style="color: #d97706">
                      · 队列上限 {{ st.queue_max_concurrency }}（已占 {{ st.queue_active_concurrency || 0 }}/{{ st.queue_max_concurrency }}）
                    </span>
                  </div>
                  <div class="topo-counts">
                    <span style="color: #059669">通过 {{ st.pass_count }}</span>
                    <span style="color: #6366f1">运行 {{ st.running }}</span>
                    <span style="color: #d97706">拒收 {{ st.reject_count }}</span>
                    <span style="color: #ef4444">异常 {{ st.error_count }}</span>
                    <el-button
                      v-if="perms.canRerun && (st.reject_count + st.error_count > 0)"
                      size="small"
                      link
                      type="primary"
                      style="margin-left: auto"
                      @click="openRerunDialog({ stageIndex: st.stage_index, onlyFailedOrRejected: true })"
                    >
                      补跑失败
                    </el-button>
                  </div>
                </div>

                <!-- 归档状态简报 -->
                <div class="topo-archive-box">
                  <div class="topo-archive-top">
                    <span style="font-size: 12px; font-weight: 600; color: var(--text-secondary)">最终归档</span>
                    <el-tag :type="detailArchiveProgress.tagType" size="small">
                      {{ detailArchiveProgress.label }} · {{ detailArchiveProgress.progressText }}
                    </el-tag>
                  </div>
                  <div class="topo-archive-sub">
                    <span>{{ detailArchiveProgress.enabled ? (detailArchiveProgress.mode === 'auto_streaming' ? '自动流式' : '手动模式') : '可随时手动归档' }}</span>
                    <el-button size="small" link type="primary" @click="activeTab = 'outputs'">查看详情 ›</el-button>
                  </div>
                </div>
              </div>
              <el-empty v-else description="暂无阶段定义" :image-size="40" />
            </el-card>
          </el-col>
        </el-row>

        <!-- 创建参数：复用 InstanceDetail.vue 同款 ParamGroups 组件 -->
        <el-card class="sec-card" style="margin-top: 20px" v-if="batch">
          <template #header>
            <span class="sec-head"><el-icon class="sec-head-icon"><Setting /></el-icon>创建参数</span>
          </template>
          <ParamGroups :groups="paramGroups" default-active="basic" copyable>
            <template #cell-v="{ row, value }">
              <el-tag v-if="row.tag === 'harness'" size="small" :style="harnessTagStyle(batch.harness_type)">
                {{ value || '-' }}
              </el-tag>
              <el-tag v-else-if="row.tag" size="small" :type="row.tag">{{ value }}</el-tag>
              <span v-else :class="{ 'param-empty': value == null || value === '' }">
                {{ value == null || value === '' ? '—' : value }}
              </span>
            </template>
          </ParamGroups>
        </el-card>

        <!-- 配置快照摘要卡（对齐 InstanceDetail.vue「配置文件」摘要 + 查看弹窗） -->
        <el-card class="sec-card" style="margin-top: 20px" v-if="batch">
          <template #header>
            <span class="sec-head"><el-icon class="sec-head-icon"><Document /></el-icon>配置快照</span>
          </template>
          <div class="cfg-summary">
            <el-icon class="cfg-summary-icon" :size="22"><Document /></el-icon>
            <div class="cfg-summary-main">
              <div class="cfg-summary-title">链式规格快照（{{ snapshotFiles.length }} 份）</div>
              <div class="cfg-summary-sub">固化于创建时刻，修改或删除模板不会影响运行中的批次</div>
              <div class="cfg-chips">
                <el-tag
                  v-for="sf in snapshotFiles"
                  :key="sf.name"
                  size="small"
                  :type="sf.name === activeSnapshotTab ? 'primary' : 'info'"
                  :effect="sf.name === activeSnapshotTab ? 'light' : 'plain'"
                  class="cfg-chip"
                  @click="openSnapshotViewer(sf.name)"
                >
                  {{ sf.name }}
                </el-tag>
              </div>
              <div class="cfg-actions">
                <el-button size="small" :icon="View" @click="openSnapshotViewer()">查看配置</el-button>
                <el-button size="small" :icon="CopyDocument" @click="copyObsRoot">复制 OBS 路径</el-button>
                <el-button size="small" :icon="Download" @click="downloadSnapshot()">下载 JSON</el-button>
              </div>
            </div>
          </div>
        </el-card>
      </el-tab-pane>

      <!-- ================= Tab 2: 日志（对齐 InstanceDetail.vue 三栏日志中心） ================= -->
      <el-tab-pane label="日志" name="logs">
        <div class="logc">
          <!-- 左栏：单题列表 -->
          <div class="logc-left">
            <el-radio-group v-model="logLeftView" size="small" class="logc-left-switch" @change="onLogFilterChange">
              <el-radio-button value="all">全部单题</el-radio-button>
              <el-radio-button value="problem">失败/拒收</el-radio-button>
            </el-radio-group>

            <div class="logc-filters">
              <el-input
                v-model="logCaseSearch"
                placeholder="搜索 case_id…"
                clearable
                size="small"
                @keyup.enter="onLogFilterChange"
                @clear="onLogFilterChange"
              />
              <el-select
                v-if="logLeftView === 'all'"
                v-model="logCaseStatusFilter"
                placeholder="单题状态"
                clearable
                size="small"
                @change="onLogFilterChange"
              >
                <el-option v-for="(meta, key) in CASE_STATUS_META" :key="key" :label="meta.label" :value="key" />
              </el-select>
            </div>

            <div class="logc-hint">共 {{ logCaseTotal }} 题</div>

            <el-scrollbar class="logc-list" v-loading="logCasesLoading">
              <div
                v-for="c in logCases"
                :key="c.case_id"
                :class="['logc-item', { active: selectedLogCaseId === c.case_id }]"
                @click="selectLogCase(c)"
              >
                <span class="task-dot" :style="{ background: caseDotColor(c.status) }"></span>
                <div class="logc-item-main">
                  <div class="logc-item-name">{{ c.case_id }}</div>
                  <div class="logc-item-sub">
                    {{ caseStatusLabel(c.status) }}
                    <template v-if="c.short_circuit_stage_index != null">
                      · S{{ c.short_circuit_stage_index + 1 }}短路
                    </template>
                  </div>
                </div>
                <el-tag size="small" :type="caseStatusType(c.status)" disable-transitions>
                  S{{ Math.min((c.current_stage_index || 0) + 1, (batch?.stages || []).length || 1) }}
                </el-tag>
              </div>
              <el-empty v-if="!logCasesLoading && logCases.length === 0" description="无匹配单题" :image-size="40" />
            </el-scrollbar>

            <el-pagination
              v-if="logCaseTotal > logCasePageSize"
              v-model:current-page="logCasePage"
              :page-size="logCasePageSize"
              :total="logCaseTotal"
              layout="prev, pager, next"
              :pager-count="5"
              small
              background
              class="logc-pager"
              @current-change="loadLogCases"
            />
          </div>

          <!-- 中栏：阶段日志查看区 -->
          <div class="logc-mid">
            <div class="logc-card">
              <div class="logc-card-main">
                <el-icon class="logc-card-icon"><Document /></el-icon>
                <div>
                  <div class="logc-card-name">
                    {{ selectedLogCaseId || '请选择左侧单题' }}
                    <template v-if="selectedLogStageMeta">
                      · S{{ selectedLogStageIndex + 1 }} {{ selectedLogStageMeta.name }}
                    </template>
                  </div>
                  <div class="logc-card-sub">
                    {{ selectedLogRun?.sandbox_id ? `沙箱: ${selectedLogRun.sandbox_id}` : '未分配沙箱' }}
                    <template v-if="selectedLogRun?.obs_uri"> · {{ selectedLogRun.obs_uri }}</template>
                  </div>
                </div>
              </div>
              <div class="logc-card-meta">
                <div>
                  <span class="logc-k">状态</span>
                  <el-tag v-if="selectedLogRun" size="small" :type="stageRunTagType(selectedLogRun.status)">
                    {{ stageRunLabel(selectedLogRun.status) }}
                  </el-tag>
                  <span v-else class="logc-v">—</span>
                </div>
                <div v-if="selectedLogRun?.error_code">
                  <span class="logc-k">错误码</span>
                  <el-tooltip
                    :content="getErrorCodeDisplay(selectedLogRun.error_code)?.tip || selectedLogRun.error_code"
                    placement="top"
                  >
                    <code class="err-code">{{ selectedLogRun.error_code }}</code>
                  </el-tooltip>
                </div>
                <div>
                  <span class="logc-k">Attempt</span>
                  <el-select
                    v-if="selectedStageAttempts.length"
                    v-model="selectedLogAttempt"
                    size="small"
                    style="width: 120px"
                    @change="loadSelectedStageLogs(false)"
                  >
                    <el-option
                      v-for="att in selectedStageAttempts"
                      :key="att.attempt"
                      :label="`att-${String(att.attempt).padStart(3, '0')}`"
                      :value="att.attempt"
                    />
                  </el-select>
                  <span v-else class="logc-v">—</span>
                </div>
                <div><span class="logc-k">开始</span><span class="logc-v">{{ formatTimeShort(selectedLogRun?.started_at) }}</span></div>
                <div><span class="logc-k">结束</span><span class="logc-v">{{ formatTimeShort(selectedLogRun?.finished_at) }}</span></div>
              </div>
            </div>

            <!-- 阶段快捷切换栏 -->
            <div v-if="selectedLogCaseObj" class="log-stage-pills">
              <span class="logc-k">切换阶段：</span>
              <el-button
                v-for="st in selectedLogCaseObj.stages || []"
                :key="st.stage_index"
                size="small"
                :type="selectedLogStageIndex === st.stage_index ? 'primary' : 'default'"
                :plain="selectedLogStageIndex !== st.stage_index"
                @click="selectLogStage(st.stage_index)"
              >
                S{{ st.stage_index + 1 }} {{ st.name }} ({{ stageRunLabel(st.status) }})
              </el-button>
            </div>

            <div class="toolbar">
              <el-input v-model="logFilterKeyword" placeholder="过滤关键词…" clearable size="small" style="width: 220px" />
              <el-button size="small" @click="scrollLogToBottom">滚到底部</el-button>
              <el-button size="small" :loading="stageLogsLoading" @click="loadSelectedStageLogs(false)">刷新</el-button>
              <el-button size="small" @click="copyStageLogs">复制日志</el-button>
              <a
                v-if="selectedLogRun?.obs_browser_url"
                :href="selectedLogRun.obs_browser_url"
                target="_blank"
                rel="noopener noreferrer"
                class="obs-link"
                style="font-size: 12px"
              >
                OBS 产物目录 ↗
              </a>
              <el-button
                v-if="perms.canRerun && selectedLogCaseId"
                size="small"
                type="primary"
                plain
                style="margin-left: auto"
                @click="openRerunDialog({ caseIds: [selectedLogCaseId], stageIndex: selectedLogStageIndex })"
              >
                从此阶段补跑
              </el-button>
            </div>

            <div ref="logTerminalRef" class="log-container" v-loading="stageLogsLoading">
              <template v-if="filteredLogLines.length">
                <div
                  v-for="(line, idx) in filteredLogLines"
                  :key="idx"
                  :class="['log-line', logLineClass(line)]"
                >
                  {{ line }}
                </div>
              </template>
              <div v-else class="log-empty">
                {{ selectedLogCaseId ? '当前阶段暂无日志输出（尚未执行或未产出日志）' : '请在左侧选择单题查看各阶段日志' }}
              </div>
            </div>
          </div>

          <!-- 右栏：阶段时间线、错误归因与产物清单 -->
          <div class="logc-right">
            <div class="logc-right-head">
              <el-icon><Clock /></el-icon><span>阶段流转 / 产物与收据</span>
            </div>
            <el-scrollbar class="logc-timeline">
              <template v-if="selectedLogCaseObj">
                <div
                  v-for="st in selectedLogCaseObj.stages || []"
                  :key="st.stage_index"
                  :class="['tl-item', 'tl-clickable', { 'tl-active': selectedLogStageIndex === st.stage_index, 'tl-error': st.status === 'error' || st.status === 'reject' }]"
                  @click="selectLogStage(st.stage_index)"
                >
                  <span class="tl-dot" :style="{ background: STAGE_RUN_STATUS_META[st.status]?.color || '#94a3b8' }"></span>
                  <div class="tl-body">
                    <div class="tl-title">
                      S{{ st.stage_index + 1 }} {{ st.name }}
                      <el-tag size="small" :type="stageRunTagType(st.status)">{{ stageRunLabel(st.status) }}</el-tag>
                    </div>
                    <div class="tl-ts">
                      <template v-if="st.attempt > 0">att-{{ String(st.attempt).padStart(3, '0') }}</template>
                      <template v-else>未执行</template>
                      <template v-if="st.sandbox_id"> · {{ st.sandbox_released ? '沙箱已释放' : '运行中' }}</template>
                    </div>
                    <div v-if="st.error_message || st.error_code" class="tl-detail" style="color: #ef4444">
                      {{ st.error_code ? `[${st.error_code}] ` : '' }}{{ st.error_message }}
                    </div>
                  </div>
                </div>

                <div class="right-sub-head">本阶段保留产物 ({{ selectedLogArtifacts.length }})</div>
                <div v-if="selectedLogArtifacts.length" class="artifact-mini-list">
                  <div v-for="art in selectedLogArtifacts" :key="art.path" class="artifact-mini-row">
                    <code class="mono">{{ art.path }}</code>
                    <span class="mini-muted">{{ formatBytes(art.size) }}</span>
                  </div>
                </div>
                <div v-else class="logc-hint">暂无本地镜像产物文件</div>

                <template v-if="selectedLogRun?.receipt && Object.keys(selectedLogRun.receipt).length">
                  <div class="right-sub-head">结构化收据 (result.json)</div>
                  <pre class="receipt-mini-pre">{{ JSON.stringify(selectedLogRun.receipt, null, 2) }}</pre>
                </template>
              </template>
              <el-empty v-else description="选择左侧单题查看阶段流转" :image-size="40" />
            </el-scrollbar>
          </div>
        </div>
      </el-tab-pane>

      <!-- ================= Tab 3: 输出（对齐 InstanceDetail.vue 输出页） ================= -->
      <el-tab-pane label="输出" name="outputs">
        <!-- 卡片 1：产物与归档路径（对齐 InstanceDetail.vue 轨迹保存路径卡） -->
        <el-card v-if="batch" style="margin-bottom: 16px">
          <div class="path-strip">
            <span class="path-label">OBS 根目录</span>
            <code class="mono path-val">{{ batch.obs_root }}</code>
            <el-button size="small" text type="primary" @click="copyObsRoot">复制</el-button>
            <a
              v-if="batch.obs_browser_url"
              :href="batch.obs_browser_url"
              target="_blank"
              rel="noopener noreferrer"
              class="obs-link"
            >
              打开 OBS Browser ↗
            </a>
          </div>
          <div v-if="detailArchiveProgress.targetObsPath" class="path-strip" style="margin-top: 8px">
            <span class="path-label">归档目标路径</span>
            <code class="mono path-val">{{ detailArchiveProgress.targetObsPath }}</code>
            <a
              v-if="detailArchiveInfo?.obs_browser_url || batch.archive_summary?.obs_browser_url"
              :href="detailArchiveInfo?.obs_browser_url || batch.archive_summary?.obs_browser_url"
              target="_blank"
              rel="noopener noreferrer"
              class="obs-link"
            >
              打开归档目录 ↗
            </a>
          </div>
        </el-card>

        <!-- 卡片 2：逐阶段转化漏斗 -->
        <el-card style="margin-bottom: 16px">
          <template #header>
            <div class="card-head-flex">
              <span>逐阶段转化漏斗</span>
              <el-button size="small" @click="loadDetail(false)">刷新</el-button>
            </div>
          </template>
          <div v-if="funnelStages.length" class="funnel-track">
            <template v-for="(st, idx) in funnelStages" :key="st.node_id">
              <div v-if="idx > 0" class="funnel-connector">→</div>
              <div class="funnel-card">
                <div class="funnel-card-top">
                  <div>
                    <span class="stage-badge">Stage {{ st.stage_index + 1 }}</span>
                    <span class="funnel-stage-name">{{ st.name }}</span>
                  </div>
                  <el-tag size="small" :type="modeTagType(st.execution_mode)">
                    {{ modeShort(st.execution_mode) }}
                  </el-tag>
                </div>
                <div class="funnel-stage-meta mono-sub">
                  <span>{{ st.node_id }}</span>
                  <span>· {{ st.harness_type }}</span>
                  <span v-if="st.queue_id">· 队列 {{ st.queue_id }}</span>
                  <span>· 并发≤{{ st.max_concurrency }}</span>
                </div>
                <div class="stacked-bar" style="margin: 10px 0 8px">
                  <div
                    v-for="seg in computeFunnelSegments(st)"
                    :key="seg.key"
                    class="stacked-seg"
                    :style="{ width: seg.pct + '%', background: seg.color }"
                    :title="`${seg.label}: ${seg.count} (${seg.pct}%)`"
                  />
                </div>
                <div class="funnel-counts-grid">
                  <span style="color: #059669">通过 {{ st.pass_count }}</span>
                  <span style="color: #6366f1">运行 {{ st.running }}</span>
                  <span style="color: #64748b">待跑 {{ st.pending + st.queued }}</span>
                  <span style="color: #d97706">拒收 {{ st.reject_count }}</span>
                  <span style="color: #ef4444">异常 {{ st.error_count }}</span>
                  <span style="color: #94a3b8">跳过 {{ st.skipped_count }}</span>
                </div>
                <div class="funnel-card-foot">
                  <span>完结通过率 <strong>{{ st.pass_rate }}%</strong></span>
                  <el-button
                    v-if="perms.canRerun"
                    size="small"
                    link
                    type="primary"
                    @click="openRerunDialog({ stageIndex: st.stage_index, onlyFailedOrRejected: true })"
                  >
                    补跑本阶段失败题
                  </el-button>
                </div>
              </div>
            </template>
          </div>
          <el-empty v-else description="暂无漏斗数据" :image-size="40" />
        </el-card>

        <!-- 卡片 3：最终归档（TEAM-280 uuid_map） -->
        <el-card v-if="batch" style="margin-bottom: 16px" v-loading="archiveLoading">
          <template #header>
            <div class="card-head-flex">
              <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
                <span>最终归档（全链通过轨迹 uuid_map）</span>
                <el-tag :type="detailArchiveProgress.tagType" size="small">{{ detailArchiveProgress.label }}</el-tag>
                <el-tag size="small" effect="plain">
                  {{
                    detailArchiveProgress.enabled
                      ? (detailArchiveProgress.mode === 'auto_streaming'
                          ? `自动流式微批（每 ${detailArchiveProgress.microBatchSize} 题 + 结束兜底）`
                          : '手动触发归档')
                      : '未开启自动归档'
                  }}
                </el-tag>
              </div>
              <div style="display: flex; gap: 8px">
                <el-button size="small" @click="loadArchiveDetail(false)">刷新归档</el-button>
                <el-button
                  v-if="perms.canArchive"
                  size="small"
                  :type="detailArchiveProgress.isRunning ? 'primary' : (detailArchiveProgress.isRetry ? 'danger' : 'success')"
                  :loading="archiveTriggerLoading || detailArchiveProgress.isRunning"
                  :disabled="detailArchiveProgress.isRunning"
                  @click="openArchiveDialog"
                >
                  {{ detailArchiveProgress.actionLabel }}
                </el-button>
              </div>
            </div>
          </template>

          <div class="archive-kpi-strip">
            <div class="archive-kpi-pill">
              <span class="mini-muted">全链通过</span>
              <strong style="color: #059669">{{ detailArchiveProgress.eligibleCount }}</strong>
            </div>
            <div class="archive-kpi-pill">
              <span class="mini-muted">已归档</span>
              <strong style="color: #059669">{{ detailArchiveProgress.archivedCount }}</strong>
            </div>
            <div class="archive-kpi-pill">
              <span class="mini-muted">待归档</span>
              <strong :style="{ color: detailArchiveProgress.pendingCount > 0 ? '#d97706' : '' }">
                {{ detailArchiveProgress.pendingCount }}
              </strong>
            </div>
            <div class="archive-kpi-pill">
              <span class="mini-muted">最近失败</span>
              <strong :style="{ color: detailArchiveProgress.failedCount > 0 ? '#ef4444' : '' }">
                {{ detailArchiveProgress.failedCount }}
              </strong>
            </div>
            <div class="archive-kpi-pill">
              <span class="mini-muted">最近归档</span>
              <strong>{{ formatTimeShort(detailArchiveInfo?.last_archived_at || batch.archive_summary?.last_archived_at) }}</strong>
            </div>
          </div>

          <div v-if="detailArchiveProgress.isRunning" class="archive-progress-panel">
            <div class="archive-progress-head">
              <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap">
                <el-tag type="primary" size="small" effect="dark">{{ detailArchiveProgress.progressPhaseLabel }}</el-tag>
                <span v-if="detailArchiveProgress.activeRunId" class="mono mini-muted">{{ detailArchiveProgress.activeRunId }}</span>
                <span class="mini-muted">已耗时 {{ formatDurationMs(detailArchiveProgress.elapsedMs) }}</span>
              </div>
              <strong style="color: var(--el-color-primary); font-variant-numeric: tabular-nums">
                {{ detailArchiveProgress.progressPercent }}%
              </strong>
            </div>
            <el-progress
              :percentage="detailArchiveProgress.progressPercent"
              :stroke-width="12"
              :striped="true"
              :striped-flow="true"
              :duration="10"
              :show-text="false"
            />
            <div class="archive-progress-foot">
              <span class="archive-progress-msg">{{ detailArchiveProgress.progressMessage || '后台归档执行中，请勿重复点击…' }}</span>
              <span class="mini-muted" style="white-space: nowrap">
                轨迹 {{ detailArchiveProgress.processedCases }}/{{ detailArchiveProgress.totalCases }} ·
                落盘 {{ detailArchiveProgress.writtenFiles }}/{{ detailArchiveProgress.totalFiles }} ·
                上传 {{ detailArchiveProgress.uploadedFiles }}/{{ detailArchiveProgress.totalUploadFiles }}
              </span>
            </div>
          </div>

          <el-alert
            v-if="detailArchiveProgress.lastError && !detailArchiveProgress.isRunning"
            type="error"
            show-icon
            :closable="false"
            style="margin-top: 10px"
            :title="`最近归档异常：${detailArchiveProgress.lastError}`"
          />

          <el-collapse v-if="detailArchiveInfo?.recent_runs?.length" style="margin-top: 12px">
            <el-collapse-item :title="`最近归档执行记录 (${detailArchiveInfo.recent_runs.length})`" name="runs">
              <el-table :data="detailArchiveInfo.recent_runs" size="small" border>
                <el-table-column label="时间" width="155">
                  <template #default="{ row }">{{ formatTimeShort(row.started_at) }}</template>
                </el-table-column>
                <el-table-column prop="trigger_source" label="触发来源" width="115" />
                <el-table-column label="状态" width="95" align="center">
                  <template #default="{ row }">
                    <el-tag
                      size="small"
                      :type="row.status === 'completed' ? 'success' : row.status === 'failed' ? 'danger' : 'primary'"
                    >
                      {{ row.status }}
                    </el-tag>
                  </template>
                </el-table-column>
                <el-table-column label="耗时" width="85" align="right">
                  <template #default="{ row }">{{ formatDurationMs(row.duration_ms) }}</template>
                </el-table-column>
                <el-table-column label="新增 / 更新 / 跳过" width="140" align="center">
                  <template #default="{ row }">
                    +{{ row.added_count }} / ~{{ row.updated_count }} / {{ row.skipped_duplicates }}
                  </template>
                </el-table-column>
                <el-table-column label="成品体积" width="100" align="right">
                  <template #default="{ row }">
                    {{ row.archive_jsonl_bytes > 0 ? formatBytes(row.archive_jsonl_bytes) : '—' }}
                  </template>
                </el-table-column>
                <el-table-column label="目标路径 / 异常" min-width="240">
                  <template #default="{ row }">
                    <code class="mono">{{ row.target_obs_path }}</code>
                    <div v-if="row.error_message" style="color: #ef4444; font-size: 11px; margin-top: 2px">
                      {{ row.error_message }}
                    </div>
                  </template>
                </el-table-column>
              </el-table>
            </el-collapse-item>
          </el-collapse>
        </el-card>

        <!-- 卡片 4：单题逐阶段执行矩阵（点击任意阶段胶囊直达「日志」Tab） -->
        <el-card>
          <template #header>
            <div class="card-head-flex" style="flex-wrap: wrap; gap: 10px">
              <span>单题逐阶段执行矩阵与产出明细</span>
              <div style="display: flex; gap: 8px; flex-wrap: wrap; align-items: center">
                <el-select
                  v-model="caseFilters.status"
                  placeholder="单题状态"
                  clearable
                  size="small"
                  style="width: 120px"
                  @change="onCaseFilterChange"
                >
                  <el-option v-for="(meta, key) in CASE_STATUS_META" :key="key" :label="meta.label" :value="key" />
                </el-select>
                <el-select
                  v-model="caseFilters.verdict"
                  placeholder="终判结果"
                  clearable
                  size="small"
                  style="width: 110px"
                  @change="onCaseFilterChange"
                >
                  <el-option label="pass" value="pass" />
                  <el-option label="reject" value="reject" />
                  <el-option label="error" value="error" />
                </el-select>
                <el-input
                  v-model="caseFilters.q"
                  placeholder="搜索 case_id"
                  clearable
                  size="small"
                  style="width: 180px"
                  @keyup.enter="onCaseFilterChange"
                  @clear="onCaseFilterChange"
                />
                <el-button
                  v-if="perms.canRerun && selectedCaseIds.length > 0"
                  size="small"
                  type="primary"
                  @click="openRerunDialog({ caseIds: selectedCaseIds })"
                >
                  补跑所选 {{ selectedCaseIds.length }} 题
                </el-button>
              </div>
            </div>
          </template>

          <el-table
            :data="casesList"
            v-loading="casesLoading"
            stripe
            border
            style="width: 100%"
            @selection-change="onCaseSelectionChange"
          >
            <el-table-column v-if="perms.canRerun" type="selection" width="44" />
            <el-table-column label="单题 Case ID" min-width="200" fixed="left">
              <template #default="{ row }">
                <div style="display: flex; align-items: center; gap: 6px">
                  <span class="mono strong-text">{{ row.case_id }}</span>
                  <a
                    v-if="row.case_obs_browser_url"
                    :href="row.case_obs_browser_url"
                    target="_blank"
                    rel="noopener noreferrer"
                    class="obs-link"
                    style="font-size: 11px"
                  >
                    OBS ↗
                  </a>
                </div>
                <div v-if="row.short_circuit_stage_index != null" class="sc-note">
                  阶段 {{ row.short_circuit_stage_index + 1 }} 短路：{{ row.short_circuit_reason || row.final_verdict }}
                </div>
              </template>
            </el-table-column>

            <el-table-column label="整体状态" width="105" align="center">
              <template #default="{ row }">
                <el-tag :type="caseStatusType(row.status)" size="small">{{ caseStatusLabel(row.status) }}</el-tag>
              </template>
            </el-table-column>

            <el-table-column
              v-for="st in batch?.stages || []"
              :key="st.node_id"
              :label="`S${st.stage_index + 1} ${st.name}`"
              min-width="185"
            >
              <template #default="{ row }">
                <div
                  v-if="stageCell(row, st.stage_index)"
                  class="stage-cell-box"
                  :class="`st-${stageCell(row, st.stage_index).status}`"
                  @click="jumpToCaseStageLogs(row, st.stage_index)"
                >
                  <div class="stage-cell-top">
                    <el-tag size="small" :type="stageRunTagType(stageCell(row, st.stage_index).status)">
                      {{ stageRunLabel(stageCell(row, st.stage_index).status) }}
                    </el-tag>
                    <span v-if="stageCell(row, st.stage_index).attempt > 0" class="attempt-pill">
                      att-{{ String(stageCell(row, st.stage_index).attempt).padStart(3, '0') }}
                    </span>
                  </div>
                  <div class="stage-cell-sub">
                    <span class="mini-muted">
                      {{ stageCell(row, st.stage_index).sandbox_id ? (stageCell(row, st.stage_index).sandbox_released ? '沙箱已释放' : '运行中') : '未执行' }}
                    </span>
                    <span class="inspect-hint">查看日志 ›</span>
                  </div>
                </div>
              </template>
            </el-table-column>

            <el-table-column label="操作" width="150" fixed="right" align="center">
              <template #default="{ row }">
                <div style="display: inline-flex; gap: 6px">
                  <el-button size="small" @click="jumpToCaseStageLogs(row, 0)">日志</el-button>
                  <el-button
                    v-if="perms.canRerun"
                    size="small"
                    @click="openRerunDialog({ caseIds: [row.case_id] })"
                  >
                    补跑
                  </el-button>
                </div>
              </template>
            </el-table-column>
          </el-table>

          <div v-if="casePagination.total > 0" class="case-pagination-bar">
            <span class="mini-muted">共 {{ casePagination.total }} 题</span>
            <el-pagination
              v-model:current-page="casePagination.page"
              v-model:page-size="casePagination.pageSize"
              :total="casePagination.total"
              :page-sizes="[20, 50, 100, 200]"
              layout="total, sizes, prev, pager, next, jumper"
              small
              background
              @current-change="onCasePageChange"
              @size-change="onCasePageSizeChange"
            />
          </div>
        </el-card>
      </el-tab-pane>
    </el-tabs>

    <!-- 长文本详情弹窗（对齐 InstanceDetail.vue） -->
    <el-dialog v-model="fullTextOpen" :title="fullTextTitle" width="720px" top="18vh" append-to-body destroy-on-close>
      <div class="full-text">{{ fullTextValue }}</div>
      <template #footer>
        <el-button size="small" @click="copyFullText">复制</el-button>
        <el-button size="small" type="primary" @click="fullTextOpen = false">关闭</el-button>
      </template>
    </el-dialog>

    <!-- 配置快照查看弹窗（对齐 InstanceDetail.vue 配置文件弹窗） -->
    <el-dialog
      v-model="snapshotViewerOpen"
      :fullscreen="snapshotFullscreen"
      :width="snapshotFullscreen ? undefined : '960px'"
      top="6vh"
      class="cfg-dialog"
      append-to-body
      destroy-on-close
    >
      <template #header>
        <div class="cfg-dialog-head">
          <span class="sec-head">
            <el-icon class="sec-head-icon"><Document /></el-icon>
            配置快照 · {{ activeSnapshotTab }}
          </span>
          <div class="cfg-dialog-ops">
            <el-button size="small" :icon="CopyDocument" @click="copySnapshotContent">复制</el-button>
            <el-button size="small" :icon="Download" @click="downloadSnapshot()">下载</el-button>
            <el-button size="small" :icon="FullScreen" @click="snapshotFullscreen = !snapshotFullscreen">
              {{ snapshotFullscreen ? '退出全屏' : '全屏' }}
            </el-button>
          </div>
        </div>
      </template>
      <el-tabs v-model="activeSnapshotTab" class="cfg-dialog-tabs">
        <el-tab-pane v-for="sf in snapshotFiles" :key="sf.name" :label="sf.name" :name="sf.name" />
      </el-tabs>
      <div class="cfg-search">
        <el-input v-model="snapshotQuery" size="default" clearable placeholder="搜索配置项…" :prefix-icon="Search" />
      </div>
      <div class="cfg-code" :class="{ 'is-full': snapshotFullscreen }">
        <div
          v-for="ln in snapshotLines"
          :key="ln.n"
          class="cfg-line"
          :class="{ 'is-hit': ln.hit }"
        >
          <span class="cfg-ln">{{ ln.n }}</span>
          <span class="cfg-text">{{ ln.raw }}</span>
        </div>
      </div>
    </el-dialog>

    <!-- 定点补跑弹窗 -->
    <el-dialog v-model="rerunDialog.visible" title="按题 / 按阶段定点补跑" width="540px" destroy-on-close>
      <el-form label-width="130px">
        <el-form-item label="目标单题">
          <div v-if="rerunDialog.caseIds.length">
            <el-tag
              v-for="cid in rerunDialog.caseIds"
              :key="cid"
              size="small"
              closable
              style="margin: 0 6px 6px 0"
              @close="removeRerunCase(cid)"
            >
              {{ cid }}
            </el-tag>
          </div>
          <span v-else class="mini-muted">未指定具体单题：将扫描批次内全部符合条件的单题</span>
        </el-form-item>
        <el-form-item label="补跑起始阶段">
          <el-select v-model="rerunDialog.stageIndex" placeholder="自动从各题短路/未通过阶段开始" clearable style="width: 100%">
            <el-option
              v-for="st in batch?.stages || []"
              :key="st.stage_index"
              :label="`Stage ${st.stage_index + 1}: ${st.name} (${st.node_id})`"
              :value="st.stage_index"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="过滤条件">
          <el-checkbox v-model="rerunDialog.onlyFailedOrRejected">仅补跑失败 / 拒收 / 跳过 / 取消的阶段</el-checkbox>
        </el-form-item>
        <el-form-item label="流转策略">
          <el-checkbox v-model="rerunDialog.continueDownstream">补跑通过后继续流式推进后续阶段</el-checkbox>
        </el-form-item>
        <el-form-item label="上游校验覆盖">
          <el-checkbox v-model="rerunDialog.allowWithoutUpstreamPass">允许上游未通过时强制重跑</el-checkbox>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="rerunDialog.visible = false">取消</el-button>
        <el-button type="primary" :loading="rerunDialog.submitting" @click="submitRerun">提交补跑</el-button>
      </template>
    </el-dialog>

    <!-- 最终归档确认弹窗 -->
    <el-dialog
      v-model="archiveDialog.visible"
      :title="archiveDialog.retryFailed ? '重试最终归档（uuid_map）' : '触发最终归档（全链通过轨迹 uuid_map）'"
      width="560px"
      destroy-on-close
    >
      <el-descriptions :column="4" border size="small" style="margin-bottom: 14px">
        <el-descriptions-item label="全链通过">{{ detailArchiveProgress.eligibleCount }}</el-descriptions-item>
        <el-descriptions-item label="已归档">{{ detailArchiveProgress.archivedCount }}</el-descriptions-item>
        <el-descriptions-item label="待归档">{{ detailArchiveProgress.pendingCount }}</el-descriptions-item>
        <el-descriptions-item label="最近失败">{{ detailArchiveProgress.failedCount }}</el-descriptions-item>
      </el-descriptions>
      <div v-if="detailArchiveProgress.isRunning" class="archive-progress-panel" style="margin-bottom: 14px">
        <div class="archive-progress-head">
          <el-tag type="primary" size="small" effect="dark">{{ detailArchiveProgress.progressPhaseLabel }}</el-tag>
          <strong style="color: var(--el-color-primary)">{{ detailArchiveProgress.progressPercent }}%</strong>
        </div>
        <el-progress
          :percentage="detailArchiveProgress.progressPercent"
          :stroke-width="10"
          :striped="true"
          :striped-flow="true"
          :duration="10"
          :show-text="false"
        />
        <div class="mini-muted" style="margin-top: 6px">
          {{ detailArchiveProgress.progressMessage || '已有归档任务在后台执行，请等待完成，无需重复提交。' }}
        </div>
      </div>
      <el-form label-width="135px">
        <el-form-item label="归档目标 OBS 路径">
          <el-input
            v-model="archiveDialog.targetObsPath"
            :disabled="!archiveDialog.allowOverride || detailArchiveProgress.isRunning"
            placeholder="留空沿用批次默认归档路径"
            clearable
          />
          <div v-if="archiveDialogTargetError" style="color: #ef4444; font-size: 12px; margin-top: 4px">
            {{ archiveDialogTargetError }}
          </div>
          <div class="mini-muted" style="margin-top: 4px">
            归档任务将在后台异步执行，页面实时展示读取、落盘与 OBS 增量上传（-u -f）进度，不会因大文件超时中断。
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="archiveDialog.visible = false">关闭</el-button>
        <el-button
          :type="archiveDialog.retryFailed ? 'danger' : 'success'"
          :loading="archiveTriggerLoading || detailArchiveProgress.isRunning"
          :disabled="Boolean(archiveDialogTargetError) || detailArchiveProgress.isRunning"
          @click="submitTriggerArchive"
        >
          {{
            detailArchiveProgress.isRunning
              ? '归档执行中，请勿重复提交'
              : (archiveDialog.retryFailed ? '确认重试归档' : '确认执行归档')
          }}
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  ArrowDown,
  Box,
  CircleCheckFilled,
  CircleCloseFilled,
  Clock,
  CopyDocument,
  Cpu,
  DataLine,
  Document,
  Download,
  Files,
  FolderOpened,
  FullScreen,
  Postcard,
  Refresh,
  RefreshLeft,
  Search,
  Setting,
  Share,
  Timer,
  TrendCharts,
  User,
  VideoPause,
  VideoPlay,
  View,
} from '@element-plus/icons-vue'
import {
  cancelChain,
  deleteChain,
  getChain,
  getChainArchive,
  getChainFunnel,
  getChainOptions,
  getChainStageLogs,
  listChainCases,
  pauseChain,
  rerunChain,
  resumeChain,
  startChain,
  triggerChainArchive,
} from '../api/chains'
import EChart from '../components/EChart.vue'
import ParamGroups from '../components/ParamGroups.vue'
import { useAuthStore } from '../stores/auth'
import { useHarnessStore } from '../stores/harness'
import {
  CASE_STATUS_META,
  EXECUTION_MODE_META,
  STAGE_RUN_STATUS_META,
  buildArchiveTriggerPayload,
  buildChainDetailParamGroups,
  buildRerunPayload,
  computeChainPermissions,
  computeFunnelSegments,
  formatBytes,
  formatDurationMs,
  formatTimeShort,
  getErrorCodeDisplay,
  summarizeArchiveProgress,
  validateArchiveTargetPath,
} from '../utils/chainHelpers'

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()
const harnessStore = useHarnessStore()

const batchId = computed(() => String(route.params.id || ''))
const serverRole = ref('')
const perms = computed(() => computeChainPermissions(serverRole.value || authStore.role))

const VALID_TABS = ['config', 'logs', 'outputs']
const activeTab = ref(VALID_TABS.includes(route.query.tab) ? String(route.query.tab) : 'config')

const loading = ref(false)
const opLoading = ref(false)
const batch = ref(null)
const funnelStages = ref([])
const detailArchiveInfo = ref(null)
const archiveLoading = ref(false)
const archiveTriggerLoading = ref(false)

let pollTimer = null
let archivePollTimer = null
let archivePollInFlight = false
const watchingArchiveRunId = ref('')

// ==================== Tab 同步 ====================
watch(
  () => route.query.tab,
  (t) => {
    if (t && VALID_TABS.includes(String(t)) && activeTab.value !== String(t)) {
      activeTab.value = String(t)
    }
  },
)

watch(activeTab, (tab) => {
  if (route.query.tab !== tab) {
    router.replace({ query: { ...route.query, tab } })
  }
  if (tab === 'logs' && logCases.value.length === 0) {
    loadLogCases(false)
  }
  if (tab === 'outputs') {
    loadCases(false)
    loadArchiveDetail(true)
  }
})

// ==================== 状态与操作可用性 ====================
const statusColor = (s) =>
  ({ running: 'success', paused: 'warning', completed: 'info', failed: 'danger', cancelled: 'danger', created: '' }[s] || '')
const statusText = (s) =>
  ({ running: '运行中', paused: '已暂停', completed: '已完成', failed: '有失败', cancelled: '已取消', created: '待启动' }[s] || s)
const caseStatusLabel = (s) => CASE_STATUS_META[s]?.label || s || '—'
const caseStatusType = (s) => CASE_STATUS_META[s]?.tagType || 'info'
const stageRunLabel = (s) => STAGE_RUN_STATUS_META[s]?.label || s || '—'
const stageRunTagType = (s) => STAGE_RUN_STATUS_META[s]?.tagType || 'info'
const modeShort = (m) => EXECUTION_MODE_META[m]?.short || m
const modeTagType = (m) => EXECUTION_MODE_META[m]?.tagType || 'info'
const harnessTagStyle = (t) => harnessStore.tagStyle(t)
const harnessLabel = (t) => harnessStore.label(t)

const canStartOrResume = computed(() => ['created', 'paused'].includes(batch.value?.status))
const canPause = computed(() => batch.value?.status === 'running')
const canCancel = computed(() => ['running', 'paused'].includes(batch.value?.status))
const failedOrRejectedCount = computed(
  () => (Number(batch.value?.case_counts?.failed) || 0) + (Number(batch.value?.case_counts?.rejected) || 0),
)

const detailArchiveProgress = computed(() =>
  summarizeArchiveProgress(detailArchiveInfo.value || batch.value?.archive_summary || {}),
)

// ==================== 配置信息 Tab：6 概览卡 + 环形图 + ParamGroups ====================
const statCards = computed(() => {
  const b = batch.value || {}
  const cc = b.case_counts || {}
  const total = Number(b.total_cases) || 0
  const completed = Number(cc.completed) || 0
  const bad = (Number(cc.failed) || 0) + (Number(cc.rejected) || 0)
  const running = Number(cc.running) || 0
  const pending = Number(cc.pending) || 0
  const rate = total > 0 ? Math.round((completed / total) * 1000) / 10 : 0
  return [
    { key: 'total', label: '总任务', value: total, icon: Files, color: '#475569', tint: '#eef2f7' },
    { key: 'completed', label: '全链通过', value: completed, icon: CircleCheckFilled, color: '#0ca30c', tint: '#e8f6e8' },
    { key: 'failed', label: '失败 / 拒收', value: bad, icon: CircleCloseFilled, color: bad > 0 ? '#d03b3b' : '#475569', tint: '#fdecec' },
    { key: 'running', label: '流转中', value: running, icon: VideoPlay, color: '#c98500', tint: '#fdf3e0' },
    { key: 'pending', label: '待调度', value: pending, icon: Timer, color: '#475569', tint: '#eef2f7' },
    { key: 'rate', label: '全链通过率', value: `${rate}%`, icon: DataLine, color: '#6366f1', tint: '#eeeefc' },
  ]
})

const outcomeItems = computed(() => {
  const cc = batch.value?.case_counts || {}
  const defs = [
    { key: 'completed', label: '全链通过', value: Number(cc.completed) || 0, color: '#0ca30c' },
    { key: 'rejected', label: '质检拒收', value: Number(cc.rejected) || 0, color: '#c98500' },
    { key: 'failed', label: '执行失败', value: Number(cc.failed) || 0, color: '#d03b3b' },
    { key: 'running', label: '流转中', value: Number(cc.running) || 0, color: '#6366f1' },
    { key: 'pending', label: '待调度', value: Number(cc.pending) || 0, color: '#8a8a85' },
  ]
  const total = defs.reduce((s, d) => s + d.value, 0)
  return defs
    .filter((d) => d.value > 0)
    .map((d) => ({ ...d, pct: total ? Math.round((d.value / total) * 1000) / 10 : 0 }))
})

const outcomeTotal = computed(() => outcomeItems.value.reduce((s, d) => s + d.value, 0))

const outcomeOption = computed(() => ({
  tooltip: {
    trigger: 'item',
    formatter: (p) => `${p.name}<br/><b>${p.value}</b> 题（${p.percent}%）`,
  },
  series: [
    {
      type: 'pie',
      radius: ['58%', '82%'],
      center: ['50%', '50%'],
      avoidLabelOverlap: true,
      itemStyle: { borderColor: '#fff', borderWidth: 2, borderRadius: 2 },
      label: { show: false },
      emphasis: { scale: false, label: { show: false } },
      labelLine: { show: false },
      data: outcomeItems.value.map((o) => ({
        name: o.label,
        value: o.value,
        itemStyle: { color: o.color },
      })),
    },
  ],
}))

const paramGroups = computed(() =>
  buildChainDetailParamGroups(batch.value, {
    harnessLabelFn: (t) => harnessStore.label(t),
    icons: { Setting, FolderOpened, Cpu, User, Box, Share },
  }),
)

// ==================== 长文本弹窗 & 配置快照查看弹窗 ====================
const fullTextOpen = ref(false)
const fullTextTitle = ref('')
const fullTextValue = ref('')

function clipText(v, n = 24) {
  const s = v == null ? '' : String(v)
  return s.length > n ? `${s.slice(0, n)}…` : s
}
function openFullText(title, value) {
  fullTextTitle.value = title
  fullTextValue.value = value == null || value === '' ? '-' : String(value)
  fullTextOpen.value = true
}
async function copyFullText() {
  try {
    await navigator.clipboard.writeText(fullTextValue.value)
    ElMessage.success('已复制')
  } catch {
    ElMessage.warning('复制失败')
  }
}
async function copyObsRoot() {
  if (!batch.value?.obs_root) return
  try {
    await navigator.clipboard.writeText(batch.value.obs_root)
    ElMessage.success('已复制 OBS 根目录')
  } catch {
    ElMessage.warning('复制失败')
  }
}

const snapshotViewerOpen = ref(false)
const snapshotFullscreen = ref(false)
const activeSnapshotTab = ref('stages.json')
const snapshotQuery = ref('')

const snapshotFiles = computed(() => {
  const b = batch.value
  if (!b) return []
  const list = [
    { name: 'stages.json', data: b.stages || [] },
    { name: 'create_params.json', data: b.create_params || {} },
    { name: 'obs_inputs.json', data: b.obs_inputs || { obs_root: b.obs_root, task_configs_obs: b.task_configs_obs } },
    { name: 'archive_config.json', data: b.archive_config || {} },
  ]
  if (b.config_template_snapshot) {
    list.push({ name: 'template_snapshot.json', data: b.config_template_snapshot })
  }
  return list
})

const currentSnapshotText = computed(() => {
  const f = snapshotFiles.value.find((x) => x.name === activeSnapshotTab.value) || snapshotFiles.value[0]
  return f ? JSON.stringify(f.data, null, 2) : ''
})

const snapshotLines = computed(() => {
  const q = snapshotQuery.value.trim().toLowerCase()
  return currentSnapshotText.value.split('\n').map((raw, i) => ({
    n: i + 1,
    raw,
    hit: Boolean(q) && raw.toLowerCase().includes(q),
  }))
})

function openSnapshotViewer(name) {
  if (name) activeSnapshotTab.value = name
  else if (!snapshotFiles.value.some((f) => f.name === activeSnapshotTab.value)) {
    activeSnapshotTab.value = snapshotFiles.value[0]?.name || 'stages.json'
  }
  snapshotQuery.value = ''
  snapshotViewerOpen.value = true
}

async function copySnapshotContent() {
  try {
    await navigator.clipboard.writeText(currentSnapshotText.value)
    ElMessage.success('已复制配置快照')
  } catch {
    ElMessage.warning('复制失败')
  }
}

function downloadSnapshot() {
  const blob = new Blob([currentSnapshotText.value], { type: 'application/json;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `${batchId.value}-${activeSnapshotTab.value}`
  a.click()
  URL.revokeObjectURL(url)
}

// ==================== 日志 Tab（三栏日志中心） ====================
const logLeftView = ref('all')
const logCaseSearch = ref('')
const logCaseStatusFilter = ref('')
const logCasePage = ref(1)
const logCasePageSize = 50
const logCaseTotal = ref(0)
const logCases = ref([])
const logCasesLoading = ref(false)

const selectedLogCaseId = ref('')
const selectedLogStageIndex = ref(0)
const selectedLogAttempt = ref(null)
const selectedLogRun = ref(null)
const selectedLogText = ref('')
const selectedLogArtifacts = ref([])
const stageLogsLoading = ref(false)
const logFilterKeyword = ref('')
const logTerminalRef = ref(null)

const selectedLogCaseObj = computed(() => logCases.value.find((c) => c.case_id === selectedLogCaseId.value) || null)
const selectedLogStageMeta = computed(
  () => (selectedLogCaseObj.value?.stages || []).find((s) => s.stage_index === selectedLogStageIndex.value) || null,
)
const selectedStageAttempts = computed(() => selectedLogStageMeta.value?.attempts || [])

const filteredLogLines = computed(() => {
  const raw = String(selectedLogText.value || '')
  if (!raw) return []
  const lines = raw.split('\n')
  const kw = logFilterKeyword.value.trim().toLowerCase()
  if (!kw) return lines
  return lines.filter((l) => l.toLowerCase().includes(kw))
})

function caseDotColor(status) {
  return {
    completed: '#10b981',
    running: '#6366f1',
    rejected: '#f59e0b',
    failed: '#ef4444',
    pending: '#94a3b8',
    cancelled: '#94a3b8',
  }[status] || '#94a3b8'
}

function logLineClass(line) {
  const low = String(line || '').toLowerCase()
  if (low.includes('error') || low.includes('traceback') || low.includes('failed')) return 'log-error'
  if (low.includes('warn')) return 'log-warn'
  if (low.includes('pass') || low.includes('success') || low.includes('completed')) return 'log-success'
  return ''
}

async function loadLogCases(silent = false) {
  if (!batchId.value) return
  if (!silent) logCasesLoading.value = true
  try {
    const params = {
      limit: logCasePageSize,
      offset: (Math.max(1, logCasePage.value) - 1) * logCasePageSize,
    }
    if (logLeftView.value === 'problem') {
      params.status = 'failed'
    } else if (logCaseStatusFilter.value) {
      params.status = logCaseStatusFilter.value
    }
    if (logCaseSearch.value.trim()) params.q = logCaseSearch.value.trim()

    if (logLeftView.value === 'problem') {
      const [failRes, rejRes] = await Promise.all([
        listChainCases(batchId.value, { ...params, status: 'failed' }, { silent }),
        listChainCases(batchId.value, { ...params, status: 'rejected' }, { silent }),
      ])
      const merged = [...(failRes?.items || []), ...(rejRes?.items || [])]
      logCases.value = merged
      logCaseTotal.value = (Number(failRes?.total) || 0) + (Number(rejRes?.total) || 0)
    } else {
      const res = await listChainCases(batchId.value, params, { silent })
      logCases.value = res?.items || []
      logCaseTotal.value = Number(res?.total ?? logCases.value.length) || 0
    }

    if (!selectedLogCaseId.value && logCases.value.length > 0) {
      await selectLogCase(logCases.value[0])
    } else if (selectedLogCaseId.value && !logCases.value.some((c) => c.case_id === selectedLogCaseId.value)) {
      if (logCases.value.length > 0) await selectLogCase(logCases.value[0])
    }
  } catch {
    // ignore
  } finally {
    if (!silent) logCasesLoading.value = false
  }
}

function onLogFilterChange() {
  logCasePage.value = 1
  loadLogCases(false)
}

async function selectLogCase(caseRow, targetStageIdx = null) {
  if (!caseRow) return
  selectedLogCaseId.value = caseRow.case_id
  const stages = caseRow.stages || []
  let sIdx = targetStageIdx !== null && targetStageIdx !== undefined ? Number(targetStageIdx) : 0
  if (targetStageIdx === null || targetStageIdx === undefined) {
    const activeSt = stages.find((s) => s.attempt > 0 && s.status !== 'pass') || [...stages].reverse().find((s) => s.attempt > 0) || stages[0]
    sIdx = activeSt ? activeSt.stage_index : 0
  }
  await selectLogStage(sIdx)
}

async function selectLogStage(stageIdx) {
  selectedLogStageIndex.value = Number(stageIdx) || 0
  const st = (selectedLogCaseObj.value?.stages || []).find((s) => s.stage_index === selectedLogStageIndex.value)
  selectedLogAttempt.value = st && st.attempt > 0 ? st.attempt : null
  await loadSelectedStageLogs(false)
}

async function loadSelectedStageLogs(silent = false) {
  if (!batchId.value || !selectedLogCaseId.value) return
  const st = selectedLogStageMeta.value
  if (st && st.attempt <= 0) {
    selectedLogRun.value = null
    selectedLogText.value = ''
    selectedLogArtifacts.value = []
    return
  }
  if (!silent) stageLogsLoading.value = true
  try {
    const res = await getChainStageLogs(
      batchId.value,
      selectedLogCaseId.value,
      selectedLogStageIndex.value,
      selectedLogAttempt.value,
      { silent: true },
    )
    selectedLogRun.value = res?.run || null
    selectedLogText.value = res?.logs || ''
    selectedLogArtifacts.value = res?.artifacts || []
  } catch {
    if (!silent) {
      selectedLogRun.value = null
      selectedLogText.value = ''
      selectedLogArtifacts.value = []
    }
  } finally {
    if (!silent) stageLogsLoading.value = false
  }
}

function scrollLogToBottom() {
  nextTick(() => {
    if (logTerminalRef.value) {
      logTerminalRef.value.scrollTop = logTerminalRef.value.scrollHeight
    }
  })
}

async function copyStageLogs() {
  if (!selectedLogText.value) return ElMessage.warning('暂无日志内容')
  try {
    await navigator.clipboard.writeText(selectedLogText.value)
    ElMessage.success('已复制日志')
  } catch {
    ElMessage.warning('复制失败')
  }
}

async function jumpToCaseStageLogs(caseRow, stageIndex) {
  activeTab.value = 'logs'
  if (!logCases.value.some((c) => c.case_id === caseRow.case_id)) {
    logCases.value = [caseRow, ...logCases.value]
  }
  await selectLogCase(caseRow, stageIndex)
}

// ==================== 输出 Tab：单题矩阵 + 归档 + 补跑 ====================
const casesLoading = ref(false)
const casesList = ref([])
const selectedCaseIds = ref([])
const caseFilters = reactive({ status: '', verdict: '', q: '' })
const casePagination = reactive({ page: 1, pageSize: 50, total: 0 })

function stageCell(caseRow, stageIndex) {
  return (caseRow.stages || []).find((s) => s.stage_index === stageIndex) || null
}

async function loadCases(silent = false) {
  if (!batchId.value) return
  if (!silent) casesLoading.value = true
  try {
    const params = {
      limit: casePagination.pageSize,
      offset: (Math.max(1, casePagination.page) - 1) * casePagination.pageSize,
    }
    if (caseFilters.status) params.status = caseFilters.status
    if (caseFilters.verdict) params.verdict = caseFilters.verdict
    if (caseFilters.q) params.q = caseFilters.q
    const res = await listChainCases(batchId.value, params, { silent })
    casesList.value = res?.items || []
    casePagination.total = Number(res?.total ?? casesList.value.length) || 0
  } catch {
    // ignore
  } finally {
    if (!silent) casesLoading.value = false
  }
}

function onCaseFilterChange() {
  casePagination.page = 1
  loadCases(false)
}
function onCasePageChange(page) {
  casePagination.page = page
  selectedCaseIds.value = []
  loadCases(false)
}
function onCasePageSizeChange(size) {
  casePagination.pageSize = size
  casePagination.page = 1
  selectedCaseIds.value = []
  loadCases(false)
}
function onCaseSelectionChange(rows) {
  selectedCaseIds.value = (rows || []).map((r) => r.case_id)
}

// 定点补跑
const rerunDialog = reactive({
  visible: false,
  submitting: false,
  caseIds: [],
  stageIndex: null,
  onlyFailedOrRejected: false,
  continueDownstream: true,
  allowWithoutUpstreamPass: false,
})

function openRerunDialog(opts = {}) {
  if (!perms.value.canRerun) return
  rerunDialog.caseIds = Array.isArray(opts.caseIds) ? [...opts.caseIds] : []
  rerunDialog.stageIndex = opts.stageIndex !== undefined && opts.stageIndex !== null ? Number(opts.stageIndex) : null
  rerunDialog.onlyFailedOrRejected = Boolean(opts.onlyFailedOrRejected)
  rerunDialog.continueDownstream = true
  rerunDialog.allowWithoutUpstreamPass = false
  rerunDialog.visible = true
}
function removeRerunCase(cid) {
  rerunDialog.caseIds = rerunDialog.caseIds.filter((x) => x !== cid)
}
async function submitRerun() {
  rerunDialog.submitting = true
  try {
    const body = buildRerunPayload({
      caseIds: rerunDialog.caseIds,
      stageIndex: rerunDialog.stageIndex,
      onlyFailedOrRejected: rerunDialog.onlyFailedOrRejected,
      continueDownstream: rerunDialog.continueDownstream,
      allowWithoutUpstreamPass: rerunDialog.allowWithoutUpstreamPass,
    })
    const res = await rerunChain(batchId.value, body)
    ElMessage.success(`已提交 ${res?.scheduled_count || 0} 条定点补跑任务`)
    rerunDialog.visible = false
    await loadDetail(false)
  } catch {
    // interceptor 已提示
  } finally {
    rerunDialog.submitting = false
  }
}

// 最终归档
const archiveDialog = reactive({
  visible: false,
  retryFailed: false,
  allowOverride: true,
  targetObsPath: '',
})
const archiveDialogTargetError = computed(
  () => validateArchiveTargetPath(archiveDialog.targetObsPath, { allowEmpty: true }).error,
)

function stopArchiveProgressPolling() {
  if (archivePollTimer) {
    clearInterval(archivePollTimer)
    archivePollTimer = null
  }
  archivePollInFlight = false
}

function startArchiveProgressPolling(runId = '') {
  if (runId) watchingArchiveRunId.value = String(runId)
  if (archivePollTimer) return
  archivePollTimer = setInterval(async () => {
    if (archivePollInFlight || !batchId.value) return
    archivePollInFlight = true
    try {
      const res = await getChainArchive(batchId.value, {}, { silent: true })
      if (!res) return
      const prevRunning = detailArchiveProgress.value.isRunning
      detailArchiveInfo.value = res
      const nowRunning = Boolean(res.is_running) || res.status === 'running'
      if (!nowRunning) {
        const trackedId = watchingArchiveRunId.value
        watchingArchiveRunId.value = ''
        stopArchiveProgressPolling()
        const finishedRun =
          (trackedId && (res.recent_runs || []).find((r) => r.id === trackedId)) ||
          res.last_run ||
          null
        if (prevRunning || trackedId) {
          if (res.status === 'failed' || finishedRun?.status === 'failed') {
            ElMessage.error(`归档失败：${finishedRun?.error_message || res.last_error || '未知错误'}`)
          } else {
            ElMessage.success(
              `归档完成：新增 ${finishedRun?.added_count || 0}、更新 ${finishedRun?.updated_count || 0}、跳过 ${finishedRun?.skipped_duplicates || 0}`,
            )
          }
        }
        await loadDetail(false)
      }
    } catch {
      // ignore transient poll error
    } finally {
      archivePollInFlight = false
    }
  }, 1500)
}

async function loadArchiveDetail(silent = true) {
  if (!batchId.value) return
  if (!silent) archiveLoading.value = true
  try {
    const res = await getChainArchive(batchId.value, {}, { silent })
    if (res) {
      detailArchiveInfo.value = res
      if (res.is_running || res.status === 'running') {
        startArchiveProgressPolling(res.active_run_id || res.progress?.archive_run_id || '')
      }
    }
  } catch {
    // ignore
  } finally {
    if (!silent) archiveLoading.value = false
  }
}

function openArchiveDialog() {
  if (!perms.value.canArchive) return
  const info = detailArchiveInfo.value || batch.value?.archive_summary || {}
  const cfg = detailArchiveInfo.value?.archive_config || batch.value?.archive_config || {}
  archiveDialog.retryFailed = detailArchiveProgress.value.isRetry
  archiveDialog.allowOverride = cfg.allow_override_at_archive !== undefined ? Boolean(cfg.allow_override_at_archive) : true
  archiveDialog.targetObsPath = String(info.target_obs_path || cfg.target_obs_path || '')
  archiveDialog.visible = true
}

async function submitTriggerArchive() {
  if (archiveTriggerLoading.value || detailArchiveProgress.value.isRunning) {
    ElMessage.info('已有归档任务正在执行中，请等待完成')
    return
  }
  const { payload, error } = buildArchiveTriggerPayload({
    targetObsPath: archiveDialog.allowOverride ? archiveDialog.targetObsPath : '',
    retryFailed: archiveDialog.retryFailed,
    asyncMode: true,
  })
  if (error || !payload) {
    ElMessage.warning(error || '归档路径校验失败')
    return
  }
  archiveTriggerLoading.value = true
  try {
    const res = await triggerChainArchive(batchId.value, payload)
    if (res?.archive) detailArchiveInfo.value = res.archive
    if (res?.status === 'running') {
      const runId = res.archive_run_id || res.progress?.archive_run_id || ''
      if (res.already_running) {
        ElMessage.info('已有同目标归档任务执行中，已自动关联实时进度')
      } else {
        ElMessage.info('已启动后台归档任务，可在页面实时查看进度')
      }
      archiveDialog.visible = false
      startArchiveProgressPolling(runId)
      return
    }
    if (res?.status === 'failed') {
      ElMessage.error(`归档失败：${res.error_message || '未知错误'}`)
    } else {
      ElMessage.success(
        `归档完成：新增 ${res?.added_count || 0}、更新 ${res?.updated_count || 0}、跳过 ${res?.skipped_duplicates || 0}`,
      )
      archiveDialog.visible = false
    }
    await loadDetail(false)
  } catch {
    // interceptor 已提示
  } finally {
    archiveTriggerLoading.value = false
  }
}

// ==================== 顶部操作命令 ====================
async function handleCommand(cmd) {
  if (!batch.value) return
  if (cmd === 'copy') {
    router.push({ path: '/create', query: { mode: 'chain', copy_from: batch.value.id } })
    return
  }
  if (cmd === 'sameTemplate') {
    router.push({ path: '/create', query: { mode: 'chain', template_id: batch.value.config_template_id } })
    return
  }
  if (cmd === 'rerun') {
    openRerunDialog({ onlyFailedOrRejected: true })
    return
  }
  if (cmd === 'archive') {
    openArchiveDialog()
    return
  }
  if (cmd === 'cancel' || cmd === 'delete') {
    const label = cmd === 'cancel' ? '停止并取消该链式批次' : '永久删除该链式批次'
    try {
      await ElMessageBox.confirm(`确认${label}（${batch.value.name}）？`, '提示', { type: 'warning' })
    } catch {
      return
    }
  }
  opLoading.value = true
  try {
    if (cmd === 'start') {
      if (batch.value.status === 'paused') {
        await resumeChain(batch.value.id)
        ElMessage.success('已恢复执行')
      } else {
        await startChain(batch.value.id)
        ElMessage.success('已启动')
      }
    } else if (cmd === 'pause') {
      await pauseChain(batch.value.id)
      ElMessage.success('已暂停')
    } else if (cmd === 'cancel') {
      await cancelChain(batch.value.id)
      ElMessage.success('已取消')
    } else if (cmd === 'delete') {
      await deleteChain(batch.value.id)
      ElMessage.success('已删除')
      router.push('/dashboard')
      return
    }
    await loadDetail(false)
  } catch {
    // interceptor 已提示
  } finally {
    opLoading.value = false
  }
}

// ==================== 核心加载与轮询 ====================
async function loadDetail(showSpinner = false) {
  if (!batchId.value) return
  if (showSpinner) loading.value = true
  try {
    const [batchRes, funnelRes, archiveRes] = await Promise.all([
      getChain(batchId.value, { silent: !showSpinner }),
      getChainFunnel(batchId.value, { silent: true }),
      getChainArchive(batchId.value, {}, { silent: true }).catch(() => null),
    ])
    batch.value = batchRes
    funnelStages.value = funnelRes?.funnel || batchRes?.funnel || []
    if (archiveRes) {
      detailArchiveInfo.value = archiveRes
      if (archiveRes.is_running || archiveRes.status === 'running') {
        startArchiveProgressPolling(archiveRes.active_run_id || archiveRes.progress?.archive_run_id || '')
      }
    }

    if (activeTab.value === 'outputs') {
      await loadCases(true)
    } else if (activeTab.value === 'logs') {
      await loadLogCases(true)
      if (selectedLogCaseId.value) {
        await loadSelectedStageLogs(true)
      }
    }
  } catch {
    if (showSpinner) router.push('/dashboard')
  } finally {
    if (showSpinner) loading.value = false
  }
}

watch(batchId, async (newId, oldId) => {
  if (!newId || newId === oldId) return
  stopArchiveProgressPolling()
  watchingArchiveRunId.value = ''
  batch.value = null
  funnelStages.value = []
  detailArchiveInfo.value = null
  casesList.value = []
  casePagination.page = 1
  casePagination.total = 0
  selectedCaseIds.value = []
  logCases.value = []
  logCasePage.value = 1
  logCaseTotal.value = 0
  selectedLogCaseId.value = ''
  selectedLogStageIndex.value = 0
  selectedLogAttempt.value = null
  selectedLogRun.value = null
  selectedLogText.value = ''
  selectedLogArtifacts.value = []
  await loadDetail(true)
  if (activeTab.value === 'logs') await loadLogCases(false)
  else if (activeTab.value === 'outputs') await loadCases(false)
})

onMounted(async () => {
  harnessStore.load()
  getChainOptions({ silent: true })
    .then((res) => {
      if (res?.role) serverRole.value = res.role
    })
    .catch(() => {})

  await loadDetail(true)
  if (activeTab.value === 'logs') {
    await loadLogCases(false)
  } else if (activeTab.value === 'outputs') {
    await loadCases(false)
  }
  if (route.query.rerun === '1' && perms.value.canRerun) {
    openRerunDialog({ onlyFailedOrRejected: true })
  }

  pollTimer = setInterval(() => {
    const isRunning = batch.value?.status === 'running' || detailArchiveInfo.value?.status === 'running'
    if (isRunning) {
      loadDetail(false)
    }
  }, 6000)
})

onUnmounted(() => {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
  stopArchiveProgressPolling()
})
</script>

<style scoped>
.header-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 16px;
  gap: 12px;
  flex-wrap: wrap;
}
.header-ops {
  display: flex;
  align-items: center;
  gap: 8px;
}
.title-row {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}
.title-seq {
  flex: 0 0 auto;
  font-size: 13px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--text-muted);
  background: var(--bg-hover);
  border: 1px solid var(--border-color);
  border-radius: 6px;
  padding: 1px 8px;
}
.title-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.detail-tabs {
  margin-top: 4px;
}

/* ---- 配置信息 tab（与 InstanceDetail.vue 同源） ---- */
.stat-grid {
  display: grid;
  grid-template-columns: repeat(6, 1fr);
  gap: 12px;
  margin-bottom: 20px;
}
@media (max-width: 1200px) {
  .stat-grid {
    grid-template-columns: repeat(3, 1fr);
  }
}
.stat-card {
  background: #fff;
  border: 1px solid var(--border-color);
  border-radius: var(--radius-md);
  padding: 14px 16px;
  display: flex;
  align-items: center;
  gap: 12px;
  box-shadow: var(--shadow-sm);
}
.stat-icon {
  flex: 0 0 40px;
  width: 40px;
  height: 40px;
  border-radius: 10px;
  display: flex;
  align-items: center;
  justify-content: center;
}
.stat-body {
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.stat-num {
  font-size: 26px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  color: var(--text-primary);
  line-height: 1.15;
}
.stat-label {
  font-size: 13px;
  color: var(--text-muted);
  margin-bottom: 2px;
}

.cfg-row {
  align-items: stretch;
}
.cfg-row > .el-col > .el-card {
  height: 100%;
}
.sec-head {
  display: flex;
  align-items: center;
  gap: 8px;
  font-weight: 600;
  color: var(--text-primary);
}
.sec-head-icon {
  color: var(--accent-purple);
  font-size: 17px;
}
.err-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.err-head-total {
  font-size: 12px;
  color: var(--text-muted);
}
.info-desc :deep(.el-descriptions__label) {
  white-space: nowrap;
}
.clip-text {
  cursor: pointer;
  border-bottom: 1px dashed var(--border-color);
}
.clip-text:hover {
  color: var(--accent-purple);
  border-bottom-color: var(--accent-purple);
}
.full-text {
  font-family: 'Cascadia Code', 'Fira Code', monospace;
  white-space: pre-wrap;
  word-break: break-all;
  line-height: 1.7;
}
.obs-link {
  color: var(--accent-purple);
  text-decoration: none;
  font-size: 12px;
}
.obs-link:hover {
  text-decoration: underline;
}

/* 环形图 + 图例 */
.donut-wrap {
  display: flex;
  align-items: center;
  gap: 12px;
}
.donut-chart {
  position: relative;
  flex: 1 1 auto;
  min-width: 0;
}
.donut-center {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  pointer-events: none;
}
.donut-total {
  font-size: 22px;
  font-weight: 700;
  color: var(--text-primary);
  line-height: 1.1;
  font-variant-numeric: tabular-nums;
}
.donut-total-label {
  font-size: 11px;
  color: var(--text-muted);
  margin-top: 2px;
}
.donut-legend {
  flex: 0 0 152px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.donut-item {
  display: grid;
  grid-template-columns: 10px 1fr auto auto;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  color: var(--text-secondary);
}
.donut-item .dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
}
.donut-count {
  font-weight: 600;
  color: var(--text-primary);
  font-variant-numeric: tabular-nums;
}
.donut-pct {
  color: var(--text-muted);
  font-size: 12px;
  min-width: 42px;
  text-align: right;
}

.stage-mini-section {
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px solid var(--border-color);
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.stage-mini-head {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-secondary);
}
.stage-mini-top {
  display: flex;
  justify-content: space-between;
  font-size: 12px;
  margin-bottom: 4px;
}
.stage-mini-name {
  color: var(--text-secondary);
  font-weight: 500;
}
.stage-mini-rate {
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
}

.stacked-bar {
  display: flex;
  height: 8px;
  border-radius: 999px;
  overflow: hidden;
  background: #f1f5f9;
}
.stacked-seg {
  height: 100%;
  transition: width 0.25s ease;
}

/* 右栏阶段拓扑 */
.topo-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.topo-item {
  border: 1px solid var(--border-color);
  border-radius: 8px;
  padding: 10px 12px;
  background: #fcfcfd;
}
.topo-item-top {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 4px;
}
.topo-name {
  font-size: 13px;
  color: var(--text-primary);
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.topo-meta {
  font-size: 11px;
  color: var(--text-muted);
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  margin-bottom: 6px;
}
.topo-counts {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}
.topo-archive-box {
  margin-top: 4px;
  padding: 10px 12px;
  border-radius: 8px;
  background: #f8fafc;
  border: 1px dashed var(--border-color);
}
.topo-archive-top,
.topo-archive-sub {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.topo-archive-sub {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-muted);
}

.stage-badge {
  display: inline-block;
  font-size: 11px;
  font-weight: 700;
  color: #4f46e5;
  background: #eef2ff;
  padding: 1px 7px;
  border-radius: 999px;
}
.param-empty {
  color: var(--text-muted);
}

/* 配置快照摘要与弹窗（同 InstanceDetail.vue） */
.cfg-summary {
  display: flex;
  gap: 12px;
  align-items: flex-start;
}
.cfg-summary-icon {
  flex: 0 0 40px;
  width: 40px;
  height: 40px;
  border-radius: 10px;
  background: #eeeefc;
  color: var(--accent-purple);
  display: flex;
  align-items: center;
  justify-content: center;
}
.cfg-summary-main {
  flex: 1;
  min-width: 0;
}
.cfg-summary-title {
  font-weight: 600;
  color: var(--text-primary);
}
.cfg-summary-sub {
  font-size: 12px;
  color: var(--text-muted);
  margin-top: 2px;
}
.cfg-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 10px;
}
.cfg-chip {
  cursor: pointer;
}
.cfg-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 12px;
}
.cfg-dialog-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.cfg-dialog-ops {
  display: flex;
  gap: 8px;
}
.cfg-search {
  margin-bottom: 10px;
}
.cfg-code {
  background: #1e293b;
  border-radius: var(--radius-sm);
  padding: 12px 0;
  max-height: 60vh;
  overflow: auto;
  font-family: 'Cascadia Code', 'Fira Code', monospace;
  font-size: 13px;
  line-height: 1.6;
}
.cfg-code.is-full {
  max-height: calc(100vh - 280px);
}
.cfg-line {
  display: flex;
  padding: 0 12px;
}
.cfg-line.is-hit {
  background: rgba(245, 158, 11, 0.22);
}
.cfg-ln {
  flex: 0 0 44px;
  text-align: right;
  padding-right: 12px;
  color: #64748b;
  user-select: none;
}
.cfg-text {
  flex: 1;
  color: #e2e8f0;
  white-space: pre-wrap;
  word-break: break-all;
}

/* ---- 日志 Tab：三栏日志中心（同 InstanceDetail.vue） ---- */
.logc {
  display: flex;
  gap: 12px;
  align-items: stretch;
  height: calc(100vh - 230px);
  min-height: 460px;
}
.logc-left {
  width: 290px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
  border: 1px solid var(--border-color);
  border-radius: var(--radius-md);
  padding: 10px;
  background: #fff;
  min-height: 0;
}
.logc-left-switch {
  width: 100%;
  display: flex;
}
.logc-left-switch :deep(.el-radio-button) {
  flex: 1;
}
.logc-left-switch :deep(.el-radio-button__inner) {
  width: 100%;
}
.logc-filters {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.logc-hint {
  color: var(--text-muted);
  font-size: 12px;
  padding: 2px 4px;
}
.logc-list {
  flex: 1;
  min-height: 0;
}
.logc-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 8px;
  border-radius: 6px;
  cursor: pointer;
  font-size: 13px;
}
.logc-item:hover {
  background: var(--bg-hover);
}
.logc-item.active {
  background: var(--el-color-primary-light-9, #ede9fe);
  font-weight: 600;
}
.logc-item-main {
  flex: 1;
  min-width: 0;
}
.logc-item-name {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.logc-item-sub {
  color: var(--text-muted);
  font-size: 11px;
}
.task-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex-shrink: 0;
}
.logc-pager {
  justify-content: center;
  padding: 6px 0 2px;
}

.logc-mid {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.logc-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
  padding: 12px 14px;
  margin-bottom: 10px;
  background: #fff;
  border: 1px solid var(--border-color);
  border-radius: var(--radius-md);
}
.logc-card-main {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}
.logc-card-icon {
  font-size: 20px;
  color: var(--accent-purple);
}
.logc-card-name {
  font-size: 14px;
  font-weight: 600;
}
.logc-card-sub {
  color: var(--text-muted);
  font-size: 12px;
  max-width: 440px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.logc-card-meta {
  display: flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
  font-size: 12px;
}
.logc-card-meta > div {
  display: inline-flex;
  align-items: center;
  white-space: nowrap;
}
.logc-k {
  color: var(--text-muted);
  margin-right: 4px;
  font-size: 12px;
}
.logc-v {
  font-family: 'Cascadia Code', monospace;
  font-size: 12px;
}
.err-code {
  font-family: 'Cascadia Code', monospace;
  background: #fef2f2;
  color: #dc2626;
  padding: 1px 6px;
  border-radius: 4px;
  font-size: 12px;
}
.log-stage-pills {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}
.toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
  flex-wrap: wrap;
}
.log-container {
  flex: 1;
  min-height: 0;
  background: #1e293b;
  color: #e2e8f0;
  padding: 12px 14px;
  border-radius: var(--radius-md);
  overflow-y: auto;
  font-family: 'Cascadia Code', 'Fira Code', monospace;
  font-size: 12.5px;
  line-height: 1.55;
}
.log-line {
  padding: 1px 0;
  white-space: pre-wrap;
  word-break: break-all;
}
.log-error {
  color: #f87171;
}
.log-warn {
  color: #fbbf24;
}
.log-success {
  color: #34d399;
}
.log-empty {
  color: #94a3b8;
  text-align: center;
  padding: 40px 16px;
}

.logc-right {
  width: 280px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  border: 1px solid var(--border-color);
  border-radius: var(--radius-md);
  padding: 10px;
  background: #fff;
}
.logc-right-head {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 14px;
  font-weight: 600;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--border-color);
  margin-bottom: 6px;
}
.logc-timeline {
  flex: 1;
  min-height: 0;
}
.tl-item {
  display: flex;
  gap: 10px;
  padding: 8px 6px;
  position: relative;
  border-radius: 6px;
}
.tl-clickable {
  cursor: pointer;
}
.tl-clickable:hover {
  background: var(--bg-hover);
}
.tl-active {
  background: #ede9fe;
}
.tl-error {
  background: #fef2f2;
}
.tl-dot {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  flex-shrink: 0;
  margin-top: 5px;
}
.tl-body {
  flex: 1;
  min-width: 0;
}
.tl-title {
  font-size: 12.5px;
  font-weight: 600;
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.tl-ts {
  color: var(--text-muted);
  font-size: 11px;
  margin-top: 2px;
}
.tl-detail {
  font-size: 11px;
  margin-top: 2px;
  word-break: break-all;
}
.right-sub-head {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
  margin: 12px 0 6px;
  padding-top: 8px;
  border-top: 1px solid var(--border-color);
}
.artifact-mini-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.artifact-mini-row {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  font-size: 11px;
  padding: 3px 6px;
  background: #f8fafc;
  border-radius: 4px;
}
.receipt-mini-pre {
  background: #f8fafc;
  border: 1px solid var(--border-color);
  border-radius: 6px;
  padding: 8px;
  font-size: 11px;
  max-height: 220px;
  overflow: auto;
  margin: 0;
}

/* ---- 输出 Tab ---- */
.path-strip {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.path-label {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-secondary);
}
.path-val {
  font-size: 12.5px;
  word-break: break-all;
}
.card-head-flex {
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.funnel-track {
  display: flex;
  align-items: stretch;
  gap: 12px;
  overflow-x: auto;
  padding-bottom: 4px;
}
.funnel-connector {
  display: flex;
  align-items: center;
  font-size: 18px;
  color: var(--text-muted);
  font-weight: 700;
}
.funnel-card {
  flex: 1 1 260px;
  min-width: 240px;
  border: 1px solid var(--border-color);
  border-radius: 10px;
  padding: 12px 14px;
  background: #fcfcfd;
}
.funnel-card-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}
.funnel-stage-name {
  font-weight: 600;
  margin-left: 6px;
  font-size: 13px;
}
.funnel-stage-meta {
  font-size: 11px;
  color: var(--text-muted);
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.funnel-counts-grid {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 4px 8px;
  font-size: 12px;
  margin-bottom: 8px;
}
.funnel-card-foot {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 12px;
  color: var(--text-secondary);
  border-top: 1px solid var(--border-color-light);
  padding-top: 6px;
}
.archive-kpi-strip {
  display: flex;
  gap: 12px;
  flex-wrap: wrap;
}
.archive-kpi-pill {
  flex: 1 1 120px;
  background: #f8fafc;
  border: 1px solid var(--border-color);
  border-radius: 8px;
  padding: 8px 12px;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.archive-progress-panel {
  margin-top: 12px;
  padding: 12px 14px;
  border-radius: 8px;
  background: #f5f7ff;
  border: 1px solid #dbeafe;
}
.archive-progress-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}
.archive-progress-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  margin-top: 8px;
  font-size: 12px;
}
.archive-progress-msg {
  color: var(--text-secondary);
  word-break: break-all;
}
.stage-cell-box {
  border: 1px solid var(--border-color);
  border-radius: 6px;
  padding: 6px 8px;
  cursor: pointer;
  transition: all 0.15s ease;
}
:deep(.el-tag) {
  white-space: nowrap;
  flex-shrink: 0;
}
.stage-cell-box:hover {
  border-color: var(--accent-purple);
  background: #f5f3ff;
}
.stage-cell-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}
.stage-cell-sub {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-top: 4px;
  font-size: 11px;
}
.attempt-pill {
  font-size: 11px;
  color: var(--text-muted);
  font-family: monospace;
}
.inspect-hint {
  color: var(--accent-purple);
}
.sc-note {
  font-size: 11px;
  color: #d97706;
  margin-top: 2px;
}
.case-pagination-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-top: 12px;
}
.mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
.mono-sub {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
.strong-text {
  font-weight: 600;
}
.mini-muted {
  font-size: 12px;
  color: var(--text-muted);
}
</style>

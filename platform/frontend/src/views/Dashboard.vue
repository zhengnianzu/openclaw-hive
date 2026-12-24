<template>
  <div>
    <div class="header-row">
      <h2>任务管理</h2>
      <div class="header-actions">
        <el-button @click="router.push('/config-templates')">配置模板</el-button>
        <el-button v-if="canCreateAnyTask" type="primary" data-testid="btn-create-task" @click="goCreateTask">
          <el-icon><Plus /></el-icon> 新建任务
        </el-button>
      </div>
    </div>

    <div class="resource-panel">
      <div class="resource-panel-head">
        <span class="resource-panel-title">当前资源使用情况</span>
        <span class="resource-panel-hint">按当前存活沙箱数 × 沙箱配置计算（含普通任务与链式编排）</span>
      </div>

      <div class="resource-panel-body">
        <!-- CPU -->
        <div class="resource-card">
          <div class="resource-card-head">
            <el-icon :size="18" style="color:#6366f1"><Cpu /></el-icon>
            <span>CPU 核数</span>
          </div>
          <div class="resource-main">
            <div class="resource-main-left">
              <div class="resource-value">
                <span class="resource-used">{{ fmtNum(usedCpu) }}</span>
                <span class="resource-sep">/</span>
                <span class="resource-total">{{ totalCpu ? fmtNum(totalCpu) : '—' }}</span>
                <span class="resource-unit">核</span>
              </div>
              <div class="resource-sub">上限 {{ fmtNum(usedCpuLimit) }} 核</div>
              <el-progress
                :percentage="cpuPercent" :show-text="false" :stroke-width="10"
                :color="percentColor(cpuPercent)" />
              <div class="resource-percent">{{ totalCpu ? cpuPercent.toFixed(0) + '%' : '未配置总量' }}</div>
            </div>
            <div class="legend">
              <div class="legend-row"><i class="dot" style="background:#6366f1"></i>运行中任务<b>{{ fmtNum(runningCpu) }} 核</b></div>
              <div class="legend-row"><i class="dot" style="background:#f59e0b"></i>排队中任务<b>{{ fmtNum(queuedCpu) }} 核</b></div>
              <div class="legend-row"><i class="dot" style="background:#cbd5e1"></i>可用<b>{{ totalCpu ? fmtNum(availCpu) + ' 核' : '—' }}</b></div>
            </div>
          </div>
        </div>

        <!-- 内存 -->
        <div class="resource-card">
          <div class="resource-card-head">
            <el-icon :size="18" style="color:#8b5cf6"><Coin /></el-icon>
            <span>内存</span>
          </div>
          <div class="resource-main">
            <div class="resource-main-left">
              <div class="resource-value">
                <span class="resource-used">{{ fmtGi(usedMem) }}</span>
                <span class="resource-sep">/</span>
                <span class="resource-total">{{ totalMem ? fmtGi(totalMem) : '—' }}</span>
              </div>
              <div class="resource-sub">上限 {{ fmtGi(usedMemLimit) }}</div>
              <el-progress
                :percentage="memPercent" :show-text="false" :stroke-width="10"
                :color="percentColor(memPercent)" />
              <div class="resource-percent">{{ totalMem ? memPercent.toFixed(0) + '%' : '未配置总量' }}</div>
            </div>
            <div class="legend">
              <div class="legend-row"><i class="dot" style="background:#8b5cf6"></i>运行中任务<b>{{ fmtGi(runningMem) }}</b></div>
              <div class="legend-row"><i class="dot" style="background:#f59e0b"></i>排队中任务<b>{{ fmtGi(queuedMem) }}</b></div>
              <div class="legend-row"><i class="dot" style="background:#cbd5e1"></i>可用<b>{{ totalMem ? fmtGi(availMem) : '—' }}</b></div>
            </div>
          </div>
        </div>

        <!-- 沙箱并发：合并普通任务运行中沙箱 + 链式编排活跃沙箱 -->
        <div class="resource-card">
          <div class="resource-card-head">
            <el-icon :size="18" style="color:#0ea5e9"><Grid /></el-icon>
            <span>沙箱并发</span>
          </div>
          <div class="resource-main">
            <div class="resource-main-left">
              <div class="resource-value">
                <span class="resource-used">{{ fmtNum(totalActiveSandboxes) }}</span>
                <span class="resource-sep">/</span>
                <span class="resource-total">{{ maxSandboxes ? fmtNum(maxSandboxes) : '—' }}</span>
                <span class="resource-unit">个</span>
              </div>
              <div class="resource-sub">
                普通 {{ fmtNum(totalRunningPods) }} · 链式 {{ fmtNum(unifiedStats.activeChainSandboxes) }} · 可用 {{ maxSandboxes ? fmtNum(availSandboxes) + ' 个' : '—' }}
              </div>
              <el-progress
                :percentage="sandboxPercent" :show-text="false" :stroke-width="10"
                :color="percentColor(sandboxPercent)" />
              <div class="resource-percent">{{ maxSandboxes ? sandboxPercent.toFixed(0) + '%' : '未配置总量' }}</div>
            </div>
          </div>
        </div>

        <!-- 统一任务统计（普通任务 + 链式编排合并口径） -->
        <div class="resource-card task-card">
          <div class="resource-card-head">
            <el-icon :size="18" style="color:#64748b"><Histogram /></el-icon>
            <span>任务统计</span>
          </div>
          <div class="resource-main">
            <div class="resource-main-left">
              <div class="resource-value">
                <span class="resource-used">{{ fmtNum(unifiedStats.recentRunning) }}</span>
                <span class="resource-sep">/</span>
                <span class="resource-total">{{ fmtNum(unifiedStats.recentWaiting) }}</span>
                <span class="resource-unit">运行 / 待排</span>
              </div>
              <div class="resource-sub">最近 {{ unifiedStats.recentTotal }} 条任务</div>
              <el-progress
                :percentage="unifiedStats.activePercent" :show-text="false" :stroke-width="10"
                :color="percentColor(unifiedStats.activePercent)" />
              <div class="resource-percent">
                运行 {{ unifiedStats.recentRunning }} / 待排 {{ unifiedStats.recentWaiting }} ·
                {{ unifiedStats.recentActive ? unifiedStats.activePercent.toFixed(0) + '%' : '无活跃任务' }}
              </div>
            </div>
            <div class="legend">
              <div class="legend-row"><i class="dot" style="background:#94a3b8"></i>全部<b>{{ fmtNum(unifiedStats.totalAll) }}</b></div>
              <div class="legend-row"><i class="dot" style="background:#059669"></i>已完成<b>{{ fmtNum(unifiedStats.doneAll) }}</b></div>
              <div class="legend-row"><i class="dot" style="background:#ef4444"></i>失败<b>{{ fmtNum(unifiedStats.failedAll) }}</b></div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 任务类型筛选（方案 A：同一列表混排 + 类型筛选） -->
    <div class="type-filter-row">
      <div class="type-pills" role="tablist" aria-label="任务类型筛选">
        <button
          type="button"
          class="type-pill"
          :class="{ active: taskTypeFilter === 'all' }"
          data-testid="type-filter-all"
          @click="setTaskTypeFilter('all')"
        >
          <span>全部</span>
          <span class="type-pill-count">{{ fmtNum(unifiedStats.totalAll) }}</span>
        </button>
        <button
          type="button"
          class="type-pill"
          :class="{ active: taskTypeFilter === 'normal' }"
          data-testid="type-filter-normal"
          @click="setTaskTypeFilter('normal')"
        >
          <span>普通任务</span>
          <span class="type-pill-count">{{ fmtNum(unifiedStats.normalTotal) }}</span>
        </button>
        <button
          type="button"
          class="type-pill"
          :class="{ active: taskTypeFilter === 'chain' }"
          data-testid="type-filter-chain"
          @click="setTaskTypeFilter('chain')"
        >
          <span>链式编排</span>
          <span class="type-pill-count">{{ fmtNum(unifiedStats.chainTotal) }}</span>
        </button>
      </div>
      <el-button size="default" :loading="loading" @click="loadTasks(false)">
        <el-icon><Refresh /></el-icon>&nbsp;刷新
      </el-button>
    </div>

    <div class="filter-bar">
      <!-- 序号搜索：支持精确号（2794）与多个号（2794,2800 / 空格分隔） -->
      <el-input v-model="seqSearch" placeholder="序号" clearable size="default"
        style="width:120px" :prefix-icon="Search" />
      <el-select v-model="statusFilter" placeholder="状态" size="default" style="width:140px">
        <el-option v-for="opt in UNIFIED_STATUS_OPTIONS" :key="opt.value" :label="opt.label" :value="opt.value" />
      </el-select>
      <el-select v-model="queueFilter" placeholder="任务队列" clearable filterable
        size="default" style="width:200px" :filter-method="onQueueFilterInput">
        <el-option label="全部" value="" />
        <el-option label="未入队" value="__none__" />
        <el-option v-for="q in matchedQueueOptions" :key="q.id" :label="q.id" :value="q.id" />
      </el-select>
      <el-select v-model="harnessFilter" placeholder="Harness筛选" clearable size="default" style="width:140px">
        <el-option v-for="t in harnessFilterOptions" :key="t" :label="harnessLabel(t)" :value="t" />
      </el-select>
      <el-select v-model="userFilter" placeholder="创建者筛选" clearable filterable size="default" style="width:160px">
        <el-option v-for="u in userOptions" :key="u" :label="u" :value="u" />
      </el-select>
      <el-select v-model="imageFilter" placeholder="镜像筛选" clearable filterable
        size="default" style="width:200px">
        <el-option v-for="img in imageOptions" :key="img.value"
          :label="img.label" :value="img.value" />
      </el-select>
      <el-select v-model="imageOsFilter" placeholder="镜像系统" clearable size="default" style="width:140px">
        <el-option v-for="o in SANDBOX_TYPES" :key="o.value" :label="o.label" :value="o.value" />
      </el-select>
      <el-date-picker v-model="dateRange" type="daterange" range-separator="~"
        start-placeholder="开始" end-placeholder="结束" value-format="YYYY-MM-DD"
        size="default" style="width:220px" clearable />
      <el-input v-model="nameSearch" placeholder="搜索任务名称 / ID" clearable size="default" style="width:250px" :prefix-icon="Search" />
    </div>

    <div class="glass-card" style="padding:0;overflow:hidden">
      <el-table :data="pagedRows" row-key="row_key" v-loading="loading" stripe style="width:100%" border>
        <el-table-column prop="seq" label="序号" width="80" align="center" sortable>
          <template #default="{ row }">
            <span style="color:var(--text-muted);font-variant-numeric:tabular-nums">
              {{ row.seq || '—' }}
            </span>
          </template>
        </el-table-column>

        <el-table-column label="类型" width="98" align="center">
          <template #default="{ row }">
            <el-tag
              v-if="row.task_kind === TASK_KIND_CHAIN"
              size="small"
              type="primary"
              effect="light"
              class="kind-tag kind-tag-chain"
            >
              链式编排
            </el-tag>
            <el-tag
              v-else
              size="small"
              type="info"
              effect="plain"
              class="kind-tag kind-tag-normal"
            >
              普通任务
            </el-tag>
          </template>
        </el-table-column>

        <el-table-column prop="name" label="任务名称" min-width="210" resizable>
          <template #default="{ row }">
            <div v-if="row.task_kind === TASK_KIND_CHAIN" class="task-name-cell">
              <div class="task-name-main">
                <el-link
                  type="primary"
                  :underline="false"
                  class="task-name-link"
                  :title="row.name"
                  @click="goRowDetail(row)"
                >
                  {{ row.name }}
                </el-link>
                <span class="stage-chip">{{ row.stage_count || 1 }}阶段</span>
                <span v-if="row.current_stage" class="stage-chip stage-chip-active">
                  S{{ row.current_stage.stage_index + 1 }} 运行中
                </span>
              </div>
              <div class="task-name-sub">
                <span class="mono-sub">{{ row.id }}</span>
                <span v-if="row.config_template_id" class="tpl-sub">
                  · 模板 #{{ row.config_template_id }}
                </span>
              </div>
            </div>
            <div v-else class="task-name-main">
              <el-link
                type="primary"
                :underline="false"
                class="task-name-link"
                :title="row.name"
                @click="goRowDetail(row)"
              >
                {{ row.name }}
              </el-link>
              <el-tooltip v-if="row.suffix_api_keys" content="模型 Key 带沙箱后缀（自部署模型归因）" placement="top">
                <span style="color:#f56c6c;flex:0 0 auto;cursor:help">✱</span>
              </el-tooltip>
            </div>
          </template>
        </el-table-column>

        <el-table-column prop="harness_type" label="Harness" width="150" align="center" resizable>
          <template #default="{ row }">
            <el-tag :style="{ ...harnessTagStyle(row.harness_type), maxWidth: '132px', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }" size="default">
              {{ harnessLabel(row.harness_type) }}
            </el-tag>
          </template>
        </el-table-column>

        <el-table-column v-if="imageFilter || imageOsFilter" label="镜像" width="200"
          align="center" show-overflow-tooltip resizable>
          <template #default="{ row }">
            <el-tooltip :content="row.image_address || row.image_name || '未记录镜像'" placement="top">
              <span style="display:inline-flex;align-items:center;gap:4px">
                <el-tag :type="sandboxTypeMeta(row.sandbox_type).tagType" size="small">
                  {{ sandboxTypeMeta(row.sandbox_type).shortLabel }}
                </el-tag>
                <span class="img-name">{{ shortImageName(row.image_name || row.image_address) }}</span>
              </span>
            </el-tooltip>
          </template>
        </el-table-column>

        <el-table-column prop="status" label="状态" width="90" resizable>
          <template #default="{ row }">
            <el-tag :type="unifiedStatusColor(row.status)" size="small">{{ unifiedStatusText(row.status) }}</el-tag>
          </template>
        </el-table-column>

        <el-table-column v-if="queueFilter && queueFilter !== '__none__'"
          label="队列位置" width="130" align="center" resizable>
          <template #default="{ row }">
            <template v-if="row.task_kind === TASK_KIND_NORMAL">
              <span v-if="row.status === 'queued'" class="mono-num" style="color:#e6a23c">
                {{ queuePositionLabel(row) }}
              </span>
              <span v-else class="mono-num">-</span>
              <el-tooltip v-if="row.status === 'queued' && isJumped(row)"
                content="已插队：下一个空出的槽位优先放行" placement="top">
                <el-tag type="danger" size="small" effect="plain" style="margin-left:4px">插队</el-tag>
              </el-tooltip>
            </template>
            <span v-else class="mono-num">-</span>
          </template>
        </el-table-column>

        <el-table-column label="进度" width="175" resizable>
          <template #default="{ row }">
            <template v-if="row.task_kind === TASK_KIND_CHAIN">
              <el-progress
                :percentage="chainProgressInfo(row).pct"
                :stroke-width="8"
                :show-text="false"
                :color="progressColor"
              />
              <div class="progress-meta">
                <span class="mono-num">{{ chainProgressInfo(row).finished }}/{{ chainProgressInfo(row).total }}</span>
                <span v-if="row.active_sandboxes" class="active-sbx-hint">⚡{{ row.active_sandboxes }}</span>
                <span v-else-if="row.archive_summary?.archived_count > 0" class="archive-hint">
                  归档 {{ row.archive_summary.archived_count }}
                </span>
              </div>
            </template>
            <template v-else>
              <el-progress :percentage="normalProgress(row)" :stroke-width="8" :show-text="false"
                :color="progressColor" />
              <div class="progress-meta">
                <span v-if="row.status === 'preparing'" class="mono-num" style="color:#e6a23c">
                  下载 {{ prepareProgress[row.id]?.downloaded_configs ?? 0 }} 个
                </span>
                <span v-else class="mono-num">{{ row.completed_tasks + row.failed_tasks }}/{{ row.total_tasks }}</span>
                <span v-if="timeEstimates[row.id]">
                  {{ formatDuration(timeEstimates[row.id].estimated_remaining_seconds) }}
                </span>
              </div>
            </template>
          </template>
        </el-table-column>

        <el-table-column label="成功" width="78" align="center" resizable>
          <template #default="{ row }">
            <el-tooltip
              v-if="row.task_kind === TASK_KIND_CHAIN"
              placement="top"
              :content="`首阶段产出通过 ${firstStagePass(row)} 题；全链全部阶段通过请看 DONE 列`"
            >
              <span class="mono-num" style="color:#059669">{{ firstStagePass(row) }}</span>
            </el-tooltip>
            <el-tooltip
              v-else
              placement="top"
              content="流水线跑完且没抛异常的任务数（沙箱起来了、模型调通了、轨迹已上传）。注意它不代表任务真的做完 —— 那看 DONE 列。"
            >
              <span class="mono-num" style="color:#059669">{{ row.completed_tasks }}</span>
            </el-tooltip>
          </template>
        </el-table-column>

        <el-table-column label="DONE" width="88" align="center" resizable>
          <template #default="{ row }">
            <el-tooltip v-if="row.task_kind === TASK_KIND_CHAIN" placement="top" :content="chainDoneTip(row)">
              <span class="mono-num" :style="{ color: chainDoneColor(row) }">{{ row.case_counts?.completed || 0 }}</span>
            </el-tooltip>
            <el-tooltip v-else placement="top" :content="doneMergedTip(row)">
              <span class="mono-num" :style="{ color: doneTaskColor(row) }">{{ doneMerged(row) }}</span>
            </el-tooltip>
          </template>
        </el-table-column>

        <el-table-column label="失败" width="78" align="center" resizable>
          <template #default="{ row }">
            <el-tooltip
              v-if="row.task_kind === TASK_KIND_CHAIN"
              placement="top"
              :content="`执行异常 ${row.case_counts?.failed || 0} / 质检拒收 ${row.case_counts?.rejected || 0}`"
            >
              <span class="mono-num" :style="{ color: chainFailedTotal(row) > 0 ? '#ef4444' : 'var(--text-muted)' }">
                {{ chainFailedTotal(row) }}
              </span>
            </el-tooltip>
            <span v-else class="mono-num" :style="{ color: row.failed_tasks > 0 ? '#ef4444' : 'var(--text-muted)' }">
              {{ row.failed_tasks }}
            </span>
          </template>
        </el-table-column>

        <el-table-column prop="concurrent_num" label="并发" width="68" align="center" resizable>
          <template #default="{ row }"><span class="mono-num">{{ row.concurrent_num }}</span></template>
        </el-table-column>

        <el-table-column prop="created_by" label="创建者" width="115" show-overflow-tooltip resizable>
          <template #default="{ row }">{{ row.created_by || '—' }}</template>
        </el-table-column>

        <el-table-column prop="created_at" label="创建时间" width="168" resizable>
          <template #default="{ row }">
            <span class="mono-num">{{ formatTaskCreatedAt(row.created_at) }}</span>
          </template>
        </el-table-column>

        <el-table-column label="操作" width="275" fixed="right">
          <template #default="{ row }">
            <div style="display:flex;align-items:center;gap:4px">
              <el-button size="small" @click="goRowDetail(row)">详情</el-button>
              <el-button size="small" type="primary" @click="goRowDetail(row, 'logs')">日志</el-button>
              <el-button size="small" @click="goRowDetail(row, 'outputs')">输出</el-button>

              <!-- 链式编排操作下拉 -->
              <el-dropdown
                v-if="row.task_kind === TASK_KIND_CHAIN"
                trigger="click"
                @command="cmd => handleChainCommand(cmd, row)"
              >
                <el-button size="small" :loading="opLoadingId === row.row_key">
                  更多<el-icon style="margin-left:4px"><ArrowDown /></el-icon>
                </el-button>
                <template #dropdown>
                  <el-dropdown-menu>
                    <el-dropdown-item v-if="row.obs_browser_url" command="openObs">
                      OBS 目录 ↗
                    </el-dropdown-item>
                    <el-dropdown-item v-if="chainPerms.canCreate" command="copy" :divided="!!row.obs_browser_url">
                      复制新建
                    </el-dropdown-item>
                    <el-dropdown-item
                      v-if="chainPerms.canCreate && row.config_template_id"
                      command="sameTemplate"
                    >
                      同模板新建
                    </el-dropdown-item>
                    <el-dropdown-item
                      v-if="chainPerms.canControl && row.status === 'created'"
                      command="start"
                      divided
                    >
                      启动
                    </el-dropdown-item>
                    <el-dropdown-item
                      v-if="chainPerms.canControl && row.status === 'paused'"
                      command="resume"
                      divided
                    >
                      恢复执行
                    </el-dropdown-item>
                    <el-dropdown-item
                      v-if="chainPerms.canControl && row.status === 'running'"
                      command="pause"
                      divided
                    >
                      暂停调度
                    </el-dropdown-item>
                    <el-dropdown-item
                      v-if="chainPerms.canControl && ['running', 'paused'].includes(row.status)"
                      command="cancel"
                    >
                      停止 / 取消
                    </el-dropdown-item>
                    <el-dropdown-item
                      v-if="chainPerms.canRerun && chainFailedTotal(row) > 0 && row.status !== 'running'"
                      command="rerun"
                      divided
                    >
                      重跑失败
                    </el-dropdown-item>
                    <el-dropdown-item
                      v-if="chainPerms.canDelete && row.status !== 'running'"
                      command="delete"
                      divided
                    >
                      删除
                    </el-dropdown-item>
                  </el-dropdown-menu>
                </template>
              </el-dropdown>

              <!-- 普通任务操作下拉 -->
              <el-dropdown v-else trigger="click" @command="cmd => handleNormalCommand(cmd, row)">
                <el-button size="small" :loading="opLoadingId === row.row_key">
                  更多<el-icon style="margin-left:4px"><ArrowDown /></el-icon>
                </el-button>
                <template #dropdown>
                  <el-dropdown-menu>
                    <el-dropdown-item v-if="row.queue_id"
                      @click="router.push(`/instance/${row.id}?tab=queue`)">
                      队列信息
                    </el-dropdown-item>
                    <el-dropdown-item @click="router.push(`/instance/${row.id}?tab=artifacts`)">
                      沙箱交付物
                    </el-dropdown-item>
                    <el-dropdown-item v-if="authStore.isOperator && row.queue_id
                        && row.status === 'queued' && !row.is_jumped"
                      command="jump" divided>插队</el-dropdown-item>
                    <el-dropdown-item v-if="authStore.isOperator && row.queue_id
                        && row.status === 'queued' && row.is_jumped"
                      command="cancelJump" divided>取消插队</el-dropdown-item>
                    <el-dropdown-item v-if="authStore.isOperator" command="copy" divided>复制</el-dropdown-item>
                    <el-dropdown-item v-if="authStore.isOperator && !['running','preparing'].includes(row.status)" command="start">
                      {{ row.status === 'queued' ? '启动（重新加入排队）' : '启动' }}
                    </el-dropdown-item>
                    <el-dropdown-item v-if="authStore.isOperator && ['running','queued'].includes(row.status)" command="stop">
                      {{ row.status === 'queued' ? '停止（退出队列）' : '停止' }}
                    </el-dropdown-item>
                    <el-dropdown-item v-if="authStore.isOperator && row.failed_tasks > 0 && !['running','preparing'].includes(row.status)" command="retry">重跑失败</el-dropdown-item>
                    <el-dropdown-item v-if="authStore.isOperator && !['running','preparing'].includes(row.status)" command="delete" divided>删除</el-dropdown-item>
                  </el-dropdown-menu>
                </template>
              </el-dropdown>
            </div>
          </template>
        </el-table-column>

        <template #empty>
          <el-empty :description="emptyDescription">
            <el-button v-if="canCreateAnyTask" type="primary" @click="goCreateTask">
              新建任务
            </el-button>
          </el-empty>
        </template>
      </el-table>
    </div>

    <div class="pagination-bar" v-if="total > 0">
      <el-pagination
        v-model:current-page="currentPage"
        v-model:page-size="pageSize"
        :total="total"
        :page-sizes="[10, 20, 50]"
        layout="total, sizes, prev, pager, next, jumper"
        background />
    </div>
  </div>
</template>

<script setup>
import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ArrowDown, Search, Cpu, Coin, Histogram, Grid, Plus, Refresh } from '@element-plus/icons-vue'
import api from '../api'
import {
  cancelChain,
  deleteChain,
  getChainOptions,
  listChains,
  pauseChain,
  resumeChain,
  startChain,
} from '../api/chains'
import { useAuthStore } from '../stores/auth'
import { useHarnessStore } from '../stores/harness'
import { SANDBOX_TYPES, sandboxTypeMeta } from '../utils/sandboxTypes'
import { computeChainBatchProgress, computeChainPermissions } from '../utils/chainHelpers'
import {
  TASK_KIND_CHAIN,
  TASK_KIND_NORMAL,
  UNIFIED_STATUS_OPTIONS,
  computeUnifiedDashboardStats,
  computeUnifiedFetchPlan,
  filterChainTasksForUnifiedList,
  formatTaskCreatedAt,
  mergeAndSliceUnifiedTasks,
  mergeHarnessOptions,
  mergeImageOptions,
  mergeUserOptions,
  normalizeTaskTypeFilter,
  shortImageName,
  unifiedStatusColor,
  unifiedStatusText,
} from '../utils/taskListHelpers'

const authStore = useAuthStore()
const harnessStore = useHarnessStore()
const router = useRouter()
const route = useRoute()

const serverRole = ref('')
const chainPerms = computed(() => computeChainPermissions(serverRole.value || authStore.role))
const canCreateAnyTask = computed(() => authStore.isOperator || chainPerms.value.canCreate)

// 核心列表状态（普通任务窗口 + 链式编排全量）
const normalWindow = ref([])
const normalWindowOffset = ref(0)
const normalFilteredTotal = ref(0)
const chainBatches = ref([])
const loading = ref(false)
const hasLoadedOnce = ref(false)
const opLoadingId = ref('')
let loadSeq = 0

// 首页汇总面板数据（普通任务资源占用 / 状态计数 / 下拉选项），来自 /instances/summary
const summary = ref({
  total: 0, done: 0, failed: 0, running: 0, preparing: 0, queued_count: 0,
  active: [], queued: [], recent: {}, users: [], images: {},
})
const resourcePools = ref({ total_cpu: 0, total_memory_gb: 0, max_sandboxes: 0, pools: [] })
const timeEstimates = ref({})
const prepareProgress = ref({})
const queueOptions = ref([])
const queueSearch = ref('')

// 筛选与分页状态
const taskTypeFilter = ref('all')
const seqSearch = ref('')
const statusFilter = ref('')
const queueFilter = ref('')
const harnessFilter = ref('')
const imageFilter = ref('')
const imageOsFilter = ref('')
const userFilter = ref('')
const dateRange = ref(null)
const nameSearch = ref('')
const currentPage = ref(1)
const pageSize = ref(20)
let timer = null

const progressColor = [
  { color: '#6366f1', percentage: 50 },
  { color: '#8b5cf6', percentage: 80 },
  { color: '#10b981', percentage: 100 },
]

// ==================== 顶部 4 张资源/统计卡 ====================
const activeInstances = computed(() => summary.value.active || [])
const queuedInstances = computed(() => summary.value.queued || [])

function effectivePods(i) {
  const n = i.concurrent_num || 0
  if (i.status !== 'running') return n
  const t = i.total_tasks || 0
  if (t <= 0) return n
  const remaining = t - ((i.completed_tasks || 0) + (i.failed_tasks || 0))
  return Math.max(0, Math.min(n, remaining))
}

function sumResources(list, field) {
  return list.reduce((sum, i) => sum + effectivePods(i) * (i[field] || 0), 0)
}

const runningCpu = computed(() => sumResources(activeInstances.value, 'cpu_request'))
const usedCpuLimit = computed(() => sumResources(activeInstances.value, 'cpu_limit'))
const runningMem = computed(() => sumResources(activeInstances.value, 'memory_request'))
const usedMemLimit = computed(() => sumResources(activeInstances.value, 'memory_limit'))
const queuedCpu = computed(() => sumResources(queuedInstances.value, 'cpu_request'))
const queuedMem = computed(() => sumResources(queuedInstances.value, 'memory_request'))

const usedCpu = runningCpu
const usedMem = runningMem
const totalCpu = computed(() => resourcePools.value.total_cpu || 0)
const totalMem = computed(() => resourcePools.value.total_memory_gb || 0)
const maxSandboxes = computed(() => resourcePools.value.max_sandboxes || 0)

const totalRunningPods = computed(() =>
  activeInstances.value.reduce((sum, inst) => sum + effectivePods(inst), 0),
)

const unifiedStats = computed(() =>
  computeUnifiedDashboardStats({
    summary: summary.value,
    chains: chainBatches.value,
  }),
)

const totalActiveSandboxes = computed(() => totalRunningPods.value + unifiedStats.value.activeChainSandboxes)

const availCpu = computed(() => Math.max(0, totalCpu.value - runningCpu.value - queuedCpu.value))
const availMem = computed(() => Math.max(0, totalMem.value - runningMem.value - queuedMem.value))
const availSandboxes = computed(() => Math.max(0, maxSandboxes.value - totalActiveSandboxes.value))

function calcPercent(used, totalVal) {
  if (!totalVal) return 0
  return Math.min(100, Math.max(0, (used / totalVal) * 100))
}
const cpuPercent = computed(() => calcPercent(runningCpu.value, totalCpu.value))
const memPercent = computed(() => calcPercent(runningMem.value, totalMem.value))
const sandboxPercent = computed(() => calcPercent(totalActiveSandboxes.value, maxSandboxes.value))

function percentColor(p) {
  if (p >= 90) return '#ef4444'
  if (p >= 70) return '#f59e0b'
  return '#6366f1'
}

function fmtNum(v) {
  const n = Number(v) || 0
  return n % 1 === 0 ? n.toLocaleString() : n.toFixed(1)
}
function fmtGi(v) {
  return fmtNum(v) + ' GiB'
}

// ==================== 筛选选项与混排计算 ====================
const harnessFilterOptions = computed(() => mergeHarnessOptions(harnessStore.types, chainBatches.value))
const userOptions = computed(() => mergeUserOptions(summary.value.users, chainBatches.value))
const imageOptions = computed(() => mergeImageOptions(summary.value.images, chainBatches.value))

const matchedQueueOptions = computed(() => {
  const kw = queueSearch.value.trim().toLowerCase()
  if (!kw) return queueOptions.value
  return queueOptions.value.filter(q => (q.id || '').toLowerCase().includes(kw))
})
function onQueueFilterInput(val) {
  queueSearch.value = val || ''
}

const filteredChains = computed(() =>
  filterChainTasksForUnifiedList(chainBatches.value, {
    seqSearch: seqSearch.value,
    statusFilter: statusFilter.value,
    queueFilter: queueFilter.value,
    harnessFilter: harnessFilter.value,
    imageFilter: imageFilter.value,
    imageOsFilter: imageOsFilter.value,
    userFilter: userFilter.value,
    dateRange: dateRange.value,
    nameSearch: nameSearch.value,
  }),
)

const mergedPage = computed(() =>
  mergeAndSliceUnifiedTasks({
    taskType: taskTypeFilter.value,
    page: currentPage.value,
    pageSize: pageSize.value,
    normalItems: normalWindow.value,
    normalTotal: normalFilteredTotal.value,
    normalWindowOffset: normalWindowOffset.value,
    filteredChains: filteredChains.value,
  }),
)

const pagedRows = computed(() => mergedPage.value.items)
const total = computed(() => mergedPage.value.total)

const emptyDescription = computed(() => {
  if (taskTypeFilter.value === 'normal') return '暂无普通任务'
  if (taskTypeFilter.value === 'chain') return '暂无链式编排任务'
  return '暂无任务'
})

function setTaskTypeFilter(nextType) {
  const normalized = normalizeTaskTypeFilter(nextType)
  if (taskTypeFilter.value === normalized) return
  taskTypeFilter.value = normalized
}

function goCreateTask() {
  if (taskTypeFilter.value === 'chain') {
    router.push({ path: '/create', query: { mode: 'chain' } })
  } else {
    router.push('/create')
  }
}

// ==================== URL Query 同步 ====================
let restoring = false
let resettingPage = false
let lastSyncedQueryKey = ''

function serializeQueryObj(q) {
  return JSON.stringify(
    Object.keys(q || {})
      .sort()
      .map((k) => [k, String(q[k] ?? '')]),
  )
}

function syncQuery() {
  if (restoring) return
  const q = {}
  if (taskTypeFilter.value !== 'all') q.type = taskTypeFilter.value
  if (statusFilter.value) q.status = statusFilter.value
  if (queueFilter.value) q.queue = queueFilter.value
  if (harnessFilter.value) q.harness = harnessFilter.value
  if (imageFilter.value) q.image = imageFilter.value
  if (imageOsFilter.value) q.imageos = imageOsFilter.value
  if (userFilter.value) q.user = userFilter.value
  if (dateRange.value && dateRange.value.length === 2) q.date = dateRange.value.join(',')
  if (nameSearch.value) q.q = nameSearch.value
  if (seqSearch.value.trim()) q.seq = seqSearch.value.trim()
  if (currentPage.value > 1) q.page = String(currentPage.value)
  if (pageSize.value !== 20) q.size = String(pageSize.value)
  lastSyncedQueryKey = serializeQueryObj(q)
  router.replace({ query: q })
}

function restoreFromQuery() {
  restoring = true
  const q = route.query
  taskTypeFilter.value = normalizeTaskTypeFilter(q.type)
  statusFilter.value = q.status ? String(q.status) : ''
  queueFilter.value = q.queue ? String(q.queue) : ''
  harnessFilter.value = q.harness ? String(q.harness) : ''
  imageFilter.value = q.image ? String(q.image) : ''
  imageOsFilter.value = q.imageos ? String(q.imageos) : ''
  userFilter.value = q.user ? String(q.user) : ''
  dateRange.value = q.date ? String(q.date).split(',') : null
  nameSearch.value = q.q ? String(q.q) : ''
  seqSearch.value = q.seq ? String(q.seq) : ''
  currentPage.value = q.page ? Number(q.page) || 1 : 1
  pageSize.value = q.size ? Number(q.size) || 20 : 20
  lastSyncedQueryKey = serializeQueryObj(q)
  restoring = false
}

watch(
  [taskTypeFilter, statusFilter, queueFilter, harnessFilter, imageFilter, imageOsFilter,
   userFilter, dateRange, nameSearch, seqSearch, pageSize],
  () => {
    if (restoring) return
    if (currentPage.value !== 1) {
      resettingPage = true
      currentPage.value = 1
      resettingPage = false
    }
    syncQuery()
    loadTasks(false)
  },
)

watch([currentPage], () => {
  if (restoring || resettingPage) return
  syncQuery()
  loadTasks(false)
})

// 外部导航（如旧链接 /native-chains?status=running 重定向到 /dashboard?type=chain&status=running）时同步全部查询参数
watch(
  () => route.query,
  (nextQuery) => {
    if (restoring) return
    const nextKey = serializeQueryObj(nextQuery)
    if (nextKey === lastSyncedQueryKey) return
    restoreFromQuery()
    loadTasks(false)
  },
  { deep: true },
)

// ==================== 数据加载 ====================
function buildNormalFilterParams() {
  const params = {}
  if (statusFilter.value) params.status = statusFilter.value
  if (queueFilter.value) params.queue = queueFilter.value
  if (harnessFilter.value) params.harness = harnessFilter.value
  if (imageFilter.value) params.image = imageFilter.value
  if (imageOsFilter.value) params.imageos = imageOsFilter.value
  if (userFilter.value) params.user = userFilter.value
  if (dateRange.value && dateRange.value.length === 2) {
    params.date_from = dateRange.value[0]
    params.date_to = dateRange.value[1]
  }
  if (nameSearch.value) params.q = nameSearch.value
  if (seqSearch.value.trim()) params.seq = seqSearch.value.trim()
  return params
}

async function loadTasks(silent = false) {
  const seq = ++loadSeq
  const showSpinner = !silent && !hasLoadedOnce.value
  if (showSpinner) loading.value = true
  try {
    // 1. 先同步刷新链式批次 + 普通汇总（并行）
    const [sumRes, chainsRes] = await Promise.all([
      api.get('/instances/summary', { silent: true }).catch(() => null),
      listChains({ limit: 500 }, { silent: true }).catch(() => null),
    ])
    if (seq !== loadSeq) return
    if (sumRes) summary.value = sumRes
    if (chainsRes && Array.isArray(chainsRes.items)) {
      chainBatches.value = chainsRes.items
    }

    // 2. 按筛选后的链式条数计算普通任务最小拉取计划
    const currentFilteredChains = filterChainTasksForUnifiedList(chainBatches.value, {
      seqSearch: seqSearch.value,
      statusFilter: statusFilter.value,
      queueFilter: queueFilter.value,
      harnessFilter: harnessFilter.value,
      imageFilter: imageFilter.value,
      imageOsFilter: imageOsFilter.value,
      userFilter: userFilter.value,
      dateRange: dateRange.value,
      nameSearch: nameSearch.value,
    })

    const plan = computeUnifiedFetchPlan({
      taskType: taskTypeFilter.value,
      page: currentPage.value,
      pageSize: pageSize.value,
      chainCount: currentFilteredChains.length,
    })

    if (plan.fetchNormal && plan.requests.length > 0) {
      const baseParams = buildNormalFilterParams()
      const responses = await Promise.all(
        plan.requests.map((req) =>
          api.get('/instances', {
            params: { ...baseParams, page: req.page, page_size: req.page_size },
            silent,
          }),
        ),
      )
      if (seq !== loadSeq) return
      const mergedNormal = []
      let fetchedTotal = 0
      responses.forEach((res) => {
        if (Array.isArray(res?.items)) {
          mergedNormal.push(...res.items)
        }
        if (typeof res?.total === 'number') {
          fetchedTotal = res.total
        }
      })
      normalWindow.value = mergedNormal
      normalFilteredTotal.value = fetchedTotal
      normalWindowOffset.value = plan.windowNormalOffset
    } else if (!plan.fetchNormal) {
      normalWindow.value = []
      normalWindowOffset.value = 0
    }

    hasLoadedOnce.value = true

    const maxPage = mergedPage.value.maxPage
    if (currentPage.value > maxPage) {
      currentPage.value = maxPage
      return
    }
    await loadOverviews()
  } finally {
    if (showSpinner && seq === loadSeq) loading.value = false
  }
}

async function loadQueueOptions() {
  try {
    queueOptions.value = await api.get('/queues', { silent: true })
  } catch {
    queueOptions.value = []
  }
}

async function loadResourcePools() {
  try {
    resourcePools.value = await api.get('/resource-pools', { silent: true })
  } catch {
    resourcePools.value = { total_cpu: 0, total_memory_gb: 0, pools: [] }
  }
}

async function loadChainRole() {
  try {
    const opts = await getChainOptions({ silent: true })
    if (opts?.role) serverRole.value = opts.role
  } catch {
    // 降级使用 authStore.role
  }
}

async function loadOverviews() {
  const ids = pagedRows.value
    .filter((row) => row.task_kind === TASK_KIND_NORMAL && (row.status === 'running' || row.status === 'preparing'))
    .map((row) => row.id)
  if (!ids.length) {
    timeEstimates.value = {}
    prepareProgress.value = {}
    return
  }
  let res
  try {
    res = await api.post('/instances/overview-batch', { ids }, { silent: true })
  } catch {
    return
  }
  const nextEstimates = {}
  Object.entries(res.overviews || {}).forEach(([id, ov]) => {
    if (ov.estimated_remaining_seconds != null) nextEstimates[id] = ov
  })
  timeEstimates.value = nextEstimates
  prepareProgress.value = res.prepare_progress || {}
}

// ==================== 格式化与列辅助 ====================
function formatDuration(seconds) {
  if (seconds == null) return ''
  const s = Math.round(seconds)
  if (s < 60) return `~${s}s`
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  if (h > 0) return `~${h}h${m}m`
  return `~${m}min`
}

function doneTaskColor(row) {
  const done = Math.max(row.done_trajs ?? 0, row.done_tasks ?? 0)
  const ok = row.completed_tasks ?? 0
  if (!done) return ok ? '#d97706' : 'var(--text-muted)'
  return done < ok * 0.9 ? '#d97706' : '#059669'
}

function doneMerged(row) {
  return Math.max(row.done_trajs ?? 0, row.done_tasks ?? 0)
}

function doneMergedTip(row) {
  const traj = row.done_trajs ?? 0
  const recs = row.done_tasks ?? 0
  const done = Math.max(traj, recs)
  const ok = row.completed_tasks ?? 0
  const gap = ok - done
  const src = `来源：本地日志 ${recs} / OBS 统计 ${traj}`
  if (gap > 0) {
    return `DONE ${done} / 成功 ${ok}（差 ${gap} 个：流水线跑通但 agent 没打出【Task_Done】，`
      + `多为撞最大轮次或 agent 自判失败）\n${src}`
  }
  return `DONE ${done}：assistant 在回复末尾打出【Task_Done】的任务数\n${src}`
}

function queuePositionLabel(row) {
  const waiting = (summary.value.queued || [])
    .filter(i => i.queue_id === row.queue_id && i.status === 'queued')
    .sort((a, b) =>
      ((b.queue_priority || 0) - (a.queue_priority || 0))
      || ((a.queue_position || 0) - (b.queue_position || 0)))
  const rank = waiting.findIndex(i => i.id === row.id) + 1
  return rank > 0 ? `${rank} (等待中)` : '-'
}

function isJumped(row) {
  return (row.queue_priority || 0) > 0
}

function harnessTagStyle(t) { return harnessStore.tagStyle(t) }
function harnessLabel(t) { return harnessStore.label(t) }

function normalProgress(row) {
  if (!row.total_tasks) {
    const terminal = ['completed', 'finished', 'stopped'].includes(row.status)
    const nothingToDo = (row.completed_tasks + row.failed_tasks) === 0
    return terminal && nothingToDo ? 100 : 0
  }
  return Math.round(((row.completed_tasks + row.failed_tasks) / row.total_tasks) * 100)
}

function chainProgressInfo(row) {
  return computeChainBatchProgress(row)
}

function firstStagePass(row) {
  if (row?.first_stage_pass_count !== undefined && row?.first_stage_pass_count !== null) {
    return Number(row.first_stage_pass_count) || 0
  }
  return Number(row?.funnel?.[0]?.pass_count ?? row?.case_counts?.completed ?? 0) || 0
}

function chainFailedTotal(row) {
  return (Number(row?.case_counts?.failed) || 0) + (Number(row?.case_counts?.rejected) || 0)
}

function chainDoneColor(row) {
  const done = Number(row?.case_counts?.completed) || 0
  const ok = firstStagePass(row)
  if (!done) return ok ? '#d97706' : 'var(--text-muted)'
  return done < ok * 0.9 ? '#d97706' : '#059669'
}

function chainDoneTip(row) {
  const done = Number(row?.case_counts?.completed) || 0
  const rejected = Number(row?.case_counts?.rejected) || 0
  const failed = Number(row?.case_counts?.failed) || 0
  const archived = Number(row?.archive_summary?.archived_count) || 0
  return `全链通过 ${done} 题 · 质检拒收 ${rejected} 题 · 执行异常 ${failed} 题 · 已归档 ${archived} 题`
}

// ==================== 导航与操作 ====================
function goRowDetail(row, tab = '') {
  if (row.task_kind === TASK_KIND_CHAIN) {
    const path = `/native-chains/${encodeURIComponent(row.id)}`
    if (tab) router.push({ path, query: { tab } })
    else router.push(path)
    return
  }
  const path = `/instance/${encodeURIComponent(row.id)}`
  if (tab) router.push({ path, query: { tab } })
  else router.push(path)
}

async function startInstance(row) {
  opLoadingId.value = row.row_key
  try {
    await api.post(`/instances/${row.id}/start`)
    ElMessage.success('已启动')
    await loadTasks(true)
  } finally {
    opLoadingId.value = ''
  }
}

async function stopInstance(row) {
  try {
    await ElMessageBox.confirm('确认停止该实例？', '提示', { type: 'warning' })
  } catch { return }
  opLoadingId.value = row.row_key
  try {
    await api.post(`/instances/${row.id}/stop`)
    ElMessage.success('已停止')
    await loadTasks(true)
  } finally {
    opLoadingId.value = ''
  }
}

function retryFailedNormal(row) {
  router.push({ path: '/create', query: { mode: 'normal', copy_from: row.id, copy_complete_from: row.id } })
}

async function deleteInstance(row) {
  try {
    await ElMessageBox.confirm('确认删除该实例？配置文件也会被删除。', '提示', { type: 'warning' })
  } catch { return }
  opLoadingId.value = row.row_key
  try {
    await api.delete(`/instances/${row.id}`)
    ElMessage.success('已删除')
    await loadTasks(true)
  } finally {
    opLoadingId.value = ''
  }
}

async function jumpTask(row) {
  opLoadingId.value = row.row_key
  try {
    await api.post(`/queues/${encodeURIComponent(row.queue_id)}/tasks/${encodeURIComponent(row.id)}/jump`)
    ElMessage.success('已插队，将优先放行')
    await loadTasks(true)
  } catch (e) {
    ElMessage.error(e?.response?.data?.detail || '插队失败')
  } finally {
    opLoadingId.value = ''
  }
}

async function cancelJumpTask(row) {
  opLoadingId.value = row.row_key
  try {
    await api.post(`/queues/${encodeURIComponent(row.queue_id)}/tasks/${encodeURIComponent(row.id)}/cancel-jump`)
    ElMessage.success('已取消插队')
    await loadTasks(true)
  } catch (e) {
    ElMessage.error(e?.response?.data?.detail || '取消插队失败')
  } finally {
    opLoadingId.value = ''
  }
}

function handleNormalCommand(cmd, row) {
  const actions = {
    copy: () => router.push({ path: '/create', query: { mode: 'normal', copy_from: row.id } }),
    start: () => startInstance(row),
    stop: () => stopInstance(row),
    retry: () => retryFailedNormal(row),
    delete: () => deleteInstance(row),
    jump: () => jumpTask(row),
    cancelJump: () => cancelJumpTask(row),
  }
  actions[cmd]?.()
}

async function doChainAction(action, row) {
  if (!row?.id) return
  if (action === 'cancel' || action === 'delete') {
    const label = action === 'cancel' ? '停止并取消该链式任务' : '删除该链式任务记录'
    try {
      await ElMessageBox.confirm(`确认${label}（${row.name} / ${row.id}）？`, '提示', { type: 'warning' })
    } catch { return }
  }
  opLoadingId.value = row.row_key
  try {
    if (action === 'start') {
      await startChain(row.id)
      ElMessage.success('已启动')
    } else if (action === 'pause') {
      await pauseChain(row.id)
      ElMessage.success('已暂停')
    } else if (action === 'resume') {
      await resumeChain(row.id)
      ElMessage.success('已恢复执行')
    } else if (action === 'cancel') {
      await cancelChain(row.id)
      ElMessage.success('已取消')
    } else if (action === 'delete') {
      await deleteChain(row.id)
      ElMessage.success('已删除')
    }
    await loadTasks(true)
  } catch {
    // interceptor 已提示
  } finally {
    opLoadingId.value = ''
  }
}

function handleChainCommand(cmd, row) {
  const actions = {
    openObs: () => {
      if (row.obs_browser_url) window.open(row.obs_browser_url, '_blank', 'noopener,noreferrer')
    },
    copy: () => router.push({ path: '/create', query: { mode: 'chain', copy_from: row.id } }),
    sameTemplate: () => router.push({ path: '/create', query: { mode: 'chain', template_id: row.config_template_id } }),
    start: () => doChainAction('start', row),
    resume: () => doChainAction('resume', row),
    pause: () => doChainAction('pause', row),
    cancel: () => doChainAction('cancel', row),
    rerun: () => router.push({ path: `/native-chains/${encodeURIComponent(row.id)}`, query: { tab: 'outputs', rerun: '1' } }),
    delete: () => doChainAction('delete', row),
  }
  actions[cmd]?.()
}

// ==================== 轮询 ====================
const POLL_INTERVAL = 20000
function startPolling() {
  stopPolling()
  timer = setInterval(() => loadTasks(true), POLL_INTERVAL)
}
function stopPolling() {
  if (timer) { clearInterval(timer); timer = null }
}
function handleVisibility() {
  if (document.hidden) {
    stopPolling()
  } else {
    loadTasks(true)
    startPolling()
  }
}

onMounted(() => {
  restoreFromQuery()
  document.addEventListener('visibilitychange', handleVisibility)
  harnessStore.load()
  loadTasks(false)
  loadQueueOptions()
  loadResourcePools()
  loadChainRole()
  startPolling()
})
onUnmounted(() => {
  stopPolling()
  document.removeEventListener('visibilitychange', handleVisibility)
})
</script>

<style scoped>
.header-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 20px;
}
.header-actions {
  display: flex;
  align-items: center;
  gap: 10px;
}
h2 { color: var(--text-primary); font-size: 24px; font-weight: 700; }

/* ===== 当前资源使用情况 ===== */
.resource-panel {
  background: #fff;
  border: 1px solid var(--border-color);
  border-radius: var(--radius-md);
  box-shadow: var(--shadow-sm);
  padding: 16px 20px 18px;
  margin-bottom: 18px;
}
.resource-panel-head {
  display: flex; align-items: baseline; justify-content: space-between;
  margin-bottom: 14px;
}
.resource-panel-title { font-size: 15px; font-weight: 600; color: var(--text-primary); }
.resource-panel-hint { font-size: 12px; color: var(--text-muted); }

.resource-panel-body {
  display: grid;
  grid-template-columns: 1.45fr 1.45fr 1.15fr 1fr;
  gap: 16px;
}
.resource-card {
  border: 1px solid var(--border-color);
  border-radius: var(--radius-sm);
  padding: 14px 16px;
  min-width: 0;
}
.resource-card-head {
  display: flex; align-items: center; gap: 6px;
  font-size: 13px; font-weight: 600; color: var(--text-secondary);
  margin-bottom: 10px;
}
.resource-main { display: flex; gap: 16px; align-items: flex-start; }
.resource-main-left { flex: 1 1 auto; min-width: 0; }
.resource-value {
  display: flex; align-items: baseline; gap: 4px;
  font-variant-numeric: tabular-nums; white-space: nowrap;
}
.resource-used { font-size: 26px; font-weight: 700; color: var(--text-primary); line-height: 1.2; }
.resource-sep { font-size: 18px; color: #cbd5e1; margin: 0 2px; }
.resource-total { font-size: 18px; font-weight: 600; color: var(--text-secondary); }
.resource-unit { font-size: 13px; color: var(--text-muted); margin-left: 2px; }
.resource-sub { font-size: 12px; color: var(--text-muted); margin: 2px 0 8px; }
.resource-percent { font-size: 12px; color: var(--text-muted); margin-top: 4px; }
.resource-card :deep(.el-progress-bar__outer) { background: #eef2f7; }
.resource-card .el-progress { margin-right: 4px; }

.legend { flex: 0 0 auto; display: flex; flex-direction: column; gap: 7px; padding-top: 4px; min-width: 128px; }
.legend-row {
  display: flex; align-items: center; gap: 6px;
  font-size: 12px; color: var(--text-secondary); white-space: nowrap;
}
.legend-row b { margin-left: auto; font-weight: 600; color: var(--text-primary); padding-left: 10px; }
.dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; display: inline-block; }

@media (max-width: 1480px) {
  .resource-panel-body { grid-template-columns: 1fr 1fr; }
}
@media (max-width: 1100px) {
  .resource-panel-body { grid-template-columns: 1fr; }
}

/* ===== 任务类型筛选栏 ===== */
.type-filter-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.type-pills {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  background: #fff;
  border: 1px solid var(--border-color);
  border-radius: 10px;
  padding: 4px;
  box-shadow: var(--shadow-sm);
}
.type-pill {
  appearance: none;
  border: none;
  background: transparent;
  color: var(--text-secondary);
  font-size: 13px;
  font-weight: 500;
  padding: 6px 14px;
  border-radius: 7px;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 7px;
  transition: all 0.16s ease;
}
.type-pill:hover {
  color: var(--text-primary);
  background: #f1f5f9;
}
.type-pill.active {
  background: var(--accent-gradient);
  color: #fff;
  font-weight: 600;
  box-shadow: 0 2px 6px rgba(99, 102, 241, 0.28);
}
.type-pill-count {
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(148, 163, 184, 0.18);
  color: inherit;
}
.type-pill.active .type-pill-count {
  background: rgba(255, 255, 255, 0.24);
  color: #fff;
}

.filter-bar { display: flex; align-items: center; gap: 12px; margin-bottom: 16px; flex-wrap: wrap; }

.kind-tag {
  font-weight: 600;
  white-space: nowrap;
}
.kind-tag-chain {
  background: #eef2ff !important;
  color: #4f46e5 !important;
  border-color: #c7d2fe !important;
}
.kind-tag-normal {
  background: #f8fafc !important;
  color: #475569 !important;
  border-color: #cbd5e1 !important;
}

.task-name-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}
.task-name-main {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.task-name-link {
  font-weight: 600;
  min-width: 0;
  max-width: 100%;
  justify-content: flex-start;
}
.task-name-link :deep(.el-link__inner) {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.stage-chip {
  flex: 0 0 auto;
  font-size: 11px;
  line-height: 1.4;
  padding: 0 6px;
  border-radius: 999px;
  background: #f1f5f9;
  color: #475569;
  border: 1px solid #e2e8f0;
}
.stage-chip-active {
  background: #eef2ff;
  color: #4f46e5;
  border-color: #c7d2fe;
}
.task-name-sub {
  font-size: 11px;
  color: var(--text-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.mono-sub {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
.tpl-sub {
  margin-left: 4px;
}
.progress-meta {
  font-size: 11px;
  color: var(--text-muted);
  margin-top: 2px;
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.active-sbx-hint {
  color: #6366f1;
  font-weight: 600;
}
.archive-hint {
  color: #059669;
}
.img-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12px; }
.mono-num { font-size: 13px; font-variant-numeric: tabular-nums; color: var(--text-secondary); white-space: nowrap; }
.pagination-bar { display: flex; justify-content: flex-end; margin-top: 16px; }
</style>

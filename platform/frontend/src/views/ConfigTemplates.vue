<template>
  <div>
    <div class="header-row">
      <div>
        <h2>配置模板管理</h2>
        <div class="page-sub">
          按账号私有维护统一配置模板（Pipeline 编排 / 质检配置 / 默认归档策略 / 默认标签 / 多角色模型 / Harness 与沙箱参数），在「任务管理（链式编排）」中一键选用
        </div>
      </div>
      <div class="header-actions">
        <el-input
          v-model="searchKeyword"
          placeholder="搜索模板 ID / 名称 / 标签"
          clearable
          style="width: 220px"
        />
        <el-button type="primary" @click="openCreateDialog">
          <el-icon><Plus /></el-icon> 新建模板
        </el-button>
      </div>
    </div>

    <div class="glass-card" style="padding:0;overflow:hidden">
      <el-table :data="filteredTemplates" v-loading="loading" stripe style="width:100%" border>
        <el-table-column label="模板 ID" width="110" align="center">
          <template #default="{ row }">
            <div class="id-cell">
              <span class="mono-id">#{{ row.id }}</span>
              <el-button link type="primary" size="small" @click="copyTemplateId(row.id)">复制</el-button>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="模板名称" min-width="180">
          <template #default="{ row }">
            <div class="tpl-name-cell">
              <span class="tpl-name">{{ row.name }}</span>
              <el-tag v-if="row.is_default" type="success" size="small" style="margin-left:6px">默认</el-tag>
            </div>
            <div v-if="row.description" class="tpl-desc">{{ row.description }}</div>
          </template>
        </el-table-column>

        <el-table-column prop="harness_type" label="Harness" width="110">
          <template #default="{ row }">
            <el-tag :style="harnessTagStyle(row.harness_type)" size="small">{{ harnessLabel(row.harness_type) }}</el-tag>
          </template>
        </el-table-column>

        <el-table-column label="执行引擎 / Pipeline" min-width="195">
          <template #default="{ row }">
            <el-tag
              :type="summaryOf(row).isMultiNode ? 'primary' : (summaryOf(row).isSingleStageQcChain ? 'success' : 'info')"
              size="small"
              effect="plain"
            >
              {{ summaryOf(row).engineLabel }}
            </el-tag>
            <div class="mini-sub">
              后端 {{ summaryOf(row).runnerMode }}
              <template v-if="summaryOf(row).routeHint"> · {{ summaryOf(row).routeHint }}</template>
            </div>
          </template>
        </el-table-column>

        <el-table-column label="默认质检" min-width="165" show-overflow-tooltip>
          <template #default="{ row }">
            <el-tag v-if="summaryOf(row).hasQc" type="success" size="small" effect="plain">
              {{ summaryOf(row).qcLabel }}
            </el-tag>
            <span v-else class="mini-muted">未配置</span>
            <div v-if="summaryOf(row).qcFlags.length" class="mini-sub">
              {{ summaryOf(row).qcFlags.join(' · ') }}
            </div>
          </template>
        </el-table-column>

        <el-table-column label="默认归档" width="135">
          <template #default="{ row }">
            <el-tag
              :type="summaryOf(row).archiveEnabled ? 'primary' : 'info'"
              size="small"
              effect="plain"
            >
              {{ summaryOf(row).archiveLabel }}
            </el-tag>
            <div v-if="summaryOf(row).archiveTarget" class="mini-sub mono-clip" :title="summaryOf(row).archiveTarget">
              {{ summaryOf(row).archiveTarget }}
            </div>
          </template>
        </el-table-column>

        <el-table-column label="默认标签" min-width="135">
          <template #default="{ row }">
            <div v-if="summaryOf(row).tags.length" class="tag-chips">
              <el-tag v-for="t in summaryOf(row).tags" :key="t" size="small" effect="plain">{{ t }}</el-tag>
            </div>
            <span v-else class="mini-muted">—</span>
          </template>
        </el-table-column>

        <el-table-column label="主模型" min-width="145" show-overflow-tooltip>
          <template #default="{ row }">
            <span>{{ summaryOf(row).mainModel }}</span>
          </template>
        </el-table-column>

        <el-table-column prop="updated_at" label="更新时间" width="155">
          <template #default="{ row }">
            <span>{{ formatTime(row.updated_at) }}</span>
          </template>
        </el-table-column>

        <el-table-column label="操作" width="225" fixed="right">
          <template #default="{ row }">
            <div style="display:flex;align-items:center;gap:4px;flex-wrap:wrap">
              <el-button size="small" @click="openEditDialog(row)">编辑</el-button>
              <el-button size="small" plain @click="openCloneDialog(row)">复制</el-button>
              <el-button size="small" type="success" v-if="!row.is_default" @click="setDefault(row)">设默认</el-button>
              <el-button size="small" type="danger" @click="deleteTemplate(row)">删除</el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <!-- 新建 / 编辑配置模板弹窗 -->
    <el-dialog
      v-model="dialogVisible"
      :title="isEditing ? `编辑配置模板 #${editingId}` : '新建配置模板'"
      width="min(1020px, 94vw)"
      top="3vh"
      destroy-on-close
      class="tpl-dialog"
    >
      <el-form :model="form" label-width="124px" size="default" class="tpl-form">
        <div class="tpl-meta-grid">
          <div class="field-cell">
            <label class="field-label required">模板名称</label>
            <el-input v-model="form.name" placeholder="例如：前端-DSH-双阶段流式模板" />
          </div>
          <div class="field-cell">
            <label class="field-label required">Harness 类型</label>
            <el-select v-model="form.harness_type" style="width:100%" @change="onHarnessTypeChange">
              <el-option v-for="t in harnessTypeOptions" :key="t" :label="harnessLabel(t)" :value="t" />
              <el-option label="通用 (common)" value="common" />
            </el-select>
          </div>
          <div class="field-cell">
            <label class="field-label">模板说明</label>
            <el-input v-model="form.description" placeholder="适用专项 / 用途（选填）" />
          </div>
        </div>

        <el-tabs v-model="activeTab" class="tpl-tabs">
          <!-- 1. Pipeline 编排（单题流式链式编排） -->
          <el-tab-pane :label="`Pipeline 编排 (${form.pipeline_config.nodes.length})`" name="pipeline">
            <div class="section-banner">
              <div>
                <strong>单题流式链式任务编排</strong>
                <div class="mini-sub">
                  「任务管理」新建链式编排任务时直接选用此模板，由服务端自动编译完整阶段链路；容器镜像与代码仓均统一在「镜像管理」「代码管理」登记后选用。
                </div>
              </div>
              <div style="display:flex;align-items:center;gap:10px;flex-shrink:0">
                <el-switch
                  v-model="form.pipeline_config.enabled"
                  inline-prompt
                  active-text="启用流式链"
                  inactive-text="单实例"
                  :disabled="form.pipeline_config.nodes.length === 0"
                />
                <el-button type="primary" size="small" @click="addPipelineNode">
                  <el-icon><Plus /></el-icon> 添加节点
                </el-button>
              </div>
            </div>

            <div class="pipeline-global-grid">
              <div class="field-cell">
                <label class="field-label">执行后端</label>
                <el-select v-model="form.pipeline_config.runner_mode" style="width:100%">
                  <el-option
                    v-for="opt in RUNNER_MODE_OPTIONS"
                    :key="opt.value"
                    :label="opt.label"
                    :value="opt.value"
                  />
                </el-select>
              </div>
              <div class="field-cell">
                <label class="field-label">默认专项</label>
                <el-select v-model="form.pipeline_config.specialty" placeholder="自动（按默认标签推断）" style="width:100%">
                  <el-option
                    v-for="opt in TEMPLATE_SPECIALTY_OPTIONS"
                    :key="opt.value"
                    :label="opt.label"
                    :value="opt.value"
                  />
                </el-select>
              </div>
            </div>

            <div v-if="form.pipeline_config.nodes.length === 0" class="empty-nodes">
              暂无 Pipeline 节点（新建链式任务选用此模板时将按模板默认镜像、队列、并发与质检配置自动合成 1 个执行阶段）。点击右上角「添加节点」可自定义单阶段或多阶段异构编排。
            </div>

            <div v-else class="node-list">
              <div
                v-for="(node, idx) in form.pipeline_config.nodes"
                :key="node._uiKey ?? idx"
                class="node-card"
              >
                <!-- Tier 1: 节点头部（标识 / 名称 / 执行模式 / 顺序操作） -->
                <div class="node-card-head">
                  <div class="node-title-left">
                    <el-tag size="small" type="primary" effect="dark">节点 #{{ idx + 1 }}</el-tag>
                    <el-input v-model="node.node_id" size="small" style="width:136px" placeholder="node_id" />
                    <el-input v-model="node.name" size="small" style="width:165px" placeholder="节点显示名" />
                    <el-select v-model="node.execution_mode" size="small" style="width:236px" placeholder="执行模式">
                      <el-option v-for="m in NODE_EXECUTION_MODES" :key="m.value" :label="m.label" :value="m.value" />
                    </el-select>
                  </div>
                  <div class="node-ops">
                    <el-button size="small" :disabled="idx === 0" @click="reorderNode(idx, -1)">上移 ↑</el-button>
                    <el-button size="small" :disabled="idx === form.pipeline_config.nodes.length - 1" @click="reorderNode(idx, 1)">下移 ↓</el-button>
                    <el-button size="small" type="danger" plain @click="removeNode(idx)">删除</el-button>
                  </div>
                </div>

                <!-- Tier 2: 核心运行方式（二选一互斥） -->
                <div class="node-mode-bar">
                  <div class="node-mode-left">
                    <span class="node-mode-label">运行方式</span>
                    <el-radio-group v-model="node.run_mode" size="small" class="node-mode-segmented">
                      <el-radio-button
                        v-for="opt in NODE_RUN_MODE_OPTIONS"
                        :key="opt.value"
                        :value="opt.value"
                      >
                        {{ opt.label }}
                      </el-radio-button>
                    </el-radio-group>
                  </div>
                  <span class="node-mode-desc">
                    {{ activeRunModeDesc(node.run_mode) }}
                  </span>
                </div>

                <el-alert
                  v-if="node.legacy_mixed_conflict"
                  type="warning"
                  :closable="false"
                  show-icon
                  class="node-inline-alert"
                  :title="
                    node.run_mode === NODE_RUN_MODE_CODE_REPO
                      ? `历史模板同时配置了镜像入口（${node.legacy_mixed_entrypoint}）与代码仓，已自动归入「挂载已登记代码仓」`
                      : '历史模板原同时存在镜像入口与代码仓配置，当前已切换为「镜像内置入口」'
                  "
                  :description="
                    node.run_mode === NODE_RUN_MODE_CODE_REPO
                      ? '两种运行方式不可共存：保存时将自动清理镜像入口字段；如需改用镜像内置入口，请切换至「镜像内置入口」。'
                      : '保存时将仅保留镜像内置入口并自动清空历史代码仓字段，确保二者不共存。'
                  "
                />

                <!-- 核心配置 2 列 Grid -->
                <div class="node-core-grid">
                  <!-- 左列：已登记容器镜像（两种模式均从镜像管理严格选择） -->
                  <div class="field-cell">
                    <div class="field-label-row">
                      <label class="field-label">
                        {{ node.run_mode === NODE_RUN_MODE_CODE_REPO ? '基础运行镜像（镜像管理）' : '容器镜像（镜像管理）' }}
                      </label>
                      <div class="field-label-actions">
                        <a
                          v-if="authStore.isOperator"
                          :href="imagesRouteHref"
                          target="_blank"
                          rel="noopener noreferrer"
                          class="asset-jump-link"
                        >
                          镜像管理 ↗
                        </a>
                        <button
                          type="button"
                          class="inline-text-action"
                          :disabled="refreshingAssets"
                          @click="refreshAssetOptions"
                        >
                          {{ refreshingAssets ? '刷新中…' : '刷新' }}
                        </button>
                      </div>
                    </div>

                    <el-select
                      v-model="node.image"
                      filterable
                      clearable
                      placeholder="从「镜像管理」选择已登记镜像（留空继承模板默认）"
                      style="width:100%"
                    >
                      <el-option
                        v-if="nodeImageState(node).kind === 'unregistered_legacy'"
                        :label="`[历史未登记] ${node.image}`"
                        :value="node.image"
                        disabled
                      />
                      <el-option
                        v-else-if="nodeImageState(node).kind === 'registered_disabled'"
                        :label="`[已停用] ${nodeImageState(node).image.name} (${node.image})`"
                        :value="node.image"
                        disabled
                      />
                      <el-option
                        v-for="img in enabledImages"
                        :key="img.id"
                        :label="`${img.name} (${img.address})`"
                        :value="img.address"
                      >
                        <div class="asset-option-row">
                          <span class="asset-option-main">
                            {{ img.name }}
                            <el-tag size="small" effect="plain" style="margin-left:4px">{{ formatImageOsTag(img.os) }}</el-tag>
                          </span>
                          <span class="asset-option-sub">{{ img.address }}</span>
                        </div>
                      </el-option>
                      <template #empty>
                        <div class="select-empty-guide">
                          <div>暂无可用已登记镜像，请先在「镜像管理」注册</div>
                          <a
                            v-if="authStore.isOperator"
                            :href="imagesRouteHref"
                            target="_blank"
                            rel="noopener noreferrer"
                            class="asset-jump-link"
                          >
                            前往镜像管理 ↗
                          </a>
                          <span v-else class="mini-muted">请联系管理员/运行者前往「镜像管理」登记</span>
                        </div>
                      </template>
                    </el-select>

                    <div v-if="nodeImageState(node).warning" class="compat-warning-inline">
                      <el-tag size="small" type="warning" effect="light">
                        {{ nodeImageState(node).kind === 'registered_disabled' ? '已停用镜像' : '历史未登记镜像' }}
                      </el-tag>
                      <span class="compat-warning-text">{{ nodeImageState(node).warning }}</span>
                      <button type="button" class="inline-text-action" @click="node.image = ''">清空改选</button>
                    </div>
                    <div v-else-if="optionsLoaded && enabledImages.length === 0" class="empty-asset-hint">
                      当前尚无已启用镜像，请先在
                      <a
                        v-if="authStore.isOperator"
                        :href="imagesRouteHref"
                        target="_blank"
                        rel="noopener noreferrer"
                        class="asset-jump-link"
                      >
                        「镜像管理」
                      </a>
                      <span v-else>「镜像管理」</span>
                      注册后点击「刷新」。
                    </div>
                  </div>

                  <!-- 右列：模式 A = 镜像内置入口 -->
                  <div v-if="node.run_mode === NODE_RUN_MODE_IMAGE_ENTRYPOINT" class="field-cell">
                    <div class="field-label-row">
                      <label class="field-label">镜像内置入口 (entry)</label>
                      <el-tag size="small" type="info" effect="plain">不挂载代码仓</el-tag>
                    </div>
                    <el-input
                      v-model="node.entrypoint"
                      clearable
                      placeholder="启动脚本或命令，如 harness_automation.py（留空走镜像默认入口）"
                    />
                    <div class="field-helper-text">
                      仅运行容器镜像内代码与入口；保存时自动清空代码仓挂载字段。
                    </div>
                  </div>

                  <!-- 右列：模式 B = 挂载已登记代码仓 -->
                  <div v-else class="field-cell">
                    <div class="field-label-row">
                      <label class="field-label" :class="{ required: nodeCodeRepoState(node).kind !== 'legacy_raw' }">
                        已登记代码仓（代码管理）
                      </label>
                      <div class="field-label-actions">
                        <a
                          v-if="authStore.isOperator"
                          :href="codeReposRouteHref"
                          target="_blank"
                          rel="noopener noreferrer"
                          class="asset-jump-link"
                        >
                          代码管理 ↗
                        </a>
                        <button
                          type="button"
                          class="inline-text-action"
                          :disabled="refreshingAssets"
                          @click="refreshAssetOptions"
                        >
                          {{ refreshingAssets ? '刷新中…' : '刷新' }}
                        </button>
                      </div>
                    </div>

                    <el-select
                      v-model="node.code.code_repo_id"
                      filterable
                      clearable
                      placeholder="从「代码管理」选择已登记代码仓"
                      style="width:100%"
                      @change="onNodeCodeRepoChange(node)"
                    >
                      <el-option
                        v-if="nodeCodeRepoState(node).kind === 'registered_disabled'"
                        :label="`[已停用] ${nodeCodeRepoState(node).repo.name} / ${nodeCodeRepoState(node).repo.version}`"
                        :value="nodeCodeRepoState(node).repoId"
                        disabled
                      />
                      <el-option
                        v-else-if="nodeCodeRepoState(node).kind === 'registered_missing'"
                        :label="`[已删除代码仓 #${nodeCodeRepoState(node).repoId}]`"
                        :value="nodeCodeRepoState(node).repoId"
                        disabled
                      />
                      <el-option
                        v-for="repo in enabledCodeRepos"
                        :key="repo.id"
                        :label="`${repo.name} / ${repo.version}`"
                        :value="repo.id"
                      >
                        <div class="asset-option-row">
                          <span class="asset-option-main">
                            <el-tag :type="repo.source_type === 'git' ? 'success' : 'info'" size="small" effect="plain" style="margin-right:4px">
                              {{ repo.source_type === 'git' ? 'Git' : 'OBS' }}
                            </el-tag>
                            {{ repo.name }} / {{ repo.version }}
                            <span v-if="repo.is_default" style="color:#f59e0b;margin-left:4px">★</span>
                          </span>
                          <span class="asset-option-sub">
                            {{ repo.source_type === 'git' ? (repo.branch || 'main') : (repo.obs_path || '') }}
                          </span>
                        </div>
                      </el-option>
                      <template #empty>
                        <div class="select-empty-guide">
                          <div>暂无可用已登记代码仓，请先在「代码管理」登记</div>
                          <a
                            v-if="authStore.isOperator"
                            :href="codeReposRouteHref"
                            target="_blank"
                            rel="noopener noreferrer"
                            class="asset-jump-link"
                          >
                            前往代码管理 ↗
                          </a>
                          <span v-else class="mini-muted">请联系管理员/运行者前往「代码管理」登记</span>
                        </div>
                      </template>
                    </el-select>

                    <div v-if="optionsLoaded && enabledCodeRepos.length === 0" class="empty-asset-hint">
                      当前尚无已启用代码仓，请先在
                      <a
                        v-if="authStore.isOperator"
                        :href="codeReposRouteHref"
                        target="_blank"
                        rel="noopener noreferrer"
                        class="asset-jump-link"
                      >
                        「代码管理」
                      </a>
                      <span v-else>「代码管理」</span>
                      新建后点击「刷新」。
                    </div>
                  </div>
                </div>

                <!-- 模式 B 专属：已选代码仓紧凑只读摘要 / 历史裸配只读兼容卡片 -->
                <template v-if="node.run_mode === NODE_RUN_MODE_CODE_REPO">
                  <div v-if="nodeCodeRepoState(node).summary" class="repo-summary-card">
                    <div class="repo-summary-head">
                      <div class="repo-summary-title">
                        <el-tag
                          :type="nodeCodeRepoState(node).summary.sourceType === 'git' ? 'success' : 'info'"
                          size="small"
                          effect="plain"
                        >
                          {{ nodeCodeRepoState(node).summary.sourceLabel }}
                        </el-tag>
                        <strong>{{ nodeCodeRepoState(node).summary.name }} / {{ nodeCodeRepoState(node).summary.version }}</strong>
                        <el-tag v-if="nodeCodeRepoState(node).summary.tag" size="small" effect="plain">
                          {{ nodeCodeRepoState(node).summary.tag }}
                        </el-tag>
                        <el-tag v-if="!nodeCodeRepoState(node).summary.enabled" size="small" type="warning">
                          已停用
                        </el-tag>
                      </div>
                      <span class="repo-summary-hint">入口由所选代码仓提供，保存时自动清空镜像 entry</span>
                    </div>
                    <div class="repo-meta-grid">
                      <div class="repo-meta-item repo-meta-wide">
                        <span class="repo-meta-key">{{ nodeCodeRepoState(node).summary.locationLabel }}</span>
                        <span class="repo-meta-val mono-text" :title="nodeCodeRepoState(node).summary.locationValue">
                          {{ nodeCodeRepoState(node).summary.locationValue }}
                        </span>
                      </div>
                      <div v-if="nodeCodeRepoState(node).summary.sourceType === 'git'" class="repo-meta-item">
                        <span class="repo-meta-key">分支 / Tag</span>
                        <span class="repo-meta-val mono-text" :title="nodeCodeRepoState(node).summary.branchOrRef">
                          {{ nodeCodeRepoState(node).summary.branchOrRef }}
                          <span v-if="nodeCodeRepoState(node).summary.shortCommit" class="commit-pill">
                            @{{ nodeCodeRepoState(node).summary.shortCommit }}
                          </span>
                        </span>
                      </div>
                      <div class="repo-meta-item">
                        <span class="repo-meta-key">入口文件</span>
                        <span class="repo-meta-val mono-text">{{ nodeCodeRepoState(node).summary.entrypointDisplay }}</span>
                      </div>
                      <div class="repo-meta-item repo-meta-wide">
                        <span class="repo-meta-key">仓内子目录</span>
                        <span class="repo-meta-val mono-text" :title="nodeCodeRepoState(node).summary.subdirDisplay">
                          {{ nodeCodeRepoState(node).summary.subdirDisplay }}
                        </span>
                      </div>
                    </div>
                    <div v-if="nodeCodeRepoState(node).warning" class="compat-warning-inline" style="margin-top:6px">
                      <el-tag size="small" type="warning" effect="light">兼容提示</el-tag>
                      <span class="compat-warning-text">{{ nodeCodeRepoState(node).warning }}</span>
                    </div>
                  </div>

                  <el-alert
                    v-else-if="nodeCodeRepoState(node).kind === 'registered_missing'"
                    type="warning"
                    :closable="false"
                    show-icon
                    class="node-inline-alert"
                    :title="nodeCodeRepoState(node).warning"
                  />

                  <div v-else-if="nodeCodeRepoState(node).kind === 'legacy_raw'" class="legacy-code-card">
                    <div class="legacy-code-head">
                      <div class="legacy-code-title">
                        <el-tag size="small" type="warning" effect="dark">历史裸配代码仓（只读兼容）</el-tag>
                        <span>未关联「代码管理」已登记仓</span>
                      </div>
                      <a
                        v-if="authStore.isOperator"
                        :href="codeReposRouteHref"
                        target="_blank"
                        rel="noopener noreferrer"
                        class="asset-jump-link"
                      >
                        前往代码管理登记 ↗
                      </a>
                    </div>
                    <div class="legacy-code-desc">
                      模板页已收口为从「代码管理」下拉选择。建议在上方改选已登记代码仓（选定后自动替换旧裸配）；若暂不切换直接保存，将继续只读保留以下原配置以免旧模板受损。
                    </div>
                    <div class="legacy-kv-list">
                      <span class="legacy-kv-chip">
                        <strong>来源</strong> {{ nodeCodeRepoState(node).legacySnapshot.source_type.toUpperCase() }}
                      </span>
                      <span v-if="nodeCodeRepoState(node).legacySnapshot.repo_url" class="legacy-kv-chip mono-text">
                        <strong>仓库</strong> {{ nodeCodeRepoState(node).legacySnapshot.repo_url }}
                      </span>
                      <span v-if="nodeCodeRepoState(node).legacySnapshot.obs_path" class="legacy-kv-chip mono-text">
                        <strong>OBS</strong> {{ nodeCodeRepoState(node).legacySnapshot.obs_path }}
                      </span>
                      <span v-if="nodeCodeRepoState(node).legacySnapshot.tag" class="legacy-kv-chip mono-text">
                        <strong>Tag</strong> {{ nodeCodeRepoState(node).legacySnapshot.tag }}
                      </span>
                      <span v-if="nodeCodeRepoState(node).legacySnapshot.branch" class="legacy-kv-chip mono-text">
                        <strong>分支</strong> {{ nodeCodeRepoState(node).legacySnapshot.branch }}
                      </span>
                      <span v-if="nodeCodeRepoState(node).legacySnapshot.subdir" class="legacy-kv-chip mono-text">
                        <strong>子目录</strong> {{ nodeCodeRepoState(node).legacySnapshot.subdir }}
                      </span>
                      <span v-if="nodeCodeRepoState(node).legacySnapshot.require_release_tag" class="legacy-kv-chip">
                        <strong>强校验 tag</strong> 开启
                      </span>
                    </div>
                  </div>
                </template>

                <!-- 队列并发上限告警（始终外露避免被折叠遮挡） -->
                <el-alert
                  v-if="nodeQueueWarning(node)"
                  type="warning"
                  :closable="false"
                  show-icon
                  :title="nodeQueueWarning(node)"
                  class="node-inline-alert"
                />

                <!-- Tier 3: 高级覆写配置（可折叠，有覆写时默认展开并展示摘要 badge） -->
                <div class="node-advanced-box">
                  <button
                    type="button"
                    class="node-advanced-toggle"
                    @click="toggleNodeAdvanced(node)"
                  >
                    <div class="node-advanced-toggle-left">
                      <el-icon class="adv-chevron" :class="{ open: isNodeAdvancedExpanded(node) }">
                        <ArrowRight />
                      </el-icon>
                      <span class="node-advanced-title">高级覆写配置</span>
                      <template v-if="nodeAdvancedSummary(node).hasOverrides">
                        <el-tag size="small" type="warning" effect="plain">
                          已覆写 {{ nodeAdvancedSummary(node).count }} 项
                        </el-tag>
                        <span
                          v-for="item in nodeAdvancedSummary(node).items.slice(0, 4)"
                          :key="item"
                          class="adv-summary-chip"
                        >
                          {{ item }}
                        </span>
                        <span v-if="nodeAdvancedSummary(node).items.length > 4" class="mini-muted">
                          +{{ nodeAdvancedSummary(node).items.length - 4 }}
                        </span>
                      </template>
                      <span v-else class="mini-muted">
                        默认继承（Harness / 队列 / 沙箱 / 并发 / 超时 / 驱动 / OBS / 节点质检覆写）
                      </span>
                    </div>
                    <span class="adv-toggle-action">
                      {{ isNodeAdvancedExpanded(node) ? '收起' : '展开' }}
                    </span>
                  </button>

                  <div v-show="isNodeAdvancedExpanded(node)" class="node-advanced-body">
                    <div class="node-adv-grid">
                      <div class="field-cell">
                        <label class="field-label">节点 Harness</label>
                        <el-select v-model="node.harness_type" clearable filterable allow-create placeholder="继承模板默认" style="width:100%">
                          <el-option v-for="h in harnessTypeOptions" :key="h" :label="h" :value="h" />
                        </el-select>
                      </div>

                      <div class="field-cell">
                        <label class="field-label">节点队列</label>
                        <el-select v-model="node.queue_id" clearable filterable placeholder="继承模板默认" style="width:100%">
                          <el-option v-for="q in queueList" :key="q.id" :label="formatQueueConcurrencyLabel(q)" :value="q.id" />
                        </el-select>
                      </div>

                      <div class="field-cell">
                        <label class="field-label">沙箱配置</label>
                        <el-select v-model="node.sandbox_config_id" clearable filterable placeholder="继承模板默认" style="width:100%">
                          <el-option
                            v-for="sc in sandboxConfigList"
                            :key="sc.id"
                            :label="`#${sc.id} ${sc.name} (${sc.type || 'linux'})`"
                            :value="sc.id"
                          />
                        </el-select>
                      </div>

                      <div class="field-cell">
                        <label class="field-label">阶段并发上限</label>
                        <el-input-number
                          v-model="node.max_concurrency"
                          :min="1"
                          :max="10000"
                          controls-position="right"
                          style="width:100%"
                        />
                      </div>

                      <div class="field-cell">
                        <label class="field-label">阶段超时 (s)</label>
                        <el-input-number
                          v-model="node.timeout_seconds"
                          :min="15"
                          :max="36000"
                          :placeholder="String(DEFAULT_TEMPLATE_TIMEOUT_SECONDS)"
                          controls-position="right"
                          style="width:100%"
                        />
                      </div>

                      <div class="field-cell">
                        <label class="field-label">生产驱动</label>
                        <el-select v-model="node.produce_driver" style="width:100%">
                          <el-option
                            v-for="opt in TEMPLATE_PRODUCE_DRIVER_OPTIONS"
                            :key="opt.value"
                            :label="opt.label"
                            :value="opt.value"
                          />
                        </el-select>
                      </div>

                      <div class="field-cell">
                        <label class="field-label">OBS 上传</label>
                        <el-select v-model="node.obs_upload_mode" style="width:100%">
                          <el-option
                            v-for="opt in TEMPLATE_OBS_UPLOAD_OPTIONS"
                            :key="opt.value"
                            :label="opt.label"
                            :value="opt.value"
                          />
                        </el-select>
                      </div>

                      <div
                        v-if="node.run_mode === NODE_RUN_MODE_CODE_REPO && node.code.code_repo_id"
                        class="field-cell"
                      >
                        <label class="field-label">子目录覆写（可选）</label>
                        <el-input v-model="node.code.subdir" clearable placeholder="留空使用代码仓默认子目录" />
                      </div>

                      <div
                        v-if="node.run_mode === NODE_RUN_MODE_CODE_REPO && node.code.code_repo_id"
                        class="field-cell"
                      >
                        <label class="field-label">Release Tag 准入</label>
                        <div class="field-switch-wrap">
                          <el-checkbox
                            v-model="node.code.require_release_tag"
                            :disabled="!nodeCodeRepoState(node).canRequireReleaseTag"
                          >
                            强校验 tag
                          </el-checkbox>
                        </div>
                        <div v-if="!nodeCodeRepoState(node).canRequireReleaseTag" class="field-helper-text">
                          仅绑定 release-tag 的 Git 代码仓支持
                        </div>
                      </div>

                      <div class="field-cell">
                        <label class="field-label">节点质检覆写</label>
                        <div class="field-switch-wrap">
                          <el-switch v-model="node.has_qc_override" active-text="覆写" inactive-text="默认" />
                        </div>
                      </div>
                    </div>

                    <!-- 可选：单节点质检覆写（保持既有语义不变，仅优化无折行网格排版） -->
                    <div v-if="node.has_qc_override" class="node-qc-box">
                      <div class="node-qc-title">单节点质检覆写（优先于模板级默认质检）</div>
                      <div class="node-qc-grid">
                        <div class="field-cell">
                          <label class="field-label">质检 Git 仓</label>
                          <el-input v-model="node.qc_override.repo_url" placeholder="https://git.example.com/team/general-agent.git" />
                        </div>
                        <div class="field-cell">
                          <label class="field-label">Tag 点</label>
                          <el-input v-model="node.qc_override.tag" placeholder="release-20261221" />
                        </div>
                        <div class="field-cell">
                          <label class="field-label">入口覆盖</label>
                          <el-select
                            v-model="node.qc_override.entrypoint"
                            clearable
                            filterable
                            allow-create
                            placeholder="留空走仓内总脚本入口"
                            style="width:100%"
                          >
                            <el-option
                              v-for="opt in qcScriptRefOptions"
                              :key="opt.value"
                              :label="opt.label"
                              :value="opt.value"
                            />
                          </el-select>
                        </div>
                        <div class="field-cell">
                          <label class="field-label">脚本子目录</label>
                          <el-input v-model="node.qc_override.subdir" placeholder="modules/03-trajectory-qa/qc_scripts" />
                        </div>
                        <div class="field-cell node-qc-flags-cell">
                          <label class="field-label">质检细分开关</label>
                          <div class="qc-switches-inline">
                            <el-checkbox v-model="node.qc_override.enable_rules">规则质检</el-checkbox>
                            <el-checkbox v-model="node.qc_override.enable_model_qc">模型质检</el-checkbox>
                            <el-checkbox v-model="node.qc_override.enable_step_mask">Step Mask</el-checkbox>
                            <el-checkbox v-model="node.qc_override.enable_format_filter">格式过滤</el-checkbox>
                            <el-checkbox v-model="node.qc_override.frontend">前端渲染</el-checkbox>
                            <el-checkbox v-model="node.qc_override.require_release_tag">强校验 tag</el-checkbox>
                          </div>
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </el-tab-pane>

          <!-- 2. 质检配置（模板默认） -->
          <el-tab-pane label="质检配置" name="qc">
            <div class="section-banner">
              <div>
                <strong>模板级默认质检配置（Git 代码仓 + Tag 点 + 内联质检细分开关）</strong>
                <div class="mini-sub">
                  作为模板默认质检自动挂在单阶段或链尾生产节点后执行；若单节点显式配置了 <code>qc_override</code>，则按节点覆写优先。
                </div>
              </div>
              <el-button size="small" plain @click="fillDefaultQcRepo">填入主仓默认</el-button>
            </div>

            <el-form-item label="启用默认质检">
              <el-switch v-model="form.qc_config.enabled" />
            </el-form-item>
            <el-form-item label="质检 Git 仓">
              <el-input v-model="form.qc_config.repo_url" placeholder="https://git.example.com/team/general-agent.git" />
            </el-form-item>
            <el-form-item label="Tag 点">
              <div style="display:flex;gap:8px;width:100%">
                <el-input v-model="form.qc_config.tag" placeholder="例如：release-20261221-qc" style="flex:1" />
                <el-button :loading="validatingQcTag" @click="validateTemplateQcTag">校验 release-tag</el-button>
              </div>
              <div v-if="qcTagCheckMsg" :class="['tag-check-msg', qcTagCheckOk ? 'ok' : 'bad']">
                {{ qcTagCheckMsg }}
              </div>
            </el-form-item>
            <el-form-item label="脚本子目录">
              <el-input v-model="form.qc_config.subdir" placeholder="可选，如 modules/03-trajectory-qa/qc_scripts（独立质检仓可留空）" />
            </el-form-item>
            <el-form-item label="入口脚本覆盖">
              <el-select
                v-model="form.qc_config.entrypoint"
                clearable
                filterable
                allow-create
                placeholder="可选；留空默认走仓内总脚本入口，也可从 manifest 选择或手填"
                style="width:100%"
              >
                <el-option
                  v-for="opt in qcScriptRefOptions"
                  :key="opt.value"
                  :label="opt.label"
                  :value="opt.value"
                />
              </el-select>
            </el-form-item>
            <el-form-item label="质检细分开关">
              <div class="qc-switches-inline">
                <el-checkbox v-model="form.qc_config.enable_rules">规则质检</el-checkbox>
                <el-checkbox v-model="form.qc_config.enable_model_qc">模型质检</el-checkbox>
                <el-checkbox v-model="form.qc_config.enable_step_mask">Step Mask 打标</el-checkbox>
                <el-checkbox v-model="form.qc_config.enable_format_filter">格式 / 长推理过滤</el-checkbox>
                <el-checkbox v-model="form.qc_config.frontend">前端渲染模式</el-checkbox>
              </div>
            </el-form-item>
            <el-row :gutter="16">
              <el-col :span="8">
                <el-form-item label="质检并发数">
                  <el-input-number
                    v-model="form.qc_config.workers"
                    :min="1"
                    :max="64"
                    controls-position="right"
                    style="width:100%"
                  />
                </el-form-item>
              </el-col>
              <el-col :span="8">
                <el-form-item label="最少轮次">
                  <el-input-number
                    v-model="form.qc_config.min_turns"
                    :min="1"
                    :max="1000"
                    controls-position="right"
                    style="width:100%"
                  />
                </el-form-item>
              </el-col>
              <el-col :span="8">
                <el-form-item label="管线预设">
                  <el-select
                    v-model="form.qc_config.qc_pipeline"
                    clearable
                    filterable
                    allow-create
                    placeholder="默认自动"
                    style="width:100%"
                  >
                    <el-option label="oc_qc_v1118（OpenClaw 最新质检管线）" value="oc_qc_v1118" />
                  </el-select>
                </el-form-item>
              </el-col>
            </el-row>
            <el-form-item label="准入校验">
              <el-checkbox v-model="form.qc_config.require_release_tag">
                强校验 SIT release-tag（要求符合 release-* / vX.Y.Z 规范且远端 refs/tags 存在）
              </el-checkbox>
            </el-form-item>
          </el-tab-pane>

          <!-- 3. 默认归档策略 (TEAM-286) -->
          <el-tab-pane label="默认归档策略" name="archive">
            <div class="section-banner">
              <div>
                <strong>模板默认最终归档策略（仅归档全链通过轨迹 uuid_map + 成品 .jsonl）</strong>
                <div class="mini-sub">
                  使用此模板新建链式任务时自动继承以下归档策略；任务提交抽屉中仍可按需覆盖本次任务的归档目标 OBS 路径。
                </div>
              </div>
              <el-switch
                v-model="form.archive_config.enabled"
                inline-prompt
                active-text="默认开启"
                inactive-text="暂不开启"
              />
            </div>

            <el-row :gutter="16">
              <el-col :span="14">
                <el-form-item label="默认归档模式">
                  <el-select
                    v-model="form.archive_config.mode"
                    style="width:100%"
                    :disabled="!form.archive_config.enabled"
                  >
                    <el-option
                      v-for="opt in TEMPLATE_ARCHIVE_MODE_OPTIONS"
                      :key="opt.value"
                      :label="opt.label"
                      :value="opt.value"
                    />
                  </el-select>
                </el-form-item>
              </el-col>
              <el-col :span="10">
                <el-form-item label="微批大小">
                  <el-input-number
                    v-model="form.archive_config.micro_batch_size"
                    :min="1"
                    :max="5000"
                    controls-position="right"
                    style="width:100%"
                    :disabled="!form.archive_config.enabled || form.archive_config.mode !== 'auto_streaming'"
                  />
                </el-form-item>
              </el-col>
            </el-row>

            <el-row :gutter="16">
              <el-col :span="12">
                <el-form-item label="归档期改址">
                  <el-checkbox v-model="form.archive_config.allow_override_at_archive">
                    允许手动触发归档时动态覆盖目标路径
                  </el-checkbox>
                </el-form-item>
              </el-col>
              <el-col :span="12">
                <el-form-item label="同步至 OBS">
                  <el-checkbox v-model="form.archive_config.upload_to_obs">
                    归档落盘后自动同步上传至目标 OBS 目录
                  </el-checkbox>
                </el-form-item>
              </el-col>
            </el-row>

            <el-form-item label="默认归档路径">
              <el-input
                v-model="form.archive_config.target_obs_path"
                clearable
                placeholder="选填：白名单前缀下的 obs:// 路径或相对子目录，留空则由各批次决定或使用平台默认前缀"
              />
              <div v-if="archiveTargetError" class="tag-check-msg bad">
                {{ archiveTargetError }}
              </div>
              <div v-else-if="allowedArchivePrefixes.length" class="mini-sub">
                允许的归档白名单前缀：{{ allowedArchivePrefixes.join(' 、 ') }}
              </div>
            </el-form-item>
          </el-tab-pane>

          <!-- 4. 默认标签配置 -->
          <el-tab-pane :label="`默认标签 (${form.tags.length})`" name="tags">
            <div class="section-banner">
              <div>
                <strong>模板默认标签列表</strong>
                <div class="mini-sub">任务提交页选中此模板后会自动回填这些标签，用户在提交页仍可自由增删。</div>
              </div>
            </div>

            <el-form-item label="常用预设标签">
              <div class="preset-tag-row">
                <el-check-tag
                  v-for="tag in PRESET_TEMPLATE_TAGS"
                  :key="tag"
                  :checked="form.tags.includes(tag)"
                  @change="togglePresetTag(tag)"
                >
                  {{ tag }}
                </el-check-tag>
              </div>
            </el-form-item>

            <el-form-item label="自定义标签">
              <div style="display:flex;gap:8px;width:360px">
                <el-input
                  v-model="customTagInput"
                  placeholder="输入自定义标签后回车或点添加"
                  @keyup.enter="addCustomTag"
                />
                <el-button @click="addCustomTag">添加</el-button>
              </div>
            </el-form-item>

            <el-form-item label="已选默认标签">
              <div v-if="form.tags.length" class="tag-chips">
                <el-tag
                  v-for="tag in form.tags"
                  :key="tag"
                  closable
                  @close="removeTag(tag)"
                >
                  {{ tag }}
                </el-tag>
              </div>
              <span v-else class="mini-muted">尚未选择任何默认标签</span>
            </el-form-item>
          </el-tab-pane>

          <!-- 5. 模型配置（main / evaluator / user / qc） -->
          <el-tab-pane label="模型配置" name="models">
            <div class="section-banner">
              <div>
                <strong>多角色模型配置（Main / Evaluator / User / QC）</strong>
                <div class="mini-sub">
                  统一维护生产与质检各角色模型、网关地址及 <code>invite_code</code> / <code>secret_ref</code>（严禁填写明文 API Key）。
                </div>
              </div>
            </div>

            <div class="model-role-grid">
              <div class="role-card">
                <div class="role-title">Main（主模型）</div>
                <el-form-item label="model_name" label-width="95px">
                  <el-input v-model="form.model_config.main.model_name" placeholder="如 GLM-53_agent_256K" />
                </el-form-item>
                <el-form-item label="url" label-width="95px">
                  <el-input v-model="form.model_config.main.url" placeholder="如 http://llm-gateway.example.internal:8082/v1" />
                </el-form-item>
                <el-form-item label="invite_code" label-width="95px">
                  <el-input v-model="form.model_config.main.invite_code" placeholder="如 self_host / pangu" />
                </el-form-item>
                <el-form-item label="secret_ref" label-width="95px">
                  <el-input v-model="form.model_config.main.secret_ref" placeholder="可选，如 env:MAIN_API_KEY" />
                </el-form-item>
              </div>

              <div class="role-card">
                <div class="role-title">Evaluator（评测模型）</div>
                <el-form-item label="model_name" label-width="95px">
                  <el-input v-model="form.model_config.evaluator.model_name" placeholder="如 deepseek-v4.1-flash" />
                </el-form-item>
                <el-form-item label="url" label-width="95px">
                  <el-input v-model="form.model_config.evaluator.url" placeholder="如 http://llm-gateway.example.internal:8082/" />
                </el-form-item>
                <el-form-item label="invite_code" label-width="95px">
                  <el-input v-model="form.model_config.evaluator.invite_code" placeholder="如 self_host" />
                </el-form-item>
                <el-form-item label="secret_ref" label-width="95px">
                  <el-input v-model="form.model_config.evaluator.secret_ref" placeholder="可选，如 env:EVAL_API_KEY" />
                </el-form-item>
              </div>

              <div class="role-card">
                <div class="role-title">User（用户模拟模型）</div>
                <el-form-item label="model_name" label-width="95px">
                  <el-input v-model="form.model_config.user.model_name" placeholder="如 gemini-3.5-flash" />
                </el-form-item>
                <el-form-item label="url" label-width="95px">
                  <el-input v-model="form.model_config.user.url" placeholder="必须以 /v1 结尾" />
                </el-form-item>
                <el-form-item label="invite_code" label-width="95px">
                  <el-input v-model="form.model_config.user.invite_code" placeholder="如 self_host" />
                </el-form-item>
                <el-form-item label="secret_ref" label-width="95px">
                  <el-input v-model="form.model_config.user.secret_ref" placeholder="可选，如 env:USER_API_KEY" />
                </el-form-item>
              </div>

              <div class="role-card">
                <div class="role-title">QC（独立质检模型，可选）</div>
                <el-form-item label="model_name" label-width="95px">
                  <el-input v-model="form.model_config.qc.model_name" placeholder="留空复用默认/主模型" />
                </el-form-item>
                <el-form-item label="url" label-width="95px">
                  <el-input v-model="form.model_config.qc.url" placeholder="OpenAI 兼容 /v1 地址" />
                </el-form-item>
                <el-form-item label="invite_code" label-width="95px">
                  <el-input v-model="form.model_config.qc.invite_code" placeholder="如 self_host" />
                </el-form-item>
                <el-form-item label="secret_ref" label-width="95px">
                  <el-input v-model="form.model_config.qc.secret_ref" placeholder="可选，如 env:QC_API_KEY" />
                </el-form-item>
              </div>
            </div>
          </el-tab-pane>

          <!-- 6. Harness 与运行默认配置 -->
          <el-tab-pane label="Harness 与运行默认" name="harness">
            <div class="harness-defaults-grid">
              <div class="field-cell">
                <label class="field-label">Harness 方案</label>
                <el-select v-model="form.harness_config.harness_config_id" clearable filterable placeholder="可选：平台 Harness 配置方案" style="width:100%">
                  <el-option
                    v-for="hc in harnessConfigList"
                    :key="hc.id"
                    :label="`#${hc.id} ${hc.name} (${hc.harness_type})`"
                    :value="hc.id"
                  />
                </el-select>
              </div>

              <div class="field-cell">
                <label class="field-label">API 协议类型</label>
                <el-select v-model="form.harness_config.model_api_type" clearable placeholder="默认按 Harness 自动选择" style="width:100%">
                  <el-option label="OpenAI Completions" value="openai-completions" />
                  <el-option label="Anthropic Messages" value="anthropic-messages" />
                </el-select>
              </div>

              <div class="field-cell">
                <label class="field-label">默认任务队列</label>
                <el-select v-model="form.harness_config.queue_id" clearable filterable placeholder="可选：默认提交队列" style="width:100%">
                  <el-option v-for="q in queueList" :key="q.id" :label="formatQueueConcurrencyLabel(q)" :value="q.id" />
                </el-select>
              </div>

              <div class="field-cell">
                <label class="field-label">默认并发数</label>
                <el-input-number v-model="form.harness_config.concurrent_num" :min="1" :max="10000" controls-position="right" style="width:100%" />
              </div>

              <div class="field-cell">
                <label class="field-label">默认沙箱配置</label>
                <el-select v-model="form.harness_config.sandbox_config_id" clearable filterable placeholder="可选：默认沙箱资源规格" style="width:100%">
                  <el-option
                    v-for="sc in sandboxConfigList"
                    :key="sc.id"
                    :label="`#${sc.id} ${sc.name} (${sc.type || 'linux'})`"
                    :value="sc.id"
                  />
                </el-select>
              </div>

              <div class="field-cell">
                <label class="field-label">默认阶段超时 (s)</label>
                <el-input-number
                  v-model="form.harness_config.timeout_seconds"
                  :min="15"
                  :max="36000"
                  :placeholder="String(DEFAULT_TEMPLATE_TIMEOUT_SECONDS)"
                  controls-position="right"
                  style="width:100%"
                />
              </div>

              <div class="field-cell">
                <label class="field-label">默认生产驱动</label>
                <el-select v-model="form.harness_config.produce_driver" style="width:100%">
                  <el-option
                    v-for="opt in TEMPLATE_PRODUCE_DRIVER_OPTIONS"
                    :key="opt.value"
                    :label="opt.label"
                    :value="opt.value"
                  />
                </el-select>
              </div>

              <div class="field-cell">
                <label class="field-label">默认 OBS 上传</label>
                <el-select v-model="form.harness_config.obs_upload_mode" style="width:100%">
                  <el-option
                    v-for="opt in TEMPLATE_OBS_UPLOAD_OPTIONS"
                    :key="opt.value"
                    :label="opt.label"
                    :value="opt.value"
                  />
                </el-select>
              </div>

              <!-- 默认镜像：强收口至「镜像管理」 -->
              <div class="field-cell">
                <div class="field-label-row">
                  <label class="field-label">默认镜像（镜像管理）</label>
                  <div class="field-label-actions">
                    <a
                      v-if="authStore.isOperator"
                      :href="imagesRouteHref"
                      target="_blank"
                      rel="noopener noreferrer"
                      class="asset-jump-link"
                    >
                      镜像管理 ↗
                    </a>
                    <button
                      type="button"
                      class="inline-text-action"
                      :disabled="refreshingAssets"
                      @click="refreshAssetOptions"
                    >
                      {{ refreshingAssets ? '刷新中…' : '刷新' }}
                    </button>
                  </div>
                </div>
                <el-select
                  v-model="form.image_name"
                  filterable
                  clearable
                  placeholder="从「镜像管理」选择默认容器镜像"
                  style="width:100%"
                >
                  <el-option
                    v-if="defaultImageState.kind === 'unregistered_legacy'"
                    :label="`[历史未登记] ${form.image_name}`"
                    :value="form.image_name"
                    disabled
                  />
                  <el-option
                    v-else-if="defaultImageState.kind === 'registered_disabled'"
                    :label="`[已停用] ${defaultImageState.image.name} (${form.image_name})`"
                    :value="form.image_name"
                    disabled
                  />
                  <el-option
                    v-for="img in enabledImages"
                    :key="img.id"
                    :label="`${img.name} (${img.address})`"
                    :value="img.address"
                  >
                    <div class="asset-option-row">
                      <span class="asset-option-main">{{ img.name }}</span>
                      <span class="asset-option-sub">{{ img.address }}</span>
                    </div>
                  </el-option>
                  <template #empty>
                    <div class="select-empty-guide">
                      <div>暂无可用已登记镜像，请先在「镜像管理」注册</div>
                      <a
                        v-if="authStore.isOperator"
                        :href="imagesRouteHref"
                        target="_blank"
                        rel="noopener noreferrer"
                        class="asset-jump-link"
                      >
                        前往镜像管理 ↗
                      </a>
                    </div>
                  </template>
                </el-select>
                <div v-if="defaultImageState.warning" class="compat-warning-inline">
                  <el-tag size="small" type="warning" effect="light">
                    {{ defaultImageState.kind === 'registered_disabled' ? '已停用镜像' : '历史未登记镜像' }}
                  </el-tag>
                  <span class="compat-warning-text">{{ defaultImageState.warning }}</span>
                    <button type="button" class="inline-text-action" @click="form.image_name = ''">清空改选</button>
                </div>
              </div>

              <!-- 默认代码仓：强收口至「代码管理」 -->
              <div class="field-cell">
                <div class="field-label-row">
                  <label class="field-label">默认代码仓（代码管理）</label>
                  <div class="field-label-actions">
                    <a
                      v-if="authStore.isOperator"
                      :href="codeReposRouteHref"
                      target="_blank"
                      rel="noopener noreferrer"
                      class="asset-jump-link"
                    >
                      代码管理 ↗
                    </a>
                    <button
                      type="button"
                      class="inline-text-action"
                      :disabled="refreshingAssets"
                      @click="refreshAssetOptions"
                    >
                      {{ refreshingAssets ? '刷新中…' : '刷新' }}
                    </button>
                  </div>
                </div>
                <el-select
                  v-model="form.code_repo_id"
                  filterable
                  clearable
                  placeholder="从「代码管理」选择默认代码仓（选填）"
                  style="width:100%"
                >
                  <el-option
                    v-if="defaultCodeRepoState.kind === 'registered_disabled'"
                    :label="`[已停用] ${defaultCodeRepoState.repo.name} / ${defaultCodeRepoState.repo.version}`"
                    :value="defaultCodeRepoState.repoId"
                    disabled
                  />
                  <el-option
                    v-else-if="defaultCodeRepoState.kind === 'registered_missing'"
                    :label="`[已删除代码仓 #${defaultCodeRepoState.repoId}]`"
                    :value="defaultCodeRepoState.repoId"
                    disabled
                  />
                  <el-option
                    v-for="repo in enabledCodeRepos"
                    :key="repo.id"
                    :label="`${repo.name} / ${repo.version}`"
                    :value="repo.id"
                  >
                    <div class="asset-option-row">
                      <span class="asset-option-main">
                        <el-tag :type="repo.source_type === 'git' ? 'success' : 'info'" size="small" effect="plain" style="margin-right:4px">
                          {{ repo.source_type === 'git' ? 'Git' : 'OBS' }}
                        </el-tag>
                        {{ repo.name }} / {{ repo.version }}
                      </span>
                      <span class="asset-option-sub">
                        {{ repo.source_type === 'git' ? (repo.branch || 'main') : (repo.obs_path || '') }}
                      </span>
                    </div>
                  </el-option>
                  <template #empty>
                    <div class="select-empty-guide">
                      <div>暂无可用已登记代码仓，请先在「代码管理」登记</div>
                      <a
                        v-if="authStore.isOperator"
                        :href="codeReposRouteHref"
                        target="_blank"
                        rel="noopener noreferrer"
                        class="asset-jump-link"
                      >
                        前往代码管理 ↗
                      </a>
                    </div>
                  </template>
                </el-select>
                <div v-if="defaultCodeRepoState.summary" class="default-repo-mini">
                  <span class="mono-text">{{ defaultCodeRepoState.summary.locationValue }}</span>
                  <span v-if="defaultCodeRepoState.summary.branchOrRef"> · {{ defaultCodeRepoState.summary.branchOrRef }}</span>
                  <span> · 入口 {{ defaultCodeRepoState.summary.entrypointDisplay }}</span>
                </div>
                <div v-if="defaultCodeRepoState.warning" class="compat-warning-inline">
                  <el-tag size="small" type="warning" effect="light">兼容提示</el-tag>
                  <span class="compat-warning-text">{{ defaultCodeRepoState.warning }}</span>
                </div>
              </div>
            </div>

            <el-collapse style="margin-top:12px">
              <el-collapse-item title="兼容旧版：用户模拟 Agents 原始配置（选填）" name="legacy-agents">
                <div class="agent-tabs-header">
                  <el-button size="small" text type="primary" @click="addAgent"><el-icon><Plus /></el-icon> 添加 Agent</el-button>
                </div>
                <el-tabs v-model="activeAgentTab" type="card" @tab-remove="removeAgentTab">
                  <el-tab-pane v-for="(ag, idx) in agents" :key="idx" :label="ag.name || '未命名'" :name="String(idx)" :closable="idx !== 0">
                    <el-form-item label="Agent 名称">
                      <el-input v-model="ag.name" placeholder="例如：user_simulator" />
                    </el-form-item>
                    <el-form-item label="Base URL">
                      <el-input v-model="ag.base_url" placeholder="例如：http://llm-proxy.example.internal:8084" />
                    </el-form-item>
                    <el-form-item label="API Key">
                      <div style="display:flex;gap:8px;width:100%">
                        <el-input v-model="ag.api_key" placeholder="留空则无" style="flex:1" show-password />
                        <el-button type="primary" @click="openKeyDialog(idx)">新建KEY</el-button>
                      </div>
                    </el-form-item>
                    <el-form-item label="API 类型">
                      <el-select v-model="ag.api" clearable style="width:100%">
                        <el-option label="OpenAI Completions" value="openai-completions" />
                        <el-option label="Anthropic Messages" value="anthropic-messages" />
                      </el-select>
                    </el-form-item>
                    <el-form-item label="模型 ID">
                      <el-input v-model="ag.model" placeholder="例如：gemini-3-flash-preview" />
                    </el-form-item>
                  </el-tab-pane>
                </el-tabs>
              </el-collapse-item>
            </el-collapse>
          </el-tab-pane>
        </el-tabs>
      </el-form>

      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="saveTemplate">保存模板</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="keyDialogVisible" title="新建 API Key" width="480px" destroy-on-close>
      <el-form label-width="100px">
        <el-form-item label="Invite Code">
          <el-input v-model="keyForm.invite_code" placeholder="pangu" />
        </el-form-item>
        <el-form-item label="Name">
          <el-input v-model="keyForm.name" placeholder="用途标识" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="keyDialogVisible = false">取消</el-button>
        <el-button type="primary" @click="generateApiKey" :loading="keyGenerating">生成</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ArrowRight, Plus } from '@element-plus/icons-vue'
import api from '../api'
import { useAuthStore } from '../stores/auth'
import { useHarnessStore } from '../stores/harness'
import {
  computeQueueConcurrencyWarning,
  formatQueueConcurrencyLabel,
  validateArchiveTargetPath,
} from '../utils/chainHelpers'
import {
  PRESET_TEMPLATE_TAGS,
  DEFAULT_QC_REPO_URL,
  DEFAULT_QC_SUBDIR,
  DEFAULT_TEMPLATE_TIMEOUT_SECONDS,
  NODE_RUN_MODE_IMAGE_ENTRYPOINT,
  NODE_RUN_MODE_CODE_REPO,
  NODE_RUN_MODE_OPTIONS,
  NODE_EXECUTION_MODES,
  NODE_HARNESS_OPTIONS,
  RUNNER_MODE_OPTIONS,
  TEMPLATE_ARCHIVE_MODE_OPTIONS,
  TEMPLATE_OBS_UPLOAD_OPTIONS,
  TEMPLATE_PRODUCE_DRIVER_OPTIONS,
  TEMPLATE_SPECIALTY_OPTIONS,
  createEmptyPipelineNode,
  createEmptyTemplateForm,
  movePipelineNode,
  hydrateTemplateToForm,
  buildTemplateSavePayload,
  summarizeTemplate,
  inspectRegisteredImageState,
  inspectRegisteredCodeRepoState,
  getNodeAdvancedOverrides,
  extractReleaseTagFromRepoBranch,
} from '../utils/configTemplateHelpers'

const router = useRouter()
const authStore = useAuthStore()
const harnessStore = useHarnessStore()

const templates = ref([])
const loading = ref(false)
const searchKeyword = ref('')
const dialogVisible = ref(false)
const isEditing = ref(false)
const saving = ref(false)
const activeTab = ref('pipeline')
const activeAgentTab = ref('0')
const customTagInput = ref('')
const validatingQcTag = ref(false)
const qcTagCheckMsg = ref('')
const qcTagCheckOk = ref(false)
let editingId = null
let nextNodeUiKey = 1

const imageList = ref([])
const codeRepoList = ref([])
const queueList = ref([])
const harnessConfigList = ref([])
const sandboxConfigList = ref([])
const qcScriptChains = ref([])
const allowedArchivePrefixes = ref([])
const optionsLoaded = ref(false)
const refreshingAssets = ref(false)

const expandedAdvancedKeys = ref(new Set())

const keyDialogVisible = ref(false)
const keyGenerating = ref(false)
const keyForm = ref({ invite_code: 'pangu', name: '' })
let keyTargetAgentIdx = -1

const form = ref(createEmptyTemplateForm())
const agents = ref([{ name: 'user_simulator', model: '', provider: '', base_url: '', api_key: '', api: '', invite_code: '' }])

const imagesRouteHref = computed(() => router.resolve('/images').href)
const codeReposRouteHref = computed(() => router.resolve('/code-repos').href)

const enabledImages = computed(() => (imageList.value || []).filter((img) => img && img.enabled !== false))
const enabledCodeRepos = computed(() => (codeRepoList.value || []).filter((r) => r && r.enabled !== false))

const defaultImageState = computed(() =>
  inspectRegisteredImageState(form.value.image_name, imageList.value, { loaded: optionsLoaded.value }),
)

const defaultCodeRepoState = computed(() =>
  inspectRegisteredCodeRepoState(form.value.code_repo_id, codeRepoList.value, { loaded: optionsLoaded.value }),
)

const harnessTypeOptions = computed(() => {
  const base = Array.isArray(harnessStore.types) && harnessStore.types.length ? harnessStore.types : []
  return Array.from(new Set([...base, ...NODE_HARNESS_OPTIONS]))
})

const qcScriptRefOptions = computed(() => {
  const out = []
  for (const ch of qcScriptChains.value || []) {
    for (const v of ch.versions || []) {
      out.push({
        value: v.ref,
        label: `${v.ref}${ch.description ? ` — ${ch.description}` : ''}`,
      })
    }
  }
  return out
})

const archiveTargetError = computed(
  () => validateArchiveTargetPath(form.value.archive_config?.target_obs_path, { allowEmpty: true }).error,
)

const filteredTemplates = computed(() => {
  const kw = searchKeyword.value.trim().toLowerCase()
  if (!kw) return templates.value
  return templates.value.filter((row) => {
    const tags = Array.isArray(row.tags) ? row.tags : []
    return (
      String(row.id).includes(kw) ||
      String(row.name || '').toLowerCase().includes(kw) ||
      String(row.description || '').toLowerCase().includes(kw) ||
      tags.some((t) => String(t).toLowerCase().includes(kw))
    )
  })
})

function summaryOf(row) { return summarizeTemplate(row) }

function activeRunModeDesc(mode) {
  const hit = NODE_RUN_MODE_OPTIONS.find((opt) => opt.value === mode)
  return hit ? hit.shortDesc : ''
}

function nodeImageState(node) {
  return inspectRegisteredImageState(node?.image, imageList.value, { loaded: optionsLoaded.value })
}

function nodeCodeRepoState(node) {
  return inspectRegisteredCodeRepoState(node?.code, codeRepoList.value, {
    loaded: optionsLoaded.value,
    legacyCode: node?.legacy_code || null,
  })
}

function nodeAdvancedSummary(node) {
  return getNodeAdvancedOverrides(node, codeRepoList.value)
}

function assignNodeUiKeysAndExpandDefaults(nodes) {
  const nextSet = new Set()
  for (const node of nodes || []) {
    if (!node._uiKey) node._uiKey = nextNodeUiKey++
    const adv = getNodeAdvancedOverrides(node, codeRepoList.value)
    if (adv.hasOverrides || Boolean(nodeQueueWarning(node))) {
      nextSet.add(node._uiKey)
    }
  }
  expandedAdvancedKeys.value = nextSet
}

function isNodeAdvancedExpanded(node) {
  return Boolean(node?._uiKey && expandedAdvancedKeys.value.has(node._uiKey))
}

function toggleNodeAdvanced(node) {
  if (!node._uiKey) node._uiKey = nextNodeUiKey++
  const next = new Set(expandedAdvancedKeys.value)
  if (next.has(node._uiKey)) next.delete(node._uiKey)
  else next.add(node._uiKey)
  expandedAdvancedKeys.value = next
}

function onNodeCodeRepoChange(node) {
  const repoId = node?.code?.code_repo_id
  if (!repoId) {
    node.code.require_release_tag = false
    return
  }
  const matched = (codeRepoList.value || []).find((r) => Number(r.id) === Number(repoId)) || null
  if (matched) {
    node.code.source_type = matched.source_type === 'obs' ? 'obs' : 'git'
    const canTag = matched.source_type === 'git' && Boolean(extractReleaseTagFromRepoBranch(matched.branch))
    if (!canTag) {
      node.code.require_release_tag = false
    }
  }
}

function nodeQueueWarning(node) {
  const effQid = String(node?.queue_id || form.value?.harness_config?.queue_id || '').trim()
  if (!effQid) return ''
  const q = (queueList.value || []).find((item) => item.id === effQid)
  return computeQueueConcurrencyWarning(node?.max_concurrency, q)
}
function harnessTagStyle(type) { return harnessStore.tagStyle(type) }
function harnessLabel(type) { return harnessStore.label(type) || type }
function formatImageOsTag(os) {
  const key = String(os || 'linux').trim().toLowerCase()
  if (key === 'windows') return 'Win'
  if (key === 'harmony_pc_x86') return 'Harmony'
  return 'Linux'
}
function formatTime(ts) { return ts ? String(ts).slice(0, 19).replace('T', ' ') : '—' }

async function copyTemplateId(id) {
  try {
    await navigator.clipboard.writeText(String(id))
    ElMessage.success(`已复制模板 ID: ${id}`)
  } catch {
    ElMessage.info(`模板 ID: ${id}`)
  }
}

function onHarnessTypeChange(val) {
  form.value.harness_config.harness_type = val
  const curId = form.value.harness_config.harness_config_id
  const matched = (harnessConfigList.value || []).find((hc) => hc && hc.id === curId)
  if (!matched || matched.harness_type !== val) {
    const candidates = (harnessConfigList.value || []).filter((hc) => hc && hc.harness_type === val)
    const defScheme = candidates.find((hc) => hc.is_default) || candidates[0] || null
    form.value.harness_config.harness_config_id = defScheme ? defScheme.id : null
    form.value.harness_config.harness_config_version_id = null
  }
}

function addPipelineNode() {
  const idx = form.value.pipeline_config.nodes.length
  const node = createEmptyPipelineNode(idx)
  node._uiKey = nextNodeUiKey++
  form.value.pipeline_config.nodes.push(node)
  if (form.value.pipeline_config.nodes.length >= 2) {
    form.value.pipeline_config.enabled = true
  }
}

function removeNode(idx) {
  const removed = form.value.pipeline_config.nodes[idx]
  if (removed?._uiKey && expandedAdvancedKeys.value.has(removed._uiKey)) {
    const next = new Set(expandedAdvancedKeys.value)
    next.delete(removed._uiKey)
    expandedAdvancedKeys.value = next
  }
  form.value.pipeline_config.nodes.splice(idx, 1)
  form.value.pipeline_config.nodes.forEach((n, i) => { n.order = i })
  if (form.value.pipeline_config.nodes.length === 0) {
    form.value.pipeline_config.enabled = false
  }
}

function reorderNode(idx, delta) {
  form.value.pipeline_config.nodes = movePipelineNode(form.value.pipeline_config.nodes, idx, delta)
}

function fillDefaultQcRepo() {
  form.value.qc_config.enabled = true
  if (!form.value.qc_config.repo_url) form.value.qc_config.repo_url = DEFAULT_QC_REPO_URL
  if (!form.value.qc_config.subdir) form.value.qc_config.subdir = DEFAULT_QC_SUBDIR
}

async function validateTemplateQcTag() {
  const repoUrl = String(form.value.qc_config.repo_url || '').trim()
  const tag = String(form.value.qc_config.tag || '').trim()
  if (!repoUrl || !tag) {
    ElMessage.warning('请先填写质检 Git 仓与 Tag 点')
    return
  }
  validatingQcTag.value = true
  qcTagCheckMsg.value = ''
  try {
    const res = await api.post('/code-repos/validate-release-tag', {
      repo_url: repoUrl,
      release_tag: tag,
      subdir: form.value.qc_config.subdir || '',
      require_release_tag: true,
    })
    qcTagCheckOk.value = Boolean(res?.allowed)
    qcTagCheckMsg.value = res?.allowed
      ? `✓ 校验通过：${res.tag || tag}${res.commit ? ` · commit ${String(res.commit).slice(0, 10)}` : ''}`
      : `✕ 校验未通过：${res?.reason || 'tag 不存在或不合规'}`
  } catch (err) {
    qcTagCheckOk.value = false
    qcTagCheckMsg.value = `✕ 校验失败：${err?.response?.data?.detail || err?.message || '请求失败'}`
  } finally {
    validatingQcTag.value = false
  }
}

function togglePresetTag(tag) {
  const idx = form.value.tags.indexOf(tag)
  if (idx >= 0) form.value.tags.splice(idx, 1)
  else form.value.tags.push(tag)
}

function addCustomTag() {
  const val = customTagInput.value.trim()
  if (!val) return
  if (!form.value.tags.includes(val)) form.value.tags.push(val)
  customTagInput.value = ''
}

function removeTag(tag) {
  const idx = form.value.tags.indexOf(tag)
  if (idx >= 0) form.value.tags.splice(idx, 1)
}

function openKeyDialog(agentIdx) {
  keyTargetAgentIdx = agentIdx
  const ag = agents.value[agentIdx]
  keyForm.value.invite_code = form.value.model_config.main.invite_code || 'pangu'
  keyForm.value.name = `${ag.name || 'agent'}-${form.value.name || 'template'}`
  keyDialogVisible.value = true
}

async function generateApiKey() {
  keyGenerating.value = true
  try {
    const baseUrl = agents.value[keyTargetAgentIdx]?.base_url || form.value.model_config.main.url
    const params = { invite_code: keyForm.value.invite_code, name: keyForm.value.name }
    if (baseUrl) params.base_url = baseUrl
    const res = await api.post('/generate-api-key', null, { params })
    agents.value[keyTargetAgentIdx].api_key = res.api_key
    ElMessage.success(`API Key 已生成: ${res.api_key.slice(0, 4)}****${res.api_key.slice(-4)}`)
    keyDialogVisible.value = false
  } catch {
  } finally {
    keyGenerating.value = false
  }
}

function addAgent() {
  agents.value.push({ name: '', model: '', provider: '', base_url: '', api_key: '', api: '', invite_code: '' })
  activeAgentTab.value = String(agents.value.length - 1)
}

function removeAgentTab(tabName) {
  const idx = parseInt(tabName)
  if (idx === 0) return
  agents.value.splice(idx, 1)
  if (parseInt(activeAgentTab.value) >= agents.value.length) {
    activeAgentTab.value = String(agents.value.length - 1)
  }
}

async function loadTemplates() {
  loading.value = true
  try {
    templates.value = await api.get('/config-templates')
  } finally {
    loading.value = false
  }
}

async function loadOptions() {
  const [imgs, repos, queues, hcs, sbxs, chainOpts] = await Promise.allSettled([
    api.get('/images'),
    api.get('/code-repos'),
    api.get('/queues'),
    api.get('/harness-configs'),
    api.get('/sandbox-configs', { silent: true }),
    api.get('/chains/options', { silent: true }),
  ])
  imageList.value = imgs.status === 'fulfilled' && Array.isArray(imgs.value) ? imgs.value : []
  codeRepoList.value = repos.status === 'fulfilled' && Array.isArray(repos.value) ? repos.value : []
  queueList.value = queues.status === 'fulfilled' && Array.isArray(queues.value) ? queues.value : []
  harnessConfigList.value = hcs.status === 'fulfilled' && Array.isArray(hcs.value) ? hcs.value : []
  if (sbxs.status === 'fulfilled' && Array.isArray(sbxs.value)) {
    sandboxConfigList.value = sbxs.value
  } else if (chainOpts.status === 'fulfilled' && Array.isArray(chainOpts.value?.sandbox_configs)) {
    sandboxConfigList.value = chainOpts.value.sandbox_configs
  }
  if (chainOpts.status === 'fulfilled' && chainOpts.value) {
    qcScriptChains.value = chainOpts.value.qc_script_chains || []
    allowedArchivePrefixes.value = chainOpts.value.allowed_archive_prefixes || []
  }
  optionsLoaded.value = true
}

async function refreshAssetOptions() {
  refreshingAssets.value = true
  try {
    const [imgs, repos] = await Promise.allSettled([
      api.get('/images'),
      api.get('/code-repos'),
    ])
    if (imgs.status === 'fulfilled' && Array.isArray(imgs.value)) imageList.value = imgs.value
    if (repos.status === 'fulfilled' && Array.isArray(repos.value)) codeRepoList.value = repos.value
    optionsLoaded.value = true
    ElMessage.success('已刷新镜像与代码仓列表')
  } finally {
    refreshingAssets.value = false
  }
}

function openCreateDialog() {
  isEditing.value = false
  editingId = null
  form.value = createEmptyTemplateForm()
  expandedAdvancedKeys.value = new Set()
  agents.value = [{ name: 'user_simulator', model: '', provider: '', base_url: '', api_key: '', api: '', invite_code: '' }]
  customTagInput.value = ''
  qcTagCheckMsg.value = ''
  activeTab.value = 'pipeline'
  activeAgentTab.value = '0'
  dialogVisible.value = true
}

function openEditDialog(row) {
  isEditing.value = true
  editingId = row.id
  form.value = hydrateTemplateToForm(row)
  assignNodeUiKeysAndExpandDefaults(form.value.pipeline_config.nodes)
  try {
    const parsed = JSON.parse(row.agents_json || '[]')
    agents.value = parsed.length ? parsed : [{ name: 'user_simulator', model: '', provider: '', base_url: '', api_key: '', api: '', invite_code: '' }]
  } catch {
    agents.value = [{ name: 'user_simulator', model: '', provider: '', base_url: '', api_key: '', api: '', invite_code: '' }]
  }
  customTagInput.value = ''
  qcTagCheckMsg.value = ''
  activeTab.value = 'pipeline'
  activeAgentTab.value = '0'
  dialogVisible.value = true
}

function openCloneDialog(row) {
  openEditDialog(row)
  isEditing.value = false
  editingId = null
  form.value.name = `${row.name}-副本`
}

async function saveTemplate() {
  const { payload, error } = buildTemplateSavePayload(form.value, agents.value, {
    codeRepoList: codeRepoList.value,
  })
  if (error || !payload) {
    ElMessage.warning(error || '模板配置校验失败')
    return
  }
  saving.value = true
  try {
    if (isEditing.value) {
      await api.put(`/config-templates/${editingId}`, payload)
      ElMessage.success('模板已更新')
    } else {
      await api.post('/config-templates', payload)
      ElMessage.success('模板已创建')
    }
    dialogVisible.value = false
    loadTemplates()
  } finally {
    saving.value = false
  }
}

async function setDefault(row) {
  await api.put(`/config-templates/${row.id}/set-default`)
  ElMessage.success('已设为默认模板')
  loadTemplates()
}

async function deleteTemplate(row) {
  await ElMessageBox.confirm(`确认删除模板 #${row.id}「${row.name}」？`, '提示', { type: 'warning' })
  await api.delete(`/config-templates/${row.id}`)
  ElMessage.success('已删除')
  loadTemplates()
}

onMounted(() => {
  harnessStore.load()
  loadTemplates()
  loadOptions()
})
</script>

<style scoped>
.header-row { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; margin-bottom: 18px; }
.header-actions { display: flex; align-items: center; gap: 10px; }
h2 { color: var(--text-primary); font-size: 24px; font-weight: 700; margin: 0 0 4px; }
.page-sub { color: var(--text-secondary, #64748b); font-size: 13px; }
.id-cell { display: flex; align-items: center; justify-content: center; gap: 4px; }
.mono-id { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-weight: 700; color: var(--el-color-primary); }
.mono-clip { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; max-width: 130px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mono-text { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.tpl-name-cell { display: flex; align-items: center; }
.tpl-name { font-weight: 600; }
.tpl-desc { font-size: 12px; color: #64748b; margin-top: 2px; }
.mini-sub { font-size: 12px; color: #64748b; margin-top: 2px; }
.mini-muted { color: #94a3b8; font-size: 12px; }
.tag-chips { display: flex; flex-wrap: wrap; gap: 4px; }
.tpl-tabs { margin-top: 10px; }

/* 顶栏 3 列基础信息：顶部单行标签，零折行、不裁切 */
.tpl-meta-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.25fr) minmax(0, 0.85fr) minmax(0, 1.1fr);
  gap: 14px;
  margin-bottom: 6px;
}
.pipeline-global-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
  margin-bottom: 14px;
}
.harness-defaults-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px 18px;
}
.field-cell {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}
.field-label-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  min-height: 20px;
}
.field-label {
  font-size: 12.5px;
  font-weight: 600;
  color: #334155;
  line-height: 1.3;
  white-space: nowrap;
}
.field-label.required::before {
  content: '*';
  color: #ef4444;
  margin-right: 3px;
}
.field-label-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.field-helper-text {
  font-size: 12px;
  color: #64748b;
  line-height: 1.4;
}
.field-switch-wrap {
  display: flex;
  align-items: center;
  min-height: 32px;
}
.asset-jump-link {
  font-size: 12px;
  font-weight: 500;
  color: var(--el-color-primary);
  text-decoration: none;
  white-space: nowrap;
}
.asset-jump-link:hover {
  text-decoration: underline;
}
.inline-text-action {
  background: transparent;
  border: none;
  padding: 0;
  font-family: inherit;
  font-size: 12px;
  font-weight: 500;
  color: #475569;
  cursor: pointer;
  white-space: nowrap;
}
.inline-text-action:hover:not(:disabled) {
  color: var(--el-color-primary);
  text-decoration: underline;
}
.inline-text-action:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}
.asset-option-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  width: 100%;
}
.asset-option-main {
  display: inline-flex;
  align-items: center;
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.asset-option-sub {
  font-size: 11.5px;
  color: #94a3b8;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 240px;
}
.select-empty-guide {
  padding: 12px 10px;
  text-align: center;
  font-size: 12.5px;
  color: #64748b;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
}
.empty-asset-hint {
  font-size: 12px;
  color: #b45309;
  background: #fffbeb;
  border: 1px solid #fde68a;
  border-radius: 6px;
  padding: 6px 10px;
  line-height: 1.4;
}
.compat-warning-inline {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  padding: 6px 9px;
  border-radius: 6px;
  background: #fffbeb;
  border: 1px solid #fcd34d;
  font-size: 12px;
  color: #92400e;
}
.compat-warning-text {
  flex: 1;
  min-width: 160px;
  line-height: 1.4;
}

.section-banner {
  display: flex; justify-content: space-between; align-items: center; gap: 12px;
  padding: 10px 14px; margin-bottom: 14px; border-radius: 8px;
  background: rgba(99, 102, 241, 0.06); border: 1px solid rgba(99, 102, 241, 0.18);
}
.empty-nodes {
  text-align: center; color: #64748b; padding: 28px 16px;
  border: 1px dashed #cbd5e1; border-radius: 8px; font-size: 13px;
}
.node-list { display: flex; flex-direction: column; gap: 14px; max-height: 54vh; overflow-y: auto; padding-right: 4px; }
.node-card {
  border: 1px solid #e2e8f0; border-radius: 10px; padding: 14px;
  background: #ffffff;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
}
.node-card-head {
  display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap;
  padding-bottom: 10px;
  border-bottom: 1px solid #f1f5f9;
}
.node-title-left { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.node-ops { display: flex; align-items: center; gap: 4px; }

/* 二选一运行方式切换条 */
.node-mode-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  margin-top: 12px;
  padding: 8px 12px;
  border-radius: 8px;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
}
.node-mode-left {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.node-mode-label {
  font-size: 12.5px;
  font-weight: 700;
  color: #1e293b;
  white-space: nowrap;
}
.node-mode-desc {
  font-size: 12px;
  color: #64748b;
}
.node-inline-alert {
  margin-top: 10px;
}
.node-core-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px 16px;
  margin-top: 12px;
}

/* 已登记代码仓紧凑只读摘要卡片 */
.repo-summary-card {
  margin-top: 10px;
  padding: 10px 12px;
  border-radius: 8px;
  background: #f0f9ff;
  border: 1px solid #bae6fd;
}
.repo-summary-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
.repo-summary-title {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 13px;
  color: #0f172a;
}
.repo-summary-hint {
  font-size: 11.5px;
  color: #0369a1;
}
.repo-meta-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 6px 16px;
}
.repo-meta-wide {
  grid-column: 1 / -1;
}
.repo-meta-item {
  display: flex;
  align-items: baseline;
  gap: 6px;
  min-width: 0;
  font-size: 12px;
}
.repo-meta-key {
  color: #64748b;
  white-space: nowrap;
  flex-shrink: 0;
}
.repo-meta-val {
  color: #0f172a;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.commit-pill {
  margin-left: 4px;
  padding: 0 5px;
  border-radius: 4px;
  background: rgba(14, 165, 233, 0.14);
  color: #0369a1;
  font-size: 11px;
}
.default-repo-mini {
  font-size: 11.5px;
  color: #475569;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
  border-radius: 6px;
  padding: 5px 8px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 历史裸配代码仓只读兼容警告卡片 */
.legacy-code-card {
  margin-top: 10px;
  padding: 10px 12px;
  border-radius: 8px;
  background: #fffbeb;
  border: 1px solid #f59e0b;
}
.legacy-code-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.legacy-code-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12.5px;
  font-weight: 600;
  color: #92400e;
}
.legacy-code-desc {
  margin-top: 6px;
  font-size: 12px;
  color: #78350f;
  line-height: 1.45;
}
.legacy-kv-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}
.legacy-kv-chip {
  font-size: 11.5px;
  color: #78350f;
  background: rgba(254, 243, 199, 0.9);
  border: 1px solid #fcd34d;
  border-radius: 5px;
  padding: 2px 7px;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.legacy-kv-chip strong {
  margin-right: 4px;
  font-weight: 600;
}

/* 高级覆写折叠区 */
.node-advanced-box {
  margin-top: 12px;
  border: 1px solid #e2e8f0;
  border-radius: 8px;
  background: #f8fafc;
  overflow: hidden;
}
.node-advanced-toggle {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 12px;
  background: transparent;
  border: none;
  cursor: pointer;
  text-align: left;
  font-family: inherit;
}
.node-advanced-toggle:hover {
  background: rgba(99, 102, 241, 0.04);
}
.node-advanced-toggle-left {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  min-width: 0;
}
.adv-chevron {
  font-size: 12px;
  color: #64748b;
  transition: transform 0.16s ease;
}
.adv-chevron.open {
  transform: rotate(90deg);
}
.node-advanced-title {
  font-size: 12.5px;
  font-weight: 600;
  color: #334155;
  white-space: nowrap;
}
.adv-summary-chip {
  font-size: 11.5px;
  color: #475569;
  background: #ffffff;
  border: 1px solid #cbd5e1;
  border-radius: 4px;
  padding: 1px 6px;
  white-space: nowrap;
}
.adv-toggle-action {
  font-size: 12px;
  color: var(--el-color-primary);
  white-space: nowrap;
  flex-shrink: 0;
}
.node-advanced-body {
  padding: 12px;
  border-top: 1px solid #e2e8f0;
  background: #ffffff;
}
.node-adv-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px 14px;
}

.node-qc-box {
  margin-top: 12px; padding: 12px; border-radius: 8px;
  background: rgba(16, 185, 129, 0.06); border: 1px dashed rgba(16, 185, 129, 0.4);
}
.node-qc-title { font-size: 12.5px; font-weight: 600; color: #059669; margin-bottom: 10px; }
.node-qc-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px 12px;
}
.node-qc-flags-cell {
  grid-column: span 2;
}
.qc-switches-inline { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 14px; padding-top: 4px; }
.preset-tag-row { display: flex; flex-wrap: wrap; gap: 8px; }
.tag-check-msg { font-size: 12px; margin-top: 4px; }
.tag-check-msg.ok { color: #059669; }
.tag-check-msg.bad { color: #dc2626; }
.model-role-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
.role-card { border: 1px solid #e2e8f0; border-radius: 8px; padding: 12px 12px 2px; background: rgba(248, 250, 252, 0.7); }
.role-title { font-weight: 700; font-size: 13px; margin-bottom: 10px; color: var(--text-primary); }
.agent-tabs-header { float: right; margin-top: 2px; }

@media (max-width: 900px) {
  .tpl-meta-grid,
  .pipeline-global-grid,
  .node-core-grid,
  .node-adv-grid,
  .node-qc-grid,
  .harness-defaults-grid,
  .repo-meta-grid {
    grid-template-columns: 1fr;
  }
  .node-qc-flags-cell {
    grid-column: span 1;
  }
}
</style>

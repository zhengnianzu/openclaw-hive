<template>
  <div class="create-chain-page">
    <div :class="embedded ? 'create-chain-embedded' : 'create-chain-wrap'">
      <div v-if="!embedded" class="page-head">
        <el-page-header title="返回" @back="router.push('/dashboard')">
          <template #content>
            <div class="head-title-group">
              <span class="page-title-inline">新建链式任务</span>
              <el-tag size="small" type="info" effect="plain" style="white-space: nowrap">单题流式 · 多阶段编排</el-tag>
            </div>
          </template>
        </el-page-header>
        <div class="head-right">
          <el-button size="small" @click="router.push('/config-templates')">
            管理配置模板 ({{ configTemplates.length }})
          </el-button>
        </div>
      </div>

      <div class="glass-card form-card" v-loading="initializing">
        <!-- 顶部：配置模板（可选预填） -->
        <div class="template-prefill-box">
          <div class="template-prefill-head">
            <span class="template-prefill-title">配置模板（可选预填）</span>
            <div class="template-prefill-ops">
              <el-button size="small" text :loading="templatesLoading" @click="loadConfigTemplates(false)">
                <el-icon><Refresh /></el-icon>&nbsp;刷新
              </el-button>
              <el-button
                v-if="configTemplates.length === 0 && !templatesLoading"
                size="small"
                type="primary"
                plain
                :loading="seedingDefaultTpl"
                @click="initDefaultTemplate"
              >
                初始化默认模板
              </el-button>
              <el-button
                v-if="form.config_template_id"
                size="small"
                plain
                @click="reapplySelectedTemplate"
              >
                还原模板预填
              </el-button>
            </div>
          </div>
          <div class="template-prefill-row">
            <el-select
              v-model="form.config_template_id"
              placeholder="可选：选择配置模板一键预填全量参数（不选也可直接手填提交）"
              clearable
              filterable
              style="flex: 1"
              :loading="templatesLoading"
              @change="onTemplateSelect"
              @clear="onTemplateClear"
            >
              <el-option
                v-for="tpl in configTemplates"
                :key="tpl.id"
                :label="formatTemplateOptionLabel(tpl)"
                :value="tpl.id"
              />
            </el-select>
          </div>
          <div v-if="selectedTemplateSummary" class="template-prefill-meta">
            <el-tag size="small" type="primary" effect="plain">
              已由模板 #{{ selectedTemplateSummary.id }} · {{ selectedTemplateSummary.name }} 预填
            </el-tag>
            <span class="prefill-hint">
              {{ selectedTemplateSummary.stages.length }} 阶段 · 可在下方任意 Tab 继续修改覆盖参数，清空模板则纯手填提交
            </span>
          </div>
          <div v-else class="template-prefill-meta">
            <span class="prefill-hint">
              当前未绑定模板，将按下方各 Tab 填写的完整参数直接创建链式任务。
            </span>
          </div>
        </div>

        <el-form :model="form" label-width="160px" class="main-form">
          <el-form-item label="任务名称" required>
            <el-input v-model="form.name" placeholder="例如：261223_web_skill_chain_test" />
          </el-form-item>

          <el-form-item label="任务标识(sandbox-id)">
            <el-input v-model="form.task_name" placeholder="用于沙箱标识与追溯，例如：zx2612231630" />
          </el-form-item>

          <el-form-item label="Harness 类型">
            <el-select v-model="form.harness_type" @change="onHarnessChange" style="width: 240px">
              <el-option
                v-for="t in harnessTypeOptions"
                :key="t.value"
                :label="t.label"
                :value="t.value"
              />
            </el-select>
          </el-form-item>

          <el-form-item label="配置方案">
            <el-select
              v-model="form.harness_config_id"
              style="width: 260px"
              clearable
              placeholder="可选：选择 Harness 配置方案"
              @change="onSchemeChange"
            >
              <el-option
                v-for="hc in harnessConfigList"
                :key="hc.id"
                :label="hc.name + (hc.is_default ? ' (默认)' : '')"
                :value="hc.id"
              />
            </el-select>
          </el-form-item>

          <el-form-item label="配置版本">
            <el-select
              v-model="form.harness_config_version_id"
              style="width: 260px"
              clearable
              :placeholder="versionList.length ? '选择已发布版本' : '该方案暂无已发布版本'"
              :loading="versionsLoading"
            >
              <el-option
                v-for="v in versionList"
                :key="v.id"
                :label="`v${v.version}${v.published_at ? ' · ' + formatShortTime(v.published_at) + ' 发布' : ''}`"
                :value="v.id"
              />
            </el-select>
          </el-form-item>

          <el-form-item label="并发数">
            <el-input-number v-model="form.concurrent_num" :min="1" :max="10000" />
            <span class="field-inline-hint">单阶段默认同步此并发，多阶段可在「链式编排配置」分别覆盖</span>
          </el-form-item>

          <el-form-item label="备注">
            <el-input v-model="form.description" placeholder="可选：说明本次实验目的、数据集来源或备注" />
          </el-form-item>

          <el-form-item label="提交后行为">
            <el-checkbox v-model="form.auto_start">创建后立即启动</el-checkbox>
          </el-form-item>

          <el-tabs v-model="activeTab" style="margin-top: 8px">
            <!-- ==================== Tab 1: OBS配置 ==================== -->
            <el-tab-pane label="OBS配置" name="obs">
              <div class="reg-load-bar">
                <span class="reg-load-hint">可手工填写 OBS 目录、点右侧文件夹浏览，或从已有数据集一次性带入</span>
                <el-button type="primary" plain size="small" @click="openRegDialog">
                  <el-icon><FolderOpened /></el-icon>&nbsp;从数据集加载
                </el-button>
              </div>

              <el-form-item label="用例来源">
                <el-radio-group v-model="form.case_input_mode" size="small">
                  <el-radio-button value="obs">OBS 目录扫描</el-radio-button>
                  <el-radio-button value="text">JSON / JSONL / Case ID</el-radio-button>
                  <el-radio-button value="form">逐条录入</el-radio-button>
                  <el-radio-button value="dataset">数据集数量生成</el-radio-button>
                </el-radio-group>
              </el-form-item>

              <template v-if="form.case_input_mode === 'obs'">
                <el-form-item label="技能目录">
                  <el-input v-model="form.skills_obs" placeholder="obs://<bucket>/skills/..." clearable>
                    <template #append>
                      <el-button title="浏览 OBS 目录" @click="openObsBrowser('skills_obs')">
                        <el-icon><FolderOpened /></el-icon>
                      </el-button>
                    </template>
                  </el-input>
                </el-form-item>

                <el-form-item label="默认技能">
                  <el-input v-model="form.default_skills" placeholder="find-skills,skill-scope（逗号分隔，留空使用模板默认值）" />
                </el-form-item>

                <el-form-item label="Agent 目录">
                  <el-input v-model="form.agents_obs" placeholder="obs://<bucket>/task_data/.../agents" clearable>
                    <template #append>
                      <el-button title="浏览 OBS 目录" @click="openObsBrowser('agents_obs')">
                        <el-icon><FolderOpened /></el-icon>
                      </el-button>
                    </template>
                  </el-input>
                </el-form-item>

                <el-form-item label="用户Config目录" required>
                  <el-input v-model="form.task_configs_obs" placeholder="obs://<bucket>/task_data/.../task_configs/" clearable>
                    <template #append>
                      <el-button title="浏览 OBS 目录" @click="openObsBrowser('task_configs_obs')">
                        <el-icon><FolderOpened /></el-icon>
                      </el-button>
                    </template>
                  </el-input>
                </el-form-item>

                <el-form-item label="用户Profile/环境目录">
                  <el-input v-model="form.environments_obs" placeholder="可选（留空自动探测 task_configs 同级 environments/）" clearable>
                    <template #append>
                      <el-button title="浏览 OBS 目录" @click="openObsBrowser('environments_obs')">
                        <el-icon><FolderOpened /></el-icon>
                      </el-button>
                    </template>
                  </el-input>
                </el-form-item>

                <el-form-item label="轨迹/产物保存路径">
                  <el-input
                    v-model="form.obs_root"
                    :placeholder="optionsData.default_obs_prefix || '留空自动生成：obs://<bucket>/chains/<batch_id>'"
                    clearable
                  >
                    <template #append>
                      <el-button title="浏览 OBS 目录" @click="openObsBrowser('obs_root')">
                        <el-icon><FolderOpened /></el-icon>
                      </el-button>
                    </template>
                  </el-input>
                </el-form-item>

                <el-form-item label="OBS 扫描预检">
                  <div class="obs-preview-bar">
                    <el-button
                      type="primary"
                      plain
                      size="small"
                      :loading="obsPreview.loading"
                      @click="runObsCasesPreview"
                    >
                      预检路径 / 预览题量与样例
                    </el-button>
                    <span class="field-inline-hint">
                      支持全量扫描（上限 {{ maxChainCases.toLocaleString() }} 题）；可在「高级配置」设置起始索引与任务总数抽样
                    </span>
                  </div>
                  <el-alert
                    v-if="obsPreview.error"
                    type="error"
                    :closable="false"
                    show-icon
                    :title="obsPreview.error"
                    style="margin-top: 10px"
                  />
                  <div v-if="obsPreview.result" class="obs-preview-box">
                    <div class="obs-preview-tags">
                      <el-tag type="success" size="small">
                        扫描总题数：{{ obsPreview.result.total_cases.toLocaleString() }}
                      </el-tag>
                      <el-tag :type="obsPreview.result.within_limit ? 'primary' : 'danger'" size="small">
                        本次提交：{{ obsPreview.result.effective_cases.toLocaleString() }} 题
                      </el-tag>
                      <el-tag
                        v-if="(obsPreview.result.auto_discovered_obs_fields || []).length"
                        type="info"
                        size="small"
                        effect="plain"
                      >
                        已自动发现同级目录：{{ obsPreview.result.auto_discovered_obs_fields.map(k => k.replace(/_obs$/, '')).join(' / ') }}
                      </el-tag>
                    </div>
                    <el-table :data="obsPreview.result.sample_cases || []" size="small" border style="margin-top: 8px">
                      <el-table-column prop="case_id" label="Case ID（样例）" min-width="150" />
                      <el-table-column prop="relative_path" label="相对文件路径" min-width="180" />
                      <el-table-column prop="size" label="大小" width="80" align="right" />
                    </el-table>
                  </div>
                </el-form-item>
              </template>

              <template v-else-if="form.case_input_mode === 'text'">
                <el-form-item label="用例文本" required>
                  <div style="width: 100%">
                    <el-input
                      v-model="form.cases_text"
                      type="textarea"
                      :rows="6"
                      placeholder='支持 JSON 数组、每行一条 JSONL（含 case_id / prompt / task_config_path），或每行一个 case_id'
                    />
                    <div class="case-parse-hint">
                      <span v-if="parsedCasesPreview.error" class="text-danger">{{ parsedCasesPreview.error }}</span>
                      <span v-else class="text-ok">已解析 {{ parsedCasesPreview.cases.length }} 条有效单题</span>
                    </div>
                  </div>
                </el-form-item>
                <el-form-item label="轨迹/产物保存路径">
                  <el-input v-model="form.obs_root" placeholder="留空自动生成：obs://<bucket>/chains/<batch_id>" clearable>
                    <template #append>
                      <el-button title="浏览 OBS 目录" @click="openObsBrowser('obs_root')">
                        <el-icon><FolderOpened /></el-icon>
                      </el-button>
                    </template>
                  </el-input>
                </el-form-item>
              </template>

              <template v-else-if="form.case_input_mode === 'form'">
                <el-form-item label="逐条单题" required>
                  <div style="width: 100%">
                    <div v-for="(row, ridx) in form.cases_rows" :key="ridx" class="case-form-row">
                      <el-input v-model="row.case_id" size="small" placeholder="case_id (如 case-001)" style="width: 150px" />
                      <el-input v-model="row.prompt" size="small" placeholder="prompt / 任务描述" style="flex: 1" />
                      <el-input v-model="row.task_config_path" size="small" placeholder="task_config_path (可选)" style="width: 170px" />
                      <el-button
                        size="small"
                        type="danger"
                        text
                        :disabled="form.cases_rows.length <= 1"
                        @click="form.cases_rows.splice(ridx, 1)"
                      >
                        移除
                      </el-button>
                    </div>
                    <el-button size="small" style="margin-top: 8px" @click="addCaseFormRow">
                      <el-icon><Plus /></el-icon> 添加单题
                    </el-button>
                  </div>
                </el-form-item>
              </template>

              <template v-else>
                <el-form-item label="关联数据集登记">
                  <el-select v-model="form.registration_id" clearable filterable placeholder="可选：选择已登记数据集" style="width: 100%">
                    <el-option
                      v-for="r in optionsData.registrations"
                      :key="r.id"
                      :label="`#${r.id} ${r.name} (${r.sample_count} 题)`"
                      :value="r.id"
                    />
                  </el-select>
                </el-form-item>
                <el-form-item label="生成用例数" required>
                  <el-input-number v-model="form.case_count" :min="1" :max="maxChainCases" />
                </el-form-item>
              </template>
            </el-tab-pane>

            <!-- ==================== Tab 2: Harness配置 ==================== -->
            <el-tab-pane label="Harness配置" name="model">
              <el-form-item label="模型 Base URL">
                <el-autocomplete
                  v-model="form.model_base_url"
                  :fetch-suggestions="queryBaseUrls"
                  :placeholder="['opencode','pi','codex','grok','taichu'].includes(form.harness_type) ? '选择或输入，例如：http://llm-proxy.example.internal:8084（自动补 /v1）' : '选择或输入，例如：http://llm-proxy.example.internal:8084'"
                  style="width: 100%"
                  clearable
                  :trigger-on-focus="true"
                  fit-input-width
                >
                  <template #default="{ item }">
                    <span>{{ item.value }}</span>
                    <span style="float: right; color: #999; font-size: 12px">
                      {{ item.proxy_name || '未登记' }}{{ item.used ? ` · ${item.used} 次` : '' }}
                    </span>
                  </template>
                </el-autocomplete>
              </el-form-item>

              <el-form-item label="Invite Code">
                <el-input
                  v-model="form.invite_code"
                  placeholder="例如：pangu / self_host（运行时通过 key_gen.yaml 动态申领 Key，不落盘明文密钥）"
                  clearable
                />
                <div class="field-sub-hint">
                  链式编排严格禁止明文 <code>sk-</code> 密钥入库；填写 Invite Code 或下方 <code>secret_ref</code>，运行时自动注入。
                </div>
              </el-form-item>

              <el-form-item label="凭据引用 (secret_ref)">
                <el-input
                  v-model="form.model_secret_ref"
                  placeholder="可选，例如：env:DEEPSEEK_API_KEY（优先级高于动态申领）"
                  clearable
                />
              </el-form-item>

              <el-form-item
                v-if="['openclaw','openclaw-tui','opencode','pi','dsh','lego','hermes','grok','claude-code','jiuwenswarm-dev','jiuwenswarm-xiaoyi'].includes(form.harness_type)"
                label="API 类型"
              >
                <el-select v-model="form.model_api_type" placeholder="留空使用模板/Harness 默认值" clearable style="width: 100%">
                  <el-option label="Anthropic Messages" value="anthropic-messages" />
                  <el-option label="OpenAI Completions" value="openai-completions" />
                </el-select>
              </el-form-item>

              <el-form-item v-if="form.harness_type === 'openjiuwen'" label="Provider">
                <el-select v-model="form.model_api_type" placeholder="留空使用模板默认值 (Anthropic)" clearable style="width: 100%">
                  <el-option label="Anthropic" value="Anthropic" />
                  <el-option label="OpenAI" value="OpenAI" />
                </el-select>
              </el-form-item>

              <el-form-item label="模型 ID">
                <div style="display: flex; gap: 8px; width: 100%">
                  <el-input
                    v-model="form.model_id"
                    style="flex: 1"
                    placeholder="例如：deepseek-v4.1-flash-1214 或 claude-opus-4-7-thinking"
                  >
                    <template v-if="['openclaw','openclaw-tui'].includes(form.harness_type)" #prepend>local/</template>
                  </el-input>
                  <el-button :loading="validatingSlot['']" @click="openValidatePrompt('')">验证模型</el-button>
                </div>
                <div class="field-sub-hint">
                  实打一次最小请求验证 Base URL / 模型 ID 连通性（验证用临时 Key 仅在浏览器内存中使用，绝不随任务提交）。
                </div>
                <ValidateModelResult :result="validateResults['']" />
              </el-form-item>
            </el-tab-pane>

            <!-- ==================== Tab 3: 用户模拟配置 ==================== -->
            <el-tab-pane label="用户模拟配置" name="proxy">
              <div class="agent-tabs-header">
                <el-button size="small" text type="primary" @click="addAgent">
                  <el-icon><Plus /></el-icon>&nbsp;添加角色
                </el-button>
              </div>
              <el-tabs v-model="activeAgentTab" type="card" @tab-remove="removeAgentTab">
                <el-tab-pane
                  v-for="(ag, idx) in form.agents"
                  :key="idx"
                  :label="ag.name || '未命名'"
                  :name="String(idx)"
                  :closable="idx !== 0"
                >
                  <el-form-item label="Agent 名称">
                    <el-input v-model="ag.name" placeholder="例如：user_simulator / evaluator / qc_judge" />
                  </el-form-item>

                  <el-form-item label="链式模型槽角色">
                    <el-select v-model="ag.role" style="width: 240px">
                      <el-option
                        v-for="r in CHAIN_AGENT_ROLE_OPTIONS"
                        :key="r.value"
                        :label="r.label"
                        :value="r.value"
                      />
                    </el-select>
                  </el-form-item>

                  <el-form-item label="模型 Base URL">
                    <el-autocomplete
                      v-model="ag.base_url"
                      :fetch-suggestions="queryAgentBaseUrls"
                      placeholder="选择或输入，例如：http://llm-proxy.example.internal:8084/v1（需带 /v1）"
                      style="width: 100%"
                      clearable
                      :trigger-on-focus="true"
                      fit-input-width
                    >
                      <template #default="{ item }">
                        <span>{{ item.value }}</span>
                        <span style="float: right; color: #999; font-size: 12px">
                          {{ item.proxy_name || '未登记' }}{{ item.used ? ` · ${item.used} 次` : '' }}
                        </span>
                      </template>
                    </el-autocomplete>
                  </el-form-item>

                  <el-form-item label="Invite Code">
                    <el-input v-model="ag.invite_code" placeholder="可选：运行时动态申领 Key" clearable />
                  </el-form-item>

                  <el-form-item label="凭据引用 (secret_ref)">
                    <el-input v-model="ag.secret_ref" placeholder="可选，例如：env:SIMULATOR_API_KEY" clearable />
                  </el-form-item>

                  <el-form-item label="Provider">
                    <el-input v-model="ag.provider" placeholder="例如：local-evaluator（可选）" />
                  </el-form-item>

                  <el-form-item label="API 类型">
                    <el-select v-model="ag.api" placeholder="可选" clearable style="width: 100%">
                      <el-option label="OpenAI Completions" value="openai-completions" />
                      <el-option label="Anthropic Messages" value="anthropic-messages" />
                    </el-select>
                  </el-form-item>

                  <el-form-item label="模型 ID">
                    <div style="display: flex; gap: 8px; width: 100%">
                      <el-input v-model="ag.model" style="flex: 1" placeholder="例如：gemini-3-flash-preview" />
                      <el-button :loading="validatingSlot[idx]" @click="openValidatePrompt(idx)">验证模型</el-button>
                    </div>
                    <ValidateModelResult :result="validateResults[idx]" />
                  </el-form-item>
                </el-tab-pane>
              </el-tabs>
            </el-tab-pane>

            <!-- ==================== Tab 4: 高级配置 ==================== -->
            <el-tab-pane label="高级配置" name="advanced">
              <el-form-item label="起始索引">
                <el-input-number v-model="form.start_index" :min="0" />
              </el-form-item>

              <el-form-item label="任务总数">
                <el-input-number v-model="form.total_num" :min="0" :max="maxChainCases" />
                <span class="field-inline-hint">0 表示不限制（全量扫描提交）</span>
              </el-form-item>

              <el-form-item label="沙箱存活时间（秒）">
                <el-input-number v-model="form.max_ttl_second" :min="1800" :max="36000" :step="600" />
                <div class="field-sub-hint">
                  沙箱 max_ttl_second，范围 1800 ~ 36000 秒（最长 10 小时）；单阶段执行超时自动派生为 {{ Math.max(60, (form.max_ttl_second || 36000) - 600) }} 秒
                </div>
              </el-form-item>

              <el-form-item label="沙箱配置">
                <el-select v-model="form.sandbox_config_id" placeholder="选择沙箱运行环境" style="width: 100%">
                  <el-option label="默认（不替换，用模板原样）" :value="0" />
                  <el-option
                    v-for="sb in sandboxList"
                    :key="sb.id"
                    :label="`${sb.name}${sb.is_default ? ' (默认)' : ''}`"
                    :value="sb.id"
                  >
                    <span>
                      {{ sb.name }}
                      <el-tag v-if="sb.is_default" size="small" type="info" style="margin-left: 6px">默认</el-tag>
                    </span>
                    <span style="float: right; color: #999; font-size: 12px">
                      {{ sb.sandbox_type === 'windows' ? 'Windows' : 'Linux' }} · {{ cores(sb.cpu_request) }}/{{ cores(sb.cpu_limit) }} 核
                      <template v-if="sb.sandbox_namespace"> · {{ sb.sandbox_namespace }}</template>
                    </span>
                  </el-option>
                </el-select>
              </el-form-item>

              <el-form-item label="镜像名称">
                <el-select
                  v-model="form.image_name"
                  filterable
                  allow-create
                  default-first-option
                  placeholder="选择或输入镜像地址"
                  style="width: 100%"
                  clearable
                >
                  <el-option
                    v-for="img in imageOptions"
                    :key="img.id"
                    :label="img.name"
                    :value="img.address"
                    :style="img.remark ? 'height:auto;line-height:1.5;padding-top:6px;padding-bottom:6px' : ''"
                  >
                    <div>
                      <el-tag v-if="img.address === defaultImageAddress" size="small" type="success" effect="light" style="margin-right: 6px">推荐</el-tag>
                      <span>{{ img.name }}</span>
                      <span style="float: right; color: #999; font-size: 12px">
                        {{ img.address.length > 40 ? '...' + img.address.slice(-40) : img.address }}
                      </span>
                    </div>
                    <div v-if="img.remark" style="color: #999; font-size: 12px; line-height: 1.3; white-space: normal">{{ img.remark }}</div>
                  </el-option>
                </el-select>
                <el-alert
                  v-if="legoImageHint"
                  :type="legoImageHint.level"
                  :title="legoImageHint.message"
                  :closable="false"
                  show-icon
                  style="margin-top: 8px"
                />
              </el-form-item>

              <el-form-item label="Key 追加沙箱后缀">
                <el-switch v-model="form.suffix_api_keys" active-text="开启" inactive-text="关闭" />
                <div class="field-sub-hint">
                  仅自部署模型（网关按 user_id 计费）需要追加 <code>_&lt;沙箱标识&gt;</code>；第三方模型请关闭。
                </div>
              </el-form-item>

              <el-form-item label="启动本地代理">
                <el-switch v-model="form.proxy_enable" active-text="开启" inactive-text="关闭" />
              </el-form-item>

              <el-form-item label="代码仓">
                <el-select v-model="form.code_repo_id" placeholder="选择代码仓（可选）" style="width: 100%" clearable>
                  <el-option
                    v-for="repo in codeRepoOptions"
                    :key="repo.id"
                    :label="`${repo.name} / ${repo.version}`"
                    :value="repo.id"
                  >
                    <span>
                      <el-tag v-if="repo.id === defaultRepoId" size="small" type="success" effect="light" style="margin-right: 6px">默认</el-tag>
                      {{ repo.name }} / {{ repo.version }}
                    </span>
                    <span style="float: right; color: #999; font-size: 12px">
                      {{ (repo.obs_path || repo.repo_url || '').slice(-40) }}
                    </span>
                  </el-option>
                </el-select>
              </el-form-item>

              <el-form-item label="任务队列">
                <div style="display: flex; gap: 8px; width: 100%">
                  <el-select
                    v-model="form.queue_id"
                    placeholder="选择队列（不选则直接按阶段并发执行）"
                    style="flex: 1"
                    clearable
                  >
                    <el-option v-for="queue in queueList" :key="queue.id" :label="formatQueueConcurrencyLabel(queue)" :value="queue.id">
                      <span>{{ queue.name || queue.id }}</span>
                      <span style="float: right; color: #999; font-size: 12px">
                        <template v-if="queue.max_concurrency">
                          并发 {{ queue.active_concurrency || 0 }}/{{ queue.max_concurrency }}
                        </template>
                        <template v-else>
                          并发不限 · 实例 {{ queue.active_tasks || 0 }}/{{ queue.max_concurrent || 1 }}
                        </template>
                      </span>
                    </el-option>
                  </el-select>
                  <el-button type="primary" @click="queuePickerVisible = true">新建队列</el-button>
                </div>
                <el-alert
                  v-if="selectedQueueConcurrencyWarning"
                  type="warning"
                  :closable="false"
                  show-icon
                  :title="selectedQueueConcurrencyWarning"
                  style="margin-top: 8px"
                />
              </el-form-item>

              <el-divider content-position="left">链式运行引擎参数</el-divider>

              <el-form-item label="执行引擎">
                <el-select v-model="form.runner_mode" style="width: 280px">
                  <el-option label="auto（自动选择后端）" value="auto" />
                  <el-option label="hive_sandbox（HIVE 集群沙箱）" value="hive_sandbox" />
                  <el-option label="local_sandbox（本地隔离沙箱）" value="local_sandbox" />
                </el-select>
              </el-form-item>

              <el-form-item label="业务专项">
                <el-select v-model="form.specialty" style="width: 280px">
                  <el-option v-for="sp in SPECIALTY_OPTIONS" :key="sp.value" :label="sp.label" :value="sp.value" />
                </el-select>
              </el-form-item>

              <el-form-item label="生产驱动">
                <el-select v-model="form.produce_driver" style="width: 280px">
                  <el-option v-for="d in PRODUCE_DRIVER_OPTIONS" :key="d.value" :label="d.label" :value="d.value" />
                </el-select>
              </el-form-item>

              <el-form-item label="OBS 上传策略">
                <el-select v-model="form.obs_upload" style="width: 280px">
                  <el-option v-for="u in OBS_UPLOAD_MODE_OPTIONS" :key="u.value" :label="u.label" :value="u.value" />
                </el-select>
              </el-form-item>
            </el-tab-pane>

            <!-- ==================== Tab 5: 链式编排配置 ==================== -->
            <el-tab-pane :label="`链式编排配置 (${form.stages.length}阶段)`" name="chain">
              <div class="chain-preset-bar">
                <div class="chain-preset-left">
                  <span class="chain-preset-label">快速阶段预设：</span>
                  <el-button size="small" plain @click="applyStagePreset('single_produce_verify')">单阶段 生产+质检</el-button>
                  <el-button size="small" plain @click="applyStagePreset('two_stage_default')">两阶段 生产+复检</el-button>
                  <el-button size="small" plain @click="applyStagePreset('three_stage_frontend')">三阶段 前端链</el-button>
                </div>
                <el-button size="small" type="primary" plain @click="addStage">
                  <el-icon><Plus /></el-icon>&nbsp;添加阶段
                </el-button>
              </div>

              <div v-for="(st, sidx) in form.stages" :key="sidx" class="stage-editor-card">
                <div class="stage-editor-head">
                  <div class="stage-editor-title">
                    <span class="stage-badge">Stage {{ sidx + 1 }}</span>
                    <strong>{{ st.name || st.node_id }}</strong>
                    <el-tag size="small" :type="EXECUTION_MODE_META[st.execution_mode]?.tagType || 'info'" effect="plain">
                      {{ EXECUTION_MODE_META[st.execution_mode]?.short || st.execution_mode }}
                    </el-tag>
                  </div>
                  <div class="stage-editor-ops">
                    <el-button size="small" text :disabled="sidx === 0" @click="moveStageItem(sidx, -1)">上移</el-button>
                    <el-button size="small" text :disabled="sidx === form.stages.length - 1" @click="moveStageItem(sidx, 1)">下移</el-button>
                    <el-button size="small" text type="danger" :disabled="form.stages.length <= 1" @click="removeStage(sidx)">删除</el-button>
                  </div>
                </div>

                <el-row :gutter="12">
                  <el-col :span="8">
                    <div class="mini-field">
                      <label>节点 ID (node_id)</label>
                      <el-input v-model="st.node_id" size="small" placeholder="stage-1" />
                    </div>
                  </el-col>
                  <el-col :span="8">
                    <div class="mini-field">
                      <label>阶段名称</label>
                      <el-input v-model="st.name" size="small" placeholder="阶段 1" />
                    </div>
                  </el-col>
                  <el-col :span="8">
                    <div class="mini-field">
                      <label>执行模式</label>
                      <el-select v-model="st.execution_mode" size="small" style="width: 100%" @change="onStageModeChange(st)">
                        <el-option label="生产 + 原沙箱质检" value="produce_and_verify" />
                        <el-option label="纯生产（无质检）" value="produce_only" />
                        <el-option label="独立沙箱 Verifier" value="verify_only" />
                      </el-select>
                    </div>
                  </el-col>
                </el-row>

                <el-row v-if="form.stages.length > 1" :gutter="12" style="margin-top: 8px">
                  <el-col :span="6">
                    <div class="mini-field">
                      <label>阶段 Harness</label>
                      <el-select v-model="st.harness_type" size="small" style="width: 100%">
                        <el-option v-for="t in harnessTypeOptions" :key="t.value" :label="t.label" :value="t.value" />
                      </el-select>
                    </div>
                  </el-col>
                  <el-col :span="5">
                    <div class="mini-field">
                      <label>阶段并发</label>
                      <el-input-number v-model="st.max_concurrency" size="small" :min="1" :max="10000" controls-position="right" style="width: 100%" />
                    </div>
                  </el-col>
                  <el-col :span="6">
                    <div class="mini-field">
                      <label>阶段队列（留空沿用全局）</label>
                      <el-select v-model="st.queue_id" size="small" clearable placeholder="沿用高级配置" style="width: 100%">
                        <el-option v-for="q in queueList" :key="q.id" :label="formatQueueConcurrencyLabel(q)" :value="q.id" />
                      </el-select>
                    </div>
                  </el-col>
                  <el-col :span="7">
                    <div class="mini-field">
                      <label>阶段镜像（留空沿用全局）</label>
                      <el-input v-model="st.image_name" size="small" placeholder="留空沿用高级配置镜像" clearable />
                    </div>
                  </el-col>
                </el-row>

                <div v-if="st.execution_mode !== 'produce_only'" class="verifier-panel">
                  <div class="verifier-panel-title">内联质检 / Verifier 门禁</div>
                  <el-row :gutter="12">
                    <el-col :span="14">
                      <div class="mini-field">
                        <label>质检脚本引用 (verifier_script_ref)</label>
                        <el-select
                          v-model="st.verifier_config.verifier_script_ref"
                          size="small"
                          filterable
                          allow-create
                          clearable
                          placeholder="例如：dsh_scripts@20261112/rule_filter_v4_dsh_general.py"
                          style="width: 100%"
                        >
                          <el-option
                            v-for="refOpt in qcScriptRefOptions"
                            :key="refOpt.value"
                            :label="refOpt.label"
                            :value="refOpt.value"
                          />
                        </el-select>
                      </div>
                    </el-col>
                    <el-col :span="5">
                      <div class="mini-field">
                        <label>最小轮次</label>
                        <el-input-number v-model="st.verifier_config.min_turns" size="small" :min="1" :max="100" controls-position="right" style="width: 100%" />
                      </div>
                    </el-col>
                    <el-col :span="5">
                      <div class="mini-field">
                        <label>质检并发</label>
                        <el-input-number v-model="st.verifier_config.workers" size="small" :min="1" :max="64" controls-position="right" style="width: 100%" />
                      </div>
                    </el-col>
                  </el-row>
                  <div class="verifier-toggles">
                    <el-checkbox v-model="st.verifier_config.enable_rules">规则质检</el-checkbox>
                    <el-checkbox v-model="st.verifier_config.enable_model_qc">模型质检</el-checkbox>
                    <el-checkbox v-model="st.verifier_config.enable_step_mask">Step Mask</el-checkbox>
                    <el-checkbox v-model="st.verifier_config.enable_format_filter">格式过滤</el-checkbox>
                    <el-checkbox v-model="st.verifier_config.frontend">前端渲染</el-checkbox>
                  </div>
                </div>

                <el-collapse class="stage-git-collapse">
                  <el-collapse-item title="双 Git 代码源与 release-tag 准入（可选）" name="git">
                    <el-row :gutter="12">
                      <el-col :span="12">
                        <div class="git-box-title">批跑代码源 (batch_code_source)</div>
                        <el-input v-model="st.batch_code_source.repo_url" size="small" placeholder="Git repo_url（可选）" style="margin-bottom: 6px" />
                        <div style="display: flex; gap: 6px">
                          <el-input v-model="st.batch_code_source.tag" size="small" placeholder="release-tag" />
                          <el-input v-model="st.batch_code_source.subdir" size="small" placeholder="subdir" />
                          <el-button size="small" @click="validateStageGitTag(st.batch_code_source, st.code_repo_id)">校验</el-button>
                        </div>
                      </el-col>
                      <el-col :span="12">
                        <div class="git-box-title">质检代码源 (verifier_code_source)</div>
                        <el-input v-model="st.verifier_code_source.repo_url" size="small" placeholder="Git repo_url（可选）" style="margin-bottom: 6px" />
                        <div style="display: flex; gap: 6px">
                          <el-input v-model="st.verifier_code_source.tag" size="small" placeholder="release-tag" />
                          <el-input v-model="st.verifier_code_source.subdir" size="small" placeholder="subdir" />
                          <el-button size="small" @click="validateStageGitTag(st.verifier_code_source, null)">校验</el-button>
                        </div>
                      </el-col>
                    </el-row>
                  </el-collapse-item>
                </el-collapse>
              </div>

              <!-- 最终归档配置 -->
              <el-divider content-position="left">最终归档策略 (uuid_map)</el-divider>

              <el-form-item label="开启自动归档">
                <el-switch v-model="form.archive_config.enabled" active-text="开启" inactive-text="关闭" />
              </el-form-item>

              <el-form-item label="归档模式">
                <el-select v-model="form.archive_config.mode" style="width: 340px">
                  <el-option v-for="m in ARCHIVE_MODE_OPTIONS" :key="m.value" :label="m.label" :value="m.value" />
                </el-select>
              </el-form-item>

              <el-form-item label="归档目标 OBS 路径">
                <el-input
                  v-model="form.archive_config.target_obs_path"
                  :placeholder="archiveTargetPlaceholder"
                  clearable
                >
                  <template #append>
                    <el-button title="浏览 OBS 目录" @click="openObsBrowser('archive_target_obs_path')">
                      <el-icon><FolderOpened /></el-icon>
                    </el-button>
                  </template>
                </el-input>
                <div v-if="archiveTargetError" class="text-danger" style="font-size: 12px; margin-top: 4px">
                  {{ archiveTargetError }}
                </div>
                <div v-else-if="optionsData.allowed_archive_prefixes.length" class="field-sub-hint">
                  白名单前缀：{{ optionsData.allowed_archive_prefixes.join(' 、 ') }}
                </div>
              </el-form-item>

              <el-form-item label="微批归档大小">
                <el-input-number v-model="form.archive_config.micro_batch_size" :min="1" :max="5000" />
                <el-checkbox v-model="form.archive_config.allow_override_at_archive" style="margin-left: 16px">
                  允许归档期覆盖目标路径
                </el-checkbox>
                <el-checkbox v-model="form.archive_config.upload_to_obs" style="margin-left: 12px">
                  同步上传 OBS
                </el-checkbox>
              </el-form-item>
            </el-tab-pane>
          </el-tabs>

          <el-form-item style="margin-top: 24px">
            <el-button type="primary" :loading="creating" @click="handleCreate">
              {{ form.auto_start ? '创建并立即启动' : '创建链式任务' }}
            </el-button>
            <el-button @click="router.push('/dashboard')">取消</el-button>
          </el-form-item>
        </el-form>
      </div>
    </div>

    <!-- QueuePicker -->
    <QueuePicker v-model="queuePickerVisible" :selected-id="form.queue_id" @picked="onQueuePicked" />

    <!-- OBS 目录浏览器弹窗（对齐 CreateInstance.vue） -->
    <el-dialog v-model="obsVisible" title="选择OBS目录" width="700px" destroy-on-close>
      <div style="margin-bottom: 8px; display: flex; gap: 8px; align-items: center">
        <el-input
          v-model="obsCurrentPath"
          placeholder="OBS 路径"
          size="small"
          spellcheck="false"
          @keyup.enter="loadObsDir"
        >
          <template #prepend>路径</template>
        </el-input>
        <el-button size="small" :loading="obsLoading" @click="loadObsDir">加载</el-button>
      </div>
      <div style="margin-bottom: 12px">
        <el-breadcrumb separator="/">
          <el-breadcrumb-item
            v-for="(seg, idx) in pathSegments"
            :key="idx"
            style="cursor: pointer"
            @click="navigateTo(idx)"
          >
            {{ seg || obsBucket().replace(/\/$/, '') }}
          </el-breadcrumb-item>
        </el-breadcrumb>
      </div>
      <el-table
        :data="obsItems"
        v-loading="obsLoading"
        max-height="400"
        style="cursor: pointer"
        @row-click="handleObsClick"
      >
        <el-table-column label="名称" min-width="300">
          <template #default="{ row }">
            <el-icon v-if="row.is_dir" style="color: #e6a23c"><Folder /></el-icon>
            <el-icon v-else style="color: #909399"><Document /></el-icon>
            <span style="margin-left: 8px">{{ row.name }}</span>
          </template>
        </el-table-column>
        <el-table-column prop="size" label="大小" width="100" />
      </el-table>
      <template #footer>
        <el-button @click="obsVisible = false">取消</el-button>
        <el-button type="primary" @click="confirmObsSelect">选择当前目录</el-button>
      </template>
    </el-dialog>

    <!-- 从数据集加载弹窗（对齐 CreateInstance.vue） -->
    <el-dialog v-model="regDialogVisible" title="从数据集加载 OBS 配置" width="520px">
      <el-select v-model="selectedRegId" filterable style="width: 100%" placeholder="选择数据集">
        <el-option
          v-for="r in regList"
          :key="r.id"
          :label="`#${r.seq || r.id}  ${r.task_name}（${r.data_total || 0} 条）`"
          :value="r.id"
        />
      </el-select>
      <div style="margin-top: 8px; font-size: 12px; color: #999">
        只覆盖 OBS 目录与默认技能字段，不改模型、队列和阶段编排配置。
      </div>
      <template #footer>
        <el-button @click="regDialogVisible = false">取消</el-button>
        <el-button type="primary" :disabled="!selectedRegId" @click="confirmRegSelect">确认带入</el-button>
      </template>
    </el-dialog>

    <!-- 验证模型临时测试 Key 弹窗（仅用于本次探测，绝不保存或提交） -->
    <el-dialog v-model="validateKeyDialogVisible" title="验证模型连通性" width="480px" destroy-on-close>
      <el-form label-width="110px">
        <el-form-item label="临时测试 Key">
          <el-input
            v-model="validateTempApiKey"
            type="password"
            autocomplete="off"
            placeholder="可选：留空则无 Key 探测；填入的 Key 仅用于本次连通性验证，绝不入库"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="validateKeyDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="validatingSlot[validateTargetSlot]" @click="runValidateModel">
          开始验证
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

defineProps({
  embedded: { type: Boolean, default: false },
})
import { ElMessage } from 'element-plus'
import { Document, Folder, FolderOpened, Plus, Refresh } from '@element-plus/icons-vue'
import api from '../api'
import {
  createChain,
  ensureDefaultConfigTemplate,
  getChain,
  getChainOptions,
  listConfigTemplates,
  previewChainObsCases,
  validateChainReleaseTag,
} from '../api/chains'
import { joinBucket, loadObsConfig, obsBucket, stripBucket } from '../api/obsConfig'
import QueuePicker from '../components/QueuePicker.vue'
import ValidateModelResult from '../components/ValidateModelResult.vue'
import { useAuthStore } from '../stores/auth'
import { useHarnessStore } from '../stores/harness'
import { toCores as cores } from '../utils/quantity'
import {
  ARCHIVE_MODE_OPTIONS,
  CHAIN_AGENT_ROLE_OPTIONS,
  DEFAULT_MAX_CHAIN_CASES,
  EXECUTION_MODE_META,
  HARNESS_OPTIONS,
  OBS_UPLOAD_MODE_OPTIONS,
  PRODUCE_DRIVER_OPTIONS,
  SPECIALTY_OPTIONS,
  applyConfigTemplateToFullForm,
  buildFullChainCreatePayload,
  buildFullChainFormFromBatch,
  buildObsCasesPreviewPayload,
  buildPresetStages,
  buildTemplatePreviewSummary,
  buildValidateReleaseTagPayload,
  computeQueueConcurrencyWarning,
  createDefaultAgentSlot,
  createEmptyStage,
  createFullChainForm,
  formatQueueConcurrencyLabel,
  getLegoImageCompatibilityHint,
  moveStage,
  normalizeObsInputUri,
  parseCasesText,
  validateArchiveTargetPath,
} from '../utils/chainHelpers'

const router = useRouter()
const route = useRoute()
const authStore = useAuthStore()
const harnessStore = useHarnessStore()

function genTaskId() {
  const now = new Date()
  const ts = [
    String(now.getFullYear()).slice(2),
    String(now.getMonth() + 1).padStart(2, '0'),
    String(now.getDate()).padStart(2, '0'),
    String(now.getHours()).padStart(2, '0'),
    String(now.getMinutes()).padStart(2, '0'),
  ].join('')
  return `${authStore.username || ''}${ts}`
}

const initializing = ref(false)
const creating = ref(false)
const activeTab = ref('obs')
const activeAgentTab = ref('0')

const form = ref(createFullChainForm({ task_name: genTaskId() }))

const optionsData = reactive({
  registrations: [],
  qc_script_chains: [],
  max_chain_cases: DEFAULT_MAX_CHAIN_CASES,
  default_obs_prefix: '',
  default_archive_prefix: '',
  allowed_archive_prefixes: [],
})

const maxChainCases = computed(() => Math.max(1, Number(optionsData.max_chain_cases) || DEFAULT_MAX_CHAIN_CASES))

// ==================== 配置模板（可选预填） ====================
const configTemplates = ref([])
const templatesLoading = ref(false)
const seedingDefaultTpl = ref(false)

const selectedTemplate = computed(
  () => configTemplates.value.find((t) => Number(t.id) === Number(form.value.config_template_id)) || null,
)
const selectedTemplateSummary = computed(() => buildTemplatePreviewSummary(selectedTemplate.value))

function formatTemplateOptionLabel(tpl) {
  const nodes = Array.isArray(tpl?.pipeline_config?.nodes) ? tpl.pipeline_config.nodes : []
  const stageDesc = nodes.length > 0 ? `${nodes.length}阶段` : '单阶段'
  const defPrefix = tpl?.is_default ? '[默认] ' : ''
  return `${defPrefix}#${tpl.id} ${tpl.name} · ${tpl.harness_type || 'dsh'} · ${stageDesc}`
}

async function loadConfigTemplates(silent = true) {
  if (!silent) templatesLoading.value = true
  try {
    const list = await listConfigTemplates({}, { silent })
    if (Array.isArray(list)) configTemplates.value = list
  } catch {
    // 静默容错
  } finally {
    if (!silent) templatesLoading.value = false
  }
}

async function initDefaultTemplate() {
  seedingDefaultTpl.value = true
  try {
    const res = await ensureDefaultConfigTemplate({ only_if_empty: false })
    await loadConfigTemplates(false)
    if (res?.template?.id) {
      form.value.config_template_id = res.template.id
      onTemplateSelect(res.template.id)
    }
    ElMessage.success(res?.created ? '已初始化默认配置模板并预填' : '已加载默认配置模板并预填')
  } catch {
    // interceptor 已提示
  } finally {
    seedingDefaultTpl.value = false
  }
}

async function onTemplateSelect(tplId) {
  if (!tplId) {
    form.value.config_template_id = null
    return
  }
  const tpl = configTemplates.value.find((t) => Number(t.id) === Number(tplId))
  if (!tpl) return
  suppressDefaultFill = true
  form.value = applyConfigTemplateToFullForm(form.value, tpl)
  activeAgentTab.value = '0'
  validateResults.value = {}
  await Promise.all([loadImages(), loadHarnessConfigs()])
  ElMessage.success(`已按模板「${tpl.name}」预填全量参数，您可继续在各 Tab 修改覆盖`)
}

function onTemplateClear() {
  form.value.config_template_id = null
  ElMessage.info('已取消模板绑定，当前表单参数可继续自由编辑并直接提交')
}

function reapplySelectedTemplate() {
  if (form.value.config_template_id) {
    onTemplateSelect(form.value.config_template_id)
  }
}

// ==================== Harness / 镜像 / 方案 / 代码仓 / 队列 / 沙箱 ====================
const harnessTypeOptions = computed(() => {
  const seen = new Set()
  const out = []
  for (const t of [...(harnessStore.types || []), ...HARNESS_OPTIONS]) {
    if (!t || seen.has(t)) continue
    seen.add(t)
    out.push({ value: t, label: harnessStore.label(t) })
  }
  return out
})

const imageList = ref([])
const baseUrlOptions = ref([])
const codeRepoList = ref([])
const harnessConfigList = ref([])
const versionList = ref([])
const versionsLoading = ref(false)
const queueList = ref([])
const sandboxList = ref([])
const queuePickerVisible = ref(false)

const imageOptions = computed(() => {
  let list = (imageList.value || []).filter((i) => i.enabled !== false)
  const sb = (sandboxList.value || []).find((s) => s.id === form.value.sandbox_config_id)
  if (sb) {
    const filtered = list.filter((i) => i.os === sb.sandbox_type)
    if (filtered.length) list = filtered
  }
  const def = defaultImageAddress.value
  if (!def) return list
  return [...list.filter((i) => i.address === def), ...list.filter((i) => i.address !== def)]
})

const defaultImageAddress = computed(() => {
  const list = (imageList.value || []).filter((i) => i.enabled !== false)
  const ht = form.value.harness_type
  const hit = list.find((i) => (i.defaults || []).includes(ht))
  if (hit) return hit.address
  const common = list.find((i) => (i.defaults || []).includes('common'))
  return common ? common.address : ''
})

const legoImageHint = computed(() =>
  getLegoImageCompatibilityHint(form.value.image_name, form.value.harness_type),
)

const selectedQueueConcurrencyWarning = computed(() => {
  const qid = String(form.value.queue_id || '').trim()
  if (!qid) return ''
  const q = (queueList.value || []).find((item) => item.id === qid)
  return computeQueueConcurrencyWarning(form.value.concurrent_num, q)
})

const codeRepoOptions = computed(() => {
  const list = (codeRepoList.value || []).filter((r) => r.enabled !== false)
  const d = defaultRepoId.value
  if (!d) return list
  return [...list.filter((r) => r.id === d), ...list.filter((r) => r.id !== d)]
})

const defaultRepoId = computed(() => {
  const d = (codeRepoList.value || []).find((r) => r.enabled !== false && r.is_default)
  return d ? d.id : null
})

let suppressDefaultFill = false
function applyDefaults() {
  if (suppressDefaultFill) {
    suppressDefaultFill = false
    return
  }
  if (!form.value.image_name && defaultImageAddress.value) {
    form.value.image_name = defaultImageAddress.value
  }
  if (!form.value.code_repo_id && defaultRepoId.value) {
    form.value.code_repo_id = defaultRepoId.value
  }
}

async function loadImages() {
  try {
    const qHarness = form.value.harness_type === 'lego' ? 'dsh' : form.value.harness_type
    imageList.value = await api.get('/images', { params: { harness_type: qHarness }, silent: true })
  } catch {
    imageList.value = []
  }
  applyDefaults()
}

async function loadCodeRepos() {
  try {
    codeRepoList.value = await api.get('/code-repos', { silent: true })
  } catch {
    codeRepoList.value = []
  }
}

async function loadSandboxConfigs() {
  try {
    sandboxList.value = await api.get('/sandbox-configs', { params: { enabled_only: true }, silent: true })
    if (form.value.sandbox_config_id == null) form.value.sandbox_config_id = 0
  } catch {
    sandboxList.value = []
  }
}

async function loadQueues() {
  try {
    queueList.value = await api.get('/queues', { silent: true })
  } catch {
    queueList.value = []
  }
}

async function onQueuePicked(queueId) {
  form.value.queue_id = queueId
  await loadQueues()
}

async function loadHarnessConfigs() {
  try {
    const qHarness = form.value.harness_type === 'lego' ? 'dsh' : form.value.harness_type
    harnessConfigList.value = await api.get('/harness-configs', {
      params: { harness_type: qHarness },
      silent: true,
    })
    const inherited =
      form.value.harness_config_id &&
      harnessConfigList.value.some((h) => h.id === form.value.harness_config_id)
    if (!inherited) {
      const def = harnessConfigList.value.find((h) => h.is_default)
      form.value.harness_config_id = def ? def.id : (harnessConfigList.value[0]?.id ?? null)
    }
    await loadVersions({ keepSelection: true })
  } catch {
    harnessConfigList.value = []
    versionList.value = []
  }
}

async function loadVersions({ keepSelection = false } = {}) {
  const prev = form.value.harness_config_version_id
  versionList.value = []
  if (!form.value.harness_config_id) {
    form.value.harness_config_version_id = null
    return
  }
  versionsLoading.value = true
  try {
    const all = await api.get(`/harness-configs/${form.value.harness_config_id}/versions`, { silent: true })
    versionList.value = (all || []).filter((v) => v.status === 'published')
    if (keepSelection && prev && versionList.value.some((v) => v.id === prev)) {
      form.value.harness_config_version_id = prev
    } else if (versionList.value.length) {
      form.value.harness_config_version_id = versionList.value[0].id
    } else {
      form.value.harness_config_version_id = null
    }
  } catch {
    versionList.value = []
  } finally {
    versionsLoading.value = false
  }
}

function onSchemeChange() {
  loadVersions()
}

function onHarnessChange() {
  suppressDefaultFill = false
  form.value.image_name = ''
  form.value.harness_config_id = null
  form.value.harness_config_version_id = null
  versionList.value = []
  validateResults.value = {}
  if (form.value.stages.length === 1) {
    form.value.stages[0].harness_type = form.value.harness_type
  }
  loadImages()
  loadHarnessConfigs()
}

function formatShortTime(t) {
  return String(t || '').replace('T', ' ').slice(5, 16)
}

// ==================== Base URL 候选 & 验证模型 ====================
async function loadBaseUrls() {
  try {
    const res = await api.get('/export-meta/base-urls', { silent: true })
    baseUrlOptions.value = res.options || []
  } catch {
    baseUrlOptions.value = []
  }
}

const agentBaseUrlOptions = computed(() =>
  baseUrlOptions.value.map((o) => ({
    ...o,
    value: /\/v\d+$/.test(o.value) ? o.value : `${o.value.replace(/\/$/, '')}/v1`,
  })),
)

function filterBaseUrls(list, queryString) {
  const q = (queryString || '').trim().toLowerCase()
  if (!q) return list
  return list.filter(
    (o) => o.value.toLowerCase().includes(q) || (o.proxy_name || '').toLowerCase().includes(q),
  )
}
function queryBaseUrls(qs, cb) {
  cb(filterBaseUrls(baseUrlOptions.value, qs))
}
function queryAgentBaseUrls(qs, cb) {
  cb(filterBaseUrls(agentBaseUrlOptions.value, qs))
}

const validatingSlot = ref({})
const validateResults = ref({})
const validateKeyDialogVisible = ref(false)
const validateTargetSlot = ref('')
const validateTempApiKey = ref('')

function openValidatePrompt(slot = '') {
  validateTargetSlot.value = slot
  validateTempApiKey.value = ''
  validateKeyDialogVisible.value = true
}

async function runValidateModel() {
  const slot = validateTargetSlot.value
  const src =
    slot === ''
      ? {
          base_url: form.value.model_base_url,
          api_type: form.value.model_api_type,
          model_id: form.value.model_id,
        }
      : {
          base_url: form.value.agents[slot]?.base_url,
          api_type: form.value.agents[slot]?.api,
          model_id: form.value.agents[slot]?.model,
        }
  validatingSlot.value[slot] = true
  validateResults.value[slot] = null
  try {
    validateResults.value[slot] = await api.post(
      '/harness-meta/validate-model',
      {
        model_base_url: src.base_url || '',
        model_api_key: validateTempApiKey.value || '',
        model_api_type: src.api_type || '',
        model_id: src.model_id || '',
      },
      { silent: true },
    )
    validateKeyDialogVisible.value = false
  } catch (e) {
    validateResults.value[slot] = {
      ok: false,
      tried: [],
      request_url: '',
      error: e.response?.data?.detail || e.message || '请求失败',
    }
    validateKeyDialogVisible.value = false
  } finally {
    validatingSlot.value[slot] = false
    validateTempApiKey.value = ''
  }
}

// ==================== 用户模拟多 Agent Tab ====================
function addAgent() {
  const usedRoles = new Set(form.value.agents.map((a) => a.role))
  const nextRole = !usedRoles.has('evaluator') ? 'evaluator' : !usedRoles.has('qc') ? 'qc' : 'simulator'
  form.value.agents.push(createDefaultAgentSlot(nextRole))
  activeAgentTab.value = String(form.value.agents.length - 1)
}

function removeAgentTab(tabName) {
  const idx = parseInt(tabName, 10)
  if (idx === 0) return
  form.value.agents.splice(idx, 1)
  if (parseInt(activeAgentTab.value, 10) >= form.value.agents.length) {
    activeAgentTab.value = String(form.value.agents.length - 1)
  }
  for (const k of Object.keys(validateResults.value)) {
    if (k !== '') delete validateResults.value[k]
  }
}

// ==================== 从数据集加载弹窗 ====================
const regList = ref([])
const regDialogVisible = ref(false)
const selectedRegId = ref(null)

async function openRegDialog() {
  try {
    regList.value = await api.get('/registrations', { silent: true })
  } catch {
    regList.value = optionsData.registrations || []
  }
  selectedRegId.value = null
  regDialogVisible.value = true
}

function confirmRegSelect() {
  const reg = regList.value.find((r) => r.id === selectedRegId.value)
  if (!reg) {
    regDialogVisible.value = false
    return
  }
  applyRegistration(reg)
  regDialogVisible.value = false
  ElMessage.success('已从数据集带入 OBS 配置')
}

function applyRegistration(reg) {
  const bucket = obsBucket()
  if ((reg.task_name || reg.name) && !form.value.name) {
    form.value.name = reg.task_name || reg.name
  }
  form.value.registration_id = Number(reg.id) || null
  form.value.task_configs_obs = normalizeObsInputUri(reg.task_path_obs || reg.task_configs_obs || '', bucket)
  form.value.skills_obs = normalizeObsInputUri(reg.skill_dir_obs || reg.skills_obs || '', bucket)
  form.value.agents_obs = normalizeObsInputUri(reg.agent_dir_obs || reg.agents_obs || '', bucket)
  form.value.environments_obs = normalizeObsInputUri(reg.user_folder_obs || reg.environments_obs || '', bucket)
  form.value.default_skills = reg.default_skills || ''
  if (reg.traj_save_path) {
    form.value.obs_root = normalizeObsInputUri(reg.traj_save_path, bucket)
  }
  form.value.total_num = 0
  obsPreview.error = ''
  obsPreview.result = null
}

// ==================== OBS 目录浏览器弹窗 ====================
const obsVisible = ref(false)
const obsLoading = ref(false)
const obsItems = ref([])
const obsCurrentPath = ref(obsBucket())
let obsTargetField = ''

const pathSegments = computed(() => {
  const p = stripBucket(obsCurrentPath.value)
  return ['', ...p.split('/').filter(Boolean)]
})

function openObsBrowser(field) {
  obsTargetField = field
  const raw =
    field === 'archive_target_obs_path'
      ? String(form.value.archive_config?.target_obs_path || '').trim()
      : String(form.value[field] || '').trim()
  obsCurrentPath.value = raw ? joinBucket(stripBucket(raw)) : obsBucket()
  obsItems.value = []
  obsVisible.value = true
  loadObsDir()
}

async function loadObsDir() {
  obsCurrentPath.value = joinBucket(stripBucket(String(obsCurrentPath.value || '').trim()))
  obsLoading.value = true
  try {
    const res = await api.get('/obs/list', { params: { path: obsCurrentPath.value }, silent: true })
    obsItems.value = res.items || []
  } catch (e) {
    const atRoot = obsCurrentPath.value === obsBucket()
    if (!atRoot) {
      ElMessage.warning(`路径 ${stripBucket(obsCurrentPath.value) || '/'} 无法浏览，已回到桶根`)
      obsCurrentPath.value = obsBucket()
      obsLoading.value = false
      return loadObsDir()
    }
    obsItems.value = []
    ElMessage.error(e.response?.data?.detail || e.message || 'OBS 列目录失败')
  } finally {
    obsLoading.value = false
  }
}

function handleObsClick(row) {
  if (row.is_dir) {
    obsCurrentPath.value = row.path
    if (!obsCurrentPath.value.endsWith('/')) obsCurrentPath.value += '/'
    loadObsDir()
  }
}

function navigateTo(idx) {
  const segs = pathSegments.value.slice(1, idx + 1)
  obsCurrentPath.value = joinBucket(segs.join('/'))
  loadObsDir()
}

function confirmObsSelect() {
  const fullObs = obsCurrentPath.value.replace(/\/+$/, '')
  if (obsTargetField === 'archive_target_obs_path') {
    form.value.archive_config.target_obs_path = fullObs
  } else {
    form.value[obsTargetField] = fullObs
  }
  obsVisible.value = false
}

// ==================== OBS 路径预检 ====================
const obsPreview = reactive({
  loading: false,
  error: '',
  result: null,
})

const parsedCasesPreview = computed(() => parseCasesText(form.value.cases_text))

async function runObsCasesPreview() {
  const bucket = obsBucket()
  const { payload, error } = buildObsCasesPreviewPayload(
    {
      ...form.value,
      task_configs_obs: normalizeObsInputUri(form.value.task_configs_obs, bucket),
      skills_obs: normalizeObsInputUri(form.value.skills_obs, bucket),
      agents_obs: normalizeObsInputUri(form.value.agents_obs, bucket),
      environments_obs: normalizeObsInputUri(form.value.environments_obs, bucket),
      enable_sample_limit: Number(form.value.total_num) > 0,
      sample_limit: Number(form.value.total_num) > 0 ? Number(form.value.total_num) : form.value.sample_limit,
    },
    { maxCases: maxChainCases.value, previewLimit: 10 },
  )
  if (error || !payload) {
    obsPreview.error = error || 'OBS 路径校验失败'
    obsPreview.result = null
    return
  }
  obsPreview.loading = true
  obsPreview.error = ''
  try {
    const res = await previewChainObsCases(payload, { silent: true })
    obsPreview.result = res
    if (res?.normalized_paths) {
      form.value.task_configs_obs = res.normalized_paths.task_configs_obs || form.value.task_configs_obs
      if (res.normalized_paths.skills_obs) form.value.skills_obs = res.normalized_paths.skills_obs
      if (res.normalized_paths.agents_obs) form.value.agents_obs = res.normalized_paths.agents_obs
      if (res.normalized_paths.environments_obs) form.value.environments_obs = res.normalized_paths.environments_obs
    }
  } catch (err) {
    obsPreview.result = null
    obsPreview.error = err?.response?.data?.detail || err?.message || 'OBS 路径预检失败'
  } finally {
    obsPreview.loading = false
  }
}

function addCaseFormRow() {
  const nextNum = form.value.cases_rows.length + 1
  form.value.cases_rows.push({
    case_id: `case-${String(nextNum).padStart(3, '0')}`,
    prompt: '',
    task_config_path: '',
    artifact_uri: '',
  })
}

// ==================== 链式阶段编排 ====================
const qcScriptRefOptions = computed(() => {
  const out = []
  for (const chain of optionsData.qc_script_chains || []) {
    for (const ver of chain.versions || []) {
      if (ver.ref) {
        out.push({
          value: ver.ref,
          label: `${ver.ref}${chain.description ? ` · ${chain.description}` : ''}`,
        })
      }
    }
  }
  return out
})

const archiveTargetPlaceholder = computed(() => {
  if (optionsData.default_archive_prefix) {
    return `留空默认 ${optionsData.default_archive_prefix}/<batch_id>，或点右侧浏览 OBS 目录`
  }
  return '例如 obs://<bucket>/archive/261223_batch（留空使用默认前缀）'
})

const archiveTargetError = computed(
  () => validateArchiveTargetPath(form.value.archive_config?.target_obs_path ?? '', { allowEmpty: true }).error,
)

function applyStagePreset(presetKey) {
  if (presetKey === 'single_produce_verify') {
    form.value.stages = [
      createEmptyStage(0, {
        node_id: 'stage-1-produce',
        name: '阶段1 生产 + 原沙箱内联质检',
        execution_mode: 'produce_and_verify',
        harness_type: form.value.harness_type,
        max_concurrency: form.value.concurrent_num,
      }),
    ]
    return
  }
  form.value.stages = buildPresetStages(presetKey)
}

function addStage() {
  const idx = form.value.stages.length
  form.value.stages.push(
    createEmptyStage(idx, {
      harness_type: form.value.harness_type,
      max_concurrency: Math.max(1, Number(form.value.concurrent_num) || 4),
    }),
  )
}

function removeStage(idx) {
  if (form.value.stages.length <= 1) return
  form.value.stages.splice(idx, 1)
}

function moveStageItem(idx, delta) {
  form.value.stages = moveStage(form.value.stages, idx, delta)
}

function onStageModeChange(stage) {
  if (stage.execution_mode === 'produce_only') {
    stage.verifier_config.enabled = false
  } else {
    stage.verifier_config.enabled = true
  }
}

async function validateStageGitTag(codeSource, codeRepoId) {
  const { payload, error } = buildValidateReleaseTagPayload(codeSource, codeRepoId)
  if (error || !payload) {
    ElMessage.warning(error || '请填写代码仓与 release-tag')
    return
  }
  try {
    const res = await validateChainReleaseTag(payload)
    ElMessage.success(`校验通过：${res.resolved_ref || payload.release_tag} (${res.commit_sha ? res.commit_sha.slice(0, 8) : 'OK'})`)
  } catch {
    // interceptor 已提示
  }
}

// ==================== 创建提交 ====================
async function handleCreate() {
  const { payload, error } = buildFullChainCreatePayload(form.value, {
    maxCases: maxChainCases.value,
    obsBucket: obsBucket(),
  })
  if (error || !payload) {
    ElMessage.warning(error || '表单校验失败')
    return
  }
  creating.value = true
  try {
    const created = await createChain(payload)
    ElMessage.success(`链式任务 ${created.id} 创建成功`)
    router.push(`/native-chains/${encodeURIComponent(created.id)}`)
  } catch {
    // interceptor 已提示
  } finally {
    creating.value = false
  }
}

async function loadChainOptionsData() {
  try {
    const res = await getChainOptions({ silent: true })
    if (!res) return
    optionsData.registrations = res.registrations || []
    optionsData.qc_script_chains = res.qc_script_chains || []
    if (Number(res.max_chain_cases) > 0) optionsData.max_chain_cases = Number(res.max_chain_cases)
    optionsData.default_obs_prefix = res.default_obs_prefix || ''
    optionsData.default_archive_prefix = res.default_archive_prefix || ''
    optionsData.allowed_archive_prefixes = res.allowed_archive_prefixes || []
    if (Array.isArray(res.config_templates)) {
      configTemplates.value = res.config_templates
    }
  } catch {
    // ignore
  }
}

onMounted(async () => {
  initializing.value = true
  try {
    await Promise.all([
      harnessStore.load(),
      loadObsConfig(),
      loadChainOptionsData(),
      loadCodeRepos(),
      loadQueues(),
      loadSandboxConfigs(),
      loadBaseUrls(),
    ])
    if (configTemplates.value.length === 0) {
      await loadConfigTemplates(true)
    }

    const copyFrom = route.query.copy_from
    const templateId = route.query.template_id
    const fromRegistration = route.query.from_registration

    if (copyFrom) {
      try {
        const srcBatch = await getChain(String(copyFrom))
        suppressDefaultFill = true
        form.value = buildFullChainFormFromBatch(srcBatch, { task_name: genTaskId() })
        ElMessage.info('已从历史链式任务复制配置，请核对任务名称与 OBS 路径后创建')
      } catch {
        ElMessage.warning('无法加载源链式任务配置')
      }
    } else if (templateId) {
      const hit = configTemplates.value.find((t) => Number(t.id) === Number(templateId))
      if (hit) {
        suppressDefaultFill = true
        form.value = applyConfigTemplateToFullForm(form.value, hit)
        ElMessage.info(`已按配置模板「${hit.name}」预填参数`)
      }
    } else if (fromRegistration) {
      try {
        const reg = await api.get(`/registrations/${fromRegistration}`, { silent: true })
        applyRegistration(reg)
        ElMessage.info('已从数据集预填 OBS 配置')
      } catch {
        // ignore
      }
    }

    await Promise.all([loadImages(), loadHarnessConfigs()])
  } finally {
    initializing.value = false
  }
})
</script>

<style scoped>
.create-chain-wrap {
  max-width: 920px;
  margin: 0 auto;
}
.create-chain-embedded {
  width: 100%;
}
.page-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 20px;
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
.form-card {
  padding: 24px 28px;
}
.template-prefill-box {
  background: #f8fafc;
  border: 1px solid var(--border-color);
  border-radius: var(--radius-md);
  padding: 14px 16px;
  margin-bottom: 22px;
}
.template-prefill-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 8px;
}
.template-prefill-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}
.template-prefill-ops {
  display: flex;
  align-items: center;
  gap: 6px;
}
.template-prefill-row {
  display: flex;
  gap: 8px;
  align-items: center;
}
.template-prefill-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
  flex-wrap: wrap;
}
.prefill-hint {
  font-size: 12px;
  color: var(--text-muted);
}
.main-form :deep(.el-form-item__label) {
  white-space: nowrap;
}
.agent-tabs-header {
  float: right;
  margin-top: 2px;
}
.reg-load-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 8px 12px;
  margin-bottom: 14px;
  background: var(--el-fill-color-extra-light, #f9fafb);
  border: 1px solid var(--el-border-color-lighter, #ebeef5);
  border-radius: 6px;
}
.reg-load-hint {
  font-size: 12px;
  color: var(--text-secondary, #909399);
}
.field-inline-hint {
  margin-left: 10px;
  font-size: 12px;
  color: var(--text-muted);
}
.field-sub-hint {
  font-size: 12px;
  color: var(--text-muted);
  margin-top: 4px;
  line-height: 1.5;
}
.obs-preview-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.obs-preview-box {
  margin-top: 10px;
  width: 100%;
  padding: 10px 12px;
  background: #f8fafc;
  border: 1px solid var(--border-color);
  border-radius: 8px;
}
.obs-preview-tags {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
.case-parse-hint {
  font-size: 12px;
  margin-top: 4px;
}
.case-form-row {
  display: flex;
  gap: 8px;
  align-items: center;
  margin-bottom: 8px;
}
.text-danger {
  color: #ef4444;
}
.text-ok {
  color: #059669;
}
.chain-preset-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  margin-bottom: 14px;
  flex-wrap: wrap;
}
.chain-preset-left {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.chain-preset-label {
  font-size: 12px;
  color: var(--text-muted);
}
.stage-editor-card {
  border: 1px solid var(--border-color);
  border-radius: var(--radius-md);
  padding: 14px 16px;
  margin-bottom: 12px;
  background: #fcfcfd;
}
.stage-editor-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 10px;
}
.stage-editor-title {
  display: flex;
  align-items: center;
  gap: 8px;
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
.stage-editor-ops {
  display: flex;
  gap: 4px;
}
.mini-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.mini-field label {
  font-size: 11px;
  color: var(--text-muted);
}
.verifier-panel {
  margin-top: 10px;
  padding: 10px 12px;
  background: #f8fafc;
  border: 1px dashed #cbd5e1;
  border-radius: 8px;
}
.verifier-panel-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
  margin-bottom: 8px;
}
.verifier-toggles {
  display: flex;
  gap: 14px;
  flex-wrap: wrap;
  margin-top: 8px;
}
.stage-git-collapse {
  margin-top: 10px;
}
.stage-git-collapse :deep(.el-collapse-item__header) {
  height: 34px;
  font-size: 12px;
  color: var(--text-secondary);
}
.git-box-title {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-secondary);
  margin-bottom: 6px;
}
</style>

<template>
  <div class="pe-page" v-loading="loading">
    <!-- ===== 头部：面包屑 + 名称 + 操作 ===== -->
    <div class="pe-breadcrumb">
      <span class="link" @click="router.push('/pipeline-templates')">流水线管理</span>
      <span class="sep">&gt;</span>
      <span>{{ isNew ? '新建流水线' : form.name }}</span>
    </div>
    <div class="pe-header">
      <div class="pe-title-block">
        <div class="pe-title-row">
          <template v-if="isNew || editingName">
            <el-input v-model="form.name" placeholder="流水线名称，例如：rollout+reformat" class="pe-name-input"
              :disabled="!isNew" @blur="editingName = false" />
          </template>
          <h2 v-else class="pe-title">{{ form.name }}</h2>
          <el-tooltip v-if="!isNew" content="名称创建后不可修改；可以修改描述" placement="top">
            <el-icon class="pe-edit-icon" @click="descEditing = true"><EditPen /></el-icon>
          </el-tooltip>
        </div>
        <div class="pe-meta">
          <el-tag v-if="isNew" size="small" type="info">未保存</el-tag>
          <el-tag v-else-if="form.enabled" size="small" type="success">已发布</el-tag>
          <el-tag v-else size="small" type="warning">草稿</el-tag>
          <span v-if="dirty" class="pe-dirty">有未保存的修改</span>
          <span v-if="form.updated_at || form.created_at" class="muted">最近修改：{{ form.updated_at || form.created_at }}</span>
          <span v-if="form.created_by" class="muted">创建者：{{ form.created_by }}</span>
        </div>
        <el-input v-if="descEditing || isNew" v-model="form.description" size="small" class="pe-desc-input"
          placeholder="描述（可选）" :disabled="!canEdit" @blur="descEditing = false" />
        <div v-else-if="form.description" class="pe-desc">{{ form.description }}</div>
      </div>
      <div class="pe-actions">
        <el-tooltip content="调试功能后续支持：起一个沙箱实际执行、实时查看日志" placement="bottom">
          <span class="pe-disabled-wrap">
            <el-button disabled><el-icon><VideoPlay /></el-icon>调试运行</el-button>
            <el-button disabled><el-icon><DArrowRight /></el-icon>执行到当前阶段</el-button>
            <el-button disabled><el-icon><Monitor /></el-icon>继续沙箱调试</el-button>
          </span>
        </el-tooltip>
        <template v-if="canEdit">
          <el-tooltip content="保存为草稿：新建任务页不会列出这个流水线" placement="bottom">
            <el-button :loading="saving === 'draft'" @click="save(false)">保存草稿</el-button>
          </el-tooltip>
          <el-button type="primary" :loading="saving === 'publish'" @click="save(true)">
            <el-icon><Promotion /></el-icon>{{ form.enabled && !isNew ? '保存并发布' : '发布' }}
          </el-button>
        </template>
      </div>
    </div>

    <div class="pe-body">
      <div class="pe-main">
        <!-- ===== 流程图 ===== -->
        <div class="glass-card pe-flow-card">
          <div class="pe-flow">
            <div class="pe-node pe-node-io">
              <el-icon class="pe-io-icon"><VideoPlay /></el-icon>
              <div>
                <div class="pe-node-title">输入样本</div>
                <div class="pe-node-sub">测试集 task config</div>
              </div>
            </div>
            <template v-for="(g, gi) in sandboxGroups" :key="gi">
              <span class="pe-arrow">→</span>
              <div class="pe-group" :class="`pe-group-${gi % 2}`">
                <div class="pe-group-label">
                  <el-icon><Monitor /></el-icon>
                  <template v-if="multiStage">阶段 {{ gi + 1 }} · </template>Sandbox {{ String.fromCharCode(65 + gi) }}（{{ g.length > 1 ? `${g.length} 步共用` : '新建' }}）
                  <span v-if="multiStage" class="pe-group-path">结果路径启动时填写</span>
                </div>
                <div class="pe-group-steps">
                  <template v-for="(idx, k) in g" :key="form.steps[idx]._key">
                    <span v-if="k" class="pe-arrow">→</span>
                    <div class="pe-node pe-node-step" :class="{ active: idx === sel }" @click="sel = idx">
                      <el-icon class="pe-step-icon"><component :is="typeIcon(form.steps[idx].type)" /></el-icon>
                      <div>
                        <div class="pe-node-title">{{ idx + 1 }}. {{ form.steps[idx].id }}</div>
                        <div class="pe-node-sub">{{ typeShort(form.steps[idx].type) }}</div>
                      </div>
                    </div>
                  </template>
                </div>
              </div>
            </template>
            <span class="pe-arrow">→</span>
            <div class="pe-node pe-node-io">
              <el-icon class="pe-io-icon"><Coin /></el-icon>
              <div>
                <div class="pe-node-title">输出结果</div>
                <div class="pe-node-sub">OBS 轨迹 / _steps / steps.jsonl</div>
              </div>
            </div>
          </div>
          <div class="pe-flow-toolbar">
            <span class="muted small">
              <template v-if="multiStage">
                每个框是一个阶段（一个实例、各自的 harness 与结果路径）；上一阶段跑完后，下一阶段只跑通过的样本，并按「导入上游」下载上游结果
              </template>
              <template v-else>每个样本按顺序走完所有步骤；同一个框里的步骤复用同一个沙箱，产物直接用沙箱内的本地路径交接</template>
            </span>
            <span class="flex-1" />
            <el-dropdown v-if="canEdit" trigger="click" @command="addStep">
              <el-button size="small"><el-icon><Plus /></el-icon>添加模块</el-button>
              <template #dropdown>
                <el-dropdown-menu>
                  <el-dropdown-item v-for="t in laterStepTypes" :key="t.type" :command="t.type">{{ addLabel(t) }}</el-dropdown-item>
                </el-dropdown-menu>
              </template>
            </el-dropdown>
            <el-button size="small" text @click="router.push('/wiki/pipeline_steps')">接口说明</el-button>
          </div>
        </div>

        <!-- ===== 阶段列表 + 阶段配置 ===== -->
        <div class="pe-stage-area">
          <div class="glass-card pe-stage-list">
            <div class="pe-section-title">阶段（{{ form.steps.length }}）</div>
            <div v-for="(s, idx) in form.steps" :key="s._key" class="pe-stage-item" :class="{ active: idx === sel }"
              @click="sel = idx">
              <el-icon class="pe-step-icon"><component :is="typeIcon(s.type)" /></el-icon>
              <div class="pe-stage-text">
                <div class="pe-stage-name">{{ idx + 1 }}. {{ s.id }}</div>
                <div class="muted small">
                  <template v-if="multiStage">阶段 {{ stageNo(idx) }} · </template>Sandbox {{ sandboxLetter(idx) }}<template v-if="s.sandbox === 'reuse'">（复用）</template>
                  <template v-else>（新建）</template>
                </div>
              </div>
              <el-dropdown v-if="canEdit && idx > 0" trigger="click" @command="cmd => stageCommand(cmd, idx)" @click.stop>
                <el-icon class="pe-more" @click.stop><MoreFilled /></el-icon>
                <template #dropdown>
                  <el-dropdown-menu>
                    <el-dropdown-item command="up" :disabled="idx <= 1">上移</el-dropdown-item>
                    <el-dropdown-item command="down" :disabled="idx >= form.steps.length - 1">下移</el-dropdown-item>
                    <el-dropdown-item command="remove" divided style="color:#ef4444">移除</el-dropdown-item>
                  </el-dropdown-menu>
                </template>
              </el-dropdown>
            </div>
            <el-dropdown v-if="canEdit" trigger="click" class="pe-add-full" @command="addStep">
              <el-button class="pe-add-btn"><el-icon><Plus /></el-icon>添加模块</el-button>
              <template #dropdown>
                <el-dropdown-menu>
                  <el-dropdown-item v-for="t in laterStepTypes" :key="t.type" :command="t.type">{{ addLabel(t) }}</el-dropdown-item>
                </el-dropdown-menu>
              </template>
            </el-dropdown>
          </div>

          <div v-if="cur" class="glass-card pe-stage-config">
            <div class="pe-config-title">
              <el-icon class="pe-step-icon"><component :is="typeIcon(cur.type)" /></el-icon>
              {{ sel + 1 }}. {{ typeLabel(cur.type) }}
            </div>
            <el-alert v-if="cur.legacy_params" type="warning" :closable="false" show-icon class="pe-legacy">
              这个阶段在旧版模板里填过步骤参数（<span class="mono">{{ cur.legacy_params }}</span>）。
              参数已改为由代码管理的 input.yaml 版本提供，保存后这份参数会被清除，请把它存成代码仓的一个 input 版本后在下面选择。
            </el-alert>
            <el-tabs v-model="cfgTab">
              <!-- 基础配置 -->
              <el-tab-pane label="基础配置" name="basic">
                <el-form label-position="top" size="default" :disabled="!canEdit" class="pe-form">
                  <div class="pe-form-grid">
                    <el-form-item label="阶段 ID" required>
                      <el-input v-model="cur.id" @focus="idBeforeEdit = cur.id" @blur="renameRefs" />
                      <div class="field-hint">下游用「阶段ID.输出名」引用本步产物，例如 {{ cur.id }}.{{ firstOutputName(cur.type) }}</div>
                    </el-form-item>
                    <el-form-item label="步骤类型">
                      <el-select v-if="sel === 0 && firstStepTypes.length > 1" :model-value="cur.type"
                        style="width:100%" @change="changeFirstType">
                        <el-option v-for="t in firstStepTypes" :key="t.type" :label="t.label" :value="t.type" />
                      </el-select>
                      <el-input v-else :model-value="typeLabel(cur.type)" disabled />
                    </el-form-item>
                    <template v-if="isHead(sel)">
                      <el-form-item v-if="cur.type === 'rollout'" label="配置模板（智能体）" class="span-2">
                        <el-select v-model="cur.config_template_id" clearable filterable style="width:100%"
                          placeholder="缺省：新建任务页的 Harness / 模型 / 镜像">
                          <el-option v-for="t in agentTemplates" :key="t.id" :label="t.name" :value="t.id">
                            <span>{{ t.name }}</span>
                            <span class="muted small" style="float:right">{{ t.harness_type }}<template v-if="t.params.model_id"> · {{ t.params.model_id }}</template> · {{ t.owner }}</span>
                          </el-option>
                        </el-select>
                        <div class="field-hint">
                          <template v-if="cur.config_template_id">
                            <template v-if="ctById(cur.config_template_id)">{{ templateSummary(ctById(cur.config_template_id)) }}。</template>
                            <template v-else>配置模板 #{{ cur.config_template_id }} 不存在或已删除。</template>
                          </template>
                          OBS / Harness / 用户模拟 / 高级配置都来自模板（<span class="link" @click="openConfigTemplates">去配置模板管理</span>）；
                          启动流水线任务时可以点节点逐项修改，Key 也在那时按节点填写
                        </div>
                      </el-form-item>
                      <el-form-item v-if="sel > 0" label="导入上游结果" class="span-2">
                        <el-select v-model="cur.imports" multiple style="width:100%" placeholder="不导入">
                          <el-option v-for="h in stageHeads.filter(i => i < sel)" :key="form.steps[h]._key"
                            :label="form.steps[h].id" :value="form.steps[h].id" />
                        </el-select>
                        <div class="field-hint">
                          执行前把上游节点该样本的 OBS 结果下载到沙箱 <span class="mono">_upstream/&lt;节点ID&gt;/</span>，
                          路径写进 input.json 的 <span class="mono">inputs.&lt;节点ID&gt;</span>；第一个导入的目录另通过环境变量
                          <span class="mono">HIVE_UPSTREAM_DIR</span> 传入
                        </div>
                      </el-form-item>
                      <el-collapse class="span-2 pe-override" v-model="ovOpen">
                        <el-collapse-item name="ov" title="节点覆盖（可选，优先于配置模板）">
                      <el-form-item label="代码仓" class="span-2">
                        <el-select v-model="cur.code_repo_id" clearable filterable style="width:100%"
                          :placeholder="sel > 0 || cur.config_template_id ? '缺省：配置模板 / 新建任务页选择的代码仓' : '缺省：新建任务页选择的代码仓（未选则用 harness 默认代码仓）'">
                          <el-option v-for="r in repoOptions" :key="r.id" :label="`${r.name} / ${r.version}`" :value="r.id">
                            <span>{{ r.name }} / {{ r.version }}</span>
                            <span class="muted small" style="float:right">{{ r.main_python_file }}<template v-if="r.input_version_count"> · input {{ r.input_version_count }} 个版本</template></span>
                          </el-option>
                        </el-select>
                        <div class="field-hint">
                          {{ cur.type === 'restore'
                            ? '只解压，不执行入口；后续步骤缺省与它共用代码'
                            : '执行这份代码的 harness_automation.py；后续步骤缺省与它共用代码' }}
                        </div>
                      </el-form-item>
                    <el-form-item label="input.yaml 版本" class="span-2">
                      <el-select v-model="cur.input_version" clearable style="width:100%"
                        :disabled="!effRepoId(sel)" :placeholder="inputPlaceholder(sel)">
                        <el-option v-for="v in inputVersionsOf(effRepoId(sel))" :key="v.version"
                          :label="`v${v.version}${v.is_default ? '（当前默认）' : ''}${v.note ? ' · ' + v.note : ''}`" :value="v.version" />
                      </el-select>
                      <div class="field-hint">
                        <template v-if="!effRepoId(sel)">
                          代码仓由新建任务页决定，运行时用该代码仓的默认 input 版本；要固定版本请先在上面选代码仓
                        </template>
                        <template v-else>
                          来自代码仓 {{ repoLabel(effRepoId(sel)) }}<template v-if="!cur.code_repo_id && !isHead(sel)">（与 {{ form.steps[headOf(sel)].id }} 共用）</template>。
                          留空 = 建实例时的默认版本；建实例时解析成具体版本号快照下来。
                          内容写到沙箱 <span class="mono">extra_config.yaml</span>，路径通过环境变量 <span class="mono">HIVE_EXTRA_CONFIG</span> 交给脚本，
                          同时解析成 input.json 的 step.params。
                          <span class="link" @click="openCodeManage">去代码管理编辑</span>
                        </template>
                      </div>
                      <pre v-if="effRepoId(sel) && inputPreview(sel) !== null" class="mono pe-yaml pe-input-preview">{{ inputPreview(sel) || '（该代码仓还没有 input.yaml 版本）' }}</pre>
                    </el-form-item>
                        </el-collapse-item>
                      </el-collapse>
                    </template>
                    <template v-else>
                      <el-form-item label="算子模板" class="span-2">
                        <el-select v-model="cur.config_template_id" clearable filterable style="width:100%"
                          :placeholder="operatorTemplatesOf(cur.type).length ? '缺省：不用模板（步骤类型的缺省入口和规则）' : '还没有这个类型的算子模板'">
                          <el-option v-for="t in operatorTemplatesOf(cur.type)" :key="t.id" :label="t.name" :value="t.id">
                            <span>{{ t.name }}</span>
                            <span class="muted small" style="float:right">{{ t.owner }}</span>
                          </el-option>
                        </el-select>
                        <div class="field-hint">
                          <template v-if="cur.config_template_id">
                            <template v-if="ctById(cur.config_template_id)">{{ templateSummary(ctById(cur.config_template_id)) }}。</template>
                            <template v-else>算子模板 #{{ cur.config_template_id }} 不存在或已删除。</template>
                          </template>
                          算子模板 = 高级配置 + 规则（<span class="link" @click="openConfigTemplates">去配置模板管理</span>）；启动时也可以点节点修改
                        </div>
                      </el-form-item>
                      <el-form-item v-for="r in ruleFieldsOf(cur.type)" :key="r.name" :label="`规则：${r.label}`" class="span-2">
                        <el-checkbox-group v-if="r.kind === 'multi'" :model-value="ruleValue(cur, r)" @update:model-value="v => setRule(cur, r, v)">
                          <el-checkbox v-for="o in r.options" :key="o" :value="o">{{ RULE_LABELS[o] || o }}</el-checkbox>
                        </el-checkbox-group>
                        <el-checkbox v-else :model-value="!!ruleValue(cur, r)" @update:model-value="v => setRule(cur, r, v)">开启</el-checkbox>
                        <div class="field-hint">
                          <template v-if="cur.rules && r.name in cur.rules">本节点已覆盖<template v-if="canEdit">，<span class="link" @click="clearRule(cur, r)">恢复{{ cur.config_template_id ? '模板值' : '缺省' }}</span></template></template>
                          <template v-else-if="templateRule(cur, r) !== undefined">来自算子模板</template>
                          <template v-else>未设置：按 input.yaml / 脚本缺省</template>
                        </div>
                      </el-form-item>
                      <el-collapse class="span-2 pe-override" v-model="ovOpen">
                        <el-collapse-item name="ov" title="节点覆盖（可选，优先于算子模板）">
                      <el-form-item label="代码仓" class="span-2">
                        <el-select v-model="cur.code_repo_id" clearable filterable style="width:100%"
                          :placeholder="`缺省：与 ${form.steps[headOf(sel)].id} 共用代码，入口 ${defaultEntry(cur.type)}`">
                          <el-option v-for="r in repoOptions" :key="r.id" :label="`${r.name} / ${r.version}`" :value="r.id">
                            <span>{{ r.name }} / {{ r.version }}</span>
                            <span class="muted small" style="float:right">{{ r.main_python_file }}<template v-if="r.input_version_count"> · input {{ r.input_version_count }} 个版本</template></span>
                          </el-option>
                        </el-select>
                      </el-form-item>
                    <el-form-item label="input.yaml 版本" class="span-2">
                      <el-select v-model="cur.input_version" clearable style="width:100%"
                        :disabled="!effRepoId(sel)" :placeholder="inputPlaceholder(sel)">
                        <el-option v-for="v in inputVersionsOf(effRepoId(sel))" :key="v.version"
                          :label="`v${v.version}${v.is_default ? '（当前默认）' : ''}${v.note ? ' · ' + v.note : ''}`" :value="v.version" />
                      </el-select>
                      <div class="field-hint">
                        <template v-if="!effRepoId(sel)">
                          代码仓由新建任务页决定，运行时用该代码仓的默认 input 版本；要固定版本请先在上面选代码仓
                        </template>
                        <template v-else>
                          来自代码仓 {{ repoLabel(effRepoId(sel)) }}<template v-if="!cur.code_repo_id && !isHead(sel)">（与 {{ form.steps[headOf(sel)].id }} 共用）</template>。
                          留空 = 建实例时的默认版本；建实例时解析成具体版本号快照下来。
                          内容写到沙箱 <span class="mono">extra_config.yaml</span>，路径通过环境变量 <span class="mono">HIVE_EXTRA_CONFIG</span> 交给脚本，
                          同时解析成 input.json 的 step.params。
                          <span class="link" @click="openCodeManage">去代码管理编辑</span>
                        </template>
                      </div>
                      <pre v-if="effRepoId(sel) && inputPreview(sel) !== null" class="mono pe-yaml pe-input-preview">{{ inputPreview(sel) || '（该代码仓还没有 input.yaml 版本）' }}</pre>
                    </el-form-item>
                      <el-form-item label="执行命令" class="span-2">
                        <el-input v-model="cur.main_python_file"
                          :placeholder="`入口文件，留空 = ${selectedRepo(cur)?.main_python_file || defaultEntry(cur.type)}`">
                          <template #prepend>python</template>
                        </el-input>
                        <div class="field-hint">
                          实际执行：<span class="mono">cd {{ codeRootHint(cur) }} &amp;&amp; python {{ effectiveEntry(cur) }}</span>；
                          输入输出路径通过环境变量 HIVE_STEP_INPUT / HIVE_STEP_OUTPUT<template
                            v-if="cur.input_version || inputPreview(sel)">、input.yaml 通过 HIVE_EXTRA_CONFIG</template> 传入
                        </div>
                      </el-form-item>
                        </el-collapse-item>
                      </el-collapse>
                    </template>
                    <el-form-item label="运行环境" class="span-2">
                      <el-input :model-value="cur.sandbox === 'new' ? '新建沙箱' : `当前沙箱（Sandbox ${sandboxLetter(sel)}，继承上一步）`" disabled />
                    </el-form-item>
                  </div>
                  <div v-if="cur.sandbox === 'reuse'" class="pe-info-box">
                    <div class="pe-info-title"><el-icon><InfoFilled /></el-icon>继承上一步的沙箱并继续执行</div>
                    该阶段复用上一步的运行环境、工作目录与文件（上游产物、会话记录、网关日志），不重启沙箱。
                    进入本步前，平台会停掉本地网关，确保网关日志写完。
                  </div>
                  <div v-else-if="cur.type === 'restore'" class="pe-info-box">
                    <div class="pe-info-title"><el-icon><InfoFilled /></el-icon>新建沙箱，导入已有轨迹</div>
                    按新建任务页的镜像和沙箱配置启动沙箱，解压代码后，从源轨迹目录下载每个样本的轨迹
                    （logs、logs_proxy、会话目录）到原来的沙箱路径。不启动 harness，不调用模型。
                    源轨迹路径在新建任务页「OBS配置 → 源轨迹保存路径」按实例填写。
                  </div>
                  <div v-else-if="sel > 0" class="pe-info-box">
                    <div class="pe-info-title"><el-icon><InfoFilled /></el-icon>智能体节点：新建沙箱，开始阶段 {{ stageNo(sel) }}</div>
                    这一阶段是一个独立实例：按本节点的配置模板和覆盖项启动沙箱与 harness，结果上传到启动时为本节点填的结果路径。
                    只跑上一阶段通过的样本；失败后续跑时，已通过的阶段和样本内已通过的步骤都会跳过。
                  </div>
                  <div v-else class="pe-info-box">
                    <div class="pe-info-title"><el-icon><InfoFilled /></el-icon>新建沙箱</div>
                    按配置模板（及本节点覆盖项）里的镜像、沙箱配置、Harness 与模型参数启动沙箱，执行完整的 harness 准备流程。
                  </div>
                </el-form>
              </el-tab-pane>

              <!-- 输入参数 -->
              <el-tab-pane label="输入参数" name="inputs">
                <el-form label-position="top" :disabled="!canEdit" class="pe-form">
                  <el-form-item v-if="!isHead(sel)" label="输入连线">
                    <div v-if="!Object.keys(stepType(cur.type)?.inputs || {}).length" class="muted">本步骤没有输入端口</div>
                    <div v-for="(spec, name) in stepType(cur.type)?.inputs || {}" :key="name" class="pe-input-row">
                      <span class="mono pe-port">{{ name }}<span v-if="spec.required" class="req">*</span></span>
                      <span class="muted">←</span>
                      <el-select v-model="cur.inputs[name]" clearable style="flex:1"
                        :placeholder="`缺省：${stepType(cur.type)?.default_inputs?.[name] || '未连接'}`">
                        <el-option v-for="o in inputOptions(sel, spec)" :key="o.value" :label="o.value" :value="o.value">
                          <span class="mono">{{ o.value }}</span>
                          <span class="muted small" style="float:right">{{ o.kind }}<template v-if="o.format"> · {{ o.format }}</template></span>
                        </el-option>
                      </el-select>
                      <span class="muted small pe-port-kind">{{ spec.kind }}<template v-if="spec.format"> · {{ spec.format }}</template></span>
                    </div>
                  </el-form-item>
                  <el-form-item v-else-if="cur.type === 'restore'" label="输入">
                    <span class="muted">
                      样本仍由新建任务页的「用户Config目录」决定；每个样本 config_xxx.json 的轨迹取自
                      <span class="mono">{源轨迹保存路径}/config_xxx/</span>。源轨迹路径在新建任务页「OBS配置」填写
                    </span>
                  </el-form-item>
                  <el-form-item v-else-if="sel > 0" label="输入">
                    <span class="muted">
                      样本：上一阶段通过的样本（平台写成本阶段实例的 include.jsonl）。
                      上游结果：见「基础配置 → 导入上游结果」
                    </span>
                  </el-form-item>
                  <el-form-item v-else label="输入">
                    <span class="muted">rollout 的输入就是测试集里的样本（task config），由新建任务页决定</span>
                  </el-form-item>
                  <el-form-item label="步骤参数">
                    <span class="muted">
                      来自「基础配置 → input.yaml 版本」（代码管理里维护），不在模板里手填
                    </span>
                  </el-form-item>
                </el-form>
              </el-tab-pane>

              <!-- 执行策略 -->
              <el-tab-pane label="执行策略" name="policy">
                <el-form label-position="top" :disabled="!canEdit" class="pe-form">
                  <div class="pe-form-grid">
                    <el-form-item label="超时时间（秒）">
                      <el-input-number v-model="cur.timeout" :min="0" controls-position="right" style="width:100%" />
                      <div class="field-hint">0 = 沿用实例的脚本超时</div>
                    </el-form-item>
                    <el-form-item label="限流（同时执行的样本数）">
                      <el-input-number v-model="cur.max_concurrency" :min="0" :max="1000" controls-position="right"
                        style="width:100%" :disabled="isHead(sel)" />
                      <div class="field-hint">{{ isHead(sel) ? '阶段第一步的并发就是实例并发（新建任务页的并发数）' : '0 = 不限，受实例并发约束' }}</div>
                    </el-form-item>
                    <el-form-item v-if="!isHead(sel)" label="结论为 reject 时" class="span-2">
                      <el-radio-group v-model="cur.on_reject">
                        <el-radio value="">跟随算子模板（缺省停止）</el-radio>
                        <el-radio value="stop">样本判失败，停止（P003）</el-radio>
                        <el-radio value="continue">继续执行下一步</el-radio>
                      </el-radio-group>
                    </el-form-item>
                  </div>
                  <div class="pe-info-box">
                    <div class="pe-info-title"><el-icon><InfoFilled /></el-icon>结论判定</div>
                    脚本把 decision（pass / reject / error）写进 result.json。没写时按退出码判断：0 为 pass，非 0 为 error。
                    必需输入缺失记为 P002，result.json 不合法记为 P001。
                  </div>
                </el-form>
              </el-tab-pane>

              <!-- 资源与环境 -->
              <el-tab-pane label="资源与环境" name="env">
                <el-form label-position="top" :disabled="!canEdit" class="pe-form">
                  <el-form-item label="环境变量（只注入本步脚本进程）">
                    <el-input v-model="cur.step_env_text" type="textarea" :rows="3" class="mono-input"
                      placeholder="每行一个 KEY=VALUE" />
                    <div v-if="isHead(sel) && cur.type === 'rollout' && hasReformat" class="field-hint">
                      流水线里有 reformat，平台会自动给本步加上 HIVE_SKIP_INLINE_EXPORT=1，跳过 rollout 内嵌的导出
                    </div>
                  </el-form-item>
                  <el-form-item v-if="isHead(sel)" label="覆盖新建任务页参数（Harness / 模型 / 沙箱）">
                    <el-input v-model="cur.extra_overrides_yaml" type="textarea" :rows="3" class="mono-input"
                      placeholder="可选，YAML 映射，例如：&#10;model_id: glm-5&#10;image_name: swr.../openclaw:xxx&#10;harness_config_id: 3" />
                    <div class="field-hint">不能填 API key；测试集、OBS 路径、并发等任务参数只能在新建任务页填写</div>
                  </el-form-item>
                  <el-form-item v-else label="沙箱资源">
                    <span class="muted">复用上一步的沙箱，镜像、资源规格和沙箱环境变量都不能修改</span>
                  </el-form-item>
                </el-form>
              </el-tab-pane>
            </el-tabs>
          </div>
        </div>
      </div>

      <!-- ===== 右侧：步骤接口 / 配置预览 / 调试（后续） ===== -->
      <div class="glass-card pe-side">
        <el-tabs v-model="sideTab">
          <el-tab-pane label="步骤接口" name="contract">
            <template v-if="cur">
              <div class="pe-side-title">{{ cur.id }}（{{ cur.type }}）</div>
              <div class="pe-side-sub">输入</div>
              <el-table :data="contractInputs" size="small" border empty-text="无">
                <el-table-column prop="name" label="端口" min-width="90" />
                <el-table-column prop="from" label="来自" min-width="130" />
                <el-table-column prop="kind" label="类型" width="60" />
              </el-table>
              <div class="pe-side-sub">输出</div>
              <el-table :data="contractOutputs" size="small" border empty-text="无">
                <el-table-column prop="name" label="端口" min-width="90" />
                <el-table-column prop="path" label="路径（相对任务根目录）" min-width="150" />
                <el-table-column prop="kind" label="类型" width="60" />
              </el-table>
              <div class="pe-side-sub">交接文件</div>
              <div class="muted small pe-side-text">
                沙箱内 <span class="mono">_steps/{{ cur.id }}/attempt-001/</span> 下：hive 写 input.json，脚本写 result.json，
                随轨迹上传到 OBS 的 <span class="mono">{config}/_steps/</span>。
              </div>
            </template>
          </el-tab-pane>
          <el-tab-pane label="配置预览" name="preview">
            <div class="muted small" style="margin-bottom:6px">保存时提交给平台的 steps（平台会再补齐缺省值并校验）</div>
            <pre class="mono pe-preview">{{ previewText }}</pre>
          </el-tab-pane>
          <el-tab-pane label="调试会话" name="debug" disabled />
        </el-tabs>
        <div v-if="sideTab !== 'preview'" class="pe-debug-placeholder">
          <div class="pe-side-sub">执行进度</div>
          <div class="pe-progress">
            <div v-for="(s, idx) in form.steps" :key="s._key" class="pe-progress-item">
              <span class="pe-progress-dot" />
              <span class="small">{{ s.id }}</span>
            </div>
          </div>
          <div class="muted small">调试运行（起一个沙箱跑单个样本、查看每步日志和产物）后续支持</div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { onBeforeRouteLeave, useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  Box, Coin, DArrowRight, EditPen, Files, FolderOpened, InfoFilled, Monitor, MoreFilled, Operation, Plus, Promotion, VideoPlay,
} from '@element-plus/icons-vue'
import api from '../api'
import { useAuthStore } from '../stores/auth'

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()

const isNew = computed(() => !route.params.id)
const canEdit = computed(() => authStore.isOperator)

const loading = ref(false)
const saving = ref('')
const stepTypes = ref([])
const repos = ref([])
const form = ref({ id: null, name: '', description: '', enabled: false, steps: [] })
const sel = ref(0)
const cfgTab = ref('basic')
const sideTab = ref('contract')
const editingName = ref(false)
const descEditing = ref(false)
const idBeforeEdit = ref('')
const savedSnapshot = ref('')

let keySeq = 0
const nextKey = () => ++keySeq

// ---------- 步骤类型 / 代码仓 ----------
const stepType = (type) => stepTypes.value.find(t => t.type === type)
const typeLabel = (type) => stepType(type)?.label || type
const typeShort = (type) => ({ rollout: '生成初始轨迹', restore: '导入已有轨迹', reformat: '结果格式转换' })[type] || type
const typeIcon = (type) => ({ rollout: Box, restore: FolderOpened, reformat: Files })[type] || Operation
const defaultEntry = (type) => stepType(type)?.default_code?.main_python_file || '—'
const laterStepTypes = computed(() => stepTypes.value.filter(t => !t.first_only))
// 第一步：能新建沙箱的类型（rollout / restore）
const firstStepTypes = computed(() => stepTypes.value.filter(t => (t.sandbox?.allowed || []).includes('new')))
const addLabel = (t) => t.type === 'rollout' ? '智能体节点（新建沙箱，开始新阶段）' : t.label
const cur = computed(() => form.value.steps[sel.value] || null)
const configTemplates = ref([])
const ctById = (id) => id ? configTemplates.value.find(t => t.id === id) : null
const agentTemplates = computed(() => configTemplates.value.filter(t => t.kind !== 'operator'))
const operatorTemplatesOf = (type) => configTemplates.value.filter(t => t.kind === 'operator' && (t.params?.step_type || 'reformat') === type)
function templateSummary(t) {
  const p = t.params || {}
  const parts = []
  if (t.kind === 'operator') {
    const rules = Object.entries(p.rules || {}).map(([k, v]) => `${k}=${Array.isArray(v) ? v.join('+') : v}`)
    parts.push(rules.length ? `规则 ${rules.join(' ')}` : '无规则')
    if (p.code_repo_id) parts.push(`代码仓 ${repoLabel(p.code_repo_id)}${p.input_version ? ' v' + p.input_version : ''}`)
    if (p.main_python_file) parts.push(`入口 ${p.main_python_file}`)
    if (p.timeout) parts.push(`超时 ${p.timeout}s`)
    if (p.on_reject) parts.push(`reject 时${p.on_reject === 'continue' ? '继续' : '停止'}`)
  } else {
    parts.push(`Harness ${p.harness_type || 'openclaw'}`, `模型 ${p.model_id || '—'}`)
    if (p.image_name) parts.push(`镜像 ${p.image_name.split('/').pop()}`)
    if (p.code_repo_id) parts.push(`代码仓 ${repoLabel(p.code_repo_id)}${p.input_version ? ' v' + p.input_version : ''}`)
    if ((p.agents || []).length) parts.push(`${p.agents.length} 个用户模拟`)
  }
  return `${t.name}（${t.owner}）：${parts.join(' · ')}`
}
const openConfigTemplates = () => window.open(router.resolve('/config-templates').href, '_blank')

// ---------- 规则：步骤类型 params_schema 里的 enum 数组 / boolean ----------
const RULE_LABELS = { roller: 'Roller（ACTF 样本）', panguml: 'PanguML' }
const RULE_NAMES = { formats: '导出格式' }
function ruleFieldsOf(type) {
  const propsDef = stepType(type)?.params_schema?.properties || {}
  return Object.entries(propsDef).flatMap(([name, d]) => {
    if (d.type === 'array' && d.items?.enum) return [{ name, kind: 'multi', options: d.items.enum, label: RULE_NAMES[name] || name }]
    if (d.type === 'boolean') return [{ name, kind: 'bool', label: RULE_NAMES[name] || name }]
    return []
  })
}
const templateRule = (s, r) => ctById(s.config_template_id)?.params?.rules?.[r.name]
function ruleValue(s, r) {
  if (s.rules && r.name in s.rules) return s.rules[r.name]
  const t = templateRule(s, r)
  return t !== undefined ? t : (r.kind === 'multi' ? [] : false)
}
function setRule(s, r, v) {
  if (r.kind === 'multi' && !v.length) { clearRule(s, r); return }
  s.rules = { ...(s.rules || {}), [r.name]: v }
}
function clearRule(s, r) {
  const next = { ...(s.rules || {}) }
  delete next[r.name]
  s.rules = Object.keys(next).length ? next : null
}
const hasNodeOverride = (s) => !!(s && (s.code_repo_id || s.input_version || s.main_python_file?.trim()))
const ovOpen = ref([])
watch(() => cur.value?._key, () => { ovOpen.value = hasNodeOverride(cur.value) ? ['ov'] : [] }, { immediate: true })
const repoOptions = computed(() => (repos.value || []).filter(r => r.enabled !== false))
const selectedRepo = (s) => s?.code_repo_id ? repos.value.find(r => r.id === s.code_repo_id) : null
const firstOutputName = (type) => Object.keys(stepType(type)?.outputs || {})[0] || 'out'
const hasReformat = computed(() => form.value.steps.some(s => s.type === 'reformat'))


function effectiveEntry(s) {
  return s.main_python_file?.trim() || selectedRepo(s)?.main_python_file || defaultEntry(s.type)
}
function codeRootHint(s) {
  return selectedRepo(s) ? `_code/${s.id}/<代码目录>` : '<任务根目录>'
}

// 沙箱分组：new 开新组，reuse 并入当前组
const sandboxGroups = computed(() => {
  const groups = []
  form.value.steps.forEach((s, idx) => {
    if (s.sandbox === 'new' || !groups.length) groups.push([idx])
    else groups[groups.length - 1].push(idx)
  })
  return groups
})
// 阶段 = 沙箱组：sandbox: new 的步骤开新阶段（多节点流水线任务里每个阶段是一个实例）
const isHead = (idx) => idx === 0 || form.value.steps[idx]?.sandbox === 'new'
function headOf(idx) {
  for (let i = idx; i > 0; i--) if (isHead(i)) return i
  return 0
}
const stageHeads = computed(() => form.value.steps.map((_, i) => i).filter(isHead))
const multiStage = computed(() => sandboxGroups.value.length > 1)
const stageNo = (idx) => sandboxGroups.value.findIndex(g => g.includes(idx)) + 1
function sandboxLetter(idx) {
  const gi = sandboxGroups.value.findIndex(g => g.includes(idx))
  return String.fromCharCode(65 + Math.max(gi, 0))
}

// ---------- 表单 <-> 接口 ----------
const FORM_OVERRIDE_KEYS = ['code_repo_id', 'input_version', 'main_python_file', 'timeout', 'step_env', 'config_template_id', 'rules']
const toYaml = (obj) => Object.entries(obj || {}).map(([k, v]) => `${k}: ${JSON.stringify(v)}`).join('\n')
const envToText = (env) => Object.entries(env || {}).map(([k, v]) => `${k}=${v}`).join('\n')

function textToEnv(text, label) {
  const env = {}
  for (const raw of (text || '').split('\n')) {
    const line = raw.trim()
    if (!line || line.startsWith('#')) continue
    const i = line.indexOf('=')
    if (i <= 0) throw new Error(`${label} 的环境变量格式应为 KEY=VALUE：${line}`)
    env[line.slice(0, i).trim()] = line.slice(i + 1)
  }
  return env
}

function newStep(type, idx) {
  const t = stepType(type)
  let id = type
  const used = new Set(form.value.steps.map(s => s.id))
  for (let n = 2; used.has(id); n++) id = `${type}${n}`
  return {
    _key: nextKey(), id, type,
    sandbox: t?.sandbox?.default || (idx === 0 ? 'new' : 'reuse'),
    inputs: {}, code_repo_id: null, input_version: null, main_python_file: '',
    max_concurrency: 0, on_reject: '', legacy_params: '', timeout: 0,
    step_env_text: '', extra_overrides_yaml: '', config_template_id: null, rules: null,
    // 后续智能体节点缺省导入上一阶段
    imports: idx > 0 && type === 'rollout'
      ? [form.value.steps[stageHeads.value[stageHeads.value.length - 1] ?? 0]?.id].filter(Boolean) : [],
  }
}

function fromSaved(s) {
  const ov = s.overrides || {}
  const extra = Object.fromEntries(Object.entries(ov).filter(([k]) => !FORM_OVERRIDE_KEYS.includes(k)))
  // 存库的 inputs 已补齐缺省连线；与缺省相同的不回填，表单里显示为「缺省」
  const defaults = stepType(s.type)?.default_inputs || {}
  const inputs = Object.fromEntries(Object.entries(s.inputs || {}).filter(([k, v]) => defaults[k] !== v))
  return {
    _key: nextKey(), id: s.id, type: s.type, sandbox: s.sandbox, inputs,
    code_repo_id: ov.code_repo_id || null, input_version: ov.input_version || null,
    main_python_file: ov.main_python_file || '',
    max_concurrency: s.max_concurrency || 0, on_reject: s.on_reject || '',
    // 旧模板的 params：只用来提示迁移，不再提交
    legacy_params: s.params && Object.keys(s.params).length ? JSON.stringify(s.params) : '',
    timeout: ov.timeout || 0,
    step_env_text: envToText(ov.step_env), extra_overrides_yaml: toYaml(extra),
    config_template_id: ov.config_template_id || null,
    rules: ov.rules && Object.keys(ov.rules).length ? { ...ov.rules } : null,
    imports: [...(s.imports || [])],
  }
}

function toPayloadStep(s, idx) {
  const overrides = {}
  if (s.code_repo_id) overrides.code_repo_id = s.code_repo_id
  if (s.input_version) overrides.input_version = s.input_version
  const head = isHead(idx)
  if (!head && s.main_python_file?.trim()) overrides.main_python_file = s.main_python_file.trim()
  // 智能体节点引用智能体模板，reuse 步骤引用同类型的算子模板（restore 不用模板）
  if (s.config_template_id && (s.type === 'rollout' || !head)) overrides.config_template_id = s.config_template_id
  if (!head && s.rules && Object.keys(s.rules).length) overrides.rules = { ...s.rules }
  if (s.timeout) overrides.timeout = s.timeout
  const env = textToEnv(s.step_env_text, `阶段 ${s.id}`)
  if (Object.keys(env).length) overrides.step_env = env
  const inputs = Object.fromEntries(Object.entries(s.inputs || {}).filter(([, v]) => v))
  const step = {
    id: (s.id || '').trim(), type: s.type, sandbox: s.sandbox, overrides,
    inputs,
    max_concurrency: head ? 0 : (s.max_concurrency || 0),
    on_reject: s.on_reject,
  }
  if (head && s.extra_overrides_yaml?.trim()) step.overrides_yaml = s.extra_overrides_yaml.trim()
  if (head && idx > 0) step.imports = [...(s.imports || [])]
  return step
}

const previewText = computed(() => {
  try {
    return JSON.stringify(form.value.steps.map(toPayloadStep), null, 2)
  } catch (e) {
    return `// ${e.message}`
  }
})
const snapshot = () => JSON.stringify({ d: form.value.description, s: previewText.value, n: form.value.name })
const dirty = computed(() => canEdit.value && savedSnapshot.value !== '' && snapshot() !== savedSnapshot.value)

// ---------- 输入连线 ----------
function inputOptions(idx, spec) {
  const opts = []
  // 只能连本阶段前面的步骤（不同阶段是不同沙箱）
  form.value.steps.slice(headOf(idx), idx).forEach(up => {
    Object.entries(stepType(up.type)?.outputs || {}).forEach(([name, out]) => {
      if (out.kind !== spec.kind) return
      if (spec.format && out.format && spec.format !== out.format) return
      opts.push({ value: `${up.id}.${name}`, kind: out.kind, format: out.format || '' })
    })
  })
  return opts
}

const contractInputs = computed(() => {
  if (!cur.value) return []
  const t = stepType(cur.value.type)
  return Object.entries(t?.inputs || {}).map(([name, spec]) => ({
    name: name + (spec.required ? ' *' : ''),
    from: cur.value.inputs[name] || t?.default_inputs?.[name] || '—',
    kind: spec.kind,
  }))
})
const contractOutputs = computed(() => {
  if (!cur.value) return []
  return Object.entries(stepType(cur.value.type)?.outputs || {}).map(([name, spec]) => ({
    name, path: spec.path, kind: spec.kind,
  }))
})

// ---------- input.yaml 版本 ----------
// 某一步实际用的代码仓：自带的，否则（后续步骤）与第一步共用；第一步没选 = 新建任务页决定，这里不知道
function effRepoId(idx) {
  const s = form.value.steps[idx]
  if (!s) return null
  if (s.code_repo_id) return s.code_repo_id
  const tplRepo = ctById(s.config_template_id)?.params?.code_repo_id
  if (tplRepo) return tplRepo
  if (isHead(idx)) return null
  return effRepoId(headOf(idx))
}
const repoLabel = (id) => {
  const r = repos.value.find(x => x.id === id)
  return r ? `${r.name} / ${r.version}` : `#${id}`
}
const inputLists = ref({})     // repoId -> 版本列表（不含内容）
const inputContents = ref({})  // `${repoId}:${version}` -> 内容
const inputVersionsOf = (rid) => (rid && inputLists.value[rid]) || []

async function ensureInputs(rid) {
  if (!rid || inputLists.value[rid]) return
  inputLists.value[rid] = []
  try {
    inputLists.value[rid] = await api.get(`/code-repos/${rid}/inputs`)
  } catch {
    delete inputLists.value[rid]
  }
}
async function ensureContent(rid, version) {
  const key = `${rid}:${version}`
  if (!rid || !version || key in inputContents.value) return
  inputContents.value[key] = null
  try {
    inputContents.value[key] = (await api.get(`/code-repos/${rid}/inputs/${version}`)).content || ''
  } catch {
    delete inputContents.value[key]
  }
}
function resolvedVersion(idx) {
  const rid = effRepoId(idx)
  const s = form.value.steps[idx]
  if (!rid || !s) return null
  if (s.input_version) return s.input_version
  const tpl = ctById(s.config_template_id)?.params
  if (tpl?.input_version && (!s.code_repo_id || s.code_repo_id === tpl.code_repo_id)) return tpl.input_version
  return inputVersionsOf(rid).find(v => v.is_default)?.version || null
}
// null = 还在加载；'' = 该仓没有版本
function inputPreview(idx) {
  const rid = effRepoId(idx)
  if (!rid || !inputLists.value[rid]) return null
  const v = resolvedVersion(idx)
  if (!v) return ''
  const c = inputContents.value[`${rid}:${v}`]
  return c === undefined ? null : c
}
function inputPlaceholder(idx) {
  const rid = effRepoId(idx)
  if (!rid) return '默认版本（由新建任务页的代码仓决定）'
  const list = inputVersionsOf(rid)
  if (!list.length) return '该代码仓还没有 input 版本'
  const s = form.value.steps[idx]
  const tpl = ctById(s?.config_template_id)?.params
  if (tpl?.input_version && (!s.code_repo_id || s.code_repo_id === tpl.code_repo_id)) return `模板值（v${tpl.input_version}）`
  const def = list.find(v => v.is_default)
  return def ? `默认（当前 v${def.version}）` : '默认版本'
}
// 当前阶段的代码仓 / 版本一变就拉列表和内容；换了代码仓时清掉已不属于它的版本号
watch(() => [sel.value, effRepoId(sel.value), cur.value?.input_version], async ([idx, rid], old) => {
  if (!rid) return
  await ensureInputs(rid)
  const s = form.value.steps[idx]
  if (s?.input_version && inputLists.value[rid]?.length
      && !inputLists.value[rid].some(v => v.version === s.input_version)) {
    s.input_version = null
  }
  const v = resolvedVersion(idx)
  if (v) ensureContent(rid, v)
}, { immediate: true })
function openCodeManage() {
  window.open(router.resolve('/code-repos').href, '_blank')
}

// 改阶段 ID 后，同步改下游对它的引用
function renameRefs() {
  const oldId = idBeforeEdit.value
  const newId = (cur.value?.id || '').trim()
  if (!oldId || !newId || oldId === newId) return
  form.value.steps.forEach(s => {
    if (s.imports?.length) s.imports = s.imports.map(x => (x === oldId ? newId : x))
    Object.keys(s.inputs || {}).forEach(k => {
      if (s.inputs[k]?.startsWith(`${oldId}.`)) s.inputs[k] = newId + s.inputs[k].slice(oldId.length)
    })
  })
}

// 第一步在 rollout / restore 间切换：阶段 ID 还是类型名缺省值时跟着改，并同步下游引用
function changeFirstType(type) {
  const step = form.value.steps[0]
  if (!step || step.type === type) return
  const oldId = step.id
  step.type = type
  step.sandbox = stepType(type)?.sandbox?.default || 'new'
  if (stepTypes.value.some(t => t.type === oldId)) {
    idBeforeEdit.value = oldId
    step.id = type
    renameRefs()
  }
}

// ---------- 阶段操作 ----------
function addStep(type) {
  form.value.steps.push(newStep(type, form.value.steps.length))
  sel.value = form.value.steps.length - 1
  cfgTab.value = 'basic'
}

async function stageCommand(cmd, idx) {
  const steps = form.value.steps
  if (cmd === 'up' && idx > 1) {
    [steps[idx - 1], steps[idx]] = [steps[idx], steps[idx - 1]]
    sel.value = idx - 1
  } else if (cmd === 'down' && idx < steps.length - 1) {
    [steps[idx + 1], steps[idx]] = [steps[idx], steps[idx + 1]]
    sel.value = idx + 1
  } else if (cmd === 'remove') {
    try {
      await ElMessageBox.confirm(`移除阶段「${steps[idx].id}」？`, '确认', { type: 'warning' })
    } catch { return }
    steps.splice(idx, 1)
    sel.value = Math.min(sel.value, steps.length - 1)
  }
}

// ---------- 保存 ----------
async function save(publish) {
  const f = form.value
  if (!f.name.trim()) { ElMessage.warning('请填写流水线名称'); return }
  let steps
  try {
    steps = f.steps.map(toPayloadStep)
  } catch (e) {
    ElMessage.warning(e.message)
    return
  }
  saving.value = publish ? 'publish' : 'draft'
  try {
    let row
    if (isNew.value) {
      row = await api.post('/pipeline-templates', { name: f.name.trim(), description: f.description, steps })
      // 新建接口缺省为启用；保存草稿时立即置为停用
      if (!publish) row = await api.put(`/pipeline-templates/${row.id}`, { enabled: false })
    } else {
      row = await api.put(`/pipeline-templates/${f.id}`, { description: f.description, steps, enabled: publish })
    }
    ElMessage.success(publish ? '已发布，新建任务页可以选择这个流水线' : '已保存为草稿')
    applyRow(row)
    if (isNew.value) router.replace(`/pipeline-templates/${row.id}`)
  } finally {
    saving.value = ''
  }
}

function applyRow(row) {
  form.value = {
    id: row.id, name: row.name, description: row.description || '', enabled: !!row.enabled,
    created_at: row.created_at, updated_at: row.updated_at, created_by: row.created_by,
    steps: (row.steps || []).map(fromSaved),
  }
  sel.value = Math.min(sel.value, form.value.steps.length - 1)
  savedSnapshot.value = snapshot()
}

async function load() {
  loading.value = true
  try {
    const [types, repoList, cts] = await Promise.all([
      api.get('/pipeline-templates/step-types').catch(() => []),
      api.get('/code-repos').catch(() => []),
      api.get('/config-templates').catch(() => []),
    ])
    stepTypes.value = types
    repos.value = repoList
    configTemplates.value = cts
    if (isNew.value) {
      form.value = { id: null, name: '', description: '', enabled: false, steps: [] }
      form.value.steps.push(newStep('rollout', 0))
      if (stepType('reformat')) form.value.steps.push(newStep('reformat', 1))
      savedSnapshot.value = snapshot()
    } else {
      applyRow(await api.get(`/pipeline-templates/${route.params.id}`))
    }
  } finally {
    loading.value = false
  }
}

watch(() => route.params.id, (id, old) => { if (id !== old && !(old === undefined && form.value.id === Number(id))) load() })

onBeforeRouteLeave(async () => {
  if (!dirty.value) return true
  try {
    await ElMessageBox.confirm('有未保存的修改，确定离开？', '提示', { type: 'warning' })
    return true
  } catch { return false }
})

onMounted(load)
</script>

<style scoped>
.pe-page { min-width: 1180px; }
.pe-breadcrumb { font-size: 13px; color: var(--text-muted); margin-bottom: 8px; }
.pe-breadcrumb .link { cursor: pointer; }
.pe-breadcrumb .link:hover { color: var(--accent-purple); }
.pe-breadcrumb .sep { margin: 0 6px; }
.pe-header { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; margin-bottom: 16px; }
.pe-title-row { display: flex; align-items: center; gap: 8px; }
.pe-title { color: var(--text-primary); font-size: 22px; font-weight: 700; }
.pe-name-input { width: 360px; }
.pe-edit-icon { cursor: pointer; color: var(--text-muted); }
.pe-meta { display: flex; align-items: center; gap: 12px; margin-top: 8px; font-size: 13px; }
.pe-dirty { color: var(--warning); }
.pe-desc { margin-top: 6px; font-size: 13px; color: var(--text-secondary); }
.pe-desc-input { margin-top: 6px; width: 480px; }
.pe-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; justify-content: flex-end; }
.pe-disabled-wrap { display: inline-flex; gap: 8px; }
.pe-actions :deep(.el-button .el-icon) { margin-right: 4px; }
.pe-flow-toolbar :deep(.el-button .el-icon), .pe-add-btn :deep(.el-icon) { margin-right: 2px; }
.pe-disabled-wrap .el-button + .el-button { margin-left: 0; }

.pe-body { display: grid; grid-template-columns: minmax(0, 1fr) 360px; gap: 16px; align-items: start; }
.pe-main { display: flex; flex-direction: column; gap: 16px; min-width: 0; }

.pe-flow-card { padding: 20px; }
.pe-flow { display: flex; align-items: center; gap: 8px; overflow-x: auto; padding-bottom: 4px; }
.pe-arrow { color: var(--text-muted); font-size: 18px; flex: none; }
.pe-node { display: flex; align-items: center; gap: 10px; border: 1px solid var(--border-color); border-radius: var(--radius-sm);
  background: #fff; padding: 10px 14px; flex: none; }
.pe-node-io { background: var(--bg-hover); }
.pe-node-step { cursor: pointer; min-width: 140px; transition: border-color .15s, box-shadow .15s; }
.pe-node-step:hover { border-color: var(--el-color-primary-light-5); }
.pe-node-step.active { border-color: var(--accent-purple); box-shadow: 0 0 0 2px var(--el-color-primary-light-8); }
.pe-node-title { font-weight: 600; font-size: 14px; color: var(--text-primary); white-space: nowrap; }
.pe-node-sub { font-size: 12px; color: var(--text-muted); white-space: nowrap; }
.pe-io-icon { font-size: 18px; color: var(--text-secondary); }
.pe-step-icon { font-size: 20px; color: var(--accent-purple); flex: none; }
.pe-group { border: 1.5px dashed var(--el-color-primary-light-5); border-radius: var(--radius-md); padding: 8px 10px 10px;
  background: var(--el-color-primary-light-9); flex: none; }
.pe-group-1 { border-color: #c4b5fd; background: #f5f3ff; }
.pe-group-path {
  margin-left: 8px;
  font-weight: normal;
  opacity: 0.7;
}
.pe-group-label { display: flex; align-items: center; gap: 4px; font-size: 12px; color: var(--accent-purple); margin-bottom: 8px; }
.pe-group-steps { display: flex; align-items: center; gap: 8px; }
.pe-input-preview { margin-top: 6px; max-height: 220px; overflow: auto; }
.pe-legacy { margin-bottom: 8px; }
.pe-override { margin-bottom: 16px; }
.pe-override :deep(.el-collapse-item__header) { font-size: 13px; color: var(--text-secondary); }
.field-hint .link { color: var(--accent-purple); cursor: pointer; }
.pe-flow-toolbar { display: flex; align-items: center; gap: 8px; margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--border-color-light); }

.pe-stage-area { display: grid; grid-template-columns: 230px minmax(0, 1fr); gap: 16px; align-items: start; }
.pe-stage-list { padding: 16px; }
.pe-section-title { font-weight: 600; margin-bottom: 12px; }
.pe-stage-item { display: flex; align-items: center; gap: 10px; padding: 10px; border-radius: var(--radius-sm); cursor: pointer; margin-bottom: 4px; }
.pe-stage-item:hover { background: var(--bg-hover); }
.pe-stage-item.active { background: var(--el-color-primary-light-9); }
.pe-stage-text { flex: 1; min-width: 0; }
.pe-stage-name { font-weight: 600; font-size: 14px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.pe-more { cursor: pointer; color: var(--text-muted); transform: rotate(90deg); }
.pe-add-full { width: 100%; margin-top: 8px; }
.pe-add-btn { width: 100%; border-style: dashed; }

.pe-stage-config { padding: 16px 20px; }
.pe-config-title { display: flex; align-items: center; gap: 8px; font-size: 16px; font-weight: 600; margin-bottom: 4px; }
.pe-form-grid { display: grid; grid-template-columns: 1fr 1fr; column-gap: 16px; }
.pe-form-grid .span-2 { grid-column: span 2; }
.pe-info-box { background: #eff6ff; border: 1px solid #bfdbfe; border-radius: var(--radius-sm); padding: 12px 14px;
  font-size: 13px; color: var(--text-secondary); line-height: 1.6; }
.pe-info-title { display: flex; align-items: center; gap: 6px; color: var(--accent-blue); font-weight: 600; margin-bottom: 4px; }
.pe-input-row { display: flex; align-items: center; gap: 8px; width: 100%; margin-bottom: 8px; }
.pe-port { width: 110px; flex: none; }
.pe-port-kind { width: 150px; flex: none; }
.req { color: var(--danger); margin-left: 2px; }
.pe-yaml { margin: 0; white-space: pre-wrap; line-height: 1.5; background: var(--bg-hover); border-radius: 6px; padding: 8px 10px; width: 100%; }

.pe-side { padding: 12px 16px 16px; position: sticky; top: 12px; }
.pe-side-title { font-weight: 600; margin-bottom: 4px; }
.pe-side-sub { font-size: 13px; font-weight: 600; color: var(--text-secondary); margin: 12px 0 6px; }
.pe-side-text { line-height: 1.6; }
.pe-preview { margin: 0; max-height: 520px; overflow: auto; background: #0f172a; color: #e2e8f0; border-radius: 8px; padding: 10px 12px; white-space: pre; }
.pe-debug-placeholder { border-top: 1px solid var(--border-color-light); margin-top: 14px; padding-top: 4px; }
.pe-progress { display: flex; gap: 16px; flex-wrap: wrap; margin-bottom: 8px; }
.pe-progress-item { display: flex; align-items: center; gap: 6px; color: var(--text-muted); }
.pe-progress-dot { width: 10px; height: 10px; border-radius: 50%; border: 2px solid var(--border-color); }

.muted { color: var(--text-muted); }
.small { font-size: 12px; }
.flex-1 { flex: 1; }
.field-hint { font-size: 12px; color: var(--text-muted); margin-top: 4px; line-height: 1.5; }
.mono { font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace); font-size: 12px; }
.mono-input :deep(textarea) { font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace); font-size: 12px; }
.pe-form :deep(.el-form-item) { margin-bottom: 16px; }
</style>

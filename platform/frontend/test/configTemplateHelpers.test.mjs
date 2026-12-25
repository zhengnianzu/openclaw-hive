import test from 'node:test'
import assert from 'node:assert/strict'

import {
  PRESET_TEMPLATE_TAGS,
  NODE_RUN_MODE_IMAGE_ENTRYPOINT,
  NODE_RUN_MODE_CODE_REPO,
  createEmptyPipelineNode,
  createEmptyTemplateForm,
  movePipelineNode,
  hydrateTemplateToForm,
  buildTemplateSavePayload,
  hasActiveQcConfig,
  summarizeTemplate,
  inferNodeRunMode,
  inspectRegisteredImageState,
  inspectRegisteredCodeRepoState,
  formatRegisteredCodeRepoSummary,
  getNodeAdvancedOverrides,
  extractReleaseTagFromRepoBranch,
} from '../src/utils/configTemplateHelpers.js'

test('movePipelineNode reorders nodes and refreshes order index', () => {
  const n0 = createEmptyPipelineNode(0, { node_id: 'step-a', name: '步骤A' })
  const n1 = createEmptyPipelineNode(1, { node_id: 'step-b', name: '步骤B' })
  const n2 = createEmptyPipelineNode(2, { node_id: 'step-c', name: '步骤C' })

  const moved = movePipelineNode([n0, n1, n2], 2, -1)
  assert.deepEqual(
    moved.map((n) => [n.node_id, n.order]),
    [['step-a', 0], ['step-c', 1], ['step-b', 2]],
  )
})

test('buildTemplateSavePayload builds 5-category payload and validates node/qc rules', () => {
  const form = createEmptyTemplateForm()
  form.name = '前端多节点模板'
  form.harness_type = 'dsh'
  form.tags = ['前端', '搜索', '前端']
  form.qc_config = {
    enabled: true,
    repo_url: 'https://git.example.com/team/general-agent.git',
    tag: 'release-20261221-qc',
    subdir: 'modules/03-trajectory-qa/qc_scripts',
    entrypoint: '',
    require_release_tag: true,
  }
  form.model_config = {
    main: { model_name: 'GLM-53_agent_256K', url: 'http://m/v1', invite_code: 'self_host' },
    evaluator: { model_name: 'deepseek-v4.1-flash', url: 'http://e/', invite_code: 'eval_c' },
    user: { model_name: 'gemini-3.5-flash', url: 'http://u/v1', invite_code: 'user_c' },
  }
  form.pipeline_config.nodes = [
    createEmptyPipelineNode(0, {
      node_id: 'stage-1',
      name: '阶段1',
      image: 'img:v1',
      entrypoint: 'python3 run1.py',
    }),
    createEmptyPipelineNode(1, {
      node_id: 'stage-2',
      name: '阶段2',
      image: 'img:v2',
      entrypoint: 'python3 run2.py',
      has_qc_override: true,
      qc_override: {
        enabled: true,
        repo_url: 'https://git.example/qc2.git',
        tag: 'v2.0.0',
        subdir: '',
        entrypoint: 'main.py',
        require_release_tag: false,
      },
    }),
  ]

  const { payload, error } = buildTemplateSavePayload(form, [])
  assert.equal(error, '')
  assert.equal(payload.pipeline_config.enabled, true)
  assert.equal(payload.pipeline_config.nodes.length, 2)
  assert.equal(payload.pipeline_config.nodes[1].qc_override.tag, 'v2.0.0')
  assert.deepEqual(payload.tags, ['前端', '搜索'])
  assert.equal(payload.model_id, 'GLM-53_agent_256K')
  assert.equal(payload.model_config.evaluator.invite_code, 'eval_c')

  // Reject incomplete qc_config
  form.qc_config.tag = ''
  const bad = buildTemplateSavePayload(form, [])
  assert.ok(bad.error.includes('tag'))
})

test('hydrateTemplateToForm and summarizeTemplate handle legacy & multi-node templates', () => {
  const hydrated = hydrateTemplateToForm({
    id: 7,
    name: '兼容模板',
    harness_type: 'openclaw',
    model_id: 'glm-old',
    model_base_url: 'http://old/v1',
    invite_code: 'pangu',
    tags: ['金融'],
    qc_config: { enabled: true, repo_url: 'https://git.example/qc.git', tag: 'release-1' },
    pipeline_config: {
      enabled: true,
      nodes: [
        { node_id: 'n1', image: 'i1' },
        { node_id: 'n2', image: 'i2' },
      ],
    },
  })
  assert.equal(hydrated.model_config.main.model_name, 'glm-old')
  assert.equal(hydrated.pipeline_config.nodes.length, 2)

  const sum = summarizeTemplate(hydrated)
  assert.equal(sum.isMultiNode, true)
  assert.equal(sum.routesToChain, true)
  assert.equal(sum.hasQc, true)
  assert.deepEqual(sum.tags, ['金融'])
  assert.ok(PRESET_TEMPLATE_TAGS.includes('前端'))
})

test('TEAM-283 summarizeTemplate detects 0~1 node single-stage QC chains vs plain single-instance', () => {
  const zeroWithQc = summarizeTemplate({
    pipeline_config: { enabled: false, nodes: [] },
    qc_config: { enabled: true, repo_url: 'https://git.example/qc.git', tag: 'release-qc-v1' },
  })
  assert.equal(zeroWithQc.isMultiNode, false)
  assert.equal(zeroWithQc.isSingleStageQcChain, true)
  assert.equal(zeroWithQc.routesToChain, true)
  assert.equal(zeroWithQc.chainRouteMode, 'single_stage_qc_chain')
  assert.ok(zeroWithQc.engineLabel.includes('单阶段流式链'))
  assert.ok(zeroWithQc.routeHint.includes('/api/chains'))

  const oneWithOverride = summarizeTemplate({
    pipeline_config: {
      enabled: false,
      nodes: [
        {
          node_id: 'n1',
          qc_override: { enabled: true, repo_url: 'https://git.example/ov.git', tag: 'release-ov-1' },
        },
      ],
    },
    qc_config: {},
  })
  assert.equal(oneWithOverride.isSingleStageQcChain, true)
  assert.equal(oneWithOverride.routesToChain, true)
  assert.ok(oneWithOverride.qcLabel.includes('节点覆写'))

  const zeroNoQc = summarizeTemplate({
    pipeline_config: { enabled: false, nodes: [] },
    qc_config: {},
  })
  assert.equal(zeroNoQc.isSingleStageQcChain, false)
  assert.equal(zeroNoQc.routesToChain, false)
  assert.equal(zeroNoQc.engineLabel, '单实例批跑')

  const disabledQc = summarizeTemplate({
    pipeline_config: { enabled: false, nodes: [] },
    qc_config: { enabled: false, repo_url: 'https://git.example/qc.git', tag: 'release-qc-v1' },
  })
  assert.equal(disabledQc.isSingleStageQcChain, false)
  assert.equal(disabledQc.routesToChain, false)
  assert.equal(hasActiveQcConfig({ enabled: true, repo_url: 'https://git.example/qc.git', tag: '' }), false)
})

test('TEAM-286 archive_config, extended QC toggles, 4-role model_config & node chain params round-trip', () => {
  const form = createEmptyTemplateForm()
  form.name = 'TEAM-286 统一模板'
  form.harness_type = 'dsh'
  form.pipeline_config.runner_mode = 'hive_sandbox'
  form.pipeline_config.specialty = 'frontend'
  form.pipeline_config.nodes = [
    createEmptyPipelineNode(0, {
      node_id: 'stage-1',
      name: '生产与质检',
      execution_mode: 'produce_and_verify',
      harness_type: 'lego',
      timeout_seconds: 7200,
      produce_driver: 'lego',
      obs_upload_mode: 'required',
      sandbox_config_id: 5,
    }),
  ]
  form.qc_config = {
    enabled: true,
    repo_url: 'https://git.example.com/team/general-agent.git',
    tag: 'release-20261217',
    subdir: 'modules/03-trajectory-qa/qc_scripts',
    entrypoint: '',
    qc_pipeline: 'oc_qc_v1118',
    require_release_tag: false,
    enable_rules: true,
    enable_model_qc: true,
    enable_step_mask: true,
    enable_format_filter: true,
    frontend: true,
    workers: 6,
    min_turns: 2,
  }
  form.archive_config = {
    enabled: true,
    mode: 'auto_streaming',
    target_obs_path: 'obs://rl-agentdata/archive/team286_tpl',
    micro_batch_size: 16,
    allow_override_at_archive: true,
    upload_to_obs: true,
  }
  form.model_config.qc = {
    model_name: 'qc-judge-v2',
    url: 'http://qc/v1',
    invite_code: 'qc_inv',
    secret_ref: 'env:QC_KEY',
  }
  form.harness_config.timeout_seconds = 18000
  form.harness_config.produce_driver = 'dsh'
  form.harness_config.obs_upload_mode = 'best_effort'

  const { payload, error } = buildTemplateSavePayload(form, [])
  assert.equal(error, '')
  assert.equal(payload.pipeline_config.runner_mode, 'hive_sandbox')
  assert.equal(payload.pipeline_config.specialty, 'frontend')
  assert.equal(payload.pipeline_config.nodes[0].timeout_seconds, 7200)
  assert.equal(payload.pipeline_config.nodes[0].produce_driver, 'lego')
  assert.equal(payload.pipeline_config.nodes[0].obs_upload_mode, 'required')
  assert.equal(payload.qc_config.workers, 6)
  assert.equal(payload.qc_config.min_turns, 2)
  assert.equal(payload.qc_config.qc_pipeline, 'oc_qc_v1118')
  assert.equal(payload.archive_config.enabled, true)
  assert.equal(payload.archive_config.mode, 'auto_streaming')
  assert.equal(payload.archive_config.micro_batch_size, 16)
  assert.equal(payload.archive_config.target_obs_path, 'obs://rl-agentdata/archive/team286_tpl')
  assert.equal(payload.model_config.qc.secret_ref, 'env:QC_KEY')
  assert.equal(payload.harness_config.timeout_seconds, 18000)

  const hydrated = hydrateTemplateToForm(payload)
  assert.equal(hydrated.archive_config.micro_batch_size, 16)
  assert.equal(hydrated.qc_config.workers, 6)
  assert.equal(hydrated.model_config.qc.model_name, 'qc-judge-v2')
  assert.equal(hydrated.pipeline_config.nodes[0].timeout_seconds, 7200)

  const summary = summarizeTemplate(payload)
  assert.equal(summary.archiveEnabled, true)
  assert.match(summary.archiveLabel, /自动流式/)
  assert.equal(summary.runnerMode, 'hive_sandbox')
  assert.ok(summary.qcFlags.includes('模型质检'))
  assert.ok(summary.qcFlags.includes('前端渲染'))

  form.archive_config.target_obs_path = 'obs://rl-agentdata/archive/../evil'
  const bad = buildTemplateSavePayload(form, [])
  assert.equal(bad.payload, null)
  assert.match(bad.error, /路径穿越/)
})

// ==================== TEAM-338 Plan B Tests ====================

const MOCK_IMAGES = [
  {
    id: 1,
    name: 'multiharness-dsh',
    address: 'swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.12.01',
    os: 'linux',
    enabled: true,
    harness_types: ['dsh', 'openclaw'],
    defaults: ['dsh'],
  },
  {
    id: 2,
    name: 'legacy-disabled-img',
    address: 'swr.cn-east-4.myhuaweicloud.com/rl_team/old:v0',
    os: 'linux',
    enabled: false,
    harness_types: ['openclaw'],
    defaults: [],
  },
]

const MOCK_CODE_REPOS = [
  {
    id: 10,
    name: 'openclaw-task',
    version: 'release-20261223',
    source_type: 'git',
    repo_url: 'https://git.example.com/team/general-agent.git',
    branch: 'refs/tags/release-20261223',
    subdir: 'modules/02-batch-run/openclaw-task',
    main_python_file: 'harness_automation.py',
    resolved_commit: 'c64f3f95fe152dfac1d6a11ecaba35cc37b760d2',
    tag: '主线稳定版',
    is_default: true,
    enabled: true,
  },
  {
    id: 11,
    name: 'openclaw-task',
    version: 'develop',
    source_type: 'git',
    repo_url: 'https://git.example.com/team/general-agent.git',
    branch: 'develop',
    subdir: 'modules/02-batch-run/openclaw-task',
    main_python_file: 'harness_automation.py',
    resolved_commit: '4997777e1234',
    tag: '开发',
    is_default: false,
    enabled: true,
  },
  {
    id: 12,
    name: 'obs-bundle',
    version: 'v261201',
    source_type: 'obs',
    obs_path: 'obs://rl-agentdata/code/openclaw-task/v261201/',
    main_python_file: 'run_obs.py',
    is_default: false,
    enabled: true,
  },
  {
    id: 13,
    name: 'deprecated-repo',
    version: 'v0',
    source_type: 'git',
    repo_url: 'https://git.example.com/team/old.git',
    branch: 'main',
    main_python_file: 'old.py',
    is_default: false,
    enabled: false,
  },
]

test('TEAM-338 inferNodeRunMode & hydrateTemplateToForm classify image_entrypoint, code_repo, legacy_raw and mixed conflict', () => {
  // 1. Plain image + entrypoint -> image_entrypoint
  const infA = inferNodeRunMode({ image: MOCK_IMAGES[0].address, entrypoint: 'harness_automation.py', code: {} })
  assert.equal(infA.runMode, NODE_RUN_MODE_IMAGE_ENTRYPOINT)
  assert.equal(infA.hasLegacyMixedConflict, false)
  assert.equal(infA.hasLegacyRaw, false)

  // 2. Registered code_repo_id only -> code_repo
  const infB = inferNodeRunMode({ image: MOCK_IMAGES[0].address, entrypoint: '', code: { code_repo_id: 10 } })
  assert.equal(infB.runMode, NODE_RUN_MODE_CODE_REPO)
  assert.equal(infB.hasLegacyMixedConflict, false)
  assert.equal(infB.hasLegacyRaw, false)

  // 3. Built-in default general-agent legacy row: BOTH bare git code AND entrypoint -> code_repo + mixed conflict
  const hydratedMixed = hydrateTemplateToForm({
    id: 1,
    name: '默认配置模板（general-agent）',
    harness_type: 'dsh',
    image_name: 'swr.cn-east-4.myhuaweicloud.com/rl_team/unregistered:legacy',
    pipeline_config: {
      enabled: true,
      nodes: [
        {
          node_id: 'stage-1-produce',
          name: '阶段 1',
          image: 'swr.cn-east-4.myhuaweicloud.com/rl_team/unregistered:legacy',
          code: {
            source_type: 'git',
            repo_url: 'https://git.example.com/team/general-agent.git',
            tag: 'release-20261217',
            subdir: 'modules/02-batch-run/openclaw-task',
            require_release_tag: false,
          },
          entrypoint: 'harness_automation.py',
        },
      ],
    },
  })
  const node0 = hydratedMixed.pipeline_config.nodes[0]
  assert.equal(node0.run_mode, NODE_RUN_MODE_CODE_REPO)
  assert.equal(node0.legacy_mixed_conflict, true)
  assert.equal(node0.legacy_mixed_entrypoint, 'harness_automation.py')
  // Draft entrypoint preserved so switching to image_entrypoint keeps original entry
  assert.equal(node0.entrypoint, 'harness_automation.py')
  // Legacy raw code kept in read-only legacy_code; code.subdir stays clean for future migration
  assert.equal(node0.code.code_repo_id, null)
  assert.equal(node0.code.subdir, '')
  assert.equal(node0.legacy_code.repo_url, 'https://git.example.com/team/general-agent.git')
  assert.equal(node0.legacy_code.tag, 'release-20261217')
  assert.equal(node0.legacy_code.subdir, 'modules/02-batch-run/openclaw-task')
})

test('TEAM-338 buildTemplateSavePayload enforces strict mutual exclusion between Mode A and Mode B', () => {
  // Mode A: image_entrypoint strictly clears ALL code fields even if UI draft holds code_repo_id / bare git
  const formA = createEmptyTemplateForm()
  formA.name = '模式A-镜像内置入口'
  const nodeA = createEmptyPipelineNode(0, {
    node_id: 'stage-img',
    image: MOCK_IMAGES[0].address,
    entrypoint: 'python3 builtin_entry.py',
    code: {
      source_type: 'git',
      code_repo_id: 10,
      repo_url: 'https://git.example.com/team/general-agent.git',
      tag: 'release-20261223',
      branch: 'develop',
      subdir: 'dirty/subdir',
      require_release_tag: true,
    },
    run_mode: NODE_RUN_MODE_IMAGE_ENTRYPOINT,
  })
  formA.pipeline_config.nodes = [nodeA]

  const resA = buildTemplateSavePayload(formA, [], { codeRepoList: MOCK_CODE_REPOS })
  assert.equal(resA.error, '')
  assert.equal(resA.payload.pipeline_config.nodes[0].entrypoint, 'python3 builtin_entry.py')
  assert.deepEqual(resA.payload.pipeline_config.nodes[0].code, {})

  // Mode B: code_repo strictly clears entrypoint AND strips legacy bare repo_url/branch when code_repo_id is chosen
  const formB = createEmptyTemplateForm()
  formB.name = '模式B-挂载已登记代码仓'
  const nodeB = createEmptyPipelineNode(0, {
    node_id: 'stage-repo',
    image: MOCK_IMAGES[0].address,
    entrypoint: 'should_be_cleared.py',
    code: {
      code_repo_id: 11,
      repo_url: 'https://stale.example/old.git',
      branch: 'stale-branch',
      subdir: '',
      require_release_tag: false,
    },
    legacy_code: {
      source_type: 'git',
      repo_url: 'https://stale.example/old.git',
      tag: 'release-old',
      subdir: 'old/sub',
      require_release_tag: false,
    },
    run_mode: NODE_RUN_MODE_CODE_REPO,
  })
  formB.pipeline_config.nodes = [nodeB]

  const resB = buildTemplateSavePayload(formB, [], { codeRepoList: MOCK_CODE_REPOS })
  assert.equal(resB.error, '')
  assert.equal(resB.payload.pipeline_config.nodes[0].entrypoint, '')
  assert.deepEqual(resB.payload.pipeline_config.nodes[0].code, {
    source_type: 'git',
    code_repo_id: 11,
    require_release_tag: false,
  })

  // Mode B with OBS registered repo sets source_type=obs and rejects require_release_tag=true
  nodeB.code.code_repo_id = 12
  nodeB.code.require_release_tag = false
  const resObs = buildTemplateSavePayload(formB, [], { codeRepoList: MOCK_CODE_REPOS })
  assert.equal(resObs.error, '')
  assert.deepEqual(resObs.payload.pipeline_config.nodes[0].code, {
    source_type: 'obs',
    code_repo_id: 12,
    require_release_tag: false,
  })

  nodeB.code.require_release_tag = true
  const resObsStrict = buildTemplateSavePayload(formB, [], { codeRepoList: MOCK_CODE_REPOS })
  assert.equal(resObsStrict.payload, null)
  assert.match(resObsStrict.error, /OBS/)

  // Mode B with release-tag pinned Git repo + require_release_tag=true emits backend-valid tag & release_tag
  nodeB.code.code_repo_id = 10
  nodeB.code.require_release_tag = true
  nodeB.code.subdir = 'custom/override'
  const resTagOk = buildTemplateSavePayload(formB, [], { codeRepoList: MOCK_CODE_REPOS })
  assert.equal(resTagOk.error, '')
  assert.deepEqual(resTagOk.payload.pipeline_config.nodes[0].code, {
    source_type: 'git',
    code_repo_id: 10,
    subdir: 'custom/override',
    tag: 'release-20261223',
    release_tag: 'release-20261223',
    require_release_tag: true,
  })

  // Mode B with branch-only Git repo (develop) + require_release_tag=true returns friendly validation error
  nodeB.code.code_repo_id = 11
  nodeB.code.require_release_tag = true
  const resBranchStrict = buildTemplateSavePayload(formB, [], { codeRepoList: MOCK_CODE_REPOS })
  assert.equal(resBranchStrict.payload, null)
  assert.match(resBranchStrict.error, /release-tag/)

  // Mode B with neither code_repo_id nor legacy_code returns validation error
  const formEmptyRepo = createEmptyTemplateForm()
  formEmptyRepo.name = '未选代码仓校验'
  const emptyRepoNode = createEmptyPipelineNode(0, { run_mode: NODE_RUN_MODE_CODE_REPO })
  formEmptyRepo.pipeline_config.nodes = [emptyRepoNode]
  const resMissingRepo = buildTemplateSavePayload(formEmptyRepo, [], { codeRepoList: MOCK_CODE_REPOS })
  assert.equal(resMissingRepo.payload, null)
  assert.match(resMissingRepo.error, /已登记代码仓/)
})

test('TEAM-338 legacy raw code template preserves code safely when saved without migrating and cleans cleanly upon migration or mode switch', () => {
  const legacyRow = {
    id: 1,
    name: '历史裸配模板',
    harness_type: 'dsh',
    image_name: 'swr.example/unregistered:v1',
    pipeline_config: {
      enabled: true,
      nodes: [
        {
          node_id: 'stage-1',
          image: 'swr.example/unregistered:v1',
          code: {
            source_type: 'git',
            repo_url: 'https://git.example.com/team/general-agent.git',
            tag: 'release-20261217',
            subdir: 'modules/02-batch-run/openclaw-task',
            require_release_tag: false,
          },
          entrypoint: 'harness_automation.py',
        },
      ],
    },
  }

  // Case 1: Open and save untouched (e.g., only edit description) -> preserves legacy raw code, clears conflicting entrypoint, preserves legacy image
  const formKeep = hydrateTemplateToForm(legacyRow)
  formKeep.description = '仅修改备注'
  const savedKeep = buildTemplateSavePayload(formKeep, [], { codeRepoList: MOCK_CODE_REPOS })
  assert.equal(savedKeep.error, '')
  assert.equal(savedKeep.payload.image_name, 'swr.example/unregistered:v1')
  assert.equal(savedKeep.payload.pipeline_config.nodes[0].image, 'swr.example/unregistered:v1')
  assert.equal(savedKeep.payload.pipeline_config.nodes[0].entrypoint, '')
  assert.equal(savedKeep.payload.pipeline_config.nodes[0].code.repo_url, 'https://git.example.com/team/general-agent.git')
  assert.equal(savedKeep.payload.pipeline_config.nodes[0].code.tag, 'release-20261217')
  assert.equal(savedKeep.payload.pipeline_config.nodes[0].code.subdir, 'modules/02-batch-run/openclaw-task')

  // Case 2: Migrate by selecting registered code_repo_id -> replaces bare git & does NOT leak legacy subdir
  const formMigrate = hydrateTemplateToForm(legacyRow)
  formMigrate.pipeline_config.nodes[0].code.code_repo_id = 10
  const savedMigrate = buildTemplateSavePayload(formMigrate, [], { codeRepoList: MOCK_CODE_REPOS })
  assert.equal(savedMigrate.error, '')
  assert.deepEqual(savedMigrate.payload.pipeline_config.nodes[0].code, {
    source_type: 'git',
    code_repo_id: 10,
    require_release_tag: false,
  })
  assert.equal(savedMigrate.payload.pipeline_config.nodes[0].entrypoint, '')

  // Case 3: Switch mode to image_entrypoint -> keeps original entrypoint and empties code completely
  const formFlip = hydrateTemplateToForm(legacyRow)
  formFlip.pipeline_config.nodes[0].run_mode = NODE_RUN_MODE_IMAGE_ENTRYPOINT
  const savedFlip = buildTemplateSavePayload(formFlip, [], { codeRepoList: MOCK_CODE_REPOS })
  assert.equal(savedFlip.error, '')
  assert.equal(savedFlip.payload.pipeline_config.nodes[0].entrypoint, 'harness_automation.py')
  assert.deepEqual(savedFlip.payload.pipeline_config.nodes[0].code, {})
})

test('TEAM-338 inspectRegisteredImageState & inspectRegisteredCodeRepoState cover all registered/disabled/missing/legacy states', () => {
  // Image states
  assert.equal(inspectRegisteredImageState('', MOCK_IMAGES).kind, 'empty')
  assert.equal(inspectRegisteredImageState(MOCK_IMAGES[0].address, MOCK_IMAGES).kind, 'registered_enabled')
  const disabledImg = inspectRegisteredImageState(MOCK_IMAGES[1].address, MOCK_IMAGES)
  assert.equal(disabledImg.kind, 'registered_disabled')
  assert.match(disabledImg.warning, /停用/)
  assert.equal(inspectRegisteredImageState('swr/unknown:1', MOCK_IMAGES, { loaded: false }).kind, 'loading')
  const legacyImg = inspectRegisteredImageState('swr/unknown:1', MOCK_IMAGES, { loaded: true })
  assert.equal(legacyImg.kind, 'unregistered_legacy')
  assert.match(legacyImg.warning, /历史未登记镜像/)

  // Code repo states
  assert.equal(inspectRegisteredCodeRepoState(null, MOCK_CODE_REPOS).kind, 'empty')
  const regTag = inspectRegisteredCodeRepoState({ code_repo_id: 10 }, MOCK_CODE_REPOS)
  assert.equal(regTag.kind, 'registered_enabled')
  assert.equal(regTag.canRequireReleaseTag, true)
  assert.equal(regTag.releaseTagCandidate, 'release-20261223')
  assert.equal(regTag.summary.shortCommit, 'c64f3f95')
  assert.equal(regTag.summary.entrypointDisplay, 'harness_automation.py')

  const regBranch = inspectRegisteredCodeRepoState({ code_repo_id: 11 }, MOCK_CODE_REPOS)
  assert.equal(regBranch.kind, 'registered_enabled')
  assert.equal(regBranch.canRequireReleaseTag, false)

  const regObs = inspectRegisteredCodeRepoState({ code_repo_id: 12 }, MOCK_CODE_REPOS)
  assert.equal(regObs.kind, 'registered_enabled')
  assert.equal(regObs.summary.sourceType, 'obs')
  assert.equal(regObs.summary.locationLabel, 'OBS 路径')
  assert.equal(regObs.canRequireReleaseTag, false)

  const regDisabled = inspectRegisteredCodeRepoState({ code_repo_id: 13 }, MOCK_CODE_REPOS)
  assert.equal(regDisabled.kind, 'registered_disabled')
  assert.match(regDisabled.warning, /停用/)

  const regMissing = inspectRegisteredCodeRepoState({ code_repo_id: 999 }, MOCK_CODE_REPOS, { loaded: true })
  assert.equal(regMissing.kind, 'registered_missing')
  assert.match(regMissing.warning, /#999/)

  const legacyRaw = inspectRegisteredCodeRepoState(
    { code_repo_id: null },
    MOCK_CODE_REPOS,
    { legacyCode: { source_type: 'git', repo_url: 'https://git.example/a.git', tag: 'release-1' } },
  )
  assert.equal(legacyRaw.kind, 'legacy_raw')
  assert.equal(legacyRaw.legacySnapshot.repo_url, 'https://git.example/a.git')

  // Release tag extractor edge cases
  assert.equal(extractReleaseTagFromRepoBranch('refs/tags/release-20261223'), 'release-20261223')
  assert.equal(extractReleaseTagFromRepoBranch('v1.2.3'), 'v1.2.3')
  assert.equal(extractReleaseTagFromRepoBranch('refs/heads/release-20261223'), '')
  assert.equal(extractReleaseTagFromRepoBranch('develop'), '')

  // Summary formatter null guard
  assert.equal(formatRegisteredCodeRepoSummary(null), null)
})

test('TEAM-338 getNodeAdvancedOverrides detects default vs overridden secondary parameters', () => {
  const defaultNode = createEmptyPipelineNode(0)
  const defSummary = getNodeAdvancedOverrides(defaultNode, MOCK_CODE_REPOS)
  assert.equal(defSummary.hasOverrides, false)
  assert.equal(defSummary.count, 0)

  const customNode = createEmptyPipelineNode(0, {
    harness_type: 'dsh',
    queue_id: 'q-prod',
    sandbox_config_id: 3,
    max_concurrency: 16,
    timeout_seconds: 7200,
    produce_driver: 'dsh',
    obs_upload_mode: 'required',
    has_qc_override: true,
    run_mode: NODE_RUN_MODE_CODE_REPO,
    code: {
      code_repo_id: 10,
      subdir: 'custom/sub',
      require_release_tag: true,
    },
  })
  const customSummary = getNodeAdvancedOverrides(customNode, MOCK_CODE_REPOS)
  assert.equal(customSummary.hasOverrides, true)
  assert.equal(customSummary.count, 10)
  assert.ok(customSummary.items.some((s) => s.includes('Harness: dsh')))
  assert.ok(customSummary.items.some((s) => s.includes('队列: q-prod')))
  assert.ok(customSummary.items.some((s) => s.includes('并发 16')))
  assert.ok(customSummary.items.some((s) => s.includes('节点质检覆写')))
  assert.ok(customSummary.items.some((s) => s.includes('子目录覆写')))

  // Switching to image_entrypoint ignores code-only overrides (subdir / require_release_tag)
  customNode.run_mode = NODE_RUN_MODE_IMAGE_ENTRYPOINT
  const imgModeSummary = getNodeAdvancedOverrides(customNode, MOCK_CODE_REPOS)
  assert.equal(imgModeSummary.count, 8)
})

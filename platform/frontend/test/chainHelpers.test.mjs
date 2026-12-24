import test from 'node:test'
import assert from 'node:assert/strict'

import {
  DEFAULT_MAX_CHAIN_CASES,
  DEFAULT_STAGE_TIMEOUT_SECONDS,
  HARNESS_OPTIONS,
  MAX_STAGE_TIMEOUT_SECONDS,
  OBS_UPLOAD_MODE_OPTIONS,
  PRODUCE_DRIVER_OPTIONS,
  applyConfigTemplateToFullForm,
  applyRegistrationToForm,
  buildArchiveConfigPayload,
  buildArchiveTriggerPayload,
  buildChainDetailParamGroups,
  buildCreateChainPayload,
  buildFormFromChainProfile,
  buildFormFromHistoricalBatch,
  buildFullChainCreatePayload,
  buildFullChainFormFromBatch,
  buildMinimalCreateChainPayload,
  buildObsCasesPreviewPayload,
  buildPresetStages,
  buildRerunPayload,
  buildSaveProfilePayload,
  buildTemplatePreviewSummary,
  buildValidateReleaseTagPayload,
  computeChainBatchProgress,
  computeChainPermissions,
  computeFunnelSegments,
  computeQueueConcurrencyWarning,
  createDefaultArchiveConfig,
  createEmptyStage,
  createFullChainForm,
  detectPlaintextSecret,
  extractRegistrationObsPaths,
  filterAndSortChainBatches,
  formatDurationMs,
  formatQueueConcurrencyLabel,
  getErrorCodeDisplay,
  getLegoImageCompatibilityHint,
  isValidObsDirUri,
  moveStage,
  normalizeObsInputUri,
  normalizeStageToForm,
  parseCasesText,
  summarizeArchiveProgress,
  validateArchiveTargetPath,
} from '../src/utils/chainHelpers.js'

test('RBAC permissions enforce viewer read-only, operator ops, admin delete', () => {
  const v = computeChainPermissions('viewer')
  assert.equal(v.canView, true)
  assert.equal(v.readOnly, true)
  assert.equal(v.canCreate, false)
  assert.equal(v.canControl, false)
  assert.equal(v.canRerun, false)
  assert.equal(v.canArchive, false)
  assert.equal(v.canDelete, false)

  const op = computeChainPermissions('operator')
  assert.equal(op.readOnly, false)
  assert.equal(op.canCreate, true)
  assert.equal(op.canControl, true)
  assert.equal(op.canRerun, true)
  assert.equal(op.canArchive, true)
  assert.equal(op.canDelete, false)

  const adm = computeChainPermissions('admin')
  assert.equal(adm.canCreate, true)
  assert.equal(adm.canArchive, true)
  assert.equal(adm.canDelete, true)
})

test('parseCasesText supports JSON array, JSONL, plain case_id lines, and rejects duplicates', () => {
  const rJson = parseCasesText('[{"case_id": "c-1", "prompt": "p1"}, {"case_id": "c-2"}]')
  assert.equal(rJson.error, '')
  assert.equal(rJson.cases.length, 2)
  assert.equal(rJson.cases[0].prompt, 'p1')

  const rJsonl = parseCasesText('{"case_id": "c-a", "prompt": "hi"}\nc-b\n')
  assert.equal(rJsonl.error, '')
  assert.deepEqual(
    rJsonl.cases.map((c) => c.case_id),
    ['c-a', 'c-b'],
  )

  const rDup = parseCasesText('c-1\nc-1\n')
  assert.match(rDup.error, /重复/)

  const rBad = parseCasesText('../escape')
  assert.match(rBad.error, /非法/)
})

test('moveStage reorders stages cleanly within bounds', () => {
  const stages = buildPresetStages('three_stage_frontend')
  assert.deepEqual(
    stages.map((s) => s.node_id),
    ['stage-1-rollout', 'stage-2-fe-build', 'stage-3-fe-verify'],
  )
  const moved = moveStage(stages, 2, -1)
  assert.deepEqual(
    moved.map((s) => s.node_id),
    ['stage-1-rollout', 'stage-3-fe-verify', 'stage-2-fe-build'],
  )
  const clamped = moveStage(moved, 0, -1)
  assert.deepEqual(
    clamped.map((s) => s.node_id),
    ['stage-1-rollout', 'stage-3-fe-verify', 'stage-2-fe-build'],
  )
})

test('buildCreateChainPayload validates linear topology, heterogeneous stages, and blocks secrets', () => {
  const stages = buildPresetStages('three_stage_frontend')
  stages[0].queue_id = 'q-gen'
  stages[0].image_name = 'multiharness:dsh-v1'
  stages[0].model_slots.main = { id: 'deepseek-v3', route: 'template', secret_ref: 'env:DS_KEY' }
  stages[1].batch_code_source = {
    source_type: 'git',
    repo_url: 'https://git.example.com/team/general-agent',
    tag: 'release-1220',
    require_release_tag: true,
  }
  stages[2].verifier_code_source = {
    source_type: 'git',
    repo_url: 'https://git.example.com/team/general-agent',
    subdir: 'modules/03-trajectory-qa/qc_scripts',
    require_release_tag: false,
  }

  const ok = buildCreateChainPayload({
    name: '3阶段前端链',
    specialty: 'frontend',
    topology: 'linear',
    runner_mode: 'local_sandbox',
    auto_start: true,
    stages,
    case_input_mode: 'text',
    cases_text: '{"case_id": "case-001", "prompt": "Build landing page"}',
  })
  assert.equal(ok.error, '')
  assert.equal(ok.payload.stages.length, 3)
  assert.equal(ok.payload.stages[0].execution_mode, 'produce_and_verify')
  assert.equal(ok.payload.stages[1].execution_mode, 'produce_only')
  assert.equal(ok.payload.stages[1].verifier_config.enabled, false)
  assert.equal(ok.payload.stages[2].execution_mode, 'verify_only')
  assert.equal(ok.payload.stages[2].verifier_code_source.subdir, 'modules/03-trajectory-qa/qc_scripts')

  // Fan-in rejected in v1
  const fanIn = buildCreateChainPayload({
    name: 'fan-in',
    topology: 'fan_in',
    stages,
    case_input_mode: 'text',
    cases_text: 'case-001',
  })
  assert.match(fanIn.error, /linear/i)

  // Plaintext key blocked
  assert.ok(detectPlaintextSecret({ model_slots: { main: { api_key: 'foo' } } }))
  const leak = buildCreateChainPayload({
    name: 'leak',
    topology: 'linear',
    stages: [
      {
        ...stages[0],
        model_slots: { main: { id: 'sk-1234567890abcdef123456', route: 'template', secret_ref: '' } },
      },
    ],
    case_input_mode: 'text',
    cases_text: 'case-001',
  })
  assert.match(leak.error, /明文/)
})

test('buildRerunPayload and computeFunnelSegments produce expected structures', () => {
  const rp = buildRerunPayload({
    caseIds: ['case-002'],
    stageIndex: 0,
    onlyFailedOrRejected: true,
    continueDownstream: true,
    allowWithoutUpstreamPass: false,
  })
  assert.deepEqual(rp, {
    case_ids: ['case-002'],
    stage_index: 0,
    only_failed_or_rejected: true,
    continue_downstream: true,
    allow_without_upstream_pass: false,
  })

  const segs = computeFunnelSegments({
    total: 10,
    pass_count: 5,
    running: 1,
    queued: 0,
    reject_count: 2,
    error_count: 1,
    skipped_count: 1,
    pending: 0,
  })
  assert.deepEqual(
    segs.map((s) => [s.key, s.count]),
    [
      ['pass', 5],
      ['running', 1],
      ['reject', 2],
      ['error', 1],
      ['skipped', 1],
    ],
  )
})

test('buildValidateReleaseTagPayload builds strict pre-check request and rejects missing fields', () => {
  const missingRepo = buildValidateReleaseTagPayload({ tag: 'release-20261221' })
  assert.equal(missingRepo.payload, null)
  assert.match(missingRepo.error, /repo_url/)

  const missingRef = buildValidateReleaseTagPayload({ repo_url: 'https://git.example.com/team/general-agent.git' })
  assert.equal(missingRef.payload, null)
  assert.match(missingRef.error, /release-tag/)

  const ok = buildValidateReleaseTagPayload({
    repo_url: 'https://git.example.com/team/general-agent.git',
    tag: 'release-20261221',
    subdir: 'modules/03-trajectory-qa/qc_scripts',
  })
  assert.equal(ok.error, '')
  assert.equal(ok.payload.require_release_tag, true)
  assert.equal(ok.payload.release_tag, 'release-20261221')
  assert.equal(ok.payload.subdir, 'modules/03-trajectory-qa/qc_scripts')
})

test('chain_profiles save/apply and historical batch clone preserve stage configs without copying old batch ID/cases', () => {
  const stages = buildPresetStages('three_stage_frontend')
  stages[0].queue_id = 'q-gen'
  stages[0].image_name = 'multiharness:dsh-v2'
  stages[0].verifier_config.verifier_script_ref = 'dsh_scripts@20261112/rule_filter_v4_dsh_general.py'
  stages[0].verifier_code_source = {
    source_type: 'git',
    repo_url: 'https://git.example.com/team/general-agent.git',
    tag: 'release-20261221',
    subdir: 'modules/03-trajectory-qa/qc_scripts',
    require_release_tag: true,
  }

  const saved = buildSaveProfilePayload(
    {
      specialty: 'frontend',
      runner_mode: 'local_sandbox',
      auto_start: true,
      stages,
    },
    { name: '前端标准模板', description: '3阶段前端链', is_default: true },
  )
  assert.equal(saved.error, '')
  assert.equal(saved.payload.name, '前端标准模板')
  assert.equal(saved.payload.is_default, true)
  assert.equal(saved.payload.stages.length, 3)
  assert.equal(saved.payload.default_verifier_code_source.release_tag, 'release-20261221')

  // Apply profile back to form -> preserves existing user cases_text while filling stages/settings
  const applied = buildFormFromChainProfile(saved.payload, {
    name: '新批次',
    cases_text: 'case-custom-1\ncase-custom-2',
  })
  assert.equal(applied.specialty, 'frontend')
  assert.equal(applied.runner_mode, 'local_sandbox')
  assert.equal(applied.cases_text, 'case-custom-1\ncase-custom-2')
  assert.equal(applied.stages[0].verifier_code_source.tag, 'release-20261221')
  assert.equal(applied.stages[0].verifier_config.verifier_script_ref, 'dsh_scripts@20261112/rule_filter_v4_dsh_general.py')

  // Clone from historical batch -> NEVER copies old batch id, old obs_root, or old cases
  const cloned = buildFormFromHistoricalBatch(
    {
      id: 'Chain-20261221-009',
      name: '历史前端批次',
      description: '历史实验',
      specialty: 'frontend',
      obs_root: 'obs://bucket/chains/Chain-20261221-009',
      runner_mode: 'local_sandbox',
      registration_id: 42,
      stages: saved.payload.stages,
    },
    { cases_text: 'fresh-case-1' },
  )
  assert.equal(cloned.name, '历史前端批次-clone')
  assert.equal(cloned.obs_root, '')
  assert.equal(cloned.registration_id, null)
  assert.equal(cloned.cases_text, 'fresh-case-1')
  assert.equal(cloned.stages.length, 3)
  assert.equal(cloned.stages[0].queue_id, 'q-gen')
  assert.equal(cloned.stages[0].image_name, 'multiharness:dsh-v2')
  assert.equal(cloned.stages[0].verifier_code_source.tag, 'release-20261221')
  assert.equal(normalizeStageToForm(saved.payload.stages[0], 0).verifier_code_source.require_release_tag, true)
})

test('TEAM-279: HARNESS_OPTIONS includes lego and preserves all existing options', () => {
  for (const expected of ['dsh', 'lego', 'claude-code', 'openclaw', 'hermes', 'general']) {
    assert.ok(HARNESS_OPTIONS.includes(expected), `HARNESS_OPTIONS missing ${expected}`)
  }
  assert.ok(DEFAULT_MAX_CHAIN_CASES >= 50000)
  // TEAM-298: OpenClaw produce driver & gateway error codes
  assert.ok(PRODUCE_DRIVER_OPTIONS.some((o) => o.value === 'openclaw'))
  assert.equal(getErrorCodeDisplay('OPENCLAW_GATEWAY_START_FAILED')?.tagType, 'danger')
  assert.equal(getErrorCodeDisplay('OPENCLAW_GATEWAY_TIMEOUT')?.tagType, 'danger')
})

test('TEAM-279: OBS four-path validation, registration auto-fill, preview payload & 13620+ scale submission', () => {
  const realTaskConfigs =
    'obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/261221/261221_frontend_simulation_13620_lego_dsv41f/task_configs/'
  const realSkills = 'obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/261112/lifeStudy_frontend_skills/skills/'
  const realAgents = 'obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/src/agents3/agents'
  const realEnvs =
    'obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/261221/261221_frontend_simulation_13620_lego_dsv41f/environments'

  // Valid OBS paths
  for (const p of [realTaskConfigs, realSkills, realAgents, realEnvs]) {
    assert.equal(isValidObsDirUri(p), true, `expected valid OBS URI: ${p}`)
  }
  // Invalid OBS paths
  for (const bad of [
    '',
    'https://obs.example.com/a/b',
    'obs://s3-asset-b-hd-cce-aifm-nlp-exp',
    'obs://s3-asset-b-hd-cce-aifm-nlp-exp/',
    'obs://s3-asset-b-hd-cce-aifm-nlp-exp/a/../b',
    'obs://ak:sk@s3-asset-b-hd-cce-aifm-nlp-exp/a/b',
    'obs://s3-asset-b-hd-cce-aifm-nlp-exp/a b/c',
  ]) {
    assert.equal(isValidObsDirUri(bad), false, `expected invalid OBS URI: ${bad}`)
  }

  // Registration auto-fill
  const reg = {
    id: 7,
    name: '261221_frontend_simulation_13620_lego_dsv41f',
    task_path_obs: realTaskConfigs,
    skill_dir_obs: realSkills,
    agent_dir_obs: realAgents,
    user_folder_obs: realEnvs,
    data_total: 13620,
    harness_type: 'lego',
  }
  const extracted = extractRegistrationObsPaths(reg)
  assert.equal(extracted.task_configs_obs, realTaskConfigs)
  assert.equal(extracted.skills_obs, realSkills)
  assert.equal(extracted.agents_obs, realAgents)
  assert.equal(extracted.environments_obs, realEnvs)
  assert.equal(extracted.sample_count, 13620)

  const filled = applyRegistrationToForm({ case_input_mode: 'obs' }, reg)
  assert.equal(filled.registration_id, 7)
  assert.equal(filled.task_configs_obs, realTaskConfigs)
  assert.equal(filled.environments_obs, realEnvs)

  // Preview payload (full vs sampled)
  const prevFull = buildObsCasesPreviewPayload({
    task_configs_obs: realTaskConfigs,
    skills_obs: realSkills,
    agents_obs: realAgents,
    environments_obs: realEnvs,
    enable_sample_limit: false,
    sample_limit: 10,
  })
  assert.equal(prevFull.error, '')
  assert.equal(prevFull.payload.sample_limit, undefined)

  const prevSampled = buildObsCasesPreviewPayload({
    task_configs_obs: realTaskConfigs,
    enable_sample_limit: true,
    sample_limit: 25,
  })
  assert.equal(prevSampled.error, '')
  assert.equal(prevSampled.payload.sample_limit, 25)

  // Full 13620+ batch creation payload in 'obs' mode with lego harness
  const stages = buildPresetStages('two_stage_default')
  stages[0].harness_type = 'lego'
  stages[0].model_slots.main = { id: 'deepseek-v4.1-flash-1214', route: 'template', secret_ref: '' }

  const createObs = buildCreateChainPayload({
    name: '261221_frontend_simulation_13620_lego_dsv41f',
    specialty: 'frontend',
    topology: 'linear',
    runner_mode: 'hive_sandbox',
    auto_start: true,
    stages,
    case_input_mode: 'obs',
    registration_id: 7,
    task_configs_obs: realTaskConfigs,
    skills_obs: realSkills,
    agents_obs: realAgents,
    environments_obs: realEnvs,
    enable_sample_limit: false,
  })
  assert.equal(createObs.error, '')
  assert.equal(createObs.payload.stages[0].harness_type, 'lego')
  assert.equal(createObs.payload.task_configs_obs, realTaskConfigs)
  assert.equal(createObs.payload.dataset_obs_path, realTaskConfigs)
  assert.equal(createObs.payload.skills_obs, realSkills)
  assert.equal(createObs.payload.agents_obs, realAgents)
  assert.equal(createObs.payload.environments_obs, realEnvs)
  assert.equal(createObs.payload.registration_id, 7)
  assert.equal(createObs.payload.sample_limit, undefined)

  // Dataset mode allows 13620 (> old 500 cap)
  const createDatasetScale = buildCreateChainPayload({
    name: 'scale-dataset-13620',
    topology: 'linear',
    stages,
    case_input_mode: 'dataset',
    case_count: 13620,
  })
  assert.equal(createDatasetScale.error, '')
  assert.equal(createDatasetScale.payload.case_count, 13620)
})

test('archive target validation, config/trigger builders, and progress summarization (TEAM-280)', () => {
  // Valid paths normalized cleanly
  assert.deepEqual(
    validateArchiveTargetPath('obs://s3-asset-b-hd-cce-aifm-nlp-exp/wanyi/archive/261222/'),
    { normalized: 'obs://s3-asset-b-hd-cce-aifm-nlp-exp/wanyi/archive/261222', error: '' },
  )
  assert.deepEqual(validateArchiveTargetPath('261222/frontend_batch/'), {
    normalized: '261222/frontend_batch',
    error: '',
  })
  assert.deepEqual(validateArchiveTargetPath(''), { normalized: '', error: '' })

  // Fail-Closed rejections
  for (const bad of [
    '/etc/passwd',
    '../escape',
    'obs://my-bucket/archive/../secret',
    'obs://my-bucket/archive//empty',
    'obs://my-bucket',
    'http://example.com/a',
    'a\\b',
    'a%2e%2e/b',
  ]) {
    const r = validateArchiveTargetPath(bad)
    assert.ok(r.error, `Expected validation error for ${bad}`)
  }

  // buildArchiveConfigPayload & buildCreateChainPayload integration
  const goodCfg = buildArchiveConfigPayload({
    enabled: true,
    mode: 'auto_streaming',
    target_obs_path: 'obs://my-bucket/archive/demo/',
    micro_batch_size: 10,
    allow_override_at_archive: true,
  })
  assert.equal(goodCfg.error, '')
  assert.equal(goodCfg.config.target_obs_path, 'obs://my-bucket/archive/demo')
  assert.equal(goodCfg.config.micro_batch_size, 10)
  assert.equal(goodCfg.config.only_final_passed, true)

  const badMb = buildArchiveConfigPayload({ enabled: true, mode: 'auto_streaming', micro_batch_size: 0 })
  assert.match(badMb.error, /1\.\.5000/)

  const created = buildCreateChainPayload({
    name: 'with-archive',
    stages: buildPresetStages('two_stage_default'),
    case_input_mode: 'text',
    cases_text: 'case-001',
    archive_config: createDefaultArchiveConfig({
      enabled: true,
      mode: 'auto_streaming',
      target_obs_path: 'obs://my-bucket/archive/run1',
      micro_batch_size: 5,
    }),
  })
  assert.equal(created.error, '')
  assert.equal(created.payload.archive_config.enabled, true)
  assert.equal(created.payload.archive_config.micro_batch_size, 5)

  // Trigger payload builder with optional override
  const tDefault = buildArchiveTriggerPayload()
  assert.equal(tDefault.error, '')
  assert.equal(tDefault.payload.target_obs_path, undefined)
  assert.equal(tDefault.payload.only_final_passed, true)

  const tOverride = buildArchiveTriggerPayload({
    targetObsPath: 'obs://my-bucket/archive/custom/',
    retryFailed: true,
  })
  assert.equal(tOverride.error, '')
  assert.equal(tOverride.payload.target_obs_path, 'obs://my-bucket/archive/custom')
  assert.equal(tOverride.payload.retry_failed, true)

  const tBad = buildArchiveTriggerPayload({ targetObsPath: '../bad' })
  assert.equal(tBad.payload, null)
  assert.ok(tBad.error)

  // Progress summarization across statuses
  const sIdle = summarizeArchiveProgress({ status: 'idle', eligible_count: 3, archived_count: 0, pending_count: 3 })
  assert.equal(sIdle.label, '未归档')
  assert.equal(sIdle.actionLabel, '最终归档')
  assert.equal(sIdle.isRetry, false)

  const sPartial = summarizeArchiveProgress({
    status: 'partial',
    eligible_count: 5,
    archived_count: 3,
    pending_count: 2,
  })
  assert.equal(sPartial.label, '部分归档')
  assert.equal(sPartial.progressText, '3/5')
  assert.equal(sPartial.actionLabel, '增量归档 (+2)')

  const sFailed = summarizeArchiveProgress({
    status: 'failed',
    eligible_count: 4,
    archived_count: 0,
    failed_count: 4,
    last_error: 'obsutil timeout',
  })
  assert.equal(sFailed.label, '归档失败')
  assert.equal(sFailed.isRetry, true)
  assert.equal(sFailed.actionLabel, '重试归档')

  const sDone = summarizeArchiveProgress({ status: 'completed', eligible_count: 4, archived_count: 4, pending_count: 0 })
  assert.equal(sDone.label, '已归档')
  assert.equal(sDone.tagType, 'success')

  // Profile & historical clone preserve archive_config
  const profSaved = buildSaveProfilePayload(
    {
      specialty: 'general',
      stages: buildPresetStages('two_stage_default'),
      archive_config: {
        enabled: true,
        mode: 'auto_streaming',
        target_obs_path: 'obs://my-bucket/archive/prof_dir',
        micro_batch_size: 12,
      },
    },
    { name: '含归档模板' },
  )
  assert.equal(profSaved.error, '')
  assert.equal(profSaved.payload.archive_config.target_obs_path, 'obs://my-bucket/archive/prof_dir')

  const fromProf = buildFormFromChainProfile(profSaved.payload, {})
  assert.equal(fromProf.archive_config.enabled, true)
  assert.equal(fromProf.archive_config.micro_batch_size, 12)

  const fromHist = buildFormFromHistoricalBatch(
    {
      id: 'Chain-20261222-001',
      name: 'old',
      stages: profSaved.payload.stages,
      archive_config: profSaved.payload.archive_config,
    },
    {},
  )
  assert.equal(fromHist.obs_root, '')
  assert.equal(fromHist.archive_config.enabled, true)
  assert.equal(fromHist.archive_config.target_obs_path, 'obs://my-bucket/archive/prof_dir')
})

test('TEAM-278: produce_driver, harness_config_id (scheme=27), and obs_upload round-trip via stage_params', () => {
  assert.ok(PRODUCE_DRIVER_OPTIONS.some((o) => o.value === 'harness_automation'))
  assert.ok(OBS_UPLOAD_MODE_OPTIONS.some((o) => o.value === 'required'))

  const stages = buildPresetStages('two_stage_default')
  stages[0].harness_type = 'lego'
  stages[0].produce_driver = 'harness_automation'
  stages[0].harness_config_id = 27
  stages[0].scheme_preset = 'dsh_scheme_27'
  stages[0].obs_upload = 'required'

  const built = buildCreateChainPayload({
    name: 'TEAM-278-scheme27-stage-params',
    specialty: 'frontend',
    topology: 'linear',
    runner_mode: 'hive_sandbox',
    stages,
    case_input_mode: 'text',
    cases_text: 'case-278-1',
  })
  assert.equal(built.error, '')
  const sp = built.payload.stages[0].stage_params
  assert.equal(sp.produce_driver, 'harness_automation')
  assert.equal(sp.harness_config_id, 27)
  assert.equal(sp.scheme_preset, 'dsh_scheme_27')
  assert.equal(sp.obs_upload_mode, 'required')

  const hydrated = normalizeStageToForm(built.payload.stages[0], 0)
  assert.equal(hydrated.produce_driver, 'harness_automation')
  assert.equal(hydrated.harness_config_id, 27)
  assert.equal(hydrated.scheme_preset, 'dsh_scheme_27')
  assert.equal(hydrated.obs_upload, 'required')
})

test('TEAM-285: getLegoImageCompatibilityHint warns legacy 26.11.4 and highlights 26.12.x precompiled images', () => {
  const legacyHint = getLegoImageCompatibilityHint(
    'swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4',
    'lego',
  )
  assert.equal(legacyHint.level, 'warning')
  assert.match(legacyHint.message, /DSH_HERMES_ROOT/)
  assert.match(legacyHint.message, /26\.12\.03-dsh-subagent-2522/)

  const recHint = getLegoImageCompatibilityHint(
    'swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.12.03-dsh-subagent-2522',
    'lego',
  )
  assert.equal(recHint.level, 'success')
  assert.match(recHint.message, /预编译工具树/)

  const v9Hint = getLegoImageCompatibilityHint('multiharness:26.12.02-dsh-tools-fix-v9', 'dsh')
  assert.equal(v9Hint.level, 'success')

  const emptyHint = getLegoImageCompatibilityHint('', 'lego')
  assert.equal(emptyHint.level, 'info')
  assert.match(emptyHint.message, /26\.12\.x/)

  // Non-DSH/Lego harnesses do not receive Lego precompiled tool warnings
  assert.equal(getLegoImageCompatibilityHint('multiharness:26.11.4', 'openclaw'), null)
})

test('TEAM-287: model_slots preserves base_url (or url alias) and invite_code while blocking plaintext keys', () => {
  const stages = buildPresetStages('two_stage_default')
  stages[0].model_slots.main = {
    id: 'deepseek-v4.1-flash-1214',
    route: 'template',
    base_url: 'http://llm-gateway.example.internal:8082/v1',
    invite_code: 'self_host',
    secret_ref: '',
  }
  stages[0].model_slots.simulator = {
    id: 'deepseek-v4.1-flash-1017',
    route: 'template',
    base_url: 'http://llm-gateway.example.internal:8082/v1',
    invite_code: 'self_host',
    secret_ref: '',
  }

  const built = buildCreateChainPayload({
    name: 'TEAM-287-model-slots-roundtrip',
    specialty: 'frontend',
    topology: 'linear',
    runner_mode: 'hive_sandbox',
    stages,
    case_input_mode: 'text',
    cases_text: 'case-287-1',
  })
  assert.equal(built.error, '')
  const mainSlot = built.payload.stages[0].model_slots.main
  assert.equal(mainSlot.id, 'deepseek-v4.1-flash-1214')
  assert.equal(mainSlot.base_url, 'http://llm-gateway.example.internal:8082/v1')
  assert.equal(mainSlot.invite_code, 'self_host')
  assert.equal(built.payload.stages[0].model_slots.simulator.invite_code, 'self_host')

  // Hydrate also supports `url` alias
  const hydrated = normalizeStageToForm(
    {
      ...built.payload.stages[0],
      model_slots: {
        main: { id: 'deepseek-v4.1-flash-1214', url: 'http://llm-gateway.example.internal:8082/v1', invite_code: 'self_host' },
      },
    },
    0,
  )
  assert.equal(hydrated.model_slots.main.base_url, 'http://llm-gateway.example.internal:8082/v1')
  assert.equal(hydrated.model_slots.main.invite_code, 'self_host')

  // Plaintext sk-... in invite_code is blocked
  const badStages = buildPresetStages('two_stage_default')
  badStages[0].model_slots.main.invite_code = 'sk-1234567890abcdef1234567890'
  const bad = buildCreateChainPayload({
    name: 'TEAM-287-block-secret',
    stages: badStages,
    case_input_mode: 'text',
    cases_text: 'case-1',
  })
  assert.match(bad.error, /明文/)

  // Friendly error display metadata for MODEL_AUTH_FAILED & MODEL_KEY_GEN_FAILED
  const authDisp = getErrorCodeDisplay('MODEL_AUTH_FAILED')
  assert.equal(authDisp.tagType, 'danger')
  assert.match(authDisp.label, /401/)
  assert.match(authDisp.tip, /key_gen\.yaml/)

  const kgDisp = getErrorCodeDisplay('MODEL_KEY_GEN_FAILED')
  assert.equal(kgDisp.tagType, 'danger')
  assert.match(kgDisp.tip, /invite_code/)
  assert.equal(getErrorCodeDisplay(''), null)
})

test('TEAM-294: default stage timeout aligns with production :8087 (>4h), exposes STAGE_EXEC_TIMEOUT & claude-code driver', () => {
  assert.equal(DEFAULT_STAGE_TIMEOUT_SECONDS, 35400)
  assert.equal(MAX_STAGE_TIMEOUT_SECONDS, 36000)
  assert.ok(DEFAULT_STAGE_TIMEOUT_SECONDS > 4 * 3600)

  const st = createEmptyStage(0)
  assert.equal(st.timeout_seconds, 35400)

  const norm = normalizeStageToForm({ node_id: 's1', stage_params: {} }, 0)
  assert.equal(norm.timeout_seconds, 35400)

  const custom = normalizeStageToForm({ node_id: 's1', stage_params: { timeout_seconds: 18000 } }, 0)
  assert.equal(custom.timeout_seconds, 18000)

  const errDisp = getErrorCodeDisplay('STAGE_EXEC_TIMEOUT')
  assert.ok(errDisp)
  assert.match(errDisp.label, /超时/)
  assert.ok(PRODUCE_DRIVER_OPTIONS.some((o) => o.value === 'claude-code'))
})

test('TEAM-296: verifier_config preserves enable_format_filter and qc model slot across form round-trip', () => {
  const st = createEmptyStage(0)
  assert.equal(st.verifier_config.enable_format_filter, false)
  st.verifier_config.enable_model_qc = true
  st.verifier_config.enable_step_mask = true
  st.verifier_config.enable_format_filter = true
  st.model_slots.qc = {
    id: 'deepseek-v4.1-flash-1017',
    route: 'template',
    base_url: 'http://127.0.0.1:18555/v1',
    invite_code: 'inv_qc',
    secret_ref: 'env:QC_KEY',
  }

  const built = buildCreateChainPayload({
    name: 'TEAM-296-qc-roundtrip',
    stages: [st],
    case_input_mode: 'text',
    cases_text: 'case-296-1',
  })
  assert.equal(built.error, '')
  const vc = built.payload.stages[0].verifier_config
  assert.equal(vc.enable_model_qc, true)
  assert.equal(vc.enable_step_mask, true)
  assert.equal(vc.enable_format_filter, true)
  assert.equal(built.payload.stages[0].model_slots.qc.id, 'deepseek-v4.1-flash-1017')
  assert.equal(built.payload.stages[0].model_slots.qc.invite_code, 'inv_qc')

  const hydrated = normalizeStageToForm(built.payload.stages[0], 0)
  assert.equal(hydrated.verifier_config.enable_format_filter, true)
  assert.equal(hydrated.model_slots.qc.base_url, 'http://127.0.0.1:18555/v1')
})

test('TEAM-286: buildTemplatePreviewSummary & buildMinimalCreateChainPayload unify onto config_templates', () => {
  const sampleTpl = {
    id: 42,
    name: '前端统一模板',
    description: 'DSH + 内联质检 + 自动归档',
    harness_type: 'dsh',
    image_name: 'multiharness:26.12.03-dsh-subagent-2522',
    tags: ['前端', '代码'],
    pipeline_config: {
      enabled: true,
      topology: 'linear',
      runner_mode: 'hive_sandbox',
      specialty: 'frontend',
      nodes: [
        {
          node_id: 'stage-1',
          name: '生产+内联质检',
          order: 0,
          execution_mode: 'produce_and_verify',
          harness_type: 'lego',
          image: 'multiharness:26.12.03-dsh-subagent-2522',
          queue_id: 'q-fe',
          max_concurrency: 8,
          timeout_seconds: 7200,
          code: { tag: 'release-20261217' },
        },
        {
          node_id: 'stage-2',
          name: '独立复检',
          order: 1,
          execution_mode: 'verify_only',
          harness_type: 'dsh',
          queue_id: 'q-gen',
          max_concurrency: 4,
        },
      ],
    },
    qc_config: {
      enabled: true,
      repo_url: 'https://git.example.com/team/general-agent.git',
      tag: 'release-20261217',
      enable_rules: true,
      enable_model_qc: true,
      enable_step_mask: true,
      frontend: true,
    },
    model_config: {
      main: { model_name: 'deepseek-v4.1-flash-1214', url: 'http://m/v1', invite_code: 'self_host' },
      evaluator: { model_name: 'deepseek-v4.1-flash', url: 'http://e/', invite_code: 'eval_inv' },
      user: { model_name: 'gemini-3.5-flash', url: 'http://u/v1', invite_code: 'user_inv' },
      qc: { model_name: 'qc-v2', url: 'http://q/v1', invite_code: 'qc_inv' },
    },
    archive_config: {
      enabled: true,
      mode: 'auto_streaming',
      micro_batch_size: 16,
      target_obs_path: 'obs://rl-agentdata/archive/tpl_default',
      allow_override_at_archive: true,
      upload_to_obs: true,
    },
  }

  const preview = buildTemplatePreviewSummary(sampleTpl)
  assert.equal(preview.id, 42)
  assert.equal(preview.specialty, 'frontend')
  assert.equal(preview.runnerMode, 'hive_sandbox')
  assert.equal(preview.stages.length, 2)
  assert.equal(preview.stages[0].harnessType, 'lego')
  assert.equal(preview.stages[0].batchCodeRef, 'release-20261217')
  assert.equal(preview.stages[1].qcSource, 'template_default')
  assert.equal(preview.models.length, 4)
  assert.equal(preview.archive.enabled, true)
  assert.equal(preview.archive.mode, 'auto_streaming')
  assert.equal(preview.archive.microBatchSize, 16)

  // Legacy 0-node template still synthesizes 1 read-only stage preview
  const zeroPreview = buildTemplatePreviewSummary({
    id: 9,
    name: '旧模板',
    harness_type: 'openclaw',
    model_id: 'glm-old',
    pipeline_config: { nodes: [] },
    qc_config: {},
  })
  assert.equal(zeroPreview.synthesizedSingleStage, true)
  assert.equal(zeroPreview.stages.length, 1)
  assert.equal(zeroPreview.stages[0].executionMode, 'produce_only')

  // Minimalist payload requires config_template_id and omits raw stages / profile_id
  const missingTpl = buildMinimalCreateChainPayload({
    name: 'no-tpl',
    case_input_mode: 'text',
    cases_text: 'case-1',
  })
  assert.equal(missingTpl.payload, null)
  assert.match(missingTpl.error, /配置模板/)

  const ok = buildMinimalCreateChainPayload({
    config_template_id: 42,
    name: '极简链式任务',
    description: '验证极简表单提交',
    obs_root: 'obs://rl-agentdata/chains/min-01',
    archive_target_obs_path: 'obs://rl-agentdata/archive/min_01',
    auto_start: true,
    case_input_mode: 'obs',
    task_configs_obs: 'obs://rl-agentdata/data/task_configs/',
    skills_obs: 'obs://rl-agentdata/data/skills/',
    enable_sample_limit: true,
    sample_limit: 5,
  })
  assert.equal(ok.error, '')
  assert.equal(ok.payload.config_template_id, 42)
  assert.equal(ok.payload.name, '极简链式任务')
  assert.equal(ok.payload.obs_root, 'obs://rl-agentdata/chains/min-01')
  assert.equal(ok.payload.archive_target_obs_path, 'obs://rl-agentdata/archive/min_01')
  assert.equal(ok.payload.sample_limit, 5)
  assert.equal('stages' in ok.payload, false)
  assert.equal('profile_id' in ok.payload, false)
  assert.equal('runner_mode' in ok.payload, false)

  // summarizeArchiveProgress falls back to nested archive_config.enabled / mode
  const nestedArch = summarizeArchiveProgress({
    status: 'idle',
    eligible_count: 2,
    archived_count: 0,
    pending_count: 2,
    archive_config: { enabled: true, mode: 'manual', micro_batch_size: 10 },
  })
  assert.equal(nestedArch.enabled, true)
  assert.equal(nestedArch.mode, 'manual')
  assert.equal(nestedArch.microBatchSize, 10)
})

test('TEAM-329: optional template prefill, full multi-tab payload (with/without template), list filter & detail ParamGroups', () => {
  // 1) Relative OBS path auto-joins bucket while preserving full obs:// URIs
  assert.equal(
    normalizeObsInputUri('task_data/260520/web_configs/', 'obs://rl-agentdata/'),
    'obs://rl-agentdata/task_data/260520/web_configs',
  )
  assert.equal(
    normalizeObsInputUri('obs://custom-bkt/a/b/', 'obs://rl-agentdata/'),
    'obs://custom-bkt/a/b',
  )

  // 2) Pure full-parameter submission WITHOUT template
  const manualForm = createFullChainForm({
    name: '纯全参数多Tab任务',
    task_name: 'wanyi2612231630',
    harness_type: 'lego',
    harness_config_id: 27,
    harness_config_version_id: 265,
    concurrent_num: 32,
    case_input_mode: 'obs',
    task_configs_obs: 'task_data/261223/task_configs',
    skills_obs: 'task_data/261223/skills',
    default_skills: 'find-skills',
    model_base_url: 'http://llm-proxy.example.internal:8084',
    invite_code: 'pangu',
    model_api_type: 'anthropic-messages',
    model_id: 'claude-opus-4-7-thinking',
    max_ttl_second: 18000,
    start_index: 5,
    total_num: 100,
    image_name: 'multiharness:26.12.03-dsh-subagent-2522',
    queue_id: 'q-fe',
    suffix_api_keys: false,
    proxy_enable: true,
    runner_mode: 'hive_sandbox',
    specialty: 'frontend',
  })
  manualForm.agents[0].model = 'gemini-3-flash-preview'
  manualForm.agents[0].base_url = 'http://llm-proxy.example.internal:8084/v1'
  manualForm.agents[0].invite_code = 'pangu'

  const pureRes = buildFullChainCreatePayload(manualForm, { obsBucket: 'obs://rl-agentdata/' })
  assert.equal(pureRes.error, '')
  assert.equal('config_template_id' in pureRes.payload, false)
  assert.equal('allow_stage_overrides' in pureRes.payload, false)
  assert.equal(pureRes.payload.task_configs_obs, 'obs://rl-agentdata/task_data/261223/task_configs')
  assert.equal(pureRes.payload.skills_obs, 'obs://rl-agentdata/task_data/261223/skills')
  assert.equal(pureRes.payload.start_index, 5)
  assert.equal(pureRes.payload.sample_limit, 100)
  assert.equal(pureRes.payload.default_skills, 'find-skills')
  assert.equal(pureRes.payload.task_name, 'wanyi2612231630')
  assert.equal(pureRes.payload.stages[0].harness_type, 'lego')
  assert.equal(pureRes.payload.stages[0].max_concurrency, 32)
  assert.equal(pureRes.payload.stages[0].queue_id, 'q-fe')
  assert.equal(pureRes.payload.stages[0].model_slots.main.id, 'claude-opus-4-7-thinking')
  assert.equal(pureRes.payload.stages[0].model_slots.simulator.id, 'gemini-3-flash-preview')
  assert.equal(pureRes.payload.stages[0].stage_params.harness_config_version_id, 265)
  assert.equal(pureRes.payload.stages[0].stage_params.suffix_api_keys, false)
  assert.equal(pureRes.payload.stages[0].stage_params.proxy_enable, true)
  assert.equal(pureRes.payload.stages[0].stage_params.timeout_seconds, 17400)

  // 3) Template optional prefill -> user edits params -> submits config_template_id + allow_stage_overrides=true
  const tpl = {
    id: 88,
    name: '前端两阶段标准模板',
    harness_type: 'dsh',
    image_name: 'multiharness:26.12.03-dsh-subagent-2522',
    tags: ['前端'],
    model_config: {
      main: { model_name: 'deepseek-v4.1-flash-1214', url: 'http://m/v1', invite_code: 'self_host' },
      user: { model_name: 'gemini-3.5-flash', url: 'http://u/v1', invite_code: 'u_inv' },
      evaluator: { model_name: 'eval-model', url: 'http://e/v1', invite_code: 'e_inv' },
    },
    harness_config: { concurrent_num: 12, queue_id: 'q-gen', timeout_seconds: 7200 },
    pipeline_config: {
      enabled: true,
      runner_mode: 'hive_sandbox',
      specialty: 'frontend',
      nodes: [
        { node_id: 's1', name: '生产', order: 0, execution_mode: 'produce_only', harness_type: 'lego', max_concurrency: 12 },
        { node_id: 's2', name: '复检', order: 1, execution_mode: 'verify_only', harness_type: 'dsh', max_concurrency: 4 },
      ],
    },
    qc_config: { enabled: true, enable_rules: true, frontend: true },
    archive_config: { enabled: true, mode: 'auto_streaming', micro_batch_size: 15, target_obs_path: 'obs://rl-agentdata/archive/tpl88' },
  }

  const prefilled = applyConfigTemplateToFullForm(
    createFullChainForm({ name: '模板预填再修改', case_input_mode: 'text', cases_text: 'case-1\ncase-2' }),
    tpl,
  )
  assert.equal(prefilled.config_template_id, 88)
  assert.equal(prefilled.name, '模板预填再修改') // user name preserved
  assert.equal(prefilled.model_id, 'deepseek-v4.1-flash-1214')
  assert.equal(prefilled.agents.length, 2)
  assert.equal(prefilled.stages.length, 2)
  assert.equal(prefilled.stages[1].verifier_config.frontend, true)
  assert.equal(prefilled.archive_config.micro_batch_size, 15)

  // User edits model_id and stage concurrency after prefill
  prefilled.model_id = 'custom-edited-model'
  prefilled.stages[0].max_concurrency = 24
  const ovRes = buildFullChainCreatePayload(prefilled, { obsBucket: 'obs://rl-agentdata/' })
  assert.equal(ovRes.error, '')
  assert.equal(ovRes.payload.config_template_id, 88)
  assert.equal(ovRes.payload.allow_stage_overrides, true)
  assert.equal(ovRes.payload.stages.length, 2)
  assert.equal(ovRes.payload.stages[0].max_concurrency, 24)
  assert.equal(ovRes.payload.stages[0].model_slots.main.id, 'custom-edited-model')

  // Copy historical batch preserves multi-tab config without reusing old obs_root
  const copied = buildFullChainFormFromBatch({
    id: 'Chain-20261223-001',
    name: '历史链式批次',
    obs_root: 'obs://rl-agentdata/chains/Chain-20261223-001',
    harness_type: 'lego',
    max_concurrency: 16,
    create_params: { model_id: 'claude-opus-4-7-thinking', proxy_enable: true },
    stages: ovRes.payload.stages,
    archive_config: ovRes.payload.archive_config,
  })
  assert.equal(copied.name, '历史链式批次-copy')
  assert.equal(copied.obs_root, '')
  assert.equal(copied.model_id, 'claude-opus-4-7-thinking')
  assert.equal(copied.proxy_enable, true)

  // 4) List progress, filter & detail ParamGroups
  assert.deepEqual(
    computeChainBatchProgress({ total_cases: 10, case_counts: { completed: 6, failed: 1, rejected: 1 } }),
    { pct: 80, finished: 8, total: 10 },
  )
  const listItems = [
    { id: 'c1', seq: 11, name: 'fe-alpha', status: 'running', harness_type: 'lego', queue_id: 'q-fe', created_by: 'alice', created_at: '2026-12-23T10:00:00Z' },
    { id: 'c2', seq: 12, name: 'search-beta', status: 'completed', harness_type: 'dsh', queue_id: 'q-gen', created_by: 'bob', created_at: '2026-12-23T12:00:00Z' },
  ]
  assert.deepEqual(
    filterAndSortChainBatches(listItems, { seqSearch: '11' }).map((x) => x.id),
    ['c1'],
  )
  assert.deepEqual(
    filterAndSortChainBatches(listItems, { harnessFilter: 'dsh', statusFilter: 'completed' }).map((x) => x.id),
    ['c2'],
  )
  const groups = buildChainDetailParamGroups({
    id: 'Chain-20261223-002',
    harness_type: 'lego',
    obs_root: 'obs://rl-agentdata/chains/Chain-20261223-002',
    stages: ovRes.payload.stages,
    create_params: ovRes.payload.create_params,
    archive_config: ovRes.payload.archive_config,
  })
  assert.equal(groups.length, 6)
  assert.deepEqual(
    groups.map((g) => g.key),
    ['basic', 'obs', 'model', 'agents', 'advanced', 'stages'],
  )
})

test('TEAM-307: template node max_concurrency=1000 overrides default harness_config.concurrent_num=4 & queue cap helpers', () => {
  const tpl = {
    id: 1,
    name: '默认配置模板（general-agent）',
    harness_type: 'dsh',
    image_name: 'multiharness:26.12.07',
    harness_config: {
      harness_type: 'dsh',
      queue_id: 'prod-default-queue',
      concurrent_num: 4,
    },
    pipeline_config: {
      enabled: true,
      topology: 'linear',
      runner_mode: 'auto',
      specialty: 'general',
      nodes: [
        {
          node_id: 'stage-1-produce',
          name: '阶段 1：批跑生产与质检',
          order: 0,
          execution_mode: 'produce_and_verify',
          harness_type: 'dsh',
          queue_id: 'prod-default-queue',
          max_concurrency: 1000,
        },
      ],
    },
    qc_config: { enabled: true, enable_rules: true },
  }

  const prefilled = applyConfigTemplateToFullForm(
    createFullChainForm({ name: '1k-batch', case_input_mode: 'text', cases_text: 'case-1' }),
    tpl,
  )
  assert.equal(prefilled.concurrent_num, 1000)
  assert.equal(prefilled.stages[0].max_concurrency, 1000)

  const built = buildFullChainCreatePayload(prefilled, { obsBucket: 'obs://test-bucket/' })
  assert.equal(built.error, '')
  assert.equal(built.payload.stages[0].max_concurrency, 1000)

  // Queue cap label & warning helpers
  const qCapped = { id: 'prod-default-queue', name: '生产默认队列', max_concurrency: 128, active_concurrency: 124, enabled: true, paused: false }
  assert.match(formatQueueConcurrencyLabel(qCapped), /并发上限 128/)
  assert.match(formatQueueConcurrencyLabel(qCapped), /124\/128/)
  const warn = computeQueueConcurrencyWarning(1000, qCapped)
  assert.match(warn, /1000/)
  assert.match(warn, /128/)
  assert.equal(computeQueueConcurrencyWarning(100, qCapped), '')
  assert.equal(computeQueueConcurrencyWarning(1000, { id: 'q-unbounded', max_concurrency: null, enabled: true, paused: false }), '')
  assert.match(computeQueueConcurrencyWarning(10, { id: 'q-paused', paused: true, enabled: true }), /已暂停/)
})

test('TEAM-307 (Chain-20261223-020): async archive trigger payload, live progress summary & duration formatting', () => {
  const defTrigger = buildArchiveTriggerPayload({ targetObsPath: 'obs://my-bucket/archive/c020/' })
  assert.equal(defTrigger.error, '')
  assert.equal(defTrigger.payload.async_mode, true)
  assert.equal(defTrigger.payload.target_obs_path, 'obs://my-bucket/archive/c020')

  const syncTrigger = buildArchiveTriggerPayload({ asyncMode: false })
  assert.equal(syncTrigger.error, '')
  assert.equal(syncTrigger.payload.async_mode, false)

  const runningSummary = summarizeArchiveProgress({
    status: 'running',
    is_running: true,
    active_run_id: 'arch-123456',
    eligible_count: 323,
    archived_count: 322,
    pending_count: 1,
    failed_count: 0,
    progress: {
      archive_run_id: 'arch-123456',
      status: 'running',
      phase: 'uploading_obs',
      phase_label: '上传归档文件至 OBS',
      percent: 87,
      processed_cases: 323,
      total_cases: 323,
      written_files: 7,
      total_files: 7,
      uploaded_files: 3,
      total_upload_files: 7,
      current_file: 'archive.jsonl',
      message: '正在上传归档文件至 OBS (3/7): archive.jsonl',
      elapsed_ms: 51400,
    },
  })
  assert.equal(runningSummary.isRunning, true)
  assert.equal(runningSummary.isRetry, false)
  assert.equal(runningSummary.actionLabel, '归档执行中…')
  assert.equal(runningSummary.activeRunId, 'arch-123456')
  assert.equal(runningSummary.progressPercent, 87)
  assert.equal(runningSummary.progressPhase, 'uploading_obs')
  assert.equal(runningSummary.progressPhaseLabel, '上传归档文件至 OBS')
  assert.equal(runningSummary.uploadedFiles, 3)
  assert.equal(runningSummary.totalUploadFiles, 7)
  assert.equal(runningSummary.currentFile, 'archive.jsonl')
  assert.equal(runningSummary.elapsedMs, 51400)

  assert.equal(formatDurationMs(null), '—')
  assert.equal(formatDurationMs(450), '450ms')
  assert.equal(formatDurationMs(51400), '51.4s')
  assert.equal(formatDurationMs(135000), '2m 15s')
})

test('TEAM-340: HARNESS_OPTIONS includes all 13 listable Harnesses from reference-hive:8087', () => {
  const expected = [
    'openclaw',
    'openclaw-tui',
    'hermes',
    'claude-code',
    'jiuwenswarm-dev',
    'jiuwenswarm-xiaoyi',
    'openjiuwen',
    'opencode',
    'codex',
    'pi',
    'grok',
    'dsh',
    'taichu',
  ]
  for (const ht of expected) {
    assert.ok(HARNESS_OPTIONS.includes(ht), `HARNESS_OPTIONS missing ${ht}`)
  }
})

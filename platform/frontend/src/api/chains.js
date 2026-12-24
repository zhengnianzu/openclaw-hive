import api from './index'

// HIVE 原生单题流式多阶段链式编排 API 客户端（TEAM-273 / TEAM-286）

export function getChainOptions(config = {}) {
  return api.get('/chains/options', config)
}

export function listChains(params = {}, config = {}) {
  return api.get('/chains', { params, ...config })
}

export function getChain(batchId, config = {}) {
  return api.get(`/chains/${encodeURIComponent(batchId)}`, config)
}

export function createChain(payload, config = {}) {
  return api.post('/chains', payload, config)
}

export function startChain(batchId, config = {}) {
  return api.post(`/chains/${encodeURIComponent(batchId)}/start`, {}, config)
}

export function pauseChain(batchId, config = {}) {
  return api.post(`/chains/${encodeURIComponent(batchId)}/pause`, {}, config)
}

export function resumeChain(batchId, config = {}) {
  return api.post(`/chains/${encodeURIComponent(batchId)}/resume`, {}, config)
}

export function cancelChain(batchId, config = {}) {
  return api.post(`/chains/${encodeURIComponent(batchId)}/cancel`, {}, config)
}

export function deleteChain(batchId, config = {}) {
  return api.delete(`/chains/${encodeURIComponent(batchId)}`, config)
}

export function getChainFunnel(batchId, config = {}) {
  return api.get(`/chains/${encodeURIComponent(batchId)}/funnel`, config)
}

export function listChainCases(batchId, params = {}, config = {}) {
  return api.get(`/chains/${encodeURIComponent(batchId)}/cases`, { params, ...config })
}

export function getChainCaseDetail(batchId, caseId, config = {}) {
  return api.get(
    `/chains/${encodeURIComponent(batchId)}/cases/${encodeURIComponent(caseId)}`,
    config,
  )
}

export function getChainStageLogs(batchId, caseId, stageIndex, attempt = null, config = {}) {
  const params = {}
  if (attempt !== null && attempt !== undefined && attempt !== '') {
    params.attempt = Number(attempt)
  }
  return api.get(
    `/chains/${encodeURIComponent(batchId)}/cases/${encodeURIComponent(caseId)}/stages/${Number(stageIndex)}/logs`,
    { params, ...config },
  )
}

export function rerunChain(batchId, payload, config = {}) {
  return api.post(`/chains/${encodeURIComponent(batchId)}/rerun`, payload, config)
}

// 最终归档状态查询与一键触发/重试（TEAM-280）
export function getChainArchive(batchId, params = {}, config = {}) {
  return api.get(`/chains/${encodeURIComponent(batchId)}/archive`, { params, ...config })
}

export function triggerChainArchive(batchId, payload = {}, config = {}) {
  const body = {
    async_mode: true,
    ...(payload && typeof payload === 'object' ? payload : {}),
  }
  const reqConfig = {
    timeout: 60000,
    ...(config && typeof config === 'object' ? config : {}),
  }
  return api.post(`/chains/${encodeURIComponent(batchId)}/archive`, body, reqConfig)
}

// OBS 四路径预检与 task_configs 真实扫描预览（TEAM-279）
export function previewChainObsCases(payload, config = {}) {
  return api.post('/chains/obs-cases/preview', payload, config)
}

// 配置模板统一源（config_templates，TEAM-286：取代独立 chain_profiles）
export function listConfigTemplates(params = {}, config = {}) {
  return api.get('/config-templates', { params, ...config })
}

export function ensureDefaultConfigTemplate(payload = {}, config = {}) {
  return api.post('/config-templates/ensure-default', payload, config)
}

export function validateChainReleaseTag(payload, config = {}) {
  return api.post('/chains/validate-release-tag', payload, config)
}

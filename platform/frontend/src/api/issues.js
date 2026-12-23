import api from './index'

export const getIssueMeta = () => api.get('/issues/meta')
export const listIssues = (params) => api.get('/issues', { params })
export const getIssue = (id) => api.get(`/issues/${id}`)
export const createIssue = (data) => api.post('/issues', data)
export const updateIssue = (id, data) => api.patch(`/issues/${id}`, data)
export const assignIssue = (id, data) => api.post(`/issues/${id}/assign`, data)
export const transitionIssue = (id, data) => api.post(`/issues/${id}/transition`, data)
export const addIssueComment = (id, data) => api.post(`/issues/${id}/comments`, data)
export const saveRetrospective = (id, data) => api.post(`/issues/${id}/retrospective`, data)
export const issuesByEntity = (params) => api.get('/issues/by-entity', { params })
export const issueFromInstance = (data) => api.post('/issues/from-instance', data)

export const listOncall = () => api.get('/issues/oncall')
export const createOncall = (data) => api.post('/issues/oncall', data)
export const deleteOncall = (id) => api.delete(`/issues/oncall/${id}`)

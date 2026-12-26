// 流水线任务（多节点流水线）与阶段实例的状态文案，列表页和详情页共用
export const RUN_STATUS = {
  pending: { label: '准备中', type: 'info' },
  running: { label: '运行中', type: 'primary' },
  completed: { label: '已完成', type: 'success' },
  finished: { label: '部分失败', type: 'warning' },
  failed: { label: '失败', type: 'danger' },
  stopped: { label: '已停止', type: 'info' },
}
export const STAGE_STATUS = {
  created: { label: '待启动', type: 'info' },
  queued: { label: '排队中', type: 'info' },
  preparing: { label: '准备中', type: 'info' },
  running: { label: '运行中', type: 'primary' },
  completed: { label: '已完成', type: 'success' },
  finished: { label: '有失败', type: 'warning' },
  failed: { label: '失败', type: 'danger' },
  stopped: { label: '已停止', type: 'info' },
}
export const runStatus = (s) => RUN_STATUS[s] || { label: s || '—', type: 'info' }
export const stageStatus = (s) => (s ? STAGE_STATUS[s] || { label: s, type: 'info' } : { label: '未开始', type: 'info' })
export const canResume = (run) => ['finished', 'failed', 'stopped'].includes(run?.status)
export const canStop = (run) => ['pending', 'running'].includes(run?.status)

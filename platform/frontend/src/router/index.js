import { createRouter, createWebHashHistory } from 'vue-router'
import {
  buildNativeChainCreateRedirect,
  buildNativeChainsRedirect,
  resolveRouteGuard,
} from '../utils/navigationHelpers'

const routes = [
  { path: '/login', name: 'Login', component: () => import('../views/Login.vue') },
  { path: '/register', name: 'Register', component: () => import('../views/Register.vue') },
  {
    path: '/',
    component: () => import('../views/Layout.vue'),
    redirect: '/dashboard',
    children: [
      { path: 'dashboard', name: 'Dashboard', component: () => import('../views/Dashboard.vue') },
      // 批跑录入与审批（TEAM-329）：仅对管理员（role === 'admin'）可见与放行
      {
        path: 'qc-submit',
        name: 'QcSubmit',
        component: () => import('../views/UnifiedModuleFrame.vue'),
        meta: {
          adminOnly: true,
          fullBleed: true,
          unifiedModule: 'qc_submit',
          unifiedTitle: '批跑录入与审批',
          unifiedDesc: '需求提交、V4 门禁、Lego 转化、管理员审批与排队启动',
        },
      },
      // 已下线前端页面（TEAM-329）：保留平滑回落重定向，避免历史书签白屏或 404
      { path: 'qc-console', redirect: '/dashboard' },
      { path: 'qc-console/:pathMatch(.*)*', redirect: '/dashboard' },
      { path: 'pipeline-sandbox', redirect: '/dashboard' },
      { path: 'pipeline-sandbox/:pathMatch(.*)*', redirect: '/dashboard' },
      // 原生链式编排已合并入「任务管理」（TEAM-329 方案 A）：
      // - /native-chains 与 /chains 列表页重定向至 /dashboard?type=chain（保留原 query）
      // - /native-chains/create 与 /chains/create 重定向至统一新建页 /create?mode=chain
      // - /native-chains/:id 继续直达独立详情页，保证外部通知与书签 100% 不断链
      // native-chains/create 必须排在 native-chains/:id 之前，否则 "create" 会被当成 batchId
      { path: 'native-chains', redirect: to => buildNativeChainsRedirect(to.query) },
      { path: 'native-chains/create', redirect: to => buildNativeChainCreateRedirect(to.query) },
      { path: 'native-chains/:id', name: 'NativeChainDetail', component: () => import('../views/NativeChainDetail.vue') },
      { path: 'chains', redirect: to => buildNativeChainsRedirect(to.query) },
      { path: 'chains/create', redirect: to => buildNativeChainCreateRedirect(to.query) },
      { path: 'chains/:id', redirect: to => ({ path: `/native-chains/${to.params.id}`, query: to.query }) },
      { path: 'analytics', name: 'Analytics', component: () => import('../views/Analytics.vue'), meta: { operatorOnly: true } },
      // 统一任务新建页（TEAM-329）：支持在页面顶部一键切换「普通任务」与「链式编排」
      { path: 'create', name: 'Create', component: () => import('../views/CreateTask.vue'), meta: { operatorOnly: true } },
      { path: 'queues', name: 'Queues', component: () => import('../views/Queues.vue'), meta: { operatorOnly: true } },
      // 批量实验：同一测试集 × N 个 Harness 的横向评测。
      // batch/new 必须排在 batch/:id 之前，否则 "new" 会被当成实验 id（同 wiki 的坑）。
      { path: 'batch', name: 'BatchList', component: () => import('../views/BatchList.vue') },
      { path: 'batch/new', name: 'BatchCreate', component: () => import('../views/BatchCreate.vue'), meta: { operatorOnly: true } },
      { path: 'batch/:id', name: 'BatchDetail', component: () => import('../views/BatchDetail.vue') },
      { path: 'instance/:id', name: 'InstanceDetail', component: () => import('../views/InstanceDetail.vue') },
      // 日志/输出已合并进 InstanceDetail 的 tab，旧链接重定向过去
      { path: 'logs/:id', redirect: to => ({ path: `/instance/${to.params.id}`, query: { tab: 'logs' } }) },
      { path: 'outputs/:id', redirect: to => ({ path: `/instance/${to.params.id}`, query: { tab: 'outputs' } }) },
      { path: 'registrations', name: 'Registrations', component: () => import('../views/TaskRegistrationList.vue') },
      { path: 'task-register', name: 'TaskRegister', component: () => import('../views/TaskRegister.vue') },
      // 数据集文件浏览/编辑独立页：整页高度、JSON 格式化、可 ?rel= 直达某个文件
      { path: 'datasets/:id/files', name: 'DatasetFiles', component: () => import('../views/DatasetFiles.vue') },
      { path: 'users', name: 'UserManagement', component: () => import('../views/UserManagement.vue'), meta: { adminOnly: true } },
      { path: 'images', name: 'ImageManagement', component: () => import('../views/ImageManagement.vue'), meta: { operatorOnly: true } },
      { path: 'code-repos', name: 'CodeManagement', component: () => import('../views/CodeManagement.vue'), meta: { operatorOnly: true } },
      { path: 'config-templates', name: 'ConfigTemplates', component: () => import('../views/ConfigTemplates.vue') },
      { path: 'harness-configs', name: 'HarnessConfigs', component: () => import('../views/HarnessConfigs.vue') },
      { path: 'harness-workbench', name: 'HarnessWorkbench', component: () => import('../views/HarnessWorkbench.vue') },
      { path: 'sandbox-configs', name: 'SandboxConfigs', component: () => import('../views/SandboxConfigs.vue'), meta: { operatorOnly: true } },
      // 文档中心。参数名是 slug（= 文件名），不是自增 id。
      // wiki/new 必须排在 wiki/:slug 之前，否则 "new" 会被当成 slug
      { path: 'wiki', name: 'WikiList', component: () => import('../views/WikiList.vue') },
      { path: 'wiki/new', name: 'WikiNew', component: () => import('../views/WikiEdit.vue'), meta: { operatorOnly: true } },
      { path: 'wiki/:slug', name: 'WikiDetail', component: () => import('../views/WikiDetail.vue') },
      { path: 'wiki/:slug/edit', name: 'WikiEdit', component: () => import('../views/WikiEdit.vue'), meta: { operatorOnly: true } },
      { path: 'issues', name: 'IssueList', component: () => import('../views/IssueList.vue') },
      { path: 'issues/oncall', name: 'IssueOncall', component: () => import('../views/OncallManage.vue'), meta: { adminOnly: true } },
      { path: 'issues/:id', name: 'IssueDetail', component: () => import('../views/IssueDetail.vue') },
      { path: 'notifications', name: 'NotificationCenter', component: () => import('../views/NotificationCenter.vue') },
      // 版本更新日志（TEAM-332）：所有登录角色可读，不设 operatorOnly
      { path: 'changelog', name: 'Changelog', component: () => import('../views/Changelog.vue') },
      { path: 'settings', name: 'SettingsOverview', component: () => import('../views/SettingsOverview.vue') },
      // 兜底：未知子路径回落至任务管理，避免白屏
      { path: ':pathMatch(.*)*', redirect: '/dashboard' },
    ],
  },
]

const router = createRouter({ history: createWebHashHistory(), routes })

router.beforeEach((to, from, next) => {
  const redirectTarget = resolveRouteGuard({
    toName: to.name,
    toMeta: to.meta,
    token: localStorage.getItem('token'),
    role: localStorage.getItem('role'),
  })
  if (redirectTarget) {
    next(redirectTarget)
    return
  }
  next()
})

export default router

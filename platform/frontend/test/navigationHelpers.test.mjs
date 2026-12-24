import test from 'node:test'
import assert from 'node:assert/strict'

import {
  buildNativeChainCreateRedirect,
  buildNativeChainsRedirect,
  filterSettingsOverviewItems,
  isAdminRole,
  isOperatorRole,
  resolveActiveMenu,
  resolveRouteGuard,
  shouldShowFullPipelineGroup,
} from '../src/utils/navigationHelpers.js'

test('shouldShowFullPipelineGroup only returns true for admin role', () => {
  assert.equal(shouldShowFullPipelineGroup('admin'), true)
  assert.equal(shouldShowFullPipelineGroup('ADMIN'), true)
  assert.equal(shouldShowFullPipelineGroup('operator'), false)
  assert.equal(shouldShowFullPipelineGroup('viewer'), false)
  assert.equal(shouldShowFullPipelineGroup(''), false)
  assert.equal(shouldShowFullPipelineGroup(null), false)
  assert.equal(shouldShowFullPipelineGroup(undefined), false)
  assert.equal(isAdminRole('admin'), true)
  assert.equal(isOperatorRole('operator'), true)
  assert.equal(isOperatorRole('viewer'), false)
})

test('resolveRouteGuard enforces auth, adminOnly (/qc-submit), and operatorOnly (/create)', () => {
  // 未登录拦截（Login / Register 放行）
  assert.deepEqual(
    resolveRouteGuard({ toName: 'Dashboard', toMeta: {}, token: '', role: '' }),
    { name: 'Login' },
  )
  assert.equal(resolveRouteGuard({ toName: 'Login', toMeta: {}, token: '', role: '' }), null)
  assert.equal(resolveRouteGuard({ toName: 'Register', toMeta: {}, token: '', role: '' }), null)

  // /qc-submit 仅 admin 放行，operator/viewer/空角色均拦截跳转 Dashboard
  assert.equal(
    resolveRouteGuard({ toName: 'QcSubmit', toMeta: { adminOnly: true }, token: 'tok', role: 'admin' }),
    null,
  )
  assert.deepEqual(
    resolveRouteGuard({ toName: 'QcSubmit', toMeta: { adminOnly: true }, token: 'tok', role: 'operator' }),
    { name: 'Dashboard' },
  )
  assert.deepEqual(
    resolveRouteGuard({ toName: 'QcSubmit', toMeta: { adminOnly: true }, token: 'tok', role: 'viewer' }),
    { name: 'Dashboard' },
  )
  assert.deepEqual(
    resolveRouteGuard({ toName: 'QcSubmit', toMeta: { adminOnly: true }, token: 'tok', role: '' }),
    { name: 'Dashboard' },
  )

  // /create（operatorOnly）：admin / operator 放行，viewer 拦截跳转 Dashboard
  assert.equal(
    resolveRouteGuard({ toName: 'Create', toMeta: { operatorOnly: true }, token: 'tok', role: 'admin' }),
    null,
  )
  assert.equal(
    resolveRouteGuard({ toName: 'Create', toMeta: { operatorOnly: true }, token: 'tok', role: 'operator' }),
    null,
  )
  assert.deepEqual(
    resolveRouteGuard({ toName: 'Create', toMeta: { operatorOnly: true }, token: 'tok', role: 'viewer' }),
    { name: 'Dashboard' },
  )

  // 普通已登录页面全部角色放行
  assert.equal(
    resolveRouteGuard({ toName: 'Dashboard', toMeta: {}, token: 'tok', role: 'viewer' }),
    null,
  )
  assert.equal(
    resolveRouteGuard({ toName: 'NativeChainDetail', toMeta: {}, token: 'tok', role: 'viewer' }),
    null,
  )
})

test('resolveActiveMenu maps normal instances, native-chains detail, and create pages to /dashboard', () => {
  assert.equal(resolveActiveMenu('/dashboard'), '/dashboard')
  assert.equal(resolveActiveMenu('/create'), '/dashboard')
  assert.equal(resolveActiveMenu('/instance/inst-123'), '/dashboard')
  assert.equal(resolveActiveMenu('/logs/inst-123'), '/dashboard')
  assert.equal(resolveActiveMenu('/outputs/inst-123'), '/dashboard')
  assert.equal(resolveActiveMenu('/native-chains/Chain-20261224-001'), '/dashboard')
  assert.equal(resolveActiveMenu('/chains/Chain-20261224-001'), '/dashboard')
  assert.equal(resolveActiveMenu('/qc-submit'), '/qc-submit')
  assert.equal(resolveActiveMenu('/wiki/guide'), '/wiki')
  assert.equal(resolveActiveMenu('/issues/42'), '/issues')
  assert.equal(resolveActiveMenu('/datasets/9/files'), '/registrations')
  assert.equal(resolveActiveMenu('/harness-workbench'), '/harness-configs')
})

test('legacy native-chains redirects preserve query params and set type/mode=chain', () => {
  assert.deepEqual(buildNativeChainsRedirect({ status: 'running', q: 'demo' }), {
    path: '/dashboard',
    query: { status: 'running', q: 'demo', type: 'chain' },
  })
  assert.deepEqual(buildNativeChainsRedirect({}), {
    path: '/dashboard',
    query: { type: 'chain' },
  })
  assert.deepEqual(buildNativeChainCreateRedirect({ copy_from: 'Chain-1', template_id: '7' }), {
    path: '/create',
    query: { copy_from: 'Chain-1', template_id: '7', mode: 'chain' },
  })
})

test('filterSettingsOverviewItems drops removed routes, restricts qc-submit to admin, and remaps native-chains', () => {
  const backendItems = [
    { key: 'images', group: '运行配置', title: '镜像管理', route: '/images', role: 'operator' },
    { key: 'config_templates', group: '个人配置', title: '配置模板', route: '/config-templates', role: 'user' },
    { key: 'submit_settings', group: '全链路批跑', title: '提交模板与新旧链路开关', route: '/qc-submit', role: 'user' },
    { key: 'qc_console', group: '全链路批跑', title: '成果与后质检', route: '/qc-console', role: 'user' },
    { key: 'pipeline_funnel', group: '全链路批跑', title: 'PipelineSandbox 管线与漏斗', route: '/pipeline-sandbox', role: 'user' },
    { key: 'native_chains', group: '全链路批跑', title: '原生链式编排', route: '/native-chains', role: 'user' },
    { key: 'users', group: '系统', title: '用户管理', route: '/users', role: 'admin' },
  ]

  // admin: sees /qc-submit (forced admin) & remapped native_chains, NEVER sees qc-console or pipeline-sandbox
  const adminOut = filterSettingsOverviewItems(backendItems, 'admin')
  assert.deepEqual(
    adminOut.map((i) => i.key),
    ['images', 'config_templates', 'submit_settings', 'native_chains', 'users'],
  )
  assert.equal(adminOut.find((i) => i.key === 'submit_settings').role, 'admin')
  assert.equal(adminOut.find((i) => i.key === 'native_chains').route, '/dashboard?type=chain')
  assert.equal(adminOut.find((i) => i.key === 'native_chains').group, 'HIVE 调度与资产')

  // operator: does NOT see /qc-submit or /users or removed pages
  const opOut = filterSettingsOverviewItems(backendItems, 'operator')
  assert.deepEqual(
    opOut.map((i) => i.key),
    ['images', 'config_templates', 'native_chains'],
  )

  // viewer: only sees user-level entries (no operator/admin, no /qc-submit, no removed pages)
  const viewerOut = filterSettingsOverviewItems(backendItems, 'viewer')
  assert.deepEqual(
    viewerOut.map((i) => i.key),
    ['config_templates', 'native_chains'],
  )
})

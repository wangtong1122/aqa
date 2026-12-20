import assert from 'node:assert/strict'
import { test } from 'node:test'
import { ElMessage } from 'element-plus'
import { createPinia } from 'pinia'
import { createSSRApp, effectScope, reactive, ssrContextKey } from 'vue'
import { routeLocationKey, routerKey } from 'vue-router'
import { loadModule } from './app-environment.mjs'

const api = await loadModule('/src/api/index.ts')
const tick = () => new Promise(resolve => setImmediate(resolve))

// 在独立作用域内运行实际 setup 和 watch，无需浏览器或挂载 Element Plus。
async function setup(t, path, props = {}, emit = () => {}) {
  const component = (await loadModule('/src/' + path + '.vue')).default
  const app = createSSRApp(component).use(createPinia()).provide(ssrContextKey, {})
  app.provide(routeLocationKey, { query: {} }).provide(routerKey, {})
  const scope = effectScope()
  t.after(() => scope.stop())
  if (!globalThis.window) {
    globalThis.window = { matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }) }
    t.after(() => { delete globalThis.window })
  }
  return app.runWithContext(() => scope.run(() => component.setup(props, { emit, expose() {} })))
}

function defer(t, service, method) {
  const calls = []
  t.mock.method(service, method, (...args) => new Promise((resolve, reject) => calls.push({ args, resolve, reject })))
  return calls
}

test('case filters request only matching IDs on each page', async t => {
  const filters = { priority: 'P0', dimension: 'functional', status: 'in_review' }
  const ids = Array.from({ length: 11 }, (_, i) => String(2 * i + 1))
  const requests = []
  t.mock.method(globalThis, 'fetch', async path => {
    const url = new URL(path, 'http://localhost')
    if (!url.pathname.endsWith('/test-cases')) return Response.json([])
    const params = url.searchParams
    requests.push(params)
    if (params.get('index_only') === 'true') return Response.json(ids.map(id => ({ id })))
    return Response.json(params.getAll('ids').map(id => ({ id, ...filters })))
  })
  const view = await setup(t, 'views/TestCasesView')
  view.store.activeProjectId = 'shop'
  view.store.activeVersionId = 'v1'
  view.filterPriority.value = filters.priority
  view.filterDimension.value = filters.dimension
  view.filterStatus.value = filters.status
  await tick()
  assert.deepEqual(Object.fromEntries(requests[0]), { ...filters, index_only: 'true' })
  assert.equal(view.filteredCases.value.length, 11)
  assert.deepEqual(requests[1].getAll('ids'), ids.slice(0, 10))
  assert.deepEqual(view.pageCases.value.map(row => row.id), ids.slice(0, 10))
  view.casePage.value = 2
  await tick()
  assert.deepEqual(requests[2].getAll('ids'), ids.slice(10))
  assert.deepEqual(view.pageCases.value.map(row => row.id), ids.slice(10))
})

test('module filters include descendants, respect path boundaries and combine with unlinked bugs', async t => {
  let rows = ['订单 / 支付', '订单>退款>审批', '订单管理', ''].map((module, i) =>
    ({ id: String(i), title: '用例', code: 'T' + i, module }))
  t.mock.method(globalThis, 'fetch', async () => Response.json([]))
  t.mock.method(ElMessage, 'info', () => {})
  t.mock.method(ElMessage, 'success', () => {})
  const index = t.mock.method(api.testCasesApi, 'index', async (_, __, params) =>
    rows.filter(row => params.has_defect === undefined || params.has_defect === (row.id === '0')))
  const assign = t.mock.method(api.testCasesApi, 'assignModule', async (_, __, ids, module) => {
    rows = rows.map(row => ids.includes(row.id) ? { ...row, module } : row)
    return { updated: ids.length, module }
  })
  const view = await setup(t, 'views/TestCasesView')
  view.store.activeProjectId = 'shop'
  view.store.activeVersionId = 'v1'
  view.store.versions = [{ id: 'v1' }]
  view.store.user = { role: 'qa' }
  await tick()
  assert.ok(view.moduleOptions.value.includes('订单 / 退款'))
  view.selectedCases.value = [rows[2]]
  view.filterModule.value = '订单'
  await tick()
  assert.deepEqual(view.filteredCases.value.map(row => row.id), ['0', '1'])
  assert.equal(view.selectedCases.value.length, 0)
  view.filterDefect.value = false
  await tick()
  assert.equal(index.mock.calls.at(-1).arguments[2].has_defect, false)
  assert.deepEqual(view.exportTargetCases.value.map(row => row.id), ['1'])
  view.filterModule.value = ''
  await tick()
  assert.deepEqual(view.filteredCases.value.map(row => row.id), ['3'])
  view.selectedCases.value = [rows[3]]
  view.openModuleDialog()
  view.targetModule.value = '  订单 / 退款  '
  await view.assignModule()
  assert.deepEqual(assign.mock.calls[0].arguments, ['shop', 'v1', ['3'], '订单 / 退款'])
  assert.equal(view.filteredCases.value.length, 0)
  assert.equal(view.selectedCases.value.length, 0)
  view.resetFilters()
  await tick()
  assert.equal(view.hasActiveFilters.value, false)
  assert.equal(view.filteredCases.value.length, 4)
})

test('case approval preserves cross-page selection for script generation within the current filter', async t => {
  let rows = Array.from({ length: 11 }, (_, i) => ({ id: String(i), status: 'in_review' }))
  t.mock.method(globalThis, 'fetch', async () => Response.json([]))
  t.mock.method(ElMessage, 'success', () => {})
  t.mock.method(ElMessage, 'info', () => {})
  t.mock.method(api.testCasesApi, 'index', async () => rows)
  t.mock.method(api.testCasesApi, 'approve', async (_, __, { case_ids }) => {
    rows = rows.map(row => case_ids.includes(row.id) ? { ...row, status: 'approved' } : row)
    return { approved: case_ids, added_to_regression: [] }
  })
  t.mock.method(api.runsApi, 'check', async (_, __, { case_ids }) => {
    const unapproved = rows.filter(row => case_ids.includes(row.id) && row.status !== 'approved').length
    return { total: case_ids.length, unapproved, missing: case_ids.length - unapproved, stale: 0, ready: 0, unverified: 0 }
  })
  const generate = t.mock.method(api.testCasesApi, 'generateScripts', async () => ({ task_id: 'script' }))
  const view = await setup(t, 'views/TestCasesView')
  view.store.activeProjectId = 'shop'
  view.store.activeVersionId = 'v1'
  await tick()
  view.store.user = { role: 'qa' }
  view.store.versions = [{ id: 'v1' }]
  view.selectedCases.value = [rows[0], rows[10]]
  await tick()
  assert.match(view.generationReason.value, /先确认生效/)
  assert.match(view.executionReason.value, /先确认生效/)
  await view.handleGenerateScripts()
  assert.equal(generate.mock.calls.length, 0)
  await view.handleApproveSelected()
  await tick()
  assert.match(view.approvalReason.value, /已全部生效/)
  assert.match(view.executionReason.value, /请先生成脚本/)
  assert.deepEqual(view.selectedCases.value.map(row => row.status), ['approved', 'approved'])
  await view.handleGenerateScripts()
  assert.deepEqual(generate.mock.calls[0].arguments, ['shop', 'v1', { case_ids: ['0', '10'], kind: 'executable' }])
  view.filterStatus.value = 'in_review'
  await tick()
  assert.equal(view.selectedCases.value.length, 0)
})

test('row review, approval and script generation target only the clicked case and keep batch selection', async t => {
  const rows = [{ id: 'draft', status: 'in_review' }, { id: 'ready', status: 'approved' }, { id: 'other' }]
  t.mock.method(globalThis, 'fetch', async () => Response.json([]))
  t.mock.method(ElMessage, 'success', () => {})
  t.mock.method(api.testCasesApi, 'index', async () => rows)
  t.mock.method(api.runsApi, 'check', async () => ({ total: 1, unapproved: 1 }))
  const review = t.mock.method(api.testCasesApi, 'review', async () => ({ task_id: 'review' }))
  const approve = t.mock.method(api.testCasesApi, 'approve', async () => ({ approved: ['draft'], added_to_regression: [] }))
  const generate = t.mock.method(api.testCasesApi, 'generateScripts', async () => ({ task_id: 'script' }))
  const view = await setup(t, 'views/TestCasesView')
  view.store.user = { role: 'qa' }
  view.store.activeProjectId = 'shop'
  view.store.activeVersionId = 'v1'
  view.store.versions = [{ id: 'v1' }]
  view.filterReq.value = 'req'
  await tick()

  view.openReviewDialog(rows[0])
  await view.submitReview()
  assert.equal(review.mock.calls[0].arguments[2].requirement_id, null)
  assert.deepEqual(review.mock.calls[0].arguments[2].case_ids, ['draft'])
  view.selectedCases.value = [rows[2]]
  await tick()
  await view.handleApproveSelected(rows[0])
  assert.deepEqual(approve.mock.calls[0].arguments[2].case_ids, ['draft'])
  await view.handleGenerateScripts(rows[0])
  view.generatingIds.value.add('ready')
  await view.handleGenerateScripts(rows[1])
  assert.equal(generate.mock.calls.length, 0)
  view.generatingIds.value.clear()
  await view.handleGenerateScripts(rows[1])
  assert.deepEqual(generate.mock.calls[0].arguments[2].case_ids, ['ready'])
  assert.deepEqual(view.selectedCases.value.map(row => row.id), ['other'])
  view.openReviewDialog()
  await view.submitReview()
  assert.deepEqual(review.mock.calls[1].arguments[2].case_ids, ['other'])
})

test('row execution uses its own preflight, cancels stale checks and never falls back to batch IDs', async t => {
  t.mock.method(globalThis, 'fetch', async () => Response.json([]))
  t.mock.method(ElMessage, 'success', () => {})
  const checks = defer(t, api.runsApi, 'check')
  const run = t.mock.method(api.runsApi, 'trigger', async () => ({ task_id: 'run', case_count: 1 }))
  const view = await setup(t, 'views/TestCasesView')
  view.store.user = { role: 'qa' }
  view.store.activeProjectId = 'shop'
  view.store.activeVersionId = 'v1'
  view.store.versions = [{ id: 'v1' }]
  await tick()
  const ok = { total: 1, ready: 1, unapproved: 0, missing: 0, stale: 0, unverified: 0 }
  view.selectedCases.value = [{ id: 'batch' }]
  await tick()
  checks[0].resolve({ ...ok, ready: 0, missing: 1 })
  await tick()
  view.openRunDialog({ id: 'first' })
  await tick()
  view.runDialog.value = false
  await tick()
  assert.ok(checks[1].args[3].aborted)
  view.openRunDialog({ id: 'second' })
  await tick()
  assert.deepEqual(checks[2].args[2], { case_ids: ['second'] })
  checks[1].resolve(ok)
  checks[2].resolve({ ...ok, ready: 0, stale: 1 })
  await tick()
  assert.match(view.executionReason.value, /过期/)
  await view.submitRun()
  assert.equal(run.mock.calls.length, 0)
  view.runDialog.value = false
  await tick()
  view.openRunDialog({ id: 'ready' })
  await tick()
  checks[3].resolve(ok)
  await tick()
  assert.match(view.flowSteps.value[3].reason, /请先生成脚本/)
  await view.submitRun()
  assert.deepEqual(run.mock.calls[0].arguments[2], { kind: 'requirement', case_ids: ['ready'], auto_diagnose: true })
  assert.deepEqual(view.selectedCases.value.map(row => row.id), ['batch'])
  assert.match(view.executionReason.value, /请先生成脚本/)
})

test('case actions ignore stale checks and block outdated or unverified scripts', async t => {
  t.mock.method(globalThis, 'fetch', async () => Response.json([]))
  const calls = defer(t, api.runsApi, 'check')
  const view = await setup(t, 'views/TestCasesView')
  view.store.user = { role: 'qa' }
  view.store.activeProjectId = 'shop'
  view.store.activeVersionId = 'v1'
  view.store.versions = [{ id: 'v1' }]
  await tick()
  assert.ok(view.flowSteps.value.every(step => step.reason))
  const ok = { total: 1, unapproved: 0, missing: 0, stale: 0, ready: 1, unverified: 0 }
  view.selectedCases.value = [{ id: 'old' }]
  await tick()
  view.selectedCases.value = [{ id: 'new' }]
  await tick()
  assert.equal(calls[0].args[3].aborted, true)
  calls[1].resolve({ ...ok, ready: 0, stale: 1 })
  calls[0].resolve(ok)
  await tick()
  assert.match(view.executionReason.value, /过期/)
  assert.equal(view.generationReason.value, '')
  view.selectedCases.value = [{ id: 'trial' }]
  await tick()
  calls[2].resolve({ ...ok, ready: 0, unverified: 1 })
  await tick()
  assert.match(view.executionReason.value, /待验证/)
  view.selectedCases.value = [{ id: 'ready' }]
  await tick()
  calls[3].resolve(ok)
  await tick()
  assert.equal(view.executionReason.value, '')
  view.openRunDialog()
  view.runMode.value = 'requirements'
  await tick()
  assert.deepEqual(calls[4].args[2], { requirement_ids: [] })
  assert.ok(view.executionReason.value)
  calls[4].resolve({ ...ok, ready: 0, total: 0 })
  await tick()
  assert.match(view.executionReason.value, /没有已生效/)
  view.store.user = { role: 'viewer' }
  await tick()
  assert.ok(view.flowSteps.value.every(step => step.reason))
})

test('reports ignore late responses, reselect valid templates and clear old versions', async t => {
  const templates = defer(t, api.reportsApi, 'listTemplates')
  const reports = defer(t, api.reportsApi, 'list')
  const view = await setup(t, 'views/ReportsView')
  const select = async id => {
    view.store.activeProjectId = id
    view.store.activeVersionId = id + '1'
    await tick()
  }
  await select('a')
  templates[0].resolve([{ id: 'first' }])
  await tick()
  await select('b')
  templates[1].resolve([{ id: 'second' }])
  await tick()
  reports[1].resolve([{ id: 'latest' }])
  await tick()
  reports[0].resolve([{ id: 'stale' }])
  await tick()
  assert.equal(view.activeReport.value.id, 'latest')
  assert.equal(view.genTemplateId.value, 'second')
  await select('a')
  assert.equal(view.activeReport.value, null)
  templates[2].resolve([])
  reports[2].resolve([])
  await tick()
  assert.equal(view.genTemplateId.value, '')
  assert.equal(view.loading.value, false)
})

test('saving a new template twice updates the first template', async t => {
  t.mock.method(api.reportsApi, 'listTemplates', async () => [])
  t.mock.method(ElMessage, 'success', () => {})
  const create = t.mock.method(api.reportsApi, 'createTemplate', async () => ({ id: 'new' }))
  const update = t.mock.method(api.reportsApi, 'updateTemplate', async () => ({ id: 'new' }))
  const view = await setup(t, 'views/ReportsView')
  view.store.activeProjectId = 'orders'
  await tick()
  view.startNewTemplate()
  view.tplForm.name = 'Report'
  await view.saveTemplate()
  await view.saveTemplate()
  assert.equal(create.mock.callCount(), 1)
  assert.equal(update.mock.calls[0].arguments[1], 'new')
})

test('returning to the same project keeps the latest form and ignores stale failures', async t => {
  const calls = defer(t, api.projectsApi, 'get')
  const error = t.mock.method(ElMessage, 'error', () => {})
  t.mock.method(api.projectsApi, 'contextStatus', async () => ({}))
  const view = await setup(t, 'views/ProjectsView')
  for (const project of ['a', 'b', 'a']) {
    view.store.activeProjectId = project
    await tick()
  }
  calls[2].resolve({ id: 'a', name: 'latest' })
  await tick()
  view.basicForm.name = 'draft'
  calls[0].resolve({ id: 'a', name: 'stale' })
  calls[1].reject(new Error('old failure'))
  await tick()
  assert.equal(view.basicForm.name, 'draft')
  assert.equal(view.detail.value.name, 'latest')
  assert.equal(error.mock.callCount(), 0)
})

test('rules, surfaces and selected documents belong to the current project and filter', async t => {
  const rules = defer(t, api.rulesApi, 'list')
  const docs = defer(t, api.knowledgeApi, 'list')
  const projects = defer(t, api.projectsApi, 'get')
  const view = await setup(t, 'views/RulesKnowledgeView')
  view.store.activeProjectId = 'a'
  await tick()
  view.selectedDocIds.value = ['old']
  view.store.activeProjectId = 'b'
  await tick()
  view.filterStatus.value = 'active'
  await tick()
  rules[2].resolve([{ id: 'filtered' }])
  docs[1].resolve([{ id: 'current' }])
  projects[1].resolve({ surfaces: [{ id: 'new' }] })
  await tick()
  rules[0].resolve([])
  rules[1].resolve([])
  docs[0].resolve([])
  projects[0].reject(new Error('old failure'))
  await tick()
  assert.deepEqual(view.selectedDocIds.value, [])
  assert.equal(view.rules.value[0].id, 'filtered')
  assert.equal(view.docs.value[0].id, 'current')
  assert.equal(view.surfaces.value[0].id, 'new')
})

test('execution drawer discards old batches, closed responses and failed detail', async t => {
  const calls = defer(t, api.runsApi, 'detail')
  const props = reactive({ projectId: 'a', versionId: 'v', runId: '1', modelValue: true })
  const view = await setup(t, 'components/RunDetailDrawer', props)
  props.runId = '2'
  await tick()
  calls[1].resolve({ id: '2' })
  await tick()
  calls[0].resolve({ id: '1' })
  await tick()
  assert.equal(view.detail.value.id, '2')
  props.runId = '3'
  await tick()
  assert.equal(view.detail.value, null)
  props.modelValue = false
  await tick()
  calls[2].resolve({ id: '3' })
  await tick()
  assert.equal(view.detail.value, null)
  props.modelValue = true
  await tick()
  calls[3].reject(new Error('读取失败'))
  await tick()
  assert.equal(view.loading.value, false)
  assert.equal(view.error.value, '读取失败')
  const retry = view.loadDetail()
  calls[4].resolve({ id: '3' })
  await retry
  assert.equal(view.error.value, '')
  assert.equal(view.detail.value.id, '3')
})

test('the shared template warning only applies while editing a global template', async t => {
  const view = await setup(t, 'views/ReportsView')
  const shared = { id: 'global', project_id: null }
  const local = { id: 'local', project_id: 'orders' }
  view.templates.value = [shared, local]
  view.pickTemplate(shared)
  assert.equal(view.editingGlobal.value, true)
  view.pickTemplate(local)
  assert.equal(view.editingGlobal.value, false)
  view.pickTemplate(shared)
  view.startNewTemplate()
  assert.equal(view.editingGlobal.value, false)
})

test('template refreshes and report loads are independent', async t => {
  const error = t.mock.method(ElMessage, 'error', () => {})
  t.mock.method(ElMessage, 'success', () => {})
  const templates = t.mock.method(api.reportsApi, 'listTemplates', async () => [{ id: 'template' }])
  const reports = t.mock.method(api.reportsApi, 'list', async () => { throw new Error('报告暂时不可用') })
  t.mock.method(api.reportsApi, 'createTemplate', async () => ({ id: 'new' }))
  const view = await setup(t, 'views/ReportsView')
  view.store.activeProjectId = 'orders'
  view.store.activeVersionId = '1'
  await tick()
  assert.equal(error.mock.callCount(), 1)
  assert.equal(view.genTemplateId.value, 'template')
  view.startNewTemplate()
  view.tplForm.name = 'Local'
  await view.saveTemplate()
  assert.equal(reports.mock.callCount(), 1)
  reports.mock.mockImplementation(async () => [{ id: 'current' }])
  view.store.activeVersionId = '2'
  await tick()
  assert.equal(templates.mock.callCount(), 2)
  assert.equal(view.activeReport.value.id, 'current')
})

test('the report gate labels distinguish zero from missing scores', async t => {
  const { gateSummary } = await setup(t, 'views/ReportsView')
  assert.equal(gateSummary(), '未评估')
  assert.equal(gateSummary({ decision: 'UNASSESSED', quality_score: null }), '未评估')
  assert.equal(gateSummary({ decision: 'BLOCK', quality_score: 0 }), '暂不建议上线 · 0 分')
})

test('logout stops inbox reloads and invalidates pending unread counts', async t => {
  const calls = defer(t, globalThis, 'fetch')
  const view = await setup(t, 'components/PersonalInbox')
  view.store.user = { role: 'admin' }
  view.store.projects = [{ id: 'orders' }]
  await tick()
  assert.equal(calls.length, 1)
  view.store.clearSession()
  await tick()
  calls[0].resolve(Response.json({ unread: 4 }))
  await tick()
  assert.equal(calls.length, 1)
  assert.equal(view.unread.value, 0)
  assert.equal(view.loading.value, false)
})

test('task entry loads history on demand and drops details when changing version', async t => {
  const props = reactive({ projectId: 'shop', versionId: 'v1', scope: 'test_cases' })
  const failed = { id: 'recent', status: 'failed' }
  t.mock.method(api.tasksApi, 'list', async query => query.version_id === 'v1' ? [failed, { status: 'completed' }] : [])
  const requests = defer(t, api.tasksApi, 'get')
  const view = await setup(t, 'components/PageTaskWorkbench', props)
  await tick()
  assert.equal(view.entry.value.status, 'failed')
  assert.equal(requests.length, 0)
  view.openDrawer()
  assert.equal(view.drawerOpen.value, true)
  assert.deepEqual(requests[0].args, ['recent'])
  props.versionId = 'v2'
  await tick()
  requests[0].resolve(failed)
  await tick()
  assert.equal(view.drawerOpen.value, false)
  assert.equal(view.entry.value.status, 'idle')
  assert.equal(view.activeTask.value, null)
})

test('task entry follows queue, live progress and completion without opening the drawer', async t => {
  const events = []
  let task = { id: 'new', status: 'queued', workflow: 'case_design' }
  t.mock.method(api.tasksApi, 'list', async () => [{ ...task }])
  t.mock.method(api.tasksApi, 'get', async () => ({ ...task }))
  let stream
  t.mock.method(globalThis, 'fetch', async () => new Response(new ReadableStream({
    start(controller) { stream = controller },
  })))
  const view = await setup(t, 'components/PageTaskWorkbench', { projectId: 'shop', versionId: 'v1', scope: 'test_cases' },
    (...args) => events.push(args))
  Object.assign(window, { setInterval: () => 1, clearInterval() {} })
  await tick()
  assert.equal(view.entry.value.status, 'queued')
  const send = event => stream.enqueue(new TextEncoder().encode('data: ' + JSON.stringify(event) + '\n\n'))
  send({ type: 'task_status', status: 'running' })
  send({ type: 'model_turn', data: { turn: 4 } })
  await tick()
  assert.equal(view.entry.value.label, '正在生成用例')
  assert.equal(view.entryDetail.value, '第 4 轮')
  task = { ...task, status: 'completed' }
  send({ type: 'done', status: 'completed' })
  await tick()
  assert.equal(view.entry.value.status, 'completed')
  assert.equal(view.drawerOpen.value, false)
  assert.deepEqual(events, [['task-completed', task]])
})

test('history selection leaves the scoped running and queued counts intact', async t => {
  const tasks = [
    { id: 'queued', status: 'queued' },
    { id: 'live', status: 'running' },
    { id: 'old', status: 'failed' },
  ]
  t.mock.method(api.tasksApi, 'list', async () => tasks)
  t.mock.method(api.tasksApi, 'get', async id => tasks.find(task => task.id === id))
  t.mock.method(globalThis, 'fetch', async () => new Response(new ReadableStream()))
  const view = await setup(t, 'components/PageTaskWorkbench', { projectId: 'shop', scope: 'rules' })
  Object.assign(window, { setInterval: () => 1, clearInterval() {}, setTimeout: () => 2, clearTimeout() {} })
  await tick()
  assert.equal(view.activeTaskId.value, 'live')
  view.openDrawer()
  await view.selectAndWatchTask('old')
  assert.equal(view.entry.value.label, '1 个运行中 · 1 个排队中')
  assert.equal(view.activeTask.value.status, 'failed')
  view.drawerOpen.value = false
  view.followCurrentTask()
  await tick()
  assert.equal(view.activeTaskId.value, 'live')
})

test('defects filter by origin and status and fetch details only when requested', async t => {
  const items = [
    { id: 'm', source_kind: 'manual', status: 'open' },
    { id: 'a', source_kind: 'executable', status: 'open' },
    { id: 'b', source_kind: 'exploration', status: 'pending_confirm' },
    { id: 'c', source_kind: 'spec_conflict', status: 'closed' },
    { id: 'u', source_kind: '', status: 'open' },
  ]
  t.mock.method(globalThis, 'fetch', async () => Response.json([]))
  t.mock.method(api.defectsApi, 'list', async () => ({ items }))
  const detail = t.mock.method(api.defectsApi, 'detail', async (_, __, id) => items.find(d => d.id === id))
  const view = await setup(t, 'views/DefectsView')
  view.store.activeProjectId = 'shop'
  view.store.activeVersionId = 'v1'
  await tick()
  assert.equal(view.pageDefects.value.length, 5)
  view.selectedDefects.value = [items[0]]
  view.filterOrigin.value = 'ai'
  await tick()
  assert.deepEqual(view.selectedDefects.value, [])
  assert.deepEqual(view.statusCounts.value, { pending_confirm: 1, open: 1, closed: 1, rejected_fp: 0 })
  assert.deepEqual(view.exportTargetRows.value.map(row => row.id), ['a', 'b', 'c'])
  view.filterStatus.value = 'open'
  assert.deepEqual(view.pageDefects.value.map(row => row.id), ['a'])
  view.filterOrigin.value = 'manual'
  await tick()
  assert.deepEqual(view.pageDefects.value.map(row => row.id), ['m'])
  view.handleRowClick(items[0], { type: 'selection' })
  assert.equal(detail.mock.calls.length, 0)
  view.handleRowClick(items[0], { type: 'default' })
  await tick()
  assert.equal(view.detailDrawer.value, true)
  assert.equal(view.activeOrigin.value, 'manual')
  view.detailDrawer.value = false
  view.resetFilters()
  await view.loadDefects()
  await tick()
  assert.equal(view.pageDefects.value.length, 5)
  assert.equal(view.detailDrawer.value, false)
  assert.equal(detail.mock.calls.length, 1)
})

test('defect search matches secondary case codes and titles alongside the origin filter', async t => {
  const base = { code: 'DEF-1', title: '缺陷', root_cause: '', linked_cases: [] }
  const linked_cases = [
    { test_case_id: 'c1', code: 'TP-01', title: '购物车' },
    { test_case_id: 'c2', code: 'TP-02', title: '结算金额' },
  ]
  const view = await setup(t, 'views/DefectsView')
  view.defects.value = [
    { ...base, id: 'd1', source_kind: 'manual' },
    { ...base, id: 'd2', source_kind: 'executable', linked_cases },
  ]
  assert.equal(view.origins.ai.label, 'AI 生成')
  assert.equal(view.origins.manual.label, '人工录入')
  for (const term of ['tp-02', '结算']) {
    view.filterKeyword.value = term
    assert.deepEqual(view.pageDefects.value.map(row => row.id), ['d2'])
  }
  view.filterOrigin.value = 'manual'
  assert.deepEqual(view.pageDefects.value, [])
})

test('defect evidence defaults to the latest failure, groups identical screenshots and isolates Trace responses', async t => {
  const calls = defer(t, api.artifactsApi, 'traceInfoByUrl')
  const sources = ['new-pass', 'latest', 'older'].map((source, i) => ({
    source, kind: 'repro', outcome: i === 0 ? 'passed' : 'failed',
  }))
  const artifacts = sources.flatMap(({ source }) => [
    { source, kind: 'screenshot', status: 'available', sha256: 'same', url: source + '/shot.png' },
    { source, kind: 'screenshot', status: 'available', sha256: 'same', url: source + '/copy.png' },
    { source, kind: 'video', status: 'available', url: source + '/page.webm' },
    { source, kind: 'trace', status: 'available', name: 'trace.zip', trace_info_url: source + '/trace', url: source + '/trace.zip' },
  ])
  const view = await setup(t, 'components/DefectEvidence', reactive({ summary: { sources, artifacts } }))
  assert.equal(view.current.value.source, 'latest')
  assert.equal(view.history.value.length, 2)
  assert.equal(view.media.value.screenshot.length, 1)
  assert.equal(view.preview.value.sources.size, 3)
  assert.equal(view.file.value.url, 'latest/shot.png')
  view.selectSource('older')
  assert.equal(view.file.value.url, 'older/shot.png')
  assert.equal(view.preview.value.url, 'latest/shot.png')
  view.tab.value = 'video'
  assert.equal(view.file.value.url, 'older/page.webm')
  assert.equal(calls.length, 0)
  view.tab.value = 'trace'
  await tick()
  view.selectSource()
  await tick()
  assert.deepEqual(calls.map(call => call.args[0]), ['older/trace', 'latest/trace'])
  calls[1].resolve({ event_count: 8 })
  await tick()
  calls[0].resolve({ event_count: 3 })
  await tick()
  assert.equal(view.traceInfo.value.event_count, 8)
})

test('defect evidence does not mix missing files with another execution or merge unknown hashes', async t => {
  const sources = ['latest', 'older'].map(source => ({ source, kind: 'repro', outcome: 'failed' }))
  const artifacts = ['a.png', 'b.png'].map(url => ({ source: 'older', kind: 'screenshot', status: 'available', url }))
  const view = await setup(t, 'components/DefectEvidence', reactive({ summary: { sources, artifacts } }))
  assert.equal(view.file.value, undefined)
  view.selectSource('older')
  assert.equal(view.media.value.screenshot.length, 2)
  view.selectedIndex.value = 1
  assert.equal(view.file.value.url, 'b.png')
  view.selectSource()
  assert.equal(view.selectedIndex.value, 0)
})

test('execution results filter before pagination and reset when changing batches', async t => {
  const results = Array.from({ length: 11 }, (_, i) => ({ id: String(i), outcome: 'passed' }))
  results.push({ id: 'failed', outcome: 'failed' }, { id: 'error', outcome: 'error' }, { id: 'skip', outcome: 'skipped' })
  t.mock.method(api.runsApi, 'detail', async () => ({ results, started_at: '2026-12-20', kind: 'regression' }))
  const props = reactive({ projectId: 'a', versionId: 'v', runId: '1', modelValue: true })
  const view = await setup(t, 'components/RunDetailDrawer', props)
  await tick()
  assert.deepEqual(view.counts.value, { passed: 11, failed: 1, error: 1, skipped: 1 })
  view.page.value = 2
  assert.equal(view.rows.value.length, 4)
  view.filter.value = 'failed'
  await tick()
  assert.equal(view.page.value, 1)
  assert.deepEqual(view.rows.value.map(r => r.id), ['failed'])
  view.openResult(view.rows.value[0])
  assert.equal(view.selected.value.result.id, 'failed')
  assert.equal(view.selected.value.kind, 'regression')
  props.runId = '2'
  await tick()
  assert.equal(view.filter.value, '')
  assert.equal(view.selected.value, undefined)
  assert.equal(view.rows.value.length, 10)
})

test('project execution history ignores stale pages and starts each version on page one', async t => {
  const calls = defer(t, api.runsApi, 'history')
  const view = await setup(t, 'components/ProjectRunHistory', { projectId: 'shop', versions: [] })
  assert.deepEqual(calls[0].args, ['shop', '', 1, 10])
  calls[0].resolve({ total: 20, items: [] })
  await tick()
  view.page.value = 2
  await tick()
  view.version.value = 'v2'
  await tick()
  assert.deepEqual(calls[2].args, ['shop', 'v2', 1, 10])
  calls[2].resolve({ total: 1, items: [{ id: 'new' }] })
  await tick()
  calls[1].resolve({ total: 20, items: [{ id: 'stale' }] })
  await tick()
  assert.equal(view.items.value[0].id, 'new')
  assert.equal(view.total.value, 1)
  assert.equal(view.loading.value, false)
})

test('script generation blocks double clicks, overlapping selections and active tasks after reload', async t => {
  t.mock.method(globalThis, 'fetch', async () => Response.json([]))
  t.mock.method(ElMessage, 'success', () => {})
  t.mock.method(api.runsApi, 'check', async (_, __, { case_ids }) => ({ total: case_ids.length, unapproved: 0 }))
  let active = ['a']
  t.mock.method(api.testCasesApi, 'generatingCases', async () => active)
  const calls = defer(t, api.testCasesApi, 'generateScripts')
  const view = await setup(t, 'views/TestCasesView')
  view.store.user = { role: 'qa' }
  view.store.activeProjectId = 'shop'
  view.store.activeVersionId = 'v1'
  view.store.versions = [{ id: 'v1' }]
  await tick()
  view.selectedCases.value = [{ id: 'a' }, { id: 'b' }]
  await tick()
  assert.match(view.generationReason.value, /1 条用例已有脚本生成任务/)
  await view.handleGenerateScripts()
  assert.equal(calls.length, 0)
  view.selectedCases.value = [{ id: 'b' }]
  await tick()
  const pending = view.handleGenerateScripts()
  await view.handleGenerateScripts()
  assert.equal(calls.length, 1)
  active = ['a', 'b']
  calls[0].resolve({ task_id: 'one' })
  await pending
  await view.handleGenerateScripts()
  assert.equal(calls.length, 1)
  active = ['a']
  await view.refreshGeneration()
  assert.equal(view.generationReason.value, '')
})

test('core regression reuses verified scripts and never runs an empty recommendation as the full pool', async t => {
  t.mock.method(globalThis, 'fetch', async () => Response.json([]))
  t.mock.method(ElMessage, 'success', () => {})
  const warn = t.mock.method(ElMessage, 'warning', () => {})
  const items = ['ready', 'product_defect', 'stale'].map((status, i) => ({
    id: String(i), baseline_readiness: { status, runnable: status !== 'stale' },
  }))
  t.mock.method(api.testCasesApi, 'baselineRegression', async () => ({ items, candidates: [] }))
  const run = t.mock.method(api.runsApi, 'triggerBaselineRegression', async (_, { case_ids }) =>
    ({ case_count: case_ids.length || 2, skipped_count: case_ids.length ? 0 : 1, task_id: 'one' }))
  const view = await setup(t, 'views/RegressionView')
  view.store.activeProjectId = 'shop'
  view.store.versions = [{ id: 'base', is_baseline: true }]
  await tick()
  assert.equal(view.handleGenerateRegressionScripts, undefined)
  assert.equal(view.openAiGenDialog, undefined)
  assert.equal(view.runnableCount.value, 2)
  await view.handleRunRegression()
  assert.match(warn.mock.calls[0].arguments[0], /跳过 1 条/)
  view.selectedCases.value = [items[1]]
  await view.handleRunRegression()
  view.selectedCases.value = [items[2]]
  await view.handleRunRegression()
  for (const ids of [[], ['2'], ['0']]) {
    view.diffResult.value = { matched_case_ids: ids }
    await view.handleRunRegression(true)
  }
  assert.deepEqual(run.mock.calls.map(c => c.arguments[1].case_ids), [[], ['1'], ['0']])
})

test('module view keeps grouped index order across pages and counts selected rows on other pages', async t => {
  const rows = Array.from({ length: 12 }, (_, i) => ({ id: String(i), module: i % 2 ? '支付' : '结算' }))
  const cleared = t.mock.method(ElMessage, 'info', () => {})
  t.mock.method(globalThis, 'fetch', async () => Response.json([]))
  t.mock.method(api.testCasesApi, 'index', async () => rows)
  t.mock.method(api.testCasesApi, 'page', async (_, __, ids) => rows.filter(r => ids.includes(r.id)))
  const view = await setup(t, 'views/TestCasesView')
  view.store.activeProjectId = 'shop'
  view.store.activeVersionId = 'v1'
  await tick()
  view.groupByModule.value = true
  await tick()
  const span = rowIndex => view.moduleSpan({ column: { columnKey: 'module' }, rowIndex })
  assert.deepEqual(view.pageCases.value.map(r => r.id), ['0', '2', '4', '6', '8', '10', '1', '3', '5', '7'])
  assert.deepEqual(span(0), [6, 1])
  assert.deepEqual(span(1), [0, 0])
  assert.deepEqual(span(6), [4, 1])
  view.selectedCases.value = [rows[3]]
  view.casePage.value = 2
  await tick()
  assert.deepEqual(span(0), [2, 1])
  assert.equal(view.selectedElsewhere.value, 1)
  view.groupByModule.value = false
  await tick()
  assert.equal(view.casePage.value, 1)
  assert.equal(view.selectedElsewhere.value, 0)
  view.filterDefect.value = false
  view.filterModule.value = ''
  assert.equal(view.extraFilterCount.value, 2)
  await tick()
  assert.equal(cleared.mock.callCount(), 1)
  assert.equal(view.selectedCases.value.length, 0)
})

test('rule browser follows filtered records, separates labeled paragraphs and preserves source', async t => {
  const view = await setup(t, 'views/RulesKnowledgeView')
  const content = '【需求】满 100 元立减 10 元。【冲突】未减免。'
  view.rules.value = [
    { id: 'a', code: 'A', title: '金额', module: '订单', content },
    { id: 'b', code: 'B', title: '下单', module: '订单', content: '【接口】\n`POST /orders`' },
  ]
  assert.deepEqual(view.ruleSections.value.map(s => s.heading), ['需求', '冲突'])
  assert.equal(view.ruleGroups.value[0].rows.length, 2)
  view.filterKeyword.value = '下单'
  assert.equal(view.selectedRule.value.id, 'b')
  assert.deepEqual(view.ruleSections.value, [])
  view.filterKeyword.value = '无匹配'
  assert.equal(view.selectedRule.value, undefined)
  assert.equal(view.rules.value[0].content, content)
})

test('unresolved defect view matches the cockpit and retains separate status filters', async t => {
  const view = await setup(t, 'views/DefectsView')
  view.defects.value = ['open', 'pending_confirm', 'closed', 'rejected_fp'].map(status => ({ status }))
  view.filterStatus.value = 'unresolved'
  assert.deepEqual(view.filteredDefects.value.map(d => d.status), ['open', 'pending_confirm'])
  view.filterStatus.value = 'open'
  assert.equal(view.filteredDefects.value.length, 1)
})

test('report preview deduplicates the title and handles legacy missing scores without editing stored reports', async t => {
  const view = await setup(t, 'views/ReportsView')
  const content_md = '# 商城报告\n质量评分 None / 100\n质量评分 0 / 100'
  view.reports.value = [{ id: 'one', title: '商城报告', content_md }]
  assert.equal(view.previewMarkdown.value.trim(), '质量评分未评估\n质量评分 0 / 100')
  assert.equal(view.reports.value[0].content_md, content_md)
})

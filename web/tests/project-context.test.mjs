import assert from 'node:assert/strict'
import { before, beforeEach, test } from 'node:test'
import { createPinia } from 'pinia'
import { loadModule, storage } from './app-environment.mjs'

let useAppStore, projectsApi, store

before(async () => {
  useAppStore = (await loadModule('/src/stores/app.ts')).useAppStore
  projectsApi = (await loadModule('/src/api/index.ts')).projectsApi
})

beforeEach(() => {
  storage.clear()
  store = useAppStore(createPinia())
  store.user = { role: 'qa' }
})

test('an empty project list finishes initialization and removes stale selections', async t => {
  storage.set('aqa_active_project_id', 'removed')
  storage.set('aqa_active_version_id', 'old')
  t.mock.method(projectsApi, 'list', async () => [])
  await store.loadProjects()
  assert.equal(store.projectsReady, true)
  assert.equal(store.activeProjectId, '')
  assert.equal(store.activeVersionId, '')
  assert.equal(storage.size, 0)
})

test('only a selected subversion with a write role enables creation', async t => {
  t.mock.method(projectsApi, 'listVersions', async () => [{ id: 'base', is_baseline: true }, { id: 'v1' }])
  await store.selectProject('first')
  assert.equal(store.canWriteVersion, false)
  store.selectVersion('v1')
  assert.equal(store.canWriteVersion, true)
  store.user = { role: 'viewer' }
  assert.equal(store.canWriteVersion, false)
})

test('the default baseline displays as 全部版本 without renaming stored or custom versions', async t => {
  const baseline = { id: 'base', name: 'develop_基线版本', is_baseline: true }
  t.mock.method(projectsApi, 'listVersions', async () => [
    baseline,
    { id: 'v1', name: 'v1.0.0', is_baseline: false },
  ])
  await store.selectProject('first')
  assert.equal(store.activeVersionLabel, '全部版本')
  assert.equal(store.activeVersion.name, 'develop_基线版本')
  assert.equal(store.canWriteVersion, false)
  store.selectVersion('v1')
  assert.equal(store.activeVersionLabel, 'v1.0.0')
  assert.equal(store.canWriteVersion, true)
  baseline.name = '自定义汇总'
  await store.refreshVersions('base')
  assert.equal(store.activeVersionLabel, '自定义汇总')
})

test('only the legacy system description is translated for the version directory', async () => {
  const { versionDescription } = await loadModule('/src/utils/labels.ts')
  const description = '项目基线版本：聚合所有子版本的需求、用例、缺陷与测试结果'
  assert.equal(versionDescription({ is_baseline: true, description }), '在这里查看所有子版本的需求、用例、缺陷和测试结果。')
  assert.equal(versionDescription({ is_baseline: false, description }), description)
  assert.equal(versionDescription({ is_baseline: true, description: '自定义说明' }), '自定义说明')
})

test('rapid A → B → A switches ignore the first A response', async t => {
  const calls = []
  t.mock.method(projectsApi, 'listVersions', () => new Promise(resolve => calls.push(resolve)))
  const first = store.selectProject('A')
  const second = store.selectProject('B')
  const last = store.selectProject('A')
  // 故意让第一次 A 最后返回。只比项目 ID 无法识别这份过期结果，还需要区分请求顺序。
  calls[2]([{ id: 'new' }])
  await last
  calls[1]([{ id: 'other' }])
  calls[0]([{ id: 'stale' }])
  await Promise.all([first, second])
  assert.equal(store.activeVersionId, 'new')
  assert.equal(storage.get('aqa_active_version_id'), 'new')
})

test('a pending project request cannot restore data after logout', async t => {
  let finish
  t.mock.method(projectsApi, 'list', () => new Promise(resolve => { finish = resolve }))
  const load = store.loadProjects()
  store.clearSession()
  finish([{ id: 'old' }])
  await load
  assert.deepEqual(store.projects, [])
  assert.equal(store.projectsReady, false)
  assert.equal(store.loadingContext, false)
})

test('failed loads keep the login and can be retried from the header', async t => {
  const list = t.mock.method(projectsApi, 'list', async () => [])
  list.mock.mockImplementationOnce(async () => { throw new Error('offline') })
  await store.switchProject()
  assert.equal(store.isAuthenticated, true)
  assert.ok(store.contextError)
  await store.switchProject()
  assert.equal(store.contextError, '')
  assert.equal(store.projectsReady, true)
})

import assert from 'node:assert/strict'
import { before, test } from 'node:test'
import { loadModule } from './app-environment.mjs'

let cases, defects
before(async () => {
  const api = await loadModule('/src/api/index.ts')
  cases = api.testCasesApi
  defects = api.defectsApi
})

function capture(t) {
  const requests = []
  t.mock.method(globalThis, 'fetch', async url => {
    requests.push(new URL(url, 'http://localhost'))
    return new Response('[]', { headers: { 'content-type': 'application/json' } })
  })
  return requests
}

test('case index preserves filters, pages send only visible IDs, details request the complete record', async t => {
  const calls = capture(t)
  await cases.index('orders', 'v1', { status: 'approved', in_regression: false })
  assert.equal(calls[0].searchParams.get('index_only'), 'true')
  assert.equal(calls[0].searchParams.get('in_regression'), 'false')
  assert.equal(calls[0].searchParams.get('status'), 'approved')
  assert.deepEqual(await cases.page('orders', 'v1', []), [])
  assert.equal(calls.length, 1)
  await cases.page('orders', 'v1', ['c1', 'c10'])
  assert.deepEqual(calls[1].searchParams.getAll('ids'), ['c1', 'c10'])
  assert.equal(calls[1].searchParams.get('summary'), 'true')
  assert.equal(calls[1].searchParams.get('limit'), '2')
  await cases.detail('orders', 'v1', 'c1')
  assert.equal(calls[2].pathname, '/api/v1/projects/orders/versions/v1/test-cases/c1')
  assert.equal(calls[2].search, '')
})

test('baseline and defect lists omit large payloads, defect detail retains version scope', async t => {
  const calls = capture(t)
  await cases.baselineRegression('orders')
  await defects.list('orders', 'v1', { severity: 'major', offset: 20, limit: 10 })
  await defects.detail('orders', 'v1', 'd2')
  assert.equal(calls[0].searchParams.get('summary'), 'true')
  assert.equal(calls[1].searchParams.get('summary'), 'true')
  assert.equal(calls[1].searchParams.get('severity'), 'major')
  assert.equal(calls[1].searchParams.get('offset'), '20')
  assert.equal(calls[1].searchParams.get('limit'), '10')
  assert.equal(calls[2].pathname, '/api/v1/projects/orders/versions/v1/defects/d2')
  assert.equal(calls[2].search, '')
})

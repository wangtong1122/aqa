import assert from 'node:assert/strict'
import { beforeEach, test } from 'node:test'
import { loadModule, storage } from './app-environment.mjs'

const client = await loadModule('/src/api/client.ts')
beforeEach(() => storage.clear())

test('network and gateway failures show recovery guidance without raw HTML', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async () => { throw new TypeError('Failed to fetch') })
  await assert.rejects(client.request('/projects'), /网络/)
  await assert.rejects(client.uploadForm('/import', new FormData()), /网络/)
  fetch.mock.mockImplementation(async () => new Response('<html>upstream error</html>', { status: 502 }))
  await assert.rejects(client.downloadFile('/export', 'file'), e =>
    e.status === 502 && !e.message.includes('<html>') && e.message.includes('重试'))
})

test('cancellation and structured business errors retain their original meaning', async t => {
  const aborted = AbortSignal.abort()
  const fetch = t.mock.method(globalThis, 'fetch', async () => { throw aborted.reason })
  await assert.rejects(client.request('/projects', { signal: aborted }), e => e === aborted.reason)
  const detail = { message: '请检查用例', errors: ['缺少预期'] }
  fetch.mock.mockImplementation(async () => Response.json({ detail }, { status: 409 }))
  await assert.rejects(client.request('/cases'), e =>
    e.status === 409 && e.message === detail.message && e.guardErrors[0] === '缺少预期')
})

test('a late 401 cannot log out a newer login, current 401 still clears it', async t => {
  let finish
  const handler = t.mock.fn()
  client.registerUnauthorizedHandler(handler)
  t.mock.method(globalThis, 'fetch', () => new Promise(resolve => { finish = resolve }))
  client.setStoredToken('previous')
  const previous = client.request('/projects')
  client.setStoredToken('current')
  finish(Response.json({ detail: '过期' }, { status: 401 }))
  await assert.rejects(previous, /过期/)
  assert.equal(handler.mock.callCount(), 0)
  const current = client.request('/projects')
  finish(Response.json({ detail: '过期' }, { status: 401 }))
  await assert.rejects(current, /过期/)
  assert.equal(handler.mock.callCount(), 1)
})

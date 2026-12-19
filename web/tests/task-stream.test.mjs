import assert from 'node:assert/strict'
import { before, test } from 'node:test'
import { loadModule } from './app-environment.mjs'

let subscribeTaskStream, tasksApi
before(async () => {
  subscribeTaskStream = (await loadModule('/src/api/client.ts')).subscribeTaskStream
  tasksApi = (await loadModule('/src/api/index.ts')).tasksApi
})

function subscribe(t, wire, onEvent) {
  const bytes = new TextEncoder().encode(wire)
  const body = new ReadableStream({
    start(controller) {
      // Force CR/LF, frame boundaries and multi-byte characters into separate chunks.
      for (const byte of bytes) controller.enqueue(Uint8Array.of(byte))
      controller.close()
    },
  })
  t.mock.method(globalThis, 'fetch', async (_, options) => {
    assert.equal(options.headers['Last-Event-ID'], '23')
    return new Response(body, { headers: { 'content-type': 'text/event-stream' } })
  })
  return new Promise((resolve, reject) => {
    subscribeTaskStream('task', { cursor: '23', onEvent, onDone: resolve, onError: reject })
  })
}

test('reads progress across chunk boundaries, ignores keepalives and reports completion once', async t => {
  const events = []
  const status = await subscribe(t,
    ': ping\r\n\r\nid: 24\r\ndata: {"type":"step","message":"已保存"}\r\n\r\n' +
    'data: {"type":"done","status":"completed"}\n\n', event => events.push(event))
  assert.deepEqual(events, [{ type: 'step', message: '已保存' }])
  assert.equal(status, 'completed')
})

test('unexpected EOF is a lost connection, not a completed task', async t => {
  await assert.rejects(subscribe(t, 'data: {"type":"step"}\n\n', () => {}), /连接中断/)
})

test('cleanup never falls back to deleting the entire scope on an older server', async t => {
  const body = { project_id: 'A', scope: 'test_cases', task_ids: ['finished-1'] }
  const calls = []
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    calls.push([url, options.method, JSON.parse(options.body)])
    return new Response('Not Found', { status: 404 })
  })
  await assert.rejects(tasksApi.cleanup(body), { status: 404 })
  assert.deepEqual(calls, [['/api/v1/tasks/cleanup-selected', 'POST', body]])
})

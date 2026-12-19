import { after } from 'node:test'
import { createServer } from 'vite'

// Use the app's existing TypeScript loader and path aliases without opening a port.
const server = await createServer({
  server: { middlewareMode: true, ws: false, watch: null },
  optimizeDeps: { noDiscovery: true },
})
export const loadModule = path => server.ssrLoadModule(path)
export const storage = new Map()
// 保存完整属性描述符，测试结束时才能恢复不同 Node 版本原有的 localStorage 行为。
const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
Object.defineProperty(globalThis, 'localStorage', {
  configurable: true,
  value: {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  },
})

after(async () => {
  await server.close()
  if (original) Object.defineProperty(globalThis, 'localStorage', original)
  else delete globalThis.localStorage
})

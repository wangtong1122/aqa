import { onScopeDispose } from 'vue'

// 每组独立资源使用一个序号。即便 A → B → A 回到原项目，也只有最后一次加载能更新界面。
export function useLatestRequest() {
  let revision = 0
  onScopeDispose(() => { revision++ })
  return () => {
    const current = ++revision
    return () => current === revision
  }
}

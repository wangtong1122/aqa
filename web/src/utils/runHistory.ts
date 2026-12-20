import { ref, shallowRef, watch } from 'vue'
import { useLatestRequest } from './useLatestRequest'

export const runKinds: Record<string, string> = {
  requirement: '需求测试', regression: '回归测试', repro: '缺陷复现', trial: '脚本试跑',
}
export const runStates: Record<string, string> = {
  running: '执行中', queued: '排队中', completed: '已完成', failed: '执行失败', cancelled: '已取消',
}
export const outcomes: Record<string, { label: string; pill: string }> = {
  passed: { label: '通过', pill: 'pill-success' },
  failed: { label: '失败', pill: 'pill-danger' },
  error: { label: '异常', pill: 'pill-warning' },
  skipped: { label: '跳过', pill: 'pill-muted' },
}

export function useRunHistory<T>(fetchPage: (page: number, size: number) => Promise<{ items: T[]; total: number }>) {
  const page = ref(1)
  const pageSize = 10
  const total = ref(0)
  const items = shallowRef<T[]>([])
  const error = ref('')
  const loading = ref(false)
  const begin = useLatestRequest()

  async function load() {
    const current = begin()
    loading.value = true
    error.value = ''
    try {
      const data = await fetchPage(page.value, pageSize)
      if (!current()) return
      items.value = data.items
      total.value = data.total
      page.value = Math.min(page.value, Math.max(1, Math.ceil(data.total / pageSize)))
    } catch (e) {
      if (current()) error.value = e instanceof Error ? e.message : '加载执行记录失败'
    } finally {
      if (current()) loading.value = false
    }
  }
  watch(page, load, { immediate: true })
  return { page, pageSize, items, total, loading, error, load }
}

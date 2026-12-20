import { computed, onScopeDispose, ref, watch } from 'vue'
import { testCasesApi } from '@/api'
import { useLatestRequest } from './useLatestRequest'

// 普通用例和核心回归共享脚本。工作台按版本和类型分页，不能用它的当前页判断是否正在生成。
export function useScriptGeneration(project: () => string, targets: () => { id: string }[]) {
  const generatingIds = ref(new Set<string>())
  const latest = useLatestRequest()
  let disposed = false
  let timer: ReturnType<typeof setTimeout> | undefined

  const scriptBusyReason = computed(() => {
    const count = targets().filter(row => generatingIds.value.has(row.id)).length
    return count ? `${count} 条用例已有脚本生成任务，请等待结束或只勾选其他用例` : ''
  })

  async function refreshGeneration() {
    if (disposed) return
    const current = latest()
    clearTimeout(timer)
    if (!project()) return
    try {
      const ids = await testCasesApi.generatingCases(project())
      if (current()) generatingIds.value = new Set(ids)
    } catch {
      // 状态查询失败时保留已知占用。提交时服务端仍会在事务内核对。
    }
    if (current() && generatingIds.value.size) timer = setTimeout(refreshGeneration, 5000)
  }

  function markGenerating(projectId: string, ids: string[]) {
    if (projectId !== project()) return
    ids.forEach(id => generatingIds.value.add(id))
    void refreshGeneration()
  }

  watch(project, () => {
    generatingIds.value = new Set()
    void refreshGeneration()
  }, { immediate: true })
  window.addEventListener?.('focus', refreshGeneration)
  onScopeDispose(() => {
    disposed = true
    clearTimeout(timer)
    window.removeEventListener?.('focus', refreshGeneration)
  })
  return { generatingIds, scriptBusyReason, markGenerating, refreshGeneration }
}

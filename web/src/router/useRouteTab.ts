import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'

// 快捷跳转和手动切换共用同一个标签状态，刷新后仍停留在当前标签。
export function useRouteTab(defaultTab: string, tabs: string[]) {
  const route = useRoute()
  const router = useRouter()
  return computed({
    get() {
      const tab = route.query.tab
      return typeof tab === 'string' && tabs.includes(tab) ? tab : defaultTab
    },
    set(tab: string) {
      void router.replace({ query: { ...route.query, tab: tab === defaultTab ? undefined : tab } })
    },
  })
}

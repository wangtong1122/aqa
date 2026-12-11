import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { authApi, projectsApi, tasksApi } from '@/api'
import { getStoredToken, setStoredToken, subscribeTaskStream } from '@/api/client'
import type { AgentTaskItem, ProjectSummary, ProjectVersion, TaskEventItem, UserInfo } from '@/types/api'

const PROJECT_KEY = 'aqa_active_project_id'
const VERSION_KEY = 'aqa_active_version_id'

export const useAppStore = defineStore('app', () => {
  // ---- 鉴权状态
  const token = ref<string>(getStoredToken())
  const user = ref<UserInfo | null>(null)
  const authReady = ref(false)

  // ---- 全局项目与版本上下文
  const projects = ref<ProjectSummary[]>([])
  const activeProjectId = ref<string>(localStorage.getItem(PROJECT_KEY) || '')
  const versions = ref<ProjectVersion[]>([])
  const activeVersionId = ref<string>(localStorage.getItem(VERSION_KEY) || '')
  const loadingContext = ref(false)

  // ---- 实时后台 AI 任务抽屉
  const taskDrawerOpen = ref(false)
  const recentTasks = ref<AgentTaskItem[]>([])
  const activeTaskId = ref<string>('')
  const activeTask = ref<AgentTaskItem | null>(null)
  const taskEvents = ref<TaskEventItem[]>([])
  const taskStreaming = ref(false)
  const lastCompletedSeq = ref(0)
  const lastCompletedWorkflow = ref('')

  let stopSse: (() => void) | null = null
  let pollTimer: number | null = null
  let taskCompleteCallback: (() => void) | null = null

  const isAuthenticated = computed(() => Boolean(user.value))
  const activeProject = computed(() => projects.value.find((p) => p.id === activeProjectId.value) || null)
  const activeVersion = computed(() => versions.value.find((v) => v.id === activeVersionId.value) || null)
  const runningTaskCount = computed(() => recentTasks.value.filter((t) => t.status === 'running').length)

  async function initAuth(): Promise<boolean> {
    if (!token.value) {
      user.value = null
      authReady.value = true
      return false
    }
    try {
      const me = await authApi.me()
      user.value = me
      authReady.value = true
      return true
    } catch {
      user.value = null
      setStoredToken('')
      token.value = ''
      authReady.value = true
      return false
    }
  }

  async function login(username: string, password: string): Promise<void> {
    const resp = await authApi.login(username, password)
    token.value = resp.access_token
    setStoredToken(resp.access_token)
    user.value = resp.user
    authReady.value = true
    await loadProjects()
  }

  async function logout(): Promise<void> {
    try {
      await authApi.logout()
    } catch {
      // 忽略网络错误，确保本地状态清空
    }
    clearSession()
  }

  function clearSession(): void {
    stopWatchingTask()
    token.value = ''
    setStoredToken('')
    user.value = null
    projects.value = []
    versions.value = []
    recentTasks.value = []
  }

  async function loadProjects(): Promise<void> {
    loadingContext.value = true
    try {
      const list = await projectsApi.list()
      projects.value = list
      if (!list.length) {
        activeProjectId.value = ''
        versions.value = []
        activeVersionId.value = ''
        return
      }
      const exists = list.some((p) => p.id === activeProjectId.value)
      const targetProjectId = exists ? activeProjectId.value : list[0].id
      await selectProject(targetProjectId)
    } finally {
      loadingContext.value = false
    }
  }

  async function selectProject(projectId: string): Promise<void> {
    activeProjectId.value = projectId
    localStorage.setItem(PROJECT_KEY, projectId)
    await refreshVersions()
    await refreshTasks()
  }

  async function refreshVersions(preferVersionId?: string): Promise<void> {
    if (!activeProjectId.value) {
      versions.value = []
      activeVersionId.value = ''
      return
    }
    const list = await projectsApi.listVersions(activeProjectId.value)
    versions.value = list
    if (!list.length) {
      activeVersionId.value = ''
      localStorage.removeItem(VERSION_KEY)
      return
    }
    if (preferVersionId && list.some((v) => v.id === preferVersionId)) {
      selectVersion(preferVersionId)
    } else if (list.some((v) => v.id === activeVersionId.value)) {
      // 保留当前选中版本
    } else {
      selectVersion(list[0].id)
    }
  }

  function selectVersion(versionId: string): void {
    activeVersionId.value = versionId
    localStorage.setItem(VERSION_KEY, versionId)
  }

  async function refreshTasks(): Promise<void> {
    if (!user.value) return
    try {
      recentTasks.value = await tasksApi.list(activeProjectId.value || undefined)
    } catch {
      // 忽略偶发加载失败
    }
  }

  function stopWatchingTask(): void {
    if (stopSse) {
      stopSse()
      stopSse = null
    }
    if (pollTimer !== null) {
      window.clearInterval(pollTimer)
      pollTimer = null
    }
    taskStreaming.value = false
  }

  async function openTaskStream(taskId: string, onComplete?: () => void): Promise<void> {
    stopWatchingTask()
    taskDrawerOpen.value = true
    activeTaskId.value = taskId
    taskEvents.value = []
    taskCompleteCallback = onComplete || null

    try {
      const detail = await tasksApi.get(taskId)
      activeTask.value = detail
      taskEvents.value = [...(detail.events || [])]
      if (detail.status === 'completed' || detail.status === 'failed' || detail.status === 'cancelled') {
        await refreshTasks()
        return
      }
    } catch {
      // 继续尝试 SSE 订阅
    }

    taskStreaming.value = true
    const seenKeys = new Set<string>(taskEvents.value.map((e) => `${e.ts || ''}|${e.type}|${e.message || ''}`))

    const finalizeTask = async () => {
      stopWatchingTask()
      try {
        const finalDetail = await tasksApi.get(taskId)
        activeTask.value = finalDetail
        if (finalDetail.events?.length) {
          taskEvents.value = finalDetail.events
        }
        lastCompletedWorkflow.value = finalDetail.workflow
        lastCompletedSeq.value += 1
      } catch {
        // 忽略
      }
      await refreshTasks()
      if (taskCompleteCallback) {
        const cb = taskCompleteCallback
        taskCompleteCallback = null
        cb()
      }
    }

    stopSse = subscribeTaskStream(taskId, {
      onEvent: (ev) => {
        const key = `${ev.ts || ''}|${ev.type}|${ev.message || ''}`
        if (!seenKeys.has(key)) {
          seenKeys.add(key)
          taskEvents.value.push(ev)
        }
      },
      onDone: () => {
        void finalizeTask()
      },
      onError: () => {
        // SSE 中断时降级轮询
        if (pollTimer === null) {
          pollTimer = window.setInterval(async () => {
            try {
              const t = await tasksApi.get(taskId)
              activeTask.value = t
              taskEvents.value = t.events || []
              if (t.status === 'completed' || t.status === 'failed' || t.status === 'cancelled') {
                void finalizeTask()
              }
            } catch {
              // 忽略单次轮询失败
            }
          }, 2500)
        }
      },
    })
    await refreshTasks()
  }

  async function openTaskList(): Promise<void> {
    taskDrawerOpen.value = true
    await refreshTasks()
    if (!activeTaskId.value && recentTasks.value.length > 0) {
      await openTaskStream(recentTasks.value[0].id)
    }
  }

  async function cancelTask(taskId: string): Promise<{ cancelled: boolean; task_id: string; container_ref: string }> {
    const resp = await tasksApi.cancel(taskId)
    if (activeTaskId.value === taskId) {
      stopWatchingTask()
      try {
        const updated = await tasksApi.get(taskId)
        activeTask.value = updated
        taskEvents.value = updated.events || []
      } catch {
        // 忽略刷新异常
      }
    }
    await refreshTasks()
    return resp
  }

  function closeTaskDrawer(): void {
    taskDrawerOpen.value = false
  }

  return {
    token,
    user,
    authReady,
    isAuthenticated,
    projects,
    activeProjectId,
    activeProject,
    versions,
    activeVersionId,
    activeVersion,
    loadingContext,
    taskDrawerOpen,
    recentTasks,
    activeTaskId,
    activeTask,
    taskEvents,
    taskStreaming,
    runningTaskCount,
    lastCompletedSeq,
    lastCompletedWorkflow,
    initAuth,
    login,
    logout,
    clearSession,
    loadProjects,
    selectProject,
    refreshVersions,
    selectVersion,
    refreshTasks,
    openTaskStream,
    openTaskList,
    cancelTask,
    closeTaskDrawer,
    stopWatchingTask,
  }
})

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { authApi, projectsApi, tasksApi } from '@/api'
import { getStoredToken, setStoredToken } from '@/api/client'
import type { ProjectSummary, ProjectVersion, UserInfo } from '@/types/api'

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

  // ---- 跨页面任务完成信号（供驾驶舱、缺陷中心等视图监听刷新）
  const lastCompletedSeq = ref(0)
  const lastCompletedWorkflow = ref('')

  const isAuthenticated = computed(() => Boolean(user.value))
  const activeProject = computed(() => projects.value.find((p) => p.id === activeProjectId.value) || null)
  const activeVersion = computed(() => versions.value.find((v) => v.id === activeVersionId.value) || null)
  const isBaselineActive = computed(() => Boolean(activeVersion.value?.is_baseline))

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
    token.value = ''
    setStoredToken('')
    user.value = null
    projects.value = []
    versions.value = []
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
    // 版本属于项目。切换时先清空旧值，避免各页面用新项目和旧版本发起请求。
    if (projectId !== activeProjectId.value) {
      versions.value = []
      activeVersionId.value = ''
      localStorage.removeItem(VERSION_KEY)
    }
    activeProjectId.value = projectId
    localStorage.setItem(PROJECT_KEY, projectId)
    await refreshVersions()
  }

  async function refreshVersions(preferVersionId?: string): Promise<void> {
    if (!activeProjectId.value) {
      versions.value = []
      activeVersionId.value = ''
      return
    }
    const projectId = activeProjectId.value
    const list = await projectsApi.listVersions(projectId)
    if (activeProjectId.value !== projectId) return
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

  function notifyTaskCompleted(workflow: string): void {
    lastCompletedWorkflow.value = workflow
    lastCompletedSeq.value += 1
  }

  async function cancelTask(taskId: string): Promise<{ cancelled: boolean; task_id: string; container_ref: string }> {
    return tasksApi.cancel(taskId)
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
    isBaselineActive,
    loadingContext,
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
    notifyTaskCompleted,
    cancelTask,
  }
})

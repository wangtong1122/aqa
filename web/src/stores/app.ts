import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { versionLabel } from '@/utils/labels'
import { authApi, projectsApi } from '@/api'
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
  const activeProjectId = ref('')
  const versions = ref<ProjectVersion[]>([])
  const activeVersionId = ref('')
  const loadingContext = ref(false)
  const projectsReady = ref(false)
  const contextError = ref('')
  let projectRequest = 0
  let versionRequest = 0

  // ---- 跨页面任务完成信号（供驾驶舱、缺陷中心等视图监听刷新）
  const lastCompletedSeq = ref(0)
  const canEdit = computed(() => user.value?.role === 'qa' || user.value?.role === 'admin')

  const isAuthenticated = computed(() => Boolean(user.value))
  const activeProject = computed(() => projects.value.find((p) => p.id === activeProjectId.value) || null)
  const activeVersion = computed(() => versions.value.find((v) => v.id === activeVersionId.value) || null)
  const activeVersionLabel = computed(() => activeVersion.value ? versionLabel(activeVersion.value) : '')
  const isBaselineActive = computed(() => Boolean(activeVersion.value?.is_baseline))

  const canWriteVersion = computed(() => canEdit.value && !!activeVersion.value && !isBaselineActive.value)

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
    // 退出时让两类在途请求同时失效，防止旧会话的响应重新填充已清空的项目和版本。
    projectRequest++
    versionRequest++
    projectsReady.value = false
    loadingContext.value = false
    contextError.value = ''
    projects.value = []
    activeProjectId.value = ''
    versions.value = []
    activeVersionId.value = ''
  }

  async function loadProjects(preferredProjectId?: string): Promise<void> {
    const request = ++projectRequest
    loadingContext.value = true
    contextError.value = ''
    try {
      const list = await projectsApi.list()
      if (request !== projectRequest) return
      projects.value = list
      projectsReady.value = true
      const saved = preferredProjectId || activeProjectId.value || localStorage.getItem(PROJECT_KEY)
      const project = list.find(p => p.id === saved) || list[0]
      await selectProject(project?.id || '')
    } catch (err) {
      if (request !== projectRequest) return
      contextError.value ||= '项目列表加载失败，请重试。'
      throw err
    } finally {
      if (request === projectRequest) loadingContext.value = false
    }
  }

  // 手动切换和重试由顶栏统一展示失败状态。依赖加载结果的业务操作仍需接收异常。
  async function switchProject(projectId?: string): Promise<void> {
    try {
      if (projectId) await selectProject(projectId)
      else await loadProjects()
    } catch {
      // contextError 已保留失败原因。
    }
  }

  async function selectProject(projectId: string): Promise<void> {
    // 只有首次恢复上次项目时才读取持久化版本。手动切换时先清空旧版本，避免页面短暂拼出跨项目请求。
    const restore = !activeProjectId.value && projectId === localStorage.getItem(PROJECT_KEY)
    const preferred = restore ? localStorage.getItem(VERSION_KEY) || undefined : undefined
    if (projectId !== activeProjectId.value) {
      versions.value = []
      activeVersionId.value = ''
    }
    activeProjectId.value = projectId
    if (projectId) localStorage.setItem(PROJECT_KEY, projectId)
    else localStorage.removeItem(PROJECT_KEY)
    await refreshVersions(preferred)
  }

  async function refreshVersions(preferVersionId?: string): Promise<void> {
    const request = ++versionRequest
    const projectId = activeProjectId.value
    contextError.value = ''
    try {
      const list = projectId ? await projectsApi.listVersions(projectId) : []
      // 同一项目也可能连续刷新多次，只有最新请求可以更新版本列表和当前选择。
      if (request !== versionRequest) return
      versions.value = list
      const selected = list.find(v => v.id === preferVersionId)
        || list.find(v => v.id === activeVersionId.value)
        || list[0]
      selectVersion(selected?.id || '')
    } catch (err) {
      if (request !== versionRequest) return
      contextError.value = '版本列表加载失败，请重试。'
      throw err
    }
  }

  function selectVersion(versionId: string): void {
    activeVersionId.value = versionId
    if (versionId) localStorage.setItem(VERSION_KEY, versionId)
    else localStorage.removeItem(VERSION_KEY)
  }

  function notifyTaskCompleted(): void {
    lastCompletedSeq.value += 1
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
    activeVersionLabel,
    isBaselineActive,
    loadingContext,
    lastCompletedSeq,
    projectsReady,
    contextError,
    canEdit,
    canWriteVersion,
    initAuth,
    login,
    logout,
    clearSession,
    loadProjects,
    switchProject,
    selectProject,
    refreshVersions,
    selectVersion,
    notifyTaskCompleted,
  }
})

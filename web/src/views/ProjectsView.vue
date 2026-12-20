<script setup lang="ts">
import { useLatestRequest } from '@/utils/useLatestRequest'
import { useMedia } from '@/utils/useMedia'
import ConcurrencySelect from '@/components/ConcurrencySelect.vue'
import WorkspacePanel from '@/components/WorkspacePanel.vue'
import { Ellipsis, Folder, Package, BriefcaseBusiness, Users, ChevronDown, CircleCheck } from '@lucide/vue'
import { computed, nextTick, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  Check,
  Connection,
  Cpu,
  Delete,
  Edit,
  MagicStick,
  Plus,
  QuestionFilled,
  Refresh,
  Right,
  Search,
  VideoPlay,
  WarningFilled,
} from '@element-plus/icons-vue'
import { modelsApi, projectsApi, requirementsApi } from '@/api'
import { ApiError } from '@/api/client'
import { useRouteTab } from '@/router/useRouteTab'
import { useAppStore } from '@/stores/app'
import type {
  AppSurface,
  AuthConfigDto,
  AutopilotPreviewResp,
  AutopilotTriggerPayload,
  CaseDimension,
  ProjectAccount,
  ProjectContextStatus,
  ProjectDatabase,
  ProjectDetail,
  ProjectRepo,
  ProjectVersion,
  RepoType,
  RequirementItem,
  SurfaceContract,
} from '@/types/api'
import {
  DIMENSION_OPTIONS,
  SCRIPT_STATUS_MAP,
  SURFACE_KIND_OPTIONS,
  VERSION_STATUS_MAP,
  versionDescription,
  versionLabel,
  authStrategyLabel,
  formatBytes,
  formatNumber,
  formatTime,
} from '@/utils/labels'
import ProjectPermissions from '@/components/ProjectPermissions.vue'
import ProjectQuality from '@/components/ProjectQuality.vue'
import ProjectSkills from '@/components/ProjectSkills.vue'
import VersionSources from '@/components/VersionSources.vue'
import AuthStrategyFields from '@/components/AuthStrategyFields.vue'
import PageTaskWorkbench from '@/components/PageTaskWorkbench.vue'

const route = useRoute()
const router = useRouter()
const store = useAppStore()
const autopilotWorkbenchRef = ref<InstanceType<typeof PageTaskWorkbench> | null>(null)

const loadingDetail = ref(false)
const selectedProjectId = computed(() => store.activeProjectId)
const detail = ref<ProjectDetail | null>(null)
const activeTab = useRouteTab('basic', [
  'skills', 'permissions', 'quality', 'surfaces', 'repos', 'contracts', 'accounts', 'databases', 'versions', 'materials',
])

const projectIcons = [Folder, BriefcaseBusiness, Package, Users]
const projectColors = ['mint', 'lavender', 'lemon', 'sky']
const compactTabs = useMedia('(max-width: 620px)')
const configurationTabs = { surfaces: '系统入口', repos: '代码库', accounts: '测试账号', versions: '版本' }
const mainTabs = computed<Record<string, string>>(() => ({
  basic: '基本信息',
  ...(compactTabs.value ? {} : configurationTabs),
  materials: 'AI 测试资料',
}))
const extraTabs = computed<Record<string, string>>(() => ({
  ...(compactTabs.value ? configurationTabs : {}),
  skills: '项目技能', permissions: '权限与审计', quality: '质量协作', contracts: '跨端联动关系', databases: '测试数据库（只读）',
}))

// ---- 智能体原生挂载上下文状态 (.aqa-context/)
const loadingContext = ref(false)
const refreshingContext = ref(false)
const contextStatus = ref<ProjectContextStatus | null>(null)
const contextError = ref('')

// 项目详情与顶栏可能暂时指向不同项目，只在两者一致时才携带具体子版本查询上下文。
const contextVersion = computed(() => {
  const v = store.activeVersion
  return v && !v.is_baseline && v.project_id === selectedProjectId.value ? v.id : undefined
})
let contextSequence = 0
watch(contextVersion, () => {
  // 切换项目时详情加载完会按最新版本查询一次。
  if (!loadingDetail.value && detail.value?.id === selectedProjectId.value) {
    void loadContextStatus(selectedProjectId.value)
  }
})

async function loadContextStatus(pid: string) {
  const seq = ++contextSequence
  if (!pid) {
    contextStatus.value = null
    contextError.value = ''
    return
  }
  loadingContext.value = true
  contextError.value = ''
  try {
    const result = await projectsApi.contextStatus(pid, contextVersion.value)
    if (seq === contextSequence) contextStatus.value = result
  } catch (err) {
    if (seq !== contextSequence) return
    contextStatus.value = null
    contextError.value = err instanceof Error ? err.message : '无法查看 AI 测试资料'
  } finally {
    if (seq === contextSequence) loadingContext.value = false
  }
}

async function handleRefreshContext() {
  if (!detail.value) return
  refreshingContext.value = true
  try {
    const seq = contextSequence
    const res = await projectsApi.refreshContext(detail.value.id, { refresh_code_map: true, version_id: contextVersion.value })
    if (seq !== contextSequence) return
    if (res && (res.repos || res.code_map || res.databases)) {
      contextStatus.value = res
    } else {
      await loadContextStatus(detail.value.id)
    }
    ElMessage.success('分析已结束，请查看下方各项结果')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '重新分析代码和数据库失败')
  } finally {
    refreshingContext.value = false
  }
}

function countFromUnknown(val: unknown): number | undefined {
  if (typeof val === 'number' && Number.isFinite(val)) return val
  if (Array.isArray(val)) return val.length
  return undefined
}

const codeMapSummary = computed(() => {
  const cm = contextStatus.value?.code_map
  if (!cm) {
    return {
      backendApis: 0,
      frontendRoutes: 0,
      filesScanned: 0,
      openApiCount: 0,
      openApiNames: [] as string[],
      cached: false,
      updatedAt: '',
      error: '',
    }
  }
  const perRepo = Array.isArray(cm.repos) ? cm.repos : []
  const backendApis =
    cm.backend_apis_count ??
    cm.backend_api_count ??
    cm.apis_count ??
    countFromUnknown(cm.backend_apis) ??
    perRepo.reduce((acc, r) => acc + (r.backend_apis_count ?? r.backend_api_count ?? r.backend_apis ?? 0), 0)
  const frontendRoutes =
    cm.frontend_routes_count ??
    cm.frontend_route_count ??
    cm.routes_count ??
    countFromUnknown(cm.frontend_routes) ??
    perRepo.reduce((acc, r) => acc + (r.frontend_routes_count ?? r.frontend_route_count ?? r.frontend_routes ?? 0), 0)
  const filesScanned =
    cm.files_scanned ??
    cm.scanned_files ??
    perRepo.reduce((acc, r) => acc + (r.files_scanned ?? 0), 0)

  const openApiNames: string[] = []
  if (Array.isArray(cm.openapi_specs)) {
    for (const item of cm.openapi_specs) {
      if (typeof item === 'string') openApiNames.push(item)
      else if (item && typeof item === 'object') {
        openApiNames.push(String(item.surface || item.name || item.file || 'openapi'))
      }
    }
  } else if (Array.isArray(cm.openapi_surfaces)) {
    for (const s of cm.openapi_surfaces) openApiNames.push(String(s))
  } else if (Array.isArray(cm.openapi_files)) {
    for (const f of cm.openapi_files) openApiNames.push(String(f))
  } else if (Array.isArray(cm.openapi)) {
    for (const item of cm.openapi) {
      if (typeof item === 'string') openApiNames.push(item)
      else if (item && typeof item === 'object') {
        openApiNames.push(String((item as Record<string, unknown>).surface || (item as Record<string, unknown>).name || 'openapi'))
      }
    }
  } else if (cm.openapi && typeof cm.openapi === 'object') {
    for (const k of Object.keys(cm.openapi)) openApiNames.push(k)
  }
  const openApiCount =
    typeof cm.openapi_count === 'number'
      ? cm.openapi_count
      : typeof cm.openapi_surfaces === 'number'
        ? cm.openapi_surfaces
        : openApiNames.length

  return {
    backendApis,
    frontendRoutes,
    filesScanned,
    openApiCount,
    openApiNames,
    cached: Boolean(cm.cached ?? cm.from_cache ?? (typeof cm.cache_hits === 'number' && cm.cache_hits > 0)),
    updatedAt: cm.generated_at || cm.cached_at || cm.updated_at || '',
    error: cm.error || '',
  }
})

const repoStatusRows = computed(() => {
  return (contextStatus.value?.repos || []).map((r) => {
    const path = r.local_path || r.path || ''
    const name = r.name || path.split('/').filter(Boolean).pop() || '未命名仓库'
    const exists = r.exists !== false
    const isGit = r.is_git !== false && r.is_git_repo !== false
    const dirtyCount =
      typeof r.changed_files_count === 'number'
        ? r.changed_files_count
        : typeof r.dirty_count === 'number'
          ? r.dirty_count
          : typeof r.uncommitted_count === 'number'
            ? r.uncommitted_count
            : Array.isArray(r.changed_files)
              ? r.changed_files.length
              : typeof r.changed_files === 'number'
                ? r.changed_files
                : 0
    const isDirty = Boolean(r.dirty || r.is_dirty || dirtyCount > 0)
    const headRaw = String(r.head_short || r.head_sha || r.head || r.commit || '')
    return {
      name,
      snapshot: r.snapshot_id,
      repoType: r.repo_type || '',
      path,
      exists,
      isGit,
      branch: r.branch || '',
      headShort: headRaw.slice(0, 8),
      dirtyCount,
      isDirty,
      note: r.error || r.note || r.head_subject || r.commit_message || '',
    }
  })
})

const dbStatusRows = computed(() => {
  return (contextStatus.value?.databases || []).map((d) => {
    const name = d.name || d.db_name || '-'
    const dialect = d.db_type || d.dialect || ''
    const cached = Boolean(
      d.cached ?? d.cache_hit ?? d.exists ?? (d.status === 'cached' || d.status === 'fresh' || d.status === 'ready')
    )
    const stale = Boolean(d.stale || d.expired || d.status === 'stale' || d.status === 'expired')
    const tableCount =
      d.table_count ??
      d.tables_count ??
      countFromUnknown(d.tables) ??
      0
    const dictCount =
      d.dictionary_count ??
      d.dictionaries_count ??
      d.dict_tables_count ??
      d.dict_count ??
      countFromUnknown(d.dictionaries) ??
      0
    const accountMatchesCount =
      typeof d.account_matches_count === 'number'
        ? d.account_matches_count
        : typeof d.account_data_count === 'number'
          ? d.account_data_count
          : 0
    const hasAccountMap = Boolean(
      accountMatchesCount > 0 ||
      d.has_account_data_map ||
      d.account_data_mapped
    )
    let dirtyRows = 0
    if (typeof d.dirty_rows_total === 'number') dirtyRows = d.dirty_rows_total
    else if (typeof d.dirty_rows === 'number') dirtyRows = d.dirty_rows
    else if (typeof d.dirty_rows_count === 'number') dirtyRows = d.dirty_rows_count
    else if (typeof d.dirty_data_count === 'number') dirtyRows = d.dirty_data_count
    else if (typeof d.dirty_count === 'number') dirtyRows = d.dirty_count
    else if (typeof d.dirty_records === 'number') dirtyRows = d.dirty_records
    else if (typeof d.dirty_tables === 'number') dirtyRows = d.dirty_tables
    else if (Array.isArray(d.dirty_tables)) dirtyRows = d.dirty_tables.length
    else if (d.dirty_tables && typeof d.dirty_tables === 'object') {
      dirtyRows = Object.values(d.dirty_tables).reduce((acc, v) => acc + Number(v || 0), 0)
    }
    const cachedAt = d.cached_at || d.collected_at || d.generated_at || d.updated_at || ''
    const error = d.error || (Array.isArray(d.warnings) && d.warnings.length ? d.warnings.join('；') : '')
    return {
      name,
      dialect,
      cached,
      stale,
      tableCount,
      dictCount,
      accountMatchesCount,
      hasAccountMap,
      dirtyRows,
      cachedAt,
      error,
    }
  })
})

const totalDirtyRows = computed(() => dbStatusRows.value.reduce((acc, d) => acc + d.dirtyRows, 0))

const platformAssetStats = computed(() => {
  const src = {
    ...(contextStatus.value?.counts || {}),
    ...(contextStatus.value?.assets || {}),
  } as Record<string, unknown>
  const groups: Array<{ keys: string[]; label: string }> = [
    { keys: ['rules', 'active_rules', 'business_rules'], label: '业务规则' },
    { keys: ['contracts', 'surface_contracts'], label: '不同端之间的交互规则' },
    { keys: ['knowledge', 'knowledge_docs'], label: '知识库文档' },
    { keys: ['requirements'], label: '需求' },
    { keys: ['requirement_files'], label: '需求附件' },
    { keys: ['images', 'embedded_images', 'requirement_images'], label: '原型图和文档配图' },
    { keys: ['test_cases', 'cases'], label: '测试用例' },
    { keys: ['passed_scripts'], label: '验证通过的脚本' },
    { keys: ['reference_scripts'], label: '可供 AI 参考的脚本' },
    { keys: ['defects'], label: '历史缺陷' },
    { keys: ['defect_patterns'], label: '常见缺陷特征' },
  ]
  const usedKeys = new Set<string>()
  const items: Array<{ label: string; value: number }> = []
  for (const g of groups) {
    for (const k of g.keys) {
      if (typeof src[k] === 'number') {
        items.push({ label: g.label, value: src[k] as number })
        for (const ak of g.keys) usedKeys.add(ak)
        break
      }
    }
  }
  for (const [k, v] of Object.entries(src)) {
    if (!usedKeys.has(k) && typeof v === 'number') {
      items.push({ label: k, value: v })
    }
  }
  return items
})

// ---- 基础信息表单
const savingBasic = ref(false)
const basicForm = reactive({
  name: '',
  description: '',
  data_prefix: '[AQA-TEST]',
  timeout_s: 20,
  auto_confirm_repro_defect: false,
  record_video_on_failure: true,
  allowed_hosts_text: '',
  default_headers_text: '{}',
  default_auth: { strategy: 'ai_auto', options: {} } as AuthConfigDto,
})

function syncBasicForm(d: ProjectDetail) {
  basicForm.name = d.name
  basicForm.description = d.description || ''
  basicForm.data_prefix = d.data_prefix || '[AQA-TEST]'
  basicForm.timeout_s = d.timeout_s || 20
  basicForm.auto_confirm_repro_defect = Boolean(d.auto_confirm_repro_defect)
  basicForm.record_video_on_failure = d.record_video_on_failure !== false
  basicForm.allowed_hosts_text = (d.allowed_hosts || []).join(', ')
  basicForm.default_headers_text = JSON.stringify(d.default_headers || {}, null, 2)
  basicForm.default_auth = {
    strategy: d.default_auth?.strategy || 'ai_auto',
    plugin: d.default_auth?.plugin ?? null,
    options: { ...(d.default_auth?.options || {}) },
  }
}

const beginDetail = useLatestRequest()

async function loadProjectDetail(pid: string) {
  if (pid !== selectedProjectId.value) return
  const current = beginDetail()
  if (!pid) {
    loadingDetail.value = false
    detail.value = null
    contextStatus.value = null
    contextError.value = ''
    return
  }
  if (detail.value?.id !== pid) detail.value = null
  loadingDetail.value = true
  try {
    const res = await projectsApi.get(pid)
    if (!current()) return
    detail.value = res
    syncBasicForm(res)
    void loadContextStatus(pid)
  } catch (err) {
    if (current()) ElMessage.error(err instanceof Error ? err.message : '加载项目详情失败')
  } finally {
    if (current()) loadingDetail.value = false
  }
}

watch(
  selectedProjectId,
  (pid) => {
    contextSequence++
    contextStatus.value = null
    contextError.value = ''
    loadingContext.value = false
    void loadProjectDetail(pid)
  },
  { immediate: true }
)

function pickProject(pid: string) {
  if (store.activeProjectId !== pid) {
    void store.switchProject(pid)
  }
}

async function saveBasicInfo() {
  if (!detail.value) return
  let parsedHeaders: Record<string, string> = {}
  try {
    parsedHeaders = basicForm.default_headers_text.trim()
      ? (JSON.parse(basicForm.default_headers_text) as Record<string, string>)
      : {}
  } catch {
    ElMessage.error('默认请求头必须是合法的 JSON 对象')
    return
  }
  const hosts = basicForm.allowed_hosts_text
    .split(/[\n,，]+/)
    .map((s) => s.trim())
    .filter(Boolean)

  const original = detail.value
  savingBasic.value = true
  try {
    const updated = await projectsApi.update(detail.value.id, {
      name: basicForm.name.trim(),
      description: basicForm.description.trim(),
      data_prefix: basicForm.data_prefix.trim() || '[AQA-TEST]',
      timeout_s: basicForm.timeout_s,
      auto_confirm_repro_defect: basicForm.auto_confirm_repro_defect,
      record_video_on_failure: basicForm.record_video_on_failure,
      allowed_hosts: hosts,
      default_headers: parsedHeaders,
      default_auth: basicForm.default_auth,
    })
    if (detail.value !== original) return
    detail.value = updated
    syncBasicForm(updated)
    await store.loadProjects()
    ElMessage.success('项目基础信息与默认认证策略已保存')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存项目失败')
  } finally {
    savingBasic.value = false
  }
}

const REPO_TYPE_OPTIONS: Array<{ value: RepoType; label: string }> = [
  { value: 'backend', label: '后端服务' },
  { value: 'frontend', label: '前端应用' },
  { value: 'fullstack', label: '前后端一体' },
  { value: 'docs', label: '文档库' },
  { value: 'other', label: '其他仓库' },
]

function repoTypeLabel(t: string): string {
  return REPO_TYPE_OPTIONS.find((x) => x.value === t)?.label || t || '后端服务'
}

// ---- 新建项目弹窗（极简模式：默认 AI 自动看页面登录，支持一次配置多个代码库和多个测试数据库）
interface QuickRepoDraft {
  name: string
  repo_type: RepoType
  local_path: string
  git_url: string
}

interface QuickDbDraft {
  name: string
  db_type: 'mysql'
  host: string
  port: number
  database: string
  username: string
  password: string
}

const createProjDialog = ref(false)
const creatingProj = ref(false)
const creatingProjMode = ref<'create' | 'autopilot' | ''>('')
const createProjAdvanced = ref<string[]>([])
const createProjForm = reactive({
  id: '',
  code: '',
  name: '',
  description: '',
  data_prefix: '[AQA-TEST]',
  base_url: '',
  login_hint: '',
  first_phone: '',
  first_username: '',
  first_sms_code: '',
  first_password: '',
  first_token: '',
  repos: [] as QuickRepoDraft[],
  databases: [] as QuickDbDraft[],
  default_auth: { strategy: 'ai_auto', plugin: null, options: {} } as AuthConfigDto,
})

function addQuickRepo() {
  createProjForm.repos.push({ name: '', repo_type: 'backend', local_path: '', git_url: '' })
}

function removeQuickRepo(idx: number) {
  createProjForm.repos.splice(idx, 1)
}

function addQuickDb() {
  createProjForm.databases.push({
    name: '',
    db_type: 'mysql',
    host: '',
    port: 3306,
    database: '',
    username: '',
    password: '',
  })
}

function removeQuickDb(idx: number) {
  createProjForm.databases.splice(idx, 1)
}



function openCreateProject() {
  createProjForm.id = ''
  createProjForm.code = ''
  createProjForm.name = ''
  createProjForm.description = ''
  createProjForm.data_prefix = '[AQA-TEST]'
  createProjForm.base_url = ''
  createProjForm.login_hint = ''
  createProjForm.first_phone = ''
  createProjForm.first_username = ''
  createProjForm.first_sms_code = ''
  createProjForm.first_password = ''
  createProjForm.first_token = ''
  createProjForm.repos = [{ name: '', repo_type: 'backend', local_path: '', git_url: '' }]
  createProjForm.databases = []
  createProjForm.default_auth = { strategy: 'ai_auto', plugin: null, options: {} }
  createProjAdvanced.value = []
  createProjDialog.value = true
}

async function submitCreateProject(autoStartAutopilot = false) {
  if (!createProjForm.id.trim() || !createProjForm.code.trim() || !createProjForm.name.trim()) {
    ElMessage.warning('请填写项目 ID、编号前缀和项目名称')
    return
  }
  creatingProj.value = true
  creatingProjMode.value = autoStartAutopilot ? 'autopilot' : 'create'
  try {
    const authPayload: AuthConfigDto = {
      strategy: createProjForm.default_auth.strategy || 'ai_auto',
      plugin: createProjForm.default_auth.plugin ?? null,
      options: { ...(createProjForm.default_auth.options || {}) },
    }
    if (authPayload.strategy === 'ai_auto' && createProjForm.login_hint.trim()) {
      authPayload.options.login_hint = createProjForm.login_hint.trim()
    }
    const allowedHosts: string[] = []
    if (createProjForm.base_url.trim()) {
      try {
        const u = new URL(createProjForm.base_url.trim())
        if (u.hostname) allowedHosts.push(u.hostname)
      } catch {
        // 忽略非标准地址
      }
    }

    const created = await projectsApi.create({
      id: createProjForm.id.trim(),
      code: createProjForm.code.trim().toUpperCase(),
      name: createProjForm.name.trim(),
      description: createProjForm.description.trim(),
      data_prefix: createProjForm.data_prefix.trim() || '[AQA-TEST]',
      allowed_hosts: allowedHosts,
      default_auth: authPayload,
    })

    // 若填了测试地址，顺手创建默认入口
    if (createProjForm.base_url.trim()) {
      await projectsApi.createSurface(created.id, {
        code: 'web',
        name: '默认入口',
        kind: 'web',
        base_url: createProjForm.base_url.trim(),
        repo_name: '',
        repo_path: '',
        repo_git_url: '',
        repo_branch: 'main',
        docs_dir: 'docs',
        default_auth: null,
      })
    }

    // 批量创建多代码库
    for (let i = 0; i < createProjForm.repos.length; i += 1) {
      const r = createProjForm.repos[i]
      if (!r.local_path.trim() && !r.git_url.trim() && !r.name.trim()) continue
      const inferredName =
        r.name.trim() ||
        r.local_path.trim().split('/').filter(Boolean).pop() ||
        r.git_url.trim().split('/').pop()?.replace(/\.git$/, '') ||
        `repo-${i + 1}`
      await projectsApi.createRepo(created.id, {
        name: inferredName,
        repo_type: r.repo_type,
        local_path: r.local_path.trim(),
        git_url: r.git_url.trim(),
        branch: 'main',
        docs_dir: 'docs',
        surface_code: '',
        description: '',
      })
    }

    // 批量创建多数据库
    for (let i = 0; i < createProjForm.databases.length; i += 1) {
      const d = createProjForm.databases[i]
      if (!d.host.trim() && !d.name.trim()) continue
      await projectsApi.createDatabase(created.id, {
        name: d.name.trim() || d.database.trim() || `db_${i + 1}`,
        db_type: d.db_type,
        host: d.host.trim(),
        port: Number(d.port) || 3306,
        database: d.database.trim(),
        username: d.username.trim(),
        password: d.password,
        dsn: '',
        dsn_env: '',
        description: '',
        max_rows: 200,
      })
    }

    // 若填了首个测试账号的任意凭证，顺手创建默认测试账号
    const firstCreds: Record<string, string> = {}
    if (createProjForm.first_phone.trim()) firstCreds.phone = createProjForm.first_phone.trim()
    if (createProjForm.first_username.trim()) firstCreds.username = createProjForm.first_username.trim()
    if (createProjForm.first_sms_code.trim()) firstCreds.sms_code = createProjForm.first_sms_code.trim()
    if (createProjForm.first_password.trim()) firstCreds.password = createProjForm.first_password.trim()
    if (createProjForm.first_token.trim()) firstCreds.token = createProjForm.first_token.trim()
    if (Object.keys(firstCreds).length > 0) {
      await projectsApi.createAccount(created.id, {
        alias: 'default_user',
        role: '测试账号',
        surface_code: createProjForm.base_url.trim() ? 'web' : '',
        description: createProjForm.login_hint.trim() || '新建项目时配置的默认测试账号',
        auth_override: null,
        attributes: {},
        credentials: firstCreds,
      })
    }

    createProjDialog.value = false
    await store.loadProjects(created.id)

    if (!autoStartAutopilot) {
      ElMessage.success(`项目「${created.name}」已创建（默认启用 AI 自动看页面登录）`)
      return
    }

    try {
      const resp = await projectsApi.startAutopilot(created.id, {})
      await store.refreshVersions(resp.version_id)
      await loadProjectDetail(created.id)
      await nextTick()
      await autopilotWorkbenchRef.value?.watchTask(resp.task_id)
      ElMessage.success(`项目「${created.name}」已创建，全自动 AI 测试已启动（版本 ${resp.version_name}）`)
    } catch (autoErr) {
      const reason =
        autoErr instanceof Error
          ? autoErr.message
          : '请至少补充一个代码库、系统访问地址、测试数据库或项目简介后再启动全自动测试'
      ElMessage.warning(`项目「${created.name}」已创建成功，但暂未启动全自动 AI 测试：${reason}`)
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '创建项目失败')
  } finally {
    creatingProj.value = false
    creatingProjMode.value = ''
  }
}

async function handleDeleteProject(pid: string, pname: string) {
  try {
    await ElMessageBox.confirm(`确认删除项目「${pname}」及其下属全部版本、用例与缺陷记录？该操作不可撤销。`, '危险操作确认', {
      type: 'warning',
      confirmButtonText: '确认删除',
      cancelButtonText: '取消',
    })
    await projectsApi.remove(pid)
    ElMessage.success(`已删除项目 ${pname}`)
    await store.loadProjects()
  } catch (err) {
    if (err !== 'cancel') {
      ElMessage.error(err instanceof Error ? err.message : '删除项目失败')
    }
  }
}

// ---- 多端与代码仓库（AppSurface）CRUD
const surfaceDialog = ref(false)
const savingSurface = ref(false)
const editingSurfaceId = ref('')
const surfaceForm = reactive<Omit<AppSurface, 'id'>>({
  code: '',
  name: '',
  kind: 'web',
  base_url: '',
  repo_name: '',
  repo_path: '',
  repo_git_url: '',
  repo_branch: 'main',
  docs_dir: 'docs',
  default_auth: null,
})

function openSurfaceModal(row?: AppSurface) {
  editingSurfaceId.value = row?.id || ''
  surfaceForm.code = row?.code || ''
  surfaceForm.name = row?.name || ''
  surfaceForm.kind = row?.kind || 'web'
  surfaceForm.base_url = row?.base_url || ''
  surfaceForm.repo_name = row?.repo_name || ''
  surfaceForm.repo_path = row?.repo_path || ''
  surfaceForm.repo_git_url = row?.repo_git_url || ''
  surfaceForm.repo_branch = row?.repo_branch || 'main'
  surfaceForm.docs_dir = row?.docs_dir || 'docs'
  surfaceForm.default_auth = row?.default_auth || null
  surfaceDialog.value = true
}

async function submitSurface() {
  if (!detail.value || !surfaceForm.code.trim() || !surfaceForm.name.trim()) {
    ElMessage.warning('请填写端标识与端名称')
    return
  }
  savingSurface.value = true
  try {
    if (editingSurfaceId.value) {
      await projectsApi.updateSurface(detail.value.id, editingSurfaceId.value, { ...surfaceForm })
    } else {
      await projectsApi.createSurface(detail.value.id, { ...surfaceForm })
    }
    surfaceDialog.value = false
    await loadProjectDetail(detail.value.id)
    ElMessage.success('端与仓库配置已保存')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存端配置失败')
  } finally {
    savingSurface.value = false
  }
}

async function removeSurface(row: AppSurface) {
  if (!detail.value) return
  try {
    await ElMessageBox.confirm(`确认删除端配置「${row.name} (${row.code})」？`, '删除确认', { type: 'warning' })
    await projectsApi.deleteSurface(detail.value.id, row.id)
    await loadProjectDetail(detail.value.id)
    ElMessage.success('已删除端配置')
  } catch (err) {
    if (err !== 'cancel') ElMessage.error(err instanceof Error ? err.message : '删除失败')
  }
}

// ---- 端间交互契约 CRUD
const contractDialog = ref(false)
const savingContract = ref(false)
const editingContractId = ref('')
const contractForm = reactive({
  name: '',
  source_surface: '',
  target_surface: '',
  shared_apis_text: '',
  shared_tables_text: '',
  description: '',
})

function openContractModal(row?: SurfaceContract) {
  editingContractId.value = row?.id || ''
  contractForm.name = row?.name || ''
  contractForm.source_surface = row?.source_surface || detail.value?.surfaces[0]?.code || ''
  contractForm.target_surface = row?.target_surface || detail.value?.surfaces[1]?.code || ''
  contractForm.shared_apis_text = (row?.shared_apis || []).join('\n')
  contractForm.shared_tables_text = (row?.shared_tables || []).join('\n')
  contractForm.description = row?.description || ''
  contractDialog.value = true
}

async function submitContract() {
  if (!detail.value || !contractForm.name.trim() || !contractForm.source_surface || !contractForm.target_surface) {
    ElMessage.warning('请填写联动场景名称，并选择发起端和接收端。')
    return
  }
  savingContract.value = true
  const payload = {
    name: contractForm.name.trim(),
    source_surface: contractForm.source_surface.trim(),
    target_surface: contractForm.target_surface.trim(),
    shared_apis: contractForm.shared_apis_text
      .split(/[\n,，]+/)
      .map((s) => s.trim())
      .filter(Boolean),
    shared_tables: contractForm.shared_tables_text
      .split(/[\n,，]+/)
      .map((s) => s.trim())
      .filter(Boolean),
    description: contractForm.description.trim(),
  }
  try {
    if (editingContractId.value) {
      await projectsApi.updateContract(detail.value.id, editingContractId.value, payload)
    } else {
      await projectsApi.createContract(detail.value.id, payload)
    }
    contractDialog.value = false
    await loadProjectDetail(detail.value.id)
    ElMessage.success('跨端联动关系已保存')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存跨端联动关系失败')
  } finally {
    savingContract.value = false
  }
}

async function removeContract(row: SurfaceContract) {
  if (!detail.value) return
  try {
    await ElMessageBox.confirm(`确认删除跨端联动关系「${row.name}」？`, '删除确认', { type: 'warning' })
    await projectsApi.deleteContract(detail.value.id, row.id)
    await loadProjectDetail(detail.value.id)
    ElMessage.success('已删除跨端联动关系')
  } catch (err) {
    if (err !== 'cancel') ElMessage.error(err instanceof Error ? err.message : '删除失败')
  }
}

// ---- 多登录账号（账号 A/B/C）CRUD
const accountDialog = ref(false)
const savingAccount = ref(false)
const editingAccountId = ref('')
const accountAdvanced = ref<string[]>([])
const accountForm = reactive({
  alias: '',
  role: '测试账号',
  surface_code: '',
  description: '',
  use_override: false,
  auth_override: { strategy: 'ai_auto', plugin: null, options: {} } as AuthConfigDto,
  attributes_text: '{}',
  cred_phone: '',
  cred_username: '',
  cred_sms_code: '',
  cred_token: '',
  cred_password: '',
  existing_masked: {} as Record<string, string>,
})

function openAccountModal(row?: ProjectAccount) {
  editingAccountId.value = row?.id || ''
  accountForm.alias = row?.alias || ''
  accountForm.role = row?.role || '测试账号'
  accountForm.surface_code = row?.surface_code || detail.value?.surfaces[0]?.code || ''
  accountForm.description = row?.description || ''
  accountForm.use_override = Boolean(row?.auth_override)
  accountForm.auth_override = row?.auth_override
    ? {
        strategy: row.auth_override.strategy || 'ai_auto',
        plugin: row.auth_override.plugin ?? null,
        options: { ...(row.auth_override.options || {}) },
      }
    : { strategy: 'ai_auto', plugin: null, options: {} }
  accountForm.attributes_text = JSON.stringify(row?.attributes || {}, null, 2)
  accountForm.existing_masked = { ...(row?.credentials_masked || {}) }
  accountForm.cred_phone = ''
  accountForm.cred_username = ''
  accountForm.cred_sms_code = ''
  accountForm.cred_token = ''
  accountForm.cred_password = ''
  accountAdvanced.value = row?.auth_override ? ['adv'] : []
  accountDialog.value = true
}

async function submitAccount() {
  if (!detail.value) return
  const alias = accountForm.alias.trim() || `account_${(detail.value.accounts?.length || 0) + 1}`
  let attrs: Record<string, unknown> = {}
  try {
    attrs = accountForm.attributes_text.trim() ? (JSON.parse(accountForm.attributes_text) as Record<string, unknown>) : {}
  } catch {
    ElMessage.error('附加业务属性必须是合法 JSON')
    return
  }
  // 编辑时只提交本次填写的凭据字段，留空项由服务端沿用已有值。
  const credentials: Record<string, string> = {}
  if (accountForm.cred_phone.trim()) credentials.phone = accountForm.cred_phone.trim()
  if (accountForm.cred_username.trim()) credentials.username = accountForm.cred_username.trim()
  if (accountForm.cred_sms_code.trim()) credentials.sms_code = accountForm.cred_sms_code.trim()
  if (accountForm.cred_token.trim()) credentials.token = accountForm.cred_token.trim()
  if (accountForm.cred_password.trim()) credentials.password = accountForm.cred_password.trim()

  savingAccount.value = true
  try {
    const payload = {
      alias,
      role: accountForm.role.trim() || '测试账号',
      surface_code: accountForm.surface_code,
      description: accountForm.description.trim(),
      auth_override: accountForm.use_override ? accountForm.auth_override : null,
      attributes: attrs,
      credentials,
    }
    if (editingAccountId.value) {
      await projectsApi.updateAccount(detail.value.id, editingAccountId.value, payload)
    } else {
      await projectsApi.createAccount(detail.value.id, payload)
    }
    accountDialog.value = false
    await loadProjectDetail(detail.value.id)
    ElMessage.success('测试账号配置已保存')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存账号失败')
  } finally {
    savingAccount.value = false
  }
}

async function removeAccount(row: ProjectAccount) {
  if (!detail.value) return
  try {
    await ElMessageBox.confirm(`确认删除账号「${row.alias}」？`, '删除确认', { type: 'warning' })
    await projectsApi.deleteAccount(detail.value.id, row.id)
    await loadProjectDetail(detail.value.id)
    ElMessage.success('已删除测试账号')
  } catch (err) {
    if (err !== 'cancel') ElMessage.error(err instanceof Error ? err.message : '删除失败')
  }
}

// ---- 多代码库（ProjectRepo）CRUD
const repoDialog = ref(false)
const savingRepo = ref(false)
const editingRepoId = ref('')
const repoForm = reactive<Omit<ProjectRepo, 'id'>>({
  name: '',
  repo_type: 'backend',
  local_path: '',
  git_url: '',
  branch: 'main',
  docs_dir: 'docs',
  surface_code: '',
  description: '',
})

function openRepoModal(row?: ProjectRepo) {
  editingRepoId.value = row?.id || ''
  repoForm.name = row?.name || ''
  repoForm.repo_type = row?.repo_type || 'backend'
  repoForm.local_path = row?.local_path || ''
  repoForm.git_url = row?.git_url || ''
  repoForm.branch = row?.branch || 'main'
  repoForm.docs_dir = row?.docs_dir || 'docs'
  repoForm.surface_code = row?.surface_code || ''
  repoForm.description = row?.description || ''
  repoDialog.value = true
}

async function submitRepo() {
  if (!detail.value || !repoForm.name.trim()) {
    ElMessage.warning('请填写代码库名称')
    return
  }
  if (!repoForm.local_path.trim() && !repoForm.git_url.trim()) {
    ElMessage.warning('请至少填写本地代码路径或 Git 仓库地址之一')
    return
  }
  savingRepo.value = true
  const payload = {
    ...repoForm,
    name: repoForm.name.trim(),
    local_path: repoForm.local_path.trim(),
    git_url: repoForm.git_url.trim(),
    branch: repoForm.branch.trim() || 'main',
    docs_dir: repoForm.docs_dir.trim() || 'docs',
    description: repoForm.description.trim(),
  }
  try {
    if (editingRepoId.value) {
      await projectsApi.updateRepo(detail.value.id, editingRepoId.value, payload)
    } else {
      await projectsApi.createRepo(detail.value.id, payload)
    }
    repoDialog.value = false
    await loadProjectDetail(detail.value.id)
    await store.loadProjects()
    ElMessage.success('代码库配置已保存')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存代码库失败')
  } finally {
    savingRepo.value = false
  }
}

async function removeRepo(row: ProjectRepo) {
  if (!detail.value) return
  try {
    await ElMessageBox.confirm(`确认删除代码库「${row.name}」？`, '删除确认', { type: 'warning' })
    await projectsApi.deleteRepo(detail.value.id, row.id)
    await loadProjectDetail(detail.value.id)
    await store.loadProjects()
    ElMessage.success('已删除代码库')
  } catch (err) {
    if (err !== 'cancel') ElMessage.error(err instanceof Error ? err.message : '删除失败')
  }
}

// ---- 只读数据库 CRUD + 测试连接（地址/端口/库名/用户名/密码结构化表单，兼容旧 DSN）
const dbDialog = ref(false)
const savingDb = ref(false)
const editingDbId = ref('')
const dbAdvanced = ref<string[]>([])
const testingDbId = ref('')
const dbTestResult = ref<Record<string, { ok: boolean; msg: string }>>({})
const dbForm = reactive({
  name: '',
  db_type: 'mysql' as const,
  host: '',
  port: 3306,
  database: '',
  username: '',
  password: '',
  dsn: '',
  dsn_env: '',
  description: '',
  max_rows: 200,
})



function openDbModal(row?: ProjectDatabase) {
  editingDbId.value = row?.id || ''
  dbForm.name = row?.name || ''
  dbForm.db_type = row?.db_type || 'mysql'
  dbForm.host = row?.host || ''
  dbForm.port = row?.port || 3306
  dbForm.database = row?.database || ''
  dbForm.username = row?.username || ''
  dbForm.password = ''
  dbForm.dsn = ''
  dbForm.dsn_env = row?.dsn_env || ''
  dbForm.description = row?.description || ''
  dbForm.max_rows = row?.max_rows || 200
  dbAdvanced.value = row && !row.host && (row.has_dsn || row.dsn_env) ? ['adv'] : []
  dbDialog.value = true
}

async function submitDatabase() {
  if (!detail.value || !dbForm.name.trim()) {
    ElMessage.warning('请填写数据库名称')
    return
  }
  if (!dbForm.host.trim() && !dbForm.dsn.trim() && !dbForm.dsn_env.trim() && !editingDbId.value) {
    ElMessage.warning('请填写数据库地址（或在高级选项中填写连接串/环境变量）')
    return
  }
  savingDb.value = true
  const payload = {
    name: dbForm.name.trim(),
    db_type: dbForm.db_type,
    host: dbForm.host.trim(),
    port: Number(dbForm.port) || 3306,
    database: dbForm.database.trim(),
    username: dbForm.username.trim(),
    password: dbForm.password,
    dsn: dbForm.dsn.trim(),
    dsn_env: dbForm.dsn_env.trim(),
    description: dbForm.description.trim(),
    max_rows: dbForm.max_rows,
  }
  try {
    if (editingDbId.value) {
      await projectsApi.updateDatabase(detail.value.id, editingDbId.value, payload)
    } else {
      await projectsApi.createDatabase(detail.value.id, payload)
    }
    dbDialog.value = false
    await loadProjectDetail(detail.value.id)
    await store.loadProjects()
    ElMessage.success(editingDbId.value ? '数据库配置已更新' : '测试数据库已添加')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存数据库失败')
  } finally {
    savingDb.value = false
  }
}

async function handleTestDb(row: ProjectDatabase) {
  if (!detail.value) return
  testingDbId.value = row.id
  try {
    const res = await projectsApi.testDatabase(detail.value.id, row.id)
    dbTestResult.value[row.id] = {
      ok: res.ok,
      msg: res.ok ? 'SELECT 1 连接成功' : res.error || '连接失败',
    }
    if (res.ok) {
      ElMessage.success(`数据库 ${row.name} 只读连接测试通过`)
    } else {
      ElMessage.warning(`数据库 ${row.name} 连接失败：${res.error || '未知错误'}`)
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '测试连接请求失败')
  } finally {
    testingDbId.value = ''
  }
}

async function removeDatabase(row: ProjectDatabase) {
  if (!detail.value) return
  try {
    await ElMessageBox.confirm(`确认删除只读库配置「${row.name}」？`, '删除确认', { type: 'warning' })
    await projectsApi.deleteDatabase(detail.value.id, row.id)
    await loadProjectDetail(detail.value.id)
    ElMessage.success('已删除数据库配置')
  } catch (err) {
    if (err !== 'cancel') ElMessage.error(err instanceof Error ? err.message : '删除失败')
  }
}

// ---- 版本目录 CRUD（即时同步全局版本切换器）
const verDialog = ref(false)
const savingVer = ref(false)
const editingVersion = ref<ProjectVersion>()
const verForm = reactive({
  name: '',
  description: '',
  status: 'active',
})

function openVersionModal(row?: ProjectVersion) {
  editingVersion.value = row
  verForm.name = row ? versionLabel(row) : ''
  verForm.description = row ? versionDescription(row) : ''
  verForm.status = row?.status || 'active'
  verDialog.value = true
}

async function submitVersion() {
  if (!detail.value || !verForm.name.trim()) {
    ElMessage.warning('请填写版本名称')
    return
  }
  savingVer.value = true
  try {
    let createdId: string | undefined
    const original = editingVersion.value
    if (original) {
      const name = verForm.name.trim()
      const description = verForm.description.trim()
      await projectsApi.updateVersion(detail.value.id, original.id, {
        name: name === versionLabel(original) ? original.name : name,
        description: description === versionDescription(original) ? original.description : description,
        status: verForm.status,
      })
    } else {
      const v = await projectsApi.createVersion(detail.value.id, {
        name: verForm.name.trim(),
        description: verForm.description.trim(),
        status: verForm.status,
      })
      createdId = v.id
    }
    verDialog.value = false
    await loadProjectDetail(detail.value.id)
    await store.refreshVersions(createdId)
    ElMessage.success('版本目录已更新并同步至顶部切换器')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存版本失败')
  } finally {
    savingVer.value = false
  }
}

async function archiveVersion(row: ProjectVersion) {
  if (!detail.value) return
  try {
    await projectsApi.updateVersion(detail.value.id, row.id, {
      name: row.name,
      description: row.description,
      status: row.status === 'archived' ? 'active' : 'archived',
    })
    await loadProjectDetail(detail.value.id)
    await store.refreshVersions()
    ElMessage.success(row.status === 'archived' ? `已重新启用版本 ${versionLabel(row)}` : `已归档版本 ${versionLabel(row)}`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '更新版本状态失败')
  }
}

async function removeVersion(row: ProjectVersion) {
  if (!detail.value) return
  if (row.is_baseline) {
    ElMessage.warning('「全部版本」用于汇总整个项目的测试记录，不能删除。')
    return
  }
  try {
    await ElMessageBox.confirm(`将永久删除「${row.name}」及关联的需求、用例和缺陷。只想停用此版本，请选择归档。`, '删除版本', {
      type: 'warning', confirmButtonText: '永久删除', cancelButtonText: '取消',
    })
    await projectsApi.deleteVersion(detail.value.id, row.id)
    await loadProjectDetail(detail.value.id)
    await store.refreshVersions()
    ElMessage.success(`已删除版本 ${row.name}`)
  } catch (err) {
    if (err !== 'cancel') ElMessage.error(err instanceof Error ? err.message : '删除版本失败')
  }
}

const surfaceNameMap = computed(() => {
  const m: Record<string, string> = {}
  for (const s of detail.value?.surfaces || []) {
    m[s.code] = `${s.name} (${s.code})`
  }
  return m
})

// ---- 一键全自动 AI 测试（7 阶段全智能体串联）
const AUTOPILOT_PERSONA_OPTIONS = [
  { id: 'flow_walker', label: '主流程体验员' },
  { id: 'boundary_breaker', label: '表单边界挑刺员' },
  { id: 'ux_inspector', label: '全站报错巡检员' },
  { id: 'security_auditor', label: '越权与权限检查员' },
  { id: 'cross_surface', label: '跨端联动测试员' },
] as const

const autopilotDialog = ref(false)
const startingAutopilot = ref(false)
const availableModels = ref<string[]>([])
const loadingAutopilotReqs = ref(false)
const autopilotRequirements = ref<RequirementItem[]>([])
const autopilotReqSearch = ref('')
const previewingAutopilot = ref(false)
const autopilotPreview = ref<AutopilotPreviewResp | null>(null)
const autopilotAdvancedOpen = ref<string[]>([])
let autopilotReqSeq = 0
const autopilotForm = reactive({
  version_id: '' as string,
  requirement_ids: [] as string[],
  include_regression: false,
  build_id: '',
  environment: 'default',
  dimensions: ['functional', 'ux', 'unit', 'security', 'integration'] as CaseDimension[],
  target_cases: 0,
  budget_minutes: null as number | null,
  req_concurrency: 2,
  force_refresh_context: false,
  run_smoke_first: true,
  script_kind: 'executable' as 'executable' | 'regression_api',
  run_rule_extraction: true,
  run_case_review: true,
  case_design_concurrency: 0,
  defer_review: false,
  run_script_and_execute: true,
  run_exploration: true,
  exploration_personas: ['flow_walker', 'boundary_breaker', 'security_auditor', 'ux_inspector'] as string[],
  exploration_concurrency: 0,
  exploration_max_steps: 45,
  deep_mode: false,
  include_a11y_audit: false,
  generate_report: true,
  model: '',
  custom_prompt: '',
})

const resolvedAutopilotVersionId = computed(() => {
  if (autopilotForm.version_id) return autopilotForm.version_id
  const versions = (detail.value?.versions || []).filter((v) => !v.is_baseline)
  const activeVer = versions.find((v) => v.status === 'active')
  return activeVer?.id || versions[0]?.id || ''
})

const autopilotActiveReqs = computed(() =>
  autopilotRequirements.value.filter((r) => r.status === 'active')
)

const filteredAutopilotReqs = computed(() => {
  const kw = autopilotReqSearch.value.trim().toLowerCase()
  if (!kw) return autopilotActiveReqs.value
  return autopilotActiveReqs.value.filter(
    (r) =>
      r.title.toLowerCase().includes(kw) ||
      (r.code || '').toLowerCase().includes(kw) ||
      (r.summary || '').toLowerCase().includes(kw)
  )
})

const autopilotZeroCaseReqs = computed(() =>
  autopilotActiveReqs.value.filter((r) => (r.case_count ?? 0) === 0)
)

async function loadAutopilotRequirements(projectId: string, versionId: string) {
  const seq = ++autopilotReqSeq
  if (!projectId || !versionId) {
    autopilotRequirements.value = []
    loadingAutopilotReqs.value = false
    return
  }
  loadingAutopilotReqs.value = true
  try {
    const list = await requirementsApi.list(projectId, versionId)
    if (seq !== autopilotReqSeq) return
    autopilotRequirements.value = list
    // 需求可能已归档。列表刷新后只保留在当前版本仍然有效的勾选项。
    const activeIds = new Set(list.filter((r) => r.status === 'active').map((r) => r.id))
    autopilotForm.requirement_ids = autopilotForm.requirement_ids.filter((id) => activeIds.has(id))
  } catch {
    if (seq === autopilotReqSeq) {
      autopilotRequirements.value = []
    }
  } finally {
    if (seq === autopilotReqSeq) {
      loadingAutopilotReqs.value = false
    }
  }
}

watch(
  () => [autopilotDialog.value, detail.value?.id || '', resolvedAutopilotVersionId.value] as const,
  ([open, pid, vid], prev) => {
    if (!open) return
    if (prev && (prev[1] !== pid || prev[2] !== vid)) {
      autopilotForm.requirement_ids = []
      autopilotReqSearch.value = ''
    }
    void loadAutopilotRequirements(pid, vid)
  }
)

function selectFilteredAutopilotReqs() {
  const merged = new Set(autopilotForm.requirement_ids)
  for (const r of filteredAutopilotReqs.value) {
    merged.add(r.id)
  }
  autopilotForm.requirement_ids = Array.from(merged)
}

function selectZeroCaseAutopilotReqs() {
  autopilotForm.requirement_ids = autopilotZeroCaseReqs.value.map((r) => r.id)
}

function clearAutopilotReqs() {
  autopilotForm.requirement_ids = []
}

const sourceVersion = ref<ProjectVersion | null>(null)
const sourceDialog = ref(false)
const versionRepos = computed(() => detail.value?.versions.find(v => v.id === resolvedAutopilotVersionId.value)?.source_names || [])

function testSources(id: string) {
  sourceDialog.value = false
  void openAutopilotDialog()
  autopilotForm.version_id = id
}

const autopilotReadiness = computed(() => {
  const d = detail.value
  const repos = [...new Set([...(d?.repos || []).map(r => r.name), ...versionRepos.value])]
  const surfaces = d?.surfaces || []
  const accounts = d?.accounts || []
  const databases = d?.databases || []
  const hasWebSurface = surfaces.some(
    (s) => (s.kind === 'web' || s.kind === 'h5' || s.kind === 'miniapp') && Boolean(s.base_url?.trim())
  )
  const hasAnySurfaceSource = surfaces.some(
    (s) => Boolean(s.base_url?.trim() || s.repo_path?.trim() || s.repo_git_url?.trim())
  )
  const hasBasicInfoSource =
    repos.length > 0 || hasAnySurfaceSource || databases.length > 0 || Boolean(d?.description?.trim())
  return {
    repoCount: repos.length,
    surfaceCount: surfaces.length,
    accountCount: accounts.length,
    databaseCount: databases.length,
    hasWebSurface,
    hasBasicInfoSource,
  }
})

async function openAutopilotDialog() {
  if (!detail.value) {
    ElMessage.warning('请先选择一个测试项目')
    return
  }
  const versions = (detail.value.versions || []).filter((v) => !v.is_baseline)
  const matchActive = versions.some((v) => v.id === store.activeVersionId)
  autopilotForm.version_id = matchActive ? store.activeVersionId : ''
  autopilotForm.requirement_ids = []
  autopilotForm.include_regression = false
  autopilotForm.build_id = ''
  autopilotForm.environment = 'default'
  autopilotReqSearch.value = ''
  autopilotPreview.value = null
  autopilotAdvancedOpen.value = []
  autopilotForm.dimensions = ['functional', 'ux', 'unit', 'security', 'integration']
  autopilotForm.target_cases = 0
  autopilotForm.budget_minutes = null
  autopilotForm.req_concurrency = 2
  autopilotForm.force_refresh_context = false
  autopilotForm.run_smoke_first = true
  autopilotForm.script_kind = 'executable'
  autopilotForm.run_rule_extraction = true
  autopilotForm.run_case_review = true
  autopilotForm.case_design_concurrency = 0
  autopilotForm.defer_review = false
  autopilotForm.run_script_and_execute = true
  autopilotForm.run_exploration = true
  autopilotForm.exploration_personas = ['flow_walker', 'boundary_breaker', 'security_auditor', 'ux_inspector']
  autopilotForm.exploration_concurrency = 0
  autopilotForm.exploration_max_steps = 45
  autopilotForm.deep_mode = false
  autopilotForm.include_a11y_audit = false
  autopilotForm.generate_report = true
  autopilotForm.model = ''
  autopilotForm.custom_prompt = ''
  autopilotDialog.value = true
  try {
    const cfg = await modelsApi.get()
    availableModels.value = Object.keys(cfg.models || {})
  } catch {
    availableModels.value = []
  }
}

async function handlePreviewAutopilot() {
  if (!detail.value) return
  previewingAutopilot.value = true
  try {
    // 预览与启动共用版本、需求、回归范围、构建、环境和脚本类型，调整范围字段时两处需同步。
    autopilotPreview.value = await projectsApi.previewAutopilot(detail.value.id, {
      version_id: autopilotForm.version_id || null,
      requirement_ids: [...autopilotForm.requirement_ids],
      include_regression: autopilotForm.include_regression,
      build_id: autopilotForm.build_id.trim(),
      environment: autopilotForm.environment.trim() || 'default',
      script_kind: autopilotForm.script_kind,
    })
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '预览执行范围失败')
  } finally {
    previewingAutopilot.value = false
  }
}

async function triggerAutopilotRequest(force = false) {
  if (!detail.value) return
  const dims: CaseDimension[] = autopilotForm.dimensions.length
    ? [...autopilotForm.dimensions]
    : ['functional', 'ux', 'unit', 'security', 'integration']
  const payload: AutopilotTriggerPayload & {
    deep_mode?: boolean
    include_a11y_audit?: boolean
  } = {
    version_id: autopilotForm.version_id || null,
    requirement_ids: [...autopilotForm.requirement_ids],
    include_regression: autopilotForm.include_regression,
    build_id: autopilotForm.build_id.trim(),
    environment: autopilotForm.environment.trim() || 'default',
    dimensions: dims,
    target_cases: autopilotForm.target_cases,
    budget_minutes: autopilotForm.budget_minutes || null,
    req_concurrency: autopilotForm.req_concurrency,
    force_refresh_context: autopilotForm.force_refresh_context,
    run_smoke_first: autopilotForm.run_smoke_first,
    custom_prompt: autopilotForm.custom_prompt.trim(),
    script_kind: autopilotForm.script_kind,
    run_rule_extraction: autopilotForm.run_rule_extraction,
    run_case_review: autopilotForm.run_case_review,
    // 推迟分片评审的前提是后续会统一评审。关闭综合评审时忽略表单里保留的延后选项。
    case_design_concurrency: autopilotForm.case_design_concurrency || undefined,
    defer_review: autopilotForm.run_case_review && autopilotForm.defer_review,
    run_script_and_execute: autopilotForm.run_script_and_execute,
    run_exploration: autopilotForm.run_exploration,
    exploration_personas: autopilotForm.exploration_personas.length
      ? [...autopilotForm.exploration_personas]
      : ['flow_walker', 'boundary_breaker', 'security_auditor', 'ux_inspector'],
    exploration_concurrency: autopilotForm.exploration_concurrency || undefined,
    exploration_max_steps: autopilotForm.exploration_max_steps,
    deep_mode: autopilotForm.deep_mode,
    include_a11y_audit: autopilotForm.include_a11y_audit,
    generate_report: autopilotForm.generate_report,
    model: autopilotForm.model.trim() || null,
    force,
  }
  const projectId = detail.value.id
  const resp = await projectsApi.startAutopilot(projectId, payload)
  autopilotDialog.value = false
  if (store.activeProjectId !== projectId) {
    await store.selectProject(projectId)
  }
  // 后端可能自动选定或新建版本。先切到实际执行版本，等工作台按新范围挂载后再订阅任务。
  await store.refreshVersions(resp.version_id)
  await loadProjectDetail(projectId)
  await nextTick()
  await autopilotWorkbenchRef.value?.watchTask(resp.task_id)
  ElMessage.success(`全自动 AI 测试已启动（版本 ${resp.version_name}），7 阶段智能体正在串联运行`)
}

async function submitStartAutopilot() {
  if (!detail.value) return
  startingAutopilot.value = true
  try {
    await triggerAutopilotRequest(false)
  } catch (err) {
    if (err instanceof ApiError && err.status === 409) {
      try {
        await ElMessageBox.confirm(
          `${err.message || '当前项目已有运行中的全自动 AI 测试任务'}，是否强制并行启动新的全自动测试？`,
          '已有运行中的全自动任务',
          {
            type: 'warning',
            confirmButtonText: '强制并行启动',
            cancelButtonText: '取消',
          }
        )
        await triggerAutopilotRequest(true)
      } catch (forceErr) {
        if (forceErr !== 'cancel') {
          ElMessage.error(forceErr instanceof Error ? forceErr.message : '启动全自动 AI 测试失败')
        }
      }
    } else {
      ElMessage.error(err instanceof Error ? err.message : '启动全自动 AI 测试失败')
    }
  } finally {
    startingAutopilot.value = false
  }
}

function onAutopilotCompleted() {
  if (!detail.value) return
  void loadProjectDetail(detail.value.id)
  void store.refreshVersions()
}

function consumeAutopilotQuery() {
  if (route.query.autopilot !== '1') return
  if (loadingDetail.value || store.loadingContext) return
  const restQuery = { ...route.query }
  delete restQuery.autopilot
  if (detail.value) {
    void router.replace({ path: route.path, query: restQuery })
    void openAutopilotDialog()
  } else if (!store.projects.length) {
    void router.replace({ path: route.path, query: restQuery })
    ElMessage.info('暂无测试项目，请先新建项目并在底部直接启动全自动 AI 测试')
    openCreateProject()
  }
}

watch(
  () => [route.query.autopilot, detail.value?.id, loadingDetail.value, store.loadingContext],
  () => {
    consumeAutopilotQuery()
  },
  { immediate: true }
)
</script>

<template>
  <div class="page-wrap">
    <WorkspacePanel
      title="项目管理"
      :icon="Folder"
      refresh-label="刷新列表"
      @refresh="store.loadProjects()"
    >
      <template #tasks>
        <PageTaskWorkbench
          v-if="detail"
          ref="autopilotWorkbenchRef"
          :project-id="detail.id"
          scope="autopilot"
          title="全自动测试进度"
          @task-completed="onAutopilotCompleted"
        />
      </template>
      <template #actions>
        <el-button type="primary" :icon="Plus" @click="openCreateProject">新建项目</el-button>
      </template>

      <div class="projects-layout">
        <!-- 左侧项目列表 -->
        <aside v-if="store.projects.length !== 1" class="project-list-pane" aria-label="项目清单">
          <div class="panel-header">
            <h2 class="panel-title">项目清单 ({{ store.projects.length }})</h2>
          </div>
          <div class="project-items">
            <button
              v-for="(p, i) in store.projects"
              :key="p.id"
              type="button"
              class="project-item" :aria-pressed="p.id === selectedProjectId" :title="p.name + ' · ' + p.code + ' · ' + authStrategyLabel(p.default_auth?.strategy)"
              :class="{ active: p.id === selectedProjectId }"
              @click="pickProject(p.id)"
            >
              <span class="icon-tile" :class="'tone-' + projectColors[i % projectColors.length]">
                <component :is="projectIcons[i % projectIcons.length]" />
              </span>
              <span class="project-info">
                <span class="project-item-name">{{ p.name }}</span>
                <span class="project-item-meta num">{{ p.repo_count ?? 0 }} 仓 · {{ p.database_count ?? 0 }} 库 · {{ p.account_count }} 账号</span>
              </span>
              <CircleCheck v-if="p.id === selectedProjectId" class="selected" :size="18" />
            </button>
            <el-empty v-if="!store.projects.length" description="暂无项目，点击右上角新建" :image-size="60" />
          </div>
        </aside>

        <!-- 右侧项目配置详情与原生上下文状态 -->
        <div class="project-right-col">
        <section v-loading="loadingDetail" class="project-editor-pane">
          <template v-if="detail">
            <div class="panel-header project-head">
              <div class="project-heading">
                <span class="icon-tile tone-mint"><Folder /></span>
                <div class="project-info">
                  <h2 class="panel-title">{{ detail.name }}</h2>
                  <div class="project-item-meta" :title="detail.id">{{ detail.code }} · {{ detail.description || detail.id }}</div>
                </div>
              </div>
              <div class="detail-head-actions">
                <el-button :icon="VideoPlay" @click="openAutopilotDialog">启动 AI 测试</el-button>
                <el-dropdown trigger="click">
                  <el-button aria-label="更多项目操作" :icon="Ellipsis" />
                  <template #dropdown>
                    <el-dropdown-menu>
                      <el-dropdown-item disabled>ID {{ detail.id }}</el-dropdown-item>
                      <el-dropdown-item :icon="Delete" @click="handleDeleteProject(detail.id, detail.name)">删除项目</el-dropdown-item>
                    </el-dropdown-menu>
                  </template>
                </el-dropdown>
              </div>
            </div>

            <div class="editor-tabs-wrap">
              <nav class="project-nav" aria-label="项目配置">
                <button v-for="(label, key) in mainTabs" :key="key" :aria-pressed="activeTab === key"
                  @click="activeTab = key">{{ label }}<span v-if="key === 'materials' && totalDirtyRows" class="dirty-count" :aria-label="totalDirtyRows + ' 条未清理的测试数据'">{{ totalDirtyRows }}</span></button>
                <el-dropdown trigger="click" @command="(tab: string) => activeTab = tab">
                  <button :aria-pressed="!!extraTabs[activeTab]" :title="extraTabs[activeTab] || '更多配置'">
                    <span>{{ extraTabs[activeTab] || '更多' }}</span><ChevronDown :size="15" />
                  </button>
                  <template #dropdown>
                    <el-dropdown-menu>
                      <el-dropdown-item v-for="(label, tab) in extraTabs" :key="tab" :command="tab">{{ label }}</el-dropdown-item>
                    </el-dropdown-menu>
                  </template>
                </el-dropdown>
              </nav>
              <el-tabs v-model="activeTab" class="project-tabs">
                <!-- Tab 1: 基本信息与登录方式 -->
                <el-tab-pane label="基本信息与登录方式" name="basic" lazy>
                  <el-form label-position="top" class="tab-form">
                    <div class="two-col">
                      <el-form-item label="项目名称" required>
                        <el-input v-model="basicForm.name" />
                      </el-form-item>
                      <el-form-item label="测试数据前缀">
                        <el-input v-model="basicForm.data_prefix" placeholder="[AQA-TEST]" />
                      </el-form-item>
                    </div>

                    <el-form-item label="项目描述">
                      <el-input v-model="basicForm.description" type="textarea" :rows="2" />
                    </el-form-item>

                    <div class="two-col">
                      <el-form-item label="允许访问的域名">
                        <template #label="{ label }">
                          {{ label }}
                          <el-tooltip placement="top" :trigger="['hover', 'focus']">
                            <template #content>
                              <div class="host-help-text">
                                多个域名用逗号或换行分隔。AI 探索和测试脚本只能访问白名单内的主机及其子域名。留空时，系统仍会自动允许访问各端访问地址中的域名及其子域名。<br />
                                如需访问其他登录或接口服务，请补充域名或 IP，例如 sso.example.com, 127.0.0.1。无需填写协议、端口或路径。
                              </div>
                            </template>
                            <button type="button" class="host-help" aria-label="查看域名白名单说明">
                              <el-icon><QuestionFilled /></el-icon>
                            </button>
                          </el-tooltip>
                        </template>
                        <el-input v-model="basicForm.allowed_hosts_text" placeholder="127.0.0.1, localhost, test.internal" />
                      </el-form-item>
                      <el-form-item label="请求超时（秒）">
                        <el-input-number v-model="basicForm.timeout_s" :min="5" :max="120" style="width: 100%" />
                      </el-form-item>
                    </div>

                    <section class="login-settings">
                      <h3>登录方式</h3>
                      <AuthStrategyFields v-model="basicForm.default_auth" />
                    </section>

                    <details class="advanced">
                      <summary>测试选项与公共请求头</summary>
                    <div class="test-options">
                      <div class="test-option">
                        <el-switch v-model="basicForm.auto_confirm_repro_defect" aria-label="自动确认缺陷" />
                        <div>
                          自动确认缺陷
                          <p>开启后，首次发现的问题再独立复现 2 次，系统就会自动确认缺陷并标为“未修复”。关闭后，需人工确认。</p>
                        </div>
                      </div>
                      <div class="test-option">
                        <el-switch v-model="basicForm.record_video_on_failure" aria-label="测试录屏" />
                        <div>
                          测试录屏
                          <p>开启后，AI 探索和浏览器脚本都会录屏。探索录像始终保留，脚本录像默认只在用例失败或报错时保留。</p>
                        </div>
                      </div>
                    </div>

                    <el-form-item label="默认公共请求头（JSON 格式，可选）">
                      <el-input
                        v-model="basicForm.default_headers_text"
                        type="textarea"
                        :rows="3"
                        class="code-editor-textarea"
                        placeholder='{"x-web-platform": "pc-emp"}'
                      />
                    </el-form-item>

                    </details>
                    <div class="basic-actions">
                      <el-button @click="syncBasicForm(detail)">取消</el-button>
                      <el-button type="primary" :icon="Check" :loading="savingBasic" @click="saveBasicInfo">
                        保存修改
                      </el-button>
                    </div>
                  </el-form>
                </el-tab-pane>

                <el-tab-pane label="项目技能" name="skills" lazy>
                  <ProjectSkills :key="detail.id" :project="detail.id" :writable="store.user?.role !== 'viewer'" />
                </el-tab-pane>
                <el-tab-pane label="权限与审计" name="permissions" lazy>
                  <ProjectPermissions :key="detail.id" :project-id="detail.id" />
                </el-tab-pane>
                <el-tab-pane label="质量协作" name="quality" lazy>
                  <ProjectQuality :key="detail.id" :project="detail"/>
                </el-tab-pane>

                <!-- Tab 2: 系统入口 -->
                <el-tab-pane :label="`系统入口 (${detail.surfaces.length})`" name="surfaces" lazy>
                  <div class="tab-toolbar">
                    <span class="tab-hint">配置 PC 后台、H5 手机端、接口服务、小程序等测试环境访问地址。</span>
                    <el-button type="primary" size="small" :icon="Plus" @click="openSurfaceModal()">新增系统入口</el-button>
                  </div>
                  <el-table :data="detail.surfaces" border stripe>
                    <el-table-column prop="code" label="入口标识" width="110">
                      <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.code }}</span></template>
                    </el-table-column>
                    <el-table-column prop="name" label="入口名称" min-width="130" />
                    <el-table-column prop="kind" label="类型" width="90" align="center">
                      <template #default="{ row }">
                        <span class="status-pill pill-primary">{{ row.kind.toUpperCase() }}</span>
                      </template>
                    </el-table-column>
                    <el-table-column prop="base_url" label="访问地址" min-width="200" show-overflow-tooltip>
                      <template #default="{ row }"><span class="mono">{{ row.base_url || '-' }}</span></template>
                    </el-table-column>
                    <el-table-column label="绑定代码库（可选）" min-width="180" show-overflow-tooltip>
                      <template #default="{ row }">
                        <div class="mono" style="color: var(--text-muted)">{{ row.repo_path || row.repo_git_url || '可在「代码库」页签统一管理' }}</div>
                      </template>
                    </el-table-column>
                    <el-table-column label="操作" width="130" align="right">
                      <template #default="{ row }">
                        <el-button text type="primary" size="small" :icon="Edit" @click="openSurfaceModal(row)">编辑</el-button>
                        <el-button text type="danger" size="small" :icon="Delete" @click="removeSurface(row)">删除</el-button>
                      </template>
                    </el-table-column>
                  </el-table>
                </el-tab-pane>

                <!-- Tab 3: 多代码库 -->
                <el-tab-pane :label="`代码库 (${detail.repos?.length || 0})`" name="repos" lazy>
                  <div class="tab-toolbar">
                    <span class="tab-hint">如果不能直接连接 Git 仓库，请到<el-button link type="primary" @click="activeTab = 'versions'">版本目录上传源码压缩包（ZIP）</el-button>。此处维护项目共用的代码库。</span>
                    <el-button type="primary" size="small" :icon="Plus" @click="openRepoModal()">新增代码库</el-button>
                  </div>
                  <el-table :data="detail.repos || []" border stripe>
                    <el-table-column prop="name" label="代码库名称" min-width="150">
                      <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.name }}</span></template>
                    </el-table-column>
                    <el-table-column label="类型" width="100" align="center">
                      <template #default="{ row }">
                        <span class="status-pill pill-primary">{{ repoTypeLabel(row.repo_type) }}</span>
                      </template>
                    </el-table-column>
                    <el-table-column label="本地路径 / Git 地址" min-width="260" show-overflow-tooltip>
                      <template #default="{ row }">
                        <div v-if="row.local_path" class="mono">{{ row.local_path }}</div>
                        <div v-if="row.git_url" class="mono" style="color: var(--text-muted); font-size: 12px">{{ row.git_url }}</div>
                        <span v-if="!row.local_path && !row.git_url" style="color: var(--text-muted)">-</span>
                      </template>
                    </el-table-column>
                    <el-table-column label="分支 / 文档目录" width="140">
                      <template #default="{ row }">
                        <span class="mono">{{ row.branch || 'main' }}</span>
                        <span style="color: var(--text-muted); margin-left: 6px; font-size: 12px">{{ row.docs_dir || 'docs' }}</span>
                      </template>
                    </el-table-column>
                    <el-table-column prop="description" label="用途说明" min-width="150" show-overflow-tooltip />
                    <el-table-column label="操作" width="130" align="right">
                      <template #default="{ row }">
                        <el-button text type="primary" size="small" :icon="Edit" @click="openRepoModal(row)">编辑</el-button>
                        <el-button text type="danger" size="small" :icon="Delete" @click="removeRepo(row)">删除</el-button>
                      </template>
                    </el-table-column>
                  </el-table>
                </el-tab-pane>

                <!-- Tab 3: 跨端联动关系 -->
                <el-tab-pane :label="`跨端联动关系 (${detail.contracts.length})`" name="contracts" lazy>
                  <div class="tab-toolbar">
                    <span class="tab-hint">说明一个操作会影响哪些端。例如，企管端下发任务后，员工端应能收到并处理任务。</span>
                    <el-button type="primary" size="small" :icon="Plus" @click="openContractModal()">新增跨端联动</el-button>
                  </div>
                  <el-table :data="detail.contracts" border stripe>
                    <el-table-column prop="name" label="联动场景名称" min-width="180" />
                    <el-table-column label="业务流向" min-width="210">
                      <template #default="{ row }">
                        <div class="flow-chain">
                          <span class="status-pill pill-primary">{{ surfaceNameMap[row.source_surface] || row.source_surface }}</span>
                          <el-icon style="color: var(--text-muted)"><Right /></el-icon>
                          <span class="status-pill pill-success">{{ surfaceNameMap[row.target_surface] || row.target_surface }}</span>
                        </div>
                      </template>
                    </el-table-column>
                    <el-table-column label="共用接口 / 数据表" min-width="220">
                      <template #default="{ row }">
                        <div class="tag-cloud">
                          <el-tag v-for="api in row.shared_apis" :key="api" size="small" effect="plain" class="mono">{{ api }}</el-tag>
                          <el-tag v-for="tbl in row.shared_tables" :key="tbl" size="small" type="info" effect="plain" class="mono">{{ tbl }}</el-tag>
                        </div>
                      </template>
                    </el-table-column>
                    <el-table-column prop="description" label="联动说明" min-width="180" show-overflow-tooltip />
                    <el-table-column label="操作" width="130" align="right">
                      <template #default="{ row }">
                        <el-button text type="primary" size="small" :icon="Edit" @click="openContractModal(row)">编辑</el-button>
                        <el-button text type="danger" size="small" :icon="Delete" @click="removeContract(row)">删除</el-button>
                      </template>
                    </el-table-column>
                  </el-table>
                </el-tab-pane>

                <!-- Tab 4: 测试账号管理 -->
                <el-tab-pane :label="`测试账号 (${detail.accounts.length})`" name="accounts" lazy>
                  <div class="tab-toolbar">
                    <span class="tab-hint">可为管理员、员工等不同角色添加测试账号。平台加密保存密码，登录时不会把密码原文发给 AI。</span>
                    <el-button type="primary" size="small" :icon="Plus" @click="openAccountModal()">新增测试账号</el-button>
                  </div>
                  <el-table :data="detail.accounts" border stripe>
                    <el-table-column prop="alias" label="账号标识" width="140">
                      <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.alias }}</span></template>
                    </el-table-column>
                    <el-table-column prop="role" label="角色" width="120" />
                    <el-table-column prop="surface_code" label="适用入口" width="100">
                      <template #default="{ row }"><span class="mono">{{ row.surface_code || '全部' }}</span></template>
                    </el-table-column>
                    <el-table-column label="登录方式" width="140">
                      <template #default="{ row }">
                        <span v-if="row.auth_override" class="status-pill pill-warning">
                          单独配置：{{ authStrategyLabel(row.auth_override.strategy) }}
                        </span>
                        <span v-else class="status-pill pill-muted">沿用项目默认</span>
                      </template>
                    </el-table-column>
                    <el-table-column label="登录信息（已隐藏敏感内容）" min-width="150">
                      <template #default="{ row }">
                        <div class="tag-cloud">
                          <el-tag v-for="(val, k) in row.credentials_masked" :key="k" size="small" type="info" effect="plain" class="mono">
                            {{ k }}: {{ val }}
                          </el-tag>
                        </div>
                      </template>
                    </el-table-column>
                    <el-table-column prop="description" label="账号说明" min-width="180" show-overflow-tooltip />
                    <el-table-column label="操作" width="130" align="right">
                      <template #default="{ row }">
                        <el-button text type="primary" size="small" :icon="Edit" @click="openAccountModal(row)">编辑</el-button>
                        <el-button text type="danger" size="small" :icon="Delete" @click="removeAccount(row)">删除</el-button>
                      </template>
                    </el-table-column>
                  </el-table>
                </el-tab-pane>

                <!-- Tab 5: 测试数据库（仅查不改） -->
                <el-tab-pane :label="`测试数据库（只读） (${detail.databases.length})`" name="databases" lazy>
                  <div class="tab-toolbar">
                    <span class="tab-hint">可以添加多个测试数据库。填写地址、端口、库名、用户名和密码后，平台会加密保存密码，只允许查询数据。</span>
                    <el-button type="primary" size="small" :icon="Plus" @click="openDbModal()">新增测试数据库</el-button>
                  </div>
                  <el-table :data="detail.databases" border stripe>
                    <el-table-column prop="name" label="数据库名称" width="140">
                      <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.name }}</span></template>
                    </el-table-column>
                    <el-table-column label="类型" width="105" align="center">
                      <template #default>
                        <span class="status-pill pill-primary">MySQL</span>
                      </template>
                    </el-table-column>
                    <el-table-column label="数据库地址" min-width="210" show-overflow-tooltip>
                      <template #default="{ row }">
                        <span v-if="row.host" class="mono">{{ row.host }}:{{ row.port }}{{ row.database ? `/${row.database}` : '' }}</span>
                        <span v-else-if="row.has_dsn" class="status-pill pill-success">已加密保存连接串</span>
                        <span v-else-if="row.dsn_env" class="mono">环境变量: {{ row.dsn_env }}</span>
                        <span v-else style="color: var(--text-muted)">未配置地址</span>
                      </template>
                    </el-table-column>
                    <el-table-column label="账号" min-width="140">
                      <template #default="{ row }">
                        <span v-if="row.username" class="mono">{{ row.username }}</span>
                        <span v-if="row.has_password" class="status-pill pill-success" style="margin-left: 6px">已存密码</span>
                        <span v-if="!row.username && !row.has_password" style="color: var(--text-muted)">-</span>
                      </template>
                    </el-table-column>
                    <el-table-column prop="description" label="用途说明" min-width="140" show-overflow-tooltip />
                    <el-table-column label="连接测试结果" min-width="160">
                      <template #default="{ row }">
                        <span
                          v-if="dbTestResult[row.id]"
                          class="status-pill"
                          :class="dbTestResult[row.id].ok ? 'pill-success' : 'pill-danger'"
                        >
                          {{ dbTestResult[row.id].msg }}
                        </span>
                        <span v-else style="color: var(--text-muted); font-size: 12px">未测试</span>
                      </template>
                    </el-table-column>
                    <el-table-column label="操作" width="210" align="right">
                      <template #default="{ row }">
                        <el-button
                          text
                          type="primary"
                          size="small"
                          :icon="Connection"
                          :loading="testingDbId === row.id"
                          @click="handleTestDb(row)"
                        >
                          测连通
                        </el-button>
                        <el-button text type="primary" size="small" :icon="Edit" @click="openDbModal(row)">编辑</el-button>
                        <el-button text type="danger" size="small" :icon="Delete" @click="removeDatabase(row)">删除</el-button>
                      </template>
                    </el-table-column>
                  </el-table>
                </el-tab-pane>

                <!-- Tab 6: 版本目录 -->
                <el-tab-pane :label="`版本目录 (${detail.versions.length})`" name="versions" lazy>
                  <div class="tab-toolbar">
                    <span class="tab-hint">「全部版本」汇总整个项目的测试记录。每次迭代可以新建一个子版本，例如「12 月迭代」，在该版本下添加需求、编写用例和执行测试。</span>
                    <el-button type="primary" size="small" :icon="Plus" @click="openVersionModal()">新建版本</el-button>
                  </div>
                  <el-table :data="detail.versions" border stripe>
                    <el-table-column prop="name" label="版本名称" width="150">
                      <template #default="{ row }">
                        <span class="mono" style="font-weight: 600">{{ versionLabel(row) }}</span>
                        <el-tag v-if="row.is_baseline && versionLabel(row) !== '全部版本'" size="small" type="info" effect="plain" style="margin-left: 6px">全部版本</el-tag>
                        <el-tag v-if="row.id === store.activeVersionId" size="small" type="primary" style="margin-left: 6px">当前</el-tag>
                      </template>
                    </el-table-column>
                    <el-table-column label="状态" width="100" align="center">
                      <template #default="{ row }">
                        <span class="status-pill" :class="VERSION_STATUS_MAP[row.status]?.pill || 'pill-muted'">
                          {{ VERSION_STATUS_MAP[row.status]?.label || row.status }}
                        </span>
                      </template>
                    </el-table-column>
                    <el-table-column label="版本源码" width="132">
                      <template #default="{ row }">
                        <el-button v-if="!row.is_baseline" type="primary" link @click="sourceVersion = row; sourceDialog = true">
                          {{ row.source_names?.length ? row.source_names.length + ' 个源码包' : '源码包 / ZIP' }}
                        </el-button>
                        <span v-else>项目总览</span>
                      </template>
                    </el-table-column>
                    <el-table-column prop="description" label="版本说明" min-width="220">
                      <template #default="{ row }">{{ versionDescription(row) }}</template>
                    </el-table-column>
                    <el-table-column label="创建时间" width="150">
                      <template #default="{ row }"><span class="num">{{ formatTime(row.created_at) }}</span></template>
                    </el-table-column>
                    <el-table-column label="操作" width="210" align="right">
                      <template #default="{ row }">
                        <el-button text type="primary" size="small" @click="openVersionModal(row)">编辑</el-button>
                        <el-button text type="warning" size="small" @click="archiveVersion(row)">
                          {{ row.status === 'archived' ? '恢复' : '归档' }}
                        </el-button>
                        <el-button text type="danger" size="small" :disabled="row.is_baseline" @click="removeVersion(row)">删除</el-button>
                      </template>
                    </el-table-column>
                  </el-table>
                </el-tab-pane>

                <el-tab-pane name="materials" label="AI 测试资料" lazy>
                  <section v-loading="loadingContext" class="context-status-panel">
                    <div class="panel-header materials-header">
                      <div>
                        <h2 class="panel-title">
                          <el-icon><Cpu /></el-icon>
                          <span title="资料目录：.aqa-context/">AI 测试资料</span>
                        </h2>
                        <div class="ctx-sub-time">用于提炼业务规则、设计用例和排查缺陷。</div>
                        <div v-if="contextStatus?.checked_at || contextStatus?.generated_at" class="ctx-sub-time num">
                          最近检查：{{ formatTime(contextStatus.checked_at || contextStatus.generated_at) }}
                          <template v-if="contextStatus.total_files">
                            · 共 {{ formatNumber(contextStatus.total_files) }} 个文件
                          </template>
                          <template v-if="contextStatus.total_bytes">
                            · {{ formatBytes(contextStatus.total_bytes) }}
                          </template>
                        </div>
                      </div>
                      <div class="filter-group">
                        <span v-if="totalDirtyRows > 0" class="status-pill pill-danger">
                          <el-icon><WarningFilled /></el-icon>
                          发现 {{ formatNumber(totalDirtyRows) }} 条未清理的测试数据
                        </span>
                        <el-button :icon="Refresh" :loading="loadingContext" @click="loadContextStatus(detail.id)">
                          刷新状态
                        </el-button>
                        <el-button
                          type="primary"
                          :icon="Refresh"
                          :loading="refreshingContext"
                          @click="handleRefreshContext"
                        >
                          重新分析代码和数据库
                        </el-button>
                      </div>
                    </div>

                    <div class="materials-body">
                      <div v-if="contextError" class="callout-box callout-warning" style="margin-bottom: 12px">
                        <el-icon style="margin-top: 2px; flex-shrink: 0"><WarningFilled /></el-icon>
                        <div>{{ contextError }}</div>
                      </div>

                      <template v-if="contextStatus">
                        <!-- 1. 代码语义图谱 (code_map) 与平台资产总览 -->
                        <div class="ctx-kpi-grid">
                          <div class="ctx-kpi-box">
                            <div class="ctx-kpi-label">从代码中找到的接口</div>
                            <div class="ctx-kpi-val num">{{ codeMapSummary.cached ? formatNumber(codeMapSummary.backendApis) : '—' }}</div>
                            <div class="ctx-kpi-meta">
                              <span v-if="codeMapSummary.filesScanned" class="num">已分析 {{ formatNumber(codeMapSummary.filesScanned) }} 个文件</span>
                              <span v-else>{{ repoStatusRows.length ? '暂无文件统计' : '尚未添加代码库' }}</span>
                            </div>
                          </div>

                          <div class="ctx-kpi-box">
                            <div class="ctx-kpi-label">从代码中找到的页面入口</div>
                            <div class="ctx-kpi-val num">{{ codeMapSummary.cached ? formatNumber(codeMapSummary.frontendRoutes) : '—' }}</div>
                            <div class="ctx-kpi-meta">
                              <span class="status-pill" :class="codeMapSummary.cached ? 'pill-success' : 'pill-muted'">
                                {{ codeMapSummary.cached ? '已有分析结果' : '暂无分析结果' }}
                              </span>
                            </div>
                          </div>

                          <div class="ctx-kpi-box">
                            <div class="ctx-kpi-label">在线接口文档</div>
                            <div class="ctx-kpi-val">
                              <span class="status-pill" :class="codeMapSummary.openApiCount > 0 ? 'pill-success' : 'pill-muted'">
                                {{ codeMapSummary.openApiCount > 0 ? `已获取 ${codeMapSummary.openApiCount} 份` : '暂未获取' }}
                              </span>
                            </div>
                            <div class="ctx-kpi-meta mono">
                              {{ codeMapSummary.openApiNames.length ? codeMapSummary.openApiNames.join(', ') : '只从白名单内的地址获取' }}
                            </div>
                          </div>

                          <div class="ctx-kpi-box">
                            <div class="ctx-kpi-label">项目资料来源</div>
                            <div class="ctx-kpi-val ctx-sources num">
                              <span>{{ repoStatusRows.length }} 个代码库</span>
                              <span>{{ dbStatusRows.length }} 个数据库</span>
                            </div>
                            <div class="ctx-kpi-meta">
                              <span v-if="codeMapSummary.updatedAt" class="num">代码分析时间 {{ formatTime(codeMapSummary.updatedAt) }}</span>
                              <span v-else>测试开始前自动准备资料</span>
                            </div>
                          </div>
                        </div>

                        <!-- 2. 平台资产统计 -->
                        <div v-if="platformAssetStats.length" class="ctx-section">
                          <div class="ctx-section-title">项目文档和测试记录</div>
                          <div class="ctx-asset-chips">
                            <span v-for="stat in platformAssetStats" :key="stat.label" class="ctx-asset-chip">
                              <span class="ctx-asset-k">{{ stat.label }}</span>
                              <strong class="ctx-asset-v num">{{ formatNumber(stat.value) }}</strong>
                            </span>
                          </div>
                        </div>

                        <!-- 3. 各本地代码仓 Git 状态 -->
                        <div class="ctx-section">
                          <div class="ctx-section-title">{{ contextVersion ? store.activeVersion?.name : '项目默认' }} · 代码库（{{ repoStatusRows.length }}）</div>
                          <el-table v-if="repoStatusRows.length" :data="repoStatusRows" size="small" border stripe>
                            <el-table-column label="代码库" min-width="150">
                              <template #default="{ row }">
                                <span class="mono" style="font-weight: 600">{{ row.name }}</span>
                                <span v-if="row.repoType" class="ctx-inline-meta">{{ repoTypeLabel(row.repoType) }}</span>
                              </template>
                            </el-table-column>
                            <el-table-column label="代码分支 / 提交编号" width="180">
                              <template #default="{ row }">
                                <span v-if="!row.branch && !row.headShort" class="ctx-inline-meta">暂无版本信息</span>
                                <template v-else>
                                  <span v-if="row.branch" class="mono">{{ row.branch }}</span>
                                  <span v-if="row.headShort" class="mono ctx-inline-meta">@{{ row.headShort }}</span>
                                </template>
                              </template>
                            </el-table-column>
                            <el-table-column label="代码状态" width="160" align="center">
                              <template #default="{ row }">
                                <span v-if="!row.exists" class="status-pill pill-danger">找不到代码目录</span>
                                <span v-else-if="row.snapshot" class="status-pill pill-success">已上传的源码包</span>
                                <span v-else-if="!row.isGit" class="status-pill pill-muted">未使用版本管理</span>
                                <span v-else-if="row.isDirty" class="status-pill pill-warning">
                                  {{ row.dirtyCount ? `${row.dirtyCount} 个文件未提交` : '有未提交的修改' }}
                                </span>
                                <span v-else class="status-pill pill-success">无未提交的修改</span>
                              </template>
                            </el-table-column>
                            <el-table-column label="代码位置 / 说明" min-width="220">
                              <template #default="{ row }">
                                <el-tooltip v-if="row.path" :content="row.path" :trigger="['hover', 'focus']" :show-after="350">
                                  <div tabindex="0" class="mono ctx-path">{{ row.path }}</div>
                                </el-tooltip>
                                <div v-if="row.note" style="font-size: 12px; color: var(--text-muted)">{{ row.note }}</div>
                              </template>
                            </el-table-column>
                          </el-table>
                          <div v-else class="ctx-empty-hint">还没有代码库，请在上方「代码库」中添加</div>
                        </div>

                        <!-- 4. 只读数据库深层画像缓存 -->
                        <div class="ctx-section">
                          <div class="ctx-section-title">测试数据库（只读，共 {{ dbStatusRows.length }} 个）</div>
                          <p v-if="dbStatusRows.length" class="ctx-sub-time">下表显示上次检查的结果。系统通过前缀 <code>{{ detail.data_prefix || '[AQA-TEST]' }}</code> 识别测试数据。</p>
                          <el-table v-if="dbStatusRows.length" :data="dbStatusRows" size="small" border stripe>
                            <el-table-column label="数据库" min-width="140">
                              <template #default="{ row }">
                                <span class="mono" style="font-weight: 600">{{ row.name }}</span>
                                <span v-if="row.dialect" class="ctx-inline-meta">{{ row.dialect }}</span>
                              </template>
                            </el-table-column>
                            <el-table-column label="资料状态" width="120" align="center">
                              <template #default="{ row }">
                                <span v-if="row.error" class="status-pill pill-danger" :title="row.error">获取异常</span>
                                <span v-else-if="!row.cached" class="status-pill pill-muted">尚未获取</span>
                                <span v-else-if="row.stale" class="status-pill pill-warning">需要更新</span>
                                <span v-else class="status-pill pill-success">可用</span>
                              </template>
                            </el-table-column>
                            <el-table-column label="数据表和账号信息" min-width="190">
                              <template #default="{ row }">
                                <span v-if="!row.cached">—</span>
                                <span v-else class="num">{{ formatNumber(row.tableCount) }} 张表</span>
                                <span v-if="row.cached" class="num ctx-inline-meta">· {{ formatNumber(row.dictCount) }} 张表记录状态、类型等选项</span>
                                <span v-if="row.hasAccountMap" class="status-pill pill-primary" style="margin-left: 6px">
                                  关联账号数据{{ row.accountMatchesCount > 0 ? ` (${row.accountMatchesCount})` : '' }}
                                </span>
                              </template>
                            </el-table-column>
                            <el-table-column label="未清理的测试数据" width="175" align="center">
                              <template #default="{ row }">
                                <span v-if="row.dirtyRows > 0" class="status-pill pill-danger">
                                  <el-icon><WarningFilled /></el-icon>
                                  {{ formatNumber(row.dirtyRows) }} 条
                                </span>
                                <span v-else-if="row.cached" class="status-pill pill-success">未发现</span>
                                <span v-else style="font-size: 12px; color: var(--text-muted)">尚未检查</span>
                              </template>
                            </el-table-column>
                            <el-table-column label="获取时间 / 说明" min-width="170" show-overflow-tooltip>
                              <template #default="{ row }">
                                <div class="num">{{ row.cachedAt ? formatTime(row.cachedAt) : '-' }}</div>
                                <div v-if="row.error" style="font-size: 12px; color: var(--danger)">{{ row.error }}</div>
                              </template>
                            </el-table-column>
                          </el-table>
                          <div v-else class="ctx-empty-hint">暂未配置只读测试数据库，可在上方「测试数据库（只读）」页签添加</div>
                        </div>
                      </template>
                      <div v-else-if="!loadingContext && !contextError" class="ctx-empty-hint">
                        暂无资料，请点击「重新分析代码和数据库」。
                      </div>
                    </div>
                  </section>
                </el-tab-pane>
              </el-tabs>
            </div>
          </template>
          <el-empty v-else :description="store.projects.length ? '请选择项目以查看配置' : '尚无项目，请先新建项目'" />
        </section>
        </div>
      </div>
    </WorkspacePanel>

    <!-- 新建项目弹窗（极简：支持一次添加多个代码库、多个数据库和默认测试账号） -->
    <el-dialog v-model="createProjDialog" class="create-project-dialog" title="新建测试项目" width="var(--dialog-wide)" destroy-on-close>
      <el-form label-position="top">
        <div class="two-col">
          <el-form-item label="项目名称" required>
            <el-input v-model="createProjForm.name" placeholder="例如 工作号平台" />
          </el-form-item>
          <el-form-item label="项目 ID（小写字母与连字符）" required>
            <el-input v-model="createProjForm.id" placeholder="例如 worknumber" />
          </el-form-item>
        </div>
        <div class="two-col">
          <el-form-item label="用例编号前缀（大写字母）" required>
            <el-input v-model="createProjForm.code" placeholder="例如 WN" />
          </el-form-item>
          <el-form-item label="测试环境访问地址（可选）">
            <el-input v-model="createProjForm.base_url" placeholder="例如 http://10.20.1.100:8080" />
          </el-form-item>
        </div>
        <el-form-item label="项目简介（可选）">
          <el-input v-model="createProjForm.description" placeholder="一句话说明这是什么业务系统" />
        </el-form-item>

        <!-- 多代码库动态列表 -->
        <div class="quick-auth-card" style="margin-bottom: 12px">
          <div class="quick-list-head">
            <div>
              <div class="quick-auth-head">代码库</div>
              <div class="quick-auth-sub">可添加多个代码库，供 AI 整理业务规则和推荐回归用例。</div>
            </div>
            <el-button size="small" plain type="primary" :icon="Plus" @click="addQuickRepo">添加代码库</el-button>
          </div>
          <div v-for="(repo, idx) in createProjForm.repos" :key="idx" class="quick-row-box">
            <div class="quick-row-title">
              <strong>代码库 {{ idx + 1 }}</strong>
              <el-button text type="danger" :aria-label="'移除代码库 ' + (idx + 1)" :icon="Delete" @click="removeQuickRepo(idx)" />
            </div>
            <div class="two-col">
              <el-form-item label="代码库名称">
                <el-input v-model="repo.name" placeholder="例如 order-service" />
              </el-form-item>
              <el-form-item label="代码库类型">
                <el-select v-model="repo.repo_type">
                  <el-option v-for="t in REPO_TYPE_OPTIONS" :key="t.value" :label="t.label" :value="t.value" />
                </el-select>
              </el-form-item>
              <el-form-item label="本地代码路径">
                <el-input v-model="repo.local_path" placeholder="例如 /work/order-service" />
              </el-form-item>
              <el-form-item label="Git 仓库地址（可选）">
                <el-input v-model="repo.git_url" placeholder="https://git.example.com/project.git" />
              </el-form-item>
            </div>
          </div>
        </div>

        <!-- 多测试数据库动态列表 -->
        <div class="quick-auth-card" style="margin-bottom: 12px">
          <div class="quick-list-head">
            <div>
              <div class="quick-auth-head">测试数据库（可选）</div>
              <div class="quick-auth-sub">支持多个只读库，密码加密保存。</div>
            </div>
            <el-button size="small" plain type="primary" :icon="Plus" @click="addQuickDb">添加测试数据库</el-button>
          </div>
          <div v-for="(dbItem, idx) in createProjForm.databases" :key="idx" class="quick-row-box">
            <div class="quick-row-title">
              <strong>测试数据库 {{ idx + 1 }}</strong>
              <el-button text type="danger" :aria-label="'移除数据库 ' + (idx + 1)" :icon="Delete" @click="removeQuickDb(idx)" />
            </div>
            <div class="two-col">
              <el-form-item label="数据库别名"><el-input v-model="dbItem.name" placeholder="例如 核心库" /></el-form-item>
              <el-form-item label="数据库类型">
                <el-select v-model="dbItem.db_type" disabled>
                  <el-option label="MySQL" value="mysql" />
                </el-select>
              </el-form-item>
              <el-form-item label="数据库地址"><el-input v-model="dbItem.host" placeholder="IP 或域名" /></el-form-item>
              <el-form-item label="端口"><el-input-number v-model="dbItem.port" :min="1" :max="65535" :controls="false" /></el-form-item>
              <el-form-item label="库名"><el-input v-model="dbItem.database" placeholder="例如 biz_core" /></el-form-item>
              <el-form-item label="用户名"><el-input v-model="dbItem.username" placeholder="建议使用只读账号" /></el-form-item>
              <el-form-item label="密码"><el-input v-model="dbItem.password" type="password" show-password /></el-form-item>
            </div>
          </div>
        </div>

        <details class="quick-auth-card optional-account">
          <summary class="quick-auth-head">测试账号与登录说明（可选）</summary>
          <div class="quick-auth-sub">
            默认由 <strong>AI 自动看登录页面</strong> 完成登录，不用填登录接口路径和加密密钥；密码/手机号全程加密保存，绝不发给大模型。
          </div>
          <div class="two-col" style="margin-top: 10px">
            <el-form-item label="测试手机号（可选）">
              <el-input v-model="createProjForm.first_phone" placeholder="例如 13800001111" />
            </el-form-item>
            <el-form-item label="固定验证码（可选）">
              <el-input v-model="createProjForm.first_sms_code" placeholder="例如 123456" />
            </el-form-item>
            <el-form-item label="用户名 / 账号（可选）">
              <el-input v-model="createProjForm.first_username" placeholder="非手机号登录时填写" />
            </el-form-item>
            <el-form-item label="登录密码（可选）">
              <el-input v-model="createProjForm.first_password" type="password" show-password placeholder="有密码时填写" />
            </el-form-item>
          </div>
          <div class="two-col">
            <el-form-item label="直接登录 Token（可选，免登录接口项目填）">
              <el-input v-model="createProjForm.first_token" type="password" show-password placeholder="有固定 Token 时直接填这里" />
            </el-form-item>
            <el-form-item label="登录补充说明（可选，用大白话写）">
              <el-input v-model="createProjForm.login_hint" placeholder="例如：先点测试模式，输入手机号点登录" />
            </el-form-item>
          </div>
        </details>

        <el-collapse v-model="createProjAdvanced" style="margin-top: 12px">
          <el-collapse-item title="高级选项 · 测试数据前缀与登录方式" name="adv">
            <el-form-item label="测试数据统一前缀">
              <el-input v-model="createProjForm.data_prefix" placeholder="[AQA-TEST]" />
            </el-form-item>
            <AuthStrategyFields v-model="createProjForm.default_auth" compact />
          </el-collapse-item>
        </el-collapse>
      </el-form>
      <template #footer>
        <el-button :disabled="creatingProj" @click="createProjDialog = false">取消</el-button>
        <el-button
          type="primary"
          plain
          :loading="creatingProj && creatingProjMode === 'create'"
          :disabled="creatingProj"
          @click="submitCreateProject(false)"
        >
          创建项目
        </el-button>
        <el-button
          type="success"
          :icon="MagicStick"
          :loading="creatingProj && creatingProjMode === 'autopilot'"
          :disabled="creatingProj"
          @click="submitCreateProject(true)"
        >
          创建并启动 AI 测试
        </el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="sourceDialog" :title="'版本源码 · ' + sourceVersion?.name" width="var(--dialog-short)" destroy-on-close>
      <VersionSources v-if="sourceVersion" :key="sourceVersion.id" :version="sourceVersion" :project="sourceVersion.project_id"
        :writable="store.user?.role !== 'viewer'" @uploaded="loadProjectDetail(sourceVersion.project_id)" @start="testSources" />
    </el-dialog>

    <!-- 启动项目全自动 AI 测试弹窗（AQA-09 精简首屏 + 可折叠高级配置） -->
    <el-dialog v-model="autopilotDialog" title="启动项目全自动 AI 测试" width="var(--dialog-wide)" destroy-on-close>
      <div v-if="detail">
        <!-- 项目就绪度总览 -->
        <div class="autopilot-readiness-grid">
          <div class="autopilot-ready-box">
            <span class="autopilot-ready-k">代码库</span>
            <strong class="autopilot-ready-v num">{{ autopilotReadiness.repoCount }} 个</strong>
          </div>
          <div class="autopilot-ready-box">
            <span class="autopilot-ready-k">系统入口</span>
            <strong class="autopilot-ready-v num">{{ autopilotReadiness.surfaceCount }} 个</strong>
          </div>
          <div class="autopilot-ready-box">
            <span class="autopilot-ready-k">测试账号</span>
            <strong class="autopilot-ready-v num">{{ autopilotReadiness.accountCount }} 个</strong>
          </div>
          <div class="autopilot-ready-box">
            <span class="autopilot-ready-k">只读数据库</span>
            <strong class="autopilot-ready-v num">{{ autopilotReadiness.databaseCount }} 个</strong>
          </div>
        </div>

        <p v-if="versionRepos.length">本次使用版本源码包 · {{ versionRepos.join('、') }}</p>
        <div v-if="!autopilotReadiness.hasBasicInfoSource" class="callout-box callout-warning" style="margin-bottom: 12px">
          <el-icon style="margin-top: 2px; flex-shrink: 0"><WarningFilled /></el-icon>
          <div>
            还没有添加代码库、系统入口、数据库或项目简介。如果知识库和需求文档也为空，请先补充至少一项资料，再启动测试。
          </div>
        </div>

        <el-form label-position="top">
          <div class="two-col">
            <el-form-item label="测试版本（留空时使用最近的活跃子版本）">
              <el-select v-model="autopilotForm.version_id" clearable placeholder="请选择子版本（无子版本请先新建）" style="width: 100%">
                <el-option
                  v-for="v in detail.versions.filter((x) => !x.is_baseline)"
                  :key="v.id"
                  :label="`${v.name}（${VERSION_STATUS_MAP[v.status]?.label || v.status}）`"
                  :value="v.id"
                />
              </el-select>
            </el-form-item>
            <el-form-item label="测试时长和用例数量（可选）">
              <div style="display: flex; gap: 8px; width: 100%">
                <el-input-number
                  v-model="autopilotForm.budget_minutes"
                  :min="1"
                  :max="240"
                  placeholder="分钟"
                  controls-position="right"
                  style="flex: 1"
                />
                <el-input-number
                  v-model="autopilotForm.target_cases"
                  :min="0"
                  :max="300"
                  controls-position="right"
                  style="flex: 1"
                />
              </div>
              <div style="font-size: 11px; color: var(--text-muted); margin-top: 2px">
                左侧填最长测试时间，留空不限时。右侧填希望生成的用例总数，填 0 由 AI 决定。
              </div>
            </el-form-item>
          </div>

          <el-form-item label="本次测试重点（可选，自然语言描述）" style="margin-bottom: 12px">
            <el-input
              v-model="autopilotForm.custom_prompt"
              type="textarea"
              :rows="2"
              placeholder="例如：检查重复收到支付通知是否会重复扣款、能否看到其他公司的数据，以及导出数量达到上限时的处理"
            />
          </el-form-item>

          <div v-if="loadingAutopilotReqs || autopilotActiveReqs.length > 0" class="autopilot-req-picker" style="margin-bottom: 12px">
            <div class="autopilot-req-head">
              <div class="autopilot-req-title-row">
                <span class="autopilot-inline-label" style="font-weight: 600; color: var(--text-strong)">
                  指定覆盖需求（可选）
                </span>
                <span v-if="autopilotForm.requirement_ids.length > 0" class="status-pill pill-primary num">
                  已勾选 {{ autopilotForm.requirement_ids.length }} / {{ autopilotActiveReqs.length }} 条
                </span>
                <span
                  v-else
                  class="status-pill num"
                  :class="autopilotActiveReqs.length >= 10 ? 'pill-warning' : 'pill-muted'"
                >
                  未勾选将跑全部 {{ autopilotActiveReqs.length }} 条活跃需求
                </span>
              </div>
              <div class="autopilot-req-actions">
                <el-button size="small" link type="primary" :disabled="!filteredAutopilotReqs.length" @click="selectFilteredAutopilotReqs">
                  全选 ({{ filteredAutopilotReqs.length }})
                </el-button>
                <el-button size="small" link type="primary" :disabled="!autopilotZeroCaseReqs.length" @click="selectZeroCaseAutopilotReqs">
                  无用例 ({{ autopilotZeroCaseReqs.length }})
                </el-button>
                <el-button size="small" link :disabled="!autopilotForm.requirement_ids.length" @click="clearAutopilotReqs">
                  清空
                </el-button>
              </div>
            </div>
            <el-input
              v-model="autopilotReqSearch"
              size="small"
              clearable
              :prefix-icon="Search"
              placeholder="按需求编号或标题关键词筛选…"
              style="margin-top: 6px"
            />
            <div v-loading="loadingAutopilotReqs" class="autopilot-req-list" style="max-height: 150px">
              <el-checkbox-group v-if="filteredAutopilotReqs.length" v-model="autopilotForm.requirement_ids" class="autopilot-req-group">
                <el-checkbox v-for="req in filteredAutopilotReqs" :key="req.id" :value="req.id" class="autopilot-req-item">
                  <div class="autopilot-req-item-row">
                    <span class="code-badge mono autopilot-req-code">{{ req.code || req.id.slice(0, 8) }}</span>
                    <span class="autopilot-req-title" :title="req.title">{{ req.title }}</span>
                    <span class="autopilot-req-count num" :class="(req.case_count ?? 0) > 0 ? 'has-cases' : ''">
                      {{ req.case_count ?? 0 }} 用例
                    </span>
                  </div>
                </el-checkbox>
              </el-checkbox-group>
              <div v-else-if="!loadingAutopilotReqs" class="autopilot-req-empty">未匹配到符合条件的活跃需求</div>
            </div>
          </div>

          <div style="display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 10px">
            <el-checkbox v-model="autopilotForm.include_regression" :disabled="autopilotForm.requirement_ids.length === 0">
              只测试指定需求时，同时运行本版本已生效的核心回归用例
            </el-checkbox>
            <el-button size="small" plain type="primary" :loading="previewingAutopilot" @click="handlePreviewAutopilot">
              预览范围与必测清单
            </el-button>
          </div>
          <div
            v-if="autopilotPreview"
            style="padding: 10px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--bg-subtle); margin-bottom: 12px"
          >
            <div style="display: flex; flex-wrap: wrap; gap: 8px; align-items: center; font-size: 12px; margin-bottom: 8px">
              <span class="status-pill" :class="autopilotPreview.scope_level === 'partial' ? 'pill-warning' : 'pill-primary'">
                {{ autopilotPreview.scope_level === 'partial' ? '局部范围' : '全版本范围' }}
              </span>
              <span class="num">总计 {{ autopilotPreview.counts.total }} 条（范围 {{ autopilotPreview.counts.scope_cases }} · 回归 {{ autopilotPreview.counts.regression_extra }}）</span>
              <span class="num">P0 {{ autopilotPreview.counts.p0_total }} 条</span>
              <span class="num">脚本就绪 {{ autopilotPreview.counts.script_ready }} · 缺失 {{ autopilotPreview.counts.script_missing }} · 过期 {{ autopilotPreview.counts.script_stale }}</span>
            </div>
            <el-table v-if="autopilotPreview.items.length" :data="autopilotPreview.items.slice(0, 30)" size="small" border max-height="180">
              <el-table-column prop="code" label="用例" width="110" />
              <el-table-column prop="priority" label="级别" width="60" align="center" />
              <el-table-column prop="title" label="标题" min-width="180" show-overflow-tooltip />
              <el-table-column label="来源" width="76" align="center">
                <template #default="{ row }">{{ row.origin === 'regression' ? '回归' : '范围' }}</template>
              </el-table-column>
              <el-table-column label="脚本状态" width="120" align="center">
                <template #default="{ row }">
                  <span class="status-pill" :class="SCRIPT_STATUS_MAP[row.script_status]?.pill || 'pill-muted'">
                    {{ SCRIPT_STATUS_MAP[row.script_status]?.label || row.script_status }}
                  </span>
                </template>
              </el-table-column>
            </el-table>
            <div v-else style="font-size: 12px; color: var(--text-muted)">所选范围内还没有用例。启用第 3 步后，AI 会自动设计用例。</div>
          </div>

          <el-collapse v-model="autopilotAdvancedOpen">
            <el-collapse-item title="高级设置 · 测试范围、模型、并发与构建信息" name="advanced">
              <div class="two-col" style="margin-top: 6px">
                <el-form-item label="构建标识 / Commit（build_id）">
                  <el-input v-model="autopilotForm.build_id" placeholder="例如 build-101-abc1234" clearable />
                </el-form-item>
                <el-form-item label="目标测试环境（environment）">
                  <el-input v-model="autopilotForm.environment" placeholder="例如 default / staging" clearable />
                </el-form-item>
              </div>
              <div class="two-col">
                <el-form-item label="指定 AI 模型（可选）">
                  <el-select v-model="autopilotForm.model" clearable placeholder="留空时按系统设置为每个步骤选择模型" style="width: 100%">
                    <el-option v-for="m in availableModels" :key="m" :label="m" :value="m" />
                  </el-select>
                </el-form-item>
                <el-form-item label="同时为几条需求设计用例（1～4）">
                  <el-input-number v-model="autopilotForm.req_concurrency" :min="1" :max="4" style="width: 100%" />
                </el-form-item>
              </div>
              <div style="display: flex; flex-wrap: wrap; gap: 18px; margin-bottom: 12px">
                <el-checkbox v-model="autopilotForm.run_smoke_first">先运行已验证的脚本，尽早发现问题</el-checkbox>
                <el-checkbox v-model="autopilotForm.force_refresh_context">重新分析代码和数据库，不使用上次的结果</el-checkbox>
              </div>

              <div class="autopilot-stage-config">
                <div class="autopilot-toggle-row">
                  <div class="autopilot-toggle-info">
                    <div class="autopilot-toggle-name"><span class="stage-idx-chip num">2</span>整理业务规则和各端之间的交互要求</div>
                  </div>
                  <el-switch v-model="autopilotForm.run_rule_extraction" />
                </div>
                <div class="autopilot-toggle-row autopilot-toggle-row--col">
                  <div class="autopilot-toggle-top">
                    <div class="autopilot-toggle-info">
                      <div class="autopilot-toggle-name"><span class="stage-idx-chip num">3</span>生成测试用例并补充遗漏的场景</div>
                      <span class="tab-hint">不同需求共用并发上限。指定多路后，单模块可按所选维度分组。</span>
                    </div>
                    <div class="autopilot-inline-ctrl">
                      <span class="autopilot-inline-label">生成并发上限</span>
                      <ConcurrencySelect v-model="autopilotForm.case_design_concurrency" label="用例生成并发上限" size="small" />
                    </div>
                  </div>
                  <el-checkbox-group v-model="autopilotForm.dimensions" class="autopilot-dim-group">
                    <el-checkbox v-for="dim in DIMENSION_OPTIONS" :key="dim.value" :value="dim.value">{{ dim.label }}</el-checkbox>
                  </el-checkbox-group>
                </div>
                <div class="autopilot-toggle-row">
                  <div class="autopilot-toggle-info">
                    <div class="autopilot-toggle-name"><span class="stage-idx-chip num">4</span>统一评审用例并锁定预期结果</div>
                  </div>
                  <el-switch v-model="autopilotForm.run_case_review" />
                </div>
                <div v-if="autopilotForm.run_case_review" class="autopilot-toggle-row">
                  <div class="autopilot-toggle-info">
                    <div class="autopilot-toggle-name">合并评审</div>
                    <span class="tab-hint">省去每批生成后的单独评审。第 4 阶段统一评审，补充用例仍须复核。</span>
                  </div>
                  <el-switch v-model="autopilotForm.defer_review" aria-label="合并评审" />
                </div>
                <div class="autopilot-toggle-row autopilot-toggle-row--col">
                  <div class="autopilot-toggle-top">
                    <div class="autopilot-toggle-info">
                      <div class="autopilot-toggle-name"><span class="stage-idx-chip num">5-6</span>生成并运行脚本，失败时尝试修复脚本</div>
                    </div>
                    <el-switch v-model="autopilotForm.run_script_and_execute" />
                  </div>
                  <div v-if="autopilotForm.run_script_and_execute" class="autopilot-sub-row autopilot-sub-row--wrap">
                    <span class="autopilot-inline-label">脚本类型：</span>
                    <el-radio-group v-model="autopilotForm.script_kind" class="scope-options" size="small">
                      <el-radio-button value="executable">接口和页面测试脚本</el-radio-button>
                      <el-radio-button value="regression_api">按用例回归方式生成</el-radio-button>
                    </el-radio-group>
                  </div>
                </div>
                <div class="autopilot-toggle-row autopilot-toggle-row--col">
                  <div class="autopilot-toggle-top">
                    <div class="autopilot-toggle-info">
                      <div class="autopilot-toggle-name">
                        <span class="stage-idx-chip num">7a</span>让 AI 以不同角色探索页面
                        <span v-if="!autopilotReadiness.hasWebSurface" class="status-pill pill-warning">无 Web/H5 入口，将自动跳过</span>
                      </div>
                    </div>
                    <el-switch v-model="autopilotForm.run_exploration" />
                  </div>
                  <div v-if="autopilotForm.run_exploration" class="autopilot-sub-row autopilot-sub-row--wrap">
                    <el-checkbox-group v-model="autopilotForm.exploration_personas" class="autopilot-dim-group">
                      <el-checkbox v-for="p in AUTOPILOT_PERSONA_OPTIONS" :key="p.id" :value="p.id">{{ p.label }}</el-checkbox>
                    </el-checkbox-group>
                    <div class="autopilot-inline-ctrl">
                      <span class="autopilot-inline-label">探索并发上限</span>
                      <ConcurrencySelect v-model="autopilotForm.exploration_concurrency" label="探索并发上限" size="small" />
                    </div>
                    <div class="autopilot-inline-ctrl">
                      <span class="autopilot-inline-label">每个角色最多操作几步</span>
                      <el-input-number v-model="autopilotForm.exploration_max_steps" :min="5" :max="500" size="small" style="width: 100px" />
                    </div>
                  </div>
                  <div v-if="autopilotForm.run_exploration" class="autopilot-sub-row autopilot-sub-row--wrap">
                    <div class="autopilot-dim-group">
                      <el-checkbox v-model="autopilotForm.deep_mode">深度挖雷模式（≥12 分区 · ≥70 步）</el-checkbox>
                      <el-checkbox v-model="autopilotForm.include_a11y_audit">包含无障碍(WCAG)扫描</el-checkbox>
                    </div>
                  </div>
                </div>
                <div class="autopilot-toggle-row">
                  <div class="autopilot-toggle-info">
                    <div class="autopilot-toggle-name"><span class="stage-idx-chip num">7b</span>自动生成版本测试报告</div>
                  </div>
                  <el-switch v-model="autopilotForm.generate_report" />
                </div>
              </div>
            </el-collapse-item>
          </el-collapse>
        </el-form>
      </div>

      <template #footer>
        <el-button :disabled="startingAutopilot" @click="autopilotDialog = false">取消</el-button>
        <el-button type="primary" :icon="VideoPlay" :loading="startingAutopilot" @click="submitStartAutopilot">
          立即启动全部智能体
        </el-button>
      </template>
    </el-dialog>

    <!-- 多代码库弹窗 -->
    <el-dialog v-model="repoDialog" :title="editingRepoId ? '编辑代码库' : '新增代码库'" width="var(--dialog-form)" destroy-on-close>
      <el-form label-position="top">
        <div class="two-col">
          <el-form-item label="代码库名称" required>
            <el-input v-model="repoForm.name" placeholder="例如 worknumber-order-service" />
          </el-form-item>
          <el-form-item label="代码库类型">
            <el-select v-model="repoForm.repo_type" style="width: 100%">
              <el-option v-for="t in REPO_TYPE_OPTIONS" :key="t.value" :label="t.label" :value="t.value" />
            </el-select>
          </el-form-item>
        </div>
        <el-form-item label="本地代码路径（供 AI 整理规则和选择回归用例）">
          <el-input v-model="repoForm.local_path" placeholder="例如 /Users/xxx/work/order-service" />
        </el-form-item>
        <div class="two-col">
          <el-form-item label="Git 仓库地址（可选）">
            <el-input v-model="repoForm.git_url" placeholder="https://git.internal/org/order-service.git" />
          </el-form-item>
          <el-form-item label="默认分支">
            <el-input v-model="repoForm.branch" placeholder="main" />
          </el-form-item>
        </div>
        <div class="two-col">
          <el-form-item label="需求/设计文档目录">
            <el-input v-model="repoForm.docs_dir" placeholder="docs" />
          </el-form-item>
          <el-form-item label="关联系统入口（可选）">
            <el-select v-model="repoForm.surface_code" clearable placeholder="不限 / 通用微服务" style="width: 100%">
              <el-option v-for="s in detail?.surfaces || []" :key="s.code" :label="`${s.name} (${s.code})`" :value="s.code" />
            </el-select>
          </el-form-item>
        </div>
        <el-form-item label="用途说明（可选）">
          <el-input v-model="repoForm.description" placeholder="例如：订单与审批核心后端微服务" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="repoDialog = false">取消</el-button>
        <el-button type="primary" :loading="savingRepo" @click="submitRepo">保存代码库</el-button>
      </template>
    </el-dialog>

    <!-- 系统入口与仓库弹窗 -->
    <el-dialog v-model="surfaceDialog" :title="editingSurfaceId ? '编辑系统入口与代码库' : '新增系统入口与代码库'" width="var(--dialog-form)" destroy-on-close>
      <el-form label-position="top">
        <div class="two-col">
          <el-form-item label="入口标识（英文短码）" required>
            <el-input v-model="surfaceForm.code" placeholder="例如 admin_web / emp_h5 / api" />
          </el-form-item>
          <el-form-item label="入口名称" required>
            <el-input v-model="surfaceForm.name" placeholder="例如 工作号企管端" />
          </el-form-item>
        </div>
        <div class="two-col">
          <el-form-item label="端类型">
            <el-select v-model="surfaceForm.kind" style="width: 100%">
              <el-option v-for="k in SURFACE_KIND_OPTIONS" :key="k.value" :label="k.label" :value="k.value" />
            </el-select>
          </el-form-item>
          <el-form-item label="测试环境访问地址">
            <el-input v-model="surfaceForm.base_url" placeholder="http://127.0.0.1:8101" />
          </el-form-item>
        </div>
        <div class="two-col">
          <el-form-item label="代码仓库名称">
            <el-input v-model="surfaceForm.repo_name" placeholder="例如 worknumber-admin-web" />
          </el-form-item>
          <el-form-item label="需求文档目录">
            <el-input v-model="surfaceForm.docs_dir" placeholder="docs" />
          </el-form-item>
        </div>
        <el-form-item label="服务器本地代码路径（供 AI 整理规则和选择回归用例）">
          <el-input v-model="surfaceForm.repo_path" placeholder="/path/to/local/repo" />
        </el-form-item>
        <div class="two-col">
          <el-form-item label="Git 仓库地址">
            <el-input v-model="surfaceForm.repo_git_url" placeholder="https://git.internal/org/repo.git" />
          </el-form-item>
          <el-form-item label="默认分支">
            <el-input v-model="surfaceForm.repo_branch" placeholder="main" />
          </el-form-item>
        </div>
      </el-form>
      <template #footer>
        <el-button @click="surfaceDialog = false">取消</el-button>
        <el-button type="primary" :loading="savingSurface" @click="submitSurface">保存</el-button>
      </template>
    </el-dialog>

    <!-- 跨端联动关系弹窗 -->
    <el-dialog v-model="contractDialog" :title="editingContractId ? '编辑跨端联动关系' : '新增跨端联动关系'" width="var(--dialog-form)" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="联动场景名称" required>
          <el-input v-model="contractForm.name" placeholder="例如 企管端分配工作号 -> 员工端激活使用" />
        </el-form-item>
        <div class="two-col">
          <el-form-item label="操作发起端" required>
            <el-select v-model="contractForm.source_surface" filterable allow-create style="width: 100%">
              <el-option v-for="s in detail?.surfaces || []" :key="s.code" :label="`${s.name} (${s.code})`" :value="s.code" />
            </el-select>
          </el-form-item>
          <el-form-item label="结果接收端" required>
            <el-select v-model="contractForm.target_surface" filterable allow-create style="width: 100%">
              <el-option v-for="s in detail?.surfaces || []" :key="s.code" :label="`${s.name} (${s.code})`" :value="s.code" />
            </el-select>
          </el-form-item>
        </div>
        <div class="two-col">
          <el-form-item label="共用后端接口（每行一个）">
            <el-input v-model="contractForm.shared_apis_text" type="textarea" :rows="3" placeholder="/api/wn/assign&#10;/api/wn/emp/my-numbers" />
          </el-form-item>
          <el-form-item label="关联数据表（每行一个）">
            <el-input v-model="contractForm.shared_tables_text" type="textarea" :rows="3" placeholder="t_wn_assignment&#10;t_wn_number_pool" />
          </el-form-item>
        </div>
        <el-form-item label="联动核对说明">
          <el-input v-model="contractForm.description" type="textarea" :rows="2" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="contractDialog = false">取消</el-button>
        <el-button type="primary" :loading="savingContract" @click="submitContract">保存</el-button>
      </template>
    </el-dialog>

    <!-- 测试账号弹窗 -->
    <el-dialog v-model="accountDialog" :title="editingAccountId ? '编辑测试账号' : '新增测试账号'" width="var(--dialog-form)" destroy-on-close>
      <el-form label-position="top">
        <div class="two-col">
          <el-form-item label="账号标识（留空自动生成，如 admin_a）">
            <el-input v-model="accountForm.alias" placeholder="例如 admin_a / staff_b" />
          </el-form-item>
          <el-form-item label="业务角色">
            <el-input v-model="accountForm.role" placeholder="例如 企业管理员 / 普通员工" />
          </el-form-item>
        </div>

        <el-form-item label="账号用途与登录说明（可选，AI 会按你的描述操作登录和测权限）">
          <el-input v-model="accountForm.description" placeholder="例如：企管端管理员；打开登录页先点测试模式，输入手机号即可登录" />
        </el-form-item>

        <div class="quick-auth-card">
          <div class="quick-auth-head">测试登录信息（系统需要哪项填哪项，其余留空）</div>
          <div class="quick-auth-sub">编辑时留空则保持原已存信息不变；所有内容加密保存，AI 看不到明文。</div>
          <div class="two-col" style="margin-top: 10px">
            <el-form-item label="手机号">
              <el-input
                v-model="accountForm.cred_phone"
                :placeholder="accountForm.existing_masked.phone ? '已配置，留空保持不变' : '例如 13800001111'"
              />
            </el-form-item>
            <el-form-item label="固定验证码">
              <el-input
                v-model="accountForm.cred_sms_code"
                :placeholder="accountForm.existing_masked.sms_code ? '已配置，留空保持不变' : '例如 123456'"
              />
            </el-form-item>
            <el-form-item label="用户名 / 工号">
              <el-input
                v-model="accountForm.cred_username"
                :placeholder="accountForm.existing_masked.username ? '已配置，留空保持不变' : '非手机号登录时填写'"
              />
            </el-form-item>
            <el-form-item label="登录密码">
              <el-input
                v-model="accountForm.cred_password"
                type="password"
                show-password
                :placeholder="accountForm.existing_masked.password ? '已配置，留空保持不变' : '有密码时填写'"
              />
            </el-form-item>
          </div>
          <el-form-item label="直接登录 Token（仅免登录、直接带请求头的接口项目填写）">
            <el-input
              v-model="accountForm.cred_token"
              type="password"
              show-password
              :placeholder="accountForm.existing_masked.token ? '已配置，留空保持不变' : '可选，例如 Bearer eyJhbGci...'"
            />
          </el-form-item>
        </div>

        <el-collapse v-model="accountAdvanced" style="margin-top: 12px">
          <el-collapse-item title="高级选项 · 入口、登录方式与扩展属性" name="adv">
            <div class="two-col">
              <el-form-item label="仅用于某个入口">
                <el-select v-model="accountForm.surface_code" clearable placeholder="全部入口通用" style="width: 100%">
                  <el-option v-for="s in detail?.surfaces || []" :key="s.code" :label="`${s.name} (${s.code})`" :value="s.code" />
                </el-select>
              </el-form-item>
              <el-form-item label="单独指定登录方式">
                <el-switch
                  v-model="accountForm.use_override"
                  active-text="使用单独配置"
                  inactive-text="沿用项目默认"
                />
              </el-form-item>
            </div>
            <AuthStrategyFields v-if="accountForm.use_override" v-model="accountForm.auth_override" compact style="margin-bottom: 12px" />
            <el-form-item label="附加业务属性 JSON（可选，如部门 ID、租户 ID）">
              <el-input v-model="accountForm.attributes_text" type="textarea" :rows="2" class="code-editor-textarea" />
            </el-form-item>
          </el-collapse-item>
        </el-collapse>
      </el-form>
      <template #footer>
        <el-button @click="accountDialog = false">取消</el-button>
        <el-button type="primary" :loading="savingAccount" @click="submitAccount">保存账号</el-button>
      </template>
    </el-dialog>

    <!-- 测试数据库弹窗（直接填地址、端口、库名、用户名、密码） -->
    <el-dialog v-model="dbDialog" :title="editingDbId ? '编辑测试数据库（只读）' : '新增测试数据库（只读）'" width="var(--dialog-form)" destroy-on-close>
      <el-form label-position="top">
        <div class="two-col">
          <el-form-item label="数据库别名" required>
            <el-input v-model="dbForm.name" placeholder="例如 核心业务库 / order_db" />
          </el-form-item>
          <el-form-item label="数据库类型">
            <el-select v-model="dbForm.db_type" style="width: 100%" disabled>
              <el-option label="MySQL" value="mysql" />
            </el-select>
          </el-form-item>
        </div>
        <div class="db-addr-grid">
          <el-form-item label="数据库地址（IP 或域名）" required>
            <el-input v-model="dbForm.host" placeholder="例如 10.20.1.50" />
          </el-form-item>
          <el-form-item label="端口">
            <el-input-number v-model="dbForm.port" :min="1" :max="65535" :controls="false" style="width: 100%" />
          </el-form-item>
          <el-form-item label="数据库名（Schema）">
            <el-input v-model="dbForm.database" placeholder="例如 biz_core" />
          </el-form-item>
        </div>
        <div class="two-col">
          <el-form-item label="用户名（建议使用只读账号）">
            <el-input v-model="dbForm.username" placeholder="例如 ro_tester" />
          </el-form-item>
          <el-form-item :label="editingDbId ? '密码（留空则保留原密码）' : '密码（加密保存）'">
            <el-input v-model="dbForm.password" type="password" show-password placeholder="加密存储，AI 不可见" />
          </el-form-item>
        </div>
        <div class="two-col">
          <el-form-item label="用途说明（可选）">
            <el-input v-model="dbForm.description" placeholder="例如 订单与账务库（仅查不改）" />
          </el-form-item>
          <el-form-item label="单次最大查询行数">
            <el-input-number v-model="dbForm.max_rows" :min="10" :max="2000" style="width: 100%" />
          </el-form-item>
        </div>

        <el-collapse v-model="dbAdvanced">
          <el-collapse-item title="高级选项 · 环境变量与完整连接串" name="adv">
            <el-form-item label="保存数据库连接信息的环境变量名（可选）">
              <el-input v-model="dbForm.dsn_env" placeholder="例如 APP_RO_DSN" />
            </el-form-item>
            <el-form-item label="手写完整连接串 DSN（可选，填地址时无需填写）">
              <el-input v-model="dbForm.dsn" type="password" show-password placeholder="mysql+pymysql://ro_user:pass@host:3306/db" />
            </el-form-item>
          </el-collapse-item>
        </el-collapse>
      </el-form>
      <template #footer>
        <el-button @click="dbDialog = false">取消</el-button>
        <el-button type="primary" :loading="savingDb" @click="submitDatabase">保存数据库</el-button>
      </template>
    </el-dialog>

    <!-- 版本目录弹窗 -->
    <el-dialog v-model="verDialog" :title="editingVersion ? '编辑版本' : '新建版本'" width="var(--dialog-compact)" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="版本名称" required>
          <el-input v-model="verForm.name" placeholder="例如 S.2.40.1 或 20261216迭代" />
        </el-form-item>
        <el-form-item label="状态">
          <el-select v-model="verForm.status" style="width: 100%">
            <el-option label="进行中" value="active" />
            <el-option label="已发布" value="released" />
            <el-option label="已归档" value="archived" />
          </el-select>
        </el-form-item>
        <el-form-item label="版本说明">
          <el-input v-model="verForm.description" type="textarea" :rows="3" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="verDialog = false">取消</el-button>
        <el-button type="primary" :loading="savingVer" @click="submitVersion">保存版本</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.projects-layout {
  display: grid;
  grid-template-columns: clamp(244px,22%,316px) minmax(0, 1fr);
  align-items: start;
}

.materials-header { padding: 0 0 14px; }
.materials-body { padding-top: 16px; }
.dirty-count { font-size: 12px; background: var(--danger-soft); color: var(--danger); border-radius: 6px; padding: 1px 5px; }
.project-editor-pane { min-width: 0; }
.context-status-panel { overflow-wrap: anywhere; }
.project-right-col {
  border-left: 1px solid var(--border-subtle);
  display: flex;
  flex-direction: column;
  gap: 16px;
  min-width: 0;
}

.ctx-sub-time {
  margin-top: 2px;
  font-size: 12px;
  color: var(--text-muted);
}

.ctx-kpi-grid {
  display: grid;
  grid-template-columns: repeat(4,minmax(0,1fr));
  gap: 10px;
  margin-bottom: 14px;
}

@media (max-width: 959px) {
  .ctx-kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
.ctx-kpi-box {
  padding: 12px;
  border-radius: var(--radius-md);
  background: var(--bg-subtle);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.ctx-kpi-label {
  font-size: 12px;
  color: var(--text-muted);
}

.ctx-kpi-val {
  font-size: 18px;
  font-weight: 600;
  color: var(--text-strong);
  line-height: 1.3;
}

.ctx-sources {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 12px;
  font-size: 14px;
}

.ctx-kpi-meta {
  font-size: 12px;
  color: var(--text-subtle);
  overflow-wrap: anywhere;
}

.ctx-section {
  margin-top: 14px;
}

.ctx-section-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
  margin-bottom: 8px;
}

.ctx-asset-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.ctx-asset-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--bg-surface);
  font-size: 12px;
}

.ctx-asset-k {
  color: var(--text-muted);
}

.ctx-asset-v {
  color: var(--text-strong);
  font-weight: 600;
}

.ctx-path { overflow: hidden; white-space: nowrap; text-overflow: ellipsis; text-align: left; }
.ctx-inline-meta {
  margin-left: 6px;
  font-size: 12px;
  color: var(--text-muted);
}

.ctx-empty-hint {
  font-size: 12px;
  color: var(--text-muted);
  padding: 8px 0;
}

@media (max-width: 959px) {
  .projects-layout {
    grid-template-columns: minmax(0, 1fr);
  }
}

.project-list-pane { overflow: hidden; display: flex; flex-direction: column; }
.project-list-pane .panel-header { border-bottom: none; padding-bottom: 4px; }
.project-items { padding: 12px; display: grid; gap: 6px; max-height: calc(100dvh - 245px); overflow-y: auto; }
.project-item, .project-heading { display: flex; align-items: center; gap: 12px; min-width: 0; }
.project-item {
  text-align: left;
  padding: 15px 12px;
  border-radius: 14px;
  border: none;
  background: var(--bg-surface);
  cursor: pointer;
}
.project-item:hover { background: var(--bg-hover); }
.project-item.active { background: var(--primary-soft); }
.project-item.active .icon-tile, .project-head .icon-tile { background: var(--bg-active); }
.project-info { min-width: 0; }
.project-item-name, .project-item-meta { display: block; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.project-item-name { font-weight: 650; font-size: 16px; color: var(--text-strong); }
.selected { margin-left: auto; flex-shrink: 0; color: var(--success); }
.project-right-col:only-child { grid-column: 1 / -1; border: 0; }
.project-right-col:only-child .project-editor-pane { width: 100%; max-width: 1280px; margin-inline: auto; }
.project-head { margin: 0; border: 0; padding-block: 8px; }
.project-head .icon-tile { width: 32px; height: 32px; border-radius: 6px; }
.project-head .icon-tile svg { width: 18px; }
.project-heading { flex: 1 1 218px; }
.project-nav { display: flex; align-items: center; gap: clamp(6px, 1vw, 16px); flex-wrap: wrap; border-bottom: 1px solid var(--border); margin-bottom: 20px; }
.project-nav button { display: inline-flex; align-items: center; gap: 4px; background: none; color: var(--text); border: 0; border-bottom: 2px solid transparent; padding: 11px 6px; font-size: 14px; line-height: 20px; white-space: nowrap; cursor: pointer; }
.project-nav button:hover { color: var(--primary-hover); }
.project-nav button[aria-pressed="true"] { border-color: var(--primary); font-weight: 650; color: var(--primary); }
.project-tabs > :deep(.el-tabs__header) { display: none; }
.advanced { margin-block: 0 16px; }
.advanced summary { color: var(--primary); cursor: pointer; margin-bottom: 12px; }
@media (min-width: 960px) {
  .project-list-pane { min-height: calc(100dvh - 193px); position: sticky; top: 68px; }
}
@media (max-width: 959px) {
  .project-right-col { border-left: 0; border-top: 1px solid var(--border-subtle); }
  .project-items { grid-auto-flow: column; grid-auto-columns: min(80%,280px); overflow-x: auto; }
  .project-nav { gap: 4px 12px; }
  .project-nav button { padding: 9px 2px; }
}

.code-badge {
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--bg-subtle);
  color: var(--text-strong);
  font-weight: 600;
  flex-shrink: 0;
}

.project-item-meta { margin-top: 5px; font-size: 13px; color: var(--text-muted); }

.editor-tabs-wrap {
  padding: 8px var(--gutter) var(--gutter);
}

.login-settings { margin: 4px 0 16px; }
.login-settings h3 { margin: 0 0 10px; font-size: 14px; font-weight: 600; }
.basic-actions { display: flex; justify-content: flex-end; gap: 8px; padding-top: 16px; border-top: 1px solid var(--border-subtle); }
.basic-actions .el-button { margin: 0; }
@media (max-width: 620px) {
  .project-nav { flex-wrap: nowrap; gap: 12px; margin-bottom: 14px; }
  .project-nav button { font-size: 13px; padding-inline: 0; }
  .project-nav .el-dropdown { min-width: 0; margin-left: auto; }
  .project-nav .el-dropdown button { min-width: 0; }
  .project-nav .el-dropdown button span { text-overflow: ellipsis; overflow: hidden; }
  .project-nav .el-dropdown svg { flex: none; }
  .materials-header .filter-group { gap: 6px; }
  .materials-header .el-button { padding-inline: 8px; font-size: 13px; }
}

.test-options {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 300px), 1fr));
  gap: 12px 14px;
  margin-bottom: 18px;
}

.test-option {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  font-size: 14px;
  line-height: 32px;
}

.test-option p {
  margin: 0;
  color: var(--text-muted);
  font-size: 12px;
  line-height: 1.6;
}

.host-help {
  display: inline-flex;
  vertical-align: middle;
  padding: 0 3px;
  border: 0;
  background: transparent;
  color: var(--text-muted);
  font-size: 14px;
  cursor: help;
}

.host-help:hover,
.host-help:focus-visible {
  color: var(--el-color-primary);
}

.host-help-text {
  max-width: min(320px, 80vw);
  line-height: 1.6;
}


.tab-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}

.tab-hint {
  font-size: 12px;
  color: var(--text-muted);
}

.flow-chain {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.tag-cloud {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.quick-auth-card {
  padding: 12px 14px 2px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-subtle);
}

.quick-auth-head {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
}

.quick-auth-sub {
  margin-top: 2px;
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.5;
}

.quick-list-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 10px;
}

.quick-row-box {
  padding: 8px 10px;
  margin-bottom: 8px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--bg-surface);
}

.quick-row-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 6px;
}
.quick-row-title strong { color: var(--text-strong); font-size: 13px; }
.quick-row-title .el-button { width: 32px; padding: 0; }
.quick-row-box .el-form-item { margin-bottom: 12px; }
.optional-account summary { cursor: pointer; padding-bottom: 10px; }
.db-addr-grid {
  display: grid;
  grid-template-columns: minmax(0,1.6fr) 96px minmax(0,1fr);
  gap: 0 12px;
}
.db-addr-grid .el-input-number { width: 100%; }
@media (max-width: 600px) {
  .db-addr-grid { grid-template-columns: minmax(0,1fr); }
  .quick-list-head { flex-wrap: wrap; gap: 8px; }
  .quick-auth-card { padding: 10px 10px 2px; }
}
.detail-head-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.autopilot-readiness-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
  margin-bottom: 14px;
}

@media (max-width: 680px) {
  .autopilot-readiness-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

.autopilot-ready-box {
  padding: 12px;
  border-radius: var(--radius-md);
  background: var(--bg-subtle);
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.autopilot-ready-k {
  font-size: 12px;
  color: var(--text-muted);
}

.autopilot-ready-v {
  font-size: 16px;
  font-weight: 600;
  color: var(--text-strong);
}

.autopilot-stage-config {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-hover);
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.autopilot-section-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
}

.autopilot-toggle-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 9px 11px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
}

.autopilot-toggle-row--col {
  flex-direction: column;
  align-items: stretch;
  gap: 8px;
}

.autopilot-toggle-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.autopilot-toggle-info {
  min-width: 0;
  flex: 1;
}

.autopilot-toggle-name {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
}

.autopilot-toggle-desc {
  margin-top: 2px;
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.45;
}

.stage-idx-chip {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 22px;
  height: 20px;
  padding: 0 5px;
  border-radius: 999px;
  background: var(--primary-soft);
  border: 1px solid var(--primary-border);
  color: var(--primary);
  font-size: 12px;
  font-weight: 600;
}

.autopilot-dim-group {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 14px;
}

.autopilot-sub-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding-top: 4px;
  border-top: 1px dashed var(--border-subtle);
}

.autopilot-sub-row--wrap {
  justify-content: space-between;
  flex-wrap: wrap;
}

@media (max-width: 385px) {
  :global(.create-project-dialog .el-dialog__footer) {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  :global(.create-project-dialog .el-dialog__footer > .el-button:last-child) {
    grid-column: 1 / -1;
  }
}

.autopilot-inline-ctrl {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

.autopilot-inline-label {
  font-size: 12px;
  color: var(--text-muted);
}

.autopilot-req-picker {
  margin-top: 6px;
  padding-top: 8px;
  border-top: 1px dashed var(--border-subtle);
}

.autopilot-req-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.autopilot-req-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.autopilot-req-actions {
  display: flex;
  align-items: center;
  gap: 4px;
}

.autopilot-req-list {
  margin-top: 8px;
  max-height: 210px;
  overflow-y: auto;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--bg-hover);
  padding: 4px 8px;
}

.autopilot-req-group {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.autopilot-req-item {
  width: 100%;
  height: auto;
  margin-right: 0;
  padding: 4px 2px;
  align-items: center;
}

.autopilot-req-item :deep(.el-checkbox__label) {
  flex: 1;
  min-width: 0;
  padding-left: 8px;
}

.autopilot-req-item-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.autopilot-req-code {
  flex-shrink: 0;
  font-size: 11px;
}

.autopilot-req-title {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12px;
  color: var(--text-strong);
}

.autopilot-req-count {
  flex-shrink: 0;
  font-size: 11px;
  color: var(--text-muted);
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--bg-surface);
  border: 1px solid var(--border-subtle);
}

.autopilot-req-count.has-cases {
  color: var(--primary);
  border-color: var(--primary-border);
  background: var(--primary-soft);
}

.autopilot-req-empty {
  padding: 14px 8px;
  text-align: center;
  font-size: 12px;
  color: var(--text-muted);
}
</style>

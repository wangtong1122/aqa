<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  Check,
  Connection,
  Delete,
  Edit,
  Plus,
  Refresh,
  Right,
} from '@element-plus/icons-vue'
import { projectsApi } from '@/api'
import { useAppStore } from '@/stores/app'
import type {
  AppSurface,
  AuthConfigDto,
  ProjectAccount,
  ProjectDatabase,
  ProjectDetail,
  ProjectRepo,
  ProjectVersion,
  RepoType,
  SurfaceContract,
} from '@/types/api'
import {
  SURFACE_KIND_OPTIONS,
  VERSION_STATUS_MAP,
  authStrategyLabel,
  formatTime,
} from '@/utils/labels'
import AuthStrategyFields from '@/components/AuthStrategyFields.vue'

const store = useAppStore()

const loadingDetail = ref(false)
const selectedProjectId = ref('')
const detail = ref<ProjectDetail | null>(null)
const activeTab = ref('basic')

// ---- 基础信息表单
const savingBasic = ref(false)
const basicForm = reactive({
  name: '',
  description: '',
  data_prefix: '[AQA-TEST]',
  timeout_s: 20,
  auto_confirm_repro_defect: false,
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
  basicForm.allowed_hosts_text = (d.allowed_hosts || []).join(', ')
  basicForm.default_headers_text = JSON.stringify(d.default_headers || {}, null, 2)
  basicForm.default_auth = {
    strategy: d.default_auth?.strategy || 'ai_auto',
    plugin: d.default_auth?.plugin ?? null,
    options: { ...(d.default_auth?.options || {}) },
  }
}

async function loadProjectDetail(pid: string) {
  if (!pid) {
    detail.value = null
    return
  }
  loadingDetail.value = true
  try {
    const res = await projectsApi.get(pid)
    detail.value = res
    syncBasicForm(res)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '加载项目详情失败')
  } finally {
    loadingDetail.value = false
  }
}

watch(
  () => store.activeProjectId,
  (pid) => {
    if (pid && !selectedProjectId.value) {
      selectedProjectId.value = pid
    }
  },
  { immediate: true }
)

watch(
  selectedProjectId,
  (pid) => {
    void loadProjectDetail(pid)
  },
  { immediate: true }
)

function pickProject(pid: string) {
  selectedProjectId.value = pid
  if (store.activeProjectId !== pid) {
    void store.selectProject(pid)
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

  savingBasic.value = true
  try {
    const updated = await projectsApi.update(detail.value.id, {
      name: basicForm.name.trim(),
      description: basicForm.description.trim(),
      data_prefix: basicForm.data_prefix.trim() || '[AQA-TEST]',
      timeout_s: basicForm.timeout_s,
      auto_confirm_repro_defect: basicForm.auto_confirm_repro_defect,
      allowed_hosts: hosts,
      default_headers: parsedHeaders,
      default_auth: basicForm.default_auth,
    })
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
  db_type: 'mysql' | 'postgres'
  host: string
  port: number
  database: string
  username: string
  password: string
}

const createProjDialog = ref(false)
const creatingProj = ref(false)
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

function onQuickDbTypeChange(row: QuickDbDraft) {
  if (row.db_type === 'postgres' && row.port === 3306) row.port = 5432
  if (row.db_type === 'mysql' && row.port === 5432) row.port = 3306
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

async function submitCreateProject() {
  if (!createProjForm.id.trim() || !createProjForm.code.trim() || !createProjForm.name.trim()) {
    ElMessage.warning('请填写项目 ID、编号前缀和项目名称')
    return
  }
  creatingProj.value = true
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
        port: Number(d.port) || (d.db_type === 'postgres' ? 5432 : 3306),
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
    await store.loadProjects()
    await store.selectProject(created.id)
    selectedProjectId.value = created.id
    ElMessage.success(`项目「${created.name}」已创建（默认启用 AI 自动看页面登录）`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '创建项目失败')
  } finally {
    creatingProj.value = false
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
    selectedProjectId.value = store.activeProjectId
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
    ElMessage.warning('请填写契约名称、发起端和接收端')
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
  db_type: 'mysql' as 'mysql' | 'postgres',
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

function onDbTypeChange() {
  if (dbForm.db_type === 'postgres' && dbForm.port === 3306) dbForm.port = 5432
  if (dbForm.db_type === 'mysql' && dbForm.port === 5432) dbForm.port = 3306
}

function openDbModal(row?: ProjectDatabase) {
  editingDbId.value = row?.id || ''
  dbForm.name = row?.name || ''
  dbForm.db_type = row?.db_type || 'mysql'
  dbForm.host = row?.host || ''
  dbForm.port = row?.port || (dbForm.db_type === 'postgres' ? 5432 : 3306)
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
    port: Number(dbForm.port) || (dbForm.db_type === 'postgres' ? 5432 : 3306),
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
const editingVerId = ref('')
const verForm = reactive({
  name: '',
  description: '',
  status: 'active',
})

function openVersionModal(row?: ProjectVersion) {
  editingVerId.value = row?.id || ''
  verForm.name = row?.name || ''
  verForm.description = row?.description || ''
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
    if (editingVerId.value) {
      await projectsApi.updateVersion(detail.value.id, editingVerId.value, {
        name: verForm.name.trim(),
        description: verForm.description.trim(),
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
    ElMessage.success(row.status === 'archived' ? `已重新启用版本 ${row.name}` : `已归档版本 ${row.name}`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '更新版本状态失败')
  }
}

async function removeVersion(row: ProjectVersion) {
  if (!detail.value) return
  try {
    await ElMessageBox.confirm(`确认删除版本「${row.name}」及其关联的需求、用例和缺陷数据？`, '删除确认', { type: 'warning' })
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
</script>

<template>
  <div class="page-wrap">
    <div class="page-head">
      <div>
        <h1 class="page-title">项目管理与系统配置</h1>
        <p class="page-desc">
          管理测试项目的基本信息、登录方式、各端地址与代码仓库、跨端联动关系、测试账号、测试数据库与迭代版本。
        </p>
      </div>
      <div class="page-actions">
        <el-button :icon="Refresh" @click="store.loadProjects()">刷新列表</el-button>
        <el-button type="primary" :icon="Plus" @click="openCreateProject">新建项目</el-button>
      </div>
    </div>

    <div class="projects-layout">
      <!-- 左侧项目列表 -->
      <aside class="panel project-list-pane">
        <div class="panel-header">
          <h2 class="panel-title">项目清单 ({{ store.projects.length }})</h2>
        </div>
        <div class="project-items">
          <button
            v-for="p in store.projects"
            :key="p.id"
            type="button"
            class="project-item"
            :class="{ active: p.id === selectedProjectId }"
            @click="pickProject(p.id)"
          >
            <div class="project-item-top">
              <span class="project-item-name">{{ p.name }}</span>
              <span class="code-badge mono">{{ p.code }}</span>
            </div>
            <div class="project-item-meta">
              <span>{{ authStrategyLabel(p.default_auth?.strategy) }}</span>
              <span class="num">{{ p.repo_count ?? 0 }} 仓 · {{ p.database_count ?? 0 }} 库 · {{ p.account_count }} 账号</span>
            </div>
          </button>
          <el-empty v-if="!store.projects.length" description="暂无项目，点击右上角新建" :image-size="60" />
        </div>
      </aside>

      <!-- 右侧项目配置详情 -->
      <section v-loading="loadingDetail" class="panel project-editor-pane">
        <template v-if="detail">
          <div class="panel-header">
            <div>
              <h2 class="panel-title">
                {{ detail.name }}
                <span class="code-badge mono">{{ detail.code }}</span>
                <span class="mono" style="font-size: 12px; color: var(--text-muted)">ID: {{ detail.id }}</span>
              </h2>
            </div>
            <el-button type="danger" plain size="small" :icon="Delete" @click="handleDeleteProject(detail.id, detail.name)">
              删除项目
            </el-button>
          </div>

          <div class="editor-tabs-wrap">
            <el-tabs v-model="activeTab">
              <!-- Tab 1: 基本信息与登录方式 -->
              <el-tab-pane label="基本信息与登录方式" name="basic">
                <el-form label-position="top" class="tab-form">
                  <div class="two-col">
                    <el-form-item label="项目名称" required>
                      <el-input v-model="basicForm.name" />
                    </el-form-item>
                    <el-form-item label="测试数据统一前缀（防脏数据）">
                      <el-input v-model="basicForm.data_prefix" placeholder="[AQA-TEST]" />
                    </el-form-item>
                  </div>

                  <el-form-item label="项目描述">
                    <el-input v-model="basicForm.description" type="textarea" :rows="2" />
                  </el-form-item>

                  <div class="two-col">
                    <el-form-item label="允许访问域名白名单（逗号或换行分隔）">
                      <el-input v-model="basicForm.allowed_hosts_text" placeholder="127.0.0.1, localhost, test.internal" />
                    </el-form-item>
                    <el-form-item label="请求超时 (秒) & 缺陷确认策略">
                      <div style="display: flex; align-items: center; gap: 16px; width: 100%">
                        <el-input-number v-model="basicForm.timeout_s" :min="5" :max="120" style="width: 130px" />
                        <el-switch
                          v-model="basicForm.auto_confirm_repro_defect"
                          active-text="复现 2 次自动转未修复"
                          inactive-text="先入待确认队列"
                        />
                      </div>
                    </el-form-item>
                  </div>

                  <el-form-item label="登录方式（默认由 AI 自动看页面登录，无需填接口和密钥）">
                    <AuthStrategyFields v-model="basicForm.default_auth" />
                  </el-form-item>

                  <el-form-item label="默认公共请求头（JSON 格式，可选）">
                    <el-input
                      v-model="basicForm.default_headers_text"
                      type="textarea"
                      :rows="3"
                      class="code-editor-textarea"
                      placeholder='{"x-web-platform": "pc-emp"}'
                    />
                  </el-form-item>

                  <div style="display: flex; justify-content: flex-end">
                    <el-button type="primary" :icon="Check" :loading="savingBasic" @click="saveBasicInfo">
                      保存基本信息与登录方式
                    </el-button>
                  </div>
                </el-form>
              </el-tab-pane>

              <!-- Tab 2: 系统入口 -->
              <el-tab-pane :label="`系统入口 (${detail.surfaces.length})`" name="surfaces">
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
              <el-tab-pane :label="`代码库 (${detail.repos?.length || 0})`" name="repos">
                <div class="tab-toolbar">
                  <span class="tab-hint">一个项目可配置多个代码仓库（前端仓、多个后端微服务仓、文档仓），AI 扫描提炼规则与改动回归圈选会自动覆盖全部仓库。</span>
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
              <el-tab-pane :label="`跨端联动关系 (${detail.contracts.length})`" name="contracts">
                <div class="tab-toolbar">
                  <span class="tab-hint">配置不同端之间的业务联动（如：企管端下发任务 → 员工端接收处理），让 AI 更好测试跨端流程。</span>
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
              <el-tab-pane :label="`测试账号 (${detail.accounts.length})`" name="accounts">
                <div class="tab-toolbar">
                  <span class="tab-hint">配置多个不同角色的测试账号（如管理员、员工、普通用户），密码全部加密保存，AI 永远看不到明文。</span>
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
                  <el-table-column label="已存登录信息（已脱敏）" min-width="150">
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
              <el-tab-pane :label="`测试数据库（只读） (${detail.databases.length})`" name="databases">
                <div class="tab-toolbar">
                  <span class="tab-hint">支持配置多个业务数据库，直接填地址、端口、库名与用户名密码即可（密码加密存库，平台强制只允许 SELECT 查询）。</span>
                  <el-button type="primary" size="small" :icon="Plus" @click="openDbModal()">新增测试数据库</el-button>
                </div>
                <el-table :data="detail.databases" border stripe>
                  <el-table-column prop="name" label="数据库名称" width="140">
                    <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.name }}</span></template>
                  </el-table-column>
                  <el-table-column label="类型" width="105" align="center">
                    <template #default="{ row }">
                      <span class="status-pill pill-primary">{{ row.db_type === 'postgres' ? 'PostgreSQL' : 'MySQL' }}</span>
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
              <el-tab-pane :label="`版本目录 (${detail.versions.length})`" name="versions">
                <div class="tab-toolbar">
                  <span class="tab-hint">增删改版本后自动同步至顶部全局版本切换器，全平台需求/用例/回归/缺陷/报告均按版本隔离。</span>
                  <el-button type="primary" size="small" :icon="Plus" @click="openVersionModal()">新建版本</el-button>
                </div>
                <el-table :data="detail.versions" border stripe>
                  <el-table-column prop="name" label="版本名称" width="150">
                    <template #default="{ row }">
                      <span class="mono" style="font-weight: 600">{{ row.name }}</span>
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
                  <el-table-column prop="description" label="版本说明" min-width="220" />
                  <el-table-column label="创建时间" width="150">
                    <template #default="{ row }"><span class="num">{{ formatTime(row.created_at) }}</span></template>
                  </el-table-column>
                  <el-table-column label="操作" width="210" align="right">
                    <template #default="{ row }">
                      <el-button text type="primary" size="small" @click="openVersionModal(row)">编辑</el-button>
                      <el-button text type="warning" size="small" @click="archiveVersion(row)">
                        {{ row.status === 'archived' ? '恢复' : '归档' }}
                      </el-button>
                      <el-button text type="danger" size="small" @click="removeVersion(row)">删除</el-button>
                    </template>
                  </el-table-column>
                </el-table>
              </el-tab-pane>
            </el-tabs>
          </div>
        </template>
        <el-empty v-else description="请在左侧选择一个项目进行配置" />
      </section>
    </div>

    <!-- 新建项目弹窗（极简：支持一次添加多个代码库、多个数据库和默认测试账号） -->
    <el-dialog v-model="createProjDialog" title="新建测试项目" width="720px" destroy-on-close>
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
              <div class="quick-auth-head">代码库（可添加多个，如前端仓 + 多个后端微服务仓）</div>
              <div class="quick-auth-sub">供 AI 读取代码提炼业务规则与按改动圈选回归，创建后随时可继续增删。</div>
            </div>
            <el-button size="small" plain type="primary" :icon="Plus" @click="addQuickRepo">添加代码库</el-button>
          </div>
          <div v-for="(repo, idx) in createProjForm.repos" :key="idx" class="quick-row-box">
            <div class="quick-row-top">
              <el-input v-model="repo.name" size="small" placeholder="代码库名称（如 order-service）" />
              <el-select v-model="repo.repo_type" size="small" style="width: 130px">
                <el-option v-for="t in REPO_TYPE_OPTIONS" :key="t.value" :label="t.label" :value="t.value" />
              </el-select>
              <el-button text type="danger" size="small" :icon="Delete" @click="removeQuickRepo(idx)" />
            </div>
            <div class="two-col" style="margin-top: 6px; gap: 8px">
              <el-input v-model="repo.local_path" size="small" placeholder="本地代码路径，如 /Users/xxx/work/order-service" />
              <el-input v-model="repo.git_url" size="small" placeholder="Git 仓库地址（可选）" />
            </div>
          </div>
        </div>

        <!-- 多测试数据库动态列表 -->
        <div class="quick-auth-card" style="margin-bottom: 12px">
          <div class="quick-list-head">
            <div>
              <div class="quick-auth-head">测试数据库（可选，支持多个只读库，直接填地址和用户名密码）</div>
              <div class="quick-auth-sub">密码全程加密保存，平台强制只允许 SELECT 查询。</div>
            </div>
            <el-button size="small" plain type="primary" :icon="Plus" @click="addQuickDb">添加测试数据库</el-button>
          </div>
          <div v-for="(dbItem, idx) in createProjForm.databases" :key="idx" class="quick-row-box">
            <div class="quick-db-row1">
              <el-input v-model="dbItem.name" size="small" placeholder="别名（如 核心库）" />
              <el-select v-model="dbItem.db_type" size="small" @change="onQuickDbTypeChange(dbItem)">
                <el-option label="MySQL" value="mysql" />
                <el-option label="PostgreSQL" value="postgres" />
              </el-select>
              <el-input v-model="dbItem.host" size="small" placeholder="数据库地址（IP 或域名）" />
              <el-input-number v-model="dbItem.port" size="small" :min="1" :max="65535" :controls="false" placeholder="端口" />
              <el-button text type="danger" size="small" :icon="Delete" @click="removeQuickDb(idx)" />
            </div>
            <div class="quick-db-row2">
              <el-input v-model="dbItem.database" size="small" placeholder="库名（如 biz_core）" />
              <el-input v-model="dbItem.username" size="small" placeholder="用户名（建议只读账号）" />
              <el-input v-model="dbItem.password" size="small" type="password" show-password placeholder="密码（加密保存）" />
            </div>
          </div>
        </div>

        <div class="quick-auth-card">
          <div class="quick-auth-head">测试账号与登录说明（可选，创建后随时可加多个账号）</div>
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
        </div>

        <el-collapse v-model="createProjAdvanced" style="margin-top: 12px">
          <el-collapse-item title="高级选项：测试数据前缀 / 手动配置固定登录接口（一般无需展开）" name="adv">
            <el-form-item label="测试数据统一前缀">
              <el-input v-model="createProjForm.data_prefix" placeholder="[AQA-TEST]" />
            </el-form-item>
            <AuthStrategyFields v-model="createProjForm.default_auth" compact />
          </el-collapse-item>
        </el-collapse>
      </el-form>
      <template #footer>
        <el-button @click="createProjDialog = false">取消</el-button>
        <el-button type="primary" :loading="creatingProj" @click="submitCreateProject">创建项目</el-button>
      </template>
    </el-dialog>

    <!-- 多代码库弹窗 -->
    <el-dialog v-model="repoDialog" :title="editingRepoId ? '编辑代码库' : '新增代码库'" width="580px" destroy-on-close>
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
        <el-form-item label="本地代码路径（供 AI 扫描提炼规则与改动回归圈选）">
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
    <el-dialog v-model="surfaceDialog" :title="editingSurfaceId ? '编辑系统入口与代码库' : '新增系统入口与代码库'" width="600px" destroy-on-close>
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
        <el-form-item label="服务器本地代码路径（供 AI 扫描提炼规则与改动圈选）">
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
    <el-dialog v-model="contractDialog" :title="editingContractId ? '编辑跨端联动关系' : '新增跨端联动关系'" width="580px" destroy-on-close>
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
    <el-dialog v-model="accountDialog" :title="editingAccountId ? '编辑测试账号' : '新增测试账号'" width="620px" destroy-on-close>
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
          <el-collapse-item title="高级选项：限定入口 / 单独覆盖登录方式 / 扩展业务属性（一般无需填写）" name="adv">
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
    <el-dialog v-model="dbDialog" :title="editingDbId ? '编辑测试数据库（只读）' : '新增测试数据库（只读）'" width="580px" destroy-on-close>
      <el-form label-position="top">
        <div class="two-col">
          <el-form-item label="数据库别名" required>
            <el-input v-model="dbForm.name" placeholder="例如 核心业务库 / order_db" />
          </el-form-item>
          <el-form-item label="数据库类型">
            <el-select v-model="dbForm.db_type" style="width: 100%" @change="onDbTypeChange">
              <el-option label="MySQL" value="mysql" />
              <el-option label="PostgreSQL" value="postgres" />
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
          <el-collapse-item title="高级选项：使用环境变量或手写完整连接串（一般无需展开）" name="adv">
            <el-form-item label="环境变量名（可选，适合 K8s Secret 注入）">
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
    <el-dialog v-model="verDialog" :title="editingVerId ? '编辑版本' : '新建版本'" width="460px" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="版本名称" required>
          <el-input v-model="verForm.name" placeholder="例如 v1.2.0" />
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
  grid-template-columns: 280px minmax(0, 1fr);
  gap: 16px;
  align-items: start;
}

@media (max-width: 1040px) {
  .projects-layout {
    grid-template-columns: 1fr;
  }
}

.project-list-pane {
  overflow: hidden;
}

.project-items {
  padding: 10px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: calc(100vh - 210px);
  overflow-y: auto;
}

.project-item {
  width: 100%;
  text-align: left;
  padding: 11px 12px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  cursor: pointer;
  transition: border-color 0.14s, background-color 0.14s;
}

.project-item:hover {
  border-color: var(--primary-border);
  background: var(--bg-hover);
}

.project-item.active {
  border-color: var(--primary);
  background: var(--primary-soft);
}

.project-item-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.project-item-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.code-badge {
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--bg-subtle);
  color: var(--text-strong);
  font-weight: 600;
  flex-shrink: 0;
}

.project-item-meta {
  margin-top: 6px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
  color: var(--text-muted);
}

.editor-tabs-wrap {
  padding: 8px 18px 18px;
}

.tab-form {
  max-width: 920px;
}

.two-col {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0 14px;
}

@media (max-width: 760px) {
  .two-col {
    grid-template-columns: 1fr;
  }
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
  background: #fafbfd;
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

.quick-row-top {
  display: grid;
  grid-template-columns: 1fr 130px auto;
  gap: 8px;
  align-items: center;
}

.quick-db-row1 {
  display: grid;
  grid-template-columns: 1.1fr 115px 1.5fr 80px auto;
  gap: 8px;
  align-items: center;
}

.quick-db-row2 {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
  margin-top: 6px;
}

.db-addr-grid {
  display: grid;
  grid-template-columns: 1.8fr 100px 1.2fr;
  gap: 0 12px;
}

@media (max-width: 760px) {
  .quick-row-top,
  .quick-db-row1,
  .quick-db-row2,
  .db-addr-grid {
    grid-template-columns: 1fr;
  }
}
</style>

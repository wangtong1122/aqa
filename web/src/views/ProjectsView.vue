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
  ProjectVersion,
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
  default_auth: { strategy: 'phone_sms', options: {} } as AuthConfigDto,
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
    strategy: d.default_auth?.strategy || 'phone_sms',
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

// ---- 新建项目弹窗
const createProjDialog = ref(false)
const creatingProj = ref(false)
const createProjForm = reactive({
  id: '',
  code: '',
  name: '',
  description: '',
  data_prefix: '[AQA-TEST]',
  default_auth: { strategy: 'phone_sms', options: { login_path: '/api/auth/sms-login', fixed_sms_code: '123456' } } as AuthConfigDto,
})

function openCreateProject() {
  createProjForm.id = ''
  createProjForm.code = ''
  createProjForm.name = ''
  createProjForm.description = ''
  createProjForm.data_prefix = '[AQA-TEST]'
  createProjForm.default_auth = {
    strategy: 'phone_sms',
    plugin: null,
    options: { login_path: '/api/auth/sms-login', fixed_sms_code: '123456', encrypt_mode: 'none', token_jsonpath: '$.data.token' },
  }
  createProjDialog.value = true
}

async function submitCreateProject() {
  if (!createProjForm.id.trim() || !createProjForm.code.trim() || !createProjForm.name.trim()) {
    ElMessage.warning('请填写项目 ID、大写编码和项目名称')
    return
  }
  creatingProj.value = true
  try {
    const created = await projectsApi.create({
      id: createProjForm.id.trim(),
      code: createProjForm.code.trim().toUpperCase(),
      name: createProjForm.name.trim(),
      description: createProjForm.description.trim(),
      data_prefix: createProjForm.data_prefix.trim() || '[AQA-TEST]',
      default_auth: createProjForm.default_auth,
    })
    createProjDialog.value = false
    await store.loadProjects()
    await store.selectProject(created.id)
    selectedProjectId.value = created.id
    ElMessage.success(`项目「${created.name}」已创建（并自动初始化 v1.0.0 版本）`)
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
    ElMessage.success('端间交互契约已保存')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存端间契约失败')
  } finally {
    savingContract.value = false
  }
}

async function removeContract(row: SurfaceContract) {
  if (!detail.value) return
  try {
    await ElMessageBox.confirm(`确认删除端间契约「${row.name}」？`, '删除确认', { type: 'warning' })
    await projectsApi.deleteContract(detail.value.id, row.id)
    await loadProjectDetail(detail.value.id)
    ElMessage.success('已删除端间契约')
  } catch (err) {
    if (err !== 'cancel') ElMessage.error(err instanceof Error ? err.message : '删除失败')
  }
}

// ---- 多登录账号（账号 A/B/C）CRUD
const accountDialog = ref(false)
const savingAccount = ref(false)
const editingAccountId = ref('')
const accountForm = reactive({
  alias: '',
  role: 'USER',
  surface_code: '',
  description: '',
  use_override: false,
  auth_override: { strategy: 'static_token', options: { header_name: 'Authorization', scheme: 'Bearer ' } } as AuthConfigDto,
  attributes_text: '{}',
  cred_phone: '',
  cred_sms_code: '',
  cred_token: '',
  cred_password: '',
  existing_masked: {} as Record<string, string>,
})

function openAccountModal(row?: ProjectAccount) {
  editingAccountId.value = row?.id || ''
  accountForm.alias = row?.alias || ''
  accountForm.role = row?.role || 'USER'
  accountForm.surface_code = row?.surface_code || detail.value?.surfaces[0]?.code || ''
  accountForm.description = row?.description || ''
  accountForm.use_override = Boolean(row?.auth_override)
  accountForm.auth_override = row?.auth_override
    ? {
        strategy: row.auth_override.strategy || 'static_token',
        plugin: row.auth_override.plugin ?? null,
        options: { ...(row.auth_override.options || {}) },
      }
    : { strategy: 'static_token', plugin: null, options: { header_name: 'Authorization', scheme: 'Bearer ' } }
  accountForm.attributes_text = JSON.stringify(row?.attributes || {}, null, 2)
  accountForm.existing_masked = { ...(row?.credentials_masked || {}) }
  accountForm.cred_phone = ''
  accountForm.cred_sms_code = ''
  accountForm.cred_token = ''
  accountForm.cred_password = ''
  accountDialog.value = true
}

async function submitAccount() {
  if (!detail.value || !accountForm.alias.trim()) {
    ElMessage.warning('请填写账号别名（字母开头，例如 account_a）')
    return
  }
  let attrs: Record<string, unknown> = {}
  try {
    attrs = accountForm.attributes_text.trim() ? (JSON.parse(accountForm.attributes_text) as Record<string, unknown>) : {}
  } catch {
    ElMessage.error('业务属性 (attributes) 必须是合法 JSON')
    return
  }
  const credentials: Record<string, string> = {}
  if (accountForm.cred_phone.trim()) credentials.phone = accountForm.cred_phone.trim()
  if (accountForm.cred_sms_code.trim()) credentials.sms_code = accountForm.cred_sms_code.trim()
  if (accountForm.cred_token.trim()) credentials.token = accountForm.cred_token.trim()
  if (accountForm.cred_password.trim()) credentials.password = accountForm.cred_password.trim()

  savingAccount.value = true
  try {
    const payload = {
      alias: accountForm.alias.trim(),
      role: accountForm.role.trim() || 'USER',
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

// ---- 只读数据库 CRUD + 测试连接
const dbDialog = ref(false)
const savingDb = ref(false)
const testingDbId = ref('')
const dbTestResult = ref<Record<string, { ok: boolean; msg: string }>>({})
const dbForm = reactive({
  name: '',
  dsn: '',
  dsn_env: '',
  description: '',
  max_rows: 200,
})

function openDbModal() {
  dbForm.name = ''
  dbForm.dsn = ''
  dbForm.dsn_env = ''
  dbForm.description = ''
  dbForm.max_rows = 200
  dbDialog.value = true
}

async function submitDatabase() {
  if (!detail.value || !dbForm.name.trim()) {
    ElMessage.warning('请填写数据库标识名称')
    return
  }
  savingDb.value = true
  try {
    await projectsApi.createDatabase(detail.value.id, { ...dbForm, name: dbForm.name.trim() })
    dbDialog.value = false
    await loadProjectDetail(detail.value.id)
    ElMessage.success('只读数据库已添加')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '添加数据库失败')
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
        <h1 class="page-title">项目管理与多端配置</h1>
        <p class="page-desc">
          维护项目基础属性、4 种内置认证策略、多端多代码仓库、端间交互契约、多账号密文凭证、只读库及版本目录。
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
              <span class="num">{{ p.surface_count }} 端 · {{ p.account_count }} 账号 · {{ p.version_count }} 版本</span>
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
              <!-- Tab 1: 基础信息与默认认证 -->
              <el-tab-pane label="基础信息与默认认证" name="basic">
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

                  <el-form-item label="项目默认认证策略（4 种内置策略，账号级可独立覆盖）">
                    <AuthStrategyFields v-model="basicForm.default_auth" />
                  </el-form-item>

                  <el-form-item label="默认公共请求头 (JSON)">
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
                      保存基础信息与认证策略
                    </el-button>
                  </div>
                </el-form>
              </el-tab-pane>

              <!-- Tab 2: 多端与代码仓库 -->
              <el-tab-pane :label="`多端与代码仓库 (${detail.surfaces.length})`" name="surfaces">
                <div class="tab-toolbar">
                  <span class="tab-hint">配置 PC Web、H5、API、小程序等独立端及各自对应的 Git 代码仓库与文档目录。</span>
                  <el-button type="primary" size="small" :icon="Plus" @click="openSurfaceModal()">新增端与仓库</el-button>
                </div>
                <el-table :data="detail.surfaces" border stripe>
                  <el-table-column prop="code" label="端标识" width="110">
                    <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.code }}</span></template>
                  </el-table-column>
                  <el-table-column prop="name" label="端名称" min-width="130" />
                  <el-table-column prop="kind" label="形态" width="90" align="center">
                    <template #default="{ row }">
                      <span class="status-pill pill-primary">{{ row.kind.toUpperCase() }}</span>
                    </template>
                  </el-table-column>
                  <el-table-column prop="base_url" label="访问地址 (Base URL)" min-width="180" show-overflow-tooltip>
                    <template #default="{ row }"><span class="mono">{{ row.base_url || '-' }}</span></template>
                  </el-table-column>
                  <el-table-column label="关联代码仓库" min-width="200" show-overflow-tooltip>
                    <template #default="{ row }">
                      <div>{{ row.repo_name || '-' }}</div>
                      <div class="mono" style="color: var(--text-muted)">{{ row.repo_path || row.repo_git_url || '未绑定路径' }}</div>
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

              <!-- Tab 3: 端间交互契约 -->
              <el-tab-pane :label="`端间交互契约 (${detail.contracts.length})`" name="contracts">
                <div class="tab-toolbar">
                  <span class="tab-hint">定义跨端业务协同关系（例如企管端下发配置 → 员工端接收生效），供 W1 生成集成用例与 W3 定位跨端缺陷。</span>
                  <el-button type="primary" size="small" :icon="Plus" @click="openContractModal()">新增端间契约</el-button>
                </div>
                <el-table :data="detail.contracts" border stripe>
                  <el-table-column prop="name" label="协同场景名称" min-width="180" />
                  <el-table-column label="跨端流向" min-width="210">
                    <template #default="{ row }">
                      <div class="flow-chain">
                        <span class="status-pill pill-primary">{{ surfaceNameMap[row.source_surface] || row.source_surface }}</span>
                        <el-icon style="color: var(--text-muted)"><Right /></el-icon>
                        <span class="status-pill pill-success">{{ surfaceNameMap[row.target_surface] || row.target_surface }}</span>
                      </div>
                    </template>
                  </el-table-column>
                  <el-table-column label="共享接口 / 核心库表" min-width="220">
                    <template #default="{ row }">
                      <div class="tag-cloud">
                        <el-tag v-for="api in row.shared_apis" :key="api" size="small" effect="plain" class="mono">{{ api }}</el-tag>
                        <el-tag v-for="tbl in row.shared_tables" :key="tbl" size="small" type="info" effect="plain" class="mono">{{ tbl }}</el-tag>
                      </div>
                    </template>
                  </el-table-column>
                  <el-table-column prop="description" label="契约说明" min-width="180" show-overflow-tooltip />
                  <el-table-column label="操作" width="130" align="right">
                    <template #default="{ row }">
                      <el-button text type="primary" size="small" :icon="Edit" @click="openContractModal(row)">编辑</el-button>
                      <el-button text type="danger" size="small" :icon="Delete" @click="removeContract(row)">删除</el-button>
                    </template>
                  </el-table-column>
                </el-table>
              </el-tab-pane>

              <!-- Tab 4: 多登录账号 -->
              <el-tab-pane :label="`多登录账号 (${detail.accounts.length})`" name="accounts">
                <div class="tab-toolbar">
                  <span class="tab-hint">支持任意数量多角色账号（A/B/C），凭证 AES-GCM 密文托管；单个账号可独立覆盖项目默认认证策略。</span>
                  <el-button type="primary" size="small" :icon="Plus" @click="openAccountModal()">新增测试账号</el-button>
                </div>
                <el-table :data="detail.accounts" border stripe>
                  <el-table-column prop="alias" label="账号别名" width="140">
                    <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.alias }}</span></template>
                  </el-table-column>
                  <el-table-column prop="role" label="角色" width="120" />
                  <el-table-column prop="surface_code" label="适用端" width="100">
                    <template #default="{ row }"><span class="mono">{{ row.surface_code || '全部' }}</span></template>
                  </el-table-column>
                  <el-table-column label="认证策略" width="140">
                    <template #default="{ row }">
                      <span v-if="row.auth_override" class="status-pill pill-warning">
                        覆盖：{{ authStrategyLabel(row.auth_override.strategy) }}
                      </span>
                      <span v-else class="status-pill pill-muted">继承项目默认</span>
                    </template>
                  </el-table-column>
                  <el-table-column label="脱敏凭证" min-width="150">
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

              <!-- Tab 5: 只读数据库 -->
              <el-tab-pane :label="`只读数据库 (${detail.databases.length})`" name="databases">
                <div class="tab-toolbar">
                  <span class="tab-hint">仅允许 SELECT 只读对账，运行期由 ReadonlyDB 强制拦截所有写 SQL。</span>
                  <el-button type="primary" size="small" :icon="Plus" @click="openDbModal">新增只读库</el-button>
                </div>
                <el-table :data="detail.databases" border stripe>
                  <el-table-column prop="name" label="数据库标识" width="160">
                    <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.name }}</span></template>
                  </el-table-column>
                  <el-table-column label="DSN 配置方式" min-width="200">
                    <template #default="{ row }">
                      <span v-if="row.has_dsn" class="status-pill pill-success">已密文存储 DSN</span>
                      <span v-if="row.dsn_env" class="mono" style="margin-left: 8px">ENV: {{ row.dsn_env }}</span>
                    </template>
                  </el-table-column>
                  <el-table-column prop="max_rows" label="单次最大行数" width="120" align="right" />
                  <el-table-column prop="description" label="用途说明" min-width="180" />
                  <el-table-column label="连接测试结果" min-width="180">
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
                  <el-table-column label="操作" width="160" align="right">
                    <template #default="{ row }">
                      <el-button
                        text
                        type="primary"
                        size="small"
                        :icon="Connection"
                        :loading="testingDbId === row.id"
                        @click="handleTestDb(row)"
                      >
                        测试连接
                      </el-button>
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

    <!-- 新建项目弹窗 -->
    <el-dialog v-model="createProjDialog" title="新建测试项目" width="640px" destroy-on-close>
      <el-form label-position="top">
        <div class="two-col">
          <el-form-item label="项目 ID（小写字母与连字符）" required>
            <el-input v-model="createProjForm.id" placeholder="例如 worknumber-v2" />
          </el-form-item>
          <el-form-item label="项目大写编码（用于用例编号前缀）" required>
            <el-input v-model="createProjForm.code" placeholder="例如 WN" />
          </el-form-item>
        </div>
        <div class="two-col">
          <el-form-item label="项目名称" required>
            <el-input v-model="createProjForm.name" placeholder="例如 工作号平台" />
          </el-form-item>
          <el-form-item label="测试数据前缀">
            <el-input v-model="createProjForm.data_prefix" placeholder="[AQA-TEST]" />
          </el-form-item>
        </div>
        <el-form-item label="项目简介">
          <el-input v-model="createProjForm.description" type="textarea" :rows="2" />
        </el-form-item>
        <el-form-item label="默认认证策略">
          <AuthStrategyFields v-model="createProjForm.default_auth" compact />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createProjDialog = false">取消</el-button>
        <el-button type="primary" :loading="creatingProj" @click="submitCreateProject">创建项目</el-button>
      </template>
    </el-dialog>

    <!-- 多端与仓库弹窗 -->
    <el-dialog v-model="surfaceDialog" :title="editingSurfaceId ? '编辑端与仓库配置' : '新增端与仓库配置'" width="600px" destroy-on-close>
      <el-form label-position="top">
        <div class="two-col">
          <el-form-item label="端标识 (code)" required>
            <el-input v-model="surfaceForm.code" placeholder="例如 admin_web / emp_h5 / api" />
          </el-form-item>
          <el-form-item label="端名称" required>
            <el-input v-model="surfaceForm.name" placeholder="例如 工作号企管端" />
          </el-form-item>
        </div>
        <div class="two-col">
          <el-form-item label="端形态">
            <el-select v-model="surfaceForm.kind" style="width: 100%">
              <el-option v-for="k in SURFACE_KIND_OPTIONS" :key="k.value" :label="k.label" :value="k.value" />
            </el-select>
          </el-form-item>
          <el-form-item label="入口 Base URL">
            <el-input v-model="surfaceForm.base_url" placeholder="http://127.0.0.1:8101" />
          </el-form-item>
        </div>
        <div class="two-col">
          <el-form-item label="代码仓库名称">
            <el-input v-model="surfaceForm.repo_name" placeholder="例如 worknumber-admin-web" />
          </el-form-item>
          <el-form-item label="文档目录 (docs_dir)">
            <el-input v-model="surfaceForm.docs_dir" placeholder="docs" />
          </el-form-item>
        </div>
        <el-form-item label="本地仓库路径 (repo_path，供 W0 扫描)">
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

    <!-- 端间契约弹窗 -->
    <el-dialog v-model="contractDialog" :title="editingContractId ? '编辑端间交互契约' : '新增端间交互契约'" width="580px" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="契约场景名称" required>
          <el-input v-model="contractForm.name" placeholder="例如 企管端分配工作号 -> 员工端激活使用" />
        </el-form-item>
        <div class="two-col">
          <el-form-item label="发起端 (source_surface)" required>
            <el-select v-model="contractForm.source_surface" filterable allow-create style="width: 100%">
              <el-option v-for="s in detail?.surfaces || []" :key="s.code" :label="`${s.name} (${s.code})`" :value="s.code" />
            </el-select>
          </el-form-item>
          <el-form-item label="接收端 (target_surface)" required>
            <el-select v-model="contractForm.target_surface" filterable allow-create style="width: 100%">
              <el-option v-for="s in detail?.surfaces || []" :key="s.code" :label="`${s.name} (${s.code})`" :value="s.code" />
            </el-select>
          </el-form-item>
        </div>
        <div class="two-col">
          <el-form-item label="共享后端接口（每行一个）">
            <el-input v-model="contractForm.shared_apis_text" type="textarea" :rows="3" placeholder="/api/wn/assign&#10;/api/wn/emp/my-numbers" />
          </el-form-item>
          <el-form-item label="关联核心库表（每行一个）">
            <el-input v-model="contractForm.shared_tables_text" type="textarea" :rows="3" placeholder="t_wn_assignment&#10;t_wn_number_pool" />
          </el-form-item>
        </div>
        <el-form-item label="跨端同步与验证说明">
          <el-input v-model="contractForm.description" type="textarea" :rows="2" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="contractDialog = false">取消</el-button>
        <el-button type="primary" :loading="savingContract" @click="submitContract">保存契约</el-button>
      </template>
    </el-dialog>

    <!-- 多账号弹窗 -->
    <el-dialog v-model="accountDialog" :title="editingAccountId ? '编辑测试账号' : '新增测试账号'" width="660px" destroy-on-close>
      <el-form label-position="top">
        <div class="two-col">
          <el-form-item label="账号别名 (alias)" required>
            <el-input v-model="accountForm.alias" placeholder="例如 account_admin_a" />
          </el-form-item>
          <el-form-item label="业务角色 (role)">
            <el-input v-model="accountForm.role" placeholder="例如 ENTERPRISE_ADMIN / EMPLOYEE" />
          </el-form-item>
        </div>
        <div class="two-col">
          <el-form-item label="适用端 (surface_code)">
            <el-select v-model="accountForm.surface_code" clearable placeholder="全部端" style="width: 100%">
              <el-option v-for="s in detail?.surfaces || []" :key="s.code" :label="`${s.name} (${s.code})`" :value="s.code" />
            </el-select>
          </el-form-item>
          <el-form-item label="账号级认证策略覆盖">
            <el-switch
              v-model="accountForm.use_override"
              active-text="使用账号独立认证策略"
              inactive-text="继承项目默认策略"
            />
          </el-form-item>
        </div>

        <AuthStrategyFields v-if="accountForm.use_override" v-model="accountForm.auth_override" compact style="margin-bottom: 14px" />

        <el-form-item label="账号说明（供 Agent 理解权限范围）">
          <el-input v-model="accountForm.description" placeholder="例如 账号A：企管端管理员，负责分配工作号与审批" />
        </el-form-item>

        <el-form-item label="密文凭证（编辑时留空则保留原加密凭证，绝不回传明文）">
          <div class="two-col" style="width: 100%">
            <el-input
              v-model="accountForm.cred_phone"
              :placeholder="accountForm.existing_masked.phone ? '手机号（已配置，留空保持不变）' : '手机号 (phone)'"
            />
            <el-input
              v-model="accountForm.cred_sms_code"
              :placeholder="accountForm.existing_masked.sms_code ? '验证码（已配置，留空保持不变）' : '固定验证码 (sms_code)'"
            />
            <el-input
              v-model="accountForm.cred_token"
              type="password"
              show-password
              :placeholder="accountForm.existing_masked.token ? '静态 Token（已配置，留空保持不变）' : '静态 Token (token)'"
            />
            <el-input
              v-model="accountForm.cred_password"
              type="password"
              show-password
              :placeholder="accountForm.existing_masked.password ? '登录密码（已配置，留空保持不变）' : '密码 (password，可选)'"
            />
          </div>
        </el-form-item>

        <el-form-item label="业务属性 Attributes JSON（如 company_id、dept_id，对 Agent 可见）">
          <el-input v-model="accountForm.attributes_text" type="textarea" :rows="3" class="code-editor-textarea" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="accountDialog = false">取消</el-button>
        <el-button type="primary" :loading="savingAccount" @click="submitAccount">保存账号</el-button>
      </template>
    </el-dialog>

    <!-- 只读数据库弹窗 -->
    <el-dialog v-model="dbDialog" title="新增只读对账数据库" width="520px" destroy-on-close>
      <el-form label-position="top">
        <div class="two-col">
          <el-form-item label="数据库标识名称" required>
            <el-input v-model="dbForm.name" placeholder="例如 finops_core" />
          </el-form-item>
          <el-form-item label="单次最大查询行数">
            <el-input-number v-model="dbForm.max_rows" :min="10" :max="2000" style="width: 100%" />
          </el-form-item>
        </div>
        <el-form-item label="环境变量名 (dsn_env，推荐生产环境使用)">
          <el-input v-model="dbForm.dsn_env" placeholder="例如 FINOPS_CORE_RO_DSN" />
        </el-form-item>
        <el-form-item label="直接填写只读连接串 DSN（可选，将密文存储）">
          <el-input v-model="dbForm.dsn" type="password" show-password placeholder="mysql+pymysql://ro_user:pass@host:3306/db" />
        </el-form-item>
        <el-form-item label="数据库用途说明">
          <el-input v-model="dbForm.description" placeholder="例如 FinOps 核心业务库（只读对账）" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dbDialog = false">取消</el-button>
        <el-button type="primary" :loading="savingDb" @click="submitDatabase">保存</el-button>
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
            <el-option label="进行中 (active)" value="active" />
            <el-option label="已发布 (released)" value="released" />
            <el-option label="已归档 (archived)" value="archived" />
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
</style>

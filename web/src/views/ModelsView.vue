<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  Box,
  Check,
  CircleCheck,
  CircleClose,
  Connection,
  Delete,
  Edit,
  InfoFilled,
  Key,
  Plus,
  Refresh,
  User,
  Warning,
} from '@element-plus/icons-vue'
import type { EChartsOption } from 'echarts'
import { authApi, modelsApi, runtimeApi, skillsApi } from '@/api'
import { useRouteTab } from '@/router/useRouteTab'
import { useAppStore } from '@/stores/app'
import type { ModelDef, ModelsConfigResp, RuntimeStatusResp, SkillItem, UserInfo } from '@/types/api'
import { ROUTE_KEY_LABELS, formatNumber } from '@/utils/labels'
import ProjectModelUsage from '@/components/ProjectModelUsage.vue'
import ProjectEvaluations from '@/components/ProjectEvaluations.vue'
import EChartBox from '@/components/EChartBox.vue'

const store = useAppStore()

const activeTab = useRouteTab('models', ['usage', 'evaluations', 'skills', 'users'])
const usagePanel = ref<InstanceType<typeof ProjectModelUsage>>()
const loading = ref(false)
const saving = ref(false)
const config = ref<ModelsConfigResp | null>(null)
const runtimeStatus = ref<RuntimeStatusResp | null>(null)

const routeKeys = [
  'default',
  'rule_extraction',
  'case_design',
  'case_review',
  'script_generation',
  'failure_triage',
  'exploration',
  'ai_login',
  'vision',
] as const
const routesForm = reactive<Record<string, string>>({
  default: '',
  rule_extraction: '',
  case_design: '',
  case_review: '',
  script_generation: '',
  failure_triage: '',
  exploration: '',
  ai_login: '',
  vision: '',
})

// ---- 模型增删改与连通性探测
const modelDialog = ref(false)
const editingModelAlias = ref('')
const savingModel = ref(false)
const testingAlias = ref('')
const testResultMap = ref<Record<string, { ok: boolean; latency_ms: number; preview: string; error: string }>>({})

const modelForm = reactive({
  alias: '',
  provider: 'local-openai',
  protocol: 'openai_chat',
  upstream_model: '',
  upstream_url: '',
  api_key: '',
  api_key_env: '',
  clear_api_key: false,
  existing_key_masked: '',
  enable_thinking: false,
  supports_vision: false,
})

// ---- 平台共享密钥弹窗
const providerKeyDialog = ref(false)
const savingProviderKeys = ref(false)
const providerKeyInputs = reactive<Record<string, string>>({})
const providerKeyClears = reactive<Record<string, boolean>>({})

// ---- AI 测试规范（Skills）
const skills = ref<SkillItem[]>([])
const loadingSkills = ref(false)
const selectedSkillId = ref('test-design')
const skillContent = ref('')
const savingSkill = ref(false)

// ---- 团队账号与权限
const users = ref<UserInfo[]>([])
const loadingUsers = ref(false)
const userDialog = ref(false)
const editingUserId = ref('')
const savingUser = ref(false)
const userForm = reactive({
  username: '',
  display_name: '',
  password: '',
  role: 'qa' as 'admin' | 'qa' | 'viewer',
  is_active: true,
  project_ids: [] as string[],
})

const isAdmin = computed(() => store.user?.role === 'admin')

async function loadModels() {
  loading.value = true
  try {
    const [res, rt] = await Promise.all([
      modelsApi.get(),
      runtimeApi.status().catch(() => null),
    ])
    config.value = res
    runtimeStatus.value = rt
    for (const key of routeKeys) {
      routesForm[key] = res.routes?.[key] || ''
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '加载模型配置失败')
  } finally {
    loading.value = false
  }
}

async function loadSkills() {
  loadingSkills.value = true
  try {
    const list = await skillsApi.list()
    skills.value = list
    const found = list.find((s) => s.id === selectedSkillId.value) || list[0]
    if (found) {
      selectedSkillId.value = found.id
      skillContent.value = found.content
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '加载测试规范失败')
  } finally {
    loadingSkills.value = false
  }
}

async function loadUsers() {
  if (!isAdmin.value) return
  loadingUsers.value = true
  try {
    users.value = await authApi.listUsers()
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '加载团队账号列表失败')
  } finally {
    loadingUsers.value = false
  }
}

function refreshTab() {
  if (activeTab.value === 'skills') return loadSkills()
  if (activeTab.value === 'users') return loadUsers()
  if (activeTab.value === 'usage') void usagePanel.value?.load()
  return loadModels()
}

watch(activeTab, tab => {
  if ((tab === 'models' || tab === 'usage') && !config.value && !loading.value) void loadModels()
  if (tab === 'skills' && !skills.value.length && !loadingSkills.value) void loadSkills()
  if (tab === 'users' && !users.value.length && !loadingUsers.value) void loadUsers()
}, { immediate: true })

const runtimeModeText = computed(() => {
  const mode = runtimeStatus.value?.mode
  if (mode === 'kubernetes') return '集群独立容器（Kubernetes）'
  return '每任务独立 Docker 容器'
})

const runtimeActiveCount = computed(() => {
  const rt = runtimeStatus.value
  if (!rt) return 0
  if (rt.mode === 'kubernetes') return rt.active_jobs ?? 0
  return rt.active_containers ?? 0
})

const modelAliases = computed(() => Object.keys(config.value?.models || {}))
const providerNames = computed(() => Object.keys(config.value?.providers || {}))

const modelRows = computed(() => {
  const models = config.value?.models || {}
  return Object.entries(models).map(([alias, def]) => ({
    alias,
    provider: def.provider || '-',
    protocol: def.protocol || '-',
    upstream_model: def.upstream_model || '-',
    upstream_url: def.upstream_url || '-',
    enable_thinking: Boolean(def.enable_thinking),
    supports_vision: Boolean(def.supports_vision),
    has_api_key: Boolean(def.has_api_key),
    api_key_masked: def.api_key_masked || '',
    api_key_env: def.api_key_env || '',
    provider_has_key: Boolean(def.provider_has_key),
    raw: def,
  }))
})

const providerList = computed(() => {
  const providers = config.value?.providers || {}
  return Object.entries(providers).map(([name, info]) => ({
    name,
    type: info.type,
    key_env: info.key_env || '',
    has_inline_key: Boolean(info.has_inline_key),
    has_env_key: Boolean(info.has_env_key),
    has_key: Boolean(info.has_key),
    key_masked: info.key_masked || '',
  }))
})

const usageRows = computed(() => {
  const byModel = config.value?.usage?.by_model || {}
  return Object.entries(byModel)
    .map(([alias, stat]) => ({
      alias,
      requests: stat.requests,
      input_tokens: stat.input_tokens,
      output_tokens: stat.output_tokens,
      total_tokens: stat.input_tokens + stat.output_tokens,
    }))
    .sort((a, b) => b.total_tokens - a.total_tokens)
})

const usageChartOption = computed<EChartsOption | null>(() => {
  if (!usageRows.value.length) return null
  return {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    legend: { top: 0, textStyle: { fontSize: 12, color: '#344054' } },
    grid: { left: 110, right: 24, top: 38, bottom: 26 },
    xAxis: {
      type: 'value',
      axisLabel: { fontSize: 12, color: '#667085' },
      splitLine: { lineStyle: { color: '#eaecf0' } },
    },
    yAxis: {
      type: 'category',
      data: usageRows.value.map((r) => r.alias),
      axisLabel: { fontSize: 12, color: '#344054' },
    },
    series: [
      {
        name: '输入量',
        type: 'bar',
        stack: 'tokens',
        barMaxWidth: 22,
        itemStyle: { color: '#165dff' },
        data: usageRows.value.map((r) => r.input_tokens),
      },
      {
        name: '输出量',
        type: 'bar',
        stack: 'tokens',
        barMaxWidth: 22,
        itemStyle: { color: '#0b7a5c', borderRadius: [0, 4, 4, 0] },
        data: usageRows.value.map((r) => r.output_tokens),
      },
    ],
  }
})

async function saveRoutes() {
  saving.value = true
  const payloadRoutes: Record<string, string> = {}
  for (const [k, v] of Object.entries(routesForm)) {
    if (v) payloadRoutes[k] = v
  }
  try {
    await modelsApi.update({ routes: payloadRoutes })
    ElMessage.success('各环节模型分配已保存并立即生效')
    await loadModels()
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存模型配置失败')
  } finally {
    saving.value = false
  }
}

function onModelProviderChange(prov: string) {
  const p = config.value?.providers?.[prov]
  if (!p) return
  modelForm.protocol = p.type === 'anthropic' ? 'anthropic_messages' : 'openai_chat'
}

function onModelProtocolChange(proto: string) {
  const providers = config.value?.providers || {}
  const curType = providers[modelForm.provider]?.type
  if (proto === 'anthropic_messages' && curType && curType !== 'anthropic') {
    const match = Object.entries(providers).find(([, v]) => v.type === 'anthropic')?.[0]
    modelForm.provider = match || 'local-anthropic'
  } else if (proto === 'openai_chat' && curType === 'anthropic') {
    const match = Object.entries(providers).find(([, v]) => v.type === 'openai')?.[0]
    modelForm.provider = match || 'local-openai'
  }
}

function openModelDialog(row?: { alias: string; raw: ModelDef }) {
  editingModelAlias.value = row?.alias || ''
  modelForm.alias = row?.alias || ''
  modelForm.provider = row?.raw.provider || (providerNames.value.includes('local-openai') ? 'local-openai' : providerNames.value[0] || 'local-openai')
  modelForm.protocol = row?.raw.protocol || (config.value?.providers?.[modelForm.provider]?.type === 'anthropic' ? 'anthropic_messages' : 'openai_chat')
  modelForm.upstream_model = row?.raw.upstream_model || ''
  modelForm.upstream_url = row?.raw.upstream_url || ''
  modelForm.api_key = ''
  modelForm.api_key_env = row?.raw.api_key_env || ''
  modelForm.clear_api_key = false
  modelForm.existing_key_masked = row?.raw.api_key_masked || ''
  modelForm.enable_thinking = Boolean(row?.raw.enable_thinking)
  modelForm.supports_vision = Boolean(row?.raw.supports_vision)
  modelDialog.value = true
}

async function submitModel() {
  const alias = modelForm.alias.trim()
  if (!alias || !modelForm.upstream_model.trim() || !modelForm.upstream_url.trim()) {
    ElMessage.warning('请填写模型名称、实际模型标识和接口地址')
    return
  }
  savingModel.value = true
  try {
    const nextModels: Record<string, Record<string, unknown>> = {}
    for (const [k, v] of Object.entries(config.value?.models || {})) {
      nextModels[k] = {
        provider: v.provider,
        protocol: v.protocol,
        upstream_url: v.upstream_url,
        upstream_model: v.upstream_model,
        enable_thinking: Boolean(v.enable_thinking),
        supports_vision: Boolean(v.supports_vision),
        api_key_env: v.api_key_env || '',
      }
    }
    if (editingModelAlias.value && editingModelAlias.value !== alias) {
      delete nextModels[editingModelAlias.value]
    }
    nextModels[alias] = {
      provider: modelForm.provider.trim() || 'local-openai',
      protocol: modelForm.protocol,
      upstream_model: modelForm.upstream_model.trim(),
      upstream_url: modelForm.upstream_url.trim(),
      enable_thinking: modelForm.enable_thinking,
      supports_vision: modelForm.supports_vision,
      api_key_env: modelForm.api_key_env.trim(),
      ...(modelForm.api_key.trim() ? { api_key: modelForm.api_key.trim() } : {}),
      ...(modelForm.clear_api_key ? { clear_api_key: true } : {}),
    }
    const payloadRoutes: Record<string, string> = {}
    for (const [k, v] of Object.entries(routesForm)) {
      if (v) payloadRoutes[k] = v
    }
    await modelsApi.update({ routes: payloadRoutes, models: nextModels })
    modelDialog.value = false
    ElMessage.success(`模型「${alias}」已保存并热生效`)
    await loadModels()
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存模型失败')
  } finally {
    savingModel.value = false
  }
}

function openProviderKeyDialog() {
  for (const k of Object.keys(providerKeyInputs)) delete providerKeyInputs[k]
  for (const k of Object.keys(providerKeyClears)) delete providerKeyClears[k]
  for (const p of providerList.value) {
    providerKeyInputs[p.name] = ''
    providerKeyClears[p.name] = false
  }
  providerKeyDialog.value = true
}

async function submitProviderKeys() {
  savingProviderKeys.value = true
  try {
    const keysToSet: Record<string, string> = {}
    const keysToClear: string[] = []
    for (const p of providerList.value) {
      const val = (providerKeyInputs[p.name] || '').trim()
      if (val) keysToSet[p.name] = val
      else if (providerKeyClears[p.name]) keysToClear.push(p.name)
    }
    const payloadRoutes: Record<string, string> = {}
    for (const [k, v] of Object.entries(routesForm)) {
      if (v) payloadRoutes[k] = v
    }
    await modelsApi.update({
      routes: payloadRoutes,
      provider_keys: keysToSet,
      clear_provider_keys: keysToClear,
    })
    providerKeyDialog.value = false
    ElMessage.success('平台共享密钥已加密保存并热生效')
    await loadModels()
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存平台密钥失败')
  } finally {
    savingProviderKeys.value = false
  }
}

async function deleteModel(alias: string) {
  try {
    await ElMessageBox.confirm(`确认删除模型配置「${alias}」？`, '删除模型', { type: 'warning' })
    const nextModels: Record<string, Record<string, unknown>> = { ...(config.value?.models || {}) }
    delete nextModels[alias]
    const payloadRoutes: Record<string, string> = {}
    for (const [k, v] of Object.entries(routesForm)) {
      if (v && v !== alias) payloadRoutes[k] = v
    }
    await modelsApi.update({ routes: payloadRoutes, models: nextModels })
    ElMessage.success(`已删除模型「${alias}」`)
    await loadModels()
  } catch (err) {
    if (err !== 'cancel') ElMessage.error(err instanceof Error ? err.message : '删除失败')
  }
}

async function handlePingModel(alias: string) {
  testingAlias.value = alias
  try {
    const r = await modelsApi.testConnection(alias)
    testResultMap.value[alias] = r
    if (r.ok) {
      ElMessage.success(`模型「${alias}」连接正常（耗时 ${r.latency_ms}ms）`)
    } else {
      ElMessage.error(`模型「${alias}」连接失败：${r.error || `HTTP ${r.status_code}`}`)
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '连通性测试失败')
  } finally {
    testingAlias.value = ''
  }
}

// ---- 测试规范（Skills）切换与保存
const activeSkill = computed(() => skills.value.find((s) => s.id === selectedSkillId.value) || null)

function pickSkill(item: SkillItem) {
  selectedSkillId.value = item.id
  skillContent.value = item.content
}

async function saveActiveSkill() {
  if (!activeSkill.value || skillContent.value.trim().length < 10) {
    ElMessage.warning('规范内容不能为空')
    return
  }
  savingSkill.value = true
  try {
    await skillsApi.update(activeSkill.value.id, skillContent.value)
    activeSkill.value.content = skillContent.value
    ElMessage.success(`「${activeSkill.value.name}」已保存，下次 AI 执行任务将自动按新规范工作`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存规范失败')
  } finally {
    savingSkill.value = false
  }
}

// ---- 团队账号管理
function openUserDialog(u?: UserInfo) {
  editingUserId.value = u?.id || ''
  userForm.username = u?.username || ''
  userForm.display_name = u?.display_name || ''
  userForm.password = ''
  userForm.role = u?.role || 'qa'
  userForm.is_active = u ? u.is_active : true
  userForm.project_ids = [...(u?.project_ids || [])]
  userDialog.value = true
}

async function submitUser() {
  if (!userForm.display_name.trim() || (!editingUserId.value && (!userForm.username.trim() || userForm.password.length < 6))) {
    ElMessage.warning('请填写账号、姓名，新账号密码不少于 6 位')
    return
  }
  savingUser.value = true
  try {
    if (editingUserId.value) {
      await authApi.updateUser(editingUserId.value, {
        display_name: userForm.display_name.trim(),
        role: userForm.role,
        is_active: userForm.is_active,
        password: userForm.password.trim() || undefined,
        project_ids: userForm.project_ids,
      })
      ElMessage.success('成员信息已更新')
    } else {
      await authApi.createUser({
        username: userForm.username.trim(),
        display_name: userForm.display_name.trim(),
        password: userForm.password,
        role: userForm.role,
        project_ids: userForm.project_ids,
      })
      ElMessage.success('已新增平台账号')
    }
    userDialog.value = false
    await loadUsers()
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存账号失败')
  } finally {
    savingUser.value = false
  }
}

function roleText(role: string): string {
  if (role === 'admin') return '管理员'
  if (role === 'qa') return '测试工程师'
  return '只读成员'
}

function protocolText(proto: string): string {
  if (proto === 'openai_chat') return 'OpenAI 通用接口'
  if (proto === 'anthropic_messages' || proto === 'anthropic') return 'Anthropic 原生接口'
  return proto
}
</script>

<template>
  <div v-loading="loading && activeTab === 'models'" class="page-wrap">
    <div class="page-head">
      <div>
        <h1 class="page-title">AI 模型与系统设置</h1>
        <p class="page-desc">
          管理模型、运行环境、测试规范和团队账号，查看项目用量与评测结果。
        </p>
      </div>
      <div v-if="activeTab !== 'evaluations'" class="page-actions">
        <el-button :icon="Refresh" @click="refreshTab">{{ activeTab === 'usage' ? '刷新用量' : '刷新状态' }}</el-button>
      </div>
    </div>

    <div class="panel" style="padding: 8px 18px 18px">
      <el-tabs v-model="activeTab">
        <!-- Tab 1: AI 模型与运行环境 -->
        <el-tab-pane label="AI 模型与运行环境" name="models">
          <template v-if="config">
            <!-- 顶部概览 -->
            <section class="models-kpi-grid" style="margin-bottom: 16px">
              <div class="kpi-card">
                <div class="kpi-label">模型连接服务</div>
                <div style="margin-top: 4px">
                  <span class="status-pill" :class="config.proxy_healthy ? 'pill-success' : 'pill-danger'">
                    <el-icon>
                      <CircleCheck v-if="config.proxy_healthy" />
                      <CircleClose v-else />
                    </el-icon>
                    {{ config.proxy_healthy ? '连接正常' : '未连接或未启动' }}
                  </span>
                </div>
                <div class="kpi-sub mono">{{ config.proxy_url }}</div>
              </div>

              <div class="kpi-card">
                <div class="kpi-label">已接入模型平台</div>
                <div class="kpi-value num">{{ Object.keys(config.providers || {}).length }}</div>
                <div class="kpi-sub">
                  <el-tag v-for="(val, key) in config.providers" :key="key" size="small" effect="plain" type="info">
                    {{ key }} ({{ val.type }})
                  </el-tag>
                </div>
              </div>

              <div class="kpi-card">
                <div class="kpi-label">全平台累计 AI 调用次数</div>
                <div class="kpi-value num">{{ formatNumber(config.usage.requests) }}</div>
                <div class="kpi-sub">只做统计，不强制中断测试</div>
              </div>

              <div class="kpi-card">
                <div class="kpi-label">全平台累计 AI 用量（Token）</div>
                <div class="kpi-value num">{{ formatNumber(config.usage.input_tokens + config.usage.output_tokens) }}</div>
                <div class="kpi-sub num">
                  输入 {{ formatNumber(config.usage.input_tokens) }} / 输出 {{ formatNumber(config.usage.output_tokens) }}
                </div>
              </div>
            </section>

            <!-- 独立容器运行环境 -->
            <section v-if="runtimeStatus" class="sub-panel" style="margin-bottom: 16px">
              <div class="sub-panel-header">
                <div class="sandbox-panel-title">
                  <el-icon><Box /></el-icon>
                  <h2 class="panel-title">独立容器运行环境（每个任务单独容器，跑完自动销毁）</h2>
                </div>
                <span class="status-pill" :class="runtimeStatus.healthy ? 'pill-success' : 'pill-danger'">
                  <el-icon>
                    <CircleCheck v-if="runtimeStatus.healthy" />
                    <CircleClose v-else />
                  </el-icon>
                  {{ runtimeStatus.healthy ? '运行环境就绪' : '需要检查配置或镜像' }}
                </span>
              </div>
              <div class="sandbox-grid">
                <div class="sandbox-stat">
                  <div class="sandbox-label">当前运行方式</div>
                  <div class="sandbox-val">{{ runtimeModeText }}</div>
                </div>
                <div class="sandbox-stat">
                  <div class="sandbox-label">容器镜像</div>
                  <div class="sandbox-val mono">
                    {{ runtimeStatus.image }}
                    <span
                      v-if="runtimeStatus.mode === 'docker'"
                      class="status-pill"
                      :class="runtimeStatus.image_ready ? 'pill-success' : 'pill-warning'"
                      style="margin-left: 6px"
                    >
                      {{ runtimeStatus.image_ready ? '已构建' : '未构建' }}
                    </span>
                  </div>
                </div>
                <div class="sandbox-stat">
                  <div class="sandbox-label">正在运行的容器数</div>
                  <div class="sandbox-val num">{{ runtimeActiveCount }}</div>
                </div>
                <div class="sandbox-stat">
                  <div class="sandbox-label">单个任务资源上限</div>
                  <div class="sandbox-val num">
                    {{ runtimeStatus.cpu_limit || '2' }} 核 · {{ runtimeStatus.memory_limit || '2Gi' }} 内存 · 超时
                    {{ runtimeStatus.timeout_s || 1800 }} 秒
                  </div>
                </div>
              </div>

              <div v-if="runtimeStatus.error" class="callout-box callout-danger" style="margin-top: 12px">
                <el-icon style="margin-top: 2px; flex-shrink: 0"><Warning /></el-icon>
                <div>{{ runtimeStatus.error }}</div>
              </div>
              <div v-else-if="runtimeStatus.note" class="callout-box callout-info" style="margin-top: 12px">
                <el-icon style="margin-top: 2px; flex-shrink: 0"><InfoFilled /></el-icon>
                <div>{{ runtimeStatus.note }}</div>
              </div>
            </section>

            <!-- 各环节使用模型 -->
            <section class="sub-panel" style="margin-bottom: 16px">
              <div class="sub-panel-header">
                <h2 class="panel-title">各测试环节使用哪个模型</h2>
                <el-button type="primary" size="small" :icon="Check" :loading="saving" @click="saveRoutes">
                  保存分配
                </el-button>
              </div>
              <div class="routes-grid">
                <div v-for="key in routeKeys" :key="key" class="route-card">
                  <div class="route-info">
                    <div class="route-title">{{ ROUTE_KEY_LABELS[key]?.label || key }}</div>
                    <div class="route-desc">{{ ROUTE_KEY_LABELS[key]?.desc }}</div>
                  </div>
                  <el-select v-model="routesForm[key]" clearable placeholder="未指定（沿用默认模型）" style="width: 240px">
                    <el-option v-for="alias in modelAliases" :key="alias" :label="alias" :value="alias" />
                  </el-select>
                </div>
              </div>
            </section>

            <!-- 已配置模型清单（支持新增/编辑/删除与测通） -->
            <section class="sub-panel" style="margin-bottom: 16px">
              <div class="sub-panel-header">
                <h2 class="panel-title">可用模型清单（{{ modelRows.length }}）</h2>
                <div style="display: flex; gap: 8px">
                  <el-button plain size="small" :icon="Key" @click="openProviderKeyDialog">
                    配置平台密钥
                  </el-button>
                  <el-button type="primary" plain size="small" :icon="Plus" @click="openModelDialog()">
                    新增模型配置
                  </el-button>
                </div>
              </div>
              <el-table :data="modelRows" stripe border>
                <el-table-column prop="alias" label="模型名称" min-width="170">
                  <template #default="{ row }">
                    <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                      <span class="mono" style="font-weight: 600">{{ row.alias }}</span>
                      <span v-if="row.supports_vision" class="status-pill pill-success">原生多模态</span>
                    </div>
                  </template>
                </el-table-column>
                <el-table-column prop="provider" label="所属平台" width="120" />
                <el-table-column label="接口类型" width="135">
                  <template #default="{ row }">{{ protocolText(row.protocol) }}</template>
                </el-table-column>
                <el-table-column prop="upstream_model" label="实际模型标识" min-width="150" show-overflow-tooltip>
                  <template #default="{ row }"><span class="mono">{{ row.upstream_model }}</span></template>
                </el-table-column>
                <el-table-column label="API 密钥" min-width="160">
                  <template #default="{ row }">
                    <template v-if="row.has_api_key">
                      <span class="status-pill pill-success">独立密钥</span>
                      <span v-if="row.api_key_masked" class="mono" style="margin-left: 6px; font-size: 12px; color: var(--text-muted)">
                        {{ row.api_key_masked }}
                      </span>
                    </template>
                    <span v-else-if="row.api_key_env" class="status-pill pill-primary">变量 {{ row.api_key_env }}</span>
                    <span v-else-if="row.provider_has_key" class="status-pill pill-primary">沿用平台密钥</span>
                    <span v-else style="font-size: 12px; color: var(--text-muted)">未配置 / 免密</span>
                  </template>
                </el-table-column>
                <el-table-column label="深度推理" width="90" align="center">
                  <template #default="{ row }">
                    <span class="status-pill" :class="row.enable_thinking ? 'pill-primary' : 'pill-muted'">
                      {{ row.enable_thinking ? '开启' : '关闭' }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="原生识图" width="110" align="center">
                  <template #default="{ row }">
                    <span class="status-pill" :class="row.supports_vision ? 'pill-success' : 'pill-muted'">
                      {{ row.supports_vision ? '支持直读' : '纯文本' }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="连通状态" width="140" align="center">
                  <template #default="{ row }">
                    <span
                      v-if="testResultMap[row.alias]"
                      class="status-pill"
                      :class="testResultMap[row.alias].ok ? 'pill-success' : 'pill-danger'"
                    >
                      {{ testResultMap[row.alias].ok ? `正常 ${testResultMap[row.alias].latency_ms}ms` : '连接失败' }}
                    </span>
                    <span v-else style="font-size: 12px; color: var(--text-muted)">未测试</span>
                  </template>
                </el-table-column>
                <el-table-column label="操作" width="210" align="right">
                  <template #default="{ row }">
                    <el-button
                      text
                      type="success"
                      size="small"
                      :icon="Connection"
                      :loading="testingAlias === row.alias"
                      @click="handlePingModel(row.alias)"
                    >
                      测连通
                    </el-button>
                    <el-button text type="primary" size="small" :icon="Edit" @click="openModelDialog(row)">编辑</el-button>
                    <el-button text type="danger" size="small" :icon="Delete" @click="deleteModel(row.alias)">删除</el-button>
                  </template>
                </el-table-column>
              </el-table>
            </section>

          </template>
        </el-tab-pane>

        <el-tab-pane label="模型用量" name="usage" lazy>
          <ProjectModelUsage v-if="store.activeProject && activeTab === 'usage'" :key="store.activeProject.id"
            ref="usagePanel" :project="store.activeProject" />
          <el-empty v-else-if="!store.activeProject" description="选择项目后可查看项目用量" :image-size="64" />
          <template v-if="config && activeTab === 'usage'">
            <section class="usage-grid">
              <div class="sub-panel">
                <div class="sub-panel-header">
                  <h2 class="panel-title">全平台 · 模型消耗分布</h2>
                </div>
                <EChartBox :option="usageChartOption" height="250px" empty-text="尚无 AI 调用记录，运行一次 AI 测试后自动统计" />
              </div>

              <div class="sub-panel">
                <div class="sub-panel-header">
                  <h2 class="panel-title">全平台 · 模型调用明细</h2>
                </div>
                <el-table :data="usageRows" stripe size="small">
                  <el-table-column prop="alias" label="模型名称" min-width="130">
                    <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.alias }}</span></template>
                  </el-table-column>
                  <el-table-column label="次数" width="80" align="right">
                    <template #default="{ row }"><span class="num">{{ formatNumber(row.requests) }}</span></template>
                  </el-table-column>
                  <el-table-column label="输入量" width="110" align="right">
                    <template #default="{ row }"><span class="num">{{ formatNumber(row.input_tokens) }}</span></template>
                  </el-table-column>
                  <el-table-column label="输出量" width="110" align="right">
                    <template #default="{ row }"><span class="num">{{ formatNumber(row.output_tokens) }}</span></template>
                  </el-table-column>
                  <el-table-column label="合计" width="110" align="right">
                    <template #default="{ row }"><span class="num" style="font-weight: 600">{{ formatNumber(row.total_tokens) }}</span></template>
                  </el-table-column>
                </el-table>
              </div>
            </section>
          </template>
        </el-tab-pane>

        <el-tab-pane label="效果评测" name="evaluations" lazy>
          <ProjectEvaluations v-if="store.activeProject" :key="store.activeProject.id" :project="store.activeProject" />
          <el-empty v-else description="请先创建或选择项目" />
        </el-tab-pane>

        <!-- AI 测试规范（提示词模板在线编辑） -->
        <el-tab-pane label="AI 测试规范（提示词）" name="skills">
          <div class="callout-box callout-info" style="margin-bottom: 14px">
            <el-icon style="margin-top: 2px; flex-shrink: 0"><InfoFilled /></el-icon>
            <div>
              AI 在设计和评审用例、编写脚本、分析失败原因及探索页面时会参考这些规范。粘贴团队的测试标准并保存即可生效，无需重启。
            </div>
          </div>

          <div v-loading="loadingSkills" class="skills-layout">
            <aside class="skills-list">
              <button
                v-for="s in skills"
                :key="s.id"
                type="button"
                class="skill-item"
                :class="{ active: s.id === selectedSkillId }"
                @click="pickSkill(s)"
              >
                <div class="skill-name">{{ s.name }}</div>
                <div class="skill-desc">{{ s.desc }}</div>
              </button>
            </aside>

            <div v-if="activeSkill" class="skill-editor-pane">
              <div class="sub-panel-header">
                <div>
                  <div class="panel-title">{{ activeSkill.name }}</div>
                  <div style="font-size: 12px; color: var(--text-muted); margin-top: 2px">{{ activeSkill.desc }}</div>
                </div>
                <el-button type="primary" :icon="Check" :loading="savingSkill" @click="saveActiveSkill">
                  保存规范
                </el-button>
              </div>
              <el-input
                v-model="skillContent"
                type="textarea"
                :rows="22"
                class="code-editor-textarea"
                placeholder="请输入该环节的测试规范说明（支持 Markdown）"
              />
            </div>
          </div>
        </el-tab-pane>

        <!-- 团队账号与权限 -->
        <el-tab-pane label="团队账号与权限" name="users">
          <template v-if="isAdmin">
            <div class="sub-panel-header" style="margin-bottom: 12px">
              <div style="font-size: 13px; color: var(--text-muted)">
                管理平台登录账号、角色权限（管理员 / 测试工程师 / 只读成员）以及可访问的测试项目范围。
              </div>
              <el-button type="primary" size="small" :icon="Plus" @click="openUserDialog()">新增团队账号</el-button>
            </div>

            <el-table v-loading="loadingUsers" :data="users" border stripe>
              <el-table-column prop="username" label="登录账号" width="150">
                <template #default="{ row }">
                  <span class="mono" style="font-weight: 600">{{ row.username }}</span>
                </template>
              </el-table-column>
              <el-table-column prop="display_name" label="姓名" width="150" />
              <el-table-column label="角色" width="130" align="center">
                <template #default="{ row }">
                  <span class="status-pill" :class="row.role === 'admin' ? 'pill-primary' : 'pill-muted'">
                    <el-icon><User /></el-icon>
                    {{ roleText(row.role) }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="可访问项目" min-width="220">
                <template #default="{ row }">
                  <span v-if="row.role === 'admin'" style="font-size: 12px; color: var(--text-muted)">全部项目（管理员）</span>
                  <template v-else-if="row.project_ids?.length">
                    <el-tag v-for="pid in row.project_ids" :key="pid" size="small" effect="plain" style="margin-right: 4px">
                      {{ store.projects.find((p) => p.id === pid)?.name || pid }}
                    </el-tag>
                  </template>
                  <span v-else style="font-size: 12px; color: var(--text-muted)">暂未分配项目</span>
                </template>
              </el-table-column>
              <el-table-column label="状态" width="90" align="center">
                <template #default="{ row }">
                  <span class="status-pill" :class="row.is_active ? 'pill-success' : 'pill-danger'">
                    {{ row.is_active ? '启用' : '停用' }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="操作" width="100" align="right">
                <template #default="{ row }">
                  <el-button text type="primary" size="small" :icon="Edit" @click="openUserDialog(row)">编辑</el-button>
                </template>
              </el-table-column>
            </el-table>
          </template>
          <el-empty v-else description="仅平台管理员可管理团队账号与项目权限" />
        </el-tab-pane>
      </el-tabs>
    </div>

    <!-- 新增/编辑模型弹窗 -->
    <el-dialog v-model="modelDialog" :title="editingModelAlias ? '编辑模型配置' : '新增模型配置'" width="580px" destroy-on-close>
      <el-form label-position="top">
        <div class="two-col">
          <el-form-item label="模型名称（自定义别名）" required>
            <el-input v-model="modelForm.alias" :disabled="Boolean(editingModelAlias)" placeholder="例如 deepseek-v3 或 qwen-max" />
          </el-form-item>
          <el-form-item label="所属模型平台" required>
            <el-select v-model="modelForm.provider" filterable allow-create style="width: 100%" @change="onModelProviderChange">
              <el-option v-for="p in providerNames" :key="p" :label="p" :value="p" />
            </el-select>
          </el-form-item>
        </div>
        <div class="two-col">
          <el-form-item label="接口类型">
            <el-select v-model="modelForm.protocol" style="width: 100%" @change="onModelProtocolChange">
              <el-option label="OpenAI 通用接口 (openai_chat)" value="openai_chat" />
              <el-option label="Anthropic 原生接口 (anthropic_messages)" value="anthropic_messages" />
            </el-select>
          </el-form-item>
          <el-form-item label="实际模型标识" required>
            <el-input v-model="modelForm.upstream_model" placeholder="例如 GLM-5.1 / gpt-4o / qwen-max" />
          </el-form-item>
        </div>
        <el-form-item label="模型接口地址" required>
          <el-input v-model="modelForm.upstream_url" placeholder="例如 https://api.openai.com/v1/chat/completions" />
        </el-form-item>
        <el-form-item
          :label="
            modelForm.provider === 'cangqiong'
              ? modelForm.existing_key_masked
                ? `苍穹 App ID / 独立密钥（已存 ${modelForm.existing_key_masked}，留空保留原密钥）`
                : '苍穹 App ID / 独立密钥（可选，留空沿用平台共享密钥）'
              : modelForm.existing_key_masked
                ? `API Key（已存 ${modelForm.existing_key_masked}，留空保留原密钥）`
                : 'API Key（加密保存，每个模型可填独立密钥；留空则沿用平台密钥）'
          "
        >
          <el-input
            v-model="modelForm.api_key"
            type="password"
            show-password
            :placeholder="modelForm.existing_key_masked ? '输入新密钥以覆盖，留空保持不变' : '例如 sk-xxxxxxxxxxxxxxxx'"
          />
          <div v-if="modelForm.existing_key_masked" style="margin-top: 6px">
            <el-checkbox v-model="modelForm.clear_api_key">清除该模型的独立密钥（改回沿用平台密钥）</el-checkbox>
          </div>
        </el-form-item>
        <div class="two-col">
          <el-form-item label="环境变量名（可选，不直填密钥时使用）">
            <el-input v-model="modelForm.api_key_env" placeholder="例如 DEEPSEEK_API_KEY" />
          </el-form-item>
          <el-form-item label="开启深度推理模式（思考链）">
            <el-switch v-model="modelForm.enable_thinking" />
          </el-form-item>
        </div>
        <el-form-item label="支持原生多模态直读图片 (supports_vision)">
          <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap">
            <el-switch v-model="modelForm.supports_vision" />
            <span style="font-size: 12px; color: var(--text-muted)">
              开启后，系统会把截图和原型图直接发送给此模型。如果模型只能处理文字，请关闭此项，系统会引导 AI 使用图片识别工具。
            </span>
          </div>
        </el-form-item>
        <div class="form-tip">
          系统会加密保存密钥。保存后可直接点击「测连通」检查连接，无需重启。
        </div>
      </el-form>
      <template #footer>
        <el-button @click="modelDialog = false">取消</el-button>
        <el-button type="primary" :loading="savingModel" @click="submitModel">保存模型</el-button>
      </template>
    </el-dialog>

    <!-- 平台共享密钥配置弹窗 -->
    <el-dialog v-model="providerKeyDialog" title="配置模型平台共享密钥" width="560px" destroy-on-close>
      <div class="callout-box callout-info" style="margin-bottom: 14px">
        <el-icon style="margin-top: 2px; flex-shrink: 0"><InfoFilled /></el-icon>
        <div>
          同一平台下的多个模型（例如苍穹平台的 4 个评测模型）可在这里统一填写一份共享密钥；若某个模型单独填写了 API Key，则优先使用模型自己的密钥。
        </div>
      </div>
      <el-form label-position="top">
        <div v-for="p in providerList" :key="p.name" class="provider-key-card">
          <div class="provider-key-head">
            <div>
              <span class="mono" style="font-weight: 600">{{ p.name }}</span>
              <span style="margin-left: 8px; font-size: 12px; color: var(--text-muted)">
                {{ p.type === 'cangqiong' ? '苍穹平台（App ID）' : p.type === 'anthropic' ? 'Anthropic 协议' : 'OpenAI 通用协议' }}
              </span>
            </div>
            <span v-if="p.has_inline_key" class="status-pill pill-success">已存 {{ p.key_masked }}</span>
            <span v-else-if="p.has_env_key" class="status-pill pill-primary">已由环境变量 {{ p.key_env }} 提供</span>
            <span v-else class="status-pill pill-muted">未配置</span>
          </div>
          <el-input
            v-model="providerKeyInputs[p.name]"
            type="password"
            show-password
            :placeholder="p.has_inline_key ? '输入新密钥覆盖，留空保持不变' : p.type === 'cangqiong' ? '输入苍穹 App ID' : '输入平台共享 API Key（如 sk-...）'"
            style="margin-top: 8px"
          />
          <div v-if="p.has_inline_key" style="margin-top: 4px">
            <el-checkbox v-model="providerKeyClears[p.name]">清除已保存的平台密钥</el-checkbox>
          </div>
        </div>
      </el-form>
      <template #footer>
        <el-button @click="providerKeyDialog = false">取消</el-button>
        <el-button type="primary" :loading="savingProviderKeys" @click="submitProviderKeys">保存平台密钥</el-button>
      </template>
    </el-dialog>

    <!-- 新增/编辑团队账号弹窗 -->
    <el-dialog v-model="userDialog" :title="editingUserId ? '编辑团队账号' : '新增团队账号'" width="500px" destroy-on-close>
      <el-form label-position="top">
        <div class="two-col">
          <el-form-item label="登录账号" required>
            <el-input v-model="userForm.username" :disabled="Boolean(editingUserId)" placeholder="例如 qa_li" />
          </el-form-item>
          <el-form-item label="显示姓名" required>
            <el-input v-model="userForm.display_name" placeholder="例如 李工" />
          </el-form-item>
        </div>
        <div class="two-col">
          <el-form-item label="角色权限">
            <el-select v-model="userForm.role" style="width: 100%">
              <el-option label="管理员（全部项目与账号管理）" value="admin" />
              <el-option label="测试工程师（读写与执行测试）" value="qa" />
              <el-option label="只读成员（仅查看报告与看板）" value="viewer" />
            </el-select>
          </el-form-item>
          <el-form-item :label="editingUserId ? '重置密码（留空不修改）' : '初始密码（至少 6 位）'" :required="!editingUserId">
            <el-input v-model="userForm.password" type="password" show-password placeholder="至少 6 位字符" />
          </el-form-item>
        </div>
        <el-form-item v-if="userForm.role !== 'admin'" label="授权访问的项目">
          <el-select v-model="userForm.project_ids" multiple style="width: 100%" placeholder="选择允许访问的项目">
            <el-option v-for="p in store.projects" :key="p.id" :label="`${p.name} (${p.code})`" :value="p.id" />
          </el-select>
        </el-form-item>
        <el-form-item v-if="editingUserId" label="账号启用状态">
          <el-switch v-model="userForm.is_active" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="userDialog = false">取消</el-button>
        <el-button type="primary" :loading="savingUser" @click="submitUser">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.models-kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

@media (max-width: 1020px) {
  .models-kpi-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

.sub-panel {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 16px;
  background: var(--bg-surface);
}

.sub-panel-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}

.sandbox-panel-title {
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--text-strong);
}

.sandbox-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

@media (max-width: 1080px) {
  .sandbox-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

.sandbox-stat {
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: #fafbfd;
}

.sandbox-label {
  font-size: 12px;
  color: var(--text-muted);
}

.sandbox-val {
  margin-top: 4px;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
  word-break: break-all;
}

.routes-grid {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.route-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: #fafbfd;
  flex-wrap: wrap;
}

.route-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
}

.route-desc {
  margin-top: 2px;
  font-size: 12px;
  color: var(--text-muted);
}

.usage-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}

@media (max-width: 1040px) {
  .usage-grid {
    grid-template-columns: 1fr;
  }
}

.skills-layout {
  display: grid;
  grid-template-columns: 280px minmax(0, 1fr);
  gap: 16px;
  align-items: start;
}

@media (max-width: 980px) {
  .skills-layout {
    grid-template-columns: 1fr;
  }
}

.skills-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.skill-item {
  width: 100%;
  text-align: left;
  padding: 12px 14px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: var(--bg-surface);
  cursor: pointer;
}

.skill-item:hover {
  border-color: var(--primary-border);
  background: var(--bg-hover);
}

.skill-item.active {
  border-color: var(--primary);
  background: var(--primary-soft);
}

.skill-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
}

.skill-desc {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.45;
}

.skill-editor-pane {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 16px;
  background: var(--bg-surface);
}

.two-col {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0 12px;
}

.form-tip {
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.5;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  background: var(--bg-subtle);
}

.provider-key-card {
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: #fafbfd;
  margin-bottom: 10px;
}

.provider-key-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
</style>

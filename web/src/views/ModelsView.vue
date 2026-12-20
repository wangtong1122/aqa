<script setup lang="ts">
import WorkspacePanel from '@/components/WorkspacePanel.vue'
import { useMedia } from '@/utils/useMedia'
import { chartColor } from '@/utils/theme'
import { Settings, Network, Layers, Diamond, Hexagon, Triangle, Ellipsis, ChevronDown, ChevronUp } from '@lucide/vue'
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  Box,
  Check,
  CircleCheck,
  CircleClose,
  Delete,
  Edit,
  InfoFilled,
  Plus,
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
const compactTable = useMedia('(max-width: 959px)')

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
  'vision',
  'failure_triage',
  'exploration',
  'ai_login',
] as const
const showAllRoutes = ref(false)
const visibleRoutes = computed(() => showAllRoutes.value ? routeKeys : routeKeys.slice(0, 6))
const modelIcons = [Diamond, Triangle, Hexagon, Box]
const modelTones = ['mint', 'sky', 'lavender', 'lemon']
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
  type: 'openai',
  upstream_model: '',
  upstream_url: '',
  api_key: '',
  api_key_env: '',
  clear_api_key: false,
  hasSavedKey: false,
  enable_thinking: false,
  supports_vision: false,
})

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

async function loadModels(preserveDraft = false) {
  loading.value = true
  try {
    const [res, rt] = await Promise.all([
      modelsApi.get(),
      runtimeApi.status().catch(() => null),
    ])
    runtimeStatus.value = rt
    for (const key of routeKeys) {
      const draft = routesForm[key]
      const changed = draft !== (config.value?.routes?.[key] || '')
      if (!preserveDraft || !changed || (draft && !res.models[draft])) routesForm[key] = res.routes?.[key] || ''
    }
    config.value = res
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

const refreshLabel = computed(() => {
  if (activeTab.value === 'evaluations') return undefined
  return activeTab.value === 'usage' ? '刷新用量' : '刷新状态'
})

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
const typeLabels: Record<string, string> = {
  cangqiong: '苍穹',
  openai: 'OpenAI 兼容',
  anthropic: 'Anthropic 原生',
}

function modelType(model: ModelDef) {
  return config.value?.providers[model.provider]?.type || (model.protocol === 'anthropic_messages' ? 'anthropic' : 'openai')
}

const modelRows = computed(() =>
  Object.entries(config.value?.models || {}).map(([alias, raw]) => ({ ...raw, alias, type: modelType(raw), raw }))
)
const activeTypes = computed(() => [...new Set(modelRows.value.map(row => row.type))])
const editingModel = computed(() => config.value?.models[editingModelAlias.value])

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
    legend: { top: 0, textStyle: { fontSize: 12, color: chartColor('text') } },
    grid: { left: 110, right: 24, top: 38, bottom: 26 },
    xAxis: {
      type: 'value',
      axisLabel: { fontSize: 12, color: chartColor('text-muted') },
      splitLine: { lineStyle: { color: chartColor('border-subtle') } },
    },
    yAxis: {
      type: 'category',
      data: usageRows.value.map((r) => r.alias),
      axisLabel: { fontSize: 12, color: chartColor('text') },
    },
    series: [
      {
        name: '输入量',
        type: 'bar',
        stack: 'tokens',
        barMaxWidth: 22,
        itemStyle: { color: chartColor('chart-line') },
        data: usageRows.value.map((r) => r.input_tokens),
      },
      {
        name: '输出量',
        type: 'bar',
        stack: 'tokens',
        barMaxWidth: 22,
        itemStyle: { color: chartColor('lavender-ink'), borderRadius: [0, 4, 4, 0] },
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

function resetModelKey() {
  const saved = editingModel.value
  const sameType = saved && modelType(saved) === modelForm.type && modelForm.type !== 'cangqiong'
  modelForm.api_key = ''
  modelForm.api_key_env = sameType ? saved.api_key_env || '' : ''
  modelForm.clear_api_key = false
  modelForm.hasSavedKey = Boolean(sameType && saved.has_api_key)
}

function openModelDialog(row?: { alias: string; raw: ModelDef }) {
  editingModelAlias.value = row?.alias || ''
  modelForm.alias = row?.alias || ''
  modelForm.type = row ? modelType(row.raw) : 'openai'
  resetModelKey()
  modelForm.upstream_model = row?.raw.upstream_model || ''
  modelForm.upstream_url = row?.raw.upstream_url || ''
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
  if (!editingModelAlias.value && config.value?.models[alias]) {
    ElMessage.warning('模型名称已存在，请使用其他名称')
    return
  }
  savingModel.value = true
  try {
    const saved = editingModel.value
    // 编辑同类型模型时保留自定义供应商标识，切换类型时再选用对应的默认供应商。
    const provider = saved && modelType(saved) === modelForm.type
      ? saved.provider
      : modelForm.type === 'cangqiong' ? 'cangqiong' : modelForm.type === 'anthropic' ? 'local-anthropic' : 'local-openai'
    const nextModels: Record<string, Record<string, unknown>> = { ...config.value?.models }
    nextModels[alias] = {
      provider,
      protocol: modelForm.type === 'anthropic' ? 'anthropic_messages' : 'openai_chat',
      upstream_model: modelForm.upstream_model.trim(),
      upstream_url: modelForm.upstream_url.trim(),
      enable_thinking: modelForm.enable_thinking,
      supports_vision: modelForm.supports_vision,
      ...(modelForm.type !== 'cangqiong' && {
        api_key_env: modelForm.api_key_env.trim(),
        api_key: modelForm.api_key.trim(),
        clear_api_key: modelForm.clear_api_key,
      }),
    }
    // 单个模型的保存只携带已生效的分配，服务端会清除已删除的别名。
    await modelsApi.update({ routes: config.value?.routes || {}, models: nextModels })
    // 连通性结果对应保存前的地址和配置，更新后需要重新测试。
    delete testResultMap.value[alias]
    modelDialog.value = false
    ElMessage.success(`模型「${alias}」已保存并热生效`)
    await loadModels(true)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存模型失败')
  } finally {
    savingModel.value = false
  }
}

async function deleteModel(alias: string) {
  try {
    await ElMessageBox.confirm(`确认删除模型配置「${alias}」？`, '删除模型', { type: 'warning' })
    const nextModels: Record<string, Record<string, unknown>> = { ...(config.value?.models || {}) }
    delete nextModels[alias]
    // 单个模型的保存只携带已生效的分配，服务端会清除已删除的别名。
    await modelsApi.update({ routes: config.value?.routes || {}, models: nextModels })
    delete testResultMap.value[alias]
    ElMessage.success(`已删除模型「${alias}」`)
    await loadModels(true)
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

</script>

<template>
  <div v-loading="loading && activeTab === 'models'" class="page-wrap">
    <WorkspacePanel
      title="AI 模型与系统设置"
      :icon="Settings"
      :refresh-label="refreshLabel"
      @refresh="refreshTab"
    >
      <div class="workspace-tabs settings">
        <el-tabs v-model="activeTab">
          <!-- Tab 1: AI 模型与运行环境 -->
          <el-tab-pane label="模型配置" name="models" lazy>
            <template v-if="config">
              <!-- 各环节使用模型 -->
              <section class="sub-panel" style="margin-bottom: 16px">
                <div class="sub-panel-header">
                  <h2 class="panel-title"><span class="icon-tile tone-mint"><Network /></span>模型分配</h2>
                  <el-button v-if="isAdmin" type="primary" :icon="Check" :loading="saving" @click="saveRoutes">
                    保存分配
                  </el-button>
                </div>
                <div class="routes-grid">
                  <div v-for="key in visibleRoutes" :key="key" class="route-card">
                    <el-tooltip :content="ROUTE_KEY_LABELS[key].desc" placement="top">
                      <label class="route-title" :for="'model-' + key">{{ ROUTE_KEY_LABELS[key].label }}</label>
                    </el-tooltip>
                    <el-select :id="'model-' + key" v-model="routesForm[key]" :disabled="!isAdmin" clearable
                      :placeholder="key === 'default' ? '选择默认模型' : '沿用默认模型'">
                      <template v-if="routesForm[key]" #prefix>
                        <component :is="modelIcons[modelAliases.indexOf(routesForm[key]) % 4]" :size="18" />
                      </template>
                      <el-option v-for="alias in modelAliases" :key="alias" :label="alias" :value="alias" />
                    </el-select>
                  </div>
                </div>
                <el-button class="expand-routes" link type="primary" :aria-expanded="showAllRoutes" @click="showAllRoutes = !showAllRoutes">
                  {{ showAllRoutes ? '收起更多环节' : '展开更多环节' }}
                  <ChevronUp v-if="showAllRoutes" :size="16" /><ChevronDown v-else :size="16" />
                </el-button>
              </section>

              <!-- 已配置模型清单（支持新增/编辑/删除与测通） -->
              <section class="sub-panel" style="margin-bottom: 16px">
                <div class="sub-panel-header">
                  <h2 class="panel-title">
                    <span class="icon-tile tone-mint"><Layers /></span>可用模型
                    <span class="status-pill" :class="config.proxy_healthy ? 'pill-success' : 'pill-warning'">
                      <span class="status-dot" />{{ config.proxy_healthy ? '代理在线' : '代理未连接' }}
                    </span>
                  </h2>
                  <el-button v-if="isAdmin" :icon="Plus" @click="openModelDialog()">新增模型</el-button>
                </div>
                <el-table :data="modelRows" empty-text="尚未配置模型，请管理员先添加模型">
                  <el-table-column v-if="compactTable" type="expand" width="36">
                    <template #default="{ row }">
                      <div class="row-detail">
                        {{ typeLabels[row.type] || row.type }} · {{ row.upstream_model }}<br />
                        深度推理{{ row.enable_thinking ? '开启' : '关闭' }} · {{ row.supports_vision ? '支持原生识图' : '纯文本' }}
                        <div v-if="isAdmin" class="filter-group">
                          <el-button link type="primary" :loading="testingAlias === row.alias" @click="handlePingModel(row.alias)">测连通</el-button>
                          <el-button link type="primary" @click="openModelDialog(row)">编辑</el-button>
                          <el-button link type="danger" @click="deleteModel(row.alias)">删除</el-button>
                        </div>
                      </div>
                    </template>
                  </el-table-column>
                  <el-table-column prop="alias" label="模型名称" :min-width="compactTable ? 128 : 190">
                    <template #default="{ row, $index }">
                      <el-tooltip placement="top">
                        <template #content>
                          {{ row.upstream_model }} ·
                          {{ row.type === 'cangqiong' ? 'AppID 自动鉴权' : row.has_api_key ? 'API Key 已配置' : row.api_key_env ? '环境变量已配置' : '未配置凭据' }}
                        </template>
                        <span class="model-name">
                          <span class="icon-tile" :class="'tone-' + modelTones[$index % 4]">
                            <component :is="modelIcons[$index % 4]" :size="17" />
                          </span>
                          {{ row.alias }}
                        </span>
                      </el-tooltip>
                    </template>
                  </el-table-column>
                  <el-table-column v-if="!compactTable" label="模型类型" width="135">
                    <template #default="{ row }">{{ typeLabels[row.type] || row.type }}</template>
                  </el-table-column>
                  <el-table-column v-if="!compactTable" label="深度推理" width="90" align="center">
                    <template #default="{ row }">
                      <span class="status-pill" :class="row.enable_thinking ? 'pill-primary' : 'pill-muted'">
                        {{ row.enable_thinking ? '开启' : '关闭' }}
                      </span>
                    </template>
                  </el-table-column>
                  <el-table-column v-if="!compactTable" label="原生识图" width="110" align="center">
                    <template #default="{ row }">
                      <span class="status-pill" :class="row.supports_vision ? 'pill-success' : 'pill-muted'">
                        {{ row.supports_vision ? '支持直读' : '纯文本' }}
                      </span>
                    </template>
                  </el-table-column>
                  <el-table-column label="连通状态" :width="compactTable ? 120 : 140" align="center">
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
                  <el-table-column v-if="isAdmin && !compactTable" label="操作" width="196" align="right">
                    <template #default="{ row }">
                      <el-button link type="primary" :loading="testingAlias === row.alias" @click="handlePingModel(row.alias)">测连通</el-button>
                      <el-button link type="primary" @click="openModelDialog(row)">编辑</el-button>
                      <el-dropdown trigger="click" style="margin-left: 12px">
                        <el-button link :icon="Ellipsis" aria-label="更多模型操作" />
                        <template #dropdown>
                          <el-dropdown-menu><el-dropdown-item :icon="Delete" @click="deleteModel(row.alias)">删除模型</el-dropdown-item></el-dropdown-menu>
                        </template>
                      </el-dropdown>
                    </template>
                  </el-table-column>
                </el-table>
              </section>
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
                  <div class="kpi-label">已接入模型类型</div>
                  <div class="kpi-value num">{{ activeTypes.length }}</div>
                  <div class="kpi-sub">
                    <el-tag v-for="type in activeTypes" :key="type" size="small" effect="plain" type="info">
                      {{ typeLabels[type] || type }}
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
          <el-tab-pane label="AI 测试规范" name="skills" lazy>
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
          <el-tab-pane label="团队账号" name="users" lazy>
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
    </WorkspacePanel>

    <!-- 新增/编辑模型弹窗 -->
    <el-dialog v-model="modelDialog" :title="editingModelAlias ? '编辑模型配置' : '新增模型配置'" width="var(--dialog-form)" destroy-on-close>
      <el-form label-position="top">
        <div class="two-col">
          <el-form-item label="模型名称（自定义别名）" required>
            <el-input v-model="modelForm.alias" :disabled="Boolean(editingModelAlias)" placeholder="例如 deepseek-v3 或 qwen-max" />
          </el-form-item>
          <el-form-item label="模型类型" required>
            <el-select v-model="modelForm.type" aria-label="模型类型" @change="resetModelKey">
              <el-option label="苍穹" value="cangqiong" />
              <el-option label="OpenAI 兼容" value="openai" />
              <el-option v-if="editingModel && modelType(editingModel) === 'anthropic'" label="Anthropic 原生" value="anthropic" />
            </el-select>
          </el-form-item>
        </div>
        <el-form-item label="实际模型标识" required>
          <el-input v-model="modelForm.upstream_model" placeholder="例如 GLM-5.1 / gpt-4o / qwen-max" />
        </el-form-item>
        <el-form-item label="模型接口地址" required>
          <el-input v-model="modelForm.upstream_url" placeholder="例如 https://api.openai.com/v1/chat/completions" />
        </el-form-item>
        <template v-if="modelForm.type !== 'cangqiong'">
          <el-form-item label="API Key">
            <el-input v-model="modelForm.api_key" type="password" show-password autocomplete="new-password"
              :disabled="modelForm.clear_api_key"
              :placeholder="modelForm.hasSavedKey ? '已配置，留空保留原密钥' : '输入此模型的 API Key'" />
            <el-checkbox v-if="modelForm.hasSavedKey" v-model="modelForm.clear_api_key"
              @change="modelForm.api_key = ''">清除此模型的 API Key</el-checkbox>
          </el-form-item>
          <el-form-item label="API Key 环境变量名（可选）">
            <el-input v-model="modelForm.api_key_env" placeholder="未保存 API Key 时使用，例如 DEEPSEEK_API_KEY" />
          </el-form-item>
        </template>
        <div class="two-col">
          <el-form-item label="深度推理">
            <el-switch v-model="modelForm.enable_thinking" />
          </el-form-item>
          <el-form-item label="原生识图">
            <template #label>
              原生识图
              <el-tooltip content="开启后，截图和原型图会直接发送给此模型。纯文本模型请关闭此项，系统会调用图片识别工具。" placement="top">
                <el-icon tabindex="0" aria-label="原生识图说明"><InfoFilled /></el-icon>
              </el-tooltip>
            </template>
            <el-switch v-model="modelForm.supports_vision" />
          </el-form-item>
        </div>
        <div class="form-tip">
          {{ modelForm.type === 'cangqiong' ? '苍穹由代理使用固定 AppID 自动鉴权。' : 'API Key 按模型加密保存。' }}保存后可点击「测连通」检查连接。
        </div>
      </el-form>
      <template #footer>
        <el-button @click="modelDialog = false">取消</el-button>
        <el-button type="primary" :loading="savingModel" @click="submitModel">保存模型</el-button>
      </template>
    </el-dialog>

    <!-- 新增/编辑团队账号弹窗 -->
    <el-dialog v-model="userDialog" :title="editingUserId ? '编辑团队账号' : '新增团队账号'" width="var(--dialog-short)" destroy-on-close>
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
  min-width: 0;
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: var(--gutter);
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
  background: var(--bg-subtle);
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

.settings { min-width: 0; }
.settings > :deep(.el-tabs > .el-tabs__content > .el-tab-pane:not(#pane-models)) {
  padding-top: 4px;
}
.routes-grid { display: grid; grid-template-columns: repeat(3,minmax(0,1fr)); gap: 18px 28px; }
.route-title { display: block; font-size: 14px; font-weight: 600; margin-bottom: 7px; }
.route-card :deep(.el-select__prefix) { color: var(--primary-hover); }
.expand-routes { margin-top: 18px; }
.model-name { display: inline-flex; align-items: center; gap: 10px; font-weight: 600; }
.model-name .icon-tile { width: 30px; height: 30px; border-radius: var(--radius-sm); }
@media (max-width: 959px) {
  .routes-grid { grid-template-columns: repeat(2,minmax(0,1fr)); gap: 14px; }
}
@media (max-width: 600px) {
  .model-name .icon-tile { display: none; }
  .routes-grid, .models-kpi-grid, .sandbox-grid { grid-template-columns: minmax(0,1fr); }
}

.usage-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}

@media (max-width: 1040px) {
  .usage-grid {
    grid-template-columns: minmax(0, 1fr);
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
  border-radius: var(--radius-lg);
  padding: var(--gutter);
  background: var(--bg-surface);
}


.form-tip {
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.5;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  background: var(--bg-subtle);
}
</style>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  Box,
  Check,
  CircleClose,
  Close,
  Compass,
  CopyDocument,
  Cpu,
  DataAnalysis,
  Delete,
  Document,
  Files,
  FolderOpened,
  List,
  Loading,
  MagicStick,
  Operation,
  Refresh,
  Timer,
  Warning,
  WarningFilled,
} from '@element-plus/icons-vue'
import { tasksApi } from '@/api'
import { ApiError, request, subscribeTaskStream } from '@/api/client'
import TaskStatusEntry from '@/components/TaskStatusEntry.vue'
import MarkdownViewer from '@/components/MarkdownViewer.vue'
import { useAppStore } from '@/stores/app'
import type {
  AgentTaskItem,
  AgentTelemetry,
  AutopilotStageItem,
  AutopilotStageStatus,
  ContextManifestSummary,
  TaskEventItem,
  TaskScope,
} from '@/types/api'
import {
  GATE_DECISION_MAP,
  WORKFLOW_LABELS,
  formatBytes,
  formatNumber,
  formatTime,
  normalizeWorkflow,
} from '@/utils/labels'

interface CoverageDocItem {
  id?: string
  doc_ref?: string
  title?: string
  category?: string
}

interface CoverageRuleItem {
  id?: string
  code?: string
  title?: string
  module?: string
  category?: string
}

interface CoverageShardingInfo {
  enabled?: boolean
  mode?: string
  shards_total?: number
  shards_completed?: number
  dedupe?: {
    merged_duplicates?: number
    skipped_duplicates?: number
  }
}

interface TaskCoverageInfo {
  mode?: string
  docs_total?: number
  docs_covered?: number
  docs_coverage_percent?: number
  uncovered_docs?: CoverageDocItem[]
  rules_total?: number
  rules_covered?: number
  rules_coverage_percent?: number
  uncovered_rules?: CoverageRuleItem[]
  gap_fill_rounds?: number
  gap_fill_added_cases?: number
  gap_fill_added_rules?: number
  rules_created?: number
  rules_updated?: number
  sharding?: CoverageShardingInfo
}

const props = withDefaults(
  defineProps<{
    projectId: string
    versionId?: string
    scope: TaskScope
    title?: string
    fixedTaskId?: string
  }>(),
  {
    versionId: '',
    title: 'AI 任务与智能体运行工作台',
    fixedTaskId: '',
  }
)

const emit = defineEmits<{
  'task-completed': [task: AgentTaskItem]
  'task-progress': [event: TaskEventItem]
}>()

const router = useRouter()
const store = useAppStore()

const loadingList = ref(false)
const loadingDetail = ref(false)
const tasks = ref<AgentTaskItem[]>([])
const activeTaskId = ref('')
const activeTask = ref<AgentTaskItem | null>(null)
const taskEvents = ref<TaskEventItem[]>([])
const tracking = ref<'idle' | 'live' | 'polling' | 'retrying'>('idle')
const drawerOpen = ref(false)
const listError = ref('')
const detailError = ref('')
const scopeReady = computed(() => Boolean(props.fixedTaskId || (
  props.projectId && (props.versionId || ['rules', 'autopilot'].includes(props.scope))
)))
const statusFilter = ref<'all' | 'running' | 'completed' | 'error'>('all')
const activeInspectorTab = ref<'trace' | 'context' | 'summary'>('trace')
const eventCategory = ref<'all' | 'llm' | 'tools' | 'milestones'>('all')
const autoFollow = ref(true)
const cancelling = ref(false)
const cleaning = ref(false)
const deletingId = ref('')
const expandedEvents = ref<Record<number, boolean>>({})
const timelineRef = ref<HTMLElement | null>(null)
const nowTick = ref(Date.now())

let stopSse: (() => void) | null = null
let pollTimer: number | null = null
let clockTimer: number | null = null
let progressThrottleTimer: number | null = null
let selectionSeq = 0
let loadSeq = 0

const PROGRESS_EVENT_TYPES = new Set([
  'rule_created',
  'cases_saved',
  'review_submitted',
  'script_saved',
  'case_result',
  'defect_created',
  'spec_conflict_reported',
  'step',
  'defect_found',
  'case_proposed',
  'triage_submitted',
  'autopilot_stage',
  'report_generated',
  'kb_sharding_completed',
  'kb_shard_completed',
  'kb_coverage_updated',
  'kb_gap_fill_completed',
  'kb_gap_fill_round_completed',
  'kb_coverage_completed',
])

const DEFAULT_AUTOPILOT_STAGES: AutopilotStageItem[] = [
  { key: 'context_warmup', label: '准备项目代码和数据库资料', status: 'pending' },
  { key: 'rule_extraction', label: '整理业务规则和各端之间的交互要求', status: 'pending' },
  { key: 'case_design', label: '生成测试用例并补充遗漏的场景', status: 'pending' },
  { key: 'case_review_and_lock', label: '评审和修改用例，锁定预期结果', status: 'pending' },
  { key: 'script_generation', label: '生成脚本并检查语法', status: 'pending' },
  { key: 'test_execution', label: '运行测试，分析失败原因并尝试修复脚本', status: 'pending' },
  { key: 'exploration_and_report', label: '以不同角色探索页面并生成测试报告', status: 'pending' },
]

function stopStream() {
  // 关闭流不会取消已经发出的详情请求。推进序号，让旧请求和排队中的回调同时失效。
  selectionSeq++
  stopSse?.()
  stopSse = null
  if (pollTimer !== null) window.clearTimeout(pollTimer)
  if (progressThrottleTimer !== null) window.clearTimeout(progressThrottleTimer)
  pollTimer = progressThrottleTimer = null
  tracking.value = 'idle'
}

function clearSelection() {
  stopStream()
  detailError.value = ''
  activeTaskId.value = ''
  activeTask.value = null
  taskEvents.value = []
  loadingDetail.value = false
  ensureClock()
}

function pending(status?: string) {
  return status === 'running' || status === 'queued'
}

function ensureClock() {
  if (pending(activeTask.value?.status)) {
    nowTick.value = Date.now()
    if (clockTimer === null) {
      clockTimer = window.setInterval(() => {
        nowTick.value = Date.now()
      }, 1000)
    }
  } else if (clockTimer !== null) {
    window.clearInterval(clockTimer)
    clockTimer = null
  }
}

onBeforeUnmount(() => {
  loadSeq++
  clearSelection()
  if (copyResetTimer !== null) {
    window.clearTimeout(copyResetTimer)
    copyResetTimer = null
  }
})

function triggerProgressEmit(ev: TaskEventItem) {
  if (!PROGRESS_EVENT_TYPES.has(ev.type)) return
  if (progressThrottleTimer !== null) return
  progressThrottleTimer = window.setTimeout(() => {
    progressThrottleTimer = null
    emit('task-progress', ev)
  }, 700)
}

function scrollToBottom() {
  if (!drawerOpen.value || !autoFollow.value) return
  void nextTick(() => {
    const el = timelineRef.value
    if (el) {
      el.scrollTop = el.scrollHeight
    }
  })
}

function showDetail(task: AgentTaskItem) {
  activeTask.value = task
  taskEvents.value = [...(task.events || [])]
  const item = tasks.value.find(t => t.id === task.id)
  if (item) item.status = task.status
  ensureClock()
  scrollToBottom()
}

function notifyCompletion(task: AgentTaskItem) {
  store.notifyTaskCompleted()
  emit('task-completed', task)
}

function finishTask(task: AgentTaskItem) {
  stopStream()
  notifyCompletion(task)
  if (!props.fixedTaskId) void loadScopedTasks(!drawerOpen.value)
}

async function selectAndWatchTask(taskId: string, notifyIfFinished = false): Promise<void> {
  if (!taskId) return
  clearSelection()
  const seq = selectionSeq
  activeTaskId.value = taskId
  expandedEvents.value = {}
  loadingDetail.value = true

  // 中断只表示连接已关闭。只有详情确认任务已结束时才通知业务页面。
  async function checkStatus() {
    if (seq !== selectionSeq) return
    try {
      const task = await tasksApi.get(taskId)
      if (seq !== selectionSeq) return
      showDetail(task)
      if (!pending(task.status)) return finishTask(task)
      tracking.value = 'polling'
    } catch (error) {
      if (seq !== selectionSeq) return
      if (error instanceof ApiError && [401, 403, 404].includes(error.status)) {
        clearSelection()
        detailError.value = error.message
        ElMessage.warning(error.message)
        return
      }
      tracking.value = 'retrying'
    }
    pollTimer = window.setTimeout(checkStatus, 2500)
  }

  try {
    const task = await tasksApi.get(taskId)
    if (seq !== selectionSeq) return
    showDetail(task)
    // 浏览历史任务时无需再次通知业务页面。刚提交的任务可能在首次查询前就已完成，需要补发通知。
    if (!pending(task.status)) {
      loadingDetail.value = false
      if (notifyIfFinished) finishTask(task)
      return
    }
    tracking.value = 'live'
    stopSse = subscribeTaskStream(taskId, {
      cursor: task.event_cursor,
      onEvent: (ev) => {
        if (seq !== selectionSeq) return
        // 排队转运行属于状态同步，只更新列表和详情，避免把临时状态当成持久化的业务事件。
        if (ev.type === 'task_status' && ev.status) {
          if (activeTask.value) activeTask.value.status = ev.status
          const item = tasks.value.find(t => t.id === taskId)
          if (item) item.status = ev.status
          return
        }
        taskEvents.value.push(ev)
        triggerProgressEmit(ev)
        scrollToBottom()
      },
      onDone: checkStatus,
      onError: checkStatus,
    })
  } catch (error) {
    if (seq !== selectionSeq) return
    detailError.value = error instanceof Error ? error.message : '无法加载任务详情，请刷新重试'
    ElMessage.error(detailError.value)
  } finally {
    if (seq === selectionSeq) loadingDetail.value = false
  }
}

async function loadScopedTasks(autoSelect = true): Promise<void> {
  const seq = ++loadSeq
  if (props.fixedTaskId) {
    await selectAndWatchTask(props.fixedTaskId)
    return
  }
  if (!scopeReady.value) return
  loadingList.value = true
  try {
    // 由接口统一判断项目、基线和子版本的范围。
    const list = await tasksApi.list({
      project_id: props.projectId,
      version_id: props.versionId || undefined,
      scope: props.scope,
      limit: 40,
    })
    if (seq !== loadSeq) return
    listError.value = ''
    // 查看历史、或同时有多个任务时，未订阅的任务也可能结束。合并为一次业务刷新。
    const previous = new Set(tasks.value.filter(t => pending(t.status) && t.id !== activeTaskId.value).map(t => t.id))
    const finished = list.find(t => previous.has(t.id) && !pending(t.status))
    tasks.value = list
    if (finished) notifyCompletion(finished)
    if (!autoSelect) return
    // 抽屉内保留用户选择，关闭时只订阅进行中的任务，历史详情按需读取。
    const selected = drawerOpen.value && list.find(t => t.id === activeTaskId.value)
    const target = selected || currentTask.value
    if (!target || (!drawerOpen.value && !pending(target.status))) clearSelection()
    else if (target.id !== activeTaskId.value || tracking.value === 'idle') {
      await selectAndWatchTask(target.id, pending(target.status))
    }
  } catch (error) {
    if (seq !== loadSeq) return
    listError.value = error instanceof Error ? error.message : '无法加载任务列表，请刷新重试'
    ElMessage.error(listError.value)
  } finally {
    if (seq === loadSeq) loadingList.value = false
  }
}

async function watchTask(taskId: string): Promise<void> {
  activeInspectorTab.value = 'trace'
  statusFilter.value = 'all'
  await Promise.all([selectAndWatchTask(taskId, true), !props.fixedTaskId && loadScopedTasks(false)])
}

async function refreshTasks(): Promise<void> {
  await loadScopedTasks(true)
}

defineExpose({ watchTask, refreshTasks })

// ---- 计算属性：列表、运行状态、6 维智能体遥测
const pendingCount = computed(() => tasks.value.filter((t) => pending(t.status)).length)
const queuedCount = computed(() => tasks.value.filter(t => t.status === 'queued').length)
const pendingLabel = computed(() => {
  const running = pendingCount.value - queuedCount.value
  return [running && `${running} 个运行中`, queuedCount.value && `${queuedCount.value} 个排队中`].filter(Boolean).join(' · ')
})

const visibleTasks = computed(() => {
  if (statusFilter.value === 'all') return tasks.value
  if (statusFilter.value === 'running') return tasks.value.filter((t) => pending(t.status))
  if (statusFilter.value === 'completed') return tasks.value.filter((t) => t.status === 'completed')
  return tasks.value.filter((t) => t.status === 'failed' || t.status === 'cancelled')
})

const finishedIds = computed(() => visibleTasks.value.filter(t => !pending(t.status)).map(t => t.id))

// 列表按启动时间倒序排列。查看历史记录不会改变标题栏的任务范围。
const currentTask = computed(() => {
  if (props.fixedTaskId) return activeTask.value
  return tasks.value.find(t => t.status === 'running')
    || tasks.value.find(t => t.status === 'queued')
    || tasks.value[0]
})

const isFullAutoTask = computed(() => normalizeWorkflow(activeTask.value?.workflow) === 'full_auto')

const autopilotStages = computed<AutopilotStageItem[]>(() => {
  if (!isFullAutoTask.value) return []
  let eventStages: AutopilotStageItem[] | null = null
  for (let i = taskEvents.value.length - 1; i >= 0; i -= 1) {
    const ev = taskEvents.value[i]
    if (ev.type === 'autopilot_stage' && Array.isArray(ev.data?.stages) && ev.data.stages.length > 0) {
      eventStages = ev.data.stages as AutopilotStageItem[]
      break
    }
  }
  const resStages =
    Array.isArray(activeTask.value?.result?.stages) && activeTask.value.result.stages.length > 0
      ? (activeTask.value.result.stages as AutopilotStageItem[])
      : null

  // 运行中以最新阶段事件为准。结束后优先展示持久化结果，避免有限的事件窗口遗漏最后一次更新。
  if (!pending(activeTask.value?.status) && resStages) {
    return resStages
  }
  return eventStages || resStages || DEFAULT_AUTOPILOT_STAGES
})

const resumeBusy = ref(false)

async function resumeStage(stage: number, reportOnly = false) {
  const task = activeTask.value
  if (!task || resumeBusy.value) return
  resumeBusy.value = true
  try {
    await ElMessageBox.confirm(reportOnly
      ? '沿用原批次的执行清单生成新报告，跳过浏览器探索和业务请求。'
      : '将创建新任务，沿用原范围和环境。从所选阶段开始可能再次新增用例、操作业务数据或点击页面。',
      reportOnly ? '仅生成报告' : `从第 ${stage} 阶段续跑`)
    const result = await request<{ task_id: string }>(`/projects/${task.project_id}/autopilot/${task.id}/resume`, {
      method: 'POST', body: { from_stage: stage, confirm_effects: !reportOnly, report_only: reportOnly },
    })
    await watchTask(result.task_id)
  } catch (error) {
    if (error instanceof Error) ElMessage.error(error.message)
  } finally {
    resumeBusy.value = false
  }
}

const autopilotProgress = computed(() => {
  const stages = autopilotStages.value
  const total = stages.length || 7
  const doneCount = stages.filter((s) => s.status === 'completed' || s.status === 'skipped' || s.status === 'warning').length
  const failedCount = stages.filter((s) => s.status === 'failed').length
  const runningIdx = stages.findIndex((s) => s.status === 'running')
  const runningStage = runningIdx >= 0 ? stages[runningIdx] : null
  let percent = 0
  if (activeTask.value?.status === 'completed') {
    percent = 100
  } else {
    // 运行中的阶段只折算为部分进度，百分比是阶段估算值，不能用来判断任务是否已结束。
    const progressUnits = doneCount + failedCount + (runningStage ? 0.45 : 0)
    percent = Math.min(100, Math.round((progressUnits / Math.max(1, total)) * 100))
  }
  return {
    total,
    doneCount,
    failedCount,
    runningStage,
    runningIndex: runningIdx >= 0 ? runningIdx + 1 : 0,
    percent,
  }
})

const autopilotReportMeta = computed(() => {
  if (!isFullAutoTask.value) return null
  for (let i = taskEvents.value.length - 1; i >= 0; i -= 1) {
    const ev = taskEvents.value[i]
    if (ev.type === 'report_generated' && ev.data) {
      const decision = String(ev.data.gate_decision || '')
      return {
        reportId: String(ev.data.report_id || ''),
        qualityScore: typeof ev.data.quality_score === 'number' ? ev.data.quality_score : null,
        gateDecision: decision,
        gateMeta: decision ? GATE_DECISION_MAP[decision] || null : null,
      }
    }
  }
  const reportId = activeTask.value?.result?.report_id
  const resGate = String(activeTask.value?.result?.gate_decision || '')
  const resScore = typeof activeTask.value?.result?.quality_score === 'number' ? activeTask.value.result.quality_score : null
  if (reportId || resGate) {
    return {
      reportId: String(reportId || ''),
      qualityScore: resScore,
      gateDecision: resGate,
      gateMeta: resGate ? GATE_DECISION_MAP[resGate] || null : null,
    }
  }
  return null
})

const autopilotScopeMeta = computed(() => {
  if (!isFullAutoTask.value || !activeTask.value) return null
  const res = activeTask.value.result
  const sc = res?.scope_completion
  const isPartial = res?.scope_level === 'partial'
  const ttfr = typeof res?.ttfr_ms === 'number' ? res.ttfr_ms : null
  const exhausted = Boolean(res?.budget_exhausted)
  return { sc, isPartial, ttfr, exhausted }
})

function autopilotStageMeta(status?: AutopilotStageStatus | string): { label: string; pill: string; cardClass: string } {
  switch (status) {
    case 'running':
      return { label: '进行中', pill: 'pill-primary', cardClass: 'stage-running' }
    case 'completed':
      return { label: '已完成', pill: 'pill-success', cardClass: 'stage-completed' }
    case 'skipped':
      return { label: '已跳过', pill: 'pill-muted', cardClass: 'stage-skipped' }
    case 'warning':
      return { label: '有告警', pill: 'pill-warning', cardClass: 'stage-warning' }
    case 'failed':
      return { label: '失败', pill: 'pill-danger', cardClass: 'stage-failed' }
    default:
      return { label: '等待中', pill: 'pill-muted', cardClass: 'stage-pending' }
  }
}

async function navigateAutopilotTarget(path: string) {
  const task = activeTask.value
  try {
    if (task?.project_id && store.activeProjectId !== task.project_id) {
      await store.selectProject(task.project_id)
    }
    if (task?.version_id && store.activeVersionId !== task.version_id) {
      if (store.versions.some((v) => v.id === task.version_id)) {
        store.selectVersion(task.version_id)
      } else {
        await store.refreshVersions(task.version_id)
      }
    }
  } catch {
    return
  }
  if (task?.version_id && task.version_id !== store.activeVersionId) {
    ElMessage.warning('该任务的版本已不可用，请在项目管理中查看版本目录。')
    return
  }
  await router.push(path)
}

const latestInitEvent = computed(() => {
  for (let i = taskEvents.value.length - 1; i >= 0; i -= 1) {
    if (taskEvents.value[i].type === 'agent_init') return taskEvents.value[i]
  }
  return null
})

const telemetry = computed<AgentTelemetry | null>(() => {
  const res = activeTask.value?.result
  if (res && typeof res === 'object' && res.agent_telemetry && typeof res.agent_telemetry === 'object') {
    return res.agent_telemetry as AgentTelemetry
  }
  return null
})

const taskCoverage = computed<TaskCoverageInfo | null>(() => {
  const res = activeTask.value?.result
  if (!res || typeof res !== 'object') return null
  const cov = (res as Record<string, unknown>).coverage
  if (!cov || typeof cov !== 'object') return null
  return cov as TaskCoverageInfo
})

const isRuleCoverage = computed(() => Boolean(taskCoverage.value?.mode?.startsWith('rules')))

const taskSharding = computed<CoverageShardingInfo | null>(() => {
  const fromCov = taskCoverage.value?.sharding
  if (fromCov && typeof fromCov === 'object') return fromCov
  const res = activeTask.value?.result
  if (!res || typeof res !== 'object') return null
  const fromResult = (res as Record<string, unknown>).sharding
  return fromResult && typeof fromResult === 'object' ? (fromResult as CoverageShardingInfo) : null
})

const coverageUncoveredDocs = computed<CoverageDocItem[]>(() => {
  const list = taskCoverage.value?.uncovered_docs
  return Array.isArray(list) ? list : []
})

const coverageUncoveredRules = computed<CoverageRuleItem[]>(() => {
  const list = taskCoverage.value?.uncovered_rules
  return Array.isArray(list) ? list : []
})

function coveragePercent(value: unknown): number {
  const n = Number(value ?? 0)
  if (!Number.isFinite(n)) return 0
  return Math.max(0, Math.min(100, Math.round(n)))
}

const contextManifest = computed<ContextManifestSummary | null>(() => {
  const fromTel = telemetry.value?.context_manifest
  if (fromTel && typeof fromTel === 'object') return fromTel
  const fromInit = latestInitEvent.value?.data?.context_manifest
  if (fromInit && typeof fromInit === 'object') return fromInit as ContextManifestSummary
  return null
})

function countField(val: unknown): number | undefined {
  if (typeof val === 'number' && Number.isFinite(val)) return val
  if (Array.isArray(val)) return val.length
  return undefined
}

const contextManifestView = computed(() => {
  const m = contextManifest.value
  if (!m) return null

  const repos = (Array.isArray(m.repos) ? m.repos : []).map((r) => {
    if (typeof r === 'string') {
      return { name: r, branch: '', headShort: '', isDirty: false }
    }
    const name = r.name || (r.local_path || r.path || '').split('/').filter(Boolean).pop() || 'repo'
    const headRaw = String(r.head_short || r.head_sha || r.head || r.commit || '')
    return {
      name,
      branch: r.branch || '',
      headShort: headRaw ? headRaw.slice(0, 8) : '',
      isDirty: Boolean(
        r.dirty ||
        r.is_dirty ||
        (typeof r.changed_files_count === 'number' && r.changed_files_count > 0) ||
        (typeof r.dirty_count === 'number' && r.dirty_count > 0)
      ),
    }
  })

  const cm = m.code_map
  const cmRepos = Array.isArray(cm?.repos) ? cm.repos : []
  const backendApis =
    cm?.backend_apis_count ??
    cm?.backend_api_count ??
    cm?.apis_count ??
    countField(cm?.backend_apis) ??
    cmRepos.reduce((acc, r) => acc + (r.backend_apis_count ?? r.backend_api_count ?? r.backend_apis ?? 0), 0)
  const frontendRoutes =
    cm?.frontend_routes_count ??
    cm?.frontend_route_count ??
    cm?.routes_count ??
    countField(cm?.frontend_routes) ??
    cmRepos.reduce((acc, r) => acc + (r.frontend_routes_count ?? r.frontend_route_count ?? r.frontend_routes ?? 0), 0)
  const openApiCount =
    typeof cm?.openapi_count === 'number'
      ? cm.openapi_count
      : Array.isArray(cm?.openapi_specs)
        ? cm.openapi_specs.length
        : typeof cm?.openapi_surfaces === 'number'
          ? cm.openapi_surfaces
          : Array.isArray(cm?.openapi_surfaces)
            ? cm.openapi_surfaces.length
            : Array.isArray(cm?.openapi_files)
              ? cm.openapi_files.length
              : Array.isArray(cm?.openapi)
                ? cm.openapi.length
                : cm?.openapi && typeof cm.openapi === 'object'
                  ? Object.keys(cm.openapi).length
                  : 0

  const databases = (Array.isArray(m.databases) ? m.databases : []).map((d) => {
    if (typeof d === 'string') {
      return { name: d, tableCount: 0, dictCount: 0, dirtyRows: 0, accountMatchesCount: 0 }
    }
    const name = d.name || d.db_name || 'db'
    const tableCount = d.table_count ?? d.tables_count ?? countField(d.tables) ?? 0
    const dictCount =
      d.dictionary_count ?? d.dictionaries_count ?? d.dict_tables_count ?? d.dict_count ?? countField(d.dictionaries) ?? 0
    const dirtyRows =
      d.dirty_rows_total ?? d.dirty_rows ?? d.dirty_rows_count ?? d.dirty_data_count ?? d.dirty_count ?? d.dirty_records ?? 0
    const accountMatchesCount = d.account_matches_count ?? d.account_data_count ?? 0
    return { name, tableCount, dictCount, dirtyRows, accountMatchesCount }
  })

  const totalDbTables =
    Array.isArray(m.valid_db_tables) && m.valid_db_tables.length > 0
      ? m.valid_db_tables.length
      : databases.reduce((acc, d) => acc + d.tableCount, 0)

  const src = {
    ...(m.assets || {}),
    ...(m.counts || {}),
  } as Record<string, unknown>

  const pickCount = (...keys: string[]): number | null => {
    for (const k of keys) {
      const v = src[k]
      if (typeof v === 'number' && Number.isFinite(v)) return v
    }
    return null
  }

  const countDefs: Array<{ label: string; keys: string[] }> = [
    { label: '业务规则', keys: ['rules', 'active_rules', 'business_rules'] },
    { label: '不同端之间的交互规则', keys: ['contracts', 'surface_contracts'] },
    { label: '知识库文档', keys: ['knowledge', 'knowledge_docs'] },
    { label: '需求', keys: ['requirements'] },
    { label: '需求附件', keys: ['requirement_files'] },
    { label: '原型图和文档配图', keys: ['images', 'embedded_images', 'requirement_images'] },
    { label: '测试用例', keys: ['test_cases', 'cases'] },
    { label: '参考脚本', keys: ['reference_scripts', 'passed_scripts'] },
    { label: '历史缺陷', keys: ['defects'] },
    { label: '常见缺陷特征', keys: ['defect_patterns'] },
    { label: '运行证据', keys: ['evidence_runs', 'evidence', 'evidence_files'] },
  ]

  const counts = countDefs
    .map((def) => {
      const val = pickCount(...def.keys)
      return val !== null ? { label: def.label, value: val } : null
    })
    .filter((x): x is { label: string; value: number } => x !== null)

  return {
    repos,
    backendApis,
    frontendRoutes,
    openApiCount,
    databases,
    totalDbTables,
    counts,
    totalFiles: typeof m.total_files === 'number' ? m.total_files : null,
    totalBytes: typeof m.total_bytes === 'number' ? m.total_bytes : null,
    generatedAt: m.generated_at || m.checked_at || '',
  }
})

const liveMetrics = computed(() => {
  const initData = (latestInitEvent.value?.data || {}) as Record<string, unknown>
  const tel = telemetry.value
  const events = taskEvents.value

  // 模型与供应商
  const modelAlias = String(tel?.model_alias || initData.model_alias || activeTask.value?.model || '默认模型')
  const upstreamModel = String(tel?.upstream_model || initData.upstream_model || '')
  const provider = String(tel?.provider || initData.provider || '')
  const protocol = String(tel?.protocol || initData.protocol || '')
  const routeSource = String(initData.route_source || '')

  // 技能与工具清单
  // 主设计、评审、补漏可能挂载不同项目技能，保留每次启动时的实际清单。
  const starts = events.filter(e => e.type === 'agent_init')
  const skills = [...new Set([...(tel?.skills || []), ...starts.flatMap(e =>
    Array.isArray(e.data?.skills) ? e.data.skills.map(String) : []
  )])]
  const preparationMs = starts.reduce((sum, e) => sum + Number(e.data?.preparation_ms || 0), 0)
  const builtinTools = ((initData.builtin_tools as string[]) || []) as string[]
  const mcpTools = ((initData.mcp_tools as string[]) || []) as string[]
  const readRoots = ((initData.read_roots as string[]) || []) as string[]

  // 轮次与活跃子智能体
  let currentTurn = 0
  let maxTurns = Number(initData.max_turns || 0)
  let currentAgentLabel = String(initData.agent_label || '')
  const turnUsageMap = new Map<string, { input: number; output: number; cacheRead: number; cacheCreate: number }>()
  const toolCounts: Record<string, number> = {}
  let guardDenials = 0
  let summaryTokens = { input: 0, output: 0, cacheRead: 0, cacheCreate: 0, total: 0 }
  let hasSummaryUsage = false

  for (const ev of events) {
    const d = (ev.data || {}) as Record<string, unknown>
    if (ev.type === 'sub_agent_start' || ev.type === 'triage_started') {
      currentAgentLabel = String(d.case_code || ev.message || currentAgentLabel)
    }
    if (ev.type === 'agent_init') {
      if (d.max_turns) maxTurns = Number(d.max_turns)
      if (d.agent_label) currentAgentLabel = String(d.agent_label)
    }
    if (ev.type === 'model_turn' || ev.type === 'llm_text' || ev.type === 'tool_call') {
      const t = Number(d.turn || 0)
      if (t > currentTurn) currentTurn = t
      if (d.max_turns) maxTurns = Number(d.max_turns)
      if (d.agent_label) currentAgentLabel = String(d.agent_label)
      const u = d.usage as Record<string, unknown> | undefined
      if (u && t > 0) {
        // 同轮的文本和工具事件可能重复携带用量。按智能体和轮次覆盖写入，避免重复累计。
        const key = `${String(d.agent_label || 'main')}|${t}`
        turnUsageMap.set(key, {
          input: Number(u.input_tokens || 0),
          output: Number(u.output_tokens || 0),
          cacheRead: Number(u.cache_read_input_tokens || 0),
          cacheCreate: Number(u.cache_creation_input_tokens || 0),
        })
      }
    }
    if (ev.type === 'tool_call') {
      const name = String(d.tool || 'tool')
      toolCounts[name] = (toolCounts[name] || 0) + 1
    }
    if (ev.type === 'guard_denied' || ev.type === 'guard_feedback' || ev.type === 'guard_or_err') {
      guardDenials += 1
    }
    if (ev.type === 'agent_summary') {
      const u = d.usage as Record<string, unknown> | undefined
      if (u) {
        hasSummaryUsage = true
        summaryTokens.input += Number(u.input_tokens || 0)
        summaryTokens.output += Number(u.output_tokens || 0)
        summaryTokens.cacheRead += Number(u.cache_read_input_tokens || 0)
        summaryTokens.cacheCreate += Number(u.cache_creation_input_tokens || 0)
        summaryTokens.total += Number(u.total_tokens || 0)
      }
    }
  }

  let inputTokens = 0
  let outputTokens = 0
  let cacheTokens = 0
  let totalTokens = 0
  // 任务汇总、会话汇总和逐轮事件描述同一批消耗，优先取最完整的一层，三者不能相加。
  if (tel && (tel.total_tokens > 0 || tel.input_tokens > 0 || tel.output_tokens > 0)) {
    inputTokens = tel.input_tokens || 0
    outputTokens = tel.output_tokens || 0
    cacheTokens = (tel.cache_read_tokens || 0) + (tel.cache_creation_tokens || 0)
    totalTokens = tel.total_tokens || inputTokens + outputTokens + cacheTokens
  } else if (hasSummaryUsage) {
    inputTokens = summaryTokens.input
    outputTokens = summaryTokens.output
    cacheTokens = summaryTokens.cacheRead + summaryTokens.cacheCreate
    totalTokens = summaryTokens.total || inputTokens + outputTokens + cacheTokens
  } else {
    for (const u of turnUsageMap.values()) {
      inputTokens += u.input
      outputTokens += u.output
      cacheTokens += u.cacheRead + u.cacheCreate
    }
    totalTokens = inputTokens + outputTokens + cacheTokens
  }

  const finalToolCalls = tel?.tool_calls && Object.keys(tel.tool_calls).length ? tel.tool_calls : toolCounts
  const totalToolCalls = Object.values(finalToolCalls).reduce((acc, n) => acc + Number(n || 0), 0)
  const topTools = Object.entries(finalToolCalls)
    .sort((a, b) => b[1] - a[1])
    .slice(0, 4)
    .map(([name, count]) => ({ name: shortToolName(name), rawName: name, count }))

  const finalTurns = tel?.total_turns || currentTurn
  const turnPercent = maxTurns > 0 ? Math.min(100, Math.round((finalTurns / maxTurns) * 100)) : 0

  return {
    modelAlias,
    upstreamModel,
    provider,
    protocol,
    routeSource,
    skills,
    preparationMs,
    builtinTools,
    mcpTools,
    readRoots,
    versions: Object.entries((initData.input_versions || {}) as Record<string, string>),
    promptChars: Number(initData.prompt_chars || 0),
    promptPreview: String(initData.prompt_preview || ''),
    systemAppend: String(initData.system_append || ''),
    currentTurn: finalTurns,
    maxTurns,
    turnPercent,
    currentAgentLabel,
    inputTokens,
    outputTokens,
    cacheTokens,
    totalTokens,
    finalToolCalls,
    totalToolCalls,
    topTools,
    guardDenials: tel?.guard_denials_count ?? guardDenials,
    durationApiMs: tel?.duration_api_ms || 0,
    totalCostUsd: tel?.total_cost_usd ?? null,
    finalSummary: tel?.final_summary || '',
    subAgents: tel?.sub_agents || [],
  }
})

const elapsedText = computed(() => {
  const t = activeTask.value
  if (!t?.started_at) return '-'
  const start = new Date(t.started_at).getTime()
  const end = t.finished_at ? new Date(t.finished_at).getTime() : nowTick.value
  if (Number.isNaN(start) || Number.isNaN(end)) return '-'
  const sec = Math.max(0, Math.floor((end - start) / 1000))
  if (sec < 60) return `${sec}s`
  const m = Math.floor(sec / 60)
  const s = sec % 60
  return `${m}m ${String(s).padStart(2, '0')}s`
})

const runningLabels: Record<string, string> = {
  rule_extraction: '正在提炼规则',
  case_design: '正在生成用例',
  case_import: '正在导入用例',
  case_review: '正在评审用例',
  script_generation: '正在生成脚本',
  test_execution: '正在执行测试',
  failure_triage: '正在分析失败原因',
  exploration: '正在自主探索',
  full_auto: '全自动测试中',
}

const entry = computed(() => {
  const task = currentTask.value
  const selected = task && task.id === activeTask.value?.id
  if (listError.value || (detailError.value && (!task || task.id === activeTaskId.value))) {
    return { status: 'error', label: '加载失败', compact: '加载失败' }
  }
  if (selected && tracking.value === 'retrying') {
    return { status: 'error', label: '正在重连', compact: '重连中' }
  }
  if (!task) {
    const label = loadingList.value || loadingDetail.value ? '同步中' : '待命'
    return { status: 'idle', label, compact: label }
  }
  const status = task.status
  const compact = statusLabel(status)
  if (pendingCount.value > 1) {
    const summary = status === 'queued' ? '排队中' : '进行中'
    return { status, label: pendingLabel.value, compact: `${summary} ${pendingCount.value}` }
  }
  if (status === 'running') {
    const label = runningLabels[normalizeWorkflow(task.workflow)] || compact
    return { status, label, compact }
  }
  return { status, label: !props.fixedTaskId && !pending(status) ? '最近任务' + compact : compact, compact }
})

const entryDetail = computed(() => {
  if (entry.value.status !== 'running' || pendingCount.value > 1 || currentTask.value?.id !== activeTask.value?.id) return ''
  const stage = autopilotProgress.value
  if (stage.runningIndex) return `第 ${stage.runningIndex}/${stage.total} 阶段`
  if (liveMetrics.value.currentTurn) return `第 ${liveMetrics.value.currentTurn} 轮`
  return elapsedText.value === '-' ? '' : elapsedText.value
})

function openDrawer() {
  drawerOpen.value = true
  statusFilter.value = 'all'
  if (loadingList.value || loadingDetail.value) return
  if (listError.value || detailError.value || !currentTask.value) {
    void refreshTasks()
  } else if (!pending(activeTask.value?.status) && currentTask.value.id !== activeTaskId.value) {
    void selectAndWatchTask(currentTask.value.id, pending(currentTask.value.status))
  }
}

function followCurrentTask() {
  const task = currentTask.value
  if (props.fixedTaskId || !task || pending(activeTask.value?.status)) return
  if (pending(task.status) && task.id !== activeTaskId.value) void selectAndWatchTask(task.id, true)
}

// 单条任务由事件流同步。仅在还有其他排队或运行任务时补查列表。
watch(
  () => !loadingList.value && !listError.value && tasks.value.some(t => pending(t.status) && t.id !== activeTaskId.value),
  (refresh, _, onCleanup) => {
    if (!refresh) return
    const timer = window.setTimeout(() => void loadScopedTasks(false), 5000)
    onCleanup(() => window.clearTimeout(timer))
  }
)

watch(
  () => [props.projectId, props.versionId, props.scope, props.fixedTaskId],
  () => {
    clearSelection()
    tasks.value = []
    drawerOpen.value = false
    listError.value = ''
    loadingList.value = false
    statusFilter.value = 'all'
    void loadScopedTasks(true)
  },
  { immediate: true }
)

const modelPreviewLimit = 420
const filteredEvents = computed(() => {
  return taskEvents.value
    .map((ev, index) => ({
      ev,
      index,
      modelText: ev.type === 'llm_text' ? String(ev.data?.text || ev.message || '') : '',
    }))
    .filter(({ ev }) => {
      if (eventCategory.value === 'all') return true
      if (eventCategory.value === 'llm') {
        return ev.type === 'model_turn' || ev.type === 'llm_text' || ev.type === 'agent_summary'
      }
      if (eventCategory.value === 'tools') {
        return (
          ev.type === 'tool_call' ||
          ev.type === 'tool_result' ||
          ev.type === 'guard_denied' ||
          ev.type === 'guard_feedback' ||
          ev.type === 'guard_or_err'
        )
      }
      return (
        ev.type !== 'model_turn' &&
        ev.type !== 'llm_text' &&
        ev.type !== 'tool_call' &&
        ev.type !== 'tool_result'
      )
    })
})

const businessResultEntries = computed(() => {
  const res = activeTask.value?.result
  if (!res || typeof res !== 'object') return []
  return Object.entries(res)
    .filter(([k]) => k !== 'agent_telemetry')
    .map(([k, v]) => ({ key: k, value: v }))
})

const payloadSummaryEntries = computed(() => {
  const p = activeTask.value?.payload
  if (!p || typeof p !== 'object') return []
  const labelMap: Record<string, string> = {
    requirement_id: '关联需求 ID',
    dimensions: '覆盖测试维度',
    target: '目标生成条数',
    custom_prompt: '补充测试目标',
    checklist_id: '评审清单 ID',
    auto_fix: '自动修订草稿',
    case_ids: '关联用例列表',
    kind: '任务类型',
    run_id: '执行批次 ID',
    auto_diagnose: '自动根因诊断',
    scan_repos: '扫描代码仓库',
    knowledge_doc_ids: '参考知识库文档',
    title: '探索标题',
    persona: '探索角色',
    surface_code: '目标端',
    actor: '测试账号',
    start_path: '起始路径',
    max_steps: '最大探索步数',
    model: '指定模型',
    version_id: '目标版本 ID',
    requirement_ids: '指定需求列表',
    target_cases: '目标用例条数',
    script_kind: '脚本类型',
    run_rule_extraction: '整理业务规则和各端之间的交互要求',
    run_case_review: '执行综合评审与锁定',
    run_script_and_execute: '生成脚本并在独立环境中运行',
    run_exploration: '以不同角色探索页面',
    exploration_personas: '探索角色',
    exploration_max_steps: '探索最大步数',
    generate_report: '自动生成版本报告',
    force: '强制并行启动',
  }
  return Object.entries(p)
    .filter(([, v]) => v !== null && v !== undefined && v !== '' && !(Array.isArray(v) && v.length === 0))
    .map(([k, v]) => ({
      label: labelMap[k] || k,
      value: Array.isArray(v) ? `${v.length} 项（${v.slice(0, 4).join(', ')}${v.length > 4 ? '…' : ''}）` : String(v),
    }))
})

// ---- 辅助展示函数
function shortToolName(name: string): string {
  return name.replace(/^mcp__aqa__/, '')
}

function statusPillClass(status: string): string {
  if (status === 'completed') return 'pill-success'
  if (status === 'failed') return 'pill-danger'
  if (status === 'cancelled') return 'pill-warning'
  return 'pill-primary'
}

function statusLabel(status: string): string {
  if (status === 'completed') return '已完成'
  if (status === 'failed') return '执行失败'
  if (status === 'cancelled') return '已取消'
  if (status === 'queued') return '排队中'
  return status === 'running' ? '运行中' : status
}

function modeLabel(mode?: string): string {
  if (mode === 'kubernetes') return '集群独立容器'
  if (mode === 'docker' || !mode) return '独立 Docker 容器'
  return mode
}

function formatDurationMs(ms?: number): string {
  if (!ms) return '-'
  if (ms < 1000) return `${ms} ms`
  return `${(ms / 1000).toFixed(1)} s`
}

function summarizePayloadShort(task: AgentTaskItem): string {
  const wf = normalizeWorkflow(task.workflow)
  const p = task.payload || {}
  if (wf === 'rule_extraction') {
    const docs = Array.isArray(p.knowledge_doc_ids) ? p.knowledge_doc_ids.length : 0
    return `${p.scan_repos ? '扫仓库 + ' : ''}${docs} 份资料`
  }
  if (wf === 'case_design' || wf === 'full_auto') {
    const dims = Array.isArray(p.dimensions) ? p.dimensions.length : 5
    const target = Number(wf === 'case_design' ? p.target : p.target_cases)
    return `${dims} 个测试维度 · ${target > 0 ? `目标 ${target} 条` : '自动确定用例数量'}`
  }
  if (wf === 'case_import') {
    const cnt = p.imported_count ?? '-'
    const modeMap: Record<string, string> = {
      strict_1to1: '只整理原用例',
      transform_and_enhance: '转换并补充遗漏的场景',
      expand_from_seeds: '根据已有用例扩展场景',
    }
    return `导入 ${cnt} 条 · ${modeMap[String(p.generation_mode || '')] || '智能转化'}`
  }
  if (wf === 'case_review') {
    return p.auto_fix ? '评审并自动修订' : '仅输出评审意见'
  }
  if (wf === 'script_generation') {
    const cnt = Array.isArray(p.case_ids) ? p.case_ids.length : 0
    return `${cnt} 条用例 · ${p.kind === 'regression_api' ? '接口回归' : '可执行'}`
  }
  if (wf === 'test_execution') {
    const cnt = Array.isArray(p.case_ids) ? p.case_ids.length : 0
    return `${cnt} 条用例${p.auto_diagnose ? ' + AI 诊断' : ''}`
  }
  if (wf === 'exploration') {
    return `${p.surface_code || 'web'} · 上限 ${p.max_steps || 20} 步`
  }
  return ''
}

function eventMeta(type: string): { label: string; pill: string } {
  const map: Record<string, { label: string; pill: string }> = {
    agent_init: { label: '智能体初始化', pill: 'pill-primary' },
    model_turn: { label: '模型轮次', pill: 'pill-primary' },
    llm_text: { label: '智能体分析结论', pill: 'pill-muted' },
    tool_call: { label: '调用工具', pill: 'pill-primary' },
    tool_result: { label: '工具返回', pill: 'pill-success' },
    guard_denied: { label: '安全护栏拦截', pill: 'pill-danger' },
    guard_feedback: { label: 'AST 守卫驳回', pill: 'pill-warning' },
    guard_or_err: { label: '操作拦截/异常', pill: 'pill-warning' },
    sub_agent_start: { label: '启动子智能体', pill: 'pill-primary' },
    triage_started: { label: '启动根因诊断', pill: 'pill-primary' },
    triage_submitted: { label: '已保存失败原因', pill: 'pill-success' },
    agent_summary: { label: '智能体推理汇总', pill: 'pill-success' },
    sandbox_started: { label: '测试环境已就绪', pill: 'pill-success' },
    started: { label: '任务启动', pill: 'pill-primary' },
    agent_running: { label: '正在调用模型', pill: 'pill-primary' },
    progress: { label: '阶段进度', pill: 'pill-primary' },
    rule_created: { label: '已保存业务规则', pill: 'pill-success' },
    cases_saved: { label: '保存测试用例', pill: 'pill-success' },
    review_submitted: { label: '提交评审报告', pill: 'pill-success' },
    script_saved: { label: '脚本已保存', pill: 'pill-success' },
    executing: { label: '正在独立环境中运行脚本', pill: 'pill-primary' },
    case_result: { label: '用例执行结果', pill: 'pill-muted' },
    defect_created: { label: '自动记录缺陷', pill: 'pill-danger' },
    spec_conflict_reported: { label: '上报需求/源码冲突', pill: 'pill-warning' },
    browser_start: { label: '启动无头浏览器', pill: 'pill-primary' },
    step: { label: '浏览器操作步', pill: 'pill-primary' },
    defect_found: { label: '发现探索缺陷', pill: 'pill-danger' },
    case_proposed: { label: '已保存用例草稿', pill: 'pill-success' },
    autopilot_stage: { label: '全自动流水线阶段', pill: 'pill-primary' },
    report_generated: { label: '版本测试报告已生成', pill: 'pill-success' },
    kb_sharding_started: { label: '开始分批处理知识库', pill: 'pill-primary' },
    kb_shard_started: { label: '开始处理本批文档', pill: 'pill-primary' },
    kb_shard_completed: { label: '本批文档处理完成', pill: 'pill-success' },
    kb_sharding_completed: { label: '汇总各批文档的结果', pill: 'pill-primary' },
    kb_shard_critic_started: { label: '复查本批结果', pill: 'pill-primary' },
    kb_shard_critic_completed: { label: '本批复查完成', pill: 'pill-success' },
    kb_coverage_updated: { label: '覆盖率更新', pill: 'pill-primary' },
    kb_gap_fill_started: { label: '开始补充遗漏内容', pill: 'pill-warning' },
    kb_gap_fill_completed: { label: '已完成一项补充任务', pill: 'pill-success' },
    kb_gap_fill_round_completed: { label: '本轮补充完成', pill: 'pill-success' },
    kb_coverage_completed: { label: '覆盖情况已统计', pill: 'pill-success' },
    done: { label: '任务结束', pill: 'pill-success' },
    failed: { label: '执行失败', pill: 'pill-danger' },
    error: { label: '错误', pill: 'pill-danger' },
  }
  return map[type] || { label: type, pill: 'pill-muted' }
}

const copiedKey = ref('')
let copyResetTimer: number | null = null

async function copyCodeBlock(key: string, raw: unknown) {
  const text = typeof raw === 'string' ? raw : JSON.stringify(raw ?? '', null, 2)
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
    copiedKey.value = key
    if (copyResetTimer !== null) window.clearTimeout(copyResetTimer)
    copyResetTimer = window.setTimeout(() => {
      copiedKey.value = ''
      copyResetTimer = null
    }, 1800)
  } catch {
    ElMessage.warning('复制失败，请手动选中复制')
  }
}

function toggleEventExpand(idx: number) {
  expandedEvents.value[idx] = !expandedEvents.value[idx]
}

// ---- 任务操作：强制终止 / 删除单条 / 批量清理
async function handleCancelActive() {
  const t = activeTask.value
  if (!t || !pending(t.status)) return
  const hint = t.status === 'queued'
    ? '取消后，排队中的任务将不再执行。'
    : '将停止任务并尝试关闭运行环境。已经完成的操作不会撤销。'
  try {
    await ElMessageBox.confirm(hint, t.status === 'queued' ? '取消排队任务' : '终止任务', {
      type: 'warning',
      confirmButtonText: t.status === 'queued' ? '确认取消' : '确认终止',
      cancelButtonText: '返回',
    })
  } catch {
    return
  }
  cancelling.value = true
  try {
    const { cancelled } = await tasksApi.cancel(t.id)
    if (cancelled) ElMessage.success('已取消任务')
    else ElMessage.info('任务已结束，无需取消')
    if (activeTaskId.value === t.id && pending(activeTask.value?.status)) {
      await selectAndWatchTask(t.id, true)
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '终止任务失败')
  } finally {
    cancelling.value = false
  }
}

async function handleDeleteTask(task: AgentTaskItem) {
  if (pending(task.status)) {
    ElMessage.warning('运行中的任务请先强制终止后再删除')
    return
  }
  try {
    await ElMessageBox.confirm(
      `确认删除任务记录「${WORKFLOW_LABELS[normalizeWorkflow(task.workflow)] || task.workflow}」（${task.id.slice(0, 12)}）？`,
      '删除任务记录',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
  } catch {
    return
  }
  deletingId.value = task.id
  try {
    await tasksApi.remove(task.id)
    ElMessage.success('已删除任务记录')
    if (activeTaskId.value === task.id) {
      clearSelection()
    }
    await loadScopedTasks(true)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '删除任务失败')
  } finally {
    deletingId.value = ''
  }
}

async function handleCleanupFinished() {
  const task_ids = finishedIds.value
  const { projectId, versionId, scope } = props
  if (!projectId || !task_ids.length) return
  try {
    await ElMessageBox.confirm(
      `将删除当前列表中 ${task_ids.length} 条已结束的任务记录，删除后无法恢复。排队中、运行中和未显示的记录都会保留。`,
      '清理本页历史任务',
      { type: 'warning', confirmButtonText: '确认清理', cancelButtonText: '取消' }
    )
  } catch {
    return
  }
  cleaning.value = true
  try {
    const res = await tasksApi.cleanup({
      project_id: projectId,
      version_id: versionId || null,
      scope,
      task_ids,
    })
    ElMessage.success(`已清理 ${res.deleted_count} 条已结束任务记录`)
    await loadScopedTasks(true)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '清理任务记录失败')
  } finally {
    cleaning.value = false
  }
}
</script>

<template>
  <TaskStatusEntry
    v-if="scopeReady"
    :title="title"
    v-bind="entry"
    :detail="entryDetail"
    :expanded="drawerOpen"
    @open="openDrawer"
  />
  <el-drawer
    v-model="drawerOpen"
    append-to-body
    destroy-on-close
    size="var(--drawer-detail)"
    body-class="task-drawer-body"
    @opened="scrollToBottom"
    @closed="followCurrentTask"
  >
    <template #header="{ titleId }">
      <div class="workbench-head">
        <div class="wb-head-left">
          <img class="wb-assistant" src="@/assets/mint/assistant.webp" alt="" />
          <div>
            <div class="wb-title-row">
              <h2 :id="titleId" class="wb-title">{{ title }}</h2>
              <span v-if="activeTask" class="status-pill" :class="statusPillClass(activeTask.status)">
                <span class="status-dot" /> {{ statusLabel(activeTask.status) }}
              </span>
              <span v-if="!fixedTaskId" class="wb-count num">最近 {{ tasks.length }} 条任务</span>
            </div>
            <div v-if="activeTask" class="wb-sub">
              当前任务 · {{ WORKFLOW_LABELS[normalizeWorkflow(activeTask.workflow)] || activeTask.workflow }}
              <template v-if="liveMetrics.modelAlias"> · 模型 <span class="mono">{{ liveMetrics.modelAlias }}</span></template>
              <template v-if="liveMetrics.currentTurn"> · 第 <span class="num">{{ liveMetrics.currentTurn }}</span> 轮</template>
              <template v-if="liveMetrics.totalTokens"> · {{ formatNumber(liveMetrics.totalTokens) }} Tokens</template>
              · 耗时 <span class="num">{{ elapsedText }}</span>
              <template v-if="taskCoverage">
                · 文档覆盖
                <span class="num">{{ taskCoverage.docs_covered ?? 0 }}/{{ taskCoverage.docs_total ?? 0 }}</span>
                <template v-if="isRuleCoverage">
                  · 规则新增
                  <span class="num">{{ taskCoverage.rules_created ?? 0 }}</span> 条
                </template>
                <template v-else>
                  · 规则覆盖
                  <span class="num">{{ taskCoverage.rules_covered ?? 0 }}/{{ taskCoverage.rules_total ?? 0 }}</span>
                </template>
              </template>
            </div>
          </div>
        </div>

        <div class="wb-head-actions">
          <el-button
            v-if="store.canEdit && pending(activeTask?.status)"
            type="danger"
            plain
            size="small"
            :icon="CircleClose"
            :loading="cancelling"
            @click="handleCancelActive"
          >
            {{ activeTask?.status === 'queued' ? '取消排队' : '终止任务' }}
          </el-button>
          <el-button size="small" :icon="Refresh" :loading="loadingList || loadingDetail" @click="refreshTasks">
            刷新
          </el-button>
        </div>
      </div>
    </template>

    <div class="workbench-body">
      <div v-if="listError || detailError" class="callout-box callout-danger" role="alert">
        {{ listError || detailError }}
      </div>
      <div v-if="!tasks.length && !activeTask && !listError && !detailError" class="empty-trace">
        {{ loadingList || loadingDetail ? '正在同步任务…' : '当前范围暂无 AI 任务，启动后可在这里查看进度和结果。' }}
      </div>
      <div v-if="!fixedTaskId && tasks.length" class="task-manager-bar">
        <div class="filter-pills">
          <button
            v-for="opt in [
              { id: 'all', label: `全部 (${tasks.length})` },
              { id: 'running', label: `排队或运行中 (${pendingCount})` },
              { id: 'completed', label: '已完成' },
              { id: 'error', label: '失败或取消' },
            ]"
            :key="opt.id"
            type="button"
            class="seg-btn"
            :class="{ active: statusFilter === opt.id }"
            :aria-pressed="statusFilter === opt.id"
            @click="statusFilter = opt.id as typeof statusFilter"
          >
            {{ opt.label }}
          </button>
        </div>

        <el-button
          v-if="store.canEdit && finishedIds.length"
          size="small"
          plain
          :icon="Delete"
          :loading="cleaning"
          @click="handleCleanupFinished"
        >
          清理已结束记录 ({{ finishedIds.length }})
        </el-button>
      </div>

      <!-- 任务卡片横向列表 -->
      <div v-if="!fixedTaskId && visibleTasks.length" class="task-strip">
        <div
          v-for="item in visibleTasks"
          :key="item.id"
          role="button"
          tabindex="0"
          class="task-card"
          :class="{ active: item.id === activeTaskId }"
          :aria-current="item.id === activeTaskId ? 'true' : undefined"
          @click="selectAndWatchTask(item.id)"
          @keydown.enter.self="selectAndWatchTask(item.id)"
          @keydown.space.prevent.self="selectAndWatchTask(item.id)"
        >
          <div class="task-card-top">
            <span class="status-pill" :class="statusPillClass(item.status)">
              <span class="status-dot" /> {{ statusLabel(item.status) }}
            </span>
            <span class="task-card-time num">{{ formatTime(item.started_at).slice(5) }}</span>
          </div>
          <div class="task-card-title">{{ WORKFLOW_LABELS[normalizeWorkflow(item.workflow)] || item.workflow }}</div>
          <div class="task-card-meta">
            <span v-if="item.model" class="mono">{{ item.model }}</span>
            <span v-if="summarizePayloadShort(item)">{{ summarizePayloadShort(item) }}</span>
          </div>
          <div class="task-card-foot">
            <span class="mono">{{ item.id.slice(0, 10) }}</span>
            <el-button
              v-if="store.canEdit && !pending(item.status)"
              link
              type="danger"
              size="small"
              :icon="Delete"
              :loading="deletingId === item.id"
              @click.stop="handleDeleteTask(item)"
            >
              删除
            </el-button>
          </div>
        </div>
      </div>

      <!-- 选中任务的大模型与智能体深度监控面板 -->
      <template v-if="activeTask">
        <!-- 7 阶段全自动智能体流水线进度条（仅 full_auto 展示） -->
        <div v-if="isFullAutoTask" class="autopilot-pipeline-panel">
          <div v-if="store.canEdit && !pending(activeTask.status)" class="resume-actions">
            <el-dropdown :disabled="resumeBusy" @command="resumeStage">
              <el-button type="primary" plain :loading="resumeBusy">从指定阶段续跑 ▾</el-button>
              <template #dropdown>
                <el-dropdown-menu>
                  <el-dropdown-item v-for="(stage, i) in autopilotStages" :key="stage.key" :command="i + 1"
                    :disabled="autopilotStages.slice(0,i).some(s => !['completed','skipped'].includes(s.status) || !!s.metrics?.budget_exhausted)">
                    {{ i + 1 }} · {{ stage.label }}
                  </el-dropdown-item>
                </el-dropdown-menu>
              </template>
            </el-dropdown>
            <el-button v-if="activeTask.result?.run_id" :disabled="resumeBusy" @click="resumeStage(7, true)">仅补报告</el-button>
          </div>
          <small v-if="activeTask.payload?.resume_from">续自 {{ activeTask.payload.resume_from }} · 第 {{ activeTask.payload.from_stage }} 阶段开始</small>
          <div class="autopilot-pipeline-head">
            <div class="autopilot-pipeline-title-wrap">
              <div class="autopilot-pipeline-title">
                <el-icon><MagicStick /></el-icon>
                <span>全自动测试进度</span>
                <span class="status-pill pill-primary num">
                  {{ autopilotProgress.doneCount }} / {{ autopilotProgress.total }} 阶段
                </span>
                <span class="status-pill" :class="statusPillClass(activeTask.status)">
                  {{ statusLabel(activeTask.status) }}
                </span>
                <span
                  v-if="autopilotScopeMeta?.sc && autopilotScopeMeta.sc.planned > 0"
                  class="status-pill num"
                  :class="autopilotScopeMeta.sc.failed ? 'pill-danger' : autopilotScopeMeta.sc.executed < autopilotScopeMeta.sc.planned ? 'pill-warning' : 'pill-success'"
                >
                  已执行 {{ autopilotScopeMeta.sc.executed }}/{{ autopilotScopeMeta.sc.planned }}
                  <template v-if="autopilotScopeMeta.sc.failed"> · 失败 {{ autopilotScopeMeta.sc.failed }}</template>
                  <template v-if="autopilotScopeMeta.sc.skipped"> · 跳过 {{ autopilotScopeMeta.sc.skipped }}</template>
                  <template v-if="autopilotScopeMeta.sc.pending"> · 待验证 {{ autopilotScopeMeta.sc.pending }}</template>
                  <template v-if="autopilotScopeMeta.sc.blocked > 0"> · 阻塞 {{ autopilotScopeMeta.sc.blocked }}</template>
                  <template v-if="autopilotScopeMeta.isPartial"> · 局部</template>
                </span>
                <span
                  v-else-if="autopilotScopeMeta?.isPartial"
                  class="status-pill pill-warning"
                >
                  范围：局部
                </span>
                <span
                  v-if="autopilotReportMeta?.gateMeta"
                  class="status-pill"
                  :class="autopilotReportMeta.gateMeta.pill"
                >
                  结论：{{ autopilotReportMeta.gateMeta.label }}
                  <template v-if="autopilotReportMeta.qualityScore !== null">
                    · 评分 {{ autopilotReportMeta.qualityScore }}
                  </template>
                </span>
                <span v-else-if="activeTask.status === 'completed'" class="status-pill pill-muted">
                  结论：未评估
                </span>
                <span v-if="autopilotScopeMeta?.ttfr !== null && autopilotScopeMeta?.ttfr !== undefined" class="status-pill pill-muted num">
                  首个结果用时 {{ (autopilotScopeMeta.ttfr / 1000).toFixed(1) }}s
                </span>
                <span v-if="autopilotScopeMeta?.exhausted" class="status-pill pill-warning">
                  已达时间预算
                </span>
              </div>
              <div class="autopilot-pipeline-sub">
                <template v-if="autopilotProgress.runningStage">
                  当前执行第 {{ autopilotProgress.runningIndex }} 阶段：{{ autopilotProgress.runningStage.label }}
                  <template v-if="autopilotProgress.runningStage.summary">
                    — {{ autopilotProgress.runningStage.summary }}
                  </template>
                </template>
                <template v-else-if="activeTask.status === 'completed'">
                  测试已完成，可查看各步骤的结果。
                </template>
                <template v-else-if="activeTask.status === 'failed'">
                  测试遇到问题。展开下方步骤查看出错原因。
                </template>
                <template v-else-if="activeTask.status === 'cancelled'">
                  测试已手动停止，已完成步骤的结果已保留。
                </template>
                <template v-else>
                  正在准备全自动测试…
                </template>
              </div>
            </div>

            <div class="autopilot-quick-nav">
              <el-button size="small" plain :icon="List" @click="navigateAutopilotTarget('/test-cases')">
                查看用例
              </el-button>
              <el-button size="small" plain :icon="WarningFilled" @click="navigateAutopilotTarget('/defects')">
                查看缺陷
              </el-button>
              <el-button size="small" plain :icon="Compass" @click="navigateAutopilotTarget('/exploration')">
                查看探索
              </el-button>
              <el-button size="small" plain :icon="Files" @click="navigateAutopilotTarget('/reports')">
                查看报告
              </el-button>
              <el-button size="small" type="primary" plain :icon="DataAnalysis" @click="navigateAutopilotTarget('/cockpit')">
                质量驾驶舱
              </el-button>
            </div>
          </div>

          <el-progress
            :percentage="autopilotProgress.percent"
            :status="
              activeTask.status === 'failed'
                ? 'exception'
                : activeTask.status === 'completed'
                  ? 'success'
                  : undefined
            "
            :stroke-width="6"
            :show-text="false"
            style="margin: 10px 0 12px"
          />

          <div class="autopilot-stage-grid">
            <div
              v-for="(stage, idx) in autopilotStages"
              :key="stage.key || idx"
              class="autopilot-stage-card"
              :class="autopilotStageMeta(stage.status).cardClass"
            >
              <div class="autopilot-stage-top">
                <span class="autopilot-stage-num num">{{ idx + 1 }}</span>
                <span class="status-pill" :class="autopilotStageMeta(stage.status).pill">
                  <el-icon v-if="stage.status === 'running'" class="is-loading"><Loading /></el-icon>
                  <span v-else class="status-dot" />
                  {{ autopilotStageMeta(stage.status).label }}
                </span>
              </div>
              <div class="autopilot-stage-label">{{ stage.label }}</div>
              <div class="autopilot-stage-summary" :title="stage.summary || ''">
                {{ stage.summary || (stage.status === 'pending' ? '等待前置阶段完成' : '-') }}
              </div>
            </div>
          </div>
        </div>

        <!-- 6 维实时指标卡 -->
        <div class="telemetry-grid">
          <!-- 1. 使用的模型 -->
          <div class="tel-card">
            <div class="tel-label">
              <span>使用的模型</span>
              <span v-if="liveMetrics.protocol" class="mono">{{ liveMetrics.protocol }}</span>
            </div>
            <div class="tel-val mono">{{ liveMetrics.modelAlias }}</div>
            <div class="tel-sub">
              <template v-if="liveMetrics.upstreamModel">
                {{ liveMetrics.provider ? `${liveMetrics.provider} / ` : '' }}{{ liveMetrics.upstreamModel }}
              </template>
              <template v-else>{{ liveMetrics.routeSource || '平台默认模型设置' }}</template>
            </div>
          </div>

          <!-- 2. 沙箱与技能挂载 -->
          <div class="tel-card">
            <div class="tel-label">
              <span>运行环境和技能</span>
              <el-icon><Box /></el-icon>
            </div>
            <div class="tel-val">{{ modeLabel(activeTask.execution_mode) }}</div>
            <div class="tel-sub">
              <span v-if="activeTask.container_ref" class="mono">{{ activeTask.container_ref }}</span>
              <span v-if="liveMetrics.skills.length"> · 技能 {{ liveMetrics.skills.join(', ') }}</span>
            </div>
          </div>

          <!-- 3. 模型调用轮次 -->
          <div class="tel-card">
            <div class="tel-label">
              <span>模型调用轮次</span>
              <span v-if="liveMetrics.currentAgentLabel" class="mono">{{ liveMetrics.currentAgentLabel }}</span>
            </div>
            <div class="tel-val num">
              {{ liveMetrics.currentTurn }}
              <span v-if="liveMetrics.maxTurns" class="tel-denom">/ {{ liveMetrics.maxTurns }} 轮</span>
            </div>
            <el-progress
              v-if="liveMetrics.maxTurns > 0"
              :percentage="liveMetrics.turnPercent"
              :show-text="false"
              :stroke-width="5"
              style="margin-top: 4px"
            />
            <div v-else class="tel-sub">暂无模型调用记录</div>
          </div>

          <!-- 4. Token 实时消耗 -->
          <div class="tel-card">
            <div class="tel-label">
              <span>Token 累计消耗</span>
              <span v-if="liveMetrics.totalCostUsd !== null" class="num">${{ liveMetrics.totalCostUsd.toFixed(4) }}</span>
            </div>
            <div class="tel-val num">{{ formatNumber(liveMetrics.totalTokens) }}</div>
            <div class="tel-sub num">
              输入 {{ formatNumber(liveMetrics.inputTokens) }} · 输出 {{ formatNumber(liveMetrics.outputTokens) }}
              <template v-if="liveMetrics.cacheTokens"> · 缓存 {{ formatNumber(liveMetrics.cacheTokens) }}</template>
            </div>
          </div>

          <!-- 5. 工具调用与安全护栏 -->
          <div class="tel-card">
            <div class="tel-label">
              <span>工具调用与守卫</span>
              <el-icon><Operation /></el-icon>
            </div>
            <div class="tel-val num">
              {{ liveMetrics.totalToolCalls }} 次
              <span v-if="liveMetrics.guardDenials > 0" class="guard-warn">· 拦截 {{ liveMetrics.guardDenials }}</span>
            </div>
            <div class="tel-sub">
              <template v-if="liveMetrics.topTools.length">
                {{ liveMetrics.topTools.map((t) => `${t.name}×${t.count}`).join(' · ') }}
              </template>
              <template v-else>尚未触发工具调用</template>
            </div>
          </div>

          <!-- 6. 运行耗时 -->
          <div class="tel-card">
            <div class="tel-label">
              <span>运行耗时</span>
              <el-icon><Timer /></el-icon>
            </div>
            <div class="tel-val num">{{ elapsedText }}</div>
            <div class="tel-sub num">
              <template v-if="liveMetrics.durationApiMs">
                模型 API {{ formatDurationMs(liveMetrics.durationApiMs) }}
              </template>
              <template v-else>
                创建于 {{ formatTime(activeTask.started_at) }}
              </template>
            </div>
          </div>
        </div>

        <!-- 异常提示 -->
        <div v-if="activeTask.error" class="callout-box callout-danger">
          <el-icon style="margin-top: 2px; flex-shrink: 0"><Warning /></el-icon>
          <div>{{ activeTask.error }}</div>
        </div>

        <!-- 深度检视三标签页 -->
        <div class="inspector-box">
          <el-tabs v-model="activeInspectorTab">
            <!-- Tab 1: 实时思维链、工具调用与业务轨迹 -->
            <el-tab-pane :label="`智能体推理与工具轨迹 (${taskEvents.length})`" name="trace">
              <div class="trace-toolbar">
                <div class="filter-pills">
                  <button
                    v-for="cat in [
                      { id: 'all', label: '全部轨迹' },
                      { id: 'llm', label: '模型轮次与结论' },
                      { id: 'tools', label: '工具调用与守卫' },
                      { id: 'milestones', label: '业务产出与里程碑' },
                    ]"
                    :key="cat.id"
                    type="button"
                    class="seg-btn"
                    :class="{ active: eventCategory === cat.id }"
                    :aria-pressed="eventCategory === cat.id"
                    @click="eventCategory = cat.id as typeof eventCategory"
                  >
                    {{ cat.label }}
                  </button>
                </div>

                <div class="trace-right-ctrl">
                  <span v-if="tracking !== 'idle'" class="stream-badge" role="status" aria-live="polite">
                    <span class="pulse-dot" /> {{ tracking === 'live' ? '实时更新中' : tracking === 'polling' ? '定时刷新中' : '连接中断，正在重试' }}
                  </span>
                  <el-switch v-model="autoFollow" size="small" active-text="自动跟随" />
                </div>
              </div>

              <div v-if="filteredEvents.length" ref="timelineRef" class="trace-timeline">
                <div
                  v-for="{ ev, index, modelText } in filteredEvents"
                  :key="index"
                  class="trace-row"
                  :class="`trace-kind-${ev.type}`"
                >
                  <div class="trace-row-head">
                    <div class="trace-badges">
                      <span class="status-pill" :class="eventMeta(ev.type).pill">
                        {{ eventMeta(ev.type).label }}
                      </span>
                      <span v-if="ev.data?.agent_label" class="agent-tag mono">
                        {{ ev.data.agent_label }}
                      </span>
                      <span v-if="ev.data?.turn" class="turn-tag num">
                        第 {{ ev.data.turn }} 轮
                      </span>
                      <span v-if="ev.type === 'tool_result' && ev.data?.duration_ms !== undefined && ev.data?.duration_ms !== null" class="dur-tag num">
                        {{ ev.data.duration_ms }} ms
                      </span>
                    </div>
                    <span class="trace-time num">{{ formatTime(ev.ts) }}</span>
                  </div>

                  <template v-if="ev.type === 'model_turn' || ev.type === 'llm_thinking'">
                    <span>模型处理本轮输入，操作依据与实测结果见工具记录和探索时间线。</span>
                  </template>

                  <!-- llm_text 事件 -->
                  <template v-else-if="ev.type === 'llm_text'">
                    <MarkdownViewer
                      v-if="modelText" ai :content="modelText"
                      :class="{ 'model-preview': modelText.length > modelPreviewLimit && !expandedEvents[index] }"
                    />
                    <div class="trace-foot-actions">
                      <span v-if="(ev.data?.usage as Record<string, unknown>)?.output_tokens" class="muted-meta num">
                        本轮输出 {{ (ev.data?.usage as Record<string, unknown>).output_tokens }} Tokens
                      </span>
                      <el-button
                        v-if="modelText.length > modelPreviewLimit"
                        link
                        type="primary"
                        size="small"
                        :aria-expanded="!!expandedEvents[index]"
                        @click="toggleEventExpand(index)"
                      >
                        {{ expandedEvents[index] ? '收起全文' : '展开全文' }}
                      </el-button>
                    </div>
                  </template>

                  <!-- tool_call / tool_result 事件 -->
                  <template v-else-if="ev.type === 'tool_call' || ev.type === 'tool_result'">
                    <div class="trace-msg">
                      <span class="mono tool-name-inline">{{ shortToolName(String(ev.data?.tool || '')) }}</span>
                      <span>{{ ev.message }}</span>
                    </div>
                    <div class="trace-foot-actions">
                      <el-button
                        v-if="ev.data?.input || ev.data?.output_preview"
                        link
                        type="primary"
                        size="small"
                        @click="toggleEventExpand(index)"
                      >
                        {{ expandedEvents[index] ? '收起参数/返回详情' : '查看入参与返回详情' }}
                      </el-button>
                    </div>
                    <div v-if="expandedEvents[index] && ev.data?.input" class="code-wrap">
                      <button
                        type="button"
                        class="copy-code-btn"
                        @click="copyCodeBlock(`in-${index}`, ev.data.input)"
                      >
                        <el-icon><Check v-if="copiedKey === `in-${index}`" /><CopyDocument v-else /></el-icon>
                        <span>{{ copiedKey === `in-${index}` ? '已复制' : '复制入参' }}</span>
                      </button>
                      <pre class="code-block">{{ JSON.stringify(ev.data.input, null, 2) }}</pre>
                    </div>
                    <div v-if="expandedEvents[index] && ev.data?.output_preview" class="code-wrap">
                      <button
                        type="button"
                        class="copy-code-btn"
                        @click="copyCodeBlock(`out-${index}`, ev.data.output_preview)"
                      >
                        <el-icon><Check v-if="copiedKey === `out-${index}`" /><CopyDocument v-else /></el-icon>
                        <span>{{ copiedKey === `out-${index}` ? '已复制' : '复制返回' }}</span>
                      </button>
                      <pre class="code-block">{{ ev.data.output_preview }}</pre>
                    </div>
                  </template>

                  <!-- 其他事件 -->
                  <template v-else>
                    <div class="trace-msg">{{ ev.message || `状态变更：${ev.status || ev.type}` }}</div>
                    <div v-if="ev.data && Object.keys(ev.data).length" class="trace-foot-actions">
                      <el-button link type="primary" size="small" @click="toggleEventExpand(index)">
                        {{ expandedEvents[index] ? '收起原始负载' : '查看事件详情' }}
                      </el-button>
                    </div>
                    <div v-if="expandedEvents[index] && ev.data" class="code-wrap">
                      <button
                        type="button"
                        class="copy-code-btn"
                        @click="copyCodeBlock(`raw-${index}`, ev.data)"
                      >
                        <el-icon><Check v-if="copiedKey === `raw-${index}`" /><CopyDocument v-else /></el-icon>
                        <span>{{ copiedKey === `raw-${index}` ? '已复制' : '复制 JSON' }}</span>
                      </button>
                      <pre class="code-block">{{ JSON.stringify(ev.data, null, 2) }}</pre>
                    </div>
                  </template>
                </div>
              </div>
              <div v-else class="empty-trace">
                {{ pending(activeTask.status) ? '等待任务进度…' : '没有符合筛选条件的操作记录' }}
              </div>
            </el-tab-pane>

            <!-- Tab 2: 上下文与 Prompt -->
            <el-tab-pane label="任务资料和提示词" name="context">
              <!-- 原生挂载项目上下文 (.aqa-context/) 全景卡片 -->
              <div v-if="contextManifestView" class="manifest-card">
                <div class="manifest-head">
                  <div class="ctx-title" style="margin-bottom: 0">
                    <el-icon><FolderOpened /></el-icon>
                    本次任务可用的 AI 测试资料
                  </div>
                  <div class="manifest-meta num">
                    <span v-if="contextManifestView.totalFiles !== null">
                      共 {{ formatNumber(contextManifestView.totalFiles) }} 个文件
                    </span>
                    <span v-if="contextManifestView.totalBytes !== null">
                      · {{ formatBytes(contextManifestView.totalBytes) }}
                    </span>
                    <span v-if="liveMetrics.finalToolCalls.Task">
                      · AI 分配了 {{ liveMetrics.finalToolCalls.Task }} 次子任务
                    </span>
                    <span v-if="contextManifestView.generatedAt">
                      · {{ formatTime(contextManifestView.generatedAt) }}
                    </span>
                  </div>
                </div>

                <div class="manifest-summary-grid">
                  <div class="manifest-metric">
                    <div class="manifest-metric-k">代码库</div>
                    <div class="manifest-metric-v num">{{ contextManifestView.repos.length }} 个</div>
                    <div v-if="contextManifestView.repos.length" class="manifest-tags">
                      <span v-for="r in contextManifestView.repos" :key="r.name" class="manifest-tag mono">
                        {{ r.name }}<template v-if="r.branch"> ({{ r.branch }}<template v-if="r.headShort">@{{ r.headShort }}</template>)</template>
                      </span>
                    </div>
                  </div>

                  <div class="manifest-metric">
                    <div class="manifest-metric-k">接口和页面入口</div>
                    <div class="manifest-metric-v num">
                      {{ formatNumber(contextManifestView.backendApis) }} 个接口 · {{ formatNumber(contextManifestView.frontendRoutes) }} 个页面入口
                    </div>
                    <div class="manifest-metric-sub">
                      {{ contextManifestView.openApiCount > 0 ? `已获取 ${contextManifestView.openApiCount} 份在线接口文档` : '根据代码分析' }}
                    </div>
                  </div>

                  <div class="manifest-metric">
                    <div class="manifest-metric-k">测试数据库（只读）</div>
                    <div class="manifest-metric-v num">
                      {{ contextManifestView.databases.length }} 个数据库 · {{ formatNumber(contextManifestView.totalDbTables) }} 张表
                    </div>
                    <div v-if="contextManifestView.databases.length" class="manifest-tags">
                      <span v-for="d in contextManifestView.databases" :key="d.name" class="manifest-tag mono">
                        {{ d.name }}<template v-if="d.tableCount"> ({{ d.tableCount }} 张表)</template><template v-if="d.dirtyRows > 0"> · 未清理的测试数据 {{ d.dirtyRows }} 条</template>
                      </span>
                    </div>
                  </div>
                </div>

                <div v-if="contextManifestView.counts.length" class="manifest-counts-row">
                  <span v-for="c in contextManifestView.counts" :key="c.label" class="manifest-count-chip">
                    <span class="manifest-count-k">{{ c.label }}</span>
                    <strong class="manifest-count-v num">{{ formatNumber(c.value) }}</strong>
                  </span>
                </div>
              </div>

              <div class="context-grid">
                <div class="context-card">
                  <div class="ctx-title">
                    <el-icon><Document /></el-icon> 本次任务的设置
                  </div>
                  <div v-if="payloadSummaryEntries.length" class="kv-list">
                    <div v-for="entry in payloadSummaryEntries" :key="entry.label" class="kv-row">
                      <span class="kv-k">{{ entry.label }}</span>
                      <span class="kv-v">{{ entry.value }}</span>
                    </div>
                  </div>
                  <div v-else class="muted-meta">没有额外设置</div>
                </div>

                <div class="context-card">
                  <div class="ctx-title">
                    <el-icon><Cpu /></el-icon> AI 可用的工具和权限
                  </div>
                  <div class="kv-list">
                    <div class="kv-row">
                      <span class="kv-k">加载技能 (Skills)</span>
                      <span class="kv-v mono">{{ liveMetrics.skills.length ? liveMetrics.skills.join(', ') : '无' }}</span>
                    </div>
                    <div class="kv-row">
                      <span class="kv-k">准备耗时合计</span>
                      <span class="kv-v mono">{{ formatDurationMs(liveMetrics.preparationMs) }}</span>
                    </div>
                    <div class="kv-row">
                      <span class="kv-k">最近一次提示与技能版本</span>
                      <span class="kv-v mono">{{ liveMetrics.versions.map(([k,v]) => k + ' ' + v).join(' · ') || '未记录' }}</span>
                    </div>
                    <div class="kv-row">
                      <span class="kv-k">内置工具</span>
                      <span class="kv-v mono">{{ liveMetrics.builtinTools.length ? liveMetrics.builtinTools.join(', ') : '-' }}</span>
                    </div>
                    <div class="kv-row">
                      <span class="kv-k">平台 MCP 工具</span>
                      <span class="kv-v mono">
                        {{ liveMetrics.mcpTools.length ? liveMetrics.mcpTools.map(shortToolName).join(', ') : '-' }}
                      </span>
                    </div>
                    <div class="kv-row">
                      <span class="kv-k">只读代码库目录</span>
                      <span class="kv-v mono">{{ liveMetrics.readRoots.length ? liveMetrics.readRoots.join(' ; ') : '无绑定仓库' }}</span>
                    </div>
                  </div>
                </div>
              </div>

              <div v-if="liveMetrics.systemAppend" class="prompt-section">
                <div class="section-caption-row">
                  <span class="section-caption">给 AI 的补充工作要求</span>
                  <el-button
                    link
                    type="primary"
                    size="small"
                    :icon="copiedKey === 'sys' ? Check : CopyDocument"
                    @click="copyCodeBlock('sys', liveMetrics.systemAppend)"
                  >
                    {{ copiedKey === 'sys' ? '已复制' : '复制指令' }}
                  </el-button>
                </div>
                <pre class="code-block">{{ liveMetrics.systemAppend }}</pre>
              </div>

              <div v-if="liveMetrics.promptPreview" class="prompt-section">
                <div class="section-caption-row">
                  <span class="section-caption">
                    任务提示词正文预览（总长度 {{ formatNumber(liveMetrics.promptChars) }} 字符）
                  </span>
                  <el-button
                    link
                    type="primary"
                    size="small"
                    :icon="copiedKey === 'prompt' ? Check : CopyDocument"
                    @click="copyCodeBlock('prompt', liveMetrics.promptPreview)"
                  >
                    {{ copiedKey === 'prompt' ? '已复制' : '复制提示词' }}
                  </el-button>
                </div>
                <pre class="code-block prompt-pre">{{ liveMetrics.promptPreview }}</pre>
              </div>
              <div v-else class="empty-trace">本次任务没有保存启动时发给 AI 的提示词。</div>
            </el-tab-pane>

            <!-- Tab 3: 产出结果与统计摘要 -->
            <el-tab-pane label="任务结果和统计" name="summary">
              <div v-if="taskCoverage" class="summary-section coverage-card">
                <div class="coverage-head">
                  <div class="section-caption" style="margin-bottom: 0">知识库使用情况</div>
                  <span class="status-pill" :class="taskSharding?.enabled ? 'pill-primary' : 'pill-muted'">
                    <template v-if="taskSharding?.enabled">
                      分批处理 ·
                      <template v-if="taskSharding.shards_completed !== undefined">
                        {{ taskSharding.shards_completed }}/{{ taskSharding.shards_total ?? 0 }} 批
                      </template>
                      <template v-else>{{ taskSharding.shards_total ?? 0 }} 批</template>
                    </template>
                    <template v-else>单任务生成</template>
                  </span>
                  <span v-if="taskCoverage.gap_fill_rounds" class="status-pill pill-success">
                    补充遗漏内容 {{ taskCoverage.gap_fill_rounds }} 轮 ·
                    <template v-if="isRuleCoverage">+{{ taskCoverage.gap_fill_added_rules ?? 0 }} 条规则</template>
                    <template v-else>+{{ taskCoverage.gap_fill_added_cases ?? 0 }} 条</template>
                  </span>
                  <span v-if="taskSharding?.dedupe" class="muted-meta">
                    合并重复记录 {{ taskSharding.dedupe.merged_duplicates ?? 0 }} 条 · 跳过重复
                    {{ taskSharding.dedupe.skipped_duplicates ?? 0 }} 条
                  </span>
                </div>
                <div class="coverage-grid">
                  <div class="coverage-metric">
                    <div class="coverage-metric-head">
                      <span class="coverage-label">
                        {{ isRuleCoverage ? '业务规则引用的文档' : '用例引用的文档' }}
                      </span>
                      <span class="coverage-value num">
                        {{ taskCoverage.docs_covered ?? 0 }} / {{ taskCoverage.docs_total ?? 0 }}
                        <span class="coverage-pct">{{ taskCoverage.docs_coverage_percent ?? 0 }}%</span>
                      </span>
                    </div>
                    <el-progress
                      :percentage="coveragePercent(taskCoverage.docs_coverage_percent)"
                      :stroke-width="8"
                      :show-text="false"
                    />
                  </div>
                  <div class="coverage-metric">
                    <template v-if="isRuleCoverage">
                      <div class="coverage-metric-head">
                        <span class="coverage-label">规则提炼产出</span>
                        <span class="coverage-value num">
                          新增 {{ taskCoverage.rules_created ?? 0 }} 条 · 更新 {{ taskCoverage.rules_updated ?? 0 }} 条
                        </span>
                      </div>
                      <div class="muted-meta">
                        当前项目生效业务规则共 <strong class="num">{{ taskCoverage.rules_total ?? 0 }}</strong> 条
                      </div>
                    </template>
                    <template v-else>
                      <div class="coverage-metric-head">
                        <span class="coverage-label">用例关联的业务规则</span>
                        <span class="coverage-value num">
                          {{ taskCoverage.rules_covered ?? 0 }} / {{ taskCoverage.rules_total ?? 0 }}
                          <span class="coverage-pct">{{ taskCoverage.rules_coverage_percent ?? 0 }}%</span>
                        </span>
                      </div>
                      <el-progress
                        :percentage="coveragePercent(taskCoverage.rules_coverage_percent)"
                        :stroke-width="8"
                        :show-text="false"
                        status="success"
                      />
                    </template>
                  </div>
                </div>
                <div v-if="coverageUncoveredDocs.length || coverageUncoveredRules.length" class="coverage-uncovered">
                  <el-collapse>
                    <el-collapse-item
                      v-if="coverageUncoveredDocs.length"
                      :title="`${isRuleCoverage ? '没有被规则引用的文档' : '未覆盖文档'}（${coverageUncoveredDocs.length}）`"
                      name="docs"
                    >
                      <div class="coverage-list">
                        <div
                          v-for="d in coverageUncoveredDocs"
                          :key="d.doc_ref || d.id || d.title"
                          class="coverage-list-item"
                        >
                          <span class="mono">{{ d.doc_ref || d.title }}</span>
                          <span class="muted-meta">{{ d.title }} · {{ d.category || '-' }}</span>
                        </div>
                      </div>
                    </el-collapse-item>
                    <el-collapse-item
                      v-if="coverageUncoveredRules.length"
                      :title="`未覆盖规则（${coverageUncoveredRules.length}）`"
                      name="rules"
                    >
                      <div class="coverage-list">
                        <div
                          v-for="r in coverageUncoveredRules"
                          :key="r.id || r.code || r.title"
                          class="coverage-list-item"
                        >
                          <span class="mono">{{ r.code }}</span>
                          <span>{{ r.title }}</span>
                          <span class="muted-meta">{{ r.module || r.category || '-' }}</span>
                        </div>
                      </div>
                    </el-collapse-item>
                  </el-collapse>
                </div>
                <div v-else class="coverage-ok">文档与业务规则均已全部覆盖。</div>
              </div>

              <div v-if="liveMetrics.finalSummary" class="summary-section">
                <div class="section-caption" style="margin-bottom: 8px">智能体最终总结输出</div>
                <div class="md-box">
                  <MarkdownViewer ai :content="liveMetrics.finalSummary" />
                </div>
              </div>

              <div v-if="liveMetrics.subAgents.length > 1" class="summary-section">
                <div class="section-caption" style="margin-bottom: 8px">子智能体分项统计（共 {{ liveMetrics.subAgents.length }} 个）</div>
                <el-table :data="liveMetrics.subAgents" size="small" border>
                  <el-table-column prop="label" label="子智能体" min-width="180" />
                  <el-table-column label="状态" width="96" align="center">
                    <template #default="{ row }">
                      <span class="status-pill" :class="statusPillClass(row.status)">
                        <el-icon v-if="row.status === 'completed'"><Check /></el-icon>
                        <el-icon v-else><Close /></el-icon>
                        {{ row.status }}
                      </span>
                    </template>
                  </el-table-column>
                  <el-table-column prop="num_turns" label="轮次" width="70" align="center" />
                  <el-table-column label="耗时" width="90" align="right">
                    <template #default="{ row }">{{ formatDurationMs(row.duration_ms) }}</template>
                  </el-table-column>
                  <el-table-column label="Tokens" width="110" align="right">
                    <template #default="{ row }">{{ formatNumber(row.total_tokens) }}</template>
                  </el-table-column>
                </el-table>
              </div>

              <div v-if="Object.keys(liveMetrics.finalToolCalls).length" class="summary-section">
                <div class="section-caption" style="margin-bottom: 8px">工具调用频次统计</div>
                <div class="tool-chips">
                  <span v-for="(cnt, name) in liveMetrics.finalToolCalls" :key="name" class="tool-stat-chip mono">
                    {{ shortToolName(String(name)) }} · <strong>{{ cnt }}</strong>
                  </span>
                </div>
              </div>

              <div v-if="businessResultEntries.length" class="summary-section">
                <div class="section-caption" style="margin-bottom: 8px">工作流业务产出数据</div>
                <pre class="code-block">{{
                  JSON.stringify(Object.fromEntries(businessResultEntries.map((e) => [e.key, e.value])), null, 2)
                }}</pre>
              </div>
              <div v-else-if="!liveMetrics.finalSummary" class="empty-trace">任务运行结束后将在此汇总产出数据与统计</div>
            </el-tab-pane>
          </el-tabs>
        </div>
      </template>
    </div>
  </el-drawer>
</template>

<style scoped>
:global(.el-drawer__body.task-drawer-body) {
  padding: 0;
  background: var(--bg-canvas);
}

.workbench-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex: 1;
  min-width: 0;
  gap: 14px;
  margin-right: 12px;
}

.wb-head-left {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}

.wb-assistant { width: 44px; flex: none; }

.wb-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.wb-title {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  color: var(--text-strong);
}

.wb-count {
  font-size: 12px;
  color: var(--text-muted);
}

.wb-sub {
  margin-top: 2px;
  font-size: 12px;
  color: var(--text-muted);
}

.wb-head-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.wb-head-actions .el-button + .el-button { margin-left: 0; }
.wb-head-left > div { min-width: 0; overflow-wrap: anywhere; }

@media (max-width: 760px) {
  .workbench-head { flex-direction: column; align-items: stretch; gap: 10px; }
  .wb-head-actions { justify-content: flex-end; }
  .wb-title-row { gap: 6px; }
  .wb-title { flex-basis: 100%; }
  .wb-assistant { display: none; }
  .wb-sub { margin-top: 6px; }
}

.workbench-body {
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  background: var(--bg-canvas);
}

.task-manager-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.filter-pills {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.seg-btn {
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--bg-surface);
  color: var(--text);
  font-size: 12px;
  cursor: pointer;
  transition: border-color 0.15s, background-color 0.15s, color 0.15s;
}

.seg-btn:hover {
  border-color: var(--primary-border);
  color: var(--primary);
}

.seg-btn.active {
  border-color: var(--primary);
  background: var(--primary-soft);
  color: var(--primary);
  font-weight: 600;
}

.task-strip {
  display: flex;
  gap: 10px;
  overflow-x: auto;
  padding-bottom: 4px;
}

.task-card {
  min-width: 224px;
  max-width: 260px;
  flex-shrink: 0;
  padding: 10px 12px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: var(--bg-surface);
  cursor: pointer;
  display: flex;
  flex-direction: column;
  gap: 6px;
  transition: border-color 0.15s, box-shadow 0.15s;
}

.task-card:hover {
  border-color: var(--primary-border);
}

.task-card.active {
  border-color: var(--primary);
  background: var(--bg-active);
  box-shadow: var(--shadow-xs);
}

.task-card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.task-card-time {
  font-size: 12px;
  color: var(--text-muted);
}

.task-card-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.task-card-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 12px;
  color: var(--text-muted);
}

.task-card-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 12px;
  color: var(--text-subtle);
}

.telemetry-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
}

@media (max-width: 900px) {
  .telemetry-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

.tel-card {
  padding: 10px 12px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: var(--bg-surface);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.tel-label {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  font-size: 12px;
  color: var(--text-muted);
}

.tel-val {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-strong);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.tel-denom {
  font-size: 12px;
  font-weight: 400;
  color: var(--text-muted);
}

.tel-sub {
  font-size: 12px;
  color: var(--text-subtle);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.guard-warn {
  font-size: 12px;
  color: var(--danger);
  font-weight: 600;
}

.inspector-box {
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 6px 14px 14px;
}

.trace-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}

.trace-right-ctrl {
  display: flex;
  align-items: center;
  gap: 12px;
}

.stream-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--primary);
  font-weight: 500;
}

.pulse-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--primary);
}

@media (prefers-reduced-motion: no-preference) {
  .pulse-dot { animation: pulse 1.4s ease-in-out infinite; }
}

@keyframes pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.3;
  }
}

.trace-timeline {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 440px;
  overflow-y: auto;
  padding-right: 4px;
}

.trace-row {
  padding: 10px 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-md);
  background: var(--bg-hover);
}

.trace-row.trace-kind-guard_denied,
.trace-row.trace-kind-guard_feedback {
  background: var(--warning-soft);
  border-color: var(--warning-border);
}

.trace-row.trace-kind-model_turn {
  background: var(--primary-soft);
  border-color: var(--primary-border);
}

.trace-row.trace-kind-autopilot_stage {
  background: var(--primary-soft);
  border-color: var(--primary-border);
}

.trace-row.trace-kind-report_generated {
  background: var(--success-soft);
  border-color: var(--success-border);
}

/* 7 阶段全自动智能体流水线进度面板 */
.autopilot-pipeline-panel {
  padding: 14px 16px;
  border-radius: var(--radius-md);
  border: 1px solid var(--primary-border);
  background: var(--bg-surface);
  box-shadow: var(--shadow-xs);
}

.autopilot-pipeline-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.autopilot-pipeline-title-wrap {
  min-width: 0;
  flex: 1 1 260px;
}

.autopilot-pipeline-title .status-pill { white-space: normal; }
.autopilot-pipeline-title {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 14px;
  font-weight: 600;
  color: var(--text-strong);
}

.autopilot-pipeline-sub {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.5;
}

.resume-actions,
.autopilot-quick-nav {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  max-width: 100%;
}
.resume-actions { margin-bottom: 12px; }
.autopilot-quick-nav .el-button + .el-button,
.resume-actions .el-button + .el-button { margin-left: 0; }

.autopilot-stage-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px;
}

@media (max-width: 1080px) {
  .autopilot-stage-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 640px) {
  .autopilot-stage-grid {
    grid-template-columns: 1fr;
  }
}

.autopilot-stage-card {
  padding: 10px 11px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: var(--bg-hover);
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
  transition: border-color var(--transition-fast), background-color var(--transition-fast);
}

.autopilot-stage-card.stage-running {
  border-color: var(--primary);
  background: var(--primary-soft);
}

.autopilot-stage-card.stage-completed {
  border-color: var(--success-border);
  background: var(--success-soft);
}

.autopilot-stage-card.stage-warning {
  border-color: var(--warning-border);
  background: var(--warning-soft);
}

.autopilot-stage-card.stage-failed {
  border-color: var(--danger-border);
  background: var(--danger-soft);
}

.autopilot-stage-card.stage-skipped {
  opacity: 0.85;
}

.autopilot-stage-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.autopilot-stage-num {
  width: 22px;
  height: 22px;
  border-radius: 999px;
  border: 1px solid var(--border-strong);
  background: var(--bg-surface);
  color: var(--text-strong);
  font-size: 12px;
  font-weight: 600;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.stage-running .autopilot-stage-num {
  border-color: var(--primary);
  background: var(--primary);
  color: var(--bg-surface);
}

.stage-completed .autopilot-stage-num {
  border-color: var(--success);
  background: var(--success);
  color: var(--bg-surface);
}

.stage-warning .autopilot-stage-num {
  border-color: var(--warning);
  background: var(--warning);
  color: var(--bg-surface);
}

.stage-failed .autopilot-stage-num {
  border-color: var(--danger);
  background: var(--danger);
  color: var(--bg-surface);
}

.autopilot-stage-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-strong);
  line-height: 1.4;
}

.autopilot-stage-summary {
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.45;
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
  word-break: break-word;
}

.trace-row-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 6px;
}

.trace-badges {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.agent-tag,
.turn-tag,
.dur-tag {
  padding: 1px 7px;
  border-radius: 4px;
  border: 1px solid var(--border);
  background: var(--bg-surface);
  font-size: 12px;
  color: var(--text);
}

.trace-time {
  font-size: 12px;
  color: var(--text-muted);
  flex-shrink: 0;
}

/* 折叠时保留完整 Markdown，避免截断表格、链接和代码块。 */
.model-preview {
  max-height: 12em;
  overflow-y: hidden;
}

.trace-msg {
  font-size: 13px;
  color: var(--text-strong);
  white-space: pre-wrap;
  word-break: break-word;
}

.thinking-box {
  color: var(--text);
}

.tool-name-inline {
  display: inline-block;
  padding: 1px 6px;
  margin-right: 6px;
  border-radius: 4px;
  background: var(--bg-subtle);
  border: 1px solid var(--border);
  color: var(--text-strong);
}

.trace-foot-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 4px;
}

.muted-meta {
  font-size: 12px;
  color: var(--text-muted);
}

.code-wrap {
  position: relative;
  margin-top: 8px;
}

.code-wrap .code-block {
  margin-top: 0;
  padding-top: 32px;
}

.copy-code-btn {
  position: absolute;
  top: 6px;
  right: 8px;
  z-index: 2;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 4px;
  border: 1px solid var(--border);
  background: var(--bg-surface);
  color: var(--text-muted);
  font-size: 12px;
  cursor: pointer;
  transition:
    border-color var(--transition-fast),
    color var(--transition-fast),
    background-color var(--transition-fast);
}

.copy-code-btn:hover {
  border-color: var(--primary-border);
  color: var(--primary);
  background: var(--primary-soft);
}

.section-caption-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 6px;
}

.code-block {
  margin: 8px 0 0;
  padding: 10px 12px;
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  font-family: 'SFMono-Regular', ui-monospace, Menlo, monospace;
  font-size: 12px;
  line-height: 1.55;
  overflow-x: auto;
  max-height: 280px;
  overflow-y: auto;
  white-space: pre-wrap;
  word-break: break-word;
  color: var(--text-strong);
}

.prompt-pre {
  max-height: 360px;
}

.empty-trace {
  padding: 24px;
  text-align: center;
  font-size: 13px;
  color: var(--text-muted);
}

.context-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

@media (max-width: 960px) {
  .context-grid {
    grid-template-columns: 1fr;
  }
}

.context-card {
  padding: 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-hover);
}

.manifest-card {
  margin-bottom: 12px;
  padding: 12px 14px;
  border: 1px solid var(--primary-border);
  border-radius: var(--radius-md);
  background: var(--primary-soft);
}

.manifest-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}

.manifest-meta {
  font-size: 12px;
  color: var(--text-muted);
}

.manifest-summary-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
}

@media (max-width: 960px) {
  .manifest-summary-grid {
    grid-template-columns: 1fr;
  }
}

.manifest-metric {
  padding: 9px 11px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--bg-surface);
}

.manifest-metric-k {
  font-size: 12px;
  color: var(--text-muted);
}

.manifest-metric-v {
  margin-top: 2px;
  font-size: 14px;
  font-weight: 600;
  color: var(--text-strong);
}

.manifest-metric-sub {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-subtle);
}

.manifest-tags {
  margin-top: 6px;
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.manifest-tag {
  padding: 1px 6px;
  border-radius: 4px;
  border: 1px solid var(--border);
  background: var(--bg-subtle);
  color: var(--text);
  font-size: 12px;
}

.manifest-counts-row {
  margin-top: 10px;
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.manifest-count-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 9px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--bg-surface);
  font-size: 12px;
}

.manifest-count-k {
  color: var(--text-muted);
}

.manifest-count-v {
  color: var(--text-strong);
  font-weight: 600;
}

.ctx-title {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
  margin-bottom: 8px;
}

.kv-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.kv-row {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  font-size: 12px;
}

.kv-k {
  color: var(--text-muted);
  flex-shrink: 0;
}

.kv-v {
  color: var(--text-strong);
  text-align: right;
  word-break: break-all;
}

.prompt-section,
.summary-section {
  margin-top: 12px;
}

.section-caption {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-strong);
}

.md-box {
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-hover);
}

.tool-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.tool-stat-chip {
  padding: 4px 10px;
  border-radius: 6px;
  border: 1px solid var(--border);
  background: var(--bg-hover);
  font-size: 12px;
  color: var(--text-strong);
}

.coverage-card {
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-surface);
}

.coverage-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}

.coverage-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

.coverage-metric {
  padding: 10px 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: var(--bg-hover);
}

.coverage-metric-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}

.coverage-label {
  font-size: 12px;
  color: var(--text-muted);
}

.coverage-value {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
}

.coverage-pct {
  margin-left: 4px;
  color: var(--primary);
}

.coverage-uncovered {
  margin-top: 10px;
}

.coverage-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 220px;
  overflow-y: auto;
}

.coverage-list-item {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 12px;
  color: var(--text-strong);
}

.coverage-ok {
  margin-top: 10px;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  background: var(--success-soft);
  color: var(--success);
  font-size: 12px;
}
</style>

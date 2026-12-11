<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  ArrowDown,
  ArrowUp,
  Box,
  Check,
  CircleClose,
  Close,
  CopyDocument,
  Cpu,
  Delete,
  Document,
  Loading,
  Operation,
  Refresh,
  Timer,
  Warning,
} from '@element-plus/icons-vue'
import { tasksApi } from '@/api'
import { subscribeTaskStream } from '@/api/client'
import MarkdownViewer from '@/components/MarkdownViewer.vue'
import { useAppStore } from '@/stores/app'
import type { AgentTaskItem, AgentTelemetry, TaskEventItem, TaskScope } from '@/types/api'
import { WORKFLOW_LABELS, formatNumber, formatTime, normalizeWorkflow } from '@/utils/labels'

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

const store = useAppStore()

const loadingList = ref(false)
const loadingDetail = ref(false)
const tasks = ref<AgentTaskItem[]>([])
const activeTaskId = ref('')
const activeTask = ref<AgentTaskItem | null>(null)
const taskEvents = ref<TaskEventItem[]>([])
const streaming = ref(false)
const expanded = ref(Boolean(props.fixedTaskId))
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
let customCompleteCallback: (() => void) | null = null
let loadSeq = 0

const PROGRESS_EVENT_TYPES = new Set([
  'rule_created',
  'cases_saved',
  'review_submitted',
  'script_saved',
  'case_result',
  'defect_created',
  'step',
  'defect_found',
  'case_proposed',
  'triage_submitted',
])

function clientMatchesScope(task: AgentTaskItem, scope: TaskScope, versionId?: string): boolean {
  if (props.projectId && task.project_id !== props.projectId) return false
  const wf = normalizeWorkflow(task.workflow)
  const payload = task.payload || {}
  if (scope === 'rules') {
    return wf === 'rule_extraction'
  }
  if (versionId && task.version_id && task.version_id !== versionId) {
    return false
  }
  if (scope === 'test_cases') {
    if (wf === 'case_design' || wf === 'case_review') return true
    if (wf === 'script_generation') return payload.kind !== 'regression_api'
    if (wf === 'test_execution') return payload.kind !== 'regression'
    return false
  }
  if (scope === 'regression') {
    if (wf === 'script_generation') return payload.kind === 'regression_api'
    if (wf === 'test_execution') return payload.kind === 'regression'
    return false
  }
  if (scope === 'exploration') {
    return wf === 'exploration'
  }
  return true
}

function stopStream() {
  if (stopSse) {
    stopSse()
    stopSse = null
  }
  if (pollTimer !== null) {
    window.clearInterval(pollTimer)
    pollTimer = null
  }
  streaming.value = false
}

function ensureClock() {
  if (activeTask.value?.status === 'running') {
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
  stopStream()
  if (clockTimer !== null) {
    window.clearInterval(clockTimer)
    clockTimer = null
  }
  if (progressThrottleTimer !== null) {
    window.clearTimeout(progressThrottleTimer)
    progressThrottleTimer = null
  }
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
  if (!autoFollow.value) return
  void nextTick(() => {
    const el = timelineRef.value
    if (el) {
      el.scrollTop = el.scrollHeight
    }
  })
}

async function selectAndWatchTask(taskId: string, onComplete?: () => void): Promise<void> {
  if (!taskId) return
  stopStream()
  activeTaskId.value = taskId
  customCompleteCallback = onComplete || null
  expandedEvents.value = {}
  loadingDetail.value = true

  try {
    const detail = await tasksApi.get(taskId)
    activeTask.value = detail
    taskEvents.value = [...(detail.events || [])]
    ensureClock()
    scrollToBottom()
    if (detail.status === 'completed' || detail.status === 'failed' || detail.status === 'cancelled') {
      loadingDetail.value = false
      return
    }
  } catch {
    taskEvents.value = []
  } finally {
    loadingDetail.value = false
  }

  streaming.value = true
  const seenKeys = new Set<string>(
    taskEvents.value.map((e) => `${e.ts || ''}|${e.type}|${e.message || ''}`)
  )

  const finalizeTask = async () => {
    stopStream()
    try {
      const finalDetail = await tasksApi.get(taskId)
      activeTask.value = finalDetail
      if (finalDetail.events?.length) {
        taskEvents.value = finalDetail.events
      }
      ensureClock()
      store.notifyTaskCompleted(finalDetail.workflow)
      emit('task-completed', finalDetail)
      if (!props.fixedTaskId) {
        await loadScopedTasks(false)
      }
    } catch {
      // 忽略收尾加载失败
    }
    if (customCompleteCallback) {
      const cb = customCompleteCallback
      customCompleteCallback = null
      cb()
    }
    scrollToBottom()
  }

  stopSse = subscribeTaskStream(taskId, {
    onEvent: (ev) => {
      const key = `${ev.ts || ''}|${ev.type}|${ev.message || ''}`
      if (!seenKeys.has(key)) {
        seenKeys.add(key)
        taskEvents.value.push(ev)
        triggerProgressEmit(ev)
        scrollToBottom()
      }
    },
    onDone: () => {
      void finalizeTask()
    },
    onError: () => {
      if (pollTimer === null) {
        pollTimer = window.setInterval(async () => {
          try {
            const t = await tasksApi.get(taskId)
            activeTask.value = t
            taskEvents.value = t.events || []
            scrollToBottom()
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
}

async function loadScopedTasks(autoSelect = true): Promise<void> {
  if (props.fixedTaskId) {
    expanded.value = true
    await selectAndWatchTask(props.fixedTaskId)
    return
  }
  if (!props.projectId) {
    tasks.value = []
    activeTaskId.value = ''
    activeTask.value = null
    taskEvents.value = []
    stopStream()
    return
  }
  const seq = ++loadSeq
  loadingList.value = true
  try {
    const raw = await tasksApi.list({
      project_id: props.projectId,
      version_id: props.scope !== 'rules' && props.versionId ? props.versionId : undefined,
      scope: props.scope,
      limit: 40,
    })
    if (seq !== loadSeq) return
    const filtered = raw.filter((t) => clientMatchesScope(t, props.scope, props.versionId))
    tasks.value = filtered

    const running = filtered.find((t) => t.status === 'running')
    if (running) {
      expanded.value = true
    }

    if (autoSelect) {
      const stillExists = filtered.find((t) => t.id === activeTaskId.value)
      const target = running || stillExists || filtered[0]
      if (target) {
        if (target.id !== activeTaskId.value || (target.status === 'running' && !streaming.value)) {
          await selectAndWatchTask(target.id)
        }
      } else {
        stopStream()
        activeTaskId.value = ''
        activeTask.value = null
        taskEvents.value = []
      }
    }
  } catch {
    // 忽略加载异常
  } finally {
    if (seq === loadSeq) {
      loadingList.value = false
    }
  }
}

async function watchTask(taskId: string, onComplete?: () => void): Promise<void> {
  expanded.value = true
  activeInspectorTab.value = 'trace'
  if (!props.fixedTaskId) {
    await loadScopedTasks(false)
  }
  await selectAndWatchTask(taskId, onComplete)
  if (!props.fixedTaskId) {
    await loadScopedTasks(false)
  }
}

async function refreshTasks(): Promise<void> {
  await loadScopedTasks(true)
}

defineExpose({ watchTask, refreshTasks })

watch(
  () => [props.projectId, props.versionId, props.scope, props.fixedTaskId],
  () => {
    void loadScopedTasks(true)
  },
  { immediate: true }
)

// ---- 计算属性：列表、运行状态、6 维智能体遥测
const runningCount = computed(() => tasks.value.filter((t) => t.status === 'running').length)
const finishedCount = computed(() => tasks.value.filter((t) => t.status !== 'running').length)

const visibleTasks = computed(() => {
  if (statusFilter.value === 'all') return tasks.value
  if (statusFilter.value === 'running') return tasks.value.filter((t) => t.status === 'running')
  if (statusFilter.value === 'completed') return tasks.value.filter((t) => t.status === 'completed')
  return tasks.value.filter((t) => t.status === 'failed' || t.status === 'cancelled')
})

const hasContent = computed(() => {
  if (props.fixedTaskId) return Boolean(activeTask.value || loadingDetail.value)
  return tasks.value.length > 0 || Boolean(activeTask.value)
})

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

const liveMetrics = computed(() => {
  const initData = (latestInitEvent.value?.data || {}) as Record<string, unknown>
  const tel = telemetry.value
  const events = taskEvents.value

  // 模型与供应商
  const modelAlias = String(tel?.model_alias || initData.model_alias || activeTask.value?.model || '默认路由')
  const upstreamModel = String(tel?.upstream_model || initData.upstream_model || '')
  const provider = String(tel?.provider || initData.provider || '')
  const protocol = String(tel?.protocol || initData.protocol || '')
  const routeSource = String(initData.route_source || '')

  // 技能与工具清单
  const skills = (tel?.skills?.length ? tel.skills : (initData.skills as string[]) || []) as string[]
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
    if (ev.type === 'llm_thinking' || ev.type === 'llm_text' || ev.type === 'tool_call') {
      const t = Number(d.turn || 0)
      if (t > currentTurn) currentTurn = t
      if (d.max_turns) maxTurns = Number(d.max_turns)
      if (d.agent_label) currentAgentLabel = String(d.agent_label)
      const u = d.usage as Record<string, unknown> | undefined
      if (u && t > 0) {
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
    builtinTools,
    mcpTools,
    readRoots,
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

const filteredEvents = computed(() => {
  return taskEvents.value
    .map((ev, index) => ({ ev, index }))
    .filter(({ ev }) => {
      if (eventCategory.value === 'all') return true
      if (eventCategory.value === 'llm') {
        return ev.type === 'llm_thinking' || ev.type === 'llm_text' || ev.type === 'agent_summary'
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
        ev.type !== 'llm_thinking' &&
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
  if (status === 'cancelled') return '已终止'
  return '运行中'
}

function modeLabel(mode?: string): string {
  if (mode === 'docker') return '独立 Docker 容器'
  if (mode === 'kubernetes') return '集群独立容器'
  return '本机进程'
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
  if (wf === 'case_design') {
    const dims = Array.isArray(p.dimensions) ? p.dimensions.length : 0
    return `${dims} 维度 · 目标 ${p.target ?? '-'} 条`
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
    llm_thinking: { label: '大模型思考', pill: 'pill-primary' },
    llm_text: { label: '智能体分析结论', pill: 'pill-muted' },
    tool_call: { label: '调用工具', pill: 'pill-primary' },
    tool_result: { label: '工具返回', pill: 'pill-success' },
    guard_denied: { label: '安全护栏拦截', pill: 'pill-danger' },
    guard_feedback: { label: 'AST 守卫驳回', pill: 'pill-warning' },
    guard_or_err: { label: '操作拦截/异常', pill: 'pill-warning' },
    sub_agent_start: { label: '启动子智能体', pill: 'pill-primary' },
    triage_started: { label: '启动根因诊断', pill: 'pill-primary' },
    triage_submitted: { label: '根因判定落库', pill: 'pill-success' },
    agent_summary: { label: '智能体推理汇总', pill: 'pill-success' },
    sandbox_started: { label: '沙箱容器就绪', pill: 'pill-success' },
    started: { label: '任务启动', pill: 'pill-primary' },
    agent_running: { label: '模型调度', pill: 'pill-primary' },
    progress: { label: '阶段进度', pill: 'pill-primary' },
    rule_created: { label: '沉淀业务规则', pill: 'pill-success' },
    cases_saved: { label: '保存测试用例', pill: 'pill-success' },
    review_submitted: { label: '提交评审报告', pill: 'pill-success' },
    script_saved: { label: '脚本落库', pill: 'pill-success' },
    executing: { label: '沙箱执行脚本', pill: 'pill-primary' },
    case_result: { label: '用例执行结果', pill: 'pill-muted' },
    defect_created: { label: '自动记录缺陷', pill: 'pill-danger' },
    browser_start: { label: '启动无头浏览器', pill: 'pill-primary' },
    step: { label: '浏览器操作步', pill: 'pill-primary' },
    defect_found: { label: '发现探索缺陷', pill: 'pill-danger' },
    case_proposed: { label: '沉淀用例草稿', pill: 'pill-success' },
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
  if (!t || t.status !== 'running') return
  const hint =
    t.execution_mode === 'docker' || t.execution_mode === 'kubernetes'
      ? `将立即销毁对应的独立沙箱容器（${t.container_ref || '运行中'}）并清理临时凭据。`
      : '将立即中断当前正在运行的后台智能体任务。'
  try {
    await ElMessageBox.confirm(hint, '强制终止任务', {
      type: 'warning',
      confirmButtonText: '确认终止',
      cancelButtonText: '取消',
    })
  } catch {
    return
  }
  cancelling.value = true
  try {
    await tasksApi.cancel(t.id)
    stopStream()
    const updated = await tasksApi.get(t.id)
    activeTask.value = updated
    taskEvents.value = updated.events || []
    ensureClock()
    if (!props.fixedTaskId) {
      await loadScopedTasks(false)
    }
    ElMessage.success('已终止任务并清理执行环境')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '终止任务失败')
  } finally {
    cancelling.value = false
  }
}

async function handleDeleteTask(task: AgentTaskItem) {
  if (task.status === 'running') {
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
      stopStream()
      activeTaskId.value = ''
      activeTask.value = null
      taskEvents.value = []
    }
    await loadScopedTasks(true)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '删除任务失败')
  } finally {
    deletingId.value = ''
  }
}

async function handleCleanupFinished() {
  if (!props.projectId || !finishedCount.value) return
  try {
    await ElMessageBox.confirm(
      `将清理本页 ${finishedCount.value} 条已结束的历史任务记录（运行中任务及其他页面记录不受影响），是否继续？`,
      '清理本页历史任务',
      { type: 'warning', confirmButtonText: '确认清理', cancelButtonText: '取消' }
    )
  } catch {
    return
  }
  cleaning.value = true
  try {
    const res = await tasksApi.cleanup({
      project_id: props.projectId,
      version_id: props.scope !== 'rules' ? props.versionId || null : null,
      scope: props.scope,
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
  <section v-if="hasContent" class="panel workbench-panel">
    <!-- 工作台顶栏 -->
    <div
      class="workbench-head"
      :class="{ clickable: !fixedTaskId }"
      :role="fixedTaskId ? undefined : 'button'"
      :tabindex="fixedTaskId ? undefined : 0"
      :aria-expanded="fixedTaskId ? undefined : expanded"
      @click="!fixedTaskId && (expanded = !expanded)"
      @keydown.enter.self="!fixedTaskId && (expanded = !expanded)"
      @keydown.space.prevent.self="!fixedTaskId && (expanded = !expanded)"
    >
      <div class="wb-head-left">
        <span class="wb-icon-box">
          <el-icon v-if="runningCount > 0 || activeTask?.status === 'running'" class="is-loading"><Loading /></el-icon>
          <el-icon v-else><Cpu /></el-icon>
        </span>
        <div>
          <div class="wb-title-row">
            <h3 class="wb-title">{{ title }}</h3>
            <span v-if="runningCount > 0" class="status-pill pill-primary" role="status" aria-live="polite">
              <span class="status-dot" /> {{ runningCount }} 个任务运行中
            </span>
            <span v-else-if="activeTask" class="status-pill" :class="statusPillClass(activeTask.status)" role="status" aria-live="polite">
              <span class="status-dot" /> {{ statusLabel(activeTask.status) }}
            </span>
            <span v-if="!fixedTaskId" class="wb-count num">共 {{ tasks.length }} 条本页任务</span>
          </div>
          <div v-if="activeTask" class="wb-sub">
            当前检视：{{ WORKFLOW_LABELS[normalizeWorkflow(activeTask.workflow)] || activeTask.workflow }}
            <template v-if="liveMetrics.modelAlias"> · 模型 <span class="mono">{{ liveMetrics.modelAlias }}</span></template>
            <template v-if="liveMetrics.currentTurn"> · 第 <span class="num">{{ liveMetrics.currentTurn }}</span> 轮</template>
            <template v-if="liveMetrics.totalTokens"> · {{ formatNumber(liveMetrics.totalTokens) }} Tokens</template>
            · 耗时 <span class="num">{{ elapsedText }}</span>
          </div>
        </div>
      </div>

      <div class="wb-head-actions" @click.stop>
        <el-button
          v-if="activeTask?.status === 'running'"
          type="danger"
          plain
          size="small"
          :icon="CircleClose"
          :loading="cancelling"
          @click="handleCancelActive"
        >
          强制终止
        </el-button>
        <el-button size="small" :icon="Refresh" :loading="loadingList || loadingDetail" @click="refreshTasks">
          刷新
        </el-button>
        <el-button
          v-if="!fixedTaskId"
          size="small"
          :icon="expanded ? ArrowUp : ArrowDown"
          @click="expanded = !expanded"
        >
          {{ expanded ? '收起工作台' : '展开运行详情' }}
        </el-button>
      </div>
    </div>

    <!-- 展开后的深度工作台 -->
    <div v-show="expanded || fixedTaskId" class="workbench-body">
      <!-- 多任务切换与维护栏（非 fixedTaskId 模式显示） -->
      <div v-if="!fixedTaskId" class="task-manager-bar">
        <div class="filter-pills">
          <button
            v-for="opt in [
              { id: 'all', label: `全部 (${tasks.length})` },
              { id: 'running', label: `运行中 (${runningCount})` },
              { id: 'completed', label: '已完成' },
              { id: 'error', label: '失败/终止' },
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
          v-if="finishedCount > 0"
          size="small"
          plain
          :icon="Delete"
          :loading="cleaning"
          @click="handleCleanupFinished"
        >
          清理已结束记录 ({{ finishedCount }})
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
              v-if="item.status !== 'running'"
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
        <!-- 6 维实时指标卡 -->
        <div class="telemetry-grid">
          <!-- 1. 大模型与路由 -->
          <div class="tel-card">
            <div class="tel-label">
              <span>大模型与路由</span>
              <span v-if="liveMetrics.protocol" class="mono">{{ liveMetrics.protocol }}</span>
            </div>
            <div class="tel-val mono">{{ liveMetrics.modelAlias }}</div>
            <div class="tel-sub">
              <template v-if="liveMetrics.upstreamModel">
                {{ liveMetrics.provider ? `${liveMetrics.provider} / ` : '' }}{{ liveMetrics.upstreamModel }}
              </template>
              <template v-else>{{ liveMetrics.routeSource || '平台模型路由' }}</template>
            </div>
          </div>

          <!-- 2. 沙箱与技能挂载 -->
          <div class="tel-card">
            <div class="tel-label">
              <span>执行沙箱与技能</span>
              <el-icon><Box /></el-icon>
            </div>
            <div class="tel-val">{{ modeLabel(activeTask.execution_mode) }}</div>
            <div class="tel-sub">
              <span v-if="activeTask.container_ref" class="mono">{{ activeTask.container_ref }}</span>
              <span v-if="liveMetrics.skills.length"> · Skills: {{ liveMetrics.skills.join(', ') }}</span>
            </div>
          </div>

          <!-- 3. 智能体推理轮次 -->
          <div class="tel-card">
            <div class="tel-label">
              <span>智能体推理轮次</span>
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
            <div v-else class="tel-sub">等待模型响应轮次上报</div>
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
                {{ streaming ? 'SSE 实时流连接中' : `创建于 ${formatTime(activeTask.started_at)}` }}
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
                      { id: 'llm', label: '大模型思考与结论' },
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
                  <span v-if="streaming" class="stream-badge" role="status" aria-live="polite">
                    <span class="pulse-dot" /> 实时流推送中
                  </span>
                  <el-switch v-model="autoFollow" size="small" active-text="自动跟随" />
                </div>
              </div>

              <div v-if="filteredEvents.length" ref="timelineRef" class="trace-timeline">
                <div
                  v-for="{ ev, index } in filteredEvents"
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

                  <!-- thinking 事件 -->
                  <template v-if="ev.type === 'llm_thinking'">
                    <div class="trace-msg thinking-box">
                      {{
                        expandedEvents[index]
                          ? ev.data?.thinking
                          : String(ev.data?.thinking || ev.message || '').slice(0, 320)
                      }}
                    </div>
                    <div class="trace-foot-actions">
                      <span v-if="ev.data?.chars" class="muted-meta num">思考长度 {{ ev.data.chars }} 字符</span>
                      <el-button
                        v-if="String(ev.data?.thinking || '').length > 320"
                        link
                        type="primary"
                        size="small"
                        @click="toggleEventExpand(index)"
                      >
                        {{ expandedEvents[index] ? '收起完整思考链' : '展开完整思考链' }}
                      </el-button>
                    </div>
                  </template>

                  <!-- llm_text 事件 -->
                  <template v-else-if="ev.type === 'llm_text'">
                    <div class="trace-msg">
                      {{
                        expandedEvents[index]
                          ? ev.data?.text
                          : String(ev.data?.text || ev.message || '').slice(0, 420)
                      }}
                    </div>
                    <div class="trace-foot-actions">
                      <span v-if="(ev.data?.usage as Record<string, unknown>)?.output_tokens" class="muted-meta num">
                        本轮输出 {{ (ev.data?.usage as Record<string, unknown>).output_tokens }} Tokens
                      </span>
                      <el-button
                        v-if="String(ev.data?.text || '').length > 420"
                        link
                        type="primary"
                        size="small"
                        @click="toggleEventExpand(index)"
                      >
                        {{ expandedEvents[index] ? '收起原文' : '展开全文' }}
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
                {{ activeTask.status === 'running' ? '正在等待智能体推送运行事件…' : '当前筛选下暂无轨迹事件' }}
              </div>
            </el-tab-pane>

            <!-- Tab 2: 上下文与 Prompt -->
            <el-tab-pane label="上下文与提示词 (Prompt)" name="context">
              <div class="context-grid">
                <div class="context-card">
                  <div class="ctx-title">
                    <el-icon><Document /></el-icon> 任务输入参数
                  </div>
                  <div v-if="payloadSummaryEntries.length" class="kv-list">
                    <div v-for="entry in payloadSummaryEntries" :key="entry.label" class="kv-row">
                      <span class="kv-k">{{ entry.label }}</span>
                      <span class="kv-v">{{ entry.value }}</span>
                    </div>
                  </div>
                  <div v-else class="muted-meta">无额外输入参数</div>
                </div>

                <div class="context-card">
                  <div class="ctx-title">
                    <el-icon><Cpu /></el-icon> 智能体工具与权限边界
                  </div>
                  <div class="kv-list">
                    <div class="kv-row">
                      <span class="kv-k">加载技能 (Skills)</span>
                      <span class="kv-v mono">{{ liveMetrics.skills.length ? liveMetrics.skills.join(', ') : '无' }}</span>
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
                  <span class="section-caption">智能体角色指令 (System Prompt Append)</span>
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
                    {{ copiedKey === 'prompt' ? '已复制' : '复制 Prompt' }}
                  </el-button>
                </div>
                <pre class="code-block prompt-pre">{{ liveMetrics.promptPreview }}</pre>
              </div>
              <div v-else class="empty-trace">该任务未记录 Prompt 初始化快照（仅新调度智能体任务包含完整 Prompt 预览）</div>
            </el-tab-pane>

            <!-- Tab 3: 产出结果与统计摘要 -->
            <el-tab-pane label="产出结果与统计摘要" name="summary">
              <div v-if="liveMetrics.finalSummary" class="summary-section">
                <div class="section-caption" style="margin-bottom: 8px">智能体最终总结输出</div>
                <div class="md-box">
                  <MarkdownViewer :content="liveMetrics.finalSummary" />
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
  </section>
</template>

<style scoped>
.workbench-panel {
  overflow: hidden;
}

.workbench-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding: 12px 16px;
  background: var(--bg-surface);
}

.workbench-head.clickable {
  cursor: pointer;
}

.workbench-head.clickable:hover {
  background: var(--bg-hover);
}

.wb-head-left {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}

.wb-icon-box {
  width: 34px;
  height: 34px;
  border-radius: var(--radius-md);
  background: var(--primary-soft);
  border: 1px solid var(--primary-border);
  color: var(--primary);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  font-size: 16px;
}

.wb-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.wb-title {
  margin: 0;
  font-size: 14px;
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
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.workbench-body {
  border-top: 1px solid var(--border);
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
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 10px;
}

@media (max-width: 1440px) {
  .telemetry-grid {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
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
  animation: pulse 1.4s ease-in-out infinite;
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

.trace-row.trace-kind-llm_thinking {
  background: #f5f8ff;
  border-color: var(--primary-border);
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
</style>

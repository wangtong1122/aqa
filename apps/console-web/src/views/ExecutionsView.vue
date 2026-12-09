<script setup lang="ts">
/**
 * @fileoverview 实时执行监控、大模型洞察与自主探索状态图视图 (Module 7: Live Executions & Exploration Graph)
 * Live Execution Stream (SSE), LLM Telemetry & Insights, 6-State Verdict Timeline, 8-Layer Oracle Table & Exploration State Graph View.
 *
 * 核心能力：
 * 1. 基于 `EventSource` 的 SSE 实时日志流订阅、事件去重、级别与 AI 推理筛选（高亮 `LLM_DECISION` / `LLM_SEMANTIC_AUDIT`）；
 * 2. 「大模型驱动与 Token 消耗」KPI 监控条（调用模型清单、远程/兜底次数、Prompt/Completion/总 Token 与 AI 检出缺陷数）；
 * 3. 「AI 探索决策与语义审页记录」专属标签页，按规划决策与语义审页分类展示登录角色、路由、调用模型、耗时与推理结论；
 * 4. 6 态测试判定汇总、SHA-256 冻结期望校验标记及步骤级「8 层独立验证明细 (P0 / P1 / P2)」断言对比表；
 * 5. 自主探索状态图（ECharts 力导向/环形有向图）、中文化探索异常清单（含检出模型、修复建议与缺陷中心一键跳转）与截图画廊。
 */

import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { ElMessage } from 'element-plus';
import {
  Compass,
  Connection,
  Cpu,
  DataAnalysis,
  Lock,
  MagicStick,
  Monitor,
  Picture,
  Refresh,
  Right,
  Unlock,
  WarningFilled,
} from '@element-plus/icons-vue';
import type { ECElementEvent, EChartsOption } from 'echarts';
import { api } from '@/api/client';
import { useProjectStore } from '@/stores/project';
import EChartBox from '@/components/EChartBox.vue';
import EmptyProjectBanner from '@/components/EmptyProjectBanner.vue';
import type {
  EvidenceItem,
  ExecutionEventItem,
  ExplorationAnomalyItem,
  ExplorationLlmInsight,
  ExploredStateNode,
  RunLlmUsageSummary,
  TestExecutionItem,
  TestRunDetail,
  TestRunItem,
  TestVerdict,
} from '@/types/domain';
import {
  extractExplorationGraph,
  extractOracleSummary,
  extractPromotedDefectCount,
  extractRunLlmInsights,
  extractRunLlmUsage,
  formatConfidencePercent,
  formatDateTime,
  formatDuration,
  formatTokenCount,
  formatUsdCost,
  getExplorationAnomalyKindMeta,
  getLlmInsightKindMeta,
  getModelTierLabel,
  getOracleLayerLabel,
  getPersonaLabel,
  getRunDurationMs,
  getRunModeLabel,
  getRunStatusMeta,
  getSeverityMeta,
  getSseEventTypeMeta,
  getVerdictMeta,
  safeJsonStringify,
} from '@/utils/format';

// -----------------------------------------------------------------------------
// 1. Constants & Persona Color Palette (判定枚举与探索角色配色映射)
// -----------------------------------------------------------------------------

/**
 * 6 态严格测试判定顺序枚举，用于批次顶部判定汇总条按固定顺序渲染。
 * Canonical ordering of the 6 strict test verdicts rendered in the run verdict strip.
 */
const ALL_VERDICTS: TestVerdict[] = [
  'PASSED',
  'FAILED',
  'INCONCLUSIVE',
  'BLOCKED',
  'INFRA_ERROR',
  'FLAKY',
];

/**
 * 8 大自主探索用户画像在状态转移图中的高对比度节点配色映射。
 * High-contrast color palette distinguishing each exploration persona inside ECharts.
 */
const PERSONA_COLORS: Record<string, string> = {
  // 首次访问用户：标准品牌蓝
  FIRST_TIME_USER: '#2563eb',
  // 高级高频用户：深青色
  POWER_USER: '#0d9488',
  // 急躁连点用户：琥珀橙
  IMPATIENT_USER: '#d97706',
  // 混沌边界探索者：告警红
  CHAOS_MONKEY: '#dc2626',
  // 安全渗透测试者：深紫色
  SECURITY_TESTER: '#7c3aed',
  // 多租户隔离探针：洋红色
  TENANT_BOUNDARY_PROBE: '#be185d',
  // 并发操作者：天蓝色
  CONCURRENT_OPERATOR: '#0284c7',
  // 弱网降级用户：森林绿
  MOBILE_DEGRADED_USER: '#15803d',
};

// -----------------------------------------------------------------------------
// 2. Reactive State: Runs, SSE Lifecycle, Exploration Graph & Oracle Priority Filter
//    (执行批次、SSE 连接生命周期、大模型洞察筛选、自主探索状态图交互及断言优先级筛选)
// -----------------------------------------------------------------------------

/** Vue Router 当前路由对象（读取 URL 查询参数 `runId` 实现外部下钻直达） */
const route = useRoute();
/** Vue Router 导航实例（用于跳转自主测试中心与缺陷中心） */
const router = useRouter();
/** 全局当前选中项目状态仓库 */
const projectStore = useProjectStore();

/** 左侧批次目录加载态标记 */
const loadingRuns = ref(false);
/** 右侧单批次详情拉取加载态标记 */
const loadingDetail = ref(false);
/** 当前项目的历史与运行中测试执行批次列表 */
const runs = ref<TestRunItem[]>([]);
/** 当前左侧目录选中的执行批次 ID */
const selectedRunId = ref<string>('');
/** 当前选中批次的完整详情（含 SSE 历史事件、步骤、8 层 Oracle、状态图与 LLM 遥测） */
const runDetail = ref<TestRunDetail | null>(null);

/** 右侧详情标签页状态（含动态显示的 AI 探索决策记录与自主探索状态图标签） */
const detailTab = ref<'stream' | 'llm-insights' | 'timeline' | 'exploration' | 'screenshots'>('stream');
/** 实时 SSE 日志终端过滤条件（全部 / AI 推理与审页 / INFO / WARN / ERROR） */
const levelFilter = ref<string>('ALL');
/** AI 探索决策与语义审页记录的任务类型过滤条件 */
const insightKindFilter = ref<'ALL' | 'PLANNING' | 'SEMANTIC_AUDIT'>('ALL');
/** SSE 终端新事件到来时是否自动滚动到底部 */
const autoScroll = ref(true);
/** 当前浏览器 SSE 长连接状态指示器 */
const sseState = ref<'IDLE' | 'CONNECTING' | 'OPEN' | 'CLOSED' | 'ERROR'>('IDLE');
/** 去重后的有界实时事件流缓冲区（上限 1000 条） */
const streamEvents = ref<ExecutionEventItem[]>([]);
/** SSE 终端滚动容器 DOM 引用 */
const logContainerRef = ref<HTMLElement | null>(null);

/** 自主探索状态图布局算法（力导向图或环形拓扑图） */
const exploreLayout = ref<'force' | 'circular'>('force');
/** 自主探索状态图按探索角色过滤的当前选项 */
const selectedExplorePersona = ref<string>('ALL');
/** 用户点击探索图谱节点后在右侧审查器展示的状态指纹详情 */
const inspectedStateNode = ref<ExploredStateNode | null>(null);

/** 8 层 Oracle 断言明细表按执行记录 ID 独立的优先级筛选状态 */
const oraclePriorityFilters = ref<Record<string, string>>({});

/** 当前活跃的浏览器 `EventSource` 实例句柄（组件销毁或切换批次时必须显式关闭） */
let eventSource: EventSource | null = null;

// -----------------------------------------------------------------------------
// 3. SSE Stream Subscription Lifecycle (SSE 订阅、去重与断线清理)
// -----------------------------------------------------------------------------

/**
 * 安全关闭现有 SSE 连接并更新连接指示器状态。
 * Closes the active `EventSource` connection cleanly to avoid zombie sockets.
 */
function closeSse() {
  if (eventSource) {
    eventSource.close();
    eventSource = null;
  }
  if (sseState.value === 'OPEN' || sseState.value === 'CONNECTING') {
    sseState.value = 'CLOSED';
  }
}

/**
 * 追加单条实时执行事件（基于 `id` 或时间戳+消息去重，上限保留最近 1000 条并按需自动滚底）。
 * Appends a deduplicated execution event into the bounded terminal buffer.
 */
function appendStreamEvent(evt: ExecutionEventItem) {
  const exists = streamEvents.value.some(
    (item) =>
      (item.id && evt.id && item.id === evt.id) ||
      (item.timestamp === evt.timestamp && item.message === evt.message && item.eventType === evt.eventType)
  );
  if (exists) return;
  streamEvents.value.push(evt);
  if (streamEvents.value.length > 1000) {
    streamEvents.value.splice(0, streamEvents.value.length - 1000);
  }
  if (autoScroll.value) {
    void nextTick(() => {
      if (logContainerRef.value) {
        logContainerRef.value.scrollTop = logContainerRef.value.scrollHeight;
      }
    });
  }
}

/**
 * 解析 SSE 文本载荷为标准 `ExecutionEventItem`（兼容 JSON 与纯文本行）。
 * Parses raw SSE message payloads into normalized `ExecutionEventItem` entries.
 */
function parseIncomingSseData(raw: string, fallbackType = 'EVENT') {
  try {
    const parsed = JSON.parse(raw) as Record<string, unknown>;
    const evt: ExecutionEventItem = {
      id: String(parsed.id ?? `sse-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`),
      testRunId: String(parsed.testRunId ?? selectedRunId.value),
      testExecutionId: parsed.testExecutionId ? String(parsed.testExecutionId) : null,
      eventType: String(parsed.eventType ?? parsed.type ?? fallbackType),
      source: String(parsed.source ?? 'runner'),
      level: String(parsed.level ?? 'INFO').toUpperCase(),
      message: String(parsed.message ?? parsed.summary ?? raw),
      payloadJson:
        parsed.payloadJson && typeof parsed.payloadJson === 'object'
          ? (parsed.payloadJson as Record<string, unknown>)
          : undefined,
      timestamp: String(parsed.timestamp ?? new Date().toISOString()),
    };
    appendStreamEvent(evt);
  } catch {
    appendStreamEvent({
      id: `sse-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
      testRunId: selectedRunId.value,
      eventType: fallbackType,
      source: 'stream',
      level: 'INFO',
      message: raw,
      timestamp: new Date().toISOString(),
    });
  }
}

/**
 * 建立到 `/api/v1/test-runs/:runId/stream` 的 SSE 实时监听，收到完成事件后自动拉取最终批次快照。
 * Opens an `EventSource` subscription for live logs and refreshes run detail upon completion.
 */
function connectSse(runId: string) {
  closeSse();
  if (!runId || typeof EventSource === 'undefined') return;
  sseState.value = 'CONNECTING';
  const url = api.getTestRunStreamUrl(runId);
  const es = new EventSource(url);
  eventSource = es;

  es.onopen = () => {
    sseState.value = 'OPEN';
  };

  es.onmessage = (ev) => {
    if (ev.data) parseIncomingSseData(ev.data, 'LOG');
  };

  for (const named of [
    'execution-event',
    'event',
    'execution',
    'step',
    'log',
    'status',
    'llm-decision',
    'llm-semantic-audit',
    'LLM_DECISION',
    'LLM_SEMANTIC_AUDIT',
  ]) {
    es.addEventListener(named, (ev) => {
      const msgEvt = ev as MessageEvent<string>;
      if (msgEvt.data) parseIncomingSseData(msgEvt.data, named.toUpperCase());
    });
  }

  const handleRunComplete = () => {
    sseState.value = 'CLOSED';
    closeSse();
    void loadRunDetail(runId, false);
  };
  es.addEventListener('run-complete', handleRunComplete);
  es.addEventListener('complete', handleRunComplete);

  es.onerror = () => {
    if (runDetail.value && !getRunStatusMeta(runDetail.value.status).running) {
      sseState.value = 'CLOSED';
      closeSse();
    } else {
      sseState.value = 'ERROR';
    }
  };
}

// -----------------------------------------------------------------------------
// 4. Computed Derivations: Verdicts, Evidences & Exploration State Graph
//    (判定统计、证据集合与自主探索状态图 ECharts 配置计算)
// -----------------------------------------------------------------------------

/**
 * 实时事件流中包含的大模型决策与语义审页事件条数。
 * Counts `LLM_DECISION` and `LLM_SEMANTIC_AUDIT` frames currently buffered in the SSE stream.
 */
const llmStreamEventCount = computed(() =>
  streamEvents.value.filter((e) => getSseEventTypeMeta(e.eventType).isLlm).length
);

/**
 * 按日志级别或 AI 事件类型过滤后的实时事件流。
 * Filters SSE terminal lines by severity level or dedicated LLM event selector.
 */
const filteredEvents = computed(() => {
  if (levelFilter.value === 'ALL') return streamEvents.value;
  if (levelFilter.value === 'LLM') {
    return streamEvents.value.filter((e) => getSseEventTypeMeta(e.eventType).isLlm);
  }
  return streamEvents.value.filter(
    (e) => (e.level || 'INFO').toUpperCase() === levelFilter.value
  );
});

/**
 * 6 态测试判定计数统计（优先按用例执行明细实时聚合，无明细时回退至 `summaryJson`）。
 * Aggregates strict 6-state test verdicts across executions or summary counters.
 */
const verdictCounts = computed<Record<TestVerdict, number>>(() => {
  const counts: Record<TestVerdict, number> = {
    PASSED: 0,
    FAILED: 0,
    INCONCLUSIVE: 0,
    BLOCKED: 0,
    INFRA_ERROR: 0,
    FLAKY: 0,
  };
  const executions = runDetail.value?.executions ?? [];
  // 当存在逐条执行记录时，以独立验证引擎落库的最终判定为准
  if (executions.length > 0) {
    for (const ex of executions) {
      const v = (ex.verdict || 'INCONCLUSIVE').toUpperCase() as TestVerdict;
      if (v in counts) counts[v] += 1;
    }
    return counts;
  }
  // 探索或汇总模式下，兼容读取 summaryJson 内聚合后的各判定计数
  const summary = runDetail.value?.summaryJson as Record<string, unknown> | null | undefined;
  if (summary) {
    for (const v of ALL_VERDICTS) {
      counts[v] = Number(summary[v] ?? summary[v.toLowerCase()] ?? 0) || 0;
    }
  }
  return counts;
});

/**
 * 当前批次所有用例的 SHA-256 冻结期望校验完整性状态。
 * Computes SHA-256 frozen-expectation verification integrity across run executions.
 */
const frozenIntegrity = computed(() => {
  const executions = runDetail.value?.executions ?? [];
  if (executions.length === 0) {
    return { status: 'EMPTY' as const, verified: 0, total: 0 };
  }
  const verified = executions.filter((e) => e.frozenHashVerified).length;
  return {
    status: verified === executions.length ? ('INTACT' as const) : ('WARN' as const),
    verified,
    total: executions.length,
  };
});

/**
 * 当前批次的自主探索状态图数据（当模式为 `EXPLORATORY` 或含已探索状态/异常时展示）。
 * Normalized autonomous exploration state-transition graph extracted from the active run.
 */
const explorationGraph = computed(() => extractExplorationGraph(runDetail.value));

/**
 * 当前批次的大模型驱动与 Token 消耗汇总（兼容顶层与 `summaryJson` 字段）。
 * Normalized run-level LLM invocation and token consumption telemetry.
 */
const runLlmUsage = computed<RunLlmUsageSummary | null>(() => extractRunLlmUsage(runDetail.value));

/**
 * 当前批次的 AI 探索规划决策与语义审页逐条记录。
 * Normalized list of LLM planning decisions and semantic page audits for the active run.
 */
const runLlmInsights = computed<ExplorationLlmInsight[]>(() => extractRunLlmInsights(runDetail.value));

/**
 * 当前批次已晋升入库至缺陷中心的缺陷数量。
 * Count of defects persisted into the Defect Center from the selected test run.
 */
const promotedDefectCount = computed(() => extractPromotedDefectCount(runDetail.value));

/**
 * 当前批次是否存在已晋升至缺陷中心的异常记录（控制快捷跳转按钮显隐）。
 * Flag indicating whether anomalies from this run were promoted into persisted defects.
 */
const hasPromotedDefects = computed(() => promotedDefectCount.value > 0);

/**
 * 按模型维度汇总的调用清单（优先 `llmUsage.byModel`，缺失时从 `llmInsights` 实时聚合）。
 * Builds a sorted list of invoked LLM models with per-model call and token counters.
 */
const llmModelEntries = computed<Array<{ model: string; calls: number; totalTokens: number }>>(() => {
  const byModel = runLlmUsage.value?.byModel;
  if (byModel && Object.keys(byModel).length > 0) {
    return Object.entries(byModel)
      .map(([model, stat]) => ({
        model,
        calls: stat.calls,
        totalTokens: stat.totalTokens,
      }))
      .sort((a, b) => b.totalTokens - a.totalTokens || b.calls - a.calls);
  }
  // 当后端仅提供逐条 insights 时，自动按模型名称动态归并统计
  const agg = new Map<string, { calls: number; totalTokens: number }>();
  for (const item of runLlmInsights.value) {
    if (!item.model) continue;
    const prev = agg.get(item.model) ?? { calls: 0, totalTokens: 0 };
    prev.calls += 1;
    prev.totalTokens += item.totalTokens || 0;
    agg.set(item.model, prev);
  }
  return Array.from(agg.entries())
    .map(([model, stat]) => ({ model, ...stat }))
    .sort((a, b) => b.totalTokens - a.totalTokens || b.calls - a.calls);
});

/**
 * 按模型网关档位（强推理 / 经济快速 / 视觉多模态）汇总的调用清单。
 * Formats per-tier gateway routing telemetry into localized Chinese labels.
 */
const llmTierEntries = computed<Array<{ tier: string; label: string; calls: number; totalTokens: number }>>(() => {
  const byTier = runLlmUsage.value?.byTier;
  if (!byTier) return [];
  return Object.entries(byTier)
    .map(([tier, stat]) => ({
      tier,
      label: getModelTierLabel(tier),
      calls: stat.calls,
      totalTokens: stat.totalTokens,
    }))
    .filter((entry) => entry.calls > 0 || entry.totalTokens > 0);
});

/** AI 规划决策记录计数（筛选 `PLANNING` 类型洞察） */
const planningInsightsCount = computed(
  () => runLlmInsights.value.filter((item) => item.kind.toUpperCase() === 'PLANNING').length
);

/** AI 语义审页记录计数（筛选 `SEMANTIC_AUDIT` 类型洞察） */
const semanticAuditInsightsCount = computed(
  () => runLlmInsights.value.filter((item) => item.kind.toUpperCase() === 'SEMANTIC_AUDIT').length
);

/** 按任务类型筛选后的 AI 探索决策与语义审页记录列表 */
const filteredLlmInsights = computed(() => {
  if (insightKindFilter.value === 'ALL') return runLlmInsights.value;
  return runLlmInsights.value.filter(
    (item) => item.kind.toUpperCase() === insightKindFilter.value
  );
});

/** AI 洞察记录平均模型响应耗时（毫秒，四舍五入取整） */
const avgInsightLatencyMs = computed(() => {
  const list = runLlmInsights.value;
  if (list.length === 0) return 0;
  const total = list.reduce((sum, item) => sum + (Number(item.latencyMs) || 0), 0);
  return Math.round(total / list.length);
});

/** AI 洞察记录累计消耗 Token 总量 */
const totalInsightTokens = computed(() =>
  runLlmInsights.value.reduce((sum, item) => sum + (Number(item.totalTokens) || 0), 0)
);

/** AI 语义审页洞察累计发现问题条目数 */
const totalInsightFindings = computed(() =>
  runLlmInsights.value.reduce((sum, item) => sum + (Number(item.findingsCount) || 0), 0)
);

/** 探索异常列表中由大模型检出或标注了模型标识的异常条数 */
const aiDetectedAnomalyRowCount = computed(() => {
  const anomalies = explorationGraph.value?.anomalies ?? [];
  return anomalies.filter(
    (a) => Boolean(a.llmModel) || (a.kind || '').toUpperCase() === 'LLM_SEMANTIC_DEFECT'
  ).length;
});

/**
 * KPI 条展示的 AI 检出缺陷数（取异常清单 AI 检出项与语义审页发现计数的较大值）。
 * Computes the headline AI-detected defect counter for the LLM telemetry strip.
 */
const aiDetectedDefectCount = computed(() =>
  Math.max(aiDetectedAnomalyRowCount.value, totalInsightFindings.value)
);

/**
 * 是否显示「自主探索状态图」标签页（包含状态节点、捕获异常或模式为 `EXPLORATORY`）。
 * Controls visibility of the interactive Exploration State Transition Graph tab.
 */
const showExplorationTab = computed(() => {
  const g = explorationGraph.value;
  return Boolean(
    (g && (g.states.length > 0 || g.anomalies.length > 0)) ||
      (runDetail.value?.mode || '').toUpperCase() === 'EXPLORATORY'
  );
});

/**
 * 是否显示「AI 探索决策与语义审页记录」标签页。
 * Controls visibility of the dedicated AI planning & semantic audit log tab.
 */
const showLlmInsightsTab = computed(() =>
  Boolean(runLlmInsights.value.length > 0 || runLlmUsage.value || showExplorationTab.value)
);

/** 参与当前自主探索的所有角色集合 */
const explorationPersonas = computed<string[]>(() => {
  const g = explorationGraph.value;
  if (!g) return [];
  const set = new Set<string>();
  for (const s of g.states) {
    if (s.discoveredByPersona) set.add(String(s.discoveredByPersona));
  }
  for (const t of g.transitions) {
    if (t.persona) set.add(String(t.persona));
  }
  return Array.from(set);
});

/** 按角色筛选后的状态节点索引表 */
const filteredExploreStates = computed(() => {
  const states = explorationGraph.value?.states ?? [];
  if (selectedExplorePersona.value === 'ALL') return states;
  return states.filter((s) => s.discoveredByPersona === selectedExplorePersona.value);
});

/** 按角色与可见节点过滤后的有向转移边列表 */
const filteredExploreTransitions = computed(() => {
  const transitions = explorationGraph.value?.transitions ?? [];
  const stateIds = new Set(filteredExploreStates.value.map((s) => s.fingerprint));
  return transitions.filter((t) => {
    if (selectedExplorePersona.value !== 'ALL' && t.persona && t.persona !== selectedExplorePersona.value) {
      return false;
    }
    return stateIds.has(t.fromFingerprint) && stateIds.has(t.toFingerprint);
  });
});

/** 状态指纹映射表（供点击节点审查与 Tooltip 渲染） */
const stateByFingerprint = computed(() => {
  const m = new Map<string, ExploredStateNode>();
  for (const s of explorationGraph.value?.states ?? []) {
    m.set(s.fingerprint, s);
  }
  return m;
});

/**
 * 构建交互式自主探索状态图 ECharts 配置（状态指纹节点 + 角色分类着色 + 带动作标签的有向转移边）。
 * Builds the interactive ECharts directed state-transition graph for autonomous exploration runs.
 */
const explorationGraphOption = computed<EChartsOption>(() => {
  const states = filteredExploreStates.value;
  const transitions = filteredExploreTransitions.value;
  const anomalyStateSet = new Set(
    (explorationGraph.value?.anomalies ?? []).map((a) => a.stateFingerprint).filter(Boolean)
  );

  const personas = explorationPersonas.value.length > 0 ? explorationPersonas.value : ['EXPLORER'];
  const categories = personas.map((p) => ({
    name: getPersonaLabel(p),
    itemStyle: { color: PERSONA_COLORS[p] || '#2563eb' },
  }));
  const personaIdx = new Map<string, number>();
  personas.forEach((p, idx) => personaIdx.set(p, idx));

  const nodes = states.map((s) => {
    const pKey = String(s.discoveredByPersona || personas[0]);
    const hasAnomaly = anomalyStateSet.has(s.fingerprint);
    const size = Math.min(44, Math.max(24, 22 + Math.round((s.controlCount ?? 4) / 3)));
    const shortRoute = s.canonicalRoute.length > 26
      ? `${s.canonicalRoute.slice(0, 24)}...`
      : s.canonicalRoute;

    return {
      id: s.fingerprint,
      name: shortRoute,
      category: personaIdx.get(pKey) ?? 0,
      symbolSize: hasAnomaly ? size + 6 : size,
      value: `${s.canonicalRoute} [${s.fingerprint.slice(0, 10)}]`,
      itemStyle: {
        borderColor: hasAnomaly ? '#b91c1c' : '#ffffff',
        borderWidth: hasAnomaly ? 3 : 1.5,
      },
      label: {
        show: states.length <= 45 || hasAnomaly,
        fontSize: 12,
        color: '#1e293b',
      },
    };
  });

  // 构造状态转移有向边：ECharts 要求 `value` 为数值（采用探索价值分），动作名称通过 `label.formatter` 展示
  const links = transitions.map((t) => ({
    source: t.fromFingerprint,
    target: t.toFingerprint,
    value: typeof t.score === 'number' ? t.score : 1,
    label: {
      show: transitions.length <= 36,
      formatter: t.actionLabel.length > 18 ? `${t.actionLabel.slice(0, 16)}...` : t.actionLabel,
      fontSize: 12,
      color: '#475569',
    },
    lineStyle: {
      color: '#94a3b8',
      width: 1.5,
      curveness: 0.16,
    },
  }));

  return {
    tooltip: {
      trigger: 'item',
      formatter: (params: unknown) => {
        const p = params as {
          dataType?: string;
          data?: {
            id?: string;
            source?: string;
            target?: string;
            value?: number;
            label?: { formatter?: string };
          };
        };
        if (p.dataType === 'edge') {
          const from = stateByFingerprint.value.get(p.data?.source || '');
          const to = stateByFingerprint.value.get(p.data?.target || '');
          const actionText = p.data?.label?.formatter || 'transition';
          return `<div><strong>动作：${actionText}</strong><br/>${from?.canonicalRoute || p.data?.source} -> ${to?.canonicalRoute || p.data?.target}</div>`;
        }
        const st = stateByFingerprint.value.get(p.data?.id || '');
        if (!st) return '';
        return `<div><strong>${st.canonicalRoute}</strong><br/>指纹: ${st.fingerprint.slice(0, 12)}<br/>探索角色: ${getPersonaLabel(st.discoveredByPersona)}<br/>控件数: ${st.controlCount ?? 0} · 访问: ${st.visitedCount ?? 1} 次</div>`;
      },
    },
    legend: {
      type: 'scroll',
      bottom: 4,
      textStyle: { fontSize: 12, color: '#334155' },
    },
    series: [
      {
        type: 'graph',
        layout: exploreLayout.value,
        roam: true,
        draggable: true,
        edgeSymbol: ['none', 'arrow'],
        edgeSymbolSize: [4, 9],
        emphasis: {
          focus: 'adjacency',
          lineStyle: { width: 2.6, color: '#2563eb' },
        },
        force: {
          repulsion: 280,
          edgeLength: [85, 160],
          gravity: 0.08,
        },
        categories,
        data: nodes,
        links,
      },
    ],
  };
});

/** 归集当前批次、用例与步骤产生的所有去重证据项 */
const allEvidences = computed<EvidenceItem[]>(() => {
  const list: EvidenceItem[] = [];
  const seen = new Set<string>();
  const push = (items?: EvidenceItem[]) => {
    for (const item of items ?? []) {
      if (!seen.has(item.id)) {
        seen.add(item.id);
        list.push(item);
      }
    }
  };
  push(runDetail.value?.evidences);
  for (const ex of runDetail.value?.executions ?? []) {
    push(ex.evidences);
    for (const st of ex.stepExecutions ?? []) {
      push(st.evidences);
    }
  }
  return list;
});

/** 判断证据项是否为可内联渲染的图片/截图 */
function isImageEvidence(ev: EvidenceItem): boolean {
  const kind = (ev.kind || '').toUpperCase();
  const mime = (ev.mimeType || '').toLowerCase();
  const uri = (ev.uri || '').toLowerCase();
  return (
    mime.startsWith('image/') ||
    kind.includes('SCREENSHOT') ||
    kind.includes('IMAGE') ||
    uri.endsWith('.png') ||
    uri.endsWith('.jpg') ||
    uri.endsWith('.jpeg') ||
    uri.endsWith('.webp')
  );
}

/**
 * 筛选可内联渲染的 Playwright 截图类证据集合。
 * Filtered subset of screenshot/image evidences for the visual gallery.
 */
const screenshotEvidences = computed(() => allEvidences.value.filter(isImageEvidence));

/**
 * 截图灯箱全屏预览 URL 列表（与 `screenshotEvidences` 索引一一对应）。
 * Ordered list of evidence image URLs backing the Element Plus image preview lightbox.
 */
const screenshotPreviewUrls = computed(() =>
  screenshotEvidences.value.map((e) => api.getEvidenceFileUrl(e.id))
);

/**
 * 非图片类证据文件集合（如 Trace、日志文本、HAR 与数据库差异快照）。
 * Filtered subset of non-image artifact evidences rendered in the download table.
 */
const otherEvidences = computed(() => allEvidences.value.filter((e) => !isImageEvidence(e)));

// -----------------------------------------------------------------------------
// 5. Execution Row Oracle Helpers & Graph Click Handler
//    (单条用例 8 层断言明细过滤与状态图点击审查)
// -----------------------------------------------------------------------------

/** 获取某条执行记录当前选中的断言优先级筛选值 */
function getOraclePriorityFilter(execId: string): string {
  return oraclePriorityFilters.value[execId] || 'ALL';
}

/** 更新某条执行记录的断言优先级筛选值 */
function setOraclePriorityFilter(execId: string, val: string) {
  oraclePriorityFilters.value = { ...oraclePriorityFilters.value, [execId]: val };
}

/**
 * 提取并按优先级过滤单条执行记录的 8 层独立验证明细。
 * Returns normalized 8-layer Oracle breakdown and priority-filtered frozen assertions for a TestExecution.
 */
function getExecutionOracleView(ex: TestExecutionItem) {
  const parsed = extractOracleSummary(ex.oracleSummaryJson);
  const pFilter = getOraclePriorityFilter(ex.id);
  const filteredAssertions =
    pFilter === 'ALL'
      ? parsed.assertionResults
      : parsed.assertionResults.filter((a) => (a.priority || 'P1').toUpperCase() === pFilter);
  return { ...parsed, filteredAssertions, priorityFilter: pFilter };
}

/** 响应 ECharts 状态图节点点击，展示状态指纹与截图详情 */
function handleExploreGraphClick(params: ECElementEvent) {
  if (params.dataType !== 'node') return;
  const data = params.data as { id?: string } | undefined;
  if (!data?.id) return;
  inspectedStateNode.value = stateByFingerprint.value.get(data.id) ?? null;
}

// -----------------------------------------------------------------------------
// 6. Data Loaders & Formatting Helpers (批次拉取与格式化工具)
// -----------------------------------------------------------------------------

/**
 * 响应左侧批次目录点击，更新选中 ID 并重建对应批次的 SSE 连接。
 * Selects a test run from the sidebar list and reconnects the live SSE stream.
 */
function selectRun(runId: string) {
  selectedRunId.value = runId;
  void loadRunDetail(runId, true);
}

/**
 * 加载单个执行批次详情并按需重新订阅 SSE 流；若为含状态图的探索批次则初始化默认状态节点。
 * Fetches full test run detail and manages SSE subscription lifecycle.
 */
async function loadRunDetail(runId: string, reconnectSse: boolean) {
  if (!runId) {
    runDetail.value = null;
    streamEvents.value = [];
    inspectedStateNode.value = null;
    closeSse();
    return;
  }
  loadingDetail.value = true;
  try {
    const data = await api.getTestRun(runId);
    runDetail.value = data;
    streamEvents.value = [...(data.events ?? [])];
    selectedExplorePersona.value = 'ALL';
    const graph = extractExplorationGraph(data);
    inspectedStateNode.value = graph?.states[0] ?? null;

    // 若当前在探索或 AI 洞察标签页但切换到了不适用批次，回退至实时日志流标签
    insightKindFilter.value = 'ALL';
    if (detailTab.value === 'exploration' && !showExplorationTab.value) {
      detailTab.value = 'stream';
    }
    if (detailTab.value === 'llm-insights' && !showLlmInsightsTab.value) {
      detailTab.value = 'stream';
    }
    if (reconnectSse) {
      connectSse(runId);
    }
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '加载执行详情失败');
  } finally {
    loadingDetail.value = false;
  }
}

/** 拉取项目所有测试执行批次并自动定位 `route.query.runId` 或最新批次 */
async function loadRuns() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) {
    runs.value = [];
    runDetail.value = null;
    closeSse();
    return;
  }
  loadingRuns.value = true;
  try {
    runs.value = await api.listTestRuns(projectId);
    const queryRunId = typeof route.query.runId === 'string' ? route.query.runId : '';
    const targetId =
      (queryRunId && runs.value.some((r) => r.id === queryRunId) ? queryRunId : '') ||
      (selectedRunId.value && runs.value.some((r) => r.id === selectedRunId.value)
        ? selectedRunId.value
        : '') ||
      runs.value[0]?.id ||
      '';
    selectedRunId.value = targetId;
    if (targetId) {
      await loadRunDetail(targetId, true);
    } else {
      runDetail.value = null;
      streamEvents.value = [];
      closeSse();
    }
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '加载测试执行批次失败');
  } finally {
    loadingRuns.value = false;
  }
}

/**
 * 将事件日志级别与 AI 事件类型映射为终端高亮样式类。
 * Maps execution log levels and LLM SSE events to dark-terminal highlight CSS classes.
 */
function getEventLineClasses(ev: ExecutionEventItem): string[] {
  const classes: string[] = [];
  const sseMeta = getSseEventTypeMeta(ev.eventType);
  if (sseMeta.variant === 'decision') {
    classes.push('log-llm-decision');
  } else if (sseMeta.variant === 'audit') {
    classes.push('log-llm-audit');
  }
  const upper = (ev.level || 'INFO').toUpperCase();
  if (upper === 'ERROR' || upper === 'FATAL') {
    classes.push('log-error');
  } else if (upper === 'WARN' || upper === 'WARNING') {
    classes.push('log-warn');
  } else {
    classes.push('log-info');
  }
  return classes;
}

/**
 * 提取 SSE 事件 `payloadJson` 中的模型、Token、耗时与问题数简要遥测文本。
 * Extracts concise inline telemetry metadata from LLM SSE event payloads.
 */
function extractSseLlmTelemetry(ev: ExecutionEventItem): string[] {
  const payload = ev.payloadJson;
  if (!payload || typeof payload !== 'object') return [];
  const chips: string[] = [];
  if (typeof payload.model === 'string' && payload.model.trim()) {
    chips.push(payload.model.trim());
  }
  const totalTokens = Number(payload.totalTokens ?? 0);
  if (Number.isFinite(totalTokens) && totalTokens > 0) {
    chips.push(`${formatTokenCount(totalTokens)} Token`);
  }
  const latencyMs = Number(payload.latencyMs ?? 0);
  if (Number.isFinite(latencyMs) && latencyMs > 0) {
    chips.push(formatDuration(latencyMs));
  }
  const findingsCount = Number(payload.findingsCount ?? 0);
  if (Number.isFinite(findingsCount) && findingsCount > 0) {
    chips.push(`发现 ${findingsCount} 项`);
  }
  return chips;
}

/**
 * 判断单条探索异常是否已自动晋升为缺陷中心记录（显式标记或高危异常且批次已入库缺陷）。
 * Determines whether an exploration anomaly row should display the Defect Center jump action.
 */
function isAnomalyPromoted(row: ExplorationAnomalyItem): boolean {
  if (row.defectId || row.promotedToDefect) return true;
  if (!hasPromotedDefects.value) return false;
  const sev = (row.severity || '').toUpperCase();
  return sev === 'CRITICAL' || sev === 'HIGH';
}

/**
 * 提取左侧历史批次列表中单条批次的累计 Token 消耗，用于展示简洁的大模型驱动角标。
 * Extracts total LLM token consumption for compact sidebar run badges.
 */
function getSidebarRunTokens(run: TestRunItem): number {
  return extractRunLlmUsage(run)?.totalTokens ?? 0;
}

/**
 * 跳转至缺陷中心查看由本次自主探索自动归档的缺陷台账。
 * Navigates cleanly to the Defect Center view.
 */
function goToDefectsCenter() {
  void router.push('/defects');
}

/**
 * 格式化折叠面板标题：优先展示 `用例编码 · 用例名称`，缺失关联对象时回退至 `testCaseId`。
 * Formats the execution collapse header using test case code and name when populated.
 */
function formatExecutionTitle(ex: TestExecutionItem): string {
  if (ex.testCase) return `${ex.testCase.code} · ${ex.testCase.name}`;
  return `用例执行 ${ex.testCaseId.slice(0, 12)}`;
}

// 监听全局项目切换或 URL `runId` 变化，重新拉取批次列表与详情
watch(
  () => [projectStore.currentProjectId, route.query.runId],
  () => {
    void loadRuns();
  },
  { immediate: true }
);

// 组件销毁时主动关闭 EventSource，防止浏览器连接池泄漏
onBeforeUnmount(() => {
  closeSse();
});
</script>

<template>
  <div class="aqa-page">
    <!-- 页面标题栏 -->
    <div class="aqa-page-header">
      <div>
        <h1 class="aqa-page-title">实时执行中心</h1>
        <p class="aqa-page-subtitle">
          SSE 实时日志流、大模型驱动与 Token 消耗监控、AI 探索决策与语义审页、6 态判定时间线、8 层独立验证及自主探索状态图
        </p>
      </div>
      <div class="aqa-toolbar-group">
        <el-button type="primary" :icon="Cpu" @click="router.push('/autonomous-testing')">
          发起新测试
        </el-button>
        <el-button :icon="Refresh" :loading="loadingRuns" @click="loadRuns">
          刷新批次
        </el-button>
      </div>
    </div>

    <EmptyProjectBanner v-if="!projectStore.currentProjectId" />

    <template v-else>
      <div class="exec-workspace">
        <!-- 左侧测试执行批次列表 -->
        <div v-loading="loadingRuns" class="aqa-card run-list-panel">
          <div class="aqa-card-header">
            <h2 class="aqa-card-title">
              <el-icon :size="16" color="#2563eb"><Monitor /></el-icon>
              执行批次 ({{ runs.length }})
            </h2>
          </div>

          <div v-if="runs.length > 0" class="run-list-scroll">
            <button
              v-for="r in runs"
              :key="r.id"
              type="button"
              class="run-row"
              :class="{ 'is-selected': selectedRunId === r.id }"
              @click="selectRun(r.id)"
            >
              <div class="run-row-top">
                <span class="mono-text run-id">{{ r.id.slice(0, 14) }}</span>
                <span class="aqa-pill" :class="getRunStatusMeta(r.status).pillClass">
                  <span v-if="getRunStatusMeta(r.status).running" class="pulse-dot" />
                  {{ getRunStatusMeta(r.status).label }}
                </span>
              </div>
              <div class="run-row-mode">
                <el-tag size="small" effect="plain">{{ getRunModeLabel(r.mode) }}</el-tag>
                <span class="tabular-nums text-muted">
                  {{ formatDuration(getRunDurationMs(r.startedAt, r.finishedAt)) }}
                </span>
              </div>
              <div v-if="getSidebarRunTokens(r) > 0" class="run-row-llm">
                <span class="aqa-pill aqa-pill--purple tabular-nums">
                  <el-icon :size="12"><MagicStick /></el-icon>
                  大模型消耗 {{ formatTokenCount(getSidebarRunTokens(r)) }} Token
                </span>
              </div>
              <div class="run-row-prompt">{{ r.prompt || '结构化测试计划执行' }}</div>
              <div class="run-row-time tabular-nums">{{ formatDateTime(r.createdAt) }}</div>
            </button>
          </div>

          <el-empty v-else :image-size="64" description="暂无执行批次">
            <el-button type="primary" size="small" @click="router.push('/autonomous-testing')">
              发起测试
            </el-button>
          </el-empty>
        </div>

        <!-- 右侧执行详情工作台 -->
        <div v-loading="loadingDetail" class="aqa-card run-detail-panel">
          <template v-if="runDetail">
            <div class="detail-head">
              <div>
                <div class="detail-title-row">
                  <h2 class="aqa-card-title">批次 {{ runDetail.id.slice(0, 16) }}</h2>
                  <span class="aqa-pill" :class="getRunStatusMeta(runDetail.status).pillClass">
                    {{ getRunStatusMeta(runDetail.status).label }}
                  </span>
                  <el-tag size="small" effect="plain">{{ getRunModeLabel(runDetail.mode) }}</el-tag>
                </div>
                <p class="detail-prompt">{{ runDetail.prompt || '自动化测试套件执行' }}</p>
              </div>

              <div class="detail-badges">
                <!-- SHA-256 冻结期望校验完整性徽章 -->
                <span
                  v-if="frozenIntegrity.status === 'INTACT'"
                  class="aqa-pill aqa-pill--success tabular-nums"
                >
                  <el-icon :size="13"><Lock /></el-icon>
                  冻结期望校验完整 ({{ frozenIntegrity.verified }}/{{ frozenIntegrity.total }})
                </span>
                <span
                  v-else-if="frozenIntegrity.status === 'WARN'"
                  class="aqa-pill aqa-pill--warning tabular-nums"
                >
                  <el-icon :size="13"><Unlock /></el-icon>
                  冻结期望校验 ({{ frozenIntegrity.verified }}/{{ frozenIntegrity.total }})
                </span>
                <span v-else class="aqa-pill aqa-pill--neutral">
                  <el-icon :size="13"><Lock /></el-icon>
                  冻结期望待记录
                </span>

                <!-- SSE 连接指示器 -->
                <span
                  class="aqa-pill"
                  :class="
                    sseState === 'OPEN'
                      ? 'aqa-pill--success'
                      : sseState === 'ERROR'
                        ? 'aqa-pill--warning'
                        : 'aqa-pill--neutral'
                  "
                >
                  <el-icon :size="13"><Connection /></el-icon>
                  {{
                    sseState === 'OPEN'
                      ? 'SSE 实时连接中'
                      : sseState === 'CONNECTING'
                        ? 'SSE 连接中'
                        : sseState === 'ERROR'
                          ? 'SSE 已断开'
                          : 'SSE 已完成'
                  }}
                </span>

                <el-button size="small" :icon="Refresh" @click="loadRunDetail(runDetail.id, true)">
                  重连 / 刷新
                </el-button>
              </div>
            </div>

            <!-- 6 态判定统计条 -->
            <div class="verdict-strip">
              <div v-for="v in ALL_VERDICTS" :key="v" class="verdict-cell">
                <span class="aqa-pill" :class="getVerdictMeta(v).pillClass">{{ v }}</span>
                <strong class="tabular-nums">{{ verdictCounts[v] }}</strong>
              </div>
            </div>

            <!-- 大模型驱动与 Token 消耗 KPI 监控条（仅当批次含 llmUsage 时呈现） -->
            <section v-if="runLlmUsage" class="llm-usage-strip">
              <div class="llm-strip-head">
                <div class="llm-strip-title-group">
                  <el-icon :size="16" color="#6d28d9"><MagicStick /></el-icon>
                  <h3 class="llm-strip-title">大模型驱动与 Token 消耗</h3>
                  <span
                    class="aqa-pill"
                    :class="
                      runLlmUsage.remoteCalls > 0
                        ? 'aqa-pill--purple'
                        : runLlmUsage.fallbackCalls > 0
                          ? 'aqa-pill--warning'
                          : 'aqa-pill--info'
                    "
                  >
                    {{
                      runLlmUsage.remoteCalls > 0
                        ? '远程大模型驱动'
                        : runLlmUsage.fallbackCalls > 0
                          ? '本地启发式兜底'
                          : '模型网关已启用'
                    }}
                  </span>
                  <span
                    v-if="runLlmUsage.estimatedCostUsd && runLlmUsage.estimatedCostUsd > 0"
                    class="aqa-pill aqa-pill--neutral tabular-nums"
                  >
                    估算费用 {{ formatUsdCost(runLlmUsage.estimatedCostUsd) }}
                  </span>
                </div>

                <!-- 调用模型与路由档位清单 -->
                <div class="llm-model-chips">
                  <span class="llm-chips-label">调用模型清单</span>
                  <template v-if="llmModelEntries.length > 0">
                    <span
                      v-for="item in llmModelEntries"
                      :key="item.model"
                      class="llm-model-chip tabular-nums"
                    >
                      <span class="mono-text llm-model-name">{{ item.model }}</span>
                      <span class="llm-model-stat">
                        {{ item.calls }} 次 · {{ formatTokenCount(item.totalTokens) }} Token
                      </span>
                    </span>
                  </template>
                  <span v-else class="text-muted">暂未记录具体模型调用</span>
                  <span
                    v-for="tierItem in llmTierEntries"
                    :key="tierItem.tier"
                    class="aqa-pill aqa-pill--info tabular-nums"
                  >
                    {{ tierItem.label }} {{ tierItem.calls }} 次
                  </span>
                </div>
              </div>

              <!-- 4 项核心大模型遥测指标卡片 -->
              <div class="llm-kpi-grid">
                <!-- KPI 1: 远程大模型网关调用次数与本地启发式兜底对比 -->
                <div class="llm-kpi-cell">
                  <div class="llm-kpi-label">远程大模型调用 / 本地兜底</div>
                  <div class="llm-kpi-value tabular-nums">
                    {{ runLlmUsage.remoteCalls }}
                    <span class="llm-kpi-unit">次远程</span>
                  </div>
                  <div class="llm-kpi-meta tabular-nums">
                    累计调用 {{ runLlmUsage.calls }} 次 · 本地兜底 {{ runLlmUsage.fallbackCalls }} 次
                  </div>
                </div>

                <!-- KPI 2: 累计 Token 消耗及输入输出明细 -->
                <div class="llm-kpi-cell">
                  <div class="llm-kpi-label">累计总 Token 消耗</div>
                  <div class="llm-kpi-value tabular-nums">
                    {{ formatTokenCount(runLlmUsage.totalTokens) }}
                    <span class="llm-kpi-unit">Token</span>
                  </div>
                  <div class="llm-kpi-meta tabular-nums">
                    输入 Prompt {{ formatTokenCount(runLlmUsage.promptTokens) }} · 输出 Completion
                    {{ formatTokenCount(runLlmUsage.completionTokens) }}
                  </div>
                </div>

                <!-- KPI 3: AI 规划决策与语义审页执行轮次 -->
                <div class="llm-kpi-cell">
                  <div class="llm-kpi-label">AI 规划决策与语义审页</div>
                  <div class="llm-kpi-value tabular-nums">
                    {{ runLlmInsights.length }}
                    <span class="llm-kpi-unit">条记录</span>
                  </div>
                  <div class="llm-kpi-meta tabular-nums">
                    规划决策 {{ planningInsightsCount }} 次 · 语义审页 {{ semanticAuditInsightsCount }} 次
                  </div>
                </div>

                <!-- KPI 4: AI 检出缺陷数与缺陷中心直达入口 -->
                <div class="llm-kpi-cell">
                  <div class="llm-kpi-label">AI 检出缺陷数</div>
                  <div
                    class="llm-kpi-value tabular-nums"
                    :class="{ 'is-danger-value': aiDetectedDefectCount > 0 }"
                  >
                    {{ aiDetectedDefectCount }}
                    <span class="llm-kpi-unit">项</span>
                  </div>
                  <div class="llm-kpi-meta llm-kpi-meta-action tabular-nums">
                    <template v-if="hasPromotedDefects">
                      <span>已入缺陷中心 {{ promotedDefectCount }} 条</span>
                      <el-button type="primary" link size="small" @click="goToDefectsCenter">
                        查看缺陷中心
                      </el-button>
                    </template>
                    <template v-else>
                      探索捕获异常共 {{ explorationGraph?.anomalies.length ?? 0 }} 条
                    </template>
                  </div>
                </div>
              </div>
            </section>

            <!-- 详情多视图标签栏：实时流 / AI 洞察 / 8 层验证 / 探索状态图 / 截图证据 -->
            <el-tabs v-model="detailTab">
              <!-- Tab 1: 实时 SSE 日志流（高亮 LLM_DECISION 与 LLM_SEMANTIC_AUDIT 事件） -->
              <el-tab-pane :label="`实时 SSE 日志流 (${streamEvents.length})`" name="stream">
                <!-- 日志级别与 AI 推理事件筛选工具栏 -->
                <div class="stream-toolbar">
                  <el-radio-group v-model="levelFilter" size="small">
                    <el-radio-button value="ALL">全部</el-radio-button>
                    <el-radio-button value="LLM">
                      AI 推理与审页 ({{ llmStreamEventCount }})
                    </el-radio-button>
                    <el-radio-button value="INFO">INFO</el-radio-button>
                    <el-radio-button value="WARN">WARN</el-radio-button>
                    <el-radio-button value="ERROR">ERROR</el-radio-button>
                  </el-radio-group>
                  <el-checkbox v-model="autoScroll">自动滚动到底部</el-checkbox>
                </div>

                <!-- 暗色高对比度 SSE 实时事件终端容器 -->
                <div ref="logContainerRef" class="sse-terminal">
                  <div v-if="filteredEvents.length === 0" class="sse-empty">
                    等待 SSE 事件流推送（/api/v1/test-runs/{{ runDetail.id }}/stream）...
                  </div>
                  <!-- 逐条事件行：自动识别 AI 路径决策 / AI 语义审页并渲染内联遥测标签 -->
                  <div
                    v-for="ev in filteredEvents"
                    :key="ev.id"
                    class="sse-line"
                    :class="getEventLineClasses(ev)"
                  >
                    <span class="sse-time tabular-nums">{{ formatDateTime(ev.timestamp).slice(11) }}</span>
                    <span class="sse-level">[{{ ev.level }}]</span>
                    <span
                      v-if="getSseEventTypeMeta(ev.eventType).isLlm"
                      class="sse-llm-badge"
                      :class="
                        getSseEventTypeMeta(ev.eventType).variant === 'audit'
                          ? 'sse-llm-badge--audit'
                          : 'sse-llm-badge--decision'
                      "
                    >
                      {{ getSseEventTypeMeta(ev.eventType).label }}
                    </span>
                    <span v-else class="sse-source">[{{ ev.source }}/{{ ev.eventType }}]</span>
                    <span class="sse-msg">{{ ev.message }}</span>
                    <span
                      v-for="chip in extractSseLlmTelemetry(ev)"
                      :key="chip"
                      class="sse-telemetry-chip tabular-nums"
                    >
                      {{ chip }}
                    </span>
                  </div>
                </div>
              </el-tab-pane>

              <!-- Tab 2: AI 探索决策与语义审页记录（按步骤还原大模型路径规划与审页结论） -->
              <el-tab-pane v-if="showLlmInsightsTab" name="llm-insights">
                <template #label>
                  <span class="tab-label tabular-nums">
                    <el-icon><MagicStick /></el-icon>
                    AI 探索决策与语义审页记录 ({{ runLlmInsights.length }})
                  </span>
                </template>

                <!-- 任务类型筛选与整体耗时/Token/问题汇总栏 -->
                <div class="llm-insights-toolbar">
                  <el-radio-group v-model="insightKindFilter" size="small">
                    <el-radio-button value="ALL">
                      全部 ({{ runLlmInsights.length }})
                    </el-radio-button>
                    <el-radio-button value="PLANNING">
                      规划决策 ({{ planningInsightsCount }})
                    </el-radio-button>
                    <el-radio-button value="SEMANTIC_AUDIT">
                      语义审页 ({{ semanticAuditInsightsCount }})
                    </el-radio-button>
                  </el-radio-group>

                  <div class="aqa-toolbar-group">
                    <span class="aqa-pill aqa-pill--neutral tabular-nums">
                      平均耗时 {{ formatDuration(avgInsightLatencyMs) }}
                    </span>
                    <span class="aqa-pill aqa-pill--purple tabular-nums">
                      记录消耗 {{ formatTokenCount(totalInsightTokens) }} Token
                    </span>
                    <span
                      class="aqa-pill tabular-nums"
                      :class="totalInsightFindings > 0 ? 'aqa-pill--danger' : 'aqa-pill--success'"
                    >
                      审页发现 {{ totalInsightFindings }} 项问题
                    </span>
                  </div>
                </div>

                <!-- AI 决策与语义审页明细数据表 -->
                <el-table
                  v-if="filteredLlmInsights.length > 0"
                  :data="filteredLlmInsights"
                  size="small"
                  border
                  stripe
                >
                  <!-- 列 1: 探索步骤序号 -->
                  <el-table-column label="步骤" width="70">
                    <template #default="{ row, $index }">
                      <span class="mono-text tabular-nums">#{{ row.step ?? ($index + 1) }}</span>
                    </template>
                  </el-table-column>

                  <!-- 列 2: 任务类型徽章（规划决策 / 语义审页） -->
                  <el-table-column label="任务类型" width="106">
                    <template #default="{ row }">
                      <span class="aqa-pill" :class="getLlmInsightKindMeta(row.kind).pillClass">
                        {{ getLlmInsightKindMeta(row.kind).label }}
                      </span>
                    </template>
                  </el-table-column>

                  <!-- 列 3: 当前操作登录角色 -->
                  <el-table-column label="登录角色" width="116" show-overflow-tooltip>
                    <template #default="{ row }">
                      <span class="aqa-pill aqa-pill--neutral">{{ row.actorRole || '-' }}</span>
                    </template>
                  </el-table-column>

                  <!-- 列 4: 规范前端路由 -->
                  <el-table-column label="页面路由" min-width="150" show-overflow-tooltip>
                    <template #default="{ row }">
                      <span class="mono-text">{{ row.route || '-' }}</span>
                    </template>
                  </el-table-column>

                  <!-- 列 5: 实际调用大模型与兜底状态 -->
                  <el-table-column label="调用模型" width="185">
                    <template #default="{ row }">
                      <div class="model-cell-stack">
                        <span
                          class="aqa-pill"
                          :class="row.fallbackUsed ? 'aqa-pill--warning' : 'aqa-pill--purple'"
                        >
                          <span class="mono-text">{{ row.model }}</span>
                        </span>
                        <span v-if="row.fallbackUsed" class="text-muted">已触发本地兜底</span>
                      </div>
                    </template>
                  </el-table-column>

                  <!-- 列 6: 模型推理耗时 -->
                  <el-table-column label="耗时" width="90" align="right">
                    <template #default="{ row }">
                      <span class="mono-text tabular-nums">{{ formatDuration(row.latencyMs) }}</span>
                    </template>
                  </el-table-column>

                  <!-- 列 7: 总 Token 与输入输出拆分 -->
                  <el-table-column label="Token 消耗" width="148">
                    <template #default="{ row }">
                      <div class="token-cell-stack tabular-nums">
                        <strong class="mono-text">{{ formatTokenCount(row.totalTokens) }}</strong>
                        <span
                          v-if="row.promptTokens !== undefined || row.completionTokens !== undefined"
                          class="text-muted"
                        >
                          入 {{ formatTokenCount(row.promptTokens) }} / 出
                          {{ formatTokenCount(row.completionTokens) }}
                        </span>
                      </div>
                    </template>
                  </el-table-column>

                  <!-- 列 8: AI 推理结论、检出问题数与时间戳 -->
                  <el-table-column label="AI 推理结论与发现问题" min-width="260">
                    <template #default="{ row }">
                      <div class="insight-summary-cell">
                        <div class="insight-summary-text">{{ row.summary || '已完成本步 AI 决策与页面审阅' }}</div>
                        <div class="insight-summary-meta">
                          <span
                            v-if="row.findingsCount && row.findingsCount > 0"
                            class="aqa-pill aqa-pill--danger tabular-nums"
                          >
                            发现 {{ row.findingsCount }} 项问题
                          </span>
                          <span
                            v-else-if="(row.kind || '').toUpperCase() === 'SEMANTIC_AUDIT'"
                            class="aqa-pill aqa-pill--success"
                          >
                            页面语义正常
                          </span>
                          <span v-if="row.timestamp" class="text-muted tabular-nums">
                            {{ formatDateTime(row.timestamp) }}
                          </span>
                        </div>
                      </div>
                    </template>
                  </el-table-column>
                </el-table>

                <el-empty
                  v-else
                  description="当前筛选条件下暂无 AI 探索规划决策或语义审页记录"
                />
              </el-tab-pane>

              <!-- Tab 3: 步骤执行时间线 + 8 层独立验证明细 (P0 / P1 / P2) -->
              <el-tab-pane
                :label="`步骤与 8 层验证 (${runDetail.executions?.length ?? 0})`"
                name="timeline"
              >
                <el-collapse v-if="(runDetail.executions?.length ?? 0) > 0">
                  <el-collapse-item
                    v-for="ex in runDetail.executions"
                    :key="ex.id"
                    :name="ex.id"
                  >
                    <template #title>
                      <div class="exec-collapse-title">
                        <span class="aqa-pill" :class="getVerdictMeta(ex.verdict).pillClass">
                          {{ getVerdictMeta(ex.verdict).label }}
                        </span>
                        <strong class="exec-case-name">{{ formatExecutionTitle(ex) }}</strong>
                        <span
                          class="aqa-pill"
                          :class="ex.frozenHashVerified ? 'aqa-pill--success' : 'aqa-pill--warning'"
                        >
                          <el-icon :size="12"><Lock v-if="ex.frozenHashVerified" /><Unlock v-else /></el-icon>
                          {{ ex.frozenHashVerified ? 'SHA-256 已验' : '未验哈希' }}
                        </span>
                        <span
                          v-if="getExecutionOracleView(ex).assertionResults.length > 0"
                          class="aqa-pill aqa-pill--info tabular-nums"
                        >
                          断言 {{ getExecutionOracleView(ex).passedCount }}/{{ getExecutionOracleView(ex).assertionResults.length }}
                        </span>
                        <span class="tabular-nums text-muted">
                          {{ formatDuration(ex.durationMs) }}
                        </span>
                      </div>
                    </template>

                    <div class="exec-detail-inner">
                      <el-alert
                        v-if="ex.errorMessage"
                        type="error"
                        :title="ex.errorMessage"
                        :closable="false"
                        show-icon
                        style="margin-bottom: 10px"
                      />

                      <!-- 8 层独立验证明细 (P0 / P1 / P2) 表格区 -->
                      <div v-if="getExecutionOracleView(ex).hasData" class="oracle-panel">
                        <div class="oracle-panel-head">
                          <div class="aqa-toolbar-group">
                            <span class="sub-label" style="margin: 0">8 层独立验证明细 (P0 / P1 / P2)</span>
                            <span class="aqa-pill aqa-pill--success tabular-nums">
                              通过 {{ getExecutionOracleView(ex).passedCount }}
                            </span>
                            <span class="aqa-pill aqa-pill--danger tabular-nums">
                              失败 {{ getExecutionOracleView(ex).failedCount }}
                            </span>
                            <span class="aqa-pill aqa-pill--warning tabular-nums">
                              待定 {{ getExecutionOracleView(ex).inconclusiveCount }}
                            </span>
                            <span
                              v-if="getExecutionOracleView(ex).p0FailedCount > 0"
                              class="aqa-pill aqa-pill--danger tabular-nums"
                            >
                              P0 阻断失败 {{ getExecutionOracleView(ex).p0FailedCount }}
                            </span>
                          </div>

                          <el-radio-group
                            :model-value="getOraclePriorityFilter(ex.id)"
                            size="small"
                            @update:model-value="(val: string | number | boolean | undefined) => setOraclePriorityFilter(ex.id, String(val ?? 'ALL'))"
                          >
                            <el-radio-button value="ALL">全部</el-radio-button>
                            <el-radio-button value="P0">P0</el-radio-button>
                            <el-radio-button value="P1">P1</el-radio-button>
                            <el-radio-button value="P2">P2</el-radio-button>
                          </el-radio-group>
                        </div>

                        <!-- 按 Oracle 层级汇总徽章条 -->
                        <div
                          v-if="getExecutionOracleView(ex).layerBreakdown.length > 0"
                          class="oracle-layer-strip"
                        >
                          <div
                            v-for="lb in getExecutionOracleView(ex).layerBreakdown"
                            :key="lb.layer"
                            class="oracle-layer-pill"
                          >
                            <span>{{ getOracleLayerLabel(lb.layer) }}</span>
                            <span class="aqa-pill tabular-nums" :class="getVerdictMeta(lb.verdict).pillClass">
                              {{ lb.passed }}/{{ lb.total }}
                            </span>
                          </div>
                        </div>

                        <!-- 每条冻结断言预期 vs 实际比对明细表 -->
                        <el-table
                          v-if="getExecutionOracleView(ex).filteredAssertions.length > 0"
                          :data="getExecutionOracleView(ex).filteredAssertions"
                          size="small"
                          border
                          stripe
                        >
                          <el-table-column label="级别" width="70">
                            <template #default="{ row }">
                              <span
                                class="aqa-pill"
                                :class="
                                  row.priority === 'P0'
                                    ? 'aqa-pill--danger'
                                    : row.priority === 'P1'
                                      ? 'aqa-pill--warning'
                                      : 'aqa-pill--neutral'
                                "
                              >
                                {{ row.priority || 'P1' }}
                              </span>
                            </template>
                          </el-table-column>
                          <el-table-column label="Oracle 验证层" width="140">
                            <template #default="{ row }">{{ getOracleLayerLabel(row.layer) }}</template>
                          </el-table-column>
                          <el-table-column label="冻结断言" min-width="150" show-overflow-tooltip>
                            <template #default="{ row }">
                              <span class="mono-text">{{ row.name || row.assertionId || row.assertionKey || '-' }}</span>
                            </template>
                          </el-table-column>
                          <el-table-column label="判定" width="120">
                            <template #default="{ row }">
                              <span class="aqa-pill" :class="getVerdictMeta(row.verdict).pillClass">
                                {{ row.verdict }}
                              </span>
                            </template>
                          </el-table-column>
                          <el-table-column label="冻结预期 (Expected)" min-width="140" show-overflow-tooltip>
                            <template #default="{ row }">
                              <span class="mono-text">{{ safeJsonStringify(row.expected, 0) || '-' }}</span>
                            </template>
                          </el-table-column>
                          <el-table-column label="实际观测 (Actual)" min-width="140" show-overflow-tooltip>
                            <template #default="{ row }">
                              <span class="mono-text">{{ safeJsonStringify(row.actual, 0) || '-' }}</span>
                            </template>
                          </el-table-column>
                          <el-table-column prop="message" label="校验说明" min-width="180" show-overflow-tooltip />
                        </el-table>
                        <div v-else class="text-muted">当前优先级筛选下无断言记录</div>
                      </div>

                      <!-- 步骤执行时间线 -->
                      <div class="sub-label" style="margin-top: 12px">执行步骤轨迹 ({{ ex.stepExecutions?.length ?? 0 }})</div>
                      <el-timeline v-if="(ex.stepExecutions?.length ?? 0) > 0">
                        <el-timeline-item
                          v-for="st in ex.stepExecutions"
                          :key="st.id"
                          :type="
                            st.verdict === 'PASSED'
                              ? 'success'
                              : st.verdict === 'FAILED' || st.verdict === 'INFRA_ERROR'
                                ? 'danger'
                                : 'warning'
                          "
                          :timestamp="formatDuration(st.durationMs)"
                        >
                          <div class="step-card">
                            <div class="step-head">
                              <span class="mono-text">#{{ st.stepIndex + 1 }} {{ st.action }}</span>
                              <div class="aqa-toolbar-group">
                                <span v-if="st.runnerName" class="aqa-pill aqa-pill--neutral">
                                  {{ st.runnerName }}
                                </span>
                                <span class="aqa-pill" :class="getVerdictMeta(st.verdict).pillClass">
                                  {{ st.verdict }}
                                </span>
                              </div>
                            </div>
                            <pre v-if="st.errorJson" class="aqa-code-block-light step-err">{{ safeJsonStringify(st.errorJson) }}</pre>
                            <pre v-else-if="st.outputJson" class="aqa-code-block-light">{{ safeJsonStringify(st.outputJson) }}</pre>
                          </div>
                        </el-timeline-item>
                      </el-timeline>
                      <div v-else class="text-muted">该用例未产生细分步骤记录</div>
                    </div>
                  </el-collapse-item>
                </el-collapse>
                <el-empty v-else description="当前批次尚未产出用例执行记录" />
              </el-tab-pane>

              <!-- Tab 4: 自主探索状态图 (Exploration State Graph - ECharts) 与异常清单 -->
              <el-tab-pane
                v-if="showExplorationTab"
                name="exploration"
              >
                <template #label>
                  <span class="tab-label tabular-nums">
                    <el-icon><Compass /></el-icon>
                    自主探索状态图 ({{ explorationGraph?.states.length ?? 0 }} 状态 / {{ explorationGraph?.transitions.length ?? 0 }} 边)
                  </span>
                </template>

                <template
                  v-if="
                    explorationGraph &&
                    (explorationGraph.states.length > 0 || explorationGraph.anomalies.length > 0)
                  "
                >
                  <!-- 探索状态拓扑图区域（仅当存在状态节点时渲染 ECharts 图谱与指纹审查器） -->
                  <template v-if="explorationGraph.states.length > 0">
                    <!-- 探索角色筛选与力导向/环形布局切换工具栏 -->
                    <div class="explore-toolbar">
                      <div class="persona-badge-bar">
                        <button
                          type="button"
                          class="persona-filter-chip"
                          :class="{ 'is-active': selectedExplorePersona === 'ALL' }"
                          @click="selectedExplorePersona = 'ALL'"
                        >
                          全部角色 ({{ explorationGraph.states.length }})
                        </button>
                        <button
                          v-for="p in explorationPersonas"
                          :key="p"
                          type="button"
                          class="persona-filter-chip"
                          :class="{ 'is-active': selectedExplorePersona === p }"
                          @click="selectedExplorePersona = p"
                        >
                          <span
                            class="persona-color-dot"
                            :style="{ backgroundColor: PERSONA_COLORS[p] || '#2563eb' }"
                          />
                          {{ getPersonaLabel(p) }}
                        </button>
                      </div>
                      <el-radio-group v-model="exploreLayout" size="small">
                        <el-radio-button value="force">力导向</el-radio-button>
                        <el-radio-button value="circular">环形</el-radio-button>
                      </el-radio-group>
                    </div>

                    <!-- 状态图主体与右侧状态指纹审查卡片 -->
                    <div class="explore-grid">
                      <div class="explore-chart-box">
                        <EChartBox
                          :option="explorationGraphOption"
                          height="440px"
                          @chart-click="handleExploreGraphClick"
                        />
                      </div>
                      <div class="explore-inspector">
                        <div class="sub-label">状态指纹审查器 (点击图谱节点切换)</div>
                        <template v-if="inspectedStateNode">
                          <el-descriptions :column="1" border size="small">
                            <el-descriptions-item label="规范路由">
                              <span class="mono-text">{{ inspectedStateNode.canonicalRoute }}</span>
                            </el-descriptions-item>
                            <el-descriptions-item label="状态指纹">
                              <span class="mono-text">{{ inspectedStateNode.fingerprint.slice(0, 18) }}</span>
                            </el-descriptions-item>
                            <el-descriptions-item label="发现角色">
                              <span class="aqa-pill aqa-pill--info">
                                {{ getPersonaLabel(inspectedStateNode.discoveredByPersona) }}
                              </span>
                            </el-descriptions-item>
                            <el-descriptions-item v-if="inspectedStateNode.actorRole" label="登录角色">
                              <span class="aqa-pill aqa-pill--neutral">
                                {{ inspectedStateNode.actorRole }}
                              </span>
                            </el-descriptions-item>
                            <el-descriptions-item label="深度 / 控件 / 访问">
                              <span class="tabular-nums">
                                深度 {{ inspectedStateNode.depth ?? 0 }} ·
                                {{ inspectedStateNode.controlCount ?? 0 }} 控件 ·
                                访问 {{ inspectedStateNode.visitedCount ?? 1 }} 次
                              </span>
                            </el-descriptions-item>
                            <el-descriptions-item v-if="inspectedStateNode.title" label="页面标题">
                              {{ inspectedStateNode.title }}
                            </el-descriptions-item>
                          </el-descriptions>

                          <!-- 状态节点关联截图缩略图（支持点击灯箱大图预览） -->
                          <div v-if="inspectedStateNode.evidenceId" class="state-thumb-wrap">
                            <el-image
                              :src="api.getEvidenceFileUrl(inspectedStateNode.evidenceId)"
                              :preview-src-list="[api.getEvidenceFileUrl(inspectedStateNode.evidenceId)]"
                              fit="cover"
                              class="state-thumb"
                            />
                          </div>
                        </template>
                        <el-empty v-else :image-size="48" description="点击左侧状态节点查看详情" />
                      </div>
                    </div>
                  </template>

                  <!-- AI 推理明细快速切换条（当存在 AI 决策或审页记录时提供一键联动） -->
                  <div v-if="runLlmInsights.length > 0" class="explore-llm-shortcut">
                    <div class="aqa-toolbar-group">
                      <el-icon :size="15" color="#6d28d9"><DataAnalysis /></el-icon>
                      <span class="tabular-nums">
                        本轮探索共产生 {{ runLlmInsights.length }} 条 AI 决策与语义审页记录（规划
                        {{ planningInsightsCount }} 次 · 审页 {{ semanticAuditInsightsCount }} 次）
                      </span>
                    </div>
                    <el-button
                      type="primary"
                      link
                      size="small"
                      :icon="Right"
                      @click="detailTab = 'llm-insights'"
                    >
                      查看 AI 探索决策与语义审页记录
                    </el-button>
                  </div>

                  <!-- 探索异常清单（支持中文化分类徽章、登录角色、检出模型、修复建议与缺陷中心跳转） -->
                  <div v-if="explorationGraph.anomalies.length > 0" class="anomaly-box">
                    <!-- 异常标题栏与缺陷中心一键直达按钮 -->
                    <div class="anomaly-head">
                      <div class="sub-label anomaly-title">
                        <el-icon :size="14" color="#b91c1c"><WarningFilled /></el-icon>
                        <span class="tabular-nums">
                          自主探索捕获异常 ({{ explorationGraph.anomalies.length }})
                        </span>
                        <span
                          v-if="aiDetectedAnomalyRowCount > 0"
                          class="aqa-pill aqa-pill--purple tabular-nums"
                        >
                          AI 检出 {{ aiDetectedAnomalyRowCount }} 项
                        </span>
                        <span
                          v-if="hasPromotedDefects"
                          class="aqa-pill aqa-pill--danger tabular-nums"
                        >
                          已晋升缺陷 {{ promotedDefectCount }} 条
                        </span>
                      </div>

                      <el-button
                        v-if="hasPromotedDefects"
                        type="danger"
                        plain
                        size="small"
                        :icon="Right"
                        @click="goToDefectsCenter"
                      >
                        查看缺陷中心
                      </el-button>
                    </div>

                    <!-- 探索异常明细数据表 -->
                    <el-table :data="explorationGraph.anomalies" size="small" border stripe>
                      <!-- 异常严重等级徽章列 -->
                      <el-table-column label="级别" width="92">
                        <template #default="{ row }">
                          <span class="aqa-pill" :class="getSeverityMeta(row.severity).pillClass">
                            {{ getSeverityMeta(row.severity).label }}
                          </span>
                        </template>
                      </el-table-column>

                      <!-- 中文化异常类型徽章与命中规则编码列 -->
                      <el-table-column label="异常类型" width="160">
                        <template #default="{ row }">
                          <div class="anomaly-kind-cell">
                            <span
                              class="aqa-pill"
                              :class="getExplorationAnomalyKindMeta(row.kind).pillClass"
                            >
                              {{ getExplorationAnomalyKindMeta(row.kind).label }}
                            </span>
                            <span v-if="row.ruleCode" class="mono-text text-muted">
                              规则 {{ row.ruleCode }}
                            </span>
                          </div>
                        </template>
                      </el-table-column>

                      <!-- 探索用户画像与登录账号角色列 -->
                      <el-table-column label="探索角色 / 登录账号" width="150">
                        <template #default="{ row }">
                          <div class="anomaly-actor-cell">
                            <span>{{ getPersonaLabel(row.persona) }}</span>
                            <span v-if="row.actorRole" class="aqa-pill aqa-pill--neutral">
                              {{ row.actorRole }}
                            </span>
                          </div>
                        </template>
                      </el-table-column>

                      <!-- 检出大模型徽章与置信度列 -->
                      <el-table-column label="检出模型" width="166">
                        <template #default="{ row }">
                          <div class="model-cell-stack">
                            <span v-if="row.llmModel" class="aqa-pill aqa-pill--purple">
                              <el-icon :size="12"><MagicStick /></el-icon>
                              <span class="mono-text">{{ row.llmModel }}</span>
                            </span>
                            <span v-else class="aqa-pill aqa-pill--neutral">确定性探针</span>
                            <span
                              v-if="row.confidence !== undefined"
                              class="text-muted tabular-nums"
                            >
                              置信度 {{ formatConfidencePercent(row.confidence) }}
                            </span>
                          </div>
                        </template>
                      </el-table-column>

                      <!-- 发生异常的前端页面路由列 -->
                      <el-table-column prop="route" label="页面路由" min-width="145" show-overflow-tooltip>
                        <template #default="{ row }">
                          <span class="mono-text">{{ row.route || '-' }}</span>
                        </template>
                      </el-table-column>

                      <!-- 异常标题、现象描述与 AI 修复建议列 -->
                      <el-table-column label="异常详情与修复建议" min-width="280">
                        <template #default="{ row }">
                          <div class="anomaly-detail-cell">
                            <div v-if="row.title" class="anomaly-item-title">{{ row.title }}</div>
                            <div class="anomaly-item-msg">{{ row.message }}</div>
                            <div v-if="row.remediation" class="anomaly-remediation">
                              <span class="anomaly-remediation-label">修复建议：</span>
                              <span>{{ row.remediation }}</span>
                            </div>
                          </div>
                        </template>
                      </el-table-column>

                      <!-- 已晋升缺陷直达缺陷中心操作列 -->
                      <el-table-column
                        v-if="hasPromotedDefects"
                        label="缺陷联动"
                        width="118"
                        align="center"
                      >
                        <template #default="{ row }">
                          <el-button
                            v-if="isAnomalyPromoted(row)"
                            type="primary"
                            link
                            size="small"
                            @click="goToDefectsCenter"
                          >
                            查看缺陷中心
                          </el-button>
                          <span v-else class="text-muted">仅探索记录</span>
                        </template>
                      </el-table-column>
                    </el-table>
                  </div>
                </template>
                <el-empty
                  v-else
                  description="该自主探索批次尚未上报状态指纹图（请等待探索任务完成或重新发起深度探索）"
                />
              </el-tab-pane>

              <!-- Tab 5: Playwright 截图与证据产物 -->
              <el-tab-pane
                :label="`Playwright 截图与证据 (${allEvidences.length})`"
                name="screenshots"
              >
                <div v-if="screenshotEvidences.length > 0" class="screenshot-grid">
                  <div v-for="(ev, idx) in screenshotEvidences" :key="ev.id" class="screenshot-card">
                    <el-image
                      :src="api.getEvidenceFileUrl(ev.id)"
                      :preview-src-list="screenshotPreviewUrls"
                      :initial-index="idx"
                      fit="cover"
                      class="screenshot-img"
                    >
                      <template #error>
                        <div class="img-fallback">
                          <el-icon :size="24"><Picture /></el-icon>
                          <span>截图加载失败</span>
                        </div>
                      </template>
                    </el-image>
                    <div class="screenshot-meta">
                      <strong>{{ ev.summary || ev.kind }}</strong>
                      <span class="mono-text text-muted">{{ ev.id.slice(0, 12) }} · {{ formatDateTime(ev.createdAt) }}</span>
                    </div>
                  </div>
                </div>

                <div v-if="otherEvidences.length > 0" class="other-evidences">
                  <h4 class="sub-label">其他采集证据文件 ({{ otherEvidences.length }})</h4>
                  <el-table :data="otherEvidences" size="small" border>
                    <el-table-column prop="kind" label="类型" width="140" />
                    <el-table-column prop="summary" label="摘要" min-width="200" show-overflow-tooltip />
                    <el-table-column prop="mimeType" label="MIME" width="140" />
                    <el-table-column label="SHA-256" width="160">
                      <template #default="{ row }">
                        <span class="mono-text">{{ row.sha256 ? `${row.sha256.slice(0, 14)}...` : '-' }}</span>
                      </template>
                    </el-table-column>
                    <el-table-column label="文件" width="100">
                      <template #default="{ row }">
                        <el-link
                          type="primary"
                          :href="api.getEvidenceFileUrl(row.id)"
                          target="_blank"
                        >
                          查看原文件
                        </el-link>
                      </template>
                    </el-table-column>
                  </el-table>
                </div>

                <el-empty
                  v-if="allEvidences.length === 0"
                  description="当前批次暂未采集到 Playwright 截图或证据产物"
                />
              </el-tab-pane>
            </el-tabs>
          </template>

          <el-empty v-else description="请从左侧选择一个测试执行批次查看实时流与步骤详情" />
        </div>
      </div>
    </template>
  </div>
</template>

<style scoped>
/* -------------------------------------------------------------------------- */
/* 1. 实时执行工作台双栏布局与左侧批次目录                                        */
/* -------------------------------------------------------------------------- */
/* 次要说明文字：保持不小于 12px 且满足 WCAG AA 对比度 */
.text-muted {
  color: var(--aqa-ink-muted);
  font-size: 12px;
}

/* 自定义标签页标题容器（图标与文字水平居中对齐） */
.tab-label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

/* 主工作台左右两栏网格：左侧 330px 固定批次目录，右侧自适应详情工作台 */
.exec-workspace {
  display: grid;
  grid-template-columns: 330px minmax(0, 1fr);
  gap: 16px;
}

/* 响应式断点：平板与窄屏下将左右工作台切换为上下堆叠 */
@media (max-width: 1120px) {
  .exec-workspace {
    grid-template-columns: 1fr;
  }
}

/* 批次目录与详情主面板统一最小高度以保持页面视觉稳定 */
.run-list-panel,
.run-detail-panel {
  min-height: 600px;
  display: flex;
  flex-direction: column;
}

/* 左侧批次滚动区域 */
.run-list-scroll {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 620px;
  overflow-y: auto;
}

/* 单个执行批次卡片按钮 */
.run-row {
  width: 100%;
  text-align: left;
  padding: 11px 12px;
  border-radius: 8px;
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-surface);
  cursor: pointer;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

/* 批次卡片悬停底色反馈 */
.run-row:hover {
  background: var(--aqa-bg-subtle);
}

/* 当前选中批次高亮边框与淡蓝底色 */
.run-row.is-selected {
  border-color: var(--aqa-primary);
  background: var(--aqa-primary-soft);
}

/* 批次卡片首行：短 ID 与运行状态胶囊 */
.run-row-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

/* 批次短 ID 加粗强调 */
.run-id {
  font-weight: 600;
  color: var(--aqa-ink-primary);
}

/* 批次模式标签与耗时同行排布 */
.run-row-mode {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

/* 左侧批次卡片内的大模型消耗角标行 */
.run-row-llm {
  display: flex;
  align-items: center;
  gap: 6px;
}

/* 批次提示词摘要最多展示两行，溢出省略 */
.run-row-prompt {
  font-size: 12px;
  color: var(--aqa-ink-secondary);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

/* 批次创建时间戳等宽弱化展示 */
.run-row-time {
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

/* 运行中批次的呼吸脉冲圆点 */
.pulse-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: currentColor;
  animation: pulse 1.2s infinite ease-in-out;
}

/* 脉冲透明度过渡关键帧 */
@keyframes pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.3; }
}

/* -------------------------------------------------------------------------- */
/* 2. 右侧批次头部、6 态判定条与 SSE 日志终端                                     */
/* -------------------------------------------------------------------------- */
/* 批次详情头部左右布局：左侧标题与指令，右侧校验与 SSE 状态徽章 */
.detail-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 14px;
}

/* 批次标题与状态/模式胶囊同行排列 */
.detail-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

/* 批次执行自然语言指令说明 */
.detail-prompt {
  margin: 6px 0 0;
  font-size: 13px;
  color: var(--aqa-ink-secondary);
}

/* 冻结期望完整性、SSE 状态与刷新按钮组 */
.detail-badges {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

/* 6 态严格测试判定统计条网格 */
.verdict-strip {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
  gap: 8px;
  margin-bottom: 14px;
  padding: 10px 12px;
  border-radius: 8px;
  background: var(--aqa-bg-subtle);
  border: 1px solid var(--aqa-border);
}

/* 单态判定计数单元格 */
.verdict-cell {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

/* 判定计数大号数字强调 */
.verdict-cell strong {
  font-size: 16px;
  color: var(--aqa-ink-primary);
}

/* -------------------------------------------------------------------------- */
/* 2B. 大模型驱动与 Token 消耗 KPI 监控条与 AI 决策记录区样式                       */
/* -------------------------------------------------------------------------- */
/* 大模型遥测监控条外框：浅底配淡紫全边框，清晰区分于普通判定条 */
.llm-usage-strip {
  margin-bottom: 14px;
  padding: 12px 14px;
  border-radius: var(--aqa-radius-md);
  border: 1px solid var(--aqa-purple-border);
  background: var(--aqa-bg-subtle);
  display: flex;
  flex-direction: column;
  gap: 12px;
}

/* 监控条头部：标题状态徽章与模型清单自适应换行 */
.llm-strip-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

/* 监控条左侧标题与网关模式标签组合 */
.llm-strip-title-group {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

/* 监控条二级标题字体规范 */
.llm-strip-title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--aqa-ink-primary);
}

/* 调用模型与网关档位标签条 */
.llm-model-chips {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

/* 模型清单前置提示文案 */
.llm-chips-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--aqa-ink-muted);
}

/* 单模型调用次数与 Token 胶囊标签 */
.llm-model-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 2px 10px;
  border-radius: 999px;
  border: 1px solid var(--aqa-purple-border);
  background: var(--aqa-bg-surface);
  font-size: 12px;
  color: var(--aqa-ink-secondary);
}

/* 模型名称紫色等宽加粗 */
.llm-model-name {
  font-weight: 600;
  color: var(--aqa-purple);
}

/* 模型调用统计辅助文案 */
.llm-model-stat {
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

/* 4 列响应式大模型 KPI 网格 */
.llm-kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 10px;
}

/* 单个大模型 KPI 指标子卡片 */
.llm-kpi-cell {
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-surface);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

/* KPI 指标中文标签 */
.llm-kpi-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--aqa-ink-muted);
}

/* KPI 核心主数值（搭配 tabular-nums 保证数字列齐） */
.llm-kpi-value {
  font-size: 20px;
  font-weight: 700;
  color: var(--aqa-ink-primary);
  line-height: 1.25;
  display: inline-flex;
  align-items: baseline;
  gap: 5px;
}

/* 发现 AI 检出缺陷时主数值切换为告警红色 */
.llm-kpi-value.is-danger-value {
  color: var(--aqa-danger);
}

/* KPI 主数值后缀单位 */
.llm-kpi-unit {
  font-size: 12px;
  font-weight: 500;
  color: var(--aqa-ink-muted);
}

/* KPI 底部拆解明细说明行 */
.llm-kpi-meta {
  font-size: 12px;
  color: var(--aqa-ink-secondary);
}

/* 含快捷跳转按钮的 KPI 底部操作行 */
.llm-kpi-meta-action {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  flex-wrap: wrap;
}

/* AI 探索决策与语义审页工具栏及表格单元格堆叠布局 */
.llm-insights-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}

/* 多行信息单元格统一纵向左对齐堆叠 */
.model-cell-stack,
.token-cell-stack,
.anomaly-kind-cell,
.anomaly-actor-cell {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
}

/* AI 推理结论与发现问题元信息组合单元 */
.insight-summary-cell {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

/* AI 推理结论正文排版 */
.insight-summary-text {
  font-size: 13px;
  color: var(--aqa-ink-primary);
  line-height: 1.5;
  word-break: break-word;
}

/* AI 审页结论下方状态徽章与时间行 */
.insight-summary-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

/* SSE 实时终端顶部筛选工具栏 */
.stream-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 10px;
}

/* SSE 实时终端日志配色：暗色底高对比文本，便于长时间巡检 */
.sse-terminal {
  background: #0f172a;
  color: #e2e8f0;
  border-radius: 8px;
  padding: 12px 14px;
  height: 410px;
  overflow-y: auto;
  font-family: var(--aqa-font-mono);
  font-size: 12px;
  line-height: 1.6;
}

/* 等待 SSE 推送时的占位提示 */
.sse-empty {
  color: #94a3b8;
}

/* 单行 SSE 结构化日志布局 */
.sse-line {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 8px;
  padding: 2px 6px;
  border-radius: 4px;
  word-break: break-word;
}

/* 时间戳与日志级别保持等宽不换行 */
.sse-time {
  color: #94a3b8;
  flex-shrink: 0;
}

/* 日志级别加粗不折叠 */
.sse-level {
  flex-shrink: 0;
  font-weight: 600;
}

/* 普通执行事件来源/类型蓝色提示 */
.sse-source {
  color: #93c5fd;
  flex-shrink: 0;
}

/* AI 路径决策 SSE 事件高亮行（全框半透明蓝边，无竖条纹） */
.log-llm-decision {
  background: rgba(37, 99, 235, 0.16);
  border: 1px solid rgba(96, 165, 250, 0.32);
  margin: 3px 0;
  padding: 4px 8px;
}

/* AI 语义审页 SSE 事件高亮行（全框半透明紫边，无竖条纹） */
.log-llm-audit {
  background: rgba(124, 58, 237, 0.18);
  border: 1px solid rgba(196, 181, 253, 0.34);
  margin: 3px 0;
  padding: 4px 8px;
}

/* SSE 内联中文 AI 事件胶囊徽章基础样式 */
.sse-llm-badge {
  display: inline-flex;
  align-items: center;
  padding: 0 7px;
  border-radius: 999px;
  font-family: var(--aqa-font-sans);
  font-size: 12px;
  font-weight: 600;
  flex-shrink: 0;
}

/* AI 路径决策蓝色胶囊变体 */
.sse-llm-badge--decision {
  background: rgba(59, 130, 246, 0.28);
  color: #bfdbfe;
  border: 1px solid rgba(147, 197, 253, 0.45);
}

/* AI 语义审页紫色胶囊变体 */
.sse-llm-badge--audit {
  background: rgba(139, 92, 246, 0.32);
  color: #e9d5ff;
  border: 1px solid rgba(216, 180, 254, 0.45);
}

/* SSE 终端内联模型与 Token 遥测小标签 */
.sse-telemetry-chip {
  display: inline-flex;
  align-items: center;
  padding: 0 6px;
  border-radius: 4px;
  font-size: 12px;
  color: #cbd5e1;
  background: rgba(148, 163, 184, 0.18);
  border: 1px solid rgba(148, 163, 184, 0.28);
  flex-shrink: 0;
}

/* 异常、告警与常规日志行的语义着色 */
.log-error .sse-level,
.log-error .sse-msg {
  color: #fca5a5;
}

/* 警告级别琥珀色着色 */
.log-warn .sse-level,
.log-warn .sse-msg {
  color: #fcd34d;
}

/* 常规信息级别绿色级别标 */
.log-info .sse-level {
  color: #86efac;
}

/* -------------------------------------------------------------------------- */
/* 3. 步骤时间线与 8 层 Oracle 独立验证面板                                       */
/* -------------------------------------------------------------------------- */
/* 用例折叠面板标题条：依次排布判定、名称、哈希校验、断言计数与耗时 */
.exec-collapse-title {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  width: 100%;
  padding-right: 12px;
}

/* 用例编码与名称字体规范 */
.exec-case-name {
  font-size: 13px;
  color: var(--aqa-ink-primary);
}

/* 折叠展开后的内边距 */
.exec-detail-inner {
  padding: 8px 4px;
}

/* 8 层独立验证明细外层卡片容器 */
.oracle-panel {
  padding: 12px 14px;
  border-radius: 8px;
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-subtle);
  display: flex;
  flex-direction: column;
  gap: 10px;
}

/* Oracle 面板头部：统计徽章与 P0/P1/P2 优先级筛选组 */
.oracle-panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

/* 按验证层汇总的胶囊横向排布区 */
.oracle-layer-strip {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

/* 单个 Oracle 验证层统计胶囊 */
.oracle-layer-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 6px;
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-surface);
  font-size: 12px;
  color: var(--aqa-ink-secondary);
}

/* 时间线单步执行卡片 */
.step-card {
  border: 1px solid var(--aqa-border);
  border-radius: 6px;
  padding: 10px 12px;
  background: var(--aqa-bg-subtle);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

/* 步骤卡片头部：序号动作与执行器判定标签 */
.step-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

/* 失败步骤错误载荷高亮代码块 */
.step-err {
  border-color: var(--aqa-danger-border);
  background: var(--aqa-danger-bg);
  color: var(--aqa-danger);
}

/* 区块小标题统一样式 */
.sub-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--aqa-ink-muted);
  margin: 0 0 6px;
}

/* -------------------------------------------------------------------------- */
/* 4. 自主探索状态图、状态审查器与异常详情样式                                      */
/* -------------------------------------------------------------------------- */
/* 状态图上方角色筛选与布局工具栏 */
.explore-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}

/* 角色筛选胶囊横排容器 */
.persona-badge-bar {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

/* 单个探索角色筛选按钮 */
.persona-filter-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-surface);
  color: var(--aqa-ink-secondary);
  font-size: 12px;
  cursor: pointer;
}

/* 当前激活角色筛选按钮反白高亮 */
.persona-filter-chip.is-active {
  background: var(--aqa-primary);
  border-color: var(--aqa-primary);
  color: #ffffff;
}

/* 角色对应色点标识 */
.persona-color-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
}

/* 状态图画布与右侧 300px 审查器双栏网格 */
.explore-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 300px;
  gap: 14px;
}

/* 中等宽度屏幕下将状态图与审查器改为上下排列 */
@media (max-width: 1280px) {
  .explore-grid {
    grid-template-columns: 1fr;
  }
}

/* 状态图容器与审查器统一浅底卡片风格 */
.explore-chart-box,
.explore-inspector {
  border: 1px solid var(--aqa-border);
  border-radius: var(--aqa-radius-md);
  padding: 12px;
  background: var(--aqa-bg-subtle);
}

/* 审查器关联截图外框 */
.state-thumb-wrap {
  margin-top: 10px;
  border: 1px solid var(--aqa-border);
  border-radius: 6px;
  overflow: hidden;
}

/* 审查器关联截图固定比例显示 */
.state-thumb {
  width: 100%;
  height: 150px;
  display: block;
}

/* 探索状态图内嵌 AI 洞察快速切换条 */
.explore-llm-shortcut {
  margin-top: 12px;
  padding: 10px 12px;
  border-radius: var(--aqa-radius-sm);
  border: 1px solid var(--aqa-purple-border);
  background: var(--aqa-purple-bg);
  color: var(--aqa-ink-primary);
  font-size: 13px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

/* 自主探索异常清单外层告警卡片 */
.anomaly-box {
  margin-top: 14px;
  padding: 12px;
  border-radius: var(--aqa-radius-md);
  border: 1px solid var(--aqa-danger-border);
  background: var(--aqa-danger-bg);
}

/* 探索异常区标题栏：左侧计数与 AI 徽章，右侧缺陷中心直达按钮 */
.anomaly-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}

/* 异常区标题与计数徽章组 */
.anomaly-title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin: 0;
  color: var(--aqa-danger);
}

/* 异常详情与修复建议排版 */
.anomaly-detail-cell {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

/* 异常项标题加粗展示 */
.anomaly-item-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--aqa-ink-primary);
}

/* 异常现象描述正文 */
.anomaly-item-msg {
  font-size: 12px;
  color: var(--aqa-ink-secondary);
  line-height: 1.5;
  word-break: break-word;
}

/* 异常修复建议独立浅底框（采用均匀全边框，不设左侧装饰竖条） */
.anomaly-remediation {
  margin-top: 2px;
  padding: 6px 8px;
  border-radius: 6px;
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-subtle);
  font-size: 12px;
  color: var(--aqa-ink-secondary);
  line-height: 1.5;
}

/* 修复建议前缀标签加粗 */
.anomaly-remediation-label {
  font-weight: 600;
  color: var(--aqa-ink-primary);
}

/* -------------------------------------------------------------------------- */
/* 5. Playwright 截图画廊与证据文件样式                                          */
/* -------------------------------------------------------------------------- */
/* 响应式截图画廊卡片网格 */
.screenshot-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
  gap: 12px;
  margin-bottom: 16px;
}

/* 单张截图卡片外框 */
.screenshot-card {
  border: 1px solid var(--aqa-border);
  border-radius: 8px;
  overflow: hidden;
  background: var(--aqa-bg-surface);
}

/* 截图预览图固定高度裁切展示 */
.screenshot-img {
  width: 100%;
  height: 160px;
  display: block;
  background: var(--aqa-bg-muted);
}

/* 截图加载失败时的矢量图标占位回退区 */
.img-fallback {
  height: 160px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  color: var(--aqa-ink-muted);
  font-size: 12px;
}

/* 截图底部摘要与采集时间元信息 */
.screenshot-meta {
  padding: 8px 10px;
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 12px;
}

/* 非图片类证据文件表格区域间距 */
.other-evidences {
  margin-top: 12px;
}
</style>

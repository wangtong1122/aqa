<script setup lang="ts">
/**
 * @fileoverview 质量驾驶舱主视图 (Module 1: Quality Cockpit)
 * Quality Cockpit Dashboard View.
 *
 * 聚合呈现当前被测系统的全景质量态势：
 * 1. 顶部操作区：导出独立 HTML / Markdown 质量报告、打开「多智能体与模型路由」内省抽屉、跳转业务地图与态势刷新；
 * 2. 发布门禁裁决卡与 4 大核心 KPI（未关闭/致命缺陷、双轨规则偏差、测试资产规模、执行批次）；
 * 3. 缺陷严重级别趋势柱图与 14 维业务覆盖全景雷达图（ECharts）；
 * 4. 高风险业务热点 Top 10 排行卡片（接入 `GET /api/v1/projects/:id/risks`）；
 * 5. 近期自主测试执行批次台账与快速下钻入口。
 */

import { computed, ref, watch } from 'vue';
import { useRouter } from 'vue-router';
import { ElMessage } from 'element-plus';
import {
  CircleCheckFilled,
  CircleCloseFilled,
  Connection,
  Cpu,
  DataLine,
  Document,
  DocumentChecked,
  Download,
  Files,
  Lock,
  MagicStick,
  MapLocation,
  Odometer,
  Operation,
  PieChart,
  Refresh,
  Right,
  Setting,
  WarningFilled,
} from '@element-plus/icons-vue';
import type { EChartsOption } from 'echarts';
import { api } from '@/api/client';
import { useProjectStore } from '@/stores/project';
import EChartBox from '@/components/EChartBox.vue';
import EmptyProjectBanner from '@/components/EmptyProjectBanner.vue';
import OpenAiModelConfigPanel from '@/components/OpenAiModelConfigPanel.vue';
import type {
  CockpitSummary,
  DefectItem,
  ModelProviderStatusItem,
  ModelTierConfigItem,
  ProjectRiskReport,
  RankedRiskItem,
  SystemAgentRoleInfo,
  SystemAgentsInfo,
  SystemModelsInfo,
  SystemSkillInfo,
  TestRunItem,
} from '@/types/domain';
import {
  containsChinese,
  extractCoverage14Dimensions,
  formatDateTime,
  formatDuration,
  formatScore,
  getAgentPermissionLabel,
  getAgentRoleDescription,
  getAgentRoleDisplayName,
  getModelModeLabel,
  getModelProviderLabel,
  getModelTierLabel,
  getModelTierMeta,
  getReleaseVerdictMeta,
  getRiskLevelMeta,
  getRunDurationMs,
  getRunModeLabel,
  getRunStatusMeta,
  getSecurityVerdictMeta,
  getStrategyLabel,
  getSystemSkillDescription,
  getSystemSkillName,
  getSystemSkillTagLabel,
  RISK_FACTOR_LABELS,
} from '@/utils/format';

// -----------------------------------------------------------------------------
// 1. Router & Global Project Store (路由与全局项目状态)
// -----------------------------------------------------------------------------

const router = useRouter();
const projectStore = useProjectStore();

// -----------------------------------------------------------------------------
// 2. Reactive State: Cockpit, Risk Hotspots, Report Export & Agent Drawer
//    (驾驶舱主数据、高风险热点、报告导出与多智能体/模型路由抽屉状态)
// -----------------------------------------------------------------------------

/** 驾驶舱基础态势加载态 */
const loading = ref(false);
/** 驾驶舱顶层请求错误信息 */
const error = ref<string | null>(null);
/** 驾驶舱汇总数据 */
const summary = ref<CockpitSummary | null>(null);
/** 项目缺陷列表（用于严重度分布兜底聚合） */
const defects = ref<DefectItem[]>([]);

/** 高风险业务热点报告状态 */
const riskLoading = ref(false);
const riskError = ref<string | null>(null);
const riskReport = ref<ProjectRiskReport | null>(null);

/** 质量报告导出中格式标记（`html` | `markdown` | `null`） */
const exportingFormat = ref<'html' | 'markdown' | null>(null);

/** 「多智能体协作矩阵与模型网关路由」4 标签交互抽屉状态 */
const systemDrawerOpen = ref(false);
const systemDrawerTab = ref<'models' | 'config' | 'agents' | 'skills'>('models');
const systemLoading = ref(false);
const systemError = ref<string | null>(null);
const systemAgents = ref<SystemAgentsInfo | null>(null);
const systemModels = ref<SystemModelsInfo | null>(null);

// -----------------------------------------------------------------------------
// 3. Computed Derivations: KPIs, Risks & System Introspection Normalizers
//    (核心指标派生、高风险热点提取及多智能体/模型路由兼容规范化)
// -----------------------------------------------------------------------------

/** 驾驶舱关键计数（缺省时安全归零） */
const counts = computed(() => {
  return (
    summary.value?.counts ?? {
      features: 0,
      rules: 0,
      confirmedRules: 0,
      driftCount: 0,
      testCases: 0,
      runs: 0,
      openDefects: 0,
      criticalDefects: 0,
    }
  );
});

/** 归一化综合质量分 (0..100) */
const qualityScoreNum = computed(() => {
  const raw = Number(summary.value?.qualityScore ?? 0);
  if (!Number.isFinite(raw)) return 0;
  return raw > 0 && raw <= 1 ? Math.round(raw * 100) : Math.round(raw);
});

/** 发布门禁裁决展示元数据 */
const releaseMeta = computed(() => getReleaseVerdictMeta(summary.value?.releaseVerdict));

/** 安全与合规态势摘要（来自 `cockpit.securityOverview`，无扫描记录时返回待扫描态） */
const securityPosture = computed(() => {
  const sec = summary.value?.securityOverview;
  if (!sec || sec.complianceScore === null || sec.complianceScore === undefined) {
    return {
      hasData: false,
      score: 0,
      verdict: 'WARN',
      meta: { label: '待首次扫描', shortLabel: '待扫描', pillClass: 'aqa-pill--neutral', color: '#526071' },
      totalChecks: 0,
      passedChecks: 0,
      failedChecks: 0,
      warningChecks: 0,
      auditedAt: null as string | null,
    };
  }
  const raw = Number(sec.complianceScore);
  const score = Number.isFinite(raw) ? (raw > 0 && raw <= 1 ? Math.round(raw * 100) : Math.round(raw)) : 0;
  const verdict = String(sec.verdict || (score >= 85 ? 'PASS' : score >= 60 ? 'WARN' : 'FAIL')).toUpperCase();
  return {
    hasData: true,
    score,
    verdict,
    meta: getSecurityVerdictMeta(verdict),
    totalChecks: Number(sec.totalChecks ?? 0),
    passedChecks: Number(sec.passedChecks ?? 0),
    failedChecks: Number(sec.failedChecks ?? 0),
    warningChecks: Number(sec.warningChecks ?? 0),
    auditedAt: sec.auditedAt || sec.createdAt || null,
  };
});

/** 14 维业务覆盖归一化指标列表 */
const coverageDimensions = computed(() =>
  extractCoverage14Dimensions(summary.value?.coverageOverview)
);

/**
 * 提取 Top 10 高风险业务热点（优先取 `topRisks`，不足时回退至 `rankedItems`）。
 * Resolves the top 10 ranked business risk hotspots from `ProjectRiskReport`.
 */
const topRiskHotspots = computed<RankedRiskItem[]>(() => {
  const report = riskReport.value;
  if (!report) return [];
  const source =
    Array.isArray(report.topRisks) && report.topRisks.length > 0
      ? report.topRisks
      : Array.isArray(report.rankedItems)
        ? report.rankedItems
        : [];
  return source.slice(0, 10);
});

/** 总体风险等级元数据 */
const overallRiskMeta = computed(() =>
  getRiskLevelMeta(riskReport.value?.overallRiskLevel)
);

/**
 * 规范化模型网关三档路由配置列表（全中文化展示，兼容后端数组或对象字典两种返回形态）：
 * - 按强推理层 (`REASONING`) -> 经济快速层 (`ECONOMICAL`) -> 视觉多模态层 (`VISION`) 固定顺序排列；
 * - 优先采纳后端下发的中文 `label` / `purpose`，缺省或英文旧数据自动走本地中文兜底字典。
 *
 * Normalizes `GET /api/v1/system/models` tiers into an ordered localized 3-tier array.
 */
const normalizedModelTiers = computed<
  Array<
    ModelTierConfigItem & {
      displayLabel: string;
      displayPurpose: string;
      displayProvider: string;
      requests: number;
      totalTokens: number;
    }
  >
>(() => {
  const raw = systemModels.value?.tiers;
  const order = ['REASONING', 'ECONOMICAL', 'VISION'];
  const buildEntry = (
    tierKey: string,
    item: Partial<ModelTierConfigItem> & Record<string, unknown>
  ) => {
    const upper = String(tierKey || 'ECONOMICAL').toUpperCase();
    const meta = getModelTierMeta(upper);
    const rawPurpose =
      typeof item.purpose === 'string' && item.purpose.trim()
        ? item.purpose
        : typeof item.description === 'string'
          ? item.description
          : '';
    const displayPurpose = containsChinese(rawPurpose) ? rawPurpose : meta.purpose;
    const usageObj =
      item.usage && typeof item.usage === 'object'
        ? (item.usage as Record<string, unknown>)
        : {};
    return {
      tier: upper,
      label: typeof item.label === 'string' ? item.label : meta.label,
      displayLabel: getModelTierLabel(upper, typeof item.label === 'string' ? item.label : undefined),
      model: String(item.model ?? item.defaultModel ?? item.id ?? '-'),
      provider: String(item.provider ?? systemModels.value?.activeProvider ?? systemModels.value?.defaultProvider ?? 'local-heuristic'),
      displayProvider: getModelProviderLabel(
        String(item.provider ?? systemModels.value?.activeProvider ?? systemModels.value?.defaultProvider ?? 'local-heuristic')
      ),
      mode: String(item.mode ?? systemModels.value?.activeMode ?? systemModels.value?.mode ?? 'local-heuristic'),
      fallbackModel: item.fallbackModel ? String(item.fallbackModel) : undefined,
      purpose: displayPurpose,
      description: displayPurpose,
      displayPurpose,
      requests: Number(usageObj.requests ?? 0) || 0,
      totalTokens: Number(usageObj.totalTokens ?? 0) || 0,
    };
  };

  if (Array.isArray(raw)) {
    const mapped = raw.map((item) =>
      buildEntry(String(item.tier || 'ECONOMICAL'), item as Partial<ModelTierConfigItem> & Record<string, unknown>)
    );
    return mapped.sort((a, b) => {
      const ia = order.indexOf(a.tier);
      const ib = order.indexOf(b.tier);
      return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
    });
  }
  if (raw && typeof raw === 'object') {
    const record = raw as Record<string, unknown>;
    const keys = [...new Set([...order, ...Object.keys(record)])].filter((k) => record[k] !== undefined);
    return keys.map((tierKey) => {
      const val = record[tierKey];
      if (typeof val === 'string') {
        return buildEntry(tierKey, { model: val });
      }
      const obj = (val && typeof val === 'object' ? val : {}) as Partial<ModelTierConfigItem> &
        Record<string, unknown>;
      return buildEntry(tierKey, obj);
    });
  }
  return [];
});

/**
 * 规范化四大模型供应商中文状态清单（区分当前生效、已就绪与未配置密钥状态）。
 * Normalizes model gateway provider statuses with localized Chinese names.
 */
const normalizedProviders = computed<
  Array<
    ModelProviderStatusItem & {
      displayName: string;
      requests: number;
      totalTokens: number;
    }
  >
>(() => {
  const raw = systemModels.value?.providers;
  const activeKind = String(
    systemModels.value?.activeRuntime?.providerKind ??
      systemModels.value?.activeProvider ??
      systemModels.value?.defaultProvider ??
      ''
  ).toLowerCase();

  const normalizeOne = (item: Partial<ModelProviderStatusItem> & Record<string, unknown>, keyFallback?: string) => {
    const kind = String(item.kind ?? item.id ?? keyFallback ?? 'local-heuristic');
    const usageObj =
      item.usage && typeof item.usage === 'object'
        ? (item.usage as Record<string, unknown>)
        : {};
    return {
      kind,
      id: String(item.id ?? kind),
      name: String(item.name ?? kind),
      displayName: getModelProviderLabel(typeof item.name === 'string' ? item.name : undefined, kind),
      configured: Boolean(item.configured ?? item.enabled ?? item.available),
      active: Boolean(item.active) || (Boolean(activeKind) && kind.toLowerCase() === activeKind),
      mode: item.mode ? String(item.mode) : undefined,
      baseUrl: typeof item.baseUrl === 'string' ? item.baseUrl : undefined,
      requests: Number(usageObj.requests ?? 0) || 0,
      totalTokens: Number(usageObj.totalTokens ?? 0) || 0,
    };
  };

  if (Array.isArray(raw)) {
    return raw.map((item) => normalizeOne(item as Partial<ModelProviderStatusItem> & Record<string, unknown>));
  }
  if (raw && typeof raw === 'object') {
    return Object.entries(raw as Record<string, unknown>).map(([key, val]) => {
      if (typeof val === 'boolean') {
        return normalizeOne({ kind: key, name: key, configured: val }, key);
      }
      const obj = (val && typeof val === 'object' ? val : {}) as Partial<ModelProviderStatusItem> &
        Record<string, unknown>;
      return normalizeOne(obj, key);
    });
  }
  return [];
});

/**
 * 汇总模型网关当前运行模式中文摘要（供抽屉 Tab 1 激活模式中文状态卡片渲染）。
 * Summarizes the active gateway mode, config name, Base URL, and failover status in Chinese.
 */
const activeGatewaySummary = computed(() => {
  const info = systemModels.value;
  const rawMode = info?.activeMode || info?.mode || info?.activeRuntime?.providerKind || 'local-heuristic';
  const isRemote =
    rawMode.toLowerCase() === 'remote' ||
    (info?.activeRuntime?.providerKind !== undefined &&
      info.activeRuntime.providerKind.toLowerCase() !== 'local-heuristic');
  return {
    isRemote,
    modeLabel: getModelModeLabel(rawMode, info?.activeModeLabel),
    configName:
      info?.activeConfigName ||
      info?.activeRuntime?.configName ||
      (isRemote ? getModelProviderLabel(info?.activeRuntime?.providerKind || info?.activeProvider) : '内置本地启发式引擎'),
    baseUrl: info?.activeBaseUrl || info?.activeRuntime?.baseUrl || '',
    fallbackToLocal: info?.activeRuntime?.fallbackToLocal ?? info?.fallbackToLocal ?? true,
    savedConfigsCount: Number(info?.savedConfigsCount ?? 0) || 0,
  };
});

/**
 * 规范化 13 个逻辑智能体角色清单（全中文角色名、职责、档位与权限胶囊）。
 * Normalizes all 13 logical agents with guaranteed Chinese display copy.
 */
const localizedAgents = computed(() => {
  const list = systemAgents.value?.agents ?? [];
  return list.map((ag: SystemAgentRoleInfo) => {
    const rawPerms = ag.permissions?.length ? ag.permissions : ag.allowedPermissions ?? [];
    const permissionLabels =
      Array.isArray(ag.permissionLabels) &&
      ag.permissionLabels.length > 0 &&
      ag.permissionLabels.every((p) => containsChinese(p))
        ? ag.permissionLabels
        : rawPerms.map((perm) => getAgentPermissionLabel(perm));
    const tierCode = ag.tier || ag.defaultTier || 'ECONOMICAL';
    return {
      ...ag,
      cnName: getAgentRoleDisplayName(ag.role || ag.id, ag.displayName),
      cnDescription: getAgentRoleDescription(ag.role || ag.id, ag.description),
      cnTierLabel: getModelTierLabel(tierCode, ag.tierLabel),
      tierCode,
      cnPermissionLabels: permissionLabels,
    };
  });
});

/**
 * 规范化 7 大专业测试技能包清单（全中文名称、说明、适用智能体与技能标签）。
 * Normalizes all 7 testing skill bundles with guaranteed Chinese display copy.
 */
const localizedSkills = computed(() => {
  const list = systemAgents.value?.skills ?? [];
  return list.map((sk: SystemSkillInfo) => {
    const applicableRoleLabels =
      Array.isArray(sk.applicableRoleLabels) &&
      sk.applicableRoleLabels.length > 0 &&
      sk.applicableRoleLabels.every((r) => containsChinese(r))
        ? sk.applicableRoleLabels
        : (sk.applicableRoles ?? []).map((role) => getAgentRoleDisplayName(role));
    const cnTags =
      Array.isArray(sk.tagLabels) &&
      sk.tagLabels.length > 0 &&
      sk.tagLabels.every((t) => containsChinese(t))
        ? sk.tagLabels
        : (sk.tags ?? []).map((t) => getSystemSkillTagLabel(t));
    return {
      ...sk,
      cnName: getSystemSkillName(sk.id, sk.name),
      cnDescription: getSystemSkillDescription(sk.id, sk.description),
      cnApplicableRoles: applicableRoleLabels,
      cnTags,
    };
  });
});

/**
 * 规范化 Token 与请求预算仪表盘数据。
 * Computes normalized Token Budget usage percentage, remaining tokens, and cost figures.
 */
const normalizedBudget = computed(() => {
  const b = (systemModels.value?.budget ?? {}) as Record<string, unknown>;
  const summaryObj = (b.summary && typeof b.summary === 'object' ? b.summary : b) as Record<string, unknown>;
  const limitsObj = (b.limits && typeof b.limits === 'object' ? b.limits : b) as Record<string, unknown>;

  const usedTokens = Number(summaryObj.totalTokens ?? summaryObj.usedTokens ?? b.totalTokens ?? b.usedTokens ?? 0) || 0;
  const maxTotalTokens = Number(limitsObj.maxTotalTokens ?? b.maxTotalTokens ?? 500000) || 500000;
  const percent = maxTotalTokens > 0 ? Math.min(100, Math.round((usedTokens / maxTotalTokens) * 1000) / 10) : 0;
  const totalRequests = Number(summaryObj.totalRequests ?? b.totalRequests ?? 0) || 0;
  const maxRequests = Number(limitsObj.maxRequests ?? b.maxRequests ?? 0) || 0;
  const estimatedCostUsd = Number(summaryObj.estimatedCostUsd ?? b.estimatedCostUsd ?? 0) || 0;
  const maxCostUsd = Number(limitsObj.maxCostUsd ?? b.maxCostUsd ?? 0) || 0;

  return {
    usedTokens,
    maxTotalTokens,
    remainingTokens: Math.max(0, maxTotalTokens - usedTokens),
    percent,
    totalRequests,
    maxRequests,
    estimatedCostUsd,
    maxCostUsd,
  };
});

// -----------------------------------------------------------------------------
// 4. ECharts Visualizations (缺陷趋势柱图 & 14 维覆盖雷达图)
// -----------------------------------------------------------------------------

/**
 * 缺陷严重度分布与多批次堆叠趋势 ECharts 配置：
 * - 数据源优先级：`summary.defectSeverityCounts` -> 实时缺陷列表聚合 -> `counts` 兜底；
 * - 视图自适应：当历史趋势点 `defectTrend.length > 1` 时渲染多批次严重度堆叠柱图，
 *   否则渲染当前快照的 5 级严重度分布柱图并显示顶部数值标签。
 *
 * Builds either a multi-batch stacked bar trend or a severity snapshot distribution bar chart.
 */
const defectSeverityOption = computed<EChartsOption>(() => {
  const severityBuckets: Record<string, number> = {
    CRITICAL: 0,
    HIGH: 0,
    MEDIUM: 0,
    LOW: 0,
    INFO: 0,
  };

  if (summary.value?.defectSeverityCounts) {
    for (const [k, v] of Object.entries(summary.value.defectSeverityCounts)) {
      const upper = k.toUpperCase();
      if (upper in severityBuckets) severityBuckets[upper] = Number(v) || 0;
    }
  } else if (defects.value.length > 0) {
    for (const d of defects.value) {
      const upper = (d.severity || 'MEDIUM').toUpperCase();
      if (upper in severityBuckets) severityBuckets[upper] += 1;
    }
  } else if (counts.value.openDefects > 0) {
    severityBuckets.CRITICAL = counts.value.criticalDefects;
    severityBuckets.HIGH = Math.max(0, counts.value.openDefects - counts.value.criticalDefects);
  }

  const trend = summary.value?.defectTrend ?? [];
  const hasTrend = trend.length > 1;

  if (hasTrend) {
    return {
      tooltip: { trigger: 'axis' },
      legend: { bottom: 0, textStyle: { fontSize: 12, color: '#475569' } },
      grid: { top: 20, left: 40, right: 20, bottom: 42 },
      xAxis: {
        type: 'category',
        data: trend.map((p, idx) => p.label || p.date || `批次 ${idx + 1}`),
        axisLabel: { fontSize: 12, color: '#526071' },
      },
      yAxis: {
        type: 'value',
        minInterval: 1,
        axisLabel: { fontSize: 12, color: '#526071' },
        splitLine: { lineStyle: { color: '#e2e8f0', type: 'dashed' } },
      },
      series: [
        {
          name: 'P0 致命',
          type: 'bar',
          stack: 'severity',
          data: trend.map((p) => Number(p.critical ?? 0)),
          itemStyle: { color: '#991b1b' },
          barMaxWidth: 28,
        },
        {
          name: 'P1 严重',
          type: 'bar',
          stack: 'severity',
          data: trend.map((p) => Number(p.high ?? 0)),
          itemStyle: { color: '#dc2626' },
          barMaxWidth: 28,
        },
        {
          name: 'P2 中等',
          type: 'bar',
          stack: 'severity',
          data: trend.map((p) => Number(p.medium ?? 0)),
          itemStyle: { color: '#d97706' },
          barMaxWidth: 28,
        },
        {
          name: 'P3 较低',
          type: 'bar',
          stack: 'severity',
          data: trend.map((p) => Number(p.low ?? 0)),
          itemStyle: { color: '#0284c7' },
          barMaxWidth: 28,
        },
      ],
    };
  }

  return {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    grid: { top: 22, left: 42, right: 20, bottom: 32 },
    xAxis: {
      type: 'category',
      data: ['P0 致命', 'P1 严重', 'P2 中等', 'P3 较低', '提示'],
      axisLabel: { fontSize: 12, color: '#334155' },
    },
    yAxis: {
      type: 'value',
      minInterval: 1,
      axisLabel: { fontSize: 12, color: '#526071' },
      splitLine: { lineStyle: { color: '#e2e8f0', type: 'dashed' } },
    },
    series: [
      {
        name: '缺陷数量',
        type: 'bar',
        barMaxWidth: 36,
        data: [
          { value: severityBuckets.CRITICAL, itemStyle: { color: '#991b1b', borderRadius: [4, 4, 0, 0] } },
          { value: severityBuckets.HIGH, itemStyle: { color: '#dc2626', borderRadius: [4, 4, 0, 0] } },
          { value: severityBuckets.MEDIUM, itemStyle: { color: '#d97706', borderRadius: [4, 4, 0, 0] } },
          { value: severityBuckets.LOW, itemStyle: { color: '#0284c7', borderRadius: [4, 4, 0, 0] } },
          { value: severityBuckets.INFO, itemStyle: { color: '#64748b', borderRadius: [4, 4, 0, 0] } },
        ],
        label: {
          show: true,
          position: 'top',
          fontSize: 12,
          color: '#334155',
        },
      },
    ],
  };
});

/**
 * 14 维业务覆盖全景雷达图配置。
 * Builds the 14-dimension coverage radar ECharts option.
 */
const coverageRadarOption = computed<EChartsOption>(() => {
  const dims = coverageDimensions.value;
  return {
    tooltip: {
      trigger: 'item',
    },
    radar: {
      radius: '64%',
      splitNumber: 4,
      axisName: {
        color: '#334155',
        fontSize: 12,
      },
      splitArea: {
        areaStyle: {
          color: ['#ffffff', '#f8fafc'],
        },
      },
      splitLine: {
        lineStyle: { color: '#e2e8f0' },
      },
      indicator: dims.map((d) => ({
        name: d.label,
        max: 100,
      })),
    },
    series: [
      {
        name: '14 维业务覆盖率',
        type: 'radar',
        data: [
          {
            value: dims.map((d) => d.value),
            name: '当前快照覆盖率 (%)',
            symbol: 'circle',
            symbolSize: 5,
            lineStyle: { color: '#2563eb', width: 2 },
            itemStyle: { color: '#2563eb' },
            areaStyle: { color: 'rgba(37, 99, 235, 0.16)' },
          },
        ],
      },
    ],
  };
});

// -----------------------------------------------------------------------------
// 5. Formatting & UI Helpers (视图辅助函数)
// -----------------------------------------------------------------------------

/**
 * 汇总单条测试批次的通过/失败计数摘要。
 * Summarizes passed/failed counts from `TestRun.summaryJson`.
 */
function summarizeRunResult(run: TestRunItem): string {
  const s = run.summaryJson as Record<string, unknown> | null | undefined;
  if (!s) return '-';
  const passed = Number(s.passed ?? s.PASSED ?? 0);
  const failed = Number(s.failed ?? s.FAILED ?? 0);
  const total = Number(s.total ?? passed + failed);
  if (total === 0) return '-';
  return `${passed}/${total} 通过${failed > 0 ? ` · ${failed} 失败` : ''}`;
}

/**
 * 将风险热点项的 `kind` 转换为中文实体标签。
 * Maps risk item kind (`FEATURE` | `API_ENDPOINT` | `BUSINESS_ENTITY`) to Chinese label.
 */
function getRiskKindLabel(kind: string): string {
  const map: Record<string, string> = {
    FEATURE: '业务功能',
    API_ENDPOINT: 'API 接口',
    BUSINESS_ENTITY: '领域实体',
  };
  return map[kind.toUpperCase()] || kind;
}

/**
 * 从风险因子字典提取显著风险标签（分值 > 0 按权重降序取前 4 项）。
 * Extracts top contributing risk factor tags for display in the Top 10 risk table.
 */
function extractRiskFactorTags(item: RankedRiskItem): string[] {
  const tags: string[] = [];
  if (item.factors && typeof item.factors === 'object') {
    const entries = Object.entries(item.factors)
      .filter(([, val]) => typeof val === 'number' && val > 0)
      .sort((a, b) => Number(b[1]) - Number(a[1]))
      .slice(0, 4);
    for (const [k] of entries) {
      tags.push(RISK_FACTOR_LABELS[k] || k);
    }
  }
  if (tags.length === 0 && Array.isArray(item.reasons)) {
    return item.reasons.slice(0, 3);
  }
  return tags;
}

/**
 * 构造单条风险热点的建议测试行动说明。
 * Builds a concise recommended action string for a risk hotspot.
 */
function formatRecommendedAction(item: RankedRiskItem): string {
  if (item.recommendedAction) return item.recommendedAction;
  if (Array.isArray(item.recommendedStrategies) && item.recommendedStrategies.length > 0) {
    return `推荐策略：${item.recommendedStrategies.slice(0, 2).map(getStrategyLabel).join(' + ')}`;
  }
  if (Array.isArray(item.reasons) && item.reasons.length > 0) {
    return item.reasons[0];
  }
  return '建议优先纳入回归与越权专项验证';
}

/**
 * 获取模型路由层级对应的语义胶囊样式类。
 * Maps a model tier (`REASONING` / `ECONOMICAL` / `VISION`) to pill styling.
 */
function getTierPillClass(tier: string | undefined): string {
  const upper = (tier || '').toUpperCase();
  if (upper === 'REASONING') return 'aqa-pill--purple';
  if (upper === 'VISION') return 'aqa-pill--warning';
  return 'aqa-pill--info';
}

/**
 * 跳转到自主测试中心并预填针对该高风险热点的定向测试指令。
 * Navigates to Autonomous Testing pre-populated with a targeted prompt for the risk hotspot.
 */
function launchTargetedRiskTest(item: RankedRiskItem) {
  const strategies = (item.recommendedStrategies ?? []).map(getStrategyLabel).join('、');
  const prompt = `针对高风险业务热点「${item.name}」（${getRiskKindLabel(item.kind)}，风险分 ${formatScore(item.score)}）执行专项深度测试${strategies ? `，重点启用：${strategies}` : ''}`;
  void router.push({ path: '/autonomous-testing', query: { prompt } });
}

// -----------------------------------------------------------------------------
// 6. Data Loaders & Interactive Actions (异步数据拉取与交互事件处理)
// -----------------------------------------------------------------------------

/**
 * 并行拉取驾驶舱汇总、缺陷列表与高风险业务热点 Top 10：
 * 使用 `Promise.allSettled` 进行错误隔离，确保即使风险评估或缺陷列表暂不可用，
 * 驾驶舱核心发布门禁与 KPI 卡片仍可正常降级展示而不整页白屏。
 *
 * Concurrently fetches cockpit summary, defects, and ranked risk hotspots for the active project.
 */
async function loadCockpit() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) {
    summary.value = null;
    defects.value = [];
    riskReport.value = null;
    return;
  }
  loading.value = true;
  riskLoading.value = true;
  error.value = null;
  riskError.value = null;

  const [cockpitResult, defectResult, riskResult] = await Promise.allSettled([
    api.getCockpitSummary(projectId),
    api.listDefects(projectId),
    api.getProjectRisks(projectId),
  ]);

  if (cockpitResult.status === 'fulfilled') {
    summary.value = cockpitResult.value;
  } else {
    error.value =
      cockpitResult.reason instanceof Error
        ? cockpitResult.reason.message
        : '加载质量驾驶舱数据失败';
    ElMessage.error(error.value);
  }

  defects.value = defectResult.status === 'fulfilled' ? defectResult.value : [];

  if (riskResult.status === 'fulfilled') {
    riskReport.value = riskResult.value;
  } else {
    riskReport.value = null;
    riskError.value =
      riskResult.reason instanceof Error
        ? riskResult.reason.message
        : '暂无法获取高风险业务热点报告';
  }

  loading.value = false;
  riskLoading.value = false;
}

/**
 * 导出当前项目的完整质量与发布评估报告（HTML 或 Markdown 文件下载）。
 * Exports and downloads the standalone HTML or Markdown quality report for the active project.
 */
async function handleExportReport(format: 'html' | 'markdown') {
  const projectId = projectStore.currentProjectId;
  if (!projectId) return;
  exportingFormat.value = format;
  try {
    const { filename } = await api.exportProjectReport(
      projectId,
      format,
      projectStore.currentProject?.slug
    );
    ElMessage.success(`质量报告已导出：${filename}`);
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '导出质量报告失败');
  } finally {
    exportingFormat.value = null;
  }
}

/**
 * 拉取 13 个逻辑智能体角色、7 大测试技能与模型网关三档路由/Token 预算状态。
 * Loads localized system agents, skills, and model gateway routing/budget state for the drawer.
 */
async function loadSystemStatus() {
  systemLoading.value = true;
  systemError.value = null;
  try {
    const [agentsRes, modelsRes] = await Promise.all([
      api.getSystemAgents(),
      api.getSystemModels(),
    ]);
    systemAgents.value = agentsRes;
    systemModels.value = modelsRes;
  } catch (err: unknown) {
    systemError.value =
      err instanceof Error ? err.message : '加载多智能体与模型路由配置失败';
  } finally {
    systemLoading.value = false;
  }
}

/**
 * 打开「多智能体协作矩阵与模型网关路由」抽屉并刷新最新运行时配置。
 * Opens the Multi-Agent & Model Routing drawer and triggers a fresh status fetch.
 */
function openSystemDrawer() {
  systemDrawerOpen.value = true;
  void loadSystemStatus();
}

/**
 * 从抽屉顶部快捷跳转至独立的「模型配置中心」全页视图。
 * Closes the drawer and navigates to the dedicated `/model-config` module.
 */
function navigateToModelConfigCenter() {
  systemDrawerOpen.value = false;
  void router.push('/model-config');
}

// 监听全局选中项目变化并自动刷新驾驶舱态势
watch(
  () => projectStore.currentProjectId,
  () => {
    void loadCockpit();
  },
  { immediate: true }
);
</script>

<template>
  <div class="aqa-page">
    <!-- 页面标题栏与报告导出 / 多智能体路由入口 -->
    <div class="aqa-page-header">
      <div>
        <h1 class="aqa-page-title">质量驾驶舱</h1>
        <p class="aqa-page-subtitle">
          聚合项目综合质量分、发布门禁裁决、高风险业务热点、14 维业务覆盖与多智能体协同态势
        </p>
      </div>
      <div class="aqa-toolbar-group">
        <el-button
          v-if="projectStore.currentProjectId"
          :icon="Download"
          :loading="exportingFormat === 'html'"
          @click="handleExportReport('html')"
        >
          导出 HTML 报告
        </el-button>
        <el-button
          v-if="projectStore.currentProjectId"
          :icon="Document"
          :loading="exportingFormat === 'markdown'"
          @click="handleExportReport('markdown')"
        >
          导出 Markdown 报告
        </el-button>
        <el-button :icon="Operation" @click="openSystemDrawer">
          多智能体与模型路由
        </el-button>
        <el-button :icon="MapLocation" @click="router.push('/business-map')">
          查看业务地图
        </el-button>
        <el-button :icon="Refresh" :loading="loading" @click="loadCockpit">
          刷新态势
        </el-button>
      </div>
    </div>

    <EmptyProjectBanner v-if="!projectStore.currentProjectId" />

    <template v-else>
      <el-alert
        v-if="error"
        type="error"
        :title="error"
        show-icon
        :closable="false"
      />

      <div v-loading="loading" class="cockpit-content">
        <!-- 顶部发布门禁裁决卡 + 4 大 KPI 指标条 -->
        <div class="cockpit-hero-grid">
          <div class="aqa-card gate-card">
            <div class="gate-header">
              <span class="aqa-kpi-label">发布准备度门禁 (Release Gate)</span>
              <span class="aqa-pill" :class="releaseMeta.pillClass">
                <el-icon :size="14">
                  <CircleCheckFilled v-if="summary?.releaseVerdict === 'ALLOW'" />
                  <CircleCloseFilled v-else-if="summary?.releaseVerdict === 'BLOCK'" />
                  <WarningFilled v-else />
                </el-icon>
                {{ releaseMeta.label }}
              </span>
            </div>
            <div class="gate-body">
              <div class="score-block">
                <span class="score-number tabular-nums">{{ formatScore(qualityScoreNum) }}</span>
                <span class="score-unit">/ 100 综合质量分</span>
              </div>
              <el-progress
                :percentage="qualityScoreNum"
                :stroke-width="10"
                :show-text="false"
                :color="releaseMeta.color"
              />
              <p class="gate-desc">{{ releaseMeta.subtitle }}</p>
            </div>
            <div class="gate-footer">
              <el-button
                size="small"
                type="primary"
                plain
                @click="router.push('/evolution?tab=release')"
              >
                查看门禁明细
                <el-icon class="el-icon--right"><Right /></el-icon>
              </el-button>
              <el-button
                size="small"
                :icon="Cpu"
                @click="router.push('/autonomous-testing')"
              >
                发起回归
              </el-button>
            </div>
          </div>

          <!-- 右侧 2x2 核心 KPI 指标卡 + 底部跨列安全合规概览卡 -->
          <div class="aqa-kpi-grid cockpit-kpis">
            <!-- KPI 1: 未关闭缺陷与 P0 致命缺陷监控 -->
            <div class="aqa-kpi-card">
              <div class="aqa-kpi-label">
                <span>未关闭缺陷 / 致命缺陷</span>
                <el-icon :size="15" color="#b91c1c"><WarningFilled /></el-icon>
              </div>
              <div class="aqa-kpi-value">
                {{ counts.openDefects }}
                <span class="kpi-sub-danger">/ {{ counts.criticalDefects }} P0</span>
              </div>
              <div class="aqa-kpi-meta">
                <el-link type="primary" :underline="false" @click="router.push('/defects')">
                  进入缺陷证据链中心
                </el-link>
              </div>
            </div>

            <!-- KPI 2: 已人工审批确认规则数与双轨偏差计数 -->
            <div class="aqa-kpi-card">
              <div class="aqa-kpi-label">
                <span>业务规则与偏差监控</span>
                <el-icon :size="15" color="#2563eb"><DocumentChecked /></el-icon>
              </div>
              <div class="aqa-kpi-value">
                {{ counts.confirmedRules }}
                <span class="kpi-sub-muted">/ {{ counts.rules }}</span>
              </div>
              <div class="aqa-kpi-meta">
                已确认规则 · 偏差数：
                <strong :class="counts.driftCount > 0 ? 'text-danger' : 'text-success'">
                  {{ counts.driftCount }}
                </strong>
              </div>
            </div>

            <!-- KPI 3: Unified Test DSL 资产总数与已建模功能数 -->
            <div class="aqa-kpi-card">
              <div class="aqa-kpi-label">
                <span>测试资产与业务功能</span>
                <el-icon :size="15" color="#0369a1"><Files /></el-icon>
              </div>
              <div class="aqa-kpi-value">{{ counts.testCases }}</div>
              <div class="aqa-kpi-meta">
                DSL 用例数 · 已建模功能 {{ counts.features }} 个
              </div>
            </div>

            <!-- KPI 4: 历史累计执行批次数与实时执行流入口 -->
            <div class="aqa-kpi-card">
              <div class="aqa-kpi-label">
                <span>累计自主执行批次</span>
                <el-icon :size="15" color="#15803d"><Odometer /></el-icon>
              </div>
              <div class="aqa-kpi-value">{{ counts.runs }}</div>
              <div class="aqa-kpi-meta">
                <el-link type="primary" :underline="false" @click="router.push('/executions')">
                  查看实时执行流
                </el-link>
              </div>
            </div>

            <!-- 安全与合规评分紧凑概览卡（点击直达第 11 模块 /security-compliance） -->
            <div
              class="aqa-kpi-card security-kpi-card"
              role="button"
              tabindex="0"
              @click="router.push('/security-compliance')"
              @keyup.enter="router.push('/security-compliance')"
            >
              <!-- 左侧：合规评分数字与三态裁决徽章 -->
              <div class="security-kpi-left">
                <div class="aqa-kpi-label">
                  <span class="security-kpi-title">
                    <el-icon :size="15" color="#2563eb"><Lock /></el-icon>
                    安全与合规评分 (Security & Corporate Compliance)
                  </span>
                </div>
                <div class="security-kpi-score-row">
                  <span class="security-kpi-score tabular-nums">
                    {{ securityPosture.hasData ? securityPosture.score : '--' }}
                  </span>
                  <span class="kpi-sub-muted">/ 100</span>
                  <span class="aqa-pill" :class="securityPosture.meta.pillClass">
                    {{ securityPosture.meta.label }}
                  </span>
                </div>
              </div>
              <!-- 右侧：最近审计通过/违规统计与下钻链接 -->
              <div class="security-kpi-right">
                <div class="aqa-kpi-meta tabular-nums">
                  <template v-if="securityPosture.hasData">
                    通过 {{ securityPosture.passedChecks }} / {{ securityPosture.totalChecks }} 项 ·
                    <strong :class="securityPosture.failedChecks > 0 ? 'text-danger' : 'text-success'">
                      违规 {{ securityPosture.failedChecks }} 项
                    </strong>
                    <span v-if="securityPosture.auditedAt">
                      · {{ formatDateTime(securityPosture.auditedAt) }}
                    </span>
                  </template>
                  <template v-else>
                    覆盖越权矩阵、数据加解密规范与 14+ 条公司内部规范，点击立即发起扫描
                  </template>
                </div>
                <el-link type="primary" :underline="false">
                  进入安全与合规中心
                  <el-icon class="el-icon--right"><Right /></el-icon>
                </el-link>
              </div>
            </div>
          </div>
        </div>

        <!-- 缺陷分布趋势 + 14 维业务覆盖雷达 -->
        <div class="aqa-grid-2">
          <div class="aqa-card">
            <div class="aqa-card-header">
              <h2 class="aqa-card-title">
                <el-icon :size="16" color="#2563eb"><DataLine /></el-icon>
                缺陷严重级别分布与趋势
              </h2>
              <el-button link type="primary" @click="router.push('/defects')">
                全部缺陷
              </el-button>
            </div>
            <EChartBox :option="defectSeverityOption" height="310px" />
          </div>

          <div class="aqa-card">
            <div class="aqa-card-header">
              <h2 class="aqa-card-title">
                <el-icon :size="16" color="#2563eb"><PieChart /></el-icon>
                14 维业务覆盖雷达图
              </h2>
              <el-button link type="primary" @click="router.push('/coverage')">
                查看盲区分析
              </el-button>
            </div>
            <EChartBox :option="coverageRadarOption" height="310px" />
          </div>
        </div>

        <!-- 高风险业务热点 Top 10 (RiskEngine.scoreProjectRisks) -->
        <div v-loading="riskLoading" class="aqa-card">
          <div class="aqa-card-header">
            <h2 class="aqa-card-title">
              <el-icon :size="16" color="#b91c1c"><WarningFilled /></el-icon>
              高风险业务热点 Top 10
            </h2>
            <div class="aqa-toolbar-group">
              <template v-if="riskReport">
                <span class="aqa-pill tabular-nums" :class="overallRiskMeta.pillClass">
                  整体风险分 {{ formatScore(riskReport.overallRiskScore) }} · {{ overallRiskMeta.label }}
                </span>
                <span v-if="riskReport.impactedNodeCount" class="aqa-pill aqa-pill--info tabular-nums">
                  变更受影响节点 {{ riskReport.impactedNodeCount }}
                </span>
              </template>
              <el-button link type="primary" @click="router.push('/business-map')">
                前往业务地图下钻
              </el-button>
            </div>
          </div>

          <el-alert
            v-if="riskError"
            type="warning"
            :title="riskError"
            show-icon
            :closable="false"
            style="margin-bottom: 10px"
          />

          <!-- Top 10 风险热点交互台账（支持一键发起定向专项测试） -->
          <el-table
            v-if="topRiskHotspots.length > 0"
            :data="topRiskHotspots"
            stripe
            style="width: 100%"
          >
            <!-- 排名序号列 -->
            <el-table-column label="排名" width="66" align="center">
              <template #default="{ $index }">
                <span class="risk-rank tabular-nums">#{{ $index + 1 }}</span>
              </template>
            </el-table-column>
            <!-- 风险节点名称、类型及 Git Diff 影响标记 -->
            <el-table-column label="业务热点 / 目标节点" min-width="220">
              <template #default="{ row }">
                <div class="risk-name-cell">
                  <div class="risk-name-row">
                    <strong>{{ row.name }}</strong>
                    <span class="aqa-pill aqa-pill--neutral">{{ getRiskKindLabel(row.kind) }}</span>
                    <span v-if="row.impactedByDiff" class="aqa-pill aqa-pill--danger">Diff 影响</span>
                  </div>
                  <span class="mono-text text-muted">{{ row.key }}</span>
                </div>
              </template>
            </el-table-column>
            <!-- 综合风险分进度条与等宽数值 -->
            <el-table-column label="风险评分" width="180">
              <template #default="{ row }">
                <div class="risk-bar-cell">
                  <el-progress
                    :percentage="Number(formatScore(row.score))"
                    :stroke-width="8"
                    :show-text="false"
                    :color="getRiskLevelMeta(row.level).color"
                    style="flex: 1"
                  />
                  <strong class="tabular-nums risk-score-val">{{ formatScore(row.score) }}</strong>
                </div>
              </template>
            </el-table-column>
            <!-- 风险等级语义胶囊 -->
            <el-table-column label="风险等级" width="108">
              <template #default="{ row }">
                <span class="aqa-pill" :class="getRiskLevelMeta(row.level).pillClass">
                  {{ getRiskLevelMeta(row.level).label }}
                </span>
              </template>
            </el-table-column>
            <!-- 显著贡献风险因子标签 -->
            <el-table-column label="核心风险因子" min-width="210">
              <template #default="{ row }">
                <div class="factor-tags">
                  <el-tag
                    v-for="tag in extractRiskFactorTags(row)"
                    :key="tag"
                    size="small"
                    effect="plain"
                  >
                    {{ tag }}
                  </el-tag>
                  <span v-if="extractRiskFactorTags(row).length === 0" class="text-muted">-</span>
                </div>
              </template>
            </el-table-column>
            <!-- 推荐优先验证行动建议 -->
            <el-table-column label="建议验证行动" min-width="210" show-overflow-tooltip>
              <template #default="{ row }">
                {{ formatRecommendedAction(row) }}
              </template>
            </el-table-column>
            <!-- 快捷预填定向测试提示词并跳转自主测试中心 -->
            <el-table-column label="操作" width="120" fixed="right">
              <template #default="{ row }">
                <el-button link type="primary" :icon="Cpu" @click="launchTargetedRiskTest(row)">
                  定向测试
                </el-button>
              </template>
            </el-table-column>
          </el-table>

          <el-empty
            v-else-if="!riskError"
            :image-size="60"
            description="暂无高风险业务热点评估数据，请先执行全量项目扫描以激活风险引擎"
          />
        </div>

        <!-- 近期自主测试执行批次台账 -->
        <div class="aqa-card">
          <div class="aqa-card-header">
            <h2 class="aqa-card-title">近期测试执行批次</h2>
            <el-button link type="primary" @click="router.push('/executions')">
              进入实时执行中心
            </el-button>
          </div>

          <!-- 近期自主与回归测试批次明细表 -->
          <el-table
            v-if="(summary?.recentRuns?.length ?? 0) > 0"
            :data="summary?.recentRuns ?? []"
            stripe
            style="width: 100%"
          >
            <!-- 批次短 ID -->
            <el-table-column label="批次 ID" width="170">
              <template #default="{ row }">
                <span class="mono-text">{{ row.id.slice(0, 14) }}</span>
              </template>
            </el-table-column>
            <!-- 执行模式中文标签 -->
            <el-table-column label="执行模式" width="140">
              <template #default="{ row }">
                <el-tag size="small" effect="plain">{{ getRunModeLabel(row.mode) }}</el-tag>
              </template>
            </el-table-column>
            <!-- 批次运行状态胶囊 -->
            <el-table-column label="状态" width="120">
              <template #default="{ row }">
                <span class="aqa-pill" :class="getRunStatusMeta(row.status).pillClass">
                  {{ getRunStatusMeta(row.status).label }}
                </span>
              </template>
            </el-table-column>
            <!-- 任务自然语言指令或计划摘要 -->
            <el-table-column label="任务指令 / 说明" min-width="220" show-overflow-tooltip>
              <template #default="{ row }">
                {{ row.prompt || '结构化自动化测试计划' }}
              </template>
            </el-table-column>
            <!-- 通过/失败用例统计 -->
            <el-table-column label="执行结果" width="160">
              <template #default="{ row }">
                <span class="tabular-nums">{{ summarizeRunResult(row) }}</span>
              </template>
            </el-table-column>
            <!-- 端到端耗时 -->
            <el-table-column label="耗时" width="100">
              <template #default="{ row }">
                <span class="tabular-nums">
                  {{ formatDuration(getRunDurationMs(row.startedAt, row.finishedAt)) }}
                </span>
              </template>
            </el-table-column>
            <!-- 批次创建时间戳 -->
            <el-table-column label="创建时间" width="175">
              <template #default="{ row }">
                <span class="tabular-nums">{{ formatDateTime(row.createdAt) }}</span>
              </template>
            </el-table-column>
            <!-- 下钻至实时执行中心对应批次详情 -->
            <el-table-column label="操作" width="110" fixed="right">
              <template #default="{ row }">
                <el-button
                  link
                  type="primary"
                  @click="router.push({ path: '/executions', query: { runId: row.id } })"
                >
                  查看详情
                </el-button>
              </template>
            </el-table-column>
          </el-table>

          <el-empty v-else description="该项目尚未执行任何测试批次">
            <el-button type="primary" :icon="Cpu" @click="router.push('/autonomous-testing')">
              立即发起首次自主测试
            </el-button>
          </el-empty>
        </div>
      </div>
    </template>

    <!-- 多智能体协作矩阵与模型网关路由 4 标签抽屉（全中文化） -->
    <el-drawer
      v-model="systemDrawerOpen"
      title="多智能体协作矩阵与模型网关路由"
      size="920px"
    >
      <div v-loading="systemLoading" class="system-drawer-body">
        <div class="drawer-intro-bar">
          <div class="aqa-toolbar-group">
            <span class="aqa-pill aqa-pill--success">
              <el-icon :size="13"><Lock /></el-icon>
              全局安全红线：所有智能体均锁定冻结预期，严禁篡改断言与修改目标业务代码
            </span>
          </div>
          <div class="aqa-toolbar-group">
            <el-button size="small" :icon="Setting" @click="navigateToModelConfigCenter">
              打开模型配置中心
            </el-button>
            <el-button size="small" :icon="Refresh" :loading="systemLoading" @click="loadSystemStatus">
              刷新路由状态
            </el-button>
          </div>
        </div>

        <el-alert
          v-if="systemError"
          type="error"
          :title="systemError"
          show-icon
          :closable="false"
        />

        <!-- 4 标签多智能体与模型网关内省工作区 -->
        <el-tabs v-model="systemDrawerTab">
          <!-- Tab 1: 模型网关路由与预算（当前运行态、三档能力映射、四大供应商与 Token 预算） -->
          <el-tab-pane label="模型网关路由与预算" name="models">
            <div class="models-stack">
              <!-- 当前激活模式中文状态卡片（区分远程 OpenAI 兼容配置 vs 本地确定性模式） -->
              <div
                class="gateway-mode-card"
                :class="activeGatewaySummary.isRemote ? 'gateway-mode-card--remote' : 'gateway-mode-card--local'"
              >
                <!-- 顶行：运行模式胶囊、当前生效配置名称与一键切至 Tab 2 配置按钮 -->
                <div class="sub-panel-head">
                  <div class="aqa-toolbar-group">
                    <span
                      class="aqa-pill"
                      :class="activeGatewaySummary.isRemote ? 'aqa-pill--success' : 'aqa-pill--info'"
                    >
                      <el-icon :size="13">
                        <Connection v-if="activeGatewaySummary.isRemote" />
                        <Cpu v-else />
                      </el-icon>
                      当前运行模式：{{ activeGatewaySummary.modeLabel }}
                    </span>
                    <strong class="gateway-config-title">{{ activeGatewaySummary.configName }}</strong>
                    <span class="aqa-pill aqa-pill--neutral tabular-nums">
                      已保存外部配置 {{ activeGatewaySummary.savedConfigsCount }} 套
                    </span>
                  </div>
                  <el-button
                    size="small"
                    type="primary"
                    plain
                    :icon="Setting"
                    @click="systemDrawerTab = 'config'"
                  >
                    配置 OpenAI 兼容模型
                  </el-button>
                </div>

                <!-- 次行：远程接口地址或离线运行说明 + 本地降级保护开关状态 -->
                <div class="gateway-mode-meta">
                  <span v-if="activeGatewaySummary.baseUrl" class="mono-text">
                    当前接口地址：{{ activeGatewaySummary.baseUrl }}
                  </span>
                  <span v-else class="text-muted">
                    零费用离线确定性运行中，无需外网调用与外部密钥即可执行规划与启发式分析
                  </span>
                  <span class="aqa-pill aqa-pill--neutral">
                    失败自动回退本地启发式：{{ activeGatewaySummary.fallbackToLocal ? '已开启' : '已关闭' }}
                  </span>
                </div>
              </div>

              <!-- 三档模型能力路由中文表（按强推理层 / 经济快速层 / 视觉多模态层展示） -->
              <div class="sub-panel">
                <div class="sub-panel-head">
                  <span class="sub-panel-title">
                    <el-icon :size="15" color="#2563eb"><Operation /></el-icon>
                    三档能力模型路由映射（强推理层 / 经济快速层 / 视觉多模态层）
                  </span>
                </div>
                <!-- 单档位路由卡片：含档位名、底层协议、具体模型标识、中文定位与实时用量 -->
                <div v-if="normalizedModelTiers.length > 0" class="tier-grid">
                  <div v-for="t in normalizedModelTiers" :key="t.tier" class="tier-card">
                    <div class="tier-card-top">
                      <span class="aqa-pill" :class="getTierPillClass(t.tier)">
                        {{ t.displayLabel }}
                      </span>
                      <span class="text-muted">{{ t.displayProvider }}</span>
                    </div>
                    <div class="mono-text tier-model">{{ t.model }}</div>
                    <p class="agent-desc">{{ t.displayPurpose }}</p>
                    <div class="tier-usage-line tabular-nums">
                      <span>累计调用 {{ t.requests }} 次</span>
                      <span>消耗 {{ t.totalTokens.toLocaleString() }} Tokens</span>
                    </div>
                  </div>
                </div>
                <el-empty v-else :image-size="48" description="暂无模型档位路由数据" />
              </div>

              <!-- 四大模型供应商中文状态卡（展示当前生效、已就绪或未配置密钥） -->
              <div class="sub-panel">
                <div class="sub-panel-title">四大模型供应商就绪状态</div>
                <div v-if="normalizedProviders.length > 0" class="provider-grid">
                  <div v-for="p in normalizedProviders" :key="p.id || p.kind || p.name" class="provider-card">
                    <div class="provider-card-head">
                      <strong class="provider-card-name">{{ p.displayName }}</strong>
                      <span
                        class="aqa-pill"
                        :class="
                          p.active
                            ? 'aqa-pill--success'
                            : p.configured
                              ? 'aqa-pill--info'
                              : 'aqa-pill--neutral'
                        "
                      >
                        {{ p.active ? '当前生效' : p.configured ? '已就绪' : '未配置密钥' }}
                      </span>
                    </div>
                    <div class="provider-card-meta tabular-nums">
                      <span>累计请求 {{ p.requests }} 次</span>
                      <span>消耗 {{ p.totalTokens.toLocaleString() }} Tokens</span>
                    </div>
                  </div>
                </div>
                <span v-else class="text-muted">默认启用本地确定性启发式引擎</span>
              </div>

              <!-- Token 与调用预算中文监控（已消耗 / 上限 / 剩余 / 请求次数 / 预估成本） -->
              <div class="sub-panel">
                <div class="sub-panel-head">
                  <span class="sub-panel-title">
                    <el-icon :size="15" color="#2563eb"><Connection /></el-icon>
                    Token 与调用预算监控
                  </span>
                  <span class="aqa-pill aqa-pill--info tabular-nums">
                    已使用 {{ normalizedBudget.percent }}%
                  </span>
                </div>

                <!-- 4 格等宽预算核心数字统计栏 -->
                <div class="budget-metrics-row tabular-nums">
                  <div class="budget-metric-box">
                    <span class="text-muted">已消耗 / 预算上限</span>
                    <strong>
                      {{ normalizedBudget.usedTokens.toLocaleString() }} /
                      {{ normalizedBudget.maxTotalTokens.toLocaleString() }}
                    </strong>
                  </div>
                  <div class="budget-metric-box">
                    <span class="text-muted">剩余可用额度</span>
                    <strong>{{ normalizedBudget.remainingTokens.toLocaleString() }}</strong>
                  </div>
                  <div class="budget-metric-box">
                    <span class="text-muted">累计请求次数</span>
                    <strong>
                      {{ normalizedBudget.totalRequests }}
                      <span v-if="normalizedBudget.maxRequests > 0" class="text-muted">
                        / {{ normalizedBudget.maxRequests }}
                      </span>
                    </strong>
                  </div>
                  <div class="budget-metric-box">
                    <span class="text-muted">预估调用成本（美元）</span>
                    <strong>${{ normalizedBudget.estimatedCostUsd.toFixed(4) }}</strong>
                  </div>
                </div>

                <!-- 预算消耗进度条（60% 黄色告警、85% 红色预警） -->
                <el-progress
                  :percentage="normalizedBudget.percent"
                  :stroke-width="10"
                  :color="
                    normalizedBudget.percent >= 85
                      ? '#b91c1c'
                      : normalizedBudget.percent >= 60
                        ? '#d97706'
                        : '#2563eb'
                  "
                />
              </div>
            </div>
          </el-tab-pane>

          <!-- Tab 2: OpenAI 兼容模型配置（内嵌紧凑配置组件，保存/启用后立即热刷新 Tab 1） -->
          <el-tab-pane label="OpenAI 兼容模型配置" name="config">
            <OpenAiModelConfigPanel :compact="true" @changed="loadSystemStatus" />
          </el-tab-pane>

          <!-- Tab 3: 13 智能体协作矩阵（全中文角色名、职责、所属档位、读写边界与权限胶囊） -->
          <el-tab-pane
            :label="`13 智能体协作矩阵 (${localizedAgents.length})`"
            name="agents"
          >
            <div v-if="localizedAgents.length > 0" class="agent-grid">
              <div
                v-for="ag in localizedAgents"
                :key="ag.id || ag.role"
                class="agent-card"
              >
                <!-- 智能体头部：中文名称 + 能力档位胶囊 + 只读/读写边界胶囊 -->
                <div class="agent-card-top">
                  <div>
                    <strong class="agent-name" :title="ag.role || ag.id">{{ ag.cnName }}</strong>
                  </div>
                  <div class="aqa-toolbar-group">
                    <span class="aqa-pill" :class="getTierPillClass(ag.tierCode)">
                      {{ ag.cnTierLabel }}
                    </span>
                    <span
                      class="aqa-pill"
                      :class="ag.readOnly ? 'aqa-pill--info' : 'aqa-pill--warning'"
                    >
                      {{ ag.readOnly ? '只读' : '读写' }}
                    </span>
                  </div>
                </div>

                <!-- 智能体核心中文职责描述 -->
                <p class="agent-desc">{{ ag.cnDescription }}</p>

                <!-- 不可变安全红线徽章（预期防篡改已锁定 / 独立验证通道） -->
                <div class="agent-lock-row">
                  <span class="aqa-pill aqa-pill--success">
                    <el-icon :size="12"><Lock /></el-icon>
                    预期防篡改已锁定
                  </span>
                  <span v-if="ag.independentExecution" class="aqa-pill aqa-pill--purple">
                    独立验证
                  </span>
                </div>

                <!-- 细粒度中文授权能力标签胶囊 -->
                <div class="agent-perms">
                  <el-tag
                    v-for="permLabel in ag.cnPermissionLabels"
                    :key="permLabel"
                    size="small"
                    effect="plain"
                  >
                    {{ permLabel }}
                  </el-tag>
                </div>
              </div>
            </div>
            <el-empty v-else description="暂未拉取到智能体协作矩阵数据" />
          </el-tab-pane>

          <!-- Tab 4: 7 大测试技能包（全中文技能名、描述、适用智能体中文名与技能标签） -->
          <el-tab-pane
            :label="`7 大测试技能包 (${localizedSkills.length})`"
            name="skills"
          >
            <div v-if="localizedSkills.length > 0" class="skill-grid">
              <div v-for="sk in localizedSkills" :key="sk.id" class="skill-card">
                <!-- 技能包标题与版本号胶囊 -->
                <div class="skill-head">
                  <span class="skill-title" :title="sk.id">
                    <el-icon :size="15" color="#2563eb"><MagicStick /></el-icon>
                    <strong>{{ sk.cnName }}</strong>
                  </span>
                  <span v-if="sk.version" class="aqa-pill aqa-pill--neutral tabular-nums">
                    版本 {{ sk.version }}
                  </span>
                </div>
                <!-- 技能包中文用途描述 -->
                <p class="skill-desc">{{ sk.cnDescription }}</p>
                <!-- 适用智能体中文名称列表 -->
                <div v-if="sk.cnApplicableRoles.length > 0" class="skill-roles-box">
                  <span class="skill-roles-label">适用智能体：</span>
                  <div class="agent-perms">
                    <span
                      v-for="roleName in sk.cnApplicableRoles"
                      :key="roleName"
                      class="aqa-pill aqa-pill--info"
                    >
                      {{ roleName }}
                    </span>
                  </div>
                </div>
                <!-- 技能包中文能力标签 -->
                <div v-if="sk.cnTags.length > 0" class="agent-perms">
                  <el-tag v-for="t in sk.cnTags" :key="t" size="small" effect="plain">
                    {{ t }}
                  </el-tag>
                </div>
              </div>
            </div>
            <el-empty v-else description="暂未发现已加载的测试技能包" />
          </el-tab-pane>
        </el-tabs>
      </div>
    </el-drawer>
  </div>
</template>

<style scoped>
/* -------------------------------------------------------------------------- */
/* 1. 驾驶舱整体纵向布局与门禁/KPI 顶栏                                           */
/* -------------------------------------------------------------------------- */

/* 驾驶舱核心卡片纵向堆叠容器 */
.cockpit-content {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

/* 顶部首屏网格：左侧 360px 发布门禁卡 + 右侧 2x2 KPI 指标卡 */
.cockpit-hero-grid {
  display: grid;
  grid-template-columns: 360px 1fr;
  gap: 16px;
}

/* 中等以下视口自动折叠为单列布局，防止评分数字换行 */
@media (max-width: 1180px) {
  .cockpit-hero-grid {
    grid-template-columns: 1fr;
  }
}

/* 发布门禁裁决主卡片 */
.gate-card {
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 14px;
}

/* 门禁卡头部：标题与三态裁决胶囊 */
.gate-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

/* 门禁卡主体：综合质量分、进度条与裁决说明 */
.gate-body {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

/* 综合分与满分基准基线对齐 */
.score-block {
  display: flex;
  align-items: baseline;
  gap: 8px;
}

.score-number {
  font-size: 38px;
  font-weight: 700;
  color: var(--aqa-ink-primary);
  line-height: 1;
}

.score-unit {
  font-size: 13px;
  color: var(--aqa-ink-muted);
}

.gate-desc {
  margin: 0;
  font-size: 12px;
  color: var(--aqa-ink-secondary);
}

/* 门禁卡底部快捷跳转操作区 */
.gate-footer {
  display: flex;
  align-items: center;
  gap: 10px;
}

/* 驾驶舱右侧 2 列 KPI 网格 */
.cockpit-kpis {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

/* 跨两列的安全与合规评分紧凑概览卡 */
.security-kpi-card {
  grid-column: 1 / -1;
  flex-direction: row;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
  cursor: pointer;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

.security-kpi-card:hover {
  border-color: var(--aqa-primary);
  box-shadow: var(--aqa-shadow-md);
}

.security-kpi-left {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.security-kpi-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-weight: 600;
  color: var(--aqa-ink-secondary);
}

.security-kpi-score-row {
  display: flex;
  align-items: baseline;
  gap: 8px;
  flex-wrap: wrap;
}

.security-kpi-score {
  font-size: 26px;
  font-weight: 700;
  color: var(--aqa-ink-primary);
  line-height: 1.1;
}

.security-kpi-right {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 6px;
}

@media (max-width: 780px) {
  .security-kpi-right {
    align-items: flex-start;
  }
}

/* P0 致命缺陷次级高亮与规则分母弱化文本 */
.kpi-sub-danger {
  font-size: 14px;
  font-weight: 600;
  color: var(--aqa-danger);
}

.kpi-sub-muted {
  font-size: 15px;
  font-weight: 500;
  color: var(--aqa-ink-muted);
}

/* 语义状态文本色（符合 WCAG AA 对比度） */
.text-danger {
  color: var(--aqa-danger);
}

.text-success {
  color: var(--aqa-success);
}

.text-muted {
  color: var(--aqa-ink-muted);
  font-size: 12px;
}

/* -------------------------------------------------------------------------- */
/* 2. 高风险业务热点 Top 10 表格样式                                             */
/* -------------------------------------------------------------------------- */

/* 排名序号采用等宽字体保证列视觉对齐 */
.risk-rank {
  font-size: 13px;
  font-weight: 700;
  color: var(--aqa-ink-secondary);
}

/* 热点名称与唯一键纵向排列 */
.risk-name-cell {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.risk-name-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

/* 风险评分水平进度条与等宽数值并排 */
.risk-bar-cell {
  display: flex;
  align-items: center;
  gap: 10px;
}

.risk-score-val {
  min-width: 28px;
  text-align: right;
  font-size: 13px;
  color: var(--aqa-ink-primary);
}

/* 风险因子标签流式换行容器 */
.factor-tags {
  display: flex;
  gap: 5px;
  flex-wrap: wrap;
}

/* -------------------------------------------------------------------------- */
/* 3. 多智能体、技能清单与模型网关抽屉样式                                         */
/* -------------------------------------------------------------------------- */

/* 抽屉主内容栈 */
.system-drawer-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

/* 抽屉顶部安全红线声明与刷新操作栏 */
.drawer-intro-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

/* 13 智能体角色卡与 7 大技能卡响应式网格 */
.agent-grid,
.skill-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(360px, 1fr));
  gap: 12px;
}

/* 智能体与技能单个卡片容器（纯净浅灰底 + 1px 细边框） */
.agent-card,
.skill-card {
  border: 1px solid var(--aqa-border);
  border-radius: var(--aqa-radius-md);
  padding: 12px 14px;
  background: var(--aqa-bg-subtle);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

/* 卡片顶栏：角色名 + 模型层级/读写权限徽章 */
.agent-card-top,
.skill-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.agent-name {
  font-size: 14px;
  color: var(--aqa-ink-primary);
}

.agent-desc,
.skill-desc {
  margin: 0;
  font-size: 12px;
  color: var(--aqa-ink-secondary);
  line-height: 1.55;
}

/* 冻结期望不可篡改安全锁指示行 */
.agent-lock-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

/* 权限码标签列表 */
.agent-perms {
  display: flex;
  gap: 5px;
  flex-wrap: wrap;
}

.skill-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  color: var(--aqa-ink-primary);
}

.skill-roles-box {
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.skill-roles-label {
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

/* 模型网关子面板纵向布局 */
.models-stack {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

/* 激活模式中文状态卡片（整框 1px 语义边框，无装饰左侧色条） */
.gateway-mode-card {
  border-radius: var(--aqa-radius-md);
  border: 1px solid var(--aqa-border);
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

/* 远程大模型生效态绿色语义边框与柔和背景 */
.gateway-mode-card--remote {
  background: var(--aqa-success-bg);
  border-color: var(--aqa-success-border);
}

/* 本地启发式离线态蓝色语义边框与柔和背景 */
.gateway-mode-card--local {
  background: var(--aqa-info-bg);
  border-color: var(--aqa-info-border);
}

/* 当前激活配置展示名称 */
.gateway-config-title {
  font-size: 14px;
  color: var(--aqa-ink-primary);
}

/* 网关接口地址与回退保护状态辅助行 */
.gateway-mode-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

/* 抽屉内分组浅灰白边子面板 */
.sub-panel {
  border: 1px solid var(--aqa-border);
  border-radius: var(--aqa-radius-md);
  padding: 14px 16px;
  background: var(--aqa-bg-subtle);
  display: flex;
  flex-direction: column;
  gap: 12px;
}

/* 子面板头部左右分布栏 */
.sub-panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

/* 子面板图标与中文小标题 */
.sub-panel-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 600;
  color: var(--aqa-ink-primary);
}

/* Token 预算 4 格统计条 */
.budget-metrics-row {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: 10px;
}

/* 单个预算统计指标白底格 */
.budget-metric-box {
  padding: 10px 12px;
  border-radius: var(--aqa-radius-sm);
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-surface);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.budget-metric-box strong {
  font-size: 15px;
  color: var(--aqa-ink-primary);
}

/* 三档模型路由卡片网格 */
.tier-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
  gap: 10px;
}

/* 单档位路由卡片 */
.tier-card {
  padding: 12px;
  border-radius: var(--aqa-radius-sm);
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-surface);
  display: flex;
  flex-direction: column;
  gap: 6px;
}

/* 档位头部：左侧中文档位胶囊 + 右侧供应商名 */
.tier-card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

/* 当前生效具体模型名主色强调 */
.tier-model {
  font-weight: 600;
  color: var(--aqa-primary);
  word-break: break-all;
}

/* 档位底部调用次数与 Token 统计行 */
.tier-usage-line {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding-top: 6px;
  border-top: 1px solid var(--aqa-border);
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

/* 四大供应商中文状态卡片网格 */
.provider-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 10px;
}

/* 单个供应商状态卡片 */
.provider-card {
  padding: 10px 12px;
  border-radius: var(--aqa-radius-sm);
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-surface);
  display: flex;
  flex-direction: column;
  gap: 6px;
}

/* 供应商卡片首行：中文名称与激活/就绪胶囊 */
.provider-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.provider-card-name {
  font-size: 13px;
  color: var(--aqa-ink-primary);
}

/* 供应商底部累计请求与 Token 消耗 */
.provider-card-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
  color: var(--aqa-ink-muted);
}
</style>

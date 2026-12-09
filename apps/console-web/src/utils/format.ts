/**
 * @fileoverview 指标格式化、状态元数据映射与领域数据规范化工具库
 * Domain Formatting, Semantic Status Metadata & Payload Normalizers for AQA Console Web.
 *
 * 提供以下核心能力：
 * 1. 14 维业务覆盖率定义、中英文说明与后端字段多别名兼容提取 (`extractCoverage14Dimensions`)；
 * 2. 6 态测试判定、发布门禁裁决、严重度、缺陷流转状态、风险等级与 8 层 Oracle 语义徽章映射；
 * 3. 缺陷去重计数 (`extractDefectOccurrenceCount`)、分诊元数据、8 层 Oracle 汇总及自主探索状态图规范化提取；
 * 4. 时间、耗时、百分比与安全 JSON 序列化格式化工具。
 */

import type {
  CoverageSnapshotItem,
  DefectItem,
  DefectPatternSource,
  DefectSource,
  DefectStatus,
  DefectTriageHistoryEntry,
  ExplorationAnomalyKind,
  ExplorationGraph,
  ExplorationLlmInsight,
  ExplorationPersona,
  FeatureHealth,
  ModelTier,
  OpenAiPreset,
  OracleAssertionResult,
  OracleLayer,
  OracleLayerBreakdownItem,
  OracleSummary,
  ReleaseVerdict,
  RiskLevel,
  RunLlmUsageBucket,
  RunLlmUsageSummary,
  SecurityAuditVerdict,
  SecurityCheckKind,
  SecurityDomain,
  Severity,
  TestRunDetail,
  TestRunItem,
  TestVerdict,
} from '@/types/domain';

/**
 * 归一化后的单维覆盖率展示指标。
 * Normalized metric entry for one of the 14 coverage dimensions.
 */
export interface DimensionMetric {
  /** 标准维度键名 */
  key: string;
  /** 中文展示名称 */
  label: string;
  /** 英文对照标签 */
  enLabel: string;
  /** 维度含义与分母口径说明 */
  description: string;
  /** 归一化后的百分比数值 (0..100) */
  value: number;
  /** 已覆盖/已验证数量（可选） */
  covered?: number;
  /** 已发现基线总数（分母，可选） */
  total?: number;
}

/**
 * 14 维业务与技术覆盖标准定义（严格以已发现范围为分母，兼容 Prisma 列名与 Core Engine 键名）。
 * Canonical 14-dimension coverage definitions with Chinese descriptions and backend key aliases.
 */
export const COVERAGE_14_DEFINITIONS: Array<{
  key: string;
  label: string;
  enLabel: string;
  description: string;
  aliases: string[];
}> = [
  {
    key: 'requirement',
    label: '需求覆盖',
    enLabel: 'Requirement',
    description: '已通过冻结断言验证的需求条目占已发现需求总数的比例',
    aliases: ['requirement', 'requirementCoverage'],
  },
  {
    key: 'feature',
    label: '功能与实体覆盖',
    enLabel: 'Feature & Entity',
    description: '已被测试验证的核心业务功能域与领域实体占已建模总数的比例',
    aliases: ['feature', 'featureCoverage', 'entityCoverage', 'entity'],
  },
  {
    key: 'page',
    label: '页面路由覆盖',
    enLabel: 'UI Route / Page',
    description: '已被 Playwright 或探索引擎访问验证的前端路由占已发现页面总数的比例',
    aliases: ['page', 'pageCoverage', 'uiRouteCoverage', 'uiRoute'],
  },
  {
    key: 'action',
    label: '页面交互覆盖',
    enLabel: 'UI Action',
    description: '已被真实操作验证的关键表单提交、筛选与按钮交互占已发现交互点的比例',
    aliases: ['action', 'actionCoverage', 'uiInteractionCoverage', 'uiInteraction'],
  },
  {
    key: 'api',
    label: '接口契约覆盖',
    enLabel: 'API Endpoint',
    description: '已被测试执行覆盖的后端 HTTP/RPC 接口占知识图谱已发现接口总数的比例',
    aliases: ['api', 'apiCoverage', 'apiEndpointCoverage', 'apiEndpoint'],
  },
  {
    key: 'state',
    label: '状态与并发覆盖',
    enLabel: 'State & Concurrency',
    description: '已被遍历验证的业务状态节点及并发竞态场景占已识别状态空间的比例',
    aliases: ['state', 'stateCoverage', 'concurrencyScenarioCoverage', 'concurrencyScenario'],
  },
  {
    key: 'stateTransition',
    label: '状态机转换覆盖',
    enLabel: 'State Transition',
    description: '已验证的合法/非法业务状态流转边占状态机定义转换总数的比例',
    aliases: ['stateTransition', 'stateTransitionCoverage'],
  },
  {
    key: 'businessRule',
    label: '业务规则覆盖',
    enLabel: 'Business Rule',
    description: '已绑定断言并执行校验的财务/审批等业务规则占总规则数的比例',
    aliases: ['businessRule', 'businessRuleCoverage'],
  },
  {
    key: 'permission',
    label: '权限与租户隔离',
    enLabel: 'Permission & Tenant',
    description: '已执行越权与跨租户边界探测的权限策略占全部策略总数的比例',
    aliases: ['permission', 'permissionCoverage', 'permissionPolicyCoverage', 'permissionPolicy'],
  },
  {
    key: 'parameterCombination',
    label: '参数边界与组合',
    enLabel: 'Parameter & Boundary',
    description: '等价类、边界值与正交参数组合探测覆盖率',
    aliases: ['parameterCombination', 'parameterCombinationCoverage', 'dataBoundaryCoverage', 'dataBoundary'],
  },
  {
    key: 'businessException',
    label: '业务异常路径',
    enLabel: 'Business Exception',
    description: '异常输入、失败回滚与降级兜底路径的覆盖验证比例',
    aliases: ['businessException', 'businessExceptionCoverage', 'errorPathCoverage', 'errorPath'],
  },
  {
    key: 'codeBranch',
    label: '代码变更影响',
    enLabel: 'Code Impact / Branch',
    description: '代码静态分支与最近 Git Diff 受影响节点的回归验证覆盖比例',
    aliases: ['codeBranch', 'codeBranchCoverage', 'codeChangeImpactCoverage', 'codeChangeImpact'],
  },
  {
    key: 'mutationScore',
    label: '变异击杀得分',
    enLabel: 'Mutation Score',
    description: '业务语义变异体被现有冻结断言成功拦截击杀的比率（衡量用例有效度）',
    aliases: ['mutationScore', 'mutation'],
  },
  {
    key: 'historicalDefectRegression',
    label: '历史缺陷与安全回归',
    enLabel: 'Defect & Security Reg',
    description: '已沉淀为永久回归用例的历史缺陷及安全基线检查项的通过覆盖率',
    aliases: [
      'historicalDefectRegression',
      'historicalDefectRegressionCoverage',
      'defectRegression',
      'securityCheckCoverage',
      'securityCheck',
    ],
  },
];

/**
 * 根据后端覆盖率维度键名或别名解析规范中文标签。
 * Resolves a backend coverage dimension key or alias into its Chinese display label.
 */
export function getCoverageDimensionLabel(dimension: string | undefined): string {
  if (!dimension) return '-';
  const normalized = dimension.trim();
  const match = COVERAGE_14_DEFINITIONS.find(
    (d) =>
      d.key.toLowerCase() === normalized.toLowerCase() ||
      d.aliases.some((alias) => alias.toLowerCase() === normalized.toLowerCase())
  );
  return match ? match.label : dimension;
}

/**
 * 将覆盖率数值归一化至 `0..100` 区间，保留 1 位小数。
 * Normalizes a numeric coverage value into `[0, 100]` with one decimal place.
 */
export function normalizePercent(value: unknown, treatUnitIntervalAsPercent = false): number {
  const num = Number(value);
  if (!Number.isFinite(num) || num < 0) return 0;
  const scaled = treatUnitIntervalAsPercent && num <= 1 ? num * 100 : num;
  return Math.min(100, Math.max(0, Math.round(scaled * 10) / 10));
}

/**
 * 将 `CoverageSnapshotItem` 转换为 14 维覆盖指标数组，内置两层兼容策略：
 * 1. 字段名兼容：优先读取 `detailsJson.dimensions` / `detailsJson.metrics` 中的结构化对象（保留 `covered`/`total` 分母），
 *    再回退至 Prisma 顶层列字段（如 `uiRouteCoverage`、`apiEndpointCoverage`）；
 * 2. 量纲兼容：当全部非零原始值与 `overallScore` 均位于 `[0, 1]` 时自动按小数制乘以 100 转换为百分制。
 *
 * Extracts all 14 coverage dimension metrics (including `covered`/`total` denominators)
 * from either flat Prisma columns or nested `detailsJson.dimensions` / `detailsJson.metrics`.
 */
export function extractCoverage14Dimensions(
  source: CoverageSnapshotItem | Record<string, unknown> | null | undefined
): DimensionMetric[] {
  if (!source || typeof source !== 'object') {
    return COVERAGE_14_DEFINITIONS.map((def) => ({
      key: def.key,
      label: def.label,
      enLabel: def.enLabel,
      description: def.description,
      value: 0,
    }));
  }

  const record = source as Record<string, unknown>;
  const details =
    record.detailsJson && typeof record.detailsJson === 'object'
      ? (record.detailsJson as Record<string, unknown>)
      : {};
  const nestedMetrics =
    details.dimensions && typeof details.dimensions === 'object'
      ? (details.dimensions as Record<string, unknown>)
      : details.metrics && typeof details.metrics === 'object'
        ? (details.metrics as Record<string, unknown>)
        : {};
  const denominators =
    details.denominators && typeof details.denominators === 'object'
      ? (details.denominators as Record<string, { covered?: number; total?: number }>)
      : {};

  const rawValues: number[] = [];
  const rawPicked = COVERAGE_14_DEFINITIONS.map((def) => {
    let val: unknown;
    // 优先读取嵌套详情对象（含精确 covered/total），再回退至快照顶层列字段
    for (const alias of def.aliases) {
      if (nestedMetrics[alias] !== undefined && nestedMetrics[alias] !== null) {
        val = nestedMetrics[alias];
        break;
      }
      if (record[alias] !== undefined && record[alias] !== null) {
        val = record[alias];
        break;
      }
    }
    const numeric =
      typeof val === 'object' && val !== null && 'percentage' in (val as Record<string, unknown>)
        ? Number((val as Record<string, unknown>).percentage)
        : Number(val ?? 0);
    if (Number.isFinite(numeric)) rawValues.push(numeric);

    let covered: number | undefined;
    let total: number | undefined;
    for (const alias of def.aliases) {
      if (denominators[alias]) {
        covered = denominators[alias].covered;
        total = denominators[alias].total;
        break;
      }
    }
    if (typeof val === 'object' && val !== null) {
      const obj = val as Record<string, unknown>;
      if (typeof obj.covered === 'number') covered = obj.covered;
      if (typeof obj.total === 'number') total = obj.total;
    }

    return { def, numeric: Number.isFinite(numeric) ? numeric : 0, covered, total };
  });

  // 自动识别 0..1 小数制 vs 0..100 百分制
  const maxRaw = Math.max(0, ...rawValues);
  const overall = Number(record.overallScore ?? 0);
  const isUnitInterval = maxRaw > 0 && maxRaw <= 1 && overall <= 1;

  return rawPicked.map(({ def, numeric, covered, total }) => ({
    key: def.key,
    label: def.label,
    enLabel: def.enLabel,
    description: def.description,
    value: normalizePercent(numeric, isUnitInterval),
    covered,
    total,
  }));
}

/**
 * 格式化百分比字符串（自动兼容 0..1 与 0..100 输入）。
 * Formats a unit-interval or percentage value as `XX.X%`.
 */
export function formatPercent(value: unknown): string {
  const num = Number(value);
  if (!Number.isFinite(num)) return '0.0%';
  const pct = num > 0 && num <= 1 ? num * 100 : num;
  return `${Math.min(100, Math.max(0, pct)).toFixed(1)}%`;
}

/**
 * 格式化 0..100 整型评分字符串（自动兼容 0..1 归一化输入）。
 * Formats a score value as a rounded integer in `[0, 100]`.
 */
export function formatScore(value: unknown): string {
  const num = Number(value);
  if (!Number.isFinite(num)) return '0';
  const scaled = num > 0 && num <= 1 ? num * 100 : num;
  return `${Math.round(Math.min(100, Math.max(0, scaled)))}`;
}

/**
 * 格式化本地日期时间为 `YYYY-MM-DD HH:mm:ss`。
 * Formats an ISO timestamp or Date instance into `YYYY-MM-DD HH:mm:ss`.
 */
export function formatDateTime(value: string | Date | null | undefined): string {
  if (!value) return '-';
  const d = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(d.getTime())) return String(value);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

/**
 * 格式化毫秒级耗时为人类可读字符串（`ms` / `s` / `m s`）。
 * Formats elapsed milliseconds into a concise human-readable duration string.
 */
export function formatDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return '-';
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const sec = ms / 1000;
  if (sec < 60) return `${sec.toFixed(1)}s`;
  const min = Math.floor(sec / 60);
  const rem = Math.round(sec % 60);
  return `${min}m ${rem}s`;
}

/**
 * 计算测试批次从启动到结束（或当前时刻）的耗时毫秒数。
 * Computes elapsed duration in milliseconds between `startedAt` and `finishedAt` (or now).
 */
export function getRunDurationMs(startedAt?: string | null, finishedAt?: string | null): number | null {
  if (!startedAt) return null;
  const start = new Date(startedAt).getTime();
  const end = finishedAt ? new Date(finishedAt).getTime() : Date.now();
  if (Number.isNaN(start) || Number.isNaN(end) || end < start) return null;
  return end - start;
}

/**
 * 业务功能节点四态健康元信息表。
 * Visual metadata for the 4 Feature Health states.
 */
export const FEATURE_HEALTH_META: Record<
  FeatureHealth,
  { label: string; pillClass: string; color: string }
> = {
  VERIFIED: { label: '已充分验证', pillClass: 'aqa-pill--success', color: '#15803d' },
  BLIND_SPOT: { label: '存在测试盲区', pillClass: 'aqa-pill--warning', color: '#b45309' },
  HAS_DEFECTS: { label: '发现缺陷', pillClass: 'aqa-pill--danger', color: '#b91c1c' },
  UNCONFIRMED_RULE: { label: '规则待确认', pillClass: 'aqa-pill--purple', color: '#6d28d9' },
};

/**
 * 查询功能节点健康状态的展示标签与样式类。
 * Returns label, pill CSS class, and semantic color for a Feature Health value.
 */
export function getFeatureHealthMeta(health: string | undefined) {
  const key = (health || 'BLIND_SPOT').toUpperCase() as FeatureHealth;
  return FEATURE_HEALTH_META[key] ?? FEATURE_HEALTH_META.BLIND_SPOT;
}

/**
 * 6 态测试判定展示元信息表。
 * Visual metadata for the 6 strict Test Verdict states.
 */
export const VERDICT_META: Record<
  TestVerdict,
  { label: string; tagType: 'success' | 'danger' | 'warning' | 'info' | 'primary'; pillClass: string }
> = {
  PASSED: { label: 'PASSED · 通过', tagType: 'success', pillClass: 'aqa-pill--success' },
  FAILED: { label: 'FAILED · 失败', tagType: 'danger', pillClass: 'aqa-pill--danger' },
  INCONCLUSIVE: { label: 'INCONCLUSIVE · 待定', tagType: 'warning', pillClass: 'aqa-pill--warning' },
  BLOCKED: { label: 'BLOCKED · 阻塞', tagType: 'info', pillClass: 'aqa-pill--neutral' },
  INFRA_ERROR: { label: 'INFRA_ERROR · 环境异常', tagType: 'danger', pillClass: 'aqa-pill--purple' },
  FLAKY: { label: 'FLAKY · 不稳定', tagType: 'warning', pillClass: 'aqa-pill--warning' },
};

/**
 * 查询测试判定状态的展示标签与样式类。
 * Looks up label and semantic styling for a `TestVerdict`.
 */
export function getVerdictMeta(verdict: string | undefined) {
  const key = (verdict || 'INCONCLUSIVE').toUpperCase() as TestVerdict;
  return VERDICT_META[key] ?? VERDICT_META.INCONCLUSIVE;
}

/**
 * 发布门禁三态裁决元信息表。
 * Visual metadata for `ALLOW`, `WARN`, and `BLOCK` release verdicts.
 */
export const RELEASE_VERDICT_META: Record<
  ReleaseVerdict,
  { label: string; subtitle: string; pillClass: string; color: string }
> = {
  ALLOW: {
    label: 'ALLOW · 准予发布',
    subtitle: '关键质量门禁均已达标，无阻断缺陷',
    pillClass: 'aqa-pill--success',
    color: '#15803d',
  },
  WARN: {
    label: 'WARN · 风险提示',
    subtitle: '存在非阻断告警或测试盲区，建议人工复核后放行',
    pillClass: 'aqa-pill--warning',
    color: '#b45309',
  },
  BLOCK: {
    label: 'BLOCK · 阻断发布',
    subtitle: '存在严重缺陷、核心规则偏差或覆盖率低于门禁阈值',
    pillClass: 'aqa-pill--danger',
    color: '#b91c1c',
  },
};

/**
 * 查询发布门禁裁决展示元信息。
 * Looks up semantic badge metadata for a `ReleaseVerdict`.
 */
export function getReleaseVerdictMeta(verdict: string | undefined) {
  const key = (verdict || 'WARN').toUpperCase() as ReleaseVerdict;
  return RELEASE_VERDICT_META[key] ?? RELEASE_VERDICT_META.WARN;
}

/**
 * 缺陷严重度元信息表。
 * Visual metadata for defect severity levels (`CRITICAL`..`INFO`).
 */
export const SEVERITY_META: Record<
  Severity,
  { label: string; pillClass: string; color: string }
> = {
  CRITICAL: { label: 'P0 致命', pillClass: 'aqa-pill--danger', color: '#991b1b' },
  HIGH: { label: 'P1 严重', pillClass: 'aqa-pill--danger', color: '#dc2626' },
  MEDIUM: { label: 'P2 中等', pillClass: 'aqa-pill--warning', color: '#d97706' },
  LOW: { label: 'P3 较低', pillClass: 'aqa-pill--info', color: '#0284c7' },
  INFO: { label: '提示', pillClass: 'aqa-pill--neutral', color: '#64748b' },
};

/**
 * 查询缺陷严重度展示标签与语义配色。
 * Looks up display metadata for a defect severity string.
 */
export function getSeverityMeta(severity: string | undefined) {
  const key = (severity || 'MEDIUM').toUpperCase() as Severity;
  return SEVERITY_META[key] ?? SEVERITY_META.MEDIUM;
}

/**
 * 风险评估等级元信息表（用于驾驶舱高风险热点 Top 10 卡片）。
 * Visual metadata for RiskEngine levels (`CRITICAL` / `HIGH` / `MEDIUM` / `LOW`).
 */
export const RISK_LEVEL_META: Record<
  RiskLevel,
  { label: string; pillClass: string; color: string }
> = {
  CRITICAL: { label: '极高风险', pillClass: 'aqa-pill--danger', color: '#b91c1c' },
  HIGH: { label: '高风险', pillClass: 'aqa-pill--warning', color: '#d97706' },
  MEDIUM: { label: '中风险', pillClass: 'aqa-pill--info', color: '#2563eb' },
  LOW: { label: '低风险', pillClass: 'aqa-pill--success', color: '#15803d' },
};

/**
 * 查询风险等级对应的中文标签、胶囊样式与进度条色彩。
 * Resolves label, pill class, and bar color for a `RiskLevel`.
 */
export function getRiskLevelMeta(level: string | undefined) {
  const key = (level || 'MEDIUM').toUpperCase() as RiskLevel;
  return RISK_LEVEL_META[key] ?? RISK_LEVEL_META.MEDIUM;
}

/**
 * 风险因子字段中文化标签映射表。
 * Human-readable Chinese labels for `@aqa/risk-engine` risk factor keys.
 */
export const RISK_FACTOR_LABELS: Record<string, string> = {
  financialSensitivity: '财务口径敏感',
  rbacSensitivity: '权限租户敏感',
  changeImpact: '近期代码变更',
  defectHistory: '历史缺陷高发',
  unverifiedRules: '规则待验证',
  driftPenalty: '规则偏差告警',
  coverageGap: '覆盖率缺口',
};

/**
 * 缺陷分诊与流转状态展示元信息表。
 * Visual metadata for all defect triage workflow statuses.
 */
export const DEFECT_STATUS_META: Record<
  DefectStatus,
  { label: string; pillClass: string }
> = {
  OPEN: { label: '待处理 (OPEN)', pillClass: 'aqa-pill--danger' },
  TRIAGED: { label: '已分拣 (TRIAGED)', pillClass: 'aqa-pill--warning' },
  CONFIRMED: { label: '已确认 (CONFIRMED)', pillClass: 'aqa-pill--warning' },
  IN_PROGRESS: { label: '修复中 (IN_PROGRESS)', pillClass: 'aqa-pill--info' },
  FIXED: { label: '已修复 (FIXED)', pillClass: 'aqa-pill--success' },
  REGRESSION_ADDED: { label: '已沉淀回归', pillClass: 'aqa-pill--success' },
  FALSE_POSITIVE: { label: '误报 (FALSE_POSITIVE)', pillClass: 'aqa-pill--neutral' },
  WONT_FIX: { label: '暂不修复 (WONT_FIX)', pillClass: 'aqa-pill--neutral' },
  DUPLICATE: { label: '重复 (DUPLICATE)', pillClass: 'aqa-pill--purple' },
};

/**
 * 查询缺陷流转状态的中文展示标签与样式类。
 * Looks up label and badge CSS class for a defect status.
 */
export function getDefectStatusMeta(status: string | undefined) {
  const key = (status || 'OPEN').toUpperCase() as DefectStatus;
  return DEFECT_STATUS_META[key] ?? { label: status || 'OPEN', pillClass: 'aqa-pill--neutral' };
}

/**
 * 从缺陷实体及其去重元数据（`occurrenceCount` / `metadataJson` / `evidenceUrisJson` / `defectPattern`）提取累计发生次数。
 * Extracts deduplicated occurrence count from a defect record across direct or nested metadata fields.
 */
export function extractDefectOccurrenceCount(defect: DefectItem | null | undefined): number {
  if (!defect) return 1;
  const candidates: unknown[] = [
    defect.occurrenceCount,
    defect.metadataJson?.occurrenceCount,
    defect.defectPattern?.occurrenceCount,
  ];
  if (defect.evidenceUrisJson && typeof defect.evidenceUrisJson === 'object' && !Array.isArray(defect.evidenceUrisJson)) {
    const meta = defect.evidenceUrisJson as Record<string, unknown>;
    candidates.push(meta.occurrenceCount);
    if (meta.deduplication && typeof meta.deduplication === 'object') {
      candidates.push((meta.deduplication as Record<string, unknown>).occurrenceCount);
    }
  }
  for (const val of candidates) {
    const num = Number(val);
    if (Number.isFinite(num) && num >= 1) return Math.round(num);
  }
  return 1;
}

/**
 * 提取缺陷的分诊备注、指派人与分诊历史（兼容顶层字段与 `evidenceUrisJson`/`metadataJson` 持久化结构）。
 * Extracts triage note, assignee, and triage history from a defect item.
 */
export function extractDefectTriageMeta(defect: DefectItem | null | undefined): {
  triageNote: string;
  assignee: string;
  triageHistory: DefectTriageHistoryEntry[];
} {
  if (!defect) {
    return { triageNote: '', assignee: '', triageHistory: [] };
  }
  const extra =
    defect.evidenceUrisJson &&
    typeof defect.evidenceUrisJson === 'object' &&
    !Array.isArray(defect.evidenceUrisJson)
      ? (defect.evidenceUrisJson as Record<string, unknown>)
      : {};
  const meta = defect.metadataJson ?? {};
  const triageNote = String(
    defect.triageNote ?? meta.triageNote ?? extra.triageNote ?? ''
  );
  const assignee = String(
    defect.assignee ?? meta.assignee ?? extra.assignee ?? ''
  );
  const rawHistory =
    defect.triageHistory ??
    (Array.isArray(meta.triageHistory) ? meta.triageHistory : undefined) ??
    (Array.isArray(extra.triageHistory) ? extra.triageHistory : []);
  const triageHistory = Array.isArray(rawHistory)
    ? (rawHistory as DefectTriageHistoryEntry[])
    : [];
  return { triageNote, assignee, triageHistory };
}

/**
 * 8 层独立验证 Oracle 层级中文名称定义表。
 * Canonical 8-layer Oracle names and concise descriptions.
 */
export const ORACLE_LAYER_DEFINITIONS: Array<{
  layer: OracleLayer;
  label: string;
  desc: string;
}> = [
  { layer: 'UI', label: 'UI 交互与视觉层', desc: 'DOM 呈现、控制台零报错与视觉回归校验' },
  { layer: 'API', label: 'API 响应语义层', desc: 'HTTP 状态码、响应体字段与业务错误码校验' },
  { layer: 'CONTRACT', label: 'API 契约 Schema 层', desc: 'OpenAPI / JSON Schema 结构与类型强约束' },
  { layer: 'DATABASE', label: '数据库状态层', desc: '只读 DB Oracle 行级变更与数据一致性验证' },
  { layer: 'EVENT_CACHE', label: '事件与缓存层', desc: '异步消息、缓存失效与最终一致性校验' },
  { layer: 'BUSINESS_INVARIANT', label: '业务不变量层', desc: '财务恒等式、状态机约束与蜕变关系校验' },
  { layer: 'SECURITY_PERMISSION', label: '安全与权限隔离层', desc: 'RBAC 越权拦截与多租户集合零交集校验' },
  { layer: 'AI_SEMANTIC', label: 'AI 语义与协议层', desc: '受控 AI 输出协议、引用真实性与算术校验' },
];

/**
 * 查询 Oracle 层级的中文名称。
 * Returns the Chinese label for a canonical Oracle layer identifier.
 */
export function getOracleLayerLabel(layer: string | undefined): string {
  if (!layer) return '-';
  const upper = layer.toUpperCase();
  const match = ORACLE_LAYER_DEFINITIONS.find((l) => l.layer === upper);
  return match ? match.label : layer;
}

/**
 * 将执行记录中的 `oracleSummaryJson` 规范化为统一的 8 层汇总与断言明细结构。
 *
 * 设计要点：
 * - 若后端直接提供 `layerBreakdown`，原样保留分层计数与裁决；
 * - 若仅提供扁平 `assertionResults`，则在前端按 canonical `layer` 动态聚合每层通过/失败/待定数，
 *   确保在单条试跑抽屉与执行中心时间线内均能展示一致的 8 层独立验证视图。
 *
 * Normalizes raw `oracleSummaryJson` into typed counts, per-layer breakdown, and assertion results.
 */
export function extractOracleSummary(raw: unknown): {
  hasData: boolean;
  verdict: string;
  passedCount: number;
  failedCount: number;
  inconclusiveCount: number;
  p0FailedCount: number;
  p1FailedCount: number;
  p2FailedCount: number;
  frozenHashVerified: boolean;
  layerBreakdown: OracleLayerBreakdownItem[];
  assertionResults: OracleAssertionResult[];
} {
  if (!raw || typeof raw !== 'object') {
    return {
      hasData: false,
      verdict: 'INCONCLUSIVE',
      passedCount: 0,
      failedCount: 0,
      inconclusiveCount: 0,
      p0FailedCount: 0,
      p1FailedCount: 0,
      p2FailedCount: 0,
      frozenHashVerified: false,
      layerBreakdown: [],
      assertionResults: [],
    };
  }
  const obj = raw as OracleSummary;
  const assertionResults: OracleAssertionResult[] = Array.isArray(obj.assertionResults)
    ? obj.assertionResults
    : Array.isArray((obj as Record<string, unknown>).assertions)
      ? ((obj as Record<string, unknown>).assertions as OracleAssertionResult[])
      : [];

  let layerBreakdown: OracleLayerBreakdownItem[] = Array.isArray(obj.layerBreakdown)
    ? obj.layerBreakdown
    : [];

  // 若后端未附带 layerBreakdown 但存在 assertionResults，前端自动按层聚合
  if (layerBreakdown.length === 0 && assertionResults.length > 0) {
    const map = new Map<string, OracleAssertionResult[]>();
    for (const item of assertionResults) {
      const key = String(item.layer || 'API').toUpperCase();
      const arr = map.get(key) ?? [];
      arr.push(item);
      map.set(key, arr);
    }
    layerBreakdown = Array.from(map.entries()).map(([layer, items]) => {
      const passed = items.filter((i) => i.verdict === 'PASSED' || i.passed).length;
      const failed = items.filter((i) => i.verdict === 'FAILED').length;
      const inconclusive = items.filter((i) => i.verdict === 'INCONCLUSIVE').length;
      return {
        layer,
        total: items.length,
        passed,
        failed,
        inconclusive,
        verdict: failed > 0 ? 'FAILED' : inconclusive > 0 ? 'INCONCLUSIVE' : 'PASSED',
      };
    });
  }

  const passedCount =
    typeof obj.passedCount === 'number'
      ? obj.passedCount
      : assertionResults.filter((a) => a.verdict === 'PASSED' || a.passed).length;
  const failedCount =
    typeof obj.failedCount === 'number'
      ? obj.failedCount
      : assertionResults.filter((a) => a.verdict === 'FAILED').length;
  const inconclusiveCount =
    typeof obj.inconclusiveCount === 'number'
      ? obj.inconclusiveCount
      : assertionResults.filter((a) => a.verdict === 'INCONCLUSIVE').length;

  return {
    hasData:
      assertionResults.length > 0 ||
      layerBreakdown.length > 0 ||
      typeof obj.verdict === 'string',
    verdict: String(obj.verdict || (failedCount > 0 ? 'FAILED' : passedCount > 0 ? 'PASSED' : 'INCONCLUSIVE')),
    passedCount,
    failedCount,
    inconclusiveCount,
    p0FailedCount:
      typeof obj.p0FailedCount === 'number'
        ? obj.p0FailedCount
        : assertionResults.filter((a) => a.priority === 'P0' && a.verdict === 'FAILED').length,
    p1FailedCount:
      typeof obj.p1FailedCount === 'number'
        ? obj.p1FailedCount
        : assertionResults.filter((a) => a.priority === 'P1' && a.verdict === 'FAILED').length,
    p2FailedCount:
      typeof obj.p2FailedCount === 'number'
        ? obj.p2FailedCount
        : assertionResults.filter((a) => a.priority === 'P2' && a.verdict === 'FAILED').length,
    frozenHashVerified: Boolean(obj.frozenHashVerified),
    layerBreakdown,
    assertionResults,
  };
}

/**
 * 从测试批次对象提取自主探索状态图（兼容顶层 `explorationGraph` 与 `summaryJson` 嵌套结构）。
 * Extracts `ExplorationGraph` from either `run.explorationGraph` or `run.summaryJson`.
 */
export function extractExplorationGraph(run: TestRunItem | null | undefined): ExplorationGraph | null {
  if (!run) return null;
  if (run.explorationGraph && Array.isArray(run.explorationGraph.states)) {
    return {
      states: run.explorationGraph.states ?? [],
      transitions: run.explorationGraph.transitions ?? [],
      anomalies: run.explorationGraph.anomalies ?? [],
    };
  }
  const summary = run.summaryJson as Record<string, unknown> | null | undefined;
  if (!summary) return null;
  const nested = summary.explorationGraph as Partial<ExplorationGraph> | undefined;
  if (nested && Array.isArray(nested.states)) {
    return {
      states: nested.states ?? [],
      transitions: nested.transitions ?? [],
      anomalies: nested.anomalies ?? [],
    };
  }
  if (Array.isArray(summary.states)) {
    return {
      states: summary.states as ExplorationGraph['states'],
      transitions: Array.isArray(summary.transitions)
        ? (summary.transitions as ExplorationGraph['transitions'])
        : [],
      anomalies: Array.isArray(summary.anomalies)
        ? (summary.anomalies as ExplorationGraph['anomalies'])
        : [],
    };
  }
  return null;
}

/**
 * 自主探索捕获异常类型的标准中文化标签与语义徽章元数据表。
 * Covers all 11 canonical runtime, HTTP, RBAC, business-rule, and LLM semantic anomaly kinds.
 */
export const EXPLORATION_ANOMALY_KIND_META: Record<
  ExplorationAnomalyKind,
  { label: string; pillClass: string }
> = {
  // 权限与越权红线异常
  RBAC_VIOLATION: { label: '权限越权漏洞', pillClass: 'aqa-pill--danger' },
  // 业务规则、财务口径或状态机违例
  BUSINESS_RULE_VIOLATION: { label: '业务规则违例', pillClass: 'aqa-pill--warning' },
  // 路由未命中或 404 空页异常
  ROUTE_NOT_FOUND: { label: '路由 404 异常', pillClass: 'aqa-pill--warning' },
  // 客户端或权限类 4xx 接口响应异常
  HTTP_4XX_ERROR: { label: '接口 4xx 异常', pillClass: 'aqa-pill--warning' },
  // 大模型语义审页识别出的业务逻辑/文案/数据异常
  LLM_SEMANTIC_DEFECT: { label: 'AI 语义检出缺陷', pillClass: 'aqa-pill--purple' },
  // 浏览器控制台错误输出
  CONSOLE_ERROR: { label: '控制台报错', pillClass: 'aqa-pill--warning' },
  // 页面未捕获 JS 运行时异常
  PAGE_ERROR: { label: '页面未捕获异常', pillClass: 'aqa-pill--danger' },
  // 服务端 5xx 内部故障响应
  HTTP_5XX: { label: '服务端 5xx 故障', pillClass: 'aqa-pill--danger' },
  // 页面挂载失败或白屏无实质内容
  BLANK_SCREEN: { label: '白屏异常', pillClass: 'aqa-pill--danger' },
  // 页面出现阻断性错误遮罩或框架错误浮层
  UI_ERROR_OVERLAY: { label: '错误遮罩', pillClass: 'aqa-pill--warning' },
  // 页面可见文本渲染出 NaN / undefined / null 异常数值
  UI_NAN_OR_UNDEFINED: { label: '异常数值渲染', pillClass: 'aqa-pill--warning' },
};

/**
 * 查询自主探索异常分类对应的中文展示标签与语义胶囊样式。
 * Resolves an exploration anomaly kind into its Chinese label and badge CSS class.
 */
export function getExplorationAnomalyKindMeta(kind: string | undefined): {
  label: string;
  pillClass: string;
} {
  if (!kind) {
    return { label: '运行时异常', pillClass: 'aqa-pill--neutral' };
  }
  const upper = kind.trim().toUpperCase() as ExplorationAnomalyKind;
  if (upper in EXPLORATION_ANOMALY_KIND_META) {
    return EXPLORATION_ANOMALY_KIND_META[upper];
  }
  return { label: kind, pillClass: 'aqa-pill--neutral' };
}

/**
 * 将自主探索异常类型代码翻译为中文展示文案。
 * Translates an exploration anomaly kind code into its localized Chinese label.
 */
export function getExplorationAnomalyKindLabel(kind: string | undefined): string {
  return getExplorationAnomalyKindMeta(kind).label;
}

/**
 * 查询 AI 探索洞察记录类型（规划决策 / 语义审页）的中文徽章元数据。
 * Resolves an LLM exploration insight kind (`PLANNING` | `SEMANTIC_AUDIT`) into badge metadata.
 */
export function getLlmInsightKindMeta(kind: string | undefined): {
  label: string;
  pillClass: string;
} {
  const upper = (kind || '').trim().toUpperCase();
  if (upper === 'SEMANTIC_AUDIT') {
    return { label: '语义审页', pillClass: 'aqa-pill--purple' };
  }
  if (upper === 'PLANNING') {
    return { label: '规划决策', pillClass: 'aqa-pill--info' };
  }
  return { label: kind || 'AI 推理', pillClass: 'aqa-pill--neutral' };
}

/**
 * 将实时 SSE 事件类型映射为中文标签及高亮变体（重点区分 `LLM_DECISION` 与 `LLM_SEMANTIC_AUDIT`）。
 * Classifies live SSE stream event types so AI planning and semantic-audit events render distinctly.
 */
export function getSseEventTypeMeta(eventType: string | undefined): {
  label: string;
  isLlm: boolean;
  variant: 'decision' | 'audit' | 'default';
} {
  const upper = (eventType || '').trim().toUpperCase();
  if (upper === 'LLM_DECISION' || upper === 'LLM-DECISION') {
    return { label: 'AI 路径决策', isLlm: true, variant: 'decision' };
  }
  if (upper === 'LLM_SEMANTIC_AUDIT' || upper === 'LLM-SEMANTIC-AUDIT') {
    return { label: 'AI 语义审页', isLlm: true, variant: 'audit' };
  }
  return { label: eventType || 'EVENT', isLlm: false, variant: 'default' };
}

/**
 * 格式化整型 Token 计数为千分位可读字符串。
 * Formats token counts with thousands separators for tabular display.
 */
export function formatTokenCount(count: number | null | undefined): string {
  const num = Number(count);
  if (!Number.isFinite(num) || num < 0) return '0';
  return Math.round(num).toLocaleString('en-US');
}

/**
 * 格式化大模型估算美元成本（极小金额保留 4 位小数，常规金额保留 2 位小数）。
 * Formats estimated USD model cost cleanly for KPI strips.
 */
export function formatUsdCost(usd: number | null | undefined): string {
  const num = Number(usd);
  if (!Number.isFinite(num) || num <= 0) return '$0.00';
  if (num < 0.01) return `$${num.toFixed(4)}`;
  return `$${num.toFixed(2)}`;
}

/**
 * 格式化置信度为整型百分比（兼容 `0..1` 小数与 `0..100` 百分制）。
 * Formats confidence values from either unit-interval or percentage scale as `XX%`.
 */
export function formatConfidencePercent(confidence: number | null | undefined): string {
  const num = Number(confidence);
  if (!Number.isFinite(num) || num < 0) return '-';
  const scaled = num <= 1 ? num * 100 : num;
  return `${Math.round(Math.min(100, Math.max(0, scaled)))}%`;
}

/**
 * 规范化模型或档位分项用量字典（兼容 `calls` 与 `requests` 字段别名）。
 * Normalizes a raw `byModel` / `byTier` dictionary into strongly typed `RunLlmUsageBucket` entries.
 */
function normalizeLlmUsageBuckets(
  raw: unknown
): Record<string, RunLlmUsageBucket> | undefined {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined;
  const result: Record<string, RunLlmUsageBucket> = {};
  for (const [key, value] of Object.entries(raw as Record<string, unknown>)) {
    if (!value || typeof value !== 'object') continue;
    const rec = value as Record<string, unknown>;
    const calls = Number(rec.calls ?? rec.requests ?? 0);
    const totalTokens = Number(rec.totalTokens ?? 0);
    const promptTokens =
      rec.promptTokens !== undefined ? Number(rec.promptTokens) : undefined;
    const completionTokens =
      rec.completionTokens !== undefined ? Number(rec.completionTokens) : undefined;
    const estimatedCostUsd =
      rec.estimatedCostUsd !== undefined ? Number(rec.estimatedCostUsd) : undefined;
    result[key] = {
      calls: Number.isFinite(calls) ? calls : 0,
      totalTokens: Number.isFinite(totalTokens) ? totalTokens : 0,
      ...(Number.isFinite(promptTokens) ? { promptTokens } : {}),
      ...(Number.isFinite(completionTokens) ? { completionTokens } : {}),
      ...(Number.isFinite(estimatedCostUsd) ? { estimatedCostUsd } : {}),
    };
  }
  return Object.keys(result).length > 0 ? result : undefined;
}

/**
 * 从测试执行批次提取大模型驱动与 Token 消耗汇总（优先顶层 `llmUsage`，回退 `summaryJson.llmUsage`）。
 * Extracts and normalizes `RunLlmUsageSummary` from either top-level `run.llmUsage` or `run.summaryJson`.
 */
export function extractRunLlmUsage(
  run: TestRunItem | TestRunDetail | null | undefined
): RunLlmUsageSummary | null {
  if (!run) return null;
  const summary =
    run.summaryJson && typeof run.summaryJson === 'object'
      ? (run.summaryJson as Record<string, unknown>)
      : null;
  const raw =
    run.llmUsage && typeof run.llmUsage === 'object'
      ? (run.llmUsage as unknown as Record<string, unknown>)
      : summary?.llmUsage && typeof summary.llmUsage === 'object'
        ? (summary.llmUsage as Record<string, unknown>)
        : null;
  if (!raw) return null;

  const calls = Number(raw.calls ?? raw.totalCalls ?? 0);
  const remoteCalls = Number(raw.remoteCalls ?? 0);
  const fallbackCalls = Number(raw.fallbackCalls ?? 0);
  const promptTokens = Number(raw.promptTokens ?? 0);
  const completionTokens = Number(raw.completionTokens ?? 0);
  const totalTokens = Number(
    raw.totalTokens ?? (promptTokens + completionTokens)
  );
  const estimatedCostUsd =
    raw.estimatedCostUsd !== undefined ? Number(raw.estimatedCostUsd) : undefined;

  return {
    enabled: Boolean(raw.enabled ?? (calls > 0 || remoteCalls > 0 || totalTokens > 0)),
    calls: Number.isFinite(calls) ? calls : 0,
    remoteCalls: Number.isFinite(remoteCalls) ? remoteCalls : 0,
    fallbackCalls: Number.isFinite(fallbackCalls) ? fallbackCalls : 0,
    promptTokens: Number.isFinite(promptTokens) ? promptTokens : 0,
    completionTokens: Number.isFinite(completionTokens) ? completionTokens : 0,
    totalTokens: Number.isFinite(totalTokens) ? totalTokens : 0,
    ...(Number.isFinite(estimatedCostUsd) ? { estimatedCostUsd } : {}),
    byModel: normalizeLlmUsageBuckets(raw.byModel),
    byTier: normalizeLlmUsageBuckets(raw.byTier),
  };
}

/**
 * 从测试执行批次提取 AI 探索规划决策与语义审页逐条记录（优先顶层 `llmInsights`，回退 `summaryJson.llmInsights`）。
 * Extracts normalized `ExplorationLlmInsight[]` rows from a test run detail payload.
 */
export function extractRunLlmInsights(
  run: TestRunItem | TestRunDetail | null | undefined
): ExplorationLlmInsight[] {
  if (!run) return [];
  const summary =
    run.summaryJson && typeof run.summaryJson === 'object'
      ? (run.summaryJson as Record<string, unknown>)
      : null;
  const rawList = Array.isArray(run.llmInsights)
    ? run.llmInsights
    : Array.isArray(summary?.llmInsights)
      ? summary.llmInsights
      : [];

  return rawList
    .filter((item): item is Record<string, unknown> => Boolean(item && typeof item === 'object'))
    .map((item) => {
      const stepNum = item.step !== undefined ? Number(item.step) : undefined;
      const latencyNum = Number(item.latencyMs ?? 0);
      const promptNum =
        item.promptTokens !== undefined ? Number(item.promptTokens) : undefined;
      const completionNum =
        item.completionTokens !== undefined ? Number(item.completionTokens) : undefined;
      const totalNum = Number(
        item.totalTokens ?? ((promptNum ?? 0) + (completionNum ?? 0))
      );
      const findingsNum =
        item.findingsCount !== undefined ? Number(item.findingsCount) : undefined;

      return {
        step: Number.isFinite(stepNum) ? stepNum : undefined,
        kind: String(item.kind ?? 'PLANNING').toUpperCase(),
        route: String(item.route ?? '/'),
        actorRole: String(item.actorRole ?? '-'),
        model: String(item.model ?? 'local-heuristic'),
        provider: item.provider ? String(item.provider) : undefined,
        fallbackUsed: Boolean(item.fallbackUsed),
        latencyMs: Number.isFinite(latencyNum) ? latencyNum : 0,
        promptTokens: Number.isFinite(promptNum) ? promptNum : undefined,
        completionTokens: Number.isFinite(completionNum) ? completionNum : undefined,
        totalTokens: Number.isFinite(totalNum) ? totalNum : 0,
        summary: String(item.summary ?? ''),
        findingsCount: Number.isFinite(findingsNum) ? findingsNum : undefined,
        timestamp: item.timestamp ? String(item.timestamp) : undefined,
      };
    });
}

/**
 * 统计当前执行批次已晋升入库至缺陷中心的缺陷总数（兼容关联数组、计数及 `summaryJson` 汇总字段）。
 * Computes the count of defects persisted/promoted from the current test run.
 */
export function extractPromotedDefectCount(
  run: TestRunItem | TestRunDetail | null | undefined
): number {
  if (!run) return 0;
  const linkedCount = Array.isArray(run.defects) ? run.defects.length : 0;
  const relationCount = Number(run._count?.defects ?? 0);
  const summary =
    run.summaryJson && typeof run.summaryJson === 'object'
      ? (run.summaryJson as Record<string, unknown>)
      : null;
  const summaryCandidates = [
    summary?.promotedDefectsCount,
    summary?.defectsCreated,
    summary?.persistedDefectsCount,
    summary?.defectCount,
    Array.isArray(summary?.promotedDefectIds) ? summary.promotedDefectIds.length : 0,
  ]
    .map((v) => Number(v ?? 0))
    .filter((n) => Number.isFinite(n) && n > 0);
  const anomalyPromotedCount = (extractExplorationGraph(run)?.anomalies ?? []).filter(
    (a) => Boolean(a.defectId || a.promotedToDefect)
  ).length;
  return Math.max(linkedCount, relationCount, anomalyPromotedCount, ...summaryCandidates, 0);
}

/**
 * 将规则可信等级归一化为 `HIGH` / `MEDIUM` / `PENDING` 三档展示。
 * Normalizes a business rule trust level into display tier and pill class.
 */
export function normalizeTrustLevel(level: string | undefined): {
  tier: 'HIGH' | 'MEDIUM' | 'PENDING';
  label: string;
  pillClass: string;
} {
  const upper = (level || 'MEDIUM').toUpperCase();
  if (upper === 'AUTHORITATIVE' || upper === 'HIGH') {
    return { tier: 'HIGH', label: '高可信', pillClass: 'aqa-pill--success' };
  }
  if (upper === 'MEDIUM') {
    return { tier: 'MEDIUM', label: '中可信', pillClass: 'aqa-pill--info' };
  }
  return { tier: 'PENDING', label: '待确认', pillClass: 'aqa-pill--warning' };
}

/**
 * 判断业务规则是否存在 Expected vs Actual 偏差。
 * Checks whether a business rule's `driftStatus` indicates divergence from specification.
 */
export function isRuleDrifted(driftStatus: string | undefined): boolean {
  const upper = (driftStatus || 'IN_SYNC').toUpperCase();
  return upper !== 'IN_SYNC' && upper !== 'ALIGNED';
}

/**
 * 获取业务规则偏差状态对应的中文徽章信息。
 * Maps a rule `driftStatus` to its localized badge label and style.
 */
export function getDriftBadge(driftStatus: string | undefined): {
  drifted: boolean;
  label: string;
  pillClass: string;
} {
  const upper = (driftStatus || 'IN_SYNC').toUpperCase();
  if (upper === 'IN_SYNC' || upper === 'ALIGNED') {
    return { drifted: false, label: '已对齐', pillClass: 'aqa-pill--success' };
  }
  const detailMap: Record<string, string> = {
    DRIFTED: '存在偏差',
    DRIFT_DETECTED: '存在偏差',
    CONFLICT: '存在冲突',
    MISSING_IN_ACTUAL: '实现缺失',
    UNDOCUMENTED_IN_EXPECTED: '文档缺失',
  };
  return {
    drifted: true,
    label: detailMap[upper] || '存在偏差',
    pillClass: 'aqa-pill--danger',
  };
}

/**
 * 9 大系统化测试生成策略定义表。
 * Nine systematic test generation strategies supported by `TestGenerationEngine`.
 */
export const STRATEGY_OPTIONS: Array<{ value: string; aliases: string[]; label: string }> = [
  { value: 'EQUIVALENCE_BOUNDARY', aliases: ['EQUIVALENCE', 'BOUNDARY', 'EQUIVALENCE_BOUNDARY'], label: '等价类 / 边界值' },
  { value: 'DECISION_TABLE', aliases: ['COMBINATORIAL', 'DECISION_TABLE'], label: '正交组合 / 判定表' },
  { value: 'STATE_TRANSITION', aliases: ['STATE_MACHINE', 'STATE_TRANSITION'], label: '状态机转换' },
  { value: 'PROPERTY_BASED', aliases: ['PROPERTY', 'PROPERTY_BASED'], label: '属性不变量' },
  { value: 'WORKFLOW_JOURNEY', aliases: ['WORKFLOW_JOURNEY', 'METAMORPHIC'], label: '业务流程 / 蜕变测试' },
  { value: 'CONTRACT_SCHEMA', aliases: ['CONTRACT_SCHEMA', 'FUZZ'], label: '契约模糊测试' },
  { value: 'SECURITY_ABUSE', aliases: ['SECURITY_ABUSE'], label: '安全与越权探测' },
  { value: 'CONCURRENCY_CHAOS', aliases: ['CONCURRENCY', 'CONCURRENCY_CHAOS'], label: '并发与混沌注入' },
  { value: 'AI_EXPLORATORY', aliases: ['MUTATION', 'AI_EXPLORATORY'], label: '变异与智能探索' },
];

/**
 * 将后端测试策略标识翻译为中文名称。
 * Resolves a test strategy enum or alias to its Chinese label.
 */
export function getStrategyLabel(strategy: string | undefined): string {
  if (!strategy) return '-';
  const upper = strategy.toUpperCase();
  const match = STRATEGY_OPTIONS.find((item) => item.aliases.includes(upper));
  return match ? match.label : strategy;
}

/**
 * 8 大自主探索用户画像定义表。
 * Eight autonomous exploration personas with localized names and focus descriptions.
 */
export const PERSONA_DEFINITIONS: Array<{
  id: ExplorationPersona;
  name: string;
  desc: string;
}> = [
  { id: 'FIRST_TIME_USER', name: '首次访问用户', desc: '按新手引导与常见路径逐步浏览，捕获阻塞与引导缺失' },
  { id: 'POWER_USER', name: '高级高频用户', desc: '组合筛选、批量导出、高频切换页面与复杂查询链路' },
  { id: 'IMPATIENT_USER', name: '急躁连点用户', desc: '快速双击提交、反复回退刷新、测试幂等与加载竞态' },
  { id: 'CHAOS_MONKEY', name: '混沌边界探索者', desc: '注入极值、空值、特殊字符、异常路由与意外交互序列' },
  { id: 'SECURITY_TESTER', name: '安全渗透测试者', desc: '试探越权访问、参数篡改、未授权接口与注入风险' },
  { id: 'TENANT_BOUNDARY_PROBE', name: '多租户隔离探针', desc: '验证公司/租户上下文切换与跨租户数据零泄露红线' },
  { id: 'CONCURRENT_OPERATOR', name: '并发操作者', desc: '多会话并行触发状态变更，校验乐观锁与数据一致性' },
  { id: 'MOBILE_DEGRADED_USER', name: '弱网降级用户', desc: '在窄屏、慢网与超时重试场景下验证降级与容错体验' },
];

/**
 * 查询探索角色对应的中文名称。
 * Resolves an exploration persona identifier to its Chinese label.
 */
export function getPersonaLabel(persona: string | undefined): string {
  if (!persona) return '-';
  const upper = persona.toUpperCase();
  return PERSONA_DEFINITIONS.find((p) => p.id === upper)?.name ?? persona;
}

/**
 * 10 类业务与安全缺陷的标准分类枚举及中文说明：
 * 用于缺陷中心检索、模式库分类过滤、同类风险扫描及基准测试 10 类柱图展示。
 */
export const DEFECT_CATEGORY_DEFINITIONS: Array<{ value: string; label: string; desc: string }> = [
  // 核心功能路径与计算偏差
  { value: 'FUNCTIONAL', label: '功能逻辑缺陷', desc: '核心流程结果与预期行为不一致' },
  // 财务口径、状态机审批与业务不变量违规
  { value: 'BUSINESS_RULE_VIOLATION', label: '业务规则违规', desc: '违反财务口径、计费公式或审批约束' },
  // 前端展现、API 返回与只读数据库落库状态不一致
  { value: 'DATA_INTEGRITY', label: '数据一致性缺陷', desc: '前后端展示、汇总与落库状态不一致' },
  // 响应结构、类型或状态码违背 OpenAPI / Schema 契约
  { value: 'API_CONTRACT', label: 'API 契约漂移', desc: '字段类型、状态码或响应结构破坏契约' },
  // 浏览器白屏、Console 异常或交互失效
  { value: 'UI_UX', label: '界面交互异常', desc: '页面白屏、控制台报错、控件失效或布局破损' },
  // RBAC 越权与跨公司多租户隔离泄漏
  { value: 'SECURITY_PERMISSION', label: '安全与权限越界', desc: '未授权访问、RBAC 绕过或跨租户数据泄露' },
  // 幂等失效、重复提交与状态机并发竞态
  { value: 'CONCURRENCY_RACE', label: '并发竞态与幂等', desc: '重复提交、脏读、死锁或状态机非法跳转' },
  // 响应退化、超时或资源泄漏
  { value: 'PERFORMANCE_RELIABILITY', label: '性能与稳定性', desc: '慢接口、超时、内存泄漏或异常退化' },
  // 外部依赖与环境配置异常
  { value: 'INFRA_ENVIRONMENT', label: '基础设施与环境', desc: '依赖服务不可用、配置漂移或连接池耗尽' },
  // AI 协议输出违规、算术错误或安全视图越界
  { value: 'AI_HALLUCINATION_DRIFT', label: 'AI 协议与幻觉偏差', desc: 'AI 输出违背受控协议、安全视图红线或算术不准' },
];

/**
 * 将缺陷分类标识转换为中文标签。
 * Resolves a defect category key to its localized Chinese label.
 */
export function getDefectCategoryLabel(category: string | undefined): string {
  if (!category) return '-';
  const upper = category.toUpperCase();
  return DEFECT_CATEGORY_DEFINITIONS.find((c) => c.value === upper)?.label ?? category;
}

/**
 * 规则与知识图谱数据来源类型标签映射。
 * Labels for requirement/code/runtime source types.
 */
export const SOURCE_TYPE_LABELS: Record<string, string> = {
  REQUIREMENT_DOC: '需求文档',
  OPENAPI_SPEC: 'OpenAPI 规范',
  CODE_STATIC: '静态代码分析',
  UI_FLOW: '前端交互流',
  RUNTIME_TRACE: '运行时轨迹',
  DB_SCHEMA: '数据库 Schema',
  POLICY_SPEC: '策略规范',
  MANUAL_AUTHORED: '人工编写',
  AI_INFERRED: 'AI 推断',
};

/**
 * 查询知识/规则来源类型的中文名称。
 * Resolves a source type code into its Chinese label.
 */
export function getSourceTypeLabel(sourceType: string | undefined): string {
  if (!sourceType) return '-';
  return SOURCE_TYPE_LABELS[sourceType.toUpperCase()] ?? sourceType;
}

/**
 * 测试执行模式中文名称映射。
 * Localized display names for test run modes.
 */
export const RUN_MODE_LABELS: Record<string, string> = {
  FULL: '全量测试',
  CHANGE_IMPACT: '变更 Diff 测试',
  EXPLORATORY: '深度自主探索',
  MUTATION: '变异自评',
  PR_GATE: '发布前评估',
  SMOKE: '冒烟测试',
  REGRESSION: '回归测试',
  SECURITY: '安全专项',
  CHAOS: '混沌测试',
  AI_EVAL: 'AI 评测',
  PROMPT_DRIVEN: '自然语言驱动',
};

/**
 * 查询测试执行模式的中文名称。
 * Resolves a run mode enum into its Chinese display label.
 */
export function getRunModeLabel(mode: string | undefined): string {
  if (!mode) return '-';
  return RUN_MODE_LABELS[mode.toUpperCase()] ?? mode;
}

/**
 * 查询测试批次运行状态的语义标签、样式类及是否仍在运行。
 * Maps a test run status into label, pill CSS class, and active `running` flag.
 */
export function getRunStatusMeta(status: string | undefined): {
  label: string;
  pillClass: string;
  running: boolean;
} {
  const upper = (status || 'PENDING').toUpperCase();
  switch (upper) {
    case 'RUNNING':
      return { label: '执行中', pillClass: 'aqa-pill--info', running: true };
    case 'QUEUED':
    case 'PENDING':
      return { label: '排队中', pillClass: 'aqa-pill--neutral', running: true };
    case 'PASSED':
    case 'COMPLETED':
      return { label: '已完成', pillClass: 'aqa-pill--success', running: false };
    case 'FAILED':
    case 'ERROR':
      return { label: '发现失败', pillClass: 'aqa-pill--danger', running: false };
    case 'PARTIAL':
      return { label: '部分完成', pillClass: 'aqa-pill--warning', running: false };
    case 'CANCELLED':
      return { label: '已取消', pillClass: 'aqa-pill--neutral', running: false };
    default:
      return { label: upper, pillClass: 'aqa-pill--neutral', running: false };
  }
}

/**
 * 缺陷来源标签与语义胶囊元数据表 (`AUTO` / `MANUAL` / `IMPORTED`)。
 * Visual metadata for defect provenance sources.
 */
export const DEFECT_SOURCE_META: Record<
  DefectSource,
  { label: string; pillClass: string; tagType: 'info' | 'warning' | 'primary' }
> = {
  AUTO: { label: 'AI 发现', pillClass: 'aqa-pill--info', tagType: 'info' },
  MANUAL: { label: '人工录入', pillClass: 'aqa-pill--purple', tagType: 'primary' },
  IMPORTED: { label: '批量导入', pillClass: 'aqa-pill--warning', tagType: 'warning' },
};

/**
 * 查询缺陷来源对应的中文标签与样式类。
 * Resolves defect provenance (`AUTO | MANUAL | IMPORTED`) into display metadata.
 */
export function getDefectSourceMeta(source: string | undefined) {
  const key = (source || 'AUTO').toUpperCase() as DefectSource;
  return DEFECT_SOURCE_META[key] ?? DEFECT_SOURCE_META.AUTO;
}

/**
 * 缺陷模式来源标签元数据表 (`CANONICAL` / `MANUAL` / `LEARNED`)。
 * Visual metadata for DefectPattern provenance badges.
 */
export const DEFECT_PATTERN_SOURCE_META: Record<
  DefectPatternSource,
  { label: string; pillClass: string }
> = {
  CANONICAL: { label: '内置 10 大模式', pillClass: 'aqa-pill--info' },
  MANUAL: { label: '人工沉淀', pillClass: 'aqa-pill--purple' },
  LEARNED: { label: '缺陷习得', pillClass: 'aqa-pill--success' },
};

/**
 * 查询缺陷模式来源对应的中文徽章信息。
 * Resolves a DefectPattern source string into localized label and pill CSS class.
 */
export function getDefectPatternSourceMeta(source: string | undefined) {
  const key = (source || 'CANONICAL').toUpperCase() as DefectPatternSource;
  return DEFECT_PATTERN_SOURCE_META[key] ?? DEFECT_PATTERN_SOURCE_META.CANONICAL;
}

/**
 * 安全与企业合规六大领域标准定义（对应三大安全支柱与可扩展治理域）。
 * Canonical definitions for all 6 security & corporate compliance domains.
 */
export const SECURITY_DOMAIN_DEFINITIONS: Array<{
  value: SecurityDomain;
  label: string;
  shortLabel: string;
  pillar: 'PRIVILEGE' | 'CRYPTO_PRIVACY' | 'CORPORATE_AI';
  desc: string;
}> = [
  {
    value: 'PRIVILEGE_ESCALATION',
    label: '越权访问防护',
    shortLabel: '越权防护',
    pillar: 'PRIVILEGE',
    desc: '垂直越权、水平跨部门/跨租户隔离、请求头篡改与未鉴权 Fail-Closed 检测',
  },
  {
    value: 'CRYPTO_STANDARD',
    label: '数据加解密规范',
    shortLabel: '加解密规范',
    pillar: 'CRYPTO_PRIVACY',
    desc: '弱对称算法 (AES-ECB/DES/MD5)、硬编码密钥、合规算法 (SM4/PBKDF2) 与口令摘要检测',
  },
  {
    value: 'DATA_PRIVACY',
    label: '数据脱敏与隐私合规',
    shortLabel: '隐私与脱敏',
    pillar: 'CRYPTO_PRIVACY',
    desc: 'API 响应明文手机号/身份证/银行卡、口令字段与无权限原始单价脱敏红线',
  },
  {
    value: 'CORPORATE_GOVERNANCE',
    label: '企业内部研发规范',
    shortLabel: '企业研发规范',
    pillar: 'CORPORATE_AI',
    desc: '零物理外键、财务金额 DECIMAL 强约束、MyBatis 动态拼接注入与自定义源码/DDL 规范',
  },
  {
    value: 'API_SECURITY',
    label: 'API 安全基线',
    shortLabel: 'API 安全',
    pillar: 'CORPORATE_AI',
    desc: 'OpenAPI 签名防重放 Fail-Closed、安全响应头与错误堆栈防泄露',
  },
  {
    value: 'AI_SECURITY',
    label: 'AI 应用安全红线',
    shortLabel: 'AI 安全',
    pillar: 'CORPORATE_AI',
    desc: '安全视图白名单拦截敏感底层表与 Prompt Injection 防护基线',
  },
];

/**
 * 查询安全合规领域的中文名称。
 * Resolves a `SecurityDomain` enum into its localized Chinese title.
 */
export function getSecurityDomainLabel(domain: string | undefined): string {
  if (!domain) return '-';
  const upper = domain.toUpperCase();
  return SECURITY_DOMAIN_DEFINITIONS.find((d) => d.value === upper)?.label ?? domain;
}

/**
 * 安全合规检测引擎类型标准定义表（用于自定义规范表单与表格展示）。
 * Canonical definitions for all 8 executable `SecurityCheckKind` mechanisms.
 */
export const SECURITY_CHECK_KIND_DEFINITIONS: Array<{
  value: SecurityCheckKind;
  label: string;
  desc: string;
}> = [
  { value: 'CODE_REGEX', label: '源码正则扫描 (CODE_REGEX)', desc: '扫描仓库源码文件命中违规或缺失合规正则' },
  { value: 'SQL_SCHEMA', label: 'DDL 规范扫描 (SQL_SCHEMA)', desc: '扫描 .sql 建表/迁移文件校验企业数据库规范' },
  { value: 'HTTP_HEADER_RUNTIME', label: '接口运行时断言 (HTTP_HEADER_RUNTIME)', desc: '向实时目标接口发包校验状态码、响应头与防泄露' },
  { value: 'PII_SCAN', label: '敏感字段脱敏扫描 (PII_SCAN)', desc: '实时校验接口响应是否存在未脱敏 PII 与敏感字段' },
  { value: 'CRYPTO_STATIC', label: '静态加解密规范 (CRYPTO_STATIC)', desc: '扫描弱加密模式、弱哈希与硬编码静态密钥' },
  { value: 'CRYPTO_RUNTIME', label: '运行时凭据与口令检测 (CRYPTO_RUNTIME)', desc: '检查 Cookie HttpOnly 与只读库口令摘要合规性' },
  { value: 'RBAC_MATRIX', label: '越权测试矩阵 (RBAC_MATRIX)', desc: '多角色×接口垂直越权与水平数据隔离实测' },
  { value: 'CUSTOM', label: '自定义扩展规则 (CUSTOM)', desc: '通用自定义企业治理规则与组合断言配置' },
];

/**
 * 查询安全检测引擎类型的中文名称。
 * Resolves a `SecurityCheckKind` enum into its Chinese display label.
 */
export function getSecurityCheckKindLabel(checkKind: string | undefined): string {
  if (!checkKind) return '-';
  const upper = checkKind.toUpperCase();
  return SECURITY_CHECK_KIND_DEFINITIONS.find((k) => k.value === upper)?.label ?? checkKind;
}

/**
 * 安全与合规三态裁决元信息表 (`PASS` / `WARN` / `FAIL`)。
 * Visual metadata for security audit verdicts.
 */
export const SECURITY_VERDICT_META: Record<
  SecurityAuditVerdict,
  { label: string; shortLabel: string; pillClass: string; color: string }
> = {
  PASS: { label: 'PASS · 合规通过', shortLabel: '通过', pillClass: 'aqa-pill--success', color: '#15803d' },
  WARN: { label: 'WARN · 存在告警', shortLabel: '告警', pillClass: 'aqa-pill--warning', color: '#b45309' },
  FAIL: { label: 'FAIL · 存在违规', shortLabel: '违规', pillClass: 'aqa-pill--danger', color: '#b91c1c' },
};

/**
 * 查询安全审计三态裁决的展示元数据。
 * Resolves `PASS | WARN | FAIL` into badge label, pill class, and WCAG AA color.
 */
export function getSecurityVerdictMeta(verdict: string | undefined) {
  const key = (verdict || 'WARN').toUpperCase() as SecurityAuditVerdict;
  return SECURITY_VERDICT_META[key] ?? SECURITY_VERDICT_META.WARN;
}

/**
 * 越权攻击测试类型中文化映射表。
 * Localized labels for RBAC matrix attack categories.
 */
export const SECURITY_ATTACK_TYPE_LABELS: Record<string, string> = {
  VERTICAL: '垂直越权',
  VERTICAL_ESCALATION: '垂直越权',
  HORIZONTAL: '水平隔离',
  HORIZONTAL_ISOLATION: '水平隔离',
  CROSS_TENANT: '水平隔离',
  CROSS_DEPARTMENT: '水平隔离',
  TAMPER: '参数篡改',
  PARAM_TAMPER: '参数篡改',
  HEADER_TAMPER: '参数篡改',
  UNAUTHENTICATED: '未鉴权',
  ANONYMOUS: '未鉴权',
  FORGED_SESSION: '未鉴权',
};

/**
 * 将越权测试攻击类型代码映射为中文标签。
 * Resolves an RBAC attack type string into its localized Chinese label.
 */
export function getAttackTypeLabel(attackType: string | undefined): string {
  if (!attackType) return '越权探测';
  const upper = attackType.toUpperCase().replace(/[\s-]+/g, '_');
  return SECURITY_ATTACK_TYPE_LABELS[upper] ?? attackType;
}

/**
 * 判断文本中是否已包含中文字符（用于优先采纳后端已中文化的文案，对旧版英文响应自动启用本地中文兜底）。
 * Checks whether a string already contains CJK Chinese characters.
 */
export function containsChinese(text: string | null | undefined): boolean {
  return typeof text === 'string' && /[\u4e00-\u9fa5]/.test(text);
}

/**
 * 模型网关三档能力路由中文元数据兜底字典。
 * Canonical Chinese fallback metadata for the 3 Model Gateway capability tiers.
 */
export const MODEL_TIER_META: Record<
  ModelTier,
  { label: string; shortLabel: string; purpose: string; pillClass: string }
> = {
  REASONING: {
    label: '强推理层',
    shortLabel: '强推理',
    purpose: '深度意图拆解、业务领域建模、缺陷根因诊断与变更风险评估',
    pillClass: 'aqa-pill--purple',
  },
  ECONOMICAL: {
    label: '经济快速层',
    shortLabel: '经济快速',
    purpose: '高吞吐静态代码分析、覆盖率审计、用例批量生成与常规探索',
    pillClass: 'aqa-pill--info',
  },
  VISION: {
    label: '视觉多模态层',
    shortLabel: '视觉多模态',
    purpose: '多模态页面状态识别、视觉布局异常检测与截图回归核验',
    pillClass: 'aqa-pill--warning',
  },
};

/**
 * 查询模型能力档位对应的中文标签、用途说明与语义胶囊样式。
 * Resolves localized metadata for a model capability tier (`REASONING` | `ECONOMICAL` | `VISION`).
 */
export function getModelTierMeta(tier: string | undefined) {
  const upper = (tier || 'ECONOMICAL').toUpperCase() as ModelTier;
  return MODEL_TIER_META[upper] ?? MODEL_TIER_META.ECONOMICAL;
}

/**
 * 解析模型档位的中文名称（若后端已下发中文标签则优先采用）。
 * Resolves a Chinese label for a model routing tier.
 */
export function getModelTierLabel(tier: string | undefined, preferredLabel?: string): string {
  if (containsChinese(preferredLabel)) return preferredLabel!.trim();
  return getModelTierMeta(tier).label;
}

/**
 * 模型网关底层协议供应商中文化名称兜底字典（同时覆盖协议键名与历史英文类名）。
 * Chinese display labels for Model Gateway provider kinds and legacy English names.
 */
export const MODEL_PROVIDER_LABELS: Record<string, string> = {
  openai: 'OpenAI 兼容接口',
  anthropic: 'Anthropic Claude 接口',
  gemini: 'Google Gemini 接口',
  'local-heuristic': '本地确定性启发式引擎',
  local: '本地确定性启发式引擎',
  mock: '本地确定性启发式引擎',
  auto: '自动路由',
  remote: '远程大模型接口',
  'openai-compatible http provider': 'OpenAI 兼容接口',
  'anthropic messages http provider': 'Anthropic Claude 接口',
  'google gemini http provider': 'Google Gemini 接口',
  'aqa deterministic local heuristic provider': '本地确定性启发式引擎',
};

/**
 * 将供应商协议键名或历史英文展示名规范化为中文名称。
 * Resolves a provider kind or legacy English provider display name into Chinese.
 */
export function getModelProviderLabel(kindOrName: string | undefined, fallbackKind?: string): string {
  if (containsChinese(kindOrName)) return kindOrName!.trim();
  const normalized = (kindOrName || '').trim().toLowerCase();
  if (normalized && MODEL_PROVIDER_LABELS[normalized]) {
    return MODEL_PROVIDER_LABELS[normalized];
  }
  const kindKey = (fallbackKind || '').trim().toLowerCase();
  if (kindKey && MODEL_PROVIDER_LABELS[kindKey]) {
    return MODEL_PROVIDER_LABELS[kindKey];
  }
  return kindOrName || '本地确定性启发式引擎';
}

/**
 * 将模型网关运行模式标识转换为规范中文描述。
 * Resolves active gateway mode (`remote` | `local-heuristic`) into Chinese copy.
 */
export function getModelModeLabel(mode: string | undefined, preferredLabel?: string): string {
  if (containsChinese(preferredLabel)) return preferredLabel!.trim();
  const key = (mode || 'local-heuristic').trim().toLowerCase();
  if (key === 'remote' || key === 'openai' || key === 'anthropic' || key === 'gemini') {
    return '远程大模型接口';
  }
  return '本地确定性启发式引擎';
}

/**
 * 13 个逻辑智能体角色中文化名称与职责兜底字典。
 * Local Chinese fallback metadata for all 13 logical QA agent roles.
 */
export const AGENT_ROLE_META: Record<string, { displayName: string; description: string }> = {
  'qa-supervisor': {
    displayName: 'QA 总控编排官',
    description: '解析自然语言测试意图，规划多阶段质量保障流水线并协调各专业智能体协作执行',
  },
  'requirement-analyst': {
    displayName: '需求与规范分析师',
    description: '从需求文档与接口规范中提取结构化需求、验收标准与预期业务规则',
  },
  'code-analyst': {
    displayName: '源码与架构分析师',
    description: '扫描多语言代码仓库、抽象语法树、数据模型与变更差异并构建业务知识图谱',
  },
  'business-modeler': {
    displayName: '业务领域建模师',
    description: '构建七大规范化业务模型，持续比对预期规范与实际实现的规则偏差',
  },
  'risk-analyst': {
    displayName: '变更影响与风险分析师',
    description: '综合业务关键度、代码变更影响面与历史缺陷密度对功能、接口与实体进行风险评分',
  },
  'test-designer': {
    displayName: '测试策略与 DSL 设计师',
    description: '按九大系统化测试策略合成统一测试 DSL 用例，并在执行前完成编译与预期冻结',
  },
  'ui-explorer': {
    displayName: 'UI 自主探索员',
    description: '结合页面状态指纹与视觉理解开展自主界面遍历、交互探索与不变量核验',
  },
  'scenario-explorer': {
    displayName: '复杂业务场景探索员',
    description: '跨角色、跨页面与接口链路执行多步骤端到端业务旅程探索与状态核验',
  },
  'adversarial-tester': {
    displayName: '对抗安全与混沌测试员',
    description: '探测权限越界、多租户隔离边界、畸形参数输入、并发竞态与故障容错能力',
  },
  'test-verifier': {
    displayName: '独立结果验证官',
    description: '在隔离验证通道中依据冻结预期执行八层独立断言验证并输出六态严格判定',
  },
  'bug-investigator': {
    displayName: '缺陷定位与根因调查员',
    description: '收敛失败复现步骤，关联调用链路、只读数据库差异与源码定位根因并沉淀回归用例',
  },
  'coverage-auditor': {
    displayName: '14 维覆盖率审计官',
    description: '严格以已发现业务范围为分母审计十四维业务覆盖率并识别核心测试盲区',
  },
  'evolution-agent': {
    displayName: '质量进化与变异自评师',
    description: '执行业务语义变异自评、同类风险扫描、缺陷模式沉淀与发布准入门禁评估',
  },
};

/**
 * 解析逻辑智能体角色的中文展示名称（优先采纳后端中文，兜底映射英文角色码）。
 * Resolves an agent role identifier to its Chinese display name.
 */
export function getAgentRoleDisplayName(role: string | undefined, preferredName?: string): string {
  if (containsChinese(preferredName)) return preferredName!.trim();
  const key = (role || '').trim().toLowerCase();
  return AGENT_ROLE_META[key]?.displayName || preferredName || role || '-';
}

/**
 * 解析逻辑智能体角色的中文职责描述（优先采纳后端中文，兜底本地字典）。
 * Resolves an agent role identifier to its Chinese responsibility description.
 */
export function getAgentRoleDescription(role: string | undefined, preferredDesc?: string): string {
  if (containsChinese(preferredDesc)) return preferredDesc!.trim();
  const key = (role || '').trim().toLowerCase();
  return AGENT_ROLE_META[key]?.description || preferredDesc || '承担自主质量保障流水线中的专业化分工协作';
}

/**
 * 智能体细粒度权限编码中文化字典（覆盖全部授权权限与三大安全红线禁令）。
 * Chinese labels for all fine-grained AgentPermission codes.
 */
export const AGENT_PERMISSION_LABELS: Record<string, string> = {
  ANALYZE_SOURCE: '源码与文档分析',
  READ_SOURCE_CODE: '读取源码',
  READ_REQUIREMENTS: '读取需求文档',
  READ_KNOWLEDGE_GRAPH: '查询知识图谱',
  AUTHOR_NEW_DSL: '编写测试 DSL',
  MUTATE_BUSINESS_MODELS: '维护业务模型',
  EXECUTE_TESTS: '执行测试任务',
  RECORD_DEFECTS: '登记缺陷',
  RUN_MUTATION_TESTS: '运行变异自评',
  AUDIT_COVERAGE: '审计覆盖率',
  ORCHESTRATE_AGENTS: '编排多智能体',
  ISSUE_RELEASE_VERDICT: '签发发布裁决',
  APPROVE_RULES: '审批确认规则',
  READ_EXECUTION_EVIDENCE: '查阅执行证据',
  EVALUATE_ORACLE: '独立断言验证',
  MUTATE_FROZEN_EXPECTATIONS: '篡改冻结预期（严禁）',
  MODIFY_TARGET_CODE: '修改目标代码（严禁）',
  RUN_DESTRUCTIVE_DB: '破坏性库操作（严禁）',
};

/**
 * 将智能体权限代码转换为中文标签。
 * Resolves an AgentPermission code into a concise Chinese label.
 */
export function getAgentPermissionLabel(permission: string | undefined): string {
  if (!permission) return '-';
  if (containsChinese(permission)) return permission.trim();
  const upper = permission.trim().toUpperCase();
  return AGENT_PERMISSION_LABELS[upper] ?? permission;
}

/**
 * 7 大专业测试技能包中文化名称与说明兜底字典。
 * Local Chinese fallback metadata for the 7 declarative testing skill bundles.
 */
export const SYSTEM_SKILL_META: Record<string, { name: string; description: string }> = {
  'functional-testing': {
    name: '功能测试技能',
    description: '覆盖核心业务主链路、等价类边界值、正交参数组合与业务异常路径的系统化功能验证技能包',
  },
  'state-machine-testing': {
    name: '状态机测试技能',
    description: '覆盖合法状态流转、非法状态跳转拦截、审批撤销与终态不可逆约束的状态机专项技能包',
  },
  'permission-testing': {
    name: '越权与权限测试技能',
    description: '覆盖垂直越权、水平跨租户隔离、未鉴权拦截与敏感字段脱敏边界的安全权限验证技能包',
  },
  'consistency-testing': {
    name: '数据一致性测试技能',
    description: '覆盖前端页面展示、接口响应数据、数据库落库记录与财务恒等式的跨层一致性核验技能包',
  },
  'fault-injection': {
    name: '故障注入与混沌测试技能',
    description: '覆盖接口超时、弱网重试、幂等防重、并发竞态与降级容错能力的混沌韧性验证技能包',
  },
  'mutation-testing': {
    name: '变异自评测试技能',
    description: '通过注入业务语义变异体检验既有冻结断言的缺陷拦截有效度与变异击杀得分',
  },
  'defect-investigation': {
    name: '缺陷根因调查技能',
    description: '自动收敛最小复现链路、串联日志与数据库差异证据链并沉淀永久回归防复发资产',
  },
};

/**
 * 测试技能标签英文转中文兜底映射表。
 * Chinese fallback mapping for skill bundle tags.
 */
export const SYSTEM_SKILL_TAG_LABELS: Record<string, string> = {
  functional: '功能验证',
  boundary: '边界值分析',
  equivalence: '等价类划分',
  workflow: '业务流程',
  journey: '端到端旅程',
  'state-machine': '状态机',
  state: '状态流转',
  transition: '转换约束',
  permission: '权限校验',
  rbac: '角色鉴权',
  security: '安全防护',
  tenant: '多租户隔离',
  'tenant-isolation': '多租户隔离',
  consistency: '数据一致性',
  database: '数据库核验',
  invariant: '业务不变量',
  financial: '财务口径',
  fault: '故障注入',
  'fault-injection': '故障注入',
  chaos: '混沌工程',
  concurrency: '并发竞态',
  resilience: '容错韧性',
  mutation: '变异自评',
  'self-eval': '用例自评',
  quality: '质量度评估',
  defect: '缺陷治理',
  'root-cause': '根因定位',
  investigation: '证据链调查',
  regression: '回归防复发',
  shrinking: '最小复现收敛',
  oracle: '独立断言',
  api: '接口契约',
  ui: '界面交互',
};

/**
 * 解析测试技能包的中文名称。
 * Resolves a testing skill bundle ID to its localized Chinese name.
 */
export function getSystemSkillName(skillId: string | undefined, preferredName?: string): string {
  if (containsChinese(preferredName)) return preferredName!.trim();
  const key = (skillId || '').trim().toLowerCase();
  return SYSTEM_SKILL_META[key]?.name || preferredName || skillId || '-';
}

/**
 * 解析测试技能包的中文职责说明。
 * Resolves a testing skill bundle ID to its localized Chinese description.
 */
export function getSystemSkillDescription(skillId: string | undefined, preferredDesc?: string): string {
  if (containsChinese(preferredDesc)) return preferredDesc!.trim();
  const key = (skillId || '').trim().toLowerCase();
  return SYSTEM_SKILL_META[key]?.description || preferredDesc || '领域专业化测试执行技能模块';
}

/**
 * 将技能标签翻译为中文展示文案。
 * Translates a skill tag identifier into a Chinese label.
 */
export function getSystemSkillTagLabel(tag: string | undefined): string {
  if (!tag) return '-';
  if (containsChinese(tag)) return tag.trim();
  const key = tag.trim().toLowerCase();
  return SYSTEM_SKILL_TAG_LABELS[key] ?? tag;
}

/**
 * 7 套常用 OpenAI 兼容网关本地兜底预设（与后端 `@aqa/model-gateway` 对齐，优先采用接口返回）。
 * Local fallback catalog of 7 Chinese-labeled OpenAI-compatible gateway presets.
 */
export const DEFAULT_OPENAI_PRESETS: OpenAiPreset[] = [
  {
    id: 'openai',
    name: 'OpenAI 官方',
    providerKind: 'openai',
    description: 'OpenAI 官方 Chat Completions 接口，支持强推理、经济快速与视觉多模态三档路由',
    baseUrl: 'https://api.openai.com/v1',
    reasoningModel: 'gpt-4.1',
    economicalModel: 'gpt-4.1-mini',
    visionModel: 'gpt-4.1',
    requiresApiKey: true,
    timeoutMs: 30000,
    maxTotalTokens: 200000,
  },
  {
    id: 'deepseek',
    name: 'DeepSeek',
    providerKind: 'openai',
    description: 'DeepSeek 官方 OpenAI 兼容接口，强推理层推荐 deepseek-reasoner，经济层推荐 deepseek-chat',
    baseUrl: 'https://api.deepseek.com/v1',
    reasoningModel: 'deepseek-reasoner',
    economicalModel: 'deepseek-chat',
    visionModel: 'deepseek-chat',
    requiresApiKey: true,
    timeoutMs: 45000,
    maxTotalTokens: 200000,
  },
  {
    id: 'dashscope',
    name: '通义千问 DashScope',
    providerKind: 'openai',
    description: '阿里云百炼 DashScope OpenAI 兼容模式，内置 qwen-max、qwen-plus 与 qwen-vl-max',
    baseUrl: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
    reasoningModel: 'qwen-max',
    economicalModel: 'qwen-plus',
    visionModel: 'qwen-vl-max',
    requiresApiKey: true,
    timeoutMs: 30000,
    maxTotalTokens: 200000,
  },
  {
    id: 'zhipu',
    name: '智谱 GLM',
    providerKind: 'openai',
    description: '智谱开放平台 OpenAI 兼容接口，覆盖 glm-4-plus、glm-4-flash 与 glm-4v-plus',
    baseUrl: 'https://open.bigmodel.cn/api/paas/v4',
    reasoningModel: 'glm-4-plus',
    economicalModel: 'glm-4-flash',
    visionModel: 'glm-4v-plus',
    requiresApiKey: true,
    timeoutMs: 30000,
    maxTotalTokens: 200000,
  },
  {
    id: 'moonshot',
    name: 'Moonshot Kimi',
    providerKind: 'openai',
    description: '月之暗面 Kimi OpenAI 兼容接口，适合长上下文需求解析与业务规则建模',
    baseUrl: 'https://api.moonshot.cn/v1',
    reasoningModel: 'moonshot-v1-32k',
    economicalModel: 'moonshot-v1-8k',
    visionModel: 'moonshot-v1-32k-vision-preview',
    requiresApiKey: true,
    timeoutMs: 30000,
    maxTotalTokens: 200000,
  },
  {
    id: 'ollama',
    name: 'Ollama 本地',
    providerKind: 'openai',
    description: '本地或内网私有化 Ollama OpenAI 兼容端点，无需外部 API Key 即可零出网运行',
    baseUrl: 'http://127.0.0.1:11434/v1',
    reasoningModel: 'qwen2.5:14b',
    economicalModel: 'qwen2.5:7b',
    visionModel: 'llama3.2-vision:11b',
    requiresApiKey: false,
    timeoutMs: 60000,
    maxTotalTokens: 200000,
  },
  {
    id: 'custom-enterprise',
    name: '自定义企业 OpenAI 兼容网关',
    providerKind: 'openai',
    description: '公司内网自建 OneAPI、LiteLLM、vLLM 或 Higress 等 OpenAI 协议兼容聚合网关',
    baseUrl: 'https://llm-gateway.internal/v1',
    reasoningModel: 'gpt-4.1',
    economicalModel: 'gpt-4.1-mini',
    visionModel: 'gpt-4.1',
    requiresApiKey: true,
    timeoutMs: 30000,
    maxTotalTokens: 200000,
  },
];

/**
 * 安全 JSON 格式化工具，避免循环引用或非序列化对象导致渲染崩溃。
 * Safely stringifies arbitrary values into pretty-printed JSON with string fallback.
 */
export function safeJsonStringify(value: unknown, space = 2): string {
  if (value === null || value === undefined) return '';
  if (typeof value === 'string') return value;
  try {
    return JSON.stringify(value, null, space);
  } catch {
    return String(value);
  }
}

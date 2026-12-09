<script setup lang="ts">
/**
 * @fileoverview 安全与合规中心主视图 (Module 11: Security & Corporate Compliance Center)
 * Dedicated Security & Corporate Compliance Testing Module (`/security-compliance`).
 *
 * 完整承载三大企业级安全与合规支柱及可扩展规范库：
 * 1. 顶部操作台：项目上下文指示、三大安全支柱勾选（越权测试 / 数据加解密与脱敏规范 / 企业内部规范与AI安全）、
 *    一键触发扫描 (`POST /api/v1/projects/:id/security/audit`) 与历史批次切换；
 * 2. Tab 1 — 安全合规总览与发现：4 大合规 KPI、综合合规分仪表盘、6 领域通过率柱图、多维可筛选发现台账与「一键转缺陷」；
 * 3. Tab 2 — 越权测试矩阵：角色 × 接口交互矩阵（垂直越权 / 水平隔离 / 参数篡改 / 未鉴权）及预期 vs 实测状态码比对；
 * 4. Tab 3 — 数据加解密与脱敏规范：正向合规算法徽章（SM4 / PBKDF2 等）、弱加密与硬编码密钥告警、Cookie HttpOnly 与只读库口令摘要核验、运行时 PII 扫描；
 * 5. Tab 4 — 公司内部规范库：14 条内置基线 + 自定义企业规范完整 CRUD、行内启停开关与全检测引擎配置表单。
 */

import { computed, reactive, ref, watch } from 'vue';
import { useRouter } from 'vue-router';
import { ElMessage, ElMessageBox } from 'element-plus';
import {
  CircleCheckFilled,
  CircleCloseFilled,
  DataAnalysis,
  Delete,
  DocumentChecked,
  Edit,
  Key,
  Lock,
  Plus,
  Refresh,
  Right,
  Search,
  Setting,
  VideoPlay,
  WarningFilled,
} from '@element-plus/icons-vue';
import type { EChartsOption } from 'echarts';
import { api } from '@/api/client';
import { useProjectStore } from '@/stores/project';
import EChartBox from '@/components/EChartBox.vue';
import EmptyProjectBanner from '@/components/EmptyProjectBanner.vue';
import type {
  SecurityAuditRunRecord,
  SecurityCheckKind,
  SecurityComplianceRulePayload,
  SecurityComplianceRuleRecord,
  SecurityCookieCheckItem,
  SecurityDbPasswordCheck,
  SecurityDomain,
  SecurityFindingRecord,
  SecuritySeverity,
} from '@/types/domain';
import {
  formatDateTime,
  formatDuration,
  formatScore,
  getRunDurationMs,
  getSecurityCheckKindLabel,
  getSecurityDomainLabel,
  getSecurityVerdictMeta,
  getSeverityMeta,
  safeJsonStringify,
  SECURITY_CHECK_KIND_DEFINITIONS,
  SECURITY_DOMAIN_DEFINITIONS,
} from '@/utils/format';
import {
  buildRuleConfigFromHelper,
  computePillarRate,
  extractCompliantAlgorithms,
  extractCryptoAlertRows,
  extractPiiLeakRows,
  extractRbacMatrixRows,
  formatFindingLocation,
  getSecurityRulePreset,
  normalizeDomainSummaries,
  SECURITY_PILLAR_OPTIONS,
  SECURITY_SEVERITY_OPTIONS,
  type RuleConfigHelperState,
} from '@/utils/security-compliance';

// -----------------------------------------------------------------------------
// 1. Reactive State: Tabs, Audit Runs, Rules, Filters & Custom Rule Dialog
//    (标签页、安全审计批次、规范台账、筛选器与公司内部规范配置弹窗状态)
// -----------------------------------------------------------------------------

/** 路由导航与全局被测项目状态 Store */
const router = useRouter();
const projectStore = useProjectStore();

/** 当前激活的安全工作台标签页 */
const activeTab = ref<'overview' | 'matrix' | 'crypto' | 'rules'>('overview');
/** 整体页面加载态 */
const loading = ref(false);
/** 正在执行安全与合规审计扫描态 */
const runningAudit = ref(false);
/** 切换历史批次详情加载态 */
const loadingRunDetail = ref(false);
/** 顶层接口加载错误消息 */
const loadError = ref<string | null>(null);

/** 顶部三大安全支柱勾选状态（默认全部勾选） */
const selectedPillars = ref<Array<'PRIVILEGE' | 'CRYPTO_PRIVACY' | 'CORPORATE_AI'>>([
  'PRIVILEGE',
  'CRYPTO_PRIVACY',
  'CORPORATE_AI',
]);
/** 致命违规是否同步自动创建缺陷 */
const createDefectsOnCritical = ref(false);

/** 审计运行历史列表、当前选中 ID 与完整批次详情 */
const auditRuns = ref<SecurityAuditRunRecord[]>([]);
const selectedRunId = ref<string>('');
const activeRun = ref<SecurityAuditRunRecord | null>(null);

/** 公司内部规范库列表与行内启停加载映射 */
const rules = ref<SecurityComplianceRuleRecord[]>([]);
const togglingRuleIds = ref<Record<string, boolean>>({});

/** Tab 1 审计发现多维筛选器与「一键转缺陷」状态 */
const findingDomainFilter = ref('ALL');
const findingSeverityFilter = ref('ALL');
const findingStatusFilter = ref('ALL');
const findingKeyword = ref('');
const convertingRuleCodes = ref<Record<string, boolean>>({});
const convertedRuleCodes = ref<Record<string, string>>({});

/** Tab 2 越权矩阵攻击类型、判定与关键词筛选状态 */
const matrixAttackFilter = ref('ALL');
const matrixOutcomeFilter = ref('ALL');
const matrixKeyword = ref('');

/** Tab 4 公司内部规范库领域、检测引擎与关键词筛选状态 */
const ruleDomainFilter = ref('ALL');
const ruleKindFilter = ref('ALL');
const ruleKeyword = ref('');

/** 新增 / 编辑公司内部规范弹窗控制与 JSON 校验状态 */
const ruleDialogOpen = ref(false);
const ruleDialogMode = ref<'create' | 'edit'>('create');
const editingRuleId = ref<string | null>(null);
const savingRule = ref(false);
const configJsonText = ref('{}');
const configJsonError = ref<string | null>(null);

/** 规范基础信息表单模型 */
const ruleForm = reactive({
  code: '',
  name: '',
  domain: 'CORPORATE_GOVERNANCE' as SecurityDomain,
  checkKind: 'CODE_REGEX' as SecurityCheckKind,
  severity: 'HIGH' as SecuritySeverity,
  standardRef: '',
  description: '',
  remediation: '',
  enabled: true,
});

/** 面向研发与 QA 的可视化配置助手字段（点击按钮同步生成 configJsonText） */
const configHelper = reactive<RuleConfigHelperState>({
  regexPattern: '',
  fileExtensions: '.java,.ts,.tsx,.vue,.xml',
  regexMode: 'FORBID_MATCH',
  sqlPattern: 'FOREIGN\\s+KEY',
  httpMethod: 'GET',
  httpEndpoint: '/api/v1/health',
  expectedStatuses: '401,403',
  requiredHeaders: 'X-Content-Type-Options',
  forbiddenBodyPattern: 'SQLException|stackTrace',
  piiFields: 'phone,mobile,idCard,bankCard,passwordHash,dailyRate',
  weakCryptoPatterns: 'AES/ECB|CryptoJS\\.mode\\.ECB|DES|RC4|MD5',
  rbacRoles: 'viewer,employee',
  rbacEndpoints: '/api/v1/admin/users,/api/v1/system/config',
});

// -----------------------------------------------------------------------------
// 2. Computed Derivations: Scores, Pillars, Domain Breakdown & ECharts
//    (综合合规分、三大支柱通过率、6 领域汇总及 ECharts 仪表盘与柱图)
// -----------------------------------------------------------------------------

/** 当前展示审计批次的全部发现条目 */
const activeFindings = computed<SecurityFindingRecord[]>(() => {
  const list = activeRun.value?.findingsJson;
  return Array.isArray(list) ? list : [];
});

/** 归一化后的综合合规分 (0..100 整数) */
const normalizedComplianceScore = computed(() => {
  const raw = Number(activeRun.value?.complianceScore ?? 0);
  if (!Number.isFinite(raw)) return 0;
  return raw > 0 && raw <= 1 ? Math.round(raw * 100) : Math.round(raw);
});

/** 最新批次三态裁决语义元数据 (`PASS / WARN / FAIL`) */
const activeVerdictMeta = computed(() => getSecurityVerdictMeta(activeRun.value?.verdict));

/** 6 大安全与合规领域评分汇总（兼容 summaryJson 与 findingsJson 兜底聚合） */
const normalizedDomainSummaries = computed(() =>
  normalizeDomainSummaries(activeRun.value, activeFindings.value)
);

/** 支柱 1：越权访问防护通过率统计 */
const privilegePillarStats = computed(() =>
  computePillarRate(normalizedDomainSummaries.value, ['PRIVILEGE_ESCALATION'])
);
/** 支柱 2：数据加解密与脱敏规范通过率统计 */
const cryptoPrivacyPillarStats = computed(() =>
  computePillarRate(normalizedDomainSummaries.value, ['CRYPTO_STANDARD', 'DATA_PRIVACY'])
);
/** 支柱 3：企业内部规范与 AI 安全基线通过率统计 */
const corporateAiPillarStats = computed(() =>
  computePillarRate(normalizedDomainSummaries.value, [
    'CORPORATE_GOVERNANCE',
    'API_SECURITY',
    'AI_SECURITY',
  ])
);

/** 非通过（FAIL / WARN）审计发现按严重度分组计数 */
const severityCounts = computed(() => {
  const counts: Record<string, number> = { CRITICAL: 0, HIGH: 0, MEDIUM: 0, LOW: 0 };
  for (const f of activeFindings.value) {
    const st = String(f.status || '').toUpperCase();
    if (st === 'FAIL' || st === 'WARN') {
      const sev = String(f.severity || 'MEDIUM').toUpperCase();
      if (sev in counts) counts[sev] += 1;
    }
  }
  return counts;
});

/** 综合安全合规分仪表盘 ECharts 配置（三段色彩：红 <60 / 橙 60-85 / 绿 >=85） */
const complianceGaugeOption = computed<EChartsOption>(() => {
  const score = normalizedComplianceScore.value;
  return {
    series: [
      {
        type: 'gauge',
        startAngle: 205,
        endAngle: -25,
        min: 0,
        max: 100,
        radius: '92%',
        center: ['50%', '62%'],
        axisLine: {
          lineStyle: {
            width: 14,
            color: [
              [0.6, '#dc2626'],
              [0.85, '#d97706'],
              [1, '#15803d'],
            ],
          },
        },
        pointer: { itemStyle: { color: '#0f172a' } },
        axisTick: { distance: -14, length: 5, lineStyle: { color: '#ffffff', width: 1 } },
        splitLine: { distance: -14, length: 12, lineStyle: { color: '#ffffff', width: 2 } },
        axisLabel: { color: '#526071', distance: 20, fontSize: 12 },
        title: { offsetCenter: [0, '36%'], fontSize: 12, color: '#526071' },
        detail: {
          valueAnimation: true,
          offsetCenter: [0, '10%'],
          fontSize: 28,
          fontWeight: 700,
          color: '#0f172a',
          formatter: '{value}',
        },
        data: [{ value: score, name: '综合安全合规分 (/100)' }],
      },
    ],
  };
});

/** 6 大安全合规领域通过率柱状图 ECharts 配置 */
const domainComplianceChartOption = computed<EChartsOption>(() => {
  const rows = normalizedDomainSummaries.value;
  return {
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'shadow' },
      formatter: (params: unknown) => {
        const arr = Array.isArray(params) ? params : [params];
        const idx = (arr[0] as { dataIndex?: number } | undefined)?.dataIndex ?? 0;
        const row = rows[idx];
        if (!row) return '';
        return `<div><strong>${getSecurityDomainLabel(row.domain)}</strong><br/>合规得分：${row.complianceScore}%<br/>通过 ${row.passedChecks} · 告警 ${row.warningChecks} · 违规 ${row.failedChecks}（共 ${row.totalChecks} 项）</div>`;
      },
    },
    grid: { top: 24, left: 46, right: 16, bottom: 52 },
    xAxis: {
      type: 'category',
      data: rows.map(
        (r) =>
          SECURITY_DOMAIN_DEFINITIONS.find((d) => d.value === r.domain)?.shortLabel ??
          getSecurityDomainLabel(r.domain)
      ),
      axisLabel: { fontSize: 12, color: '#334155', interval: 0, rotate: 16 },
    },
    yAxis: {
      type: 'value',
      min: 0,
      max: 100,
      axisLabel: { formatter: '{value}%', fontSize: 12, color: '#526071' },
      splitLine: { lineStyle: { color: '#e2e8f0', type: 'dashed' } },
    },
    series: [
      {
        name: '领域合规分 (%)',
        type: 'bar',
        barMaxWidth: 34,
        data: rows.map((r) => ({
          value: r.totalChecks > 0 ? r.complianceScore : 0,
          itemStyle: {
            color:
              r.totalChecks === 0
                ? '#cbd5e1'
                : r.failedChecks > 0
                  ? '#dc2626'
                  : r.warningChecks > 0
                    ? '#d97706'
                    : '#15803d',
            borderRadius: [4, 4, 0, 0],
          },
        })),
        label: { show: true, position: 'top', formatter: '{c}%', fontSize: 12, color: '#334155' },
      },
    ],
  };
});

// -----------------------------------------------------------------------------
// 3. Tab 1-4 Filtered Lists & Specialized Extractors
//    (发现筛选、越权矩阵、加解密/PII 提取与规范库筛选)
// -----------------------------------------------------------------------------

/** Tab 1：按领域、严重度、结论与关键词过滤后的安全发现列表 */
const filteredFindings = computed(() => {
  const kw = findingKeyword.value.trim().toLowerCase();
  return activeFindings.value.filter((f) => {
    if (findingDomainFilter.value !== 'ALL' && String(f.domain || '').toUpperCase() !== findingDomainFilter.value) {
      return false;
    }
    if (findingSeverityFilter.value !== 'ALL' && String(f.severity || '').toUpperCase() !== findingSeverityFilter.value) {
      return false;
    }
    if (findingStatusFilter.value !== 'ALL' && String(f.status || '').toUpperCase() !== findingStatusFilter.value) {
      return false;
    }
    if (kw) {
      const hay = `${f.ruleCode} ${f.ruleName} ${f.title} ${f.standardRef ?? ''} ${f.evidence ?? ''} ${formatFindingLocation(f)}`.toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });
});

/** Tab 2：归一化后的角色 × 接口越权矩阵全量行 */
const rbacMatrixRows = computed(() => extractRbacMatrixRows(activeRun.value, activeFindings.value));

/** Tab 2：按攻击类型、拦截判定与关键词过滤后的越权矩阵行 */
const filteredMatrixRows = computed(() => {
  const kw = matrixKeyword.value.trim().toLowerCase();
  return rbacMatrixRows.value.filter((row) => {
    if (matrixAttackFilter.value !== 'ALL' && row.attackLabel !== matrixAttackFilter.value) return false;
    if (matrixOutcomeFilter.value === 'PASS' && !row.passed) return false;
    if (matrixOutcomeFilter.value === 'FAIL' && row.passed) return false;
    if (kw) {
      const hay = `${row.actorId} ${row.method} ${row.url} ${row.attackLabel} ${row.reason}`.toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });
});

/** Tab 2：越权矩阵顶部统计汇总（总数、拦截生效、越权告警与 4 类攻击分布） */
const matrixStats = computed(() => {
  const all = rbacMatrixRows.value;
  return {
    total: all.length,
    blocked: all.filter((r) => r.passed).length,
    breached: all.filter((r) => !r.passed).length,
    vertical: all.filter((r) => r.attackLabel === '垂直越权').length,
    horizontal: all.filter((r) => r.attackLabel === '水平隔离').length,
    tamper: all.filter((r) => r.attackLabel === '参数篡改').length,
    unauth: all.filter((r) => r.attackLabel === '未鉴权').length,
  };
});

/** Tab 3：正向检出的合规加密算法列表（SM4 / PBKDF2 / HMAC-SHA256 / BouncyCastle） */
const compliantAlgorithms = computed(() =>
  extractCompliantAlgorithms(activeRun.value, activeFindings.value)
);
/** Tab 3：弱加密与硬编码静态密钥告警列表 */
const cryptoAlertRows = computed(() => extractCryptoAlertRows(activeRun.value, activeFindings.value));
/** Tab 3：登录 Cookie HttpOnly 检查条目 */
const cookieChecks = computed<SecurityCookieCheckItem[]>(() => {
  const raw = activeRun.value?.summaryJson?.cryptoSummary?.cookieHttpOnlyChecks;
  return Array.isArray(raw) ? raw : [];
});
/** Tab 3：只读数据库用户口令摘要格式合规检查结果 */
const dbPasswordChecks = computed<SecurityDbPasswordCheck[]>(() => {
  const raw = activeRun.value?.summaryJson?.cryptoSummary?.dbPasswordHashCheck;
  if (!raw) return [];
  return Array.isArray(raw) ? raw : [raw];
});
/** Tab 3：运行时 PII 与无权限原始单价脱敏红线扫描列表 */
const piiLeakRows = computed(() => extractPiiLeakRows(activeRun.value, activeFindings.value));

/** Tab 4：筛选后的公司内部安全与合规规范列表 */
const filteredRules = computed(() => {
  const kw = ruleKeyword.value.trim().toLowerCase();
  return rules.value.filter((r) => {
    if (ruleDomainFilter.value !== 'ALL' && String(r.domain).toUpperCase() !== ruleDomainFilter.value) return false;
    if (ruleKindFilter.value !== 'ALL' && String(r.checkKind).toUpperCase() !== ruleKindFilter.value) return false;
    if (kw) {
      const hay = `${r.code} ${r.name} ${r.standardRef ?? ''} ${r.description ?? ''}`.toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });
});

/** Tab 4：公司内部规范库内置 vs 自定义及启用计数统计 */
const ruleStats = computed(() => ({
  total: rules.value.length,
  builtIn: rules.value.filter((r) => r.builtIn).length,
  custom: rules.value.filter((r) => !r.builtIn).length,
  enabled: rules.value.filter((r) => r.enabled).length,
}));

// -----------------------------------------------------------------------------
// 4. Helper Form Actions & API Operations (配置助手同步、审计执行、转缺陷与规范 CRUD)
// -----------------------------------------------------------------------------

/**
 * 将可视化配置助手字段序列化并同步写入 `configJsonText` 编辑器。
 * Serializes helper inputs into formatted JSON for `SecurityComplianceRule.configJson`.
 */
function applyHelperToConfigJson() {
  const obj = buildRuleConfigFromHelper(ruleForm.checkKind, configHelper);
  configJsonText.value = JSON.stringify(obj, null, 2);
  configJsonError.value = null;
}

/**
 * 一键填入指定引擎类型的企业规范示例模板并同步生成配置 JSON。
 * Populates the custom-rule dialog with a built-in corporate policy template.
 */
function applyRulePreset(preset: 'CODE_REGEX' | 'SQL_SCHEMA' | 'HTTP_HEADER_RUNTIME') {
  const tpl = getSecurityRulePreset(preset);
  ruleForm.code = tpl.code;
  ruleForm.name = tpl.name;
  ruleForm.domain = tpl.domain;
  ruleForm.checkKind = tpl.checkKind;
  ruleForm.severity = tpl.severity;
  ruleForm.standardRef = tpl.standardRef;
  ruleForm.description = tpl.description;
  ruleForm.remediation = tpl.remediation;
  Object.assign(configHelper, tpl.helperPatch);
  applyHelperToConfigJson();
}

/**
 * 加载指定历史安全审计批次的完整详情（含完整 `findingsJson` 与 `summaryJson`）。
 * Fetches complete findings, RBAC matrix, and crypto summary for the selected run ID.
 */
async function handleSelectRun(runId: string) {
  if (!runId) {
    activeRun.value = null;
    return;
  }
  selectedRunId.value = runId;
  loadingRunDetail.value = true;
  try {
    const detail = await api.getSecurityRun(runId);
    activeRun.value = detail;
    convertedRuleCodes.value = {};
  } catch (err: unknown) {
    // 若详情接口异常，则回退至列表中的缓存记录避免界面空白
    const fallback = auditRuns.value.find((r) => r.id === runId) ?? null;
    activeRun.value = fallback;
    ElMessage.warning(err instanceof Error ? err.message : '拉取审计批次详情失败');
  } finally {
    loadingRunDetail.value = false;
  }
}

/**
 * 并行加载项目安全规范库（首次访问由后端自动初始化 14 条内置基线）与历史审计批次列表。
 * Concurrently fetches corporate security rules and historical audit runs for the active project.
 */
async function loadAll() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) {
    rules.value = [];
    auditRuns.value = [];
    activeRun.value = null;
    selectedRunId.value = '';
    return;
  }
  loading.value = true;
  loadError.value = null;
  try {
    const [rulesList, runsList] = await Promise.all([
      api.listSecurityRules(projectId),
      api.listSecurityRuns(projectId),
    ]);
    rules.value = rulesList;
    auditRuns.value = runsList;
    if (runsList.length > 0) {
      const targetId =
        selectedRunId.value && runsList.some((r) => r.id === selectedRunId.value)
          ? selectedRunId.value
          : runsList[0].id;
      await handleSelectRun(targetId);
    } else {
      selectedRunId.value = '';
      activeRun.value = null;
    }
  } catch (err: unknown) {
    loadError.value = err instanceof Error ? err.message : '加载安全与合规中心数据失败';
    ElMessage.error(loadError.value);
  } finally {
    loading.value = false;
  }
}

/**
 * 根据勾选的三大安全支柱触发即时安全与合规扫描 (`POST /api/v1/projects/:id/security/audit`)。
 * Runs static code/DDL scans, live multi-actor RBAC probes, PII checks, and read-only DB checks.
 */
async function handleRunSecurityAudit() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) return;
  if (selectedPillars.value.length === 0) {
    ElMessage.warning('请至少勾选一个安全与合规审计支柱');
    return;
  }
  const domains: SecurityDomain[] = [];
  for (const pillarKey of selectedPillars.value) {
    const pillar = SECURITY_PILLAR_OPTIONS.find((p) => p.key === pillarKey);
    if (pillar) domains.push(...pillar.domains);
  }
  runningAudit.value = true;
  try {
    const run = await api.runSecurityAudit(projectId, {
      domains,
      createDefectsOnCritical: createDefectsOnCritical.value,
      syncDefects: createDefectsOnCritical.value,
    });
    activeRun.value = run;
    selectedRunId.value = run.id;
    convertedRuleCodes.value = {};
    // 刷新历史审计批次列表，确保下拉框立即可见最新批次
    auditRuns.value = await api.listSecurityRuns(projectId);
    ElMessage.success(
      `安全与合规扫描完成：综合分 ${formatScore(run.complianceScore)} / 100（${run.verdict}，通过 ${run.passedChecks}/${run.totalChecks}）`
    );
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '执行安全与合规扫描失败');
  } finally {
    runningAudit.value = false;
  }
}

/**
 * 将审计中的单条失败/告警发现一键转为去重安全缺陷 (`POST /security/runs/:runId/findings/:ruleCode/create-defect`)。
 * Converts an actionable security finding into a tracked Defect record in Defects Center.
 */
async function handleCreateDefectFromFinding(finding: SecurityFindingRecord) {
  const runId = activeRun.value?.id;
  if (!runId || !finding.ruleCode) return;
  convertingRuleCodes.value = { ...convertingRuleCodes.value, [finding.ruleCode]: true };
  try {
    const res = await api.createDefectFromSecurityFinding(runId, finding.ruleCode);
    convertedRuleCodes.value = {
      ...convertedRuleCodes.value,
      [finding.ruleCode]: res.defect?.id || 'created',
    };
    ElMessage.success(
      res.deduplicated
        ? `规则 ${finding.ruleCode} 已关联现有去重缺陷：${res.defect?.title || finding.title}`
        : `已将 ${finding.ruleCode} 转为安全缺陷并纳入缺陷中心治理`
    );
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '一键转缺陷失败');
  } finally {
    convertingRuleCodes.value = { ...convertingRuleCodes.value, [finding.ruleCode]: false };
  }
}

/**
 * 在公司内部规范库表格行内实时切换规范启停开关 (`PATCH /api/v1/security/rules/:ruleId`)。
 * Toggles rule activation inline with optimistic rollback if the API call rejects.
 */
async function handleToggleRuleEnabled(rule: SecurityComplianceRuleRecord, enabled: boolean) {
  togglingRuleIds.value = { ...togglingRuleIds.value, [rule.id]: true };
  try {
    const updated = await api.updateSecurityRule(rule.id, { enabled });
    const idx = rules.value.findIndex((r) => r.id === rule.id);
    if (idx >= 0) {
      rules.value[idx] = { ...rules.value[idx], ...updated };
    }
    ElMessage.success(`规范 ${rule.code} 已${enabled ? '启用' : '停用'}`);
  } catch (err: unknown) {
    // 后端更新失败时立即回滚开关状态保持视图与持久化一致
    rule.enabled = !enabled;
    ElMessage.error(err instanceof Error ? err.message : '更新规范启停状态失败');
  } finally {
    togglingRuleIds.value = { ...togglingRuleIds.value, [rule.id]: false };
  }
}

/**
 * 打开「新增公司内部规范」弹窗并初始化默认 `CODE_REGEX` 配置模板。
 * Resets the rule authoring dialog state for creating a new custom corporate rule.
 */
function openCreateRuleDialog() {
  ruleDialogMode.value = 'create';
  editingRuleId.value = null;
  ruleForm.code = '';
  ruleForm.name = '';
  ruleForm.domain = 'CORPORATE_GOVERNANCE';
  ruleForm.checkKind = 'CODE_REGEX';
  ruleForm.severity = 'HIGH';
  ruleForm.standardRef = '';
  ruleForm.description = '';
  ruleForm.remediation = '';
  ruleForm.enabled = true;
  configHelper.regexPattern = '';
  configJsonText.value = JSON.stringify(
    { pattern: '', fileExtensions: ['.java', '.ts', '.vue', '.xml'], mode: 'FORBID_MATCH' },
    null,
    2
  );
  configJsonError.value = null;
  ruleDialogOpen.value = true;
}

/**
 * 打开「编辑公司内部规范」弹窗并回填既有规范属性与格式化 JSON 配置。
 * Hydrates the rule dialog with an existing built-in or custom compliance rule.
 */
function openEditRuleDialog(rule: SecurityComplianceRuleRecord) {
  ruleDialogMode.value = 'edit';
  editingRuleId.value = rule.id;
  ruleForm.code = rule.code;
  ruleForm.name = rule.name;
  ruleForm.domain = (rule.domain as SecurityDomain) || 'CORPORATE_GOVERNANCE';
  ruleForm.checkKind = (rule.checkKind as SecurityCheckKind) || 'CODE_REGEX';
  ruleForm.severity = (rule.severity as SecuritySeverity) || 'HIGH';
  ruleForm.standardRef = rule.standardRef || '';
  ruleForm.description = rule.description || '';
  ruleForm.remediation = rule.remediation || '';
  ruleForm.enabled = rule.enabled;
  configJsonText.value = safeJsonStringify(rule.configJson ?? {}, 2) || '{}';
  configJsonError.value = null;
  ruleDialogOpen.value = true;
}

/**
 * 校验表单与 `configJson` 语法后提交创建或更新公司内部安全规范。
 * Validates form inputs and JSON syntax, then calls `createSecurityRule` or `updateSecurityRule`.
 */
async function handleSaveRule() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) return;
  if (!ruleForm.code.trim() || !ruleForm.name.trim()) {
    ElMessage.warning('请填写规范编码与规范名称');
    return;
  }

  // 解析并强校验引擎配置载荷必须为 JSON 对象
  let parsedConfig: Record<string, unknown> = {};
  try {
    const parsed = JSON.parse(configJsonText.value.trim() || '{}');
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      configJsonError.value = 'configJson 必须是合法的 JSON 对象 ({ ... })';
      return;
    }
    parsedConfig = parsed as Record<string, unknown>;
    configJsonError.value = null;
  } catch (err: unknown) {
    configJsonError.value = err instanceof Error ? `JSON 语法错误：${err.message}` : 'JSON 语法错误';
    return;
  }

  savingRule.value = true;
  try {
    if (ruleDialogMode.value === 'create') {
      const payload: SecurityComplianceRulePayload = {
        code: ruleForm.code.trim(),
        name: ruleForm.name.trim(),
        domain: ruleForm.domain,
        checkKind: ruleForm.checkKind,
        severity: ruleForm.severity,
        standardRef: ruleForm.standardRef.trim() || undefined,
        description: ruleForm.description.trim() || undefined,
        configJson: parsedConfig,
        remediation: ruleForm.remediation.trim() || undefined,
        enabled: ruleForm.enabled,
      };
      await api.createSecurityRule(projectId, payload);
      ElMessage.success(`已新增公司内部规范：${payload.code}`);
    } else if (editingRuleId.value) {
      await api.updateSecurityRule(editingRuleId.value, {
        name: ruleForm.name.trim(),
        domain: ruleForm.domain,
        checkKind: ruleForm.checkKind,
        severity: ruleForm.severity,
        standardRef: ruleForm.standardRef.trim() || undefined,
        description: ruleForm.description.trim() || undefined,
        configJson: parsedConfig,
        remediation: ruleForm.remediation.trim() || undefined,
        enabled: ruleForm.enabled,
      });
      ElMessage.success(`已更新规范：${ruleForm.code}`);
    }
    ruleDialogOpen.value = false;
    rules.value = await api.listSecurityRules(projectId);
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '保存公司内部规范失败');
  } finally {
    savingRule.value = false;
  }
}

/**
 * 删除非内置的企业自定义安全规范（内置 14 条基线仅允许停用，禁止物理删除）。
 * Confirms and deletes a custom corporate rule via `DELETE /api/v1/security/rules/:ruleId`.
 */
async function handleDeleteRule(rule: SecurityComplianceRuleRecord) {
  if (rule.builtIn) {
    ElMessage.warning('内置安全基线规范不可删除，可通过启用开关停用');
    return;
  }
  try {
    await ElMessageBox.confirm(
      `确认删除自定义规范「${rule.code} · ${rule.name}」吗？删除后将不再参与后续安全审计。`,
      '删除公司内部规范',
      { type: 'warning', confirmButtonText: '确认删除', cancelButtonText: '取消' }
    );
    await api.deleteSecurityRule(rule.id);
    rules.value = rules.value.filter((r) => r.id !== rule.id);
    ElMessage.success(`已删除自定义规范 ${rule.code}`);
  } catch (err: unknown) {
    if (err !== 'cancel') {
      ElMessage.error(err instanceof Error ? err.message : '删除规范失败');
    }
  }
}

// 监听全局项目切换重载规范库与审计批次
watch(
  () => projectStore.currentProjectId,
  () => {
    selectedRunId.value = '';
    void loadAll();
  },
  { immediate: true }
);
</script>

<template>
  <div class="aqa-page">
    <!-- 页面标题栏 -->
    <div class="aqa-page-header">
      <div>
        <h1 class="aqa-page-title">安全与合规中心</h1>
        <p class="aqa-page-subtitle">
          三大安全支柱（越权访问矩阵、公司数据加解密与脱敏规范、可扩展企业内部规范与 AI 安全红线）一体化在线审计与治理
        </p>
      </div>
      <div class="aqa-toolbar-group">
        <span v-if="projectStore.currentProject" class="aqa-pill aqa-pill--info">
          <el-icon :size="13"><Lock /></el-icon>
          {{ projectStore.currentProject.name }}
          <span class="mono-text">({{ ruleStats.enabled }}/{{ ruleStats.total }} 规范启用)</span>
        </span>
        <el-button :icon="Refresh" :loading="loading" @click="loadAll">
          刷新数据
        </el-button>
      </div>
    </div>

    <EmptyProjectBanner v-if="!projectStore.currentProjectId" />

    <template v-else>
      <el-alert
        v-if="loadError"
        type="error"
        :title="loadError"
        show-icon
        :closable="false"
      />

      <!-- 顶部审计控制台：三大支柱勾选 + 立即执行按钮 + 历史批次切换 + 最新裁决胶囊 -->
      <div class="aqa-card audit-action-bar">
        <div class="action-bar-top">
          <div class="pillar-selector-wrap">
            <span class="bar-label">审计范围（三大安全支柱）：</span>
            <el-checkbox-group v-model="selectedPillars" class="pillar-checkbox-group">
              <el-checkbox
                v-for="pillar in SECURITY_PILLAR_OPTIONS"
                :key="pillar.key"
                :value="pillar.key"
              >
                <el-tooltip :content="pillar.desc" placement="top">
                  <span>{{ pillar.label }}</span>
                </el-tooltip>
              </el-checkbox>
            </el-checkbox-group>
          </div>

          <div class="aqa-toolbar-group">
            <el-checkbox v-model="createDefectsOnCritical">
              致命违规自动建缺陷
            </el-checkbox>
            <el-button
              type="primary"
              :icon="VideoPlay"
              :loading="runningAudit"
              @click="handleRunSecurityAudit"
            >
              立即执行安全与合规扫描
            </el-button>
          </div>
        </div>

        <div class="action-bar-bottom">
          <div class="run-selector-wrap">
            <span class="bar-label">审计批次记录：</span>
            <el-select
              v-if="auditRuns.length > 0"
              :model-value="selectedRunId"
              style="width: 340px"
              placeholder="选择历史安全审计批次"
              :loading="loadingRunDetail"
              @update:model-value="handleSelectRun"
            >
              <el-option
                v-for="run in auditRuns"
                :key="run.id"
                :label="`${formatDateTime(run.createdAt)} · ${formatScore(run.complianceScore)}分 · ${run.verdict}`"
                :value="run.id"
              >
                <div class="run-option-row">
                  <span class="tabular-nums">{{ formatDateTime(run.createdAt) }}</span>
                  <span class="aqa-pill tabular-nums" :class="getSecurityVerdictMeta(run.verdict).pillClass">
                    {{ formatScore(run.complianceScore) }}分 · {{ run.verdict }}
                  </span>
                </div>
              </el-option>
            </el-select>
            <span v-else class="text-muted">尚未执行过安全与合规审计，请点击右侧按钮立即扫描</span>
          </div>

          <div v-if="activeRun" class="verdict-inline-strip">
            <span class="aqa-pill" :class="activeVerdictMeta.pillClass">
              <el-icon :size="14">
                <CircleCheckFilled v-if="activeRun.verdict === 'PASS'" />
                <CircleCloseFilled v-else-if="activeRun.verdict === 'FAIL'" />
                <WarningFilled v-else />
              </el-icon>
              {{ activeVerdictMeta.label }}
            </span>
            <span class="score-badge tabular-nums">
              综合合规分 <strong>{{ normalizedComplianceScore }}</strong> / 100
            </span>
            <span class="text-muted tabular-nums">
              通过 {{ activeRun.passedChecks }} · 告警 {{ activeRun.warningChecks }} · 违规 {{ activeRun.failedChecks }} ·
              耗时 {{ formatDuration(getRunDurationMs(activeRun.startedAt, activeRun.finishedAt)) }}
            </span>
          </div>
        </div>
      </div>

      <!-- 4 大企业级安全与合规工作台标签页 -->
      <div v-loading="loading || loadingRunDetail" class="aqa-card">
        <el-tabs v-model="activeTab">
          <!-- =============================================================== -->
          <!-- Tab 1: 安全合规总览与发现                                         -->
          <!-- =============================================================== -->
          <el-tab-pane name="overview">
            <template #label>
              <span class="tab-label">
                <el-icon><DataAnalysis /></el-icon>
                安全合规总览与发现 ({{ activeFindings.length }})
              </span>
            </template>

            <template v-if="activeRun">
              <!-- 4 大核心合规 KPI 卡 -->
              <div class="aqa-kpi-grid" style="margin-bottom: 16px">
                <div class="aqa-kpi-card">
                  <div class="aqa-kpi-label">
                    <span>综合合规分</span>
                    <span class="aqa-pill" :class="activeVerdictMeta.pillClass">
                      {{ activeRun.verdict }}
                    </span>
                  </div>
                  <div class="aqa-kpi-value tabular-nums">
                    {{ normalizedComplianceScore }}<span class="kpi-unit"> / 100</span>
                  </div>
                  <div class="aqa-kpi-meta tabular-nums">
                    共检查 {{ activeRun.totalChecks }} 项 · 通过 {{ activeRun.passedChecks }} · 违规 {{ activeRun.failedChecks }}
                  </div>
                </div>

                <div class="aqa-kpi-card">
                  <div class="aqa-kpi-label">
                    <span>越权防护通过率</span>
                    <el-icon :size="15" color="#2563eb"><Lock /></el-icon>
                  </div>
                  <div
                    class="aqa-kpi-value tabular-nums"
                    :class="privilegePillarStats.failed > 0 ? 'text-danger' : 'text-success'"
                  >
                    {{ privilegePillarStats.total > 0 ? `${privilegePillarStats.rate}%` : '-' }}
                  </div>
                  <div class="aqa-kpi-meta tabular-nums">
                    通过 {{ privilegePillarStats.passed }} / {{ privilegePillarStats.total }} 项 · 违规 {{ privilegePillarStats.failed }} 项
                  </div>
                </div>

                <div class="aqa-kpi-card">
                  <div class="aqa-kpi-label">
                    <span>数据加解密合规通过率</span>
                    <el-icon :size="15" color="#6d28d9"><Key /></el-icon>
                  </div>
                  <div
                    class="aqa-kpi-value tabular-nums"
                    :class="cryptoPrivacyPillarStats.failed > 0 ? 'text-danger' : 'text-success'"
                  >
                    {{ cryptoPrivacyPillarStats.total > 0 ? `${cryptoPrivacyPillarStats.rate}%` : '-' }}
                  </div>
                  <div class="aqa-kpi-meta tabular-nums">
                    通过 {{ cryptoPrivacyPillarStats.passed }} / {{ cryptoPrivacyPillarStats.total }} 项 · 违规 {{ cryptoPrivacyPillarStats.failed }} 项
                  </div>
                </div>

                <div class="aqa-kpi-card">
                  <div class="aqa-kpi-label">
                    <span>企业规范与安全基线通过率</span>
                    <el-icon :size="15" color="#15803d"><DocumentChecked /></el-icon>
                  </div>
                  <div
                    class="aqa-kpi-value tabular-nums"
                    :class="corporateAiPillarStats.failed > 0 ? 'text-danger' : 'text-success'"
                  >
                    {{ corporateAiPillarStats.total > 0 ? `${corporateAiPillarStats.rate}%` : '-' }}
                  </div>
                  <div class="aqa-kpi-meta tabular-nums">
                    通过 {{ corporateAiPillarStats.passed }} / {{ corporateAiPillarStats.total }} 项 · 违规 {{ corporateAiPillarStats.failed }} 项
                  </div>
                </div>
              </div>

              <!-- 合规评分仪表盘 + 6 领域合规柱状图 -->
              <div class="overview-chart-grid" style="margin-bottom: 16px">
                <div class="sub-panel">
                  <div class="sub-heading-row">
                    <h3 class="sub-heading">综合安全合规得分</h3>
                    <span class="text-muted tabular-nums">{{ formatDateTime(activeRun.createdAt) }}</span>
                  </div>
                  <EChartBox :option="complianceGaugeOption" height="240px" />
                  <div class="severity-strip tabular-nums">
                    <span class="aqa-pill aqa-pill--danger">P0 致命 {{ severityCounts.CRITICAL }}</span>
                    <span class="aqa-pill aqa-pill--danger">P1 高危 {{ severityCounts.HIGH }}</span>
                    <span class="aqa-pill aqa-pill--warning">P2 中等 {{ severityCounts.MEDIUM }}</span>
                    <span class="aqa-pill aqa-pill--info">P3 低危 {{ severityCounts.LOW }}</span>
                  </div>
                </div>

                <div class="sub-panel">
                  <div class="sub-heading-row">
                    <h3 class="sub-heading">6 大安全与合规领域得分分布</h3>
                    <span class="text-muted">按已执行规则实时计算</span>
                  </div>
                  <EChartBox :option="domainComplianceChartOption" height="275px" />
                </div>
              </div>

              <!-- 可筛选安全与合规发现台账 -->
              <div class="sub-panel">
                <div class="sub-heading-row">
                  <h3 class="sub-heading">审计发现明细 ({{ filteredFindings.length }} / {{ activeFindings.length }})</h3>
                  <div class="filter-bar-inline">
                    <el-input
                      v-model="findingKeyword"
                      placeholder="搜索规则编码、证据或文件定位..."
                      :prefix-icon="Search"
                      style="width: 230px"
                      clearable
                    />
                    <el-select v-model="findingDomainFilter" style="width: 155px">
                      <el-option label="全部领域" value="ALL" />
                      <el-option
                        v-for="d in SECURITY_DOMAIN_DEFINITIONS"
                        :key="d.value"
                        :label="d.label"
                        :value="d.value"
                      />
                    </el-select>
                    <el-select v-model="findingSeverityFilter" style="width: 130px">
                      <el-option label="全部严重度" value="ALL" />
                      <el-option label="P0 致命" value="CRITICAL" />
                      <el-option label="P1 高危" value="HIGH" />
                      <el-option label="P2 中等" value="MEDIUM" />
                      <el-option label="P3 低危" value="LOW" />
                    </el-select>
                    <el-select v-model="findingStatusFilter" style="width: 125px">
                      <el-option label="全部结论" value="ALL" />
                      <el-option label="违规 (FAIL)" value="FAIL" />
                      <el-option label="告警 (WARN)" value="WARN" />
                      <el-option label="通过 (PASS)" value="PASS" />
                    </el-select>
                  </div>
                </div>

                <el-table
                  v-if="filteredFindings.length > 0"
                  :data="filteredFindings"
                  stripe
                  border
                  style="width: 100%"
                >
                  <el-table-column label="规则编码与名称" min-width="210">
                    <template #default="{ row }">
                      <div class="finding-rule-cell">
                        <span class="mono-text rule-code-text">{{ row.ruleCode }}</span>
                        <strong>{{ row.ruleName || row.title }}</strong>
                        <span v-if="row.standardRef" class="text-muted">出处：{{ row.standardRef }}</span>
                      </div>
                    </template>
                  </el-table-column>
                  <el-table-column label="领域" width="135">
                    <template #default="{ row }">
                      <el-tag size="small" effect="plain">{{ getSecurityDomainLabel(row.domain) }}</el-tag>
                    </template>
                  </el-table-column>
                  <el-table-column label="严重度" width="96">
                    <template #default="{ row }">
                      <span class="aqa-pill" :class="getSeverityMeta(row.severity).pillClass">
                        {{ getSeverityMeta(row.severity).label }}
                      </span>
                    </template>
                  </el-table-column>
                  <el-table-column label="结论" width="100">
                    <template #default="{ row }">
                      <span class="aqa-pill" :class="getSecurityVerdictMeta(row.status).pillClass">
                        {{ row.status }}
                      </span>
                    </template>
                  </el-table-column>
                  <el-table-column label="实测证据与定位" min-width="270">
                    <template #default="{ row }">
                      <div class="finding-evidence-cell">
                        <div class="evidence-title">{{ row.title }}</div>
                        <div v-if="formatFindingLocation(row) !== '-'" class="mono-text location-text">
                          定位：{{ formatFindingLocation(row) }}
                        </div>
                        <div v-if="row.evidence || row.description" class="evidence-snippet">
                          {{ row.evidence || row.description }}
                        </div>
                      </div>
                    </template>
                  </el-table-column>
                  <el-table-column label="修复建议" min-width="210" show-overflow-tooltip>
                    <template #default="{ row }">
                      <span>{{ row.remediation || '-' }}</span>
                    </template>
                  </el-table-column>
                  <el-table-column label="治理操作" width="135" fixed="right">
                    <template #default="{ row }">
                      <template v-if="row.status === 'FAIL' || row.status === 'WARN'">
                        <el-button
                          v-if="convertedRuleCodes[row.ruleCode]"
                          link
                          type="success"
                          size="small"
                          @click="router.push('/defects')"
                        >
                          已转缺陷
                          <el-icon class="el-icon--right"><Right /></el-icon>
                        </el-button>
                        <el-button
                          v-else
                          type="danger"
                          plain
                          size="small"
                          :loading="Boolean(convertingRuleCodes[row.ruleCode])"
                          @click="handleCreateDefectFromFinding(row)"
                        >
                          一键转缺陷
                        </el-button>
                      </template>
                      <span v-else class="text-muted">合规通过</span>
                    </template>
                  </el-table-column>
                </el-table>
                <el-empty v-else description="当前筛选条件下无安全审计发现记录" />
              </div>
            </template>

            <el-empty v-else description="尚未执行安全与合规审计，请点击上方「立即执行安全与合规扫描」">
              <el-button type="primary" :icon="VideoPlay" :loading="runningAudit" @click="handleRunSecurityAudit">
                立即执行首次安全与合规扫描
              </el-button>
            </el-empty>
          </el-tab-pane>

          <!-- =============================================================== -->
          <!-- Tab 2: 越权测试矩阵（水平 + 垂直 + 篡改 + 未鉴权）                 -->
          <!-- =============================================================== -->
          <el-tab-pane name="matrix">
            <template #label>
              <span class="tab-label">
                <el-icon><Lock /></el-icon>
                越权测试矩阵 ({{ rbacMatrixRows.length }})
              </span>
            </template>

            <div class="aqa-kpi-grid" style="margin-bottom: 16px">
              <div class="aqa-kpi-card">
                <div class="aqa-kpi-label">越权探测矩阵总用例</div>
                <div class="aqa-kpi-value tabular-nums">{{ matrixStats.total }}</div>
                <div class="aqa-kpi-meta tabular-nums">
                  垂直 {{ matrixStats.vertical }} · 水平 {{ matrixStats.horizontal }} · 篡改 {{ matrixStats.tamper }} · 未鉴权 {{ matrixStats.unauth }}
                </div>
              </div>
              <div class="aqa-kpi-card">
                <div class="aqa-kpi-label">拦截生效（合规）</div>
                <div class="aqa-kpi-value text-success tabular-nums">{{ matrixStats.blocked }}</div>
                <div class="aqa-kpi-meta">正确返回 401 / 403 或严格数据隔离</div>
              </div>
              <div class="aqa-kpi-card">
                <div class="aqa-kpi-label">越权告警（高危风险）</div>
                <div
                  class="aqa-kpi-value tabular-nums"
                  :class="matrixStats.breached > 0 ? 'text-danger' : 'text-success'"
                >
                  {{ matrixStats.breached }}
                </div>
                <div class="aqa-kpi-meta">需立即修复鉴权拦截与数据域边界</div>
              </div>
            </div>

            <div class="sub-panel">
              <div class="sub-heading-row">
                <h3 class="sub-heading">角色 × 接口越权矩阵实测明细 ({{ filteredMatrixRows.length }})</h3>
                <div class="filter-bar-inline">
                  <el-input
                    v-model="matrixKeyword"
                    placeholder="搜索角色、接口 URL 或说明..."
                    :prefix-icon="Search"
                    style="width: 220px"
                    clearable
                  />
                  <el-select v-model="matrixAttackFilter" style="width: 145px">
                    <el-option label="全部攻击类型" value="ALL" />
                    <el-option label="垂直越权" value="垂直越权" />
                    <el-option label="水平隔离" value="水平隔离" />
                    <el-option label="参数篡改" value="参数篡改" />
                    <el-option label="未鉴权" value="未鉴权" />
                  </el-select>
                  <el-select v-model="matrixOutcomeFilter" style="width: 135px">
                    <el-option label="全部判定" value="ALL" />
                    <el-option label="仅越权告警" value="FAIL" />
                    <el-option label="仅拦截生效" value="PASS" />
                  </el-select>
                </div>
              </div>

              <el-table
                v-if="filteredMatrixRows.length > 0"
                :data="filteredMatrixRows"
                stripe
                border
                style="width: 100%"
              >
                <el-table-column label="角色 / 账号 (actorId)" width="175">
                  <template #default="{ row }">
                    <span class="mono-text rule-code-text">{{ row.actorId }}</span>
                  </template>
                </el-table-column>
                <el-table-column label="方法" width="90">
                  <template #default="{ row }">
                    <span class="aqa-pill aqa-pill--info mono-text">{{ row.method }}</span>
                  </template>
                </el-table-column>
                <el-table-column label="目标接口 (URL)" min-width="240" show-overflow-tooltip>
                  <template #default="{ row }">
                    <span class="mono-text">{{ row.url }}</span>
                  </template>
                </el-table-column>
                <el-table-column label="攻击类型" width="120">
                  <template #default="{ row }">
                    <span class="aqa-pill aqa-pill--purple">{{ row.attackLabel }}</span>
                  </template>
                </el-table-column>
                <el-table-column label="预期状态 vs 实测 HTTP 状态码" width="210">
                  <template #default="{ row }">
                    <div class="status-compare-cell tabular-nums">
                      <span class="text-muted">预期 {{ row.expectedStatus }}</span>
                      <span>→</span>
                      <span
                        class="aqa-pill mono-text"
                        :class="row.passed ? 'aqa-pill--success' : 'aqa-pill--danger'"
                      >
                        实测 {{ row.actualStatus }}
                      </span>
                    </div>
                  </template>
                </el-table-column>
                <el-table-column label="判定结果" width="115">
                  <template #default="{ row }">
                    <span class="aqa-pill" :class="row.passed ? 'aqa-pill--success' : 'aqa-pill--danger'">
                      {{ row.passed ? '拦截生效' : '越权告警' }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="实测证据与说明" min-width="220" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.reason }}</template>
                </el-table-column>
              </el-table>
              <el-empty v-else description="当前批次暂无越权测试矩阵记录，请勾选「越权测试」支柱后重新扫描" />
            </div>
          </el-tab-pane>

          <!-- =============================================================== -->
          <!-- Tab 3: 数据加解密与脱敏规范                                       -->
          <!-- =============================================================== -->
          <el-tab-pane name="crypto">
            <template #label>
              <span class="tab-label">
                <el-icon><Key /></el-icon>
                数据加解密与脱敏规范 ({{ cryptoAlertRows.length + piiLeakRows.length }})
              </span>
            </template>

            <!-- 正向合规算法徽章展示区 -->
            <div class="sub-panel" style="margin-bottom: 16px">
              <div class="sub-heading-row">
                <h3 class="sub-heading">已检出合规加密与安全算法（正向识别）</h3>
                <span class="text-muted">自动识别国密 SM4、PBKDF2、HMAC-SHA256、BouncyCastle 等企业合规实现</span>
              </div>
              <div v-if="compliantAlgorithms.length > 0" class="compliant-badge-list">
                <div
                  v-for="(alg, idx) in compliantAlgorithms"
                  :key="`${alg.name}-${idx}`"
                  class="compliant-chip"
                >
                  <el-icon :size="15" color="#15803d"><CircleCheckFilled /></el-icon>
                  <strong class="mono-text">{{ alg.name }}</strong>
                  <span v-if="alg.count !== undefined" class="aqa-pill aqa-pill--success tabular-nums">
                    命中 {{ alg.count }} 处
                  </span>
                  <span v-if="alg.detail" class="text-muted">{{ alg.detail }}</span>
                </div>
              </div>
              <div v-else class="text-muted">
                尚未在最近一次扫描中识别到正向合规算法记录，请勾选「数据加解密与脱敏规范」支柱执行扫描
              </div>
            </div>

            <!-- 弱加密算法与硬编码密钥静态扫描告警表 -->
            <div class="sub-panel" style="margin-bottom: 16px">
              <div class="sub-heading-row">
                <h3 class="sub-heading">
                  弱加密算法与硬编码静态密钥告警 ({{ cryptoAlertRows.length }})
                </h3>
                <span class="text-muted">检测 AES-ECB / MD5 / DES / 3DES / RC4 与静态硬编码密钥（敏感字面量自动脱敏）</span>
              </div>

              <el-table
                v-if="cryptoAlertRows.length > 0"
                :data="cryptoAlertRows"
                stripe
                border
                size="small"
                style="width: 100%"
              >
                <el-table-column label="告警类型" width="120">
                  <template #default="{ row }">
                    <span
                      class="aqa-pill"
                      :class="row.alertType === '硬编码密钥' ? 'aqa-pill--danger' : 'aqa-pill--warning'"
                    >
                      {{ row.alertType }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="算法 / 风险类型" width="180" show-overflow-tooltip>
                  <template #default="{ row }">
                    <strong class="mono-text">{{ row.algorithm }}</strong>
                  </template>
                </el-table-column>
                <el-table-column label="严重度" width="95">
                  <template #default="{ row }">
                    <span class="aqa-pill" :class="getSeverityMeta(row.severity).pillClass">
                      {{ getSeverityMeta(row.severity).label }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="源码文件路径" min-width="230" show-overflow-tooltip>
                  <template #default="{ row }">
                    <span class="mono-text">{{ row.filePath }}</span>
                  </template>
                </el-table-column>
                <el-table-column label="行号" width="80" align="right">
                  <template #default="{ row }">
                    <span class="mono-text tabular-nums">{{ row.line }}</span>
                  </template>
                </el-table-column>
                <el-table-column label="脱敏代码片段" min-width="260" show-overflow-tooltip>
                  <template #default="{ row }">
                    <span class="mono-text">{{ row.snippet }}</span>
                  </template>
                </el-table-column>
              </el-table>
              <el-empty v-else :image-size="48" description="未检出弱加密算法或硬编码静态密钥违规" />
            </div>

            <!-- Cookie HttpOnly 检查 + 只读数据库口令摘要合规卡片 -->
            <div class="aqa-grid-2" style="margin-bottom: 16px">
              <div class="sub-panel">
                <div class="sub-heading-row">
                  <h3 class="sub-heading">登录态 Cookie HttpOnly 合规检查</h3>
                  <span class="aqa-pill aqa-pill--info tabular-nums">{{ cookieChecks.length }} 项</span>
                </div>
                <el-table v-if="cookieChecks.length > 0" :data="cookieChecks" size="small" border>
                  <el-table-column label="Cookie / 接口" min-width="170" show-overflow-tooltip>
                    <template #default="{ row }">
                      <span class="mono-text">{{ row.cookieName || row.name || row.endpoint || row.url || '-' }}</span>
                    </template>
                  </el-table-column>
                  <el-table-column label="HttpOnly" width="95">
                    <template #default="{ row }">
                      <span class="aqa-pill" :class="row.httpOnly ? 'aqa-pill--success' : 'aqa-pill--danger'">
                        {{ row.httpOnly ? '已启用' : '缺失' }}
                      </span>
                    </template>
                  </el-table-column>
                  <el-table-column label="结论" width="90">
                    <template #default="{ row }">
                      <span
                        class="aqa-pill"
                        :class="row.passed !== false && row.status !== 'FAIL' ? 'aqa-pill--success' : 'aqa-pill--danger'"
                      >
                        {{ row.passed !== false && row.status !== 'FAIL' ? 'PASS' : 'FAIL' }}
                      </span>
                    </template>
                  </el-table-column>
                </el-table>
                <div v-else class="text-muted">
                  当前扫描未采集到登录 Set-Cookie 检查条目（或目标采用无 Cookie Token 认证）
                </div>
              </div>

              <div class="sub-panel">
                <div class="sub-heading-row">
                  <h3 class="sub-heading">只读数据库口令摘要合规核验</h3>
                  <span class="aqa-pill aqa-pill--success">严格 SELECT 只读查询</span>
                </div>
                <div v-if="dbPasswordChecks.length > 0" class="db-check-list">
                  <div v-for="(chk, idx) in dbPasswordChecks" :key="idx" class="db-check-card">
                    <div class="db-check-top">
                      <span class="mono-text">
                        {{ chk.table || 't_sys_user' }}.{{ chk.column || 'password_hash' }}
                      </span>
                      <span
                        class="aqa-pill"
                        :class="
                          chk.passed === false || chk.status === 'FAIL'
                            ? 'aqa-pill--danger'
                            : chk.status === 'WARN'
                              ? 'aqa-pill--warning'
                              : 'aqa-pill--success'
                        "
                      >
                        {{ chk.status || (chk.passed === false ? 'FAIL' : 'PASS') }}
                      </span>
                    </div>
                    <div class="db-check-metrics tabular-nums">
                      <span>抽样数：{{ chk.sampleSize ?? chk.totalChecked ?? 0 }}</span>
                      <span>明文口令：{{ chk.plaintextCount ?? 0 }}</span>
                      <span>裸 MD5：{{ chk.weakMd5Count ?? 0 }}</span>
                      <span>强哈希：{{ chk.strongHashCount ?? 0 }}</span>
                    </div>
                    <div v-if="chk.algorithmsDetected?.length" class="compliant-badge-list">
                      <el-tag
                        v-for="alg in chk.algorithmsDetected"
                        :key="alg"
                        size="small"
                        type="success"
                        effect="plain"
                      >
                        {{ alg }}
                      </el-tag>
                    </div>
                    <p v-if="chk.detail || chk.evidence" class="db-check-detail">
                      {{ chk.detail || chk.evidence }}
                    </p>
                  </div>
                </div>
                <div v-else class="text-muted">
                  未连接只读业务库或本次扫描未触发口令摘要抽样核验
                </div>
              </div>
            </div>

            <!-- 运行时 PII 与无权限原始单价暴露扫描表 -->
            <div class="sub-panel">
              <div class="sub-heading-row">
                <h3 class="sub-heading">
                  运行时 PII 个人信息与敏感单价脱敏红线扫描 ({{ piiLeakRows.length }})
                </h3>
                <span class="text-muted">覆盖明文 11 位手机号、身份证号、银行卡号、口令字段与无权限原始单价</span>
              </div>
              <el-table v-if="piiLeakRows.length > 0" :data="piiLeakRows" stripe border size="small">
                <el-table-column label="受检接口" min-width="210" show-overflow-tooltip>
                  <template #default="{ row }"><span class="mono-text">{{ row.endpoint }}</span></template>
                </el-table-column>
                <el-table-column label="访问角色" width="130">
                  <template #default="{ row }"><span class="mono-text">{{ row.actorRole }}</span></template>
                </el-table-column>
                <el-table-column label="敏感字段 / 类型" width="180" show-overflow-tooltip>
                  <template #default="{ row }"><strong>{{ row.fieldType }}</strong></template>
                </el-table-column>
                <el-table-column label="严重度" width="95">
                  <template #default="{ row }">
                    <span class="aqa-pill" :class="getSeverityMeta(row.severity).pillClass">
                      {{ getSeverityMeta(row.severity).label }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="结论" width="95">
                  <template #default="{ row }">
                    <span class="aqa-pill" :class="getSecurityVerdictMeta(row.status).pillClass">
                      {{ row.status }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="脱敏证据片段" min-width="250" show-overflow-tooltip>
                  <template #default="{ row }"><span class="mono-text">{{ row.snippet }}</span></template>
                </el-table-column>
              </el-table>
              <el-empty v-else :image-size="48" description="当前未检出运行时 PII 或敏感单价明文泄露" />
            </div>
          </el-tab-pane>

          <!-- =============================================================== -->
          <!-- Tab 4: 公司内部规范库（14 条内置基线 + 自由扩展配置）              -->
          <!-- =============================================================== -->
          <el-tab-pane name="rules">
            <template #label>
              <span class="tab-label">
                <el-icon><Setting /></el-icon>
                公司内部规范库 ({{ rules.length }})
              </span>
            </template>

            <div class="rules-toolbar">
              <div class="filter-bar-inline">
                <el-input
                  v-model="ruleKeyword"
                  placeholder="搜索规范编码、名称或条款出处..."
                  :prefix-icon="Search"
                  style="width: 230px"
                  clearable
                />
                <el-select v-model="ruleDomainFilter" style="width: 155px">
                  <el-option label="全部领域" value="ALL" />
                  <el-option
                    v-for="d in SECURITY_DOMAIN_DEFINITIONS"
                    :key="d.value"
                    :label="d.label"
                    :value="d.value"
                  />
                </el-select>
                <el-select v-model="ruleKindFilter" style="width: 210px">
                  <el-option label="全部检测引擎类型" value="ALL" />
                  <el-option
                    v-for="k in SECURITY_CHECK_KIND_DEFINITIONS"
                    :key="k.value"
                    :label="k.label"
                    :value="k.value"
                  />
                </el-select>
                <span class="text-muted tabular-nums">
                  内置基线 {{ ruleStats.builtIn }} 条 · 企业自定义 {{ ruleStats.custom }} 条 · 已启用 {{ ruleStats.enabled }} 条
                </span>
              </div>

              <el-button type="primary" :icon="Plus" @click="openCreateRuleDialog">
                新增公司内部规范
              </el-button>
            </div>

            <el-table
              v-if="filteredRules.length > 0"
              :data="filteredRules"
              stripe
              border
              style="width: 100%"
            >
              <el-table-column label="规范编码与名称" min-width="250">
                <template #default="{ row }">
                  <div class="finding-rule-cell">
                    <div class="rule-title-row">
                      <span class="mono-text rule-code-text">{{ row.code }}</span>
                      <span
                        class="aqa-pill"
                        :class="row.builtIn ? 'aqa-pill--info' : 'aqa-pill--purple'"
                      >
                        {{ row.builtIn ? '内置基线' : '自定义规范' }}
                      </span>
                    </div>
                    <strong>{{ row.name }}</strong>
                    <span v-if="row.description" class="text-muted">{{ row.description }}</span>
                  </div>
                </template>
              </el-table-column>
              <el-table-column label="领域" width="140">
                <template #default="{ row }">
                  <el-tag size="small" effect="plain">{{ getSecurityDomainLabel(row.domain) }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="检测引擎" width="185" show-overflow-tooltip>
                <template #default="{ row }">
                  <span class="mono-text">{{ row.checkKind }}</span>
                </template>
              </el-table-column>
              <el-table-column label="严重度" width="96">
                <template #default="{ row }">
                  <span class="aqa-pill" :class="getSeverityMeta(row.severity).pillClass">
                    {{ getSeverityMeta(row.severity).label }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="条款出处" min-width="170" show-overflow-tooltip>
                <template #default="{ row }">
                  <span>{{ row.standardRef || '-' }}</span>
                </template>
              </el-table-column>
              <el-table-column label="启用" width="84" align="center">
                <template #default="{ row }">
                  <el-switch
                    v-model="row.enabled"
                    :loading="Boolean(togglingRuleIds[row.id])"
                    @change="(val: string | number | boolean) => handleToggleRuleEnabled(row, Boolean(val))"
                  />
                </template>
              </el-table-column>
              <el-table-column label="操作" width="145" fixed="right">
                <template #default="{ row }">
                  <div class="table-actions">
                    <el-button link type="primary" :icon="Edit" @click="openEditRuleDialog(row)">
                      编辑
                    </el-button>
                    <el-button
                      v-if="!row.builtIn"
                      link
                      type="danger"
                      :icon="Delete"
                      @click="handleDeleteRule(row)"
                    >
                      删除
                    </el-button>
                  </div>
                </template>
              </el-table-column>
            </el-table>
            <el-empty v-else description="暂无符合筛选条件的企业安全与合规规范" />
          </el-tab-pane>
        </el-tabs>
      </div>
    </template>

    <!-- 新增 / 编辑公司内部规范弹窗 -->
    <el-dialog
      v-model="ruleDialogOpen"
      :title="ruleDialogMode === 'create' ? '新增公司内部规范' : `编辑公司内部规范 · ${ruleForm.code}`"
      width="780px"
      destroy-on-close
    >
      <div v-if="ruleDialogMode === 'create'" class="preset-bar">
        <span class="text-muted">快捷规范模板：</span>
        <el-button size="small" plain @click="applyRulePreset('CODE_REGEX')">
          填入源码正则扫描示例
        </el-button>
        <el-button size="small" plain @click="applyRulePreset('SQL_SCHEMA')">
          填入 SQL DDL 规范示例
        </el-button>
        <el-button size="small" plain @click="applyRulePreset('HTTP_HEADER_RUNTIME')">
          填入接口响应头断言示例
        </el-button>
      </div>

      <el-form label-position="top" class="rule-form">
        <div class="form-grid-2">
          <el-form-item label="规范编码 (唯一标识)" required>
            <el-input
              v-model="ruleForm.code"
              :disabled="ruleDialogMode === 'edit'"
              placeholder="例如：CORP-SEC-101"
            />
          </el-form-item>
          <el-form-item label="规范名称" required>
            <el-input v-model="ruleForm.name" placeholder="例如：禁止源码明文输出用户口令或 Secret" />
          </el-form-item>
        </div>

        <div class="form-grid-3">
          <el-form-item label="所属安全领域" required>
            <el-select v-model="ruleForm.domain" style="width: 100%">
              <el-option
                v-for="d in SECURITY_DOMAIN_DEFINITIONS"
                :key="d.value"
                :label="d.label"
                :value="d.value"
              />
            </el-select>
          </el-form-item>
          <el-form-item label="检测引擎类型" required>
            <el-select v-model="ruleForm.checkKind" style="width: 100%">
              <el-option
                v-for="k in SECURITY_CHECK_KIND_DEFINITIONS"
                :key="k.value"
                :label="k.label"
                :value="k.value"
              />
            </el-select>
          </el-form-item>
          <el-form-item label="严重度等级" required>
            <el-select v-model="ruleForm.severity" style="width: 100%">
              <el-option
                v-for="s in SECURITY_SEVERITY_OPTIONS"
                :key="s.value"
                :label="s.label"
                :value="s.value"
              />
            </el-select>
          </el-form-item>
        </div>

        <div class="form-grid-2">
          <el-form-item label="企业 / 行业规范条款出处 (standardRef)">
            <el-input
              v-model="ruleForm.standardRef"
              placeholder="例如：公司数据安全加解密规范 §3.2"
            />
          </el-form-item>
          <el-form-item label="立即启用该规范">
            <el-switch v-model="ruleForm.enabled" active-text="启用审计" inactive-text="暂不启用" />
          </el-form-item>
        </div>

        <el-form-item label="规范说明与合规背景">
          <el-input
            v-model="ruleForm.description"
            type="textarea"
            :rows="2"
            placeholder="说明该企业内部规范的适用范围、风险影响与判定准则..."
          />
        </el-form-item>

        <!-- 按检测引擎类型动态展示的可视化配置助手 -->
        <div class="config-helper-box">
          <div class="sub-heading-row">
            <span class="helper-title">
              检测参数可视化配置助手（{{ getSecurityCheckKindLabel(ruleForm.checkKind) }}）
            </span>
            <el-button size="small" type="primary" plain @click="applyHelperToConfigJson">
              同步生成 configJson
            </el-button>
          </div>

          <div v-if="ruleForm.checkKind === 'CODE_REGEX'" class="form-grid-3">
            <el-input v-model="configHelper.regexPattern" placeholder="违规/必含正则表达式" />
            <el-input v-model="configHelper.fileExtensions" placeholder="后缀列表，如 .java,.ts,.xml" />
            <el-select v-model="configHelper.regexMode">
              <el-option label="命中即违规 (FORBID_MATCH)" value="FORBID_MATCH" />
              <el-option label="缺失即违规 (REQUIRE_MATCH)" value="REQUIRE_MATCH" />
            </el-select>
          </div>

          <div v-else-if="ruleForm.checkKind === 'SQL_SCHEMA'" class="form-grid-2">
            <el-input v-model="configHelper.sqlPattern" placeholder="禁止 SQL DDL 正则，如 FOREIGN\\s+KEY" />
            <el-input value=".sql" disabled />
          </div>

          <div v-else-if="ruleForm.checkKind === 'HTTP_HEADER_RUNTIME'" class="form-grid-2">
            <el-input v-model="configHelper.httpEndpoint" placeholder="接口路径，如 /api/v1/health" />
            <el-input v-model="configHelper.requiredHeaders" placeholder="必含安全响应头（逗号分隔）" />
            <el-input v-model="configHelper.expectedStatuses" placeholder="期望状态码，如 401,403" />
            <el-input v-model="configHelper.forbiddenBodyPattern" placeholder="禁止响应体正则" />
          </div>

          <div v-else-if="ruleForm.checkKind === 'PII_SCAN'">
            <el-input
              v-model="configHelper.piiFields"
              placeholder="敏感字段清单（逗号分隔），如 phone,idCard,passwordHash,dailyRate"
            />
          </div>

          <div v-else-if="ruleForm.checkKind === 'CRYPTO_STATIC'">
            <el-input
              v-model="configHelper.weakCryptoPatterns"
              placeholder="禁止弱加密正则，如 AES/ECB|DES|MD5|RC4"
            />
          </div>

          <div v-else-if="ruleForm.checkKind === 'RBAC_MATRIX'" class="form-grid-2">
            <el-input v-model="configHelper.rbacRoles" placeholder="受限低权限角色，如 viewer,employee" />
            <el-input v-model="configHelper.rbacEndpoints" placeholder="禁止访问接口列表（逗号分隔）" />
          </div>

          <div v-else class="text-muted">
            请直接编辑下方 configJson 载荷以配置自定义引擎参数。
          </div>
        </div>

        <el-form-item label="引擎配置载荷 (configJson)" required>
          <el-input
            v-model="configJsonText"
            type="textarea"
            :rows="5"
            class="mono-textarea"
            placeholder='{ "pattern": "...", "fileExtensions": [".java", ".ts"] }'
          />
          <div v-if="configJsonError" class="json-error-msg">{{ configJsonError }}</div>
        </el-form-item>

        <el-form-item label="研发修复建议 (remediation)">
          <el-input
            v-model="ruleForm.remediation"
            type="textarea"
            :rows="2"
            placeholder="提供具体可执行的工程改造建议（如升级至 SM4-GCM / PBKDF2 或统一网关拦截）..."
          />
        </el-form-item>
      </el-form>

      <template #footer>
        <el-button @click="ruleDialogOpen = false">取消</el-button>
        <el-button type="primary" :loading="savingRule" @click="handleSaveRule">
          {{ ruleDialogMode === 'create' ? '创建公司内部规范' : '保存规范变更' }}
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
/* -------------------------------------------------------------------------- */
/* 1. 顶部安全审计操作栏与批次切换条                                             */
/* -------------------------------------------------------------------------- */

.audit-action-bar {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.action-bar-top,
.action-bar-bottom {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
}

.action-bar-bottom {
  padding-top: 12px;
  border-top: 1px solid var(--aqa-border);
}

.pillar-selector-wrap,
.run-selector-wrap,
.verdict-inline-strip {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}

.pillar-checkbox-group {
  display: inline-flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
}

.bar-label {
  font-size: 13px;
  font-weight: 600;
  color: var(--aqa-ink-secondary);
  white-space: nowrap;
}

.run-option-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.score-badge {
  font-size: 13px;
  color: var(--aqa-ink-primary);
}

.score-badge strong {
  font-size: 16px;
  color: var(--aqa-primary);
}

/* -------------------------------------------------------------------------- */
/* 2. 通用标签、KPI 与次级面板布局                                               */
/* -------------------------------------------------------------------------- */

.tab-label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.kpi-unit {
  font-size: 14px;
  font-weight: 500;
  color: var(--aqa-ink-muted);
}

.text-success {
  color: var(--aqa-success);
}

.text-danger {
  color: var(--aqa-danger);
}

.text-muted {
  color: var(--aqa-ink-muted);
  font-size: 12px;
}

/* 总览双图区：左侧 360px 仪表盘 + 右侧 6 领域柱图 */
.overview-chart-grid {
  display: grid;
  grid-template-columns: 360px minmax(0, 1fr);
  gap: 16px;
}

@media (max-width: 1120px) {
  .overview-chart-grid {
    grid-template-columns: 1fr;
  }
}

.sub-panel {
  border: 1px solid var(--aqa-border);
  border-radius: var(--aqa-radius-md);
  padding: 14px 16px;
  background: var(--aqa-bg-subtle);
}

.sub-heading-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}

.sub-heading {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--aqa-ink-primary);
}

.severity-strip {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 4px;
}

/* -------------------------------------------------------------------------- */
/* 3. 表格筛选栏、发现详情列、越权矩阵与加解密专项样式                             */
/* -------------------------------------------------------------------------- */

.filter-bar-inline {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.finding-rule-cell,
.finding-evidence-cell {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.rule-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.rule-code-text {
  font-weight: 600;
  color: var(--aqa-primary);
}

.evidence-title {
  font-size: 13px;
  font-weight: 500;
  color: var(--aqa-ink-primary);
}

.location-text {
  color: var(--aqa-info);
  word-break: break-all;
}

.evidence-snippet {
  font-size: 12px;
  color: var(--aqa-ink-secondary);
  white-space: pre-wrap;
  word-break: break-word;
}

.status-compare-cell {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 12px;
}

/* 正向合规算法徽章列表 */
.compliant-badge-list {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.compliant-chip {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 7px 12px;
  border-radius: var(--aqa-radius-sm);
  border: 1px solid var(--aqa-success-border);
  background: var(--aqa-success-bg);
}

/* 只读数据库口令核验卡片 */
.db-check-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.db-check-card {
  padding: 10px 12px;
  border-radius: var(--aqa-radius-sm);
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-surface);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.db-check-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.db-check-metrics {
  display: flex;
  gap: 14px;
  flex-wrap: wrap;
  font-size: 12px;
  color: var(--aqa-ink-secondary);
}

.db-check-detail {
  margin: 0;
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

/* -------------------------------------------------------------------------- */
/* 4. 公司内部规范库工具条与新建/编辑弹窗表单样式                                  */
/* -------------------------------------------------------------------------- */

.rules-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 14px;
}

.table-actions {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.preset-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 14px;
  padding: 10px 12px;
  border-radius: var(--aqa-radius-sm);
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-subtle);
}

.rule-form {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.form-grid-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

.form-grid-3 {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

@media (max-width: 720px) {
  .form-grid-2,
  .form-grid-3 {
    grid-template-columns: 1fr;
  }
}

.config-helper-box {
  padding: 12px 14px;
  margin-bottom: 14px;
  border-radius: var(--aqa-radius-sm);
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-subtle);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.helper-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--aqa-ink-secondary);
}

.mono-textarea :deep(textarea) {
  font-family: var(--aqa-font-mono);
  font-size: 12px;
}

.json-error-msg {
  margin-top: 4px;
  font-size: 12px;
  color: var(--aqa-danger);
}
</style>

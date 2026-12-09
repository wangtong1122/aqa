<script setup lang="ts">
/**
 * @fileoverview 缺陷证据链与分诊治理中心视图 (Module 8: Defect Evidence Chain & Triage Center)
 * Defect Evidence Chain, Triage Workflow, Live Re-Verify & Homologous Scan View.
 *
 * 完整承载 18 字段端到端缺陷证据链、历史缺陷记忆库与防复发闭环治理能力：
 * 1. 历史缺陷防复发闭环统计条：聚合展示总历史缺陷、AI vs 人工录入数、永久回归守护用例、活跃防复发模式与同类风险探测数；
 * 2. 人工录入与批量导入历史缺陷：支持单条录入（自动沉淀 DefectPattern + 编译 REG_* 回归用例 + 触发 HOM_* 同类扫描）与 JSON/YAML 批量导入；
 * 3. 缺陷台账：多维检索（关键词/来源/严重度/流转状态/10 类分类）+ 去重发生次数 (`occurrenceCount`) 与来源标签；
 * 4. 交互式缺陷分诊与流转面板：支持在线变更 `status` / `severity` / `assignee` / `triageNote` (`PATCH /api/v1/defects/:defectId`)；
 * 5. 一键复现与回归验证 + 全项目同类风险扫描 + 18 字段证据链展板（含影响模块、历史报告人与防复发护栏规则）。
 */

import { computed, reactive, ref, watch } from 'vue';
import { useRouter } from 'vue-router';
import { ElMessage } from 'element-plus';
import {
  Check,
  CircleCheckFilled,
  Collection,
  CopyDocument,
  Document,
  Edit,
  Files,
  Picture,
  Plus,
  Refresh,
  Search,
  Upload,
  VideoPlay,
  WarningFilled,
} from '@element-plus/icons-vue';
import type { EChartsOption } from 'echarts';
import { api } from '@/api/client';
import { useProjectStore } from '@/stores/project';
import EChartBox from '@/components/EChartBox.vue';
import EmptyProjectBanner from '@/components/EmptyProjectBanner.vue';
import type {
  BatchImportDefectsResult,
  DefectItem,
  DefectReverifyResult,
  EvidenceItem,
  HistoricalDefectPreventionSummary,
  HomologousScanResult,
  ManualHistoricalDefectPayload,
} from '@/types/domain';
import {
  DEFECT_CATEGORY_DEFINITIONS,
  extractDefectOccurrenceCount,
  extractDefectTriageMeta,
  formatDateTime,
  formatPercent,
  formatScore,
  getDefectCategoryLabel,
  getDefectSourceMeta,
  getDefectStatusMeta,
  getOracleLayerLabel,
  getSeverityMeta,
  getVerdictMeta,
  safeJsonStringify,
} from '@/utils/format';
import {
  BATCH_IMPORT_JSON_TEMPLATE,
  BATCH_IMPORT_YAML_TEMPLATE,
  DEFECT_STATUS_OPTIONS,
  MANUAL_DEFECT_STATUS_OPTIONS,
  normalizeHomologousTargets as parseHomologousTargets,
  parseDefectApiTraces,
  parseDefectDbDiffRows,
  parseDefectRawSteps,
  parseDefectSuspectedCode,
  SEVERITY_OPTIONS,
  SOURCE_FILTER_OPTIONS,
  TRIAGE_STATUS_OPTIONS,
} from '@/utils/defect-helpers';

// -----------------------------------------------------------------------------
// 1. Reactive State: List Filters, Historical Memory Dialogs & Evidence Drawer
//    (列表检索条件、历史缺陷录入/批量导入弹窗、证据链抽屉、分诊、复现与同类扫描状态)
// -----------------------------------------------------------------------------

const router = useRouter();
const projectStore = useProjectStore();

const loading = ref(false);
const defects = ref<DefectItem[]>([]);

/** 历史缺陷防复发闭环统计概览状态 (`GET /defects/prevention-summary`) */
const preventionLoading = ref(false);
const preventionSummary = ref<HistoricalDefectPreventionSummary | null>(null);

const keyword = ref('');
const sourceFilter = ref('ALL');
const severityFilter = ref('ALL');
const statusFilter = ref('ALL');
const categoryFilter = ref('ALL');

/** 人工录入历史缺陷弹窗与表单状态 */
const manualDialogOpen = ref(false);
const submittingManual = ref(false);
const manualForm = reactive({
  title: '',
  category: 'BUSINESS_RULE_VIOLATION',
  severity: 'HIGH',
  status: 'FIXED',
  reportedBy: '',
  occurredAt: '',
  affectedModule: '',
  affectedEndpoint: '',
  expectedBehavior: '',
  actualBehavior: '',
  rootCause: '',
  preventionRule: '',
  reproDslYaml: '',
  autoGenerateRegression: true,
  autoCreatePattern: true,
  autoHomologousScan: true,
});

/** 批量导入历史缺陷弹窗状态 */
const importDialogOpen = ref(false);
const importingBatch = ref(false);
const importFormat = ref<'json' | 'yaml'>('json');
const importContent = ref('');
const importDefaultReporter = ref('');
const importResult = ref<BatchImportDefectsResult | null>(null);

/** 18 字段证据链抽屉开关与当前详情对象 */
const drawerOpen = ref(false);
const drawerLoading = ref(false);
const activeDefect = ref<DefectItem | null>(null);

/** 交互式分诊与流转表单状态 */
const savingTriage = ref(false);
const triageForm = reactive({
  status: 'OPEN',
  severity: 'HIGH',
  assignee: '',
  triageNote: '',
});

/** 一键复现 / 回归验证实时结果状态 */
const reverifying = ref(false);
const reverifyResult = ref<DefectReverifyResult | null>(null);

/** 全项目同类风险扫描实时结果状态 */
const scanningHomologous = ref(false);
const homologousResult = ref<HomologousScanResult | null>(null);

// -----------------------------------------------------------------------------
// 3. Computed Metrics & Evidence Chain Extractors (KPI 与 18 字段证据链解析)
// -----------------------------------------------------------------------------

/** 顶部 KPI 汇总（总数、P0/P1、未关闭、已沉淀回归、去重累计命中） */
const stats = computed(() => {
  const list = defects.value;
  return {
    total: list.length,
    critical: list.filter((d) => d.severity === 'CRITICAL').length,
    high: list.filter((d) => d.severity === 'HIGH').length,
    open: list.filter((d) => ['OPEN', 'TRIAGED', 'CONFIRMED', 'IN_PROGRESS'].includes(d.status)).length,
    withRegression: list.filter((d) => Boolean(d.regressionTestCaseId)).length,
    repeatedCount: list.filter((d) => extractDefectOccurrenceCount(d) > 1).length,
  };
});

/** 历史缺陷防复发闭环统计条归一化数据（服务端聚合优先，缺省时前端平滑降级估算） */
const preventionMetrics = computed(() => {
  const s = preventionSummary.value;
  if (s) {
    return {
      totalHistoricalDefects: Number(s.totalHistoricalDefects ?? 0),
      autoDefects: Number(s.autoDefects ?? 0),
      manualDefects: Number(s.manualDefects ?? 0),
      importedDefects: Number(s.importedDefects ?? 0),
      activePatterns: Number(s.activePatterns ?? 0),
      manualPatterns: Number(s.manualPatterns ?? 0),
      regressionCasesCount: Number(s.regressionCasesCount ?? 0),
      regressionVerifiedPassRate: Number(s.regressionVerifiedPassRate ?? 0),
      homologousCasesCount: Number(s.homologousCasesCount ?? 0),
    };
  }
  const list = defects.value;
  const autoDefects = list.filter((d) => (d.source || 'AUTO').toUpperCase() === 'AUTO').length;
  const manualDefects = list.filter((d) => (d.source || '').toUpperCase() === 'MANUAL').length;
  const importedDefects = list.filter((d) => (d.source || '').toUpperCase() === 'IMPORTED').length;
  return {
    totalHistoricalDefects: list.length,
    autoDefects,
    manualDefects,
    importedDefects,
    activePatterns: 0,
    manualPatterns: 0,
    regressionCasesCount: list.filter((d) => Boolean(d.regressionTestCaseId)).length,
    regressionVerifiedPassRate: 0,
    homologousCasesCount: 0,
  };
});

/** 应用多维过滤条件后的缺陷台账（包含来源、严重度、状态、分类与关键词） */
const filteredDefects = computed(() => {
  const kw = keyword.value.trim().toLowerCase();
  return defects.value.filter((d) => {
    const src = (d.source || 'AUTO').toUpperCase();
    if (sourceFilter.value !== 'ALL' && src !== sourceFilter.value) return false;
    if (severityFilter.value !== 'ALL' && d.severity !== severityFilter.value) return false;
    if (statusFilter.value !== 'ALL' && d.status !== statusFilter.value) return false;
    if (categoryFilter.value !== 'ALL' && d.category !== categoryFilter.value) return false;
    if (kw) {
      const hay = `${d.fingerprint} ${d.title} ${d.description ?? ''} ${d.rootCause ?? ''} ${d.affectedModule ?? ''} ${d.preventionRule ?? ''}`.toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });
});

/** 当前打开缺陷的发生次数与分诊历史元数据 */
const activeOccurrenceCount = computed(() => extractDefectOccurrenceCount(activeDefect.value));
const activeTriageMeta = computed(() => extractDefectTriageMeta(activeDefect.value));

/** 解析原始失败操作步骤序列 */
const rawStepsList = computed(() => parseDefectRawSteps(activeDefect.value));

/** 解析内联 Playwright 现场截图画廊 */
const screenshotGallery = computed<Array<{ id: string; url: string; label: string }>>(() => {
  const d = activeDefect.value;
  if (!d) return [];
  const items: Array<{ id: string; url: string; label: string }> = [];
  const seen = new Set<string>();

  for (const ev of (d.evidences ?? []) as EvidenceItem[]) {
    const kind = (ev.kind || '').toUpperCase();
    const mime = (ev.mimeType || '').toLowerCase();
    if (mime.startsWith('image/') || kind.includes('SCREENSHOT') || kind.includes('IMAGE')) {
      const url = api.getEvidenceFileUrl(ev.id);
      seen.add(url);
      items.push({ id: ev.id, url, label: ev.summary || ev.kind });
    }
  }

  if (d.screenshotUri && d.screenshotUri.startsWith('/api/') && !seen.has(d.screenshotUri)) {
    items.push({ id: 'primary-screenshot', url: d.screenshotUri, label: '主失败现场截图' });
  }
  return items;
});

/** 解析 API 请求/响应链路追踪列表 */
const apiTraces = computed(() => parseDefectApiTraces(activeDefect.value));

/** 解析数据库行级 Before/After Diff 变更记录 */
const dbDiffRows = computed(() => parseDefectDbDiffRows(activeDefect.value));

/** 解析知识图谱疑似源码文件与符号定位列表 */
const suspectedCodeList = computed(() => parseDefectSuspectedCode(activeDefect.value));

/** 解析受影响的角色/租户清单 */
const affectedActors = computed<string[]>(() => {
  const raw = activeDefect.value?.affectedActorsJson;
  if (!raw) return [];
  if (Array.isArray(raw)) return raw.map((x) => (typeof x === 'string' ? x : safeJsonStringify(x, 0)));
  return [safeJsonStringify(raw, 0)];
});

/** 规范化全项目同类风险扫描命中的目标节点列表 */
const normalizedHomologousTargets = computed(() =>
  parseHomologousTargets(homologousResult.value?.targets)
);

/** 根因定位置信度半圆仪表盘 ECharts 配置 */
const confidenceGaugeOption = computed<EChartsOption>(() => {
  const rawConf = Number(activeDefect.value?.confidence ?? 0);
  const score = rawConf <= 1 ? Math.round(rawConf * 100) : Math.round(rawConf);
  return {
    series: [
      {
        type: 'gauge',
        startAngle: 200,
        endAngle: -20,
        min: 0,
        max: 100,
        radius: '92%',
        center: ['50%', '62%'],
        progress: {
          show: true,
          width: 12,
          itemStyle: {
            color: score >= 80 ? '#15803d' : score >= 50 ? '#2563eb' : '#d97706',
          },
        },
        axisLine: {
          lineStyle: { width: 12, color: [[1, '#e2e8f0']] },
        },
        pointer: { show: false },
        axisTick: { show: false },
        splitLine: { show: false },
        axisLabel: { show: false },
        title: {
          offsetCenter: [0, '26%'],
          fontSize: 12,
          color: '#526071',
        },
        detail: {
          valueAnimation: true,
          offsetCenter: [0, '-4%'],
          fontSize: 24,
          fontWeight: 700,
          color: '#0f172a',
          formatter: '{value}%',
        },
        data: [{ value: score, name: '根因定位置信度' }],
      },
    ],
  };
});

// -----------------------------------------------------------------------------
// 4. Interactive Actions: Open Drawer, Triage PATCH, Reverify & Homologous Scan
//    (证据链抽屉加载、分诊状态保存、一键复现验证与全项目同类扫描)
// -----------------------------------------------------------------------------

/**
 * 将当前激活缺陷同步到分诊编辑表单。
 * Syncs the interactive triage form fields from the selected defect record.
 */
function syncTriageFormFromDefect(defect: DefectItem | null) {
  if (!defect) return;
  const meta = extractDefectTriageMeta(defect);
  triageForm.status = defect.status || 'OPEN';
  triageForm.severity = defect.severity || 'HIGH';
  triageForm.assignee = meta.assignee;
  triageForm.triageNote = meta.triageNote;
}

/**
 * 打开 18 字段证据链抽屉并向后端拉取完整详情。
 * Opens the 18-field evidence drawer and fetches complete defect evidence from the API.
 */
async function openDefectDrawer(defect: DefectItem) {
  activeDefect.value = defect;
  syncTriageFormFromDefect(defect);
  reverifyResult.value = null;
  homologousResult.value = null;
  drawerOpen.value = true;
  drawerLoading.value = true;
  try {
    const full = await api.getDefect(defect.id);
    activeDefect.value = full;
    syncTriageFormFromDefect(full);
  } catch (err: unknown) {
    ElMessage.warning(err instanceof Error ? err.message : '拉取完整证据链失败，显示列表摘要');
  } finally {
    drawerLoading.value = false;
  }
}

/**
 * 提交分诊状态与严重度变更 (`PATCH /api/v1/defects/:defectId`) 并同步刷新台账。
 * Persists defect triage changes (status, severity, assignee, note) via PATCH API.
 */
async function handleSaveTriage() {
  const defect = activeDefect.value;
  if (!defect) return;
  savingTriage.value = true;
  try {
    const updated = await api.updateDefect(defect.id, {
      status: triageForm.status,
      severity: triageForm.severity,
      assignee: triageForm.assignee.trim() || undefined,
      triageNote: triageForm.triageNote.trim() || undefined,
    });
    activeDefect.value = { ...defect, ...updated };
    syncTriageFormFromDefect(activeDefect.value);
    const idx = defects.value.findIndex((item) => item.id === defect.id);
    if (idx >= 0) {
      defects.value[idx] = { ...defects.value[idx], ...updated };
    }
    ElMessage.success(`缺陷分诊状态已保存（${updated.status} · ${updated.severity}）`);
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '保存缺陷分诊状态失败');
  } finally {
    savingTriage.value = false;
  }
}

/**
 * 采纳复现验证返回的系统建议状态并填充至分诊表单。
 * Applies `autoSuggestedStatus` returned by `reverifyDefect` into the triage form.
 */
function applySuggestedStatus(status: string) {
  triageForm.status = status;
  if (!triageForm.triageNote.trim()) {
    triageForm.triageNote = `一键回归复现验证完成，系统建议流转为 ${status}`;
  }
  ElMessage.info(`已填充建议状态 ${status}，点击「保存分诊状态」即可落库`);
}

/**
 * 执行一键复现 / 回归验证 (`POST /api/v1/defects/:defectId/reverify`)。
 * Triggers live re-verification of the defect's regression test case or shrunk repro DSL.
 */
async function handleReverifyDefect() {
  const defect = activeDefect.value;
  if (!defect) return;
  reverifying.value = true;
  reverifyResult.value = null;
  try {
    const res = await api.reverifyDefect(defect.id);
    reverifyResult.value = res;
    if (res.defect) {
      activeDefect.value = { ...defect, ...res.defect };
      const idx = defects.value.findIndex((item) => item.id === defect.id);
      if (idx >= 0) {
        defects.value[idx] = { ...defects.value[idx], ...res.defect };
      }
    }
    ElMessage.success(
      res.passed
        ? `回归验证通过 (${res.verdict})，缺陷可能已修复`
        : `复现验证完成 (${res.verdict})，问题仍可复现`
    );
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '一键复现/回归验证执行失败');
  } finally {
    reverifying.value = false;
  }
}

/**
 * 基于当前缺陷分类触发全项目同类风险扫描 (`POST /api/v1/projects/:id/defects/homologous-scan`)。
 * Scans the whole project for homologous risk nodes matching this defect's category.
 */
async function handleHomologousScan() {
  const projectId = projectStore.currentProjectId;
  const defect = activeDefect.value;
  if (!projectId || !defect) return;
  scanningHomologous.value = true;
  homologousResult.value = null;
  try {
    const res = await api.scanHomologousDefects(projectId, {
      category: defect.category,
    });
    homologousResult.value = res;
    ElMessage.success(
      `同类风险扫描完成：发现 ${res.targets?.length ?? 0} 个潜在同类目标，生成 ${res.generatedCount ?? 0} 条风险探测用例`
    );
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '全项目同类风险扫描失败');
  } finally {
    scanningHomologous.value = false;
  }
}

/** 复制任意文本片段到系统剪贴板 */
async function copyText(text: string | null | undefined) {
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    ElMessage.success('已复制');
  } catch {
    ElMessage.info('请手动复制');
  }
}

/** 打开「人工录入历史缺陷」结构化弹窗并重置表单 */
function openManualDefectDialog() {
  manualForm.title = '';
  manualForm.category = 'BUSINESS_RULE_VIOLATION';
  manualForm.severity = 'HIGH';
  manualForm.status = 'FIXED';
  manualForm.reportedBy = '';
  manualForm.occurredAt = '';
  manualForm.affectedModule = '';
  manualForm.affectedEndpoint = '';
  manualForm.expectedBehavior = '';
  manualForm.actualBehavior = '';
  manualForm.rootCause = '';
  manualForm.preventionRule = '';
  manualForm.reproDslYaml = '';
  manualForm.autoGenerateRegression = true;
  manualForm.autoCreatePattern = true;
  manualForm.autoHomologousScan = true;
  manualDialogOpen.value = true;
}

/**
 * 提交人工录入历史缺陷 (`POST /api/v1/projects/:id/defects`)，触发防复发三步闭环。
 * Submits a manually authored historical defect and triggers pattern/regression/homologous automation.
 */
async function handleSubmitManualDefect() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) return;
  if (
    !manualForm.title.trim() ||
    !manualForm.expectedBehavior.trim() ||
    !manualForm.actualBehavior.trim() ||
    !manualForm.rootCause.trim() ||
    !manualForm.preventionRule.trim()
  ) {
    ElMessage.warning('请完整填写缺陷标题、预期行为、实际故障、根因复盘与防复发规则');
    return;
  }

  submittingManual.value = true;
  try {
    const endpoint = manualForm.affectedEndpoint.trim() || undefined;
    const dsl = manualForm.reproDslYaml.trim() || undefined;
    const payload: ManualHistoricalDefectPayload = {
      title: manualForm.title.trim(),
      category: manualForm.category,
      severity: manualForm.severity,
      status: manualForm.status,
      source: 'MANUAL',
      affectedModule: manualForm.affectedModule.trim() || undefined,
      affectedEndpoint: endpoint,
      apiEndpoint: endpoint,
      expectedBehavior: manualForm.expectedBehavior.trim(),
      actualBehavior: manualForm.actualBehavior.trim(),
      rootCause: manualForm.rootCause.trim(),
      preventionRule: manualForm.preventionRule.trim(),
      reportedBy: manualForm.reportedBy.trim() || undefined,
      occurredAt: manualForm.occurredAt.trim() || undefined,
      reproDslYaml: dsl,
      shrunkReproDsl: dsl,
      autoGenerateRegression: manualForm.autoGenerateRegression,
      autoCreatePattern: manualForm.autoCreatePattern,
      autoLearnPattern: manualForm.autoCreatePattern,
      autoHomologousScan: manualForm.autoHomologousScan,
    };

    const res = await api.createManualDefect(projectId, payload);
    const extras: string[] = [];
    if (res.defectPattern) extras.push(`模式 ${res.defectPattern.name}`);
    if (res.regressionTestCase) extras.push(`回归用例 ${res.regressionTestCase.code}`);
    if ((res.homologousCases?.length ?? 0) > 0) {
      extras.push(`同类探测 ${res.homologousCases?.length} 条`);
    }
    ElMessage.success(
      res.deduplicated
        ? `命中已有历史缺陷指纹并合并更新${extras.length ? `（${extras.join(' · ')}）` : ''}`
        : `历史缺陷已入库防复发闭环${extras.length ? `：${extras.join(' · ')}` : ''}`
    );
    manualDialogOpen.value = false;
    await loadAll();
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '录入历史缺陷失败');
  } finally {
    submittingManual.value = false;
  }
}

/** 打开「批量导入历史缺陷」弹窗 */
function openBatchImportDialog() {
  importResult.value = null;
  importDialogOpen.value = true;
}

/** 按当前选择的格式（JSON 或 YAML）填入历史缺陷批量导入示例模板 */
function fillImportTemplate() {
  importContent.value =
    importFormat.value === 'yaml' ? BATCH_IMPORT_YAML_TEMPLATE : BATCH_IMPORT_JSON_TEMPLATE;
  importResult.value = null;
}

/**
 * 提交批量导入历史缺陷 (`POST /api/v1/projects/:id/defects/import`)。
 * Submits JSON or YAML historical defect batch content into the prevention closed loop.
 */
async function handleBatchImportDefects() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) return;
  if (!importContent.value.trim()) {
    ElMessage.warning('请粘贴 JSON 或 YAML 格式的历史缺陷内容，或点击「填入示例模板」');
    return;
  }
  importingBatch.value = true;
  importResult.value = null;
  try {
    const res = await api.importHistoricalDefects(projectId, {
      format: importFormat.value,
      content: importContent.value.trim(),
      defaultReportedBy: importDefaultReporter.value.trim() || undefined,
    });
    importResult.value = res;
    ElMessage.success(
      `批量导入完成：新增 ${res.imported} 条、去重 ${res.deduplicated} 条、回归用例 ${res.regressionCasesGenerated} 条`
    );
    await loadAll();
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '批量导入历史缺陷失败');
  } finally {
    importingBatch.value = false;
  }
}

/** 拉取当前激活项目的去重缺陷列表（支持按来源筛选） */
async function loadDefects() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) {
    defects.value = [];
    return;
  }
  loading.value = true;
  try {
    const params = sourceFilter.value !== 'ALL' ? { source: sourceFilter.value } : undefined;
    defects.value = await api.listDefects(projectId, params);
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '加载缺陷列表失败');
  } finally {
    loading.value = false;
  }
}

/** 拉取历史缺陷防复发闭环统计概览 (`GET /api/v1/projects/:id/defects/prevention-summary`) */
async function loadPreventionSummary() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) {
    preventionSummary.value = null;
    return;
  }
  preventionLoading.value = true;
  try {
    preventionSummary.value = await api.getDefectPreventionSummary(projectId);
  } catch {
    // 统计条降级为列表估算，不阻塞主缺陷台账加载
    preventionSummary.value = null;
  } finally {
    preventionLoading.value = false;
  }
}

/** 并行刷新缺陷台账与历史防复发闭环统计条 */
async function loadAll() {
  await Promise.all([loadDefects(), loadPreventionSummary()]);
}

// 监听来源筛选器变化，实时按 ?source=... 向后端拉取对应来源缺陷
watch(sourceFilter, () => {
  if (projectStore.currentProjectId) {
    void loadDefects();
  }
});

// 监听全局项目切换并重载缺陷列表与防复发统计
watch(
  () => projectStore.currentProjectId,
  () => {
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
        <h1 class="aqa-page-title">缺陷中心</h1>
        <p class="aqa-page-subtitle">
          18 字段端到端证据链：预期对比、Delta-Debugging 最小复现 DSL、交互式分诊流转、一键回归复现与同类风险扫描
        </p>
      </div>
      <div class="aqa-toolbar-group">
        <el-button
          v-if="projectStore.currentProjectId"
          type="primary"
          :icon="Plus"
          @click="openManualDefectDialog"
        >
          录入历史缺陷
        </el-button>
        <el-button
          v-if="projectStore.currentProjectId"
          :icon="Upload"
          @click="openBatchImportDialog"
        >
          批量导入历史缺陷
        </el-button>
        <el-button :icon="Refresh" :loading="loading" @click="loadAll">
          刷新缺陷
        </el-button>
      </div>
    </div>

    <EmptyProjectBanner v-if="!projectStore.currentProjectId" />

    <template v-else>
      <!-- 历史缺陷防复发闭环统计条 (GET /defects/prevention-summary) -->
      <div v-loading="preventionLoading" class="aqa-card prevention-strip">
        <div class="prevention-strip-head">
          <div class="aqa-card-title">
            <el-icon :size="16" color="#2563eb"><Collection /></el-icon>
            历史缺陷防复发闭环记忆库
          </div>
          <span class="text-muted">
            历史故障沉淀 → 自动生成防复发模式 + 永久回归守护 (REG_*) + 全项目同类风险探测 (HOM_*)
          </span>
        </div>

        <div class="prevention-metrics-grid tabular-nums">
          <div class="prevention-metric-item">
            <span class="metric-label">总历史缺陷记忆</span>
            <strong class="metric-val">{{ preventionMetrics.totalHistoricalDefects }}</strong>
            <span class="text-muted">
              当前视图 P0 致命 {{ stats.critical }} · 未关闭 {{ stats.open }}
            </span>
          </div>
          <div class="prevention-metric-item">
            <span class="metric-label">AI 自动发现 vs 人工 / 导入</span>
            <strong class="metric-val">
              {{ preventionMetrics.autoDefects }}
              <span class="metric-sep">/</span>
              <span class="text-purple">{{ preventionMetrics.manualDefects + preventionMetrics.importedDefects }}</span>
            </strong>
            <span class="text-muted">
              人工录入 {{ preventionMetrics.manualDefects }} · 批量导入 {{ preventionMetrics.importedDefects }}
            </span>
          </div>
          <div class="prevention-metric-item">
            <span class="metric-label">永久回归守护用例 (REG_*)</span>
            <strong class="metric-val text-success">{{ preventionMetrics.regressionCasesCount }}</strong>
            <span class="text-muted">
              回归验证通过率 {{ formatPercent(preventionMetrics.regressionVerifiedPassRate) }}
            </span>
          </div>
          <div class="prevention-metric-item">
            <span class="metric-label">活跃防复发模式数</span>
            <strong class="metric-val">{{ preventionMetrics.activePatterns }}</strong>
            <span class="text-muted">
              含人工沉淀模式 {{ preventionMetrics.manualPatterns }} 个
            </span>
          </div>
          <div class="prevention-metric-item">
            <span class="metric-label">全项目同类风险探测 (HOM_*)</span>
            <strong class="metric-val text-info">{{ preventionMetrics.homologousCasesCount }}</strong>
            <span class="text-muted">防止同根因缺陷在相邻模块复发</span>
          </div>
        </div>
      </div>

      <!-- 筛选栏与缺陷主表格 -->
      <div v-loading="loading" class="aqa-card">
        <div class="filter-bar">
          <el-input
            v-model="keyword"
            placeholder="搜索指纹、缺陷标题、模块或防复发规则..."
            :prefix-icon="Search"
            style="width: 245px"
            clearable
          />
          <el-select v-model="sourceFilter" style="width: 145px">
            <el-option
              v-for="opt in SOURCE_FILTER_OPTIONS"
              :key="opt.value"
              :label="opt.label"
              :value="opt.value"
            />
          </el-select>
          <el-select v-model="severityFilter" style="width: 130px">
            <el-option label="全部级别" value="ALL" />
            <el-option label="P0 致命" value="CRITICAL" />
            <el-option label="P1 严重" value="HIGH" />
            <el-option label="P2 中等" value="MEDIUM" />
            <el-option label="P3 较低" value="LOW" />
            <el-option label="提示" value="INFO" />
          </el-select>
          <el-select v-model="statusFilter" style="width: 175px">
            <el-option label="全部状态" value="ALL" />
            <el-option
              v-for="st in DEFECT_STATUS_OPTIONS"
              :key="st.value"
              :label="st.label"
              :value="st.value"
            />
          </el-select>
          <el-select v-model="categoryFilter" style="width: 185px">
            <el-option label="全部 10 类缺陷分类" value="ALL" />
            <el-option
              v-for="cat in DEFECT_CATEGORY_DEFINITIONS"
              :key="cat.value"
              :label="cat.label"
              :value="cat.value"
            />
          </el-select>
        </div>

        <el-table
          v-if="filteredDefects.length > 0"
          :data="filteredDefects"
          stripe
          style="width: 100%"
        >
          <el-table-column label="来源" width="102">
            <template #default="{ row }">
              <span class="aqa-pill" :class="getDefectSourceMeta(row.source).pillClass">
                {{ getDefectSourceMeta(row.source).label }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="级别" width="100">
            <template #default="{ row }">
              <span class="aqa-pill" :class="getSeverityMeta(row.severity).pillClass">
                {{ getSeverityMeta(row.severity).label }}
              </span>
            </template>
          </el-table-column>
          <el-table-column prop="title" label="缺陷标题、模块与发生频次" min-width="260">
            <template #default="{ row }">
              <div class="title-cell">
                <div class="title-line">
                  <strong class="title-text">{{ row.title }}</strong>
                  <el-tag v-if="row.affectedModule" size="small" effect="plain">
                    {{ row.affectedModule }}
                  </el-tag>
                  <span
                    v-if="extractDefectOccurrenceCount(row) > 1"
                    class="aqa-pill aqa-pill--warning tabular-nums"
                  >
                    发生 {{ extractDefectOccurrenceCount(row) }} 次
                  </span>
                </div>
                <span class="mono-text text-muted">{{ row.fingerprint.slice(0, 18) }}</span>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="分类" width="150">
            <template #default="{ row }">
              <el-tag size="small" effect="plain">{{ getDefectCategoryLabel(row.category) }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="Oracle 层" width="130">
            <template #default="{ row }">
              <span class="mono-text">{{ row.oracleLayer || '-' }}</span>
            </template>
          </el-table-column>
          <el-table-column label="流转状态" width="150">
            <template #default="{ row }">
              <span class="aqa-pill" :class="getDefectStatusMeta(row.status).pillClass">
                {{ row.status }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="置信度" width="90">
            <template #default="{ row }">
              <span class="tabular-nums">{{ formatScore(row.confidence) }}%</span>
            </template>
          </el-table-column>
          <el-table-column label="回归沉淀" width="100">
            <template #default="{ row }">
              <span
                class="aqa-pill"
                :class="row.regressionTestCaseId ? 'aqa-pill--success' : 'aqa-pill--neutral'"
              >
                {{ row.regressionTestCaseId ? '已沉淀' : '待生成' }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="发现时间" width="170">
            <template #default="{ row }">
              <span class="tabular-nums">{{ formatDateTime(row.createdAt) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="120" fixed="right">
            <template #default="{ row }">
              <el-button link type="primary" :icon="Document" @click="openDefectDrawer(row)">
                证据链详情
              </el-button>
            </template>
          </el-table-column>
        </el-table>

        <el-empty v-else description="暂无符合筛选条件的缺陷记录" />
      </div>
    </template>

    <!-- 18 字段端到端缺陷证据链与分诊治理抽屉 -->
    <el-drawer
      v-model="drawerOpen"
      :title="activeDefect ? `18 字段证据链 · ${activeDefect.title}` : '缺陷证据链'"
      size="900px"
    >
      <div v-if="activeDefect" v-loading="drawerLoading" class="evidence-drawer">
        <!-- 顶部核心元信息与一键复现 CLI -->
        <div class="evidence-top-bar">
          <div class="badge-row">
            <span class="aqa-pill" :class="getDefectSourceMeta(activeDefect.source).pillClass">
              {{ getDefectSourceMeta(activeDefect.source).label }}
            </span>
            <span class="aqa-pill" :class="getSeverityMeta(activeDefect.severity).pillClass">
              {{ getSeverityMeta(activeDefect.severity).label }}
            </span>
            <span class="aqa-pill aqa-pill--info">{{ getDefectCategoryLabel(activeDefect.category) }}</span>
            <span class="aqa-pill" :class="getDefectStatusMeta(activeDefect.status).pillClass">
              {{ activeDefect.status }}
            </span>
            <span
              v-if="activeOccurrenceCount > 1"
              class="aqa-pill aqa-pill--warning tabular-nums"
            >
              累计去重发生 {{ activeOccurrenceCount }} 次
            </span>
            <span v-if="activeDefect.oracleLayer" class="aqa-pill aqa-pill--purple">
              Oracle: {{ activeDefect.oracleLayer }}
            </span>
            <span
              class="aqa-pill"
              :class="activeDefect.reproducedVerified ? 'aqa-pill--success' : 'aqa-pill--warning'"
            >
              <el-icon :size="13">
                <CircleCheckFilled v-if="activeDefect.reproducedVerified" />
                <WarningFilled v-else />
              </el-icon>
              {{ activeDefect.reproducedVerified ? '已稳定复现验证' : '待二次复现' }}
            </span>
          </div>

          <el-descriptions :column="2" border size="small">
            <el-descriptions-item label="缺陷指纹 (Fingerprint)">
              <span class="mono-text">{{ activeDefect.fingerprint }}</span>
            </el-descriptions-item>
            <el-descriptions-item label="分布式 Trace ID">
              <span class="mono-text">{{ activeDefect.traceId || '-' }}</span>
            </el-descriptions-item>
            <el-descriptions-item label="影响模块 (Affected Module)">
              <span>{{ activeDefect.affectedModule || '-' }}</span>
            </el-descriptions-item>
            <el-descriptions-item label="报告人 / 历史发生时间">
              <span class="tabular-nums">
                {{ activeDefect.reportedBy || 'AQA 自主引擎' }}
                <template v-if="activeDefect.occurredAt">
                  · {{ formatDateTime(activeDefect.occurredAt) }}
                </template>
              </span>
            </el-descriptions-item>
            <el-descriptions-item label="影响角色 / 租户">
              {{ affectedActors.length > 0 ? affectedActors.join('、') : '-' }}
            </el-descriptions-item>
            <el-descriptions-item label="一键复现命令">
              <div class="copy-row">
                <span class="mono-text">{{ activeDefect.reproCommand || '-' }}</span>
                <el-button
                  v-if="activeDefect.reproCommand"
                  size="small"
                  link
                  :icon="CopyDocument"
                  @click="copyText(activeDefect.reproCommand)"
                />
              </div>
            </el-descriptions-item>
          </el-descriptions>
        </div>

        <!-- 0. 缺陷分诊与流转面板 + 一键复现 / 全项目同类风险扫描 -->
        <div class="evidence-section triage-panel">
          <div class="section-heading-row">
            <h3 class="section-heading">
              <el-icon :size="15" color="#2563eb"><Edit /></el-icon>
              缺陷分诊与流转面板 (Triage & Live Verification)
            </h3>
            <div class="aqa-toolbar-group">
              <el-button
                type="primary"
                plain
                size="small"
                :icon="VideoPlay"
                :loading="reverifying"
                @click="handleReverifyDefect"
              >
                一键复现 / 回归验证
              </el-button>
              <el-button
                size="small"
                :icon="Search"
                :loading="scanningHomologous"
                @click="handleHomologousScan"
              >
                全项目同类风险扫描
              </el-button>
            </div>
          </div>

          <div class="triage-form-grid">
            <div class="triage-field">
              <label class="triage-label">流转状态 (Status)</label>
              <el-select v-model="triageForm.status" style="width: 100%">
                <el-option
                  v-for="opt in TRIAGE_STATUS_OPTIONS"
                  :key="opt.value"
                  :label="opt.label"
                  :value="opt.value"
                />
              </el-select>
            </div>
            <div class="triage-field">
              <label class="triage-label">严重级别 (Severity)</label>
              <el-select v-model="triageForm.severity" style="width: 100%">
                <el-option
                  v-for="opt in SEVERITY_OPTIONS"
                  :key="opt.value"
                  :label="opt.label"
                  :value="opt.value"
                />
              </el-select>
            </div>
            <div class="triage-field">
              <label class="triage-label">责任指派人 (Assignee)</label>
              <el-input v-model="triageForm.assignee" placeholder="例如：backend-owner" clearable />
            </div>
          </div>

          <div class="triage-note-row">
            <el-input
              v-model="triageForm.triageNote"
              placeholder="填写分诊研判结论、修复版本或误报依据 (triageNote)..."
              clearable
            />
            <el-button
              type="primary"
              :icon="Check"
              :loading="savingTriage"
              @click="handleSaveTriage"
            >
              保存分诊状态
            </el-button>
          </div>

          <!-- 分诊历史轨迹（如有持久化记录） -->
          <div v-if="activeTriageMeta.triageHistory.length > 0" class="triage-history">
            <div class="sub-card-title">分诊流转记录 ({{ activeTriageMeta.triageHistory.length }})</div>
            <div class="history-chip-list">
              <div
                v-for="(h, idx) in activeTriageMeta.triageHistory.slice(-4).reverse()"
                :key="idx"
                class="history-row"
              >
                <span class="aqa-pill aqa-pill--neutral">{{ h.status || '-' }}</span>
                <span v-if="h.severity" class="aqa-pill" :class="getSeverityMeta(h.severity).pillClass">
                  {{ h.severity }}
                </span>
                <span class="history-note">{{ h.triageNote || '更新分诊状态' }}</span>
                <span class="text-muted tabular-nums">{{ formatDateTime(h.updatedAt) }}</span>
              </div>
            </div>
          </div>

          <!-- 一键复现 / 回归验证实时结果区 -->
          <div v-if="reverifyResult" class="live-result-card">
            <div class="live-result-head">
              <div class="aqa-toolbar-group">
                <strong>实时复现 / 回归验证结果</strong>
                <span class="aqa-pill" :class="getVerdictMeta(reverifyResult.verdict).pillClass">
                  {{ getVerdictMeta(reverifyResult.verdict).label }}
                </span>
                <span v-if="reverifyResult.executionId" class="mono-text text-muted">
                  Exec: {{ reverifyResult.executionId.slice(0, 14) }}
                </span>
              </div>
              <div v-if="reverifyResult.autoSuggestedStatus" class="aqa-toolbar-group">
                <span class="aqa-pill aqa-pill--info">
                  推荐状态：{{ reverifyResult.autoSuggestedStatus }}
                </span>
                <el-button
                  size="small"
                  type="primary"
                  link
                  @click="applySuggestedStatus(reverifyResult.autoSuggestedStatus)"
                >
                  采纳建议状态
                </el-button>
              </div>
            </div>

            <el-table
              v-if="(reverifyResult.assertionResults?.length ?? 0) > 0"
              :data="reverifyResult.assertionResults ?? []"
              size="small"
              border
            >
              <el-table-column label="断言" min-width="150" show-overflow-tooltip>
                <template #default="{ row }">
                  <span class="mono-text">{{ row.name || row.assertionId || row.assertionKey || '-' }}</span>
                </template>
              </el-table-column>
              <el-table-column label="Oracle 层" width="135">
                <template #default="{ row }">{{ getOracleLayerLabel(row.layer) }}</template>
              </el-table-column>
              <el-table-column prop="priority" label="优先级" width="75" />
              <el-table-column label="判定" width="120">
                <template #default="{ row }">
                  <span class="aqa-pill" :class="getVerdictMeta(row.verdict).pillClass">
                    {{ row.verdict }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="预期 vs 实际" min-width="190" show-overflow-tooltip>
                <template #default="{ row }">
                  <span class="mono-text">
                    {{ safeJsonStringify(row.expected, 0) || '-' }} / {{ safeJsonStringify(row.actual, 0) || '-' }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column prop="message" label="说明" min-width="180" show-overflow-tooltip />
            </el-table>
            <div v-else class="text-muted">
              {{ reverifyResult.message || '回归验证已完成，未返回独立断言明细。' }}
            </div>
          </div>

          <!-- 全项目同类风险扫描结果区 -->
          <div v-if="homologousResult" class="live-result-card">
            <div class="live-result-head">
              <div class="aqa-toolbar-group">
                <strong>全项目同类风险扫描结果（分类：{{ getDefectCategoryLabel(activeDefect.category) }}）</strong>
                <span class="aqa-pill aqa-pill--info tabular-nums">
                  命中目标 {{ normalizedHomologousTargets.length }}
                </span>
                <span class="aqa-pill aqa-pill--success tabular-nums">
                  新生成探测用例 {{ homologousResult.generatedCount ?? homologousResult.testCases?.length ?? 0 }}
                </span>
              </div>
              <el-button link type="primary" size="small" @click="router.push('/test-assets')">
                前往测试资产中心查看
              </el-button>
            </div>

            <el-table
              v-if="normalizedHomologousTargets.length > 0"
              :data="normalizedHomologousTargets"
              size="small"
              border
              style="margin-bottom: 10px"
            >
              <el-table-column prop="name" label="同类风险目标" min-width="170" />
              <el-table-column prop="type" label="节点类型" width="110" />
              <el-table-column label="标识 / 路径" min-width="180" show-overflow-tooltip>
                <template #default="{ row }">
                  <span class="mono-text">{{ row.filePath || row.key }}</span>
                </template>
              </el-table-column>
              <el-table-column prop="reason" label="风险关联说明" min-width="190" show-overflow-tooltip />
            </el-table>

            <div v-if="(homologousResult.testCases?.length ?? 0) > 0" class="probe-cases-row">
              <span class="sub-card-title">已自动沉淀的同类风险探测用例：</span>
              <div class="probe-chip-list">
                <el-button
                  v-for="tc in homologousResult.testCases"
                  :key="tc.id"
                  size="small"
                  plain
                  type="primary"
                  @click="router.push({ path: '/test-assets', query: { caseId: tc.id } })"
                >
                  {{ tc.code }} · {{ tc.name }}
                </el-button>
              </div>
            </div>
          </div>
        </div>

        <!-- 1. 预期行为 vs 实际行为 -->
        <div class="evidence-section">
          <h3 class="section-heading">1. 预期行为 vs 实际行为 (Expected vs Actual)</h3>
          <div class="aqa-grid-2">
            <div class="compare-box compare-expected">
              <div class="compare-label">预期行为 (Expected Behavior)</div>
              <p class="compare-body">{{ activeDefect.expectedBehavior || '未记录预期行为' }}</p>
            </div>
            <div class="compare-box compare-actual">
              <div class="compare-label">实际行为 (Actual Behavior)</div>
              <p class="compare-body">{{ activeDefect.actualBehavior || activeDefect.description || '未记录实际行为' }}</p>
            </div>
          </div>
        </div>

        <!-- 2. 原始失败路径 vs Delta-Debugging 最小复现 DSL -->
        <div class="evidence-section">
          <div class="section-heading-row">
            <h3 class="section-heading">2. 原始失败路径 vs 最小复现 DSL (Delta-Debugging Shrunk Repro)</h3>
            <el-button
              v-if="activeDefect.shrunkReproDsl"
              size="small"
              :icon="CopyDocument"
              @click="copyText(activeDefect.shrunkReproDsl)"
            >
              复制最小复现 DSL
            </el-button>
          </div>
          <div class="aqa-grid-2">
            <div class="sub-card">
              <div class="sub-card-title tabular-nums">原始步骤轨迹 ({{ rawStepsList.length }} 步)</div>
              <ol v-if="rawStepsList.length > 0" class="raw-step-list">
                <li v-for="st in rawStepsList" :key="st.index">
                  <span class="mono-text">{{ st.summary }}</span>
                </li>
              </ol>
              <span v-else class="text-muted">无原始步骤记录</span>
            </div>
            <div class="sub-card">
              <div class="sub-card-title">缩减后最小复现 DSL (Shrunk Minimal Repro)</div>
              <pre v-if="activeDefect.shrunkReproDsl" class="aqa-code-block">{{ activeDefect.shrunkReproDsl }}</pre>
              <span v-else class="text-muted">尚未生成最小复现 DSL</span>
            </div>
          </div>
        </div>

        <!-- 3. Playwright 现场截图与录屏证据 -->
        <div class="evidence-section">
          <h3 class="section-heading">3. Playwright 现场截图与录屏证据</h3>
          <div v-if="screenshotGallery.length > 0" class="gallery-grid">
            <div v-for="(img, idx) in screenshotGallery" :key="img.id" class="gallery-item">
              <el-image
                :src="img.url"
                :preview-src-list="screenshotGallery.map((g) => g.url)"
                :initial-index="idx"
                fit="cover"
                class="gallery-img"
              >
                <template #error>
                  <div class="img-fallback">
                    <el-icon :size="20"><Picture /></el-icon>
                    <span>无法加载截图</span>
                  </div>
                </template>
              </el-image>
              <div class="gallery-caption">{{ img.label }}</div>
            </div>
          </div>
          <div v-else class="text-muted">
            暂无内联截图{{ activeDefect.screenshotUri ? `（路径：${activeDefect.screenshotUri}）` : '' }}
          </div>
        </div>

        <!-- 4. API 请求与响应链路追踪 -->
        <div class="evidence-section">
          <h3 class="section-heading">4. API 请求与响应链路追踪 (API Trace)</h3>
          <div v-if="apiTraces.length > 0" class="trace-list">
            <div v-for="(tr, idx) in apiTraces" :key="idx" class="trace-card">
              <div class="trace-head">
                <span class="aqa-pill aqa-pill--info mono-text">{{ tr.method }}</span>
                <span class="mono-text trace-url">{{ tr.url }}</span>
                <span
                  class="aqa-pill tabular-nums"
                  :class="tr.status.startsWith('2') ? 'aqa-pill--success' : 'aqa-pill--danger'"
                >
                  HTTP {{ tr.status }}
                </span>
                <span v-if="tr.durationMs !== undefined" class="tabular-nums text-muted">
                  {{ tr.durationMs }}ms
                </span>
              </div>
              <div class="aqa-grid-2">
                <div>
                  <div class="sub-card-title">Request Payload / Headers</div>
                  <pre class="aqa-code-block-light">{{ safeJsonStringify({ headers: tr.requestHeaders, body: tr.requestBody }) }}</pre>
                </div>
                <div>
                  <div class="sub-card-title">Response Payload / Headers</div>
                  <pre class="aqa-code-block-light">{{ safeJsonStringify({ headers: tr.responseHeaders, body: tr.responseBody }) }}</pre>
                </div>
              </div>
            </div>
          </div>
          <span v-else class="text-muted">无关联 API Trace 记录</span>
        </div>

        <!-- 5. 数据库行级变更对比与服务端日志 -->
        <div class="evidence-section">
          <h3 class="section-heading">5. 数据库变更对比 (DB Before / After Diff) 与服务端日志</h3>
          <el-table
            v-if="dbDiffRows.length > 0"
            :data="dbDiffRows"
            size="small"
            border
            style="margin-bottom: 10px"
          >
            <el-table-column prop="table" label="数据表" width="130">
              <template #default="{ row }"><span class="mono-text">{{ row.table }}</span></template>
            </el-table-column>
            <el-table-column prop="key" label="主键/标识" width="110">
              <template #default="{ row }"><span class="mono-text">{{ row.key }}</span></template>
            </el-table-column>
            <el-table-column prop="field" label="字段" width="110">
              <template #default="{ row }"><span class="mono-text">{{ row.field }}</span></template>
            </el-table-column>
            <el-table-column label="变更" width="100">
              <template #default="{ row }">
                <span
                  class="aqa-pill"
                  :class="
                    row.changeType === 'ADDED'
                      ? 'aqa-pill--success'
                      : row.changeType === 'REMOVED'
                        ? 'aqa-pill--danger'
                        : 'aqa-pill--warning'
                  "
                >
                  {{ row.changeType }}
                </span>
              </template>
            </el-table-column>
            <el-table-column prop="before" label="变更前 (Before)" min-width="140" show-overflow-tooltip>
              <template #default="{ row }"><span class="mono-text">{{ row.before }}</span></template>
            </el-table-column>
            <el-table-column prop="after" label="变更后 (After)" min-width="140" show-overflow-tooltip>
              <template #default="{ row }"><span class="mono-text">{{ row.after }}</span></template>
            </el-table-column>
          </el-table>
          <div v-else class="text-muted" style="margin-bottom: 8px">无数据库行级 Diff 记录</div>

          <div v-if="activeDefect.serverLogSnippet">
            <div class="sub-card-title">服务端日志片段 (Server Log Snippet)</div>
            <pre class="aqa-code-block">{{ activeDefect.serverLogSnippet }}</pre>
          </div>
        </div>

        <!-- 6. 疑似代码定位与根因分析 + 置信度仪表盘 -->
        <div class="evidence-section">
          <h3 class="section-heading">6. 疑似代码定位与根因分析 (Root Cause & Confidence)</h3>
          <div class="root-cause-grid">
            <div class="sub-card">
              <EChartBox :option="confidenceGaugeOption" height="190px" />
            </div>
            <div class="sub-card">
              <div class="sub-card-title">根因归因结论</div>
              <p class="compare-body">{{ activeDefect.rootCause || '尚未生成自动化根因诊断' }}</p>

              <div class="sub-card-title" style="margin-top: 10px">疑似源码位置 ({{ suspectedCodeList.length }})</div>
              <div v-if="suspectedCodeList.length > 0" class="code-suspect-list">
                <div v-for="(sc, idx) in suspectedCodeList" :key="idx" class="suspect-item">
                  <div class="suspect-top">
                    <span class="mono-text suspect-file">
                      {{ sc.filePath }}{{ sc.line ? `:${sc.line}` : '' }}
                    </span>
                    <span v-if="sc.score !== undefined" class="aqa-pill aqa-pill--info tabular-nums">
                      相关度 {{ formatScore(sc.score) }}%
                    </span>
                  </div>
                  <div v-if="sc.symbol || sc.reason" class="text-muted">
                    {{ sc.symbol ? `符号: ${sc.symbol}` : '' }} {{ sc.reason || '' }}
                  </div>
                </div>
              </div>
              <span v-else class="text-muted">未匹配到知识图谱疑似源码符号</span>
            </div>
          </div>
        </div>

        <!-- 6.5 防复发规则与工程护栏 (Historical Prevention Rule) -->
        <div v-if="activeDefect.preventionRule" class="evidence-section">
          <h3 class="section-heading">防复发规则与测试护栏 (Prevention Rule)</h3>
          <div class="prevention-rule-box">
            <p class="compare-body">{{ activeDefect.preventionRule }}</p>
          </div>
        </div>

        <!-- 7. 永久回归用例沉淀 -->
        <div class="evidence-section">
          <h3 class="section-heading">7. 永久回归用例沉淀 (Permanent Regression Test)</h3>
          <div v-if="activeDefect.regressionTestCaseId" class="regression-card">
            <div class="regression-info">
              <el-icon :size="18" color="#15803d"><Files /></el-icon>
              <div>
                <strong>
                  {{ activeDefect.regressionTestCase?.name || '已自动沉淀永久回归测试用例' }}
                </strong>
                <div class="mono-text text-muted">
                  Case ID: {{ activeDefect.regressionTestCase?.code || activeDefect.regressionTestCaseId }}
                </div>
              </div>
            </div>
            <el-button
              type="primary"
              size="small"
              @click="
                router.push({
                  path: '/test-assets',
                  query: { caseId: activeDefect.regressionTestCaseId },
                })
              "
            >
              打开回归 DSL 用例
            </el-button>
          </div>
          <div v-else class="text-muted">尚未绑定永久回归测试用例</div>
        </div>
      </div>
    </el-drawer>

    <!-- 人工录入历史缺陷结构化弹窗 -->
    <el-dialog
      v-model="manualDialogOpen"
      title="录入历史缺陷（自动接入防复发闭环）"
      width="820px"
      destroy-on-close
    >
      <el-form label-position="top" class="manual-defect-form">
        <div class="dialog-grid-2">
          <el-form-item label="缺陷标题" required>
            <el-input
              v-model="manualForm.title"
              placeholder="例如：合同跨部门重复创建同编号漏洞（历史缺陷防复发）"
            />
          </el-form-item>
          <el-form-item label="缺陷分类" required>
            <el-select v-model="manualForm.category" style="width: 100%">
              <el-option
                v-for="cat in DEFECT_CATEGORY_DEFINITIONS"
                :key="cat.value"
                :label="cat.label"
                :value="cat.value"
              />
            </el-select>
          </el-form-item>
        </div>

        <div class="dialog-grid-3">
          <el-form-item label="严重级别" required>
            <el-select v-model="manualForm.severity" style="width: 100%">
              <el-option
                v-for="opt in SEVERITY_OPTIONS"
                :key="opt.value"
                :label="opt.label"
                :value="opt.value"
              />
            </el-select>
          </el-form-item>
          <el-form-item label="历史状态">
            <el-select v-model="manualForm.status" style="width: 100%">
              <el-option
                v-for="opt in MANUAL_DEFECT_STATUS_OPTIONS"
                :key="opt.value"
                :label="opt.label"
                :value="opt.value"
              />
            </el-select>
          </el-form-item>
          <el-form-item label="报告人 / 提报工程师">
            <el-input v-model="manualForm.reportedBy" placeholder="例如：qa-lead" />
          </el-form-item>
        </div>

        <div class="dialog-grid-3">
          <el-form-item label="影响业务模块">
            <el-input v-model="manualForm.affectedModule" placeholder="例如：合同管理 / 成本核算" />
          </el-form-item>
          <el-form-item label="受影响接口路径">
            <el-input
              v-model="manualForm.affectedEndpoint"
              placeholder="例如：GET /api/v1/contracts 或 POST /api/v1/..."
            />
          </el-form-item>
          <el-form-item label="历史发生日期">
            <el-input v-model="manualForm.occurredAt" placeholder="YYYY-MM-DD（可选）" />
          </el-form-item>
        </div>

        <div class="dialog-grid-2">
          <el-form-item label="预期行为 (Expected Behavior)" required>
            <el-input
              v-model="manualForm.expectedBehavior"
              type="textarea"
              :rows="3"
              placeholder="描述符合业务口径或安全规范的预期系统表现..."
            />
          </el-form-item>
          <el-form-item label="实际故障现象 (Actual Behavior)" required>
            <el-input
              v-model="manualForm.actualBehavior"
              type="textarea"
              :rows="3"
              placeholder="描述历史生产或测试环境中实际观测到的故障表现..."
            />
          </el-form-item>
        </div>

        <div class="dialog-grid-2">
          <el-form-item label="根因复盘结论 (Root Cause)" required>
            <el-input
              v-model="manualForm.rootCause"
              type="textarea"
              :rows="3"
              placeholder="记录事故复盘定位出的代码、SQL、权限或状态机根因..."
            />
          </el-form-item>
          <el-form-item label="防复发规则与护栏 (Prevention Rule)" required>
            <el-input
              v-model="manualForm.preventionRule"
              type="textarea"
              :rows="3"
              placeholder="提炼可复用的工程约束、校验规则与测试守卫策略..."
            />
          </el-form-item>
        </div>

        <el-form-item label="可选自定义最小复现 DSL YAML（留空将自动合成可执行回归用例）">
          <el-input
            v-model="manualForm.reproDslYaml"
            type="textarea"
            :rows="3"
            class="mono-textarea"
            placeholder="id: REG_CUSTOM_001&#10;name: 历史缺陷回归验证..."
          />
        </el-form-item>

        <div class="closed-loop-switches">
          <span class="sub-card-title" style="margin-bottom: 4px">防复发三步闭环自动编排开关</span>
          <div class="switch-row">
            <el-checkbox v-model="manualForm.autoGenerateRegression">
              自动生成永久回归用例 (REG_*)
            </el-checkbox>
            <el-checkbox v-model="manualForm.autoCreatePattern">
              沉淀为防复发缺陷模式 (DefectPattern)
            </el-checkbox>
            <el-checkbox v-model="manualForm.autoHomologousScan">
              全项目同类风险扫描 (HOM_*)
            </el-checkbox>
          </div>
        </div>
      </el-form>

      <template #footer>
        <el-button @click="manualDialogOpen = false">取消</el-button>
        <el-button
          type="primary"
          :loading="submittingManual"
          @click="handleSubmitManualDefect"
        >
          录入并触发防复发闭环
        </el-button>
      </template>
    </el-dialog>

    <!-- 批量导入历史缺陷弹窗（支持 JSON / YAML 粘贴与示例模板） -->
    <el-dialog
      v-model="importDialogOpen"
      title="批量导入历史缺陷（JSON / YAML）"
      width="780px"
      destroy-on-close
    >
      <div class="import-toolbar">
        <div class="aqa-toolbar-group">
          <span class="triage-label">导入格式：</span>
          <el-radio-group v-model="importFormat" size="small">
            <el-radio-button value="json">JSON 数组</el-radio-button>
            <el-radio-button value="yaml">YAML 列表</el-radio-button>
          </el-radio-group>
          <el-button size="small" plain @click="fillImportTemplate">
            填入示例模板
          </el-button>
        </div>
        <el-input
          v-model="importDefaultReporter"
          placeholder="默认报告人（可选）"
          style="width: 190px"
          size="small"
          clearable
        />
      </div>

      <el-input
        v-model="importContent"
        type="textarea"
        :rows="12"
        class="mono-textarea"
        placeholder="粘贴 JSON 数组或 YAML 列表，每条记录支持 title、category、severity、status、affectedModule、affectedEndpoint、expectedBehavior、actualBehavior、rootCause、preventionRule 等字段..."
      />

      <div v-if="importResult" class="import-result-banner tabular-nums">
        <span class="aqa-pill aqa-pill--info">提交总计 {{ importResult.total }} 条</span>
        <span class="aqa-pill aqa-pill--success">成功导入 {{ importResult.imported }} 条</span>
        <span class="aqa-pill aqa-pill--neutral">去重跳过 {{ importResult.deduplicated }} 条</span>
        <span class="aqa-pill aqa-pill--purple">沉淀模式 {{ importResult.patternsCreated }} 条</span>
        <span class="aqa-pill aqa-pill--success">永久回归 {{ importResult.regressionCasesGenerated }} 条</span>
        <span class="aqa-pill aqa-pill--warning">同类探测 {{ importResult.homologousCasesGenerated }} 条</span>
      </div>

      <template #footer>
        <el-button @click="importDialogOpen = false">关闭</el-button>
        <el-button
          type="primary"
          :icon="Upload"
          :loading="importingBatch"
          @click="handleBatchImportDefects"
        >
          开始批量导入
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
/* -------------------------------------------------------------------------- */
/* 1. 列表筛选与标题单元格样式                                                   */
/* -------------------------------------------------------------------------- */

/* 语义状态文本配色（遵循 WCAG AA 对比度） */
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

/* 顶部多维筛选工具条（关键词、严重度、流转状态、10 类分类） */
.filter-bar {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 14px;
}

/* 表格标题列：主标题 + 发生频次徽章 + 等宽指纹摘要 */
.title-cell {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.title-line {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.title-text {
  color: var(--aqa-ink-primary);
}

/* -------------------------------------------------------------------------- */
/* 2. 18 字段证据链抽屉与分诊治理面板样式                                         */
/* -------------------------------------------------------------------------- */

/* 抽屉主内容纵向分节流 */
.evidence-drawer {
  display: flex;
  flex-direction: column;
  gap: 20px;
}

/* 抽屉顶栏：多维徽章组 + 基础元数据表 */
.evidence-top-bar {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.badge-row {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

/* 可复制复现 CLI 命令容器 */
.copy-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

/* 交互式分诊面板容器（无装饰色条，采用浅灰面 + 细边框） */
.triage-panel {
  padding: 14px 16px;
  border-radius: var(--aqa-radius-md);
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-subtle);
}

/* 状态、严重度、指派人三列网格 */
.triage-form-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

/* 窄抽屉视口回退为单列排布 */
@media (max-width: 720px) {
  .triage-form-grid {
    grid-template-columns: 1fr;
  }
}

.triage-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.triage-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--aqa-ink-secondary);
}

/* 分诊备注输入框与保存主按钮行 */
.triage-note-row {
  display: flex;
  align-items: center;
  gap: 10px;
}

/* 历史分诊记录时间线区域 */
.triage-history {
  padding-top: 8px;
  border-top: 1px solid var(--aqa-border);
}

.history-chip-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.history-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 12px;
}

.history-note {
  color: var(--aqa-ink-secondary);
  flex: 1;
}

/* 一键复现与同类风险扫描实时回显卡片 */
.live-result-card {
  margin-top: 6px;
  padding: 12px 14px;
  border-radius: var(--aqa-radius-sm);
  border: 1px solid var(--aqa-border-strong);
  background: var(--aqa-bg-surface);
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.live-result-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

/* 同类扫描生成的风险探测用例快捷跳转条 */
.probe-cases-row {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.probe-chip-list {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

/* -------------------------------------------------------------------------- */
/* 3. 证据链分节卡片（对比、截图、Trace、根因、回归）                             */
/* -------------------------------------------------------------------------- */

.evidence-section {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.section-heading-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.section-heading {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--aqa-ink-primary);
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

/* 预期行为（绿色语义底）与实际行为（红色语义底）并排对比卡 */
.compare-box {
  padding: 12px 14px;
  border-radius: 8px;
  border: 1px solid var(--aqa-border);
}

.compare-expected {
  background: var(--aqa-success-bg);
  border-color: var(--aqa-success-border);
}

.compare-actual {
  background: var(--aqa-danger-bg);
  border-color: var(--aqa-danger-border);
}

.compare-label {
  font-size: 12px;
  font-weight: 600;
  margin-bottom: 6px;
  color: var(--aqa-ink-primary);
}

.compare-body {
  margin: 0;
  font-size: 13px;
  color: var(--aqa-ink-secondary);
  white-space: pre-wrap;
}

/* 通用次级证据卡片容器 */
.sub-card {
  padding: 12px 14px;
  border-radius: 8px;
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-subtle);
}

.sub-card-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--aqa-ink-muted);
  margin-bottom: 8px;
}

/* 原始操作路径有序列表 */
.raw-step-list {
  margin: 0;
  padding-left: 18px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

/* Playwright 现场截图画廊自适应网格 */
.gallery-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: 10px;
}

.gallery-item {
  border: 1px solid var(--aqa-border);
  border-radius: 8px;
  overflow: hidden;
  background: var(--aqa-bg-surface);
}

.gallery-img {
  width: 100%;
  height: 150px;
  display: block;
}

.img-fallback {
  height: 150px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  color: var(--aqa-ink-muted);
  font-size: 12px;
}

.gallery-caption {
  padding: 6px 10px;
  font-size: 12px;
  color: var(--aqa-ink-secondary);
}

/* API Trace 卡片列表 */
.trace-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.trace-card {
  border: 1px solid var(--aqa-border);
  border-radius: 8px;
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  background: var(--aqa-bg-surface);
}

.trace-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.trace-url {
  flex: 1;
  color: var(--aqa-ink-primary);
  font-weight: 500;
}

/* 根因定位两栏布局：左侧置信度仪表盘 + 右侧归因与源码符号 */
.root-cause-grid {
  display: grid;
  grid-template-columns: 230px minmax(0, 1fr);
  gap: 14px;
}

@media (max-width: 760px) {
  .root-cause-grid {
    grid-template-columns: 1fr;
  }
}

/* 疑似源码文件列表样式 */
.code-suspect-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.suspect-item {
  padding: 8px 10px;
  border-radius: 6px;
  background: var(--aqa-bg-surface);
  border: 1px solid var(--aqa-border);
}

.suspect-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.suspect-file {
  color: var(--aqa-primary);
  font-weight: 600;
}

/* 永久回归用例沉淀成功卡片 */
.regression-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 14px;
  border-radius: 8px;
  border: 1px solid var(--aqa-success-border);
  background: var(--aqa-success-bg);
}

.regression-info {
  display: flex;
  align-items: center;
  gap: 10px;
}

/* -------------------------------------------------------------------------- */
/* 4. 历史缺陷防复发统计条、防复发规则框与录入/导入弹窗样式                       */
/* -------------------------------------------------------------------------- */

.text-purple {
  color: var(--aqa-purple);
}

.text-info {
  color: var(--aqa-info);
}

/* 历史缺陷防复发闭环统计条 */
.prevention-strip {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.prevention-strip-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.prevention-metrics-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(185px, 1fr));
  gap: 12px;
}

.prevention-metric-item {
  padding: 12px 14px;
  border-radius: var(--aqa-radius-sm);
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-subtle);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.metric-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--aqa-ink-muted);
}

.metric-val {
  font-size: 22px;
  font-weight: 700;
  color: var(--aqa-ink-primary);
  line-height: 1.2;
}

.metric-sep {
  font-size: 15px;
  font-weight: 400;
  color: var(--aqa-ink-muted);
  margin: 0 4px;
}

/* 抽屉内防复发护栏规则高亮卡片 */
.prevention-rule-box {
  padding: 12px 14px;
  border-radius: 8px;
  border: 1px solid var(--aqa-purple-border);
  background: var(--aqa-purple-bg);
}

/* 录入历史缺陷与批量导入弹窗网格与控件 */
.manual-defect-form {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.dialog-grid-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

.dialog-grid-3 {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

@media (max-width: 720px) {
  .dialog-grid-2,
  .dialog-grid-3 {
    grid-template-columns: 1fr;
  }
}

.closed-loop-switches {
  padding: 12px 14px;
  border-radius: var(--aqa-radius-sm);
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-subtle);
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.switch-row {
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
}

.mono-textarea :deep(textarea) {
  font-family: var(--aqa-font-mono);
  font-size: 12px;
}

.import-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}

.import-result-banner {
  margin-top: 12px;
  padding: 10px 12px;
  border-radius: var(--aqa-radius-sm);
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-subtle);
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
</style>

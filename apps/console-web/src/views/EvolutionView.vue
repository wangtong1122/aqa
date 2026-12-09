<script setup lang="ts">
/**
 * @fileoverview 质量进化中心视图 (Module 10: Quality Evolution, Benchmark & Release Gate)
 * Quality Evolution Center: Defect Pattern Library, Mutation Self-Evaluation, 10-Category Benchmark & Release Gate.
 *
 * 包含 4 大质量自进化子模块：
 * 1. 跨项目防复发缺陷模式库：内置 10 大模式 + 人工沉淀自定义模式 CRUD、行内启停开关与来源标注；
 * 2. 业务语义变异自评 (`aqa mutation`)：Kill Score 仪表盘、Killed vs Survived 堆叠柱图与变异体明细；
 * 3. 10 类植入缺陷基准评测 (`POST /api/v1/projects/:id/benchmark-runs`)：检出率、误报率、复现最小化分与 10 类分项 ECharts 柱状图；
 * 4. 发布门禁决策 (`aqa release-check`)：ALLOW / WARN / BLOCK 裁决、检查清单、阻断缺陷与一键导出 HTML / Markdown 发布评估报告。
 */

import { computed, reactive, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { ElMessage, ElMessageBox } from 'element-plus';
import {
  CircleCheckFilled,
  CircleCloseFilled,
  Collection,
  DataAnalysis,
  Delete,
  Document,
  Download,
  Finished,
  Plus,
  Refresh,
  Trophy,
  VideoPlay,
  WarningFilled,
} from '@element-plus/icons-vue';
import type { EChartsOption } from 'echarts';
import { api } from '@/api/client';
import { useProjectStore } from '@/stores/project';
import EChartBox from '@/components/EChartBox.vue';
import EmptyProjectBanner from '@/components/EmptyProjectBanner.vue';
import type {
  BenchmarkCategoryScore,
  BenchmarkMetrics,
  BenchmarkRunItem,
  CustomDefectPatternPayload,
  DefectPatternItem,
  EvolutionPayload,
  MutantRecord,
  MutationRunItem,
  ReleaseDecisionItem,
} from '@/types/domain';
import {
  DEFECT_CATEGORY_DEFINITIONS,
  formatDateTime,
  formatPercent,
  formatScore,
  getDefectCategoryLabel,
  getDefectPatternSourceMeta,
  getReleaseVerdictMeta,
  safeJsonStringify,
} from '@/utils/format';

// -----------------------------------------------------------------------------
// 1. Reactive State (标签切换、异步加载与变异/基准/门禁/导出触发态)
// -----------------------------------------------------------------------------

const route = useRoute();
const router = useRouter();
const projectStore = useProjectStore();

const activeTab = ref<'patterns' | 'mutation' | 'benchmark' | 'release'>('patterns');
const loading = ref(false);
const runningMutation = ref(false);
const runningBenchmark = ref(false);
const runningReleaseCheck = ref(false);
const exportingFormat = ref<'html' | 'markdown' | null>(null);

const evolution = ref<EvolutionPayload>({
  defectPatterns: [],
  mutationRuns: [],
  benchmarkRuns: [],
});
const releaseDecisions = ref<ReleaseDecisionItem[]>([]);
const selectedPatternCategory = ref<string>('ALL');

/** 自定义防复发模式新建弹窗与行内启停切换状态 */
const patternDialogOpen = ref(false);
const savingPattern = ref(false);
const togglingPatternIds = ref<Record<string, boolean>>({});
const patternForm = reactive({
  name: '',
  signature: '',
  category: 'BUSINESS_RULE_VIOLATION',
  description: '',
  rootCauseTemplate: '',
  preventionRule: '',
  enabled: true,
});

// -----------------------------------------------------------------------------
// 2. Computed Derivations: Defect Patterns & Mutation Self-Evaluation
//    (缺陷模式库筛选与变异自评 ECharts 配置)
// -----------------------------------------------------------------------------

/** 当前选中分类下的跨项目缺陷模式列表 */
const filteredPatterns = computed(() => {
  if (selectedPatternCategory.value === 'ALL') return evolution.value.defectPatterns;
  return evolution.value.defectPatterns.filter(
    (p) => (p.category || '').toUpperCase() === selectedPatternCategory.value
  );
});

/** 统计全部 10 类缺陷分类各自已沉淀的模式条数 */
const categoryCounts = computed<Record<string, number>>(() => {
  const map: Record<string, number> = {};
  for (const cat of DEFECT_CATEGORY_DEFINITIONS) {
    map[cat.value] = 0;
  }
  for (const p of evolution.value.defectPatterns) {
    const key = (p.category || '').toUpperCase();
    map[key] = (map[key] || 0) + 1;
  }
  return map;
});

/** 最新一次变异自评运行记录（后端按创建时间倒序返回） */
const latestMutation = computed<MutationRunItem | null>(
  () => evolution.value.mutationRuns[0] ?? null
);

/** 归一化最新变异自评杀伤得分 (0..100%) */
const latestMutationScore = computed(() => {
  const raw = Number(latestMutation.value?.mutationScore ?? 0);
  if (!Number.isFinite(raw)) return 0;
  return raw > 0 && raw <= 1 ? Number((raw * 100).toFixed(1)) : Number(raw.toFixed(1));
});

/** 最新一次变异自评中包含的逐条变异体明细 */
const latestMutants = computed<MutantRecord[]>(() => {
  const raw = latestMutation.value?.mutantsJson;
  return Array.isArray(raw) ? raw : [];
});

/** 变异体杀伤率 (Kill Score) 仪表盘 ECharts 配置 */
const mutationGaugeOption = computed<EChartsOption>(() => ({
  series: [
    {
      type: 'gauge',
      startAngle: 205,
      endAngle: -25,
      min: 0,
      max: 100,
      radius: '92%',
      center: ['50%', '60%'],
      axisLine: {
        lineStyle: {
          width: 14,
          color: [
            [0.5, '#dc2626'],
            [0.75, '#d97706'],
            [1, '#15803d'],
          ],
        },
      },
      pointer: {
        itemStyle: { color: '#0f172a' },
      },
      axisTick: { distance: -14, length: 5, lineStyle: { color: '#ffffff', width: 1 } },
      splitLine: { distance: -14, length: 12, lineStyle: { color: '#ffffff', width: 2 } },
      axisLabel: { color: '#526071', distance: 20, fontSize: 12 },
      title: { offsetCenter: [0, '36%'], fontSize: 12, color: '#526071' },
      detail: {
        valueAnimation: true,
        offsetCenter: [0, '12%'],
        fontSize: 26,
        fontWeight: 700,
        color: '#0f172a',
        formatter: '{value}%',
      },
      data: [{ value: latestMutationScore.value, name: '变异体杀伤率 (Kill Score)' }],
    },
  ],
}));

/** 历史变异自评 Killed vs Survived 堆叠柱状图 ECharts 配置 */
const mutationBreakdownOption = computed<EChartsOption>(() => {
  const runs = [...evolution.value.mutationRuns].slice(0, 8).reverse();
  return {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    legend: { bottom: 0, textStyle: { fontSize: 12, color: '#475569' } },
    grid: { top: 20, left: 38, right: 16, bottom: 42 },
    xAxis: {
      type: 'category',
      data:
        runs.length > 0
          ? runs.map((r, i) => (r.createdAt ? formatDateTime(r.createdAt).slice(5, 16) : `批次 ${i + 1}`))
          : ['暂无记录'],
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
        name: '已击杀 (Killed)',
        type: 'bar',
        stack: 'mutants',
        barMaxWidth: 30,
        itemStyle: { color: '#15803d' },
        data: runs.length > 0 ? runs.map((r) => r.killedMutants) : [0],
      },
      {
        name: '存活盲区 (Survived)',
        type: 'bar',
        stack: 'mutants',
        barMaxWidth: 30,
        itemStyle: { color: '#dc2626' },
        data: runs.length > 0 ? runs.map((r) => r.survivedMutants) : [0],
      },
      {
        name: '超时 / 等价',
        type: 'bar',
        stack: 'mutants',
        barMaxWidth: 30,
        itemStyle: { color: '#94a3b8' },
        data: runs.length > 0 ? runs.map((r) => r.timeoutMutants + r.equivalentMutants) : [0],
      },
    ],
  };
});

// -----------------------------------------------------------------------------
// 3. Computed Derivations: 10-Category Seeded-Defect Benchmark (基准评测派生与柱图)
// -----------------------------------------------------------------------------

const latestBenchmark = computed<BenchmarkRunItem | null>(
  () => evolution.value.benchmarkRuns[0] ?? null
);

/**
 * 规范化最新一次 `BenchmarkRun` 的评测指标（检出率、误报率、复现率与 10 类分类拆解）。
 * Normalizes persisted `BenchmarkRun.metricsJson` for KPI cards and per-category bar chart.
 */
const latestBenchmarkMetrics = computed(() => {
  const run = latestBenchmark.value;
  const raw = (run?.metricsJson ?? {}) as BenchmarkMetrics;
  const scale = (v: unknown, fallback = 0): number => {
    const n = Number(v ?? fallback);
    if (!Number.isFinite(n)) return 0;
    return n > 0 && n <= 1 ? Number((n * 100).toFixed(1)) : Number(n.toFixed(1));
  };

  const breakdown: BenchmarkCategoryScore[] = Array.isArray(raw.categoryBreakdown)
    ? raw.categoryBreakdown
    : [];

  return {
    overallScore: scale(raw.overallScore ?? run?.currentScore, 0),
    detectionRate: scale(raw.detectionRate, 0),
    falsePositiveRate: scale(raw.falsePositiveRate, 0),
    precision: scale(raw.precision, 100),
    reproductionRate: scale(raw.reproductionRate ?? raw.reproMinimizationScore, 0),
    localizationAccuracy: scale(raw.localizationAccuracy, 0),
    totalSeeded: Number(raw.totalSeeded ?? 0) || 0,
    truePositives: Number(raw.truePositives ?? 0) || 0,
    falsePositives: Number(raw.falsePositives ?? 0) || 0,
    falseNegatives: Number(raw.falseNegatives ?? 0) || 0,
    categoryBreakdown: breakdown,
  };
});

/**
 * 10 类植入缺陷基准评测分项检出率柱状图 ECharts 配置。
 * Builds per-category detection rate bar chart across all 10 seeded defect categories.
 */
const benchmarkCategoryOption = computed<EChartsOption>(() => {
  const breakdown = latestBenchmarkMetrics.value.categoryBreakdown;
  const items =
    breakdown.length > 0
      ? breakdown
      : DEFECT_CATEGORY_DEFINITIONS.map((def) => ({
          category: def.value,
          seededCount: 0,
          detectedCount: 0,
          detectionRate: 0,
        }));

  return {
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'shadow' },
      formatter: (params: unknown) => {
        const arr = Array.isArray(params) ? params : [params];
        const first = arr[0] as { dataIndex?: number } | undefined;
        const idx = first?.dataIndex ?? 0;
        const row = items[idx];
        if (!row) return '';
        return `<div><strong>${getDefectCategoryLabel(row.category)}</strong><br/>检出率：${formatPercent(row.detectionRate)}<br/>命中：${row.detectedCount} / ${row.seededCount} 植入缺陷</div>`;
      },
    },
    grid: { top: 24, left: 46, right: 20, bottom: 72 },
    xAxis: {
      type: 'category',
      data: items.map((c) => getDefectCategoryLabel(c.category)),
      axisLabel: {
        fontSize: 12,
        color: '#334155',
        interval: 0,
        rotate: 24,
      },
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
        name: '缺陷检出率 (%)',
        type: 'bar',
        barMaxWidth: 32,
        data: items.map((c) => {
          const rate =
            c.detectionRate > 0 && c.detectionRate <= 1
              ? Number((c.detectionRate * 100).toFixed(1))
              : Number(c.detectionRate.toFixed(1));
          return {
            value: rate,
            itemStyle: {
              color: rate >= 80 ? '#15803d' : rate >= 50 ? '#2563eb' : '#d97706',
              borderRadius: [4, 4, 0, 0],
            },
          };
        }),
        label: {
          show: true,
          position: 'top',
          formatter: '{c}%',
          fontSize: 12,
          color: '#334155',
        },
      },
    ],
  };
});

// -----------------------------------------------------------------------------
// 4. Computed Derivations: Release Gate Decisions (发布门禁裁决与阻断项)
// -----------------------------------------------------------------------------

/** 最新一次发布门禁裁决记录 */
const latestRelease = computed<ReleaseDecisionItem | null>(
  () => releaseDecisions.value[0] ?? null
);

/** 最新发布门禁对应的语义徽章元数据 */
const latestReleaseMeta = computed(() =>
  getReleaseVerdictMeta(latestRelease.value?.verdict)
);

/**
 * 将 `reasonsJson` 规范化为逐条带通过/失败状态的门禁检查清单。
 * Normalizes gate checklist entries from either string lists or structured reason objects.
 */
const gateReasons = computed<Array<{ label: string; passed: boolean; detail: string }>>(() => {
  const raw = latestRelease.value?.reasonsJson;
  if (!raw) return [];
  const arr = Array.isArray(raw) ? raw : [raw];
  return arr.map((item, idx) => {
    if (typeof item === 'string') {
      const blocked = /block|fail|critical|超过|阻断|不足|低于/i.test(item);
      return { label: `门禁检查项 #${idx + 1}`, passed: !blocked, detail: item };
    }
    const obj = item as Record<string, unknown>;
    return {
      label: String(obj.rule ?? obj.name ?? obj.check ?? `门禁检查项 #${idx + 1}`),
      passed: obj.passed !== false && obj.status !== 'FAIL' && obj.status !== 'BLOCK',
      detail: String(obj.message ?? obj.reason ?? obj.detail ?? safeJsonStringify(obj, 0)),
    };
  });
});

/** 提取最新门禁裁决中的阻断缺陷清单 */
const blockingDefects = computed<Array<Record<string, unknown>>>(() => {
  const raw = latestRelease.value?.blockingDefectsJson;
  if (!Array.isArray(raw)) return [];
  return raw.map((item) =>
    typeof item === 'object' && item !== null
      ? (item as Record<string, unknown>)
      : { title: String(item) }
  );
});

// -----------------------------------------------------------------------------
// 5. Actions: Mutation, 10-Category Benchmark, Release Check & Report Export
//    (变异自评、基准评测、发布门禁评估与报告导出操作)
// -----------------------------------------------------------------------------

/** 打开「新增防复发模式」弹窗并重置表单 */
function openCreatePatternDialog() {
  patternForm.name = '';
  patternForm.signature = '';
  patternForm.category =
    selectedPatternCategory.value !== 'ALL'
      ? selectedPatternCategory.value
      : 'BUSINESS_RULE_VIOLATION';
  patternForm.description = '';
  patternForm.rootCauseTemplate = '';
  patternForm.preventionRule = '';
  patternForm.enabled = true;
  patternDialogOpen.value = true;
}

/**
 * 提交新建自定义防复发缺陷模式 (`POST /api/v1/projects/:id/defect-patterns`)。
 * Persists a manually authored custom DefectPattern and refreshes the pattern library.
 */
async function handleCreatePattern() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) return;
  if (!patternForm.name.trim()) {
    ElMessage.warning('请填写防复发模式名称');
    return;
  }
  savingPattern.value = true;
  try {
    const payload: CustomDefectPatternPayload = {
      name: patternForm.name.trim(),
      signature: patternForm.signature.trim() || undefined,
      category: patternForm.category,
      description: patternForm.description.trim() || undefined,
      rootCauseTemplate: patternForm.rootCauseTemplate.trim() || undefined,
      preventionRule: patternForm.preventionRule.trim() || undefined,
      enabled: patternForm.enabled,
    };
    await api.createDefectPattern(projectId, payload);
    ElMessage.success(`已新增防复发缺陷模式：${payload.name}`);
    patternDialogOpen.value = false;
    await loadAll();
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '新增防复发缺陷模式失败');
  } finally {
    savingPattern.value = false;
  }
}

/**
 * 行内切换缺陷模式启停状态 (`PATCH /api/v1/defect-patterns/:patternId`)。
 * Toggles `enabled` on a DefectPattern card and reverts optimistically on failure.
 */
async function handleTogglePatternEnabled(pat: DefectPatternItem, enabled: boolean) {
  togglingPatternIds.value = { ...togglingPatternIds.value, [pat.id]: true };
  try {
    const updated = await api.updateDefectPattern(pat.id, { enabled });
    pat.enabled = updated.enabled ?? enabled;
    ElMessage.success(`模式「${pat.name}」已${enabled ? '启用' : '停用'}`);
  } catch (err: unknown) {
    pat.enabled = !enabled;
    ElMessage.error(err instanceof Error ? err.message : '切换缺陷模式启用状态失败');
  } finally {
    togglingPatternIds.value = { ...togglingPatternIds.value, [pat.id]: false };
  }
}

/**
 * 删除人工沉淀或习得的自定义缺陷模式 (`DELETE /api/v1/defect-patterns/:patternId`)。
 * Built-in `CANONICAL` patterns are protected and cannot be deleted.
 */
async function handleDeletePattern(pat: DefectPatternItem) {
  if ((pat.source || 'CANONICAL').toUpperCase() === 'CANONICAL') {
    ElMessage.warning('内置 10 大经典缺陷模式不可删除，可通过启用开关停用');
    return;
  }
  try {
    await ElMessageBox.confirm(
      `确认删除防复发模式「${pat.name}」吗？删除后将不再参与同类风险扫描与用例防复发提示。`,
      '删除自定义缺陷模式',
      { type: 'warning', confirmButtonText: '确认删除', cancelButtonText: '取消' }
    );
    await api.deleteDefectPattern(pat.id);
    evolution.value.defectPatterns = evolution.value.defectPatterns.filter((p) => p.id !== pat.id);
    ElMessage.success(`已删除模式「${pat.name}」`);
  } catch (err: unknown) {
    if (err !== 'cancel') {
      ElMessage.error(err instanceof Error ? err.message : '删除缺陷模式失败');
    }
  }
}

/** 触发业务语义变异自评 (`POST /api/v1/projects/:id/mutation-runs`) */
async function handleTriggerMutation() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) return;
  runningMutation.value = true;
  try {
    await api.triggerMutationRun(projectId, {});
    ElMessage.success('变异自评 (aqa mutation) 已完成');
    await loadAll();
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '触发变异自评失败');
  } finally {
    runningMutation.value = false;
  }
}

/**
 * 执行 10 类植入缺陷基准评测 (`POST /api/v1/projects/:id/benchmark-runs`) 并持久化结果。
 * Executes the 10-category seeded-defect benchmark suite and reloads persisted benchmark history.
 */
async function handleTriggerBenchmark() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) return;
  runningBenchmark.value = true;
  try {
    const run = await api.triggerBenchmarkRun(projectId, {});
    ElMessage.success(
      `10 类植入缺陷基准评测完成：综合分 ${formatPercent(run.currentScore)}（${run.passed ? '达标' : '未达标'}）`
    );
    await loadAll();
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '执行 10 类植入缺陷基准评测失败');
  } finally {
    runningBenchmark.value = false;
  }
}

/** 触发发布门禁评估 (`POST /api/v1/projects/:id/release-check`) */
async function handleTriggerReleaseCheck() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) return;
  runningReleaseCheck.value = true;
  try {
    const decision = await api.triggerReleaseCheck(projectId, {});
    ElMessage.success(`发布门禁评估完成：${decision.verdict}`);
    await loadAll();
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '执行发布门禁评估失败');
  } finally {
    runningReleaseCheck.value = false;
  }
}

/**
 * 导出当前项目的完整发布评估报告（HTML 或 Markdown 文件下载）。
 * Downloads the standalone HTML or Markdown release assessment report.
 */
async function handleExportReleaseReport(format: 'html' | 'markdown') {
  const projectId = projectStore.currentProjectId;
  if (!projectId) return;
  exportingFormat.value = format;
  try {
    const { filename } = await api.exportProjectReport(
      projectId,
      format,
      projectStore.currentProject?.slug
    );
    ElMessage.success(`发布评估报告已导出：${filename}`);
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '导出发布评估报告失败');
  } finally {
    exportingFormat.value = null;
  }
}

/** 并行加载缺陷模式库、变异自评、基准测试与发布门禁历史记录 */
async function loadAll() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) {
    evolution.value = { defectPatterns: [], mutationRuns: [], benchmarkRuns: [] };
    releaseDecisions.value = [];
    return;
  }
  loading.value = true;
  try {
    const [evo, rels] = await Promise.all([
      api.getEvolution(projectId),
      api.listReleaseDecisions(projectId),
    ]);
    evolution.value = {
      defectPatterns: evo?.defectPatterns ?? [],
      mutationRuns: evo?.mutationRuns ?? [],
      benchmarkRuns: evo?.benchmarkRuns ?? [],
    };
    releaseDecisions.value = rels;
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '加载质量进化中心数据失败');
  } finally {
    loading.value = false;
  }
}

// 同步路由 query `?tab=patterns|mutation|benchmark|release`
watch(
  () => route.query.tab,
  (tab) => {
    if (tab === 'patterns' || tab === 'mutation' || tab === 'benchmark' || tab === 'release') {
      activeTab.value = tab;
    }
  },
  { immediate: true }
);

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
        <h1 class="aqa-page-title">质量进化中心</h1>
        <p class="aqa-page-subtitle">
          10 类跨项目缺陷模式库沉淀、业务语义变异自评 (aqa mutation)、10 类植入缺陷基准评测 (aqa benchmark) 与发布门禁裁决
        </p>
      </div>
      <div class="aqa-toolbar-group">
        <el-button :icon="Refresh" :loading="loading" @click="loadAll">
          刷新数据
        </el-button>
      </div>
    </div>

    <EmptyProjectBanner v-if="!projectStore.currentProjectId" />

    <template v-else>
      <div v-loading="loading" class="aqa-card">
        <el-tabs v-model="activeTab">
          <!-- Tab 1: 10 类缺陷模式库 -->
          <el-tab-pane name="patterns">
            <template #label>
              <span class="tab-label">
                <el-icon><Collection /></el-icon>
                10 类缺陷模式库 ({{ evolution.defectPatterns.length }})
              </span>
            </template>

            <div class="tab-action-bar">
              <div class="text-muted">
                融合内置 10 大缺陷模式、历史故障人工沉淀与自动习得模式，持续驱动测试用例防复发生成与同类风险扫描
              </div>
              <el-button type="primary" :icon="Plus" @click="openCreatePatternDialog">
                新增防复发模式
              </el-button>
            </div>

            <div class="cat-pills">
              <button
                type="button"
                class="cat-chip"
                :class="{ 'is-active': selectedPatternCategory === 'ALL' }"
                @click="selectedPatternCategory = 'ALL'"
              >
                全部分类 ({{ evolution.defectPatterns.length }})
              </button>
              <button
                v-for="cat in DEFECT_CATEGORY_DEFINITIONS"
                :key="cat.value"
                type="button"
                class="cat-chip"
                :class="{ 'is-active': selectedPatternCategory === cat.value }"
                @click="selectedPatternCategory = cat.value"
              >
                {{ cat.label }}
                <span class="tabular-nums">({{ categoryCounts[cat.value] ?? 0 }})</span>
              </button>
            </div>

            <div v-if="filteredPatterns.length > 0" class="pattern-grid">
              <div
                v-for="pat in filteredPatterns"
                :key="pat.id"
                class="pattern-card"
                :class="{ 'is-disabled': pat.enabled === false }"
              >
                <div class="pattern-head">
                  <div class="pattern-title-wrap">
                    <strong>{{ pat.name }}</strong>
                    <div class="pattern-badges">
                      <span
                        class="aqa-pill"
                        :class="getDefectPatternSourceMeta(pat.source).pillClass"
                      >
                        {{ getDefectPatternSourceMeta(pat.source).label }}
                      </span>
                      <span class="aqa-pill aqa-pill--neutral">
                        {{ getDefectCategoryLabel(pat.category) }}
                      </span>
                    </div>
                  </div>
                  <div class="pattern-controls">
                    <el-switch
                      :model-value="pat.enabled !== false"
                      size="small"
                      :loading="Boolean(togglingPatternIds[pat.id])"
                      @change="(val: string | number | boolean) => handleTogglePatternEnabled(pat, Boolean(val))"
                    />
                    <el-button
                      v-if="(pat.source || 'CANONICAL').toUpperCase() !== 'CANONICAL'"
                      link
                      type="danger"
                      size="small"
                      :icon="Delete"
                      @click="handleDeletePattern(pat)"
                    >
                      删除
                    </el-button>
                  </div>
                </div>
                <div class="pattern-meta">
                  <span class="mono-text">{{ pat.signature }}</span>
                  <span class="tabular-nums">命中 {{ pat.occurrenceCount }} 次</span>
                </div>
                <p class="pattern-desc">{{ pat.description || '跨项目复用的缺陷识别与预防策略' }}</p>
                <div v-if="pat.rootCauseTemplate" class="pattern-box">
                  <span class="box-label">根因模式模板</span>
                  <p>{{ pat.rootCauseTemplate }}</p>
                </div>
                <div v-if="pat.preventionRule" class="pattern-box">
                  <span class="box-label">可复用测试与预防策略</span>
                  <p>{{ pat.preventionRule }}</p>
                </div>
              </div>
            </div>

            <el-empty v-else description="当前分类暂无已沉淀缺陷模式" />
          </el-tab-pane>

          <!-- Tab 2: 业务语义变异自评 -->
          <el-tab-pane name="mutation">
            <template #label>
              <span class="tab-label">
                <el-icon><DataAnalysis /></el-icon>
                变异自评 (aqa mutation · {{ evolution.mutationRuns.length }})
              </span>
            </template>

            <div class="tab-action-bar">
              <div class="text-muted">
                向目标业务接口与校验规则注入受控语义变异，量化测试套件对真实缺陷的捕获能力
              </div>
              <el-button
                type="primary"
                :icon="VideoPlay"
                :loading="runningMutation"
                @click="handleTriggerMutation"
              >
                触发新一轮变异自评 (aqa mutation)
              </el-button>
            </div>

            <div class="aqa-kpi-grid" style="margin-bottom: 16px">
              <div class="aqa-kpi-card">
                <div class="aqa-kpi-label">变异体总数</div>
                <div class="aqa-kpi-value">{{ latestMutation?.totalMutants ?? 0 }}</div>
                <div class="aqa-kpi-meta">作用范围：{{ latestMutation?.targetScope || '-' }}</div>
              </div>
              <div class="aqa-kpi-card">
                <div class="aqa-kpi-label">已击杀 (Killed)</div>
                <div class="aqa-kpi-value text-success">{{ latestMutation?.killedMutants ?? 0 }}</div>
                <div class="aqa-kpi-meta">被现有断言准确拦截</div>
              </div>
              <div class="aqa-kpi-card">
                <div class="aqa-kpi-label">存活逃逸 (Survived)</div>
                <div class="aqa-kpi-value text-danger">{{ latestMutation?.survivedMutants ?? 0 }}</div>
                <div class="aqa-kpi-meta">代表断言覆盖盲区</div>
              </div>
              <div class="aqa-kpi-card">
                <div class="aqa-kpi-label">超时 / 等价变异体</div>
                <div class="aqa-kpi-value">
                  {{ (latestMutation?.timeoutMutants ?? 0) + (latestMutation?.equivalentMutants ?? 0) }}
                </div>
                <div class="aqa-kpi-meta">
                  超时 {{ latestMutation?.timeoutMutants ?? 0 }} · 等价 {{ latestMutation?.equivalentMutants ?? 0 }}
                </div>
              </div>
            </div>

            <div class="aqa-grid-2" style="margin-bottom: 16px">
              <div class="sub-panel">
                <h3 class="sub-heading">Kill Score 杀伤率仪表盘</h3>
                <EChartBox :option="mutationGaugeOption" height="270px" />
              </div>
              <div class="sub-panel">
                <h3 class="sub-heading">Killed vs Survived 变异体分布</h3>
                <EChartBox :option="mutationBreakdownOption" height="270px" />
              </div>
            </div>

            <div v-if="latestMutants.length > 0" class="sub-panel">
              <h3 class="sub-heading">最新变异体明细 ({{ latestMutants.length }})</h3>
              <el-table :data="latestMutants" size="small" stripe>
                <el-table-column label="变异体 ID" width="160">
                  <template #default="{ row }">
                    <span class="mono-text">{{ row.mutantId || row.id || '-' }}</span>
                  </template>
                </el-table-column>
                <el-table-column label="变异体名称 / 算子" min-width="190" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.name || row.operator || row.type || '-' }}</template>
                </el-table-column>
                <el-table-column label="类别 / 目标位置" width="180" show-overflow-tooltip>
                  <template #default="{ row }">
                    <span v-if="row.category" class="aqa-pill aqa-pill--info">
                      {{ getDefectCategoryLabel(row.category) }}
                    </span>
                    <span v-else class="mono-text">{{ row.target || row.location || '-' }}</span>
                  </template>
                </el-table-column>
                <el-table-column label="结果" width="120">
                  <template #default="{ row }">
                    <span
                      class="aqa-pill"
                      :class="
                        row.status === 'KILLED'
                          ? 'aqa-pill--success'
                          : row.status === 'SURVIVED'
                            ? 'aqa-pill--danger'
                            : 'aqa-pill--neutral'
                      "
                    >
                      {{ row.status || 'UNKNOWN' }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="击杀用例 / 盲区说明" min-width="240" show-overflow-tooltip>
                  <template #default="{ row }">
                    <span v-if="Array.isArray(row.killedByTestIds) && row.killedByTestIds.length > 0" class="mono-text">
                      {{ row.killedByTestIds.join(', ') }}
                    </span>
                    <span v-else>
                      {{ row.blindSpotReason || row.killedBy || row.reason || row.description || '-' }}
                    </span>
                  </template>
                </el-table-column>
              </el-table>
            </div>
          </el-tab-pane>

          <!-- Tab 3: 10 类植入缺陷基准评测 (Benchmark) -->
          <el-tab-pane name="benchmark">
            <template #label>
              <span class="tab-label">
                <el-icon><Trophy /></el-icon>
                基准测试 (aqa benchmark · {{ evolution.benchmarkRuns.length }})
              </span>
            </template>

            <div class="tab-action-bar">
              <div class="text-muted">
                基于 10 类标准植入缺陷基线 (qaq/benchmark/) 量化平台的真实检出率、误报率、根因定位准确度与最小复现率
              </div>
              <el-button
                type="primary"
                :icon="Trophy"
                :loading="runningBenchmark"
                @click="handleTriggerBenchmark"
              >
                执行 10 类植入缺陷基准评测
              </el-button>
            </div>

            <template v-if="latestBenchmark">
              <!-- 最新一次基准评测核心 KPI 栏 -->
              <div class="aqa-kpi-grid" style="margin-bottom: 16px">
                <div class="aqa-kpi-card">
                  <div class="aqa-kpi-label">
                    <span>基准综合得分</span>
                    <span class="aqa-pill" :class="latestBenchmark.passed ? 'aqa-pill--success' : 'aqa-pill--danger'">
                      {{ latestBenchmark.passed ? '达标' : '回退' }}
                    </span>
                  </div>
                  <div class="aqa-kpi-value">{{ latestBenchmarkMetrics.overallScore.toFixed(1) }}%</div>
                  <div class="aqa-kpi-meta">
                    套件：{{ latestBenchmark.suite }} · {{ formatDateTime(latestBenchmark.createdAt) }}
                  </div>
                </div>

                <div class="aqa-kpi-card">
                  <div class="aqa-kpi-label">缺陷检出率 (Detection Rate)</div>
                  <div class="aqa-kpi-value text-success">
                    {{ latestBenchmarkMetrics.detectionRate.toFixed(1) }}%
                  </div>
                  <div class="aqa-kpi-meta">
                    命中 {{ latestBenchmarkMetrics.truePositives }} / {{ latestBenchmarkMetrics.totalSeeded }} 植入缺陷
                  </div>
                </div>

                <div class="aqa-kpi-card">
                  <div class="aqa-kpi-label">误报率 (False Positive Rate)</div>
                  <div
                    class="aqa-kpi-value"
                    :class="latestBenchmarkMetrics.falsePositiveRate > 15 ? 'text-danger' : 'text-success'"
                  >
                    {{ latestBenchmarkMetrics.falsePositiveRate.toFixed(1) }}%
                  </div>
                  <div class="aqa-kpi-meta">
                    误报 {{ latestBenchmarkMetrics.falsePositives }} 例 · 精确率 {{ latestBenchmarkMetrics.precision.toFixed(1) }}%
                  </div>
                </div>

                <div class="aqa-kpi-card">
                  <div class="aqa-kpi-label">复现最小化 / 定位准确率</div>
                  <div class="aqa-kpi-value">
                    {{ latestBenchmarkMetrics.reproductionRate.toFixed(1) }}%
                  </div>
                  <div class="aqa-kpi-meta">
                    根因模块定位准确度：{{ latestBenchmarkMetrics.localizationAccuracy.toFixed(1) }}%
                  </div>
                </div>
              </div>

              <!-- 10 类缺陷分项检出率柱状图 -->
              <div class="sub-panel" style="margin-bottom: 16px">
                <div class="sub-heading-row">
                  <h3 class="sub-heading">10 类植入缺陷分项检出率分布 (Per-Category Breakdown)</h3>
                  <span class="text-muted tabular-nums">
                    覆盖 10 大缺陷分类 · 漏检 {{ latestBenchmarkMetrics.falseNegatives }} 例
                  </span>
                </div>
                <EChartBox :option="benchmarkCategoryOption" height="320px" />
              </div>
            </template>

            <el-empty
              v-else
              description="尚未执行 10 类植入缺陷基准评测，请点击右上角按钮运行并持久化评测基线"
              style="margin-bottom: 16px"
            />

            <!-- 历史基准测试持久化记录台账 -->
            <div v-if="evolution.benchmarkRuns.length > 0" class="sub-panel">
              <h3 class="sub-heading">历史基准评测持久化记录 ({{ evolution.benchmarkRuns.length }})</h3>
              <el-table :data="evolution.benchmarkRuns" size="small" stripe>
                <el-table-column prop="name" label="评测名称" min-width="190" />
                <el-table-column prop="suite" label="基准套件" width="160">
                  <template #default="{ row }"><span class="mono-text">{{ row.suite }}</span></template>
                </el-table-column>
                <el-table-column label="基线 -> 当前综合分" width="170">
                  <template #default="{ row }">
                    <span class="tabular-nums">
                      {{ row.baselineScore !== null && row.baselineScore !== undefined ? formatPercent(row.baselineScore) : '-' }}
                      -> {{ formatPercent(row.currentScore) }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="检出 / 误报 / 复现" width="210">
                  <template #default="{ row }">
                    <span class="tabular-nums">
                      {{ formatPercent((row.metricsJson as BenchmarkMetrics | undefined)?.detectionRate ?? 0) }} /
                      {{ formatPercent((row.metricsJson as BenchmarkMetrics | undefined)?.falsePositiveRate ?? 0) }} /
                      {{ formatPercent((row.metricsJson as BenchmarkMetrics | undefined)?.reproductionRate ?? (row.metricsJson as BenchmarkMetrics | undefined)?.reproMinimizationScore ?? 0) }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="结论" width="95">
                  <template #default="{ row }">
                    <span class="aqa-pill" :class="row.passed ? 'aqa-pill--success' : 'aqa-pill--danger'">
                      {{ row.passed ? '达标' : '回退' }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="评测时间" width="175">
                  <template #default="{ row }">
                    <span class="tabular-nums">{{ formatDateTime(row.createdAt) }}</span>
                  </template>
                </el-table-column>
              </el-table>
            </div>
          </el-tab-pane>

          <!-- Tab 4: 发布门禁决策与报告导出 -->
          <el-tab-pane name="release">
            <template #label>
              <span class="tab-label">
                <el-icon><Finished /></el-icon>
                发布门禁决策 (aqa release-check · {{ releaseDecisions.length }})
              </span>
            </template>

            <div class="tab-action-bar">
              <div class="text-muted">
                综合严重缺陷、业务规则偏差、覆盖率阈值与变异得分输出自动化发布准入决策，支持一键导出评估报告
              </div>
              <div class="aqa-toolbar-group">
                <el-button
                  :icon="Download"
                  :loading="exportingFormat === 'html'"
                  @click="handleExportReleaseReport('html')"
                >
                  导出发布评估报告 (HTML)
                </el-button>
                <el-button
                  :icon="Document"
                  :loading="exportingFormat === 'markdown'"
                  @click="handleExportReleaseReport('markdown')"
                >
                  导出发布评估报告 (MD)
                </el-button>
                <el-button
                  type="primary"
                  :icon="Finished"
                  :loading="runningReleaseCheck"
                  @click="handleTriggerReleaseCheck"
                >
                  执行发布门禁评估 (aqa release-check)
                </el-button>
              </div>
            </div>

            <template v-if="latestRelease">
              <div class="release-hero">
                <div class="release-hero-left">
                  <span class="aqa-pill" :class="latestReleaseMeta.pillClass">
                    <el-icon :size="14">
                      <CircleCheckFilled v-if="latestRelease.verdict === 'ALLOW'" />
                      <CircleCloseFilled v-else-if="latestRelease.verdict === 'BLOCK'" />
                      <WarningFilled v-else />
                    </el-icon>
                    {{ latestReleaseMeta.label }}
                  </span>
                  <div class="release-meta tabular-nums">
                    评估器：{{ latestRelease.decidedBy }} · 决策时间：{{ formatDateTime(latestRelease.decidedAt) }}
                  </div>
                </div>
                <div class="release-risk">
                  <span class="risk-label">综合发布风险分</span>
                  <strong class="risk-score tabular-nums">{{ formatScore(latestRelease.riskScore) }} / 100</strong>
                </div>
              </div>

              <div class="aqa-grid-2" style="margin-bottom: 16px">
                <div class="sub-panel">
                  <h3 class="sub-heading">门禁检查清单 (Gate Checklist)</h3>
                  <div v-if="gateReasons.length > 0" class="checklist">
                    <div v-for="(item, idx) in gateReasons" :key="idx" class="check-row">
                      <el-icon :size="16" :color="item.passed ? '#15803d' : '#b91c1c'">
                        <CircleCheckFilled v-if="item.passed" />
                        <CircleCloseFilled v-else />
                      </el-icon>
                      <div class="check-copy">
                        <strong>{{ item.label }}</strong>
                        <span>{{ item.detail }}</span>
                      </div>
                    </div>
                  </div>
                  <span v-else class="text-muted">无详细检查条目</span>
                </div>

                <div class="sub-panel">
                  <div class="sub-heading-row">
                    <h3 class="sub-heading">阻断缺陷清单 ({{ blockingDefects.length }})</h3>
                    <el-button link type="primary" @click="router.push('/defects')">
                      前往缺陷中心
                    </el-button>
                  </div>
                  <el-table v-if="blockingDefects.length > 0" :data="blockingDefects" size="small" border>
                    <el-table-column prop="title" label="缺陷标题" min-width="180" show-overflow-tooltip />
                    <el-table-column prop="severity" label="级别" width="100" />
                    <el-table-column prop="category" label="分类" width="130" />
                  </el-table>
                  <el-empty v-else :image-size="48" description="无阻断发布的严重缺陷" />
                </div>
              </div>
            </template>

            <el-empty v-else description="尚未执行发布门禁评估，请点击上方按钮触发 aqa release-check" />

            <div v-if="releaseDecisions.length > 0" class="sub-panel">
              <h3 class="sub-heading">历史发布门禁决策记录</h3>
              <el-table :data="releaseDecisions" size="small" stripe>
                <el-table-column label="裁决" width="150">
                  <template #default="{ row }">
                    <span class="aqa-pill" :class="getReleaseVerdictMeta(row.verdict).pillClass">
                      {{ getReleaseVerdictMeta(row.verdict).label }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="风险分" width="100">
                  <template #default="{ row }">
                    <span class="tabular-nums">{{ formatScore(row.riskScore) }}</span>
                  </template>
                </el-table-column>
                <el-table-column prop="decidedBy" label="评估引擎" width="160" />
                <el-table-column label="决策时间" width="180">
                  <template #default="{ row }">
                    <span class="tabular-nums">{{ formatDateTime(row.decidedAt) }}</span>
                  </template>
                </el-table-column>
                <el-table-column label="摘要" min-width="240" show-overflow-tooltip>
                  <template #default="{ row }">
                    {{ safeJsonStringify(row.reasonsJson, 0) }}
                  </template>
                </el-table-column>
              </el-table>
            </div>
          </el-tab-pane>
        </el-tabs>
      </div>
    </template>

    <!-- 新增自定义防复发缺陷模式弹窗 -->
    <el-dialog
      v-model="patternDialogOpen"
      title="新增防复发缺陷模式"
      width="680px"
      destroy-on-close
    >
      <el-form label-position="top" class="pattern-dialog-form">
        <div class="pattern-form-grid-2">
          <el-form-item label="模式名称" required>
            <el-input
              v-model="patternForm.name"
              placeholder="例如：跨部门单据编号全局唯一性校验缺失"
            />
          </el-form-item>
          <el-form-item label="所属 10 类缺陷分类" required>
            <el-select v-model="patternForm.category" style="width: 100%">
              <el-option
                v-for="cat in DEFECT_CATEGORY_DEFINITIONS"
                :key="cat.value"
                :label="cat.label"
                :value="cat.value"
              />
            </el-select>
          </el-form-item>
        </div>

        <div class="pattern-form-grid-2">
          <el-form-item label="模式唯一签名 (可选，留空自动生成)">
            <el-input
              v-model="patternForm.signature"
              placeholder="例如：PAT_MANUAL_CONTRACT_UNIQUE"
            />
          </el-form-item>
          <el-form-item label="启用状态">
            <el-switch v-model="patternForm.enabled" active-text="启用防复发" inactive-text="暂不启用" />
          </el-form-item>
        </div>

        <el-form-item label="失效机制与触发条件描述">
          <el-input
            v-model="patternForm.description"
            type="textarea"
            :rows="2"
            placeholder="说明该类历史缺陷的触发场景、业务危害与典型表征..."
          />
        </el-form-item>

        <el-form-item label="根因模式模板 (rootCauseTemplate)">
          <el-input
            v-model="patternForm.rootCauseTemplate"
            type="textarea"
            :rows="2"
            placeholder="提炼可复用的代码/SQL/状态机根因诊断模板..."
          />
        </el-form-item>

        <el-form-item label="可复用防复发规则与测试策略 (preventionRule)">
          <el-input
            v-model="patternForm.preventionRule"
            type="textarea"
            :rows="3"
            placeholder="定义未来测试生成与上线门禁必须强制校验的防复发约束..."
          />
        </el-form-item>
      </el-form>

      <template #footer>
        <el-button @click="patternDialogOpen = false">取消</el-button>
        <el-button type="primary" :loading="savingPattern" @click="handleCreatePattern">
          创建防复发模式
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
/* -------------------------------------------------------------------------- */
/* 1. 顶部标签与通用辅助样式                                                     */
/* -------------------------------------------------------------------------- */

/* 标签页图标与文字横向居中对齐 */
.tab-label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

/* 语义状态文字色 */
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

/* 子模块顶部操作说明条（变异 / 基准 / 发布门禁共用） */
.tab-action-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 16px;
  padding: 12px 14px;
  border-radius: 8px;
  background: var(--aqa-bg-subtle);
  border: 1px solid var(--aqa-border);
}

/* -------------------------------------------------------------------------- */
/* 2. 10 类缺陷模式库卡片样式                                                    */
/* -------------------------------------------------------------------------- */

/* 10 类缺陷分类胶囊筛选栏 */
.cat-pills {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 16px;
}

.cat-chip {
  padding: 5px 12px;
  border-radius: 999px;
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-surface);
  color: var(--aqa-ink-secondary);
  font-size: 12px;
  cursor: pointer;
}

.cat-chip:hover {
  border-color: var(--aqa-primary);
}

/* 激活态分类芯片使用主品牌蓝高对比反白 */
.cat-chip.is-active {
  background: var(--aqa-primary);
  border-color: var(--aqa-primary);
  color: #ffffff;
}

/* 模式卡片自适应网格 */
.pattern-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
  gap: 14px;
}

.pattern-card {
  border: 1px solid var(--aqa-border);
  border-radius: var(--aqa-radius-md);
  padding: 14px 16px;
  background: var(--aqa-bg-subtle);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.pattern-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
}

.pattern-title-wrap {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.pattern-badges {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.pattern-controls {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.pattern-card.is-disabled {
  opacity: 0.68;
}

.pattern-dialog-form {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.pattern-form-grid-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

@media (max-width: 680px) {
  .pattern-form-grid-2 {
    grid-template-columns: 1fr;
  }
}

.pattern-meta {
  display: flex;
  justify-content: space-between;
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

.pattern-desc {
  margin: 0;
  font-size: 13px;
  color: var(--aqa-ink-secondary);
}

/* 根因模板与预防策略内嵌说明框 */
.pattern-box {
  padding: 8px 10px;
  border-radius: 6px;
  background: var(--aqa-bg-surface);
  border: 1px solid var(--aqa-border);
}

.box-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--aqa-ink-muted);
}

.pattern-box p {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--aqa-ink-secondary);
}

/* -------------------------------------------------------------------------- */
/* 3. 变异自评、基准测试与发布门禁面板样式                                        */
/* -------------------------------------------------------------------------- */

/* 次级内容分组容器 */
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
  margin-bottom: 10px;
}

.sub-heading {
  margin: 0 0 10px;
  font-size: 14px;
  font-weight: 600;
  color: var(--aqa-ink-primary);
}

.sub-heading-row .sub-heading {
  margin-bottom: 0;
}

/* 发布门禁裁决顶部概览横幅 */
.release-hero {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
  padding: 16px 18px;
  border-radius: var(--aqa-radius-md);
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-subtle);
  margin-bottom: 16px;
}

.release-hero-left {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.release-meta {
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

/* 综合发布风险分右对齐展示块 */
.release-risk {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 2px;
}

.risk-label {
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

.risk-score {
  font-size: 24px;
  color: var(--aqa-ink-primary);
}

/* 门禁逐项检查清单 */
.checklist {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.check-row {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 10px 12px;
  border-radius: 6px;
  background: var(--aqa-bg-surface);
  border: 1px solid var(--aqa-border);
}

.check-copy {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 13px;
}

.check-copy span {
  font-size: 12px;
  color: var(--aqa-ink-secondary);
}
</style>

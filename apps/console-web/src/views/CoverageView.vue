<script setup lang="ts">
/**
 * @fileoverview 14 维业务覆盖率分析与盲区一键补测视图 (Module 9: Coverage Analysis Center)
 * 14-Dimension Business & Technical Coverage Analysis and One-Click Blind-Spot Auto-Fill View.
 *
 * 核心能力：
 * 1. 基于已发现范围（绝不虚报未探索区域）计算并呈现全部 14 维业务/技术覆盖率与中文口径说明；
 * 2. 14 维全景覆盖雷达图 + 历史趋势折线图（ECharts）；
 * 3. 高优测试盲区清单（支持按优先级筛选及单点定向跳转自主测试）；
 * 4. 「一键补测盲区」闭环行动（`POST /api/v1/projects/:id/coverage/fill-blind-spots`），
 *    展示新生成的定向 DSL 用例清单并提供跳转测试资产中心与自主测试中心的快捷入口。
 */

import { computed, ref, watch } from 'vue';
import { useRouter } from 'vue-router';
import { ElMessage } from 'element-plus';
import {
  CircleCheckFilled,
  Cpu,
  DataLine,
  Files,
  MagicStick,
  PieChart,
  Refresh,
  WarningFilled,
} from '@element-plus/icons-vue';
import type { EChartsOption } from 'echarts';
import { api } from '@/api/client';
import { useProjectStore } from '@/stores/project';
import EChartBox from '@/components/EChartBox.vue';
import EmptyProjectBanner from '@/components/EmptyProjectBanner.vue';
import type {
  BlindSpotItem,
  CoveragePayload,
  FillBlindSpotsResult,
} from '@/types/domain';
import {
  extractCoverage14Dimensions,
  formatDateTime,
  formatPercent,
  formatScore,
  getCoverageDimensionLabel,
} from '@/utils/format';

// -----------------------------------------------------------------------------
// 1. Reactive State (覆盖快照、盲区筛选与一键补测结果状态)
// -----------------------------------------------------------------------------

const router = useRouter();
const projectStore = useProjectStore();

const loading = ref(false);
const coverage = ref<CoveragePayload | null>(null);
const blindSpotPriorityFilter = ref('ALL');

/** 一键补测盲区请求状态与最新产出结果 */
const fillingBlindSpots = ref(false);
const fillResult = ref<FillBlindSpotsResult | null>(null);

// -----------------------------------------------------------------------------
// 2. Computed Metrics & ECharts Options (14 维指标、雷达图与趋势折线图)
// -----------------------------------------------------------------------------

/** 提取归一化后的 14 维业务覆盖指标（含中英文名称、口径说明与分母计数） */
const dimensions = computed(() => extractCoverage14Dimensions(coverage.value?.latest));

/** 综合覆盖率得分 (0..100) */
const overallScore = computed(() => {
  const latest = coverage.value?.latest;
  if (latest && latest.overallScore !== undefined && latest.overallScore !== null) {
    return Number(latest.overallScore) <= 1 && Number(latest.overallScore) > 0
      ? Number((Number(latest.overallScore) * 100).toFixed(1))
      : Number(Number(latest.overallScore).toFixed(1));
  }
  const vals = dimensions.value.map((d) => d.value);
  if (vals.length === 0) return 0;
  return Number((vals.reduce((a, b) => a + b, 0) / vals.length).toFixed(1));
});

/** 当前快照识别出的全部测试盲区（按优先级下拉条件筛选） */
const allBlindSpots = computed<BlindSpotItem[]>(() => {
  const fromRoot = coverage.value?.blindSpots ?? [];
  const fromSnap = coverage.value?.latest?.blindSpotsJson ?? [];
  return fromRoot.length > 0 ? fromRoot : Array.isArray(fromSnap) ? fromSnap : [];
});

const blindSpots = computed<BlindSpotItem[]>(() => {
  const list = allBlindSpots.value;
  if (blindSpotPriorityFilter.value === 'ALL') return list;
  return list.filter((b) => {
    const raw = (b.priority || b.severity || 'P1').toUpperCase();
    if (blindSpotPriorityFilter.value === 'P0') return raw === 'P0' || raw === 'CRITICAL';
    if (blindSpotPriorityFilter.value === 'P1') return raw === 'P1' || raw === 'HIGH';
    return raw === 'P2' || raw === 'MEDIUM' || raw === 'LOW';
  });
});

/** 达标维度 (>=80%) 与低覆盖预警维度 (<50%) 统计 */
const highCoverCount = computed(() => dimensions.value.filter((d) => d.value >= 80).length);
const lowCoverCount = computed(() => dimensions.value.filter((d) => d.value < 50).length);

/** 14 维业务覆盖全景雷达图配置 */
const radarOption = computed<EChartsOption>(() => {
  const dims = dimensions.value;
  return {
    tooltip: { trigger: 'item' },
    radar: {
      radius: '66%',
      splitNumber: 5,
      axisName: {
        color: '#1e293b',
        fontSize: 12,
      },
      splitArea: {
        areaStyle: { color: ['#ffffff', '#f8fafc'] },
      },
      indicator: dims.map((d) => ({ name: d.label, max: 100 })),
    },
    series: [
      {
        name: '14 维业务覆盖率',
        type: 'radar',
        data: [
          {
            name: '最新快照 (%)',
            value: dims.map((d) => d.value),
            symbol: 'circle',
            symbolSize: 6,
            lineStyle: { color: '#2563eb', width: 2 },
            itemStyle: { color: '#2563eb' },
            areaStyle: { color: 'rgba(37, 99, 235, 0.18)' },
          },
        ],
      },
    ],
  };
});

/** 覆盖率与变异得分多快照历史趋势折线图配置 */
const historyTrendOption = computed<EChartsOption>(() => {
  const hist = [...(coverage.value?.history ?? [])].reverse();
  const labels = hist.map((s, idx) =>
    s.createdAt ? formatDateTime(s.createdAt).slice(5, 16) : `快照 #${idx + 1}`
  );
  const scaleVal = (v: unknown) => {
    const num = Number(v ?? 0);
    if (!Number.isFinite(num)) return 0;
    return num > 0 && num <= 1 ? Number((num * 100).toFixed(1)) : Number(num.toFixed(1));
  };

  return {
    tooltip: { trigger: 'axis' },
    legend: { bottom: 0, textStyle: { fontSize: 12, color: '#475569' } },
    grid: { top: 20, left: 42, right: 20, bottom: 42 },
    xAxis: {
      type: 'category',
      data: labels.length > 0 ? labels : ['当前基线'],
      axisLabel: { fontSize: 12, color: '#526071' },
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
        name: '综合覆盖率',
        type: 'line',
        smooth: true,
        data: hist.length > 0 ? hist.map((s) => scaleVal(s.overallScore)) : [overallScore.value],
        itemStyle: { color: '#2563eb' },
        lineStyle: { width: 2.5 },
      },
      {
        name: '业务规则覆盖',
        type: 'line',
        smooth: true,
        data:
          hist.length > 0
            ? hist.map((s) => scaleVal(s.businessRuleCoverage))
            : [dimensions.value.find((d) => d.key === 'businessRule')?.value ?? 0],
        itemStyle: { color: '#15803d' },
      },
      {
        name: '变异得分',
        type: 'line',
        smooth: true,
        data:
          hist.length > 0
            ? hist.map((s) => scaleVal(s.mutationScore))
            : [dimensions.value.find((d) => d.key === 'mutationScore')?.value ?? 0],
        itemStyle: { color: '#d97706' },
      },
    ],
  };
});

// -----------------------------------------------------------------------------
// 3. Semantic Helpers & Blind-Spot Auto-Fill Actions (辅助函数与盲区补测交互)
// -----------------------------------------------------------------------------

/** 根据维度覆盖率阈值返回语义进度条配色（>=80 绿 / >=50 蓝 / <50 琥珀） */
function getProgressColor(val: number): string {
  if (val >= 80) return '#15803d';
  if (val >= 50) return '#2563eb';
  return '#d97706';
}

/** 根据测试盲区优先级/严重度返回胶囊语义样式 */
function getBlindSpotPriorityClass(priority: string | undefined): string {
  const upper = (priority || 'P1').toUpperCase();
  if (upper === 'P0' || upper === 'CRITICAL' || upper === 'HIGH') return 'aqa-pill--danger';
  if (upper === 'P1' || upper === 'MEDIUM') return 'aqa-pill--warning';
  return 'aqa-pill--info';
}

/** 针对单条测试盲区携带上下文提示词跳转自主测试中心 */
function targetBlindSpotInAutonomous(spot: BlindSpotItem) {
  const target = spot.target || spot.name || spot.title || '未覆盖盲区';
  const dim = getCoverageDimensionLabel(spot.dimension || spot.category);
  const prompt = `针对测试盲区「${target}」（维度：${dim}）生成补充测试用例并执行深度验证，消除风险：${spot.reason || spot.description || ''}`;
  void router.push({ path: '/autonomous-testing', query: { prompt } });
}

/**
 * 调用 `POST /api/v1/projects/:id/coverage/fill-blind-spots` 自动生成盲区定向补测 DSL 用例。
 * Auto-generates targeted DSL test cases for uncovered coverage blind spots and displays quick navigation.
 */
async function handleFillBlindSpots() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) return;
  fillingBlindSpots.value = true;
  try {
    const res = await api.fillCoverageBlindSpots(projectId);
    fillResult.value = res;
    const count = res.generatedCount ?? res.testCases?.length ?? 0;
    ElMessage.success(
      count > 0
        ? `一键补测盲区完成：已自动生成 ${count} 条定向 DSL 测试用例并冻结期望`
        : '盲区扫描完成，当前无可补充的新盲区用例'
    );
    await loadCoverage();
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '一键补测盲区执行失败');
  } finally {
    fillingBlindSpots.value = false;
  }
}

/** 拉取当前激活项目的最新 14 维覆盖率快照与历史趋势 */
async function loadCoverage() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) {
    coverage.value = null;
    fillResult.value = null;
    return;
  }
  loading.value = true;
  try {
    coverage.value = await api.getCoverage(projectId);
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '加载 14 维覆盖率数据失败');
  } finally {
    loading.value = false;
  }
}

// 监听全局项目切换并自动重载覆盖率快照
watch(
  () => projectStore.currentProjectId,
  () => {
    fillResult.value = null;
    void loadCoverage();
  },
  { immediate: true }
);
</script>

<template>
  <div class="aqa-page">
    <!-- 页面标题栏与一键补测盲区主操作 -->
    <div class="aqa-page-header">
      <div>
        <h1 class="aqa-page-title">覆盖分析中心</h1>
        <p class="aqa-page-subtitle">
          14 维业务与技术覆盖度量（严格以已发现范围为分母，不虚报未探索区域）+ 盲区一键自动补测
        </p>
      </div>
      <div class="aqa-toolbar-group">
        <el-button
          v-if="projectStore.currentProjectId"
          type="primary"
          :icon="MagicStick"
          :loading="fillingBlindSpots"
          @click="handleFillBlindSpots"
        >
          一键补测盲区
        </el-button>
        <el-button :icon="Refresh" :loading="loading" @click="loadCoverage">
          刷新快照
        </el-button>
      </div>
    </div>

    <EmptyProjectBanner v-if="!projectStore.currentProjectId" />

    <template v-else>
      <div v-loading="loading" class="coverage-stack">
        <!-- 一键补测盲区产出提示与快速跳转卡片 -->
        <div v-if="fillResult" class="aqa-card fill-result-banner">
          <div class="fill-result-head">
            <div class="aqa-toolbar-group">
              <el-icon :size="18" color="#15803d"><CircleCheckFilled /></el-icon>
              <strong>
                一键补测盲区已自动生成
                <span class="tabular-nums">{{ fillResult.generatedCount ?? fillResult.testCases?.length ?? 0 }}</span>
                条定向 DSL 测试用例
              </strong>
            </div>
            <div class="aqa-toolbar-group">
              <el-button
                size="small"
                type="primary"
                :icon="Files"
                @click="router.push('/test-assets')"
              >
                前往测试资产中心审阅
              </el-button>
              <el-button
                size="small"
                plain
                type="primary"
                :icon="Cpu"
                @click="
                  router.push({
                    path: '/autonomous-testing',
                    query: { prompt: '执行新生成的覆盖盲区补测 DSL 套件并更新 14 维覆盖快照' },
                  })
                "
              >
                前往自主测试中心执行
              </el-button>
            </div>
          </div>

          <div v-if="(fillResult.testCases?.length ?? 0) > 0" class="generated-case-chips">
            <el-button
              v-for="tc in fillResult.testCases.slice(0, 8)"
              :key="tc.id"
              size="small"
              plain
              @click="router.push({ path: '/test-assets', query: { caseId: tc.id } })"
            >
              <span class="mono-text">{{ tc.code }}</span> · {{ tc.name }}
            </el-button>
          </div>
        </div>

        <!-- 顶部核心覆盖 KPI 栏 -->
        <div class="aqa-kpi-grid">
          <div class="aqa-kpi-card">
            <div class="aqa-kpi-label">综合覆盖率得分</div>
            <div class="aqa-kpi-value">{{ overallScore.toFixed(1) }}%</div>
            <div class="aqa-kpi-meta">
              最近快照：{{ formatDateTime(coverage?.latest?.createdAt) }}
            </div>
          </div>
          <div class="aqa-kpi-card">
            <div class="aqa-kpi-label">达标维度 (&gt;= 80%)</div>
            <div class="aqa-kpi-value text-success">{{ highCoverCount }} / 14</div>
            <div class="aqa-kpi-meta">低覆盖预警 (&lt; 50%)：{{ lowCoverCount }} 维</div>
          </div>
          <div class="aqa-kpi-card">
            <div class="aqa-kpi-label">识别测试盲区</div>
            <div class="aqa-kpi-value text-warning">{{ allBlindSpots.length }}</div>
            <div class="aqa-kpi-meta">按业务风险优先级排序</div>
          </div>
          <div class="aqa-kpi-card">
            <div class="aqa-kpi-label">历史演进快照数</div>
            <div class="aqa-kpi-value">{{ coverage?.history?.length ?? 0 }}</div>
            <div class="aqa-kpi-meta">支持多批次趋势追踪</div>
          </div>
        </div>

        <!-- 14 维覆盖雷达图 + 覆盖率历史趋势折线图 -->
        <div class="aqa-grid-2">
          <div class="aqa-card">
            <div class="aqa-card-header">
              <h2 class="aqa-card-title">
                <el-icon :size="16" color="#2563eb"><PieChart /></el-icon>
                14 维业务覆盖全景雷达
              </h2>
            </div>
            <EChartBox :option="radarOption" height="350px" />
          </div>

          <div class="aqa-card">
            <div class="aqa-card-header">
              <h2 class="aqa-card-title">
                <el-icon :size="16" color="#2563eb"><DataLine /></el-icon>
                覆盖率与变异得分历史趋势
              </h2>
            </div>
            <EChartBox :option="historyTrendOption" height="350px" />
          </div>
        </div>

        <!-- 14 维覆盖明细指标卡（中文口径说明 + 分母基线） -->
        <div class="aqa-card">
          <div class="aqa-card-header">
            <h2 class="aqa-card-title">14 维覆盖明细指标卡</h2>
            <span class="text-muted">严格以当前知识图谱与业务模型已发现范围为分母</span>
          </div>
          <div class="dim-grid">
            <div v-for="dim in dimensions" :key="dim.key" class="dim-card">
              <div class="dim-head">
                <div>
                  <div class="dim-label">{{ dim.label }}</div>
                  <div class="dim-en">{{ dim.enLabel }}</div>
                </div>
                <strong class="dim-val tabular-nums">{{ formatPercent(dim.value) }}</strong>
              </div>
              <el-progress
                :percentage="dim.value"
                :stroke-width="7"
                :show-text="false"
                :color="getProgressColor(dim.value)"
              />
              <p class="dim-desc">{{ dim.description }}</p>
              <div v-if="dim.total !== undefined" class="dim-denom tabular-nums">
                已验证 {{ dim.covered ?? 0 }} / 已发现 {{ dim.total }}
              </div>
            </div>
          </div>
        </div>

        <!-- 高优测试盲区清单与一键补测操作 -->
        <div class="aqa-card">
          <div class="aqa-card-header">
            <h2 class="aqa-card-title">
              <el-icon :size="16" color="#b45309"><WarningFilled /></el-icon>
              高优测试盲区清单 (Testing Blind Spots)
            </h2>
            <div class="aqa-toolbar-group">
              <el-select v-model="blindSpotPriorityFilter" size="small" style="width: 140px">
                <el-option label="全部优先级" value="ALL" />
                <el-option label="P0 最高优" value="P0" />
                <el-option label="P1 高优" value="P1" />
                <el-option label="P2 常规" value="P2" />
              </el-select>
              <el-button
                size="small"
                type="primary"
                plain
                :icon="MagicStick"
                :loading="fillingBlindSpots"
                @click="handleFillBlindSpots"
              >
                一键补测盲区
              </el-button>
            </div>
          </div>

          <el-table
            v-if="blindSpots.length > 0"
            :data="blindSpots"
            stripe
            style="width: 100%"
          >
            <el-table-column label="优先级" width="95">
              <template #default="{ row }">
                <span class="aqa-pill" :class="getBlindSpotPriorityClass(row.priority || row.severity)">
                  {{ row.priority || row.severity || 'P1' }}
                </span>
              </template>
            </el-table-column>
            <el-table-column label="覆盖维度" width="160">
              <template #default="{ row }">
                {{ getCoverageDimensionLabel(row.dimension || row.category) }}
              </template>
            </el-table-column>
            <el-table-column label="盲区目标 / 节点" min-width="200">
              <template #default="{ row }">
                <span class="mono-text">{{ row.target || row.name || row.title || '-' }}</span>
              </template>
            </el-table-column>
            <el-table-column label="风险分" width="90">
              <template #default="{ row }">
                <span class="tabular-nums">{{ formatScore(row.riskScore ?? 70) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="盲区原因与建议" min-width="260" show-overflow-tooltip>
              <template #default="{ row }">
                {{ row.reason || row.description || row.suggestedAction || row.recommendation || '-' }}
              </template>
            </el-table-column>
            <el-table-column label="行动" width="150" fixed="right">
              <template #default="{ row }">
                <el-button
                  link
                  type="primary"
                  :icon="Cpu"
                  @click="targetBlindSpotInAutonomous(row)"
                >
                  发起定向补测
                </el-button>
              </template>
            </el-table-column>
          </el-table>

          <el-empty v-else description="当前覆盖快照未检出显著测试盲区" />
        </div>
      </div>
    </template>
  </div>
</template>

<style scoped>
/* -------------------------------------------------------------------------- */
/* 1. 覆盖分析主栈布局与一键补测反馈条                                           */
/* -------------------------------------------------------------------------- */

/* 页面主卡片纵向堆叠 */
.coverage-stack {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

/* 一键补测盲区成功反馈卡片 */
.fill-result-banner {
  background: var(--aqa-success-bg);
  border-color: var(--aqa-success-border);
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.fill-result-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

/* 新生成 DSL 补测用例快捷跳转芯片组 */
.generated-case-chips {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

.text-success {
  color: var(--aqa-success);
}

.text-warning {
  color: var(--aqa-warning);
}

.text-muted {
  color: var(--aqa-ink-muted);
  font-size: 12px;
}

/* -------------------------------------------------------------------------- */
/* 2. 14 维明细指标卡网格样式                                                    */
/* -------------------------------------------------------------------------- */

/* 14 维卡片自适应多列网格 */
.dim-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(245px, 1fr));
  gap: 12px;
}

/* 单维覆盖率卡片（含中英名称、进度条、口径说明与分母） */
.dim-card {
  border: 1px solid var(--aqa-border);
  border-radius: 8px;
  padding: 12px 14px;
  background: var(--aqa-bg-subtle);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.dim-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
}

.dim-label {
  font-size: 13px;
  font-weight: 600;
  color: var(--aqa-ink-primary);
}

.dim-en {
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

.dim-val {
  font-size: 16px;
  color: var(--aqa-ink-primary);
}

/* 维度中文口径与计算范围说明 */
.dim-desc {
  margin: 0;
  font-size: 12px;
  color: var(--aqa-ink-secondary);
  line-height: 1.45;
}

/* 已验证/已发现分母展示行 */
.dim-denom {
  font-size: 12px;
  color: var(--aqa-ink-muted);
}
</style>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import {
  ArrowRight,
  Check,
  CircleCheck,
  CircleClose,
  Download,
  MagicStick,
  Refresh,
  Stamp,
  WarningFilled,
} from '@element-plus/icons-vue'
import type { EChartsOption } from 'echarts'
import { cockpitApi, evolutionApi, reportsApi } from '@/api'
import { useAppStore } from '@/stores/app'
import type { CockpitData } from '@/types/api'
import { GATE_DECISION_MAP, formatNumber, formatTime } from '@/utils/labels'
import EChartBox from '@/components/EChartBox.vue'
import RunDetailDrawer from '@/components/RunDetailDrawer.vue'

const router = useRouter()
const store = useAppStore()

const loading = ref(false)
const data = ref<CockpitData | null>(null)
const exporting = ref(false)

// 门禁决策弹窗
const decisionDialog = ref(false)
const decisionSummary = ref('')
const recordingDecision = ref(false)

// 执行详情抽屉
const runDrawerOpen = ref(false)
const selectedRunId = ref('')

async function loadCockpit() {
  if (!store.activeProjectId) {
    data.value = null
    return
  }
  loading.value = true
  try {
    data.value = await cockpitApi.get(store.activeProjectId, store.activeVersionId || undefined)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '加载质量驾驶舱失败')
  } finally {
    loading.value = false
  }
}

watch(
  () => [store.activeProjectId, store.activeVersionId, store.lastCompletedSeq],
  () => {
    void loadCockpit()
  },
  { immediate: true }
)

const gateMeta = computed(() => {
  const decision = data.value?.gate?.decision || 'UNASSESSED'
  return GATE_DECISION_MAP[decision] || GATE_DECISION_MAP.UNASSESSED
})

const hasQualityScore = computed(() => {
  const s = data.value?.gate?.quality_score
  return typeof s === 'number' && !Number.isNaN(s)
})

const qualityScoreText = computed(() => (hasQualityScore.value ? String(data.value?.gate?.quality_score) : '未评估'))

const totalTokens = computed(() => {
  const u = data.value?.usage
  if (!u) return 0
  return (u.input_tokens || 0) + (u.output_tokens || 0)
})

const scoreColor = computed(() => {
  if (!hasQualityScore.value) return '#667085'
  const s = Number(data.value?.gate?.quality_score ?? 0)
  if (s >= 85) return '#0b7a5c'
  if (s >= 65) return '#b54708'
  return '#c4322b'
})

const RING_RADIUS = 38
const RING_CIRCUMFERENCE = 2 * Math.PI * RING_RADIUS
const scoreRingDashoffset = computed(() => {
  if (!hasQualityScore.value) return RING_CIRCUMFERENCE
  const score = Math.max(0, Math.min(100, Number(data.value?.gate?.quality_score ?? 0)))
  return RING_CIRCUMFERENCE * (1 - score / 100)
})

// ECharts 1: 缺陷级别与跨版本质量趋势图
const trendOption = computed<EChartsOption | null>(() => {
  const list = data.value?.version_trend || []
  if (!list.length) return null
  return {
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'shadow' },
    },
    legend: {
      top: 0,
      textStyle: { fontSize: 12, color: '#344054' },
    },
    grid: { left: 44, right: 48, top: 40, bottom: 28 },
    xAxis: {
      type: 'category',
      data: list.map((x) => x.version_name),
      axisLabel: { fontSize: 12, color: '#344054' },
      axisLine: { lineStyle: { color: '#d0d5dd' } },
    },
    yAxis: [
      {
        type: 'value',
        name: '缺陷数',
        nameTextStyle: { fontSize: 12, color: '#667085' },
        minInterval: 1,
        axisLabel: { fontSize: 12, color: '#667085' },
        splitLine: { lineStyle: { color: '#eaecf0' } },
      },
      {
        type: 'value',
        name: '评分 / 通过率',
        nameTextStyle: { fontSize: 12, color: '#667085' },
        min: 0,
        max: 100,
        axisLabel: { fontSize: 12, color: '#667085', formatter: '{value}' },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: '致命缺陷',
        type: 'bar',
        stack: 'defects',
        barMaxWidth: 26,
        itemStyle: { color: '#c4322b', borderRadius: [0, 0, 0, 0] },
        data: list.map((x) => x.critical),
      },
      {
        name: '严重缺陷',
        type: 'bar',
        stack: 'defects',
        barMaxWidth: 26,
        itemStyle: { color: '#f79009' },
        data: list.map((x) => x.major),
      },
      {
        name: '其他缺陷',
        type: 'bar',
        stack: 'defects',
        barMaxWidth: 26,
        itemStyle: { color: '#98a2b3', borderRadius: [4, 4, 0, 0] },
        data: list.map((x) => Math.max(0, x.defects_total - x.critical - x.major)),
      },
      {
        name: '质量评分',
        type: 'line',
        yAxisIndex: 1,
        symbol: 'circle',
        symbolSize: 8,
        smooth: false,
        connectNulls: false,
        lineStyle: { width: 2.5, color: '#165dff' },
        itemStyle: { color: '#165dff' },
        data: list.map((x) => x.quality_score),
      },
      {
        name: 'P0/P1 回归通过率(%)',
        type: 'line',
        yAxisIndex: 1,
        symbol: 'diamond',
        symbolSize: 8,
        smooth: false,
        connectNulls: false,
        lineStyle: { width: 2, type: 'dashed', color: '#0b7a5c' },
        itemStyle: { color: '#0b7a5c' },
        data: list.map((x) => x.reg_pass_rate),
      },
    ],
  }
})

// ECharts 2: 五维测试覆盖雷达图
const radarOption = computed<EChartsOption | null>(() => {
  const list = data.value?.radar || []
  if (!list.length) return null
  return {
    tooltip: {
      trigger: 'item',
      formatter: () => {
        return list
          .map(
            (r) =>
              `<div style="font-size:12px;line-height:1.7"><b>${r.label}</b>：通过率 ${r.score}%（通过 ${r.passed} / 锁定 ${r.approved} / 总计 ${r.total}）</div>`
          )
          .join('')
      },
    },
    radar: {
      radius: '66%',
      center: ['50%', '54%'],
      indicator: list.map((r) => ({ name: `${r.label} (${r.total})`, max: 100 })),
      axisName: {
        color: '#344054',
        fontSize: 12,
      },
      splitArea: {
        areaStyle: { color: ['#ffffff', '#f8fafc'] },
      },
      splitLine: { lineStyle: { color: '#e4e7ec' } },
      axisLine: { lineStyle: { color: '#e4e7ec' } },
    },
    series: [
      {
        name: '五维质量覆盖',
        type: 'radar',
        symbol: 'circle',
        symbolSize: 6,
        areaStyle: { color: 'rgba(22, 93, 255, 0.16)' },
        lineStyle: { color: '#165dff', width: 2 },
        itemStyle: { color: '#165dff' },
        data: [
          {
            value: list.map((r) => r.score),
            name: '已执行通过率(%)',
          },
        ],
      },
    ],
  }
})

function riskLevelPill(level: string): string {
  if (level === 'CRITICAL') return 'pill-danger'
  if (level === 'HIGH') return 'pill-warning'
  if (level === 'MEDIUM') return 'pill-primary'
  return 'pill-success'
}

function riskLevelLabel(level: string): string {
  if (level === 'CRITICAL') return '极高风险'
  if (level === 'HIGH') return '高风险'
  if (level === 'MEDIUM') return '中风险'
  return '低风险'
}

async function handleExportReport() {
  if (!store.activeProjectId || !store.activeVersionId) return
  exporting.value = true
  try {
    const rep = await reportsApi.generate(store.activeProjectId, store.activeVersionId, {})
    const verName = store.activeVersion?.name || 'version'
    await reportsApi.exportReport(
      store.activeProjectId,
      store.activeVersionId,
      rep.id,
      'html',
      `${store.activeProject?.code || 'AQA'}-${verName}-测试报告.html`
    )
    ElMessage.success('版本测试报告已生成并开始下载')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '导出版本报告失败')
  } finally {
    exporting.value = false
  }
}

function openRecordDecision() {
  decisionSummary.value = data.value?.gate?.summary || ''
  decisionDialog.value = true
}

async function submitRecordDecision() {
  if (!store.activeProjectId || !store.activeVersionId) return
  recordingDecision.value = true
  try {
    const res = await evolutionApi.recordReleaseCheck(store.activeProjectId, {
      version_id: store.activeVersionId,
      summary: decisionSummary.value.trim(),
    })
    decisionDialog.value = false
    ElMessage.success(
      `已记录本次上线结论（评分 ${res.quality_score !== null && res.quality_score !== undefined ? res.quality_score : '未评估'}）`
    )
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '记录上线结论失败')
  } finally {
    recordingDecision.value = false
  }
}

function openRunDetail(runId: string) {
  selectedRunId.value = runId
  runDrawerOpen.value = true
}

function handleRunRowClick(row: { id: string }) {
  openRunDetail(row.id)
}
</script>

<template>
  <div v-loading="loading" class="page-wrap">
    <div class="page-head">
      <div>
        <h1 class="page-title">质量驾驶舱</h1>
        <p class="page-desc">
          按版本实时汇总上线质量评估、五维测试覆盖、核心回归通过率、高风险模块与近期测试记录。
        </p>
      </div>
      <div class="page-actions">
        <el-button :icon="Refresh" @click="loadCockpit">刷新数据</el-button>
        <el-button type="primary" plain :icon="MagicStick" @click="router.push('/projects?autopilot=1')">
          一键全自动 AI 测试
        </el-button>
        <el-button :icon="Stamp" :disabled="!data?.version" @click="openRecordDecision">记录上线结论</el-button>
        <el-button type="primary" :icon="Download" :loading="exporting" :disabled="!data?.version" @click="handleExportReport">
          一键导出版本报告
        </el-button>
      </div>
    </div>

    <el-empty v-if="!loading && (!data || !data.version)" description="请先在顶部选择项目与版本，或在项目管理中新建版本">
      <div class="empty-action-wrap">
        <el-button type="primary" size="small" @click="router.push('/projects')">前往项目管理</el-button>
      </div>
    </el-empty>

    <template v-else-if="data && data.stats && data.gate">
      <!-- 发布门禁横幅卡 -->
      <section class="panel gate-banner">
        <div class="gate-main">
          <div
            class="score-ring"
            role="img"
            :aria-label="hasQualityScore ? `版本质量评分 ${data.gate.quality_score} 分` : '版本质量评分 未评估'"
          >
            <svg class="score-ring-svg" viewBox="0 0 92 92" aria-hidden="true">
              <circle class="score-ring-track" cx="46" cy="46" :r="RING_RADIUS" />
              <circle
                class="score-ring-fill"
                cx="46"
                cy="46"
                :r="RING_RADIUS"
                :stroke="scoreColor"
                :stroke-dasharray="RING_CIRCUMFERENCE"
                :stroke-dashoffset="scoreRingDashoffset"
              />
            </svg>
            <div class="score-ring-center">
              <div class="score-num num" :style="{ color: scoreColor, fontSize: hasQualityScore ? '24px' : '15px' }">
                {{ qualityScoreText }}
              </div>
              <div class="score-caption">质量评分</div>
            </div>
          </div>

          <div class="gate-info">
            <div class="gate-title-row">
              <span class="status-pill" :class="gateMeta.pill">
                <span class="status-dot" />
                {{ gateMeta.label }}
              </span>
              <span v-if="data.gate.scope_level === 'partial'" class="status-pill pill-warning">局部结论</span>
              <span class="gate-ver mono">{{ data.project.name }} · {{ data.version?.name }}</span>
            </div>
            <p class="gate-summary">{{ data.gate.summary }}</p>

            <div class="gate-checks">
              <div
                v-for="item in data.gate.checklist"
                :key="item.key"
                class="gate-check-pill"
                :class="item.passed ? 'check-ok' : 'check-fail'"
              >
                <el-icon>
                  <CircleCheck v-if="item.passed" />
                  <CircleClose v-else />
                </el-icon>
                <span>{{ item.label }}</span>
                <span class="check-detail num">{{ item.detail }}</span>
              </div>
            </div>

            <div
              v-if="
                (data.gate.blocking_reasons && data.gate.blocking_reasons.length) ||
                (data.gate.unexecuted_p0 && data.gate.unexecuted_p0.length) ||
                (data.gate.stale_p0 && data.gate.stale_p0.length) ||
                (data.gate.failed_p0 && data.gate.failed_p0.length)
              "
              class="gate-evidence-gap"
            >
              <div v-if="data.gate.blocking_reasons?.length" class="gap-row">
                <span class="gap-title">阻断原因：</span>
                <span v-for="r in data.gate.blocking_reasons" :key="r.code" class="gap-chip gap-chip--danger">
                  {{ r.label }}
                </span>
              </div>
              <div v-if="data.gate.failed_p0?.length" class="gap-row">
                <span class="gap-title">失败 P0（{{ data.gate.failed_p0.length }}）：</span>
                <span v-for="c in data.gate.failed_p0.slice(0, 8)" :key="c.id" class="gap-chip mono" :title="c.detail">
                  {{ c.code }} {{ c.title }}
                </span>
              </div>
              <div v-if="data.gate.stale_p0?.length" class="gap-row">
                <span class="gap-title">过期 P0（{{ data.gate.stale_p0.length }}）：</span>
                <span v-for="c in data.gate.stale_p0.slice(0, 8)" :key="c.id" class="gap-chip mono" :title="c.detail">
                  {{ c.code }} {{ c.title }}
                </span>
              </div>
              <div v-if="data.gate.unexecuted_p0?.length" class="gap-row">
                <span class="gap-title">未执行/未审批 P0（{{ data.gate.unexecuted_p0.length }}）：</span>
                <span v-for="c in data.gate.unexecuted_p0.slice(0, 8)" :key="c.id" class="gap-chip mono" :title="c.detail">
                  {{ c.code }} {{ c.title }}
                </span>
              </div>
            </div>
          </div>
        </div>
      </section>

      <!-- 6 卡片 KPI 网格（支持点击下钻对应工作台） -->
      <section class="kpi-grid">
        <button type="button" class="kpi-card kpi-card--interactive" @click="router.push('/requirements')">
          <div class="kpi-label">
            <span>纳入需求数</span>
            <el-icon class="kpi-arrow"><ArrowRight /></el-icon>
          </div>
          <div class="kpi-value num">{{ data.stats.requirements }}</div>
          <div class="kpi-sub">启用业务规则 {{ data.stats.active_rules }} 条</div>
        </button>

        <div
          role="button"
          tabindex="0"
          class="kpi-card kpi-card--interactive"
          @click="router.push('/test-cases')"
          @keydown.enter.self="router.push('/test-cases')"
          @keydown.space.prevent.self="router.push('/test-cases')"
        >
          <div class="kpi-label">
            <span>已生效用例</span>
            <el-icon class="kpi-arrow"><ArrowRight /></el-icon>
          </div>
          <div class="kpi-value num">
            {{ data.stats.cases_approved }}
            <span class="kpi-denom">/ {{ data.stats.cases_total }}</span>
          </div>
          <div class="kpi-sub">
            <button
              v-if="data.stats.cases_rule_changed > 0"
              type="button"
              class="warn-link"
              @click.stop="router.push('/test-cases?status=rule_changed')"
            >
              <el-icon><WarningFilled /></el-icon>
              规则已变需核对 {{ data.stats.cases_rule_changed }} 条
            </button>
            <span v-else class="num">
              待评审 {{ data.stats.cases_in_review }} 条
              <template v-if="data.stats.p0_summary && data.stats.p0_summary.total > 0">
                · P0 执行 {{ data.stats.p0_summary.executed }}/{{ data.stats.p0_summary.total }}，通过
                {{ data.stats.p0_summary.passed }}/{{ data.stats.p0_summary.executed }}
              </template>
              <template v-else-if="data.stats.exec_coverage"> · {{ data.stats.exec_coverage }}</template>
            </span>
          </div>
        </div>

        <button type="button" class="kpi-card kpi-card--interactive" @click="router.push('/regression')">
          <div class="kpi-label">
            <span>核心回归通过率</span>
            <el-icon class="kpi-arrow"><ArrowRight /></el-icon>
          </div>
          <div
            class="kpi-value num"
            :style="{
              color:
                data.stats.reg_pass_rate_num === null
                  ? 'var(--text-muted)'
                  : data.stats.reg_pass_rate_num >= 95
                    ? 'var(--success)'
                    : 'var(--warning)',
            }"
          >
            {{ data.stats.reg_pass_rate_num !== null ? `${data.stats.reg_pass_rate_num}%` : '待执行' }}
          </div>
          <div class="kpi-sub num">
            {{ data.stats.reg_coverage || `回归 ${data.stats.regression_total} 条` }} · 通过 {{ data.stats.reg_pass_rate }}
          </div>
        </button>

        <button type="button" class="kpi-card kpi-card--interactive" @click="router.push('/defects?status=open')">
          <div class="kpi-label">
            <span>未修复缺陷</span>
            <el-icon class="kpi-arrow"><ArrowRight /></el-icon>
          </div>
          <div class="kpi-value num" :style="{ color: data.stats.defects_open > 0 ? 'var(--danger)' : 'var(--success)' }">
            {{ data.stats.defects_open }}
          </div>
          <div class="kpi-sub">
            <span class="sev-chip sev-critical num">致命 {{ data.stats.open_sev.critical }}</span>
            <span class="sev-chip sev-major num">严重 {{ data.stats.open_sev.major }}</span>
            <span class="num">已关闭 {{ data.stats.defects_closed }}</span>
          </div>
        </button>

        <button type="button" class="kpi-card kpi-card--interactive" @click="router.push('/defects?status=pending_confirm')">
          <div class="kpi-label">
            <span>AI 误报率</span>
            <el-icon class="kpi-arrow"><ArrowRight /></el-icon>
          </div>
          <div class="kpi-value num">{{ data.stats.fp_rate }}</div>
          <div class="kpi-sub">目标 &lt; 20% · 待确认 {{ data.stats.defects_pending }} 条</div>
        </button>

        <button type="button" class="kpi-card kpi-card--interactive" @click="router.push('/models')">
          <div class="kpi-label">
            <span>项目 AI 用量（Token）</span>
            <el-icon class="kpi-arrow"><ArrowRight /></el-icon>
          </div>
          <div class="kpi-value num">{{ formatNumber(totalTokens) }}</div>
          <div class="kpi-sub num">
            请求 {{ formatNumber(data.usage?.requests) }} 次 · 入 {{ formatNumber(data.usage?.input_tokens) }} / 出
            {{ formatNumber(data.usage?.output_tokens) }}
          </div>
        </button>
      </section>

      <!-- AQA-06: 四层接口覆盖率对比 -->
      <section v-if="data.layered_coverage" class="panel" style="margin-bottom: 16px">
        <div class="panel-header">
          <h2 class="panel-title">接口 4 层覆盖率（设计提及 / 真实访问 / 断言命中 / 断言通过）</h2>
          <span class="panel-note num">
            共 {{ data.layered_coverage.api.total }} 个接口
            <template v-if="data.layered_coverage.frontend.total > 0">
              · 前端路由 {{ data.layered_coverage.frontend.visited }}/{{ data.layered_coverage.frontend.total }}（{{
                data.layered_coverage.frontend.pct
              }}%）
            </template>
          </span>
        </div>
        <div class="panel-body">
          <div v-if="data.layered_coverage.is_unbounded_scope" class="callout-box callout-warning" style="margin-bottom: 12px">
            <el-icon style="margin-top: 2px; flex-shrink: 0"><WarningFilled /></el-icon>
            <div>{{ data.layered_coverage.unknown_scope_note }}</div>
          </div>
          <div style="display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px">
            <div>
              <div style="display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 6px">
                <span>设计提及</span>
                <strong class="num">{{ data.layered_coverage.api.design_mentioned }}/{{ data.layered_coverage.api.total }} ({{ data.layered_coverage.api.design_pct }}%)</strong>
              </div>
              <el-progress :percentage="Math.min(100, data.layered_coverage.api.design_pct)" :show-text="false" :stroke-width="8" color="#64748b" />
            </div>
            <div>
              <div style="display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 6px">
                <span>真实访问</span>
                <strong class="num">{{ data.layered_coverage.api.runtime_visited }}/{{ data.layered_coverage.api.total }} ({{ data.layered_coverage.api.runtime_pct }}%)</strong>
              </div>
              <el-progress :percentage="Math.min(100, data.layered_coverage.api.runtime_pct)" :show-text="false" :stroke-width="8" color="#165dff" />
            </div>
            <div>
              <div style="display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 6px">
                <span>断言命中</span>
                <strong class="num">{{ data.layered_coverage.api.assertion_hit }}/{{ data.layered_coverage.api.total }} ({{ data.layered_coverage.api.assertion_hit_pct }}%)</strong>
              </div>
              <el-progress :percentage="Math.min(100, data.layered_coverage.api.assertion_hit_pct)" :show-text="false" :stroke-width="8" color="#d97706" />
            </div>
            <div>
              <div style="display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 6px">
                <span>断言通过</span>
                <strong class="num">{{ data.layered_coverage.api.assertion_passed }}/{{ data.layered_coverage.api.total }} ({{ data.layered_coverage.api.assertion_passed_pct }}%)</strong>
              </div>
              <el-progress :percentage="Math.min(100, data.layered_coverage.api.assertion_passed_pct)" :show-text="false" :stroke-width="8" color="#0b7a5c" />
            </div>
          </div>
        </div>
      </section>

      <!-- 双栏图表区 -->
      <section class="charts-grid">
        <div class="panel">
          <div class="panel-header">
            <h2 class="panel-title">缺陷级别与跨版本质量趋势</h2>
            <span class="panel-note">最近 {{ data.version_trend?.length || 0 }} 个版本</span>
          </div>
          <div class="panel-body">
            <EChartBox :option="trendOption" height="300px" title="缺陷级别与跨版本质量趋势图表" empty-text="暂无跨版本质量趋势数据" />
          </div>
        </div>

        <div class="panel">
          <div class="panel-header">
            <h2 class="panel-title">五维测试覆盖雷达图</h2>
            <span class="panel-note">按已生效用例最新执行通过率计算</span>
          </div>
          <div class="panel-body">
            <EChartBox :option="radarOption" height="300px" title="五维测试覆盖雷达图表" empty-text="本版本尚未录入多维度测试用例" />
          </div>
        </div>
      </section>

      <!-- 高风险业务热点 Top 10 & 近期测试执行批次 -->
      <section class="tables-grid">
        <div class="panel">
          <div class="panel-header">
            <h2 class="panel-title">高风险业务热点 Top 10</h2>
            <el-button text type="primary" size="small" @click="router.push('/defects')">查看全部缺陷</el-button>
          </div>
          <div class="panel-body" style="padding: 0">
            <el-table :data="data.top_risks || []" stripe>
              <el-table-column prop="module" label="业务模块" min-width="130" />
              <el-table-column label="风险分" width="88" align="right">
                <template #default="{ row }">
                  <span class="num" style="font-weight: 600">{{ row.score }}</span>
                </template>
              </el-table-column>
              <el-table-column label="风险等级" width="104" align="center">
                <template #default="{ row }">
                  <span class="status-pill" :class="riskLevelPill(row.level)">{{ riskLevelLabel(row.level) }}</span>
                </template>
              </el-table-column>
              <el-table-column prop="open_defects" label="未修复缺陷" width="96" align="right" />
              <el-table-column prop="failed" label="失败用例" width="86" align="right" />
              <el-table-column prop="rule_changed" label="需重新核对" width="96" align="right" />
            </el-table>
          </div>
        </div>

        <div class="panel">
          <div class="panel-header">
            <h2 class="panel-title">近期测试执行记录</h2>
            <el-button text type="primary" size="small" @click="router.push('/regression')">前往核心回归</el-button>
          </div>
          <div class="panel-body" style="padding: 0">
            <el-table class="clickable-table" :data="data.recent_runs || []" stripe @row-click="handleRunRowClick">
              <el-table-column label="批次类型" width="122">
                <template #default="{ row }">
                  <span class="status-pill" :class="row.kind === 'regression' ? 'pill-primary' : 'pill-muted'">
                    {{ row.kind === 'regression' ? '版本回归' : '需求执行' }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="通过 / 失败" width="120">
                <template #default="{ row }">
                  <span class="num" style="color: var(--success); font-weight: 600">{{ row.summary?.passed ?? 0 }}</span>
                  <span style="margin: 0 4px; color: var(--text-muted)">/</span>
                  <span class="num" style="color: var(--danger); font-weight: 600">{{ row.summary?.failed ?? 0 }}</span>
                </template>
              </el-table-column>
              <el-table-column prop="triggered_by" label="触发人" width="96" />
              <el-table-column label="执行时间" min-width="136">
                <template #default="{ row }">
                  <span class="num">{{ formatTime(row.started_at) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="操作" width="76" align="right">
                <template #default="{ row }">
                  <el-button text type="primary" size="small" @click.stop="openRunDetail(row.id)">详情</el-button>
                </template>
              </el-table-column>
            </el-table>
          </div>
        </div>
      </section>
    </template>

    <!-- 记录门禁决策对话框 -->
    <el-dialog v-model="decisionDialog" title="记录本版本上线结论" width="520px" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="当前评估结论">
          <span class="status-pill" :class="gateMeta.pill">{{ gateMeta.label }} · 评分 {{ qualityScoreText }}</span>
        </el-form-item>
        <el-form-item label="决策意见与放行备注">
          <el-input v-model="decisionSummary" type="textarea" :rows="4" placeholder="可补充发布评估结论、豁免说明或阻断修复要求" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="decisionDialog = false">取消</el-button>
        <el-button type="primary" :icon="Check" :loading="recordingDecision" @click="submitRecordDecision">
          确认记录决策
        </el-button>
      </template>
    </el-dialog>

    <!-- 执行批次详情抽屉 -->
    <RunDetailDrawer
      v-model="runDrawerOpen"
      :project-id="store.activeProjectId"
      :version-id="store.activeVersionId"
      :run-id="selectedRunId"
    />
  </div>
</template>

<style scoped>
.gate-banner {
  padding: 18px 20px;
}

.gate-main {
  display: flex;
  align-items: center;
  gap: 20px;
  flex-wrap: wrap;
}

.score-ring {
  position: relative;
  width: 92px;
  height: 92px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
}

.score-ring-svg {
  width: 92px;
  height: 92px;
  transform: rotate(-90deg);
}

.score-ring-track {
  fill: none;
  stroke: var(--border-subtle);
  stroke-width: 7;
}

.score-ring-fill {
  fill: none;
  stroke-width: 7;
  stroke-linecap: round;
  transition:
    stroke-dashoffset 450ms cubic-bezier(0.2, 0, 0, 1),
    stroke var(--transition-fast);
}

.score-ring-center {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
}

.score-num {
  font-size: 24px;
  font-weight: 700;
  line-height: 1.1;
}

.score-caption {
  font-size: 12px;
  color: var(--text-muted);
  margin-top: 2px;
}

.gate-info {
  flex: 1;
  min-width: 280px;
}

.gate-title-row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.gate-ver {
  color: var(--text-muted);
}

.gate-summary {
  margin: 8px 0 10px;
  font-size: 14px;
  font-weight: 500;
  color: var(--text-strong);
}

.gate-checks {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.gate-check-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  font-size: 12px;
}

.check-ok {
  background: var(--success-soft);
  border-color: var(--success-border);
  color: var(--success);
}

.check-fail {
  background: var(--danger-soft);
  border-color: var(--danger-border);
  color: var(--danger);
}

.check-detail {
  opacity: 0.88;
}

.kpi-denom {
  font-size: 14px;
  font-weight: 500;
  color: var(--text-muted);
}

.warn-link {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 0;
  border: none;
  background: transparent;
  font-family: inherit;
  font-size: 12px;
  color: var(--warning);
  font-weight: 500;
  cursor: pointer;
}

.warn-link:hover {
  text-decoration: underline;
}

.sev-chip {
  padding: 1px 6px;
  border-radius: 4px;
  font-weight: 500;
}

.sev-critical {
  background: var(--danger-soft);
  color: var(--danger);
}

.sev-major {
  background: var(--warning-soft);
  color: var(--warning);
}

.charts-grid,
.tables-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}

@media (max-width: 1120px) {
  .charts-grid,
  .tables-grid {
    grid-template-columns: 1fr;
  }
}

.panel-note {
  font-size: 12px;
  color: var(--text-muted);
}

.gate-evidence-gap {
  margin-top: 10px;
  padding: 10px 12px;
  border-radius: var(--radius-md);
  background: var(--danger-soft, #fef3f2);
  border: 1px solid var(--danger-border, #fecdca);
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 12px;
}

.gap-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.gap-title {
  font-weight: 600;
  color: var(--danger, #b42318);
}

.gap-chip {
  padding: 2px 7px;
  border-radius: 4px;
  background: #fff;
  border: 1px solid #fecdca;
  color: #344054;
}

.gap-chip--danger {
  color: #b42318;
  font-weight: 500;
}
</style>

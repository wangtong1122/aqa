<script setup lang="ts">
import WorkspacePanel from '@/components/WorkspacePanel.vue'
import { runKindLabel } from '@/utils/runHistory'
import { chartColor } from '@/utils/theme'
import { LayoutDashboard, Sparkles, Layers, ShieldCheck, Bug, CodeXml, TriangleAlert, ChevronRight } from '@lucide/vue'
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import {
  ArrowRight,
  Check,
  CircleCheck,
  CircleClose,
  Download,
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

let latestRequest = 0
async function loadCockpit() {
  const request = ++latestRequest
  if (!store.activeProjectId) {
    data.value = null
    loading.value = false
    return
  }
  loading.value = true
  try {
    const result = await cockpitApi.get(store.activeProjectId, store.activeVersionId || undefined)
    if (request === latestRequest) data.value = result
  } catch (err) {
    if (request === latestRequest) ElMessage.error(err instanceof Error ? err.message : '加载质量驾驶舱失败')
  } finally {
    if (request === latestRequest) loading.value = false
  }
}

watch(
  () => [store.activeProjectId, store.activeVersionId, store.lastCompletedSeq],
  ([project, version], previous) => {
    if (project !== previous?.[0] || version !== previous?.[1]) data.value = null
    void loadCockpit()
  },
  { immediate: true }
)

const gateMeta = computed(() => {
  const decision = data.value?.gate?.decision || 'UNASSESSED'
  return GATE_DECISION_MAP[decision] || GATE_DECISION_MAP.UNASSESSED
})

// 零分也是有效评分。证据不足时后端返回 null，页面应显示“未评估”。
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

const coverage = computed(() => data.value?.layered_coverage?.api)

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
      type: 'scroll',
      selected: { 致命缺陷: false, 严重缺陷: false, 其他缺陷: false, 'P0/P1 回归通过率(%)': false },
      top: 0,
      textStyle: { fontSize: 12, color: chartColor('text') },
    },
    grid: { left: 44, right: 48, top: 62, bottom: 28 },
    xAxis: {
      type: 'category',
      data: list.map((x) => x.version_name),
      axisLabel: { fontSize: 12, color: chartColor('text') },
      axisLine: { lineStyle: { color: chartColor('border-strong') } },
    },
    yAxis: [
      {
        type: 'value',
        name: '缺陷数',
        nameTextStyle: { fontSize: 12, color: chartColor('text-muted') },
        minInterval: 1,
        axisLabel: { fontSize: 12, color: chartColor('text-muted') },
        splitLine: { lineStyle: { color: chartColor('border-subtle') } },
      },
      {
        type: 'value',
        name: '评分 / 通过率',
        nameTextStyle: { fontSize: 12, color: chartColor('text-muted') },
        min: 0,
        max: 100,
        axisLabel: { fontSize: 12, color: chartColor('text-muted'), formatter: '{value}' },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: '致命缺陷',
        type: 'bar',
        stack: 'defects',
        barMaxWidth: 26,
        itemStyle: { color: chartColor('danger'), borderRadius: [0, 0, 0, 0] },
        data: list.map((x) => x.critical),
      },
      {
        name: '严重缺陷',
        type: 'bar',
        stack: 'defects',
        barMaxWidth: 26,
        itemStyle: { color: chartColor('warning') },
        data: list.map((x) => x.major),
      },
      {
        name: '其他缺陷',
        type: 'bar',
        stack: 'defects',
        barMaxWidth: 26,
        itemStyle: { color: chartColor('text-subtle'), borderRadius: [4, 4, 0, 0] },
        data: list.map((x) => Math.max(0, x.defects_total - x.critical - x.major)),
      },
      {
        name: '质量评分',
        type: 'line',
        yAxisIndex: 1,
        symbol: 'circle',
        symbolSize: 9,
        label: { show: list.length <= 10, color: chartColor('text-strong'), fontWeight: 600 },
        smooth: true,
        connectNulls: false,
        areaStyle: { color: chartColor('mint-100') },
        lineStyle: { width: 3, color: chartColor('mint-500') },
        itemStyle: { color: chartColor('mint-500') },
        data: list.map((x) => x.quality_score),
      },
      {
        name: 'P0/P1 回归通过率(%)',
        type: 'line',
        yAxisIndex: 1,
        symbol: 'diamond',
        symbolSize: 8,
        smooth: true,
        connectNulls: false,
        lineStyle: { width: 2, type: 'dashed', color: chartColor('lavender-ink') },
        itemStyle: { color: chartColor('lavender-ink') },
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
        color: chartColor('text'),
        fontSize: 12,
      },
      splitArea: {
        areaStyle: { color: [chartColor('bg-surface'), chartColor('bg-subtle')] },
      },
      splitLine: { lineStyle: { color: chartColor('border') } },
      axisLine: { lineStyle: { color: chartColor('border') } },
    },
    series: [
      {
        name: '各类测试的覆盖情况',
        type: 'radar',
        symbol: 'circle',
        symbolSize: 6,
        areaStyle: { color: chartColor('mint-200') },
        lineStyle: { color: chartColor('mint-500'), width: 2 },
        itemStyle: { color: chartColor('mint-500') },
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
    const verName = store.activeVersionLabel || 'version'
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
    // 驾驶舱只提交版本和人工摘要，归档分数与检查结论由服务端按当前证据重新计算。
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
    <WorkspacePanel
      title="质量驾驶舱"
      :icon="LayoutDashboard"
      refresh-label="刷新数据"
      @refresh="loadCockpit"
    >
      <template #actions>
        <el-button :icon="Download" :loading="exporting" :disabled="!data?.version" @click="handleExportReport">
          导出报告
        </el-button>
        <el-button type="primary" :icon="Sparkles" @click="router.push('/projects?autopilot=1')">
          启动 AI 测试
        </el-button>
      </template>

      <el-empty v-if="!loading && (!data || !data.version)" description="请先在顶部选择项目与版本，或在项目管理中新建版本">
        <div class="empty-action-wrap">
          <el-button type="primary" size="small" @click="router.push('/projects')">前往项目管理</el-button>
        </div>
      </el-empty>

      <template v-else-if="data && data.stats && data.gate">
        <section class="summary-grid workspace-body">
          <div class="gate-banner">
            <img src="@/assets/mint/shield.webp" alt="" />
            <div class="gate-info">
              <h2>质量评分</h2>
              <div class="score num" :class="{ pending: !hasQualityScore }">
                {{ qualityScoreText }}<small v-if="hasQualityScore"> / 100</small>
              </div>
              <div class="gate-title-row">
                <span class="status-pill" :class="gateMeta.pill">
                  <ShieldCheck v-if="gateMeta.pill === 'pill-success'" /><TriangleAlert v-else />
                  {{ gateMeta.label }}
                </span>
                <span v-if="data.gate.scope_level === 'partial'" class="status-pill pill-warning">局部结论</span>

              </div>
              <el-button :icon="Stamp" @click="openRecordDecision">记录上线结论 <ChevronRight :size="16" /></el-button>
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
            <details class="gate-details">
              <summary>查看评估依据</summary>
              <p>{{ data.gate.summary }}</p>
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

            </details>
          </div>
          <div class="metrics">
          <div
            role="button"
            tabindex="0"
            class="kpi-card tone-lemon kpi-card--interactive"
            @click="router.push('/test-cases')"
            @keydown.enter.self="router.push('/test-cases')"
            @keydown.space.prevent.self="router.push('/test-cases')"
          >
            <div class="kpi-label">
              <Layers :size="23" /><span>已生效用例</span>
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

          <button type="button" class="kpi-card tone-lavender kpi-card--interactive" @click="router.push('/regression')">
            <div class="kpi-label">
              <ShieldCheck :size="23" /><span>核心回归通过率</span>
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

          <button type="button" class="kpi-card tone-peach kpi-card--interactive" @click="router.push('/defects?status=open')">
            <div class="kpi-label">
              <Bug :size="23" /><span>未修复缺陷</span>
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

          <a class="kpi-card tone-sky kpi-card--interactive" href="#api-coverage" v-if="coverage">
            <div class="kpi-label"><CodeXml :size="23" /><span>接口覆盖率</span></div>
            <div class="kpi-value num">{{ coverage.total ? coverage.runtime_pct + '%' : '暂无数据' }}</div>
            <div class="kpi-sub">实际调用 {{ coverage.runtime_visited }} / {{ coverage.total }}</div>
            <el-progress :percentage="Math.min(100,coverage.runtime_pct)" :show-text="false" />
          </a>
          <div v-else class="kpi-card tone-sky"><div class="kpi-label"><CodeXml :size="23" /><span>接口覆盖率</span></div>暂无数据</div>
          </div>
        </section>
      </template>
    </WorkspacePanel>

    <template v-if="data?.version && data.stats && data.gate">
      <!-- 双栏图表区 -->
      <section class="charts-grid">
        <div class="panel">
          <div class="panel-header">
            <h2 class="panel-title">跨版本质量趋势</h2>
            <span class="panel-note">最近 {{ data.version_trend?.length || 0 }} 个版本</span>
          </div>
          <div class="panel-body">
            <EChartBox :option="trendOption" height="300px" title="缺陷级别与跨版本质量趋势图表" empty-text="暂无跨版本质量趋势数据" />
          </div>
        </div>

        <div class="panel">
          <div class="panel-header">
            <h2 class="panel-title">风险热点</h2>
            <el-button text type="primary" @click="router.push('/defects')">查看全部缺陷</el-button>
          </div>
          <div class="risk-list">
            <div v-for="(risk, i) in data.top_risks" :key="risk.module" class="risk">
              <b class="rank">{{ i + 1 }}</b>
              <span class="icon-tile" :class="['tone-mint','tone-lavender','tone-sky'][i % 3]"><Layers /></span>
              <div><strong>{{ risk.module }}</strong><br />
                <small>未修复 {{ risk.open_defects }} · 失败 {{ risk.failed }} · 需核对 {{ risk.rule_changed }}</small>
              </div>
              <span class="status-pill" :class="riskLevelPill(risk.level)">{{ riskLevelLabel(risk.level) }} · {{ risk.score }}</span>
            </div>
            <el-empty v-if="!data.top_risks?.length" description="暂无风险热点" :image-size="110" />
          </div>
        </div>
      </section>
      <section class="secondary-kpis">
        <button type="button" class="kpi-card kpi-card--interactive" @click="router.push('/requirements')">
          <div class="kpi-label">
            <span>纳入需求数</span>
            <el-icon class="kpi-arrow"><ArrowRight /></el-icon>
          </div>
          <div class="kpi-value num">{{ data.stats.requirements }}</div>
          <div class="kpi-sub">启用业务规则 {{ data.stats.active_rules }} 条</div>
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
      <section v-if="data.layered_coverage" id="api-coverage" class="panel">
        <div class="panel-header">
          <h2 class="panel-title">接口测试覆盖情况</h2>
          <span class="panel-note num">
            共 {{ data.layered_coverage.api.total }} 个接口
            <template v-if="data.layered_coverage.frontend.total > 0">
              · 已访问的页面入口 {{ data.layered_coverage.frontend.visited }}/{{ data.layered_coverage.frontend.total }}（{{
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
          <div class="api-grid">
            <div>
              <div style="display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 6px">
                <span>用例中提到</span>
                <strong class="num">{{ data.layered_coverage.api.design_mentioned }}/{{ data.layered_coverage.api.total }} ({{ data.layered_coverage.api.design_pct }}%)</strong>
              </div>
              <el-progress :percentage="Math.min(100, data.layered_coverage.api.design_pct)" :show-text="false" :stroke-width="8" color="var(--text-muted)" />
            </div>
            <div>
              <div style="display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 6px">
                <span>实际调用</span>
                <strong class="num">{{ data.layered_coverage.api.runtime_visited }}/{{ data.layered_coverage.api.total }} ({{ data.layered_coverage.api.runtime_pct }}%)</strong>
              </div>
              <el-progress :percentage="Math.min(100, data.layered_coverage.api.runtime_pct)" :show-text="false" :stroke-width="8" color="var(--sky-ink)" />
            </div>
            <div>
              <div style="display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 6px">
                <span>已检查结果</span>
                <strong class="num">{{ data.layered_coverage.api.assertion_hit }}/{{ data.layered_coverage.api.total }} ({{ data.layered_coverage.api.assertion_hit_pct }}%)</strong>
              </div>
              <el-progress :percentage="Math.min(100, data.layered_coverage.api.assertion_hit_pct)" :show-text="false" :stroke-width="8" color="var(--warning)" />
            </div>
            <div>
              <div style="display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 6px">
                <span>检查通过</span>
                <strong class="num">{{ data.layered_coverage.api.assertion_passed }}/{{ data.layered_coverage.api.total }} ({{ data.layered_coverage.api.assertion_passed_pct }}%)</strong>
              </div>
              <el-progress :percentage="Math.min(100, data.layered_coverage.api.assertion_passed_pct)" :show-text="false" :stroke-width="8" color="var(--success)" />
            </div>
          </div>
        </div>
      </section>

      <section class="tables-grid">
        <div class="panel">
          <div class="panel-header">
            <h2 class="panel-title">各类测试的覆盖情况</h2>
            <span class="panel-note">按已生效用例最新执行通过率计算</span>
          </div>
          <div class="panel-body">
            <EChartBox :option="radarOption" height="300px" title="各类测试的覆盖情况" empty-text="本版本暂无各类用例的统计数据" />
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
                    {{ runKindLabel(row) }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="检查通过 / 未通过" width="152">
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
    <el-dialog v-model="decisionDialog" title="记录本版本上线结论" width="var(--dialog-short)" destroy-on-close>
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
.summary-grid, .metrics, .secondary-kpis, .api-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0,1fr));
  gap: var(--gutter);
}
.gate-banner {
  background: var(--panel-mint);
  border-radius: var(--radius-lg);
  position: relative;
  padding: clamp(20px,1.7vw,32px);
  display: flex;
  flex-direction: column;
  justify-content: center;
  color: var(--text-strong);
}
.gate-banner img { position: absolute; width: 54%; right: 0; top: 50%; transform: translateY(-50%); }
.gate-banner:has(.gate-evidence-gap,details[open]) img { width: min(40%,215px); top: 10px; transform: none; }
.gate-info { position: relative; }
.gate-info h2 { font-size: 18px; margin: 0; }
.score { font-size: clamp(52px,4.6vw,76px); font-weight: 750; line-height: 1.2; letter-spacing: -.04em; }
.score.pending { font-size: 36px; margin-block: 16px; }
.score small { font-size: .32em; letter-spacing: normal; }
.gate-title-row .status-pill:first-child { font-size: 19px; font-weight: 650; border: none; padding: 0; background: transparent; }
.gate-info .el-button { margin-top: 18px; border: none; }
.gate-details { margin-top: 14px; font-size: 13px; position: relative; }
.gate-details summary { cursor: pointer; width: fit-content; }
.metrics { gap: 14px; }
.metrics .kpi-card { background: var(--tone); border: none; padding: clamp(16px,1.5vw,26px); justify-content: center; gap: 10px; text-decoration: none; }
.metrics .kpi-label { font-size: 14px; color: var(--text-strong); justify-content: flex-start; gap: 9px; font-weight: 600; }
.metrics .kpi-label svg { color: var(--ink); }
.metrics .kpi-value { font-size: clamp(24px,2.1vw,32px); font-weight: 750; }
.metrics .kpi-sub { color: var(--text-muted); }
.risk-list { padding: 0 var(--gutter); max-height: 330px; overflow: auto; }
.risk { display: flex; align-items: center; gap: 12px; padding: 16px 0; border-bottom: 1px solid var(--border-subtle); overflow-wrap: anywhere; }
.risk strong { font-size: 16px; }
.risk small { color: var(--text-muted); }
.risk .status-pill { margin-left: auto; flex-shrink: 0; }
.rank { font-size: 13px; border-radius: 50%; background: var(--bg-subtle); padding: 2px 8px; }
.risk:first-child .rank { background: var(--lemon); }
.secondary-kpis { grid-template-columns: repeat(3,minmax(0,1fr)); }
.api-grid { grid-template-columns: repeat(auto-fit,minmax(min(220px,100%),1fr)); }
@media (max-width: 959px) {
  .summary-grid, .secondary-kpis { grid-template-columns: minmax(0,1fr); }
  .metrics { gap: 10px; }
  .gate-banner img { max-width: 232px; }
  .risk .icon-tile { display: none; }
  .metrics .kpi-label { flex-wrap: wrap; }
  .metrics .kpi-arrow { display: none; }
  .metrics .kpi-card { padding: 13px; }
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

@media (min-width: 1121px) {
  .charts-grid { grid-template-columns: minmax(0,1.55fr) minmax(0,1fr); }
}
@media (max-width: 1120px) {
  .charts-grid,
  .tables-grid {
    grid-template-columns: minmax(0,1fr);
  }
}

.panel-note {
  font-size: 12px;
  color: var(--text-muted);
}

.gate-evidence-gap {
  position: relative;
  margin-top: 10px;
  padding: 10px 12px;
  border-radius: var(--radius-md);
  background: var(--danger-soft);
  border: 1px solid var(--danger-border);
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
  color: var(--danger);
}

.gap-chip {
  padding: 2px 7px;
  border-radius: 4px;
  background: #fff;
  border: 1px solid var(--danger-border);
  color: var(--text);
}

.gap-chip--danger {
  color: var(--danger);
  font-weight: 500;
}
</style>

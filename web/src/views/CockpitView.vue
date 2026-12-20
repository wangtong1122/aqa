<script setup lang="ts">
import WorkspacePanel from '@/components/WorkspacePanel.vue'
import { runKindLabel } from '@/utils/runHistory'
import { chartColor } from '@/utils/theme'
import { LayoutDashboard, Sparkles, Layers, ShieldCheck, Bug, TriangleAlert, ChevronRight } from '@lucide/vue'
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
const showAllRuns = ref(false)
const evidenceOpen = ref(false)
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
    if (project !== previous?.[0] || version !== previous?.[1]) {
      data.value = null
      evidenceOpen.value = false
      showAllRuns.value = false
      decisionDialog.value = false
    }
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

const evidenceGroups = computed(() => {
  const gate = data.value?.gate
  return [
    { title: '失败的 P0 用例', items: gate?.failed_p0 || [] },
    { title: '结果过期的 P0 用例', items: gate?.stale_p0 || [] },
    { title: '未执行或未审批的 P0 用例', items: gate?.unexecuted_p0 || [] },
  ].filter(group => group.items.length)
})

function percent(count: number, total: number) {
  return total ? Math.min(100, Math.round(count * 1000 / total) / 10) : 0
}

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
      selected: {
        质量评分: list.some(x => x.quality_score != null),
        'P0/P1 回归通过率(%)': list.some(x => x.reg_pass_rate != null),
      },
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
        areaStyle: { color: chartColor('chart-fill'), opacity: 0.35 },
        lineStyle: { width: 3, color: chartColor('chart-line') },
        itemStyle: { color: chartColor('chart-line') },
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
        areaStyle: { color: chartColor('chart-fill') },
        lineStyle: { color: chartColor('chart-line'), width: 2 },
        itemStyle: { color: chartColor('chart-line') },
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
        <section class="gate-summary">
          <div class="gate-info">
            <h2 :class="gateMeta.pill">
              <ShieldCheck v-if="gateMeta.pill === 'pill-success'" :size="23" />
              <TriangleAlert v-else :size="23" />{{ gateMeta.label }}
            </h2>
            <span v-if="data.gate.scope_level === 'partial'" class="status-pill pill-warning">局部结论</span>
            <span class="score num">
              {{ hasQualityScore ? '质量评分 ' + qualityScoreText + ' / 100' : data.gate.evidence_sufficient === false ? '证据不足，暂未评分' : '质量评分未评估' }}
            </span>
            <el-button link type="primary" @click="evidenceOpen = true">查看评估依据 <ChevronRight :size="14" /></el-button>
            <el-button class="record" :icon="Stamp" @click="openRecordDecision">记录上线结论</el-button>
          </div>
          <p v-if="data.gate.blocking_reasons?.length" class="reasons">
            {{ data.gate.blocking_reasons.map(reason => reason.label).join(' · ') }}
          </p>
        </section>
        <div class="brief">
          <section>
            <h2 class="panel-title">上线前检查</h2>
            <button v-for="group in evidenceGroups" :key="group.title" class="brief-row" @click="evidenceOpen = true">
              <TriangleAlert :size="18" class="alert-icon" />
              <span>
                <b>{{ group.title }} · {{ group.items.length }} 条</b>
                <small>{{ group.items[0].code }}　{{ group.items[0].title }}</small>
              </span>
              <ChevronRight :size="16" />
            </button>
            <router-link v-if="!evidenceGroups.length" class="brief-row" to="/regression">
              <ShieldCheck :size="18" />
              <span><b>核心回归</b><small>{{ data.stats.reg_coverage || '查看回归执行情况' }}</small></span>
              <ChevronRight :size="16" />
            </router-link>
            <router-link class="brief-row" to="/defects?status=unresolved">
              <Bug :size="18" />
              <span>
                <b>未解决缺陷 · {{ data.stats.defects_open }} 个</b>
                <small>待确认 {{ data.stats.defects_pending }}　致命 {{ data.stats.open_sev.critical }}　严重 {{ data.stats.open_sev.major }}　已关闭 {{ data.stats.defects_closed }}</small>
              </span>
              <ChevronRight :size="16" />
            </router-link>
            <router-link v-if="data.stats.cases_rule_changed" class="brief-row" to="/test-cases?status=rule_changed">
              <Layers :size="18" /><b>规则已变，需核对 {{ data.stats.cases_rule_changed }} 条用例</b><ChevronRight :size="16" />
            </router-link>
          </section>
          <section class="progress-list num">
            <h2 class="panel-title">测试进度</h2>
            <router-link to="/test-cases" class="progress-row">
              <span>用例生效
                <small>待评审 {{ data.stats.cases_in_review }} 条</small>
                <small v-if="data.stats.p0_summary?.total">
                  P0 执行 {{ data.stats.p0_summary.executed }}/{{ data.stats.p0_summary.total }}，通过 {{ data.stats.p0_summary.passed }} 条
                </small>
                <small v-else-if="data.stats.exec_coverage">{{ data.stats.exec_coverage }}</small>
              </span>
              <b>{{ data.stats.cases_approved }} / {{ data.stats.cases_total }}</b>
              <el-progress :percentage="percent(data.stats.cases_approved, data.stats.cases_total)" :show-text="false" />
            </router-link>
            <router-link to="/regression" class="progress-row">
              <span>核心回归 <small>{{ data.stats.reg_pass_rate_num == null ? '待执行' : '通过率 ' + data.stats.reg_pass_rate }}</small></span>
              <b>{{ data.stats.reg_coverage || '共 ' + data.stats.regression_total + ' 条' }}</b>
              <el-progress v-if="data.stats.reg_total" :percentage="percent(data.stats.reg_executed ?? 0, data.stats.reg_total)" :show-text="false" />
            </router-link>
            <a v-if="coverage" href="#api-coverage" class="progress-row">
              <span>接口覆盖 <small>已调用 {{ coverage.runtime_visited }} / {{ coverage.total }}</small></span>
              <b>{{ coverage.total ? coverage.runtime_pct + '%' : '暂无数据' }}</b>
              <el-progress :percentage="Math.min(100, coverage.runtime_pct)" :show-text="false" color="var(--success)" />
            </a>
            <small v-if="data.layered_coverage?.is_unbounded_scope">覆盖范围待确认，仅统计已发现的接口。</small>
          </section>
        </div>

        <el-drawer v-model="evidenceOpen" title="上线评估依据" size="min(680px, 90vw)" destroy-on-close>
          <p class="evidence-summary">{{ data.gate.summary }}</p>
          <div v-for="item in data.gate.checklist" :key="item.key" class="check">
            <el-icon :color="item.passed ? 'var(--success)' : 'var(--danger)'">
              <CircleCheck v-if="item.passed" /><CircleClose v-else />
            </el-icon>
            <span>{{ item.label }}<small>{{ item.detail }}</small></span>
          </div>
          <section v-for="group in evidenceGroups" :key="group.title" class="evidence-group">
            <h3>{{ group.title }}（{{ group.items.length }}）</h3>
            <div v-for="item in group.items" :key="item.id" class="evidence-case">
              <router-link :to="{ path: '/test-cases', query: { case: item.id, tab: 'edit' } }">
                <b>{{ item.code }}</b>　{{ item.title }}
              </router-link>
              <details v-if="item.detail && item.detail.length >= 96">
                <summary>查看执行说明</summary>
                <small>{{ item.detail }}</small>
              </details>
              <small v-else-if="item.detail">{{ item.detail }}</small>
            </div>
          </section>
        </el-drawer>
      </template>
    </WorkspacePanel>

    <template v-if="data?.version && data.stats && data.gate">
      <div class="recent">
        <div class="panel-header">
          <h2 class="panel-title">近期测试执行记录</h2>
          <el-button v-if="(data.recent_runs?.length || 0) > 4" link type="primary" @click="showAllRuns = !showAllRuns">
            {{ showAllRuns ? '收起记录' : '查看全部 ' + data.recent_runs?.length + ' 条' }}
          </el-button>
        </div>
        <div class="panel-body" style="padding: 0">
          <el-table class="clickable-table" empty-text="该版本尚无执行记录" :data="data.recent_runs?.slice(0, showAllRuns ? undefined : 4) || []" @row-click="handleRunRowClick">
            <el-table-column label="批次类型" min-width="150">
              <template #default="{ row }">
                <span class="status-pill" :class="row.kind === 'regression' ? 'pill-primary' : 'pill-muted'">
                  {{ runKindLabel(row) }}
                </span>
              </template>
            </el-table-column>
            <el-table-column label="检查通过 / 未通过" min-width="160">
              <template #default="{ row }">
                <span class="num" style="color: var(--success); font-weight: 600">{{ row.summary?.passed ?? 0 }}</span>
                <span style="margin: 0 4px; color: var(--text-muted)">/</span>
                <span class="num" style="color: var(--danger); font-weight: 600">{{ row.summary?.failed ?? 0 }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="triggered_by" label="触发人" min-width="112" />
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
      <!-- 趋势、风险和测试维度 -->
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
              <div><strong>{{ risk.module }}</strong><br />
                <small>未修复 {{ risk.open_defects }} · 失败 {{ risk.failed }} · 需核对 {{ risk.rule_changed }}</small>
              </div>
              <span class="status-pill" :class="riskLevelPill(risk.level)">{{ riskLevelLabel(risk.level) }} · {{ risk.score }}</span>
            </div>
            <el-empty v-if="!data.top_risks?.length" description="暂无风险热点" :image-size="110" />
          </div>
        </div>
        <div class="panel">
          <div class="panel-header">
            <h2 class="panel-title">各类测试的覆盖情况</h2>
            <span class="panel-note">按生效用例的最新执行结果统计</span>
          </div>
          <div class="panel-body">
            <table v-if="data.radar?.length && !data.radar.some(r => r.score > 0)" class="dimension-table num">
              <thead><tr><th>维度</th><th>用例</th><th>生效</th><th>通过</th></tr></thead>
              <tbody>
                <tr v-for="row in data.radar" :key="row.dimension">
                  <td>{{ row.label }}</td><td>{{ row.total }}</td><td>{{ row.approved }}</td>
                  <td>{{ row.approved ? row.passed : '—' }}</td>
                </tr>
              </tbody>
            </table>
            <EChartBox v-else :option="radarOption" height="300px" title="各类测试的覆盖情况" empty-text="本版本暂无各类用例的统计数据" />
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
.gate-summary { padding: 14px 0 18px; border-bottom: 1px solid var(--border); }
.gate-info, .gate-info h2 { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
.gate-info h2 { color: var(--text-strong); font-size: 21px; margin: 0; background: none; gap: 8px; }
.gate-info .pill-danger { color: var(--danger); }
.gate-info .pill-success { color: var(--success); }
.gate-info .pill-warning { color: var(--warning); }
.score { font-size: 14px; border-left: 1px solid var(--border); padding-left: 14px; color: var(--text-muted); }
.gate-info .record { margin-left: auto; }
.reasons { color: var(--text-muted); margin: 8px 0 0; overflow-wrap: anywhere; }
.brief { display: grid; grid-template-columns: repeat(2, minmax(0,1fr)); padding: 20px 0 14px; gap: 32px; border-bottom: 1px solid var(--border); }
.brief section { min-width: 0; }
.brief h2 { margin-bottom: 6px; font-size: 17px; }
.brief-row, .progress-row {
  display: grid; align-items: center; gap: 12px; width: 100%; padding: 10px 4px;
  color: var(--text); font: inherit; text-align: left; border: none; background: none;
  text-decoration: none; cursor: pointer;
}
.brief-row { grid-template-columns: 20px minmax(0,1fr) 16px; }
.brief-row + .brief-row { border-top: 1px solid var(--border-subtle); }
.brief-row:hover, .progress-row:hover, .evidence-case:hover { background: var(--bg-hover); color: var(--primary); }
.brief-row svg:first-child { color: var(--primary); }
.brief-row svg.alert-icon:first-child { color: var(--warning); }
.brief b { font-weight: 550; }
.brief small, .check small, .evidence-case small { color: var(--text-muted); font-size: 13px; }
.brief-row small { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.progress-list { border-left: 1px solid var(--border); padding-left: 32px; }
.progress-row { grid-template-columns: 1fr auto; gap: 7px; }
.progress-row small { margin-left: 8px; }
.progress-row .el-progress { grid-column: 1 / -1; }
.evidence-summary { margin: 0 0 14px; line-height: 1.8; }
.check { display: flex; gap: 8px; align-items: baseline; padding: 6px 0; }
.check small, .evidence-case small { display: block; }
.evidence-group, .evidence-summary, .check { overflow-wrap: anywhere; }
.evidence-case { display: block; color: var(--text); padding: 10px 0; text-decoration: none; border-top: 1px solid var(--border); }
.evidence-case a { display: block; text-decoration: none; color: inherit; }
.evidence-case summary { cursor: pointer; margin-top: 4px; font-size: 13px; }
.evidence-case b, .evidence-case summary { color: var(--primary); }
.dimension-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.dimension-table :is(th,td) { padding: 11px 8px; text-align: right; border-bottom: 1px solid var(--border-subtle); }
.dimension-table th { color: var(--text-muted); font-weight: 500; background: var(--bg-subtle); }
.dimension-table :is(th,td):first-child { text-align: left; }
.recent .panel-header { padding: 4px 0 12px; border: 0; }
.recent .panel-title { font-size: 17px; }
.secondary-kpis, .api-grid { display: grid; gap: var(--gutter); }
#api-coverage { scroll-margin-top: 68px; }
.risk-list { padding: 0 var(--gutter); max-height: 330px; overflow: auto; }
.risk { display: flex; align-items: center; gap: 12px; padding: 16px 0; border-bottom: 1px solid var(--border-subtle); overflow-wrap: anywhere; }
.risk strong { font-size: 16px; }
.risk small { color: var(--text-muted); }
.risk .status-pill { margin-left: auto; flex-shrink: 0; }
.rank { font-size: 13px; border-radius: 50%; background: var(--bg-subtle); padding: 2px 8px; }
.risk:first-child .rank { background: var(--lemon); }
.secondary-kpis { grid-template-columns: repeat(3,minmax(0,1fr)); }
.api-grid { grid-template-columns: repeat(auto-fit,minmax(min(220px,100%),1fr)); }
.charts-grid { display: grid; grid-template-columns: minmax(0,1.4fr) repeat(2,minmax(0,1fr)); gap: var(--gutter); }
.panel-note { color: var(--text-muted); font-size: 12px; }
@media (max-width: 1200px) {
  .charts-grid { grid-template-columns: repeat(2,minmax(0,1fr)); }
  .charts-grid > :first-child { grid-column: 1 / -1; }
}
@media (max-width: 900px) {
  .brief, .charts-grid, .secondary-kpis { grid-template-columns: minmax(0,1fr); gap: 12px; }
  .progress-list { padding-left: 0; border: none; }
}
</style>

<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import {
  Check,
  CircleCheck,
  CircleClose,
  Plus,
  Refresh,
  Stamp,
} from '@element-plus/icons-vue'
import type { EChartsOption } from 'echarts'
import { evolutionApi } from '@/api'
import { useAppStore } from '@/stores/app'
import type { DefectSeverity, EvolutionData } from '@/types/api'
import { GATE_DECISION_MAP, SEVERITY_MAP, formatTime } from '@/utils/labels'
import EChartBox from '@/components/EChartBox.vue'

const store = useAppStore()

const activeTab = ref('patterns')
const loading = ref(false)
const data = ref<EvolutionData | null>(null)

async function loadEvolution() {
  if (!store.activeProjectId) {
    data.value = null
    return
  }
  loading.value = true
  try {
    data.value = await evolutionApi.get(store.activeProjectId, store.activeVersionId || undefined)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '加载质量进化数据失败')
  } finally {
    loading.value = false
  }
}

watch(
  () => [store.activeProjectId, store.activeVersionId],
  () => {
    void loadEvolution()
  },
  { immediate: true }
)

// ---- 手动添加缺陷模式
const patternDialog = ref(false)
const savingPattern = ref(false)
const patternForm = reactive({
  title: '',
  defect_type: '越权放行',
  severity: 'major' as DefectSeverity,
  symptom: '',
  root_cause_pattern: '',
  prevention_rule: '',
})

const defectTypeOptions = [
  '参数校验未生效',
  '接口直抛500',
  '越权放行',
  '数据不一致',
  '状态流转异常',
  '页面布局调整',
  '操作交互优化',
  '性能超时',
  '其他',
]

function openPatternDialog() {
  patternForm.title = ''
  patternForm.defect_type = '越权放行'
  patternForm.severity = 'major'
  patternForm.symptom = ''
  patternForm.root_cause_pattern = ''
  patternForm.prevention_rule = ''
  patternDialog.value = true
}

async function submitPattern() {
  if (!store.activeProjectId || !patternForm.title.trim()) {
    ElMessage.warning('请填写缺陷模式标题')
    return
  }
  savingPattern.value = true
  try {
    await evolutionApi.createPattern(store.activeProjectId, {
      title: patternForm.title.trim(),
      defect_type: patternForm.defect_type,
      severity: patternForm.severity,
      symptom: patternForm.symptom.trim(),
      root_cause_pattern: patternForm.root_cause_pattern.trim(),
      prevention_rule: patternForm.prevention_rule.trim(),
    })
    patternDialog.value = false
    await loadEvolution()
    ElMessage.success('缺陷模式已沉淀至错题本')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '新增缺陷模式失败')
  } finally {
    savingPattern.value = false
  }
}

// ---- 记录本次发布门禁决策
const decisionDialog = ref(false)
const decisionSummary = ref('')
const recording = ref(false)

function openDecisionDialog() {
  decisionSummary.value = data.value?.current_gate?.summary || ''
  decisionDialog.value = true
}

async function submitDecision() {
  if (!store.activeProjectId || !store.activeVersionId) return
  recording.value = true
  try {
    const res = await evolutionApi.recordReleaseCheck(store.activeProjectId, {
      version_id: store.activeVersionId,
      summary: decisionSummary.value.trim(),
    })
    decisionDialog.value = false
    await loadEvolution()
    ElMessage.success(`已归档本次门禁决策（${res.decision}，评分 ${res.quality_score}）`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '记录门禁决策失败')
  } finally {
    recording.value = false
  }
}

// ---- ECharts 跨版本质量进化趋势
const scoreAndFpOption = computed<EChartsOption | null>(() => {
  const list = data.value?.trend || []
  if (!list.length) return null
  return {
    tooltip: { trigger: 'axis' },
    legend: { top: 0, textStyle: { fontSize: 12, color: '#344054' } },
    grid: { left: 46, right: 48, top: 40, bottom: 28 },
    xAxis: {
      type: 'category',
      data: list.map((t) => t.version_name),
      axisLabel: { fontSize: 12, color: '#344054' },
    },
    yAxis: [
      {
        type: 'value',
        name: '质量评分',
        min: 0,
        max: 100,
        nameTextStyle: { fontSize: 12, color: '#667085' },
        axisLabel: { fontSize: 12, color: '#667085' },
        splitLine: { lineStyle: { color: '#eaecf0' } },
      },
      {
        type: 'value',
        name: '误报率(%)',
        min: 0,
        max: 100,
        nameTextStyle: { fontSize: 12, color: '#667085' },
        axisLabel: { fontSize: 12, color: '#667085', formatter: '{value}%' },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: '版本质量评分',
        type: 'line',
        symbol: 'circle',
        symbolSize: 8,
        lineStyle: { width: 2.5, color: '#165dff' },
        itemStyle: { color: '#165dff' },
        data: list.map((t) => t.quality_score),
      },
      {
        name: 'AI 误报率(%)',
        type: 'line',
        yAxisIndex: 1,
        symbol: 'triangle',
        symbolSize: 9,
        lineStyle: { width: 2, type: 'dashed', color: '#b54708' },
        itemStyle: { color: '#b54708' },
        data: list.map((t) => t.fp_rate ?? 0),
      },
    ],
  }
})

const assetsAndDefectsOption = computed<EChartsOption | null>(() => {
  const list = data.value?.trend || []
  if (!list.length) return null
  return {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    legend: { top: 0, textStyle: { fontSize: 12, color: '#344054' } },
    grid: { left: 46, right: 20, top: 40, bottom: 28 },
    xAxis: {
      type: 'category',
      data: list.map((t) => t.version_name),
      axisLabel: { fontSize: 12, color: '#344054' },
    },
    yAxis: {
      type: 'value',
      minInterval: 1,
      axisLabel: { fontSize: 12, color: '#667085' },
      splitLine: { lineStyle: { color: '#eaecf0' } },
    },
    series: [
      {
        name: '已锁定用例数',
        type: 'bar',
        barMaxWidth: 24,
        itemStyle: { color: '#165dff', borderRadius: [4, 4, 0, 0] },
        data: list.map((t) => t.cases_approved),
      },
      {
        name: 'P0/P1 回归池规模',
        type: 'bar',
        barMaxWidth: 24,
        itemStyle: { color: '#0b7a5c', borderRadius: [4, 4, 0, 0] },
        data: list.map((t) => t.regression_total),
      },
      {
        name: '有效缺陷总数',
        type: 'bar',
        barMaxWidth: 24,
        itemStyle: { color: '#c4322b', borderRadius: [4, 4, 0, 0] },
        data: list.map((t) => t.defects_total),
      },
    ],
  }
})
</script>

<template>
  <div v-loading="loading" class="page-wrap">
    <div class="page-head">
      <div>
        <h1 class="page-title">质量进化中心</h1>
        <p class="page-desc">
          沉淀缺陷模式（历史错题本）反哺 W1/W1.5，记录版本发布门禁决策并追踪跨版本 AI 质量效能趋势。
        </p>
      </div>
      <div class="page-actions">
        <el-button :icon="Refresh" @click="loadEvolution">刷新</el-button>
        <el-button :icon="Plus" :disabled="!store.activeProjectId" @click="openPatternDialog">新增缺陷模式</el-button>
        <el-button type="primary" :icon="Stamp" :disabled="!store.activeVersionId" @click="openDecisionDialog">
          记录本次发布门禁决策
        </el-button>
      </div>
    </div>

    <div class="panel" style="padding: 8px 18px 18px">
      <el-tabs v-model="activeTab">
        <!-- Tab 1: 缺陷模式库（历史错题本） -->
        <el-tab-pane :label="`缺陷模式库（${data?.patterns?.length || 0}）`" name="patterns">
          <div v-if="data?.patterns?.length" class="pattern-grid">
            <article v-for="p in data.patterns" :key="p.id" class="pattern-card">
              <div class="pattern-head">
                <div class="pattern-title">{{ p.title }}</div>
                <span class="status-pill" :class="SEVERITY_MAP[p.severity]?.pill || 'pill-muted'">
                  {{ SEVERITY_MAP[p.severity]?.label || p.severity }}
                </span>
              </div>
              <div class="pattern-badges">
                <el-tag size="small" type="info" effect="plain">{{ p.defect_type }}</el-tag>
                <span class="status-pill pill-primary num">累计命中 {{ p.occurrence_count }} 次</span>
                <span v-if="p.linked_defect_ids.length" class="num" style="font-size: 12px; color: var(--text-muted)">
                  关联缺陷 {{ p.linked_defect_ids.length }} 条
                </span>
              </div>
              <div class="pattern-field">
                <div class="field-cap">典型现象 (Symptom)</div>
                <div class="field-val">{{ p.symptom || '-' }}</div>
              </div>
              <div class="pattern-field">
                <div class="field-cap">共性根因模式 (Root Cause Pattern)</div>
                <div class="field-val">{{ p.root_cause_pattern || '-' }}</div>
              </div>
              <div class="pattern-field prevention-box">
                <div class="field-cap">预防规则（自动注入后续评审与回归设计）</div>
                <div class="field-val">{{ p.prevention_rule || '-' }}</div>
              </div>
            </article>
          </div>
          <el-empty v-else description="暂无沉淀的缺陷模式，可在缺陷中心一键沉淀或点击右上角手动新增" />
        </el-tab-pane>

        <!-- Tab 2: 发布门禁检查与历史决策 -->
        <el-tab-pane :label="`发布门禁检查与历史决策（${data?.decisions?.length || 0}）`" name="gate">
          <div v-if="data?.current_gate" class="current-gate-box">
            <div class="gate-top">
              <div>
                <div style="font-size: 15px; font-weight: 600; color: var(--text-strong)">
                  当前版本门禁评估（{{ store.activeVersion?.name || '-' }}）
                </div>
                <p style="margin: 4px 0 0; font-size: 13px; color: var(--text)">{{ data.current_gate.summary }}</p>
              </div>
              <div style="display: flex; align-items: center; gap: 10px">
                <span class="status-pill" :class="GATE_DECISION_MAP[data.current_gate.decision]?.pill || 'pill-primary'">
                  {{ GATE_DECISION_MAP[data.current_gate.decision]?.label || data.current_gate.decision }}
                </span>
                <span class="num" style="font-size: 18px; font-weight: 700; color: var(--text-strong)">
                  {{ data.current_gate.quality_score }} / 100
                </span>
                <el-button type="primary" size="small" :icon="Stamp" @click="openDecisionDialog">记录本次决策</el-button>
              </div>
            </div>

            <el-table :data="data.current_gate.checklist" size="small" border style="margin-top: 12px">
              <el-table-column prop="label" label="门禁检查项" min-width="220" />
              <el-table-column label="检查结果" width="110" align="center">
                <template #default="{ row }">
                  <span class="status-pill" :class="row.passed ? 'pill-success' : 'pill-danger'">
                    <el-icon>
                      <CircleCheck v-if="row.passed" />
                      <CircleClose v-else />
                    </el-icon>
                    {{ row.passed ? '通过' : '未通过' }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column prop="detail" label="实测详情" min-width="240" />
            </el-table>
          </div>

          <h3 class="sub-heading">历史发布门禁决策记录</h3>
          <el-table :data="data?.decisions || []" border stripe>
            <el-table-column prop="version_name" label="版本" width="120">
              <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.version_name || '-' }}</span></template>
            </el-table-column>
            <el-table-column label="决策结论" width="160">
              <template #default="{ row }">
                <span class="status-pill" :class="GATE_DECISION_MAP[row.decision]?.pill || 'pill-muted'">
                  {{ GATE_DECISION_MAP[row.decision]?.label || row.decision }}
                </span>
              </template>
            </el-table-column>
            <el-table-column label="质量评分" width="96" align="right">
              <template #default="{ row }"><span class="num" style="font-weight: 600">{{ row.quality_score }}</span></template>
            </el-table-column>
            <el-table-column label="阻断缺陷数" width="106" align="right">
              <template #default="{ row }"><span class="num">{{ row.blocking_defect_ids.length }}</span></template>
            </el-table-column>
            <el-table-column prop="summary" label="决策摘要" min-width="240" />
            <el-table-column prop="created_by" label="记录人" width="100" />
            <el-table-column label="记录时间" width="144">
              <template #default="{ row }"><span class="num">{{ formatTime(row.created_at) }}</span></template>
            </el-table-column>
          </el-table>
        </el-tab-pane>

        <!-- Tab 3: 跨版本质量进化趋势 -->
        <el-tab-pane label="跨版本质量进化趋势" name="trend">
          <div class="charts-grid">
            <div class="chart-card">
              <div class="chart-title">质量评分与 AI 误报率演进</div>
              <EChartBox :option="scoreAndFpOption" height="300px" empty-text="暂无跨版本质量评分数据" />
            </div>
            <div class="chart-card">
              <div class="chart-title">锁定用例、回归规模与缺陷数演进</div>
              <EChartBox :option="assetsAndDefectsOption" height="300px" empty-text="暂无跨版本测试资产趋势" />
            </div>
          </div>

          <h3 class="sub-heading">版本进化明细对比表</h3>
          <el-table :data="data?.trend || []" border stripe>
            <el-table-column prop="version_name" label="版本" width="140">
              <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.version_name }}</span></template>
            </el-table-column>
            <el-table-column prop="quality_score" label="质量评分" width="110" align="right" />
            <el-table-column prop="cases_approved" label="已锁定用例数" width="130" align="right" />
            <el-table-column prop="regression_total" label="P0/P1 回归池" width="130" align="right" />
            <el-table-column prop="defects_total" label="有效缺陷数" width="120" align="right" />
            <el-table-column label="AI 误报率" min-width="120" align="right">
              <template #default="{ row }">
                <span class="num">{{ row.fp_rate !== null ? `${row.fp_rate}%` : '-' }}</span>
              </template>
            </el-table-column>
          </el-table>
        </el-tab-pane>
      </el-tabs>
    </div>

    <!-- 新增缺陷模式弹窗 -->
    <el-dialog v-model="patternDialog" title="手动沉淀缺陷模式（历史错题本）" width="580px" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="模式标题" required>
          <el-input v-model="patternForm.title" placeholder="例如 敏感列表接口缺失权限注解与部门数据范围过滤" />
        </el-form-item>
        <div class="two-col">
          <el-form-item label="缺陷类型">
            <el-select v-model="patternForm.defect_type" filterable allow-create style="width: 100%">
              <el-option v-for="t in defectTypeOptions" :key="t" :label="t" :value="t" />
            </el-select>
          </el-form-item>
          <el-form-item label="严重级别">
            <el-select v-model="patternForm.severity" style="width: 100%">
              <el-option label="致命" value="critical" />
              <el-option label="严重" value="major" />
              <el-option label="一般" value="minor" />
              <el-option label="提示" value="trivial" />
            </el-select>
          </el-form-item>
        </div>
        <el-form-item label="典型症状 (symptom)">
          <el-input v-model="patternForm.symptom" type="textarea" :rows="2" />
        </el-form-item>
        <el-form-item label="共性根因模式 (root_cause_pattern)">
          <el-input v-model="patternForm.root_cause_pattern" type="textarea" :rows="2" />
        </el-form-item>
        <el-form-item label="预防规则 (prevention_rule)">
          <el-input v-model="patternForm.prevention_rule" type="textarea" :rows="3" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="patternDialog = false">取消</el-button>
        <el-button type="primary" :icon="Check" :loading="savingPattern" @click="submitPattern">沉淀至模式库</el-button>
      </template>
    </el-dialog>

    <!-- 记录发布门禁决策弹窗 -->
    <el-dialog v-model="decisionDialog" title="记录版本发布门禁决策" width="520px" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="决策意见与审批说明">
          <el-input v-model="decisionSummary" type="textarea" :rows="4" placeholder="记录本次发布检查结论、风险豁免或阻断要求" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="decisionDialog = false">取消</el-button>
        <el-button type="primary" :loading="recording" @click="submitDecision">确认归档</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.pattern-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}

@media (max-width: 1000px) {
  .pattern-grid {
    grid-template-columns: 1fr;
  }
}

.pattern-card {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 14px 16px;
  background: var(--bg-surface);
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.pattern-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
}

.pattern-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-strong);
}

.pattern-badges {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.pattern-field {
  font-size: 12px;
}

.field-cap {
  font-weight: 600;
  color: var(--text-muted);
  margin-bottom: 2px;
}

.field-val {
  color: var(--text-strong);
  line-height: 1.55;
}

.prevention-box {
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  background: var(--primary-soft);
  border: 1px solid var(--primary-border);
}

.current-gate-box {
  padding: 14px 16px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: #fafbfd;
}

.gate-top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.sub-heading {
  margin: 18px 0 10px;
  font-size: 14px;
  font-weight: 600;
  color: var(--text-strong);
}

.charts-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}

@media (max-width: 1040px) {
  .charts-grid {
    grid-template-columns: 1fr;
  }
}

.chart-card {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 14px;
  background: var(--bg-surface);
}

.chart-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
  margin-bottom: 10px;
}

.two-col {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0 12px;
}
</style>

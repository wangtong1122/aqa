<script setup lang="ts">
import WorkspacePanel from '@/components/WorkspacePanel.vue'
import { History } from '@lucide/vue'
import { chartColor } from '@/utils/theme'
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import {
  Check,
  CircleCheck,
  CircleClose,
  Plus,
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

let requestId = 0
const decisionDialog = ref(false)
const reviewedGate = ref<EvolutionData['current_gate']>(null)

async function loadEvolution() {
  const id = ++requestId
  decisionDialog.value = false
  data.value = null
  if (!store.activeProjectId) {
    data.value = null
    return
  }
  loading.value = true
  try {
    const result = await evolutionApi.get(store.activeProjectId, store.activeVersionId || undefined)
    if (id === requestId) data.value = result
  } catch (err) {
    if (id === requestId) ElMessage.error(err instanceof Error ? err.message : '加载质量进化数据失败')
  } finally {
    if (id === requestId) loading.value = false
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
    ElMessage.success('已将这类缺陷加入历史避坑库')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '新增缺陷模式失败')
  } finally {
    savingPattern.value = false
  }
}

// ---- 记录本次发布门禁决策
const decisionSummary = ref('')
const recording = ref(false)
const promotingKey = ref('')

async function handlePromote(patternId: string, target: 'rule' | 'checklist') {
  if (!store.activeProjectId) return
  promotingKey.value = `${patternId}:${target}`
  try {
    const res = await evolutionApi.promotePattern(store.activeProjectId, patternId, target)
    if (target === 'rule') {
      ElMessage.success(`已转为正式业务规则（${String(res.code || '')}），后续生成用例将自动参考`)
    } else {
      ElMessage.success(`已加入「${String(res.checklist_name || '评审检查清单')}」，后续 AI 评审将自动把关`)
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '转化失败')
  } finally {
    promotingKey.value = ''
  }
}

function openDecisionDialog() {
  if (!data.value?.current_gate) return
  reviewedGate.value = data.value.current_gate
  decisionSummary.value = reviewedGate.value.summary || ''
  decisionDialog.value = true
}

async function submitDecision() {
  if (!store.activeProjectId || !store.activeVersionId) return
  recording.value = true
  try {
    // 传回用户打开确认框时看到的清单和证据摘要，避免把确认期间产生的新结果误作已审阅的证据。
    const res = await evolutionApi.recordReleaseCheck(store.activeProjectId, {
      version_id: store.activeVersionId,
      summary: decisionSummary.value.trim(),
      manifest_id: reviewedGate.value?.manifest_id,
      evidence_hash: reviewedGate.value?.evidence_hash,
    })
    decisionDialog.value = false
    await loadEvolution()
    ElMessage.success(
      `已保存本次上线结论（评分 ${res.quality_score !== null && res.quality_score !== undefined ? res.quality_score : '未评估'}）`
    )
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存上线结论失败')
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
    legend: { type: 'scroll', top: 0, textStyle: { fontSize: 12, color: chartColor('text') } },
    grid: { left: 46, right: 48, top: 62, bottom: 28 },
    xAxis: {
      type: 'category',
      data: list.map((t) => t.version_name),
      axisLabel: { fontSize: 12, color: chartColor('text') },
    },
    yAxis: [
      {
        type: 'value',
        name: '质量评分',
        min: 0,
        max: 100,
        nameTextStyle: { fontSize: 12, color: chartColor('text-muted') },
        axisLabel: { fontSize: 12, color: chartColor('text-muted') },
        splitLine: { lineStyle: { color: chartColor('border-subtle') } },
      },
      {
        type: 'value',
        name: '误报率(%)',
        min: 0,
        max: 100,
        nameTextStyle: { fontSize: 12, color: chartColor('text-muted') },
        axisLabel: { fontSize: 12, color: chartColor('text-muted'), formatter: '{value}%' },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: '版本质量评分',
        type: 'line',
        symbol: 'circle',
        symbolSize: 8,
        connectNulls: false,
        lineStyle: { width: 2.5, color: chartColor('chart-line') },
        itemStyle: { color: chartColor('chart-line') },
        data: list.map((t) => t.quality_score),
      },
      {
        name: 'AI 误报率(%)',
        type: 'line',
        yAxisIndex: 1,
        symbol: 'triangle',
        symbolSize: 9,
        lineStyle: { width: 2, type: 'dashed', color: chartColor('warning') },
        itemStyle: { color: chartColor('warning') },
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
    legend: { type: 'scroll', top: 0, textStyle: { fontSize: 12, color: chartColor('text') } },
    grid: { left: 46, right: 20, top: 40, bottom: 28 },
    xAxis: {
      type: 'category',
      data: list.map((t) => t.version_name),
      axisLabel: { fontSize: 12, color: chartColor('text') },
    },
    yAxis: {
      type: 'value',
      minInterval: 1,
      axisLabel: { fontSize: 12, color: chartColor('text-muted') },
      splitLine: { lineStyle: { color: chartColor('border-subtle') } },
    },
    series: [
      {
        name: '已生效用例数',
        type: 'bar',
        barMaxWidth: 24,
        itemStyle: { color: chartColor('chart-line'), borderRadius: [4, 4, 0, 0] },
        data: list.map((t) => t.cases_approved),
      },
      {
        name: '核心回归用例数',
        type: 'bar',
        barMaxWidth: 24,
        itemStyle: { color: chartColor('lavender-ink'), borderRadius: [4, 4, 0, 0] },
        data: list.map((t) => t.regression_total),
      },
      {
        name: '有效缺陷总数',
        type: 'bar',
        barMaxWidth: 24,
        itemStyle: { color: chartColor('danger'), borderRadius: [4, 4, 0, 0] },
        data: list.map((t) => t.defects_total),
      },
    ],
  }
})
</script>

<template>
  <div v-loading="loading" class="page-wrap">
    <WorkspacePanel
      title="历史避坑与复盘"
      :icon="History"
      hint="把典型缺陷转成业务规则和评审检查项，对比历次上线评估。"
      refresh-label="刷新复盘记录"
      @refresh="loadEvolution"
    >
      <template #actions>
        <el-button :icon="Plus" :disabled="!store.activeProjectId" @click="openPatternDialog">新增避坑记录</el-button>
        <el-button type="primary" :icon="Stamp" :disabled="!store.activeVersionId || !data?.current_gate" @click="openDecisionDialog">
          记录上线结论
        </el-button>
      </template>

      <div class="workspace-tabs">
        <el-tabs v-model="activeTab">
          <!-- Tab 1: 历史避坑库 -->
          <el-tab-pane :label="`历史避坑库（${data?.patterns?.length || 0}）`" name="patterns" lazy>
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
                  <span class="status-pill pill-primary num">累计出现 {{ p.occurrence_count }} 次</span>
                  <span v-if="p.linked_defect_ids.length" class="num" style="font-size: 12px; color: var(--text-muted)">
                    关联缺陷 {{ p.linked_defect_ids.length }} 条
                  </span>
                </div>
                <div class="pattern-field">
                  <div class="field-cap">常见表现</div>
                  <div class="field-val">{{ p.symptom || '-' }}</div>
                </div>
                <div class="pattern-field">
                  <div class="field-cap">常见原因</div>
                  <div class="field-val">{{ p.root_cause_pattern || '-' }}</div>
                </div>
                <div class="pattern-field prevention-box">
                  <div class="field-cap">防坑措施（以后设计用例和评审时重点把关）</div>
                  <div class="field-val">{{ p.prevention_rule || '-' }}</div>
                </div>
                <div style="display: flex; gap: 8px; margin-top: 10px; justify-content: flex-end">
                  <el-button
                    size="small"
                    plain
                    type="primary"
                    :loading="promotingKey === `${p.id}:rule`"
                    @click="handlePromote(p.id, 'rule')"
                  >
                    转为业务规则
                  </el-button>
                  <el-button
                    size="small"
                    plain
                    type="success"
                    :loading="promotingKey === `${p.id}:checklist`"
                    @click="handlePromote(p.id, 'checklist')"
                  >
                    加入评审清单
                  </el-button>
                </div>
              </article>
            </div>
            <el-empty v-else description="暂无历史避坑记录，可在缺陷中心一键归入或点击右上角手动新增" />
          </el-tab-pane>

          <!-- Tab 2: 上线质量评估与历史结论 -->
          <el-tab-pane :label="`上线质量评估与记录（${data?.decisions?.length || 0}）`" name="gate" lazy>
            <div v-if="data?.current_gate" class="current-gate-box">
              <div class="gate-top">
                <div>
                  <div style="font-size: 15px; font-weight: 600; color: var(--text-strong)">
                    当前版本上线评估（{{ store.activeVersionLabel || '-' }}）
                  </div>
                  <p style="margin: 4px 0 0; font-size: 13px; color: var(--text)">{{ data.current_gate.summary }}</p>
                </div>
                <div class="filter-group">
                  <span class="status-pill" :class="GATE_DECISION_MAP[data.current_gate.decision]?.pill || 'pill-muted'">
                    {{ GATE_DECISION_MAP[data.current_gate.decision]?.label || data.current_gate.decision }}
                  </span>
                  <span v-if="data.current_gate.scope_level === 'partial'" class="status-pill pill-warning">局部结论</span>
                  <span class="num" style="font-size: 18px; font-weight: 700; color: var(--text-strong)">
                    {{
                      data.current_gate.quality_score !== null && data.current_gate.quality_score !== undefined
                        ? `${data.current_gate.quality_score} / 100`
                        : '未评估'
                    }}
                  </span>
                  <el-button type="primary" size="small" :icon="Stamp" @click="openDecisionDialog">记录本次结论</el-button>
                </div>
              </div>

              <p v-if="data.current_gate.manifest_id">
                执行清单 {{ data.current_gate.manifest_id.slice(0, 8) }} · 构建 {{ data.current_gate.build_id || '未填写' }} · 环境 {{ data.current_gate.environment }}
              </p>
              <el-alert v-if="data.current_gate.approval_issue" type="warning" :closable="false"
                :title="'仅可归档 · ' + data.current_gate.approval_issue" />
              <el-table :data="data.current_gate.checklist" size="small" border style="margin-top: 12px">
                <el-table-column prop="label" label="上线检查项" min-width="220" />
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

            <h3 class="sub-heading">历史上线结论记录</h3>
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
                <template #default="{ row }">
                  <span class="num" style="font-weight: 600">
                    {{ row.quality_score !== null && row.quality_score !== undefined ? row.quality_score : '未评估' }}
                  </span>
                </template>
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

          <!-- Tab 3: 多版本质量变化趋势 -->
          <el-tab-pane label="多版本质量变化趋势" name="trend" lazy>
            <div class="charts-grid">
              <div class="chart-card">
                <div class="chart-title">质量评分与 AI 误报率变化</div>
                <EChartBox title="质量评分与 AI 误报率变化" :option="scoreAndFpOption" height="300px" empty-text="暂无多版本质量评分数据" />
              </div>
              <div class="chart-card">
                <div class="chart-title">已生效用例、核心回归数与缺陷数变化</div>
                <EChartBox title="已生效用例、核心回归数与缺陷数变化" :option="assetsAndDefectsOption" height="300px" empty-text="暂无多版本测试统计数据" />
              </div>
            </div>

            <h3 class="sub-heading">各版本质量对比表</h3>
            <el-table :data="data?.trend || []" border stripe>
              <el-table-column prop="version_name" label="版本" width="140">
                <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.version_name }}</span></template>
              </el-table-column>
              <el-table-column label="质量评分" width="110" align="right">
                <template #default="{ row }">
                  <span class="num">
                    {{ row.quality_score !== null && row.quality_score !== undefined ? row.quality_score : '-' }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column prop="cases_approved" label="已生效用例数" width="130" align="right" />
              <el-table-column prop="regression_total" label="核心回归数" width="130" align="right" />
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
    </WorkspacePanel>

    <!-- 新增避坑记录弹窗 -->
    <el-dialog v-model="patternDialog" title="新增历史避坑记录" width="var(--dialog-form)" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="问题标题" required>
          <el-input v-model="patternForm.title" placeholder="例如 敏感列表接口缺失权限校验与部门数据隔离" />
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
        <el-form-item label="常见表现">
          <el-input v-model="patternForm.symptom" type="textarea" :rows="2" />
        </el-form-item>
        <el-form-item label="常见原因">
          <el-input v-model="patternForm.root_cause_pattern" type="textarea" :rows="2" />
        </el-form-item>
        <el-form-item label="防坑措施">
          <el-input v-model="patternForm.prevention_rule" type="textarea" :rows="3" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="patternDialog = false">取消</el-button>
        <el-button type="primary" :icon="Check" :loading="savingPattern" @click="submitPattern">保存到避坑库</el-button>
      </template>
    </el-dialog>

    <!-- 记录发布门禁决策弹窗 -->
    <el-dialog v-model="decisionDialog" title="记录本版本上线结论" width="var(--dialog-short)" destroy-on-close>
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
  grid-template-columns: repeat(auto-fit, minmax(min(420px,100%),1fr));
  gap: var(--gutter);
}

@media (max-width: 1000px) {
  .pattern-grid {
    grid-template-columns: 1fr;
  }
}

.pattern-card {
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: var(--gutter);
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
  font-size: 18px;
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
  font-size: 14px;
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
  background: var(--bg-subtle);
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
    grid-template-columns: minmax(0, 1fr);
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

</style>

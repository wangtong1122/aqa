<script setup lang="ts">
import WorkspacePanel from '@/components/WorkspacePanel.vue'
import { RotateCcw } from '@lucide/vue'
import { useMedia } from '@/utils/useMedia'
import { computed, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  CircleCheck,
  CircleClose,
  Cpu,
  Filter,
  VideoPlay,
} from '@element-plus/icons-vue'
import { runsApi, testCasesApi } from '@/api'
import { useAppStore } from '@/stores/app'
import type { DiffSelectResp, BaselineCase, TestRunDetail, TestRunSummary } from '@/types/api'
import { DIMENSION_LABELS, formatTime } from '@/utils/labels'
import { diagnosisLabel, resultStatus, runStates } from '@/utils/runHistory'
import RunDetailDrawer from '@/components/RunDetailDrawer.vue'
import MarkdownViewer from '@/components/MarkdownViewer.vue'
import PageTaskWorkbench from '@/components/PageTaskWorkbench.vue'

const router = useRouter()
const store = useAppStore()
const compactTable = useMedia('(max-width: 959px)')
const inlineModule = useMedia('(max-width: 1239px)')
const taskWorkbenchRef = ref<InstanceType<typeof PageTaskWorkbench> | null>(null)

// 核心回归始终属于项目基线版本，不跟顶部子版本切换器联动
const baselineVersion = computed(() => store.versions.find((v) => v.is_baseline) || null)
const baselineVersionId = computed(() => baselineVersion.value?.id || '')

const versionNames = computed(() => new Map(store.versions.map(v => [v.id, v.name])))
const loading = ref(false)
const cases = ref<BaselineCase[]>([])
const candidates = ref<BaselineCase[]>([])
const runs = ref<TestRunSummary[]>([])
const selectedCases = ref<BaselineCase[]>([])

// 可加入核心回归的 P0 候选
const candidateDialog = ref(false)
const selectedCandidateIds = ref<string[]>([])
const addingCandidates = ref(false)

// 展开某批次时按需加载逐用例结果
const runDetailsCache = ref<Record<string, TestRunDetail>>({})
const loadingRunDetailId = ref('')
const runDrawerOpen = ref(false)
const activeRunId = ref('')

const runningRegression = ref(false)

// 按代码改动智能圈选回归范围弹窗
const diffDialog = ref(false)
const diffLoading = ref(false)
const diffForm = reactive({
  source_version_id: '',
  strategy: 'smart',
  base_ref: 'HEAD~1',
  base_commit: '',
  changed_files_text: '',
  include_p0: true,
})
const diffResult = ref<DiffSelectResp | null>(null)

function openDiffDialog() {
  diffResult.value = null
  diffForm.source_version_id = store.isBaselineActive ? '' : store.activeVersionId
  diffDialog.value = true
}

async function runDiffSelect() {
  if (!store.activeProjectId || !baselineVersionId.value) return
  diffLoading.value = true
  try {
    const manualFiles = diffForm.changed_files_text
      .split('\n')
      .map((s) => s.trim())
      .filter(Boolean)
    // 匹配范围是跨版本的核心回归池，source_version_id 只指定从哪个子版本读取代码变更。
    diffResult.value = await testCasesApi.selectRegressionByDiff(store.activeProjectId, baselineVersionId.value, {
      source_version_id: diffForm.source_version_id || undefined,
      strategy: diffForm.strategy,
      base_commit: diffForm.base_commit.trim() || undefined,
      base_ref: diffForm.base_ref.trim() || 'HEAD~1',
      changed_files: manualFiles,
      include_p0: diffForm.include_p0,
    })
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '分析代码改动失败')
  } finally {
    diffLoading.value = false
  }
}

const readinessLabels = {
  ready: '可执行', product_defect: '可执行', missing: '缺少脚本',
  stale: '脚本已失效', unverified: '脚本待验证', unapproved: '待评审', not_p0: '非 P0',
}
const runnableIds = computed(() => new Set(cases.value.filter(c => c.baseline_readiness.runnable).map(c => c.id)))
const scopeCases = computed(() => selectedCases.value.length ? selectedCases.value : cases.value)
const runnableCount = computed(() => scopeCases.value.filter(c => runnableIds.value.has(c.id)).length)
const diffRunnableCount = computed(() => diffResult.value?.matched_case_ids.filter(id => runnableIds.value.has(id)).length || 0)

async function handleRunRegression(byDiff = false) {
  if (!store.activeProjectId || !baselineVersionId.value || runningRegression.value) return
  // 空数组表示全量。推荐为空时不能提交，也不能丢掉需登记为受阻的用例。
  if (byDiff ? !diffRunnableCount.value : !runnableCount.value) return
  const ids = byDiff ? diffResult.value!.matched_case_ids : selectedCases.value.map(c => c.id)
  runningRegression.value = true
  try {
    const res = await runsApi.triggerBaselineRegression(store.activeProjectId, { case_ids: ids, auto_diagnose: true })
    if (byDiff) diffDialog.value = false
    const message = `已启动 ${res.case_count} 条核心回归用例`
    if (res.skipped_count) ElMessage.warning(`${message}，跳过 ${res.skipped_count} 条暂不可执行的用例`)
    else ElMessage.success(message)
    await taskWorkbenchRef.value?.watchTask(res.task_id)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '启动核心回归失败')
    await loadData()
  } finally {
    runningRegression.value = false
  }
}

async function removeFromRegression(row: BaselineCase) {
  if (!store.activeProjectId) return
  try {
    await ElMessageBox.confirm(
      `确认将「${row.code} ${row.title}」移出核心回归列表？用例本身不会被删除。`,
      '移出核心回归列表',
      { type: 'warning' }
    )
    await testCasesApi.toggleBaselineRegression(store.activeProjectId, row.id, false)
    await loadData()
    ElMessage.success(`已将 ${row.code} 移出核心回归列表`)
  } catch (err) {
    if (err !== 'cancel') ElMessage.error(err instanceof Error ? err.message : '操作失败')
  }
}

function openCandidateDialog() {
  selectedCandidateIds.value = []
  candidateDialog.value = true
}

async function addSelectedCandidates() {
  if (!store.activeProjectId || !selectedCandidateIds.value.length) {
    ElMessage.warning('请先勾选要加入核心回归列表的 P0 用例')
    return
  }
  addingCandidates.value = true
  try {
    for (const caseId of selectedCandidateIds.value) {
      await testCasesApi.toggleBaselineRegression(store.activeProjectId, caseId, true)
    }
    ElMessage.success(`已加入 ${selectedCandidateIds.value.length} 条 P0 用例到核心回归列表`)
    candidateDialog.value = false
    await loadData()
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '加入核心回归列表失败')
    await loadData()
  } finally {
    addingCandidates.value = false
  }
}

const apiCasesCount = computed(() => cases.value.filter((c) => c.regression_kind === 'api').length)
const uiCasesCount = computed(() => cases.value.filter((c) => c.regression_kind === 'ui').length)

const latestPassRateText = computed(() => {
  const latest = runs.value[0]
  if (!latest) return '待执行'
  const total = Number(latest.summary?.total || 0)
  const passed = Number(latest.summary?.passed || 0)
  if (!total) return '待执行'
  return `${((passed / total) * 100).toFixed(1)}% (${passed}/${total})`
})

let latestList = 0
async function loadData() {
  const request = ++latestList
  if (!store.activeProjectId || !baselineVersionId.value) {
    cases.value = []
    candidates.value = []
    runs.value = []
    loading.value = false
    return
  }
  loading.value = true
  try {
    const [reg, regRuns] = await Promise.all([
      testCasesApi.baselineRegression(store.activeProjectId),
      runsApi.list(store.activeProjectId, baselineVersionId.value, 'regression'),
    ])
    if (request !== latestList) return
    cases.value = reg.items
    candidates.value = reg.candidates
    runs.value = regRuns
    // 列表刷新后原批次可能已补齐结果，清空详情缓存，只预取最新批次，其他批次展开时再加载。
    runDetailsCache.value = {}
    if (regRuns.length) {
      void ensureRunDetail(regRuns[0].id)
    }
  } catch (err) {
    if (request === latestList) ElMessage.error(err instanceof Error ? err.message : '加载核心回归用例失败')
  } finally {
    if (request === latestList) loading.value = false
  }
}

watch(
  () => [store.activeProjectId, baselineVersionId.value],
  () => {
    void loadData()
  },
  { immediate: true }
)

async function ensureRunDetail(runId: string) {
  if (!store.activeProjectId || !baselineVersionId.value) return
  if (runDetailsCache.value[runId]) return
  loadingRunDetailId.value = runId
  try {
    const detail = await runsApi.detail(store.activeProjectId, baselineVersionId.value, runId)
    runDetailsCache.value[runId] = detail
  } catch {
    // 忽略
  } finally {
    if (loadingRunDetailId.value === runId) loadingRunDetailId.value = ''
  }
}

function onRunExpandChange(row: TestRunSummary, expandedRows: TestRunSummary[]) {
  if (expandedRows.some((r) => r.id === row.id)) {
    void ensureRunDetail(row.id)
  }
}

function goCaseDetail(row: BaselineCase) {
  // 核心回归跨版本展示，维护脚本时回到用例所属的子版本。
  store.selectVersion(row.version_id)
  const editCase = row.baseline_readiness.runnable || ['unapproved', 'not_p0'].includes(row.baseline_readiness.status)
  void router.push({ path: '/test-cases', query: { case: row.id, tab: editCase ? 'edit' : 'script' } })
}

function allCleanupsPassed(items?: Array<{ ok?: boolean }>): boolean {
  return Boolean(items?.length) && items!.every((c) => c.ok !== false)
}

function toStringList(v: unknown): string[] {
  if (Array.isArray(v)) return v.map((x) => String(x || '').trim()).filter(Boolean)
  if (typeof v === 'string' && v.trim()) return [v.trim()]
  return []
}

function extractTraceTags(trace?: Record<string, unknown> | null): {
  codeRefs: string[]
  apiEndpoints: string[]
  dbTables: string[]
} {
  if (!trace || typeof trace !== 'object') {
    return { codeRefs: [], apiEndpoints: [], dbTables: [] }
  }
  return {
    codeRefs: toStringList(trace.code_refs),
    apiEndpoints: toStringList(trace.api_endpoints),
    dbTables: toStringList(trace.db_tables),
  }
}

function hasTrace(trace?: Record<string, unknown> | null): boolean {
  const t = extractTraceTags(trace)
  return t.codeRefs.length + t.apiEndpoints.length + t.dbTables.length > 0
}

function compactRef(refStr: string): string {
  const parts = refStr.split('/')
  return parts.length > 2 ? parts.slice(-2).join('/') : refStr
}
</script>

<template>
  <div v-loading="loading" class="page-wrap">
    <WorkspacePanel
      title="核心回归测试"
      hint="回归清单由各子版本共用。仅可加入已评审且脚本验证通过的 P0 用例，请到「测试用例」维护脚本。"
      :icon="RotateCcw"
      refresh-label="刷新回归用例"
      @refresh="loadData()"
    >
      <template #tasks>
        <PageTaskWorkbench
          ref="taskWorkbenchRef"
          :project-id="store.activeProjectId"
          :version-id="baselineVersionId"
          scope="regression"
          title="回归执行任务"
          @task-completed="loadData()"
        />
      </template>
      <template #actions>
        <el-button :icon="Cpu" @click="openCandidateDialog">从子版本加入 P0（{{ candidates.length }}）</el-button>
        <el-button
          type="primary"
          :icon="VideoPlay"
          :loading="runningRegression"
          :disabled="!runnableCount"
          @click="handleRunRegression()"
        >
          执行核心回归
        </el-button>
      </template>

      <!-- 汇总指标条 -->
      <section class="summary-strip metric-strip workspace-body">
        <div class="kpi-card">
          <div class="kpi-label">核心回归用例数</div>
          <div class="kpi-value num">{{ cases.length }}</div>
          <div class="kpi-sub">所有子版本共用这份列表</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">接口自动化 / 页面回归</div>
          <div class="kpi-value num">{{ apiCasesCount }} <span class="denom">/ {{ uiCasesCount }}</span></div>
          <div class="kpi-sub">复用原用例的自动化脚本</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">可执行用例</div>
          <div class="kpi-value num">{{ runnableIds.size }} <span class="denom">/ {{ cases.length }}</span></div>
          <div class="kpi-sub">{{ cases.length > runnableIds.size ? (cases.length - runnableIds.size) + ' 条暂不可执行，请检查用例和脚本' : '仅执行已验证的脚本' }}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">最近一次回归通过率</div>
          <div class="kpi-value num" style="font-size: 20px">{{ latestPassRateText }}</div>
          <div class="kpi-sub">历史回归批次 {{ runs.length }} 次</div>
        </div>
      </section>
    </WorkspacePanel>

    <!-- 回归用例清单 -->
    <div class="panel">
      <div class="panel-header">
        <h2 class="panel-title">核心回归用例列表（{{ cases.length }}）</h2>
        <div class="filter-group">
          <el-button :icon="Filter" :disabled="!cases.length" @click="openDiffDialog">按代码改动选择用例</el-button>
        </div>
        <div class="page-desc">
          {{ selectedCases.length ? '已选' : '全部' }} {{ scopeCases.length }} 条，可执行 {{ runnableCount }} 条
          <span v-if="scopeCases.length > runnableCount">，将跳过 {{ scopeCases.length - runnableCount }} 条</span>
        </div>
      </div>
      <div class="panel-body" style="padding: 0">
        <el-table :data="cases" stripe row-key="id" @selection-change="(rows: BaselineCase[]) => (selectedCases = rows)">
          <el-table-column type="selection" width="44" :selectable="(row: BaselineCase) => row.baseline_readiness.runnable" />
          <el-table-column v-if="!compactTable" prop="code" label="用例编号" width="130">
            <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.code }}</span></template>
          </el-table-column>
          <el-table-column v-if="!inlineModule" label="优先级" width="76" align="center">
            <template #default="{ row }">
              <el-tag :type="row.priority === 'P0' ? 'danger' : 'warning'" size="small" effect="plain">{{ row.priority }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column v-if="!compactTable" label="回归方式" width="116" align="center">
            <template #default="{ row }">
              <span class="status-pill" :class="row.regression_kind === 'api' ? 'pill-primary' : 'pill-warning'">
                {{ row.regression_kind === 'api' ? '接口自动化' : '页面回归' }}
              </span>
            </template>
          </el-table-column>
          <el-table-column v-if="!inlineModule" label="维度 / 模块" width="128">
            <template #default="{ row }">
              <div>{{ DIMENSION_LABELS[row.dimension] || row.dimension }}</div>
              <div style="font-size: 12px; color: var(--text-muted)">{{ row.module || '-' }}</div>
            </template>
          </el-table-column>
          <el-table-column prop="title" label="用例标题" :min-width="compactTable ? 140 : 230">
            <template #default="{ row }">
              <small v-if="inlineModule" class="regression-meta">
                {{ row.priority }} · {{ DIMENSION_LABELS[row.dimension] || row.dimension }} · {{ row.module || '未归类' }}
              </small>
              <el-tooltip :content="row.title" :trigger="['hover', 'focus']" :show-after="350" placement="top">
                <div class="regression-title" tabindex="0">{{ row.title }}</div>
              </el-tooltip>
              <small v-if="!row.baseline_readiness.runnable" class="blocked-reason">{{ row.baseline_readiness.reason }}</small>
              <template v-if="compactTable">
                <small>{{ row.code }} · {{ row.regression_kind === 'api' ? '接口' : '页面' }}</small>
                <div class="filter-group">
                  <el-button link type="primary" @click="goCaseDetail(row)">{{ row.baseline_readiness.runnable ? '查看用例' : '去维护' }}</el-button>
                  <el-button link type="danger" @click="removeFromRegression(row)">移出</el-button>
                </div>
              </template>
              <details v-if="hasTrace(row.trace)">
                <summary class="trace-summary">查看关联源码、接口和数据表</summary>
                <div class="trace-tags">
                  <span
                    v-for="refItem in extractTraceTags(row.trace).codeRefs.slice(0, 2)"
                    :key="`c-${refItem}`"
                    class="trace-chip trace-chip-code mono"
                    :title="`源码: ${refItem}`"
                  >
                    源码 {{ compactRef(refItem) }}
                  </span>
                  <span
                    v-if="extractTraceTags(row.trace).codeRefs.length > 2"
                    class="trace-chip trace-chip-code mono"
                    :title="extractTraceTags(row.trace).codeRefs.join('\n')"
                  >
                    +{{ extractTraceTags(row.trace).codeRefs.length - 2 }}
                  </span>
                  <span
                    v-for="ep in extractTraceTags(row.trace).apiEndpoints.slice(0, 2)"
                    :key="`a-${ep}`"
                    class="trace-chip trace-chip-api mono"
                    :title="`接口: ${ep}`"
                  >
                    {{ ep }}
                  </span>
                  <span
                    v-if="extractTraceTags(row.trace).apiEndpoints.length > 2"
                    class="trace-chip trace-chip-api mono"
                    :title="extractTraceTags(row.trace).apiEndpoints.join('\n')"
                  >
                    +{{ extractTraceTags(row.trace).apiEndpoints.length - 2 }}
                  </span>
                  <span
                    v-for="tbl in extractTraceTags(row.trace).dbTables.slice(0, 2)"
                    :key="`d-${tbl}`"
                    class="trace-chip trace-chip-db mono"
                    :title="`库表: ${tbl}`"
                  >
                    表 {{ tbl }}
                  </span>
                  <span
                    v-if="extractTraceTags(row.trace).dbTables.length > 2"
                    class="trace-chip trace-chip-db mono"
                    :title="extractTraceTags(row.trace).dbTables.join('\n')"
                  >
                    +{{ extractTraceTags(row.trace).dbTables.length - 2 }}
                  </span>
                </div>
              </details>
            </template>
          </el-table-column>
          <el-table-column v-if="!compactTable" label="执行条件" width="165" align="center">
            <template #default="{ row }: { row: BaselineCase }">
              <span class="status-pill" :class="row.baseline_readiness.runnable ? 'pill-success' : 'pill-warning'">
                {{ readinessLabels[row.baseline_readiness.status] }}
              </span>
              <div v-if="row.baseline_readiness.runnable" class="script-version">
                脚本 v{{ row.baseline_readiness.script_version }}{{ row.baseline_readiness.status === 'product_defect' ? ' · 曾发现缺陷' : '' }}
              </div>
            </template>
          </el-table-column>
          <el-table-column label="所属子版本" width="115" align="center" show-overflow-tooltip>
            <template #default="{ row }">{{ versionNames.get(row.version_id) || row.version_id }}</template>
          </el-table-column>
          <el-table-column v-if="!compactTable" label="操作" width="140" align="right">
            <template #default="{ row }">
              <el-button link type="primary" @click="goCaseDetail(row)">{{ row.baseline_readiness.runnable ? '查看用例' : '去维护' }}</el-button>
              <el-button link type="danger" @click="removeFromRegression(row)">移出</el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </div>

    <!-- 近期回归执行批次（支持行展开查看逐用例结果、数据清理状态与 AI 根因诊断） -->
    <div class="panel">
      <div class="panel-header">
        <h2 class="panel-title">近期回归记录与失败原因分析（{{ runs.length }}）</h2>
      </div>
      <div class="panel-body" style="padding: 0">
        <el-table :data="runs" row-key="id" @expand-change="onRunExpandChange"
          empty-text="暂无回归记录。执行核心回归后，可在这里查看批次结果和失败原因。">
          <el-table-column type="expand">
            <template #default="{ row }">
              <div v-loading="loadingRunDetailId === row.id" class="expand-inner">
                <el-table
                  v-if="runDetailsCache[row.id]?.results?.length"
                  :data="runDetailsCache[row.id].results"
                  size="small"
                  border
                >
                  <el-table-column prop="test_case_code" label="用例编号" width="130">
                    <template #default="{ row: res }"><span class="mono" style="font-weight: 600">{{ res.test_case_code }}</span></template>
                  </el-table-column>
                  <el-table-column label="执行结论" width="128" align="center">
                    <template #default="{ row: res }">
                      <span class="status-pill" :class="resultStatus(res, row.kind).pill" :title="resultStatus(res, row.kind).note">
                        {{ resultStatus(res, row.kind).label }}
                      </span>
                    </template>
                  </el-table-column>
                  <el-table-column label="耗时" width="84" align="right">
                    <template #default="{ row: res }"><span class="num">{{ Number(res.duration_s || 0).toFixed(2) }}s</span></template>
                  </el-table-column>
                  <el-table-column label="数据清理状态" width="144">
                    <template #default="{ row: res }">
                      <span v-if="!res.cleanup_results?.length" style="color: var(--text-muted); font-size: 12px">无需清理</span>
                      <span
                        v-else-if="allCleanupsPassed(res.cleanup_results)"
                        class="status-pill pill-success"
                      >
                        <el-icon><CircleCheck /></el-icon>
                        全部清理 ({{ res.cleanup_results.length }})
                      </span>
                      <span v-else class="status-pill pill-danger">
                        <el-icon><CircleClose /></el-icon>
                        存在残留告警
                      </span>
                    </template>
                  </el-table-column>
                  <el-table-column label="原因分析" min-width="300">
                    <template #default="{ row: res }">
                      <div v-if="res.diagnosis_category" style="margin-bottom: 4px">
                        <span class="status-pill" :class="diagnosisLabel(res)?.pill || 'pill-primary'">
                          {{ diagnosisLabel(res)?.label || res.diagnosis_category }}
                        </span>
                      </div>
                      <MarkdownViewer v-if="res.diagnosis_reasoning" ai :content="res.diagnosis_reasoning" />
                      <div v-if="res.error_message" class="mono" style="color: var(--danger); margin-top: 2px">
                        {{ res.error_message }}
                      </div>
                      <span v-if="!res.diagnosis_reasoning && !res.error_message" style="color: var(--text-muted)">-</span>
                    </template>
                  </el-table-column>
                </el-table>
                <div v-else style="color: var(--text-muted); font-size: 12px; padding: 8px 0">
                  {{ loadingRunDetailId === row.id ? '正在加载每条用例的执行结果…' : '本次测试暂无各用例的执行结果' }}
                </div>
              </div>
            </template>
          </el-table-column>

          <el-table-column label="批次编号" :width="compactTable ? 115 : 150">
            <template #default="{ row }"><span class="mono">{{ row.id.slice(0, 12) }}</span></template>
          </el-table-column>
          <el-table-column :width="compactTable ? 86 : 100" label="状态" align="center">
            <template #default="{ row }">
              <span class="status-pill" :class="row.status === 'completed' ? 'pill-success' : 'pill-primary'">
                {{ runStates[row.status] || row.status }}
              </span>
            </template>
          </el-table-column>
          <el-table-column v-if="!compactTable" label="用例检查结果" width="218">
            <template #default="{ row }">
              <span class="num">总 {{ row.summary?.total ?? 0 }}</span>
              <span class="num" style="margin-left: 10px; color: var(--success); font-weight: 600">通过 {{ row.summary?.passed ?? 0 }}</span>
              <span class="num" style="margin-left: 10px; color: var(--danger); font-weight: 600">未通过 {{ row.summary?.failed ?? 0 }}</span>
            </template>
          </el-table-column>
          <el-table-column v-if="!compactTable" prop="triggered_by" label="触发人" width="110" />
          <el-table-column v-if="!compactTable" label="开始时间" min-width="150">
            <template #default="{ row }"><span class="num">{{ formatTime(row.started_at) }}</span></template>
          </el-table-column>
          <el-table-column label="操作" :width="compactTable ? 92 : 110" align="right">
            <template #default="{ row }">
              <el-button text type="primary" size="small" @click="activeRunId = row.id; runDrawerOpen = true">完整详情</el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </div>

    <!-- 从子版本 P0 用例加入核心回归池 -->
    <el-dialog v-model="candidateDialog" title="从子版本 P0 用例加入核心回归列表" width="var(--dialog-table)" destroy-on-close>
      <div class="callout-box callout-info" style="margin-bottom: 14px">
        仅列出已评审通过、脚本有效且已验证的 P0 用例。脚本运行时发现产品缺陷的用例也可以加入。
      </div>
      <el-table
        :data="candidates"
        empty-text="暂无符合条件的 P0 用例，请先在「测试用例」中完成评审和脚本验证"
        size="small"
        border
        max-height="420"
        @selection-change="(rows: BaselineCase[]) => (selectedCandidateIds = rows.map((r) => r.id))"
      >
        <el-table-column type="selection" width="44" />
        <el-table-column prop="code" label="用例编号" width="130">
          <template #default="{ row }"><span class="mono">{{ row.code }}</span></template>
        </el-table-column>
        <el-table-column label="回归脚本" width="176">
          <template #default="{ row }">
            v{{ row.baseline_readiness.script_version }} · {{ row.baseline_readiness.status === 'product_defect' ? '运行时发现缺陷' : '已验证' }}
          </template>
        </el-table-column>
        <el-table-column prop="title" label="用例标题" min-width="260" />
        <el-table-column label="所属子版本 / 模块" min-width="200">
          <template #default="{ row }">
            <div>{{ versionNames.get(row.version_id) || row.version_id }}</div>
            <div style="font-size: 12px; color: var(--text-muted)">{{ row.module || '-' }}</div>
          </template>
        </el-table-column>
      </el-table>
      <template #footer>
        <el-button @click="candidateDialog = false">取消</el-button>
        <el-button type="primary" :loading="addingCandidates" :disabled="!selectedCandidateIds.length" @click="addSelectedCandidates">
          加入核心回归列表（{{ selectedCandidateIds.length }}）
        </el-button>
      </template>
    </el-dialog>

    <!-- 按代码改动智能圈选回归范围弹窗 -->
    <el-dialog v-model="diffDialog" title="根据代码改动选择回归用例" width="var(--dialog-wide)" destroy-on-close>
      <el-form label-position="top">
        <div class="callout-box callout-info">
          系统会根据最近改动的文件推荐需要重测的用例。你也可以手动填写文件路径，并选择是否同时运行所有 P0 核心用例。
        </div>
        <div class="two-col" style="margin-top: 14px">
          <el-form-item label="参考源码版本（优先比较 ZIP）">
            <el-select v-model="diffForm.source_version_id" clearable placeholder="项目默认仓库">
              <el-option v-for="v in store.versions.filter(v=>!v.is_baseline)" :key="v.id" :value="v.id" :label="v.name"/>
            </el-select>
          </el-form-item>
          <el-form-item label="回归范围">
            <el-radio-group v-model="diffForm.strategy" @change="diffForm.include_p0=true">
              <el-radio-button value="quick">直接关联 + P0</el-radio-button>
              <el-radio-button value="smart">智能扩展</el-radio-button>
              <el-radio-button value="full">全量</el-radio-button>
            </el-radio-group>
          </el-form-item>
          <el-form-item label="ZIP 基准提交（选填，比较至当前工作区）">
            <el-input v-model="diffForm.base_commit" clearable placeholder="粘贴 7 至 40 位提交号，留空比较版本包" />
          </el-form-item>
          <el-form-item label="本地仓库对比基准（Git 分支或提交）">
            <el-input v-model="diffForm.base_ref" placeholder="例如 HEAD~1 或 origin/main" />
          </el-form-item>
          <el-form-item label="同时包含所有 P0 核心必跑用例">
            <el-switch v-model="diffForm.include_p0" :disabled="diffForm.strategy!=='smart'" />
          </el-form-item>
        </div>
        <el-form-item label="手动粘贴本次改动的文件路径（可选，每行一个；留空则自动读代码仓库）">
          <el-input
            v-model="diffForm.changed_files_text"
            type="textarea"
            :rows="3"
            placeholder="例如：&#10;src/controller/ApprovalController.java&#10;web/src/views/WorkNumberAssign.vue"
          />
        </el-form-item>
        <div style="margin-bottom: 12px">
          <el-button type="primary" plain :icon="Filter" :loading="diffLoading" @click="runDiffSelect">
            分析改动并推荐回归用例
          </el-button>
        </div>
      </el-form>

      <template v-if="diffResult">
        <el-collapse v-if="diffResult.impact.counts.cases !== undefined">
          <el-collapse-item :title="`影响范围 · 接口 ${diffResult.impact.counts.apis} · 规则 ${diffResult.impact.counts.rules} · 历史用例 ${diffResult.impact.counts.cases}（每类最多展示 100 条）`">
            <div>接口 {{ diffResult.impact.apis.join('、') || '未匹配' }}</div>
            <div>规则 {{ diffResult.impact.rules.join('、') || '未匹配' }}</div>
            <div v-for="item in diffResult.impact.cases" :key="item.code">{{ item.code }} · {{ item.title }}</div>
          </el-collapse-item>
        </el-collapse>
        <div v-if="diffResult.repo_notes.length" style="font-size: 12px; color: var(--text-muted); margin-bottom: 8px">
          {{ diffResult.repo_notes.join(' · ') }}
        </div>
        <div style="font-size: 13px; font-weight: 600; margin-bottom: 8px">
          推荐 {{ diffResult.items.length }} / {{ diffResult.total_regression }} 条回归用例，可执行 {{ diffRunnableCount }} 条
          <span v-if="diffResult.matched_case_ids.length > diffRunnableCount">，其余用例将跳过</span>
        </div>
        <el-table v-if="diffResult.items.length" :data="diffResult.items" size="small" border max-height="260">
          <el-table-column prop="code" label="编号" width="130">
            <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.code }}</span></template>
          </el-table-column>
          <el-table-column prop="priority" label="优先级" width="76" align="center" />
          <el-table-column prop="title" label="用例标题" min-width="200" />
          <el-table-column label="推荐原因" min-width="180">
            <template #default="{ row }"><span v-if="!runnableIds.has(row.case_id)" class="status-pill pill-warning">暂不可执行</span> {{ row.reasons.join('；') }}</template>
          </el-table-column>
        </el-table>
        <el-empty v-else description="没有找到相关用例。可开启「同时包含所有 P0 核心必跑用例」，或运行全部回归用例。" :image-size="48" />
      </template>

      <template #footer>
        <el-button @click="diffDialog = false">关闭</el-button>
        <el-button
          type="primary"
          :icon="VideoPlay"
          :loading="runningRegression"
          :disabled="!diffRunnableCount"
          @click="handleRunRegression(true)"
        >
          执行推荐的 {{ diffRunnableCount }} 条用例
        </el-button>
      </template>
    </el-dialog>

    <!-- 完整执行详情抽屉 -->
    <RunDetailDrawer
      v-model="runDrawerOpen"
      :project-id="store.activeProjectId"
      :version-id="baselineVersionId"
      :run-id="activeRunId"
    />
  </div>
</template>

<style scoped>
.blocked-reason, .script-version { display: block; margin-top: 4px; font-size: 12px; color: var(--text-muted); }
.regression-meta { display: block; color: var(--text-muted); font-size: 12px; overflow-wrap: anywhere; }
.regression-title { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.trace-summary { color: var(--text-muted); font-size: 12px; cursor: pointer; }
.summary-strip {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

@media (max-width: 1000px) {
  .summary-strip {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

.denom {
  font-size: 14px;
  font-weight: 500;
  color: var(--text-muted);
}

.expand-inner {
  padding: 10px 16px;
  background: var(--bg-subtle);
}

.trace-tags {
  margin-top: 4px;
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.trace-chip {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: 4px;
  font-size: 12px;
  line-height: 18px;
  border: 1px solid var(--border);
  max-width: 240px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.trace-chip-code {
  background: var(--bg-subtle);
  color: var(--text);
}

.trace-chip-api {
  background: var(--primary-soft);
  border-color: var(--primary-border);
  color: var(--primary);
}

.trace-chip-db {
  background: var(--success-soft);
  border-color: var(--success-border);
  color: var(--success);
}
</style>

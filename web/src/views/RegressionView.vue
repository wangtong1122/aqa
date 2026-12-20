<script setup lang="ts">
import WorkspacePanel from '@/components/WorkspacePanel.vue'
import { RotateCcw, Sparkles } from '@lucide/vue'
import { useMedia } from '@/utils/useMedia'
import { useScriptGeneration } from '@/utils/useScriptGeneration'
import { computed, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  CircleCheck,
  CircleClose,
  Cpu,
  Filter,
  Remove,
  VideoPlay,
  View,
} from '@element-plus/icons-vue'
import { runsApi, testCasesApi } from '@/api'
import { useAppStore } from '@/stores/app'
import type { DiffSelectResp, CaseListItem, TestRunDetail, TestRunSummary } from '@/types/api'
import { CASE_STATUS_MAP, DIMENSION_LABELS, SCRIPT_VERIFICATION_MAP, VERSION_STATUS_MAP, formatTime } from '@/utils/labels'
import { diagnosisLabel, resultStatus, runStates } from '@/utils/runHistory'
import RunDetailDrawer from '@/components/RunDetailDrawer.vue'
import PageTaskWorkbench from '@/components/PageTaskWorkbench.vue'

const router = useRouter()
const store = useAppStore()
const compactTable = useMedia('(max-width: 959px)')
const taskWorkbenchRef = ref<InstanceType<typeof PageTaskWorkbench> | null>(null)

// 核心回归始终属于项目基线版本，不跟顶部子版本切换器联动
const baselineVersion = computed(() => store.versions.find((v) => v.is_baseline) || null)
const baselineVersionId = computed(() => baselineVersion.value?.id || '')
const subVersions = computed(() => store.versions.filter((v) => !v.is_baseline))

const loading = ref(false)
const cases = ref<CaseListItem[]>([])
const candidates = ref<CaseListItem[]>([])
const runs = ref<TestRunSummary[]>([])
const selectedCases = ref<CaseListItem[]>([])

// 可加入核心回归的 P0 候选
const candidateDialog = ref(false)
const selectedCandidateIds = ref<string[]>([])
const addingCandidates = ref(false)

// AI 生成核心回归用例
const aiGenDialog = ref(false)
const aiGenerating = ref(false)
const aiGenForm = reactive({
  version_id: '',
  custom_prompt: '',
})

// 展开某批次时按需加载逐用例结果
const runDetailsCache = ref<Record<string, TestRunDetail>>({})
const loadingRunDetailId = ref('')
const runDrawerOpen = ref(false)
const activeRunId = ref('')

const generatingScripts = ref(false)
const scriptTargets = computed(() => selectedCases.value.length ? selectedCases.value : cases.value)
const { generatingIds, scriptBusyReason, markGenerating, refreshGeneration } = useScriptGeneration(
  () => store.activeProjectId, () => scriptTargets.value,
)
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

async function runDiffMatchedCases() {
  // 基线执行接口把空列表解释为全量执行。没有命中时必须在这里停止，避免意外跑完整个回归池。
  if (!store.activeProjectId || !baselineVersionId.value || !diffResult.value?.matched_case_ids.length) return
  if (runningRegression.value) return
  runningRegression.value = true
  try {
    const res = await runsApi.triggerBaselineRegression(store.activeProjectId, {
      case_ids: diffResult.value.matched_case_ids,
      auto_diagnose: true,
    })
    diffDialog.value = false
    ElMessage.success(`已根据代码改动选出并开始执行 ${res.case_count} 条核心回归用例`)
    await taskWorkbenchRef.value?.watchTask(res.task_id)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '按代码改动启动回归测试失败')
  } finally {
    runningRegression.value = false
  }
}

async function removeFromRegression(row: CaseListItem) {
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
  } finally {
    addingCandidates.value = false
  }
}

function openAiGenDialog() {
  const preferred = subVersions.value.find((v) => v.status === 'active') || subVersions.value[0]
  if (!preferred) {
    ElMessage.warning('请先在版本目录新建一个子版本，再生成核心回归用例')
    return
  }
  aiGenForm.version_id = preferred.id
  aiGenForm.custom_prompt = ''
  aiGenDialog.value = true
}

async function submitAiGen() {
  if (!store.activeProjectId || !aiGenForm.version_id) {
    ElMessage.warning('请选择生成目标子版本')
    return
  }
  if (aiGenerating.value) return
  aiGenerating.value = true
  try {
    const res = await testCasesApi.generateBaselineRegression(store.activeProjectId, {
      version_id: aiGenForm.version_id,
      custom_prompt: aiGenForm.custom_prompt.trim(),
    })
    aiGenDialog.value = false
    ElMessage.success(`已启动核心回归用例 AI 生成（目标子版本 ${res.version_name}）`)
    await taskWorkbenchRef.value?.watchTask(res.task_id)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '启动核心回归用例生成失败')
  } finally {
    aiGenerating.value = false
  }
}

const apiCasesCount = computed(() => cases.value.filter((c) => c.regression_kind === 'api').length)
const uiCasesCount = computed(() => cases.value.filter((c) => c.regression_kind === 'ui').length)
const scriptedCount = computed(() => cases.value.filter((c) => Boolean(c.latest_script)).length)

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

async function handleGenerateRegressionScripts() {
  if (!store.activeProjectId || !baselineVersionId.value) return
  if (generatingScripts.value || scriptBusyReason.value) return
  const project = store.activeProjectId
  const targets = scriptTargets.value
  if (!targets.length) {
    ElMessage.warning('没有可生成回归脚本的 P0 核心回归用例')
    return
  }
  generatingScripts.value = true
  try {
    const ids = targets.map(c => c.id)
    const res = await testCasesApi.generateScripts(project, baselineVersionId.value, {
      case_ids: ids,
      kind: 'regression_api',
    })
    markGenerating(project, ids)
    ElMessage.success(`已启动核心回归脚本生成任务（共 ${targets.length} 条）`)
    await taskWorkbenchRef.value?.watchTask(res.task_id)
  } catch (err) {
    void refreshGeneration()
    ElMessage.error(err instanceof Error ? err.message : '触发批量生成脚本失败')
  } finally {
    generatingScripts.value = false
  }
}

async function handleRunRegression() {
  if (!store.activeProjectId || !baselineVersionId.value) return
  if (!cases.value.length) {
    ElMessage.warning('核心回归列表为空，请先从子版本 P0 用例中手动加入')
    return
  }
  if (runningRegression.value) return
  runningRegression.value = true
  try {
    // 手动执行允许不勾选用例，此时传空数组表示执行整个核心回归池。
    const res = await runsApi.triggerBaselineRegression(store.activeProjectId, {
      case_ids: selectedCases.value.length ? selectedCases.value.map((c) => c.id) : [],
      auto_diagnose: true,
    })
    ElMessage.success(`已触发核心回归执行（共 ${res.case_count} 条用例）`)
    await taskWorkbenchRef.value?.watchTask(res.task_id)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '触发核心回归失败')
  } finally {
    runningRegression.value = false
  }
}

function goCaseDetail(caseId: string) {
  void router.push({ path: '/test-cases', query: { case: caseId } })
}

function allCleanupsPassed(items?: Array<{ ok?: boolean }>): boolean {
  return Boolean(items?.length) && items!.every((c) => c.ok !== false)
}

function scriptVerificationMeta(status?: string): { label: string; pill: string } {
  if (status && SCRIPT_VERIFICATION_MAP[status]) {
    return SCRIPT_VERIFICATION_MAP[status]
  }
  return SCRIPT_VERIFICATION_MAP.passed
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
      :icon="RotateCcw"
      refresh-label="刷新回归用例"
      @refresh="refreshGeneration(); loadData()"
    >
      <template #tasks>
        <PageTaskWorkbench
          ref="taskWorkbenchRef"
          :project-id="store.activeProjectId"
          :version-id="baselineVersionId"
          scope="regression"
          title="回归 AI 任务"
          @task-completed="refreshGeneration(); loadData()"
        />
      </template>
      <template #actions>
        <el-button :icon="Cpu" @click="openCandidateDialog">从子版本加入 P0（{{ candidates.length }}）</el-button>
        <el-button :icon="Sparkles" @click="openAiGenDialog">AI 生成回归用例</el-button>
        <el-button
          type="primary"
          :icon="VideoPlay"
          :loading="runningRegression"
          :disabled="!cases.length"
          @click="handleRunRegression"
        >
          执行核心回归
        </el-button>
      </template>

      <div class="baseline-note">
        所有子版本共用这份核心回归列表，执行记录统一保存在「全部版本」下。
      </div>

      <!-- 汇总指标条 -->
      <section class="summary-strip metric-strip workspace-body">
        <div class="kpi-card">
          <div class="kpi-label">核心回归用例数</div>
          <div class="kpi-value num">{{ cases.length }}</div>
          <div class="kpi-sub">从子版本 P0 用例手动加入</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">接口自动化 / 页面回归</div>
          <div class="kpi-value num">{{ apiCasesCount }} <span class="denom">/ {{ uiCasesCount }}</span></div>
          <div class="kpi-sub">按用例的回归方式生成脚本</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">自动化脚本覆盖</div>
          <div class="kpi-value num">{{ scriptedCount }} <span class="denom">/ {{ cases.length }}</span></div>
          <div class="kpi-sub">所有脚本均受检查点防篡改保护</div>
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
          <el-button :icon="Cpu" :loading="generatingScripts" :disabled="!cases.length || !!scriptBusyReason" @click="handleGenerateRegressionScripts">批量生成回归脚本</el-button>
        </div>
        <div class="page-desc">生成脚本与执行范围 · {{ selectedCases.length ? '已选 ' + selectedCases.length : '全部 ' + cases.length }} 条用例{{ scriptBusyReason ? ' · ' + scriptBusyReason : '' }}</div>
      </div>
      <div class="panel-body" style="padding: 0">
        <el-table :data="cases" stripe row-key="id" @selection-change="(rows: CaseListItem[]) => (selectedCases = rows)">
          <el-table-column type="selection" width="44" />
          <el-table-column v-if="!compactTable" prop="code" label="用例编号" width="130">
            <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.code }}</span></template>
          </el-table-column>
          <el-table-column v-if="!compactTable" label="优先级" width="76" align="center">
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
          <el-table-column v-if="!compactTable" label="维度 / 模块" width="128">
            <template #default="{ row }">
              <div>{{ DIMENSION_LABELS[row.dimension] || row.dimension }}</div>
              <div style="font-size: 12px; color: var(--text-muted)">{{ row.module || '-' }}</div>
            </template>
          </el-table-column>
          <el-table-column prop="title" label="用例标题" :min-width="compactTable ? 140 : 230">
            <template #default="{ row }">
              <div>{{ row.title }}</div>
              <template v-if="compactTable">
                <small>{{ row.code }} · {{ row.priority }} · {{ row.regression_kind === 'api' ? '接口' : '页面' }}</small>
                <div class="filter-group">
                  <el-button link type="primary" @click="goCaseDetail(row.id)">查看脚本</el-button>
                  <el-button link type="danger" @click="removeFromRegression(row)">移出</el-button>
                </div>
              </template>
              <div v-if="hasTrace(row.trace)" class="trace-tags">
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
            </template>
          </el-table-column>
          <el-table-column v-if="!compactTable" label="脚本状态" width="155" align="center">
            <template #default="{ row }">
              <span v-if="generatingIds.has(row.id)" class="status-pill pill-primary">脚本生成中</span>
              <div v-else-if="row.latest_script" style="display: inline-flex; gap: 6px; flex-wrap: wrap; justify-content: center; align-items: center">
                <span class="status-pill pill-muted mono">v{{ row.latest_script.version }}</span>
                <el-tooltip
                  :disabled="!row.latest_script.verification_note"
                  :content="row.latest_script.verification_note || ''"
                  placement="top"
                >
                  <span
                    class="status-pill"
                    :class="scriptVerificationMeta(row.latest_script.verification_status).pill"
                    :title="row.latest_script.verification_note || scriptVerificationMeta(row.latest_script.verification_status).label"
                  >
                    {{ scriptVerificationMeta(row.latest_script.verification_status).label }}
                  </span>
                </el-tooltip>
              </div>
              <span v-else class="status-pill pill-muted">待生成</span>
            </template>
          </el-table-column>
          <el-table-column label="用例状态" width="108" align="center">
            <template #default="{ row }">
              <span class="status-pill" :class="CASE_STATUS_MAP[row.status]?.pill || 'pill-muted'">
                {{ CASE_STATUS_MAP[row.status]?.label || row.status }}
              </span>
            </template>
          </el-table-column>
          <el-table-column v-if="!compactTable" label="操作" width="160" align="right">
            <template #default="{ row }">
              <el-button text type="primary" size="small" :icon="View" @click="goCaseDetail(row.id)">查看脚本</el-button>
              <el-button text type="danger" size="small" :icon="Remove" @click="removeFromRegression(row)">移出</el-button>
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
        <el-table :data="runs" row-key="id" @expand-change="onRunExpandChange">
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
                      <div v-if="res.diagnosis_reasoning" style="font-size: 12px; color: var(--text-strong)">
                        {{ res.diagnosis_reasoning }}
                      </div>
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
        这里列出所有子版本中已评审通过、但尚未加入核心回归列表的 P0 用例。勾选后点击「加入核心回归列表」。
      </div>
      <el-table
        :data="candidates"
        size="small"
        border
        max-height="420"
        @selection-change="(rows: CaseListItem[]) => (selectedCandidateIds = rows.map((r) => r.id))"
      >
        <el-table-column type="selection" width="44" />
        <el-table-column prop="code" label="用例编号" width="130">
          <template #default="{ row }"><span class="mono">{{ row.code }}</span></template>
        </el-table-column>
        <el-table-column prop="priority" label="优先级" width="72" align="center" />
        <el-table-column prop="title" label="用例标题" min-width="260" />
        <el-table-column label="所属子版本 / 模块" min-width="200">
          <template #default="{ row }">
            <div>{{ store.versions.find((v) => v.id === row.version_id)?.name || row.version_id }}</div>
            <div style="font-size: 12px; color: var(--text-muted)">{{ row.module || '-' }}</div>
          </template>
        </el-table-column>
      </el-table>
      <el-empty v-if="!candidates.length" description="暂无待加入的 P0 候选用例（需先在子版本评审通过 P0 用例）" :image-size="48" />
      <template #footer>
        <el-button @click="candidateDialog = false">取消</el-button>
        <el-button type="primary" :loading="addingCandidates" :disabled="!selectedCandidateIds.length" @click="addSelectedCandidates">
          加入核心回归列表（{{ selectedCandidateIds.length }}）
        </el-button>
      </template>
    </el-dialog>

    <!-- AI 生成核心回归用例 -->
    <el-dialog v-model="aiGenDialog" title="AI 生成核心回归用例" width="var(--dialog-form)" destroy-on-close>
      <el-form label-position="top">
        <div class="callout-box callout-info" style="margin-bottom: 14px">
          AI 会把生成的 P0 用例保存到所选子版本。评审通过后，点击「从子版本 P0 加入」，把需要反复测试的用例加入核心回归列表。
        </div>
        <el-form-item label="生成目标子版本" required>
          <el-select v-model="aiGenForm.version_id" placeholder="选择子版本" style="width: 100%">
            <el-option
              v-for="v in subVersions"
              :key="v.id"
              :label="`${v.name}（${VERSION_STATUS_MAP[v.status]?.label || v.status}）`"
              :value="v.id"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="补充生成目标（可选）">
          <el-input
            v-model="aiGenForm.custom_prompt"
            type="textarea"
            :rows="4"
            placeholder="例如：检查支付通知、审批状态变化、跨部门访问权限和收支金额是否一致。用例数量不限。"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="aiGenDialog = false">取消</el-button>
        <el-button type="primary" :loading="aiGenerating" @click="submitAiGen">开始生成</el-button>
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
          推荐执行 {{ diffResult.items.length }} / {{ diffResult.total_regression }} 条回归用例
        </div>
        <el-table v-if="diffResult.items.length" :data="diffResult.items" size="small" border max-height="260">
          <el-table-column prop="code" label="编号" width="130">
            <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.code }}</span></template>
          </el-table-column>
          <el-table-column prop="priority" label="优先级" width="76" align="center" />
          <el-table-column prop="title" label="用例标题" min-width="200" />
          <el-table-column label="推荐原因" min-width="180">
            <template #default="{ row }">{{ row.reasons.join('；') }}</template>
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
          :disabled="!diffResult?.matched_case_ids.length"
          @click="runDiffMatchedCases"
        >
          立即执行推荐的 {{ diffResult?.matched_case_ids.length || 0 }} 条用例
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
.baseline-note { padding: 12px var(--gutter) 0; color: var(--text-muted); font-size: 13px; overflow-wrap: anywhere; }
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

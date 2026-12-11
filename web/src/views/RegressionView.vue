<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  CircleCheck,
  CircleClose,
  CopyDocument,
  Cpu,
  Filter,
  Refresh,
  Remove,
  VideoPlay,
  View,
} from '@element-plus/icons-vue'
import { runsApi, testCasesApi } from '@/api'
import { useAppStore } from '@/stores/app'
import type { DiffSelectResp, TestCaseItem, TestRunDetail, TestRunSummary } from '@/types/api'
import { CASE_STATUS_MAP, DIAGNOSIS_LABELS, DIMENSION_LABELS, SCRIPT_VERIFICATION_MAP, formatTime } from '@/utils/labels'
import RunDetailDrawer from '@/components/RunDetailDrawer.vue'
import PageTaskWorkbench from '@/components/PageTaskWorkbench.vue'

const router = useRouter()
const store = useAppStore()
const taskWorkbenchRef = ref<InstanceType<typeof PageTaskWorkbench> | null>(null)

const loading = ref(false)
const cases = ref<TestCaseItem[]>([])
const runs = ref<TestRunSummary[]>([])
const selectedCases = ref<TestCaseItem[]>([])

// 展开某批次时按需加载逐用例结果
const runDetailsCache = ref<Record<string, TestRunDetail>>({})
const loadingRunDetailId = ref('')
const runDrawerOpen = ref(false)
const activeRunId = ref('')

// 继承弹窗
const inheritDialog = ref(false)
const fromVersionId = ref('')
const inheriting = ref(false)

const generatingScripts = ref(false)
const runningRegression = ref(false)

// 按代码改动智能圈选回归范围弹窗
const diffDialog = ref(false)
const diffLoading = ref(false)
const diffForm = reactive({
  base_ref: 'HEAD~1',
  changed_files_text: '',
  include_p0: true,
})
const diffResult = ref<DiffSelectResp | null>(null)

function openDiffDialog() {
  diffResult.value = null
  diffDialog.value = true
}

async function runDiffSelect() {
  if (!store.activeProjectId || !store.activeVersionId) return
  diffLoading.value = true
  try {
    const manualFiles = diffForm.changed_files_text
      .split('\n')
      .map((s) => s.trim())
      .filter(Boolean)
    diffResult.value = await testCasesApi.selectRegressionByDiff(store.activeProjectId, store.activeVersionId, {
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
  if (!store.activeProjectId || !store.activeVersionId || !diffResult.value?.matched_case_ids.length) return
  runningRegression.value = true
  try {
    const res = await runsApi.trigger(store.activeProjectId, store.activeVersionId, {
      kind: 'regression',
      case_ids: diffResult.value.matched_case_ids,
      auto_diagnose: true,
    })
    diffDialog.value = false
    ElMessage.success(`已按代码改动圈选并开始执行 ${res.case_count} 条回归用例`)
    await taskWorkbenchRef.value?.watchTask(res.task_id)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '启动增量回归失败')
  } finally {
    runningRegression.value = false
  }
}

async function removeFromRegression(row: TestCaseItem) {
  if (!store.activeProjectId || !store.activeVersionId) return
  try {
    await ElMessageBox.confirm(`确认将「${row.code} ${row.title}」移出本版本回归列表？用例本身不会被删除。`, '移出回归列表', {
      type: 'warning',
    })
    await testCasesApi.toggleRegression(store.activeProjectId, store.activeVersionId, row.id, { in_regression: false })
    await loadData()
    ElMessage.success(`已将 ${row.code} 移出回归列表`)
  } catch (err) {
    if (err !== 'cancel') ElMessage.error(err instanceof Error ? err.message : '操作失败')
  }
}

const otherVersions = computed(() => store.versions.filter((v) => v.id !== store.activeVersionId))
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

async function loadData() {
  if (!store.activeProjectId || !store.activeVersionId) {
    cases.value = []
    runs.value = []
    return
  }
  loading.value = true
  try {
    const [regCases, regRuns] = await Promise.all([
      testCasesApi.list(store.activeProjectId, store.activeVersionId, { in_regression: true }),
      runsApi.list(store.activeProjectId, store.activeVersionId, 'regression'),
    ])
    cases.value = regCases
    runs.value = regRuns
    runDetailsCache.value = {}
    // 默认预加载最新一条回归批次明细，便于直接展开查看
    if (regRuns.length) {
      void ensureRunDetail(regRuns[0].id)
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '加载回归测试用例失败')
  } finally {
    loading.value = false
  }
}

watch(
  () => [store.activeProjectId, store.activeVersionId, store.lastCompletedSeq],
  () => {
    void loadData()
  },
  { immediate: true }
)

async function ensureRunDetail(runId: string) {
  if (!store.activeProjectId || !store.activeVersionId) return
  if (runDetailsCache.value[runId]) return
  loadingRunDetailId.value = runId
  try {
    const detail = await runsApi.detail(store.activeProjectId, store.activeVersionId, runId)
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

function openInheritDialog() {
  fromVersionId.value = otherVersions.value[0]?.id || ''
  inheritDialog.value = true
}

async function submitInherit() {
  if (!store.activeProjectId || !store.activeVersionId || !fromVersionId.value) {
    ElMessage.warning('请选择来源版本')
    return
  }
  inheriting.value = true
  try {
    const res = await testCasesApi.inheritRegression(store.activeProjectId, store.activeVersionId, fromVersionId.value)
    inheritDialog.value = false
    await loadData()
    if (res.count > 0) {
      ElMessage.success(`已从所选版本继承 ${res.count} 条 P0/P1 回归用例及对应脚本`)
    } else {
      ElMessage.info('来源版本没有可新增继承的回归用例（或已存在于当前版本）')
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '继承回归用例失败')
  } finally {
    inheriting.value = false
  }
}

async function handleGenerateApiScripts() {
  if (!store.activeProjectId || !store.activeVersionId) return
  const targets = selectedCases.value.length
    ? selectedCases.value
    : cases.value.filter((c) => c.regression_kind === 'api')
  if (!targets.length) {
    ElMessage.warning('没有可生成接口自动化脚本的 P0/P1 回归用例')
    return
  }
  generatingScripts.value = true
  try {
    const res = await testCasesApi.generateScripts(store.activeProjectId, store.activeVersionId, {
      case_ids: targets.map((c) => c.id),
      kind: 'regression_api',
    })
    ElMessage.success(`已启动自动化脚本生成任务（共 ${targets.length} 条）`)
    await taskWorkbenchRef.value?.watchTask(res.task_id)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '触发批量生成脚本失败')
  } finally {
    generatingScripts.value = false
  }
}

async function handleRunRegression() {
  if (!store.activeProjectId || !store.activeVersionId) return
  if (!cases.value.length) {
    ElMessage.warning('当前版本回归池为空，请先审批 P0/P1 用例或从上一版本继承')
    return
  }
  runningRegression.value = true
  try {
    const res = await runsApi.trigger(store.activeProjectId, store.activeVersionId, {
      kind: 'regression',
      case_ids: selectedCases.value.length ? selectedCases.value.map((c) => c.id) : [],
      auto_diagnose: true,
    })
    ElMessage.success(`已触发版本全量回归执行（共 ${res.case_count} 条用例）`)
    await taskWorkbenchRef.value?.watchTask(res.task_id)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '触发版本回归失败')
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
    <div class="page-head">
      <div>
        <h1 class="page-title">核心回归测试（P0 / P1）</h1>
        <p class="page-desc">
          自动汇总本版本评审通过的 P0/P1 核心用例，支持沿用上个版本用例、按代码改动圈选范围、批量生成接口脚本并一键回归。
        </p>
      </div>
      <div class="page-actions">
        <el-button :icon="Refresh" @click="loadData">刷新</el-button>
        <el-button :icon="CopyDocument" :disabled="!otherVersions.length" @click="openInheritDialog">
          沿用上版本回归用例
        </el-button>
        <el-button :icon="Filter" :disabled="!cases.length" @click="openDiffDialog">
          按代码改动圈选
        </el-button>
        <el-button
          type="primary"
          plain
          :icon="Cpu"
          :loading="generatingScripts"
          :disabled="!cases.length"
          @click="handleGenerateApiScripts"
        >
          批量生成接口脚本
        </el-button>
        <el-button
          type="primary"
          :icon="VideoPlay"
          :loading="runningRegression"
          :disabled="!cases.length"
          @click="handleRunRegression"
        >
          一键执行版本回归
        </el-button>
      </div>
    </div>

    <PageTaskWorkbench
      ref="taskWorkbenchRef"
      :project-id="store.activeProjectId"
      :version-id="store.activeVersionId"
      scope="regression"
      title="核心回归 AI 任务与智能体运行工作台"
      @task-completed="loadData"
      @task-progress="loadData"
    />

    <!-- 汇总指标条 -->
    <section class="summary-strip">
      <div class="kpi-card">
        <div class="kpi-label">版本回归用例数</div>
        <div class="kpi-value num">{{ cases.length }}</div>
        <div class="kpi-sub">P0 / P1 通过后自动加入</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">接口自动化 / 页面回归</div>
        <div class="kpi-value num">{{ apiCasesCount }} <span class="denom">/ {{ uiCasesCount }}</span></div>
        <div class="kpi-sub">接口回归优先执行，速度更快</div>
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

    <!-- 回归用例清单 -->
    <div class="panel">
      <div class="panel-header">
        <h2 class="panel-title">本版本回归用例列表（{{ cases.length }}）</h2>
        <span style="font-size: 12px; color: var(--text-muted)">
          勾选部分用例可定向生成脚本或执行，不勾选则默认针对全部回归池
        </span>
      </div>
      <div class="panel-body" style="padding: 0">
        <el-table :data="cases" stripe row-key="id" @selection-change="(rows: TestCaseItem[]) => (selectedCases = rows)">
          <el-table-column type="selection" width="44" />
          <el-table-column prop="code" label="用例编号" width="144">
            <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.code }}</span></template>
          </el-table-column>
          <el-table-column label="优先级" width="76" align="center">
            <template #default="{ row }">
              <el-tag :type="row.priority === 'P0' ? 'danger' : 'warning'" size="small" effect="plain">{{ row.priority }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="回归方式" width="136" align="center">
            <template #default="{ row }">
              <span class="status-pill" :class="row.regression_kind === 'api' ? 'pill-primary' : 'pill-warning'">
                {{ row.regression_kind === 'api' ? '接口自动化' : '页面回归' }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="维度 / 模块" width="160">
            <template #default="{ row }">
              <div>{{ DIMENSION_LABELS[row.dimension] || row.dimension }}</div>
              <div style="font-size: 12px; color: var(--text-muted)">{{ row.module || '-' }}</div>
            </template>
          </el-table-column>
          <el-table-column prop="title" label="用例标题" min-width="260">
            <template #default="{ row }">
              <div>{{ row.title }}</div>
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
          <el-table-column label="脚本状态" width="210" align="center">
            <template #default="{ row }">
              <div v-if="row.latest_script" style="display: inline-flex; gap: 6px; flex-wrap: wrap; justify-content: center; align-items: center">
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
          <el-table-column label="用例状态" width="120" align="center">
            <template #default="{ row }">
              <span class="status-pill" :class="CASE_STATUS_MAP[row.status]?.pill || 'pill-muted'">
                {{ CASE_STATUS_MAP[row.status]?.label || row.status }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="160" align="right">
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
        <el-table :data="runs" stripe row-key="id" @expand-change="onRunExpandChange">
          <el-table-column type="expand">
            <template #default="{ row }">
              <div v-loading="loadingRunDetailId === row.id" class="expand-inner">
                <el-table
                  v-if="runDetailsCache[row.id]?.results?.length"
                  :data="runDetailsCache[row.id].results"
                  size="small"
                  border
                >
                  <el-table-column prop="test_case_code" label="用例编号" width="144">
                    <template #default="{ row: res }"><span class="mono" style="font-weight: 600">{{ res.test_case_code }}</span></template>
                  </el-table-column>
                  <el-table-column label="执行结果" width="90" align="center">
                    <template #default="{ row: res }">
                      <span class="status-pill" :class="res.outcome === 'passed' ? 'pill-success' : 'pill-danger'">
                        {{ res.outcome === 'passed' ? '通过' : '失败' }}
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
                  <el-table-column label="AI 失败原因分析" min-width="300">
                    <template #default="{ row: res }">
                      <div v-if="res.diagnosis_category" style="margin-bottom: 4px">
                        <span class="status-pill" :class="DIAGNOSIS_LABELS[res.diagnosis_category]?.pill || 'pill-primary'">
                          {{ DIAGNOSIS_LABELS[res.diagnosis_category]?.label || res.diagnosis_category }}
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
                  {{ loadingRunDetailId === row.id ? '正在加载逐用例执行明细…' : '该批次暂无逐用例明细数据' }}
                </div>
              </div>
            </template>
          </el-table-column>

          <el-table-column label="批次编号" width="150">
            <template #default="{ row }"><span class="mono">{{ row.id.slice(0, 12) }}</span></template>
          </el-table-column>
          <el-table-column label="状态" width="100" align="center">
            <template #default="{ row }">
              <span class="status-pill" :class="row.status === 'completed' ? 'pill-success' : 'pill-primary'">
                {{ row.status === 'completed' ? '已完成' : row.status }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="总计 / 通过 / 失败" width="180">
            <template #default="{ row }">
              <span class="num">总 {{ row.summary?.total ?? 0 }}</span>
              <span class="num" style="margin-left: 10px; color: var(--success); font-weight: 600">过 {{ row.summary?.passed ?? 0 }}</span>
              <span class="num" style="margin-left: 10px; color: var(--danger); font-weight: 600">败 {{ row.summary?.failed ?? 0 }}</span>
            </template>
          </el-table-column>
          <el-table-column prop="triggered_by" label="触发人" width="110" />
          <el-table-column label="开始时间" min-width="150">
            <template #default="{ row }"><span class="num">{{ formatTime(row.started_at) }}</span></template>
          </el-table-column>
          <el-table-column label="操作" width="110" align="right">
            <template #default="{ row }">
              <el-button text type="primary" size="small" @click="activeRunId = row.id; runDrawerOpen = true">完整详情</el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </div>

    <!-- 从上一版本沿用弹窗 -->
    <el-dialog v-model="inheritDialog" title="沿用上个版本的 P0/P1 回归用例" width="460px" destroy-on-close>
      <el-form label-position="top">
        <div class="callout-box callout-info" style="margin-bottom: 14px">
          将复制所选版本的所有回归用例及最新自动化脚本到当前版本（{{ store.activeVersion?.name }}），已存在同编号用例将自动跳过。
        </div>
        <el-form-item label="选择来源版本" required>
          <el-select v-model="fromVersionId" style="width: 100%">
            <el-option v-for="v in otherVersions" :key="v.id" :label="`${v.name} — ${v.description || ''}`" :value="v.id" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="inheritDialog = false">取消</el-button>
        <el-button type="primary" :loading="inheriting" @click="submitInherit">确认沿用</el-button>
      </template>
    </el-dialog>

    <!-- 按代码改动智能圈选回归范围弹窗 -->
    <el-dialog v-model="diffDialog" title="按本次代码改动智能圈选回归范围" width="680px" destroy-on-close>
      <el-form label-position="top">
        <div class="callout-box callout-info" style="margin-bottom: 12px">
          提测时不必每次全量回归：系统会自动检查关联代码仓库的近期改动（或手动粘贴改动的文件路径），精准圈出受影响的回归用例 + P0 核心必跑用例。
        </div>
        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 12px">
          <el-form-item label="对比基准（Git 分支或提交，自动读取本地仓库时生效）">
            <el-input v-model="diffForm.base_ref" placeholder="例如 HEAD~1 或 origin/main" />
          </el-form-item>
          <el-form-item label="同时包含所有 P0 核心必跑用例">
            <el-switch v-model="diffForm.include_p0" />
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
        <el-empty v-else description="未匹配到受影响用例，可勾选「包含所有 P0 核心必跑」或直接全量回归" :image-size="48" />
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
      :version-id="store.activeVersionId"
      :run-id="activeRunId"
    />
  </div>
</template>

<style scoped>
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
  background: #fafbfd;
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

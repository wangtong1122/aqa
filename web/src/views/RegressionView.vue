<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import {
  CircleCheck,
  CircleClose,
  CopyDocument,
  Cpu,
  Refresh,
  VideoPlay,
  View,
} from '@element-plus/icons-vue'
import { runsApi, testCasesApi } from '@/api'
import { useAppStore } from '@/stores/app'
import type { TestCaseItem, TestRunDetail, TestRunSummary } from '@/types/api'
import { CASE_STATUS_MAP, DIAGNOSIS_LABELS, DIMENSION_LABELS, formatTime } from '@/utils/labels'
import RunDetailDrawer from '@/components/RunDetailDrawer.vue'

const router = useRouter()
const store = useAppStore()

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
    ElMessage.success(`已启动 W2 接口自动化脚本生成任务（${targets.length} 条）`)
    await store.openTaskStream(res.task_id, () => {
      void loadData()
    })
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
    await store.openTaskStream(res.task_id, () => {
      void loadData()
    })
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
</script>

<template>
  <div v-loading="loading" class="page-wrap">
    <div class="page-head">
      <div>
        <h1 class="page-title">回归测试用例池（P0 / P1）</h1>
        <p class="page-desc">
          自动汇集本版本评审锁定的 P0/P1 核心用例，支持跨版本基线继承、W2 批量生成接口自动化脚本与一键全量回归。
        </p>
      </div>
      <div class="page-actions">
        <el-button :icon="Refresh" @click="loadData">刷新</el-button>
        <el-button :icon="CopyDocument" :disabled="!otherVersions.length" @click="openInheritDialog">
          从上一版本继承回归用例
        </el-button>
        <el-button
          type="primary"
          plain
          :icon="Cpu"
          :loading="generatingScripts"
          :disabled="!cases.length"
          @click="handleGenerateApiScripts"
        >
          批量生成接口自动化脚本（W2）
        </el-button>
        <el-button
          type="primary"
          :icon="VideoPlay"
          :loading="runningRegression"
          :disabled="!cases.length"
          @click="handleRunRegression"
        >
          一键执行版本回归（W3）
        </el-button>
      </div>
    </div>

    <!-- 汇总指标条 -->
    <section class="summary-strip">
      <div class="kpi-card">
        <div class="kpi-label">版本回归用例总数</div>
        <div class="kpi-value num">{{ cases.length }}</div>
        <div class="kpi-sub">P0 / P1 自动入池</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">接口自动化 / UI 回归</div>
        <div class="kpi-value num">{{ apiCasesCount }} <span class="denom">/ {{ uiCasesCount }}</span></div>
        <div class="kpi-sub">API 接口回归优先执行</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">脚本就绪度</div>
        <div class="kpi-value num">{{ scriptedCount }} <span class="denom">/ {{ cases.length }}</span></div>
        <div class="kpi-sub">所有脚本均受 AST 断言守卫保护</div>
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
          <el-table-column label="回归形态" width="136" align="center">
            <template #default="{ row }">
              <span class="status-pill" :class="row.regression_kind === 'api' ? 'pill-primary' : 'pill-warning'">
                {{ row.regression_kind === 'api' ? '接口自动化 (API)' : 'UI 回归' }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="维度 / 模块" width="160">
            <template #default="{ row }">
              <div>{{ DIMENSION_LABELS[row.dimension] || row.dimension }}</div>
              <div style="font-size: 12px; color: var(--text-muted)">{{ row.module || '-' }}</div>
            </template>
          </el-table-column>
          <el-table-column prop="title" label="用例标题" min-width="260" />
          <el-table-column label="脚本状态" width="120" align="center">
            <template #default="{ row }">
              <span v-if="row.latest_script" class="status-pill pill-success mono">
                v{{ row.latest_script.version }} 已就绪
              </span>
              <span v-else class="status-pill pill-muted">待生成</span>
            </template>
          </el-table-column>
          <el-table-column label="锁定状态" width="120" align="center">
            <template #default="{ row }">
              <span class="status-pill" :class="CASE_STATUS_MAP[row.status]?.pill || 'pill-muted'">
                {{ CASE_STATUS_MAP[row.status]?.label || row.status }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="96" align="right">
            <template #default="{ row }">
              <el-button text type="primary" size="small" :icon="View" @click="goCaseDetail(row.id)">查看脚本</el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </div>

    <!-- 近期回归执行批次（支持行展开查看逐用例结果、数据清理状态与 AI 根因诊断） -->
    <div class="panel">
      <div class="panel-header">
        <h2 class="panel-title">近期回归执行批次与逐用例诊断（{{ runs.length }}）</h2>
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
                  <el-table-column label="AI 根因诊断 / 错误说明" min-width="300">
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

    <!-- 从上一版本继承弹窗 -->
    <el-dialog v-model="inheritDialog" title="从历史版本继承 P0/P1 回归基线" width="460px" destroy-on-close>
      <el-form label-position="top">
        <div class="callout-box callout-info" style="margin-bottom: 14px">
          将复制所选版本的所有回归池用例及最新版本的接口自动化脚本到当前版本（{{ store.activeVersion?.name }}），已存在同编号用例将自动跳过。
        </div>
        <el-form-item label="选择来源版本" required>
          <el-select v-model="fromVersionId" style="width: 100%">
            <el-option v-for="v in otherVersions" :key="v.id" :label="`${v.name} — ${v.description || ''}`" :value="v.id" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="inheritDialog = false">取消</el-button>
        <el-button type="primary" :loading="inheriting" @click="submitInherit">确认继承</el-button>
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
</style>

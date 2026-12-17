<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  Check,
  Close,
  Collection,
  Download,
  Link,
  Plus,
  Refresh,
  Search,
  VideoPlay,
  View,
} from '@element-plus/icons-vue'
import { artifactsApi, defectsApi, requirementsApi, testCasesApi } from '@/api'
import type { ExportColumnOption } from '@/api'
import { useAppStore } from '@/stores/app'
import type {
  DefectArtifactItem,
  DefectEvidenceSummary,
  DefectItem,
  DefectObservationItem,
  DefectSeverity,
  DefectStatus,
  DefectVerificationItem,
  RequirementItem,
  TestCaseItem,
  TraceInfoResp,
} from '@/types/api'
import {
  DEFECT_SOURCE_LABELS,
  DEFECT_STATUS_MAP,
  OBSERVATION_OUTCOME_MAP,
  SEVERITY_MAP,
  VERIFICATION_STATUS_MAP,
  formatBytes,
  formatTime,
} from '@/utils/labels'

const route = useRoute()
const router = useRouter()
const store = useAppStore()

const loading = ref(false)
const defects = ref<DefectItem[]>([])
const defectTypes = ref<string[]>([
  '参数校验未生效',
  '接口直抛500',
  '越权放行',
  '数据不一致',
  '状态流转异常',
  '页面布局调整',
  '操作交互优化',
  '性能超时',
  '其他',
])
const requirements = ref<RequirementItem[]>([])
const cases = ref<TestCaseItem[]>([])
const selectedDefects = ref<DefectItem[]>([])

// ---- 自定义批量导出（xlsx）
const exportDialog = ref(false)
const exporting = ref(false)
const loadingExportOptions = ref(false)
const exportOptions = ref<ExportColumnOption[]>([])
const exportDefaultColumns = ref<string[]>([])
const exportColumns = ref<string[]>([])
const exportScope = ref<'selected' | 'filtered' | 'all'>('filtered')
const exportFilename = ref('')

const exportTargetRows = computed<DefectItem[]>(() => {
  if (exportScope.value === 'selected') return selectedDefects.value
  if (exportScope.value === 'filtered') return filteredDefects.value
  return defects.value
})

async function openExportDialog() {
  if (!defects.value.length) {
    ElMessage.warning('当前版本没有可导出的缺陷')
    return
  }
  exportScope.value = selectedDefects.value.length ? 'selected' : 'filtered'
  exportFilename.value = `${store.activeVersion?.name || '缺陷'}-BUG列表`
  exportDialog.value = true
  if (!exportOptions.value.length) {
    loadingExportOptions.value = true
    try {
      const res = await defectsApi.exportOptions(store.activeProjectId, store.activeVersionId)
      exportOptions.value = res.columns || []
      exportDefaultColumns.value = res.default_columns?.length
        ? res.default_columns
        : (res.columns || []).filter((c) => c.default).map((c) => c.key)
    } catch (err) {
      ElMessage.error(err instanceof Error ? err.message : '加载导出字段失败')
    } finally {
      loadingExportOptions.value = false
    }
  }
  exportColumns.value = [...exportDefaultColumns.value]
}

function resetExportColumns() {
  exportColumns.value = [...exportDefaultColumns.value]
}

async function submitExport() {
  if (!store.activeProjectId || !store.activeVersionId) return
  const rows = exportTargetRows.value
  if (!rows.length) {
    ElMessage.warning('所选导出范围没有缺陷记录')
    return
  }
  exporting.value = true
  try {
    const rawName = exportFilename.value.trim() || `${store.activeVersion?.name || '缺陷'}-BUG列表`
    const filename = rawName.toLowerCase().endsWith('.xlsx') ? rawName : `${rawName}.xlsx`
    await defectsApi.exportXlsx(
      store.activeProjectId,
      store.activeVersionId,
      {
        defect_ids: rows.map((r) => r.id),
        columns: exportColumns.value,
        filename,
      },
      filename
    )
    exportDialog.value = false
    ElMessage.success(`已导出 ${rows.length} 条缺陷（xlsx）`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '导出缺陷 xlsx 失败')
  } finally {
    exporting.value = false
  }
}

// 筛选条件（status 在客户端实时过滤，确保状态统计胶囊数量始终准确）
const filterSeverity = ref('')
const filterType = ref('')
const filterStatus = ref('')
const filterKeyword = ref('')

const hasActiveFilters = computed(() =>
  Boolean(filterSeverity.value || filterType.value || filterStatus.value || filterKeyword.value.trim())
)

function resetFilters() {
  filterSeverity.value = ''
  filterType.value = ''
  filterStatus.value = ''
  filterKeyword.value = ''
}

const filteredDefects = computed(() => {
  const kw = filterKeyword.value.trim().toLowerCase()
  return defects.value.filter((d) => {
    if (filterStatus.value && d.status !== filterStatus.value) return false
    if (!kw) return true
    return (
      d.code.toLowerCase().includes(kw) ||
      d.title.toLowerCase().includes(kw) ||
      d.test_case_code.toLowerCase().includes(kw) ||
      d.root_cause.toLowerCase().includes(kw)
    )
  })
})

const statusCounts = computed(() => {
  const counts = { pending_confirm: 0, open: 0, closed: 0, rejected_fp: 0 }
  for (const d of defects.value) {
    if (d.status in counts) counts[d.status as keyof typeof counts] += 1
  }
  return counts
})

async function loadDefects() {
  if (!store.activeProjectId || !store.activeVersionId) {
    defects.value = []
    return
  }
  loading.value = true
  try {
    const res = await defectsApi.list(store.activeProjectId, store.activeVersionId, {
      severity: filterSeverity.value || undefined,
      defect_type: filterType.value || undefined,
    })
    defects.value = res.items || []
    if (res.defect_types?.length) {
      defectTypes.value = res.defect_types
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '加载缺陷列表失败')
  } finally {
    loading.value = false
  }
}

async function loadMeta() {
  if (!store.activeProjectId || !store.activeVersionId) return
  try {
    const [reqs, tcs] = await Promise.all([
      requirementsApi.list(store.activeProjectId, store.activeVersionId),
      testCasesApi.list(store.activeProjectId, store.activeVersionId),
    ])
    requirements.value = reqs
    cases.value = tcs
  } catch {
    // 忽略
  }
}

watch(
  () => route.query.status,
  (st) => {
    if (typeof st === 'string') {
      filterStatus.value = st
    }
  },
  { immediate: true }
)

watch(
  () => [store.activeProjectId, store.activeVersionId, store.lastCompletedSeq],
  () => {
    void loadDefects()
    void loadMeta()
  },
  { immediate: true }
)

watch([filterSeverity, filterType], () => {
  void loadDefects()
})

// ---- 快捷状态流转与沉淀到进化模式库
const patchingId = ref('')

async function transitionDefect(
  row: DefectItem,
  status: DefectStatus,
  recordPattern = false,
  reviewNote = '',
  closeReason = ''
) {
  if (!store.activeProjectId || !store.activeVersionId) return
  let effectiveCloseReason = (closeReason || reviewNote || '').trim()
  if (status === 'closed' && row.verification_status !== 'verified' && !effectiveCloseReason) {
    try {
      const promptRes = await ElMessageBox.prompt(
        '该缺陷尚未通过修复复测，手动例外关闭必须填写关闭原因：',
        '例外关闭确认',
        {
          confirmButtonText: '确认关闭',
          cancelButtonText: '取消',
          inputPlaceholder: '例如：产品确认延期处理 / 已由外部补丁修复',
          inputValidator: (v) => (v && v.trim().length > 0 ? true : '关闭原因不能为空'),
        }
      )
      effectiveCloseReason = String(promptRes.value || '').trim()
    } catch {
      return
    }
  }
  patchingId.value = row.id
  try {
    const updated = await defectsApi.patch(store.activeProjectId, store.activeVersionId, row.id, {
      status,
      review_note: reviewNote || effectiveCloseReason,
      close_reason: status === 'closed' ? effectiveCloseReason : '',
      record_pattern: recordPattern,
    })
    if (activeDefect.value?.id === row.id) {
      activeDefect.value = updated
    }
    await loadDefects()
    if (recordPattern) {
      ElMessage.success(`缺陷 ${row.code} 已沉淀至质量进化模式库`)
    } else {
      ElMessage.success(`缺陷 ${row.code} 已更新为「${DEFECT_STATUS_MAP[status]?.label || status}」`)
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '更新缺陷状态失败')
  } finally {
    patchingId.value = ''
  }
}

// ---- 详情抽屉
const detailDrawer = ref(false)
const activeDefect = ref<DefectItem | null>(null)
const drawerReviewNote = ref('')
const drawerCloseReason = ref('')
const drawerRecordPattern = ref(false)
const observationsLoading = ref(false)
const observations = ref<DefectObservationItem[]>([])
const linkedCases = ref<Array<{ test_case_id: string; code: string; title: string; relation: string }>>([])
const selectedObservationIds = ref<string[]>([])
const splitTitle = ref('')
const splitting = ref(false)
const unmerging = ref(false)

// ---- AQA-07 修复复测 & AQA-08/20 可视化证据
const verificationsLoading = ref(false)
const verifications = ref<DefectVerificationItem[]>([])
const verifyDialog = ref(false)
const verifyingFix = ref(false)
const verifyForm = reactive({
  fix_build_id: '',
  environment: 'default',
  include_related_regression: true,
})
const reproducing = ref(false)
const evidenceLoading = ref(false)
const evidenceSummary = ref<DefectEvidenceSummary | null>(null)
const evidenceTab = ref('screenshots')
const traceLoading = ref(false)
const activeTraceInfo = ref<TraceInfoResp | null>(null)
const activeTraceName = ref('')

const screenshotArtifacts = computed(() =>
  (evidenceSummary.value?.artifacts || []).filter((a) => a.kind === 'screenshot' && a.status === 'available')
)
const videoArtifacts = computed(() => (evidenceSummary.value?.artifacts || []).filter((a) => a.kind === 'video'))
const traceArtifacts = computed(() => (evidenceSummary.value?.artifacts || []).filter((a) => a.kind === 'trace'))

async function loadVerifications(defectId: string) {
  if (!store.activeProjectId || !store.activeVersionId) return
  verificationsLoading.value = true
  try {
    const res = await defectsApi.verifications(store.activeProjectId, store.activeVersionId, defectId)
    verifications.value = res.items || []
  } catch {
    verifications.value = []
  } finally {
    verificationsLoading.value = false
  }
}

async function loadEvidenceSummary(defectId: string) {
  if (!store.activeProjectId || !store.activeVersionId) return
  evidenceLoading.value = true
  activeTraceInfo.value = null
  activeTraceName.value = ''
  try {
    evidenceSummary.value = await defectsApi.evidenceSummary(store.activeProjectId, store.activeVersionId, defectId)
    const availTraces = (evidenceSummary.value.artifacts || []).filter((a) => a.kind === 'trace' && a.status === 'available')
    if (availTraces.length && availTraces[0].trace_info_url) {
      void loadTraceInfo(availTraces[0])
    }
  } catch {
    evidenceSummary.value = null
  } finally {
    evidenceLoading.value = false
  }
}

async function loadTraceInfo(art: DefectArtifactItem) {
  if (!art.trace_info_url) return
  traceLoading.value = true
  activeTraceName.value = art.name
  try {
    activeTraceInfo.value = await artifactsApi.traceInfoByUrl(art.trace_info_url)
  } catch (err) {
    activeTraceInfo.value = null
    ElMessage.error(err instanceof Error ? err.message : '离线解析 Trace 失败')
  } finally {
    traceLoading.value = false
  }
}

function openVerifyDialog() {
  verifyForm.fix_build_id = activeDefect.value?.fix_build_id || ''
  verifyForm.environment = 'default'
  verifyForm.include_related_regression = true
  verifyDialog.value = true
}

async function submitVerifyFix() {
  if (!store.activeProjectId || !store.activeVersionId || !activeDefect.value) return
  if (!verifyForm.fix_build_id.trim()) {
    ElMessage.warning('请填写待复测的修复构建标识（fix_build_id）')
    return
  }
  verifyingFix.value = true
  try {
    const res = await defectsApi.verifyFix(store.activeProjectId, store.activeVersionId, activeDefect.value.id, {
      fix_build_id: verifyForm.fix_build_id.trim(),
      environment: verifyForm.environment.trim() || 'default',
      include_related_regression: verifyForm.include_related_regression,
    })
    activeDefect.value = res.defect
    verifyDialog.value = false
    await Promise.all([loadDefects(), loadVerifications(res.defect.id)])
    if (res.status === 'blocked') {
      ElMessage.warning(res.verification.summary || '主复测用例缺少可执行脚本，复测受阻（未关单）')
    } else {
      ElMessage.success(`已发起修复复测任务（构建 ${verifyForm.fix_build_id.trim()}）`)
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '发起修复复测失败')
  } finally {
    verifyingFix.value = false
  }
}

async function handleReproduceDefect() {
  if (!store.activeProjectId || !store.activeVersionId || !activeDefect.value) return
  reproducing.value = true
  try {
    const res = await defectsApi.reproduce(store.activeProjectId, store.activeVersionId, activeDefect.value.id, {
      build_id: activeDefect.value.build_id || '',
    })
    ElMessage.success(`已发起隔离复现运行（run=${res.run_id.slice(0, 8)}）`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '发起隔离复现失败')
  } finally {
    reproducing.value = false
  }
}

async function loadObservations(defectId: string) {
  if (!store.activeProjectId || !store.activeVersionId) return
  observationsLoading.value = true
  selectedObservationIds.value = []
  splitTitle.value = ''
  try {
    const res = await defectsApi.observations(store.activeProjectId, store.activeVersionId, defectId)
    observations.value = res.items || []
    linkedCases.value = res.linked_cases || []
  } catch {
    observations.value = []
    linkedCases.value = []
  } finally {
    observationsLoading.value = false
  }
}

function openDetail(row: DefectItem) {
  activeDefect.value = row
  drawerReviewNote.value = row.review_note || ''
  drawerCloseReason.value = row.close_reason || ''
  drawerRecordPattern.value = false
  evidenceTab.value = 'screenshots'
  detailDrawer.value = true
  void Promise.all([loadObservations(row.id), loadVerifications(row.id), loadEvidenceSummary(row.id)])
}

function openRelatedDefect(relatedId: string) {
  const found = defects.value.find((d) => d.id === relatedId)
  if (found) {
    openDetail(found)
  } else {
    ElMessage.info('该相关缺陷不在当前筛选列表中，请重置筛选后查看')
  }
}

async function handleSplitObservations() {
  if (!store.activeProjectId || !store.activeVersionId || !activeDefect.value) return
  if (!selectedObservationIds.value.length) {
    ElMessage.warning('请先勾选需要拆分的观察记录')
    return
  }
  splitting.value = true
  try {
    const res = await defectsApi.split(store.activeProjectId, store.activeVersionId, activeDefect.value.id, {
      observation_ids: [...selectedObservationIds.value],
      title: splitTitle.value.trim() || undefined,
    })
    activeDefect.value = res.source_defect
    await Promise.all([loadDefects(), loadObservations(res.source_defect.id)])
    ElMessage.success(`已拆分出新缺陷 ${res.new_defect.code}`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '拆分缺陷失败')
  } finally {
    splitting.value = false
  }
}

async function handleUnmergeDefect() {
  if (!store.activeProjectId || !store.activeVersionId || !activeDefect.value) return
  unmerging.value = true
  try {
    const res = await defectsApi.unmerge(store.activeProjectId, store.activeVersionId, activeDefect.value.id, {
      observation_ids: selectedObservationIds.value.length ? [...selectedObservationIds.value] : undefined,
    })
    activeDefect.value = res.source_defect
    await Promise.all([loadDefects(), loadObservations(res.source_defect.id)])
    const codes = res.restored_defects.map((d) => d.code).join('、')
    ElMessage.success(`已撤销合并，还原为 ${codes}`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '撤销合并失败')
  } finally {
    unmerging.value = false
  }
}

function goCase(caseId: string | null) {
  if (!caseId) return
  void router.push({ path: '/test-cases', query: { case: caseId } })
}

// ---- 手动录入缺陷弹窗
const createDialog = ref(false)
const creating = ref(false)
const createForm = reactive({
  title: '',
  severity: 'major' as DefectSeverity,
  defect_type: '参数校验未生效',
  requirement_id: '' as string | null,
  test_case_id: '' as string | null,
  steps_text: '',
  expected: '',
  actual: '',
  root_cause: '',
})

function openCreateDialog() {
  createForm.title = ''
  createForm.severity = 'major'
  createForm.defect_type = defectTypes.value[0] || '其他'
  createForm.requirement_id = null
  createForm.test_case_id = null
  createForm.steps_text = ''
  createForm.expected = ''
  createForm.actual = ''
  createForm.root_cause = ''
  createDialog.value = true
}

async function submitCreate() {
  if (!store.activeProjectId || !store.activeVersionId || !createForm.title.trim()) {
    ElMessage.warning('请填写缺陷标题')
    return
  }
  creating.value = true
  try {
    await defectsApi.create(store.activeProjectId, store.activeVersionId, {
      title: createForm.title.trim(),
      severity: createForm.severity,
      defect_type: createForm.defect_type,
      requirement_id: createForm.requirement_id || null,
      test_case_id: createForm.test_case_id || null,
      steps: createForm.steps_text
        .split('\n')
        .map((s) => s.trim())
        .filter(Boolean),
      expected: createForm.expected.trim(),
      actual: createForm.actual.trim(),
      root_cause: createForm.root_cause.trim(),
    })
    createDialog.value = false
    await loadDefects()
    ElMessage.success('缺陷已录入当前版本缺陷中心')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '录入缺陷失败')
  } finally {
    creating.value = false
  }
}
</script>

<template>
  <div class="page-wrap">
    <div class="page-head">
      <div>
        <h1 class="page-title">缺陷中心</h1>
        <p class="page-desc">
          自动汇总需求测试、回归测试与 AI 自主探索发现的产品 Bug，支持按级别和类型筛选、确认或驳回误报，并一键收入历史避坑库。
        </p>
      </div>
      <div class="page-actions">
        <el-button :icon="Refresh" @click="loadDefects">刷新</el-button>
        <el-button :icon="Download" :disabled="!defects.length" @click="openExportDialog">
          批量导出 xlsx
        </el-button>
        <el-button type="primary" :icon="Plus" :disabled="!store.activeVersionId" @click="openCreateDialog">
          手动录入缺陷
        </el-button>
      </div>
    </div>

    <!-- 状态统计快捷胶囊 -->
    <div class="status-bar" role="group" aria-label="按缺陷状态快速筛选">
      <button
        type="button"
        class="stat-chip"
        :class="{ active: filterStatus === '' }"
        :aria-pressed="filterStatus === ''"
        @click="filterStatus = ''"
      >
        <span>全部缺陷</span>
        <strong class="num">{{ defects.length }}</strong>
      </button>
      <button
        type="button"
        class="stat-chip"
        :class="{ active: filterStatus === 'pending_confirm' }"
        :aria-pressed="filterStatus === 'pending_confirm'"
        @click="filterStatus = 'pending_confirm'"
      >
        <span class="status-dot" style="background: var(--warning)" />
        <span>待确认</span>
        <strong class="num">{{ statusCounts.pending_confirm }}</strong>
      </button>
      <button
        type="button"
        class="stat-chip"
        :class="{ active: filterStatus === 'open' }"
        :aria-pressed="filterStatus === 'open'"
        @click="filterStatus = 'open'"
      >
        <span class="status-dot" style="background: var(--danger)" />
        <span>未修复</span>
        <strong class="num">{{ statusCounts.open }}</strong>
      </button>
      <button
        type="button"
        class="stat-chip"
        :class="{ active: filterStatus === 'closed' }"
        :aria-pressed="filterStatus === 'closed'"
        @click="filterStatus = 'closed'"
      >
        <span class="status-dot" style="background: var(--success)" />
        <span>已关闭</span>
        <strong class="num">{{ statusCounts.closed }}</strong>
      </button>
      <button
        type="button"
        class="stat-chip"
        :class="{ active: filterStatus === 'rejected_fp' }"
        :aria-pressed="filterStatus === 'rejected_fp'"
        @click="filterStatus = 'rejected_fp'"
      >
        <span class="status-dot" style="background: var(--text-muted)" />
        <span>误报驳回</span>
        <strong class="num">{{ statusCounts.rejected_fp }}</strong>
      </button>
    </div>

    <!-- 筛选条 -->
    <div class="filter-bar">
      <div class="filter-group">
        <el-select v-model="filterSeverity" clearable placeholder="缺陷级别" style="width: 120px">
          <el-option label="致命" value="critical" />
          <el-option label="严重" value="major" />
          <el-option label="一般" value="minor" />
          <el-option label="提示" value="trivial" />
        </el-select>
        <el-select v-model="filterType" clearable placeholder="缺陷类型" style="width: 168px">
          <el-option v-for="t in defectTypes" :key="t" :label="t" :value="t" />
        </el-select>
        <el-select v-model="filterStatus" clearable placeholder="缺陷状态" style="width: 130px">
          <el-option label="待确认" value="pending_confirm" />
          <el-option label="未修复" value="open" />
          <el-option label="关闭" value="closed" />
          <el-option label="误报驳回" value="rejected_fp" />
        </el-select>
        <el-input v-model="filterKeyword" :prefix-icon="Search" clearable placeholder="搜索编号/标题/用例/根因" style="width: 240px" />
      </div>

      <div class="filter-meta">
        <span class="num">显示 {{ filteredDefects.length }} / 共 {{ defects.length }} 条</span>
        <el-button v-if="hasActiveFilters" text type="primary" size="small" @click="resetFilters">重置筛选</el-button>
      </div>
    </div>

    <!-- 缺陷列表 -->
    <div class="panel">
      <el-table
        v-loading="loading"
        class="clickable-table"
        :data="filteredDefects"
        stripe
        row-key="id"
        @selection-change="(rows: DefectItem[]) => (selectedDefects = rows)"
        @row-click="openDetail"
      >
        <el-table-column type="selection" width="44" />
        <template #empty>
          <el-empty
            :description="hasActiveFilters ? '当前筛选条件下没有匹配的缺陷记录' : '当前版本暂无缺陷记录'"
            :image-size="64"
          >
            <div class="empty-action-wrap">
              <el-button v-if="hasActiveFilters" size="small" @click="resetFilters">重置筛选条件</el-button>
              <el-button v-else type="primary" size="small" :icon="Plus" :disabled="!store.activeVersionId" @click="openCreateDialog">
                手动录入缺陷
              </el-button>
            </div>
          </el-empty>
        </template>
        <el-table-column prop="code" label="编号" width="110">
          <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.code }}</span></template>
        </el-table-column>
        <el-table-column label="级别" width="84" align="center">
          <template #default="{ row }">
            <span class="status-pill" :class="SEVERITY_MAP[row.severity]?.pill || 'pill-muted'">
              {{ SEVERITY_MAP[row.severity]?.label || row.severity }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="缺陷类型" width="136">
          <template #default="{ row }">
            <el-tag size="small" effect="plain" type="info">{{ row.defect_type }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="102" align="center">
          <template #default="{ row }">
            <span class="status-pill" :class="DEFECT_STATUS_MAP[row.status]?.pill || 'pill-muted'">
              <span class="status-dot" />
              {{ DEFECT_STATUS_MAP[row.status]?.label || row.status }}
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="title" label="缺陷标题" min-width="240" show-overflow-tooltip />
        <el-table-column label="绑定用例" width="144">
          <template #default="{ row }">
            <el-button
              v-if="row.test_case_code"
              text
              type="primary"
              size="small"
              :icon="Link"
              class="mono"
              @click.stop="goCase(row.test_case_id)"
            >
              {{ row.test_case_code }}
            </el-button>
            <span v-else style="color: var(--text-muted)">-</span>
          </template>
        </el-table-column>
        <el-table-column label="来源 / 复现" width="136">
          <template #default="{ row }">
            <div>{{ DEFECT_SOURCE_LABELS[row.source_kind] || row.source_kind }}</div>
            <div class="num" style="font-size: 12px; color: var(--text-muted)">
              复现 {{ row.repro_count }}/{{ row.repro_total || row.repro_count || 1 }}
            </div>
          </template>
        </el-table-column>
        <el-table-column label="快捷操作" width="290" align="right">
          <template #default="{ row }">
            <el-button
              v-if="row.status === 'pending_confirm'"
              text
              type="danger"
              size="small"
              :loading="patchingId === row.id"
              @click.stop="transitionDefect(row, 'open')"
            >
              确认→未修复
            </el-button>
            <el-button
              v-if="row.status !== 'closed'"
              text
              type="success"
              size="small"
              :loading="patchingId === row.id"
              @click.stop="transitionDefect(row, 'closed')"
            >
              标记关闭
            </el-button>
            <el-button
              v-if="row.status === 'pending_confirm' || row.status === 'open'"
              text
              type="info"
              size="small"
              :loading="patchingId === row.id"
              @click.stop="transitionDefect(row, 'rejected_fp')"
            >
              驳回误报
            </el-button>
            <el-button
              v-if="row.status === 'open' || row.status === 'closed'"
              text
              type="primary"
              size="small"
              :icon="Collection"
              :loading="patchingId === row.id"
              @click.stop="transitionDefect(row, row.status, true)"
            >
              收入避坑库
            </el-button>
            <el-button text type="primary" size="small" :icon="View" @click.stop="openDetail(row)">详情</el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <!-- 缺陷详情与处理抽屉 -->
    <el-drawer v-model="detailDrawer" :title="activeDefect ? `${activeDefect.code} · 缺陷详情与原因分析` : '缺陷详情'" size="720px" destroy-on-close>
      <div v-if="activeDefect" class="defect-drawer-body">
        <div class="defect-head">
          <div class="defect-title">{{ activeDefect.title }}</div>
          <div class="defect-tags">
            <span class="status-pill" :class="SEVERITY_MAP[activeDefect.severity]?.pill || 'pill-muted'">
              {{ SEVERITY_MAP[activeDefect.severity]?.label || activeDefect.severity }}
            </span>
            <el-tag size="small" type="info" effect="plain">{{ activeDefect.defect_type }}</el-tag>
            <span class="status-pill" :class="DEFECT_STATUS_MAP[activeDefect.status]?.pill || 'pill-muted'">
              {{ DEFECT_STATUS_MAP[activeDefect.status]?.label || activeDefect.status }}
            </span>
            <span
              v-if="activeDefect.verification_status && VERIFICATION_STATUS_MAP[activeDefect.verification_status]"
              class="status-pill"
              :class="VERIFICATION_STATUS_MAP[activeDefect.verification_status].pill"
            >
              {{ VERIFICATION_STATUS_MAP[activeDefect.verification_status].label }}
            </span>
            <el-button
              v-if="activeDefect.test_case_code"
              size="small"
              text
              type="primary"
              :icon="Link"
              @click="goCase(activeDefect.test_case_id)"
            >
              绑定用例 {{ activeDefect.test_case_code }}
            </el-button>
          </div>
          <div class="defect-meta num">
            来源：{{ DEFECT_SOURCE_LABELS[activeDefect.source_kind] || activeDefect.source_kind }} · 复现次数：{{
              activeDefect.repro_count
            }}/{{ activeDefect.repro_total || 1 }} · 创建于 {{ formatTime(activeDefect.created_at) }}
            <template v-if="activeDefect.build_id"> · 构建 {{ activeDefect.build_id }}</template>
            <template v-if="activeDefect.fix_build_id"> · 修复构建 {{ activeDefect.fix_build_id }}</template>
            <template v-if="activeDefect.verified_build_id"> · 验证通过 {{ activeDefect.verified_build_id }}</template>
            <template v-if="(activeDefect.reopen_count || 0) > 0"> · 重开 {{ activeDefect.reopen_count }} 次</template>
            <template v-if="activeDefect.fingerprint"> · 指纹 {{ activeDefect.fingerprint.slice(0, 12) }}</template>
          </div>
          <div style="display: flex; gap: 8px; margin-top: 10px; flex-wrap: wrap">
            <el-button size="small" type="primary" :icon="VideoPlay" @click="openVerifyDialog">发起修复复测</el-button>
            <el-button size="small" plain :icon="Refresh" :loading="reproducing" @click="handleReproduceDefect">隔离环境复现</el-button>
          </div>
          <div v-if="linkedCases.length > 1" style="display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; align-items: center; font-size: 12px">
            <span style="color: var(--text-muted)">关联用例：</span>
            <el-button
              v-for="lc in linkedCases"
              :key="lc.test_case_id"
              size="small"
              link
              type="primary"
              class="mono"
              @click="goCase(lc.test_case_id)"
            >
              {{ lc.code || lc.test_case_id.slice(0, 8) }}
            </el-button>
          </div>
          <div
            v-if="activeDefect.related_defects && activeDefect.related_defects.length"
            style="display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; align-items: center; font-size: 12px"
          >
            <span style="color: var(--warning, #b54708); font-weight: 500">可能相关缺陷：</span>
            <el-button
              v-for="rd in activeDefect.related_defects"
              :key="rd.id"
              size="small"
              plain
              @click="openRelatedDefect(rd.id)"
            >
              {{ rd.code }} · {{ rd.title.slice(0, 28) }}
            </el-button>
          </div>
        </div>

        <!-- AQA-08 首屏证据摘要卡 -->
        <div v-if="evidenceSummary" class="sub-box" style="background: var(--bg-subtle, #f8fafc)">
          <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px">
            <div class="section-cap">首屏证据摘要</div>
            <el-tag size="small" type="warning" effect="plain">AI 根因为推测，请以证据为准</el-tag>
          </div>
          <div v-if="evidenceSummary.first_failed_assertion" style="margin-top: 6px; font-size: 12px">
            <strong>首个失败断言：</strong>
            <span class="mono">{{ evidenceSummary.first_failed_assertion.id }}</span>
            <span v-if="evidenceSummary.last_passed_assertion" style="color: var(--text-muted); margin-left: 10px">
              最近通过：<span class="mono">{{ evidenceSummary.last_passed_assertion.id }}</span>
            </span>
          </div>
          <div v-if="evidenceSummary.missing_evidence?.length" style="margin-top: 6px; display: flex; flex-wrap: wrap; gap: 6px">
            <el-tag v-for="(m, idx) in evidenceSummary.missing_evidence" :key="idx" size="small" type="info" effect="plain">
              {{ m }}
            </el-tag>
          </div>
        </div>

        <div class="compare-grid">
          <div class="compare-card">
            <div class="section-cap">预期结果</div>
            <div class="section-text">{{ activeDefect.expected || '未填写' }}</div>
          </div>
          <div class="compare-card compare-actual">
            <div class="section-cap">实际结果</div>
            <div class="section-text">{{ activeDefect.actual || '未填写' }}</div>
          </div>
        </div>

        <div class="sub-box">
          <div class="section-cap">复现步骤</div>
          <ol v-if="activeDefect.steps?.length" class="steps-ol">
            <li v-for="(s, i) in activeDefect.steps" :key="i">{{ s }}</li>
          </ol>
          <div v-else class="muted-note">暂无复现步骤</div>
        </div>

        <div class="sub-box">
          <div class="section-cap">AI 失败原因分析 <el-tag size="small" type="warning" effect="plain" style="margin-left: 6px">推测</el-tag></div>
          <div class="section-text">{{ activeDefect.root_cause || '暂无原因分析' }}</div>
        </div>

        <!-- AQA-08 / AQA-20 可视化证据与离线 Trace 查看 -->
        <div class="sub-box" v-loading="evidenceLoading">
          <div class="section-cap" style="margin-bottom: 6px">现场证据与离线 Trace</div>
          <el-tabs v-model="evidenceTab">
            <el-tab-pane :label="`截图 (${screenshotArtifacts.length})`" name="screenshots">
              <div v-if="screenshotArtifacts.length" style="display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px">
                <div v-for="art in screenshotArtifacts" :key="art.url" style="border: 1px solid var(--border); border-radius: 6px; overflow: hidden">
                  <img :src="artifactsApi.withToken(art.url)" :alt="art.name" style="width: 100%; display: block; max-height: 220px; object-fit: contain; background: #111827" />
                  <div class="mono" style="padding: 4px 8px; font-size: 11px; color: var(--text-muted)">{{ art.name }}</div>
                </div>
              </div>
              <div v-else class="muted-note">暂无可用失败截图</div>
            </el-tab-pane>
            <el-tab-pane :label="`视频 (${videoArtifacts.length})`" name="videos">
              <div v-if="videoArtifacts.length" style="display: flex; flex-direction: column; gap: 10px">
                <div v-for="(art, idx) in videoArtifacts" :key="`${art.name}-${idx}`" style="border: 1px solid var(--border); border-radius: 6px; padding: 8px">
                  <div style="display: flex; align-items: center; gap: 8px; font-size: 12px; margin-bottom: 6px">
                    <span class="mono">{{ art.name }}</span>
                    <el-tag size="small" :type="art.status === 'available' ? 'success' : art.status === 'save_failed' ? 'danger' : 'info'" effect="plain">
                      {{
                        art.status === 'available'
                          ? '可播放'
                          : art.status === 'pruned'
                            ? '已清理（通过批次）'
                            : art.status === 'disabled'
                              ? '未开启录屏'
                              : art.status === 'save_failed'
                                ? '保存失败'
                                : '文件缺失'
                      }}
                    </el-tag>
                    <span v-if="art.size_bytes" class="num" style="color: var(--text-muted)">{{ formatBytes(art.size_bytes) }}</span>
                    <span v-if="art.reason" style="color: var(--text-muted)">{{ art.reason }}</span>
                  </div>
                  <video v-if="art.status === 'available' && art.url" :src="artifactsApi.withToken(art.url)" controls style="width: 100%; max-height: 320px; background: #000; border-radius: 4px" />
                </div>
              </div>
              <div v-else class="muted-note">暂无录屏记录</div>
            </el-tab-pane>
            <el-tab-pane :label="`离线 Trace (${traceArtifacts.length})`" name="trace">
              <div v-if="traceArtifacts.length" style="display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 8px">
                <template v-for="art in traceArtifacts" :key="art.url || art.name">
                  <el-button
                    v-if="art.status === 'available' && art.trace_info_url"
                    size="small"
                    :type="activeTraceName === art.name ? 'primary' : 'default'"
                    plain
                    @click="loadTraceInfo(art)"
                  >
                    解析 {{ art.name }}
                  </el-button>
                  <a
                    v-if="art.status === 'available' && art.url"
                    :href="artifactsApi.withToken(art.url)"
                    target="_blank"
                    rel="noopener"
                    style="font-size: 12px; align-self: center; color: var(--primary); text-decoration: none"
                  >
                    下载 trace.zip
                  </a>
                </template>
              </div>
              <div v-loading="traceLoading">
                <template v-if="activeTraceInfo">
                  <div style="font-size: 12px; color: var(--text-muted); margin-bottom: 6px" class="num">
                    动作 {{ activeTraceInfo.event_count }} · 网络 {{ activeTraceInfo.network_count }} · 异常 {{ activeTraceInfo.error_count }} · 大小 {{ formatBytes(activeTraceInfo.size_bytes) }}
                  </div>
                  <el-table :data="activeTraceInfo.events" size="small" border max-height="240">
                    <el-table-column prop="index" label="#" width="44" align="center" />
                    <el-table-column prop="api_name" label="动作" width="150" show-overflow-tooltip />
                    <el-table-column prop="selector" label="选择器" min-width="160" show-overflow-tooltip />
                    <el-table-column label="耗时(ms)" width="80" align="right">
                      <template #default="{ row }">{{ row.duration_ms ?? '-' }}</template>
                    </el-table-column>
                    <el-table-column prop="error" label="错误" min-width="140" show-overflow-tooltip />
                  </el-table>
                </template>
                <div v-else-if="!traceArtifacts.length" class="muted-note">暂无 Playwright Trace 文件</div>
              </div>
            </el-tab-pane>
            <el-tab-pane :label="`综合时间线 (${evidenceSummary?.timeline?.length || 0})`" name="timeline">
              <div v-if="evidenceSummary?.timeline?.length" style="display: flex; flex-direction: column; gap: 6px; max-height: 240px; overflow-y: auto">
                <div v-for="(ev, idx) in evidenceSummary.timeline" :key="idx" style="font-size: 12px; padding: 6px 8px; border: 1px solid var(--border-subtle); border-radius: 4px">
                  <div style="display: flex; gap: 8px; align-items: center">
                    <el-tag size="small" :type="ev.level === 'error' ? 'danger' : ev.level === 'warning' ? 'warning' : 'info'" effect="plain">{{ ev.kind }}</el-tag>
                    <strong>{{ ev.title }}</strong>
                    <span class="mono" style="margin-left: auto; color: var(--text-muted); font-size: 11px">{{ formatTime(ev.ts) }}</span>
                  </div>
                  <div v-if="ev.detail" style="color: var(--text-muted); margin-top: 2px">{{ ev.detail }}</div>
                </div>
              </div>
              <div v-else class="muted-note">暂无时间线事件</div>
            </el-tab-pane>
            <el-tab-pane :label="`原始 JSON (${activeDefect.evidence?.length || 0})`" name="raw">
              <pre v-if="activeDefect.evidence?.length" class="evidence-pre">{{ JSON.stringify(activeDefect.evidence, null, 2) }}</pre>
              <div v-else class="muted-note">暂无原始证据引用</div>
            </el-tab-pane>
          </el-tabs>
        </div>

        <!-- AQA-07 修复复测历史 -->
        <div class="sub-box" v-loading="verificationsLoading">
          <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px">
            <div class="section-cap" style="margin-bottom: 0">修复复测记录（{{ verifications.length }} 条）</div>
            <el-button size="small" type="primary" plain @click="openVerifyDialog">发起复测</el-button>
          </div>
          <el-table v-if="verifications.length" :data="verifications" size="small" border>
            <el-table-column label="状态" width="90" align="center">
              <template #default="{ row }">
                <el-tag size="small" :type="row.status === 'passed' ? 'success' : row.status === 'failed' ? 'danger' : row.status === 'blocked' ? 'warning' : 'primary'">
                  {{ row.status }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="fix_build_id" label="修复构建" width="120" show-overflow-tooltip />
            <el-table-column prop="environment" label="环境" width="84" />
            <el-table-column prop="summary" label="结论说明" min-width="200" show-overflow-tooltip />
            <el-table-column label="时间" width="136">
              <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
            </el-table-column>
          </el-table>
          <div v-else class="muted-note">暂无修复复测记录</div>
        </div>

        <div class="sub-box" v-loading="observationsLoading">
          <div style="display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px">
            <div class="section-cap" style="margin-bottom: 0">观察与独立复现记录（{{ observations.length }} 条）</div>
            <div v-if="observations.length > 1" style="display: flex; gap: 6px; align-items: center">
              <el-input
                v-model="splitTitle"
                size="small"
                placeholder="新缺陷标题（可选）"
                style="width: 170px"
                clearable
              />
              <el-button
                size="small"
                type="warning"
                plain
                :disabled="!selectedObservationIds.length || selectedObservationIds.length >= observations.length"
                :loading="splitting"
                @click="handleSplitObservations"
              >
                拆分为新缺陷
              </el-button>
              <el-button size="small" plain :loading="unmerging" @click="handleUnmergeDefect">
                撤销合并
              </el-button>
            </div>
          </div>
          <el-table
            v-if="observations.length"
            :data="observations"
            size="small"
            border
            @selection-change="(rows: DefectObservationItem[]) => (selectedObservationIds = rows.map((r) => r.id))"
          >
            <el-table-column type="selection" width="38" />
            <el-table-column label="结果" width="98" align="center">
              <template #default="{ row }">
                <span class="status-pill" :class="OBSERVATION_OUTCOME_MAP[row.outcome]?.pill || 'pill-muted'">
                  {{ OBSERVATION_OUTCOME_MAP[row.outcome]?.label || row.outcome }}
                </span>
              </template>
            </el-table-column>
            <el-table-column label="断言 / 标记" min-width="150">
              <template #default="{ row }">
                <div style="display: flex; flex-wrap: wrap; gap: 4px; align-items: center">
                  <span v-if="row.assertion_id" class="mono" style="font-weight: 600">{{ row.assertion_id }}</span>
                  <el-tag size="small" :type="row.is_verified ? 'success' : 'info'" effect="plain">
                    {{ row.is_verified ? '已验证' : '未验证' }}
                  </el-tag>
                  <el-tag v-if="row.is_independent_repro" size="small" type="primary" effect="plain">独立复现</el-tag>
                </div>
                <div class="mono" style="font-size: 11px; color: var(--text-muted); margin-top: 2px" :title="row.attempt_id">
                  {{ row.attempt_id.slice(0, 32) }}
                </div>
              </template>
            </el-table-column>
            <el-table-column label="用例 / 证据" width="110">
              <template #default="{ row }">
                <div class="mono" style="font-size: 12px">{{ row.test_case_code || '-' }}</div>
                <div class="num" style="font-size: 11px; color: var(--text-muted)">证据 {{ row.evidence?.length || 0 }}</div>
              </template>
            </el-table-column>
            <el-table-column prop="actual" label="实际现象" min-width="160" show-overflow-tooltip />
          </el-table>
          <div v-else class="muted-note">暂无结构化观察记录（历史缺陷或手动录入）</div>
        </div>

        <div class="sub-box">
          <div class="section-cap">确认与状态流转</div>
          <el-input v-model="drawerReviewNote" type="textarea" :rows="2" placeholder="可选：填写确认说明、修复验证备注或误报原因" style="margin-top: 8px" />
          <el-input
            v-if="activeDefect.verification_status !== 'verified' && activeDefect.status !== 'closed'"
            v-model="drawerCloseReason"
            placeholder="未通过修复复测时，手动例外关闭必填原因（留空点击关闭将弹窗提示）"
            style="margin-top: 8px"
          />
          <div style="margin-top: 10px">
            <el-checkbox v-model="drawerRecordPattern">同步收入「历史避坑库」，防止以后同类问题复发</el-checkbox>
          </div>
          <div class="drawer-actions">
            <el-button
              type="danger"
              :icon="Check"
              :loading="patchingId === activeDefect.id"
              @click="transitionDefect(activeDefect, 'open', drawerRecordPattern, drawerReviewNote)"
            >
              确认→未修复
            </el-button>
            <el-button
              type="success"
              :icon="Check"
              :loading="patchingId === activeDefect.id"
              @click="transitionDefect(activeDefect, 'closed', drawerRecordPattern, drawerReviewNote, drawerCloseReason)"
            >
              {{ activeDefect.verification_status === 'verified' ? '标记已关闭' : '例外关闭' }}
            </el-button>
            <el-button
              type="info"
              plain
              :icon="Close"
              :loading="patchingId === activeDefect.id"
              @click="transitionDefect(activeDefect, 'rejected_fp', false, drawerReviewNote)"
            >
              驳回误报
            </el-button>
          </div>
        </div>
      </div>
    </el-drawer>

    <!-- 手动录入缺陷弹窗 -->
    <el-dialog v-model="createDialog" title="手动录入缺陷" width="600px" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="缺陷标题" required>
          <el-input v-model="createForm.title" placeholder="简明描述缺陷现象与影响接口/页面" />
        </el-form-item>
        <div class="two-col">
          <el-form-item label="缺陷级别">
            <el-select v-model="createForm.severity" style="width: 100%">
              <el-option label="致命" value="critical" />
              <el-option label="严重" value="major" />
              <el-option label="一般" value="minor" />
              <el-option label="提示" value="trivial" />
            </el-select>
          </el-form-item>
          <el-form-item label="缺陷类型">
            <el-select v-model="createForm.defect_type" filterable allow-create style="width: 100%">
              <el-option v-for="t in defectTypes" :key="t" :label="t" :value="t" />
            </el-select>
          </el-form-item>
        </div>
        <div class="two-col">
          <el-form-item label="关联需求（可选）">
            <el-select v-model="createForm.requirement_id" clearable style="width: 100%">
              <el-option v-for="r in requirements" :key="r.id" :label="`${r.code} ${r.title}`" :value="r.id" />
            </el-select>
          </el-form-item>
          <el-form-item label="绑定测试用例（可选）">
            <el-select v-model="createForm.test_case_id" clearable filterable style="width: 100%">
              <el-option v-for="c in cases" :key="c.id" :label="`${c.code} ${c.title}`" :value="c.id" />
            </el-select>
          </el-form-item>
        </div>
        <el-form-item label="复现步骤（每行一步）">
          <el-input v-model="createForm.steps_text" type="textarea" :rows="3" />
        </el-form-item>
        <div class="two-col">
          <el-form-item label="预期结果">
            <el-input v-model="createForm.expected" type="textarea" :rows="2" />
          </el-form-item>
          <el-form-item label="实际结果">
            <el-input v-model="createForm.actual" type="textarea" :rows="2" />
          </el-form-item>
        </div>
        <el-form-item label="根因分析">
          <el-input v-model="createForm.root_cause" type="textarea" :rows="2" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createDialog = false">取消</el-button>
        <el-button type="primary" :loading="creating" @click="submitCreate">录入缺陷</el-button>
      </template>
    </el-dialog>

    <!-- 自定义批量导出 xlsx 弹窗 -->
    <el-dialog v-model="exportDialog" title="自定义批量导出缺陷（xlsx）" width="760px" destroy-on-close>
      <div class="callout-box callout-info" style="margin-bottom: 14px">
        默认使用标准模板列（BUG归属、BUG模块、环境、严重程度、概率、发现时间、问题描述、bug发现者、BUG修复责任人、处理结果），内置表头样式、列宽和自动换行；可自定义勾选附加字段。
      </div>
      <el-form label-position="top">
        <el-form-item label="导出范围">
          <el-radio-group v-model="exportScope">
            <el-radio-button value="selected" :disabled="!selectedDefects.length">
              选中项（{{ selectedDefects.length }}）
            </el-radio-button>
            <el-radio-button value="filtered">
              当前筛选结果（{{ filteredDefects.length }}）
            </el-radio-button>
            <el-radio-button value="all">
              全部缺陷（{{ defects.length }}）
            </el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="导出文件名">
          <el-input v-model="exportFilename" placeholder="例如：S.2.40.1-BUG列表" clearable />
        </el-form-item>
        <el-form-item label="自定义导出列">
          <div style="width: 100%">
            <div class="export-col-actions">
              <el-button size="small" @click="resetExportColumns">恢复模板列</el-button>
              <el-button size="small" @click="exportColumns = exportOptions.map((c) => c.key)">全选</el-button>
              <el-button size="small" @click="exportColumns = []">清空</el-button>
              <span class="muted-meta">已选 {{ exportColumns.length }} 列</span>
            </div>
            <el-checkbox-group v-loading="loadingExportOptions" v-model="exportColumns" class="export-col-grid">
              <el-checkbox v-for="col in exportOptions" :key="col.key" :value="col.key">
                {{ col.label }}
              </el-checkbox>
            </el-checkbox-group>
            <div v-if="!exportColumns.length" class="muted-meta" style="margin-top: 6px">
              未勾选任何列时将按模板默认列导出。
            </div>
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="exportDialog = false">取消</el-button>
        <el-button type="primary" :icon="Download" :loading="exporting" @click="submitExport">
          导出 xlsx（{{ exportTargetRows.length }} 条）
        </el-button>
      </template>
    </el-dialog>

    <!-- AQA-07 发起修复复测弹窗 -->
    <el-dialog v-model="verifyDialog" title="发起缺陷修复复测" width="460px" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="修复构建标识 / Commit（fix_build_id）" required>
          <el-input v-model="verifyForm.fix_build_id" placeholder="例如 v2.4.2-fix-9a1b2c" />
        </el-form-item>
        <el-form-item label="目标测试环境">
          <el-input v-model="verifyForm.environment" placeholder="default / staging" />
        </el-form-item>
        <el-form-item>
          <el-checkbox v-model="verifyForm.include_related_regression">
            同时执行同需求 / 同模块已生效回归用例防回归
          </el-checkbox>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="verifyDialog = false">取消</el-button>
        <el-button type="primary" :loading="verifyingFix" @click="submitVerifyFix">立即发起复测</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.status-bar {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

.stat-chip {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 7px 14px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: var(--bg-surface);
  color: var(--text);
  font-size: 13px;
  cursor: pointer;
  transition:
    border-color var(--transition-fast),
    background-color var(--transition-fast),
    color var(--transition-fast);
}

.stat-chip:hover {
  border-color: var(--primary-border);
  background: var(--bg-hover);
}

.stat-chip.active {
  border-color: var(--primary);
  background: var(--primary-soft);
  color: var(--primary);
  font-weight: 600;
}

.defect-drawer-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.defect-head {
  padding-bottom: 12px;
  border-bottom: 1px solid var(--border-subtle);
}

.defect-title {
  font-size: 16px;
  font-weight: 600;
  color: var(--text-strong);
}

.defect-tags {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 8px;
}

.defect-meta {
  margin-top: 6px;
  font-size: 12px;
  color: var(--text-muted);
}

.compare-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

.compare-card,
.sub-box {
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-surface);
}

.compare-actual {
  background: #fffafa;
  border-color: var(--danger-border);
}

.section-cap {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-strong);
}

.section-text {
  margin-top: 6px;
  font-size: 13px;
  color: var(--text);
  white-space: pre-wrap;
}

.steps-ol {
  margin: 6px 0 0;
  padding-left: 18px;
  font-size: 13px;
}

.evidence-pre {
  margin: 6px 0 0;
  padding: 10px;
  background: #f8fafc;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  font-family: 'SFMono-Regular', ui-monospace, Menlo, monospace;
  font-size: 12px;
  overflow-x: auto;
}

.drawer-actions {
  display: flex;
  gap: 8px;
  margin-top: 12px;
  flex-wrap: wrap;
}

.two-col {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0 12px;
}

.muted-note {
  margin-top: 6px;
  font-size: 12px;
  color: var(--text-muted);
}

.export-col-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}

.export-col-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 4px 12px;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  max-height: 260px;
  overflow-y: auto;
}
</style>

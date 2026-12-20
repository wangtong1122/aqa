<script setup lang="ts">
import VersionWriteHint from '@/components/VersionWriteHint.vue'
import WorkspacePanel from '@/components/WorkspacePanel.vue'
import DefectEvidence from '@/components/DefectEvidence.vue'
import MarkdownViewer from '@/components/MarkdownViewer.vue'
import { useMedia } from '@/utils/useMedia'
import { Bug, CircleCheck, TriangleAlert, Ellipsis, Sparkles, SquarePen } from '@lucide/vue'
import { computed, nextTick, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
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
} from '@element-plus/icons-vue'
import { defectsApi, requirementsApi, testCasesApi } from '@/api'
import type { ExportColumnOption } from '@/api'
import { verificationLabels } from '@/utils/runHistory'
import { useAppStore } from '@/stores/app'
import type {
  DefectEvidenceSummary,
  DefectListItem,
  DefectItem,
  DefectObservationItem,
  DefectSeverity,
  DefectStatus,
  DefectVerificationItem,
  RequirementItem,
  CaseIndexItem,
} from '@/types/api'
import {
  DEFECT_SOURCE_LABELS,
  DEFECT_STATUS_MAP,
  OBSERVATION_OUTCOME_MAP,
  SEVERITY_MAP,
  VERIFICATION_STATUS_MAP,
  defectOrigin,
  formatTime,
} from '@/utils/labels'

const route = useRoute()
const store = useAppStore()

const loading = ref(false)
const defects = ref<DefectListItem[]>([])
const defectTable = ref<{ clearSelection: () => void }>()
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
const cases = ref<CaseIndexItem[]>([])
const selectedDefects = ref<DefectListItem[]>([])

// ---- 自定义批量导出（xlsx）
const exportDialog = ref(false)
const exporting = ref(false)
const loadingExportOptions = ref(false)
const exportOptions = ref<ExportColumnOption[]>([])
const exportDefaultColumns = ref<string[]>([])
const exportColumns = ref<string[]>([])
const exportScope = ref<'selected' | 'filtered' | 'all'>('filtered')
const exportFilename = ref('')

const exportTargetRows = computed<DefectListItem[]>(() => {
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
  exportFilename.value = `${store.activeVersionLabel || '缺陷'}-BUG列表`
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
    const rawName = exportFilename.value.trim() || `${store.activeVersionLabel || '缺陷'}-BUG列表`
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

const origins = {
  manual: { label: DEFECT_SOURCE_LABELS.manual, icon: SquarePen },
  ai: { label: 'AI 生成', icon: Sparkles },
  unknown: { label: '来源未知', icon: null },
}
const filterOrigin = ref<'all' | 'manual' | 'ai'>('all')
const filterSeverity = ref('')
const filterType = ref('')
const filterStatus = ref('')
const filterKeyword = ref('')

const hasActiveFilters = computed(() =>
  filterOrigin.value !== 'all' || Boolean(filterSeverity.value || filterType.value || filterStatus.value || filterKeyword.value.trim())
)

function resetFilters() {
  filterOrigin.value = 'all'
  filterSeverity.value = ''
  filterType.value = ''
  filterStatus.value = ''
  filterKeyword.value = ''
}

// 状态栏统计当前来源、关键字、级别及类型下的记录。
const matchingDefects = computed(() => {
  const kw = filterKeyword.value.trim().toLowerCase()
  return defects.value.filter((d) => {
    if (filterOrigin.value !== 'all' && defectOrigin(d.source_kind) !== filterOrigin.value) return false
    if (!kw) return true
    return (
      d.code.toLowerCase().includes(kw) ||
      d.title.toLowerCase().includes(kw) ||
      d.linked_cases.some(tc => tc.code.toLowerCase().includes(kw) || tc.title.toLowerCase().includes(kw)) ||
      d.root_cause.toLowerCase().includes(kw)
    )
  })
})

// 与驾驶舱的未解决缺陷保持一致，待确认也计入上线风险。
const filteredDefects = computed(() => {
  const status = filterStatus.value
  if (!status) return matchingDefects.value
  return matchingDefects.value.filter(d => status === 'unresolved'
    ? d.status === 'pending_confirm' || d.status === 'open'
    : d.status === status)
})

const defectPage = ref(1)
const pageSize = ref(20)
const pageDefects = computed(() => {
  const start = (defectPage.value - 1) * pageSize.value
  return filteredDefects.value.slice(start, start + pageSize.value)
})
watch([filterOrigin, filterSeverity, filterType, filterStatus, filterKeyword, () => store.activeProjectId, () => store.activeVersionId], () => {
  defectPage.value = 1
  defectTable.value?.clearSelection()
  selectedDefects.value = []
})
watch(() => filteredDefects.value.length, count => {
  defectPage.value = Math.min(defectPage.value, Math.max(1, Math.ceil(count / pageSize.value)))
})

const statusCounts = computed(() => {
  const counts = { pending_confirm: 0, open: 0, closed: 0, rejected_fp: 0 }
  for (const d of matchingDefects.value) {
    if (d.status in counts) counts[d.status as keyof typeof counts] += 1
  }
  return counts
})

const narrow = useMedia('(max-width: 959px)')
const showTypeColumn = useMedia('(min-width: 1540px)')
const compactTable = useMedia('(max-width: 1339px)')
let latestList = 0
async function loadDefects() {
  const requestId = ++latestList
  if (!store.activeProjectId || !store.activeVersionId) {
    defects.value = []
    loading.value = false
    return
  }
  loading.value = true
  try {
    const res = await defectsApi.list(store.activeProjectId, store.activeVersionId, {
      severity: filterSeverity.value || undefined,
      defect_type: filterType.value || undefined,
    })
    if (requestId !== latestList) return
    defectTable.value?.clearSelection()
    selectedDefects.value = []
    defects.value = res.items || []
    if (res.defect_types?.length) {
      defectTypes.value = res.defect_types
    }
  } catch (err) {
    if (requestId !== latestList) return
    defects.value = []
    ElMessage.error(err instanceof Error ? err.message : '加载缺陷列表失败')
  } finally {
    if (requestId === latestList) loading.value = false
  }
}

let metaRequest = 0
async function loadMeta() {
  const request = ++metaRequest
  if (!store.activeProjectId || !store.activeVersionId) return
  try {
    const [reqs, tcs] = await Promise.all([
      requirementsApi.list(store.activeProjectId, store.activeVersionId),
      testCasesApi.index(store.activeProjectId, store.activeVersionId),
    ])
    if (request !== metaRequest) return
    requirements.value = reqs
    cases.value = tcs
  } catch {
    // 忽略
  }
}

watch(
  () => route.query.status,
  (st) => {
    filterStatus.value = typeof st === 'string' && (st === 'unresolved' || Object.hasOwn(statusCounts.value, st)) ? st : ''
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
  row: DefectListItem,
  status: DefectStatus,
  recordPattern = false,
  reviewNote = '',
  closeReason = ''
) {
  if (!store.activeProjectId || !store.activeVersionId) return
  // 未通过复测只能例外关闭，已有评审说明可作为原因，避免重复要求用户填写。
  let effectiveCloseReason = (closeReason || reviewNote || '').trim()
  if (status === 'closed' && row.verification_status !== 'verified' && !effectiveCloseReason) {
    try {
      const promptRes = await ElMessageBox.prompt(
        '还没有通过复测。要直接关闭这条缺陷，请填写原因：',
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
      ElMessage.success(`缺陷 ${row.code} 已加入历史避坑库`)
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
const detailBody = ref<HTMLElement>()
const activeDefect = ref<DefectItem | null>(null)
const activeOrigin = computed(() => defectOrigin(activeDefect.value?.source_kind || ''))
const drawerReviewNote = ref('')
const drawerCloseReason = ref('')
const drawerRecordPattern = ref(false)
const observationsLoading = ref(false)
const observations = ref<DefectObservationItem[]>([])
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
let evidenceRequest = 0

async function loadVerifications(defectId: string) {
  if (!store.activeProjectId || !store.activeVersionId) return
  verificationsLoading.value = true
  try {
    const res = await defectsApi.verifications(store.activeProjectId, store.activeVersionId, defectId)
    if (activeDefect.value?.id !== defectId) return
    verifications.value = res.items || []
  } catch {
    if (activeDefect.value?.id !== defectId) return
    verifications.value = []
  } finally {
    if (activeDefect.value?.id === defectId) verificationsLoading.value = false
  }
}

async function loadEvidenceSummary(defectId: string) {
  if (!store.activeProjectId || !store.activeVersionId) return
  const request = ++evidenceRequest
  evidenceLoading.value = true
  try {
    const summary = await defectsApi.evidenceSummary(store.activeProjectId, store.activeVersionId, defectId)
    if (request === evidenceRequest && activeDefect.value?.id === defectId) evidenceSummary.value = summary
  } catch {
    if (request === evidenceRequest && activeDefect.value?.id === defectId) evidenceSummary.value = null
  } finally {
    if (request === evidenceRequest) evidenceLoading.value = false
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
    if (activeDefect.value?.id !== res.defect.id) {
      await loadDefects()
      return
    }
    activeDefect.value = res.defect
    verifyDialog.value = false
    await Promise.all([loadDefects(), loadVerifications(res.defect.id)])
    if (res.status === 'blocked') {
      ElMessage.warning(res.verification.summary || '主复测用例缺少可执行脚本，复测受阻（未关单）')
    } else {
      ElMessage.success(`已验证修复结果任务（构建 ${verifyForm.fix_build_id.trim()}）`)
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '验证修复结果失败')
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
    ElMessage.success(`已启动独立复现任务（运行编号 ${res.run_id.slice(0, 8)}）`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '无法在独立环境中启动复现任务')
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
    if (activeDefect.value?.id !== defectId) return
    observations.value = res.items || []
  } catch {
    if (activeDefect.value?.id !== defectId) return
    observations.value = []
  } finally {
    if (activeDefect.value?.id === defectId) observationsLoading.value = false
  }
}

function handleRowClick(row: DefectListItem, column: { type: string; columnKey?: string }) {
  if (column.type !== 'selection' && column.columnKey !== 'actions') void openDetail(row)
}

let detailRequest = 0
async function openDetail(item: DefectListItem, refresh = false) {
  const token = ++detailRequest
  if (!store.activeProjectId || !store.activeVersionId) return
  let row: DefectItem
  try {
    row = await defectsApi.detail(store.activeProjectId, store.activeVersionId, item.id)
  } catch (err) {
    if (token === detailRequest) ElMessage.error(err instanceof Error ? err.message : '加载缺陷详情失败')
    return
  }
  if (token !== detailRequest) return
  activeDefect.value = row
  // 列表同步时保留正在填写的评审意见、证据页签和阅读位置。
  if (refresh) {
    void loadEvidenceSummary(row.id)
    return
  }
  detailBody.value?.scrollIntoView({ block: 'start' })
  observations.value = []
  verifications.value = []
  evidenceSummary.value = null
  drawerReviewNote.value = row.review_note || ''
  drawerCloseReason.value = row.close_reason || ''
  drawerRecordPattern.value = false
  detailDrawer.value = true
  void Promise.all([loadObservations(row.id), loadVerifications(row.id), loadEvidenceSummary(row.id)])
}

watch([() => store.activeProjectId, () => store.activeVersionId], () => {
  detailRequest++
  activeDefect.value = null
  detailDrawer.value = false
  verifyDialog.value = false
  requirements.value = []
  cases.value = []
  defects.value = []
})

watch(detailDrawer, open => {
  if (!open) detailRequest++
})

watch(defects, rows => {
  if (!detailDrawer.value) return
  const current = rows.find(row => row.id === activeDefect.value?.id)
  if (current) {
    if (current.updated_at !== activeDefect.value?.updated_at) void openDetail(current, true)
  } else {
    detailDrawer.value = false
  }
})

async function openRelatedDefect(relatedId: string) {
  const found = defects.value.find((d) => d.id === relatedId)
  if (found) {
    // 相关缺陷可能位于其他分页，按筛选后的顺序定位，等表格换页完成再打开详情。
    const index = filteredDefects.value.findIndex(row => row.id === relatedId)
    if (index >= 0) {
      defectPage.value = Math.floor(index / pageSize.value) + 1
      await nextTick()
    }
    if (defects.value.includes(found)) void openDetail(found)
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
    if (activeDefect.value?.id !== res.source_defect.id) {
      await loadDefects()
      return
    }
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
    if (activeDefect.value?.id !== res.source_defect.id) {
      await loadDefects()
      return
    }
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

// ---- 录入缺陷弹窗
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
    <WorkspacePanel
      title="缺陷中心"
      :icon="Bug"
      refresh-label="刷新缺陷"
      @refresh="loadDefects"
    >
      <template #actions>
        <el-button :icon="Download" :disabled="!defects.length" @click="openExportDialog">
          导出
        </el-button>
        <el-button type="primary" :icon="Plus" :disabled="!store.canWriteVersion" @click="openCreateDialog">
          录入缺陷
        </el-button>
      </template>
      <VersionWriteHint action="录入缺陷" />

      <!-- 状态筛选 -->
      <div class="status-bar" role="group" aria-label="按缺陷状态快速筛选">
        <button
          type="button"
          class="stat-chip"
          :class="{ active: filterStatus === '' }"
          :aria-pressed="filterStatus === ''"
          @click="filterStatus = ''"
        >
          <span>全部缺陷</span>
          <strong class="num">{{ matchingDefects.length }}</strong>
        </button>
        <el-tooltip content="包含待确认和已确认未修复的缺陷，与概览统计一致" :trigger="['hover', 'focus']" :show-after="300">
          <button type="button" class="stat-chip" :class="{ active: filterStatus === 'unresolved' }"
            :aria-pressed="filterStatus === 'unresolved'" @click="filterStatus = 'unresolved'">
            <span>未解决</span>
            <strong class="num">{{ statusCounts.pending_confirm + statusCounts.open }}</strong>
          </button>
        </el-tooltip>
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
    </WorkspacePanel>

    <section class="panel defect-list">
      <div class="filter-group">
        <el-radio-group v-model="filterOrigin" aria-label="缺陷来源">
          <el-radio-button value="all">全部来源</el-radio-button>
          <el-radio-button value="manual">{{ origins.manual.label }}</el-radio-button>
          <el-radio-button value="ai">{{ origins.ai.label }}</el-radio-button>
        </el-radio-group>
        <el-input v-model="filterKeyword" :prefix-icon="Search" clearable placeholder="搜索缺陷编号、标题、关联用例或根因" style="flex: 1; min-width: 220px" />
        <el-select v-model="filterSeverity" clearable placeholder="缺陷级别" style="width: 110px">
          <el-option label="致命" value="critical" />
          <el-option label="严重" value="major" />
          <el-option label="一般" value="minor" />
          <el-option label="提示" value="trivial" />
        </el-select>
        <el-select v-model="filterType" clearable placeholder="缺陷类型" style="width: 168px">
          <el-option v-for="t in defectTypes" :key="t" :label="t" :value="t" />
        </el-select>
      </div>
      <div v-if="hasActiveFilters" class="filter-meta">
        <span class="num">显示 {{ filteredDefects.length }} / 共 {{ defects.length }} 条</span>
        <el-button v-if="hasActiveFilters" text type="primary" size="small" @click="resetFilters">重置筛选</el-button>
      </div>
      <el-table
        v-loading="loading"
        class="clickable-table"
        ref="defectTable"
        :data="pageDefects"
        row-key="id"
        @selection-change="(rows: DefectListItem[]) => (selectedDefects = rows)"
        @row-click="handleRowClick"
      >
        <el-table-column type="selection" :reserve-selection="true" width="44" />
        <template #empty>
          <el-empty
            :description="hasActiveFilters ? '当前筛选条件下没有匹配的缺陷记录' : '当前版本暂无缺陷记录'"
            :image-size="64"
          >
            <div class="empty-action-wrap">
              <el-button v-if="hasActiveFilters" size="small" @click="resetFilters">重置筛选条件</el-button>
            </div>
          </el-empty>
        </template>
        <el-table-column label="缺陷编号" width="98">
          <template #default="{ row }"><span class="mono">{{ row.code }}</span></template>
        </el-table-column>
        <el-table-column label="缺陷标题" min-width="194">
          <template #default="{ row }">
            <button type="button" class="issue-title" :title="row.title" @click.stop="openDetail(row)">
              {{ row.title }}
            </button>
          </template>
        </el-table-column>
        <el-table-column label="缺陷来源" width="104">
          <template #default="{ row }">
            <span class="origin" :class="defectOrigin(row.source_kind)" :title="DEFECT_SOURCE_LABELS[row.source_kind] || row.source_kind">
              <component :is="origins[defectOrigin(row.source_kind)].icon" :size="15" aria-hidden="true" />
              {{ origins[defectOrigin(row.source_kind)].label }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="关联测试用例" width="170">
          <template #default="{ row }">
            <div v-if="row.linked_cases.length" class="case-cell">
              <router-link
                class="case-link"
                :to="{ path: '/test-cases', query: { case: row.linked_cases[0].test_case_id } }"
                :title="row.linked_cases[0].code + ' ' + row.linked_cases[0].title"
                @click.stop
              >
                <span class="mono">{{ row.linked_cases[0].code }}</span>
                <span class="case-title">{{ row.linked_cases[0].title }}</span>
              </router-link>
              <el-button
                v-if="row.linked_cases.length > 1"
                link type="primary"
                :aria-label="`查看全部 ${row.linked_cases.length} 条关联测试用例`"
                @click.stop="openDetail(row)"
              >+{{ row.linked_cases.length - 1 }}</el-button>
            </div>
            <span v-else class="muted-note">未关联</span>
          </template>
        </el-table-column>
        <el-table-column label="级别" width="76">
          <template #default="{ row }">
            <span class="status-pill" :class="SEVERITY_MAP[row.severity]?.pill || 'pill-muted'">
              {{ SEVERITY_MAP[row.severity]?.label || row.severity }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <span class="status-pill" :class="DEFECT_STATUS_MAP[row.status]?.pill || 'pill-muted'">
              {{ DEFECT_STATUS_MAP[row.status]?.label || row.status }}
            </span>
          </template>
        </el-table-column>
        <el-table-column v-if="showTypeColumn" prop="defect_type" label="缺陷类型" width="150" show-overflow-tooltip />
        <el-table-column label="创建时间" :width="compactTable ? 106 : 158">
          <template #default="{ row }"><span class="num created-at">{{ formatTime(row.created_at) }}</span></template>
        </el-table-column>
        <el-table-column label="操作" column-key="actions" width="92" align="center" fixed="right">
          <template #default="{ row }">
            <el-button type="primary" link @click.stop="openDetail(row)">详情</el-button>
            <el-dropdown v-if="store.canEdit" trigger="click">
              <el-button :icon="Ellipsis" aria-label="快捷操作" link :loading="patchingId === row.id" @click.stop />
              <template #dropdown>
                <el-dropdown-menu>
                  <el-dropdown-item v-if="row.status === 'pending_confirm'" @click="transitionDefect(row,'open')">确认未修复</el-dropdown-item>
                  <el-dropdown-item v-if="row.status !== 'closed'" @click="transitionDefect(row,'closed')">标记关闭</el-dropdown-item>
                  <el-dropdown-item v-if="['pending_confirm','open'].includes(row.status)" @click="transitionDefect(row,'rejected_fp')">驳回误报</el-dropdown-item>
                  <el-dropdown-item v-if="['open','closed'].includes(row.status)" :icon="Collection" @click="transitionDefect(row,row.status,true)">收入避坑库</el-dropdown-item>
                </el-dropdown-menu>
              </template>
            </el-dropdown>
          </template>
        </el-table-column>
      </el-table>
      <el-pagination v-if="filteredDefects.length > 10" v-model:current-page="defectPage" v-model:page-size="pageSize"
        :total="filteredDefects.length" :pager-count="narrow ? 5 : 7" :page-sizes="[10, 20, 50, 100]"
        :layout="narrow ? 'prev, pager, next, total' : 'total, sizes, ->, prev, pager, next'" />
    </section>

    <el-drawer v-model="detailDrawer" title="缺陷详情" size="min(1060px, 92vw)" destroy-on-close>
      <div v-if="activeDefect" ref="detailBody" class="defect-drawer-body">
        <div class="defect-head">
          <div class="defect-tags">
            <strong class="mono">{{ activeDefect.code }}</strong>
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
          </div>
          <h2 class="defect-title">{{ activeDefect.title }}</h2>
          <div class="defect-meta num">
            来源：{{ origins[activeOrigin].label }}<template v-if="activeOrigin === 'ai'">（{{ DEFECT_SOURCE_LABELS[activeDefect.source_kind] }}）</template>
            · 复现次数：{{
              activeDefect.repro_count
            }}/{{ activeDefect.repro_total || 1 }} · 创建于 {{ formatTime(activeDefect.created_at) }}
            <template v-if="activeDefect.build_id"> · 构建 {{ activeDefect.build_id }}</template>
            <template v-if="activeDefect.fix_build_id"> · 修复构建 {{ activeDefect.fix_build_id }}</template>
            <template v-if="activeDefect.verified_build_id"> · 验证通过 {{ activeDefect.verified_build_id }}</template>
            <template v-if="(activeDefect.reopen_count || 0) > 0"> · 重开 {{ activeDefect.reopen_count }} 次</template>
            <template v-if="activeDefect.fingerprint"> · 问题标识 {{ activeDefect.fingerprint.slice(0, 12) }}</template>
          </div>
          <div class="case-list">
            <span class="case-label"><el-icon><Link /></el-icon>关联测试用例</span>
            <div v-if="activeDefect.linked_cases.length">
              <router-link
                v-for="tc in activeDefect.linked_cases"
                :key="tc.test_case_id"
                class="case-link"
                :to="{ path: '/test-cases', query: { case: tc.test_case_id } }"
              >
                <span class="mono">{{ tc.code }}</span>
                <span>{{ tc.title }}</span>
              </router-link>
            </div>
            <span v-else>未关联</span>
          </div>
          <div
            v-if="activeDefect.related_defects && activeDefect.related_defects.length"
            style="display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; align-items: center; font-size: 12px"
          >
            <span style="color: var(--warning); font-weight: 500">可能相关缺陷：</span>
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

        <div v-if="store.canEdit" class="filter-group verify-actions">
          <el-button :icon="Refresh" :loading="reproducing" @click="handleReproduceDefect">独立复现</el-button>
          <el-button type="primary" :icon="VideoPlay" @click="openVerifyDialog">验证修复结果</el-button>
        </div>
        <div class="compare-grid">
          <div class="compare-card">
            <div class="section-cap"><CircleCheck :size="18" /> 预期结果</div>
            <MarkdownViewer v-if="activeOrigin === 'ai'" ai :content="activeDefect.expected || '未填写'" />
            <div v-else class="section-text">{{ activeDefect.expected || '未填写' }}</div>
          </div>
          <div class="compare-card compare-actual">
            <div class="section-cap"><TriangleAlert :size="18" /> 实际结果</div>
            <MarkdownViewer v-if="activeOrigin === 'ai'" ai :content="activeDefect.actual || '未填写'" />
            <div v-else class="section-text">{{ activeDefect.actual || '未填写' }}</div>
          </div>
        </div>

        <div v-if="activeOrigin === 'ai'" class="assistant-note">
          <div>
            <div class="section-cap">AI 原因分析 <span>推测</span></div>
            <MarkdownViewer ai :content="activeDefect.root_cause || '暂无原因分析'" />
          </div>
        </div>
        <div v-else class="sub-box">
          <div class="section-cap">根因分析</div>
          <div class="section-text">{{ activeDefect.root_cause || '未填写' }}</div>
        </div>
        <!-- AQA-08 / AQA-20 可视化证据与离线 Trace 查看 -->
        <div class="sub-box" v-loading="evidenceLoading">
          <DefectEvidence
            v-if="evidenceSummary"
            :key="activeDefect.id"
            :summary="evidenceSummary"
            :raw="activeDefect.evidence"
          />
          <div v-else class="muted-note">
            {{ evidenceLoading ? '正在加载现场证据…' : '现场证据加载失败' }}
            <el-button v-if="!evidenceLoading" link type="primary" @click="loadEvidenceSummary(activeDefect.id)">重试</el-button>
          </div>
        </div>

        <!-- AQA-08 首屏证据摘要卡 -->
        <div v-if="evidenceSummary" class="sub-box" style="background: var(--bg-subtle)">
          <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px">
            <div class="section-cap">失败证据摘要</div>
            <el-tag v-if="activeOrigin === 'ai'" size="small" type="warning" effect="plain">AI 分析仅供参考，请以证据为准</el-tag>
          </div>
          <div v-if="evidenceSummary.first_failed_assertion" style="margin-top: 6px; font-size: 12px">
            <strong>第一个未通过的检查项：</strong>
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

        <div class="sub-box">
          <div class="section-cap">复现步骤</div>
          <ol v-if="activeDefect.steps?.length" class="steps-ol">
            <li v-for="(s, i) in activeDefect.steps" :key="i">
              <MarkdownViewer v-if="activeOrigin === 'ai'" ai inline :content="s" />
              <template v-else>{{ s }}</template>
            </li>
          </ol>
          <div v-else class="muted-note">暂无复现步骤</div>
        </div>

        <!-- AQA-07 修复复测历史 -->
        <div class="sub-box" v-loading="verificationsLoading">
          <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px">
            <div class="section-cap" style="margin-bottom: 0">修复复测记录（{{ verifications.length }} 条）</div>
          </div>
          <el-table v-if="verifications.length" :data="verifications" size="small" border>
            <el-table-column label="验证结论" width="116" align="center">
              <template #default="{ row }">
                <el-tag size="small" :type="row.status === 'passed' ? 'success' : row.status === 'failed' ? 'danger' : row.status === 'blocked' ? 'warning' : 'primary'">
                  {{ verificationLabels[row.status] || row.status }}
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
            <div v-if="store.canEdit && observations.length > 1" style="display: flex; gap: 6px; align-items: center">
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
            <el-table-column v-if="store.canEdit" type="selection" width="38" />
            <el-table-column label="结果" width="98" align="center">
              <template #default="{ row }">
                <span class="status-pill" :class="OBSERVATION_OUTCOME_MAP[row.outcome]?.pill || 'pill-muted'">
                  {{ OBSERVATION_OUTCOME_MAP[row.outcome]?.label || row.outcome }}
                </span>
              </template>
            </el-table-column>
            <el-table-column label="检查项 / 标记" min-width="150">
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

        <div v-if="store.canEdit" class="sub-box">
          <div class="section-cap">确认缺陷和更新状态</div>
          <el-input v-model="drawerReviewNote" type="textarea" :rows="2" placeholder="可选：填写确认说明、修复验证备注或误报原因" style="margin-top: 8px" />
          <el-input
            v-if="activeDefect.verification_status !== 'verified' && activeDefect.status !== 'closed'"
            v-model="drawerCloseReason"
            placeholder="如果缺陷尚未通过复测，直接关闭时必须说明原因。"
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
              确认未修复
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

    <!-- 录入缺陷弹窗 -->
    <el-dialog v-model="createDialog" title="录入缺陷" width="var(--dialog-form)" destroy-on-close>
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

    <!-- 自定义导出 弹窗 -->
    <el-dialog v-model="exportDialog" title="自定义批量导出缺陷（xlsx）" width="var(--dialog-wide)" destroy-on-close>
      <div class="callout-box callout-info" style="margin-bottom: 14px">
        默认按标准模板导出缺陷归属、模块、环境、严重程度、出现概率、发现时间、问题描述、发现者、修复负责人和处理结果。需要其他信息时，可勾选附加字段。
      </div>
      <el-form label-position="top">
        <el-form-item label="导出范围">
          <el-radio-group v-model="exportScope" class="scope-options">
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

    <!-- AQA-07 验证修复结果弹窗 -->
    <el-dialog v-model="verifyDialog" title="发起缺陷修复复测" width="var(--dialog-compact)" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="修复构建标识 / Commit（fix_build_id）" required>
          <el-input v-model="verifyForm.fix_build_id" placeholder="例如 build-102-fix-9a1b2c" />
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
.status-bar { display: flex; gap: 24px; overflow-x: auto; border-bottom: 1px solid var(--border); }
.stat-chip { display: flex; gap: 6px; align-items: center; white-space: nowrap; padding: 9px 2px; border: 0; border-bottom: 2px solid transparent; background: transparent; font: inherit; color: var(--text-muted); cursor: pointer; }
.stat-chip:hover { color: var(--primary-hover); }
.stat-chip.active { color: var(--primary); border-bottom-color: var(--primary); font-weight: 600; }
.defect-list { border: 0; padding: 0; }
.defect-list .filter-group { margin-bottom: 12px; }
.filter-meta { margin-bottom: 6px; }
.defect-list :deep(.el-dropdown) { vertical-align: middle; margin-left: 8px; }
.issue-title {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  padding: 0;
  border: none;
  background: transparent;
  cursor: pointer;
  text-align: left;
  color: var(--text-strong);
  font: inherit;
  font-weight: 600;
  overflow-wrap: anywhere;
}
.issue-title:hover { color: var(--primary-hover); text-decoration: underline; }
.created-at { font-size: 13px; color: var(--text-muted); }
.origin { display: inline-flex; align-items: center; gap: 5px; font-size: 13px; font-weight: 500; vertical-align: middle; }
.case-cell, .case-label { display: flex; align-items: center; gap: 6px; }
.case-cell .case-link { display: grid; min-width: 0; line-height: 20px; }
.case-cell .case-link span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.case-link { color: var(--primary); font-size: 13px; text-decoration: none; }
.case-link .mono { font-weight: 600; }
.case-link:hover { text-decoration: underline; }
.case-title { color: var(--text-muted); font-size: 12px; }
.case-list { display: flex; gap: 14px; margin-top: 12px; font-size: 13px; line-height: 22px; color: var(--text-muted); }
.case-label { flex: none; align-self: flex-start; }
.case-list .case-link { display: flex; gap: 8px; }
.case-list .case-link + .case-link { margin-top: 4px; }
.case-list .mono { flex: none; max-width: 42%; }
.origin.manual { color: var(--primary); }
.origin.ai { color: var(--lavender-ink); }
.assistant-note { background: var(--bg-subtle); border-radius: var(--radius-md); padding: 12px 16px; }
.assistant-note > div { min-width: 0; }
.assistant-note .md-prose, .compare-card .md-prose { margin-top: 6px; }
.assistant-note span { color: var(--lavender-ink); font-size: 12px; }
.verify-actions { justify-content: flex-end; }
@media (max-width: 600px) {
  .defect-list { padding: 8px; }
  .defect-list .filter-group { gap: 6px; }
  .defect-list .filter-group .el-button { padding: 8px; }
  .defect-list :deep(.cell) { padding-inline: 5px; }
  .defect-drawer-body :deep(.el-checkbox__label) { white-space: normal; }
}

.defect-drawer-body {
  overflow-wrap: anywhere;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.defect-head {
  padding-bottom: 12px;
  border-bottom: 1px solid var(--border-subtle);
}

.defect-title {
  margin: 10px 0;
  font-size: 22px;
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
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 360px), 1fr));
  gap: 12px;
}

.compare-card,
.sub-box {
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-surface);
}

.compare-card { min-width: 0; background: var(--bg-subtle); border: none; overflow-wrap: anywhere; }
.compare-card svg { color: var(--success); vertical-align: middle; }
.compare-actual { background: var(--danger-soft); }
.compare-actual svg { color: var(--danger); }
.section-cap { font-size: 15px; font-weight: 650; color: var(--text-strong); }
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

.drawer-actions {
  display: flex;
  gap: 8px;
  margin-top: 12px;
  flex-wrap: wrap;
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

</style>

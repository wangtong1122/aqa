<script setup lang="ts">
import CaseMaterials from "@/components/CaseMaterials.vue"
import { computed, nextTick, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import type { TableInstance, UploadUserFile } from 'element-plus'
import {
  Check,
  Cpu,
  Delete,
  DocumentChecked,
  Download,
  Edit,
  Finished,
  List,
  MagicStick,
  Plus,
  Refresh,
  Search,
  Upload,
  UploadFilled,
  VideoPlay,
  WarningFilled,
} from '@element-plus/icons-vue'
import { modelsApi, projectsApi, requirementsApi, rulesApi, runsApi, testCasesApi } from '@/api'
import type { ExportColumnOption, TestCasePayload } from '@/api'
import { ApiError } from '@/api/client'
import { useAppStore } from '@/stores/app'
import type {
  AppSurface,
  BusinessRule,
  CaseDimension,
  CaseExpectation,
  CaseImportGenerationMode,
  CasePriority,
  ChecklistItemDef,
  LegacyCaseImportPreviewResp,
  LegacyCasePreviewItem,
  ProjectAccount,
  RequirementItem,
  ReviewChecklist,
  TestCaseItem,
  TestReviewRecord,
  TestRunDetail,
  TestRunSummary,
} from '@/types/api'
import {
  CASE_STATUS_MAP,
  DIAGNOSIS_LABELS,
  DIMENSION_LABELS,
  DIMENSION_OPTIONS,
  PRIORITY_OPTIONS,
  SCRIPT_VERIFICATION_MAP,
  formatTime,
} from '@/utils/labels'
import RunDetailDrawer from '@/components/RunDetailDrawer.vue'
import PageTaskWorkbench from '@/components/PageTaskWorkbench.vue'

const route = useRoute()
const store = useAppStore()
const taskWorkbenchRef = ref<InstanceType<typeof PageTaskWorkbench> | null>(null)

function onTaskDone() {
  void loadMeta()
  void loadCases()
  void loadReviews()
}

function onTaskProgress() {
  void loadMeta()
  void loadCases()
}

const loading = ref(false)
const cases = ref<TestCaseItem[]>([])
const requirements = ref<RequirementItem[]>([])
const checklists = ref<ReviewChecklist[]>([])
const reviews = ref<TestReviewRecord[]>([])
const rules = ref<BusinessRule[]>([])
const surfaces = ref<AppSurface[]>([])
const accounts = ref<ProjectAccount[]>([])
const recentRuns = ref<TestRunSummary[]>([])

// 筛选条件
const filterReq = ref('')
const filterDimension = ref('')
const filterPriority = ref('')
const filterStatus = ref('')
const filterKeyword = ref('')
const selectedCases = ref<TestCaseItem[]>([])
const caseTableRef = ref<TableInstance | null>(null)

// ---- 自定义批量导出（xlsx）
const exportDialog = ref(false)
const exporting = ref(false)
const loadingExportOptions = ref(false)
const exportOptions = ref<ExportColumnOption[]>([])
const exportDefaultColumns = ref<string[]>([])
const exportColumns = ref<string[]>([])
const exportScope = ref<'selected' | 'filtered' | 'all'>('filtered')
const exportFilename = ref('')

const exportTargetCases = computed<TestCaseItem[]>(() => {
  if (exportScope.value === 'selected') return selectedCases.value
  if (exportScope.value === 'filtered') return filteredCases.value
  return cases.value
})

async function openExportDialog() {
  if (!cases.value.length) {
    ElMessage.warning('当前版本没有可导出的测试用例')
    return
  }
  exportScope.value = selectedCases.value.length ? 'selected' : 'filtered'
  exportFilename.value = `${store.activeVersion?.name || '测试用例'}-测试用例`
  exportDialog.value = true
  if (!exportOptions.value.length) {
    loadingExportOptions.value = true
    try {
      const res = await testCasesApi.exportOptions(store.activeProjectId, store.activeVersionId)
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
  const rows = exportTargetCases.value
  if (!rows.length) {
    ElMessage.warning('所选导出范围没有测试用例')
    return
  }
  exporting.value = true
  try {
    const rawName = exportFilename.value.trim() || `${store.activeVersion?.name || '测试用例'}-测试用例`
    const filename = rawName.toLowerCase().endsWith('.xlsx') ? rawName : `${rawName}.xlsx`
    await testCasesApi.exportXlsx(
      store.activeProjectId,
      store.activeVersionId,
      {
        case_ids: rows.map((c) => c.id),
        columns: exportColumns.value,
        filename,
      },
      filename
    )
    exportDialog.value = false
    ElMessage.success(`已导出 ${rows.length} 条测试用例（xlsx）`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '导出测试用例 xlsx 失败')
  } finally {
    exporting.value = false
  }
}

const hasActiveFilters = computed(() =>
  Boolean(filterReq.value || filterDimension.value || filterPriority.value || filterStatus.value || filterKeyword.value.trim())
)

function resetFilters() {
  filterReq.value = ''
  filterDimension.value = ''
  filterPriority.value = ''
  filterStatus.value = ''
  filterKeyword.value = ''
}

function clearCaseSelection() {
  caseTableRef.value?.clearSelection()
  selectedCases.value = []
}

const filteredCases = computed(() => {
  const kw = filterKeyword.value.trim().toLowerCase()
  if (!kw) return cases.value
  return cases.value.filter(
    (c) =>
      c.code.toLowerCase().includes(kw) ||
      c.title.toLowerCase().includes(kw) ||
      c.module.toLowerCase().includes(kw)
  )
})

const reqTitleMap = computed(() => {
  const m: Record<string, string> = {}
  for (const r of requirements.value) {
    m[r.id] = `${r.code} ${r.title}`
  }
  return m
})

async function loadMeta() {
  if (!store.activeProjectId || !store.activeVersionId) return
  try {
    const [reqs, cks, rls, proj, runs] = await Promise.all([
      requirementsApi.list(store.activeProjectId, store.activeVersionId),
      testCasesApi.listChecklists(store.activeProjectId),
      rulesApi.list(store.activeProjectId),
      projectsApi.get(store.activeProjectId),
      runsApi.list(store.activeProjectId, store.activeVersionId, 'requirement'),
    ])
    requirements.value = reqs
    checklists.value = cks
    rules.value = rls
    surfaces.value = proj.surfaces || []
    accounts.value = proj.accounts || []
    recentRuns.value = runs
  } catch {
    // 忽略局部元数据错误
  }
}

async function loadCases() {
  if (!store.activeProjectId || !store.activeVersionId) {
    cases.value = []
    return
  }
  loading.value = true
  try {
    cases.value = await testCasesApi.list(store.activeProjectId, store.activeVersionId, {
      requirement_id: filterReq.value || undefined,
      dimension: filterDimension.value || undefined,
      priority: filterPriority.value || undefined,
      status: filterStatus.value || undefined,
    })
    // 若 URL 指定了 ?case=<id>，自动打开抽屉
    if (typeof route.query.case === 'string' && route.query.case) {
      const target = cases.value.find((c) => c.id === route.query.case || c.code === route.query.case)
      if (target && (!drawerCase.value || drawerCase.value.id !== target.id)) {
        void openCaseDrawer(target)
      }
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '加载测试用例失败')
  } finally {
    loading.value = false
  }
}

watch(
  () => route.query,
  (q) => {
    if (typeof q.req === 'string') filterReq.value = q.req
    if (typeof q.status === 'string') filterStatus.value = q.status
  },
  { immediate: true }
)

watch(
  () => [store.activeProjectId, store.activeVersionId, store.lastCompletedSeq],
  () => {
    void loadMeta()
    void loadCases()
  },
  { immediate: true }
)

watch([filterReq, filterDimension, filterPriority, filterStatus], () => {
  void loadCases()
})

// ---- AI 生成用例（支持关联需求、纯文字描述测试目的，或完全留空由 AI 基于已有资料自主生成）
const genDialog = ref(false)
const generating = ref(false)
const availableModels = ref<string[]>([])
const genForm = reactive({
  requirement_id: '',
  custom_prompt: '',
  dimensions: ['functional', 'ux', 'unit', 'security', 'integration'] as CaseDimension[],
  target: 0,
  defer_review: false,
  model: '',
})

async function refreshAvailableModels() {
  try {
    const cfg = await modelsApi.get()
    availableModels.value = Object.keys(cfg.models || {})
  } catch {
    availableModels.value = []
  }
}

function openGenerateDialog() {
  genForm.requirement_id = filterReq.value || ''
  genForm.custom_prompt = ''
  genForm.dimensions = ['functional', 'ux', 'unit', 'security', 'integration']
  genForm.target = 0
  genForm.defer_review = false
  genForm.model = ''
  genDialog.value = true
  void refreshAvailableModels()
}

async function submitGenerate() {
  if (!store.activeProjectId || !store.activeVersionId) {
    ElMessage.warning('请先选择项目与版本')
    return
  }
  if (!genForm.dimensions.length) {
    ElMessage.warning('请至少选择一个测试维度')
    return
  }
  generating.value = true
  try {
    const res = await testCasesApi.generate(store.activeProjectId, store.activeVersionId, {
      requirement_id: genForm.requirement_id || null,
      custom_prompt: genForm.custom_prompt.trim(),
      dimensions: genForm.dimensions,
      target: genForm.target,
      defer_review: genForm.defer_review,
      model: genForm.model || null,
    })
    genDialog.value = false
    ElMessage.success(
      genForm.requirement_id
        ? '已开始按所选需求 AI 生成测试用例'
        : genForm.custom_prompt.trim()
          ? '已开始按您的文字描述结合已有资料 AI 生成测试用例'
          : '已开始由 AI 根据业务规则、知识库与代码库自主生成测试用例'
    )
    await taskWorkbenchRef.value?.watchTask(res.task_id)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '启动 AI 生成用例失败')
  } finally {
    generating.value = false
  }
}

// ---- 导入历史测试用例并由 AI 智能体生成本平台标准测试用例
const importDialog = ref(false)
const importUploadFiles = ref<UploadUserFile[]>([])
const importPreviewLoading = ref(false)
const importSubmitting = ref(false)
const importPreviewError = ref('')
const importPreviewData = ref<LegacyCaseImportPreviewResp | null>(null)
const importPreviewTableRef = ref<TableInstance | null>(null)
const selectedLegacyCases = ref<LegacyCasePreviewItem[]>([])
const importFilterKeyword = ref('')

const filteredImportPreviewCases = computed<LegacyCasePreviewItem[]>(() => {
  const all = importPreviewData.value?.cases_preview || []
  const kw = importFilterKeyword.value.trim().toLowerCase()
  if (!kw) return all
  const tokens = kw.split(/\s+/).filter(Boolean)
  return all.filter((item) => {
    const hay = [
      item.legacy_code,
      item.title,
      item.module,
      item.directory,
      item.req_code,
      item.req_title,
    ]
      .join(' ')
      .toLowerCase()
    return tokens.every((tok) => hay.includes(tok))
  })
})

const importGenForm = reactive({
  generation_mode: 'transform_and_enhance' as CaseImportGenerationMode,
  requirement_id: '',
  auto_match_requirements: true,
  save_to_knowledge: true,
  custom_prompt: '',
  dimensions: ['functional', 'ux', 'unit', 'security', 'integration'] as CaseDimension[],
  target: 15,
  model: '',
})

const IMPORT_MODE_OPTIONS: Array<{ value: CaseImportGenerationMode; label: string; desc: string }> = [
  {
    value: 'transform_and_enhance',
    label: '智能转化并补齐边界（推荐）',
    desc: '100% 保留导入用例测试意图，升级为本平台标准可执行结构，并针对所涉功能补齐高危逆向与越权边界。',
  },
  {
    value: 'strict_1to1',
    label: '严格逐条规范化转化',
    desc: '仅将所选历史用例逐条重写为本平台标准格式（对齐账号/端面/数据清理/可断言预期与溯源），不发散新场景。',
  },
  {
    value: 'expand_from_seeds',
    label: '作为种子全面扩写',
    desc: '以导入历史用例为领域种子，结合项目源码图谱、业务规则与需求全面扩展五维测试集。',
  },
]

let importPreviewTimer: number | null = null
let importPreviewSeq = 0

onBeforeUnmount(() => {
  if (importPreviewTimer !== null) {
    window.clearTimeout(importPreviewTimer)
    importPreviewTimer = null
  }
})

function recommendedImportTarget(mode: CaseImportGenerationMode, count: number): number {
  const n = Math.max(0, count)
  if (n === 0) return mode === 'expand_from_seeds' ? 20 : 15
  if (mode === 'strict_1to1') return Math.min(2500, Math.max(1, n))
  if (mode === 'expand_from_seeds') {
    const scaled = n > 60 ? Math.ceil(n * 1.5) : n * 2
    return Math.min(2500, Math.max(15, scaled))
  }
  const scaled = n > 60 ? Math.ceil(n * 1.15) : Math.ceil(n * 1.25)
  return Math.min(2500, Math.max(n, scaled))
}

function resetImportPreviewState() {
  importPreviewData.value = null
  importPreviewError.value = ''
  selectedLegacyCases.value = []
  importFilterKeyword.value = ''
}

function selectOnlyFilteredLegacyCases() {
  const tbl = importPreviewTableRef.value
  const filtered = filteredImportPreviewCases.value
  if (!tbl) return
  tbl.clearSelection()
  for (const row of filtered) {
    tbl.toggleRowSelection(row, true)
  }
}

function selectAllLegacyCases() {
  const tbl = importPreviewTableRef.value
  const all = importPreviewData.value?.cases_preview || []
  if (!tbl) return
  tbl.clearSelection()
  for (const row of all) {
    tbl.toggleRowSelection(row, true)
  }
}

function clearLegacyCaseSelection() {
  importPreviewTableRef.value?.clearSelection()
}

function openImportCasesDialog() {
  importUploadFiles.value = []
  resetImportPreviewState()
  importGenForm.generation_mode = 'transform_and_enhance'
  importGenForm.requirement_id = filterReq.value || ''
  importGenForm.auto_match_requirements = true
  importGenForm.save_to_knowledge = true
  importGenForm.custom_prompt = ''
  importGenForm.dimensions = ['functional', 'ux', 'unit', 'security', 'integration']
  importGenForm.target = 15
  importGenForm.model = ''
  importDialog.value = true
  void refreshAvailableModels()
}

function scheduleImportPreview() {
  if (importPreviewTimer !== null) {
    window.clearTimeout(importPreviewTimer)
  }
  importPreviewTimer = window.setTimeout(() => {
    importPreviewTimer = null
    void runImportPreview()
  }, 200)
}

function handleImportFileChange(_file: UploadUserFile, fileList: UploadUserFile[]) {
  importUploadFiles.value = fileList
  scheduleImportPreview()
}

function handleImportFileRemove(_file: UploadUserFile, fileList: UploadUserFile[]) {
  importUploadFiles.value = fileList
  if (!fileList.length) {
    importPreviewSeq += 1
    resetImportPreviewState()
    return
  }
  scheduleImportPreview()
}

async function runImportPreview() {
  if (!store.activeProjectId || !store.activeVersionId) return
  const rawFiles: File[] = importUploadFiles.value.flatMap((f) => (f.raw ? [f.raw] : []))
  if (!rawFiles.length) {
    resetImportPreviewState()
    return
  }
  const seq = ++importPreviewSeq
  importPreviewLoading.value = true
  importPreviewError.value = ''
  try {
    const resp = await testCasesApi.importPreview(store.activeProjectId, store.activeVersionId, rawFiles)
    if (seq !== importPreviewSeq) return
    importPreviewData.value = resp
    selectedLegacyCases.value = [...(resp.cases_preview || [])]
    importGenForm.target = recommendedImportTarget(importGenForm.generation_mode, resp.cases_preview.length)
    await nextTick()
    if (importPreviewTableRef.value && resp.cases_preview.length) {
      importPreviewTableRef.value.clearSelection()
      for (const row of resp.cases_preview) {
        importPreviewTableRef.value.toggleRowSelection(row, true)
      }
    }
  } catch (err) {
    if (seq !== importPreviewSeq) return
    resetImportPreviewState()
    importPreviewError.value = err instanceof Error ? err.message : '解析历史用例文件失败'
  } finally {
    if (seq === importPreviewSeq) {
      importPreviewLoading.value = false
    }
  }
}

watch(
  () => importGenForm.generation_mode,
  (mode) => {
    const cnt = selectedLegacyCases.value.length || importPreviewData.value?.total_cases || 0
    importGenForm.target = recommendedImportTarget(mode, cnt)
  }
)

function handleLegacySelectionChange(rows: LegacyCasePreviewItem[]) {
  selectedLegacyCases.value = rows
  if (importPreviewData.value?.total_cases) {
    importGenForm.target = recommendedImportTarget(importGenForm.generation_mode, rows.length)
  }
}

async function submitImportGenerate() {
  if (!store.activeProjectId || !store.activeVersionId) {
    ElMessage.warning('请先选择项目与版本')
    return
  }
  if (!importPreviewData.value?.batch_id) {
    ElMessage.warning('请先上传并解析历史测试用例文件')
    return
  }
  const hasStructured = importPreviewData.value.total_cases > 0
  if (hasStructured && !selectedLegacyCases.value.length && importPreviewData.value.unstructured_doc_count === 0) {
    ElMessage.warning('请至少勾选一条需要转化的历史测试用例')
    return
  }
  if (!importGenForm.dimensions.length) {
    ElMessage.warning('请至少选择一个覆盖维度')
    return
  }
  importSubmitting.value = true
  try {
    const allSelected =
      hasStructured && selectedLegacyCases.value.length === importPreviewData.value.cases_preview.length
    const res = await testCasesApi.importGenerate(store.activeProjectId, store.activeVersionId, {
      batch_id: importPreviewData.value.batch_id,
      selected_indices:
        hasStructured && !allSelected ? selectedLegacyCases.value.map((c) => c.index) : null,
      generation_mode: importGenForm.generation_mode,
      requirement_id: importGenForm.requirement_id || null,
      auto_match_requirements: !importGenForm.requirement_id && importGenForm.auto_match_requirements,
      save_to_knowledge: importGenForm.save_to_knowledge,
      custom_prompt: importGenForm.custom_prompt.trim(),
      dimensions: importGenForm.dimensions,
      target: importGenForm.target,
      model: importGenForm.model || null,
    })
    importDialog.value = false
    if (res.synced_requirements?.length) {
      await loadMeta()
    }
    const reqNote = res.synced_requirements?.length
      ? `（已自动关联 ${res.synced_requirements.length} 条版本需求）`
      : ''
    ElMessage.success(`已启动 AI 转化生成任务：共导入 ${res.imported_count} 条历史用例${reqNote}`)
    await taskWorkbenchRef.value?.watchTask(res.task_id)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '启动导入转化生成失败')
  } finally {
    importSubmitting.value = false
  }
}

// ---- 自定义评审清单抽屉
const checklistDrawer = ref(false)
const savingChecklist = ref(false)
const editingChecklistId = ref('')
const checklistForm = reactive({
  name: '',
  description: '',
  prompt_instructions: '',
  is_default: false,
  items: [] as ChecklistItemDef[],
})

function openChecklistDrawer() {
  checklistDrawer.value = true
  if (checklists.value.length) {
    selectChecklistToEdit(checklists.value[0])
  } else {
    startNewChecklist()
  }
}

function selectChecklistToEdit(ck: ReviewChecklist) {
  editingChecklistId.value = ck.id
  checklistForm.name = ck.name
  checklistForm.description = ck.description || ''
  checklistForm.prompt_instructions = ck.prompt_instructions || ''
  checklistForm.is_default = Boolean(ck.is_default)
  checklistForm.items = (ck.items || []).map((x) => ({ ...x }))
}

function startNewChecklist() {
  editingChecklistId.value = ''
  checklistForm.name = ''
  checklistForm.description = ''
  checklistForm.prompt_instructions = '请对照以下评审检查项与项目启用中的业务规则严格评审，输出阻断问题及可直接替换的修订建议。'
  checklistForm.is_default = false
  checklistForm.items = [
    { id: 'CK-1', title: '预期结果客观可判定', rule: '必须明确状态码、数值、字段及 key_values', severity: 'blocking', enabled: true },
  ]
}

function addChecklistItem() {
  checklistForm.items.push({
    id: `CK-${checklistForm.items.length + 1}`,
    title: '',
    rule: '',
    severity: 'blocking',
    enabled: true,
  })
}

function removeChecklistItem(idx: number) {
  checklistForm.items.splice(idx, 1)
}

async function saveChecklist() {
  if (!store.activeProjectId || !checklistForm.name.trim()) {
    ElMessage.warning('请填写评审清单名称')
    return
  }
  savingChecklist.value = true
  const payload = {
    name: checklistForm.name.trim(),
    description: checklistForm.description.trim(),
    prompt_instructions: checklistForm.prompt_instructions.trim(),
    is_default: checklistForm.is_default,
    items: checklistForm.items.filter((i) => i.title.trim()),
  }
  try {
    if (editingChecklistId.value) {
      await testCasesApi.updateChecklist(store.activeProjectId, editingChecklistId.value, payload)
    } else {
      await testCasesApi.createChecklist(store.activeProjectId, payload)
    }
    checklists.value = await testCasesApi.listChecklists(store.activeProjectId)
    ElMessage.success('评审清单已保存')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存评审清单失败')
  } finally {
    savingChecklist.value = false
  }
}

// ---- AI 用例评审 & 历史评审报告
const reviewDialog = ref(false)
const triggeringReview = ref(false)
const reviewForm = reactive({
  requirement_id: '',
  checklist_id: '',
  auto_fix: true,
  model: '',
})

const reviewHistoryDrawer = ref(false)
const loadingReviews = ref(false)

function openReviewDialog() {
  reviewForm.requirement_id = filterReq.value || ''
  reviewForm.checklist_id = checklists.value[0]?.id || ''
  reviewForm.auto_fix = true
  reviewForm.model = ''
  reviewDialog.value = true
  void refreshAvailableModels()
}

async function submitReview() {
  if (!store.activeProjectId || !store.activeVersionId) {
    ElMessage.warning('请先选择项目与版本')
    return
  }
  triggeringReview.value = true
  try {
    const res = await testCasesApi.review(store.activeProjectId, store.activeVersionId, {
      requirement_id: reviewForm.requirement_id || null,
      case_ids: !reviewForm.requirement_id && selectedCases.value.length ? selectedCases.value.map((c) => c.id) : undefined,
      checklist_id: reviewForm.checklist_id || null,
      auto_fix: reviewForm.auto_fix,
      model: reviewForm.model || null,
    })
    reviewDialog.value = false
    ElMessage.success('已开始 AI 辅助评审用例')
    await taskWorkbenchRef.value?.watchTask(res.task_id)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '触发评审失败')
  } finally {
    triggeringReview.value = false
  }
}

async function loadReviews() {
  if (!store.activeProjectId || !store.activeVersionId) return
  loadingReviews.value = true
  try {
    reviews.value = await testCasesApi.listReviews(
      store.activeProjectId,
      store.activeVersionId,
      filterReq.value || undefined
    )
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '加载评审记录失败')
  } finally {
    loadingReviews.value = false
  }
}

function openReviewHistory() {
  reviewHistoryDrawer.value = true
  void loadReviews()
}

function verdictPill(v?: string): string {
  if (v === 'pass') return 'pill-success'
  if (v === 'reject') return 'pill-danger'
  return 'pill-warning'
}

function verdictLabel(v?: string): string {
  if (v === 'pass') return '通过'
  if (v === 'reject') return '驳回'
  if (v === 'needs_revision') return '需修订'
  return v || '待定'
}

// ---- 评审通过并落库（锁定预期，P0/P1 自动入回归池）
const approving = ref(false)

async function handleApproveSelected() {
  if (!store.activeProjectId || !store.activeVersionId) return
  if (!selectedCases.value.length) {
    ElMessage.warning('请先勾选至少一条待评审测试用例')
    return
  }
  approving.value = true
  try {
    const res = await testCasesApi.approve(store.activeProjectId, store.activeVersionId, {
      case_ids: selectedCases.value.map((c) => c.id),
    })
    const regMsg = res.added_to_regression.length
      ? `；其中 ${res.added_to_regression.length} 条 P0/P1 用例已进入回归候选，P0 可在「核心回归测试」手动加入基线回归池`
      : ''
    ElMessage.success(`已锁定 ${res.approved.length} 条用例预期（SHA-256 防篡改）${regMsg}`)
    await loadCases()
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '审批落库失败')
  } finally {
    approving.value = false
  }
}

// ---- 生成可执行脚本
const generatingScripts = ref(false)

async function handleGenerateScripts() {
  if (!store.activeProjectId || !store.activeVersionId) return
  const ids = selectedCases.value.map((c) => c.id)
  if (!ids.length) {
    ElMessage.warning('请先勾选需要生成自动化脚本的用例')
    return
  }
  generatingScripts.value = true
  try {
    const res = await testCasesApi.generateScripts(store.activeProjectId, store.activeVersionId, {
      case_ids: ids,
      kind: 'executable',
    })
    ElMessage.success(`已开始生成自动化脚本（共 ${ids.length} 条用例）`)
    await taskWorkbenchRef.value?.watchTask(res.task_id)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '启动脚本生成失败')
  } finally {
    generatingScripts.value = false
  }
}

// ---- 执行所选用例或单/多需求批量执行
const runDialog = ref(false)
const triggeringRun = ref(false)
const runMode = ref<'selected' | 'requirements'>('selected')
const runReqIds = ref<string[]>([])
const runAutoDiagnose = ref(true)
const runDrawerOpen = ref(false)
const activeRunId = ref('')

function openRunDialog() {
  runMode.value = selectedCases.value.length ? 'selected' : 'requirements'
  runReqIds.value = filterReq.value ? [filterReq.value] : requirements.value.slice(0, 1).map((r) => r.id)
  runAutoDiagnose.value = true
  runDialog.value = true
}

async function submitRun() {
  if (!store.activeProjectId || !store.activeVersionId) return
  const payload: {
    kind: 'requirement'
    requirement_ids?: string[]
    case_ids?: string[]
    auto_diagnose: boolean
  } = {
    kind: 'requirement',
    auto_diagnose: runAutoDiagnose.value,
  }
  if (runMode.value === 'selected') {
    if (!selectedCases.value.length) {
      ElMessage.warning('当前未勾选任何用例，请勾选或切换为按需求批量执行')
      return
    }
    payload.case_ids = selectedCases.value.map((c) => c.id)
  } else {
    payload.requirement_ids = runReqIds.value
  }
  triggeringRun.value = true
  try {
    const res = await runsApi.trigger(store.activeProjectId, store.activeVersionId, payload)
    runDialog.value = false
    ElMessage.success(`已开始执行测试（共 ${res.case_count} 条用例）`)
    await taskWorkbenchRef.value?.watchTask(res.task_id)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '启动执行失败')
  } finally {
    triggeringRun.value = false
  }
}

// ---- 手动新建用例 & 用例详情/脚本/执行记录抽屉
const caseDrawerOpen = ref(false)
const caseDrawerTab = ref('edit')
const isNewCase = ref(false)
const drawerCase = ref<TestCaseItem | null>(null)
const savingCase = ref(false)

const caseForm = reactive({
  requirement_id: '' as string | null,
  title: '',
  module: '',
  dimension: 'functional' as CaseDimension,
  priority: 'P1' as CasePriority,
  kinds: ['api'] as string[],
  surfaces: [] as string[],
  actor: '',
  preconditions_text: '',
  setup_steps_text: '',
  steps_text: '',
  teardown_steps_text: '',
  expectations: [] as Array<{ id: string; check: string; text: string; key_values_text: string }>,
  rule_ids: [] as string[],
  rationale: '',
  regression_kind: 'api' as 'api' | 'ui',
})

// 脚本编辑与断言守卫错误
const scriptForm = reactive({
  filename: '',
  kind: 'executable' as 'executable' | 'regression_api',
  source_code: '',
  change_reason: '手动修订脚本',
})
const savingScript = ref(false)
const guardErrors = ref<string[]>([])

// 当前用例近期执行记录
const caseRunHistory = ref<Array<{ run_id: string; started_at: string; result: TestRunDetail['results'][number] }>>([])
const loadingCaseRuns = ref(false)

function openNewCaseDrawer() {
  isNewCase.value = true
  drawerCase.value = null
  caseDrawerTab.value = 'edit'
  caseForm.requirement_id = filterReq.value || requirements.value[0]?.id || null
  caseForm.title = ''
  caseForm.module = ''
  caseForm.dimension = 'functional'
  caseForm.priority = 'P1'
  caseForm.kinds = ['api']
  caseForm.surfaces = surfaces.value.length ? [surfaces.value[0].code] : []
  caseForm.actor = accounts.value[0]?.alias || ''
  caseForm.preconditions_text = ''
  caseForm.setup_steps_text = ''
  caseForm.steps_text = ''
  caseForm.teardown_steps_text = ''
  caseForm.expectations = [{ id: 'E1', check: 'api', text: '', key_values_text: '' }]
  caseForm.rule_ids = []
  caseForm.rationale = ''
  caseForm.regression_kind = 'api'
  guardErrors.value = []
  caseDrawerOpen.value = true
}

async function openCaseDrawer(row: TestCaseItem) {
  isNewCase.value = false
  drawerCase.value = row
  caseDrawerTab.value = 'edit'
  caseForm.requirement_id = row.requirement_id
  caseForm.title = row.title
  caseForm.module = row.module
  caseForm.dimension = row.dimension
  caseForm.priority = row.priority
  caseForm.kinds = [...(row.kinds || ['api'])]
  caseForm.surfaces = [...(row.surfaces || [])]
  caseForm.actor = row.actor || ''
  caseForm.preconditions_text = (row.preconditions || []).join('\n')
  caseForm.setup_steps_text = (row.setup_steps || []).join('\n')
  caseForm.steps_text = (row.steps || []).join('\n')
  caseForm.teardown_steps_text = (row.teardown_steps || []).join('\n')
  caseForm.expectations = (row.expectations || []).map((e) => ({
    id: e.id || 'E1',
    check: e.check || 'api',
    text: e.text || '',
    key_values_text: (e.key_values || []).join(', '),
  }))
  if (!caseForm.expectations.length) {
    caseForm.expectations = [{ id: 'E1', check: 'api', text: '', key_values_text: '' }]
  }
  caseForm.rule_ids = [...(row.rule_ids || [])]
  caseForm.rationale = row.rationale || ''
  caseForm.regression_kind = row.regression_kind || 'api'

  scriptForm.filename = row.latest_script?.filename || `test_${row.code.toLowerCase().replace(/[^a-z0-9]+/g, '_')}.py`
  scriptForm.kind = row.latest_script?.kind || (row.baseline_regression || row.in_regression ? 'regression_api' : 'executable')
  scriptForm.source_code = row.latest_script?.source_code || ''
  scriptForm.change_reason = '手动编辑脚本'
  guardErrors.value = []

  caseDrawerOpen.value = true
  await loadCaseRunHistory(row.id)
}

async function loadCaseRunHistory(caseId: string) {
  if (!store.activeProjectId || !store.activeVersionId) return
  loadingCaseRuns.value = true
  caseRunHistory.value = []
  try {
    const allRuns = await runsApi.list(store.activeProjectId, store.activeVersionId)
    const slice = allRuns.slice(0, 6)
    const details = await Promise.all(
      slice.map((r) => runsApi.detail(store.activeProjectId, store.activeVersionId, r.id).catch(() => null))
    )
    const matched: Array<{ run_id: string; started_at: string; result: TestRunDetail['results'][number] }> = []
    for (const d of details) {
      if (!d) continue
      for (const res of d.results || []) {
        if (res.test_case_id === caseId) {
          matched.push({ run_id: d.id, started_at: d.started_at, result: res })
        }
      }
    }
    caseRunHistory.value = matched
  } finally {
    loadingCaseRuns.value = false
  }
}

function addExpectation() {
  caseForm.expectations.push({
    id: `E${caseForm.expectations.length + 1}`,
    check: 'api',
    text: '',
    key_values_text: '',
  })
}

function removeExpectation(idx: number) {
  if (caseForm.expectations.length <= 1) return
  caseForm.expectations.splice(idx, 1)
}

function lines(text: string): string[] {
  return text
    .split('\n')
    .map((s) => s.trim())
    .filter(Boolean)
}

async function saveCase() {
  if (!store.activeProjectId || !store.activeVersionId) return
  const steps = lines(caseForm.steps_text)
  if (!caseForm.title.trim() || !steps.length) {
    ElMessage.warning('请填写用例标题和至少一条操作步骤')
    return
  }
  const expectations: CaseExpectation[] = caseForm.expectations
    .filter((e) => e.text.trim())
    .map((e, i) => ({
      id: e.id.trim() || `E${i + 1}`,
      check: e.check || 'api',
      text: e.text.trim(),
      key_values: e.key_values_text
        .split(/[,，]+/)
        .map((s) => s.trim())
        .filter(Boolean),
    }))
  if (!expectations.length) {
    ElMessage.warning('请至少填写一条可判定的预期结果')
    return
  }

  const payload: TestCasePayload = {
    requirement_id: caseForm.requirement_id || null,
    title: caseForm.title.trim(),
    module: caseForm.module.trim(),
    dimension: caseForm.dimension,
    priority: caseForm.priority,
    kinds: caseForm.kinds.length ? caseForm.kinds : ['api'],
    surfaces: caseForm.surfaces,
    actor: caseForm.actor,
    actors: caseForm.actor ? [caseForm.actor] : [],
    preconditions: lines(caseForm.preconditions_text),
    setup_steps: lines(caseForm.setup_steps_text),
    steps,
    teardown_steps: lines(caseForm.teardown_steps_text),
    expectations,
    rule_ids: caseForm.rule_ids,
    ...(isNewCase.value || !drawerCase.value?.trace ? {} : { trace: drawerCase.value.trace }),
    rationale: caseForm.rationale.trim(),
    regression_kind: caseForm.regression_kind,
  }

  savingCase.value = true
  try {
    if (isNewCase.value) {
      const created = await testCasesApi.create(store.activeProjectId, store.activeVersionId, payload)
      drawerCase.value = created
      isNewCase.value = false
      ElMessage.success(`已创建测试用例 ${created.code}`)
    } else if (drawerCase.value) {
      const updated = await testCasesApi.update(store.activeProjectId, store.activeVersionId, drawerCase.value.id, payload)
      drawerCase.value = updated
      ElMessage.success(`用例 ${updated.code} 已保存（当前版本 v${updated.version}）`)
    }
    await loadCases()
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存用例失败')
  } finally {
    savingCase.value = false
  }
}

async function saveScript() {
  if (!drawerCase.value || !store.activeProjectId || !store.activeVersionId) return
  if (!scriptForm.source_code.trim()) {
    ElMessage.warning('请输入 Python pytest 脚本代码')
    return
  }
  savingScript.value = true
  guardErrors.value = []
  try {
    const res = await testCasesApi.saveScript(store.activeProjectId, store.activeVersionId, drawerCase.value.id, {
      filename: scriptForm.filename.trim() || 'test_case.py',
      source_code: scriptForm.source_code,
      kind: scriptForm.kind,
      change_reason: scriptForm.change_reason.trim() || '手动编辑',
    })
    ElMessage.success(`脚本通过防篡改检查，已保存为 v${res.version}`)
    await loadCases()
    const fresh = cases.value.find((c) => c.id === drawerCase.value?.id)
    if (fresh) drawerCase.value = fresh
  } catch (err) {
    if (err instanceof ApiError && err.guardErrors.length) {
      guardErrors.value = err.guardErrors
      ElMessage.error('检查未通过：脚本缺少预期检查点，或降低了原有通过标准')
    } else {
      ElMessage.error(err instanceof Error ? err.message : '保存脚本失败')
    }
  } finally {
    savingScript.value = false
  }
}

async function toggleRegression(row: TestCaseItem) {
  if (!store.activeProjectId) return
  if (row.status !== 'approved' || row.priority !== 'P0') {
    ElMessage.warning('只有已评审通过的 P0 用例才能加入基线核心回归池')
    return
  }
  const next = !row.baseline_regression
  try {
    await testCasesApi.toggleBaselineRegression(store.activeProjectId, row.id, next)
    await loadCases()
    ElMessage.success(next ? `已将 ${row.code} 加入基线核心回归池` : `已将 ${row.code} 移出基线核心回归池`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '更新基线回归状态失败')
  }
}

async function deleteCase(row: TestCaseItem) {
  if (!store.activeProjectId || !store.activeVersionId) return
  try {
    await ElMessageBox.confirm(`确认删除测试用例「${row.code} ${row.title}」？`, '删除确认', { type: 'warning' })
    await testCasesApi.remove(store.activeProjectId, store.activeVersionId, row.id)
    await loadCases()
    ElMessage.success('已删除测试用例')
  } catch (err) {
    if (err !== 'cancel') ElMessage.error(err instanceof Error ? err.message : '删除失败')
  }
}

function priorityTagType(p: string): 'danger' | 'warning' | 'primary' | 'info' {
  if (p === 'P0') return 'danger'
  if (p === 'P1') return 'warning'
  if (p === 'P2') return 'primary'
  return 'info'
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
  legacyCodes: string[]
} {
  if (!trace || typeof trace !== 'object') {
    return { codeRefs: [], apiEndpoints: [], dbTables: [], legacyCodes: [] }
  }
  const explicitLegacy = toStringList(trace.legacy_codes)
  const docRefs = toStringList(trace.doc_refs)
  const docLegacy = docRefs
    .filter((d) => d.toLowerCase().startsWith('legacy:'))
    .map((d) => d.slice(7).trim())
    .filter(Boolean)
  const legacyCodes = Array.from(new Set([...explicitLegacy, ...docLegacy]))
  return {
    codeRefs: toStringList(trace.code_refs),
    apiEndpoints: toStringList(trace.api_endpoints),
    dbTables: toStringList(trace.db_tables),
    legacyCodes,
  }
}

function hasTrace(trace?: Record<string, unknown> | null): boolean {
  const t = extractTraceTags(trace)
  return t.codeRefs.length + t.apiEndpoints.length + t.dbTables.length + t.legacyCodes.length > 0
}

function compactRef(refStr: string): string {
  const parts = refStr.split('/')
  return parts.length > 2 ? parts.slice(-2).join('/') : refStr
}
</script>

<template>
  <div class="page-wrap">
    <div class="page-head">
      <div>
        <h1 class="page-title">测试用例工作台</h1>
        <p class="page-desc">
          一站式完成 AI 生成用例、AI 按清单辅助评审、评审通过生效（P0 可手动加入基线核心回归池）、生成自动化脚本与批量执行。
        </p>
      </div>
      <div class="page-actions">
        <el-button :icon="List" :disabled="!store.activeProjectId" @click="openChecklistDrawer">评审检查清单</el-button>
        <el-button :icon="DocumentChecked" :disabled="!store.activeVersionId" @click="openReviewHistory">评审历史记录</el-button>
        <el-button :icon="Download" :disabled="!cases.length" @click="openExportDialog">批量导出 xlsx</el-button>
        <el-button :icon="Plus" :disabled="!store.activeVersionId" @click="openNewCaseDrawer">新建用例</el-button>
        <el-button type="primary" plain :icon="Upload" :disabled="!store.activeVersionId" @click="openImportCasesDialog">
          导入旧用例 AI 生成
        </el-button>
        <el-button type="primary" :icon="MagicStick" :disabled="!store.activeVersionId" @click="openGenerateDialog">
          AI 生成用例
        </el-button>
      </div>
    </div>

    <PageTaskWorkbench
      ref="taskWorkbenchRef"
      :project-id="store.activeProjectId"
      :version-id="store.activeVersionId"
      scope="test_cases"
      title="测试用例 AI 任务与智能体运行工作台"
      @task-completed="onTaskDone"
      @task-progress="onTaskProgress"
    />

    <!-- 筛选与批量操作栏 -->
    <div class="filter-bar">
      <div class="filter-group">
        <el-select v-model="filterReq" clearable placeholder="按需求筛选" style="width: 210px">
          <el-option v-for="r in requirements" :key="r.id" :label="`${r.code} ${r.title}`" :value="r.id" />
        </el-select>
        <el-select v-model="filterDimension" clearable placeholder="测试维度" style="width: 128px">
          <el-option v-for="d in DIMENSION_OPTIONS" :key="d.value" :label="d.label" :value="d.value" />
        </el-select>
        <el-select v-model="filterPriority" clearable placeholder="优先级" style="width: 100px">
          <el-option v-for="p in PRIORITY_OPTIONS" :key="p" :label="p" :value="p" />
        </el-select>
        <el-select v-model="filterStatus" clearable placeholder="用例状态" style="width: 146px">
          <el-option label="待评审" value="in_review" />
          <el-option label="已生效" value="approved" />
          <el-option label="需重新核对" value="rule_changed" />
          <el-option label="草稿" value="draft" />
          <el-option label="已淘汰" value="rejected" />
        </el-select>
        <el-input v-model="filterKeyword" :prefix-icon="Search" clearable placeholder="搜索编号/标题/模块" style="width: 180px" />
      </div>

      <div class="filter-group">
        <el-button :icon="Refresh" size="small" @click="loadCases">刷新</el-button>
        <el-button size="small" :icon="Cpu" :disabled="!store.activeVersionId" @click="openReviewDialog">
          AI 辅助评审
        </el-button>
        <el-button
          size="small"
          type="success"
          :icon="Finished"
          :loading="approving"
          :disabled="!selectedCases.length"
          @click="handleApproveSelected"
        >
          确认通过并生效（{{ selectedCases.length }}）
        </el-button>
        <el-button
          size="small"
          type="primary"
          plain
          :loading="generatingScripts"
          :disabled="!selectedCases.length"
          @click="handleGenerateScripts"
        >
          生成脚本
        </el-button>
        <el-button size="small" type="primary" :icon="VideoPlay" :disabled="!store.activeVersionId" @click="openRunDialog">
          执行用例
        </el-button>
      </div>

      <div v-if="cases.length || hasActiveFilters" class="filter-meta">
        <span class="num">显示 {{ filteredCases.length }} / 共 {{ cases.length }} 条</span>
        <el-button v-if="hasActiveFilters" text type="primary" size="small" @click="resetFilters">重置筛选</el-button>
      </div>
    </div>

    <!-- 批量选择提示条 -->
    <div v-if="selectedCases.length > 0" class="selection-banner" role="status" aria-live="polite">
      <div class="selection-banner-left">
        <span>已选择 <strong class="num">{{ selectedCases.length }}</strong> 条测试用例，可执行上方批量评审生效、生成脚本或导出 xlsx</span>
      </div>
      <el-button text type="primary" size="small" @click="clearCaseSelection">清空选择</el-button>
    </div>

    <!-- 近期需求执行快捷条 -->
    <div v-if="recentRuns.length" class="recent-runs-bar">
      <span class="recent-label">近期执行批次：</span>
      <button
        v-for="run in recentRuns.slice(0, 5)"
        :key="run.id"
        type="button"
        class="run-pill-btn"
        @click="activeRunId = run.id; runDrawerOpen = true"
      >
        <span class="mono">{{ formatTime(run.started_at).slice(5) }}</span>
        <span class="num" style="color: var(--success)">通过 {{ run.summary?.passed ?? 0 }}</span>
        <span class="num" style="color: var(--danger)">失败 {{ run.summary?.failed ?? 0 }}</span>
      </button>
    </div>

    <!-- 测试用例主表 -->
    <div class="panel">
      <el-table
        ref="caseTableRef"
        v-loading="loading"
        class="clickable-table"
        :data="filteredCases"
        stripe
        row-key="id"
        @selection-change="(rows: TestCaseItem[]) => (selectedCases = rows)"
        @row-click="(row: TestCaseItem) => openCaseDrawer(row)"
      >
        <template #empty>
          <el-empty
            :description="hasActiveFilters ? '当前筛选条件下没有匹配的测试用例' : '本版本暂无测试用例，可导入已有历史用例由 AI 转化生成，或直接 AI 生成 / 手动新建'"
            :image-size="64"
          >
            <div class="empty-action-wrap">
              <el-button v-if="hasActiveFilters" size="small" @click="resetFilters">重置筛选条件</el-button>
              <template v-else>
                <el-button size="small" :icon="Plus" :disabled="!store.activeVersionId" @click="openNewCaseDrawer">新建用例</el-button>
                <el-button type="primary" plain size="small" :icon="Upload" :disabled="!store.activeVersionId" @click="openImportCasesDialog">
                  导入旧用例 AI 生成
                </el-button>
                <el-button type="primary" size="small" :icon="MagicStick" :disabled="!store.activeVersionId" @click="openGenerateDialog">
                  AI 生成用例
                </el-button>
              </template>
            </div>
          </el-empty>
        </template>
        <el-table-column type="selection" width="44" />
        <el-table-column prop="code" label="用例编号" width="144">
          <template #default="{ row }">
            <span class="mono" style="font-weight: 600; color: var(--primary)">{{ row.code }}</span>
          </template>
        </el-table-column>
        <el-table-column label="优先级" width="76" align="center">
          <template #default="{ row }">
            <el-tag :type="priorityTagType(row.priority)" size="small" effect="plain">{{ row.priority }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="维度" width="104">
          <template #default="{ row }">
            <span>{{ DIMENSION_LABELS[row.dimension] || row.dimension }}</span>
          </template>
        </el-table-column>
        <el-table-column label="用例标题与所属模块" min-width="280">
          <template #default="{ row }">
            <div class="case-title">{{ row.title }}</div>
            <div class="case-sub">
              <span v-if="row.module">{{ row.module }}</span>
              <span v-if="row.requirement_id && reqTitleMap[row.requirement_id]"> · {{ reqTitleMap[row.requirement_id] }}</span>
            </div>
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
              <span
                v-for="lc in extractTraceTags(row.trace).legacyCodes.slice(0, 2)"
                :key="`l-${lc}`"
                class="trace-chip trace-chip-legacy mono"
                :title="`源自导入历史用例: ${lc}`"
              >
                源用例 {{ lc }}
              </span>
              <span
                v-if="extractTraceTags(row.trace).legacyCodes.length > 2"
                class="trace-chip trace-chip-legacy mono"
                :title="extractTraceTags(row.trace).legacyCodes.join('\n')"
              >
                +{{ extractTraceTags(row.trace).legacyCodes.length - 2 }}
              </span>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="136" align="center">
          <template #default="{ row }">
            <span class="status-pill" :class="CASE_STATUS_MAP[row.status]?.pill || 'pill-muted'">
              <span class="status-dot" />
              {{ CASE_STATUS_MAP[row.status]?.label || row.status }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="回归 / 脚本" width="224">
          <template #default="{ row }">
            <div style="display: flex; gap: 6px; flex-wrap: wrap; align-items: center">
              <span v-if="row.baseline_regression" class="status-pill pill-primary">
                基线回归 · {{ row.regression_kind === 'api' ? '接口' : 'UI' }}
              </span>
              <template v-if="row.latest_script">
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
              </template>
              <span v-else class="status-pill pill-muted">无脚本</span>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="210" align="right">
          <template #default="{ row }">
            <el-button
              v-if="row.status === 'approved' && row.priority === 'P0'"
              text
              type="primary"
              size="small"
              @click.stop="toggleRegression(row)"
            >
              {{ row.baseline_regression ? '移出基线回归' : '加入基线回归' }}
            </el-button>
            <el-button text type="primary" size="small" :icon="Edit" @click.stop="openCaseDrawer(row)">详情</el-button>
            <el-button text type="danger" size="small" :icon="Delete" @click.stop="deleteCase(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <!-- AI 生成用例弹窗（支持不选需求 + 用文字描述测试目的由 AI 结合已知资料自主生成） -->
    <el-dialog v-model="genDialog" title="AI 生成测试用例" width="600px" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="目标需求（选填）">
          <el-select
            v-model="genForm.requirement_id"
            clearable
            style="width: 100%"
            placeholder="不关联特定需求（由 AI 根据业务规则、知识库与代码库自主分析）"
          >
            <el-option v-for="r in requirements" :key="r.id" :label="`${r.code} ${r.title}`" :value="r.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="测试目的 / 用例作用描述（选填，用大白话写即可）">
          <el-input
            v-model="genForm.custom_prompt"
            type="textarea"
            :rows="4"
            placeholder="例如：重点测试工作号绑定与换绑频次限制（当月2次、此后每3个月1次）、Excel 批量导入异常格式校验与敏感操作短信验证。&#10;若同时不选需求且此处留空，AI 会直接根据项目已有的业务规则、知识库和代码库自主提炼高价值测试用例。"
          />
        </el-form-item>
        <el-form-item label="覆盖维度">
          <el-checkbox-group v-model="genForm.dimensions">
            <el-checkbox v-for="d in DIMENSION_OPTIONS" :key="d.value" :value="d.value">{{ d.label }}</el-checkbox>
          </el-checkbox-group>
        </el-form-item>
        <el-form-item label="评审安排">
          <el-radio-group v-model="genForm.defer_review">
            <el-radio-button :value="false">生成并评审</el-radio-button>
            <el-radio-button :value="true">快速生成待审用例</el-radio-button>
          </el-radio-group>
          <div v-if="genForm.defer_review" style="width: 100%; color: var(--el-text-color-secondary)">
            生成后先查看用例，稍后再发起 AI 评审。用例不会自动生效。
          </div>
        </el-form-item>
        <div class="two-col">
          <el-form-item label="生成条数">
            <span style="font-size: 12px; color: var(--text-muted)">
              不设固定条数，由 AI 按需求复杂度、规则数量、接口/页面覆盖范围与风险密度自行决定。
            </span>
          </el-form-item>
          <el-form-item label="使用模型（选填）">
            <el-select v-model="genForm.model" clearable placeholder="沿用「AI 生成测试用例」默认模型" style="width: 100%">
              <el-option v-for="m in availableModels" :key="m" :label="m" :value="m" />
            </el-select>
          </el-form-item>
        </div>
      </el-form>
      <template #footer>
        <el-button @click="genDialog = false">取消</el-button>
        <el-button type="primary" :icon="MagicStick" :loading="generating" @click="submitGenerate">开始生成</el-button>
      </template>
    </el-dialog>

    <!-- 导入历史测试用例并由 AI 智能体生成本平台用例弹窗 -->
    <el-dialog v-model="importDialog" title="导入历史用例 · AI 生成本平台标准测试用例" width="880px" destroy-on-close>
      <div class="import-dialog-body">
        <el-upload
          drag
          multiple
          :auto-upload="false"
          :file-list="importUploadFiles"
          accept=".xlsx,.csv,.json,.xmind,.md,.markdown,.txt,.docx,.doc"
          :on-change="handleImportFileChange"
          :on-remove="handleImportFileRemove"
        >
          <el-icon class="el-icon--upload"><UploadFilled /></el-icon>
          <div class="el-upload__text">
            将历史测试用例文件拖到此处，或 <em>点击选择上传</em>
          </div>
          <template #tip>
            <div class="el-upload__tip">
              支持华为云 CodeArts TestPlan 导出表、禅道 / TAPD / 通用 <code>.xlsx</code>、<code>.csv</code>、<code>.xmind</code>、<code>.docx</code>、<code>.md</code>、<code>.txt</code>、<code>.json</code>；AI 智能体将结合本项目代码库、数据库、业务规则与托管账号重构为可断言可执行用例。
            </div>
          </template>
        </el-upload>

        <div v-if="importPreviewError" class="callout-box callout-danger" style="margin-top: 12px">
          <el-icon style="margin-top: 2px; flex-shrink: 0"><WarningFilled /></el-icon>
          <span>{{ importPreviewError }}</span>
        </div>

        <div v-if="importPreviewLoading" v-loading="true" class="import-preview-loading">
          正在结构化解析上传的历史测试用例…
        </div>

        <div v-if="importPreviewData && !importPreviewLoading" class="import-preview-panel">
          <div class="import-preview-head">
            <div class="import-preview-stats">
              <span class="status-pill pill-success">
                已识别 {{ importPreviewData.total_cases }} 条历史用例
              </span>
              <span
                v-if="importPreviewData.detected_requirements.length"
                class="status-pill pill-primary"
              >
                检测到 {{ importPreviewData.detected_requirements.length }} 个原关联需求
              </span>
              <span
                v-if="importPreviewData.unstructured_doc_count"
                class="status-pill pill-muted"
              >
                含 {{ importPreviewData.unstructured_doc_count }} 份自由文本用例文档
              </span>
              <span
                v-for="(cnt, dim) in importPreviewData.stats.by_dimension"
                :key="dim"
                class="status-pill pill-muted"
              >
                {{ DIMENSION_LABELS[dim] || dim }} {{ cnt }}
              </span>
            </div>
            <span v-if="importPreviewData.total_cases" class="num" style="font-size: 12px; color: var(--text-muted)">
              已勾选 {{ selectedLegacyCases.length }} / {{ importPreviewData.cases_preview.length }} 条参与生成（当前筛选显示 {{ filteredImportPreviewCases.length }} 条）
            </span>
          </div>

          <div
            v-if="importPreviewData.cases_preview.length"
            class="import-filter-bar"
          >
            <el-input
              v-model="importFilterKeyword"
              clearable
              size="small"
              placeholder="按平台 / 模块 / 编号 / 标题 / 需求筛选（支持空格多词，如：企管PC 安全网关）"
              style="flex: 1"
            />
            <el-button size="small" @click="selectOnlyFilteredLegacyCases">
              仅勾选筛选结果 ({{ filteredImportPreviewCases.length }})
            </el-button>
            <el-button size="small" @click="selectAllLegacyCases">全选全部</el-button>
            <el-button size="small" @click="clearLegacyCaseSelection">清空勾选</el-button>
          </div>

          <div
            v-if="!importPreviewData.total_cases && importPreviewData.unstructured_doc_count"
            class="callout-box callout-info"
            style="margin-top: 8px"
          >
            已提取文档正文内容，AI 智能体将直接从历史用例文档中识别场景并转化为本平台标准用例。
          </div>

          <el-table
            v-if="importPreviewData.cases_preview.length"
            ref="importPreviewTableRef"
            :data="filteredImportPreviewCases"
            size="small"
            border
            stripe
            max-height="230"
            row-key="index"
            style="margin-top: 8px"
            @selection-change="handleLegacySelectionChange"
          >
            <el-table-column type="selection" width="42" :reserve-selection="true" />
            <el-table-column label="原编号" width="164" show-overflow-tooltip>
              <template #default="{ row }">
                <span class="mono" style="font-size: 12px">{{ row.legacy_code || `#${row.index}` }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="title" label="历史用例名称" min-width="220" show-overflow-tooltip />
            <el-table-column label="推断维度 / 等级" width="136" align="center">
              <template #default="{ row }">
                <div style="display: flex; gap: 4px; justify-content: center; align-items: center">
                  <span style="font-size: 12px">{{ DIMENSION_LABELS[row.dimension_hint] || row.dimension_hint }}</span>
                  <el-tag :type="priorityTagType(row.priority_hint)" size="small" effect="plain">
                    {{ row.priority_hint }}
                  </el-tag>
                </div>
              </template>
            </el-table-column>
            <el-table-column label="步骤" width="60" align="center">
              <template #default="{ row }">
                <span class="num">{{ row.step_pairs?.length || 0 }}</span>
              </template>
            </el-table-column>
            <el-table-column label="原关联需求" min-width="180" show-overflow-tooltip>
              <template #default="{ row }">
                <span v-if="row.req_code || row.req_title" style="font-size: 12px; color: var(--text-muted)">
                  {{ row.req_code ? `${row.req_code} ` : '' }}{{ row.req_title }}
                </span>
                <span v-else style="color: var(--text-muted)">-</span>
              </template>
            </el-table-column>
          </el-table>
        </div>

        <el-form label-position="top" style="margin-top: 14px">
          <el-form-item label="AI 转化生成策略">
            <div class="import-mode-grid">
              <button
                v-for="opt in IMPORT_MODE_OPTIONS"
                :key="opt.value"
                type="button"
                class="import-mode-card"
                :class="{ active: importGenForm.generation_mode === opt.value }"
                @click="importGenForm.generation_mode = opt.value"
              >
                <div class="import-mode-title">{{ opt.label }}</div>
                <div class="import-mode-desc">{{ opt.desc }}</div>
              </button>
            </div>
          </el-form-item>

          <div class="two-col">
            <el-form-item label="关联目标需求（选填）">
              <el-select
                v-model="importGenForm.requirement_id"
                clearable
                style="width: 100%"
                placeholder="不指定单一需求（可自动按原表需求同步）"
              >
                <el-option v-for="r in requirements" :key="r.id" :label="`${r.code} ${r.title}`" :value="r.id" />
              </el-select>
            </el-form-item>
            <el-form-item label="使用模型（选填）">
              <el-select v-model="importGenForm.model" clearable placeholder="沿用「AI 生成测试用例」默认模型" style="width: 100%">
                <el-option v-for="m in availableModels" :key="m" :label="m" :value="m" />
              </el-select>
            </el-form-item>
          </div>

          <div class="import-switch-row">
            <el-switch
              v-if="!importGenForm.requirement_id && (importPreviewData?.detected_requirements.length || 0) > 0"
              v-model="importGenForm.auto_match_requirements"
              :active-text="`自动按原表需求编号/名称匹配或创建本版本需求（检测到 ${importPreviewData?.detected_requirements.length} 个）`"
            />
            <el-switch
              v-model="importGenForm.save_to_knowledge"
              active-text="同步归档至项目知识库（历史测试用例）"
            />
          </div>

          <el-form-item label="补充转换说明 / 账号端面映射提示（选填）" style="margin-top: 10px">
            <el-input
              v-model="importGenForm.custom_prompt"
              type="textarea"
              :rows="3"
              placeholder="例如：原用例里的「用户A」对应企管管理员账号、「用户B」对应普通员工账号；重点强化接口响应码、敏感词拦截与数据库落库一致性的断言。"
            />
          </el-form-item>

          <div class="two-col">
            <el-form-item label="覆盖维度">
              <el-checkbox-group v-model="importGenForm.dimensions">
                <el-checkbox v-for="d in DIMENSION_OPTIONS" :key="d.value" :value="d.value">{{ d.label }}</el-checkbox>
              </el-checkbox-group>
            </el-form-item>
            <el-form-item label="目标生成条数">
              <el-input-number
                v-model="importGenForm.target"
                :min="1"
                :max="2500"
                style="width: 100%"
              />
            </el-form-item>
          </div>
        </el-form>
      </div>
      <template #footer>
        <el-button @click="importDialog = false">取消</el-button>
        <el-button
          type="primary"
          :icon="MagicStick"
          :loading="importSubmitting"
          :disabled="!importPreviewData || importPreviewLoading"
          @click="submitImportGenerate"
        >
          开始 AI 转化生成
        </el-button>
      </template>
    </el-dialog>

    <!-- AI 辅助评审弹窗 -->
    <el-dialog v-model="reviewDialog" title="AI 辅助评审测试用例" width="540px" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="待评审需求（选填）">
          <el-select
            v-model="reviewForm.requirement_id"
            clearable
            style="width: 100%"
            :placeholder="
              selectedCases.length
                ? `不选需求则评审当前已勾选的 ${selectedCases.length} 条用例`
                : '不选需求则评审当前版本全部待评审用例'
            "
          >
            <el-option v-for="r in requirements" :key="r.id" :label="`${r.code} ${r.title}`" :value="r.id" />
          </el-select>
        </el-form-item>
        <div class="two-col">
          <el-form-item label="使用的评审检查清单">
            <el-select v-model="reviewForm.checklist_id" clearable placeholder="默认检查清单" style="width: 100%">
              <el-option v-for="ck in checklists" :key="ck.id" :label="ck.name" :value="ck.id" />
            </el-select>
          </el-form-item>
          <el-form-item label="使用模型（选填）">
            <el-select v-model="reviewForm.model" clearable placeholder="沿用「AI 辅助评审」默认模型" style="width: 100%">
              <el-option v-for="m in availableModels" :key="m" :label="m" :value="m" />
            </el-select>
          </el-form-item>
        </div>
        <el-form-item label="自动修改策略">
          <el-switch
            v-model="reviewForm.auto_fix"
            active-text="发现严重问题时让 AI 直接修改草稿用例"
            inactive-text="仅给出评审意见与漏测场景，由人工决定"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="reviewDialog = false">取消</el-button>
        <el-button type="primary" :icon="Cpu" :loading="triggeringReview" @click="submitReview">开始评审</el-button>
      </template>
    </el-dialog>

    <!-- 执行测试用例弹窗 -->
    <el-dialog v-model="runDialog" title="执行测试用例" width="540px" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="执行范围">
          <el-radio-group v-model="runMode">
            <el-radio value="selected">执行当前已勾选的用例（{{ selectedCases.length }} 条）</el-radio>
            <el-radio value="requirements">按需求批量执行已生效用例（支持多选）</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item v-if="runMode === 'requirements'" label="选择需求（留空则执行本版本全部已生效用例）">
          <el-select v-model="runReqIds" multiple clearable style="width: 100%" placeholder="可多选需求">
            <el-option v-for="r in requirements" :key="r.id" :label="`${r.code} ${r.title}`" :value="r.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="失败自动分析">
          <el-switch v-model="runAutoDiagnose" active-text="执行失败时自动分析原因，确认产品 Bug 后记入缺陷中心" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="runDialog = false">取消</el-button>
        <el-button type="primary" :icon="VideoPlay" :loading="triggeringRun" @click="submitRun">立即执行</el-button>
      </template>
    </el-dialog>

    <!-- 自定义评审清单抽屉 -->
    <el-drawer v-model="checklistDrawer" title="自定义评审规则与检查清单" size="780px" destroy-on-close>
      <div class="checklist-layout">
        <div class="checklist-head">
          <div class="filter-group">
            <button
              v-for="ck in checklists"
              :key="ck.id"
              type="button"
              class="ck-chip"
              :class="{ active: ck.id === editingChecklistId }"
              @click="selectChecklistToEdit(ck)"
            >
              {{ ck.name }}
            </button>
          </div>
          <el-button size="small" :icon="Plus" @click="startNewChecklist">新建清单</el-button>
        </div>

        <el-form label-position="top">
          <div class="two-col">
            <el-form-item label="清单名称" required>
              <el-input v-model="checklistForm.name" placeholder="例如 核心支付与越权严格评审清单" />
            </el-form-item>
            <el-form-item label="设为项目默认">
              <el-switch v-model="checklistForm.is_default" />
            </el-form-item>
          </div>
          <el-form-item label="清单说明">
            <el-input v-model="checklistForm.description" />
          </el-form-item>
          <el-form-item label="给 AI 的额外评审要求">
            <el-input v-model="checklistForm.prompt_instructions" type="textarea" :rows="3" />
          </el-form-item>

          <div class="section-row">
            <span class="section-label">检查条目（{{ checklistForm.items.length }}）</span>
            <el-button size="small" :icon="Plus" @click="addChecklistItem">添加检查项</el-button>
          </div>

          <div class="ck-items-list">
            <div v-for="(item, idx) in checklistForm.items" :key="idx" class="ck-item-card">
              <div class="ck-item-top">
                <el-input v-model="item.id" size="small" style="width: 84px" placeholder="CK-1" />
                <el-input v-model="item.title" size="small" style="flex: 1" placeholder="检查项标题" />
                <el-select v-model="item.severity" size="small" style="width: 108px">
                  <el-option label="阻断项" value="blocking" />
                  <el-option label="建议项" value="advisory" />
                </el-select>
                <el-switch v-model="item.enabled" size="small" />
                <el-button text type="danger" size="small" :icon="Delete" @click="removeChecklistItem(idx)" />
              </div>
              <el-input v-model="item.rule" size="small" placeholder="具体检查要求与判定标准" style="margin-top: 6px" />
            </div>
          </div>

          <div style="display: flex; justify-content: flex-end; margin-top: 14px">
            <el-button type="primary" :icon="Check" :loading="savingChecklist" @click="saveChecklist">保存评审清单</el-button>
          </div>
        </el-form>
      </div>
    </el-drawer>

    <!-- AI 评审历史报告抽屉 -->
    <el-drawer v-model="reviewHistoryDrawer" title="AI 用例评审历史记录" size="760px" destroy-on-close>
      <div v-loading="loadingReviews" class="review-history-body">
        <div v-for="rev in reviews" :key="rev.id" class="review-card">
          <div class="review-card-head">
            <div>
              <div style="font-weight: 600; color: var(--text-strong)">
                {{ rev.requirement_id ? (reqTitleMap[rev.requirement_id] || '需求评审记录') : '版本综合评审记录' }}
              </div>
              <div class="mono" style="color: var(--text-muted)">
                {{ formatTime(rev.created_at) }} <template v-if="rev.model">· 模型 {{ rev.model }}</template>
              </div>
            </div>
          </div>
          <p v-if="rev.summary" class="review-summary">{{ rev.summary }}</p>

          <el-table v-if="rev.items?.length" :data="rev.items" size="small" border stripe>
            <el-table-column label="用例编号" width="140">
              <template #default="{ row }">
                <span class="mono" style="font-weight: 600">{{ row.case_code || row.test_case_code || '-' }}</span>
              </template>
            </el-table-column>
            <el-table-column label="评审结论" width="96" align="center">
              <template #default="{ row }">
                <span class="status-pill" :class="verdictPill(row.verdict)">{{ verdictLabel(row.verdict) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="发现问题" min-width="180">
              <template #default="{ row }">
                <ul v-if="row.issues?.length" class="mini-bullet-list">
                  <li v-for="(iss, i) in row.issues" :key="i">{{ iss }}</li>
                </ul>
                <span v-else style="color: var(--text-muted)">无</span>
              </template>
            </el-table-column>
            <el-table-column label="修订建议" min-width="180">
              <template #default="{ row }">
                <ul v-if="Array.isArray(row.suggestions) && row.suggestions.length" class="mini-bullet-list">
                  <li v-for="(sg, i) in row.suggestions" :key="i">{{ sg }}</li>
                </ul>
                <span v-else>{{ Array.isArray(row.suggestions) ? '-' : row.suggestions || '-' }}</span>
              </template>
            </el-table-column>
          </el-table>

          <div v-if="rev.missing_scenarios?.length" class="missing-box">
            <div class="missing-title">AI 提醒可能遗漏的测试场景</div>
            <ul class="missing-list">
              <li v-for="(ms, idx) in rev.missing_scenarios" :key="idx">
                {{ typeof ms === 'string' ? ms : `${ms.title || ''} ${ms.description || ''}` }}
              </li>
            </ul>
          </div>
        </div>
        <el-empty v-if="!loadingReviews && !reviews.length" description="当前版本暂无 AI 评审记录，可点击工具栏「AI 辅助评审」发起" />
      </div>
    </el-drawer>

    <!-- 用例详情、预期编辑、脚本与执行记录抽屉 -->
    <el-drawer
      v-model="caseDrawerOpen"
      :title="isNewCase ? '新建测试用例' : `${drawerCase?.code || ''} · 用例详情与脚本`"
      size="840px"
      destroy-on-close
    >
      <div v-if="!isNewCase && drawerCase?.status === 'approved'" class="callout-box callout-info" style="margin-bottom: 12px">
        当前用例已评审生效，预期标准受保护（避免 AI 修脚本时悄悄降低通过条件）。若手动修改内容并保存，用例将回到「待评审」状态需重新确认。
      </div>

      <el-tabs v-model="caseDrawerTab">
        <!-- Tab 1: 用例与步骤/预期编辑 -->
        <el-tab-pane label="用例信息与步骤预期" name="edit">
          <el-form label-position="top">
            <el-form-item label="用例标题" required>
              <el-input v-model="caseForm.title" />
            </el-form-item>
            <div class="three-col">
              <el-form-item label="关联需求">
                <el-select v-model="caseForm.requirement_id" clearable style="width: 100%">
                  <el-option v-for="r in requirements" :key="r.id" :label="`${r.code} ${r.title}`" :value="r.id" />
                </el-select>
              </el-form-item>
              <el-form-item label="测试维度">
                <el-select v-model="caseForm.dimension" style="width: 100%">
                  <el-option v-for="d in DIMENSION_OPTIONS" :key="d.value" :label="d.label" :value="d.value" />
                </el-select>
              </el-form-item>
              <el-form-item label="优先级">
                <el-select v-model="caseForm.priority" style="width: 100%">
                  <el-option v-for="p in PRIORITY_OPTIONS" :key="p" :label="p" :value="p" />
                </el-select>
              </el-form-item>
            </div>

            <div class="three-col">
              <el-form-item label="业务模块">
                <el-input v-model="caseForm.module" placeholder="例如 人员单价" />
              </el-form-item>
              <el-form-item label="主测试账号">
                <el-select v-model="caseForm.actor" clearable filterable allow-create style="width: 100%">
                  <el-option v-for="a in accounts" :key="a.alias" :label="`${a.alias} (${a.role})`" :value="a.alias" />
                </el-select>
              </el-form-item>
              <el-form-item label="回归方式">
                <el-select v-model="caseForm.regression_kind" style="width: 100%">
                  <el-option label="接口自动化" value="api" />
                  <el-option label="页面自动化" value="ui" />
                </el-select>
              </el-form-item>
            </div>

            <div class="two-col">
              <el-form-item label="关联业务规则">
                <el-select v-model="caseForm.rule_ids" multiple clearable style="width: 100%">
                  <el-option v-for="r in rules" :key="r.id" :label="`${r.code} ${r.title}`" :value="r.id" />
                </el-select>
              </el-form-item>
              <el-form-item label="涉及的系统入口">
                <el-select v-model="caseForm.surfaces" multiple clearable style="width: 100%">
                  <el-option v-for="s in surfaces" :key="s.code" :label="`${s.name} (${s.code})`" :value="s.code" />
                </el-select>
              </el-form-item>
            </div>

            <div class="two-col">
              <el-form-item label="前置条件（每行一条）">
                <el-input v-model="caseForm.preconditions_text" type="textarea" :rows="2" />
              </el-form-item>
              <el-form-item label="测试数据准备（每行一条）">
                <el-input v-model="caseForm.setup_steps_text" type="textarea" :rows="2" placeholder="通过业务接口准备测试数据，统一带项目前缀" />
              </el-form-item>
            </div>

            <div class="two-col">
              <el-form-item label="测试操作步骤（每行一条）" required>
                <el-input v-model="caseForm.steps_text" type="textarea" :rows="4" />
              </el-form-item>
              <el-form-item label="测试数据清理（每行一条）">
                <el-input v-model="caseForm.teardown_steps_text" type="textarea" :rows="4" placeholder="执行完后自动调用删除接口清理脏数据" />
              </el-form-item>
            </div>

            <div class="section-row">
              <span class="section-label">预期结果与关键校验值（写清楚怎么算通过）</span>
              <el-button size="small" :icon="Plus" @click="addExpectation">添加预期</el-button>
            </div>
            <div class="exp-list">
              <div v-for="(exp, idx) in caseForm.expectations" :key="idx" class="exp-card">
                <div class="exp-row">
                  <el-input v-model="exp.id" size="small" style="width: 68px" placeholder="E1" />
                  <el-select v-model="exp.check" size="small" style="width: 110px">
                    <el-option label="API 响应" value="api" />
                    <el-option label="权限校验" value="permission" />
                    <el-option label="页面 UI" value="ui" />
                    <el-option label="只读库对账" value="db" />
                  </el-select>
                  <el-input v-model="exp.text" size="small" style="flex: 1" placeholder="客观可判定的预期结果描述" />
                  <el-input v-model="exp.key_values_text" size="small" style="width: 170px" placeholder="关键值(逗号隔开, 如 403)" />
                  <el-button text type="danger" size="small" :icon="Delete" :disabled="caseForm.expectations.length <= 1" @click="removeExpectation(idx)" />
                </div>
              </div>
            </div>

            <div v-if="!isNewCase && hasTrace(drawerCase?.trace)" class="drawer-trace-box">
              <div class="section-label" style="margin-bottom: 6px">源码 / 接口 / 库表溯源 (trace)</div>
              <div class="trace-tags">
                <span
                  v-for="refItem in extractTraceTags(drawerCase?.trace).codeRefs"
                  :key="`dc-${refItem}`"
                  class="trace-chip trace-chip-code mono"
                >
                  源码: {{ refItem }}
                </span>
                <span
                  v-for="ep in extractTraceTags(drawerCase?.trace).apiEndpoints"
                  :key="`da-${ep}`"
                  class="trace-chip trace-chip-api mono"
                >
                  接口: {{ ep }}
                </span>
                <span
                  v-for="tbl in extractTraceTags(drawerCase?.trace).dbTables"
                  :key="`dd-${tbl}`"
                  class="trace-chip trace-chip-db mono"
                >
                  库表: {{ tbl }}
                </span>
                <span
                  v-for="lc in extractTraceTags(drawerCase?.trace).legacyCodes"
                  :key="`dl-${lc}`"
                  class="trace-chip trace-chip-legacy mono"
                >
                  源历史用例: {{ lc }}
                </span>
              </div>
            </div>

            <div style="display: flex; justify-content: flex-end; gap: 8px; margin-top: 14px">
              <el-button @click="caseDrawerOpen = false">关闭</el-button>
              <el-button type="primary" :icon="Check" :loading="savingCase" @click="saveCase">保存测试用例</el-button>
            </div>
          </el-form>
        </el-tab-pane>

        <!-- Tab 2: 自动化脚本 -->
        <el-tab-pane label="物料与回调" name="materials" :disabled="isNewCase" lazy>
          <CaseMaterials v-if="drawerCase" :key="drawerCase.id" :project="store.activeProjectId" :version="drawerCase.version_id" :case-id="drawerCase.id" />
        </el-tab-pane>
        <el-tab-pane label="自动化脚本与检查点保护" name="script" :disabled="isNewCase">
          <div
            v-if="drawerCase?.latest_script"
            class="callout-box"
            :class="
              drawerCase.latest_script.verification_status === 'unverified'
                ? 'callout-danger'
                : drawerCase.latest_script.verification_status === 'product_defect'
                  ? 'callout-warning'
                  : 'callout-success'
            "
            style="margin-bottom: 12px; align-items: center"
          >
            <span
              class="status-pill"
              :class="scriptVerificationMeta(drawerCase.latest_script.verification_status).pill"
            >
              {{ scriptVerificationMeta(drawerCase.latest_script.verification_status).label }}
            </span>
            <span class="mono">v{{ drawerCase.latest_script.version }}</span>
            <span v-if="drawerCase.latest_script.verification_note" style="font-size: 12px">
              {{ drawerCase.latest_script.verification_note }}
            </span>
          </div>

          <div v-if="guardErrors.length" class="callout-box callout-danger" style="margin-bottom: 12px">
            <el-icon style="margin-top: 2px; flex-shrink: 0"><WarningFilled /></el-icon>
            <div>
              <div style="font-weight: 600">防篡改检查未通过（已阻止保存，避免遗漏或降低预期校验标准）：</div>
              <ul style="margin: 6px 0 0; padding-left: 18px">
                <li v-for="(ge, i) in guardErrors" :key="i" class="mono">{{ ge }}</li>
              </ul>
            </div>
          </div>

          <el-form label-position="top">
            <div class="three-col">
              <el-form-item label="脚本文件名">
                <el-input v-model="scriptForm.filename" />
              </el-form-item>
              <el-form-item label="脚本用途">
                <el-select v-model="scriptForm.kind" style="width: 100%">
                  <el-option label="需求执行脚本" value="executable" />
                  <el-option label="接口回归脚本" value="regression_api" />
                </el-select>
              </el-form-item>
              <el-form-item label="修改原因">
                <el-input v-model="scriptForm.change_reason" />
              </el-form-item>
            </div>

            <div v-if="drawerCase?.latest_script?.assertions?.length" style="margin-bottom: 10px">
              <div class="section-label" style="margin-bottom: 6px">受保护的检查点清单（v{{ drawerCase.latest_script.version }}）</div>
              <div style="display: flex; flex-wrap: wrap; gap: 6px">
                <el-tag
                  v-for="(a, idx) in drawerCase.latest_script.assertions"
                  :key="idx"
                  size="small"
                  type="success"
                  effect="plain"
                  class="mono"
                >
                  {{ a.expectation_id }}: {{ a.op }} {{ a.expected }}
                </el-tag>
              </div>
            </div>

            <el-form-item label="自动化测试脚本代码（保存时自动核对预期检查点是否完整）">
              <el-input v-model="scriptForm.source_code" type="textarea" :rows="16" class="code-editor-textarea" />
            </el-form-item>
            <div style="display: flex; justify-content: flex-end">
              <el-button type="primary" :icon="Check" :loading="savingScript" @click="saveScript">
                核对检查点并保存脚本
              </el-button>
            </div>
          </el-form>
        </el-tab-pane>

        <!-- Tab 3: 近期执行结果 -->
        <el-tab-pane label="近期执行与原因分析" name="runs" :disabled="isNewCase">
          <div v-loading="loadingCaseRuns">
            <div v-for="entry in caseRunHistory" :key="entry.result.id" class="case-run-card">
              <div class="case-run-top">
                <span class="status-pill" :class="entry.result.outcome === 'passed' ? 'pill-success' : 'pill-danger'">
                  {{ entry.result.outcome === 'passed' ? '通过' : '失败' }}
                </span>
                <span class="num" style="color: var(--text-muted)">
                  {{ formatTime(entry.started_at) }} · 耗时 {{ Number(entry.result.duration_s || 0).toFixed(2) }}s
                </span>
                <el-button
                  text
                  type="primary"
                  size="small"
                  style="margin-left: auto"
                  @click="activeRunId = entry.run_id; runDrawerOpen = true"
                >
                  查看完整批次
                </el-button>
              </div>
              <div v-if="entry.result.error_message" class="mono" style="color: var(--danger); margin-top: 6px">
                {{ entry.result.error_message }}
              </div>
              <div v-if="entry.result.diagnosis_category" style="margin-top: 8px">
                <span class="status-pill" :class="DIAGNOSIS_LABELS[entry.result.diagnosis_category]?.pill || 'pill-primary'">
                  {{ DIAGNOSIS_LABELS[entry.result.diagnosis_category]?.label || entry.result.diagnosis_category }}
                </span>
                <span style="margin-left: 8px; font-size: 12px">{{ entry.result.diagnosis_reasoning }}</span>
              </div>
            </div>
            <el-empty v-if="!loadingCaseRuns && !caseRunHistory.length" description="该用例暂无近期执行结果" :image-size="60" />
          </div>
        </el-tab-pane>
      </el-tabs>
    </el-drawer>

    <!-- 完整执行批次详情抽屉 -->
    <RunDetailDrawer
      v-model="runDrawerOpen"
      :project-id="store.activeProjectId"
      :version-id="store.activeVersionId"
      :run-id="activeRunId"
    />

    <!-- 自定义批量导出 xlsx 弹窗 -->
    <el-dialog v-model="exportDialog" title="自定义批量导出测试用例（xlsx）" width="780px" destroy-on-close>
      <div class="callout-box callout-info" style="margin-bottom: 14px">
        默认使用标准模板列（一级/二级/三级/四级模块、用例名称、优先级、用例类型、测试层级、前置条件、步骤描述、预期结果、第一轮测试、第二轮测试、备注、是否回归用例、是否导入系统），内置表头样式、列宽和自动换行；可自定义勾选附加字段。
      </div>
      <el-form label-position="top">
        <el-form-item label="导出范围">
          <el-radio-group v-model="exportScope">
            <el-radio-button value="selected" :disabled="!selectedCases.length">
              选中项（{{ selectedCases.length }}）
            </el-radio-button>
            <el-radio-button value="filtered">
              当前筛选结果（{{ filteredCases.length }}）
            </el-radio-button>
            <el-radio-button value="all">
              全部用例（{{ cases.length }}）
            </el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="导出文件名">
          <el-input v-model="exportFilename" placeholder="例如：S.2.40.1-测试用例" clearable />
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
          导出 xlsx（{{ exportTargetCases.length }} 条）
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.recent-runs-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.recent-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-muted);
}

.run-pill-btn {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 5px 10px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: var(--bg-surface);
  color: var(--text);
  font-size: 12px;
  cursor: pointer;
}

.run-pill-btn:hover {
  border-color: var(--primary-border);
  background: var(--primary-soft);
}

.case-title {
  font-weight: 500;
  color: var(--text-strong);
}

.case-sub {
  margin-top: 2px;
  font-size: 12px;
  color: var(--text-muted);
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

.trace-chip-legacy {
  background: var(--warning-soft);
  border-color: var(--warning-border);
  color: var(--warning);
}

.import-dialog-body {
  display: flex;
  flex-direction: column;
}

.import-preview-loading {
  margin-top: 12px;
  padding: 28px 16px;
  text-align: center;
  font-size: 13px;
  color: var(--text-muted);
  border: 1px dashed var(--border);
  border-radius: var(--radius-md);
}

.import-preview-panel {
  margin-top: 12px;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-hover);
}

.import-preview-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.import-preview-stats {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.import-mode-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
  width: 100%;
}

.import-mode-card {
  text-align: left;
  padding: 10px 12px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: var(--bg-surface);
  cursor: pointer;
  transition: border-color 0.15s ease, background-color 0.15s ease;
}

.import-mode-card:hover {
  border-color: var(--primary-border);
}

.import-mode-card.active {
  border-color: var(--primary);
  background: var(--primary-soft);
}

.import-mode-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
  margin-bottom: 4px;
}

.import-mode-desc {
  font-size: 12px;
  line-height: 1.45;
  color: var(--text-muted);
}

.import-switch-row {
  display: flex;
  align-items: center;
  gap: 18px;
  flex-wrap: wrap;
}

.drawer-trace-box {
  margin-top: 12px;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-hover);
}

.two-col {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0 12px;
}

.three-col {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 0 12px;
}

.section-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}

.section-label {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
}

.exp-list,
.ck-items-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.exp-card,
.ck-item-card {
  padding: 10px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: #fafbfd;
}

.exp-row,
.ck-item-top {
  display: flex;
  align-items: center;
  gap: 8px;
}

.checklist-layout {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.checklist-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.ck-chip {
  padding: 6px 12px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: var(--bg-surface);
  color: var(--text);
  font-size: 12px;
  cursor: pointer;
}

.ck-chip.active {
  border-color: var(--primary);
  background: var(--primary-soft);
  color: var(--primary);
  font-weight: 600;
}

.review-history-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.review-card {
  padding: 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-surface);
}

.review-card-head {
  display: flex;
  justify-content: space-between;
  margin-bottom: 8px;
}

.review-summary {
  margin: 0 0 10px;
  font-size: 13px;
  color: var(--text);
}

.mini-bullet-list {
  margin: 0;
  padding-left: 16px;
  font-size: 12px;
  line-height: 1.55;
}

.missing-box {
  margin-top: 10px;
  padding: 10px 12px;
  background: var(--warning-soft);
  border: 1px solid var(--warning-border);
  border-radius: var(--radius-sm);
}

.missing-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--warning);
}

.missing-list {
  margin: 6px 0 0;
  padding-left: 18px;
  font-size: 12px;
  color: var(--text-strong);
}

.case-run-card {
  padding: 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  margin-bottom: 10px;
  background: #fafbfd;
}

.case-run-top {
  display: flex;
  align-items: center;
  gap: 10px;
}

.import-filter-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
  flex-wrap: wrap;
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

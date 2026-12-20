<script setup lang="ts">
import CaseStepSection from '@/components/CaseStepSection.vue'
import MarkdownViewer from '@/components/MarkdownViewer.vue'
import { caseLines } from '@/utils/caseSteps'
import VersionWriteHint from '@/components/VersionWriteHint.vue'
import ConcurrencySelect from '@/components/ConcurrencySelect.vue'
import WorkspacePanel from '@/components/WorkspacePanel.vue'
import { Bug, ChevronDown, ClipboardList, Ellipsis, Folder, ListFilter, Plus as Add, Sparkles, Upload } from '@lucide/vue'
import { useMedia } from '@/utils/useMedia'
import { useScriptGeneration } from '@/utils/useScriptGeneration'
import CaseMaterials from "@/components/CaseMaterials.vue"
import { computed, nextTick, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import type { TableInstance, UploadUserFile } from 'element-plus'
import {
  Check,
  Cpu,
  Delete,
  DocumentChecked,
  Download,
  Edit,
  List,
  MagicStick,
  Plus,
  Refresh,
  Search,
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
  RunCheck,
  TaskEventItem,
  CaseListItem,
  CaseIndexItem,
  TestCaseItem,
  TestReviewRecord,
} from '@/types/api'
import {
  CASE_STATUS_MAP,
  DEFECT_STATUS_MAP,
  DIMENSION_LABELS,
  DIMENSION_OPTIONS,
  PRIORITY_OPTIONS,
  SEVERITY_MAP,
  SCRIPT_VERIFICATION_MAP,
  formatTime,
} from '@/utils/labels'
import CaseRunHistory from '@/components/CaseRunHistory.vue'
import { resultStatus } from '@/utils/runHistory'
import PageTaskWorkbench from '@/components/PageTaskWorkbench.vue'

const route = useRoute()
const router = useRouter()
const store = useAppStore()
const taskWorkbenchRef = ref<InstanceType<typeof PageTaskWorkbench> | null>(null)

function onTaskDone() {
  void refreshGeneration()
  void loadMeta()
  void loadCases(true)
  if (reviewHistoryDrawer.value) void loadReviews()
}

function onTaskProgress(event: TaskEventItem) {
  // 只响应保存用例、提交评审和保存脚本的进度事件，避免每条模型输出都触发查询。
  if (['cases_saved', 'review_submitted', 'script_saved'].includes(event.type)) void loadCases(true)
}

const loading = ref(false)
const cases = ref<CaseIndexItem[]>([])
const requirements = ref<RequirementItem[]>([])
const checklists = ref<ReviewChecklist[]>([])
const reviews = ref<TestReviewRecord[]>([])
const rules = ref<BusinessRule[]>([])
const surfaces = ref<AppSurface[]>([])
const accounts = ref<ProjectAccount[]>([])

// 筛选条件
const filterReq = ref('')
const filterModule = ref<string>() // undefined 不限，空字符串专指未归类
const filterDefect = ref<boolean>()
const filterDimension = ref('')
const filterPriority = ref('')
const filterStatus = ref('')
const filterKeyword = ref('')
const selectedCases = ref<CaseIndexItem[]>([])
const caseTableRef = ref<TableInstance | null>(null)

// 与 Excel 导出的模块层级分隔符一致。只在筛选时统一路径，保留原始模块名称。
function modulePath(name: string) {
  const raw = name?.trim() || ''
  return raw.split(/::|[-—/>|]/).map(part => part.trim()).filter(Boolean).join(' / ') || raw
}

const moduleOptions = computed(() => {
  const paths = new Set<string>()
  for (const row of cases.value) {
    let path = ''
    for (const part of modulePath(row.module).split(' / ')) {
      path = path ? `${path} / ${part}` : part
      if (path) paths.add(path)
    }
  }
  return [...paths].sort((a, b) => a.localeCompare(b, 'zh-CN'))
})

const projectModules = ref<string[]>([])
function suggestModules(query: string) {
  const keyword = query.trim().toLowerCase()
  return projectModules.value.filter(name => name.toLowerCase().includes(keyword)).map(value => ({ value }))
}

const moduleDialog = ref(false)
const targetModule = ref('')
const clearModule = ref(false)
const savingModule = ref(false)

function openModuleDialog() {
  targetModule.value = ''
  clearModule.value = false
  moduleDialog.value = true
}

async function assignModule() {
  if (!store.canWriteVersion || !selectedCases.value.length || savingModule.value) return
  if (!clearModule.value && !targetModule.value.trim()) return
  const { activeProjectId, activeVersionId } = store
  savingModule.value = true
  try {
    const result = await testCasesApi.assignModule(
      activeProjectId, activeVersionId, selectedCases.value.map(row => row.id), clearModule.value ? '' : targetModule.value.trim()
    )
    if (activeProjectId !== store.activeProjectId || activeVersionId !== store.activeVersionId) return
    moduleDialog.value = false
    ElMessage.success(result.module ? `已将 ${result.updated} 条用例归入「${result.module}」` : `已取消 ${result.updated} 条用例的归类`)
    clearCaseSelection()
    await loadCases()
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '修改产品模块失败')
  } finally {
    savingModule.value = false
  }
}

// ---- 自定义批量导出（xlsx）
const exportDialog = ref(false)
const exporting = ref(false)
const loadingExportOptions = ref(false)
const exportOptions = ref<ExportColumnOption[]>([])
const exportDefaultColumns = ref<string[]>([])
const exportColumns = ref<string[]>([])
const exportScope = ref<'selected' | 'filtered' | 'all'>('filtered')
const exportFilename = ref('')

const exportTargetCases = computed<CaseIndexItem[]>(() => {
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
  exportFilename.value = `${store.activeVersionLabel || '测试用例'}-测试用例`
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
    const rawName = exportFilename.value.trim() || `${store.activeVersionLabel || '测试用例'}-测试用例`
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

const extraFilterCount = computed(() => [
  filterModule.value !== undefined, filterDefect.value !== undefined, filterReq.value,
  filterDimension.value, filterPriority.value,
].filter(Boolean).length)
const hasActiveFilters = computed(() => Boolean(extraFilterCount.value || filterStatus.value || filterKeyword.value.trim()))

function resetFilters() {
  filterReq.value = ''
  filterModule.value = undefined
  filterDefect.value = undefined
  filterDimension.value = ''
  filterPriority.value = ''
  filterStatus.value = ''
  filterKeyword.value = ''
}

function clearCaseSelection() {
  caseTableRef.value?.clearSelection()
  selectedCases.value = []
}

function filterCases(rows: CaseIndexItem[]) {
  const kw = filterKeyword.value.trim().toLowerCase()
  const module = filterModule.value
  if (!kw && module === undefined) return rows
  return rows.filter(c => {
    if (module !== undefined) {
      const path = modulePath(c.module)
      if (path !== module && !path.startsWith(module + ' / ')) return false
    }
    return !kw || c.code.toLowerCase().includes(kw) || c.title.toLowerCase().includes(kw) ||
      c.module.toLowerCase().includes(kw)
  })
}
const groupByModule = ref(false)
const filteredCases = computed(() => {
  const matches = filterCases(cases.value)
  if (!groupByModule.value) return matches
  // 只对索引分组，当前页仍然按 ID 加载；保留模块和组内记录首次出现的顺序。
  const modules = new Map<string, CaseIndexItem[]>()
  for (const item of matches) {
    const name = modulePath(item.module)
    if (!modules.has(name)) modules.set(name, [])
    modules.get(name)!.push(item)
  }
  return [...modules.values()].flat()
})

watch(groupByModule, () => { casePage.value = 1 })
function moduleSpan({ column, rowIndex }: { column: { columnKey?: string }, rowIndex: number }) {
  if (column.columnKey !== 'module') return
  const rows = pageCases.value
  const name = modulePath(rows[rowIndex].module)
  if (rowIndex && modulePath(rows[rowIndex - 1].module) === name) return [0, 0]
  let end = rowIndex + 1
  while (end < rows.length && modulePath(rows[end].module) === name) end++
  return [end - rowIndex, 1]
}

const caseCount = computed(() => {
  if (!store.activeVersionId) return
  if (loading.value) return '…'
  return (hasActiveFilters.value ? '匹配 ' : '') + filteredCases.value.length + ' 条'
})

const compactCases = useMedia('(max-width: 1399px)')
const denseCases = useMedia('(max-width: 1120px)')
const narrow = useMedia('(max-width: 959px)')
const phone = useMedia('(max-width: 479px)')
const casePage = ref(1)
const pageSize = ref(10)
const moreFilters = ref(false)
const showTechnical = ref(false)
const pageCases = ref<CaseListItem[]>([])
const selectedElsewhere = computed(() => {
  const current = new Set(pageCases.value.map(row => row.id))
  return selectedCases.value.filter(row => !current.has(row.id)).length
})
const pageLoading = ref(false)
// 按当前页 ID 读取，刷新期间插入的新行不会导致偏移错位。
watch([filteredCases, casePage, pageSize], async ([rows, page, size], _, onCleanup) => {
  let current = true
  onCleanup(() => { current = false })
  const start = (page - 1) * size
  const ids = rows.slice(start, start + size).map(row => row.id)
  pageLoading.value = ids.length > 0
  try {
    const items = await testCasesApi.page(store.activeProjectId, store.activeVersionId, ids)
    if (current) {
      // 详情接口可能按编号返回。以索引顺序展示，避免同一模块被拆成多段。
      const byId = new Map(items.map(row => [row.id, row]))
      pageCases.value = ids.flatMap(id => byId.get(id) ?? [])
    }
  } catch (err) {
    if (!current) return
    pageCases.value = []
    ElMessage.error(err instanceof Error ? err.message : '加载当前页失败')
  } finally {
    if (current) pageLoading.value = false
  }
})

const indexFilters = [
  () => store.activeProjectId, () => store.activeVersionId,
  filterReq, filterDefect, filterDimension, filterPriority, filterStatus,
]
watch([...indexFilters, filterModule, filterKeyword], () => {
  casePage.value = 1
  if (selectedCases.value.length) ElMessage.info('筛选范围已更改，已清空跨页选择')
  clearCaseSelection()
})
watch(() => filteredCases.value.length, total => {
  casePage.value = Math.min(casePage.value, Math.max(1, Math.ceil(total / pageSize.value)))
})

const reqTitleMap = computed(() => {
  const m: Record<string, string> = {}
  for (const r of requirements.value) {
    m[r.id] = `${r.code} ${r.title}`
  }
  return m
})

let latestMeta = 0
async function loadMeta() {
  const request = ++latestMeta
  if (!store.activeProjectId || !store.activeVersionId) return
  try {
    const [reqs, cks, rls, proj] = await Promise.all([
      requirementsApi.list(store.activeProjectId, store.activeVersionId),
      testCasesApi.listChecklists(store.activeProjectId),
      rulesApi.list(store.activeProjectId),
      projectsApi.get(store.activeProjectId),
    ])
    if (request !== latestMeta) return
    requirements.value = reqs
    checklists.value = cks
    rules.value = rls
    surfaces.value = proj.surfaces || []
    accounts.value = proj.accounts || []
    if (route.name !== 'test-cases') return
    if (filterReq.value && !reqs.some(r => r.id === filterReq.value)) {
      filterReq.value = ''
      void router.replace({ query: { ...route.query, req: undefined, generate: undefined } })
      ElMessage.info('当前版本找不到这条需求，已清除需求筛选。')
    } else if (route.query.generate === '1') {
      if (store.canWriteVersion && filterReq.value) openGenerateDialog()
      void router.replace({ query: { ...route.query, generate: undefined } })
    }
  } catch (error) {
    if (request === latestMeta) ElMessage.error(error instanceof Error ? error.message : '加载用例相关资料失败')
  }
}

let latestList = 0
let detailRequest = 0
async function loadCases(background = false) {
  // 前台查询可能正在切换筛选条件，后台任务进度刷新不能抢占它的请求序号。
  if (background && loading.value) return
  const requestId = ++latestList
  if (!store.activeProjectId || !store.activeVersionId) {
    cases.value = []
    loading.value = false
    return
  }
  loading.value = !background
  try {
    const items = await testCasesApi.index(store.activeProjectId, store.activeVersionId, {
      requirement_id: filterReq.value || undefined,
      has_defect: filterDefect.value,
      dimension: filterDimension.value || undefined,
      priority: filterPriority.value || undefined,
      status: filterStatus.value || undefined,
    })
    if (requestId !== latestList) return
    // 任务更新时保留跨页勾选。若所选用例已失效，避免用旧数据发起批量操作。
    if (background && selectedCases.value.length) {
      const byId = new Map(filterCases(items).map(item => [item.id, item]))
      if (selectedCases.value.every(item => byId.has(item.id))) {
        selectedCases.value = selectedCases.value.map(item => byId.get(item.id)!)
      } else {
        clearCaseSelection()
        ElMessage.info('部分用例已不在当前列表中，请重新勾选。')
      }
    } else if (!background) {
      clearCaseSelection()
    }
    cases.value = items
    // 若 URL 指定了 ?case=<id>，自动打开抽屉
    if (!background && typeof route.query.case === 'string' && route.query.case) {
      const target = cases.value.find((c) => c.id === route.query.case || c.code === route.query.case)
      if (target && (!drawerCase.value || drawerCase.value.id !== target.id)) {
        if (route.query.tab === 'script' || route.query.tab === 'edit') {
          casePage.value = Math.floor(Math.max(0, filteredCases.value.indexOf(target)) / pageSize.value) + 1
        }
        void openCaseDrawer(target, route.query.tab === 'script' ? 'script' : 'edit')
      }
    }
  } catch (err) {
    if (requestId !== latestList || background) return
    cases.value = []
    ElMessage.error(err instanceof Error ? err.message : '加载测试用例失败')
  } finally {
    if (requestId === latestList) loading.value = false
  }
}

watch(
  () => route.query,
  (q) => {
    if (route.name !== 'test-cases') return
    if (typeof q.req === 'string') {
      filterReq.value = q.req
      moreFilters.value = true
    }
    if (typeof q.status === 'string') filterStatus.value = q.status
  },
  { immediate: true }
)

watch([() => store.activeProjectId, () => store.activeVersionId], (_, previous) => {
  if (previous.length) {
    detailRequest++
    caseDrawerOpen.value = false
    drawerCase.value = null
    filterReq.value = ''
    filterModule.value = undefined
    filterDefect.value = undefined
    moduleDialog.value = false
    projectModules.value = []
    cases.value = []
    requirements.value = []
    checklists.value = []
    rules.value = []
    accounts.value = []
    surfaces.value = []
    reviews.value = []
    if (route.query.req || route.query.case || route.query.generate) {
      void router.replace({ query: { ...route.query, req: undefined, case: undefined, generate: undefined } })
    }
  }
  void loadMeta()
}, { immediate: true })

watch(indexFilters, () => { void loadCases() }, { immediate: true })

// ---- AI 生成用例（支持关联需求、纯文字描述测试目的，或完全留空由 AI 基于已有资料自主生成）
const genDialog = ref(false)
const generating = ref(false)
const availableModels = ref<string[]>([])
const genForm = reactive({
  requirement_id: '',
  custom_prompt: '',
  dimensions: ['functional', 'ux', 'unit', 'security', 'integration'] as CaseDimension[],
  case_design_concurrency: 0,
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
  genForm.case_design_concurrency = 0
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
  if (generating.value) return
  generating.value = true
  try {
    const res = await testCasesApi.generate(store.activeProjectId, store.activeVersionId, {
      requirement_id: genForm.requirement_id || null,
      custom_prompt: genForm.custom_prompt.trim(),
      dimensions: genForm.dimensions,
      case_design_concurrency: genForm.case_design_concurrency || undefined,
      defer_review: genForm.defer_review,
      model: genForm.model || null,
    })
    genDialog.value = false
    ElMessage.success('已提交用例生成任务，可在标题栏的「AI 任务」查看进度。')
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
    label: '转换格式并补充场景（推荐）',
    desc: '保留原用例的测试目标，转换成平台格式，并补充异常输入、权限不足等容易遗漏的场景。',
  },
  {
    value: 'strict_1to1',
    label: '只整理原用例',
    desc: '逐条整理原用例的账号、测试入口、数据清理方式、预期结果和来源，不增加新场景。',
  },
  {
    value: 'expand_from_seeds',
    label: '根据已有用例扩展场景',
    desc: 'AI 会参考原用例、项目代码、业务规则和需求，为相关功能设计更多测试场景。',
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
  // 文件增删会连续触发预览，只有最后一次解析结果才能决定导入批次和默认勾选项。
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
    ElMessage.warning('请至少选择一条要导入的用例')
    return
  }
  if (!importGenForm.dimensions.length) {
    ElMessage.warning('请至少选择一个覆盖维度')
    return
  }
  if (importSubmitting.value) return
  importSubmitting.value = true
  try {
    // 全选时交给服务端处理整批。部分选择传原始条目编号，不能用筛选后的表格行号。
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
    ElMessage.success(`已提交导入任务，共 ${res.imported_count} 条历史用例${reqNote}`)
    await taskWorkbenchRef.value?.watchTask(res.task_id)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '提交导入任务失败')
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
const reviewCase = ref<CaseIndexItem | null>(null)
const triggeringReview = ref(false)
const reviewForm = reactive({
  requirement_id: '',
  checklist_id: '',
  auto_fix: true,
  model: '',
})

const reviewHistoryDrawer = ref(false)
const reviewCaseCodes = computed(() => new Map(cases.value.map(c => [c.id, c.code])))
const loadingReviews = ref(false)

function openReviewDialog(row?: CaseListItem) {
  if (!store.canWriteVersion || triggeringReview.value) return
  reviewCase.value = row ?? null
  reviewForm.requirement_id = row || selectedCases.value.length ? '' : filterReq.value || ''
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
  if (!reviewDialog.value || !store.canWriteVersion || triggeringReview.value) return
  const targets = reviewCase.value ? [reviewCase.value] : selectedCases.value
  const requirement = reviewCase.value ? null : reviewForm.requirement_id || null
  triggeringReview.value = true
  try {
    const res = await testCasesApi.review(store.activeProjectId, store.activeVersionId, {
      requirement_id: requirement,
      case_ids: !requirement && targets.length ? targets.map(c => c.id) : undefined,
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

async function handleApproveSelected(row?: CaseListItem) {
  if (!store.canWriteVersion || approving.value) return
  if (row ? row.status === 'approved' : approvalReason.value) return
  approving.value = true
  try {
    const res = await testCasesApi.approve(store.activeProjectId, store.activeVersionId, {
      case_ids: row ? [row.id] : selectedCases.value.map(c => c.id),
    })
    const regMsg = res.added_to_regression.length
      ? `，其中 ${res.added_to_regression.length} 条已加入版本回归`
      : ''
    ElMessage.success(`已确认 ${res.approved.length} 条用例并锁定预期结果${regMsg}`)
    // 保留当前范围内的勾选，方便继续生成脚本。
    await loadCases(true)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存评审结果失败')
  } finally {
    approving.value = false
  }
}

// ---- 生成可执行脚本
const generatingScripts = ref(false)
const { generatingIds, scriptBusyReason, markGenerating, refreshGeneration } = useScriptGeneration(
  () => store.activeProjectId, () => selectedCases.value,
)

async function handleGenerateScripts(row?: CaseListItem) {
  if (!store.canWriteVersion || generatingScripts.value) return
  if (row ? row.status !== 'approved' || generatingIds.value.has(row.id) : generationReason.value) return
  const ids = row ? [row.id] : selectedCases.value.map(c => c.id)
  const project = store.activeProjectId
  generatingScripts.value = true
  try {
    const res = await testCasesApi.generateScripts(project, store.activeVersionId, {
      case_ids: ids,
      kind: 'executable',
    })
    markGenerating(project, ids)
    ElMessage.success(`已开始生成自动化脚本（共 ${ids.length} 条用例）`)
    await taskWorkbenchRef.value?.watchTask(res.task_id)
  } catch (err) {
    void refreshGeneration()
    ElMessage.error(err instanceof Error ? err.message : '启动脚本生成失败')
  } finally {
    generatingScripts.value = false
  }
}

// ---- 执行所选用例或单/多需求批量执行
const runDialog = ref(false)
const runCase = ref<CaseIndexItem | null>(null)
const triggeringRun = ref(false)
const runMode = ref<'selected' | 'requirements'>('selected')
const runReqIds = ref<string[]>([])
const runAutoDiagnose = ref(true)

// 预检沿用正式执行的脚本匹配规则，不能只凭当前页的「最新脚本」判断跨页选择。
const accessReason = computed(() => !store.canEdit ? '当前账号只有查看权限'
  : !store.canWriteVersion ? '请先选择项目和子版本' : '')
const selectionReason = computed(() => accessReason.value || (!selectedCases.value.length ? '请先勾选用例' : ''))

type RunScope = { case_ids: string[] } | { requirement_ids: string[] }

function useRunCheck(getScope: () => RunScope | null) {
  const scope = computed(() => store.canWriteVersion ? getScope() : null)
  const result = ref<RunCheck | null>(null)
  const error = ref('')
  watch([scope, () => store.activeProjectId, () => store.activeVersionId], async ([target, project, version], _, onCleanup) => {
    result.value = null
    error.value = ''
    if (!target || !project || !version) return
    const controller = new AbortController()
    onCleanup(() => controller.abort())
    try {
      const check = await runsApi.check(project, version, target, controller.signal)
      if (!controller.signal.aborted) result.value = check
    } catch {
      if (!controller.signal.aborted) error.value = '核对失败，请刷新用例后重试'
    }
  })
  const reason = computed(() => accessReason.value || (!scope.value ? '请先勾选用例' : '')
    || error.value || (!result.value ? '正在核对用例与脚本' : ''))
  return reactive({ scope, result, error, reason })
}

// 行内操作和按需求执行单独预检，避免覆盖跨页勾选的核对结果。
const batchCheck = useRunCheck(() => selectedCases.value.length ? { case_ids: selectedCases.value.map(c => c.id) } : null)
const dialogCheck = useRunCheck(() => {
  if (!runDialog.value) return null
  if (runCase.value) return { case_ids: [runCase.value.id] }
  return runMode.value === 'requirements' ? { requirement_ids: [...runReqIds.value] } : null
})
const activeCheck = computed(() => dialogCheck.scope ? dialogCheck : batchCheck)
watch([() => store.activeProjectId, () => store.activeVersionId], () => {
  runDialog.value = false
  reviewDialog.value = false
})

const approvalReason = computed(() => batchCheck.reason
  || (!batchCheck.result?.unapproved ? '所选用例已全部生效' : ''))
const generationReason = computed(() => batchCheck.reason
  || (batchCheck.result?.unapproved ? `请先确认生效（${batchCheck.result.unapproved} 条未生效）` : scriptBusyReason.value))

function runBlockedReason({ reason, result }: ReturnType<typeof useRunCheck>) {
  if (reason || !result) return reason
  if (!result.total) return '当前范围没有已生效的用例'
  if (result.unapproved) return `请先确认生效（${result.unapproved} 条未生效）`
  if (result.unverified) return `${result.unverified} 条脚本待验证，请重新生成并完成验证`
  if (result.stale || result.missing) {
    const reasons = [result.missing && `${result.missing} 条缺少脚本`, result.stale && `${result.stale} 条脚本已过期`]
    return reasons.filter(Boolean).join('，') + (result.stale ? '，请重新生成脚本' : '，请先生成脚本')
  }
  return result.ready === result.total ? '' : '请先生成有效脚本'
}
const executionReason = computed(() => runBlockedReason(activeCheck.value))

const flowSteps = computed(() => {
  const check = batchCheck.result
  let runHint = '运行脚本并查看结果'
  if (batchCheck.error) runHint = '请刷新后重试'
  else if (check?.unapproved) runHint = '生效后需有可用脚本'
  else if (check?.unverified) runHint = '待验证，需重新生成'
  else if (check?.stale) runHint = '脚本过期，需重新生成'
  else if (check?.missing) runHint = '请先生成脚本'
  return [
    {
      label: 'AI 辅助评审', hint: '可选，也可人工核对', scopeLink: '按需求评审',
      reason: selectionReason.value, action: openReviewDialog,
    },
    {
      label: '确认生效', hint: check && !check.unapproved ? '已锁定预期结果' : '核对后锁定预期结果',
      reason: approvalReason.value, action: handleApproveSelected, busy: approving.value,
    },
    {
      label: '生成脚本', hint: scriptBusyReason.value ? '已有脚本生成任务' : check?.unapproved ? '请先确认生效' : 'AI 编写并试跑脚本',
      reason: generationReason.value, action: handleGenerateScripts, busy: generatingScripts.value,
    },
    {
      label: '执行用例', hint: runHint, scopeLink: '按需求批量执行', primary: true,
      reason: runBlockedReason(batchCheck), action: openRunDialog,
    },
  ]
})

function rowRunHint(row: CaseListItem) {
  if (row.status !== 'approved') return '请先确认生效'
  if (!row.latest_script) return '请先生成脚本'
  return ''
}

function openRunDialog(row?: CaseListItem) {
  if (!store.canWriteVersion || triggeringRun.value) return
  runCase.value = row ?? null
  runMode.value = row || selectedCases.value.length ? 'selected' : 'requirements'
  runReqIds.value = filterReq.value ? [filterReq.value] : requirements.value.slice(0, 1).map((r) => r.id)
  runAutoDiagnose.value = true
  runDialog.value = true
}

async function submitRun() {
  const { scope, result } = activeCheck.value
  if (!runDialog.value || triggeringRun.value || executionReason.value || !result || !scope) return
  const payload = { kind: 'requirement' as const, ...scope, auto_diagnose: runAutoDiagnose.value }
  triggeringRun.value = true
  try {
    const res = await runsApi.trigger(store.activeProjectId, store.activeVersionId, payload)
    runDialog.value = false
    if (res.skipped_count) ElMessage.warning(`已开始执行 ${res.case_count} 条，另有 ${res.skipped_count} 条缺少有效脚本，已跳过`)
    else ElMessage.success(`已开始执行测试（共 ${res.case_count} 条用例）`)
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

watch([() => caseDrawerOpen.value && caseDrawerTab.value === 'edit', moduleDialog], async ([editing, assigning], _, onCleanup) => {
  if ((!editing && !assigning) || !store.canEdit || !store.activeProjectId) return
  let current = true
  onCleanup(() => { current = false })
  try {
    const modules = await testCasesApi.modules(store.activeProjectId)
    if (current) projectModules.value = modules
  } catch {
    if (current) ElMessage.warning('加载项目模块失败，仍可手动填写模块名称')
  }
})

const stepSections = [
  { field: 'preconditions_text', title: '前置条件', placeholder: '执行前需要满足的条件' },
  { field: 'setup_steps_text', title: '测试数据准备', placeholder: '通过业务接口准备测试数据，统一带项目前缀' },
  { field: 'steps_text', title: '测试操作步骤', placeholder: '按执行顺序填写操作步骤' },
  { field: 'teardown_steps_text', title: '测试数据清理', placeholder: '执行后自动调用删除接口，清理本次测试数据' },
] as const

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
const requiresBrowser = computed(() => caseForm.kinds.includes('ui') || caseForm.expectations.some(e => e.check === 'ui'))
watch([requiresBrowser, () => caseForm.regression_kind], ([required, mode]) => {
  if (required) caseForm.regression_kind = 'ui'
  if (required || mode === 'ui') scriptForm.kind = 'executable'
})
const savingScript = ref(false)
const guardErrors = ref<string[]>([])

function openNewCaseDrawer() {
  detailRequest++
  isNewCase.value = true
  drawerCase.value = null
  caseDrawerTab.value = 'edit'
  caseForm.requirement_id = filterReq.value || requirements.value[0]?.id || null
  caseForm.title = ''
  const path = filterModule.value
  caseForm.module = path ? cases.value.find(row => modulePath(row.module) === path)?.module || path : ''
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

async function openCaseDrawer(item: CaseIndexItem, tab: 'edit' | 'defects' | 'runs' | 'script' = 'edit') {
  const token = ++detailRequest
  const { activeProjectId, activeVersionId } = store
  if (!activeProjectId || !activeVersionId) return
  let row: TestCaseItem
  try {
    row = await testCasesApi.detail(activeProjectId, activeVersionId, item.id)
  } catch (err) {
    if (token === detailRequest) ElMessage.error(err instanceof Error ? err.message : '加载用例详情失败')
    return
  }
  if (token !== detailRequest || activeProjectId !== store.activeProjectId || activeVersionId !== store.activeVersionId) return
  isNewCase.value = false
  drawerCase.value = row
  caseDrawerTab.value = tab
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
  caseForm.regression_kind = requiresBrowser.value ? 'ui' : row.regression_kind || 'api'

  scriptForm.filename = row.latest_script?.filename || `test_${row.code.toLowerCase().replace(/[^a-z0-9]+/g, '_')}.py`
  scriptForm.kind = caseForm.regression_kind === 'ui' ? 'executable'
    : row.latest_script?.kind || (row.baseline_regression || row.in_regression ? 'regression_api' : 'executable')
  scriptForm.source_code = row.latest_script?.source_code || ''
  scriptForm.change_reason = '手动编辑脚本'
  guardErrors.value = []

  caseDrawerOpen.value = true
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

async function saveCase() {
  if (!store.activeProjectId || !store.activeVersionId) return
  const steps = caseLines(caseForm.steps_text)
  if (!caseForm.title.trim() || !steps.length) {
    ElMessage.warning('请填写用例标题和至少一条操作步骤')
    return
  }
  // 脚本断言按预期 ID 关联。编辑或重排时保留已有 ID，只为未编号的预期补号。
  const expectations: CaseExpectation[] = caseForm.expectations
    .filter((e) => e.text.trim())
    .map((e, i) => ({
      id: e.id.trim() || `E${i + 1}`,
      check: e.check || 'api',
      text: e.text.trim(),
      key_values: e.key_values_text
        .split(/[,，\n]+/)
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
    preconditions: caseLines(caseForm.preconditions_text),
    setup_steps: caseLines(caseForm.setup_steps_text),
    steps,
    teardown_steps: caseLines(caseForm.teardown_steps_text),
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
    const current = drawerCase.value
    const res = await testCasesApi.saveScript(store.activeProjectId, store.activeVersionId, current.id, {
      filename: scriptForm.filename.trim() || 'test_case.py',
      source_code: scriptForm.source_code,
      kind: scriptForm.kind,
      change_reason: scriptForm.change_reason.trim() || '手动编辑',
    })
    ElMessage.success(`脚本通过防篡改检查，已保存为 v${res.version}`)
    await loadCases()
    if (drawerCase.value === current) {
      try {
        const fresh = await testCasesApi.detail(store.activeProjectId, store.activeVersionId, current.id)
        if (drawerCase.value === current) drawerCase.value = fresh
      } catch {
        ElMessage.warning('脚本已保存，请重新打开详情查看最新版本')
      }
    }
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

function regressionAction(row: CaseListItem) {
  if (row.baseline_regression) return '移出核心回归'
  const state = row.baseline_readiness
  if (state?.runnable) return '加入核心回归'
  const reason = state?.status === 'missing' ? '缺少脚本' : state?.status === 'stale' ? '脚本已失效' : '脚本待验证'
  return `加入核心回归（${reason}）`
}

async function toggleRegression(row: CaseListItem) {
  if (!store.activeProjectId) return
  if (!row.baseline_regression && (row.status !== 'approved' || row.priority !== 'P0')) {
    ElMessage.warning('只有已评审通过的 P0 用例才能加入核心回归列表')
    return
  }
  const next = !row.baseline_regression
  if (next && !row.baseline_readiness?.runnable) {
    ElMessage.warning(row.baseline_readiness?.reason || '请先验证自动化脚本')
    return
  }
  try {
    await testCasesApi.toggleBaselineRegression(store.activeProjectId, row.id, next)
    await loadCases()
    ElMessage.success(next ? `已将 ${row.code} 加入核心回归列表` : `已将 ${row.code} 移出核心回归列表`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '更新核心回归状态失败')
  }
}

async function deleteCase(row: CaseListItem) {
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
    <WorkspacePanel title="测试用例" :icon="ClipboardList" :badge="caseCount"
      hint="点击标题查看完整用例。勾选后可跨页批量操作，切换筛选会清空选择。AI 评审可选，确认生效后可生成并执行脚本。">
      <template #tasks>
        <PageTaskWorkbench
          ref="taskWorkbenchRef"
          :project-id="store.activeProjectId"
          :version-id="store.activeVersionId"
          scope="test_cases"
          title="用例 AI 任务"
          @task-completed="onTaskDone"
          @task-progress="onTaskProgress"
        />
      </template>
      <template #tools>
        <el-dropdown trigger="click" placement="bottom-end">
          <el-button text class="more-actions" aria-label="更多用例操作">
            更多<ChevronDown :size="14" aria-hidden="true" />
          </el-button>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item :icon="List" :disabled="!store.activeProjectId" @click="openChecklistDrawer">
                <span>AI 评审清单<small class="menu-hint">设置 AI 要检查的内容</small></span>
              </el-dropdown-item>
              <el-dropdown-item :icon="DocumentChecked" :disabled="!store.activeVersionId" @click="openReviewHistory">
                <span>AI 评审记录<small class="menu-hint">查看问题、建议和漏测场景</small></span>
              </el-dropdown-item>
              <el-dropdown-item divided :icon="Download" :disabled="!cases.length" @click="openExportDialog">批量导出 Excel</el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
      </template>
      <template #actions>
        <el-button :icon="Upload" aria-label="导入用例" :disabled="!store.canWriteVersion" @click="openImportCasesDialog">
          导入<span class="case-suffix">用例</span>
        </el-button>
        <el-button :icon="Add" aria-label="新建用例" :disabled="!store.canWriteVersion" @click="openNewCaseDrawer">
          新建<span class="case-suffix">用例</span>
        </el-button>
        <el-button type="primary" :icon="Sparkles" aria-label="AI 生成用例" :disabled="!store.canWriteVersion" @click="openGenerateDialog">
          AI 生成<span class="case-suffix">用例</span>
        </el-button>
      </template>
      <VersionWriteHint action="新建、导入、AI 生成、评审或执行用例" />

      <div class="case-panel">
        <div class="case-tools">
          <div class="view-tabs" role="group" aria-label="用例视图">
            <button type="button" :aria-pressed="!groupByModule" @click="groupByModule = false">
              <ClipboardList :size="16" />全部用例
            </button>
            <button type="button" :aria-pressed="groupByModule" @click="groupByModule = true">
              <Folder :size="16" />按模块分组
            </button>
          </div>
          <span v-if="!selectedCases.length && !accessReason" class="scope-actions">
            <template v-for="step in flowSteps" :key="step.label">
              <el-button v-if="step.scopeLink" text @click="step.action()">{{ step.scopeLink }}</el-button>
            </template>
          </span>
          <el-input v-model="filterKeyword" :prefix-icon="Search" clearable placeholder="搜索编号、标题或模块" aria-label="搜索用例" />
          <el-select v-model="filterStatus" clearable placeholder="用例状态" aria-label="用例状态" class="status-filter">
            <el-option label="待评审" value="in_review" />
            <el-option label="已生效" value="approved" />
            <el-option label="需重新核对" value="rule_changed" />
            <el-option label="草稿" value="draft" />
            <el-option label="已淘汰" value="rejected" />
          </el-select>
          <el-button :icon="ListFilter" :aria-expanded="moreFilters" aria-controls="case-filters"
            :type="moreFilters || extraFilterCount ? 'primary' : 'default'" plain @click="moreFilters = !moreFilters">
            筛选{{ extraFilterCount ? ' · ' + extraFilterCount : '' }}
          </el-button>
          <el-tooltip content="刷新用例" :show-after="350" :trigger="['hover', 'focus']">
            <el-button :icon="Refresh" aria-label="刷新用例" @click="refreshGeneration(); loadCases()" />
          </el-tooltip>
        </div>
        <div v-show="moreFilters" id="case-filters" class="case-filters">
          <el-select v-model="filterModule" clearable filterable placeholder="产品模块" aria-label="产品模块"
            :empty-values="[null, undefined]">
            <el-option label="未归类" value="" />
            <el-option v-for="path in moduleOptions" :key="path" :label="path" :value="path" />
          </el-select>
          <el-select v-model="filterDefect" clearable placeholder="Bug 关联" aria-label="Bug 关联">
            <el-option label="有关联 Bug" :value="true" />
            <el-option label="无关联 Bug" :value="false" />
          </el-select>
          <el-select v-model="filterDimension" clearable placeholder="测试维度" aria-label="测试维度">
            <el-option v-for="d in DIMENSION_OPTIONS" :key="d.value" :label="d.label" :value="d.value" />
          </el-select>
          <el-select v-model="filterPriority" clearable placeholder="优先级" aria-label="优先级">
            <el-option v-for="p in PRIORITY_OPTIONS" :key="p" :label="p" :value="p" />
          </el-select>
          <el-select v-model="filterReq" clearable placeholder="按需求筛选" aria-label="按需求筛选">
            <el-option v-for="r in requirements" :key="r.id" :label="`${r.code} ${r.title}`" :value="r.id" />
          </el-select>
        </div>
        <div v-if="moreFilters || hasActiveFilters || showTechnical" class="filter-group">
          <el-checkbox v-if="(moreFilters || showTechnical) && !narrow" v-model="showTechnical">显示需求、追溯、回归与脚本验证信息</el-checkbox>
          <el-button v-if="hasActiveFilters" link type="primary" @click="resetFilters">重置筛选</el-button>
        </div>
        <el-table
          ref="caseTableRef"
          v-loading="loading || pageLoading"
          class="clickable-table"
          :data="pageCases"
          :span-method="groupByModule ? moduleSpan : undefined"
          row-key="id"
          @selection-change="(rows: CaseListItem[]) => (selectedCases = rows)"
          @row-click="(row: CaseListItem) => openCaseDrawer(row)"
        >
          <template #empty>
            <div v-if="!loading" class="case-empty" role="status">
              <strong>{{ hasActiveFilters ? '没有匹配的用例' : '暂无测试用例' }}</strong>
              <span v-if="hasActiveFilters">请调整关键词或重置筛选条件。</span>
              <span v-else-if="store.canWriteVersion">可在右上方导入已有用例、手动新建或使用 AI 生成用例。</span>
            </div>
          </template>
          <el-table-column type="selection" :reserve-selection="true" width="44" />
          <el-table-column v-if="groupByModule" column-key="module" class-name="module-group" label="产品模块" width="136">
            <template #default="{ row }">
              <el-tooltip :content="'仅看模块 · ' + (row.module || '未归类')" :show-after="350" :trigger="['hover', 'focus']">
                <button type="button" class="module-filter" @click.stop="filterModule = modulePath(row.module); moreFilters = true">
                  <Folder :size="15" />{{ row.module || '未归类' }}
                </button>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column v-if="!compactCases" prop="code" label="用例编号" width="132">
            <template #default="{ row }">
              <span class="mono" style="font-weight: 600; color: var(--primary)">{{ row.code }}</span>
            </template>
          </el-table-column>
          <el-table-column label="用例标题" :min-width="narrow ? 128 : 188">
            <template #default="{ row }">
              <el-tooltip :content="row.title" :trigger="['hover','focus']" :show-after="450" placement="top-start">
                <button type="button" class="case-title" @click.stop="openCaseDrawer(row)">{{ row.title }}</button>
              </el-tooltip>
              <span v-if="phone" class="status-pill" :class="CASE_STATUS_MAP[row.status]?.pill || 'pill-muted'">
                {{ CASE_STATUS_MAP[row.status]?.label || row.status }}
              </span>
              <div v-if="!groupByModule || compactCases || showTechnical" class="case-sub">
                <span v-if="compactCases" class="mono">{{ row.code }}</span>
                <span v-if="denseCases" class="priority" :class="'priority-' + row.priority">{{ row.priority }}</span>
                <el-button v-if="denseCases && row.defect_count" link type="primary" class="case-defects"
                  :aria-label="`查看 ${row.code} 关联的 ${row.defect_count} 个 Bug`" @click.stop="openCaseDrawer(row, 'defects')">
                  <Bug :size="15" aria-hidden="true" />{{ row.defect_count }}
                </el-button>
                <span v-if="compactCases && !narrow">{{ DIMENSION_LABELS[row.dimension] || row.dimension }}</span>
                <template v-if="!groupByModule">
                  <Folder :size="13" aria-hidden="true" />
                  <span class="module-name" :title="row.module">{{ row.module?.trim() || '未归类' }}</span>
                </template>
                <span v-if="showTechnical && row.requirement_id && reqTitleMap[row.requirement_id]"> · {{ reqTitleMap[row.requirement_id] }}</span>
              </div>
              <div v-if="showTechnical && !narrow && hasTrace(row.trace)" class="trace-tags">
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
          <el-table-column v-if="!denseCases" label="关联 Bug" width="94" align="center">
            <template #default="{ row }">
              <el-button v-if="row.defect_count" link type="primary" class="case-defects"
                :aria-label="`查看 ${row.code} 关联的 ${row.defect_count} 个 Bug`" @click.stop="openCaseDrawer(row, 'defects')">
                <Bug :size="15" aria-hidden="true" />{{ row.defect_count }} 个
              </el-button>
              <span v-else class="muted-meta">未关联</span>
            </template>
          </el-table-column>
          <el-table-column v-if="!denseCases" label="优先级" width="72" align="center">
            <template #default="{ row }">
              <span class="priority" :class="'priority-' + row.priority">{{ row.priority }}</span>
            </template>
          </el-table-column>
          <el-table-column v-if="!compactCases" label="维度" width="92">
            <template #default="{ row }">
              <span>{{ DIMENSION_LABELS[row.dimension] || row.dimension }}</span>
            </template>
          </el-table-column>
          <el-table-column v-if="!phone" label="用例状态" width="112" align="center">
            <template #default="{ row }">
              <span class="status-pill" :class="CASE_STATUS_MAP[row.status]?.pill || 'pill-muted'">
                <span class="status-dot" />
                {{ CASE_STATUS_MAP[row.status]?.label || row.status }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="自动化脚本" width="140">
            <template #default="{ row }">
              <span v-if="generatingIds.has(row.id)" class="status-pill pill-primary">脚本生成中</span>
              <button v-else-if="row.latest_script" type="button" class="case-activity"
                :aria-label="`查看 ${row.code} 的脚本 v${row.latest_script.version}，生成于 ${formatTime(row.latest_script.created_at)}`"
                @click.stop="openCaseDrawer(row, 'script')">
                <span>已生成 · v{{ row.latest_script.version }}</span>
                <time class="num" :datetime="row.latest_script.created_at">{{ formatTime(row.latest_script.created_at) }}</time>
              </button>
              <span v-else class="muted-meta">未生成</span>
              <div v-if="showTechnical && !narrow" class="script-checks">
                <span v-if="row.baseline_regression" class="status-pill pill-primary">
                  核心回归 · {{ row.regression_kind === 'api' ? '接口' : 'UI' }}
                </span>
                <el-tooltip v-if="row.latest_script" :disabled="!row.latest_script.verification_note"
                  :content="row.latest_script.verification_note || ''" placement="top">
                  <span class="status-pill" :class="scriptVerificationMeta(row.latest_script.verification_status).pill">
                    {{ scriptVerificationMeta(row.latest_script.verification_status).label }}
                  </span>
                </el-tooltip>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="最近执行" width="144">
            <template #default="{ row }">
              <button v-if="row.latest_run" type="button" class="case-activity" :data-tone="resultStatus(row.latest_run).pill" :title="resultStatus(row.latest_run).note"
                :aria-label="`查看 ${row.code} 的执行记录，最近执行 ${formatTime(row.latest_run.started_at)}，${resultStatus(row.latest_run).label}，脚本 v${row.latest_run.script_version}`"
                @click.stop="openCaseDrawer(row, 'runs')">
                <span>{{ resultStatus(row.latest_run).label }} · v{{ row.latest_run.script_version }}</span>
                <time class="num" :datetime="row.latest_run.started_at">{{ formatTime(row.latest_run.started_at) }}</time>
              </button>
              <span v-else class="muted-meta">未执行</span>
            </template>
          </el-table-column>
          <el-table-column v-if="store.canEdit" label="操作" fixed="right" :width="store.canWriteVersion ? 136 : 70" align="right">
            <template #default="{ row }">
              <div class="row-actions" @click.stop>
                <template v-if="store.canWriteVersion">
                  <el-button v-if="row.status !== 'approved'" link type="primary" :disabled="approving"
                    @click="handleApproveSelected(row)">确认生效</el-button>
                  <el-button v-else-if="!row.latest_script" link type="primary" :disabled="generatingScripts || generatingIds.has(row.id)"
                    @click="handleGenerateScripts(row)">{{ generatingIds.has(row.id) ? '生成中' : '生成脚本' }}</el-button>
                  <el-button v-else link type="primary" :disabled="triggeringRun" @click="openRunDialog(row)">执行</el-button>
                </template>
                <el-dropdown trigger="click" @click.stop>
                  <el-button link :icon="Ellipsis" :aria-label="row.code + ' 更多操作'" @click.stop />
                  <template #dropdown>
                    <el-dropdown-menu>
                      <el-dropdown-item :icon="Edit" @click="openCaseDrawer(row)">查看详情</el-dropdown-item>
                      <template v-if="store.canWriteVersion">
                        <el-dropdown-item :disabled="triggeringReview" @click="openReviewDialog(row)">AI 评审</el-dropdown-item>
                        <el-dropdown-item v-if="row.status === 'approved' && row.latest_script"
                          :disabled="generatingScripts || generatingIds.has(row.id)"
                          @click="handleGenerateScripts(row)">重新生成脚本</el-dropdown-item>
                        <el-dropdown-item v-if="rowRunHint(row)" disabled>执行 · {{ rowRunHint(row) }}</el-dropdown-item>
                      </template>
                      <el-dropdown-item v-if="row.baseline_regression || (row.status === 'approved' && row.priority === 'P0')"
                        :disabled="!row.baseline_regression && !row.baseline_readiness?.runnable" @click="toggleRegression(row)">
                        {{ regressionAction(row) }}
                      </el-dropdown-item>
                      <el-dropdown-item :icon="Delete" @click="deleteCase(row)">删除</el-dropdown-item>
                    </el-dropdown-menu>
                  </template>
                </el-dropdown>
              </div>
            </template>
          </el-table-column>
        </el-table>
        <el-pagination v-if="filteredCases.length" v-model:current-page="casePage" v-model:page-size="pageSize" :total="filteredCases.length"
          :pager-count="narrow ? 5 : 7" :page-sizes="[10, 20, 50, 100]" :layout="narrow ? 'prev, pager, next, total' : 'total, sizes, ->, prev, pager, next'" />
        <section v-if="selectedCases.length" class="case-workflow" aria-label="批量操作">
          <strong role="status">已选 {{ selectedCases.length }} 条
            <span v-if="selectedElsewhere">（其他页 {{ selectedElsewhere }} 条）</span>
          </strong>
          <el-button v-if="store.canWriteVersion" text @click="openModuleDialog">设置模块</el-button>
          <template v-for="step in flowSteps" :key="step.label">
            <el-tooltip :content="step.reason || step.hint" :trigger="['hover', 'focus']" :show-after="280" placement="top">
              <span class="flow-action" :tabindex="step.reason ? 0 : undefined"
                :aria-label="step.reason ? step.label + '，' + step.reason : undefined">
                <el-button :type="step.primary && !step.reason ? 'primary' : 'default'" :disabled="!!step.reason"
                  :loading="step.busy" @click="step.action()">{{ step.label }}</el-button>
              </span>
            </el-tooltip>
          </template>
          <el-button link type="primary" @click="clearCaseSelection">清空选择</el-button>
        </section>
      </div>
    </WorkspacePanel>

    <!-- AI 生成用例弹窗（支持不选需求 + 用文字描述测试目的由 AI 结合已知资料自主生成） -->
    <el-dialog v-model="genDialog" title="AI 生成测试用例" width="var(--dialog-form)" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="目标需求（选填）">
          <el-select
            v-model="genForm.requirement_id"
            clearable
            style="width: 100%"
            placeholder="不限定需求，使用项目资料"
          >
            <el-option v-for="r in requirements" :key="r.id" :label="`${r.code} ${r.title}`" :value="r.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="重点测试什么（选填）">
          <el-input
            v-model="genForm.custom_prompt"
            type="textarea"
            :rows="4"
            placeholder="例如，批量导入订单时，检查重复订单号、空金额和无权限操作。&#10;如果不选需求也不填说明，AI 会根据业务规则、知识库和代码生成用例。"
          />
        </el-form-item>
        <el-form-item label="覆盖维度">
          <el-checkbox-group v-model="genForm.dimensions">
            <el-checkbox v-for="d in DIMENSION_OPTIONS" :key="d.value" :value="d.value">{{ d.label }}</el-checkbox>
          </el-checkbox-group>
        </el-form-item>
        <el-form-item label="用例生成并发上限">
          <ConcurrencySelect v-model="genForm.case_design_concurrency" label="用例生成并发上限" />
          <span style="margin-left: 12px; font-size: 12px; color: var(--text-muted)">
            优先按业务模块分组。指定多路后，单模块也可按所选维度分组。
          </span>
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
              AI 会根据需求复杂度、涉及的页面和接口、业务规则及风险决定生成多少条用例。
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
    <el-dialog v-model="importDialog" title="导入历史用例" width="var(--dialog-table)" destroy-on-close>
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
              支持华为云 CodeArts TestPlan 导出表、禅道 / TAPD / 通用 <code>.xlsx</code>、<code>.csv</code>、<code>.xmind</code>、<code>.docx</code>、<code>.md</code>、<code>.txt</code>、<code>.json</code>；AI 会参考项目代码、数据库、业务规则和测试账号，整理出测试步骤和可核对的预期结果。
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
            已读取文档。AI 将识别其中的测试场景，并转成平台用例。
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
          <el-form-item label="导入方式">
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

          <el-form-item label="补充说明原用例对应的账号和测试入口（可选）" style="margin-top: 10px">
            <el-input
              v-model="importGenForm.custom_prompt"
              type="textarea"
              :rows="3"
              placeholder="例如：原用例里的「用户A」对应企管管理员账号、「用户B」对应普通员工账号；请检查接口返回码、敏感词拦截结果和数据库中保存的数据。"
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
          开始导入
        </el-button>
      </template>
    </el-dialog>

    <!-- AI 辅助评审弹窗 -->
    <el-dialog v-model="reviewDialog" title="AI 辅助评审测试用例" width="var(--dialog-short)" destroy-on-close>
      <el-form label-position="top">
        <el-form-item v-if="reviewCase" label="本次仅评审此用例">
          <div class="single-case"><strong class="mono">{{ reviewCase.code }}</strong>{{ reviewCase.title }}</div>
        </el-form-item>
        <el-form-item v-else label="待评审需求（选填）">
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
          <el-form-item label="AI 评审清单">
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
        <div class="strategy-note review-tip">在「更多」中可配置 AI 评审清单。评审完成后，打开「更多 → AI 评审记录」查看问题和修订建议。</div>
        <el-form-item label="自动修改策略">
          <el-switch
            v-model="reviewForm.auto_fix"
            aria-label="允许 AI 修改草稿用例"
            active-text="自动修改草稿"
          />
          <div class="strategy-note">{{ reviewForm.auto_fix ? '发现严重问题时，AI 会直接修改草稿用例。' : '仅提供评审意见和漏测场景，由人工决定是否修改。' }}</div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="reviewDialog = false">取消</el-button>
        <el-button type="primary" :icon="Cpu" :loading="triggeringReview" @click="submitReview">开始评审</el-button>
      </template>
    </el-dialog>

    <!-- 执行测试用例弹窗 -->
    <el-dialog v-model="runDialog" title="执行测试用例" width="var(--dialog-short)" destroy-on-close>
      <el-form label-position="top">
        <div class="selection-banner" style="margin-bottom: 14px" role="status">
          {{ store.activeProject?.name }} · {{ store.activeVersionLabel }} ·
          {{ executionReason || `本次执行 ${activeCheck.result?.total} 条用例` }}
        </div>
        <el-form-item v-if="runCase" label="本次仅执行此用例">
          <div class="single-case"><strong class="mono">{{ runCase.code }}</strong>{{ runCase.title }}</div>
        </el-form-item>
        <el-form-item v-else label="执行范围">
          <el-radio-group v-model="runMode">
            <el-radio value="selected" :disabled="!selectedCases.length">执行当前已勾选的用例（{{ selectedCases.length }} 条）</el-radio>
            <el-radio value="requirements">按需求批量执行已生效用例（支持多选）</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item v-if="!runCase && runMode === 'requirements'" label="选择需求（留空则执行本版本全部已生效用例）">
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
        <el-button type="primary" :icon="VideoPlay" :loading="triggeringRun" :disabled="!!executionReason" @click="submitRun">立即执行</el-button>
      </template>
    </el-dialog>

    <!-- 自定义评审清单抽屉 -->
    <el-drawer v-model="checklistDrawer" title="AI 评审清单" size="var(--drawer-detail)" destroy-on-close>
      <div class="checklist-layout">
        <div class="strategy-note">在「AI 辅助评审」中选择清单，AI 会按启用的检查项和额外要求核对用例，例如是否覆盖满减边界、预期金额是否明确。保存清单不会启动评审。</div>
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
          <el-button v-if="store.canEdit" size="small" :icon="Plus" @click="startNewChecklist">新建清单</el-button>
        </div>

        <el-form label-position="top" :disabled="!store.canEdit">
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
                <el-input v-model="item.id" aria-label="检查项编号" size="small" placeholder="CK-1" />
                <el-input v-model="item.title" aria-label="检查项标题" size="small" placeholder="检查项标题" />
                <el-select v-model="item.severity" aria-label="严重程度" size="small">
                  <el-option label="阻断项" value="blocking" />
                  <el-option label="建议项" value="advisory" />
                </el-select>
                <el-switch v-model="item.enabled" aria-label="启用检查项" size="small" />
                <el-button text type="danger" size="small" :icon="Delete" aria-label="移除检查项" @click="removeChecklistItem(idx)" />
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
    <el-drawer v-model="reviewHistoryDrawer" title="AI 评审记录" size="var(--drawer-detail)" destroy-on-close>
      <div v-loading="loadingReviews" class="review-history-body">
        <div class="strategy-note">查看 AI 发现的问题、修订建议和漏测场景。评审通过后，仍需在用例列表中点击「确认生效」锁定预期结果。</div>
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
          <MarkdownViewer v-if="rev.summary" ai class="review-summary" :content="rev.summary" />

          <el-table v-if="rev.items?.length" :data="rev.items" size="small" border stripe>
            <el-table-column label="用例编号" width="140">
              <template #default="{ row }">
                <span class="mono" style="font-weight: 600">{{ row.case_code || row.test_case_code || reviewCaseCodes.get(row.test_case_id) || row.test_case_id || '-' }}</span>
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
                  <li v-for="(iss, i) in row.issues" :key="i"><MarkdownViewer ai :content="iss" /></li>
                </ul>
                <span v-else style="color: var(--text-muted)">无</span>
              </template>
            </el-table-column>
            <el-table-column label="修订建议" min-width="180">
              <template #default="{ row }">
                <ul v-if="Array.isArray(row.suggestions) && row.suggestions.length" class="mini-bullet-list">
                  <li v-for="(sg, i) in row.suggestions" :key="i"><MarkdownViewer ai :content="sg" /></li>
                </ul>
                <MarkdownViewer v-else-if="!Array.isArray(row.suggestions) && (row.suggestion || row.suggestions)"
                  ai :content="row.suggestion || row.suggestions" />
                <span v-else>-</span>
              </template>
            </el-table-column>
          </el-table>

          <div v-if="rev.missing_scenarios?.length" class="missing-box">
            <div class="missing-title">AI 提醒可能遗漏的测试场景</div>
            <ul class="missing-list">
              <li v-for="(ms, idx) in rev.missing_scenarios" :key="idx">
                <MarkdownViewer ai :content="typeof ms === 'string' ? ms : [ms.title, ms.description].filter(Boolean).join('\n\n')" />
              </li>
            </ul>
          </div>
        </div>
        <el-empty v-if="!loadingReviews && !reviews.length" description="当前版本暂无 AI 评审记录。勾选用例后，可在底部选择「AI 辅助评审」。" />
      </div>
    </el-drawer>

    <el-dialog v-model="moduleDialog" title="设置产品模块" width="var(--dialog-compact)" destroy-on-close>
      <el-form label-position="top" @submit.prevent="assignModule">
        <el-form-item :label="`将已选的 ${selectedCases.length} 条用例归入`">
          <el-autocomplete v-model="targetModule" :fetch-suggestions="suggestModules" :disabled="clearModule"
            maxlength="128" clearable placeholder="选择或输入模块，如 订单 / 退款" style="width: 100%" />
        </el-form-item>
        <el-checkbox v-model="clearModule">移除模块，设为未归类</el-checkbox>
        <div class="muted-meta">仅修改模块，保留用例的评审状态。</div>
      </el-form>
      <template #footer>
        <el-button @click="moduleDialog = false">取消</el-button>
        <el-button type="primary" :loading="savingModule" @click="assignModule"
          :disabled="!selectedCases.length || (!clearModule && !targetModule.trim())">保存</el-button>
      </template>
    </el-dialog>

    <!-- 用例详情、预期编辑、脚本与执行记录抽屉 -->
    <el-drawer
      v-model="caseDrawerOpen"
      :title="isNewCase ? '新建测试用例' : `${drawerCase?.code || ''} · 用例详情与脚本`"
      size="var(--drawer-detail)"
      destroy-on-close
    >
      <div v-if="store.canEdit && !isNewCase && drawerCase?.status === 'approved'" class="callout-box callout-info" style="margin-bottom: 12px">
        用例已通过评审。AI 修复脚本时不能降低通过标准。手动修改并保存后，用例会回到「待评审」状态。
      </div>

      <el-tabs v-model="caseDrawerTab">
        <!-- Tab 1: 用例与步骤/预期编辑 -->
        <el-tab-pane label="用例信息与步骤预期" name="edit">
          <el-form label-position="top" :disabled="!store.canEdit">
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
              <el-form-item label="产品模块">
                <el-autocomplete v-model="caseForm.module" :fetch-suggestions="suggestModules" maxlength="128"
                  clearable placeholder="选择或输入产品模块" style="width: 100%" />
              </el-form-item>
              <el-form-item label="主测试账号">
                <el-select v-model="caseForm.actor" clearable filterable allow-create style="width: 100%">
                  <el-option v-for="a in accounts" :key="a.alias" :label="`${a.alias} (${a.role})`" :value="a.alias" />
                </el-select>
              </el-form-item>
              <el-form-item label="回归方式">
                <el-select v-model="caseForm.regression_kind" style="width: 100%">
                  <el-option label="接口自动化" value="api" :disabled="requiresBrowser" />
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

            <div :key="drawerCase?.id" class="case-flow">
              <CaseStepSection
                v-for="section in stepSections" :key="section.field"
                v-model="caseForm[section.field]"
                :title="section.title" :placeholder="section.placeholder"
                :numbered="section.field === 'steps_text'"
                :editable="store.canEdit" :start-editing="isNewCase"
              />
            </div>

            <div class="section-row">
              <span class="section-label">预期结果与关键校验值</span>
              <el-button v-if="store.canEdit" size="small" :icon="Plus" @click="addExpectation">添加预期</el-button>
            </div>
            <div class="exp-list">
              <div v-for="(exp, idx) in caseForm.expectations" :key="idx" class="exp-card">
                <div class="exp-row">
                  <el-input v-model="exp.id" size="small" aria-label="预期编号" placeholder="E1" />
                  <el-select v-model="exp.check" size="small" aria-label="校验类型">
                    <el-option label="API 响应" value="api" />
                    <el-option label="权限校验" value="permission" />
                    <el-option label="页面 UI" value="ui" />
                    <el-option label="只读库对账" value="db" />
                  </el-select>
                  <el-button v-if="store.canEdit" text type="danger" size="small" :icon="Delete" aria-label="移除预期" :disabled="caseForm.expectations.length <= 1" @click="removeExpectation(idx)" />
                </div>
                <div class="exp-fields">
                  <label>
                    预期结果
                    <el-input v-model="exp.text" type="textarea" autosize resize="none" aria-label="预期结果" placeholder="写清楚什么结果算通过" />
                  </label>
                  <label>
                    关键校验值
                    <el-input v-model="exp.key_values_text" type="textarea" autosize resize="none" aria-label="关键值" placeholder="多个值用逗号或换行隔开" />
                  </label>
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
          </el-form>
        </el-tab-pane>

        <!-- Tab 2: 自动化脚本 -->
        <el-tab-pane label="测试文件与回调" name="materials" :disabled="isNewCase" lazy>
          <CaseMaterials v-if="drawerCase" :key="drawerCase.id" :project="store.activeProjectId" :version="drawerCase.version_id" :case-id="drawerCase.id" @changed="loadCases(true)" />
        </el-tab-pane>
        <el-tab-pane label="自动化脚本与检查点保护" name="script" :disabled="isNewCase">
          <div v-if="route.query.tab === 'script' && route.query.case === drawerCase?.id" class="callout-box callout-info">
            如需重新生成脚本，请关闭详情，在 {{ drawerCase?.code }} 的操作列点击「重新生成脚本」。脚本验证通过后即可继续回归。
          </div>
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
            <span v-if="drawerCase.latest_script.created_at">生成于 {{ formatTime(drawerCase.latest_script.created_at) }}</span>
            <span v-if="drawerCase.latest_script.verification_note" style="font-size: 12px">
              {{ drawerCase.latest_script.verification_note }}
            </span>
          </div>

          <div v-if="guardErrors.length" class="callout-box callout-danger" style="margin-bottom: 12px">
            <el-icon style="margin-top: 2px; flex-shrink: 0"><WarningFilled /></el-icon>
            <div>
              <div style="font-weight: 600">脚本缺少必要的检查，或降低了通过标准。请修改后再保存：</div>
              <ul style="margin: 6px 0 0; padding-left: 18px">
                <li v-for="(ge, i) in guardErrors" :key="i" class="mono">{{ ge }}</li>
              </ul>
            </div>
          </div>

          <el-form label-position="top" :disabled="!store.canEdit">
            <div class="three-col">
              <el-form-item label="脚本文件名">
                <el-input v-model="scriptForm.filename" />
              </el-form-item>
              <el-form-item label="脚本用途">
                <el-select v-model="scriptForm.kind" style="width: 100%">
                  <el-option label="需求执行脚本" value="executable" />
                  <el-option label="接口回归脚本" value="regression_api" :disabled="caseForm.regression_kind === 'ui'" />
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

        <el-tab-pane v-if="!isNewCase && drawerCase" :label="`关联 Bug（${drawerCase.defect_count}）`" name="defects">
          <el-table :data="drawerCase.linked_defects" row-key="id" empty-text="此用例暂无关联 Bug">
            <el-table-column prop="code" label="缺陷编号" width="150" />
            <el-table-column prop="title" label="缺陷标题" min-width="180" />
            <el-table-column label="级别" width="82">
              <template #default="{ row }">{{ SEVERITY_MAP[row.severity]?.label || row.severity }}</template>
            </el-table-column>
            <el-table-column label="状态" width="116">
              <template #default="{ row }">
                <span class="status-pill" :class="DEFECT_STATUS_MAP[row.status]?.pill || 'pill-muted'">
                  {{ DEFECT_STATUS_MAP[row.status]?.label || row.status }}
                </span>
              </template>
            </el-table-column>
          </el-table>
        </el-tab-pane>

        <!-- 近期执行结果 -->
        <el-tab-pane label="近期执行与原因分析" name="runs" :disabled="isNewCase">
          <CaseRunHistory
            v-if="caseDrawerOpen && caseDrawerTab === 'runs' && drawerCase"
            :key="drawerCase.id"
            :project-id="store.activeProjectId"
            :version-id="store.activeVersionId"
            :case-id="drawerCase.id"
          />
        </el-tab-pane>
      </el-tabs>
      <template v-if="caseDrawerTab === 'edit'" #footer>
        <el-button @click="caseDrawerOpen = false">关闭</el-button>
        <el-button v-if="store.canEdit" type="primary" :icon="Check" :loading="savingCase" @click="saveCase">保存测试用例</el-button>
      </template>
    </el-drawer>

    <!-- 自定义批量导出 xlsx 弹窗 -->
    <el-dialog v-model="exportDialog" title="自定义批量导出测试用例（xlsx）" width="var(--dialog-wide)" destroy-on-close>
      <div class="callout-box callout-info" style="margin-bottom: 14px">
        默认使用标准模板列（一级/二级/三级/四级模块、用例名称、优先级、用例类型、测试层级、前置条件、步骤描述、预期结果、第一轮测试、第二轮测试、备注、是否回归用例、是否导入系统），内置表头样式、列宽和自动换行；可自定义勾选附加字段。
      </div>
      <el-form label-position="top">
        <el-form-item label="导出范围">
          <el-radio-group v-model="exportScope" class="scope-options">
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
@media (min-width: 960px) {
  .case-panel :deep(td.el-table__cell) { padding-block: 10px; }
}
.more-actions svg { margin-left: 5px; }
.menu-hint { display: block; color: var(--text-muted); font-size: 12px; line-height: 1.5; }
@media (max-width: 365px) {
  .case-suffix { display: none; }
}
.case-panel { display: grid; grid-template-columns: minmax(0,1fr); gap: 10px; }
.case-filters {
  display: grid;
  grid-template-columns: 1.5fr 1fr 1fr 1fr 1.6fr;
  gap: 10px;
}
.case-panel :deep(.el-table__empty-text) { width: 100%; line-height: 1.6; }
.case-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  min-height: 140px;
  padding: 28px 16px;
  gap: 6px;
  font-size: 13px;
  color: var(--text-muted);
}
.case-empty strong { font-size: 16px; font-weight: 600; color: var(--text-strong); margin-top: 6px; }
.selection-banner { background: var(--bg-active); border: 0; }
.case-tools, .view-tabs, .scope-actions, .case-workflow { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.case-tools { border-bottom: 1px solid var(--border); padding-block: 2px 8px; }
.case-tools .el-button { margin: 0; }
.view-tabs { margin-right: auto; gap: 22px; }
.view-tabs button {
  border: 0; border-bottom: 2px solid transparent; background: transparent; color: var(--text);
  display: inline-flex; align-items: center; gap: 7px; font: inherit; cursor: pointer;
  height: 42px; margin-bottom: -9px; padding: 0 2px 8px;
}
.view-tabs button:hover, .view-tabs button[aria-pressed="true"] { color: var(--primary); }
.view-tabs button[aria-pressed="true"] { border-color: currentColor; font-weight: 600; }
.case-tools .el-input { width: clamp(205px, 17vw, 288px); }
.status-filter { width: 134px; }
.scope-actions { gap: 0; }
.scope-actions .el-button { padding-inline: 8px; font-size: 13px; color: var(--text-muted); }
.case-workflow {
  justify-self: center; position: sticky; bottom: 16px; z-index: 10; background: var(--text-strong);
  box-shadow: 0 6px 18px #10182826; padding: 7px 12px; border-radius: 10px; gap: 4px;
}
.case-panel:has(.case-workflow) :deep(.el-table :focus-visible) { scroll-margin-bottom: 82px; }
.case-workflow :focus-visible { outline-color: white; }
.case-workflow strong { color: white; font-size: 13px; padding: 0 14px 0 4px; border-right: 1px solid #ffffff42; margin-right: 4px; }
.case-workflow .el-button { background: transparent; margin: 0; border: 0; color: #fff; padding: 0 10px; }
.case-workflow .el-button:not(.is-disabled):hover { background: #ffffff24; }
.case-workflow .el-button.is-disabled { color: #a0a7b5; pointer-events: none; }
.flow-action[tabindex] { cursor: not-allowed; }
.case-panel :deep(td.module-group) { vertical-align: top; background: var(--bg-subtle); }
.module-filter {
  display: inline-flex; gap: 6px; color: var(--text-strong); border: 0; background: none; cursor: pointer;
  max-width: 100%; text-align: left; padding: 6px 0; overflow-wrap: anywhere; font-size: 13px; font-weight: 600; line-height: 1.5;
}
.module-filter svg { flex: none; color: var(--primary); margin-top: 2px; }
.module-filter:hover { color: var(--primary); }
.priority { display: inline-block; background: var(--bg-subtle); padding: 0 10px; font-weight: 600; border-radius: 7px; }
.priority-P0 { background: var(--peach); color: var(--peach-ink); }
.priority-P1 { background: var(--lemon); color: var(--lemon-ink); }
.priority-P2 { background: var(--lavender); color: var(--lavender-ink); }
.case-panel :deep(.el-dropdown) { vertical-align: middle; margin-left: 10px; }
@media (max-width: 959px) {
  .case-filters { grid-template-columns: repeat(3,minmax(0,1fr)); gap: 8px; }
  .case-panel :deep(.el-table .cell) { padding-inline: 5px; }
  .case-panel .mono { font-size: 12px; }
  .case-panel .el-table .case-title { margin-block: 5px; }
  .case-panel { padding: 12px; }
  .case-empty { min-height: 240px; padding: 22px 8px; }
  .case-panel :deep(.el-dropdown) { margin-left: 0; }
}

.case-panel :deep(.clickable-table .el-table-column--selection .cell) { position: static; }
.case-panel :deep(.clickable-table .el-table-column--selection .el-checkbox) {
  position: absolute;
  inset: 0;
  height: 100%;
  justify-content: center;
}
.row-actions { display: flex; align-items: center; justify-content: flex-end; gap: 10px; cursor: default; }
.row-actions .el-button { font-size: 13px; padding: 4px; }
.row-actions .el-button:hover { background: var(--bg-active); }
.case-panel .row-actions :deep(.el-dropdown) { margin-left: 0; }
.single-case { line-height: 1.6; overflow-wrap: anywhere; }
.single-case strong { margin-right: 8px; color: var(--primary); }
.case-title {
  font: inherit; font-weight: 500; padding: 0; border: 0; background: none; cursor: pointer;
  width: 100%; text-align: left; line-height: 22px; color: var(--text-strong);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap; display: block;
}
.case-title:hover { color: var(--primary); }
.case-sub { display: flex; align-items: center; gap: 6px; line-height: 18px; font-size: 12px; color: var(--text-muted); }
.case-sub > :not(.module-name) { flex-shrink: 0; }
.case-sub > span:last-child { flex-shrink: 1; overflow-wrap: anywhere; }
.module-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.case-panel :deep(.el-table td.el-table__cell) { padding-block: 7px; }
.case-sub svg { flex-shrink: 0; }
.case-defects svg { margin-right: 5px; }

.case-activity {
  display: grid;
  gap: 3px;
  background: none;
  border: 0;
  padding: 0;
  text-align: left;
  color: var(--primary);
  font: inherit;
  font-weight: 600;
  cursor: pointer;
}
.case-activity[data-tone="pill-success"] { color: var(--success); }
.case-activity[data-tone="pill-danger"] { color: var(--danger); }
.case-activity[data-tone="pill-warning"] { color: var(--warning); }
.case-activity[data-tone="pill-muted"] { color: var(--text-muted); }
.case-activity time { font-size: 12px; font-weight: 400; white-space: nowrap; color: var(--text-muted); }
.case-activity:hover span, .case-activity:focus-visible span { text-decoration: underline; text-underline-offset: 3px; }
.script-checks { display: grid; justify-items: start; gap: 4px; margin-top: 4px; }
.script-checks .status-pill { white-space: normal; }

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

.review-tip { margin-bottom: 14px; }
.strategy-note { flex-basis: 100%; font-size: 12px; color: var(--text-muted); }
.import-mode-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 200px), 1fr));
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

.case-flow {
  margin-bottom: 18px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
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
  background: var(--bg-subtle);
}

.exp-row, .ck-item-top { display: grid; align-items: center; gap: 8px; }
.exp-row { grid-template-columns: 68px minmax(0, 128px) 1fr; }
.exp-row > .el-button { justify-self: end; }
.exp-fields {
  display: grid;
  grid-template-columns: minmax(0, 3fr) minmax(0, 2fr);
  gap: 8px 12px;
  margin-top: 8px;
}
.exp-fields label { min-width: 0; color: var(--text-muted); font-size: 12px; }
.exp-fields .el-textarea { margin-top: 4px; display: block; font-size: 14px; }
/* 窗口变窄或分栏切换时，输入框也要随文字重新排版。 */
.case-flow :deep(.el-textarea__inner),
.exp-fields :deep(.el-textarea__inner) {
  overflow-wrap: anywhere;
  @supports (field-sizing: content) {
    field-sizing: content;
    height: auto !important;
  }
}
.exp-fields :deep(.is-disabled textarea) { -webkit-text-fill-color: var(--text); color: var(--text); }
.ck-item-top { grid-template-columns: 84px minmax(0, 1fr) 108px auto 30px; }
.exp-row > *, .ck-item-top > * { min-width: 0; }
@media (max-width: 720px) {
  .exp-fields { grid-template-columns: minmax(0, 1fr); }
  .ck-item-top { grid-template-columns: 56px minmax(0,1fr) auto 30px; }
  .ck-item-top > :nth-child(2) { grid-column: 1 / -1; }
  .ck-item-top > .el-button { grid-area: 1 / -2; }
  .ck-item-top > .el-select { grid-area: 1 / 2; }
  .ck-item-top > .el-switch { grid-area: 1 / 3; }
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

</style>

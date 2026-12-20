<script setup lang="ts">
import WorkspacePanel from '@/components/WorkspacePanel.vue'
import { BookOpen, Sparkles, Folder, ChevronRight, Ellipsis } from '@lucide/vue'
import { useLatestRequest } from '@/utils/useLatestRequest'
import { computed, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import type { UploadUserFile } from 'element-plus'
import {
  Cpu,
  Delete,
  Edit,
  Plus,
  Refresh,
  Search,
  UploadFilled,
  View,
  WarningFilled,
} from '@element-plus/icons-vue'
import { knowledgeApi, modelsApi, projectsApi, rulesApi } from '@/api'
import { useAppStore } from '@/stores/app'
import type { AppSurface, BusinessRule, KnowledgeDoc } from '@/types/api'
import {
  KNOWLEDGE_CATEGORY_OPTIONS,
  RULE_CATEGORY_OPTIONS,
  formatTime,
  knowledgeCategoryLabel,
  ruleCategoryLabel,
} from '@/utils/labels'
import MarkdownViewer from '@/components/MarkdownViewer.vue'
import PageTaskWorkbench from '@/components/PageTaskWorkbench.vue'

const router = useRouter()
const store = useAppStore()
const taskWorkbenchRef = ref<InstanceType<typeof PageTaskWorkbench> | null>(null)

const activeTab = ref('rules')
const loadingRules = ref(false)
const loadingKnowledge = ref(false)
const rules = ref<BusinessRule[]>([])
const docs = ref<KnowledgeDoc[]>([])
const surfaces = ref<AppSurface[]>([])

// 规则筛选
const filterCategory = ref('')
const filterStatus = ref('')
const filterKeyword = ref('')

// AI 更新已有规则时会保留最初的来源。
function isExtractedRule(rule: BusinessRule) {
  return rule.source === 'import' || rule.source === 'code_scan' || rule.updated_by === 'aqa-rule-extraction'
}

// 规则变更影响提醒横幅
const impactedCases = ref<string[]>([])
const impactedRuleCode = ref('')

const filteredRules = computed(() => {
  const kw = filterKeyword.value.trim().toLowerCase()
  if (!kw) return rules.value
  return rules.value.filter(
    (r) =>
      r.code.toLowerCase().includes(kw) ||
      r.title.toLowerCase().includes(kw) ||
      r.module.toLowerCase().includes(kw) ||
      r.content.toLowerCase().includes(kw)
  )
})

// 目录只保存 ID。刷新、删除和筛选后，详情始终从当前结果中读取。
const selectedRuleId = ref('')
const selectedRule = computed(() =>
  filteredRules.value.find(rule => rule.id === selectedRuleId.value) ?? filteredRules.value[0]
)
// 仅拆分带有段首标记的连续叙述，代码块、Markdown 文档及编辑内容均保留原样。
const ruleSections = computed(() => {
  const content = selectedRule.value?.content.trim() ?? ''
  if (!content.startsWith('【') || content.includes('\n')) return []
  return content.split(/(?<=[。！？])\s*(?=【[^】]{1,24}】)/u).map(section => {
    const heading = section.match(/^【([^】]{1,24})】/u)
    return { heading: heading?.[1], text: section.slice(heading?.[0].length ?? 0).trim() }
  })
})
const ruleGroups = computed(() => {
  const groups = new Map<string, BusinessRule[]>()
  for (const rule of filteredRules.value) {
    const name = rule.module.trim() || '未归类'
    if (!groups.has(name)) groups.set(name, [])
    groups.get(name)!.push(rule)
  }
  return Array.from(groups, ([name, rows]) => ({ name, rows }))
})

const beginRules = useLatestRequest()
const beginKnowledge = useLatestRequest()
const beginSurfaces = useLatestRequest()

async function loadRules() {
  const current = beginRules()
  if (!store.activeProjectId) {
    loadingRules.value = false
    rules.value = []
    return
  }
  loadingRules.value = true
  try {
    const rows = await rulesApi.list(store.activeProjectId, {
      category: filterCategory.value || undefined,
      status: filterStatus.value || undefined,
    })
    if (current()) rules.value = rows
  } catch (err) {
    if (!current()) return
    rules.value = []
    ElMessage.error(err instanceof Error ? err.message : '加载业务规则失败')
  } finally {
    if (current()) loadingRules.value = false
  }
}

async function loadKnowledge() {
  const current = beginKnowledge()
  if (!store.activeProjectId) {
    loadingKnowledge.value = false
    docs.value = []
    return
  }
  loadingKnowledge.value = true
  try {
    const rows = await knowledgeApi.list(store.activeProjectId)
    if (current()) docs.value = rows
  } catch (err) {
    if (current()) ElMessage.error(err instanceof Error ? err.message : '加载知识库文档失败')
  } finally {
    if (current()) loadingKnowledge.value = false
  }
}

async function loadSurfaces() {
  const current = beginSurfaces()
  if (!store.activeProjectId) {
    surfaces.value = []
    return
  }
  try {
    const proj = await projectsApi.get(store.activeProjectId)
    if (current()) surfaces.value = proj.surfaces || []
  } catch {
    if (!current()) return
    surfaces.value = []
    ElMessage.error('系统入口加载失败，请刷新页面后重试')
  }
}

watch([filterCategory, filterStatus], () => {
  void loadRules()
})

// ---- 业务规则新增 / 编辑
const ruleDialog = ref(false)
const savingRule = ref(false)
const editingRuleId = ref('')
const ruleForm = reactive({
  title: '',
  module: '',
  surface_code: '',
  category: 'business',
  content: '',
  status: 'active' as 'active' | 'disabled',
})

function openRuleModal(row?: BusinessRule) {
  editingRuleId.value = row?.id || ''
  ruleForm.title = row?.title || ''
  ruleForm.module = row?.module || ''
  ruleForm.surface_code = row?.surface_code || ''
  ruleForm.category = row?.category || 'business'
  ruleForm.content = row?.content || ''
  ruleForm.status = row?.status || 'active'
  ruleDialog.value = true
}

async function submitRule() {
  if (!store.activeProjectId || !ruleForm.title.trim() || !ruleForm.content.trim()) {
    ElMessage.warning('请填写规则标题与规则详细描述')
    return
  }
  savingRule.value = true
  try {
    if (editingRuleId.value) {
      const updated = await rulesApi.update(store.activeProjectId, editingRuleId.value, { ...ruleForm })
      if (updated.impacted_test_cases?.length) {
        impactedRuleCode.value = updated.code
        impactedCases.value = updated.impacted_test_cases
        ElMessage.warning(
          `规则 ${updated.code} 已更新至 v${updated.version}，已自动标记 ${updated.impacted_test_cases.length} 条关联用例为「规则变更待复审」`
        )
      } else {
        ElMessage.success(`规则 ${updated.code} 已更新至 v${updated.version}`)
      }
    } else {
      const created = await rulesApi.create(store.activeProjectId, { ...ruleForm })
      selectedRuleId.value = created.id
      ElMessage.success(`已新增业务规则 ${created.code}`)
    }
    ruleDialog.value = false
    await loadRules()
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存业务规则失败')
  } finally {
    savingRule.value = false
  }
}

async function toggleRuleStatus(row: BusinessRule) {
  if (!store.activeProjectId) return
  const nextStatus = row.status === 'active' ? 'disabled' : 'active'
  try {
    const updated = await rulesApi.update(store.activeProjectId, row.id, {
      title: row.title,
      module: row.module,
      surface_code: row.surface_code,
      category: row.category,
      content: row.content,
      trace: row.trace,
      status: nextStatus,
    })
    if (updated.impacted_test_cases?.length) {
      impactedRuleCode.value = updated.code
      impactedCases.value = updated.impacted_test_cases
    }
    await loadRules()
    ElMessage.success(nextStatus === 'active' ? `已启用规则 ${row.code}` : `已停用规则 ${row.code}`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '切换状态失败')
  }
}

async function deleteRule(row: BusinessRule) {
  if (!store.activeProjectId) return
  try {
    await ElMessageBox.confirm(`确认删除业务规则「${row.code} ${row.title}」？`, '删除确认', { type: 'warning' })
    await rulesApi.remove(store.activeProjectId, row.id)
    await loadRules()
    ElMessage.success('已删除业务规则')
  } catch (err) {
    if (err !== 'cancel') ElMessage.error(err instanceof Error ? err.message : '删除失败')
  }
}

// ---- 项目知识库上传与解析
const uploadCategory = ref('history_req')
const uploadFileList = ref<UploadUserFile[]>([])
const uploadingFiles = ref(false)
const selectedDocIds = ref<string[]>([])

async function submitImportFiles() {
  if (!store.activeProjectId) return
  const rawFiles: File[] = uploadFileList.value.flatMap((f) => (f.raw ? [f.raw] : []))
  if (!rawFiles.length) {
    ElMessage.warning('请先拖入或选择至少一个历史资产文件')
    return
  }
  uploadingFiles.value = true
  try {
    const res = await knowledgeApi.importFiles(store.activeProjectId, uploadCategory.value, rawFiles)
    uploadFileList.value = []
    await loadKnowledge()
    ElMessage.success(`成功导入并解析 ${res.imported.length} 份历史资产文档`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '导入历史文件失败')
  } finally {
    uploadingFiles.value = false
  }
}

// ---- 知识库文档新建/编辑/预览
const docDrawerOpen = ref(false)
const docEditMode = ref(false)
const savingDoc = ref(false)
const editingDocId = ref('')
const docForm = reactive({
  title: '',
  category: 'domain',
  content_md: '',
})

function openDocViewer(row: KnowledgeDoc, edit = false) {
  editingDocId.value = row.id
  docForm.title = row.title
  docForm.category = row.category
  docForm.content_md = row.content_md || ''
  docEditMode.value = edit
  docDrawerOpen.value = true
}

function openCreateDoc() {
  editingDocId.value = ''
  docForm.title = ''
  docForm.category = 'domain'
  docForm.content_md = ''
  docEditMode.value = true
  docDrawerOpen.value = true
}

async function submitDoc() {
  if (!store.activeProjectId || !docForm.title.trim()) {
    ElMessage.warning('请填写文档标题')
    return
  }
  savingDoc.value = true
  try {
    if (editingDocId.value) {
      await knowledgeApi.update(store.activeProjectId, editingDocId.value, { ...docForm })
      ElMessage.success('知识库文档已保存')
    } else {
      await knowledgeApi.create(store.activeProjectId, { ...docForm })
      ElMessage.success('已新建知识库文档')
    }
    docDrawerOpen.value = false
    await loadKnowledge()
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存知识库文档失败')
  } finally {
    savingDoc.value = false
  }
}

async function removeDoc(row: KnowledgeDoc) {
  if (!store.activeProjectId) return
  try {
    await ElMessageBox.confirm(`确认删除知识库文档「${row.title}」？`, '删除确认', { type: 'warning' })
    await knowledgeApi.remove(store.activeProjectId, row.id)
    await loadKnowledge()
    ElMessage.success('已删除文档')
  } catch (err) {
    if (err !== 'cancel') ElMessage.error(err instanceof Error ? err.message : '删除失败')
  }
}

// ---- 业务规则提炼：扫描代码库并 AI 沉淀业务规则
const coldStartDialog = ref(false)
const triggeringExtract = ref(false)
const availableModels = ref<string[]>([])
const coldStartForm = reactive({
  scan_repos: true,
  use_selected_only: false,
  model: '',
})

async function openColdStartDialog() {
  coldStartForm.model = ''
  coldStartDialog.value = true
  try {
    const cfg = await modelsApi.get()
    availableModels.value = Object.keys(cfg.models || {})
  } catch {
    availableModels.value = []
  }
}

async function submitColdStart() {
  if (!store.activeProjectId) return
  triggeringExtract.value = true
  try {
    const docIds = coldStartForm.use_selected_only ? selectedDocIds.value : docs.value.map((d) => d.id)
    // 规则属于项目。基线聚合多个子版本，不能把基线 ID 当成某个具体源码快照的版本。
    const res = await knowledgeApi.coldStart(store.activeProjectId, {
      version_id: store.isBaselineActive ? null : store.activeVersionId || null,
      knowledge_doc_ids: docIds,
      scan_repos: coldStartForm.scan_repos,
      model: coldStartForm.model || null,
    })
    coldStartDialog.value = false
    ElMessage.success('已开始扫描代码库与历史资料，正在自动提炼业务规则')
    await taskWorkbenchRef.value?.watchTask(res.task_id)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '启动代码扫描失败')
  } finally {
    triggeringExtract.value = false
  }
}

function onTaskDone() {
  void loadRules()
  void loadKnowledge()
}

function onDocSelectionChange(rows: KnowledgeDoc[]) {
  selectedDocIds.value = rows.map((r) => r.id)
}
watch(
  () => store.activeProjectId,
  () => {
    rules.value = []
    docs.value = []
    surfaces.value = []
    selectedDocIds.value = []
    uploadFileList.value = []
    impactedCases.value = []
    selectedRuleId.value = ''
    rules.value = []
    ruleDialog.value = false
    docDrawerOpen.value = false
    coldStartDialog.value = false
    void loadRules()
    void loadKnowledge()
    void loadSurfaces()
  },
  { immediate: true }
)
</script>

<template>
  <div class="page-wrap">
    <WorkspacePanel title="业务规则与知识库" :icon="BookOpen"
      hint="从代码和历史资料中提炼规则。修改规则后，系统会标出需重新核对的用例。">
      <template #tasks>
        <PageTaskWorkbench
          ref="taskWorkbenchRef"
          :project-id="store.activeProjectId"
          scope="rules"
          title="规则提炼任务"
          @task-completed="onTaskDone"
        />
      </template>
      <template #actions>
        <el-button :icon="Sparkles" type="primary" :disabled="!store.activeProjectId" @click="openColdStartDialog">
          AI 提炼规则
        </el-button>
      </template>

      <!-- 规则变更影响横幅 -->
      <div v-if="impactedCases.length" class="callout-box callout-warning impact-banner">
        <el-icon style="margin-top: 2px; flex-shrink: 0"><WarningFilled /></el-icon>
        <div style="flex: 1">
          <div style="font-weight: 600">
            业务规则 {{ impactedRuleCode }} 已修改，以下 {{ impactedCases.length }} 条关联用例已自动标为「需重新核对」：
          </div>
          <div class="tag-cloud" style="margin-top: 6px">
            <el-tag v-for="code in impactedCases" :key="code" size="small" type="warning" class="mono">{{ code }}</el-tag>
          </div>
        </div>
        <div style="display: flex; gap: 8px; align-items: center">
          <el-button size="small" type="warning" @click="router.push('/test-cases?status=rule_changed')">
            前往复审受影响用例
          </el-button>
          <el-button size="small" text @click="impactedCases = []">关闭提示</el-button>
        </div>
      </div>

      <div class="workspace-tabs">
        <el-tabs v-model="activeTab">
          <!-- Tab 1: 业务规则中心 -->
          <el-tab-pane :label="`规则目录 (${filteredRules.length})`" name="rules" lazy>
            <div class="tab-bar">
              <div class="filter-group">
                <el-select v-model="filterCategory" clearable placeholder="规则分类" style="width: 160px">
                  <el-option v-for="c in RULE_CATEGORY_OPTIONS" :key="c.value" :label="c.label" :value="c.value" />
                </el-select>
                <el-select v-model="filterStatus" clearable placeholder="规则状态" style="width: 120px">
                  <el-option label="已启用" value="active" />
                  <el-option label="已停用" value="disabled" />
                </el-select>
                <el-input v-model="filterKeyword" :prefix-icon="Search" clearable placeholder="搜索编号、模块或规则内容" style="width: 240px" />
              </div>
              <div class="filter-group">
                <el-button :icon="Refresh" @click="loadRules">刷新</el-button>
                <el-button :icon="Plus" :disabled="!store.activeProjectId" @click="openRuleModal()">
                  新增规则
                </el-button>
              </div>
            </div>

            <div v-loading="loadingRules" class="rule-browser">
              <nav v-if="selectedRule" aria-label="按模块浏览规则" class="rule-directory">
                <details v-for="group in ruleGroups" :key="group.name" open>
                  <summary>
                    <ChevronRight class="disclosure" :size="14" />
                    <Folder :size="16" />
                    <span>{{ group.name }}</span>
                    <small>{{ group.rows.length }}</small>
                  </summary>
                  <button v-for="rule in group.rows" :key="rule.id" type="button" class="rule-link"
                    :aria-current="rule.id === selectedRule.id ? 'true' : undefined"
                    :title="rule.title" @click="selectedRuleId = rule.id">
                    <small>{{ rule.code }}</small>
                    <span>{{ rule.title }}</span>
                    <small v-if="rule.status !== 'active'">已停用</small>
                  </button>
                </details>
              </nav>
              <article v-if="selectedRule" :key="selectedRule.id" class="rule-article">
                <div class="filter-group rule-meta">
                  {{ selectedRule.code }} · v{{ selectedRule.version }}
                  <span class="status-pill" :class="selectedRule.status === 'active' ? 'pill-success' : 'pill-muted'">
                    {{ selectedRule.status === 'active' ? '已启用' : '已停用' }}
                  </span>
                  <span>{{ selectedRule.module || '未归类' }} · {{ ruleCategoryLabel(selectedRule.category) }}</span>
                  <el-button link type="primary" :icon="Edit" class="edit-rule" @click="openRuleModal(selectedRule)">编辑规则</el-button>
                  <el-dropdown trigger="click">
                    <el-button text :icon="Ellipsis" aria-label="更多规则操作" />
                    <template #dropdown>
                      <el-dropdown-menu>
                        <el-dropdown-item @click="toggleRuleStatus(selectedRule)">{{ selectedRule.status === 'active' ? '停用规则' : '启用规则' }}</el-dropdown-item>
                        <el-dropdown-item divided :icon="Delete" @click="deleteRule(selectedRule)">删除规则</el-dropdown-item>
                      </el-dropdown-menu>
                    </template>
                  </el-dropdown>
                </div>
                <h2>{{ selectedRule.title }}</h2>
                <template v-if="ruleSections.length">
                  <section v-for="(section, index) in ruleSections" :key="index" class="rule-section">
                    <h3 v-if="section.heading">{{ section.heading }}</h3>
                    <MarkdownViewer v-if="isExtractedRule(selectedRule)" ai :content="section.text" />
                    <div v-else class="rule-text">{{ section.text }}</div>
                  </section>
                </template>
                <MarkdownViewer v-else-if="isExtractedRule(selectedRule)" ai :content="selectedRule.content" />
                <div v-else class="rule-text">{{ selectedRule.content }}</div>
              </article>
              <el-empty v-else-if="!loadingRules" description="没有符合条件的业务规则">
                <el-button v-if="filterCategory || filterStatus || filterKeyword" link type="primary"
                  @click="filterCategory = filterStatus = filterKeyword = ''">清除筛选</el-button>
              </el-empty>
            </div>
          </el-tab-pane>

          <!-- Tab 2: 项目知识库与历史资料导入 -->
          <el-tab-pane :label="`知识库 (${docs.length})`" name="knowledge" lazy>
            <div class="upload-panel">
              <div class="upload-left">
                <div class="upload-head">批量导入历史资料（自动整理成文档供 AI 参考）</div>
                <div class="upload-controls">
                  <el-select v-model="uploadCategory" style="width: 180px">
                    <el-option v-for="c in KNOWLEDGE_CATEGORY_OPTIONS" :key="c.value" :label="c.label" :value="c.value" />
                  </el-select>
                  <el-button type="primary" :loading="uploadingFiles" :disabled="!uploadFileList.length" @click="submitImportFiles">
                    开始解析导入（{{ uploadFileList.length }} 个文件）
                  </el-button>
                  <el-button :icon="Plus" @click="openCreateDoc">手动编写知识文档</el-button>
                </div>
                <el-upload
                  v-model:file-list="uploadFileList"
                  drag
                  multiple
                  :auto-upload="false"
                  accept=".doc,.docx,.xlsx,.md,.txt,.csv,.pdf,.png,.jpg,.jpeg,.html,.htm"
                >
                  <el-icon class="el-icon--upload"><UploadFilled /></el-icon>
                  <div class="el-upload__text">
                    将历史需求文档、原型图、设计稿、历史用例或缺陷清单拖到此处，或<em>点击选择文件</em>
                  </div>
                  <template #tip>
                    <div class="el-upload__tip">
                      支持 doc / docx / xlsx / md / csv / pdf / png / jpg / html 多格式批量上传解析
                    </div>
                  </template>
                </el-upload>
              </div>
            </div>

            <div class="tab-bar" style="margin-top: 14px">
              <span class="tab-hint">已勾选 {{ selectedDocIds.length }} 份资料（AI 提炼规则时可按勾选或全部资料分析）</span>
              <el-button :icon="Refresh" size="small" @click="loadKnowledge">刷新知识库</el-button>
            </div>

            <el-table v-loading="loadingKnowledge" :data="docs" border stripe @selection-change="onDocSelectionChange">
              <el-table-column type="selection" width="44" />
              <el-table-column prop="title" label="文档标题" min-width="220" />
              <el-table-column label="资产分类" width="130">
                <template #default="{ row }">
                  <span class="status-pill pill-primary">{{ knowledgeCategoryLabel(row.category) }}</span>
                </template>
              </el-table-column>
              <el-table-column prop="updated_by" label="维护人" width="110" />
              <el-table-column label="更新时间" width="150">
                <template #default="{ row }"><span class="num">{{ formatTime(row.updated_at) }}</span></template>
              </el-table-column>
              <el-table-column label="操作" width="210" align="right">
                <template #default="{ row }">
                  <el-button text type="primary" size="small" :icon="View" @click="openDocViewer(row, false)">预览</el-button>
                  <el-button text type="primary" size="small" :icon="Edit" @click="openDocViewer(row, true)">编辑</el-button>
                  <el-button text type="danger" size="small" :icon="Delete" @click="removeDoc(row)">删除</el-button>
                </template>
              </el-table-column>
            </el-table>
          </el-tab-pane>
        </el-tabs>
      </div>
    </WorkspacePanel>

    <!-- 新增/编辑业务规则弹窗 -->
    <el-dialog v-model="ruleDialog" :title="editingRuleId ? '编辑业务规则（保存后会标出受影响的用例）' : '新增业务规则'" width="var(--dialog-form)" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="规则名称" required>
          <el-input v-model="ruleForm.title" placeholder="例如 原始日单价权限物理剥离" />
        </el-form-item>
        <div class="two-col">
          <el-form-item label="所属业务模块">
            <el-input v-model="ruleForm.module" placeholder="例如 人员单价 / 经营核算" />
          </el-form-item>
          <el-form-item label="适用系统入口">
            <el-select v-model="ruleForm.surface_code" clearable placeholder="全部入口" style="width: 100%">
              <el-option v-for="s in surfaces" :key="s.code" :label="`${s.name} (${s.code})`" :value="s.code" />
            </el-select>
          </el-form-item>
        </div>
        <div class="two-col">
          <el-form-item label="规则分类">
            <el-select v-model="ruleForm.category" style="width: 100%">
              <el-option v-for="c in RULE_CATEGORY_OPTIONS" :key="c.value" :label="c.label" :value="c.value" />
            </el-select>
          </el-form-item>
          <el-form-item label="规则状态">
            <el-select v-model="ruleForm.status" style="width: 100%">
              <el-option label="启用" value="active" />
              <el-option label="停用" value="disabled" />
            </el-select>
          </el-form-item>
        </div>
        <el-form-item label="规则详细说明（AI 生成和评审测试用例时会自动参考）" required>
          <el-input v-model="ruleForm.content" type="textarea" :rows="5" placeholder="写清楚什么条件下应该得到什么结果，例如满 100 元减 10 元，不足 100 元不减。" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="ruleDialog = false">取消</el-button>
        <el-button type="primary" :loading="savingRule" @click="submitRule">保存规则</el-button>
      </template>
    </el-dialog>

    <!-- 知识库文档预览/编辑抽屉 -->
    <el-drawer v-model="docDrawerOpen" :title="docEditMode ? (editingDocId ? '编辑知识库文档' : '新建知识库文档') : docForm.title" size="var(--drawer-detail)" destroy-on-close>
      <template v-if="docEditMode">
        <el-form label-position="top">
          <el-form-item label="文档标题" required>
            <el-input v-model="docForm.title" />
          </el-form-item>
          <el-form-item label="资产分类">
            <el-select v-model="docForm.category" style="width: 240px">
              <el-option v-for="c in KNOWLEDGE_CATEGORY_OPTIONS" :key="c.value" :label="c.label" :value="c.value" />
            </el-select>
          </el-form-item>
          <el-form-item label="Markdown 正文">
            <el-input v-model="docForm.content_md" type="textarea" :rows="18" class="code-editor-textarea" />
          </el-form-item>
        </el-form>
        <div style="display: flex; justify-content: flex-end; gap: 8px; margin-top: 12px">
          <el-button @click="docDrawerOpen = false">取消</el-button>
          <el-button type="primary" :loading="savingDoc" @click="submitDoc">保存文档</el-button>
        </div>
      </template>
      <template v-else>
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px">
          <span class="status-pill pill-primary">{{ knowledgeCategoryLabel(docForm.category) }}</span>
          <el-button size="small" :icon="Edit" @click="docEditMode = true">切换为编辑模式</el-button>
        </div>
        <MarkdownViewer :content="docForm.content_md" />
      </template>
    </el-drawer>

    <!-- 扫描代码与资料提炼规则弹窗 -->
    <el-dialog v-model="coldStartDialog" title="AI 扫描代码库与历史资料提炼规则" width="var(--dialog-short)" destroy-on-close>
      <el-form label-position="top">
        <div class="callout-box callout-info" style="margin-bottom: 14px">
          AI 会查看项目代码中的接口和页面结构，结合导入的历史文档整理业务规则和知识库文档，不会修改代码。
        </div>
        <el-form-item label="代码库扫描选项">
          <el-checkbox v-model="coldStartForm.scan_repos">重新整理本地代码库摘要（AI 也可以读取当前子版本上传的源码包）</el-checkbox>
        </el-form-item>
        <el-form-item label="参考资料范围">
          <el-radio-group v-model="coldStartForm.use_selected_only">
            <el-radio :value="false">使用全部知识库资料（{{ docs.length }} 份）</el-radio>
            <el-radio :value="true" :disabled="!selectedDocIds.length">仅使用已勾选资料（{{ selectedDocIds.length }} 份）</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="使用模型（选填）">
          <el-select v-model="coldStartForm.model" clearable placeholder="沿用「提炼业务规则」环节默认模型" style="width: 100%">
            <el-option v-for="m in availableModels" :key="m" :label="m" :value="m" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="coldStartDialog = false">取消</el-button>
        <el-button type="primary" :icon="Cpu" :loading="triggeringExtract" @click="submitColdStart">开始扫描并提炼</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.rule-browser { display: grid; grid-template-columns: minmax(310px, 30%) minmax(0, 1fr); border-top: 1px solid var(--border); min-height: 160px; }
.rule-browser > .el-empty { grid-column: 1 / -1; }
.rule-directory { padding: 12px 16px 12px 0; max-height: max(260px, calc(100dvh - 258px)); overflow-y: auto; scrollbar-width: thin; }
.rule-directory summary, .rule-link { display: flex; align-items: center; gap: 10px; padding: 9px 10px; cursor: pointer; font-size: 14px; }
.rule-directory summary { font-weight: 600; overflow-wrap: anywhere; }
.rule-directory summary::-webkit-details-marker { display: none; }
.rule-directory svg { color: var(--primary); flex: none; }
.rule-directory .disclosure { color: var(--text-muted); }
.rule-directory details[open] .disclosure { transform: rotate(90deg); }
.rule-directory small { font-size: 12px; color: var(--text-muted); white-space: nowrap; }
.rule-link { border: 0; background: none; color: var(--text); border-radius: 5px; width: 100%; text-align: left; font-family: inherit; }
.rule-link span { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.rule-link:hover { background: var(--bg-hover); }
.rule-link[aria-current] { background: var(--bg-active); color: var(--primary); font-weight: 500; }
.rule-article { border-left: 1px solid var(--border); padding: 16px clamp(24px, 3vw, 54px); overflow-wrap: anywhere; min-width: 0; }
.rule-article h2 { margin: 12px 0 18px; font-size: 21px; line-height: 1.5; }
.rule-text, .rule-article :deep(.md-prose) { max-width: 850px; font-size: 15px; line-height: 1.95; }
.rule-text { white-space: pre-wrap; }
.rule-section { max-width: 850px; }
.rule-section + .rule-section { margin-top: 20px; padding-top: 16px; border-top: 1px solid var(--border-subtle); }
.rule-section h3 { font-size: 15px; font-weight: 600; margin: 0 0 6px; }
.rule-meta { color: var(--text-muted); font-size: 13px; gap: 12px; }
.rule-meta .edit-rule { margin-left: auto; }
@media (max-width: 920px) {
  .rule-browser { grid-template-columns: minmax(0,1fr); }
  .rule-directory { max-height: 220px; }
  .rule-article { border: 0; border-top: 1px solid var(--border); padding-inline: 0; }
}
.tab-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}

.tab-hint {
  font-size: 12px;
  color: var(--text-muted);
}

.impact-banner {
  align-items: center;
}

.tag-cloud {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.upload-panel {
  padding: 14px 16px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-subtle);
}

.upload-head {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
  margin-bottom: 10px;
}

.upload-controls {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}

</style>

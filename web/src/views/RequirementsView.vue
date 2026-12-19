<script setup lang="ts">
import WorkspacePanel from '@/components/WorkspacePanel.vue'
import { FileText } from '@lucide/vue'
import { useMedia } from '@/utils/useMedia'
import { reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import type { UploadFile, UploadUserFile } from 'element-plus'
import {
  Delete,
  Download,
  Edit,
  FolderAdd,
  Plus,
  Right,
  Upload,
  UploadFilled,
  View,
} from '@element-plus/icons-vue'
import { projectsApi, requirementsApi } from '@/api'
import { useAppStore } from '@/stores/app'
import type { RequirementFile, RequirementItem } from '@/types/api'
import { REQUIREMENT_FILE_ROLES, VERSION_STATUS_MAP, formatBytes, formatTime } from '@/utils/labels'
import MarkdownViewer from '@/components/MarkdownViewer.vue'

const router = useRouter()
const store = useAppStore()
const compactTable = useMedia('(max-width: 959px)')

const loading = ref(false)
const items = ref<RequirementItem[]>([])

async function loadRequirements() {
  if (!store.activeProjectId || !store.activeVersionId) {
    items.value = []
    return
  }
  loading.value = true
  try {
    items.value = await requirementsApi.list(store.activeProjectId, store.activeVersionId)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '加载版本需求失败')
  } finally {
    loading.value = false
  }
}

watch(
  () => [store.activeProjectId, store.activeVersionId],
  () => {
    void loadRequirements()
  },
  { immediate: true }
)

// ---- 快捷版本新建 / 删除
const versionDialog = ref(false)
const creatingVer = ref(false)
const verForm = reactive({ name: '', description: '', status: 'active' })

async function submitQuickVersion() {
  if (!store.activeProjectId || !verForm.name.trim()) {
    ElMessage.warning('请输入版本名称')
    return
  }
  creatingVer.value = true
  try {
    const v = await projectsApi.createVersion(store.activeProjectId, {
      name: verForm.name.trim(),
      description: verForm.description.trim(),
      status: verForm.status,
    })
    await store.refreshVersions(v.id)
    versionDialog.value = false
    verForm.name = ''
    verForm.description = ''
    ElMessage.success(`已新建并切换到版本 ${v.name}`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '创建版本失败')
  } finally {
    creatingVer.value = false
  }
}

async function deleteCurrentVersion() {
  if (!store.activeProjectId || !store.activeVersion) return
  try {
    await ElMessageBox.confirm(`确认删除当前版本「${store.activeVersion.name}」及其下全部需求与用例？`, '删除版本确认', {
      type: 'warning',
    })
    await projectsApi.deleteVersion(store.activeProjectId, store.activeVersion.id)
    await store.refreshVersions()
    ElMessage.success('已删除版本')
  } catch (err) {
    if (err !== 'cancel') ElMessage.error(err instanceof Error ? err.message : '删除版本失败')
  }
}

// ---- 多文件导入生成需求
const importDialog = ref(false)
const importing = ref(false)
const importTitle = ref('')
const importRole = ref('prd')
const importFiles = ref<UploadUserFile[]>([])

function openImportDialog() {
  importTitle.value = ''
  importRole.value = 'prd'
  importFiles.value = []
  importDialog.value = true
}

async function submitImport() {
  if (!store.activeProjectId || !store.activeVersionId) return
  const rawFiles: File[] = importFiles.value.flatMap((f) => (f.raw ? [f.raw] : []))
  if (!rawFiles.length) {
    ElMessage.warning('请至少上传一个需求文档或原型图文件')
    return
  }
  importing.value = true
  try {
    const created = await requirementsApi.importFiles(store.activeProjectId, store.activeVersionId, {
      title: importTitle.value.trim(),
      file_role: importRole.value,
      files: rawFiles,
    })
    importDialog.value = false
    await loadRequirements()
    ElMessage.success(`需求「${created.title}」已自动解析生成`)
    await openDetail(created.id)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '导入解析需求失败')
  } finally {
    importing.value = false
  }
}

// ---- 手动新增/编辑需求
const editDialog = ref(false)
const savingReq = ref(false)
const editingReqId = ref('')
const reqForm = reactive({
  title: '',
  summary: '',
  acceptance_criteria_md: '',
  repo_doc_paths_text: '',
  status: 'active' as 'draft' | 'active' | 'archived',
})

function openReqModal(row?: RequirementItem) {
  editingReqId.value = row?.id || ''
  reqForm.title = row?.title || ''
  reqForm.summary = row?.summary || ''
  reqForm.acceptance_criteria_md = row?.acceptance_criteria_md || ''
  reqForm.repo_doc_paths_text = (row?.repo_doc_paths || []).join('\n')
  reqForm.status = row?.status || 'active'
  editDialog.value = true
}

async function submitReq() {
  if (!store.activeProjectId || !store.activeVersionId || !reqForm.title.trim()) {
    ElMessage.warning('请填写需求标题')
    return
  }
  savingReq.value = true
  const payload = {
    title: reqForm.title.trim(),
    summary: reqForm.summary.trim(),
    acceptance_criteria_md: reqForm.acceptance_criteria_md,
    repo_doc_paths: reqForm.repo_doc_paths_text
      .split('\n')
      .map((s) => s.trim())
      .filter(Boolean),
    status: reqForm.status,
  }
  try {
    if (editingReqId.value) {
      await requirementsApi.update(store.activeProjectId, store.activeVersionId, editingReqId.value, payload)
      ElMessage.success('需求已更新')
    } else {
      await requirementsApi.create(store.activeProjectId, store.activeVersionId, payload)
      ElMessage.success('已新建需求')
    }
    editDialog.value = false
    await loadRequirements()
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存需求失败')
  } finally {
    savingReq.value = false
  }
}

async function removeReq(row: RequirementItem) {
  if (!store.activeProjectId || !store.activeVersionId) return
  try {
    await ElMessageBox.confirm(`确认删除需求「${row.code} ${row.title}」？`, '删除确认', { type: 'warning' })
    await requirementsApi.remove(store.activeProjectId, store.activeVersionId, row.id)
    await loadRequirements()
    ElMessage.success('已删除需求')
  } catch (err) {
    if (err !== 'cancel') ElMessage.error(err instanceof Error ? err.message : '删除失败')
  }
}

// ---- 需求详情与附件解析预览抽屉
const detailDrawer = ref(false)
const loadingDetail = ref(false)
const currentReq = ref<RequirementItem | null>(null)
const selectedFile = ref<RequirementFile | null>(null)
const attachRole = ref('prototype')
const attachList = ref<UploadUserFile[]>([])
const uploadingAttach = ref(false)
const reparsingFileId = ref('')

async function openDetail(reqId: string) {
  if (!store.activeProjectId || !store.activeVersionId) return
  detailDrawer.value = true
  loadingDetail.value = true
  selectedFile.value = null
  attachList.value = []
  try {
    const res = await requirementsApi.get(store.activeProjectId, store.activeVersionId, reqId)
    currentReq.value = res
    if (res.files?.length) {
      selectedFile.value = res.files[0]
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '加载需求详情失败')
  } finally {
    loadingDetail.value = false
  }
}

async function handleAttachChange(uploadFile: UploadFile) {
  if (!currentReq.value || !store.activeProjectId || !store.activeVersionId || !uploadFile.raw) return
  uploadingAttach.value = true
  try {
    await requirementsApi.uploadFiles(store.activeProjectId, store.activeVersionId, currentReq.value.id, attachRole.value, [
      uploadFile.raw,
    ])
    attachList.value = []
    await openDetail(currentReq.value.id)
    await loadRequirements()
    ElMessage.success(`附件「${uploadFile.name}」已上传并解析完成`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '上传附件失败')
  } finally {
    uploadingAttach.value = false
  }
}

async function handleReparse(file: RequirementFile) {
  if (!currentReq.value || !store.activeProjectId || !store.activeVersionId) return
  reparsingFileId.value = file.id
  try {
    const updated = await requirementsApi.reparseFile(
      store.activeProjectId,
      store.activeVersionId,
      currentReq.value.id,
      file.id
    )
    if (currentReq.value.files) {
      const idx = currentReq.value.files.findIndex((f) => f.id === file.id)
      if (idx >= 0) currentReq.value.files[idx] = updated
    }
    selectedFile.value = updated
    ElMessage.success(`「${file.filename}」已重新解析完成`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '重新解析失败')
  } finally {
    reparsingFileId.value = ''
  }
}

async function handleDownload(file: RequirementFile) {
  if (!currentReq.value || !store.activeProjectId || !store.activeVersionId) return
  try {
    await requirementsApi.downloadFile(
      store.activeProjectId,
      store.activeVersionId,
      currentReq.value.id,
      file.id,
      file.filename
    )
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '下载原文件失败')
  }
}

function goGenerateCases(reqId: string) {
  void router.push({ path: '/test-cases', query: { req: reqId } })
}

function parseStatusPill(status: string): string {
  if (status === 'parsed' || status === 'ok' || status === 'success') return 'pill-success'
  if (status === 'failed' || status === 'error') return 'pill-danger'
  return 'pill-warning'
}

function parseStatusLabel(status: string): string {
  if (status === 'parsed' || status === 'ok' || status === 'success') return '解析完成'
  if (status === 'failed' || status === 'error') return '解析失败'
  return '部分解析'
}

function fileRoleLabel(role: string): string {
  return REQUIREMENT_FILE_ROLES.find((r) => r.value === role)?.label || role
}
</script>

<template>
  <div class="page-wrap">
    <WorkspacePanel
      title="需求文档"
      :icon="FileText"
      hint="上传需求、原型图和技术文档，自动整理需求名称和验收要点。"
      :badge="loading ? '…' : items.length + ' 条'"
      refresh-label="刷新需求"
      @refresh="loadRequirements"
    >
      <template #actions>
        <el-button :icon="Plus" :disabled="!store.activeVersionId" @click="openReqModal()">新建需求</el-button>
        <el-button type="primary" :icon="Upload" :disabled="!store.activeVersionId" @click="openImportDialog">
          批量导入需求
        </el-button>
      </template>

      <!-- 当前版本状态横幅 -->
      <div v-if="store.activeVersion" class="version-banner">
        <div class="version-banner-left">
          <span class="status-pill" :class="VERSION_STATUS_MAP[store.activeVersion.status]?.pill || 'pill-primary'">
            <span class="status-dot" />
            当前版本：{{ store.activeVersion.name }}
          </span>
          <span v-if="store.activeVersion.description" class="version-desc">{{ store.activeVersion.description }}</span>
        </div>
        <div class="filter-group">
          <el-button size="small" :icon="FolderAdd" @click="versionDialog = true">新建版本</el-button>
          <el-button size="small" type="danger" plain :icon="Delete" @click="deleteCurrentVersion">删除当前版本</el-button>
        </div>
      </div>

      <div v-else class="callout-box callout-warning">
        当前项目暂无可用版本，请先点击顶部或右侧「新建版本」后再维护需求文档。
      </div>

      <!-- 需求表格 -->
      <div class="workspace-body">
        <el-table v-loading="loading" :data="items">
          <el-table-column v-if="compactTable" type="expand" width="36">
            <template #default="{ row }">
              <div class="row-detail">{{ row.code }} · {{ formatTime(row.created_at) }}<br />
                {{ row.file_count }} 个附件 · 已生效 {{ row.approved_case_count }} / {{ row.case_count }} 条用例
              </div>
            </template>
          </el-table-column>
          <el-table-column v-if="!compactTable" prop="code" label="需求编号" width="108">
            <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.code }}</span></template>
          </el-table-column>
          <el-table-column label="需求名称与概要" :min-width="compactTable ? 140 : 255">
            <template #default="{ row }">
              <button class="req-title" @click="openDetail(row.id)">{{ row.title }}</button>
              <span v-if="compactTable" class="status-pill pill-muted">{{ row.status === 'active' ? '生效中' : row.status === 'draft' ? '草稿' : '已归档' }}</span>
              <div class="req-summary">{{ row.summary || '暂无概要描述' }}</div>
            </template>
          </el-table-column>
          <el-table-column v-if="!compactTable" label="附件数" width="84" align="center">
            <template #default="{ row }"><span class="num">{{ row.file_count }}</span></template>
          </el-table-column>
          <el-table-column v-if="!compactTable" label="已生效 / 总用例" width="132" align="center">
            <template #default="{ row }">
              <span class="num" style="font-weight: 600; color: var(--success)">{{ row.approved_case_count }}</span>
              <span style="margin: 0 4px; color: var(--text-muted)">/</span>
              <span class="num">{{ row.case_count }}</span>
            </template>
          </el-table-column>
          <el-table-column v-if="!compactTable" label="状态" width="90" align="center">
            <template #default="{ row }">
              <span class="status-pill" :class="row.status === 'active' ? 'pill-success' : 'pill-muted'">
                {{ row.status === 'active' ? '生效中' : row.status === 'draft' ? '草稿' : '已归档' }}
              </span>
            </template>
          </el-table-column>
          <el-table-column v-if="!compactTable" label="创建时间" width="144">
            <template #default="{ row }"><span class="num">{{ formatTime(row.created_at) }}</span></template>
          </el-table-column>
          <el-table-column label="操作" :width="compactTable ? 72 : 192" align="right">
            <template #default="{ row }">
              <el-button v-if="!compactTable" link type="primary" @click="goGenerateCases(row.id)">生成用例</el-button>
              <el-dropdown trigger="click">
                <el-button link type="primary" style="margin-left: 10px">更多</el-button>
                <template #dropdown>
                  <el-dropdown-menu>
                    <el-dropdown-item :icon="View" @click="openDetail(row.id)">附件与解析</el-dropdown-item>
                    <el-dropdown-item :icon="Edit" @click="openReqModal(row)">编辑需求</el-dropdown-item>
                    <el-dropdown-item :icon="Right" @click="goGenerateCases(row.id)">生成用例</el-dropdown-item>
                    <el-dropdown-item :icon="Delete" @click="removeReq(row)">删除需求</el-dropdown-item>
                  </el-dropdown-menu>
                </template>
              </el-dropdown>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </WorkspacePanel>

    <!-- 多文件导入生成需求弹窗 -->
    <el-dialog v-model="importDialog" title="批量导入需求" width="var(--dialog-form)" destroy-on-close>
      <el-form label-position="top">
        <div class="two-col">
          <el-form-item label="需求名称（可选）">
            <el-input v-model="importTitle" placeholder="留空时从文件中自动提炼" />
          </el-form-item>
          <el-form-item label="文件角色">
            <el-select v-model="importRole" style="width: 100%">
              <el-option v-for="r in REQUIREMENT_FILE_ROLES" :key="r.value" :label="r.label" :value="r.value" />
            </el-select>
          </el-form-item>
        </div>
        <el-form-item label="上传文件（支持同时选择多个格式文件）" required>
          <el-upload
            v-model:file-list="importFiles"
            drag
            multiple
            :auto-upload="false"
            style="width: 100%"
            accept=".doc,.docx,.xlsx,.md,.txt,.csv,.pdf,.png,.jpg,.jpeg,.html,.htm"
          >
            <el-icon class="el-icon--upload"><UploadFilled /></el-icon>
            <div class="el-upload__text">拖拽需求文档 / 原型图 / 设计文档到此处，或<em>点击选择</em></div>
            <template #tip>
              <div class="el-upload__tip">
                支持 doc / docx / xlsx / md / csv / pdf / png / jpg / html；系统会自动识别原型图中的按钮等可操作内容。如果已配置图片识别模型，会优先使用该模型。
              </div>
            </template>
          </el-upload>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="importDialog = false">取消</el-button>
        <el-button type="primary" :loading="importing" @click="submitImport">解析并生成需求</el-button>
      </template>
    </el-dialog>

    <!-- 手动新建/编辑需求弹窗 -->
    <el-dialog v-model="editDialog" :title="editingReqId ? '编辑需求文档' : '新建需求'" width="var(--dialog-form)" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="需求名称" required>
          <el-input v-model="reqForm.title" placeholder="例如 企管端批量分配工作号与权限回收" />
        </el-form-item>
        <el-form-item label="需求概要">
          <el-input v-model="reqForm.summary" type="textarea" :rows="2" />
        </el-form-item>
        <el-form-item label="验收要点 (Markdown)">
          <el-input v-model="reqForm.acceptance_criteria_md" type="textarea" :rows="6" placeholder="- 要点 1&#10;- 要点 2" />
        </el-form-item>
        <div class="two-col">
          <el-form-item label="关联代码库文档路径（每行一条）">
            <el-input v-model="reqForm.repo_doc_paths_text" type="textarea" :rows="3" placeholder="docs/spec.md" />
          </el-form-item>
          <el-form-item label="状态">
            <el-select v-model="reqForm.status" style="width: 100%">
              <el-option label="生效中" value="active" />
              <el-option label="草稿" value="draft" />
              <el-option label="已归档" value="archived" />
            </el-select>
          </el-form-item>
        </div>
      </el-form>
      <template #footer>
        <el-button @click="editDialog = false">取消</el-button>
        <el-button type="primary" :loading="savingReq" @click="submitReq">保存需求</el-button>
      </template>
    </el-dialog>

    <!-- 快捷新建版本弹窗 -->
    <el-dialog v-model="versionDialog" title="新建项目版本" width="var(--dialog-compact)" destroy-on-close>
      <el-form label-position="top">
        <el-form-item label="版本名称" required>
          <el-input v-model="verForm.name" placeholder="例如 v1.2.0" />
        </el-form-item>
        <el-form-item label="版本说明">
          <el-input v-model="verForm.description" type="textarea" :rows="3" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="versionDialog = false">取消</el-button>
        <el-button type="primary" :loading="creatingVer" @click="submitQuickVersion">创建并切换</el-button>
      </template>
    </el-dialog>

    <!-- 需求附件与解析产物抽屉 -->
    <el-drawer v-model="detailDrawer" title="需求详情与多格式解析预览" size="var(--drawer-detail)" destroy-on-close>
      <div v-loading="loadingDetail" class="req-drawer-body">
        <template v-if="currentReq">
          <div class="req-drawer-head">
            <div>
              <div class="req-drawer-title">
                <span class="mono" style="color: var(--primary); margin-right: 6px">{{ currentReq.code }}</span>
                {{ currentReq.title }}
              </div>
              <p class="req-drawer-sub">{{ currentReq.summary || '暂无概要' }}</p>
            </div>
            <el-button type="primary" @click="goGenerateCases(currentReq.id)">
              去生成测试用例
              <el-icon style="margin-left: 4px"><Right /></el-icon>
            </el-button>
          </div>

          <div class="sub-card">
            <div class="sub-card-title">验收要点</div>
            <MarkdownViewer :content="currentReq.acceptance_criteria_md" empty-text="暂未填写验收要点" />
          </div>

          <div class="sub-card">
            <div class="sub-card-head">
              <span class="sub-card-title">需求附件与解析结果（{{ currentReq.files?.length || 0 }}）</span>
              <div class="filter-group">
                <el-select v-model="attachRole" size="small" style="width: 140px">
                  <el-option v-for="r in REQUIREMENT_FILE_ROLES" :key="r.value" :label="r.label" :value="r.value" />
                </el-select>
                <el-upload
                  v-model:file-list="attachList"
                  multiple
                  :auto-upload="false"
                  :show-file-list="false"
                  accept=".doc,.docx,.xlsx,.md,.txt,.csv,.pdf,.png,.jpg,.jpeg,.html,.htm"
                  :on-change="handleAttachChange"
                >
                  <el-button size="small" type="primary" plain :icon="Upload" :loading="uploadingAttach">追加上传文件</el-button>
                </el-upload>
              </div>
            </div>

            <el-table v-if="currentReq.files?.length" :data="currentReq.files" size="small" border stripe>
              <el-table-column prop="filename" label="文件名" min-width="180" show-overflow-tooltip />
              <el-table-column label="角色" width="120">
                <template #default="{ row }">{{ fileRoleLabel(row.file_role) }}</template>
              </el-table-column>
              <el-table-column label="大小" width="88" align="right">
                <template #default="{ row }"><span class="num">{{ formatBytes(row.size_bytes) }}</span></template>
              </el-table-column>
              <el-table-column label="解析状态" width="100" align="center">
                <template #default="{ row }">
                  <span class="status-pill" :class="parseStatusPill(row.parse_status)">{{ parseStatusLabel(row.parse_status) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="操作" width="210" align="right">
                <template #default="{ row }">
                  <el-button text type="primary" size="small" @click="selectedFile = row">预览</el-button>
                  <el-button
                    text
                    type="primary"
                    size="small"
                    :loading="reparsingFileId === row.id"
                    @click="handleReparse(row)"
                  >
                    重新解析
                  </el-button>
                  <el-button text type="primary" size="small" :icon="Download" @click="handleDownload(row)">下载</el-button>
                </template>
              </el-table-column>
            </el-table>
            <el-empty v-else description="暂无上传附件，可点击右上角追加上传" :image-size="56" />
          </div>

          <div v-if="selectedFile" class="sub-card">
            <div class="sub-card-head">
              <span class="sub-card-title">解析后 Markdown 预览：{{ selectedFile.filename }}</span>
              <span v-if="selectedFile.parse_error" class="status-pill pill-danger">{{ selectedFile.parse_error }}</span>
            </div>
            <MarkdownViewer :content="selectedFile.parsed_md" empty-text="该文件未产出可预览 Markdown 内容" />
          </div>
        </template>
      </div>
    </el-drawer>
  </div>
</template>

<style scoped>
.version-banner {
  background: var(--bg-subtle);
  padding: 10px var(--gutter);
  overflow-wrap: anywhere;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.version-banner-left {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}

.version-desc {
  font-size: 13px;
  color: var(--text-muted);
}

.req-title {
  text-align: left;
  cursor: pointer;
  background: none;
  padding: 0;
  border: none;
  font-weight: 600;
  color: var(--text-strong);
}

.req-summary {
  margin-top: 2px;
  font-size: 12px;
  color: var(--text-muted);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}


.req-drawer-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.req-drawer-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.req-drawer-title {
  font-size: 16px;
  font-weight: 600;
  color: var(--text-strong);
}

.req-drawer-sub {
  margin: 4px 0 0;
  font-size: 13px;
  color: var(--text-muted);
}

.sub-card {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 14px;
  background: var(--bg-surface);
}

.sub-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 10px;
  flex-wrap: wrap;
}

.sub-card-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
  margin-bottom: 8px;
}

.sub-card-head .sub-card-title {
  margin-bottom: 0;
}
</style>

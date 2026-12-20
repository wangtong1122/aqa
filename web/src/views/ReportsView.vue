<script setup lang="ts">
import WorkspacePanel from '@/components/WorkspacePanel.vue'
import { ChartNoAxesCombined } from '@lucide/vue'
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import {
  Check,
  Document,
  Download,
  Edit,
  Plus,
  Printer,
} from '@element-plus/icons-vue'
import { request } from '@/api/client'
import { reportsApi } from '@/api'
import { useLatestRequest } from '@/utils/useLatestRequest'
import { useAppStore } from '@/stores/app'
import type { ReleaseGate, ReportTemplate, TestReportItem } from '@/types/api'
import { GATE_DECISION_MAP, formatTime } from '@/utils/labels'
import MarkdownViewer from '@/components/MarkdownViewer.vue'

const store = useAppStore()

const loadingTemplates = ref(false)
const loadingReports = ref(false)
const loading = computed(() => loadingTemplates.value || loadingReports.value)
const generating = ref(false)
const exporting = ref(false)
const templates = ref<ReportTemplate[]>([])
const reports = ref<TestReportItem[]>([])
const selectedReportId = ref('')

// 生成报告表单
const genTemplateId = ref('')
const genTitle = ref('')

const activeReport = computed(
  () => reports.value.find((r) => r.id === selectedReportId.value) || reports.value[0] || null
)

// 仅整理预览中与页头重复的标题及历史模板的空分数，保留原报告及导出内容。
const previewMarkdown = computed(() => {
  const report = activeReport.value
  if (!report) return ''
  const lines = report.content_md.split('\n')
  if (/^#\s+/.test(lines[0]) && lines[0].slice(1).trim() === report.title.trim()) lines.shift()
  return lines.join('\n').replace(/质量评分\s*[:：]?\s*(?:None|null)\s*\/\s*100/g, '质量评分未评估')
})

function gateSummary(gate?: ReleaseGate) {
  const decision = gate?.decision || 'UNASSESSED'
  const label = GATE_DECISION_MAP[decision]?.label || decision
  return gate?.quality_score == null ? label : `${label} · ${gate.quality_score} 分`
}

const beginTemplates = useLatestRequest()
const beginReports = useLatestRequest()
const beginSave = useLatestRequest()

async function loadTemplates() {
  const current = beginTemplates()
  const project = store.activeProjectId
  loadingTemplates.value = Boolean(project)
  if (!project) return
  try {
    const list = await reportsApi.listTemplates(project)
    if (!current()) return
    templates.value = list
    if (!list.some(t => t.id === genTemplateId.value)) genTemplateId.value = list[0]?.id || ''
  } catch (err) {
    if (current()) ElMessage.error(err instanceof Error ? err.message : '加载报告模板失败')
  } finally {
    if (current()) loadingTemplates.value = false
  }
}

async function loadReports() {
  const current = beginReports()
  const { activeProjectId: project, activeVersionId: version } = store
  loadingReports.value = Boolean(project && version)
  if (!project || !version) return
  try {
    const list = await reportsApi.list(project, version)
    if (!current()) return
    reports.value = list
    if (!list.some(r => r.id === selectedReportId.value)) selectedReportId.value = list[0]?.id || ''
  } catch (err) {
    if (current()) ElMessage.error(err instanceof Error ? err.message : '加载版本测试报告失败')
  } finally {
    if (current()) loadingReports.value = false
  }
}

function refreshAll() {
  void loadTemplates()
  void loadReports()
}

async function handleGenerateReport() {
  if (!store.activeProjectId || !store.activeVersionId) return
  generating.value = true
  try {
    const rep = await request<{id?:string; task_id?:string}>(`/projects/${store.activeProjectId}/versions/${store.activeVersionId}/reports/generate`,{
      method:'POST', query:{background:true},body:{
      template_id: genTemplateId.value || null,
      title: genTitle.value.trim(),
    }})
    // 后台生成先返回任务编号，只有拿到报告 ID 后才能在报告列表中定位成品。
    if(!rep.id){
      ElMessage.success('报告已排队。可在「任务管理 → 调度队列」查看进度，完成后请刷新报告列表。')
      return
    }
    genTitle.value = ''
    await loadReports()
    selectedReportId.value = rep.id
    ElMessage.success('版本测试报告已生成')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '生成测试报告失败')
  } finally {
    generating.value = false
  }
}

async function handleExport(format: 'html' | 'md' | 'docx') {
  if (!activeReport.value || !store.activeProjectId || !store.activeVersionId) return
  exporting.value = true
  try {
    const safeTitle = (activeReport.value.title || 'version-report').replace(/[\\/:*?"<>|]+/g, '_')
    await reportsApi.exportReport(
      store.activeProjectId,
      store.activeVersionId,
      activeReport.value.id,
      format,
      `${safeTitle}.${format}`
    )
    const fmtName = format === 'docx' ? 'Word (.docx)' : format === 'html' ? '网页 (HTML)' : 'Markdown'
    ElMessage.success(`已导出 ${fmtName} 格式报告`)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '导出报告失败')
  } finally {
    exporting.value = false
  }
}

async function handlePrintPdf() {
  if (!activeReport.value || !store.activeProjectId || !store.activeVersionId) return
  try {
    const token = localStorage.getItem('aqa_access_token') || ''
    const url = `/api/v1/projects/${store.activeProjectId}/versions/${store.activeVersionId}/reports/${activeReport.value.id}/export?format=html`
    const resp = await fetch(url, { headers: token ? { Authorization: `Bearer ${token}` } : {} })
    if (!resp.ok) throw new Error('获取报告内容失败')
    const html = await resp.text()
    const win = window.open('', '_blank')
    if (!win) {
      ElMessage.warning('浏览器拦截了弹出窗口，请允许弹窗后再点击“打印 / 存 PDF”')
      return
    }
    win.document.open()
    win.document.write(html)
    win.document.close()
    win.focus()
    window.setTimeout(() => win.print(), 350)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '打开打印预览失败')
  }
}

// ---- 报告模板管理抽屉
const tplDrawerOpen = ref(false)
const savingTpl = ref(false)
const editingTplId = ref('')
const editingGlobal = computed(() =>
  templates.value.some(t => t.id === editingTplId.value && t.project_id === null)
)
const tplForm = reactive({
  name: '',
  description: '',
  template_md: '',
  is_default: false,
})

watch(
  [() => store.activeProjectId, () => store.activeVersionId],
  ([project], previous) => {
    reports.value = []
    selectedReportId.value = ''
    genTitle.value = ''
    if (project !== previous?.[0]) {
      beginSave()
      savingTpl.value = false
      templates.value = []
      genTemplateId.value = ''
      tplDrawerOpen.value = false
      void loadTemplates()
    }
    void loadReports()
  },
  { immediate: true }
)

function openTplDrawer() {
  tplDrawerOpen.value = true
  if (templates.value.length) {
    pickTemplate(templates.value[0])
  } else {
    startNewTemplate()
  }
}

function pickTemplate(tpl: ReportTemplate) {
  editingTplId.value = tpl.id
  tplForm.name = tpl.name
  tplForm.description = tpl.description || ''
  tplForm.template_md = tpl.template_md || ''
  tplForm.is_default = Boolean(tpl.is_default)
}

function startNewTemplate() {
  editingTplId.value = ''
  tplForm.name = ''
  tplForm.description = ''
  tplForm.template_md =
    templates.value[0]?.template_md ||
    `# {{ project.name }} · {{ version.name }} 版本测试报告\n\n> 生成时间：{{ generated_at }} | 结论：**{{ gate.decision_cn or gate.decision }}**（{% if gate.quality_score is not none %}评分 {{ gate.quality_score }}{% else %}评分未评估{% endif %}{% if gate.scope_level == "partial" %} · 局部结论{% endif %}）\n\n## 1. 测试概览\n\n- 纳入需求：{{ stats.requirements }}\n- 已锁定用例：{{ stats.cases_approved }} / {{ stats.cases_total }}\n- 回归通过率：{{ stats.reg_pass_rate }}\n- 未修复缺陷：{{ stats.defects_open }}\n`
  tplForm.is_default = false
}

async function saveTemplate() {
  if (!store.activeProjectId || !tplForm.name.trim() || tplForm.template_md.trim().length < 10) {
    ElMessage.warning('请填写模板名称与至少 10 个字符的模板正文')
    return
  }
  if (savingTpl.value) return
  const current = beginSave()
  const project = store.activeProjectId
  savingTpl.value = true
  try {
    const payload = {
      name: tplForm.name.trim(),
      description: tplForm.description.trim(),
      template_md: tplForm.template_md,
      is_default: tplForm.is_default,
    }
    const saved = editingTplId.value
      ? await reportsApi.updateTemplate(project, editingTplId.value, payload)
      : await reportsApi.createTemplate(project, payload)
    if (!current()) return
    // 创建已成功，即使列表刷新失败，再次保存也应更新同一模板。
    editingTplId.value = saved.id
    ElMessage.success('测试报告模板已保存')
    await loadTemplates()
  } catch (err) {
    if (current()) ElMessage.error(err instanceof Error ? err.message : '保存报告模板失败')
  } finally {
    if (current()) savingTpl.value = false
  }
}
</script>

<template>
  <div v-loading="loading" class="page-wrap">
    <WorkspacePanel
      title="版本测试报告"
      :icon="ChartNoAxesCombined"
      hint="汇总上线建议、需求覆盖、核心回归和缺陷，支持导出 Word、网页、PDF 或 Markdown。"
      refresh-label="刷新报告"
      @refresh="refreshAll"
    >
      <template #actions>
        <el-button :icon="Edit" :disabled="!store.activeProjectId || savingTpl" @click="openTplDrawer">管理报告模板</el-button>
      </template>

      <!-- 生成报告工具栏 -->
      <div class="filter-bar report-generator">
        <div class="filter-group" style="flex: 1">
          <el-select v-model="genTemplateId" placeholder="选择报告模板" class="report-template">
            <el-option v-for="t in templates" :key="t.id" :label="t.name" :value="t.id" />
          </el-select>
          <el-input v-model="genTitle" placeholder="报告标题（默认使用项目和版本名）" class="report-title-input" clearable />
          <el-button
            type="primary"
            :icon="Document"
            :loading="generating"
            :disabled="!store.activeVersionId"
            @click="handleGenerateReport"
          >
            生成版本测试报告
          </el-button>
        </div>
      </div>
    </WorkspacePanel>

    <!-- 左右分栏：历史报告清单 + 在线渲染预览 -->
    <div class="reports-layout">
      <aside v-if="reports.length > 1" class="panel report-list-pane">
        <div class="panel-header">
          <h2 class="panel-title">本版本已生成报告（{{ reports.length }}）</h2>
        </div>
        <div class="report-items">
          <button
            v-for="rep in reports"
            :key="rep.id"
            type="button"
            class="report-item"
            :class="{ active: activeReport?.id === rep.id }"
            :aria-pressed="activeReport?.id === rep.id"
            @click="selectedReportId = rep.id"
          >
            <div class="report-item-title">{{ rep.title }}</div>
            <div class="report-item-meta">
              <span
                v-if="rep.stats?.gate?.decision"
                class="status-pill"
                :class="GATE_DECISION_MAP[rep.stats.gate.decision]?.pill || 'pill-muted'"
              >
                {{ gateSummary(rep.stats.gate) }}
              </span>
              <span v-if="rep.stats?.gate?.scope_level === 'partial'" class="status-pill pill-warning">局部</span>
              <span class="num">{{ formatTime(rep.created_at) }}</span>
            </div>
            <div class="report-item-by">生成人：{{ rep.created_by }}</div>
          </button>
        </div>
      </aside>

      <section :key="activeReport?.id" class="panel report-preview-pane">
        <template v-if="activeReport">
          <div class="panel-header">
            <div>
              <h2 class="panel-title">{{ activeReport.title }}</h2>
              <div class="num" style="font-size: 12px; color: var(--text-muted); margin-top: 2px">
                生成人：{{ activeReport.created_by }} · 时间：{{ formatTime(activeReport.created_at) }}
              </div>
            </div>
            <div class="filter-group">
              <el-dropdown trigger="click">
                <el-button :icon="Download" :loading="exporting">导出报告</el-button>
                <template #dropdown>
                  <el-dropdown-menu>
                    <el-dropdown-item @click="handleExport('docx')">Word</el-dropdown-item>
                    <el-dropdown-item @click="handleExport('md')">Markdown</el-dropdown-item>
                    <el-dropdown-item @click="handleExport('html')">网页 HTML</el-dropdown-item>
                    <el-dropdown-item :icon="Printer" divided @click="handlePrintPdf">打印 / 存 PDF</el-dropdown-item>
                  </el-dropdown-menu>
                </template>
              </el-dropdown>
            </div>
          </div>

          <!-- 关键指标摘要条 -->
          <div v-if="activeReport.stats?.stats" class="report-kpi-strip">
            <div class="r-kpi">
              <span class="r-kpi-label">上线评估</span>
              <span
                class="status-pill"
                :class="GATE_DECISION_MAP[activeReport.stats.gate?.decision || 'UNASSESSED']?.pill || 'pill-muted'"
              >
                {{ gateSummary(activeReport.stats.gate) }}
              </span>
              <span
                v-if="activeReport.stats.gate?.scope_level === 'partial'"
                class="status-pill pill-warning"
                style="margin-top: 4px"
              >
                局部结论
              </span>
            </div>
            <div class="r-kpi">
              <span class="r-kpi-label">已生效用例</span>
              <strong class="num">{{ activeReport.stats.stats.cases_approved }} / {{ activeReport.stats.stats.cases_total }}</strong>
            </div>
            <div class="r-kpi">
              <span class="r-kpi-label">回归执行 / 通过率</span>
              <strong class="num">
                {{ activeReport.stats.stats.reg_coverage ? `${activeReport.stats.stats.reg_coverage} · ` : ''
                }}{{ activeReport.stats.stats.reg_pass_rate }}
              </strong>
            </div>
            <div class="r-kpi">
              <span class="r-kpi-label">未解决缺陷</span>
              <strong class="num" style="color: var(--danger)">{{ activeReport.stats.stats.defects_open }}</strong>
            </div>
          </div>

          <div class="panel-body report-render-box">
            <MarkdownViewer :content="previewMarkdown" />
          </div>
        </template>
        <div v-else class="panel-body">
          <div class="report-empty">
            <h2 class="panel-title">报告预览</h2>
            <p>生成或选择一份报告，即可在这里预览和导出。</p>
          </div>
        </div>
      </section>
    </div>

    <!-- 报告模板编辑抽屉 -->
    <el-drawer v-model="tplDrawerOpen" title="测试报告模板管理" size="var(--drawer-detail)" destroy-on-close>
      <div v-loading="savingTpl" class="tpl-drawer-body">
        <div class="tpl-head">
          <div class="filter-group">
            <button
              v-for="t in templates"
              :key="t.id"
              type="button"
              class="tpl-chip"
              :class="{ active: t.id === editingTplId }"
              @click="pickTemplate(t)"
            >
              {{ t.name }}
            </button>
          </div>
          <el-button size="small" :icon="Plus" @click="startNewTemplate">新建项目模板</el-button>
        </div>

        <el-alert
          v-if="editingGlobal"
          type="warning"
          show-icon
          :closable="false"
          title="正在编辑全局模板"
          description="保存后，所有使用此模板的项目都会应用更改。若只想用于当前项目，请选择「新建项目模板」。"
        />
        <div class="callout-box callout-info template-variables">
          可用模板变量：<span class="mono">project.name</span>、<span class="mono">version.name</span>、<span class="mono">generated_at</span>、
          <span class="mono">gate (decision / quality_score / summary / checklist)</span>、
          <span class="mono">stats (requirements / cases_approved / reg_pass_rate / defects_open / sev / by_type)</span>、
          <span class="mono">requirements[]</span>、<span class="mono">defects[]</span>。
        </div>

        <el-form label-position="top">
          <div class="two-col">
            <el-form-item label="模板名称" required>
              <el-input v-model="tplForm.name" placeholder="例如 项目标准发版测试报告模板" />
            </el-form-item>
            <el-form-item :label="editingGlobal ? '设为全局默认模板' : '设为项目默认模板'">
              <el-switch v-model="tplForm.is_default" />
            </el-form-item>
          </div>
          <el-form-item label="模板说明">
            <el-input v-model="tplForm.description" />
          </el-form-item>
          <el-form-item label="Markdown 模板正文" required>
            <el-input v-model="tplForm.template_md" type="textarea" :rows="18" class="code-editor-textarea" />
          </el-form-item>
          <div style="display: flex; justify-content: flex-end">
            <el-button type="primary" :icon="Check" :loading="savingTpl" @click="saveTemplate">
              {{ editingGlobal ? '保存全局模板' : '保存模板' }}
            </el-button>
          </div>
        </el-form>
      </div>
    </el-drawer>
  </div>
</template>

<style scoped>
.report-generator { border: 0; padding: 0; }
.report-generator .filter-group { gap: 14px; }
.report-template { width: 260px; }
.report-title-input { max-width: 340px; }
.report-generator .el-button { margin-left: auto; }
.report-generator :deep(.el-select__wrapper), .report-generator .el-button { min-height: var(--el-component-size); }
@media (max-width: 720px) {
  .report-generator .filter-group { display: grid; grid-template-columns: minmax(0, 1fr); gap: 10px; }
  .report-generator .filter-group > * { width: 100%; max-width: none; }
}
.report-empty { padding: 36px 12px; text-align: center; color: var(--text-muted); }
.reports-layout {
  display: grid;
  grid-template-columns: 260px minmax(0, 1fr);
  gap: 16px;
  align-items: start;
}

/* 只有一份报告时直接阅读，避免单条目录和嵌套纵向滚动。 */
.report-preview-pane:only-child {
  grid-column: 1 / -1;
  width: 100%;
  max-width: 1200px;
  margin-inline: auto;
  max-height: none;
  overflow: visible;
}
.report-preview-pane:only-child .report-render-box { overflow-y: visible; }
.report-preview-pane .panel-header > div:first-child { min-width: 0; overflow-wrap: anywhere; }

@media (min-width: 1041px) {
  .report-list-pane, .report-preview-pane {
    display: flex;
    flex-direction: column;
    max-height: max(320px, calc(100dvh - 204px));
    overflow-y: auto;
  }
  .report-items { overflow-y: auto; }
  .panel-header, .report-kpi-strip { flex-shrink: 0; }
}
@media (min-width: 1041px) and (min-height: 700px) {
  .report-render-box { overflow-y: auto; }
}

.report-items {
  padding: 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.report-item {
  width: 100%;
  overflow-wrap: anywhere;
  text-align: left;
  padding: 11px 12px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  cursor: pointer;
}

.report-item:hover {
  border-color: var(--primary-border);
  background: var(--bg-hover);
}

.report-item.active {
  border-color: var(--primary);
  background: var(--primary-soft);
}

.report-item-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-strong);
  line-height: 1.4;
}

.report-item-meta {
  margin-top: 6px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  font-size: 12px;
  color: var(--text-muted);
}

.report-item-by {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-muted);
}

@media (max-width: 1040px) {
  .reports-layout { grid-template-columns: minmax(0, 1fr); }
  .report-items { flex-direction: row; overflow-x: auto; }
  .report-item { flex: 0 0 min(88%, 300px); min-width: 0; }
  .report-item:only-child { flex-basis: 100%; }
}

.report-kpi-strip {
  display: flex;
  align-items: center;
  gap: 8px 16px;
  flex-wrap: wrap;
  padding: 12px 18px;
  background: var(--bg-subtle);
  border-bottom: 1px solid var(--border-subtle);
}

.r-kpi {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
}

.r-kpi-label {
  font-size: 12px;
  color: var(--text-muted);
}

.tpl-drawer-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.template-variables { display: block; line-height: 1.8; }
.tpl-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.tpl-chip {
  padding: 6px 12px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: var(--bg-surface);
  color: var(--text);
  font-size: 12px;
  cursor: pointer;
}

.tpl-chip.active {
  border-color: var(--primary);
  background: var(--primary-soft);
  color: var(--primary);
  font-weight: 600;
}

</style>

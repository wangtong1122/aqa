<script setup lang="ts">
import VersionWriteHint from '@/components/VersionWriteHint.vue'
import WorkspacePanel from '@/components/WorkspacePanel.vue'
import { Compass } from '@lucide/vue'
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  Delete,
  MagicStick,
  Picture,
  VideoPlay,
  WarningFilled,
} from '@element-plus/icons-vue'
import { explorationsApi, modelsApi, projectsApi, requirementsApi } from '@/api'
import { getStoredToken } from '@/api/client'
import MarkdownViewer from '@/components/MarkdownViewer.vue'
import RecordingPlayer from '@/components/RecordingPlayer.vue'
import PageTaskWorkbench from '@/components/PageTaskWorkbench.vue'
import { useAppStore } from '@/stores/app'
import type {
  ExplorationCharterSuggestion,
  ExplorationPersona,
  ExplorationSessionItem,
  ProjectDetail,
  RequirementItem,
} from '@/types/api'
import { DIMENSION_LABELS, SEVERITY_MAP } from '@/utils/labels'

const router = useRouter()
const store = useAppStore()

const loading = ref(false)
const sessions = ref<ExplorationSessionItem[]>([])
const personas = ref<ExplorationPersona[]>([])
const projectDetail = ref<ProjectDetail | null>(null)
const requirements = ref<RequirementItem[]>([])

const activeSession = ref<ExplorationSessionItem | null>(null)
const detailLoading = ref(false)
const recording = ref<InstanceType<typeof RecordingPlayer> | null>(null)
// 录像元数据也包括录制失败的片段，只有已保存且有相对路径的片段才能播放。
const savedClips = computed(() => new Set(
  activeSession.value?.artifacts_meta?.videos
    ?.filter(v => v.status === 'available' && v.rel_path)
    .map(v => v.clip)
))
const anomaliesOnly = ref(false)
const visibleSteps = computed(() => {
  const steps = activeSession.value?.step_logs || []
  return anomaliesOnly.value ? steps.filter(s => s.review?.has_anomaly || s.console_errors?.length || s.failed_requests?.length || s.business_errors?.length || s.ui_anomalies?.length) : steps
})
watch(() => activeSession.value?.id, () => { anomaliesOnly.value = false })
const screenshotBlobs = ref<Record<string, string>>({})
const previewUrl = ref('')
const previewVisible = ref(false)

// ---- 发起探索弹窗 & 智能章程推荐
const launchOpen = ref(false)
const launching = ref(false)
const suggesting = ref(false)
const suggestions = ref<ExplorationCharterSuggestion[]>([])
const availableModels = ref<string[]>([])
const launchErrors = reactive({ title: '', charter: '' })

const form = reactive({
  title: '',
  charter: '',
  persona: 'flow_walker',
  surface_code: 'web',
  actor: '',
  requirement_id: '' as string,
  start_path: '/',
  max_steps: 45,
  allow_destructive: false,
  model: '',
})

const uiSurfaces = computed(() => {
  const list = projectDetail.value?.surfaces || []
  const ui = list.filter((s) => s.kind !== 'api')
  return ui.length ? ui : list
})

const accounts = computed(() => projectDetail.value?.accounts || [])

const personaLabel = (id: string) => personas.value.find((p) => p.id === id)?.label || id

const statusPill = (status: string) => {
  if (status === 'completed') return { text: '已完成', cls: 'pill-success' }
  if (status === 'cancelled') return { text: '已取消', cls: 'pill-muted' }
  if (status === 'queued') return { text: '排队中', cls: 'pill-muted' }
  if (status === 'failed') return { text: '异常结束', cls: 'pill-danger' }
  return { text: '探索中', cls: 'pill-primary' }
}

let listRequest = 0
let detailRequest = 0
let screenshotController = new AbortController()

function resetSession() {
  detailRequest++
  activeSession.value = null
  detailLoading.value = false
  previewVisible.value = false
  previewUrl.value = ''
  screenshotController.abort()
  screenshotController = new AbortController()
  for (const url of Object.values(screenshotBlobs.value)) {
    URL.revokeObjectURL(url)
  }
  screenshotBlobs.value = {}
}

onBeforeUnmount(() => {
  listRequest++
  resetSession()
})

async function loadAll(preferredId?: string) {
  const request = ++listRequest
  if (!store.activeProjectId || !store.activeVersionId) return
  loading.value = true
  try {
    const [expResp, detail, reqs] = await Promise.all([
      explorationsApi.list(store.activeProjectId, store.activeVersionId),
      projectsApi.get(store.activeProjectId),
      requirementsApi.list(store.activeProjectId, store.activeVersionId),
    ])
    if (request !== listRequest) return
    sessions.value = expResp.items
    personas.value = expResp.personas
    projectDetail.value = detail
    requirements.value = reqs

    const keep = preferredId || activeSession.value?.id
    const selected = sessions.value.find(s => s.id === keep) || sessions.value[0]
    if (selected) await selectSession(selected.id)
    else resetSession()
  } catch (err) {
    if (request === listRequest) ElMessage.error(err instanceof Error ? err.message : '加载探索记录失败')
  } finally {
    if (request === listRequest) loading.value = false
  }
}

async function selectSession(sessionId: string, background = false) {
  const { activeProjectId: projectId, activeVersionId: versionId } = store
  if (!projectId || !versionId) return
  if (sessionId !== activeSession.value?.id) resetSession()
  const request = ++detailRequest
  if (!background) detailLoading.value = true
  try {
    const detail = await explorationsApi.detail(projectId, versionId, sessionId)
    if (request !== detailRequest) return
    activeSession.value = detail
    const { signal } = screenshotController
    const token = getStoredToken()
    const shots = new Set((detail.step_logs || []).map(step => step.screenshot))
    for (const filename of shots) {
      if (!filename || filename in screenshotBlobs.value) continue
      const url = explorationsApi.screenshotUrl(projectId, versionId, sessionId, filename)
      // 同一场探索只加载新增截图。离开时中止请求，避免旧截图覆盖同名文件。
      screenshotBlobs.value[filename] = ''
      void fetch(url, {
        credentials: 'include', signal,
        headers: token ? { Authorization: `Bearer ${token}` } : {},
      }).then(async response => {
        if (!response.ok) throw new Error('截图暂不可用')
        const blob = await response.blob()
        if (!signal.aborted) screenshotBlobs.value[filename] = URL.createObjectURL(blob)
      }).catch(() => {
        // 占位键代表下载中。失败后删除占位，下一次进度刷新才能重新尝试加载这张截图。
        if (!signal.aborted) delete screenshotBlobs.value[filename]
      })
    }
  } catch (err) {
    if (!background && request === detailRequest) ElMessage.error(err instanceof Error ? err.message : '加载探索详情失败')
  } finally {
    if (request === detailRequest) detailLoading.value = false
  }
}

async function openLaunchDialog() {
  if (!store.activeProjectId || !store.activeVersionId) {
    ElMessage.warning('请先选择项目与版本')
    return
  }
  form.title = ''
  form.charter = ''
  form.persona = 'flow_walker'
  form.surface_code = uiSurfaces.value[0]?.code || 'web'
  form.actor = accounts.value[0]?.alias || ''
  form.requirement_id = ''
  form.start_path = '/'
  form.max_steps = 45
  form.allow_destructive = false
  form.model = ''
  launchErrors.title = ''
  launchErrors.charter = ''
  launchOpen.value = true
  modelsApi.get().then((cfg) => { availableModels.value = Object.keys(cfg.models || {}) }).catch(() => { availableModels.value = [] })
  await loadCharterSuggestions()
}

async function loadCharterSuggestions() {
  if (!store.activeProjectId || !store.activeVersionId) return
  suggesting.value = true
  try {
    suggestions.value = await explorationsApi.suggestCharters(store.activeProjectId, store.activeVersionId)
    if (!form.title && suggestions.value.length) {
      applySuggestion(suggestions.value[0])
    }
  } catch {
    suggestions.value = []
  } finally {
    suggesting.value = false
  }
}

function applySuggestion(s: ExplorationCharterSuggestion) {
  form.title = s.title
  form.charter = s.charter
  form.persona = s.persona
  form.surface_code = s.surface_code || form.surface_code
  form.actor = s.actor || form.actor
  form.requirement_id = s.requirement_id || ''
  form.start_path = s.start_path || '/'
  form.max_steps = s.max_steps || 45
  launchErrors.title = ''
  launchErrors.charter = ''
}

async function submitLaunch() {
  launchErrors.title = ''
  launchErrors.charter = ''
  if (!form.title.trim()) {
    launchErrors.title = '请填写探索标题'
  }
  if (!form.charter.trim()) {
    launchErrors.charter = '请填写本次探索重点'
  }
  if (launchErrors.title || launchErrors.charter) {
    ElMessage.warning('请完善必填项后发起探索')
    return
  }
  launching.value = true
  try {
    const resp = await explorationsApi.start(store.activeProjectId, store.activeVersionId, {
      title: form.title.trim(),
      charter: form.charter.trim(),
      persona: form.persona,
      surface_code: form.surface_code,
      actor: form.actor,
      requirement_id: form.requirement_id || null,
      start_path: form.start_path.trim() || '/',
      max_steps: form.max_steps,
      allow_destructive: form.allow_destructive,
      model: form.model.trim() || null,
    })
    launchOpen.value = false
    ElMessage.success('已提交探索任务，可在标题栏的「AI 任务」查看进度。')
    await loadAll(resp.session_id)
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '发起探索失败')
  } finally {
    launching.value = false
  }
}

function onExploreTaskProgress() {
  if (activeSession.value) void selectSession(activeSession.value.id, true)
}

async function removeSession(s: ExplorationSessionItem) {
  try {
    await ElMessageBox.confirm(`确认删除探索记录「${s.title}」吗？`, '删除确认', { type: 'warning' })
    await explorationsApi.remove(store.activeProjectId, store.activeVersionId, s.id)
    ElMessage.success('已删除')
    await loadAll()
  } catch (error) {
    if (error instanceof Error) ElMessage.error(error.message)
  }
}

function openPreview(fn: string) {
  const url = screenshotBlobs.value[fn]
  if (!url) return
  previewUrl.value = url
  previewVisible.value = true
}

function formatBusinessError(be: Record<string, unknown>): string {
  const parts: string[] = []
  const method = String(be.method || '').trim()
  const status = be.status !== undefined && be.status !== null ? `HTTP ${be.status}` : ''
  const url = String(be.url || '').trim()
  const codeVal = be.code ?? be.errCode ?? be.error_code ?? be.biz_code
  const msgVal = be.message ?? be.msg ?? be.error ?? be.detail ?? be.reason
  if (status || method) parts.push([status, method].filter(Boolean).join(' '))
  if (codeVal !== undefined && codeVal !== null && String(codeVal) !== '') {
    parts.push(`[业务码 ${String(codeVal)}]`)
  }
  if (msgVal !== undefined && msgVal !== null && String(msgVal).trim()) {
    parts.push(String(msgVal).trim())
  }
  if (url) parts.push(url)
  return parts.length ? parts.join(' · ') : JSON.stringify(be)
}

watch(
  () => [store.activeProjectId, store.activeVersionId],
  () => {
    resetSession()
    sessions.value = []
    requirements.value = []
    projectDetail.value = null
    loading.value = false
    void loadAll()
  },
  { immediate: true }
)
</script>

<template>
  <div class="page-wrap">
    <WorkspacePanel
      title="AI 自主探索"
      :icon="Compass"
      hint="回放 AI 浏览器操作，查看截图、发现的缺陷和生成的用例草稿。"
      refresh-label="刷新探索记录"
      @refresh="loadAll()"
    >
      <template #tasks>
        <PageTaskWorkbench
          v-if="activeSession?.task_id"
          :project-id="store.activeProjectId"
          :version-id="store.activeVersionId"
          scope="exploration"
          :fixed-task-id="activeSession.task_id"
          title="探索进度与操作记录"
          @task-completed="loadAll()"
          @task-progress="onExploreTaskProgress"
        />
      </template>
      <template #actions>
        <el-button type="primary" :icon="VideoPlay" :disabled="!store.canWriteVersion" @click="openLaunchDialog">开始自主探索</el-button>
      </template>
      <VersionWriteHint action="开始探索" />

      <div v-loading="loading" class="explore-grid">
        <!-- 左侧：历史探索记录列表 -->
        <section class="list-panel">
          <div class="panel-header">
            <h2 class="panel-title">
              探索记录（{{ sessions.length }}）
            </h2>
          </div>

          <el-empty v-if="!sessions.length" description="暂无探索记录" :image-size="64" />

          <div v-else class="session-list">
            <div
              v-for="s in sessions"
              :key="s.id"
              role="button"
              tabindex="0"
              class="session-item"
              :class="{ active: activeSession?.id === s.id }"
              :aria-current="activeSession?.id === s.id ? 'true' : undefined"
              @click="selectSession(s.id)"
              @keydown.enter.self="selectSession(s.id)"
              @keydown.space.prevent.self="selectSession(s.id)"
            >
              <div class="session-top">
                <span class="session-title">{{ s.title }}</span>
                <span class="status-pill" :class="statusPill(s.status).cls">
                  <span class="status-dot" />
                  {{ statusPill(s.status).text }}
                </span>
              </div>
              <div class="session-meta">
                <span>{{ personaLabel(s.persona) }}</span>
                <span>·</span>
                <span>{{ s.surface_code }} / {{ s.actor || '匿名' }}</span>
              </div>
              <div class="session-stats tabular-nums">
                <span>步数 {{ s.steps_executed }}/{{ s.max_steps }}</span>
                <span>页面 {{ s.pages_visited_count }}</span>
                <span :class="{ 'text-danger': s.findings_count > 0 }">缺陷 {{ s.findings_count }}</span>
                <span>用例 {{ s.cases_proposed_count }}</span>
                <el-tooltip v-if="store.canEdit" content="删除此探索记录" placement="top">
                  <el-button
                    class="del-btn"
                    link
                    type="danger"
                    :icon="Delete"
                    aria-label="删除探索记录"
                    @click.stop="removeSession(s)"
                  />
                </el-tooltip>
              </div>
            </div>
          </div>
        </section>

        <!-- 右侧：探索详情与步进截图回放 -->
        <section v-loading="detailLoading" class="detail-panel">
          <el-empty v-if="!activeSession" description="选择一条探索记录，查看操作步骤和发现的问题" :image-size="72" />

          <template v-else>
            <div class="detail-header">
              <div>
                <div class="detail-title-row">
                  <h2 class="detail-title">{{ activeSession.title }}</h2>
                  <span class="status-pill" :class="statusPill(activeSession.status).cls">
                    <span class="status-dot" />
                    {{ statusPill(activeSession.status).text }}
                  </span>
                  <span class="status-pill pill-muted">{{ personaLabel(activeSession.persona) }}</span>
                </div>
                <p class="charter-text">{{ activeSession.charter }}</p>
              </div>
            </div>

            <div class="kpi-strip metric-strip num">
              <div class="kpi-mini">
                <span class="kpi-label">操作步数</span>
                <strong class="kpi-val">{{ activeSession.steps_executed }} / {{ activeSession.max_steps }}</strong>
              </div>
              <div class="kpi-mini">
                <span class="kpi-label">访问页面</span>
                <strong class="kpi-val">{{ activeSession.pages_visited_count }}</strong>
              </div>
              <div class="kpi-mini">
                <span class="kpi-label">发现缺陷</span>
                <strong class="kpi-val" :class="{ 'text-danger': activeSession.findings_count > 0 }">
                  {{ activeSession.findings_count }}
                </strong>
              </div>
              <div class="kpi-mini">
                <span class="kpi-label">生成用例</span>
                <strong class="kpi-val">{{ activeSession.cases_proposed_count }}</strong>
              </div>
              <div class="kpi-mini">
                <span class="kpi-label">防误删保护</span>
                <strong class="kpi-val">{{ activeSession.allow_destructive ? '已放开删除' : '已保护（禁止删除）' }}</strong>
              </div>
            </div>

            <div v-if="activeSession.error" class="callout-box callout-danger" style="margin-bottom: 14px">
              <div><strong>执行异常：</strong>{{ activeSession.error }}</div>
            </div>
            <section v-if="activeSession.summary?.trim()" class="exploration-summary">
              <strong>AI 探索总结</strong>
              <MarkdownViewer ai :content="activeSession.summary" />
            </section>

            <!-- 发现缺陷与沉淀用例 -->
            <div v-if="(activeSession.defects?.length || 0) + (activeSession.proposed_cases?.length || 0) > 0" class="outcome-grid">
              <div v-if="activeSession.defects?.length" class="sub-box">
                <div class="sub-head">
                  <span>发现的缺陷（{{ activeSession.defects.length }}）</span>
                  <el-button link type="primary" @click="router.push('/defects')">前往缺陷中心</el-button>
                </div>
                <div v-for="d in activeSession.defects" :key="d.id" class="sub-row">
                  <span class="status-pill" :class="SEVERITY_MAP[d.severity]?.pill || 'pill-muted'">
                    {{ SEVERITY_MAP[d.severity]?.label || d.severity }}
                  </span>
                  <span class="mono">{{ d.code }}</span>
                  <span class="sub-text">{{ d.title }}</span>
                  <span class="status-pill pill-muted">{{ d.defect_type }}</span>
                </div>
              </div>

              <div v-if="activeSession.proposed_cases?.length" class="sub-box">
                <div class="sub-head">
                  <span>自动整理的用例草稿（{{ activeSession.proposed_cases.length }}）</span>
                  <el-button link type="primary" @click="router.push('/test-cases')">去评审生效</el-button>
                </div>
                <div v-for="c in activeSession.proposed_cases" :key="c.id" class="sub-row">
                  <span class="status-pill pill-primary">{{ c.priority }}</span>
                  <span class="mono">{{ c.code }}</span>
                  <span class="sub-text">{{ c.title }}</span>
                  <span class="status-pill pill-muted">{{ DIMENSION_LABELS[c.dimension] || c.dimension }}</span>
                </div>
              </div>
            </div>

            <RecordingPlayer ref="recording" v-if="activeSession.status !== 'running'" :key="activeSession.id"
              :meta="activeSession.artifacts_meta" :project="activeSession.project_id" kind="exploration" :source="activeSession.id" />

            <!-- 探索步进时间线 -->
            <div class="timeline-head">
              <h3>操作步骤和截图（{{ activeSession.step_logs?.length || 0 }} 步）</h3>
              <el-checkbox v-model="anomaliesOnly">只看异常</el-checkbox>
            </div>

            <div class="steps-wrap">
              <p v-if="anomaliesOnly && !visibleSteps.length" role="status">没有检测到异常。业务结果是否正确，还要看各项检查是否通过。</p>
              <div v-for="st in visibleSteps" :key="st.step" class="step-card">
                <div class="step-main">
                  <div class="step-top">
                    <span class="step-badge tabular-nums">#{{ st.step }}</span>
                    <span class="status-pill pill-primary">{{ st.action }}</span>
                    <el-button
                      v-if="st.video_clip != null && st.video_offset_s != null && savedClips.has(st.video_clip)"
                      text type="primary" size="small" :icon="VideoPlay"
                      :aria-label="`回放第 ${st.step} 步`"
                      @click="recording?.replay(st.video_clip, st.video_offset_s)"
                    >回放此步 · 约 {{ Math.floor(st.video_offset_s) }} 秒</el-button>
                    <code class="step-target">{{ st.target }}</code>
                    <span v-if="st.revisited" class="status-pill pill-muted">已访问状态</span>
                    <span v-if="st.console_errors?.length" class="status-pill pill-danger">
                      JS 报错 {{ st.console_errors.length }}
                    </span>
                    <span v-if="st.failed_requests?.length" class="status-pill pill-warning">
                      异常接口 {{ st.failed_requests.length }}
                    </span>
                    <span v-if="st.business_errors?.length" class="status-pill pill-danger">
                      业务异常 {{ st.business_errors.length }}
                    </span>
                  </div>
                  <div class="step-url">{{ st.title || '无标题' }} · {{ st.url }}</div>
                  <div v-if="st.review" class="review">
                    <div v-if="st.review.purpose"><b>操作依据</b><MarkdownViewer ai inline :content="st.review.purpose" /></div>
                    <div v-if="st.review.expected"><b>预期结果</b><MarkdownViewer ai inline :content="st.review.expected" /></div>
                    <div><b>实际观察</b>{{ st.review.observation }} <span v-if="st.timings_ms?.total"> · {{ st.timings_ms.total }} ms</span></div>
                    <div><b>复核建议</b>{{ st.review.advice }}</div>
                  </div>
                  <p v-if="st.note" class="step-note">{{ st.note }}</p>
                  <div v-if="st.console_errors?.length" class="err-box">
                    <div v-for="(ce, i) in st.console_errors.slice(0, 3)" :key="i" class="err-line">
                      <el-icon><WarningFilled /></el-icon> {{ ce }}
                    </div>
                  </div>
                  <div v-if="st.failed_requests?.length" class="err-box">
                    <div v-for="(fr, i) in st.failed_requests.slice(0, 3)" :key="i" class="err-line">
                      HTTP {{ fr.status }} {{ fr.method }} {{ fr.url }}
                    </div>
                  </div>
                  <div v-if="st.business_errors?.length" class="err-box biz-err-box">
                    <div v-for="(be, i) in st.business_errors.slice(0, 5)" :key="i" class="err-line">
                      <el-icon><WarningFilled /></el-icon> {{ formatBusinessError(be) }}
                    </div>
                  </div>
                </div>

                <button
                  v-if="st.screenshot && screenshotBlobs[st.screenshot]"
                  type="button"
                  class="step-thumb"
                  :aria-label="`放大查看第 ${st.step} 步截图`"
                  @click="openPreview(st.screenshot)"
                >
                  <img :src="screenshotBlobs[st.screenshot]" :alt="`第 ${st.step} 步探索页面截图`" />
                  <span class="thumb-hint"><el-icon><Picture /></el-icon> 放大</span>
                </button>
              </div>
            </div>
          </template>
        </section>
      </div>
    </WorkspacePanel>

    <!-- 发起自主探索弹窗 -->
    <el-dialog v-model="launchOpen" title="发起 AI 自主探索" width="var(--dialog-wide)" destroy-on-close>
      <div class="suggest-box" v-loading="suggesting">
        <div class="suggest-head">
          <span><el-icon><MagicStick /></el-icon> 选择推荐的测试重点，自动填写下方表单。</span>
          <el-button link type="primary" @click="loadCharterSuggestions">换一批</el-button>
        </div>
        <div class="suggest-list">
          <button
            v-for="(s, idx) in suggestions"
            :key="idx"
            type="button"
            class="suggest-chip"
            @click="applySuggestion(s)"
          >
            <span class="chip-src">{{ s.source }}</span>
            <span class="chip-title">{{ s.title }}</span>
          </button>
        </div>
      </div>

      <el-form label-position="top" style="margin-top: 14px">
        <el-form-item label="探索标题" required :error="launchErrors.title">
          <el-input
            v-model="form.title"
            placeholder="例如：项目经理角色单价与跨部门越权自主探索"
            @input="launchErrors.title = ''"
          />
        </el-form-item>

        <div class="three-col">
          <el-form-item label="探索角色">
            <el-select v-model="form.persona" style="width: 100%">
              <el-option v-for="p in personas" :key="p.id" :label="p.label" :value="p.id">
                <div>{{ p.label }}</div>
                <div style="font-size: 12px; color: var(--text-muted)">{{ p.desc }}</div>
              </el-option>
            </el-select>
          </el-form-item>
          <el-form-item label="测试入口">
            <el-select v-model="form.surface_code" style="width: 100%">
              <el-option v-for="s in uiSurfaces" :key="s.code" :label="`${s.name} (${s.code})`" :value="s.code" />
            </el-select>
          </el-form-item>
          <el-form-item label="使用的测试账号">
            <el-select v-model="form.actor" clearable placeholder="匿名访问" style="width: 100%">
              <el-option v-for="a in accounts" :key="a.alias" :label="`${a.alias} (${a.role})`" :value="a.alias" />
            </el-select>
          </el-form-item>
        </div>

        <div class="three-col">
          <el-form-item label="从哪个页面开始">
            <el-input v-model="form.start_path" placeholder="/ 或 /#/overview" />
          </el-form-item>
          <el-form-item label="关联版本需求（可选）">
            <el-select v-model="form.requirement_id" clearable placeholder="不限定需求" style="width: 100%">
              <el-option v-for="r in requirements" :key="r.id" :label="`${r.code} ${r.title}`" :value="r.id" />
            </el-select>
          </el-form-item>
          <el-form-item label="最多操作步数（3–500）">
            <div style="width: 100%">
              <el-input-number v-model="form.max_steps" :min="3" :max="500" style="width: 100%" />
              <el-slider v-model="form.max_steps" :min="3" :max="500" size="small" style="margin-top: 2px" />
            </div>
          </el-form-item>
        </div>

        <el-form-item label="探索重点" required :error="launchErrors.charter">
          <el-input
            v-model="form.charter"
            type="textarea"
            :rows="4"
            placeholder="描述探索目标、关注页面、越权点或异常场景…"
            @input="launchErrors.charter = ''"
          />
        </el-form-item>

        <el-form-item label="使用模型（选填）">
          <el-select v-model="form.model" clearable placeholder="沿用「AI 自主探索」环节默认模型" style="width: 100%">
            <el-option v-for="m in availableModels" :key="m" :label="m" :value="m" />
          </el-select>
        </el-form-item>

        <el-form-item>
          <el-checkbox v-model="form.allow_destructive">
            允许点击“删除/清空”类破坏性按钮（默认关闭，建议保持关闭以保护测试环境）
          </el-checkbox>
        </el-form-item>
      </el-form>

      <template #footer>
        <el-button @click="launchOpen = false">取消</el-button>
        <el-button type="primary" :loading="launching" :icon="VideoPlay" @click="submitLaunch">
          开始自主探索
        </el-button>
      </template>
    </el-dialog>

    <!-- 截图放大预览 -->
    <el-dialog v-model="previewVisible" title="探索步骤截图" width="85%">
      <img v-if="previewUrl" :src="previewUrl" style="width: 100%; border: 1px solid var(--border); border-radius: 6px" />
    </el-dialog>
  </div>
</template>

<style scoped>
.explore-grid {
  display: grid;
  grid-template-columns: clamp(250px, 23%, 320px) minmax(0, 1fr);
}
.list-panel {
  align-self: start;
  position: sticky;
  top: 68px;
  max-height: calc(100dvh - 84px);
  border-right: 1px solid var(--border-subtle);
  overflow: auto;
}
.detail-panel {
  min-width: 0;
  padding: 16px;
}
.list-panel .panel-body,
.session-list {
  padding: 12px 14px;
}
.session-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.session-item {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px;
  cursor: pointer;
  background: var(--bg-surface);
}
.session-item:hover {
  border-color: var(--primary-border);
  background: var(--bg-hover);
}
.session-item.active {
  border-color: var(--primary-border);
  background: var(--primary-soft);
}
.session-top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
}
.session-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-strong);
  line-height: 1.4;
}
.session-meta {
  display: flex;
  gap: 6px;
  font-size: 12px;
  color: var(--text-muted);
  margin-top: 6px;
}
.session-stats {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 12px;
  color: var(--text);
  margin-top: 8px;
}
.del-btn {
  margin-left: auto;
}
.detail-header {
  padding: 0;
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  margin-bottom: 14px;
}
.detail-title-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.detail-title {
  margin: 0;
  font-size: 17px;
  font-weight: 600;
}
.charter-text {
  margin: 8px 0 0;
  font-size: 13px;
  color: var(--text-muted);
  line-height: 1.6;
}
.kpi-strip {
  display: grid;
  grid-template-columns: repeat(4,minmax(0,1fr)) minmax(168px,1.5fr);
  gap: 0;
  margin: 6px 0 14px;
}
.kpi-strip .kpi-mini {
  display: grid;
  align-content: start;
  padding: 4px 12px;
  gap: 3px;
}
.kpi-strip .kpi-mini:first-child { padding-left: 0; }
.kpi-strip .kpi-label { font-size: 13px; color: var(--text-muted); font-weight: 400; }
.kpi-val { font-size: 17px; color: var(--text-strong); }
.kpi-mini:last-child .kpi-val { font-size: 14px; line-height: 26px; }
.text-danger {
  color: var(--danger);
}
.exploration-summary {
  padding-block: 14px;
  border-top: 1px solid var(--border);
  margin-bottom: 16px;
}
.exploration-summary > strong {
  color: var(--primary);
}
.exploration-summary :deep(table) {
  background: var(--bg-surface);
}
.outcome-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(300px, 100%), 1fr));
  gap: 12px;
  margin-bottom: 16px;
}
.sub-box {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px;
  background: var(--bg-hover);
}
.sub-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 8px;
}
.sub-row {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 0;
  border-top: 1px solid var(--border-subtle);
  font-size: 12px;
}
.sub-text {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.timeline-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin: 12px 0 10px;
}
.timeline-head h3 {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
}
.steps-wrap {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.step-card {
  display: flex;
  justify-content: space-between;
  gap: 14px;
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px;
  background: #fff;
}
.step-main {
  flex: 1;
  min-width: 0;
}
.step-top {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.step-badge {
  font-weight: 700;
  color: var(--primary);
  font-size: 13px;
}
.step-target {
  background: var(--bg-subtle);
  padding: 2px 6px;
  border-radius: 4px;
  font-size: 12px;
}
.step-url {
  margin-top: 6px;
  font-size: 12px;
  color: var(--text-muted);
  word-break: break-all;
}
.review { margin-top: 8px; font-size: 13px; line-height: 1.8; overflow-wrap: anywhere; }
.review b { margin-right: 10px; }
.step-note {
  margin: 6px 0 0;
  font-size: 13px;
  color: var(--text);
}
.err-box {
  margin-top: 8px;
  padding: 8px 10px;
  border-radius: 6px;
  background: var(--danger-soft);
  color: var(--danger);
  font-size: 12px;
}
.biz-err-box {
  background: var(--warning-soft);
  border: 1px solid var(--warning-border);
  color: var(--warning);
}
.err-line {
  display: flex;
  align-items: center;
  gap: 4px;
}
.step-thumb {
  width: 170px;
  flex-shrink: 0;
  padding: 0;
  border: 1px solid var(--border);
  border-radius: 6px;
  overflow: hidden;
  cursor: pointer;
  position: relative;
  background: var(--bg-subtle);
  transition: border-color var(--transition-fast), box-shadow var(--transition-fast);
}
.step-thumb:hover {
  border-color: var(--primary);
  box-shadow: var(--shadow-sm);
}
.step-thumb img {
  width: 100%;
  height: 105px;
  object-fit: cover;
  display: block;
}
.thumb-hint {
  position: absolute;
  right: 6px;
  bottom: 6px;
  background: rgba(16, 24, 40, 0.75);
  color: #fff;
  font-size: 12px;
  padding: 2px 6px;
  border-radius: 4px;
  display: inline-flex;
  align-items: center;
  gap: 3px;
}
.suggest-box {
  background: var(--primary-soft);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px;
}
.suggest-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 13px;
  font-weight: 500;
  margin-bottom: 8px;
}
.suggest-list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.suggest-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  border: 1px solid var(--primary-border);
  background: #fff;
  border-radius: 6px;
  padding: 6px 10px;
  font-size: 12px;
  cursor: pointer;
  color: var(--text-strong);
}
.suggest-chip:hover {
  border-color: var(--primary);
  color: var(--primary);
}
.chip-src {
  background: var(--primary-soft);
  color: var(--primary);
  padding: 1px 6px;
  border-radius: 4px;
  font-weight: 500;
}
@media (max-width: 959px) {
  .list-panel { position: static; max-height: 220px; border-right: 0; border-bottom: 1px solid var(--border-subtle); }
  .explore-grid {
    grid-template-columns: minmax(0, 1fr);
  }
  .kpi-strip {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>

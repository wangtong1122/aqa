<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  Bell, Check, CircleCheck, CircleClose, Clock, Document, FolderOpened, Refresh, Remove, Warning,
} from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { ApiError, request } from '@/api/client'
import { useAppStore } from '@/stores/app'
import { formatTime } from '@/utils/labels'
import { describeNotice } from '@/utils/notification'

type Notice = { id: string; project_id: string; seen: boolean; message: string; created_at: string }
type Inbox = { unread: number; total: number; items: Notice[] }

const store = useAppStore()
const opened = ref(false)
const project = ref('')
const page = ref(1)
const pageSize = 20
const total = ref(0)
const unread = ref(0)
const notices = ref<Notice[]>([])
const unreadIds = computed(() => notices.value.filter(n => !n.seen).map(n => n.id))
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const list = ref<HTMLElement>()
const icons: Record<string, typeof Bell> = {
  completed: CircleCheck, failed: CircleClose, cancelled: Remove, queued: Clock,
  running: Clock, report: Document, assignment: Warning, returned: Warning, message: Bell,
}
const rows = computed(() => {
  const now = new Date()
  const today = formatTime(now.toISOString()).slice(0, 10)
  now.setDate(now.getDate() - 1)
  const yesterday = formatTime(now.toISOString()).slice(0, 10)
  const projects = new Map(store.projects.map(p => [p.id, p.name]))
  return notices.value.map(item => {
    const timestamp = formatTime(item.created_at)
    const date = timestamp.slice(0, 10)
    return {
      ...item,
      ...describeNotice(item.message),
      project: projects.get(item.project_id) || item.project_id,
      date: date === today ? '今天' : date === yesterday ? '昨天' : date,
      time: timestamp.slice(11),
      timestamp,
    }
  })
})
let revision = 0

async function inboxRequest<T>(path: string, options: Parameters<typeof request>[1]) {
  const signal = AbortSignal.timeout(10000)
  try {
    const data = await request<T>(path, { ...options, signal })
    if (!data || typeof data !== 'object') throw new Error('消息接口返回异常，请确认后端已更新并重启。')
    return data
  } catch (e) {
    if (signal.aborted) throw new Error('消息请求超时，请重试。')
    if (e instanceof ApiError && e.status === 404) throw new Error('消息接口不可用，请确认后端已更新并重启。')
    throw e
  }
}

async function load() {
  const current = ++revision
  // 退出时清空项目也会触发监听。先废弃旧请求，避免未读数回填或 401 反复清空会话。
  if (!store.isAuthenticated) {
    opened.value = false
    loading.value = false
    unread.value = 0
    total.value = 0
    notices.value = []
    return
  }
  const full = opened.value
  loading.value = full
  error.value = ''
  try {
    // 收起时只更新跨项目未读数。展开后才按项目和页码读取消息正文。
    if (!full) {
      const count = await inboxRequest<{ unread: number }>('/inbox', { query: { limit: 0 } })
      if (current === revision && Number.isInteger(count.unread)) unread.value = count.unread
      return
    }
    const data = await inboxRequest<Inbox>('/inbox', {
      query: { project_id: project.value, limit: pageSize, offset: (page.value - 1) * pageSize },
    })
    if (current !== revision) return
    if (!Array.isArray(data.items) || !Number.isInteger(data.unread) || !Number.isInteger(data.total)
      || data.items.some(item => !item || typeof item.message !== 'string' || typeof item.id !== 'string')) {
      throw new Error('消息列表格式异常，请重试。')
    }
    unread.value = data.unread
    notices.value = data.items
    total.value = data.total
  } catch (e) {
    if (current === revision && full) error.value = (e as Error).message
  } finally {
    if (current === revision) loading.value = false
  }
}

async function markRead(ids: string[]) {
  saving.value = true
  try {
    await inboxRequest('/inbox/read', { method: 'POST', body: ids })
    // 角标覆盖所有可见项目，重新查询能同时计入操作期间到达的消息。
    await load()
  } catch (e) {
    ElMessage.error((e as Error).message)
  } finally {
    saving.value = false
  }
}

function changePage(nextPage: number) {
  page.value = nextPage
  notices.value = []
  list.value?.scrollTo(0, 0)
  void load()
}

function open() {
  opened.value = true
  project.value = ''
  total.value = 0
  changePage(1)
}

watch([() => store.isAuthenticated, () => store.lastCompletedSeq, () => store.projects], () => {
  if (project.value && !store.projects.some(p => p.id === project.value)) project.value = ''
  void load()
}, { immediate: true })

defineExpose({ open })
</script>

<template>
  <el-badge :value="unread" :hidden="!unread" :max="99" class="inbox-badge">
    <el-button text circle class="inbox-trigger" :icon="Bell" :aria-label="'我的消息，' + unread + ' 条未读'" title="我的消息" @click="open" />
  </el-badge>
  <el-drawer v-model="opened" title="我的消息" size="var(--dialog-short)" append-to-body
    header-class="personal-inbox-header" body-class="personal-inbox-body">
    <template #header>
      <div class="inbox-heading">
        <h2>我的消息</h2>
        <span v-if="unread" class="count">{{ unread }} 条未读</span>
        <el-button :icon="Refresh" text circle aria-label="刷新消息" title="刷新消息" :loading="loading" @click="load" />
      </div>
    </template>
    <div class="inbox-toolbar">
      <el-select v-if="store.projects.length > 1" v-model="project" aria-label="筛选消息项目" placeholder="全部项目"
        clearable filterable :value-on-clear="''" @change="changePage(1)">
        <template #prefix><el-icon><FolderOpened /></el-icon></template>
        <el-option v-for="p in store.projects" :key="p.id" :value="p.id" :label="p.name" />
      </el-select>
      <span v-else class="project-name">
        <el-icon><FolderOpened /></el-icon>{{ store.projects[0]?.name || '全部项目' }}
      </span>
      <el-button v-if="unreadIds.length && !error" link type="primary" :icon="Check"
        :disabled="loading" :loading="saving" @click="markRead(unreadIds)">本页全部已读</el-button>
    </div>

    <section ref="list" class="notices" aria-label="消息列表" :aria-busy="loading">
      <div v-if="error" class="inbox-state" role="alert">
        <el-icon class="state-icon"><Warning /></el-icon>
        <h3>暂时无法加载消息</h3>
        <p>{{ error }}</p>
        <el-button :icon="Refresh" @click="load">重试</el-button>
      </div>
      <div v-else-if="loading && !notices.length" class="skeleton" aria-label="正在加载消息">
        <el-skeleton animated :count="3">
          <template #template>
            <div class="skeleton-row">
              <el-skeleton-item variant="circle" />
              <div><el-skeleton-item variant="h3" /><el-skeleton-item variant="text" /></div>
            </div>
          </template>
        </el-skeleton>
      </div>
      <div v-else-if="!notices.length" class="inbox-state" role="status">
        <svg class="empty-mail" width="124" height="96" viewBox="0 0 124 96" fill="none" aria-hidden="true">
          <ellipse cx="62" cy="83" rx="41" ry="5" fill="var(--primary-soft)" />
          <g stroke-linecap="round" stroke-linejoin="round">
            <path d="M29 40 59 16q3-2 6 0l30 24v33a5 5 0 0 1-5 5H34a5 5 0 0 1-5-5Z"
              fill="var(--primary-border)" stroke="var(--primary)" stroke-width="1.7" />
            <rect x="39" y="23" width="46" height="44" rx="4" fill="var(--bg-surface)" stroke="var(--primary)" stroke-width="1.7" />
            <path d="M49 34h25m-25 8h17" stroke="var(--primary-border)" stroke-width="3" />
            <path d="M29 40 62 62 95 40v33q0 5-5 5H34q-5 0-5-5Z" fill="var(--primary-soft)" stroke="var(--primary)" stroke-width="1.7" />
            <path d="m31 76 26-20q5-4 10 0l26 20" fill="var(--primary-soft)" stroke="var(--primary)" stroke-width="1.7" />
            <path d="m91 20 5-7m2 13 9-2M19 53h-6m3-3v6" stroke="var(--primary-border)" stroke-width="2.5" />
          </g>
        </svg>
        <h3>暂无消息</h3>
        <p>任务结果、测试报告和协作通知会显示在这里。</p>
        <el-button v-if="project" link type="primary" @click="project = ''; changePage(1)">查看全部项目</el-button>
      </div>
      <template v-else>
        <template v-for="(item, index) in rows" :key="item.id">
          <h3 v-if="rows[index - 1]?.date !== item.date" class="date-heading">{{ item.date }}</h3>
          <article :class="{ unseen: !item.seen }">
            <span class="notice-icon" :class="item.kind" aria-hidden="true">
              <el-icon><component :is="icons[item.kind]" /></el-icon>
            </span>
            <div class="notice-content">
              <header>
                <h4>{{ item.title }}</h4>
                <time :datetime="item.created_at" :title="item.timestamp">{{ item.time }}</time>
              </header>
              <p v-if="item.detail">{{ item.detail }}</p>
              <footer>
                <span class="source">{{ item.project }}</span>
                <span v-if="item.taskId" class="task-id">任务 <span class="mono">{{ item.taskId }}</span></span>
                <el-button v-if="!item.seen" link type="primary" :disabled="saving || loading"
                  @click="markRead([item.id])">标记已读</el-button>
              </footer>
            </div>
          </article>
        </template>
      </template>
    </section>
    <el-pagination v-if="total > pageSize && !error" :current-page="page" :page-size="pageSize" :total="total"
      layout="prev, pager, next" :pager-count="5" @current-change="changePage" />
  </el-drawer>
</template>

<style scoped>
.inbox-badge { display: inline-flex; }
.inbox-trigger { width: 34px; height: 34px; font-size: 19px; }
:global(.el-drawer__header.personal-inbox-header) {
  margin: 0;
  padding: 18px 20px 12px 24px;
  color: var(--text);
}
:global(.el-drawer__body.personal-inbox-body) {
  padding: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.inbox-heading, .inbox-toolbar, .project-name, header, footer, .skeleton-row {
  display: flex;
  align-items: center;
  gap: 10px;
}
.inbox-heading h2 { margin: 0; font-size: 19px; line-height: 32px; color: var(--text-strong); }
.count { color: var(--primary); background: var(--primary-soft); font-size: 12px; padding: 2px 9px; border-radius: 12px; }
.inbox-heading .el-button { margin-left: auto; font-size: 17px; }
.inbox-toolbar {
  justify-content: space-between;
  padding: 4px 24px 16px;
  border-bottom: 1px solid var(--border-subtle);
}
.inbox-toolbar .el-select { width: min(200px, 52%); }
.project-name { min-width: 0; gap: 6px; color: var(--text-muted); overflow-wrap: anywhere; }
.project-name .el-icon { font-size: 16px; }
.notices { flex: 1; overflow-y: auto; overscroll-behavior: contain; min-height: 0; }
.date-heading {
  font-size: 12px;
  color: var(--text-muted);
  font-weight: 500;
  background: var(--bg-hover);
  padding: 7px 24px;
  margin: 0;
}
article { display: flex; gap: 14px; padding: 18px 24px; }
article + article { border-top: 1px solid var(--border-subtle); }
article:hover { background: var(--bg-hover); }
.notice-icon {
  display: grid;
  place-items: center;
  flex: none;
  width: 36px;
  height: 36px;
  position: relative;
  border-radius: 50%;
  background: var(--primary-soft);
  color: var(--primary);
  font-size: 19px;
}
.notice-icon.completed { background: var(--success-soft); color: var(--success); }
.notice-icon.failed { background: var(--danger-soft); color: var(--danger); }
.notice-icon.cancelled { background: var(--bg-subtle); color: var(--text-muted); }
.notice-icon.assignment, .notice-icon.returned { background: var(--warning-soft); color: var(--warning); }
.unseen .notice-icon::after {
  content: '';
  position: absolute;
  right: -1px;
  top: -1px;
  width: 10px;
  height: 10px;
  border: 2px solid var(--bg-surface);
  border-radius: 50%;
  background: var(--primary);
}
.notice-content { flex: 1; min-width: 0; overflow-wrap: anywhere; }
header { justify-content: space-between; align-items: baseline; }
h4 { margin: 0; font-size: 15px; font-weight: 500; color: var(--text); }
.unseen h4 { color: var(--text-strong); font-weight: 600; }
time, footer { color: var(--text-muted); font-size: 12px; }
time { font-variant-numeric: tabular-nums; white-space: nowrap; }
p { margin: 5px 0 0; line-height: 1.65; font-size: 14px; }
footer { flex-wrap: wrap; margin-top: 6px; gap: 4px 10px; }
.task-id { display: inline-flex; gap: 4px; align-items: center; }
.task-id::before { content: ''; height: 11px; margin-right: 6px; border-left: 1px solid var(--border-strong); }
footer .el-button { margin-left: auto; font-size: 12px; }
.el-pagination { justify-content: center; padding: 12px 0; border-top: 1px solid var(--border); }
.inbox-state { text-align: center; padding: clamp(38px, 17vh, 170px) 20px 28px; }
.inbox-state h3 { font-size: 16px; margin: 12px 0 0; color: var(--text-strong); }
.inbox-state p { color: var(--text-muted); font-size: 13px; }
.inbox-state .el-button { margin-top: 16px; }
.state-icon { color: var(--warning); font-size: 36px; }
.skeleton { padding: 0 24px; }
.skeleton-row { padding: 20px 0; gap: 14px; }
.skeleton-row > div { flex: 1; display: grid; gap: 10px; }
.skeleton-row :deep(.el-skeleton__circle) { width: 36px; height: 36px; }
.skeleton-row :deep(.el-skeleton__h3) { width: 65%; }
.skeleton-row :deep(.el-skeleton__text) { width: 40%; }
@media (max-width: 480px) {
  article, .inbox-toolbar, .date-heading { padding-inline: 16px; }
  article { gap: 10px; }
  h4 { font-size: 16px; }
  .inbox-toolbar .el-button, footer .el-button { min-height: 32px; }
}
</style>

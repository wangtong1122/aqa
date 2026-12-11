<script setup lang="ts">
import { computed, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Box, Check, CircleClose, Close, Loading, Refresh, Warning } from '@element-plus/icons-vue'
import { useAppStore } from '@/stores/app'
import { WORKFLOW_LABELS, formatTime } from '@/utils/labels'

const store = useAppStore()
const cancelling = ref(false)

const activeWorkflowLabel = computed(() => {
  const wf = store.activeTask?.workflow || ''
  return WORKFLOW_LABELS[wf] || wf || 'AI 后台任务'
})

function statusPillClass(status: string): string {
  if (status === 'completed') return 'pill-success'
  if (status === 'failed') return 'pill-danger'
  if (status === 'cancelled') return 'pill-warning'
  return 'pill-primary'
}

function statusDotClass(status: string): string {
  if (status === 'completed') return 'dot-ok'
  if (status === 'failed') return 'dot-err'
  if (status === 'cancelled') return 'dot-warn'
  return 'dot-run'
}

function statusLabel(status: string): string {
  if (status === 'completed') return '已完成'
  if (status === 'failed') return '执行失败'
  if (status === 'cancelled') return '已终止'
  return '运行中'
}

function modeLabel(mode?: string): string {
  if (mode === 'docker') return '独立 Docker 容器'
  if (mode === 'kubernetes') return '集群独立容器'
  return '本机运行'
}

function modePillClass(mode?: string): string {
  if (mode === 'docker' || mode === 'kubernetes') return 'pill-success'
  return 'pill-muted'
}

function eventBadgeClass(type: string): string {
  if (type === 'error' || type === 'failed') return 'pill-danger'
  if (type === 'done' || type === 'completed' || type === 'sandbox_started') return 'pill-success'
  if (type === 'warning' || type === 'cancelled') return 'pill-warning'
  return 'pill-primary'
}

async function handleCancelTask() {
  const task = store.activeTask
  if (!task || task.status !== 'running') return
  const modeHint =
    task.execution_mode === 'docker' || task.execution_mode === 'kubernetes'
      ? `将立即销毁对应的独立沙箱容器（${task.container_ref || '运行中'}）及临时凭据。`
      : '将立即中断当前正在运行的后台任务。'
  try {
    await ElMessageBox.confirm(modeHint, '强制终止任务', {
      type: 'warning',
      confirmButtonText: '确认终止',
      cancelButtonText: '取消',
    })
  } catch {
    return
  }
  cancelling.value = true
  try {
    await store.cancelTask(task.id)
    ElMessage.success('已终止任务并清理执行环境')
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '终止任务失败')
  } finally {
    cancelling.value = false
  }
}
</script>

<template>
  <el-drawer
    :model-value="store.taskDrawerOpen"
    title="AI 后台任务进度"
    size="640px"
    destroy-on-close
    @update:model-value="(val: boolean) => !val && store.closeTaskDrawer()"
  >
    <div class="task-drawer-body">
      <!-- 顶部控制栏 -->
      <div class="drawer-toolbar">
        <div class="drawer-sub">实时查看 AI 执行步骤，任务完成后自动刷新当前页面</div>
        <el-button size="small" :icon="Refresh" @click="store.refreshTasks()">刷新列表</el-button>
      </div>

      <!-- 近期任务选择器 -->
      <div v-if="store.recentTasks.length" class="recent-strip">
        <button
          v-for="item in store.recentTasks.slice(0, 8)"
          :key="item.id"
          type="button"
          class="task-chip"
          :class="{ active: item.id === store.activeTaskId }"
          @click="store.openTaskStream(item.id)"
        >
          <span class="status-dot" :class="statusDotClass(item.status)" />
          <span class="task-chip-name">{{ WORKFLOW_LABELS[item.workflow] || item.workflow }}</span>
          <span class="task-chip-time num">{{ formatTime(item.started_at).slice(5) }}</span>
        </button>
      </div>
      <el-empty v-else description="当前项目暂无后台 AI 任务记录" :image-size="64" />

      <!-- 当前选中任务详情与事件流 -->
      <template v-if="store.activeTask">
        <div class="active-card">
          <div class="active-card-head">
            <div>
              <div class="active-title">{{ activeWorkflowLabel }}</div>
              <div class="active-meta mono">
                任务 ID: {{ store.activeTask.id.slice(0, 12) }} · 触发人: {{ store.activeTask.created_by }}
                <template v-if="store.activeTask.model"> · 模型: {{ store.activeTask.model }}</template>
              </div>
              <div class="sandbox-meta-row">
                <span class="status-pill" :class="modePillClass(store.activeTask.execution_mode)">
                  <el-icon><Box /></el-icon>
                  {{ modeLabel(store.activeTask.execution_mode) }}
                </span>
                <span v-if="store.activeTask.container_ref" class="container-ref-tag mono">
                  {{ store.activeTask.container_ref }}
                </span>
              </div>
            </div>
            <div class="active-head-actions">
              <span class="status-pill" :class="statusPillClass(store.activeTask.status)">
                <el-icon v-if="store.activeTask.status === 'running'" class="is-loading"><Loading /></el-icon>
                <el-icon v-else-if="store.activeTask.status === 'completed'"><Check /></el-icon>
                <el-icon v-else-if="store.activeTask.status === 'cancelled'"><Warning /></el-icon>
                <el-icon v-else><Close /></el-icon>
                {{ statusLabel(store.activeTask.status) }}
              </span>
              <el-button
                v-if="store.activeTask.status === 'running'"
                type="danger"
                plain
                size="small"
                :icon="CircleClose"
                :loading="cancelling"
                @click="handleCancelTask"
              >
                强制终止
              </el-button>
            </div>
          </div>

          <div v-if="store.activeTask.error" class="callout-box callout-danger" style="margin-top: 10px">
            <el-icon style="margin-top: 2px; flex-shrink: 0"><Warning /></el-icon>
            <div>{{ store.activeTask.error }}</div>
          </div>

          <div
            v-if="store.activeTask.result && Object.keys(store.activeTask.result).length"
            class="result-summary"
          >
            <div class="section-caption">任务结果摘要</div>
            <pre class="json-pre">{{ JSON.stringify(store.activeTask.result, null, 2) }}</pre>
          </div>
        </div>

        <div class="timeline-card">
          <div class="timeline-head">
            <span class="section-caption">实时执行日志（{{ store.taskEvents.length }} 条）</span>
            <span v-if="store.taskStreaming" class="stream-badge">
              <span class="pulse-dot" /> 正在实时更新
            </span>
          </div>

          <div v-if="store.taskEvents.length" class="event-list">
            <div v-for="(ev, idx) in store.taskEvents" :key="idx" class="event-row">
              <div class="event-row-top">
                <span class="status-pill" :class="eventBadgeClass(ev.type)">{{ ev.type }}</span>
                <span class="event-time num">{{ formatTime(ev.ts) }}</span>
              </div>
              <div class="event-msg">{{ ev.message || (ev.status ? `状态变更：${ev.status}` : '事件更新') }}</div>
              <pre v-if="ev.data && Object.keys(ev.data).length" class="event-data">{{
                JSON.stringify(ev.data, null, 2)
              }}</pre>
            </div>
          </div>
          <div v-else class="event-empty">等待工作流推送首条事件…</div>
        </div>
      </template>
    </div>
  </el-drawer>
</template>

<style scoped>
.task-drawer-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.drawer-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.drawer-sub {
  font-size: 12px;
  color: var(--text-muted);
}

.recent-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.task-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 6px 10px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: var(--bg-surface);
  color: var(--text);
  font-size: 12px;
  cursor: pointer;
  transition: border-color 0.15s, background-color 0.15s;
}

.task-chip:hover {
  border-color: var(--primary-border);
  background: var(--bg-hover);
}

.task-chip.active {
  border-color: var(--primary);
  background: var(--primary-soft);
  color: var(--primary);
  font-weight: 500;
}

.task-chip-time {
  color: var(--text-muted);
}

.dot-ok {
  background: var(--success);
}
.dot-err {
  background: var(--danger);
}
.dot-warn {
  background: var(--warning);
}
.dot-run {
  background: var(--primary);
}

.sandbox-meta-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 8px;
}

.container-ref-tag {
  padding: 2px 8px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--bg-subtle);
  color: var(--text-strong);
  font-size: 12px;
}

.active-head-actions {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 8px;
  flex-shrink: 0;
}

.active-card,
.timeline-card {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 14px;
  background: var(--bg-surface);
}

.active-card-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.active-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-strong);
}

.active-meta {
  margin-top: 3px;
  color: var(--text-muted);
}

.section-caption {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-strong);
}

.result-summary {
  margin-top: 12px;
}

.json-pre,
.event-data {
  margin: 6px 0 0;
  padding: 10px;
  background: #f8fafc;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  font-family: 'SFMono-Regular', ui-monospace, Menlo, monospace;
  font-size: 12px;
  overflow-x: auto;
  color: var(--text-strong);
}

.timeline-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 10px;
}

.stream-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--primary);
  font-weight: 500;
}

.pulse-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--primary);
  animation: pulse 1.4s ease-in-out infinite;
}

@keyframes pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.3;
  }
}

.event-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
  max-height: 460px;
  overflow-y: auto;
}

.event-row {
  padding: 10px 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  background: #fafbfd;
}

.event-row-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 4px;
}

.event-time {
  font-size: 12px;
  color: var(--text-muted);
}

.event-msg {
  font-size: 13px;
  color: var(--text-strong);
  white-space: pre-wrap;
}

.event-empty {
  padding: 20px;
  text-align: center;
  color: var(--text-muted);
  font-size: 13px;
}
</style>

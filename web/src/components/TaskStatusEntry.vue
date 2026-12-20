<script setup lang="ts">
import { ChevronRight, CircleAlert, CircleCheck, CircleMinus, Clock3 } from '@lucide/vue'

defineProps<{
  title: string
  status: string
  label: string
  compact: string
  detail: string
  expanded: boolean
}>()
defineEmits<{ open: [] }>()
</script>

<template>
  <button
    class="task-entry num"
    type="button"
    :data-status="status"
    :aria-label="`AI 任务，${label}，查看${title}`"
    :title="[title, label, detail].filter(Boolean).join(' · ')"
    aria-haspopup="dialog"
    :aria-expanded="expanded"
    @click="$emit('open')"
  >
    <img src="@/assets/mint/assistant.webp" alt="" />
    <strong>AI 任务</strong>
    <span class="entry-state">
      <span v-if="status === 'running'" class="signal" aria-hidden="true"><i /><i /><i /><i /><i /></span>
      <Clock3 v-else-if="status === 'queued'" :size="14" aria-hidden="true" />
      <CircleCheck v-else-if="status === 'completed'" :size="14" aria-hidden="true" />
      <CircleMinus v-else-if="status === 'cancelled'" :size="14" aria-hidden="true" />
      <CircleAlert v-else-if="status === 'failed' || status === 'error'" :size="14" aria-hidden="true" />
      <span class="full-label">{{ label }}</span>
      <span class="compact-label">{{ compact }}</span>
    </span>
    <span v-if="detail" class="entry-detail">{{ detail }}</span>
    <ChevronRight class="entry-arrow" :size="14" aria-hidden="true" />
  </button>
  <span class="announcement" role="status" aria-atomic="true">{{ title }}，{{ label }}</span>
</template>

<style scoped>
.announcement { position: absolute; clip-path: inset(50%); width: 1px; height: 1px; overflow: hidden; }
.task-entry {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  max-width: 100%;
  height: var(--el-component-size);
  padding: 0 9px 0 4px;
  border: 1px solid var(--primary-border);
  border-radius: 99px;
  background: linear-gradient(105deg, var(--bg-active), var(--primary-soft));
  color: var(--primary);
  font: inherit;
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  transition: box-shadow var(--transition-fast), filter var(--transition-fast);
}
.task-entry:hover { box-shadow: var(--shadow-sm), 0 0 0 3px var(--primary-soft); }
.task-entry:active { filter: brightness(.95); }
.task-entry img { width: 29px; height: 30px; object-fit: contain; }
.task-entry strong { font-size: 13px; font-weight: 650; }
.entry-state { display: inline-flex; align-items: center; gap: 5px; }
.entry-state::before { content: ''; height: 12px; width: 1px; background: currentColor; opacity: .24; margin-right: 3px; }
.compact-label { display: none; }
.entry-arrow { opacity: .75; }
.task-entry[data-status="running"] {
  background: linear-gradient(105deg, var(--pine-950), var(--primary-hover));
  border-color: var(--primary);
  color: var(--bg-surface);
  box-shadow: var(--shadow-sm);
}
.entry-detail { color: var(--mint-100); }
.task-entry[data-status="queued"] {
  background: var(--warning-soft);
  border-color: var(--warning-border);
  color: var(--warning);
}
.task-entry:is([data-status="failed"], [data-status="error"]) {
  background: var(--danger-soft);
  border-color: var(--danger-border);
  color: var(--danger);
}
.task-entry[data-status="cancelled"] {
  background: var(--bg-subtle);
  border-color: var(--border-strong);
  color: var(--text-muted);
}
.signal { display: flex; align-items: center; gap: 2px; height: 16px; }
.signal i { width: 2px; height: 6px; border-radius: 2px; background: var(--mint-200); }
.signal i:nth-child(2n) { height: 11px; animation-delay: -.5s; }
.signal i:nth-child(3) { height: 16px; animation-delay: -.25s; }
@media (prefers-reduced-motion: no-preference) {
  .signal i { animation: wave .85s ease-in-out infinite alternate; }
}
@keyframes wave { to { transform: scaleY(.35); } }
@container task-slot (max-width: 310px) {
  .entry-detail { display: none; }
}
@container task-slot (max-width: 294px) {
  .task-entry { gap: 5px; }
  .full-label { display: none; }
  .compact-label { display: inline; }
}
</style>

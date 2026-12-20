<script setup lang="ts">
import { CircleHelp, RefreshCw } from '@lucide/vue'
import type { Component } from 'vue'

defineProps<{
  title: string
  icon: Component
  badge?: string
  hint?: string
  refreshLabel?: string
  refreshing?: boolean
}>()
defineEmits<{ refresh: [] }>()
</script>

<template>
  <section class="panel workspace" :aria-label="title">
    <header class="page-head">
      <div class="page-label">
        <span class="page-mark"><component :is="icon" :size="19" aria-hidden="true" /></span>
        <h1 class="page-title">{{ title }}</h1>
        <span v-if="badge" class="page-badge num">{{ badge }}</span>
        <el-tooltip v-if="hint" placement="bottom" :trigger="['hover', 'focus']">
          <template #content><div class="page-hint">{{ hint }}</div></template>
          <button class="page-help" type="button" :aria-label="title + '说明'">
            <CircleHelp :size="16" />
          </button>
        </el-tooltip>
      </div>
      <div v-if="$slots.tasks" class="page-tasks"><slot name="tasks" /></div>
      <el-button
        v-if="refreshLabel"
        text
        class="page-refresh"
        :icon="RefreshCw"
        :title="refreshLabel"
        :aria-label="refreshLabel"
        :loading="refreshing"
        @click="$emit('refresh')"
      />
      <slot name="tools" />
      <div v-if="$slots.actions" class="page-actions">
        <slot name="actions" />
      </div>
    </header>
    <slot />
  </section>
</template>

<style scoped>
.page-head {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 14px var(--gutter);
  border-bottom: 1px solid var(--border-subtle);
}
.page-label { display: flex; flex-shrink: 0; align-items: center; gap: 10px; min-width: 0; margin-right: auto; }
.page-head:has(.page-tasks) { flex-wrap: wrap; }
.page-head:has(.page-tasks) .page-label { margin-right: 0; }
.page-tasks {
  flex: 1 0 210px;
  container: task-slot / inline-size;
  display: flex;
  align-items: center;
}
.page-mark {
  display: grid;
  place-items: center;
  flex: none;
  width: 34px;
  height: 34px;
  border-radius: var(--radius-md);
  background: var(--primary-soft);
  color: var(--primary-hover);
}
.page-title {
  margin: 0;
  font-size: 18px;
  font-weight: 650;
  line-height: 1.4;
  color: var(--text-strong);
}
.page-badge {
  padding: 1px 8px;
  border-radius: 6px;
  background: var(--bg-subtle);
  color: var(--text-muted);
  font-size: 12px;
  white-space: nowrap;
}
.page-help {
  display: grid;
  place-items: center;
  padding: 4px;
  margin-left: -6px;
  color: var(--text-subtle);
  background: transparent;
  border: 0;
  border-radius: var(--radius-sm);
  cursor: help;
}
.page-hint { max-width: min(320px, 80vw); }
.page-help:hover { color: var(--primary); }
.page-actions { display: flex; justify-content: flex-end; align-items: center; flex-wrap: wrap; gap: 8px; }
.page-head :deep(.el-button) {
  height: var(--el-component-size);
  padding-inline: 13px;
  margin-left: 0;
  font-weight: 500;
}
.page-head :deep(.el-button.is-text) { padding-inline: 8px; color: var(--text-muted); }
.page-head .page-refresh { width: var(--el-component-size); font-size: 16px; }
@media (min-width: 1001px) and (max-width: 1250px) {
  .page-head:has(.page-tasks) .page-actions :deep(.el-button) { font-size: 13px; padding-inline: 8px; }
}
@media (min-width: 721px) and (max-width: 1000px) {
  .page-head :deep(.el-button) { font-size: 13px; padding-inline: 8px; }
}
@media (max-width: 720px) {
  .page-head { flex-wrap: wrap; padding-block: 12px; }
  .page-label { gap: 7px; }
  .page-title { font-size: 17px; }
  .page-actions { flex-basis: 100%; }
  .page-head :deep(.el-button) { font-size: 13px; padding-inline: 5px; }
  .page-actions :deep(.el-button) { flex: 1 0 auto; }
}
</style>

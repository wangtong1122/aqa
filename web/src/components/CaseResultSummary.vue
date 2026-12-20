<script setup lang="ts">
import { computed } from 'vue'
import type { CaseRunEntry } from '@/types/api'
import { formatTime, DIAGNOSIS_LABELS } from '@/utils/labels'
import { outcomes, runKinds } from '@/utils/runHistory'

const props = defineProps<{ entry: CaseRunEntry }>()
const result = computed(() => props.entry.result)
const diagnosis = computed(() => DIAGNOSIS_LABELS[result.value.diagnosis_category || ''])
const failedCheck = computed(() => result.value.expectation_results?.find(c => c.passed === false))
</script>

<template>
  <article>
    <div class="line">
      <span class="status-pill" :class="outcomes[result.outcome]?.pill || 'pill-muted'">
        {{ outcomes[result.outcome]?.label || result.outcome }}
      </span>
      <span class="num">{{ formatTime(entry.started_at) }} · 耗时 {{ Number(result.duration_s).toFixed(2) }}s</span>
      <span>{{ runKinds[entry.kind] || entry.kind }}</span>
      <span v-if="result.param_key && result.param_key !== 'default'">参数 {{ result.param_key }}</span>
      <div class="action"><slot /></div>
    </div>
    <div v-if="result.diagnosis_category || result.diagnosis_reasoning || result.healed_script_version" class="analysis">
      <div class="line">
        <strong>AI 原因分析</strong>
        <span v-if="result.diagnosis_category" class="status-pill" :class="diagnosis?.pill || 'pill-muted'">
          {{ diagnosis?.label || result.diagnosis_category }}
        </span>
        <span v-if="result.healed_script_version" class="status-pill pill-success">已修复至脚本 v{{ result.healed_script_version }}</span>
      </div>
      <p v-if="result.diagnosis_reasoning">{{ result.diagnosis_reasoning }}</p>
    </div>
    <p v-else-if="failedCheck">检查点 {{ failedCheck.expectation_id || failedCheck.id }} 未通过 · 预期 {{ failedCheck.expected }}，实际 {{ failedCheck.actual }}</p>
    <details v-if="result.error_message">
      <summary>执行日志</summary>
      <pre class="mono">{{ result.error_message }}</pre>
    </details>
  </article>
</template>

<style scoped>
article { padding: 14px 16px; border: 1px solid var(--border); border-radius: var(--radius-md); background: var(--bg-subtle); overflow-wrap: anywhere; }
.line { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; color: var(--text-muted); }
strong { color: var(--text-strong); }
.action { margin-left: auto; }
p { margin: 8px 0 0; line-height: 1.65; white-space: pre-wrap; }
.analysis, details { margin-top: 12px; font-size: 13px; }
summary { color: var(--primary); cursor: pointer; width: fit-content; }
pre { margin: 8px 0 0; padding: 12px; max-height: 260px; overflow: auto; white-space: pre-wrap; background: var(--bg-surface); border-radius: var(--radius-sm); font-size: 12px; line-height: 1.6; }
</style>

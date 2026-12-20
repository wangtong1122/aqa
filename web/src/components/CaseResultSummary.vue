<script setup lang="ts">
import { computed } from 'vue'
import MarkdownViewer from '@/components/MarkdownViewer.vue'
import type { CaseRunEntry } from '@/types/api'
import { formatTime } from '@/utils/labels'
import { diagnosisLabel, outcomes, resultStatus, runKinds } from '@/utils/runHistory'

const props = defineProps<{ entry: CaseRunEntry }>()
const result = computed(() => props.entry.result)
const conclusion = computed(() => resultStatus(result.value, props.entry.kind))
const purpose = computed(() => result.value.purpose || props.entry.kind)
const diagnosis = computed(() => diagnosisLabel(result.value))
const failedCheck = computed(() => result.value.expectation_results?.find(c => c.passed === false))
</script>

<template>
  <article>
    <div class="line">
      <span class="status-pill" :class="conclusion.pill">{{ conclusion.label }}</span>
      <span class="num">{{ formatTime(entry.started_at) }} · 耗时 {{ Number(result.duration_s).toFixed(2) }}s</span>
      <span>{{ runKinds[purpose] || purpose }}</span>
      <span v-if="result.target_code || result.defect_code" class="mono">{{ result.target_code || result.defect_code }}</span>
      <span v-if="result.param_key && result.param_key !== 'default'">参数 {{ result.param_key }}</span>
      <div class="action"><slot /></div>
    </div>
    <div v-if="conclusion.note || purpose === 'repro' || purpose === 'fix_verify' || result.outcome === 'failed'" class="reason">
      <span>用例检查{{ outcomes[result.outcome]?.label || result.outcome }}</span>
      <span v-if="conclusion.note">{{ conclusion.note }}</span>
    </div>
    <div v-if="result.outcome !== 'skipped' && (diagnosis || result.diagnosis_reasoning || result.healed_script_version)" class="analysis">
      <div class="line">
        <strong>原因分析</strong>
        <span v-if="diagnosis" class="status-pill" :class="diagnosis.pill">{{ diagnosis.label }}</span>
        <span v-if="result.healed_script_version" class="status-pill pill-success">已修复至脚本 v{{ result.healed_script_version }}</span>
      </div>
      <MarkdownViewer v-if="result.diagnosis_reasoning" ai :content="result.diagnosis_reasoning" />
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
.analysis .md-prose { margin-top: 8px; }
p { margin: 8px 0 0; line-height: 1.65; white-space: pre-wrap; }
.reason { display: flex; flex-wrap: wrap; gap: 8px 14px; color: var(--text-muted); }
.reason, .analysis, details { margin-top: 12px; font-size: 13px; }
summary { color: var(--primary); cursor: pointer; width: fit-content; }
pre { margin: 8px 0 0; padding: 12px; max-height: 260px; overflow: auto; white-space: pre-wrap; background: var(--bg-surface); border-radius: var(--radius-sm); font-size: 12px; line-height: 1.6; }
</style>

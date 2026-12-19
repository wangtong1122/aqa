<script setup lang="ts">
import { ref, watch } from 'vue'
import { useLatestRequest } from '@/utils/useLatestRequest'
import { CircleCheck, CircleClose, Refresh } from '@element-plus/icons-vue'
import RecordingPlayer from './RecordingPlayer.vue'
import { runsApi } from '@/api'
import type { TestRunDetail } from '@/types/api'
import { DIAGNOSIS_LABELS, formatTime } from '@/utils/labels'

const props = defineProps<{
  modelValue: boolean
  projectId: string
  versionId: string
  runId: string
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', v: boolean): void
}>()

const loading = ref(false)
const detail = ref<TestRunDetail | null>(null)

const error = ref('')
const beginDetail = useLatestRequest()

async function loadDetail() {
  const current = beginDetail()
  const { modelValue, projectId, versionId, runId } = props
  detail.value = null
  error.value = ''
  loading.value = Boolean(modelValue && projectId && versionId && runId)
  if (!loading.value) return
  try {
    const result = await runsApi.detail(projectId, versionId, runId)
    if (current()) detail.value = result
  } catch (err) {
    if (current()) error.value = err instanceof Error ? err.message : '加载执行详情失败'
  } finally {
    if (current()) loading.value = false
  }
}

watch(
  () => [props.modelValue, props.projectId, props.versionId, props.runId],
  loadDetail,
  { immediate: true }
)

function outcomePill(outcome: string): string {
  if (outcome === 'passed') return 'pill-success'
  if (outcome === 'failed' || outcome === 'error') return 'pill-danger'
  return 'pill-muted'
}

function outcomeLabel(outcome: string): string {
  if (outcome === 'passed') return '通过'
  if (outcome === 'failed') return '失败'
  if (outcome === 'error') return '异常'
  if (outcome === 'skipped') return '跳过'
  return outcome
}
</script>

<template>
  <el-drawer
    :model-value="modelValue"
    title="测试执行批次详情"
    size="var(--drawer-detail)"
    destroy-on-close
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div v-loading="loading" class="run-detail-body">
      <template v-if="detail">
        <div class="run-meta-card">
          <div class="run-meta-head">
            <div>
              <span class="status-pill" :class="detail.kind === 'regression' ? 'pill-primary' : 'pill-muted'">
                {{ detail.kind === 'regression' ? '版本 P0/P1 回归' : '需求可执行用例' }}
              </span>
              <span class="mono" style="margin-left: 8px; color: var(--text-muted)">批次 {{ detail.id.slice(0, 12) }}</span>
            </div>
            <el-button size="small" :icon="Refresh" @click="loadDetail">刷新</el-button>
          </div>
          <div class="run-summary-grid">
            <div class="mini-stat">
              <div class="mini-label">执行状态</div>
              <div class="mini-val">{{ detail.status === 'completed' ? '已完成' : detail.status }}</div>
            </div>
            <div class="mini-stat">
              <div class="mini-label">总用例</div>
              <div class="mini-val num">{{ detail.summary.total ?? detail.results.length }}</div>
            </div>
            <div class="mini-stat">
              <div class="mini-label">通过</div>
              <div class="mini-val num" style="color: var(--success)">{{ detail.summary.passed ?? 0 }}</div>
            </div>
            <div class="mini-stat">
              <div class="mini-label">失败</div>
              <div class="mini-val num" style="color: var(--danger)">{{ detail.summary.failed ?? 0 }}</div>
            </div>
            <div class="mini-stat">
              <div class="mini-label">触发人 / 时间</div>
              <div class="mini-val num" style="font-size: 12px">{{ detail.triggered_by }} · {{ formatTime(detail.started_at) }}</div>
            </div>
          </div>
        </div>

        <RecordingPlayer v-if="detail.scope.exec_run_id && detail.artifacts_meta?.videos?.length" :key="detail.id"
          :meta="detail.artifacts_meta" :project="detail.project_id" kind="run" :source="String(detail.scope.exec_run_id)" />

        <el-table :data="detail.results" border stripe row-key="id" default-expand-all>
          <el-table-column type="expand">
            <template #default="{ row }">
              <div class="expand-box">
                <div v-if="row.error_message" class="callout-box callout-danger">
                  <el-icon style="margin-top: 2px; flex-shrink: 0"><CircleClose /></el-icon>
                  <div class="mono" style="white-space: pre-wrap">{{ row.error_message }}</div>
                </div>

                <!-- 断言核对结果 -->
                <div v-if="row.expectation_results?.length" class="sub-block">
                  <div class="sub-title">检查点核对明细</div>
                  <el-table :data="row.expectation_results" size="small" border>
                    <el-table-column prop="expectation_id" label="检查项" width="84" />
                    <el-table-column prop="op" label="比对方式" width="110" />
                    <el-table-column prop="expected" label="预期结果" min-width="140" />
                    <el-table-column prop="actual" label="实际结果" min-width="140" />
                    <el-table-column label="结果" width="84" align="center">
                      <template #default="{ row: er }">
                        <span class="status-pill" :class="er.passed ? 'pill-success' : 'pill-danger'">
                          {{ er.passed ? '通过' : '失败' }}
                        </span>
                      </template>
                    </el-table-column>
                  </el-table>
                </div>

                <!-- 数据清理结果 -->
                <div class="sub-block">
                  <div class="sub-title">测试数据自动清理记录</div>
                  <div v-if="row.cleanup_results?.length" class="cleanup-list">
                    <div v-for="(c, idx) in row.cleanup_results" :key="idx" class="cleanup-item">
                      <el-icon :style="{ color: c.ok !== false ? 'var(--success)' : 'var(--danger)' }">
                        <CircleCheck v-if="c.ok !== false" />
                        <CircleClose v-else />
                      </el-icon>
                      <span>{{ c.label || c.name || `清理步骤 #${idx + 1}` }}</span>
                      <span v-if="c.error || c.detail" class="mono" style="color: var(--text-muted)">
                        — {{ c.error || c.detail }}
                      </span>
                    </div>
                  </div>
                  <div v-else class="muted-note">没有需要清理的测试数据</div>
                </div>

                <!-- AI 失败原因分析 -->
                <div v-if="row.diagnosis_category || row.diagnosis_reasoning" class="sub-block">
                  <div class="sub-title">AI 失败原因分析</div>
                  <div class="diag-box">
                    <span
                      v-if="row.diagnosis_category"
                      class="status-pill"
                      :class="DIAGNOSIS_LABELS[row.diagnosis_category]?.pill || 'pill-primary'"
                    >
                      {{ DIAGNOSIS_LABELS[row.diagnosis_category]?.label || row.diagnosis_category }}
                    </span>
                    <span v-if="row.healed_script_version" class="status-pill pill-success">
                      AI 已自动修复脚本至 v{{ row.healed_script_version }}
                    </span>
                    <p v-if="row.diagnosis_reasoning" class="diag-text">{{ row.diagnosis_reasoning }}</p>
                  </div>
                </div>
              </div>
            </template>
          </el-table-column>

          <el-table-column prop="test_case_code" label="用例编号" width="150">
            <template #default="{ row }">
              <span class="mono" style="font-weight: 600">{{ row.test_case_code }}</span>
            </template>
          </el-table-column>
          <el-table-column label="结果" width="90" align="center">
            <template #default="{ row }">
              <span class="status-pill" :class="outcomePill(row.outcome)">{{ outcomeLabel(row.outcome) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="耗时" width="90" align="right">
            <template #default="{ row }">
              <span class="num">{{ Number(row.duration_s || 0).toFixed(2) }}s</span>
            </template>
          </el-table-column>
          <el-table-column label="失败原因" min-width="150">
            <template #default="{ row }">
              <span
                v-if="row.diagnosis_category"
                class="status-pill"
                :class="DIAGNOSIS_LABELS[row.diagnosis_category]?.pill || 'pill-muted'"
              >
                {{ DIAGNOSIS_LABELS[row.diagnosis_category]?.label || row.diagnosis_category }}
              </span>
              <span v-else class="muted-note">-</span>
            </template>
          </el-table-column>
        </el-table>
      </template>
      <el-alert v-else-if="error" type="error" :title="error" :closable="false">
        <el-button link type="primary" @click="loadDetail">重新加载</el-button>
      </el-alert>
      <el-empty v-else-if="!loading" description="未找到执行记录" />
    </div>
  </el-drawer>
</template>

<style scoped>
.run-detail-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.run-meta-card {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 14px;
  background: var(--bg-subtle);
}

.run-meta-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 12px;
}

.run-summary-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr)) minmax(165px, 1.6fr);
  gap: 10px;
}

@media (max-width: 670px) {
  .run-summary-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .mini-stat:last-child { grid-column: 1 / -1; }
}

.mini-stat {
  background: var(--bg-surface);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
  padding: 8px 10px;
}

.mini-label {
  font-size: 12px;
  color: var(--text-muted);
}

.mini-val {
  margin-top: 2px;
  font-size: 16px;
  font-weight: 600;
  color: var(--text-strong);
}

.expand-box {
  padding: 10px 14px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  background: var(--bg-hover);
}

.sub-block {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.sub-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-strong);
}

.cleanup-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.cleanup-item {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
}

.diag-box {
  padding: 10px 12px;
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 6px;
}

.diag-text {
  margin: 0;
  font-size: 13px;
  color: var(--text);
}

.muted-note {
  font-size: 12px;
  color: var(--text-muted);
}
</style>

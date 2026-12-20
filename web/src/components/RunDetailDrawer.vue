<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useLatestRequest } from '@/utils/useLatestRequest'
import { Refresh } from '@element-plus/icons-vue'
import RecordingPlayer from './RecordingPlayer.vue'
import { runsApi } from '@/api'
import type { CaseRunEntry, TestResultDetail, TestRunDetail } from '@/types/api'
import CaseResultDialog from './CaseResultDialog.vue'
import { outcomes, resultStatus, runKindLabel, runStates } from '@/utils/runHistory'
import { formatTime } from '@/utils/labels'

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

const selected = ref<CaseRunEntry>()
const filter = ref('')
const page = ref(1)
const size = 10
const results = computed(() => detail.value?.results || [])
const filtered = computed(() => filter.value ? results.value.filter(r => r.outcome === filter.value) : results.value)
const rows = computed(() => filtered.value.slice((page.value - 1) * size, page.value * size))
const counts = computed(() => {
  const values: Record<string, number> = {}
  for (const result of results.value) values[result.outcome] = (values[result.outcome] || 0) + 1
  return values
})
watch(filter, () => { page.value = 1 })

function openResult(result: TestResultDetail) {
  if (detail.value) selected.value = { result, started_at: detail.value.started_at, kind: detail.value.kind }
}

const error = ref('')
const beginDetail = useLatestRequest()

async function loadDetail() {
  const current = beginDetail()
  const { modelValue, projectId, versionId, runId } = props
  selected.value = undefined
  page.value = 1
  filter.value = ''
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

</script>

<template>
  <el-drawer
    :model-value="modelValue"
    title="本次测试执行结果"
    size="var(--drawer-detail)"
    append-to-body
    destroy-on-close
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div v-loading="loading" class="run-detail-body">
      <template v-if="detail">
        <div class="run-meta-card">
          <div class="run-meta-head">
            <strong>{{ runKindLabel(detail) }}</strong>
            <span class="status-pill pill-muted">{{ runStates[detail.status] || detail.status }}</span>
            <span class="num">{{ formatTime(detail.started_at) }} · {{ detail.triggered_by || '—' }}</span>
            <el-button size="small" :icon="Refresh" @click="loadDetail">刷新</el-button>
          </div>
          <div class="meta">批次编号 {{ detail.id }} <span v-if="detail.build_id"> · 构建 {{ detail.build_id }}</span></div>
        </div>
        <div class="filter-group">
          <span>用例检查结果</span>
          <el-radio-group v-model="filter" aria-label="按用例检查结果筛选">
            <el-radio-button value="">全部 {{ results.length }}</el-radio-button>
            <el-radio-button v-for="(info, key) in outcomes" :key="key" :value="key">
              {{ info.label }} {{ counts[key] || 0 }}
            </el-radio-button>
          </el-radio-group>
        </div>
        <el-table :data="rows" row-key="id" :empty-text="filter ? '没有符合筛选条件的用例' : '本次暂无用例结果'">
          <el-table-column label="用例编号" min-width="146">
            <template #default="{ row }">
              <span class="mono">{{ row.test_case_code || '—' }}</span>
              <div v-if="row.param_key && row.param_key !== 'default'" class="meta">参数 {{ row.param_key }}</div>
            </template>
          </el-table-column>
          <el-table-column label="用例名称" min-width="162">
            <template #default="{ row }">{{ row.test_case_title || '—' }}</template>
          </el-table-column>
          <el-table-column label="检查结果" width="96" align="center">
            <template #default="{ row }">
              {{ outcomes[row.outcome]?.label || row.outcome }}
            </template>
          </el-table-column>
          <el-table-column label="执行结论" width="128" align="center">
            <template #default="{ row }">
              <span class="status-pill" :class="resultStatus(row, detail.kind).pill"
                :title="resultStatus(row, detail.kind).note">{{ resultStatus(row, detail.kind).label }}</span>
            </template>
          </el-table-column>
          <el-table-column label="耗时" width="90" align="right">
            <template #default="{ row }"><span class="num">{{ Number(row.duration_s || 0).toFixed(2) }}s</span></template>
          </el-table-column>
          <el-table-column label="操作" width="96" align="center">
            <template #default="{ row }">
              <el-button link type="primary" @click="openResult(row)">查看详情</el-button>
            </template>
          </el-table-column>
        </el-table>
        <el-pagination v-if="filtered.length > size" v-model:current-page="page" :page-size="size" :total="filtered.length" layout="total, prev, pager, next" />
        <details v-if="detail.scope.exec_run_id && detail.artifacts_meta?.videos?.length">
          <summary>本次测试的全部录像</summary>
          <RecordingPlayer :key="detail.id" :meta="detail.artifacts_meta" :project="detail.project_id" kind="run" :source="String(detail.scope.exec_run_id)" />
        </details>
        <CaseResultDialog v-model="selected" :project-id="projectId" />
      </template>
      <el-alert v-else-if="error" type="error" :title="error" :closable="false">
        <el-button link type="primary" @click="loadDetail">重新加载</el-button>
      </el-alert>
      <el-empty v-else-if="!loading" description="未找到执行记录" />
    </div>
  </el-drawer>
</template>

<style scoped>
.run-detail-body { display: grid; grid-template-columns: minmax(0, 1fr); gap: 16px; min-height: 100px; }
.run-meta-card { border: 1px solid var(--border); border-radius: var(--radius-md); padding: 14px; background: var(--bg-subtle); }
.run-meta-head { display: flex; align-items: center; gap: 12px; margin-bottom: 8px; }
.run-meta-head .el-button { margin-left: auto; }
.meta { font-size: 12px; color: var(--text-muted); overflow-wrap: anywhere; }
summary { color: var(--primary); cursor: pointer; }
</style>

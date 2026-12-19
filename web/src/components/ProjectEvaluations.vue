<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import BlindComparison from '@/components/BlindComparison.vue'
import { request } from '@/api/client'
import type { ProjectModelUsage, ProjectSummary } from '@/types/api'
import { formatTime, WORKFLOW_LABELS } from '@/utils/labels'

type Run = ProjectModelUsage['runs'][number]
type Evaluation = {
  writable: boolean
  sample: Record<string, string[]>
  rows: {
    time: string
    run: Run
    metrics: { mutant_detection_rate: number; clean_false_positives: number; precision: number | null }
  }[]
}

const props = defineProps<{ project: ProjectSummary }>()
const base = `/projects/${props.project.id}`
const runs = ref<Run[]>([])
const evaluations = ref<Evaluation>()
const selected = ref('')
const findings = ref('')
const error = ref('')
const loading = ref(false)
const saving = ref(false)

async function load() {
  if (loading.value) return
  loading.value = true
  error.value = ''
  try {
    evaluations.value = await request<Evaluation>(base + '/evaluations')
    // 只有可提交评分的成员需要选择模型运行记录，只读成员可直接查看已有评分。
    if (evaluations.value.writable) {
      runs.value = (await request<ProjectModelUsage>(base + '/agent-usage')).runs
      if (!runs.value.some(run => run.id === selected.value)) selected.value = ''
    }
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    loading.value = false
  }
}

async function score() {
  saving.value = true
  try {
    await request(base + '/evaluations/' + selected.value, { method: 'POST', body: JSON.parse(findings.value) })
    findings.value = ''
    ElMessage.success('评分已保存')
    await load()
  } catch (e) {
    ElMessage.error(e instanceof SyntaxError ? '请检查评测结果的 JSON 格式' : (e as Error).message)
  } finally {
    saving.value = false
  }
}

onMounted(load)
</script>

<template>
  <section>
    <h2 class="panel-title">{{ project.name }} · 效果评测</h2>
    <BlindComparison :project-id="project.id" :writable="!!evaluations?.writable" />
    <el-divider />
    <header>
      <h3 class="panel-title">手工评测</h3>
      <el-button link type="primary" :loading="loading" @click="load">刷新</el-button>
    </header>
    <el-alert v-if="error" type="error" :title="error" :closable="false" />
    <template v-if="evaluations?.writable">
      <p class="page-desc">选择会话并提交固定样本的测试结果。评分会关联当时使用的模型、提示词和技能版本。</p>
      <details>
        <summary>查看必测样本与输入格式</summary>
        <p v-for="(vs, flow) in evaluations.sample" :key="flow">{{ flow }} · {{ vs.join('、') }}</p>
        <code>{"evaluated":[["流程","样本"]],"findings":[{"flow":"流程","variant":"样本","assertion_id":"断言","symptom_class":"现象","repro_hits":2}]}</code>
      </details>
      <div class="controls">
        <el-select v-model="selected" aria-label="被评测的智能体会话" placeholder="选择被评测的智能体会话">
          <el-option v-for="run in runs" :key="run.id" :value="run.id"
            :label="[WORKFLOW_LABELS[run.workflow] || run.workflow, run.model, run.task_id, run.id.slice(0, 6)].join(' · ')" />
        </el-select>
        <el-input v-model="findings" type="textarea" aria-label="评测结果 JSON" placeholder="粘贴评测结果 JSON" :rows="3" />
        <el-button type="primary" :disabled="!selected || !findings.trim() || loading" :loading="saving" @click="score">校验并评分</el-button>
      </div>
    </template>
    <el-table :data="evaluations?.rows" empty-text="暂无手工评测结果">
      <el-table-column label="评测时间" width="170"><template #default="{ row }">{{ formatTime(row.time) }}</template></el-table-column>
      <el-table-column label="模型" prop="run.model" min-width="130" />
      <el-table-column label="检出率 %" prop="metrics.mutant_detection_rate" min-width="100" />
      <el-table-column label="误报数" prop="metrics.clean_false_positives" />
      <el-table-column label="精确率 %" min-width="100"><template #default="{ row }">{{ row.metrics.precision ?? '未评估' }}</template></el-table-column>
      <el-table-column label="Token" prop="run.tokens" />
    </el-table>
  </section>
</template>

<style scoped>
header { display: flex; align-items: center; justify-content: space-between; }
.blind, .el-table { margin-top: 16px; }
.controls { display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px; margin-bottom: 20px; }
.controls button { justify-self: start; }
details { margin: 12px 0; overflow-wrap: anywhere; }
summary { cursor: pointer; color: var(--primary); }
</style>

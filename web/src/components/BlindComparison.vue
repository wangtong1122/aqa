<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { request } from '@/api/client'
import { formatTime } from '@/utils/labels'

interface Arm {
  tag: string
  model: string
  prompt_hash: string
  skills: Record<string, string>
  error?: string
  duration_ms: number
  tokens: number
  cost_usd?: number
  detected: number
  defects: number
  false_positives: number
  healthy: number
  errors: { id: string; rule: string; observation: string; defect: boolean }[]
}
interface Run {
  id: string
  status: string
  error: string
  started_at: string
  result: { arms?: Arm[]; suite?: string; workflow?: string }
}

const props = defineProps<{ projectId: string; writable: boolean }>()
const path = `/projects/${props.projectId}/benchmarks`
const models = ref<string[]>([])
const workflow = ref('case_review')
const arms = ref([
  { model: '', prompt: '', project_skills: false },
  { model: '', prompt: '核对金额、持久化和异步通知，区分业务预期与实际观测。', project_skills: true },
])
const runs = ref<Run[]>([])
const statuses: Record<string, string> = { queued: '排队中', running: '评测中', failed: '未完成', completed: '已完成', cancelled: '已取消' }
const busy = ref(false)
const message = ref('')
let timer: number | undefined
let disposed = false
let revision = 0

async function load() {
  const current = ++revision
  window.clearTimeout(timer)
  try {
    const data = await request<{ models: string[]; runs: Run[] }>(path)
    // 提交新评测会重新加载列表，旧轮询即使稍后返回也不能覆盖新结果或再启动一个定时器。
    if (disposed || current !== revision) return
    message.value = ''
    models.value = data.models
    runs.value = data.runs
    arms.value.forEach(arm => { if (!arm.model) arm.model = data.models[0] || '' })
    if (data.runs.some(run => ['running', 'queued'].includes(run.status))) timer = window.setTimeout(load, 4000)
  } catch (error) {
    message.value = (error as Error).message
  }
}

async function start() {
  busy.value = true
  try {
    await request(path, { method: 'POST', body: { workflow: workflow.value, arms: arms.value } })
    ElMessage.success('已提交两组评测')
    await load()
  } catch (error) {
    ElMessage.error((error as Error).message)
  } finally {
    busy.value = false
  }
}

onMounted(load)
onBeforeUnmount(() => {
  disposed = true
  window.clearTimeout(timer)
})
</script>

<template>
  <section class="blind">
    <header>
      <strong>自动盲测</strong>
      <el-button link type="primary" @click="load">刷新</el-button>
    </header>
    <p>两组 AI 会判断同一批工单、结算和副号绑定记录，其中 10 条有缺陷、10 条正常。每组调用一次模型，计入项目用量。</p>
    <el-alert v-if="message" type="warning" :title="message" :closable="false" />
    <template v-if="writable">
      <el-radio-group v-model="workflow" size="small" aria-label="项目技能来源">
        <el-radio-button value="case_review">用例评审技能</el-radio-button>
        <el-radio-button value="case_design">用例设计技能</el-radio-button>
        <el-radio-button value="failure_triage">失败诊断技能</el-radio-button>
      </el-radio-group>
      <div class="groups">
        <div v-for="(arm, index) in arms" :key="index" class="group">
          <header><b>{{ index ? 'B · 对照组' : 'A · 基准组' }}</b><el-checkbox v-model="arm.project_skills">使用项目技能</el-checkbox></header>
          <el-select v-model="arm.model" placeholder="选择模型">
            <el-option v-for="name in models" :key="name" :label="name" :value="name" />
          </el-select>
          <el-input v-model="arm.prompt" type="textarea" :rows="2" placeholder="补充提示词，留空使用基础提示词" maxlength="2000" />
        </div>
      </div>
      <el-button type="primary" :loading="busy" :disabled="arms.some(a => !a.model)" @click="start">发起对照评测</el-button>
    </template>
    <details v-for="(run, i) in runs" :key="run.id" :open="i === 0">
      <summary>{{ formatTime(run.started_at) }} · {{ statuses[run.status] }} · {{ run.result.suite?.slice(0, 8) }}</summary>
      <p v-if="run.error">{{ run.error }}</p>
      <el-table v-if="run.result.arms" :data="run.result.arms" size="small">
        <el-table-column label="模型和提示词标识" min-width="150">
          <template #default="{ row }">{{ row.tag }} · {{ row.model }}<br><small>{{ row.prompt_hash }}</small></template>
        </el-table-column>
        <el-table-column label="检出率" min-width="110">
          <template #default="{ row }">{{ row.error ? '未计分' : Math.round(100 * row.detected / row.defects) + '% (' + row.detected + '/' + row.defects + ')' }}</template>
        </el-table-column>
        <el-table-column label="误报率" min-width="110">
          <template #default="{ row }">{{ row.error ? '未计分' : Math.round(100 * row.false_positives / row.healthy) + '% (' + row.false_positives + '/' + row.healthy + ')' }}</template>
        </el-table-column>
        <el-table-column prop="duration_ms" label="耗时 (ms)" />
        <el-table-column prop="tokens" label="Token" />
        <el-table-column label="费用 ($)"><template #default="{ row }">{{ row.cost_usd ?? '—' }}</template></el-table-column>
      </el-table>
      <div v-for="row in run.result.arms" :key="row.tag">
        <p>{{ row.tag }} · {{ Object.keys(row.skills).join('、') || '未使用项目技能' }} {{ row.error }}</p>
        <details v-if="row.errors?.length">
          <summary>查看 {{ row.errors.length }} 条判断偏差</summary>
          <p v-for="err in row.errors" :key="err.id">{{ err.defect ? '漏检' : '误报' }} · {{ err.rule }} · {{ err.observation }}</p>
        </details>
      </div>
    </details>
  </section>
</template>

<style scoped>
.blind { display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px; }
.blind > button { justify-self: start; }
header { display: flex; justify-content: space-between; align-items: center; }
.groups { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(260px, 100%), 1fr)); gap: 12px; }
.group { display: grid; gap: 10px; padding: 12px; border: 1px solid var(--el-border-color); border-radius: 8px; }
p { margin: 6px 0; color: var(--el-text-color-secondary); line-height: 1.7; }
summary { cursor: pointer; padding: 8px 0; }
</style>

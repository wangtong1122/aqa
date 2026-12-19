<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { request } from '@/api/client'
import type { ProjectModelUsage, ProjectSummary } from '@/types/api'
import { WORKFLOW_LABELS, formatNumber } from '@/utils/labels'

const props = defineProps<{ project: ProjectSummary }>()
const usage = ref<ProjectModelUsage>()
const loading = ref(false)
const error = ref('')

async function load() {
  loading.value = true
  error.value = ''
  try {
    usage.value = await request<ProjectModelUsage>(`/projects/${props.project.id}/agent-usage`)
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    loading.value = false
  }
}

onMounted(load)
defineExpose({ load })
</script>

<template>
  <section v-loading="loading">
    <h2 class="panel-title">{{ project.name }} · 项目累计用量</h2>
    <p class="page-desc">汇总所有版本的智能体会话。费用按模型服务返回的美元金额计算，未报价的会话单独统计。</p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" />
    <el-table :data="usage?.totals" empty-text="暂无模型用量">
      <el-table-column label="模型" prop="model" min-width="160" />
      <el-table-column label="会话数" prop="runs" align="right" />
      <el-table-column label="Token" min-width="100" align="right">
        <template #default="{ row }">{{ formatNumber(row.tokens) }}</template>
      </el-table-column>
      <el-table-column label="已知成本" min-width="110" align="right">
        <template #default="{ row }">{{ row.cost == null ? '—' : '$' + row.cost.toFixed(4) }}</template>
      </el-table-column>
      <el-table-column label="未报价会话" min-width="110" align="right">
        <template #default="{ row }">{{ row.runs - row.priced }}</template>
      </el-table-column>
    </el-table>
    <h3 class="panel-title">最近 100 次会话</h3>
    <p class="page-desc">展开会话查看任务 ID、提示词与技能版本。</p>
    <el-table :data="usage?.runs" max-height="360" empty-text="暂无会话">
      <el-table-column type="expand">
        <template #default="{ row }">
          {{ row.task_id }}
          <p v-for="(hash, label) in row.versions" :key="label">{{ label }} · {{ hash }}</p>
        </template>
      </el-table-column>
      <el-table-column label="环节" min-width="170">
        <template #default="{ row }">{{ WORKFLOW_LABELS[row.workflow] || row.workflow }}</template>
      </el-table-column>
      <el-table-column label="模型" prop="model" min-width="150" />
      <el-table-column label="耗时 (ms)" prop="duration_ms" min-width="105" />
      <el-table-column label="Token" prop="tokens" min-width="90" />
      <el-table-column label="状态" prop="status" min-width="110" />
    </el-table>
  </section>
</template>

<style scoped>
.el-table { margin: 12px 0 24px; }
p { overflow-wrap: anywhere; }
</style>

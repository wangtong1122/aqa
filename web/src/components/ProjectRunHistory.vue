<script setup lang="ts">
import { ref, watch } from 'vue'
import { runsApi } from '@/api'
import type { ProjectVersion, RunHistoryItem } from '@/types/api'
import { formatTime, versionLabel } from '@/utils/labels'
import { runKinds, runStates, useRunHistory } from '@/utils/runHistory'
import RunDetailDrawer from './RunDetailDrawer.vue'

const props = defineProps<{ projectId: string; versions: ProjectVersion[] }>()
const version = ref('')
const selected = ref<RunHistoryItem>()
const { items, page, pageSize, total, loading, error, load } = useRunHistory(
  (page, size) => runsApi.history(props.projectId, version.value, page, size)
)
watch(version, () => {
  if (page.value === 1) void load()
  else page.value = 1
})
function versionName(id: string) {
  const match = props.versions.find(v => v.id === id)
  if (!match) return id
  return match.is_baseline && versionLabel(match) === '全部版本' ? '基线版本' : match.name
}
defineExpose({ load, loading })
</script>

<template>
  <section v-loading="loading" class="panel panel-body">
    <div class="history-head">
      <h2 class="panel-title">测试执行记录 <small v-if="!error">共 {{ total }} 次</small></h2>
      <el-select v-model="version" aria-label="筛选执行版本" placeholder="全部版本" style="width: 220px">
        <el-option label="全部版本" value="" />
        <el-option v-for="v in versions" :key="v.id" :label="versionName(v.id)" :value="v.id" />
      </el-select>
    </div>
    <el-alert v-if="error" type="error" :title="error" :closable="false">
      <el-button link type="primary" @click="load">重新加载</el-button>
    </el-alert>
    <template v-else>
      <el-table :data="items" row-key="id" empty-text="暂无执行记录">
        <el-table-column label="开始时间" width="168">
          <template #default="{ row }"><span class="num">{{ formatTime(row.started_at) }}</span></template>
        </el-table-column>
        <el-table-column label="版本" min-width="120" show-overflow-tooltip>
          <template #default="{ row }">{{ versionName(row.version_id) }}</template>
        </el-table-column>
        <el-table-column label="测试类型" width="110">
          <template #default="{ row }">{{ runKinds[row.kind] || row.kind }}</template>
        </el-table-column>
        <el-table-column label="发起人" prop="triggered_by" min-width="100" show-overflow-tooltip />
        <el-table-column label="执行状态" width="110">
          <template #default="{ row }">
            <span class="status-pill" :class="row.status === 'failed' ? 'pill-danger' : row.status === 'running' ? 'pill-primary' : 'pill-muted'">
              {{ runStates[row.status] || row.status }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="用例结果" min-width="210">
          <template #default="{ row: { summary } }">
            <div v-if="summary.total != null || summary.passed || summary.failed || summary.error || summary.errors || summary.skipped" class="counts num">
              <span v-if="summary.total != null">共 {{ summary.total }}</span>
              <span class="pass">通过 {{ summary.passed || 0 }}</span>
              <span :class="{ fail: summary.failed }">失败 {{ summary.failed || 0 }}</span>
              <span v-if="summary.error || summary.errors" class="warn">异常 {{ summary.error || summary.errors }}</span>
              <span v-if="summary.skipped">跳过 {{ summary.skipped }}</span>
            </div>
            <span v-else>暂无结果</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="128" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="selected = row">查看用例列表</el-button>
          </template>
        </el-table-column>
      </el-table>
      <el-pagination v-if="total > pageSize" v-model:current-page="page" :total="total" :page-size="pageSize" layout="prev, pager, next" />
    </template>
    <RunDetailDrawer v-if="selected" :model-value="true" :project-id="projectId" :version-id="selected.version_id"
      :run-id="selected.id" @update:model-value="selected = undefined" />
  </section>
</template>

<style scoped>
.history-head, .counts { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
.history-head { justify-content: space-between; margin-bottom: 12px; }
.panel-title { margin: 0; }
small { font-size: 12px; font-weight: 400; color: var(--text-muted); }
.pass { color: var(--success); }
.fail { color: var(--danger); }
.warn { color: var(--warning); }
</style>

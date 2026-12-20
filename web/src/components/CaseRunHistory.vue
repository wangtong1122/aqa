<script setup lang="ts">
import { ref } from 'vue'
import { runsApi } from '@/api'
import type { CaseRunEntry } from '@/types/api'
import { useRunHistory } from '@/utils/runHistory'
import CaseResultSummary from './CaseResultSummary.vue'
import CaseResultDialog from './CaseResultDialog.vue'

const props = defineProps<{ projectId: string; versionId: string; caseId: string }>()
const selected = ref<CaseRunEntry>()
const { items, page, pageSize, total, loading, error, load } = useRunHistory(
  (page, size) => runsApi.caseHistory(props.projectId, props.versionId, props.caseId, page, size)
)
</script>

<template>
  <div v-loading="loading" class="case-history">
    <el-alert v-if="error" type="error" :title="error" :closable="false">
      <el-button link type="primary" @click="load">重新加载</el-button>
    </el-alert>
    <template v-else>
      <CaseResultSummary v-for="entry in items" :key="entry.result.id" :entry="entry">
        <el-button link type="primary" @click="selected = entry">查看执行详情</el-button>
      </CaseResultSummary>
      <el-empty v-if="!loading && !items.length" description="该用例暂无执行记录" :image-size="60" />
      <el-pagination v-if="total > pageSize" v-model:current-page="page" :total="total" :page-size="pageSize" layout="total, prev, pager, next" />
    </template>
    <CaseResultDialog v-model="selected" :project-id="projectId" />
  </div>
</template>

<style scoped>
.case-history { min-height: 100px; display: grid; gap: 12px; grid-template-columns: minmax(0, 1fr); }
</style>

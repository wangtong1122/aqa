<script setup lang="ts">
import { computed } from 'vue'
import type { CaseRunEntry } from '@/types/api'
import CaseResultSummary from './CaseResultSummary.vue'
import RecordingPlayer from './RecordingPlayer.vue'

const props = defineProps<{ projectId: string }>()
const entry = defineModel<CaseRunEntry>()
const result = computed(() => entry.value?.result)
const files = computed(() => (result.value?.artifacts || []).map(({ source, path }) => ({
  source, path, name: path.split('/').pop() || path,
  url: `/api/v1/projects/${encodeURIComponent(props.projectId)}/artifacts/run/${encodeURIComponent(source)}/${path.split('/').map(encodeURIComponent).join('/')}`,
})))
const shots = computed(() => files.value.filter(f => /\.(png|jpe?g)$/i.test(f.path)).map(f => f.url))
const logs = computed(() => files.value.filter(f => /\.(jsonl|txt|log)$/i.test(f.path)))
const recordings = computed(() => {
  const groups = new Map<string, { name: string; rel_path: string; status: string }[]>()
  for (const f of files.value) {
    if (!/\.webm$/i.test(f.path)) continue
    const videos = groups.get(f.source) || []
    videos.push({ name: f.name, rel_path: f.path, status: 'available' })
    groups.set(f.source, videos)
  }
  return groups
})
</script>

<template>
  <el-dialog :model-value="!!entry" append-to-body destroy-on-close title="用例执行详情" width="var(--dialog-wide)"
    @update:model-value="entry = undefined">
    <div v-if="entry && result" class="case-result">
      <h3><span class="mono">{{ result.test_case_code }}</span> {{ result.test_case_title }}</h3>
      <CaseResultSummary :entry="entry" />
      <section>
        <h4>检查点核对明细</h4>
        <el-table :data="result.expectation_results" border empty-text="本次没有检查点记录">
          <el-table-column label="检查点" min-width="125">
            <template #default="{ row }">{{ row.expectation_id || row.id || '—' }} <div v-if="row.note" class="note">{{ row.note }}</div></template>
          </el-table-column>
          <el-table-column prop="op" label="比对方式" width="94" />
          <el-table-column prop="expected" label="预期结果" min-width="140" />
          <el-table-column prop="actual" label="实际结果" min-width="140" />
          <el-table-column label="结果" width="90" align="center">
            <template #default="{ row }">
              <span class="status-pill" :class="row.passed === true ? 'pill-success' : 'pill-danger'">{{ row.passed === true ? '通过' : '未通过' }}</span>
            </template>
          </el-table-column>
        </el-table>
      </section>
      <section v-if="shots.length">
        <h4>执行截图</h4>
        <el-image v-for="(url, i) in shots" :key="url" :src="url" :alt="`执行截图 ${i+1}`" fit="contain"
          :preview-src-list="shots" :initial-index="i" preview-teleported>
          <template #error>截图不可用</template>
        </el-image>
      </section>
      <RecordingPlayer v-for="[source, videos] in recordings" :key="source" :project="projectId" kind="run" :source="source" :meta="{ videos }" />
      <section v-if="logs.length">
        <h4>日志文件</h4>
        <a v-for="log in logs" :key="log.url" :href="log.url" download>{{ log.name }}</a>
      </section>
      <section>
        <h4>测试数据清理记录</h4>
        <div v-for="(item, index) in result.cleanup_results" :key="index" class="cleanup">
          <span class="status-pill" :class="item.ok === false ? 'pill-danger' : 'pill-success'">{{ item.ok === false ? '失败' : '成功' }}</span>
          {{ item.label || item.name || `清理步骤 ${index + 1}` }} {{ item.error || item.detail }}
        </div>
        <div v-if="!result.cleanup_results?.length" class="note">本次没有清理记录</div>
      </section>
    </div>
  </el-dialog>
</template>

<style scoped>
.case-result { display: grid; grid-template-columns: minmax(0, 1fr); gap: 18px; overflow-wrap: anywhere; }
h3, h4 { margin: 0; color: var(--text-strong); }
h3 { font-size: 16px; }
h4 { margin-bottom: 10px; font-size: 14px; }
.mono, a { color: var(--primary); margin-right: 10px; }
.note { color: var(--text-muted); font-size: 13px; }
.cleanup + .cleanup { margin-top: 8px; }
.el-image { width: 150px; height: 100px; margin-right: 10px; background: var(--bg-subtle); border-radius: var(--radius-sm); }
</style>

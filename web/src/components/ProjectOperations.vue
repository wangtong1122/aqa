<script setup lang="ts">
import ProjectRunHistory from './ProjectRunHistory.vue'
import { useMedia } from '@/utils/useMedia'
import { CodeXml, FileText, ListChecks, ShieldCheck, SlidersHorizontal, Sparkles } from '@lucide/vue'
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { request } from '@/api/client'
import { useAppStore } from '@/stores/app'
import { formatTime, WORKFLOW_LABELS } from '@/utils/labels'

type Task = { id: string; name: string; status: string; state: string; owner: string; timestamp: string; note: string }
type Plan = { id: string; version_id: string; cron: string; next_run: string; enabled: boolean; note: string }
type Ops = { role: string; capacity: number; global: number; task_counts?: Record<string, number>; tasks: Task[]; schedules: Plan[] }

const props = defineProps<{ projectId: string }>()
const tab = defineModel<string>('tab', { required: true })
const store = useAppStore()
const compactTable = useMedia('(max-width: 959px)')
const base = `/projects/${props.projectId}`
const ops = ref<Ops>()
const counts = computed(() => ops.value?.task_counts ?? {})
const workflows: Record<string, [typeof FileText, string]> = {
  test_execution: [ShieldCheck, 'mint'], exploration: [Sparkles, 'lavender'],
  case_design: [ListChecks, 'sky'], case_review: [ListChecks, 'lemon'],
  script_generation: [CodeXml, 'peach'], rule_extraction: [FileText, 'lavender'],
}
const capacity = ref(0)
const loading = ref(false)
const error = ref('')
const owner = computed(() => ops.value?.role === 'owner')
const versions = computed(() => store.versions.filter(v => v.project_id === props.projectId))
const available = computed(() => versions.value.filter(v => v.status === 'active' && !v.is_baseline))
const version = ref('')
const cron = ref('0 9 * * 1-5')
const states: Record<string, string> = {
  pending: '等待领取', leased: '已领取', done: '已结束', queued: '排队中',
  running: '运行中', completed: '已完成', failed: '失败', cancelled: '已取消',
}

// 定时任务只绑定可执行的子版本。列表刷新时尽量保留用户在表单中选定的版本。
watch(available, list => {
  if (!list.some(v => v.id === version.value)) {
    version.value = list.find(v => v.id === store.activeVersionId)?.id || list[0]?.id || ''
  }
}, { immediate: true })

async function load() {
  loading.value = true
  error.value = ''
  try {
    ops.value = await request<Ops>(base + '/operations')
    capacity.value = ops.value.capacity
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    loading.value = false
  }
}

async function change(path: string, method: string, query: Record<string, string | number | boolean>, title: string) {
  try {
    await ElMessageBox.confirm(title, '确认操作')
    loading.value = true
    await request(path, { method, query })
    ElMessage.success('操作已完成')
    await load()
  } catch (e) {
    if (e instanceof Error) ElMessage.error(e.message)
  } finally {
    loading.value = false
  }
}

const history = ref<InstanceType<typeof ProjectRunHistory>>()
onMounted(load)
defineExpose({
  load: () => history.value ? history.value.load() : load(),
  loading: computed(() => loading.value || history.value?.loading),
})
</script>

<template>
  <section v-loading="loading" class="operations">
    <el-alert v-if="error" type="error" :title="error" :closable="false" />
    <el-tabs v-if="ops" v-model="tab">
      <el-tab-pane label="调度队列" name="queue" lazy>
        <div class="queue-overview">
          <div class="queue-hero">
            <img src="@/assets/mint/working.webp" alt="" />
            <div v-if="ops.task_counts">
              <h2>正在执行 <b class="num">{{ counts.running || 0 }}</b> 个任务</h2>
              <div class="totals num">
                <span>排队中 {{ counts.queued || 0 }}</span>
                <span>已完成 {{ counts.completed || 0 }}</span>
                <span v-if="counts.failed" class="failed">失败 {{ counts.failed }}</span>
              </div>
            </div>
            <div v-else><h2>全部版本</h2>最近 {{ ops.tasks.length }} 条调度记录</div>
          </div>
          <div class="panel panel-body quota">
            <h2 class="panel-title"><SlidersHorizontal :size="20" />并发上限</h2>
            <div class="controls">全平台 <strong>{{ ops.global }} 个</strong></div>
            <div class="controls">本项目
              <template v-if="store.user?.role === 'admin'">
                <el-input-number v-model="capacity" aria-label="本项目并发上限" :min="1" :max="32" :precision="0" />
                <el-button :disabled="!capacity || capacity === ops.capacity"
                  @click="change('/quotas', 'PUT', { scope: 'project:' + projectId, capacity }, '将本项目的并发上限调整为 ' + capacity + ' 个任务？')">保存上限</el-button>
              </template>
              <strong v-else>{{ ops.capacity }} 个</strong>
            </div>
          </div>
        </div>
        <div class="panel panel-body">
          <h2 class="panel-title">任务列表 <small>最近 {{ ops.tasks.length }} 条</small></h2>
        <el-table :data="ops.tasks" empty-text="暂无调度记录">
          <el-table-column v-if="compactTable" type="expand" width="36">
            <template #default="{ row }">
              <div class="row-detail">{{ row.owner }} · {{ formatTime(row.timestamp) }}<br />{{ row.note }}</div>
            </template>
          </el-table-column>
          <el-table-column label="工作流" :min-width="compactTable ? 132 : 230">
            <template #default="{ row }">
              <div class="workflow">
                <span class="icon-tile" :class="'tone-' + (workflows[row.name]?.[1] || 'mint')">
                  <component :is="workflows[row.name]?.[0] || FileText" :size="18" />
                </span>
                {{ WORKFLOW_LABELS[row.name] || row.name }}
              </div>
            </template>
          </el-table-column>
          <el-table-column v-if="!compactTable" label="发起人" prop="owner" min-width="110" />
          <el-table-column label="状态" min-width="105">
            <template #default="{ row }">
              <span class="status-pill" :class="row.status === 'running' ? 'pill-success' : row.status === 'failed' ? 'pill-danger' : row.status === 'queued' ? 'pill-warning' : 'pill-muted'">
                <span class="status-dot" />{{ (row.status === 'queued' && states[row.state]) || states[row.status] || row.status }}
              </span>
            </template>
          </el-table-column>
          <el-table-column v-if="!compactTable" label="时间" width="170">
            <template #default="{ row }">{{ formatTime(row.timestamp) }}</template>
          </el-table-column>
          <el-table-column v-if="!compactTable" label="说明" prop="note" min-width="150" />
        </el-table>
        </div>
      </el-tab-pane>
      <el-tab-pane label="执行记录" name="runs" lazy>
        <ProjectRunHistory v-if="tab === 'runs'" ref="history" :project-id="projectId" :versions="versions" />
      </el-tab-pane>
      <el-tab-pane label="定时测试" name="schedules" class="panel panel-body" lazy>
        <p class="page-desc">计划按北京时间执行全自动测试。若项目已有全自动测试在运行，本次计划会跳过。</p>
        <div v-if="owner" class="controls schedule">
          <el-select v-model="version" aria-label="测试版本" placeholder="选择进行中的版本" style="width: 210px">
            <el-option v-for="v in available" :key="v.id" :value="v.id" :label="v.name" />
          </el-select>
          <el-input v-model="cron" aria-label="Cron 表达式" style="width: 200px"><template #prepend>Cron</template></el-input>
          <el-button type="primary" :disabled="!version || !cron.trim()"
            @click="change(base + '/schedules', 'POST', { version_id: version, cron }, '启用定时全自动测试？每次执行都会调用 AI 模型并占用测试环境。')">添加计划</el-button>
          <span class="page-desc">{{ available.length ? '默认在工作日 09:00 执行' : '请先创建进行中的子版本' }}</span>
        </div>
        <el-table :data="ops.schedules" empty-text="暂无定时测试计划">
          <el-table-column v-if="compactTable" type="expand" width="36">
            <template #default="{ row }"><div class="row-detail">Cron {{ row.cron }} · {{ row.enabled ? formatTime(row.next_run) : '已暂停' }}<br />{{ row.note }}</div></template>
          </el-table-column>
          <el-table-column label="版本" min-width="125">
            <template #default="{ row }">{{ versions.find(v => v.id === row.version_id)?.name || row.version_id }}</template>
          </el-table-column>
          <el-table-column v-if="!compactTable" label="Cron" prop="cron" min-width="120" />
          <el-table-column v-if="!compactTable" label="下次执行" width="170">
            <template #default="{ row }">{{ row.enabled ? formatTime(row.next_run) : '已暂停' }}</template>
          </el-table-column>
          <el-table-column v-if="!compactTable" label="最近调度" prop="note" min-width="135" />
          <el-table-column v-if="owner" label="操作" width="80">
            <template #default="{ row }">
              <el-button link type="primary" @click="change(base + '/schedules/' + row.id, 'PATCH', { enabled: !row.enabled }, row.enabled ? '暂停定时测试计划？' : '启用定时测试计划？')">{{ row.enabled ? '暂停' : '启用' }}</el-button>
            </template>
          </el-table-column>
        </el-table>
      </el-tab-pane>
    </el-tabs>
  </section>
</template>

<style scoped>
.operations { min-width: 0; min-height: 180px; }
.queue-overview { display: grid; grid-template-columns: minmax(0,1.35fr) minmax(370px,1fr); gap: var(--gutter); margin-bottom: var(--gutter); }
.queue-hero { background: var(--panel-mint); position: relative; padding: 24px 4%; display: flex; align-items: center; color: var(--text-strong); border-radius: var(--radius-lg); min-height: clamp(180px,13vw,228px); }
.queue-hero img { height: 96%; max-width: 42%; object-fit: contain; position: absolute; right: 2%; bottom: 2%; }
.queue-hero h2 { margin: 0 0 12px; font-size: clamp(19px,1.6vw,27px); }
.queue-hero b { font-size: 2.1em; line-height: 1; vertical-align: middle; }
.totals { display: flex; gap: 14px; flex-wrap: wrap; max-width: 100%; }
.totals span { font-weight: 550; }
.failed { color: var(--danger); }
.quota { display: flex; flex-direction: column; gap: 16px; justify-content: center; padding: var(--gutter); }
.quota strong { color: var(--primary); font-size: 20px; }
.quota .el-input-number { width: 130px; }
.quota .el-button { margin-left: auto; }
.controls { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; }
.workflow { display: flex; gap: 12px; align-items: center; }
.icon-tile { width: 34px; height: 30px; border-radius: var(--radius-sm); }
.panel-body > h2:has(small) { margin-bottom: 14px; }
small { font-size: 13px; font-weight: 400; color: var(--text-muted); }
@media (max-width: 959px) {
  .workflow .icon-tile { display: none; }
  .queue-overview { grid-template-columns: minmax(0,1fr); }
  .queue-hero { min-height: 150px; }
  .queue-hero > div { max-width: 58%; }
  .queue-hero h2 { font-size: 16px; text-wrap: balance; }
  .totals { gap: 8px; }
}
@media (max-width: 370px) {
  .queue-hero h2 { font-size: 14px; }
  .queue-hero b { font-size: 1.6em; }
  .queue-hero > div { max-width: 63%; }
  .queue-hero img { max-width: 36%; }
}
.schedule { margin: 16px 0; }
</style>

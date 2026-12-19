<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { request } from '@/api/client'
import { useAppStore } from '@/stores/app'
import { formatTime, WORKFLOW_LABELS } from '@/utils/labels'

type Task = { id: string; name: string; status: string; state: string; owner: string; timestamp: string; note: string }
type Plan = { id: string; version_id: string; cron: string; next_run: string; enabled: boolean; note: string }
type Ops = { role: string; capacity: number; global: number; tasks: Task[]; schedules: Plan[] }

const props = defineProps<{ projectId: string }>()
const tab = defineModel<string>('tab', { required: true })
const store = useAppStore()
const base = `/projects/${props.projectId}`
const ops = ref<Ops>()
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

onMounted(load)
defineExpose({ load, loading })
</script>

<template>
  <section v-loading="loading" class="panel panel-body">
    <el-alert v-if="error" type="error" :title="error" :closable="false" />
    <el-tabs v-if="ops" v-model="tab">
      <el-tab-pane label="调度队列" name="queue">
        <div class="controls quota">
          <span>并发上限</span>
          <span>全平台 <strong>{{ ops.global }}</strong> 个</span>
          <span>本项目 <strong>{{ ops.capacity }}</strong> 个</span>
          <div v-if="store.user?.role === 'admin'" class="controls">
            <el-input-number v-model="capacity" aria-label="本项目并发上限" :min="1" :max="32" :precision="0" size="small" />
            <el-button size="small" :disabled="!capacity || capacity === ops.capacity"
              @click="change('/quotas', 'PUT', { scope: 'project:' + projectId, capacity }, '将本项目的并发上限调整为 ' + capacity + ' 个任务？')">保存上限</el-button>
          </div>
        </div>
        <el-table :data="ops.tasks" empty-text="暂无调度记录">
          <el-table-column label="工作流" min-width="180">
            <template #default="{ row }">{{ WORKFLOW_LABELS[row.name] || row.name }}</template>
          </el-table-column>
          <el-table-column label="发起人" prop="owner" min-width="110" />
          <el-table-column label="状态" min-width="105">
            <template #default="{ row }">{{ (row.status === 'queued' && states[row.state]) || states[row.status] || row.status }}</template>
          </el-table-column>
          <el-table-column label="时间" width="170">
            <template #default="{ row }">{{ formatTime(row.timestamp) }}</template>
          </el-table-column>
          <el-table-column label="说明" prop="note" min-width="150" />
        </el-table>
      </el-tab-pane>
      <el-tab-pane label="定时测试" name="schedules">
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
          <el-table-column label="版本" min-width="140">
            <template #default="{ row }">{{ versions.find(v => v.id === row.version_id)?.name || row.version_id }}</template>
          </el-table-column>
          <el-table-column label="Cron" prop="cron" min-width="120" />
          <el-table-column label="下次执行" width="170">
            <template #default="{ row }">{{ row.enabled ? formatTime(row.next_run) : '已暂停' }}</template>
          </el-table-column>
          <el-table-column label="最近调度" prop="note" min-width="135" />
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
.panel { min-width: 0; min-height: 180px; padding-top: 8px; }
.controls { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; }
.quota { margin-bottom: 16px; padding: 12px 16px; background: var(--bg-hover); border-radius: var(--radius-md); }
.quota strong { color: var(--text-strong); }
.quota .controls { margin-left: auto; }
.schedule { margin: 16px 0; }
</style>

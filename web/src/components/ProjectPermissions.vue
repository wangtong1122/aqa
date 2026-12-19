<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { request } from '@/api/client'
import { useAppStore } from '@/stores/app'
import { formatTime } from '@/utils/labels'

type Member = { id: string; name: string; role: string; platform: string }
type Audit = { actor: string; action: string; status: number; created_at: string }

const props = defineProps<{ projectId: string }>()
const store = useAppStore()
const path = `/projects/${props.projectId}/members`
const members = ref<Member[]>([])
const audit = ref<Audit[]>([])
const loading = ref(false)
const error = ref('')
const roles: Record<string, string> = { owner: '负责人', qa: '测试', viewer: '只读', admin: '管理员' }
const owner = computed(() => store.user?.role === 'admin' || (
  store.user?.role === 'qa' && members.value.some(m => m.id === store.user?.id && m.role === 'owner')
))

async function load() {
  loading.value = true
  error.value = ''
  try {
    members.value = await request<Member[]>(path)
    if (owner.value) audit.value = await request<Audit[]>('/audit', { query: { project_id: props.projectId } })
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    loading.value = false
  }
}

async function changeRole(member: Member, role: string) {
  try {
    await ElMessageBox.confirm(`将「${member.name}」的项目权限改为「${roles[role]}」？`, '修改项目权限')
    loading.value = true
    await request(path + '/' + member.id, { method: 'PUT', query: { role } })
    ElMessage.success('项目权限已更新')
    await load()
  } catch (e) {
    if (e instanceof Error) ElMessage.error(e.message)
  } finally {
    loading.value = false
  }
}

onMounted(load)
</script>

<template>
  <section v-loading="loading">
    <header>
      <h3 class="panel-title">成员权限</h3>
      <el-button link type="primary" @click="load">刷新</el-button>
    </header>
    <el-alert v-if="error" type="error" :title="error" :closable="false" />
    <el-table :data="members" max-height="360" empty-text="暂无项目成员">
      <el-table-column label="成员" prop="name" min-width="110" />
      <el-table-column label="项目权限" min-width="145">
        <template #default="{ row }">
          <el-select v-if="owner && row.platform === 'qa' && row.id !== store.user?.id"
            :aria-label="row.name + '的项目权限'" :model-value="row.role" style="max-width: 180px"
            @change="(role: string) => changeRole(row, role)">
            <el-option v-for="role in ['owner', 'qa', 'viewer']" :key="role" :label="roles[role]" :value="role" />
          </el-select>
          <span v-else>{{ roles[row.platform === 'qa' ? row.role : row.platform] }}</span>
        </template>
      </el-table-column>
    </el-table>
    <template v-if="owner">
      <header><h3 class="panel-title">审计记录</h3><span class="page-desc">最近 200 条项目操作</span></header>
      <el-table :data="audit" max-height="440" empty-text="暂无审计记录">
        <el-table-column label="时间" width="170">
          <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="账号" prop="actor" min-width="110" />
        <el-table-column label="操作" prop="action" min-width="180" />
        <el-table-column label="响应码" prop="status" width="90" />
      </el-table>
    </template>
  </section>
</template>

<style scoped>
header { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin: 20px 0 12px; }
header:first-child { margin-top: 0; }
</style>

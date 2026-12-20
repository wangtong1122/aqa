<script setup lang="ts">
import WorkspacePanel from '@/components/WorkspacePanel.vue'
import { CalendarCheck } from '@lucide/vue'
import { ref } from 'vue'
import ProjectOperations from '@/components/ProjectOperations.vue'
import { useRouteTab } from '@/router/useRouteTab'
import { useAppStore } from '@/stores/app'

const store = useAppStore()
const operations = ref<InstanceType<typeof ProjectOperations>>()
const tab = useRouteTab('queue', ['runs', 'schedules'])
</script>

<template>
  <div class="page-wrap">
    <WorkspacePanel
      title="任务管理"
      :icon="CalendarCheck"
      :badge="store.activeProject ? '全部版本' : undefined"
      :refresh-label="store.activeProject ? (tab === 'runs' ? '刷新执行记录' : '刷新任务') : undefined"
      :refreshing="operations?.loading"
      @refresh="operations?.load()"
    >
      <ProjectOperations class="workspace-tabs" v-if="store.activeProject" :key="store.activeProject.id" ref="operations"
        v-model:tab="tab" :project-id="store.activeProject.id" />
      <el-empty v-else description="请先创建或选择项目">
        <router-link to="/projects">前往项目管理</router-link>
      </el-empty>
    </WorkspacePanel>
  </div>
</template>

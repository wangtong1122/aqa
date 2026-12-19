<script setup lang="ts">
import { ref } from 'vue'
import { Refresh } from '@element-plus/icons-vue'
import ProjectOperations from '@/components/ProjectOperations.vue'
import { useRouteTab } from '@/router/useRouteTab'
import { useAppStore } from '@/stores/app'

const store = useAppStore()
const operations = ref<InstanceType<typeof ProjectOperations>>()
const tab = useRouteTab('queue', ['schedules'])
</script>

<template>
  <div class="page-wrap">
    <div class="page-head">
      <div>
        <h1 class="page-title">任务管理</h1>
        <p v-if="store.activeProject" class="page-desc">{{ store.activeProject.name }} · 所有版本的调度队列与定时测试</p>
      </div>
      <el-button v-if="store.activeProject" :icon="Refresh" :loading="operations?.loading" @click="operations?.load()">刷新</el-button>
    </div>
    <ProjectOperations v-if="store.activeProject" :key="store.activeProject.id" ref="operations"
      v-model:tab="tab" :project-id="store.activeProject.id" />
    <el-empty v-else description="请先创建或选择项目">
      <router-link to="/projects">前往项目管理</router-link>
    </el-empty>
  </div>
</template>

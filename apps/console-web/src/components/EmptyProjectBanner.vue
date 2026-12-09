<script setup lang="ts">
/**
 * @fileoverview 未选择接入项目时的统一引导空态横幅组件
 * Empty Project Guidance Banner Component (`EmptyProjectBanner`).
 *
 * 当全局 `useProjectStore.currentProjectId` 为空时在各业务模块展示统一引导提示，
 * 并提供一键跳转「项目管理」完成系统接入的快捷操作按钮。
 */

import { useRouter } from 'vue-router';
import { FolderAdd } from '@element-plus/icons-vue';

withDefaults(
  defineProps<{
    /** 空态主标题 */
    title?: string;
    /** 引导说明文案 */
    description?: string;
    /** 是否展示前往项目管理的行动按钮 */
    showAction?: boolean;
  }>(),
  {
    title: '尚未选择接入项目',
    description: '请先在顶部下拉框选择一个项目，或在「项目管理」中创建新的被测系统接入配置。',
    showAction: true,
  }
);

const router = useRouter();
</script>

<template>
  <!-- 统一企业级空项目引导卡片 -->
  <div class="aqa-card empty-project-banner">
    <el-empty :description="title">
      <p class="empty-desc">{{ description }}</p>
      <el-button
        v-if="showAction"
        type="primary"
        :icon="FolderAdd"
        @click="router.push('/projects')"
      >
        前往项目管理接入系统
      </el-button>
    </el-empty>
  </div>
</template>

<style scoped>
/* 居中留白与辅助文字色彩规范 */
.empty-project-banner {
  padding: 36px 24px;
  text-align: center;
}

.empty-desc {
  margin: 0 0 16px;
  font-size: 13px;
  color: var(--aqa-ink-muted);
}
</style>

<script setup lang="ts">
import { useAppStore } from '@/stores/app'

defineProps<{ action: string }>()
const store = useAppStore()
</script>

<template>
  <div v-if="!store.canWriteVersion && !store.contextError" class="version-hint" role="status">
    <template v-if="!store.canEdit">当前账号只能查看数据。如需修改，请联系管理员。</template>
    <template v-else-if="!store.activeProjectId">
      请先在<router-link to="/projects">项目管理</router-link>中创建或选择项目。
    </template>
    <template v-else-if="store.isBaselineActive">
      「全部版本」汇总了各子版本的数据。要{{ action }}，请在顶部选择子版本，或点击「+」新建版本。
    </template>
    <template v-else>请在顶部选择版本，或点击「+」新建版本。</template>
  </div>
</template>

<style scoped>
.version-hint {
  padding: 9px var(--gutter);
  background: var(--bg-subtle);
  color: var(--text);
  font-size: 13px;
  line-height: 1.6;
}
</style>

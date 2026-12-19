<script setup lang="ts">
import { X } from '@lucide/vue'

defineProps<{ narrow: boolean; title: string }>()
const opened = defineModel<boolean>({ required: true })
</script>

<template>
  <el-drawer v-if="narrow" v-model="opened" :title="title" size="var(--drawer-detail)" destroy-on-close>
    <slot />
  </el-drawer>
  <aside v-else-if="opened" class="panel detail-pane" :aria-label="title">
    <el-button class="close" aria-label="关闭详情" text circle :icon="X" @click="opened = false" />
    <slot />
  </aside>
</template>

<style scoped>
.detail-pane { position: relative; padding: var(--gutter); overflow-wrap: anywhere; }
.close { position: absolute; top: 12px; right: 12px; }
</style>

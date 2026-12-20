<script setup lang="ts">
const value = defineModel<number>({ required: true })
defineProps<{ label: string }>()
</script>

<template>
  <el-select v-model="value" :aria-label="label" style="width: 114px">
    <el-option label="自动" :value="0" />
    <el-option v-for="n in 4" :key="n" :label="n === 1 ? '1 路（串行）' : n + ' 路'" :value="n" />
  </el-select>
</template>

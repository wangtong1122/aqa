<script setup lang="ts">
import { onBeforeUnmount, onMounted } from 'vue'
import zhCn from 'element-plus/es/locale/lang/zh-cn'

// 滚轮经过的行不必逐个高亮。只跟踪指针进入的行，不拦截滚动或点击。
function onRowEnter(event: PointerEvent) {
  if (event.pointerType === 'touch' || !(event.target instanceof Element)) return
  const row = event.target.closest('.el-table__row')
  if (!row || (event.relatedTarget instanceof Node && row.contains(event.relatedTarget))) return

  const timer = window.setTimeout(() => row.setAttribute('data-hover-ready', ''), 85)
  row.addEventListener('pointerleave', () => {
    window.clearTimeout(timer)
    row.removeAttribute('data-hover-ready')
  }, { once: true })
}

onMounted(() => document.addEventListener('pointerover', onRowEnter, { passive: true }))
onBeforeUnmount(() => document.removeEventListener('pointerover', onRowEnter))
</script>

<template>
  <el-config-provider :locale="zhCn">
    <router-view />
  </el-config-provider>
</template>

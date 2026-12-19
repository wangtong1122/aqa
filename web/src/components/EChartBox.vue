<script lang="ts">
import { init, use } from 'echarts/core'
import { BarChart, LineChart, RadarChart } from 'echarts/charts'
import { AriaComponent, GridComponent, LegendComponent, RadarComponent, TooltipComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'

use([
  BarChart, LineChart, RadarChart,
  AriaComponent, GridComponent, LegendComponent, RadarComponent, TooltipComponent,
  CanvasRenderer,
])
</script>

<script setup lang="ts">
import { chartColor } from '@/utils/theme'
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { EChartsOption } from 'echarts'

const props = withDefaults(
  defineProps<{
    option: EChartsOption | null
    height?: string
    emptyText?: string
    title?: string
  }>(),
  {
    height: '280px',
    emptyText: '暂无可视化数据',
    title: '数据可视化图表',
  }
)

const containerRef = ref<HTMLDivElement | null>(null)
let chart: ReturnType<typeof init> | null = null
let observer: ResizeObserver | null = null

function renderChart() {
  if (!containerRef.value) return
  if (!props.option) {
    chart?.clear()
    return
  }
  if (!chart) {
    chart = init(containerRef.value)
  }
  const baseTooltip =
    props.option.tooltip && !Array.isArray(props.option.tooltip)
      ? {
          backgroundColor: chartColor('text-strong'),
          borderColor: chartColor('text'),
          borderWidth: 1,
          textStyle: {
            color: chartColor('bg-surface'),
            fontSize: 12,
          },
          ...props.option.tooltip,
        }
      : props.option.tooltip

  const merged: EChartsOption = {
    aria: {
      enabled: true,
      decal: { show: true },
    },
    textStyle: {
      fontFamily: '-apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif',
      fontSize: 12,
      color: chartColor('text'),
    },
    ...props.option,
    ...(baseTooltip ? { tooltip: baseTooltip } : {}),
  }
  // 切换项目或筛选范围后系列数可能减少，整体替换配置，避免旧系列残留在新图表上。
  chart.setOption(merged, { notMerge: true })
}

onMounted(() => {
  renderChart()
  // 侧栏折叠也会改变图表宽度，单独监听窗口 resize 无法覆盖这种布局变化。
  if (containerRef.value && typeof ResizeObserver !== 'undefined') {
    observer = new ResizeObserver(() => {
      chart?.resize()
    })
    observer.observe(containerRef.value)
  }
})

watch(
  () => props.option,
  () => {
    renderChart()
  },
  { deep: true }
)

onBeforeUnmount(() => {
  observer?.disconnect()
  observer = null
  chart?.dispose()
  chart = null
})
</script>

<template>
  <div class="echart-wrap" :style="{ height }" role="region" :aria-label="title">
    <div v-show="Boolean(option)" ref="containerRef" class="echart-canvas" />
    <div v-if="!option" class="echart-empty" role="status">{{ emptyText }}</div>
  </div>
</template>

<style scoped>
.echart-wrap {
  position: relative;
  width: 100%;
}

.echart-canvas {
  width: 100%;
  height: 100%;
}

.echart-empty {
  width: 100%;
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--text-muted);
  font-size: 13px;
  background: var(--bg-hover);
  border: 1px dashed var(--border);
  border-radius: var(--radius-md);
}
</style>

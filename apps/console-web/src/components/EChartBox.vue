<script setup lang="ts">
/**
 * @fileoverview 通用 ECharts 响应式图表容器组件
 * Reusable Responsive ECharts Container Component (`EChartBox`).
 *
 * 封装完整的 ECharts 渲染生命周期：
 * 1. `onMounted` 时延迟初始化实例，并通过 `ResizeObserver` 监听父容器尺寸变化自适应重绘；
 * 2. 深度监听 `props.option` 变更，采用 `{ notMerge: true, lazyUpdate: true }` 避免残留旧 series；
 * 3. 转发 `chart-click` 交互事件供业务地图/自主探索状态图下钻审查；
 * 4. `onBeforeUnmount` 时主动断开 `ResizeObserver` 并调用 `instance.dispose()` 彻底释放画布内存。
 */

import { onBeforeUnmount, onMounted, ref, watch } from 'vue';
import * as echarts from 'echarts';
import type { ECElementEvent, ECharts, EChartsOption } from 'echarts';

// -----------------------------------------------------------------------------
// 1. Props & Emits (组件属性与点击事件契约)
// -----------------------------------------------------------------------------

const props = withDefaults(
  defineProps<{
    /** ECharts 完整配置项 */
    option: EChartsOption;
    /** 图表容器固定高度（默认 `320px`） */
    height?: string;
    /** 是否显示内置加载遮罩 */
    loading?: boolean;
  }>(),
  {
    height: '320px',
    loading: false,
  }
);

const emit = defineEmits<{
  /** 图表数据节点/图元点击事件 */
  (e: 'chart-click', params: ECElementEvent): void;
}>();

// -----------------------------------------------------------------------------
// 2. ECharts Instance & ResizeObserver Lifecycle (实例与尺寸监听生命周期)
// -----------------------------------------------------------------------------

const containerRef = ref<HTMLElement | null>(null);
let instance: ECharts | null = null;
let resizeObserver: ResizeObserver | null = null;

/**
 * 初始化（首次）并全量应用 ECharts 配置项。
 * Lazily initializes the ECharts instance and applies `props.option` cleanly without merging stale series.
 */
function renderChart() {
  if (!containerRef.value) return;
  if (!instance) {
    instance = echarts.init(containerRef.value);
    instance.on('click', (params: ECElementEvent) => {
      emit('chart-click', params);
    });
  }
  instance.setOption(props.option, { notMerge: true, lazyUpdate: true });
}

onMounted(() => {
  renderChart();
  // 监听侧边栏折叠、窗口缩放或抽屉切换导致的容器宽度变化
  if (containerRef.value && typeof ResizeObserver !== 'undefined') {
    resizeObserver = new ResizeObserver(() => {
      instance?.resize();
    });
    resizeObserver.observe(containerRef.value);
  }
});

// 配置项变化时重新渲染图表
watch(
  () => props.option,
  () => {
    renderChart();
  },
  { deep: true }
);

// 同步加载遮罩状态
watch(
  () => props.loading,
  (isLoading) => {
    if (!instance) return;
    if (isLoading) {
      instance.showLoading({ text: '加载图表中...', color: '#2563eb' });
    } else {
      instance.hideLoading();
    }
  }
);

// 卸载组件前释放 ResizeObserver 与 ECharts Canvas 资源
onBeforeUnmount(() => {
  resizeObserver?.disconnect();
  resizeObserver = null;
  instance?.dispose();
  instance = null;
});
</script>

<template>
  <!-- 自适应宽度的 ECharts 挂载容器 -->
  <div ref="containerRef" class="aqa-echart-box" :style="{ height }" />
</template>

<style scoped>
/* 保证最小渲染高度，避免 Flex 折叠导致 ECharts 初始化宽高为 0 */
.aqa-echart-box {
  width: 100%;
  min-height: 180px;
}
</style>

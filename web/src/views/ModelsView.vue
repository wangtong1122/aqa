<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { Check, CircleCheck, CircleClose, Refresh } from '@element-plus/icons-vue'
import type { EChartsOption } from 'echarts'
import { modelsApi } from '@/api'
import type { ModelsConfigResp } from '@/types/api'
import { ROUTE_KEY_LABELS, formatNumber } from '@/utils/labels'
import EChartBox from '@/components/EChartBox.vue'

const loading = ref(false)
const saving = ref(false)
const config = ref<ModelsConfigResp | null>(null)

const routeKeys = ['default', 'w1_design', 'w2_script', 'w3_triage', 'vision'] as const
const routesForm = reactive<Record<string, string>>({
  default: '',
  w1_design: '',
  w2_script: '',
  w3_triage: '',
  vision: '',
})

async function loadModels() {
  loading.value = true
  try {
    const res = await modelsApi.get()
    config.value = res
    for (const key of routeKeys) {
      routesForm[key] = res.routes?.[key] || ''
    }
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '加载模型路由配置失败')
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  void loadModels()
})

const modelAliases = computed(() => Object.keys(config.value?.models || {}))

const modelRows = computed(() => {
  const models = config.value?.models || {}
  return Object.entries(models).map(([alias, def]) => ({
    alias,
    provider: def.provider || '-',
    protocol: def.protocol || '-',
    upstream_model: def.upstream_model || '-',
    upstream_url: def.upstream_url || '-',
    enable_thinking: Boolean(def.enable_thinking),
  }))
})

const usageRows = computed(() => {
  const byModel = config.value?.usage?.by_model || {}
  return Object.entries(byModel)
    .map(([alias, stat]) => ({
      alias,
      requests: stat.requests,
      input_tokens: stat.input_tokens,
      output_tokens: stat.output_tokens,
      total_tokens: stat.input_tokens + stat.output_tokens,
    }))
    .sort((a, b) => b.total_tokens - a.total_tokens)
})

const usageChartOption = computed<EChartsOption | null>(() => {
  if (!usageRows.value.length) return null
  return {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    legend: { top: 0, textStyle: { fontSize: 12, color: '#344054' } },
    grid: { left: 110, right: 24, top: 38, bottom: 26 },
    xAxis: {
      type: 'value',
      axisLabel: { fontSize: 12, color: '#667085' },
      splitLine: { lineStyle: { color: '#eaecf0' } },
    },
    yAxis: {
      type: 'category',
      data: usageRows.value.map((r) => r.alias),
      axisLabel: { fontSize: 12, color: '#344054' },
    },
    series: [
      {
        name: '输入 Token',
        type: 'bar',
        stack: 'tokens',
        barMaxWidth: 22,
        itemStyle: { color: '#165dff' },
        data: usageRows.value.map((r) => r.input_tokens),
      },
      {
        name: '输出 Token',
        type: 'bar',
        stack: 'tokens',
        barMaxWidth: 22,
        itemStyle: { color: '#0b7a5c', borderRadius: [0, 4, 4, 0] },
        data: usageRows.value.map((r) => r.output_tokens),
      },
    ],
  }
})

async function saveRoutes() {
  saving.value = true
  const payloadRoutes: Record<string, string> = {}
  for (const [k, v] of Object.entries(routesForm)) {
    if (v) payloadRoutes[k] = v
  }
  try {
    await modelsApi.update({ routes: payloadRoutes })
    ElMessage.success('工作流模型路由配置已写入 config/models.yaml 并热更新')
    await loadModels()
  } catch (err) {
    ElMessage.error(err instanceof Error ? err.message : '保存模型路由失败')
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <div v-loading="loading" class="page-wrap">
    <div class="page-head">
      <div>
        <h1 class="page-title">模型路由与 Provider Proxy 状态</h1>
        <p class="page-desc">
          监控内部模型代理健康状态，配置 W1/W2/W3 及视觉模型路由映射，并按模型统计 Token 用量（只统计不设硬上限）。
        </p>
      </div>
      <div class="page-actions">
        <el-button :icon="Refresh" @click="loadModels">刷新状态</el-button>
        <el-button type="primary" :icon="Check" :loading="saving" @click="saveRoutes">保存路由配置</el-button>
      </div>
    </div>

    <template v-if="config">
      <!-- 顶部 Proxy 状态与用量概览 -->
      <section class="models-kpi-grid">
        <div class="kpi-card">
          <div class="kpi-label">Provider Proxy 健康状态</div>
          <div style="margin-top: 4px">
            <span class="status-pill" :class="config.proxy_healthy ? 'pill-success' : 'pill-danger'">
              <el-icon>
                <CircleCheck v-if="config.proxy_healthy" />
                <CircleClose v-else />
              </el-icon>
              {{ config.proxy_healthy ? '运行正常 (/health 200)' : '未连接或未启动' }}
            </span>
          </div>
          <div class="kpi-sub mono">{{ config.proxy_url }}</div>
        </div>

        <div class="kpi-card">
          <div class="kpi-label">已接入供应商</div>
          <div class="kpi-value num">{{ Object.keys(config.providers || {}).length }}</div>
          <div class="kpi-sub">
            <el-tag v-for="(val, key) in config.providers" :key="key" size="small" effect="plain" type="info">
              {{ key }} ({{ val.type }})
            </el-tag>
          </div>
        </div>

        <div class="kpi-card">
          <div class="kpi-label">累计模型请求次数</div>
          <div class="kpi-value num">{{ formatNumber(config.usage.requests) }}</div>
          <div class="kpi-sub">来自 .aqa/usage/usage.jsonl</div>
        </div>

        <div class="kpi-card">
          <div class="kpi-label">累计总 Token 消耗</div>
          <div class="kpi-value num">{{ formatNumber(config.usage.input_tokens + config.usage.output_tokens) }}</div>
          <div class="kpi-sub num">
            输入 {{ formatNumber(config.usage.input_tokens) }} / 输出 {{ formatNumber(config.usage.output_tokens) }}
          </div>
        </div>
      </section>

      <!-- 工作流模型路由配置 -->
      <section class="panel">
        <div class="panel-header">
          <h2 class="panel-title">工作流模型路由映射（routes）</h2>
          <el-button type="primary" size="small" :icon="Check" :loading="saving" @click="saveRoutes">保存路由</el-button>
        </div>
        <div class="panel-body">
          <div class="routes-grid">
            <div v-for="key in routeKeys" :key="key" class="route-card">
              <div class="route-info">
                <div class="route-title">
                  {{ ROUTE_KEY_LABELS[key]?.label || key }}
                  <span class="mono route-key">{{ key }}</span>
                </div>
                <div class="route-desc">{{ ROUTE_KEY_LABELS[key]?.desc }}</div>
              </div>
              <el-select v-model="routesForm[key]" clearable placeholder="未指定（沿用 default）" style="width: 220px">
                <el-option v-for="alias in modelAliases" :key="alias" :label="alias" :value="alias" />
              </el-select>
            </div>
          </div>
        </div>
      </section>

      <!-- 模型别名清单 -->
      <section class="panel">
        <div class="panel-header">
          <h2 class="panel-title">已配置模型别名列表（{{ modelRows.length }}）</h2>
        </div>
        <div class="panel-body" style="padding: 0">
          <el-table :data="modelRows" stripe>
            <el-table-column prop="alias" label="模型别名" width="160">
              <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.alias }}</span></template>
            </el-table-column>
            <el-table-column prop="provider" label="Provider" width="130" />
            <el-table-column prop="protocol" label="上游协议" width="130">
              <template #default="{ row }"><span class="mono">{{ row.protocol }}</span></template>
            </el-table-column>
            <el-table-column prop="upstream_model" label="上游模型名" min-width="180">
              <template #default="{ row }"><span class="mono">{{ row.upstream_model }}</span></template>
            </el-table-column>
            <el-table-column label="深度思考" width="100" align="center">
              <template #default="{ row }">
                <span class="status-pill" :class="row.enable_thinking ? 'pill-primary' : 'pill-muted'">
                  {{ row.enable_thinking ? '开启' : '关闭' }}
                </span>
              </template>
            </el-table-column>
            <el-table-column prop="upstream_url" label="上游地址" min-width="240" show-overflow-tooltip>
              <template #default="{ row }"><span class="mono" style="color: var(--text-muted)">{{ row.upstream_url }}</span></template>
            </el-table-column>
          </el-table>
        </div>
      </section>

      <!-- 按模型 Token 用量统计图与明细表 -->
      <section class="usage-grid">
        <div class="panel">
          <div class="panel-header">
            <h2 class="panel-title">各模型 Token 消耗分布</h2>
          </div>
          <div class="panel-body">
            <EChartBox :option="usageChartOption" height="260px" empty-text="尚无模型调用记录，触发 AI 工作流后自动统计" />
          </div>
        </div>

        <div class="panel">
          <div class="panel-header">
            <h2 class="panel-title">各模型用量明细表</h2>
          </div>
          <div class="panel-body" style="padding: 0">
            <el-table :data="usageRows" stripe>
              <el-table-column prop="alias" label="模型别名" min-width="140">
                <template #default="{ row }"><span class="mono" style="font-weight: 600">{{ row.alias }}</span></template>
              </el-table-column>
              <el-table-column label="请求数" width="90" align="right">
                <template #default="{ row }"><span class="num">{{ formatNumber(row.requests) }}</span></template>
              </el-table-column>
              <el-table-column label="输入 Token" width="115" align="right">
                <template #default="{ row }"><span class="num">{{ formatNumber(row.input_tokens) }}</span></template>
              </el-table-column>
              <el-table-column label="输出 Token" width="115" align="right">
                <template #default="{ row }"><span class="num">{{ formatNumber(row.output_tokens) }}</span></template>
              </el-table-column>
              <el-table-column label="合计 Token" width="115" align="right">
                <template #default="{ row }"><span class="num" style="font-weight: 600">{{ formatNumber(row.total_tokens) }}</span></template>
              </el-table-column>
            </el-table>
          </div>
        </div>
      </section>
    </template>
  </div>
</template>

<style scoped>
.models-kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

@media (max-width: 1020px) {
  .models-kpi-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

.routes-grid {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.route-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: #fafbfd;
  flex-wrap: wrap;
}

.route-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-strong);
  display: flex;
  align-items: center;
  gap: 8px;
}

.route-key {
  padding: 1px 6px;
  border-radius: 4px;
  background: var(--bg-subtle);
  color: var(--text-muted);
  font-weight: 500;
}

.route-desc {
  margin-top: 2px;
  font-size: 12px;
  color: var(--text-muted);
}

.usage-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}

@media (max-width: 1040px) {
  .usage-grid {
    grid-template-columns: 1fr;
  }
}
</style>

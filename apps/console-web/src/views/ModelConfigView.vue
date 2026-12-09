<script setup lang="ts">
/**
 * @fileoverview 模型配置中心主视图 (Module 12: Model Configuration Center)
 * Dedicated OpenAI-Compatible Model Gateway & Agent Routing Center (`/model-config`).
 *
 * 作为平台第 12 大独立功能模块，提供系统级大模型配置与多智能体路由治理视图：
 * 1. 顶部路由概览 KPI（4 张指标卡）：当前运行模式、已保存模型配置数、三档生效模型摘要、Token 预算与成本监控；
 * 2. 完整 OpenAI 兼容模型配置面板 (`OpenAiModelConfigPanel`)：7 套中文一键预设、AES-256-GCM 加密密钥、
 *    三档模型映射、高级超参、一键连通探针与多配置台账热切换；
 * 3. 三档能力路由明细卡与 13 智能体默认路由映射速览表（按档位筛选，实时联动显示每个智能体当前实际调用的模型）。
 */

import { computed, onMounted, ref } from 'vue';
import { useRouter } from 'vue-router';
import {
  Connection,
  Cpu,
  DataLine,
  Lock,
  Odometer,
  Operation,
  Refresh,
  Setting,
} from '@element-plus/icons-vue';
import { api } from '@/api/client';
import OpenAiModelConfigPanel from '@/components/OpenAiModelConfigPanel.vue';
import type {
  ModelTierConfigItem,
  SystemAgentRoleInfo,
  SystemAgentsInfo,
  SystemModelsInfo,
} from '@/types/domain';
import {
  containsChinese,
  getAgentPermissionLabel,
  getAgentRoleDescription,
  getAgentRoleDisplayName,
  getModelModeLabel,
  getModelProviderLabel,
  getModelTierLabel,
  getModelTierMeta,
} from '@/utils/format';

// -----------------------------------------------------------------------------
// 1. Router, Component Ref & Reactive State (路由、子组件引用与系统概览状态)
// -----------------------------------------------------------------------------

const router = useRouter();

/** 内嵌 OpenAiModelConfigPanel 引用，用于页面顶栏「刷新状态」同步刷新列表 */
const configPanelRef = ref<{ refresh: () => Promise<void> } | null>(null);
/** 概览与智能体路由数据加载态 */
const overviewLoading = ref(false);
/** 概览接口请求错误消息 */
const overviewError = ref<string | null>(null);
/** 系统模型网关实时状态 (`GET /api/v1/system/models`) */
const systemModels = ref<SystemModelsInfo | null>(null);
/** 13 个逻辑智能体与技能清单 (`GET /api/v1/system/agents`) */
const systemAgents = ref<SystemAgentsInfo | null>(null);
/** 13 智能体映射速览表的档位筛选值 */
const agentTierFilter = ref<'ALL' | 'REASONING' | 'ECONOMICAL' | 'VISION'>('ALL');

// -----------------------------------------------------------------------------
// 2. Computed Derivations: KPIs, 3-Tier Map & 13-Agent Routing Matrix
//    (顶部 4 大 KPI、三档路由映射表与 13 智能体实时生效模型派生)
// -----------------------------------------------------------------------------

/** 规范化模型网关三档路由配置数组（按强推理 -> 经济快速 -> 视觉多模态排序） */
const normalizedTiers = computed(() => {
  const raw = systemModels.value?.tiers;
  const order = ['REASONING', 'ECONOMICAL', 'VISION'];
  const buildEntry = (
    tierKey: string,
    item: Partial<ModelTierConfigItem> & Record<string, unknown>
  ) => {
    const upper = String(tierKey || 'ECONOMICAL').toUpperCase();
    const meta = getModelTierMeta(upper);
    const rawPurpose =
      typeof item.purpose === 'string' && item.purpose.trim()
        ? item.purpose
        : typeof item.description === 'string'
          ? item.description
          : '';
    const usageObj =
      item.usage && typeof item.usage === 'object'
        ? (item.usage as Record<string, unknown>)
        : {};
    return {
      tier: upper,
      displayLabel: getModelTierLabel(upper, typeof item.label === 'string' ? item.label : undefined),
      shortLabel: meta.shortLabel,
      pillClass: meta.pillClass,
      model: String(item.model ?? item.defaultModel ?? item.id ?? '-'),
      displayProvider: getModelProviderLabel(
        String(
          item.provider ??
            systemModels.value?.activeProvider ??
            systemModels.value?.defaultProvider ??
            'local-heuristic'
        )
      ),
      displayPurpose: containsChinese(rawPurpose) ? rawPurpose : meta.purpose,
      requests: Number(usageObj.requests ?? 0) || 0,
      totalTokens: Number(usageObj.totalTokens ?? 0) || 0,
    };
  };

  if (Array.isArray(raw)) {
    return raw
      .map((item) =>
        buildEntry(
          String(item.tier || 'ECONOMICAL'),
          item as Partial<ModelTierConfigItem> & Record<string, unknown>
        )
      )
      .sort((a, b) => {
        const ia = order.indexOf(a.tier);
        const ib = order.indexOf(b.tier);
        return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
      });
  }
  if (raw && typeof raw === 'object') {
    const record = raw as Record<string, unknown>;
    const keys = [...new Set([...order, ...Object.keys(record)])].filter(
      (k) => record[k] !== undefined
    );
    return keys.map((tierKey) => {
      const val = record[tierKey];
      if (typeof val === 'string') return buildEntry(tierKey, { model: val });
      const obj = (val && typeof val === 'object' ? val : {}) as Partial<ModelTierConfigItem> &
        Record<string, unknown>;
      return buildEntry(tierKey, obj);
    });
  }
  return [];
});

/** 档位键名到当前生效模型名称的快速查询表（用于 13 智能体速览表实时联动） */
const tierToActiveModel = computed<Record<string, string>>(() => {
  const map: Record<string, string> = {};
  for (const t of normalizedTiers.value) {
    map[t.tier] = t.model;
  }
  return map;
});

/** 顶部运行态概览指标汇总 */
const gatewayOverview = computed(() => {
  const info = systemModels.value;
  const rawMode =
    info?.activeMode || info?.mode || info?.activeRuntime?.providerKind || 'local-heuristic';
  const isRemote =
    rawMode.toLowerCase() === 'remote' ||
    (info?.activeRuntime?.providerKind !== undefined &&
      info.activeRuntime.providerKind.toLowerCase() !== 'local-heuristic');
  return {
    isRemote,
    modeLabel: getModelModeLabel(rawMode, info?.activeModeLabel),
    configName:
      info?.activeConfigName ||
      info?.activeRuntime?.configName ||
      (isRemote
        ? getModelProviderLabel(info?.activeRuntime?.providerKind || info?.activeProvider)
        : '零费用离线确定性引擎'),
    baseUrl: info?.activeBaseUrl || info?.activeRuntime?.baseUrl || '',
    fallbackToLocal: info?.activeRuntime?.fallbackToLocal ?? info?.fallbackToLocal ?? true,
    savedConfigsCount: Number(info?.savedConfigsCount ?? 0) || 0,
  };
});

/** 归一化 Token 预算与成本统计 */
const budgetOverview = computed(() => {
  const b = (systemModels.value?.budget ?? {}) as Record<string, unknown>;
  const summaryObj = (b.summary && typeof b.summary === 'object' ? b.summary : b) as Record<
    string,
    unknown
  >;
  const limitsObj = (b.limits && typeof b.limits === 'object' ? b.limits : b) as Record<
    string,
    unknown
  >;
  const usedTokens =
    Number(summaryObj.totalTokens ?? summaryObj.usedTokens ?? b.totalTokens ?? b.usedTokens ?? 0) ||
    0;
  const maxTotalTokens = Number(limitsObj.maxTotalTokens ?? b.maxTotalTokens ?? 200000) || 200000;
  const percent =
    maxTotalTokens > 0 ? Math.min(100, Math.round((usedTokens / maxTotalTokens) * 1000) / 10) : 0;
  const totalRequests = Number(summaryObj.totalRequests ?? b.totalRequests ?? 0) || 0;
  const estimatedCostUsd = Number(summaryObj.estimatedCostUsd ?? b.estimatedCostUsd ?? 0) || 0;

  return {
    usedTokens,
    maxTotalTokens,
    remainingTokens: Math.max(0, maxTotalTokens - usedTokens),
    percent,
    totalRequests,
    estimatedCostUsd,
  };
});

/** 全中文化 13 智能体默认路由映射清单（含实时解析出的生效模型名） */
const agentRoutingRows = computed(() => {
  const list = systemAgents.value?.agents ?? [];
  return list.map((ag: SystemAgentRoleInfo) => {
    const tierCode = String(ag.tier || ag.defaultTier || 'ECONOMICAL').toUpperCase();
    const rawPerms = ag.permissions?.length ? ag.permissions : ag.allowedPermissions ?? [];
    const permissionLabels =
      Array.isArray(ag.permissionLabels) &&
      ag.permissionLabels.length > 0 &&
      ag.permissionLabels.every((p) => containsChinese(p))
        ? ag.permissionLabels
        : rawPerms.map((perm) => getAgentPermissionLabel(perm));
    return {
      id: ag.id || ag.role,
      role: ag.role || ag.id,
      cnName: getAgentRoleDisplayName(ag.role || ag.id, ag.displayName),
      cnDescription: getAgentRoleDescription(ag.role || ag.id, ag.description),
      tierCode,
      cnTierLabel: getModelTierLabel(tierCode, ag.tierLabel),
      tierPillClass: getModelTierMeta(tierCode).pillClass,
      resolvedModel: tierToActiveModel.value[tierCode] || '-',
      readOnly: Boolean(ag.readOnly),
      independentExecution: Boolean(ag.independentExecution),
      permissionLabels,
    };
  });
});

/** 按当前所选档位过滤后的智能体路由行 */
const filteredAgentRoutingRows = computed(() => {
  if (agentTierFilter.value === 'ALL') return agentRoutingRows.value;
  return agentRoutingRows.value.filter((row) => row.tierCode === agentTierFilter.value);
});

/** 各档位分配智能体数量统计（用于筛选标签计数展示） */
const tierAgentCounts = computed(() => {
  const counts = { ALL: agentRoutingRows.value.length, REASONING: 0, ECONOMICAL: 0, VISION: 0 };
  for (const row of agentRoutingRows.value) {
    if (row.tierCode === 'REASONING') counts.REASONING += 1;
    else if (row.tierCode === 'VISION') counts.VISION += 1;
    else counts.ECONOMICAL += 1;
  }
  return counts;
});

// -----------------------------------------------------------------------------
// 3. Data Loaders & Toolbar Actions (异步拉取与全局联动刷新)
// -----------------------------------------------------------------------------

/**
 * 并行拉取模型网关实时路由概览与 13 智能体协作矩阵。
 * Concurrently fetches Model Gateway status and 13-agent role routing metadata.
 */
async function loadOverview() {
  overviewLoading.value = true;
  overviewError.value = null;
  try {
    const [modelsRes, agentsRes] = await Promise.all([
      api.getSystemModels(),
      api.getSystemAgents(),
    ]);
    systemModels.value = modelsRes;
    systemAgents.value = agentsRes;
  } catch (err: unknown) {
    overviewError.value =
      err instanceof Error ? err.message : '加载模型网关与智能体路由概览失败';
  } finally {
    overviewLoading.value = false;
  }
}

/**
 * 顶栏全局刷新：同步刷新顶部 KPI、13 智能体路由映射及配置面板列表。
 * Refreshes both top-level gateway overview and the embedded config panel.
 */
async function handleRefreshAll() {
  await Promise.all([loadOverview(), configPanelRef.value?.refresh()]);
}

onMounted(() => {
  void loadOverview();
});
</script>

<template>
  <div class="aqa-page">
    <!-- 页面标题栏与快捷操作区 -->
    <div class="aqa-page-header">
      <div>
        <h1 class="aqa-page-title">模型配置中心</h1>
        <p class="aqa-page-subtitle">
          统一配置 OpenAI 兼容大模型网关、AES-256-GCM 加密密钥、三档能力路由映射与 13 智能体实时模型分发
        </p>
      </div>
      <div class="aqa-toolbar-group">
        <el-button :icon="Odometer" @click="router.push('/cockpit')">
          返回质量驾驶舱
        </el-button>
        <el-button
          type="primary"
          plain
          :icon="Refresh"
          :loading="overviewLoading"
          @click="handleRefreshAll"
        >
          刷新网关状态
        </el-button>
      </div>
    </div>

    <el-alert
      v-if="overviewError"
      type="error"
      :title="overviewError"
      show-icon
      :closable="false"
    />

    <!-- 1. 顶部路由概览 KPI（4 张指标卡，实时响应模型配置变更） -->
    <div v-loading="overviewLoading" class="aqa-kpi-grid model-kpi-grid">
      <!-- KPI 1: 当前激活模型网关运行模式（远程大模型 vs 零费用本地启发式） -->
      <div class="aqa-kpi-card">
        <div class="aqa-kpi-label">
          <span>当前网关运行模式</span>
          <el-icon :size="15" :color="gatewayOverview.isRemote ? '#15803d' : '#0369a1'">
            <Connection v-if="gatewayOverview.isRemote" />
            <Cpu v-else />
          </el-icon>
        </div>
        <div class="kpi-mode-value">
          <span
            class="aqa-pill"
            :class="gatewayOverview.isRemote ? 'aqa-pill--success' : 'aqa-pill--info'"
          >
            {{ gatewayOverview.modeLabel }}
          </span>
        </div>
        <div class="aqa-kpi-meta kpi-ellipsis" :title="gatewayOverview.configName">
          生效配置：{{ gatewayOverview.configName }}
        </div>
      </div>

      <!-- KPI 2: 持久化外部模型配置总数与本地容错回退策略状态 -->
      <div class="aqa-kpi-card">
        <div class="aqa-kpi-label">
          <span>已保存模型配置</span>
          <el-icon :size="15" color="#2563eb"><Setting /></el-icon>
        </div>
        <div class="aqa-kpi-value tabular-nums">{{ gatewayOverview.savedConfigsCount }}</div>
        <div class="aqa-kpi-meta">
          失败自动回退本地启发式：{{ gatewayOverview.fallbackToLocal ? '已开启' : '已关闭' }}
        </div>
      </div>

      <!-- KPI 3: 三档能力模型当前生效路由速览（强推理 / 经济快速 / 视觉多模态） -->
      <div class="aqa-kpi-card">
        <div class="aqa-kpi-label">
          <span>三档生效模型路由</span>
          <el-icon :size="15" color="#6d28d9"><Operation /></el-icon>
        </div>
        <div class="aqa-kpi-value tabular-nums">{{ normalizedTiers.length || 3 }} 档位</div>
        <div class="aqa-kpi-meta kpi-ellipsis">
          强推理：{{ tierToActiveModel.REASONING || '-' }} · 经济：{{ tierToActiveModel.ECONOMICAL || '-' }}
        </div>
      </div>

      <!-- KPI 4: 实时 Token 消耗占比、预算额度与预估成本 -->
      <div class="aqa-kpi-card">
        <div class="aqa-kpi-label">
          <span>Token 预算使用率</span>
          <el-icon :size="15" color="#b45309"><DataLine /></el-icon>
        </div>
        <div class="aqa-kpi-value tabular-nums">{{ budgetOverview.percent }}%</div>
        <div class="aqa-kpi-meta tabular-nums">
          {{ budgetOverview.usedTokens.toLocaleString() }} /
          {{ budgetOverview.maxTotalTokens.toLocaleString() }} Tokens · 预估
          ${{ budgetOverview.estimatedCostUsd.toFixed(4) }}
        </div>
      </div>
    </div>

    <!-- 2. 完整 OpenAI 兼容模型配置面板（变更即实时刷新顶部 KPI 与底部 13 智能体路由） -->
    <OpenAiModelConfigPanel ref="configPanelRef" @changed="loadOverview" />

    <!-- 3. 当前三档能力模型路由明细卡片区 -->
    <div v-loading="overviewLoading" class="aqa-card">
      <div class="aqa-card-header">
        <h2 class="aqa-card-title">
          <el-icon :size="16" color="#2563eb"><Operation /></el-icon>
          当前三档能力模型路由明细
        </h2>
        <span class="aqa-pill aqa-pill--neutral tabular-nums">
          累计网关调用 {{ budgetOverview.totalRequests }} 次
        </span>
      </div>

      <!-- 展示强推理层、经济快速层、视觉多模态层的实时生效模型与累计 Token 消耗 -->
      <div v-if="normalizedTiers.length > 0" class="overview-tier-grid">
        <div v-for="t in normalizedTiers" :key="t.tier" class="overview-tier-card">
          <div class="overview-tier-head">
            <span class="aqa-pill" :class="t.pillClass">{{ t.displayLabel }}</span>
            <span class="overview-tier-provider">{{ t.displayProvider }}</span>
          </div>
          <div class="mono-text overview-tier-model">{{ t.model }}</div>
          <p class="overview-tier-desc">{{ t.displayPurpose }}</p>
          <div class="overview-tier-foot tabular-nums">
            <span>累计请求 {{ t.requests }} 次</span>
            <span>Token 消耗 {{ t.totalTokens.toLocaleString() }}</span>
          </div>
        </div>
      </div>
      <el-empty v-else :image-size="52" description="暂无模型档位路由明细" />
    </div>

    <!-- 4. 13 智能体默认路由映射速览（支持按三档模型快速筛选核查） -->
    <div v-loading="overviewLoading" class="aqa-card">
      <div class="aqa-card-header">
        <h2 class="aqa-card-title">
          <el-icon :size="16" color="#2563eb"><Lock /></el-icon>
          13 智能体默认路由映射速览
        </h2>

        <!-- 按模型能力档位筛选 13 智能体角色分布 -->
        <div class="aqa-toolbar-group">
          <el-radio-group v-model="agentTierFilter" size="small">
            <el-radio-button value="ALL">
              全部（{{ tierAgentCounts.ALL }}）
            </el-radio-button>
            <el-radio-button value="REASONING">
              强推理层（{{ tierAgentCounts.REASONING }}）
            </el-radio-button>
            <el-radio-button value="ECONOMICAL">
              经济快速层（{{ tierAgentCounts.ECONOMICAL }}）
            </el-radio-button>
            <el-radio-button value="VISION">
              视觉多模态层（{{ tierAgentCounts.VISION }}）
            </el-radio-button>
          </el-radio-group>
        </div>
      </div>

      <!-- 13 智能体实时生效模型与权限安全边界映射台账 -->
      <el-table
        v-if="filteredAgentRoutingRows.length > 0"
        :data="filteredAgentRoutingRows"
        stripe
        style="width: 100%"
      >
        <!-- 列 1: 中文智能体名称、预期防篡改锁与独立验证徽章 -->
        <el-table-column label="智能体角色" min-width="210">
          <template #default="{ row }">
            <div class="agent-role-cell">
              <strong :title="row.role">{{ row.cnName }}</strong>
              <div class="agent-badge-row">
                <span class="aqa-pill aqa-pill--success">
                  <el-icon :size="12"><Lock /></el-icon>
                  预期防篡改已锁定
                </span>
                <span v-if="row.independentExecution" class="aqa-pill aqa-pill--purple">
                  独立验证
                </span>
              </div>
            </div>
          </template>
        </el-table-column>

        <!-- 列 2: 默认分配能力档位 -->
        <el-table-column label="默认能力档位" width="136">
          <template #default="{ row }">
            <span class="aqa-pill" :class="row.tierPillClass">{{ row.cnTierLabel }}</span>
          </template>
        </el-table-column>

        <!-- 列 3: 当前网关实时解析出的具体生效模型标识 -->
        <el-table-column label="当前生效模型" min-width="190">
          <template #default="{ row }">
            <span class="mono-text active-model-name">{{ row.resolvedModel }}</span>
          </template>
        </el-table-column>

        <!-- 列 4: 只读分析 vs 受控读写权限边界 -->
        <el-table-column label="权限边界" width="96" align="center">
          <template #default="{ row }">
            <span
              class="aqa-pill"
              :class="row.readOnly ? 'aqa-pill--info' : 'aqa-pill--warning'"
            >
              {{ row.readOnly ? '只读' : '读写' }}
            </span>
          </template>
        </el-table-column>

        <!-- 列 5: 中文细粒度授权能力标签集合 -->
        <el-table-column label="授权能力" min-width="210">
          <template #default="{ row }">
            <div class="perm-tags">
              <el-tag
                v-for="perm in row.permissionLabels"
                :key="perm"
                size="small"
                effect="plain"
              >
                {{ perm }}
              </el-tag>
            </div>
          </template>
        </el-table-column>

        <!-- 列 6: 智能体中文职责定位 -->
        <el-table-column label="核心职责" min-width="240">
          <template #default="{ row }">
            <span class="agent-desc-text">{{ row.cnDescription }}</span>
          </template>
        </el-table-column>
      </el-table>

      <el-empty v-else :image-size="56" description="当前档位下暂无匹配的智能体角色" />
    </div>
  </div>
</template>

<style scoped>
/* -------------------------------------------------------------------------- */
/* 1. 顶部 4 列路由概览 KPI 样式                                                */
/* -------------------------------------------------------------------------- */

/* 4 列均衡指标网格，中等以下视口自适应换行 */
.model-kpi-grid {
  grid-template-columns: repeat(4, minmax(0, 1fr));
}

@media (max-width: 1180px) {
  .model-kpi-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 680px) {
  .model-kpi-grid {
    grid-template-columns: 1fr;
  }
}

/* 模式徽章主值区与单行省略样式 */
.kpi-mode-value {
  min-height: 31px;
  display: flex;
  align-items: center;
}

.kpi-ellipsis {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* -------------------------------------------------------------------------- */
/* 2. 三档能力模型路由明细卡片网格                                                */
/* -------------------------------------------------------------------------- */

/* 桌面端 3 列并排展示强推理 / 经济快速 / 视觉多模态层 */
.overview-tier-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

/* 中窄视口切换为纵向堆叠避免长模型名截断 */
@media (max-width: 980px) {
  .overview-tier-grid {
    grid-template-columns: 1fr;
  }
}

/* 单档位浅灰白边卡片容器 */
.overview-tier-card {
  background: var(--aqa-bg-subtle);
  border: 1px solid var(--aqa-border);
  border-radius: var(--aqa-radius-sm);
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

/* 档位头部：左侧档位语义胶囊 + 右侧协议供应商名称 */
.overview-tier-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.overview-tier-provider {
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

/* 具体模型标识使用主色等宽强调 */
.overview-tier-model {
  font-size: 13px;
  font-weight: 600;
  color: var(--aqa-primary);
  word-break: break-all;
}

/* 中文能力定位说明占满剩余高度使底栏对齐 */
.overview-tier-desc {
  margin: 0;
  font-size: 12px;
  color: var(--aqa-ink-secondary);
  line-height: 1.5;
  flex: 1;
}

/* 档位底部累计请求数与 Token 消耗统计条 */
.overview-tier-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--aqa-border);
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

/* -------------------------------------------------------------------------- */
/* 3. 13 智能体默认路由映射速览表格单元格样式                                      */
/* -------------------------------------------------------------------------- */

/* 智能体中文名称与安全锁定徽章纵向容器 */
.agent-role-cell {
  display: flex;
  flex-direction: column;
  gap: 5px;
}

/* 预期防篡改锁与独立验证徽章流式排列 */
.agent-badge-row {
  display: flex;
  align-items: center;
  gap: 5px;
  flex-wrap: wrap;
}

/* 当前实际生效模型标识等宽强调 */
.active-model-name {
  font-weight: 600;
  color: var(--aqa-primary);
  word-break: break-all;
}

/* 授权能力中文标签流式换行 */
.perm-tags {
  display: flex;
  gap: 5px;
  flex-wrap: wrap;
}

/* 智能体职责说明文字 */
.agent-desc-text {
  font-size: 12px;
  color: var(--aqa-ink-secondary);
  line-height: 1.5;
}
</style>

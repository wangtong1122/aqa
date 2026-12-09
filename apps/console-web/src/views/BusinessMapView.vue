<script setup lang="ts">
/**
 * @fileoverview 业务地图与知识图谱可视化视图 (Module 3: Business Map & Knowledge Graph)
 * Business Feature Quality Tree & Interactive Knowledge Graph View.
 *
 * 提供被测系统的全局认知视图：
 * 1. 左侧「模块与功能质量树」：按 4 态健康度（已验证 / 存在盲区 / 发现缺陷 / 规则待确认）检索并高亮对应图谱节点；
 * 2. 右侧「业务知识图谱」：基于 ECharts 力导向/环形有向图呈现 `Page -> API -> Service -> Table -> Rule` 依赖链；
 * 3. 右侧节点审查器抽屉：点击任意功能或图谱节点查看源码位置、语义摘要、上下游出入边并支持点击跳转关联节点。
 */

import { computed, ref, watch } from 'vue';
import { useRouter } from 'vue-router';
import { ElMessage } from 'element-plus';
import {
  Connection,
  DocumentChecked,
  Files,
  MapLocation,
  Refresh,
  Search,
  Share,
  WarningFilled,
} from '@element-plus/icons-vue';
import type { ECElementEvent, EChartsOption } from 'echarts';
import { api } from '@/api/client';
import { useProjectStore } from '@/stores/project';
import EChartBox from '@/components/EChartBox.vue';
import EmptyProjectBanner from '@/components/EmptyProjectBanner.vue';
import type {
  BusinessMapPayload,
  FeatureMapNode,
  KnowledgeEdgeItem,
  KnowledgeNodeItem,
} from '@/types/domain';
import {
  formatScore,
  getFeatureHealthMeta,
  safeJsonStringify,
} from '@/utils/format';

// -----------------------------------------------------------------------------
// 1. Reactive State & Graph Palette (布局模式、过滤状态与知识图谱配色表)
// -----------------------------------------------------------------------------

const router = useRouter();
const projectStore = useProjectStore();

const loading = ref(false);
const error = ref<string | null>(null);
const mapData = ref<BusinessMapPayload | null>(null);

/** 工作区视图模式：分屏协同 / 纯质量树 / 纯知识图谱 */
const viewMode = ref<'split' | 'tree' | 'graph'>('split');
const treeSearch = ref('');
const healthFilter = ref<string>('ALL');
const graphLayout = ref<'force' | 'circular'>('force');
const selectedNodeTypes = ref<string[]>([]);
const highlightedFeatureId = ref<string | null>(null);

/** 右侧节点与功能审查抽屉状态 */
const inspectorOpen = ref(false);
const inspectedNode = ref<KnowledgeNodeItem | null>(null);
const inspectedFeature = ref<FeatureMapNode | null>(null);

/** 不同知识图谱节点类型的语义配色映射 */
const NODE_CATEGORY_COLORS: Record<string, string> = {
  MODULE: '#1d4ed8',
  FEATURE: '#2563eb',
  PAGE: '#0284c7',
  API: '#0d9488',
  SERVICE: '#15803d',
  TABLE: '#b45309',
  VIEW: '#d97706',
  RULE: '#7c3aed',
  ENTITY: '#9333ea',
  REQUIREMENT: '#4f46e5',
};

const NODE_TYPE_LABELS: Record<string, string> = {
  MODULE: '业务模块',
  FEATURE: '子功能',
  PAGE: '前端页面',
  API: 'API 接口',
  SERVICE: '服务逻辑',
  TABLE: '数据表',
  VIEW: '安全视图',
  RULE: '业务规则',
  ENTITY: '业务实体',
  REQUIREMENT: '需求条目',
};

// -----------------------------------------------------------------------------
// 2. Tree Flattening, Filtering & ECharts Knowledge Graph Builder
//    (功能树递归过滤、图谱节点裁剪与 ECharts 力导向/环形拓扑构建)
// -----------------------------------------------------------------------------

/** 递归拍平嵌套模块功能树，便于统计总体健康指标与联动查找 */
function flattenFeatures(nodes: FeatureMapNode[]): FeatureMapNode[] {
  const out: FeatureMapNode[] = [];
  for (const node of nodes) {
    out.push(node);
    if (Array.isArray(node.children) && node.children.length > 0) {
      out.push(...flattenFeatures(node.children));
    }
  }
  return out;
}

/** 拍平后的全量功能节点列表 */
const allFeatures = computed(() => flattenFeatures(mapData.value?.tree ?? []));

/** 顶部 4 格 KPI 汇总（优先读取后端聚合 summary，缺失时在前端实时统计） */
const summaryMetrics = computed(() => {
  const flat = allFeatures.value;
  const s = mapData.value?.summary ?? {};
  const countHealth = (h: string) =>
    flat.filter((f) => (f.health || '').toUpperCase() === h).length;
  return {
    totalFeatures: Number(s.totalFeatures ?? flat.length),
    verifiedCount: Number(s.verifiedCount ?? countHealth('VERIFIED')),
    blindSpotCount: Number(s.blindSpotCount ?? countHealth('BLIND_SPOT')),
    hasDefectsCount: Number(s.hasDefectsCount ?? countHealth('HAS_DEFECTS')),
    unconfirmedRuleCount: Number(s.unconfirmedRuleCount ?? countHealth('UNCONFIRMED_RULE')),
    nodeCount: Number(s.nodeCount ?? mapData.value?.nodes?.length ?? 0),
    edgeCount: Number(s.edgeCount ?? mapData.value?.edges?.length ?? 0),
  };
});

/** 按关键词与 4 态健康度递归过滤功能质量树（保留匹配子节点的祖先路径） */
function filterTreeNodes(nodes: FeatureMapNode[]): FeatureMapNode[] {
  const kw = treeSearch.value.trim().toLowerCase();
  const health = healthFilter.value;
  const result: FeatureMapNode[] = [];

  for (const node of nodes) {
    const filteredChildren = node.children ? filterTreeNodes(node.children) : [];
    const matchesKeyword =
      !kw ||
      node.name.toLowerCase().includes(kw) ||
      (node.slug || '').toLowerCase().includes(kw) ||
      (node.description || '').toLowerCase().includes(kw);
    const matchesHealth =
      health === 'ALL' || (node.health || '').toUpperCase() === health;

    if ((matchesKeyword && matchesHealth) || filteredChildren.length > 0) {
      result.push({
        ...node,
        children: filteredChildren,
      });
    }
  }
  return result;
}

/** 过滤后的业务功能质量树 */
const filteredTree = computed(() => filterTreeNodes(mapData.value?.tree ?? []));

/** 当前图谱包含的所有去重节点类型（用于下拉筛选与图例） */
const availableNodeTypes = computed(() => {
  const set = new Set<string>();
  for (const n of mapData.value?.nodes ?? []) {
    set.add((n.nodeType || 'OTHER').toUpperCase());
  }
  return Array.from(set);
});

/** 经过节点类型筛选并限制上限（160 节点）的可见图谱节点集合 */
const visibleGraphNodes = computed(() => {
  const nodes = mapData.value?.nodes ?? [];
  const activeTypes =
    selectedNodeTypes.value.length > 0 ? new Set(selectedNodeTypes.value) : null;
  const filtered = activeTypes
    ? nodes.filter((n) => activeTypes.has((n.nodeType || 'OTHER').toUpperCase()))
    : nodes;
  // Cap at 160 nodes for smooth interactive layout while preserving key nodes
  return filtered.slice(0, 160);
});

/** 两端均落在可见节点集合内的有向依赖边 */
const visibleGraphEdges = computed(() => {
  const idSet = new Set(visibleGraphNodes.value.map((n) => n.id));
  return (mapData.value?.edges ?? []).filter(
    (e) => idSet.has(e.fromNodeId) && idSet.has(e.toNodeId)
  );
});

/** 节点 ID 到完整 `KnowledgeNodeItem` 的 O(1) 查找索引 */
const nodeById = computed(() => {
  const m = new Map<string, KnowledgeNodeItem>();
  for (const n of mapData.value?.nodes ?? []) {
    m.set(n.id, n);
  }
  return m;
});

/**
 * 构建业务知识图谱 ECharts 配置：
 * - 支持力导向 (`force`) 与环形 (`circular`) 布局切换；
 * - 点击左侧功能树时通过加深描边与增大半径高亮关联图谱子集；
 * - 节点上限裁剪至 160 以保障浏览器交互帧率。
 */
const graphOption = computed<EChartsOption>(() => {
  const categories = availableNodeTypes.value.map((t) => ({
    name: NODE_TYPE_LABELS[t] || t,
    itemStyle: { color: NODE_CATEGORY_COLORS[t] || '#475569' },
  }));

  const typeIndex = new Map<string, number>();
  availableNodeTypes.value.forEach((t, idx) => typeIndex.set(t, idx));

  const featureHighlightedIds = new Set<string>();
  if (highlightedFeatureId.value) {
    const feat = allFeatures.value.find((f) => f.id === highlightedFeatureId.value);
    if (feat?.linkedNodeIds) {
      feat.linkedNodeIds.forEach((id) => featureHighlightedIds.add(id));
    }
    featureHighlightedIds.add(highlightedFeatureId.value);
  }

  const graphNodes = visibleGraphNodes.value.map((n) => {
    const typeKey = (n.nodeType || 'OTHER').toUpperCase();
    const isHighlighted = featureHighlightedIds.has(n.id);
    const baseSize =
      typeKey === 'MODULE' || typeKey === 'FEATURE'
        ? 30
        : typeKey === 'PAGE' || typeKey === 'API'
          ? 24
          : 20;
    return {
      id: n.id,
      name: n.label || n.key,
      category: typeIndex.get(typeKey) ?? 0,
      symbolSize: isHighlighted ? baseSize + 8 : baseSize,
      value: `${NODE_TYPE_LABELS[typeKey] || typeKey} · ${n.key}`,
      itemStyle: {
        borderColor: isHighlighted ? '#0f172a' : '#ffffff',
        borderWidth: isHighlighted ? 3 : 1.5,
      },
      label: {
        show: visibleGraphNodes.value.length <= 60 || isHighlighted,
        fontSize: 12,
        color: '#1e293b',
      },
    };
  });

  const graphLinks = visibleGraphEdges.value.map((e) => ({
    source: e.fromNodeId,
    target: e.toNodeId,
    value: e.weight ?? 1,
    label: {
      show: visibleGraphEdges.value.length <= 45,
      formatter: e.edgeType,
      fontSize: 12,
      color: '#64748b',
    },
    lineStyle: {
      color: '#94a3b8',
      width: 1.4,
      curveness: 0.14,
    },
  }));

  return {
    tooltip: {
      trigger: 'item',
      formatter: (params: unknown) => {
        const p = params as {
          dataType?: string;
          name?: string;
          value?: string | number;
          data?: { source?: string; target?: string; label?: { formatter?: string } };
        };
        if (p.dataType === 'edge') {
          const from = nodeById.value.get(p.data?.source || '')?.label || p.data?.source;
          const to = nodeById.value.get(p.data?.target || '')?.label || p.data?.target;
          const rel = p.data?.label?.formatter || '关联';
          return `<div><strong>${rel}</strong><br/>${from} -> ${to}</div>`;
        }
        return `<div><strong>${p.name || ''}</strong><br/>${p.value || ''}</div>`;
      },
    },
    legend: {
      type: 'scroll',
      bottom: 4,
      textStyle: { fontSize: 12, color: '#334155' },
    },
    series: [
      {
        type: 'graph',
        layout: graphLayout.value,
        roam: true,
        draggable: true,
        edgeSymbol: ['none', 'arrow'],
        edgeSymbolSize: [4, 8],
        emphasis: {
          focus: 'adjacency',
          lineStyle: { width: 2.5, color: '#2563eb' },
        },
        force: {
          repulsion: 260,
          edgeLength: [75, 140],
          gravity: 0.08,
        },
        categories,
        data: graphNodes,
        links: graphLinks,
      },
    ],
  };
});

// -----------------------------------------------------------------------------
// 3. Node Inspector Relations & Data Loader (节点上下游边查询、点击交互与数据加载)
// -----------------------------------------------------------------------------

/** 计算当前审查节点的上游入边列表 */
const incomingEdges = computed<Array<KnowledgeEdgeItem & { peerLabel: string; peerType: string }>>(() => {
  if (!inspectedNode.value) return [];
  return (mapData.value?.edges ?? [])
    .filter((e) => e.toNodeId === inspectedNode.value?.id)
    .map((e) => {
      const peer = nodeById.value.get(e.fromNodeId);
      return {
        ...e,
        peerLabel: peer?.label || e.fromNodeId,
        peerType: peer?.nodeType || 'NODE',
      };
    });
});

/** 计算当前审查节点的下游出边列表 */
const outgoingEdges = computed<Array<KnowledgeEdgeItem & { peerLabel: string; peerType: string }>>(() => {
  if (!inspectedNode.value) return [];
  return (mapData.value?.edges ?? [])
    .filter((e) => e.fromNodeId === inspectedNode.value?.id)
    .map((e) => {
      const peer = nodeById.value.get(e.toNodeId);
      return {
        ...e,
        peerLabel: peer?.label || e.toNodeId,
        peerType: peer?.nodeType || 'NODE',
      };
    });
});

/** 点击功能质量树节点时高亮对应图谱节点并打开右侧审查抽屉 */
function handleFeatureClick(node: FeatureMapNode) {
  highlightedFeatureId.value = node.id;
  inspectedFeature.value = node;
  const matchingGraphNode =
    nodeById.value.get(node.id) ??
    (mapData.value?.nodes ?? []).find(
      (n) =>
        n.key === node.slug ||
        n.label.toLowerCase() === node.name.toLowerCase()
    ) ??
    null;
  inspectedNode.value = matchingGraphNode;
  inspectorOpen.value = true;
}

/** 点击 ECharts 图谱节点时联动打开节点审查抽屉 */
function handleGraphClick(params: ECElementEvent) {
  if (params.dataType !== 'node') return;
  const data = params.data as { id?: string } | undefined;
  if (!data?.id) return;
  const found = nodeById.value.get(data.id);
  if (!found) return;
  inspectedNode.value = found;
  inspectedFeature.value =
    allFeatures.value.find(
      (f) => f.id === found.id || f.slug === found.key || f.name === found.label
    ) ?? null;
  inspectorOpen.value = true;
}

/** 在审查抽屉中点击上下游关联边时直接跳转至目标节点 */
function jumpToNode(nodeId: string) {
  const found = nodeById.value.get(nodeId);
  if (!found) return;
  inspectedNode.value = found;
  inspectedFeature.value = null;
}

/** 拉取当前激活项目的业务地图与知识图谱全量数据 */
async function loadBusinessMap() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) {
    mapData.value = null;
    return;
  }
  loading.value = true;
  error.value = null;
  try {
    mapData.value = await api.getBusinessMap(projectId);
    selectedNodeTypes.value = [];
  } catch (err: unknown) {
    error.value = err instanceof Error ? err.message : '加载业务地图失败';
    ElMessage.error(error.value);
  } finally {
    loading.value = false;
  }
}

watch(
  () => projectStore.currentProjectId,
  () => {
    void loadBusinessMap();
  },
  { immediate: true }
);
</script>

<template>
  <div class="aqa-page">
    <div class="aqa-page-header">
      <div>
        <h1 class="aqa-page-title">业务地图</h1>
        <p class="aqa-page-subtitle">
          模块与子功能质量健康树 + 端到端业务知识图谱（Page -> API -> Service -> Table -> Rule）
        </p>
      </div>
      <div class="aqa-toolbar-group">
        <el-radio-group v-model="viewMode">
          <el-radio-button value="split">分屏协同</el-radio-button>
          <el-radio-button value="tree">功能质量树</el-radio-button>
          <el-radio-button value="graph">知识图谱</el-radio-button>
        </el-radio-group>
        <el-button :icon="Refresh" :loading="loading" @click="loadBusinessMap">
          刷新地图
        </el-button>
      </div>
    </div>

    <EmptyProjectBanner v-if="!projectStore.currentProjectId" />

    <template v-else>
      <el-alert v-if="error" type="error" :title="error" show-icon :closable="false" />

      <!-- Summary KPI Strip -->
      <div class="aqa-kpi-grid">
        <div class="aqa-kpi-card">
          <div class="aqa-kpi-label">业务功能模块</div>
          <div class="aqa-kpi-value">{{ summaryMetrics.totalFeatures }}</div>
          <div class="aqa-kpi-meta">已充分验证 {{ summaryMetrics.verifiedCount }} 个</div>
        </div>
        <div class="aqa-kpi-card">
          <div class="aqa-kpi-label">存在测试盲区</div>
          <div class="aqa-kpi-value text-warning">{{ summaryMetrics.blindSpotCount }}</div>
          <div class="aqa-kpi-meta">建议补充覆盖用例</div>
        </div>
        <div class="aqa-kpi-card">
          <div class="aqa-kpi-label">发现缺陷模块</div>
          <div class="aqa-kpi-value text-danger">{{ summaryMetrics.hasDefectsCount }}</div>
          <div class="aqa-kpi-meta">规则待确认 {{ summaryMetrics.unconfirmedRuleCount }} 个</div>
        </div>
        <div class="aqa-kpi-card">
          <div class="aqa-kpi-label">知识图谱规模</div>
          <div class="aqa-kpi-value">
            {{ summaryMetrics.nodeCount }}
            <span class="kpi-unit">/ {{ summaryMetrics.edgeCount }} 边</span>
          </div>
          <div class="aqa-kpi-meta">支持点击节点下钻依赖链</div>
        </div>
      </div>

      <!-- Main Split Workspace -->
      <div
        v-loading="loading"
        class="map-workspace"
        :class="`mode-${viewMode}`"
      >
        <!-- Hierarchical Module & Feature Quality Tree -->
        <div v-if="viewMode !== 'graph'" class="aqa-card tree-panel">
          <div class="aqa-card-header">
            <h2 class="aqa-card-title">
              <el-icon :size="16" color="#2563eb"><MapLocation /></el-icon>
              模块与功能质量树
            </h2>
            <span class="tabular-nums text-muted">{{ allFeatures.length }} 项</span>
          </div>

          <div class="tree-filters">
            <el-input
              v-model="treeSearch"
              placeholder="搜索模块、子功能或 Slug..."
              :prefix-icon="Search"
              clearable
            />
            <el-select v-model="healthFilter" style="width: 148px">
              <el-option label="全部健康状态" value="ALL" />
              <el-option label="已充分验证" value="VERIFIED" />
              <el-option label="存在测试盲区" value="BLIND_SPOT" />
              <el-option label="发现缺陷" value="HAS_DEFECTS" />
              <el-option label="规则待确认" value="UNCONFIRMED_RULE" />
            </el-select>
          </div>

          <el-tree
            v-if="filteredTree.length > 0"
            :data="filteredTree"
            node-key="id"
            default-expand-all
            :expand-on-click-node="false"
            class="feature-tree"
            @node-click="handleFeatureClick"
          >
            <template #default="{ data }">
              <div
                class="tree-node-row"
                :class="{ 'is-highlighted': highlightedFeatureId === data.id }"
              >
                <div class="tree-node-main">
                  <span class="tree-node-name">{{ data.name }}</span>
                  <span
                    class="aqa-pill"
                    :class="getFeatureHealthMeta(data.health).pillClass"
                  >
                    {{ getFeatureHealthMeta(data.health).label }}
                  </span>
                </div>
                <div class="tree-node-metrics tabular-nums">
                  <span>风险 {{ formatScore(data.riskScore) }}</span>
                  <span>页 {{ data.pagesCount ?? data.routes?.length ?? 0 }}</span>
                  <span>接口 {{ data.apisCount ?? data.endpoints?.length ?? 0 }}</span>
                  <span>表 {{ data.tablesCount ?? 0 }}</span>
                  <span :class="(data.defectsCount ?? 0) > 0 ? 'text-danger' : ''">
                    缺陷 {{ data.defectsCount ?? 0 }}
                  </span>
                </div>
              </div>
            </template>
          </el-tree>

          <el-empty
            v-else
            description="暂无功能质量树数据，请先在项目管理中执行全量项目扫描"
          />
        </div>

        <!-- Interactive ECharts Knowledge Graph -->
        <div v-if="viewMode !== 'tree'" class="aqa-card graph-panel">
          <div class="aqa-card-header">
            <h2 class="aqa-card-title">
              <el-icon :size="16" color="#2563eb"><Share /></el-icon>
              业务知识图谱 (Knowledge Graph)
            </h2>
            <div class="aqa-toolbar-group">
              <el-select
                v-model="selectedNodeTypes"
                multiple
                collapse-tags
                collapse-tags-tooltip
                placeholder="筛选节点类型"
                style="width: 210px"
                size="small"
              >
                <el-option
                  v-for="t in availableNodeTypes"
                  :key="t"
                  :label="NODE_TYPE_LABELS[t] || t"
                  :value="t"
                />
              </el-select>
              <el-radio-group v-model="graphLayout" size="small">
                <el-radio-button value="force">力导向</el-radio-button>
                <el-radio-button value="circular">环形</el-radio-button>
              </el-radio-group>
            </div>
          </div>

          <EChartBox
            v-if="visibleGraphNodes.length > 0"
            :option="graphOption"
            height="560px"
            @chart-click="handleGraphClick"
          />
          <el-empty
            v-else
            description="暂无图谱节点，请先运行项目智能分析构建知识图谱"
          />
        </div>
      </div>
    </template>

    <!-- Right-side Node & Feature Inspector Drawer -->
    <el-drawer
      v-model="inspectorOpen"
      :title="inspectedNode?.label || inspectedFeature?.name || '节点审查器'"
      size="480px"
    >
      <div class="inspector-stack">
        <div v-if="inspectedFeature" class="inspector-section">
          <div class="inspector-header-badges">
            <span
              class="aqa-pill"
              :class="getFeatureHealthMeta(inspectedFeature.health).pillClass"
            >
              {{ getFeatureHealthMeta(inspectedFeature.health).label }}
            </span>
            <span class="aqa-pill aqa-pill--neutral tabular-nums">
              风险评分 {{ formatScore(inspectedFeature.riskScore) }}
            </span>
            <span v-if="inspectedFeature.criticality" class="aqa-pill aqa-pill--info">
              {{ inspectedFeature.criticality }}
            </span>
          </div>
          <p v-if="inspectedFeature.description" class="inspector-desc">
            {{ inspectedFeature.description }}
          </p>
          <div class="inspector-stats tabular-nums">
            <div><span>页面</span><strong>{{ inspectedFeature.pagesCount ?? inspectedFeature.routes?.length ?? 0 }}</strong></div>
            <div><span>API</span><strong>{{ inspectedFeature.apisCount ?? inspectedFeature.endpoints?.length ?? 0 }}</strong></div>
            <div><span>数据表</span><strong>{{ inspectedFeature.tablesCount ?? 0 }}</strong></div>
            <div><span>规则</span><strong>{{ inspectedFeature.rulesCount ?? 0 }}</strong></div>
            <div><span>缺陷</span><strong>{{ inspectedFeature.defectsCount ?? 0 }}</strong></div>
          </div>
        </div>

        <div v-if="inspectedNode" class="inspector-section">
          <h4 class="inspector-title">图谱节点属性</h4>
          <el-descriptions :column="1" border size="small">
            <el-descriptions-item label="节点类型">
              <span class="aqa-pill aqa-pill--info">
                {{ NODE_TYPE_LABELS[inspectedNode.nodeType.toUpperCase()] || inspectedNode.nodeType }}
              </span>
            </el-descriptions-item>
            <el-descriptions-item label="唯一键 (Key)">
              <span class="mono-text">{{ inspectedNode.key }}</span>
            </el-descriptions-item>
            <el-descriptions-item v-if="inspectedNode.filePath" label="源码位置">
              <span class="mono-text">{{ inspectedNode.filePath }}</span>
            </el-descriptions-item>
            <el-descriptions-item v-if="inspectedNode.symbolName" label="代码符号">
              <span class="mono-text">{{ inspectedNode.symbolName }}</span>
            </el-descriptions-item>
            <el-descriptions-item v-if="inspectedNode.summary" label="语义摘要">
              {{ inspectedNode.summary }}
            </el-descriptions-item>
          </el-descriptions>

          <div v-if="inspectedNode.propertiesJson && Object.keys(inspectedNode.propertiesJson).length > 0">
            <h4 class="inspector-title">扩展元数据</h4>
            <pre class="aqa-code-block-light">{{ safeJsonStringify(inspectedNode.propertiesJson) }}</pre>
          </div>
        </div>

        <div v-if="inspectedNode" class="inspector-section">
          <h4 class="inspector-title">
            <el-icon><Connection /></el-icon>
            上游入边 ({{ incomingEdges.length }})
          </h4>
          <div v-if="incomingEdges.length > 0" class="edge-list">
            <button
              v-for="edge in incomingEdges"
              :key="edge.id"
              type="button"
              class="edge-chip"
              @click="jumpToNode(edge.fromNodeId)"
            >
              <span class="mono-text edge-type">{{ edge.edgeType }}</span>
              <span class="edge-peer">{{ edge.peerLabel }}</span>
              <span class="edge-peer-type">{{ edge.peerType }}</span>
            </button>
          </div>
          <span v-else class="text-muted">无上游依赖节点</span>
        </div>

        <div v-if="inspectedNode" class="inspector-section">
          <h4 class="inspector-title">
            <el-icon><Connection /></el-icon>
            下游出边 ({{ outgoingEdges.length }})
          </h4>
          <div v-if="outgoingEdges.length > 0" class="edge-list">
            <button
              v-for="edge in outgoingEdges"
              :key="edge.id"
              type="button"
              class="edge-chip"
              @click="jumpToNode(edge.toNodeId)"
            >
              <span class="mono-text edge-type">{{ edge.edgeType }}</span>
              <span class="edge-peer">{{ edge.peerLabel }}</span>
              <span class="edge-peer-type">{{ edge.peerType }}</span>
            </button>
          </div>
          <span v-else class="text-muted">无下游依赖节点</span>
        </div>

        <div class="inspector-quick-links">
          <el-button size="small" :icon="DocumentChecked" @click="router.push('/business-rules')">
            关联业务规则
          </el-button>
          <el-button size="small" :icon="Files" @click="router.push('/test-assets')">
            查看测试用例
          </el-button>
          <el-button size="small" :icon="WarningFilled" @click="router.push('/defects')">
            查看相关缺陷
          </el-button>
        </div>
      </div>
    </el-drawer>
  </div>
</template>

<style scoped>
/* -------------------------------------------------------------------------- */
/* 1. 分屏工作区网格与功能质量树样式                                             */
/* -------------------------------------------------------------------------- */

/* 语义告警色与辅助文本样式 */
.text-warning {
  color: var(--aqa-warning);
}

.text-danger {
  color: var(--aqa-danger);
}

.text-muted {
  color: var(--aqa-ink-muted);
  font-size: 12px;
}

.kpi-unit {
  font-size: 14px;
  font-weight: 500;
  color: var(--aqa-ink-muted);
}

/* 三态工作区网格：分屏协同 / 仅树 / 仅图谱 */
.map-workspace {
  display: grid;
  gap: 16px;
}

.map-workspace.mode-split {
  grid-template-columns: minmax(360px, 460px) minmax(0, 1fr);
}

.map-workspace.mode-tree,
.map-workspace.mode-graph {
  grid-template-columns: 1fr;
}

/* 窄屏自动退化为单列纵向展示 */
@media (max-width: 1180px) {
  .map-workspace.mode-split {
    grid-template-columns: 1fr;
  }
}

/* 质量树与图谱主面板保持等高视觉对齐 */
.tree-panel,
.graph-panel {
  display: flex;
  flex-direction: column;
  min-height: 620px;
}

/* 质量树顶部搜索与健康筛选栏 */
.tree-filters {
  display: flex;
  gap: 8px;
  margin-bottom: 12px;
}

/* 质量树滚动区域 */
.feature-tree {
  flex: 1;
  overflow-y: auto;
  max-height: 550px;
}

.feature-tree :deep(.el-tree-node__content) {
  height: auto;
  padding: 6px 8px;
  align-items: flex-start;
  border-radius: 6px;
}

/* 树节点自定义两行排版（名称+健康胶囊 / 指标数字） */
.tree-node-row {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 4px 6px;
  border-radius: 6px;
}

.tree-node-row.is-highlighted {
  background: var(--aqa-primary-soft);
}

.tree-node-main {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.tree-node-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--aqa-ink-primary);
}

.tree-node-metrics {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

/* -------------------------------------------------------------------------- */
/* 2. 右侧节点与功能审查抽屉样式                                                 */
/* -------------------------------------------------------------------------- */

/* 审查抽屉分区堆叠 */
.inspector-stack {
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.inspector-section {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.inspector-header-badges {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}

.inspector-desc {
  margin: 0;
  font-size: 13px;
  color: var(--aqa-ink-secondary);
}

/* 功能节点的 5 维关联数量统计栏（页面/API/数据表/规则/缺陷） */
.inspector-stats {
  display: grid;
  grid-template-columns: repeat(5, 1fr);
  gap: 8px;
  padding: 10px;
  background: var(--aqa-bg-subtle);
  border: 1px solid var(--aqa-border);
  border-radius: 8px;
  text-align: center;
}

.inspector-stats span {
  display: block;
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

.inspector-stats strong {
  font-size: 15px;
  color: var(--aqa-ink-primary);
}

.inspector-title {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--aqa-ink-primary);
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

/* 上下游入边/出边可点击跳转芯片列表 */
.edge-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.edge-chip {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 10px;
  border-radius: 6px;
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-subtle);
  cursor: pointer;
  text-align: left;
  font-size: 12px;
}

.edge-chip:hover {
  border-color: var(--aqa-primary);
  background: var(--aqa-primary-soft);
}

.edge-type {
  color: var(--aqa-primary);
  font-weight: 600;
}

.edge-peer {
  flex: 1;
  color: var(--aqa-ink-primary);
  font-weight: 500;
}

.edge-peer-type {
  color: var(--aqa-ink-muted);
}

/* 抽屉底部跨模块联动快捷入口 */
.inspector-quick-links {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  padding-top: 10px;
  border-top: 1px solid var(--aqa-border);
}
</style>

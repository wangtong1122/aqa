<script setup lang="ts">
/**
 * @fileoverview 双轨业务规则治理与 7 大业务模型中心视图 (Module 4: Business Rules & Models)
 * Dual-Track Business Rules Governance (EXPECTED vs ACTUAL) & 7 Canonical Business Models View.
 *
 * 核心能力：
 * 1. 双轨业务规则台账：按模型侧（EXPECTED / ACTUAL）、来源类型、可信等级与偏差状态精准检索；
 * 2. 双轨规则对比抽屉：并排呈现需求文档口径与代码/数据库提取实现的表达式差异，支持人工审批锁定；
 * 3. 结构化业务模型浏览器：覆盖领域实体 (Schema/不变量)、状态机可视化流转图 (ECharts)、RBAC 多租户权限矩阵与功能清单。
 */

import { computed, ref, watch } from 'vue';
import { ElMessage } from 'element-plus';
import {
  Check,
  DocumentChecked,
  Lock,
  Refresh,
  Search,
  Switch,
} from '@element-plus/icons-vue';
import type { EChartsOption } from 'echarts';
import { api } from '@/api/client';
import { useProjectStore } from '@/stores/project';
import EChartBox from '@/components/EChartBox.vue';
import EmptyProjectBanner from '@/components/EmptyProjectBanner.vue';
import type {
  BusinessModelsPayload,
  BusinessRuleItem,
  StateMachineItem,
} from '@/types/domain';
import {
  formatScore,
  getDriftBadge,
  getSourceTypeLabel,
  isRuleDrifted,
  normalizeTrustLevel,
  safeJsonStringify,
  SOURCE_TYPE_LABELS,
} from '@/utils/format';

// -----------------------------------------------------------------------------
// 1. Reactive State & Multi-Dimensional Rule Filters (规则筛选与抽屉状态)
// -----------------------------------------------------------------------------

const projectStore = useProjectStore();

const activeTab = ref('rules');
const loading = ref(false);
const approvingId = ref<string | null>(null);
const rules = ref<BusinessRuleItem[]>([]);
const models = ref<BusinessModelsPayload>({
  entities: [],
  stateMachines: [],
  permissionPolicies: [],
  features: [],
});

// Rule Filters
const keyword = ref('');
const sideFilter = ref<string>('ALL');
const sourceFilter = ref<string>('ALL');
const trustFilter = ref<string>('ALL');
const driftFilter = ref<string>('ALL');

// Expected vs Actual Diff Drawer
const diffDrawerOpen = ref(false);
const selectedRule = ref<BusinessRuleItem | null>(null);

// -----------------------------------------------------------------------------
// 2. Computed Metrics, Dual-Track Pairing & State Machine Graph
//    (规则汇总统计、Expected/Actual 对偶匹配与状态机可视化配置)
// -----------------------------------------------------------------------------

/** 规则台账核心 KPI 统计 */
const ruleStats = computed(() => {
  const total = rules.value.length;
  const expected = rules.value.filter((r) => r.modelSide === 'EXPECTED').length;
  const actual = rules.value.filter((r) => r.modelSide === 'ACTUAL').length;
  const drifted = rules.value.filter((r) => isRuleDrifted(r.driftStatus)).length;
  const approved = rules.value.filter((r) => r.approvalStatus === 'APPROVED').length;
  return { total, expected, actual, drifted, approved };
});

/** 按多维过滤条件实时筛选双轨业务规则 */
const filteredRules = computed(() => {
  const kw = keyword.value.trim().toLowerCase();
  return rules.value.filter((r) => {
    if (sideFilter.value !== 'ALL' && r.modelSide !== sideFilter.value) return false;
    if (sourceFilter.value !== 'ALL' && r.sourceType !== sourceFilter.value) return false;
    if (trustFilter.value !== 'ALL' && normalizeTrustLevel(r.trustLevel).tier !== trustFilter.value) {
      return false;
    }
    if (driftFilter.value === 'DRIFTED' && !isRuleDrifted(r.driftStatus)) return false;
    if (driftFilter.value === 'SYNCED' && isRuleDrifted(r.driftStatus)) return false;
    if (kw) {
      const hay = `${r.code} ${r.name} ${r.description ?? ''} ${r.expression ?? ''}`.toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });
});

/**
 * 查找当前规则在另一模型侧（EXPECTED <-> ACTUAL）的对应规则。
 * Resolves the counterpart rule across EXPECTED and ACTUAL tracks by explicit link or code/name match.
 */
function findCounterpartRule(rule: BusinessRuleItem): BusinessRuleItem | null {
  if (rule.counterpartRule) return rule.counterpartRule;
  if (rule.counterpartRuleId) {
    const byId = rules.value.find((r) => r.id === rule.counterpartRuleId);
    if (byId) return byId;
  }
  const oppositeSide = rule.modelSide === 'EXPECTED' ? 'ACTUAL' : 'EXPECTED';
  return (
    rules.value.find(
      (r) =>
        r.id !== rule.id &&
        r.modelSide === oppositeSide &&
        (r.code === rule.code || r.name === rule.name)
    ) ?? null
  );
}

/** 组合抽屉展示的 `{ expected, actual }` 左右对比对 */
const diffPair = computed<{ expected: BusinessRuleItem | null; actual: BusinessRuleItem | null }>(() => {
  const r = selectedRule.value;
  if (!r) return { expected: null, actual: null };
  const counterpart = findCounterpartRule(r);
  if (r.modelSide === 'EXPECTED') {
    return { expected: r, actual: counterpart };
  }
  return { expected: counterpart, actual: r };
});

// -----------------------------------------------------------------------------
// 3. Rule Approval Action, ECharts State Machine Builder & Data Loader
//    (人工审批确认、状态机 ECharts 构建与并行数据拉取)
// -----------------------------------------------------------------------------

/** 打开双轨规则对比抽屉 */
function openDiffDrawer(rule: BusinessRuleItem) {
  selectedRule.value = rule;
  diffDrawerOpen.value = true;
}

/** 审批确认指定业务规则 (`PATCH /api/v1/business-rules/:ruleId/approve`) 并递增版本号 */
async function handleApproveRule(rule: BusinessRuleItem) {
  approvingId.value = rule.id;
  try {
    const updated = await api.approveBusinessRule(rule.id, {
      approvedBy: 'console-operator',
    });
    ElMessage.success(`规则「${rule.code}」已审批确认（v${updated.version ?? rule.version + 1}）`);
    await loadAll();
    if (selectedRule.value?.id === rule.id) {
      selectedRule.value = rules.value.find((r) => r.id === rule.id) ?? updated;
    }
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '审批确认规则失败');
  } finally {
    approvingId.value = null;
  }
}

/**
 * 将 `StateMachineItem` 的状态集合与转换边转换为 ECharts 环形有向状态图配置。
 * Builds a circular directed ECharts graph visualizing allowed business state transitions.
 */
function buildStateMachineOption(sm: StateMachineItem): EChartsOption {
  const states = Array.isArray(sm.statesJson)
    ? sm.statesJson.map((s) =>
        typeof s === 'string'
          ? s
          : String((s as Record<string, unknown>).name || (s as Record<string, unknown>).id || s)
      )
    : [];
  const transitions = Array.isArray(sm.transitionsJson) ? sm.transitionsJson : [];
  const stateSet = new Set(states);
  const links: Array<{ source: string; target: string; value: string }> = [];

  for (const t of transitions) {
    if (t && typeof t === 'object') {
      const obj = t as Record<string, unknown>;
      const from = String(obj.from ?? obj.source ?? '');
      const to = String(obj.to ?? obj.target ?? '');
      const event = String(obj.event ?? obj.action ?? obj.trigger ?? 'transition');
      if (from && to) {
        stateSet.add(from);
        stateSet.add(to);
        links.push({ source: from, target: to, value: event });
      }
    }
  }

  const allStates = Array.from(stateSet);
  return {
    tooltip: { trigger: 'item' },
    series: [
      {
        type: 'graph',
        layout: 'circular',
        roam: true,
        edgeSymbol: ['none', 'arrow'],
        edgeSymbolSize: [4, 9],
        data: allStates.map((name) => ({
          name,
          symbolSize: name === sm.initialState ? 42 : 34,
          itemStyle: {
            color: name === sm.initialState ? '#2563eb' : '#0f172a',
          },
          label: { show: true, color: '#ffffff', fontSize: 12 },
        })),
        links: links.map((l) => ({
          source: l.source,
          target: l.target,
          label: { show: true, formatter: l.value, fontSize: 12, color: '#475569' },
          lineStyle: { curveness: 0.2, color: '#64748b', width: 1.6 },
        })),
      },
    ],
  };
}

/** 将权限策略中的 `actionsJson` 统一规范化为字符串标签数组 */
function formatActions(actions: unknown): string[] {
  if (Array.isArray(actions)) return actions.map(String);
  if (typeof actions === 'string') return [actions];
  return [];
}

/** 将业务规则审批状态映射为中文展示标签与语义胶囊类 */
function formatApprovalLabel(status: string | undefined): { label: string; pillClass: string } {
  const upper = (status || 'DRAFT').toUpperCase();
  if (upper === 'APPROVED') return { label: '已审批', pillClass: 'aqa-pill--success' };
  if (upper === 'PENDING_REVIEW') return { label: '待审批', pillClass: 'aqa-pill--warning' };
  if (upper === 'REJECTED') return { label: '已驳回', pillClass: 'aqa-pill--danger' };
  if (upper === 'DEPRECATED') return { label: '已废弃', pillClass: 'aqa-pill--neutral' };
  return { label: '草稿', pillClass: 'aqa-pill--neutral' };
}

/** 并行加载项目双轨业务规则台账与 7 大业务模型 */
async function loadAll() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) {
    rules.value = [];
    models.value = { entities: [], stateMachines: [], permissionPolicies: [], features: [] };
    return;
  }
  loading.value = true;
  try {
    const [ruleList, modelData] = await Promise.all([
      api.listBusinessRules(projectId),
      api.getBusinessModels(projectId),
    ]);
    rules.value = ruleList;
    models.value = {
      entities: modelData?.entities ?? [],
      stateMachines: modelData?.stateMachines ?? [],
      permissionPolicies: modelData?.permissionPolicies ?? [],
      features: modelData?.features ?? [],
    };
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '加载业务规则与模型失败');
  } finally {
    loading.value = false;
  }
}

watch(
  () => projectStore.currentProjectId,
  () => {
    void loadAll();
  },
  { immediate: true }
);
</script>

<template>
  <div class="aqa-page">
    <div class="aqa-page-header">
      <div>
        <h1 class="aqa-page-title">业务规则中心</h1>
        <p class="aqa-page-subtitle">
          Expected 预期模型与 Actual 实际实现双轨治理、规则偏差比对审批与 7 大业务模型浏览
        </p>
      </div>
      <div class="aqa-toolbar-group">
        <el-button :icon="Refresh" :loading="loading" @click="loadAll">
          刷新规则与模型
        </el-button>
      </div>
    </div>

    <EmptyProjectBanner v-if="!projectStore.currentProjectId" />

    <template v-else>
      <div class="aqa-kpi-grid">
        <div class="aqa-kpi-card">
          <div class="aqa-kpi-label">业务规则总数</div>
          <div class="aqa-kpi-value">{{ ruleStats.total }}</div>
          <div class="aqa-kpi-meta">已审批确认 {{ ruleStats.approved }} 条</div>
        </div>
        <div class="aqa-kpi-card">
          <div class="aqa-kpi-label">EXPECTED / ACTUAL 双轨</div>
          <div class="aqa-kpi-value">
            {{ ruleStats.expected }} / {{ ruleStats.actual }}
          </div>
          <div class="aqa-kpi-meta">预期规格 vs 实际实现</div>
        </div>
        <div class="aqa-kpi-card">
          <div class="aqa-kpi-label">存在偏差规则 (Drift)</div>
          <div class="aqa-kpi-value" :class="ruleStats.drifted > 0 ? 'text-danger' : 'text-success'">
            {{ ruleStats.drifted }}
          </div>
          <div class="aqa-kpi-meta">文档口径与代码/视图差异</div>
        </div>
        <div class="aqa-kpi-card">
          <div class="aqa-kpi-label">结构化业务模型</div>
          <div class="aqa-kpi-value">
            {{ models.entities.length + models.stateMachines.length + models.permissionPolicies.length }}
          </div>
          <div class="aqa-kpi-meta">
            {{ models.entities.length }} 实体 · {{ models.stateMachines.length }} 状态机 · {{ models.permissionPolicies.length }} 权限
          </div>
        </div>
      </div>

      <div v-loading="loading" class="aqa-card">
        <el-tabs v-model="activeTab">
          <!-- Tab 1: Business Rules -->
          <el-tab-pane :label="`业务规则台账 (${rules.length})`" name="rules">
            <div class="rule-filter-bar">
              <el-input
                v-model="keyword"
                placeholder="搜索规则编码、名称或表达式..."
                :prefix-icon="Search"
                style="width: 240px"
                clearable
              />
              <el-select v-model="sideFilter" style="width: 145px">
                <el-option label="全部模型侧" value="ALL" />
                <el-option label="EXPECTED 预期" value="EXPECTED" />
                <el-option label="ACTUAL 实际" value="ACTUAL" />
              </el-select>
              <el-select v-model="sourceFilter" style="width: 155px">
                <el-option label="全部来源类型" value="ALL" />
                <el-option
                  v-for="(label, key) in SOURCE_TYPE_LABELS"
                  :key="key"
                  :label="label"
                  :value="key"
                />
              </el-select>
              <el-select v-model="trustFilter" style="width: 135px">
                <el-option label="全部可信度" value="ALL" />
                <el-option label="高可信" value="HIGH" />
                <el-option label="中可信" value="MEDIUM" />
                <el-option label="待确认" value="PENDING" />
              </el-select>
              <el-select v-model="driftFilter" style="width: 135px">
                <el-option label="全部偏差状态" value="ALL" />
                <el-option label="存在偏差" value="DRIFTED" />
                <el-option label="已对齐" value="SYNCED" />
              </el-select>
            </div>

            <el-table :data="filteredRules" stripe style="width: 100%">
              <el-table-column label="规则编码" width="150">
                <template #default="{ row }">
                  <span class="mono-text">{{ row.code }}</span>
                </template>
              </el-table-column>
              <el-table-column prop="name" label="规则名称" min-width="210" show-overflow-tooltip />
              <el-table-column label="模型侧" width="120">
                <template #default="{ row }">
                  <span
                    class="aqa-pill"
                    :class="row.modelSide === 'EXPECTED' ? 'aqa-pill--info' : 'aqa-pill--purple'"
                  >
                    {{ row.modelSide }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="来源类型" width="130">
                <template #default="{ row }">
                  {{ getSourceTypeLabel(row.sourceType) }}
                </template>
              </el-table-column>
              <el-table-column label="可信等级" width="100">
                <template #default="{ row }">
                  <span class="aqa-pill" :class="normalizeTrustLevel(row.trustLevel).pillClass">
                    {{ normalizeTrustLevel(row.trustLevel).label }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="偏差状态" width="110">
                <template #default="{ row }">
                  <span class="aqa-pill" :class="getDriftBadge(row.driftStatus).pillClass">
                    {{ getDriftBadge(row.driftStatus).label }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="审批" width="100">
                <template #default="{ row }">
                  <span class="aqa-pill" :class="formatApprovalLabel(row.approvalStatus).pillClass">
                    {{ formatApprovalLabel(row.approvalStatus).label }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="版本 / 置信" width="110">
                <template #default="{ row }">
                  <span class="tabular-nums">v{{ row.version }} · {{ formatScore(row.confidence) }}%</span>
                </template>
              </el-table-column>
              <el-table-column label="操作" width="210" fixed="right">
                <template #default="{ row }">
                  <el-button link type="primary" :icon="Switch" @click="openDiffDrawer(row)">
                    双轨对比
                  </el-button>
                  <el-button
                    v-if="row.approvalStatus !== 'APPROVED'"
                    link
                    type="success"
                    :icon="Check"
                    :loading="approvingId === row.id"
                    @click="handleApproveRule(row)"
                  >
                    审批确认规则
                  </el-button>
                </template>
              </el-table-column>
            </el-table>
          </el-tab-pane>

          <!-- Tab 2: Entities -->
          <el-tab-pane :label="`业务实体 (${models.entities.length})`" name="entities">
            <div v-if="models.entities.length > 0" class="entity-grid">
              <div v-for="ent in models.entities" :key="ent.id" class="entity-card">
                <div class="entity-card-head">
                  <strong>{{ ent.name }}</strong>
                  <div class="aqa-toolbar-group">
                    <span class="aqa-pill aqa-pill--info">{{ ent.modelSide }}</span>
                    <span class="aqa-pill aqa-pill--neutral">{{ getSourceTypeLabel(ent.sourceType) }}</span>
                  </div>
                </div>
                <p class="entity-desc">{{ ent.description || '自动提取的领域实体模型' }}</p>
                <div v-if="ent.invariantsJson && ent.invariantsJson.length > 0" class="entity-sub">
                  <span class="sub-label">核心不变量 ({{ ent.invariantsJson.length }})</span>
                  <ul class="inv-list">
                    <li v-for="(inv, idx) in ent.invariantsJson" :key="idx">
                      {{ typeof inv === 'string' ? inv : safeJsonStringify(inv, 0) }}
                    </li>
                  </ul>
                </div>
                <div v-if="ent.schemaJson" class="entity-sub">
                  <span class="sub-label">字段结构 (Schema)</span>
                  <pre class="aqa-code-block-light">{{ safeJsonStringify(ent.schemaJson) }}</pre>
                </div>
              </div>
            </div>
            <el-empty v-else description="暂无业务实体模型，请先触发全量项目分析" />
          </el-tab-pane>

          <!-- Tab 3: State Machines -->
          <el-tab-pane :label="`状态机模型 (${models.stateMachines.length})`" name="stateMachines">
            <div v-if="models.stateMachines.length > 0" class="sm-list">
              <div v-for="sm in models.stateMachines" :key="sm.id" class="sm-card">
                <div class="entity-card-head">
                  <div>
                    <strong>{{ sm.name }}</strong>
                    <span class="mono-text sm-init">初始状态: {{ sm.initialState }}</span>
                  </div>
                  <span class="aqa-pill aqa-pill--info">{{ sm.modelSide }}</span>
                </div>
                <p class="entity-desc">{{ sm.description || '业务状态流转约束模型' }}</p>
                <div class="aqa-grid-2">
                  <EChartBox :option="buildStateMachineOption(sm)" height="260px" />
                  <pre class="aqa-code-block-light">{{ safeJsonStringify(sm.transitionsJson) }}</pre>
                </div>
              </div>
            </div>
            <el-empty v-else description="暂无状态机模型" />
          </el-tab-pane>

          <!-- Tab 4: Permission Policies -->
          <el-tab-pane :label="`权限策略 (${models.permissionPolicies.length})`" name="permissions">
            <el-table :data="models.permissionPolicies" stripe style="width: 100%">
              <el-table-column prop="name" label="策略名称" min-width="180" />
              <el-table-column prop="role" label="主体角色" width="140">
                <template #default="{ row }">
                  <span class="aqa-pill aqa-pill--purple">{{ row.role }}</span>
                </template>
              </el-table-column>
              <el-table-column prop="resource" label="受控资源" min-width="190">
                <template #default="{ row }">
                  <span class="mono-text">{{ row.resource }}</span>
                </template>
              </el-table-column>
              <el-table-column label="操作集合" min-width="180">
                <template #default="{ row }">
                  <div class="action-tags">
                    <el-tag
                      v-for="act in formatActions(row.actionsJson)"
                      :key="act"
                      size="small"
                      effect="plain"
                    >
                      {{ act }}
                    </el-tag>
                  </div>
                </template>
              </el-table-column>
              <el-table-column label="效果" width="100">
                <template #default="{ row }">
                  <span
                    class="aqa-pill"
                    :class="row.effect === 'DENY' ? 'aqa-pill--danger' : 'aqa-pill--success'"
                  >
                    {{ row.effect }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="多租户隔离" width="120">
                <template #default="{ row }">
                  <span class="aqa-pill" :class="row.tenantScoped ? 'aqa-pill--info' : 'aqa-pill--neutral'">
                    <el-icon v-if="row.tenantScoped" :size="12"><Lock /></el-icon>
                    {{ row.tenantScoped ? '租户隔离' : '全局' }}
                  </span>
                </template>
              </el-table-column>
            </el-table>
          </el-tab-pane>

          <!-- Tab 5: Features & Actions -->
          <el-tab-pane :label="`功能与动作 (${models.features.length})`" name="features">
            <el-table :data="models.features" stripe style="width: 100%">
              <el-table-column prop="name" label="功能名称" min-width="170" />
              <el-table-column label="Slug" width="160">
                <template #default="{ row }">
                  <span class="mono-text">{{ row.slug }}</span>
                </template>
              </el-table-column>
              <el-table-column label="重要度" width="90">
                <template #default="{ row }">
                  <span class="aqa-pill aqa-pill--info">{{ row.criticality }}</span>
                </template>
              </el-table-column>
              <el-table-column label="风险分" width="90">
                <template #default="{ row }">
                  <span class="tabular-nums">{{ formatScore(row.riskScore) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="路由数 / API 数" width="130">
                <template #default="{ row }">
                  <span class="tabular-nums">
                    {{ row.routesJson?.length ?? 0 }} 页 / {{ row.endpointsJson?.length ?? 0 }} 接口
                  </span>
                </template>
              </el-table-column>
              <el-table-column prop="description" label="描述" min-width="220" show-overflow-tooltip />
            </el-table>
          </el-tab-pane>
        </el-tabs>
      </div>
    </template>

    <!-- Expected Model vs Actual Model Diff Drawer -->
    <el-drawer
      v-model="diffDrawerOpen"
      title="Expected Model vs Actual Model 双轨规则比对"
      size="760px"
    >
      <div v-if="selectedRule" class="diff-drawer-body">
        <div class="diff-banner">
          <div class="diff-banner-left">
            <span class="mono-text">{{ selectedRule.code }}</span>
            <strong>{{ selectedRule.name }}</strong>
            <span class="aqa-pill" :class="getDriftBadge(selectedRule.driftStatus).pillClass">
              {{ getDriftBadge(selectedRule.driftStatus).label }}
            </span>
          </div>
          <el-button
            type="success"
            :icon="DocumentChecked"
            :loading="approvingId === selectedRule.id"
            :disabled="selectedRule.approvalStatus === 'APPROVED'"
            @click="handleApproveRule(selectedRule)"
          >
            {{ selectedRule.approvalStatus === 'APPROVED' ? '已审批确认' : '审批确认规则' }}
          </el-button>
        </div>

        <div class="aqa-grid-2">
          <!-- Expected Side -->
          <div class="diff-col">
            <div class="diff-col-header">
              <span class="aqa-pill aqa-pill--info">EXPECTED 预期规格模型</span>
              <span v-if="diffPair.expected" class="tabular-nums text-muted">
                v{{ diffPair.expected.version }} · {{ getSourceTypeLabel(diffPair.expected.sourceType) }}
              </span>
            </div>
            <template v-if="diffPair.expected">
              <p class="diff-text">{{ diffPair.expected.description || '无描述' }}</p>
              <div class="diff-sub-label">规则表达式 / 口径约束</div>
              <pre class="aqa-code-block-light">{{ diffPair.expected.expression || '未定义表达式' }}</pre>
              <div class="diff-sub-label">溯源元数据</div>
              <pre class="aqa-code-block-light">{{ safeJsonStringify(diffPair.expected.metadataJson || {}) }}</pre>
            </template>
            <el-empty v-else :image-size="56" description="预期模型侧缺失对应文档规则" />
          </div>

          <!-- Actual Side -->
          <div class="diff-col">
            <div class="diff-col-header">
              <span class="aqa-pill aqa-pill--purple">ACTUAL 实际实现模型</span>
              <span v-if="diffPair.actual" class="tabular-nums text-muted">
                v{{ diffPair.actual.version }} · {{ getSourceTypeLabel(diffPair.actual.sourceType) }}
              </span>
            </div>
            <template v-if="diffPair.actual">
              <p class="diff-text">{{ diffPair.actual.description || '无描述' }}</p>
              <div class="diff-sub-label">代码 / 数据库提取约束</div>
              <pre class="aqa-code-block-light">{{ diffPair.actual.expression || '未定义表达式' }}</pre>
              <div class="diff-sub-label">扫描证据元数据</div>
              <pre class="aqa-code-block-light">{{ safeJsonStringify(diffPair.actual.metadataJson || {}) }}</pre>
            </template>
            <el-empty v-else :image-size="56" description="实际代码/视图侧未发现对应实现（可能存在偏差或已下线）" />
          </div>
        </div>
      </div>
    </el-drawer>
  </div>
</template>

<style scoped>
/* -------------------------------------------------------------------------- */
/* 1. 规则筛选栏与实体/状态机卡片网格样式                                         */
/* -------------------------------------------------------------------------- */

/* 规则偏差语义着色 */
.text-danger {
  color: var(--aqa-danger);
}

.text-success {
  color: var(--aqa-success);
}

.text-muted {
  color: var(--aqa-ink-muted);
  font-size: 12px;
}

/* 多维检索工具栏 */
.rule-filter-bar {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 14px;
}

/* 业务实体卡片自适应多列网格 */
.entity-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(360px, 1fr));
  gap: 14px;
}

/* 实体与状态机模型通用卡片表面 */
.entity-card,
.sm-card {
  border: 1px solid var(--aqa-border);
  border-radius: var(--aqa-radius-md);
  padding: 14px 16px;
  background: var(--aqa-bg-subtle);
  display: flex;
  flex-direction: column;
  gap: 10px;
}

/* 状态机卡片垂直排列容器 */
.sm-list {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.entity-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.sm-init {
  margin-left: 10px;
  color: var(--aqa-ink-muted);
}

.entity-desc {
  margin: 0;
  font-size: 13px;
  color: var(--aqa-ink-secondary);
}

.entity-sub {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.sub-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--aqa-ink-muted);
}

/* 实体不变量约束条目列表 */
.inv-list {
  margin: 0;
  padding-left: 18px;
  font-size: 12px;
  color: var(--aqa-ink-secondary);
}

/* 权限动作标签流式容器 */
.action-tags {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}

/* -------------------------------------------------------------------------- */
/* 2. Expected vs Actual 双轨对比抽屉样式                                        */
/* -------------------------------------------------------------------------- */

/* 抽屉整体垂直流 */
.diff-drawer-body {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

/* 顶部规则编码、偏差状态与人工审批操作条 */
.diff-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 14px;
  background: var(--aqa-bg-subtle);
  border: 1px solid var(--aqa-border);
  border-radius: var(--aqa-radius-sm);
  flex-wrap: wrap;
}

.diff-banner-left {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

/* 左右单侧规则模型对比列 */
.diff-col {
  border: 1px solid var(--aqa-border);
  border-radius: var(--aqa-radius-md);
  padding: 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  background: var(--aqa-bg-surface);
}

.diff-col-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.diff-text {
  margin: 0;
  font-size: 13px;
  color: var(--aqa-ink-secondary);
}

.diff-sub-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--aqa-ink-muted);
}
</style>

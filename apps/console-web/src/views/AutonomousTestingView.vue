<script setup lang="ts">
/**
 * @fileoverview 自主测试调度与多角色探索指令台视图 (Module 6: Autonomous Testing Command Center)
 * Natural-Language QA Supervisor & Multi-Persona Autonomous Exploration Launcher View.
 *
 * 核心能力：
 * 1. 自然语言任务指令台 + 快捷业务测试模板（支持从覆盖盲区与风险热点页带参跳入）；
 * 2. 5 大结构化执行模式选择（全量 / Diff 变更影响 / 深度自主探索 / 变异自评 / 发布前门禁）；
 * 3. 8 大自主探索角色多选矩阵与 9 大测试生成策略组合；
 * 4. 预算熔断控制（最大时长、最大探索步数、Token 上限、探索算法与并发度）及一键发起跳转到实时执行监控。
 */

import { computed, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { ElMessage } from 'element-plus';
import {
  Compass,
  Cpu,
  DataAnalysis,
  Finished,
  Promotion,
  Refresh,
  Setting,
  UserFilled,
  VideoPlay,
} from '@element-plus/icons-vue';
import type { Component } from 'vue';
import { api } from '@/api/client';
import { useProjectStore } from '@/stores/project';
import EmptyProjectBanner from '@/components/EmptyProjectBanner.vue';
import type { ExplorationPersona, RunMode, TestRunItem } from '@/types/domain';
import {
  formatDateTime,
  getRunModeLabel,
  getRunStatusMeta,
  PERSONA_DEFINITIONS,
  STRATEGY_OPTIONS,
} from '@/utils/format';

// -----------------------------------------------------------------------------
// 1. Execution Mode Cards & Quick Prompt Templates (执行模式定义与快捷指令模板)
// -----------------------------------------------------------------------------

/** 执行模式卡片元数据 */
interface ModeCardDef {
  mode: RunMode;
  title: string;
  cliHint: string;
  desc: string;
  icon: Component;
}

/** 5 大核心自主测试执行模式（与 `aqa` CLI 子命令一一对应） */
const MODE_CARDS: ModeCardDef[] = [
  {
    mode: 'FULL',
    title: '全量测试',
    cliHint: 'aqa test --full',
    desc: '按 9 大策略生成并执行全量 UI/API/DB/业务规则回归套件',
    icon: VideoPlay,
  },
  {
    mode: 'CHANGE_IMPACT',
    title: '变更 Diff 测试',
    cliHint: 'aqa test --diff',
    desc: '结合 Git Diff 与知识图谱 BFS 影响域精准验证受影响链路',
    icon: Promotion,
  },
  {
    mode: 'EXPLORATORY',
    title: '深度自主探索',
    cliHint: 'aqa explore --deep',
    desc: '驱动多角色探索 Agent 自动遍历状态空间并捕获未知异常',
    icon: Compass,
  },
  {
    mode: 'MUTATION',
    title: '变异自评',
    cliHint: 'aqa mutation',
    desc: '注入业务语义变异体，评估现有测试套件杀伤率与盲区',
    icon: DataAnalysis,
  },
  {
    mode: 'PR_GATE',
    title: '发布前评估',
    cliHint: 'aqa release-check',
    desc: '运行核心门禁用例并输出 ALLOW / WARN / BLOCK 发布裁决',
    icon: Finished,
  },
];

/** 面向企业经营分析与权限隔离场景的常用自然语言测试指令模板 */
const QUICK_PROMPTS = [
  '对当前经营分析平台进行深度功能与权限隔离测试，重点校验跨租户零泄露与财务口径一致性',
  '针对最近代码变更影响域执行精准回归与 API 契约边界探测',
  '启动多角色自主探索，重点排查未授权路由、控制台报错与并发重复提交竞态',
  '执行发布前全链路质量评估，验证核心业务规则偏差与 P0 回归用例',
];

// -----------------------------------------------------------------------------
// 2. Reactive State: Prompt, Mode, Personas & Budget Circuit Breakers
//    (指令输入、模式选择、8 大探索角色与预算熔断参数状态)
// -----------------------------------------------------------------------------

const route = useRoute();
const router = useRouter();
const projectStore = useProjectStore();

const prompt = ref('');
const selectedMode = ref<RunMode>('EXPLORATORY');
const selectedPersonas = ref<ExplorationPersona[]>([
  'FIRST_TIME_USER',
  'POWER_USER',
  'SECURITY_TESTER',
  'TENANT_BOUNDARY_PROBE',
]);
const selectedStrategies = ref<string[]>([
  'EQUIVALENCE_BOUNDARY',
  'STATE_TRANSITION',
  'SECURITY_ABUSE',
  'WORKFLOW_JOURNEY',
]);
const explorationStrategy = ref('COVERAGE_GUIDED');
const diffBaseRef = ref('HEAD~1');

/** 预算熔断控制参数（防止探索失控或超额消耗 Token） */
const maxDurationMin = ref(10);
const maxSteps = ref(60);
const maxTokens = ref(120000);
const maxConcurrency = ref(3);

const launching = ref(false);
const recentRuns = ref<TestRunItem[]>([]);
const loadingRuns = ref(false);

// -----------------------------------------------------------------------------
// 3. Persona Toggles, Launch Handler & Recent Runs Loader
//    (探索角色切换、任务下发与近期批次拉取)
// -----------------------------------------------------------------------------

const selectedModeDef = computed(
  () => MODE_CARDS.find((m) => m.mode === selectedMode.value) ?? MODE_CARDS[0]
);

/** 切换单个自主探索角色的选中状态 */
function togglePersona(id: ExplorationPersona) {
  const idx = selectedPersonas.value.indexOf(id);
  if (idx >= 0) {
    selectedPersonas.value.splice(idx, 1);
  } else {
    selectedPersonas.value.push(id);
  }
}

/** 全选全部 8 大自主探索角色 */
function selectAllPersonas() {
  selectedPersonas.value = PERSONA_DEFINITIONS.map((p) => p.id);
}

/** 清空已选探索角色 */
function clearPersonas() {
  selectedPersonas.value = [];
}

/**
 * 提交自主测试任务 (`POST /api/v1/projects/:id/test-runs`) 并自动跳转至实时执行中心跟踪 SSE 日志流。
 * Dispatches an autonomous test run with persona, strategy, and budget guardrails, then opens live monitoring.
 */
async function launchAutonomousRun() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) {
    ElMessage.warning('请先选择一个接入项目');
    return;
  }
  launching.value = true;
  try {
    const modeToSend: RunMode =
      prompt.value.trim() && selectedMode.value === 'FULL' ? 'FULL' : selectedMode.value;
    const payload: Record<string, unknown> = {
      mode: modeToSend,
      prompt: prompt.value.trim() || undefined,
      personas: selectedPersonas.value,
      strategies: selectedStrategies.value,
      explorationStrategy: explorationStrategy.value,
      diffBaseRef: selectedMode.value === 'CHANGE_IMPACT' ? diffBaseRef.value.trim() || undefined : undefined,
      budget: {
        maxDurationMs: maxDurationMin.value * 60 * 1000,
        maxDurationSec: maxDurationMin.value * 60,
        maxSteps: maxSteps.value,
        maxTokens: maxTokens.value,
        maxConcurrency: maxConcurrency.value,
      },
    };
    const run = await api.createTestRun(projectId, payload);
    ElMessage.success(`自主测试任务已启动（批次 ${run.id.slice(0, 12)}）`);
    await router.push({ path: '/executions', query: { runId: run.id } });
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '启动自主测试任务失败');
  } finally {
    launching.value = false;
  }
}

/** 加载最近 6 次测试批次供快速回溯 */
async function loadRecentRuns() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) {
    recentRuns.value = [];
    return;
  }
  loadingRuns.value = true;
  try {
    const list = await api.listTestRuns(projectId);
    recentRuns.value = list.slice(0, 6);
  } catch {
    recentRuns.value = [];
  } finally {
    loadingRuns.value = false;
  }
}

watch(
  () => route.query.prompt,
  (qPrompt) => {
    if (typeof qPrompt === 'string' && qPrompt.trim()) {
      prompt.value = qPrompt;
    }
  },
  { immediate: true }
);

watch(
  () => projectStore.currentProjectId,
  () => {
    void loadRecentRuns();
  },
  { immediate: true }
);
</script>

<template>
  <div class="aqa-page">
    <div class="aqa-page-header">
      <div>
        <h1 class="aqa-page-title">自主测试中心</h1>
        <p class="aqa-page-subtitle">
          通过自然语言任务指令或结构化测试模式调度多 Agent 与 8 大探索角色执行自主测试
        </p>
      </div>
      <div class="aqa-toolbar-group">
        <el-button :icon="Refresh" :loading="loadingRuns" @click="loadRecentRuns">
          刷新历史
        </el-button>
      </div>
    </div>

    <EmptyProjectBanner v-if="!projectStore.currentProjectId" />

    <template v-else>
      <!-- Natural Language Command Bar -->
      <div class="aqa-card prompt-card">
        <div class="aqa-card-header">
          <h2 class="aqa-card-title">
            <el-icon :size="17" color="#2563eb"><Cpu /></el-icon>
            自然语言任务指令台 (QA Supervisor)
          </h2>
          <span class="aqa-pill aqa-pill--info mono-text">{{ selectedModeDef.cliHint }}</span>
        </div>

        <el-input
          v-model="prompt"
          type="textarea"
          :rows="3"
          placeholder="对当前经营分析平台进行深度功能与权限隔离测试..."
        />

        <div class="quick-prompts">
          <span class="quick-label">快捷模板：</span>
          <button
            v-for="item in QUICK_PROMPTS"
            :key="item"
            type="button"
            class="quick-chip"
            @click="prompt = item"
          >
            {{ item }}
          </button>
        </div>
      </div>

      <!-- Structured Run Mode Cards -->
      <div class="aqa-card">
        <div class="aqa-card-header">
          <h2 class="aqa-card-title">选择测试执行模式</h2>
        </div>

        <div class="mode-grid">
          <button
            v-for="card in MODE_CARDS"
            :key="card.mode"
            type="button"
            class="mode-card"
            :class="{ 'is-active': selectedMode === card.mode }"
            @click="selectedMode = card.mode"
          >
            <div class="mode-card-head">
              <el-icon :size="18" class="mode-icon">
                <component :is="card.icon" />
              </el-icon>
              <strong>{{ card.title }}</strong>
            </div>
            <span class="mono-text mode-cli">{{ card.cliHint }}</span>
            <p class="mode-desc">{{ card.desc }}</p>
          </button>
        </div>

        <div v-if="selectedMode === 'CHANGE_IMPACT'" class="diff-ref-row">
          <span class="budget-label">Git 对比基线 (baseRef)：</span>
          <el-input v-model="diffBaseRef" style="width: 220px" placeholder="HEAD~1 / main" />
        </div>
      </div>

      <!-- 8 Exploration Personas Selector -->
      <div class="aqa-card">
        <div class="aqa-card-header">
          <h2 class="aqa-card-title">
            <el-icon :size="16" color="#2563eb"><UserFilled /></el-icon>
            8 大自主探索角色 (Exploration Personas)
          </h2>
          <div class="aqa-toolbar-group">
            <span class="tabular-nums text-muted">已选 {{ selectedPersonas.length }} / 8</span>
            <el-button size="small" text type="primary" @click="selectAllPersonas">全选</el-button>
            <el-button size="small" text @click="clearPersonas">清空</el-button>
          </div>
        </div>

        <div class="persona-grid">
          <button
            v-for="p in PERSONA_DEFINITIONS"
            :key="p.id"
            type="button"
            class="persona-card"
            :class="{ 'is-selected': selectedPersonas.includes(p.id) }"
            @click="togglePersona(p.id)"
          >
            <div class="persona-head">
              <strong>{{ p.name }}</strong>
              <span class="mono-text persona-id">{{ p.id }}</span>
            </div>
            <p class="persona-desc">{{ p.desc }}</p>
          </button>
        </div>
      </div>

      <!-- Budget & Strategy Controls + Launch -->
      <div class="aqa-card">
        <div class="aqa-card-header">
          <h2 class="aqa-card-title">
            <el-icon :size="16" color="#2563eb"><Setting /></el-icon>
            预算熔断与策略控制
          </h2>
        </div>

        <div class="budget-grid">
          <div class="budget-item">
            <div class="budget-top">
              <span class="budget-label">最大执行时长</span>
              <strong class="tabular-nums">{{ maxDurationMin }} 分钟</strong>
            </div>
            <el-slider v-model="maxDurationMin" :min="1" :max="60" :step="1" />
          </div>

          <div class="budget-item">
            <div class="budget-top">
              <span class="budget-label">最大探索步数 (maxSteps)</span>
              <strong class="tabular-nums">{{ maxSteps }} 步</strong>
            </div>
            <el-slider v-model="maxSteps" :min="5" :max="300" :step="5" />
          </div>

          <div class="budget-item">
            <div class="budget-top">
              <span class="budget-label">Token 预算上限</span>
              <strong class="tabular-nums">{{ maxTokens.toLocaleString() }}</strong>
            </div>
            <el-slider v-model="maxTokens" :min="10000" :max="500000" :step="10000" />
          </div>

          <div class="budget-item">
            <div class="budget-top">
              <span class="budget-label">探索算法 & 并发度</span>
            </div>
            <div class="inline-controls">
              <el-select v-model="explorationStrategy" style="flex: 1">
                <el-option label="覆盖引导 (COVERAGE_GUIDED)" value="COVERAGE_GUIDED" />
                <el-option label="风险引导 (RISK_GUIDED)" value="RISK_GUIDED" />
                <el-option label="广度优先 (BFS)" value="BFS" />
                <el-option label="深度优先 (DFS)" value="DFS" />
                <el-option label="束搜索 (BEAM_SEARCH)" value="BEAM_SEARCH" />
              </el-select>
              <el-input-number v-model="maxConcurrency" :min="1" :max="8" style="width: 110px" />
            </div>
          </div>
        </div>

        <div class="strategy-row">
          <span class="budget-label">启用的测试生成策略：</span>
          <el-select
            v-model="selectedStrategies"
            multiple
            collapse-tags
            collapse-tags-tooltip
            style="width: 420px"
          >
            <el-option
              v-for="s in STRATEGY_OPTIONS"
              :key="s.value"
              :label="s.label"
              :value="s.value"
            />
          </el-select>
        </div>

        <div class="launch-footer">
          <div class="launch-summary tabular-nums">
            模式：<strong>{{ selectedModeDef.title }}</strong> · 角色：<strong>{{ selectedPersonas.length }}</strong> ·
            时限：<strong>{{ maxDurationMin }}m</strong> · 步数上限：<strong>{{ maxSteps }}</strong>
          </div>
          <el-button
            type="primary"
            size="large"
            :icon="VideoPlay"
            :loading="launching"
            @click="launchAutonomousRun"
          >
            启动自主测试任务
          </el-button>
        </div>
      </div>

      <!-- Recent Runs Quick List -->
      <div v-if="recentRuns.length > 0" class="aqa-card">
        <div class="aqa-card-header">
          <h2 class="aqa-card-title">最近发起的测试批次</h2>
          <el-button link type="primary" @click="router.push('/executions')">
            查看全部执行
          </el-button>
        </div>
        <el-table :data="recentRuns" size="small" stripe>
          <el-table-column label="批次 ID" width="160">
            <template #default="{ row }"><span class="mono-text">{{ row.id.slice(0, 14) }}</span></template>
          </el-table-column>
          <el-table-column label="模式" width="130">
            <template #default="{ row }">{{ getRunModeLabel(row.mode) }}</template>
          </el-table-column>
          <el-table-column label="状态" width="110">
            <template #default="{ row }">
              <span class="aqa-pill" :class="getRunStatusMeta(row.status).pillClass">
                {{ getRunStatusMeta(row.status).label }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="任务指令" min-width="240" show-overflow-tooltip>
            <template #default="{ row }">{{ row.prompt || '-' }}</template>
          </el-table-column>
          <el-table-column label="时间" width="170">
            <template #default="{ row }">
              <span class="tabular-nums">{{ formatDateTime(row.createdAt) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="操作" width="100" fixed="right">
            <template #default="{ row }">
              <el-button
                link
                type="primary"
                @click="router.push({ path: '/executions', query: { runId: row.id } })"
              >
                实时监控
              </el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </template>
  </div>
</template>

<style scoped>
/* -------------------------------------------------------------------------- */
/* 1. 自然语言指令区与模式卡片网格样式                                           */
/* -------------------------------------------------------------------------- */

.text-muted {
  color: var(--aqa-ink-muted);
  font-size: 12px;
}

/* 快捷业务指令芯片流式栏 */
.quick-prompts {
  margin-top: 10px;
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.quick-label {
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

/* 快捷模板点击芯片按钮 */
.quick-chip {
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-subtle);
  color: var(--aqa-ink-secondary);
  font-size: 12px;
  cursor: pointer;
  transition: border-color 0.15s ease, background-color 0.15s ease;
}

.quick-chip:hover {
  border-color: var(--aqa-primary);
  background: var(--aqa-primary-soft);
  color: var(--aqa-primary);
}

/* 5 大执行模式自适应卡片网格 */
.mode-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
  gap: 12px;
}

.mode-card {
  text-align: left;
  padding: 14px;
  border-radius: var(--aqa-radius-md);
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-surface);
  cursor: pointer;
  display: flex;
  flex-direction: column;
  gap: 6px;
  transition: border-color 0.15s ease, box-shadow 0.15s ease, background-color 0.15s ease;
}

.mode-card:hover {
  border-color: var(--aqa-border-strong);
  background: var(--aqa-bg-subtle);
}

/* 选中模式卡片采用浅蓝底与细环高亮 */
.mode-card.is-active {
  border-color: var(--aqa-primary);
  background: var(--aqa-primary-soft);
  box-shadow: 0 0 0 1px rgba(37, 99, 235, 0.25);
}

.mode-card-head {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  color: var(--aqa-ink-primary);
}

.mode-icon {
  color: var(--aqa-primary);
}

.mode-cli {
  color: var(--aqa-ink-muted);
}

.mode-desc {
  margin: 0;
  font-size: 12px;
  color: var(--aqa-ink-secondary);
  line-height: 1.45;
}

/* Diff 模式基线分支输入行 */
.diff-ref-row {
  margin-top: 14px;
  display: flex;
  align-items: center;
  gap: 10px;
}

/* -------------------------------------------------------------------------- */
/* 2. 8 大探索角色卡片与预算熔断控制栏样式                                       */
/* -------------------------------------------------------------------------- */

/* 8 角色多选网格 */
.persona-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(250px, 1fr));
  gap: 10px;
}

.persona-card {
  text-align: left;
  padding: 12px;
  border-radius: 8px;
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-surface);
  cursor: pointer;
  display: flex;
  flex-direction: column;
  gap: 4px;
  transition: border-color 0.15s ease, background-color 0.15s ease;
}

.persona-card:hover {
  background: var(--aqa-bg-subtle);
}

.persona-card.is-selected {
  border-color: var(--aqa-primary);
  background: var(--aqa-primary-soft);
}

.persona-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  font-size: 13px;
  color: var(--aqa-ink-primary);
}

.persona-id {
  color: var(--aqa-ink-muted);
}

.persona-desc {
  margin: 0;
  font-size: 12px;
  color: var(--aqa-ink-secondary);
}

/* 预算滑块与并发参数四列自适应网格 */
.budget-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 18px;
}

.budget-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.budget-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 13px;
}

.budget-label {
  font-size: 13px;
  color: var(--aqa-ink-secondary);
  font-weight: 500;
}

.inline-controls {
  display: flex;
  gap: 8px;
  margin-top: 6px;
}

/* 测试策略多选下拉行 */
.strategy-row {
  margin-top: 14px;
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}

/* 底部摘要与主启动按钮栏 */
.launch-footer {
  margin-top: 18px;
  padding-top: 14px;
  border-top: 1px solid var(--aqa-border);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.launch-summary {
  font-size: 13px;
  color: var(--aqa-ink-secondary);
}
</style>

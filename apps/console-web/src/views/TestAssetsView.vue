<script setup lang="ts">
/**
 * @fileoverview 测试资产中心视图 (Module 5: Test Assets & Unified Test DSL Workbench)
 * Test Assets Management, Live DSL CRUD, SHA-256 Frozen Hash Compiler & Single-Case Dry-Run View.
 *
 * 核心能力：
 * 1. 用例目录检索与多策略/优先级/回归过滤；
 * 2. 在线新建 DSL 用例 (`POST /api/v1/projects/:id/test-cases`)、修改并重算冻结哈希 (`PUT /api/v1/test-cases/:caseId`) 与安全删除 (`DELETE /api/v1/test-cases/:caseId`)；
 * 3. YAML / JSON 双向同步编辑、Schema 校验 (`POST /api/v1/dsl/validate`) 与编译锁定 (`POST /api/v1/dsl/compile`)；
 * 4. 单条用例实时试跑 (`POST /api/v1/test-cases/:caseId/run`) 及结果抽屉（步骤耗时、6 态判定、8 层 Oracle 拆解与证据直链）。
 */

import { computed, reactive, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { ElMessage, ElMessageBox } from 'element-plus';
import { parse as parseYaml, stringify as stringifyYaml } from 'yaml';
import {
  Check,
  CopyDocument,
  Delete,
  DocumentAdd,
  Files,
  FolderChecked,
  Lock,
  MagicStick,
  Picture,
  Refresh,
  Search,
  Unlock,
  VideoPlay,
} from '@element-plus/icons-vue';
import { api } from '@/api/client';
import { useProjectStore } from '@/stores/project';
import EmptyProjectBanner from '@/components/EmptyProjectBanner.vue';
import type {
  DslCompileResult,
  DslValidateResult,
  SingleTestCaseRunResult,
  TestCaseItem,
} from '@/types/domain';
import {
  extractOracleSummary,
  formatDuration,
  getOracleLayerLabel,
  getStrategyLabel,
  getVerdictMeta,
  safeJsonStringify,
  STRATEGY_OPTIONS,
} from '@/utils/format';

// -----------------------------------------------------------------------------
// 1. Default Unified Test DSL Template (新建用例默认模板)
// -----------------------------------------------------------------------------

/** 新建 Unified Test DSL 用例的默认标准模板 */
function buildNewDslTemplate(codeHint: string, nameHint: string): string {
  return `id: "${codeHint}"
version: "1.0"
name: "${nameHint}"
strategy: "WORKFLOW_JOURNEY"
priority: "P0"
actors:
  - id: "admin"
    role: "ADMIN"
steps:
  - id: "step-1"
    action: "api.get"
    params:
      path: "/api/v1/health"
    saveAs: "healthResp"
assertions:
  - id: "assert-health-200"
    type: "equals"
    layer: "API"
    priority: "P0"
    target: "\${healthResp.status}"
    expected: 200
    hardFail: true
`;
}

// -----------------------------------------------------------------------------
// 2. Reactive State: Case Catalog, Editor CRUD & Live Dry-Run Drawer
//    (用例目录、DSL 编辑器 CRUD 状态与单条试跑抽屉)
// -----------------------------------------------------------------------------

const route = useRoute();
const router = useRouter();
const projectStore = useProjectStore();

const loading = ref(false);
const cases = ref<TestCaseItem[]>([]);
const selectedCaseId = ref<string>('');
/** 是否处于「新建 DSL 用例」模式 */
const createMode = ref(false);

/** 列表筛选条件 */
const keyword = ref('');
const strategyFilter = ref<string>('ALL');
const priorityFilter = ref<string>('ALL');
const regressionOnly = ref(false);

/** 右侧编辑器元数据与内容状态 */
const editorTab = ref<'yaml' | 'json' | 'compiled' | 'assertions'>('yaml');
const editorMeta = reactive({
  code: '',
  name: '',
  description: '',
});
const editorYaml = ref(buildNewDslTemplate('TC_CUSTOM_001', '核心接口健康检查验证'));
const editorJson = ref('');

/** 校验、编译、保存与删除加载态 */
const validating = ref(false);
const saving = ref(false);
const deleting = ref(false);
const validateResult = ref<DslValidateResult | null>(null);
const compileResult = ref<DslCompileResult | null>(null);

/** 批量自动生成测试用例弹窗状态 */
const generateDialogOpen = ref(false);
const generating = ref(false);
const generatePrompt = ref('');
const generateStrategies = ref<string[]>([
  'EQUIVALENCE_BOUNDARY',
  'STATE_TRANSITION',
  'SECURITY_ABUSE',
]);

/** 单条实时试跑状态与结果抽屉 */
const runningSingle = ref(false);
const dryRunDrawerOpen = ref(false);
const dryRunResult = ref<SingleTestCaseRunResult | null>(null);

// -----------------------------------------------------------------------------
// 3. Computed Derivations (过滤列表、冻结哈希校验与试跑 Oracle 拆解)
// -----------------------------------------------------------------------------

/** 满足策略、优先级、回归标记与关键词过滤的用例列表 */
const filteredCases = computed(() => {
  const kw = keyword.value.trim().toLowerCase();
  return cases.value.filter((tc) => {
    if (strategyFilter.value !== 'ALL') {
      const opt = STRATEGY_OPTIONS.find((s) => s.value === strategyFilter.value);
      const upper = (tc.strategy || '').toUpperCase();
      if (opt ? !opt.aliases.includes(upper) : upper !== strategyFilter.value) {
        return false;
      }
    }
    if (priorityFilter.value !== 'ALL' && tc.priority !== priorityFilter.value) {
      return false;
    }
    if (regressionOnly.value && !tc.isRegression) return false;
    if (kw) {
      const hay = `${tc.code} ${tc.name} ${tc.description ?? ''} ${(tc.tagsJson ?? []).join(' ')}`.toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });
});

/** 当前选中的已有用例对象（新建模式下为 `null`） */
const selectedCase = computed<TestCaseItem | null>(() => {
  if (createMode.value) return null;
  return cases.value.find((c) => c.id === selectedCaseId.value) ?? null;
});

/** 当前展示的 SHA-256 冻结期望哈希（优先展示最新编译产物） */
const activeFrozenHash = computed(() => {
  return compileResult.value?.frozenExpectationHash || selectedCase.value?.frozenExpectationHash || '';
});

/** 检测编辑器新编译的哈希是否相对已持久化版本发生了变更 */
const hashMatchesSaved = computed(() => {
  if (!compileResult.value?.frozenExpectationHash || !selectedCase.value?.frozenExpectationHash) {
    return null;
  }
  return compileResult.value.frozenExpectationHash === selectedCase.value.frozenExpectationHash;
});

/** 编译产物 JSON 展示文本 */
const compiledPlanDisplay = computed(() => {
  if (compileResult.value?.compiledPlan || compileResult.value?.plan) {
    return safeJsonStringify(compileResult.value.compiledPlan ?? compileResult.value.plan);
  }
  if (selectedCase.value?.compiledPlanJson) {
    return safeJsonStringify(selectedCase.value.compiledPlanJson);
  }
  return '点击「校验并编译 DSL」以生成可执行编译计划及 SHA-256 冻结期望摘要。';
});

/** 规范化单条试跑结果的 8 层 Oracle 汇总与断言清单 */
const dryRunOracle = computed(() => {
  const res = dryRunResult.value;
  if (!res) return extractOracleSummary(null);
  return extractOracleSummary(res.oracleSummary ?? res.execution?.oracleSummaryJson ?? null);
});

/** 单条试跑步骤执行列表（兼容顶层 `stepExecutions` 与 `execution.stepExecutions`） */
const dryRunSteps = computed(() => {
  const res = dryRunResult.value;
  if (!res) return [];
  if (Array.isArray(res.stepExecutions) && res.stepExecutions.length > 0) {
    return res.stepExecutions;
  }
  return res.execution?.stepExecutions ?? [];
});

/** 单条试跑证据 URL 列表 */
const dryRunEvidenceUrls = computed<string[]>(() => {
  const urls = new Set<string>();
  for (const u of dryRunResult.value?.evidenceUrls ?? []) {
    if (u) urls.add(u);
  }
  for (const ev of dryRunResult.value?.execution?.evidences ?? []) {
    urls.add(api.getEvidenceFileUrl(ev.id));
  }
  return Array.from(urls);
});

// -----------------------------------------------------------------------------
// 4. Editor Sync & CRUD Handlers (编辑器同步、校验编译、新建/保存/删除与单条试跑)
// -----------------------------------------------------------------------------

/**
 * 选中目录中的某条已有用例并填充编辑器与元信息表单。
 * Selects an existing test case and hydrates the YAML/JSON editor and metadata inputs.
 */
function selectCase(tc: TestCaseItem) {
  createMode.value = false;
  selectedCaseId.value = tc.id;
  editorMeta.code = tc.code;
  editorMeta.name = tc.name;
  editorMeta.description = tc.description ?? '';
  editorYaml.value = tc.dslYaml || stringifyYaml(tc.dslJson ?? {});
  editorJson.value = safeJsonStringify(tc.dslJson ?? {});
  validateResult.value = null;
  compileResult.value = null;
}

/**
 * 切换为「新建 DSL 用例」模式并生成唯一编码草稿。
 * Enters create mode with a fresh DSL template and unique case code suggestion.
 */
function enterCreateMode() {
  createMode.value = true;
  selectedCaseId.value = '';
  const seq = String(cases.value.length + 1).padStart(3, '0');
  const defaultCode = `TC_CUSTOM_${seq}`;
  const defaultName = `自定义验证用例 #${seq}`;
  editorMeta.code = defaultCode;
  editorMeta.name = defaultName;
  editorMeta.description = '';
  editorYaml.value = buildNewDslTemplate(defaultCode, defaultName);
  try {
    editorJson.value = safeJsonStringify(parseYaml(editorYaml.value));
  } catch {
    editorJson.value = '{}';
  }
  editorTab.value = 'yaml';
  validateResult.value = null;
  compileResult.value = null;
}

/** 将 YAML 编辑器内容解析并同步到 JSON 视图 */
function syncYamlToJson() {
  try {
    const parsed = parseYaml(editorYaml.value);
    editorJson.value = safeJsonStringify(parsed);
  } catch {
    // 语法错误交由后端 DSL Validator 输出精确行列提示
  }
}

/** 将 JSON 视图内容反序列化回 YAML 编辑器 */
function syncJsonToYaml() {
  try {
    const parsed = JSON.parse(editorJson.value);
    editorYaml.value = stringifyYaml(parsed);
  } catch (err: unknown) {
    ElMessage.warning(err instanceof Error ? `JSON 格式有误: ${err.message}` : 'JSON 格式有误');
  }
}

/**
 * 从当前激活的编辑器标签提取最新 YAML 文本（若在 JSON 标签则先转换回 YAML）。
 * Resolves the latest YAML text from whichever editor tab is active.
 */
function resolveCurrentYaml(): { dslYaml: string; parsedObj?: unknown } {
  if (editorTab.value === 'json') {
    const parsedObj = JSON.parse(editorJson.value);
    const dslYaml = stringifyYaml(parsedObj);
    editorYaml.value = dslYaml;
    return { dslYaml, parsedObj };
  }
  let parsedObj: unknown;
  try {
    parsedObj = parseYaml(editorYaml.value);
    editorJson.value = safeJsonStringify(parsedObj);
  } catch {
    parsedObj = undefined;
  }
  return { dslYaml: editorYaml.value, parsedObj };
}

/**
 * 在线校验并编译当前编辑器中的 DSL，展示 SHA-256 冻结期望摘要。
 * Validates and compiles the current DSL buffer via `/api/v1/dsl/{validate,compile}`.
 */
async function handleValidateAndCompile() {
  validating.value = true;
  validateResult.value = null;
  compileResult.value = null;
  try {
    const { dslYaml, parsedObj } = resolveCurrentYaml();
    const payload = { dslYaml, dsl: parsedObj, content: dslYaml };

    const valRes = await api.validateDsl(payload);
    validateResult.value = valRes;
    if (!valRes.valid) {
      ElMessage.warning('DSL 校验未通过，请查看错误明细');
      return;
    }

    const compRes = await api.compileDsl(payload);
    compileResult.value = compRes;
    ElMessage.success('DSL 校验与编译成功，已计算 SHA-256 冻结期望哈希');
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : 'DSL 校验或编译失败';
    validateResult.value = { valid: false, errors: [msg] };
    ElMessage.error(msg);
  } finally {
    validating.value = false;
  }
}

/**
 * 保存新建用例 (`POST /api/v1/projects/:id/test-cases`) 或保存已有用例修改 (`PUT /api/v1/test-cases/:caseId`)。
 * Persists a newly authored DSL test case or updates an existing test case with bumped version & frozen hash.
 */
async function handleSaveCase() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) return;
  saving.value = true;
  try {
    const { dslYaml } = resolveCurrentYaml();
    if (!dslYaml.trim()) {
      throw new Error('DSL YAML 内容不能为空');
    }

    if (createMode.value || !selectedCase.value) {
      const created = await api.createTestCase(projectId, {
        dslYaml,
        code: editorMeta.code.trim() || undefined,
        name: editorMeta.name.trim() || undefined,
        description: editorMeta.description.trim() || undefined,
      });
      ElMessage.success(`新建 DSL 用例成功：${created.code}（SHA-256 已冻结）`);
      await loadTestCases(created.id);
    } else {
      const updated = await api.updateTestCase(selectedCase.value.id, {
        dslYaml,
        name: editorMeta.name.trim() || undefined,
        description: editorMeta.description.trim() || undefined,
      });
      ElMessage.success(
        `用例修改已保存：${updated.code} 升级至 v${updated.version}，冻结哈希已更新`
      );
      await loadTestCases(updated.id);
    }
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '保存 DSL 用例失败');
  } finally {
    saving.value = false;
  }
}

/**
 * 确认后安全删除当前选中的测试用例 (`DELETE /api/v1/test-cases/:caseId`)。
 * Prompts for confirmation and deletes the currently selected test case.
 */
async function handleDeleteCase() {
  const target = selectedCase.value;
  if (!target) return;
  try {
    await ElMessageBox.confirm(
      `确认删除测试用例「${target.code} · ${target.name}」吗？关联的冻结断言将一并移除且不可撤销。`,
      '删除测试用例确认',
      {
        confirmButtonText: '确认删除',
        cancelButtonText: '取消',
        type: 'warning',
      }
    );
  } catch {
    return;
  }

  deleting.value = true;
  try {
    await api.deleteTestCase(target.id);
    ElMessage.success(`用例「${target.code}」已删除`);
    selectedCaseId.value = '';
    await loadTestCases();
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '删除测试用例失败');
  } finally {
    deleting.value = false;
  }
}

/**
 * 实时单条试跑当前选中用例 (`POST /api/v1/test-cases/:caseId/run`) 并打开 8 层 Oracle 结果抽屉。
 * Executes the selected test case live and displays step telemetry & 8-layer Oracle breakdown.
 */
async function handleRunSingleCase() {
  const target = selectedCase.value;
  if (!target) {
    ElMessage.warning('请先保存新建用例后再执行单条试跑');
    return;
  }
  runningSingle.value = true;
  dryRunResult.value = null;
  dryRunDrawerOpen.value = true;
  try {
    const res = await api.runTestCase(target.id);
    dryRunResult.value = res;
    ElMessage.success(`单条试跑完成：判定 ${res.verdict}`);
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '单条用例实时试跑失败');
    dryRunDrawerOpen.value = false;
  } finally {
    runningSingle.value = false;
  }
}

/** 触发后端按 9 大策略批量生成测试用例 */
async function handleGenerateCases() {
  const projectId = projectStore.currentProjectId;
  if (!projectId) return;
  generating.value = true;
  try {
    await api.generateTestCases(projectId, {
      strategies: generateStrategies.value,
      prompt: generatePrompt.value.trim() || undefined,
    });
    ElMessage.success('测试用例生成完成');
    generateDialogOpen.value = false;
    await loadTestCases();
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '生成测试用例失败');
  } finally {
    generating.value = false;
  }
}

/** 复制冻结哈希或代码内容到剪贴板 */
async function copyText(text: string) {
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    ElMessage.success('已复制到剪贴板');
  } catch {
    ElMessage.info('请手动复制');
  }
}

/** 判断证据 URL 是否为可预览图片 */
function isImageUrl(url: string): boolean {
  return /\.(png|jpe?g|webp|gif)(\?|$)/i.test(url) || url.includes('/evidences/');
}

/**
 * 加载项目测试用例目录并自动定位目标用例（支持路由 query `caseId` 或指定 `preferredCaseId`）。
 * Loads project test cases and activates either the preferred case, query case, or first case.
 */
async function loadTestCases(preferredCaseId?: string) {
  const projectId = projectStore.currentProjectId;
  if (!projectId) {
    cases.value = [];
    return;
  }
  loading.value = true;
  try {
    cases.value = await api.listTestCases(projectId);
    const queryCaseId = typeof route.query.caseId === 'string' ? route.query.caseId : '';
    const target =
      (preferredCaseId && cases.value.find((c) => c.id === preferredCaseId)) ||
      (queryCaseId && cases.value.find((c) => c.id === queryCaseId)) ||
      cases.value.find((c) => c.id === selectedCaseId.value) ||
      cases.value[0];
    if (target) {
      selectCase(target);
    } else {
      enterCreateMode();
    }
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '加载测试资产失败');
  } finally {
    loading.value = false;
  }
}

// 监听项目切换与路由参数变化并重载用例目录
watch(
  () => [projectStore.currentProjectId, route.query.caseId],
  () => {
    void loadTestCases();
  },
  { immediate: true }
);
</script>

<template>
  <div class="aqa-page">
    <!-- 页面标题栏：新建 DSL 用例 / 自动生成 / 刷新 -->
    <div class="aqa-page-header">
      <div>
        <h1 class="aqa-page-title">测试资产中心</h1>
        <p class="aqa-page-subtitle">
          管理 9 大测试生成策略产出的 Unified Test DSL 用例、在线增删改编译、SHA-256 冻结期望校验与单条实时试跑
        </p>
      </div>
      <div class="aqa-toolbar-group">
        <el-button :icon="DocumentAdd" @click="enterCreateMode">
          新建 DSL 用例
        </el-button>
        <el-button type="primary" :icon="MagicStick" @click="generateDialogOpen = true">
          生成测试用例
        </el-button>
        <el-button :icon="Refresh" :loading="loading" @click="loadTestCases()">
          刷新
        </el-button>
      </div>
    </div>

    <EmptyProjectBanner v-if="!projectStore.currentProjectId" />

    <template v-else>
      <!-- 多维筛选工具栏 -->
      <div class="aqa-card filter-card">
        <div class="aqa-toolbar">
          <div class="aqa-toolbar-group">
            <el-input
              v-model="keyword"
              placeholder="搜索用例编码、名称或标签..."
              :prefix-icon="Search"
              style="width: 240px"
              clearable
            />
            <el-select v-model="strategyFilter" style="width: 190px">
              <el-option label="全部 9 类生成策略" value="ALL" />
              <el-option
                v-for="s in STRATEGY_OPTIONS"
                :key="s.value"
                :label="s.label"
                :value="s.value"
              />
            </el-select>
            <el-select v-model="priorityFilter" style="width: 120px">
              <el-option label="全部优先级" value="ALL" />
              <el-option label="P0 核心" value="P0" />
              <el-option label="P1 重要" value="P1" />
              <el-option label="P2 常规" value="P2" />
            </el-select>
            <el-checkbox v-model="regressionOnly">仅看缺陷回归用例</el-checkbox>
          </div>
          <span class="tabular-nums text-muted">
            显示 {{ filteredCases.length }} / {{ cases.length }} 条用例
          </span>
        </div>
      </div>

      <!-- 主工作区：左侧用例目录 + 右侧 DSL 编辑/编译/试跑台 -->
      <div v-loading="loading" class="assets-workspace">
        <!-- 左侧用例目录 -->
        <div class="aqa-card case-list-panel">
          <div class="aqa-card-header">
            <h2 class="aqa-card-title">
              <el-icon :size="16" color="#2563eb"><Files /></el-icon>
              用例目录
            </h2>
            <el-button size="small" link type="primary" :icon="DocumentAdd" @click="enterCreateMode">
              新建
            </el-button>
          </div>

          <div v-if="filteredCases.length > 0" class="case-list-scroll">
            <button
              v-for="tc in filteredCases"
              :key="tc.id"
              type="button"
              class="case-row"
              :class="{ 'is-selected': !createMode && selectedCaseId === tc.id }"
              @click="selectCase(tc)"
            >
              <div class="case-row-top">
                <span class="mono-text case-code">{{ tc.code }}</span>
                <div class="case-tags">
                  <span
                    class="aqa-pill"
                    :class="
                      tc.priority === 'P0'
                        ? 'aqa-pill--danger'
                        : tc.priority === 'P1'
                          ? 'aqa-pill--warning'
                          : 'aqa-pill--neutral'
                    "
                  >
                    {{ tc.priority }}
                  </span>
                  <span v-if="tc.isRegression" class="aqa-pill aqa-pill--purple">回归</span>
                </div>
              </div>
              <div class="case-row-title">{{ tc.name }}</div>
              <div class="case-row-meta">
                <span>{{ getStrategyLabel(tc.strategy) }}</span>
                <span class="tabular-nums">v{{ tc.version }}</span>
              </div>
            </button>
          </div>

          <el-empty v-else :image-size="64" description="暂无匹配的测试用例，可点击「新建 DSL 用例」或「生成测试用例」" />
        </div>

        <!-- 右侧 DSL 编辑器、CRUD 操作栏与在线编译器 -->
        <div class="aqa-card dsl-panel">
          <div class="dsl-header">
            <div>
              <h2 class="aqa-card-title">
                {{ createMode ? '新建 Unified Test DSL 用例' : (selectedCase?.name || 'Unified Test DSL') }}
              </h2>
              <div class="dsl-sub-meta">
                <span v-if="createMode" class="aqa-pill aqa-pill--warning">新建未落库</span>
                <span v-if="selectedCase" class="mono-text">{{ selectedCase.code }}</span>
                <span v-if="selectedCase" class="tabular-nums aqa-pill aqa-pill--neutral">
                  v{{ selectedCase.version }}
                </span>
                <span v-if="selectedCase" class="aqa-pill aqa-pill--info">
                  {{ getStrategyLabel(selectedCase.strategy) }}
                </span>
                <span v-if="activeFrozenHash" class="aqa-pill aqa-pill--success mono-text">
                  <el-icon :size="13"><Lock /></el-icon>
                  SHA-256: {{ activeFrozenHash.slice(0, 16) }}...
                  <el-icon class="copy-icon" @click="copyText(activeFrozenHash)"><CopyDocument /></el-icon>
                </span>
                <span
                  v-if="hashMatchesSaved === false"
                  class="aqa-pill aqa-pill--warning"
                >
                  <el-icon :size="13"><Unlock /></el-icon>
                  当前编辑内容已变更冻结期望摘要（保存后将递增版本）
                </span>
              </div>
            </div>

            <div class="aqa-toolbar-group">
              <el-button
                :icon="Check"
                :loading="validating"
                @click="handleValidateAndCompile"
              >
                校验并编译
              </el-button>
              <el-button
                type="primary"
                :icon="FolderChecked"
                :loading="saving"
                @click="handleSaveCase"
              >
                {{ createMode ? '创建并冻结用例' : '保存用例修改' }}
              </el-button>
              <el-button
                v-if="!createMode && selectedCase"
                type="success"
                plain
                :icon="VideoPlay"
                :loading="runningSingle"
                @click="handleRunSingleCase"
              >
                单条实时试跑
              </el-button>
              <el-button
                v-if="!createMode && selectedCase"
                type="danger"
                plain
                :icon="Delete"
                :loading="deleting"
                @click="handleDeleteCase"
              >
                删除用例
              </el-button>
            </div>
          </div>

          <!-- 用例基础元信息行（支持新建与更新时同步修改） -->
          <div class="meta-edit-row">
            <el-input
              v-model="editorMeta.code"
              :disabled="!createMode"
              placeholder="用例编码 (如 TC_ORDER_001，可选)"
              style="width: 200px"
              size="small"
            >
              <template #prepend>编码</template>
            </el-input>
            <el-input
              v-model="editorMeta.name"
              placeholder="用例名称"
              style="flex: 1; min-width: 180px"
              size="small"
            >
              <template #prepend>名称</template>
            </el-input>
            <el-input
              v-model="editorMeta.description"
              placeholder="业务验证说明（可选）"
              style="flex: 1.2; min-width: 200px"
              size="small"
            >
              <template #prepend>说明</template>
            </el-input>
          </div>

          <!-- 校验与编译反馈条 -->
          <el-alert
            v-if="validateResult && !validateResult.valid"
            type="error"
            title="DSL 语法或 Schema 校验未通过"
            show-icon
            :closable="false"
            class="dsl-alert"
          >
            <ul class="err-list">
              <li v-for="(e, idx) in validateResult.errors ?? []" :key="idx">
                {{ typeof e === 'string' ? e : `${e.path ? `[${e.path}] ` : ''}${e.message}` }}
              </li>
            </ul>
          </el-alert>

          <el-alert
            v-else-if="compileResult"
            type="success"
            show-icon
            :closable="false"
            class="dsl-alert"
            :title="`编译通过 · 冻结期望 SHA-256 锁定: ${compileResult.frozenExpectationHash}`"
          />

          <el-tabs v-model="editorTab" class="dsl-tabs">
            <el-tab-pane label="YAML 编辑器" name="yaml">
              <el-input
                v-model="editorYaml"
                type="textarea"
                :rows="18"
                class="code-editor"
                @blur="syncYamlToJson"
              />
            </el-tab-pane>

            <el-tab-pane label="JSON 视图" name="json">
              <div class="json-toolbar">
                <el-button size="small" @click="syncJsonToYaml">将 JSON 同步回 YAML</el-button>
              </div>
              <el-input
                v-model="editorJson"
                type="textarea"
                :rows="17"
                class="code-editor"
              />
            </el-tab-pane>

            <el-tab-pane label="编译产物 (CompiledPlan)" name="compiled">
              <pre class="aqa-code-block">{{ compiledPlanDisplay }}</pre>
            </el-tab-pane>

            <el-tab-pane
              :label="`冻结断言 (${selectedCase?.assertions?.length ?? 0})`"
              name="assertions"
            >
              <el-table
                v-if="(selectedCase?.assertions?.length ?? 0) > 0"
                :data="selectedCase?.assertions ?? []"
                stripe
                size="small"
              >
                <el-table-column prop="assertionKey" label="断言 Key" width="160">
                  <template #default="{ row }"><span class="mono-text">{{ row.assertionKey }}</span></template>
                </el-table-column>
                <el-table-column prop="layer" label="Oracle 层级" width="145">
                  <template #default="{ row }">
                    <span class="aqa-pill aqa-pill--info">{{ getOracleLayerLabel(row.layer) }}</span>
                  </template>
                </el-table-column>
                <el-table-column prop="priority" label="优先级" width="80" />
                <el-table-column prop="type" label="断言类型" width="120" />
                <el-table-column prop="target" label="断言目标" min-width="160">
                  <template #default="{ row }"><span class="mono-text">{{ row.target }}</span></template>
                </el-table-column>
                <el-table-column label="冻结预期值" min-width="160">
                  <template #default="{ row }">
                    <span class="mono-text">{{ safeJsonStringify(row.expectedJson, 0) }}</span>
                  </template>
                </el-table-column>
              </el-table>
              <el-empty v-else :image-size="56" description="当前用例暂无结构化独立断言记录（断言内联于 DSL 中）" />
            </el-tab-pane>
          </el-tabs>
        </div>
      </div>
    </template>

    <!-- 批量自动生成测试用例对话框 -->
    <el-dialog v-model="generateDialogOpen" title="自动生成系统化测试用例" width="560px">
      <el-form label-position="top">
        <el-form-item label="选择测试生成策略（支持多选）">
          <el-checkbox-group v-model="generateStrategies" class="strategy-grid">
            <el-checkbox
              v-for="s in STRATEGY_OPTIONS"
              :key="s.value"
              :value="s.value"
            >
              {{ s.label }}
            </el-checkbox>
          </el-checkbox-group>
        </el-form-item>
        <el-form-item label="补充业务意图或重点范围（可选）">
          <el-input
            v-model="generatePrompt"
            type="textarea"
            :rows="3"
            placeholder="例如：重点覆盖跨公司租户隔离、毛利统计口径与导出权限..."
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="generateDialogOpen = false">取消</el-button>
        <el-button type="primary" :loading="generating" @click="handleGenerateCases">
          立即生成并冻结期望
        </el-button>
      </template>
    </el-dialog>

    <!-- 单条用例实时试跑结果抽屉（步骤耗时 + 8 层 Oracle 拆解 + 证据直链） -->
    <el-drawer
      v-model="dryRunDrawerOpen"
      :title="selectedCase ? `单条实时试跑 · ${selectedCase.code} ${selectedCase.name}` : '单条实时试跑结果'"
      size="860px"
    >
      <div v-loading="runningSingle" class="dryrun-drawer">
        <template v-if="dryRunResult">
          <!-- 顶部 6 态裁决摘要条 -->
          <div class="dryrun-hero">
            <div class="aqa-toolbar-group">
              <span class="aqa-pill" :class="getVerdictMeta(dryRunResult.verdict).pillClass">
                {{ getVerdictMeta(dryRunResult.verdict).label }}
              </span>
              <span class="aqa-pill aqa-pill--success">
                <el-icon :size="13"><Lock /></el-icon>
                {{ dryRunOracle.frozenHashVerified ? 'SHA-256 冻结期望校验完整' : '冻结期望已记录' }}
              </span>
              <span class="tabular-nums text-muted">
                总耗时：{{ formatDuration(dryRunResult.durationMs ?? dryRunResult.execution?.durationMs) }}
              </span>
              <span v-if="dryRunResult.runId" class="mono-text text-muted">
                Run: {{ dryRunResult.runId.slice(0, 14) }}
              </span>
            </div>
            <el-button
              v-if="dryRunResult.runId"
              type="primary"
              link
              @click="router.push({ path: '/executions', query: { runId: dryRunResult.runId } })"
            >
              在实时执行中心打开批次
            </el-button>
          </div>

          <el-alert
            v-if="dryRunResult.errorMessage || dryRunResult.execution?.errorMessage"
            type="error"
            :title="dryRunResult.errorMessage || dryRunResult.execution?.errorMessage || ''"
            show-icon
            :closable="false"
          />

          <!-- 步骤执行时间线 -->
          <div class="dryrun-section">
            <h3 class="section-heading">1. 步骤执行明细 ({{ dryRunSteps.length }} 步)</h3>
            <el-table v-if="dryRunSteps.length > 0" :data="dryRunSteps" size="small" border stripe>
              <el-table-column label="#" width="56" align="center">
                <template #default="{ row, $index }">
                  <span class="tabular-nums">{{ (row.stepIndex ?? $index) + 1 }}</span>
                </template>
              </el-table-column>
              <el-table-column label="动作 (Action)" min-width="150">
                <template #default="{ row }">
                  <span class="mono-text">{{ row.action }}</span>
                </template>
              </el-table-column>
              <el-table-column label="执行器" width="115">
                <template #default="{ row }">{{ row.runnerName || '-' }}</template>
              </el-table-column>
              <el-table-column label="判定" width="125">
                <template #default="{ row }">
                  <span class="aqa-pill" :class="getVerdictMeta(row.verdict).pillClass">
                    {{ row.verdict }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="耗时" width="90" align="right">
                <template #default="{ row }">
                  <span class="tabular-nums">{{ formatDuration(row.durationMs) }}</span>
                </template>
              </el-table-column>
              <el-table-column label="输出 / 异常摘要" min-width="200" show-overflow-tooltip>
                <template #default="{ row }">
                  <span class="mono-text">
                    {{ safeJsonStringify(row.errorJson ?? row.outputJson ?? '-', 0) }}
                  </span>
                </template>
              </el-table-column>
            </el-table>
            <el-empty v-else :image-size="48" description="未返回步骤级遥测记录" />
          </div>

          <!-- 8 层独立验证 Oracle 拆解 -->
          <div class="dryrun-section">
            <div class="section-head-row">
              <h3 class="section-heading">2. 8 层独立验证 Oracle 拆解</h3>
              <div class="aqa-toolbar-group tabular-nums">
                <span class="aqa-pill aqa-pill--success">通过 {{ dryRunOracle.passedCount }}</span>
                <span class="aqa-pill aqa-pill--danger">失败 {{ dryRunOracle.failedCount }}</span>
                <span class="aqa-pill aqa-pill--warning">待定 {{ dryRunOracle.inconclusiveCount }}</span>
              </div>
            </div>

            <div v-if="dryRunOracle.layerBreakdown.length > 0" class="oracle-layer-grid">
              <div
                v-for="lb in dryRunOracle.layerBreakdown"
                :key="lb.layer"
                class="oracle-layer-card"
              >
                <div class="oracle-layer-top">
                  <strong>{{ getOracleLayerLabel(lb.layer) }}</strong>
                  <span class="aqa-pill" :class="getVerdictMeta(lb.verdict).pillClass">
                    {{ lb.verdict }}
                  </span>
                </div>
                <div class="oracle-layer-nums tabular-nums">
                  通过 {{ lb.passed }} / 失败 {{ lb.failed }} / 待定 {{ lb.inconclusive }}（共 {{ lb.total }}）
                </div>
              </div>
            </div>

            <el-table
              v-if="dryRunOracle.assertionResults.length > 0"
              :data="dryRunOracle.assertionResults"
              size="small"
              border
              stripe
            >
              <el-table-column label="优先级" width="76">
                <template #default="{ row }">
                  <span
                    class="aqa-pill"
                    :class="
                      row.priority === 'P0'
                        ? 'aqa-pill--danger'
                        : row.priority === 'P1'
                          ? 'aqa-pill--warning'
                          : 'aqa-pill--neutral'
                    "
                  >
                    {{ row.priority || 'P1' }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="Oracle 层" width="135">
                <template #default="{ row }">{{ getOracleLayerLabel(row.layer) }}</template>
              </el-table-column>
              <el-table-column label="断言标识" min-width="140" show-overflow-tooltip>
                <template #default="{ row }">
                  <span class="mono-text">{{ row.name || row.assertionId || row.assertionKey || '-' }}</span>
                </template>
              </el-table-column>
              <el-table-column label="判定" width="120">
                <template #default="{ row }">
                  <span class="aqa-pill" :class="getVerdictMeta(row.verdict).pillClass">
                    {{ row.verdict }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="预期 vs 实际" min-width="180" show-overflow-tooltip>
                <template #default="{ row }">
                  <span class="mono-text">
                    {{ safeJsonStringify(row.expected, 0) || '-' }} / {{ safeJsonStringify(row.actual, 0) || '-' }}
                  </span>
                </template>
              </el-table-column>
              <el-table-column prop="message" label="验证说明" min-width="180" show-overflow-tooltip />
            </el-table>
            <el-empty v-else :image-size="48" description="本次试跑未产生结构化断言评估明细" />
          </div>

          <!-- 证据文件直链 -->
          <div v-if="dryRunEvidenceUrls.length > 0" class="dryrun-section">
            <h3 class="section-heading">3. 采集证据产物 ({{ dryRunEvidenceUrls.length }})</h3>
            <div class="evidence-url-list">
              <el-link
                v-for="(url, idx) in dryRunEvidenceUrls"
                :key="url"
                type="primary"
                :href="url"
                target="_blank"
                class="evidence-link"
              >
                <el-icon :size="14"><Picture v-if="isImageUrl(url)" /><Files v-else /></el-icon>
                <span class="mono-text">证据 #{{ idx + 1 }}: {{ url }}</span>
              </el-link>
            </div>
          </div>
        </template>
      </div>
    </el-drawer>
  </div>
</template>

<style scoped>
/* -------------------------------------------------------------------------- */
/* 1. 顶部筛选与左右工作区网格布局                                               */
/* -------------------------------------------------------------------------- */

/* 筛选条紧凑内边距 */
.filter-card {
  padding: 12px 16px;
}

.text-muted {
  color: var(--aqa-ink-muted);
  font-size: 12px;
}

/* 左侧 360px 用例目录 + 右侧自适应 DSL 编辑器双栏工作区 */
.assets-workspace {
  display: grid;
  grid-template-columns: 360px minmax(0, 1fr);
  gap: 16px;
}

/* 窄屏自动折叠为单列布局 */
@media (max-width: 1120px) {
  .assets-workspace {
    grid-template-columns: 1fr;
  }
}

/* 两侧主面板统一最小高度以对齐底部视觉线 */
.case-list-panel,
.dsl-panel {
  display: flex;
  flex-direction: column;
  min-height: 580px;
}

/* 左侧用例目录纵向滚动区 */
.case-list-scroll {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 580px;
  overflow-y: auto;
}

/* -------------------------------------------------------------------------- */
/* 2. 左侧用例目录卡片样式                                                       */
/* -------------------------------------------------------------------------- */

/* 单条用例目录选择按钮 */
.case-row {
  width: 100%;
  text-align: left;
  padding: 11px 12px;
  border-radius: 8px;
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-surface);
  cursor: pointer;
  display: flex;
  flex-direction: column;
  gap: 5px;
  transition: border-color 0.15s ease, background-color 0.15s ease;
}

.case-row:hover {
  border-color: var(--aqa-border-strong);
  background: var(--aqa-bg-subtle);
}

/* 当前选中用例使用品牌浅蓝底与主色描边高亮 */
.case-row.is-selected {
  border-color: var(--aqa-primary);
  background: var(--aqa-primary-soft);
}

.case-row-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.case-code {
  color: var(--aqa-primary);
  font-weight: 600;
}

.case-tags {
  display: flex;
  gap: 4px;
}

.case-row-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--aqa-ink-primary);
}

.case-row-meta {
  display: flex;
  justify-content: space-between;
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

/* -------------------------------------------------------------------------- */
/* 3. 右侧 DSL 编辑器与元数据编辑条                                               */
/* -------------------------------------------------------------------------- */

/* 编辑器顶部标题、冻结哈希徽章与 CRUD/试跑操作按钮组 */
.dsl-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}

.dsl-sub-meta {
  margin-top: 6px;
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

/* 用例编码、名称与业务说明行内编辑栏 */
.meta-edit-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}

.copy-icon {
  cursor: pointer;
  margin-left: 2px;
}

/* 校验与编译提示条间距 */
.dsl-alert {
  margin-bottom: 12px;
}

.err-list {
  margin: 4px 0 0;
  padding-left: 18px;
  font-size: 12px;
}

.json-toolbar {
  margin-bottom: 8px;
  display: flex;
  justify-content: flex-end;
}

/* YAML / JSON 等宽深色代码编辑域（字体 >= 12px） */
.code-editor :deep(textarea) {
  font-family: var(--aqa-font-mono);
  font-size: 12px;
  line-height: 1.55;
  background: #0f172a;
  color: #e2e8f0;
  border-radius: 6px;
}

/* 自动生成弹窗内的 9 大策略双列勾选网格 */
.strategy-grid {
  display: grid;
  grid-template-columns: repeat(2, 1fr);
  gap: 8px;
}

/* -------------------------------------------------------------------------- */
/* 4. 单条试跑结果抽屉与 8 层 Oracle 卡片样式                                      */
/* -------------------------------------------------------------------------- */

/* 试跑抽屉纵向布局 */
.dryrun-drawer {
  display: flex;
  flex-direction: column;
  gap: 18px;
}

/* 顶层 6 态裁决与总耗时摘要条 */
.dryrun-hero {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding: 12px 14px;
  border-radius: var(--aqa-radius-md);
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-subtle);
}

.dryrun-section {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.section-head-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.section-heading {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--aqa-ink-primary);
}

/* 8 层独立验证 Oracle 分层汇总卡片网格 */
.oracle-layer-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: 10px;
}

.oracle-layer-card {
  padding: 10px 12px;
  border-radius: var(--aqa-radius-sm);
  border: 1px solid var(--aqa-border);
  background: var(--aqa-bg-subtle);
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.oracle-layer-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  font-size: 12px;
}

.oracle-layer-nums {
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

/* 试跑采集证据直链列表 */
.evidence-url-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.evidence-link {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
</style>

<script setup lang="ts">
/**
 * @fileoverview OpenAI 兼容模型配置面板组件 (`OpenAiModelConfigPanel`)
 * Reusable OpenAI-Compatible Model Gateway Configuration Panel.
 *
 * 同时复用于两个业务入口：
 * 1. 质量驾驶舱「多智能体协作矩阵与模型网关路由」抽屉 Tab 2（紧凑模式 `compact=true`）；
 * 2. 侧边栏第 12 模块 `/model-config`「模型配置中心」全页视图（完整模式 `compact=false`）。
 *
 * 核心交互闭环：
 * - 当前模型网关实时运行态指示条 + 一键切回「本地确定性启发式引擎（零费用离线）」；
 * - 7 套常用 OpenAI 兼容网关中文一键预设胶囊（点击自动回填 Base URL、三档模型与推荐超参）；
 * - 新建 / 编辑双态配置表单（AES-256-GCM 加密密钥保护、三档模型映射、高级超参与自定义请求头）；
 * - 实时连通性探针（可选强推理 / 经济快速 / 视觉多模态档位，输出绿/红诊断卡片与毫秒延迟）；
 * - 已保存配置台账（支持行内立即启用、连通测试、编辑回填与安全删除，变更即通过 `changed` 事件热刷新父视图）。
 */

import { computed, onMounted, reactive, ref } from 'vue';
import { ElMessage, ElMessageBox } from 'element-plus';
import {
  Check,
  CircleCheckFilled,
  CircleCloseFilled,
  Connection,
  Cpu,
  Delete,
  DocumentChecked,
  Edit,
  Key,
  Lock,
  MagicStick,
  Plus,
  Refresh,
  Setting,
  SwitchButton,
  WarningFilled,
} from '@element-plus/icons-vue';
import { api } from '@/api/client';
import type {
  ModelConnectionTestResult,
  ModelGatewayRuntimeMeta,
  ModelProviderConfigPayload,
  ModelProviderConfigRecord,
  ModelProviderKind,
  ModelTier,
  OpenAiPreset,
} from '@/types/domain';
import {
  DEFAULT_OPENAI_PRESETS,
  formatDateTime,
  getModelProviderLabel,
  getModelTierLabel,
  safeJsonStringify,
} from '@/utils/format';

// -----------------------------------------------------------------------------
// 1. Component Props, Emits & Exposed Methods (组件入参、事件与对外暴露方法)
// -----------------------------------------------------------------------------

const props = withDefaults(
  defineProps<{
    /** 紧凑布局模式：嵌入驾驶舱侧边抽屉时开启，自适应较窄容器宽度 */
    compact?: boolean;
  }>(),
  {
    compact: false,
  }
);

const emit = defineEmits<{
  /** 当模型配置新建、更新、激活、删除或切回本地启发式模式时触发，通知父级实时刷新路由概览 */
  (e: 'changed'): void;
}>();

// -----------------------------------------------------------------------------
// 2. Reactive State: List, Runtime Meta, Form, Probe Result & Row Loadings
//    (配置台账、运行态元数据、表单状态、连通性探针结果与行级加载锁)
// -----------------------------------------------------------------------------

/** 列表数据加载态 */
const loading = ref(false);
/** 顶层加载错误信息 */
const loadError = ref<string | null>(null);
/** 正在切换回本地确定性启发式引擎态 */
const deactivating = ref(false);
/** 表单保存提交中标记（区分「保存并立即启用」与「仅保存配置」） */
const savingAction = ref<'activate' | 'save' | null>(null);
/** 表单底部连通性测试执行中标记 */
const testingForm = ref(false);
/** 行级按钮独立加载态映射，防止误重复点击 */
const rowActivating = ref<Record<string, boolean>>({});
const rowTesting = ref<Record<string, boolean>>({});
const rowDeleting = ref<Record<string, boolean>>({});

/** 已保存的模型配置台账 */
const configs = ref<ModelProviderConfigRecord[]>([]);
/** 后端返回的 7 套 OpenAI 兼容网关中文一键预设 */
const presets = ref<OpenAiPreset[]>([]);
/** 当前数据库激活配置主键 ID */
const activeConfigId = ref<string | null>(null);
/** 后端模型网关实时运行态脱敏元数据 */
const activeRuntime = ref<ModelGatewayRuntimeMeta | null>(null);

/** 当前选中的一键预设标识（仅用于胶囊高亮与场景提示） */
const selectedPresetId = ref<string | null>(null);
/** 记录上一次由预设自动生成的配置名称，便于切换预设时平滑更新 */
const autoFilledPresetName = ref<string>('');
/** 当前处于编辑态的配置主键 ID（null 表示新建模式） */
const editingId = ref<string | null>(null);
/** 高级设置折叠面板展开项 */
const advancedCollapse = ref<string[]>([]);
/** 表单连通性测试选中的模型能力档位 */
const probeTier = ref<ModelTier>('ECONOMICAL');
/** 最近一次连通性探针诊断结果（含结果来源名称） */
const probeResult = ref<(ModelConnectionTestResult & { sourceLabel?: string }) | null>(null);
/** 表单容器 DOM 引用（编辑配置时平滑滚动至表单顶部） */
const formCardRef = ref<HTMLElement | null>(null);

/** 支持选择的底层模型协议选项 */
const PROVIDER_KIND_OPTIONS: Array<{ value: Exclude<ModelProviderKind, 'local-heuristic'>; label: string }> = [
  { value: 'openai', label: 'OpenAI 兼容接口' },
  { value: 'anthropic', label: 'Anthropic Claude 接口' },
  { value: 'gemini', label: 'Google Gemini 接口' },
];

/** 连通性测试可选的三档能力模型选项 */
const PROBE_TIER_OPTIONS: Array<{ value: ModelTier; label: string }> = [
  { value: 'ECONOMICAL', label: '经济快速模型' },
  { value: 'REASONING', label: '强推理模型' },
  { value: 'VISION', label: '视觉多模态模型' },
];

/** 新建 / 编辑共用配置表单模型（所有字段对应 POST/PUT /api/v1/system/model-configs） */
const form = reactive({
  /** 配置展示名称（必填，用于区分生产网关、预发网关或私有化 vLLM） */
  name: '',
  /** 底层协议适配器类型（默认 openai 兼容协议，支持 anthropic / gemini） */
  providerKind: 'openai' as Exclude<ModelProviderKind, 'local-heuristic'>,
  /** OpenAI 兼容基础接口地址（如 https://api.openai.com/v1） */
  baseUrl: 'https://api.openai.com/v1',
  /** 临时输入的明文 API Key（编辑态留空不覆盖服务端 AES-256-GCM 密文） */
  apiKey: '',
  /** 强推理档位模型标识（用于编排、建模、风险与根因分析） */
  reasoningModel: 'gpt-4.1',
  /** 经济快速档位模型标识（用于源码分析、覆盖率审计与批量执行） */
  economicalModel: 'gpt-4.1-mini',
  /** 视觉多模态档位模型标识（用于界面探索与截图回归核验） */
  visionModel: 'gpt-4.1',
  /** 单次 HTTP 请求超时毫秒数（默认 30000ms） */
  timeoutMs: 30000,
  /** 单任务 Token 累计消耗上限（默认 200000 Tokens） */
  maxTotalTokens: 200000,
  /** 远程超时或限流时是否自动降级到本地确定性启发式引擎 */
  fallbackToLocal: true,
  /** 该配置是否启用 */
  enabled: true,
  /** 可选自定义 HTTP 请求头 JSON 文本 */
  extraHeadersText: '',
});

// -----------------------------------------------------------------------------
// 3. Computed Derivations (运行态派生、预设列表、编辑态校验与请求头校验)
// -----------------------------------------------------------------------------

/** 实际展示的 7 套中文预设（优先使用服务端返回，缺省时无缝回退本地字典） */
const effectivePresets = computed<OpenAiPreset[]>(() =>
  presets.value.length > 0 ? presets.value : DEFAULT_OPENAI_PRESETS
);

/** 当前选中的预设对象，用于在胶囊下方展示中文引导说明 */
const selectedPreset = computed<OpenAiPreset | null>(() => {
  if (!selectedPresetId.value) return null;
  return effectivePresets.value.find((item) => item.id === selectedPresetId.value) ?? null;
});

/** 当前在数据库中处于激活态的配置记录 */
const activeConfig = computed<ModelProviderConfigRecord | null>(() => {
  if (activeConfigId.value) {
    const matched = configs.value.find((item) => item.id === activeConfigId.value);
    if (matched) return matched;
  }
  return configs.value.find((item) => item.isActive) ?? null;
});

/** 当前正在编辑的配置记录 */
const editingConfig = computed<ModelProviderConfigRecord | null>(() => {
  if (!editingId.value) return null;
  return configs.value.find((item) => item.id === editingId.value) ?? null;
});

/** 判断当前网关是否处于远程大模型激活模式 */
const isRemoteActive = computed<boolean>(() => {
  if (activeConfig.value) return true;
  const kind = (activeRuntime.value?.providerKind || 'local-heuristic').toLowerCase();
  return kind !== 'local-heuristic';
});

/** 当前运行态条展示的激活配置名称 */
const activeDisplayName = computed<string>(() => {
  if (activeConfig.value?.name) return activeConfig.value.name;
  if (activeRuntime.value?.configName) return activeRuntime.value.configName;
  return getModelProviderLabel(activeRuntime.value?.providerKind);
});

/** 当前运行态条展示的接口地址 */
const activeDisplayBaseUrl = computed<string>(() => {
  return activeConfig.value?.baseUrl || activeRuntime.value?.baseUrl || '-';
});

/** 当前运行态条展示的密钥脱敏状态 */
const activeDisplayKeyLabel = computed<string>(() => {
  if (activeConfig.value) {
    return activeConfig.value.apiKeyMasked || (activeConfig.value.hasApiKey ? '已加密存储密钥' : '无需密钥（本地免鉴权）');
  }
  return activeRuntime.value?.hasApiKey ? '环境变量密钥已加载' : '无需密钥';
});

/** 实时解析并校验自定义 HTTP 请求头 JSON 文本 */
const parsedExtraHeaders = computed<{
  valid: boolean;
  headers: Record<string, string> | null;
  error: string | null;
}>(() => {
  const raw = form.extraHeadersText.trim();
  if (!raw) {
    return { valid: true, headers: null, error: null };
  }
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return {
        valid: false,
        headers: null,
        error: '自定义请求头必须为 JSON 键值对对象，例如 {"X-Tenant": "qa"}',
      };
    }
    const headers: Record<string, string> = {};
    for (const [k, v] of Object.entries(parsed as Record<string, unknown>)) {
      const key = k.trim();
      if (!key) continue;
      if (v === null || v === undefined || typeof v === 'object') {
        return {
          valid: false,
          headers: null,
          error: `请求头字段 ${key} 的值必须为字符串或数字`,
        };
      }
      headers[key] = String(v);
    }
    return { valid: true, headers, error: null };
  } catch {
    return {
      valid: false,
      headers: null,
      error: '自定义 HTTP 请求头不是合法的 JSON 格式，请检查引号与逗号',
    };
  }
});

/** 根据当前选中的测试档位提取表单对应模型名称 */
const selectedProbeModel = computed<string>(() => {
  if (probeTier.value === 'REASONING') return form.reasoningModel.trim();
  if (probeTier.value === 'VISION') return form.visionModel.trim();
  return form.economicalModel.trim();
});

// -----------------------------------------------------------------------------
// 4. Data Loaders & Form Helpers (数据加载、预设回填与表单重置校验)
// -----------------------------------------------------------------------------

/**
 * 拉取全部已保存模型配置、7 套一键预设与网关实时运行态。
 * Fetches saved model configurations, 7 presets, and active runtime metadata.
 */
async function loadConfigs(showSpinner = true) {
  if (showSpinner) loading.value = true;
  loadError.value = null;
  try {
    const data = await api.listModelConfigs();
    configs.value = Array.isArray(data.configs) ? data.configs : [];
    presets.value = Array.isArray(data.presets) ? data.presets : [];
    activeConfigId.value = data.activeConfigId ?? null;
    activeRuntime.value = data.activeRuntime ?? null;
  } catch (err: unknown) {
    loadError.value = err instanceof Error ? err.message : '加载模型配置列表失败';
  } finally {
    loading.value = false;
  }
}

/**
 * 重置表单为干净的新建状态（默认预置 OpenAI 兼容标准结构）。
 * Resets the editor back to create mode with safe defaults.
 */
function resetFormToCreate() {
  editingId.value = null;
  selectedPresetId.value = null;
  autoFilledPresetName.value = '';
  form.name = '';
  form.providerKind = 'openai';
  form.baseUrl = 'https://api.openai.com/v1';
  form.apiKey = '';
  form.reasoningModel = 'gpt-4.1';
  form.economicalModel = 'gpt-4.1-mini';
  form.visionModel = 'gpt-4.1';
  form.timeoutMs = 30000;
  form.maxTotalTokens = 200000;
  form.fallbackToLocal = true;
  form.enabled = true;
  form.extraHeadersText = '';
  advancedCollapse.value = [];
}

/**
 * 点击 7 套常用 OpenAI 兼容网关预设胶囊时，一键回填推荐 Base URL、三档模型与建议超参。
 * Populates the form with recommended parameters from a selected Chinese preset.
 */
function applyPreset(preset: OpenAiPreset) {
  selectedPresetId.value = preset.id;
  const normalizedKind =
    preset.providerKind === 'anthropic' || preset.providerKind === 'gemini'
      ? preset.providerKind
      : 'openai';
  form.providerKind = normalizedKind;
  form.baseUrl = preset.baseUrl;
  form.reasoningModel = preset.reasoningModel;
  form.economicalModel = preset.economicalModel;
  form.visionModel = preset.visionModel;
  form.timeoutMs = preset.timeoutMs || 30000;
  form.maxTotalTokens = preset.maxTotalTokens || 200000;

  // 新建模式下，若名称尚未填写或仍为上一套预设自动名称，则智能更新为当前预设名称
  if (!editingId.value) {
    const trimmedName = form.name.trim();
    if (!trimmedName || trimmedName === autoFilledPresetName.value) {
      const suggested = `${preset.name} 网关`;
      form.name = suggested;
      autoFilledPresetName.value = suggested;
    }
  }

  probeResult.value = null;
  ElMessage.success(`已一键回填「${preset.name}」推荐接口地址与三档模型`);
}

/**
 * 将已保存的模型配置回填到表单并切换为编辑态（绝不回填明文密钥，留空即保留原加密密钥）。
 * Loads an existing configuration record into the form for editing.
 */
function startEditConfig(record: ModelProviderConfigRecord) {
  editingId.value = record.id;
  selectedPresetId.value = null;
  autoFilledPresetName.value = '';
  form.name = record.name;
  form.providerKind =
    record.providerKind === 'anthropic' || record.providerKind === 'gemini'
      ? record.providerKind
      : 'openai';
  form.baseUrl = record.baseUrl;
  // 安全规范：编辑态始终清空密码框，仅在用户主动录入新密钥时覆盖加密密文
  form.apiKey = '';
  form.reasoningModel = record.reasoningModel;
  form.economicalModel = record.economicalModel;
  form.visionModel = record.visionModel;
  form.timeoutMs = record.timeoutMs || 30000;
  form.maxTotalTokens = record.maxTotalTokens || 200000;
  form.fallbackToLocal = record.fallbackToLocal !== false;
  form.enabled = record.enabled !== false;
  form.extraHeadersText =
    record.extraHeadersJson && Object.keys(record.extraHeadersJson).length > 0
      ? safeJsonStringify(record.extraHeadersJson, 2)
      : '';
  // 若配置包含自定义请求头或非默认预算/超时，自动展开高级设置方便核查
  if (
    form.extraHeadersText ||
    form.timeoutMs !== 30000 ||
    form.maxTotalTokens !== 200000 ||
    !form.fallbackToLocal
  ) {
    advancedCollapse.value = ['advanced'];
  }
  probeResult.value = null;
  formCardRef.value?.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

/**
 * 校验表单必填字段与接口地址合法性，返回首条中文错误提示（通过时返回 null）。
 * Validates required configuration fields and HTTP(S) Base URL format before submit or probe.
 */
function validateFormFields(requireName: boolean): string | null {
  if (requireName && !form.name.trim()) {
    return '请填写配置名称，例如 DeepSeek 生产网关 或 公司内网 vLLM';
  }
  const url = form.baseUrl.trim();
  if (!url) {
    return '请填写模型网关接口地址 Base URL';
  }
  if (!/^https?:\/\/.+/i.test(url)) {
    return '接口地址 Base URL 必须以 http:// 或 https:// 开头';
  }
  if (requireName) {
    if (!form.reasoningModel.trim()) return '请填写强推理模型名称';
    if (!form.economicalModel.trim()) return '请填写经济快速模型名称';
    if (!form.visionModel.trim()) return '请填写视觉多模态模型名称';
  } else if (!selectedProbeModel.value) {
    return `请先填写当前待测试档位（${getModelTierLabel(probeTier.value)}）的模型名称`;
  }
  if (!parsedExtraHeaders.value.valid) {
    return parsedExtraHeaders.value.error || '自定义 HTTP 请求头格式无效';
  }
  return null;
}

// -----------------------------------------------------------------------------
// 5. Interactive Actions: Save, Activate, Deactivate, Probe & Delete
//    (配置保存、即时启用、切回本地启发式、连通性测试与安全删除操作)
// -----------------------------------------------------------------------------

/**
 * 保存配置（支持「保存并立即启用」与「仅保存配置」双按钮路径）。
 * Creates or updates a model configuration and emits `changed` on success.
 */
async function handleSave(activateNow: boolean) {
  const validationError = validateFormFields(true);
  if (validationError) {
    ElMessage.warning(validationError);
    return;
  }

  savingAction.value = activateNow ? 'activate' : 'save';
  try {
    const payload: ModelProviderConfigPayload = {
      name: form.name.trim(),
      providerKind: form.providerKind,
      baseUrl: form.baseUrl.trim(),
      reasoningModel: form.reasoningModel.trim(),
      economicalModel: form.economicalModel.trim(),
      visionModel: form.visionModel.trim(),
      extraHeadersJson: parsedExtraHeaders.value.headers,
      timeoutMs: Number(form.timeoutMs) || 30000,
      maxTotalTokens: Number(form.maxTotalTokens) || 200000,
      fallbackToLocal: Boolean(form.fallbackToLocal),
      enabled: activateNow ? true : Boolean(form.enabled),
      isActive: activateNow ? true : editingConfig.value?.isActive ?? false,
    };

    // 仅当用户输入非空 API Key 时提交，编辑态留空由后端自动保留原加密密钥
    const trimmedKey = form.apiKey.trim();
    if (trimmedKey) {
      payload.apiKey = trimmedKey;
    }

    if (editingId.value) {
      const updated = await api.updateModelConfig(editingId.value, payload);
      ElMessage.success(
        activateNow
          ? `配置「${updated.name}」已更新并立即生效`
          : `配置「${updated.name}」已保存更新`
      );
    } else {
      const created = await api.createModelConfig(payload);
      ElMessage.success(
        activateNow
          ? `配置「${created.name}」已创建并立即生效`
          : `配置「${created.name}」已保存至配置列表`
      );
    }

    resetFormToCreate();
    await loadConfigs(false);
    emit('changed');
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '保存模型配置失败');
  } finally {
    savingAction.value = null;
  }
}

/**
 * 对当前表单所填地址、密钥及所选档位模型执行一键连通性探测。
 * Runs a live connectivity probe using current form inputs (reusing encrypted key in edit mode if blank).
 */
async function handleTestForm() {
  const validationError = validateFormFields(false);
  if (validationError) {
    ElMessage.warning(validationError);
    return;
  }

  testingForm.value = true;
  probeResult.value = null;
  try {
    const trimmedKey = form.apiKey.trim();
    const res = await api.testModelConfig({
      configId: editingId.value || undefined,
      tier: probeTier.value,
      baseUrl: form.baseUrl.trim(),
      apiKey: trimmedKey || undefined,
      model: selectedProbeModel.value,
      extraHeaders: parsedExtraHeaders.value.headers ?? undefined,
      timeoutMs: Math.min(Number(form.timeoutMs) || 30000, 60000),
    });
    probeResult.value = {
      ...res,
      sourceLabel: `${form.name.trim() || '当前表单配置'} · ${getModelTierLabel(probeTier.value)}`,
    };
    if (res.ok) {
      ElMessage.success(`连通性测试通过（耗时 ${res.latencyMs}ms）`);
    } else {
      ElMessage.warning(res.message || '模型接口连通性测试失败');
    }
    // 编辑态测试时后端会持久化最近测试状态，顺带刷新台账保持状态同步
    if (editingId.value) {
      await loadConfigs(false);
    }
  } catch (err: unknown) {
    const message = err instanceof Error ? err.message : '连通性测试请求异常';
    probeResult.value = {
      ok: false,
      latencyMs: 0,
      model: selectedProbeModel.value,
      endpoint: form.baseUrl.trim(),
      message,
      sourceLabel: `${form.name.trim() || '当前表单配置'} · ${getModelTierLabel(probeTier.value)}`,
    };
    ElMessage.error(message);
  } finally {
    testingForm.value = false;
  }
}

/**
 * 行内一键立即热启用指定模型配置。
 * Hot-activates a persisted configuration without restarting backend services.
 */
async function handleActivateRow(record: ModelProviderConfigRecord) {
  rowActivating.value[record.id] = true;
  try {
    await api.activateModelConfig(record.id);
    ElMessage.success(`已立即热切换至「${record.name}」`);
    await loadConfigs(false);
    emit('changed');
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '启用模型配置失败');
  } finally {
    rowActivating.value[record.id] = false;
  }
}

/**
 * 行内快速测试已保存配置的连通性（后端自动解密该配置加密密钥并回写测试状态与延迟）。
 * Probes a persisted configuration directly using its server-side encrypted API key.
 */
async function handleTestRow(record: ModelProviderConfigRecord) {
  rowTesting.value[record.id] = true;
  try {
    const res = await api.testModelConfig({
      configId: record.id,
      tier: 'ECONOMICAL',
    });
    probeResult.value = {
      ...res,
      sourceLabel: `${record.name} · 经济快速层`,
    };
    if (res.ok) {
      ElMessage.success(`「${record.name}」连通正常（耗时 ${res.latencyMs}ms）`);
    } else {
      ElMessage.warning(`「${record.name}」连通失败：${res.message}`);
    }
    await loadConfigs(false);
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '测试连通性失败');
  } finally {
    rowTesting.value[record.id] = false;
  }
}

/**
 * 行内安全删除指定模型配置（若正在生效将提示用户删除后自动回退本地启发式引擎）。
 * Confirms and deletes a saved model provider configuration.
 */
async function handleDeleteRow(record: ModelProviderConfigRecord) {
  const tip = record.isActive
    ? `配置「${record.name}」当前正在生效，删除后系统将自动切回本地确定性启发式引擎，确认删除吗？`
    : `确定要永久删除模型配置「${record.name}」吗？该操作不可撤销。`;
  try {
    await ElMessageBox.confirm(tip, '删除模型配置确认', {
      confirmButtonText: '确认删除',
      cancelButtonText: '取消',
      type: 'warning',
    });
  } catch {
    return;
  }

  rowDeleting.value[record.id] = true;
  try {
    await api.deleteModelConfig(record.id);
    if (editingId.value === record.id) {
      resetFormToCreate();
    }
    ElMessage.success(`已删除模型配置「${record.name}」`);
    await loadConfigs(false);
    emit('changed');
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '删除模型配置失败');
  } finally {
    rowDeleting.value[record.id] = false;
  }
}

/**
 * 一键停用远程模型配置并切换回本地确定性启发式引擎（零费用离线模式）。
 * Reverts the live Model Gateway back to deterministic local heuristic mode.
 */
async function handleDeactivateRemote() {
  try {
    await ElMessageBox.confirm(
      '切换回本地确定性启发式引擎后，平台将零费用离线运行，已保存的远程配置仍会保留在下方列表中，可随时重新启用。确认切换吗？',
      '切换回本地确定性模式',
      {
        confirmButtonText: '确认切换',
        cancelButtonText: '取消',
        type: 'info',
      }
    );
  } catch {
    return;
  }

  deactivating.value = true;
  try {
    const res = await api.deactivateRemoteModel();
    ElMessage.success(res.message || '已切换回本地确定性启发式引擎');
    await loadConfigs(false);
    emit('changed');
  } catch (err: unknown) {
    ElMessage.error(err instanceof Error ? err.message : '切换回本地模式失败');
  } finally {
    deactivating.value = false;
  }
}

/**
 * 格式化配置最近一次连通测试的语义状态徽章元数据。
 * Maps persisted `lastTestStatus` (`SUCCESS` | `FAILED` | null) to Chinese badge metadata.
 */
function getLastTestMeta(status: string | null | undefined) {
  const upper = (status || '').toUpperCase();
  if (upper === 'SUCCESS') {
    return { label: '连通正常', pillClass: 'aqa-pill--success' };
  }
  if (upper === 'FAILED') {
    return { label: '测试失败', pillClass: 'aqa-pill--danger' };
  }
  return { label: '尚未测试', pillClass: 'aqa-pill--neutral' };
}

onMounted(() => {
  void loadConfigs(true);
});

// 向父组件暴露刷新方法，支持顶栏一键全局刷新
defineExpose({
  refresh: () => loadConfigs(true),
});
</script>

<template>
  <div v-loading="loading" class="model-config-panel" :class="{ 'is-compact': props.compact }">
    <!-- 顶层接口异常告警（提供快捷重试） -->
    <el-alert
      v-if="loadError"
      type="error"
      :title="loadError"
      show-icon
      :closable="false"
    >
      <template #default>
        <div class="error-retry-row">
          <span>无法同步模型配置中心状态，请确认平台 API 服务正常运行。</span>
          <el-button size="small" :icon="Refresh" @click="loadConfigs(true)">重新加载</el-button>
        </div>
      </template>
    </el-alert>

    <!-- 1. 当前模型网关运行状态条 -->
    <section
      class="runtime-banner"
      :class="isRemoteActive ? 'runtime-banner--remote' : 'runtime-banner--local'"
    >
      <div class="runtime-banner-top">
        <div class="runtime-banner-title-group">
          <span
            class="aqa-pill"
            :class="isRemoteActive ? 'aqa-pill--success' : 'aqa-pill--info'"
          >
            <el-icon :size="13">
              <Connection v-if="isRemoteActive" />
              <Cpu v-else />
            </el-icon>
            {{
              isRemoteActive
                ? '当前运行：远程 OpenAI 兼容模型配置'
                : '当前运行：本地确定性启发式引擎（零费用离线）'
            }}
          </span>
          <strong v-if="isRemoteActive" class="runtime-config-name">
            {{ activeDisplayName }}
          </strong>
          <span class="aqa-pill aqa-pill--neutral tabular-nums">
            已保存配置 {{ configs.length }} 套
          </span>
        </div>

        <div class="aqa-toolbar-group">
          <el-button
            v-if="isRemoteActive"
            size="small"
            type="warning"
            plain
            :icon="SwitchButton"
            :loading="deactivating"
            @click="handleDeactivateRemote"
          >
            切换回本地确定性模式
          </el-button>
          <el-button size="small" :icon="Refresh" :loading="loading" @click="loadConfigs(true)">
            刷新配置
          </el-button>
        </div>
      </div>

      <!-- 远程激活配置明细摘要 -->
      <div v-if="isRemoteActive" class="runtime-meta-grid">
        <div class="runtime-meta-item">
          <span class="meta-label">接口地址 Base URL</span>
          <span class="mono-text meta-value">{{ activeDisplayBaseUrl }}</span>
        </div>
        <div class="runtime-meta-item">
          <span class="meta-label">脱敏密钥凭据</span>
          <span class="mono-text meta-value">{{ activeDisplayKeyLabel }}</span>
        </div>
        <div class="runtime-meta-item">
          <span class="meta-label">三档生效模型</span>
          <div class="runtime-tier-chips">
            <span class="aqa-pill aqa-pill--purple">
              强推理：{{ activeConfig?.reasoningModel || '默认路由' }}
            </span>
            <span class="aqa-pill aqa-pill--info">
              经济快速：{{ activeConfig?.economicalModel || '默认路由' }}
            </span>
            <span class="aqa-pill aqa-pill--warning">
              视觉多模态：{{ activeConfig?.visionModel || '默认路由' }}
            </span>
          </div>
        </div>
      </div>

      <!-- 本地确定性模式说明 -->
      <p v-else class="runtime-local-desc">
        当前平台以零外部费用、零数据出网的本地确定性启发式引擎驱动全部智能体任务。如需接入更强推理、长上下文或视觉理解能力，可点击下方常用预设快速配置并热启用 OpenAI 兼容大模型网关。
      </p>
    </section>

    <!-- 2. 常用 OpenAI 兼容网关一键预设胶囊区 -->
    <section class="panel-card">
      <div class="panel-card-header">
        <div class="panel-card-title">
          <el-icon :size="15" color="#2563eb"><MagicStick /></el-icon>
          <span>常用 OpenAI 兼容网关一键预设</span>
        </div>
        <span class="panel-card-hint">点击任意预设立即回填推荐 Base URL 与三档模型名称</span>
      </div>

      <!-- 预设胶囊自适应网格：点击即可填充推荐 Base URL、三档模型与超时预算 -->
      <div class="preset-grid">
        <button
          v-for="preset in effectivePresets"
          :key="preset.id"
          type="button"
          class="preset-chip"
          :class="{ 'is-selected': selectedPresetId === preset.id }"
          @click="applyPreset(preset)"
        >
          <!-- 胶囊首行：中文供应商名称 + 是否需要 API Key 提示 -->
          <span class="preset-chip-head">
            <strong class="preset-chip-name">{{ preset.name }}</strong>
            <span
              class="aqa-pill"
              :class="preset.requiresApiKey ? 'aqa-pill--neutral' : 'aqa-pill--success'"
            >
              {{ preset.requiresApiKey ? '需密钥' : '免密钥' }}
            </span>
          </span>
          <!-- 胶囊次行：默认接口地址等宽预览 -->
          <span class="mono-text preset-chip-url">{{ preset.baseUrl }}</span>
        </button>
      </div>

      <!-- 选中预设后展示对应中文适用场景说明 -->
      <div v-if="selectedPreset" class="preset-guidance">
        <el-icon :size="14" color="#2563eb"><CircleCheckFilled /></el-icon>
        <span>
          已选预设「{{ selectedPreset.name }}」：{{ selectedPreset.description }}
        </span>
      </div>
    </section>

    <!-- 3. OpenAI 兼容模型配置表单（新建 / 编辑双态，自动绑定滚动锚点） -->
    <section ref="formCardRef" class="panel-card">
      <!-- 表单顶栏：模式徽章、AES-256-GCM 加密声明与切回新建按钮 -->
      <div class="panel-card-header">
        <div class="panel-card-title">
          <el-icon :size="15" color="#2563eb">
            <Edit v-if="editingId" />
            <Plus v-else />
          </el-icon>
          <span>{{ editingId ? '编辑模型网关配置' : '新建 OpenAI 兼容模型配置' }}</span>
          <span
            class="aqa-pill"
            :class="editingId ? 'aqa-pill--warning' : 'aqa-pill--info'"
          >
            {{ editingId ? `正在编辑：${editingConfig?.name || form.name}` : '新建态' }}
          </span>
        </div>

        <div class="aqa-toolbar-group">
          <span class="aqa-pill aqa-pill--success">
            <el-icon :size="12"><Lock /></el-icon>
            AES-256-GCM 加密存储 · 绝不明文回传
          </span>
          <el-button v-if="editingId" size="small" @click="resetFormToCreate">
            切回新建配置
          </el-button>
        </div>
      </div>

      <el-form label-position="top" class="config-form" @submit.prevent>
        <!-- 第一行：配置展示名称与底层模型协议类型 -->
        <div class="form-grid-2">
          <el-form-item label="配置名称" required>
            <el-input
              v-model="form.name"
              placeholder="例如：DeepSeek 生产网关 或 公司内网 vLLM"
              maxlength="80"
              clearable
            />
          </el-form-item>

          <el-form-item label="协议类型">
            <el-select v-model="form.providerKind" style="width: 100%">
              <el-option
                v-for="opt in PROVIDER_KIND_OPTIONS"
                :key="opt.value"
                :label="opt.label"
                :value="opt.value"
              />
            </el-select>
          </el-form-item>
        </div>

        <!-- 第二行：模型网关 Base URL 与脱敏受保护的 API Key 密码框 -->
        <div class="form-grid-2">
          <el-form-item label="接口地址 Base URL" required>
            <el-input
              v-model="form.baseUrl"
              placeholder="例如：https://api.openai.com/v1 或企业内网聚合网关地址"
              clearable
            />
            <div class="field-helper">
              支持标准 OpenAI 协议基础路径，系统会自动规范化拼接对话补全端点
            </div>
          </el-form-item>

          <!-- 密钥输入项：编辑态默认留空保护原密文，支持显隐切换 -->
          <el-form-item>
            <template #label>
              <div class="key-label-row">
                <span>API Key 密钥</span>
                <span v-if="editingConfig?.hasApiKey" class="aqa-pill aqa-pill--neutral mono-text">
                  已存：{{ editingConfig.apiKeyMasked || 'sk-****' }}
                </span>
              </div>
            </template>
            <el-input
              v-model="form.apiKey"
              type="password"
              show-password
              autocomplete="new-password"
              :placeholder="
                editingId
                  ? '留空则保留已加密存储的密钥，输入新密钥将覆盖更新'
                  : '请输入 API Key（本地 Ollama 或免鉴权内网网关可留空）'
              "
            />
            <div class="field-helper">
              <el-icon :size="12" color="#15803d"><Key /></el-icon>
              密钥仅在服务端使用 AES-256-GCM 算法加密落库，界面与接口永不明文回传
            </div>
          </el-form-item>
        </div>

        <!-- 第三行：强推理 / 经济快速 / 视觉多模态三档能力模型映射区 -->
        <div class="tier-mapping-box">
          <div class="tier-mapping-title">三档能力模型路由映射</div>
          <div class="form-grid-3">
            <!-- 档位 1: REASONING 强推理模型 -->
            <el-form-item label="强推理模型（REASONING）" required>
              <el-input
                v-model="form.reasoningModel"
                placeholder="例如：gpt-4.1 / deepseek-reasoner"
                clearable
              />
              <div class="field-helper">用于意图编排、规则建模、缺陷根因诊断与风险评估</div>
            </el-form-item>

            <!-- 档位 2: ECONOMICAL 经济快速模型 -->
            <el-form-item label="经济快速模型（ECONOMICAL）" required>
              <el-input
                v-model="form.economicalModel"
                placeholder="例如：gpt-4.1-mini / deepseek-chat"
                clearable
              />
              <div class="field-helper">用于大批量源码扫描、覆盖率审计与常规用例执行</div>
            </el-form-item>

            <!-- 档位 3: VISION 视觉多模态模型 -->
            <el-form-item label="视觉多模态模型（VISION）" required>
              <el-input
                v-model="form.visionModel"
                placeholder="例如：gpt-4.1 / qwen-vl-max"
                clearable
              />
              <div class="field-helper">用于界面探索、截图状态识别与视觉布局回归核验</div>
            </el-form-item>
          </div>
        </div>

        <!-- 第四行：高级设置折叠区（请求超时、预算上限、降级开关与自定义请求头） -->
        <el-collapse v-model="advancedCollapse" class="advanced-collapse">
          <el-collapse-item name="advanced">
            <template #title>
              <span class="collapse-title">
                <el-icon :size="14" color="#526071"><Setting /></el-icon>
                高级设置（请求超时、单任务 Token 预算上限、失败自动回退与自定义 HTTP 请求头）
              </span>
            </template>

            <div class="form-grid-3 advanced-grid">
              <!-- 超时毫秒阈值 -->
              <el-form-item label="请求超时时间（毫秒）">
                <el-input-number
                  v-model="form.timeoutMs"
                  class="tabular-nums"
                  :min="3000"
                  :max="300000"
                  :step="1000"
                  controls-position="right"
                  style="width: 100%"
                />
                <div class="field-helper tabular-nums">默认 30000 ms，长推理模型建议 45000 ms 以上</div>
              </el-form-item>

              <!-- 单任务 Token 累计消耗熔断阈值 -->
              <el-form-item label="单任务 Token 预算上限">
                <el-input-number
                  v-model="form.maxTotalTokens"
                  class="tabular-nums"
                  :min="10000"
                  :max="10000000"
                  :step="10000"
                  controls-position="right"
                  style="width: 100%"
                />
                <div class="field-helper tabular-nums">默认 200000 Tokens，超限时自动受控熔断</div>
              </el-form-item>

              <!-- 远程异常自动降级本地启发式引擎开关 -->
              <el-form-item label="失败自动回退本地启发式">
                <div class="switch-row">
                  <el-switch v-model="form.fallbackToLocal" />
                  <span class="switch-label">
                    {{ form.fallbackToLocal ? '已开启：远程超时或限流时自动无缝降级' : '已关闭：远程失败时直接报错中止' }}
                  </span>
                </div>
              </el-form-item>
            </div>

            <!-- 自定义 HTTP 请求头 JSON 文本框（带实时语法校验） -->
            <el-form-item label="可选自定义 HTTP 请求头（JSON 对象）">
              <el-input
                v-model="form.extraHeadersText"
                type="textarea"
                :rows="3"
                placeholder='{"X-Enterprise-Gateway": "aqa-console", "X-Team-Code": "qa-platform"}'
              />
              <div v-if="!parsedExtraHeaders.valid" class="field-error">
                <el-icon :size="13"><WarningFilled /></el-icon>
                <span>{{ parsedExtraHeaders.error }}</span>
              </div>
              <div v-else class="field-helper">
                适用于企业内网网关鉴权头、租户路由标识或链路追踪头，留空则不附加额外请求头
              </div>
            </el-form-item>
          </el-collapse-item>
        </el-collapse>

        <!-- 第五行：底部动作条（左侧连通测试档位与探针按钮，右侧保存/启用/取消编辑） -->
        <div class="form-action-bar">
          <div class="probe-action-group">
            <span class="probe-label">测试档位</span>
            <el-select v-model="probeTier" size="default" style="width: 146px">
              <el-option
                v-for="opt in PROBE_TIER_OPTIONS"
                :key="opt.value"
                :label="opt.label"
                :value="opt.value"
              />
            </el-select>
            <el-button
              :icon="Connection"
              :loading="testingForm"
              @click="handleTestForm"
            >
              一键测试连通性
            </el-button>
          </div>

          <div class="aqa-toolbar-group">
            <el-button v-if="editingId" @click="resetFormToCreate">
              取消编辑
            </el-button>
            <el-button
              :icon="DocumentChecked"
              :loading="savingAction === 'save'"
              :disabled="savingAction !== null && savingAction !== 'save'"
              @click="handleSave(false)"
            >
              仅保存配置
            </el-button>
            <el-button
              type="primary"
              :icon="Check"
              :loading="savingAction === 'activate'"
              :disabled="savingAction !== null && savingAction !== 'activate'"
              @click="handleSave(true)"
            >
              保存并立即启用
            </el-button>
          </div>
        </div>
      </el-form>

      <!-- 实时连通性探针绿/红反馈卡片（展示状态码、耗时、实际端点与模型回复预览） -->
      <div
        v-if="probeResult"
        class="probe-result-card"
        :class="probeResult.ok ? 'probe-result-card--ok' : 'probe-result-card--fail'"
      >
        <div class="probe-result-head">
          <div class="probe-result-status">
            <el-icon :size="17" :color="probeResult.ok ? '#15803d' : '#b91c1c'">
              <CircleCheckFilled v-if="probeResult.ok" />
              <CircleCloseFilled v-else />
            </el-icon>
            <strong>{{ probeResult.ok ? '连通性测试通过' : '连通性测试失败' }}</strong>
            <span v-if="probeResult.sourceLabel" class="aqa-pill aqa-pill--neutral">
              {{ probeResult.sourceLabel }}
            </span>
          </div>

          <div class="aqa-toolbar-group tabular-nums">
            <span v-if="probeResult.statusCode" class="aqa-pill aqa-pill--neutral">
              HTTP {{ probeResult.statusCode }}
            </span>
            <span
              class="aqa-pill"
              :class="probeResult.ok ? 'aqa-pill--success' : 'aqa-pill--danger'"
            >
              耗时 {{ probeResult.latencyMs }} ms
            </span>
          </div>
        </div>

        <p class="probe-result-message">{{ probeResult.message }}</p>

        <div class="probe-result-meta">
          <span class="mono-text">探测模型：{{ probeResult.model }}</span>
          <span class="mono-text">请求端点：{{ probeResult.endpoint }}</span>
          <span v-if="probeResult.replyPreview" class="probe-reply-preview">
            模型回复预览：{{ probeResult.replyPreview }}
          </span>
        </div>
      </div>
    </section>

    <!-- 4. 已保存模型配置台账列表（支持立即启用 / 测试连通 / 编辑 / 删除） -->
    <section class="panel-card">
      <div class="panel-card-header">
        <div class="panel-card-title">
          <el-icon :size="15" color="#2563eb"><DocumentChecked /></el-icon>
          <span>已保存模型配置列表</span>
          <span class="aqa-pill aqa-pill--neutral tabular-nums">{{ configs.length }} 条</span>
        </div>
        <span class="panel-card-hint">
          支持多套内网或云端 OpenAI 兼容配置并行维护，一键热切换无需重启服务
        </span>
      </div>

      <el-table
        v-if="configs.length > 0"
        :data="configs"
        stripe
        style="width: 100%"
      >
        <!-- 列 1: 配置名称、生效态徽章与协议类型 -->
        <el-table-column label="配置名称与协议" min-width="200">
          <template #default="{ row }">
            <div class="config-name-cell">
              <div class="config-name-row">
                <strong>{{ row.name }}</strong>
                <span v-if="row.isActive" class="aqa-pill aqa-pill--success">当前生效</span>
                <span v-if="!row.enabled" class="aqa-pill aqa-pill--neutral">已停用</span>
              </div>
              <span class="aqa-pill aqa-pill--info config-proto-pill">
                {{ getModelProviderLabel(row.providerKind) }}
              </span>
            </div>
          </template>
        </el-table-column>

        <!-- 列 2: 接口地址与脱敏密钥展示（绝无明文回传） -->
        <el-table-column label="接口地址与脱敏密钥" min-width="220">
          <template #default="{ row }">
            <div class="endpoint-cell">
              <span class="mono-text endpoint-url">{{ row.baseUrl }}</span>
              <span class="mono-text key-mask-text">
                密钥：{{ row.apiKeyMasked || (row.hasApiKey ? '已加密存储' : '未配置密钥') }}
              </span>
            </div>
          </template>
        </el-table-column>

        <!-- 列 3: 三档能力模型映射摘要 -->
        <el-table-column label="三档模型映射摘要" min-width="210">
          <template #default="{ row }">
            <div class="tier-summary-cell">
              <div class="tier-summary-line">
                <span class="tier-summary-tag">强推理</span>
                <span class="mono-text">{{ row.reasoningModel }}</span>
              </div>
              <div class="tier-summary-line">
                <span class="tier-summary-tag">经济快速</span>
                <span class="mono-text">{{ row.economicalModel }}</span>
              </div>
              <div class="tier-summary-line">
                <span class="tier-summary-tag">视觉多模态</span>
                <span class="mono-text">{{ row.visionModel }}</span>
              </div>
            </div>
          </template>
        </el-table-column>

        <!-- 列 4: 持久化记录的最近连通探针结论、耗时与诊断信息 -->
        <el-table-column label="最近连通测试" min-width="170">
          <template #default="{ row }">
            <div class="test-status-cell">
              <div class="test-status-row tabular-nums">
                <span class="aqa-pill" :class="getLastTestMeta(row.lastTestStatus).pillClass">
                  {{ getLastTestMeta(row.lastTestStatus).label }}
                </span>
                <span v-if="row.lastTestLatencyMs" class="latency-text">
                  {{ row.lastTestLatencyMs }} ms
                </span>
              </div>
              <span v-if="row.lastTestedAt" class="tested-at-text tabular-nums">
                {{ formatDateTime(row.lastTestedAt) }}
              </span>
              <span
                v-if="row.lastTestMessage"
                class="tested-msg-text"
                :title="row.lastTestMessage"
              >
                {{ row.lastTestMessage }}
              </span>
            </div>
          </template>
        </el-table-column>

        <!-- 列 5: 行内操作按钮组（立即启用 / 测试连通 / 编辑 / 删除） -->
        <el-table-column label="操作" width="230" fixed="right">
          <template #default="{ row }">
            <div class="row-actions">
              <el-button
                v-if="!row.isActive"
                link
                type="success"
                :loading="Boolean(rowActivating[row.id])"
                @click="handleActivateRow(row)"
              >
                立即启用
              </el-button>
              <span v-else class="active-action-label">已生效</span>
              <el-button
                link
                type="primary"
                :loading="Boolean(rowTesting[row.id])"
                @click="handleTestRow(row)"
              >
                测试连通
              </el-button>
              <el-button link type="primary" :icon="Edit" @click="startEditConfig(row)">
                编辑
              </el-button>
              <el-button
                link
                type="danger"
                :icon="Delete"
                :loading="Boolean(rowDeleting[row.id])"
                @click="handleDeleteRow(row)"
              >
                删除
              </el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>

      <!-- 空态引导：无已保存外部配置时引导点击预设 -->
      <el-empty
        v-else
        :image-size="60"
        description="暂未保存任何外部模型配置，点击上方常用预设即可一键创建并热启用"
      />
    </section>
  </div>
</template>

<style scoped>
/* -------------------------------------------------------------------------- */
/* 1. 整体纵向容器与当前网关运行态条                                             */
/* -------------------------------------------------------------------------- */

/* 配置面板主纵向栈容器 */
.model-config-panel {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.error-retry-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  margin-top: 6px;
}

/* 顶部当前模型网关运行状态条（整框 1px 细边，无装饰左侧色条） */
.runtime-banner {
  border-radius: var(--aqa-radius-md);
  border: 1px solid var(--aqa-border);
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

/* 远程模型生效态绿色语义边框与柔和背景 */
.runtime-banner--remote {
  background: var(--aqa-success-bg);
  border-color: var(--aqa-success-border);
}

/* 本地启发式离线态蓝色语义边框与柔和背景 */
.runtime-banner--local {
  background: var(--aqa-info-bg);
  border-color: var(--aqa-info-border);
}

/* 状态条顶行：左侧模式标签与右侧切换/刷新操作 */
.runtime-banner-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

/* 左侧状态徽章与激活配置名组合 */
.runtime-banner-title-group {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

/* 激活配置名称加粗强调 */
.runtime-config-name {
  font-size: 14px;
  color: var(--aqa-ink-primary);
}

/* 远程激活配置参数三列摘要网格 */
.runtime-meta-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 10px;
}

/* 单个远程运行态摘要块（白底 1px 边框提升可读对比度） */
.runtime-meta-item {
  background: var(--aqa-bg-surface);
  border: 1px solid var(--aqa-border);
  border-radius: var(--aqa-radius-sm);
  padding: 8px 10px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

/* 摘要字段名次级弱化色 */
.meta-label {
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

/* 接口地址与密钥值允许断行防止横向溢出 */
.meta-value {
  color: var(--aqa-ink-primary);
  word-break: break-all;
}

/* 三档生效模型胶囊流式布局 */
.runtime-tier-chips {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}

/* 本地离线确定性引擎说明文案 */
.runtime-local-desc {
  margin: 0;
  font-size: 13px;
  color: var(--aqa-ink-secondary);
  line-height: 1.55;
}

/* -------------------------------------------------------------------------- */
/* 2. 通用白底卡片与 7 套预设快速回填胶囊网格                                      */
/* -------------------------------------------------------------------------- */

/* 企业级浅色白底分区卡片 */
.panel-card {
  background: var(--aqa-bg-surface);
  border: 1px solid var(--aqa-border);
  border-radius: var(--aqa-radius-md);
  padding: 16px 18px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

/* 卡片头部左右分布布局 */
.panel-card-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

/* 卡片图标与中文标题组合 */
.panel-card-title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  font-weight: 600;
  color: var(--aqa-ink-primary);
}

/* 卡片右侧辅助引导说明 */
.panel-card-hint {
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

/* 预设胶囊自适应网格（紧凑抽屉与全页模式均整齐对齐） */
.preset-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(215px, 1fr));
  gap: 10px;
}

/* 抽屉紧凑模式下缩窄最小列宽使预设行分布更均衡 */
.is-compact .preset-grid {
  grid-template-columns: repeat(auto-fill, minmax(188px, 1fr));
}

/* 单个一键预设可点击按钮卡 */
.preset-chip {
  text-align: left;
  background: var(--aqa-bg-subtle);
  border: 1px solid var(--aqa-border);
  border-radius: var(--aqa-radius-sm);
  padding: 10px 12px;
  display: flex;
  flex-direction: column;
  gap: 5px;
  cursor: pointer;
  transition: border-color 0.15s ease, background-color 0.15s ease, box-shadow 0.15s ease;
}

/* 预设悬停态柔和蓝高亮 */
.preset-chip:hover {
  border-color: var(--aqa-primary);
  background: var(--aqa-primary-soft);
}

/* 预设选中态主色描边高亮 */
.preset-chip.is-selected {
  border-color: var(--aqa-primary);
  background: var(--aqa-primary-soft);
  box-shadow: 0 0 0 1px var(--aqa-primary);
}

/* 预设标题与密钥标记同行对齐 */
.preset-chip-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

/* 预设中文名称 */
.preset-chip-name {
  font-size: 13px;
  color: var(--aqa-ink-primary);
}

/* 预设 Base URL 单行省略展示 */
.preset-chip-url {
  color: var(--aqa-ink-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 选中预设后展示的中文场景说明提示栏 */
.preset-guidance {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  border-radius: var(--aqa-radius-sm);
  background: var(--aqa-primary-soft);
  border: 1px solid #bfdbfe;
  font-size: 12px;
  color: var(--aqa-ink-secondary);
}

/* -------------------------------------------------------------------------- */
/* 3. 新建 / 编辑配置表单、三档模型映射与连通性探针反馈卡                           */
/* -------------------------------------------------------------------------- */

/* 表单字段纵向排布 */
.config-form {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

/* 双列等宽输入网格 */
.form-grid-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}

/* 三列等宽模型映射与超参网格 */
.form-grid-3 {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 14px;
}

/* 抽屉紧凑态或窄屏自动折叠为单列/双列避免输入框挤压 */
.is-compact .form-grid-3 {
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
}

/* 窄屏断点下统一折叠为单列确保可访问性 */
@media (max-width: 900px) {
  .form-grid-2,
  .form-grid-3 {
    grid-template-columns: 1fr;
  }
}

/* 密钥标签行（并排展示已加密脱敏掩码） */
.key-label-row {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

/* 输入项底部中文说明（不低于 12px） */
.field-helper {
  margin-top: 4px;
  font-size: 12px;
  color: var(--aqa-ink-muted);
  display: flex;
  align-items: center;
  gap: 5px;
  line-height: 1.45;
}

/* 自定义请求头 JSON 语法错误告警文案 */
.field-error {
  margin-top: 5px;
  font-size: 12px;
  color: var(--aqa-danger);
  display: flex;
  align-items: center;
  gap: 5px;
}

/* 三档模型路由分组浅灰底块 */
.tier-mapping-box {
  background: var(--aqa-bg-subtle);
  border: 1px solid var(--aqa-border);
  border-radius: var(--aqa-radius-sm);
  padding: 12px 14px 4px;
  margin-bottom: 10px;
}

.tier-mapping-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--aqa-ink-primary);
  margin-bottom: 10px;
}

/* 高级设置折叠区上下细分割线 */
.advanced-collapse {
  border-top: 1px solid var(--aqa-border);
  border-bottom: 1px solid var(--aqa-border);
  margin-bottom: 12px;
}

.collapse-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 500;
  color: var(--aqa-ink-secondary);
}

.advanced-grid {
  padding-top: 8px;
}

/* 本地启发式回退开关与中文说明水平对齐 */
.switch-row {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 32px;
}

.switch-label {
  font-size: 12px;
  color: var(--aqa-ink-secondary);
}

/* 底部动作条：左侧连通测试档位，右侧保存与启用按钮 */
.form-action-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding-top: 4px;
}

/* 左侧探针档位下拉与一键测试按钮组 */
.probe-action-group {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.probe-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--aqa-ink-secondary);
}

/* 连通性实时探针结果反馈卡片（完整 1px 语义边框，无装饰色条） */
.probe-result-card {
  border-radius: var(--aqa-radius-sm);
  border: 1px solid var(--aqa-border);
  padding: 12px 14px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

/* 探针通过态浅绿语义卡片 */
.probe-result-card--ok {
  background: var(--aqa-success-bg);
  border-color: var(--aqa-success-border);
}

/* 探针失败态浅红语义卡片 */
.probe-result-card--fail {
  background: var(--aqa-danger-bg);
  border-color: var(--aqa-danger-border);
}

/* 探针卡片首行：结论图标与 HTTP 状态码/延迟胶囊 */
.probe-result-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.probe-result-status {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: var(--aqa-ink-primary);
}

/* 中文诊断摘要文案 */
.probe-result-message {
  margin: 0;
  font-size: 13px;
  color: var(--aqa-ink-primary);
  line-height: 1.5;
}

/* 探测模型、实际请求端点与回复预览纵向排布 */
.probe-result-meta {
  display: flex;
  flex-direction: column;
  gap: 4px;
  color: var(--aqa-ink-secondary);
}

.probe-reply-preview {
  font-size: 12px;
  color: var(--aqa-success);
  font-weight: 500;
}

/* -------------------------------------------------------------------------- */
/* 4. 已保存模型配置台账表格单元格样式                                           */
/* -------------------------------------------------------------------------- */

/* 配置名称与协议胶囊纵向排版 */
.config-name-cell {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 5px;
}

.config-name-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.config-proto-pill {
  font-weight: 500;
}

/* 接口地址与脱敏密钥单元格 */
.endpoint-cell {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.endpoint-url {
  color: var(--aqa-ink-primary);
  word-break: break-all;
}

.key-mask-text {
  color: var(--aqa-ink-muted);
}

/* 三档模型摘要紧凑三行对齐 */
.tier-summary-cell {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.tier-summary-line {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
}

/* 固定 64px 档位前缀保证三行模型名左对齐 */
.tier-summary-tag {
  min-width: 64px;
  color: var(--aqa-ink-muted);
  font-size: 12px;
}

/* 最近连通测试结果与延迟单元格 */
.test-status-cell {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.test-status-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.latency-text {
  font-size: 12px;
  font-weight: 600;
  color: var(--aqa-ink-secondary);
}

.tested-at-text {
  font-size: 12px;
  color: var(--aqa-ink-muted);
}

/* 最近诊断文案最多展示两行，悬停查看全文 */
.tested-msg-text {
  font-size: 12px;
  color: var(--aqa-ink-secondary);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

/* 行内操作按钮组流式排列 */
.row-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

/* 当前生效配置行的非交互式绿色确认文案 */
.active-action-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--aqa-success);
  padding: 0 4px;
}
</style>

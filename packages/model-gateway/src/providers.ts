/**
 * Concrete {@link ModelProvider} adapters for external LLM HTTP APIs and the
 * built-in deterministic offline heuristic engine.
 * Uses lightweight direct `undici` HTTP requests rather than heavy vendor SDKs
 * to keep startup fast, enforce uniform headers/body timeouts, and support
 * enterprise OpenAI/Anthropic/Gemini proxy `baseUrl` overrides cleanly.
 */
import { request as undiciRequest } from 'undici';
import { estimateCostUsd, estimateTokenCount } from './budget';
import type {
  CompletionRequest,
  CompletionResponse,
  ModelProvider,
  ModelProviderKind,
  ModelTier,
} from './types';

/**
 * Normalized OpenAI-compatible URL components produced by {@link normalizeOpenAIBaseUrl}.
 */
export interface NormalizedOpenAIEndpoint {
  /** Canonical base URL with trailing slashes and `/chat/completions` suffix removed. */
  baseUrl: string;
  /** Full Chat Completions POST endpoint (`${baseUrl}/chat/completions`). */
  completionsEndpoint: string;
}

/**
 * Normalizes an OpenAI-compatible `baseUrl` by trimming whitespace, stripping
 * trailing slashes, and removing any trailing `/chat/completions` segment so
 * callers never send requests to `/chat/completions/chat/completions`.
 * @param rawBaseUrl User-supplied or env-supplied OpenAI-compatible base URL.
 * @returns Canonical `{ baseUrl, completionsEndpoint }` pair.
 */
export function normalizeOpenAIBaseUrl(rawBaseUrl: string): NormalizedOpenAIEndpoint {
  const trimmed = rawBaseUrl.trim().replace(/\/+$/, '');
  // Strip accidental `/chat/completions` suffix (case-insensitive) and any remaining slash.
  const baseUrl = trimmed.replace(/\/chat\/completions$/i, '').replace(/\/+$/, '');
  return {
    baseUrl,
    completionsEndpoint: baseUrl ? `${baseUrl}/chat/completions` : '',
  };
}

/**
 * Sanitizes caller-provided custom HTTP headers for safe forwarding via `undici`.
 * Lowercases header names to avoid duplicate case-variant headers and rejects
 * empty names or CR/LF characters.
 * @param extraHeaders Optional custom header map.
 * @returns Sanitized shallow map of lowercase header names to trimmed values.
 */
function sanitizeExtraHeaders(
  extraHeaders?: Record<string, string>
): Record<string, string> {
  const sanitized: Record<string, string> = {};
  if (!extraHeaders) {
    return sanitized;
  }
  for (const [rawKey, rawVal] of Object.entries(extraHeaders)) {
    const key = rawKey.trim().toLowerCase();
    if (!key || typeof rawVal !== 'string') {
      continue;
    }
    // Guard against header injection by stripping CR/LF characters.
    const val = rawVal.replace(/[\r\n]+/g, '').trim();
    if (val.length > 0) {
      sanitized[key] = val;
    }
  }
  return sanitized;
}

/**
 * Normalizes optional per-tier model overrides by trimming whitespace and omitting blank values.
 * @param models Optional partial map of capability tier to model ID.
 * @returns Cleaned partial tier model map.
 */
function sanitizeTierModels(
  models?: Partial<Record<ModelTier, string>>
): Partial<Record<ModelTier, string>> {
  const cleaned: Partial<Record<ModelTier, string>> = {};
  if (!models) {
    return cleaned;
  }
  for (const tier of ['REASONING', 'ECONOMICAL', 'VISION'] as const) {
    const candidate = models[tier]?.trim();
    if (candidate) {
      cleaned[tier] = candidate;
    }
  }
  return cleaned;
}

/**
 * Extracts readable text content from an OpenAI-compatible `choices[0].message` payload.
 * Handles plain strings, multipart text-block arrays, and `reasoning_content` / `reasoning`
 * fallbacks returned by reasoning-centric compatible gateways (e.g., DeepSeek-R1 / deepseek-v4-pro).
 * @param message OpenAI choice message object.
 * @returns Extracted text string (empty string if absent).
 */
function extractOpenAIMessageText(message?: {
  content?: string | Array<{ type?: string; text?: string }> | null;
  reasoning_content?: string | null;
  reasoning?: string | null;
}): string {
  if (!message) {
    return '';
  }
  if (typeof message.content === 'string') {
    const text = message.content;
    if (text.trim().length > 0) {
      return text;
    }
  } else if (Array.isArray(message.content)) {
    const joined = message.content
      .map((part) => (typeof part?.text === 'string' ? part.text : ''))
      .join('')
      .trim();
    if (joined.length > 0) {
      return joined;
    }
  }
  // Gracefully fall back to reasoning_content (or reasoning) when content is null/empty.
  if (typeof message.reasoning_content === 'string' && message.reasoning_content.trim().length > 0) {
    return message.reasoning_content;
  }
  if (typeof message.reasoning === 'string' && message.reasoning.trim().length > 0) {
    return message.reasoning;
  }
  return '';
}

/**
 * Quick-start provider template surfaced in Console Web and Platform API
 * for one-click OpenAI-compatible endpoint onboarding.
 */
export interface OpenAICompatiblePreset {
  /** Stable preset identifier (e.g., `'deepseek'`, `'ollama'`). */
  id: string;
  /** Chinese-labeled display name shown in the model configuration UI. */
  name: string;
  /** Provider backend kind used by {@link ModelGateway}. */
  providerKind: ModelProviderKind;
  /** Concise Chinese guidance explaining when to pick this preset. */
  description: string;
  /** Default OpenAI-compatible base URL (typically ending with `/v1`). */
  baseUrl: string;
  /** Default model ID for the `REASONING` capability tier. */
  reasoningModel: string;
  /** Default model ID for the `ECONOMICAL` capability tier. */
  economicalModel: string;
  /** Default model ID for the `VISION` capability tier. */
  visionModel: string;
  /** Whether an API Key is normally required (`false` for local Ollama). */
  requiresApiKey: boolean;
  /** Recommended HTTP timeout in milliseconds for this gateway. */
  timeoutMs: number;
  /** Recommended session total-token ceiling. */
  maxTotalTokens: number;
}

/**
 * Seven curated Chinese-labeled OpenAI-compatible provider presets covering
 * major cloud vendors, local Ollama inference, and enterprise intranet gateways.
 */
export const OPENAI_COMPATIBLE_PRESETS: readonly OpenAICompatiblePreset[] = [
  {
    id: 'openai',
    name: 'OpenAI 官方',
    providerKind: 'openai',
    description: 'OpenAI 官方 Chat Completions 接口，支持推理、经济与多模态视觉三层路由',
    baseUrl: 'https://api.openai.com/v1',
    reasoningModel: 'gpt-4.1',
    economicalModel: 'gpt-4.1-mini',
    visionModel: 'gpt-4.1',
    requiresApiKey: true,
    timeoutMs: 30_000,
    maxTotalTokens: 200_000,
  },
  {
    id: 'deepseek',
    name: 'DeepSeek',
    providerKind: 'openai',
    description: 'DeepSeek 官方 OpenAI 兼容接口，推理层使用 deepseek-reasoner，经济层使用 deepseek-chat',
    baseUrl: 'https://api.deepseek.com/v1',
    reasoningModel: 'deepseek-reasoner',
    economicalModel: 'deepseek-chat',
    visionModel: 'deepseek-chat',
    requiresApiKey: true,
    timeoutMs: 45_000,
    maxTotalTokens: 200_000,
  },
  {
    id: 'dashscope',
    name: '通义千问 DashScope',
    providerKind: 'openai',
    description: '阿里云百炼 DashScope OpenAI 兼容模式，内置 Qwen-Max / Qwen-Plus / Qwen-VL-Max',
    baseUrl: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
    reasoningModel: 'qwen-max',
    economicalModel: 'qwen-plus',
    visionModel: 'qwen-vl-max',
    requiresApiKey: true,
    timeoutMs: 30_000,
    maxTotalTokens: 200_000,
  },
  {
    id: 'zhipu',
    name: '智谱 GLM',
    providerKind: 'openai',
    description: '智谱开放平台 OpenAI 兼容接口，覆盖 GLM-4-Plus、GLM-4-Flash 与 GLM-4V-Plus',
    baseUrl: 'https://open.bigmodel.cn/api/paas/v4',
    reasoningModel: 'glm-4-plus',
    economicalModel: 'glm-4-flash',
    visionModel: 'glm-4v-plus',
    requiresApiKey: true,
    timeoutMs: 30_000,
    maxTotalTokens: 200_000,
  },
  {
    id: 'moonshot',
    name: 'Moonshot Kimi',
    providerKind: 'openai',
    description: '月之暗面 Kimi OpenAI 兼容接口，适合长上下文需求解析与业务规则建模',
    baseUrl: 'https://api.moonshot.cn/v1',
    reasoningModel: 'moonshot-v1-32k',
    economicalModel: 'moonshot-v1-8k',
    visionModel: 'moonshot-v1-32k-vision-preview',
    requiresApiKey: true,
    timeoutMs: 30_000,
    maxTotalTokens: 200_000,
  },
  {
    id: 'ollama',
    name: 'Ollama 本地',
    providerKind: 'openai',
    description: '本地或内网私有化 Ollama OpenAI 兼容端点，无需外部 API Key 即可零出网运行',
    baseUrl: 'http://127.0.0.1:11434/v1',
    reasoningModel: 'qwen2.5:14b',
    economicalModel: 'qwen2.5:7b',
    visionModel: 'llama3.2-vision:11b',
    requiresApiKey: false,
    timeoutMs: 60_000,
    maxTotalTokens: 200_000,
  },
  {
    id: 'custom-enterprise',
    name: '自定义企业 OpenAI 兼容网关',
    providerKind: 'openai',
    description: '公司内网自建 OneAPI / LiteLLM / vLLM / Higress 等 OpenAI 协议兼容聚合网关',
    baseUrl: 'https://llm-gateway.internal/v1',
    reasoningModel: 'gpt-4.1',
    economicalModel: 'gpt-4.1-mini',
    visionModel: 'gpt-4.1',
    requiresApiKey: true,
    timeoutMs: 30_000,
    maxTotalTokens: 200_000,
  },
] as const;

/**
 * Computes an estimated total prompt token count across all messages in a request.
 * Used both by the offline provider and as a fallback when an HTTP proxy omits usage metadata.
 * @param req Completion request whose message contents should be summed.
 * @returns Estimated cumulative prompt tokens.
 */
function sumPromptTokens(req: CompletionRequest): number {
  return req.messages.reduce((acc, m) => acc + estimateTokenCount(m.content), 0);
}

/**
 * Deterministic Local Heuristic/AST Fallback Provider.
 * Runs cleanly with zero external LLM API keys or network calls, enabling:
 * - Reproducible CI, unit, and air-gapped QA runs with `$0` inference spend.
 * - Automatic graceful degradation when upstream cloud providers time out or fail.
 * - Domain-aware structured JSON synthesis keyed off {@link CompletionRequest.taskHint}.
 */
export class LocalHeuristicProvider implements ModelProvider {
  /** Provider discriminator registered under `'local-heuristic'`. */
  public readonly kind = 'local-heuristic' as const;
  /** Human-readable provider display name. */
  public readonly name = 'AQA Deterministic Local Heuristic Provider';

  /**
   * Always returns `true` because the heuristic engine requires no external credentials.
   * @returns `true` unconditionally.
   */
  public isConfigured(): boolean {
    return true;
  }

  /**
   * Maps each logical tier to a distinct synthetic model tag so telemetry
   * preserves tier attribution even during offline fallback execution.
   * @param tier Requested capability tier.
   * @returns Synthetic local heuristic model identifier.
   */
  public defaultModelForTier(tier: ModelTier): string {
    switch (tier) {
      case 'REASONING':
        return 'aqa-heuristic-reasoning-v1';
      case 'VISION':
        return 'aqa-heuristic-vision-v1';
      case 'ECONOMICAL':
      default:
        return 'aqa-heuristic-fast-v1';
    }
  }

  /**
   * Evaluates a completion request locally using deterministic keyword and hint rules.
   * Stamps `fallbackUsed: true` and `finishReason: 'fallback'` so downstream audit logs
   * clearly distinguish heuristic synthesis from live LLM inference.
   * @param req Normalized completion request.
   * @param model Resolved local heuristic model identifier.
   * @returns Deterministic completion response with `$0` estimated cost.
   */
  public async complete(
    req: CompletionRequest,
    model: string
  ): Promise<CompletionResponse> {
    const start = Date.now();
    const tier: ModelTier = req.tier ?? 'ECONOMICAL';
    const combinedPrompt = req.messages.map((m) => m.content).join('\n');
    // Inspect the latest user turn rather than system instructions so boilerplate
    // system prompts do not falsely trigger stage or defect-category heuristics.
    const userPrompt =
      [...req.messages].reverse().find((m) => m.role === 'user')?.content ??
      combinedPrompt;

    const content =
      req.responseFormat === 'json'
        ? JSON.stringify(this.buildStructuredHeuristic(req.taskHint, userPrompt))
        : this.buildTextHeuristic(req.taskHint, userPrompt);

    const promptTokens = sumPromptTokens(req);
    const completionTokens = estimateTokenCount(content);

    return {
      content,
      provider: 'local-heuristic',
      model,
      tier,
      usage: {
        promptTokens,
        completionTokens,
        totalTokens: promptTokens + completionTokens,
        estimatedCostUsd: 0,
      },
      // Clamp latency to >= 1ms so downstream timing ratios never divide by zero.
      latencyMs: Math.max(1, Date.now() - start),
      fallbackUsed: true,
      finishReason: 'fallback',
    };
  }

  /**
   * Produces schema-aligned JSON objects for known QA agent tasks (`intent`/`plan`,
   * `root-cause`/`defect`, `risk`, `coverage`/`audit`) using bilingual EN/ZH regexes.
   * @param taskHint Optional agent task discriminator from the request.
   * @param prompt Latest user prompt text to classify.
   * @returns Plain object ready for `JSON.stringify` and downstream Zod validation.
   */
  private buildStructuredHeuristic(
    taskHint: string | undefined,
    prompt: string
  ): Record<string, unknown> {
    const lower = prompt.toLowerCase();
    const hint = (taskHint ?? '').toLowerCase();

    // Branch 1: QA Supervisor intent parsing and multi-stage workflow planning.
    if (hint.includes('intent') || hint.includes('supervisor') || hint.includes('plan')) {
      const stages: string[] = [];
      const strategies: string[] = [];
      const personas: string[] = [];

      // Match bilingual stage triggers to determine which pipeline phases to schedule.
      if (/分析|扫描|analyze|scan|模型|model|rule/.test(lower)) {
        stages.push('analyze');
      }
      // Prefer targeted diff testing over full regression when change-impact signals appear.
      if (/diff|变更|pr|提交|commit/.test(lower)) {
        stages.push('test-diff');
      } else if (/测试|验证|回归|功能|权限|一致性|test|verify|security|permission|rbac/.test(lower)) {
        stages.push('test-full');
      }
      if (/探索|巡检|盲区|explore|crawl|deep/.test(lower)) {
        stages.push('explore');
      }
      if (/变异|mutation|自评/.test(lower)) {
        stages.push('mutation');
      }
      if (/发布|上线|release|gate|准入/.test(lower)) {
        stages.push('release-check');
      }
      // Guarantee a sensible end-to-end default pipeline when prompts are generic.
      if (stages.length === 0) {
        stages.push('analyze', 'test-full', 'release-check');
      }

      // Map domain risk keywords to canonical test strategies and adversarial personas.
      if (/权限|rbac|隔离|tenant|越权|security/.test(lower)) {
        strategies.push('SECURITY_ABUSE');
        personas.push('SECURITY_TESTER', 'TENANT_BOUNDARY_PROBE');
      }
      if (/状态|审批|workflow|state|transition/.test(lower)) {
        strategies.push('STATE_TRANSITION', 'WORKFLOW_JOURNEY');
      }
      if (/边界|boundary|等价|equivalence|组合|combinatorial/.test(lower)) {
        strategies.push('EQUIVALENCE_BOUNDARY', 'DECISION_TABLE');
      }
      if (/并发|竞态|concurrency|race|重复|double/.test(lower)) {
        strategies.push('CONCURRENCY_CHAOS');
        personas.push('CONCURRENT_OPERATOR', 'IMPATIENT_USER');
      }
      if (/ai|agent|模型|幻觉|eval|协议/.test(lower)) {
        strategies.push('AI_EXPLORATORY');
      }
      if (strategies.length === 0) {
        strategies.push('WORKFLOW_JOURNEY', 'EQUIVALENCE_BOUNDARY', 'CONTRACT_SCHEMA');
      }
      if (personas.length === 0) {
        personas.push('FIRST_TIME_USER', 'POWER_USER');
      }

      return {
        intentSummary: `Deterministic plan derived from prompt: ${prompt.slice(0, 120)}`,
        // Infer execution mode from the most specific scheduled stage combination.
        mode: stages.includes('explore') && !stages.includes('test-full')
          ? 'EXPLORATORY'
          : stages.includes('test-diff')
            ? 'CHANGE_IMPACT'
            : stages.includes('mutation') && stages.length === 1
              ? 'MUTATION'
              : 'PROMPT_DRIVEN',
        stages,
        strategies: Array.from(new Set(strategies)),
        personas: Array.from(new Set(personas)),
        confidence: 0.86,
      };
    }

    // Branch 2: Bug Investigator defect classification and root-cause triage.
    if (hint.includes('root-cause') || hint.includes('investigate') || hint.includes('defect')) {
      // Ordered from highest-severity security/reliability signals down to generic functional faults.
      let category = 'FUNCTIONAL';
      if (/401|403|rbac|permission|tenant|越权|权限/.test(lower)) {
        category = 'SECURITY_PERMISSION';
      } else if (/500|timeout|econnrefused|crash/.test(lower)) {
        category = 'PERFORMANCE_RELIABILITY';
      } else if (/schema|contract|validation|400|422/.test(lower)) {
        category = 'API_CONTRACT';
      } else if (/race|deadlock|concurrent|duplicate|幂等/.test(lower)) {
        category = 'CONCURRENCY_RACE';
      } else if (/invariant|rule|drift|mismatch|公式|一致/.test(lower)) {
        category = 'BUSINESS_RULE_VIOLATION';
      } else if (/sql|db|null|constraint|foreign key|data/.test(lower)) {
        category = 'DATA_INTEGRITY';
      }

      return {
        category,
        rootCause: `Deterministic heuristic root-cause analysis matched ${category} failure indicators in captured execution evidence.`,
        confidence: 0.78,
        suggestedFix: `Inspect handler validation, permission guards, and state invariants associated with ${category}.`,
        homologousRiskKeywords: [category.toLowerCase()],
      };
    }

    // Branch 3: Risk Analyst prioritization weights and focus targets.
    if (hint.includes('risk')) {
      return {
        priorityFactors: ['financial_or_rbac_sensitivity', 'recent_diff_impact', 'unverified_rules', 'open_defect_density'],
        recommendedFocus: ['P0_AUTH_AND_TENANT_ISOLATION', 'STATE_TRANSITION_GUARDS', 'CORE_WORKFLOW_CONSISTENCY'],
        confidence: 0.85,
      };
    }

    // Branch 3.5: Autonomous exploration action-planning fallback (`explore-next-action`).
    if (hint.includes('explore-next-action')) {
      return {
        selectedIndices: [0, 1],
        reason: '本地启发式兜底决策：优先探索靠前的高风险业务菜单与核心页面路径。',
      };
    }

    // Branch 3.6: Autonomous exploration semantic audit fallback (`explore-semantic-audit`).
    if (hint.includes('explore-semantic-audit')) {
      return {
        summary: '本地启发式兜底模式：未启用远程推理模型，已保留页面基础运行时巡检结果。',
        findings: [],
      };
    }

    // Branch 4: Coverage Auditor blind-spot remediation recommendations.
    if (hint.includes('coverage') || hint.includes('audit')) {
      return {
        assessment: 'Computed deterministic coverage audit strictly against discovered project scope.',
        blindSpotRemediation: [
          'Add negative permission boundary tests for privileged endpoints',
          'Add state-machine invalid transition tests',
          'Verify database read-only post-condition invariants for critical writes',
        ],
        confidence: 0.88,
      };
    }

    // Generic structured fallback extracting up to 12 deduplicated bilingual tokens.
    return {
      ok: true,
      mode: 'local-heuristic',
      summary: `Deterministic heuristic evaluation completed for task "${taskHint ?? 'generic'}".`,
      extractedKeywords: Array.from(
        new Set(
          prompt
            .split(/[^a-zA-Z0-9_\u4e00-\u9fa5-]+/)
            .filter((t) => t.length >= 3)
            .slice(0, 12)
        )
      ),
      confidence: 0.8,
    };
  }

  /**
   * Produces a concise plain-text fallback summary when `responseFormat !== 'json'`.
   * @param taskHint Optional agent task label prepended for traceability.
   * @param prompt Latest user prompt text (collapsed to a single-line excerpt).
   * @returns Deterministic diagnostic string.
   */
  private buildTextHeuristic(taskHint: string | undefined, prompt: string): string {
    const label = taskHint ? `[${taskHint}] ` : '';
    const snippet = prompt.replace(/\s+/g, ' ').trim().slice(0, 180);
    return `${label}Deterministic local heuristic analysis completed for input: "${snippet}".`;
  }
}

/**
 * Constructor options for {@link OpenAICompatibleProvider}.
 */
export interface OpenAICompatibleProviderOptions {
  /** Bearer API key; omit for local gateways when `allowEmptyApiKey` is `true`. */
  apiKey?: string;
  /** Base URL (with or without trailing `/` or `/chat/completions`). */
  baseUrl?: string;
  /** HTTP headers/body timeout in milliseconds (defaults to `45_000`). */
  timeoutMs?: number;
  /** Optional custom HTTP headers merged onto every Chat Completions request. */
  extraHeaders?: Record<string, string>;
  /** Optional per-tier concrete model ID overrides (`REASONING`, `ECONOMICAL`, `VISION`). */
  models?: Partial<Record<ModelTier, string>>;
  /** When `true`, allows unauthenticated requests (e.g., local Ollama / intranet gateways). */
  allowEmptyApiKey?: boolean;
  /** Optional display name overriding the default provider label. */
  name?: string;
}

/**
 * OpenAI Chat Completions HTTP adapter.
 * Supports OpenAI official APIs as well as any OpenAI-compatible vendor or enterprise
 * gateway (DeepSeek, DashScope, Zhipu GLM, Moonshot, Ollama, LiteLLM, vLLM) with custom
 * `baseUrl`, `extraHeaders`, and per-tier `models` mapping.
 */
export class OpenAICompatibleProvider implements ModelProvider {
  /** Provider discriminator registered under `'openai'`. */
  public readonly kind = 'openai' as const;
  /** Human-readable provider display name. */
  public readonly name: string;
  private readonly apiKey: string;
  private readonly baseUrl: string;
  private readonly completionsEndpoint: string;
  private readonly timeoutMs: number;
  private readonly extraHeaders: Record<string, string>;
  private readonly models: Partial<Record<ModelTier, string>>;
  private readonly allowEmptyApiKey: boolean;

  /**
   * Constructs an OpenAI-compatible HTTP provider using explicit options or env fallbacks.
   * @param options Optional API key, base URL, timeout, custom headers, and per-tier models.
   */
  constructor(options: OpenAICompatibleProviderOptions = {}) {
    this.name = options.name?.trim() || 'OpenAI-Compatible HTTP Provider';
    this.apiKey = (options.apiKey ?? process.env.OPENAI_API_KEY ?? '').trim();
    const rawBaseUrl =
      options.baseUrl ??
      process.env.OPENAI_BASE_URL ??
      'https://api.openai.com/v1';
    const normalized = normalizeOpenAIBaseUrl(rawBaseUrl);
    this.baseUrl = normalized.baseUrl;
    this.completionsEndpoint = normalized.completionsEndpoint;
    this.timeoutMs = options.timeoutMs ?? 45_000;
    this.extraHeaders = sanitizeExtraHeaders(options.extraHeaders);
    this.models = sanitizeTierModels(options.models);
    this.allowEmptyApiKey = options.allowEmptyApiKey === true;
  }

  /**
   * Returns `true` when credentials are present, or when `allowEmptyApiKey` is
   * explicitly enabled alongside a valid `baseUrl` (e.g., local Ollama).
   * @returns Whether this provider can issue Chat Completions requests.
   */
  public isConfigured(): boolean {
    return (
      this.apiKey.length > 0 ||
      (this.allowEmptyApiKey && this.baseUrl.length > 0)
    );
  }

  /**
   * Returns the normalized base URL configured on this adapter.
   * @returns Canonical base URL without trailing slash or `/chat/completions`.
   */
  public getBaseUrl(): string {
    return this.baseUrl;
  }

  /**
   * Indicates whether a non-empty API key is loaded in memory for this adapter.
   * @returns `true` if a Bearer API key is configured.
   */
  public hasApiKey(): boolean {
    return this.apiKey.length > 0;
  }

  /**
   * Resolves the concrete OpenAI-compatible model per tier.
   * Precedence: constructor `models[tier]` -> `AQA_OPENAI_{TIER}_MODEL` env -> built-in defaults.
   * @param tier Requested capability tier.
   * @returns Concrete model identifier.
   */
  public defaultModelForTier(tier: ModelTier): string {
    const explicit = this.models[tier];
    if (explicit) {
      return explicit;
    }
    switch (tier) {
      case 'REASONING':
        return process.env.AQA_OPENAI_REASONING_MODEL ?? 'gpt-4.1';
      case 'VISION':
        return process.env.AQA_OPENAI_VISION_MODEL ?? 'gpt-4.1';
      case 'ECONOMICAL':
      default:
        return process.env.AQA_OPENAI_ECONOMICAL_MODEL ?? 'gpt-4.1-mini';
    }
  }

  /**
   * Executes a chat completion against `${baseUrl}/chat/completions`.
   * Translates multimodal attachments into `image_url` data URIs, merges optional
   * custom `extraHeaders`, and falls back to local token estimation when proxies omit `usage`.
   * @param req Normalized completion request.
   * @param model Concrete model identifier resolved by the gateway.
   * @returns Normalized completion response with usage and cost metrics.
   * @throws {Error} On non-2xx HTTP status codes or network/timeout errors.
   */
  public async complete(
    req: CompletionRequest,
    model: string
  ): Promise<CompletionResponse> {
    const start = Date.now();
    const tier: ModelTier = req.tier ?? 'ECONOMICAL';
    // Expand messages with images into OpenAI's multipart content array; keep text-only messages flat.
    const messages = req.messages.map((m) => {
      if (m.images && m.images.length > 0) {
        return {
          role: m.role,
          content: [
            { type: 'text', text: m.content },
            ...m.images.map((img) => ({
              type: 'image_url',
              image_url: { url: `data:${img.mimeType};base64,${img.base64}` },
            })),
          ],
        };
      }
      return { role: m.role, content: m.content };
    });

    // Default to low temperature (0.1) so QA planning and assertions remain repeatable.
    const payload: Record<string, unknown> = {
      model,
      messages,
      temperature: req.temperature ?? 0.1,
    };
    if (req.maxTokens) payload.max_tokens = req.maxTokens;
    if (req.responseFormat === 'json') {
      payload.response_format = { type: 'json_object' };
    }

    // Apply custom gateway headers first so standard content-type and Bearer auth stay well-formed.
    const headers: Record<string, string> = {
      ...this.extraHeaders,
      'content-type': 'application/json',
    };
    if (this.apiKey.length > 0) {
      headers.authorization = `Bearer ${this.apiKey}`;
    }

    // Helper issuing a single POST request to `${baseUrl}/chat/completions` with configured timeouts.
    const executeChatCompletion = async (
      requestBody: Record<string, unknown>
    ): Promise<{ statusCode: number; bodyText: string }> => {
      const response = await undiciRequest(this.completionsEndpoint, {
        method: 'POST',
        headers,
        body: JSON.stringify(requestBody),
        headersTimeout: this.timeoutMs,
        bodyTimeout: this.timeoutMs,
      });
      const text = await response.body.text();
      return { statusCode: response.statusCode, bodyText: text };
    };

    let { statusCode, bodyText } = await executeChatCompletion(payload);

    // Some reasoning and OpenAI-compatible models (e.g., DeepSeek reasoning endpoints) reject
    // `response_format: { type: 'json_object' }` with HTTP 400. Retry once cleanly without it.
    if (statusCode === 400 && payload.response_format !== undefined) {
      const retryPayload: Record<string, unknown> = { ...payload };
      delete retryPayload.response_format;
      ({ statusCode, bodyText } = await executeChatCompletion(retryPayload));
    }

    if (statusCode < 200 || statusCode >= 300) {
      throw new Error(`OpenAI provider error (${statusCode}): ${bodyText.slice(0, 300)}`);
    }

    const parsed = JSON.parse(bodyText) as {
      choices?: Array<{
        message?: {
          content?: string | Array<{ type?: string; text?: string }> | null;
          reasoning_content?: string | null;
          reasoning?: string | null;
        };
        finish_reason?: string;
      }>;
      usage?: { prompt_tokens?: number; completion_tokens?: number; total_tokens?: number };
    };
    const content = extractOpenAIMessageText(parsed.choices?.[0]?.message);
    // Prefer exact upstream token usage counters whenever numeric values are returned;
    // fall back to deterministic estimation only when a proxy omits usage telemetry.
    const rawPromptTokens = parsed.usage?.prompt_tokens;
    const rawCompletionTokens = parsed.usage?.completion_tokens;
    const rawTotalTokens = parsed.usage?.total_tokens;
    const promptTokens =
      typeof rawPromptTokens === 'number' && Number.isFinite(rawPromptTokens)
        ? rawPromptTokens
        : sumPromptTokens(req);
    const completionTokens =
      typeof rawCompletionTokens === 'number' && Number.isFinite(rawCompletionTokens)
        ? rawCompletionTokens
        : estimateTokenCount(content);
    const totalTokens =
      typeof rawTotalTokens === 'number' && Number.isFinite(rawTotalTokens)
        ? rawTotalTokens
        : promptTokens + completionTokens;

    return {
      content,
      provider: 'openai',
      model,
      tier,
      usage: {
        promptTokens,
        completionTokens,
        totalTokens,
        estimatedCostUsd: estimateCostUsd(tier, 'openai', promptTokens, completionTokens),
      },
      latencyMs: Math.max(1, Date.now() - start),
      fallbackUsed: false,
      finishReason: parsed.choices?.[0]?.finish_reason === 'length' ? 'length' : 'stop',
      raw: parsed,
    };
  }
}

/**
 * Input parameters for {@link testOpenAICompatibleConnection}.
 */
export interface OpenAICompatibleConnectionTestInput {
  /** Base URL of the OpenAI-compatible gateway (e.g., `https://api.deepseek.com/v1`). */
  baseUrl: string;
  /** Optional API key sent as `Authorization: Bearer <apiKey>`. */
  apiKey?: string;
  /** Concrete model ID to probe (e.g., `deepseek-chat`, `gpt-4.1-mini`). */
  model: string;
  /** Optional custom HTTP headers required by enterprise gateways. */
  extraHeaders?: Record<string, string>;
  /** Probe timeout in milliseconds (defaults to `15_000`). */
  timeoutMs?: number;
}

/**
 * Structured connectivity probe result returned by {@link testOpenAICompatibleConnection}.
 * Always carries a Chinese diagnostic {@link message} suitable for direct display in Console Web.
 */
export interface OpenAICompatibleConnectionTestResult {
  /** `true` when the gateway returned HTTP 2xx with a valid OpenAI `choices` payload. */
  ok: boolean;
  /** HTTP status code returned by the target endpoint, when a response was received. */
  statusCode?: number;
  /** Round-trip probe latency in milliseconds (clamped to >= 1ms). */
  latencyMs: number;
  /** Model identifier echoed by the gateway or requested in the probe. */
  model: string;
  /** Normalized Chat Completions POST endpoint URL that was probed. */
  endpoint: string;
  /** Truncated single-line excerpt of the model's reply on successful probes. */
  replyPreview?: string;
  /** Human-readable Chinese diagnostic summary explaining success or exact failure reason. */
  message: string;
}

/**
 * Extracts a concise error detail snippet from an upstream HTTP error body
 * (handling both OpenAI `{ error: { message } }` JSON envelopes and raw text).
 * @param bodyText Raw HTTP response body text.
 * @returns Shortened single-line excerpt for appending to diagnostic messages.
 */
function extractUpstreamErrorSnippet(bodyText: string): string {
  const trimmed = bodyText.trim();
  if (!trimmed) {
    return '';
  }
  try {
    const parsed = JSON.parse(trimmed) as {
      error?: { message?: string } | string;
      message?: string;
    };
    const msg =
      typeof parsed.error === 'string'
        ? parsed.error
        : parsed.error?.message ?? parsed.message;
    if (typeof msg === 'string' && msg.trim().length > 0) {
      return msg.replace(/\s+/g, ' ').trim().slice(0, 160);
    }
  } catch {
    // Non-JSON error body; fall through to plain-text excerpt.
  }
  return trimmed.replace(/\s+/g, ' ').slice(0, 160);
}

/**
 * Classifies network/transport exceptions thrown by `undici` into clear Chinese diagnostics.
 * @param error Caught transport or timeout exception.
 * @param timeoutMs Effective timeout threshold in milliseconds.
 * @returns Chinese diagnostic message identifying timeout, DNS, connection, or TLS errors.
 */
function formatConnectionErrorChinese(error: unknown, timeoutMs: number): string {
  const errObj = error as {
    name?: string;
    code?: string;
    message?: string;
    cause?: { code?: string; message?: string };
  };
  const code = String(errObj?.code ?? errObj?.cause?.code ?? '');
  const name = String(errObj?.name ?? '');
  const rawMsg = String(errObj?.message ?? errObj?.cause?.message ?? error);

  if (
    name === 'AbortError' ||
    name === 'TimeoutError' ||
    code === 'UND_ERR_HEADERS_TIMEOUT' ||
    code === 'UND_ERR_BODY_TIMEOUT' ||
    code === 'UND_ERR_CONNECT_TIMEOUT' ||
    /timeout|aborted/i.test(rawMsg)
  ) {
    return `连接超时（超过 ${timeoutMs}ms）：请检查网络连通性、代理设置或适当调大超时时间`;
  }

  if (code === 'ENOTFOUND' || code === 'EAI_AGAIN') {
    return '无法连接目标地址：域名解析失败，请检查 Base URL 是否拼写正确';
  }

  if (code === 'ECONNREFUSED') {
    return '无法连接目标地址：目标端口拒绝连接，请确认服务已启动且地址端口正确';
  }

  if (
    code.startsWith('CERT_') ||
    code.startsWith('ERR_TLS_') ||
    code === 'UNABLE_TO_VERIFY_LEAF_SIGNATURE' ||
    code === 'DEPTH_ZERO_SELF_SIGNED_CERT'
  ) {
    return '无法连接目标地址：HTTPS 证书校验失败，请检查网关 TLS 证书配置';
  }

  return `无法连接目标地址：${rawMsg.slice(0, 160)}`;
}

/**
 * Executes a lightweight live connectivity probe against an OpenAI-compatible
 * `/chat/completions` endpoint using a minimal prompt (`请仅回复 OK`, `max_tokens: 16`,
 * `temperature: 0`). Never throws; always resolves to a structured result with
 * actionable Chinese diagnostic messages for Console Web & CLI feedback.
 * @param input Target endpoint URL, optional API key, model ID, headers, and timeout.
 * @returns Probe outcome with HTTP status, latency, reply preview, and Chinese message.
 */
export async function testOpenAICompatibleConnection(
  input: OpenAICompatibleConnectionTestInput
): Promise<OpenAICompatibleConnectionTestResult> {
  const start = Date.now();
  const trimmedModel = (input.model ?? '').trim();
  const normalized = normalizeOpenAIBaseUrl(input.baseUrl ?? '');
  const endpoint = normalized.completionsEndpoint;

  // Validate URL syntax and scheme before opening a network socket.
  if (!normalized.baseUrl) {
    return {
      ok: false,
      latencyMs: Math.max(1, Date.now() - start),
      model: trimmedModel,
      endpoint: input.baseUrl ?? '',
      message: '接口地址不能为空：请填写完整的 Base URL（通常以 /v1 结尾）',
    };
  }
  try {
    const parsedUrl = new URL(normalized.baseUrl);
    if (parsedUrl.protocol !== 'http:' && parsedUrl.protocol !== 'https:') {
      return {
        ok: false,
        latencyMs: Math.max(1, Date.now() - start),
        model: trimmedModel,
        endpoint,
        message: '接口地址协议无效：仅支持 http:// 或 https:// 开头的地址',
      };
    }
  } catch {
    return {
      ok: false,
      latencyMs: Math.max(1, Date.now() - start),
      model: trimmedModel,
      endpoint,
      message: '接口地址格式无效：请填写合法的 HTTP/HTTPS Base URL',
    };
  }

  if (!trimmedModel) {
    return {
      ok: false,
      latencyMs: Math.max(1, Date.now() - start),
      model: trimmedModel,
      endpoint,
      message: '模型名称不能为空：请填写要测试的模型标识（如 gpt-4.1-mini、deepseek-chat）',
    };
  }

  const timeoutMs =
    typeof input.timeoutMs === 'number' && input.timeoutMs > 0
      ? input.timeoutMs
      : 15_000;
  const apiKey = (input.apiKey ?? '').trim();
  const headers: Record<string, string> = {
    ...sanitizeExtraHeaders(input.extraHeaders),
    'content-type': 'application/json',
  };
  if (apiKey.length > 0) {
    headers.authorization = `Bearer ${apiKey}`;
  }

  const payload = {
    model: trimmedModel,
    messages: [{ role: 'user', content: '请仅回复 OK' }],
    max_tokens: 16,
    temperature: 0,
  };

  // Enforce an overall connect+headers+body abort deadline alongside undici socket timeouts.
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);

  try {
    const res = await undiciRequest(endpoint, {
      method: 'POST',
      headers,
      body: JSON.stringify(payload),
      headersTimeout: timeoutMs,
      bodyTimeout: timeoutMs,
      signal: controller.signal,
    });

    const bodyText = await res.body.text();
    const latencyMs = Math.max(1, Date.now() - start);
    const statusCode = res.statusCode;

    if (statusCode >= 200 && statusCode < 300) {
      let parsed: {
        model?: string;
        choices?: Array<{
          message?: {
            content?: string | Array<{ type?: string; text?: string }> | null;
            reasoning_content?: string | null;
          };
        }>;
        error?: { message?: string };
      };
      try {
        parsed = JSON.parse(bodyText);
      } catch {
        return {
          ok: false,
          statusCode,
          latencyMs,
          model: trimmedModel,
          endpoint,
          message: `服务端返回非 JSON 响应 (HTTP ${statusCode})：请确认 Base URL 指向 OpenAI 兼容接口而非网页页面`,
        };
      }

      if (parsed.error?.message) {
        return {
          ok: false,
          statusCode,
          latencyMs,
          model: trimmedModel,
          endpoint,
          message: `模型网关返回错误 (HTTP ${statusCode})：${String(parsed.error.message).slice(0, 160)}`,
        };
      }

      if (!Array.isArray(parsed.choices) || parsed.choices.length === 0) {
        return {
          ok: false,
          statusCode,
          latencyMs,
          model: trimmedModel,
          endpoint,
          message: `响应格式不符合 OpenAI Chat Completions 规范 (HTTP ${statusCode})：缺少 choices 字段，请检查 Base URL`,
        };
      }

      const rawReply = extractOpenAIMessageText(parsed.choices[0]?.message);
      const replyPreview = rawReply.replace(/\s+/g, ' ').trim().slice(0, 120) || 'OK';
      const resolvedModel =
        typeof parsed.model === 'string' && parsed.model.trim().length > 0
          ? parsed.model.trim()
          : trimmedModel;

      return {
        ok: true,
        statusCode,
        latencyMs,
        model: resolvedModel,
        endpoint,
        replyPreview,
        message: `连接成功（耗时 ${latencyMs}ms，模型 ${resolvedModel}，回复：${replyPreview}）`,
      };
    }

    // Translate non-2xx HTTP status codes into actionable Chinese troubleshooting guidance.
    const detail = extractUpstreamErrorSnippet(bodyText);
    const detailSuffix = detail ? `（${detail}）` : '';

    if (statusCode === 401) {
      return {
        ok: false,
        statusCode,
        latencyMs,
        model: trimmedModel,
        endpoint,
        message: `鉴权失败 (HTTP 401)：请检查 API Key${detailSuffix}`,
      };
    }
    if (statusCode === 403) {
      return {
        ok: false,
        statusCode,
        latencyMs,
        model: trimmedModel,
        endpoint,
        message: `权限不足 (HTTP 403)：当前 API Key 无权访问该模型或被网关拦截${detailSuffix}`,
      };
    }
    if (statusCode === 404) {
      return {
        ok: false,
        statusCode,
        latencyMs,
        model: trimmedModel,
        endpoint,
        message: `接口地址或模型不存在 (HTTP 404)：请确认 Base URL（通常以 /v1 结尾）与模型名称${detailSuffix}`,
      };
    }
    if (statusCode === 400 || statusCode === 422) {
      return {
        ok: false,
        statusCode,
        latencyMs,
        model: trimmedModel,
        endpoint,
        message: `请求参数被拒绝 (HTTP ${statusCode})：请检查模型名称与接口兼容性${detailSuffix}`,
      };
    }
    if (statusCode === 429) {
      return {
        ok: false,
        statusCode,
        latencyMs,
        model: trimmedModel,
        endpoint,
        message: `触发限流或额度不足 (HTTP 429)：请检查账号余额与并发配额${detailSuffix}`,
      };
    }
    if (statusCode >= 500) {
      return {
        ok: false,
        statusCode,
        latencyMs,
        model: trimmedModel,
        endpoint,
        message: `上游模型服务异常 (HTTP ${statusCode})：请稍后重试或检查网关状态${detailSuffix}`,
      };
    }

    return {
      ok: false,
      statusCode,
      latencyMs,
      model: trimmedModel,
      endpoint,
      message: `连接失败 (HTTP ${statusCode})${detailSuffix}`,
    };
  } catch (error) {
    return {
      ok: false,
      latencyMs: Math.max(1, Date.now() - start),
      model: trimmedModel,
      endpoint,
      message: formatConnectionErrorChinese(error, timeoutMs),
    };
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Anthropic Messages HTTP API adapter (`/v1/messages`).
 * Normalizes Anthropic's top-level `system` parameter, required `max_tokens`,
 * and base64 image content blocks into the common {@link ModelProvider} contract.
 */
export class AnthropicProvider implements ModelProvider {
  /** Provider discriminator registered under `'anthropic'`. */
  public readonly kind = 'anthropic' as const;
  /** Human-readable provider display name. */
  public readonly name: string;
  private readonly apiKey: string;
  private readonly baseUrl: string;
  private readonly timeoutMs: number;
  private readonly extraHeaders: Record<string, string>;
  private readonly models: Partial<Record<ModelTier, string>>;

  /**
   * Constructs an Anthropic Messages provider using explicit options or env fallbacks.
   * @param options Optional API key, custom base URL, HTTP timeout, extra headers, and tier models.
   */
  constructor(
    options: {
      apiKey?: string;
      baseUrl?: string;
      timeoutMs?: number;
      extraHeaders?: Record<string, string>;
      models?: Partial<Record<ModelTier, string>>;
      name?: string;
    } = {}
  ) {
    this.name = options.name?.trim() || 'Anthropic Messages HTTP Provider';
    this.apiKey = (options.apiKey ?? process.env.ANTHROPIC_API_KEY ?? '').trim();
    this.baseUrl = (
      options.baseUrl ??
      process.env.ANTHROPIC_BASE_URL ??
      'https://api.anthropic.com/v1'
    ).replace(/\/+$/, '');
    this.timeoutMs = options.timeoutMs ?? 45_000;
    this.extraHeaders = sanitizeExtraHeaders(options.extraHeaders);
    this.models = sanitizeTierModels(options.models);
  }

  /**
   * Returns `true` when an Anthropic API key is present.
   * @returns Whether this provider is ready to call the Anthropic API.
   */
  public isConfigured(): boolean {
    return this.apiKey.length > 0;
  }

  /**
   * Returns the normalized base URL configured for Anthropic API calls.
   * @returns Base URL without trailing slashes.
   */
  public getBaseUrl(): string {
    return this.baseUrl;
  }

  /**
   * Indicates whether a non-empty Anthropic API key is loaded in memory.
   * @returns `true` if configured with an API key.
   */
  public hasApiKey(): boolean {
    return this.apiKey.length > 0;
  }

  /**
   * Maps logical tiers to Claude models (`Sonnet` for `REASONING`/`VISION`,
   * `Haiku` for high-volume `ECONOMICAL` scans), honoring constructor and env overrides.
   * @param tier Requested capability tier.
   * @returns Concrete Claude model identifier.
   */
  public defaultModelForTier(tier: ModelTier): string {
    const explicit = this.models[tier];
    if (explicit) {
      return explicit;
    }
    switch (tier) {
      case 'REASONING':
        return process.env.AQA_ANTHROPIC_REASONING_MODEL ?? 'claude-sonnet-4-20250514';
      case 'VISION':
        return process.env.AQA_ANTHROPIC_VISION_MODEL ?? 'claude-sonnet-4-20250514';
      case 'ECONOMICAL':
      default:
        return process.env.AQA_ANTHROPIC_ECONOMICAL_MODEL ?? 'claude-3-5-haiku-latest';
    }
  }

  /**
   * Executes a completion against `${baseUrl}/messages`.
   * Hoists `system` messages out of the turn array and ensures at least one user turn
   * is supplied, matching Anthropic Messages API schema invariants.
   * @param req Normalized completion request.
   * @param model Concrete Claude model identifier.
   * @returns Normalized completion response with Anthropic usage accounting.
   * @throws {Error} On non-2xx HTTP status codes or transport failures.
   */
  public async complete(
    req: CompletionRequest,
    model: string
  ): Promise<CompletionResponse> {
    const start = Date.now();
    const tier: ModelTier = req.tier ?? 'ECONOMICAL';
    // Anthropic rejects `role: "system"` inside `messages[]`; hoist and concatenate into top-level `system`.
    const systemText = req.messages
      .filter((m) => m.role === 'system')
      .map((m) => m.content)
      .join('\n\n');
    const nonSystem = req.messages
      .filter((m) => m.role !== 'system')
      .map((m) => {
        if (m.images && m.images.length > 0) {
          return {
            role: m.role,
            content: [
              // Place image blocks before text following Anthropic's multimodal prompting guidance.
              ...m.images.map((img) => ({
                type: 'image',
                source: {
                  type: 'base64',
                  media_type: img.mimeType,
                  data: img.base64,
                },
              })),
              { type: 'text', text: m.content },
            ],
          };
        }
        return { role: m.role, content: m.content };
      });

    // Anthropic requires `max_tokens` and a non-empty `messages` array on every request.
    const payload: Record<string, unknown> = {
      model,
      max_tokens: req.maxTokens ?? 2048,
      temperature: req.temperature ?? 0.1,
      messages: nonSystem.length > 0 ? nonSystem : [{ role: 'user', content: systemText || 'Hello' }],
    };
    if (systemText) payload.system = systemText;

    const res = await undiciRequest(`${this.baseUrl}/messages`, {
      method: 'POST',
      headers: {
        ...this.extraHeaders,
        'content-type': 'application/json',
        'x-api-key': this.apiKey,
        'anthropic-version': '2023-06-01',
      },
      body: JSON.stringify(payload),
      headersTimeout: this.timeoutMs,
      bodyTimeout: this.timeoutMs,
    });

    const bodyText = await res.body.text();
    if (res.statusCode < 200 || res.statusCode >= 300) {
      throw new Error(`Anthropic provider error (${res.statusCode}): ${bodyText.slice(0, 300)}`);
    }

    const parsed = JSON.parse(bodyText) as {
      content?: Array<{ type?: string; text?: string }>;
      usage?: { input_tokens?: number; output_tokens?: number };
      stop_reason?: string;
    };
    // Collect only `text` blocks so non-text blocks (e.g., tool/thinking blocks) do not corrupt output.
    const content = (parsed.content ?? [])
      .filter((c) => c.type === 'text')
      .map((c) => c.text ?? '')
      .join('\n');
    const promptTokens = parsed.usage?.input_tokens ?? sumPromptTokens(req);
    const completionTokens =
      parsed.usage?.output_tokens ?? estimateTokenCount(content);

    return {
      content,
      provider: 'anthropic',
      model,
      tier,
      usage: {
        promptTokens,
        completionTokens,
        totalTokens: promptTokens + completionTokens,
        estimatedCostUsd: estimateCostUsd(tier, 'anthropic', promptTokens, completionTokens),
      },
      latencyMs: Math.max(1, Date.now() - start),
      fallbackUsed: false,
      finishReason: parsed.stop_reason === 'max_tokens' ? 'length' : 'stop',
      raw: parsed,
    };
  }
}

/**
 * Google Gemini REST API adapter (`:generateContent`).
 * Translates chat turns into Gemini `contents` / `systemInstruction` structures
 * and maps native JSON MIME constraints and `inlineData` image attachments.
 */
export class GeminiProvider implements ModelProvider {
  /** Provider discriminator registered under `'gemini'`. */
  public readonly kind = 'gemini' as const;
  /** Human-readable provider display name. */
  public readonly name: string;
  private readonly apiKey: string;
  private readonly baseUrl: string;
  private readonly timeoutMs: number;
  private readonly extraHeaders: Record<string, string>;
  private readonly models: Partial<Record<ModelTier, string>>;

  /**
   * Constructs a Gemini HTTP provider using explicit options or env fallbacks.
   * @param options Optional API key, custom endpoint base URL, HTTP timeout, extra headers, and tier models.
   */
  constructor(
    options: {
      apiKey?: string;
      baseUrl?: string;
      timeoutMs?: number;
      extraHeaders?: Record<string, string>;
      models?: Partial<Record<ModelTier, string>>;
      name?: string;
    } = {}
  ) {
    this.name = options.name?.trim() || 'Google Gemini HTTP Provider';
    this.apiKey = (options.apiKey ?? process.env.GEMINI_API_KEY ?? '').trim();
    this.baseUrl = (
      options.baseUrl ??
      process.env.GEMINI_BASE_URL ??
      'https://generativelanguage.googleapis.com/v1beta'
    ).replace(/\/+$/, '');
    this.timeoutMs = options.timeoutMs ?? 45_000;
    this.extraHeaders = sanitizeExtraHeaders(options.extraHeaders);
    this.models = sanitizeTierModels(options.models);
  }

  /**
   * Returns `true` when a Gemini API key is configured.
   * @returns Whether this provider can issue authenticated Gemini requests.
   */
  public isConfigured(): boolean {
    return this.apiKey.length > 0;
  }

  /**
   * Returns the normalized base URL configured for Gemini REST requests.
   * @returns Base URL without trailing slashes.
   */
  public getBaseUrl(): string {
    return this.baseUrl;
  }

  /**
   * Indicates whether a non-empty Gemini API key is loaded in memory.
   * @returns `true` if configured with an API key.
   */
  public hasApiKey(): boolean {
    return this.apiKey.length > 0;
  }

  /**
   * Maps logical tiers to Gemini 2.5 models (`pro` for `REASONING`, `flash` for
   * fast multimodal `VISION` and `ECONOMICAL` sweeps), honoring constructor and env overrides.
   * @param tier Requested capability tier.
   * @returns Concrete Gemini model identifier.
   */
  public defaultModelForTier(tier: ModelTier): string {
    const explicit = this.models[tier];
    if (explicit) {
      return explicit;
    }
    switch (tier) {
      case 'REASONING':
        return process.env.AQA_GEMINI_REASONING_MODEL ?? 'gemini-2.5-pro';
      case 'VISION':
        return process.env.AQA_GEMINI_VISION_MODEL ?? 'gemini-2.5-flash';
      case 'ECONOMICAL':
      default:
        return process.env.AQA_GEMINI_ECONOMICAL_MODEL ?? 'gemini-2.5-flash';
    }
  }

  /**
   * Executes a completion against `${baseUrl}/models/${model}:generateContent`.
   * Maps `assistant` turns to Gemini's `'model'` role and enforces structured JSON
   * responses via `generationConfig.responseMimeType`.
   * @param req Normalized completion request.
   * @param model Concrete Gemini model identifier.
   * @returns Normalized completion response with Gemini token accounting.
   * @throws {Error} On non-2xx HTTP responses or network failures.
   */
  public async complete(
    req: CompletionRequest,
    model: string
  ): Promise<CompletionResponse> {
    const start = Date.now();
    const tier: ModelTier = req.tier ?? 'ECONOMICAL';
    // Hoist system messages into Gemini's dedicated `systemInstruction` payload field.
    const systemText = req.messages
      .filter((m) => m.role === 'system')
      .map((m) => m.content)
      .join('\n\n');

    const contents = req.messages
      .filter((m) => m.role !== 'system')
      .map((m) => {
        const parts: Array<Record<string, unknown>> = [{ text: m.content }];
        if (m.images && m.images.length > 0) {
          for (const img of m.images) {
            parts.push({
              inlineData: {
                mimeType: img.mimeType,
                data: img.base64,
              },
            });
          }
        }
        return {
          // Gemini expects `'model'` rather than `'assistant'` for prior model turns.
          role: m.role === 'assistant' ? 'model' : 'user',
          parts,
        };
      });

    const payload: Record<string, unknown> = {
      contents: contents.length > 0 ? contents : [{ role: 'user', parts: [{ text: systemText || 'Hello' }] }],
      generationConfig: {
        temperature: req.temperature ?? 0.1,
        ...(req.maxTokens ? { maxOutputTokens: req.maxTokens } : {}),
        ...(req.responseFormat === 'json' ? { responseMimeType: 'application/json' } : {}),
      },
    };
    if (systemText) {
      payload.systemInstruction = { parts: [{ text: systemText }] };
    }

    // URL-encode model ID and API key to handle versioned/slash-delimited model names safely.
    const url = `${this.baseUrl}/models/${encodeURIComponent(model)}:generateContent?key=${encodeURIComponent(this.apiKey)}`;
    const res = await undiciRequest(url, {
      method: 'POST',
      headers: {
        ...this.extraHeaders,
        'content-type': 'application/json',
      },
      body: JSON.stringify(payload),
      headersTimeout: this.timeoutMs,
      bodyTimeout: this.timeoutMs,
    });

    const bodyText = await res.body.text();
    if (res.statusCode < 200 || res.statusCode >= 300) {
      throw new Error(`Gemini provider error (${res.statusCode}): ${bodyText.slice(0, 300)}`);
    }

    const parsed = JSON.parse(bodyText) as {
      candidates?: Array<{
        content?: { parts?: Array<{ text?: string }> };
        finishReason?: string;
      }>;
      usageMetadata?: {
        promptTokenCount?: number;
        candidatesTokenCount?: number;
        totalTokenCount?: number;
      };
    };

    const content = (parsed.candidates?.[0]?.content?.parts ?? [])
      .map((p) => p.text ?? '')
      .join('\n');
    const promptTokens = parsed.usageMetadata?.promptTokenCount ?? sumPromptTokens(req);
    const completionTokens =
      parsed.usageMetadata?.candidatesTokenCount ?? estimateTokenCount(content);
    const totalTokens =
      parsed.usageMetadata?.totalTokenCount ?? promptTokens + completionTokens;

    return {
      content,
      provider: 'gemini',
      model,
      tier,
      usage: {
        promptTokens,
        completionTokens,
        totalTokens,
        estimatedCostUsd: estimateCostUsd(tier, 'gemini', promptTokens, completionTokens),
      },
      latencyMs: Math.max(1, Date.now() - start),
      fallbackUsed: false,
      finishReason: parsed.candidates?.[0]?.finishReason === 'MAX_TOKENS' ? 'length' : 'stop',
      raw: parsed,
    };
  }
}

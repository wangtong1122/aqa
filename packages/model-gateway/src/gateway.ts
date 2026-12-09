/**
 * Tiered LLM routing gateway with budget enforcement, structured JSON validation,
 * and automatic offline `local-heuristic` fallback.
 * Isolates all 13 QA agents from vendor-specific API quirks so routing policies,
 * budget guardrails, and fallback behavior are enforced consistently in one layer.
 */
import type { z } from 'zod';
import { TokenBudgetTracker, estimateTokenCount } from './budget';
import {
  AnthropicProvider,
  GeminiProvider,
  LocalHeuristicProvider,
  OpenAICompatibleProvider,
  normalizeOpenAIBaseUrl,
} from './providers';
import type {
  CompletionRequest,
  CompletionResponse,
  ModelGatewayConfig,
  ModelGatewayRuntimeConfig,
  ModelGatewayRuntimeMeta,
  ModelProvider,
  ModelProviderKind,
  ModelTier,
  TokenBudget,
  TokenUsageSummary,
} from './types';

/**
 * Extracts a raw JSON payload from model output that may include `<think>...</think>`
 * reasoning traces (e.g., DeepSeek-R1 / deepseek-reasoner / deepseek-v4-pro),
 * markdown fences, or conversational preambles/postscripts even when JSON output was requested.
 * Strips reasoning blocks first, then tries fenced code blocks, outermost `{...}` objects,
 * and `[...]` arrays in order.
 * @param raw Unparsed text content returned by a model provider.
 * @returns Trimmed candidate JSON substring ready for `JSON.parse`.
 */
export function extractJsonBlock(raw: string): string {
  // Strip DeepSeek / reasoning-model `<think>...</think>` blocks BEFORE delimiter scanning
  // so braces or code snippets inside chain-of-thought never corrupt JSON extraction.
  let withoutThink = raw.replace(/<think>[\s\S]*?<\/think>/gi, '');
  // Handle upstream gateways that omit the opening `<think>` tag and emit a trailing `</think>`.
  const orphanCloseIdx = withoutThink.toLowerCase().lastIndexOf('</think>');
  if (orphanCloseIdx >= 0) {
    withoutThink = withoutThink.slice(orphanCloseIdx + '</think>'.length);
  }
  const trimmed = withoutThink.trim();
  // Prefer explicit ```json fenced blocks before scanning for bare delimiters.
  const fencedJson = trimmed.match(/```json\s*([\s\S]*?)```/i);
  if (fencedJson?.[1]) {
    return fencedJson[1].trim();
  }
  const fenced = trimmed.match(/```(?:json)?\s*([\s\S]*?)```/i);
  if (fenced?.[1]) {
    return fenced[1].trim();
  }
  const firstBrace = trimmed.indexOf('{');
  const lastBrace = trimmed.lastIndexOf('}');
  if (firstBrace >= 0 && lastBrace > firstBrace) {
    return trimmed.slice(firstBrace, lastBrace + 1);
  }
  const firstBracket = trimmed.indexOf('[');
  const lastBracket = trimmed.lastIndexOf(']');
  if (firstBracket >= 0 && lastBracket > firstBracket) {
    return trimmed.slice(firstBracket, lastBracket + 1);
  }
  return trimmed;
}

/**
 * Normalizes optional per-tier model overrides by trimming whitespace and dropping blanks.
 * @param models Optional partial tier-to-model mapping.
 * @returns Clean partial map containing only non-empty model identifiers.
 */
function cleanTierModels(
  models?: Partial<Record<ModelTier, string>>
): Partial<Record<ModelTier, string>> {
  const result: Partial<Record<ModelTier, string>> = {};
  if (!models) {
    return result;
  }
  for (const tier of ['REASONING', 'ECONOMICAL', 'VISION'] as const) {
    const value = models[tier]?.trim();
    if (value) {
      result[tier] = value;
    }
  }
  return result;
}

/**
 * Central LLM router and guardrail facade for the Autonomous QA Platform.
 * Coordinates provider selection, `REASONING`/`ECONOMICAL`/`VISION` tier mapping,
 * two-phase token budget accounting, zero-restart runtime hot-reload, transparent
 * `local-heuristic` failover on external errors, and Zod-verified JSON decoding via {@link completeJson}.
 */
export class ModelGateway {
  private readonly providers: Map<ModelProviderKind, ModelProvider>;
  private readonly localProvider: LocalHeuristicProvider;
  private readonly budgetTracker: TokenBudgetTracker;
  private readonly initialConfig: ModelGatewayConfig;
  private readonly initialBudget: TokenBudget;
  private readonly config: ModelGatewayConfig;
  private runtimeMeta?: ModelGatewayRuntimeMeta;

  /**
   * Initializes all built-in provider adapters and the session token budget tracker.
   * Defaults `fallbackToLocal` to `true` so offline/CI executions never fail solely
   * due to missing or unreachable cloud credentials.
   * @param config Optional provider credentials, routing defaults, and budget caps.
   */
  constructor(config: ModelGatewayConfig = {}) {
    this.initialConfig = {
      fallbackToLocal: true,
      ...config,
    };
    this.initialBudget = { ...(config.budget ?? {}) };
    this.config = {
      ...this.initialConfig,
      tierModels: config.tierModels ? { ...config.tierModels } : undefined,
    };
    this.localProvider = new LocalHeuristicProvider();
    // Pre-register all adapters so `resolveProvider` can inspect env-backed readiness dynamically.
    this.providers = new Map<ModelProviderKind, ModelProvider>();
    this.initializeDefaultProviders();
    this.budgetTracker = new TokenBudgetTracker(this.initialBudget);
  }

  /**
   * Populates the provider registry from initial constructor configuration and process env vars.
   * Reused during construction and {@link resetToLocalHeuristic} to purge hot-reloaded credentials.
   */
  private initializeDefaultProviders(): void {
    this.providers.set(
      'openai',
      new OpenAICompatibleProvider({
        apiKey: this.initialConfig.openai?.apiKey,
        baseUrl: this.initialConfig.openai?.baseUrl,
        extraHeaders: this.initialConfig.openai?.extraHeaders,
        models: this.initialConfig.openai?.models,
        allowEmptyApiKey: this.initialConfig.openai?.allowEmptyApiKey,
        timeoutMs: this.initialConfig.timeoutMs,
      })
    );
    this.providers.set(
      'anthropic',
      new AnthropicProvider({
        apiKey: this.initialConfig.anthropic?.apiKey,
        baseUrl: this.initialConfig.anthropic?.baseUrl,
        extraHeaders: this.initialConfig.anthropic?.extraHeaders,
        models: this.initialConfig.anthropic?.models,
        timeoutMs: this.initialConfig.timeoutMs,
      })
    );
    this.providers.set(
      'gemini',
      new GeminiProvider({
        apiKey: this.initialConfig.gemini?.apiKey,
        baseUrl: this.initialConfig.gemini?.baseUrl,
        extraHeaders: this.initialConfig.gemini?.extraHeaders,
        models: this.initialConfig.gemini?.models,
        timeoutMs: this.initialConfig.timeoutMs,
      })
    );
    this.providers.set('local-heuristic', this.localProvider);
  }

  /**
   * Hot-reloads the live provider adapter, default routing provider, per-tier model overrides,
   * token budget ceiling, and `fallbackToLocal` flag in place with zero process restart.
   * Used when Platform API activates a database-backed `ModelProviderConfig` at boot or via UI.
   * @param runtime Live provider endpoint, decrypted API key, tier models, and budget overrides.
   */
  public applyRuntimeConfig(runtime: ModelGatewayRuntimeConfig): void {
    const cleanedModels = cleanTierModels(runtime.models);
    const hasTierOverrides = Object.keys(cleanedModels).length > 0;
    const effectiveFallback = runtime.fallbackToLocal ?? true;
    const effectiveTimeout = runtime.timeoutMs ?? this.config.timeoutMs;
    const trimmedApiKey = (runtime.apiKey ?? '').trim();

    // Update live token budget ceiling in place while preserving accumulated session telemetry.
    if (runtime.maxTotalTokens !== undefined && runtime.maxTotalTokens > 0) {
      this.budgetTracker.updateBudget({ maxTotalTokens: runtime.maxTotalTokens });
    }

    this.config.fallbackToLocal = effectiveFallback;
    if (effectiveTimeout !== undefined && effectiveTimeout > 0) {
      this.config.timeoutMs = effectiveTimeout;
    }

    if (runtime.providerKind === 'local-heuristic') {
      // Purge any previously hot-reloaded external adapter credentials from memory.
      this.initializeDefaultProviders();
      this.config.defaultProvider = 'local-heuristic';
      this.config.tierModels = undefined;
      this.runtimeMeta = {
        configId: runtime.configId,
        configName: runtime.name,
        baseUrl: undefined,
        hasApiKey: false,
        fallbackToLocal: effectiveFallback,
        providerKind: 'local-heuristic',
      };
      return;
    }

    // Reset external provider slots first so switching vendors never leaves stale credentials active.
    this.initializeDefaultProviders();

    let resolvedBaseUrl: string | undefined;

    if (runtime.providerKind === 'openai') {
      const normalized = normalizeOpenAIBaseUrl(
        runtime.baseUrl?.trim() || 'https://api.openai.com/v1'
      );
      resolvedBaseUrl = normalized.baseUrl;
      // Pass explicit `apiKey` string (even empty) so process.env.OPENAI_API_KEY cannot leak
      // into an unauthenticated local gateway such as Ollama.
      const provider = new OpenAICompatibleProvider({
        name: runtime.name,
        apiKey: trimmedApiKey,
        baseUrl: normalized.baseUrl,
        timeoutMs: effectiveTimeout,
        extraHeaders: runtime.extraHeaders,
        models: cleanedModels,
        allowEmptyApiKey: normalized.baseUrl.length > 0,
      });
      this.providers.set('openai', provider);
    } else if (runtime.providerKind === 'anthropic') {
      resolvedBaseUrl = (
        runtime.baseUrl?.trim() || 'https://api.anthropic.com/v1'
      ).replace(/\/+$/, '');
      const provider = new AnthropicProvider({
        name: runtime.name,
        apiKey: trimmedApiKey,
        baseUrl: resolvedBaseUrl,
        timeoutMs: effectiveTimeout,
        extraHeaders: runtime.extraHeaders,
        models: cleanedModels,
      });
      this.providers.set('anthropic', provider);
    } else if (runtime.providerKind === 'gemini') {
      resolvedBaseUrl = (
        runtime.baseUrl?.trim() ||
        'https://generativelanguage.googleapis.com/v1beta'
      ).replace(/\/+$/, '');
      const provider = new GeminiProvider({
        name: runtime.name,
        apiKey: trimmedApiKey,
        baseUrl: resolvedBaseUrl,
        timeoutMs: effectiveTimeout,
        extraHeaders: runtime.extraHeaders,
        models: cleanedModels,
      });
      this.providers.set('gemini', provider);
    }

    this.config.defaultProvider = runtime.providerKind;
    this.config.tierModels = hasTierOverrides ? cleanedModels : undefined;
    this.runtimeMeta = {
      configId: runtime.configId,
      configName: runtime.name,
      baseUrl: resolvedBaseUrl,
      hasApiKey: trimmedApiKey.length > 0,
      fallbackToLocal: effectiveFallback,
      providerKind: runtime.providerKind,
    };
  }

  /**
   * Cleanly resets this gateway (including `defaultModelGateway`) back to deterministic
   * offline `local-heuristic` mode, purging hot-reloaded credentials, tier overrides,
   * and runtime metadata while restoring initial budget ceilings.
   */
  public resetToLocalHeuristic(): void {
    this.initializeDefaultProviders();
    this.config.defaultProvider = 'local-heuristic';
    this.config.tierModels = undefined;
    this.config.fallbackToLocal = true;
    this.config.timeoutMs = this.initialConfig.timeoutMs;
    this.budgetTracker.setBudget(this.initialBudget);
    this.runtimeMeta = undefined;
  }

  /**
   * Returns sanitized active runtime metadata for `/api/v1/system/models` introspection.
   * Reflects database-activated config ID/name/baseUrl when loaded via {@link applyRuntimeConfig},
   * or live resolved provider metadata otherwise, without ever exposing secret values.
   * @returns Sanitized {@link ModelGatewayRuntimeMeta} snapshot.
   */
  public getActiveRuntimeMeta(): ModelGatewayRuntimeMeta {
    const activeProvider = this.resolveProvider();

    // Return stored database-backed metadata when the active provider matches the runtime profile.
    if (this.runtimeMeta && this.runtimeMeta.providerKind === activeProvider.kind) {
      return { ...this.runtimeMeta };
    }

    const baseUrl =
      activeProvider instanceof OpenAICompatibleProvider ||
      activeProvider instanceof AnthropicProvider ||
      activeProvider instanceof GeminiProvider
        ? activeProvider.getBaseUrl()
        : undefined;

    const hasApiKey =
      activeProvider instanceof OpenAICompatibleProvider ||
      activeProvider instanceof AnthropicProvider ||
      activeProvider instanceof GeminiProvider
        ? activeProvider.hasApiKey()
        : activeProvider.kind !== 'local-heuristic' && activeProvider.isConfigured();

    return {
      ...(baseUrl ? { baseUrl } : {}),
      hasApiKey,
      fallbackToLocal: this.config.fallbackToLocal !== false,
      providerKind: activeProvider.kind,
    };
  }

  /**
   * Registers or replaces a {@link ModelProvider} implementation by its `kind` key.
   * Primarily used to inject deterministic mock/stub adapters in tests or custom
   * enterprise gateways without modifying core routing code.
   * @param provider Provider instance to mount in the gateway map.
   */
  public registerProvider(provider: ModelProvider): void {
    this.providers.set(provider.kind, provider);
  }

  /**
   * Lists all registered providers whose credentials/runtime are currently ready.
   * Always includes `'local-heuristic'` unless explicitly replaced with an unconfigured stub.
   * @returns Array of configured {@link ModelProviderKind} identifiers.
   */
  public getConfiguredProviders(): ModelProviderKind[] {
    return Array.from(this.providers.values())
      .filter((p) => p.isConfigured())
      .map((p) => p.kind);
  }

  /**
   * Selects the active {@link ModelProvider} using deterministic precedence:
   * 1. Explicit per-request `preferred` provider (if configured).
   * 2. Gateway `defaultProvider` or `AQA_MODEL_PROVIDER` env (`mock`/`local`/`local-heuristic`
   *    forces zero-network offline mode; named cloud vendor used if configured).
   * 3. Auto-discovery across `openai` -> `anthropic` -> `gemini`.
   * 4. Guaranteed fallback to {@link LocalHeuristicProvider}.
   * @param preferred Optional per-call provider preference.
   * @returns Ready-to-execute {@link ModelProvider}.
   */
  public resolveProvider(preferred?: ModelProviderKind): ModelProvider {
    if (preferred) {
      const explicit = this.providers.get(preferred);
      if (explicit && explicit.isConfigured()) {
        return explicit;
      }
    }

    const envSetting = (
      this.config.defaultProvider ??
      process.env.AQA_MODEL_PROVIDER ??
      'auto'
    )
      .toLowerCase()
      .trim();

    // Honor explicit offline/mock aliases immediately to guarantee zero external network egress.
    if (
      envSetting === 'mock' ||
      envSetting === 'local' ||
      envSetting === 'local-heuristic'
    ) {
      return this.localProvider;
    }

    if (
      envSetting === 'openai' ||
      envSetting === 'anthropic' ||
      envSetting === 'gemini'
    ) {
      const p = this.providers.get(envSetting);
      if (p && p.isConfigured()) {
        return p;
      }
    }

    // Auto-select first configured external provider, otherwise fallback to local-heuristic
    for (const kind of ['openai', 'anthropic', 'gemini'] as const) {
      const p = this.providers.get(kind);
      if (p && p.isConfigured()) {
        return p;
      }
    }

    return this.localProvider;
  }

  /**
   * Resolves the concrete model identifier for a provider and logical {@link ModelTier}.
   * Precedence: `config.tierModels[tier]` -> `AQA_MODEL_{REASONING,VISION,ECONOMICAL}`
   * env override (for external providers only) -> `provider.defaultModelForTier(tier)`.
   * @param provider Selected model provider.
   * @param tier Requested logical capability tier.
   * @returns Concrete model name to pass into {@link ModelProvider.complete}.
   */
  public resolveModelForTier(provider: ModelProvider, tier: ModelTier): string {
    // Skip external tier model overrides when running local-heuristic so telemetry stays accurate.
    if (provider.kind !== 'local-heuristic') {
      const tierOverride = this.config.tierModels?.[tier];
      if (tierOverride) return tierOverride;
    }

    const envOverride =
      tier === 'REASONING'
        ? process.env.AQA_MODEL_REASONING
        : tier === 'VISION'
          ? process.env.AQA_MODEL_VISION
          : process.env.AQA_MODEL_ECONOMICAL;

    // Skip cloud env model names when running local-heuristic so telemetry never misreports a cloud model ID.
    if (envOverride && envOverride.trim().length > 0 && provider.kind !== 'local-heuristic') {
      return envOverride.trim();
    }

    return provider.defaultModelForTier(tier);
  }

  /**
   * Executes a budgeted completion request with optional local-heuristic failover.
   * Runs pre-flight budget checks before selecting/invoking a provider, records actual
   * usage after completion, and falls back to `local-heuristic` on external provider
   * errors when `fallbackToLocal` is enabled.
   * @param req Normalized completion request (`tier` defaults to `'ECONOMICAL'`).
   * @returns Normalized completion response with provenance and token usage.
   * @throws {TokenBudgetExceededError} When pre-flight or post-completion budget limits are breached.
   */
  public async complete(req: CompletionRequest): Promise<CompletionResponse> {
    // Default to ECONOMICAL so callers must explicitly opt into higher-cost REASONING/VISION tiers.
    const tier: ModelTier = req.tier ?? 'ECONOMICAL';
    const estimatedPrompt = req.messages.reduce(
      (sum, m) => sum + estimateTokenCount(m.content),
      0
    );
    // Fail fast before resolving or calling external APIs when the budget is already exhausted.
    this.budgetTracker.assertCanMakeRequest(estimatedPrompt);

    const provider = this.resolveProvider(req.preferredProvider);
    const model = this.resolveModelForTier(provider, tier);

    try {
      const response = await provider.complete({ ...req, tier }, model);
      this.budgetTracker.record(tier, response.provider, response.usage);
      return response;
    } catch (error) {
      // Degrade gracefully to deterministic local heuristics when an external vendor call fails.
      if (
        provider.kind !== 'local-heuristic' &&
        this.config.fallbackToLocal !== false
      ) {
        const fallbackModel = this.localProvider.defaultModelForTier(tier);
        const fallbackResp = await this.localProvider.complete(
          { ...req, tier },
          fallbackModel
        );
        this.budgetTracker.record(tier, fallbackResp.provider, fallbackResp.usage);
        return fallbackResp;
      }
      throw error;
    }
  }

  /**
   * Executes a JSON-mode completion, extracts and parses the JSON payload, and
   * validates it against a caller-supplied Zod schema.
   * If parsing or schema validation fails and `fallbackFactory` is provided, the
   * fallback value is also validated against `schema` so downstream agents never
   * consume unverified structures, and `response.fallbackUsed` is marked `true`.
   * @param req Completion request (`responseFormat` is forced to `'json'`).
   * @param schema Zod schema enforcing the expected structured output contract.
   * @param fallbackFactory Optional deterministic producer invoked when model output fails validation.
   * @returns Validated typed payload alongside the underlying completion metadata.
   * @throws {Error} When JSON extraction/validation fails and no `fallbackFactory` is supplied.
   */
  public async completeJson<T>(
    req: CompletionRequest,
    schema: z.ZodType<T>,
    fallbackFactory?: () => T
  ): Promise<{ data: T; response: CompletionResponse }> {
    const response = await this.complete({
      ...req,
      responseFormat: 'json',
    });

    try {
      const jsonStr = extractJsonBlock(response.content);
      const parsed = JSON.parse(jsonStr);
      const validated = schema.parse(parsed);
      return { data: validated, response };
    } catch (err) {
      if (fallbackFactory) {
        // Re-validate fallback output through `schema` to maintain the same type-safety invariant.
        const fallbackValue = schema.parse(fallbackFactory());
        return {
          data: fallbackValue,
          response: {
            ...response,
            fallbackUsed: true,
          },
        };
      }
      throw new Error(
        `ModelGateway.completeJson failed validation: ${err instanceof Error ? err.message : String(err)}`
      );
    }
  }

  /**
   * Returns a cloned snapshot of cumulative request, token, and USD usage metrics.
   * @returns Current {@link TokenUsageSummary} from the internal tracker.
   */
  public getUsageSummary(): TokenUsageSummary {
    return this.budgetTracker.getSummary();
  }

  /**
   * Returns a cloned copy of the gateway's active token and cost ceilings.
   * @returns Configured {@link TokenBudget}.
   */
  public getBudget(): TokenBudget {
    return this.budgetTracker.getBudget();
  }

  /**
   * Resets accumulated token and request counters without changing provider config or ceilings.
   */
  public resetUsage(): void {
    this.budgetTracker.reset();
  }
}

/**
 * Factory helper for creating an isolated {@link ModelGateway} instance with custom
 * provider settings or per-run token budgets.
 * @param config Optional gateway configuration.
 * @returns Newly initialized {@link ModelGateway}.
 */
export function createModelGateway(config?: ModelGatewayConfig): ModelGateway {
  return new ModelGateway(config);
}

/**
 * Shared default gateway instance backed by process environment variables and
 * deterministic local fallback for quick CLI or standalone usage.
 */
export const defaultModelGateway = createModelGateway();

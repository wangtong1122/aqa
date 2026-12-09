/**
 * Core type contracts, Zod schemas, and error types for `@aqa/model-gateway`.
 * Defines the provider-agnostic request/response envelopes, 3-tier model routing
 * taxonomy, cumulative token budget ceilings, and provider adapter interface
 * shared across all QA agents.
 */
import { z } from 'zod';

/**
 * Logical capability tiers used to route QA tasks by accuracy vs. cost profile:
 * - `REASONING`: High-capability models for planning, test synthesis, verification, and root-cause analysis.
 * - `ECONOMICAL`: Low-latency, low-cost models for bulk source scanning, scenario sweeps, and audits.
 * - `VISION`: Multimodal models for screenshot-backed UI exploration and visual state inspection.
 */
export const MODEL_TIERS = ['REASONING', 'ECONOMICAL', 'VISION'] as const;
/** Runtime Zod schema validating a {@link ModelTier} value. */
export const ModelTierSchema = z.enum(MODEL_TIERS);
/** Union of supported logical model tiers. */
export type ModelTier = z.infer<typeof ModelTierSchema>;

/**
 * Supported backend provider identifiers.
 * Includes three external HTTP LLM vendors plus `local-heuristic`, which
 * guarantees deterministic offline execution without API keys or network I/O.
 */
export const MODEL_PROVIDER_KINDS = [
  'openai',
  'anthropic',
  'gemini',
  'local-heuristic',
] as const;
/** Runtime Zod schema validating a {@link ModelProviderKind} value. */
export const ModelProviderKindSchema = z.enum(MODEL_PROVIDER_KINDS);
/** Union of supported model provider kinds. */
export type ModelProviderKind = z.infer<typeof ModelProviderKindSchema>;

/**
 * Base64-encoded image payload attached to a multimodal chat message.
 * Normalized once here so each provider adapter can translate it into its
 * vendor-specific vision wire format (OpenAI `image_url`, Anthropic `source`, Gemini `inlineData`).
 */
export interface ImageAttachment {
  /** IANA MIME type such as `image/png` or `image/jpeg`. */
  mimeType: string;
  /** Raw base64 image bytes without a `data:` URI prefix. */
  base64: string;
}

/**
 * Provider-agnostic conversational turn passed to {@link ModelProvider.complete}.
 */
export interface ChatMessage {
  /** Speaker role; adapters hoist `system` turns where required (Anthropic, Gemini). */
  role: 'system' | 'user' | 'assistant';
  /** Primary textual prompt or response body. */
  content: string;
  /** Optional screenshots or visual artifacts for `VISION`-tier requests. */
  images?: ImageAttachment[];
}

/**
 * Token and cost accounting breakdown for a single completion call.
 */
export interface TokenUsage {
  /** Input tokens reported by the provider or estimated deterministically. */
  promptTokens: number;
  /** Output tokens reported by the provider or estimated deterministically. */
  completionTokens: number;
  /** Combined prompt + completion tokens billed to the budget tracker. */
  totalTokens: number;
  /** Blended USD estimate (`0` for `local-heuristic` offline calls). */
  estimatedCostUsd: number;
}

/**
 * Optional hard ceilings enforced by {@link TokenBudgetTracker}.
 * Any omitted field is treated as unbounded; set ceilings are checked both
 * pre-flight (before external API spend) and post-completion.
 */
export interface TokenBudget {
  /** Upper bound on cumulative prompt + completion tokens across the session. */
  maxTotalTokens?: number;
  /** Upper bound on cumulative prompt (input) tokens. */
  maxPromptTokens?: number;
  /** Upper bound on cumulative completion (output) tokens. */
  maxCompletionTokens?: number;
  /** Upper bound on total completion requests issued through the gateway. */
  maxRequests?: number;
  /** Upper bound on cumulative estimated USD spend. */
  maxCostUsd?: number;
}

/**
 * Cumulative token, request, and cost telemetry broken down by tier and provider.
 * Enables cost attribution across `REASONING`/`ECONOMICAL`/`VISION` traffic and
 * makes offline fallback usage visible in run reports.
 */
export interface TokenUsageSummary {
  /** Total completed requests recorded in this tracker window. */
  totalRequests: number;
  /** Cumulative input tokens across all providers. */
  promptTokens: number;
  /** Cumulative output tokens across all providers. */
  completionTokens: number;
  /** Cumulative combined tokens across all providers. */
  totalTokens: number;
  /** Cumulative estimated USD spend rounded to 6 decimal places. */
  estimatedCostUsd: number;
  /** Per-tier request, token, and USD breakdown for routing optimization. */
  byTier: Record<ModelTier, { requests: number; totalTokens: number; estimatedCostUsd: number }>;
  /** Per-provider request and token totals (including `local-heuristic` fallbacks). */
  byProvider: Record<ModelProviderKind, { requests: number; totalTokens: number }>;
}

/**
 * Normalized completion request accepted by {@link ModelGateway.complete}.
 */
export interface CompletionRequest {
  /** Capability tier controlling model selection and pricing; defaults to `'ECONOMICAL'`. */
  tier?: ModelTier;
  /** Ordered conversation history sent to the model. */
  messages: ChatMessage[];
  /** Sampling temperature; adapters default to `0.1` to maximize QA determinism. */
  temperature?: number;
  /** Optional output token cap forwarded to the underlying provider. */
  maxTokens?: number;
  /** Output constraint; `'json'` enables provider JSON modes and structured local heuristics. */
  responseFormat?: 'text' | 'json';
  /** Domain label (e.g., `supervisor-plan`, `root-cause`) guiding deterministic offline heuristics. */
  taskHint?: string;
  /** Caller-defined diagnostic metadata attached to the request context. */
  metadata?: Record<string, unknown>;
  /** Optional per-call provider override honored when that provider is configured. */
  preferredProvider?: ModelProviderKind;
}

/**
 * Normalized completion envelope returned by all {@link ModelProvider} implementations.
 */
export interface CompletionResponse {
  /** Generated text or JSON string content. */
  content: string;
  /** Concrete provider that fulfilled the request (may be `'local-heuristic'` on fallback). */
  provider: ModelProviderKind;
  /** Concrete model identifier invoked on the selected provider. */
  model: string;
  /** Resolved capability tier attributed to this call for budget accounting. */
  tier: ModelTier;
  /** Token counts and estimated USD cost for this completion. */
  usage: TokenUsage;
  /** Wall-clock request duration in milliseconds (clamped to >= 1ms). */
  latencyMs: number;
  /** `true` when fulfilled by local heuristics or a schema-validation fallback factory. */
  fallbackUsed: boolean;
  /** Normalized termination reason across heterogeneous vendor status codes. */
  finishReason: 'stop' | 'length' | 'fallback' | 'error';
  /** Optional raw vendor payload retained for low-level debugging. */
  raw?: unknown;
}

/**
 * Adapter contract implemented by each concrete LLM backend and the local heuristic engine.
 * Isolates provider-specific auth, wire payloads, and tier-to-model defaults from gateway orchestration.
 */
export interface ModelProvider {
  /** Stable provider discriminator used for registry indexing and telemetry. */
  readonly kind: ModelProviderKind;
  /** Human-readable provider label for logs and diagnostics. */
  readonly name: string;
  /** Returns `true` when required credentials (or local runtime) are ready for requests. */
  isConfigured(): boolean;
  /** Maps a logical {@link ModelTier} to this provider's default concrete model ID. */
  defaultModelForTier(tier: ModelTier): string;
  /** Executes a completion against the given concrete `model` and normalizes the response. */
  complete(request: CompletionRequest, model: string): Promise<CompletionResponse>;
}

/**
 * Configuration options for constructing a {@link ModelGateway} instance.
 */
export interface ModelGatewayConfig {
  /** Default routing preference; `'mock'` and `'local'` explicitly pin offline heuristics. */
  defaultProvider?: ModelProviderKind | 'auto' | 'mock' | 'local';
  /** When `true` (default), transient external provider failures degrade cleanly to `local-heuristic`. */
  fallbackToLocal?: boolean;
  /** Explicit per-tier model ID overrides taking precedence over env vars and provider defaults. */
  tierModels?: Partial<Record<ModelTier, string>>;
  /** Session-level token, request, and cost ceilings enforced by {@link TokenBudgetTracker}. */
  budget?: TokenBudget;
  /** HTTP headers/body timeout in milliseconds applied to external provider adapters. */
  timeoutMs?: number;
  /** Explicit OpenAI-compatible credentials and optional enterprise/proxy base URL. */
  openai?: {
    apiKey?: string;
    baseUrl?: string;
    extraHeaders?: Record<string, string>;
    models?: Partial<Record<ModelTier, string>>;
    allowEmptyApiKey?: boolean;
  };
  /** Explicit Anthropic credentials and optional proxy base URL. */
  anthropic?: {
    apiKey?: string;
    baseUrl?: string;
    extraHeaders?: Record<string, string>;
    models?: Partial<Record<ModelTier, string>>;
  };
  /** Explicit Google Gemini credentials and optional endpoint base URL. */
  gemini?: {
    apiKey?: string;
    baseUrl?: string;
    extraHeaders?: Record<string, string>;
    models?: Partial<Record<ModelTier, string>>;
  };
}

/**
 * Live runtime configuration payload passed to {@link ModelGateway.applyRuntimeConfig}
 * to hot-reload provider endpoints, credentials, tier model mappings, extra HTTP headers,
 * token budget ceilings, and local failover policy without restarting the process.
 */
export interface ModelGatewayRuntimeConfig {
  /** Optional database `ModelProviderConfig.id` backing this active profile. */
  configId?: string;
  /** Optional human-readable profile name (e.g., `"DeepSeek 官方"`). */
  name?: string;
  /** Target provider backend kind to activate immediately. */
  providerKind: ModelProviderKind;
  /** Custom OpenAI-compatible or vendor endpoint base URL. */
  baseUrl?: string;
  /** Decrypted runtime API key kept strictly in process memory. */
  apiKey?: string;
  /** Optional per-tier model overrides (`REASONING`, `ECONOMICAL`, `VISION`). */
  models?: Partial<Record<ModelTier, string>>;
  /** Optional custom HTTP headers forwarded on upstream model API requests. */
  extraHeaders?: Record<string, string>;
  /** Optional HTTP request timeout override in milliseconds. */
  timeoutMs?: number;
  /** Optional session total-token ceiling applied immediately to the budget tracker. */
  maxTotalTokens?: number;
  /** Whether transient remote failures fall back to `local-heuristic` (defaults to `true`). */
  fallbackToLocal?: boolean;
}

/**
 * Sanitized runtime metadata snapshot returned by {@link ModelGateway.getActiveRuntimeMeta}
 * for `/api/v1/system/models` diagnostics. Never exposes raw API keys or secrets.
 */
export interface ModelGatewayRuntimeMeta {
  /** Database `ModelProviderConfig.id` when activated from persistent configuration. */
  configId?: string;
  /** Human-readable display name of the active provider profile. */
  configName?: string;
  /** Active remote endpoint base URL when running against an HTTP provider. */
  baseUrl?: string;
  /** Indicates whether an API key is loaded in memory (without exposing its value). */
  hasApiKey: boolean;
  /** Whether upstream errors degrade cleanly to `local-heuristic`. */
  fallbackToLocal: boolean;
  /** Concrete {@link ModelProviderKind} currently selected for routing. */
  providerKind: ModelProviderKind;
}

/**
 * Error thrown when a completion request or completed response breaches a configured {@link TokenBudget} ceiling.
 * Carries both the immutable usage snapshot and configured limits so orchestrators can halt runs cleanly
 * and report exact exhaustion metrics without re-querying the gateway.
 */
export class TokenBudgetExceededError extends Error {
  /** Point-in-time cumulative usage snapshot captured when the ceiling was tripped. */
  public readonly summary: TokenUsageSummary;
  /** Active budget limits that were evaluated against {@link summary}. */
  public readonly budget: TokenBudget;

  /**
   * Creates a budget-exceeded error with structured usage and limit context.
   * @param message Human-readable description identifying which ceiling was breached.
   * @param summary Defensive copy of current cumulative usage metrics.
   * @param budget Configured budget limits enforced by the tracker.
   */
  constructor(message: string, summary: TokenUsageSummary, budget: TokenBudget) {
    super(message);
    this.name = 'TokenBudgetExceededError';
    this.summary = summary;
    this.budget = budget;
  }
}

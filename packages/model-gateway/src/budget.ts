/**
 * Token estimation, blended tier pricing, and two-phase budget enforcement.
 * Keeps runaway multi-agent QA loops bounded by enforcing request, token, and
 * USD spend ceilings both *before* dispatching external HTTP calls (pre-flight)
 * and *after* provider-reported usage is committed (post-completion).
 */
import {
  TokenBudgetExceededError,
  type ModelProviderKind,
  type ModelTier,
  type TokenBudget,
  type TokenUsage,
  type TokenUsageSummary,
} from './types';

/**
 * Conservative blended USD pricing per 1,000 tokens by logical tier.
 * Using tier-level rates decouples budget guardrails from volatile per-model
 * vendor price tables while preserving the ~7.5x cost gap between `REASONING`
 * and `ECONOMICAL` routing tiers.
 */
const COST_PER_1K_TOKENS_USD: Record<ModelTier, { prompt: number; completion: number }> = {
  REASONING: { prompt: 0.003, completion: 0.012 },
  ECONOMICAL: { prompt: 0.0004, completion: 0.0016 },
  VISION: { prompt: 0.0025, completion: 0.01 },
};

/**
 * Estimates token count deterministically without shipping heavy BPE tokenizer tables.
 * Uses a ~3.5 characters-per-token heuristic tuned to stay safely conservative across
 * mixed English/code ASCII (~4 chars/token) and denser Chinese/CJK prompts (~1.5–2 chars/token).
 * @param text Raw message or completion text to measure.
 * @returns Estimated token count (`0` for empty strings, at least `1` for non-empty text).
 */
export function estimateTokenCount(text: string): number {
  if (!text) return 0;
  // Deterministic heuristic: ~3.5 chars per token on mixed ASCII/CJK text
  return Math.max(1, Math.ceil(text.length / 3.5));
}

/**
 * Calculates blended USD cost for a single completion based on tier and token counts.
 * Always returns `0` for `local-heuristic` so offline fallback runs never burn USD budgets.
 * @param tier Logical model tier attributed to the completion.
 * @param provider Concrete provider that executed the call.
 * @param promptTokens Input token count.
 * @param completionTokens Output token count.
 * @returns Estimated USD cost rounded to 6 decimal places to avoid IEEE-754 accumulation drift.
 */
export function estimateCostUsd(
  tier: ModelTier,
  provider: ModelProviderKind,
  promptTokens: number,
  completionTokens: number
): number {
  // Local heuristic execution is purely in-process and incurs zero external billing.
  if (provider === 'local-heuristic') {
    return 0;
  }
  const rates = COST_PER_1K_TOKENS_USD[tier];
  const cost =
    (promptTokens / 1000) * rates.prompt + (completionTokens / 1000) * rates.completion;
  // Clamp to 6 decimals so micro-cent additions stay clean in telemetry and threshold checks.
  return Number(cost.toFixed(6));
}

/**
 * Stateful session accumulator that enforces {@link TokenBudget} ceilings across
 * all requests flowing through a {@link ModelGateway}.
 * Operates in two phases:
 * 1. {@link assertCanMakeRequest} fails fast *before* a network request is sent using
 *    accumulated counts plus the estimated prompt size.
 * 2. {@link record} commits actual usage *after* completion and enforces output-dependent
 *    ceilings (`maxTotalTokens`, `maxCompletionTokens`, `maxCostUsd`).
 */
export class TokenBudgetTracker {
  private budget: TokenBudget;
  private summary: TokenUsageSummary;

  /**
   * Initializes a budget tracker with a defensive copy of the configured limits.
   * @param budget Optional request, token, and USD ceilings; omitted fields are unbounded.
   */
  constructor(budget: TokenBudget = {}) {
    // Shallow-copy budget so external mutations to the caller's config cannot relax active ceilings.
    this.budget = { ...budget };
    this.summary = this.createEmptySummary();
  }

  /**
   * Constructs a zeroed usage summary pre-populated with every tier and provider key
   * so telemetry consumers never encounter missing map entries.
   */
  private createEmptySummary(): TokenUsageSummary {
    return {
      totalRequests: 0,
      promptTokens: 0,
      completionTokens: 0,
      totalTokens: 0,
      estimatedCostUsd: 0,
      byTier: {
        REASONING: { requests: 0, totalTokens: 0, estimatedCostUsd: 0 },
        ECONOMICAL: { requests: 0, totalTokens: 0, estimatedCostUsd: 0 },
        VISION: { requests: 0, totalTokens: 0, estimatedCostUsd: 0 },
      },
      byProvider: {
        openai: { requests: 0, totalTokens: 0 },
        anthropic: { requests: 0, totalTokens: 0 },
        gemini: { requests: 0, totalTokens: 0 },
        'local-heuristic': { requests: 0, totalTokens: 0 },
      },
    };
  }

  /**
   * Pre-flight guardrail invoked before dispatching a completion to any provider.
   * Prevents starting requests that are already guaranteed to breach request, prompt,
   * total-token, or USD ceilings.
   * @param estimatedPromptTokens Heuristic token count for the pending prompt messages.
   * @throws {TokenBudgetExceededError} When any pre-flight ceiling would be violated.
   */
  public assertCanMakeRequest(estimatedPromptTokens = 0): void {
    // Use `>=` for request count because executing this call would push totalRequests past maxRequests.
    if (
      this.budget.maxRequests !== undefined &&
      this.summary.totalRequests >= this.budget.maxRequests
    ) {
      throw new TokenBudgetExceededError(
        `Model request budget exceeded: ${this.summary.totalRequests} >= ${this.budget.maxRequests}`,
        this.getSummary(),
        this.budget
      );
    }

    if (
      this.budget.maxPromptTokens !== undefined &&
      this.summary.promptTokens + estimatedPromptTokens > this.budget.maxPromptTokens
    ) {
      throw new TokenBudgetExceededError(
        `Model prompt token budget exceeded: ${this.summary.promptTokens + estimatedPromptTokens} > ${this.budget.maxPromptTokens}`,
        this.getSummary(),
        this.budget
      );
    }

    if (
      this.budget.maxTotalTokens !== undefined &&
      this.summary.totalTokens + estimatedPromptTokens > this.budget.maxTotalTokens
    ) {
      throw new TokenBudgetExceededError(
        `Model total token budget exceeded: ${this.summary.totalTokens + estimatedPromptTokens} > ${this.budget.maxTotalTokens}`,
        this.getSummary(),
        this.budget
      );
    }

    // Halt immediately once spend reaches the USD cap so no additional billable round-trip starts.
    if (
      this.budget.maxCostUsd !== undefined &&
      this.summary.estimatedCostUsd >= this.budget.maxCostUsd
    ) {
      throw new TokenBudgetExceededError(
        `Model cost budget exceeded: $${this.summary.estimatedCostUsd} >= $${this.budget.maxCostUsd}`,
        this.getSummary(),
        this.budget
      );
    }
  }

  /**
   * Commits actual usage from a completed call and verifies post-completion ceilings.
   * Usage is always recorded *before* throwing so callers inspecting the error's
   * {@link TokenBudgetExceededError.summary} observe true total spend including the final call.
   * @param tier Capability tier used for the completed call.
   * @param provider Concrete provider that fulfilled the call.
   * @param usage Reported or estimated token and USD metrics.
   * @throws {TokenBudgetExceededError} When actual completion tokens, total tokens, or USD exceed limits.
   */
  public record(tier: ModelTier, provider: ModelProviderKind, usage: TokenUsage): void {
    this.summary.totalRequests += 1;
    this.summary.promptTokens += usage.promptTokens;
    this.summary.completionTokens += usage.completionTokens;
    this.summary.totalTokens += usage.totalTokens;
    // Normalize accumulated USD to 6 decimal places to prevent binary floating-point drift.
    this.summary.estimatedCostUsd = Number(
      (this.summary.estimatedCostUsd + usage.estimatedCostUsd).toFixed(6)
    );

    const tierStats = this.summary.byTier[tier];
    tierStats.requests += 1;
    tierStats.totalTokens += usage.totalTokens;
    tierStats.estimatedCostUsd = Number(
      (tierStats.estimatedCostUsd + usage.estimatedCostUsd).toFixed(6)
    );

    const providerStats = this.summary.byProvider[provider];
    providerStats.requests += 1;
    providerStats.totalTokens += usage.totalTokens;

    // Post-completion checks catch output-heavy responses whose final size wasn't known pre-flight.
    if (
      this.budget.maxTotalTokens !== undefined &&
      this.summary.totalTokens > this.budget.maxTotalTokens
    ) {
      throw new TokenBudgetExceededError(
        `Model total token budget exceeded after completion: ${this.summary.totalTokens} > ${this.budget.maxTotalTokens}`,
        this.getSummary(),
        this.budget
      );
    }
    if (
      this.budget.maxCompletionTokens !== undefined &&
      this.summary.completionTokens > this.budget.maxCompletionTokens
    ) {
      throw new TokenBudgetExceededError(
        `Model completion token budget exceeded: ${this.summary.completionTokens} > ${this.budget.maxCompletionTokens}`,
        this.getSummary(),
        this.budget
      );
    }
    if (
      this.budget.maxCostUsd !== undefined &&
      this.summary.estimatedCostUsd > this.budget.maxCostUsd
    ) {
      throw new TokenBudgetExceededError(
        `Model cost budget exceeded after completion: $${this.summary.estimatedCostUsd} > $${this.budget.maxCostUsd}`,
        this.getSummary(),
        this.budget
      );
    }
  }

  /**
   * Returns a deeply cloned snapshot of cumulative usage metrics.
   * Cloning nested `byTier` and `byProvider` objects prevents callers or trace sinks
   * from accidentally mutating the tracker's live accounting state.
   * @returns Detached {@link TokenUsageSummary} snapshot.
   */
  public getSummary(): TokenUsageSummary {
    return {
      totalRequests: this.summary.totalRequests,
      promptTokens: this.summary.promptTokens,
      completionTokens: this.summary.completionTokens,
      totalTokens: this.summary.totalTokens,
      estimatedCostUsd: this.summary.estimatedCostUsd,
      byTier: {
        REASONING: { ...this.summary.byTier.REASONING },
        ECONOMICAL: { ...this.summary.byTier.ECONOMICAL },
        VISION: { ...this.summary.byTier.VISION },
      },
      byProvider: {
        openai: { ...this.summary.byProvider.openai },
        anthropic: { ...this.summary.byProvider.anthropic },
        gemini: { ...this.summary.byProvider.gemini },
        'local-heuristic': { ...this.summary.byProvider['local-heuristic'] },
      },
    };
  }

  /**
   * Returns a defensive copy of the active {@link TokenBudget} limits.
   * @returns Cloned budget ceiling configuration.
   */
  public getBudget(): TokenBudget {
    return { ...this.budget };
  }

  /**
   * Hot-updates selected budget ceiling fields in place without resetting
   * accumulated usage telemetry. Used by {@link ModelGateway.applyRuntimeConfig}.
   * @param partial Partial budget fields to merge over current limits.
   */
  public updateBudget(partial: Partial<TokenBudget>): void {
    this.budget = {
      ...this.budget,
      ...partial,
    };
  }

  /**
   * Replaces the active budget ceiling configuration with a defensive copy
   * while preserving accumulated request and token counters.
   * @param next Complete replacement {@link TokenBudget} configuration.
   */
  public setBudget(next: TokenBudget): void {
    this.budget = { ...next };
  }

  /**
   * Clears all accumulated counters back to zero while retaining configured budget limits.
   * Useful when reusing a shared gateway across independent test runs or benchmark suites.
   */
  public reset(): void {
    this.summary = this.createEmptySummary();
  }
}

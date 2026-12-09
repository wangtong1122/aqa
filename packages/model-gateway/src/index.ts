/**
 * `@aqa/model-gateway` — Unified LLM egress boundary for the Autonomous QA Platform.
 * Centralizes tiered model routing (`REASONING`, `ECONOMICAL`, `VISION`),
 * multi-provider HTTP adapters (OpenAI, Anthropic, Gemini), two-phase token
 * budget accounting, and deterministic zero-network `local-heuristic` fallback
 * so all 13 QA agents share one auditable inference interface.
 * @packageDocumentation
 */

/** Canonical workspace package identifier exposed for runtime diagnostics and telemetry. */
export const PACKAGE_NAME = '@aqa/model-gateway' as const;

// Re-export core gateway contracts, secret crypto utilities, budget accounting, provider adapters, and orchestrator.
export * from './types';
export * from './secret-crypto';
export * from './budget';
export * from './providers';
export * from './gateway';

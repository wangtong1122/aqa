/**
 * `@aqa/agent-sdk` — Core runtime contracts for the 13-role Autonomous QA Platform.
 * Provides strict role-based permission isolation (with immutable frozen-expectation
 * invariants), file-backed skill bundle loading, the {@link BaseAgent} lifecycle
 * template, and the {@link AgentRegistry} dispatch table.
 * @packageDocumentation
 */

/** Canonical workspace package identifier exposed for runtime diagnostics. */
export const PACKAGE_NAME = '@aqa/agent-sdk' as const;

// Re-export role RBAC policies, skill bundle loader, base agent harness, and registry.
export * from './roles';
export * from './skills';
export * from './base-agent';
export * from './registry';

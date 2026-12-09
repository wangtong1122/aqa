/**
 * @module @aqa/agent-business-modeler
 * Business Modeler specialist agent (`business-modeler`) responsible for synthesizing AQA's
 * 7 canonical business models and detecting Expected-vs-Actual business rule drift.
 *
 * Read/write permission boundaries (`ROLE_POLICIES['business-modeler']`):
 * - Allowed: `ANALYZE_SOURCE`, `MUTATE_BUSINESS_MODELS` (persists domain models & drift records).
 * - Forbidden: `MUTATE_FROZEN_EXPECTATIONS`, `EXECUTE_TESTS`, `MODIFY_TARGET_CODE`,
 *   `RUN_DESTRUCTIVE_DB` — modeling stays strictly decoupled from test execution and SUT writes.
 * - Model tier: `REASONING` (`independentExecution: false`).
 */
import { BaseAgent, type AgentExecutionContext } from '@aqa/agent-sdk';
import { BusinessModelingEngine } from '@aqa/engine-business-model';
import type { TargetProfile } from '@aqa/shared-types';
import { z } from 'zod';

/** Canonical workspace package identifier for the Business Modeler agent. */
export const PACKAGE_NAME = '@aqa/agent-business-modeler' as const;

/**
 * Zod input contract validated by {@link BaseAgent.execute} prior to running business modeling.
 * `analysisSummary` and `targetProfile` remain `z.unknown()` at the agent boundary so upstream
 * callers can forward rich engine payloads without duplicating heavy domain schemas here.
 */
export const BusinessModelerInputSchema = z.object({
  projectId: z.string().min(1),
  analysisSummary: z.unknown().optional(),
  targetProfile: z.unknown().optional(),
});

/**
 * Zod output contract quantifying the persisted 7 business models and detected rule drift.
 */
export const BusinessModelerOutputSchema = z.object({
  projectId: z.string(),
  entities: z.number().int().nonnegative(),
  stateMachines: z.number().int().nonnegative(),
  permissionPolicies: z.number().int().nonnegative(),
  expectedRules: z.number().int().nonnegative(),
  actualRules: z.number().int().nonnegative(),
  driftCount: z.number().int().nonnegative(),
  features: z.number().int().nonnegative(),
});

/**
 * Specialist agent (`business-modeler`) that transforms static intelligence and target
 * profiles into persisted domain entities, state machines, RBAC matrices, expected/actual
 * rules, features, and drift findings via {@link BusinessModelingEngine}.
 */
export class BusinessModelerAgent extends BaseAgent<
  typeof BusinessModelerInputSchema,
  typeof BusinessModelerOutputSchema
> {
  public readonly role = 'business-modeler' as const;
  public readonly inputSchema = BusinessModelerInputSchema;
  public readonly outputSchema = BusinessModelerOutputSchema;
  private readonly modelingEngine = new BusinessModelingEngine();

  /**
   * Builds and persists all 7 business models plus Expected-vs-Actual rule drift diagnostics.
   * @param input Validated modeling request scoped to `projectId`.
   * @param _ctx Shared execution context (unused directly because persistence delegates to the engine).
   * @param trace Structured trace emitter recording phase progress for the agent runtime.
   * @returns Counts of synthesized entities, state machines, policies, rules, features, and drifts.
   */
  protected async run(
    input: z.infer<typeof BusinessModelerInputSchema>,
    _ctx: AgentExecutionContext,
    trace: (
      phase: 'START' | 'STEP' | 'MODEL' | 'TOOL' | 'COMPLETE' | 'ERROR',
      message: string,
      data?: Record<string, unknown>
    ) => void
  ) {
    // Enforce write-boundary guard before persisting models; execution/verifier roles lack this grant.
    this.requirePermission('MUTATE_BUSINESS_MODELS');
    trace('TOOL', `Building 7 business models & Expected-vs-Actual drift checks for ${input.projectId}`);

    // Delegate model derivation and Prisma persistence to the deterministic engine layer.
    const summary = await this.modelingEngine.buildAndPersistModels({
      projectId: input.projectId,
      analysisSummary: input.analysisSummary,
      targetProfile: input.targetProfile as TargetProfile | undefined,
    });

    // Return a minimal, schema-verified metric projection rather than large raw model graphs.
    return {
      projectId: summary.projectId,
      entities: summary.entities,
      stateMachines: summary.stateMachines,
      permissionPolicies: summary.permissionPolicies,
      expectedRules: summary.expectedRules,
      actualRules: summary.actualRules,
      driftCount: summary.driftCount,
      features: summary.features,
    };
  }
}

/**
 * Factory helper constructing a {@link BusinessModelerAgent} instance.
 * @returns Initialized Business Modeler agent.
 */
export function createBusinessModelerAgent(): BusinessModelerAgent {
  return new BusinessModelerAgent();
}

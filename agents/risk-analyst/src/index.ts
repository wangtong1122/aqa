/**
 * @module @aqa/agent-risk-analyst
 * Risk Analyst specialist agent (`risk-analyst`) computing multi-factor business, RBAC,
 * rule-drift, defect-history, and git change-impact risk scores for a project.
 *
 * Read/write permission boundaries (`ROLE_POLICIES['risk-analyst']`):
 * - Allowed: `ANALYZE_SOURCE`, `AUDIT_COVERAGE` (reads Knowledge Graph, models, and history;
 *   optionally persists computed feature risk scores when `persistFeatureScores` is `true`).
 * - Forbidden: `MUTATE_FROZEN_EXPECTATIONS`, `EXECUTE_TESTS`, `MODIFY_TARGET_CODE`,
 *   `RUN_DESTRUCTIVE_DB` — risk scoring prioritizes work for downstream designers/explorers
 *   without executing tests or altering test expectations.
 * - Model tier: `REASONING` (`independentExecution: false`).
 */
import { BaseAgent, type AgentExecutionContext } from '@aqa/agent-sdk';
import { RiskEngine } from '@aqa/risk-engine';
import { z } from 'zod';

/** Canonical workspace package identifier for the Risk Analyst agent. */
export const PACKAGE_NAME = '@aqa/agent-risk-analyst' as const;

/**
 * Zod input contract configuring project risk evaluation, optional git `changedPaths`
 * boost inputs, and whether to persist updated feature risk scores.
 */
export const RiskAnalystInputSchema = z.object({
  projectId: z.string().min(1),
  changedPaths: z.array(z.string()).default([]),
  persistFeatureScores: z.boolean().default(true),
});

/**
 * Zod output contract returning overall project risk score/level, blast-radius node count,
 * and the top 15 highest-risk features, APIs, or entities with human-readable rationale.
 */
export const RiskAnalystOutputSchema = z.object({
  projectId: z.string(),
  overallRiskScore: z.number(),
  overallRiskLevel: z.string(),
  impactedNodeCount: z.number().int().nonnegative(),
  topRisks: z.array(
    z.object({
      id: z.string(),
      kind: z.string(),
      name: z.string(),
      score: z.number(),
      level: z.string(),
      reasons: z.array(z.string()),
    })
  ),
});

/**
 * Specialist agent (`risk-analyst`) that ranks high-risk architectural surfaces via
 * {@link RiskEngine} to guide `RISK_GUIDED` exploration and prioritized test generation.
 */
export class RiskAnalystAgent extends BaseAgent<
  typeof RiskAnalystInputSchema,
  typeof RiskAnalystOutputSchema
> {
  public readonly role = 'risk-analyst' as const;
  public readonly inputSchema = RiskAnalystInputSchema;
  public readonly outputSchema = RiskAnalystOutputSchema;
  private readonly riskEngine = new RiskEngine();

  /**
   * Evaluates composite risk scores across project features, APIs, and entities, folding in
   * `changedPaths` blast radius when analyzing a PR or commit diff.
   * @param input Validated risk-scoring request.
   * @param _ctx Shared agent execution context.
   * @param trace Structured trace callback emitting tool execution progress.
   * @returns Aggregate project risk score/level, impacted node count, and top 15 risks.
   */
  protected async run(
    input: z.infer<typeof RiskAnalystInputSchema>,
    _ctx: AgentExecutionContext,
    trace: (
      phase: 'START' | 'STEP' | 'MODEL' | 'TOOL' | 'COMPLETE' | 'ERROR',
      message: string,
      data?: Record<string, unknown>
    ) => void
  ) {
    // Require AUDIT_COVERAGE before reading or persisting risk scores across project entities.
    this.requirePermission('AUDIT_COVERAGE');
    trace('TOOL', `Scoring business, RBAC, drift, and change-impact risks for ${input.projectId}`);

    const report = await this.riskEngine.scoreProjectRisks(
      input.projectId,
      input.changedPaths,
      { persistFeatureScores: input.persistFeatureScores }
    );

    return {
      projectId: report.projectId,
      overallRiskScore: report.overallRiskScore,
      overallRiskLevel: report.overallRiskLevel,
      impactedNodeCount: report.impactedNodeCount,
      // Cap serialized risks at 15 entries so orchestrator prompts and API responses stay compact.
      topRisks: report.topRisks.slice(0, 15).map((r) => ({
        id: r.id,
        kind: r.kind,
        name: r.name,
        score: r.score,
        level: r.level,
        reasons: r.reasons,
      })),
    };
  }
}

/**
 * Factory helper constructing a {@link RiskAnalystAgent} instance.
 * @returns Initialized Risk Analyst agent.
 */
export function createRiskAnalystAgent(): RiskAnalystAgent {
  return new RiskAnalystAgent();
}

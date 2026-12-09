/**
 * @module @aqa/agent-coverage-auditor
 * Independent quality-audit and evolution agents:
 * - {@link CoverageAuditorAgent} (`coverage-auditor`, `independentExecution: true`, `ECONOMICAL` tier):
 *   Measures 14-dimension business coverage honestly against full discovered project scope
 *   (never shrinking denominators to inflate coverage) and surfaces prioritized blind spots.
 *   Allowed: `AUDIT_COVERAGE`, `ANALYZE_SOURCE`. Forbidden: `EXECUTE_TESTS`, `MUTATE_FROZEN_EXPECTATIONS`.
 * - {@link EvolutionAgent} (`evolution-agent`, `independentExecution: true`, `REASONING` tier):
 *   Drives defect-pattern seeding, homologous risk scanning, business mutation self-evaluation,
 *   and release-gate decisions — enforcing the narrowest permission per action branch.
 *   Allowed: `RUN_MUTATION_TESTS`, `AUDIT_COVERAGE`, `ISSUE_RELEASE_VERDICT`, `AUTHOR_NEW_DSL`.
 *   Forbidden: `MUTATE_FROZEN_EXPECTATIONS`, `MODIFY_TARGET_CODE`, `RUN_DESTRUCTIVE_DB`.
 */
import { BaseAgent, type AgentExecutionContext } from '@aqa/agent-sdk';
import { CoverageCalculator } from '@aqa/coverage-core';
import { QualityEvolutionEngine } from '@aqa/engine-evolution';
import type { DefectCategory, TargetProfile } from '@aqa/shared-types';
import { z } from 'zod';

/** Canonical workspace package identifier hosting both `coverage-auditor` and `evolution-agent`. */
export const PACKAGE_NAME = '@aqa/agent-coverage-auditor' as const;

/**
 * Zod input contract for {@link CoverageAuditorAgent}, supporting both persisted snapshots
 * (`persist: true`) and read-only on-demand previews (`persist: false`).
 */
export const CoverageAuditorInputSchema = z.object({
  projectId: z.string().min(1),
  testRunId: z.string().optional(),
  persist: z.boolean().default(true),
});

/**
 * Zod output contract returning overall 14-dimension coverage, per-dimension metrics,
 * and the top 10 prioritized testing blind spots.
 */
export const CoverageAuditorOutputSchema = z.object({
  projectId: z.string(),
  snapshotId: z.string().optional(),
  overallScore: z.number(),
  blindSpotCount: z.number().int().nonnegative(),
  metrics: z.record(z.number()),
  topBlindSpots: z.array(
    z.object({
      dimension: z.string(),
      severity: z.string(),
      title: z.string(),
      recommendation: z.string(),
    })
  ),
});

/**
 * Coverage Auditor Agent (`coverage-auditor`).
 * Audits all 14 business coverage dimensions strictly against discovered project scope so
 * untested routes, states, roles, and rules remain visible as actionable blind spots.
 */
export class CoverageAuditorAgent extends BaseAgent<
  typeof CoverageAuditorInputSchema,
  typeof CoverageAuditorOutputSchema
> {
  public readonly role = 'coverage-auditor' as const;
  public readonly inputSchema = CoverageAuditorInputSchema;
  public readonly outputSchema = CoverageAuditorOutputSchema;
  private readonly calculator = new CoverageCalculator();

  /**
   * Computes 14-dimension coverage metrics and optionally persists a historical snapshot.
   * @param input Validated audit parameters specifying `projectId`, optional `testRunId`, and `persist`.
   * @param _ctx Shared agent execution context.
   * @param trace Structured trace callback.
   * @returns Aggregate score, full dimension map, and top 10 blind-spot recommendations.
   */
  protected async run(
    input: z.infer<typeof CoverageAuditorInputSchema>,
    _ctx: AgentExecutionContext,
    trace: (
      phase: 'START' | 'STEP' | 'MODEL' | 'TOOL' | 'COMPLETE' | 'ERROR',
      message: string,
      data?: Record<string, unknown>
    ) => void
  ) {
    // Enforce independent auditing permission; execution-only agents cannot publish official snapshots.
    this.requirePermission('AUDIT_COVERAGE');
    trace('TOOL', `Calculating 14-dimension coverage snapshot for ${input.projectId}`);

    if (input.persist) {
      const result = await this.calculator.computeAndPersistSnapshot(
        input.projectId,
        input.testRunId
      );
      return {
        projectId: input.projectId,
        snapshotId: result.snapshot.id,
        overallScore: result.overallScore,
        blindSpotCount: result.blindSpots.length,
        metrics: result.metrics as Record<string, number>,
        // Truncate serialized blind spots to the top 10 so downstream agent prompts stay bounded.
        topBlindSpots: result.blindSpots.slice(0, 10).map((b) => ({
          dimension: b.dimension,
          severity: b.severity,
          title: b.title,
          recommendation: b.recommendation,
        })),
      };
    }

    // Dry-run calculation path skips DB writes for fast ad-hoc coverage inspection.
    const result = await this.calculator.calculateCoverage(
      input.projectId,
      input.testRunId
    );
    return {
      projectId: input.projectId,
      overallScore: result.overallScore,
      blindSpotCount: result.blindSpots.length,
      metrics: result.metrics as Record<string, number>,
      topBlindSpots: result.blindSpots.slice(0, 10).map((b) => ({
        dimension: b.dimension,
        severity: b.severity,
        title: b.title,
        recommendation: b.recommendation,
      })),
    };
  }
}

/**
 * Zod input contract selecting one of the four Quality Evolution workflows
 * (`seed-patterns`, `mutation-eval`, `release-check`, or `homologous-scan`).
 */
export const EvolutionAgentInputSchema = z.object({
  projectId: z.string().min(1),
  action: z
    .enum(['seed-patterns', 'mutation-eval', 'release-check', 'homologous-scan'])
    .default('mutation-eval'),
  testRunId: z.string().optional(),
  targetProfile: z.unknown().optional(),
  defectCategory: z.string().optional(),
});

/**
 * Zod output contract returning action-specific telemetry (mutation kill score, release verdict,
 * seeded pattern count, or homologous targets) alongside a concise human-readable summary.
 */
export const EvolutionAgentOutputSchema = z.object({
  projectId: z.string(),
  action: z.string(),
  mutationScore: z.number().optional(),
  releaseVerdict: z.string().optional(),
  qualityScore: z.number().optional(),
  patternsSeeded: z.number().int().optional(),
  homologousTargetsFound: z.number().int().optional(),
  summary: z.string(),
});

/**
 * Quality Evolution Agent (`evolution-agent`).
 * Orchestrates business mutation self-evaluation, canonical defect pattern seeding,
 * homologous risk scanning, and final release-gate decisions with per-action RBAC checks.
 */
export class EvolutionAgent extends BaseAgent<
  typeof EvolutionAgentInputSchema,
  typeof EvolutionAgentOutputSchema
> {
  public readonly role = 'evolution-agent' as const;
  public readonly inputSchema = EvolutionAgentInputSchema;
  public readonly outputSchema = EvolutionAgentOutputSchema;
  private readonly evolutionEngine = new QualityEvolutionEngine();

  /**
   * Dispatches the requested evolution action after asserting the narrowest matching
   * permission in `ROLE_POLICIES['evolution-agent']`.
   * @param input Validated evolution command and target context.
   * @param _ctx Shared agent execution context.
   * @param trace Structured trace callback.
   * @returns Action-specific quantitative metrics and summary string.
   */
  protected async run(
    input: z.infer<typeof EvolutionAgentInputSchema>,
    _ctx: AgentExecutionContext,
    trace: (
      phase: 'START' | 'STEP' | 'MODEL' | 'TOOL' | 'COMPLETE' | 'ERROR',
      message: string,
      data?: Record<string, unknown>
    ) => void
  ) {
    if (input.action === 'seed-patterns') {
      // Seeding canonical defect patterns requires coverage-audit authority without executing tests.
      this.requirePermission('AUDIT_COVERAGE');
      const seeded = await this.evolutionEngine.seedDefaultDefectPatterns(input.projectId);
      return {
        projectId: input.projectId,
        action: input.action,
        patternsSeeded: seeded.length,
        summary: `Seeded ${seeded.length} canonical defect patterns.`,
      };
    }

    if (input.action === 'homologous-scan') {
      // Homologous scans may synthesize new regression candidates, so require AUTHOR_NEW_DSL.
      this.requirePermission('AUTHOR_NEW_DSL');
      // Default to SECURITY_PERMISSION when caller omits a category to prioritize high-impact RBAC clones.
      const cat = (input.defectCategory ?? 'SECURITY_PERMISSION') as DefectCategory;
      const scan = await this.evolutionEngine.scanHomologousRisks(input.projectId, cat);
      return {
        projectId: input.projectId,
        action: input.action,
        homologousTargetsFound: scan.homologousTargets.length,
        summary: `Found ${scan.homologousTargets.length} homologous targets for ${cat}.`,
      };
    }

    if (input.action === 'release-check') {
      // Gate verdicts carry merge-blocking authority and are restricted to ISSUE_RELEASE_VERDICT.
      this.requirePermission('ISSUE_RELEASE_VERDICT');
      trace('TOOL', `Evaluating release readiness gate for ${input.projectId}`);
      const decision = await this.evolutionEngine.evaluateReleaseDecision(
        input.projectId,
        input.testRunId
      );
      return {
        projectId: input.projectId,
        action: input.action,
        releaseVerdict: decision.verdict,
        qualityScore: decision.qualityScore,
        summary: `Release verdict: ${decision.verdict} (qualityScore=${decision.qualityScore}, riskScore=${decision.riskScore})`,
      };
    }

    // Default branch (`mutation-eval`): evaluates whether existing tests catch injected business mutants.
    this.requirePermission('RUN_MUTATION_TESTS');
    trace('TOOL', `Executing business mutation self-evaluation for ${input.projectId}`);
    const evalRes = await this.evolutionEngine.runBusinessMutationEvaluation({
      projectId: input.projectId,
      testRunId: input.testRunId,
      targetProfile: input.targetProfile as TargetProfile | undefined,
    });
    return {
      projectId: input.projectId,
      action: input.action,
      mutationScore: evalRes.mutationScore,
      summary: `Mutation score ${evalRes.mutationScore.toFixed(1)}% (${evalRes.killedMutants}/${evalRes.totalMutants} killed).`,
    };
  }
}

/**
 * Factory helper constructing a {@link CoverageAuditorAgent} instance.
 * @returns Initialized Coverage Auditor agent.
 */
export function createCoverageAuditorAgent(): CoverageAuditorAgent {
  return new CoverageAuditorAgent();
}

/**
 * Factory helper constructing an {@link EvolutionAgent} instance.
 * @returns Initialized Quality Evolution agent.
 */
export function createEvolutionAgent(): EvolutionAgent {
  return new EvolutionAgent();
}

/**
 * @module @aqa/agent-verifier
 * Independent verification and defect-triage agents upholding AQA's strict separation between
 * test authoring, test judgment, and root-cause investigation:
 * - {@link TestVerifierAgent} (`test-verifier`, `independentExecution: true`, `REASONING` tier):
 *   Allowed: `EXECUTE_TESTS`, `RECORD_DEFECTS`.
 *   Forbidden: `MUTATE_FROZEN_EXPECTATIONS`, `AUTHOR_NEW_DSL`, `APPROVE_RULES`,
 *   `MUTATE_BUSINESS_MODELS`, `MODIFY_TARGET_CODE`, `RUN_DESTRUCTIVE_DB`.
 *   Executes persisted Unified Test DSL plans verbatim and delegates verdict assignment to the
 *   independent 8-layer {@link TestOracleEngine} with SHA-256 `frozenExpectationHash` verification.
 * - {@link BugInvestigatorAgent} (`bug-investigator`, `independentExecution: true`, `REASONING` tier):
 *   Allowed: `RECORD_DEFECTS`, `ANALYZE_SOURCE`, `AUTHOR_NEW_DSL`.
 *   Forbidden: `MUTATE_FROZEN_EXPECTATIONS`, `APPROVE_RULES`, `MODIFY_TARGET_CODE`,
 *   `RUN_DESTRUCTIVE_DB`.
 *   Synthesizes canonical defect classification, root cause, fix hints, and homologous risk keywords.
 */
import { BaseAgent, type AgentExecutionContext } from '@aqa/agent-sdk';
import { prisma } from '@aqa/database';
import { compileTestDsl, type CompiledExecutionPlan } from '@aqa/dsl-compiler';
import { TestOracleEngine } from '@aqa/engine-oracle';
import { executeCompiledPlan } from '@aqa/runners';
import type { TargetProfile } from '@aqa/shared-types';
import { parseTestDsl } from '@aqa/test-dsl';
import { z } from 'zod';

/** Canonical workspace package identifier hosting both `test-verifier` and `bug-investigator`. */
export const PACKAGE_NAME = '@aqa/agent-verifier' as const;

/**
 * Zod input contract for {@link TestVerifierAgent}, referencing a persisted `TestCase` ID
 * so verification always runs against the stored, author-locked DSL specification.
 */
export const TestVerifierInputSchema = z.object({
  projectId: z.string().min(1),
  testRunId: z.string().optional(),
  testCaseId: z.string().min(1),
  targetProfile: z.unknown().optional(),
});

/**
 * Zod output contract capturing the independent 6-state Oracle verdict, SHA-256
 * `frozenHashVerified` integrity check, assertion tallies, and execution latency.
 */
export const TestVerifierOutputSchema = z.object({
  testCaseId: z.string(),
  verdict: z.string(),
  frozenHashVerified: z.boolean(),
  passedAssertions: z.number().int().nonnegative(),
  failedAssertions: z.number().int().nonnegative(),
  inconclusiveAssertions: z.number().int().nonnegative(),
  durationMs: z.number().int().nonnegative(),
});

/**
 * Independent Test Verifier Agent (`test-verifier`).
 * Executes compiled plans and evaluates all 8 Oracle layers against the immutable SHA-256
 * `frozenExpectationHash`. Strictly prohibited from authoring, approving, or weakening expectations.
 */
export class TestVerifierAgent extends BaseAgent<
  typeof TestVerifierInputSchema,
  typeof TestVerifierOutputSchema
> {
  public readonly role = 'test-verifier' as const;
  public readonly inputSchema = TestVerifierInputSchema;
  public readonly outputSchema = TestVerifierOutputSchema;
  private readonly oracleEngine = new TestOracleEngine();

  /**
   * Loads the stored test case, compiles its frozen execution plan, runs it via `@aqa/runners`,
   * and evaluates all 8 independent Oracle layers without altering expected assertions.
   * @param input Validated verification request referencing `testCaseId`.
   * @param _ctx Shared agent execution context.
   * @param trace Structured trace callback emitting execution and Oracle phases.
   * @returns Honest 6-state verdict, frozen-hash verification status, and assertion breakdown.
   */
  protected async run(
    input: z.infer<typeof TestVerifierInputSchema>,
    _ctx: AgentExecutionContext,
    trace: (
      phase: 'START' | 'STEP' | 'MODEL' | 'TOOL' | 'COMPLETE' | 'ERROR',
      message: string,
      data?: Record<string, unknown>
    ) => void
  ) {
    // Enforce execution-only verifier boundary; authoring/mutation permissions are denied to this role.
    this.requirePermission('EXECUTE_TESTS');
    // Fail fast if testCaseId does not exist rather than masking missing cases as skipped/passed.
    const tc = await prisma.testCase.findUniqueOrThrow({
      where: { id: input.testCaseId },
    });

    // Prefer structured `dslJson` over `dslYaml` to avoid redundant YAML parsing when JSON is stored.
    const dsl = parseTestDsl(tc.dslJson ?? tc.dslYaml);
    // Allow lazy resolution of `${env.*}` and step-output variables during runner execution.
    const compiledPlan: CompiledExecutionPlan = compileTestDsl(dsl, {
      strictBindings: false,
    });

    trace('TOOL', `Executing frozen plan ${compiledPlan.planId} (hash=${compiledPlan.frozenExpectationHash.slice(0, 12)}...)`);
    // Execute steps strictly via the sandboxed runner layer; the verifier never evaluates assertions itself.
    const executionResult = await executeCompiledPlan(compiledPlan, {
      projectId: input.projectId,
      runId: input.testRunId,
      testCaseId: tc.id,
      targetProfile: input.targetProfile as TargetProfile | undefined,
    });

    trace('TOOL', `Running independent 8-layer Oracle evaluation`);
    // Independent Oracle re-verifies the SHA-256 frozen expectation hash and assigns the 6-state verdict.
    const oracle = await this.oracleEngine.evaluate({
      compiledPlan,
      executionResult,
      targetProfile: input.targetProfile as TargetProfile | undefined,
      projectId: input.projectId,
      testRunId: input.testRunId,
    });

    return {
      testCaseId: tc.id,
      verdict: oracle.verdict,
      frozenHashVerified: oracle.frozenHashVerified,
      passedAssertions: oracle.passedCount,
      failedAssertions: oracle.failedCount,
      inconclusiveAssertions: oracle.inconclusiveCount,
      durationMs: executionResult.durationMs,
    };
  }
}

/**
 * Zod input contract supplying failure evidence (expected vs actual behavior, failing Oracle
 * layer, API trace, and optional server log excerpt) to {@link BugInvestigatorAgent}.
 */
export const BugInvestigatorInputSchema = z.object({
  projectId: z.string().min(1),
  title: z.string().min(1),
  expectedBehavior: z.string().min(1),
  actualBehavior: z.string().min(1),
  oracleLayer: z.string().optional(),
  apiTrace: z.unknown().optional(),
  serverLogSnippet: z.string().optional(),
});

/**
 * Zod output contract capturing canonical `DefectCategory`, root-cause hypothesis, confidence
 * score, remediation hint, and `homologousRiskKeywords` for cross-codebase clone scanning.
 */
export const BugInvestigatorOutputSchema = z.object({
  category: z.string(),
  rootCause: z.string(),
  confidence: z.number(),
  suggestedFix: z.string(),
  homologousRiskKeywords: z.array(z.string()),
});

/**
 * Independent Bug Investigator Agent (`bug-investigator`).
 * Analyzes failure evidence to classify defect category, synthesize root cause and fix
 * guidance, and surface homologous risk keywords across the codebase.
 */
export class BugInvestigatorAgent extends BaseAgent<
  typeof BugInvestigatorInputSchema,
  typeof BugInvestigatorOutputSchema
> {
  public readonly role = 'bug-investigator' as const;
  public readonly inputSchema = BugInvestigatorInputSchema;
  public readonly outputSchema = BugInvestigatorOutputSchema;

  /**
   * Classifies a verified failure and proposes root cause + homologous search keywords via
   * `ctx.modelGateway.completeJson`, with a deterministic offline fallback when no LLM is active.
   * @param input Validated failure evidence payload.
   * @param ctx Execution context providing the token-budgeted `modelGateway`.
   * @param trace Structured trace callback emitting model investigation progress.
   * @returns Structured defect triage result matching {@link BugInvestigatorOutputSchema}.
   */
  protected async run(
    input: z.infer<typeof BugInvestigatorInputSchema>,
    ctx: AgentExecutionContext,
    trace: (
      phase: 'START' | 'STEP' | 'MODEL' | 'TOOL' | 'COMPLETE' | 'ERROR',
      message: string,
      data?: Record<string, unknown>
    ) => void
  ) {
    // Enforce defect-recording authority before producing official root-cause triage records.
    this.requirePermission('RECORD_DEFECTS');
    trace('MODEL', `Investigating failure root cause for '${input.title}'`);

    // Request schema-enforced JSON on the role's default tier (`REASONING`); offline fallback
    // returns a conservative FUNCTIONAL triage with reusable homologous keywords.
    const { data } = await ctx.modelGateway.completeJson(
      {
        tier: this.policy.defaultTier,
        taskHint: 'defect-root-cause',
        messages: [
          {
            role: 'system',
            content:
              'Classify the defect into a canonical DefectCategory and provide a concise rootCause, confidence (0-1), suggestedFix, and homologousRiskKeywords.',
          },
          {
            role: 'user',
            content: JSON.stringify({
              title: input.title,
              expectedBehavior: input.expectedBehavior,
              actualBehavior: input.actualBehavior,
              oracleLayer: input.oracleLayer,
              apiTrace: input.apiTrace,
              serverLogSnippet: input.serverLogSnippet,
            }),
          },
        ],
      },
      BugInvestigatorOutputSchema,
      () => ({
        category: 'FUNCTIONAL',
        rootCause: `Expected "${input.expectedBehavior}" but observed "${input.actualBehavior}".`,
        confidence: 0.72,
        suggestedFix: 'Review handler validation and state invariants for the failing route.',
        homologousRiskKeywords: ['validation', 'invariant'],
      })
    );

    return data;
  }
}

/**
 * Factory helper constructing a {@link TestVerifierAgent} instance.
 * @returns Initialized Independent Test Verifier agent.
 */
export function createTestVerifierAgent(): TestVerifierAgent {
  return new TestVerifierAgent();
}

/**
 * Factory helper constructing a {@link BugInvestigatorAgent} instance.
 * @returns Initialized Independent Bug Investigator agent.
 */
export function createBugInvestigatorAgent(): BugInvestigatorAgent {
  return new BugInvestigatorAgent();
}

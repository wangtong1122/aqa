/**
 * @module @aqa/agent-test-designer
 * Test Designer specialist agent (`test-designer`) synthesizing Unified Test DSL test cases
 * across AQA's 9 systematic testing strategies and sealing each case's SHA-256
 * `frozenExpectationHash` prior to execution.
 *
 * Author-vs-Verifier separation boundary (`ROLE_POLICIES['test-designer']`):
 * - Allowed: `AUTHOR_NEW_DSL`, `ANALYZE_SOURCE`.
 * - Forbidden: `MUTATE_FROZEN_EXPECTATIONS`, `EXECUTE_TESTS`, `MODIFY_TARGET_CODE`,
 *   `RUN_DESTRUCTIVE_DB` — once expectations are compiled and hashed, Test Designer cannot
 *   run tests or weaken assertions in response to runtime failures; independent verification
 *   is delegated exclusively to `test-verifier`.
 * - Model tier: `REASONING` (`independentExecution: false`).
 */
import { BaseAgent, type AgentExecutionContext } from '@aqa/agent-sdk';
import {
  TestGenerationEngine,
  type TestGenerationStrategyInput,
} from '@aqa/engine-test-generation';
import type { TargetProfile } from '@aqa/shared-types';
import { z } from 'zod';

/** Canonical workspace package identifier for the Test Designer agent. */
export const PACKAGE_NAME = '@aqa/agent-test-designer' as const;

/**
 * Zod input contract specifying target project, optional strategy filters, diff-impacted
 * Knowledge Graph node IDs (for PR-scoped generation), natural-language prompt hints,
 * and a `persist` flag for dry-run vs database storage.
 */
export const TestDesignerInputSchema = z.object({
  projectId: z.string().min(1),
  targetProfile: z.unknown().optional(),
  strategies: z.array(z.string()).optional(),
  diffImpactedNodeIds: z.array(z.string()).optional(),
  prompt: z.string().optional(),
  persist: z.boolean().default(true),
});

/**
 * Zod output contract reporting synthesized test-case volume and the immutable SHA-256
 * `frozenCaseHashes` locked at generation time for downstream Oracle integrity verification.
 */
export const TestDesignerOutputSchema = z.object({
  projectId: z.string(),
  strategiesUsed: z.array(z.string()),
  scenariosCreated: z.number().int().nonnegative(),
  testCasesCreated: z.number().int().nonnegative(),
  assertionsCreated: z.number().int().nonnegative(),
  frozenCaseHashes: z.array(z.string()),
});

/**
 * Specialist agent (`test-designer`) that compiles business models and diff impact into
 * Unified Test DSL suites with cryptographically frozen expectations via {@link TestGenerationEngine}.
 */
export class TestDesignerAgent extends BaseAgent<
  typeof TestDesignerInputSchema,
  typeof TestDesignerOutputSchema
> {
  public readonly role = 'test-designer' as const;
  public readonly inputSchema = TestDesignerInputSchema;
  public readonly outputSchema = TestDesignerOutputSchema;
  private readonly testGenEngine = new TestGenerationEngine();

  /**
   * Generates Unified Test DSL scenarios/cases and returns their locked SHA-256 hashes.
   * @param input Validated generation configuration including optional strategies and diff scope.
   * @param _ctx Shared agent execution context.
   * @param trace Structured trace callback emitting generation progress.
   * @returns Counts of created scenarios, test cases, assertions, and frozen SHA-256 hashes.
   */
  protected async run(
    input: z.infer<typeof TestDesignerInputSchema>,
    _ctx: AgentExecutionContext,
    trace: (
      phase: 'START' | 'STEP' | 'MODEL' | 'TOOL' | 'COMPLETE' | 'ERROR',
      message: string,
      data?: Record<string, unknown>
    ) => void
  ) {
    // Enforce authoring boundary: only DSL-authoring roles hold AUTHOR_NEW_DSL, while
    // execution/verifier roles are blocked from generating or modifying test expectations.
    this.requirePermission('AUTHOR_NEW_DSL');
    trace('TOOL', `Synthesizing Unified Test DSL cases & locking frozen SHA-256 hashes`);

    // Delegate combinatorial/strategy synthesis, compilation, and SHA-256 freezing to the engine.
    const summary = await this.testGenEngine.generateForProject({
      projectId: input.projectId,
      targetProfile: input.targetProfile as TargetProfile | undefined,
      strategies: input.strategies as TestGenerationStrategyInput[] | undefined,
      diffImpactedNodeIds: input.diffImpactedNodeIds,
      prompt: input.prompt,
      persist: input.persist,
    });

    return {
      projectId: summary.projectId,
      strategiesUsed: summary.strategiesUsed,
      scenariosCreated: summary.scenariosCreated,
      testCasesCreated: summary.testCasesCreated,
      assertionsCreated: summary.assertionsCreated,
      // Expose every locked SHA-256 expectation digest for audit trails and anti-tamper checks.
      frozenCaseHashes: summary.generatedCases.map((c) => c.frozenExpectationHash),
    };
  }
}

/**
 * Factory helper constructing a {@link TestDesignerAgent} instance.
 * @returns Initialized Test Designer agent.
 */
export function createTestDesignerAgent(): TestDesignerAgent {
  return new TestDesignerAgent();
}

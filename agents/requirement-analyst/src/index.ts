/**
 * @module @aqa/agent-requirement-analyst
 * Requirement Analyst specialist agent (`requirement-analyst`) responsible for extracting
 * structured requirements from documentation/source repositories and synthesizing concise
 * requirement summaries via `@aqa/model-gateway`.
 *
 * Read/write permission boundaries (`ROLE_POLICIES['requirement-analyst']`):
 * - Allowed: `ANALYZE_SOURCE`, `MUTATE_BUSINESS_MODELS`.
 * - Forbidden: `MUTATE_FROZEN_EXPECTATIONS`, `EXECUTE_TESTS`, `MODIFY_TARGET_CODE`,
 *   `RUN_DESTRUCTIVE_DB` — requirements analysis never executes tests or modifies target code.
 * - Model tier: `REASONING` (`independentExecution: false`).
 */
import { BaseAgent, type AgentExecutionContext } from '@aqa/agent-sdk';
import { prisma } from '@aqa/database';
import { ProjectIntelligenceEngine } from '@aqa/engine-intelligence';
import { z } from 'zod';

/** Canonical workspace package identifier for the Requirement Analyst agent. */
export const PACKAGE_NAME = '@aqa/agent-requirement-analyst' as const;

/**
 * Zod input contract for {@link RequirementAnalystAgent}.
 * Supplying `repoPath` triggers fresh extraction; omitting it summarizes requirements
 * already persisted for `projectId` in AQA's database.
 */
export const RequirementAnalystInputSchema = z.object({
  projectId: z.string().min(1),
  repoPath: z.string().optional(),
  docPaths: z.array(z.string()).optional(),
  excludePaths: z.array(z.string()).optional(),
});

/**
 * Zod output contract returning the canonical sorted requirement codes and model-generated summary.
 */
export const RequirementAnalystOutputSchema = z.object({
  projectId: z.string(),
  requirementsCount: z.number().int().nonnegative(),
  requirementCodes: z.array(z.string()),
  summary: z.string(),
});

/**
 * Specialist agent (`requirement-analyst`) that ingests project specs/docs into structured
 * `Requirement` rows and produces a concise natural-language synthesis via the tiered Model Gateway.
 */
export class RequirementAnalystAgent extends BaseAgent<
  typeof RequirementAnalystInputSchema,
  typeof RequirementAnalystOutputSchema
> {
  public readonly role = 'requirement-analyst' as const;
  public readonly inputSchema = RequirementAnalystInputSchema;
  public readonly outputSchema = RequirementAnalystOutputSchema;
  private readonly intelligenceEngine = new ProjectIntelligenceEngine();

  /**
   * Optionally scans `repoPath` for requirements, loads all persisted project requirements
   * in deterministic code order, and requests a concise summary from `ctx.modelGateway`.
   * @param input Validated requirement-analysis parameters.
   * @param ctx Agent execution context supplying the token-budgeted `modelGateway`.
   * @param trace Structured trace callback emitting tool and model phases.
   * @returns Requirement count, sorted code list, and synthesized summary text.
   */
  protected async run(
    input: z.infer<typeof RequirementAnalystInputSchema>,
    ctx: AgentExecutionContext,
    trace: (
      phase: 'START' | 'STEP' | 'MODEL' | 'TOOL' | 'COMPLETE' | 'ERROR',
      message: string,
      data?: Record<string, unknown>
    ) => void
  ) {
    // Enforce source-analysis permission before reading repository docs or querying requirements.
    this.requirePermission('ANALYZE_SOURCE');

    // Only invoke static extraction when `repoPath` is provided; otherwise summarize existing DB state.
    if (input.repoPath) {
      trace('TOOL', `Scanning docs and source requirements in ${input.repoPath}`);
      await this.intelligenceEngine.analyzeProject({
        projectId: input.projectId,
        repoPath: input.repoPath,
        docPaths: input.docPaths,
        excludePaths: input.excludePaths,
      });
    }

    // Fetch minimal columns in ascending `code` order for deterministic prompt construction.
    const requirements = await prisma.requirement.findMany({
      where: { projectId: input.projectId },
      select: { code: true, title: true, priority: true },
      orderBy: { code: 'asc' },
    });

    trace('MODEL', `Synthesizing summary for ${requirements.length} extracted requirements`);
    // Route through `this.policy.defaultTier` (`REASONING`) with deterministic offline fallback
    // inside ModelGateway; cap inline preview to 20 items to stay comfortably within token budgets.
    const completion = await ctx.modelGateway.complete({
      tier: this.policy.defaultTier,
      taskHint: 'requirement-summary',
      messages: [
        {
          role: 'system',
          content: 'Summarize extracted project requirements concisely.',
        },
        {
          role: 'user',
          content: `Extracted ${requirements.length} requirements: ${requirements
            .slice(0, 20)
            .map((r) => `${r.code}:${r.title}`)
            .join(', ')}`,
        },
      ],
    });

    return {
      projectId: input.projectId,
      requirementsCount: requirements.length,
      requirementCodes: requirements.map((r) => r.code),
      summary: completion.content,
    };
  }
}

/**
 * Factory helper constructing a {@link RequirementAnalystAgent} instance.
 * @returns Initialized Requirement Analyst agent.
 */
export function createRequirementAnalystAgent(): RequirementAnalystAgent {
  return new RequirementAnalystAgent();
}

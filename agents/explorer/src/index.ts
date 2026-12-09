/**
 * @module @aqa/agent-explorer
 * Autonomous Exploration specialist agents covering three distinct exploratory roles:
 * - {@link UiExplorerAgent} (`ui-explorer`, `VISION` tier): state-fingerprinted UI surface navigation.
 * - {@link ScenarioExplorerAgent} (`scenario-explorer`, `ECONOMICAL` tier): deep multi-step user journeys.
 * - {@link AdversarialTesterAgent} (`adversarial-tester`, `REASONING` tier): RBAC, tenant, race, and chaos probes.
 *
 * Execution-vs-Authoring permission boundary (identical across all three explorer roles):
 * - Allowed: `EXECUTE_TESTS` only.
 * - Forbidden: `MUTATE_FROZEN_EXPECTATIONS`, `AUTHOR_NEW_DSL`, `APPROVE_RULES`,
 *   `MODIFY_TARGET_CODE`, `RUN_DESTRUCTIVE_DB` — explorers can uncover live state anomalies
 *   but can never rewrite test assertions or rubber-stamp observed bugs as expected rules.
 */
import { BaseAgent, type AgentExecutionContext } from '@aqa/agent-sdk';
import {
  AutonomousExplorationEngine,
  type ExplorationStrategy,
} from '@aqa/engine-exploration';
import {
  ExplorationPersonaSchema,
  type ExplorationPersona,
  type TargetProfile,
} from '@aqa/shared-types';
import { z } from 'zod';

/** Canonical workspace package identifier hosting all three autonomous explorer agent roles. */
export const PACKAGE_NAME = '@aqa/agent-explorer' as const;

/**
 * Shared Zod input contract controlling stateful exploration strategy, persona overrides,
 * step/time budgets, and optional screenshot capture directory.
 */
export const ExplorerInputSchema = z.object({
  projectId: z.string().min(1),
  testRunId: z.string().optional(),
  targetProfile: z.unknown().optional(),
  entryUrls: z.array(z.string()).optional(),
  personas: z.array(ExplorationPersonaSchema).optional(),
  strategy: z
    .enum(['BFS', 'DFS', 'COVERAGE_GUIDED', 'RISK_GUIDED', 'BEAM_SEARCH'])
    .default('COVERAGE_GUIDED'),
  maxSteps: z.number().int().positive().default(15),
  maxDurationMs: z.number().int().positive().default(60_000),
  screenshotDir: z.string().optional(),
});

/**
 * Shared Zod output contract summarizing explored state-graph reach, transitions,
 * detected anomalies, and wall-clock execution duration.
 */
export const ExplorerOutputSchema = z.object({
  projectId: z.string(),
  roleUsed: z.string(),
  strategy: z.string(),
  personasUsed: z.array(z.string()),
  stepsExecuted: z.number().int().nonnegative(),
  uniqueStatesDiscovered: z.number().int().nonnegative(),
  transitionsExplored: z.number().int().nonnegative(),
  anomaliesDetected: z.number().int().nonnegative(),
  durationMs: z.number().int().nonnegative(),
});

/**
 * Shared template base class factoring out permission checks, persona resolution, and
 * {@link AutonomousExplorationEngine} delegation across the three specialized explorer roles.
 */
abstract class BaseExplorerRoleAgent extends BaseAgent<
  typeof ExplorerInputSchema,
  typeof ExplorerOutputSchema
> {
  public readonly inputSchema = ExplorerInputSchema;
  public readonly outputSchema = ExplorerOutputSchema;
  protected readonly explorationEngine = new AutonomousExplorationEngine();
  /** Role-specific personas applied whenever the caller does not pass an explicit `personas` list. */
  protected abstract readonly defaultPersonas: readonly ExplorationPersona[];
  /** Role-specific search heuristic used as fallback when no strategy is supplied. */
  protected abstract readonly defaultStrategy: ExplorationStrategy;

  /**
   * Executes bounded stateful exploration against the target application under the subclass role.
   * @param input Validated exploration budget, entry URLs, strategy, and persona overrides.
   * @param _ctx Shared agent execution context.
   * @param trace Structured trace callback emitting exploration telemetry.
   * @returns Discovered state/transition counts and detected anomaly totals.
   */
  protected async run(
    input: z.infer<typeof ExplorerInputSchema>,
    _ctx: AgentExecutionContext,
    trace: (
      phase: 'START' | 'STEP' | 'MODEL' | 'TOOL' | 'COMPLETE' | 'ERROR',
      message: string,
      data?: Record<string, unknown>
    ) => void
  ) {
    // Execution-only redline: explorer roles hold EXECUTE_TESTS exclusively and are barred
    // from AUTHOR_NEW_DSL, APPROVE_RULES, and MUTATE_FROZEN_EXPECTATIONS.
    this.requirePermission('EXECUTE_TESTS');
    // Fall back to the role's curated personas when caller omits or passes an empty list.
    const personas =
      input.personas && input.personas.length > 0
        ? input.personas
        : [...this.defaultPersonas];
    // Preserve role defaultStrategy as a defensive fallback if `run` receives an unset strategy.
    const strategy = input.strategy ?? this.defaultStrategy;

    trace(
      'TOOL',
      `[${this.role}] Running stateful exploration (${strategy}) with personas: ${personas.join(', ')}`
    );

    const summary = await this.explorationEngine.explore({
      projectId: input.projectId,
      testRunId: input.testRunId,
      targetProfile: input.targetProfile as TargetProfile | undefined,
      entryUrls: input.entryUrls,
      personas,
      strategy,
      maxSteps: input.maxSteps,
      maxDurationMs: input.maxDurationMs,
      screenshotDir: input.screenshotDir,
    });

    return {
      projectId: summary.projectId,
      roleUsed: this.role,
      strategy: summary.strategy,
      personasUsed: summary.personasUsed,
      stepsExecuted: summary.stepsExecuted,
      uniqueStatesDiscovered: summary.uniqueStatesDiscovered,
      transitionsExplored: summary.transitionsExplored,
      anomaliesDetected: summary.anomaliesDetected,
      durationMs: summary.durationMs,
    };
  }
}

/**
 * UI Explorer Agent (`ui-explorer`, `VISION` default tier).
 * Uses `FIRST_TIME_USER` and `MOBILE_DEGRADED_USER` personas with `COVERAGE_GUIDED` search
 * to maximize breadth across rendered UI states and catch layout/accessibility/console faults.
 */
export class UiExplorerAgent extends BaseExplorerRoleAgent {
  public readonly role = 'ui-explorer' as const;
  protected readonly defaultPersonas: readonly ExplorationPersona[] = [
    'FIRST_TIME_USER',
    'MOBILE_DEGRADED_USER',
  ];
  protected readonly defaultStrategy: ExplorationStrategy = 'COVERAGE_GUIDED';
}

/**
 * Scenario Explorer Agent (`scenario-explorer`, `ECONOMICAL` default tier).
 * Uses `POWER_USER` and `IMPATIENT_USER` personas with `BEAM_SEARCH` to traverse high-value
 * multi-step business journeys, double-submits, and rapid navigation sequences.
 */
export class ScenarioExplorerAgent extends BaseExplorerRoleAgent {
  public readonly role = 'scenario-explorer' as const;
  protected readonly defaultPersonas: readonly ExplorationPersona[] = [
    'POWER_USER',
    'IMPATIENT_USER',
  ];
  protected readonly defaultStrategy: ExplorationStrategy = 'BEAM_SEARCH';
}

/**
 * Adversarial Tester Agent (`adversarial-tester`, `REASONING` default tier).
 * Combines `SECURITY_TESTER`, `TENANT_BOUNDARY_PROBE`, `CONCURRENT_OPERATOR`, and
 * `CHAOS_MONKEY` under `RISK_GUIDED` search to expose authorization bypasses and race conditions.
 */
export class AdversarialTesterAgent extends BaseExplorerRoleAgent {
  public readonly role = 'adversarial-tester' as const;
  protected readonly defaultPersonas: readonly ExplorationPersona[] = [
    'SECURITY_TESTER',
    'TENANT_BOUNDARY_PROBE',
    'CONCURRENT_OPERATOR',
    'CHAOS_MONKEY',
  ];
  protected readonly defaultStrategy: ExplorationStrategy = 'RISK_GUIDED';
}

/**
 * Factory helper constructing a {@link UiExplorerAgent}.
 * @returns Initialized UI Explorer agent.
 */
export function createUiExplorerAgent(): UiExplorerAgent {
  return new UiExplorerAgent();
}

/**
 * Factory helper constructing a {@link ScenarioExplorerAgent}.
 * @returns Initialized Scenario Explorer agent.
 */
export function createScenarioExplorerAgent(): ScenarioExplorerAgent {
  return new ScenarioExplorerAgent();
}

/**
 * Factory helper constructing an {@link AdversarialTesterAgent}.
 * @returns Initialized Adversarial Tester agent.
 */
export function createAdversarialTesterAgent(): AdversarialTesterAgent {
  return new AdversarialTesterAgent();
}

/**
 * `@aqa/agent-runtime` — Concrete composition root for the Autonomous QA Platform.
 * Wires the shared tiered {@link ModelGateway}, the 7 file-backed QA skill bundles,
 * and all 13 specialist agent implementations into a single boot-verified runtime
 * enforcing strict role-permission isolation and frozen-expectation invariants.
 * @packageDocumentation
 */
import {
  AGENT_ROLES,
  AgentRegistry,
  SkillRegistry,
  createAgentContext,
  resolveDefaultSkillsDir,
  type AgentBudget,
  type AgentExecutionContext,
  type AgentExecutionResult,
  type AgentRole,
  type SkillBundle,
} from '@aqa/agent-sdk';
import { createBusinessModelerAgent } from '@aqa/agent-business-modeler';
import { createCodeAnalystAgent } from '@aqa/agent-code-analyst';
import {
  createCoverageAuditorAgent,
  createEvolutionAgent,
} from '@aqa/agent-coverage-auditor';
import {
  createAdversarialTesterAgent,
  createScenarioExplorerAgent,
  createUiExplorerAgent,
} from '@aqa/agent-explorer';
import { createRequirementAnalystAgent } from '@aqa/agent-requirement-analyst';
import { createRiskAnalystAgent } from '@aqa/agent-risk-analyst';
import {
  createQaSupervisorAgent,
  type SupervisorPlan,
} from '@aqa/agent-supervisor';
import { createTestDesignerAgent } from '@aqa/agent-test-designer';
import {
  createBugInvestigatorAgent,
  createTestVerifierAgent,
} from '@aqa/agent-verifier';
import { createModelGateway, type ModelGateway } from '@aqa/model-gateway';

/** Canonical workspace package identifier exposed for runtime diagnostics. */
export const PACKAGE_NAME = '@aqa/agent-runtime' as const;

/**
 * Configuration options for booting an {@link AgentRuntime} composition root.
 */
export interface AgentRuntimeOptions {
  /** Optional override directory containing skill subdirectories; defaults to {@link resolveDefaultSkillsDir}. */
  skillsDir?: string;
  /** Optional shared {@link ModelGateway}; defaults to a fresh env-backed gateway with local fallback. */
  modelGateway?: ModelGateway;
  /** Optional baseline step/duration/token budget applied to contexts created by this runtime. */
  defaultBudget?: AgentBudget;
}

/**
 * Deterministic Agent Runtime loading all 13 logical Agent Roles and 7 reusable
 * testing skill bundles with strict role-permission isolation.
 * Shares a single {@link ModelGateway} and pre-loaded {@link SkillRegistry} across
 * invocations so multi-agent runs maintain unified token accounting and avoid
 * redundant filesystem parsing of skill manifests.
 */
export class AgentRuntime {
  /** Boot-verified registry holding concrete implementations for all 13 {@link AGENT_ROLES}. */
  public readonly registry: AgentRegistry;
  /** Pre-loaded skill bundle catalog shared with every specialist agent context. */
  public readonly skills: SkillRegistry;
  /** Shared tiered LLM gateway enforcing budget ceilings and offline local fallback. */
  public readonly modelGateway: ModelGateway;
  private readonly defaultBudget?: AgentBudget;

  /**
   * Boots the runtime by initializing the gateway, loading skill bundles from disk,
   * mounting all 13 specialist agents, and asserting role-registration completeness.
   * @param options Optional skill directory, custom model gateway, and default budget caps.
   * @throws {Error} If any skill manifest fails Zod validation or any of the 13 roles is missing.
   */
  constructor(options: AgentRuntimeOptions = {}) {
    this.modelGateway = options.modelGateway ?? createModelGateway();
    this.defaultBudget = options.defaultBudget;
    // Load the file-backed skill catalog once at boot rather than re-reading disk per agent call.
    this.skills = new SkillRegistry();
    this.skills.loadFromDirectory(options.skillsDir ?? resolveDefaultSkillsDir());

    // Mount all 13 logical roles spanning orchestration, modeling, design, exploration, and verification.
    this.registry = new AgentRegistry()
      .register(createQaSupervisorAgent())
      .register(createRequirementAnalystAgent())
      .register(createCodeAnalystAgent())
      .register(createBusinessModelerAgent())
      .register(createRiskAnalystAgent())
      .register(createTestDesignerAgent())
      .register(createUiExplorerAgent())
      .register(createScenarioExplorerAgent())
      .register(createAdversarialTesterAgent())
      .register(createTestVerifierAgent())
      .register(createBugInvestigatorAgent())
      .register(createCoverageAuditorAgent())
      .register(createEvolutionAgent());

    // Fail fast at construction time if any canonical role in AGENT_ROLES was omitted.
    this.registry.assertAllRolesRegistered();
  }

  /**
   * Lists all mounted logical agent roles in registration order.
   * @returns Array of the 13 registered {@link AgentRole} identifiers.
   */
  public listRoles(): AgentRole[] {
    return this.registry.listRoles();
  }

  /**
   * Lists all loaded QA skill bundles available to specialist agents.
   * @returns Array of hydrated {@link SkillBundle} objects.
   */
  public listSkills(): SkillBundle[] {
    return this.skills.list();
  }

  /**
   * Builds an isolated {@link AgentExecutionContext} inheriting this runtime's shared
   * gateway, skill registry, and default budget while permitting per-run overrides
   * (such as stricter budgets, custom `onTrace` sinks, or cooperative `AbortSignal`s).
   * @param projectId Target project identifier scoping the execution.
   * @param overrides Optional context fields replacing runtime defaults for this run.
   * @returns Ready-to-use {@link AgentExecutionContext}.
   */
  public createContext(
    projectId: string,
    overrides: Partial<AgentExecutionContext> = {}
  ): AgentExecutionContext {
    // Inherit shared runtime singletons unless caller explicitly isolates gateway/skills/budget.
    return createAgentContext({
      projectId,
      modelGateway: overrides.modelGateway ?? this.modelGateway,
      skillRegistry: overrides.skillRegistry ?? this.skills,
      budget: overrides.budget ?? this.defaultBudget,
      runId: overrides.runId,
      metadata: overrides.metadata,
      onTrace: overrides.onTrace,
      signal: overrides.signal,
    });
  }

  /**
   * Creates a scoped execution context and invokes the specified specialist role.
   * Preserves {@link BaseAgent.execute}'s fail-safe {@link AgentExecutionResult} contract
   * so callers receive status, token usage, and trace timelines on both success and failure.
   * @typeParam TInput Input payload type validated by the target agent's schema.
   * @typeParam TOutput Expected output payload type on success.
   * @param role Logical role to execute.
   * @param input Raw input payload for the agent.
   * @param projectId Target project identifier.
   * @param overrides Optional per-invocation context overrides.
   * @returns Standardized {@link AgentExecutionResult} envelope.
   */
  public async invoke<TInput = unknown, TOutput = unknown>(
    role: AgentRole,
    input: TInput,
    projectId: string,
    overrides: Partial<AgentExecutionContext> = {}
  ): Promise<AgentExecutionResult<TOutput>> {
    const ctx = this.createContext(projectId, overrides);
    return this.registry.invoke<TInput, TOutput>(role, input, ctx);
  }

  /**
   * Convenience entrypoint delegating a natural-language QA prompt to `qa-supervisor`
   * to produce an actionable {@link SupervisorPlan} and assigned specialist roster.
   * Converts a `FAILED` result envelope into a thrown {@link Error} for CLI/API callers
   * that expect a validated plan before dispatching downstream pipeline stages.
   * @param projectId Target project identifier.
   * @param prompt Natural-language QA instruction or release-verification request.
   * @returns Validated supervisor workflow plan and list of assigned agent role IDs.
   * @throws {Error} When `qa-supervisor` fails validation, exceeds budget, or aborts.
   */
  public async planFromPrompt(
    projectId: string,
    prompt: string
  ): Promise<{ plan: SupervisorPlan; assignedRoles: string[] }> {
    const res = await this.invoke<
      { projectId: string; prompt: string },
      { plan: SupervisorPlan; assignedRoles: string[] }
    >('qa-supervisor', { projectId, prompt }, projectId);

    // Unwrap the fail-safe envelope here so orchestrator callers cannot proceed without a valid plan.
    if (res.status !== 'SUCCEEDED' || !res.output) {
      throw new Error(res.error ?? 'QA Supervisor failed to plan prompt');
    }
    return {
      plan: res.output.plan,
      assignedRoles: res.output.assignedRoles,
    };
  }
}

/**
 * Factory helper constructing a boot-verified {@link AgentRuntime} instance.
 * @param options Optional skills directory, model gateway, and default budget settings.
 * @returns Newly initialized {@link AgentRuntime}.
 */
export function createAgentRuntime(options?: AgentRuntimeOptions): AgentRuntime {
  return new AgentRuntime(options);
}

/** Re-exported canonical list of all 13 logical agent roles for downstream consumers. */
export { AGENT_ROLES };

/**
 * Base agent lifecycle harness, execution context factory, and structured
 * tracing contracts for all 13 specialist QA agents.
 * Standardizes abort handling, Zod input/output validation, role-permission
 * assertions, duration/token budget enforcement, and fail-safe result envelopes
 * so orchestrators always receive auditable telemetry even when a step fails.
 */
import {
  createModelGateway,
  type ModelGateway,
  type TokenUsageSummary,
} from '@aqa/model-gateway';
import type { z } from 'zod';
import {
  assertRolePermission,
  getRolePolicy,
  type AgentPermission,
  type AgentRole,
  type RolePolicy,
} from './roles';
import { SkillRegistry, type SkillBundle } from './skills';

/**
 * Operational guardrails bounding a single agent execution window.
 */
export interface AgentBudget {
  /** Advisory maximum reasoning/tool loop iterations permitted for the agent. */
  maxSteps?: number;
  /** Maximum wall-clock runtime in milliseconds enforced after execution completes. */
  maxDurationMs?: number;
  /** Maximum total LLM tokens propagated to an auto-created {@link ModelGateway}. */
  maxTokens?: number;
}

/**
 * Structured audit event emitted throughout an agent's lifecycle.
 */
export interface AgentTraceEvent {
  /** ISO-8601 UTC timestamp recorded at emission time. */
  timestamp: string;
  /** Logical role of the agent emitting this event. */
  role: AgentRole;
  /** Lifecycle phase categorizing the event for timeline reconstruction. */
  phase: 'START' | 'STEP' | 'MODEL' | 'TOOL' | 'COMPLETE' | 'ERROR';
  /** Concise human-readable description of the milestone or error. */
  message: string;
  /** Optional structured diagnostic payload attached to the trace event. */
  data?: Record<string, unknown>;
}

/**
 * Per-invocation dependency container passed into {@link BaseAgent.execute}.
 * Bundles project scoping, shared gateway/skill services, budget guardrails,
 * optional streaming trace callbacks, and cooperative cancellation signals.
 */
export interface AgentExecutionContext {
  /** Target project identifier scoping all discovered artifacts and verdicts. */
  projectId: string;
  /** Optional QA run identifier correlating multi-agent pipeline stages. */
  runId?: string;
  /** Tiered LLM gateway used for all model calls and token accounting. */
  modelGateway: ModelGateway;
  /** Loaded QA skill catalog queried by specialist agents for domain playbooks. */
  skillRegistry: SkillRegistry;
  /** Active step, wall-clock duration, and token budget limits. */
  budget: AgentBudget;
  /** Isolated per-invocation metadata bag (shallow-cloned at context creation). */
  metadata: Record<string, unknown>;
  /** Optional real-time sink notified whenever a trace event is appended. */
  onTrace?: (event: AgentTraceEvent) => void;
  /** Optional abort signal checked before execution begins. */
  signal?: AbortSignal;
}

/**
 * Fail-safe execution envelope returned by {@link BaseAgent.execute}.
 * Captures both successful outputs and structured failure diagnostics alongside
 * timing, cumulative token usage, and full execution traces.
 */
export interface AgentExecutionResult<TOutput> {
  /** Logical role that produced this result. */
  role: AgentRole;
  /** Terminal outcome; errors are captured into `'FAILED'` rather than thrown. */
  status: 'SUCCEEDED' | 'FAILED';
  /** Zod-validated agent output present when `status === 'SUCCEEDED'`. */
  output?: TOutput;
  /** Error summary present when `status === 'FAILED'`. */
  error?: string;
  /** ISO-8601 timestamp captured when `execute()` entered. */
  startedAt: string;
  /** ISO-8601 timestamp captured when `execute()` returned. */
  finishedAt: string;
  /** Elapsed wall-clock time in milliseconds (clamped to >= 1ms). */
  durationMs: number;
  /** Snapshot of gateway token usage at completion or failure time. */
  tokenUsage: TokenUsageSummary;
  /** Ordered audit log of every trace event emitted during the run. */
  traces: AgentTraceEvent[];
}

/**
 * Input options for {@link createAgentContext}, allowing callers to inject shared
 * runtimes or rely on safe per-invocation defaults.
 */
export interface CreateAgentContextOptions {
  /** Target project identifier. */
  projectId: string;
  /** Optional run correlation identifier. */
  runId?: string;
  /** Optional pre-configured gateway; if omitted, a fresh budgeted gateway is created. */
  modelGateway?: ModelGateway;
  /** Optional pre-loaded skill registry; if omitted, an empty registry is instantiated. */
  skillRegistry?: SkillRegistry;
  /** Optional overrides for step, duration, and token limits. */
  budget?: AgentBudget;
  /** Optional caller metadata copied into the new context. */
  metadata?: Record<string, unknown>;
  /** Optional streaming trace observer. */
  onTrace?: (event: AgentTraceEvent) => void;
  /** Optional cancellation signal. */
  signal?: AbortSignal;
}

/**
 * Constructs a fully populated {@link AgentExecutionContext} with conservative
 * default guardrails (`maxSteps: 100`, `maxDurationMs: 300_000`, `maxTokens: 120_000`).
 * Automatically binds `budget.maxTokens` into a fresh {@link ModelGateway} when none
 * is injected, and shallow-clones `metadata` to prevent cross-invocation mutation leaks.
 * @param options Context configuration and optional dependency overrides.
 * @returns Ready-to-use {@link AgentExecutionContext}.
 */
export function createAgentContext(
  options: CreateAgentContextOptions
): AgentExecutionContext {
  const budget: AgentBudget = {
    maxSteps: options.budget?.maxSteps ?? 100,
    maxDurationMs: options.budget?.maxDurationMs ?? 300_000,
    maxTokens: options.budget?.maxTokens ?? 120_000,
  };
  // Propagate maxTokens into a default gateway so ad-hoc agent runs remain cost-bounded.
  const modelGateway =
    options.modelGateway ??
    createModelGateway({
      budget: budget.maxTokens ? { maxTotalTokens: budget.maxTokens } : undefined,
    });
  const skillRegistry = options.skillRegistry ?? new SkillRegistry();

  return {
    projectId: options.projectId,
    runId: options.runId,
    modelGateway,
    skillRegistry,
    budget,
    // Shallow-copy metadata so mutations inside one agent run cannot bleed into sibling runs.
    metadata: { ...(options.metadata ?? {}) },
    onTrace: options.onTrace,
    signal: options.signal,
  };
}

/**
 * Template-method base class implemented by all 13 specialist QA agents.
 * Enforces runtime Zod validation on both inputs and outputs, binds each subclass
 * to its immutable {@link RolePolicy}, resolves applicable skill bundles, and wraps
 * execution in a non-throwing {@link AgentExecutionResult} envelope.
 * @typeParam TInputSchema Zod schema validating raw caller inputs before {@link run}.
 * @typeParam TOutputSchema Zod schema validating subclass outputs before returning.
 */
export abstract class BaseAgent<
  TInputSchema extends z.ZodTypeAny = z.ZodTypeAny,
  TOutputSchema extends z.ZodTypeAny = z.ZodTypeAny,
> {
  /** Logical role identity determining permissions, default model tier, and isolation rules. */
  public abstract readonly role: AgentRole;
  /** Zod schema enforced against caller inputs prior to invoking {@link run}. */
  public abstract readonly inputSchema: TInputSchema;
  /** Zod schema enforced against {@link run} output to guarantee contract compliance. */
  public abstract readonly outputSchema: TOutputSchema;

  /**
   * Returns the immutable {@link RolePolicy} associated with this agent's {@link role}.
   * @returns Canonical role policy from {@link ROLE_POLICIES}.
   */
  public get policy(): RolePolicy {
    return getRolePolicy(this.role);
  }

  /**
   * Verifies that this agent's role is permitted to perform a privileged operation.
   * Subclasses call this before executing side-effecting or governance actions so
   * frozen-expectation and read/write boundaries are enforced at runtime.
   * @param permission Required capability from {@link AGENT_PERMISSIONS}.
   * @param detail Optional description of the guarded action for error messages.
   * @throws {AgentPermissionError} When the role's policy forbids or omits `permission`.
   */
  protected requirePermission(permission: AgentPermission, detail?: string): void {
    assertRolePermission(this.role, permission, detail);
  }

  /**
   * Resolves the skill bundles relevant to this agent for prompt enrichment.
   * Prefers dynamic manifest bindings (`skillRegistry.findForRole`) so newly added
   * skill packs can attach to roles declaratively; falls back to `policy.defaultSkills`
   * when no loaded manifest explicitly targets this role.
   * @param ctx Active execution context providing the loaded {@link SkillRegistry}.
   * @returns Ordered array of applicable {@link SkillBundle} objects.
   */
  protected getApplicableSkills(ctx: AgentExecutionContext): SkillBundle[] {
    // Prefer manifest-declared role bindings first so custom skills attach without editing roles.ts.
    const fromRole = ctx.skillRegistry.findForRole(this.role);
    if (fromRole.length > 0) return fromRole;
    return this.policy.defaultSkills
      .map((id) => ctx.skillRegistry.get(id))
      .filter((s): s is SkillBundle => Boolean(s));
  }

  /**
   * Appends a timestamped {@link AgentTraceEvent} to the local trace buffer and
   * forwards it to `ctx.onTrace` if a streaming observer is attached.
   * @param ctx Active execution context.
   * @param traces Mutable trace list collected for the final result envelope.
   * @param phase Lifecycle stage tag.
   * @param message Human-readable status or diagnostic summary.
   * @param data Optional structured metadata payload.
   */
  protected emitTrace(
    ctx: AgentExecutionContext,
    traces: AgentTraceEvent[],
    phase: AgentTraceEvent['phase'],
    message: string,
    data?: Record<string, unknown>
  ): void {
    const event: AgentTraceEvent = {
      timestamp: new Date().toISOString(),
      role: this.role,
      phase,
      message,
      data,
    };
    traces.push(event);
    ctx.onTrace?.(event);
  }

  /**
   * Specialist execution hook implemented by each concrete agent subclass.
   * Receives Zod-validated input and a bound `trace` helper, and returns an output
   * object validated against {@link outputSchema} by {@link execute}.
   * @param input Validated agent input payload.
   * @param ctx Active execution context with gateway, skills, and budget.
   * @param trace Bound trace emitter scoped to the current invocation.
   * @returns Specialist result payload matching {@link outputSchema}.
   */
  protected abstract run(
    input: z.infer<TInputSchema>,
    ctx: AgentExecutionContext,
    trace: (
      phase: AgentTraceEvent['phase'],
      message: string,
      data?: Record<string, unknown>
    ) => void
  ): Promise<z.infer<TOutputSchema>>;

  /**
   * Runs the full standardized agent lifecycle: abort check -> input Zod parse ->
   * {@link run} -> output Zod parse -> duration budget check -> result assembly.
   * Captures all thrown errors (including permission denials, validation errors, and
   * token budget exhaustion) into a `FAILED` {@link AgentExecutionResult} so upstream
   * orchestrators always retain traces and token telemetry for diagnosis.
   * @param rawInput Unvalidated caller input matching `TInputSchema`.
   * @param ctx Execution context for this invocation.
   * @returns Structured {@link AgentExecutionResult} (`SUCCEEDED` or `FAILED`).
   */
  public async execute(
    rawInput: z.input<TInputSchema>,
    ctx: AgentExecutionContext
  ): Promise<AgentExecutionResult<z.infer<TOutputSchema>>> {
    const startedMs = Date.now();
    const startedAt = new Date(startedMs).toISOString();
    const traces: AgentTraceEvent[] = [];

    const trace = (
      phase: AgentTraceEvent['phase'],
      message: string,
      data?: Record<string, unknown>
    ) => this.emitTrace(ctx, traces, phase, message, data);

    try {
      // Honor cooperative cancellation before doing any validation or model work.
      if (ctx.signal?.aborted) {
        throw new Error(`Agent '${this.role}' aborted before start`);
      }

      const validatedInput = this.inputSchema.parse(rawInput);
      trace('START', `Starting ${this.policy.displayName} (${this.role})`);

      const rawOutput = await this.run(validatedInput, ctx, trace);
      // Enforce output schema strictly so malformed model responses never leak downstream.
      const validatedOutput = this.outputSchema.parse(rawOutput);

      const durationMs = Math.max(1, Date.now() - startedMs);
      if (ctx.budget.maxDurationMs && durationMs > ctx.budget.maxDurationMs) {
        throw new Error(
          `Agent '${this.role}' exceeded duration budget (${durationMs}ms > ${ctx.budget.maxDurationMs}ms)`
        );
      }

      trace('COMPLETE', `Completed ${this.policy.displayName} in ${durationMs}ms`);

      return {
        role: this.role,
        status: 'SUCCEEDED',
        output: validatedOutput,
        startedAt,
        finishedAt: new Date().toISOString(),
        durationMs,
        tokenUsage: ctx.modelGateway.getUsageSummary(),
        traces,
      };
    } catch (error) {
      // Convert any failure into an auditable FAILED envelope instead of crashing the orchestrator.
      const message = error instanceof Error ? error.message : String(error);
      trace('ERROR', message);
      return {
        role: this.role,
        status: 'FAILED',
        error: message,
        startedAt,
        finishedAt: new Date().toISOString(),
        durationMs: Math.max(1, Date.now() - startedMs),
        tokenUsage: ctx.modelGateway.getUsageSummary(),
        traces,
      };
    }
  }
}

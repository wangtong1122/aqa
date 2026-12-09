/**
 * @module @aqa/runner-sdk/types
 *
 * Core runtime interfaces and factories shared across all 11 specialized test runners,
 * the execution orchestrator, and the 8-layer Test Oracle engine:
 * - {@link RunnerAdapter} & {@link RunnerRegistry} plugin dispatch contract
 * - {@link ExecutionContext} & {@link createExecutionContext} variable/actor/budget state
 * - {@link EvidenceCollector} & {@link InMemoryEvidenceCollector} forensic artifact sinks
 * - {@link StepExecutionResult}, {@link PlanExecutionResult}, and {@link OracleEvaluationResult}
 */
import { randomUUID } from 'node:crypto';
import type { CompiledExecutionPlan, CompiledStep } from '@aqa/dsl-compiler';
import type { OracleLayer, OraclePriority, TestVerdict } from '@aqa/shared-types';
import type { TestAssertionSpec } from '@aqa/test-dsl';
import { assertFrozenExpectationsIntact } from './errors';
import { resolveVariablePath } from './template';

/** Canonical category identifier for each specialized execution runner plugin. */
export type RunnerKind =
  | 'browser'
  | 'api'
  | 'database'
  | 'property'
  | 'state'
  | 'fuzz'
  | 'concurrency'
  | 'chaos'
  | 'security'
  | 'mutation'
  | 'ai-eval'
  | 'composite';

/** Serializable HTTP cookie carried across browser contexts and API actor sessions. */
export interface CookieRecord {
  name: string;
  value: string;
  domain?: string;
  path?: string;
  httpOnly?: boolean;
  secure?: boolean;
  expires?: number;
}

/**
 * Authenticated runtime session for a single test persona (`actor.login`), holding
 * Bearer tokens, HttpOnly cookies, default headers, and browser `localStorage` state.
 */
export interface ActorSession {
  actorId: string;
  role: string;
  tenantId?: string;
  authStrategy?: string;
  token?: string;
  cookies?: CookieRecord[];
  headers: Record<string, string>;
  storageState?: Record<string, unknown>;
  authenticatedAt?: string;
  expiresAt?: string;
  metadata?: Record<string, unknown>;
}

/** Structured HTTP request/response trace attached to step results and defect evidence chains. */
export interface ApiTraceRecord {
  method: string;
  url: string;
  requestHeaders?: Record<string, string>;
  requestBody?: unknown;
  statusCode?: number;
  responseHeaders?: Record<string, string>;
  responseBody?: unknown;
  durationMs: number;
  traceId?: string;
  timestamp: string;
}

/** Structured database query result or before/after state diff captured by `DatabaseRunner`. */
export interface DbDiffRecord {
  databaseId?: string;
  dialect?: string;
  query?: string;
  tablesAffected?: string[];
  beforeSnapshot?: unknown;
  afterSnapshot?: unknown;
  insertedRows?: number;
  updatedRows?: number;
  deletedRows?: number;
  diffSummary?: string;
  timestamp: string;
}

/** Standardized evidence artifact classification stored in `EvidenceStore` and Prisma `Evidence`. */
export type EvidenceKind =
  | 'SCREENSHOT'
  | 'VIDEO'
  | 'DOM_SNAPSHOT'
  | 'API_TRACE'
  | 'DB_DIFF'
  | 'SERVER_LOG'
  | 'CONSOLE_LOG'
  | 'NETWORK_HAR'
  | 'AI_EVAL_REPORT'
  | 'CUSTOM';

/** Single immutable forensic evidence item captured during test execution or exploration. */
export interface EvidenceItem {
  id: string;
  stepId?: string;
  kind: EvidenceKind;
  uri?: string;
  mimeType?: string;
  sha256?: string;
  sizeBytes?: number;
  summary?: string;
  content?: unknown;
  capturedAt: string;
  metadata?: Record<string, unknown>;
}

/**
 * Pluggable evidence sink injected into {@link ExecutionContext} so runners stay decoupled
 * from whether artifacts are kept in memory or written to disk/PostgreSQL via `@aqa/evidence-sdk`.
 */
export interface EvidenceCollector {
  record(item: Omit<EvidenceItem, 'id' | 'capturedAt'>): Promise<EvidenceItem>;
  recordScreenshot(
    stepId: string,
    uri: string,
    metadata?: Record<string, unknown>
  ): Promise<EvidenceItem>;
  recordApiTrace(stepId: string, trace: ApiTraceRecord): Promise<EvidenceItem>;
  recordDbDiff(stepId: string, diff: DbDiffRecord): Promise<EvidenceItem>;
  recordLog(
    stepId: string,
    content: string,
    metadata?: Record<string, unknown>
  ): Promise<EvidenceItem>;
  list(): EvidenceItem[];
  getByStep(stepId: string): EvidenceItem[];
  flush?(): Promise<void>;
}

/** Lightweight in-memory {@link EvidenceCollector} used in unit tests and ephemeral plan runs. */
export class InMemoryEvidenceCollector implements EvidenceCollector {
  private readonly items: EvidenceItem[] = [];

  /** Appends a timestamped evidence item with a random `ev_*` identifier. */
  async record(
    item: Omit<EvidenceItem, 'id' | 'capturedAt'>
  ): Promise<EvidenceItem> {
    const entry: EvidenceItem = {
      ...item,
      id: `ev_${randomUUID().slice(0, 12)}`,
      capturedAt: new Date().toISOString(),
    };
    this.items.push(entry);
    return entry;
  }

  /** Records a PNG screenshot URI captured during a browser step or exploratory transition. */
  recordScreenshot(
    stepId: string,
    uri: string,
    metadata?: Record<string, unknown>
  ): Promise<EvidenceItem> {
    return this.record({
      stepId,
      kind: 'SCREENSHOT',
      uri,
      mimeType: 'image/png',
      metadata,
    });
  }

  /** Records an HTTP request/response trace payload with latency summary. */
  recordApiTrace(stepId: string, trace: ApiTraceRecord): Promise<EvidenceItem> {
    return this.record({
      stepId,
      kind: 'API_TRACE',
      mimeType: 'application/json',
      summary: `${trace.method} ${trace.url} -> ${trace.statusCode ?? 'ERR'} (${trace.durationMs}ms)`,
      content: trace,
    });
  }

  /** Records a database query or before/after state diff captured by `DatabaseRunner`. */
  recordDbDiff(stepId: string, diff: DbDiffRecord): Promise<EvidenceItem> {
    return this.record({
      stepId,
      kind: 'DB_DIFF',
      mimeType: 'application/json',
      summary: diff.diffSummary ?? diff.query,
      content: diff,
    });
  }

  /** Records a plain-text server or runner diagnostic log snippet. */
  recordLog(
    stepId: string,
    content: string,
    metadata?: Record<string, unknown>
  ): Promise<EvidenceItem> {
    return this.record({
      stepId,
      kind: 'SERVER_LOG',
      mimeType: 'text/plain',
      content,
      metadata,
    });
  }

  /** Returns a defensive copy of all collected evidence items in capture order. */
  list(): EvidenceItem[] {
    return [...this.items];
  }

  /** Filters collected evidence items belonging to a specific compiled step ID. */
  getByStep(stepId: string): EvidenceItem[] {
    return this.items.filter((i) => i.stepId === stepId);
  }
}

/** Structured error payload recorded on failed or blocked steps. */
export interface StepErrorDetail {
  message: string;
  code?: string;
  stack?: string;
  details?: unknown;
}

/** Outcome of executing a single compiled step (including nested branch/loop step results). */
export interface StepExecutionResult {
  stepId: string;
  action: string;
  runner: string;
  verdict: TestVerdict;
  startedAt: string;
  finishedAt: string;
  durationMs: number;
  output?: unknown;
  extractedVariables?: Record<string, unknown>;
  error?: StepErrorDetail;
  evidenceIds?: string[];
  requestTrace?: ApiTraceRecord;
  dbDiff?: DbDiffRecord;
  consoleErrors?: string[];
  retriesUsed?: number;
  nestedResults?: StepExecutionResult[];
}

/** Complete execution transcript for a {@link CompiledExecutionPlan}, including cleanup & oracle verdict. */
export interface PlanExecutionResult {
  planId: string;
  verdict: TestVerdict;
  startedAt: string;
  finishedAt: string;
  durationMs: number;
  stepResults: StepExecutionResult[];
  cleanupResults: StepExecutionResult[];
  oracleResult?: OracleEvaluationResult;
  evidence: EvidenceItem[];
  variables: Record<string, unknown>;
}

/** Per-assertion evaluation detail emitted by the 8-layer `TestOracleEngine`. */
export interface AssertionEvaluationDetail {
  assertionId: string;
  name?: string;
  type: string;
  layer: OracleLayer;
  priority: OraclePriority;
  passed: boolean;
  verdict: TestVerdict;
  actual?: unknown;
  expected?: unknown;
  message: string;
  ruleId?: string;
  requirementId?: string;
  evidenceIds?: string[];
}

/** Input payload delivered to the 8-layer `TestOracleEngine` after step execution completes. */
export interface OracleEvaluationInput {
  plan: CompiledExecutionPlan;
  assertions: readonly TestAssertionSpec[];
  stepResults: readonly StepExecutionResult[];
  variables: Record<string, unknown>;
  evidence: readonly EvidenceItem[];
  context?: {
    runId?: string;
    executionId?: string;
    environment?: string;
    rules?: readonly string[];
    requirements?: readonly string[];
  };
}

/** Aggregated verdict and assertion ledger returned by the 8-layer `TestOracleEngine`. */
export interface OracleEvaluationResult {
  verdict: TestVerdict;
  passedCount: number;
  failedCount: number;
  inconclusiveCount: number;
  assertionResults: AssertionEvaluationDetail[];
  frozenHashVerified: boolean;
  evaluatedAt: string;
}

/** Structured logger interface injected into runners for live SSE / CLI observability. */
export interface RunnerLogger {
  debug(message: string, meta?: Record<string, unknown>): void;
  info(message: string, meta?: Record<string, unknown>): void;
  warn(message: string, meta?: Record<string, unknown>): void;
  error(message: string, meta?: Record<string, unknown>): void;
}

/** Concrete environment endpoints, headers, and read-only guard active during execution. */
export interface ResolvedEnvironment {
  name: string;
  baseUrl?: string;
  apiBaseUrl?: string;
  readOnly: boolean;
  headers: Record<string, string>;
  variables: Record<string, unknown>;
}

/** Runtime resource guard enforcing `maxDurationMs`, `maxSteps`, and `maxRequests` budgets. */
export interface BudgetTracker {
  readonly startedAtMs: number;
  stepsExecuted: number;
  requestsMade: number;
  elapsedMs(): number;
  isWithinBudget(): { ok: boolean; reason?: string };
}

/**
 * Shared mutable execution state passed to every {@link RunnerAdapter.executeStep} call,
 * managing variables, authenticated actor sessions, evidence collection, and integrity checks.
 */
export interface ExecutionContext {
  /** Owning `TestRun.id` grouping all executions in this run. */
  readonly runId: string;
  /** Unique identifier for this individual `TestExecution`. */
  readonly executionId: string;
  /** Owning `Project.id`. */
  readonly projectId: string;
  /** Database `TestCase.id` (or `plan.dslId` for ad-hoc plans). */
  readonly testCaseId: string;
  /** Immutable compiled plan being executed. */
  readonly plan: CompiledExecutionPlan;
  /** Merged environment URLs, headers, variables, and read-only safety switch. */
  readonly environment: ResolvedEnvironment;
  /** Live execution variable store populated by plan defaults, `saveAs`, and `extract`. */
  readonly variables: Map<string, unknown>;
  /** Authenticated actor sessions keyed by `actorId`. */
  readonly actors: Map<string, ActorSession>;
  /** Default actor ID used when a step does not specify an explicit `step.actor`. */
  activeActorId?: string;
  /** Forensic evidence sink capturing screenshots, API traces, DB diffs, and logs. */
  readonly evidence: EvidenceCollector;
  /** Optional cancellation signal propagated from workflow timeouts or user aborts. */
  readonly abortSignal?: AbortSignal;
  /** Live duration/step/request budget tracker checked before every step dispatch. */
  readonly budget: BudgetTracker;
  /** Structured logger emitting step lifecycle events. */
  readonly logger: RunnerLogger;
  /** Extensible per-execution context metadata (e.g. `targetProfile`, `testRunMode`). */
  readonly metadata: Record<string, unknown>;

  /** Resolves a dotted/indexed variable path (e.g. `res.body.items[0].id`). */
  getVar(pathExpr: string): unknown;
  /** Stores or overwrites a top-level execution variable. */
  setVar(key: string, value: unknown): void;
  /** Materializes all current runtime variables into a plain JSON-serializable object. */
  getVariablesObject(): Record<string, unknown>;
  /** Looks up an authenticated actor session by ID (defaulting to {@link activeActorId}). */
  getActor(actorId?: string): ActorSession | undefined;
  /** Registers or refreshes an authenticated actor session and mirrors it into `${actor.*}`. */
  setActor(session: ActorSession): void;
  /** Verifies SHA-256 frozen expectations before oracle evaluation; throws on tampering. */
  assertExpectationsIntact(assertions?: readonly TestAssertionSpec[]): void;
}

/**
 * Plugin interface implemented by every specialized runner (`BrowserRunner`, `ApiRunner`,
 * `DatabaseRunner`, `PropertyRunner`, `SecurityRunner`, `ChaosRunner`, etc.).
 */
export interface RunnerAdapter {
  readonly name: string;
  readonly kind: RunnerKind;
  readonly supportedActions: readonly string[];
  canHandle(action: string): boolean;
  initialize?(context: ExecutionContext): Promise<void>;
  executeStep(
    step: CompiledStep,
    context: ExecutionContext
  ): Promise<StepExecutionResult>;
  executePlan?(
    plan: CompiledExecutionPlan,
    context: ExecutionContext
  ): Promise<PlanExecutionResult>;
  cleanup?(context: ExecutionContext): Promise<void>;
  healthCheck?(): Promise<{ ok: boolean; details?: Record<string, unknown> }>;
}

/** Silent fallback logger used when callers do not supply a custom structured sink. */
const NOOP_LOGGER: RunnerLogger = {
  debug: () => undefined,
  info: () => undefined,
  warn: () => undefined,
  error: () => undefined,
};

/** Initialization parameters for {@link createExecutionContext}. */
export interface CreateExecutionContextOptions {
  runId: string;
  executionId?: string;
  projectId: string;
  testCaseId?: string;
  plan: CompiledExecutionPlan;
  environment?: Partial<ResolvedEnvironment>;
  initialVariables?: Record<string, unknown>;
  actors?: ActorSession[];
  evidence?: EvidenceCollector;
  abortSignal?: AbortSignal;
  logger?: RunnerLogger;
  metadata?: Record<string, unknown>;
}

/**
 * Factory creating an initialized {@link ExecutionContext} with merged environment
 * variables, fixture bindings (`fixture.<id>` / `fixtures.<id>`), actor session mirrors,
 * runtime budget enforcement, and frozen-expectation integrity checking.
 */
export function createExecutionContext(
  options: CreateExecutionContextOptions
): ExecutionContext {
  // Layer plan-level environment settings beneath explicit runtime overrides
  // so CLI flags (`--env`, custom baseUrl) override static DSL defaults cleanly.
  const planEnv =
    typeof options.plan.environment === 'object'
      ? options.plan.environment
      : options.plan.environment
        ? { name: options.plan.environment }
        : undefined;

  const environment: ResolvedEnvironment = {
    name: options.environment?.name ?? planEnv?.name ?? 'default',
    baseUrl: options.environment?.baseUrl ?? planEnv?.baseUrl,
    apiBaseUrl: options.environment?.apiBaseUrl ?? planEnv?.apiBaseUrl,
    readOnly: options.environment?.readOnly ?? planEnv?.readOnly ?? false,
    headers: { ...(planEnv?.headers ?? {}), ...(options.environment?.headers ?? {}) },
    variables: {
      ...(planEnv?.variables ?? {}),
      ...(options.environment?.variables ?? {}),
    },
  };

  // Seed runtime variable store in precedence order: plan defaults < caller initialVariables < env.*
  const variables = new Map<string, unknown>();
  for (const [k, v] of Object.entries(options.plan.variables)) {
    variables.set(k, v);
  }
  for (const [k, v] of Object.entries(options.initialVariables ?? {})) {
    variables.set(k, v);
  }
  variables.set('env', {
    name: environment.name,
    baseUrl: environment.baseUrl,
    apiBaseUrl: environment.apiBaseUrl,
    ...environment.variables,
  });

  // Expose fixtures under both singular (`fixture.<id>`) and plural (`fixtures.<id>`) aliases
  const fixtureMap: Record<string, unknown> = {};
  for (const fx of options.plan.fixtures) {
    fixtureMap[fx.id] = fx.data;
  }
  variables.set('fixture', fixtureMap);
  variables.set('fixtures', fixtureMap);

  // Mirror authenticated actor sessions into `${actor.<id>}` / `${actors.<id>}` template paths
  const actors = new Map<string, ActorSession>();
  for (const session of options.actors ?? []) {
    actors.set(session.actorId, session);
  }

  const syncActorsToVars = () => {
    const actorObj: Record<string, unknown> = {};
    for (const [id, session] of actors.entries()) {
      actorObj[id] = session;
    }
    variables.set('actor', actorObj);
    variables.set('actors', actorObj);
  };
  syncActorsToVars();

  // Live resource-budget tracker checked before every step dispatch to prevent runaway loops
  const startedAtMs = Date.now();
  const budget: BudgetTracker = {
    startedAtMs,
    stepsExecuted: 0,
    requestsMade: 0,
    elapsedMs: () => Date.now() - startedAtMs,
    isWithinBudget() {
      const elapsed = Date.now() - startedAtMs;
      if (elapsed > options.plan.budget.maxDurationMs) {
        return {
          ok: false,
          reason: `Execution duration (${elapsed}ms) exceeded maxDurationMs (${options.plan.budget.maxDurationMs}ms)`,
        };
      }
      if (this.stepsExecuted > options.plan.budget.maxSteps) {
        return {
          ok: false,
          reason: `Executed steps (${this.stepsExecuted}) exceeded maxSteps (${options.plan.budget.maxSteps})`,
        };
      }
      if (this.requestsMade > options.plan.budget.maxRequests) {
        return {
          ok: false,
          reason: `Requests made (${this.requestsMade}) exceeded maxRequests (${options.plan.budget.maxRequests})`,
        };
      }
      return { ok: true };
    },
  };

  const ctx: ExecutionContext = {
    runId: options.runId,
    executionId: options.executionId ?? `exec_${randomUUID().slice(0, 12)}`,
    projectId: options.projectId,
    testCaseId: options.testCaseId ?? options.plan.dslId,
    plan: options.plan,
    environment,
    variables,
    actors,
    activeActorId: options.actors?.[0]?.actorId,
    evidence: options.evidence ?? new InMemoryEvidenceCollector(),
    abortSignal: options.abortSignal,
    budget,
    logger: options.logger ?? NOOP_LOGGER,
    metadata: { ...(options.metadata ?? {}) },

    getVar(pathExpr: string): unknown {
      return resolveVariablePath(pathExpr, variables).value;
    },
    setVar(key: string, value: unknown): void {
      variables.set(key, value);
    },
    getVariablesObject(): Record<string, unknown> {
      return Object.fromEntries(variables.entries());
    },
    getActor(actorId?: string): ActorSession | undefined {
      const id = actorId ?? this.activeActorId;
      return id ? actors.get(id) : undefined;
    },
    setActor(session: ActorSession): void {
      actors.set(session.actorId, session);
      if (!this.activeActorId) {
        this.activeActorId = session.actorId;
      }
      syncActorsToVars();
    },
    assertExpectationsIntact(assertions?: readonly TestAssertionSpec[]): void {
      assertFrozenExpectationsIntact(
        options.plan,
        assertions ?? options.plan.assertions
      );
    },
  };

  return ctx;
}

/**
 * Matches a concrete DSL action (`api.get`) against a runner pattern (`*`, exact name,
 * or wildcard namespace `api.*`).
 */
export function matchActionPattern(pattern: string, action: string): boolean {
  if (pattern === '*' || pattern === action) {
    return true;
  }
  if (pattern.endsWith('.*')) {
    const prefix = pattern.slice(0, -1); // keeps trailing dot
    return action.startsWith(prefix);
  }
  return false;
}

/**
 * Ordered registry mapping DSL step actions to registered {@link RunnerAdapter} plugins.
 */
export class RunnerRegistry {
  private readonly runners: RunnerAdapter[] = [];

  /** Appends a runner adapter to the dispatch chain (first matching runner wins). */
  register(runner: RunnerAdapter): void {
    this.runners.push(runner);
  }

  /** Resolves the first registered runner capable of executing `action`. */
  resolve(action: string): RunnerAdapter | undefined {
    return this.runners.find(
      (r) =>
        r.canHandle(action) ||
        r.supportedActions.some((pat) => matchActionPattern(pat, action))
    );
  }

  /** Returns a shallow snapshot of all registered runner adapters. */
  list(): RunnerAdapter[] {
    return [...this.runners];
  }
}

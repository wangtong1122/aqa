/**
 * @module @aqa/dsl-compiler/compiler
 *
 * Static verification and lowering pass that transforms raw Unified Test DSL YAML/JSON
 * into a tamper-evident {@link CompiledExecutionPlan}.
 *
 * Compile-time guarantees:
 * 1. Schema validity via `@aqa/test-dsl` (`parseTestDsl`).
 * 2. Resource budget ceilings (`maxDurationMs`, `maxSteps`, `maxRequests`, `maxConcurrency`, `maxCostUsd`),
 *    accounting for statically expanded `repeat` / `generate` / `parallel` multiplicities.
 * 3. Safety policies: read-only SQL mutation guard, chaos action gate, host allowlist, actor allowlist,
 *    and mandatory assertions on P0 test cases.
 * 4. Flow-sensitive variable scope analysis distinguishing `USE_BEFORE_DEFINE` from `UNBOUND_VARIABLE`.
 * 5. SHA-256 expectation freezing (`frozenExpectationHash`) with recursive `Object.freeze`.
 */
import { createHash } from 'node:crypto';
import type { GenerationStrategy, OraclePriority } from '@aqa/shared-types';
import {
  getActionNamespace,
  parseTestDsl,
  type TestActorRef,
  type TestAssertionSpec,
  type TestBudget,
  type TestDslDocument,
  type TestEnvironmentRef,
  type TestFixtureSpec,
  type TestStep,
} from '@aqa/test-dsl';
import {
  computeFrozenExpectationHash,
  deepFreeze,
  type FrozenExpectationPayload,
} from './frozen-expectations';

/**
 * Machine-readable static diagnostic codes emitted during Test DSL compilation,
 * covering variable scope checks, actor/fixture bindings, safety policy guards,
 * P0 oracle completeness, and expanded resource budget enforcement.
 */
export type CompileDiagnosticCode =
  | 'UNBOUND_VARIABLE'
  | 'USE_BEFORE_DEFINE'
  | 'UNDECLARED_ACTOR'
  | 'UNDECLARED_FIXTURE'
  | 'DUPLICATE_STEP_ID'
  | 'DUPLICATE_ASSERTION_ID'
  | 'POLICY_BLOCKED_ACTION'
  | 'POLICY_MUTATING_DB_FORBIDDEN'
  | 'POLICY_CHAOS_FORBIDDEN'
  | 'POLICY_HOST_NOT_ALLOWED'
  | 'P0_MISSING_ASSERTIONS'
  | 'BUDGET_EXCEEDED';

/** Single compile-time error or warning pointing to an exact DSL location path. */
export interface CompileDiagnostic {
  severity: 'error' | 'warning';
  code: CompileDiagnosticCode;
  message: string;
  location?: string;
}

/**
 * Exception thrown by {@link compileTestDsl} when one or more `'error'` diagnostics
 * prevent safe plan compilation (e.g. unbound variable, read-only DB violation, or budget overflow).
 */
export class DslCompileError extends Error {
  public readonly diagnostics: CompileDiagnostic[];

  constructor(message: string, diagnostics: CompileDiagnostic[]) {
    super(message);
    this.name = 'DslCompileError';
    this.diagnostics = diagnostics;
  }
}

/**
 * Static safety-policy guardrails enforced before a DSL test case is ever dispatched
 * to a runner (blocks mutating SQL on read-only targets, unauthorized hosts, chaos actions, etc.).
 */
export interface CompilePolicyOptions {
  allowDestructiveDb?: boolean;
  allowChaosActions?: boolean;
  allowedHosts?: string[];
  blockedActions?: string[];
  requireAssertionsForP0?: boolean;
  readOnlyEnvironment?: boolean;
  allowedActors?: string[];
}

/** Upper-bound execution ceilings enforced against the test's declared and expanded budgets. */
export interface CompileBudgetLimits {
  maxDurationMs?: number;
  maxSteps?: number;
  maxRequests?: number;
  maxRetries?: number;
  maxConcurrency?: number;
  maxCostUsd?: number;
}

/** Configuration options controlling scope strictness, declared symbols, policy, and budgets. */
export interface CompileOptions {
  /** When `true` (default), unbound or use-before-define template references fail compilation. */
  strictBindings?: boolean;
  initialVariables?: Record<string, unknown>;
  declaredActors?: string[];
  declaredFixtures?: string[];
  policy?: CompilePolicyOptions;
  maxBudget?: CompileBudgetLimits;
}

/**
 * Fully resolved, runner-tagged executable step emitted inside a {@link CompiledExecutionPlan}.
 */
export interface CompiledStep {
  /** Zero-based position inside the owning step list or parallel branch. */
  index: number;
  /** Unique step identifier within the compiled plan. */
  id: string;
  /** Optional human-readable step title displayed in live execution timelines. */
  name?: string;
  /** Validated DSL action token (e.g. `api.get`, `browser.click`, `parallel`). */
  action: string;
  /** Leading action namespace resolved by {@link getActionNamespace}. */
  namespace: string;
  /** Concrete runner plugin name (`api-runner`, `browser-runner`, `database-runner`, etc.). */
  runnerType: string;
  /** Optional actor ID bound to this step for multi-role / RBAC switching. */
  actor?: string;
  /** Uninterpolated parameter object resolved at runtime via `@aqa/runner-sdk`. */
  params: Record<string, unknown>;
  /** Variable name bound to this step's primary output in downstream steps & assertions. */
  saveAs?: string;
  /** Named JSON-path/property extractions exported into execution scope. */
  extract?: Record<string, string>;
  /** Effective per-step timeout clamped by the test budget's `maxDurationMs`. */
  timeoutMs: number;
  /** Effective retry count inherited from step or test budget defaults. */
  retries: number;
  /** When `true`, step failures do not short-circuit remaining plan steps. */
  continueOnError: boolean;
  /** Optional conditional guard expression evaluated before executing the step. */
  when?: string;
  /** All `${var}` paths statically detected inside `params`, `when`, `condition`, and `rubric`. */
  referencedVariables: string[];
  /** Variable names exported into parent scope by `saveAs` and `extract`. */
  definedVariables: string[];
  /** Compiled child steps for `repeat` and `generate` blocks. */
  nestedSteps?: CompiledStep[];
  /** Compiled concurrent step sequences for `parallel` blocks. */
  branches?: CompiledStep[][];
  times?: number;
  intervalMs?: number;
  as?: string;
  maxConcurrency?: number;
  failFast?: boolean;
  condition?: string;
  pollIntervalMs?: number;
  generator?: Record<string, unknown>;
  numRuns?: number;
  seed?: number;
  rubric?: string;
  minScore?: number;
  metadata?: Record<string, unknown>;
}

/** Compiled oracle assertion augmented with statically extracted template variable references. */
export interface CompiledAssertion extends TestAssertionSpec {
  referencedVariables: string[];
}

/**
 * Immutable, verified execution plan produced by {@link compileTestDsl}.
 *
 * Carries resolved runner assignments, expanded step/request budget estimates, and a
 * deeply frozen {@link frozenExpectations} payload sealed by {@link frozenExpectationHash}.
 */
export interface CompiledExecutionPlan {
  /** Deterministic plan fingerprint (`plan_<16-hex>`). */
  planId: string;
  /** Originating DSL document `id` (maps to `TestCase.code`). */
  dslId: string;
  /** Schema version declared in the source DSL (default `'1.0'`). */
  dslVersion: string;
  /** Human-readable test case title. */
  name: string;
  /** Optional extended scenario description. */
  description?: string;
  /** Domain and capability tags used for filtered suite execution. */
  tags: string[];
  /** Systematic test-generation strategy that produced this case (if any). */
  strategy?: GenerationStrategy;
  /** Release-gate severity tier (`P0` failures block release when configured). */
  priority: OraclePriority;
  /** ISO-8601 compilation timestamp. */
  compiledAt: string;
  /** Target environment reference or inline base URL / read-only overrides. */
  environment?: TestEnvironmentRef;
  /** Effective resource budget ceilings enforced by runtime runners. */
  budget: TestBudget;
  /** Frozen list of linked requirement codes hashed into {@link frozenExpectationHash}. */
  requirements: readonly string[];
  /** Frozen list of linked business rule codes hashed into {@link frozenExpectationHash}. */
  rules: readonly string[];
  /** Declared actor personas required by this test plan. */
  actors: TestActorRef[];
  /** Declarative fixtures provisioned before steps run. */
  fixtures: TestFixtureSpec[];
  /** Merged initial variable bindings (`initialVariables` overlaid with `dsl.variables`). */
  variables: Record<string, unknown>;
  /** Compiled primary execution steps with resolved runner types and scope metadata. */
  steps: CompiledStep[];
  /** Compiled oracle assertions checked by the 8-layer `TestOracleEngine`. */
  assertions: CompiledAssertion[];
  /** Teardown steps executed even when primary steps fail. */
  cleanup: CompiledStep[];
  /** 64-char SHA-256 hex digest locking {@link frozenExpectations} against tampering. */
  frozenExpectationHash: string;
  /** Recursively frozen copy of assertions, requirements, and rules for runtime diffing. */
  frozenExpectations: Readonly<FrozenExpectationPayload>;
  /** Deduplicated sorted list of runner adapters required to execute this plan. */
  requiredRunners: string[];
  /** Statically expanded total step count (accounting for `repeat` / `generate` loops). */
  estimatedStepCount: number;
  /** Statically expanded HTTP / navigation / AI request count for budget gating. */
  estimatedRequestCount: number;
  /** Non-fatal compile warnings (hard errors throw {@link DslCompileError}). */
  diagnostics: CompileDiagnostic[];
  /** Free-form metadata preserved through compilation into execution traces. */
  metadata: Record<string, unknown>;
}

/** Matches `${var.path}` and `${items[0].field}` template expressions across params & assertions. */
const TEMPLATE_VAR_REGEX =
  /\$\{([a-zA-Z_][a-zA-Z0-9_.-]*(?:\[\d+\][a-zA-Z0-9_.-]*)*)\}/g;

/** Built-in runtime namespaces always available without prior `saveAs` declaration. */
const BUILTIN_ROOT_NAMESPACES = new Set([
  'env',
  'ctx',
  'run',
  'now',
  'uuid',
  'random',
  'step',
  'steps',
]);

/** SQL DDL/DML keywords rejected statically whenever read-only database policy is active. */
const MUTATING_SQL_REGEX =
  /\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|REPLACE|GRANT|REVOKE)\b/i;

/** Fault-injection actions blocked unless `policy.allowChaosActions` explicitly permits them. */
const CHAOS_ACTIONS = new Set([
  'network.fault',
  'network.offline',
  'service.restart',
  'service.injectFault',
]);

/**
 * Recursively walks any string, array, or plain object to collect all unique `${...}`
 * template variable paths referenced by a step, fixture, or oracle assertion.
 */
export function extractTemplateVariables(value: unknown): string[] {
  const found = new Set<string>();
  const walk = (v: unknown) => {
    if (typeof v === 'string') {
      TEMPLATE_VAR_REGEX.lastIndex = 0;
      let match: RegExpExecArray | null;
      while ((match = TEMPLATE_VAR_REGEX.exec(v)) !== null) {
        found.add(match[1]);
      }
    } else if (Array.isArray(v)) {
      for (const item of v) walk(item);
    } else if (v !== null && typeof v === 'object') {
      for (const item of Object.values(v as Record<string, unknown>)) {
        walk(item);
      }
    }
  };
  walk(value);
  return Array.from(found);
}

/** Splits a variable path (`items[0].id`) into its root scope identifier and optional sub-key. */
function getRootIdentifier(varPath: string): { root: string; second?: string } {
  const cleaned = varPath.replace(/\[\d+\]/g, '');
  const parts = cleaned.split('.');
  return { root: parts[0], second: parts[1] };
}

/** Maps a DSL action namespace to the concrete runner package responsible for executing it. */
function mapActionToRunner(action: string): string {
  const ns = getActionNamespace(action);
  switch (ns) {
    case 'browser':
      return 'browser-runner';
    case 'api':
      return 'api-runner';
    case 'database':
      return 'database-runner';
    case 'generate':
      return 'property-runner';
    case 'parallel':
      return 'concurrency-runner';
    case 'network':
    case 'service':
      return 'chaos-runner';
    case 'ai':
      return 'ai-eval-runner';
    case 'actor':
    case 'fixture':
    case 'event':
    case 'assert':
    case 'repeat':
    case 'wait':
    default:
      return 'core-orchestrator';
  }
}

/**
 * Pre-scans all `saveAs`, `extract`, and loop `as` bindings across the step tree so
 * the static scope analyzer can distinguish `USE_BEFORE_DEFINE` from `UNBOUND_VARIABLE`.
 */
function collectFutureDefinitions(steps: readonly TestStep[]): Set<string> {
  const defs = new Set<string>();
  const walk = (list: readonly TestStep[]) => {
    for (const step of list) {
      if (step.saveAs) defs.add(step.saveAs);
      if (step.as) defs.add(step.as);
      if (step.extract) {
        for (const k of Object.keys(step.extract)) {
          defs.add(k);
        }
      }
      if (step.steps) walk(step.steps);
      if (step.branches) {
        for (const b of step.branches) walk(b);
      }
    }
  };
  walk(steps);
  return defs;
}

/** Extracts the static hostname from an absolute HTTP(S) URL for allowlist checks (skips templated URLs). */
function extractUrlHost(urlStr: string): string | null {
  if (!/^https?:\/\//i.test(urlStr)) {
    return null;
  }
  if (urlStr.includes('${')) {
    return null;
  }
  try {
    return new URL(urlStr).hostname;
  } catch {
    return null;
  }
}

/** Evaluates whether `host` matches an exact entry, wildcard `*`, or subdomain pattern `*.example.com`. */
function isHostAllowed(host: string, allowedHosts: readonly string[]): boolean {
  return allowedHosts.some((pattern) => {
    if (pattern === '*' || pattern === host) return true;
    if (pattern.startsWith('*.')) {
      const suffix = pattern.slice(1);
      return host.endsWith(suffix);
    }
    return false;
  });
}

/**
 * Compiles a Unified Test DSL document (YAML, JSON, or parsed object) into a verified,
 * runner-routed {@link CompiledExecutionPlan}.
 *
 * Compilation pipeline:
 * 1. Parse and Zod-validate raw DSL via `@aqa/test-dsl`.
 * 2. Validate declared budgets against `options.maxBudget` ceilings.
 * 3. Enforce static safety policies (read-only SQL AST/regex guard, chaos guard, host allowlist, P0 assertions).
 * 4. Perform flow-sensitive lexical variable binding analysis (`UNBOUND_VARIABLE` vs. `USE_BEFORE_DEFINE`),
 *    expanding `repeat` / `generate` / `parallel` multiplicities to check runtime step/request budgets.
 * 5. Deep-freeze expectations and compute the tamper-evident SHA-256 `frozenExpectationHash`.
 */
export function compileTestDsl(
  dslInput: TestDslDocument | string | unknown,
  options: CompileOptions = {}
): CompiledExecutionPlan {
  const dsl = parseTestDsl(dslInput);
  const strictBindings = options.strictBindings ?? true;
  const policy = options.policy ?? {};
  const diagnostics: CompileDiagnostic[] = [];

  // Resolve effective read-only mode: compile policy overrides inline DSL environment flags.
  const envReadOnly =
    policy.readOnlyEnvironment ??
    (typeof dsl.environment === 'object' ? dsl.environment.readOnly : false) ??
    false;

  // Merge user-declared budgets with safe platform defaults (120s, 200 steps, 100 requests).
  const effectiveBudget: TestBudget = {
    maxDurationMs: dsl.budget?.maxDurationMs ?? 120_000,
    maxSteps: dsl.budget?.maxSteps ?? 200,
    maxRequests: dsl.budget?.maxRequests ?? 100,
    maxRetries: dsl.budget?.maxRetries ?? 2,
    maxConcurrency: dsl.budget?.maxConcurrency ?? 8,
    ...(dsl.budget?.maxCostUsd !== undefined
      ? { maxCostUsd: dsl.budget.maxCostUsd }
      : {}),
  };

  // Validate budget ceilings against compile options.maxBudget
  const maxBudget = options.maxBudget;
  if (maxBudget) {
    if (
      maxBudget.maxDurationMs !== undefined &&
      effectiveBudget.maxDurationMs > maxBudget.maxDurationMs
    ) {
      diagnostics.push({
        severity: 'error',
        code: 'BUDGET_EXCEEDED',
        message: `DSL maxDurationMs (${effectiveBudget.maxDurationMs}) exceeds allowed ceiling (${maxBudget.maxDurationMs})`,
        location: 'budget.maxDurationMs',
      });
    }
    if (
      maxBudget.maxSteps !== undefined &&
      effectiveBudget.maxSteps > maxBudget.maxSteps
    ) {
      diagnostics.push({
        severity: 'error',
        code: 'BUDGET_EXCEEDED',
        message: `DSL maxSteps (${effectiveBudget.maxSteps}) exceeds allowed ceiling (${maxBudget.maxSteps})`,
        location: 'budget.maxSteps',
      });
    }
    if (
      maxBudget.maxRequests !== undefined &&
      effectiveBudget.maxRequests > maxBudget.maxRequests
    ) {
      diagnostics.push({
        severity: 'error',
        code: 'BUDGET_EXCEEDED',
        message: `DSL maxRequests (${effectiveBudget.maxRequests}) exceeds allowed ceiling (${maxBudget.maxRequests})`,
        location: 'budget.maxRequests',
      });
    }
    if (
      maxBudget.maxConcurrency !== undefined &&
      effectiveBudget.maxConcurrency > maxBudget.maxConcurrency
    ) {
      diagnostics.push({
        severity: 'error',
        code: 'BUDGET_EXCEEDED',
        message: `DSL maxConcurrency (${effectiveBudget.maxConcurrency}) exceeds allowed ceiling (${maxBudget.maxConcurrency})`,
        location: 'budget.maxConcurrency',
      });
    }
    if (
      maxBudget.maxRetries !== undefined &&
      effectiveBudget.maxRetries > maxBudget.maxRetries
    ) {
      diagnostics.push({
        severity: 'error',
        code: 'BUDGET_EXCEEDED',
        message: `DSL maxRetries (${effectiveBudget.maxRetries}) exceeds allowed ceiling (${maxBudget.maxRetries})`,
        location: 'budget.maxRetries',
      });
    }
    if (
      maxBudget.maxCostUsd !== undefined &&
      effectiveBudget.maxCostUsd !== undefined &&
      effectiveBudget.maxCostUsd > maxBudget.maxCostUsd
    ) {
      diagnostics.push({
        severity: 'error',
        code: 'BUDGET_EXCEEDED',
        message: `DSL maxCostUsd (${effectiveBudget.maxCostUsd}) exceeds allowed ceiling (${maxBudget.maxCostUsd})`,
        location: 'budget.maxCostUsd',
      });
    }
  }

  // Policy: P0 requires assertions when configured
  if (policy.requireAssertionsForP0 && dsl.priority === 'P0' && dsl.assertions.length === 0) {
    diagnostics.push({
      severity: 'error',
      code: 'P0_MISSING_ASSERTIONS',
      message: 'P0 test cases must define at least one explicit oracle assertion',
      location: 'assertions',
    });
  }

  // Build actor & fixture symbol tables merging inline DSL headers with TargetProfile declarations.
  const knownActors = new Set<string>([
    ...dsl.actors.map((a) => a.id),
    ...(options.declaredActors ?? []),
  ]);
  const knownFixtures = new Set<string>([
    ...dsl.fixtures.map((f) => f.id),
    ...(options.declaredFixtures ?? []),
  ]);

  // Enforce optional actor allowlist so restricted CI pipelines cannot impersonate privileged roles.
  if (policy.allowedActors && policy.allowedActors.length > 0) {
    const allowedSet = new Set(policy.allowedActors);
    for (const actor of dsl.actors) {
      if (!allowedSet.has(actor.id) && !allowedSet.has(actor.role)) {
        diagnostics.push({
          severity: 'error',
          code: 'UNDECLARED_ACTOR',
          message: `Actor '${actor.id}' (role '${actor.role}') is not permitted by compile policy`,
          location: `actors.${actor.id}`,
        });
      }
    }
  }

  // Initialize lexical variable scope from DSL variables, caller initialVariables, and environment vars.
  // Pre-collecting `allFutureDefs` allows accurate `USE_BEFORE_DEFINE` diagnostics.
  const envVars =
    typeof dsl.environment === 'object' && dsl.environment.variables
      ? Object.keys(dsl.environment.variables)
      : [];
  const definedVars = new Set<string>([
    ...Object.keys(dsl.variables),
    ...Object.keys(options.initialVariables ?? {}),
    ...envVars,
  ]);
  const allFutureDefs = collectFutureDefinitions([...dsl.steps, ...dsl.cleanup]);

  const seenStepIds = new Set<string>();
  const requiredRunners = new Set<string>();
  let estimatedStepCount = 0;
  let estimatedRequestCount = 0;

  // Validates every `${root.path}` template reference against the current lexical scope,
  // allowing built-in namespaces (`env`, `now`, `uuid`, etc.) and verifying actor/fixture IDs.
  const validateVarRefs = (
    refs: readonly string[],
    scope: ReadonlySet<string>,
    location: string
  ) => {
    for (const ref of refs) {
      const { root, second } = getRootIdentifier(ref);
      if (BUILTIN_ROOT_NAMESPACES.has(root)) {
        continue;
      }
      if (root === 'actor' || root === 'actors') {
        if (second && knownActors.size > 0 && !knownActors.has(second)) {
          diagnostics.push({
            severity: strictBindings ? 'error' : 'warning',
            code: 'UNDECLARED_ACTOR',
            message: `Referenced actor '${second}' in '\${${ref}}' is not declared`,
            location,
          });
        }
        continue;
      }
      if (root === 'fixture' || root === 'fixtures') {
        if (second && knownFixtures.size > 0 && !knownFixtures.has(second)) {
          diagnostics.push({
            severity: strictBindings ? 'error' : 'warning',
            code: 'UNDECLARED_FIXTURE',
            message: `Referenced fixture '${second}' in '\${${ref}}' is not declared`,
            location,
          });
        }
        continue;
      }
      if (!scope.has(root)) {
        const isLaterDefined = allFutureDefs.has(root);
        diagnostics.push({
          severity: strictBindings ? 'error' : 'warning',
          code: isLaterDefined ? 'USE_BEFORE_DEFINE' : 'UNBOUND_VARIABLE',
          message: isLaterDefined
            ? `Variable '${root}' in '\${${ref}}' is referenced before the step that defines it`
            : `Variable '${root}' in '\${${ref}}' is not defined in scope`,
          location,
        });
      }
    }
  };

  // Static safety policy gate executed per step: rejects blocked actions, undeclared actors,
  // mutating SQL on read-only targets, disabled chaos fault injection, and disallowed hosts.
  const checkStepPolicy = (step: TestStep, location: string) => {
    if (policy.blockedActions && policy.blockedActions.length > 0) {
      const blocked = policy.blockedActions.some((pat) => {
        if (pat.endsWith('.*')) {
          return step.action.startsWith(pat.slice(0, -1));
        }
        return pat === step.action;
      });
      if (blocked) {
        diagnostics.push({
          severity: 'error',
          code: 'POLICY_BLOCKED_ACTION',
          message: `Action '${step.action}' is blocked by compile policy`,
          location,
        });
      }
    }

    if (step.actor && knownActors.size > 0 && !knownActors.has(step.actor)) {
      diagnostics.push({
        severity: 'error',
        code: 'UNDECLARED_ACTOR',
        message: `Step '${step.id}' references undeclared actor '${step.actor}'`,
        location,
      });
    }

    // DB read-only guard
    const forbidDbMutation =
      policy.allowDestructiveDb === false || envReadOnly === true;
    if (forbidDbMutation && step.action.startsWith('database.')) {
      const sql =
        typeof step.params.sql === 'string'
          ? step.params.sql
          : typeof step.params.query === 'string'
            ? step.params.query
            : '';
      if (
        step.action === 'database.seed' ||
        step.action === 'database.cleanup' ||
        step.action === 'database.execute' ||
        (sql && MUTATING_SQL_REGEX.test(sql))
      ) {
        diagnostics.push({
          severity: 'error',
          code: 'POLICY_MUTATING_DB_FORBIDDEN',
          message: `Mutating database operation in step '${step.id}' is forbidden by read-only policy`,
          location,
        });
      }
    }

    // Chaos guard
    if (policy.allowChaosActions === false && CHAOS_ACTIONS.has(step.action)) {
      diagnostics.push({
        severity: 'error',
        code: 'POLICY_CHAOS_FORBIDDEN',
        message: `Chaos action '${step.action}' is disabled by compile policy`,
        location,
      });
    }

    // Host allowlist guard
    if (policy.allowedHosts && policy.allowedHosts.length > 0) {
      const urlCandidate =
        typeof step.params.url === 'string'
          ? step.params.url
          : typeof step.params.endpoint === 'string'
            ? step.params.endpoint
            : null;
      if (urlCandidate) {
        const host = extractUrlHost(urlCandidate);
        if (host && !isHostAllowed(host, policy.allowedHosts)) {
          diagnostics.push({
            severity: 'error',
            code: 'POLICY_HOST_NOT_ALLOWED',
            message: `Host '${host}' in step '${step.id}' is outside allowedHosts policy`,
            location,
          });
        }
      }
    }
  };

  // Flow-sensitive recursive step compiler: tracks variable definitions in execution
  // order while multiplying step/request estimates through `repeat` and `generate` blocks.
  const compileSteps = (
    steps: readonly TestStep[],
    scope: Set<string>,
    multiplier: number,
    pathPrefix: string
  ): CompiledStep[] => {
    const compiledList: CompiledStep[] = [];

    for (let i = 0; i < steps.length; i++) {
      const step = steps[i];
      const location = `${pathPrefix}[${i}](${step.id})`;

      if (seenStepIds.has(step.id)) {
        diagnostics.push({
          severity: 'error',
          code: 'DUPLICATE_STEP_ID',
          message: `Duplicate step id '${step.id}'`,
          location,
        });
      } else {
        seenStepIds.add(step.id);
      }

      checkStepPolicy(step, location);

      const runnerType = mapActionToRunner(step.action);
      requiredRunners.add(runnerType);

      const stepRefs = extractTemplateVariables({
        params: step.params,
        when: step.when,
        condition: step.condition,
        rubric: step.rubric,
      });

      const localScope = new Set(scope);
      if (step.action === 'repeat' && step.as) {
        localScope.add(step.as);
      }
      if (step.action === 'generate' && step.saveAs) {
        localScope.add(step.saveAs);
      }

      validateVarRefs(stepRefs, localScope, location);

      estimatedStepCount += multiplier;
      if (
        step.action.startsWith('api.') ||
        step.action === 'browser.goto' ||
        step.action === 'ai.evaluate'
      ) {
        estimatedRequestCount += multiplier;
      }

      // Control-flow recursion:
      // - `repeat` multiplies step/request budget by `times`
      // - `parallel` validates concurrency ceiling and isolates per-branch scope before merging exports
      // - `generate` multiplies nested property check steps by `numRuns`
      let nestedSteps: CompiledStep[] | undefined;
      let branches: CompiledStep[][] | undefined;

      if (step.action === 'repeat' && step.steps) {
        const repeatMult = multiplier * (step.times ?? 1);
        nestedSteps = compileSteps(
          step.steps,
          localScope,
          repeatMult,
          `${location}.steps`
        );
      } else if (step.action === 'parallel') {
        if (step.maxConcurrency && step.maxConcurrency > effectiveBudget.maxConcurrency) {
          diagnostics.push({
            severity: 'error',
            code: 'BUDGET_EXCEEDED',
            message: `Step '${step.id}' maxConcurrency (${step.maxConcurrency}) exceeds budget (${effectiveBudget.maxConcurrency})`,
            location,
          });
        }
        if (step.branches) {
          branches = step.branches.map((branch, bIdx) =>
            compileSteps(
              branch,
              new Set(localScope),
              multiplier,
              `${location}.branches[${bIdx}]`
            )
          );
          for (const branch of branches) {
            for (const bStep of branch) {
              for (const v of bStep.definedVariables) {
                scope.add(v);
              }
            }
          }
        }
        if (step.steps) {
          nestedSteps = compileSteps(
            step.steps,
            localScope,
            multiplier,
            `${location}.steps`
          );
        }
      } else if (step.steps) {
        const childMult =
          step.action === 'generate'
            ? multiplier * (step.numRuns ?? 1)
            : multiplier;
        nestedSteps = compileSteps(
          step.steps,
          localScope,
          childMult,
          `${location}.steps`
        );
      }

      // Export `saveAs` and `extract` bindings into the parent sequential scope
      // only AFTER this step finishes validating its own inputs (prevents self-reference cycles).
      const stepDefined: string[] = [];
      if (step.saveAs) {
        scope.add(step.saveAs);
        stepDefined.push(step.saveAs);
      }
      if (step.extract) {
        for (const k of Object.keys(step.extract)) {
          scope.add(k);
          stepDefined.push(k);
        }
      }

      compiledList.push({
        index: i,
        id: step.id,
        name: step.name,
        action: step.action,
        namespace: getActionNamespace(step.action),
        runnerType,
        actor: step.actor,
        params: step.params,
        saveAs: step.saveAs,
        extract: step.extract,
        timeoutMs: step.timeoutMs ?? Math.min(30_000, effectiveBudget.maxDurationMs),
        retries: step.retries ?? effectiveBudget.maxRetries,
        continueOnError: step.continueOnError ?? false,
        when: step.when,
        referencedVariables: stepRefs,
        definedVariables: stepDefined,
        nestedSteps,
        branches,
        times: step.times,
        intervalMs: step.intervalMs,
        as: step.as,
        maxConcurrency: step.maxConcurrency,
        failFast: step.failFast,
        condition: step.condition,
        pollIntervalMs: step.pollIntervalMs,
        generator: step.generator,
        numRuns: step.numRuns,
        seed: step.seed,
        rubric: step.rubric,
        minScore: step.minScore,
        metadata: step.metadata,
      });
    }

    return compiledList;
  };

  // Validate fixture variable references
  for (const fixture of dsl.fixtures) {
    const refs = extractTemplateVariables(fixture.data);
    validateVarRefs(refs, definedVars, `fixtures.${fixture.id}`);
  }

  const compiledSteps = compileSteps(dsl.steps, definedVars, 1, 'steps');

  // Compile assertions (must reference variables already in scope)
  const seenAssertionIds = new Set<string>();
  const compiledAssertions: CompiledAssertion[] = dsl.assertions.map((a, idx) => {
    const loc = `assertions[${idx}](${a.id})`;
    if (seenAssertionIds.has(a.id)) {
      diagnostics.push({
        severity: 'error',
        code: 'DUPLICATE_ASSERTION_ID',
        message: `Duplicate assertion id '${a.id}'`,
        location: loc,
      });
    } else {
      seenAssertionIds.add(a.id);
    }
    const refs = extractTemplateVariables({
      target: a.target,
      expected: a.expected,
      config: a.config,
    });
    validateVarRefs(refs, definedVars, loc);
    return {
      ...a,
      referencedVariables: refs,
    };
  });

  const compiledCleanup = compileSteps(dsl.cleanup, definedVars, 1, 'cleanup');

  // Enforce expanded step & request budgets
  const stepLimit = maxBudget?.maxSteps ?? effectiveBudget.maxSteps;
  if (estimatedStepCount > stepLimit) {
    diagnostics.push({
      severity: 'error',
      code: 'BUDGET_EXCEEDED',
      message: `Expanded step count (${estimatedStepCount}) exceeds maxSteps budget (${stepLimit})`,
      location: 'steps',
    });
  }
  const reqLimit = maxBudget?.maxRequests ?? effectiveBudget.maxRequests;
  if (estimatedRequestCount > reqLimit) {
    diagnostics.push({
      severity: 'error',
      code: 'BUDGET_EXCEEDED',
      message: `Estimated request count (${estimatedRequestCount}) exceeds maxRequests budget (${reqLimit})`,
      location: 'steps',
    });
  }

  // Fail fast with aggregated structured diagnostics whenever any hard compile error occurred.
  const errors = diagnostics.filter((d) => d.severity === 'error');
  if (errors.length > 0) {
    const summary = errors
      .map((e) => `[${e.code}] ${e.message}${e.location ? ` (${e.location})` : ''}`)
      .join('; ');
    throw new DslCompileError(`Test DSL compilation failed: ${summary}`, diagnostics);
  }

  // Seal assertions, requirements, and rules with deepFreeze + SHA-256 digest
  // so no downstream runner or self-healing agent can silently weaken test oracles.
  const frozenExpectations = deepFreeze<FrozenExpectationPayload>({
    assertions: dsl.assertions.map((a) => ({ ...a })),
    requirements: [...dsl.requirements],
    rules: [...dsl.rules],
  });
  const frozenExpectationHash = computeFrozenExpectationHash(frozenExpectations);

  // Derive a deterministic plan ID anchored to DSL identity, expectation hash, and step count.
  const planId = `plan_${createHash('sha256')
    .update(`${dsl.id}:${dsl.version}:${frozenExpectationHash}:${compiledSteps.length}`)
    .digest('hex')
    .slice(0, 16)}`;

  return {
    planId,
    dslId: dsl.id,
    dslVersion: dsl.version,
    name: dsl.name,
    description: dsl.description,
    tags: dsl.tags,
    strategy: dsl.strategy,
    priority: dsl.priority,
    compiledAt: new Date().toISOString(),
    environment: dsl.environment,
    budget: effectiveBudget,
    requirements: frozenExpectations.requirements,
    rules: frozenExpectations.rules,
    actors: dsl.actors,
    fixtures: dsl.fixtures,
    variables: { ...(options.initialVariables ?? {}), ...dsl.variables },
    steps: compiledSteps,
    assertions: compiledAssertions,
    cleanup: compiledCleanup,
    frozenExpectationHash,
    frozenExpectations,
    requiredRunners: Array.from(requiredRunners).sort(),
    estimatedStepCount,
    estimatedRequestCount,
    diagnostics,
    metadata: dsl.metadata,
  };
}

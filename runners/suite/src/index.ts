/**
 * @module @aqa/runners
 *
 * Unified runner suite aggregator and compiled Test Plan execution engine.
 *
 * Responsibilities:
 * 1. **All-11 Runner Registry (`createDefaultRunnerRegistry`)**: Registers all
 *    11 specialized AQA runner adapters in deterministic precedence order
 *    (e.g., `FuzzRunner` before `ApiRunner` so `api.fuzz` does not fall into
 *    generic `api.*`).
 * 2. **Compiled Plan Orchestrator (`executeCompiledPlan`)**: Enforces
 *    pre-execution SHA-256 frozen expectation verification, budget ceilings,
 *    conditional `when` guards, `repeat`/`wait.until`/`parallel` control flow,
 *    step retries with bounded backoff, and guaranteed `finally` cleanup.
 */
import { randomUUID } from 'node:crypto';
import type { CompiledExecutionPlan, CompiledStep } from '@aqa/dsl-compiler';
import {
  PersistentEvidenceCollector,
  type EvidenceStore,
} from '@aqa/evidence-sdk';
import {
  assertFrozenExpectationsIntact,
  createExecutionContext,
  interpolateTemplate,
  resolveVariablePath,
  RunnerRegistry,
  type ActorSession,
  type ExecutionContext,
  type PlanExecutionResult,
  type ResolvedEnvironment,
  type RunnerAdapter,
  type StepExecutionResult,
} from '@aqa/runner-sdk';
import type { TargetProfile, TestVerdict } from '@aqa/shared-types';

import { AiEvalRunner } from '@aqa/ai-eval-runner';
import {
  ApiRunner,
  DEFAULT_FINOPS_AES_KEY,
  decryptFinopsAesEcb,
  encryptFinopsAesEcb,
} from '@aqa/api-runner';
import { BrowserRunner } from '@aqa/browser-runner';
import { ChaosRunner } from '@aqa/chaos-runner';
import { ConcurrencyRunner } from '@aqa/concurrency-runner';
import { DatabaseRunner } from '@aqa/database-runner';
import { FuzzRunner } from '@aqa/fuzz-runner';
import { MutationRunner } from '@aqa/mutation-runner';
import { PropertyRunner } from '@aqa/property-runner';
import { SecurityRunner } from '@aqa/security-runner';
import { StateRunner } from '@aqa/state-runner';

export * from '@aqa/ai-eval-runner';
export * from '@aqa/api-runner';
export * from '@aqa/browser-runner';
export * from '@aqa/chaos-runner';
export * from '@aqa/concurrency-runner';
export * from '@aqa/database-runner';
export * from '@aqa/fuzz-runner';
export * from '@aqa/mutation-runner';
export * from '@aqa/property-runner';
export * from '@aqa/security-runner';
export * from '@aqa/state-runner';

export {
  AiEvalRunner,
  ApiRunner,
  BrowserRunner,
  ChaosRunner,
  ConcurrencyRunner,
  DatabaseRunner,
  DEFAULT_FINOPS_AES_KEY,
  decryptFinopsAesEcb,
  encryptFinopsAesEcb,
  FuzzRunner,
  MutationRunner,
  PropertyRunner,
  SecurityRunner,
  StateRunner,
};

/**
 * Minimal structural policy interface injected into runners to decouple
 * `@aqa/runners` from concrete `PolicyEngine` subclasses.
 */
export interface RunnerPolicyGuard {
  /** Rejects non-SELECT or stacked SQL before any DB connection opens. */
  assertReadOnlySql?(sql: string): void;
  /** Rejects outbound HTTP calls targeting hosts outside the allowlist. */
  assertAllowedHost?(url: string, allowlist?: readonly string[]): void;
}

/**
 * Options controlling how the default 11-runner registry is wired.
 */
export interface CreateDefaultRunnerRegistryOptions {
  /** Backing evidence repository shared by API, browser, and database runners. */
  evidenceStore?: EvidenceStore;
  /** Runtime policy guard for read-only SQL and host allowlist checks. */
  policyEngine?: RunnerPolicyGuard;
  /** Launches Playwright Chromium headlessly when `true` (default). */
  headless?: boolean;
  /** Explicit outbound host allowlist passed to `ApiRunner`. */
  allowedHosts?: string[];
  /** Enables Playwright `.zip` tracing inside `BrowserRunner`. */
  enableBrowserTracing?: boolean;
}

/**
 * Constructs a `RunnerRegistry` pre-populated with all 11 platform runners
 * (`Fuzz`, `Api`, `Browser`, `Database`, `Property`, `State`, `Concurrency`,
 * `Chaos`, `Security`, `Mutation`, `AiEval`).
 *
 * Registration order is load-bearing: specialized prefix handlers (`FuzzRunner`
 * for `api.fuzz`) MUST precede wildcard handlers (`ApiRunner` for `api.*`).
 */
export function createDefaultRunnerRegistry(
  options: CreateDefaultRunnerRegistryOptions = {}
): RunnerRegistry {
  const registry = new RunnerRegistry();
  const sqlGuard =
    options.policyEngine?.assertReadOnlySql
      ? {
          assertReadOnlySql: (sql: string) =>
            options.policyEngine!.assertReadOnlySql!(sql),
        }
      : undefined;

  // Register specialized runners with overlapping prefixes (e.g. api.fuzz) before generic wildcards
  registry.register(new FuzzRunner());
  // Order matters for overlapping actions like `actor.login` (ApiRunner handles headless API login by default)
  registry.register(
    new ApiRunner({
      evidenceStore: options.evidenceStore,
      policyEngine: options.policyEngine,
      allowedHosts: options.allowedHosts,
    })
  );
  registry.register(
    new BrowserRunner({
      evidenceStore: options.evidenceStore,
      headless: options.headless ?? true,
      enableTracing: options.enableBrowserTracing ?? true,
    })
  );
  registry.register(
    new DatabaseRunner({
      policyEngine: sqlGuard,
      evidenceStore: options.evidenceStore,
    })
  );
  registry.register(new PropertyRunner());
  registry.register(new StateRunner());
  registry.register(new ConcurrencyRunner());
  registry.register(new ChaosRunner());
  registry.register(new SecurityRunner());
  registry.register(new MutationRunner());
  registry.register(new AiEvalRunner());

  return registry;
}

/**
 * Structured telemetry event emitted throughout plan execution for SSE live
 * streaming and PostgreSQL `ExecutionEvent` audit persistence.
 */
export interface ExecutionLifecycleEvent {
  /** Lifecycle event discriminator. */
  eventType:
    | 'PLAN_STARTED'
    | 'STEP_STARTED'
    | 'STEP_COMPLETED'
    | 'STEP_FAILED'
    | 'STEP_SKIPPED'
    | 'CLEANUP_STARTED'
    | 'PLAN_COMPLETED';
  /** Component or runner name emitting the event. */
  source: string;
  /** Log severity level. */
  level: 'INFO' | 'WARN' | 'ERROR';
  /** Human-readable status summary. */
  message: string;
  /** Optional structured diagnostic payload. */
  payload?: Record<string, unknown>;
  /** ISO-8601 emission timestamp. */
  timestamp: string;
}

/**
 * Runtime options accepted by `executeCompiledPlan`.
 */
export interface ExecuteCompiledPlanOptions {
  /** Target SUT profile supplying base URLs, actors, DBs, and host policies. */
  targetProfile?: TargetProfile;
  /** Custom runner registry; defaults to `createDefaultRunnerRegistry`. */
  registry?: RunnerRegistry;
  /** Optional persistent evidence store for disk + DB artifact capture. */
  evidenceStore?: EvidenceStore;
  /** Optional runtime policy guard. */
  policyEngine?: RunnerPolicyGuard;
  /** Owning project ID for evidence correlation. */
  projectId?: string;
  /** Parent test run ID. */
  runId?: string;
  /** Unique execution ID (used by `BrowserRunner` and `DatabaseRunner` session maps). */
  executionId?: string;
  /** Persisted `TestCase` database ID. */
  testCaseId?: string;
  /** Explicit environment overrides merged atop `targetProfile.environments[0]`. */
  environment?: Partial<ResolvedEnvironment>;
  /** Pre-authenticated actor sessions injected before step #1. */
  actors?: ActorSession[];
  /** Seed execution variables available to template interpolation. */
  initialVariables?: Record<string, unknown>;
  /** Optional cancellation signal. */
  abortSignal?: AbortSignal;
  /** Async callback invoked on every lifecycle transition. */
  onEvent?: (event: ExecutionLifecycleEvent) => void | Promise<void>;
}

/**
 * Evaluates a lightweight DSL boolean expression used in `step.when` and
 * `wait.until` without invoking `eval()` (supports `===`, `==`, `!==`, `!=`,
 * `>`, `>=`, `<`, `<=`, and truthy variable lookup).
 */
function evaluateConditionExpr(
  expr: string,
  context: ExecutionContext
): boolean {
  const trimmed = expr.trim();
  if (!trimmed) return true;
  if (trimmed === 'true') return true;
  if (trimmed === 'false') return false;

  const eqMatch = /^(.+?)\s*(===|==|!==|!=|>=|<=|>|<)\s*(.+)$/.exec(trimmed);
  if (eqMatch) {
    const lhsRaw = interpolateTemplate(eqMatch[1].trim(), context.variables);
    const rhsRaw = interpolateTemplate(eqMatch[3].trim(), context.variables);
    const op = eqMatch[2];
    const lhs =
      typeof lhsRaw === 'string' && !lhsRaw.includes('${')
        ? resolveVariablePath(lhsRaw, context.variables).found
          ? resolveVariablePath(lhsRaw, context.variables).value
          : lhsRaw.replace(/^['"]|['"]$/g, '')
        : lhsRaw;
    const rhs =
      typeof rhsRaw === 'string'
        ? rhsRaw === 'true'
          ? true
          : rhsRaw === 'false'
            ? false
            : rhsRaw === 'null'
              ? null
              : !Number.isNaN(Number(rhsRaw)) && rhsRaw !== ''
                ? Number(rhsRaw)
                : rhsRaw.replace(/^['"]|['"]$/g, '')
        : rhsRaw;

    switch (op) {
      case '===':
      case '==':
        return String(lhs) === String(rhs);
      case '!==':
      case '!=':
        return String(lhs) !== String(rhs);
      case '>':
        return Number(lhs) > Number(rhs);
      case '>=':
        return Number(lhs) >= Number(rhs);
      case '<':
        return Number(lhs) < Number(rhs);
      case '<=':
        return Number(lhs) <= Number(rhs);
      default:
        return Boolean(lhs);
    }
  }

  const interpolated = interpolateTemplate(trimmed, context.variables);
  if (typeof interpolated === 'string') {
    const resolved = resolveVariablePath(interpolated, context.variables);
    if (resolved.found) return Boolean(resolved.value);
    return interpolated !== '' && interpolated !== 'false' && interpolated !== '0';
  }
  return Boolean(interpolated);
}

/**
 * Handles inline `assert.*` steps that are not claimed by specialized runners
 * (such as `assert.equals`, `assert.contains`, `assert.gt`, `assert.notEmpty`).
 */
async function executeInlineAssertStep(
  step: CompiledStep,
  context: ExecutionContext
): Promise<StepExecutionResult> {
  const startedAt = new Date();
  const startMs = Date.now();
  const params = interpolateTemplate(step.params ?? {}, context.variables);

  const actual =
    params.actual !== undefined
      ? params.actual
      : typeof params.target === 'string'
        ? resolveVariablePath(params.target, context.variables).value
        : params.target;
  const expected = params.expected;

  let passed = true;
  let message = `Inline assertion '${step.action}' passed`;

  switch (step.action) {
    case 'assert.equals':
    case 'assert.eq':
      passed = JSON.stringify(actual) === JSON.stringify(expected) || String(actual) === String(expected);
      if (!passed) message = `Expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`;
      break;
    case 'assert.notEquals':
    case 'assert.neq':
      passed = JSON.stringify(actual) !== JSON.stringify(expected);
      if (!passed) message = `Expected value not to equal ${JSON.stringify(expected)}`;
      break;
    case 'assert.contains':
      passed =
        typeof actual === 'string'
          ? actual.includes(String(expected ?? ''))
          : Array.isArray(actual)
            ? actual.includes(expected)
            : false;
      if (!passed) message = `Expected ${JSON.stringify(actual)} to contain ${JSON.stringify(expected)}`;
      break;
    case 'assert.gt':
      passed = Number(actual) > Number(expected);
      if (!passed) message = `Expected ${actual} > ${expected}`;
      break;
    case 'assert.gte':
      passed = Number(actual) >= Number(expected);
      if (!passed) message = `Expected ${actual} >= ${expected}`;
      break;
    case 'assert.lt':
      passed = Number(actual) < Number(expected);
      if (!passed) message = `Expected ${actual} < ${expected}`;
      break;
    case 'assert.lte':
      passed = Number(actual) <= Number(expected);
      if (!passed) message = `Expected ${actual} <= ${expected}`;
      break;
    case 'assert.notEmpty':
      passed =
        actual !== null &&
        actual !== undefined &&
        (typeof actual === 'string'
          ? actual.length > 0
          : Array.isArray(actual)
            ? actual.length > 0
            : typeof actual === 'object'
              ? Object.keys(actual).length > 0
              : true);
      if (!passed) message = 'Expected value to be non-empty';
      break;
    case 'assert.truthy':
    default:
      passed = Boolean(actual);
      if (!passed) message = `Expected truthy value, got ${JSON.stringify(actual)}`;
      break;
  }

  return {
    stepId: step.id,
    action: step.action,
    runner: 'core-orchestrator',
    verdict: passed ? 'PASSED' : 'FAILED',
    startedAt: startedAt.toISOString(),
    finishedAt: new Date().toISOString(),
    durationMs: Date.now() - startMs,
    output: { actual, expected, passed, message },
    error: passed ? undefined : { message, code: 'ASSERTION_FAILED' },
  };
}

/**
 * Selects the appropriate runner adapter for `step`, disambiguating
 * `actor.login` between UI-mode (`BrowserRunner`) and headless API-mode
 * (`ApiRunner`).
 */
function resolveRunnerForStep(
  step: CompiledStep,
  registry: RunnerRegistry
): RunnerAdapter | undefined {
  if (step.action === 'actor.login') {
    const mode = String(step.params?.mode ?? '').toLowerCase();
    const isBrowserMode =
      mode === 'browser' ||
      mode === 'ui' ||
      Boolean(step.params?.usernameSelector || step.params?.phoneSelector);
    if (isBrowserMode) {
      return registry.list().find((r) => r.kind === 'browser');
    }
    return registry.list().find((r) => r.kind === 'api') ?? registry.resolve(step.action);
  }
  return registry.resolve(step.action);
}

/**
 * Executes a `CompiledExecutionPlan` end-to-end across all matching runners.
 *
 * Execution invariants:
 * - Verifies SHA-256 `frozenExpectationHash` BEFORE running step #1.
 * - Enforces budget ceilings (`maxSteps`, `maxDurationMs`, `maxRequests`) before each step.
 * - Retries failed steps up to `step.retries` with a brief settle delay and
 *   records exact `retriesUsed` so `TestOracleEngine` can diagnose genuine flakiness.
 * - Guarantees execution of DSL `cleanup` steps and every used runner's
 *   `cleanup()` hook (closing Playwright browsers, exporting traces, clearing snapshots).
 */
export async function executeCompiledPlan(
  plan: CompiledExecutionPlan,
  options: ExecuteCompiledPlanOptions = {}
): Promise<PlanExecutionResult> {
  // Mandatory pre-execution SHA-256 frozen-expectation integrity guard
  assertFrozenExpectationsIntact(plan);

  const startedAt = new Date();
  const startMs = Date.now();
  const runId = options.runId ?? `run_${randomUUID().slice(0, 12)}`;
  const executionId = options.executionId ?? `exec_${randomUUID().slice(0, 12)}`;
  const projectId =
    options.projectId ?? options.targetProfile?.project.slug ?? 'default-project';

  const registry =
    options.registry ??
    createDefaultRunnerRegistry({
      evidenceStore: options.evidenceStore,
      policyEngine: options.policyEngine,
    });

  const webEp = options.targetProfile?.endpoints.find((e) => e.kind === 'web');
  const apiEp = options.targetProfile?.endpoints.find((e) => e.kind === 'api');
  const profileEnv = options.targetProfile?.environments[0];

  const evidenceCollector = options.evidenceStore
    ? new PersistentEvidenceCollector({
        store: options.evidenceStore,
        projectId,
        testRunId: runId,
        testExecutionId: executionId,
      })
    : undefined;

  const context = createExecutionContext({
    runId,
    executionId,
    projectId,
    testCaseId: options.testCaseId ?? plan.dslId,
    plan,
    environment: {
      name: options.environment?.name ?? profileEnv?.name ?? 'default',
      baseUrl:
        options.environment?.baseUrl ??
        profileEnv?.baseUrl ??
        webEp?.baseUrl,
      apiBaseUrl:
        options.environment?.apiBaseUrl ??
        profileEnv?.apiBaseUrl ??
        apiEp?.baseUrl ??
        webEp?.baseUrl,
      readOnly: options.environment?.readOnly ?? profileEnv?.readOnly ?? false,
      headers: {
        ...(profileEnv?.headers ?? {}),
        ...(options.environment?.headers ?? {}),
      },
      variables: {
        ...(profileEnv?.variables ?? {}),
        ...(options.environment?.variables ?? {}),
      },
    },
    initialVariables: options.initialVariables,
    actors: options.actors,
    evidence: evidenceCollector,
    abortSignal: options.abortSignal,
    metadata: {
      ...(options.targetProfile ? { targetProfile: options.targetProfile } : {}),
    },
  });

  const emit = async (
    eventType: ExecutionLifecycleEvent['eventType'],
    source: string,
    level: ExecutionLifecycleEvent['level'],
    message: string,
    payload?: Record<string, unknown>
  ) => {
    if (!options.onEvent) return;
    await options.onEvent({
      eventType,
      source,
      level,
      message,
      payload,
      timestamp: new Date().toISOString(),
    });
  };

  // Track every runner touched so `finally` invokes cleanup() even on mid-plan failures
  const usedRunners = new Set<RunnerAdapter>();

  const runSingleStep = async (
    step: CompiledStep,
    ctx: ExecutionContext
  ): Promise<StepExecutionResult> => {
    const budgetCheck = ctx.budget.isWithinBudget();
    if (!budgetCheck.ok) {
      return {
        stepId: step.id,
        action: step.action,
        runner: 'core-orchestrator',
        verdict: 'BLOCKED',
        startedAt: new Date().toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: 0,
        error: {
          message: budgetCheck.reason ?? 'Execution budget exceeded',
          code: 'BUDGET_EXCEEDED',
        },
      };
    }

    if (step.when && !evaluateConditionExpr(step.when, ctx)) {
      await emit(
        'STEP_SKIPPED',
        'core-orchestrator',
        'INFO',
        `Step '${step.id}' skipped because condition '${step.when}' evaluated to false`,
        { stepId: step.id, action: step.action }
      );
      return {
        stepId: step.id,
        action: step.action,
        runner: 'core-orchestrator',
        verdict: 'PASSED',
        startedAt: new Date().toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: 0,
        output: { skipped: true },
      };
    }

    ctx.budget.stepsExecuted += 1;
    await emit(
      'STEP_STARTED',
      step.runnerType,
      'INFO',
      `Executing step '${step.id}' (${step.action})`,
      { stepId: step.id, action: step.action }
    );

    // Control flow: deterministic bounded `repeat` loop
    if (step.action === 'repeat' && step.nestedSteps) {
      const repStart = Date.now();
      const times = step.times ?? 1;
      const nestedResults: StepExecutionResult[] = [];
      let failed = false;
      for (let i = 0; i < times; i += 1) {
        if (step.as) ctx.setVar(step.as, i);
        for (const sub of step.nestedSteps) {
          const r = await runSingleStep(sub, ctx);
          nestedResults.push(r);
          if (r.verdict !== 'PASSED' && !sub.continueOnError) {
            failed = true;
            break;
          }
        }
        if (failed) break;
        if (step.intervalMs && i + 1 < times) {
          await new Promise((resolve) => setTimeout(resolve, step.intervalMs));
        }
      }
      const res: StepExecutionResult = {
        stepId: step.id,
        action: step.action,
        runner: 'core-orchestrator',
        verdict: failed ? 'FAILED' : 'PASSED',
        startedAt: new Date(repStart).toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - repStart,
        nestedResults,
      };
      await emit(
        failed ? 'STEP_FAILED' : 'STEP_COMPLETED',
        'core-orchestrator',
        failed ? 'ERROR' : 'INFO',
        `Repeat step '${step.id}' finished (${times} iterations)`,
        { stepId: step.id, verdict: res.verdict }
      );
      return res;
    }

    // Control flow: bounded polling `wait.until` condition
    if (step.action === 'wait.until') {
      const waitStart = Date.now();
      const condition = String(step.condition ?? step.params?.condition ?? 'true');
      const pollMs = step.pollIntervalMs ?? 200;
      const timeoutMs = step.timeoutMs ?? 5_000;
      let satisfied = false;
      while (Date.now() - waitStart <= timeoutMs) {
        if (evaluateConditionExpr(condition, ctx)) {
          satisfied = true;
          break;
        }
        await new Promise((resolve) => setTimeout(resolve, pollMs));
      }
      return {
        stepId: step.id,
        action: step.action,
        runner: 'core-orchestrator',
        verdict: satisfied ? 'PASSED' : 'FAILED',
        startedAt: new Date(waitStart).toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - waitStart,
        output: { condition, satisfied },
        error: satisfied
          ? undefined
          : {
              message: `wait.until timed out after ${timeoutMs}ms waiting for '${condition}'`,
              code: 'WAIT_TIMEOUT',
            },
      };
    }

    // Fixture inline materialization step
    if (step.action.startsWith('fixture.')) {
      const fStart = Date.now();
      const params = interpolateTemplate(step.params ?? {}, ctx.variables);
      if (step.saveAs) {
        ctx.setVar(step.saveAs, params);
      }
      return {
        stepId: step.id,
        action: step.action,
        runner: 'core-orchestrator',
        verdict: 'PASSED',
        startedAt: new Date(fStart).toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - fStart,
        output: params,
      };
    }

    // Resolve registered runner adapter
    const runner = resolveRunnerForStep(step, registry);

    // Wire nested step executor callback into ConcurrencyRunner for `parallel` branches
    if (runner instanceof ConcurrencyRunner) {
      runner.setStepExecutor(runSingleStep);
    }

    if (!runner) {
      if (step.action.startsWith('assert.')) {
        const inlineRes = await executeInlineAssertStep(step, ctx);
        await emit(
          inlineRes.verdict === 'PASSED' ? 'STEP_COMPLETED' : 'STEP_FAILED',
          'core-orchestrator',
          inlineRes.verdict === 'PASSED' ? 'INFO' : 'ERROR',
          `Assertion step '${step.id}' -> ${inlineRes.verdict}`,
          { stepId: step.id, verdict: inlineRes.verdict }
        );
        return inlineRes;
      }

      return {
        stepId: step.id,
        action: step.action,
        runner: 'core-orchestrator',
        verdict: 'BLOCKED',
        startedAt: new Date().toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: 0,
        error: {
          message: `No registered runner can handle action '${step.action}'`,
          code: 'RUNNER_NOT_FOUND',
        },
      };
    }

    usedRunners.add(runner);
    const maxAttempts = Math.max(1, (step.retries ?? 0) + 1);
    let lastResult!: StepExecutionResult;

    // Retry transient step failures up to `step.retries`, tracking exact `retriesUsed`
    // so TestOracleEngine flags genuinely flaky steps without masking instability
    for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
      lastResult = await runner.executeStep(step, ctx);
      lastResult.retriesUsed = attempt - 1;
      if (lastResult.verdict === 'PASSED' || lastResult.verdict === 'BLOCKED') {
        break;
      }
      if (attempt < maxAttempts) {
        await new Promise((resolve) => setTimeout(resolve, 250));
      }
    }

    await emit(
      lastResult.verdict === 'PASSED' ? 'STEP_COMPLETED' : 'STEP_FAILED',
      runner.name,
      lastResult.verdict === 'PASSED' ? 'INFO' : 'ERROR',
      `Step '${step.id}' (${step.action}) finished with ${lastResult.verdict} (${lastResult.durationMs}ms)`,
      {
        stepId: step.id,
        action: step.action,
        verdict: lastResult.verdict,
        durationMs: lastResult.durationMs,
        retriesUsed: lastResult.retriesUsed ?? 0,
        error: lastResult.error?.message,
      }
    );

    return lastResult;
  };

  const stepResults: StepExecutionResult[] = [];
  const cleanupResults: StepExecutionResult[] = [];

  await emit('PLAN_STARTED', 'runner-suite', 'INFO', `Starting execution of plan '${plan.name}'`, {
    planId: plan.planId,
    dslId: plan.dslId,
    stepCount: plan.steps.length,
    frozenExpectationHash: plan.frozenExpectationHash,
  });

  try {
    for (const step of plan.steps) {
      const res = await runSingleStep(step, context);
      stepResults.push(res);
      if (res.verdict !== 'PASSED' && !step.continueOnError) {
        break;
      }
    }
  } finally {
    // Always execute explicit DSL cleanup steps and runner teardown hooks
    if (plan.cleanup.length > 0) {
      await emit('CLEANUP_STARTED', 'runner-suite', 'INFO', `Running ${plan.cleanup.length} cleanup step(s)`);
      for (const cStep of plan.cleanup) {
        const res = await runSingleStep(cStep, context);
        cleanupResults.push(res);
      }
    }

    for (const runner of usedRunners) {
      if (runner.cleanup) {
        await runner.cleanup(context).catch(() => undefined);
      }
    }
  }

  // Aggregate raw step execution verdict (highest severity wins)
  let verdict: TestVerdict = 'PASSED';
  if (stepResults.some((r) => r.verdict === 'INFRA_ERROR')) {
    verdict = 'INFRA_ERROR';
  } else if (stepResults.some((r) => r.verdict === 'BLOCKED')) {
    verdict = 'BLOCKED';
  } else if (stepResults.some((r) => r.verdict === 'FAILED')) {
    verdict = 'FAILED';
  } else if (stepResults.length === 0) {
    verdict = 'INCONCLUSIVE';
  }

  const finishedAt = new Date();
  const result: PlanExecutionResult = {
    planId: plan.planId,
    verdict,
    startedAt: startedAt.toISOString(),
    finishedAt: finishedAt.toISOString(),
    durationMs: Date.now() - startMs,
    stepResults,
    cleanupResults,
    evidence: context.evidence.list(),
    variables: context.getVariablesObject(),
  };

  await emit(
    'PLAN_COMPLETED',
    'runner-suite',
    verdict === 'PASSED' ? 'INFO' : 'ERROR',
    `Plan '${plan.name}' completed with verdict ${verdict} in ${result.durationMs}ms`,
    { planId: plan.planId, verdict, durationMs: result.durationMs }
  );

  return result;
}

/** Canonical workspace package identifier. */
export const PACKAGE_NAME = '@aqa/runners' as const;

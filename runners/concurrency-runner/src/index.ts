/**
 * @module @aqa/concurrency-runner
 *
 * Barrier-synchronized concurrency and race-condition testing runner.
 *
 * Core mechanisms:
 * 1. **N-Party Synchronization Barrier (`createBarrier`)**: Holds all N
 *    concurrent workers until every participant has initialized and arrived,
 *    releasing all HTTP requests or nested DSL branches on the exact same
 *    event-loop tick to maximize race-window overlap.
 * 2. **Duplicate-Write & Deadlock Detection**: Tracks HTTP 2xx vs `409/423/429`
 *    conflict counts, inspects response bodies for SQL deadlock/lock-wait
 *    signatures, and flags idempotency races whenever `succeededCount > expectMaxSucceeded`.
 * 3. **Nested DSL `parallel` Branches**: Integrates with `executeCompiledPlan`
 *    via `setStepExecutor` so arbitrary multi-step DSL workflows can execute
 *    synchronously in parallel waves.
 */
import { request as undiciRequest } from 'undici';
import type { CompiledStep } from '@aqa/dsl-compiler';
import { redactHeadersAndSecrets } from '@aqa/evidence-sdk';
import {
  interpolateTemplate,
  matchActionPattern,
  type ExecutionContext,
  type RunnerAdapter,
  type StepExecutionResult,
} from '@aqa/runner-sdk';

/** Callback injected by `@aqa/runners` to run child steps inside `parallel` branches. */
export type NestedStepExecutor = (
  step: CompiledStep,
  context: ExecutionContext
) => Promise<StepExecutionResult>;

/** Configuration options for `ConcurrencyRunner`. */
export interface ConcurrencyRunnerOptions {
  /** Optional nested step executor callback for DSL `parallel` blocks. */
  stepExecutor?: NestedStepExecutor;
}

/**
 * Aggregated telemetry returned by `ConcurrencyRunner.runConcurrentHttpWave`.
 */
export interface ConcurrentWaveResult {
  /** Number of simultaneous workers released at the barrier. */
  waveSize: number;
  /** Count of workers that received HTTP 2xx responses. */
  succeededCount: number;
  /** Count of workers rejected cleanly with optimistic-lock/rate-limit codes (`409`/`423`/`429`). */
  conflictCount: number;
  /** Count of workers that encountered HTTP 5xx server failures. */
  serverErrorCount: number;
  /** Count of transport errors or other 4xx errors. */
  otherErrorCount: number;
  /** Observed HTTP status code per worker (0 on transport error). */
  statusCodes: number[];
  /** Individual request latencies in milliseconds. */
  durationsMs: number[];
  /** `true` if any response body contained database deadlock or serialization-failure signatures. */
  deadlockDetected: boolean;
  /** `true` when `succeededCount > expectMaxSucceeded` (idempotency/duplicate-write defect). */
  duplicateWriteSuspected: boolean;
  /** Per-worker detailed response snapshots. */
  responses: Array<{
    workerIndex: number;
    statusCode: number;
    durationMs: number;
    body?: unknown;
    error?: string;
  }>;
}

/**
 * Creates a one-shot N-party synchronization barrier promise so all concurrent
 * workers release their HTTP/step workloads on the exact same microtask tick.
 *
 * @param parties Total worker count that must arrive before the gate opens.
 * @returns Async arrival function awaiting barrier release.
 */
export function createBarrier(parties: number): () => Promise<void> {
  let arrived = 0;
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });

  return async () => {
    arrived += 1;
    if (arrived >= parties) {
      release();
    }
    await gate;
  };
}

/**
 * Runner adapter executing DSL `parallel` branch waves and direct
 * `concurrency.*` synchronized HTTP contention probes.
 */
export class ConcurrencyRunner implements RunnerAdapter {
  /** Unique runner adapter name. */
  public readonly name = 'concurrency-runner';
  /** Canonical runner category. */
  public readonly kind = 'concurrency' as const;
  /** Supported DSL action patterns. */
  public readonly supportedActions = [
    'parallel',
    'concurrency.*',
  ] as const;

  private stepExecutor?: NestedStepExecutor;

  constructor(options: ConcurrencyRunnerOptions = {}) {
    this.stepExecutor = options.stepExecutor;
  }

  /** Wires the parent orchestrator's `runSingleStep` callback for nested parallel branches. */
  setStepExecutor(executor: NestedStepExecutor): void {
    this.stepExecutor = executor;
  }

  /** Returns `true` for `parallel` and `concurrency.*` actions. */
  canHandle(action: string): boolean {
    return this.supportedActions.some((pat) => matchActionPattern(pat, action));
  }

  /**
   * Fires `params.concurrency` identical HTTP requests behind a synchronization
   * barrier and evaluates 2xx/conflict/5xx counts, deadlocks, and duplicate writes.
   */
  async runConcurrentHttpWave(params: {
    url: string;
    method?: string;
    concurrency: number;
    headers?: Record<string, string>;
    body?: unknown;
    timeoutMs?: number;
    expectMaxSucceeded?: number;
  }): Promise<ConcurrentWaveResult> {
    const n = Math.max(1, params.concurrency);
    const barrier = createBarrier(n);
    const method = (params.method ?? 'POST').toUpperCase() as
      | 'GET'
      | 'POST'
      | 'PUT'
      | 'PATCH'
      | 'DELETE';
    const timeoutMs = params.timeoutMs ?? 15_000;

    const tasks = Array.from({ length: n }, async (_, workerIndex) => {
      // Wait for all N coroutines to be scheduled before releasing network I/O simultaneously
      await barrier();
      const started = Date.now();
      try {
        const reqHeaders: Record<string, string> = { ...(params.headers ?? {}) };
        let bodyStr: string | undefined;
        if (params.body !== undefined && method !== 'GET') {
          bodyStr =
            typeof params.body === 'string'
              ? params.body
              : JSON.stringify(params.body);
          if (!Object.keys(reqHeaders).some((k) => k.toLowerCase() === 'content-type')) {
            reqHeaders['content-type'] = 'application/json';
          }
        }
        const res = await undiciRequest(params.url, {
          method,
          headers: reqHeaders,
          body: bodyStr,
          headersTimeout: timeoutMs,
          bodyTimeout: timeoutMs,
        });
        const text = await res.body.text();
        let parsed: unknown = text;
        try {
          parsed = JSON.parse(text);
        } catch {
          // Retain raw text body for non-JSON responses
        }
        return {
          workerIndex,
          statusCode: res.statusCode,
          durationMs: Date.now() - started,
          body: parsed,
        };
      } catch (err) {
        return {
          workerIndex,
          statusCode: 0,
          durationMs: Date.now() - started,
          error: err instanceof Error ? err.message : String(err),
        };
      }
    });

    const responses = await Promise.all(tasks);
    const statusCodes = responses.map((r) => r.statusCode);
    const durationsMs = responses.map((r) => r.durationMs);
    const succeededCount = responses.filter(
      (r) => r.statusCode >= 200 && r.statusCode < 300
    ).length;
    const conflictCount = responses.filter(
      (r) => r.statusCode === 409 || r.statusCode === 423 || r.statusCode === 429
    ).length;
    const serverErrorCount = responses.filter((r) => r.statusCode >= 500).length;
    const otherErrorCount = responses.filter(
      (r) =>
        r.statusCode === 0 ||
        (r.statusCode >= 400 &&
          r.statusCode < 500 &&
          r.statusCode !== 409 &&
          r.statusCode !== 423 &&
          r.statusCode !== 429)
    ).length;

    // Scan response bodies for MySQL/PostgreSQL deadlock or optimistic-lock error messages
    const deadlockDetected = responses.some((r) => {
      const txt = typeof r.body === 'string' ? r.body : JSON.stringify(r.body ?? '');
      return /deadlock|lock wait timeout|serialization failure|concurrent update/i.test(
        txt
      );
    });

    const duplicateWriteSuspected =
      params.expectMaxSucceeded !== undefined &&
      succeededCount > params.expectMaxSucceeded;

    return {
      waveSize: n,
      succeededCount,
      conflictCount,
      serverErrorCount,
      otherErrorCount,
      statusCodes,
      durationsMs,
      deadlockDetected,
      duplicateWriteSuspected,
      responses,
    };
  }

  /**
   * Executes either a nested DSL `parallel` branch group (Case 1) or a direct
   * barrier-synchronized HTTP wave (Case 2), capping concurrency to the plan's
   * `budget.maxConcurrency` ceiling.
   */
  async executeStep(
    step: CompiledStep,
    context: ExecutionContext
  ): Promise<StepExecutionResult> {
    const startedAt = new Date();
    const startMs = Date.now();
    const params = interpolateTemplate(step.params ?? {}, context.variables);

    try {
      // Case 1: DSL `parallel` step containing explicit branches or nestedSteps
      if (
        step.action === 'parallel' &&
        this.stepExecutor &&
        ((step.branches && step.branches.length > 0) ||
          (step.nestedSteps && step.nestedSteps.length > 0))
      ) {
        const branches: CompiledStep[][] =
          step.branches && step.branches.length > 0
            ? step.branches
            : (step.nestedSteps ?? []).map((s) => [s]);

        const barrier = createBarrier(branches.length);
        const executor = this.stepExecutor;

        const branchOutputs = await Promise.all(
          branches.map(async (branchSteps) => {
            await barrier();
            const results: StepExecutionResult[] = [];
            for (const subStep of branchSteps) {
              const res = await executor(subStep, context);
              results.push(res);
              if (res.verdict !== 'PASSED' && !subStep.continueOnError) {
                break;
              }
            }
            return results;
          })
        );

        const flattened = branchOutputs.flat();
        const failed = flattened.filter((r) => r.verdict !== 'PASSED');
        const expectMaxSucceeded =
          typeof params.expectMaxSucceeded === 'number'
            ? params.expectMaxSucceeded
            : undefined;
        const succeededBranches = branchOutputs.filter((br) =>
          br.every((r) => r.verdict === 'PASSED')
        ).length;

        const duplicateViolation =
          expectMaxSucceeded !== undefined &&
          succeededBranches > expectMaxSucceeded;

        const verdict: StepExecutionResult['verdict'] =
          duplicateViolation || (failed.length > 0 && expectMaxSucceeded === undefined)
            ? 'FAILED'
            : 'PASSED';

        const output = {
          branchCount: branches.length,
          succeededBranches,
          failedSteps: failed.length,
          duplicateViolation,
        };
        if (step.saveAs) {
          context.setVar(step.saveAs, output);
        }

        return {
          stepId: step.id,
          action: step.action,
          runner: this.name,
          verdict,
          startedAt: startedAt.toISOString(),
          finishedAt: new Date().toISOString(),
          durationMs: Date.now() - startMs,
          output,
          nestedResults: flattened,
          error: duplicateViolation
            ? {
                message: `Concurrent duplicate-write race detected: ${succeededBranches} branches succeeded (max allowed: ${expectMaxSucceeded})`,
                code: 'CONCURRENCY_DUPLICATE_WRITE',
              }
            : verdict === 'FAILED'
              ? {
                  message: `${failed.length} parallel step(s) failed`,
                  code: 'PARALLEL_BRANCH_FAILED',
                }
              : undefined,
        };
      }

      // Case 2: Direct HTTP wave concurrency test
      const rawUrl = String(params.url ?? params.endpoint ?? '');
      if (!rawUrl) {
        throw new Error(
          `Concurrency step '${step.id}' requires either parallel branches or params.url`
        );
      }

      const baseUrl = context.environment.apiBaseUrl ?? context.environment.baseUrl;
      const fullUrl = /^https?:\/\//i.test(rawUrl)
        ? rawUrl
        : baseUrl
          ? `${baseUrl.replace(/\/$/, '')}/${rawUrl.replace(/^\//, '')}`
          : rawUrl;

      const actor = context.getActor(step.actor);
      // Enforce plan-level concurrency ceiling so runaway waves cannot DoS target environments
      const concurrency = Math.min(
        typeof params.concurrency === 'number'
          ? params.concurrency
          : step.maxConcurrency ?? 5,
        context.plan.budget.maxConcurrency
      );

      context.budget.requestsMade += concurrency;
      const wave = await this.runConcurrentHttpWave({
        url: fullUrl,
        method: params.method ? String(params.method) : 'POST',
        concurrency,
        headers: {
          ...context.environment.headers,
          ...(actor?.headers ?? {}),
          ...(typeof params.headers === 'object' && params.headers !== null
            ? (params.headers as Record<string, string>)
            : {}),
        },
        body: params.body,
        timeoutMs: step.timeoutMs ?? 15_000,
        expectMaxSucceeded:
          typeof params.expectMaxSucceeded === 'number'
            ? params.expectMaxSucceeded
            : undefined,
      });

      await context.evidence.record({
        stepId: step.id,
        kind: 'API_TRACE',
        mimeType: 'application/json',
        summary: `Concurrent wave (${wave.waveSize}x) ${fullUrl}: 2xx=${wave.succeededCount}, 409/429=${wave.conflictCount}, 5xx=${wave.serverErrorCount}`,
        content: redactHeadersAndSecrets(wave),
      });

      if (step.saveAs) {
        context.setVar(step.saveAs, wave);
      }

      const failed =
        wave.serverErrorCount > 0 ||
        wave.deadlockDetected ||
        wave.duplicateWriteSuspected;

      return {
        stepId: step.id,
        action: step.action,
        runner: this.name,
        verdict: failed ? 'FAILED' : 'PASSED',
        startedAt: startedAt.toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - startMs,
        output: wave,
        error: failed
          ? {
              message: wave.duplicateWriteSuspected
                ? `Duplicate write race: ${wave.succeededCount} concurrent requests succeeded`
                : wave.deadlockDetected
                  ? 'Database deadlock detected under concurrent load'
                  : `${wave.serverErrorCount} server 5xx error(s) under concurrent wave`,
              code: 'CONCURRENCY_RACE_DEFECT',
            }
          : undefined,
      };
    } catch (err) {
      return {
        stepId: step.id,
        action: step.action,
        runner: this.name,
        verdict: 'FAILED',
        startedAt: startedAt.toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - startMs,
        error: {
          message: err instanceof Error ? err.message : String(err),
          code: 'CONCURRENCY_RUNNER_ERROR',
        },
      };
    }
  }
}

/** Canonical workspace package identifier. */
export const PACKAGE_NAME = '@aqa/concurrency-runner' as const;

import { createHash } from 'node:crypto';
import { prisma, type Prisma } from '@aqa/database';
import Redis from 'ioredis';

/**
 * Exponential backoff & non-retryable exception policy modeled after Temporal's
 * Activity RetryPolicy so deterministic security/policy violations fail fast.
 */
export interface TemporalRetryPolicy {
  initialIntervalMs: number;
  backoffCoefficient: number;
  maximumIntervalMs: number;
  maximumAttempts: number;
  nonRetryableErrorTypes: string[];
}

/**
 * Default retry policy for durable AQA activities.
 * Security invariants (`FrozenExpectationViolationError`, `ReadOnlySqlViolationError`,
 * `AgentPermissionError`, `TokenBudgetExceededError`) are NEVER retried.
 */
export const DEFAULT_TEMPORAL_RETRY_POLICY: TemporalRetryPolicy = {
  initialIntervalMs: 1_000,
  backoffCoefficient: 2.0,
  maximumIntervalMs: 30_000,
  maximumAttempts: 3,
  nonRetryableErrorTypes: [
    'FrozenExpectationViolationError',
    'ReadOnlySqlViolationError',
    'AgentPermissionError',
    'TokenBudgetExceededError',
  ],
};

/**
 * Resource guardrails bounding wall-clock duration, executed steps, LLM token
 * consumption, and retry count for a single autonomous QA workflow.
 */
export interface WorkflowBudgetConfig {
  maxDurationMs?: number;
  maxSteps?: number;
  maxTokens?: number;
  maxRetries?: number;
}

/**
 * Structured durable checkpoint emitted at workflow stage boundaries and
 * persisted into `ExecutionEvent` for post-mortem recovery and auditing.
 */
export interface DurableCheckpoint {
  workflowId: string;
  runId: string;
  stage: string;
  status: 'STARTED' | 'COMPLETED' | 'FAILED';
  payload?: Record<string, unknown>;
  timestamp: string;
}

/** Canonical Temporal task queue subscribed by `@aqa/workflow-worker`. */
export const AQA_WORKFLOW_TASK_QUEUE = 'aqa-autonomous-qa-queue' as const;

/** Canonical registry of all 7 durable workflow names exported by the worker. */
export const TEMPORAL_WORKFLOW_NAMES = {
  INIT_PROJECT: 'aqaInitProjectWorkflow',
  FULL_ANALYSIS: 'aqaFullAnalysisWorkflow',
  TEST_SUITE: 'aqaTestSuiteWorkflow',
  DEEP_EXPLORATION: 'aqaDeepExplorationWorkflow',
  MUTATION_EVAL: 'aqaMutationSelfEvalWorkflow',
  RELEASE_CHECK: 'aqaReleaseCheckWorkflow',
  NATURAL_LANGUAGE_TASK: 'aqaNaturalLanguageTaskWorkflow',
} as const;

/**
 * Computes a deterministic SHA-256 idempotency key from `(workflowName, projectId, input)`
 * so duplicate webhook or CLI retries do not launch conflicting concurrent runs.
 */
export function computeIdempotencyKey(
  workflowName: string,
  projectId: string,
  input: unknown
): string {
  const digest = createHash('sha256')
    .update(`${workflowName}:${projectId}:${JSON.stringify(input ?? {})}`)
    .digest('hex')
    .slice(0, 20);
  return `${workflowName}:${projectId}:${digest}`;
}

/**
 * Executes an async activity with bounded exponential backoff, immediately
 * short-circuiting any error listed in `policy.nonRetryableErrorTypes`.
 */
export async function withRetry<T>(
  operationName: string,
  fn: (attempt: number) => Promise<T>,
  policy: TemporalRetryPolicy = DEFAULT_TEMPORAL_RETRY_POLICY
): Promise<T> {
  let lastError: unknown;
  for (let attempt = 1; attempt <= policy.maximumAttempts; attempt += 1) {
    try {
      return await fn(attempt);
    } catch (error) {
      lastError = error;
      const errName = error instanceof Error ? error.name : '';
      if (
        policy.nonRetryableErrorTypes.includes(errName) ||
        attempt >= policy.maximumAttempts
      ) {
        throw error;
      }
      const delayMs = Math.min(
        policy.maximumIntervalMs,
        Math.round(policy.initialIntervalMs * Math.pow(policy.backoffCoefficient, attempt - 1))
      );
      // Cap in-process backoff sleep at 2s so CLI/API callers remain responsive
      await new Promise((resolve) => setTimeout(resolve, Math.min(delayMs, 2000)));
    }
  }
  throw new Error(
    `Activity '${operationName}' failed after ${policy.maximumAttempts} attempts: ${
      lastError instanceof Error ? lastError.message : String(lastError)
    }`
  );
}

/**
 * PostgreSQL + Redis durability adapter backing idempotency locking, stage
 * checkpointing, and real-time SSE fan-out for `AqaPipelineOrchestrator`.
 *
 * Gracefully degrades when Redis is unreachable: Postgres remains the durable
 * source of truth for events and checkpoints.
 */
export class DurableExecutionStore {
  private redis: Redis | null = null;
  private readonly redisUrl: string;

  constructor(redisUrl: string = process.env.REDIS_URL ?? 'redis://127.0.0.1:6388') {
    this.redisUrl = redisUrl;
  }

  /** Lazily initializes an ioredis client with non-blocking single-attempt connect. */
  private getRedis(): Redis | null {
    if (!this.redis) {
      try {
        this.redis = new Redis(this.redisUrl, {
          lazyConnect: true,
          maxRetriesPerRequest: 1,
          enableReadyCheck: false,
          retryStrategy: () => null,
        });
        this.redis.on('error', () => undefined);
      } catch {
        this.redis = null;
      }
    }
    return this.redis;
  }

  /**
   * Attempts to acquire an atomic Redis `SET ... NX EX` idempotency lock.
   * Returns `{ acquired: false, existingRunId }` when another worker already owns the key.
   */
  public async acquireIdempotencyLock(
    key: string,
    runId: string,
    ttlSec = 1800
  ): Promise<{ acquired: boolean; existingRunId?: string }> {
    const redis = this.getRedis();
    if (!redis) return { acquired: true };
    try {
      if (redis.status === 'wait') {
        await redis.connect();
      }
      const ok = await redis.set(`aqa:wf:idem:${key}`, runId, 'EX', ttlSec, 'NX');
      if (ok === 'OK') return { acquired: true };
      const existing = await redis.get(`aqa:wf:idem:${key}`);
      return { acquired: false, existingRunId: existing ?? undefined };
    } catch {
      return { acquired: true };
    }
  }

  /**
   * Persists an `ExecutionEvent` in Postgres and publishes it on Redis channel
   * `aqa:run:<runId>` so Console Web SSE streams receive live progress updates.
   */
  public async recordEvent(params: {
    testRunId: string;
    testExecutionId?: string;
    eventType: string;
    source: string;
    level?: 'DEBUG' | 'INFO' | 'WARN' | 'ERROR';
    message: string;
    payload?: Record<string, unknown>;
  }) {
    const ev = await prisma.executionEvent.create({
      data: {
        testRunId: params.testRunId,
        testExecutionId: params.testExecutionId,
        eventType: params.eventType,
        source: params.source,
        level: params.level ?? 'INFO',
        message: params.message,
        payloadJson: (params.payload ?? {}) as Prisma.InputJsonValue,
      },
    });

    const redis = this.getRedis();
    if (redis) {
      try {
        if (redis.status === 'wait') {
          await redis.connect();
        }
        await redis.publish(
          `aqa:run:${params.testRunId}`,
          JSON.stringify({
            ...ev,
            timestamp: ev.timestamp.toISOString(),
          })
        );
      } catch {
        // Ignore Redis pubsub failures; Postgres event is persisted durably
      }
    }
    return ev;
  }

  /**
   * Records a workflow lifecycle checkpoint (`STARTED` | `COMPLETED` | `FAILED`).
   */
  public async saveCheckpoint(checkpoint: DurableCheckpoint): Promise<void> {
    await this.recordEvent({
      testRunId: checkpoint.runId,
      eventType: `CHECKPOINT_${checkpoint.status}`,
      source: 'workflow-worker',
      level: checkpoint.status === 'FAILED' ? 'ERROR' : 'INFO',
      message: `[${checkpoint.stage}] ${checkpoint.status}`,
      payload: {
        workflowId: checkpoint.workflowId,
        stage: checkpoint.stage,
        ...(checkpoint.payload ?? {}),
      },
    });
  }

  /** Cleanly tears down the underlying Redis socket on worker shutdown. */
  public async close(): Promise<void> {
    if (this.redis) {
      this.redis.disconnect();
      this.redis = null;
    }
  }
}

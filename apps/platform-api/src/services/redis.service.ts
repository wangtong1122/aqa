import { Injectable, OnModuleDestroy } from '@nestjs/common';
import { EventEmitter } from 'node:events';
import Redis from 'ioredis';

/**
 * Canonical SSE frame payload published across both in-process `EventEmitter`
 * and Redis Pub/Sub (`aqa:run:<runId>`) whenever a run emits an `ExecutionEvent`.
 */
export interface RunStreamEventPayload {
  id: string;
  testRunId: string;
  testExecutionId?: string | null;
  eventType: string;
  source: string;
  level: string;
  message: string;
  payloadJson?: unknown;
  timestamp: string;
}

/**
 * Resilient Redis client & Pub/Sub broker backing health checks, idempotency
 * locking, and live Server-Sent Events fan-out for `@aqa/platform-api`.
 *
 * Dual-delivery design: every run event emits synchronously on a local
 * `EventEmitter` AND publishes to Redis `aqa:run:<runId>` so single-node SSE
 * streams stay operational even if Redis experiences transient hiccups, while
 * multi-process workers (`workflow-worker`) fan out seamlessly through Redis.
 */
@Injectable()
export class RedisService implements OnModuleDestroy {
  private client: Redis | null = null;
  private subscriber: Redis | null = null;
  private readonly localEmitter = new EventEmitter();
  private readonly redisUrl: string;

  constructor() {
    this.redisUrl = process.env.REDIS_URL ?? 'redis://127.0.0.1:6388';
    // Raise listener ceiling to support many concurrent Console Web SSE tabs
    this.localEmitter.setMaxListeners(100);
  }

  /** Lazily creates the primary Redis command client with bounded reconnect backoff. */
  private getClient(): Redis {
    if (!this.client) {
      this.client = new Redis(this.redisUrl, {
        lazyConnect: true,
        maxRetriesPerRequest: 2,
        enableReadyCheck: false,
        retryStrategy: (times) => (times > 3 ? null : Math.min(times * 200, 1000)),
      });
      this.client.on('error', () => {
        // Swallow background reconnect noise; GET /api/v1/health reports live status
      });
    }
    return this.client;
  }

  /**
   * Executes a `PING` round-trip against `aqa-redis:6388` and returns status + latency.
   */
  public async ping(): Promise<{ ok: boolean; latencyMs: number; error?: string }> {
    const start = Date.now();
    try {
      const redis = this.getClient();
      if (redis.status === 'wait') {
        await redis.connect();
      }
      const res = await redis.ping();
      return {
        ok: res === 'PONG',
        latencyMs: Math.max(1, Date.now() - start),
      };
    } catch (error) {
      return {
        ok: false,
        latencyMs: Math.max(1, Date.now() - start),
        error: error instanceof Error ? error.message : String(error),
      };
    }
  }

  /**
   * Broadcasts an execution event both locally and over Redis Pub/Sub.
   */
  public async publishRunEvent(event: RunStreamEventPayload): Promise<void> {
    this.localEmitter.emit(`run:${event.testRunId}`, event);
    try {
      const redis = this.getClient();
      if (redis.status === 'wait') {
        await redis.connect();
      }
      await redis.publish(`aqa:run:${event.testRunId}`, JSON.stringify(event));
    } catch {
      // Local emitter still delivers SSE even if Redis Pub/Sub is momentarily unavailable
    }
  }

  /**
   * Subscribes an SSE response stream to live events for `runId` across both
   * the local emitter and a dedicated Redis Pub/Sub connection.
   * Returns a cleanup callback that MUST be invoked when the HTTP socket closes
   * to prevent leaked Redis subscriber sockets.
   */
  public subscribeRunEvents(
    runId: string,
    handler: (event: RunStreamEventPayload) => void
  ): () => void {
    const channel = `run:${runId}`;
    this.localEmitter.on(channel, handler);

    // Redis requires a dedicated connection in subscriber mode (cannot share command client)
    let sub: Redis | null = null;
    const redisChannel = `aqa:run:${runId}`;
    try {
      sub = new Redis(this.redisUrl, {
        lazyConnect: true,
        maxRetriesPerRequest: 1,
        retryStrategy: () => null,
      });
      sub.on('error', () => undefined);
      sub.on('message', (ch, msg) => {
        if (ch !== redisChannel) return;
        try {
          const parsed = JSON.parse(msg) as RunStreamEventPayload;
          handler(parsed);
        } catch {
          // Ignore malformed Pub/Sub frames rather than crashing the SSE connection
        }
      });
      void sub
        .connect()
        .then(() => sub?.subscribe(redisChannel))
        .catch(() => undefined);
    } catch {
      sub = null;
    }

    return () => {
      this.localEmitter.off(channel, handler);
      if (sub) {
        void sub.unsubscribe(redisChannel).catch(() => undefined);
        sub.disconnect();
      }
    };
  }

  /**
   * Atomically claims an idempotency key with TTL (`SET ... NX EX`).
   * Fails open (`true`) if Redis is offline so local runs remain usable.
   */
  public async setIdempotencyKey(key: string, value: string, ttlSec = 3600): Promise<boolean> {
    try {
      const redis = this.getClient();
      if (redis.status === 'wait') {
        await redis.connect();
      }
      const res = await redis.set(`aqa:idem:${key}`, value, 'EX', ttlSec, 'NX');
      return res === 'OK';
    } catch {
      return true;
    }
  }

  /**
   * Reads a previously claimed idempotency value, or `null` if absent/offline.
   */
  public async getIdempotencyValue(key: string): Promise<string | null> {
    try {
      const redis = this.getClient();
      if (redis.status === 'wait') {
        await redis.connect();
      }
      return await redis.get(`aqa:idem:${key}`);
    } catch {
      return null;
    }
  }

  /** NestJS lifecycle hook ensuring clean socket disconnect during graceful shutdown. */
  public async onModuleDestroy(): Promise<void> {
    if (this.client) {
      this.client.disconnect();
      this.client = null;
    }
    if (this.subscriber) {
      this.subscriber.disconnect();
      this.subscriber = null;
    }
  }
}

import { Controller, Get, Inject } from '@nestjs/common';
import { checkDatabaseHealth } from '@aqa/database';
import { createSuccessEnvelope } from '@aqa/shared-types';
import { RedisService } from '../services/redis.service';

/**
 * Infrastructure liveness & readiness probe served at `GET /api/v1/health`.
 * Used by `scripts/platform-ctl.sh`, `aqa status`, Docker/K8s probes, and
 * the Console Web top-bar connection indicator.
 */
@Controller('health')
export class HealthController {
  constructor(@Inject(RedisService) private readonly redisService: RedisService) {}

  /**
   * Probes PostgreSQL (`aqa-postgres:5438`) and Redis (`aqa-redis:6388`) in
   * parallel, returning `status: "ok"` only when both backing stores respond.
   */
  @Get()
  public async getHealth() {
    const [db, redis] = await Promise.all([
      checkDatabaseHealth(),
      this.redisService.ping(),
    ]);

    return createSuccessEnvelope({
      status: db.ok && redis.ok ? 'ok' : 'degraded',
      db: db.ok ? 'up' : 'down',
      redis: redis.ok ? 'up' : 'down',
      dbLatencyMs: db.latencyMs,
      redisLatencyMs: redis.latencyMs,
      timestamp: new Date().toISOString(),
    });
  }
}

import path from 'node:path';
import dotenv from 'dotenv';
import { PrismaClient } from '@prisma/client';

// Load monorepo root .env lazily when running standalone CLI / test scripts
// outside Docker or NestJS bootstrap so DATABASE_URL resolves consistently.
if (!process.env.DATABASE_URL) {
  dotenv.config({ path: path.resolve(__dirname, '../../../.env') });
}

/**
 * Global cache slot preventing hot-reload (ts-node / vitest / NestJS watch) from
 * spawning unbounded PrismaClient connection pools in development mode.
 */
const globalForPrisma = globalThis as unknown as {
  __aqaPrisma?: PrismaClient;
};

/**
 * Instantiates a fresh {@link PrismaClient}, optionally overriding the datasource URL
 * for isolated integration tests or read-only secondary replicas.
 */
export function createPrismaClient(databaseUrl?: string): PrismaClient {
  return new PrismaClient(
    databaseUrl
      ? {
          datasources: {
            db: { url: databaseUrl },
          },
        }
      : undefined
  );
}

/**
 * Shared singleton {@link PrismaClient} instance used across platform engines,
 * NestJS controllers, workflow activities, and CLI subcommands.
 */
export const prisma: PrismaClient =
  globalForPrisma.__aqaPrisma ?? createPrismaClient();

if (process.env.NODE_ENV !== 'production') {
  globalForPrisma.__aqaPrisma = prisma;
}

/**
 * Structured health-check payload returned by {@link checkDatabaseHealth}.
 */
export interface DatabaseHealthResult {
  /** `true` when PostgreSQL answered `SELECT 1` without error. */
  ok: boolean;
  /** Round-trip probe latency in milliseconds. */
  latencyMs: number;
  /** Whether the `pgvector` extension (`vector`) is installed in the target database. */
  pgvectorEnabled: boolean;
  /** Diagnostic error message when {@link ok} is `false`. */
  error?: string;
}

/**
 * Probes PostgreSQL connectivity (`SELECT 1`) and checks whether the `pgvector`
 * extension is active for Knowledge Graph vector search. Never throws; returns
 * `{ ok: false, error }` on failure so `/api/v1/health` and `aqa status` stay resilient.
 */
export async function checkDatabaseHealth(
  client: PrismaClient = prisma
): Promise<DatabaseHealthResult> {
  const startedAt = Date.now();
  try {
    await client.$queryRaw`SELECT 1`;
    let pgvectorEnabled = false;
    try {
      // pg_extension probe is isolated so restricted DB roles still report ok: true
      const extRows = await client.$queryRaw<Array<{ extname: string }>>`
        SELECT extname FROM pg_extension WHERE extname = 'vector'
      `;
      pgvectorEnabled = extRows.length > 0;
    } catch {
      pgvectorEnabled = false;
    }
    return {
      ok: true,
      latencyMs: Date.now() - startedAt,
      pgvectorEnabled,
    };
  } catch (err) {
    return {
      ok: false,
      latencyMs: Date.now() - startedAt,
      pgvectorEnabled: false,
      error: err instanceof Error ? err.message : String(err),
    };
  }
}

/**
 * Gracefully drains and closes the underlying Prisma connection pool.
 * Intended for CLI shutdown hooks and `vitest` `afterAll()` teardown blocks.
 */
export async function disconnectDatabase(
  client: PrismaClient = prisma
): Promise<void> {
  await client.$disconnect();
}

/**
 * `@aqa/database` — Prisma ORM client, PostgreSQL health probe, and generated schema types
 * backing all 30 Autonomous QA Platform persistence models (including manual historical
 * defect provenance, extensible security & corporate compliance auditing, and encrypted
 * database-backed ModelProviderConfig entries for live Model Gateway hot-reload).
 */
export * from '@prisma/client';
export {
  prisma,
  createPrismaClient,
  checkDatabaseHealth,
  disconnectDatabase,
  type DatabaseHealthResult,
} from './client';

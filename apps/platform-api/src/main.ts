import 'reflect-metadata';
import { config as loadEnv } from 'dotenv';
import { resolve } from 'node:path';
import { NestFactory } from '@nestjs/core';
import type { INestApplication } from '@nestjs/common';
import { AppModule } from './app.module';
import { ApiExceptionFilter } from './common/api-exception.filter';

// Load workspace environment variables from both cwd and monorepo root so
// `node apps/platform-api/dist/main.js` and `pnpm --filter @aqa/platform-api dev`
// share identical DATABASE_URL / REDIS_URL / AQA_API_PORT defaults.
loadEnv({ path: resolve(process.cwd(), '.env') });
loadEnv({ path: resolve(__dirname, '../../../.env') });

/**
 * Constructs and configures the NestJS HTTP application instance without
 * binding a TCP port. Exported separately from `bootstrap()` so integration
 * tests can bind ephemeral port `0` (`app.listen(0, '127.0.0.1')`).
 */
export async function createPlatformApp(): Promise<INestApplication> {
  const app = await NestFactory.create(AppModule, {
    logger: ['error', 'warn', 'log'],
  });

  // All Platform API routes live under `/api/v1` to match Vite proxy & OpenAPI spec
  app.setGlobalPrefix('api/v1');

  // Restrict default CORS origins to the isolated Console Web port (:4801)
  // while permitting operator-configured additions via AQA_CORS_ORIGINS.
  app.enableCors({
    origin: [
      'http://127.0.0.1:4801',
      'http://localhost:4801',
      ...(process.env.AQA_CORS_ORIGINS
        ? process.env.AQA_CORS_ORIGINS.split(',').map((s) => s.trim())
        : []),
    ],
    credentials: true,
    methods: ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'],
  });

  // Normalize all thrown HTTP/runtime errors into `{ success: false, error }` envelopes
  app.useGlobalFilters(new ApiExceptionFilter());

  return app;
}

/**
 * Boots the Platform API HTTP server on the configured host/port (default
 * `127.0.0.1:4800`, intentionally isolated from target SUT ports).
 */
export async function bootstrap(): Promise<INestApplication> {
  const app = await createPlatformApp();
  const host = process.env.AQA_API_HOST ?? '127.0.0.1';
  const port = Number.parseInt(process.env.AQA_API_PORT ?? '4800', 10);
  await app.listen(port, host);
  console.log(`[aqa-platform-api] Listening on http://${host}:${port}/api/v1`);
  return app;
}

if (require.main === module) {
  void bootstrap().catch((err) => {
    console.error('[aqa-platform-api] Fatal startup error:', err);
    process.exit(1);
  });
}

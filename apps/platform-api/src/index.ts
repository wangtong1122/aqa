/**
 * Public library exports for `@aqa/platform-api`, enabling programmatic
 * NestJS bootstrapping in integration tests and CLI utilities.
 */
export const PACKAGE_NAME = '@aqa/platform-api' as const;

export * from './app.module';
export * from './main';
export * from './common/api-exception.filter';
export * from './services/redis.service';
export * from './services/project-profile.service';
export * from './services/business-map.service';
export * from './services/cockpit.service';
export * from './services/pipeline.service';
export * from './services/report.service';
export * from './services/benchmark.service';
export * from './services/gateway-llm-client';
export * from './services/model-config.service';
export * from './services/security-compliance.service';
export * from './controllers/security-compliance.controller';
export * from './controllers/system.controller';

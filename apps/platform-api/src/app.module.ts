import 'reflect-metadata';
import { Module } from '@nestjs/common';
import { CockpitController } from './controllers/cockpit.controller';
import { CoverageEvolutionController } from './controllers/coverage-evolution.controller';
import { DefectsController } from './controllers/defects.controller';
import { DslController } from './controllers/dsl.controller';
import { HealthController } from './controllers/health.controller';
import { ProjectsController } from './controllers/projects.controller';
import { SecurityComplianceController } from './controllers/security-compliance.controller';
import { SystemController } from './controllers/system.controller';
import { TestAssetsController } from './controllers/test-assets.controller';
import { TestRunsController } from './controllers/test-runs.controller';
import { BenchmarkService } from './services/benchmark.service';
import { BusinessMapService } from './services/business-map.service';
import { CockpitService } from './services/cockpit.service';
import { ModelConfigService } from './services/model-config.service';
import { PipelineService } from './services/pipeline.service';
import { ProjectProfileService } from './services/project-profile.service';
import { RedisService } from './services/redis.service';
import { ReportService } from './services/report.service';
import { SecurityComplianceService } from './services/security-compliance.service';

/**
 * Root NestJS application module for `@aqa/platform-api`.
 *
 * Architectural composition:
 * - Wires all 10 REST/SSE controllers (Health, Cockpit, Projects, Test Assets,
 *   DSL, Test Runs, Defects & Historical Memory, Coverage/Evolution/Patterns,
 *   Security & Corporate Compliance, and System/OpenAPI Introspection).
 * - Registers all 9 domain services (including the AES-256-GCM persistent
 *   Model Configuration Center) into a single self-contained DI graph serving
 *   the 12-module Console Web UI (:4801) and CI/CLI integrations (:4800).
 * - Exports every service so integration test harnesses can resolve providers directly.
 */
@Module({
  controllers: [
    HealthController,
    CockpitController,
    ProjectsController,
    TestAssetsController,
    DslController,
    TestRunsController,
    DefectsController,
    CoverageEvolutionController,
    SecurityComplianceController,
    SystemController,
  ],
  providers: [
    RedisService,
    ProjectProfileService,
    BusinessMapService,
    CockpitService,
    PipelineService,
    ReportService,
    BenchmarkService,
    SecurityComplianceService,
    ModelConfigService,
  ],
  exports: [
    RedisService,
    ProjectProfileService,
    BusinessMapService,
    CockpitService,
    PipelineService,
    ReportService,
    BenchmarkService,
    SecurityComplianceService,
    ModelConfigService,
  ],
})
export class AppModule {}

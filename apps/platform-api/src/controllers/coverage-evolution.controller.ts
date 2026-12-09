import {
  BadRequestException,
  Body,
  Controller,
  Delete,
  Get,
  Inject,
  NotFoundException,
  Param,
  Patch,
  Post,
} from '@nestjs/common';
import { getCoverageDimensionCatalog } from '@aqa/coverage-core';
import { prisma } from '@aqa/database';
import {
  QualityEvolutionEngine,
  type UpdateDefectPatternPatch,
} from '@aqa/engine-evolution';
import {
  createSuccessEnvelope,
  type ApiEnvelope,
  type ManualDefectPatternInput,
} from '@aqa/shared-types';
import { ZodError } from 'zod';
import { BenchmarkService } from '../services/benchmark.service';
import { PipelineService } from '../services/pipeline.service';
import { ProjectProfileService } from '../services/project-profile.service';

/**
 * Exposes 14-dimension Coverage Analysis, Blind-Spot Auto-Fill, Quality
 * Evolution (Defect Patterns CRUD, Business Mutation Self-Eval, 10-Category
 * Seeded Benchmark), and Release Readiness Gate routes.
 */
@Controller()
export class CoverageEvolutionController {
  private readonly evolutionEngine = new QualityEvolutionEngine();

  constructor(
    @Inject(ProjectProfileService)
    private readonly projectService: ProjectProfileService,
    @Inject(PipelineService)
    private readonly pipelineService: PipelineService,
    @Inject(BenchmarkService)
    private readonly benchmarkService: BenchmarkService
  ) {}

  /**
   * Returns the latest 14-dimension coverage snapshot, chronological trend
   * history (up to 25 snapshots), and prioritized blind spots.
   */
  @Get('projects/:id/coverage')
  public async getCoverage(@Param('id') id: string): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const history = await prisma.coverageSnapshot.findMany({
      where: { projectId: project.id },
      orderBy: { createdAt: 'desc' },
      take: 25,
    });
    const latest = history[0] ?? null;
    const blindSpots = Array.isArray(latest?.blindSpotsJson)
      ? latest.blindSpotsJson
      : [];

    return createSuccessEnvelope({
      latest,
      history,
      blindSpots,
      dimensionCatalog: getCoverageDimensionCatalog(),
    });
  }

  /**
   * Generates and persists targeted Unified Test DSL cases for the project's
   * highest-priority coverage blind spots on demand.
   */
  @Post('projects/:id/coverage/fill-blind-spots')
  public async fillCoverageBlindSpots(
    @Param('id') id: string,
    @Body() body?: { maxCases?: number }
  ): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const result = await this.pipelineService.fillCoverageBlindSpots(project.id, body);
    return createSuccessEnvelope(result);
  }

  /**
   * Lists Quality Evolution artifacts: learned Defect Patterns, Business
   * Mutation runs, and 10-category Seeded Benchmark runs.
   */
  @Get('projects/:id/evolution')
  public async getEvolution(@Param('id') id: string): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const [defectPatterns, mutationRuns, benchmarkRuns] = await Promise.all([
      prisma.defectPattern.findMany({
        where: { projectId: project.id },
        orderBy: [{ occurrenceCount: 'desc' }, { updatedAt: 'desc' }],
      }),
      prisma.mutationRun.findMany({
        where: { projectId: project.id },
        orderBy: { createdAt: 'desc' },
        take: 20,
      }),
      prisma.benchmarkRun.findMany({
        where: { projectId: project.id },
        orderBy: { createdAt: 'desc' },
        take: 20,
      }),
    ]);

    return createSuccessEnvelope({
      defectPatterns,
      mutationRuns,
      benchmarkRuns,
    });
  }

  /**
   * Creates or upserts a custom recurrence-prevention `DefectPattern` (`source = 'MANUAL'`)
   * so human postmortem guardrails participate in classification and test generation.
   */
  @Post('projects/:id/defect-patterns')
  public async createDefectPattern(
    @Param('id') id: string,
    @Body() body?: ManualDefectPatternInput
  ): Promise<ApiEnvelope<unknown>> {
    if (!body || typeof body !== 'object') {
      throw new BadRequestException('DefectPattern request body is required');
    }
    const project = await this.projectService.resolveProject(id);
    try {
      const pattern = await this.evolutionEngine.createCustomDefectPattern(
        project.id,
        body
      );
      return createSuccessEnvelope(pattern);
    } catch (err) {
      if (err instanceof ZodError) {
        const msg = err.issues.map((i) => `${i.path.join('.') || 'body'}: ${i.message}`).join('; ');
        throw new BadRequestException(`Invalid defect pattern payload: ${msg}`);
      }
      throw new BadRequestException(err instanceof Error ? err.message : String(err));
    }
  }

  /**
   * Updates an existing `DefectPattern` (including toggling `enabled` or editing
   * `preventionRule`, `name`, `description`, `rootCauseTemplate`).
   */
  @Patch('defect-patterns/:patternId')
  public async updateDefectPattern(
    @Param('patternId') patternId: string,
    @Body() body?: UpdateDefectPatternPatch
  ): Promise<ApiEnvelope<unknown>> {
    if (!body || typeof body !== 'object') {
      throw new BadRequestException('DefectPattern patch body is required');
    }
    try {
      const updated = await this.evolutionEngine.updateDefectPattern(patternId, body);
      return createSuccessEnvelope(updated);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      if (/not found/i.test(msg)) {
        throw new NotFoundException(msg);
      }
      throw new BadRequestException(msg);
    }
  }

  /**
   * Deletes a custom `DefectPattern`; rejects deletion of built-in `CANONICAL`
   * patterns with HTTP 400 so canonical baselines remain protected.
   */
  @Delete('defect-patterns/:patternId')
  public async deleteDefectPattern(
    @Param('patternId') patternId: string
  ): Promise<ApiEnvelope<unknown>> {
    try {
      const result = await this.evolutionEngine.deleteDefectPattern(patternId);
      return createSuccessEnvelope(result);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      if (/not found/i.test(msg)) {
        throw new NotFoundException(msg);
      }
      throw new BadRequestException(msg);
    }
  }

  /**
   * Triggers business-semantic mutation self-evaluation and persists a new
   * `MutationRun` + updated coverage snapshot.
   */
  @Post('projects/:id/mutation-runs')
  public async triggerMutationRun(
    @Param('id') id: string,
    @Body() body?: { targetScope?: string }
  ): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const result = await this.pipelineService.runMutationSelfEval(
      project.id,
      body?.targetScope
    );
    return createSuccessEnvelope(result);
  }

  /**
   * Executes the 10-category Seeded-Defect Benchmark from `qaq/benchmark/` and
   * persists a `BenchmarkRun` record into PostgreSQL.
   */
  @Post('projects/:id/benchmark-runs')
  public async triggerBenchmarkRun(
    @Param('id') id: string,
    @Body() body?: { name?: string; minPassingScore?: number }
  ): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const record = await this.benchmarkService.runProjectBenchmark(project.id, body);
    return createSuccessEnvelope(record);
  }

  /**
   * Lists historical Release Readiness Gate decisions (`ALLOW` | `WARN` | `BLOCK`).
   */
  @Get('projects/:id/release-decisions')
  public async listReleaseDecisions(@Param('id') id: string): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const decisions = await prisma.releaseDecision.findMany({
      where: { projectId: project.id },
      orderBy: { decidedAt: 'desc' },
      take: 30,
    });
    return createSuccessEnvelope(decisions);
  }

  /**
   * Evaluates and persists a fresh Release Readiness Gate decision for the project.
   */
  @Post('projects/:id/release-check')
  public async triggerReleaseCheck(
    @Param('id') id: string,
    @Body() body?: { testRunId?: string }
  ): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const decision = await this.pipelineService.runReleaseCheck(
      project.id,
      body?.testRunId
    );
    return createSuccessEnvelope(decision);
  }
}

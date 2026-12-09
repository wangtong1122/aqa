import {
  BadRequestException,
  Body,
  Controller,
  Delete,
  Get,
  Inject,
  NotFoundException,
  Param,
  Post,
  Put,
  Query,
} from '@nestjs/common';
import { prisma } from '@aqa/database';
import { DslCompileError } from '@aqa/dsl-compiler';
import { createSuccessEnvelope, type ApiEnvelope } from '@aqa/shared-types';
import { DslValidationError, parseTestDsl } from '@aqa/test-dsl';
import {
  PipelineService,
  persistCompiledTestCase,
} from '../services/pipeline.service';
import { ProjectProfileService } from '../services/project-profile.service';

/**
 * Request body accepted when creating or updating a Unified Test DSL case.
 */
export interface UpsertTestCaseDto {
  dslYaml?: string;
  dslJson?: unknown;
  dsl?: unknown;
  code?: string;
  name?: string;
  description?: string;
}

/**
 * Exposes CRUD, generation, compilation, and single-case live execution routes
 * for frozen Unified Test DSL assets (`TestCase` + `TestAssertion`).
 *
 * Uses root `@Controller()` so both project-scoped (`projects/:id/test-cases`)
 * and resource-scoped (`test-cases/:caseId`) routes coexist cleanly.
 */
@Controller()
export class TestAssetsController {
  constructor(
    @Inject(ProjectProfileService)
    private readonly projectService: ProjectProfileService,
    @Inject(PipelineService)
    private readonly pipelineService: PipelineService
  ) {}

  /**
   * Lists active or filtered frozen `TestCase`s for a project with their
   * compiled `TestAssertion` rows and linked `Feature` summary.
   */
  @Get('projects/:id/test-cases')
  public async listTestCases(
    @Param('id') id: string,
    @Query('strategy') strategy?: string,
    @Query('priority') priority?: string,
    @Query('status') status?: string
  ): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const cases = await prisma.testCase.findMany({
      where: {
        projectId: project.id,
        ...(strategy ? { strategy } : {}),
        ...(priority ? { priority } : {}),
        ...(status ? { status } : {}),
      },
      include: {
        assertions: true,
        feature: {
          select: {
            id: true,
            name: true,
            slug: true,
            riskScore: true,
            criticality: true,
            version: true,
          },
        },
      },
      orderBy: [{ priority: 'asc' }, { updatedAt: 'desc' }],
    });
    return createSuccessEnvelope(cases);
  }

  /**
   * Creates or upserts a compiled `TestCase` + frozen `TestAssertion`s from
   * Unified Test DSL YAML or JSON, locking its SHA-256 `frozenExpectationHash`.
   */
  @Post('projects/:id/test-cases')
  public async createTestCase(
    @Param('id') id: string,
    @Body() body: UpsertTestCaseDto
  ): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const rawInput = body?.dslYaml ?? body?.dslJson ?? body?.dsl;
    if (!rawInput) {
      throw new BadRequestException('Request body must provide dslYaml or dslJson');
    }

    try {
      const parsed = parseTestDsl(rawInput);
      const mergedDsl = parseTestDsl({
        ...parsed,
        ...(body.code ? { id: body.code.trim() } : {}),
        ...(body.name ? { name: body.name.trim() } : {}),
        ...(body.description !== undefined ? { description: body.description } : {}),
      });

      const saved = await persistCompiledTestCase({
        projectId: project.id,
        dsl: mergedDsl,
      });
      return createSuccessEnvelope(saved);
    } catch (error) {
      if (error instanceof DslValidationError) {
        throw new BadRequestException(
          `Invalid Test DSL: ${error.issues.map((i) => `${i.path}: ${i.message}`).join('; ')}`
        );
      }
      if (error instanceof DslCompileError) {
        throw new BadRequestException(`DSL compilation failed: ${error.message}`);
      }
      throw error;
    }
  }

  /**
   * Invokes Engine ③ (`TestGenerationEngine`) to synthesize compiled test cases
   * across requested strategies or git diff impact radius.
   */
  @Post('projects/:id/test-cases/generate')
  public async generateTestCases(
    @Param('id') id: string,
    @Body()
    body?: {
      strategies?: string[];
      prompt?: string;
      diffBaseRef?: string;
    }
  ): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const result = await this.pipelineService.generateTestCases(project.id, body);
    return createSuccessEnvelope(result);
  }

  /**
   * Updates an existing `TestCase` from edited DSL YAML/JSON, recompiling its
   * SHA-256 `frozenExpectationHash`, bumping `version`, and syncing assertions.
   */
  @Put('test-cases/:caseId')
  public async updateTestCase(
    @Param('caseId') caseId: string,
    @Body() body: UpsertTestCaseDto
  ): Promise<ApiEnvelope<unknown>> {
    const existing = await prisma.testCase.findUnique({ where: { id: caseId } });
    if (!existing) {
      throw new NotFoundException(`TestCase '${caseId}' not found`);
    }

    const rawInput = body?.dslYaml ?? body?.dslJson ?? body?.dsl ?? existing.dslYaml;
    try {
      const parsed = parseTestDsl(rawInput);
      const mergedDsl = parseTestDsl({
        ...parsed,
        id: existing.code,
        ...(body?.name ? { name: body.name.trim() } : {}),
        ...(body?.description !== undefined ? { description: body.description } : {}),
      });

      const updated = await persistCompiledTestCase({
        projectId: existing.projectId,
        dsl: mergedDsl,
        existingCaseId: existing.id,
      });
      return createSuccessEnvelope(updated);
    } catch (error) {
      if (error instanceof DslValidationError) {
        throw new BadRequestException(
          `Invalid Test DSL: ${error.issues.map((i) => `${i.path}: ${i.message}`).join('; ')}`
        );
      }
      if (error instanceof DslCompileError) {
        throw new BadRequestException(`DSL compilation failed: ${error.message}`);
      }
      throw error;
    }
  }

  /**
   * Deletes a `TestCase` cleanly (cascading its assertions and executions while
   * nulling any `Defect.regressionTestCaseId` foreign references via Prisma schema).
   */
  @Delete('test-cases/:caseId')
  public async deleteTestCase(
    @Param('caseId') caseId: string
  ): Promise<ApiEnvelope<unknown>> {
    const existing = await prisma.testCase.findUnique({ where: { id: caseId } });
    if (!existing) {
      throw new NotFoundException(`TestCase '${caseId}' not found`);
    }
    await prisma.testCase.delete({ where: { id: caseId } });
    return createSuccessEnvelope({ deleted: true, id: caseId, code: existing.code });
  }

  /**
   * Executes a single frozen `TestCase` live through the Runner Cluster and
   * 8-Layer Independent Oracle, returning persisted step results & evidence links.
   */
  @Post('test-cases/:caseId/run')
  public async runSingleTestCase(
    @Param('caseId') caseId: string
  ): Promise<ApiEnvelope<unknown>> {
    const result = await this.pipelineService.runSingleTestCase(caseId);
    return createSuccessEnvelope(result);
  }
}

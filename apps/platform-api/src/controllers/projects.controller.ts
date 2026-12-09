import {
  Body,
  Controller,
  Get,
  Inject,
  Param,
  Patch,
  Post,
  Query,
} from '@nestjs/common';
import { prisma } from '@aqa/database';
import { createSuccessEnvelope, type ApiEnvelope } from '@aqa/shared-types';
import { BusinessMapService } from '../services/business-map.service';
import { PipelineService } from '../services/pipeline.service';
import {
  ProjectProfileService,
  type CreateProjectDto,
} from '../services/project-profile.service';

/**
 * Manages Target Project onboarding, static/semantic Knowledge Graph analysis,
 * Business Feature Health Map visualization, 7 Business Models inspection, and
 * human-in-the-loop Expected vs Actual Business Rule approval workflows.
 *
 * Explicit `@Inject(...)` decorators keep NestJS DI resilient under both `tsc`
 * and `tsx` runtimes.
 */
@Controller()
export class ProjectsController {
  constructor(
    @Inject(ProjectProfileService)
    private readonly projectService: ProjectProfileService,
    @Inject(BusinessMapService)
    private readonly businessMapService: BusinessMapService,
    @Inject(PipelineService)
    private readonly pipelineService: PipelineService
  ) {}

  /**
   * Lists all onboarded target projects ordered by most recent update, with
   * linked repositories, environments, and top-level asset counts.
   */
  @Get('projects')
  public async listProjects(): Promise<ApiEnvelope<unknown>> {
    const projects = await prisma.project.findMany({
      include: {
        repositories: true,
        environments: true,
        _count: {
          select: {
            features: true,
            businessRules: true,
            testCases: true,
            testRuns: true,
            defects: true,
          },
        },
      },
      orderBy: { updatedAt: 'desc' },
    });
    return createSuccessEnvelope(projects);
  }

  /**
   * Creates or idempotently updates a target project from a `TargetProfile`
   * YAML/JSON payload, file path, or minimal quick-onboarding DTO.
   */
  @Post('projects')
  public async createProject(@Body() body: CreateProjectDto): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.createProject(body ?? {});
    return createSuccessEnvelope(project);
  }

  /**
   * Retrieves a single project by ID or slug along with Knowledge Graph and
   * testing artifact counters.
   */
  @Get('projects/:id')
  public async getProject(@Param('id') id: string): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const counts = await prisma.project.findUnique({
      where: { id: project.id },
      select: {
        _count: {
          select: {
            features: true,
            businessRules: true,
            testCases: true,
            testRuns: true,
            defects: true,
            knowledgeNodes: true,
          },
        },
      },
    });
    return createSuccessEnvelope({ ...project, _count: counts?._count });
  }

  /**
   * Triggers Engine ① (AST/Vue/Java/SQL/Doc scan) + Engine ② (7 Business Models
   * + Expected/Actual drift detection) + Risk scoring + 14-Dim Coverage baseline.
   */
  @Post('projects/:id/analyze')
  public async analyzeProject(
    @Param('id') id: string,
    @Body() body?: { repoPath?: string; gitBaseRef?: string; full?: boolean }
  ): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const result = await this.pipelineService.runFullAnalysis(project.id, body);
    return createSuccessEnvelope(result);
  }

  /**
   * Returns the hierarchical Business Feature Health Map (`VERIFIED`,
   * `BLIND_SPOT`, `HAS_DEFECTS`, `UNCONFIRMED_RULE`) alongside the full
   * Knowledge Graph (`nodes` and `edges`) for Console Web ECharts rendering.
   */
  @Get('projects/:id/business-map')
  public async getBusinessMap(@Param('id') id: string): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const map = await this.businessMapService.getBusinessMap(project.id);
    return createSuccessEnvelope(map);
  }

  /**
   * Returns canonical Business Models persisted by Engine ②: Entities, State
   * Machines, Permission Policies, and Risk-Ranked Features.
   */
  @Get('projects/:id/business-models')
  public async getBusinessModels(@Param('id') id: string): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const [entities, stateMachines, permissionPolicies, features] =
      await Promise.all([
        prisma.businessEntity.findMany({
          where: { projectId: project.id },
          orderBy: [{ modelSide: 'asc' }, { name: 'asc' }],
        }),
        prisma.stateMachine.findMany({
          where: { projectId: project.id },
          orderBy: [{ modelSide: 'asc' }, { name: 'asc' }],
        }),
        prisma.permissionPolicy.findMany({
          where: { projectId: project.id },
          orderBy: [{ role: 'asc' }, { resource: 'asc' }],
        }),
        prisma.feature.findMany({
          where: { projectId: project.id },
          orderBy: [{ riskScore: 'desc' }, { name: 'asc' }],
        }),
      ]);

    return createSuccessEnvelope({
      entities,
      stateMachines,
      permissionPolicies,
      features,
    });
  }

  /**
   * Lists Expected and Actual business rules with counterpart cross-links and
   * optional filters (`modelSide`, `approvalStatus`, `driftStatus`, `trustLevel`).
   */
  @Get('projects/:id/business-rules')
  public async listBusinessRules(
    @Param('id') id: string,
    @Query('modelSide') modelSide?: string,
    @Query('approvalStatus') approvalStatus?: string,
    @Query('driftStatus') driftStatus?: string,
    @Query('trustLevel') trustLevel?: string
  ): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const rules = await prisma.businessRule.findMany({
      where: {
        projectId: project.id,
        ...(modelSide ? { modelSide } : {}),
        ...(approvalStatus ? { approvalStatus } : {}),
        ...(driftStatus ? { driftStatus } : {}),
        ...(trustLevel ? { trustLevel } : {}),
      },
      include: {
        counterpartRule: true,
        requirement: { select: { id: true, code: true, title: true } },
        entity: { select: { id: true, name: true } },
      },
      orderBy: [{ driftStatus: 'asc' }, { modelSide: 'asc' }, { code: 'asc' }],
    });
    return createSuccessEnvelope(rules);
  }

  /**
   * Approves a draft or drifted business rule as human-confirmed ground truth,
   * elevating its trust hierarchy level so Test Oracles enforce it strictly.
   */
  @Patch('business-rules/:ruleId/approve')
  public async approveBusinessRule(
    @Param('ruleId') ruleId: string,
    @Body() body?: { approvedBy?: string; note?: string }
  ): Promise<ApiEnvelope<unknown>> {
    const updated = await this.pipelineService.approveBusinessRule(
      ruleId,
      body?.approvedBy ?? 'console-operator',
      body?.note
    );
    return createSuccessEnvelope(updated);
  }
}

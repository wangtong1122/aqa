import {
  Body,
  Controller,
  Get,
  Inject,
  NotFoundException,
  Param,
  Post,
  Req,
  Res,
} from '@nestjs/common';
import { prisma } from '@aqa/database';
import { createSuccessEnvelope, type ApiEnvelope } from '@aqa/shared-types';
import type { Request, Response } from 'express';
import { PipelineService, type LaunchTestRunInput } from '../services/pipeline.service';
import { ProjectProfileService } from '../services/project-profile.service';
import { RedisService } from '../services/redis.service';

/**
 * Extracts normalized `{ states, transitions, anomalies }` exploration graph
 * data from `TestRun.summaryJson` so Console Web's ECharts State Transition
 * Graph can render directly without brittle client-side shape guessing.
 */
function extractExplorationGraph(
  mode: string,
  summaryJson: unknown
): { states: unknown[]; transitions: unknown[]; anomalies: unknown[] } | undefined {
  const summary =
    summaryJson && typeof summaryJson === 'object'
      ? (summaryJson as Record<string, unknown>)
      : null;

  const hasGraphFields =
    summary !== null &&
    (Array.isArray(summary.states) ||
      Array.isArray(summary.transitions) ||
      Array.isArray(summary.anomalies));

  if (!hasGraphFields && mode !== 'EXPLORATORY') {
    return undefined;
  }

  return {
    states: Array.isArray(summary?.states) ? summary.states : [],
    transitions: Array.isArray(summary?.transitions) ? summary.transitions : [],
    anomalies: Array.isArray(summary?.anomalies) ? summary.anomalies : [],
  };
}

/**
 * Extracts top-level LLM token usage and AI decision/semantic-audit insights
 * from `TestRun.summaryJson` so Console Web and API consumers can read
 * `data.llmUsage` and `data.llmInsights` directly on `GET /api/v1/test-runs/:runId`.
 */
function extractRunLlmDetails(summaryJson: unknown): {
  llmUsage?: Record<string, unknown>;
  llmInsights?: unknown[];
} {
  if (!summaryJson || typeof summaryJson !== 'object' || Array.isArray(summaryJson)) {
    return {};
  }
  const summary = summaryJson as Record<string, unknown>;
  const llmUsage =
    summary.llmUsage &&
    typeof summary.llmUsage === 'object' &&
    !Array.isArray(summary.llmUsage)
      ? (summary.llmUsage as Record<string, unknown>)
      : undefined;
  const llmInsights = Array.isArray(summary.llmInsights)
    ? summary.llmInsights
    : undefined;

  return {
    ...(llmUsage ? { llmUsage } : {}),
    ...(llmInsights ? { llmInsights } : {}),
  };
}

/**
 * Exposes Test Run listing, asynchronous/synchronous pipeline launch, rich run
 * inspection (with 8-layer Oracle breakdown + exploration state graph), and
 * Server-Sent Events (SSE) real-time execution log streaming.
 */
@Controller()
export class TestRunsController {
  constructor(
    @Inject(ProjectProfileService)
    private readonly projectService: ProjectProfileService,
    @Inject(PipelineService)
    private readonly pipelineService: PipelineService,
    @Inject(RedisService)
    private readonly redisService: RedisService
  ) {}

  /**
   * Lists the 50 most recent `TestRun`s for a project with aggregate counts of
   * executions, live events, evidences, and linked defects.
   */
  @Get('projects/:id/test-runs')
  public async listTestRuns(@Param('id') id: string): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const runs = await prisma.testRun.findMany({
      where: { projectId: project.id },
      include: {
        _count: {
          select: {
            executions: true,
            events: true,
            evidences: true,
            defects: true,
          },
        },
      },
      orderBy: { createdAt: 'desc' },
      take: 50,
    });
    return createSuccessEnvelope(runs);
  }

  /**
   * Launches an autonomous test, exploration, mutation, or prompt-driven run.
   */
  @Post('projects/:id/test-runs')
  public async createTestRun(
    @Param('id') id: string,
    @Body() body: LaunchTestRunInput
  ): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const run = await this.pipelineService.launchTestRun(project.id, body ?? {});
    return createSuccessEnvelope(run);
  }

  /**
   * Retrieves complete run telemetry including per-case `oracleSummaryJson`
   * (8-layer P0/P1/P2 assertions), step-by-step durations, evidence URLs,
   * `explorationGraph` (`{ states, transitions, anomalies }`), and top-level
   * `llmUsage` + `llmInsights` telemetry when present.
   */
  @Get('test-runs/:runId')
  public async getTestRun(@Param('runId') runId: string): Promise<ApiEnvelope<unknown>> {
    const run = await prisma.testRun.findUnique({
      where: { id: runId },
      include: {
        executions: {
          include: {
            testCase: {
              select: {
                id: true,
                code: true,
                name: true,
                strategy: true,
                priority: true,
              },
            },
            stepExecutions: {
              orderBy: { stepIndex: 'asc' },
              include: {
                evidences: true,
              },
            },
            evidences: true,
          },
          orderBy: { createdAt: 'asc' },
        },
        events: {
          orderBy: { timestamp: 'asc' },
          take: 500,
        },
        evidences: {
          orderBy: { createdAt: 'asc' },
        },
        defects: {
          select: {
            id: true,
            title: true,
            severity: true,
            category: true,
            status: true,
          },
        },
      },
    });

    if (!run) {
      throw new NotFoundException(`TestRun '${runId}' not found`);
    }

    const explorationGraph = extractExplorationGraph(run.mode, run.summaryJson);
    const llmDetails = extractRunLlmDetails(run.summaryJson);
    const enrichedExecutions = run.executions.map((exec) => ({
      ...exec,
      oracleSummaryJson: exec.oracleSummaryJson ?? null,
      evidenceUrls: exec.evidences.map((ev) => ({
        id: ev.id,
        kind: ev.kind,
        mimeType: ev.mimeType,
        summary: ev.summary,
        url: `/api/v1/evidences/${ev.id}/file`,
      })),
    }));

    return createSuccessEnvelope({
      ...run,
      executions: enrichedExecutions,
      ...(explorationGraph ? { explorationGraph } : {}),
      ...llmDetails,
    });
  }

  /**
   * Streams historical and live `ExecutionEvent` frames over Server-Sent Events
   * (`text/event-stream`).
   *
   * Lifecycle & reliability invariants:
   * - Replays persisted events from Postgres first, deduplicating against live
   *   Redis Pub/Sub deliveries via `seenIds` so no frame is doubled or lost.
   * - Emits SSE comment heartbeats every 15s to prevent reverse proxies from
   *   closing idle keep-alive connections during long Playwright steps.
   * - Automatically closes cleanly on `RUN_COMPLETED` / `RUN_FAILED` or client disconnect.
   */
  @Get('test-runs/:runId/stream')
  public async streamTestRun(
    @Param('runId') runId: string,
    @Req() req: Request,
    @Res() res: Response
  ) {
    const run = await prisma.testRun.findUnique({
      where: { id: runId },
      select: { id: true, status: true, mode: true },
    });
    if (!run) {
      throw new NotFoundException(`TestRun '${runId}' not found`);
    }

    // Disable proxy buffering (Nginx X-Accel-Buffering) so SSE frames flush immediately
    res.setHeader('Content-Type', 'text/event-stream; charset=utf-8');
    res.setHeader('Cache-Control', 'no-cache, no-transform');
    res.setHeader('Connection', 'keep-alive');
    res.setHeader('X-Accel-Buffering', 'no');
    res.flushHeaders?.();

    const writeEvent = (eventName: string, data: unknown) => {
      if (res.writableEnded) return;
      res.write(`event: ${eventName}\n`);
      res.write(`data: ${JSON.stringify(data)}\n\n`);
    };

    const existingEvents = await prisma.executionEvent.findMany({
      where: { testRunId: runId },
      orderBy: { timestamp: 'asc' },
      take: 300,
    });
    const seenIds = new Set<string>();
    for (const ev of existingEvents) {
      seenIds.add(ev.id);
      writeEvent('execution-event', {
        ...ev,
        timestamp: ev.timestamp.toISOString(),
      });
    }

    const terminalStatuses = new Set(['COMPLETED', 'PASSED', 'FAILED', 'CANCELLED', 'ERROR']);
    if (terminalStatuses.has(run.status)) {
      writeEvent('run-complete', { runId, status: run.status });
      res.end();
      return;
    }

    const unsubscribe = this.redisService.subscribeRunEvents(runId, (payload) => {
      if (seenIds.has(payload.id)) return;
      seenIds.add(payload.id);
      writeEvent('execution-event', payload);
      if (payload.eventType === 'RUN_COMPLETED' || payload.eventType === 'RUN_FAILED') {
        writeEvent('run-complete', { runId, status: payload.eventType });
        cleanup();
        res.end();
      }
    });

    // Periodic comment heartbeat keeps browsers & proxies from timing out quiet runs
    const heartbeat = setInterval(() => {
      if (!res.writableEnded) {
        res.write(`: heartbeat ${Date.now()}\n\n`);
      }
    }, 15_000);

    const cleanup = () => {
      clearInterval(heartbeat);
      unsubscribe();
    };

    req.on('close', cleanup);
  }
}

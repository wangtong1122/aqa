import {
  BadRequestException,
  Body,
  Controller,
  Get,
  Inject,
  NotFoundException,
  Param,
  Patch,
  Post,
  Query,
  Res,
} from '@nestjs/common';
import { createReadStream, existsSync } from 'node:fs';
import { extname } from 'node:path';
import { prisma, type Prisma } from '@aqa/database';
import {
  QualityEvolutionEngine,
  type BatchImportHistoricalDefectsPayload,
  type RecordManualHistoricalDefectInput,
} from '@aqa/engine-evolution';
import { EvidenceStore } from '@aqa/evidence-sdk';
import {
  DEFECT_CATEGORIES,
  DEFECT_SOURCES,
  createSuccessEnvelope,
  type ApiEnvelope,
  type DefectCategory,
} from '@aqa/shared-types';
import type { Response } from 'express';
import { ZodError } from 'zod';
import { PipelineService } from '../services/pipeline.service';
import { ProjectProfileService } from '../services/project-profile.service';
import { extractDefectOccurrenceCount } from '../services/report.service';

/**
 * Valid workflow statuses accepted during defect triage (`PATCH /api/v1/defects/:defectId`).
 */
export const ALLOWED_DEFECT_STATUSES = [
  'OPEN',
  'CONFIRMED',
  'IN_PROGRESS',
  'FIXED',
  'FALSE_POSITIVE',
  'WONT_FIX',
  'DUPLICATE',
] as const;

/**
 * Valid severity levels accepted during defect triage.
 */
export const ALLOWED_DEFECT_SEVERITIES = [
  'CRITICAL',
  'HIGH',
  'MEDIUM',
  'LOW',
  'INFO',
] as const;

/**
 * Single immutable audit entry recorded whenever a defect is triaged.
 * Preserved inside `Defect.apiTraceJson.triageHistory` alongside API traces so
 * status/severity changes remain fully auditable across operator sessions.
 */
export interface DefectTriageEntry {
  /** Resulting workflow status after triage (`OPEN | CONFIRMED | FIXED | ...`). */
  status: string;
  /** Resulting severity tier after triage (`CRITICAL | HIGH | MEDIUM | LOW | INFO`). */
  severity: string;
  /** ISO-8601 timestamp when the triage mutation completed. */
  updatedAt: string;
  /** Operator or automation identity that applied the triage change. */
  updatedBy: string;
  /** Canonical audit timestamp alias matching Engine ⑥'s `_triageHistory` schema. */
  timestamp: string;
  /** Status held by the defect immediately prior to this update. */
  previousStatus: string;
  /** Status persisted by this update. */
  newStatus: string;
  /** Severity held by the defect immediately prior to this update. */
  previousSeverity: string;
  /** Severity persisted by this update. */
  newSeverity: string;
  /** Optional free-form operator triage rationale or ticket reference. */
  triageNote?: string;
  /** Optional engineer/QA owner assigned to resolve the defect. */
  assignee?: string;
}

/**
 * Infers HTTP `Content-Type` from stored evidence file extensions when the
 * database `mimeType` column is absent.
 */
function inferMimeType(filePath: string, fallback?: string | null): string {
  if (fallback) return fallback;
  const ext = extname(filePath).toLowerCase();
  switch (ext) {
    case '.png':
      return 'image/png';
    case '.jpg':
    case '.jpeg':
      return 'image/jpeg';
    case '.webp':
      return 'image/webp';
    case '.webm':
      return 'video/webm';
    case '.mp4':
      return 'video/mp4';
    case '.zip':
      return 'application/zip';
    case '.json':
      return 'application/json';
    case '.html':
      return 'text/html; charset=utf-8';
    case '.yaml':
    case '.yml':
      return 'text/yaml; charset=utf-8';
    default:
      return 'application/octet-stream';
  }
}

/**
 * Extracts normalized triage audit metadata (`triageHistory`, `assignee`,
 * `lastTriageNote`) stored alongside API traces on a `Defect` row.
 */
function extractTriageMetadata(apiTraceJson: unknown): {
  triageHistory: DefectTriageEntry[];
  assignee: string | null;
  lastTriageNote: string | null;
} {
  if (!apiTraceJson || Array.isArray(apiTraceJson) || typeof apiTraceJson !== 'object') {
    return { triageHistory: [], assignee: null, lastTriageNote: null };
  }
  const obj = apiTraceJson as Record<string, unknown>;
  // Read both REST `triageHistory` and Engine ⑥ `_triageHistory` seamlessly
  const triageHistory = Array.isArray(obj.triageHistory)
    ? (obj.triageHistory as DefectTriageEntry[])
    : Array.isArray(obj._triageHistory)
      ? (obj._triageHistory as DefectTriageEntry[])
      : [];
  const assignee = typeof obj.assignee === 'string' ? obj.assignee : null;
  const lastTriageNote = typeof obj.lastTriageNote === 'string' ? obj.lastTriageNote : null;
  return { triageHistory, assignee, lastTriageNote };
}

/**
 * Manages the Defect Center REST endpoints: listing, 18-field evidence chain
 * detail, interactive triage updates, live regression re-verification,
 * project-wide homologous risk scanning, and binary evidence artifact streaming.
 */
@Controller()
export class DefectsController {
  private readonly evidenceStore = new EvidenceStore();
  private readonly evolutionEngine = new QualityEvolutionEngine();

  constructor(
    @Inject(ProjectProfileService)
    private readonly projectService: ProjectProfileService,
    @Inject(PipelineService)
    private readonly pipelineService: PipelineService
  ) {}

  /**
   * Lists deduplicated project defects with optional `source` (`AUTO|MANUAL|IMPORTED`),
   * `severity`, `status`, and `category` filters, enriched with occurrence counts,
   * triage metadata, and downloadable evidence URLs.
   */
  @Get('projects/:id/defects')
  public async listDefects(
    @Param('id') id: string,
    @Query('severity') severity?: string,
    @Query('status') status?: string,
    @Query('category') category?: string,
    @Query('source') source?: string
  ): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    // Validate optional `source` query parameter (`AUTO | MANUAL | IMPORTED`) strictly
    // so invalid client filters fail fast with HTTP 400 rather than returning silent empties.
    const normalizedSource = source ? source.toUpperCase().trim() : undefined;
    if (
      normalizedSource &&
      !(DEFECT_SOURCES as readonly string[]).includes(normalizedSource)
    ) {
      throw new BadRequestException(
        `Invalid defect source '${source}'. Allowed: ${DEFECT_SOURCES.join(', ')}`
      );
    }

    // Fetch filtered defects ordered newest-first alongside lightweight evidence &
    // permanent regression test-case projections for Defect Center table rendering.
    const defects = await prisma.defect.findMany({
      where: {
        projectId: project.id,
        ...(severity ? { severity: severity.toUpperCase().trim() } : {}),
        ...(status ? { status: status.toUpperCase().trim() } : {}),
        ...(category ? { category: category.toUpperCase().trim() } : {}),
        ...(normalizedSource ? { source: normalizedSource } : {}),
      },
      include: {
        evidences: {
          select: { id: true, kind: true, mimeType: true, uri: true, summary: true, createdAt: true },
        },
        regressionTestCase: {
          select: { id: true, code: true, name: true, frozenExpectationHash: true },
        },
      },
      orderBy: [{ createdAt: 'desc' }],
    });

    // Hydrate each defect row with deduplicated occurrenceCount, normalized triage
    // metadata, and directly streamable `/api/v1/evidences/:id/file` URLs.
    const enriched = defects.map((d) => {
      const triageMeta = extractTriageMetadata(d.apiTraceJson);
      return {
        ...d,
        occurrenceCount: extractDefectOccurrenceCount(d),
        assignee: triageMeta.assignee,
        triageNote: triageMeta.lastTriageNote,
        lastTriageNote: triageMeta.lastTriageNote,
        triageHistory: triageMeta.triageHistory,
        evidenceUrls: d.evidences.map((e) => ({
          id: e.id,
          kind: e.kind,
          mimeType: e.mimeType,
          summary: e.summary,
          url: `/api/v1/evidences/${e.id}/file`,
        })),
      };
    });

    return createSuccessEnvelope(enriched);
  }

  /**
   * Records a manual historical defect and runs the 3-step recurrence-prevention
   * closed-loop (upsert `DefectPattern`, compile permanent `REG_*` regression
   * `TestCase`, and run homologous Knowledge Graph `HOM_*` risk probing).
   */
  @Post('projects/:id/defects')
  public async createManualDefect(
    @Param('id') id: string,
    @Body() body?: Omit<RecordManualHistoricalDefectInput, 'projectId' | 'targetProfile'>
  ): Promise<ApiEnvelope<unknown>> {
    if (!body || typeof body !== 'object') {
      throw new BadRequestException('Manual historical defect request body is required');
    }
    const project = await this.projectService.resolveProject(id);
    const targetProfile = this.projectService.extractTargetProfile(project);

    // Delegate to Engine ⑥'s manual historical defect pipeline with the project's
    // live TargetProfile so compiled `REG_*` cases inherit authenticated `actor.login` steps.
    try {
      const result = await this.evolutionEngine.recordManualHistoricalDefect({
        ...body,
        projectId: project.id,
        targetProfile,
        persist: true,
      });
      return createSuccessEnvelope(result);
    } catch (err) {
      // Translate Zod validation issues into actionable HTTP 400 API envelopes
      if (err instanceof ZodError) {
        const msg = err.issues.map((i) => `${i.path.join('.') || 'body'}: ${i.message}`).join('; ');
        throw new BadRequestException(`Invalid historical defect payload: ${msg}`);
      }
      if (err instanceof BadRequestException || err instanceof NotFoundException) {
        throw err;
      }
      throw new BadRequestException(err instanceof Error ? err.message : String(err));
    }
  }

  /**
   * Bulk-imports historical defects from an `{ items }` array or raw `{ format: 'json'|'yaml', content }`
   * payload, deduplicating against existing fingerprints and triggering pattern/regression/homologous hooks.
   */
  @Post('projects/:id/defects/import')
  public async importHistoricalDefects(
    @Param('id') id: string,
    @Body() body?: BatchImportHistoricalDefectsPayload
  ): Promise<ApiEnvelope<unknown>> {
    if (!body) {
      throw new BadRequestException(
        'Batch import payload is required ({ items: [...] } or { format: "json"|"yaml", content: "..." })'
      );
    }
    const project = await this.projectService.resolveProject(id);
    const targetProfile = this.projectService.extractTargetProfile(project);

    try {
      const result = await this.evolutionEngine.batchImportHistoricalDefects(
        project.id,
        body,
        {
          targetProfile,
          defaultSource: 'IMPORTED',
          persist: true,
        }
      );
      return createSuccessEnvelope(result);
    } catch (err) {
      if (err instanceof ZodError) {
        const msg = err.issues.map((i) => `${i.path.join('.') || 'body'}: ${i.message}`).join('; ');
        throw new BadRequestException(`Invalid batch import payload: ${msg}`);
      }
      if (err instanceof BadRequestException || err instanceof NotFoundException) {
        throw err;
      }
      throw new BadRequestException(err instanceof Error ? err.message : String(err));
    }
  }

  /**
   * Returns project-wide historical defect recurrence-prevention telemetry
   * (AI vs manual/imported breakdown, active patterns, permanent `REG_*` guards,
   * pass rate, `HOM_*` homologous probes, and recent manual defects).
   */
  @Get('projects/:id/defects/prevention-summary')
  public async getPreventionSummary(
    @Param('id') id: string
  ): Promise<ApiEnvelope<unknown>> {
    const project = await this.projectService.resolveProject(id);
    const summary = await this.evolutionEngine.getHistoricalDefectPreventionSummary(
      project.id
    );
    return createSuccessEnvelope(summary);
  }

  /**
   * Retrieves the complete 18-field evidence chain, shrunk reproduction DSL,
   * triage audit trail, and evidence download links for a single defect.
   */
  @Get('defects/:defectId')
  public async getDefect(
    @Param('defectId') defectId: string
  ): Promise<ApiEnvelope<unknown>> {
    const defect = await prisma.defect.findUnique({
      where: { id: defectId },
      include: {
        evidences: true,
        defectPattern: true,
        regressionTestCase: true,
        testRun: { select: { id: true, mode: true, status: true, createdAt: true } },
        testExecution: { select: { id: true, verdict: true, durationMs: true } },
      },
    });

    if (!defect) {
      throw new NotFoundException(`Defect '${defectId}' not found`);
    }

    const triageMeta = extractTriageMetadata(defect.apiTraceJson);
    const evidenceLinks = defect.evidences.map((e) => ({
      id: e.id,
      kind: e.kind,
      mimeType: e.mimeType,
      uri: e.uri,
      summary: e.summary,
      sha256: e.sha256,
      sizeBytes: e.sizeBytes,
      url: `/api/v1/evidences/${e.id}/file`,
      createdAt: e.createdAt,
    }));

    // Assemble the canonical 18-field Defect Evidence Chain expected by the Console
    // Evidence Drawer (expected/actual behavior, shrunk DSL, traces, DB diff, logs,
    // suspected code symbols, root cause, confidence, regression lock, and repro CLI).
    return createSuccessEnvelope({
      ...defect,
      occurrenceCount: extractDefectOccurrenceCount(defect),
      assignee: triageMeta.assignee,
      triageNote: triageMeta.lastTriageNote,
      lastTriageNote: triageMeta.lastTriageNote,
      triageHistory: triageMeta.triageHistory,
      evidenceChain: {
        expectedBehavior: defect.expectedBehavior,
        actualBehavior: defect.actualBehavior,
        rawSteps: defect.rawStepsJson,
        shrunkReproDsl: defect.shrunkReproDsl,
        screenshotUri: defect.screenshotUri,
        videoUri: defect.videoUri,
        apiTrace: defect.apiTraceJson,
        dbDiff: defect.dbDiffJson,
        serverLogSnippet: defect.serverLogSnippet,
        traceId: defect.traceId,
        suspectedCode: defect.suspectedCodeJson,
        rootCause: defect.rootCause,
        confidence: defect.confidence,
        regressionTestCaseId: defect.regressionTestCaseId,
        reproducedVerified: defect.reproducedVerified,
        reproCommand: defect.reproCommand,
        affectedActors: defect.affectedActorsJson,
        evidenceUris: defect.evidenceUrisJson,
      },
      evidenceLinks,
    });
  }

  /**
   * Triages a defect's status, severity, assignee, and note while appending
   * an immutable audit entry to `triageHistory` without overwriting API traces.
   */
  @Patch('defects/:defectId')
  public async triageDefect(
    @Param('defectId') defectId: string,
    @Body()
    body?: {
      status?: string;
      severity?: string;
      triageNote?: string;
      assignee?: string;
    }
  ): Promise<ApiEnvelope<unknown>> {
    const existing = await prisma.defect.findUnique({
      where: { id: defectId },
    });
    if (!existing) {
      throw new NotFoundException(`Defect '${defectId}' not found`);
    }

    // Validate status & severity transitions against canonical triage allowlists
    // before mutating the row or appending to immutable `triageHistory`.
    const nextStatus = body?.status ? body.status.toUpperCase().trim() : existing.status;
    if (
      body?.status &&
      !(ALLOWED_DEFECT_STATUSES as readonly string[]).includes(nextStatus)
    ) {
      throw new BadRequestException(
        `Invalid defect status '${body.status}'. Allowed: ${ALLOWED_DEFECT_STATUSES.join(', ')}`
      );
    }

    const nextSeverity = body?.severity
      ? body.severity.toUpperCase().trim()
      : existing.severity;
    if (
      body?.severity &&
      !(ALLOWED_DEFECT_SEVERITIES as readonly string[]).includes(nextSeverity)
    ) {
      throw new BadRequestException(
        `Invalid defect severity '${body.severity}'. Allowed: ${ALLOWED_DEFECT_SEVERITIES.join(', ')}`
      );
    }

    // Preserve any existing API trace entries and dedup metadata while appending triage audit history
    const baseMeta: Record<string, unknown> =
      existing.apiTraceJson &&
      !Array.isArray(existing.apiTraceJson) &&
      typeof existing.apiTraceJson === 'object'
        ? { ...(existing.apiTraceJson as Record<string, unknown>) }
        : Array.isArray(existing.apiTraceJson)
          ? { traces: existing.apiTraceJson }
          : {};

    const prevHistory = Array.isArray(baseMeta.triageHistory)
      ? (baseMeta.triageHistory as DefectTriageEntry[])
      : Array.isArray(baseMeta._triageHistory)
        ? (baseMeta._triageHistory as DefectTriageEntry[])
        : [];

    const nowIso = new Date().toISOString();
    const entry: DefectTriageEntry = {
      status: nextStatus,
      severity: nextSeverity,
      updatedAt: nowIso,
      updatedBy: 'console-operator',
      timestamp: nowIso,
      previousStatus: existing.status,
      newStatus: nextStatus,
      previousSeverity: existing.severity,
      newSeverity: nextSeverity,
      ...(body?.triageNote ? { triageNote: body.triageNote } : {}),
      ...(body?.assignee ? { assignee: body.assignee } : {}),
    };

    const nextHistory = [...prevHistory, entry];
    const mergedMeta: Record<string, unknown> = {
      ...baseMeta,
      triageHistory: nextHistory,
      _triageHistory: nextHistory,
      ...(body?.assignee !== undefined ? { assignee: body.assignee } : {}),
      ...(body?.triageNote !== undefined ? { lastTriageNote: body.triageNote } : {}),
    };

    const updated = await prisma.defect.update({
      where: { id: defectId },
      data: {
        status: nextStatus,
        severity: nextSeverity,
        apiTraceJson: mergedMeta as Prisma.InputJsonValue,
        version: { increment: 1 },
      },
      include: {
        evidences: {
          select: { id: true, kind: true, mimeType: true, uri: true, summary: true, createdAt: true },
        },
        regressionTestCase: {
          select: { id: true, code: true, name: true, frozenExpectationHash: true },
        },
      },
    });

    const triageMeta = extractTriageMetadata(updated.apiTraceJson);
    // Assemble the canonical 18-field Defect Evidence Chain expected by the Console
    // Evidence Drawer (expected/actual behavior, shrunk DSL, traces, DB diff, logs,
    // suspected code symbols, root cause, confidence, regression lock, and repro CLI).
    return createSuccessEnvelope({
      ...updated,
      occurrenceCount: extractDefectOccurrenceCount(updated),
      assignee: triageMeta.assignee,
      triageNote: triageMeta.lastTriageNote,
      lastTriageNote: triageMeta.lastTriageNote,
      triageHistory: triageMeta.triageHistory,
    });
  }

  /**
   * Executes a defect's regression DSL live against the target SUT and returns
   * the execution verdict, assertion breakdown, and auto-suggested triage status.
   */
  @Post('defects/:defectId/reverify')
  public async reverifyDefect(
    @Param('defectId') defectId: string
  ): Promise<ApiEnvelope<unknown>> {
    const result = await this.pipelineService.reverifyDefect(defectId);
    return createSuccessEnvelope(result);
  }

  /**
   * Scans the project's Knowledge Graph for homologous endpoints/routes matching
   * a defect category and persists newly generated risk-probe test cases.
   */
  @Post('projects/:id/defects/homologous-scan')
  public async scanHomologousRisks(
    @Param('id') id: string,
    @Body() body?: { category?: string }
  ): Promise<ApiEnvelope<unknown>> {
    const rawCat = (body?.category ?? 'FUNCTIONAL').toUpperCase().trim();
    if (!(DEFECT_CATEGORIES as readonly string[]).includes(rawCat)) {
      throw new BadRequestException(
        `Invalid defect category '${body?.category}'. Allowed: ${DEFECT_CATEGORIES.join(', ')}`
      );
    }
    const result = await this.pipelineService.runHomologousScan(
      id,
      rawCat as DefectCategory
    );
    return createSuccessEnvelope(result);
  }

  /**
   * Streams binary or JSON evidence artifacts (screenshots, traces, videos, logs)
   * safely from `EvidenceStore` for inline rendering inside the Console UI.
   */
  @Get('evidences/:evidenceId/file')
  public async streamEvidenceFile(
    @Param('evidenceId') evidenceId: string,
    @Res() res: Response
  ) {
    const evidence = await prisma.evidence.findUnique({
      where: { id: evidenceId },
    });

    if (!evidence) {
      throw new NotFoundException(`Evidence '${evidenceId}' not found`);
    }

    // Prefer EvidenceStore disk resolution first, falling back to stored `uri` or
    // inline `contentJson` payloads so both binary media and JSON logs stream cleanly.
    const resolvedPath =
      (await this.evidenceStore.getEvidenceFilePath(evidenceId)) ??
      (evidence.uri && existsSync(evidence.uri) ? evidence.uri : null);

    if (resolvedPath && existsSync(resolvedPath)) {
      const mimeType = inferMimeType(resolvedPath, evidence.mimeType);
      res.setHeader('Content-Type', mimeType);
      res.setHeader('Cache-Control', 'public, max-age=60');
      createReadStream(resolvedPath).pipe(res);
      return;
    }

    if (evidence.contentJson !== null && evidence.contentJson !== undefined) {
      res.setHeader('Content-Type', evidence.mimeType ?? 'application/json; charset=utf-8');
      res.send(
        typeof evidence.contentJson === 'string'
          ? evidence.contentJson
          : JSON.stringify(evidence.contentJson, null, 2)
      );
      return;
    }

    throw new NotFoundException(`Evidence artifact file not found for '${evidenceId}'`);
  }
}

import {
  BadRequestException,
  Inject,
  Injectable,
  NotFoundException,
} from '@nestjs/common';
import { existsSync } from 'node:fs';
import { createAgentContext } from '@aqa/agent-sdk';
import { createQaSupervisorAgent } from '@aqa/agent-supervisor';
import { CoverageCalculator } from '@aqa/coverage-core';
import { prisma, type Prisma, type TestCase } from '@aqa/database';
import { compileTestDsl, type CompiledExecutionPlan } from '@aqa/dsl-compiler';
import { BusinessModelingEngine } from '@aqa/engine-business-model';
import { QualityEvolutionEngine } from '@aqa/engine-evolution';
import {
  AutonomousExplorationEngine,
  type ExplorationStrategy,
} from '@aqa/engine-exploration';
import { ProjectIntelligenceEngine } from '@aqa/engine-intelligence';
import { TestOracleEngine } from '@aqa/engine-oracle';
import {
  TestGenerationEngine,
  type TestGenerationStrategyInput,
} from '@aqa/engine-test-generation';
import { EvidenceStore } from '@aqa/evidence-sdk';
import { defaultModelGateway, type ModelGateway } from '@aqa/model-gateway';
import { PolicyEngine } from '@aqa/policy-engine';
import { RiskEngine } from '@aqa/risk-engine';
import { createDefaultRunnerRegistry, executeCompiledPlan } from '@aqa/runners';
import type {
  DefectCategory,
  ExplorationPersona,
  RunMode,
  TargetProfile,
} from '@aqa/shared-types';
import {
  parseTestDsl,
  serializeTestDslToYaml,
  type TestDslDocument,
} from '@aqa/test-dsl';
import {
  buildExplorationAnomalyDefectInput,
  computeExplorationMaxLlmCalls,
  computeGatewayUsageDelta,
  createGatewayLlmClient,
  isHighPriorityExplorationAnomaly,
  loadExplorationLlmContext,
} from './gateway-llm-client';
import { ProjectProfileService } from './project-profile.service';
import { RedisService } from './redis.service';

/**
 * Input payload accepted by `POST /api/v1/projects/:id/test-runs` to start
 * an autonomous test, exploration, mutation, or prompt-driven run.
 *
 * All fields are optional so callers can launch a default `FULL` suite with
 * `{}` or narrow execution via natural-language `prompt`, git `diffBaseRef`,
 * `singleCaseCode`, or explicit resource `budget` caps.
 */
export interface LaunchTestRunInput {
  /** Execution pipeline mode (`FULL`, `EXPLORATORY`, `MUTATION`, `CHANGE_IMPACT`, `PROMPT_DRIVEN`, `PR_GATE`). */
  mode?: RunMode | string;
  /** Optional natural-language QA instruction routed through the QA Supervisor agent. */
  prompt?: string;
  /** Explicit Engine ③ generation strategies overriding Supervisor defaults. */
  strategies?: string[];
  /** Exploration personas active during `EXPLORATORY` browser traversal. */
  personas?: ExplorationPersona[];
  /** Search strategy (`BFS`, `DFS`, `COVERAGE_GUIDED`, `RISK_GUIDED`, `BEAM_SEARCH`). */
  explorationStrategy?: ExplorationStrategy;
  /** Git base commit/branch reference for `CHANGE_IMPACT` diff radius analysis. */
  diffBaseRef?: string;
  /** Single `TestCase.code` (e.g. `REG_*`) to execute without regenerating the suite. */
  singleCaseCode?: string;
  /** Wall-clock, step, token, and concurrency guardrails enforced during execution. */
  budget?: {
    maxDurationMs?: number;
    maxSteps?: number;
    maxTokens?: number;
    maxConcurrency?: number;
  };
  /** Cap on active test cases executed per run to keep interactive runs bounded. */
  maxCases?: number;
  /** When `true`, blocks HTTP response until pipeline finishes; defaults to async SSE streaming. */
  sync?: boolean;
  /** Audit actor string recorded on `TestRun.triggeredBy` (`platform-api`, `console-web`, `ci`). */
  triggeredBy?: string;
}

/**
 * Result shape returned by `POST /api/v1/test-cases/:caseId/run` for single-case
 * live execution with full 8-layer Oracle diagnostics and evidence links.
 *
 * Includes both `oracleSummary` and `oracleSummaryJson` aliases so Console Web
 * drawers and API tests can consume either key without defensive probing.
 */
export interface SingleCaseExecutionResult {
  /** Newly created lightweight `SINGLE_CASE` `TestRun.id`. */
  runId: string;
  /** Hydrated `TestExecution` record including linked `testCase`, `stepExecutions`, and `evidences`. */
  execution: Record<string, unknown>;
  /** Final 6-state independent Oracle verdict (`PASSED | FAILED | INCONCLUSIVE | BLOCKED | INFRA_ERROR | FLAKY`). */
  verdict: string;
  /** Ordered per-step execution trace persisted to `StepExecution`. */
  stepExecutions: Array<Record<string, unknown>>;
  /** Full 8-layer P0/P1/P2 Oracle evaluation payload (primary alias). */
  oracleSummary: Record<string, unknown>;
  /** Full 8-layer P0/P1/P2 Oracle evaluation payload (schema-column alias). */
  oracleSummaryJson: Record<string, unknown>;
  /** Streamable `/api/v1/evidences/:id/file` string URLs captured during this execution. */
  evidenceUrls: string[];
  /** Structured metadata objects for every evidence artifact captured during this execution. */
  evidenceLinks: Array<{
    id: string;
    kind: string;
    mimeType: string | null;
    summary: string | null;
    url: string;
  }>;
  /** Total execution wall-clock duration in milliseconds. */
  durationMs: number;
  /** Optional aggregated failure summary when verdict is not PASSED. */
  errorMessage?: string;
}

/**
 * Extracts safe, non-parameterized UI routes from the Knowledge Graph so
 * `AutonomousExplorationEngine` can seed its SPA exploration frontier without
 * hitting auth/404 or unresolved `:id` routes.
 *
 * Filtering invariants:
 * - Only accepts leading-slash paths (`/...`) from `ROUTE`/`PAGE`/`UI_PAGE`/`VUE_PAGE` nodes.
 * - Rejects parameterized templates (`:id`, `*`, `{id}`) because autonomous clicks
 *   discover concrete entity IDs organically from listing pages.
 * - Rejects login/logout/error routes to prevent the explorer from logging itself out.
 * - Caps the seed frontier at 20 routes to keep exploration budgets predictable.
 */
async function loadSeedRoutesFromKnowledgeGraph(projectId: string): Promise<string[]> {
  const routeNodes = await prisma.knowledgeNode.findMany({
    where: {
      projectId,
      nodeType: { in: ['ROUTE', 'PAGE', 'UI_PAGE', 'VUE_PAGE'] },
    },
    select: { key: true, label: true, propertiesJson: true },
    take: 80,
  });

  const routes = new Set<string>();
  for (const node of routeNodes) {
    const props = (node.propertiesJson ?? {}) as Record<string, unknown>;
    const raw = String(props.route ?? props.path ?? node.label ?? '').trim();
    if (!raw || !raw.startsWith('/')) continue;
    // Skip dynamic parameter routes, login screens, and error pages
    if (/[:*{}]/.test(raw)) continue;
    if (/login|logout|404|403|500|error|redirect/i.test(raw)) continue;
    routes.add(raw);
    if (routes.size >= 20) break;
  }
  return Array.from(routes);
}

/**
 * Compiles a `TestDslDocument`, computes its tamper-evident SHA-256
 * `frozenExpectationHash`, upserts the `TestCase` row (respecting Prisma's
 * `@@unique([projectId, code, version])` constraint by bumping version safely),
 * and synchronizes relational `TestAssertion` records.
 *
 * @param params.projectId - Owning project CUID
 * @param params.dsl - Validated Unified Test DSL v1.0 document
 * @param params.existingCaseId - When set, updates that exact row in place and bumps `version`
 * @param params.isRegression - Marks permanent regression cases locked to a `Defect`
 */
export async function persistCompiledTestCase(params: {
  projectId: string;
  dsl: TestDslDocument;
  existingCaseId?: string;
  isRegression?: boolean;
}): Promise<TestCase & { assertions: unknown[] }> {
  // Compile with strictBindings=false so profile-injected runtime variables validate cleanly
  const compiledPlan = compileTestDsl(params.dsl, { strictBindings: false });
  const dslYaml = serializeTestDslToYaml(params.dsl);

    // Evaluate both the explicit `existingCaseId` update path (bumping above max historical
    // version for `(projectId, code)`) and the code-based upsert path (preserving existing
    // `TestCase.id` foreign keys tied to prior `TestExecution` rows while updating DSL & hash).
    let savedCase: TestCase;
    if (params.existingCaseId) {
    const existing = await prisma.testCase.findUnique({
      where: { id: params.existingCaseId },
    });
    if (!existing) {
      throw new NotFoundException(`TestCase '${params.existingCaseId}' not found`);
    }
    // Query maximum existing version for (projectId, code) to avoid unique-key collisions
    // when historical archived versions exist alongside the active test case.
    const maxVer = await prisma.testCase.aggregate({
      where: { projectId: existing.projectId, code: existing.code },
      _max: { version: true },
    });
    const nextVersion = Math.max(existing.version, maxVer._max.version ?? existing.version) + 1;

    savedCase = await prisma.testCase.update({
      where: { id: existing.id },
      data: {
        name: params.dsl.name,
        description: params.dsl.description ?? null,
        dslYaml,
        dslJson: params.dsl as unknown as Prisma.InputJsonValue,
        compiledPlanJson: compiledPlan as unknown as Prisma.InputJsonValue,
        frozenExpectationHash: compiledPlan.frozenExpectationHash,
        strategy: params.dsl.strategy ?? existing.strategy,
        priority: params.dsl.priority ?? existing.priority,
        tagsJson: (params.dsl.tags ?? []) as unknown as Prisma.InputJsonValue,
        requirementsJson: (params.dsl.requirements ?? []) as unknown as Prisma.InputJsonValue,
        rulesJson: (params.dsl.rules ?? []) as unknown as Prisma.InputJsonValue,
        version: nextVersion,
      },
    });
  } else {
    // Check whether an active record with the same (projectId, code) already exists.
    // Updating in place with `version + 1` avoids orphan duplicates while preserving
    // historical `TestExecution` foreign-key references tied to the TestCase CUID.
    const existingByCode = await prisma.testCase.findFirst({
      where: { projectId: params.projectId, code: params.dsl.id },
      orderBy: { version: 'desc' },
    });

    if (existingByCode) {
      // Existing case found: replace compiled plan + frozen SHA-256 hash and bump version
      savedCase = await prisma.testCase.update({
        where: { id: existingByCode.id },
        data: {
          name: params.dsl.name,
          description: params.dsl.description ?? null,
          dslYaml,
          dslJson: params.dsl as unknown as Prisma.InputJsonValue,
          compiledPlanJson: compiledPlan as unknown as Prisma.InputJsonValue,
          frozenExpectationHash: compiledPlan.frozenExpectationHash,
          strategy: params.dsl.strategy ?? 'WORKFLOW_JOURNEY',
          priority: params.dsl.priority ?? 'P1',
          tagsJson: (params.dsl.tags ?? []) as unknown as Prisma.InputJsonValue,
          requirementsJson: (params.dsl.requirements ?? []) as unknown as Prisma.InputJsonValue,
          rulesJson: (params.dsl.rules ?? []) as unknown as Prisma.InputJsonValue,
          isRegression: params.isRegression ?? existingByCode.isRegression,
          version: existingByCode.version + 1,
        },
      });
    } else {
      // First time seeing this (projectId, code): insert fresh ACTIVE TestCase at version 1
      savedCase = await prisma.testCase.create({
        data: {
          projectId: params.projectId,
          code: params.dsl.id,
          name: params.dsl.name,
          description: params.dsl.description ?? null,
          dslYaml,
          dslJson: params.dsl as unknown as Prisma.InputJsonValue,
          compiledPlanJson: compiledPlan as unknown as Prisma.InputJsonValue,
          frozenExpectationHash: compiledPlan.frozenExpectationHash,
          strategy: params.dsl.strategy ?? 'WORKFLOW_JOURNEY',
          priority: params.dsl.priority ?? 'P1',
          tagsJson: (params.dsl.tags ?? []) as unknown as Prisma.InputJsonValue,
          requirementsJson: (params.dsl.requirements ?? []) as unknown as Prisma.InputJsonValue,
          rulesJson: (params.dsl.rules ?? []) as unknown as Prisma.InputJsonValue,
          isRegression: params.isRegression ?? false,
          status: 'ACTIVE',
          version: 1,
        },
      });
    }
  }

  // Synchronize relational TestAssertion rows with the compiled frozen expectations.
  // Deleting and recreating assertions inside the save flow keeps assertion priority,
  // layer, and expectedJson strictly aligned with the newly computed SHA-256 hash.
  await prisma.testAssertion.deleteMany({ where: { testCaseId: savedCase.id } });
  const createdAssertions: unknown[] = [];
  for (let i = 0; i < params.dsl.assertions.length; i += 1) {
    const a = params.dsl.assertions[i];
    // Ensure deterministic fallback key (`assert_1`, `assert_2`, ...) for unique constraint safety
    const row = await prisma.testAssertion.create({
      data: {
        testCaseId: savedCase.id,
        assertionKey: a.id || `assert_${i + 1}`,
        name: a.name ?? a.id,
        type: a.type,
        priority: a.priority ?? 'P1',
        layer: a.layer ?? 'API',
        target: a.target,
        expectedJson: (a.expected ?? null) as Prisma.InputJsonValue,
        ruleId: a.ruleId ?? null,
        requirementId: a.requirementId ?? null,
        hardFail: a.hardFail ?? true,
        configJson: (a.config ?? {}) as Prisma.InputJsonValue,
      },
    });
    createdAssertions.push(row);
  }

  return {
    ...savedCase,
    assertions: createdAssertions,
  };
}

/**
 * Core orchestration service powering `@aqa/platform-api` execution endpoints.
 * Connects all 6 engines, 11 runners, EvidenceStore, PolicyEngine, and Redis
 * SSE pub/sub without coupling to any specific target SUT.
 *
 * Uses explicit `@Inject(...)` decorators on constructor parameters so NestJS
 * DI stays deterministic across both `tsc` and `tsx` runtime loaders.
 */
@Injectable()
export class PipelineService {
  /**
   * Lists the primary 6 core engines and safety/evidence services orchestrated by
   * `PipelineService`:
   * - Engine ① `ProjectIntelligenceEngine` (AST/Vue/Java/SQL/GitDiff)
   * - Engine ② `BusinessModelingEngine` (7 Models + Expected-vs-Actual drift)
   * - Engine ③ `TestGenerationEngine` (9 strategies + prevention pattern tagging)
   * - Engine ④ `AutonomousExplorationEngine` (stateful Playwright exploration)
   * - Engine ⑤ `TestOracleEngine` (8-layer frozen-expectation verdict oracle)
   * - Engine ⑥ `QualityEvolutionEngine` (defect dedup, ddmin, mutation, release gate)
   */
  private readonly intelligenceEngine = new ProjectIntelligenceEngine();
  private readonly modelingEngine = new BusinessModelingEngine();
  private readonly coverageCalculator = new CoverageCalculator();
  private readonly riskEngine = new RiskEngine();
  private readonly testGenEngine = new TestGenerationEngine();
  private readonly explorationEngine = new AutonomousExplorationEngine();
  private readonly oracleEngine = new TestOracleEngine();
  private readonly evolutionEngine = new QualityEvolutionEngine();
  private readonly evidenceStore = new EvidenceStore();
  private readonly policyEngine = new PolicyEngine();

  constructor(
    @Inject(ProjectProfileService)
    private readonly projectService: ProjectProfileService,
    @Inject(RedisService)
    private readonly redisService: RedisService
  ) {}

  /**
   * Returns the shared process-wide `defaultModelGateway` singleton so
   * `PipelineService`, `ModelConfigService`, and `SystemController` always
   * operate on the exact same hot-reloaded provider and token budget tracker.
   */
  public getModelGateway(): ModelGateway {
    return defaultModelGateway;
  }

  /**
   * Persists an `ExecutionEvent` to Postgres and broadcasts it over Redis Pub/Sub
   * + local EventEmitter so active SSE clients receive real-time progress frames.
   */
  private async emitRunEvent(params: {
    testRunId: string;
    testExecutionId?: string;
    eventType: string;
    source: string;
    level?: 'DEBUG' | 'INFO' | 'WARN' | 'ERROR';
    message: string;
    payload?: Record<string, unknown>;
  }) {
    const ev = await prisma.executionEvent.create({
      data: {
        testRunId: params.testRunId,
        testExecutionId: params.testExecutionId,
        eventType: params.eventType,
        source: params.source,
        level: params.level ?? 'INFO',
        message: params.message,
        payloadJson: (params.payload ?? {}) as Prisma.InputJsonValue,
      },
    });
    await this.redisService.publishRunEvent({
      id: ev.id,
      testRunId: ev.testRunId,
      testExecutionId: ev.testExecutionId,
      eventType: ev.eventType,
      source: ev.source,
      level: ev.level,
      message: ev.message,
      payloadJson: ev.payloadJson,
      timestamp: ev.timestamp.toISOString(),
    });
    return ev;
  }

  /**
   * Runs Engine ① (Project Intelligence), Engine ② (7 Business Models + Drift),
   * Risk Scoring, 14-Dim Coverage baseline, and seeds the 10 canonical defect patterns.
   */
  public async runFullAnalysis(
    projectId: string,
    options?: { repoPath?: string; gitBaseRef?: string }
  ) {
    const project = await this.projectService.resolveProject(projectId);
    const profile = this.projectService.extractTargetProfile(project);
    const primaryRepo = project.repositories[0];
    const repoPath =
      options?.repoPath ??
      primaryRepo?.localPath ??
      profile.repositories[0]?.localPath;
    const excludePaths = Array.isArray(primaryRepo?.excludePathsJson)
      ? primaryRepo.excludePathsJson.filter((v): v is string => typeof v === 'string')
      : ['node_modules', '.git', 'dist', 'target', 'qaq', '.codegraph'];

    // Stage 1: Static & semantic repository analysis (AST/Vue/Java/SQL/Markdown/GitDiff).
    // Always exclude `qaq` and `.codegraph` so the AQA platform never indexes itself.
    let analysisSummary: unknown = null;
    if (repoPath && existsSync(repoPath)) {
      analysisSummary = await this.intelligenceEngine.analyzeProject({
        projectId: project.id,
        repoPath,
        excludePaths,
        docPaths: profile.repositories[0]?.docPaths,
        gitBaseRef: options?.gitBaseRef,
      });
    }

    // Stage 2: Build & persist the 7 canonical business models (Expected vs Actual) + drift check
    const businessModel = await this.modelingEngine.buildAndPersistModels({
      projectId: project.id,
      analysisSummary: analysisSummary ?? undefined,
      targetProfile: profile,
    });

    // Stage 3: Score risk hotspots, compute honest 14-dim coverage baseline, and seed 10 defect patterns
    const [riskReport, coverage, patterns] = await Promise.all([
      this.riskEngine.scoreProjectRisks(project.id, [], {
        persistFeatureScores: true,
      }),
      this.coverageCalculator.computeAndPersistSnapshot(project.id),
      this.evolutionEngine.seedDefaultDefectPatterns(project.id),
    ]);

    return {
      projectId: project.id,
      analysis: analysisSummary,
      businessModel,
      riskReport: {
        overallRiskScore: riskReport.overallRiskScore,
        overallRiskLevel: riskReport.overallRiskLevel,
        topRisks: riskReport.topRisks.slice(0, 10),
      },
      coverage: {
        snapshotId: coverage.snapshot.id,
        overallScore: coverage.overallScore,
        metrics: coverage.metrics,
        blindSpotCount: coverage.blindSpots.length,
      },
      defectPatternsSeeded: patterns.length,
    };
  }

  /**
   * Marks a `BusinessRule` as human-approved ground truth so the Expected vs Actual
   * trust hierarchy elevates its confidence to HIGH.
   */
  public async approveBusinessRule(
    ruleId: string,
    approvedBy: string,
    note?: string
  ) {
    const existing = await prisma.businessRule.findUnique({
      where: { id: ruleId },
    });
    if (!existing) {
      throw new NotFoundException(`BusinessRule '${ruleId}' not found`);
    }
    const updated = await this.modelingEngine.approveBusinessRule(ruleId, approvedBy);
    if (note) {
      const meta =
        updated.metadataJson && typeof updated.metadataJson === 'object'
          ? (updated.metadataJson as Record<string, unknown>)
          : {};
      return prisma.businessRule.update({
        where: { id: updated.id },
        data: {
          metadataJson: { ...meta, approvalNote: note } as Prisma.InputJsonValue,
        },
      });
    }
    return updated;
  }

  /**
   * Invokes Engine ③ (`TestGenerationEngine`) to synthesize compiled, SHA-256
   * frozen Unified Test DSL suites for a project.
   */
  public async generateTestCases(
    projectId: string,
    options?: {
      strategies?: string[];
      prompt?: string;
      diffBaseRef?: string;
    }
  ) {
    const project = await this.projectService.resolveProject(projectId);
    const profile = this.projectService.extractTargetProfile(project);

    // Resolve git diff blast radius when caller supplies a base ref (`HEAD~1`, `origin/main`)
    // so Engine ③ prioritizes test generation on changed files and downstream APIs/pages.
    let diffImpactedNodeIds: string[] | undefined;
    if (options?.diffBaseRef) {
      const repoPath = project.repositories[0]?.localPath;
      if (repoPath && existsSync(repoPath)) {
        const diff = await this.intelligenceEngine.analyzeGitDiffImpact(
          project.id,
          repoPath,
          options.diffBaseRef
        );
        diffImpactedNodeIds = diff.impact.impactedNodeIds;
      }
    }

    // Invoke Engine ③ with targetProfile + active prevention patterns and persist frozen cases
    return this.testGenEngine.generateForProject({
      projectId: project.id,
      targetProfile: profile,
      strategies: options?.strategies as TestGenerationStrategyInput[] | undefined,
      diffImpactedNodeIds,
      prompt: options?.prompt,
      persist: true,
    });
  }

  /**
   * Generates targeted executable Test DSL cases for the project's top uncovered
   * coverage blind spots (`POST /api/v1/projects/:id/coverage/fill-blind-spots`).
   *
   * Two-tier execution path:
   * 1. Delegates to Engine ③'s first-class `TestGenerationEngine.generateForBlindSpots`
   *    when present so blind-spot probes inherit full Knowledge Graph auth & endpoint context.
   * 2. Falls back deterministically to synthesizing frozen API/UI/RBAC DSL cases
   *    from `CoverageSnapshot.blindSpotsJson` so the console CTA never dead-ends.
   *
   * @param projectId - Target project ID or slug
   * @param options.maxCases - Maximum targeted cases to synthesize (clamped to [1, 25])
   */
  public async fillCoverageBlindSpots(
    projectId: string,
    options?: { maxCases?: number }
  ): Promise<{
    generatedCount: number;
    blindSpotsProcessed: number;
    testCases: Array<TestCase & { assertions: unknown[] }>;
  }> {
    const project = await this.projectService.resolveProject(projectId);
    const profile = this.projectService.extractTargetProfile(project);
    // Clamp batch size so interactive UI blind-spot fills remain fast and bounded
    const maxCases = Math.max(1, Math.min(options?.maxCases ?? 8, 25));

    // Load latest coverage snapshot or compute a fresh baseline if none exists yet
    let snapshot = await prisma.coverageSnapshot.findFirst({
      where: { projectId: project.id },
      orderBy: { createdAt: 'desc' },
    });
    if (!snapshot) {
      const computed = await this.coverageCalculator.computeAndPersistSnapshot(project.id);
      snapshot = computed.snapshot;
    }

    // Normalize heterogeneous blind-spot JSON records into the canonical engine input shape
    const rawBlindSpots = Array.isArray(snapshot?.blindSpotsJson)
      ? (snapshot.blindSpotsJson as Array<Record<string, unknown>>)
      : [];

    const normalizedSpots = rawBlindSpots.slice(0, maxCases).map((b, idx) => ({
      dimension: String(b.dimension ?? 'api'),
      entityType: String(b.entityType ?? b.kind ?? 'API_ENDPOINT'),
      title: String(b.title ?? b.entityKey ?? b.name ?? `BlindSpot-${idx + 1}`),
      recommendation: typeof b.recommendation === 'string' ? b.recommendation : undefined,
    }));

    // Delegate directly to Engine ③'s strongly-typed `generateForBlindSpots` when blind spots exist
    if (normalizedSpots.length > 0) {
      const result = await this.testGenEngine.generateForBlindSpots({
        projectId: project.id,
        targetProfile: profile,
        blindSpots: normalizedSpots,
        maxCases,
        persist: true,
      });

      // Re-fetch persisted TestCases with relational assertions so UI renders full cards
      const codes = result.testCases
        .map((c) => c.code ?? c.dsl?.id)
        .filter((v): v is string => typeof v === 'string' && v.length > 0);

      const persisted = await prisma.testCase.findMany({
        where:
          codes.length > 0
            ? { projectId: project.id, code: { in: codes } }
            : { projectId: project.id, status: 'ACTIVE' },
        include: { assertions: true },
        orderBy: { updatedAt: 'desc' },
        take: maxCases,
      });

      return {
        generatedCount: result.generatedCount || persisted.length,
        blindSpotsProcessed: normalizedSpots.length,
        testCases: persisted,
      };
    }

    // Deterministic fallback: synthesize targeted executable DSL cases per blind spot.
    // Automatically prepend `actor.login` whenever the target profile configures an
    // authenticated actor so generated probes do not fail with spurious 401 responses.
    const primaryActor = profile.actors.find((a) => a.authStrategy?.type !== 'none');
    const apiBase =
      profile.endpoints.find((e) => e.kind === 'api')?.baseUrl ??
      project.environments[0]?.apiBaseUrl ??
      'http://127.0.0.1:4800/api/v1';
    const webBase =
      profile.endpoints.find((e) => e.kind === 'web')?.baseUrl ??
      project.environments[0]?.baseUrl ??
      apiBase;

    // Guarantee at least one executable baseline health probe on brand-new empty projects
    const targetSpots =
      normalizedSpots.length > 0
        ? normalizedSpots
        : [
            {
              dimension: 'api',
              entityType: 'API_ENDPOINT',
              title: '/health',
              recommendation: 'Verify baseline service availability',
            },
          ];

    const createdCases: Array<TestCase & { assertions: unknown[] }> = [];
    for (let i = 0; i < targetSpots.length; i += 1) {
      const spot = targetSpots[i];
      // Build deterministic uppercase code (`BLIND_<DIM>_<SLUG>`) to prevent duplicates across retries
      const slugToken = spot.title
        .replace(/[^a-zA-Z0-9]+/g, '_')
        .replace(/^_+|_+$/g, '')
        .toUpperCase()
        .slice(0, 24);
      const code = `BLIND_${spot.dimension.toUpperCase().slice(0, 6)}_${slugToken || i + 1}`;
      const isUi = /page|route|ui|action/i.test(`${spot.dimension} ${spot.entityType}`);
      const isPerm = /perm|rbac|security|role/i.test(`${spot.dimension} ${spot.entityType}`);

      const steps: TestDslDocument['steps'] = [];
      if (primaryActor) {
        // Authenticate before probing protected SPA routes or backend APIs
        steps.push({
          id: 'auth_login',
          action: 'actor.login',
          actor: primaryActor.id,
          params: {},
        });
      }

      if (isUi) {
        // Route/page blind spot -> exercise headless browser navigation
        const routePath = spot.title.startsWith('/') ? spot.title : '/';
        steps.push({
          id: 'visit_route',
          action: 'browser.goto',
          params: { url: `${webBase.replace(/\/$/, '')}${routePath}` },
          saveAs: 'pageRes',
        });
      } else {
        // API/permission/rule blind spot -> exercise authenticated HTTP GET probe
        const apiPath = spot.title.startsWith('/') ? spot.title : '/health';
        steps.push({
          id: 'probe_api',
          action: 'api.get',
          actor: primaryActor?.id,
          params: { url: `${apiBase.replace(/\/$/, '')}${apiPath}` },
          saveAs: 'apiRes',
        });
      }

      const dsl: TestDslDocument = parseTestDsl({
        id: code,
        version: '1.0',
        name: `Blind-Spot Probe [${spot.dimension}]: ${spot.title}`,
        description:
          spot.recommendation ??
          `Auto-generated blind-spot coverage case targeting ${spot.dimension} (${spot.title})`,
        strategy: isPerm
          ? 'SECURITY_ABUSE'
          : isUi
            ? 'AI_EXPLORATORY'
            : 'CONTRACT_SCHEMA',
        priority: isPerm ? 'P0' : 'P1',
        tags: ['blind-spot-fill', `dim:${spot.dimension}`],
        steps,
        assertions: [
          isUi
            ? {
                id: 'assert_ui_loaded',
                name: 'Target route renders without runtime crash',
                type: 'not_empty',
                layer: 'UI',
                priority: 'P1',
                target: '${pageRes.url}',
              }
            : {
                id: 'assert_api_reachable',
                name: 'Target endpoint responds without 5xx failure',
                type: 'http_status_in',
                layer: isPerm ? 'SECURITY_PERMISSION' : 'API',
                priority: isPerm ? 'P0' : 'P1',
                target: '${apiRes.status}',
                expected: [200, 201, 204, 400, 401, 403],
              },
        ],
      });

      const saved = await persistCompiledTestCase({
        projectId: project.id,
        dsl,
      });
      createdCases.push(saved);
    }

    return {
      generatedCount: createdCases.length,
      blindSpotsProcessed: targetSpots.length,
      testCases: createdCases,
    };
  }

  /**
   * Executes a single `TestCase` live through the full Runner Cluster and
   * 8-Layer Independent Oracle, persisting a lightweight `TestRun`,
   * `TestExecution`, and all `StepExecution` rows.
   */
  public async runSingleTestCase(
    caseId: string,
    options?: { triggeredBy?: string }
  ): Promise<SingleCaseExecutionResult> {
    const tc = await prisma.testCase.findUnique({
      where: { id: caseId },
      include: { assertions: true },
    });
    if (!tc) {
      throw new NotFoundException(`TestCase '${caseId}' not found`);
    }

    // Step 1: Parse the stored DSL payload and compile fresh to lock SHA-256 expectations
    const project = await this.projectService.resolveProject(tc.projectId);
    const profile = this.projectService.extractTargetProfile(project);
    const dsl = parseTestDsl(tc.dslJson ?? tc.dslYaml);
    const compiledPlan: CompiledExecutionPlan = compileTestDsl(dsl, {
      strictBindings: false,
    });

    // Create lightweight SINGLE_CASE TestRun + TestExecution records so step logs,
    // Oracle assertions, and captured screenshots attach to real relational foreign keys.
    const run = await prisma.testRun.create({
      data: {
        projectId: project.id,
        mode: 'SINGLE_CASE',
        prompt: `Single-case live run: ${tc.code}`,
        status: 'RUNNING',
        triggeredBy: options?.triggeredBy ?? 'platform-api',
        startedAt: new Date(),
      },
    });

    const execRecord = await prisma.testExecution.create({
      data: {
        testRunId: run.id,
        testCaseId: tc.id,
        verdict: 'INCONCLUSIVE',
        runnerName: compiledPlan.requiredRunners.join(','),
        frozenExpectationHash: compiledPlan.frozenExpectationHash,
        frozenHashVerified: false,
        startedAt: new Date(),
      },
    });

    // Build sandboxed runner registry enforcing targetProfile allowedHosts & read-only policies
    const registry = createDefaultRunnerRegistry({
      evidenceStore: this.evidenceStore,
      policyEngine: this.policyEngine,
      headless: true,
      allowedHosts: profile.policies.allowedHosts,
    });

    const primaryEnv = project.environments[0];
    const planResult = await executeCompiledPlan(compiledPlan, {
      targetProfile: profile,
      registry,
      evidenceStore: this.evidenceStore,
      policyEngine: this.policyEngine,
      projectId: project.id,
      runId: run.id,
      executionId: execRecord.id,
      testCaseId: tc.id,
      environment: primaryEnv
        ? {
            name: primaryEnv.name,
            baseUrl: primaryEnv.baseUrl ?? undefined,
            apiBaseUrl: primaryEnv.apiBaseUrl ?? undefined,
            readOnly: primaryEnv.readOnly,
          }
        : undefined,
      onEvent: async (ev) => {
        await this.emitRunEvent({
          testRunId: run.id,
          testExecutionId: execRecord.id,
          eventType: ev.eventType,
          source: ev.source,
          level: ev.level,
          message: ev.message,
          payload: ev.payload,
        });
      },
    });

    // Step 2: Persist every individual runner StepExecution trace row for
    // Console Web Execution Center timeline replay and post-mortem debugging.
    const persistedSteps: Array<Record<string, unknown>> = [];
    for (let i = 0; i < planResult.stepResults.length; i += 1) {
      const st = planResult.stepResults[i];
      const stepRow = await prisma.stepExecution.create({
        data: {
          testExecutionId: execRecord.id,
          stepIndex: i,
          stepId: st.stepId,
          action: st.action,
          runnerName: st.runner,
          verdict: st.verdict,
          outputJson: (st.output ?? null) as unknown as Prisma.InputJsonValue,
          errorJson: (st.error ?? null) as unknown as Prisma.InputJsonValue,
          durationMs: st.durationMs,
          startedAt: new Date(st.startedAt),
          finishedAt: new Date(st.finishedAt),
        },
      });
      persistedSteps.push(stepRow as unknown as Record<string, unknown>);
    }

    // Evaluate frozen SHA-256 expectations independently through the 8-layer Test Oracle.
    // Runners never self-grade; only TestOracleEngine determines the canonical 6-state verdict.
    const oracle = await this.oracleEngine.evaluate({
      compiledPlan,
      executionResult: planResult,
      targetProfile: profile,
      projectId: project.id,
      testRunId: run.id,
      testExecutionId: execRecord.id,
      persist: true,
    });

    // Persist final execution verdict, frozen-hash verification status, and diagnostic messages
    const updatedExec = await prisma.testExecution.update({
      where: { id: execRecord.id },
      data: {
        verdict: oracle.verdict,
        frozenHashVerified: oracle.frozenHashVerified,
        durationMs: planResult.durationMs,
        variablesJson: planResult.variables as Prisma.InputJsonValue,
        oracleSummaryJson: oracle as unknown as Prisma.InputJsonValue,
        errorMessage:
          oracle.verdict !== 'PASSED'
            ? oracle.assertionResults
                .filter((a) => !a.passed)
                .map((a) => a.message)
                .join('; ') || null
            : null,
        finishedAt: new Date(),
      },
      include: {
        testCase: {
          select: { id: true, code: true, name: true, strategy: true, priority: true },
        },
        stepExecutions: { orderBy: { stepIndex: 'asc' } },
        evidences: true,
      },
    });

    // Step 3: Close the lightweight SINGLE_CASE TestRun record and expose streamable
    // `/api/v1/evidences/:id/file` links alongside both Oracle summary key aliases.
    await prisma.testRun.update({
      where: { id: run.id },
      data: {
        status: oracle.verdict === 'PASSED' ? 'PASSED' : oracle.verdict === 'FAILED' ? 'FAILED' : 'COMPLETED',
        summaryJson: {
          mode: 'SINGLE_CASE',
          testCaseCode: tc.code,
          verdict: oracle.verdict,
          durationMs: planResult.durationMs,
        } as Prisma.InputJsonValue,
        finishedAt: new Date(),
      },
    });

    const evidenceLinks = updatedExec.evidences.map((e) => ({
      id: e.id,
      kind: e.kind,
      mimeType: e.mimeType,
      summary: e.summary,
      url: `/api/v1/evidences/${e.id}/file`,
    }));

    return {
      runId: run.id,
      execution: updatedExec as unknown as Record<string, unknown>,
      verdict: oracle.verdict,
      stepExecutions: persistedSteps,
      oracleSummary: oracle as unknown as Record<string, unknown>,
      oracleSummaryJson: oracle as unknown as Record<string, unknown>,
      evidenceUrls: evidenceLinks.map((e) => e.url),
      evidenceLinks,
      durationMs: planResult.durationMs,
      ...(updatedExec.errorMessage ? { errorMessage: updatedExec.errorMessage } : {}),
    };
  }

  /**
   * Re-runs a defect's linked regression `TestCase` (or compiles `shrunkReproDsl`)
   * live against the target SUT to verify whether the defect still reproduces
   * or has been resolved (`POST /api/v1/defects/:defectId/reverify`).
   */
  public async reverifyDefect(defectId: string): Promise<{
    defect: Record<string, unknown>;
    verdict: string;
    passed: boolean;
    executionId: string;
    assertionResults: unknown[];
    autoSuggestedStatus: string;
  }> {
    const defect = await prisma.defect.findUnique({
      where: { id: defectId },
      include: { regressionTestCase: true },
    });
    if (!defect) {
      throw new NotFoundException(`Defect '${defectId}' not found`);
    }

    const project = await this.projectService.resolveProject(defect.projectId);
    const profile = this.projectService.extractTargetProfile(project);

    // If no permanent regression case is linked yet, materialize one from `shrunkReproDsl`
    // so every re-verification produces a durable, hash-locked TestExecution trail.
    let targetCase = defect.regressionTestCase;
    if (!targetCase && defect.shrunkReproDsl) {
      const parsedDsl = parseTestDsl(defect.shrunkReproDsl);
      const saved = await persistCompiledTestCase({
        projectId: project.id,
        dsl: parsedDsl,
        isRegression: true,
      });
      targetCase = saved;
    }

    if (!targetCase) {
      throw new BadRequestException(
        `Defect '${defectId}' has neither a linked regressionTestCaseId nor a shrunkReproDsl to re-verify`
      );
    }

    // Execute the regression test live against the target SUT via runners + 8-layer Oracle
    const runResult = await this.runSingleTestCase(targetCase.id, {
      triggeredBy: `reverify:${defect.id}`,
    });

    // Interpret regression verdict into an operator triage recommendation:
    // - PASSED: the frozen assertion now holds -> bug no longer reproduces -> suggest `FIXED`.
    // - FAILED: the frozen assertion still fails -> bug confirmed live -> set `reproducedVerified=true`, suggest `CONFIRMED`.
    // - INCONCLUSIVE/INFRA_ERROR/BLOCKED: preserve current status without false promotion.
    const oracle = runResult.oracleSummary as {
      verdict: string;
      assertionResults?: unknown[];
    };
    const passed = runResult.verdict === 'PASSED';
    const stillReproduces = runResult.verdict === 'FAILED';
    const autoSuggestedStatus = passed
      ? 'FIXED'
      : stillReproduces
        ? 'CONFIRMED'
        : defect.status;

    const updatedDefect = await prisma.defect.update({
      where: { id: defect.id },
      data: {
        reproducedVerified: stillReproduces ? true : defect.reproducedVerified,
        regressionTestCaseId: targetCase.id,
      },
      include: {
        evidences: true,
        regressionTestCase: {
          select: { id: true, code: true, name: true, frozenExpectationHash: true },
        },
      },
    });

    return {
      defect: updatedDefect as unknown as Record<string, unknown>,
      verdict: runResult.verdict,
      passed,
      executionId: String(runResult.execution.id),
      assertionResults: oracle.assertionResults ?? [],
      autoSuggestedStatus,
    };
  }

  /**
   * Runs `QualityEvolutionEngine.scanHomologousRisks` for a defect category and
   * persists the generated homologous risk probes as active frozen `TestCase`s
   * while guaranteeing zero `(projectId, code, version)` collisions.
   */
  public async runHomologousScan(
    projectId: string,
    category: DefectCategory
  ): Promise<{
    category: DefectCategory;
    targets: unknown[];
    generatedCount: number;
    testCases: Array<TestCase & { assertions: unknown[] }>;
  }> {
    // Resolve project and run Engine ⑥'s Knowledge Graph homologous risk scanner.
    // Every candidate probe is compiled and saved via `persistCompiledTestCase` so
    // re-scans safely bump version rather than throwing unique-constraint errors.
    const project = await this.projectService.resolveProject(projectId);
    const scan = await this.evolutionEngine.scanHomologousRisks(project.id, category);

    const persistedCases: Array<TestCase & { assertions: unknown[] }> = [];
    for (const candidate of scan.generatedTests) {
      const saved = await persistCompiledTestCase({
        projectId: project.id,
        dsl: candidate.dsl,
      });
      persistedCases.push(saved);
    }

    return {
      category,
      targets: scan.homologousTargets,
      generatedCount: persistedCases.length,
      testCases: persistedCases,
    };
  }

  /**
   * Queues and launches a `TestRun` (either synchronously for CLI/tests or
   * asynchronously via `setImmediate` so HTTP returns immediately while the
   * console subscribes to live SSE updates).
   */
  public async launchTestRun(projectId: string, input: LaunchTestRunInput) {
    const project = await this.projectService.resolveProject(projectId);
    const mode = (input.mode ?? (input.prompt ? 'PROMPT_DRIVEN' : 'FULL')).toUpperCase();

    // Create a QUEUED TestRun immediately so callers receive a valid `run.id` to open
    // an SSE stream (`/api/v1/test-runs/:runId/stream`) before heavy execution begins.
    const run = await prisma.testRun.create({
      data: {
        projectId: project.id,
        mode,
        prompt: input.prompt,
        budgetJson: (input.budget ?? {
          maxDurationMs: 120_000,
          maxSteps: 100,
          maxTokens: 120_000,
        }) as Prisma.InputJsonValue,
        status: 'QUEUED',
        triggeredBy: input.triggeredBy ?? 'platform-api',
      },
    });

    // Emit initial RUN_QUEUED lifecycle frame to Postgres + Redis pub/sub
    await this.emitRunEvent({
      testRunId: run.id,
      eventType: 'RUN_QUEUED',
      source: 'platform-api',
      message: `Queued ${mode} test run for project '${project.name}'`,
      payload: { mode, prompt: input.prompt },
    });

    if (input.sync) {
      await this.executeRun(project.id, run.id, mode, input);
      return prisma.testRun.findUniqueOrThrow({
        where: { id: run.id },
        include: {
          executions: {
            include: {
              testCase: {
                select: { id: true, code: true, name: true, strategy: true, priority: true },
              },
            },
          },
          events: { orderBy: { timestamp: 'asc' } },
          evidences: true,
        },
      });
    }

    // Launch asynchronously so HTTP returns immediately and Console streams SSE live
    setImmediate(() => {
      void this.executeRun(project.id, run.id, mode, input).catch(() => undefined);
    });

    return run;
  }

  /**
   * Internal pipeline runner handling MUTATION, EXPLORATORY, CHANGE_IMPACT,
   * PROMPT_DRIVEN, and FULL test runs end-to-end.
   */
  private async executeRun(
    projectId: string,
    runId: string,
    mode: string,
    input: LaunchTestRunInput
  ): Promise<void> {
    const project = await this.projectService.resolveProject(projectId);
    const profile = this.projectService.extractTargetProfile(project);
    const startedMs = Date.now();

    await prisma.testRun.update({
      where: { id: runId },
      data: { status: 'RUNNING', startedAt: new Date() },
    });
    await this.emitRunEvent({
      testRunId: runId,
      eventType: 'RUN_STARTED',
      source: 'platform-api',
      message: `Started ${mode} execution pipeline`,
    });

    try {
      // ======================================================================
      // Pipeline Branch 1: Business Mutation Self-Evaluation (Engine ⑥)
      // Evaluates active frozen TestCases against business-semantic mutants to
      // uncover weak assertions and oracle blind spots.
      // ======================================================================
      if (mode === 'MUTATION') {
        const mutRes = await this.evolutionEngine.runBusinessMutationEvaluation({
          projectId: project.id,
          testRunId: runId,
          targetProfile: profile,
          persist: true,
        });
        const cov = await this.coverageCalculator.computeAndPersistSnapshot(
          project.id,
          runId
        );
        const summary = {
          mode,
          mutationScore: mutRes.mutationScore,
          killedMutants: mutRes.killedMutants,
          totalMutants: mutRes.totalMutants,
          coverageOverallScore: cov.overallScore,
          durationMs: Math.max(1, Date.now() - startedMs),
        };
        await prisma.testRun.update({
          where: { id: runId },
          data: {
            status: 'COMPLETED',
            summaryJson: summary as unknown as Prisma.InputJsonValue,
            finishedAt: new Date(),
          },
        });
        await this.emitRunEvent({
          testRunId: runId,
          eventType: 'RUN_COMPLETED',
          source: 'engine-evolution',
          message: `Mutation self-eval completed: ${mutRes.mutationScore.toFixed(1)}% kill score`,
          payload: summary,
        });
        return;
      }

      // ======================================================================
      // Pipeline Branch 2: Multi-Persona Stateful Autonomous Exploration (Engine ④)
      // Loads high-trust expected BusinessRules + PermissionPolicies, derives
      // profile/DB-driven RBAC roleExpectations, wires live defaultModelGateway
      // via createGatewayLlmClient, forwards LLM_DECISION / LLM_SEMANTIC_AUDIT
      // events to Redis SSE, auto-promotes CRITICAL/HIGH anomalies into the
      // fingerprint-deduplicated Defect Center, and persists llmUsage +
      // llmInsights + explorationGraph into TestRun.summaryJson.
      // ======================================================================
      if (mode === 'EXPLORATORY') {
        // Seed SPA exploration frontier with safe non-parameterized routes discovered by Engine ①
        const seedRoutes = await loadSeedRoutesFromKnowledgeGraph(project.id);
        const llmClient = createGatewayLlmClient(defaultModelGateway);
        // Load up to 25 top expected BusinessRules + PermissionPolicy summaries & role expectations
        const { businessRulesContext, roleExpectations } =
          await loadExplorationLlmContext(project.id, profile);
        const maxSteps = input.budget?.maxSteps ?? 12;
        const maxLlmCalls = computeExplorationMaxLlmCalls(
          maxSteps,
          input.budget?.maxTokens
        );
        const maxDurationMs =
          input.budget?.maxDurationMs ??
          (llmClient.isRemoteActive() ? 120_000 : 45_000);

        const exploration = await this.explorationEngine.explore({
          projectId: project.id,
          testRunId: runId,
          targetProfile: profile,
          seedRoutes,
          personas: input.personas,
          strategy: input.explorationStrategy ?? 'COVERAGE_GUIDED',
          maxSteps,
          maxDurationMs,
          llmClient,
          businessRulesContext,
          roleExpectations,
          maxLlmCalls,
          evidenceStore: this.evidenceStore,
          policyEngine: this.policyEngine,
          headless: true,
          onEvent: async (ev) => {
            // Forward LLM_DECISION and LLM_SEMANTIC_AUDIT frames directly to ExecutionEvent + SSE
            const isLlmEvent =
              ev.eventType === 'LLM_DECISION' ||
              ev.eventType === 'LLM_SEMANTIC_AUDIT';
            await this.emitRunEvent({
              testRunId: runId,
              eventType: ev.eventType,
              source: isLlmEvent ? 'model-gateway' : 'engine-exploration',
              level: ev.eventType === 'ANOMALY_DETECTED' ? 'WARN' : 'INFO',
              message: ev.message,
              payload: ev.payload,
            });
          },
        });

        // Index observed state URLs by fingerprint so repro DSL targets the exact rendered URL
        const stateUrlByFingerprint = new Map(
          exploration.states.map((st) => [st.fingerprint, st.url])
        );
        const promotedDefectIds = new Set<string>();
        let defectsCreatedCount = 0;
        let defectsDeduplicatedCount = 0;

        // Auto-persist every CRITICAL/HIGH anomaly into the fingerprint-deduplicated Defect Center
        // (annotating promoted anomalies with defectId for Console Web quick navigation).
        const annotatedAnomalies = [];
        for (const anomaly of exploration.anomalies) {
          if (isHighPriorityExplorationAnomaly(anomaly)) {
            const defectRes = await this.evolutionEngine.analyzeAndRecordDefect(
              buildExplorationAnomalyDefectInput({
                projectId: project.id,
                testRunId: runId,
                anomaly,
                stateUrl: stateUrlByFingerprint.get(anomaly.stateFingerprint),
                targetProfile: profile,
                roleExpectations,
                llmClient,
              })
            );
            if (defectRes.defectId) {
              promotedDefectIds.add(defectRes.defectId);
              if (defectRes.deduplicated) {
                defectsDeduplicatedCount += 1;
              } else {
                defectsCreatedCount += 1;
              }
              annotatedAnomalies.push({
                ...anomaly,
                defectId: defectRes.defectId,
                promotedToDefect: true,
              });
              continue;
            }
          }
          annotatedAnomalies.push(anomaly);
        }

        // Persist exploration states/transitions/anomalies + LLM telemetry BEFORE computing coverage
        // so CoverageCalculator's exploration feedback loop can credit visited routes & actions.
        const initialSummary = {
          mode,
          stepsExecuted: exploration.stepsExecuted,
          uniqueStatesDiscovered: exploration.uniqueStatesDiscovered,
          transitionsExplored: exploration.transitionsExplored,
          anomaliesDetected: exploration.anomaliesDetected,
          defectsCreatedCount,
          defectsDeduplicatedCount,
          defectsPromotedCount: promotedDefectIds.size,
          defectIds: Array.from(promotedDefectIds),
          states: exploration.states,
          transitions: exploration.transitions,
          anomalies: annotatedAnomalies,
          seedRoutesUsed:
            exploration.seedRoutesUsed.length > 0
              ? exploration.seedRoutesUsed
              : seedRoutes,
          llmUsage: exploration.llmUsage,
          llmInsights: exploration.llmInsights,
          durationMs: Math.max(1, Date.now() - startedMs),
        };
        // Persist initial exploratory graph before running CoverageCalculator
        await prisma.testRun.update({
          where: { id: runId },
          data: {
            status: exploration.anomaliesDetected > 0 ? 'FAILED' : 'PASSED',
            summaryJson: initialSummary as unknown as Prisma.InputJsonValue,
            finishedAt: new Date(),
          },
        });

        // Recompute 14-dimension coverage snapshot crediting newly explored SPA states
        const cov = await this.coverageCalculator.computeAndPersistSnapshot(
          project.id,
          runId
        );

        // Merge resulting overall coverage score into TestRun.summaryJson and notify SSE clients
        const summary = {
          ...initialSummary,
          coverageOverallScore: cov.overallScore,
        };
        await prisma.testRun.update({
          where: { id: runId },
          data: {
            summaryJson: summary as unknown as Prisma.InputJsonValue,
          },
        });

        await this.emitRunEvent({
          testRunId: runId,
          eventType: 'RUN_COMPLETED',
          source: 'engine-exploration',
          message: `Exploration completed: ${exploration.uniqueStatesDiscovered} states, ${exploration.anomaliesDetected} anomalies, ${exploration.llmUsage.totalTokens} tokens`,
          payload: {
            mode,
            stepsExecuted: exploration.stepsExecuted,
            uniqueStatesDiscovered: exploration.uniqueStatesDiscovered,
            transitionsExplored: exploration.transitionsExplored,
            anomaliesDetected: exploration.anomaliesDetected,
            defectsCreatedCount,
            defectsPromotedCount: promotedDefectIds.size,
            llmUsage: exploration.llmUsage,
            coverageOverallScore: cov.overallScore,
          },
        });
        return;
      }

      // ======================================================================
      // Pipeline Branch 3: Full / Diff / Prompt-Driven / Single-Case DSL Suite
      // Stage A: QA Supervisor intent decomposition via shared defaultModelGateway
      //          (REASONING tier) whenever mode is PROMPT_DRIVEN or prompt is set.
      // Stage B: Optional Git diff impact radius calculation (CHANGE_IMPACT).
      // Stage C: Frozen DSL synthesis (Engine ③) -> Runner execution -> 8-Layer
      //          Independent Oracle (Engine ⑤) -> LLM-enriched Defect recording
      //          (Engine ⑥) -> 14-Dim Coverage & Release Gate check.
      // ======================================================================
      const suiteLlmClient = createGatewayLlmClient(defaultModelGateway);
      const suiteUsageBefore = defaultModelGateway.getUsageSummary();
      const suiteLlmInsights: Array<Record<string, unknown>> = [];

      // Supervisor intent planning via shared defaultModelGateway (REASONING tier)
      let effectiveStrategies = input.strategies;
      let runReleaseGateAfter = false;
      const effectivePrompt =
        input.prompt && input.prompt.trim().length > 0
          ? input.prompt.trim()
          : mode === 'PROMPT_DRIVEN'
            ? `对项目 ${project.name} 执行全面质量保障验证与核心风险排查`
            : '';

      if (effectivePrompt.length > 0) {
        const planBefore = defaultModelGateway.getUsageSummary();
        const planStartedMs = Date.now();
        const supervisor = createQaSupervisorAgent();
        // Inject shared defaultModelGateway so active remote DeepSeek/OpenAI config is used
        const planRes = await supervisor.execute(
          { projectId: project.id, prompt: effectivePrompt },
          createAgentContext({
            projectId: project.id,
            runId,
            modelGateway: defaultModelGateway,
            budget: input.budget,
          })
        );
        const planAfter = defaultModelGateway.getUsageSummary();
        const activeProvider = defaultModelGateway.resolveProvider();
        const reasoningModel = defaultModelGateway.resolveModelForTier(
          activeProvider,
          'REASONING'
        );
        const planTokens = Math.max(0, planAfter.totalTokens - planBefore.totalTokens);
        const planPromptTokens = Math.max(0, planAfter.promptTokens - planBefore.promptTokens);
        const planCompletionTokens = Math.max(
          0,
          planAfter.completionTokens - planBefore.completionTokens
        );
        const planFallbackUsed =
          planAfter.byProvider['local-heuristic'].requests >
          planBefore.byProvider['local-heuristic'].requests;

        if (planRes.status === 'SUCCEEDED' && planRes.output) {
          if (!effectiveStrategies || effectiveStrategies.length === 0) {
            effectiveStrategies = planRes.output.plan.strategies;
          }
          runReleaseGateAfter = planRes.output.plan.stages.includes('release-check');
          suiteLlmInsights.push({
            step: 1,
            kind: 'PLANNING',
            route: '/supervisor',
            actorRole: 'qa-supervisor',
            model: reasoningModel,
            provider: activeProvider.kind,
            fallbackUsed: planFallbackUsed,
            latencyMs: Math.max(1, Date.now() - planStartedMs),
            promptTokens: planPromptTokens,
            completionTokens: planCompletionTokens,
            totalTokens: planTokens,
            summary: planRes.output.plan.intentSummary,
            timestamp: new Date().toISOString(),
          });
          await this.emitRunEvent({
            testRunId: runId,
            eventType: 'SUPERVISOR_PLANNED',
            source: 'qa-supervisor',
            message: planRes.output.plan.intentSummary,
            payload: {
              stages: planRes.output.plan.stages,
              strategies: planRes.output.plan.strategies,
              assignedRoles: planRes.output.assignedRoles,
              model: reasoningModel,
              totalTokens: planTokens,
            },
          });
        }
      }

      let diffImpactedNodeIds: string[] | undefined;
      if (mode === 'CHANGE_IMPACT' || input.diffBaseRef) {
        const repoPath = project.repositories[0]?.localPath;
        if (repoPath && existsSync(repoPath)) {
          const diff = await this.intelligenceEngine.analyzeGitDiffImpact(
            project.id,
            repoPath,
            input.diffBaseRef ?? 'HEAD~1'
          );
          diffImpactedNodeIds = diff.impact.impactedNodeIds;
          await this.emitRunEvent({
            testRunId: runId,
            eventType: 'DIFF_IMPACT_COMPUTED',
            source: 'engine-intelligence',
            message: `Diff impact: ${diff.changedFiles.length} changed files -> ${diffImpactedNodeIds.length} impacted nodes`,
          });
        }
      }

      // Execute either the explicitly requested single TestCase (`REG_*` / `TC_*`) or
      // synthesize fresh strategy cases while guaranteeing active `isRegression: true`
      // historical defect guards remain in FULL / CHANGE_IMPACT suites.
      let cases: TestCase[];
      if (input.singleCaseCode) {
        cases = await prisma.testCase.findMany({
          where: {
            projectId: project.id,
            OR: [{ code: input.singleCaseCode }, { id: input.singleCaseCode }],
          },
          orderBy: { version: 'desc' },
          take: 1,
        });
      } else {
        const genRes = await this.testGenEngine.generateForProject({
          projectId: project.id,
          targetProfile: profile,
          strategies: effectiveStrategies as TestGenerationStrategyInput[] | undefined,
          diffImpactedNodeIds,
          prompt: input.prompt,
          persist: true,
        });

        await this.emitRunEvent({
          testRunId: runId,
          eventType: 'TEST_CASES_GENERATED',
          source: 'engine-test-generation',
          message: `Synthesized ${genRes.testCasesCreated} frozen test cases`,
          payload: {
            strategies: genRes.strategiesUsed,
            testCasesCreated: genRes.testCasesCreated,
          },
        });

        const maxCases = input.maxCases ?? 12;
        const shouldForceRegressions =
          mode === 'FULL' || mode === 'CHANGE_IMPACT' || mode === 'REGRESSION';

        // Always load active historical-defect regression guards (`isRegression: true`)
        // ahead of general suite cases during FULL / CHANGE_IMPACT runs so recorded bugs
        // remain continuously guarded against recurrence.
        const [generalCases, regressionCases] = await Promise.all([
          prisma.testCase.findMany({
            where: { projectId: project.id, status: 'ACTIVE' },
            orderBy: [{ priority: 'asc' }, { updatedAt: 'desc' }],
            take: maxCases,
          }),
          shouldForceRegressions
            ? prisma.testCase.findMany({
                where: { projectId: project.id, status: 'ACTIVE', isRegression: true },
                orderBy: [{ priority: 'asc' }, { updatedAt: 'desc' }],
              })
            : Promise.resolve([]),
        ]);

        // Deduplicate regression guards ahead of general cases without dropping any guard
        // even when `regressionCases.length` exceeds `maxCases`.
        if (shouldForceRegressions && regressionCases.length > 0) {
          const seenIds = new Set<string>();
          const merged: TestCase[] = [];
          for (const rc of regressionCases) {
            if (!seenIds.has(rc.id)) {
              seenIds.add(rc.id);
              merged.push(rc);
            }
          }
          const targetCount = Math.max(maxCases, merged.length);
          for (const gc of generalCases) {
            if (merged.length >= targetCount) break;
            if (!seenIds.has(gc.id)) {
              seenIds.add(gc.id);
              merged.push(gc);
            }
          }
          cases = merged;
        } else {
          cases = generalCases;
        }
      }

      // Build sandboxed runner registry enforcing TargetProfile allowedHosts & read-only SQL
      const registry = createDefaultRunnerRegistry({
        evidenceStore: this.evidenceStore,
        policyEngine: this.policyEngine,
        headless: true,
        allowedHosts: profile.policies.allowedHosts,
      });

      // Track 6-state Oracle verdicts independently from raw runner step outcomes
      const verdictCounts: Record<string, number> = {
        PASSED: 0,
        FAILED: 0,
        INCONCLUSIVE: 0,
        BLOCKED: 0,
        INFRA_ERROR: 0,
        FLAKY: 0,
      };
      let defectsRecorded = 0;
      const primaryEnv = project.environments[0];
      const maxDurationMs = input.budget?.maxDurationMs ?? 120_000;

      // Execute each frozen TestCase sequentially under wall-clock budget protection.
      // Every case compiles fresh to lock its SHA-256 frozenExpectationHash before execution.
      for (const tc of cases) {
        if (Date.now() - startedMs > maxDurationMs) {
          // Enforce hard duration ceiling to prevent runaway browser/network runs
          await this.emitRunEvent({
            testRunId: runId,
            eventType: 'BUDGET_STOP',
            source: 'platform-api',
            level: 'WARN',
            message: `Stopped run at duration budget (${maxDurationMs}ms)`,
          });
          break;
        }

        // Parse & compile DSL to obtain required runner bindings and frozen expectation digest
        const dsl = parseTestDsl(tc.dslJson ?? tc.dslYaml);
        const compiledPlan: CompiledExecutionPlan = compileTestDsl(dsl, {
          strictBindings: false,
        });

        const execRecord = await prisma.testExecution.create({
          data: {
            testRunId: runId,
            testCaseId: tc.id,
            verdict: 'INCONCLUSIVE',
            runnerName: compiledPlan.requiredRunners.join(','),
            frozenExpectationHash: compiledPlan.frozenExpectationHash,
            frozenHashVerified: false,
            startedAt: new Date(),
          },
        });

        const planResult = await executeCompiledPlan(compiledPlan, {
          targetProfile: profile,
          registry,
          evidenceStore: this.evidenceStore,
          policyEngine: this.policyEngine,
          projectId: project.id,
          runId,
          executionId: execRecord.id,
          testCaseId: tc.id,
          environment: primaryEnv
            ? {
                name: primaryEnv.name,
                baseUrl: primaryEnv.baseUrl ?? undefined,
                apiBaseUrl: primaryEnv.apiBaseUrl ?? undefined,
                readOnly: primaryEnv.readOnly,
              }
            : undefined,
          onEvent: async (ev) => {
            await this.emitRunEvent({
              testRunId: runId,
              testExecutionId: execRecord.id,
              eventType: ev.eventType,
              source: ev.source,
              level: ev.level,
              message: ev.message,
              payload: ev.payload,
            });
          },
        });

        // Persist every runner step into relational StepExecution for UI timeline inspection
        for (let i = 0; i < planResult.stepResults.length; i += 1) {
          const st = planResult.stepResults[i];
          await prisma.stepExecution.create({
            data: {
              testExecutionId: execRecord.id,
              stepIndex: i,
              stepId: st.stepId,
              action: st.action,
              runnerName: st.runner,
              verdict: st.verdict,
              outputJson: (st.output ?? null) as unknown as Prisma.InputJsonValue,
              errorJson: (st.error ?? null) as unknown as Prisma.InputJsonValue,
              durationMs: st.durationMs,
              startedAt: new Date(st.startedAt),
              finishedAt: new Date(st.finishedAt),
            },
          });
        }

        // Independent 8-layer Oracle evaluation verifying SHA-256 frozen expectations
        // and deriving the canonical 6-state verdict without trusting runner self-reports.
        const oracle = await this.oracleEngine.evaluate({
          compiledPlan,
          executionResult: planResult,
          targetProfile: profile,
          projectId: project.id,
          testRunId: runId,
          testExecutionId: execRecord.id,
          persist: true,
        });

        verdictCounts[oracle.verdict] = (verdictCounts[oracle.verdict] ?? 0) + 1;

        await prisma.testExecution.update({
          where: { id: execRecord.id },
          data: {
            verdict: oracle.verdict,
            frozenHashVerified: oracle.frozenHashVerified,
            durationMs: planResult.durationMs,
            variablesJson: planResult.variables as Prisma.InputJsonValue,
            oracleSummaryJson: oracle as unknown as Prisma.InputJsonValue,
            errorMessage:
              oracle.verdict !== 'PASSED'
                ? oracle.assertionResults
                    .filter((a) => !a.passed)
                    .map((a) => a.message)
                    .join('; ') || null
                : null,
            finishedAt: new Date(),
          },
        });

        // Record structured defect evidence chains ONLY for true `FAILED` verdicts
        // (never conflating INFRA_ERROR, BLOCKED, or INCONCLUSIVE with product bugs).
        if (oracle.verdict === 'FAILED') {
          const firstFail = oracle.assertionResults.find((a) => !a.passed);
          // Map failing Oracle layer to canonical DefectCategory for pattern matching
          const category: DefectCategory =
            firstFail?.layer === 'SECURITY_PERMISSION'
              ? 'SECURITY_PERMISSION'
              : firstFail?.layer === 'CONTRACT'
                ? 'API_CONTRACT'
                : firstFail?.layer === 'DATABASE'
                  ? 'DATA_INTEGRITY'
                  : firstFail?.layer === 'BUSINESS_INVARIANT'
                    ? 'BUSINESS_RULE_VIOLATION'
                    : 'FUNCTIONAL';

          await this.evolutionEngine.analyzeAndRecordDefect({
            projectId: project.id,
            testRunId: runId,
            testExecutionId: execRecord.id,
            title: `[${tc.code}] ${tc.name} failed`,
            description: firstFail?.message,
            category,
            severity: tc.priority === 'P0' ? 'CRITICAL' : 'HIGH',
            oracleLayer: firstFail?.layer,
            expectedBehavior: JSON.stringify(firstFail?.expected ?? 'PASS'),
            actualBehavior: JSON.stringify(firstFail?.actual ?? firstFail?.message ?? 'FAIL'),
            rawSteps: dsl.steps,
            failingDsl: dsl,
            llmClient: suiteLlmClient,
            persist: true,
          });
          defectsRecorded += 1;
        }
      }

      // Stage D: Refresh 14-dimension coverage snapshot from newly executed tests
      const cov = await this.coverageCalculator.computeAndPersistSnapshot(
        project.id,
        runId
      );

      // Stage E: Optionally run formal Release Readiness Gate for PR_GATE or
      // supervisor-planned release workflows before finalizing TestRun status.
      let releaseVerdict: string | undefined;
      if (runReleaseGateAfter || mode === 'PR_GATE') {
        const decision = await this.evolutionEngine.evaluateReleaseDecision(
          project.id,
          runId,
          profile.releaseGates,
          true
        );
        releaseVerdict = decision.verdict;
      }

      // Compute terminal TestRun status: any assertion failure or infra error marks FAILED
      const finalStatus =
        verdictCounts.FAILED > 0 || verdictCounts.INFRA_ERROR > 0
          ? 'FAILED'
          : verdictCounts.PASSED > 0
            ? 'PASSED'
            : 'COMPLETED';

      // Capture live LLM token usage accumulated during supervisor planning & defect enrichment
      const suiteUsageAfter = defaultModelGateway.getUsageSummary();
      const activeProvider = defaultModelGateway.resolveProvider();
      const activeReasoningModel = defaultModelGateway.resolveModelForTier(
        activeProvider,
        'REASONING'
      );
      const suiteLlmUsage = computeGatewayUsageDelta(
        suiteUsageBefore,
        suiteUsageAfter,
        activeReasoningModel
      );

      const summary = {
        mode,
        totalExecuted: cases.length,
        verdictCounts,
        defectsRecorded,
        coverageOverallScore: cov.overallScore,
        ...(releaseVerdict ? { releaseVerdict } : {}),
        ...(suiteLlmUsage.calls > 0 ? { llmUsage: suiteLlmUsage } : {}),
        ...(suiteLlmInsights.length > 0 ? { llmInsights: suiteLlmInsights } : {}),
        durationMs: Math.max(1, Date.now() - startedMs),
      };

      // Persist final run summary and broadcast RUN_COMPLETED over Redis/SSE so
      // subscribed Console Web live-log views close cleanly without hanging.
      await prisma.testRun.update({
        where: { id: runId },
        data: {
          status: finalStatus,
          summaryJson: summary as unknown as Prisma.InputJsonValue,
          finishedAt: new Date(),
        },
      });

      await this.emitRunEvent({
        testRunId: runId,
        eventType: 'RUN_COMPLETED',
        source: 'platform-api',
        message: `Run completed with status ${finalStatus} (${verdictCounts.PASSED}/${cases.length} passed)`,
        payload: summary,
      });
    } catch (error) {
      // Capture unhandled pipeline exceptions into TestRun.status='ERROR' + RUN_FAILED SSE frame
      const msg = error instanceof Error ? error.message : String(error);
      await prisma.testRun.update({
        where: { id: runId },
        data: {
          status: 'ERROR',
          summaryJson: { error: msg } as Prisma.InputJsonValue,
          finishedAt: new Date(),
        },
      });
      await this.emitRunEvent({
        testRunId: runId,
        eventType: 'RUN_FAILED',
        source: 'platform-api',
        level: 'ERROR',
        message: msg,
      });
    }
  }

  /**
   * Executes business-semantic mutation self-evaluation across all active frozen
   * TestCases, persists the resulting `MutationRun`, and refreshes 14-dim coverage.
   */
  public async runMutationSelfEval(projectId: string, targetScope?: string) {
    // Hydrate target profile, ensure canonical defect patterns exist, execute
    // Engine ⑥'s 12-mutant business-semantic evaluation, and refresh 14-dim coverage.
    const project = await this.projectService.resolveProject(projectId);
    const profile = this.projectService.extractTargetProfile(project);
    await this.evolutionEngine.seedDefaultDefectPatterns(project.id);

    const evalResult = await this.evolutionEngine.runBusinessMutationEvaluation({
      projectId: project.id,
      targetProfile: profile,
      targetScope,
      persist: true,
    });
    await this.coverageCalculator.computeAndPersistSnapshot(project.id);

    // Return the hydrated Prisma MutationRun row when persisted so Console Web renders IDs directly
    if (evalResult.mutationRunId) {
      const record = await prisma.mutationRun.findUnique({
        where: { id: evalResult.mutationRunId },
      });
      if (record) {
        return record;
      }
    }
    return evalResult;
  }

  /**
   * Evaluates and persists a formal `ReleaseDecision` (`ALLOW` | `WARN` | `BLOCK`)
   * using project-configured `releaseGates` thresholds, 14-dim coverage, business
   * rule drift, open defects, and the latest `SecurityAuditRun` compliance verdict.
   */
  public async runReleaseCheck(projectId: string, testRunId?: string) {
    const project = await this.projectService.resolveProject(projectId);
    const profile = this.projectService.extractTargetProfile(project);
    const decision = await this.evolutionEngine.evaluateReleaseDecision(
      project.id,
      testRunId,
      profile.releaseGates,
      true
    );

    if (decision.record) {
      return {
        ...decision.record,
        qualityScore: decision.qualityScore,
      };
    }
    return decision;
  }
}

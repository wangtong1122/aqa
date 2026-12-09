import { existsSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { createAgentContext } from '@aqa/agent-sdk';
import { createQaSupervisorAgent } from '@aqa/agent-supervisor';
import { CoverageCalculator } from '@aqa/coverage-core';
import { prisma, type Prisma, type TestCase } from '@aqa/database';
import { compileTestDsl, type CompiledExecutionPlan } from '@aqa/dsl-compiler';
import { BusinessModelingEngine } from '@aqa/engine-business-model';
import {
  QualityEvolutionEngine,
  type MutationEvaluationRunResult,
  type ReleaseGateEvaluationResult,
} from '@aqa/engine-evolution';
import {
  AutonomousExplorationEngine,
  type ExplorationStrategy,
  type ExplorationSummary,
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
import {
  parseTargetProfile,
  serializeTargetProfileToYaml,
  type DefectCategory,
  type ExplorationPersona,
  type RunMode,
  type TargetProfile,
} from '@aqa/shared-types';
import { parseTestDsl } from '@aqa/test-dsl';
import {
  buildExplorationAnomalyDefectInput,
  computeExplorationMaxLlmCalls,
  computeGatewayUsageDelta,
  createGatewayLlmClient,
  hydrateActiveModelGatewayFromDb,
  isHighPriorityExplorationAnomaly,
  loadExplorationLlmContext,
} from './gateway-llm-client';
import {
  DEFAULT_TEMPORAL_RETRY_POLICY,
  DurableExecutionStore,
  TEMPORAL_WORKFLOW_NAMES,
  computeIdempotencyKey,
  withRetry,
  type WorkflowBudgetConfig,
} from './temporal';

/**
 * Options controlling an end-to-end test suite workflow execution.
 * Supports full-project suites, git-diff change-impact suites, natural-language
 * prompt-driven runs, and targeted single-case/regression runs (`singleCaseCode`).
 */
export interface RunTestSuiteOptions {
  /** Execution mode (`FULL | CHANGE_IMPACT | REGRESSION | PROMPT_DRIVEN | PR_GATE`). */
  mode?: RunMode;
  /** Optional natural-language QA goal forwarded into TestGenerationEngine. */
  prompt?: string;
  /** Optional subset of the 9 test generation strategies to execute. */
  strategies?: readonly TestGenerationStrategyInput[];
  /** Git base ref (`HEAD~1`, `origin/main`) for CHANGE_IMPACT blast-radius calculation. */
  diffBaseRef?: string;
  /** When set, executes only the matching TestCase code (or ID), e.g. `REG_*` regression verification. */
  singleCaseCode?: string;
  /** Hard duration, step, token, and retry budgets enforced during execution. */
  budget?: WorkflowBudgetConfig;
  /** Optional pre-created `TestRun.id` to resume or attach checkpointed events onto. */
  testRunId?: string;
  /** Soft cap on general suite cases executed (mandatory active `isRegression` cases are never dropped). */
  maxCasesToExecute?: number;
  /** Audit caller identifier persisted into `TestRun.triggeredBy`. */
  triggeredBy?: string;
  /** Optional idempotency salt used to derive the SHA-256 workflow lock key. */
  idempotencyKey?: string;
}

/**
 * Options controlling multi-persona stateful autonomous UI exploration.
 */
export interface RunDeepExplorationOptions {
  /** Autonomous exploration personas active during browser traversal. */
  personas?: readonly ExplorationPersona[];
  /** Frontier search heuristic (`BFS | DFS | COVERAGE_GUIDED | RISK_GUIDED | BEAM_SEARCH`). */
  strategy?: ExplorationStrategy;
  /** Maximum exploration interaction steps per run. */
  maxSteps?: number;
  /** Optional token ceiling used to bound LLM planning & semantic audit calls. */
  maxTokens?: number;
  /** Hard wall-clock ceiling in milliseconds. */
  maxDurationMs?: number;
  /** Explicit starting URLs overriding default TargetProfile web endpoints. */
  entryUrls?: string[];
  /** Explicit seed routes to combine with Knowledge Graph discovered ROUTE nodes. */
  seedRoutes?: string[];
  /** Optional pre-created `TestRun.id` to update in place. */
  testRunId?: string;
  /** Audit caller identifier persisted into `TestRun.triggeredBy`. */
  triggeredBy?: string;
}

/**
 * Queries non-parameterized safe UI routes (`ROUTE` / `PAGE` KnowledgeNodes)
 * so autonomous SPA exploration covers real discovered routes beyond `/` while
 * skipping auth, error, and dynamic `:param` paths.
 */
async function discoverSafeSeedRoutes(projectId: string): Promise<string[]> {
  const nodes = await prisma.knowledgeNode.findMany({
    where: {
      projectId,
      nodeType: { in: ['ROUTE', 'PAGE', 'UI_PAGE', 'VUE_PAGE'] },
    },
    select: { label: true, propertiesJson: true },
    take: 80,
  });

  const routes = new Set<string>();
  for (const node of nodes) {
    const props = (node.propertiesJson ?? {}) as Record<string, unknown>;
    const candidate = String(props.route ?? props.path ?? node.label ?? '').trim();
    if (!candidate.startsWith('/')) continue;
    if (/[:*{}]/.test(candidate)) continue;
    if (/login|logout|404|403|500|error|redirect/i.test(candidate)) continue;
    routes.add(candidate);
    if (routes.size >= 20) break;
  }
  return Array.from(routes);
}

/**
 * Merges mandatory active historical-defect regression cases (`isRegression: true`,
 * `status: 'ACTIVE'`) ahead of general suite cases for `FULL` and `CHANGE_IMPACT`
 * runs, deduplicating by `id` while ensuring regression guards are never evicted
 * by `maxCases` caps.
 *
 * @param generalCases - Priority-ordered active test cases selected for the suite
 * @param regressionCases - Active `isRegression: true` cases protecting historical defects
 * @param mode - Active `RunMode` (`FULL`, `CHANGE_IMPACT`, `SMOKE`, etc.)
 * @param maxCases - Soft ceiling applied to non-regression cases
 * @returns Deduplicated ordered list with mandatory regression cases placed first
 */
export function mergeActiveRegressionCases<T extends Pick<TestCase, 'id' | 'isRegression'>>(
  generalCases: readonly T[],
  regressionCases: readonly T[],
  mode: string,
  maxCases: number
): T[] {
  const normalizedMode = mode.toUpperCase();
  const forceRegressions =
    normalizedMode === 'FULL' ||
    normalizedMode === 'CHANGE_IMPACT' ||
    normalizedMode === 'REGRESSION';

  if (!forceRegressions) {
    return generalCases.slice(0, maxCases);
  }

  // Always preserve every active historical-defect regression test first so manually
  // recorded postmortems are continuously guarded on every FULL / CHANGE_IMPACT run.
  const merged: T[] = [];
  const seenIds = new Set<string>();
  for (const regCase of regressionCases) {
    if (seenIds.has(regCase.id)) continue;
    seenIds.add(regCase.id);
    merged.push(regCase);
  }

  // Fill remaining capacity with general suite cases without duplicating regression IDs
  const targetTotal = Math.max(maxCases, merged.length);
  for (const tc of generalCases) {
    if (merged.length >= targetTotal) break;
    if (seenIds.has(tc.id)) continue;
    seenIds.add(tc.id);
    merged.push(tc);
  }

  return merged;
}

/**
 * Durable workflow orchestrator coordinating all 6 AQA Core Engines, 11 Runners,
 * EvidenceStore, PolicyEngine, and PostgreSQL/Redis checkpoint persistence.
 *
 * Design invariants:
 * - Every workflow acquires a deterministic SHA-256 idempotency lock via
 *   `DurableExecutionStore` before executing side-effecting activities.
 * - `FULL` and `CHANGE_IMPACT` runs always include active historical-defect
 *   regression guards (`isRegression: true`, `status: 'ACTIVE'`) ahead of general cases.
 * - Runners never self-grade; `TestOracleEngine` independently verifies frozen
 *   SHA-256 expectations before any defect is recorded.
 */
export class AqaPipelineOrchestrator {
  /** Engine ①: Static & semantic repository intelligence + Git diff impact radius. */
  public readonly intelligenceEngine = new ProjectIntelligenceEngine();
  /** Engine ②: Dual-track Expected-vs-Actual 7 Business Models & rule drift detection. */
  public readonly businessModelingEngine = new BusinessModelingEngine();
  /** Shared 14-dimension honest-denominator coverage calculator & blind-spot finder. */
  public readonly coverageCalculator = new CoverageCalculator();
  /** Multi-factor business risk hotspot ranker. */
  public readonly riskEngine = new RiskEngine();
  /** Engine ③: 9-strategy Unified Test DSL synthesizer with prevention pattern tagging. */
  public readonly testGenerationEngine = new TestGenerationEngine();
  /** Engine ④: Stateful multi-persona Playwright autonomous UI exploration engine. */
  public readonly explorationEngine = new AutonomousExplorationEngine();
  /** Engine ⑤: Independent 8-layer frozen-expectation Test Oracle. */
  public readonly oracleEngine = new TestOracleEngine();
  /** Engine ⑥: Defect deduplication, ddmin shrinking, mutation, homologous scan & gate. */
  public readonly evolutionEngine = new QualityEvolutionEngine();
  /** Tamper-evident artifact persistence store for screenshots, traces, and API logs. */
  public readonly evidenceStore = new EvidenceStore();
  /** Central safety guard enforcing read-only SQL, host allowlists, and PII redaction. */
  public readonly policyEngine = new PolicyEngine();
  /** PostgreSQL + Redis checkpointing, idempotency locking, and SSE event broadcaster. */
  public readonly durableStore: DurableExecutionStore;

  /**
   * Instantiates the orchestrator and binds a `DurableExecutionStore` backed by
   * PostgreSQL + Redis for idempotency locking, stage checkpoints, and SSE fan-out.
   */
  constructor(options: { redisUrl?: string } = {}) {
    this.durableStore = new DurableExecutionStore(options.redisUrl);
  }

  /**
   * Returns the shared `defaultModelGateway` singleton used across workflow
   * orchestration, exploration, supervisor planning, and defect enrichment.
   */
  public getModelGateway(): ModelGateway {
    return defaultModelGateway;
  }

  /**
   * Resolves a target project by primary ID or unique slug with its linked
   * repositories and runtime environments hydrated.
   */
  public async resolveProject(idOrSlug: string) {
    const project = await prisma.project.findFirst({
      where: { OR: [{ id: idOrSlug }, { slug: idOrSlug }] },
      include: { repositories: true, environments: true },
    });
    if (!project) {
      throw new Error(`Project '${idOrSlug}' not found`);
    }
    return project;
  }

  /**
   * Hydrates a validated `TargetProfile` from stored `profileJson` or `profileYaml`,
   * synthesizing a safe fallback from relational rows for legacy projects.
   */
  public extractTargetProfile(
    project: Awaited<ReturnType<AqaPipelineOrchestrator['resolveProject']>>
  ): TargetProfile {
    if (project.profileJson && typeof project.profileJson === 'object') {
      try {
        return parseTargetProfile(project.profileJson);
      } catch {
        // fallback below
      }
    }
    if (project.profileYaml) {
      try {
        return parseTargetProfile(project.profileYaml);
      } catch {
        // fallback below
      }
    }
    return parseTargetProfile({
      version: '1.0',
      project: {
        name: project.name,
        slug: project.slug,
        description: project.description ?? undefined,
        domain: project.domain ?? undefined,
      },
      repositories: project.repositories.map((r) => ({
        name: r.name,
        localPath: r.localPath,
        branch: r.branch,
        language: r.language ?? undefined,
        framework: r.framework ?? undefined,
        scanPaths: Array.isArray(r.scanPathsJson)
          ? r.scanPathsJson.filter((v): v is string => typeof v === 'string')
          : ['.'],
        excludePaths: Array.isArray(r.excludePathsJson)
          ? r.excludePathsJson.filter((v): v is string => typeof v === 'string')
          : ['node_modules', '.git', 'dist', 'target', 'qaq', '.codegraph'],
      })),
      environments: project.environments.map((e) => ({
        name: e.name,
        description: e.description ?? undefined,
        baseUrl: e.baseUrl ?? undefined,
        apiBaseUrl: e.apiBaseUrl ?? undefined,
        readOnly: e.readOnly,
      })),
    });
  }

  /**
   * Workflow 1: Onboard or update a target project from a declarative `TargetProfile` YAML file.
   *
   * Idempotency: keyed by `profile.project.slug`, `(projectId, repo.name)`, and
   * `(projectId, env.name)`. Re-running after profile edits safely bumps `version`
   * without losing historical TestRuns, Defects, or CoverageSnapshots.
   */
  public async initProjectFromProfile(profileYamlPath: string) {
    const absPath = resolve(profileYamlPath);
    if (!existsSync(absPath)) {
      throw new Error(`Target profile YAML not found: ${absPath}`);
    }
    // Validate YAML strictly against TargetProfileSchema before persisting anything
    const rawYaml = readFileSync(absPath, 'utf-8');
    const profile = parseTargetProfile(rawYaml);
    const normalizedYaml = serializeTargetProfileToYaml(profile);

    // 1. Upsert root Project record with normalized YAML + parsed JSON snapshot
    const project = await prisma.project.upsert({
      where: { slug: profile.project.slug },
      create: {
        slug: profile.project.slug,
        name: profile.project.name,
        description: profile.project.description,
        domain: profile.project.domain,
        profileYaml: normalizedYaml,
        profileJson: profile as unknown as Prisma.InputJsonValue,
        tagsJson: profile.project.tags as unknown as Prisma.InputJsonValue,
      },
      update: {
        name: profile.project.name,
        description: profile.project.description,
        domain: profile.project.domain,
        profileYaml: normalizedYaml,
        profileJson: profile as unknown as Prisma.InputJsonValue,
        tagsJson: profile.project.tags as unknown as Prisma.InputJsonValue,
        version: { increment: 1 },
      },
    });

    // 2. Upsert every linked repository with language/framework & exclusion globs
    for (const repo of profile.repositories) {
      await prisma.repository.upsert({
        where: { projectId_name: { projectId: project.id, name: repo.name } },
        create: {
          projectId: project.id,
          name: repo.name,
          localPath: repo.localPath,
          remoteUrl: repo.remoteUrl,
          branch: repo.branch,
          language: repo.language,
          framework: repo.framework,
          scanPathsJson: repo.scanPaths as unknown as Prisma.InputJsonValue,
          excludePathsJson: repo.excludePaths as unknown as Prisma.InputJsonValue,
        },
        update: {
          localPath: repo.localPath,
          remoteUrl: repo.remoteUrl,
          branch: repo.branch,
          language: repo.language,
          framework: repo.framework,
          scanPathsJson: repo.scanPaths as unknown as Prisma.InputJsonValue,
          excludePathsJson: repo.excludePaths as unknown as Prisma.InputJsonValue,
          version: { increment: 1 },
        },
      });
    }

    // 3. Upsert target environments (synthesizing a default env from top-level endpoints if empty)
    const envs =
      profile.environments.length > 0
        ? profile.environments
        : [
            {
              name: 'default',
              description: 'Default environment',
              baseUrl: profile.endpoints.find((e) => e.kind === 'web')?.baseUrl,
              apiBaseUrl: profile.endpoints.find((e) => e.kind === 'api')?.baseUrl,
              readOnly: !profile.policies.allowMutations,
              headers: {},
              variables: {},
            },
          ];

    for (const env of envs) {
      await prisma.environment.upsert({
        where: { projectId_name: { projectId: project.id, name: env.name } },
        create: {
          projectId: project.id,
          name: env.name,
          description: env.description,
          baseUrl: env.baseUrl,
          apiBaseUrl: env.apiBaseUrl,
          readOnly: env.readOnly,
          headersJson: env.headers as unknown as Prisma.InputJsonValue,
          variablesJson: env.variables as unknown as Prisma.InputJsonValue,
          authConfigJson: profile.actors as unknown as Prisma.InputJsonValue,
          dbConfigJson: profile.databases as unknown as Prisma.InputJsonValue,
        },
        update: {
          description: env.description,
          baseUrl: env.baseUrl,
          apiBaseUrl: env.apiBaseUrl,
          readOnly: env.readOnly,
          headersJson: env.headers as unknown as Prisma.InputJsonValue,
          variablesJson: env.variables as unknown as Prisma.InputJsonValue,
          authConfigJson: profile.actors as unknown as Prisma.InputJsonValue,
          dbConfigJson: profile.databases as unknown as Prisma.InputJsonValue,
          version: { increment: 1 },
        },
      });
    }

    // 4. Seed all 10 canonical cross-project defect patterns for Engine ⑥ classification
    await this.evolutionEngine.seedDefaultDefectPatterns(project.id);

    const hydrated = await this.resolveProject(project.id);
    return { project: hydrated, profile };
  }

  /**
   * Workflow 2: Full static + semantic analysis (Engine ① + Engine ② + Risk + Coverage baseline).
   *
   * Retries transient I/O errors through `withRetry()` while respecting
   * `excludePaths` (always skipping `qaq` and `.codegraph` to keep AQA isolated).
   */
  public async runFullAnalysis(
    projectIdOrSlug: string,
    options: { repoPath?: string; gitBaseRef?: string } = {}
  ) {
    const project = await this.resolveProject(projectIdOrSlug);
    const profile = this.extractTargetProfile(project);
    const primaryRepo = project.repositories[0];
    const repoPath =
      options.repoPath ??
      primaryRepo?.localPath ??
      profile.repositories[0]?.localPath;

    // Exclude build artifacts and AQA's own monorepo directory from target SUT scanning
    const excludePaths = Array.isArray(primaryRepo?.excludePathsJson)
      ? primaryRepo.excludePathsJson.filter((v): v is string => typeof v === 'string')
      : ['node_modules', '.git', 'dist', 'target', 'qaq', '.codegraph'];

    const docPaths = profile.repositories[0]?.docPaths;

    // Step 1: Multi-language static/semantic scan via Engine ① (AST, Vue, Java, SQL, Markdown)
    let analysisSummary: unknown = null;
    if (repoPath && existsSync(repoPath)) {
      analysisSummary = await withRetry('engine-intelligence.analyzeProject', () =>
        this.intelligenceEngine.analyzeProject({
          projectId: project.id,
          repoPath,
          excludePaths,
          docPaths,
          gitBaseRef: options.gitBaseRef,
        })
      );
    }

    // Step 2: Synthesize the 7 canonical business models (Expected vs Actual) & detect rule drift
    const businessModel = await withRetry('engine-business-model.buildAndPersistModels', () =>
      this.businessModelingEngine.buildAndPersistModels({
        projectId: project.id,
        analysisSummary: analysisSummary ?? undefined,
        targetProfile: profile,
      })
    );

    // Step 3: Score risk hotspots, compute honest 14-dim coverage baseline, and ensure defect patterns exist
    const [riskReport, coverage, patterns] = await Promise.all([
      this.riskEngine.scoreProjectRisks(project.id, [], { persistFeatureScores: true }),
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
   * Workflow 3: End-to-end Test Suite execution:
   * Engine ③ Generation -> DSL Compiler (SHA-256 Frozen Hash) -> Runner Cluster
   * -> Engine ⑤ Independent 8-Layer Oracle -> Engine ⑥ Defect Shrinking/RootCause/Homologous scan
   * -> 14-Dim Coverage Snapshot.
   */
  public async runTestSuite(
    projectIdOrSlug: string,
    options: RunTestSuiteOptions = {}
  ) {
    const project = await this.resolveProject(projectIdOrSlug);
    const profile = this.extractTargetProfile(project);
    const mode: RunMode = options.mode ?? (options.diffBaseRef ? 'CHANGE_IMPACT' : 'FULL');
    const budget: WorkflowBudgetConfig = {
      maxDurationMs: options.budget?.maxDurationMs ?? 180_000,
      maxSteps: options.budget?.maxSteps ?? 200,
      maxTokens: options.budget?.maxTokens ?? 120_000,
      maxRetries: options.budget?.maxRetries ?? 1,
    };

    const run = options.testRunId
      ? await prisma.testRun.update({
          where: { id: options.testRunId },
          data: { status: 'RUNNING', startedAt: new Date() },
        })
      : await prisma.testRun.create({
          data: {
            projectId: project.id,
            mode,
            prompt: options.prompt,
            budgetJson: budget as unknown as Prisma.InputJsonValue,
            status: 'RUNNING',
            triggeredBy: options.triggeredBy ?? 'workflow-worker',
            startedAt: new Date(),
          },
        });

    // Compute deterministic SHA-256 workflow idempotency key and persist start checkpoint
    // so retries or concurrent webhook triggers never duplicate an active run.
    const workflowId = computeIdempotencyKey(
      TEMPORAL_WORKFLOW_NAMES.TEST_SUITE,
      project.id,
      options.idempotencyKey ?? run.id
    );
    await this.durableStore.acquireIdempotencyLock(workflowId, run.id);
    await this.durableStore.saveCheckpoint({
      workflowId,
      runId: run.id,
      stage: 'TEST_SUITE_START',
      status: 'STARTED',
      payload: { mode, diffBaseRef: options.diffBaseRef },
      timestamp: new Date().toISOString(),
    });

    const startedMs = Date.now();
    try {
      // Ensure standalone workflow-worker picks up active persisted remote model config
      await hydrateActiveModelGatewayFromDb(defaultModelGateway);
      const suiteLlmClient = createGatewayLlmClient(defaultModelGateway);
      const suiteUsageBefore = defaultModelGateway.getUsageSummary();
      const suiteLlmInsights: Array<Record<string, unknown>> = [];

      // Stage 0: Supervisor intent planning via shared defaultModelGateway (REASONING tier)
      // when running PROMPT_DRIVEN or prompt-scoped suites without pre-selected strategies.
      let effectiveStrategies = options.strategies;
      const effectivePrompt =
        options.prompt && options.prompt.trim().length > 0
          ? options.prompt.trim()
          : mode === 'PROMPT_DRIVEN'
            ? `对项目 ${project.name} 执行全面质量保障验证与核心风险排查`
            : '';

      if (
        effectivePrompt.length > 0 &&
        (!effectiveStrategies || effectiveStrategies.length === 0)
      ) {
        const planBefore = defaultModelGateway.getUsageSummary();
        const planStartedMs = Date.now();
        const supervisor = createQaSupervisorAgent();
        const planRes = await supervisor.execute(
          { projectId: project.id, prompt: effectivePrompt },
          createAgentContext({
            projectId: project.id,
            runId: run.id,
            modelGateway: defaultModelGateway,
            budget,
          })
        );
        const planAfter = defaultModelGateway.getUsageSummary();
        const activeProvider = defaultModelGateway.resolveProvider();
        const reasoningModel = defaultModelGateway.resolveModelForTier(
          activeProvider,
          'REASONING'
        );
        const planTokens = Math.max(0, planAfter.totalTokens - planBefore.totalTokens);
        const planFallbackUsed =
          planAfter.byProvider['local-heuristic'].requests >
          planBefore.byProvider['local-heuristic'].requests;

        if (planRes.status === 'SUCCEEDED' && planRes.output) {
          effectiveStrategies = planRes.output.plan.strategies as TestGenerationStrategyInput[];
          suiteLlmInsights.push({
            step: 1,
            kind: 'PLANNING',
            route: '/supervisor',
            actorRole: 'qa-supervisor',
            model: reasoningModel,
            provider: activeProvider.kind,
            fallbackUsed: planFallbackUsed,
            latencyMs: Math.max(1, Date.now() - planStartedMs),
            promptTokens: Math.max(0, planAfter.promptTokens - planBefore.promptTokens),
            completionTokens: Math.max(
              0,
              planAfter.completionTokens - planBefore.completionTokens
            ),
            totalTokens: planTokens,
            summary: planRes.output.plan.intentSummary,
            timestamp: new Date().toISOString(),
          });
          await this.durableStore.recordEvent({
            testRunId: run.id,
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

      // Stage 1: Compute git diff impact radius when running in CHANGE_IMPACT / PR mode
      let diffImpactedNodeIds: string[] | undefined;
      if (options.diffBaseRef || mode === 'CHANGE_IMPACT') {
        const repoPath = project.repositories[0]?.localPath;
        if (repoPath && existsSync(repoPath)) {
          const diff = await this.intelligenceEngine.analyzeGitDiffImpact(
            project.id,
            repoPath,
            options.diffBaseRef ?? 'HEAD~1'
          );
          diffImpactedNodeIds = diff.impact.impactedNodeIds;
          await this.durableStore.recordEvent({
            testRunId: run.id,
            eventType: 'DIFF_IMPACT_COMPUTED',
            source: 'engine-intelligence',
            message: `Git diff detected ${diff.changedFiles.length} changed files impacting ${diffImpactedNodeIds.length} graph nodes`,
            payload: { changedFiles: diff.changedFiles, impactedCount: diffImpactedNodeIds.length },
          });
        }
      }

      let dbCases;
      if (options.singleCaseCode) {
        // Targeted single-case mode (e.g. `aqa test --case REG_xxx` from Defect.reproCommand):
        // bypass full suite regeneration so only the requested frozen case executes.
        dbCases = await prisma.testCase.findMany({
          where: {
            projectId: project.id,
            OR: [{ code: options.singleCaseCode }, { id: options.singleCaseCode }],
          },
          orderBy: { version: 'desc' },
          take: 1,
        });
        if (dbCases.length === 0) {
          throw new Error(
            `TestCase '${options.singleCaseCode}' not found in project '${project.slug}'`
          );
        }
        await this.durableStore.recordEvent({
          testRunId: run.id,
          eventType: 'SINGLE_CASE_SELECTED',
          source: 'workflow-worker',
          message: `Selected single frozen test case '${dbCases[0].code}' for live execution`,
          payload: { testCaseId: dbCases[0].id, code: dbCases[0].code },
        });
      } else {
        const generated = await withRetry('engine-test-generation.generateForProject', () =>
          this.testGenerationEngine.generateForProject({
            projectId: project.id,
            targetProfile: profile,
            strategies: effectiveStrategies,
            diffImpactedNodeIds,
            prompt: effectivePrompt || options.prompt,
            persist: true,
          })
        );

        await this.durableStore.recordEvent({
          testRunId: run.id,
          eventType: 'TEST_CASES_GENERATED',
          source: 'engine-test-generation',
          message: `Generated ${generated.testCasesCreated} frozen test cases across ${generated.strategiesUsed.length} strategies`,
          payload: {
            strategies: generated.strategiesUsed,
            testCasesCreated: generated.testCasesCreated,
            assertionsCreated: generated.assertionsCreated,
          },
        });

        const maxCases = options.maxCasesToExecute ?? 15;
        const shouldForceRegressions =
          mode === 'FULL' || mode === 'CHANGE_IMPACT' || mode === 'REGRESSION';

        // Load general priority-ordered suite cases alongside all active historical-defect
        // regression cases (`isRegression: true`) so FULL and CHANGE_IMPACT runs never drop
        // permanent regression guards when `maxCasesToExecute` caps the active suite.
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

        dbCases = mergeActiveRegressionCases(generalCases, regressionCases, mode, maxCases);

        if (shouldForceRegressions && regressionCases.length > 0) {
          await this.durableStore.recordEvent({
            testRunId: run.id,
            eventType: 'REGRESSION_GUARDS_INCLUDED',
            source: 'workflow-worker',
            message: `Included ${regressionCases.length} active historical-defect regression guard(s) in ${mode} run`,
            payload: {
              mode,
              regressionCaseCodes: regressionCases.map((rc) => rc.code),
              totalSelectedCases: dbCases.length,
            },
          });
        }
      }

      // Stage 3: Build sandboxed runner registry constrained by TargetProfile allowedHosts
      const registry = createDefaultRunnerRegistry({
        evidenceStore: this.evidenceStore,
        policyEngine: this.policyEngine,
        headless: true,
        allowedHosts: profile.policies.allowedHosts,
      });

      const verdictCounts: Record<string, number> = {
        PASSED: 0,
        FAILED: 0,
        INCONCLUSIVE: 0,
        BLOCKED: 0,
        INFRA_ERROR: 0,
        FLAKY: 0,
      };
      const defectIds: string[] = [];
      let executedStepsTotal = 0;

      // Stage 4: Compile, execute, and independently verify every selected TestCase
      // under hard duration and step budget guardrails.
      for (const tc of dbCases) {
        if (budget.maxDurationMs && Date.now() - startedMs > budget.maxDurationMs) {
          // Stop cleanly when wall-clock budget expires rather than risking hung CI jobs
          await this.durableStore.recordEvent({
            testRunId: run.id,
            eventType: 'BUDGET_STOP',
            source: 'workflow-worker',
            level: 'WARN',
            message: `Stopping test suite early: duration budget (${budget.maxDurationMs}ms) reached`,
          });
          break;
        }
        if (budget.maxSteps && executedStepsTotal >= budget.maxSteps) {
          // Stop cleanly when cumulative executed step cap is reached
          await this.durableStore.recordEvent({
            testRunId: run.id,
            eventType: 'BUDGET_STOP',
            source: 'workflow-worker',
            level: 'WARN',
            message: `Stopping test suite early: step budget (${budget.maxSteps}) reached`,
          });
          break;
        }

        // Recompile DSL to compute tamper-evident SHA-256 frozenExpectationHash before execution
        const dsl = parseTestDsl(tc.dslJson ?? tc.dslYaml);
        const compiledPlan: CompiledExecutionPlan = compileTestDsl(dsl, {
          strictBindings: false,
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

        await this.durableStore.recordEvent({
          testRunId: run.id,
          testExecutionId: execRecord.id,
          eventType: 'CASE_STARTED',
          source: 'runners',
          message: `Executing ${tc.code}: ${tc.name}`,
          payload: {
            testCaseId: tc.id,
            frozenExpectationHash: compiledPlan.frozenExpectationHash,
          },
        });

      // Resolve primary target environment configuration and launch compiled plan
      // execution through the 11-runner cluster with live DurableExecutionStore events.
      // Every step output, error payload, and wall-clock duration is recorded below.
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
            await this.durableStore.recordEvent({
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

        executedStepsTotal += planResult.stepResults.length;

        // Persist every runner step into relational StepExecution for UI timeline inspection
        for (let idx = 0; idx < planResult.stepResults.length; idx++) {
          const step = planResult.stepResults[idx];
          await prisma.stepExecution.create({
            data: {
              testExecutionId: execRecord.id,
              stepIndex: idx,
              stepId: step.stepId,
              action: step.action,
              runnerName: step.runner,
              verdict: step.verdict,
              outputJson: (step.output ?? null) as unknown as Prisma.InputJsonValue,
              errorJson: (step.error ?? null) as unknown as Prisma.InputJsonValue,
              durationMs: step.durationMs,
              startedAt: new Date(step.startedAt),
              finishedAt: new Date(step.finishedAt),
            },
          });
        }

        // Stage 5: Independent 8-Layer Oracle verification (verifies frozen SHA-256 hash
        // and assigns canonical 6-state verdict without trusting runner self-reports).
        const oracle = await this.oracleEngine.evaluate({
          compiledPlan,
          executionResult: planResult,
          targetProfile: profile,
          projectId: project.id,
          testRunId: run.id,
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
                    .join('; ') || planResult.stepResults.find((s) => s.error)?.error?.message
                : null,
            finishedAt: new Date(),
          },
        });

        // Stage 6: On true FAILED verdict, shrink repro DSL, deduplicate by fingerprint,
        // and launch a project-wide homologous risk scan for the same defect category.
        if (oracle.verdict === 'FAILED') {
          const failedAssertions = oracle.assertionResults.filter((a) => !a.passed);
          const firstFail = failedAssertions[0];
          const defectCategory: DefectCategory =
            firstFail?.layer === 'SECURITY_PERMISSION'
              ? 'SECURITY_PERMISSION'
              : firstFail?.layer === 'CONTRACT'
                ? 'API_CONTRACT'
                : firstFail?.layer === 'DATABASE'
                  ? 'DATA_INTEGRITY'
                  : firstFail?.layer === 'BUSINESS_INVARIANT'
                    ? 'BUSINESS_RULE_VIOLATION'
                    : firstFail?.layer === 'UI'
                      ? 'UI_UX'
                      : 'FUNCTIONAL';

          const defectRes = await this.evolutionEngine.analyzeAndRecordDefect({
            projectId: project.id,
            testRunId: run.id,
            testExecutionId: execRecord.id,
            title: `[${tc.code}] ${tc.name} failed (${firstFail?.layer ?? 'API'})`,
            description: failedAssertions.map((a) => a.message).join('\n'),
            category: defectCategory,
            severity: tc.priority === 'P0' ? 'CRITICAL' : 'HIGH',
            oracleLayer: firstFail?.layer,
            expectedBehavior: JSON.stringify(firstFail?.expected ?? 'Expected assertions to pass'),
            actualBehavior: JSON.stringify(firstFail?.actual ?? firstFail?.message ?? 'Assertion failed'),
            rawSteps: dsl.steps,
            failingDsl: dsl,
            apiTrace: planResult.stepResults
              .map((s) => s.requestTrace)
              .filter(Boolean) as unknown as Record<string, unknown>[],
            llmClient: suiteLlmClient,
            persist: true,
          });
          // Deduplicate defectIds in run summary when Engine ⑥ merges identical fingerprints
          if (defectRes.defectId && !defectIds.includes(defectRes.defectId)) {
            defectIds.push(defectRes.defectId);
          }
          await this.evolutionEngine.scanHomologousRisks(project.id, defectCategory);
        }
      }

      // Stage 7: Recompute honest 14-dim coverage snapshot incorporating newly verified executions
      const coverage = await this.coverageCalculator.computeAndPersistSnapshot(
        project.id,
        run.id
      );

      // Derive overall run status: any assertion failure or infra error marks the run FAILED
      const finalStatus =
        verdictCounts.FAILED > 0 || verdictCounts.INFRA_ERROR > 0
          ? 'FAILED'
          : verdictCounts.PASSED > 0
            ? 'PASSED'
            : 'COMPLETED';

      // Capture per-tier/per-provider token delta for PROMPT_DRIVEN planning and defect enrichment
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

      // Assemble structured run summary including LLM usage & insights when invoked
      const summary = {
        mode,
        totalExecuted: dbCases.length,
        verdictCounts,
        defectsRecorded: defectIds.length,
        defectIds,
        coverageOverallScore: coverage.overallScore,
        ...(suiteLlmUsage.calls > 0 ? { llmUsage: suiteLlmUsage } : {}),
        ...(suiteLlmInsights.length > 0 ? { llmInsights: suiteLlmInsights } : {}),
        durationMs: Math.max(1, Date.now() - startedMs),
      };

      // Persist final run summary and broadcast RUN_COMPLETED telemetry event
      const updatedRun = await prisma.testRun.update({
        where: { id: run.id },
        data: {
          status: finalStatus,
          summaryJson: summary as unknown as Prisma.InputJsonValue,
          finishedAt: new Date(),
        },
      });

      await this.durableStore.recordEvent({
        testRunId: run.id,
        eventType: 'RUN_COMPLETED',
        source: 'workflow-worker',
        message: `Test run completed with status ${finalStatus} (${verdictCounts.PASSED}/${dbCases.length} passed, ${defectIds.length} defects)`,
        payload: summary,
      });

      return { run: updatedRun, summary, coverage };
    } catch (error) {
      // Mark TestRun as ERROR and flush a RUN_FAILED event before rethrowing so
      // Temporal retry policies and Console SSE subscribers observe clean failure state.
      const msg = error instanceof Error ? error.message : String(error);
      await prisma.testRun.update({
        where: { id: run.id },
        data: {
          status: 'ERROR',
          summaryJson: { error: msg } as Prisma.InputJsonValue,
          finishedAt: new Date(),
        },
      });
      await this.durableStore.recordEvent({
        testRunId: run.id,
        eventType: 'RUN_FAILED',
        source: 'workflow-worker',
        level: 'ERROR',
        message: msg,
      });
      throw error;
    }
  }

  /**
   * Workflow 4: Stateful Multi-Persona Autonomous Exploration (Engine ④ + Defect Recording + Coverage).
   *
   * Execution sequence:
   * 1. Seeds safe non-parameterized routes from the Knowledge Graph (`ROUTE`/`PAGE` nodes).
   * 2. Drives authenticated Playwright browser traversal under `COVERAGE_GUIDED` / `RISK_GUIDED` strategy.
   * 3. Converts every captured anomaly (blank page, console crash, HTTP 5xx) into a deduplicated `Defect`.
   * 4. Flushes `states`/`transitions`/`anomalies` into `TestRun.summaryJson` BEFORE recomputing 14-dim coverage
   *    so `CoverageCalculator` credits newly visited routes and UI interactions.
   */
  public async runDeepExploration(
    projectIdOrSlug: string,
    options: RunDeepExplorationOptions = {}
  ): Promise<{ runId: string; exploration: ExplorationSummary; coverageOverallScore: number }> {
    const project = await this.resolveProject(projectIdOrSlug);
    const profile = this.extractTargetProfile(project);

    const run = options.testRunId
      ? await prisma.testRun.update({
          where: { id: options.testRunId },
          data: { status: 'RUNNING', startedAt: new Date() },
        })
      : await prisma.testRun.create({
          data: {
            projectId: project.id,
            mode: 'EXPLORATORY',
            budgetJson: {
              maxSteps: options.maxSteps ?? 15,
              maxDurationMs: options.maxDurationMs ?? 60_000,
              personas: options.personas ?? ['FIRST_TIME_USER', 'POWER_USER'],
            } as Prisma.InputJsonValue,
            status: 'RUNNING',
            triggeredBy: options.triggeredBy ?? 'workflow-worker',
            startedAt: new Date(),
          },
        });

    try {
      // Hydrate active persisted remote model gateway when running inside workflow-worker
      await hydrateActiveModelGatewayFromDb(defaultModelGateway);
      const llmClient = createGatewayLlmClient(defaultModelGateway);
      // Load top expected BusinessRules + PermissionPolicy summaries & role expectations
      const { businessRulesContext, roleExpectations } =
        await loadExplorationLlmContext(project.id, profile);
      const maxSteps = options.maxSteps ?? 15;
      const maxLlmCalls = computeExplorationMaxLlmCalls(maxSteps, options.maxTokens);
      const maxDurationMs =
        options.maxDurationMs ?? (llmClient.isRemoteActive() ? 120_000 : 60_000);

      // Combine caller-supplied seed routes with discovered ROUTE KnowledgeNodes
      const discoveredRoutes = await discoverSafeSeedRoutes(project.id);
      const seedRoutes = Array.from(
        new Set([...(options.seedRoutes ?? []), ...discoveredRoutes])
      );

      const exploration = await this.explorationEngine.explore({
        projectId: project.id,
        testRunId: run.id,
        targetProfile: profile,
        entryUrls: options.entryUrls,
        seedRoutes,
        personas: options.personas,
        strategy: options.strategy ?? 'COVERAGE_GUIDED',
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
          // Forward LLM_DECISION and LLM_SEMANTIC_AUDIT events to ExecutionEvent + Redis SSE
          const isLlmEvent =
            ev.eventType === 'LLM_DECISION' || ev.eventType === 'LLM_SEMANTIC_AUDIT';
          await this.durableStore.recordEvent({
            testRunId: run.id,
            eventType: ev.eventType,
            source: isLlmEvent ? 'model-gateway' : 'engine-exploration',
            level: ev.eventType === 'ANOMALY_DETECTED' ? 'WARN' : 'INFO',
            message: ev.message,
            payload: ev.payload,
          });
        },
      });

      // Auto-persist every CRITICAL/HIGH exploration anomaly into Engine ⑥'s
      // fingerprint-deduplicated Defect Center with minimal Playwright repro DSL.
      // Annotate promoted anomalies with `defectId` & `promotedToDefect: true` so
      // Console Web's Real-Time Execution Center can deep-link straight to the defect.
      const stateUrlByFingerprint = new Map(
        exploration.states.map((st) => [st.fingerprint, st.url])
      );
      const promotedDefectIds = new Set<string>();
      let defectsCreatedCount = 0;
      let defectsDeduplicatedCount = 0;
      const annotatedAnomalies = [];

      for (const anomaly of exploration.anomalies) {
        if (isHighPriorityExplorationAnomaly(anomaly)) {
          // Promote CRITICAL/HIGH anomaly with LLM root-cause enrichment & repro DSL
          const defectRes = await this.evolutionEngine.analyzeAndRecordDefect(
            buildExplorationAnomalyDefectInput({
              projectId: project.id,
              testRunId: run.id,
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

      // Persist exploration states/transitions/anomalies + LLM telemetry BEFORE running CoverageCalculator
      // so the shared exploration feedback loop (§3.4) sees every visited route and control.
      const baseSummary = {
        mode: 'EXPLORATORY',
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
          exploration.seedRoutesUsed.length > 0 ? exploration.seedRoutesUsed : seedRoutes,
        llmUsage: exploration.llmUsage,
        llmInsights: exploration.llmInsights,
      };

      await prisma.testRun.update({
        where: { id: run.id },
        data: {
          status: exploration.anomaliesDetected > 0 ? 'FAILED' : 'PASSED',
          summaryJson: baseSummary as unknown as Prisma.InputJsonValue,
          finishedAt: new Date(),
        },
      });

      // Recompute 14-dim coverage snapshot now that explored states/transitions are persisted
      const coverage = await this.coverageCalculator.computeAndPersistSnapshot(
        project.id,
        run.id
      );

      // Enrich TestRun.summaryJson with final coverage score and broadcast RUN_COMPLETED
      await prisma.testRun.update({
        where: { id: run.id },
        data: {
          summaryJson: {
            ...baseSummary,
            coverageOverallScore: coverage.overallScore,
          } as unknown as Prisma.InputJsonValue,
        },
      });

      await this.durableStore.recordEvent({
        testRunId: run.id,
        eventType: 'RUN_COMPLETED',
        source: 'workflow-worker',
        message: `Exploration discovered ${exploration.uniqueStatesDiscovered} states, ${exploration.anomaliesDetected} anomalies, ${exploration.llmUsage.totalTokens} tokens`,
        payload: {
          mode: 'EXPLORATORY',
          stepsExecuted: exploration.stepsExecuted,
          uniqueStatesDiscovered: exploration.uniqueStatesDiscovered,
          transitionsExplored: exploration.transitionsExplored,
          anomaliesDetected: exploration.anomaliesDetected,
          defectsCreatedCount,
          defectsPromotedCount: promotedDefectIds.size,
          llmUsage: exploration.llmUsage,
          coverageOverallScore: coverage.overallScore,
        },
      });

      return {
        runId: run.id,
        exploration,
        coverageOverallScore: coverage.overallScore,
      };
    } catch (error) {
      const msg = error instanceof Error ? error.message : String(error);
      await prisma.testRun.update({
        where: { id: run.id },
        data: { status: 'ERROR', summaryJson: { error: msg } as Prisma.InputJsonValue, finishedAt: new Date() },
      });
      await this.durableStore.recordEvent({
        testRunId: run.id,
        eventType: 'RUN_FAILED',
        source: 'workflow-worker',
        level: 'ERROR',
        message: msg,
      });
      throw error;
    }
  }

  /**
   * Workflow 5: Business Mutation Self-Evaluation (Engine ⑥ + Defect Patterns + Coverage).
   * Injects business-semantic mutants across active frozen TestCases, persists a
   * `MutationRun` row, and refreshes 14-dimension coverage (`mutationScore`).
   */
  public async runMutationSelfEval(
    projectIdOrSlug: string,
    options: { testRunId?: string; targetScope?: string } = {}
  ): Promise<MutationEvaluationRunResult> {
    const project = await this.resolveProject(projectIdOrSlug);
    const profile = this.extractTargetProfile(project);
    // 4. Seed all 10 canonical cross-project defect patterns for Engine ⑥ classification
    await this.evolutionEngine.seedDefaultDefectPatterns(project.id);

    // Execute business-semantic mutant evaluation under Temporal retry policy
    const mutationResult = await withRetry(
      'engine-evolution.runBusinessMutationEvaluation',
      () =>
        this.evolutionEngine.runBusinessMutationEvaluation({
          projectId: project.id,
          testRunId: options.testRunId,
          targetProfile: profile,
          targetScope: options.targetScope,
          persist: true,
        }),
      DEFAULT_TEMPORAL_RETRY_POLICY
    );

    // Refresh 14-dimension coverage snapshot so newly computed mutationScore persists immediately
    await this.coverageCalculator.computeAndPersistSnapshot(
      project.id,
      options.testRunId
    );
    return mutationResult;
  }

  /**
   * Workflow 6: Formal Release Readiness Gate Evaluation (Engine ⑥).
   * Evaluates configured `TargetProfile.releaseGates` thresholds against open
   * CRITICAL/HIGH defects, dual-track rule drift, 14-dim coverage, mutation score,
   * and the latest `SecurityAuditRun` compliance verdict.
   */
  public async runReleaseCheck(
    projectIdOrSlug: string,
    testRunId?: string
  ): Promise<ReleaseGateEvaluationResult> {
    const project = await this.resolveProject(projectIdOrSlug);
    const profile = this.extractTargetProfile(project);
    return this.evolutionEngine.evaluateReleaseDecision(
      project.id,
      testRunId,
      profile.releaseGates,
      true
    );
  }

  /**
   * Workflow 7: Natural Language QA Task orchestrated by QA Supervisor.
   *
   * Decomposes free-form operator instructions (e.g., "重点测试权限和财务报表后给出发布结论")
   * into an ordered multi-stage workflow (`analyze` -> `test-diff`/`test-full` ->
   * `explore` -> `mutation` -> `release-check`) and runs each stage sequentially.
   */
  public async runNaturalLanguageTask(
    projectIdOrSlug: string,
    prompt: string,
    options: { budget?: WorkflowBudgetConfig; testRunId?: string } = {}
  ) {
    // Hydrate active persisted remote model config so Supervisor uses live DeepSeek/OpenAI
    await hydrateActiveModelGatewayFromDb(defaultModelGateway);
    const project = await this.resolveProject(projectIdOrSlug);
    const supervisor = createQaSupervisorAgent();
    // Construct an AgentContext bound to shared defaultModelGateway (REASONING tier)
    const ctx = createAgentContext({
      projectId: project.id,
      runId: options.testRunId,
      modelGateway: defaultModelGateway,
      budget: options.budget,
    });
    const planRes = await supervisor.execute({ projectId: project.id, prompt }, ctx);
    if (planRes.status !== 'SUCCEEDED' || !planRes.output) {
      throw new Error(planRes.error ?? 'QA Supervisor failed to plan natural language task');
    }

    const plan = planRes.output.plan;
    const stageResults: Record<string, unknown> = {};

    // Execute every Supervisor-planned stage in order, collecting outputs per stage key
    for (const stage of plan.stages) {
      if (stage === 'analyze') {
        stageResults.analyze = await this.runFullAnalysis(project.id);
      } else if (stage === 'test-diff') {
        stageResults.testDiff = await this.runTestSuite(project.id, {
          mode: 'CHANGE_IMPACT',
          prompt,
          diffBaseRef: 'HEAD~1',
          strategies: plan.strategies as TestGenerationStrategyInput[],
          budget: options.budget,
          testRunId: options.testRunId,
        });
      } else if (stage === 'test-full') {
        stageResults.testFull = await this.runTestSuite(project.id, {
          mode: 'PROMPT_DRIVEN',
          prompt,
          strategies: plan.strategies as TestGenerationStrategyInput[],
          budget: options.budget,
          testRunId: options.testRunId,
        });
      } else if (stage === 'explore') {
        stageResults.explore = await this.runDeepExploration(project.id, {
          personas: plan.personas as ExplorationPersona[],
          maxSteps: Math.min(options.budget?.maxSteps ?? 12, 20),
          maxTokens: options.budget?.maxTokens,
          maxDurationMs: options.budget?.maxDurationMs ?? 90_000,
        });
      } else if (stage === 'mutation') {
        stageResults.mutation = await this.runMutationSelfEval(project.id);
      } else if (stage === 'release-check') {
        stageResults.releaseCheck = await this.runReleaseCheck(project.id);
      }
    }

    return {
      projectId: project.id,
      prompt,
      plan,
      assignedRoles: planRes.output.assignedRoles,
      stageResults,
    };
  }

  /** Closes the underlying Redis connection cleanly when the worker exits. */
  public async close(): Promise<void> {
    await this.durableStore.close();
  }
}

/**
 * Factory helper returning a configured `AqaPipelineOrchestrator` instance.
 */
export function createPipelineOrchestrator(options?: {
  redisUrl?: string;
}): AqaPipelineOrchestrator {
  return new AqaPipelineOrchestrator(options);
}

#!/usr/bin/env node
/**
 * @module @aqa/cli
 *
 * Project-agnostic Autonomous QA Platform (AQA) terminal CLI (`aqa`).
 *
 * Exposes all 14 core operational commands directly against PostgreSQL, Redis,
 * the 6 Core Engines, and the 11 Specialized Runners:
 * - Onboarding & Intelligence: `init`, `analyze`
 * - Execution & Exploration: `test` (`--full`/`--diff`/`--case`), `explore`
 * - Security & Historical Memory: `security` (3-pillar audit), `defect-add` (single/batch import)
 * - Self-Evaluation: `mutation` (12 business mutants), `benchmark` (10 seeded categories)
 * - Triage, Gate & Reporting: `defects`, `reverify`, `release-check`, `report`
 * - Supervisor & Diagnostics: `run "<prompt>"`, `status`
 */
import { config as loadEnv } from 'dotenv';
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { createConnection } from 'node:net';
import { dirname, resolve } from 'node:path';
import { Command } from 'commander';
import chalk from 'chalk';
import { createAgentContext } from '@aqa/agent-sdk';
import { createQaSupervisorAgent } from '@aqa/agent-supervisor';
import { CoverageCalculator } from '@aqa/coverage-core';
import { checkDatabaseHealth, disconnectDatabase, prisma, type Prisma } from '@aqa/database';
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
import { PolicyEngine } from '@aqa/policy-engine';
import { RiskEngine } from '@aqa/risk-engine';
import {
  ApiRunner,
  BUILTIN_SECURITY_COMPLIANCE_RULES,
  DatabaseRunner,
  createDefaultRunnerRegistry,
  executeCompiledPlan,
  runCorporateSecurityAudit,
  type CorporateComplianceRuleDefinition,
  type ReadOnlyDbQueryFn,
} from '@aqa/runners';
import type { ActorSession } from '@aqa/runner-sdk';
import {
  SECURITY_DOMAINS,
  parseTargetProfile,
  serializeTargetProfileToYaml,
  type DefectCategory,
  type SecurityDomain,
  type Severity,
  type TargetProfile,
} from '@aqa/shared-types';
import { parseTestDsl } from '@aqa/test-dsl';
import {
  formatVerdictBadge,
  printDataTable,
  printHeader,
  printKeyValueTable,
} from './formatter';
import {
  executeCliBenchmark,
  generateCliProjectReport,
  getDefectOccurrenceCount,
} from './report-generator';

// Load workspace environment variables from either cwd or monorepo root
loadEnv({ path: resolve(process.cwd(), '.env') });
loadEnv({ path: resolve(__dirname, '../../../.env') });

/** Canonical package identifier exported for diagnostics and tests. */
export const PACKAGE_NAME = '@aqa/cli' as const;

/**
 * Resolves a project by explicit ID/slug or falls back to the most recently
 * updated project so operators can omit `--project` during interactive workflows.
 *
 * Includes linked `repositories` and `environments` eagerly because every CLI
 * pipeline (`analyze`, `test`, `explore`, `security`, `defect-add`) requires them.
 *
 * @param projectIdOrSlug - Optional Prisma CUID or unique project slug
 * @throws {Error} When no matching project exists in PostgreSQL
 */
async function resolveProjectOrLatest(projectIdOrSlug?: string) {
  const project = projectIdOrSlug
    ? await prisma.project.findFirst({
        where: { OR: [{ id: projectIdOrSlug }, { slug: projectIdOrSlug }] },
        include: { repositories: true, environments: true },
      })
    : await prisma.project.findFirst({
        orderBy: { updatedAt: 'desc' },
        include: { repositories: true, environments: true },
      });

  if (!project) {
    throw new Error(
      projectIdOrSlug
        ? `Project '${projectIdOrSlug}' not found. Run 'aqa init --profile <path>' first.`
        : `No projects registered yet. Run 'aqa init --profile <path>' first.`
    );
  }
  return project;
}

/**
 * Parses a validated `TargetProfile` from stored `profileJson` or `profileYaml`,
 * falling back to synthesizing a minimal profile from Prisma relations.
 *
 * Preference order mirrors `ProjectProfileService.extractTargetProfile`:
 * 1. Validated `profileJson` JSONB snapshot
 * 2. Raw `profileYaml` manifest
 * 3. Synthesized relational fallback (`repositories` + `environments`)
 */
function getProfileFromProject(
  project: Awaited<ReturnType<typeof resolveProjectOrLatest>>
): TargetProfile {
  if (project.profileJson && typeof project.profileJson === 'object') {
    try {
      return parseTargetProfile(project.profileJson);
    } catch {
      // Fallback to raw YAML below
    }
  }
  if (project.profileYaml) {
    try {
      return parseTargetProfile(project.profileYaml);
    } catch {
      // Fallback to minimal structural profile below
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
      excludePaths: ['node_modules', '.git', 'dist', 'target', 'qaq', '.codegraph'],
    })),
    environments: project.environments.map((e) => ({
      name: e.name,
      baseUrl: e.baseUrl ?? undefined,
      apiBaseUrl: e.apiBaseUrl ?? undefined,
      readOnly: e.readOnly,
    })),
  });
}

/**
 * Checks whether a local TCP port accepts connections within `timeoutMs`.
 * Used by `aqa status` to probe isolated Postgres (:5438) and Redis (:6388)
 * containers without leaving dangling half-open sockets behind.
 */
function probeTcpPort(host: string, port: number, timeoutMs = 1500): Promise<boolean> {
  return new Promise((resolvePromise) => {
    const socket = createConnection({ host, port });
    const timer = setTimeout(() => {
      socket.destroy();
      resolvePromise(false);
    }, timeoutMs);
    socket.on('connect', () => {
      clearTimeout(timer);
      socket.destroy();
      resolvePromise(true);
    });
    socket.on('error', () => {
      clearTimeout(timer);
      resolvePromise(false);
    });
  });
}

/**
 * Checks whether an HTTP endpoint returns 200 OK within `timeoutMs`.
 * Used by `aqa status` to probe Platform API (:4800) and Console Web (:4801)
 * using an `AbortController` timeout so unreachable ports fail promptly.
 */
async function probeHttp200(url: string, timeoutMs = 2000): Promise<boolean> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(url, { signal: controller.signal });
    return res.status === 200;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Queries non-parameterized safe `ROUTE` / `PAGE` KnowledgeNodes to seed
 * autonomous SPA exploration beyond the root landing page.
 *
 * Filtering invariants:
 * - Accepts leading-slash routes only, capped at 20 seed paths.
 * - Excludes parameterized templates (`:id`, `*`, `{id}`) and login/logout/error
 *   routes so Playwright exploration never logs itself out mid-run.
 */
async function loadSeedRoutes(projectId: string): Promise<string[]> {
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
 * Implements `aqa init --profile <path>`: parses a TargetProfile YAML manifest,
 * upserts Project/Repository/Environment rows, and seeds canonical defect patterns.
 *
 * Idempotency guarantees:
 * - Re-running `aqa init` updates `Project`, `Repository`, and `Environment` rows in place
 *   with incremented optimistic `version` while preserving historical runs, defects, and rules.
 * - Seeds the 10 built-in canonical `DefectPattern` rows so Engine ⑥ works immediately.
 */
async function runInit(profilePath?: string): Promise<void> {
  if (!profilePath) {
    throw new Error('Please specify --profile <path-to-target-profile.yaml>');
  }
  const absPath = resolve(profilePath);
  if (!existsSync(absPath)) {
    throw new Error(`Target profile YAML file not found: ${absPath}`);
  }
  const rawYaml = readFileSync(absPath, 'utf-8');
  const profile = parseTargetProfile(rawYaml);
  const normalizedYaml = serializeTargetProfileToYaml(profile);

  // Step 1: Upsert the root Project row keyed by unique slug (bumping version on re-init)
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

  // Step 2: Synchronize declared source repositories and scan exclusion lists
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
        branch: repo.branch,
        scanPathsJson: repo.scanPaths as unknown as Prisma.InputJsonValue,
        excludePathsJson: repo.excludePaths as unknown as Prisma.InputJsonValue,
        version: { increment: 1 },
      },
    });
  }

  // Step 3: Materialize target environments along with actor auth & read-only DB configs
  const envs =
    profile.environments.length > 0
      ? profile.environments
      : [
          {
            name: 'default',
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
        baseUrl: env.baseUrl,
        apiBaseUrl: env.apiBaseUrl,
        readOnly: env.readOnly,
        headersJson: env.headers as unknown as Prisma.InputJsonValue,
        variablesJson: env.variables as unknown as Prisma.InputJsonValue,
        authConfigJson: profile.actors as unknown as Prisma.InputJsonValue,
        dbConfigJson: profile.databases as unknown as Prisma.InputJsonValue,
      },
      update: {
        baseUrl: env.baseUrl,
        apiBaseUrl: env.apiBaseUrl,
        readOnly: env.readOnly,
        authConfigJson: profile.actors as unknown as Prisma.InputJsonValue,
        dbConfigJson: profile.databases as unknown as Prisma.InputJsonValue,
        version: { increment: 1 },
      },
    });
  }

  // Step 4: Seed the 10 canonical cross-project defect patterns so evolution works out of the box
  const evolution = new QualityEvolutionEngine();
  await evolution.seedDefaultDefectPatterns(project.id);

  // Render structured onboarding confirmation table covering repositories, environments,
  // configured actor personas, and strictly read-only database verification oracles.
  printHeader('AQA Project Initialized', absPath);
  printKeyValueTable([
    ['Project ID', project.id],
    ['Slug', project.slug],
    ['Name', project.name],
    ['Repositories', profile.repositories.length],
    ['Environments', envs.length],
    ['Actors', profile.actors.length],
    ['Read-Only DB Oracles', profile.databases.length],
  ]);
}

/**
 * Implements `aqa analyze --full`: runs Engine ① static/semantic scan, Engine ②
 * 7-model synthesis & drift check, Risk scoring, and 14-Dim coverage baseline.
 *
 * Always excludes `qaq/` and `.codegraph/` so the project-agnostic analyzer
 * never indexes the AQA platform's own monorepo sources.
 */
async function runAnalyze(projectRef?: string, repoOverride?: string): Promise<void> {
  const project = await resolveProjectOrLatest(projectRef);
  const profile = getProfileFromProject(project);
  const repoPath =
    repoOverride ??
    project.repositories[0]?.localPath ??
    profile.repositories[0]?.localPath;

  const intel = new ProjectIntelligenceEngine();
  const modeling = new BusinessModelingEngine();
  const risk = new RiskEngine();
  const coverage = new CoverageCalculator();
  // Step 4: Seed the 10 canonical cross-project defect patterns so evolution works out of the box
  const evolution = new QualityEvolutionEngine();

  // Stage 1: Multi-language static/semantic scan (excluding `qaq` so AQA never scans itself)
  let analysisSummary: Awaited<ReturnType<ProjectIntelligenceEngine['analyzeProject']>> | null =
    null;
  if (repoPath && existsSync(repoPath)) {
    analysisSummary = await intel.analyzeProject({
      projectId: project.id,
      repoPath,
      excludePaths: ['node_modules', '.git', 'dist', 'target', 'qaq', '.codegraph'],
      docPaths: profile.repositories[0]?.docPaths,
    });
  }

  // Stage 2: Synthesize 7 business models (Expected vs Actual), score risks, and capture baseline coverage
  const modelSummary = await modeling.buildAndPersistModels({
    projectId: project.id,
    analysisSummary: analysisSummary ?? undefined,
    targetProfile: profile,
  });
  const riskReport = await risk.scoreProjectRisks(project.id, [], {
    persistFeatureScores: true,
  });
  const covRes = await coverage.computeAndPersistSnapshot(project.id);
  await evolution.seedDefaultDefectPatterns(project.id);

  // Render end-to-end static/semantic analysis scorecard across Knowledge Graph,
  // 7 Business Models, Expected-vs-Actual rule drifts, risk hotspots, and 14-dim coverage.
  printHeader('AQA Full Analysis Complete', `${project.name} (${project.slug})`);
  printKeyValueTable([
    ['Files Scanned', analysisSummary?.files ?? 0],
    ['Pages / APIs / Tables', `${analysisSummary?.pages ?? 0} / ${analysisSummary?.apis ?? 0} / ${analysisSummary?.tables ?? 0}`],
    ['Knowledge Graph (Nodes / Edges)', `${analysisSummary?.nodes ?? 0} / ${analysisSummary?.edges ?? 0}`],
    ['Features / Entities / State Machines', `${modelSummary.features} / ${modelSummary.entities} / ${modelSummary.stateMachines}`],
    ['Expected vs Actual Rules', `${modelSummary.expectedRules} / ${modelSummary.actualRules}`],
    ['Rule Drift Detected', modelSummary.driftCount],
    ['Overall Risk Score', `${riskReport.overallRiskScore.toFixed(1)} (${riskReport.overallRiskLevel})`],
    ['14-Dim Coverage Baseline', `${covRes.overallScore.toFixed(1)}% (${covRes.blindSpots.length} blind spots)`],
  ]);
}

/**
 * Implements `aqa test [--full | --diff | --case <code>]`: compiles frozen DSL
 * plans, executes runners + 8-layer Oracle, deduplicates defects, and refreshes
 * 14-dimension coverage. Supports `Defect.reproCommand` directly via `--case`.
 *
 * Regression-protection invariant:
 * - In `FULL` and `CHANGE_IMPACT` modes, all active `isRegression: true` historical
 *   defect guards are placed ahead of general suite cases so `maxCases` caps never
 *   drop permanent regression checks.
 */
async function runTests(options: {
  project?: string;
  full?: boolean;
  diff?: boolean;
  base?: string;
  caseCode?: string;
  prompt?: string;
  strategies?: string[];
  maxCases?: number;
}): Promise<void> {
  const project = await resolveProjectOrLatest(options.project);
  const profile = getProfileFromProject(project);
  const mode = options.caseCode
    ? 'SINGLE_CASE'
    : options.diff
      ? 'CHANGE_IMPACT'
      : options.prompt
        ? 'PROMPT_DRIVEN'
        : 'FULL';

  const intel = new ProjectIntelligenceEngine();
  const testGen = new TestGenerationEngine();
  const oracleEngine = new TestOracleEngine();
  // Step 4: Seed the 10 canonical cross-project defect patterns so evolution works out of the box
  const evolution = new QualityEvolutionEngine();
  const coverage = new CoverageCalculator();
  const evidenceStore = new EvidenceStore();
  const policyEngine = new PolicyEngine();

  // Stage 1: Compute git diff blast radius when `--diff` is requested without `--case`
  let diffImpactedNodeIds: string[] | undefined;
  if (options.diff && !options.caseCode) {
    const repoPath = project.repositories[0]?.localPath;
    if (repoPath && existsSync(repoPath)) {
      const diff = await intel.analyzeGitDiffImpact(
        project.id,
        repoPath,
        options.base ?? 'HEAD~1'
      );
      diffImpactedNodeIds = diff.impact.impactedNodeIds;
    }
  }

  // Stage 2: Create a RUNNING TestRun header row so all TestExecutions and Evidence link cleanly
  const run = await prisma.testRun.create({
    data: {
      projectId: project.id,
      mode,
      prompt: options.caseCode ? `Single case: ${options.caseCode}` : options.prompt,
      status: 'RUNNING',
      triggeredBy: 'aqa-cli',
      startedAt: new Date(),
    },
  });

  // Stage 3: Select either the targeted single case (`--case REG_*`) or generate & merge suite
  let generatedCount = 0;
  let cases;
  if (options.caseCode) {
    // Match by TestCase.code (e.g., `REG_xxx` or `FINOPS-API-01`) or primary ID
    cases = await prisma.testCase.findMany({
      where: {
        projectId: project.id,
        OR: [{ code: options.caseCode }, { id: options.caseCode }],
      },
      orderBy: { version: 'desc' },
      take: 1,
    });
    if (cases.length === 0) {
      await prisma.testRun.update({
        where: { id: run.id },
        data: { status: 'ERROR', finishedAt: new Date() },
      });
      throw new Error(
        `TestCase '${options.caseCode}' not found in project '${project.slug}'.`
      );
    }
  } else {
    const gen = await testGen.generateForProject({
      projectId: project.id,
      targetProfile: profile,
      strategies: options.strategies as TestGenerationStrategyInput[] | undefined,
      diffImpactedNodeIds,
      prompt: options.prompt,
      persist: true,
    });
    generatedCount = gen.testCasesCreated;

    const maxCases = options.maxCases ?? 10;
    const forceRegressions = mode === 'FULL' || mode === 'CHANGE_IMPACT';
    // Always include active historical-defect regression guards (`isRegression: true`)
    // ahead of general suite cases in FULL and CHANGE_IMPACT CLI runs.
    const [generalCases, regressionCases] = await Promise.all([
      prisma.testCase.findMany({
        where: { projectId: project.id, status: 'ACTIVE' },
        orderBy: [{ priority: 'asc' }, { updatedAt: 'desc' }],
        take: maxCases,
      }),
      forceRegressions
        ? prisma.testCase.findMany({
            where: { projectId: project.id, status: 'ACTIVE', isRegression: true },
            orderBy: [{ priority: 'asc' }, { updatedAt: 'desc' }],
          })
        : Promise.resolve([]),
    ]);
  // Deduplicate active regression guards ahead of general cases so `maxCases`
  // caps never evict permanent historical-defect regression tests.
  const seenIds = new Set<string>();
    const mergedCases: typeof generalCases = [];
    for (const rc of regressionCases) {
      if (!seenIds.has(rc.id)) {
        seenIds.add(rc.id);
        mergedCases.push(rc);
      }
    }
    const targetCount = Math.max(maxCases, mergedCases.length);
    for (const gc of generalCases) {
      if (mergedCases.length >= targetCount) break;
      if (!seenIds.has(gc.id)) {
        seenIds.add(gc.id);
        mergedCases.push(gc);
      }
    }
    cases = mergedCases;
  }

  const registry = createDefaultRunnerRegistry({
    evidenceStore,
    policyEngine,
    headless: true,
  });

  const counts: Record<string, number> = {
    PASSED: 0,
    FAILED: 0,
    INCONCLUSIVE: 0,
    BLOCKED: 0,
    INFRA_ERROR: 0,
    FLAKY: 0,
  };
  let defects = 0;
  const caseRows: Array<Array<string | number>> = [];

  // Execute each frozen test case sequentially through the Runner Cluster -> 8-Layer Oracle
  for (const tc of cases) {
    // Recompile DSL to derive required runners and SHA-256 frozenExpectationHash
    const dsl = parseTestDsl(tc.dslJson ?? tc.dslYaml);
    const plan: CompiledExecutionPlan = compileTestDsl(dsl, { strictBindings: false });

    const execRec = await prisma.testExecution.create({
      data: {
        testRunId: run.id,
        testCaseId: tc.id,
        verdict: 'INCONCLUSIVE',
        runnerName: plan.requiredRunners.join(','),
        frozenExpectationHash: plan.frozenExpectationHash,
        startedAt: new Date(),
      },
    });

    // Execute compiled plan inside sandboxed runner registry
    const planRes = await executeCompiledPlan(plan, {
      targetProfile: profile,
      registry,
      evidenceStore,
      policyEngine,
      projectId: project.id,
      runId: run.id,
      executionId: execRec.id,
      testCaseId: tc.id,
    });

    // Persist step-level timings and outputs so Console Web Execution Center shows full traces
    for (let i = 0; i < planRes.stepResults.length; i += 1) {
      const st = planRes.stepResults[i];
      await prisma.stepExecution.create({
        data: {
          testExecutionId: execRec.id,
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

    // Independent 8-layer Oracle verifies frozen expectations and assigns 6-state verdict
    const oracle = await oracleEngine.evaluate({
      compiledPlan: plan,
      executionResult: planRes,
      targetProfile: profile,
      projectId: project.id,
      testRunId: run.id,
      testExecutionId: execRec.id,
      persist: true,
    });

    counts[oracle.verdict] = (counts[oracle.verdict] ?? 0) + 1;
    await prisma.testExecution.update({
      where: { id: execRec.id },
      data: {
        verdict: oracle.verdict,
        frozenHashVerified: oracle.frozenHashVerified,
        durationMs: planRes.durationMs,
        oracleSummaryJson: oracle as unknown as Prisma.InputJsonValue,
        finishedAt: new Date(),
      },
    });

    caseRows.push([
      tc.code,
      formatVerdictBadge(oracle.verdict),
      `${planRes.durationMs}ms`,
      `${oracle.assertionResults.filter((a) => a.passed).length}/${oracle.assertionResults.length}`,
    ]);

  // Record a deduplicated defect evidence chain only on true assertion failures
    if (oracle.verdict === 'FAILED') {
      await evolution.analyzeAndRecordDefect({
        projectId: project.id,
        testRunId: run.id,
        testExecutionId: execRec.id,
        title: `[${tc.code}] ${tc.name} failed`,
        expectedBehavior: 'All frozen assertions pass',
        actualBehavior: oracle.assertionResults
          .filter((a) => !a.passed)
          .map((a) => a.message)
          .join('; '),
        failingDsl: dsl,
        persist: true,
      });
      defects += 1;
    }
  }

  // Stage 4: Recompute honest-denominator 14-dimension coverage and finalize TestRun status
  const cov = await coverage.computeAndPersistSnapshot(project.id, run.id);
  const status = counts.FAILED > 0 ? 'FAILED' : counts.PASSED > 0 ? 'PASSED' : 'COMPLETED';
  await prisma.testRun.update({
    where: { id: run.id },
    data: {
      status,
      summaryJson: { mode, counts, defects, coverageOverallScore: cov.overallScore } as Prisma.InputJsonValue,
      finishedAt: new Date(),
    },
  });

  // Render terminal execution scorecard and per-case Oracle verdict breakdown table
  printHeader('AQA Test Execution Complete', `${project.name} | Run ${run.id}`);
  printKeyValueTable([
    ['Mode', mode],
    ['Status', formatVerdictBadge(status)],
    ['Generated Cases', generatedCount],
    ['Executed Cases', cases.length],
    ['Passed / Failed / Inconclusive', `${counts.PASSED} / ${counts.FAILED} / ${counts.INCONCLUSIVE}`],
    ['Defects Recorded', defects],
    ['14-Dim Coverage', `${cov.overallScore.toFixed(1)}%`],
  ]);
  if (caseRows.length > 0) {
    printDataTable(['Test Case', 'Verdict', 'Duration', 'Assertions Passed'], caseRows);
  }
}

/**
 * Implements `aqa explore --deep`: runs authenticated stateful SPA exploration,
 * persists states/transitions/anomalies into `TestRun.summaryJson`, and triggers
 * the coverage feedback loop.
 *
 * Ordering invariant: `TestRun.summaryJson` is written BEFORE calling
 * `CoverageCalculator.computeAndPersistSnapshot` so newly discovered UI states
 * and interactions are credited in the 14-dimension coverage snapshot.
 */
async function runExplore(options: {
  project?: string;
  maxSteps?: number;
  maxDurationMs?: number;
  strategy?: string;
}): Promise<void> {
  const project = await resolveProjectOrLatest(options.project);
  const profile = getProfileFromProject(project);
  const explorer = new AutonomousExplorationEngine();
  const coverage = new CoverageCalculator();
  const evidenceStore = new EvidenceStore();
  const policyEngine = new PolicyEngine();

  // Create an EXPLORATORY TestRun header and seed safe non-parameterized SPA routes
  const run = await prisma.testRun.create({
    data: {
      projectId: project.id,
      mode: 'EXPLORATORY',
      status: 'RUNNING',
      triggeredBy: 'aqa-cli',
      startedAt: new Date(),
    },
  });

  // Seed discovered Knowledge Graph routes so exploration covers real application pages
  const seedRoutes = await loadSeedRoutes(project.id);
  const summary = await explorer.explore({
    projectId: project.id,
    testRunId: run.id,
    targetProfile: profile,
    seedRoutes,
    strategy: (options.strategy as ExplorationStrategy) ?? 'COVERAGE_GUIDED',
    maxSteps: options.maxSteps ?? 15,
    maxDurationMs: options.maxDurationMs ?? 45_000,
    evidenceStore,
    policyEngine,
    headless: true,
  });

  // Persist states/transitions BEFORE coverage computation so CoverageCalculator credits explored routes
  await prisma.testRun.update({
    where: { id: run.id },
    data: {
      status: summary.anomaliesDetected > 0 ? 'FAILED' : 'PASSED',
      summaryJson: {
        ...summary,
        mode: 'EXPLORATORY',
        seedRoutesUsed: seedRoutes,
      } as unknown as Prisma.InputJsonValue,
      finishedAt: new Date(),
    },
  });

  const cov = await coverage.computeAndPersistSnapshot(project.id, run.id);

  // Render exploration telemetry scorecard summarizing visited SPA states, transitions,
  // captured anomalies, and updated 14-dimension coverage feedback.
  printHeader('AQA Deep Exploration Complete', `${project.name} | Run ${run.id}`);
  printKeyValueTable([
    ['Strategy', summary.strategy],
    ['Personas', summary.personasUsed.join(', ')],
    ['Seed Routes', seedRoutes.length],
    ['Steps Executed', summary.stepsExecuted],
    ['Unique States Discovered', summary.uniqueStatesDiscovered],
    ['Transitions Explored', summary.transitionsExplored],
    ['Anomalies Detected', summary.anomaliesDetected],
    ['14-Dim Coverage', `${cov.overallScore.toFixed(1)}%`],
  ]);
}

/**
 * Implements `aqa mutation`: runs business-semantic mutation self-evaluation across
 * active frozen TestCases, surfaces surviving Oracle blind spots, and refreshes
 * the `mutationScore` column on the latest 14-dimension `CoverageSnapshot`.
 */
async function runMutation(projectRef?: string): Promise<void> {
  const project = await resolveProjectOrLatest(projectRef);
  const profile = getProfileFromProject(project);
  // Step 4: Seed the 10 canonical cross-project defect patterns so evolution works out of the box
  const evolution = new QualityEvolutionEngine();
  const coverage = new CoverageCalculator();

  await evolution.seedDefaultDefectPatterns(project.id);
  const res = await evolution.runBusinessMutationEvaluation({
    projectId: project.id,
    targetProfile: profile,
    persist: true,
  });
  await coverage.computeAndPersistSnapshot(project.id);

  // Render business-semantic mutation kill score and surviving Oracle blind spots
  printHeader('AQA Business Mutation Self-Evaluation', project.name);
  printKeyValueTable([
    ['Total Mutants', res.totalMutants],
    ['Killed Mutants', res.killedMutants],
    ['Survived Mutants', res.survivedMutants],
    ['Mutation Kill Score', `${res.mutationScore.toFixed(1)}%`],
    ['Surviving Blind Spots', res.survivingBlindSpots.length],
  ]);
}

/**
 * Implements `aqa benchmark`: executes the 10-category Seeded-Defect Benchmark
 * from `qaq/benchmark/seeded-defects.json`, persists a `BenchmarkRun` row into
 * PostgreSQL, and prints weighted recall/precision/localization/repro tables.
 */
async function runBenchmark(projectRef?: string, minScore = 70): Promise<void> {
  const project = await resolveProjectOrLatest(projectRef);
  const { record, metrics } = await executeCliBenchmark(project.id, minScore);

  // Render weighted 10-category benchmark summary and per-category detection table
  printHeader('AQA 10-Category Seeded-Defect Benchmark', `${project.name} | Run ${record.id}`);
  printKeyValueTable([
    ['Benchmark Suite', metrics.suite],
    ['Overall Score', `${metrics.overallScore.toFixed(2)} / 100`],
    ['Verdict', formatVerdictBadge(metrics.passed ? 'PASSED' : 'FAILED')],
    ['Detection Rate', `${metrics.detectionRate.toFixed(1)}% (${metrics.truePositives}/${metrics.totalSeeded})`],
    ['Precision / FPR', `${metrics.precision.toFixed(1)}% / ${metrics.falsePositiveRate.toFixed(1)}%`],
    ['Localization Accuracy', `${metrics.localizationAccuracy.toFixed(1)}%`],
    ['Reproduction Rate', `${metrics.reproductionRate.toFixed(1)}%`],
  ]);

  printDataTable(
    ['Defect Category', 'Detected', 'Rate', 'Evidence Source'],
    metrics.categoryBreakdown.map((c) => [
      c.category,
      `${c.detectedCount}/${c.seededCount}`,
      `${c.detectionRate.toFixed(0)}%`,
      c.evidenceSource,
    ])
  );
}

/**
 * Implements `aqa defects [--project <id>] [--status <status>] [--severity <sev>] [--source <src>]`:
 * lists deduplicated project defects with provenance source (`AUTO | MANUAL | IMPORTED`),
 * severity, triage status, occurrence count, verification state, and title.
 */
async function runDefectsList(options: {
  project?: string;
  status?: string;
  severity?: string;
  source?: string;
}): Promise<void> {
  const project = await resolveProjectOrLatest(options.project);
  const defects = await prisma.defect.findMany({
    where: {
      projectId: project.id,
      ...(options.status ? { status: options.status.toUpperCase() } : {}),
      ...(options.severity ? { severity: options.severity.toUpperCase() } : {}),
      ...(options.source ? { source: options.source.toUpperCase() } : {}),
    },
    orderBy: [{ createdAt: 'desc' }],
    take: 50,
  });

  printHeader('AQA Deduplicated Defects', `${project.name} (${defects.length} matched)`);
  if (defects.length === 0) {
    console.log(chalk.gray('No defects matching the requested filters.'));
    return;
  }

  printDataTable(
    ['ID', 'Source', 'Severity', 'Status', 'Category', 'Count', 'Reproduced', 'Title'],
    defects.map((d) => [
      d.id,
      d.source,
      formatVerdictBadge(d.severity),
      formatVerdictBadge(d.status),
      d.category,
      getDefectOccurrenceCount(d),
      d.reproducedVerified ? 'YES' : 'NO',
      d.title.slice(0, 44),
    ])
  );
}

/**
 * Implements `aqa reverify --defect <defectId>`: re-runs a defect's regression
 * case or shrunk reproduction DSL live against the target SUT to confirm fix or repro.
 */
async function runReverify(defectId?: string): Promise<void> {
  if (!defectId) {
    throw new Error('Please specify --defect <defectId>');
  }
  const defect = await prisma.defect.findUnique({
    where: { id: defectId },
    include: { regressionTestCase: true },
  });
  if (!defect) {
    throw new Error(`Defect '${defectId}' not found`);
  }

  const project = await resolveProjectOrLatest(defect.projectId);
  const profile = getProfileFromProject(project);
  const rawDsl = defect.regressionTestCase?.dslJson ?? defect.regressionTestCase?.dslYaml ?? defect.shrunkReproDsl;
  if (!rawDsl) {
    throw new Error(`Defect '${defectId}' has no linked regression test case or shrunkReproDsl.`);
  }

  // Compile frozen regression plan, execute live against target SUT, and grade via Oracle
  const dsl = parseTestDsl(rawDsl);
  const plan = compileTestDsl(dsl, { strictBindings: false });
  const evidenceStore = new EvidenceStore();
  const policyEngine = new PolicyEngine();
  const oracleEngine = new TestOracleEngine();
  const registry = createDefaultRunnerRegistry({
    evidenceStore,
    policyEngine,
    headless: true,
    allowedHosts: profile.policies.allowedHosts,
  });

  // Record a lightweight SINGLE_CASE TestRun so re-verification leaves an audit trail
  const run = await prisma.testRun.create({
    data: {
      projectId: project.id,
      mode: 'SINGLE_CASE',
      prompt: `CLI reverify defect ${defect.id}`,
      status: 'RUNNING',
      triggeredBy: 'aqa-cli',
      startedAt: new Date(),
    },
  });

  // Execute the compiled regression DSL plan and run independent 8-layer Oracle grading
  const planRes = await executeCompiledPlan(plan, {
    targetProfile: profile,
    registry,
    evidenceStore,
    policyEngine,
    projectId: project.id,
    runId: run.id,
    testCaseId: defect.regressionTestCaseId ?? dsl.id,
  });

  const oracle = await oracleEngine.evaluate({
    compiledPlan: plan,
    executionResult: planRes,
    targetProfile: profile,
    projectId: project.id,
    testRunId: run.id,
    persist: true,
  });

  // Derive operator status suggestion: PASSED -> FIXED, FAILED -> CONFIRMED (still reproduces)
  const passed = oracle.verdict === 'PASSED';
  const stillReproduces = oracle.verdict === 'FAILED';
  const suggestedStatus = passed ? 'FIXED' : stillReproduces ? 'CONFIRMED' : defect.status;

  await prisma.defect.update({
    where: { id: defect.id },
    data: {
      reproducedVerified: stillReproduces ? true : defect.reproducedVerified,
    },
  });
  await prisma.testRun.update({
    where: { id: run.id },
    data: {
      status: passed ? 'PASSED' : stillReproduces ? 'FAILED' : 'COMPLETED',
      finishedAt: new Date(),
    },
  });

  // Render live re-verification outcome including auto-suggested triage status
  printHeader('AQA Defect Re-Verification Result', `${defect.id} | ${defect.title}`);
  printKeyValueTable([
    ['Run ID', run.id],
    ['Oracle Verdict', formatVerdictBadge(oracle.verdict)],
    ['Regression Passed', passed ? 'YES (Bug appears FIXED)' : 'NO (Bug still reproduces or inconclusive)'],
    ['Auto-Suggested Status', formatVerdictBadge(suggestedStatus)],
    ['Duration', `${planRes.durationMs}ms`],
  ]);
}

/**
 * Implements `aqa report [--project <id>] [--format markdown|html] [--out <path>]`:
 * generates a full 12-section QA & Release Gate report (including 3-pillar Security
 * Compliance and Historical Defect Prevention metrics) to disk or stdout.
 */
async function runReport(options: {
  project?: string;
  format?: string;
  out?: string;
}): Promise<void> {
  const project = await resolveProjectOrLatest(options.project);
  const fmt = (options.format ?? 'markdown').toLowerCase() === 'html' ? 'html' : 'markdown';
  const content = await generateCliProjectReport(project.id, fmt);

  if (options.out) {
    const absOut = resolve(options.out);
    mkdirSync(dirname(absOut), { recursive: true });
    writeFileSync(absOut, content, 'utf-8');
    printHeader('AQA Quality Report Exported', `${project.name} (${fmt.toUpperCase()})`);
    printKeyValueTable([
      ['Output Path', absOut],
      ['Format', fmt],
      ['Size (bytes)', Buffer.byteLength(content, 'utf-8')],
    ]);
    return;
  }

  console.log(content);
}

/**
 * Implements `aqa status`: checks live health of Postgres (:5438), Redis (:6388),
 * Platform API (:4800), and Console Web (:4801), and lists registered projects
 * alongside their latest release verdicts.
 */
async function runStatus(): Promise<void> {
  const apiPort = Number.parseInt(process.env.AQA_API_PORT ?? '4800', 10);
  const webPort = Number.parseInt(process.env.AQA_WEB_PORT ?? '4801', 10);
  const pgPort = Number.parseInt(process.env.AQA_PG_PORT ?? '5438', 10);
  const redisPort = Number.parseInt(process.env.AQA_REDIS_PORT ?? '6388', 10);

  // Execute all 4 independent live service health checks concurrently (`aqa-postgres`,
  // `aqa-redis`, `platform-api`, `console-web`) and render a tabular diagnostic summary.
  // When PostgreSQL is reachable, also display the 10 most recently active onboarded projects.
  const [dbHealth, redisUp, apiUp, webUp] = await Promise.all([
    checkDatabaseHealth().catch(() => ({ ok: false, latencyMs: 0 })),
    probeTcpPort('127.0.0.1', redisPort),
    probeHttp200(`http://127.0.0.1:${apiPort}/api/v1/health`),
    probeHttp200(`http://127.0.0.1:${webPort}/`),
  ]);

  printHeader('AQA Platform Live Status', new Date().toISOString());
  printDataTable(
    ['Service', 'Port', 'Status', 'Endpoint'],
    [
      ['aqa-postgres', pgPort, formatVerdictBadge(dbHealth.ok ? 'UP' : 'DOWN'), `postgresql://127.0.0.1:${pgPort}/aqa_platform`],
      ['aqa-redis', redisPort, formatVerdictBadge(redisUp ? 'UP' : 'DOWN'), `redis://127.0.0.1:${redisPort}`],
      ['platform-api', apiPort, formatVerdictBadge(apiUp ? 'UP' : 'DOWN'), `http://127.0.0.1:${apiPort}/api/v1/health`],
      ['console-web', webPort, formatVerdictBadge(webUp ? 'UP' : 'DOWN'), `http://127.0.0.1:${webPort}/`],
    ]
  );

  // Only query Prisma project summaries when Postgres itself responded UP
  if (!dbHealth.ok) return;

  const projects = await prisma.project.findMany({
    orderBy: { updatedAt: 'desc' },
    take: 10,
    include: {
      releaseDecisions: { orderBy: { decidedAt: 'desc' }, take: 1 },
      coverageSnapshots: { orderBy: { createdAt: 'desc' }, take: 1 },
      _count: { select: { testCases: true, testRuns: true, defects: true } },
    },
  });

  if (projects.length > 0) {
    console.log(chalk.bold('\nRegistered Projects:'));
    printDataTable(
      ['Slug', 'Name', 'Cases', 'Runs', 'Defects', 'Coverage', 'Latest Verdict'],
      projects.map((p) => [
        p.slug,
        p.name,
        p._count.testCases,
        p._count.testRuns,
        p._count.defects,
        `${(p.coverageSnapshots[0]?.overallScore ?? 0).toFixed(1)}%`,
        formatVerdictBadge(p.releaseDecisions[0]?.verdict ?? 'PENDING'),
      ])
    );
  }
}

/**
 * Implements `aqa release-check`: evaluates and persists the formal release gate
 * (`ALLOW | WARN | BLOCK`) against TargetProfile thresholds, open CRITICAL/HIGH
 * defects, business rule drift, 14-dim coverage, mutation score, and the latest
 * `SecurityAuditRun` compliance verdict.
 */
async function runReleaseCheck(projectRef?: string): Promise<void> {
  const project = await resolveProjectOrLatest(projectRef);
  const profile = getProfileFromProject(project);
  // Step 4: Seed the 10 canonical cross-project defect patterns so evolution works out of the box
  const evolution = new QualityEvolutionEngine();

  const decision = await evolution.evaluateReleaseDecision(
    project.id,
    undefined,
    profile.releaseGates,
    true
  );

  // Render formal Release Readiness Gate verdict, composite quality/risk scores,
  // blocking defect count, rule drift ratio, and itemized gating reasons.
  printHeader('AQA Release Readiness Gate', project.name);
  printKeyValueTable([
    ['Verdict', formatVerdictBadge(decision.verdict)],
    ['Quality Score', `${decision.qualityScore.toFixed(1)} / 100`],
    ['Risk Score', `${decision.riskScore.toFixed(1)} / 100`],
    ['Blocking Defects', decision.blockingDefects.length],
    ['Rule Drift', `${decision.ruleDriftSummary.driftedRules} drifted / ${decision.ruleDriftSummary.totalRules} total`],
    ['Coverage Score', `${decision.coverageSummary.overallScore.toFixed(1)}%`],
    ['Mutation Score', `${decision.coverageSummary.mutationScore.toFixed(1)}%`],
  ]);
  if (decision.reasons.length > 0) {
    console.log(chalk.bold('\nGate Reasons:'));
    for (const r of decision.reasons) {
      console.log(`  - ${r}`);
    }
  }
}

/**
 * Implements `aqa run "<prompt>"`: routes natural-language QA tasks through the
 * QA Supervisor agent and executes each planned stage sequentially.
 *
 * Supported Supervisor stage directives:
 * - `analyze`: Engine ① + Engine ② full static/semantic project analysis
 * - `test-diff` / `test-full`: Git-diff or full frozen Test DSL suite execution
 * - `explore`: Multi-persona Playwright stateful autonomous UI exploration
 * - `mutation`: 12-mutant business-semantic self-evaluation
 * - `release-check`: Formal Release Gate (`ALLOW | WARN | BLOCK`) decision
 */
async function runNaturalLanguage(prompt: string, projectRef?: string): Promise<void> {
  const project = await resolveProjectOrLatest(projectRef);
  const supervisor = createQaSupervisorAgent();
  const ctx = createAgentContext({ projectId: project.id });
  const planRes = await supervisor.execute({ projectId: project.id, prompt }, ctx);

  if (planRes.status !== 'SUCCEEDED' || !planRes.output) {
    throw new Error(planRes.error ?? 'QA Supervisor failed to plan natural language task');
  }

  const { plan, assignedRoles } = planRes.output;
  printHeader('AQA QA Supervisor Execution Plan', prompt);
  printKeyValueTable([
    ['Project', `${project.name} (${project.slug})`],
    ['Mode', plan.mode],
    ['Stages', plan.stages.join(' -> ')],
    ['Strategies', plan.strategies.join(', ')],
    ['Assigned Roles', assignedRoles.join(', ')],
  ]);

  // Execute each Supervisor-planned pipeline stage sequentially (analyze -> test -> explore -> mutation -> gate)
  for (const stage of plan.stages) {
    if (stage === 'analyze') {
      await runAnalyze(project.id);
    } else if (stage === 'test-diff') {
      await runTests({
        project: project.id,
        diff: true,
        prompt,
        strategies: plan.strategies,
      });
    } else if (stage === 'test-full') {
      await runTests({
        project: project.id,
        full: true,
        prompt,
        strategies: plan.strategies,
      });
    } else if (stage === 'explore') {
      await runExplore({
        project: project.id,
        maxSteps: 12,
      });
    } else if (stage === 'mutation') {
      await runMutation(project.id);
    } else if (stage === 'release-check') {
      await runReleaseCheck(project.id);
    }
  }
}

/**
 * Maps friendly CLI `--domains` tokens (such as `privilege`, `crypto`, `corporate`,
 * `privacy`, `api`, `ai`) and canonical `SecurityDomain` enum names into a
 * deduplicated list of `SecurityDomain` values for `aqa security`.
 *
 * Supported pillar aliases:
 * - `privilege` / `rbac` -> `['PRIVILEGE_ESCALATION']`
 * - `crypto` -> `['CRYPTO_STANDARD', 'DATA_PRIVACY']`
 * - `privacy` / `pii` -> `['DATA_PRIVACY']`
 * - `corporate` -> `['CORPORATE_GOVERNANCE', 'API_SECURITY', 'AI_SECURITY']`
 *
 * @param rawDomains - Comma-separated CLI `--domains` option string
 * @returns Deduplicated `SecurityDomain[]`, or `undefined` when auditing all enabled domains
 */
export function resolveCliSecurityDomains(rawDomains?: string): SecurityDomain[] | undefined {
  if (!rawDomains || !rawDomains.trim()) {
    return undefined;
  }
  // Map shorthand pillar keywords onto canonical `@aqa/shared-types` SecurityDomain groups
  const aliasMap: Record<string, SecurityDomain[]> = {
    privilege: ['PRIVILEGE_ESCALATION'],
    rbac: ['PRIVILEGE_ESCALATION'],
    crypto: ['CRYPTO_STANDARD', 'DATA_PRIVACY'],
    privacy: ['DATA_PRIVACY'],
    pii: ['DATA_PRIVACY'],
    corporate: ['CORPORATE_GOVERNANCE', 'API_SECURITY', 'AI_SECURITY'],
    governance: ['CORPORATE_GOVERNANCE'],
    api: ['API_SECURITY'],
    ai: ['AI_SECURITY'],
  };
  const resolved = new Set<SecurityDomain>();
  for (const rawTok of rawDomains.split(',')) {
    const tok = rawTok.trim();
    if (!tok) continue;
    const lower = tok.toLowerCase();
    const upper = tok.toUpperCase();
    if (aliasMap[lower]) {
      for (const d of aliasMap[lower]) resolved.add(d);
    } else if ((SECURITY_DOMAINS as readonly string[]).includes(upper)) {
      resolved.add(upper as SecurityDomain);
    } else {
      throw new Error(
        `Unknown security domain '${tok}'. Use privilege, crypto, corporate, or canonical values: ${SECURITY_DOMAINS.join(', ')}`
      );
    }
  }
  return resolved.size > 0 ? Array.from(resolved) : undefined;
}

/**
 * Implements `aqa security [--project <id>] [--domains privilege,crypto,corporate]`:
 *
 * Execution pipeline:
 * 1. Resolves target project and `TargetProfile` (defaulting to most recently updated project).
 * 2. Idempotently seeds all 14 built-in corporate compliance rules into PostgreSQL when empty.
 * 3. Authenticates `TargetProfile.actors` via `ApiRunner` (with graceful offline degradation).
 * 4. Wires a strictly read-only SQL callback enforced by `PolicyEngine.assertReadOnlySql`
 *    plus `DatabaseRunner.executeReadOnlyQuery` (`SET SESSION TRANSACTION READ ONLY`).
 * 5. Invokes `runCorporateSecurityAudit`, persists `SecurityAuditRun`, and renders 3-pillar
 *    compliance scorecards plus prioritized finding tables in the terminal.
 */
async function runSecurityAuditCli(options: {
  project?: string;
  domains?: string;
}): Promise<void> {
  const project = await resolveProjectOrLatest(options.project);
  const profile = getProfileFromProject(project);
  const selectedDomains = resolveCliSecurityDomains(options.domains);
  const policyEngine = new PolicyEngine();

  // Auto-seed all 14 built-in security & corporate compliance rules on first run
  const existingRuleCount = await prisma.securityComplianceRule.count({
    where: { projectId: project.id },
  });
  if (existingRuleCount === 0) {
    for (const rule of BUILTIN_SECURITY_COMPLIANCE_RULES) {
      await prisma.securityComplianceRule.upsert({
        where: { projectId_code: { projectId: project.id, code: rule.code } },
        create: {
          projectId: project.id,
          code: rule.code,
          name: rule.name,
          domain: rule.domain,
          checkKind: rule.checkKind,
          severity: rule.severity ?? 'HIGH',
          standardRef: rule.standardRef ?? null,
          description: rule.description ?? null,
          configJson: (rule.configJson ?? {}) as Prisma.InputJsonValue,
          remediation: rule.remediation ?? null,
          builtIn: true,
          enabled: rule.enabled ?? true,
          version: 1,
        },
        update: {},
      });
    }
  }

  const dbRules = await prisma.securityComplianceRule.findMany({
    where: { projectId: project.id, enabled: true },
    orderBy: [{ builtIn: 'desc' }, { domain: 'asc' }, { code: 'asc' }],
  });

  // Convert Prisma SecurityComplianceRule rows into engine rule definitions
  const ruleDefs: CorporateComplianceRuleDefinition[] = dbRules.map((r) => ({
    id: r.id,
    code: r.code,
    name: r.name,
    domain: r.domain,
    checkKind: r.checkKind,
    severity: r.severity,
    standardRef: r.standardRef,
    description: r.description,
    configJson: r.configJson,
    remediation: r.remediation,
    builtIn: r.builtIn,
    enabled: r.enabled,
  }));

  // Authenticate configured actors concurrently with graceful offline degradation
  const apiRunner = new ApiRunner({
    policyEngine,
    allowedHosts: profile.policies.allowedHosts,
    defaultTimeoutMs: 8_000,
  });
  const gatewayBaseUrl =
    profile.endpoints.find((ep) => ep.kind === 'api')?.baseUrl ??
    profile.environments[0]?.apiBaseUrl ??
    profile.environments[0]?.baseUrl;

  const actorSessions: ActorSession[] = [];
  if (profile.actors.length > 0) {
    const settled = await Promise.allSettled(
      profile.actors.map(async (actor) => {
        const { session } = await apiRunner.authenticateActor({
          actorId: actor.id,
          role: actor.role,
          tenantId: actor.tenantId,
          authStrategy: actor.authStrategy,
          credentials: actor.credentials,
          defaultHeaders: actor.defaultHeaders,
          gatewayBaseUrl,
          companyId: actor.credentials?.companyId ?? actor.tenantId,
          timeoutMs: 8_000,
        });
        return {
          ...session,
          metadata: {
            ...(session.metadata ?? {}),
            name: actor.name,
            permissions: actor.permissions,
            ...(actor.credentials?.deptId ? { deptId: actor.credentials.deptId } : {}),
            ...(actor.credentials?.canViewRawRate !== undefined
              ? { canViewRawRate: actor.credentials.canViewRawRate }
              : {}),
          },
        } satisfies ActorSession;
      })
    );
    for (const s of settled) {
      if (s.status === 'fulfilled') actorSessions.push(s.value);
    }
  }

  // Build strictly read-only SQL callback enforced by PolicyEngine + DatabaseRunner
  const dbRunner = new DatabaseRunner({
    policyEngine: { assertReadOnlySql: (sql: string) => policyEngine.assertReadOnlySql(sql) },
    defaultMaxRows: 50,
  });
  const sqlDbs = profile.databases.filter(
    (d) => d.dialect === 'mysql' || d.dialect === 'postgres'
  );
  const queryReadOnlyDb: ReadOnlyDbQueryFn | undefined =
    sqlDbs.length > 0
      ? async (dbName: string, sql: string) => {
          policyEngine.assertReadOnlySql(sql);
          const norm = dbName.trim().toLowerCase();
          const matched =
            sqlDbs.find(
              (d) =>
                d.id.toLowerCase() === norm ||
                (d.database && d.database.toLowerCase() === norm) ||
                d.name.toLowerCase() === norm
            ) ?? (norm === 'default' ? sqlDbs[0] : undefined);
          if (!matched) {
            throw new Error(`Read-only DB '${dbName}' not configured in TargetProfile`);
          }
          const dialect: 'mysql' | 'postgres' =
            matched.dialect === 'postgres' ? 'postgres' : 'mysql';
          const { rows } = await dbRunner.executeReadOnlyQuery(
            {
              id: matched.id,
              dialect,
              connectionUri: matched.connectionUri,
              host: matched.host ?? '127.0.0.1',
              port: matched.port ?? (dialect === 'postgres' ? 5432 : 3306),
              database: matched.database,
              user: matched.user,
              password: matched.password,
              maxRows: Math.min(matched.maxRows ?? 50, 100),
            },
            sql
          );
          return rows;
        }
      : undefined;

  // Resolve repo path and mandatory static-walk exclusion directories
  const primaryRepo = project.repositories[0];
  const candidateRepoPath = primaryRepo?.localPath ?? profile.repositories[0]?.localPath;
  const repoPath =
    candidateRepoPath && existsSync(candidateRepoPath) ? candidateRepoPath : undefined;
  const excludePaths = Array.from(
    new Set([
      'node_modules',
      '.git',
      'dist',
      'target',
      'qaq',
      '.codegraph',
      '.turbo',
      '.runtime',
      'logs',
      ...(Array.isArray(primaryRepo?.excludePathsJson)
        ? primaryRepo.excludePathsJson.filter((v): v is string => typeof v === 'string')
        : profile.repositories[0]?.excludePaths ?? []),
    ])
  );

  // Invoke the 3-pillar Corporate Security & Compliance audit engine across static,
  // live HTTP/RBAC/PII, and strictly read-only DB password-hash checks.
  const auditResult = await runCorporateSecurityAudit({
    projectId: project.id,
    repoPath,
    excludePaths,
    targetProfile: profile,
    rules: ruleDefs,
    domains: selectedDomains,
    actorSessions,
    queryReadOnlyDb,
    includeRuntimeChecks: true,
  });

  // Persist audit snapshot into PostgreSQL (`SecurityAuditRun`) for Console Web & reports
  const persistedRun = await prisma.securityAuditRun.create({
    data: {
      projectId: project.id,
      domainsJson: auditResult.auditedDomains as unknown as Prisma.InputJsonValue,
      totalChecks: auditResult.totalChecks,
      passedChecks: auditResult.passedChecks,
      failedChecks: auditResult.failedChecks,
      warningChecks: auditResult.warningChecks,
      complianceScore: auditResult.complianceScore,
      verdict: auditResult.verdict,
      findingsJson: auditResult.findings as unknown as Prisma.InputJsonValue,
      summaryJson: auditResult.summary as unknown as Prisma.InputJsonValue,
      startedAt: new Date(auditResult.startedAt),
      finishedAt: new Date(auditResult.finishedAt),
    },
  });

  // Print human-readable audit scorecard summarizing compliance score, verdict,
  // authenticated actor coverage, RBAC matrix probes, and compliant crypto hits.
  printHeader(
    'AQA Corporate Security & Compliance Audit',
    `${project.name} | Audit Run ${persistedRun.id}`
  );
  printKeyValueTable([
    ['Compliance Score', `${auditResult.complianceScore.toFixed(1)} / 100`],
    ['Overall Verdict', formatVerdictBadge(auditResult.verdict)],
    ['Passed / Warn / Failed', `${auditResult.passedChecks} / ${auditResult.warningChecks} / ${auditResult.failedChecks} (Total ${auditResult.totalChecks})`],
    ['Authenticated Actors', `${actorSessions.length} / ${profile.actors.length}`],
    ['RBAC Matrix Probes', auditResult.matrix.length],
    ['Compliant Crypto Found', auditResult.cryptoSummary.compliantAlgorithmsFound.map((c) => `${c.algorithm}(${c.matchCount})`).join(', ') || 'None'],
    ['Duration', `${auditResult.durationMs}ms`],
  ]);

  // Print per-domain 3-pillar scorecard table (Privilege / Crypto+PII / Corporate+AI)
  if (auditResult.domainSummaries.length > 0) {
    console.log(chalk.bold('\nSecurity Pillar & Domain Breakdown:'));
    printDataTable(
      ['Domain', 'Passed', 'Warn', 'Failed', 'Score', 'Verdict'],
      auditResult.domainSummaries.map((d) => [
        d.domain,
        d.passedChecks,
        d.warningChecks,
        d.failedChecks,
        `${d.complianceScore.toFixed(1)}%`,
        formatVerdictBadge(d.verdict),
      ])
    );
  }

  // Print top 30 detailed findings with standard citations and redacted locations
  if (auditResult.findings.length > 0) {
    console.log(chalk.bold('\nSecurity & Compliance Findings:'));
    printDataTable(
      ['Rule', 'Severity', 'Status', 'Standard Ref', 'Location', 'Title'],
      auditResult.findings.slice(0, 30).map((f) => [
        f.ruleCode,
        formatVerdictBadge(f.severity),
        formatVerdictBadge(f.status),
        (f.standardRef ?? '-').slice(0, 26),
        (f.location ?? f.target ?? f.endpoint ?? '-').slice(0, 34),
        f.title.slice(0, 44),
      ])
    );
  }
}

/**
 * Implements `aqa defect-add`: records either a single manual historical defect
 * or bulk-imports a JSON/YAML historical defect catalog via `--file`.
 *
 * Recurrence-prevention closed-loop artifacts generated per historical defect:
 * 1. Fingerprint-deduplicated `Defect` (`source = 'MANUAL' | 'IMPORTED'`) with `preventionRule`.
 * 2. Upserted reusable `DefectPattern` (`source = 'MANUAL'`, `enabled = true`).
 * 3. Compiled SHA-256 frozen permanent regression case (`REG_*`, `isRegression = true`).
 * 4. Knowledge Graph homologous risk probes (`HOM_*`) targeting sibling endpoints/modules.
 */
async function runDefectAddCli(options: {
  project?: string;
  title?: string;
  category?: string;
  severity?: string;
  status?: string;
  endpoint?: string;
  module?: string;
  prevention?: string;
  rootCause?: string;
  reportedBy?: string;
  file?: string;
}): Promise<void> {
  const project = await resolveProjectOrLatest(options.project);
  const profile = getProfileFromProject(project);
  const evolution = new QualityEvolutionEngine();

  // Mode 1: Batch import from JSON or YAML file (`--file <path>`)
  if (options.file) {
    const absPath = resolve(options.file);
    if (!existsSync(absPath)) {
      throw new Error(`Historical defects file not found: ${absPath}`);
    }
    const content = readFileSync(absPath, 'utf-8');
    const format: 'json' | 'yaml' = absPath.toLowerCase().endsWith('.json')
      ? 'json'
      : 'yaml';
    const result = await evolution.batchImportHistoricalDefects(
      project.id,
      { format, content },
      {
        defaultSource: 'IMPORTED',
        defaultReportedBy: options.reportedBy,
        targetProfile: profile,
        persist: true,
      }
    );

    printHeader('AQA Historical Defects Batch Import', `${project.name} | ${absPath}`);
    printKeyValueTable([
      ['Total Items', result.total],
      ['Newly Imported', result.imported],
      ['Deduplicated', result.deduplicated],
      ['Patterns Created/Updated', result.patternsCreated],
      ['Regression Cases (REG_*)', result.regressionCasesGenerated],
      ['Homologous Probes (HOM_*)', result.homologousCasesGenerated],
      ['Errors', result.errors.length],
    ]);
    if (result.errors.length > 0) {
      for (const e of result.errors) {
        console.log(chalk.yellow(`  [Row ${e.index}] ${e.title ?? ''}: ${e.error}`));
      }
    }
    return;
  }

  // Mode 2: Single manual historical defect entry
  if (!options.title || !options.title.trim()) {
    throw new Error(
      'Please provide --title "<defect title>" for single entry, or --file <json|yaml> for batch import.'
    );
  }

  const res = await evolution.recordManualHistoricalDefect({
    projectId: project.id,
    title: options.title.trim(),
    category: (options.category?.toUpperCase().trim() ?? 'FUNCTIONAL') as DefectCategory,
    severity: (options.severity?.toUpperCase().trim() ?? 'HIGH') as Severity,
    status: (options.status?.toUpperCase().trim() ?? 'FIXED') as 'FIXED' | 'OPEN' | 'CONFIRMED',
    source: 'MANUAL',
    affectedEndpoint: options.endpoint,
    affectedModule: options.module,
    preventionRule: options.prevention,
    rootCause: options.rootCause,
    reportedBy: options.reportedBy ?? 'aqa-cli',
    targetProfile: profile,
    autoCreatePattern: true,
    autoGenerateRegression: true,
    autoHomologousScan: true,
    persist: true,
  });

  printHeader('AQA Historical Defect Recorded (Recurrence Prevention Loop)', project.name);
  printKeyValueTable([
    ['Defect ID', res.defect.id],
    ['Source / Status', `${res.defect.source} / ${formatVerdictBadge(res.defect.status)}`],
    ['Deduplicated', res.deduplicated ? 'YES (Merged into existing)' : 'NO (Created new)'],
    ['Defect Pattern', res.defectPattern ? `${res.defectPattern.signature} (${res.defectPattern.source})` : 'None'],
    ['Regression Guard', res.regressionTestCase ? `${res.regressionTestCase.code} (isRegression=true)` : 'None'],
    ['Homologous Probes', `${res.homologousCases.length} HOM_* case(s)`],
  ]);
}

/**
 * Builds and returns the Commander CLI program registering all 14 `aqa` commands
 * (`init`, `analyze`, `test`, `explore`, `security`, `defect-add`, `mutation`,
 * `benchmark`, `defects`, `reverify`, `release-check`, `report`, `run`, `status`).
 */
export function createCliProgram(): Command {
  const program = new Command();

  // Build Commander CLI option parsers and action bindings for all 14 AQA commands.
  // Each command cleanly maps CLI flags onto its async runner above while top-level
  // entrypoint error handling guarantees Prisma pool teardown on exit.
  program
    .name('aqa')
    .description('Autonomous QA Platform (AQA) CLI — project-agnostic autonomous testing & quality gate')
    .version('0.1.0');

  // --------------------------------------------------------------------------
  // Onboarding & Static/Semantic Intelligence Commands (`init`, `analyze`)
  // --------------------------------------------------------------------------
  // Command 1: `aqa init` — parse TargetProfile YAML and idempotently onboard project
  program
    .command('init')
    .description('Onboard or update a target project from a TargetProfile YAML manifest')
    .option('-p, --profile <path>', 'Path to target-profile.yaml')
    .action(async (opts: { profile?: string }) => {
      await runInit(opts.profile);
    });

  // Command 2: `aqa analyze` — run Engine ① static scan + Engine ② 7 Business Models
  program
    .command('analyze')
    .description('Run Engine ① Intelligence + Engine ② Business Models + 14-Dim Coverage baseline')
    .option('--full', 'Run full multi-language static & semantic analysis', true)
    .option('--project <id>', 'Target project ID or slug')
    .option('--repo <path>', 'Override repository local path')
    .action(async (opts: { project?: string; repo?: string }) => {
      await runAnalyze(opts.project, opts.repo);
    });

  // --------------------------------------------------------------------------
  // Execution Commands: Full/Diff/Single-Case DSL Suites & Deep UI Exploration
  // --------------------------------------------------------------------------
  // Command 3: `aqa test` — compile & run frozen Test DSL suites (preserving REG_* guards)
  program
    .command('test')
    .description('Generate, compile (frozen SHA-256), execute, and verify Unified Test DSL suites or a single case')
    .option('--full', 'Run full test suite across discovered models')
    .option('--diff', 'Run change-impact tests for git diff')
    .option('--base <ref>', 'Git base ref for --diff mode', 'HEAD~1')
    .option('--case <code>', 'Run a single TestCase or REG_* regression case live')
    .option('--project <id>', 'Target project ID or slug')
    .option('--max-cases <n>', 'Maximum test cases to execute', '10')
    .action(
      async (opts: {
        full?: boolean;
        diff?: boolean;
        base?: string;
        case?: string;
        project?: string;
        maxCases?: string;
      }) => {
        await runTests({
          project: opts.project,
          full: opts.full,
          diff: opts.diff,
          base: opts.base,
          caseCode: opts.case,
          maxCases: Number.parseInt(opts.maxCases ?? '10', 10),
        });
      }
    );

  // Command 4: `aqa explore` — stateful multi-persona Playwright autonomous UI exploration
  program
    .command('explore')
    .description('Run stateful multi-persona autonomous UI exploration with Playwright')
    .option('--deep', 'Run deep coverage/risk-guided exploration', true)
    .option('--project <id>', 'Target project ID or slug')
    .option('--max-steps <n>', 'Maximum exploration steps', '15')
    .option('--strategy <name>', 'BFS | DFS | COVERAGE_GUIDED | RISK_GUIDED | BEAM_SEARCH', 'COVERAGE_GUIDED')
    .action(
      async (opts: {
        project?: string;
        maxSteps?: string;
        strategy?: string;
      }) => {
        await runExplore({
          project: opts.project,
          maxSteps: Number.parseInt(opts.maxSteps ?? '15', 10),
          strategy: opts.strategy,
        });
      }
    );

  // --------------------------------------------------------------------------
  // Security & Corporate Compliance Audit + Historical Defect Manual Memory
  // --------------------------------------------------------------------------
  // Command 5: `aqa security` — 3-pillar corporate security & compliance audit + persistence
  program
    .command('security')
    .description('Run 3-pillar corporate security & compliance audit (RBAC matrix, crypto/privacy, corporate rules)')
    .option('--project <id>', 'Target project ID or slug')
    .option('--domains <list>', 'Comma-separated domain aliases or enum names (e.g. privilege,crypto,corporate)')
    .action(async (opts: { project?: string; domains?: string }) => {
      await runSecurityAuditCli(opts);
    });

  // Command 6: `aqa defect-add` — single historical defect entry or JSON/YAML batch import
  program
    .command('defect-add')
    .description('Record a manual historical defect or batch-import JSON/YAML into the recurrence-prevention loop')
    .option('--project <id>', 'Target project ID or slug')
    .option('--title <title>', 'Historical defect title (required unless --file is provided)')
    .option('--category <category>', 'Defect category (FUNCTIONAL|DATA_INTEGRITY|SECURITY_PERMISSION|...)', 'FUNCTIONAL')
    .option('--severity <severity>', 'Defect severity (CRITICAL|HIGH|MEDIUM|LOW|INFO)', 'HIGH')
    .option('--status <status>', 'Historical status (FIXED|OPEN|CONFIRMED)', 'FIXED')
    .option('--endpoint <endpoint>', 'Affected API endpoint path (used to compile REG_* regression guard)')
    .option('--module <module>', 'Affected business module (used to scope HOM_* homologous risk scan)')
    .option('--prevention <rule>', 'Actionable prevention rule stored on Defect and DefectPattern')
    .option('--root-cause <text>', 'Engineering root cause summary')
    .option('--reported-by <name>', 'Engineer or QA owner recording the historical defect')
    .option('--file <path>', 'Batch import JSON or YAML file containing historical defect items')
    .action(
      async (opts: {
        project?: string;
        title?: string;
        category?: string;
        severity?: string;
        status?: string;
        endpoint?: string;
        module?: string;
        prevention?: string;
        rootCause?: string;
        reportedBy?: string;
        file?: string;
      }) => {
        await runDefectAddCli(opts);
      }
    );

  // --------------------------------------------------------------------------
  // Quality Self-Evaluation: Business Mutation & 10-Category Seeded Benchmark
  // --------------------------------------------------------------------------
  // Command 7: `aqa mutation` — 12-mutant business-semantic test-suite strength audit
  program
    .command('mutation')
    .description('Run business mutation self-evaluation and surface surviving Oracle blind spots')
    .option('--project <id>', 'Target project ID or slug')
    .action(async (opts: { project?: string }) => {
      await runMutation(opts.project);
    });

  // Command 8: `aqa benchmark` — 10-category seeded-defect benchmark suite
  program
    .command('benchmark')
    .description('Run 10-category seeded-defect benchmark and persist a BenchmarkRun score')
    .option('--project <id>', 'Target project ID or slug')
    .option('--min-score <n>', 'Minimum passing benchmark score (0-100)', '70')
    .action(async (opts: { project?: string; minScore?: string }) => {
      await runBenchmark(opts.project, Number.parseFloat(opts.minScore ?? '70'));
    });

  // --------------------------------------------------------------------------
  // Defect Triage, Regression Re-Verification, Release Gate & Report Export
  // --------------------------------------------------------------------------
  // Command 9: `aqa defects` — inspect deduplicated defects with source/status/severity filters
  program
    .command('defects')
    .description('List deduplicated defects with source, severity, triage status, occurrence count & repro commands')
    .option('--project <id>', 'Target project ID or slug')
    .option('--status <status>', 'Filter by status (OPEN|CONFIRMED|IN_PROGRESS|FIXED|FALSE_POSITIVE|WONT_FIX|DUPLICATE)')
    .option('--severity <severity>', 'Filter by severity (CRITICAL|HIGH|MEDIUM|LOW|INFO)')
    .option('--source <source>', 'Filter by source (AUTO|MANUAL|IMPORTED)')
    .action(async (opts: { project?: string; status?: string; severity?: string; source?: string }) => {
      await runDefectsList(opts);
    });

  // Command 10: `aqa reverify` — execute a defect's regression DSL live against target SUT
  program
    .command('reverify')
    .description('Re-run a defect regression test live to confirm reproduction or verify a fix')
    .requiredOption('-d, --defect <defectId>', 'Defect ID to re-verify')
    .action(async (opts: { defect: string }) => {
      await runReverify(opts.defect);
    });

  // Command 11: `aqa release-check` — compute & persist formal ALLOW/WARN/BLOCK release gate
  program
    .command('release-check')
    .description('Evaluate release readiness gate (ALLOW | WARN | BLOCK)')
    .option('--project <id>', 'Target project ID or slug')
    .action(async (opts: { project?: string }) => {
      await runReleaseCheck(opts.project);
    });

  // Command 12: `aqa report` — export 12-section Markdown or standalone HTML report
  program
    .command('report')
    .description('Generate a comprehensive QA & Release Gate report (Markdown or standalone HTML)')
    .option('--project <id>', 'Target project ID or slug')
    .option('--format <format>', 'Report format: markdown | html', 'markdown')
    .option('--out <path>', 'Write report to file path instead of stdout')
    .action(async (opts: { project?: string; format?: string; out?: string }) => {
      await runReport(opts);
    });

  // --------------------------------------------------------------------------
  // Natural Language Supervisor Orchestration & Platform Service Diagnostics
  // --------------------------------------------------------------------------
  // Command 13: `aqa run "<prompt>"` — QA Supervisor natural-language multi-stage pipeline
  program
    .command('run <prompt>')
    .description('Execute an autonomous QA workflow from a natural language instruction')
    .option('--project <id>', 'Target project ID or slug')
    .action(async (prompt: string, opts: { project?: string }) => {
      await runNaturalLanguage(prompt, opts.project);
    });

  // Command 14: `aqa status` — live port/HTTP health check across Postgres/Redis/API/Web
  program
    .command('status')
    .description('Check live health of Postgres (:5438), Redis (:6388), API (:4800), Console (:4801) & active projects')
    .action(async () => {
      await runStatus();
    });

  return program;
}

// Direct CLI entrypoint: parse argv, map errors to exit code 1, and always
// close the Prisma connection pool so Node exits cleanly without hanging handles.
if (require.main === module) {
  const program = createCliProgram();
  void program
    .parseAsync(process.argv)
    .catch((err) => {
      console.error(chalk.red(`[aqa error] ${err instanceof Error ? err.message : String(err)}`));
      process.exitCode = 1;
    })
    .finally(async () => {
      await disconnectDatabase().catch(() => undefined);
    });
}

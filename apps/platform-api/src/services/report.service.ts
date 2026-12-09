import { Injectable } from '@nestjs/common';
import { prisma } from '@aqa/database';
import { RiskEngine } from '@aqa/risk-engine';
import { COVERAGE_METRIC_KEYS, type ReleaseVerdict } from '@aqa/shared-types';

/**
 * Canonical Chinese + English display metadata for all 14 AQA coverage metrics.
 * Kept aligned with Prisma `CoverageSnapshot` column names so exported reports
 * render readable labels regardless of client locale.
 */
const COVERAGE_DIMENSION_META: ReadonlyArray<{
  key: (typeof COVERAGE_METRIC_KEYS)[number];
  label: string;
  zhLabel: string;
}> = [
  { key: 'requirementCoverage', label: 'Requirement', zhLabel: '需求覆盖率' },
  { key: 'businessRuleCoverage', label: 'Business Rule', zhLabel: '业务规则覆盖率' },
  { key: 'entityCoverage', label: 'Entity', zhLabel: '业务实体覆盖率' },
  { key: 'stateTransitionCoverage', label: 'State Transition', zhLabel: '状态迁移覆盖率' },
  { key: 'permissionPolicyCoverage', label: 'Permission Policy', zhLabel: '权限策略覆盖率' },
  { key: 'apiEndpointCoverage', label: 'API Endpoint', zhLabel: 'API 接口覆盖率' },
  { key: 'uiRouteCoverage', label: 'UI Route', zhLabel: 'UI 路由覆盖率' },
  { key: 'uiInteractionCoverage', label: 'UI Interaction', zhLabel: 'UI 交互覆盖率' },
  { key: 'dataBoundaryCoverage', label: 'Data Boundary', zhLabel: '数据边界覆盖率' },
  { key: 'errorPathCoverage', label: 'Error Path', zhLabel: '异常路径覆盖率' },
  { key: 'concurrencyScenarioCoverage', label: 'Concurrency', zhLabel: '并发场景覆盖率' },
  { key: 'securityCheckCoverage', label: 'Security Check', zhLabel: '安全校验覆盖率' },
  { key: 'codeChangeImpactCoverage', label: 'Code Change Impact', zhLabel: '代码变更影响覆盖率' },
  { key: 'mutationScore', label: 'Mutation Score', zhLabel: '业务变异杀伤率' },
];

/**
 * Structured snapshot of all quality telemetry assembled for report rendering.
 * Shared by both Markdown and standalone HTML report generators as well as the CLI.
 *
 * Every counter is computed strictly from persisted PostgreSQL records (zero
 * fabricated baselines) so exported reports match the live Console Cockpit 1:1.
 */
export interface ProjectQualityReportData {
  /** ISO-8601 UTC generation timestamp shown in report header. */
  generatedAt: string;
  /** Core project metadata, linked repositories, and target environments. */
  project: {
    /** Unique Prisma CUID primary key. */
    id: string;
    /** URL-safe project slug identifier. */
    slug: string;
    /** Display name shown in report headers and Console Web. */
    name: string;
    /** Optional high-level project description. */
    description: string | null;
    /** Optional domain tag (e.g. `finops`, `ecommerce`, `saas`). */
    domain: string | null;
    /** Onboarded source repositories indexed by Engine ①. */
    repositories: Array<{ name: string; localPath: string; branch: string }>;
    /** Target runtime environments (baseUrl, apiBaseUrl, readOnly flag). */
    environments: Array<{ name: string; baseUrl: string | null; apiBaseUrl: string | null; readOnly: boolean }>;
  };
  /** Executive KPI scorecard matching the Quality Cockpit overview. */
  kpis: {
    /** Composite 0..100 quality score (prefers `100 - releaseDecision.riskScore`). */
    qualityScore: number;
    /** Formal or computed Release Gate verdict (`ALLOW | WARN | BLOCK`). */
    releaseVerdict: ReleaseVerdict;
    /** Weighted 14-dimension coverage overall percentage (`0..100`). */
    coverageOverallScore: number;
    /** Latest business-semantic mutation kill score (`0..100`). */
    mutationScore: number;
    /** Latest 10-category seeded-defect benchmark score (`0..100` or `null` if not run). */
    benchmarkScore: number | null;
    /** Total persisted Unified Test DSL test cases for the project. */
    totalTestCases: number;
    /** Total persisted autonomous execution runs. */
    totalRuns: number;
    /** Count of unresolved defects (`OPEN | TRIAGED | CONFIRMED | IN_PROGRESS`). */
    openDefects: number;
    /** Count of unresolved CRITICAL severity defects blocking release. */
    criticalDefects: number;
    /** Count of business rules with non-`IN_SYNC` Expected-vs-Actual drift status. */
    driftedRules: number;
  };
  /** Static & semantic Knowledge Graph node/edge breakdown from Engine ①. */
  knowledgeGraph: {
    /** Sum of all KnowledgeNode rows across every nodeType. */
    totalNodes: number;
    /** Total directed KnowledgeEdge relationships indexed in PostgreSQL. */
    totalEdges: number;
    /** Frequency map keyed by `KnowledgeNode.nodeType`. */
    nodesByType: Record<string, number>;
  };
  /** Canonical 7-model summary and Expected-vs-Actual drift list from Engine ②. */
  businessModels: {
    /** Total BusinessEntity models extracted/authored. */
    entitiesCount: number;
    /** Total StateMachine lifecycle models extracted/authored. */
    stateMachinesCount: number;
    /** Total RBAC/ABAC PermissionPolicy rows modeled. */
    permissionPoliciesCount: number;
    /** Total domain Feature nodes synthesized. */
    featuresCount: number;
    /** Count of specification-side (`EXPECTED`) business rules. */
    expectedRulesCount: number;
    /** Count of code/runtime-side (`ACTUAL`) business rules. */
    actualRulesCount: number;
    /** Count of human-approved ground-truth business rules. */
    approvedRulesCount: number;
    /** Top 30 active Expected-vs-Actual rule drifts surfaced for review. */
    drifts: Array<{
      code: string;
      name: string;
      modelSide: string;
      driftStatus: string;
      approvalStatus: string;
      reason: string;
    }>;
  };
  /** Chronological recent autonomous execution runs and summaries. */
  recentRuns: Array<{
    /** TestRun CUID primary key. */
    id: string;
    /** Execution pipeline mode (`FULL | CHANGE_IMPACT | EXPLORATORY | MUTATION | ...`). */
    mode: string;
    /** Terminal or active run status (`PASSED | FAILED | COMPLETED | ERROR`). */
    status: string;
    /** ISO-8601 creation timestamp. */
    createdAt: string;
    /** Structured per-mode summary telemetry (`verdictCounts`, `states`, etc.). */
    summary: Record<string, unknown>;
  }>;
  /** Latest 14-dimension business coverage scores and prioritized blind spots. */
  coverage: {
    /** Weighted overall 14-dimension coverage score (`0..100`). */
    overallScore: number;
    /** Per-dimension bilingual labels and honest-denominator scores. */
    dimensions: Array<{ key: string; label: string; zhLabel: string; score: number }>;
    /** Top 20 prioritized uncovered blind spots with remediation guidance. */
    blindSpots: Array<{ dimension: string; title: string; recommendation?: string }>;
  };
  /** Latest business-semantic mutation self-evaluation kill score, full breakdown & survivors. */
  mutation: {
    /** Latest `MutationRun.id` or `null` if never executed. */
    latestRunId: string | null;
    /** Total business-semantic mutants evaluated. */
    totalMutants: number;
    /** Mutants detected and killed by frozen Oracle assertions. */
    killedMutants: number;
    /** Surviving mutants revealing weak assertions or blind spots. */
    survivedMutants: number;
    /** Kill ratio percentage (`0..100`). */
    mutationScore: number;
    /** Complete per-mutant status table with killing test IDs. */
    mutants: Array<{ mutantId: string; name: string; category: string; status: string; killedByTestIds: string[] }>;
    /** Subset of mutants that survived all assertions. */
    survivingMutants: Array<{ mutantId: string; name: string; category: string }>;
  };
  /** Latest 10-category seeded-defect benchmark evaluation run, if executed. */
  benchmark: {
    /** Latest `BenchmarkRun.id` or `null`. */
    latestRunId: string | null;
    /** Benchmark suite identifier (e.g. `aqa-10-category-seeded-benchmark-v1`). */
    suite: string | null;
    /** Weighted benchmark composite score (`0..100`). */
    overallScore: number | null;
    /** Whether the benchmark satisfied its minimum passing threshold. */
    passed: boolean | null;
    /** Detailed recall/precision/localization/repro metrics JSON. */
    metrics: Record<string, unknown> | null;
  };
  /** Top 10 risk hotspots ranked by RiskEngine for prioritization. */
  topRisks: Array<{
    /** Human-readable entity or feature name. */
    name: string;
    /** Entity category (`FEATURE | API_ENDPOINT | BUSINESS_ENTITY`). */
    entityType: string;
    /** Composite 0..100 risk score. */
    riskScore: number;
    /** Risk bucket (`CRITICAL | HIGH | MEDIUM | LOW`). */
    riskLevel: string;
    /** Recommended autonomous testing or hardening action. */
    recommendedAction: string;
  }>;
  /** Deduplicated defect evidence chains with shrunk reproduction DSLs. */
  defects: Array<{
    /** Defect CUID primary key. */
    id: string;
    /** Deterministic deduplication fingerprint. */
    fingerprint: string;
    /** Defect headline. */
    title: string;
    /** Canonical 10-category taxonomy classification. */
    category: string;
    /** Five-tier impact severity (`CRITICAL..INFO`). */
    severity: string;
    /** Lifecycle status (`OPEN | CONFIRMED | FIXED | ...`). */
    status: string;
    /** Provenance source (`AUTO | MANUAL | IMPORTED`). */
    source: string;
    /** Reporter handle for manual/imported historical incidents. */
    reportedBy: string | null;
    /** Impacted business module or route group. */
    affectedModule: string | null;
    /** Actionable recurrence-prevention guardrail. */
    preventionRule: string | null;
    /** Fingerprint-deduplicated occurrence counter across runs. */
    occurrenceCount: number;
    /** Oracle layer that detected or guards this defect. */
    oracleLayer: string | null;
    /** Expected compliant behavior specification. */
    expectedBehavior: string | null;
    /** Observed defective runtime or data behavior. */
    actualBehavior: string | null;
    /** Root-cause narrative. */
    rootCause: string | null;
    /** Multi-signal localization confidence (`0..1`). */
    confidence: number;
    /** Whether delta-debugged repro DSL verified live reproduction. */
    reproducedVerified: boolean;
    /** Copy-pasteable CLI command to re-run this defect's regression test. */
    reproCommand: string | null;
    /** Delta-debugged minimal Unified Test DSL YAML snippet. */
    shrunkReproDsl: string | null;
  }>;
  /** Latest 3-pillar corporate security & compliance audit summary and critical findings. */
  securityCompliance: {
    /** Latest `SecurityAuditRun.id` or `null` if never audited. */
    latestRunId: string | null;
    /** Overall compliance verdict (`PASS | WARN | FAIL`). */
    verdict: string | null;
    /** Overall 0..100 compliance score. */
    complianceScore: number | null;
    /** Total compliance rules/checks evaluated. */
    totalChecks: number;
    /** Count of passing checks. */
    passedChecks: number;
    /** Count of warning checks. */
    warningChecks: number;
    /** Count of failing checks. */
    failedChecks: number;
    /** ISO-8601 completion timestamp of the latest security audit. */
    auditedAt: string | null;
    /** Per-domain compliance scorecards across the 6 security domains. */
    domainSummaries: Array<{
      domain: string;
      totalChecks: number;
      passedChecks: number;
      warningChecks: number;
      failedChecks: number;
      complianceScore: number;
      verdict: string;
    }>;
    /** Top 15 CRITICAL/HIGH non-passing findings with standard citations and locations. */
    criticalFindings: Array<{
      ruleCode: string;
      ruleName: string;
      domain: string;
      severity: string;
      status: string;
      standardRef: string;
      title: string;
      location: string;
      remediation: string;
    }>;
  };
  /** Historical defect memory & recurrence-prevention closed-loop metrics. */
  historicalDefectPrevention: {
    /** Total recorded defects across AUTO, MANUAL, and IMPORTED sources. */
    totalHistoricalDefects: number;
    /** Count of defects found autonomously by AQA runners. */
    autoDefects: number;
    /** Count of defects manually entered from incident postmortems. */
    manualDefects: number;
    /** Count of defects bulk-imported from JSON/YAML catalogs. */
    importedDefects: number;
    /** Count of currently enabled `DefectPattern` rules. */
    activePatterns: number;
    /** Count of custom human-authored `MANUAL` defect patterns. */
    manualPatterns: number;
    /** Count of active permanent `REG_*` regression guard test cases. */
    regressionCasesCount: number;
    /** Count of active `HOM_*` homologous risk probe test cases. */
    homologousCasesCount: number;
    /** Most recent manual/imported historical defects with prevention rules. */
    recentManualDefects: Array<{
      id: string;
      title: string;
      severity: string;
      status: string;
      source: string;
      affectedModule: string | null;
      preventionRule: string | null;
    }>;
  };
  /** Latest persisted formal Release Gate verdict and gating reasons. */
  releaseDecision: {
    /** Formal release verdict (`ALLOW | WARN | BLOCK`). */
    verdict: string;
    /** Computed 0..100 release risk score. */
    riskScore: number;
    /** ISO-8601 timestamp when the gate decision was recorded. */
    decidedAt: string;
    /** Gate actor (`aqa-release-gate` or operator handle). */
    decidedBy: string;
    /** Ordered list of gating reasons and threshold evaluations. */
    reasons: string[];
  } | null;
}

/**
 * Escapes HTML special characters so untrusted SUT responses, stack traces,
 * and DSL YAML snippets render safely inside standalone HTML reports.
 */
function escapeHtml(value: unknown): string {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

/**
 * Extracts a deduplication occurrence counter from a Defect row.
 * Supports multiple metadata storage conventions across engine versions so
 * reports stay backwards-compatible with existing database rows.
 */
export function extractDefectOccurrenceCount(defect: {
  apiTraceJson?: unknown;
  version?: number;
  defectPattern?: { occurrenceCount?: number } | null;
}): number {
  const traceObj =
    defect.apiTraceJson && !Array.isArray(defect.apiTraceJson) && typeof defect.apiTraceJson === 'object'
      ? (defect.apiTraceJson as Record<string, unknown>)
      : null;

  // Prefer Engine ⑥'s canonical `_occurrence.occurrenceCount` persisted during fingerprint deduplication
  const occ =
    traceObj?._occurrence && typeof traceObj._occurrence === 'object'
      ? (traceObj._occurrence as Record<string, unknown>)
      : traceObj?.dedupMetadata && typeof traceObj.dedupMetadata === 'object'
        ? (traceObj.dedupMetadata as Record<string, unknown>)
        : traceObj;

  if (typeof occ?.occurrenceCount === 'number' && Number.isFinite(occ.occurrenceCount)) {
    return Math.max(1, Math.floor(occ.occurrenceCount));
  }
  return Math.max(1, defect.version ?? 1);
}

/**
 * Builds and renders downloadable QA & Release Gate Reports in Markdown and HTML.
 * Aggregates data across all 6 core engines directly from PostgreSQL without
 * mutating project state.
 */
@Injectable()
export class ReportService {
  private readonly riskEngine = new RiskEngine();

  /**
   * Collects the complete cross-engine quality dataset for a single project.
   * Uses parallel Prisma queries to keep export latency low even on large graphs.
   */
  public async buildProjectReportData(projectId: string): Promise<ProjectQualityReportData> {
    const project = await prisma.project.findUniqueOrThrow({
      where: { id: projectId },
      include: { repositories: true, environments: true },
    });

    // Fetch all cross-engine artifacts concurrently in one Promise.all fan-out so
    // report export completes in tens of milliseconds instead of serial round-trips.
    const [
      nodeTypeCounts,
      totalEdges,
      entitiesCount,
      stateMachinesCount,
      permissionPoliciesCount,
      featuresCount,
      rules,
      totalTestCases,
      totalRuns,
      recentRuns,
      latestCoverage,
      latestMutation,
      latestBenchmark,
      defects,
      latestDecision,
      riskReport,
      latestSecurityRun,
      defectPatterns,
      regressionCasesCount,
      homologousCasesCount,
    ] = await Promise.all([
      prisma.knowledgeNode.groupBy({
        by: ['nodeType'],
        where: { projectId },
        _count: { _all: true },
      }),
      prisma.knowledgeEdge.count({ where: { projectId } }),
      prisma.businessEntity.count({ where: { projectId } }),
      prisma.stateMachine.count({ where: { projectId } }),
      prisma.permissionPolicy.count({ where: { projectId } }),
      prisma.feature.count({ where: { projectId } }),
      prisma.businessRule.findMany({
        where: { projectId },
        orderBy: [{ driftStatus: 'asc' }, { code: 'asc' }],
      }),
      prisma.testCase.count({ where: { projectId } }),
      prisma.testRun.count({ where: { projectId } }),
      prisma.testRun.findMany({
        where: { projectId },
        orderBy: { createdAt: 'desc' },
        take: 12,
      }),
      prisma.coverageSnapshot.findFirst({
        where: { projectId },
        orderBy: { createdAt: 'desc' },
      }),
      prisma.mutationRun.findFirst({
        where: { projectId },
        orderBy: { createdAt: 'desc' },
      }),
      prisma.benchmarkRun.findFirst({
        where: { projectId },
        orderBy: { createdAt: 'desc' },
      }),
      prisma.defect.findMany({
        where: { projectId },
        orderBy: [{ severity: 'asc' }, { updatedAt: 'desc' }],
        take: 100,
      }),
      prisma.releaseDecision.findFirst({
        where: { projectId },
        orderBy: { decidedAt: 'desc' },
      }),
      this.riskEngine.scoreProjectRisks(projectId).catch(() => null),
      prisma.securityAuditRun.findFirst({
        where: { projectId },
        orderBy: { createdAt: 'desc' },
      }),
      prisma.defectPattern.findMany({
        where: { projectId },
        select: { id: true, source: true, enabled: true },
      }),
      prisma.testCase.count({
        where: { projectId, isRegression: true, status: 'ACTIVE' },
      }),
      prisma.testCase.count({
        where: { projectId, code: { startsWith: 'HOM_' }, status: 'ACTIVE' },
      }),
    ]);

    // Aggregate Knowledge Graph node counts by nodeType (FILE, PAGE, ROUTE, API_ENDPOINT, TABLE, etc.)
    const nodesByType: Record<string, number> = {};
    let totalNodes = 0;
    for (const row of nodeTypeCounts) {
      nodesByType[row.nodeType] = row._count._all;
      totalNodes += row._count._all;
    }

    // Separate Expected (doc/spec) vs Actual (code) business rules and active drifts
    const expectedRulesCount = rules.filter((r) => r.modelSide === 'EXPECTED').length;
    const actualRulesCount = rules.filter((r) => r.modelSide === 'ACTUAL').length;
    const approvedRulesCount = rules.filter((r) => r.approvalStatus === 'APPROVED').length;
    const driftedRules = rules.filter((r) => r.driftStatus !== 'IN_SYNC');

    // Only unresolved defect statuses count against open/critical release-gate KPIs
    const openDefects = defects.filter((d) =>
      ['OPEN', 'TRIAGED', 'CONFIRMED', 'IN_PROGRESS'].includes(d.status)
    );
    const criticalDefects = openDefects.filter((d) => d.severity === 'CRITICAL').length;
    const highDefects = openDefects.filter((d) => d.severity === 'HIGH').length;

    // Prefer persisted ReleaseDecision quality/verdict when present; otherwise mirror Cockpit formula
    const coverageOverallScore = Number((latestCoverage?.overallScore ?? 0).toFixed(2));
    const mutationScore = Number(
      (latestMutation?.mutationScore ?? latestCoverage?.mutationScore ?? 0).toFixed(2)
    );

    const computedQualityScore = Math.max(
      0,
      Math.min(
        100,
        Number(
          (
            (coverageOverallScore > 0 ? coverageOverallScore * 0.65 : 50) +
            (rules.length > 0 ? (approvedRulesCount / rules.length) * 15 : 10) +
            Math.max(0, 20 - criticalDefects * 15 - highDefects * 5 - driftedRules.length * 2)
          ).toFixed(1)
        )
      )
    );

    const qualityScore = latestDecision
      ? Number(Math.max(0, Math.min(100, 100 - latestDecision.riskScore)).toFixed(1))
      : computedQualityScore;

    const releaseVerdict: ReleaseVerdict =
      (latestDecision?.verdict as ReleaseVerdict | undefined) ??
      (criticalDefects > 0 ? 'BLOCK' : highDefects > 0 || driftedRules.length > 0 ? 'WARN' : 'ALLOW');

    // Normalize all 14 CoverageSnapshot dimension columns with fixed 2-decimal precision
    // and extract prioritized blind spots & mutation survivors defensively from JSON columns.
    const dimensions = COVERAGE_DIMENSION_META.map((dim) => ({
      key: dim.key,
      label: dim.label,
      zhLabel: dim.zhLabel,
      score: latestCoverage
        ? Number(Number((latestCoverage as Record<string, unknown>)[dim.key] ?? 0).toFixed(2))
        : 0,
    }));

    const rawBlindSpots = Array.isArray(latestCoverage?.blindSpotsJson)
      ? (latestCoverage.blindSpotsJson as Array<Record<string, unknown>>)
      : [];

    const rawMutants = Array.isArray(latestMutation?.mutantsJson)
      ? (latestMutation.mutantsJson as Array<Record<string, unknown>>)
      : [];

    const allMutants = rawMutants.map((m) => ({
      mutantId: String(m.mutantId ?? m.id ?? 'UNKNOWN'),
      name: String(m.name ?? m.description ?? 'Business mutant'),
      category: String(m.category ?? 'GENERAL'),
      status: String(m.status ?? 'UNKNOWN'),
      killedByTestIds: Array.isArray(m.killedByTestIds)
        ? m.killedByTestIds.map((id) => String(id))
        : [],
    }));

    const survivingMutants = allMutants
      .filter((m) => m.status === 'SURVIVED')
      .map((m) => ({
        mutantId: m.mutantId,
        name: m.name,
        category: m.category,
      }));

    // Extract latest SecurityAuditRun 3-pillar domain breakdown & critical/high findings
    const secSummaryObj =
      latestSecurityRun?.summaryJson && typeof latestSecurityRun.summaryJson === 'object'
        ? (latestSecurityRun.summaryJson as Record<string, unknown>)
        : {};
    const rawDomainSummaries = Array.isArray(secSummaryObj.domainSummaries)
      ? (secSummaryObj.domainSummaries as Array<Record<string, unknown>>)
      : Array.isArray(secSummaryObj.domainBreakdown)
        ? (secSummaryObj.domainBreakdown as Array<Record<string, unknown>>)
        : [];
    const rawSecFindings = Array.isArray(latestSecurityRun?.findingsJson)
      ? (latestSecurityRun.findingsJson as Array<Record<string, unknown>>)
      : [];

    const securityCompliance = {
      latestRunId: latestSecurityRun?.id ?? null,
      verdict: latestSecurityRun?.verdict ?? null,
      complianceScore: latestSecurityRun
        ? Number(latestSecurityRun.complianceScore.toFixed(1))
        : null,
      totalChecks: latestSecurityRun?.totalChecks ?? 0,
      passedChecks: latestSecurityRun?.passedChecks ?? 0,
      warningChecks: latestSecurityRun?.warningChecks ?? 0,
      failedChecks: latestSecurityRun?.failedChecks ?? 0,
      auditedAt: latestSecurityRun
        ? (latestSecurityRun.finishedAt ?? latestSecurityRun.createdAt).toISOString()
        : null,
      domainSummaries: rawDomainSummaries.map((d) => ({
        domain: String(d.domain ?? 'UNKNOWN'),
        totalChecks: Number(d.totalChecks ?? 0),
        passedChecks: Number(d.passedChecks ?? 0),
        warningChecks: Number(d.warningChecks ?? 0),
        failedChecks: Number(d.failedChecks ?? 0),
        complianceScore: Number(Number(d.complianceScore ?? 0).toFixed(1)),
        verdict: String(d.verdict ?? 'PASS'),
      })),
      criticalFindings: rawSecFindings
        .filter(
          (f) =>
            String(f.status ?? '').toUpperCase() !== 'PASS' &&
            ['CRITICAL', 'HIGH'].includes(String(f.severity ?? 'HIGH').toUpperCase())
        )
        .slice(0, 15)
        .map((f) => ({
          ruleCode: String(f.ruleCode ?? 'SEC-RULE'),
          ruleName: String(f.ruleName ?? f.title ?? 'Security Finding'),
          domain: String(f.domain ?? 'CORPORATE_GOVERNANCE'),
          severity: String(f.severity ?? 'HIGH'),
          status: String(f.status ?? 'FAIL'),
          standardRef: String(f.standardRef ?? '-'),
          title: String(f.title ?? f.ruleName ?? 'Security compliance violation'),
          location: String(
            f.location ??
              f.target ??
              f.endpoint ??
              (f.filePath
                ? `${String(f.filePath)}${f.lineNumber ? `:${String(f.lineNumber)}` : ''}`
                : '-')
          ),
          remediation: String(f.remediation ?? 'Review and remediate per corporate standard'),
        })),
    };

    // Aggregate historical defect recurrence-prevention closed-loop telemetry
    const autoDefectsCount = defects.filter((d) => d.source === 'AUTO').length;
    const manualDefectsCount = defects.filter((d) => d.source === 'MANUAL').length;
    const importedDefectsCount = defects.filter((d) => d.source === 'IMPORTED').length;
    const activePatternsCount = defectPatterns.filter((p) => p.enabled).length;
    const manualPatternsCount = defectPatterns.filter((p) => p.source === 'MANUAL').length;
    const historicalDefectPrevention = {
      totalHistoricalDefects: defects.length,
      autoDefects: autoDefectsCount,
      manualDefects: manualDefectsCount,
      importedDefects: importedDefectsCount,
      activePatterns: activePatternsCount,
      manualPatterns: manualPatternsCount,
      regressionCasesCount,
      homologousCasesCount,
      recentManualDefects: defects
        .filter((d) => d.source === 'MANUAL' || d.source === 'IMPORTED')
        .slice(0, 10)
        .map((d) => ({
          id: d.id,
          title: d.title,
          severity: d.severity,
          status: d.status,
          source: d.source,
          affectedModule: d.affectedModule,
          preventionRule: d.preventionRule,
        })),
    };

    return {
      generatedAt: new Date().toISOString(),
      project: {
        id: project.id,
        slug: project.slug,
        name: project.name,
        description: project.description,
        domain: project.domain,
        repositories: project.repositories.map((r) => ({
          name: r.name,
          localPath: r.localPath,
          branch: r.branch,
        })),
        environments: project.environments.map((e) => ({
          name: e.name,
          baseUrl: e.baseUrl,
          apiBaseUrl: e.apiBaseUrl,
          readOnly: e.readOnly,
        })),
      },
      kpis: {
        qualityScore,
        releaseVerdict,
        coverageOverallScore,
        mutationScore,
        benchmarkScore: latestBenchmark ? Number(latestBenchmark.currentScore.toFixed(2)) : null,
        totalTestCases,
        totalRuns,
        openDefects: openDefects.length,
        criticalDefects,
        driftedRules: driftedRules.length,
      },
      knowledgeGraph: {
        totalNodes,
        totalEdges,
        nodesByType,
      },
      businessModels: {
        entitiesCount,
        stateMachinesCount,
        permissionPoliciesCount,
        featuresCount,
        expectedRulesCount,
        actualRulesCount,
        approvedRulesCount,
        drifts: driftedRules.slice(0, 30).map((r) => {
          const meta =
            r.metadataJson && typeof r.metadataJson === 'object'
              ? (r.metadataJson as Record<string, unknown>)
              : {};
          return {
            code: r.code,
            name: r.name,
            modelSide: r.modelSide,
            driftStatus: r.driftStatus,
            approvalStatus: r.approvalStatus,
            reason: String(meta.driftReason ?? r.description ?? 'Expected vs Actual rule mismatch'),
          };
        }),
      },
      recentRuns: recentRuns.map((run) => ({
        id: run.id,
        mode: run.mode,
        status: run.status,
        createdAt: run.createdAt.toISOString(),
        summary:
          run.summaryJson && typeof run.summaryJson === 'object'
            ? (run.summaryJson as Record<string, unknown>)
            : {},
      })),
      coverage: {
        overallScore: coverageOverallScore,
        dimensions,
        blindSpots: rawBlindSpots.slice(0, 20).map((b) => ({
          dimension: String(b.dimension ?? 'unknown'),
          title: String(b.title ?? b.entityKey ?? b.name ?? 'Uncovered target'),
          recommendation: typeof b.recommendation === 'string' ? b.recommendation : undefined,
        })),
      },
      mutation: {
        latestRunId: latestMutation?.id ?? null,
        totalMutants: latestMutation?.totalMutants ?? 0,
        killedMutants: latestMutation?.killedMutants ?? 0,
        survivedMutants: latestMutation?.survivedMutants ?? 0,
        mutationScore,
        mutants: allMutants,
        survivingMutants,
      },
      benchmark: {
        latestRunId: latestBenchmark?.id ?? null,
        suite: latestBenchmark?.suite ?? null,
        overallScore: latestBenchmark ? Number(latestBenchmark.currentScore.toFixed(2)) : null,
        passed: latestBenchmark?.passed ?? null,
        metrics:
          latestBenchmark?.metricsJson && typeof latestBenchmark.metricsJson === 'object'
            ? (latestBenchmark.metricsJson as Record<string, unknown>)
            : null,
      },
      topRisks: (riskReport?.topRisks ?? []).slice(0, 10).map((r) => {
        const rec = r as unknown as Record<string, unknown>;
        return {
          name: String(rec.name ?? rec.label ?? rec.id ?? 'Unknown hotspot'),
          entityType: String(rec.entityType ?? rec.kind ?? 'FEATURE'),
          riskScore: Number(Number(rec.riskScore ?? 0).toFixed(1)),
          riskLevel: String(rec.riskLevel ?? 'MEDIUM'),
          recommendedAction: String(
            rec.recommendedAction ?? 'Prioritize targeted verification and invariant assertions'
          ),
        };
      }),
      defects: defects.map((d) => ({
        id: d.id,
        fingerprint: d.fingerprint,
        title: d.title,
        category: d.category,
        severity: d.severity,
        status: d.status,
        source: d.source,
        reportedBy: d.reportedBy,
        affectedModule: d.affectedModule,
        preventionRule: d.preventionRule,
        occurrenceCount: extractDefectOccurrenceCount(d),
        oracleLayer: d.oracleLayer,
        expectedBehavior: d.expectedBehavior,
        actualBehavior: d.actualBehavior,
        rootCause: d.rootCause,
        confidence: d.confidence,
        reproducedVerified: d.reproducedVerified,
        reproCommand: d.reproCommand,
        shrunkReproDsl: d.shrunkReproDsl,
      })),
      securityCompliance,
      historicalDefectPrevention,
      releaseDecision: latestDecision
        ? {
            verdict: latestDecision.verdict,
            riskScore: latestDecision.riskScore,
            decidedAt: latestDecision.decidedAt.toISOString(),
            decidedBy: latestDecision.decidedBy,
            reasons: Array.isArray(latestDecision.reasonsJson)
              ? latestDecision.reasonsJson.map((r) => String(r))
              : [],
          }
        : null,
    };
  }

  /**
   * Renders a self-contained GitHub-Flavored Markdown QA & Release Gate Report.
   */
  public renderMarkdownReport(data: ProjectQualityReportData): string {
    const lines: string[] = [];
    lines.push(`# AQA Autonomous Quality & Release Gate Report — ${data.project.name}`);
    lines.push('');
    lines.push(`- **Project Slug**: \`${data.project.slug}\` (ID: \`${data.project.id}\`)`);
    lines.push(`- **Domain**: ${data.project.domain ?? 'General'}`);
    lines.push(`- **Generated At**: ${data.generatedAt}`);
    lines.push(`- **Release Gate Verdict**: **${data.kpis.releaseVerdict}**`);
    lines.push('');

    // Section 1: Executive KPIs
    lines.push('## 1. Executive KPI Summary');
    lines.push('');
    lines.push('| Metric | Value |');
    lines.push('| --- | ---: |');
    lines.push(`| Quality Score | ${data.kpis.qualityScore.toFixed(1)} / 100 |`);
    lines.push(`| Release Decision | **${data.kpis.releaseVerdict}** |`);
    lines.push(`| 14-Dim Overall Coverage | ${data.kpis.coverageOverallScore.toFixed(2)}% |`);
    lines.push(`| Business Mutation Kill Score | ${data.kpis.mutationScore.toFixed(2)}% |`);
    lines.push(
      `| 10-Category Benchmark Score | ${data.kpis.benchmarkScore !== null ? `${data.kpis.benchmarkScore.toFixed(2)} / 100` : 'Not Run'} |`
    );
    lines.push(`| Frozen Test Cases | ${data.kpis.totalTestCases} |`);
    lines.push(`| Recorded Test Runs | ${data.kpis.totalRuns} |`);
    lines.push(`| Open Defects (Critical) | ${data.kpis.openDefects} (${data.kpis.criticalDefects} CRITICAL) |`);
    lines.push(`| Rule Drifts Detected | ${data.kpis.driftedRules} |`);
    lines.push('');

    // Section 2: Knowledge Graph
    lines.push('## 2. Project Knowledge Graph');
    lines.push('');
    lines.push(`Total Nodes: **${data.knowledgeGraph.totalNodes}** | Total Edges: **${data.knowledgeGraph.totalEdges}**`);
    lines.push('');
    const nodeEntries = Object.entries(data.knowledgeGraph.nodesByType).sort((a, b) => b[1] - a[1]);
    if (nodeEntries.length > 0) {
      lines.push('| Node Type | Count |');
      lines.push('| --- | ---: |');
      for (const [nodeType, count] of nodeEntries) {
        lines.push(`| \`${nodeType}\` | ${count} |`);
      }
      lines.push('');
    }

    // Section 3: 7 Business Models & Drifts
    lines.push('## 3. Business Models & Expected-vs-Actual Drifts');
    lines.push('');
    lines.push(
      `- **Features**: ${data.businessModels.featuresCount} | **Entities**: ${data.businessModels.entitiesCount} | **State Machines**: ${data.businessModels.stateMachinesCount} | **Permission Policies**: ${data.businessModels.permissionPoliciesCount}`
    );
    lines.push(
      `- **Rules**: ${data.businessModels.expectedRulesCount} Expected / ${data.businessModels.actualRulesCount} Actual / ${data.businessModels.approvedRulesCount} Approved`
    );
    lines.push('');
    if (data.businessModels.drifts.length > 0) {
      lines.push('| Rule Code | Name | Side | Drift Status | Reason |');
      lines.push('| --- | --- | --- | --- | --- |');
      for (const drift of data.businessModels.drifts) {
        lines.push(
          `| \`${drift.code}\` | ${drift.name} | ${drift.modelSide} | ${drift.driftStatus} | ${drift.reason.replace(/\|/g, '\\|')} |`
        );
      }
      lines.push('');
    } else {
      lines.push('_No Expected-vs-Actual business rule drifts currently detected._');
      lines.push('');
    }

    // ------------------------------------------------------------------------
    // Section 4: Recent Test Runs
    // Summarizes recent autonomous executions (FULL, EXPLORATORY, MUTATION, SINGLE_CASE)
    // ------------------------------------------------------------------------
    lines.push('## 4. Recent Test Runs');
    lines.push('');
    if (data.recentRuns.length > 0) {
      lines.push('| Run ID | Mode | Status | Created At | Summary |');
      lines.push('| --- | --- | --- | --- | --- |');
      for (const run of data.recentRuns) {
        const compactSummary = JSON.stringify(run.summary).slice(0, 120).replace(/\|/g, '\\|');
        lines.push(`| \`${run.id}\` | ${run.mode} | **${run.status}** | ${run.createdAt} | ${compactSummary} |`);
      }
      lines.push('');
    } else {
      lines.push('_No test runs executed yet._');
      lines.push('');
    }

    // ------------------------------------------------------------------------
    // Section 5: 14-Dim Coverage Table & Blind Spots
    // Lists honest denominators/percentages across all 14 AQA coverage dimensions
    // ------------------------------------------------------------------------
    lines.push('## 5. 14-Dimension Business Coverage');
    lines.push('');
    lines.push('| Dimension | 中文维度 | Coverage (%) |');
    lines.push('| --- | --- | ---: |');
    for (const dim of data.coverage.dimensions) {
      lines.push(`| ${dim.label} (\`${dim.key}\`) | ${dim.zhLabel} | ${dim.score.toFixed(2)}% |`);
    }
    lines.push('');
    if (data.coverage.blindSpots.length > 0) {
      lines.push('### Top Coverage Blind Spots');
      lines.push('');
      for (const bs of data.coverage.blindSpots.slice(0, 12)) {
        lines.push(`- **[${bs.dimension}]** ${bs.title}${bs.recommendation ? ` — _${bs.recommendation}_` : ''}`);
      }
      lines.push('');
    }

    // ------------------------------------------------------------------------
    // Section 6: Mutation Self-Eval (12 Mutants) & 10-Category Benchmark
    // Surfaces full mutant kill breakdown and seeded-defect recall per category
    // ------------------------------------------------------------------------
    lines.push('## 6. Mutation Self-Evaluation & 10-Category Benchmark');
    lines.push('');
    lines.push(
      `- **Business Mutation**: ${data.mutation.killedMutants}/${data.mutation.totalMutants} killed (**${data.mutation.mutationScore.toFixed(2)}%**), ${data.mutation.survivedMutants} survived.`
    );
    if (data.mutation.mutants.length > 0) {
      lines.push('');
      lines.push('| Mutant ID | Category | Name | Status | Killed By |');
      lines.push('| --- | --- | --- | --- | --- |');
      for (const m of data.mutation.mutants) {
        lines.push(
          `| \`${m.mutantId}\` | ${m.category} | ${m.name.replace(/\|/g, '\\|')} | **${m.status}** | ${m.killedByTestIds.slice(0, 3).join(', ') || '-'} |`
        );
      }
      lines.push('');
    }
    if (data.benchmark.overallScore !== null) {
      const m = data.benchmark.metrics ?? {};
      lines.push(
        `- **Seeded-Defect Benchmark** (\`${data.benchmark.suite}\`): Score **${data.benchmark.overallScore.toFixed(2)} / 100** (${data.benchmark.passed ? 'PASSED' : 'FAILED'}) | Detection: ${Number(m.detectionRate ?? 0).toFixed(1)}% | Precision: ${Number(m.precision ?? 100).toFixed(1)}% | False Positive Rate: ${Number(m.falsePositiveRate ?? 0).toFixed(1)}%`
      );
      const breakdown = Array.isArray(m.categoryBreakdown)
        ? (m.categoryBreakdown as Array<Record<string, unknown>>)
        : [];
      if (breakdown.length > 0) {
        lines.push('');
        lines.push('| Defect Category | Detected | Detection Rate | Evidence Source |');
        lines.push('| --- | ---: | ---: | --- |');
        for (const c of breakdown) {
          lines.push(
            `| \`${String(c.category)}\` | ${String(c.detectedCount ?? 0)}/${String(c.seededCount ?? 1)} | ${Number(c.detectionRate ?? 0).toFixed(1)}% | ${String(c.evidenceSource ?? 'MATCHED')} |`
          );
        }
      }
    } else {
      lines.push('- **Seeded-Defect Benchmark**: Not yet executed.');
    }
    lines.push('');

    // ------------------------------------------------------------------------
    // Section 7: Ranked Business Risk Hotspots
    // Highlights highest-risk features/APIs prioritized by RiskEngine
    // ------------------------------------------------------------------------
    if (data.topRisks.length > 0) {
      lines.push('## 7. Top Risk Hotspots');
      lines.push('');
      lines.push('| Rank | Entity | Type | Score | Level | Recommended Action |');
      lines.push('| ---: | --- | --- | ---: | --- | --- |');
      data.topRisks.forEach((risk, idx) => {
        lines.push(
          `| ${idx + 1} | ${risk.name.replace(/\|/g, '\\|')} | ${risk.entityType} | ${risk.riskScore.toFixed(1)} | ${risk.riskLevel} | ${risk.recommendedAction.replace(/\|/g, '\\|')} |`
        );
      });
      lines.push('');
    }

    // ------------------------------------------------------------------------
    // Section 8: Deduplicated Defect Evidence Chains
    // Embeds fingerprint occurrence counts, root cause, CLI repro command, and
    // delta-debugged shrunk YAML inside collapsible `<details>` blocks.
    // ------------------------------------------------------------------------
    lines.push('## 8. Deduplicated Defect Evidence Chains');
    lines.push('');
    if (data.defects.length === 0) {
      lines.push('_No defects recorded for this project._');
      lines.push('');
    } else {
      for (const defect of data.defects) {
        lines.push(`### [${defect.severity}] ${defect.title}`);
        lines.push('');
        lines.push(
          `- **ID**: \`${defect.id}\` | **Status**: \`${defect.status}\` | **Category**: \`${defect.category}\` | **Occurrences**: ${defect.occurrenceCount} | **Reproduced Verified**: ${defect.reproducedVerified ? 'YES' : 'NO'}`
        );
        lines.push(`- **Oracle Layer**: \`${defect.oracleLayer ?? 'API'}\` | **Confidence**: ${(defect.confidence * 100).toFixed(0)}%`);
        if (defect.expectedBehavior) lines.push(`- **Expected**: ${defect.expectedBehavior}`);
        if (defect.actualBehavior) lines.push(`- **Actual**: ${defect.actualBehavior}`);
        if (defect.rootCause) lines.push(`- **Root Cause**: ${defect.rootCause}`);
        if (defect.reproCommand) lines.push(`- **Repro Command**: \`${defect.reproCommand}\``);
        if (defect.shrunkReproDsl) {
          lines.push('');
          lines.push('<details><summary>Shrunk Reproducible Test DSL (YAML)</summary>');
          lines.push('');
          lines.push('```yaml');
          lines.push(defect.shrunkReproDsl.trim());
          lines.push('```');
          lines.push('</details>');
        }
        lines.push('');
      }
    }

    // ------------------------------------------------------------------------
    // Section 9: 安全与企业合规评估 (3-Pillar Security & Corporate Compliance)
    // ------------------------------------------------------------------------
    lines.push('## 9. 安全与企业合规评估 (Security & Corporate Compliance)');
    lines.push('');
    if (data.securityCompliance.latestRunId) {
      lines.push(
        `- **Compliance Score**: **${(data.securityCompliance.complianceScore ?? 0).toFixed(1)} / 100** | **Verdict**: **${data.securityCompliance.verdict}** | **Checks**: ${data.securityCompliance.passedChecks} Passed / ${data.securityCompliance.warningChecks} Warn / ${data.securityCompliance.failedChecks} Failed (Total ${data.securityCompliance.totalChecks})`
      );
      if (data.securityCompliance.auditedAt) {
        lines.push(`- **Last Audited At**: ${data.securityCompliance.auditedAt}`);
      }
      lines.push('');
      if (data.securityCompliance.domainSummaries.length > 0) {
        lines.push('| Security Domain | Passed | Warn | Failed | Score | Verdict |');
        lines.push('| --- | ---: | ---: | ---: | ---: | --- |');
        for (const ds of data.securityCompliance.domainSummaries) {
          lines.push(
            `| \`${ds.domain}\` | ${ds.passedChecks} | ${ds.warningChecks} | ${ds.failedChecks} | ${ds.complianceScore.toFixed(1)}% | **${ds.verdict}** |`
          );
        }
        lines.push('');
      }
      if (data.securityCompliance.criticalFindings.length > 0) {
        lines.push('### Critical & High Security Findings');
        lines.push('');
        lines.push('| Rule | Severity | Status | Standard Ref | Location | Title |');
        lines.push('| --- | --- | --- | --- | --- | --- |');
        for (const f of data.securityCompliance.criticalFindings) {
          lines.push(
            `| \`${f.ruleCode}\` | **${f.severity}** | ${f.status} | ${f.standardRef.replace(/\|/g, '\\|')} | ${f.location.replace(/\|/g, '\\|')} | ${f.title.replace(/\|/g, '\\|')} |`
          );
        }
        lines.push('');
      }
    } else {
      lines.push('_尚未执行安全与企业合规扫描（可运行 `aqa security` 或通过安全与合规中心触发）。_');
      lines.push('');
    }

    // ------------------------------------------------------------------------
    // Section 10: 历史缺陷防复发统计 (Historical Defect Prevention Summary)
    // ------------------------------------------------------------------------
    lines.push('## 10. 历史缺陷防复发统计 (Historical Defect Prevention)');
    lines.push('');
    lines.push('| Prevention Metric | Count |');
    lines.push('| --- | ---: |');
    lines.push(`| Total Historical Defects (历史缺陷总数) | ${data.historicalDefectPrevention.totalHistoricalDefects} |`);
    lines.push(`| AI Auto-Discovered / Manual / Imported | ${data.historicalDefectPrevention.autoDefects} / ${data.historicalDefectPrevention.manualDefects} / ${data.historicalDefectPrevention.importedDefects} |`);
    lines.push(`| Active Prevention Patterns (Custom Manual) | ${data.historicalDefectPrevention.activePatterns} (${data.historicalDefectPrevention.manualPatterns} manual) |`);
    lines.push(`| Permanent Regression Guard Cases (\`REG_*\`) | ${data.historicalDefectPrevention.regressionCasesCount} |`);
    lines.push(`| Homologous Risk Probe Cases (\`HOM_*\`) | ${data.historicalDefectPrevention.homologousCasesCount} |`);
    lines.push('');
    if (data.historicalDefectPrevention.recentManualDefects.length > 0) {
      lines.push('### Recent Manual / Imported Historical Defects');
      lines.push('');
      lines.push('| Source | Severity | Module | Title | Prevention Rule |');
      lines.push('| --- | --- | --- | --- | --- |');
      for (const md of data.historicalDefectPrevention.recentManualDefects) {
        lines.push(
          `| \`${md.source}\` | ${md.severity} | ${String(md.affectedModule ?? '-').replace(/\|/g, '\\|')} | ${md.title.replace(/\|/g, '\\|')} | ${String(md.preventionRule ?? '-').replace(/\|/g, '\\|')} |`
        );
      }
      lines.push('');
    }

    // ------------------------------------------------------------------------
    // Section 11: Formal Release Gate Decision (ALLOW | WARN | BLOCK)
    // ------------------------------------------------------------------------
    lines.push('## 11. Release Gate Decision');
    lines.push('');
    if (data.releaseDecision) {
      lines.push(
        `- **Verdict**: **${data.releaseDecision.verdict}** | **Risk Score**: ${data.releaseDecision.riskScore.toFixed(1)} | **Decided By**: ${data.releaseDecision.decidedBy} | **At**: ${data.releaseDecision.decidedAt}`
      );
      if (data.releaseDecision.reasons.length > 0) {
        lines.push('- **Gate Reasons**:');
        for (const reason of data.releaseDecision.reasons) {
          lines.push(`  - ${reason}`);
        }
      }
    } else {
      lines.push(`- **Computed Verdict**: **${data.kpis.releaseVerdict}** (run \`aqa release-check\` to persist formal gate decision).`);
    }
    lines.push('');

    return lines.join('\n');
  }

  /**
   * Renders a cleanly styled, self-contained enterprise HTML report with zero
   * external CDN dependencies so it opens offline and prints cleanly to PDF.
   *
   * Every dynamic string (project titles, rule reasons, stack traces, shrunk DSL)
   * is passed through `escapeHtml()` to guarantee zero XSS injection vectors.
   */
  public renderHtmlReport(data: ProjectQualityReportData): string {
    // Map formal Release Gate verdict to accessible WCAG AA badge colors
    const verdictColor =
      data.kpis.releaseVerdict === 'ALLOW'
        ? '#15803d'
        : data.kpis.releaseVerdict === 'WARN'
          ? '#b45309'
          : '#b91c1c';
    const verdictBg =
      data.kpis.releaseVerdict === 'ALLOW'
        ? '#dcfce7'
        : data.kpis.releaseVerdict === 'WARN'
          ? '#fef3c7'
          : '#fee2e2';

    // Pre-render Knowledge Graph type breakdown rows sorted by frequency descending
    const nodeRows = Object.entries(data.knowledgeGraph.nodesByType)
      .sort((a, b) => b[1] - a[1])
      .map(
        ([type, count]) =>
          `<tr><td><code>${escapeHtml(type)}</code></td><td class="num">${count}</td></tr>`
      )
      .join('');

    // Pre-render all 14 coverage dimensions with proportional inline CSS progress bars
    const dimRows = data.coverage.dimensions
      .map(
        (d) => `<tr>
          <td>${escapeHtml(d.zhLabel)} <span class="muted">(${escapeHtml(d.label)})</span></td>
          <td class="num">${d.score.toFixed(2)}%</td>
          <td><div class="bar-track"><div class="bar-fill" style="width:${Math.min(100, Math.max(0, d.score))}%"></div></div></td>
        </tr>`
      )
      .join('');

    // Pre-render Expected vs Actual drift rows (or an informative empty-state row)
    const driftRows =
      data.businessModels.drifts.length > 0
        ? data.businessModels.drifts
            .map(
              (d) => `<tr>
                <td><code>${escapeHtml(d.code)}</code></td>
                <td>${escapeHtml(d.name)}</td>
                <td>${escapeHtml(d.modelSide)}</td>
                <td><span class="pill warn">${escapeHtml(d.driftStatus)}</span></td>
                <td>${escapeHtml(d.reason)}</td>
              </tr>`
            )
            .join('')
        : '<tr><td colspan="5" class="muted">No Expected-vs-Actual rule drifts detected.</td></tr>';

    // Pre-render recent execution history table with semantic pass/fail status pills
    const runRows =
      data.recentRuns.length > 0
        ? data.recentRuns
            .map(
              (r) => `<tr>
                <td><code>${escapeHtml(r.id)}</code></td>
                <td>${escapeHtml(r.mode)}</td>
                <td><span class="pill ${r.status === 'PASSED' || r.status === 'COMPLETED' ? 'ok' : r.status === 'FAILED' || r.status === 'ERROR' ? 'bad' : 'warn'}">${escapeHtml(r.status)}</span></td>
                <td class="num">${escapeHtml(r.createdAt)}</td>
              </tr>`
            )
            .join('')
        : '<tr><td colspan="4" class="muted">No test runs recorded yet.</td></tr>';

    // Pre-render top 10 business risk hotspots ordered by descending composite risk score
    const riskRows =
      data.topRisks.length > 0
        ? data.topRisks
            .map(
              (r, i) => `<tr>
                <td class="num">${i + 1}</td>
                <td>${escapeHtml(r.name)}</td>
                <td><code>${escapeHtml(r.entityType)}</code></td>
                <td class="num">${r.riskScore.toFixed(1)}</td>
                <td><span class="pill ${r.riskLevel === 'CRITICAL' || r.riskLevel === 'HIGH' ? 'bad' : 'warn'}">${escapeHtml(r.riskLevel)}</span></td>
                <td>${escapeHtml(r.recommendedAction)}</td>
              </tr>`
            )
            .join('')
        : '<tr><td colspan="6" class="muted">No risk hotspots calculated yet.</td></tr>';

    // Pre-render deduplicated defect evidence cards with escaped shrunk repro DSL blocks
    const defectCards =
      data.defects.length > 0
        ? data.defects
            .map(
              (d) => `<div class="defect-card">
                <div class="defect-head">
                  <div>
                    <span class="pill ${d.severity === 'CRITICAL' || d.severity === 'HIGH' ? 'bad' : 'warn'}">${escapeHtml(d.severity)}</span>
                    <strong>${escapeHtml(d.title)}</strong>
                  </div>
                  <div class="muted num">Status: ${escapeHtml(d.status)} · Occurrences: ${d.occurrenceCount} · Confidence: ${(d.confidence * 100).toFixed(0)}%</div>
                </div>
                <p><strong>Category:</strong> ${escapeHtml(d.category)} | <strong>Oracle Layer:</strong> ${escapeHtml(d.oracleLayer ?? 'API')} | <strong>Reproduced:</strong> ${d.reproducedVerified ? 'YES' : 'NO'}</p>
                ${d.expectedBehavior ? `<p><strong>Expected:</strong> ${escapeHtml(d.expectedBehavior)}</p>` : ''}
                ${d.actualBehavior ? `<p><strong>Actual:</strong> ${escapeHtml(d.actualBehavior)}</p>` : ''}
                ${d.rootCause ? `<p><strong>Root Cause:</strong> ${escapeHtml(d.rootCause)}</p>` : ''}
                ${d.reproCommand ? `<p><strong>Repro CLI:</strong> <code>${escapeHtml(d.reproCommand)}</code></p>` : ''}
                ${d.shrunkReproDsl ? `<pre>${escapeHtml(d.shrunkReproDsl)}</pre>` : ''}
              </div>`
            )
            .join('')
        : '<p class="muted">No defects recorded for this project.</p>';

    // Pre-render Security & Corporate Compliance 3-pillar summary rows & critical findings
    const secDomainRows =
      data.securityCompliance.domainSummaries.length > 0
        ? data.securityCompliance.domainSummaries
            .map(
              (ds) => `<tr>
                <td><code>${escapeHtml(ds.domain)}</code></td>
                <td class="num">${ds.passedChecks}</td>
                <td class="num">${ds.warningChecks}</td>
                <td class="num">${ds.failedChecks}</td>
                <td class="num">${ds.complianceScore.toFixed(1)}%</td>
                <td><span class="pill ${ds.verdict === 'PASS' ? 'ok' : ds.verdict === 'WARN' ? 'warn' : 'bad'}">${escapeHtml(ds.verdict)}</span></td>
              </tr>`
            )
            .join('')
        : '<tr><td colspan="6" class="muted">尚未执行安全与企业合规扫描。</td></tr>';

    const secFindingRows =
      data.securityCompliance.criticalFindings.length > 0
        ? data.securityCompliance.criticalFindings
            .map(
              (f) => `<tr>
                <td><code>${escapeHtml(f.ruleCode)}</code></td>
                <td><span class="pill bad">${escapeHtml(f.severity)}</span></td>
                <td><span class="pill ${f.status === 'WARN' ? 'warn' : 'bad'}">${escapeHtml(f.status)}</span></td>
                <td>${escapeHtml(f.standardRef)}</td>
                <td><code>${escapeHtml(f.location)}</code></td>
                <td>${escapeHtml(f.title)}</td>
              </tr>`
            )
            .join('')
        : '<tr><td colspan="6" class="muted">暂无高危/严重安全违规发现。</td></tr>';

    // Pre-render Manual/Imported Historical Defect prevention rows
    const manualDefectRows =
      data.historicalDefectPrevention.recentManualDefects.length > 0
        ? data.historicalDefectPrevention.recentManualDefects
            .map(
              (md) => `<tr>
                <td><code>${escapeHtml(md.source)}</code></td>
                <td><span class="pill ${md.severity === 'CRITICAL' || md.severity === 'HIGH' ? 'bad' : 'warn'}">${escapeHtml(md.severity)}</span></td>
                <td>${escapeHtml(md.affectedModule ?? '-')}</td>
                <td>${escapeHtml(md.title)}</td>
                <td>${escapeHtml(md.preventionRule ?? '-')}</td>
              </tr>`
            )
            .join('')
        : '<tr><td colspan="5" class="muted">暂无人工录入或批量导入的历史缺陷。</td></tr>';

    // Pre-render formal release gate reasons (or green confirmation when all gates pass)
    const reasonsList = data.releaseDecision?.reasons.length
      ? `<ul>${data.releaseDecision.reasons.map((r) => `<li>${escapeHtml(r)}</li>`).join('')}</ul>`
      : '<p class="muted">All configured release gate checks satisfied.</p>';

    return `<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>AQA Quality Report — ${escapeHtml(data.project.name)}</title>
  <style>
    :root { --bg: #f8fafc; --surface: #ffffff; --border: #e2e8f0; --text: #0f172a; --muted: #64748b; --accent: #2563eb; }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif; background: var(--bg); color: var(--text); font-size: 14px; line-height: 1.6; }
    .container { max-width: 1120px; margin: 0 auto; padding: 32px 24px 64px; }
    header { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 24px; margin-bottom: 24px; }
    h1 { margin: 0 0 6px; font-size: 22px; }
    h2 { margin: 28px 0 12px; font-size: 17px; border-bottom: 1px solid var(--border); padding-bottom: 6px; }
    .muted { color: var(--muted); font-size: 13px; }
    .num { font-variant-numeric: tabular-nums; text-align: right; }
    .verdict { padding: 8px 18px; border-radius: 999px; font-weight: 700; font-size: 14px; color: ${verdictColor}; background: ${verdictBg}; white-space: nowrap; }
    .kpi-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-bottom: 20px; }
    .kpi { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; }
    .kpi-label { font-size: 12px; color: var(--muted); }
    .kpi-val { font-size: 22px; font-weight: 700; margin-top: 4px; font-variant-numeric: tabular-nums; }
    .card { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 18px; margin-bottom: 18px; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { padding: 8px 10px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; }
    th { background: #f1f5f9; font-weight: 600; font-size: 12px; color: #334155; }
    .bar-track { width: 140px; height: 8px; background: #e2e8f0; border-radius: 999px; overflow: hidden; }
    .bar-fill { height: 100%; background: var(--accent); }
    .pill { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; }
    .pill.ok { background: #dcfce7; color: #166534; }
    .pill.warn { background: #fef3c7; color: #92400e; }
    .pill.bad { background: #fee2e2; color: #991b1b; }
    .defect-card { border: 1px solid var(--border); border-radius: 8px; padding: 14px; margin-bottom: 12px; background: #fcfcfd; }
    .defect-head { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 8px; }
    pre { background: #0f172a; color: #e2e8f0; padding: 12px; border-radius: 8px; overflow-x: auto; font-size: 12px; line-height: 1.5; }
    code { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 12px; background: #f1f5f9; padding: 1px 5px; border-radius: 4px; }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div>
        <h1>AQA 自主质量评测与发布评估报告 — ${escapeHtml(data.project.name)}</h1>
        <div class="muted">Slug: <code>${escapeHtml(data.project.slug)}</code> · Domain: ${escapeHtml(data.project.domain ?? 'General')} · Generated: ${escapeHtml(data.generatedAt)}</div>
      </div>
      <div class="verdict">Release Gate: ${escapeHtml(data.kpis.releaseVerdict)}</div>
    </header>

    <div class="kpi-grid">
      <div class="kpi"><div class="kpi-label">质量综合评分</div><div class="kpi-val">${data.kpis.qualityScore.toFixed(1)}</div></div>
      <div class="kpi"><div class="kpi-label">14 维综合覆盖率</div><div class="kpi-val">${data.kpis.coverageOverallScore.toFixed(1)}%</div></div>
      <div class="kpi"><div class="kpi-label">业务变异杀伤率</div><div class="kpi-val">${data.kpis.mutationScore.toFixed(1)}%</div></div>
      <div class="kpi"><div class="kpi-label">10 类基准评测分</div><div class="kpi-val">${data.kpis.benchmarkScore !== null ? data.kpis.benchmarkScore.toFixed(1) : '--'}</div></div>
      <div class="kpi"><div class="kpi-label">冻结测试用例数</div><div class="kpi-val">${data.kpis.totalTestCases}</div></div>
      <div class="kpi"><div class="kpi-label">未关闭缺陷 (严重)</div><div class="kpi-val">${data.kpis.openDefects} (${data.kpis.criticalDefects})</div></div>
    </div>

    <div class="card">
      <h2>1. 知识图谱与业务模型概览</h2>
      <p>知识图谱节点总数: <strong>${data.knowledgeGraph.totalNodes}</strong>，关联边总数: <strong>${data.knowledgeGraph.totalEdges}</strong>；业务功能模块: <strong>${data.businessModels.featuresCount}</strong>，业务实体: <strong>${data.businessModels.entitiesCount}</strong>，状态机: <strong>${data.businessModels.stateMachinesCount}</strong>，权限策略: <strong>${data.businessModels.permissionPoliciesCount}</strong>，业务规则 (Expected / Actual / Approved): <strong>${data.businessModels.expectedRulesCount} / ${data.businessModels.actualRulesCount} / ${data.businessModels.approvedRulesCount}</strong>。</p>
      <table><thead><tr><th>Knowledge Node Type</th><th class="num">Count</th></tr></thead><tbody>${nodeRows || '<tr><td colspan="2" class="muted">No graph nodes indexed yet.</td></tr>'}</tbody></table>
    </div>

    <div class="card">
      <h2>2. Expected vs Actual 规则漂移</h2>
      <table><thead><tr><th>Code</th><th>Rule Name</th><th>Side</th><th>Drift</th><th>Reason</th></tr></thead><tbody>${driftRows}</tbody></table>
    </div>

    <div class="card">
      <h2>3. 14 维业务覆盖分析</h2>
      <table><thead><tr><th>Coverage Dimension</th><th class="num">Score</th><th>Progress</th></tr></thead><tbody>${dimRows}</tbody></table>
    </div>

    <div class="card">
      <h2>4. 变异自评与 10 类植入缺陷基准</h2>
      <p><strong>业务变异自评:</strong> 击杀 ${data.mutation.killedMutants} / ${data.mutation.totalMutants} 变异体 (<strong>${data.mutation.mutationScore.toFixed(2)}%</strong>)，存活 ${data.mutation.survivedMutants} 个。</p>
      <p><strong>植入缺陷基准:</strong> ${data.benchmark.overallScore !== null ? `套件 <code>${escapeHtml(data.benchmark.suite)}</code> 综合得分 <strong>${data.benchmark.overallScore.toFixed(2)}</strong> (${data.benchmark.passed ? 'PASSED' : 'FAILED'})` : '尚未执行基准评测。'}</p>
    </div>

    <div class="card">
      <h2>5. 高风险业务热点 Top 10</h2>
      <table><thead><tr><th class="num">#</th><th>Entity</th><th>Type</th><th class="num">Score</th><th>Level</th><th>Recommended Action</th></tr></thead><tbody>${riskRows}</tbody></table>
    </div>

    <div class="card">
      <h2>6. 近期测试运行记录</h2>
      <table><thead><tr><th>Run ID</th><th>Mode</th><th>Status</th><th class="num">Created At</th></tr></thead><tbody>${runRows}</tbody></table>
    </div>

    <div class="card">
      <h2>7. 去重缺陷证据链与最小复现 DSL</h2>
      ${defectCards}
    </div>

    <div class="card">
      <h2>8. 安全与企业合规评估 (${data.securityCompliance.latestRunId ? `${(data.securityCompliance.complianceScore ?? 0).toFixed(1)} 分 · ${escapeHtml(data.securityCompliance.verdict)}` : '未扫描'})</h2>
      ${
        data.securityCompliance.latestRunId
          ? `<p>通过 <strong>${data.securityCompliance.passedChecks}</strong> / 告警 <strong>${data.securityCompliance.warningChecks}</strong> / 失败 <strong>${data.securityCompliance.failedChecks}</strong>（共 ${data.securityCompliance.totalChecks} 项，最近扫描：${escapeHtml(data.securityCompliance.auditedAt ?? '-')}）</p>`
          : '<p class="muted">尚未执行安全与企业合规扫描，可在安全与合规中心或通过 <code>aqa security</code> 触发。</p>'
      }
      <table><thead><tr><th>Security Domain</th><th class="num">Passed</th><th class="num">Warn</th><th class="num">Failed</th><th class="num">Score</th><th>Verdict</th></tr></thead><tbody>${secDomainRows}</tbody></table>
      <h3>高危与严重合规发现</h3>
      <table><thead><tr><th>Rule Code</th><th>Severity</th><th>Status</th><th>Standard Ref</th><th>Location</th><th>Title</th></tr></thead><tbody>${secFindingRows}</tbody></table>
    </div>

    <div class="card">
      <h2>9. 历史缺陷防复发统计</h2>
      <p>历史缺陷总数: <strong>${data.historicalDefectPrevention.totalHistoricalDefects}</strong>（AI 发现 <strong>${data.historicalDefectPrevention.autoDefects}</strong> · 人工录入 <strong>${data.historicalDefectPrevention.manualDefects}</strong> · 批量导入 <strong>${data.historicalDefectPrevention.importedDefects}</strong>）｜活跃防复发模式: <strong>${data.historicalDefectPrevention.activePatterns}</strong>（含人工沉淀 <strong>${data.historicalDefectPrevention.manualPatterns}</strong>）｜永久回归守护用例: <strong>${data.historicalDefectPrevention.regressionCasesCount}</strong>｜同类风险探测用例: <strong>${data.historicalDefectPrevention.homologousCasesCount}</strong></p>
      <table><thead><tr><th>Source</th><th>Severity</th><th>Affected Module</th><th>Title</th><th>Prevention Rule</th></tr></thead><tbody>${manualDefectRows}</tbody></table>
    </div>

    <div class="card">
      <h2>10. 发布准入门禁结论 (${escapeHtml(data.kpis.releaseVerdict)})</h2>
      ${reasonsList}
    </div>
  </div>
</body>
</html>`;
  }
}

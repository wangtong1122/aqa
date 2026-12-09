import { Injectable } from '@nestjs/common';
import { prisma } from '@aqa/database';
import { COVERAGE_METRIC_KEYS, type ReleaseVerdict } from '@aqa/shared-types';

/**
 * Aggregates real-time project telemetry for the Quality Cockpit dashboard
 * (`GET /api/v1/cockpit/summary`).
 *
 * Data sources synthesized in parallel from PostgreSQL:
 * - Quality score & formal Release Gate verdict (`ReleaseDecision` or fallback formula)
 * - Dual-track business rule approval & drift counts (`BusinessRule`)
 * - Historical defect provenance & severity distributions (`Defect`, incl. `AUTO/MANUAL/IMPORTED`)
 * - Latest 14-dimension coverage snapshot & blind-spot count (`CoverageSnapshot`)
 * - Latest 3-pillar Security & Corporate Compliance scorecard (`SecurityAuditRun`)
 */
@Injectable()
export class CockpitService {
  /**
   * Builds the executive cockpit summary for either a specific `projectId`/slug
   * or the most recently updated project when `projectId` is omitted.
   *
   * Returns a safe zeroed skeleton instead of HTTP 404 when no project has been
   * onboarded yet so fresh Console Web sessions render onboarding cleanly.
   */
  public async getSummary(projectId?: string): Promise<Record<string, unknown>> {
    // Resolve explicit project by ID/slug, or fall back to the most recently active project
    const project = projectId
      ? await prisma.project.findFirst({
          where: { OR: [{ id: projectId }, { slug: projectId }] },
          include: { repositories: true, environments: true },
        })
      : await prisma.project.findFirst({
          orderBy: { updatedAt: 'desc' },
          include: { repositories: true, environments: true },
        });

    // Return empty-state skeleton instead of 404 so fresh consoles render onboarding cleanly
    if (!project) {
      // Assemble complete executive cockpit response; prefer persisted ReleaseDecision
    // quality score (100 - riskScore) whenever a formal release check has been run.
    return {
        project: null,
        qualityScore: 0,
        releaseVerdict: 'WARN' as ReleaseVerdict,
        counts: {
          features: 0,
          rules: 0,
          confirmedRules: 0,
          driftCount: 0,
          testCases: 0,
          runs: 0,
          openDefects: 0,
          criticalDefects: 0,
          historicalDefects: 0,
          manualDefects: 0,
        },
        historicalDefectCount: 0,
        manualDefectCount: 0,
        securityOverview: null,
        recentRuns: [],
        defectTrend: [],
        coverageOverview: {
          overallScore: 0,
          metrics: Object.fromEntries(COVERAGE_METRIC_KEYS.map((k) => [k, 0])),
          blindSpotCount: 0,
        },
      };
    }

    const pid = project.id;
    // Fan out all independent PostgreSQL telemetry aggregations concurrently so
    // the executive cockpit renders in a single round-trip window.
    const [
      featuresCount,
      rules,
      testCasesCount,
      runsCount,
      recentRuns,
      defects,
      totalDefectsCount,
      manualDefectsCount,
      latestCoverage,
      latestDecision,
      latestSecurityRun,
    ] = await Promise.all([
      prisma.feature.count({ where: { projectId: pid } }),
      prisma.businessRule.findMany({
        where: { projectId: pid },
        select: { approvalStatus: true, driftStatus: true },
      }),
      prisma.testCase.count({ where: { projectId: pid } }),
      prisma.testRun.count({ where: { projectId: pid } }),
      prisma.testRun.findMany({
        where: { projectId: pid },
        orderBy: { createdAt: 'desc' },
        take: 10,
      }),
      prisma.defect.findMany({
        where: { projectId: pid },
        select: { severity: true, status: true, category: true, source: true, createdAt: true },
        orderBy: { createdAt: 'desc' },
        take: 200,
      }),
      prisma.defect.count({ where: { projectId: pid } }),
      prisma.defect.count({
        where: { projectId: pid, source: { in: ['MANUAL', 'IMPORTED'] } },
      }),
      prisma.coverageSnapshot.findFirst({
        where: { projectId: pid },
        orderBy: { createdAt: 'desc' },
      }),
      prisma.releaseDecision.findFirst({
        where: { projectId: pid },
        orderBy: { createdAt: 'desc' },
      }),
      prisma.securityAuditRun.findFirst({
        where: { projectId: pid },
        orderBy: { createdAt: 'desc' },
      }),
    ]);

    const confirmedRules = rules.filter((r) => r.approvalStatus === 'APPROVED').length;
    const driftCount = rules.filter((r) => r.driftStatus !== 'IN_SYNC').length;
    // Count only unresolved defects toward open KPI pressure and release blocking
    const openDefects = defects.filter((d) =>
      ['OPEN', 'TRIAGED', 'CONFIRMED', 'IN_PROGRESS'].includes(d.status)
    );
    const criticalDefects = openDefects.filter((d) => d.severity === 'CRITICAL').length;
    const highDefects = openDefects.filter((d) => d.severity === 'HIGH').length;

    // Fallback quality formula used before a formal ReleaseDecision has been persisted:
    // 65% coverage weight + 15% rule approval ratio + 20% defect/drift cleanliness
    const coverageScore = latestCoverage?.overallScore ?? 0;
    const computedQualityScore = Math.max(
      0,
      Math.min(
        100,
        Number(
          (
            (coverageScore > 0 ? coverageScore * 0.65 : 50) +
            (rules.length > 0 ? (confirmedRules / rules.length) * 15 : 10) +
            Math.max(0, 20 - criticalDefects * 15 - highDefects * 5 - driftCount * 2)
          ).toFixed(1)
        )
      )
    );

    // Derive release verdict: prefer persisted formal ReleaseDecision when available,
    // otherwise fall back to deterministic CRITICAL->BLOCK / HIGH|drift->WARN / ALLOW rules.
    const releaseVerdict: ReleaseVerdict =
      (latestDecision?.verdict as ReleaseVerdict | undefined) ??
      (criticalDefects > 0 ? 'BLOCK' : highDefects > 0 || driftCount > 0 ? 'WARN' : 'ALLOW');

    // Group active defects by severity for the donut chart and by ISO day for trend lines
    const severityCounts = {
      CRITICAL: openDefects.filter((d) => d.severity === 'CRITICAL').length,
      HIGH: openDefects.filter((d) => d.severity === 'HIGH').length,
      MEDIUM: openDefects.filter((d) => d.severity === 'MEDIUM').length,
      LOW: openDefects.filter((d) => d.severity === 'LOW').length,
      INFO: openDefects.filter((d) => d.severity === 'INFO').length,
    };

    // Aggregate daily defect creation totals alongside CRITICAL/HIGH spikes so
    // Cockpit ECharts trend charts render chronological defect velocity accurately.
    const byDate = new Map<string, { date: string; total: number; critical: number; high: number }>();
    for (const d of defects) {
      const date = d.createdAt.toISOString().slice(0, 10);
      const entry = byDate.get(date) ?? { date, total: 0, critical: 0, high: 0 };
      entry.total += 1;
      if (d.severity === 'CRITICAL') entry.critical += 1;
      if (d.severity === 'HIGH') entry.high += 1;
      byDate.set(date, entry);
    }

    // Flatten all 14 CoverageSnapshot columns into a clean map for radar/bar charts
    const metrics: Record<string, number> = {};
    for (const key of COVERAGE_METRIC_KEYS) {
      metrics[key] = latestCoverage ? Number((latestCoverage as Record<string, unknown>)[key] ?? 0) : 0;
    }

    // Extract prioritized blind-spot entries defensively from JSON column
    const blindSpots = Array.isArray(latestCoverage?.blindSpotsJson)
      ? latestCoverage.blindSpotsJson
      : [];

    // Project latest SecurityAuditRun into a compact executive badge for the Cockpit view
    // (exposing both `id` and `runId` aliases plus 3-pillar score/verdict/check counters).
    const securityOverview = latestSecurityRun
      ? {
          id: latestSecurityRun.id,
          runId: latestSecurityRun.id,
          complianceScore: Number(latestSecurityRun.complianceScore.toFixed(1)),
          verdict: latestSecurityRun.verdict,
          totalChecks: latestSecurityRun.totalChecks,
          passedChecks: latestSecurityRun.passedChecks,
          failedChecks: latestSecurityRun.failedChecks,
          warningChecks: latestSecurityRun.warningChecks,
          domains: Array.isArray(latestSecurityRun.domainsJson)
            ? latestSecurityRun.domainsJson
            : [],
          finishedAt: (
            latestSecurityRun.finishedAt ?? latestSecurityRun.createdAt
          ).toISOString(),
        }
      : null;

    // Assemble complete executive cockpit response; prefer persisted ReleaseDecision
    // quality score (100 - riskScore) whenever a formal release check has been run.
    return {
      project,
      qualityScore:
        latestDecision !== null
          ? Number(Math.max(0, Math.min(100, 100 - latestDecision.riskScore)).toFixed(1))
          : computedQualityScore,
      releaseVerdict,
      latestDecision,
      securityOverview,
      historicalDefectCount: totalDefectsCount,
      manualDefectCount: manualDefectsCount,
      counts: {
        features: featuresCount,
        rules: rules.length,
        confirmedRules,
        driftCount,
        testCases: testCasesCount,
        runs: runsCount,
        openDefects: openDefects.length,
        criticalDefects,
        historicalDefects: totalDefectsCount,
        manualDefects: manualDefectsCount,
      },
      severityBreakdown: severityCounts,
      defectSeverityCounts: severityCounts,
      recentRuns,
      defectTrend: Array.from(byDate.values()).sort((a, b) => a.date.localeCompare(b.date)),
      coverageOverview: {
        ...(latestCoverage ?? {}),
        ...metrics,
        overallScore: coverageScore,
        metrics,
        blindSpotCount: blindSpots.length,
      },
    };
  }
}

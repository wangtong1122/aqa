import { describe, expect, it, vi } from 'vitest';
import type { Defect, DefectPattern, PrismaClient } from '@aqa/database';
import { compileTestDsl } from '@aqa/dsl-compiler';
import type { TargetProfile } from '@aqa/shared-types';
import type { TestDslDocument } from '@aqa/test-dsl';
import {
  BUILTIN_BUSINESS_MUTANTS,
  CANONICAL_DEFECT_PATTERNS,
  extractDefectOccurrenceMeta,
  extractRegressionOrigin,
  QualityEvolutionEngine,
  shrinkFailingDsl,
} from './index';

/**
 * Creates a lightweight in-memory mock PrismaClient simulating `Defect`,
 * `DefectPattern`, `TestCase`, `KnowledgeNode`, and `SecurityAuditRun` persistence
 * so deduplication, triage, re-verification, manual historical defect entry,
 * batch import, pattern CRUD, and release-gate evaluation can be verified
 * deterministically without Postgres.
 */
function createMockPrisma() {
  const defects = new Map<string, Defect>();
  const defectPatterns = new Map<string, DefectPattern>();
  const testCases = new Map<string, Record<string, unknown>>();
  const testExecutions = new Map<string, { id: string; testCaseId: string; verdict?: string }>();
  const knowledgeNodes: Array<Record<string, unknown>> = [];
  let latestSecurityAuditRun: Record<string, unknown> | null = null;
  let defectSeq = 0;
  let tcSeq = 0;
  let patSeq = 0;

  const mock = {
    knowledgeNode: {
      findMany: vi.fn(async () => knowledgeNodes),
    },
    defectPattern: {
      upsert: vi.fn(
        async ({
          where,
          create,
          update,
        }: {
          where: { projectId_signature: { projectId: string; signature: string } };
          create: Record<string, unknown>;
          update: Record<string, unknown>;
        }) => {
          const existing = Array.from(defectPatterns.values()).find(
            (p) =>
              p.projectId === where.projectId_signature.projectId &&
              p.signature === where.projectId_signature.signature
          );
          if (existing) {
            const updated: DefectPattern = {
              ...existing,
              ...update,
              occurrenceCount:
                typeof update.occurrenceCount === 'object'
                  ? existing.occurrenceCount + 1
                  : existing.occurrenceCount,
              version:
                typeof update.version === 'object' ? existing.version + 1 : existing.version,
              updatedAt: new Date(),
            };
            defectPatterns.set(updated.id, updated);
            return updated;
          }
          patSeq += 1;
          const now = new Date();
          const row: DefectPattern = {
            id: `pat_${patSeq}`,
            source: 'CANONICAL',
            enabled: true,
            occurrenceCount: 1,
            lastSeenAt: now,
            metadataJson: null,
            description: null,
            rootCauseTemplate: null,
            preventionRule: null,
            version: 1,
            createdAt: now,
            updatedAt: now,
            ...(create as Record<string, unknown>),
          } as unknown as DefectPattern;
          defectPatterns.set(row.id, row);
          return row;
        }
      ),
      findUnique: vi.fn(async ({ where }: { where: { id: string } }) => {
        return defectPatterns.get(where.id) ?? null;
      }),
      findMany: vi.fn(async ({ where }: { where: { projectId: string } }) => {
        return Array.from(defectPatterns.values()).filter((p) => p.projectId === where.projectId);
      }),
      update: vi.fn(
        async ({ where, data }: { where: { id: string }; data: Record<string, unknown> }) => {
          const prev = defectPatterns.get(where.id);
          if (!prev) throw new Error('DefectPattern not found');
          const updated = { ...prev, ...data, updatedAt: new Date() } as unknown as DefectPattern;
          defectPatterns.set(updated.id, updated);
          return updated;
        }
      ),
      delete: vi.fn(async ({ where }: { where: { id: string } }) => {
        const prev = defectPatterns.get(where.id);
        defectPatterns.delete(where.id);
        return prev;
      }),
    },
    testExecution: {
      findUnique: vi.fn(
        async ({ where, include }: { where: { id: string }; include?: { testCase?: boolean } }) => {
          const exec = testExecutions.get(where.id);
          if (!exec) return null;
          if (include?.testCase) {
            const tc = Array.from(testCases.values()).find((t) => t.id === exec.testCaseId) ?? null;
            return { ...exec, testCase: tc };
          }
          return exec;
        }
      ),
      findMany: vi.fn(async () => []),
    },
    testCase: {
      findUnique: vi.fn(
        async ({
          where,
        }: {
          where: { projectId_code_version: { projectId: string; code: string; version: number } };
        }) => {
          const key = `${where.projectId_code_version.projectId}:${where.projectId_code_version.code}:${where.projectId_code_version.version}`;
          return testCases.get(key) ?? null;
        }
      ),
      findMany: vi.fn(async ({ where }: { where: { projectId: string; status?: string } }) => {
        return Array.from(testCases.values())
          .filter(
            (tc) =>
              tc.projectId === where.projectId &&
              (!where.status || (tc.status ?? 'ACTIVE') === where.status)
          )
          .map((tc) => ({
            ...tc,
            executions: Array.from(testExecutions.values())
              .filter((e) => e.testCaseId === tc.id)
              .map((e) => ({ verdict: e.verdict ?? 'PASSED' })),
          }));
      }),
      create: vi.fn(async ({ data }: { data: Record<string, unknown> }) => {
        tcSeq += 1;
        const row = { id: `tc_${tcSeq}`, version: 1, status: 'ACTIVE', ...data };
        testCases.set(`${row.projectId}:${row.code}:1`, row);
        return row;
      }),
      update: vi.fn(async ({ where, data }: { where: { id: string }; data: Record<string, unknown> }) => {
        for (const [k, v] of testCases.entries()) {
          if (v.id === where.id) {
            const updated = { ...v, ...data };
            testCases.set(k, updated);
            return updated;
          }
        }
        return { id: where.id, ...data };
      }),
    },
    testAssertion: {
      upsert: vi.fn(async () => ({})),
    },
    coverageSnapshot: {
      findFirst: vi.fn(async () => ({
        overallScore: 88,
        requirementCoverage: 90,
        businessRuleCoverage: 85,
        mutationScore: 80,
      })),
    },
    mutationRun: {
      findFirst: vi.fn(async () => ({ mutationScore: 80 })),
    },
    businessRule: {
      findMany: vi.fn(async () => []),
    },
    securityAuditRun: {
      findFirst: vi.fn(async () => latestSecurityAuditRun),
    },
    releaseDecision: {
      create: vi.fn(async ({ data }: { data: Record<string, unknown> }) => ({
        id: 'rd_1',
        ...data,
      })),
    },
    defect: {
      findFirst: vi.fn(
        async ({
          where,
        }: {
          where: {
            projectId: string;
            fingerprint?: string | { startsWith: string };
            regressionTestCaseId?: string;
            status?: { in: string[] };
          };
        }) => {
          for (const d of defects.values()) {
            if (d.projectId !== where.projectId) continue;
            if (where.status?.in && !where.status.in.includes(d.status)) continue;
            if (where.regressionTestCaseId && d.regressionTestCaseId !== where.regressionTestCaseId) {
              continue;
            }
            if (typeof where.fingerprint === 'string' && d.fingerprint !== where.fingerprint) {
              continue;
            }
            if (
              where.fingerprint &&
              typeof where.fingerprint === 'object' &&
              'startsWith' in where.fingerprint &&
              !d.fingerprint.startsWith(where.fingerprint.startsWith)
            ) {
              continue;
            }
            return d;
          }
          return null;
        }
      ),
      findUnique: vi.fn(
        async ({ where, include }: { where: { id: string }; include?: { regressionTestCase?: boolean } }) => {
          const d = defects.get(where.id);
          if (!d) return null;
          if (include?.regressionTestCase && d.regressionTestCaseId) {
            const regTc = Array.from(testCases.values()).find(
              (tc) => tc.id === d.regressionTestCaseId
            );
            return { ...d, regressionTestCase: regTc ?? null };
          }
          return d;
        }
      ),
      findMany: vi.fn(
        async ({ where }: { where: { projectId: string; status?: { in?: string[] } } }) => {
          return Array.from(defects.values()).filter((d) => {
            if (d.projectId !== where.projectId) return false;
            if (where.status?.in && !where.status.in.includes(d.status)) return false;
            return true;
          });
        }
      ),
      create: vi.fn(async ({ data }: { data: Record<string, unknown> }) => {
        defectSeq += 1;
        const now = new Date();
        const row = {
          id: `def_${defectSeq}`,
          source: 'AUTO',
          reportedBy: null,
          preventionRule: null,
          affectedModule: null,
          occurredAt: null,
          version: 1,
          createdAt: now,
          updatedAt: now,
          ...data,
        } as unknown as Defect;
        defects.set(row.id, row);
        return row;
      }),
      update: vi.fn(async ({ where, data }: { where: { id: string }; data: Record<string, unknown> }) => {
        const prev = defects.get(where.id);
        if (!prev) throw new Error('Defect not found');
        const updated = {
          ...prev,
          ...data,
          updatedAt: new Date(),
        } as unknown as Defect;
        defects.set(where.id, updated);
        return updated;
      }),
    },
  };

  return {
    mock: mock as unknown as PrismaClient,
    raw: mock,
    defects,
    defectPatterns,
    testCases,
    testExecutions,
    knowledgeNodes,
    setLatestSecurityAuditRun: (run: Record<string, unknown> | null) => {
      latestSecurityAuditRun = run;
    },
  };
}

describe('@aqa/engine-evolution', () => {
  it('defines all 10 canonical defect patterns and 12 business-semantic mutants', () => {
    expect(CANONICAL_DEFECT_PATTERNS).toHaveLength(10);
    const signatures = new Set(CANONICAL_DEFECT_PATTERNS.map((p) => p.signature));
    expect(signatures.size).toBe(10);
    expect(BUILTIN_BUSINESS_MUTANTS).toHaveLength(12);
  });

  it('delta-debugging shrinkFailingDsl reduces a 10-step failing DSL down to the exact minimal 2 reproducing steps', async () => {
    const steps = Array.from({ length: 10 }, (_, idx) => ({
      id: `step_${idx + 1}`,
      action: 'api.get',
      params: { path: `/api/step/${idx + 1}` },
    }));

    const dsl: TestDslDocument = {
      id: 'tc_shrink_demo',
      version: '1.0',
      name: 'Long noisy failing repro',
      tags: [],
      priority: 'P1',
      requirements: [],
      rules: [],
      actors: [],
      fixtures: [],
      variables: {},
      steps,
      assertions: [],
      cleanup: [],
      metadata: {},
    };

    // Failure reproduces ONLY when both step_3 and step_8 remain present in order
    const reproduceFn = (candidate: TestDslDocument) => {
      const ids = candidate.steps.map((s) => s.id);
      const i3 = ids.indexOf('step_3');
      const i8 = ids.indexOf('step_8');
      return i3 !== -1 && i8 !== -1 && i3 < i8;
    };

    const result = await shrinkFailingDsl(dsl, reproduceFn);
    expect(result.originalStepCount).toBe(10);
    expect(result.shrunkStepCount).toBe(2);
    expect(result.shrunkDsl.steps.map((s) => s.id)).toEqual(['step_3', 'step_8']);
    expect(result.removedStepIds).toHaveLength(8);
    expect(result.shrunkDslYaml).toContain('step_3');
    expect(result.shrunkDslYaml).not.toContain('step_1');
  });

  it('deduplicates active defects with identical (projectId, fingerprint) and merges occurrence metadata instead of creating duplicate rows', async () => {
    const { mock, raw, defects } = createMockPrisma();
    const engine = new QualityEvolutionEngine(mock);

    const first = await engine.analyzeAndRecordDefect({
      projectId: 'proj_dedup',
      testRunId: 'run_1',
      testExecutionId: 'exec_1',
      title: 'RBAC Bypass on /admin/role-list',
      category: 'SECURITY_PERMISSION',
      severity: 'CRITICAL',
      oracleLayer: 'SECURITY_PERMISSION',
      expectedBehavior: 'HTTP 403 Forbidden for EXEC_LEADER',
      actualBehavior: 'HTTP 200 OK returned admin roles',
      screenshotUri: '/artifacts/shot_1.png',
      apiTrace: { method: 'GET', url: '/company-api/finops/admin/role-list', statusCode: 200 },
      evidenceUris: ['/artifacts/trace_1.json'],
      affectedActors: ['exec_chen'],
      persist: true,
    });

    expect(first.deduplicated).toBe(false);
    expect(first.occurrenceCount).toBe(1);
    expect(defects.size).toBe(1);
    expect(raw.defect.create).toHaveBeenCalledTimes(1);

    // Second detection with same fingerprint in a later run MUST update the existing row
    const second = await engine.analyzeAndRecordDefect({
      projectId: 'proj_dedup',
      testRunId: 'run_2',
      testExecutionId: 'exec_2',
      title: 'RBAC Bypass on /admin/role-list',
      category: 'SECURITY_PERMISSION',
      severity: 'CRITICAL',
      oracleLayer: 'SECURITY_PERMISSION',
      expectedBehavior: 'HTTP 403 Forbidden for EXEC_LEADER',
      actualBehavior: 'HTTP 200 OK returned admin roles again',
      // Intentionally omit screenshotUri to verify existing non-null screenshotUri is preserved
      apiTrace: { method: 'GET', url: '/company-api/finops/admin/role-list', statusCode: 200 },
      dbDiff: { changed: 0 },
      evidenceUris: ['/artifacts/trace_1.json', '/artifacts/trace_2.json'],
      affectedActors: ['exec_chen', 'pm_lin'],
      persist: true,
    });

    expect(second.deduplicated).toBe(true);
    expect(second.defectId).toBe(first.defectId);
    expect(second.occurrenceCount).toBe(2);
    expect(defects.size).toBe(1);
    expect(raw.defect.create).toHaveBeenCalledTimes(1);
    expect(raw.defect.update).toHaveBeenCalledTimes(1);

    const stored = defects.get(first.defectId!)!;
    expect(stored.testRunId).toBe('run_2');
    expect(stored.testExecutionId).toBe('exec_2');
    expect(stored.screenshotUri).toBe('/artifacts/shot_1.png');
    expect(stored.evidenceUrisJson).toEqual(['/artifacts/trace_1.json', '/artifacts/trace_2.json']);
    expect(stored.affectedActorsJson).toEqual(['exec_chen', 'pm_lin']);
    expect(stored.confidence).toBeGreaterThanOrEqual(first.confidence);
    expect(stored.version).toBe(2);

    const meta = extractDefectOccurrenceMeta(stored);
    expect(meta.occurrence.occurrenceCount).toBe(2);
    expect(meta.occurrence.seenRunIds).toEqual(['run_1', 'run_2']);
  });

  it('merges failing REG_* permanent regression runs into the parent defect without spawning recursive REG_* defects or cases', async () => {
    const { mock, raw, defects, testCases, testExecutions } = createMockPrisma();
    const engine = new QualityEvolutionEngine(mock);

    // 1. Original failing case FINOPS-SEC-03 creates 1 defect + 1 REG_* permanent regression case
    const initial = await engine.analyzeAndRecordDefect({
      projectId: 'proj_finops',
      testRunId: 'run_1',
      testExecutionId: 'exec_sec_1',
      title: '[FINOPS-SEC-03] 角色权限垂直越权验证 failed',
      category: 'SECURITY_PERMISSION',
      severity: 'CRITICAL',
      oracleLayer: 'SECURITY_PERMISSION',
      expectedBehavior: 'HTTP 403 Forbidden',
      actualBehavior: 'HTTP 200 OK',
      persist: true,
    });

    expect(initial.deduplicated).toBe(false);
    expect(initial.occurrenceCount).toBe(1);
    expect(initial.regressionTestCode).toMatch(/^REG_[A-F0-9]{12}$/);
    expect(defects.size).toBe(1);
    expect(testCases.size).toBe(1);

    // 2. Simulate test --full re-running the generated REG_* test case and failing
    const regTcRow = Array.from(testCases.values())[0];
    const regCode = String(regTcRow.code);
    const regTcId = String(regTcRow.id);
    const regDsl = regTcRow.dslJson as TestDslDocument;
    testExecutions.set('exec_reg_2', { id: 'exec_reg_2', testCaseId: regTcId });

    const hints = extractRegressionOrigin({
      title: `[${regCode}] [Regression] [FINOPS-SEC-03] 角色权限垂直越权验证 failed failed`,
      failingDsl: regDsl,
    });
    expect(hints.isRegressionCase).toBe(true);
    expect(hints.regressionCode).toBe(regCode);
    expect(hints.parentDefectFingerprint).toBe(initial.fingerprint);

    const regFailure = await engine.analyzeAndRecordDefect({
      projectId: 'proj_finops',
      testRunId: 'run_2',
      testExecutionId: 'exec_reg_2',
      title: `[${regCode}] [Regression] [FINOPS-SEC-03] 角色权限垂直越权验证 failed failed`,
      category: 'SECURITY_PERMISSION',
      severity: 'CRITICAL',
      oracleLayer: 'SECURITY_PERMISSION',
      expectedBehavior: 'All frozen assertions pass',
      actualBehavior: 'HTTP 200 OK',
      failingDsl: regDsl,
      persist: true,
    });

    // Must merge directly into the original parent defect — 0 new Defect rows, 0 nested REG_* cases!
    expect(regFailure.deduplicated).toBe(true);
    expect(regFailure.defectId).toBe(initial.defectId);
    expect(regFailure.fingerprint).toBe(initial.fingerprint);
    expect(regFailure.regressionTestCode).toBe(regCode);
    expect(regFailure.occurrenceCount).toBe(2);
    expect(defects.size).toBe(1);
    expect(testCases.size).toBe(1);
    expect(raw.defect.create).toHaveBeenCalledTimes(1);
    expect(raw.testCase.create).toHaveBeenCalledTimes(1);

    // 3. Even if parent defect was marked FIXED, failing REG_* reopens it in place without duplicating
    await engine.triageDefect(initial.defectId!, { status: 'FIXED', triageNote: 'Attempted fix' });
    expect(defects.get(initial.defectId!)?.status).toBe('FIXED');

    const regReopen = await engine.analyzeAndRecordDefect({
      projectId: 'proj_finops',
      testRunId: 'run_3',
      testExecutionId: 'exec_reg_2',
      title: `[${regCode}] [Regression] [FINOPS-SEC-03] 角色权限垂直越权验证 failed failed`,
      expectedBehavior: 'All frozen assertions pass',
      actualBehavior: 'Still returning 200',
      persist: true,
    });

    expect(regReopen.deduplicated).toBe(true);
    expect(regReopen.defectId).toBe(initial.defectId);
    expect(regReopen.occurrenceCount).toBe(3);
    expect(defects.get(initial.defectId!)?.status).toBe('OPEN');
    expect(defects.size).toBe(1);
    expect(testCases.size).toBe(1);
  });

  it('supports triageDefect status validation + history and live reverifyDefect outcomes', async () => {
    const { mock } = createMockPrisma();
    const engine = new QualityEvolutionEngine(mock);

    const recorded = await engine.analyzeAndRecordDefect({
      projectId: 'proj_reverify',
      testRunId: 'run_10',
      title: 'Raw rate exposure for pm_lin',
      category: 'SECURITY_PERMISSION',
      expectedBehavior: 'HTTP 403',
      actualBehavior: 'HTTP 200',
      persist: true,
    });

    // Invalid status must throw
    await expect(
      engine.triageDefect(recorded.defectId!, { status: 'NOT_A_REAL_STATUS' })
    ).rejects.toThrow(/Invalid defect status/);

    // Valid triage persists audit entry
    const triaged = await engine.triageDefect(recorded.defectId!, {
      status: 'CONFIRMED',
      triageNote: 'Confirmed by QA lead',
      assignee: 'alice',
    });
    expect(triaged.defect.status).toBe('CONFIRMED');
    expect(triaged.metadata.triageHistory).toHaveLength(1);
    expect(triaged.metadata.assignee).toBe('alice');

    // Re-verification failing -> suggests CONFIRMED & sets reproducedVerified = true
    const stillBroken = await engine.reverifyDefect(recorded.defectId!, {
      executePlanFn: async () => ({
        verdict: 'FAILED',
        executionId: 'exec_rev_1',
        assertionResults: [{ passed: false }],
      }),
    });
    expect(stillBroken.passed).toBe(false);
    expect(stillBroken.autoSuggestedStatus).toBe('CONFIRMED');
    expect(stillBroken.defect.reproducedVerified).toBe(true);

    // Re-verification passing -> suggests FIXED & clears reproducedVerified
    const fixed = await engine.reverifyDefect(recorded.defectId!, {
      executePlanFn: async () => ({
        verdict: 'PASSED',
        executionId: 'exec_rev_2',
        assertionResults: [{ passed: true }],
      }),
    });
    expect(fixed.passed).toBe(true);
    expect(fixed.autoSuggestedStatus).toBe('FIXED');
    expect(fixed.defect.reproducedVerified).toBe(false);
  });

  it('computes accurate 12-mutant business-semantic mutation kill score and identifies surviving blind spots', async () => {
    const engine = new QualityEvolutionEngine();

    const narrowPlan = compileTestDsl({
      id: 'tc_narrow',
      name: 'Only checks tenant isolation',
      tags: ['tenant-isolation'],
      steps: [
        {
          id: 's1',
          action: 'assert.tenantIsolation',
          params: { expectedTenantId: 'T1', payload: { tenantId: 'T1' } },
        },
      ],
      assertions: [
        {
          id: 'a1',
          type: 'equals',
          layer: 'SECURITY_PERMISSION',
          priority: 'P0',
          target: 'ok',
          expected: true,
          hardFail: true,
        },
      ],
    });

    const partialRes = await engine.runBusinessMutationEvaluation({
      projectId: 'proj_mut',
      testCases: [narrowPlan],
      persist: false,
    });

    expect(partialRes.totalMutants).toBe(12);
    expect(partialRes.killedMutants).toBe(2); // TENANT_ISOLATION + RBAC_BYPASS
    expect(partialRes.survivedMutants).toBe(10);
    expect(partialRes.mutationScore).toBe(16.67);
    expect(partialRes.survivingBlindSpots).toHaveLength(10);

    const comprehensivePlans = [
      narrowPlan,
      compileTestDsl({
        id: 'tc_finance',
        name: 'Financial identity + division by zero + presales rollup',
        tags: ['financial-identity', 'presales-rollup'],
        steps: [
          {
            id: 'g1',
            action: 'generate',
            numRuns: 10,
            generator: { revenue: { type: 'decimal', min: 0, max: 100 } },
            params: { invariant: 'safe_division' },
          },
          {
            id: 'agg1',
            action: 'database.aggregate',
            params: { sql: 'SELECT SUM(cost) FROM project_ledger' },
          },
        ],
        assertions: [
          {
            id: 'a_fin',
            type: 'accounting_identity',
            layer: 'BUSINESS_INVARIANT',
            priority: 'P0',
            target: 'pnl',
            hardFail: true,
          },
        ],
      }),
      compileTestDsl({
        id: 'tc_mask_conc_state_chaos',
        name: 'Masking, raw-rate, audit snapshot, builtin role guard, concurrency, state, chaos',
        strategy: 'CONCURRENCY_CHAOS',
        tags: ['sensitive-masking', 'raw-rate-masking', 'audit-snapshot', 'builtin-role-guard'],
        steps: [
          { id: 'm1', action: 'assert.sensitiveMasking', params: { payload: {} } },
          { id: 'st1', action: 'assert.stateMachine', params: { states: ['A', 'B'], transitions: [] } },
          { id: 'ch1', action: 'service.verifyRetiredEndpoint', params: { url: '/old' } },
          { id: 'db1', action: 'database.snapshot', params: { sql: 'SELECT * FROM audit_log' } },
          { id: 'bg1', action: 'assert.selfModificationGuard', params: { url: '/admin/role/1' } },
        ],
      }),
    ];

    const fullRes = await engine.runBusinessMutationEvaluation({
      projectId: 'proj_mut',
      testCases: comprehensivePlans,
      persist: false,
    });

    expect(fullRes.totalMutants).toBe(12);
    expect(fullRes.killedMutants).toBe(12);
    expect(fullRes.survivedMutants).toBe(0);
    expect(fullRes.mutationScore).toBe(100);
  });

  it('recordManualHistoricalDefect executes the 3-step recurrence-prevention closed loop (Defect + MANUAL Pattern + REG_* + collision-free HOM_*)', async () => {
    const { mock, defects, defectPatterns, testCases, knowledgeNodes } = createMockPrisma();
    knowledgeNodes.push(
      {
        id: 'kn_contract_1',
        nodeType: 'API_ENDPOINT',
        label: 'GET /company-api/finops/contract-info/list',
        filePath: 'fs-backend/FinContractController.java',
        propertiesJson: { path: '/company-api/finops/contract-info/list' },
      },
      {
        id: 'kn_contract_2',
        nodeType: 'API_ENDPOINT',
        label: 'GET /company-api/finops/project-info/list',
        filePath: 'fs-backend/FinProjectController.java',
        propertiesJson: { path: '/company-api/finops/project-info/list' },
      }
    );

    const authProfile: TargetProfile = {
      version: '1.0',
      project: { name: 'FinOps', slug: 'finops', tags: [] },
      environments: [
        { name: 'local', apiBaseUrl: 'http://127.0.0.1:9000', readOnly: false, headers: {}, variables: {} },
      ],
      endpoints: [
        { id: 'gw', name: 'GW', kind: 'api', baseUrl: 'http://127.0.0.1:9000', timeoutMs: 10000 },
      ],
      actors: [
        {
          id: 'exec_chen',
          name: 'Exec',
          role: 'EXEC_LEADER',
          tenantId: '100',
          permissions: [],
          credentials: {},
          authStrategy: {
            type: 'cookie',
            loginUrl: 'http://127.0.0.1:9000/login',
            method: 'POST',
          },
        },
      ],
      databases: [],
      repositories: [],
      policies: {
        allowMutations: false,
        allowChaos: false,
        allowedHosts: ['127.0.0.1'],
        blockedPaths: [],
        maxConcurrency: 4,
        maxDurationSec: 60,
        piiRedactionPatterns: [],
      },
      releaseGates: {
        maxCriticalDefects: 0,
        maxHighDefects: 0,
        minRequirementCoverage: 80,
        minRuleCoverage: 80,
        minMutationScore: 60,
        blockOnP0Failure: true,
        blockOnRuleDrift: false,
      },
      metadata: {},
    };

    const engine = new QualityEvolutionEngine(mock);
    const result = await engine.recordManualHistoricalDefect({
      projectId: 'proj_hist',
      title: '合同跨部门重复创建同编号漏洞',
      category: 'DATA_INTEGRITY',
      severity: 'HIGH',
      affectedModule: 'contract-info',
      affectedEndpoint: 'GET /company-api/finops/contract-info/list',
      reportedBy: 'qa-lead',
      occurredAt: '2026-08-15',
      expectedBehavior: '同公司下合同编号全局唯一，不允许跨部门重复创建',
      actualBehavior: '不同部门可提交相同 contract_no 导致对账重复',
      rootCause: '联合唯一索引错误包含了 dept_id 字段',
      preventionRule: '所有业务单据编号唯一索引仅以 (company_id, biz_no) 约束，并强制纳入回归测试',
      targetProfile: authProfile,
    });

    expect(result.deduplicated).toBe(false);
    expect(result.defect.source).toBe('MANUAL');
    expect(result.defect.status).toBe('FIXED');
    expect(result.defect.reportedBy).toBe('qa-lead');
    expect(result.defect.affectedModule).toBe('contract-info');
    expect(result.defect.preventionRule).toContain('company_id');
    expect(result.defect.occurredAt).toBeInstanceOf(Date);

    // Step 1: MANUAL DefectPattern created and enabled
    expect(result.defectPattern).toBeTruthy();
    expect(result.defectPattern?.source).toBe('MANUAL');
    expect(result.defectPattern?.enabled).toBe(true);
    expect(defectPatterns.size).toBe(1);

    // Step 2: Permanent REG_* regression TestCase compiled with SHA-256 hash & actor.login
    expect(result.regressionTestCase).toBeTruthy();
    expect(result.regressionTestCase?.code).toMatch(/^REG_[A-F0-9]{12}$/);
    expect(result.regressionTestCase?.isRegression).toBe(true);
    expect(result.regressionTestCase?.frozenExpectationHash).toMatch(/^[a-f0-9]{64}$/);
    const regDsl = result.regressionTestCase?.dslJson as unknown as TestDslDocument;
    expect(regDsl.steps[0].action).toBe('actor.login');
    expect(regDsl.steps[1].action).toBe('api.get');
    expect(regDsl.steps[1].params?.path).toBe('/company-api/finops/contract-info/list');

    // Step 3: Collision-free HOM_* homologous probes persisted
    expect(result.homologousCases.length).toBeGreaterThanOrEqual(1);
    expect(result.homologousCases[0].code).toMatch(/^HOM_DATA_I_[A-F0-9]{6}_1$/);
    expect(defects.size).toBe(1);
    expect(testCases.size).toBeGreaterThanOrEqual(2);
  });

  it('batchImportHistoricalDefects parses YAML/JSON, deduplicates cleanly, and computes prevention summary + pattern CRUD', async () => {
    const { mock, testExecutions } = createMockPrisma();
    const engine = new QualityEvolutionEngine(mock);

    const yamlPayload = [
      '- title: "财务毛利率分母为零返回 NaN"',
      '  category: BUSINESS_RULE_VIOLATION',
      '  severity: HIGH',
      '  affectedModule: report',
      '  preventionRule: "所有比率计算必须加 denominator == 0 守卫"',
      '- title: "导出接口未脱敏 11 位明文手机号"',
      '  category: SECURITY_PERMISSION',
      '  severity: CRITICAL',
      '  affectedModule: export',
      '  preventionRule: "所有导出列必须经过 PII 掩码序列化器"',
    ].join('\n');

    const firstImport = await engine.batchImportHistoricalDefects(
      'proj_batch',
      { format: 'yaml', content: yamlPayload },
      { defaultReportedBy: 'postmortem-bot' }
    );
    expect(firstImport.total).toBe(2);
    expect(firstImport.imported).toBe(2);
    expect(firstImport.deduplicated).toBe(0);
    expect(firstImport.patternsCreated).toBe(2);
    expect(firstImport.regressionCasesGenerated).toBe(2);
    expect(firstImport.defects.every((d) => d.source === 'IMPORTED')).toBe(true);

    // Re-importing the exact same batch MUST deduplicate 100% cleanly
    const secondImport = await engine.batchImportHistoricalDefects(
      'proj_batch',
      { format: 'yaml', content: yamlPayload }
    );
    expect(secondImport.total).toBe(2);
    expect(secondImport.imported).toBe(0);
    expect(secondImport.deduplicated).toBe(2);

    // Custom pattern CRUD + CANONICAL delete rejection
    const canonical = await engine.seedDefaultDefectPatterns('proj_batch');
    await expect(engine.deleteDefectPattern(canonical[0].id)).rejects.toThrow(/CANONICAL/);

    const customPat = await engine.createCustomDefectPattern('proj_batch', {
      name: 'SQL 金额字段禁止浮点类型',
      category: 'DATA_INTEGRITY',
      preventionRule: '强制 DECIMAL(18,2)',
    });
    expect(customPat.source).toBe('MANUAL');
    expect(customPat.enabled).toBe(true);

    const toggled = await engine.updateDefectPattern(customPat.id, { enabled: false });
    expect(toggled.enabled).toBe(false);

    const deleted = await engine.deleteDefectPattern(customPat.id);
    expect(deleted.deleted).toBe(true);

    // Simulate 1 passing regression execution -> 100% verified pass rate on executed cases
    const firstRegId = firstImport.defects[0].regressionTestCaseId!;
    testExecutions.set('exec_reg_pass', { id: 'exec_reg_pass', testCaseId: firstRegId, verdict: 'PASSED' });

    const summary = await engine.getHistoricalDefectPreventionSummary('proj_batch');
    expect(summary.totalHistoricalDefects).toBe(2);
    expect(summary.importedDefects).toBe(2);
    expect(summary.regressionCasesCount).toBe(2);
    expect(summary.regressionVerifiedPassRate).toBe(100);
    expect(summary.recentManualDefects).toHaveLength(2);
  });

  it('evaluateReleaseDecision incorporates latest SecurityAuditRun critical failures as a BLOCK gate', async () => {
    const { mock, setLatestSecurityAuditRun } = createMockPrisma();
    const engine = new QualityEvolutionEngine(mock);

    setLatestSecurityAuditRun({
      id: 'sec_run_1',
      verdict: 'FAIL',
      complianceScore: 71.4,
      failedChecks: 2,
      warningChecks: 0,
      findingsJson: [
        { ruleCode: 'SEC-PRIV-001', severity: 'CRITICAL', status: 'FAIL' },
        { ruleCode: 'SEC-CRYPTO-001', severity: 'HIGH', status: 'FAIL' },
      ],
    });

    const decision = await engine.evaluateReleaseDecision('proj_gate', undefined, {}, true);
    expect(decision.verdict).toBe('BLOCK');
    expect(decision.securityAuditSummary?.criticalFindings).toBe(1);
    expect(decision.reasons.some((r) => r.includes('Security & compliance audit'))).toBe(true);
    expect(decision.riskScore).toBeGreaterThanOrEqual(40);
  });

  it('analyzeAndRecordDefect enriches rootCause & remediation via optional REASONING llmClient and degrades safely on errors', async () => {
    const { mock } = createMockPrisma();
    const engine = new QualityEvolutionEngine(mock);

    // 1. Active remote LLM client enriches rootCause & remediation in crisp Chinese.
    const completeJson = vi.fn(async () => ({
      data: {
        rootCause: '角色菜单接口未按 EXEC_LEADER 只读策略过滤系统管理菜单节点，导致前端渲染越权入口。',
        remediation: '在后端 /api/v1/menus 接口强制校验角色白名单，并在路由守卫拒绝非 SYS_ADMIN 访问。',
        confidence: 0.93,
      },
      model: 'deepseek-v4-pro',
      provider: 'openai',
      tier: 'REASONING' as const,
      fallbackUsed: false,
      latencyMs: 380,
      usage: {
        promptTokens: 310,
        completionTokens: 92,
        totalTokens: 402,
        estimatedCostUsd: 0.00075,
      },
    }));

    const enriched = await engine.analyzeAndRecordDefect({
      projectId: 'proj_llm_evo',
      testRunId: 'run_llm_1',
      title: 'EXEC_LEADER 只读角色越权访问系统管理菜单',
      category: 'SECURITY_PERMISSION',
      severity: 'CRITICAL',
      oracleLayer: 'UI',
      expectedBehavior: 'EXEC_LEADER 不可见系统管理菜单',
      actualBehavior: '侧边栏渲染了系统管理菜单并可进入角色配置页',
      affectedActors: ['EXEC_LEADER'],
      llmClient: {
        isRemoteActive: () => true,
        completeJson: completeJson as NonNullable<Parameters<QualityEvolutionEngine['analyzeAndRecordDefect']>[0]['llmClient']>['completeJson'],
      },
    });

    expect(completeJson).toHaveBeenCalledTimes(1);
    expect(completeJson.mock.calls[0][0]).toMatchObject({
      tier: 'REASONING',
      taskHint: 'defect-root-cause',
    });
    expect(enriched.llmEnrichedByModel).toBe('deepseek-v4-pro');
    expect(enriched.rootCause).toContain('EXEC_LEADER 只读策略');
    expect(enriched.rootCause).toContain('修复建议：');
    expect(enriched.remediation).toContain('/api/v1/menus');
    expect(enriched.confidence).toBeGreaterThanOrEqual(0.93);
    expect(enriched.defectId).toBeDefined();

    // 2. Failing remote LLM client MUST fail-open to deterministic rootCause without blocking persistence.
    const fallbackResult = await engine.analyzeAndRecordDefect({
      projectId: 'proj_llm_evo',
      testRunId: 'run_llm_2',
      title: '项目利润率除零导致页面渲染 NaN',
      category: 'BUSINESS_RULE_VIOLATION',
      severity: 'HIGH',
      oracleLayer: 'UI',
      expectedBehavior: '收入为 0 时利润率安全返回 0%',
      actualBehavior: '页面渲染原始 NaN 字符',
      llmClient: {
        isRemoteActive: () => true,
        completeJson: vi.fn(async () => {
          throw new Error('Upstream LLM timeout');
        }),
      },
    });

    expect(fallbackResult.defectId).toBeDefined();
    expect(fallbackResult.llmEnrichedByModel).toBeUndefined();
    expect(fallbackResult.rootCause).toContain('zero-denominator');
  });
});

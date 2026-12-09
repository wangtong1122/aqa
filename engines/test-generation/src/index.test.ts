import { describe, expect, it, vi } from 'vitest';
import type { PrismaClient } from '@aqa/database';
import type { TargetProfile } from '@aqa/shared-types';
import {
  deriveTargetApiRoutingHints,
  FINE_GENERATION_STRATEGIES,
  generatePairwiseCoveringArray,
  loadActivePreventionPatterns,
  selectLiveGetEndpoints,
  TestGenerationEngine,
  verifyPairwiseCoverage,
} from './index';

const FINOPS_TEST_PROFILE: TargetProfile = {
  version: '1.0',
  project: {
    name: 'ProjectPilot FinOps',
    slug: 'projectpilot-finops',
    domain: 'finops',
    tags: ['finops'],
  },
  environments: [
    {
      name: 'local-demo',
      baseUrl: 'http://127.0.0.1:5174',
      apiBaseUrl: 'http://127.0.0.1:9000',
      readOnly: false,
      headers: { 'x-web-platform': 'pc-emp' },
      variables: {},
    },
  ],
  endpoints: [
    {
      id: 'web-pc',
      name: 'PC Web',
      kind: 'web',
      baseUrl: 'http://127.0.0.1:5174',
      healthPath: '/#/login-sms',
      timeoutMs: 20000,
    },
    {
      id: 'gateway-api',
      name: 'Gateway API',
      kind: 'api',
      baseUrl: 'http://127.0.0.1:9000',
      healthPath: '/actuator/health',
      timeoutMs: 15000,
    },
  ],
  actors: [
    {
      id: 'exec_chen',
      name: '陈公司领导',
      role: 'EXEC_LEADER',
      tenantId: '100',
      permissions: ['finops:read'],
      credentials: { phone: '13800138010', smsCode: '123456' },
      authStrategy: {
        type: 'finops-aes-sms',
        loginUrl: 'http://127.0.0.1:9000/company-api/anonymous/pc/login',
        phone: '13800138010',
        aesKey: 'TJngXa4Y6BSWIw==',
        aesMode: 'ECB',
        fixedSmsCode: '123456',
        tokenPath: 'data.token',
        headerName: 'Authorization',
        prefix: 'Bearer ',
        cookieMode: true,
      },
    },
  ],
  databases: [],
  repositories: [],
  policies: {
    allowMutations: false,
    allowChaos: true,
    allowedHosts: ['127.0.0.1', 'localhost'],
    maxConcurrency: 4,
    maxDurationSec: 120,
  },
  releaseGates: {
    maxCriticalDefects: 0,
    maxHighDefects: 0,
    minRequirementCoverage: 80,
    minRuleCoverage: 80,
    minMutationScore: 60,
    blockOnP0Failure: true,
    blockOnRuleDrift: true,
  },
};

describe('@aqa/engine-test-generation', () => {
  it('IPO-G pairwise covering array achieves 100% pairwise coverage with far fewer rows than full Cartesian product', () => {
    const params = {
      role: ['ADMIN', 'FINANCE', 'EMPLOYEE'],
      period: ['MONTH', 'QUARTER', 'YEAR'],
      scope: ['SELF', 'DEPT', 'COMPANY'],
      format: ['JSON', 'CSV'],
    };

    const fullCartesian = 3 * 3 * 3 * 2; // 54 combinations
    const coveringArray = generatePairwiseCoveringArray(params);

    expect(coveringArray.length).toBeGreaterThanOrEqual(9);
    expect(coveringArray.length).toBeLessThan(fullCartesian / 2);

    const verification = verifyPairwiseCoverage(params, coveringArray);
    expect(verification.coverageRatio).toBe(1);
    expect(verification.coveredPairs).toBe(verification.totalPairs);
  });

  it('generates valid compiled DSL with frozenExpectationHash and fixed TC_PROPERTY assertions for all 9 strategies', async () => {
    const engine = new TestGenerationEngine();
    const summary = await engine.generateForProject({
      projectId: 'proj_unit_test',
      strategies: FINE_GENERATION_STRATEGIES,
      persist: false,
    });

    expect(summary.strategiesUsed).toHaveLength(9);
    expect(summary.generatedCases).toHaveLength(9);
    for (const tc of summary.generatedCases) {
      expect(tc.frozenExpectationHash).toMatch(/^[a-f0-9]{64}$/);
      expect(tc.dslYaml).toContain('steps:');
      expect(tc.compiledPlan.assertions.length).toBeGreaterThan(0);
    }

    // Verify Bug #3 fix: TC_PROPERTY asserts `.passed === true` with type `equals`
    const propCase = summary.generatedCases.find((c) => c.fineStrategy === 'PROPERTY')!;
    const accAssert = propCase.dsl.assertions.find((a) => a.id === 'prop_assert_accounting')!;
    const divAssert = propCase.dsl.assertions.find((a) => a.id === 'prop_assert_division')!;
    expect(accAssert.type).toBe('equals');
    expect(accAssert.target).toBe('${propAccounting.passed}');
    expect(accAssert.expected).toBe(true);
    expect(divAssert.type).toBe('equals');
    expect(divAssert.target).toBe('${propDivision.passed}');
    expect(divAssert.expected).toBe(true);
  });

  it('selects live non-retired GET endpoints from ACTUAL controllers and prepends actor.login when authenticated', async () => {
    const selected = selectLiveGetEndpoints([
      { rawPath: 'GET:/company-api/finops/auth/departments', isActualController: false },
      { rawPath: '/company-api/finops/governance/period', httpMethod: 'GET', isActualController: true },
      { rawPath: '/company-api/finops/projects/{id}', httpMethod: 'GET', hasPathParams: true, isActualController: true },
      { rawPath: '/company-api/finops/projects/create', httpMethod: 'POST', isActualController: true },
      {
        rawPath: 'GET /company-api/finops/report/overview',
        httpMethod: 'GET',
        nodeType: 'API_ENDPOINT',
        isActualController: true,
      },
      {
        rawPath: '/company-api/finops/portfolio/projects',
        httpMethod: 'GET',
        nodeType: 'API_ENDPOINT',
        isActualController: true,
      },
    ]);

    expect(selected).toHaveLength(2);
    expect(selected).toContain('/company-api/finops/report/overview');
    expect(selected).toContain('/company-api/finops/portfolio/projects');
    expect(selected.some((p) => /departments|governance|period|\{id\}|create|GET:/.test(p))).toBe(false);

    // Mock Prisma KnowledgeNode query to verify loadContext + actor.login injection end-to-end
    const mockDb = {
      feature: {
        findMany: vi.fn(async () => [
          {
            id: 'feat_1',
            endpointsJson: ['GET:/company-api/finops/auth/departments'],
            routesJson: ['/projectpilot/report'],
          },
        ]),
      },
      requirement: { findMany: vi.fn(async () => []) },
      businessRule: { findMany: vi.fn(async () => []) },
      knowledgeNode: {
        findMany: vi.fn(async () => [
          {
            id: 'kn_retired',
            nodeType: 'API_ENDPOINT',
            key: 'GET:/company-api/finops/forecast/scenarios',
            label: 'GET /company-api/finops/forecast/scenarios',
            filePath: 'docs/spec.md',
            propertiesJson: { httpMethod: 'GET', path: '/company-api/finops/forecast/scenarios' },
          },
          {
            id: 'kn_live',
            nodeType: 'API_ENDPOINT',
            key: 'GET:/company-api/finops/report/overview',
            label: 'GET /company-api/finops/report/overview',
            filePath: 'fs-backend/ReportController.java',
            propertiesJson: {
              httpMethod: 'GET',
              path: '/company-api/finops/report/overview',
              controller: 'ReportController',
              hasPathParams: false,
            },
          },
        ]),
      },
      stateMachine: { findMany: vi.fn(async () => []) },
      testScenario: { create: vi.fn(async () => ({ id: 'sc_1' })) },
      testCase: {
        findUnique: vi.fn(async () => null),
        create: vi.fn(async ({ data }: { data: { code: string } }) => ({ id: `tc_${data.code}` })),
      },
      testAssertion: { upsert: vi.fn(async () => ({})) },
    } as unknown as PrismaClient;

    const engine = new TestGenerationEngine(mockDb);
    const summary = await engine.generateForProject({
      projectId: 'proj_finops',
      targetProfile: FINOPS_TEST_PROFILE,
      strategies: ['EQUIVALENCE'],
      persist: true,
    });

    const eqCase = summary.generatedCases[0];
    expect(eqCase.dsl.steps[0].action).toBe('actor.login');
    expect(eqCase.dsl.steps[0].actor).toBe('exec_chen');
    expect(eqCase.dsl.steps[1].action).toBe('api.get');
    expect(eqCase.dsl.steps[1].actor).toBe('exec_chen');
    expect(eqCase.dsl.steps[1].params?.path).toBe('/company-api/finops/report/overview');
  });

  it('generateForBlindSpots synthesizes targeted authenticated cases for uncovered APIs, UI routes, permissions, and rules', async () => {
    const engine = new TestGenerationEngine();
    const res = await engine.generateForBlindSpots({
      projectId: 'proj_bs',
      targetProfile: FINOPS_TEST_PROFILE,
      persist: false,
      blindSpots: [
        {
          dimension: 'api',
          entityType: 'API_ENDPOINT',
          title: 'GET /company-api/finops/portfolio/projects',
        },
        {
          dimension: 'api',
          entityType: 'API_ENDPOINT',
          title: 'GET /company-api/finops/projects/{projectId}', // parameterized -> skipped cleanly
        },
        {
          dimension: 'page',
          entityType: 'ROUTE',
          title: '/projectpilot/cost-disputes',
        },
        {
          dimension: 'permission',
          entityType: 'PERMISSION',
          title: 'finops:rate:view_raw',
        },
        {
          dimension: 'rule',
          entityType: 'BUSINESS_RULE',
          title: 'CAL-2026-V1',
        },
      ],
    });

    expect(res.generatedCount).toBe(4);
    expect(res.skippedBlindSpots).toHaveLength(1);
    expect(res.testCases.every((tc) => /^[a-f0-9]{64}$/.test(tc.frozenExpectationHash))).toBe(true);

    const apiTc = res.testCases.find((tc) => tc.name.includes('portfolio/projects'))!;
    expect(apiTc.dsl.steps[0].action).toBe('actor.login');
    expect(apiTc.dsl.steps[1].params?.path).toBe('/company-api/finops/portfolio/projects');

    const uiTc = res.testCases.find((tc) => tc.name.includes('/projectpilot/cost-disputes'))!;
    expect(uiTc.dsl.steps[0].action).toBe('browser.goto');
    expect(uiTc.dsl.steps[0].params?.url).toBe('http://127.0.0.1:5174/#/projectpilot/cost-disputes');

    const permTc = res.testCases.find((tc) => tc.name.includes('finops:rate:view_raw'))!;
    expect(permTc.strategy).toBe('SECURITY_ABUSE');
    expect(permTc.dsl.steps[0].action).toBe('actor.login');

    const ruleTc = res.testCases.find((tc) => tc.name.includes('CAL-2026-V1'))!;
    expect(ruleTc.dsl.rules).toContain('CAL-2026-V1');
  });

  it('prefers target gateway prefix GET endpoints and avoids unmounted bare /health when TargetProfile configures a different healthPath', async () => {
    const profileWithAiService: TargetProfile = {
      ...FINOPS_TEST_PROFILE,
      endpoints: [
        ...FINOPS_TEST_PROFILE.endpoints,
        {
          id: 'ai-api',
          name: 'Data-Agent AI API',
          kind: 'api',
          baseUrl: 'http://127.0.0.1:3002',
          healthPath: '/data-agent-api/health',
          timeoutMs: 20000,
        },
      ],
    };

    const hints = deriveTargetApiRoutingHints(profileWithAiService);
    expect(hints.preferredPrefixes).toContain('/company-api/');
    expect(hints.configuredHealthPath).toBe('/actuator/health');
    expect(hints.otherServicePrefixes).toContain('/data-agent-api/');

    const ranked = selectLiveGetEndpoints(
      [
        // Unmounted NestJS AI server controller routes (404 on :9000 FinOps gateway!)
        { rawPath: '/health', httpMethod: 'GET', nodeType: 'API_ENDPOINT', isActualController: true },
        { rawPath: '/health/live', httpMethod: 'GET', nodeType: 'API_ENDPOINT', isActualController: true },
        { rawPath: '/usage/summary', httpMethod: 'GET', nodeType: 'API_ENDPOINT', isActualController: true },
        // Binary download / template endpoints (should be excluded from JSON REST probes)
        { rawPath: '/company-api/finops/contract-info/export', httpMethod: 'GET', nodeType: 'API_ENDPOINT', isActualController: true },
        { rawPath: '/company-api/finops/contract-info/template', httpMethod: 'GET', nodeType: 'API_ENDPOINT', isActualController: true },
        // Internal service-to-service route
        { rawPath: '/service-api/finops-caliber/active-manifest', httpMethod: 'GET', nodeType: 'API_ENDPOINT', isActualController: true },
        // Real FinOps gateway GET endpoints
        { rawPath: '/company-api/finops/audit/summary', httpMethod: 'GET', nodeType: 'API_ENDPOINT', isActualController: true },
        { rawPath: '/company-api/finops/project-info/list', httpMethod: 'GET', nodeType: 'API_ENDPOINT', isActualController: true },
      ],
      '/actuator/health',
      { targetProfile: profileWithAiService }
    );

    expect(ranked[0]).toBe('/company-api/finops/audit/summary');
    expect(ranked[1]).toBe('/company-api/finops/project-info/list');
    expect(ranked).not.toContain('/company-api/finops/contract-info/export');
    expect(ranked).not.toContain('/company-api/finops/contract-info/template');
    expect(ranked.indexOf('/company-api/finops/audit/summary')).toBeLessThan(ranked.indexOf('/health'));

    // Verify end-to-end TC_EQUIVALENCE selects /company-api/finops/audit/summary instead of /health
    const mockDb = {
      feature: { findMany: vi.fn(async () => []) },
      requirement: { findMany: vi.fn(async () => []) },
      businessRule: { findMany: vi.fn(async () => []) },
      knowledgeNode: {
        findMany: vi.fn(async () => [
          {
            id: 'kn_nestjs_health',
            nodeType: 'API_ENDPOINT',
            key: 'GET:/health',
            label: 'GET /health',
            filePath: 'apps/api/src/modules/health/health.controller.ts',
            propertiesJson: { httpMethod: 'GET', path: '/health', controller: 'HealthController', hasPathParams: false },
          },
          {
            id: 'kn_finops_audit',
            nodeType: 'API_ENDPOINT',
            key: 'GET:/company-api/finops/audit/summary',
            label: 'GET /company-api/finops/audit/summary',
            filePath: 'fs-backend/AuditSummaryController.java',
            propertiesJson: {
              httpMethod: 'GET',
              path: '/company-api/finops/audit/summary',
              controller: 'AuditSummaryController',
              hasPathParams: false,
            },
          },
        ]),
      },
      stateMachine: { findMany: vi.fn(async () => []) },
      testScenario: { create: vi.fn(async () => ({ id: 'sc_2' })) },
      testCase: {
        findUnique: vi.fn(async () => null),
        create: vi.fn(async ({ data }: { data: { code: string } }) => ({ id: `tc_${data.code}` })),
      },
      testAssertion: { upsert: vi.fn(async () => ({})) },
    } as unknown as PrismaClient;

    const engine = new TestGenerationEngine(mockDb);
    const summary = await engine.generateForProject({
      projectId: 'proj_finops_live',
      targetProfile: profileWithAiService,
      strategies: ['EQUIVALENCE'],
      persist: true,
    });

    const eqCase = summary.generatedCases[0];
    expect(eqCase.dsl.steps[0].action).toBe('actor.login');
    expect(eqCase.dsl.steps[1].params?.path).toBe('/company-api/finops/audit/summary');
  });

  it('loadActivePreventionPatterns embeds active MANUAL/LEARNED patterns into generated test tags and metadata', async () => {
    const mockDb = {
      feature: { findMany: vi.fn(async () => []) },
      requirement: { findMany: vi.fn(async () => []) },
      businessRule: { findMany: vi.fn(async () => []) },
      knowledgeNode: { findMany: vi.fn(async () => []) },
      stateMachine: { findMany: vi.fn(async () => []) },
      defectPattern: {
        findMany: vi.fn(async () => [
          {
            id: 'pat_manual_1',
            signature: 'PAT_MANUAL_CONTRACT_DUP',
            name: '合同跨部门重复编号防复发',
            category: 'DATA_INTEGRITY',
            source: 'MANUAL',
            preventionRule: '唯一索引仅以 (company_id, contract_no) 约束',
            rootCauseTemplate: '联合索引误含 dept_id',
            occurrenceCount: 2,
          },
        ]),
      },
      testScenario: { create: vi.fn(async () => ({ id: 'sc_prev' })) },
      testCase: {
        findUnique: vi.fn(async () => null),
        create: vi.fn(async ({ data }: { data: { code: string } }) => ({ id: `tc_${data.code}` })),
      },
      testAssertion: { upsert: vi.fn(async () => ({})) },
    } as unknown as PrismaClient;

    const patterns = await loadActivePreventionPatterns('proj_prev', mockDb);
    expect(patterns).toHaveLength(1);
    expect(patterns[0].signature).toBe('PAT_MANUAL_CONTRACT_DUP');

    const engine = new TestGenerationEngine(mockDb);
    const summary = await engine.generateForProject({
      projectId: 'proj_prev',
      strategies: ['EQUIVALENCE'],
      persist: true,
    });
    const genCase = summary.generatedCases[0];
    expect(genCase.dsl.tags).toContain('prevention:PAT_MANUAL_CONTRACT_DUP');
    expect(genCase.dsl.metadata?.activePreventionPatterns).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          signature: 'PAT_MANUAL_CONTRACT_DUP',
          source: 'MANUAL',
        }),
      ])
    );

    const bsRes = await engine.generateForBlindSpots({
      projectId: 'proj_prev',
      persist: true,
      blindSpots: [
        {
          dimension: 'api',
          entityType: 'API_ENDPOINT',
          title: 'GET /company-api/finops/contract-info/list',
        },
      ],
    });
    expect(bsRes.testCases[0].dsl.tags).toContain('prevention:PAT_MANUAL_CONTRACT_DUP');
  });
});

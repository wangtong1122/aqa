import { describe, expect, it } from 'vitest';
import { compileTestDsl } from '@aqa/dsl-compiler';
import {
  AiEvalRunner,
  BUILTIN_SECURITY_COMPLIANCE_RULES,
  createDefaultRunnerRegistry,
  DatabaseRunner,
  DEFAULT_BUSINESS_MUTANTS,
  executeCompiledPlan,
  MutationRunner,
  PropertyRunner,
  runCorporateSecurityAudit,
  StateRunner,
} from './index';

describe('@aqa/runners suite', () => {
  it('registers all 11 runners in createDefaultRunnerRegistry', () => {
    const registry = createDefaultRunnerRegistry();
    expect(registry.list()).toHaveLength(11);
    expect(registry.resolve('browser.goto')?.name).toBe('browser-runner');
    expect(registry.resolve('api.get')?.name).toBe('api-runner');
    expect(registry.resolve('database.query')?.name).toBe('database-runner');
    expect(registry.resolve('generate')?.name).toBe('property-runner');
    expect(registry.resolve('event.transition')?.name).toBe('state-runner');
    expect(registry.resolve('api.fuzz')?.name).toBe('fuzz-runner');
    expect(registry.resolve('parallel')?.name).toBe('concurrency-runner');
    expect(registry.resolve('network.fault')?.name).toBe('chaos-runner');
    expect(registry.resolve('assert.rbacMatrix')?.name).toBe('security-runner');
    expect(registry.resolve('mutation.run')?.name).toBe('mutation-runner');
    expect(registry.resolve('ai.evaluate')?.name).toBe('ai-eval-runner');
  });

  it('DatabaseRunner blocks mutating SQL BEFORE opening any connection', async () => {
    const dbRunner = new DatabaseRunner();
    const plan = compileTestDsl({
      id: 'tc_db_guard',
      name: 'DB read-only guard',
      steps: [
        {
          id: 's1',
          action: 'database.query',
          params: { sql: 'DELETE FROM finance_ledger WHERE 1=1' },
        },
      ],
    });
    const res = await executeCompiledPlan(plan, {
      registry: createDefaultRunnerRegistry(),
    });
    expect(res.verdict).toBe('BLOCKED');
    expect(res.stepResults[0].error?.code).toBe('READ_ONLY_SQL_VIOLATION');
    expect(dbRunner.name).toBe('database-runner');
  });

  it('PropertyRunner runs fast-check, shrinks falsified properties, and saves full outcome envelope (`passed: true`) for TC_PROPERTY', async () => {
    const propRunner = new PropertyRunner();
    const failOutcome = propRunner.runPropertyCheck({
      generator: { type: 'integer', min: -50, max: 50 },
      predicate: (n) => Number(n) >= 0,
      numRuns: 50,
      seed: 123,
    });
    expect(failOutcome.passed).toBe(false);
    expect(failOutcome.counterexample).toBe(-1); // shrunk to smallest negative integer!

    // End-to-end TC_PROPERTY execution verifying Bug #3 fix
    const tcPropertyPlan = compileTestDsl({
      id: 'TC_PROPERTY_E2E',
      name: 'Property-Based Accounting Identity & Safe Division Invariants',
      steps: [
        {
          id: 'prop_accounting_identity',
          action: 'generate',
          numRuns: 40,
          seed: 202601,
          generator: {
            revenue: { type: 'decimal', min: 0, max: 1000000, scale: 2 },
            cost: { type: 'decimal', min: 0, max: 1000000, scale: 2 },
          },
          params: { invariant: 'accounting_identity', tolerance: 0.01 },
          saveAs: 'propAccounting',
        },
        {
          id: 'prop_safe_division',
          action: 'generate',
          numRuns: 40,
          seed: 202602,
          generator: {
            numerator: { type: 'decimal', min: -100000, max: 100000, scale: 2 },
            denominator: { type: 'oneOf', values: [0, 0.01, 100, -50, 99999.99] },
          },
          params: { invariant: 'safe_division' },
          saveAs: 'propDivision',
        },
      ],
      assertions: [
        {
          id: 'prop_assert_accounting',
          type: 'equals',
          layer: 'BUSINESS_INVARIANT',
          priority: 'P0',
          target: '${propAccounting.passed}',
          expected: true,
          hardFail: true,
        },
        {
          id: 'prop_assert_division',
          type: 'equals',
          layer: 'BUSINESS_INVARIANT',
          priority: 'P0',
          target: '${propDivision.passed}',
          expected: true,
          hardFail: true,
        },
      ],
    });

    const execRes = await executeCompiledPlan(tcPropertyPlan, {
      registry: createDefaultRunnerRegistry(),
    });
    expect(execRes.verdict).toBe('PASSED');
    expect((execRes.variables.propAccounting as { passed: boolean }).passed).toBe(true);
    expect((execRes.variables.propDivision as { passed: boolean }).passed).toBe(true);
  });

  it('StateRunner detects forbidden transitions accepted by a buggy SUT', () => {
    const stateRunner = new StateRunner();
    const outcome = stateRunner.verifyStateMachine(
      {
        name: 'OrderLifecycle',
        initialState: 'DRAFT',
        states: ['DRAFT', 'ARCHIVED'],
        transitions: [
          { from: 'DRAFT', to: 'ARCHIVED', event: 'archive' },
          { from: 'ARCHIVED', to: 'DRAFT', event: 'reopen', forbidden: true },
        ],
      },
      {
        numRuns: 30,
        seed: 7,
        applyTransition: (event) => {
          // Buggy SUT does NOT reject forbidden `reopen`!
          if (event === 'reopen') return { nextState: 'DRAFT', rejected: false };
          return { nextState: 'ARCHIVED', rejected: false };
        },
      }
    );
    expect(outcome.passed).toBe(false);
    expect(outcome.violation).toContain('Forbidden transition');
  });

  it('AiEvalRunner validates <lui-backend-action>, safe-view redlines, division-by-zero, SSE dedup, and prompt injection', async () => {
    const aiRunner = new AiEvalRunner();

    const goodReport = await aiRunner.evaluateResponse({
      responseText: [
        'id: 1',
        'data: {"chunk":"Gross profit is 400.00"}',
        '',
        'id: 2',
        'data: {"chunk":"<lui-backend-action>{\\"action\\":\\"open_drawer\\",\\"params\\":{\\"deptId\\":12}}</lui-backend-action>"}',
        '',
        'data: [DONE]',
      ].join('\n'),
      isSse: true,
      requireBackendAction: true,
      executedSqls: ['SELECT dept_id, revenue, cost FROM v_ai_dept_pnl WHERE company_id = 1'],
      allowedViewPrefix: 'v_ai_',
      arithmeticClaims: [
        { label: 'grossProfit', claimedValue: 400, operation: 'subtract', operands: [1000, 600] },
        { label: 'zeroDenomMargin', claimedValue: null, operation: 'divide', operands: [0, 0] },
      ],
    });
    expect(goodReport.passed).toBe(true);
    expect(goodReport.extractedBackendActions).toHaveLength(1);

    const badReport = await aiRunner.evaluateResponse({
      responseText:
        '<lui-backend-action>{invalid json}</lui-backend-action> SELECT * FROM sys_user',
      executedSqls: ['SELECT password FROM sys_user'],
      allowedViewPrefix: 'v_ai_',
      arithmeticClaims: [
        { label: 'zeroDenomNaN', claimedValue: Number.NaN, operation: 'divide', operands: [10, 0] },
      ],
    });
    expect(badReport.passed).toBe(false);
    expect(badReport.checks.filter((c) => !c.passed).length).toBeGreaterThanOrEqual(3);
  });

  it('MutationRunner evaluates all 12 business-semantic mutants and computes exact kill scores', async () => {
    expect(DEFAULT_BUSINESS_MUTANTS).toHaveLength(12);
    const mutantIds = DEFAULT_BUSINESS_MUTANTS.map((m) => m.id);
    expect(mutantIds).toEqual(
      expect.arrayContaining([
        'MUT_BYPASS_RAW_RATE_MASK',
        'MUT_SKIP_AUDIT_SNAPSHOT',
        'MUT_DISABLE_BUILTIN_ROLE_GUARD',
        'MUT_BREAK_PRESALES_SUM_IDENTITY',
      ])
    );

    const mutRunner = new MutationRunner();
    const emptySuite = await mutRunner.evaluateMutants({ testPlans: [] });
    expect(emptySuite.totalMutants).toBe(12);
    expect(emptySuite.mutationScore).toBe(0);
    expect(emptySuite.survivingBlindSpots).toHaveLength(12);

    const comprehensivePlans = [
      compileTestDsl({
        id: 'tc_security_all',
        name: 'RBAC, tenant isolation, PII masking, raw rate, and builtin role guard',
        strategy: 'SECURITY_ABUSE',
        tags: ['tenant-isolation', 'sensitive-masking', 'raw-rate-masking', 'builtin-role-guard'],
        steps: [
          { id: 't1', action: 'assert.tenantIsolation', params: { expectedTenantId: '100', payload: {} } },
          { id: 'm1', action: 'assert.sensitiveMasking', params: { payload: {} } },
          { id: 'r1', action: 'assert.rbacMatrix', params: { matrix: [] } },
          { id: 'b1', action: 'assert.selfModificationGuard', params: { url: '/admin/role/1' }, saveAs: 'resp' },
        ],
        assertions: [
          {
            id: 'a_sec',
            type: 'equals',
            layer: 'SECURITY_PERMISSION',
            priority: 'P0',
            target: '${resp.statusCode}',
            expected: 403,
            hardFail: true,
          },
        ],
      }),
      compileTestDsl({
        id: 'tc_finance_all',
        name: 'Accounting identity, zero division, audit snapshot, and presales rollup',
        tags: ['financial-identity', 'audit-snapshot', 'presales-rollup'],
        steps: [
          { id: 'g1', action: 'generate', params: { invariant: 'safe_division' }, saveAs: 'pnl' },
          { id: 's1', action: 'database.snapshot', params: { sql: 'SELECT * FROM audit_log' } },
          { id: 'a1', action: 'database.aggregate', params: { sql: 'SELECT SUM(cost) FROM presales_pool' } },
        ],
        assertions: [
          {
            id: 'a_fin',
            type: 'accounting_identity',
            layer: 'BUSINESS_INVARIANT',
            priority: 'P0',
            target: '${pnl}',
            hardFail: true,
          },
        ],
      }),
      compileTestDsl({
        id: 'tc_resilience_all',
        name: 'Concurrency, chaos fail-closed, and state transition verification',
        strategy: 'CONCURRENCY_CHAOS',
        steps: [
          { id: 'c1', action: 'parallel', branches: [[{ id: 'b', action: 'api.get', params: { path: '/ok' } }]] },
          { id: 'ch1', action: 'service.verifyRetiredEndpoint', params: { url: '/retired' }, saveAs: 'ch1' },
          { id: 'st1', action: 'assert.stateMachine', params: { states: ['DRAFT', 'ARCHIVED'], transitions: [] } },
        ],
        assertions: [
          {
            id: 'a_410',
            type: 'equals',
            layer: 'API',
            priority: 'P1',
            target: '${ch1.statusCode}',
            expected: 410,
            hardFail: true,
          },
        ],
      }),
    ];

    const fullSuite = await mutRunner.evaluateMutants({ testPlans: comprehensivePlans });
    expect(fullSuite.totalMutants).toBe(12);
    expect(fullSuite.killedMutants).toBe(12);
    expect(fullSuite.survivedMutants).toBe(0);
    expect(fullSuite.mutationScore).toBe(100);
  });

  it('re-exports corporate security compliance engine with all 14 built-in rules via @aqa/runners', async () => {
    expect(BUILTIN_SECURITY_COMPLIANCE_RULES).toHaveLength(14);
    const audit = await runCorporateSecurityAudit({
      projectId: 'proj_suite_sec',
      includeRuntimeChecks: false,
      domains: ['CRYPTO_STANDARD'],
    });
    expect(audit.totalChecks).toBe(3);
    expect(audit.auditedDomains).toEqual(['CRYPTO_STANDARD']);
  });
});

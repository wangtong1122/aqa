import { createHash } from 'node:crypto';
import { describe, expect, it } from 'vitest';
import type { PlanExecutionResult } from '@aqa/runner-sdk';
import type { TestAssertionSpec } from '@aqa/test-dsl';
import {
  FrozenExpectationViolationError,
  TestOracleEngine,
  verifyAccountingIdentity,
  verifyMetamorphicRelation,
  verifySetIsolation,
  type OraclePlanInput,
} from './index';

function canonicalize(value: unknown): string {
  if (value === null || typeof value !== 'object') {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return `[${value.map((item) => canonicalize(item)).join(',')}]`;
  }
  const rec = value as Record<string, unknown>;
  const keys = Object.keys(rec)
    .filter((k) => rec[k] !== undefined)
    .sort();
  return `{${keys.map((k) => `${JSON.stringify(k)}:${canonicalize(rec[k])}`).join(',')}}`;
}

function makeCompiledPlan(
  id: string,
  assertions: TestAssertionSpec[],
  requirements: string[] = [],
  rules: string[] = []
): OraclePlanInput {
  const normalizedAssertions = [...assertions]
    .map((a) => ({
      id: a.id,
      type: a.type,
      layer: a.layer,
      priority: a.priority,
      target: a.target,
      expected: a.expected ?? null,
      hardFail: a.hardFail ?? true,
      ...(a.ruleId !== undefined ? { ruleId: a.ruleId } : {}),
      ...(a.requirementId !== undefined ? { requirementId: a.requirementId } : {}),
      ...(a.config !== undefined ? { config: a.config } : {}),
    }))
    .sort((a, b) => a.id.localeCompare(b.id));

  const payload = {
    assertions: normalizedAssertions,
    requirements: Array.from(new Set(requirements)).sort(),
    rules: Array.from(new Set(rules)).sort(),
  };
  const frozenExpectationHash = createHash('sha256')
    .update(canonicalize(payload), 'utf8')
    .digest('hex');

  return {
    planId: `plan_${id}`,
    dslId: id,
    frozenExpectationHash,
    frozenExpectations: {
      assertions,
      requirements,
      rules,
    },
    assertions,
    requirements,
    rules,
  };
}

function makeBaseExecResult(
  overrides: Partial<PlanExecutionResult> = {}
): PlanExecutionResult {
  const now = new Date().toISOString();
  return {
    planId: 'plan_1',
    verdict: 'PASSED',
    startedAt: now,
    finishedAt: now,
    durationMs: 12,
    stepResults: [
      {
        stepId: 's1',
        action: 'api.get',
        runner: 'api-runner',
        verdict: 'PASSED',
        startedAt: now,
        finishedAt: now,
        durationMs: 10,
      },
    ],
    cleanupResults: [],
    evidence: [],
    variables: {},
    ...overrides,
  };
}

describe('@aqa/engine-oracle', () => {
  const oracle = new TestOracleEngine();

  it('rejects tampered assertions with FrozenExpectationViolationError', async () => {
    const plan = makeCompiledPlan('tc_oracle_tamper', [
      {
        id: 'a1',
        type: 'equals',
        layer: 'API',
        priority: 'P0',
        target: '${resp.statusCode}',
        expected: 200,
        hardFail: true,
      },
    ]);

    const mutatedAssertions = plan.assertions.map((a) => ({
      ...a,
      expected: 500, // tampered!
    }));

    await expect(
      oracle.evaluate({
        compiledPlan: plan,
        assertions: mutatedAssertions,
        executionResult: makeBaseExecResult({ variables: { resp: { statusCode: 500 } } }),
        persist: false,
      })
    ).rejects.toThrow(FrozenExpectationViolationError);
  });

  it('returns INCONCLUSIVE when expected oracle data is missing rather than defaulting to PASSED', async () => {
    const plan = makeCompiledPlan('tc_oracle_inconclusive', [
      {
        id: 'a_cache',
        type: 'equals',
        layer: 'EVENT_CACHE',
        priority: 'P1',
        target: '${metrics.cacheHit}',
        expected: true,
        hardFail: true,
      },
    ]);

    const result = await oracle.evaluate({
      compiledPlan: plan,
      executionResult: makeBaseExecResult({ variables: { metrics: {} } }),
      persist: false,
    });

    expect(result.frozenHashVerified).toBe(true);
    expect(result.verdict).toBe('INCONCLUSIVE');
    expect(result.inconclusiveCount).toBe(1);
    expect(result.passedCount).toBe(0);
    expect(result.flakyStepIds).toEqual([]);
  });

  it('evaluates assertions in strict P0 -> P1 -> P2 order and records flakyStepIds on FLAKY retries', async () => {
    const plan = makeCompiledPlan('tc_oracle_priority', [
      {
        id: 'p2_check',
        type: 'equals',
        layer: 'UI',
        priority: 'P2',
        target: '${pnl.title}',
        expected: 'PnL',
        hardFail: true,
      },
      {
        id: 'p0_identity',
        type: 'accounting_identity',
        layer: 'BUSINESS_INVARIANT',
        priority: 'P0',
        target: '${pnl}',
        hardFail: true,
      },
      {
        id: 'p1_status',
        type: 'equals',
        layer: 'API',
        priority: 'P1',
        target: '${pnl.statusCode}',
        expected: 200,
        hardFail: true,
      },
    ]);

    const passingVars = {
      pnl: { title: 'PnL', statusCode: 200, revenue: 1000, cost: 650, grossProfit: 350 },
    };

    const passRes = await oracle.evaluate({
      compiledPlan: plan,
      executionResult: makeBaseExecResult({ variables: passingVars }),
      persist: false,
    });
    expect(passRes.verdict).toBe('PASSED');
    expect(passRes.flakyStepIds).toEqual([]);
    expect(passRes.assertionResults.map((a) => a.priority)).toEqual(['P0', 'P1', 'P2']);

    const flakyRes = await oracle.evaluate({
      compiledPlan: plan,
      executionResult: makeBaseExecResult({
        variables: passingVars,
        stepResults: [
          {
            stepId: 'flaky_step_1',
            action: 'api.get',
            runner: 'api-runner',
            verdict: 'PASSED',
            startedAt: new Date().toISOString(),
            finishedAt: new Date().toISOString(),
            durationMs: 15,
            retriesUsed: 1,
          },
        ],
      }),
      persist: false,
    });
    expect(flakyRes.verdict).toBe('FLAKY');
    expect(flakyRes.flakyStepIds).toEqual(['flaky_step_1']);

    const failRes = await oracle.evaluate({
      compiledPlan: plan,
      executionResult: makeBaseExecResult({
        variables: {
          pnl: { title: 'PnL', statusCode: 200, revenue: 1000, cost: 650, grossProfit: 999 },
        },
      }),
      persist: false,
    });
    expect(failRes.verdict).toBe('FAILED');
    expect(failRes.p0FailedCount).toBe(1);

    const infraRes = await oracle.evaluate({
      compiledPlan: plan,
      executionResult: makeBaseExecResult({ verdict: 'INFRA_ERROR', variables: passingVars }),
      persist: false,
    });
    expect(infraRes.verdict).toBe('INFRA_ERROR');

    const blockedRes = await oracle.evaluate({
      compiledPlan: plan,
      executionResult: makeBaseExecResult({ verdict: 'BLOCKED', variables: passingVars }),
      persist: false,
    });
    expect(blockedRes.verdict).toBe('BLOCKED');
  });

  it('evaluates TC_PROPERTY PropertyRunner outcome variables to PASSED (not INCONCLUSIVE)', async () => {
    const plan = makeCompiledPlan('TC_PROPERTY_VERIFICATION', [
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
    ]);

    const res = await oracle.evaluate({
      compiledPlan: plan,
      executionResult: makeBaseExecResult({
        variables: {
          propAccounting: { passed: true, numRuns: 40, numShrinks: 0, seed: 202601 },
          propDivision: { passed: true, numRuns: 40, numShrinks: 0, seed: 202602 },
        },
      }),
      persist: false,
    });

    expect(res.verdict).toBe('PASSED');
    expect(res.passedCount).toBe(2);
    expect(res.inconclusiveCount).toBe(0);
    expect(res.failedCount).toBe(0);
  });

  it('verifies deterministic accounting identity, set isolation, and metamorphic calculators', () => {
    expect(verifyAccountingIdentity({ a: 100.5, b: 40.2, c: 60.3 }).passed).toBe(true);
    expect(verifyAccountingIdentity({ a: 100.5, b: 40.2, c: 61.0 }).passed).toBe(false);
    expect(verifyAccountingIdentity({ a: 100.5, b: undefined, c: 60.3 }).inconclusive).toBe(true);

    expect(
      verifySetIsolation({
        actorSet: ['t1_a', 't1_b'],
        referenceSet: ['t2_a', 't2_b'],
        mode: 'disjoint',
      }).passed
    ).toBe(true);
    expect(
      verifySetIsolation({
        actorSet: ['t1_a', 't2_a'],
        referenceSet: ['t2_a', 't2_b'],
        mode: 'disjoint',
      }).passed
    ).toBe(false);

    expect(
      verifyMetamorphicRelation({
        baseline: 100,
        transformed: 42,
        relation: 'subset_count_lte',
      }).passed
    ).toBe(true);
  });
});

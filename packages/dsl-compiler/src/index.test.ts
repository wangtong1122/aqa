import { describe, expect, it } from 'vitest';
import type { TestAssertionSpec } from '@aqa/test-dsl';
import {
  DslCompileError,
  compileTestDsl,
  computeFrozenExpectationHash,
  extractTemplateVariables,
  verifyFrozenExpectations,
} from './index';

const VALID_DSL_YAML = `
id: tc-order-create-01
version: "1.0"
name: Create order and verify database persistence
priority: P0
strategy: WORKFLOW_JOURNEY
requirements:
  - REQ-ORD-01
  - REQ-ORD-02
rules:
  - RULE-ORD-POSITIVE-AMOUNT
actors:
  - id: buyer
    role: CUSTOMER
    tenantId: t1
fixtures:
  - id: cart
    type: shopping_cart
    data:
      total: 420
variables:
  currency: USD
steps:
  - id: login
    action: actor.login
    actor: buyer
    saveAs: session
  - id: submit_order
    action: api.post
    actor: buyer
    params:
      url: "https://staging.example.com/api/orders"
      headers:
        Authorization: "Bearer \${session.token}"
      body:
        amount: "\${fixture.cart.total}"
        currency: "\${currency}"
    saveAs: orderResp
    extract:
      orderId: "$.body.id"
  - id: check_db
    action: database.query
    params:
      sql: "SELECT status, amount FROM orders WHERE id = '\${orderId}'"
    saveAs: dbRow
assertions:
  - id: a-status
    type: equals
    layer: API
    priority: P0
    target: "\${orderResp.status}"
    expected: 201
    requirementId: REQ-ORD-01
  - id: a-amount
    type: equals
    layer: DATABASE
    priority: P0
    target: "\${dbRow.amount}"
    expected: 420
    ruleId: RULE-ORD-POSITIVE-AMOUNT
cleanup:
  - id: logout
    action: actor.logout
    actor: buyer
`;

describe('@aqa/dsl-compiler', () => {
  it('compiles a valid DSL into a CompiledExecutionPlan with deterministic frozenExpectationHash', () => {
    const planA = compileTestDsl(VALID_DSL_YAML, {
      policy: {
        readOnlyEnvironment: true,
        allowedHosts: ['staging.example.com'],
        requireAssertionsForP0: true,
      },
    });
    const planB = compileTestDsl(VALID_DSL_YAML);

    expect(planA.frozenExpectationHash).toMatch(/^[a-f0-9]{64}$/);
    expect(planA.frozenExpectationHash).toBe(planB.frozenExpectationHash);
    expect(planA.requiredRunners).toContain('api-runner');
    expect(planA.requiredRunners).toContain('database-runner');
    expect(planA.estimatedStepCount).toBe(4);
    expect(Object.isFrozen(planA.frozenExpectations)).toBe(true);
    expect(extractTemplateVariables({ a: '${foo.bar}', b: ['x-${baz[0].id}'] })).toEqual([
      'foo.bar',
      'baz[0].id',
    ]);
  });

  it('catches unbound variables and use-before-define violations', () => {
    const useBeforeDefine = `
id: tc-order-bad-var
name: Bad variable order
steps:
  - id: s1
    action: api.get
    params:
      url: "https://staging.example.com/orders/\${laterId}"
  - id: s2
    action: api.post
    params:
      url: "https://staging.example.com/orders"
    saveAs: laterId
`;
    try {
      compileTestDsl(useBeforeDefine);
      expect.unreachable('Should have thrown DslCompileError');
    } catch (err) {
      expect(err).toBeInstanceOf(DslCompileError);
      const compileErr = err as DslCompileError;
      expect(compileErr.diagnostics.some((d) => d.code === 'USE_BEFORE_DEFINE')).toBe(true);
    }

    const unbound = `
id: tc-unbound
name: Unbound variable
steps:
  - id: s1
    action: api.get
    params:
      url: "https://staging.example.com/\${doesNotExist}"
`;
    try {
      compileTestDsl(unbound);
      expect.unreachable('Should have thrown DslCompileError');
    } catch (err) {
      expect(err).toBeInstanceOf(DslCompileError);
      expect((err as DslCompileError).diagnostics[0].code).toBe('UNBOUND_VARIABLE');
    }
  });

  it('enforces read-only DB policy, host allowlist, chaos policy, and resource budgets', () => {
    const mutatingDbDsl = `
id: tc-mutating-db
name: Attempt delete in read-only env
steps:
  - id: s1
    action: database.query
    params:
      sql: "DELETE FROM invoices WHERE id = 1"
`;
    expect(() =>
      compileTestDsl(mutatingDbDsl, { policy: { allowDestructiveDb: false } })
    ).toThrow(/POLICY_MUTATING_DB_FORBIDDEN/);

    const disallowedHostDsl = `
id: tc-external-host
name: Disallowed host
steps:
  - id: s1
    action: api.get
    params:
      url: "https://evil.example.org/steal"
`;
    expect(() =>
      compileTestDsl(disallowedHostDsl, {
        policy: { allowedHosts: ['staging.example.com'] },
      })
    ).toThrow(/POLICY_HOST_NOT_ALLOWED/);

    const budgetExceededDsl = `
id: tc-loop-bomb
name: Exceeds step budget
budget:
  maxSteps: 10
steps:
  - id: r1
    action: repeat
    times: 12
    steps:
      - id: inner
        action: api.get
        params:
          url: "https://staging.example.com/ping"
`;
    expect(() => compileTestDsl(budgetExceededDsl)).toThrow(/BUDGET_EXCEEDED/);
  });

  it('detects any tampering or weakening of frozen expectations via SHA-256 verification', () => {
    const plan = compileTestDsl(VALID_DSL_YAML);

    // Intact (even if assertion array order is shuffled)
    const shuffled = [...plan.frozenExpectations.assertions].reverse();
    const okCheck = verifyFrozenExpectations(plan, shuffled);
    expect(okCheck.valid).toBe(true);
    expect(okCheck.violations).toEqual([]);

    // Tamper 1: weaken expected value
    const weakened: TestAssertionSpec[] = plan.frozenExpectations.assertions.map((a) =>
      a.id === 'a-status' ? { ...a, expected: 500 } : a
    );
    const checkWeakened = verifyFrozenExpectations(plan, weakened);
    expect(checkWeakened.valid).toBe(false);
    expect(checkWeakened.violations.some((v) => v.includes('expected value'))).toBe(true);

    // Tamper 2: drop an assertion
    const dropped = plan.frozenExpectations.assertions.slice(0, 1);
    const checkDropped = verifyFrozenExpectations(plan, dropped);
    expect(checkDropped.valid).toBe(false);
    expect(checkDropped.violations.some((v) => v.includes('was removed'))).toBe(true);

    // Tamper 3: downgrade P0 -> P2
    const downgraded: TestAssertionSpec[] = plan.frozenExpectations.assertions.map((a) =>
      a.id === 'a-amount' ? { ...a, priority: 'P2' } : a
    );
    const checkDowngraded = verifyFrozenExpectations(plan, downgraded);
    expect(checkDowngraded.valid).toBe(false);
    expect(checkDowngraded.violations.some((v) => v.includes('priority changed'))).toBe(true);

    // Tamper 4: drop a business rule
    const checkDroppedRule = verifyFrozenExpectations(
      plan,
      plan.frozenExpectations.assertions,
      { rules: [] }
    );
    expect(checkDroppedRule.valid).toBe(false);
    expect(checkDroppedRule.violations.some((v) => v.includes('Business rule'))).toBe(true);

    // Hash determinism check
    expect(
      computeFrozenExpectationHash({
        assertions: shuffled,
        requirements: ['REQ-ORD-02', 'REQ-ORD-01'],
        rules: ['RULE-ORD-POSITIVE-AMOUNT'],
      })
    ).toBe(plan.frozenExpectationHash);
  });
});

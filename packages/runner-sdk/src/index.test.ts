import { describe, expect, it } from 'vitest';
import { compileTestDsl } from '@aqa/dsl-compiler';
import {
  FrozenExpectationViolationError,
  InMemoryEvidenceCollector,
  RunnerRegistry,
  TemplateInterpolationError,
  createExecutionContext,
  interpolateTemplate,
  matchActionPattern,
  type RunnerAdapter,
} from './index';

describe('@aqa/runner-sdk', () => {
  it('interpolates nested paths, arrays, exact typed placeholders, and built-in tokens', () => {
    const vars = {
      order: { id: 'ord-99', amount: 250, active: true, items: [{ sku: 'SKU-1' }] },
      actor: { admin: { token: 'tok_secret' } },
      env: { apiBaseUrl: 'http://127.0.0.1:9000' },
    };

    const result = interpolateTemplate(
      {
        url: '${env.apiBaseUrl}/orders/${order.id}',
        header: 'Bearer ${actor.admin.token}',
        exactAmount: '${order.amount}',
        exactFlag: '${order.active}',
        firstSku: '${order.items[0].sku}',
        missingKept: '${unknown.field}',
        generatedId: '${uuid}',
      },
      vars
    );

    expect(result.url).toBe('http://127.0.0.1:9000/orders/ord-99');
    expect(result.header).toBe('Bearer tok_secret');
    expect(result.exactAmount).toBe(250);
    expect(result.exactFlag).toBe(true);
    expect(result.firstSku).toBe('SKU-1');
    expect(result.missingKept).toBe('${unknown.field}');
    expect(result.generatedId).toMatch(/^[0-9a-f-]{36}$/i);

    expect(() =>
      interpolateTemplate('${missingVar}', vars, { missingBehavior: 'throw' })
    ).toThrow(TemplateInterpolationError);
  });

  it('enforces frozen expectation integrity via ExecutionContext and throws FrozenExpectationViolationError on tamper', async () => {
    const plan = compileTestDsl(`
id: tc-sdk-check
name: Runner SDK integrity check
priority: P0
requirements: [REQ-1]
rules: [RULE-1]
actors:
  - id: admin
    role: ADMIN
steps:
  - id: s1
    action: api.get
    actor: admin
    params:
      url: "http://127.0.0.1:9000/health"
    saveAs: resp
assertions:
  - id: a1
    type: equals
    layer: API
    priority: P0
    target: "\${resp.status}"
    expected: 200
`);

    const evidence = new InMemoryEvidenceCollector();
    const ctx = createExecutionContext({
      runId: 'run-1',
      projectId: 'proj-1',
      plan,
      evidence,
    });

    ctx.setActor({
      actorId: 'admin',
      role: 'ADMIN',
      token: 'jwt-123',
      headers: { Authorization: 'Bearer jwt-123' },
    });
    expect(ctx.getActor('admin')?.token).toBe('jwt-123');
    expect(ctx.getVar('actor.admin.token')).toBe('jwt-123');

    await ctx.evidence.recordApiTrace('s1', {
      method: 'GET',
      url: 'http://127.0.0.1:9000/health',
      statusCode: 200,
      durationMs: 12,
      timestamp: new Date().toISOString(),
    });
    expect(ctx.evidence.getByStep('s1')).toHaveLength(1);

    // Intact check passes
    expect(() => ctx.assertExpectationsIntact()).not.toThrow();

    // Tampered assertion raises FrozenExpectationViolationError
    const tamperedAssertions = [{ ...plan.assertions[0], expected: 500 }];
    expect(() => ctx.assertExpectationsIntact(tamperedAssertions)).toThrow(
      FrozenExpectationViolationError
    );
  });

  it('matches action patterns and resolves adapters through RunnerRegistry', () => {
    expect(matchActionPattern('api.*', 'api.post')).toBe(true);
    expect(matchActionPattern('api.*', 'browser.click')).toBe(false);
    expect(matchActionPattern('ai.evaluate', 'ai.evaluate')).toBe(true);

    const registry = new RunnerRegistry();
    const mockApiRunner: RunnerAdapter = {
      name: 'api-runner',
      kind: 'api',
      supportedActions: ['api.*'],
      canHandle: (action) => action.startsWith('api.'),
      executeStep: async (step) => ({
        stepId: step.id,
        action: step.action,
        runner: 'api-runner',
        verdict: 'PASSED',
        startedAt: new Date().toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: 1,
      }),
    };
    registry.register(mockApiRunner);
    expect(registry.resolve('api.get')?.name).toBe('api-runner');
    expect(registry.resolve('browser.goto')).toBeUndefined();
  });
});

import { describe, expect, it } from 'vitest';
import {
  DslValidationError,
  TEST_DSL_JSON_SCHEMA,
  flattenTestSteps,
  getActionNamespace,
  getTestDslJsonSchema,
  isValidTestDslAction,
  parseTestDsl,
  safeParseTestDsl,
  serializeTestDslToYaml,
} from './index';

describe('@aqa/test-dsl', () => {
  it('validates all supported action namespaces and special control-flow actions', () => {
    const validActions = [
      'browser.goto',
      'api.post',
      'database.query',
      'fixture.seed',
      'actor.login',
      'network.throttle',
      'service.health',
      'event.waitFor',
      'assert.equals',
      'parallel',
      'repeat',
      'generate',
      'wait.until',
      'ai.evaluate',
    ];
    for (const action of validActions) {
      expect(isValidTestDslAction(action)).toBe(true);
    }
    expect(isValidTestDslAction('shell.exec')).toBe(false);
    expect(isValidTestDslAction('browser.')).toBe(false);
    expect(getActionNamespace('wait.until')).toBe('wait');
    expect(getActionNamespace('ai.evaluate')).toBe('ai');
    expect(getActionNamespace('api.post')).toBe('api');
  });

  it('parses full YAML DSL with all action types, control flow, actors, fixtures, assertions, cleanup, and budget', () => {
    const yaml = `
id: tc-finops-billing-001
version: "1.0"
name: End-to-end invoice reconciliation workflow
priority: P0
strategy: WORKFLOW_JOURNEY
environment:
  name: staging
  baseUrl: http://127.0.0.1:5173
  apiBaseUrl: http://127.0.0.1:9000
budget:
  maxDurationMs: 60000
  maxSteps: 50
  maxRequests: 30
  maxRetries: 1
requirements:
  - REQ-BILL-001
rules:
  - RULE-INV-TOTAL-CONSERVATION
actors:
  - id: finance_admin
    role: ADMIN
    tenantId: tenant-a
fixtures:
  - id: sample_invoice
    type: invoice
    scope: test
    data:
      amount: 1200
steps:
  - id: s1
    action: fixture.seed
    params:
      fixtureId: sample_invoice
  - id: s2
    action: actor.login
    actor: finance_admin
    saveAs: authSession
  - id: s3
    action: browser.goto
    actor: finance_admin
    params:
      url: "\${env.baseUrl}/invoices"
  - id: s4
    action: api.post
    actor: finance_admin
    params:
      path: /api/invoices
      body:
        amount: "\${fixture.sample_invoice.amount}"
    saveAs: createResp
  - id: s5
    action: database.query
    params:
      sql: "SELECT status, amount FROM invoices WHERE id = '\${createResp.body.id}'"
    saveAs: dbRow
  - id: s6
    action: parallel
    maxConcurrency: 2
    branches:
      - - id: s6a
          action: network.intercept
          params:
            pattern: "**/api/invoices/**"
      - - id: s6b
          action: service.health
          params:
            service: billing-api
  - id: s7
    action: repeat
    times: 2
    as: attempt
    steps:
      - id: s7a
        action: event.waitFor
        params:
          topic: invoice.created
          iteration: "\${attempt}"
  - id: s8
    action: generate
    numRuns: 5
    seed: 42
    generator:
      type: integer
      min: 1
      max: 100
    saveAs: genAmount
  - id: s9
    action: wait.until
    condition: "\${dbRow.status} == 'POSTED'"
    timeoutMs: 5000
    pollIntervalMs: 250
  - id: s10
    action: ai.evaluate
    rubric: "Verify invoice summary matches tax breakdown without hallucinations"
    minScore: 0.85
    saveAs: evalResult
  - id: s11
    action: assert.equals
    params:
      actual: "\${createResp.status}"
      expected: 201
assertions:
  - id: assert-api-status
    type: equals
    layer: API
    priority: P0
    target: "\${createResp.status}"
    expected: 201
    requirementId: REQ-BILL-001
  - id: assert-db-amount
    type: equals
    layer: DATABASE
    priority: P0
    target: "\${dbRow.amount}"
    expected: 1200
    ruleId: RULE-INV-TOTAL-CONSERVATION
cleanup:
  - id: c1
    action: fixture.teardown
    params:
      fixtureId: sample_invoice
`;

    const doc = parseTestDsl(yaml);
    expect(doc.id).toBe('tc-finops-billing-001');
    expect(doc.priority).toBe('P0');
    expect(doc.steps).toHaveLength(11);
    expect(doc.assertions).toHaveLength(2);
    expect(doc.cleanup).toHaveLength(1);
    expect(flattenTestSteps(doc.steps)).toHaveLength(14);

    // Round-trip YAML serialization
    const serialized = serializeTestDslToYaml(doc);
    const reparsed = parseTestDsl(serialized);
    expect(reparsed).toEqual(doc);

    // JSON input support
    const fromJson = parseTestDsl(JSON.stringify(doc));
    expect(fromJson).toEqual(doc);
  });

  it('rejects invalid actions and malformed control-flow steps', () => {
    const invalidRes = safeParseTestDsl({
      id: 'bad-1',
      name: 'Invalid action',
      steps: [{ id: 's1', action: 'exec.bash', params: {} }],
    });
    expect(invalidRes.success).toBe(false);
    expect(invalidRes.error).toBeInstanceOf(DslValidationError);

    expect(() =>
      parseTestDsl({
        id: 'bad-2',
        name: 'Missing repeat steps',
        steps: [{ id: 's1', action: 'repeat', times: 3, params: {} }],
      })
    ).toThrow(DslValidationError);
  });

  it('exports a valid JSON Schema copy', () => {
    const schema = getTestDslJsonSchema();
    expect(schema.$schema).toBe(TEST_DSL_JSON_SCHEMA.$schema);
    expect(schema.title).toBe('AQA Unified Test DSL');
    expect(schema).not.toBe(TEST_DSL_JSON_SCHEMA);
  });
});

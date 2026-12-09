import { describe, expect, it } from 'vitest';
import { createSchemathesisToolAdapter } from './index';

describe('@aqa/adapter-schemathesis', () => {
  it('parses OpenAPI YAML and generates compiled Unified Test DSL contracts', () => {
    const spec = `
openapi: 3.0.3
info:
  title: Sample SUT API
  version: "1.0.0"
paths:
  /api/v1/orders:
    get:
      operationId: listOrders
      summary: List tenant orders
      responses:
        "200":
          description: OK
        "401":
          description: Unauthorized
    post:
      operationId: createOrder
      summary: Create order
      responses:
        "201":
          description: Created
        "400":
          description: Bad Request
`;
    const adapter = createSchemathesisToolAdapter();
    const cases = adapter.generateContractDslFromOpenApi(spec);
    expect(cases).toHaveLength(2);
    expect(cases[0].dsl.strategy).toBe('CONTRACT_SCHEMA');
    expect(cases[0].plan.frozenExpectationHash).toMatch(/^[a-f0-9]{64}$/);
    expect(cases[1].dsl.steps[0].action).toBe('api.post');
  });
});

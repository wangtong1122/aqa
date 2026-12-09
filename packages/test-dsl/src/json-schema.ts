import {
  GENERATION_STRATEGIES,
  ORACLE_LAYERS,
  ORACLE_PRIORITIES,
} from '@aqa/shared-types';

/**
 * Draft 2020-12 JSON Schema for the Unified AQA Test IR / DSL.
 *
 * Compatible with Ajv, OpenAPI, CLI validators, and structured LLM tool-calling output.
 * Kept strictly synchronized with {@link TestDslDocumentSchema} (`schema.ts`) so external
 * editors and autonomous generation agents validate against the exact same step grammar,
 * control-flow fields (`parallel`/`repeat`/`generate`/`wait.until`/`ai.evaluate`), and
 * 8-layer oracle assertion structure.
 */
export const TEST_DSL_JSON_SCHEMA = {
  $schema: 'https://json-schema.org/draft/2020-12/schema',
  $id: 'https://aqa.local/schemas/test-dsl.v1.json',
  title: 'AQA Unified Test DSL',
  type: 'object',
  required: ['id', 'name', 'steps'],
  additionalProperties: false,
  properties: {
    id: { type: 'string', minLength: 1 },
    version: { type: 'string', default: '1.0' },
    name: { type: 'string', minLength: 1 },
    description: { type: 'string' },
    tags: { type: 'array', items: { type: 'string' }, default: [] },
    strategy: { type: 'string', enum: [...GENERATION_STRATEGIES] },
    priority: { type: 'string', enum: [...ORACLE_PRIORITIES], default: 'P1' },
    environment: {
      oneOf: [
        { type: 'string', minLength: 1 },
        {
          type: 'object',
          required: ['name'],
          properties: {
            name: { type: 'string', minLength: 1 },
            baseUrl: { type: 'string' },
            apiBaseUrl: { type: 'string' },
            readOnly: { type: 'boolean' },
            headers: { type: 'object', additionalProperties: { type: 'string' } },
            variables: { type: 'object' },
          },
        },
      ],
    },
    budget: {
      type: 'object',
      properties: {
        maxDurationMs: { type: 'integer', minimum: 1 },
        maxSteps: { type: 'integer', minimum: 1 },
        maxRequests: { type: 'integer', minimum: 1 },
        maxRetries: { type: 'integer', minimum: 0 },
        maxConcurrency: { type: 'integer', minimum: 1 },
        maxCostUsd: { type: 'number', minimum: 0 },
      },
    },
    requirements: { type: 'array', items: { type: 'string' }, default: [] },
    rules: { type: 'array', items: { type: 'string' }, default: [] },
    actors: {
      type: 'array',
      items: {
        type: 'object',
        required: ['id', 'role'],
        properties: {
          id: { type: 'string', minLength: 1 },
          role: { type: 'string', minLength: 1 },
          tenantId: { type: 'string' },
          authStrategy: { type: 'string' },
          permissions: { type: 'array', items: { type: 'string' } },
          credentials: { type: 'object' },
        },
      },
    },
    fixtures: {
      type: 'array',
      items: {
        type: 'object',
        required: ['id', 'type'],
        properties: {
          id: { type: 'string', minLength: 1 },
          type: { type: 'string', minLength: 1 },
          source: { type: 'string' },
          scope: { type: 'string', enum: ['test', 'suite', 'run'] },
          data: { type: 'object' },
          cleanup: { type: 'boolean' },
        },
      },
    },
    variables: { type: 'object' },
    steps: {
      type: 'array',
      minItems: 1,
      items: { $ref: '#/$defs/step' },
    },
    assertions: {
      type: 'array',
      items: { $ref: '#/$defs/assertion' },
    },
    cleanup: {
      type: 'array',
      items: { $ref: '#/$defs/step' },
    },
    metadata: { type: 'object' },
  },
  /**
   * Reusable sub-schema definitions for DSL action grammar, recursive steps,
   * and multi-layer oracle assertions.
   */
  $defs: {
    /** Matches `<namespace>.<verb>` runner actions or orchestrator control-flow actions. */
    action: {
      type: 'string',
      pattern:
        '^((browser|api|database|fixture|actor|network|service|event|assert)\\.[a-zA-Z][a-zA-Z0-9_-]*|parallel|repeat|generate|wait\\.until|ai\\.evaluate)$',
    },
    /** Recursive step node supporting variable extraction (`saveAs`/`extract`) and control flow. */
    step: {
      type: 'object',
      required: ['id', 'action'],
      properties: {
        id: { type: 'string', minLength: 1 },
        name: { type: 'string' },
        action: { $ref: '#/$defs/action' },
        actor: { type: 'string' },
        description: { type: 'string' },
        params: { type: 'object' },
        saveAs: { type: 'string', pattern: '^[a-zA-Z_][a-zA-Z0-9_]*$' },
        extract: { type: 'object', additionalProperties: { type: 'string' } },
        timeoutMs: { type: 'integer', minimum: 1 },
        retries: { type: 'integer', minimum: 0 },
        continueOnError: { type: 'boolean' },
        when: { type: 'string' },
        steps: { type: 'array', items: { $ref: '#/$defs/step' } },
        branches: {
          type: 'array',
          items: { type: 'array', items: { $ref: '#/$defs/step' } },
        },
        times: { type: 'integer', minimum: 1 },
        intervalMs: { type: 'integer', minimum: 0 },
        as: { type: 'string', pattern: '^[a-zA-Z_][a-zA-Z0-9_]*$' },
        maxConcurrency: { type: 'integer', minimum: 1 },
        failFast: { type: 'boolean' },
        condition: { type: 'string' },
        pollIntervalMs: { type: 'integer', minimum: 1 },
        generator: { type: 'object' },
        numRuns: { type: 'integer', minimum: 1 },
        seed: { type: 'integer' },
        rubric: { type: 'string' },
        minScore: { type: 'number', minimum: 0, maximum: 1 },
        metadata: { type: 'object' },
      },
    },
    /** Declarative oracle assertion locked into `frozenExpectationHash` upon compilation. */
    assertion: {
      type: 'object',
      required: ['id', 'type', 'target'],
      properties: {
        id: { type: 'string', minLength: 1 },
        name: { type: 'string' },
        type: { type: 'string', minLength: 1 },
        layer: { type: 'string', enum: [...ORACLE_LAYERS] },
        priority: { type: 'string', enum: [...ORACLE_PRIORITIES] },
        target: { type: 'string', minLength: 1 },
        expected: {},
        ruleId: { type: 'string' },
        requirementId: { type: 'string' },
        message: { type: 'string' },
        hardFail: { type: 'boolean' },
        config: { type: 'object' },
      },
    },
  },
} as const;

/**
 * Returns a deep-cloned mutable copy of {@link TEST_DSL_JSON_SCHEMA} safe to pass
 * directly into Ajv, OpenAPI schema registries, or LLM structured-output parameters.
 */
export function getTestDslJsonSchema(): Record<string, unknown> {
  return JSON.parse(JSON.stringify(TEST_DSL_JSON_SCHEMA)) as Record<string, unknown>;
}

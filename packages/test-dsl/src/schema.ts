import { z } from 'zod';
import {
  GenerationStrategySchema,
  OracleLayerSchema,
  OraclePrioritySchema,
} from '@aqa/shared-types';

/**
 * Namespaced action prefixes routed to specialized execution runners
 * (`browser.*`, `api.*`, `database.*`, `network.*`, `service.*`, etc.).
 */
export const TEST_DSL_ACTION_PREFIXES = [
  'browser',
  'api',
  'database',
  'fixture',
  'actor',
  'network',
  'service',
  'event',
  'assert',
] as const;

/** Union of all dotted action prefixes supported by the Unified Test DSL. */
export type ActionPrefix = (typeof TEST_DSL_ACTION_PREFIXES)[number];

/**
 * Control-flow and meta-actions handled directly by the orchestrator or specialized
 * property/AI-eval runners (`parallel`, `repeat`, `generate`, `wait.until`, `ai.evaluate`).
 */
export const TEST_DSL_SPECIAL_ACTIONS = [
  'parallel',
  'repeat',
  'generate',
  'wait.until',
  'ai.evaluate',
] as const;

/** Union of special non-prefixed / control-flow DSL actions. */
export type SpecialAction = (typeof TEST_DSL_SPECIAL_ACTIONS)[number];

/** Normalized namespace token returned by {@link getActionNamespace} for runner dispatch. */
export type ActionNamespace =
  | ActionPrefix
  | 'parallel'
  | 'repeat'
  | 'generate'
  | 'wait'
  | 'ai';

/** Syntax pattern for standard `<namespace>.<verb>` DSL step actions. */
const NAMESPACED_ACTION_REGEX =
  /^(browser|api|database|fixture|actor|network|service|event|assert)\.[a-zA-Z][a-zA-Z0-9_-]*$/;

/**
 * Returns `true` when `action` is either a valid {@link TEST_DSL_SPECIAL_ACTIONS} token
 * or matches `<prefix>.<method>` for one of {@link TEST_DSL_ACTION_PREFIXES}.
 */
export function isValidTestDslAction(action: string): boolean {
  if ((TEST_DSL_SPECIAL_ACTIONS as readonly string[]).includes(action)) {
    return true;
  }
  return NAMESPACED_ACTION_REGEX.test(action);
}

/**
 * Extracts the routing namespace of a validated DSL action string so `dsl-compiler`
 * can map each step to its required runner (`api-runner`, `browser-runner`, etc.).
 */
export function getActionNamespace(action: string): ActionNamespace {
  if (action === 'parallel' || action === 'repeat' || action === 'generate') {
    return action;
  }
  if (action === 'wait.until') {
    return 'wait';
  }
  if (action === 'ai.evaluate') {
    return 'ai';
  }
  const prefix = action.split('.')[0] as ActionPrefix;
  return prefix;
}

/** Zod schema validating that a step's `action` field conforms to the DSL action grammar. */
export const TestActionSchema = z
  .string()
  .min(1)
  .refine(isValidTestDslAction, {
    message:
      'Action must be one of browser.*, api.*, database.*, fixture.*, actor.*, network.*, service.*, event.*, assert.*, parallel, repeat, generate, wait.until, or ai.evaluate',
  });

/** Actor persona reference declared in a test case header for multi-role / RBAC tests. */
export const TestActorRefSchema = z.object({
  id: z.string().min(1),
  role: z.string().min(1),
  tenantId: z.string().optional(),
  authStrategy: z.string().optional(),
  permissions: z.array(z.string()).default([]),
  credentials: z.record(z.unknown()).optional(),
});
export type TestActorRef = z.infer<typeof TestActorRefSchema>;

/** Deterministic data fixture specification provisioned before steps execute. */
export const TestFixtureSpecSchema = z.object({
  id: z.string().min(1),
  type: z.string().min(1),
  source: z.string().optional(),
  scope: z.enum(['test', 'suite', 'run']).default('test'),
  data: z.record(z.unknown()).default({}),
  cleanup: z.boolean().default(true),
});
export type TestFixtureSpec = z.infer<typeof TestFixtureSpecSchema>;

/**
 * Per-test execution resource ceilings enforced both statically at compile time
 * (expanded loop/branch estimation) and dynamically at runtime via {@link BudgetTracker}.
 */
export const TestBudgetSchema = z.object({
  maxDurationMs: z.number().int().positive().default(120_000),
  maxSteps: z.number().int().positive().default(200),
  maxRequests: z.number().int().positive().default(100),
  maxRetries: z.number().int().min(0).default(2),
  maxConcurrency: z.number().int().positive().default(8),
  maxCostUsd: z.number().nonnegative().optional(),
});
export type TestBudget = z.infer<typeof TestBudgetSchema>;

/** Named environment reference or inline environment override block. */
export const TestEnvironmentRefSchema = z.union([
  z.string().min(1),
  z.object({
    name: z.string().min(1),
    baseUrl: z.string().optional(),
    apiBaseUrl: z.string().optional(),
    readOnly: z.boolean().optional(),
    headers: z.record(z.string()).optional(),
    variables: z.record(z.unknown()).optional(),
  }),
]);
export type TestEnvironmentRef = z.infer<typeof TestEnvironmentRefSchema>;

/**
 * Recursive executable step node in the Unified Test DSL IR.
 * Supports atomic runner actions (`api.get`, `browser.click`, `database.query`) as well
 * as structured control flow (`parallel`, `repeat`, `generate`, `wait.until`, `ai.evaluate`).
 */
export interface TestStep {
  id: string;
  name?: string;
  action: string;
  actor?: string;
  description?: string;
  params: Record<string, unknown>;
  saveAs?: string;
  extract?: Record<string, string>;
  timeoutMs?: number;
  retries?: number;
  continueOnError?: boolean;
  when?: string;
  // Control-flow fields for parallel / repeat / generate / wait.until / ai.evaluate
  steps?: TestStep[];
  branches?: TestStep[][];
  times?: number;
  intervalMs?: number;
  as?: string;
  maxConcurrency?: number;
  failFast?: boolean;
  condition?: string;
  pollIntervalMs?: number;
  generator?: Record<string, unknown>;
  numRuns?: number;
  seed?: number;
  rubric?: string;
  minScore?: number;
  metadata?: Record<string, unknown>;
}

/**
 * Recursive Zod schema for {@link TestStep} with `superRefine` cross-field invariants
 * ensuring `parallel`, `repeat`, `wait.until`, and `ai.evaluate` carry required parameters.
 */
export const TestStepSchema: z.ZodType<TestStep, z.ZodTypeDef, unknown> = z.lazy(() =>
  z
    .object({
      id: z.string().min(1),
      name: z.string().optional(),
      action: TestActionSchema,
      actor: z.string().optional(),
      description: z.string().optional(),
      params: z.record(z.unknown()).default({}),
      saveAs: z
        .string()
        .regex(/^[a-zA-Z_][a-zA-Z0-9_]*$/, 'saveAs must be a valid identifier')
        .optional(),
      extract: z.record(z.string()).optional(),
      timeoutMs: z.number().int().positive().optional(),
      retries: z.number().int().min(0).optional(),
      continueOnError: z.boolean().optional(),
      when: z.string().optional(),
      steps: z.array(TestStepSchema).optional(),
      branches: z.array(z.array(TestStepSchema)).optional(),
      times: z.number().int().positive().optional(),
      intervalMs: z.number().int().min(0).optional(),
      as: z
        .string()
        .regex(/^[a-zA-Z_][a-zA-Z0-9_]*$/, 'repeat loop variable must be a valid identifier')
        .optional(),
      maxConcurrency: z.number().int().positive().optional(),
      failFast: z.boolean().optional(),
      condition: z.string().optional(),
      pollIntervalMs: z.number().int().positive().optional(),
      generator: z.record(z.unknown()).optional(),
      numRuns: z.number().int().positive().optional(),
      seed: z.number().int().optional(),
      rubric: z.string().optional(),
      minScore: z.number().min(0).max(1).optional(),
      metadata: z.record(z.unknown()).optional(),
    })
    .superRefine((step, ctx) => {
      if (step.action === 'parallel') {
        const hasBranches = Array.isArray(step.branches) && step.branches.length > 0;
        const hasSteps = Array.isArray(step.steps) && step.steps.length > 0;
        if (!hasBranches && !hasSteps) {
          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            message: 'parallel action requires non-empty branches or steps',
            path: ['branches'],
          });
        }
      }
      if (step.action === 'repeat') {
        if (!step.times || step.times < 1) {
          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            message: 'repeat action requires times >= 1',
            path: ['times'],
          });
        }
        if (!step.steps || step.steps.length === 0) {
          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            message: 'repeat action requires non-empty steps',
            path: ['steps'],
          });
        }
      }
      if (step.action === 'wait.until') {
        if (!step.condition && typeof step.params.condition !== 'string') {
          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            message: 'wait.until action requires condition (or params.condition)',
            path: ['condition'],
          });
        }
      }
      if (step.action === 'ai.evaluate') {
        if (!step.rubric && typeof step.params.rubric !== 'string') {
          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            message: 'ai.evaluate action requires rubric (or params.rubric)',
            path: ['rubric'],
          });
        }
      }
    })
);

/**
 * Declarative oracle assertion specification hashed into `frozenExpectationHash`
 * at compile time so test runners or repair agents can never silently weaken expectations.
 */
export const TestAssertionSpecSchema = z.object({
  id: z.string().min(1),
  name: z.string().optional(),
  type: z.string().min(1),
  layer: OracleLayerSchema.default('API'),
  priority: OraclePrioritySchema.default('P1'),
  target: z.string().min(1),
  expected: z.unknown().optional(),
  ruleId: z.string().optional(),
  requirementId: z.string().optional(),
  message: z.string().optional(),
  hardFail: z.boolean().default(true),
  config: z.record(z.unknown()).optional(),
});
export type TestAssertionSpec = z.infer<typeof TestAssertionSpecSchema>;

/**
 * Root Zod contract for a complete Unified Test DSL document (`id`, `name`, `steps`,
 * `assertions`, `cleanup`, `actors`, `fixtures`, `budget`, and traceability links).
 */
export const TestDslDocumentSchema = z.object({
  id: z.string().min(1),
  version: z.string().default('1.0'),
  name: z.string().min(1),
  description: z.string().optional(),
  tags: z.array(z.string()).default([]),
  strategy: GenerationStrategySchema.optional(),
  priority: OraclePrioritySchema.default('P1'),
  environment: TestEnvironmentRefSchema.optional(),
  budget: TestBudgetSchema.optional(),
  requirements: z.array(z.string()).default([]),
  rules: z.array(z.string()).default([]),
  actors: z.array(TestActorRefSchema).default([]),
  fixtures: z.array(TestFixtureSpecSchema).default([]),
  variables: z.record(z.unknown()).default({}),
  steps: z.array(TestStepSchema).min(1, 'Test DSL must contain at least one step'),
  assertions: z.array(TestAssertionSpecSchema).default([]),
  cleanup: z.array(TestStepSchema).default([]),
  metadata: z.record(z.unknown()).default({}),
});

export type TestDslDocument = z.infer<typeof TestDslDocumentSchema>;
export type TestDslInput = z.input<typeof TestDslDocumentSchema>;

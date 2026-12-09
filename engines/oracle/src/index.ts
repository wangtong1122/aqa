/**
 * @module @aqa/engine-oracle
 *
 * 8-Layer Deterministic Test Oracle Engine (§3.5).
 *
 * Architectural guarantees:
 * 1. **Mandatory SHA-256 Frozen Expectation Lock**: Before evaluating any
 *    assertion, `TestOracleEngine.evaluate` invokes `assertFrozenExpectationsIntact`
 *    to prove assertions were never weakened, removed, or mutated at runtime.
 * 2. **Strict Priority Ordering (`P0 -> P1 -> P2`)**: Critical invariants and
 *    security assertions always evaluate before cosmetic checks.
 * 3. **Zero Silent Passes (`INCONCLUSIVE` Discipline)**: Whenever a referenced
 *    variable or operand is missing/undefined, the oracle returns `INCONCLUSIVE`
 *    rather than silently defaulting to `PASSED`.
 * 4. **Honest 6-State Verdict Aggregation + Flaky Diagnostics**: Produces exact
 *    `PASSED | FAILED | INCONCLUSIVE | FLAKY | BLOCKED | INFRA_ERROR` verdicts
 *    and records `flakyStepIds` in `oracleSummaryJson` whenever a step required
 *    retries to pass.
 */
import Ajv from 'ajv';
import addFormats from 'ajv-formats';
import { prisma, type Prisma, type PrismaClient } from '@aqa/database';
import {
  assertFrozenExpectationsIntact,
  FrozenExpectationViolationError,
  interpolateTemplate,
  resolveVariablePath,
  type AssertionEvaluationDetail,
  type OracleEvaluationResult,
  type PlanExecutionResult,
} from '@aqa/runner-sdk';
import type {
  OracleLayer,
  OraclePriority,
  TargetProfile,
  TestVerdict,
} from '@aqa/shared-types';
import type { TestAssertionSpec } from '@aqa/test-dsl';

/**
 * Shorthand and canonical oracle layer identifiers accepted in Test DSL
 * assertions and normalized onto the 8 canonical verification layers.
 */
export type OracleLayerAlias =
  | OracleLayer
  | 'CACHE'
  | 'EVENT'
  | 'PERMISSION'
  | 'BUSINESS'
  | 'SYSTEM';

/** Normalizes shorthand DSL layer aliases onto the 8 canonical oracle layers. */
const LAYER_ALIAS_MAP: Record<OracleLayerAlias, OracleLayer> = {
  UI: 'UI',
  API: 'API',
  CONTRACT: 'CONTRACT',
  DATABASE: 'DATABASE',
  EVENT_CACHE: 'EVENT_CACHE',
  CACHE: 'EVENT_CACHE',
  EVENT: 'EVENT_CACHE',
  BUSINESS_INVARIANT: 'BUSINESS_INVARIANT',
  BUSINESS: 'BUSINESS_INVARIANT',
  SECURITY_PERMISSION: 'SECURITY_PERMISSION',
  PERMISSION: 'SECURITY_PERMISSION',
  AI_SEMANTIC: 'AI_SEMANTIC',
  SYSTEM: 'CONTRACT',
};

/**
 * Normalizes a raw assertion `layer` string to one of the 8 canonical
 * `OracleLayer` values (defaulting to `'API'` for unknown aliases).
 */
export function normalizeOracleLayer(layer: string): OracleLayer {
  return LAYER_ALIAS_MAP[layer as OracleLayerAlias] ?? 'API';
}

/** Deterministic sort weight enforcing strict `P0 -> P1 -> P2` evaluation order. */
const PRIORITY_RANK: Record<OraclePriority, number> = {
  P0: 0,
  P1: 1,
  P2: 2,
};

/**
 * Operands for deterministic financial accounting identity verification
 * (`a - b == c` or `a + b == c` within `tolerance`).
 */
export interface AccountingIdentityInput {
  /** Left-hand operand (e.g. `revenue`). */
  a: unknown;
  /** Right-hand operand (e.g. `cost`). */
  b: unknown;
  /** Expected result operand (e.g. `grossProfit`). */
  c: unknown;
  /** Arithmetic operator (`'subtract'` default, or `'add'`). */
  operator?: 'subtract' | 'add';
  /** Absolute rounding tolerance (defaults to `0.01`). */
  tolerance?: number;
}

/**
 * Result of evaluating a deterministic accounting identity check.
 */
export interface AccountingIdentityResult {
  passed: boolean;
  inconclusive: boolean;
  expected?: number;
  actual?: number;
  diff?: number;
  message: string;
}

/**
 * Deterministic accounting decimal identity verifier:
 * `Math.abs((a - b) - c) <= tol` (or `a + b` when `operator === 'add'`).
 *
 * Returns `inconclusive: true` whenever any operand is missing, null, or
 * non-finite so missing telemetry never masquerades as a pass.
 */
export function verifyAccountingIdentity(
  input: AccountingIdentityInput
): AccountingIdentityResult {
  if (
    input.a === undefined ||
    input.a === null ||
    input.b === undefined ||
    input.b === null ||
    input.c === undefined ||
    input.c === null
  ) {
    return {
      passed: false,
      inconclusive: true,
      message: 'Accounting identity operands are missing; verdict is INCONCLUSIVE',
    };
  }
  const a = Number(input.a);
  const b = Number(input.b);
  const c = Number(input.c);
  if (!Number.isFinite(a) || !Number.isFinite(b) || !Number.isFinite(c)) {
    return {
      passed: false,
      inconclusive: true,
      message: `Accounting identity received non-finite operand (a=${String(input.a)}, b=${String(input.b)}, c=${String(input.c)})`,
    };
  }
  const tol = input.tolerance ?? 0.01;
  const expected = input.operator === 'add' ? a + b : a - b;
  const diff = Math.abs(expected - c);
  const passed = diff <= tol;
  return {
    passed,
    inconclusive: false,
    expected,
    actual: c,
    diff: Number(diff.toFixed(6)),
    message: passed
      ? `Accounting identity holds: |(${a} ${input.operator === 'add' ? '+' : '-'} ${b}) - ${c}| = ${diff.toFixed(6)} <= ${tol}`
      : `Accounting identity VIOLATED: expected ${expected.toFixed(4)}, got ${c.toFixed(4)} (diff=${diff.toFixed(6)} > tol=${tol})`,
  };
}

/**
 * Outcome of a multi-actor tenant/RBAC set isolation comparison.
 */
export interface SetIsolationResult {
  passed: boolean;
  inconclusive: boolean;
  overlap: string[];
  unexpectedItems: string[];
  message: string;
}

/**
 * Deterministic RBAC / tenant set isolation verifier supporting both
 * `disjoint` (`actorSet ∩ referenceSet == ∅`) and `subset` (`actorSet ⊆ referenceSet`).
 */
export function verifySetIsolation(params: {
  actorSet?: readonly unknown[];
  referenceSet?: readonly unknown[];
  mode: 'disjoint' | 'subset';
}): SetIsolationResult {
  if (!Array.isArray(params.actorSet) || !Array.isArray(params.referenceSet)) {
    return {
      passed: false,
      inconclusive: true,
      overlap: [],
      unexpectedItems: [],
      message: 'Set isolation input arrays missing; verdict is INCONCLUSIVE',
    };
  }
  const actorNorm = new Set(params.actorSet.map((x) => String(x)));
  const refNorm = new Set(params.referenceSet.map((x) => String(x)));

  if (params.mode === 'disjoint') {
    const overlap = Array.from(actorNorm).filter((item) => refNorm.has(item));
    const passed = overlap.length === 0;
    return {
      passed,
      inconclusive: false,
      overlap,
      unexpectedItems: overlap,
      message: passed
        ? `Set disjointness verified (${actorNorm.size} actor items vs ${refNorm.size} foreign items, 0 overlap)`
        : `Set disjointness VIOLATED: ${overlap.length} foreign item(s) leaked [${overlap.slice(0, 5).join(', ')}]`,
    };
  }

  // Subset containment: actorSet ⊆ referenceSet
  const unexpectedItems = Array.from(actorNorm).filter((item) => !refNorm.has(item));
  const passed = unexpectedItems.length === 0;
  return {
    passed,
    inconclusive: false,
    overlap: [],
    unexpectedItems,
    message: passed
      ? `Set containment verified (${actorNorm.size} items all within allowed scope)`
      : `Set containment VIOLATED: ${unexpectedItems.length} out-of-scope item(s) [${unexpectedItems.slice(0, 5).join(', ')}]`,
  };
}

/**
 * Result of verifying a metamorphic relation between baseline and transformed
 * test outputs (e.g., sort-order invariance, filtered subset <= baseline, sum conservation).
 */
export interface MetamorphicComparisonResult {
  passed: boolean;
  inconclusive: boolean;
  message: string;
}

/**
 * Evaluates a metamorphic relation across two execution observations without
 * requiring an external ground-truth oracle value.
 */
export function verifyMetamorphicRelation(params: {
  baseline: unknown;
  transformed: unknown;
  relation: 'equals' | 'subset_count_lte' | 'sum_conserved' | 'monotonic_inc' | 'monotonic_dec';
  tolerance?: number;
}): MetamorphicComparisonResult {
  if (params.baseline === undefined || params.transformed === undefined) {
    return {
      passed: false,
      inconclusive: true,
      message: 'Metamorphic comparison missing baseline or transformed value; INCONCLUSIVE',
    };
  }
  const tol = params.tolerance ?? 0.01;
  switch (params.relation) {
    case 'equals': {
      const ok = JSON.stringify(params.baseline) === JSON.stringify(params.transformed);
      return {
        passed: ok,
        inconclusive: false,
        message: ok
          ? 'Metamorphic equivalence holds'
          : `Metamorphic equivalence violated: baseline=${JSON.stringify(params.baseline)} vs transformed=${JSON.stringify(params.transformed)}`,
      };
    }
    case 'subset_count_lte': {
      const a = Number(params.baseline);
      const b = Number(params.transformed);
      if (!Number.isFinite(a) || !Number.isFinite(b)) {
        return { passed: false, inconclusive: true, message: 'Non-numeric metamorphic counts' };
      }
      const ok = b <= a;
      return {
        passed: ok,
        inconclusive: false,
        message: ok
          ? `Metamorphic subset holds (${b} <= ${a})`
          : `Metamorphic subset violated: filtered count ${b} > baseline ${a}`,
      };
    }
    case 'sum_conserved': {
      const a = Number(params.baseline);
      const b = Number(params.transformed);
      if (!Number.isFinite(a) || !Number.isFinite(b)) {
        return { passed: false, inconclusive: true, message: 'Non-numeric metamorphic sums' };
      }
      const ok = Math.abs(a - b) <= tol;
      return {
        passed: ok,
        inconclusive: false,
        message: ok
          ? `Metamorphic sum conservation holds (|${a} - ${b}| <= ${tol})`
          : `Metamorphic sum conservation violated: ${a} vs ${b} (tol=${tol})`,
      };
    }
    case 'monotonic_inc': {
      const a = Number(params.baseline);
      const b = Number(params.transformed);
      if (!Number.isFinite(a) || !Number.isFinite(b)) {
        return { passed: false, inconclusive: true, message: 'Non-numeric monotonic values' };
      }
      const ok = b >= a;
      return {
        passed: ok,
        inconclusive: false,
        message: ok
          ? `Monotonic non-decreasing relation holds (${b} >= ${a})`
          : `Monotonic non-decreasing violated: ${b} < ${a}`,
      };
    }
    case 'monotonic_dec': {
      const a = Number(params.baseline);
      const b = Number(params.transformed);
      if (!Number.isFinite(a) || !Number.isFinite(b)) {
        return { passed: false, inconclusive: true, message: 'Non-numeric monotonic values' };
      }
      const ok = b <= a;
      return {
        passed: ok,
        inconclusive: false,
        message: ok
          ? `Monotonic non-increasing relation holds (${b} <= ${a})`
          : `Monotonic non-increasing violated: ${b} > ${a}`,
      };
    }
  }
}

/**
 * Minimal compiled-plan contract required by `TestOracleEngine.evaluate` to
 * enforce SHA-256 frozen expectation verification.
 */
export interface OraclePlanInput {
  planId: string;
  dslId: string;
  frozenExpectationHash: string;
  frozenExpectations: {
    readonly assertions: readonly TestAssertionSpec[];
    readonly requirements: readonly string[];
    readonly rules: readonly string[];
  };
  assertions: readonly TestAssertionSpec[];
  requirements?: readonly string[];
  rules?: readonly string[];
}

/**
 * Input options for `TestOracleEngine.evaluate`.
 */
export interface OracleEvaluateOptions {
  compiledPlan: OraclePlanInput;
  assertions?: readonly TestAssertionSpec[];
  executionResult: PlanExecutionResult;
  targetProfile?: TargetProfile;
  projectId?: string;
  testRunId?: string;
  testExecutionId?: string;
  persist?: boolean;
}

/**
 * Per-layer assertion breakdown embedded inside `oracleSummaryJson`.
 */
export interface LayerVerdictSummary {
  layer: OracleLayer;
  total: number;
  passed: number;
  failed: number;
  inconclusive: number;
  verdict: TestVerdict;
}

/**
 * Extended oracle evaluation summary including per-layer verdicts, priority
 * failure counters, and `flakyStepIds` diagnostics for retry root-cause visibility.
 */
export interface ExtendedOracleEvaluationResult extends OracleEvaluationResult {
  /** Breakdown across each evaluated oracle layer (UI, API, DATABASE, SECURITY_PERMISSION, etc.). */
  layerBreakdown: LayerVerdictSummary[];
  /** Number of P0 (release-blocking) assertions that failed. */
  p0FailedCount: number;
  /** Number of P1 assertions that failed. */
  p1FailedCount: number;
  /** Number of P2 assertions that failed. */
  p2FailedCount: number;
  /** Exact step IDs that passed only after retrying (`retriesUsed > 0`), empty when stable. */
  flakyStepIds: string[];
}

/**
 * Resolves a DSL assertion target or expected expression (`${var.path}`,
 * interpolated template, or direct path) against runtime execution variables.
 * Never swallows unresolved placeholders — returns `{ found: false }` so the
 * oracle marks missing telemetry as `INCONCLUSIVE`.
 */
function resolveExpression(
  rawExpr: string,
  variables: Record<string, unknown>
): { found: boolean; value: unknown } {
  const exactMatch = /^\$\{([a-zA-Z_][a-zA-Z0-9_.-]*(?:\[\d+\][a-zA-Z0-9_.-]*)*)\}$/.exec(
    rawExpr.trim()
  );
  if (exactMatch) {
    return resolveVariablePath(exactMatch[1], variables);
  }
  if (rawExpr.includes('${')) {
    const interpolated = interpolateTemplate(rawExpr, variables, {
      missingBehavior: 'keep',
    });
    if (typeof interpolated === 'string' && /\$\{[^}]+\}/.test(interpolated)) {
      return { found: false, value: undefined };
    }
    return { found: true, value: interpolated };
  }
  const direct = resolveVariablePath(rawExpr, variables);
  if (direct.found) return direct;
  return { found: false, value: undefined };
}

/**
 * Deterministic 8-layer Test Oracle Engine with cryptographic frozen
 * expectation verification and PostgreSQL `TestExecution` persistence.
 */
export class TestOracleEngine {
  private readonly ajv: Ajv;
  private readonly db: PrismaClient;

  constructor(prismaClient: PrismaClient = prisma) {
    this.ajv = new Ajv({ allErrors: true, strict: false });
    addFormats(this.ajv);
    this.db = prismaClient;
  }

  /**
   * Evaluates a single frozen `TestAssertionSpec` against runtime variables and
   * step execution telemetry, returning a structured `AssertionEvaluationDetail`.
   */
  private evaluateSingleAssertion(
    assertion: TestAssertionSpec,
    executionResult: PlanExecutionResult
  ): AssertionEvaluationDetail {
    const canonicalLayer = normalizeOracleLayer(assertion.layer);
    const vars = executionResult.variables ?? {};

    // Resolve target actual value and optional templated expected value
    const resolvedActual = resolveExpression(assertion.target, vars);
    const resolvedExpected =
      typeof assertion.expected === 'string' && assertion.expected.includes('${')
        ? resolveExpression(assertion.expected, vars)
        : { found: true, value: assertion.expected };

    const makeDetail = (
      verdict: TestVerdict,
      message: string,
      actual: unknown = resolvedActual.value,
      expected: unknown = resolvedExpected.value
    ): AssertionEvaluationDetail => ({
      assertionId: assertion.id,
      name: assertion.name,
      type: assertion.type,
      layer: canonicalLayer,
      priority: assertion.priority,
      passed: verdict === 'PASSED',
      verdict,
      actual,
      expected,
      message,
      ruleId: assertion.ruleId,
      requirementId: assertion.requirementId,
    });

    // Special UI layer oracle: verify zero console.error / uncaught pageerror events across all steps
    if (
      canonicalLayer === 'UI' &&
      (assertion.type === 'no_console_errors' || assertion.type === 'ui_no_errors')
    ) {
      const consoleErrors = executionResult.stepResults.flatMap(
        (s) => s.consoleErrors ?? []
      );
      return consoleErrors.length === 0
        ? makeDetail('PASSED', 'Zero browser console/page errors observed', consoleErrors, [])
        : makeDetail(
            'FAILED',
            `Observed ${consoleErrors.length} console/page error(s): ${consoleErrors.slice(0, 3).join('; ')}`,
            consoleErrors,
            []
          );
    }

    // Strict non-silent discipline: missing oracle data MUST yield INCONCLUSIVE
    if (!resolvedActual.found || resolvedActual.value === undefined) {
      return makeDetail(
        'INCONCLUSIVE',
        `Oracle target '${assertion.target}' was not produced during execution; cannot assert '${assertion.type}' (INCONCLUSIVE)`,
        undefined,
        resolvedExpected.value
      );
    }

    if (!resolvedExpected.found) {
      return makeDetail(
        'INCONCLUSIVE',
        `Expected reference '${String(assertion.expected)}' was not produced during execution (INCONCLUSIVE)`,
        resolvedActual.value,
        undefined
      );
    }

    const actual = resolvedActual.value;
    const expected = resolvedExpected.value;
    const config = assertion.config ?? {};

    // -------------------------------------------------------------------------
    // Assertion evaluation dispatch across all 8 canonical oracle layers.
    // Missing/non-finite operands ALWAYS return INCONCLUSIVE (never PASSED).
    // -------------------------------------------------------------------------
    switch (assertion.type) {
      // Exact structural or primitive equality check
      case 'equals':
      case 'eq': {
        const ok =
          JSON.stringify(actual) === JSON.stringify(expected) ||
          (typeof actual === typeof expected && actual === expected);
        return makeDetail(
          ok ? 'PASSED' : 'FAILED',
          ok
            ? `Assertion '${assertion.id}' matched expected ${JSON.stringify(expected)}`
            : `Expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`
        );
      }

      // Structural inequality check
      case 'not_equals':
      case 'neq': {
        const ok = JSON.stringify(actual) !== JSON.stringify(expected);
        return makeDetail(
          ok ? 'PASSED' : 'FAILED',
          ok
            ? `Value differs from ${JSON.stringify(expected)}`
            : `Value unexpectedly equaled ${JSON.stringify(expected)}`
        );
      }

      // Membership check (used primarily for allowed HTTP status code sets)
      case 'http_status_in':
      case 'in': {
        const list = Array.isArray(expected) ? expected : [expected];
        const ok = list.some(
          (item) => JSON.stringify(item) === JSON.stringify(actual) || Number(item) === Number(actual)
        );
        return makeDetail(
          ok ? 'PASSED' : 'FAILED',
          ok
            ? `Actual ${JSON.stringify(actual)} is in allowed set ${JSON.stringify(list)}`
            : `Actual ${JSON.stringify(actual)} is NOT in allowed set ${JSON.stringify(list)}`
        );
      }

      // Numeric inequality operators with strict finite-number validation
      case 'gt':
      case 'gte':
      case 'lt':
      case 'lte': {
        const aNum = Number(actual);
        const eNum = Number(expected);
        if (!Number.isFinite(aNum) || !Number.isFinite(eNum)) {
          return makeDetail(
            'INCONCLUSIVE',
            `Non-numeric comparison for '${assertion.type}': actual=${String(actual)}, expected=${String(expected)}`
          );
        }
        const ok =
          assertion.type === 'gt'
            ? aNum > eNum
            : assertion.type === 'gte'
              ? aNum >= eNum
              : assertion.type === 'lt'
                ? aNum < eNum
                : aNum <= eNum;
        return makeDetail(
          ok ? 'PASSED' : 'FAILED',
          ok
            ? `Numeric comparison ${aNum} ${assertion.type} ${eNum} passed`
            : `Numeric comparison failed: ${aNum} is not ${assertion.type} ${eNum}`
        );
      }

      // Substring or array-element containment check
      case 'contains': {
        const ok =
          typeof actual === 'string'
            ? actual.includes(String(expected ?? ''))
            : Array.isArray(actual)
              ? actual.includes(expected)
              : false;
        return makeDetail(
          ok ? 'PASSED' : 'FAILED',
          ok
            ? `Actual contains ${JSON.stringify(expected)}`
            : `Actual does not contain ${JSON.stringify(expected)}`
        );
      }

      // Truthiness check on non-undefined resolved runtime values
      case 'truthy': {
        const ok = Boolean(actual);
        return makeDetail(
          ok ? 'PASSED' : 'FAILED',
          ok ? 'Target evaluated to truthy' : `Target evaluated to falsy (${JSON.stringify(actual)})`
        );
      }

      // Non-empty check covering strings, arrays, and plain JSON objects
      case 'not_empty': {
        const ok =
          actual !== null &&
          actual !== undefined &&
          (typeof actual === 'string'
            ? actual.trim().length > 0
            : Array.isArray(actual)
              ? actual.length > 0
              : typeof actual === 'object'
                ? Object.keys(actual as Record<string, unknown>).length > 0
                : true);
        return makeDetail(
          ok ? 'PASSED' : 'FAILED',
          ok ? 'Target is non-empty' : 'Target is empty'
        );
      }

      // JSON Schema contract check powered by Ajv + ajv-formats
      case 'json_schema': {
        const schema = (config.schema ?? expected) as Record<string, unknown> | undefined;
        if (!schema || typeof schema !== 'object') {
          return makeDetail('INCONCLUSIVE', 'Missing JSON schema for json_schema assertion');
        }
        const validate = this.ajv.compile(schema);
        const ok = validate(actual);
        return makeDetail(
          ok ? 'PASSED' : 'FAILED',
          ok
            ? 'JSON schema validation passed'
            : `JSON schema validation failed: ${this.ajv.errorsText(validate.errors)}`
        );
      }

      // Deterministic decimal accounting identity (|a ± b - c| <= tol) or PropertyRunner outcome
      case 'accounting_identity': {
        if (typeof actual === 'object' && actual !== null) {
          const rec = actual as Record<string, unknown>;
          // Support both PropertyRunner outcome envelopes (`{ passed: boolean }`)
          // and raw P&L records (`{ revenue, cost, grossProfit }`)
          if (typeof rec.passed === 'boolean') {
            return makeDetail(
              rec.passed ? 'PASSED' : 'FAILED',
              rec.passed
                ? 'Accounting identity property passed'
                : String(rec.errorMessage ?? 'Accounting identity property failed')
            );
          }
          const leftKey = String(config.leftField ?? 'revenue');
          const rightKey = String(config.rightField ?? 'cost');
          const resultKey = String(config.resultField ?? 'grossProfit');
          const res = verifyAccountingIdentity({
            a: rec[leftKey],
            b: rec[rightKey],
            c: rec[resultKey],
            operator: (config.operator as 'subtract' | 'add' | undefined) ?? 'subtract',
            tolerance: typeof config.tolerance === 'number' ? config.tolerance : 0.01,
          });
          return makeDetail(
            res.inconclusive ? 'INCONCLUSIVE' : res.passed ? 'PASSED' : 'FAILED',
            res.message,
            res.actual,
            res.expected
          );
        }
        return makeDetail(
          'INCONCLUSIVE',
          'Accounting identity assertion requires an object with revenue/cost/grossProfit fields'
        );
      }

      // Multi-actor set disjointness / subset containment oracle for RBAC & tenant isolation
      case 'set_disjoint':
      case 'set_subset': {
        const res = verifySetIsolation({
          actorSet: Array.isArray(actual) ? actual : undefined,
          referenceSet: Array.isArray(expected) ? expected : undefined,
          mode: assertion.type === 'set_disjoint' ? 'disjoint' : 'subset',
        });
        return makeDetail(
          res.inconclusive ? 'INCONCLUSIVE' : res.passed ? 'PASSED' : 'FAILED',
          res.message
        );
      }

      // Metamorphic relation checks (equivalence, filtered subset <= baseline, sum conservation)
      case 'metamorphic_equals':
      case 'metamorphic_lte':
      case 'metamorphic_sum': {
        const relation =
          assertion.type === 'metamorphic_lte'
            ? 'subset_count_lte'
            : assertion.type === 'metamorphic_sum'
              ? 'sum_conserved'
              : 'equals';
        const res = verifyMetamorphicRelation({
          baseline: actual,
          transformed: expected,
          relation,
          tolerance: typeof config.tolerance === 'number' ? config.tolerance : 0.01,
        });
        return makeDetail(
          res.inconclusive ? 'INCONCLUSIVE' : res.passed ? 'PASSED' : 'FAILED',
          res.message
        );
      }

      default: {
        // Unknown assertion types fall back to strict equality when expected is explicitly defined
        if (expected === undefined) {
          return makeDetail(
            'INCONCLUSIVE',
            `Unknown assertion type '${assertion.type}' without expected value`
          );
        }
        const ok = JSON.stringify(actual) === JSON.stringify(expected);
        return makeDetail(
          ok ? 'PASSED' : 'FAILED',
          ok
            ? `Assertion '${assertion.type}' passed`
            : `Assertion '${assertion.type}' failed: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`
        );
      }
    }
  }

  /**
   * Evaluates all frozen assertions of a compiled plan against its
   * `PlanExecutionResult`, enforcing SHA-256 tamper protection, strict
   * `P0 -> P1 -> P2` priority ordering, 6-state verdict aggregation, and
   * `flakyStepIds` diagnostics.
   */
  async evaluate(
    options: OracleEvaluateOptions
  ): Promise<ExtendedOracleEvaluationResult> {
    const assertionsToVerify =
      options.assertions ?? options.compiledPlan.assertions;

    // 1. MANDATORY SHA-256 Frozen Expectation verification BEFORE evaluating anything!
    // Throws FrozenExpectationViolationError if assertions were weakened/mutated/added/removed.
    assertFrozenExpectationsIntact(
      options.compiledPlan as Parameters<typeof assertFrozenExpectationsIntact>[0],
      assertionsToVerify,
      {
        requirements: options.compiledPlan.requirements,
        rules: options.compiledPlan.rules,
      }
    );

    // 2. Sort assertions strictly P0 -> P1 -> P2
    const orderedAssertions = [...assertionsToVerify].sort(
      (a, b) => (PRIORITY_RANK[a.priority] ?? 9) - (PRIORITY_RANK[b.priority] ?? 9)
    );

    // 3. Evaluate every assertion across all 8 canonical layers
    const assertionResults: AssertionEvaluationDetail[] = orderedAssertions.map(
      (assertion) =>
        this.evaluateSingleAssertion(assertion, options.executionResult)
    );

    const passedCount = assertionResults.filter((r) => r.verdict === 'PASSED').length;
    const failedCount = assertionResults.filter((r) => r.verdict === 'FAILED').length;
    const inconclusiveCount = assertionResults.filter(
      (r) => r.verdict === 'INCONCLUSIVE'
    ).length;

    const p0FailedCount = assertionResults.filter(
      (r) => r.priority === 'P0' && r.verdict === 'FAILED'
    ).length;
    const p1FailedCount = assertionResults.filter(
      (r) => r.priority === 'P1' && r.verdict === 'FAILED'
    ).length;
    const p2FailedCount = assertionResults.filter(
      (r) => r.priority === 'P2' && r.verdict === 'FAILED'
    ).length;

    // 4. Build per-layer breakdown for Console Web 8-layer oracle visualization
    const layerMap = new Map<OracleLayer, AssertionEvaluationDetail[]>();
    for (const r of assertionResults) {
      const list = layerMap.get(r.layer) ?? [];
      list.push(r);
      layerMap.set(r.layer, list);
    }

    const layerBreakdown: LayerVerdictSummary[] = Array.from(layerMap.entries()).map(
      ([layer, items]) => {
        const failed = items.filter((i) => i.verdict === 'FAILED').length;
        const inconclusive = items.filter((i) => i.verdict === 'INCONCLUSIVE').length;
        const passed = items.filter((i) => i.verdict === 'PASSED').length;
        const layerVerdict: TestVerdict =
          failed > 0 ? 'FAILED' : inconclusive > 0 ? 'INCONCLUSIVE' : 'PASSED';
        return {
          layer,
          total: items.length,
          passed,
          failed,
          inconclusive,
          verdict: layerVerdict,
        };
      }
    );

    // 5. Strict 6-State Verdict Aggregation + exact flakyStepIds diagnostics
    const execVerdict = options.executionResult.verdict;
    const flakyStepIds = options.executionResult.stepResults
      .filter((s) => s.verdict === 'PASSED' && (s.retriesUsed ?? 0) > 0)
      .map((s) => s.stepId);
    const hadFlakyRetry = flakyStepIds.length > 0;

    let verdict: TestVerdict;
    if (execVerdict === 'INFRA_ERROR') {
      verdict = 'INFRA_ERROR';
    } else if (execVerdict === 'BLOCKED') {
      verdict = 'BLOCKED';
    } else if (failedCount > 0 || execVerdict === 'FAILED') {
      verdict = 'FAILED';
    } else if (
      inconclusiveCount > 0 ||
      (assertionResults.length === 0 && options.executionResult.stepResults.length === 0)
    ) {
      verdict = 'INCONCLUSIVE';
    } else if (hadFlakyRetry) {
      verdict = 'FLAKY';
    } else if (assertionResults.length === 0) {
      // No frozen assertions defined -> inconclusive rather than blindly passed
      verdict = 'INCONCLUSIVE';
    } else {
      verdict = 'PASSED';
    }

    const result: ExtendedOracleEvaluationResult = {
      verdict,
      passedCount,
      failedCount,
      inconclusiveCount,
      assertionResults,
      frozenHashVerified: true,
      evaluatedAt: new Date().toISOString(),
      layerBreakdown,
      p0FailedCount,
      p1FailedCount,
      p2FailedCount,
      flakyStepIds,
    };

    if (options.testExecutionId && options.persist !== false) {
      try {
        await this.db.testExecution.update({
          where: { id: options.testExecutionId },
          data: {
            verdict: result.verdict,
            frozenHashVerified: true,
            oracleSummaryJson: result as unknown as Prisma.InputJsonValue,
          },
        });
      } catch {
        // Offline/test fallback
      }
    }

    return result;
  }
}

export { FrozenExpectationViolationError };
/** Canonical workspace package identifier. */
export const PACKAGE_NAME = '@aqa/engine-oracle' as const;

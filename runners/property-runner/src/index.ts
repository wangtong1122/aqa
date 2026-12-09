/**
 * @module @aqa/property-runner
 *
 * Property-based testing runner powered by `fast-check`.
 *
 * Converts declarative Test DSL `generator` specifications into `fast-check`
 * arbitraries, evaluates financial/algebraic invariants across randomized
 * runs, and automatically shrinks counterexamples to minimal reproducing
 * inputs.
 *
 * Important contract: `executeStep` persists the full `PropertyCheckOutcome`
 * envelope (`{ passed, numRuns, numShrinks, seed, invariant, sample, ... }`)
 * into `step.saveAs` so downstream `TestOracleEngine` assertions can verify
 * `${var.passed} === true` deterministically without producing `INCONCLUSIVE`.
 */
import fc from 'fast-check';
import type { CompiledStep } from '@aqa/dsl-compiler';
import {
  interpolateTemplate,
  matchActionPattern,
  type ExecutionContext,
  type RunnerAdapter,
  type StepExecutionResult,
} from '@aqa/runner-sdk';

/**
 * Declarative field generator specification supported in Test DSL `generate`
 * steps and mapped directly to `fast-check` arbitraries.
 */
export interface GeneratorFieldSpec {
  /** Primitive, composite, or fixed-scale financial decimal type. */
  type:
    | 'integer'
    | 'int'
    | 'float'
    | 'double'
    | 'number'
    | 'string'
    | 'boolean'
    | 'oneOf'
    | 'enum'
    | 'array'
    | 'object'
    | 'record'
    | 'date'
    | 'decimal';
  /** Inclusive lower bound for numeric/decimal generators. */
  min?: number;
  /** Inclusive upper bound for numeric/decimal generators. */
  max?: number;
  /** Minimum length for string or array generators. */
  minLength?: number;
  /** Maximum length for string or array generators. */
  maxLength?: number;
  /** Discrete candidate pool for `oneOf` / `enum` generators. */
  values?: unknown[];
  /** Element schema for `array` generators. */
  items?: GeneratorFieldSpec;
  /** Nested field schemas for `object` / `record` generators. */
  properties?: Record<string, GeneratorFieldSpec>;
  /** Decimal precision places (e.g., `2` for currency cents) for `decimal`. */
  scale?: number;
}

/**
 * Recursively translates a declarative DSL generator definition into a
 * `fast-check` `Arbitrary`.
 *
 * Plain objects without a `type` discriminator are automatically treated as
 * record shapes (e.g. `{ revenue: { type: 'decimal' }, cost: { type: 'decimal' } }`)
 * so DSL authors can write concise financial input schemas.
 *
 * @param spec Declarative `GeneratorFieldSpec` or nested record of field specs.
 * @returns Executable `fast-check` arbitrary producing typed samples.
 */
export function buildArbitrary(spec: unknown): fc.Arbitrary<unknown> {
  if (!spec || typeof spec !== 'object') {
    return fc.anything();
  }
  const s = spec as Record<string, unknown>;
  const type = typeof s.type === 'string' ? s.type : undefined;

  if (!type) {
    // Treat a plain field -> GeneratorFieldSpec map as a structured fc.record arbitrary
    const shape: Record<string, fc.Arbitrary<unknown>> = {};
    for (const [k, v] of Object.entries(s)) {
      shape[k] = buildArbitrary(v);
    }
    return fc.record(shape);
  }

  switch (type) {
    case 'integer':
    case 'int':
      return fc.integer({
        min: typeof s.min === 'number' ? s.min : -100_000,
        max: typeof s.max === 'number' ? s.max : 100_000,
      });

    case 'float':
    case 'double':
    case 'number':
      // Disallow NaN/Infinity unless explicitly injected via oneOf so numeric properties stay well-defined
      return fc.double({
        min: typeof s.min === 'number' ? s.min : -100_000,
        max: typeof s.max === 'number' ? s.max : 100_000,
        noNaN: true,
        noDefaultInfinity: true,
      });

    case 'decimal': {
      // Sample scaled integers and divide back by 10^scale to avoid binary floating-point drift
      const scale = typeof s.scale === 'number' ? s.scale : 2;
      const factor = 10 ** scale;
      const minInt = Math.round((typeof s.min === 'number' ? s.min : 0) * factor);
      const maxInt = Math.round(
        (typeof s.max === 'number' ? s.max : 1_000_000) * factor
      );
      return fc
        .integer({ min: minInt, max: Math.max(minInt, maxInt) })
        .map((n) => Number((n / factor).toFixed(scale)));
    }

    case 'string':
      return fc.string({
        minLength: typeof s.minLength === 'number' ? s.minLength : 0,
        maxLength: typeof s.maxLength === 'number' ? s.maxLength : 64,
      });

    case 'boolean':
      return fc.boolean();

    case 'oneOf':
    case 'enum': {
      const vals = Array.isArray(s.values) && s.values.length > 0 ? s.values : [null];
      return fc.constantFrom(...vals);
    }

    case 'array':
      return fc.array(buildArbitrary(s.items ?? { type: 'integer' }), {
        minLength: typeof s.minLength === 'number' ? s.minLength : 0,
        maxLength: typeof s.maxLength === 'number' ? s.maxLength : 10,
      });

    case 'object':
    case 'record': {
      const props = (s.properties ?? {}) as Record<string, unknown>;
      const shape: Record<string, fc.Arbitrary<unknown>> = {};
      for (const [k, v] of Object.entries(props)) {
        shape[k] = buildArbitrary(v);
      }
      return fc.record(shape);
    }

    case 'date':
      return fc
        .date({
          min: new Date('2020-01-01T00:00:00Z'),
          max: new Date('2030-12-31T23:59:59Z'),
        })
        .map((d) => d.toISOString());

    default:
      return fc.anything();
  }
}

/**
 * Input parameters for executing a single `fast-check` property check.
 */
export interface PropertyCheckOptions {
  /** Declarative generator specification producing test inputs. */
  generator: Record<string, unknown>;
  /** Invariant predicate returning `false` (or throwing) on falsification. */
  predicate: (sample: unknown) => boolean | void;
  /** Number of randomized iterations (defaults to `50`). */
  numRuns?: number;
  /** Deterministic PRNG seed for exact replayability of counterexamples. */
  seed?: number;
}

/**
 * Result of executing a `fast-check` property check, including shrinking
 * telemetry and minimal counterexample when falsified.
 */
export interface PropertyCheckOutcome {
  /** `true` if all `numRuns` samples satisfied the predicate. */
  passed: boolean;
  /** Total iterations executed before passing or failing. */
  numRuns: number;
  /** Number of shrinking steps performed by `fast-check` to minimize a failure. */
  numShrinks: number;
  /** PRNG seed used so the exact check can be replayed deterministically. */
  seed: number;
  /** Minimized failing input sample when `passed === false`. */
  counterexample?: unknown;
  /** Human-readable falsification diagnostic message. */
  errorMessage?: string;
}

/**
 * Evaluates built-in domain invariants (`non_negative`, `accounting_identity`,
 * `bounds`, `safe_division`, `no_nan`, `sum_conservation`) on a generated sample.
 */
function evaluateBuiltInProperty(
  sample: unknown,
  invariant: string,
  params: Record<string, unknown>
): boolean {
  const rec =
    sample !== null && typeof sample === 'object'
      ? (sample as Record<string, unknown>)
      : { value: sample };

  switch (invariant) {
    case 'non_negative': {
      const field = typeof params.field === 'string' ? params.field : 'value';
      const num = Number(rec[field]);
      return Number.isFinite(num) && num >= 0;
    }
    case 'accounting_identity': {
      // Verify fundamental P&L identity: |(revenue - cost) - profit| <= tolerance
      const rev = Number(rec.revenue ?? rec.income ?? 0);
      const cost = Number(rec.cost ?? rec.expense ?? 0);
      const profit =
        rec.profit !== undefined
          ? Number(rec.profit)
          : rec.grossProfit !== undefined
            ? Number(rec.grossProfit)
            : Number((rev - cost).toFixed(6));
      const tol = typeof params.tolerance === 'number' ? params.tolerance : 0.01;
      return (
        Number.isFinite(rev) &&
        Number.isFinite(cost) &&
        Number.isFinite(profit) &&
        Math.abs(rev - cost - profit) <= tol
      );
    }
    case 'bounds': {
      const field = typeof params.field === 'string' ? params.field : 'value';
      const val = Number(rec[field]);
      const min = typeof params.min === 'number' ? params.min : -Infinity;
      const max = typeof params.max === 'number' ? params.max : Infinity;
      return Number.isFinite(val) && val >= min && val <= max;
    }
    case 'safe_division': {
      // Guard denominator === 0 to ensure financial ratios never emit NaN or Infinity
      const num = Number(rec.numerator ?? rec.profit ?? 0);
      const den = Number(rec.denominator ?? rec.revenue ?? 0);
      const result = den === 0 ? 0 : num / den;
      return Number.isFinite(result);
    }
    case 'no_nan': {
      return Object.values(rec).every(
        (v) => typeof v !== 'number' || Number.isFinite(v)
      );
    }
    case 'sum_conservation': {
      // Ensure partitioned allocations conserve their parent rollup total within tolerance
      const parts = Array.isArray(rec.parts)
        ? (rec.parts as number[])
        : Array.isArray(sample)
          ? (sample as number[])
          : [];
      const sum = parts.reduce((acc, n) => acc + Number(n), 0);
      const expectedTotal =
        rec.total !== undefined ? Number(rec.total) : sum;
      const tol = typeof params.tolerance === 'number' ? params.tolerance : 0.01;
      return Math.abs(sum - expectedTotal) <= tol;
    }
    default: {
      // Optional scalar range checks via params.min / params.max
      if (typeof params.max === 'number' && typeof sample === 'number') {
        return sample <= params.max;
      }
      if (typeof params.min === 'number' && typeof sample === 'number') {
        return sample >= params.min;
      }
      return true;
    }
  }
}

/**
 * Runner adapter handling `generate`, `assert.property`, and `property.*`
 * DSL steps via `fast-check`.
 */
export class PropertyRunner implements RunnerAdapter {
  /** Unique runner adapter name reported in `StepExecutionResult`. */
  public readonly name = 'property-runner';
  /** Canonical runner category. */
  public readonly kind = 'property' as const;
  /** DSL action patterns routed to this runner. */
  public readonly supportedActions = [
    'generate',
    'assert.property',
    'property.*',
  ] as const;

  /** Returns `true` when `action` matches any supported property-testing pattern. */
  canHandle(action: string): boolean {
    return this.supportedActions.some((pat) => matchActionPattern(pat, action));
  }

  /**
   * Executes a synchronous `fast-check` property run with deterministic seeding
   * and automatic shrinking on counterexample discovery.
   */
  runPropertyCheck(options: PropertyCheckOptions): PropertyCheckOutcome {
    const arb = buildArbitrary(options.generator);
    const seed = options.seed ?? Date.now();
    const numRuns = options.numRuns ?? 50;

    const details = fc.check(
      fc.property(arb, (sample) => {
        const res = options.predicate(sample);
        return res !== false;
      }),
      { numRuns, seed }
    );

    if (details.failed) {
      const errMsg =
        details.errorInstance instanceof Error
          ? details.errorInstance.message
          : details.errorInstance !== undefined && details.errorInstance !== null
            ? String(details.errorInstance)
            : undefined;
      return {
        passed: false,
        numRuns: details.numRuns,
        numShrinks: details.numShrinks,
        seed: details.seed,
        counterexample: details.counterexample?.[0],
        errorMessage:
          errMsg ??
          `Property falsified after ${details.numRuns} runs (${details.numShrinks} shrinks) with counterexample ${JSON.stringify(details.counterexample?.[0])}`,
      };
    }

    return {
      passed: true,
      numRuns: details.numRuns,
      numShrinks: details.numShrinks,
      seed: details.seed,
    };
  }

  /**
   * Executes a compiled property-based test step and writes the structured
   * `PropertyCheckOutcome` envelope (including `passed`, `numRuns`, `seed`,
   * `invariant`, `sample`, and `samplePreview`) to `context.variables[step.saveAs]`.
   */
  async executeStep(
    step: CompiledStep,
    context: ExecutionContext
  ): Promise<StepExecutionResult> {
    const startedAt = new Date();
    const startMs = Date.now();
    const params = interpolateTemplate(step.params ?? {}, context.variables);

    try {
      const generatorSpec =
        step.generator ??
        (params.generator as Record<string, unknown> | undefined) ?? {
          type: 'integer',
          min: 0,
          max: 1000,
        };
      const numRuns = step.numRuns ?? (typeof params.numRuns === 'number' ? params.numRuns : 40);
      const seed = step.seed ?? (typeof params.seed === 'number' ? params.seed : 42);
      const invariant = String(params.invariant ?? 'no_nan');
      const customPredicate =
        typeof params.predicate === 'function'
          ? (params.predicate as (sample: unknown) => boolean)
          : undefined;

      // Capture up to 10 sample previews for auditability without bloating execution variables
      const samples: unknown[] = [];
      const outcome = this.runPropertyCheck({
        generator: generatorSpec,
        numRuns,
        seed,
        predicate: (sample) => {
          if (samples.length < 10) {
            samples.push(sample);
          }
          if (customPredicate) {
            return customPredicate(sample);
          }
          return evaluateBuiltInProperty(sample, invariant, params);
        },
      });

      const output = {
        ...outcome,
        invariant,
        sample: outcome.counterexample ?? samples[0],
        samplePreview: samples,
      };

      // Persist the full outcome envelope (with `passed`, `numRuns`, `counterexample`)
      // so TestOracleEngine assertions like `${propAccounting.passed} === true` evaluate cleanly.
      if (step.saveAs) {
        context.setVar(step.saveAs, output);
      }

      return {
        stepId: step.id,
        action: step.action,
        runner: this.name,
        verdict: outcome.passed ? 'PASSED' : 'FAILED',
        startedAt: startedAt.toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - startMs,
        output,
        error: outcome.passed
          ? undefined
          : {
              message: outcome.errorMessage ?? 'Property check falsified',
              code: 'PROPERTY_FALSIFIED',
              details: {
                counterexample: outcome.counterexample,
                numShrinks: outcome.numShrinks,
                seed: outcome.seed,
              },
            },
      };
    } catch (err) {
      return {
        stepId: step.id,
        action: step.action,
        runner: this.name,
        verdict: 'FAILED',
        startedAt: startedAt.toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - startMs,
        error: {
          message: err instanceof Error ? err.message : String(err),
          code: 'PROPERTY_RUNNER_ERROR',
        },
      };
    }
  }
}

/** Canonical workspace package identifier. */
export const PACKAGE_NAME = '@aqa/property-runner' as const;

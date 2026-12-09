import { verifyFrozenExpectations, type CompiledExecutionPlan } from '@aqa/dsl-compiler';
import type { TestAssertionSpec } from '@aqa/test-dsl';

/**
 * Fatal integrity error thrown whenever runtime assertions, requirements, or rules
 * deviate from the SHA-256 `frozenExpectationHash` sealed at DSL compile time.
 */
export class FrozenExpectationViolationError extends Error {
  public readonly code = 'FROZEN_EXPECTATION_VIOLATION' as const;
  public readonly expectedHash: string;
  public readonly actualHash: string;
  public readonly violations: string[];

  constructor(params: {
    expectedHash: string;
    actualHash: string;
    violations: string[];
    message?: string;
  }) {
    const defaultMsg =
      params.message ??
      `Frozen expectation integrity check failed (${params.violations.join('; ')})`;
    super(defaultMsg);
    this.name = 'FrozenExpectationViolationError';
    this.expectedHash = params.expectedHash;
    this.actualHash = params.actualHash;
    this.violations = params.violations;
  }
}

/**
 * Thrown by {@link interpolateTemplate} when `missingBehavior: 'throw'` is configured
 * and a `${variable.path}` token cannot be resolved in the active {@link ExecutionContext}.
 */
export class TemplateInterpolationError extends Error {
  public readonly code = 'TEMPLATE_INTERPOLATION_ERROR' as const;
  public readonly variablePath: string;

  constructor(variablePath: string, message?: string) {
    super(message ?? `Unresolved template variable: \${${variablePath}}`);
    this.name = 'TemplateInterpolationError';
    this.variablePath = variablePath;
  }
}

/**
 * Runtime guard called before step execution and oracle verdict computation to assert
 * that no assertion or expectation metadata was altered after compilation.
 * Throws {@link FrozenExpectationViolationError} on any SHA-256 mismatch.
 */
export function assertFrozenExpectationsIntact(
  plan: CompiledExecutionPlan,
  assertions: readonly TestAssertionSpec[] = plan.assertions,
  context?: { requirements?: readonly string[]; rules?: readonly string[] }
): void {
  const check = verifyFrozenExpectations(plan, assertions, context);
  if (!check.valid) {
    throw new FrozenExpectationViolationError({
      expectedHash: check.expectedHash,
      actualHash: check.actualHash,
      violations: check.violations,
    });
  }
}

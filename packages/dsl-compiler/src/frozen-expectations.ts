import { createHash, timingSafeEqual } from 'node:crypto';
import type { TestAssertionSpec } from '@aqa/test-dsl';

/**
 * Expectation surface hashed into `frozenExpectationHash` upon compilation.
 *
 * Security / anti-cheating invariant: once a test case is compiled, any modification
 * to its oracle assertions, linked requirements, or linked business rules — including
 * downgrading a P0 assertion to P2, flipping `hardFail` to `false`, or weakening an
 * expected value — invalidates the SHA-256 digest and aborts execution before verdicts
 * can be forged.
 */
export interface FrozenExpectationPayload {
  assertions: readonly TestAssertionSpec[];
  requirements: readonly string[];
  rules: readonly string[];
}

/**
 * Deterministic, presentation-stripped assertion representation used as input to
 * SHA-256 hashing. Volatile display fields (`name`, `message`) are intentionally omitted
 * so harmless phrasing tweaks do not break hashes while semantic fields remain locked.
 */
export interface CanonicalAssertionRecord {
  id: string;
  type: string;
  layer: string;
  priority: string;
  target: string;
  expected: unknown;
  ruleId?: string;
  requirementId?: string;
  hardFail: boolean;
  config?: Record<string, unknown>;
}

/**
 * Integrity verification result returned by {@link verifyFrozenExpectations}.
 */
export interface FrozenExpectationCheckResult {
  /** `true` iff the constant-time SHA-256 comparison matched identically. */
  valid: boolean;
  expectedHash: string;
  actualHash: string;
  /** Human-readable field-level tampering diagnostics when {@link valid} is `false`. */
  violations: string[];
}

/**
 * Deterministic canonical JSON serializer that recursively sorts object keys and
 * strips `undefined` properties so structurally identical payloads always produce
 * byte-identical SHA-256 hashes across JS engines and serialization orders.
 */
export function canonicalizeJson(value: unknown): string {
  if (value === null || typeof value !== 'object') {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return `[${value.map((item) => canonicalizeJson(item)).join(',')}]`;
  }
  const record = value as Record<string, unknown>;
  const keys = Object.keys(record)
    .filter((k) => record[k] !== undefined)
    .sort();
  const entries = keys.map(
    (k) => `${JSON.stringify(k)}:${canonicalizeJson(record[k])}`
  );
  return `{${entries.join(',')}}`;
}

/**
 * Projects a {@link TestAssertionSpec} onto its immutable semantic fields
 * (`id`, `type`, `layer`, `priority`, `target`, `expected`, `hardFail`, `ruleId`,
 * `requirementId`, `config`) prior to canonical hashing.
 */
export function normalizeAssertionForFreeze(
  assertion: TestAssertionSpec
): CanonicalAssertionRecord {
  const normalized: CanonicalAssertionRecord = {
    id: assertion.id,
    type: assertion.type,
    layer: assertion.layer,
    priority: assertion.priority,
    target: assertion.target,
    expected: assertion.expected ?? null,
    hardFail: assertion.hardFail ?? true,
  };
  if (assertion.ruleId !== undefined) {
    normalized.ruleId = assertion.ruleId;
  }
  if (assertion.requirementId !== undefined) {
    normalized.requirementId = assertion.requirementId;
  }
  if (assertion.config !== undefined) {
    normalized.config = assertion.config;
  }
  return normalized;
}

/**
 * Normalizes and sorts assertions (by `id`), requirements, and rule IDs so set-order
 * permutations cannot trigger false hash mismatches.
 */
export function buildCanonicalExpectationPayload(
  payload: FrozenExpectationPayload
): {
  assertions: CanonicalAssertionRecord[];
  requirements: string[];
  rules: string[];
} {
  const assertions = [...payload.assertions]
    .map(normalizeAssertionForFreeze)
    .sort((a, b) => a.id.localeCompare(b.id));
  const requirements = Array.from(new Set(payload.requirements)).sort();
  const rules = Array.from(new Set(payload.rules)).sort();
  return { assertions, requirements, rules };
}

/**
 * Computes the 64-character lowercase hexadecimal SHA-256 digest locking a test plan's
 * assertions, requirements, and business rule references against runtime tampering.
 */
export function computeFrozenExpectationHash(
  payload: FrozenExpectationPayload
): string {
  const canonical = buildCanonicalExpectationPayload(payload);
  const serialized = canonicalizeJson(canonical);
  return createHash('sha256').update(serialized, 'utf8').digest('hex');
}

/** Constant-time UTF-8 digest comparison via `crypto.timingSafeEqual`. */
function safeHashEquals(a: string, b: string): boolean {
  const bufA = Buffer.from(a, 'utf8');
  const bufB = Buffer.from(b, 'utf8');
  if (bufA.length !== bufB.length) {
    return false;
  }
  return timingSafeEqual(bufA, bufB);
}

/**
 * Recursively applies `Object.freeze` to an object graph so in-process runners or
 * plugins receive a TypeError if they attempt to mutate frozen expectation payloads.
 */
export function deepFreeze<T>(obj: T): Readonly<T> {
  if (obj === null || typeof obj !== 'object') {
    return obj;
  }
  Object.freeze(obj);
  for (const val of Object.values(obj as Record<string, unknown>)) {
    if (val !== null && typeof val === 'object' && !Object.isFrozen(val)) {
      deepFreeze(val);
    }
  }
  return obj;
}

/**
 * Produces exact, human-readable tampering diagnostics comparing the originally
 * compiled expectation payload against the runtime payload presented to the oracle.
 */
export function diffFrozenExpectations(
  expected: FrozenExpectationPayload,
  actual: FrozenExpectationPayload
): string[] {
  const violations: string[] = [];

  const expReqs = new Set(expected.requirements);
  const actReqs = new Set(actual.requirements);
  for (const r of expReqs) {
    if (!actReqs.has(r)) {
      violations.push(`Requirement '${r}' was removed from expectations`);
    }
  }
  for (const r of actReqs) {
    if (!expReqs.has(r)) {
      violations.push(`Unexpected requirement '${r}' was injected into expectations`);
    }
  }

  const expRules = new Set(expected.rules);
  const actRules = new Set(actual.rules);
  for (const r of expRules) {
    if (!actRules.has(r)) {
      violations.push(`Business rule '${r}' was removed from expectations`);
    }
  }
  for (const r of actRules) {
    if (!expRules.has(r)) {
      violations.push(`Unexpected business rule '${r}' was injected into expectations`);
    }
  }

  const expMap = new Map(
    expected.assertions.map((a) => [a.id, normalizeAssertionForFreeze(a)])
  );
  const actMap = new Map(
    actual.assertions.map((a) => [a.id, normalizeAssertionForFreeze(a)])
  );

  for (const [id, expAssertion] of expMap.entries()) {
    const actAssertion = actMap.get(id);
    if (!actAssertion) {
      violations.push(`Assertion '${id}' was removed`);
      continue;
    }
    if (expAssertion.priority !== actAssertion.priority) {
      violations.push(
        `Assertion '${id}' priority changed from ${expAssertion.priority} to ${actAssertion.priority}`
      );
    }
    if (expAssertion.layer !== actAssertion.layer) {
      violations.push(
        `Assertion '${id}' layer changed from ${expAssertion.layer} to ${actAssertion.layer}`
      );
    }
    if (expAssertion.type !== actAssertion.type) {
      violations.push(
        `Assertion '${id}' type changed from '${expAssertion.type}' to '${actAssertion.type}'`
      );
    }
    if (expAssertion.target !== actAssertion.target) {
      violations.push(
        `Assertion '${id}' target changed from '${expAssertion.target}' to '${actAssertion.target}'`
      );
    }
    if (expAssertion.hardFail !== actAssertion.hardFail) {
      violations.push(
        `Assertion '${id}' hardFail changed from ${String(expAssertion.hardFail)} to ${String(actAssertion.hardFail)}`
      );
    }
    if (
      canonicalizeJson(expAssertion.expected) !==
      canonicalizeJson(actAssertion.expected)
    ) {
      violations.push(`Assertion '${id}' expected value was modified`);
    }
    if (
      canonicalizeJson(expAssertion.config ?? null) !==
      canonicalizeJson(actAssertion.config ?? null)
    ) {
      violations.push(`Assertion '${id}' config was modified`);
    }
    if (expAssertion.ruleId !== actAssertion.ruleId) {
      violations.push(
        `Assertion '${id}' ruleId changed from '${expAssertion.ruleId ?? ''}' to '${actAssertion.ruleId ?? ''}'`
      );
    }
    if (expAssertion.requirementId !== actAssertion.requirementId) {
      violations.push(
        `Assertion '${id}' requirementId changed from '${expAssertion.requirementId ?? ''}' to '${actAssertion.requirementId ?? ''}'`
      );
    }
  }

  for (const id of actMap.keys()) {
    if (!expMap.has(id)) {
      violations.push(`Unexpected assertion '${id}' was added after compilation`);
    }
  }

  return violations;
}

/**
 * Verifies at runtime (before and during oracle evaluation) that the assertions,
 * requirements, and rules being evaluated match the plan's SHA-256 `frozenExpectationHash`.
 * Returns field-level {@link FrozenExpectationCheckResult.violations} on any mismatch.
 */
export function verifyFrozenExpectations(
  plan: {
    frozenExpectationHash: string;
    frozenExpectations: Readonly<FrozenExpectationPayload>;
  },
  assertions: readonly TestAssertionSpec[],
  context?: {
    requirements?: readonly string[];
    rules?: readonly string[];
  }
): FrozenExpectationCheckResult {
  const actualPayload: FrozenExpectationPayload = {
    assertions,
    requirements: context?.requirements ?? plan.frozenExpectations.requirements,
    rules: context?.rules ?? plan.frozenExpectations.rules,
  };
  const actualHash = computeFrozenExpectationHash(actualPayload);
  const valid = safeHashEquals(plan.frozenExpectationHash, actualHash);
  const violations = valid
    ? []
    : diffFrozenExpectations(plan.frozenExpectations, actualPayload);

  if (!valid && violations.length === 0) {
    violations.push('Frozen expectation hash mismatch detected');
  }

  return {
    valid,
    expectedHash: plan.frozenExpectationHash,
    actualHash,
    violations,
  };
}

import { parse as parseYaml, stringify as stringifyYaml } from 'yaml';
import type { ZodIssue } from 'zod';
import {
  TestDslDocumentSchema,
  type TestDslDocument,
  type TestStep,
} from './schema';

/**
 * Structured validation exception thrown by {@link parseTestDsl} when raw YAML/JSON
 * fails syntax parsing or violates the {@link TestDslDocumentSchema} contract.
 */
export class DslValidationError extends Error {
  /** Underlying Zod validation issues with exact field paths for editor/CLI diagnostics. */
  public readonly issues: ZodIssue[];

  constructor(message: string, issues: ZodIssue[] = []) {
    super(message);
    this.name = 'DslValidationError';
    this.issues = issues;
  }
}

/**
 * Non-throwing parse envelope returned by {@link safeParseTestDsl}.
 */
export interface SafeParseTestDslResult {
  success: boolean;
  data?: TestDslDocument;
  error?: DslValidationError;
}

/**
 * Decodes raw string input (JSON or YAML 1.2) or passes through an already-parsed
 * plain object prior to Zod schema validation.
 */
function parseRawInput(yamlOrJson: string | unknown): unknown {
  if (typeof yamlOrJson !== 'string') {
    return yamlOrJson;
  }
  const trimmed = yamlOrJson.trim();
  if (!trimmed) {
    throw new DslValidationError('Test DSL input is empty');
  }
  if (trimmed.startsWith('{')) {
    try {
      return JSON.parse(trimmed);
    } catch {
      // Fall back to YAML parser (YAML 1.2 is a superset of JSON)
    }
  }
  try {
    return parseYaml(trimmed);
  } catch (err) {
    throw new DslValidationError(
      `Failed to parse Test DSL YAML/JSON: ${err instanceof Error ? err.message : String(err)}`
    );
  }
}

/**
 * Parses and strictly validates a Unified Test DSL document from YAML, JSON, or an
 * in-memory object. Throws {@link DslValidationError} with path-scoped messages on error.
 */
export function parseTestDsl(yamlOrJson: string | unknown): TestDslDocument {
  const raw = parseRawInput(yamlOrJson);
  const parsed = TestDslDocumentSchema.safeParse(raw);
  if (!parsed.success) {
    const details = parsed.error.issues
      .map((i) => `${i.path.join('.') || '<root>'}: ${i.message}`)
      .join('; ');
    throw new DslValidationError(`Invalid Test DSL: ${details}`, parsed.error.issues);
  }
  return parsed.data;
}

/**
 * Safe, non-throwing variant of {@link parseTestDsl} suitable for REST API validation
 * and LLM self-repair loops.
 */
export function safeParseTestDsl(
  yamlOrJson: string | unknown
): SafeParseTestDslResult {
  try {
    const data = parseTestDsl(yamlOrJson);
    return { success: true, data };
  } catch (err) {
    const error =
      err instanceof DslValidationError
        ? err
        : new DslValidationError(err instanceof Error ? err.message : String(err));
    return { success: false, error };
  }
}

/**
 * Validates and serializes a {@link TestDslDocument} into canonical 2-space indented YAML
 * (120-column line width) for database persistence, version diffing, and human review.
 */
export function serializeTestDslToYaml(dsl: TestDslDocument): string {
  const validated = TestDslDocumentSchema.parse(dsl);
  return stringifyYaml(validated, {
    lineWidth: 120,
    indent: 2,
  });
}

/**
 * Performs a depth-first pre-order traversal over a step tree (including nested
 * `repeat`/`generate` `.steps` and `parallel` `.branches`), returning a flat array
 * useful for static inspection, step counting, and delta-debugging shrinkers.
 */
export function flattenTestSteps(steps: readonly TestStep[]): TestStep[] {
  const out: TestStep[] = [];
  const visit = (list: readonly TestStep[]) => {
    for (const step of list) {
      out.push(step);
      if (step.steps && step.steps.length > 0) {
        visit(step.steps);
      }
      if (step.branches && step.branches.length > 0) {
        for (const branch of step.branches) {
          visit(branch);
        }
      }
    }
  };
  visit(steps);
  return out;
}

import { randomUUID } from 'node:crypto';
import { TemplateInterpolationError } from './errors';

/**
 * Options controlling how {@link interpolateTemplate} resolves missing variables,
 * preserves non-string JSON types, and looks up `env.*` values.
 */
export interface InterpolateOptions {
  /**
   * 'keep' leaves unresolved ${var} tokens intact (default),
   * 'empty' replaces them with empty string,
   * 'throw' throws TemplateInterpolationError.
   */
  missingBehavior?: 'keep' | 'empty' | 'throw';
  /**
   * When true, even an exact "${var}" string returns a stringified result
   * instead of preserving non-string types (number, boolean, object, array).
   */
  stringifyAll?: boolean;
  /**
   * Optional env lookup map; defaults to process.env.
   */
  env?: Record<string, string | undefined>;
}

/** Matches a string consisting solely of a single `${path}` expression (enables native type preservation). */
const EXACT_TEMPLATE_REGEX =
  /^\$\{([a-zA-Z_][a-zA-Z0-9_.-]*(?:\[\d+\][a-zA-Z0-9_.-]*)*)\}$/;

/** Matches embedded `${path}` placeholders inside larger strings (interpolated as formatted text). */
const INLINE_TEMPLATE_REGEX =
  /\$\{([a-zA-Z_][a-zA-Z0-9_.-]*(?:\[\d+\][a-zA-Z0-9_.-]*)*)\}/g;

/** Normalizes either a `Map` or plain record into a lookup object without mutating the caller's map. */
function normalizeSource(
  vars: Record<string, unknown> | Map<string, unknown>
): Record<string, unknown> {
  if (vars instanceof Map) {
    return Object.fromEntries(vars.entries());
  }
  return vars;
}

/**
 * Resolves a dotted/indexed expression (`order.items[0].amount`, `env.API_URL`, `now`, `uuid`)
 * against runtime execution variables and process environment. Returns `{ found: false }`
 * rather than throwing so callers can distinguish absent keys from explicit `undefined`/`null`.
 */
export function resolveVariablePath(
  pathExpr: string,
  vars: Record<string, unknown> | Map<string, unknown>,
  env: Record<string, string | undefined> = process.env
): { found: boolean; value: unknown } {
  if (pathExpr === 'now') {
    return { found: true, value: new Date().toISOString() };
  }
  if (pathExpr === 'uuid') {
    return { found: true, value: randomUUID() };
  }

  const source = normalizeSource(vars);

  // Direct flat key match (e.g. if caller set "env.baseUrl" literally)
  if (Object.prototype.hasOwnProperty.call(source, pathExpr)) {
    return { found: true, value: source[pathExpr] };
  }

  // Split path segments including array indices like items[0].id
  const segments = pathExpr
    .replace(/\[(\d+)\]/g, '.$1')
    .split('.')
    .filter(Boolean);

  if (segments.length === 0) {
    return { found: false, value: undefined };
  }

  // Handle env.* lookup: check vars.env first, then process.env
  if (segments[0] === 'env' && segments.length >= 2) {
    const envObj = source.env;
    if (envObj && typeof envObj === 'object') {
      let cur: unknown = envObj;
      let ok = true;
      for (const seg of segments.slice(1)) {
        if (cur !== null && typeof cur === 'object' && seg in (cur as Record<string, unknown>)) {
          cur = (cur as Record<string, unknown>)[seg];
        } else {
          ok = false;
          break;
        }
      }
      if (ok) {
        return { found: true, value: cur };
      }
    }
    const envKey = segments.slice(1).join('.');
    if (env[envKey] !== undefined) {
      return { found: true, value: env[envKey] };
    }
    return { found: false, value: undefined };
  }

  let current: unknown = source;
  for (const segment of segments) {
    if (current === null || current === undefined) {
      return { found: false, value: undefined };
    }
    if (Array.isArray(current)) {
      const idx = Number(segment);
      if (!Number.isInteger(idx) || idx < 0 || idx >= current.length) {
        return { found: false, value: undefined };
      }
      current = current[idx];
    } else if (typeof current === 'object') {
      const rec = current as Record<string, unknown>;
      if (!Object.prototype.hasOwnProperty.call(rec, segment)) {
        return { found: false, value: undefined };
      }
      current = rec[segment];
    } else {
      return { found: false, value: undefined };
    }
  }

  return { found: true, value: current };
}

/** Converts a resolved runtime value into an inline string fragment for string templates. */
function formatInterpolatedSegment(value: unknown): string {
  if (value === null || value === undefined) {
    return '';
  }
  if (typeof value === 'object') {
    return JSON.stringify(value);
  }
  return String(value);
}

/**
 * Recursively interpolates `${var.path}` templates across strings, arrays, and objects.
 * When a string is an exact single placeholder like `"${order.amount}"` and `stringifyAll`
 * is false (default), the original runtime type (number, boolean, object, array) is preserved.
 */
export function interpolateTemplate<T>(
  value: T,
  vars: Record<string, unknown> | Map<string, unknown>,
  options: InterpolateOptions = {}
): T {
  const missingBehavior = options.missingBehavior ?? 'keep';
  const stringifyAll = options.stringifyAll ?? false;
  const env = options.env ?? process.env;

  const transform = (input: unknown): unknown => {
    if (typeof input === 'string') {
      const exactMatch = EXACT_TEMPLATE_REGEX.exec(input);
      if (exactMatch && !stringifyAll) {
        const expr = exactMatch[1];
        const resolved = resolveVariablePath(expr, vars, env);
        if (resolved.found) {
          return resolved.value;
        }
        if (missingBehavior === 'throw') {
          throw new TemplateInterpolationError(expr);
        }
        return missingBehavior === 'empty' ? '' : input;
      }

      INLINE_TEMPLATE_REGEX.lastIndex = 0;
      return input.replace(INLINE_TEMPLATE_REGEX, (fullMatch, expr: string) => {
        const resolved = resolveVariablePath(expr, vars, env);
        if (resolved.found) {
          return formatInterpolatedSegment(resolved.value);
        }
        if (missingBehavior === 'throw') {
          throw new TemplateInterpolationError(expr);
        }
        return missingBehavior === 'empty' ? '' : fullMatch;
      });
    }

    if (Array.isArray(input)) {
      return input.map((item) => transform(item));
    }

    if (input !== null && typeof input === 'object') {
      const result: Record<string, unknown> = {};
      for (const [k, v] of Object.entries(input as Record<string, unknown>)) {
        result[k] = transform(v);
      }
      return result;
    }

    return input;
  };

  return transform(value) as T;
}

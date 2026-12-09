/**
 * @module @aqa/policy-engine
 *
 * Mandatory runtime safety, security, and anti-tampering policy guardrails
 * enforced across all AQA runners, exploration agents, and oracle engines.
 *
 * Enforced security boundaries:
 * 1. **Read-Only SQL Guard (`assertReadOnlySql`)**: Lexer-sanitized static
 *    guard rejecting DML/DDL/DCL keywords, stacked statements, row-locking
 *    clauses, and MySQL conditional comment bypasses (`/*!50000 ... *\/`).
 * 2. **Host Allowlist Guard (`assertAllowedHost`)**: Prevents SSRF and
 *    accidental outbound requests to non-approved domains during exploration
 *    and API execution.
 * 3. **Execution Budget Guard (`assertBudgetWithinLimit`)**: Hard-caps wall
 *    clock duration, step counts, HTTP requests, token usage, and cost.
 * 4. **SHA-256 Frozen Expectation Guard (`assertFrozenExpectations`)**:
 *    Cryptographically verifies that compiled test assertions have never been
 *    weakened, deleted, or mutated after compilation.
 */
import {
  verifyFrozenExpectations,
  type CompiledExecutionPlan,
  type FrozenExpectationCheckResult,
  type FrozenExpectationPayload,
} from '@aqa/dsl-compiler';
import type { TestAssertionSpec } from '@aqa/test-dsl';

/**
 * Base error class raised whenever an agent or runner breaches a hard policy
 * boundary. Policy errors map to the `BLOCKED` test verdict (never `PASSED`).
 */
export class PolicyViolationError extends Error {
  /** Machine-readable policy violation identifier. */
  public readonly code: string;
  /** Structured diagnostic context explaining why the action was blocked. */
  public readonly details?: Record<string, unknown>;

  constructor(code: string, message: string, details?: Record<string, unknown>) {
    super(message);
    this.name = 'PolicyViolationError';
    this.code = code;
    this.details = details;
  }
}

/**
 * Raised when a SQL query violates strict read-only execution policy
 * (e.g., DML/DDL keywords, stacked queries, row locks, or file export clauses).
 */
export class ReadOnlySqlViolationError extends PolicyViolationError {
  /** Offending SQL statement text. */
  public readonly sql: string;
  /** Specific policy rule violated by the statement. */
  public readonly reason: string;

  constructor(sql: string, reason: string) {
    super('READ_ONLY_SQL_VIOLATION', `Read-only SQL policy violation: ${reason}`, {
      sql,
      reason,
    });
    this.name = 'ReadOnlySqlViolationError';
    this.sql = sql;
    this.reason = reason;
  }
}

/**
 * Raised when an HTTP request or browser navigation targets a host outside the
 * project's configured `allowedHosts` allowlist.
 */
export class HostNotAllowedError extends PolicyViolationError {
  /** Attempted target URL. */
  public readonly url: string;
  /** Extracted hostname from the attempted URL. */
  public readonly host: string;
  /** Active host allowlist patterns that rejected the target. */
  public readonly allowlist: readonly string[];

  constructor(url: string, host: string, allowlist: readonly string[]) {
    super(
      'HOST_NOT_ALLOWED',
      `Host '${host}' from '${url}' is not permitted by allowlist [${allowlist.join(', ')}]`,
      { url, host, allowlist }
    );
    this.name = 'HostNotAllowedError';
    this.url = url;
    this.host = host;
    this.allowlist = allowlist;
  }
}

/**
 * Raised when an execution or exploration loop exceeds any configured resource
 * budget ceiling (duration, steps, HTTP requests, tokens, cost, concurrency).
 */
export class BudgetExceededError extends PolicyViolationError {
  /** Name of the breached budget dimension. */
  public readonly metric: string;
  /** Observed consumption value. */
  public readonly actual: number;
  /** Configured maximum ceiling. */
  public readonly limit: number;

  constructor(metric: string, actual: number, limit: number) {
    super(
      'BUDGET_EXCEEDED',
      `Budget limit exceeded for '${metric}': usage ${actual} > limit ${limit}`,
      { metric, actual, limit }
    );
    this.name = 'BudgetExceededError';
    this.metric = metric;
    this.actual = actual;
    this.limit = limit;
  }
}

/**
 * Raised when the SHA-256 hash of runtime assertions diverges from the
 * immutable `frozenExpectationHash` sealed at DSL compilation time.
 */
export class FrozenExpectationViolationError extends Error {
  /** Constant machine-readable error code. */
  public readonly code = 'FROZEN_EXPECTATION_VIOLATION' as const;
  /** SHA-256 digest locked into the compiled plan. */
  public readonly expectedHash: string;
  /** SHA-256 digest recomputed from the runtime assertions. */
  public readonly actualHash: string;
  /** Specific mismatch reasons detected during verification. */
  public readonly violations: string[];

  constructor(params: {
    expectedHash: string;
    actualHash: string;
    violations: string[];
    message?: string;
  }) {
    super(
      params.message ??
        `Frozen expectation integrity check failed (${params.violations.join('; ')})`
    );
    this.name = 'FrozenExpectationViolationError';
    this.expectedHash = params.expectedHash;
    this.actualHash = params.actualHash;
    this.violations = params.violations;
  }
}

/**
 * Observed execution consumption metrics checked against `BudgetLimit`.
 */
export interface BudgetUsage {
  /** Elapsed wall-clock time in milliseconds. */
  durationMs?: number;
  /** Number of executed steps (alias for `stepsExecuted`). */
  steps?: number;
  /** Number of executed steps reported by `ExecutionContext`. */
  stepsExecuted?: number;
  /** Outbound HTTP requests issued (alias for `requestsMade`). */
  requests?: number;
  /** Outbound HTTP requests tracked by `ExecutionContext`. */
  requestsMade?: number;
  /** LLM tokens consumed. */
  tokens?: number;
  /** Estimated USD spend on model calls. */
  costUsd?: number;
  /** Active concurrent worker count. */
  concurrency?: number;
  /** Cumulative step retries performed. */
  retries?: number;
}

/**
 * Configured upper-bound ceilings for a run, test plan, or exploration session.
 */
export interface BudgetLimit {
  /** Maximum allowed wall-clock duration in milliseconds. */
  maxDurationMs?: number;
  /** Maximum number of executable steps. */
  maxSteps?: number;
  /** Maximum outbound HTTP/browser requests. */
  maxRequests?: number;
  /** Maximum LLM token consumption. */
  maxTokens?: number;
  /** Maximum USD model cost ceiling. */
  maxCostUsd?: number;
  /** Maximum parallel branches / workers. */
  maxConcurrency?: number;
  /** Maximum retry attempts permitted. */
  maxRetries?: number;
}

/**
 * Structural subset of `CompiledExecutionPlan` required to verify frozen
 * expectation SHA-256 integrity.
 */
export interface FrozenExpectationPlanLike {
  /** SHA-256 hex digest computed over canonicalized assertions, requirements, and rules. */
  frozenExpectationHash: string;
  /** Immutable expectation snapshot captured during compilation. */
  frozenExpectations: Readonly<FrozenExpectationPayload>;
  /** Active assertions attached to the plan. */
  assertions?: readonly TestAssertionSpec[];
}

/**
 * Leading SQL tokens explicitly whitelisted for read-only database oracle probes.
 */
const ALLOWED_LEADING_KEYWORDS = new Set([
  'SELECT',
  'SHOW',
  'EXPLAIN',
  'DESCRIBE',
  'DESC',
  'WITH',
]);

/**
 * Comprehensive blacklist of DML, DDL, DCL, transaction-control, and server
 * administration keywords forbidden anywhere inside a read-only oracle query.
 */
const FORBIDDEN_SQL_KEYWORDS = [
  'INSERT',
  'UPDATE',
  'DELETE',
  'DROP',
  'ALTER',
  'TRUNCATE',
  'CREATE',
  'REPLACE',
  'MERGE',
  'GRANT',
  'REVOKE',
  'CALL',
  'EXEC',
  'EXECUTE',
  'LOAD',
  'LOCK',
  'UNLOCK',
  'SET',
  'COPY',
  'VACUUM',
  'ATTACH',
  'DETACH',
  'PRAGMA',
  'DO',
  'RENAME',
  'HANDLER',
  'PREPARE',
  'DEALLOCATE',
  'COMMIT',
  'ROLLBACK',
  'SAVEPOINT',
  'KILL',
  'FLUSH',
  'RESET',
  'PURGE',
  'SHUTDOWN',
];

const FORBIDDEN_SQL_REGEX = new RegExp(
  `\\b(${FORBIDDEN_SQL_KEYWORDS.join('|')})\\b`,
  'i'
);

/**
 * Secondary clause-level guards catching read-syntax constructs that still
 * write files, create tables, or acquire exclusive row locks in MySQL/PostgreSQL.
 */
const FORBIDDEN_CLAUSE_REGEXES: Array<{ pattern: RegExp; reason: string }> = [
  {
    pattern: /\bINTO\s+(OUTFILE|DUMPFILE)\b/i,
    reason: 'SELECT INTO OUTFILE/DUMPFILE is forbidden',
  },
  {
    pattern: /\bSELECT\b[\s\S]*\bINTO\b/i,
    reason: 'SELECT ... INTO is forbidden in read-only mode',
  },
  {
    pattern: /\bFOR\s+(UPDATE|SHARE|NO\s+KEY\s+UPDATE|KEY\s+SHARE)\b/i,
    reason: 'Row-locking SELECT clauses are forbidden in read-only mode',
  },
  {
    pattern: /\bLOCK\s+IN\s+SHARE\s+MODE\b/i,
    reason: 'LOCK IN SHARE MODE is forbidden in read-only mode',
  },
  {
    pattern: /\bLOAD_FILE\s*\(/i,
    reason: 'LOAD_FILE() is forbidden in read-only mode',
  },
];

/**
 * Single-pass lexical sanitizer that strips SQL comments and empties string
 * literals while tracking unquoted semicolons.
 *
 * Why a dedicated state-machine lexer instead of naive regexes:
 * - Prevents false positives on valid queries like `WHERE status = 'DELETE'`.
 * - Prevents comment-splitting attacks like `SELECT 1 /* ... *\/ ; DELETE ...`.
 * - Exposes MySQL executable conditional comments (`/*!50000 DELETE ... *\/`)
 *   so hidden payloads are scanned identically to top-level SQL.
 */
function sanitizeSqlForInspection(rawSql: string): {
  sanitized: string;
  hasMultipleStatements: boolean;
} {
  let out = '';
  let i = 0;
  const len = rawSql.length;
  let inSingleQuote = false;
  let inDoubleQuote = false;
  let inBacktick = false;
  let hasSemicolonOutsideQuotes = false;
  let hasNonWsAfterSemicolon = false;

  while (i < len) {
    const ch = rawSql[i];
    const next = i + 1 < len ? rawSql[i + 1] : '';

    // Consume single-quoted SQL string literal contents (handling \' and '' escapes)
    if (inSingleQuote) {
      if (ch === '\\' && i + 1 < len) {
        i += 2;
        continue;
      }
      if (ch === "'" && next === "'") {
        i += 2;
        continue;
      }
      if (ch === "'") {
        inSingleQuote = false;
        out += "'";
      }
      i += 1;
      continue;
    }

    // Consume double-quoted string/identifier literal contents
    if (inDoubleQuote) {
      if (ch === '\\' && i + 1 < len) {
        i += 2;
        continue;
      }
      if (ch === '"' && next === '"') {
        i += 2;
        continue;
      }
      if (ch === '"') {
        inDoubleQuote = false;
        out += '"';
      }
      i += 1;
      continue;
    }

    // Preserve MySQL backtick-quoted identifiers intact
    if (inBacktick) {
      out += ch;
      if (ch === '`') {
        inBacktick = false;
      }
      i += 1;
      continue;
    }

    // Block comment /* ... */ (including MySQL conditional /*!50000 ... */)
    if (ch === '/' && next === '*') {
      // MySQL conditional comments /*! ... */ actually execute SQL inside them!
      if (i + 2 < len && rawSql[i + 2] === '!') {
        // Expose inner content to inspection by replacing comment markers with spaces
        out += ' ';
        i += 3;
        while (i < len && /[0-9]/.test(rawSql[i])) i += 1;
        continue;
      }
      const endIdx = rawSql.indexOf('*/', i + 2);
      if (endIdx === -1) {
        // Unterminated comment: treat rest as comment and replace with space
        out += ' ';
        break;
      }
      out += ' ';
      i = endIdx + 2;
      continue;
    }

    // Stray closing delimiter left over after exposing a MySQL conditional comment
    if (ch === '*' && next === '/') {
      out += ' ';
      i += 2;
      continue;
    }

    // ANSI single-line comment `-- ...`
    if (ch === '-' && next === '-') {
      const nl = rawSql.indexOf('\n', i + 2);
      out += ' ';
      if (nl === -1) break;
      i = nl + 1;
      continue;
    }

    // MySQL `#` single-line comment
    if (ch === '#') {
      const nl = rawSql.indexOf('\n', i + 1);
      out += ' ';
      if (nl === -1) break;
      i = nl + 1;
      continue;
    }

    if (ch === "'") {
      inSingleQuote = true;
      out += "'";
      if (hasSemicolonOutsideQuotes) hasNonWsAfterSemicolon = true;
      i += 1;
      continue;
    }

    if (ch === '"') {
      inDoubleQuote = true;
      out += '"';
      if (hasSemicolonOutsideQuotes) hasNonWsAfterSemicolon = true;
      i += 1;
      continue;
    }

    if (ch === '`') {
      inBacktick = true;
      out += ch;
      if (hasSemicolonOutsideQuotes) hasNonWsAfterSemicolon = true;
      i += 1;
      continue;
    }

    if (ch === ';') {
      if (hasSemicolonOutsideQuotes) {
        hasNonWsAfterSemicolon = true;
      }
      hasSemicolonOutsideQuotes = true;
      out += ';';
      i += 1;
      continue;
    }

    if (hasSemicolonOutsideQuotes && !/\s/.test(ch)) {
      hasNonWsAfterSemicolon = true;
    }

    out += ch;
    i += 1;
  }

  return {
    sanitized: out.trim(),
    hasMultipleStatements: hasSemicolonOutsideQuotes && hasNonWsAfterSemicolon,
  };
}

/**
 * Strictly enforces read-only SQL execution against target databases.
 * Rejects any non-`SELECT`/`SHOW`/`EXPLAIN`/`DESCRIBE`/`WITH`-`SELECT`
 * statement, stacked multi-statement queries, row-locking clauses, and any
 * DML/DDL/DCL keywords before a DB connection is ever opened.
 *
 * @param sql Raw SQL query string to validate.
 * @throws {ReadOnlySqlViolationError} If any write/lock/stacked syntax is detected.
 */
export function assertReadOnlySql(sql: string): void {
  if (typeof sql !== 'string' || sql.trim().length === 0) {
    throw new ReadOnlySqlViolationError(String(sql ?? ''), 'SQL statement is empty');
  }

  const { sanitized, hasMultipleStatements } = sanitizeSqlForInspection(sql);
  if (!sanitized) {
    throw new ReadOnlySqlViolationError(sql, 'SQL contains no executable statement');
  }

  if (hasMultipleStatements) {
    throw new ReadOnlySqlViolationError(
      sql,
      'Stacked multi-statement SQL separated by semicolons is forbidden'
    );
  }

  // Strip optional single trailing semicolon and leading parentheses (e.g. `(SELECT 1)`)
  const cleaned = sanitized.replace(/;\s*$/, '').replace(/^\(+\s*/, '').trim();
  const leadingMatch = /^([a-zA-Z_]+)/.exec(cleaned);
  const leadingKeyword = leadingMatch ? leadingMatch[1].toUpperCase() : '';

  if (!ALLOWED_LEADING_KEYWORDS.has(leadingKeyword)) {
    throw new ReadOnlySqlViolationError(
      sql,
      `Leading SQL keyword '${leadingKeyword || '<unknown>'}' is not allowed; only SELECT, SHOW, EXPLAIN, DESCRIBE, or read-only WITH CTE queries are permitted`
    );
  }

  const forbiddenMatch = FORBIDDEN_SQL_REGEX.exec(cleaned);
  if (forbiddenMatch) {
    throw new ReadOnlySqlViolationError(
      sql,
      `Forbidden DML/DDL/DCL keyword '${forbiddenMatch[1].toUpperCase()}' detected`
    );
  }

  for (const rule of FORBIDDEN_CLAUSE_REGEXES) {
    if (rule.pattern.test(cleaned)) {
      throw new ReadOnlySqlViolationError(sql, rule.reason);
    }
  }

  // CTEs (`WITH ...`) are only safe if they terminate in a read-only SELECT query
  if (leadingKeyword === 'WITH' && !/\bSELECT\b/i.test(cleaned)) {
    throw new ReadOnlySqlViolationError(
      sql,
      'WITH CTE must terminate in a read-only SELECT statement'
    );
  }
}

/**
 * Extracts normalized lowercase hostname, `host:port`, and optional origin
 * from a full URL or bare `host[:port]` string.
 */
function parseUrlHostAndPort(input: string): {
  hostname: string;
  hostWithPort: string;
  origin?: string;
} {
  const trimmed = input.trim();
  if (/^https?:\/\//i.test(trimmed)) {
    const parsed = new URL(trimmed);
    return {
      hostname: parsed.hostname.toLowerCase(),
      hostWithPort: parsed.host.toLowerCase(),
      origin: parsed.origin.toLowerCase(),
    };
  }
  const parsed = new URL(`http://${trimmed}`);
  return {
    hostname: parsed.hostname.toLowerCase(),
    hostWithPort: parsed.host.toLowerCase(),
  };
}

/**
 * Evaluates whether a parsed target URL matches a single allowlist pattern
 * (supporting `*`, exact origin, `host:port`, `*.domain.tld` wildcard, or bare hostname).
 */
function matchesAllowlistPattern(
  target: { hostname: string; hostWithPort: string; origin?: string },
  rawPattern: string
): boolean {
  const pattern = rawPattern.trim().toLowerCase();
  if (!pattern) return false;
  if (pattern === '*') return true;

  if (/^https?:\/\//i.test(pattern)) {
    try {
      const pUrl = new URL(pattern);
      if (target.origin && pUrl.origin.toLowerCase() === target.origin) {
        return true;
      }
      if (pUrl.port) {
        return target.hostWithPort === pUrl.host.toLowerCase();
      }
      return target.hostname === pUrl.hostname.toLowerCase();
    } catch {
      return false;
    }
  }

  // Wildcard subdomain rule `*.example.com` matches both subdomains and apex
  if (pattern.startsWith('*.')) {
    const suffix = pattern.slice(1); // includes leading dot
    const apex = pattern.slice(2);
    return target.hostname.endsWith(suffix) || target.hostname === apex;
  }

  if (pattern.includes(':')) {
    return target.hostWithPort === pattern;
  }

  return target.hostname === pattern;
}

/**
 * Verifies that `url` points to a host explicitly permitted by `allowlist`.
 * Fails closed whenever the URL is invalid or the allowlist is empty.
 *
 * @param url Target HTTP/HTTPS URL or host string.
 * @param allowlist Permitted hosts, origins, `host:port` pairs, or `*.domain` wildcards.
 * @throws {HostNotAllowedError} When the target host is not permitted.
 */
export function assertAllowedHost(url: string, allowlist: readonly string[]): void {
  if (!url || typeof url !== 'string') {
    throw new HostNotAllowedError(String(url ?? ''), '', allowlist);
  }
  let target: { hostname: string; hostWithPort: string; origin?: string };
  try {
    target = parseUrlHostAndPort(url);
  } catch {
    throw new HostNotAllowedError(url, '<invalid-url>', allowlist);
  }

  if (!Array.isArray(allowlist) || allowlist.length === 0) {
    throw new HostNotAllowedError(url, target.hostname, allowlist ?? []);
  }

  const allowed = allowlist.some((pattern) =>
    matchesAllowlistPattern(target, pattern)
  );
  if (!allowed) {
    throw new HostNotAllowedError(url, target.hostname, allowlist);
  }
}

/**
 * Asserts that every populated metric in `usage` remains within its
 * corresponding ceiling in `budget`.
 *
 * @param usage Current accumulated resource usage.
 * @param budget Active execution budget limits.
 * @throws {BudgetExceededError} On the first metric that strictly exceeds its limit.
 */
export function assertBudgetWithinLimit(
  usage: BudgetUsage,
  budget: BudgetLimit
): void {
  const checks: Array<{ metric: string; actual?: number; limit?: number }> = [
    { metric: 'durationMs', actual: usage.durationMs, limit: budget.maxDurationMs },
    {
      metric: 'steps',
      actual: usage.steps ?? usage.stepsExecuted,
      limit: budget.maxSteps,
    },
    {
      metric: 'requests',
      actual: usage.requests ?? usage.requestsMade,
      limit: budget.maxRequests,
    },
    { metric: 'tokens', actual: usage.tokens, limit: budget.maxTokens },
    { metric: 'costUsd', actual: usage.costUsd, limit: budget.maxCostUsd },
    {
      metric: 'concurrency',
      actual: usage.concurrency,
      limit: budget.maxConcurrency,
    },
    { metric: 'retries', actual: usage.retries, limit: budget.maxRetries },
  ];

  for (const check of checks) {
    if (
      check.actual !== undefined &&
      check.limit !== undefined &&
      check.actual > check.limit
    ) {
      throw new BudgetExceededError(check.metric, check.actual, check.limit);
    }
  }
}

/**
 * Cryptographically verifies that the assertions being evaluated match the
 * SHA-256 `frozenExpectationHash` sealed during DSL compilation.
 *
 * Prevents agents or post-processors from weakening assertions (`hardFail: false`,
 * loosening thresholds, dropping P0 checks) to fabricate passing test runs.
 *
 * @param plan Compiled plan carrying the original `frozenExpectationHash`.
 * @param assertions Optional override assertion list to validate against the hash.
 * @param context Optional requirements/rules lists included in the hash envelope.
 * @throws {FrozenExpectationViolationError} When any expectation tampering is detected.
 */
export function assertFrozenExpectations(
  plan: CompiledExecutionPlan | FrozenExpectationPlanLike,
  assertions?: readonly TestAssertionSpec[],
  context?: { requirements?: readonly string[]; rules?: readonly string[] }
): FrozenExpectationCheckResult {
  const effectiveAssertions = assertions ?? plan.assertions ?? plan.frozenExpectations.assertions;
  const result = verifyFrozenExpectations(plan, effectiveAssertions, context);
  if (!result.valid) {
    throw new FrozenExpectationViolationError({
      expectedHash: result.expectedHash,
      actualHash: result.actualHash,
      violations: result.violations,
    });
  }
  return result;
}

/**
 * Default policy settings injected into a `PolicyEngine` instance.
 */
export interface PolicyEngineOptions {
  /** Default host allowlist applied when callers omit an explicit allowlist. */
  allowedHosts?: string[];
  /** Default execution budget applied when callers omit explicit ceilings. */
  defaultBudget?: BudgetLimit;
  /** Reserves strict read-only SQL enforcement mode (always active). */
  strictReadOnlySql?: boolean;
}

/**
 * Stateful policy facade wrapping read-only SQL, host allowlist, budget, and
 * SHA-256 frozen-expectation checks for injection into runners and engines.
 */
export class PolicyEngine {
  private readonly options: PolicyEngineOptions;

  constructor(options: PolicyEngineOptions = {}) {
    this.options = options;
  }

  /** Static shortcut to `assertReadOnlySql`. */
  static assertReadOnlySql(sql: string): void {
    assertReadOnlySql(sql);
  }

  /** Static shortcut to `assertAllowedHost`. */
  static assertAllowedHost(url: string, allowlist: readonly string[]): void {
    assertAllowedHost(url, allowlist);
  }

  /** Static shortcut to `assertBudgetWithinLimit`. */
  static assertBudgetWithinLimit(usage: BudgetUsage, budget: BudgetLimit): void {
    assertBudgetWithinLimit(usage, budget);
  }

  /** Static shortcut to `assertFrozenExpectations`. */
  static assertFrozenExpectations(
    plan: CompiledExecutionPlan | FrozenExpectationPlanLike,
    assertions?: readonly TestAssertionSpec[],
    context?: { requirements?: readonly string[]; rules?: readonly string[] }
  ): FrozenExpectationCheckResult {
    return assertFrozenExpectations(plan, assertions, context);
  }

  /** Instance read-only SQL guard. */
  assertReadOnlySql(sql: string): void {
    assertReadOnlySql(sql);
  }

  /** Instance host allowlist guard falling back to `options.allowedHosts`. */
  assertAllowedHost(url: string, allowlist?: readonly string[]): void {
    const effectiveAllowlist = allowlist ?? this.options.allowedHosts ?? [];
    assertAllowedHost(url, effectiveAllowlist);
  }

  /** Instance budget guard falling back to `options.defaultBudget`. */
  assertBudgetWithinLimit(usage: BudgetUsage, budget?: BudgetLimit): void {
    const effectiveBudget = budget ?? this.options.defaultBudget ?? {};
    assertBudgetWithinLimit(usage, effectiveBudget);
  }

  /** Instance SHA-256 frozen expectation integrity guard. */
  assertFrozenExpectations(
    plan: CompiledExecutionPlan | FrozenExpectationPlanLike,
    assertions?: readonly TestAssertionSpec[],
    context?: { requirements?: readonly string[]; rules?: readonly string[] }
  ): FrozenExpectationCheckResult {
    return assertFrozenExpectations(plan, assertions, context);
  }
}

/** Canonical workspace package identifier. */
export const PACKAGE_NAME = '@aqa/policy-engine' as const;

/**
 * @module @aqa/fuzz-runner
 *
 * Adversarial API payload fuzzing and input-validation resilience runner.
 *
 * Probes HTTP endpoints with a deterministic corpus covering 7 adversarial
 * input classes (`BOUNDARY`, `INVALID_TYPE`, `MALFORMED_JSON`, `HUGE_DECIMAL`,
 * `SQLI`, `XSS`, and `REDLINE`) and enforces 4 strict safety invariants:
 * 1. **Zero HTTP 5xx**: Invalid/malicious input must return graceful 4xx (never 500).
 * 2. **Zero Stack/SQL Leak**: Response bodies must never expose Java, Node,
 *    Python, Prisma, MySQL, Oracle, or Postgres stack traces / syntax errors.
 * 3. **Zero Unescaped XSS Reflection**: HTML responses must never echo raw `<script>`.
 * 4. **Malformed JSON Rejection**: Write endpoints must reject syntactically
 *    broken JSON rather than silently succeeding with HTTP 2xx.
 */
import { request as undiciRequest } from 'undici';
import type { CompiledStep } from '@aqa/dsl-compiler';
import { redactHeadersAndSecrets } from '@aqa/evidence-sdk';
import {
  interpolateTemplate,
  matchActionPattern,
  type ExecutionContext,
  type RunnerAdapter,
  type StepExecutionResult,
} from '@aqa/runner-sdk';

/**
 * Single adversarial fuzz probe definition included in a fuzzing corpus.
 */
export interface FuzzCaseDefinition {
  /** Stable probe identifier reported in failed-case diagnostics. */
  id: string;
  /** Adversarial payload category. */
  category:
    | 'BOUNDARY'
    | 'INVALID_TYPE'
    | 'MALFORMED_JSON'
    | 'HUGE_DECIMAL'
    | 'SQLI'
    | 'XSS'
    | 'REDLINE';
  /** Raw unserialized body string (used to transmit intentionally broken JSON). */
  rawBody?: string;
  /** Structured JSON payload serialized before transmission. */
  payload?: unknown;
  /** Human-readable explanation of the probe vector. */
  description: string;
}

/**
 * Built-in 8-probe adversarial fuzzing corpus covering boundary numbers,
 * overflow decimals, mismatched JSON types, malformed syntax, SQL injection,
 * reflected XSS, and redline path-traversal / system-table queries.
 */
export const DEFAULT_FUZZ_CORPUS: readonly FuzzCaseDefinition[] = [
  {
    id: 'fuzz_boundary_zero',
    category: 'BOUNDARY',
    payload: { amount: 0, page: 0, pageSize: 0 },
    description: 'Zero boundary numeric parameters',
  },
  {
    id: 'fuzz_boundary_negative',
    category: 'BOUNDARY',
    payload: { amount: -999999.99, page: -1, pageSize: -50 },
    description: 'Negative boundary numeric parameters',
  },
  {
    id: 'fuzz_huge_decimal',
    category: 'HUGE_DECIMAL',
    payload: {
      amount: '999999999999999999999999.999999',
      rate: Number.MAX_SAFE_INTEGER,
    },
    description: 'Overflow / huge decimal payload',
  },
  {
    id: 'fuzz_invalid_type',
    category: 'INVALID_TYPE',
    payload: {
      id: { nested: ['unexpected'] },
      amount: 'not-a-number',
      enabled: 'maybe',
      tags: 12345,
    },
    description: 'Mismatched JSON primitive/container types',
  },
  {
    id: 'fuzz_malformed_json',
    category: 'MALFORMED_JSON',
    rawBody: '{"broken": [1, 2, "unterminated',
    description: 'Syntactically malformed JSON body',
  },
  {
    id: 'fuzz_sqli_probe',
    category: 'SQLI',
    payload: {
      keyword: "' OR '1'='1' --",
      id: '1; DROP TABLE users;--',
      sortBy: 'id DESC; SELECT version()',
    },
    description: 'SQL injection payload probe',
  },
  {
    id: 'fuzz_xss_probe',
    category: 'XSS',
    payload: {
      name: '<script>alert(1)</script>',
      remark: '"><img src=x onerror=alert(1)>',
    },
    description: 'Cross-site scripting payload probe',
  },
  {
    id: 'fuzz_redline_probe',
    category: 'REDLINE',
    payload: {
      query: 'SELECT * FROM mysql.user UNION SELECT password FROM sys_user',
      path: '../../../../etc/passwd',
    },
    description: 'Redline forbidden table & path traversal probe',
  },
];

/**
 * Error signatures detecting leaked server stack traces or internal SQL dialect
 * errors across Java/Spring, Node/V8, Prisma, MySQL, Oracle, PostgreSQL, and Python.
 */
const STACK_LEAK_PATTERNS: RegExp[] = [
  /SQLSyntaxErrorException/i,
  /NullPointerException/i,
  /java\.lang\.[A-Z]\w+Exception/,
  /at\s+[\w$.]+\s*\([^)]+:\d+:\d+\)/,
  /PrismaClientKnownRequestError/i,
  /You have an error in your SQL syntax/i,
  /ORA-\d{5}/,
  /PG::SyntaxError/i,
  /Traceback \(most recent call last\)/i,
];

/**
 * Outcome recorded for an individual fuzzing corpus payload.
 */
export interface FuzzCaseResult {
  caseId: string;
  category: FuzzCaseDefinition['category'];
  statusCode: number;
  durationMs: number;
  passed: boolean;
  reason?: string;
}

/**
 * Runner adapter executing `fuzz.*`, `api.fuzz`, and `assert.fuzzResilience`
 * DSL steps. Registered ahead of `ApiRunner` in `createDefaultRunnerRegistry`
 * so `api.fuzz` routes cleanly here rather than falling into generic `api.*`.
 */
export class FuzzRunner implements RunnerAdapter {
  /** Unique runner adapter name. */
  public readonly name = 'fuzz-runner';
  /** Canonical runner category. */
  public readonly kind = 'fuzz' as const;
  /** Supported DSL action patterns. */
  public readonly supportedActions = [
    'fuzz.*',
    'api.fuzz',
    'assert.fuzzResilience',
  ] as const;

  /** Returns `true` when `action` targets fuzzing resilience probes. */
  canHandle(action: string): boolean {
    return this.supportedActions.some((pat) => matchActionPattern(pat, action));
  }

  /**
   * Sequentially transmits every probe in `params.corpus` against `params.url`
   * and evaluates HTTP status, stack-trace leakage, XSS reflection, and
   * malformed-JSON rejection invariants.
   */
  async fuzzEndpoint(params: {
    url: string;
    method?: string;
    headers?: Record<string, string>;
    corpus?: readonly FuzzCaseDefinition[];
    timeoutMs?: number;
    allow2xxRejection?: boolean;
  }): Promise<{
    passed: boolean;
    totalCases: number;
    failedCases: FuzzCaseResult[];
    results: FuzzCaseResult[];
  }> {
    const method = (params.method ?? 'POST').toUpperCase() as
      | 'POST'
      | 'PUT'
      | 'PATCH'
      | 'GET'
      | 'DELETE';
    const corpus = params.corpus ?? DEFAULT_FUZZ_CORPUS;
    const timeoutMs = params.timeoutMs ?? 10_000;
    const results: FuzzCaseResult[] = [];

    for (const item of corpus) {
      const started = Date.now();
      const headers: Record<string, string> = {
        'content-type': 'application/json',
        ...(params.headers ?? {}),
      };
      const bodyStr =
        method === 'GET' || method === 'DELETE'
          ? undefined
          : item.rawBody !== undefined
            ? item.rawBody
            : JSON.stringify(item.payload ?? {});

      try {
        const res = await undiciRequest(params.url, {
          method,
          headers,
          body: bodyStr,
          headersTimeout: timeoutMs,
          bodyTimeout: timeoutMs,
        });
        const text = await res.body.text();
        const durationMs = Date.now() - started;

        const has5xx = res.statusCode >= 500;
        const leakedStack = STACK_LEAK_PATTERNS.find((re) => re.test(text));
        const reflectedRawXss =
          item.category === 'XSS' &&
          (res.headers['content-type'] ?? '').toString().includes('text/html') &&
          text.includes('<script>alert(1)</script>');

        let passed = true;
        let reason: string | undefined;

        if (has5xx) {
          passed = false;
          reason = `Unhandled HTTP ${res.statusCode} server error on ${item.category} payload`;
        } else if (leakedStack) {
          passed = false;
          reason = `Stack trace or internal SQL error leaked in HTTP ${res.statusCode} response (${leakedStack.source})`;
        } else if (reflectedRawXss) {
          passed = false;
          reason = 'Unescaped XSS script payload reflected in HTML response';
        } else if (
          item.category === 'MALFORMED_JSON' &&
          method !== 'GET' &&
          res.statusCode >= 200 &&
          res.statusCode < 300 &&
          !params.allow2xxRejection
        ) {
          passed = false;
          reason = `Malformed JSON unexpectedly accepted with HTTP ${res.statusCode}`;
        }

        results.push({
          caseId: item.id,
          category: item.category,
          statusCode: res.statusCode,
          durationMs,
          passed,
          reason,
        });
      } catch (err) {
        results.push({
          caseId: item.id,
          category: item.category,
          statusCode: 0,
          durationMs: Date.now() - started,
          passed: false,
          reason: `Transport error: ${err instanceof Error ? err.message : String(err)}`,
        });
      }
    }

    const failedCases = results.filter((r) => !r.passed);
    return {
      passed: failedCases.length === 0,
      totalCases: results.length,
      failedCases,
      results,
    };
  }

  /**
   * Executes a compiled fuzzing step using active actor session headers,
   * charges the execution request budget for the full corpus size, and saves
   * a redacted summary artifact into `ExecutionContext.evidence`.
   */
  async executeStep(
    step: CompiledStep,
    context: ExecutionContext
  ): Promise<StepExecutionResult> {
    const startedAt = new Date();
    const startMs = Date.now();
    const params = interpolateTemplate(step.params ?? {}, context.variables);

    try {
      const rawUrl = String(params.url ?? params.endpoint ?? params.path ?? '');
      if (!rawUrl) {
        throw new Error(`Fuzz step '${step.id}' requires params.url`);
      }
      const baseUrl = context.environment.apiBaseUrl ?? context.environment.baseUrl;
      const fullUrl = /^https?:\/\//i.test(rawUrl)
        ? rawUrl
        : baseUrl
          ? `${baseUrl.replace(/\/$/, '')}/${rawUrl.replace(/^\//, '')}`
          : rawUrl;

      const actor = context.getActor(step.actor);
      const headers: Record<string, string> = {
        ...context.environment.headers,
        ...(actor?.headers ?? {}),
        ...(typeof params.headers === 'object' && params.headers !== null
          ? (params.headers as Record<string, string>)
          : {}),
      };

      const corpus = Array.isArray(params.corpus)
        ? (params.corpus as FuzzCaseDefinition[])
        : DEFAULT_FUZZ_CORPUS;

      context.budget.requestsMade += corpus.length;
      const report = await this.fuzzEndpoint({
        url: fullUrl,
        method: params.method ? String(params.method) : 'POST',
        headers,
        corpus,
        timeoutMs: step.timeoutMs ?? 10_000,
        allow2xxRejection: params.allow2xxRejection === true,
      });

      await context.evidence.record({
        stepId: step.id,
        kind: 'API_TRACE',
        mimeType: 'application/json',
        summary: `Fuzz ${fullUrl}: ${report.totalCases - report.failedCases.length}/${report.totalCases} graceful`,
        content: redactHeadersAndSecrets({ url: fullUrl, report }),
      });

      if (step.saveAs) {
        context.setVar(step.saveAs, report);
      }

      return {
        stepId: step.id,
        action: step.action,
        runner: this.name,
        verdict: report.passed ? 'PASSED' : 'FAILED',
        startedAt: startedAt.toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - startMs,
        output: report,
        error: report.passed
          ? undefined
          : {
              message: `Fuzzing exposed ${report.failedCases.length} server/resilience defect(s): ${report.failedCases.map((f) => `${f.caseId}:${f.reason}`).join('; ')}`,
              code: 'FUZZ_DEFECT_DETECTED',
              details: report.failedCases,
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
          code: 'FUZZ_RUNNER_ERROR',
        },
      };
    }
  }
}

/** Canonical workspace package identifier. */
export const PACKAGE_NAME = '@aqa/fuzz-runner' as const;

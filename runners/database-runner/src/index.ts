/**
 * @module @aqa/database-runner
 *
 * Strictly read-only MySQL and PostgreSQL oracle verification runner.
 *
 * Defense-in-depth safety architecture:
 * 1. **Pre-Connection Lexical SQL Guard (`enforceReadOnlySql`)**: Rejects any
 *    non-SELECT/SHOW/EXPLAIN/DESCRIBE/WITH-SELECT statement, stacked queries,
 *    MySQL conditional comments (`/*!50000 ... *\/`), `SELECT INTO`, or row
 *    locks BEFORE opening any network socket to the target database.
 * 2. **Session-Level Database Read-Only Transactions**: Every MySQL connection
 *    sets `multipleStatements: false` + `SET SESSION TRANSACTION READ ONLY`,
 *    and every PostgreSQL connection executes inside `BEGIN TRANSACTION READ
 *    ONLY` followed by `ROLLBACK`.
 * 3. **Structured Diffing & Invariant Oracles**: Supports before/after
 *    `database.snapshot` diffs (persisted as `DB_DIFF` evidence), numeric
 *    `database.aggregate` summaries, `database.assertRow` cardinality checks,
 *    and `database.assertInvariant` (zero-violation queries & decimal
 *    accounting identity checks).
 */
import mysql, { type Connection as MysqlConnection } from 'mysql2/promise';
import { Client as PgClient } from 'pg';
import type { CompiledStep } from '@aqa/dsl-compiler';
import { computeDbDiff, type EvidenceStore } from '@aqa/evidence-sdk';
import {
  interpolateTemplate,
  matchActionPattern,
  type DbDiffRecord,
  type ExecutionContext,
  type RunnerAdapter,
  type StepExecutionResult,
} from '@aqa/runner-sdk';
import type { TargetDatabaseOracle, TargetProfile } from '@aqa/shared-types';

/** Structural policy guard interface for external `PolicyEngine` injection. */
export interface SqlPolicyGuard {
  /** Throws `ReadOnlySqlViolationError` if `sql` violates read-only policy. */
  assertReadOnlySql(sql: string): void;
}

/** Configuration options for constructing a `DatabaseRunner`. */
export interface DatabaseRunnerOptions {
  /** Optional external policy engine invoked before built-in read-only checks. */
  policyEngine?: SqlPolicyGuard;
  /** Optional `EvidenceStore` for persisting `DB_DIFF` JSON artifacts. */
  evidenceStore?: EvidenceStore;
  /** Default row cap preventing accidental full-table memory exhaustion (defaults to `500`). */
  defaultMaxRows?: number;
}

/** Leading SQL keywords permitted for read-only database oracle queries. */
const ALLOWED_LEADING = new Set([
  'SELECT',
  'SHOW',
  'EXPLAIN',
  'DESCRIBE',
  'DESC',
  'WITH',
]);

/** Forbidden DML/DDL/DCL/transaction keywords rejected anywhere outside string literals. */
const FORBIDDEN_DML_DDL =
  /\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|REPLACE|MERGE|GRANT|REVOKE|CALL|EXEC|EXECUTE|LOAD|LOCK|UNLOCK|SET|COPY|VACUUM|ATTACH|DETACH|PRAGMA|DO|RENAME|HANDLER|PREPARE|DEALLOCATE|COMMIT|ROLLBACK|SAVEPOINT|KILL|FLUSH|RESET|PURGE|SHUTDOWN)\b/i;

/**
 * Built-in defense-in-depth read-only SQL verifier that runs even if no
 * external `PolicyEngine` instance is injected.
 *
 * Uses a single-pass lexical scanner to empty string literals, strip standard
 * comments, expose MySQL executable conditional comments (`/*! ... *\/`), and
 * detect stacked multi-statement semicolons.
 *
 * @param sql Raw SQL query string to inspect.
 * @throws {Error} Describing the exact read-only SQL policy violation.
 */
export function enforceReadOnlySql(sql: string): void {
  if (typeof sql !== 'string' || !sql.trim()) {
    throw new Error('Read-only SQL policy violation: SQL statement is empty');
  }

  // Strip comments and string literal contents via single-pass state machine
  let stripped = '';
  let i = 0;
  let inSingle = false;
  let inDouble = false;
  let seenSemicolon = false;
  let contentAfterSemicolon = false;

  while (i < sql.length) {
    const ch = sql[i];
    const next = sql[i + 1] ?? '';

    // Consume single-quoted literal text so values like WHERE status = 'DELETE'
    // never trigger false-positive DML keyword rejections.
    if (inSingle) {
      if (ch === '\\') {
        i += 2;
        continue;
      }
      if (ch === "'" && next === "'") {
        i += 2;
        continue;
      }
      // Track quoted literal boundaries and detect any non-whitespace tokens
    // following a semicolon (which indicates stacked multi-statement SQL).
    if (ch === "'") {
        inSingle = false;
        stripped += "'";
      }
      i += 1;
      continue;
    }

    // Consume double-quoted literal/identifier text cleanly while tracking escapes
    if (inDouble) {
      if (ch === '\\') {
        i += 2;
        continue;
      }
      if (ch === '"' && next === '"') {
        i += 2;
        continue;
      }
      if (ch === '"') {
        inDouble = false;
        stripped += '"';
      }
      i += 1;
      continue;
    }

    // Handle block comments and expose MySQL executable /*!50000 ... */ bodies
    if (ch === '/' && next === '*') {
      if (sql[i + 2] === '!') {
        stripped += ' ';
        i += 3;
        while (i < sql.length && /[0-9]/.test(sql[i])) i += 1;
        continue;
      }
      const end = sql.indexOf('*/', i + 2);
      stripped += ' ';
      if (end === -1) break;
      i = end + 2;
      continue;
    }
    if (ch === '*' && next === '/') {
      stripped += ' ';
      i += 2;
      continue;
    }
    // Strip ANSI single-line comments (`-- ...`) and MySQL `#` comments so
    // commented-out words never trigger false keyword positives or hide injections.
    if (ch === '-' && next === '-') {
      const nl = sql.indexOf('\n', i + 2);
      stripped += ' ';
      if (nl === -1) break;
      i = nl + 1;
      continue;
    }
    if (ch === '#') {
      const nl = sql.indexOf('\n', i + 1);
      stripped += ' ';
      if (nl === -1) break;
      i = nl + 1;
      continue;
    }

    // Track quoted literal boundaries and detect any non-whitespace tokens
    // following a semicolon (which indicates stacked multi-statement SQL).
    if (ch === "'") {
      inSingle = true;
      stripped += "'";
      if (seenSemicolon) contentAfterSemicolon = true;
      i += 1;
      continue;
    }
    if (ch === '"') {
      inDouble = true;
      stripped += '"';
      if (seenSemicolon) contentAfterSemicolon = true;
      i += 1;
      continue;
    }
    if (ch === ';') {
      if (seenSemicolon) contentAfterSemicolon = true;
      seenSemicolon = true;
      stripped += ';';
      i += 1;
      continue;
    }
    if (seenSemicolon && !/\s/.test(ch)) {
      contentAfterSemicolon = true;
    }

    stripped += ch;
    i += 1;
  }

    // Reject stacked queries (e.g. `SELECT 1; DROP TABLE users`) while allowing a
    // single harmless trailing semicolon at end of statement.
    if (seenSemicolon && contentAfterSemicolon) {
    throw new Error(
      'Read-only SQL policy violation: stacked multi-statement SQL is forbidden'
    );
  }

    // Validate leading verb against strict read-only whitelist and scan the
    // comment-stripped remainder for any forbidden DML/DDL/DCL keywords or lock clauses.
    const cleaned = stripped.trim().replace(/;\s*$/, '').replace(/^\(+\s*/, '').trim();
  const lead = /^([a-zA-Z_]+)/.exec(cleaned)?.[1]?.toUpperCase() ?? '';
  if (!ALLOWED_LEADING.has(lead)) {
    throw new Error(
      `Read-only SQL policy violation: leading statement '${lead || 'UNKNOWN'}' is forbidden`
    );
  }
  const match = FORBIDDEN_DML_DDL.exec(cleaned);
  if (match) {
    throw new Error(
      `Read-only SQL policy violation: forbidden keyword '${match[1].toUpperCase()}' detected`
    );
  }
  if (/\bINTO\s+(OUTFILE|DUMPFILE)\b/i.test(cleaned) || /\bSELECT\b[\s\S]*\bINTO\b/i.test(cleaned)) {
    throw new Error('Read-only SQL policy violation: SELECT INTO is forbidden');
  }
  if (/\bFOR\s+(UPDATE|SHARE)\b/i.test(cleaned) || /\bLOCK\s+IN\s+SHARE\s+MODE\b/i.test(cleaned)) {
    throw new Error('Read-only SQL policy violation: row locking clause is forbidden');
  }
}

/** Normalized target database connection settings resolved from step params & `TargetProfile`. */
interface ResolvedDbConfig {
  /** Logical database oracle ID (e.g. `finops_core`, `finops_system`, `data_agent`). */
  id: string;
  /** Target SQL dialect (`mysql` or `postgres`). */
  dialect: 'mysql' | 'postgres';
  /** Optional full connection URI taking precedence over host/port/user/password fields. */
  connectionUri?: string;
  /** Database server hostname (defaults to `127.0.0.1`). */
  host?: string;
  /** Database server port (`3306` for MySQL, `5432` for PostgreSQL by default). */
  port?: number;
  /** Target schema / database name. */
  database?: string;
  /** Read-only database username. */
  user?: string;
  /** Read-only database password. */
  password?: string;
  /** Hard row cap slicing query results to protect runner memory. */
  maxRows: number;
}

/**
 * Runner adapter implementing read-only SQL oracle queries, aggregations,
 * before/after row snapshots, row assertions, and accounting invariant checks.
 */
export class DatabaseRunner implements RunnerAdapter {
  /** Unique runner adapter name. */
  public readonly name = 'database-runner';
  /** Canonical runner category. */
  public readonly kind = 'database' as const;
  /** Supported DSL action patterns. */
  public readonly supportedActions = [
    'database.*',
    'database.query',
    'database.aggregate',
    'database.snapshot',
    'database.assertRow',
    'database.assertInvariant',
  ] as const;

  private readonly policyEngine?: SqlPolicyGuard;
  private readonly evidenceStore?: EvidenceStore;
  private readonly defaultMaxRows: number;
  /** Execution-scoped snapshot store keyed by `${executionId}:${snapshotName}`. */
  private readonly snapshots = new Map<string, Record<string, unknown>[]>();

  constructor(options: DatabaseRunnerOptions = {}) {
    this.policyEngine = options.policyEngine;
    this.evidenceStore = options.evidenceStore;
    this.defaultMaxRows = options.defaultMaxRows ?? 500;
  }

  /** Returns `true` for all `database.*` DSL actions. */
  canHandle(action: string): boolean {
    return this.supportedActions.some((pat) => matchActionPattern(pat, action));
  }

  /** Executes both external `PolicyEngine` (if wired) and built-in read-only SQL guards. */
  private assertReadOnly(sql: string): void {
    if (this.policyEngine) {
      this.policyEngine.assertReadOnlySql(sql);
    }
    enforceReadOnlySql(sql);
  }

  /** Resolves database dialect, credentials, URI, and row cap from step params or `TargetProfile.databases`. */
  private resolveDbConfig(
    params: Record<string, unknown>,
    context: ExecutionContext
  ): ResolvedDbConfig {
    const profile = context.metadata.targetProfile as TargetProfile | undefined;
    const targetId = params.databaseId
      ? String(params.databaseId)
      : params.database
        ? String(params.database)
        : undefined;

    const fromProfile: TargetDatabaseOracle | undefined = targetId
      ? profile?.databases?.find((d) => d.id === targetId || d.name === targetId)
      : profile?.databases?.[0];

    const rawDialect = String(
      params.dialect ?? fromProfile?.dialect ?? 'mysql'
    ).toLowerCase();
    const dialect: 'mysql' | 'postgres' =
      rawDialect === 'postgres' || rawDialect === 'postgresql' || rawDialect === 'pg'
        ? 'postgres'
        : 'mysql';

    return {
      id: fromProfile?.id ?? targetId ?? 'default',
      dialect,
      connectionUri:
        (params.connectionUri as string | undefined) ?? fromProfile?.connectionUri,
      host: (params.host as string | undefined) ?? fromProfile?.host ?? '127.0.0.1',
      port:
        typeof params.port === 'number'
          ? params.port
          : fromProfile?.port ?? (dialect === 'postgres' ? 5432 : 3306),
      database: (params.schema as string | undefined) ?? fromProfile?.database,
      user: (params.user as string | undefined) ?? fromProfile?.user,
      password: (params.password as string | undefined) ?? fromProfile?.password,
      maxRows:
        typeof params.maxRows === 'number'
          ? params.maxRows
          : fromProfile?.maxRows ?? this.defaultMaxRows,
    };
  }

  /**
   * Executes a strictly read-only query against MySQL or PostgreSQL with
   * session-level `READ ONLY` transaction enforcement and bounded row slicing.
   */
  async executeReadOnlyQuery(
    config: ResolvedDbConfig,
    sql: string,
    values: unknown[] = []
  ): Promise<{ rows: Record<string, unknown>[]; durationMs: number }> {
    // MANDATORY pre-connection static policy verification
    this.assertReadOnly(sql);

    const startedAt = Date.now();

    // Dialect 1: MySQL read-only execution with multipleStatements disabled at driver level
    if (config.dialect === 'mysql') {
      let conn: MysqlConnection | undefined;
      try {
        conn = config.connectionUri
          ? await mysql.createConnection(config.connectionUri)
          : await mysql.createConnection({
              host: config.host,
              port: config.port,
              database: config.database,
              user: config.user,
              password: config.password,
              multipleStatements: false,
            });
        // Mandatory session-level READ ONLY enforcement on MySQL
        await conn.query('SET SESSION TRANSACTION READ ONLY');
        const [rawRows] = await conn.query(sql, values);
        const rows = Array.isArray(rawRows)
          ? (rawRows as Record<string, unknown>[]).slice(0, config.maxRows)
          : [];
        return { rows, durationMs: Date.now() - startedAt };
      } finally {
        if (conn) {
          await conn.end().catch(() => undefined);
        }
      }
    }

    // PostgreSQL read-only execution wrapped in READ ONLY transaction + guaranteed ROLLBACK
    const client = new PgClient(
      config.connectionUri
        ? { connectionString: config.connectionUri }
        : {
            host: config.host,
            port: config.port,
            database: config.database,
            user: config.user,
            password: config.password,
          }
    );
    try {
      await client.connect();
      await client.query('SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY');
      await client.query('BEGIN TRANSACTION READ ONLY');
      const result = await client.query(sql, values);
      await client.query('ROLLBACK');
      const rows = (result.rows as Record<string, unknown>[]).slice(
        0,
        config.maxRows
      );
      return { rows, durationMs: Date.now() - startedAt };
    } finally {
      await client.end().catch(() => undefined);
    }
  }

  /**
   * Executes a compiled `database.*` step, enforcing read-only policy before
   * resolving credentials, returning `BLOCKED` on SQL policy violations,
   * `INFRA_ERROR` on DB connectivity errors, or `PASSED`/`FAILED` on assertions.
   */
  async executeStep(
    step: CompiledStep,
    context: ExecutionContext
  ): Promise<StepExecutionResult> {
    const startedAt = new Date();
    const startMs = Date.now();
    const params = interpolateTemplate(step.params ?? {}, context.variables);

    try {
      const sql = String(params.sql ?? params.query ?? '');
      if (!sql) {
        throw new Error(`Step '${step.id}' (${step.action}) requires params.sql`);
      }

      // Always verify read-only BEFORE resolving connections or hitting any DB
      this.assertReadOnly(sql);

      const dbConfig = this.resolveDbConfig(params, context);
      const queryValues = Array.isArray(params.values)
        ? params.values
        : Array.isArray(params.bindParams)
          ? params.bindParams
          : [];

      const { rows, durationMs } = await this.executeReadOnlyQuery(
        dbConfig,
        sql,
        queryValues
      );

      let output: Record<string, unknown> = {
        dialect: dbConfig.dialect,
        databaseId: dbConfig.id,
        rowCount: rows.length,
        rows,
        firstRow: rows[0] ?? null,
        durationMs,
      };
      let dbDiffRecord: DbDiffRecord | undefined;
      let verdict: StepExecutionResult['verdict'] = 'PASSED';
      let errorDetail: StepExecutionResult['error'];

      // Action 1: `database.aggregate` — computes sum/min/max/avg/count across every
      // numeric column in the result set plus scalar convenience value for 1-row queries.
      if (step.action === 'database.aggregate') {
        // Compute per-column sum/min/max/avg over all finite numeric columns
        const numericCols: Record<string, { sum: number; min: number; max: number; avg: number; count: number }> = {};
        if (rows.length > 0) {
          for (const key of Object.keys(rows[0])) {
            const nums = rows
              .map((r) => Number(r[key]))
              .filter((n) => Number.isFinite(n));
            if (nums.length > 0) {
              const sum = nums.reduce((a, b) => a + b, 0);
              numericCols[key] = {
                sum,
                min: Math.min(...nums),
                max: Math.max(...nums),
                avg: sum / nums.length,
                count: nums.length,
              };
            }
          }
        }
        output = {
          ...output,
          aggregates: numericCols,
          scalar: rows.length === 1 ? Object.values(rows[0])[0] : undefined,
        };
      // Action 2: `database.snapshot` — caches rows by snapshot name and optionally
      // computes a structured before/after DB_DIFF artifact when `compareWith` is set.
      } else if (step.action === 'database.snapshot') {
        const snapshotName = String(
          params.snapshotName ?? params.name ?? step.saveAs ?? step.id
        );
        const cacheKey = `${context.executionId}:${snapshotName}`;
        this.snapshots.set(cacheKey, rows);

        const compareWith = params.compareWith
          ? String(params.compareWith)
          : undefined;
        if (compareWith) {
          const beforeRows =
            this.snapshots.get(`${context.executionId}:${compareWith}`) ??
            ((context.getVar(compareWith) as { rows?: Record<string, unknown>[] } | undefined)
              ?.rows ??
              []);
          const diff = computeDbDiff(
            beforeRows,
            rows,
            params.keyField ? String(params.keyField) : undefined
          );
          dbDiffRecord = {
            databaseId: dbConfig.id,
            dialect: dbConfig.dialect,
            query: sql,
            beforeSnapshot: beforeRows,
            afterSnapshot: rows,
            insertedRows: diff.added.length,
            updatedRows: diff.changed.length,
            deletedRows: diff.removed.length,
            diffSummary: diff.summary,
            timestamp: new Date().toISOString(),
          };
          await context.evidence.recordDbDiff(step.id, dbDiffRecord);
          if (this.evidenceStore) {
            await this.evidenceStore.saveArtifact({
              projectId: context.projectId,
              testRunId: context.runId,
              testExecutionId: context.executionId,
              kind: 'DB_DIFF',
              filename: `${step.id}_db_diff.json`,
              content: diff as unknown as Record<string, unknown>,
              summary: diff.summary,
            });
          }
          output = { ...output, snapshotName, diff };
        } else {
          output = { ...output, snapshotName };
        }
      // Action 3: `database.assertRow` — validates row cardinality bounds (`exactRows`,
      // `minRows`, `maxRows`) and optional field-level equality matchers.
      } else if (step.action === 'database.assertRow') {
        const minRows =
          typeof params.minRows === 'number' ? params.minRows : undefined;
        const maxRows =
          typeof params.maxRows === 'number' ? params.maxRows : undefined;
        const exactRows =
          typeof params.exactRows === 'number' ? params.exactRows : undefined;
        const match =
          typeof params.match === 'object' && params.match !== null
            ? (params.match as Record<string, unknown>)
            : undefined;

        if (exactRows !== undefined && rows.length !== exactRows) {
          verdict = 'FAILED';
          errorDetail = {
            message: `Expected exactly ${exactRows} rows, found ${rows.length}`,
            code: 'DB_ROW_COUNT_MISMATCH',
          };
        } else if (minRows !== undefined && rows.length < minRows) {
          verdict = 'FAILED';
          errorDetail = {
            message: `Expected at least ${minRows} rows, found ${rows.length}`,
            code: 'DB_MIN_ROWS_MISMATCH',
          };
        } else if (maxRows !== undefined && rows.length > maxRows) {
          verdict = 'FAILED';
          errorDetail = {
            message: `Expected at most ${maxRows} rows, found ${rows.length}`,
            code: 'DB_MAX_ROWS_MISMATCH',
          };
        } else if (match) {
          const matchedRow = rows.find((row) =>
            Object.entries(match).every(
              ([k, v]) => String(row[k]) === String(v)
            )
          );
          if (!matchedRow) {
            verdict = 'FAILED';
            errorDetail = {
              message: `No row matched expected fields ${JSON.stringify(match)}`,
              code: 'DB_ROW_MATCH_FAILED',
            };
          }
        }
      // Action 4: `database.assertInvariant` — supports both zero-violation SQL probes
      // and row-wise financial accounting identity checks (`left ± right == result`).
      } else if (step.action === 'database.assertInvariant') {
        // Mode 1: Violation-query invariant (expects exactly 0 violating rows)
        if (params.mode === 'zero_violations' || params.expectZeroRows === true) {
          if (rows.length > 0) {
            verdict = 'FAILED';
            errorDetail = {
              message: `Database invariant violated: ${rows.length} violating row(s) found`,
              code: 'DB_INVARIANT_VIOLATION',
              details: rows.slice(0, 10),
            };
          }
        } else if (
          typeof params.leftField === 'string' &&
          typeof params.rightField === 'string' &&
          typeof params.resultField === 'string'
        ) {
          // Mode 2: Row-wise accounting identity check (`left ± right = result` within tolerance)
          const op = String(params.operator ?? 'subtract');
          const tol =
            typeof params.tolerance === 'number' ? params.tolerance : 0.01;
          const violations: Array<Record<string, unknown>> = [];
          for (const row of rows) {
            const a = Number(row[params.leftField]);
            const b = Number(row[params.rightField]);
            const c = Number(row[params.resultField]);
            const expected = op === 'add' ? a + b : a - b;
            if (!Number.isFinite(a) || !Number.isFinite(b) || !Number.isFinite(c) || Math.abs(expected - c) > tol) {
              violations.push({ row, a, b, c, expected, diff: Math.abs(expected - c) });
            }
          }
          output.violations = violations;
          if (violations.length > 0) {
            verdict = 'FAILED';
            errorDetail = {
              message: `Database accounting invariant failed on ${violations.length} row(s)`,
              code: 'DB_IDENTITY_VIOLATION',
              details: violations.slice(0, 10),
            };
          }
        }
      }

      if (step.saveAs) {
        context.setVar(step.saveAs, output);
      }

      return {
        stepId: step.id,
        action: step.action,
        runner: this.name,
        verdict,
        startedAt: startedAt.toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - startMs,
        output,
        dbDiff: dbDiffRecord,
        error: errorDetail,
      };
    } catch (err) {
      // Map SQL policy rejections to BLOCKED and unreachable DB hosts to INFRA_ERROR
      // so test verdicts accurately distinguish policy guards, infra, and real bugs.
      const msg = err instanceof Error ? err.message : String(err);
      const isPolicy = /Read-only SQL policy violation/i.test(msg);
      const isInfra =
        /ECONNREFUSED|ENOTFOUND|ETIMEDOUT|Access denied|password authentication failed/i.test(
          msg
        );
      return {
        stepId: step.id,
        action: step.action,
        runner: this.name,
        verdict: isPolicy ? 'BLOCKED' : isInfra ? 'INFRA_ERROR' : 'FAILED',
        startedAt: startedAt.toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - startMs,
        error: {
          message: msg,
          code: isPolicy
            ? 'READ_ONLY_SQL_VIOLATION'
            : isInfra
              ? 'DB_INFRA_ERROR'
              : 'DB_STEP_ERROR',
          stack: err instanceof Error ? err.stack : undefined,
        },
      };
    }
  }

  /** Releases in-memory row snapshots scoped to `context.executionId`. */
  async cleanup(context: ExecutionContext): Promise<void> {
    const prefix = `${context.executionId}:`;
    for (const key of this.snapshots.keys()) {
      if (key.startsWith(prefix)) {
        this.snapshots.delete(key);
      }
    }
  }
}

/** Canonical workspace package identifier. */
export const PACKAGE_NAME = '@aqa/database-runner' as const;

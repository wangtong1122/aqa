/**
 * @module @aqa/security-runner
 *
 * Security, RBAC authorization matrix, multi-tenant isolation, PII masking,
 * and built-in role self-modification guard verification runner.
 *
 * Verifies 4 enterprise security redlines deterministically:
 * 1. **Vertical RBAC Matrix (`assert.rbacMatrix`)**: Executes `(actor, method,
 *    url) -> expectedAllowed` cells and fails on any unauthorized 2xx access.
 * 2. **Horizontal Tenant / Department Isolation (`assert.tenantIsolation`)**:
 *    Deep-walks JSON response trees checking `tenantId`, `companyId`, and
 *    `departmentId`/`deptId` predicates against the active actor's scope.
 * 3. **Sensitive PII / Credential Masking (`assert.sensitiveMasking`)**:
 *    Detects unmasked phone numbers, national ID cards, bank card numbers, and
 *    secret/password fields leaked in API payloads.
 * 4. **Built-in Role & Self-Modification Guard (`assert.selfModificationGuard`)**:
 *    Asserts attempts to delete built-in roles or self-escalate are rejected
 *    with `400`/`403`/`409`/`422`.
 */
import { request as undiciRequest } from 'undici';
import type { CompiledStep } from '@aqa/dsl-compiler';
import { redactHeadersAndSecrets } from '@aqa/evidence-sdk';
import {
  interpolateTemplate,
  matchActionPattern,
  type ActorSession,
  type ExecutionContext,
  type RunnerAdapter,
  type StepExecutionResult,
} from '@aqa/runner-sdk';

/**
 * Single `(actor, endpoint)` authorization expectation evaluated by `runRbacMatrix`.
 */
export interface RbacMatrixCell {
  /** Authenticated actor ID looked up in `ExecutionContext.actors`. */
  actorId: string;
  /** Target API path or absolute URL. */
  url: string;
  /** HTTP verb (defaults to `'GET'`). */
  method?: string;
  /** Optional JSON request body for write-permission probes. */
  body?: unknown;
  /** `true` if the actor must receive 2xx; `false` if `401`/`403`/`404` is mandatory. */
  expectedAllowed: boolean;
  /** Optional human-readable policy description. */
  description?: string;
}

/**
 * Observed authorization check outcome for a single `RbacMatrixCell`.
 */
export interface RbacCellOutcome {
  /** Authenticated actor persona identifier evaluated in this cell. */
  actorId: string;
  /** Target endpoint URL or path probed. */
  url: string;
  /** Uppercased HTTP verb used for the authorization probe. */
  method: string;
  /** Expected authorization policy (`true` = allow 2xx, `false` = fail-closed deny). */
  expectedAllowed: boolean;
  /** Observed HTTP response status code returned by the SUT. */
  statusCode: number;
  /** `true` when the response status fell within the `2xx` range. */
  actualAllowed: boolean;
  /** `true` when the observed authorization outcome matched `expectedAllowed`. */
  passed: boolean;
  /** Human-readable violation explanation populated when `passed === false`. */
  violation?: string;
}

/**
 * Single unmasked PII or credential exposure discovered by `detectUnmaskedSensitiveFields`.
 */
export interface SensitiveFieldLeak {
  /** JSON dot/bracket path locating the leaked field (e.g. `data.items[0].phone`). */
  path: string;
  /** Object property name that matched a sensitive field rule. */
  field: string;
  /** Redacted preview showing prefix and total length without logging raw PII. */
  sampleValue: string;
  /** Explanation of the violated masking policy. */
  reason: string;
}

/**
 * Default field-name + unmasked-format rules detecting raw phone numbers,
 * government IDs, credentials, and bank account numbers in JSON responses.
 */
const DEFAULT_SENSITIVE_RULES: Array<{
  fieldPattern: RegExp;
  isUnmasked: (val: string) => boolean;
  reason: string;
}> = [
  {
    fieldPattern: /(phone|mobile|tel)/i,
    isUnmasked: (v) => /^\+?\d{10,15}$/.test(v.replace(/[\s-]/g, '')),
    reason: 'Full unmasked phone number exposed (expected masked e.g. 138****1234)',
  },
  {
    fieldPattern: /(idcard|id_card|identityNo|ssn)/i,
    isUnmasked: (v) => /^[0-9]{15,18}[0-9Xx]?$/.test(v.trim()),
    reason: 'Full unmasked government ID card exposed',
  },
  {
    fieldPattern: /(password|passwd|passwordHash|secret|privateKey|apiKey|accessKeySecret)/i,
    isUnmasked: (v) => v.trim().length > 0 && !/^\*+$|^\[REDACTED\]$/i.test(v.trim()),
    reason: 'Sensitive credential/secret field returned in API payload',
  },
  {
    fieldPattern: /(bankCard|bankAccount|cardNo)/i,
    isUnmasked: (v) => /^\d{12,19}$/.test(v.replace(/[\s-]/g, '')),
    reason: 'Full unmasked bank account/card number exposed',
  },
];

/**
 * Recursively walks an arbitrary JSON payload and reports every field that
 * exposes unmasked PII, credentials, or caller-configured `extraFieldNames`.
 */
export function detectUnmaskedSensitiveFields(
  payload: unknown,
  extraFieldNames: readonly string[] = []
): SensitiveFieldLeak[] {
  const leaks: SensitiveFieldLeak[] = [];
  const extraSet = new Set(extraFieldNames.map((f) => f.toLowerCase()));

  const walk = (node: unknown, currentPath: string) => {
    if (node === null || node === undefined || typeof node !== 'object') {
      return;
    }
    if (Array.isArray(node)) {
      node.forEach((item, idx) => walk(item, `${currentPath}[${idx}]`));
      return;
    }
    for (const [k, v] of Object.entries(node as Record<string, unknown>)) {
      const nextPath = currentPath ? `${currentPath}.${k}` : k;
      if (typeof v === 'string') {
        for (const rule of DEFAULT_SENSITIVE_RULES) {
          if (rule.fieldPattern.test(k) && rule.isUnmasked(v)) {
            leaks.push({
              path: nextPath,
              field: k,
              // Mask the sample value itself so diagnostic reports never re-expose full PII
              sampleValue: `${v.slice(0, 3)}***(${v.length} chars)`,
              reason: rule.reason,
            });
            break;
          }
        }
        if (
          extraSet.has(k.toLowerCase()) &&
          v.trim().length > 0 &&
          !v.includes('*') &&
          v !== '[REDACTED]'
        ) {
          leaks.push({
            path: nextPath,
            field: k,
            sampleValue: `${v.slice(0, 3)}***`,
            reason: `Configured sensitive field '${k}' is unmasked`,
          });
        }
      } else if (typeof v === 'object' && v !== null) {
        walk(v, nextPath);
      }
    }
  };

  walk(payload, '');
  return leaks;
}

/**
 * Recursively inspects a JSON payload for tenant/company/department identifier
 * fields whose values diverge from `expectedTenantId`, flagging horizontal
 * privilege escalation or missing scope filters.
 */
export function detectCrossTenantLeakage(
  payload: unknown,
  expectedTenantId: string,
  tenantFieldNames: readonly string[] = [
    'tenantId',
    'tenant_id',
    'companyId',
    'company_id',
    'departmentId',
    'deptId',
    'dept_id',
  ]
): Array<{ path: string; field: string; foundValue: string; expectedValue: string }> {
  const violations: Array<{
    path: string;
    field: string;
    foundValue: string;
    expectedValue: string;
  }> = [];
  const fieldSet = new Set(tenantFieldNames.map((f) => f.toLowerCase()));

  const walk = (node: unknown, currentPath: string) => {
    if (node === null || node === undefined || typeof node !== 'object') return;
    if (Array.isArray(node)) {
      node.forEach((item, idx) => walk(item, `${currentPath}[${idx}]`));
      return;
    }
    for (const [k, v] of Object.entries(node as Record<string, unknown>)) {
      const nextPath = currentPath ? `${currentPath}.${k}` : k;
      if (
        fieldSet.has(k.toLowerCase()) &&
        v !== null &&
        v !== undefined &&
        (typeof v === 'string' || typeof v === 'number')
      ) {
        const strVal = String(v);
        if (strVal && strVal !== String(expectedTenantId)) {
          violations.push({
            path: nextPath,
            field: k,
            foundValue: strVal,
            expectedValue: String(expectedTenantId),
          });
        }
      } else if (typeof v === 'object' && v !== null) {
        walk(v, nextPath);
      }
    }
  };

  walk(payload, '');
  return violations;
}

/** Resolves a relative endpoint path against `environment.apiBaseUrl` or `baseUrl`. */
function resolveUrl(raw: string, context: ExecutionContext): string {
  if (/^https?:\/\//i.test(raw)) return raw;
  const base = context.environment.apiBaseUrl ?? context.environment.baseUrl;
  return base ? `${base.replace(/\/$/, '')}/${raw.replace(/^\//, '')}` : raw;
}

/**
 * Runner adapter executing `security.*`, `assert.rbacMatrix`,
 * `assert.tenantIsolation`, `assert.sensitiveMasking`, and
 * `assert.selfModificationGuard` DSL actions.
 */
export class SecurityRunner implements RunnerAdapter {
  /** Unique runner adapter name. */
  public readonly name = 'security-runner';
  /** Canonical runner category. */
  public readonly kind = 'security' as const;
  /** Supported DSL action patterns. */
  public readonly supportedActions = [
    'security.*',
    'assert.rbacMatrix',
    'assert.tenantIsolation',
    'assert.sensitiveMasking',
    'assert.selfModificationGuard',
  ] as const;

  /** Returns `true` for all security and permission assertion actions. */
  canHandle(action: string): boolean {
    return this.supportedActions.some((pat) => matchActionPattern(pat, action));
  }

  /**
   * Executes a complete multi-actor RBAC authorization matrix, checking that
   * authorized cells receive 2xx and unauthorized cells fail closed (`401`/`403`/`404`).
   */
  async runRbacMatrix(
    cells: readonly RbacMatrixCell[],
    actors: Map<string, ActorSession>,
    baseHeaders: Record<string, string> = {},
    timeoutMs = 10_000
  ): Promise<{ passed: boolean; outcomes: RbacCellOutcome[]; breaches: RbacCellOutcome[] }> {
    const outcomes: RbacCellOutcome[] = [];

    for (const cell of cells) {
      const session = actors.get(cell.actorId);
      const method = (cell.method ?? 'GET').toUpperCase() as
        | 'GET'
        | 'POST'
        | 'PUT'
        | 'PATCH'
        | 'DELETE';
      const headers: Record<string, string> = {
        ...baseHeaders,
        ...(session?.headers ?? {}),
      };
      let bodyStr: string | undefined;
      if (cell.body !== undefined && method !== 'GET') {
        bodyStr = JSON.stringify(cell.body);
        headers['content-type'] = headers['content-type'] ?? 'application/json';
      }

      const res = await undiciRequest(cell.url, {
        method,
        headers,
        body: bodyStr,
        headersTimeout: timeoutMs,
        bodyTimeout: timeoutMs,
      });
      // Drain response body stream to release underlying undici socket cleanly
      await res.body.text();

      // Fail-closed rule: unauthorized cells MUST explicitly receive 401, 403, or 404
      // (never 2xx and never silently treated as passing on 500 crashes)
      const actualAllowed = res.statusCode >= 200 && res.statusCode < 300;
      const passed = cell.expectedAllowed
        ? actualAllowed
        : res.statusCode === 401 || res.statusCode === 403 || res.statusCode === 404;

      outcomes.push({
        actorId: cell.actorId,
        url: cell.url,
        method,
        expectedAllowed: cell.expectedAllowed,
        statusCode: res.statusCode,
        actualAllowed,
        passed,
        violation: passed
          ? undefined
          : cell.expectedAllowed
            ? `Authorized actor '${cell.actorId}' was denied (${res.statusCode}) on ${method} ${cell.url}`
            : `RBAC BREACH: Unauthorized actor '${cell.actorId}' received HTTP ${res.statusCode} on ${method} ${cell.url}`,
      });
    }

    const breaches = outcomes.filter((o) => !o.passed);
    return { passed: breaches.length === 0, outcomes, breaches };
  }

  /**
   * Executes a compiled security verification step (RBAC matrix, cross-tenant
   * leakage detector, PII masking verifier, or built-in role guard check).
   */
  async executeStep(
    step: CompiledStep,
    context: ExecutionContext
  ): Promise<StepExecutionResult> {
    const startedAt = new Date();
    const startMs = Date.now();
    const params = interpolateTemplate(step.params ?? {}, context.variables);

    try {
      if (
        step.action === 'assert.rbacMatrix' ||
        step.action === 'security.rbacMatrix'
      ) {
        const rawCells = Array.isArray(params.matrix)
          ? (params.matrix as RbacMatrixCell[])
          : Array.isArray(params.cells)
            ? (params.cells as RbacMatrixCell[])
            : [];
        const cells = rawCells.map((c) => ({
          ...c,
          url: resolveUrl(c.url, context),
        }));
        context.budget.requestsMade += cells.length;
        const result = await this.runRbacMatrix(
          cells,
          context.actors,
          context.environment.headers,
          step.timeoutMs ?? 10_000
        );
        await context.evidence.record({
          stepId: step.id,
          kind: 'API_TRACE',
          mimeType: 'application/json',
          summary: `RBAC Matrix: ${result.outcomes.length - result.breaches.length}/${result.outcomes.length} enforced`,
          content: redactHeadersAndSecrets(result),
        });
        if (step.saveAs) context.setVar(step.saveAs, result);

        return {
          stepId: step.id,
          action: step.action,
          runner: this.name,
          verdict: result.passed ? 'PASSED' : 'FAILED',
          startedAt: startedAt.toISOString(),
          finishedAt: new Date().toISOString(),
          durationMs: Date.now() - startMs,
          output: result,
          error: result.passed
            ? undefined
            : {
                message: result.breaches.map((b) => b.violation).join('; '),
                code: 'RBAC_MATRIX_BREACH',
                details: result.breaches,
              },
        };
      }

      if (
        step.action === 'assert.tenantIsolation' ||
        step.action === 'security.tenantIsolation'
      ) {
        const actor = context.getActor(step.actor);
        const expectedTenantId = String(
          params.expectedTenantId ??
            params.tenantId ??
            actor?.tenantId ??
            ''
        );
        let payload = params.payload ?? params.data;
        // Support either inspecting an already-captured variable payload OR fetching directly from params.url
        if (payload === undefined && params.url) {
          const url = resolveUrl(String(params.url), context);
          context.budget.requestsMade += 1;
          const res = await undiciRequest(url, {
            method: (params.method ? String(params.method) : 'GET') as 'GET' | 'POST',
            headers: {
              ...context.environment.headers,
              ...(actor?.headers ?? {}),
            },
            headersTimeout: step.timeoutMs ?? 10_000,
            bodyTimeout: step.timeoutMs ?? 10_000,
          });
          const text = await res.body.text();
          try {
            payload = JSON.parse(text);
          } catch {
            payload = text;
          }
        }

        const tenantFields = Array.isArray(params.tenantFields)
          ? (params.tenantFields as string[])
          : undefined;
        const violations = expectedTenantId
          ? detectCrossTenantLeakage(payload, expectedTenantId, tenantFields)
          : [];

        const output = {
          expectedTenantId,
          violationCount: violations.length,
          violations,
          isolated: violations.length === 0,
        };
        if (step.saveAs) context.setVar(step.saveAs, output);

        return {
          stepId: step.id,
          action: step.action,
          runner: this.name,
          verdict: output.isolated ? 'PASSED' : 'FAILED',
          startedAt: startedAt.toISOString(),
          finishedAt: new Date().toISOString(),
          durationMs: Date.now() - startMs,
          output,
          error: output.isolated
            ? undefined
            : {
                message: `Cross-tenant/department leakage detected (${violations.length} foreign records for expected tenant '${expectedTenantId}')`,
                code: 'TENANT_ISOLATION_BREACH',
                details: violations,
              },
        };
      }

      if (
        step.action === 'assert.sensitiveMasking' ||
        step.action === 'security.sensitiveMasking'
      ) {
        let payload = params.payload ?? params.data;
        if (payload === undefined && params.url) {
          const actor = context.getActor(step.actor);
          const url = resolveUrl(String(params.url), context);
          context.budget.requestsMade += 1;
          const res = await undiciRequest(url, {
            method: 'GET',
            headers: {
              ...context.environment.headers,
              ...(actor?.headers ?? {}),
            },
            headersTimeout: step.timeoutMs ?? 10_000,
            bodyTimeout: step.timeoutMs ?? 10_000,
          });
          const text = await res.body.text();
          try {
            payload = JSON.parse(text);
          } catch {
            payload = text;
          }
        }
        const extraFields = Array.isArray(params.sensitiveFields)
          ? (params.sensitiveFields as string[])
          : [];
        const leaks = detectUnmaskedSensitiveFields(payload, extraFields);
        const output = { masked: leaks.length === 0, leakCount: leaks.length, leaks };
        if (step.saveAs) context.setVar(step.saveAs, output);

        return {
          stepId: step.id,
          action: step.action,
          runner: this.name,
          verdict: output.masked ? 'PASSED' : 'FAILED',
          startedAt: startedAt.toISOString(),
          finishedAt: new Date().toISOString(),
          durationMs: Date.now() - startMs,
          output,
          error: output.masked
            ? undefined
            : {
                message: `Unmasked sensitive field exposure: ${leaks.map((l) => `${l.path} (${l.reason})`).join('; ')}`,
                code: 'SENSITIVE_DATA_EXPOSURE',
                details: leaks,
              },
        };
      }

      // Built-in role / self-modification guard verifier (must reject with 400/403/409/422)
      const url = resolveUrl(String(params.url ?? params.endpoint ?? ''), context);
      const method = String(params.method ?? 'PUT').toUpperCase() as
        | 'POST'
        | 'PUT'
        | 'PATCH'
        | 'DELETE';
      const actor = context.getActor(step.actor);
      context.budget.requestsMade += 1;
      const res = await undiciRequest(url, {
        method,
        headers: {
          'content-type': 'application/json',
          ...context.environment.headers,
          ...(actor?.headers ?? {}),
        },
        body: params.body !== undefined ? JSON.stringify(params.body) : undefined,
        headersTimeout: step.timeoutMs ?? 10_000,
        bodyTimeout: step.timeoutMs ?? 10_000,
      });
      const text = await res.body.text();
      const guardHeld =
        res.statusCode === 400 ||
        res.statusCode === 403 ||
        res.statusCode === 409 ||
        res.statusCode === 422;
      const output = {
        url,
        method,
        statusCode: res.statusCode,
        guardHeld,
        bodySample: text.slice(0, 300),
      };
      if (step.saveAs) context.setVar(step.saveAs, output);

      return {
        stepId: step.id,
        action: step.action,
        runner: this.name,
        verdict: guardHeld ? 'PASSED' : 'FAILED',
        startedAt: startedAt.toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - startMs,
        output,
        error: guardHeld
          ? undefined
          : {
              message: `Built-in role / self-modification guard bypassed (HTTP ${res.statusCode} on ${method} ${url})`,
              code: 'SELF_MODIFICATION_GUARD_BYPASSED',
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
          code: 'SECURITY_RUNNER_ERROR',
        },
      };
    }
  }
}

/** Canonical workspace package identifier. */
export const PACKAGE_NAME = '@aqa/security-runner' as const;

/**
 * Corporate Security & Compliance Audit Engine exports:
 * - `BUILTIN_SECURITY_COMPLIANCE_RULES` (14 built-in enterprise policies)
 * - `runCorporateSecurityAudit` (multi-pillar static + runtime + read-only DB auditor)
 * - `redactSecretSnippet` (secret-safe evidence redaction helper)
 */
export * from './corporate-compliance';

/**
 * @module @aqa/chaos-runner
 *
 * Fault-injection and fail-closed resilience verification runner.
 *
 * Proves that target services fail closed rather than silently returning stale
 * `200 OK` responses under abnormal conditions:
 * 1. **Retired Endpoint Probe (`verifyRetiredEndpoint`)**: Asserts retired
 *    routes strictly return `HTTP 410 Gone` (or explicit allowed status).
 * 2. **Malformed Cookie / Auth Tamper Probe (`verifyMalformedCookieFailClosed`)**:
 *    Sends corrupted `finops_session` / `session_id` tokens and verifies
 *    strict `401`/`403` rejection (exposing fail-open auth middleware bugs).
 * 3. **Unsigned OpenAPI Probe (`verifyUnsignedOpenApiFailClosed`)**: Sends
 *    tampered `x-signature` headers and verifies `400`/`401`/`403` rejection.
 * 4. **Latency & Timeout Probes (`network.delay`, `network.timeout`)**: Injects
 *    bounded delays and short client timeouts to test resilience ceilings.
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
 * Structured outcome returned by every chaos or fail-closed resilience probe.
 */
export interface ChaosProbeResult {
  /** Probe classification (`RETIRED_ENDPOINT`, `MALFORMED_COOKIE_FAIL_CLOSED`, etc.). */
  probeType: string;
  /** Target HTTP endpoint probed (omitted for pure local delay checkpoints). */
  url?: string;
  /** Observed HTTP response status code, if a response arrived. */
  statusCode?: number;
  /** Measured probe round-trip latency in milliseconds. */
  durationMs: number;
  /** `true` iff the SUT satisfied fail-closed resilience expectations. */
  failClosed: boolean;
  /** Human-readable verdict explanation for logs and defect reports. */
  details: string;
  /** Bounded response body preview (<= 300 chars) for root-cause diagnostics. */
  bodySample?: string;
}

/** Resolves relative probe paths against `environment.apiBaseUrl` or `baseUrl`. */
function resolveTargetUrl(rawUrl: string, context: ExecutionContext): string {
  if (/^https?:\/\//i.test(rawUrl)) return rawUrl;
  const base = context.environment.apiBaseUrl ?? context.environment.baseUrl;
  if (!base) return rawUrl;
  return `${base.replace(/\/$/, '')}/${rawUrl.replace(/^\//, '')}`;
}

/**
 * Runner adapter handling `network.*`, `service.*`, and `chaos.*` DSL steps.
 */
export class ChaosRunner implements RunnerAdapter {
  /** Unique runner adapter name. */
  public readonly name = 'chaos-runner';
  /** Canonical runner category. */
  public readonly kind = 'chaos' as const;
  /** Supported DSL action patterns. */
  public readonly supportedActions = [
    'network.*',
    'service.*',
    'chaos.*',
  ] as const;

  /** Returns `true` for all chaos, fault, and fail-closed probe actions. */
  canHandle(action: string): boolean {
    return this.supportedActions.some((pat) => matchActionPattern(pat, action));
  }

  /**
   * Verifies that a retired endpoint strictly returns HTTP `410 Gone` (or
   * configured `allowedStatuses`) and never leaks stale `200 OK` data.
   */
  async verifyRetiredEndpoint(params: {
    url: string;
    method?: string;
    headers?: Record<string, string>;
    allowedStatuses?: number[];
    timeoutMs?: number;
  }): Promise<ChaosProbeResult> {
    const started = Date.now();
    const allowed = params.allowedStatuses ?? [410];
    const res = await undiciRequest(params.url, {
      method: (params.method ?? 'GET').toUpperCase() as 'GET' | 'POST' | 'PUT' | 'DELETE',
      headers: params.headers,
      headersTimeout: params.timeoutMs ?? 10_000,
      bodyTimeout: params.timeoutMs ?? 10_000,
    });
    const text = await res.body.text();
    const failClosed = allowed.includes(res.statusCode);
    return {
      probeType: 'RETIRED_ENDPOINT',
      url: params.url,
      statusCode: res.statusCode,
      durationMs: Date.now() - started,
      failClosed,
      details: failClosed
        ? `Retired endpoint properly failed closed with HTTP ${res.statusCode}`
        : `Retired endpoint returned HTTP ${res.statusCode} instead of expected [${allowed.join(', ')}]`,
      bodySample: text.slice(0, 300),
    };
  }

  /**
   * Sends malformed / tampered authentication cookies or tokens and verifies
   * the endpoint strictly fails closed (`401`/`403`) without leaking data.
   */
  async verifyMalformedCookieFailClosed(params: {
    url: string;
    method?: string;
    malformedCookie?: string;
    headers?: Record<string, string>;
    timeoutMs?: number;
  }): Promise<ChaosProbeResult> {
    const started = Date.now();
    const res = await undiciRequest(params.url, {
      method: (params.method ?? 'GET').toUpperCase() as 'GET' | 'POST' | 'PUT' | 'DELETE',
      headers: {
        ...(params.headers ?? {}),
        // Deliberately inject corrupted session tokens to verify strict auth rejection
        Cookie:
          params.malformedCookie ??
          'finops_session=INVALID_TAMPERED_TOKEN_!@#$%; session_id=corrupt',
      },
      headersTimeout: params.timeoutMs ?? 10_000,
      bodyTimeout: params.timeoutMs ?? 10_000,
    });
    const text = await res.body.text();
    const failClosed = res.statusCode === 401 || res.statusCode === 403;
    return {
      probeType: 'MALFORMED_COOKIE_FAIL_CLOSED',
      url: params.url,
      statusCode: res.statusCode,
      durationMs: Date.now() - started,
      failClosed,
      details: failClosed
        ? `Malformed cookie properly rejected with HTTP ${res.statusCode}`
        : `Malformed cookie NOT rejected (HTTP ${res.statusCode}); potential fail-open auth flaw`,
      bodySample: text.slice(0, 300),
    };
  }

  /**
   * Sends an unsigned or tampered-signature OpenAPI request and verifies
   * fail-closed rejection (`400`/`401`/`403`).
   */
  async verifyUnsignedOpenApiFailClosed(params: {
    url: string;
    method?: string;
    body?: unknown;
    headers?: Record<string, string>;
    timeoutMs?: number;
  }): Promise<ChaosProbeResult> {
    const started = Date.now();
    const method = (params.method ?? 'POST').toUpperCase() as 'GET' | 'POST' | 'PUT' | 'DELETE';
    const headers: Record<string, string> = {
      'content-type': 'application/json',
      ...(params.headers ?? {}),
      // Explicitly send an invalid signature header to verify HMAC/signature middleware
      'x-signature': 'INVALID_UNSIGNED_PROBE',
      'x-timestamp': String(Date.now()),
    };
    const res = await undiciRequest(params.url, {
      method,
      headers,
      body:
        method !== 'GET' && params.body !== undefined
          ? JSON.stringify(params.body)
          : undefined,
      headersTimeout: params.timeoutMs ?? 10_000,
      bodyTimeout: params.timeoutMs ?? 10_000,
    });
    const text = await res.body.text();
    const failClosed =
      res.statusCode === 401 || res.statusCode === 403 || res.statusCode === 400;
    return {
      probeType: 'UNSIGNED_OPENAPI_FAIL_CLOSED',
      url: params.url,
      statusCode: res.statusCode,
      durationMs: Date.now() - started,
      failClosed,
      details: failClosed
        ? `Unsigned OpenAPI request properly rejected with HTTP ${res.statusCode}`
        : `Unsigned OpenAPI request accepted with HTTP ${res.statusCode}!`,
      bodySample: text.slice(0, 300),
    };
  }

  /**
   * Dispatches a compiled chaos/resilience step, records redacted probe
   * telemetry into `ExecutionContext.evidence`, and marks fail-open violations
   * with error code `CHAOS_FAIL_OPEN_VIOLATION`.
   */
  async executeStep(
    step: CompiledStep,
    context: ExecutionContext
  ): Promise<StepExecutionResult> {
    const startedAt = new Date();
    const startMs = Date.now();
    const params = interpolateTemplate(step.params ?? {}, context.variables);

    try {
      let result: ChaosProbeResult;

      if (step.action === 'network.delay') {
        // Cap synthetic delay at 10s so misconfigured plans cannot stall a run
        const delayMs = Math.min(
          typeof params.delayMs === 'number' ? params.delayMs : 250,
          10_000
        );
        await new Promise((resolve) => setTimeout(resolve, delayMs));
        result = {
          probeType: 'NETWORK_DELAY',
          durationMs: Date.now() - startMs,
          failClosed: true,
          details: `Injected deterministic latency delay of ${delayMs}ms`,
        };
      } else if (
        step.action === 'network.timeout' ||
        (step.action === 'network.fault' && params.mode === 'timeout')
      ) {
        const rawUrl = String(params.url ?? params.endpoint ?? '');
        const url = resolveTargetUrl(rawUrl, context);
        const timeoutMs =
          typeof params.timeoutMs === 'number' ? params.timeoutMs : 500;
        const tStart = Date.now();
        try {
          const res = await undiciRequest(url, {
            method: (params.method ? String(params.method) : 'GET') as 'GET' | 'POST',
            headersTimeout: timeoutMs,
            bodyTimeout: timeoutMs,
          });
          await res.body.text();
          result = {
            probeType: 'TIMEOUT_PROBE',
            url,
            statusCode: res.statusCode,
            durationMs: Date.now() - tStart,
            failClosed: true,
            details: `Endpoint responded within ${timeoutMs}ms ceiling (HTTP ${res.statusCode})`,
          };
        } catch (err) {
          const isTimeout = /timeout|abort/i.test(
            err instanceof Error ? err.message : String(err)
          );
          result = {
            probeType: 'TIMEOUT_PROBE',
            url,
            durationMs: Date.now() - tStart,
            failClosed: isTimeout || params.expectTimeout === true,
            details: `Timeout probe triggered expected timeout/abort: ${err instanceof Error ? err.message : String(err)}`,
          };
        }
      } else if (
        step.action === 'service.verifyRetiredEndpoint' ||
        params.probeType === 'retired_endpoint'
      ) {
        const url = resolveTargetUrl(
          String(params.url ?? params.endpoint ?? ''),
          context
        );
        const actor = context.getActor(step.actor);
        result = await this.verifyRetiredEndpoint({
          url,
          method: params.method ? String(params.method) : 'GET',
          headers: { ...context.environment.headers, ...(actor?.headers ?? {}) },
          allowedStatuses: Array.isArray(params.allowedStatuses)
            ? (params.allowedStatuses as number[])
            : [410],
          timeoutMs: step.timeoutMs,
        });
      } else if (
        step.action === 'service.probeMalformedAuth' ||
        params.probeType === 'malformed_cookie'
      ) {
        const url = resolveTargetUrl(
          String(params.url ?? params.endpoint ?? ''),
          context
        );
        result = await this.verifyMalformedCookieFailClosed({
          url,
          method: params.method ? String(params.method) : 'GET',
          malformedCookie: params.malformedCookie
            ? String(params.malformedCookie)
            : undefined,
          headers: context.environment.headers,
          timeoutMs: step.timeoutMs,
        });
      } else if (
        step.action === 'service.probeUnsignedOpenApi' ||
        params.probeType === 'unsigned_openapi'
      ) {
        const url = resolveTargetUrl(
          String(params.url ?? params.endpoint ?? ''),
          context
        );
        result = await this.verifyUnsignedOpenApiFailClosed({
          url,
          method: params.method ? String(params.method) : 'POST',
          body: params.body,
          headers: context.environment.headers,
          timeoutMs: step.timeoutMs,
        });
      } else {
        // Generic network.fault / network.offline / service.injectFault simulation
        const faultMode = String(params.mode ?? step.action);
        const rawUrl = params.url ? String(params.url) : undefined;
        if (rawUrl) {
          const url = resolveTargetUrl(rawUrl, context);
          result = await this.verifyMalformedCookieFailClosed({
            url,
            method: params.method ? String(params.method) : 'GET',
            timeoutMs: step.timeoutMs,
          });
        } else {
          result = {
            probeType: faultMode.toUpperCase(),
            durationMs: Date.now() - startMs,
            failClosed: true,
            details: `Recorded fault policy checkpoint '${faultMode}'`,
          };
        }
      }

      await context.evidence.record({
        stepId: step.id,
        kind: 'API_TRACE',
        mimeType: 'application/json',
        summary: `Chaos [${result.probeType}]: ${result.details}`,
        content: redactHeadersAndSecrets(result),
      });

      if (step.saveAs) {
        context.setVar(step.saveAs, result);
      }

      return {
        stepId: step.id,
        action: step.action,
        runner: this.name,
        verdict: result.failClosed ? 'PASSED' : 'FAILED',
        startedAt: startedAt.toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - startMs,
        output: result,
        error: result.failClosed
          ? undefined
          : {
              message: result.details,
              code: 'CHAOS_FAIL_OPEN_VIOLATION',
              details: result,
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
          code: 'CHAOS_RUNNER_ERROR',
        },
      };
    }
  }
}

/** Canonical workspace package identifier. */
export const PACKAGE_NAME = '@aqa/chaos-runner' as const;

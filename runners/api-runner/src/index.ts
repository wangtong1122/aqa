/**
 * @module @aqa/api-runner
 *
 * HTTP/REST API execution runner and multi-actor authentication engine backed
 * by `undici` and `Ajv`.
 *
 * Key capabilities:
 * 1. **6 Pluggable Auth Strategies**: `none`, `basic`, `api-key` (header or
 *    query param), `bearer` (static or dynamic token exchange), `cookie`, and
 *    the 2-step `finops-aes-sms` gateway handshake (AES-128-ECB + PKCS7
 *    encrypted SMS login -> `Set-Cookie: finops_session` -> `getCompanyInfo`
 *    tenant/team context resolution).
 * 2. **Automatic Secret Redaction**: Every captured `ApiTraceRecord` is
 *    scrubbed via `@aqa/evidence-sdk` before recording or persisting to disk.
 * 3. **Policy & Schema Enforcement**: Enforces outbound host allowlists via
 *    `PolicyEngine`, validates JSON schemas with `ajv` + `ajv-formats`, and
 *    supports declarative `step.extract` variable extraction.
 */
import Ajv from 'ajv';
import addFormats from 'ajv-formats';
import CryptoJS from 'crypto-js';
import { request as undiciRequest } from 'undici';
import type { CompiledStep } from '@aqa/dsl-compiler';
import {
  EvidenceStore,
  redactHeadersAndSecrets,
} from '@aqa/evidence-sdk';
import {
  interpolateTemplate,
  matchActionPattern,
  resolveVariablePath,
  type ActorSession,
  type ApiTraceRecord,
  type CookieRecord,
  type ExecutionContext,
  type RunnerAdapter,
  type StepExecutionResult,
} from '@aqa/runner-sdk';
import type { AuthStrategy, TargetActor, TargetProfile } from '@aqa/shared-types';

/**
 * Default 16-byte UTF-8 AES-128-ECB key expected by the FinOps gateway
 * `/company-api/anonymous/pc/login` endpoint.
 */
export const DEFAULT_FINOPS_AES_KEY = 'TJngXa4Y6BSWIw==';

/**
 * Encrypts plaintext with AES-ECB + PKCS7 padding using UTF-8 key bytes and
 * returns Base64 ciphertext matching the FinOps gateway login protocol.
 *
 * @param plain Plaintext phone number or SMS verification code.
 * @param key UTF-8 AES key string (defaults to `DEFAULT_FINOPS_AES_KEY`).
 * @returns Base64-encoded AES-ECB ciphertext.
 */
export function encryptFinopsAesEcb(
  plain: string,
  key: string = DEFAULT_FINOPS_AES_KEY
): string {
  const parsedKey = CryptoJS.enc.Utf8.parse(key);
  const encrypted = CryptoJS.AES.encrypt(plain, parsedKey, {
    mode: CryptoJS.mode.ECB,
    padding: CryptoJS.pad.Pkcs7,
  });
  return encrypted.toString();
}

/**
 * Decrypts Base64 AES-ECB + PKCS7 ciphertext produced by `encryptFinopsAesEcb`
 * back into UTF-8 plaintext (used for verification and mock server tests).
 */
export function decryptFinopsAesEcb(
  cipherBase64: string,
  key: string = DEFAULT_FINOPS_AES_KEY
): string {
  const parsedKey = CryptoJS.enc.Utf8.parse(key);
  const decrypted = CryptoJS.AES.decrypt(cipherBase64, parsedKey, {
    mode: CryptoJS.mode.ECB,
    padding: CryptoJS.pad.Pkcs7,
  });
  return decrypted.toString(CryptoJS.enc.Utf8);
}

/** Minimal policy guard contract for outbound host allowlist enforcement. */
export interface ApiPolicyGuard {
  /** Throws when `url` targets a host outside `allowlist`. */
  assertAllowedHost?(url: string, allowlist?: readonly string[]): void;
}

/** Configuration options for constructing an `ApiRunner`. */
export interface ApiRunnerOptions {
  /** Optional persistent `EvidenceStore` for writing redacted API trace JSON files. */
  evidenceStore?: EvidenceStore;
  /** Optional policy guard rejecting non-allowlisted outbound hosts. */
  policyEngine?: ApiPolicyGuard;
  /** Explicit host allowlist overriding `targetProfile.policies.allowedHosts`. */
  allowedHosts?: string[];
  /** Default HTTP headers & body timeout in milliseconds (defaults to `15000`). */
  defaultTimeoutMs?: number;
}

/** Lowercases HTTP response header keys and joins multi-value arrays into strings. */
function normalizeHeaders(
  raw: Record<string, string | string[] | undefined>
): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(raw)) {
    if (v === undefined) continue;
    out[k.toLowerCase()] = Array.isArray(v) ? v.join('; ') : v;
  }
  return out;
}

/**
 * Parses one or more HTTP `Set-Cookie` headers into structured `CookieRecord`
 * objects preserving `domain`, `path`, `httpOnly`, and `secure` attributes.
 */
function parseSetCookieHeaders(
  setCookieRaw: string | string[] | undefined
): CookieRecord[] {
  if (!setCookieRaw) return [];
  const list = Array.isArray(setCookieRaw) ? setCookieRaw : [setCookieRaw];
  const cookies: CookieRecord[] = [];
  for (const header of list) {
    const parts = header.split(';').map((p) => p.trim());
    if (parts.length === 0) continue;
    const eqIdx = parts[0].indexOf('=');
    if (eqIdx <= 0) continue;
    const name = parts[0].slice(0, eqIdx).trim();
    const value = parts[0].slice(eqIdx + 1).trim();
    const cookie: CookieRecord = { name, value };
    for (const attr of parts.slice(1)) {
      const [ak, av] = attr.split('=').map((s) => s.trim());
      const lower = ak.toLowerCase();
      if (lower === 'domain') cookie.domain = av;
      else if (lower === 'path') cookie.path = av;
      else if (lower === 'httponly') cookie.httpOnly = true;
      else if (lower === 'secure') cookie.secure = true;
    }
    cookies.push(cookie);
  }
  return cookies;
}

/** Formats stored `CookieRecord`s into a single outbound HTTP `Cookie` header value. */
function buildCookieHeader(cookies: readonly CookieRecord[]): string {
  return cookies.map((c) => `${c.name}=${c.value}`).join('; ');
}

/**
 * Resolves a relative API path against `baseUrl` and appends non-null query
 * string parameters safely via `URLSearchParams`.
 */
function resolveFullUrl(
  rawUrl: string,
  baseUrl?: string,
  query?: Record<string, unknown>
): string {
  let finalUrl: string;
  if (/^https?:\/\//i.test(rawUrl)) {
    finalUrl = rawUrl;
  } else if (baseUrl) {
    const normalizedBase = baseUrl.endsWith('/') ? baseUrl.slice(0, -1) : baseUrl;
    const normalizedPath = rawUrl.startsWith('/') ? rawUrl : `/${rawUrl}`;
    finalUrl = `${normalizedBase}${normalizedPath}`;
  } else {
    finalUrl = rawUrl;
  }

  if (query && Object.keys(query).length > 0) {
    const parsed = new URL(finalUrl);
    for (const [k, v] of Object.entries(query)) {
      if (v !== undefined && v !== null) {
        parsed.searchParams.set(k, String(v));
      }
    }
    finalUrl = parsed.toString();
  }
  return finalUrl;
}

/** Evaluates a dot/bracket extraction path against an arbitrary JSON response body. */
function extractByPath(obj: unknown, dotPath: string): unknown {
  if (!dotPath) return obj;
  return resolveVariablePath(dotPath, { root: obj }).found
    ? resolveVariablePath(dotPath, { root: obj }).value
    : resolveVariablePath(`root.${dotPath}`, { root: obj }).value;
}

/**
 * Executes a single HTTP request via `undici`, automatically serializing JSON
 * request bodies, capturing `Set-Cookie` headers, measuring duration, and
 * parsing JSON responses when `content-type` or body framing indicates JSON.
 */
async function performHttpCall(params: {
  method: string;
  url: string;
  headers?: Record<string, string>;
  body?: unknown;
  timeoutMs?: number;
}): Promise<{
  statusCode: number;
  headers: Record<string, string>;
  setCookies: CookieRecord[];
  body: unknown;
  rawText: string;
  durationMs: number;
}> {
  const startedAt = Date.now();
  const reqHeaders: Record<string, string> = { ...(params.headers ?? {}) };
  let serializedBody: string | Buffer | undefined;

  if (params.body !== undefined && params.body !== null && params.method !== 'GET' && params.method !== 'HEAD') {
    if (typeof params.body === 'string' || Buffer.isBuffer(params.body)) {
      serializedBody = params.body;
    } else {
      serializedBody = JSON.stringify(params.body);
      const hasContentType = Object.keys(reqHeaders).some(
        (k) => k.toLowerCase() === 'content-type'
      );
      if (!hasContentType) {
        reqHeaders['content-type'] = 'application/json';
      }
    }
  }

  const res = await undiciRequest(params.url, {
    method: params.method as 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE' | 'HEAD',
    headers: reqHeaders,
    body: serializedBody,
    headersTimeout: params.timeoutMs ?? 15_000,
    bodyTimeout: params.timeoutMs ?? 15_000,
  });

  const rawText = await res.body.text();
  const durationMs = Date.now() - startedAt;
  const setCookies = parseSetCookieHeaders(res.headers['set-cookie']);
  const headers = normalizeHeaders(
    res.headers as Record<string, string | string[] | undefined>
  );

  // Attempt JSON parsing for application/json responses or JSON-framed text bodies
  let parsedBody: unknown = rawText;
  const contentType = headers['content-type'] ?? '';
  if (
    contentType.includes('application/json') ||
    rawText.trim().startsWith('{') ||
    rawText.trim().startsWith('[')
  ) {
    try {
      parsedBody = JSON.parse(rawText);
    } catch {
      parsedBody = rawText;
    }
  }

  return {
    statusCode: res.statusCode,
    headers,
    setCookies,
    body: parsedBody,
    rawText,
    durationMs,
  };
}

/**
 * Runner adapter executing all HTTP REST calls (`api.get`, `api.post`,
 * `api.put`, `api.patch`, `api.delete`, `api.head`, `api.request`), inline
 * JSON Schema checks (`api.assertSchema`), and actor authentication
 * (`actor.login`, `actor.switch`).
 */
export class ApiRunner implements RunnerAdapter {
  /** Unique runner adapter name. */
  public readonly name = 'api-runner';
  /** Canonical runner category. */
  public readonly kind = 'api' as const;
  /** Action patterns matched by `RunnerRegistry` (explicitly excluding `api.fuzz`). */
  public readonly supportedActions = [
    'api.*',
    'api.get',
    'api.post',
    'api.put',
    'api.patch',
    'api.delete',
    'api.head',
    'api.request',
    'api.assertSchema',
    'actor.login',
    'actor.switch',
  ] as const;

  private readonly ajv: Ajv;
  private readonly evidenceStore?: EvidenceStore;
  private readonly policyEngine?: ApiPolicyGuard;
  private readonly allowedHosts?: string[];
  private readonly defaultTimeoutMs: number;

  constructor(options: ApiRunnerOptions = {}) {
    this.ajv = new Ajv({ allErrors: true, strict: false });
    addFormats(this.ajv);
    this.evidenceStore = options.evidenceStore;
    this.policyEngine = options.policyEngine;
    this.allowedHosts = options.allowedHosts;
    this.defaultTimeoutMs = options.defaultTimeoutMs ?? 15_000;
  }

  /** Returns `true` for supported API/actor actions while deferring `api.fuzz` to `FuzzRunner`. */
  canHandle(action: string): boolean {
    if (action === 'api.fuzz') return false;
    return this.supportedActions.some((pat) => matchActionPattern(pat, action));
  }

  /** Verifies that `url` complies with explicit or profile-level `allowedHosts` before sending HTTP traffic. */
  private checkHostPolicy(url: string, context: ExecutionContext): void {
    const profile = context.metadata.targetProfile as TargetProfile | undefined;
    const allowlist =
      this.allowedHosts ??
      (profile?.policies?.allowedHosts?.length
        ? profile.policies.allowedHosts
        : undefined);
    if (allowlist && allowlist.length > 0 && this.policyEngine?.assertAllowedHost) {
      this.policyEngine.assertAllowedHost(url, allowlist);
    }
  }

  /** Resolves the effective API base URL from step override, execution environment, or `TargetProfile`. */
  private resolveBaseUrl(
    context: ExecutionContext,
    explicitBaseUrl?: string
  ): string | undefined {
    if (explicitBaseUrl) return explicitBaseUrl;
    if (context.environment.apiBaseUrl) return context.environment.apiBaseUrl;
    if (context.environment.baseUrl) return context.environment.baseUrl;
    const profile = context.metadata.targetProfile as TargetProfile | undefined;
    const apiEp = profile?.endpoints?.find((e) => e.kind === 'api');
    return apiEp?.baseUrl ?? profile?.endpoints?.[0]?.baseUrl;
  }

  /** Looks up a matching actor definition from `TargetProfile.actors` by ID or display name. */
  private findProfileActor(
    actorId: string,
    context: ExecutionContext
  ): TargetActor | undefined {
    const profile = context.metadata.targetProfile as TargetProfile | undefined;
    return profile?.actors?.find((a) => a.id === actorId || a.name === actorId);
  }

  /**
   * Executes the configured authentication handshake for an actor and returns
   * a ready-to-use `ActorSession` (headers, cookies, token, tenant context)
   * alongside redacted authentication traces.
   *
   * For `finops-aes-sms`, performs the full 2-step gateway handshake:
   * 1. AES-128-ECB PKCS7 encrypt `phone` & `code` -> `POST /company-api/anonymous/pc/login` -> capture `finops_session` cookie.
   * 2. `POST /company-api/anonymous/pc/getCompanyInfo` with `x-company-id` -> hydrate `x-company-id` & `x-team-id` session headers.
   */
  async authenticateActor(params: {
    actorId: string;
    role: string;
    tenantId?: string;
    authStrategy: AuthStrategy;
    credentials?: Record<string, unknown>;
    defaultHeaders?: Record<string, string>;
    gatewayBaseUrl?: string;
    companyInfoUrl?: string;
    companyId?: string | number;
    timeoutMs?: number;
  }): Promise<{ session: ActorSession; traces: ApiTraceRecord[] }> {
    const traces: ApiTraceRecord[] = [];
    const baseHeaders: Record<string, string> = { ...(params.defaultHeaders ?? {}) };
    const strategy = params.authStrategy;

    // Strategy 1: Anonymous / unauthenticated session preserving default headers
    if (strategy.type === 'none') {
      return {
        session: {
          actorId: params.actorId,
          role: params.role,
          tenantId: params.tenantId,
          authStrategy: 'none',
          headers: baseHeaders,
          authenticatedAt: new Date().toISOString(),
        },
        traces,
      };
    }

    // Strategy 2: RFC 7617 HTTP Basic Authentication (`base64(username:password)`)
    if (strategy.type === 'basic') {
      const encoded = Buffer.from(
        `${strategy.username}:${strategy.password}`,
        'utf8'
      ).toString('base64');
      return {
        session: {
          actorId: params.actorId,
          role: params.role,
          tenantId: params.tenantId,
          authStrategy: 'basic',
          headers: {
            ...baseHeaders,
            Authorization: `Basic ${encoded}`,
          },
          authenticatedAt: new Date().toISOString(),
        },
        traces,
      };
    }

    // Strategy 3: Static API Key injected via custom header (`x-api-key`) or query parameter
    if (strategy.type === 'api-key') {
      const headers = { ...baseHeaders };
      if (strategy.headerName) {
        headers[strategy.headerName] = strategy.key;
      } else if (!strategy.queryParam) {
        headers['x-api-key'] = strategy.key;
      }
      return {
        session: {
          actorId: params.actorId,
          role: params.role,
          tenantId: params.tenantId,
          authStrategy: 'api-key',
          token: strategy.key,
          headers,
          metadata: strategy.queryParam
            ? { apiKeyQueryParam: strategy.queryParam, apiKey: strategy.key }
            : undefined,
          authenticatedAt: new Date().toISOString(),
        },
        traces,
      };
    }

    // Strategy 4: OAuth2 / JWT Bearer token (either pre-supplied staticToken or
    // exchanged dynamically via `tokenUrl` and extracted with `tokenPath`)
    if (strategy.type === 'bearer') {
      let token = strategy.staticToken;
      if (!token && strategy.tokenUrl) {
        const url = resolveFullUrl(strategy.tokenUrl, params.gatewayBaseUrl);
        const res = await performHttpCall({
          method: strategy.method ?? 'POST',
          url,
          headers: { ...baseHeaders, ...(strategy.headers ?? {}) },
          body: strategy.bodyTemplate,
          timeoutMs: params.timeoutMs ?? this.defaultTimeoutMs,
        });
        traces.push(
          redactHeadersAndSecrets({
            method: strategy.method ?? 'POST',
            url,
            requestHeaders: { ...baseHeaders, ...(strategy.headers ?? {}) },
            requestBody: strategy.bodyTemplate,
            statusCode: res.statusCode,
            responseHeaders: res.headers,
            responseBody: res.body,
            durationMs: res.durationMs,
            timestamp: new Date().toISOString(),
          })
        );
        const extracted = extractByPath(res.body, strategy.tokenPath ?? 'data.token');
        if (typeof extracted !== 'string' || !extracted) {
          throw new Error(
            `Bearer auth failed for actor '${params.actorId}': status=${res.statusCode}, token not found at '${strategy.tokenPath}'`
          );
        }
        token = extracted;
      }
      if (!token) {
        throw new Error(
          `Bearer auth requires either staticToken or tokenUrl for actor '${params.actorId}'`
        );
      }
      const headerName = strategy.headerName ?? 'Authorization';
      const prefix = strategy.prefix ?? 'Bearer ';
      return {
        session: {
          actorId: params.actorId,
          role: params.role,
          tenantId: params.tenantId,
          authStrategy: 'bearer',
          token,
          headers: {
            ...baseHeaders,
            [headerName]: `${prefix}${token}`,
          },
          authenticatedAt: new Date().toISOString(),
        },
        traces,
      };
    }

    // Strategy 5: Session-cookie form/JSON login capturing all `Set-Cookie` headers
    // into the actor's cookie jar for automatic replay on subsequent requests
    if (strategy.type === 'cookie') {
      const url = resolveFullUrl(strategy.loginUrl, params.gatewayBaseUrl);
      const res = await performHttpCall({
        method: strategy.method ?? 'POST',
        url,
        headers: { ...baseHeaders, ...(strategy.headers ?? {}) },
        body: strategy.bodyTemplate,
        timeoutMs: params.timeoutMs ?? this.defaultTimeoutMs,
      });
      traces.push(
        redactHeadersAndSecrets({
          method: strategy.method ?? 'POST',
          url,
          requestHeaders: { ...baseHeaders, ...(strategy.headers ?? {}) },
          requestBody: strategy.bodyTemplate,
          statusCode: res.statusCode,
          responseHeaders: res.headers,
          responseBody: res.body,
          durationMs: res.durationMs,
          timestamp: new Date().toISOString(),
        })
      );
      if (res.statusCode >= 400) {
        throw new Error(
          `Cookie login failed for actor '${params.actorId}': HTTP ${res.statusCode}`
        );
      }
      const cookieHeader = buildCookieHeader(res.setCookies);
      return {
        session: {
          actorId: params.actorId,
          role: params.role,
          tenantId: params.tenantId,
          authStrategy: 'cookie',
          cookies: res.setCookies,
          headers: {
            ...baseHeaders,
            ...(cookieHeader ? { Cookie: cookieHeader } : {}),
          },
          authenticatedAt: new Date().toISOString(),
        },
        traces,
      };
    }

    // Strategy 6: FinOps Gateway 2-Step AES-128-ECB SMS Login Protocol
    // Step 1 posts AES-ECB encrypted phone + SMS code to `/company-api/anonymous/pc/login`
    // and receives the HttpOnly `finops_session` JWT cookie.
    // Step 2 calls `/company-api/anonymous/pc/getCompanyInfo` to bind `x-company-id`
    // and `x-team-id` multi-tenant routing headers onto the ActorSession.
    if (strategy.type === 'finops-aes-sms') {
      const aesKey = strategy.aesKey || DEFAULT_FINOPS_AES_KEY;
      const phone =
        strategy.phone ||
        String(params.credentials?.phone ?? params.credentials?.username ?? '');
      const code =
        strategy.fixedSmsCode ??
        String(
          params.credentials?.code ??
            params.credentials?.smsCode ??
            strategy.password ??
            '123456'
        );

      const gatewayBase =
        params.gatewayBaseUrl ??
        (() => {
          if (/^https?:\/\//i.test(strategy.loginUrl)) {
            return new URL(strategy.loginUrl).origin;
          }
          return undefined;
        })();

      const loginUrl = resolveFullUrl(
        strategy.loginUrl || '/company-api/anonymous/pc/login',
        gatewayBase
      );

      // Step 1: AES-128-ECB encrypt phone & SMS code per FinOps gateway security protocol
      const encryptedPhone = encryptFinopsAesEcb(phone, aesKey);
      const encryptedCode = encryptFinopsAesEcb(code, aesKey);

      const loginHeaders: Record<string, string> = {
        ...baseHeaders,
        'x-web-platform': 'pc-emp',
        'content-type': 'application/json',
        ...(strategy.extraHeaders ?? {}),
      };
      const loginBody: Record<string, unknown> = {
        ...(strategy.extraBody ?? {}),
        phone: encryptedPhone,
        code: encryptedCode,
      };

      const loginRes = await performHttpCall({
        method: 'POST',
        url: loginUrl,
        headers: loginHeaders,
        body: loginBody,
        timeoutMs: params.timeoutMs ?? this.defaultTimeoutMs,
      });

      traces.push(
        redactHeadersAndSecrets({
          method: 'POST',
          url: loginUrl,
          requestHeaders: loginHeaders,
          requestBody: { phone: '[ENCRYPTED]', code: '[ENCRYPTED]' },
          statusCode: loginRes.statusCode,
          responseHeaders: loginRes.headers,
          responseBody: loginRes.body,
          durationMs: loginRes.durationMs,
          timestamp: new Date().toISOString(),
        })
      );

      if (loginRes.statusCode >= 400) {
        throw new Error(
          `finops-aes-sms login failed for actor '${params.actorId}': HTTP ${loginRes.statusCode}`
        );
      }

      const cookies = loginRes.setCookies;
      const sessionCookie =
        cookies.find((c) => c.name === 'finops_session') ?? cookies[0];
      const cookieHeader = buildCookieHeader(cookies);

      // Step 2: Hydrate company & team routing headers via /company-api/anonymous/pc/getCompanyInfo
      const rawCompanyId =
        params.companyId ??
        params.credentials?.companyId ??
        strategy.extraBody?.companyId ??
        params.tenantId ??
        extractByPath(loginRes.body, 'data.companyId') ??
        extractByPath(loginRes.body, 'data.companyList[0].companyId') ??
        extractByPath(loginRes.body, 'data.companyList[0].id') ??
        '1';

      const numericOrStrCompanyId = /^\d+$/.test(String(rawCompanyId))
        ? Number(rawCompanyId)
        : rawCompanyId;

      const companyInfoUrl = resolveFullUrl(
        params.companyInfoUrl ?? '/company-api/anonymous/pc/getCompanyInfo',
        gatewayBase ?? new URL(loginUrl).origin
      );

      const companyHeaders: Record<string, string> = {
        ...baseHeaders,
        'x-web-platform': 'pc-emp',
        'x-company-id': String(rawCompanyId),
        'x-team-id': '0',
        'content-type': 'application/json',
        ...(cookieHeader ? { Cookie: cookieHeader } : {}),
        ...(strategy.extraHeaders ?? {}),
      };

      const companyRes = await performHttpCall({
        method: 'POST',
        url: companyInfoUrl,
        headers: companyHeaders,
        body: { companyId: numericOrStrCompanyId },
        timeoutMs: params.timeoutMs ?? this.defaultTimeoutMs,
      });

      traces.push(
        redactHeadersAndSecrets({
          method: 'POST',
          url: companyInfoUrl,
          requestHeaders: companyHeaders,
          requestBody: { companyId: numericOrStrCompanyId },
          statusCode: companyRes.statusCode,
          responseHeaders: companyRes.headers,
          responseBody: companyRes.body,
          durationMs: companyRes.durationMs,
          timestamp: new Date().toISOString(),
        })
      );

      // Merge any refreshed cookies returned by step 2 without losing finops_session
      const mergedCookies = [...cookies];
      for (const c of companyRes.setCookies) {
        const idx = mergedCookies.findIndex((existing) => existing.name === c.name);
        if (idx >= 0) mergedCookies[idx] = c;
        else mergedCookies.push(c);
      }

      const resolvedCompanyId = String(
        extractByPath(companyRes.body, 'data.companyId') ??
          extractByPath(companyRes.body, 'data.id') ??
          rawCompanyId
      );
      const resolvedTeamId = String(
        extractByPath(companyRes.body, 'data.teamId') ??
          extractByPath(companyRes.body, 'data.team_id') ??
          extractByPath(companyRes.body, 'data.defaultTeamId') ??
          extractByPath(companyRes.body, 'data.teamList[0].teamId') ??
          extractByPath(companyRes.body, 'data.teamList[0].id') ??
          params.credentials?.teamId ??
          '0'
      );

      const finalCookieHeader = buildCookieHeader(mergedCookies);
      const sessionHeaders: Record<string, string> = {
        ...baseHeaders,
        'x-web-platform': 'pc-emp',
        'x-company-id': resolvedCompanyId,
        'x-team-id': resolvedTeamId,
        ...(finalCookieHeader ? { Cookie: finalCookieHeader } : {}),
      };

      const maybeToken =
        (typeof extractByPath(loginRes.body, strategy.tokenPath ?? 'data.token') === 'string'
          ? String(extractByPath(loginRes.body, strategy.tokenPath ?? 'data.token'))
          : undefined) ?? sessionCookie?.value;

      return {
        session: {
          actorId: params.actorId,
          role: params.role,
          tenantId: resolvedCompanyId,
          authStrategy: 'finops-aes-sms',
          token: maybeToken,
          cookies: mergedCookies,
          headers: sessionHeaders,
          authenticatedAt: new Date().toISOString(),
          metadata: {
            companyId: resolvedCompanyId,
            teamId: resolvedTeamId,
            companyInfoStatus: companyRes.statusCode,
          },
        },
        traces,
      };
    }

    // Custom strategy fallback
    return {
      session: {
        actorId: params.actorId,
        role: params.role,
        tenantId: params.tenantId,
        authStrategy: 'custom',
        headers: baseHeaders,
        authenticatedAt: new Date().toISOString(),
      },
      traces,
    };
  }

  /**
   * Executes a single compiled API or actor authentication step, recording
   * redacted traces, enforcing host allowlists, validating optional response
   * schemas / expected statuses, and publishing outputs into `context.variables`.
   */
  async executeStep(
    step: CompiledStep,
    context: ExecutionContext
  ): Promise<StepExecutionResult> {
    const startedAt = new Date();
    const startMs = Date.now();
    const interpolatedParams = interpolateTemplate(
      step.params ?? {},
      context.variables
    );

    try {
      // Action 1: `actor.switch` — switches active actor context for multi-role RBAC tests
      // without re-executing the login handshake.
      if (step.action === 'actor.switch') {
        const targetActor = String(
          interpolatedParams.actor ?? interpolatedParams.actorId ?? step.actor ?? ''
        );
        if (!targetActor || !context.actors.has(targetActor)) {
          throw new Error(`Actor '${targetActor}' is not authenticated in context`);
        }
        context.activeActorId = targetActor;
        return {
          stepId: step.id,
          action: step.action,
          runner: this.name,
          verdict: 'PASSED',
          startedAt: startedAt.toISOString(),
          finishedAt: new Date().toISOString(),
          durationMs: Date.now() - startMs,
          output: { activeActorId: targetActor },
        };
      }

      // Action 2: `actor.login` — resolves actor auth configuration with priority:
      // explicit step params -> TargetProfile actor -> DSL actor declaration -> fallback.
      if (step.action === 'actor.login') {
        const actorId = String(
          interpolatedParams.actor ??
            interpolatedParams.actorId ??
            step.actor ??
            'default'
        );
        const profileActor = this.findProfileActor(actorId, context);
        const dslActor = context.plan.actors.find((a) => a.id === actorId);

      // Synthesize an inline AuthStrategy from step params / DSL actor when TargetProfile
      // does not already define a full auth configuration for `actorId`.
      const strategy: AuthStrategy =
          (interpolatedParams.authStrategy as AuthStrategy | undefined) ??
          profileActor?.authStrategy ??
          (() => {
            const stratType = String(
              interpolatedParams.strategy ??
                dslActor?.authStrategy ??
                'none'
            );
            // FinOps AES-128-ECB encrypted SMS login flow
            if (stratType === 'finops-aes-sms') {
              return {
                type: 'finops-aes-sms' as const,
                loginUrl: String(
                  interpolatedParams.loginUrl ?? '/company-api/anonymous/pc/login'
                ),
                phone: String(
                  interpolatedParams.phone ?? dslActor?.credentials?.phone ?? ''
                ),
                aesKey: String(
                  interpolatedParams.aesKey ?? DEFAULT_FINOPS_AES_KEY
                ),
                aesMode: 'ECB' as const,
                fixedSmsCode: String(
                  interpolatedParams.code ??
                    interpolatedParams.fixedSmsCode ??
                    dslActor?.credentials?.code ??
                    '123456'
                ),
                tokenPath: 'data.token',
                headerName: 'Authorization',
                prefix: 'Bearer ',
                cookieMode: true,
              };
            }
            // Standard Bearer / OAuth2 token exchange
            if (stratType === 'bearer') {
              return {
                type: 'bearer' as const,
                tokenUrl: interpolatedParams.tokenUrl
                  ? String(interpolatedParams.tokenUrl)
                  : undefined,
                staticToken: interpolatedParams.token
                  ? String(interpolatedParams.token)
                  : undefined,
                method: 'POST' as const,
                tokenPath: String(interpolatedParams.tokenPath ?? 'data.token'),
                headerName: String(interpolatedParams.headerName ?? 'Authorization'),
                prefix: String(interpolatedParams.prefix ?? 'Bearer '),
                bodyTemplate: interpolatedParams.body as
                  | Record<string, unknown>
                  | undefined,
              };
            }
            // Standard session-cookie login endpoint
            if (stratType === 'cookie') {
              return {
                type: 'cookie' as const,
                loginUrl: String(interpolatedParams.loginUrl ?? '/login'),
                method: 'POST' as const,
                bodyTemplate: interpolatedParams.body as
                  | Record<string, unknown>
                  | undefined,
              };
            }
            // HTTP Basic authentication credentials
            if (stratType === 'basic') {
              return {
                type: 'basic' as const,
                username: String(interpolatedParams.username ?? ''),
                password: String(interpolatedParams.password ?? ''),
              };
            }
            // Static API-Key header or query parameter authentication
            if (stratType === 'api-key') {
              return {
                type: 'api-key' as const,
                key: String(interpolatedParams.key ?? interpolatedParams.apiKey ?? ''),
                headerName: interpolatedParams.headerName
                  ? String(interpolatedParams.headerName)
                  : undefined,
                queryParam: interpolatedParams.queryParam
                  ? String(interpolatedParams.queryParam)
                  : undefined,
              };
            }
            return { type: 'none' as const };
          })();

        const gatewayBaseUrl =
          (interpolatedParams.gatewayBaseUrl as string | undefined) ??
          this.resolveBaseUrl(context);

        const { session, traces } = await this.authenticateActor({
          actorId,
          role: profileActor?.role ?? dslActor?.role ?? 'user',
          tenantId:
            (interpolatedParams.tenantId as string | undefined) ??
            profileActor?.tenantId ??
            dslActor?.tenantId,
          authStrategy: strategy,
          credentials: {
            ...(profileActor?.credentials ?? {}),
            ...(dslActor?.credentials ?? {}),
            ...(typeof interpolatedParams.credentials === 'object' &&
            interpolatedParams.credentials !== null
              ? (interpolatedParams.credentials as Record<string, unknown>)
              : {}),
          },
          defaultHeaders: profileActor?.defaultHeaders,
          gatewayBaseUrl,
          companyInfoUrl: interpolatedParams.companyInfoUrl as string | undefined,
          companyId: interpolatedParams.companyId as string | number | undefined,
          timeoutMs: step.timeoutMs,
        });

        context.setActor(session);
        context.activeActorId = session.actorId;
        context.budget.requestsMade += traces.length;

        const evidenceIds: string[] = [];
        for (const t of traces) {
          const ev = await context.evidence.recordApiTrace(step.id, t);
          evidenceIds.push(ev.id);
        }

        const output = {
          actorId: session.actorId,
          role: session.role,
          tenantId: session.tenantId,
          authStrategy: session.authStrategy,
          headerKeys: Object.keys(session.headers),
          metadata: session.metadata,
        };
        if (step.saveAs) {
          context.setVar(step.saveAs, output);
        }

        return {
          stepId: step.id,
          action: step.action,
          runner: this.name,
          verdict: 'PASSED',
          startedAt: startedAt.toISOString(),
          finishedAt: new Date().toISOString(),
          durationMs: Date.now() - startMs,
          output,
          evidenceIds,
          requestTrace: traces[traces.length - 1],
        };
      }

      // Action 3: `api.assertSchema` — validates an arbitrary context variable against
      // a JSON Schema using Ajv + standard formats (date-time, email, uuid, uri).
      if (step.action === 'api.assertSchema') {
        const targetVal = interpolatedParams.target ?? interpolatedParams.data;
        const schema = interpolatedParams.schema as Record<string, unknown>;
        if (!schema || typeof schema !== 'object') {
          throw new Error('api.assertSchema requires a JSON schema object');
        }
        const validate = this.ajv.compile(schema);
        const valid = validate(targetVal);
        return {
          stepId: step.id,
          action: step.action,
          runner: this.name,
          verdict: valid ? 'PASSED' : 'FAILED',
          startedAt: startedAt.toISOString(),
          finishedAt: new Date().toISOString(),
          durationMs: Date.now() - startMs,
          output: { valid, errors: validate.errors ?? [] },
          error: valid
            ? undefined
            : {
                message: `JSON schema validation failed: ${this.ajv.errorsText(validate.errors)}`,
                code: 'SCHEMA_VALIDATION_FAILED',
                details: validate.errors,
              },
        };
      }

      // Action 4: Standard HTTP verb execution (`api.get|post|put|patch|delete|head|request`).
      // Merges headers in precedence order: environment -> actor session -> per-step overrides,
      // ensuring tenant headers and cookies propagate automatically while allowing overrides.
      const methodFromAction =
        step.action === 'api.request'
          ? String(interpolatedParams.method ?? 'GET').toUpperCase()
          : step.action.slice('api.'.length).toUpperCase();

      const rawUrl = String(
        interpolatedParams.url ??
          interpolatedParams.path ??
          interpolatedParams.endpoint ??
          ''
      );
      if (!rawUrl) {
        throw new Error(`Step '${step.id}' (${step.action}) requires params.url or params.path`);
      }

      const actorSession = context.getActor(step.actor);
      const queryObj: Record<string, unknown> = {
        ...(typeof interpolatedParams.query === 'object' &&
        interpolatedParams.query !== null
          ? (interpolatedParams.query as Record<string, unknown>)
          : {}),
      };
      if (
        actorSession?.metadata?.apiKeyQueryParam &&
        actorSession.metadata.apiKey
      ) {
        queryObj[String(actorSession.metadata.apiKeyQueryParam)] =
          actorSession.metadata.apiKey;
      }

      const baseUrl = this.resolveBaseUrl(
        context,
        interpolatedParams.baseUrl as string | undefined
      );
      const fullUrl = resolveFullUrl(rawUrl, baseUrl, queryObj);
      // Enforce host allowlist BEFORE sending any outbound network traffic
      this.checkHostPolicy(fullUrl, context);

      const reqHeaders: Record<string, string> = {
        ...context.environment.headers,
        ...(actorSession?.headers ?? {}),
        ...(typeof interpolatedParams.headers === 'object' &&
        interpolatedParams.headers !== null
          ? (interpolatedParams.headers as Record<string, string>)
          : {}),
      };

      const reqBody = interpolatedParams.body ?? interpolatedParams.json ?? interpolatedParams.data;

      context.budget.requestsMade += 1;
      const res = await performHttpCall({
        method: methodFromAction,
        url: fullUrl,
        headers: reqHeaders,
        body: reqBody,
        timeoutMs: step.timeoutMs ?? this.defaultTimeoutMs,
      });

      // Redact sensitive headers/cookies/tokens prior to recording trace evidence
      const trace: ApiTraceRecord = redactHeadersAndSecrets({
        method: methodFromAction,
        url: fullUrl,
        requestHeaders: reqHeaders,
        requestBody: reqBody,
        statusCode: res.statusCode,
        responseHeaders: res.headers,
        responseBody: res.body,
        durationMs: res.durationMs,
        traceId:
          res.headers['x-trace-id'] ??
          res.headers['x-request-id'] ??
          res.headers['traceparent'],
        timestamp: new Date().toISOString(),
      });

      const ev = await context.evidence.recordApiTrace(step.id, trace);
      const evidenceIds = [ev.id];

      if (this.evidenceStore) {
        await this.evidenceStore.saveArtifact({
          projectId: context.projectId,
          testRunId: context.runId,
          testExecutionId: context.executionId,
          kind: 'API_TRACE',
          filename: `${step.id}_api_trace.json`,
          content: trace as unknown as Record<string, unknown>,
          mimeType: 'application/json',
          summary: `${trace.method} ${trace.url} -> ${trace.statusCode}`,
        });
      }

      // Support both `status` and `statusCode` aliases alongside `body` and `data`
      // so DSL expressions stay ergonomic across handcrafted and generated suites.
      const output: Record<string, unknown> = {
        status: res.statusCode,
        statusCode: res.statusCode,
        headers: res.headers,
        body: res.body,
        data: res.body,
        rawText: res.rawText,
        durationMs: res.durationMs,
        url: fullUrl,
        method: methodFromAction,
        ok: res.statusCode >= 200 && res.statusCode < 400,
      };

      if (step.saveAs) {
        context.setVar(step.saveAs, output);
      }

      // Extract named response fields into top-level execution variables (`step.extract`)
      const extractedVariables: Record<string, unknown> = {};
      if (step.extract) {
        for (const [varName, pathExpr] of Object.entries(step.extract)) {
          const val = extractByPath(output, pathExpr);
          context.setVar(varName, val);
          extractedVariables[varName] = val;
        }
      }

      // Optional inline JSON Schema validation
      let schemaError: { message: string; details: unknown } | undefined;
      if (
        interpolatedParams.responseSchema &&
        typeof interpolatedParams.responseSchema === 'object'
      ) {
        const validate = this.ajv.compile(
          interpolatedParams.responseSchema as Record<string, unknown>
        );
        if (!validate(res.body)) {
          schemaError = {
            message: `Response schema mismatch: ${this.ajv.errorsText(validate.errors)}`,
            details: validate.errors,
          };
        }
      }

      // Optional expectedStatus inline check
      const expectedStatus = interpolatedParams.expectedStatus;
      let statusFailed = false;
      if (expectedStatus !== undefined) {
        if (Array.isArray(expectedStatus)) {
          statusFailed = !expectedStatus.includes(res.statusCode);
        } else {
          statusFailed = res.statusCode !== Number(expectedStatus);
        }
      }

      const failed = Boolean(schemaError) || statusFailed;

      return {
        stepId: step.id,
        action: step.action,
        runner: this.name,
        verdict: failed ? 'FAILED' : 'PASSED',
        startedAt: startedAt.toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - startMs,
        output,
        extractedVariables:
          Object.keys(extractedVariables).length > 0
            ? extractedVariables
            : undefined,
        evidenceIds,
        requestTrace: trace,
        error: schemaError
          ? {
              message: schemaError.message,
              code: 'RESPONSE_SCHEMA_MISMATCH',
              details: schemaError.details,
            }
          : statusFailed
            ? {
                message: `Expected HTTP status ${JSON.stringify(expectedStatus)}, received ${res.statusCode}`,
                code: 'UNEXPECTED_HTTP_STATUS',
              }
            : undefined,
      };
    } catch (err) {
      // Classify transport connectivity errors as INFRA_ERROR (never false FAILED)
      // so infrastructure outages stay distinct from genuine SUT functional defects.
      const msg = err instanceof Error ? err.message : String(err);
      const isInfra =
        /ECONNREFUSED|ENOTFOUND|ETIMEDOUT|UND_ERR_CONNECT_TIMEOUT|fetch failed/i.test(
          msg
        );
      return {
        stepId: step.id,
        action: step.action,
        runner: this.name,
        verdict: isInfra ? 'INFRA_ERROR' : 'FAILED',
        startedAt: startedAt.toISOString(),
        finishedAt: new Date().toISOString(),
        durationMs: Date.now() - startMs,
        error: {
          message: msg,
          code: isInfra ? 'HTTP_INFRA_ERROR' : 'API_STEP_ERROR',
          stack: err instanceof Error ? err.stack : undefined,
        },
      };
    }
  }
}

/** Canonical workspace package identifier. */
export const PACKAGE_NAME = '@aqa/api-runner' as const;

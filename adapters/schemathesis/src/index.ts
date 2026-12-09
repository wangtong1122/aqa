/**
 * @module @aqa/adapter-schemathesis
 * Native TypeScript OpenAPI contract-testing and safe-probing adapter inspired by Schemathesis.
 *
 * Protocol & safety invariants:
 * - Zero external Python runtime dependency: parses both YAML and JSON OpenAPI specs directly
 *   in Node.js (since JSON is a strict YAML 1.2 subset).
 * - Contract invariant (`RULE-OPENAPI-NO-5XX`): generated `CONTRACT_SCHEMA` DSL assertions strip
 *   `5xx` status codes from documented responses so server crashes can never be accepted as valid.
 * - Read-only live probing boundary: `runSafeProbes` strictly filters operations to idempotent
 *   `GET` and `HEAD` verbs so automated probing never triggers destructive mutations on a live SUT,
 *   and drains every `undici` response body (`res.body.dump()`) to avoid keep-alive socket leaks.
 */
import { compileTestDsl, type CompiledExecutionPlan } from '@aqa/dsl-compiler';
import { parseTestDsl, serializeTestDslToYaml, type TestDslDocument } from '@aqa/test-dsl';
import { request as undiciRequest } from 'undici';
import { parse as parseYaml } from 'yaml';

/** Canonical workspace package identifier for the Schemathesis OpenAPI tool adapter. */
export const PACKAGE_NAME = '@aqa/adapter-schemathesis' as const;

/**
 * Common contract implemented by external testing-tool adapters in AQA.
 */
export interface ToolAdapter {
  /** Unique adapter registry key. */
  readonly name: string;
  /** Adapter category discriminator for testing tools. */
  readonly kind: 'tool';
  /** Reports availability of the native OpenAPI contract bridge. */
  healthCheck(): Promise<{ adapter: string; available: boolean; details?: string }>;
}

/**
 * Normalized summary of a single HTTP operation extracted from an OpenAPI `paths` map.
 */
export interface OpenApiOperationSummary {
  /** Uppercase HTTP verb (`GET`, `POST`, `PUT`, `DELETE`, `PATCH`, `HEAD`, `OPTIONS`). */
  method: string;
  /** OpenAPI route template (e.g. `/api/v1/orders/{id}`). */
  path: string;
  /** Explicit `operationId` or deterministic `<method>_<sanitized_path>` fallback. */
  operationId: string;
  /** Optional human-readable OpenAPI operation summary. */
  summary?: string;
  /** Numeric HTTP status codes declared under `responses` (or safe default set when unspecified). */
  expectedStatuses: number[];
}

/**
 * Outcome of executing a single read-only (`GET`/`HEAD`) live contract probe.
 */
export interface SchemathesisProbeResult {
  /** Operation identifier from {@link OpenApiOperationSummary}. */
  operationId: string;
  /** HTTP method executed (`GET` or `HEAD`). */
  method: string;
  /** Fully resolved target URL with path templates substituted. */
  url: string;
  /** Observed HTTP response code when the network call completed. */
  statusCode?: number;
  /** `true` iff the endpoint responded without a network failure and with `statusCode < 500`. */
  passed: boolean;
  /** Concise pass/fail rationale or transport error message. */
  reason: string;
  /** Elapsed probe latency in milliseconds (clamped to >= 1ms). */
  durationMs: number;
}

// Restrict path-item traversal strictly to HTTP methods, ignoring OpenAPI sibling keys
// such as `parameters`, `servers`, `summary`, `description`, or `$ref`.
const HTTP_METHODS = new Set(['get', 'post', 'put', 'delete', 'patch', 'head', 'options']);

/**
 * Tool adapter bridging OpenAPI specifications into AQA `CONTRACT_SCHEMA` Unified Test DSL
 * suites and read-only live non-5xx contract probes.
 */
export class SchemathesisToolAdapter implements ToolAdapter {
  public readonly name = 'schemathesis';
  public readonly kind = 'tool' as const;

  /**
   * Reports immediate availability because the OpenAPI parser and `undici` prober run natively in Node.js.
   * @returns Health descriptor always reporting `available: true`.
   */
  public async healthCheck() {
    return {
      adapter: this.name,
      available: true,
      details: 'Native TypeScript OpenAPI contract & fuzzing bridge ready',
    };
  }

  /**
   * Extracts normalized HTTP operation summaries from an OpenAPI 3.x / Swagger 2.0 YAML string
   * or pre-parsed JavaScript object.
   * @param specContent OpenAPI document as YAML/JSON text or parsed object.
   * @returns Ordered list of discovered HTTP operations and their declared status codes.
   */
  public parseOpenApiOperations(specContent: string | Record<string, unknown>): OpenApiOperationSummary[] {
    // `yaml.parse` accepts both YAML and JSON OpenAPI specs seamlessly.
    const doc = (
      typeof specContent === 'string' ? parseYaml(specContent) : specContent
    ) as {
      paths?: Record<string, Record<string, { operationId?: string; summary?: string; responses?: Record<string, unknown> }>>;
    };

    const operations: OpenApiOperationSummary[] = [];
    const paths = doc?.paths ?? {};
    for (const [pathKey, methods] of Object.entries(paths)) {
      if (!methods || typeof methods !== 'object') continue;
      for (const [method, op] of Object.entries(methods)) {
        if (!HTTP_METHODS.has(method.toLowerCase()) || !op) continue;
        // Filter out non-numeric OpenAPI response keys such as `'default'` or `'2XX'`.
        const statuses = Object.keys(op.responses ?? {})
          .map((code) => Number.parseInt(code, 10))
          .filter((n) => Number.isFinite(n));
        operations.push({
          method: method.toUpperCase(),
          path: pathKey,
          operationId:
            op.operationId ?? `${method.toLowerCase()}_${pathKey.replace(/[^a-zA-Z0-9]+/g, '_')}`,
          summary: op.summary,
          // Default to standard non-5xx client/success codes when an operation omits numeric responses.
          expectedStatuses: statuses.length > 0 ? statuses : [200, 201, 204, 400, 401, 403, 404],
        });
      }
    }
    return operations;
  }

  /**
   * Generates schema-conformance Unified Test DSL cases (`CONTRACT_SCHEMA`) and compiled
   * execution plans for every operation discovered in an OpenAPI spec.
   * @param specContent OpenAPI document as YAML/JSON string or parsed object.
   * @param baseUrlTemplate Base URL template prepended to operation paths (defaults to `'${env.apiBaseUrl}'`).
   * @returns Array of parsed DSL documents, YAML strings, and compiled plans with frozen hashes.
   */
  public generateContractDslFromOpenApi(
    specContent: string | Record<string, unknown>,
    baseUrlTemplate = '${env.apiBaseUrl}'
  ): Array<{ dsl: TestDslDocument; yaml: string; plan: CompiledExecutionPlan }> {
    const operations = this.parseOpenApiOperations(specContent);
    return operations.map((op) => {
      // Substitute OpenAPI path parameters (`{id}`, `{slug}`) with `'1'` to form a valid probe URI.
      const normalizedPath = op.path.replace(/\{[^}]+\}/g, '1');
      // Map primary CRUD verbs to first-class DSL action shortcuts; fall back to generic `api.request`.
      const dslAction =
        op.method === 'GET'
          ? 'api.get'
          : op.method === 'POST'
            ? 'api.post'
            : op.method === 'PUT'
              ? 'api.put'
              : op.method === 'DELETE'
                ? 'api.delete'
                : 'api.request';

      const dsl = parseTestDsl({
        id: `schemathesis-${op.operationId.replace(/[^a-zA-Z0-9_-]/g, '-')}`,
        name: `OpenAPI Contract Check: ${op.method} ${op.path}`,
        description: op.summary ?? `Contract conformance check for ${op.method} ${op.path}`,
        strategy: 'CONTRACT_SCHEMA',
        priority: 'P1',
        tags: ['openapi', 'schemathesis', 'contract'],
        requirements: [`OPENAPI-${op.operationId}`],
        rules: ['RULE-OPENAPI-NO-5XX'],
        steps: [
          {
            id: 'contract_req',
            action: dslAction,
            params: {
              method: op.method,
              url: `${baseUrlTemplate}${normalizedPath}`,
            },
            saveAs: 'contractRes',
          },
        ],
        assertions: [
          {
            id: 'assert_documented_status',
            type: 'in',
            layer: 'CONTRACT',
            priority: 'P1',
            target: '${contractRes.status}',
            // Enforce RULE-OPENAPI-NO-5XX: strip any documented 5xx responses from the accepted set.
            expected: op.expectedStatuses.filter((s) => s < 500),
          },
        ],
      });

      // Allow `${env.apiBaseUrl}` and runtime headers to resolve lazily inside the API runner.
      const plan = compileTestDsl(dsl, { strictBindings: false });
      return { dsl, yaml: serializeTestDslToYaml(dsl), plan };
    });
  }

  /**
   * Executes strictly read-only (`GET`/`HEAD`) contract probes directly against a live base URL.
   * Mutating verbs (`POST`/`PUT`/`PATCH`/`DELETE`) are intentionally excluded to uphold AQA's
   * non-destructive probing boundary.
   * @param specContent OpenAPI document as YAML/JSON string or parsed object.
   * @param baseUrl Live HTTP(S) base URL of the system under test.
   * @param headers Optional authentication or tenant headers forwarded with every probe.
   * @returns Per-operation probe pass/fail verdicts with latency telemetry.
   */
  public async runSafeProbes(
    specContent: string | Record<string, unknown>,
    baseUrl: string,
    headers: Record<string, string> = {}
  ): Promise<SchemathesisProbeResult[]> {
    // Safety redline: never fire live unguided probes against state-mutating HTTP verbs.
    const ops = this.parseOpenApiOperations(specContent).filter(
      (op) => op.method === 'GET' || op.method === 'HEAD'
    );
    const cleanBase = baseUrl.replace(/\/$/, '');
    const results: SchemathesisProbeResult[] = [];

    for (const op of ops) {
      const url = `${cleanBase}${op.path.replace(/\{[^}]+\}/g, '1')}`;
      const start = Date.now();
      try {
        // Bound header and body waits to 10s so slow/stalled routes cannot hang the full sweep.
        const res = await undiciRequest(url, {
          method: op.method as 'GET' | 'HEAD',
          headers,
          headersTimeout: 10_000,
          bodyTimeout: 10_000,
        });
        // Always drain the response stream so undici returns the socket to its keep-alive pool.
        await res.body.dump();
        const passed = res.statusCode < 500;
        results.push({
          operationId: op.operationId,
          method: op.method,
          url,
          statusCode: res.statusCode,
          passed,
          reason: passed
            ? `HTTP ${res.statusCode} conformed to non-5xx contract`
            : `Server error HTTP ${res.statusCode}`,
          durationMs: Math.max(1, Date.now() - start),
        });
      } catch (err) {
        results.push({
          operationId: op.operationId,
          method: op.method,
          url,
          passed: false,
          reason: err instanceof Error ? err.message : String(err),
          durationMs: Math.max(1, Date.now() - start),
        });
      }
    }
    return results;
  }
}

/**
 * Factory helper constructing a {@link SchemathesisToolAdapter}.
 * @returns Initialized Schemathesis OpenAPI tool adapter instance.
 */
export function createSchemathesisToolAdapter(): SchemathesisToolAdapter {
  return new SchemathesisToolAdapter();
}

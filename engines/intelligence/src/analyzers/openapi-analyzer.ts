/**
 * @module @aqa/engine-intelligence/analyzers/openapi-analyzer
 *
 * Parser and HTTP fetcher for OpenAPI 3.x and Swagger 2.0 specifications (JSON or YAML).
 * Normalizes every path/operation into {@link ExtractedApiEndpoint} with uppercase HTTP
 * verbs, dynamic `{param}` / `:param` path-parameter flags, 4xx/5xx error status codes,
 * and security scheme names.
 */
import { parse as parseYaml } from 'yaml';
import type { ExtractedApiEndpoint, ExtractedOpenApiSpec } from '../types';

/** Supported OpenAPI / Swagger HTTP operation keys scanned under each path item. */
const HTTP_METHODS = ['get', 'post', 'put', 'delete', 'patch', 'head', 'options'] as const;

/** Narrows an unknown JSON/YAML node into a plain object record or `null`. */
function asRecord(val: unknown): Record<string, unknown> | null {
  if (val && typeof val === 'object' && !Array.isArray(val)) {
    return val as Record<string, unknown>;
  }
  return null;
}

/** Extracts OpenAPI `{param}` or `:param` path template placeholders from a path key. */
function extractOpenApiPathParams(routePath: string): string[] {
  const params: string[] = [];
  const re = /\{([^}]+)\}|\/:([a-zA-Z_][a-zA-Z0-9_]*)/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(routePath)) !== null) {
    const raw = (m[1] ?? m[2] ?? '').trim();
    if (raw && !params.includes(raw)) params.push(raw);
  }
  return params;
}

/**
 * Parses an OpenAPI 3.x or Swagger 2.0 specification (YAML or JSON string / parsed object).
 */
export function analyzeOpenApiSpec(
  rawContent: string | Record<string, unknown>,
  source: string,
): ExtractedOpenApiSpec | null {
  // Parse OpenAPI 3.x / Swagger 2.0 document from JSON string, YAML string, or pre-parsed object.
  let parsed: unknown;
  if (typeof rawContent === 'string') {
    try {
      parsed = rawContent.trim().startsWith('{')
        ? JSON.parse(rawContent)
        : parseYaml(rawContent);
    } catch {
      return null;
    }
  } else {
    parsed = rawContent;
  }

  // Reject non-OpenAPI YAML/JSON files (e.g. Docker Compose, CI configs) lacking `openapi`/`swagger` + `paths`.
  const doc = asRecord(parsed);
  if (!doc || (!doc.openapi && !doc.swagger) || !asRecord(doc.paths)) {
    return null;
  }

  // Swagger 2.0 carries an optional top-level `basePath` prepended to every entry under `paths`.
  const info = asRecord(doc.info);
  const title = typeof info?.title === 'string' ? info.title : source;
  const version = typeof info?.version === 'string' ? info.version : undefined;
  const pathsObj = asRecord(doc.paths)!;
  const basePath = typeof doc.basePath === 'string' ? doc.basePath.replace(/\/$/, '') : '';

  const endpoints: ExtractedApiEndpoint[] = [];

  // Iterate over every `(path, method)` operation, capturing parameters, 4xx/5xx error contracts,
  // security scheme names, and dynamic `{param}` template indicators.
  for (const [rawPath, pathItemVal] of Object.entries(pathsObj)) {
    const pathItem = asRecord(pathItemVal);
    if (!pathItem) continue;
    const fullPath = `${basePath}${rawPath.startsWith('/') ? rawPath : `/${rawPath}`}`;

    for (const methodKey of HTTP_METHODS) {
      const op = asRecord(pathItem[methodKey]);
      if (!op) continue;

      const method = methodKey.toUpperCase();
      const operationId =
        typeof op.operationId === 'string' ? op.operationId : `${method}_${fullPath}`;
      const tags = Array.isArray(op.tags)
        ? op.tags.filter((t): t is string => typeof t === 'string')
        : [];
      const summary =
        typeof op.summary === 'string'
          ? op.summary
          : typeof op.description === 'string'
            ? op.description.slice(0, 140)
            : operationId;

      const params: string[] = [];
      if (Array.isArray(op.parameters)) {
        for (const p of op.parameters) {
          const pRec = asRecord(p);
          if (typeof pRec?.name === 'string') params.push(pRec.name);
        }
      }

      const errorResponses: string[] = [];
      const responsesObj = asRecord(op.responses);
      if (responsesObj) {
        for (const statusCode of Object.keys(responsesObj)) {
          if (/^[45]\d\d$/.test(statusCode)) {
            errorResponses.push(statusCode);
          }
        }
      }

      const guards: string[] = [];
      if (Array.isArray(op.security)) {
        for (const sec of op.security) {
          const secRec = asRecord(sec);
          if (secRec) guards.push(...Object.keys(secRec));
        }
      }

      const pathParams = extractOpenApiPathParams(fullPath);

      endpoints.push({
        method,
        path: fullPath,
        fullKey: `${method}:${fullPath}`,
        controllerName: tags[0] ?? 'OpenAPI',
        handlerName: operationId,
        framework: 'openapi',
        filePath: source,
        guards: Array.from(new Set(guards)),
        permissionsAll: [],
        permissionsAny: [],
        luiReadTool: false,
        serviceDependencies: [],
        tableReferences: [],
        summary,
        parameters: params,
        errorResponses,
        hasPathParams: pathParams.length > 0,
        pathParams,
      });
    }
  }

  return {
    source,
    title,
    version,
    endpoints,
  };
}

/**
 * Fetches a live OpenAPI / Swagger JSON or YAML document over HTTP with an abort timeout
 * and parses it via {@link analyzeOpenApiSpec}. Returns `null` on timeout or non-2xx responses.
 */
export async function fetchOpenApiFromUrl(url: string, timeoutMs = 4000): Promise<ExtractedOpenApiSpec | null> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(url, { signal: controller.signal });
    if (!res.ok) return null;
    const text = await res.text();
    return analyzeOpenApiSpec(text, url);
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

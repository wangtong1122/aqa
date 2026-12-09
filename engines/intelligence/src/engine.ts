/**
 * @module @aqa/engine-intelligence/engine
 *
 * Orchestrates read-only polyglot static analysis across a target repository and
 * materializes its unified topology into PostgreSQL (`KnowledgeNode`, `KnowledgeEdge`,
 * `Requirement`, `Feature`).
 *
 * Extraction pipeline:
 * 1. Walk repository respecting default & profile exclusions (`scanRepositoryFiles`).
 * 2. Dispatch `.ts`/`.tsx`, `.prisma`, `.vue`, `.java`, `.sql`, OpenAPI, and `.md` files
 *    to specialized AST/parser analyzers.
 * 3. Merge live remote OpenAPI specs without overriding statically extracted controller metadata.
 * 4. Normalize every `API_ENDPOINT` with clean uppercase `httpMethod`, `hasPathParams`,
 *    `pathParams`, and `sourceKind` (`CONTROLLER` vs `OPENAPI`).
 * 5. Emit typed graph edges (`CONTAINS`, `EXPOSES`, `DEPENDS_ON`, `CALLS`, `MAPS_TO`,
 *    `READS`, `WRITES`, `REQUIRES_PERMISSION`, `LINKS_TO`) and upsert in batches.
 */
import * as fs from 'node:fs';
import * as path from 'node:path';
import { prisma, type Prisma, type PrismaClient } from '@aqa/database';
import {
  KnowledgeGraphService,
  type KnowledgeEdgeInput,
  type KnowledgeNodeInput,
} from '@aqa/knowledge-graph';
import { scanRepositoryFiles } from './analyzers/file-scanner';
import { getGitChangedFiles } from './analyzers/git-diff-analyzer';
import { analyzeJavaFile } from './analyzers/java-spring-analyzer';
import { analyzeMarkdownDoc } from './analyzers/markdown-analyzer';
import { analyzeOpenApiSpec, fetchOpenApiFromUrl } from './analyzers/openapi-analyzer';
import { analyzeSqlDdl } from './analyzers/sql-analyzer';
import { analyzePrismaSchema, analyzeTypeScriptFile } from './analyzers/ts-nestjs-analyzer';
import { analyzeVueRouter, analyzeVueSfc } from './analyzers/vue-analyzer';
import type {
  AnalyzeProjectInput,
  ExtractedApiEndpoint,
  ExtractedEnumInfo,
  ExtractedMarkdownDoc,
  ExtractedOpenApiSpec,
  ExtractedPrismaModel,
  ExtractedServiceInfo,
  ExtractedSqlTable,
  ExtractedSqlView,
  ExtractedVuePage,
  ExtractedVueRoute,
  GitDiffImpactResult,
  ProjectAnalysisSummary,
} from './types';

/**
 * Generic URL path prefixes stripped when inferring the owning business domain
 * feature slug from an API or UI route path.
 */
const GENERIC_ROUTE_SEGMENTS = new Set([
  'api',
  'v1',
  'v2',
  'company-api',
  'finops',
  'anonymous',
  'pc',
  'mobile',
  'internal',
  'public',
  'app',
  'projectpilot',
]);

/** Canonical uppercase HTTP verbs supported across NestJS, Spring Boot, and OpenAPI. */
const CANONICAL_HTTP_METHODS = new Set([
  'GET',
  'POST',
  'PUT',
  'DELETE',
  'PATCH',
  'HEAD',
  'OPTIONS',
  'ALL',
]);

/**
 * Normalizes an HTTP method string into a clean uppercase canonical verb
 * (`GET`, `POST`, `PUT`, `DELETE`, `PATCH`, `HEAD`, `OPTIONS`, or `ALL`).
 * Falls back to `'GET'` only when the input is blank.
 */
export function normalizeHttpMethod(raw: string | undefined | null): string {
  const upper = (raw ?? '').trim().toUpperCase();
  if (CANONICAL_HTTP_METHODS.has(upper)) {
    return upper;
  }
  return upper || 'GET';
}

/**
 * Detects dynamic path-parameter segments in an API route template, supporting
 * Spring/OpenAPI `{id}` (including regex constraints like `{id:\\d+}`),
 * NestJS/Express `:id`, and wildcard `*` route segments.
 *
 * `TestGenerationEngine` relies on `hasPathParams === false` to select directly
 * callable smoke/contract `GET` endpoints without unresolved placeholders.
 */
export function detectPathParams(routePath: string): {
  hasPathParams: boolean;
  pathParams: string[];
} {
  const params: string[] = [];
  const seen = new Set<string>();
  const paramRe = /\{([^}]+)\}|\/:([a-zA-Z_][a-zA-Z0-9_]*)|\/(\*)/g;
  let match: RegExpExecArray | null;
  while ((match = paramRe.exec(routePath)) !== null) {
    const rawParam = match[1] ?? match[2] ?? match[3] ?? '';
    // Strip Spring regex qualifiers (e.g. "{id:\\d+}" -> "id")
    const cleanName = rawParam.split(':')[0]?.trim() || rawParam.trim();
    if (cleanName && !seen.has(cleanName)) {
      seen.add(cleanName);
      params.push(cleanName);
    }
  }
  return {
    hasPathParams: params.length > 0,
    pathParams: params,
  };
}

/** Converts an arbitrary module/path fragment into a stable kebab-case feature slug. */
function slugifyFeature(raw: string): string {
  const cleaned = raw
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');
  return cleaned || 'core';
}

/**
 * Infers the domain feature slug from the first non-generic static segment of a route
 * path, falling back to the owning controller/page class stem when all segments are generic.
 */
function inferFeatureSlugFromPath(routePath: string, fallbackName: string): string {
  const segments = routePath
    .split('/')
    .map((s) => s.trim().toLowerCase())
    .filter((s) => s && !s.startsWith(':') && !s.startsWith('{'));

  for (const seg of segments) {
    if (!GENERIC_ROUTE_SEGMENTS.has(seg)) {
      return slugifyFeature(seg);
    }
  }

  const strippedFallback = fallbackName
    .replace(/(Controller|Page|View|Service|Api)$/i, '')
    .replace(/^Fin/, '');
  return slugifyFeature(strippedFallback || 'core');
}

/** Formats a kebab-case feature slug into a human-readable Title Case display name. */
function titleCaseSlug(slug: string): string {
  return slug
    .split(/[-_]+/)
    .filter(Boolean)
    .map((part) => part[0].toUpperCase() + part.slice(1))
    .join(' ');
}

/**
 * Assigns an initial business criticality (`P0` / `P1` / `P2`) based on domain keywords
 * across the feature slug and its exposed API paths (financial & security modules -> P0).
 */
function inferCriticality(slug: string, endpoints: string[]): 'P0' | 'P1' | 'P2' {
  const hay = `${slug} ${endpoints.join(' ')}`.toLowerCase();
  if (
    /(revenue|cost|caliber|labor|rate|contract|auth|login|rbac|permission|admin|payment|refund|billing|dispute|kpi|export|security)/.test(
      hay,
    )
  ) {
    return 'P0';
  }
  if (/(project|chat|skill|model|department|user|role|report|usage|trace|sync)/.test(hay)) {
    return 'P1';
  }
  return 'P2';
}

/** Normalizes frontend API call strings for suffix/exact matching against backend routes. */
function normalizeUrlForMatching(url: string): string {
  return url
    .trim()
    .replace(/^https?:\/\/[^/]+/i, '')
    .split('?')[0]
    .replace(/^\/+|\/+$/g, '')
    .toLowerCase();
}

/** Computes a deterministic 6-character FNV-1a base-36 hash for stable requirement codes. */
function makeShortCodeHash(input: string): string {
  let h = 2166136261;
  for (let i = 0; i < input.length; i += 1) {
    h ^= input.charCodeAt(i);
    h = Math.imul(h, 16777619) >>> 0;
  }
  return h.toString(36).toUpperCase().slice(0, 6);
}

/** In-memory accumulator grouping routes, endpoints, tables, views, and pages per feature slug. */
interface FeatureAccumulator {
  slug: string;
  name: string;
  routes: Set<string>;
  endpoints: Set<string>;
  tables: Set<string>;
  views: Set<string>;
  pages: Set<string>;
}

/**
 * Multi-language static analysis orchestrator that scans target repositories read-only
 * and builds the unified Knowledge Graph (`KnowledgeNode`, `KnowledgeEdge`),
 * `Requirement` inventory, and `Feature` domain catalog in PostgreSQL.
 */
export class ProjectIntelligenceEngine {
  constructor(
    private readonly db: PrismaClient = prisma,
    private readonly graphService: KnowledgeGraphService = new KnowledgeGraphService(db),
  ) {}

  /**
   * Executes a full static repository scan across TypeScript/NestJS, Vue 3, Java Spring,
   * SQL DDL, Prisma schemas, OpenAPI specs, and Markdown documentation, persisting all
   * discovered topology nodes, edges, requirements, and features idempotently.
   */
  async analyzeProject(input: AnalyzeProjectInput): Promise<ProjectAnalysisSummary> {
    // Stage 1: Walk repository read-only (excluding node_modules, dist, qaq/, etc.)
    // and initialize per-artifact accumulators keyed for deterministic deduplication.
    const repoPath = path.resolve(input.repoPath);
    const scannedFiles = scanRepositoryFiles(
      repoPath,
      input.excludePaths ?? [],
      input.docPaths ?? [],
    );

    // Keyed maps guarantee idempotent de-duplication when the same endpoint or SQL table
    // appears across multiple migration files or both controller code and OpenAPI specs.
    const apiMap = new Map<string, ExtractedApiEndpoint>();
    const services: ExtractedServiceInfo[] = [];
    const pages: ExtractedVuePage[] = [];
    const routes: ExtractedVueRoute[] = [];
    const tableMap = new Map<string, ExtractedSqlTable>();
    const viewMap = new Map<string, ExtractedSqlView>();
    const prismaModels: ExtractedPrismaModel[] = [];
    const enums: ExtractedEnumInfo[] = [];
    const markdownDocs: ExtractedMarkdownDoc[] = [];
    const openApiSpecs: ExtractedOpenApiSpec[] = [];
    const tsFrontendApiCalls = new Map<string, string[]>();
    const javaTableBindings = new Map<string, string>(); // className -> tableName

    // Stage 2: Dispatch each scanned file to its language-specific static analyzer.
    // Unreadable files are skipped gracefully so transient lockfiles never abort analysis.
    for (const file of scannedFiles) {
      let content: string;
      try {
        content = fs.readFileSync(file.absPath, 'utf8');
      } catch {
        continue;
      }

      switch (file.category) {
        case 'typescript': {
          // Extract NestJS controllers/services, TS enums, frontend HTTP client calls,
          // and Vue Router definitions from `.ts` / `.tsx` files via ts-morph AST.
          const tsRes = analyzeTypeScriptFile(content, file.relPath);
          for (const api of tsRes.apis) {
            apiMap.set(api.fullKey, api);
          }
          services.push(...tsRes.services);
          enums.push(...tsRes.enums);
          if (tsRes.frontendApiCalls.length > 0) {
            tsFrontendApiCalls.set(file.relPath, tsRes.frontendApiCalls);
          }
          const extractedRoutes = analyzeVueRouter(content, file.relPath);
          if (extractedRoutes.length > 0) {
            routes.push(...extractedRoutes);
          }
          break;
        }
        case 'prisma': {
          // Parse Prisma data models (`@@map`, `@@unique`) and schema enums.
          const prismaRes = analyzePrismaSchema(content, file.relPath);
          prismaModels.push(...prismaRes.models);
          enums.push(...prismaRes.enums);
          break;
        }
        case 'vue': {
          // Parse Vue 3 SFC templates and `<script setup>` blocks for controls & API calls.
          const vuePage = analyzeVueSfc(content, file.relPath);
          pages.push(vuePage);
          break;
        }
        case 'java': {
          // Parse Spring Boot `@RestController`, `@RequirePermission`, `@LuiReadTool`,
          // `@Service`, JPA/MyBatis `@TableName` bindings, and lifecycle Java enums.
          const javaRes = analyzeJavaFile(content, file.relPath);
          for (const api of javaRes.apis) {
            apiMap.set(api.fullKey, api);
          }
          services.push(...javaRes.services);
          enums.push(...javaRes.enums);
          for (const b of javaRes.tableEntityBindings) {
            javaTableBindings.set(b.className, b.tableName);
          }
          break;
        }
        case 'sql': {
          // Keep the richest column definition when a table/view is altered or recreated
          // across sequential Flyway/Liquibase DDL migration scripts.
          const sqlRes = analyzeSqlDdl(content, file.relPath);
          for (const tbl of sqlRes.tables) {
            const existing = tableMap.get(tbl.name);
            if (!existing || tbl.columns.length >= existing.columns.length) {
              tableMap.set(tbl.name, tbl);
            }
          }
          for (const view of sqlRes.views) {
            const existing = viewMap.get(view.name);
            if (!existing || view.columns.length >= existing.columns.length) {
              viewMap.set(view.name, view);
            }
          }
          break;
        }
        case 'openapi': {
          // Controller code takes precedence over OpenAPI specs on `fullKey` collisions
          // so actual RBAC guards, handlers, and service dependencies are never overwritten.
          const spec = analyzeOpenApiSpec(content, file.relPath);
          if (spec) {
            openApiSpecs.push(spec);
            for (const api of spec.endpoints) {
              if (!apiMap.has(api.fullKey)) {
                apiMap.set(api.fullKey, api);
              }
            }
          }
          break;
        }
        case 'markdown': {
          // Retain Markdown documents that contribute headings, rules, endpoint contracts, or entity refs.
          const doc = analyzeMarkdownDoc(content, file.relPath);
          if (
            doc.headings.length > 0 ||
            doc.ruleCandidates.length > 0 ||
            doc.endpointRefs.length > 0 ||
            doc.entityRefs.length > 0
          ) {
            markdownDocs.push(doc);
          }
          break;
        }
      }
    }

    // Stage 3: Merge optional live OpenAPI endpoints (fetched in parallel with timeout protection).
    // Again, statically discovered controller endpoints keep precedence over remote spec entries.
    if (input.openApiUrls && input.openApiUrls.length > 0) {
      const remoteSpecs = await Promise.all(
        input.openApiUrls.map((url) => fetchOpenApiFromUrl(url)),
      );
      for (const spec of remoteSpecs) {
        if (!spec) continue;
        openApiSpecs.push(spec);
        for (const api of spec.endpoints) {
          if (!apiMap.has(api.fullKey)) {
            apiMap.set(api.fullKey, api);
          }
        }
      }
    }

    // Step 2: Convert Prisma models not already defined in raw SQL DDL migrations into
    // synthetic SQL table entries so Prisma-first TypeScript projects get full entity &
    // unique-constraint coverage in downstream business modeling.
    for (const pm of prismaModels) {
      const tableName = pm.mappedTableName ?? pm.name;
      if (!tableMap.has(tableName)) {
        tableMap.set(tableName, {
          name: tableName,
          filePath: pm.filePath,
          comment: `Prisma model ${pm.name}`,
          columns: pm.fields.map((f) => ({
            name: f.name,
            dataType: f.type,
            notNull: !f.isOptional,
          })),
          primaryKey: pm.fields.filter((f) => f.isId).map((f) => f.name),
          uniqueKeys: [
            ...pm.fields
              .filter((f) => f.isUnique)
              .map((f) => ({ name: `uk_${f.name}`, columns: [f.name] })),
            ...pm.uniqueConstraints.map((cols, idx) => ({
              name: `uk_${tableName}_${idx + 1}`,
              columns: cols,
            })),
          ],
          foreignKeys: [],
        });
      }
    }

    const apis = Array.from(apiMap.values());
    const tables = Array.from(tableMap.values());
    const views = Array.from(viewMap.values());

    // Git diff changed files (read-only)
    const gitChangedFiles = getGitChangedFiles(repoPath, input.gitBaseRef);

    // Stage 4: Build unified Knowledge Graph vertices & typed dependency edges.
    // Every discovered code/schema/UI/doc artifact is anchored to its owning FILE node
    // so Git diff impact radius and graph-propagated code coverage can trace end-to-end.
    const nodeInputs: KnowledgeNodeInput[] = [];
    const edgeInputs: KnowledgeEdgeInput[] = [];
    const featureMap = new Map<string, FeatureAccumulator>();
    const permissionSet = new Set<string>();
    const controllerSet = new Set<string>();
    const significantFiles = new Set<string>();

    // Lazily initializes a domain feature bucket keyed by inferred kebab-case slug.
    const getOrCreateFeature = (slug: string): FeatureAccumulator => {
      let feat = featureMap.get(slug);
      if (!feat) {
        feat = {
          slug,
          name: titleCaseSlug(slug),
          routes: new Set(),
          endpoints: new Set(),
          tables: new Set(),
          views: new Set(),
          pages: new Set(),
        };
        featureMap.set(slug, feat);
      }
      return feat;
    };

    // Emits a single FILE vertex per source file that owns at least one extracted symbol,
    // keeping graph cardinality lean while preserving full file-level traceability.
    const ensureFileNode = (relPath: string): void => {
      if (!relPath || significantFiles.has(relPath)) return;
      significantFiles.add(relPath);
      nodeInputs.push({
        nodeType: 'FILE',
        key: relPath,
        label: path.basename(relPath),
        filePath: relPath,
        summary: `Source file ${relPath}`,
      });
    };

    // 4.1 SQL Tables & Views (FILE --CONTAINS--> TABLE/VIEW; VIEW --READS--> TABLE)
    // Columns are capped at 40 per table inside propertiesJson to keep JSON payloads bounded.
    for (const tbl of tables) {
      ensureFileNode(tbl.filePath);
      nodeInputs.push({
        nodeType: 'TABLE',
        key: tbl.name,
        label: tbl.name,
        filePath: tbl.filePath,
        summary: tbl.comment ?? `Table ${tbl.name} (${tbl.columns.length} columns)`,
        propertiesJson: {
          tableName: tbl.name,
          columnCount: tbl.columns.length,
          columns: tbl.columns.slice(0, 40),
          primaryKey: tbl.primaryKey,
          uniqueKeys: tbl.uniqueKeys,
          foreignKeys: tbl.foreignKeys,
        },
      });
      edgeInputs.push({
        fromNodeType: 'FILE',
        fromKey: tbl.filePath,
        toNodeType: 'TABLE',
        toKey: tbl.name,
        edgeType: 'CONTAINS',
      });
    }

    for (const view of views) {
      ensureFileNode(view.filePath);
      nodeInputs.push({
        nodeType: 'VIEW',
        key: view.name,
        label: view.name,
        filePath: view.filePath,
        summary: view.isAiSafeView
          ? `AI safe read-only view ${view.name} (${view.columns.length} columns)`
          : `SQL view ${view.name}`,
        propertiesJson: {
          viewName: view.name,
          isAiSafeView: view.isAiSafeView,
          baseTables: view.baseTables,
          columns: view.columns,
          permissionHints: view.permissionHints,
        },
      });
      edgeInputs.push({
        fromNodeType: 'FILE',
        fromKey: view.filePath,
        toNodeType: 'VIEW',
        toKey: view.name,
        edgeType: 'CONTAINS',
      });
      for (const baseTable of view.baseTables) {
        if (tableMap.has(baseTable)) {
          edgeInputs.push({
            fromNodeType: 'VIEW',
            fromKey: view.name,
            toNodeType: 'TABLE',
            toKey: baseTable,
            edgeType: 'READS',
          });
        }
      }
      for (const perm of view.permissionHints) {
        permissionSet.add(perm);
        edgeInputs.push({
          fromNodeType: 'VIEW',
          fromKey: view.name,
          toNodeType: 'PERMISSION',
          toKey: perm,
          edgeType: 'REQUIRES_PERMISSION',
        });
      }
    }

    // 4.2 Backend Injectable Services (FILE --CONTAINS--> SERVICE; SERVICE --READS--> TABLE/VIEW)
    // Indexed by class name so downstream controller/endpoint extraction can wire DEPENDS_ON edges.
    const serviceByName = new Map<string, ExtractedServiceInfo>();
    for (const svc of services) {
      serviceByName.set(svc.name, svc);
      ensureFileNode(svc.filePath);
      nodeInputs.push({
        nodeType: 'SERVICE',
        key: svc.name,
        label: svc.name,
        filePath: svc.filePath,
        symbolName: svc.name,
        summary: `${svc.framework} service ${svc.name}`,
        propertiesJson: {
          framework: svc.framework,
          dependencies: svc.dependencies,
          tableReferences: svc.tableReferences,
          prismaModelsUsed: svc.prismaModelsUsed,
        },
      });
      edgeInputs.push({
        fromNodeType: 'FILE',
        fromKey: svc.filePath,
        toNodeType: 'SERVICE',
        toKey: svc.name,
        edgeType: 'CONTAINS',
      });
      for (const tbl of svc.tableReferences) {
        if (tableMap.has(tbl)) {
          edgeInputs.push({
            fromNodeType: 'SERVICE',
            fromKey: svc.name,
            toNodeType: 'TABLE',
            toKey: tbl,
            edgeType: 'READS',
          });
        } else if (viewMap.has(tbl)) {
          edgeInputs.push({
            fromNodeType: 'SERVICE',
            fromKey: svc.name,
            toNodeType: 'VIEW',
            toKey: tbl,
            edgeType: 'READS',
          });
        }
      }
    }

    // 3. Controllers & API Endpoints
    // Ensure every API_ENDPOINT carries normalized uppercase httpMethod, hasPathParams,
    // pathParams, and sourceKind so TestGenerationEngine can filter out parameterized or
    // doc-only endpoints without brittle regex parsing on keys.
    for (const api of apis) {
      ensureFileNode(api.filePath);
      const httpMethod = normalizeHttpMethod(api.method);
      const { hasPathParams, pathParams } = detectPathParams(api.path);
      const sourceKind = api.framework === 'openapi' ? 'OPENAPI' : 'CONTROLLER';
      api.method = httpMethod;
      api.hasPathParams = hasPathParams;
      api.pathParams = pathParams;

      if (!controllerSet.has(api.controllerName)) {
        controllerSet.add(api.controllerName);
        nodeInputs.push({
          nodeType: 'CONTROLLER',
          key: api.controllerName,
          label: api.controllerName,
          filePath: api.filePath,
          symbolName: api.controllerName,
          summary: `${api.framework} controller ${api.controllerName}`,
          propertiesJson: { framework: api.framework },
        });
        edgeInputs.push({
          fromNodeType: 'FILE',
          fromKey: api.filePath,
          toNodeType: 'CONTROLLER',
          toKey: api.controllerName,
          edgeType: 'CONTAINS',
        });
        // Connect CONTROLLER -> SERVICE for complete graph-propagated code traceability
        for (const dep of api.serviceDependencies) {
          if (serviceByName.has(dep)) {
            edgeInputs.push({
              fromNodeType: 'CONTROLLER',
              fromKey: api.controllerName,
              toNodeType: 'SERVICE',
              toKey: dep,
              edgeType: 'DEPENDS_ON',
            });
          }
        }
      }

      const allPerms = Array.from(new Set([...api.permissionsAll, ...api.permissionsAny]));
      for (const p of allPerms) permissionSet.add(p);

      const featureSlug = inferFeatureSlugFromPath(api.path, api.controllerName);
      const feat = getOrCreateFeature(featureSlug);
      feat.endpoints.add(api.fullKey);

      nodeInputs.push({
        nodeType: 'API_ENDPOINT',
        key: api.fullKey,
        label: `${httpMethod} ${api.path}`,
        filePath: api.filePath,
        symbolName: `${api.controllerName}.${api.handlerName}`,
        summary: api.summary ?? `${api.controllerName}.${api.handlerName}`,
        propertiesJson: {
          httpMethod,
          path: api.path,
          hasPathParams,
          pathParams,
          sourceKind,
          controller: api.controllerName,
          handler: api.handlerName,
          framework: api.framework,
          guards: api.guards,
          permissions: allPerms,
          permissionsAll: api.permissionsAll,
          permissionsAny: api.permissionsAny,
          luiReadTool: api.luiReadTool,
          parameters: api.parameters ?? [],
          errorResponses: api.errorResponses ?? [],
          feature: featureSlug,
        },
      });

      // Wire structural topology: CONTROLLER --EXPOSES--> API_ENDPOINT and FEATURE --CONTAINS--> API_ENDPOINT.
      edgeInputs.push({
        fromNodeType: 'CONTROLLER',
        fromKey: api.controllerName,
        toNodeType: 'API_ENDPOINT',
        toKey: api.fullKey,
        edgeType: 'EXPOSES',
      });
      edgeInputs.push({
        fromNodeType: 'FEATURE',
        fromKey: featureSlug,
        toNodeType: 'API_ENDPOINT',
        toKey: api.fullKey,
        edgeType: 'CONTAINS',
      });

      // Connect API_ENDPOINT --DEPENDS_ON--> SERVICE for every known collaborator injected
      // into the controller; powers both BFS diff-impact and graph-propagated code coverage.
      for (const dep of api.serviceDependencies) {
        if (serviceByName.has(dep)) {
          edgeInputs.push({
            fromNodeType: 'API_ENDPOINT',
            fromKey: api.fullKey,
            toNodeType: 'SERVICE',
            toKey: dep,
            edgeType: 'DEPENDS_ON',
          });
        }
      }

      // Classify TABLE edge polarity by HTTP verb (POST/PUT/PATCH/DELETE -> WRITES, GET -> READS);
      // SQL views (including v_ai_* AI safe views) are always READS.
      const isWrite = ['POST', 'PUT', 'PATCH', 'DELETE'].includes(api.method);
      for (const tbl of api.tableReferences) {
        if (tableMap.has(tbl)) {
          feat.tables.add(tbl);
          edgeInputs.push({
            fromNodeType: 'API_ENDPOINT',
            fromKey: api.fullKey,
            toNodeType: 'TABLE',
            toKey: tbl,
            edgeType: isWrite ? 'WRITES' : 'READS',
          });
        } else if (viewMap.has(tbl)) {
          feat.views.add(tbl);
          edgeInputs.push({
            fromNodeType: 'API_ENDPOINT',
            fromKey: api.fullKey,
            toNodeType: 'VIEW',
            toKey: tbl,
            edgeType: 'READS',
          });
        }
      }

      // Connect API_ENDPOINT --REQUIRES_PERMISSION--> PERMISSION for RBAC modeling & abuse tests.
      for (const perm of allPerms) {
        edgeInputs.push({
          fromNodeType: 'API_ENDPOINT',
          fromKey: api.fullKey,
          toNodeType: 'PERMISSION',
          toKey: perm,
          edgeType: 'REQUIRES_PERMISSION',
        });
      }
    }

    // 4.4 Vue Pages, UI Actions, and Vue Routes
    // Build a normalized lookup index of discovered API paths so Vue `<script>` HTTP calls
    // (`requestFinops`, `axios`, `fetch`) can be wired to backend `API_ENDPOINT` vertices via `CALLS`.
    let actionCount = 0;
    const normalizedApiLookup = apis.map((api) => ({
      fullKey: api.fullKey,
      normPath: normalizeUrlForMatching(api.path),
    }));

    // Register each Vue SFC as a PAGE vertex anchored to its owning FILE and domain FEATURE.
    for (const page of pages) {
      ensureFileNode(page.filePath);
      const featureSlug = inferFeatureSlugFromPath(
        page.filePath.replace(/^apps\/[^/]+\/src\/(?:features|views)\//i, '/'),
        page.name,
      );
      const feat = getOrCreateFeature(featureSlug);
      feat.pages.add(page.filePath);

      nodeInputs.push({
        nodeType: 'PAGE',
        key: page.filePath,
        label: page.title || page.name,
        filePath: page.filePath,
        symbolName: page.name,
        summary: `Vue ${page.isPage ? 'page' : 'component'} ${page.name} (${page.actions.length} UI controls)`,
        propertiesJson: {
          componentName: page.name,
          isPage: page.isPage,
          apiCalls: page.apiCalls,
          permissionsChecked: page.permissionsChecked,
          actionCount: page.actions.length,
          feature: featureSlug,
        },
      });
      // Anchor PAGE into both structural (FILE) and business (FEATURE) hierarchies
      edgeInputs.push({
        fromNodeType: 'FILE',
        fromKey: page.filePath,
        toNodeType: 'PAGE',
        toKey: page.filePath,
        edgeType: 'CONTAINS',
      });
      edgeInputs.push({
        fromNodeType: 'FEATURE',
        fromKey: featureSlug,
        toNodeType: 'PAGE',
        toKey: page.filePath,
        edgeType: 'CONTAINS',
      });

      // Persist interactive UI controls (buttons, forms, drawers, dialogs, tables) as ACTION nodes.
      // Capped at 15 per component so dense admin screens don't bloat the Knowledge Graph.
      for (const act of page.actions.slice(0, 15)) {
        actionCount += 1;
        const actKey = `${page.filePath}::${act.kind}::${act.label}`;
        nodeInputs.push({
          nodeType: 'ACTION',
          key: actKey,
          label: act.label,
          filePath: page.filePath,
          symbolName: act.handler ?? act.componentTag,
          summary: `${act.kind} control (${act.componentTag}) on ${page.name}`,
          propertiesJson: {
            kind: act.kind,
            componentTag: act.componentTag,
            handler: act.handler,
            pageKey: page.filePath,
          },
        });
        edgeInputs.push({
          fromNodeType: 'PAGE',
          fromKey: page.filePath,
          toNodeType: 'ACTION',
          toKey: actKey,
          edgeType: 'CONTAINS',
        });
      }

      // Connect PAGE --CALLS--> API_ENDPOINT via exact or suffix normalized URL matching
      // so UI-to-API impact propagation survives relative prefix conventions (`revenue/list`).
      for (const callUrl of page.apiCalls) {
        const normCall = normalizeUrlForMatching(callUrl);
        if (!normCall) continue;
        for (const candidate of normalizedApiLookup) {
          if (
            candidate.normPath === normCall ||
            candidate.normPath.endsWith(`/${normCall}`) ||
            normCall.endsWith(`/${candidate.normPath}`)
          ) {
            edgeInputs.push({
              fromNodeType: 'PAGE',
              fromKey: page.filePath,
              toNodeType: 'API_ENDPOINT',
              toKey: candidate.fullKey,
              edgeType: 'CALLS',
            });
          }
        }
      }

      // Wire frontend RBAC checks (`canUsePermission`, `hasPermission`) into PERMISSION nodes
      for (const perm of page.permissionsChecked) {
        permissionSet.add(perm);
        edgeInputs.push({
          fromNodeType: 'PAGE',
          fromKey: page.filePath,
          toNodeType: 'PERMISSION',
          toKey: perm,
          edgeType: 'REQUIRES_PERMISSION',
        });
      }
    }

    // Register Vue Router route declarations as ROUTE vertices, wiring FEATURE ownership,
    // `ROUTE --MAPS_TO--> PAGE` component bindings, and route-level RBAC guards.
    for (const route of routes) {
      ensureFileNode(route.filePath);
      const featureSlug = inferFeatureSlugFromPath(route.path, route.name ?? 'ui');
      const feat = getOrCreateFeature(featureSlug);
      feat.routes.add(route.path);

      nodeInputs.push({
        nodeType: 'ROUTE',
        key: route.path,
        label: route.title ?? route.path,
        filePath: route.filePath,
        symbolName: route.name,
        summary: `Vue route ${route.path}`,
        propertiesJson: {
          path: route.path,
          name: route.name,
          title: route.title,
          component: route.component,
          requiredPermissions: route.requiredPermissions,
          authCode: route.authCode,
          feature: featureSlug,
        },
      });
      edgeInputs.push({
        fromNodeType: 'FEATURE',
        fromKey: featureSlug,
        toNodeType: 'ROUTE',
        toKey: route.path,
        edgeType: 'CONTAINS',
      });

      // Link ROUTE --MAPS_TO--> PAGE when the router's component expression references
      // a discovered Vue SFC page (enables ROUTE -> PAGE -> FILE graph coverage propagation)
      if (route.component) {
        const compLower = route.component.toLowerCase();
        for (const page of pages) {
          const pageStem = page.name.toLowerCase();
          if (pageStem.length >= 3 && compLower.includes(pageStem)) {
            edgeInputs.push({
              fromNodeType: 'ROUTE',
              fromKey: route.path,
              toNodeType: 'PAGE',
              toKey: page.filePath,
              edgeType: 'MAPS_TO',
            });
          }
        }
      }

      for (const perm of route.requiredPermissions) {
        permissionSet.add(perm);
        edgeInputs.push({
          fromNodeType: 'ROUTE',
          fromKey: route.path,
          toNodeType: 'PERMISSION',
          toKey: perm,
          edgeType: 'REQUIRES_PERMISSION',
        });
      }
    }

    // Also link TS API client files -> API endpoints
    for (const [tsFile, calls] of tsFrontendApiCalls.entries()) {
      ensureFileNode(tsFile);
      for (const callUrl of calls) {
        const normCall = normalizeUrlForMatching(callUrl);
        if (!normCall) continue;
        for (const candidate of normalizedApiLookup) {
          if (
            candidate.normPath === normCall ||
            candidate.normPath.endsWith(`/${normCall}`)
          ) {
            edgeInputs.push({
              fromNodeType: 'FILE',
              fromKey: tsFile,
              toNodeType: 'API_ENDPOINT',
              toKey: candidate.fullKey,
              edgeType: 'CALLS',
            });
          }
        }
      }
    }

    // 4.5 Permission Nodes
    // Deduplicated across Spring `@RequirePermission`, NestJS `@Permissions`, SQL view hints,
    // Vue component checks, and Vue Router `meta.requiredPermissions`.
    for (const perm of permissionSet) {
      nodeInputs.push({
        nodeType: 'PERMISSION',
        key: perm,
        label: perm,
        summary: `RBAC permission scope ${perm}`,
        propertiesJson: { permission: perm },
      });
    }

    // 4.6 Requirements mined from Markdown design docs & OpenAPI specs
    // Each qualifying document produces a document-level `DOC-*` requirement plus one
    // fine-grained requirement per explicit rule/caliber ID (`CAL-*`, `RULE-*`, `DOC-INV-*`).
    // Metadata preserves `endpointRefs`, `entityRefs`, and `markedRetired` flags for
    // downstream Expected-vs-Actual drift detection in `BusinessModelingEngine`.
    interface RequirementUpsertSpec {
      code: string;
      title: string;
      description: string;
      sourceType: string;
      sourceUri: string;
      priority: string;
      acceptanceCriteria: string[];
      metadata: Record<string, unknown>;
    }
    const reqMap = new Map<string, RequirementUpsertSpec>();

    // Register document-level requirement whenever a Markdown file defines structured
    // domain contracts (rules, endpoints, or SQL tables/views). Priority elevates to P0
    // for security, permission, financial caliber, schema, or acceptance specifications.
    for (const doc of markdownDocs) {
      ensureFileNode(doc.filePath);

      if (
        doc.ruleCandidates.length > 0 ||
        doc.endpointRefs.length > 0 ||
        doc.entityRefs.length > 0
      ) {
        const docReqCode = `DOC-${makeShortCodeHash(doc.filePath)}`;
        reqMap.set(docReqCode, {
          code: docReqCode,
          title: doc.title.slice(0, 180),
          description: `Documentation specification from ${doc.filePath} (${doc.headings.length} sections, ${doc.endpointRefs.length} endpoint refs, ${doc.entityRefs.length} table/view refs)`,
          sourceType: 'REQUIREMENT_DOC',
          sourceUri: doc.filePath,
          priority: /(权限|安全|财务|口径|核心|验收|schema|slimming)/i.test(doc.filePath + doc.title)
            ? 'P0'
            : 'P1',
          acceptanceCriteria: doc.headings.slice(0, 10).map((h) => h.text),
          metadata: {
            filePath: doc.filePath,
            endpointRefs: doc.endpointRefs,
            entityRefs: doc.entityRefs,
            headings: doc.headings.slice(0, 20),
          },
        });
      }

      // Register each explicit rule/caliber/invariant candidate (`CAL-*`, `RULE-*`, `DOC-INV-*`)
      // as an individually traceable Requirement so coverage & drift map 1:1 to rule IDs.
      for (const cand of doc.ruleCandidates) {
        if (!reqMap.has(cand.code)) {
          reqMap.set(cand.code, {
            code: cand.code,
            title: cand.title.slice(0, 180),
            description: cand.description,
            sourceType: 'REQUIREMENT_DOC',
            sourceUri: cand.filePath,
            priority:
              cand.kind === 'RULE_ID' ||
              /(严禁|禁止|必须|权限|隔离|财务|口径|caliber|refund|security)/i.test(cand.description)
                ? 'P0'
                : 'P1',
            acceptanceCriteria: [cand.description],
            metadata: {
              kind: cand.kind,
              filePath: cand.filePath,
              sectionHeading: cand.sectionHeading,
              referencedEndpoints: cand.referencedEndpoints,
              referencedTables: cand.referencedTables,
              referencedViews: cand.referencedViews,
              markedRetired: cand.markedRetired,
            },
          });
        }
      }
    }

    // Also register each discovered OpenAPI specification as a P0 contract requirement
    // so OpenAPI endpoints participate in Expected-vs-Actual drift checking.
    for (const spec of openApiSpecs) {
      const specCode = `OPENAPI-${makeShortCodeHash(spec.source)}`;
      if (!reqMap.has(specCode)) {
        reqMap.set(specCode, {
          code: specCode,
          title: `OpenAPI Contract: ${spec.title}`,
          description: `OpenAPI specification (${spec.version ?? 'unknown'}) defining ${spec.endpoints.length} endpoints`,
          sourceType: 'OPENAPI_SPEC',
          sourceUri: spec.source,
          priority: 'P0',
          acceptanceCriteria: spec.endpoints.slice(0, 20).map((e) => e.fullKey),
          metadata: {
            source: spec.source,
            endpointRefs: spec.endpoints.map((e) => ({
              method: e.method,
              path: e.path,
              context: e.summary ?? e.fullKey,
              markedRetired: false,
            })),
          },
        });
      }
    }

    // Mirror every mined Requirement into the Knowledge Graph and link it to referenced
    // SQL tables & AI views (`REQUIREMENT --LINKS_TO--> TABLE/VIEW`) for impact analysis.
    const reqList = Array.from(reqMap.values());
    for (const req of reqList) {
      nodeInputs.push({
        nodeType: 'REQUIREMENT',
        key: req.code,
        label: req.title,
        filePath: req.sourceUri,
        summary: req.description,
        propertiesJson: req.metadata,
      });
      edgeInputs.push({
        fromNodeType: 'FILE',
        fromKey: req.sourceUri,
        toNodeType: 'REQUIREMENT',
        toKey: req.code,
        edgeType: 'CONTAINS',
      });

      const refTables = Array.isArray(req.metadata.referencedTables)
        ? (req.metadata.referencedTables as string[])
        : [];
      for (const tbl of refTables) {
        if (tableMap.has(tbl)) {
          edgeInputs.push({
            fromNodeType: 'REQUIREMENT',
            fromKey: req.code,
            toNodeType: 'TABLE',
            toKey: tbl,
            edgeType: 'LINKS_TO',
          });
        }
      }
      const refViews = Array.isArray(req.metadata.referencedViews)
        ? (req.metadata.referencedViews as string[])
        : [];
      for (const vw of refViews) {
        if (viewMap.has(vw)) {
          edgeInputs.push({
            fromNodeType: 'REQUIREMENT',
            fromKey: req.code,
            toNodeType: 'VIEW',
            toKey: vw,
            edgeType: 'LINKS_TO',
          });
        }
      }
    }

    // Emit FEATURE vertices summarizing each inferred domain module's APIs, routes,
    // UI components, backing tables/views, and P0/P1/P2 business criticality.
    const featureList = Array.from(featureMap.values());
    for (const feat of featureList) {
      const endpointsArr = Array.from(feat.endpoints).sort();
      const routesArr = Array.from(feat.routes).sort();
      const criticality = inferCriticality(feat.slug, endpointsArr);

      nodeInputs.push({
        nodeType: 'FEATURE',
        key: feat.slug,
        label: feat.name,
        summary: `Feature ${feat.name}: ${endpointsArr.length} APIs, ${routesArr.length} routes, ${feat.pages.size} UI components`,
        propertiesJson: {
          slug: feat.slug,
          criticality,
          routes: routesArr,
          endpoints: endpointsArr,
          tables: Array.from(feat.tables),
          views: Array.from(feat.views),
        },
      });
    }

    // Stage 5: Persist Knowledge Graph nodes first so upsertEdges can resolve every
    // `(nodeType, key)` endpoint into its persisted database ID in a single lookup pass.
    const persistedNodes = await this.graphService.upsertNodes(
      input.projectId,
      input.versionId ?? null,
      nodeInputs,
    );
    const persistedEdges = await this.graphService.upsertEdges(
      input.projectId,
      input.versionId ?? null,
      edgeInputs,
    );

    // Stage 6: Persist Requirement records in bounded batches of 40 to respect DB pool limits.
    // Re-running analysis increments `version` rather than duplicating rows.
    const batchSize = 40;
    for (let i = 0; i < reqList.length; i += batchSize) {
      const slice = reqList.slice(i, i + batchSize);
      await Promise.all(
        slice.map((req) =>
          this.db.requirement.upsert({
            where: {
              projectId_code: {
                projectId: input.projectId,
                code: req.code,
              },
            },
            create: {
              projectId: input.projectId,
              code: req.code,
              title: req.title,
              description: req.description,
              sourceType: req.sourceType,
              sourceUri: req.sourceUri,
              priority: req.priority,
              status: 'ACTIVE',
              acceptanceCriteriaJson: req.acceptanceCriteria as unknown as Prisma.InputJsonValue,
              metadataJson: req.metadata as unknown as Prisma.InputJsonValue,
            },
            update: {
              title: req.title,
              description: req.description,
              sourceType: req.sourceType,
              sourceUri: req.sourceUri,
              priority: req.priority,
              acceptanceCriteriaJson: req.acceptanceCriteria as unknown as Prisma.InputJsonValue,
              metadataJson: req.metadata as unknown as Prisma.InputJsonValue,
              version: { increment: 1 },
            },
          }),
        ),
      );
    }

    // Stage 7: Persist domain Feature catalog with initial criticality-based risk priors
    // (subsequently refined dynamically by RiskEngine using diff impact & defect history).
    for (let i = 0; i < featureList.length; i += batchSize) {
      const slice = featureList.slice(i, i + batchSize);
      await Promise.all(
        slice.map((feat) => {
          const endpointsArr = Array.from(feat.endpoints).sort();
          const routesArr = Array.from(feat.routes).sort();
          const criticality = inferCriticality(feat.slug, endpointsArr);
          const initialRisk = criticality === 'P0' ? 0.8 : criticality === 'P1' ? 0.55 : 0.3;

          return this.db.feature.upsert({
            where: {
              projectId_slug: {
                projectId: input.projectId,
                slug: feat.slug,
              },
            },
            create: {
              projectId: input.projectId,
              name: feat.name,
              slug: feat.slug,
              description: `Discovered domain module (${endpointsArr.length} APIs, ${routesArr.length} UI routes, ${feat.pages.size} components)`,
              criticality,
              riskScore: initialRisk,
              routesJson: routesArr as unknown as Prisma.InputJsonValue,
              endpointsJson: endpointsArr as unknown as Prisma.InputJsonValue,
            },
            update: {
              name: feat.name,
              description: `Discovered domain module (${endpointsArr.length} APIs, ${routesArr.length} UI routes, ${feat.pages.size} components)`,
              criticality,
              routesJson: routesArr as unknown as Prisma.InputJsonValue,
              endpointsJson: endpointsArr as unknown as Prisma.InputJsonValue,
              version: { increment: 1 },
            },
          });
        }),
      );
    }

    // Cache discovered Java/TS/Prisma enums + MyBatis `@TableName` bindings on a synthetic
    // `__discovered_enums__` MODULE vertex so `BusinessModelingEngine` can synthesize
    // lifecycle StateMachines directly from PostgreSQL without re-scanning the filesystem.
    if (enums.length > 0) {
      await this.graphService.upsertNodes(input.projectId, input.versionId ?? null, [
        {
          nodeType: 'MODULE',
          key: '__discovered_enums__',
          label: 'Discovered Domain Enums',
          summary: `${enums.length} state/domain enums extracted from source code`,
          propertiesJson: {
            enums: enums.slice(0, 120),
            javaTableBindings: Object.fromEntries(javaTableBindings),
          },
        },
      ]);
    }

    // Aggregate final inventory metrics exposed in both nested (`counts`) and flat
    // top-level fields for backwards compatibility across CLI, API, and workflow consumers.
    const counts = {
      files: scannedFiles.length,
      pages: pages.length,
      routes: routes.length,
      actions: actionCount,
      apis: apis.length,
      controllers: controllerSet.size,
      services: services.length,
      tables: tables.length,
      views: views.length,
      requirements: reqList.length,
      features: featureList.length,
      permissions: permissionSet.size,
      nodes: persistedNodes.length,
      edges: persistedEdges.length,
      gitChangedFiles: gitChangedFiles.length,
    };

    return {
      projectId: input.projectId,
      versionId: input.versionId ?? null,
      repoPath,
      counts,
      files: counts.files,
      pages: counts.pages,
      apis: counts.apis,
      tables: counts.tables,
      views: counts.views,
      requirements: counts.requirements,
      features: counts.features,
      nodes: counts.nodes,
      edges: counts.edges,
      gitChangedFiles,
      gitChangedFileCount: gitChangedFiles.length,
      analyzedAt: new Date().toISOString(),
      artifacts: {
        apis,
        services,
        pages,
        routes,
        tables,
        views,
        prismaModels,
        enums,
        markdownDocs,
        openApiSpecs,
      },
    };
  }

  /**
   * Computes the Knowledge Graph change-impact radius (up to 3 hops) starting from
   * files modified in the target repository's local Git diff / working tree.
   */
  async analyzeGitDiffImpact(
    projectId: string,
    repoPath: string,
    baseRef?: string,
  ): Promise<GitDiffImpactResult> {
    const changedFiles = getGitChangedFiles(repoPath, baseRef);
    const impact = await this.graphService.findImpactRadius(projectId, changedFiles, 3);
    return {
      projectId,
      repoPath: path.resolve(repoPath),
      baseRef: baseRef ?? null,
      changedFiles,
      impact,
    };
  }
}

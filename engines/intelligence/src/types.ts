import type { ImpactRadiusResult } from '@aqa/knowledge-graph';

/**
 * Input specification for {@link ProjectIntelligenceEngine.analyzeProject}.
 */
export interface AnalyzeProjectInput {
  /** Target Prisma `Project.id` that will own all persisted graph nodes, edges, requirements, and features. */
  projectId: string;
  /** Optional `ProjectVersion.id` stamped into `propertiesJson.versionId` for versioned traceability. */
  versionId?: string;
  /** Local filesystem path to the target application repository to scan (read-only). */
  repoPath: string;
  /** Additional directory or path prefixes to skip beyond {@link DEFAULT_EXCLUDED_DIRS}. */
  excludePaths?: string[];
  /** Explicit documentation directories or markdown files to include in requirement mining. */
  docPaths?: string[];
  /** Optional live OpenAPI / Swagger JSON or YAML URLs to fetch and merge into API discovery. */
  openApiUrls?: string[];
  /** Optional Git base ref (e.g. `origin/main` or commit SHA) for diff-impact detection. */
  gitBaseRef?: string;
}

/**
 * Normalized HTTP API endpoint discovered from Spring Boot controllers, NestJS
 * controllers, or OpenAPI / Swagger specifications.
 */
export interface ExtractedApiEndpoint {
  /** Clean uppercase HTTP verb (`GET`, `POST`, `PUT`, `DELETE`, `PATCH`, `HEAD`, `OPTIONS`, or `ALL`). */
  method: string;
  /** Normalized route path starting with `/` (e.g. `/company-api/finops/revenue/add`). */
  path: string;
  /** Canonical composite key `${method}:${path}` used as the `API_ENDPOINT` node key. */
  fullKey: string;
  /** Owning controller class name (or OpenAPI tag fallback). */
  controllerName: string;
  /** Controller method / OpenAPI `operationId` handling this route. */
  handlerName: string;
  /** Origin framework distinguishing live controller implementations from OpenAPI specs. */
  framework: 'nestjs' | 'spring' | 'openapi';
  /** Repository-relative source file path (or remote OpenAPI URL). */
  filePath: string;
  /** Security guards / annotations (`AuthGuard`, `RequirePermission`, `PreAuthorize`, `Public`, etc.). */
  guards: string[];
  /** Permissions where ALL listed scopes are required (`@RequirePermission(all = ...)`). */
  permissionsAll: string[];
  /** Permissions where ANY single listed scope suffices (`@RequirePermission(any = ...)`). */
  permissionsAny: string[];
  /** Whether the endpoint is explicitly whitelisted as a controlled AI read tool (`@LuiReadTool`). */
  luiReadTool: boolean;
  /** Service / mapper / repository class names injected into the owning controller. */
  serviceDependencies: string[];
  /** SQL table / view / Prisma model names referenced inside the controller file. */
  tableReferences: string[];
  /** Optional human-readable description or JSDoc summary. */
  summary?: string;
  /** Handler method or OpenAPI parameter names. */
  parameters?: string[];
  /** Documented 4xx/5xx error status codes (primarily from OpenAPI specs). */
  errorResponses?: string[];
  /** `true` when {@link path} contains dynamic path parameters such as `{id}`, `:id`, or `*`. */
  hasPathParams?: boolean;
  /** Extracted dynamic path parameter names (e.g. `['id']` for `/projects/{id}`). */
  pathParams?: string[];
}

/**
 * Backend injectable service or mapper extracted from NestJS or Spring Boot source files.
 */
export interface ExtractedServiceInfo {
  name: string;
  framework: 'nestjs' | 'spring';
  filePath: string;
  /** Constructor-injected or field-injected collaborator service/repository names. */
  dependencies: string[];
  /** SQL table and view names referenced inside the service body. */
  tableReferences: string[];
  /** Prisma delegate model names called via `prisma.<model>.*`. */
  prismaModelsUsed: string[];
}

/** Single scalar or relation field parsed from a Prisma `model` block. */
export interface ExtractedPrismaField {
  name: string;
  type: string;
  isOptional: boolean;
  isId: boolean;
  isUnique: boolean;
}

/** Prisma `model` definition parsed from `schema.prisma` for schema/entity discovery. */
export interface ExtractedPrismaModel {
  name: string;
  /** Explicit `@@map("...")` physical SQL table name when declared. */
  mappedTableName?: string;
  filePath: string;
  fields: ExtractedPrismaField[];
  /** Composite `@@unique([...])` column tuples. */
  uniqueConstraints: string[][];
}

/** Domain or lifecycle `enum` extracted from TypeScript, Java, or Prisma source files. */
export interface ExtractedEnumInfo {
  name: string;
  language: 'typescript' | 'java' | 'prisma';
  filePath: string;
  values: string[];
}

/** Interactive UI control parsed from a Vue 3 Single File Component template. */
export interface ExtractedVueAction {
  kind: 'button' | 'form' | 'drawer' | 'dialog' | 'table';
  label: string;
  handler?: string;
  componentTag: string;
}

/** Vue 3 page or component artifact extracted via `@vue/compiler-sfc`. */
export interface ExtractedVuePage {
  name: string;
  title: string;
  filePath: string;
  actions: ExtractedVueAction[];
  /** HTTP/API endpoint strings invoked inside `<script>` (`requestFinops`, `axios`, `fetch`). */
  apiCalls: string[];
  /** RBAC permission codes checked inside the component script. */
  permissionsChecked: string[];
  /** Heuristic indicating whether the SFC is a top-level routed page vs. reusable component. */
  isPage: boolean;
}

/** Vue Router route record or navigation menu entry extracted via `ts-morph` AST. */
export interface ExtractedVueRoute {
  path: string;
  name?: string;
  title?: string;
  /** Raw component expression string (used to link `ROUTE --MAPS_TO--> PAGE`). */
  component?: string;
  requiredPermissions: string[];
  authCode?: string;
  filePath: string;
}

/** Column descriptor parsed from a SQL `CREATE TABLE` DDL block. */
export interface ExtractedSqlColumn {
  name: string;
  dataType: string;
  notNull: boolean;
  comment?: string;
}

/** Named unique constraint (`UNIQUE KEY` / `UNIQUE INDEX`) parsed from SQL DDL. */
export interface ExtractedSqlUniqueKey {
  name: string;
  columns: string[];
}

/** Physical SQL table extracted from DDL migrations or synthesized from Prisma models. */
export interface ExtractedSqlTable {
  name: string;
  filePath: string;
  comment?: string;
  columns: ExtractedSqlColumn[];
  primaryKey: string[];
  uniqueKeys: ExtractedSqlUniqueKey[];
  foreignKeys: Array<{ column: string; refTable: string; refColumn: string }>;
}

/** SQL view extracted from `CREATE [OR REPLACE] VIEW` DDL, including AI safe views (`v_ai_*`). */
export interface ExtractedSqlView {
  name: string;
  filePath: string;
  /** `true` for governed `v_ai_*` read-only analytics views with row/column masking. */
  isAiSafeView: boolean;
  /** Underlying tables referenced in `FROM` / `JOIN` clauses. */
  baseTables: string[];
  /** Projected column aliases (`AS <alias>`). */
  columns: string[];
  /** Permission codes referenced inside view SQL comments. */
  permissionHints: string[];
}

/** Candidate business rule or invariant mined from Markdown requirements or design specs. */
export interface ExtractedDocRuleCandidate {
  code: string;
  title: string;
  description: string;
  kind: 'RULE_ID' | 'INVARIANT' | 'ENDPOINT_CONTRACT' | 'VIEW_CONTRACT';
  filePath: string;
  sectionHeading?: string;
  referencedEndpoints: string[];
  referencedTables: string[];
  referencedViews: string[];
  /** `true` when surrounding prose explicitly marks the referenced artifact as retired/deprecated. */
  markedRetired: boolean;
}

/** Documented API endpoint reference mined from Markdown specifications. */
export interface ExtractedDocEndpointRef {
  method?: string;
  path: string;
  context: string;
  markedRetired: boolean;
}

/** Documented SQL table or view reference mined from Markdown specifications. */
export interface ExtractedDocEntityRef {
  name: string;
  kind: 'TABLE' | 'VIEW';
  context: string;
  markedRetired: boolean;
}

/** Structured extraction result for a single Markdown requirement/architecture document. */
export interface ExtractedMarkdownDoc {
  filePath: string;
  title: string;
  headings: Array<{ level: number; text: string }>;
  ruleCandidates: ExtractedDocRuleCandidate[];
  endpointRefs: ExtractedDocEndpointRef[];
  entityRefs: ExtractedDocEntityRef[];
}

/** Parsed OpenAPI 3.x / Swagger 2.0 specification summary. */
export interface ExtractedOpenApiSpec {
  source: string;
  title: string;
  version?: string;
  endpoints: ExtractedApiEndpoint[];
}

/** Aggregate inventory counts produced by {@link ProjectIntelligenceEngine.analyzeProject}. */
export interface ProjectAnalysisCounts {
  /** Total analyzable source and specification files scanned (after exclusions). */
  files: number;
  /** Vue 3 Single File Components (`.vue`) parsed into `PAGE` vertices. */
  pages: number;
  /** Vue Router route declarations parsed into `ROUTE` vertices. */
  routes: number;
  /** Interactive UI controls (`button`, `form`, `drawer`, `dialog`, `table`) persisted as `ACTION` vertices. */
  actions: number;
  /** Deduplicated HTTP endpoints discovered across NestJS, Spring Boot, and OpenAPI. */
  apis: number;
  /** Distinct backend controller classes (`CONTROLLER` vertices). */
  controllers: number;
  /** Distinct injectable backend services/mappers (`SERVICE` vertices). */
  services: number;
  /** Physical SQL DDL tables plus synthesized Prisma model tables (`TABLE` vertices). */
  tables: number;
  /** SQL views including governed `v_ai_*` read-only analytics views (`VIEW` vertices). */
  views: number;
  /** Structured requirements mined from Markdown specifications and OpenAPI documents. */
  requirements: number;
  /** Inferred domain feature modules grouping APIs, routes, pages, and tables. */
  features: number;
  /** Unique RBAC permission scopes discovered across backend guards, UI routes, and SQL views. */
  permissions: number;
  /** Total Knowledge Graph vertices upserted into PostgreSQL. */
  nodes: number;
  /** Total typed Knowledge Graph dependency edges upserted into PostgreSQL. */
  edges: number;
  /** Count of locally modified files discovered via read-only Git diff/status. */
  gitChangedFiles: number;
}

/**
 * Full analysis report returned by {@link ProjectIntelligenceEngine.analyzeProject},
 * containing both persisted Knowledge Graph counts and raw in-memory extracted artifacts.
 */
export interface ProjectAnalysisSummary {
  projectId: string;
  versionId: string | null;
  repoPath: string;
  counts: ProjectAnalysisCounts;
  files: number;
  pages: number;
  apis: number;
  tables: number;
  views: number;
  requirements: number;
  features: number;
  nodes: number;
  edges: number;
  gitChangedFiles: string[];
  gitChangedFileCount: number;
  analyzedAt: string;
  artifacts: {
    apis: ExtractedApiEndpoint[];
    services: ExtractedServiceInfo[];
    pages: ExtractedVuePage[];
    routes: ExtractedVueRoute[];
    tables: ExtractedSqlTable[];
    views: ExtractedSqlView[];
    prismaModels: ExtractedPrismaModel[];
    enums: ExtractedEnumInfo[];
    markdownDocs: ExtractedMarkdownDoc[];
    openApiSpecs: ExtractedOpenApiSpec[];
  };
}

/** Result of computing Knowledge Graph change-impact radius from local Git diffs. */
export interface GitDiffImpactResult {
  projectId: string;
  repoPath: string;
  baseRef: string | null;
  changedFiles: string[];
  impact: ImpactRadiusResult;
}

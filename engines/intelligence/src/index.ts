/**
 * `@aqa/engine-intelligence` — Multi-language static repository & specification analyzer.
 *
 * Scans polyglot codebases (TypeScript/NestJS, Vue 3 SFC/Router, Java Spring Boot,
 * SQL DDL, Prisma schema, OpenAPI 3/Swagger 2, and Markdown specs) in strict read-only
 * mode, normalizing discovered artifacts into the unified Knowledge Graph (`KnowledgeNode`,
 * `KnowledgeEdge`, `Requirement`, and `Feature` tables).
 */
export const PACKAGE_NAME = '@aqa/engine-intelligence' as const;

export {
  ProjectIntelligenceEngine,
  detectPathParams,
  normalizeHttpMethod,
} from './engine';

export {
  DEFAULT_EXCLUDED_DIRS,
  scanRepositoryFiles,
  type ScannedFile,
  type ScannedFileCategory,
} from './analyzers/file-scanner';
export { getGitChangedFiles } from './analyzers/git-diff-analyzer';
export { analyzeJavaFile, type JavaAnalysisResult } from './analyzers/java-spring-analyzer';
export { analyzeMarkdownDoc } from './analyzers/markdown-analyzer';
export { analyzeOpenApiSpec, fetchOpenApiFromUrl } from './analyzers/openapi-analyzer';
export { analyzeSqlDdl } from './analyzers/sql-analyzer';
export {
  analyzePrismaSchema,
  analyzeTypeScriptFile,
  type TypeScriptAnalysisResult,
} from './analyzers/ts-nestjs-analyzer';
export { analyzeVueRouter, analyzeVueSfc } from './analyzers/vue-analyzer';

export type {
  AnalyzeProjectInput,
  ExtractedApiEndpoint,
  ExtractedDocEndpointRef,
  ExtractedDocEntityRef,
  ExtractedDocRuleCandidate,
  ExtractedEnumInfo,
  ExtractedMarkdownDoc,
  ExtractedOpenApiSpec,
  ExtractedPrismaField,
  ExtractedPrismaModel,
  ExtractedServiceInfo,
  ExtractedSqlColumn,
  ExtractedSqlTable,
  ExtractedSqlView,
  ExtractedVueAction,
  ExtractedVuePage,
  ExtractedVueRoute,
  GitDiffImpactResult,
  ProjectAnalysisCounts,
  ProjectAnalysisSummary,
} from './types';

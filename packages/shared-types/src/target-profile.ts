import { z } from 'zod';
import { parse as parseYaml, stringify as stringifyYaml } from 'yaml';

/**
 * Unauthenticated actor strategy used for public health checks, anonymous probes,
 * or negative security-abuse test cases verifying `401 Unauthorized` enforcement.
 */
export const NoneAuthStrategySchema = z.object({
  type: z.literal('none'),
});

/**
 * Session-cookie authentication strategy supporting form/JSON login handshakes
 * with optional CSRF token extraction across browser and HTTP runners.
 */
export const CookieAuthStrategySchema = z.object({
  type: z.literal('cookie'),
  loginUrl: z.string().min(1),
  method: z.enum(['POST', 'GET', 'PUT']).default('POST'),
  bodyTemplate: z.record(z.unknown()).optional(),
  headers: z.record(z.string()).optional(),
  cookieNames: z.array(z.string()).optional(),
  csrfHeader: z.string().optional(),
  csrfCookie: z.string().optional(),
});

/**
 * OAuth2 / JWT Bearer token authentication strategy supporting either dynamic token
 * exchange via `tokenUrl` or a pre-provisioned `staticToken` from environment variables.
 */
export const BearerAuthStrategySchema = z.object({
  type: z.literal('bearer'),
  tokenUrl: z.string().min(1).optional(),
  method: z.enum(['POST', 'GET']).default('POST'),
  bodyTemplate: z.record(z.unknown()).optional(),
  headers: z.record(z.string()).optional(),
  tokenPath: z.string().default('data.token'),
  headerName: z.string().default('Authorization'),
  prefix: z.string().default('Bearer '),
  staticToken: z.string().optional(),
});

/** HTTP Basic authentication (`Authorization: Basic <base64>`) strategy. */
export const BasicAuthStrategySchema = z.object({
  type: z.literal('basic'),
  username: z.string(),
  password: z.string(),
});

/** Static API-key strategy injected via either an HTTP request header or query parameter. */
export const ApiKeyAuthStrategySchema = z.object({
  type: z.literal('api-key'),
  headerName: z.string().optional(),
  queryParam: z.string().optional(),
  key: z.string().min(1),
});

/**
 * Domain-specific AES-encrypted SMS/password authentication strategy used by FinOps
 * deployments (`finops_session` HttpOnly cookie or Bearer token mode with AES-ECB/CBC payload encryption).
 */
export const FinopsAesSmsAuthStrategySchema = z.object({
  type: z.literal('finops-aes-sms'),
  loginUrl: z.string().min(1),
  smsSendUrl: z.string().optional(),
  phone: z.string().min(1),
  password: z.string().optional(),
  aesKey: z.string().min(1),
  aesIv: z.string().optional(),
  aesMode: z.enum(['ECB', 'CBC']).default('ECB'),
  fixedSmsCode: z.string().optional(),
  tokenPath: z.string().default('data.token'),
  headerName: z.string().default('Authorization'),
  prefix: z.string().default('Bearer '),
  cookieMode: z.boolean().default(false),
  extraBody: z.record(z.unknown()).optional(),
  extraHeaders: z.record(z.string()).optional(),
});

/** Extensible escape-hatch authentication strategy delegated to a named plugin handler. */
export const CustomAuthStrategySchema = z.object({
  type: z.literal('custom'),
  handler: z.string().min(1),
  config: z.record(z.unknown()).default({}),
});

/**
 * Discriminated union of all 7 supported target-application authentication strategies.
 */
export const AuthStrategySchema = z.discriminatedUnion('type', [
  NoneAuthStrategySchema,
  CookieAuthStrategySchema,
  BearerAuthStrategySchema,
  BasicAuthStrategySchema,
  ApiKeyAuthStrategySchema,
  FinopsAesSmsAuthStrategySchema,
  CustomAuthStrategySchema,
]);
/** Inferred TypeScript union type for {@link AuthStrategySchema}. */
export type AuthStrategy = z.infer<typeof AuthStrategySchema>;

/**
 * Declares an addressable network service endpoint (Web UI, REST API, GraphQL, gRPC,
 * WebSocket, or health probe) exposed by the target system under test.
 */
export const TargetEndpointSchema = z.object({
  id: z.string().min(1),
  name: z.string().min(1),
  kind: z.enum(['web', 'api', 'graphql', 'grpc', 'ws', 'health']).default('api'),
  baseUrl: z.string().url(),
  healthPath: z.string().optional(),
  openApiSpec: z.string().optional(),
  headers: z.record(z.string()).optional(),
  timeoutMs: z.number().int().positive().default(15000),
});
/** Inferred target endpoint descriptor. */
export type TargetEndpoint = z.infer<typeof TargetEndpointSchema>;

/**
 * Declares a test persona / RBAC principal (`admin`, `finance`, `readonly`, cross-tenant
 * probe) used for authenticated exploration, API testing, and RBAC abuse verification.
 */
export const TargetActorSchema = z.object({
  id: z.string().min(1),
  name: z.string().min(1),
  role: z.string().min(1),
  tenantId: z.string().optional(),
  permissions: z.array(z.string()).default([]),
  credentials: z.record(z.string()).default({}),
  authStrategy: AuthStrategySchema,
  defaultHeaders: z.record(z.string()).optional(),
});
/** Inferred actor persona specification. */
export type TargetActor = z.infer<typeof TargetActorSchema>;

/**
 * Declares a database verification oracle connection. Defaults strictly to
 * `readOnly: true` and caps returned rows (`maxRows: 500`) to protect live test targets.
 */
export const TargetDatabaseOracleSchema = z.object({
  id: z.string().min(1),
  name: z.string().min(1),
  dialect: z.enum(['mysql', 'postgres', 'sqlite', 'redis']),
  connectionUri: z.string().optional(),
  host: z.string().optional(),
  port: z.number().int().positive().optional(),
  database: z.string().optional(),
  user: z.string().optional(),
  password: z.string().optional(),
  readOnly: z.boolean().default(true),
  allowedSchemas: z.array(z.string()).optional(),
  allowedTables: z.array(z.string()).optional(),
  maxRows: z.number().int().positive().default(500),
});
/** Inferred database oracle configuration. */
export type TargetDatabaseOracle = z.infer<typeof TargetDatabaseOracleSchema>;

/**
 * Declares a source code repository scanned read-only by `ProjectIntelligenceEngine`
 * to build the Knowledge Graph, business models, and Git diff impact radius.
 */
export const TargetRepositorySchema = z.object({
  name: z.string().min(1),
  localPath: z.string().min(1),
  remoteUrl: z.string().optional(),
  branch: z.string().default('main'),
  language: z.string().optional(),
  framework: z.string().optional(),
  scanPaths: z.array(z.string()).default(['src']),
  excludePaths: z
    .array(z.string())
    .default(['node_modules', 'dist', 'build', '.git', 'coverage']),
  docPaths: z.array(z.string()).default([]),
  openApiPaths: z.array(z.string()).default([]),
});
/** Inferred target repository scan specification. */
export type TargetRepository = z.infer<typeof TargetRepositorySchema>;

/**
 * Declares a named deployment environment (`local`, `staging`, `preprod`) with base URLs,
 * read-only safety switch, default headers, and template variables.
 */
export const TargetEnvironmentSchema = z.object({
  name: z.string().min(1),
  description: z.string().optional(),
  baseUrl: z.string().url().optional(),
  apiBaseUrl: z.string().url().optional(),
  readOnly: z.boolean().default(false),
  headers: z.record(z.string()).default({}),
  variables: z.record(z.unknown()).default({}),
});
/** Inferred target environment configuration. */
export type TargetEnvironment = z.infer<typeof TargetEnvironmentSchema>;

/**
 * Runtime execution safety policy enforced by both `dsl-compiler` and `policy-engine`
 * to prevent accidental mutations, unauthorized host access, or PII leakage in evidence.
 */
export const TargetPolicySchema = z.object({
  allowMutations: z.boolean().default(false),
  allowChaos: z.boolean().default(false),
  allowedHosts: z.array(z.string()).default([]),
  blockedPaths: z.array(z.string()).default([]),
  maxConcurrency: z.number().int().positive().default(4),
  maxDurationSec: z.number().int().positive().default(300),
  piiRedactionPatterns: z.array(z.string()).default([]),
});
/** Inferred runtime safety policy. */
export type TargetPolicy = z.infer<typeof TargetPolicySchema>;

/**
 * Quantitative quality thresholds evaluated by the Release Gate Controller to decide
 * between `ALLOW`, `WARN`, and `BLOCK` verdicts.
 */
export const ReleaseGateThresholdsSchema = z.object({
  maxCriticalDefects: z.number().int().min(0).default(0),
  maxHighDefects: z.number().int().min(0).default(0),
  minRequirementCoverage: z.number().min(0).max(100).default(80),
  minRuleCoverage: z.number().min(0).max(100).default(80),
  minMutationScore: z.number().min(0).max(100).default(60),
  blockOnP0Failure: z.boolean().default(true),
  blockOnRuleDrift: z.boolean().default(false),
});
/** Inferred release gate threshold configuration. */
export type ReleaseGateThresholds = z.infer<typeof ReleaseGateThresholdsSchema>;

/**
 * Root Zod contract for a target application's `target-profile.yaml`, serving as the
 * single onboarding descriptor that decouples the generic QA platform from any specific
 * product repository (FinOps, e-commerce, SaaS, etc.).
 */
export const TargetProfileSchema = z.object({
  version: z.string().default('1.0'),
  project: z.object({
    name: z.string().min(1),
    slug: z
      .string()
      .min(1)
      .regex(/^[a-z0-9][a-z0-9-_]*$/, 'Project slug must be lowercase alphanumeric/hyphen/underscore'),
    description: z.string().optional(),
    domain: z.string().optional(),
    tags: z.array(z.string()).default([]),
  }),
  environments: z.array(TargetEnvironmentSchema).default([]),
  endpoints: z.array(TargetEndpointSchema).default([]),
  actors: z.array(TargetActorSchema).default([]),
  databases: z.array(TargetDatabaseOracleSchema).default([]),
  repositories: z.array(TargetRepositorySchema).default([]),
  policies: TargetPolicySchema.default({}),
  releaseGates: ReleaseGateThresholdsSchema.default({}),
  metadata: z.record(z.unknown()).default({}),
});

/** Validated and defaulted TargetProfile object type. */
export type TargetProfile = z.infer<typeof TargetProfileSchema>;
/** Unvalidated input shape accepted by {@link parseTargetProfile} before defaults apply. */
export type TargetProfileInput = z.input<typeof TargetProfileSchema>;

/**
 * Parses and validates a TargetProfile from either raw YAML text or a plain JS object,
 * throwing a `ZodError` when required sections or field invariants are violated.
 */
export function parseTargetProfile(yamlOrObject: string | unknown): TargetProfile {
  const raw =
    typeof yamlOrObject === 'string' ? parseYaml(yamlOrObject) : yamlOrObject;
  return TargetProfileSchema.parse(raw);
}

/**
 * Validates a {@link TargetProfile} and serializes it into normalized 120-column YAML
 * suitable for persisting into `Project.profileYaml` or exporting to disk.
 */
export function serializeTargetProfileToYaml(profile: TargetProfile): string {
  const validated = TargetProfileSchema.parse(profile);
  return stringifyYaml(validated, { lineWidth: 120 });
}

import { z } from 'zod';

/**
 * Canonical verdict for any test execution, step execution, or oracle evaluation.
 */
export const TEST_VERDICTS = [
  'PASSED',
  'FAILED',
  'INCONCLUSIVE',
  'BLOCKED',
  'INFRA_ERROR',
  'FLAKY',
] as const;
export const TestVerdictSchema = z.enum(TEST_VERDICTS);
export type TestVerdict = z.infer<typeof TestVerdictSchema>;
export const TestVerdict = {
  PASSED: 'PASSED',
  FAILED: 'FAILED',
  INCONCLUSIVE: 'INCONCLUSIVE',
  BLOCKED: 'BLOCKED',
  INFRA_ERROR: 'INFRA_ERROR',
  FLAKY: 'FLAKY',
} as const satisfies Record<TestVerdict, TestVerdict>;

/**
 * Provenance source of an extracted or authored business rule.
 */
export const RULE_SOURCE_TYPES = [
  'REQUIREMENT_DOC',
  'OPENAPI_SPEC',
  'CODE_STATIC',
  'UI_FLOW',
  'RUNTIME_TRACE',
  'DB_SCHEMA',
  'POLICY_SPEC',
  'MANUAL_AUTHORED',
  'AI_INFERRED',
] as const;
export const RuleSourceTypeSchema = z.enum(RULE_SOURCE_TYPES);
export type RuleSourceType = z.infer<typeof RuleSourceTypeSchema>;
export const RuleSourceType = {
  REQUIREMENT_DOC: 'REQUIREMENT_DOC',
  OPENAPI_SPEC: 'OPENAPI_SPEC',
  CODE_STATIC: 'CODE_STATIC',
  UI_FLOW: 'UI_FLOW',
  RUNTIME_TRACE: 'RUNTIME_TRACE',
  DB_SCHEMA: 'DB_SCHEMA',
  POLICY_SPEC: 'POLICY_SPEC',
  MANUAL_AUTHORED: 'MANUAL_AUTHORED',
  AI_INFERRED: 'AI_INFERRED',
} as const satisfies Record<RuleSourceType, RuleSourceType>;

/**
 * Trust hierarchy for business rules and expected-behavior oracles.
 */
export const TRUST_LEVELS = [
  'AUTHORITATIVE',
  'HIGH',
  'MEDIUM',
  'LOW',
  'UNVERIFIED',
] as const;
export const TrustLevelSchema = z.enum(TRUST_LEVELS);
export type TrustLevel = z.infer<typeof TrustLevelSchema>;
export const TrustLevel = {
  AUTHORITATIVE: 'AUTHORITATIVE',
  HIGH: 'HIGH',
  MEDIUM: 'MEDIUM',
  LOW: 'LOW',
  UNVERIFIED: 'UNVERIFIED',
} as const satisfies Record<TrustLevel, TrustLevel>;

/**
 * Dual-model separation: expected domain specification vs. actual observed implementation.
 */
export const MODEL_SIDES = ['EXPECTED', 'ACTUAL'] as const;
export const ModelSideSchema = z.enum(MODEL_SIDES);
export type ModelSide = z.infer<typeof ModelSideSchema>;
export const ModelSide = {
  EXPECTED: 'EXPECTED',
  ACTUAL: 'ACTUAL',
} as const satisfies Record<ModelSide, ModelSide>;

/**
 * Approval workflow states for a discovered or authored `BusinessRule`.
 * `ACTUAL` rules inferred from code start as `PENDING_REVIEW` and never auto-promote
 * to `APPROVED` without human confirmation.
 */
export const RULE_APPROVAL_STATUSES = [
  'DRAFT',
  'PENDING_REVIEW',
  'APPROVED',
  'REJECTED',
  'DEPRECATED',
] as const;
export const RuleApprovalStatusSchema = z.enum(RULE_APPROVAL_STATUSES);
export type RuleApprovalStatus = z.infer<typeof RuleApprovalStatusSchema>;

/**
 * Expected-vs-Actual synchronization states classifying whether documentation
 * and runtime/code implementations agree.
 */
export const RULE_DRIFT_STATUSES = [
  'IN_SYNC',
  'DRIFTED',
  'CONFLICT',
  'MISSING_IN_ACTUAL',
  'UNDOCUMENTED_IN_EXPECTED',
] as const;
export const RuleDriftStatusSchema = z.enum(RULE_DRIFT_STATUSES);
export type RuleDriftStatus = z.infer<typeof RuleDriftStatusSchema>;

/**
 * 8-layer verification oracle taxonomy.
 */
export const ORACLE_LAYERS = [
  'UI',
  'API',
  'CONTRACT',
  'DATABASE',
  'EVENT_CACHE',
  'BUSINESS_INVARIANT',
  'SECURITY_PERMISSION',
  'AI_SEMANTIC',
] as const;
export const OracleLayerSchema = z.enum(ORACLE_LAYERS);
export type OracleLayer = z.infer<typeof OracleLayerSchema>;
export const OracleLayer = {
  UI: 'UI',
  API: 'API',
  CONTRACT: 'CONTRACT',
  DATABASE: 'DATABASE',
  EVENT_CACHE: 'EVENT_CACHE',
  BUSINESS_INVARIANT: 'BUSINESS_INVARIANT',
  SECURITY_PERMISSION: 'SECURITY_PERMISSION',
  AI_SEMANTIC: 'AI_SEMANTIC',
} as const satisfies Record<OracleLayer, OracleLayer>;

/**
 * Priority tier for test cases and oracle assertions.
 */
export const ORACLE_PRIORITIES = ['P0', 'P1', 'P2'] as const;
export const OraclePrioritySchema = z.enum(ORACLE_PRIORITIES);
export type OraclePriority = z.infer<typeof OraclePrioritySchema>;
export const OraclePriority = {
  P0: 'P0',
  P1: 'P1',
  P2: 'P2',
} as const satisfies Record<OraclePriority, OraclePriority>;

/**
 * 9 systematic test-generation strategies.
 */
export const GENERATION_STRATEGIES = [
  'EQUIVALENCE_BOUNDARY',
  'DECISION_TABLE',
  'STATE_TRANSITION',
  'PROPERTY_BASED',
  'WORKFLOW_JOURNEY',
  'CONTRACT_SCHEMA',
  'SECURITY_ABUSE',
  'CONCURRENCY_CHAOS',
  'AI_EXPLORATORY',
] as const;
export const GenerationStrategySchema = z.enum(GENERATION_STRATEGIES);
export type GenerationStrategy = z.infer<typeof GenerationStrategySchema>;
export const GenerationStrategy = {
  EQUIVALENCE_BOUNDARY: 'EQUIVALENCE_BOUNDARY',
  DECISION_TABLE: 'DECISION_TABLE',
  STATE_TRANSITION: 'STATE_TRANSITION',
  PROPERTY_BASED: 'PROPERTY_BASED',
  WORKFLOW_JOURNEY: 'WORKFLOW_JOURNEY',
  CONTRACT_SCHEMA: 'CONTRACT_SCHEMA',
  SECURITY_ABUSE: 'SECURITY_ABUSE',
  CONCURRENCY_CHAOS: 'CONCURRENCY_CHAOS',
  AI_EXPLORATORY: 'AI_EXPLORATORY',
} as const satisfies Record<GenerationStrategy, GenerationStrategy>;

/**
 * 8 autonomous exploration personas.
 */
export const EXPLORATION_PERSONAS = [
  'FIRST_TIME_USER',
  'POWER_USER',
  'IMPATIENT_USER',
  'CHAOS_MONKEY',
  'SECURITY_TESTER',
  'TENANT_BOUNDARY_PROBE',
  'CONCURRENT_OPERATOR',
  'MOBILE_DEGRADED_USER',
] as const;
export const ExplorationPersonaSchema = z.enum(EXPLORATION_PERSONAS);
export type ExplorationPersona = z.infer<typeof ExplorationPersonaSchema>;
export const ExplorationPersona = {
  FIRST_TIME_USER: 'FIRST_TIME_USER',
  POWER_USER: 'POWER_USER',
  IMPATIENT_USER: 'IMPATIENT_USER',
  CHAOS_MONKEY: 'CHAOS_MONKEY',
  SECURITY_TESTER: 'SECURITY_TESTER',
  TENANT_BOUNDARY_PROBE: 'TENANT_BOUNDARY_PROBE',
  CONCURRENT_OPERATOR: 'CONCURRENT_OPERATOR',
  MOBILE_DEGRADED_USER: 'MOBILE_DEGRADED_USER',
} as const satisfies Record<ExplorationPersona, ExplorationPersona>;

/**
 * 10 canonical defect categories.
 */
export const DEFECT_CATEGORIES = [
  'FUNCTIONAL',
  'BUSINESS_RULE_VIOLATION',
  'DATA_INTEGRITY',
  'API_CONTRACT',
  'UI_UX',
  'SECURITY_PERMISSION',
  'CONCURRENCY_RACE',
  'PERFORMANCE_RELIABILITY',
  'INFRA_ENVIRONMENT',
  'AI_HALLUCINATION_DRIFT',
] as const;
export const DefectCategorySchema = z.enum(DEFECT_CATEGORIES);
export type DefectCategory = z.infer<typeof DefectCategorySchema>;
export const DefectCategory = {
  FUNCTIONAL: 'FUNCTIONAL',
  BUSINESS_RULE_VIOLATION: 'BUSINESS_RULE_VIOLATION',
  DATA_INTEGRITY: 'DATA_INTEGRITY',
  API_CONTRACT: 'API_CONTRACT',
  UI_UX: 'UI_UX',
  SECURITY_PERMISSION: 'SECURITY_PERMISSION',
  CONCURRENCY_RACE: 'CONCURRENCY_RACE',
  PERFORMANCE_RELIABILITY: 'PERFORMANCE_RELIABILITY',
  INFRA_ENVIRONMENT: 'INFRA_ENVIRONMENT',
  AI_HALLUCINATION_DRIFT: 'AI_HALLUCINATION_DRIFT',
} as const satisfies Record<DefectCategory, DefectCategory>;

/**
 * Supported orchestration execution modes for `TestRun` records and CLI invocations
 * (`aqa run --mode ...`).
 */
export const RUN_MODES = [
  'FULL',
  'SMOKE',
  'REGRESSION',
  'EXPLORATORY',
  'PR_GATE',
  'CHANGE_IMPACT',
  'SECURITY',
  'CHAOS',
  'MUTATION',
  'AI_EVAL',
  'PROMPT_DRIVEN',
] as const;
export const RunModeSchema = z.enum(RUN_MODES);
export type RunMode = z.infer<typeof RunModeSchema>;
export const RunMode = {
  FULL: 'FULL',
  SMOKE: 'SMOKE',
  REGRESSION: 'REGRESSION',
  EXPLORATORY: 'EXPLORATORY',
  PR_GATE: 'PR_GATE',
  CHANGE_IMPACT: 'CHANGE_IMPACT',
  SECURITY: 'SECURITY',
  CHAOS: 'CHAOS',
  MUTATION: 'MUTATION',
  AI_EVAL: 'AI_EVAL',
  PROMPT_DRIVEN: 'PROMPT_DRIVEN',
} as const satisfies Record<RunMode, RunMode>;

/** Lifecycle execution states of a `TestRun` from queueing through terminal completion. */
export const RUN_STATUSES = [
  'PENDING',
  'QUEUED',
  'RUNNING',
  'COMPLETED',
  'PASSED',
  'FAILED',
  'PARTIAL',
  'CANCELLED',
  'ERROR',
] as const;
export const RunStatusSchema = z.enum(RUN_STATUSES);
export type RunStatus = z.infer<typeof RunStatusSchema>;

/** Final release-gate decision produced by the Release Gate Controller. */
export const RELEASE_VERDICTS = ['ALLOW', 'WARN', 'BLOCK'] as const;
export const ReleaseVerdictSchema = z.enum(RELEASE_VERDICTS);
export type ReleaseVerdict = z.infer<typeof ReleaseVerdictSchema>;
export const ReleaseVerdict = {
  ALLOW: 'ALLOW',
  WARN: 'WARN',
  BLOCK: 'BLOCK',
} as const satisfies Record<ReleaseVerdict, ReleaseVerdict>;

/** Five-tier severity scale shared across defects, anomalies, and blind spots. */
export const SEVERITIES = ['CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'INFO'] as const;
export const SeveritySchema = z.enum(SEVERITIES);
export type Severity = z.infer<typeof SeveritySchema>;

/** Defect triage and lifecycle states tracked from discovery to permanent regression lock-in. */
export const DEFECT_STATUSES = [
  'OPEN',
  'TRIAGED',
  'CONFIRMED',
  'FIXED',
  'REGRESSION_ADDED',
  'WONT_FIX',
  'FALSE_POSITIVE',
  'DUPLICATE',
] as const;
export const DefectStatusSchema = z.enum(DEFECT_STATUSES);
export type DefectStatus = z.infer<typeof DefectStatusSchema>;

/**
 * 14 canonical coverage metric columns persisted on every `CoverageSnapshot` row.
 * Every metric follows the Honest Denominator Rule (undiscovered scope = `0`, never `100`).
 */
export const COVERAGE_METRIC_KEYS = [
  'requirementCoverage',
  'businessRuleCoverage',
  'entityCoverage',
  'stateTransitionCoverage',
  'permissionPolicyCoverage',
  'apiEndpointCoverage',
  'uiRouteCoverage',
  'uiInteractionCoverage',
  'dataBoundaryCoverage',
  'errorPathCoverage',
  'concurrencyScenarioCoverage',
  'securityCheckCoverage',
  'codeChangeImpactCoverage',
  'mutationScore',
] as const;
export type CoverageMetricKey = (typeof COVERAGE_METRIC_KEYS)[number];
export type CoverageMetrics = Record<CoverageMetricKey, number>;

/**
 * Provenance source of a persisted `Defect` record distinguishing autonomous
 * execution discoveries (`AUTO`), manually entered historical incidents (`MANUAL`),
 * and bulk-imported tracker tickets (`IMPORTED`).
 */
export const DEFECT_SOURCES = ['AUTO', 'MANUAL', 'IMPORTED'] as const;
/** Zod validator for {@link DEFECT_SOURCES}. */
export const DefectSourceSchema = z.enum(DEFECT_SOURCES);
/** Union type of supported defect provenance sources. */
export type DefectSource = z.infer<typeof DefectSourceSchema>;
/** Companion enum-like lookup object for {@link DefectSource}. */
export const DefectSource = {
  AUTO: 'AUTO',
  MANUAL: 'MANUAL',
  IMPORTED: 'IMPORTED',
} as const satisfies Record<DefectSource, DefectSource>;

/**
 * Provenance source of a `DefectPattern` record distinguishing built-in platform
 * baselines (`CANONICAL`), human-authored custom patterns (`MANUAL`), and patterns
 * automatically generalized from recurring defects (`LEARNED`).
 */
export const DEFECT_PATTERN_SOURCES = ['CANONICAL', 'MANUAL', 'LEARNED'] as const;
/** Zod validator for {@link DEFECT_PATTERN_SOURCES}. */
export const DefectPatternSourceSchema = z.enum(DEFECT_PATTERN_SOURCES);
/** Union type of supported defect pattern provenance sources. */
export type DefectPatternSource = z.infer<typeof DefectPatternSourceSchema>;
/** Companion enum-like lookup object for {@link DefectPatternSource}. */
export const DefectPatternSource = {
  CANONICAL: 'CANONICAL',
  MANUAL: 'MANUAL',
  LEARNED: 'LEARNED',
} as const satisfies Record<DefectPatternSource, DefectPatternSource>;

/**
 * Six enterprise security and corporate compliance audit domains covering privilege
 * escalation, corporate cryptographic mandates, PII/data privacy, custom governance
 * rules, API hardening, and AI safety controls.
 */
export const SECURITY_DOMAINS = [
  'PRIVILEGE_ESCALATION',
  'CRYPTO_STANDARD',
  'DATA_PRIVACY',
  'CORPORATE_GOVERNANCE',
  'API_SECURITY',
  'AI_SECURITY',
] as const;
/** Zod validator for {@link SECURITY_DOMAINS}. */
export const SecurityDomainSchema = z.enum(SECURITY_DOMAINS);
/** Union type of supported security & corporate compliance audit domains. */
export type SecurityDomain = z.infer<typeof SecurityDomainSchema>;
/** Companion enum-like lookup object for {@link SecurityDomain}. */
export const SecurityDomain = {
  PRIVILEGE_ESCALATION: 'PRIVILEGE_ESCALATION',
  CRYPTO_STANDARD: 'CRYPTO_STANDARD',
  DATA_PRIVACY: 'DATA_PRIVACY',
  CORPORATE_GOVERNANCE: 'CORPORATE_GOVERNANCE',
  API_SECURITY: 'API_SECURITY',
  AI_SECURITY: 'AI_SECURITY',
} as const satisfies Record<SecurityDomain, SecurityDomain>;

/**
 * Eight executable check-engine mechanisms supported by `SecurityComplianceRule`
 * definitions across static code analysis, database schema inspection, and live
 * HTTP/RBAC runtime probing.
 */
export const SECURITY_CHECK_KINDS = [
  'RBAC_MATRIX',
  'CRYPTO_STATIC',
  'CRYPTO_RUNTIME',
  'PII_SCAN',
  'SQL_SCHEMA',
  'HTTP_HEADER_RUNTIME',
  'CODE_REGEX',
  'CUSTOM',
] as const;
/** Zod validator for {@link SECURITY_CHECK_KINDS}. */
export const SecurityCheckKindSchema = z.enum(SECURITY_CHECK_KINDS);
/** Union type of supported security compliance check execution kinds. */
export type SecurityCheckKind = z.infer<typeof SecurityCheckKindSchema>;
/** Companion enum-like lookup object for {@link SecurityCheckKind}. */
export const SecurityCheckKind = {
  RBAC_MATRIX: 'RBAC_MATRIX',
  CRYPTO_STATIC: 'CRYPTO_STATIC',
  CRYPTO_RUNTIME: 'CRYPTO_RUNTIME',
  PII_SCAN: 'PII_SCAN',
  SQL_SCHEMA: 'SQL_SCHEMA',
  HTTP_HEADER_RUNTIME: 'HTTP_HEADER_RUNTIME',
  CODE_REGEX: 'CODE_REGEX',
  CUSTOM: 'CUSTOM',
} as const satisfies Record<SecurityCheckKind, SecurityCheckKind>;

/**
 * Three-state compliance verdict assigned both to individual security findings and
 * to an overall `SecurityAuditRun` evaluation.
 */
export const SECURITY_AUDIT_VERDICTS = ['PASS', 'WARN', 'FAIL'] as const;
/** Zod validator for {@link SECURITY_AUDIT_VERDICTS}. */
export const SecurityAuditVerdictSchema = z.enum(SECURITY_AUDIT_VERDICTS);
/** Union type of supported security audit verdicts. */
export type SecurityAuditVerdict = z.infer<typeof SecurityAuditVerdictSchema>;
/** Companion enum-like lookup object for {@link SecurityAuditVerdict}. */
export const SecurityAuditVerdict = {
  PASS: 'PASS',
  WARN: 'WARN',
  FAIL: 'FAIL',
} as const satisfies Record<SecurityAuditVerdict, SecurityAuditVerdict>;

/**
 * Four-tier actionable severity scale enforced on `SecurityComplianceRule` policies
 * and emitted `SecurityFinding` items (`CRITICAL` through `LOW`).
 */
export const SECURITY_SEVERITIES = ['CRITICAL', 'HIGH', 'MEDIUM', 'LOW'] as const;
/** Zod validator for {@link SECURITY_SEVERITIES}. */
export const SecuritySeveritySchema = z.enum(SECURITY_SEVERITIES);
/** Union type of security rule and finding severity tiers. */
export type SecuritySeverity = z.infer<typeof SecuritySeveritySchema>;
/** Companion enum-like lookup object for {@link SecuritySeverity}. */
export const SecuritySeverity = {
  CRITICAL: 'CRITICAL',
  HIGH: 'HIGH',
  MEDIUM: 'MEDIUM',
  LOW: 'LOW',
} as const satisfies Record<SecuritySeverity, SecuritySeverity>;

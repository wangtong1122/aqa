import { z } from 'zod';
import {
  SecurityAuditVerdictSchema,
  SecurityCheckKindSchema,
  SecurityDomainSchema,
  SecuritySeveritySchema,
  type SecurityAuditVerdict,
  type SecurityCheckKind,
  type SecurityDomain,
  type SecuritySeverity,
} from './enums';

/**
 * Zod contract for authoring, seeding, or updating an extensible corporate
 * `SecurityComplianceRule` persisted in PostgreSQL (`SecurityComplianceRule` model).
 *
 * Supports all 6 security/compliance domains (`PRIVILEGE_ESCALATION`,
 * `CRYPTO_STANDARD`, `DATA_PRIVACY`, `CORPORATE_GOVERNANCE`, `API_SECURITY`,
 * `AI_SECURITY`) and all 8 executable check kinds (`RBAC_MATRIX`, `CRYPTO_STATIC`,
 * `CRYPTO_RUNTIME`, `PII_SCAN`, `SQL_SCHEMA`, `HTTP_HEADER_RUNTIME`, `CODE_REGEX`,
 * `CUSTOM`).
 */
export const SecurityComplianceRuleInputSchema = z.object({
  /** Project-unique rule identifier (e.g. `SEC-PRIV-001`, `CORP-CRYPTO-002`). */
  code: z.string().trim().min(1, 'Rule code is required').max(120),
  /** Human-readable policy title displayed in compliance catalogs and audit reports. */
  name: z.string().trim().min(1, 'Rule name is required').max(240),
  /** Security or corporate governance domain to which this rule belongs. */
  domain: SecurityDomainSchema,
  /** Check-engine mechanism responsible for executing this rule. */
  checkKind: SecurityCheckKindSchema,
  /** Actionable severity tier (`CRITICAL | HIGH | MEDIUM | LOW`); defaults to `HIGH`. */
  severity: SecuritySeveritySchema.default('HIGH'),
  /** Optional corporate or regulatory standard citation (e.g. `公司数据安全加解密规范 §3.2`). */
  standardRef: z.string().trim().max(240).optional(),
  /** Detailed compliance rationale, scope, and non-compliance risk description. */
  description: z.string().trim().optional(),
  /**
   * Check-kind-specific declarative JSON configuration payload (for example:
   * forbidden crypto algorithms, regex rules, RBAC role-endpoint matrix expectations,
   * required HTTP security headers, or PII column/field matchers).
   */
  configJson: z.record(z.unknown()).default({}),
  /** Concrete engineering remediation guidance for resolving violations of this rule. */
  remediation: z.string().trim().optional(),
  /** Whether the rule is seeded as an official built-in baseline; defaults to `false`. */
  builtIn: z.boolean().default(false),
  /** Whether the rule is currently enabled for scheduled and on-demand audits. */
  enabled: z.boolean().default(true),
});

/**
 * Unvalidated input shape for creating or updating a `SecurityComplianceRule`
 * prior to Zod default expansion.
 */
export type SecurityComplianceRuleInput = z.input<typeof SecurityComplianceRuleInputSchema>;

/**
 * Normalized and defaulted `SecurityComplianceRule` payload returned by
 * {@link SecurityComplianceRuleInputSchema.parse}.
 */
export type SecurityComplianceRuleParsed = z.output<typeof SecurityComplianceRuleInputSchema>;

/**
 * Structured single-check finding emitted during a `SecurityAuditRun` and persisted
 * inside `SecurityAuditRun.findingsJson`.
 *
 * Captures both static analysis evidence (`filePath`, `lineNumber`) and live runtime
 * security probe telemetry (`actorRole`, `endpoint`, `httpStatus`) while preserving
 * redacted evidence snippets and actionable remediation steps.
 */
export interface SecurityFinding {
  /** Unique finding identifier within its parent audit run. */
  id: string;
  /** Optional database ID of the `SecurityComplianceRule` that generated this finding. */
  ruleId?: string;
  /** Canonical rule code (e.g. `CORP-CRYPTO-001`, `SEC-PRIV-002`). */
  ruleCode: string;
  /** Human-readable name of the evaluated compliance rule. */
  ruleName: string;
  /** Compliance domain under which this check was evaluated. */
  domain: SecurityDomain;
  /** Check-engine mechanism that produced this finding. */
  checkKind: SecurityCheckKind;
  /** Actionable severity tier (`CRITICAL | HIGH | MEDIUM | LOW`). */
  severity: SecuritySeverity;
  /** Individual check evaluation verdict (`PASS | WARN | FAIL`). */
  status: SecurityAuditVerdict;
  /** Optional corporate or regulatory standard section reference. */
  standardRef?: string;
  /** Short finding headline summarizing the pass/warn/fail outcome. */
  title: string;
  /** Detailed diagnostic narrative explaining why the target passed or violated the rule. */
  description: string;
  /** Inspected target resource (endpoint, source path, SQL table.column, or actor/role). */
  target?: string;
  /** Relative or absolute repository file path for static/regex/crypto findings. */
  filePath?: string;
  /** 1-based source line number within {@link filePath} when applicable. */
  lineNumber?: number;
  /** Redacted evidence excerpt (code line, HTTP header, SQL definition); never raw secrets. */
  evidence?: string;
  /** Recommended remediation guidance for engineering follow-up. */
  remediation?: string;
  /** Tested actor role or persona for `RBAC_MATRIX` privilege-escalation checks. */
  actorRole?: string;
  /** Probed HTTP method and path for runtime API/header/crypto checks. */
  endpoint?: string;
  /** Observed HTTP response status code for runtime security probes. */
  httpStatus?: number;
  /** Extensible check-specific structured telemetry payload. */
  metadata?: Record<string, unknown>;
}

/**
 * Zod runtime validator for {@link SecurityFinding} records stored in
 * `SecurityAuditRun.findingsJson` and returned by security audit endpoints.
 */
export const SecurityFindingSchema = z.object({
  id: z.string().min(1),
  ruleId: z.string().min(1).optional(),
  ruleCode: z.string().min(1),
  ruleName: z.string().min(1),
  domain: SecurityDomainSchema,
  checkKind: SecurityCheckKindSchema,
  severity: SecuritySeveritySchema,
  status: SecurityAuditVerdictSchema,
  standardRef: z.string().optional(),
  title: z.string().min(1),
  description: z.string(),
  target: z.string().optional(),
  filePath: z.string().optional(),
  lineNumber: z.number().int().positive().optional(),
  evidence: z.string().optional(),
  remediation: z.string().optional(),
  actorRole: z.string().optional(),
  endpoint: z.string().optional(),
  httpStatus: z.number().int().min(100).max(599).optional(),
  metadata: z.record(z.unknown()).optional(),
});

/**
 * Severity distribution of non-passing security findings (`WARN` and/or `FAIL`)
 * aggregated for release-gate scoring and executive dashboards.
 */
export interface SecuritySeverityBreakdown {
  /** Number of `CRITICAL` severity findings. */
  CRITICAL: number;
  /** Number of `HIGH` severity findings. */
  HIGH: number;
  /** Number of `MEDIUM` severity findings. */
  MEDIUM: number;
  /** Number of `LOW` severity findings. */
  LOW: number;
}

/** Zod validator for {@link SecuritySeverityBreakdown}. */
export const SecuritySeverityBreakdownSchema = z.object({
  CRITICAL: z.number().int().min(0),
  HIGH: z.number().int().min(0),
  MEDIUM: z.number().int().min(0),
  LOW: z.number().int().min(0),
});

/**
 * Per-domain compliance scorecard aggregating check outcomes and weighted
 * compliance percentage for a single {@link SecurityDomain}.
 */
export interface SecurityDomainSummary {
  /** Security/compliance domain summarized by this row. */
  domain: SecurityDomain;
  /** Total checks executed within this domain. */
  totalChecks: number;
  /** Number of checks in this domain with `PASS` verdict. */
  passedChecks: number;
  /** Number of checks in this domain with `WARN` verdict. */
  warningChecks: number;
  /** Number of checks in this domain with `FAIL` verdict. */
  failedChecks: number;
  /** Compliance score for this domain on a `0..100` percentage scale. */
  complianceScore: number;
  /** Rolled-up domain verdict (`PASS | WARN | FAIL`). */
  verdict: SecurityAuditVerdict;
}

/** Zod validator for {@link SecurityDomainSummary}. */
export const SecurityDomainSummarySchema = z.object({
  domain: SecurityDomainSchema,
  totalChecks: z.number().int().min(0),
  passedChecks: z.number().int().min(0),
  warningChecks: z.number().int().min(0),
  failedChecks: z.number().int().min(0),
  complianceScore: z.number().min(0).max(100),
  verdict: SecurityAuditVerdictSchema,
});

/**
 * Aggregated compliance audit summary persisted into `SecurityAuditRun.summaryJson`
 * and rendered across Console Web Security Compliance dashboards, CLI reports,
 * and Release Gate evaluations.
 */
export interface SecurityAuditSummary {
  /** Optional database ID of the persisted `SecurityAuditRun`. */
  auditRunId?: string;
  /** Optional database ID of the audited `Project`. */
  projectId?: string;
  /** Optional linked `TestRun.id` when the security audit ran inside a campaign. */
  testRunId?: string | null;
  /** Final overall compliance verdict (`PASS | WARN | FAIL`). */
  verdict: SecurityAuditVerdict;
  /** Overall compliance score on a `0..100` percentage scale. */
  complianceScore: number;
  /** Total compliance checks evaluated across all audited domains. */
  totalChecks: number;
  /** Number of evaluated checks with `PASS` verdict. */
  passedChecks: number;
  /** Number of evaluated checks with `WARN` verdict. */
  warningChecks: number;
  /** Number of evaluated checks with `FAIL` verdict. */
  failedChecks: number;
  /** Non-passing finding counts grouped by severity tier. */
  severityBreakdown: SecuritySeverityBreakdown;
  /** Per-domain check counts, compliance percentages, and verdicts. */
  domainBreakdown: SecurityDomainSummary[];
  /** Distinct security domains included in this audit run. */
  auditedDomains: SecurityDomain[];
  /** Optional executive highlights of the highest-impact security risks discovered. */
  topRisks?: string[];
  /** Optional ISO-8601 timestamp marking audit start. */
  startedAt?: string;
  /** Optional ISO-8601 timestamp marking audit completion. */
  finishedAt?: string;
  /** Optional total audit execution duration in milliseconds. */
  durationMs?: number;
}

/**
 * Zod runtime validator for {@link SecurityAuditSummary} payloads persisted in
 * `SecurityAuditRun.summaryJson` and served by security audit API endpoints.
 */
export const SecurityAuditSummarySchema = z.object({
  auditRunId: z.string().min(1).optional(),
  projectId: z.string().min(1).optional(),
  testRunId: z.string().min(1).nullable().optional(),
  verdict: SecurityAuditVerdictSchema,
  complianceScore: z.number().min(0).max(100),
  totalChecks: z.number().int().min(0),
  passedChecks: z.number().int().min(0),
  warningChecks: z.number().int().min(0),
  failedChecks: z.number().int().min(0),
  severityBreakdown: SecuritySeverityBreakdownSchema,
  domainBreakdown: z.array(SecurityDomainSummarySchema),
  auditedDomains: z.array(SecurityDomainSchema),
  topRisks: z.array(z.string()).optional(),
  startedAt: z.string().optional(),
  finishedAt: z.string().optional(),
  durationMs: z.number().int().min(0).optional(),
});

/**
 * Zod contract for on-demand security & corporate compliance audit trigger
 * requests (`POST /api/v1/projects/:id/security/audit` or CLI `aqa security audit`).
 */
export const SecurityAuditTriggerInputSchema = z.object({
  /** Optional subset of domains to audit; defaults to all enabled rule domains. */
  domains: z.array(SecurityDomainSchema).optional(),
  /** Optional explicit list of `SecurityComplianceRule.id` or `code` filters. */
  ruleCodes: z.array(z.string().trim().min(1)).optional(),
  /** Optional `TestRun.id` to associate with the resulting `SecurityAuditRun`. */
  testRunId: z.string().trim().min(1).optional(),
  /** Whether live runtime probes (RBAC matrix, HTTP headers, runtime crypto) should run. */
  includeRuntimeChecks: z.boolean().default(true),
  /** Whether to auto-create/deduplicate `Defect` records for `CRITICAL`/`HIGH` failures. */
  syncDefects: z.boolean().default(false),
});

/** Unvalidated security audit trigger request payload. */
export type SecurityAuditTriggerInput = z.input<typeof SecurityAuditTriggerInputSchema>;
/** Validated and defaulted security audit trigger request payload. */
export type SecurityAuditTriggerParsed = z.output<typeof SecurityAuditTriggerInputSchema>;

// Compile-time bidirectional drift guards ensuring explicit interfaces stay
// structurally identical to their Zod runtime validators without emitting JS.
type AssertExact<A, B> = [A] extends [B] ? ([B] extends [A] ? true : never) : never;
type AssertTrue<T extends true> = T;
type CheckSecurityFinding = AssertTrue<
  AssertExact<SecurityFinding, z.infer<typeof SecurityFindingSchema>>
>;
type CheckSecuritySeverityBreakdown = AssertTrue<
  AssertExact<SecuritySeverityBreakdown, z.infer<typeof SecuritySeverityBreakdownSchema>>
>;
type CheckSecurityDomainSummary = AssertTrue<
  AssertExact<SecurityDomainSummary, z.infer<typeof SecurityDomainSummarySchema>>
>;
type CheckSecurityAuditSummary = AssertTrue<
  AssertExact<SecurityAuditSummary, z.infer<typeof SecurityAuditSummarySchema>>
>;
// Ensure type checks are evaluated by TypeScript without exporting internal types.
type SecurityContractAlignment = [
  CheckSecurityFinding,
  CheckSecuritySeverityBreakdown,
  CheckSecurityDomainSummary,
  CheckSecurityAuditSummary,
];
void (null as unknown as SecurityContractAlignment);

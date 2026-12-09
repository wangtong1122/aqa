import { z } from 'zod';
import {
  DefectCategorySchema,
  DefectPatternSourceSchema,
  DefectSourceSchema,
  DefectStatusSchema,
  OracleLayerSchema,
  SeveritySchema,
} from './enums';

/**
 * Flexible timestamp schema accepted for historical defect occurrence dates.
 * Supports ISO-8601 datetime strings, `YYYY-MM-DD` calendar dates, or native
 * JavaScript `Date` instances so REST JSON clients and internal callers interoperate cleanly.
 */
const HistoricalTimestampSchema = z.union([z.date(), z.string().trim().min(1)]);

/**
 * Zod contract for creating or importing a manual historical defect record into
 * the Autonomous QA Platform recurrence-prevention closed-loop.
 *
 * Captures human-reported incident metadata (`reportedBy`, `affectedModule`,
 * `occurredAt`, `preventionRule`), optional reproduction evidence (`reproSteps`,
 * `shrunkReproDsl`, `apiEndpoint`, `suspectedFiles`), and closed-loop automation
 * switches (`autoLearnPattern`, `autoGenerateRegression`).
 */
export const ManualDefectInputSchema = z.object({
  /** Concise historical defect headline displayed in defect lists and reports. */
  title: z.string().trim().min(1, 'Defect title is required').max(300),
  /** Detailed incident background, business impact, or triage narrative. */
  description: z.string().trim().optional(),
  /** Canonical 10-category defect classification; defaults to `FUNCTIONAL`. */
  category: DefectCategorySchema.default('FUNCTIONAL'),
  /** Five-tier impact severity (`CRITICAL`..`INFO`); defaults to `HIGH`. */
  severity: SeveritySchema.default('HIGH'),
  /** Initial defect lifecycle status; defaults to `OPEN`. */
  status: DefectStatusSchema.default('OPEN'),
  /** Provenance source (`MANUAL` for UI/API entry, `IMPORTED` for bulk sync). */
  source: DefectSourceSchema.default('MANUAL'),
  /** Name, handle, or email of the engineer/QA owner who reported the incident. */
  reportedBy: z.string().trim().min(1).max(120).optional(),
  /** Actionable prevention rule or guardrail intended to stop future recurrence. */
  preventionRule: z.string().trim().optional(),
  /** Target business module, microservice, or route prefix impacted by the defect. */
  affectedModule: z.string().trim().min(1).max(200).optional(),
  /** Historical timestamp or calendar date when the production/QA defect occurred. */
  occurredAt: HistoricalTimestampSchema.optional(),
  /** Verification oracle layer best positioned to catch regressions of this defect. */
  oracleLayer: OracleLayerSchema.optional(),
  /** Specification of expected compliant system behavior. */
  expectedBehavior: z.string().trim().optional(),
  /** Specification of observed defective runtime or data behavior. */
  actualBehavior: z.string().trim().optional(),
  /** Confirmed or suspected engineering root cause analysis. */
  rootCause: z.string().trim().optional(),
  /** Ordered human-readable reproduction steps persisted into `rawStepsJson`. */
  reproSteps: z.array(z.string().trim().min(1)).optional(),
  /** Optional minimal executable Test DSL YAML reproduction snippet. */
  shrunkReproDsl: z.string().optional(),
  /** Optional CLI, HTTP curl, or test runner command to reproduce the defect. */
  reproCommand: z.string().trim().optional(),
  /** Optional HTTP method and endpoint path (e.g. `POST /api/v1/billing/export`). */
  apiEndpoint: z.string().trim().optional(),
  /** Affected RBAC roles or test personas persisted into `affectedActorsJson`. */
  affectedActors: z.array(z.string().trim().min(1)).optional(),
  /** Suspected source file paths or symbol references persisted into `suspectedCodeJson`. */
  suspectedFiles: z.array(z.string().trim().min(1)).optional(),
  /** External evidence links (postmortems, screenshots, log snapshots, ticket URLs). */
  evidenceUris: z.array(z.string().trim().min(1)).optional(),
  /** Optional explicit association with an existing `DefectPattern` record ID. */
  defectPatternId: z.string().trim().min(1).optional(),
  /** Optional deterministic deduplication fingerprint (auto-computed if omitted). */
  fingerprint: z.string().trim().min(1).optional(),
  /** Optional external issue tracker identifier (e.g. Jira/TAPD/GitHub key). */
  externalIssueId: z.string().trim().max(120).optional(),
  /** Optional free-form labels stored in triage/import metadata. */
  tags: z.array(z.string().trim().min(1)).optional(),
  /** Whether creation should automatically match or learn a reusable `DefectPattern`. */
  autoLearnPattern: z.boolean().default(true),
  /** Whether creation should automatically synthesize a frozen regression `TestCase`. */
  autoGenerateRegression: z.boolean().default(true),
});

/**
 * Unvalidated input contract accepted by manual historical defect creation endpoints
 * and engine methods prior to Zod default expansion.
 */
export type ManualDefectInput = z.input<typeof ManualDefectInputSchema>;

/**
 * Normalized and defaulted manual defect payload returned by
 * {@link ManualDefectInputSchema.parse}.
 */
export type ManualDefectParsed = z.output<typeof ManualDefectInputSchema>;

/**
 * Zod contract for bulk-importing historical defect records (e.g. from CSV/JSON
 * exports of Jira, TAPD, or incident postmortems) in a single atomic request.
 */
export const ManualDefectBatchImportSchema = z.object({
  /** Batch of historical defect payloads (1 to 500 entries per import call). */
  items: z.array(ManualDefectInputSchema).min(1).max(500),
  /** Default provenance applied to rows that omit `source`; defaults to `IMPORTED`. */
  defaultSource: DefectSourceSchema.default('IMPORTED'),
  /** Fallback reporter identity applied when an individual row omits `reportedBy`. */
  defaultReportedBy: z.string().trim().min(1).max(120).optional(),
});

/** Unvalidated bulk historical defect import payload. */
export type ManualDefectBatchImportInput = z.input<typeof ManualDefectBatchImportSchema>;
/** Validated and defaulted bulk historical defect import payload. */
export type ManualDefectBatchImportParsed = z.output<typeof ManualDefectBatchImportSchema>;

/**
 * Zod contract for authoring or updating a custom/learned `DefectPattern` that
 * powers cross-project defect classification, prevention guidance, and homologous
 * risk scanning across the Knowledge Graph.
 */
export const ManualDefectPatternInputSchema = z.object({
  /** Human-readable name of the recurring defect pattern. */
  name: z.string().trim().min(1, 'Pattern name is required').max(200),
  /**
   * Project-unique pattern signature key (e.g. `PAT_MANUAL_SQL_ZERO_DIV`).
   * Optional on creation so backend services may derive a deterministic slug from `name`.
   */
  signature: z.string().trim().min(1).max(160).optional(),
  /** Canonical 10-category defect classification; defaults to `FUNCTIONAL`. */
  category: DefectCategorySchema.default('FUNCTIONAL'),
  /** Detailed explanation of the failure mechanism and triggering preconditions. */
  description: z.string().trim().optional(),
  /** Reusable diagnostic template accelerating root-cause localization for matching defects. */
  rootCauseTemplate: z.string().trim().optional(),
  /** Mandatory engineering or test prevention rule enforced to stop recurrence. */
  preventionRule: z.string().trim().optional(),
  /** Pattern provenance (`CANONICAL | MANUAL | LEARNED`); defaults to `MANUAL`. */
  source: DefectPatternSourceSchema.default('MANUAL'),
  /** Toggle controlling whether this pattern participates in classification & scans. */
  enabled: z.boolean().default(true),
  /** Optional keyword or regex matcher hints persisted inside `metadataJson`. */
  keywords: z.array(z.string().trim().min(1)).optional(),
  /** Optional business module or path scope hints persisted inside `metadataJson`. */
  affectedModules: z.array(z.string().trim().min(1)).optional(),
  /** Optional default severity assigned when homologous risks match this pattern. */
  severityDefault: SeveritySchema.optional(),
  /** Optional reusable Test DSL template used to generate preventive regression cases. */
  regressionTemplateDsl: z.string().optional(),
  /** Optional extensible key-value metadata persisted into `DefectPattern.metadataJson`. */
  metadata: z.record(z.unknown()).optional(),
});

/**
 * Unvalidated input contract for creating or editing a custom `DefectPattern`
 * prior to Zod default expansion.
 */
export type ManualDefectPatternInput = z.input<typeof ManualDefectPatternInputSchema>;

/**
 * Normalized and defaulted custom defect pattern payload returned by
 * {@link ManualDefectPatternInputSchema.parse}.
 */
export type ManualDefectPatternParsed = z.output<typeof ManualDefectPatternInputSchema>;

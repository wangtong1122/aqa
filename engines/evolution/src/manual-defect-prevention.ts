/**
 * @module @aqa/engine-evolution/manual-defect-prevention
 *
 * Manual Historical Defect Entry, Batch Import, Custom Defect Pattern Management,
 * and Recurrence-Prevention Closed-Loop Automation.
 *
 * Closed-loop workflow executed whenever a historical bug or postmortem is recorded:
 * 1. **Validate & Normalize**: Parses input through `ManualDefectInputSchema`
 *    (supporting friendly REST/UI aliases like `affectedEndpoint`, `reproDslYaml`,
 *    `autoCreatePattern`, and `autoHomologousScan`), computes a deterministic
 *    SHA-256 fingerprint, and deduplicates existing rows cleanly.
 * 2. **Pattern Memory (`DefectPattern`)**: Upserts a `source: 'MANUAL'`,
 *    `enabled: true` reusable `DefectPattern` carrying the team's `preventionRule`
 *    and `rootCauseTemplate` so future test generation and triage leverage it.
 * 3. **Permanent Regression Guard (`REG_*` `TestCase`)**: Compiles caller-provided
 *    `reproDslYaml` OR synthesizes an executable Unified Test DSL regression case
 *    with automatic `actor.login` auth injection and SHA-256 `frozenExpectationHash`
 *    (`isRegression: true`).
 * 4. **Homologous Risk Sweep (`HOM_*` `TestCase`)**: Scans the Knowledge Graph for
 *    sibling endpoints/routes matching the affected module/category and persists
 *    collision-free homologous probe cases so identical bugs cannot recur elsewhere.
 */
import { createHash } from 'node:crypto';
import { parse as parseYaml } from 'yaml';
import {
  type Defect,
  type DefectPattern,
  type Prisma,
  type PrismaClient,
  type TestCase,
} from '@aqa/database';
import { compileTestDsl } from '@aqa/dsl-compiler';
import {
  ManualDefectBatchImportSchema,
  ManualDefectInputSchema,
  ManualDefectPatternInputSchema,
  type DefectCategory,
  type DefectSource,
  type ManualDefectInput,
  type ManualDefectPatternInput,
  type TargetProfile,
} from '@aqa/shared-types';
import {
  parseTestDsl,
  serializeTestDslToYaml,
  type TestAssertionSpec,
  type TestDslDocument,
  type TestStep,
} from '@aqa/test-dsl';

/**
 * Input contract accepted by `recordManualHistoricalDefect`, extending
 * `ManualDefectInput` with project scope, UI/API field aliases, and target profile.
 */
export interface RecordManualHistoricalDefectInput extends ManualDefectInput {
  /** Owning `Project.id` in PostgreSQL. */
  projectId: string;
  /** Alias for `ManualDefectInput.apiEndpoint` (e.g. `GET /company-api/finops/contract-info/list`). */
  affectedEndpoint?: string;
  /** Alias for `ManualDefectInput.shrunkReproDsl` accepting Unified Test DSL YAML. */
  reproDslYaml?: string;
  /** Alias for `ManualDefectInput.autoLearnPattern`; defaults to `true`. */
  autoCreatePattern?: boolean;
  /** Whether to trigger Knowledge Graph homologous risk scanning (`HOM_*`); defaults to `true`. */
  autoHomologousScan?: boolean;
  /** Optional `TargetProfile` used to prepend authenticated `actor.login` steps cleanly. */
  targetProfile?: TargetProfile;
  /** When `false`, skips Prisma reads/writes for fast offline unit testing. */
  persist?: boolean;
}

/**
 * Result returned by `recordManualHistoricalDefect` exposing every artifact
 * produced across the 3-step recurrence-prevention closed loop.
 */
export interface RecordManualHistoricalDefectResult {
  /** Persisted (or synthesized offline) `Defect` record (`source: MANUAL | IMPORTED`). */
  defect: Defect;
  /** Linked or newly upserted `DefectPattern` when `autoCreatePattern !== false`. */
  defectPattern?: DefectPattern | null;
  /** Compiled & persisted permanent `REG_*` `TestCase` (`isRegression: true`). */
  regressionTestCase?: TestCase | null;
  /** Persisted collision-free `HOM_*` homologous risk probe `TestCase` records. */
  homologousCases: TestCase[];
  /** `true` when an identical `(projectId, fingerprint)` historical defect already existed. */
  deduplicated: boolean;
}

/**
 * Batch import input accepted by `batchImportHistoricalDefects`: supports raw
 * item arrays, structured `{ items }`, `{ format: 'json' | 'yaml', content }`,
 * or a raw JSON/YAML string directly.
 */
export type BatchImportHistoricalDefectsPayload =
  | readonly ManualDefectInput[]
  | {
      items: readonly ManualDefectInput[];
      defaultSource?: DefectSource;
      defaultReportedBy?: string;
    }
  | {
      format?: 'json' | 'yaml';
      content: string;
      defaultSource?: DefectSource;
      defaultReportedBy?: string;
    }
  | string;

/**
 * Optional execution context forwarded to every item during batch import.
 */
export interface BatchImportHistoricalDefectsOptions {
  /** Fallback provenance source (`IMPORTED` by default). */
  defaultSource?: DefectSource;
  /** Fallback reporter identity applied when an individual entry omits `reportedBy`. */
  defaultReportedBy?: string;
  /** Target SUT profile forwarded into regression/homologous DSL synthesis. */
  targetProfile?: TargetProfile;
  /** When `false`, validates and synthesizes artifacts without writing to Prisma. */
  persist?: boolean;
}

/**
 * Aggregated batch import outcome returned by `batchImportHistoricalDefects`.
 */
export interface BatchImportHistoricalDefectsResult {
  /** Total entries parsed from the batch payload. */
  total: number;
  /** Number of brand-new historical defects persisted. */
  imported: number;
  /** Number of duplicate entries merged into existing historical defects. */
  deduplicated: number;
  /** Count of unique `DefectPattern`s created or updated. */
  patternsCreated: number;
  /** Count of permanent `REG_*` regression `TestCase`s generated/linked. */
  regressionCasesGenerated: number;
  /** Count of collision-free `HOM_*` homologous risk `TestCase`s generated. */
  homologousCasesGenerated: number;
  /** Recorded/merged `Defect` rows in input order. */
  defects: Defect[];
  /** Per-row validation or persistence errors when partial failures occur. */
  errors: Array<{ index: number; title?: string; error: string }>;
}

/**
 * Mutable fields accepted by `updateDefectPattern`.
 * Supports toggling active participation (`enabled`) and refining prevention
 * guardrails without changing a pattern's immutable `signature`.
 */
export interface UpdateDefectPatternPatch {
  /** Updated human-readable pattern title. */
  name?: string;
  /** Updated canonical defect taxonomy category. */
  category?: DefectCategory;
  /** Updated detailed failure-mechanism explanation. */
  description?: string | null;
  /** Updated reusable root-cause localization template. */
  rootCauseTemplate?: string | null;
  /** Updated actionable engineering or test prevention rule. */
  preventionRule?: string | null;
  /** Enables or disables this pattern across triage, homologous scans, and test generation. */
  enabled?: boolean;
  /** Extensible metadata keys merged atop `DefectPattern.metadataJson`. */
  metadata?: Record<string, unknown>;
}

/**
 * Project-wide Historical Defect Recurrence-Prevention summary rendered in
 * `DefectsView.vue`, Executive Reports, and Cockpit telemetry.
 */
export interface HistoricalDefectPreventionSummary {
  /** Total persisted defects across all provenance sources (`AUTO + MANUAL + IMPORTED`). */
  totalHistoricalDefects: number;
  /** Defects discovered autonomously during test runs (`source = 'AUTO'`). */
  autoDefects: number;
  /** Defects manually authored by QA/engineering teams (`source = 'MANUAL'`). */
  manualDefects: number;
  /** Defects bulk-imported from postmortems/issue trackers (`source = 'IMPORTED'`). */
  importedDefects: number;
  /** Count of enabled `DefectPattern`s actively participating in prevention & generation. */
  activePatterns: number;
  /** Count of human-authored custom patterns (`source = 'MANUAL'`). */
  manualPatterns: number;
  /** Count of built-in canonical patterns (`source = 'CANONICAL'`). */
  canonicalPatterns: number;
  /** Count of auto-learned patterns (`source = 'LEARNED'`). */
  learnedPatterns: number;
  /** Count of active permanent regression guard cases (`isRegression = true`). */
  regressionCasesCount: number;
  /** Percentage (`0..100`) of executed regression cases whose latest execution passed. */
  regressionVerifiedPassRate: number;
  /** Count of active homologous risk probe cases (`code LIKE 'HOM_%'`). */
  homologousCasesCount: number;
  /** Most recent 10 manually entered or imported historical defects. */
  recentManualDefects: Array<{
    id: string;
    title: string;
    category: string;
    severity: string;
    status: string;
    source: string;
    reportedBy: string | null;
    affectedModule: string | null;
    preventionRule: string | null;
    occurredAt: Date | null;
    regressionTestCaseId: string | null;
    defectPatternId: string | null;
    createdAt: Date;
  }>;
}

/** Callback signature delegating homologous Knowledge Graph scanning back to `QualityEvolutionEngine`. */
export type HomologousScanDelegate = (
  projectId: string,
  defectCategory: DefectCategory,
  options?: {
    affectedModule?: string;
    scopeFingerprint?: string;
    targetProfile?: TargetProfile;
    maxTargets?: number;
  }
) => Promise<{
  generatedTests: Array<{
    code: string;
    name: string;
    frozenExpectationHash: string;
    dslYaml: string;
    dsl: TestDslDocument;
  }>;
}>;

/** Normalizes arbitrary strings into clean uppercase identifier tokens. */
function slugifyIdentifier(raw: string, maxLen = 28): string {
  return raw
    .toUpperCase()
    .replace(/[^A-Z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .slice(0, maxLen);
}

/**
 * Parses an optional HTTP method + path specification (e.g. `POST /company-api/finops/x`
 * or `/company-api/finops/x`) into normalized `{ method, path }`.
 */
function parseEndpointSpec(raw?: string): { method: string; path?: string } {
  if (!raw || !raw.trim()) return { method: 'GET', path: undefined };
  const trimmed = raw.trim();
  const m = /^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s*[:\s]\s*(.+)$/i.exec(trimmed);
  if (m) {
    const p = m[2].trim();
    return {
      method: m[1].toUpperCase(),
      path: p.startsWith('/') || /^https?:\/\//i.test(p) ? p : `/${p}`,
    };
  }
  return {
    method: 'GET',
    path: trimmed.startsWith('/') || /^https?:\/\//i.test(trimmed) ? trimmed : `/${trimmed}`,
  };
}

/**
 * Selects the primary authenticated actor from `TargetProfile` so synthesized
 * historical regression tests execute with live sessions rather than hitting 401.
 */
function pickPrimaryAuthActor(targetProfile?: TargetProfile): {
  id: string;
  role: string;
  tenantId?: string;
} | undefined {
  if (!targetProfile?.actors?.length) return undefined;
  const authActor = targetProfile.actors.find(
    (a) => a.authStrategy && a.authStrategy.type !== 'none'
  );
  if (!authActor) return undefined;
  return {
    id: authActor.id,
    role: authActor.role,
    tenantId: authActor.tenantId,
  };
}

/**
 * Resolves a safe fallback probe path from `TargetProfile` when a manually
 * recorded historical defect omits an explicit `affectedEndpoint`/`apiEndpoint`.
 */
function resolveFallbackProbePath(
  affectedModule?: string,
  targetProfile?: TargetProfile
): string {
  if (affectedModule && affectedModule.trim().startsWith('/')) {
    return affectedModule.trim();
  }
  const apiEp = targetProfile?.endpoints.find((e) => e.kind === 'api');
  if (apiEp?.healthPath) {
    return apiEp.healthPath.startsWith('/') ? apiEp.healthPath : `/${apiEp.healthPath}`;
  }
  return '/api/v1/health';
}

/**
 * Builds an executable permanent `REG_*` Unified Test DSL document for a manually
 * recorded historical defect, either compiling caller-provided `reproDslYaml` or
 * synthesizing an authenticated API verification plan.
 */
function buildHistoricalRegressionDsl(params: {
  fingerprint: string;
  title: string;
  category: DefectCategory;
  severity: string;
  oracleLayer?: string;
  affectedModule?: string;
  apiEndpoint?: string;
  preventionRule?: string;
  rootCause?: string;
  reproDslYaml?: string;
  targetProfile?: TargetProfile;
}): TestDslDocument {
  const regCode = `REG_${params.fingerprint.slice(0, 12).toUpperCase()}`;
  const cleanTitle = params.title.replace(/^\[Regression\]\s*/i, '').trim();

  // If the engineer supplied a custom repro DSL YAML, parse & seal it as REG_*
  if (params.reproDslYaml && params.reproDslYaml.trim().length > 0) {
    const parsedDoc = parseTestDsl(params.reproDslYaml);
    return {
      ...parsedDoc,
      id: /^REG_/i.test(parsedDoc.id) ? parsedDoc.id : regCode,
      name: parsedDoc.name || `[Regression] ${cleanTitle}`,
      tags: Array.from(
        new Set([
          ...(parsedDoc.tags ?? []),
          'regression',
          'historical-defect',
          `category:${params.category}`,
          `defect:${params.fingerprint}`,
          ...(params.affectedModule ? [`module:${params.affectedModule}`] : []),
        ])
      ),
      metadata: {
        ...(parsedDoc.metadata ?? {}),
        defectFingerprint: params.fingerprint,
        historicalPrevention: true,
        ...(params.preventionRule ? { preventionRule: params.preventionRule } : {}),
        ...(params.affectedModule ? { affectedModule: params.affectedModule } : {}),
      },
    };
  }

  const primaryActor = pickPrimaryAuthActor(params.targetProfile);
  const endpoint = parseEndpointSpec(params.apiEndpoint);
  const targetPath =
    endpoint.path ?? resolveFallbackProbePath(params.affectedModule, params.targetProfile);
  const envApiBase =
    params.targetProfile?.environments[0]?.apiBaseUrl ??
    params.targetProfile?.endpoints.find((e) => e.kind === 'api')?.baseUrl;
  const envWebBase =
    params.targetProfile?.environments[0]?.baseUrl ??
    params.targetProfile?.endpoints.find((e) => e.kind === 'web')?.baseUrl;

  const steps: TestStep[] = [];
  // Automatically prepend `actor.login` whenever TargetProfile specifies authentication
  if (primaryActor) {
    steps.push({
      id: 'hist_auth_login',
      name: `Authenticate actor (${primaryActor.id}) for historical regression guard`,
      action: 'actor.login',
      actor: primaryActor.id,
      params: { actor: primaryActor.id },
      saveAs: 'authSession',
    });
  }

  // Prefer safe read-only GET probes when endpoint is GET or unparameterized;
  // for mutating verbs, dispatch a safe empty payload to verify validation/guard rails.
  const actionByVerb: Record<string, string> = {
    GET: 'api.get',
    POST: 'api.post',
    PUT: 'api.put',
    PATCH: 'api.patch',
    DELETE: 'api.delete',
  };
  const stepAction = actionByVerb[endpoint.method] ?? 'api.get';

  steps.push({
    id: 'hist_reg_probe',
    name: `Historical recurrence guard probe (${endpoint.method} ${targetPath})`,
    action: stepAction,
    ...(primaryActor ? { actor: primaryActor.id } : {}),
    params:
      stepAction === 'api.get'
        ? { path: targetPath }
        : { path: targetPath, body: {} },
    saveAs: 'regResp',
  });

  const priority =
    params.severity === 'CRITICAL'
      ? 'P0'
      : params.severity === 'HIGH'
        ? 'P1'
        : 'P2';
  const oracleLayer = (params.oracleLayer ??
    (params.category === 'SECURITY_PERMISSION'
      ? 'SECURITY_PERMISSION'
      : params.category === 'DATA_INTEGRITY'
        ? 'BUSINESS_INVARIANT'
        : 'API')) as TestAssertionSpec['layer'];

  const assertions: TestAssertionSpec[] = [
    {
      id: 'hist_reg_no_5xx',
      name: `Historical defect guard: ${endpoint.method} ${targetPath} must not return 5xx`,
      type: 'lt',
      layer: oracleLayer,
      priority,
      target: '${regResp.statusCode}',
      expected: 500,
      hardFail: true,
    },
  ];

  // For read endpoints also assert non-empty structured response body
  if (stepAction === 'api.get') {
    assertions.push({
      id: 'hist_reg_structured_body',
      name: 'Historical defect guard: response payload remains structured and non-empty',
      type: 'not_empty',
      layer: 'CONTRACT',
      priority: 'P1',
      target: '${regResp.body}',
      hardFail: false,
    });
  }

  const strategy =
    params.category === 'SECURITY_PERMISSION'
      ? 'SECURITY_ABUSE'
      : params.category === 'CONCURRENCY_RACE'
        ? 'CONCURRENCY_CHAOS'
        : params.category === 'API_CONTRACT'
          ? 'CONTRACT_SCHEMA'
          : 'WORKFLOW_JOURNEY';

  return {
    id: regCode,
    version: '1.0',
    name: `[Regression] ${cleanTitle}`,
    description: [
      `Permanent historical defect recurrence-prevention case (${params.fingerprint}).`,
      params.rootCause ? `Root cause: ${params.rootCause}` : undefined,
      params.preventionRule ? `Prevention rule: ${params.preventionRule}` : undefined,
    ]
      .filter(Boolean)
      .join(' '),
    tags: Array.from(
      new Set([
        'regression',
        'historical-defect',
        `category:${params.category}`,
        `defect:${params.fingerprint}`,
        ...(params.affectedModule ? [`module:${params.affectedModule}`] : []),
      ])
    ),
    strategy,
    priority,
    environment:
      envApiBase || envWebBase
        ? {
            name: params.targetProfile?.environments[0]?.name ?? 'default',
            baseUrl: envWebBase,
            apiBaseUrl: envApiBase,
          }
        : undefined,
    requirements: [],
    rules: [],
    actors: primaryActor
      ? [{ id: primaryActor.id, role: primaryActor.role, tenantId: primaryActor.tenantId, permissions: [] }]
      : [],
    fixtures: [],
    variables: {},
    steps,
    assertions,
    cleanup: [],
    metadata: {
      defectFingerprint: params.fingerprint,
      historicalPrevention: true,
      affectedModule: params.affectedModule,
      affectedEndpoint: targetPath,
      preventionRule: params.preventionRule,
    },
  };
}

/**
 * Helper upserting a compiled `TestCase` and its frozen `TestAssertion` rows
 * idempotently by `(projectId, code, version = 1)`.
 */
async function upsertCompiledTestCase(
  db: PrismaClient,
  params: {
    projectId: string;
    dsl: TestDslDocument;
    dslYaml: string;
    frozenExpectationHash: string;
    compiledPlan: unknown;
    isRegression: boolean;
  }
): Promise<TestCase> {
  const existing = await db.testCase.findUnique({
    where: {
      projectId_code_version: {
        projectId: params.projectId,
        code: params.dsl.id,
        version: 1,
      },
    },
  });

  const tc = existing
    ? await db.testCase.update({
        where: { id: existing.id },
        data: {
          name: params.dsl.name,
          description: params.dsl.description ?? null,
          dslYaml: params.dslYaml,
          dslJson: params.dsl as unknown as Prisma.InputJsonValue,
          compiledPlanJson: params.compiledPlan as Prisma.InputJsonValue,
          frozenExpectationHash: params.frozenExpectationHash,
          strategy: params.dsl.strategy ?? 'WORKFLOW_JOURNEY',
          priority: params.dsl.priority,
          tagsJson: params.dsl.tags as unknown as Prisma.InputJsonValue,
          isRegression: params.isRegression || existing.isRegression,
          status: 'ACTIVE',
        },
      })
    : await db.testCase.create({
        data: {
          projectId: params.projectId,
          code: params.dsl.id,
          name: params.dsl.name,
          description: params.dsl.description ?? null,
          dslYaml: params.dslYaml,
          dslJson: params.dsl as unknown as Prisma.InputJsonValue,
          compiledPlanJson: params.compiledPlan as Prisma.InputJsonValue,
          frozenExpectationHash: params.frozenExpectationHash,
          strategy: params.dsl.strategy ?? 'WORKFLOW_JOURNEY',
          priority: params.dsl.priority,
          tagsJson: params.dsl.tags as unknown as Prisma.InputJsonValue,
          isRegression: params.isRegression,
          status: 'ACTIVE',
        },
      });

  // Persist frozen TestAssertions when Prisma client exposes `testAssertion.upsert`
  if (typeof db.testAssertion?.upsert === 'function') {
    for (const a of params.dsl.assertions) {
      await db.testAssertion
        .upsert({
          where: {
            testCaseId_assertionKey: {
              testCaseId: tc.id,
              assertionKey: a.id,
            },
          },
          create: {
            testCaseId: tc.id,
            assertionKey: a.id,
            name: a.name ?? a.id,
            type: a.type,
            priority: a.priority,
            layer: a.layer,
            target: a.target,
            expectedJson: (a.expected ?? null) as Prisma.InputJsonValue,
            hardFail: a.hardFail,
          },
          update: {
            name: a.name ?? a.id,
            type: a.type,
            priority: a.priority,
            layer: a.layer,
            target: a.target,
            expectedJson: (a.expected ?? null) as Prisma.InputJsonValue,
            hardFail: a.hardFail,
          },
        })
        .catch(() => undefined);
    }
  }

  return tc;
}

/**
 * Core implementation of `recordManualHistoricalDefect` executing the full
 * 3-step recurrence-prevention closed loop (Pattern -> Permanent `REG_*` Case
 * -> Collision-free `HOM_*` Homologous Probes).
 *
 * Design invariants:
 * - Historical entries default `status` to `'FIXED'` unless the caller explicitly
 *   passes `'OPEN'` / `'CONFIRMED'` (distinguishing postmortem memory from active bugs).
 * - Deduplication matches `(projectId, fingerprint)` across ALL statuses so bulk
 *   re-imports of resolved postmortems merge cleanly instead of multiplying rows.
 * - Permanent `REG_*` regression cases ALWAYS receive a valid SHA-256
 *   `frozenExpectationHash` and `isRegression: true` so full/PR runs execute them.
 */
export async function executeRecordManualHistoricalDefect(
  db: PrismaClient,
  input: RecordManualHistoricalDefectInput,
  scanHomologousDelegate: HomologousScanDelegate
): Promise<RecordManualHistoricalDefectResult> {
  // Normalize friendly REST/UI aliases and default historical status to `FIXED`
  const normalizedRaw = {
    ...input,
    status: input.status ?? 'FIXED',
    source: input.source ?? 'MANUAL',
    apiEndpoint: input.apiEndpoint ?? input.affectedEndpoint,
    shrunkReproDsl: input.shrunkReproDsl ?? input.reproDslYaml,
    autoLearnPattern:
      input.autoCreatePattern !== undefined
        ? input.autoCreatePattern
        : input.autoLearnPattern ?? true,
    autoGenerateRegression: input.autoGenerateRegression ?? true,
  };

  const parsed = ManualDefectInputSchema.parse(normalizedRaw);
  const autoCreatePattern =
    input.autoCreatePattern !== undefined
      ? input.autoCreatePattern
      : parsed.autoLearnPattern;
  const autoGenerateRegression = parsed.autoGenerateRegression;
  const autoHomologousScan = input.autoHomologousScan !== false;
  const persist = input.persist !== false;

  // Validate and coerce optional `occurredAt` calendar date / ISO timestamp
  let occurredAtDate: Date | null = null;
  if (parsed.occurredAt !== undefined) {
    const dt =
      parsed.occurredAt instanceof Date
        ? parsed.occurredAt
        : new Date(parsed.occurredAt);
    if (Number.isNaN(dt.getTime())) {
      throw new Error(`Invalid occurredAt timestamp: '${String(parsed.occurredAt)}'`);
    }
    occurredAtDate = dt;
  }

  // Deterministic 24-hex fingerprint preventing duplicate manual/imported rows
  const fingerprint =
    parsed.fingerprint?.trim().toLowerCase() ||
    createHash('sha256')
      .update(
        `${input.projectId}:HISTORICAL:${parsed.category}:${(parsed.affectedModule ?? '').toLowerCase().trim()}:${parsed.title.toLowerCase().trim()}`
      )
      .digest('hex')
      .slice(0, 24);

  const now = new Date();
  let defectPattern: DefectPattern | null = null;
  let regressionTestCase: TestCase | null = null;
  const homologousCases: TestCase[] = [];

  // --------------------------------------------------------------------------
  // Step 1: Upsert reusable `DefectPattern` (`source = 'MANUAL'`, `enabled = true`)
  // --------------------------------------------------------------------------
  if (autoCreatePattern) {
    const patternSignature = `PAT_MANUAL_${fingerprint.slice(0, 10).toUpperCase()}`;
    const patternName = parsed.affectedModule
      ? `[${parsed.affectedModule}] ${parsed.title}`
      : parsed.title;
    const patternPrevention =
      parsed.preventionRule ??
      parsed.expectedBehavior ??
      `Prevent recurrence of historical ${parsed.category} defect '${parsed.title}'`;
    const patternRootCause =
      parsed.rootCause ??
      `Historical incident recorded by ${parsed.reportedBy ?? 'team'}: ${parsed.actualBehavior ?? parsed.title}`;

    if (persist) {
      if (parsed.defectPatternId && typeof db.defectPattern?.findUnique === 'function') {
        defectPattern = await db.defectPattern
          .findUnique({ where: { id: parsed.defectPatternId } })
          .catch(() => null);
      }
      if (!defectPattern) {
        defectPattern = await db.defectPattern.upsert({
          where: {
            projectId_signature: {
              projectId: input.projectId,
              signature: patternSignature,
            },
          },
          create: {
            projectId: input.projectId,
            name: patternName.slice(0, 200),
            signature: patternSignature,
            category: parsed.category,
            description: parsed.description ?? parsed.actualBehavior ?? parsed.title,
            rootCauseTemplate: patternRootCause,
            preventionRule: patternPrevention,
            occurrenceCount: 1,
            lastSeenAt: occurredAtDate ?? now,
            source: 'MANUAL',
            enabled: true,
            metadataJson: {
              affectedModule: parsed.affectedModule ?? null,
              apiEndpoint: parsed.apiEndpoint ?? null,
              reportedBy: parsed.reportedBy ?? null,
              tags: parsed.tags ?? [],
              defectFingerprint: fingerprint,
            } as Prisma.InputJsonValue,
          },
          update: {
            name: patternName.slice(0, 200),
            category: parsed.category,
            description: parsed.description ?? parsed.actualBehavior ?? parsed.title,
            rootCauseTemplate: patternRootCause,
            preventionRule: patternPrevention,
            occurrenceCount: { increment: 1 },
            lastSeenAt: occurredAtDate ?? now,
            enabled: true,
          },
        });
      }
    } else {
      defectPattern = {
        id: `pat_${fingerprint.slice(0, 10)}`,
        projectId: input.projectId,
        name: patternName.slice(0, 200),
        signature: patternSignature,
        category: parsed.category,
        description: parsed.description ?? parsed.actualBehavior ?? parsed.title,
        rootCauseTemplate: patternRootCause,
        preventionRule: patternPrevention,
        occurrenceCount: 1,
        lastSeenAt: occurredAtDate ?? now,
        source: 'MANUAL',
        enabled: true,
        metadataJson: {
          affectedModule: parsed.affectedModule ?? null,
          defectFingerprint: fingerprint,
        },
        version: 1,
        createdAt: now,
        updatedAt: now,
      };
    }
  }

  // --------------------------------------------------------------------------
  // Step 2: Compile & persist permanent executable `REG_*` regression TestCase
  // --------------------------------------------------------------------------
  let regDslYaml: string | undefined = parsed.shrunkReproDsl;
  let regCodeForCommand = `REG_${fingerprint.slice(0, 12).toUpperCase()}`;

  if (autoGenerateRegression) {
    const regDsl = buildHistoricalRegressionDsl({
      fingerprint,
      title: parsed.title,
      category: parsed.category,
      severity: parsed.severity,
      oracleLayer: parsed.oracleLayer,
      affectedModule: parsed.affectedModule,
      apiEndpoint: parsed.apiEndpoint,
      preventionRule: parsed.preventionRule,
      rootCause: parsed.rootCause,
      reproDslYaml: parsed.shrunkReproDsl,
      targetProfile: input.targetProfile,
    });
    regDslYaml = serializeTestDslToYaml(regDsl);
    regCodeForCommand = regDsl.id;
    const compiledReg = compileTestDsl(regDsl, { strictBindings: false });

    if (persist) {
      regressionTestCase = await upsertCompiledTestCase(db, {
        projectId: input.projectId,
        dsl: regDsl,
        dslYaml: regDslYaml,
        frozenExpectationHash: compiledReg.frozenExpectationHash,
        compiledPlan: compiledReg,
        isRegression: true,
      });
    } else {
      regressionTestCase = {
        id: `tc_${regDsl.id.toLowerCase()}`,
        projectId: input.projectId,
        featureId: null,
        scenarioId: null,
        code: regDsl.id,
        name: regDsl.name,
        description: regDsl.description ?? null,
        dslYaml: regDslYaml,
        dslJson: regDsl as unknown as Prisma.JsonValue,
        compiledPlanJson: compiledReg as unknown as Prisma.JsonValue,
        frozenExpectationHash: compiledReg.frozenExpectationHash,
        strategy: regDsl.strategy ?? 'WORKFLOW_JOURNEY',
        priority: regDsl.priority,
        tagsJson: regDsl.tags as unknown as Prisma.JsonValue,
        requirementsJson: [] as unknown as Prisma.JsonValue,
        rulesJson: [] as unknown as Prisma.JsonValue,
        isRegression: true,
        status: 'ACTIVE',
        version: 1,
        createdAt: now,
        updatedAt: now,
      };
    }
  }

  // --------------------------------------------------------------------------
  // Step 3: Deduplicate or create `Defect` row with historical provenance fields
  // --------------------------------------------------------------------------
  let deduplicated = false;
  let defect: Defect;

  const baseTraceEnvelope: Record<string, unknown> = {
    ...(parsed.apiEndpoint ? { endpoint: parsed.apiEndpoint } : {}),
    ...(parsed.externalIssueId ? { externalIssueId: parsed.externalIssueId } : {}),
    ...(parsed.tags?.length ? { tags: parsed.tags } : {}),
    _occurrence: {
      occurrenceCount: 1,
      firstSeenAt: (occurredAtDate ?? now).toISOString(),
      lastSeenAt: now.toISOString(),
      seenRunIds: [],
    },
  };

  if (persist) {
    const existing = await db.defect.findFirst({
      where: {
        projectId: input.projectId,
        fingerprint,
      },
    });

    if (existing) {
      // Deduplication merge path: increment cumulative occurrence counter while
      // enriching previously empty fields (preventionRule, affectedModule, rootCause)
      // without discarding existing triage history or repro evidence.
      deduplicated = true;
      const existingTrace =
        existing.apiTraceJson && typeof existing.apiTraceJson === 'object' && !Array.isArray(existing.apiTraceJson)
          ? (existing.apiTraceJson as Record<string, unknown>)
          : {};
      const prevOcc = (existingTrace._occurrence ?? {}) as {
        occurrenceCount?: number;
        firstSeenAt?: string;
        seenRunIds?: string[];
      };
      const mergedTrace: Record<string, unknown> = {
        ...existingTrace,
        ...baseTraceEnvelope,
        _occurrence: {
          occurrenceCount: (typeof prevOcc.occurrenceCount === 'number' ? prevOcc.occurrenceCount : 1) + 1,
          firstSeenAt: prevOcc.firstSeenAt ?? existing.createdAt.toISOString(),
          lastSeenAt: now.toISOString(),
          seenRunIds: Array.isArray(prevOcc.seenRunIds) ? prevOcc.seenRunIds : [],
        },
      };

      defect = await db.defect.update({
        where: { id: existing.id },
        data: {
          description: parsed.description ?? existing.description,
          severity: parsed.severity ?? existing.severity,
          expectedBehavior: parsed.expectedBehavior ?? existing.expectedBehavior,
          actualBehavior: parsed.actualBehavior ?? existing.actualBehavior,
          rootCause: parsed.rootCause ?? existing.rootCause,
          preventionRule: parsed.preventionRule ?? existing.preventionRule,
          affectedModule: parsed.affectedModule ?? existing.affectedModule,
          reportedBy: parsed.reportedBy ?? existing.reportedBy,
          occurredAt: occurredAtDate ?? existing.occurredAt,
          defectPatternId: defectPattern?.id ?? existing.defectPatternId,
          regressionTestCaseId: regressionTestCase?.id ?? existing.regressionTestCaseId,
          shrunkReproDsl: regDslYaml ?? existing.shrunkReproDsl,
          apiTraceJson: mergedTrace as Prisma.InputJsonValue,
          version: existing.version + 1,
        },
      });
    } else {
      // Fresh historical defect path: persist full evidence chain, provenance source
      // (`MANUAL` or `IMPORTED`), reporter attribution, occurrence date, and links to
      // both the prevention `DefectPattern` and permanent `REG_*` regression case.
      defect = await db.defect.create({
        data: {
          projectId: input.projectId,
          defectPatternId: defectPattern?.id ?? null,
          fingerprint,
          title: parsed.title,
          description: parsed.description ?? null,
          category: parsed.category,
          severity: parsed.severity,
          status: parsed.status,
          source: parsed.source,
          reportedBy: parsed.reportedBy ?? null,
          preventionRule: parsed.preventionRule ?? null,
          affectedModule: parsed.affectedModule ?? null,
          occurredAt: occurredAtDate,
          oracleLayer: parsed.oracleLayer ?? 'API',
          expectedBehavior: parsed.expectedBehavior ?? null,
          actualBehavior: parsed.actualBehavior ?? null,
          rawStepsJson: (parsed.reproSteps ?? []) as unknown as Prisma.InputJsonValue,
          shrunkReproDsl: regDslYaml ?? null,
          apiTraceJson: baseTraceEnvelope as Prisma.InputJsonValue,
          suspectedCodeJson: (parsed.suspectedFiles ?? []).map((fp) => ({
            filePath: fp,
            reason: 'Manually reported suspected file',
          })) as unknown as Prisma.InputJsonValue,
          rootCause: parsed.rootCause ?? null,
          confidence: 0.95,
          regressionTestCaseId: regressionTestCase?.id ?? null,
          reproducedVerified: false,
          reproCommand:
            parsed.reproCommand ??
            `pnpm aqa test --case ${regCodeForCommand} --project ${input.projectId}`,
          affectedActorsJson: (parsed.affectedActors ?? []) as unknown as Prisma.InputJsonValue,
          evidenceUrisJson: (parsed.evidenceUris ?? []) as unknown as Prisma.InputJsonValue,
        },
      });
    }
  } else {
    // Offline / DB-free synthesis path used in fast unit tests (`persist: false`):
    // returns an in-memory `Defect` matching the exact Prisma column contract.
    defect = {
      id: `def_manual_${fingerprint.slice(0, 10)}`,
      projectId: input.projectId,
      testRunId: null,
      testExecutionId: null,
      defectPatternId: defectPattern?.id ?? null,
      fingerprint,
      title: parsed.title,
      description: parsed.description ?? null,
      category: parsed.category,
      severity: parsed.severity,
      status: parsed.status,
      oracleLayer: parsed.oracleLayer ?? 'API',
      expectedBehavior: parsed.expectedBehavior ?? null,
      actualBehavior: parsed.actualBehavior ?? null,
      rawStepsJson: (parsed.reproSteps ?? []) as unknown as Prisma.JsonValue,
      shrunkReproDsl: regDslYaml ?? null,
      screenshotUri: null,
      videoUri: null,
      apiTraceJson: baseTraceEnvelope as unknown as Prisma.JsonValue,
      dbDiffJson: null,
      serverLogSnippet: null,
      traceId: null,
      suspectedCodeJson: (parsed.suspectedFiles ?? []) as unknown as Prisma.JsonValue,
      rootCause: parsed.rootCause ?? null,
      confidence: 0.95,
      regressionTestCaseId: regressionTestCase?.id ?? null,
      reproducedVerified: false,
      reproCommand:
        parsed.reproCommand ??
        `pnpm aqa test --case ${regCodeForCommand} --project ${input.projectId}`,
      affectedActorsJson: (parsed.affectedActors ?? []) as unknown as Prisma.JsonValue,
      evidenceUrisJson: (parsed.evidenceUris ?? []) as unknown as Prisma.JsonValue,
      source: parsed.source,
      reportedBy: parsed.reportedBy ?? null,
      preventionRule: parsed.preventionRule ?? null,
      affectedModule: parsed.affectedModule ?? null,
      occurredAt: occurredAtDate,
      version: 1,
      createdAt: now,
      updatedAt: now,
    };
  }

  // --------------------------------------------------------------------------
  // Step 4: Homologous Risk Scan -> persist collision-free `HOM_*` TestCases
  // --------------------------------------------------------------------------
  if (autoHomologousScan) {
    const scanResult = await scanHomologousDelegate(input.projectId, parsed.category, {
      affectedModule: parsed.affectedModule,
      scopeFingerprint: fingerprint,
      targetProfile: input.targetProfile,
      maxTargets: 5,
    });

    for (const gen of scanResult.generatedTests) {
      // Attach traceability tags (`homologous-risk`, `defect:<fp>`, `module:<mod>`)
      // and re-compile through `@aqa/dsl-compiler` so every `HOM_*` probe carries a
      // tamper-proof SHA-256 `frozenExpectationHash` before database persistence.
      const enrichedDsl: TestDslDocument = {
        ...gen.dsl,
        tags: Array.from(
          new Set([
            ...(gen.dsl.tags ?? []),
            'homologous-risk',
            `defect:${fingerprint}`,
            ...(parsed.affectedModule ? [`module:${parsed.affectedModule}`] : []),
          ])
        ),
        metadata: {
          ...(gen.dsl.metadata ?? {}),
          sourceDefectFingerprint: fingerprint,
          preventionRule: parsed.preventionRule,
        },
      };
      const compiledHom = compileTestDsl(enrichedDsl, { strictBindings: false });
      const homYaml = serializeTestDslToYaml(enrichedDsl);

      if (persist) {
        const persistedHom = await upsertCompiledTestCase(db, {
          projectId: input.projectId,
          dsl: enrichedDsl,
          dslYaml: homYaml,
          frozenExpectationHash: compiledHom.frozenExpectationHash,
          compiledPlan: compiledHom,
          isRegression: false,
        });
        homologousCases.push(persistedHom);
      } else {
        homologousCases.push({
          id: `tc_${enrichedDsl.id.toLowerCase()}`,
          projectId: input.projectId,
          featureId: null,
          scenarioId: null,
          code: enrichedDsl.id,
          name: enrichedDsl.name,
          description: enrichedDsl.description ?? null,
          dslYaml: homYaml,
          dslJson: enrichedDsl as unknown as Prisma.JsonValue,
          compiledPlanJson: compiledHom as unknown as Prisma.JsonValue,
          frozenExpectationHash: compiledHom.frozenExpectationHash,
          strategy: enrichedDsl.strategy ?? 'CONTRACT_SCHEMA',
          priority: enrichedDsl.priority,
          tagsJson: enrichedDsl.tags as unknown as Prisma.JsonValue,
          requirementsJson: [] as unknown as Prisma.JsonValue,
          rulesJson: [] as unknown as Prisma.JsonValue,
          isRegression: false,
          status: 'ACTIVE',
          version: 1,
          createdAt: now,
          updatedAt: now,
        });
      }
    }
  }

  return {
    defect,
    defectPattern,
    regressionTestCase,
    homologousCases,
    deduplicated,
  };
}

/**
 * Parses and bulk-imports historical defects from an array, structured object,
 * or raw JSON/YAML string, executing the full recurrence-prevention closed loop
 * with clean deduplication across items.
 *
 * Supports four caller ergonomics seamlessly:
 * 1. Direct `ManualDefectInput[]` array
 * 2. `{ items: ManualDefectInput[], defaultSource?, defaultReportedBy? }`
 * 3. `{ format: 'json' | 'yaml', content: string, defaultSource?, defaultReportedBy? }`
 * 4. Raw JSON or YAML string directly (auto-detected by leading `[` / `{`)
 *
 * Per-row errors are isolated into `result.errors` so a single malformed row never
 * aborts valid entries in the same postmortem import batch.
 */
export async function executeBatchImportHistoricalDefects(
  db: PrismaClient,
  projectId: string,
  payload: BatchImportHistoricalDefectsPayload,
  options: BatchImportHistoricalDefectsOptions,
  scanHomologousDelegate: HomologousScanDelegate
): Promise<BatchImportHistoricalDefectsResult> {
  let rawItems: unknown[] = [];
  let defaultSource: DefectSource = options.defaultSource ?? 'IMPORTED';
  let defaultReportedBy: string | undefined = options.defaultReportedBy;

  // Normalize all 4 supported input shapes (array, `{ items }`, `{ format, content }`, raw string)
  if (typeof payload === 'string') {
    const trimmed = payload.trim();
    const parsedDoc =
      trimmed.startsWith('[') || trimmed.startsWith('{')
        ? JSON.parse(trimmed)
        : parseYaml(trimmed);
    if (Array.isArray(parsedDoc)) {
      rawItems = parsedDoc;
    } else if (parsedDoc && typeof parsedDoc === 'object' && Array.isArray((parsedDoc as { items?: unknown[] }).items)) {
      const obj = parsedDoc as {
        items: unknown[];
        defaultSource?: DefectSource;
        defaultReportedBy?: string;
      };
      rawItems = obj.items;
      if (obj.defaultSource) defaultSource = obj.defaultSource;
      if (obj.defaultReportedBy) defaultReportedBy = obj.defaultReportedBy;
    } else {
      throw new Error('Batch import content must be a JSON/YAML array or an object with an `items` array');
    }
  } else if (Array.isArray(payload)) {
    rawItems = [...payload];
  } else if ('content' in payload && typeof payload.content === 'string') {
    if (payload.defaultSource) defaultSource = payload.defaultSource;
    if (payload.defaultReportedBy) defaultReportedBy = payload.defaultReportedBy;
    const trimmed = payload.content.trim();
    const parsedDoc =
      payload.format === 'json' || trimmed.startsWith('[') || trimmed.startsWith('{')
        ? JSON.parse(trimmed)
        : parseYaml(trimmed);
    if (Array.isArray(parsedDoc)) {
      rawItems = parsedDoc;
    } else if (parsedDoc && typeof parsedDoc === 'object' && Array.isArray((parsedDoc as { items?: unknown[] }).items)) {
      rawItems = (parsedDoc as { items: unknown[] }).items;
    } else {
      throw new Error('Batch import `content` must decode to a list of defects or `{ items: [...] }`');
    }
  } else if ('items' in payload && Array.isArray(payload.items)) {
    rawItems = [...payload.items];
    if (payload.defaultSource) defaultSource = payload.defaultSource;
    if (payload.defaultReportedBy) defaultReportedBy = payload.defaultReportedBy;
  }

  // Pre-normalize historical defaults (`status = FIXED`, `source = IMPORTED`) before Zod batch validation
  const preNormalizedItems = rawItems.map((entry) => {
    const obj =
      entry && typeof entry === 'object' && !Array.isArray(entry)
        ? (entry as Record<string, unknown>)
        : {};
    return {
      ...obj,
      status: obj.status ?? 'FIXED',
      source: obj.source ?? defaultSource,
      reportedBy: obj.reportedBy ?? defaultReportedBy,
      apiEndpoint: obj.apiEndpoint ?? obj.affectedEndpoint,
      shrunkReproDsl: obj.shrunkReproDsl ?? obj.reproDslYaml,
      autoLearnPattern:
        obj.autoCreatePattern !== undefined
          ? obj.autoCreatePattern
          : obj.autoLearnPattern ?? true,
    };
  });

  // Validate overall batch structure via `ManualDefectBatchImportSchema`
  ManualDefectBatchImportSchema.parse({
    items: preNormalizedItems,
    defaultSource,
    defaultReportedBy,
  });

  const defects: Defect[] = [];
  const errors: Array<{ index: number; title?: string; error: string }> = [];
  const patternIds = new Set<string>();
  const regressionIds = new Set<string>();
  const homologousIds = new Set<string>();
  let imported = 0;
  let deduplicated = 0;

  for (let idx = 0; idx < rawItems.length; idx += 1) {
    const rawEntry = (rawItems[idx] ?? {}) as Record<string, unknown>;
    try {
      const res = await executeRecordManualHistoricalDefect(
        db,
        {
          ...(rawEntry as unknown as ManualDefectInput),
          projectId,
          source: (rawEntry.source as DefectSource | undefined) ?? defaultSource,
          reportedBy:
            (rawEntry.reportedBy as string | undefined) ?? defaultReportedBy,
          status: (rawEntry.status as ManualDefectInput['status']) ?? 'FIXED',
          affectedEndpoint:
            (rawEntry.affectedEndpoint as string | undefined) ??
            (rawEntry.apiEndpoint as string | undefined),
          reproDslYaml:
            (rawEntry.reproDslYaml as string | undefined) ??
            (rawEntry.shrunkReproDsl as string | undefined),
          autoCreatePattern:
            typeof rawEntry.autoCreatePattern === 'boolean'
              ? rawEntry.autoCreatePattern
              : undefined,
          autoHomologousScan:
            typeof rawEntry.autoHomologousScan === 'boolean'
              ? rawEntry.autoHomologousScan
              : undefined,
          targetProfile: options.targetProfile,
          persist: options.persist,
        },
        scanHomologousDelegate
      );

      defects.push(res.defect);
      if (res.deduplicated) deduplicated += 1;
      else imported += 1;
      if (res.defectPattern?.id) patternIds.add(res.defectPattern.id);
      if (res.regressionTestCase?.id) regressionIds.add(res.regressionTestCase.id);
      for (const h of res.homologousCases) {
        homologousIds.add(h.id);
      }
    } catch (err) {
      errors.push({
        index: idx,
        title: typeof rawEntry.title === 'string' ? rawEntry.title : undefined,
        error: err instanceof Error ? err.message : String(err),
      });
    }
  }

  return {
    total: rawItems.length,
    imported,
    deduplicated,
    patternsCreated: patternIds.size,
    regressionCasesGenerated: regressionIds.size,
    homologousCasesGenerated: homologousIds.size,
    defects,
    errors,
  };
}

/**
 * Validates and creates (or updates on matching signature) a custom `DefectPattern`
 * authored by engineers or QA leads (`source = 'MANUAL'` by default).
 *
 * When `signature` is omitted, derives a deterministic `PAT_MANUAL_<SLUG>_<HASH8>`
 * key from `(projectId, name)` so repeated seeding or retries stay idempotent.
 */
export async function executeCreateCustomDefectPattern(
  db: PrismaClient,
  projectId: string,
  input: ManualDefectPatternInput
): Promise<DefectPattern> {
  const parsed = ManualDefectPatternInputSchema.parse(input);
  const nameHash = createHash('sha256')
    .update(`${projectId}:${parsed.name.toLowerCase().trim()}`)
    .digest('hex')
    .slice(0, 8)
    .toUpperCase();
  const slug = slugifyIdentifier(parsed.name, 20) || 'CUSTOM';
  const signature = parsed.signature ?? `PAT_MANUAL_${slug}_${nameHash}`;

  const metadata: Record<string, unknown> = {
    ...(parsed.metadata ?? {}),
    ...(parsed.keywords ? { keywords: parsed.keywords } : {}),
    ...(parsed.affectedModules ? { affectedModules: parsed.affectedModules } : {}),
    ...(parsed.severityDefault ? { severityDefault: parsed.severityDefault } : {}),
    ...(parsed.regressionTemplateDsl
      ? { regressionTemplateDsl: parsed.regressionTemplateDsl }
      : {}),
  };

  return db.defectPattern.upsert({
    where: {
      projectId_signature: {
        projectId,
        signature,
      },
    },
    create: {
      projectId,
      name: parsed.name,
      signature,
      category: parsed.category,
      description: parsed.description ?? null,
      rootCauseTemplate: parsed.rootCauseTemplate ?? null,
      preventionRule: parsed.preventionRule ?? null,
      occurrenceCount: 0,
      source: parsed.source ?? 'MANUAL',
      enabled: parsed.enabled ?? true,
      metadataJson: metadata as Prisma.InputJsonValue,
    },
    update: {
      name: parsed.name,
      category: parsed.category,
      description: parsed.description ?? null,
      rootCauseTemplate: parsed.rootCauseTemplate ?? null,
      preventionRule: parsed.preventionRule ?? null,
      enabled: parsed.enabled ?? true,
      metadataJson: metadata as Prisma.InputJsonValue,
      version: { increment: 1 },
    },
  });
}

/**
 * Updates an existing `DefectPattern` (including toggling `enabled` or refining
 * `preventionRule` / `rootCauseTemplate`) and increments its optimistic `version`.
 *
 * Note: Toggling `enabled` or refining `preventionRule` is permitted on both
 * `MANUAL`/`LEARNED` and `CANONICAL` patterns, whereas hard deletion is strictly
 * guarded by {@link executeDeleteDefectPattern}.
 */
export async function executeUpdateDefectPattern(
  db: PrismaClient,
  patternId: string,
  patch: UpdateDefectPatternPatch
): Promise<DefectPattern> {
  const existing = await db.defectPattern.findUnique({
    where: { id: patternId },
  });
  if (!existing) {
    throw new Error(`DefectPattern '${patternId}' not found`);
  }

  const mergedMetadata =
    patch.metadata !== undefined
      ? {
          ...(existing.metadataJson && typeof existing.metadataJson === 'object'
            ? (existing.metadataJson as Record<string, unknown>)
            : {}),
          ...patch.metadata,
        }
      : undefined;

  return db.defectPattern.update({
    where: { id: patternId },
    data: {
      ...(patch.name !== undefined ? { name: patch.name.trim() } : {}),
      ...(patch.category !== undefined ? { category: patch.category } : {}),
      ...(patch.description !== undefined ? { description: patch.description } : {}),
      ...(patch.rootCauseTemplate !== undefined
        ? { rootCauseTemplate: patch.rootCauseTemplate }
        : {}),
      ...(patch.preventionRule !== undefined ? { preventionRule: patch.preventionRule } : {}),
      ...(patch.enabled !== undefined ? { enabled: patch.enabled } : {}),
      ...(mergedMetadata !== undefined
        ? { metadataJson: mergedMetadata as Prisma.InputJsonValue }
        : {}),
      version: existing.version + 1,
    },
  });
}

/**
 * Deletes a user-authored custom `DefectPattern`, rejecting deletion of built-in
 * `CANONICAL` baseline patterns with a clear error message.
 *
 * Built-in patterns serve as the cross-project taxonomy baseline and should be
 * disabled via `updateDefectPattern(id, { enabled: false })` instead of deleted.
 */
export async function executeDeleteDefectPattern(
  db: PrismaClient,
  patternId: string
): Promise<{ deleted: true; id: string; signature: string }> {
  const existing = await db.defectPattern.findUnique({
    where: { id: patternId },
  });
  if (!existing) {
    throw new Error(`DefectPattern '${patternId}' not found`);
  }
  if (existing.source === 'CANONICAL') {
    throw new Error(
      `内置默认缺陷模式 '${existing.signature}' (CANONICAL) 不可删除，可通过停用开关禁用`
    );
  }
  await db.defectPattern.delete({ where: { id: patternId } });
  return { deleted: true, id: existing.id, signature: existing.signature };
}

/**
 * Aggregates project-wide historical defect memory and recurrence-prevention
 * metrics (auto vs manual/imported counts, active patterns, permanent `REG_*`
 * regression pass rate, and homologous `HOM_*` probe counts).
 *
 * Follows the Honest Denominator Rule: when zero permanent regression cases have
 * recorded executions yet, `regressionVerifiedPassRate` reports `0` (never `100`).
 */
export async function executeGetHistoricalDefectPreventionSummary(
  db: PrismaClient,
  projectId: string
): Promise<HistoricalDefectPreventionSummary> {
  const [defects, patterns, testCases] = await Promise.all([
    db.defect.findMany({
      where: { projectId },
      orderBy: { createdAt: 'desc' },
      select: {
        id: true,
        title: true,
        category: true,
        severity: true,
        status: true,
        source: true,
        reportedBy: true,
        affectedModule: true,
        preventionRule: true,
        occurredAt: true,
        regressionTestCaseId: true,
        defectPatternId: true,
        createdAt: true,
      },
    }),
    db.defectPattern.findMany({
      where: { projectId },
      select: { id: true, source: true, enabled: true },
    }),
    db.testCase.findMany({
      where: { projectId, status: 'ACTIVE' },
      select: {
        id: true,
        code: true,
        isRegression: true,
        executions: {
          orderBy: { createdAt: 'desc' },
          take: 1,
          select: { verdict: true },
        },
      },
    }),
  ]);

  const autoDefects = defects.filter((d) => d.source === 'AUTO').length;
  const manualDefects = defects.filter((d) => d.source === 'MANUAL').length;
  const importedDefects = defects.filter((d) => d.source === 'IMPORTED').length;

  const activePatterns = patterns.filter((p) => p.enabled).length;
  const manualPatterns = patterns.filter((p) => p.source === 'MANUAL').length;
  const canonicalPatterns = patterns.filter((p) => p.source === 'CANONICAL').length;
  const learnedPatterns = patterns.filter((p) => p.source === 'LEARNED').length;

  const regressionCases = testCases.filter((tc) => tc.isRegression);
  const homologousCases = testCases.filter((tc) => tc.code.startsWith('HOM_'));

  // Compute regression pass rate strictly from regression cases with recorded executions
  const executedRegCases = regressionCases.filter(
    (tc) => Array.isArray(tc.executions) && tc.executions.length > 0
  );
  const passedRegCases = executedRegCases.filter(
    (tc) => tc.executions[0]?.verdict === 'PASSED'
  ).length;
  const regressionVerifiedPassRate =
    executedRegCases.length === 0
      ? 0
      : Number(((passedRegCases / executedRegCases.length) * 100).toFixed(2));

  const recentManualDefects = defects
    .filter((d) => d.source === 'MANUAL' || d.source === 'IMPORTED')
    .slice(0, 10);

  return {
    totalHistoricalDefects: defects.length,
    autoDefects,
    manualDefects,
    importedDefects,
    activePatterns,
    manualPatterns,
    canonicalPatterns,
    learnedPatterns,
    regressionCasesCount: regressionCases.length,
    regressionVerifiedPassRate,
    homologousCasesCount: homologousCases.length,
    recentManualDefects,
  };
}
